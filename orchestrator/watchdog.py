#!/usr/bin/env python3
"""Upgraded Sub-Agent Watchdog Daemon (v5.1) for Agent Workflow Monitor Orchestrator.

Monitors headless child dispatches (`agy -p`, `codex exec`, and `agy acp`),
auto-rescues hung WSL2->Windows bridges and modal crash dialogs, detects stalls/livelocks/
silent exits and ACP environmental blockers, and enforces clean scope-safe teardown.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from common import (  # noqa: E402
    atomic_write_json,
    atomic_write_text,
    detect_output_truncation,
    file_lock,
    find_repo_root,
    orchestrator_runtime_dir,
    pid_alive,
    pid_matches_identity,
    proc_has_env_token,
    proc_start_ticks,
    project_profile,
    read_proc_cmdline,
    read_proc_io_bytes,
    read_proc_stat,
    resolve_gitdir,
    run_git,
    safe_getpgid,
    terminate_process_tree,
    utc_now_iso,
)
from strict_baseline import sanitize_command_line  # noqa: E402

VERSION = "5.1.0"
DEFAULT_INTERVAL_SEC = 30
HEALTH_LOG_MAX_BYTES = 10 * 1024 * 1024
ALERTS_LOG_MAX_BYTES = 10 * 1024 * 1024
IDLE_PS_PROBE_INTERVAL_SEC = 120.0
MAX_LOG_BYTES_DEFAULT = 50 * 1024 * 1024
NO_OUTPUT_CAP_SEC = 1200
DEFAULT_HUNG_BRIDGE_SEC = 120
MAX_BRIDGE_RESCUES = 3
DISK_CHECK_INTERVAL_SEC = 300
MIN_DISK_FREE_GB = 5.0
PS_PROBE_TIMEOUT_SEC = 15
FS_WALK_TIMEOUT_SEC = 6
FS_WALK_MAX_ENTRIES = 12000
TASKKILL_TIMEOUT_SEC = 30
AGY_IO_DELTA_THRESHOLD = 64 * 1024
WIN_CPU_DELTA_THRESHOLD = 0.5
_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)

HARNESS_COMM_NAMES = {"agy", "codex", "pi", "pi-profile"}
HARNESS_NODE_CMD_RE = re.compile(r"(?:^|[\s/\\])(codex|agy|pi-profile|pi)(?:\.js|\.mjs|\.cjs|\.exe)?(?:\s|$)")
UE_WORKER_NAMES = {
    "unrealeditor",
    "unrealeditor-cmd",
    "automationtool",
    "unrealbuildtool",
    "shadercompileworker",
    "unrealpak",
    "zenserver",
    "cookworker",
    "cl",
    "clang-cl",
    "link",
    "lld-link",
    "lib",
    "rc",
    "mspdbsrv",
}
UE_WORKER_PREFIXES = ("thewindsofmurim",)
DCC_WORKER_NAMES = {"blender", "gaea.swarm", "gaea"}
CRASH_DIALOG_NAMES = {"crashreportclient", "crashreportclienteditor", "werfault", "werfaultsecure", "dwwin"}
BRIDGE_NAMES = {"powershell.exe", "pwsh.exe", "cmd.exe"}
FS_SKIP_DIRS = {
    ".git",
    ".pi",
    "node_modules",
    "DerivedDataCache",
    "__pycache__",
    ".venv",
    "Binaries",
    "Intermediate",
    "ArtSource",
    "StagedBuilds",
}
WALL_EXTENSION_STEP_SEC = 1800
WALL_EXTENSION_MAX_MULT = 2.0
MIRROR_SUBDIRS = (
    "Saved/Logs",
    "Saved/PlaytestCaptures",
    "Saved/Previews",
    "Saved/Automation",
    "Saved/Cooked",
    "Saved/StagedBuilds",
    "Binaries/Win64",
    "Intermediate/Build",
)

FATAL_PATTERNS: list[tuple[str, re.Pattern[str], int]] = [
    (
        "QUOTA_429",
        re.compile(
            r"(?:HTTP[/\s]+|status[=:\s]+|error[=:\s]+|code[=:\s]+|rate[- ]?limit[^\n]{0,24})429\b"
            r"|RESOURCE_EXHAUSTED|quota exceeded",
            re.I,
        ),
        300,
    ),
    (
        "AUTH_FAILURE",
        re.compile(
            r"(?:HTTP[/\s]+|status[=:\s]+|error[=:\s]+|code[=:\s]+)(?:401|403)\b"
            r"|UNAUTHENTICATED|invalid api key|auth(?:entication)? fail",
            re.I,
        ),
        0,
    ),
    ("ACP_ENV_BLOCKER", re.compile(r"Official agy CLI not found|not signed in|pi-profile:\s*unknown profile|ACP\s+(disconnect|auth|session)", re.I), 0),
    ("ENOSPC", re.compile(r"ENOSPC|No space left on device", re.I), 0),
    ("OOM", re.compile(r"Out of memory|std::bad_alloc|MemoryError", re.I), 0),
    ("GIT_INDEX_LOCK", re.compile(r"\.git/index\.lock|Unable to create '.*index\.lock'", re.I), 0),
    ("EXECUTOR_ERROR", re.compile(r"agent executor error|Output retries exhausted", re.I), 0),
    ("MEDIA_BUDGET_EXCEEDED", re.compile(r"mediaresolve:.*inline media budget exceeded|request media exceeds limit", re.I), 0),
]


@dataclass
class TicketEvalContext:
    """Bundled per-tick inputs for evaluating one active ticket."""

    meta_path: Path
    meta: dict[str, Any]
    now: float
    all_procs: dict[int, dict[str, Any]]
    win_grouped: dict[str, list[dict[str, Any]]]
    active_metas: list[dict[str, Any]]
    win_probe_ok: bool = True
    fs_deadline: float | None = None


@dataclass
class TeardownRequest:
    """Bundled inputs for diagnostics and process-tree teardown."""

    reason: str
    meta: dict[str, Any]
    meta_path: Path
    tstate: dict[str, Any]
    tree: dict[int, dict[str, Any]]
    win_grouped: dict[str, list[dict[str, Any]]]
    active_metas: list[dict[str, Any]]


def is_agent_harness_proc(comm: str, cmdline: str) -> bool:
    """Return True for agy / codex harness processes (not build/tool workers)."""
    comm_l = comm.lower().removesuffix(".exe")
    if comm_l in HARNESS_COMM_NAMES:
        return True
    if comm_l == "node" and HARNESS_NODE_CMD_RE.search(cmdline):
        return True
    return "agy acp" in cmdline.lower() or "codex exec" in cmdline.lower()


def scan_all_procs() -> dict[int, dict[str, Any]]:
    """Snapshot all numeric /proc/<pid> entries safely."""
    procs: dict[int, dict[str, Any]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return procs
    for name in entries:
        if not name.isdigit():
            continue
        st = read_proc_stat(int(name))
        if st is not None:
            procs[st["pid"]] = st
    return procs


def _hydrate_worker_patterns(repo_root: Path) -> tuple[set[str], tuple[str, ...], set[str]]:
    """Hydrate UE/DCC worker process names & prefixes from `project-profile.json` with safe defaults."""
    ue_names = set(UE_WORKER_NAMES)
    ue_prefixes = list(UE_WORKER_PREFIXES)
    dcc_names = set(DCC_WORKER_NAMES)
    try:
        prof = project_profile(repo_root)
    except Exception:
        return ue_names, tuple(ue_prefixes), dcc_names

    pp = prof.get("process_patterns") or {}
    for raw in pp.get("engine_tools") or []:
        tok = str(raw or "").strip().lower().removesuffix(".exe")
        if not tok:
            continue
        if tok.endswith("*"):
            pref = tok.rstrip("*")
            if pref and pref not in ue_prefixes:
                ue_prefixes.append(pref)
        else:
            ue_names.add(tok)
    for raw in pp.get("art_tools") or []:
        tok = str(raw or "").strip().lower().removesuffix(".exe")
        if tok:
            dcc_names.add(tok.rstrip("*"))
    for raw in (pp.get("ue_prefixes") or pp.get("engine_prefixes") or []):
        tok = str(raw or "").strip().lower().removesuffix(".exe").rstrip("*")
        if tok and tok not in ue_prefixes:
            ue_prefixes.append(tok)
    if prof.get("_loaded"):
        rel_pref = re.sub(r"[^a-z0-9_-]", "", str((prof.get("project") or {}).get("release_artifact_prefix") or "").lower())
        if len(rel_pref) >= 3 and rel_pref not in ue_prefixes:
            ue_prefixes.append(rel_pref)
    return ue_names, tuple(ue_prefixes), dcc_names


def _read_proc_run_id(pid: int) -> str:
    """Extract WORKFLOW_WATCHDOG_RUN_ID / TWOM_WATCHDOG_RUN_ID from /proc/<pid>/environ once."""
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return ""
    for chunk in raw.split(b"\x00"):
        if chunk.startswith(b"WORKFLOW_WATCHDOG_RUN_ID="):
            return chunk[25:].decode("utf-8", errors="replace").strip()
        if chunk.startswith(b"TWOM_WATCHDOG_RUN_ID="):
            return chunk[21:].decode("utf-8", errors="replace").strip()
    return ""


def discover_ticket_tree(
    root_pid: int,
    pgid: int,
    run_id: str,
    all_procs: dict[int, dict[str, Any]],
    *,
    env_run_id_cache: dict[tuple[int, int], str] | None = None,
) -> dict[int, dict[str, Any]]:
    """Return the union of ppid descendants, PGID peers, and WORKFLOW_WATCHDOG_RUN_ID processes."""
    children_map: dict[int, list[int]] = {}
    for pid, st in all_procs.items():
        children_map.setdefault(st["ppid"], []).append(pid)

    matched: set[int] = set()
    stack = [root_pid] if root_pid in all_procs else []
    while stack:
        cur = stack.pop()
        if cur in matched:
            continue
        matched.add(cur)
        stack.extend(ch for ch in children_map.get(cur, ()) if ch not in matched)

    if pgid > 0:
        matched.update(p for p, st in all_procs.items() if st["pgid"] == pgid)

    if run_id:
        if env_run_id_cache is not None:
            for pid, st in all_procs.items():
                if pid in matched:
                    continue
                cache_key = (pid, int(st.get("starttime", 0)))
                cached_rid = env_run_id_cache.get(cache_key)
                if cached_rid is None:
                    cached_rid = _read_proc_run_id(pid)
                    env_run_id_cache[cache_key] = cached_rid
                if cached_rid == run_id:
                    matched.add(pid)
        else:
            tokens = (f"WORKFLOW_WATCHDOG_RUN_ID={run_id}", f"TWOM_WATCHDOG_RUN_ID={run_id}")
            for pid in all_procs:
                if pid not in matched and any(proc_has_env_token(pid, tok) for tok in tokens):
                    matched.add(pid)

    return {p: all_procs[p] for p in matched if p in all_procs}


def _inspect_path_stat(path: Path, max_mtime: float, log_bytes: int) -> tuple[float, int]:
    try:
        st = path.stat()
    except OSError:
        return max_mtime, log_bytes
    new_mtime = st.st_mtime if st.st_mtime > max_mtime else max_mtime
    new_bytes = log_bytes + (st.st_size if path.suffix.lower() == ".log" else 0)
    return new_mtime, new_bytes


def _scan_roots(worktree: Path, bounds: list[str]) -> set[Path]:
    """Use only literal prefixes of ownership globs; traversal never follows symlinks."""
    roots = set()
    for bound in bounds:
        prefix = worktree
        for part in Path(bound.replace("\\", "/")).parts:
            if part == ".." or Path(part).is_absolute():
                return {worktree}
            if any(c in part for c in "*?[{"):
                break
            prefix /= part
        roots.add(prefix)
    return roots


def _walk_bounded_dir(
    root_dir: Path,
    deadline: float,
    max_depth: int | None,
    skip_paths: set[Path] | None = None,
    *,
    budget: Iterator[int] | None = None,
    roots: set[Path] | None = None,
) -> tuple[float, int, bool]:
    max_mtime = 0.0
    log_bytes = 0
    remaining = budget if budget is not None else iter(range(FS_WALK_MAX_ENTRIES))
    pending = [(root_dir, 0)]
    while pending:
        root, depth = pending.pop()
        if time.monotonic() >= deadline:
            return max_mtime, log_bytes, True
        try:
            # os.walk materializes a whole flat directory before yielding to our deadline check.
            with os.scandir(root) as entries:
                for entry in entries:
                    if time.monotonic() >= deadline or next(remaining, None) is None:
                        return max_mtime, log_bytes, True
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        child = root / entry.name
                        if skip_paths and child in skip_paths:
                            continue
                        explicitly_owned = bool(roots and any(p == child or p.is_relative_to(child) for p in roots))
                        if entry.name in FS_SKIP_DIRS and not explicitly_owned:
                            continue
                        if max_depth is None or depth < max_depth:
                            if not roots or explicitly_owned or any(child.is_relative_to(p) for p in roots):
                                pending.append((child, depth + 1))
                    else:
                        if entry.name in FS_SKIP_DIRS:
                            continue
                        st = entry.stat(follow_symlinks=False)
                        max_mtime = max(max_mtime, st.st_mtime)
                        if entry.name.lower().endswith(".log"):
                            log_bytes += st.st_size
        except OSError:
            return max_mtime, log_bytes, True
    return max_mtime, log_bytes, time.monotonic() >= deadline


def walk_fs_signature(
    worktree: Path | None,
    mirror_dir: Path | None,
    timeout_sec: float = FS_WALK_TIMEOUT_SEC,
    skip_paths: set[Path] | None = None,
    bounds: list[str] | None = None,
) -> tuple[float, int, bool]:
    """Return (max_mtime, total_log_bytes, incomplete) across worktree, gitdir, and mirror."""
    if timeout_sec <= 0:
        return 0.0, 0, True
    deadline = time.monotonic() + timeout_sec
    max_mtime = 0.0
    log_bytes = 0
    budget = iter(range(FS_WALK_MAX_ENTRIES))
    eff_skip = set(skip_paths or ())
    if worktree:
        if not worktree.is_dir():
            return 0.0, 0, True
        eff_skip.add(worktree / "Saved" / "Logs" / "orchestrator")
        gitdir = resolve_gitdir(worktree)
        if gitdir and gitdir.exists():
            for rel in ("HEAD", "index", "logs/HEAD", "COMMIT_EDITMSG"):
                if time.monotonic() >= deadline:
                    return max_mtime, log_bytes, True
                max_mtime, log_bytes = _inspect_path_stat(gitdir / rel, max_mtime, log_bytes)
        roots = _scan_roots(worktree, bounds) if bounds else None
        wt_mtime, wt_bytes, timed_out = _walk_bounded_dir(
            worktree, deadline, None, skip_paths=eff_skip, budget=budget, roots=roots,
        )
        max_mtime = max(max_mtime, wt_mtime)
        log_bytes += wt_bytes
        if timed_out:
            return max_mtime, log_bytes, True

    if mirror_dir:
        if not mirror_dir.is_dir():
            return max_mtime, log_bytes, True
        eff_skip.add(mirror_dir / "Saved" / "Logs" / "orchestrator")
        for sub in MIRROR_SUBDIRS:
            if time.monotonic() >= deadline:
                return max_mtime, log_bytes, True
            sub_path = mirror_dir / sub
            if not sub_path.exists():
                continue
            sub_mtime, sub_bytes, timed_out = _walk_bounded_dir(sub_path, deadline, 5, skip_paths=eff_skip, budget=budget)
            max_mtime = max(max_mtime, sub_mtime)
            log_bytes += sub_bytes
            if timed_out:
                return max_mtime, log_bytes, True

    return max_mtime, log_bytes, time.monotonic() >= deadline


def _as_dict_list(val: Any) -> list[dict[str, Any]]:
    if isinstance(val, list):
        return [x for x in val if isinstance(x, dict)]
    return [val] if isinstance(val, dict) else []


def _classify_win_procs(
    parsed: dict[str, Any],
    *,
    ue_names: set[str] | None = None,
    ue_prefixes: tuple[str, ...] | None = None,
    dcc_names: set[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    eff_ue_names = ue_names if ue_names is not None else UE_WORKER_NAMES
    eff_ue_prefixes = ue_prefixes if ue_prefixes is not None else UE_WORKER_PREFIXES
    eff_dcc_names = dcc_names if dcc_names is not None else DCC_WORKER_NAMES
    grouped: dict[str, list[dict[str, Any]]] = {"ue": [], "dcc": [], "crash": []}
    dotnet_ue_ids = {int(x["Id"]) for x in _as_dict_list(parsed.get("dotnet_ue")) if "Id" in x}
    for proc in _as_dict_list(parsed.get("procs")):
        name = str(proc.get("ProcessName", ""))
        lname = name.lower()
        pid = int(proc.get("Id", 0))
        entry = {
            "pid": pid,
            "name": name,
            "cpu": float(proc.get("CPU") or 0.0),
            "ws": int(proc.get("WorkingSet64") or 0),
        }
        if lname in CRASH_DIALOG_NAMES:
            grouped["crash"].append(entry)
        elif lname in eff_dcc_names:
            grouped["dcc"].append(entry)
        elif (
            lname in eff_ue_names
            or any(lname.startswith(pref) for pref in eff_ue_prefixes)
            or (lname == "dotnet" and pid in dotnet_ue_ids)
        ):
            grouped["ue"].append(entry)
    return grouped


def query_windows_workers(
    *,
    ue_names: set[str] | None = None,
    ue_prefixes: tuple[str, ...] | None = None,
    dcc_names: set[str] | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], bool, str]:
    """Query Windows processes via powershell.exe under a hard 15s timeout (single filtered dotnet CIM query)."""
    empty: dict[str, list[dict[str, Any]]] = {"ue": [], "dcc": [], "crash": []}
    if not shutil.which("powershell.exe"):
        return empty, False, ""

    ps_script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "$procs = Get-Process | Select-Object Id,ProcessName,"
        "@{N='CPU';E={if($null -ne $_.CPU){[math]::Round($_.CPU,1)}else{0.0}}},WorkingSet64;"
        "$dn = @(Get-CimInstance Win32_Process -Filter \"Name='dotnet.exe'\" "
        "| Where-Object { $_.CommandLine -match 'UnrealBuildTool|AutomationTool|UE_' } "
        "| Select-Object @{N='Id';E={$_.ProcessId}});"
        "[PSCustomObject]@{procs=$procs; dotnet_ue=$dn} | ConvertTo-Json -Compress -Depth 3"
    )
    try:
        res = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=PS_PROBE_TIMEOUT_SEC,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return empty, True, "powershell worker probe timed out"
    except OSError as exc:
        return empty, False, f"powershell launch error: {exc}"

    raw = res.stdout.strip()
    if not raw:
        return empty, False, ""
    try:
        return _classify_win_procs(
            json.loads(raw),
            ue_names=ue_names,
            ue_prefixes=ue_prefixes,
            dcc_names=dcc_names,
        ), False, ""
    except json.JSONDecodeError as exc:
        return empty, False, f"json parse error: {exc}"


def _signal_pid_safe(pid: int, sig: int) -> None:
    if pid <= 0:
        return
    try:
        os.kill(pid, sig)
    except OSError:
        return


def _signal_pgid_safe(pgid: int, sig: int) -> None:
    if pgid <= 0 or not hasattr(os, "killpg"):
        return
    try:
        my_pgid = safe_getpgid(os.getpid())
        if my_pgid is not None and pgid == my_pgid:
            return
        os.killpg(pgid, sig)
    except OSError:
        return


def _parse_iso_utc(raw: str) -> float | None:
    try:
        dt = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _version_tuple(ver: str) -> tuple[int, ...]:
    parts: list[int] = []
    for tok in ver.split("."):
        parts.append(int(tok) if tok.isdigit() else 0)
    return tuple(parts)


class WatchdogDaemon:
    """Singleton v5.1 watchdog supervising active orchestrator child runs."""

    def __init__(self, repo_root: Path, interval_sec: int, hung_bridge_sec: int = DEFAULT_HUNG_BRIDGE_SEC) -> None:
        self.repo_root = repo_root
        self.wd_dir = orchestrator_runtime_dir(repo_root)
        self.active_dir = self.wd_dir / "active"
        self.lock_path = self.wd_dir / "watchdog.lock"
        self.pid_path = self.wd_dir / "watchdog.pid"
        self.status_path = self.wd_dir / "status.json"
        self.health_log = self.wd_dir / "health.log"
        self.alerts_log = self.wd_dir / "alerts.log"
        self.interval_sec = max(1, interval_sec)
        self.hung_bridge_sec = max(30, hung_bridge_sec)

        self.running = True
        self._stop_event = threading.Event()
        self._lock_stack: contextlib.ExitStack | None = None
        self.my_pid = os.getpid()
        self.my_starttime = proc_start_ticks(self.my_pid) or 0

        self.ue_worker_names, self.ue_worker_prefixes, self.dcc_worker_names = _hydrate_worker_patterns(repo_root)
        self._proc_run_id_cache: dict[tuple[int, int], str] = {}
        self._last_ps_probe_epoch: float = 0.0
        self._last_win_worker_count: int = 0

        self.heartbeat_seq = 0
        self.alerts_count = 0
        self.last_disk_check = 0.0
        self.disk_free_gb: dict[str, float] = {}
        self.ticket_state: dict[str, dict[str, Any]] = {}
        self.crash_streak: dict[str, int] = {}
        self.orphan_win_streak = 0
        self.prev_global_win_cpu: dict[int, float] = {}

    def log_health(self, msg: str) -> None:
        safe_msg = sanitize_command_line(msg)
        try:
            if self.health_log.exists() and self.health_log.stat().st_size > HEALTH_LOG_MAX_BYTES:
                os.replace(self.health_log, self.wd_dir / "health.log.1")
            with self.health_log.open("a", encoding="utf-8") as fh:
                fh.write(f"{utc_now_iso()} {safe_msg}\n")
        except OSError:
            return

    def log_alert(self, msg: str) -> None:
        safe_msg = sanitize_command_line(msg)
        self.alerts_count += 1
        try:
            if self.alerts_log.exists() and self.alerts_log.stat().st_size > ALERTS_LOG_MAX_BYTES:
                os.replace(self.alerts_log, self.wd_dir / "alerts.log.1")
            with self.alerts_log.open("a", encoding="utf-8") as fh:
                fh.write(f"{utc_now_iso()} {safe_msg}\n")
        except OSError:
            return
        self.log_health(f"ALERT {msg}")

    def _read_pid_file(self) -> tuple[int, int]:
        try:
            parts = self.pid_path.read_text(encoding="utf-8").strip().split()
        except OSError:
            return 0, 0
        if not parts or not parts[0].isdigit():
            return 0, 0
        pid = int(parts[0])
        start = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        return pid, start

    def _supersede_existing(self) -> None:
        old_pid, old_start = self._read_pid_file()
        if not old_pid or old_pid == self.my_pid or not pid_matches_identity(old_pid, old_start or None):
            return
        self.log_alert(f"SUPERSEDING_OLD_WATCHDOG old_pid={old_pid}")
        terminate_process_tree(old_pid, grace_sec=5.0)

    def acquire_singleton(self) -> None:
        self.wd_dir.mkdir(parents=True, exist_ok=True)
        self.active_dir.mkdir(parents=True, exist_ok=True)
        stack = contextlib.ExitStack()
        try:
            stack.enter_context(file_lock(self.lock_path, blocking=False))
        except BlockingIOError:
            self._supersede_existing()
            try:
                stack.enter_context(file_lock(self.lock_path, blocking=True, timeout=5.0))
            except BlockingIOError:
                stack.close()
                raise RuntimeError("Could not acquire watchdog.lock after superseding attempt") from None
        self._lock_stack = stack
        atomic_write_text(self.pid_path, f"{self.my_pid} {self.my_starttime}\n")

    def _cleanup_pid_file_if_owned(self) -> None:
        cur_pid, cur_start = self._read_pid_file()
        if cur_pid == self.my_pid and (cur_start == 0 or cur_start == self.my_starttime):
            try:
                self.pid_path.unlink(missing_ok=True)
            except OSError:
                return

    def _check_disk_space(self, extra_paths: list[Path]) -> None:
        now = time.monotonic()
        if now - self.last_disk_check < DISK_CHECK_INTERVAL_SEC and self.disk_free_gb:
            return
        self.last_disk_check = now
        checked: dict[str, float] = {}
        targets = [("repo", self.repo_root)] + [(f"mirror:{p}", p) for p in extra_paths if p.exists()]
        for label, path in targets:
            try:
                free_gb = round(shutil.disk_usage(path).free / (1024 ** 3), 2)
            except OSError:
                continue
            checked[label] = free_gb
            if free_gb < MIN_DISK_FREE_GB:
                self.log_alert(f"WARN_LOW_DISK target={label} free_gb={free_gb}")
        self.disk_free_gb = checked

    def _handle_crash_dialogs(self, crash_procs: list[dict[str, Any]]) -> None:
        seen = {p["name"] for p in crash_procs}
        for stale in [n for n in self.crash_streak if n not in seen]:
            del self.crash_streak[stale]
        for name in seen:
            self.crash_streak[name] = self.crash_streak.get(name, 0) + 1
            if self.crash_streak[name] < 2:
                continue
            pids = [p["pid"] for p in crash_procs if p["name"] == name]
            self.log_alert(f"CRASH_DIALOG_DETECTED image={name} streak={self.crash_streak[name]} pids={pids}")
            if not shutil.which("taskkill.exe"):
                continue
            img = name if name.lower().endswith(".exe") else f"{name}.exe"
            try:
                subprocess.run(
                    ["taskkill.exe", "/IM", img, "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=TASKKILL_TIMEOUT_SEC,
                    check=False,
                )
            except (subprocess.TimeoutExpired, OSError) as exc:
                self.log_alert(f"WARN_PROBE_TIMEOUT taskkill_crash image={img} err={exc}")

    def _scan_log_tail(self, ticket_id: str, log_path: Path, tstate: dict[str, Any], now: float) -> list[str]:
        if not log_path.exists():
            return []
        try:
            size = log_path.stat().st_size
            with log_path.open("rb") as fh:
                if size > 16384:
                    fh.seek(size - 16384)
                tail = "\n".join(fh.read().decode("utf-8", errors="replace").splitlines()[-40:])
        except OSError:
            return []

        alerts: list[str] = []
        first_seen: dict[str, float] = tstate.setdefault("pattern_first_seen", {})
        alerted: set[str] = tstate.setdefault("pattern_alerted", set())
        for ptype, regex, min_persist in FATAL_PATTERNS:
            if regex.search(tail):
                first = first_seen.setdefault(ptype, now)
                if (now - first) >= min_persist and ptype not in alerted:
                    alerted.add(ptype)
                    code = f"ALERT_PATTERN:{ptype}"
                    alerts.append(code)
                    self.log_alert(f"{code} ticket={ticket_id} log={log_path}")
            else:
                first_seen.pop(ptype, None)
        return alerts

    def _dump_pre_kill_diagnostics(self, req: TeardownRequest) -> None:
        ticket_id = req.meta.get("ticket_id", "UNKNOWN")
        now = time.time()
        elapsed = int(now - req.meta.get("dispatch_epoch", now))
        idle = int(now - req.tstate.get("last_progress_epoch", now))
        fs_idle = int(now - req.tstate.get("last_fs_epoch", now))
        lines = [
            f"=== PRE_KILL_DIAGNOSTICS ticket={ticket_id} reason={req.reason} "
            f"elapsed_s={elapsed} idle_s={idle} fs_idle_s={fs_idle} ==="
        ]
        for pid, st in sorted(req.tree.items()):
            cmd = read_proc_cmdline(pid)[:180]
            lines.append(
                f"  PROC pid={pid} ppid={st['ppid']} pgid={st['pgid']} "
                f"state={st['state']} cpu={st['utime'] + st['stime']} cmd={cmd}"
            )
        for scope, wlist in req.win_grouped.items():
            if wlist:
                summary = ", ".join(f"{w['name']}({w['pid']} cpu={w['cpu']})" for w in wlist[:12])
                lines.append(f"  WIN[{scope}]: {summary}")
        self._append_git_and_log_tail(req.meta, lines)
        self.log_alert("\n".join(lines))

    def _append_git_and_log_tail(self, meta: dict[str, Any], lines: list[str]) -> None:
        wt = meta.get("worktree")
        if wt and Path(wt).exists():
            try:
                gs = run_git(Path(wt), ["status", "--short"], timeout=10)
                lines.append("  GIT_STATUS: " + (gs.stdout.strip().replace("\n", " | ") or "<clean>"))
            except (subprocess.TimeoutExpired, OSError):
                lines.append("  GIT_STATUS: <timeout>")
        log_file = meta.get("log_file")
        if log_file and Path(log_file).exists():
            try:
                tail_lines = Path(log_file).read_text(encoding="utf-8", errors="replace").splitlines()[-30:]
                lines.append("  LOG_TAIL:\n    " + "\n    ".join(tail_lines))
            except OSError:
                return

    def _teardown_windows_workers(self, meta: dict[str, Any], win_scope: str, active_metas: list[dict[str, Any]]) -> None:
        ticket_id = str(meta.get("ticket_id", ""))
        tokens = [str(t) for t in (meta.get("worktree"), meta.get("mirror_dir"), ticket_id) if t]
        if self._targeted_win_kill(ticket_id, tokens):
            return
        sibling_shares = any(
            m.get("ticket_id") != ticket_id and m.get("win_worker_scope") == win_scope for m in active_metas
        )
        if sibling_shares:
            self.log_alert(f"SKIP_GLOBAL_WIN_KILL_SHARED_SCOPE ticket={ticket_id} scope={win_scope}")
            return
        names = self.ue_worker_names if win_scope == "ue" else self.dcc_worker_names if win_scope == "dcc" else set()
        if not shutil.which("taskkill.exe"):
            return
        for img in names:
            try:
                subprocess.run(
                    ["taskkill.exe", "/IM", f"{img}.exe", "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=TASKKILL_TIMEOUT_SEC,
                    check=False,
                )
            except (subprocess.TimeoutExpired, OSError):
                self.log_alert(f"WARN_PROBE_TIMEOUT taskkill_scope image={img}")

    def _targeted_win_kill(self, ticket_id: str, tokens: list[str]) -> bool:
        clean_tokens = [str(t).strip() for t in tokens if str(t).strip()]
        if not clean_tokens or not shutil.which("powershell.exe"):
            return False
        allowed_exes = sorted(
            {f"{n}.exe" if not n.endswith(".exe") else n for n in (self.ue_worker_names | self.dcc_worker_names | {"dotnet"})}
        )
        allowed_prefixes = sorted(self.ue_worker_prefixes)
        # Never interpolate untrusted paths into -Command; pass tokens and allow-listed process names via env.
        ps_cmd = (
            "$ErrorActionPreference='SilentlyContinue';"
            "$rawTokens = $env:WORKFLOW_KILL_TOKENS;"
            "if (-not $rawTokens) { Write-Output 0; exit 0 };"
            "$toks = @($rawTokens -split \"`n\" | Where-Object { $_ } | ForEach-Object { [regex]::Escape($_) });"
            "if ($toks.Count -eq 0) { Write-Output 0; exit 0 };"
            "$pat = ($toks -join '|');"
            "$allowed = @($env:WORKFLOW_KILL_NAMES -split \"`n\" | Where-Object { $_ });"
            "$prefs = @($env:WORKFLOW_KILL_PREFIXES -split \"`n\" | Where-Object { $_ });"
            "$hits = @(Get-CimInstance Win32_Process | Where-Object { "
            "$_.ProcessId -ne $PID -and $_.CommandLine -and "
            "($nl = ([string]$_.Name).ToLowerInvariant(); "
            "$ok = ($allowed -contains $nl); "
            "if (-not $ok) { foreach($pr in $prefs){ if($nl.StartsWith($pr)){ $ok = $true; break } } }; "
            "$ok) -and ($_.CommandLine -match $pat) });"
            "foreach($h in $hits){ Stop-Process -Id $h.ProcessId -Force };"
            "Write-Output $hits.Count"
        )
        env = os.environ.copy()
        env["WORKFLOW_KILL_TOKENS"] = "\n".join(clean_tokens)
        env["WORKFLOW_KILL_NAMES"] = "\n".join(allowed_exes)
        env["WORKFLOW_KILL_PREFIXES"] = "\n".join(allowed_prefixes)
        try:
            res = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                env=env,
                timeout=PS_PROBE_TIMEOUT_SEC,
                check=False,
            )
            return res.stdout.strip().isdigit() and int(res.stdout.strip()) > 0
        except (subprocess.TimeoutExpired, OSError):
            self.log_alert(f"WARN_PROBE_TIMEOUT targeted_win_kill ticket={ticket_id}")
            return False

    def _terminate_ticket(self, req: TeardownRequest) -> None:
        ticket_id = str(req.meta.get("ticket_id", "UNKNOWN"))
        run_id = str(req.meta.get("run_id") or ticket_id)
        self._dump_pre_kill_diagnostics(req)
        pgid = int(req.meta.get("pgid", 0))
        root_pid = int(req.meta.get("pid", 0) or 0)
        pids_sorted = sorted(req.tree.keys(), reverse=True)
        if os.name == "nt":
            if root_pid > 0:
                terminate_process_tree(root_pid, pgid, grace_sec=2.0)
        else:
            for pid in pids_sorted:
                _signal_pid_safe(pid, signal.SIGTERM)
            _signal_pgid_safe(pgid, signal.SIGTERM)

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and any(pid_alive(p) for p in pids_sorted):
                time.sleep(0.2)
            for pid in pids_sorted:
                if pid_alive(pid):
                    _signal_pid_safe(pid, _SIGKILL)
            _signal_pgid_safe(pgid, _SIGKILL)

        win_scope = str(req.meta.get("win_worker_scope", "none"))
        if int(req.meta.get("kill_win_on_stall", 0)) == 1 and win_scope != "none":
            self._teardown_windows_workers(req.meta, win_scope, req.active_metas)
        self._check_post_kill_git_locks(ticket_id, req.meta)

        # Record clean exit footer + atomic .exit.json marker so dispatch.py wait & monitor capture exact stall reason
        done_utc = utc_now_iso()
        log_file = str(req.meta.get("log_file") or "")
        log_p = Path(log_file) if log_file else None
        if log_p and log_p.is_file():
            try:
                tail = ""
                sz = log_p.stat().st_size
                with log_p.open("rb") as rf:
                    rf.seek(max(0, sz - 4096))
                    tail = rf.read(4096).decode("utf-8", errors="replace")
                if "=== ORCHESTRATOR CHILD EXIT " not in tail:
                    with log_p.open("a", encoding="utf-8") as af:
                        af.write(f"\n=== WATCHDOG TEARDOWN reason={req.reason} utc={done_utc} ===\n")
                        af.write(f"=== ORCHESTRATOR CHILD EXIT code=-15 utc={done_utc} ===\n")
            except OSError:
                pass
        trunc = bool(log_p and detect_output_truncation(log_p))
        reason_norm = str(req.reason or "watchdog_terminated").strip().lower()
        exit_marker = self.active_dir / f"{ticket_id}.exit.json"
        existing_em = self._read_exit_marker(ticket_id)
        preserve_existing = bool(
            existing_em
            and (
                (existing_em.get("run_id") and existing_em.get("run_id") != run_id)
                or (existing_em.get("run_id") == run_id and existing_em.get("exit_code") == 0)
            )
        )
        if not preserve_existing:
            atomic_write_json(
                exit_marker,
                {
                    "run_id": run_id,
                    "exit_code": -15,
                    "completed_utc": done_utc,
                    "log_file": log_file,
                    "output_truncated": trunc,
                    "termination_reason": reason_norm,
                    "exit_reason": "output_token_limit" if trunc else reason_norm,
                },
            )
        self._unregister_ticket(ticket_id, req.meta_path)

    def _check_post_kill_git_locks(self, ticket_id: str, meta: dict[str, Any]) -> None:
        wt = meta.get("worktree")
        if not wt:
            return
        gitdir = resolve_gitdir(Path(wt))
        if gitdir and gitdir.exists():
            locks = [str(p) for p in gitdir.glob("*.lock")]
            if locks:
                self.log_alert(f"WARN_STALE_GIT_LOCK ticket={ticket_id} locks={locks}")

    def _unregister_ticket(self, ticket_id: str, meta_path: Path) -> None:
        try:
            meta_path.unlink(missing_ok=True)
        except OSError:
            return
        self.ticket_state.pop(ticket_id, None)

    def _load_active_tickets(self) -> list[tuple[Path, dict[str, Any]]]:
        items: list[tuple[Path, dict[str, Any]]] = []
        if not self.active_dir.exists():
            return items
        for path in sorted(self.active_dir.glob("*.json")):
            if path.name.endswith(".exit.json"):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or "ticket_id" not in data or "pid" not in data:
                    raise ValueError("missing required ticket_id or pid")
                items.append((path, data))
            except Exception as exc:
                bad_path = path.with_suffix(".json.bad")
                try:
                    os.replace(path, bad_path)
                except OSError:
                    bad_path = path
                self.log_alert(f"WARN_BAD_META file={path.name} quarantined={bad_path.name} err={exc}")
        return items

    def _init_ticket_state(self, ticket_id: str, now: float, run_id: str = "") -> dict[str, Any]:
        existing = self.ticket_state.get(ticket_id)
        if existing is not None and (not run_id or existing.get("run_id") == run_id):
            return existing
        state: dict[str, Any] = {
            "run_id": run_id,
            "last_progress_epoch": now,
            "last_fs_epoch": now,
            "last_output_epoch": now,
            "prev_cpu_map": {},
            "prev_log_size": 0,
            "prev_fs_sig": (0.0, 0),
            "prev_agy_io": None,
            "prev_win_cpu": {},
            "prev_win_pids": set(),
            "stopped_streak": 0,
            "bridge_track": {},
            "bridge_rescues": 0,
            "zero_fs_warned": False,
            "fs_probe_timed_out": False,
            "last_fs_probe_success_epoch": None,
            "fs_probe_failures": 0,
        }
        self.ticket_state[ticket_id] = state
        return state

    def _split_harness_and_workers(
        self,
        root_pid: int,
        tree: dict[int, dict[str, Any]],
    ) -> tuple[list[int], dict[int, dict[str, Any]]]:
        harness_pids: list[int] = [root_pid]
        worker_procs: dict[int, dict[str, Any]] = {}
        for pid, st in tree.items():
            if pid == root_pid:
                continue
            cmdline = read_proc_cmdline(pid)
            if is_agent_harness_proc(st["comm"], cmdline):
                harness_pids.append(pid)
            else:
                worker_procs[pid] = st
        return harness_pids, worker_procs

    def _compute_worker_cpu_delta(
        self,
        worker_procs: dict[int, dict[str, Any]],
        tstate: dict[str, Any],
    ) -> int:
        prev_map: dict[tuple[int, int], int] = tstate["prev_cpu_map"]
        new_map: dict[tuple[int, int], int] = {}
        delta = 0
        for pid, st in worker_procs.items():
            key = (pid, st["starttime"])
            tot = st["utime"] + st["stime"]
            new_map[key] = tot
            if st["comm"].lower() != "sleep":
                prev_tot = prev_map.get(key)
                if prev_tot is not None and tot > prev_tot:
                    delta += tot - prev_tot
        tstate["prev_cpu_map"] = new_map
        return delta

    def _compute_harness_io_progress(
        self,
        harness_pids: list[int],
        worker_count: int,
        allow_io: bool,
        tstate: dict[str, Any],
        now: float,
    ) -> bool:
        totals = [val for pid in harness_pids if (val := read_proc_io_bytes(pid)) is not None]
        io_now = sum(totals) if totals else None
        prev_io = tstate.get("prev_agy_io")
        tstate["prev_agy_io"] = io_now
        if worker_count > 0 or not allow_io or io_now is None or prev_io is None:
            return False
        return (io_now - prev_io) >= AGY_IO_DELTA_THRESHOLD and (now - tstate["last_output_epoch"]) < NO_OUTPUT_CAP_SEC

    def _rescue_hung_bridges(
        self,
        ticket_id: str,
        worker_procs: dict[int, dict[str, Any]],
        tstate: dict[str, Any],
        context_flags: tuple[float, bool, bool, int, bool],
    ) -> bool:
        now, log_grew, fs_changed, scope_worker_count, win_probe_ok = context_flags
        pending_kills: dict[tuple[int, int], float] = tstate.setdefault("bridge_pending_kills", {})
        for bkey, kill_deadline in list(pending_kills.items()):
            kpid, kstart = bkey
            cur_st = worker_procs.get(kpid)
            if cur_st is None or int(cur_st.get("starttime", 0)) != kstart or not pid_alive(kpid):
                pending_kills.pop(bkey, None)
                continue
            if now >= kill_deadline:
                _signal_pid_safe(kpid, _SIGKILL)
                pending_kills.pop(bkey, None)

        if not win_probe_ok:
            return False
        bridge_track: dict[tuple[int, int], dict[str, Any]] = tstate["bridge_track"]
        active_keys: set[tuple[int, int]] = set()
        for pid, st in worker_procs.items():
            if st["comm"].lower() not in BRIDGE_NAMES:
                continue
            bkey = (pid, int(st.get("starttime", 0)))
            if bkey in pending_kills:
                continue
            active_keys.add(bkey)
            cur_cpu = st["utime"] + st["stime"]
            binfo = bridge_track.setdefault(bkey, {"flat_since": now, "prev_cpu": cur_cpu, "flat_ticks": 0})
            if (cur_cpu - binfo["prev_cpu"]) <= 5 and not log_grew and not fs_changed and scope_worker_count == 0:
                if binfo["flat_ticks"] == 0:
                    binfo["flat_since"] = now
                binfo["flat_ticks"] += 1
            else:
                binfo["flat_ticks"] = 0
                binfo["flat_since"] = now
            binfo["prev_cpu"] = cur_cpu
            if (now - binfo["flat_since"]) >= self.hung_bridge_sec and binfo["flat_ticks"] >= 2:
                tstate["bridge_rescues"] += 1
                if tstate["bridge_rescues"] > MAX_BRIDGE_RESCUES:
                    return True
                self.log_alert(
                    f"HUNG_BRIDGE_RESCUE ticket={ticket_id} bridge_pid={pid} "
                    f"comm={st['comm']} rescue={tstate['bridge_rescues']}/{MAX_BRIDGE_RESCUES}"
                )
                _signal_pid_safe(pid, signal.SIGTERM)
                # Non-blocking escalation: schedule SIGKILL across ticks without sleeping 2.0s in-tick.
                pending_kills[bkey] = now + 2.0
                bridge_track.pop(bkey, None)
        for stale in [bk for bk in bridge_track if bk not in active_keys]:
            bridge_track.pop(stale, None)
        return False

    def _read_exit_marker(self, ticket_id: str) -> dict[str, Any] | None:
        marker = self.active_dir / f"{ticket_id}.exit.json"
        if not marker.is_file():
            return None
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, json.JSONDecodeError):
            return None

    def _check_liveness_exits(self, ctx: TicketEvalContext) -> dict[str, Any] | None:
        ticket_id = str(ctx.meta["ticket_id"])
        root_pid = int(ctx.meta["pid"])
        expected_start = int(ctx.meta.get("proc_start_ticks", 0))
        root_stat = ctx.all_procs.get(root_pid)
        if root_stat is None and os.name == "nt" and not ctx.all_procs and root_pid > 0:
            if pid_alive(root_pid):
                actual_start = proc_start_ticks(root_pid) or 0
                if expected_start > 0 and actual_start > 0 and actual_start != expected_start:
                    self.log_alert(
                        f"EXITED_PID_REUSED ticket={ticket_id} pid={root_pid} "
                        f"expected_start={expected_start} actual_start={actual_start}"
                    )
                    self._unregister_ticket(ticket_id, ctx.meta_path)
                    return None
                return {
                    "pid": root_pid,
                    "comm": "",
                    "state": "R",
                    "ppid": 0,
                    "pgid": root_pid,
                    "utime": 0,
                    "stime": 0,
                    "starttime": actual_start,
                }
        if root_stat is None:
            marker = self._read_exit_marker(ticket_id)
            rc = marker.get("exit_code") if marker else "unknown"
            self.log_health(f"EXITED_CLEAN ticket={ticket_id} pid={root_pid} exit_code={rc}")
            self._unregister_ticket(ticket_id, ctx.meta_path)
            return None
        if expected_start > 0 and root_stat["starttime"] != expected_start:
            self.log_alert(
                f"EXITED_PID_REUSED ticket={ticket_id} pid={root_pid} "
                f"expected_start={expected_start} actual_start={root_stat['starttime']}"
            )
            self._unregister_ticket(ticket_id, ctx.meta_path)
            return None
        if root_stat["state"] == "Z":
            self.log_health(f"EXITED_ZOMBIE ticket={ticket_id} pid={root_pid}")
            self._unregister_ticket(ticket_id, ctx.meta_path)
            return None
        return root_stat

    def _track_log_and_fs(
        self,
        ctx: TicketEvalContext,
        tstate: dict[str, Any],
    ) -> tuple[int, bool, bool]:
        ticket_id = str(ctx.meta["ticket_id"])
        log_path = Path(ctx.meta["log_file"]) if ctx.meta.get("log_file") else None
        log_size = 0
        if log_path and log_path.exists():
            try:
                log_size = log_path.stat().st_size
            except OSError:
                log_size = 0
        log_grew = log_size > tstate["prev_log_size"]
        usage_path = Path(ctx.meta["usage_file"]) if ctx.meta.get("usage_file") else None
        if usage_path and usage_path.exists():
            try:
                u_mtime = usage_path.stat().st_mtime
                prev_u = float(tstate.get("prev_usage_mtime", 0.0))
                if u_mtime > prev_u and prev_u > 0.0:
                    log_grew = True
                tstate["prev_usage_mtime"] = max(prev_u, u_mtime)
            except OSError:
                pass
        if log_grew:
            tstate["last_output_epoch"] = ctx.now
        tstate["prev_log_size"] = log_size

        wt = Path(ctx.meta["worktree"]) if ctx.meta.get("worktree") else None
        mirror = Path(ctx.meta["mirror_dir"]) if ctx.meta.get("mirror_dir") else None
        timeout = FS_WALK_TIMEOUT_SEC if ctx.fs_deadline is None else max(0.0, ctx.fs_deadline - time.monotonic())
        bounds = list(ctx.meta.get("owns") or []) + list(ctx.meta.get("shared_edits") or [])
        if bounds or ctx.meta.get("is_supervisor"):
            bounds.extend(["Saved/Logs", "Saved/Previews", "Saved/Automation", "Saved/PlaytestCaptures"])
        fs_mtime, fs_log_bytes, fs_timeout = walk_fs_signature(
            wt, mirror, timeout_sec=timeout, skip_paths={self.wd_dir}, bounds=bounds,
        )
        was_degraded = tstate["fs_probe_timed_out"]
        tstate["fs_probe_timed_out"] = fs_timeout
        if fs_timeout:
            tstate["fs_probe_failures"] += 1
            if not was_degraded:
                self.log_alert(f"WARN_PROBE_TIMEOUT probe=fs_walk ticket={ticket_id} run_id={tstate['run_id']}")
            # Partial byte totals are not comparable. Newer observed files still prove progress.
            previous = tstate.get("partial_mtime", tstate["prev_fs_sig"][0])
            tstate["partial_mtime"] = max(previous, fs_mtime)
            changed = fs_mtime > previous > 0.0
            if changed:
                tstate["last_fs_epoch"] = ctx.now
                tstate["zero_fs_warned"] = False
            return log_size, log_grew, changed
        if was_degraded:
            # The blind interval cannot establish inactivity; restart the FS-only timer.
            tstate["last_fs_epoch"] = ctx.now
            tstate["zero_fs_warned"] = False
            tstate.pop("partial_mtime", None)
        tstate["last_fs_probe_success_epoch"] = ctx.now
        tstate["fs_probe_failures"] = 0
        fs_sig = (fs_mtime, fs_log_bytes)
        fs_changed = fs_sig != tstate["prev_fs_sig"] and tstate["prev_fs_sig"] != (0.0, 0)
        tstate["prev_fs_sig"] = fs_sig
        if fs_changed:
            tstate["last_fs_epoch"] = ctx.now
            tstate["zero_fs_warned"] = False
        return log_size, log_grew, fs_changed

    def _track_windows_scope_progress(
        self,
        win_scope: str,
        win_grouped: dict[str, list[dict[str, Any]]],
        tstate: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], bool]:
        scope_workers = win_grouped.get(win_scope, []) if win_scope != "none" else []
        cur_pids = {w["pid"] for w in scope_workers}
        cur_cpu = {w["pid"]: w["cpu"] for w in scope_workers}
        cpu_delta = sum(
            max(0.0, cur_cpu[pid] - tstate["prev_win_cpu"].get(pid, cur_cpu[pid])) for pid in cur_cpu
        )
        pidset_changed = cur_pids != tstate["prev_win_pids"] and (bool(cur_pids) or bool(tstate["prev_win_pids"]))
        tstate["prev_win_pids"] = cur_pids
        tstate["prev_win_cpu"] = cur_cpu
        progressed = win_scope != "none" and (cpu_delta >= WIN_CPU_DELTA_THRESHOLD or pidset_changed)
        return scope_workers, progressed

    def _has_active_children(self, ctx: TicketEvalContext) -> bool:
        ticket_id = str(ctx.meta.get("ticket_id", ""))
        is_supervisor = bool(ctx.meta.get("is_supervisor")) or ticket_id == "ORCHESTRATOR"
        if not is_supervisor:
            return False
        my_version = str(ctx.meta.get("version", ""))
        for other in ctx.active_metas:
            other_id = str(other.get("ticket_id", ""))
            if not other_id or other_id == ticket_id:
                continue
            other_ver = str(other.get("version", ""))
            if my_version and other_ver and other_ver != my_version:
                continue
            other_pid = int(other.get("pid", 0) or 0)
            if other_pid > 0 and (other_pid in ctx.all_procs or pid_alive(other_pid)):
                return True
        return False

    def _check_breach_reason(
        self,
        ctx: TicketEvalContext,
        tstate: dict[str, Any],
        log_size: int,
        has_active_children: bool = False,
        active_progress: bool = False,
    ) -> str | None:
        if log_size > MAX_LOG_BYTES_DEFAULT:
            return "LIVELOCK_LOG_FLOOD"
        if has_active_children:
            return None
        dispatch_epoch = float(ctx.meta.get("dispatch_epoch", ctx.now))
        stall_sec = int(ctx.meta.get("stall_sec", 600))
        max_wall_sec = int(ctx.meta.get("max_wall_sec", 3600))
        is_authoring = bool(ctx.meta.get("is_authoring", True))
        if max_wall_sec > 0:
            elapsed = ctx.now - dispatch_epoch
            effective_wall = float(tstate.get("effective_max_wall_sec", max_wall_sec))
            hard_wall = max_wall_sec * WALL_EXTENSION_MAX_MULT
            if elapsed > effective_wall:
                if active_progress and elapsed <= hard_wall and effective_wall < hard_wall:
                    new_wall = min(hard_wall, max(elapsed, effective_wall) + WALL_EXTENSION_STEP_SEC)
                    tstate["effective_max_wall_sec"] = new_wall
                    self.log_alert(
                        f"WARN_WALL_EXTENDED ticket={ctx.meta['ticket_id']} "
                        f"elapsed_s={int(elapsed)} new_max_wall_s={int(new_wall)}"
                    )
                else:
                    return "LIVELOCK_MAX_WALL"
        fs_idle = ctx.now - tstate["last_fs_epoch"]
        fs_probe_ok = not tstate.get("fs_probe_timed_out", False)
        if is_authoring and fs_probe_ok and fs_idle >= 3 * stall_sec:
            return "LIVELOCK_NO_FS_PROGRESS"
        if is_authoring and fs_probe_ok and fs_idle >= 2 * stall_sec and not tstate["zero_fs_warned"]:
            tstate["zero_fs_warned"] = True
            self.log_alert(f"WARN_ZERO_FS_PROGRESS ticket={ctx.meta['ticket_id']} fs_idle_s={int(fs_idle)}")
        if (ctx.now - tstate["last_progress_epoch"]) >= stall_sec:
            return "STALL_TIMEOUT"
        return None

    def _evaluate_ticket(self, ctx: TicketEvalContext) -> dict[str, Any] | None:
        root_stat = self._check_liveness_exits(ctx)
        if root_stat is None:
            return None

        ticket_id = str(ctx.meta["ticket_id"])
        root_pid = int(ctx.meta["pid"])
        pgid = int(ctx.meta.get("pgid", 0))
        run_id = str(ctx.meta.get("run_id", ""))
        tstate = self._init_ticket_state(ticket_id, ctx.now, run_id)
        tree = discover_ticket_tree(
            root_pid,
            pgid,
            run_id,
            ctx.all_procs,
            env_run_id_cache=self._proc_run_id_cache,
        )
        harness_pids, worker_procs = self._split_harness_and_workers(root_pid, tree)

        stopped_pids = [p for p, st in tree.items() if st["state"] in ("T", "t")]
        tstate["stopped_streak"] = tstate["stopped_streak"] + 1 if stopped_pids else 0
        if stopped_pids and tstate["stopped_streak"] >= 2:
            self.log_alert(f"WARN_STOPPED_PROC ticket={ticket_id} pids={stopped_pids} streak={tstate['stopped_streak']}")

        delta_worker_cpu = self._compute_worker_cpu_delta(worker_procs, tstate)
        log_size, log_grew, fs_changed = self._track_log_and_fs(ctx, tstate)
        win_scope = str(ctx.meta.get("win_worker_scope", "none"))
        scope_workers, win_progressed = self._track_windows_scope_progress(win_scope, ctx.win_grouped, tstate)
        elapsed_now = ctx.now - float(ctx.meta.get("dispatch_epoch", ctx.now))
        stall_sec_now = int(ctx.meta.get("stall_sec", 600))
        allow_io = int(ctx.meta.get("allow_agy_io_no_desc", 0)) == 1 or elapsed_now < stall_sec_now
        io_progressed = self._compute_harness_io_progress(harness_pids, len(worker_procs), allow_io, tstate, ctx.now)
        has_active_children = self._has_active_children(ctx)
        if delta_worker_cpu > 0 or log_grew or fs_changed or win_progressed or io_progressed or has_active_children:
            tstate["last_progress_epoch"] = ctx.now

        if self._rescue_hung_bridges(
            ticket_id, worker_procs, tstate, (ctx.now, log_grew, fs_changed, len(scope_workers), ctx.win_probe_ok)
        ):
            self._terminate_ticket(
                TeardownRequest("STALL_HUNG_BRIDGE_CAP", ctx.meta, ctx.meta_path, tstate, tree, ctx.win_grouped, ctx.active_metas)
            )
            return None

        log_path = Path(ctx.meta["log_file"]) if ctx.meta.get("log_file") else None
        pattern_alerts = self._scan_log_tail(ticket_id, log_path, tstate, ctx.now) if log_path else []
        active_progress = (
            (ctx.now - tstate["last_progress_epoch"]) < 120.0
            and (delta_worker_cpu > 0 or len(scope_workers) > 0 or (ctx.now - tstate["last_fs_epoch"]) < 180.0 or log_grew)
        )
        breach = self._check_breach_reason(
            ctx, tstate, log_size, has_active_children=has_active_children, active_progress=active_progress
        )
        if breach:
            self._terminate_ticket(
                TeardownRequest(breach, ctx.meta, ctx.meta_path, tstate, tree, ctx.win_grouped, ctx.active_metas)
            )
            return None

        return {
            "pid": root_pid,
            "pgid": pgid,
            "run_id": run_id,
            "version": str(ctx.meta.get("version") or ""),
            "branch": str(ctx.meta.get("branch") or ""),
            "profile": ctx.meta.get("profile", "UNKNOWN"),
            "state": root_stat["state"],
            "harness_count": len(harness_pids),
            "desc_count": len(worker_procs),
            "elapsed_sec": int(ctx.now - float(ctx.meta.get("dispatch_epoch", ctx.now))),
            "idle_sec": int(ctx.now - tstate["last_progress_epoch"]),
            "fs_idle_sec": int(ctx.now - tstate["last_fs_epoch"]),
            "fs_probe_ok": not tstate["fs_probe_timed_out"],
            "fs_probe_timed_out": tstate["fs_probe_timed_out"],
            "last_fs_probe_success_epoch": tstate["last_fs_probe_success_epoch"],
            "fs_probe_failures": tstate["fs_probe_failures"],
            "log_bytes": log_size,
            "delta_worker_cpu": delta_worker_cpu,
            "win_scope_workers": len(scope_workers),
            "bridge_rescues": tstate["bridge_rescues"],
            "pattern_alerts": pattern_alerts,
        }

    def _track_orphan_windows_workers(
        self,
        active_count: int,
        all_headless_win: list[dict[str, Any]],
    ) -> None:
        cur_cpu = {w["pid"]: w["cpu"] for w in all_headless_win}
        if active_count == 0 and all_headless_win:
            flat = all(
                abs(cur_cpu[pid] - self.prev_global_win_cpu.get(pid, -1.0)) < WIN_CPU_DELTA_THRESHOLD
                for pid in cur_cpu
            )
            self.orphan_win_streak = self.orphan_win_streak + 1 if flat else 0
            if self.orphan_win_streak == 4:
                names = sorted({w["name"] for w in all_headless_win})
                self.log_alert(f"WARN_ORPHAN_WIN_WORKER count={len(all_headless_win)} names={names}")
        else:
            self.orphan_win_streak = 0
        self.prev_global_win_cpu = cur_cpu

    def run_tick(self) -> dict[str, Any]:
        tick_start = time.monotonic()
        now = time.time()
        self.heartbeat_seq += 1

        active_entries = self._load_active_tickets()
        active_metas = [m for _, m in active_entries]
        mirror_paths = [Path(m["mirror_dir"]) for m in active_metas if m.get("mirror_dir")]
        self._check_disk_space(mirror_paths)

        all_procs = scan_all_procs()
        if (
            not active_entries
            and self._last_win_worker_count == 0
            and self._last_ps_probe_epoch > 0.0
            and (now - self._last_ps_probe_epoch) < IDLE_PS_PROBE_INTERVAL_SEC
        ):
            win_grouped, win_timeout, win_err = {"ue": [], "dcc": [], "crash": []}, False, ""
        else:
            custom_patterns = (
                self.ue_worker_names != UE_WORKER_NAMES
                or self.ue_worker_prefixes != UE_WORKER_PREFIXES
                or self.dcc_worker_names != DCC_WORKER_NAMES
            )
            if custom_patterns:
                win_grouped, win_timeout, win_err = query_windows_workers(
                    ue_names=self.ue_worker_names,
                    ue_prefixes=self.ue_worker_prefixes,
                    dcc_names=self.dcc_worker_names,
                )
            else:
                win_grouped, win_timeout, win_err = query_windows_workers()
            self._last_ps_probe_epoch = now
        win_probe_ok = not win_timeout and not win_err
        if win_timeout:
            self.log_alert(f"WARN_PROBE_TIMEOUT probe=powershell_workers err={win_err}")
        if win_probe_ok:
            self._handle_crash_dialogs(win_grouped["crash"])

        tickets_telemetry: dict[str, Any] = {}
        # One shared FS budget per tick, not one full timeout per worker. Reserve time for telemetry.
        deadline = min(tick_start + self.interval_sec * 0.8, time.monotonic() + FS_WALK_TIMEOUT_SEC)
        for index, (meta_path, meta) in enumerate(active_entries):
            start = time.monotonic()
            share = max(0.0, deadline - start) / (len(active_entries) - index)
            ctx = TicketEvalContext(meta_path, meta, now, all_procs, win_grouped, active_metas,
                                    win_probe_ok=win_probe_ok, fs_deadline=start + share)
            telemetry = self._evaluate_ticket(ctx)
            if telemetry is not None:
                tickets_telemetry[str(meta["ticket_id"])] = telemetry

        # Prune per-ticket state for tickets that were removed externally and stale /proc environ cache entries.
        live_ticket_ids = set(tickets_telemetry.keys())
        for stale_tid in [tid for tid in self.ticket_state if tid not in live_ticket_ids]:
            self.ticket_state.pop(stale_tid, None)
        if self._proc_run_id_cache:
            live_proc_keys = {(pid, int(st.get("starttime", 0))) for pid, st in all_procs.items()}
            for stale_pk in [pk for pk in self._proc_run_id_cache if pk not in live_proc_keys]:
                self._proc_run_id_cache.pop(stale_pk, None)

        all_headless_win = win_grouped["ue"] + win_grouped["dcc"]
        self._last_win_worker_count = len(all_headless_win) + len(win_grouped["crash"])
        self._track_orphan_windows_workers(len(tickets_telemetry), all_headless_win)

        tick_ms = int((time.monotonic() - tick_start) * 1000)
        fs_degraded = [ticket for ticket, data in tickets_telemetry.items() if not data["fs_probe_ok"]]
        reasons = []
        if fs_degraded:
            reasons.append("fs_walk")
        if not win_probe_ok:
            reasons.append("powershell_workers")
        if tick_ms > self.interval_sec * 1000:
            reasons.append("tick_overrun")
        status = {
            "version": VERSION,
            "state": "RUNNING",
            "watchdog_pid": self.my_pid,
            "heartbeat_seq": self.heartbeat_seq,
            "updated_utc": utc_now_iso(),
            "tick_ms": tick_ms,
            "interval_sec": self.interval_sec,
            "disk_free_gb": self.disk_free_gb,
            "active_count": len(tickets_telemetry),
            "win_workers": len(all_headless_win),
            "win_names": sorted({w["name"] for w in all_headless_win}),
            "crash_dialogs": [w["name"] for w in win_grouped["crash"]],
            "win_probe_ok": win_probe_ok,
            "fs_probe_ok": not fs_degraded,
            "fs_probe_degraded_count": len(fs_degraded),
            "fs_probe_degraded_tickets": fs_degraded,
            "degraded": bool(reasons),
            "degraded_reasons": reasons,
            "alerts_count": self.alerts_count,
            "tickets": tickets_telemetry,
        }
        atomic_write_json(self.status_path, status)
        self.log_health(
            f"TICK seq={self.heartbeat_seq} active={len(tickets_telemetry)} "
            f"win_workers={len(all_headless_win)} crash={len(win_grouped['crash'])} "
            f"tick_ms={tick_ms} win_probe_ok={win_probe_ok} degraded={bool(reasons)} fs_degraded={len(fs_degraded)}"
        )
        return status

    def write_stopped_status(self) -> None:
        try:
            prev = json.loads(self.status_path.read_text(encoding="utf-8")) if self.status_path.exists() else {}
        except (OSError, json.JSONDecodeError):
            prev = {}
        prev.update(
            {
                "version": VERSION,
                "state": "STOPPED",
                "watchdog_pid": self.my_pid,
                "heartbeat_seq": self.heartbeat_seq,
                "updated_utc": utc_now_iso(),
                "alerts_count": self.alerts_count,
            }
        )
        atomic_write_json(self.status_path, prev)
        self.log_health(f"STOPPED pid={self.my_pid} seq={self.heartbeat_seq}")

    def run_forever(self) -> int:
        sighup = getattr(signal, "SIGHUP", None)
        if sighup is not None:
            signal.signal(sighup, signal.SIG_IGN)

        def _stop_handler(_signum: int, _frame: Any) -> None:
            self.running = False
            self._stop_event.set()

        signal.signal(signal.SIGTERM, _stop_handler)
        signal.signal(signal.SIGINT, _stop_handler)

        self.acquire_singleton()
        self.log_health(f"STARTED version={VERSION} pid={self.my_pid} interval_sec={self.interval_sec}")
        try:
            while self.running and not self._stop_event.is_set():
                t0 = time.monotonic()
                try:
                    self.run_tick()
                except Exception as exc:
                    self.log_alert(f"WARN_TICK_EXCEPTION err={exc!r}")
                wait_sec = max(0.0, (t0 + self.interval_sec) - time.monotonic())
                if wait_sec > 0.0 and self.running:
                    self._stop_event.wait(timeout=wait_sec)
        finally:
            self.write_stopped_status()
            self._cleanup_pid_file_if_owned()
            if self._lock_stack is not None:
                try:
                    self._lock_stack.close()
                except OSError:
                    pass
                self._lock_stack = None
        return 0


def check_watchdog_health(repo_root: Path, min_version: str = "5.1.0") -> tuple[bool, str, dict[str, Any]]:
    """Inspect watchdog.pid and status.json to verify a live, fresh, up-to-date daemon."""
    wd_dir = orchestrator_runtime_dir(repo_root)
    status_path = wd_dir / "status.json"
    pid_path = wd_dir / "watchdog.pid"
    if not status_path.is_file() or not pid_path.is_file():
        return False, "watchdog status.json or watchdog.pid missing", {}
    try:
        status = json.loads(status_path.read_text(encoding="utf-8"))
        parts = pid_path.read_text(encoding="utf-8").strip().split()
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"unreadable watchdog state: {exc}", {}
    if not parts or not parts[0].isdigit():
        return False, "invalid watchdog.pid", status
    pid = int(parts[0])
    if not pid_alive(pid):
        return False, f"watchdog pid {pid} is not alive", status
    if len(parts) >= 2 and parts[1].isdigit():
        expected_start = int(parts[1])
        if expected_start > 0 and not pid_matches_identity(pid, expected_start):
            return False, f"watchdog pid {pid} was reused", status
    if status.get("state") != "RUNNING":
        return False, f"watchdog state is {status.get('state')}", status
    ver = str(status.get("version", "0.0.0"))
    if _version_tuple(ver) < _version_tuple(min_version):
        return False, f"watchdog version {ver} < {min_version}", status
    updated = _parse_iso_utc(str(status.get("updated_utc", "")))
    interval = max(1, int(status.get("interval_sec", DEFAULT_INTERVAL_SEC)))
    if updated is None or (time.time() - updated) > (2 * interval + 5):
        return False, f"watchdog heartbeat stale (updated_utc={status.get('updated_utc')})", status
    health = "degraded" if status.get("degraded") else "healthy"
    return True, f"{health} v{ver} pid={pid} active={status.get('active_count', 0)}", status


def ensure_watchdog_running(repo_root: Path, interval_sec: int, hung_bridge_sec: int) -> int:
    """Verify a healthy v5.1+ daemon is running, or launch/upgrade it detached."""
    ok, msg, _ = check_watchdog_health(repo_root)
    if ok:
        print(f"WATCHDOG_OK: {msg}")
        return 0
    wd_dir = orchestrator_runtime_dir(repo_root)
    wd_dir.mkdir(parents=True, exist_ok=True)
    stderr_log = wd_dir / "daemon.stderr"
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "run",
        "--repo-root",
        str(repo_root),
        "--interval",
        str(interval_sec),
        "--hung-bridge-sec",
        str(hung_bridge_sec),
    ]
    with stderr_log.open("a", encoding="utf-8") as err_fh:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=err_fh,
            start_new_session=True,
            close_fds=True,
        )
    deadline = time.monotonic() + 18.0
    while time.monotonic() < deadline:
        ok, msg, _ = check_watchdog_health(repo_root)
        if ok:
            print(f"WATCHDOG_STARTED: {msg}")
            return 0
        time.sleep(0.25)
    print(f"ERROR: Watchdog failed to report healthy heartbeat ({msg}).", file=sys.stderr)
    return 1


def stop_watchdog(repo_root: Path) -> int:
    """Stop the live watchdog daemon cleanly via SIGTERM."""
    pid_path = orchestrator_runtime_dir(repo_root) / "watchdog.pid"
    if not pid_path.is_file():
        print("WATCHDOG_STOPPED: no watchdog.pid present")
        return 0
    parts = pid_path.read_text(encoding="utf-8").strip().split()
    if not parts or not parts[0].isdigit():
        print("WATCHDOG_STOPPED: empty watchdog.pid")
        return 0
    pid = int(parts[0])
    if not pid_alive(pid):
        print(f"WATCHDOG_STOPPED: pid {pid} already exited")
        return 0
    if len(parts) >= 2 and parts[1].isdigit():
        expected_start = int(parts[1])
        if expected_start > 0 and not pid_matches_identity(pid, expected_start):
            print(f"WATCHDOG_STOPPED: pid {pid} reused by unrelated process")
            return 0
    terminate_process_tree(pid, grace_sec=5.0)
    print(f"WATCHDOG_STOPPED: terminated pid {pid}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Agent Workflow Monitor Sub-Agent Watchdog Daemon v5.1")
    parser.add_argument(
        "command",
        nargs="?",
        default="run",
        choices=("run", "ensure", "status", "stop"),
        help="Daemon lifecycle command (default: run)",
    )
    parser.add_argument("--repo-root", type=Path, default=None, help="Repository root path")
    parser.add_argument(
        "--interval",
        type=int,
        default=int(os.environ.get("INTERVAL_SEC", DEFAULT_INTERVAL_SEC)),
        help="Tick interval in seconds (default: 30)",
    )
    parser.add_argument(
        "--hung-bridge-sec",
        type=int,
        default=int(os.environ.get("HUNG_BRIDGE_SEC", DEFAULT_HUNG_BRIDGE_SEC)),
        help="Hung WSL2->Windows bridge rescue threshold in seconds (default: 120)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    repo_root = find_repo_root(args.repo_root)
    if args.command == "ensure":
        return ensure_watchdog_running(repo_root, args.interval, args.hung_bridge_sec)
    if args.command == "stop":
        return stop_watchdog(repo_root)
    if args.command == "status":
        ok, msg, status = check_watchdog_health(repo_root)
        print(json.dumps({"healthy": ok, "message": msg, "status": status}, indent=2))
        return 0 if ok else 1
    daemon = WatchdogDaemon(repo_root=repo_root, interval_sec=args.interval, hung_bridge_sec=args.hung_bridge_sec)
    return daemon.run_forever()


if __name__ == "__main__":
    raise SystemExit(main())
