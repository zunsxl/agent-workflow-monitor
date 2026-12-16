#!/usr/bin/env python3
"""Persistence Pipeline backend engine.

Implements the PR-driven Persistence pipeline (separate from the Standard
Spec/Orchestrator pipeline):
  Auto PR Watcher: Automatically polls open GitHub pull requests; any open PR
    whose title contains `[PERSISTENCE]` is grabbed (checked out) and
    immediately activates the pipeline.
  Stage 1: Orchestrator (supervises Stages 2-5 and spawns Remediation on any issue)
  Stage 2: Deterministic Quality Gates (quality-gates/run_gates.py, verify-all.sh, or repo tests)
  Stage 3: Art Reviewer (pi-profile art-reviewer)
  Stage 4: Code Review (pi-profile code-reviewer)
  Stage 5: Release (Merge PR, Build & GitHub Release)
  + Remediation tasks (REM-N) spawned automatically by Orchestrator or manually on failure.
"""

from __future__ import annotations

import codecs
import collections
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

BUNDLED_SKILL = SCRIPT_DIR.parent / "skills" / "codex-persistent-exec"
sys.path.insert(0, str(BUNDLED_SKILL / "scripts"))
import codex_guard  # noqa: E402

try:
    import common as orch_common  # noqa: E402
except Exception:  # pragma: no cover
    orch_common = None

PIPELINE_ID = "persistence"
PIPELINE_NAME = "Persistence"

ORCHESTRATOR_STAGE_ID = "orchestrator"
QUALITY_GATES_STAGE_ID = "quality-gates"
ART_REVIEWER_STAGE_ID = "art-reviewer"
CODE_REVIEW_STAGE_ID = "code-review"
RELEASE_STAGE_ID = "release"

# Positional stage ID aliases (Stages 1..5)
STAGE1_ID = ORCHESTRATOR_STAGE_ID
STAGE2_ID = QUALITY_GATES_STAGE_ID
STAGE3_ID = ART_REVIEWER_STAGE_ID
STAGE4_ID = CODE_REVIEW_STAGE_ID
STAGE5_ID = RELEASE_STAGE_ID

PR_TITLE_MARKER = "[PERSISTENCE]"
PR_POLL_INTERVAL_SECONDS = max(5.0, float(os.environ.get("PERSISTENCE_PR_POLL_SEC") or 30.0))

STAGE_SPECS: tuple[dict[str, Any], ...] = (
    {
        "id": ORCHESTRATOR_STAGE_ID,
        "index": 1,
        "name": "Orchestrator",
        "short_name": "Orchestrator",
        "skill": "Auto-activates on [PERSISTENCE] PRs · Supervises Gates, Art, Code, Remediation & Release",
        "role_key": None,
        "kind": "orchestrator",
    },
    {
        "id": QUALITY_GATES_STAGE_ID,
        "index": 2,
        "name": "Deterministic Quality Gates",
        "short_name": "Quality Gates",
        "skill": "quality-gates/run_gates.py",
        "role_key": None,
        "kind": "gates",
    },
    {
        "id": ART_REVIEWER_STAGE_ID,
        "index": 3,
        "name": "Art Reviewer",
        "short_name": "Art Reviewer",
        "skill": "pi-profile art-reviewer",
        "role_key": "art-reviewer",
        "kind": "review",
    },
    {
        "id": CODE_REVIEW_STAGE_ID,
        "index": 4,
        "name": "Code Review",
        "short_name": "Code Review",
        "skill": "pi-profile code-reviewer",
        "role_key": "code-reviewer",
        "kind": "review",
    },
    {
        "id": RELEASE_STAGE_ID,
        "index": 5,
        "name": "Release",
        "short_name": "Release",
        "skill": "Merge PR, Build & GitHub Release",
        "role_key": "release",
        "kind": "release",
    },
)

STAGE_IDS: tuple[str, ...] = tuple(s["id"] for s in STAGE_SPECS)
STAGE_SPEC_BY_ID: dict[str, dict[str, Any]] = {s["id"]: s for s in STAGE_SPECS}
POST_EXEC_STAGE_IDS: tuple[str, ...] = (QUALITY_GATES_STAGE_ID, ART_REVIEWER_STAGE_ID, CODE_REVIEW_STAGE_ID)
RELEASE_PREREQ_STAGE_IDS: tuple[str, ...] = (QUALITY_GATES_STAGE_ID, ART_REVIEWER_STAGE_ID, CODE_REVIEW_STAGE_ID)

THINKING_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "persistent")
DEFAULT_THINKING = "persistent"
DEFAULT_THREADS = 6
MIN_THREADS = 1
MAX_THREADS = 16
DEFAULT_MODEL = "gpt-6.3-astra"
# Permanently run Codex Remediation with danger-full-access sandbox
DEFAULT_SANDBOX = "danger-full-access"
DEFAULT_REMEDIATION_SOFT_MINUTES = 25
DEFAULT_REMEDIATION_HARD_MINUTES = 30
DEFAULT_MAX_REMEDIATION_PASSES = 2
MIN_REMEDIATION_PASSES = 0
MAX_REMEDIATION_PASSES = 5
DEFAULT_STAGE_REMEDIATION_PASSES: dict[str, int] = {
    QUALITY_GATES_STAGE_ID: DEFAULT_MAX_REMEDIATION_PASSES,
    ART_REVIEWER_STAGE_ID: DEFAULT_MAX_REMEDIATION_PASSES,
    CODE_REVIEW_STAGE_ID: DEFAULT_MAX_REMEDIATION_PASSES,
}
MAX_HISTORY_RUNS = 20
MAX_REMEDIATION_RECORDS = 30
GATE_TIMEOUT_SECONDS = 1800
REVIEW_TIMEOUT_SECONDS = 1800
RELEASE_TIMEOUT_SECONDS = 3600

PERSISTENCE_VALID_THINKING_LEVELS: tuple[str, ...] = ("off", "minimal", "low", "medium", "high", "xhigh", "max", "persistent")

PERSISTENCE_BUILTIN_ROLE_DEFAULTS: dict[str, dict[str, str]] = {
    "art-reviewer": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"},
    "code-reviewer": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"},
    "release": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"},
    "remediation": {"provider": "openai-codex", "model": DEFAULT_MODEL, "thinking": DEFAULT_THINKING},
}

PERSISTENCE_ROLE_ALIASES: dict[str, str] = {
    "art-reviewer": "art-reviewer",
    "art reviewer": "art-reviewer",
    "code-reviewer": "code-reviewer",
    "code-review": "code-reviewer",
    "code reviewer": "code-reviewer",
    "release": "release",
    "release-lock": "release",
    "release gate": "release",
    "remediation": "remediation",
}

ART_ASSET_EXTENSIONS: tuple[str, ...] = (
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tga", ".svg", ".ico", ".psd",
    ".exr", ".hdr", ".dds", ".ktx", ".ktx2", ".fbx", ".glb", ".gltf", ".obj", ".blend",
    ".uasset", ".umap", ".hlsl", ".hlsli", ".ush", ".usf", ".glsl", ".wgsl", ".shader",
    ".mat", ".mtl", ".css", ".scss", ".sass", ".less", ".html", ".ttf", ".otf", ".woff", ".woff2",
)
ART_ASSET_PATH_MARKERS: tuple[str, ...] = (
    "art/", "assets/", "textures/", "shaders/", "materials/", "models/", "meshes/",
    "sprites/", "icons/", "images/", "img/", "ui/", "hud/", "styles/", "themes/", "vfx/",
)

_LOCK = threading.RLock()
_ACTIVE_RUNS: dict[str, dict[str, Any]] = {}
_PR_WATCH_STATUS: dict[str, dict[str, Any]] = {}


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_skill_dir() -> Path:
    env_dir = (os.environ.get("CODEX_PERSISTENT_EXEC_SKILL_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return BUNDLED_SKILL


def _bash() -> str:
    # CreateProcess searches System32 (WSL's bash.exe) before PATH. Use the
    # absolute Git Bash path so native project/prompt paths reach the wrapper.
    if os.name == "nt":
        git = shutil.which("git")
        if git:
            for parent in Path(git).parents:
                candidate = parent / "bin" / "bash.exe"
                if candidate.is_file():
                    return str(candidate)
    return shutil.which("bash") or "bash"


def get_skill_scripts() -> tuple[Path, Path]:
    skill_dir = resolve_skill_dir()
    scripts_dir = skill_dir / "scripts"
    return scripts_dir / "run-codex.sh", scripts_dir / "next-patch-version.sh"


def _pi_profile_command() -> list[str]:
    binary = (os.environ.get("PERSISTENCE_PI_PROFILE_BIN") or "").strip() or "pi-profile"
    if os.name == "nt":
        # Use the npm Bash shim rather than routing user-supplied argv via cmd.exe.
        path = Path(shutil.which(binary) or binary)
        suffix = path.suffix.lower()
        if suffix == ".cmd" and path.with_suffix("").is_file():
            return [_bash(), str(path.with_suffix(""))]
        if suffix == ".sh":
            return [_bash(), str(path)]
        if path.is_file() and suffix not in (".exe", ".com", ".bat", ".cmd"):
            try:
                with path.open("rb") as fh:
                    first_line = fh.readline(128)
                if first_line.startswith(b"#!"):
                    if b"python" in first_line.lower():
                        return [sys.executable, str(path)]
                    return [_bash(), str(path)]
            except OSError:
                pass
    return [binary]


def _clean_pi_env() -> dict[str, str]:
    env = dict(os.environ)
    if "/.pi-profile-switch/instances/" in env.get("PI_CODING_AGENT_DIR", ""):
        env.pop("PI_CODING_AGENT_DIR", None)
    for k in ("PI_SESSION_FILE", "PI_SESSION_ID", "PI_PROVIDER", "PI_MODEL", "PI_REASONING_LEVEL", "PI_CODING_AGENT", "AI_AGENT"):
        env.pop(k, None)
    path_val = env.get("PATH", "")
    if "/.pi-profile-switch/instances/" in path_val:
        env["PATH"] = os.pathsep.join(p for p in path_val.split(os.pathsep) if "/.pi-profile-switch/instances/" not in p)
    return env


def persistence_default_models_config_path() -> Path:
    """Isolated path where Persistence pipeline Default Models are persisted."""
    explicit = (os.environ.get("WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    std_explicit = (os.environ.get("WORKFLOW_DEFAULT_MODELS_FILE") or "").strip()
    if std_explicit:
        std_path = Path(std_explicit).expanduser()
        return std_path.with_name(f"{std_path.stem}.persistence{std_path.suffix or '.json'}")
    xdg = (os.environ.get("XDG_CONFIG_HOME") or "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "agent-workflow-monitor" / "persistence-default-models.json"


def load_persistence_default_models() -> dict[str, dict[str, str]]:
    """Load persisted Persistence-only Default Models (completely isolated from Standard)."""
    path = persistence_default_models_config_path()
    data = _read_json(path)
    raw_roles = data.get("roles", data) if isinstance(data, dict) else {}
    if not isinstance(raw_roles, dict):
        return {}
    result: dict[str, dict[str, str]] = {}
    for k, v in raw_roles.items():
        if not isinstance(v, dict):
            continue
        rk = PERSISTENCE_ROLE_ALIASES.get(str(k).strip().lower())
        if not rk:
            continue
        entry: dict[str, str] = {}
        prov = str(v.get("provider") or "").strip()
        mod = str(v.get("model") or "").strip()
        think = str(v.get("thinking") or "").strip().lower()
        if prov:
            entry["provider"] = prov
        if mod:
            entry["model"] = mod
        if think and think in PERSISTENCE_VALID_THINKING_LEVELS:
            entry["thinking"] = think
        if entry:
            result[rk] = entry
    return result


def get_builtin_persistence_default_models() -> dict[str, dict[str, str]]:
    return {rk: dict(cfg) for rk, cfg in PERSISTENCE_BUILTIN_ROLE_DEFAULTS.items()}


def get_effective_persistence_default_models() -> dict[str, dict[str, str]]:
    merged = get_builtin_persistence_default_models()
    saved = load_persistence_default_models()
    for rk, cfg in saved.items():
        if rk in merged:
            merged[rk].update(cfg)
        else:
            merged[rk] = dict(cfg)
    return merged


def save_persistence_default_models(
    roles_updates: dict[str, Any] | None = None,
    *,
    reset: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Persist or reset Persistence-only Default Models without touching Standard defaults."""
    with _LOCK:
        path = persistence_default_models_config_path()
        if reset:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                return 500, {"error": f"Failed to reset Persistence defaults: {exc}"}
            return 200, {
                "ok": True,
                "pipeline": PIPELINE_ID,
                "reset": True,
                "path": str(path),
                "saved_defaults": {},
                "updated_utc": _utc_now(),
            }

        if not isinstance(roles_updates, dict):
            return 400, {"error": "Expected 'roles' object mapping role keys to {provider, model, thinking}."}

        existing = load_persistence_default_models()
        merged: dict[str, dict[str, str]] = {rk: dict(cfg) for rk, cfg in existing.items()}

        for raw_role, cfg in roles_updates.items():
            rk = PERSISTENCE_ROLE_ALIASES.get(str(raw_role).strip().lower())
            if not rk:
                continue
            if cfg is None:
                merged.pop(rk, None)
                continue
            if not isinstance(cfg, dict):
                continue
            cur = dict(merged.get(rk) or PERSISTENCE_BUILTIN_ROLE_DEFAULTS.get(rk) or {})
            prov = str(cfg.get("provider") or "").strip()
            mod = str(cfg.get("model") or "").strip()
            think = str(cfg.get("thinking") or "").strip().lower()
            if prov:
                cur["provider"] = prov
            if mod:
                cur["model"] = mod
            if think:
                if think not in PERSISTENCE_VALID_THINKING_LEVELS:
                    return 400, {"error": f"Invalid thinking level '{think}' for {rk}."}
                cur["thinking"] = think
            if cur.get("provider") and cur.get("model") and cur.get("thinking"):
                merged[rk] = {
                    "provider": cur["provider"],
                    "model": cur["model"],
                    "thinking": cur["thinking"],
                }

        updated_utc = _utc_now()
        payload = {
            "schemaVersion": 1,
            "pipeline": PIPELINE_ID,
            "updated_utc": updated_utc,
            "roles": merged,
        }
        try:
            _write_json_atomic(path, payload)
        except OSError as exc:
            return 500, {"error": f"Failed to persist Persistence defaults: {exc}"}

        return 200, {
            "ok": True,
            "pipeline": PIPELINE_ID,
            "reset": False,
            "path": str(path),
            "saved_defaults": merged,
            "updated_utc": updated_utc,
        }


def _resolve_role_model(role_key: str) -> dict[str, str]:
    rk = PERSISTENCE_ROLE_ALIASES.get(str(role_key or "").strip().lower(), role_key)
    eff = get_effective_persistence_default_models()
    if rk in eff:
        return dict(eff[rk])
    return {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"}


class _WindowsJob:
    """Stop the whole MSYS process tree even if an intermediate Bash PID exits."""

    def __init__(self, proc: subprocess.Popen):
        import ctypes
        from ctypes import wintypes

        class _JobBasicAccountingInfo(ctypes.Structure):
            _fields_ = [
                ("TotalUserTime", ctypes.c_int64),
                ("TotalKernelTime", ctypes.c_int64),
                ("ThisPeriodTotalUserTime", ctypes.c_int64),
                ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                ("TotalPageFaultCount", wintypes.DWORD),
                ("TotalProcesses", wintypes.DWORD),
                ("ActiveProcesses", wintypes.DWORD),
                ("TotalTerminatedProcesses", wintypes.DWORD),
            ]

        self._ctypes = ctypes
        self._info_cls = _JobBasicAccountingInfo
        self._lock = threading.Lock()
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
        self.kernel.CreateJobObjectW.restype = wintypes.HANDLE
        self.kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        self.kernel.AssignProcessToJobObject.restype = wintypes.BOOL
        self.kernel.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
        self.kernel.TerminateJobObject.restype = wintypes.BOOL
        self.kernel.QueryInformationJobObject.argtypes = (
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        )
        self.kernel.QueryInformationJobObject.restype = wintypes.BOOL
        self.kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        self.kernel.CloseHandle.restype = wintypes.BOOL
        raw_handle = self.kernel.CreateJobObjectW(None, None)
        self.handle = wintypes.HANDLE(raw_handle) if raw_handle else None
        if self.handle and not self.kernel.AssignProcessToJobObject(self.handle, wintypes.HANDLE(int(proc._handle))):
            self.close()  # restrictive host job; fall back to taskkill

    def terminate(self) -> bool:
        with self._lock:
            return bool(self.handle and self.kernel.TerminateJobObject(self.handle, 1))

    def active_processes(self) -> int:
        with self._lock:
            if not self.handle:
                return 0
            info = self._info_cls()
            if not self.kernel.QueryInformationJobObject(
                self.handle, 1, self._ctypes.byref(info), self._ctypes.sizeof(info), None
            ):
                return 0
            return int(info.ActiveProcesses)

    def wait_empty(self, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.active_processes() == 0:
                return
            time.sleep(0.02)

    def close(self) -> None:
        with self._lock:
            if self.handle:
                self.kernel.CloseHandle(self.handle)
                self.handle = None


def _windows_process_start(pid: int) -> str | None:
    """None = exited; empty = access denied. os.kill(pid, 0) kills on Windows!"""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = (
        wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    )
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return "" if ctypes.get_last_error() == 5 else None
    handle = wintypes.HANDLE(handle)
    try:
        times = (ctypes.c_ulonglong * 4)()
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(times, i * 8) for i in range(4))):
            return ""
        return None if times[1] else str(times[0])
    finally:
        kernel.CloseHandle(handle)


def _get_pid_starttime(pid: int | None) -> str:
    """Return kernel process start time ticks to guard against PID reuse."""
    if not pid or pid <= 0:
        return ""
    if os.name == "nt":
        return _windows_process_start(pid) or ""
    stat_path = Path(f"/proc/{int(pid)}/stat")
    try:
        raw = stat_path.read_text(encoding="utf-8", errors="replace")
        rparen = raw.rfind(")")
        if rparen < 0:
            return ""
        fields = raw[rparen + 2 :].split()
        # Field 22 in /proc/pid/stat is index 19 after the comm field
        return fields[19] if len(fields) > 19 else ""
    except OSError:
        return ""


def _pid_is_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        return _windows_process_start(pid) is not None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _pid_is_same_process(pid: int | None, expected_starttime: str = "") -> bool:
    if not _pid_is_alive(pid):
        return False
    if expected_starttime:
        cur_start = _get_pid_starttime(pid)
        if cur_start != expected_starttime:
            return False
    return True


def _terminate_pid(pid: int | None, grace_sec: float = 3.0, *, expected_starttime: str = "") -> None:
    if not pid or not _pid_is_same_process(pid, expected_starttime):
        return
    if os.name == "nt":
        # Terminating only bash leaves the guard, npm shim and Codex running.
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=10)
        except Exception:
            pass
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except Exception:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + grace_sec
    while time.time() < deadline and _pid_is_same_process(pid, expected_starttime):
        time.sleep(0.1)
    if _pid_is_same_process(pid, expected_starttime):
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except Exception:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def _state_dir(orch_dir: Path) -> Path:
    return orch_dir / "persistence"


def _state_file(orch_dir: Path) -> Path:
    return _state_dir(orch_dir) / "state.json"


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _safe_read_tail(path: Path | None, max_lines: int = 200, max_bytes: int = 131072) -> str:
    if path is None or not path.is_file():
        return ""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            raw = fh.read()
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        if len(lines) > max_lines:
            lines = lines[-max_lines:]
        return "\n".join(lines)
    except OSError:
        return ""


def _safe_read_text(path: Path | None, max_bytes: int = 65536) -> str:
    if path is None or not path.is_file():
        return ""
    try:
        with path.open("rb") as stream:
            raw = stream.read(max_bytes + 1)
        if len(raw) > max_bytes:
            decoder = codecs.getincrementaldecoder("utf-8-sig")(errors="replace")
            text = decoder.decode(raw[:max_bytes], final=False)
            skipped = path.stat().st_size - max_bytes + len(decoder.getstate()[0])
            return text + f"\n\n[Truncated {skipped} bytes]"
        return raw.decode("utf-8-sig", errors="replace").strip()
    except OSError:
        return ""


def _discover_run_files(run_log_dir: Path | None) -> tuple[Path | None, Path | None]:
    if run_log_dir is None or not run_log_dir.is_dir():
        return None, None
    raw_logs = sorted(run_log_dir.glob("run-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    last_msgs = sorted(run_log_dir.glob("run-*.last.md"), key=lambda p: p.stat().st_mtime, reverse=True)
    return (raw_logs[0] if raw_logs else None), (last_msgs[0] if last_msgs else None)


def _extract_session_id_from_log(log_path: Path | None) -> str:
    return codex_guard.extract_session_id(log_path)


def is_persistence_pr_title(title: str) -> bool:
    """Return True if the pull request title contains the [PERSISTENCE] marker."""
    return PR_TITLE_MARKER.lower() in str(title or "").lower()


def _format_active_pr_context(active_pr: dict[str, Any] | None) -> str:
    if not isinstance(active_pr, dict) or not active_pr.get("number"):
        return ""
    lines = [f"Pull Request #{active_pr['number']}: {active_pr.get('title') or ''}"]
    if active_pr.get("url"):
        lines.append(f"URL: {active_pr['url']}")
    hb = str(active_pr.get("head_branch") or "")
    bb = str(active_pr.get("base_branch") or "")
    if hb:
        lines.append(f"Branch: {hb} -> {bb or 'main'}")
    body = str(active_pr.get("body") or "").strip()
    if body:
        lines.append("")
        lines.append(body[:8000])
    return "\n".join(lines).strip()


def build_remediation_prompt(
    *,
    source_stage: str,
    findings_text: str,
    original_goal: str = "",
    pass_number: int = 1,
) -> str:
    stage_label = STAGE_SPEC_BY_ID.get(source_stage, {}).get("name", source_stage)
    goal_block = f"Pull Request Context:\n{original_goal.strip()}\n\n" if original_goal.strip() else ""
    return (
        "<goal>\n"
        f"Remediation Pass #{pass_number} for Persistence Pipeline stage `{source_stage}` ({stage_label}).\n\n"
        f"{goal_block}"
        f"The `{stage_label}` stage reported the following blocking issues / findings:\n\n"
        "```\n"
        f"{findings_text.strip()[:16000]}\n"
        "```\n\n"
        "Fix every valid finding cleanly at the root cause without weakening tests or disabling checks.\n"
        f"Time budget: You have a {DEFAULT_REMEDIATION_SOFT_MINUTES}-minute time budget.\n"
        "</goal>\n\n"
        "<constraints>\n"
        "- Do NOT run `git commit`, `git push`, `git tag`, or switch branches. Leave fixes uncommitted "
        "in the working tree so the Persistence Orchestrator commits and pushes them cleanly.\n"
        "- Re-run the relevant tests/gates before finishing and record exact results.\n"
        "</constraints>\n\n"
        "<final_report>\n"
        "Summarize:\n"
        "1. Each finding resolved\n"
        "2. Files changed\n"
        "3. Verification results\n"
        "</final_report>\n"
    )


def parse_kv_output(stdout_text: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in (stdout_text or "").lstrip("\ufeff").splitlines():
        if line.strip() == "--- LAST MESSAGE ---":
            break
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if re.fullmatch(r"[A-Z0-9_]+", key):
            if key in ("STATUS", "EXIT_CODE") and key in parsed:
                # Ambiguous or concatenated reports must not authorize git side effects.
                parsed[key] = ""
            else:
                parsed[key] = val.strip()
    return parsed


def _invoke_codex(cmd: list[str], project_dir: Path, orch_dir: Path, active: dict[str, Any],
                  *, rem_id: str) -> tuple[int, dict[str, str], str]:
    """Require a complete wrapper result, not just a successful shell exit."""
    proc = None
    try:
        with _LOCK:
            st = _load_project_state(orch_dir)
            rec = next((r for r in st["remediations"] if isinstance(r, dict) and r.get("id") == rem_id), None)
            if rec is None or active.get("stop_requested"):
                return 1, {}, "Run cancelled before launch."
            # A descendant can keep inherited pipes open long after a wrapper
            # crash. Wait on the actual wrapper, and retain both streams on disk.
            log_dir = Path(rec["run_log_dir"])
            out_path = log_dir / "wrapper.stdout.log"
            err_path = log_dir / "wrapper.stderr.log"
            with out_path.open("wb") as out, err_path.open("wb") as err:
                proc = subprocess.Popen(
                    cmd, cwd=str(project_dir), stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                    start_new_session=True, env={**os.environ, "CODEX_WRAPPER_PYTHON": sys.executable},
                )
            active["proc"] = proc
            if os.name == "nt":
                active["job"] = _WindowsJob(proc)
            rec.update(pid=proc.pid, pid_starttime=_get_pid_starttime(proc.pid))
            _save_project_state(orch_dir, st)
        rc = proc.wait()
        stdout = _safe_read_text(out_path, max_bytes=131072)
        stderr = _safe_read_tail(err_path, max_lines=60)
    except Exception as exc:
        job = active.get("job")
        if job:
            job.terminate()
        if proc is not None and proc.poll() is None:
            _terminate_pid(proc.pid)
            proc.wait()
        return 1, {}, f"Codex wrapper failed: {exc}"
    finally:
        with _LOCK:
            active["proc"] = None
            job = active.pop("job", None)
            if job:
                job.close()

    kv = parse_kv_output(stdout)
    status = kv.get("STATUS")
    valid = ((status == "ok" and rc == 0) or (status == "timeout" and rc in (124, 137))
             or (status == "error" and rc > 0))
    if not valid or kv.get("EXIT_CODE") != str(rc):
        # Preserve paths and session for recovery, but never authorize Git/PR
        # side effects or an automatic retry on a broken wrapper protocol.
        kv.pop("STATUS", None)
        diagnostic = (stderr or stdout or "").strip()[-1600:]
        return rc, kv, f"Missing or inconsistent Codex wrapper result (exit {rc}). {diagnostic}".strip()
    return rc, kv, (stderr or "").strip()


def _run_cmd(cmd: list[str], cwd: Path, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True, encoding="utf-8", errors="replace",
        timeout=timeout,
    )


def _git_branch_and_base(project_dir: Path, active_pr: dict[str, Any] | None = None) -> tuple[str, str]:
    branch = ""
    base = ""
    if isinstance(active_pr, dict):
        branch = str(active_pr.get("head_branch") or "")
        base = str(active_pr.get("base_branch") or "")
    try:
        p = _run_cmd(["git", "-C", str(project_dir), "rev-parse", "--abbrev-ref", "HEAD"], cwd=project_dir, timeout=15)
        if p.returncode == 0 and p.stdout.strip() and p.stdout.strip() != "HEAD":
            branch = p.stdout.strip()
    except Exception:
        pass
    if not base:
        try:
            p = _run_cmd(
                ["git", "-C", str(project_dir), "symbolic-ref", "refs/remotes/origin/HEAD"],
                cwd=project_dir,
                timeout=15,
            )
            if p.returncode == 0 and p.stdout.strip():
                base = p.stdout.strip().removeprefix("refs/remotes/origin/")
        except Exception:
            pass
    if not base:
        for cand in ("main", "master"):
            try:
                p = _run_cmd(["git", "-C", str(project_dir), "rev-parse", "--verify", f"refs/heads/{cand}"], cwd=project_dir, timeout=10)
                if p.returncode == 0:
                    base = cand
                    break
            except Exception:
                pass
    return branch, base or "main"


def _collect_git_change_context(project_dir: Path, base_branch: str) -> str:
    parts: list[str] = []
    try:
        cur_branch = _run_cmd(["git", "-C", str(project_dir), "rev-parse", "--abbrev-ref", "HEAD"], cwd=project_dir, timeout=15).stdout.strip()
        parts.append(f"Current branch: {cur_branch or 'unknown'} (base: {base_branch})")
        st = _run_cmd(["git", "-C", str(project_dir), "status", "--short"], cwd=project_dir, timeout=15).stdout.strip()
        if st:
            parts.append("Working tree status:\n" + st[:4000])
        if cur_branch and base_branch and cur_branch != base_branch:
            stat_out = _run_cmd(
                ["git", "-C", str(project_dir), "diff", "--stat", f"{base_branch}...HEAD"],
                cwd=project_dir,
                timeout=20,
            ).stdout.strip()
            if stat_out:
                parts.append(f"Diff stat ({base_branch}...HEAD):\n" + stat_out[:4000])
        else:
            log_out = _run_cmd(["git", "-C", str(project_dir), "log", "-n", "5", "--oneline"], cwd=project_dir, timeout=15).stdout.strip()
            if log_out:
                parts.append("Recent commits:\n" + log_out[:2000])
    except Exception:
        pass
    return "\n\n".join(parts)


def detect_quality_gate_command(project_dir: Path, base_branch: str = "") -> tuple[list[str] | None, str]:
    """Choose the deterministic quality-gate command for a project repository."""
    gate_script = project_dir / "quality-gates" / "run_gates.py"
    if gate_script.is_file():
        py_bin = project_dir / ".venv" / "bin" / "python"
        exe = str(py_bin) if py_bin.is_file() else sys.executable
        cmd = [exe, str(gate_script), "code-quality", "correctness-maintainability", "security-privacy"]
        if base_branch:
            try:
                cur = _run_cmd(["git", "-C", str(project_dir), "rev-parse", "--abbrev-ref", "HEAD"], cwd=project_dir, timeout=10).stdout.strip()
                if cur and cur != base_branch:
                    ver = _run_cmd(["git", "-C", str(project_dir), "rev-parse", "--verify", base_branch], cwd=project_dir, timeout=10)
                    if ver.returncode == 0:
                        cmd.extend(["--base", base_branch, "--head", "HEAD"])
            except Exception:
                pass
        return cmd, "quality-gates/run_gates.py"

    verify_sh = project_dir / "tools" / "verify-all.sh"
    if verify_sh.is_file():
        return [_bash(), str(verify_sh)], "tools/verify-all.sh"

    pkg_json = project_dir / "package.json"
    if pkg_json.is_file():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8"))
            if isinstance(pkg.get("scripts"), dict) and pkg["scripts"].get("test"):
                return ["npm", "test"], "npm test"
        except Exception:
            pass

    if (project_dir / "tests").is_dir():
        return [sys.executable, "-m", "unittest", "discover", "-s", "tests"], "python3 -m unittest discover -s tests"

    return None, "none"


def _extract_text_from_pi_event(ev: dict[str, Any]) -> str | None:
    ev_type = ev.get("type")
    if ev_type in ("message_end", "turn_end"):
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else None
        if msg and msg.get("role") == "assistant":
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                return content
            if isinstance(content, list):
                joined = "\n".join(
                    p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"
                ).strip()
                if joined:
                    return joined
    elif ev_type == "agent_end" and isinstance(ev.get("messages"), list):
        for msg in reversed(ev["messages"]):
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                content = msg.get("content")
                if isinstance(content, str) and content.strip():
                    return content
                if isinstance(content, list):
                    joined = "\n".join(
                        p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"
                    ).strip()
                    if joined:
                        return joined
    return None


def extract_pi_assistant_text(raw_output: str) -> str:
    """Extract clean assistant message text from pi --mode json or plain text output."""
    last_text = ""
    json_lines = 0
    for line in raw_output.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            ev = json.loads(s)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        json_lines += 1
        extracted = _extract_text_from_pi_event(ev)
        if extracted:
            last_text = extracted
    if last_text:
        return last_text.strip()
    if json_lines == 0:
        return raw_output.strip()
    return raw_output.strip()[-8000:]


def extract_pi_assistant_text_from_file(log_path: Path | None) -> str:
    """Stream a pi --mode json log file end-to-end without truncating away final verdicts."""
    if log_path is None or not log_path.is_file():
        return ""
    last_text = ""
    json_lines = 0
    tail_lines: collections.deque[str] = collections.deque(maxlen=200)
    try:
        with log_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                tail_lines.append(line.rstrip("\n"))
                s = line.strip()
                if not s.startswith("{"):
                    continue
                try:
                    ev = json.loads(s)
                except Exception:
                    continue
                if not isinstance(ev, dict):
                    continue
                json_lines += 1
                extracted = _extract_text_from_pi_event(ev)
                if extracted:
                    last_text = extracted
    except OSError:
        return ""
    if last_text:
        return last_text.strip()
    joined_tail = "\n".join(tail_lines).strip()
    if json_lines == 0:
        return joined_tail
    return joined_tail[-8000:]


def _verdict_passed(verdict: str | None) -> bool:
    return str(verdict or "").strip().upper() in ("PASS", "SKIP", "SKIPPED")


def parse_review_verdict(text: str, returncode: int) -> tuple[str, str]:
    """Return (verdict, summary) where verdict is PASS | SKIP | FAIL.
    Fails closed when no explicit VERDICT line is emitted.
    """
    if returncode != 0:
        tail = "\n".join(text.splitlines()[-20:]).strip()
        return "FAIL", tail or f"Reviewer exited with code {returncode}"

    matches = re.findall(
        r"(?im)^\s*(?:\*\*)?(?:VERDICT|STATUS|REVIEW\s+VERDICT)(?:\*\*)?\s*:\s*(PASS|APPROVED|SKIP|SKIPPED|FAIL|FAILED|BLOCKED|CHANGES[_\s-]*REQUESTED)\b",
        text,
    )
    if matches:
        last = matches[-1].upper().replace("-", "_").replace(" ", "_")
        if last in ("PASS", "APPROVED"):
            return "PASS", f"VERDICT: {last}"
        if last in ("SKIP", "SKIPPED"):
            return "SKIP", f"VERDICT: {last}"
        return "FAIL", text[-4000:].strip()

    # Fallback check for unmistakable fail markers
    if re.search(r"(?im)^\s*(?:\*\*)?BLOCKING\s+FINDINGS?(?:\*\*)?\s*:\s*[1-9]", text):
        return "FAIL", text[-4000:].strip()

    # Fail closed: require an explicit VERDICT line so truncated/empty/crashed runs never auto-pass
    snippet = text[-2000:].strip()
    msg = "Missing explicit VERDICT line in agent output (fail-closed)."
    if snippet:
        msg = f"{msg}\n\n{snippet}"
    return "FAIL", msg


def _touches_art_or_ui_files(paths: list[str]) -> bool:
    for raw in paths:
        norm = str(raw or "").strip().replace("\\", "/").lower()
        if not norm:
            continue
        if any(norm.endswith(ext) for ext in ART_ASSET_EXTENSIONS):
            return True
        if any(norm.startswith(marker) or f"/{marker}" in norm for marker in ART_ASSET_PATH_MARKERS):
            return True
    return False


def _git_head_sha(project_dir: Path) -> str:
    try:
        p = _run_cmd(["git", "-C", str(project_dir), "rev-parse", "HEAD"], cwd=project_dir, timeout=15)
        return p.stdout.strip() if p.returncode == 0 else ""
    except Exception:
        return ""


def _git_changed_files_since(project_dir: Path, since_sha: str) -> list[str] | None:
    """Return list of changed paths (committed since since_sha + working tree), or None if git unavailable."""
    try:
        in_git = _run_cmd(["git", "-C", str(project_dir), "rev-parse", "--is-inside-work-tree"], cwd=project_dir, timeout=10)
        if in_git.returncode != 0:
            return None
        files: set[str] = set()
        if since_sha:
            diff_p = _run_cmd(["git", "-C", str(project_dir), "diff", "--name-only", f"{since_sha}..HEAD"], cwd=project_dir, timeout=20)
            if diff_p.returncode != 0:
                return None
            for line in diff_p.stdout.splitlines():
                if line.strip():
                    files.add(line.strip())
        st_p = _run_cmd(["git", "-C", str(project_dir), "status", "--porcelain"], cwd=project_dir, timeout=20)
        if st_p.returncode == 0:
            for line in st_p.stdout.splitlines():
                if len(line) >= 4:
                    path_part = line[3:].strip()
                    if " -> " in path_part:
                        path_part = path_part.split(" -> ", 1)[1].strip()
                    if path_part and not path_part.startswith(".orchestrator/"):
                        files.add(path_part)
        return sorted(files)
    except Exception:
        return None


def _git_tree_fingerprint(project_dir: Path) -> tuple[bool, str]:
    """Return (is_git_repo, fingerprint) capturing HEAD, status, diff, and untracked file digests."""
    try:
        in_git = _run_cmd(["git", "-C", str(project_dir), "rev-parse", "--is-inside-work-tree"], cwd=project_dir, timeout=10)
        if in_git.returncode != 0:
            return False, ""
        h = hashlib.sha256()
        head = _git_head_sha(project_dir)
        h.update(f"HEAD:{head}\n".encode("utf-8"))
        st = _run_cmd(["git", "-C", str(project_dir), "status", "--porcelain", "--", ".", ":!.orchestrator"], cwd=project_dir, timeout=20)
        status_text = st.stdout if st.returncode == 0 else ""
        h.update(f"STATUS:\n{status_text}\n".encode("utf-8"))
        diff = _run_cmd(["git", "-C", str(project_dir), "diff", "--", ".", ":!.orchestrator"], cwd=project_dir, timeout=20)
        if diff.returncode == 0:
            h.update(diff.stdout.encode("utf-8", errors="replace"))
        # Hash untracked files so edits to untracked files also change the fingerprint
        for line in status_text.splitlines():
            if line.startswith("?? "):
                rel = line[3:].strip().strip('"')
                fp = project_dir / rel
                if fp.is_file():
                    try:
                        stat = fp.stat()
                        h.update(f"UNTRACKED:{rel}:{stat.st_size}:{stat.st_mtime_ns}\n".encode("utf-8"))
                    except OSError:
                        pass
        return True, h.hexdigest()
    except Exception:
        return False, ""


def _stage_all_changes(project_dir: Path) -> subprocess.CompletedProcess[str]:
    """Stage workspace changes while excluding internal .orchestrator metadata."""
    proc = _run_cmd(["git", "-C", str(project_dir), "add", "-A", "--", ".", ":!.orchestrator"], cwd=project_dir, timeout=60)
    if proc.returncode != 0:
        proc = _run_cmd(["git", "-C", str(project_dir), "add", "-A"], cwd=project_dir, timeout=60)
    return proc


def _resolve_github_slug(project: dict[str, Any], project_dir: Path | None = None) -> str:
    slug = str(project.get("github_slug") or "").strip()
    if slug:
        return slug
    pdir = project_dir or (Path(project["path"]) if project.get("path") else None)
    if pdir is None or not pdir.is_dir():
        return ""
    try:
        p = _run_cmd(["git", "-C", str(pdir), "remote", "get-url", "origin"], cwd=pdir, timeout=10)
        if p.returncode != 0:
            return ""
        url = (p.stdout or "").strip()
        m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?$", url, re.IGNORECASE)
        return m.group(1) if m else ""
    except Exception:
        return ""


def list_open_persistence_prs(
    project: dict[str, Any],
    *,
    timeout: int = 20,
) -> tuple[list[dict[str, Any]], str]:
    """Query GitHub via `gh pr list` for open pull requests containing [PERSISTENCE] in the title."""
    project_dir = Path(project["path"]) if project.get("path") else None
    slug = _resolve_github_slug(project, project_dir)
    if not slug:
        return [], ""

    gh_bin = shutil.which("gh")
    if not gh_bin:
        return [], "gh CLI not found"

    cmd = [
        gh_bin,
        "pr",
        "list",
        "--repo",
        slug,
        "--state",
        "open",
        "--limit",
        "50",
        "--json",
        "number,title,body,headRefName,baseRefName,headRefOid,url,updatedAt,createdAt,author,isDraft,state",
    ]
    cwd = project_dir if (project_dir and project_dir.is_dir()) else Path.cwd()
    try:
        proc = _run_cmd(cmd, cwd=cwd, timeout=timeout)
    except Exception as exc:
        return [], f"gh pr list failed: {exc}"

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "gh pr list failed").strip()
        return [], f"gh pr list failed: {err[:400]}"

    raw = (proc.stdout or "").strip()
    if not raw:
        return [], ""
    try:
        items = json.loads(raw)
    except json.JSONDecodeError as exc:
        return [], f"Failed to parse gh pr list output: {exc}"
    if not isinstance(items, list):
        return [], "Unexpected gh pr list payload"

    matches: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("state") or "OPEN").upper() != "OPEN":
            continue
        title = str(item.get("title") or "").strip()
        if not is_persistence_pr_title(title):
            continue
        number = int(item.get("number") or 0)
        if number <= 0:
            continue
        author_obj = item.get("author")
        author = (
            str(author_obj.get("login") or "").strip()
            if isinstance(author_obj, dict)
            else str(author_obj or "").strip()
        )
        matches.append(
            {
                "number": number,
                "title": title,
                "body": str(item.get("body") or "")[:32000],
                "url": str(item.get("url") or "").strip(),
                "head_branch": str(item.get("headRefName") or "").strip(),
                "base_branch": str(item.get("baseRefName") or "main").strip() or "main",
                "head_sha": str(item.get("headRefOid") or "").strip(),
                "author": author,
                "is_draft": bool(item.get("isDraft")),
                "created_at": str(item.get("createdAt") or ""),
                "updated_at": str(item.get("updatedAt") or ""),
            }
        )

    matches.sort(key=lambda pr: (pr.get("created_at") or "", int(pr.get("number") or 0)))
    return matches, ""


def _checkout_pr_branch(project_dir: Path, pr: dict[str, Any]) -> tuple[bool, str, str]:
    """Fetch and check out the PR head branch in `project_dir`.
    Returns (ok, checked_out_branch, error_message).
    """
    pr_num = int(pr.get("number") or 0)
    head_branch = str(pr.get("head_branch") or "").strip()
    base_branch = str(pr.get("base_branch") or "main").strip() or "main"

    try:
        in_git = _run_cmd(["git", "-C", str(project_dir), "rev-parse", "--is-inside-work-tree"], cwd=project_dir, timeout=15)
        if in_git.returncode != 0:
            return False, "", f"Project directory is not a Git repository: {project_dir}"

        porcelain = _run_cmd(
            ["git", "-C", str(project_dir), "status", "--porcelain", "--", ".", ":!.orchestrator"],
            cwd=project_dir,
            timeout=20,
        )
        if porcelain.returncode != 0:
            return False, "", f"git status failed: {(porcelain.stderr or porcelain.stdout).strip()}"
        if porcelain.stdout.strip():
            return (
                False,
                "",
                f"Cannot grab PR #{pr_num}: working tree has uncommitted changes. Commit, stash, or clean them first.",
            )

        # Best-effort refresh of base branch ref so diffs against base are accurate
        if base_branch:
            _run_cmd(
                ["git", "-C", str(project_dir), "fetch", "origin", f"+refs/heads/{base_branch}:refs/remotes/origin/{base_branch}"],
                cwd=project_dir,
                timeout=60,
            )

        checked_out = False
        last_err = ""

        def _is_worktree_branch_conflict(err_text: str) -> bool:
            low = (err_text or "").lower()
            return "already used by worktree" in low or "already checked out at" in low

        def _checkout_ref(start_ref: str, *, track_remote_head: str = "") -> tuple[bool, str]:
            """Try checking out `head_branch` at `start_ref`; if another worktree owns `head_branch`,
            fall back to a dedicated local branch `persistence/pr-<num>` so checkout succeeds cleanly."""
            candidates: list[str] = []
            if head_branch:
                candidates.append(head_branch)
            fallback_base = f"persistence/pr-{pr_num}" if pr_num > 0 else f"persistence/{head_branch or 'pr'}"
            if fallback_base not in candidates:
                candidates.append(fallback_base)
            candidates.append(f"{fallback_base}-{uuid.uuid4().hex[:6]}")

            err_msg = ""
            for idx, target_br in enumerate(candidates):
                co_p = _run_cmd(
                    ["git", "-C", str(project_dir), "checkout", "-B", target_br, start_ref],
                    cwd=project_dir,
                    timeout=60,
                )
                if co_p.returncode == 0:
                    if track_remote_head:
                        _run_cmd(
                            ["git", "-C", str(project_dir), "branch", "--set-upstream-to", f"origin/{track_remote_head}", target_br],
                            cwd=project_dir,
                            timeout=15,
                        )
                    return True, ""
                err_msg = (co_p.stderr or co_p.stdout).strip()
                # Only continue to alternate local branch names when the branch name is locked by another worktree
                if idx == 0 and head_branch and not _is_worktree_branch_conflict(err_msg):
                    return False, err_msg
                if not _is_worktree_branch_conflict(err_msg):
                    return False, err_msg
            return False, err_msg

        if head_branch:
            fetch_p = _run_cmd(
                ["git", "-C", str(project_dir), "fetch", "origin", f"+refs/heads/{head_branch}:refs/remotes/origin/{head_branch}"],
                cwd=project_dir,
                timeout=90,
            )
            if fetch_p.returncode == 0:
                checked_out, last_err = _checkout_ref(f"refs/remotes/origin/{head_branch}", track_remote_head=head_branch)
            else:
                last_err = (fetch_p.stderr or fetch_p.stdout).strip()

        if not checked_out and pr_num > 0:
            gh_bin = shutil.which("gh")
            if gh_bin:
                gh_co = _run_cmd([gh_bin, "pr", "checkout", str(pr_num), "--force"], cwd=project_dir, timeout=90)
                if gh_co.returncode == 0:
                    checked_out = True
                else:
                    last_err = (gh_co.stderr or gh_co.stdout or last_err).strip()

        if not checked_out and pr_num > 0:
            pr_fetch = _run_cmd(
                ["git", "-C", str(project_dir), "fetch", "origin", f"pull/{pr_num}/head"],
                cwd=project_dir,
                timeout=90,
            )
            if pr_fetch.returncode == 0:
                checked_out, last_err = _checkout_ref("FETCH_HEAD")
            else:
                last_err = (pr_fetch.stderr or pr_fetch.stdout or last_err).strip()

        if not checked_out:
            return False, "", f"Failed to checkout PR #{pr_num} ({head_branch or 'unknown branch'}): {last_err or 'git checkout failed'}"

        cur_p = _run_cmd(["git", "-C", str(project_dir), "rev-parse", "--abbrev-ref", "HEAD"], cwd=project_dir, timeout=15)
        actual_branch = cur_p.stdout.strip() if cur_p.returncode == 0 else head_branch
        return True, (actual_branch or head_branch), ""
    except Exception as exc:
        return False, "", f"Failed to checkout PR #{pr_num}: {exc}"


def _pr_already_processed(st: dict[str, Any], pr: dict[str, Any]) -> bool:
    processed = st.get("processed_prs") if isinstance(st.get("processed_prs"), dict) else {}
    entry = processed.get(str(pr.get("number") or ""))
    if not isinstance(entry, dict):
        return False
    pr_sha = str(pr.get("head_sha") or "").strip()
    if not pr_sha:
        return True
    known_shas = {
        str(entry.get("head_sha") or "").strip(),
        str(entry.get("final_head_sha") or "").strip(),
    }
    known_shas.discard("")
    return pr_sha in known_shas


def _commit_and_push_remediation(
    project_dir: Path,
    source_stage: str,
    pass_number: int,
    default_branch: str,
    *,
    active_pr: dict[str, Any] | None = None,
) -> tuple[str, bool, str]:
    """Commit remediation changes if working tree is dirty and push if on a feature branch."""
    try:
        in_git = _run_cmd(["git", "-C", str(project_dir), "rev-parse", "--is-inside-work-tree"], cwd=project_dir, timeout=15)
        if in_git.returncode != 0:
            return "", False, ""
        porcelain = _run_cmd(["git", "-C", str(project_dir), "status", "--porcelain", "--", ".", ":!.orchestrator"], cwd=project_dir, timeout=20)
        if porcelain.returncode != 0 or not porcelain.stdout.strip():
            return "", False, ""
        cur_branch = _run_cmd(["git", "-C", str(project_dir), "rev-parse", "--abbrev-ref", "HEAD"], cwd=project_dir, timeout=15).stdout.strip()
        if not cur_branch or cur_branch == "HEAD" or cur_branch == default_branch:
            # Do not commit directly onto main/default branch automatically; leave in working tree
            return "", False, "Changes kept in working tree (on default branch)."
        _stage_all_changes(project_dir)
        ci = _run_cmd(
            ["git", "-C", str(project_dir), "commit", "-m", f"fix({source_stage}): remediation pass {pass_number}"],
            cwd=project_dir,
            timeout=60,
        )
        if ci.returncode != 0:
            return "", False, (ci.stderr or ci.stdout).strip()
        sha = _run_cmd(["git", "-C", str(project_dir), "rev-parse", "--short", "HEAD"], cwd=project_dir, timeout=15).stdout.strip()
        pushed = False
        has_origin = _run_cmd(["git", "-C", str(project_dir), "remote", "get-url", "origin"], cwd=project_dir, timeout=10)
        if has_origin.returncode == 0 and has_origin.stdout.strip():
            push_refspec = cur_branch
            if isinstance(active_pr, dict):
                pr_head = str(active_pr.get("head_branch") or "").strip()
                pr_local = str(active_pr.get("local_branch") or "").strip()
                if (
                    pr_head
                    and pr_head != default_branch
                    and pr_head != cur_branch
                    and (cur_branch == pr_local or cur_branch.startswith("persistence/pr-"))
                ):
                    push_refspec = f"{cur_branch}:refs/heads/{pr_head}"
            push = _run_cmd(["git", "-C", str(project_dir), "push", "origin", push_refspec], cwd=project_dir, timeout=120)
            pushed = push.returncode == 0
        return sha, pushed, ""
    except Exception as exc:
        return "", False, str(exc)


def _default_stage_record(stage_id: str) -> dict[str, Any]:
    spec = STAGE_SPEC_BY_ID[stage_id]
    base: dict[str, Any] = {
        "stage_id": stage_id,
        "index": spec["index"],
        "name": spec["name"],
        "skill": spec["skill"],
        "role_key": spec["role_key"],
        "status": "idle",
        "verdict": "",
        "attempt": 0,
        "run_id": "",
        "pid": None,
        "pid_starttime": "",
        "started_utc": "",
        "finished_utc": "",
        "started_epoch": None,
        "elapsed_seconds": 0,
        "exit_code": None,
        "raw_log_path": "",
        "last_message_path": "",
        "findings_summary": "",
        "command_label": "",
        "error": "",
    }
    if stage_id == ORCHESTRATOR_STAGE_ID:
        base.update(
            {
                "current_step": "",
                "remediation_passes_used": 0,
                "remediation_passes_by_stage": {sid: 0 for sid in POST_EXEC_STAGE_IDS},
                "active_remediation_id": "",
            }
        )
    elif stage_id in POST_EXEC_STAGE_IDS:
        base.update(
            {
                "remediation_passes_used": 0,
                "remediation_passes_limit": DEFAULT_STAGE_REMEDIATION_PASSES[stage_id],
            }
        )
        if spec["role_key"]:
            base.update(_resolve_role_model(spec["role_key"]))
    elif stage_id == RELEASE_STAGE_ID:
        base.update(_resolve_role_model("release"))
        base.update(
            {
                "release_tag": "",
                "release_url": "",
                "pr_url": "",
                "pr_merged": False,
                "tag_verified": False,
                "branch_name": "",
                "default_branch": "",
            }
        )
    elif spec["role_key"]:
        routing = _resolve_role_model(spec["role_key"])
        base.update(routing)
    return base


def _default_role_for_stage(stage_id: str) -> str:
    if stage_id == ORCHESTRATOR_STAGE_ID:
        return ""
    if stage_id == QUALITY_GATES_STAGE_ID:
        return "remediation"
    if stage_id == ART_REVIEWER_STAGE_ID:
        return "art-reviewer"
    if stage_id == CODE_REVIEW_STAGE_ID:
        return "code-reviewer"
    if stage_id == RELEASE_STAGE_ID:
        return "release"
    return ""


def _resolve_stage_routing(stage_id: str, stage_overrides: dict[str, dict[str, str]] | None = None) -> dict[str, str]:
    if stage_id == ORCHESTRATOR_STAGE_ID:
        return {
            "provider": "",
            "model": "",
            "thinking": "",
            "model_source": "none",
        }
    base = _resolve_role_model(_default_role_for_stage(stage_id))
    ov = (stage_overrides or {}).get(stage_id)
    source = "default"
    if isinstance(ov, dict) and (ov.get("provider") or ov.get("model") or ov.get("thinking")):
        source = "custom"
        if ov.get("provider"):
            base["provider"] = str(ov["provider"]).strip()
        if ov.get("model"):
            base["model"] = str(ov["model"]).strip()
        if ov.get("thinking"):
            base["thinking"] = str(ov["thinking"]).strip().lower()
    base["model_source"] = source
    return base


def _load_project_state(orch_dir: Path | None) -> dict[str, Any]:
    raw = _read_json(_state_file(orch_dir)) if orch_dir is not None else {}
    stages: dict[str, dict[str, Any]] = {}
    raw_stages = raw.get("stages") if isinstance(raw.get("stages"), dict) else {}
    raw_overrides = raw.get("stage_overrides") if isinstance(raw.get("stage_overrides"), dict) else {}
    stage_overrides: dict[str, dict[str, str]] = {}
    for sid in STAGE_IDS:
        if sid == ORCHESTRATOR_STAGE_ID:
            continue
        ov = raw_overrides.get(sid)
        if isinstance(ov, dict):
            clean_ov: dict[str, str] = {}
            if str(ov.get("provider") or "").strip():
                clean_ov["provider"] = str(ov["provider"]).strip()
            if str(ov.get("model") or "").strip():
                clean_ov["model"] = str(ov["model"]).strip()
            think = str(ov.get("thinking") or "").strip().lower()
            if think and think in PERSISTENCE_VALID_THINKING_LEVELS:
                clean_ov["thinking"] = think
            if clean_ov.get("provider") or clean_ov.get("model") or clean_ov.get("thinking"):
                stage_overrides[sid] = clean_ov

    for sid in STAGE_IDS:
        rec = _default_stage_record(sid)
        src = raw_stages.get(sid)
        if isinstance(src, dict):
            rec.update(src)
        # Always enforce current canonical stage index & metadata after migrations
        spec = STAGE_SPEC_BY_ID[sid]
        rec["index"] = spec["index"]
        rec["name"] = spec["name"]
        rec["skill"] = spec["skill"]
        if sid == ORCHESTRATOR_STAGE_ID:
            rec["role_key"] = None
            rec.pop("provider", None)
            rec.pop("model", None)
            rec.pop("thinking", None)
        stages[sid] = rec

    runs = raw.get("runs") if isinstance(raw.get("runs"), list) else []
    remediations = raw.get("remediations") if isinstance(raw.get("remediations"), list) else []

    max_rem_num = 0
    for r in remediations:
        if isinstance(r, dict):
            m = re.match(r"^REM-(\d+)$", str(r.get("id") or ""))
            if m:
                max_rem_num = max(max_rem_num, int(m.group(1)))
    try:
        stored_seq = int(raw.get("remediation_seq") or 0)
    except (TypeError, ValueError):
        stored_seq = 0
    remediation_seq = max(stored_seq, max_rem_num, len(remediations))

    raw_stage_rem = raw.get("stage_remediation_passes") if isinstance(raw.get("stage_remediation_passes"), dict) else {}
    legacy_max = raw.get("max_remediation_passes", DEFAULT_MAX_REMEDIATION_PASSES)
    try:
        legacy_max_int = max(MIN_REMEDIATION_PASSES, min(int(legacy_max), MAX_REMEDIATION_PASSES))
    except (TypeError, ValueError):
        legacy_max_int = DEFAULT_MAX_REMEDIATION_PASSES

    stage_remediation_passes: dict[str, int] = {}
    for sid in POST_EXEC_STAGE_IDS:
        val = raw_stage_rem.get(sid, legacy_max_int)
        try:
            stage_remediation_passes[sid] = max(MIN_REMEDIATION_PASSES, min(int(val), MAX_REMEDIATION_PASSES))
        except (TypeError, ValueError):
            stage_remediation_passes[sid] = DEFAULT_STAGE_REMEDIATION_PASSES[sid]
        stages[sid]["remediation_passes_limit"] = stage_remediation_passes[sid]

    active_pr = raw.get("active_pr") if isinstance(raw.get("active_pr"), dict) else None
    raw_processed = raw.get("processed_prs") if isinstance(raw.get("processed_prs"), dict) else {}
    processed_prs = {str(k): dict(v) for k, v in raw_processed.items() if isinstance(v, dict)}
    workspace_root = str(raw.get("workspace_root") or "")

    return {
        "remediation_seq": remediation_seq,
        "stage_remediation_passes": stage_remediation_passes,
        "stage_overrides": stage_overrides,
        "stages": stages,
        "active_pr": active_pr,
        "processed_prs": processed_prs,
        "workspace_root": workspace_root,
        "remediations": remediations,
        "runs": runs,
    }


def _save_project_state(orch_dir: Path, payload: dict[str, Any]) -> None:
    _write_json_atomic(_state_file(orch_dir), payload)


def _archive_run_entry(rec: dict[str, Any]) -> dict[str, Any]:
    return {
        "run_id": rec.get("run_id") or "",
        "stage_id": rec.get("stage_id") or ORCHESTRATOR_STAGE_ID,
        "status": rec.get("status") or "idle",
        "verdict": rec.get("verdict") or "",
        "prompt": (rec.get("prompt") or rec.get("findings_summary") or "")[:300],
        "thinking": rec.get("thinking") or "",
        "model": rec.get("model") or "",
        "started_utc": rec.get("started_utc") or "",
        "finished_utc": rec.get("finished_utc") or "",
        "elapsed_seconds": rec.get("elapsed_seconds") or 0,
        "exit_code": rec.get("exit_code"),
        "pr_url": rec.get("pr_url") or "",
        "error": rec.get("error") or "",
    }


def _resolve_workspace_root(st: dict[str, Any], project_dir: Path | None = None) -> Path | None:
    saved = st.get("workspace_root")
    if saved:
        return Path(saved)
    if project_dir is not None and project_dir.is_dir():
        return codex_guard.workspace_root(project_dir).resolve()
    return None


def _is_project_busy_locked(
    project_id: str,
    st: dict[str, Any],
    *,
    project_dir: Path | None = None,
    check_pipeline_lease: bool = True,
) -> tuple[bool, str]:
    active = _ACTIVE_RUNS.get(project_id)
    if active:
        if active.get("starting"):
            return True, str(active.get("stage_id") or ORCHESTRATOR_STAGE_ID)
        if active.get("thread") and active["thread"].is_alive():
            return True, str(active.get("stage_id") or "stage")
    root = _resolve_workspace_root(st, project_dir)
    if root is not None:
        if codex_guard.busy(root):
            return True, "remediation"
        if check_pipeline_lease and codex_guard.busy(root, "pipeline"):
            return True, ORCHESTRATOR_STAGE_ID
    for sid in STAGE_IDS:
        if st["stages"][sid].get("status") in ("running", "post_processing"):
            return True, sid
    for rem in st.get("remediations") or []:
        if isinstance(rem, dict) and rem.get("status") == "running":
            return True, str(rem.get("id") or "remediation")
    return False, ""


def _reconcile_state_locked(
    project_id: str,
    orch_dir: Path | None,
    st: dict[str, Any],
    *,
    project_dir: Path | None = None,
) -> dict[str, Any]:
    active = _ACTIVE_RUNS.get(project_id)
    is_running_in_mem = bool(
        active and (active.get("starting") or (active.get("thread") and active["thread"].is_alive()))
    )
    workspace_root = _resolve_workspace_root(st, project_dir)
    codex_active: bool | None = None
    dirty = False

    def _is_codex_active() -> bool:
        nonlocal codex_active
        if codex_active is None:
            codex_active = bool(workspace_root is not None and codex_guard.busy(workspace_root))
        return codex_active

    for sid in STAGE_IDS:
        rec = st["stages"][sid]
        if rec.get("status") in ("running", "post_processing") and not is_running_in_mem:
            owner = rec.get("monitor_pid")
            supervised = owner and owner != os.getpid() and _pid_is_same_process(owner, rec.get("monitor_starttime", ""))
            pid_alive = _pid_is_same_process(rec.get("pid"), str(rec.get("pid_starttime") or ""))
            if not supervised and not pid_alive:
                rec["status"] = "failed"
                if not rec.get("verdict"):
                    rec["verdict"] = "FAIL"
                if not rec.get("error"):
                    rec["error"] = "Monitor restarted or worker process exited unexpectedly."
                if not rec.get("finished_utc"):
                    rec["finished_utc"] = _utc_now()
                rec["pid"] = None
                rec["pid_starttime"] = ""
                dirty = True

        if rec.get("status") in ("running", "post_processing") and rec.get("started_epoch"):
            rec["elapsed_seconds"] = max(0, int(time.time() - float(rec["started_epoch"])))

    for rem in st.get("remediations") or []:
        if not isinstance(rem, dict):
            continue
        if rem.get("status") == "running" and not is_running_in_mem:
            owner = rem.get("monitor_pid")
            supervised = owner and owner != os.getpid() and _pid_is_same_process(owner, rem.get("monitor_starttime", ""))
            pid_alive = _pid_is_same_process(rem.get("pid"), str(rem.get("pid_starttime") or ""))
            child_busy = bool(rem.get("sandbox")) and _is_codex_active()
            if not supervised and not pid_alive and not child_busy:
                rem["status"] = "failed"
                rem["pid"] = None
                rem["pid_starttime"] = ""
                if not rem.get("finished_utc"):
                    rem["finished_utc"] = _utc_now()
                if not rem.get("error"):
                    rem["error"] = "Monitor restarted while remediation was running."
                dirty = True
        if rem.get("status") == "running" and rem.get("started_epoch"):
            rem["elapsed_seconds"] = max(0, int(time.time() - float(rem["started_epoch"])))
        if rem.get("run_log_dir"):
            raw_log = Path(rem["raw_log_path"]) if rem.get("raw_log_path") else None
            last_msg = Path(rem["last_message_path"]) if rem.get("last_message_path") else None
            if (raw_log is None or not raw_log.is_file()) or (last_msg is None or not last_msg.is_file()):
                found_raw, found_last = _discover_run_files(Path(rem["run_log_dir"]))
                if found_raw and (raw_log is None or not raw_log.is_file()):
                    raw_log = found_raw
                    rem["raw_log_path"] = str(found_raw)
                    dirty = True
                if found_last and (last_msg is None or not last_msg.is_file()):
                    last_msg = found_last
                    rem["last_message_path"] = str(found_last)
                    dirty = True
            if not rem.get("session_id") and raw_log is not None:
                sid_val = _extract_session_id_from_log(raw_log)
                if sid_val:
                    rem["session_id"] = sid_val
                    dirty = True

    if dirty and orch_dir is not None:
        _save_project_state(orch_dir, st)

    return st


def get_persistence_state(
    project: dict[str, Any],
    *,
    tail_lines: int = 200,
    selected_stage: str | None = None,
    selected_remediation: str | None = None,
) -> dict[str, Any]:
    project_id = str(project.get("id") or "")
    orch_dir = Path(project["orch_dir"]) if project.get("orch_dir") else None
    project_dir = Path(project["path"]) if project.get("path") else None
    run_script, next_ver_script = get_skill_scripts()
    clamped_tail = max(10, min(int(tail_lines), 1000))
    sel_stage_clean = str(selected_stage or "").strip().lower()
    if sel_stage_clean not in STAGE_SPEC_BY_ID:
        sel_stage_clean = ""
    sel_rem_clean = str(selected_remediation or "").strip()

    with _LOCK:
        st = _load_project_state(orch_dir)
        st = _reconcile_state_locked(project_id, orch_dir, st, project_dir=project_dir)
        stages_copy = {sid: dict(st["stages"][sid]) for sid in STAGE_IDS}
        stage_overrides_copy = {sid: dict(ov) for sid, ov in st["stage_overrides"].items()}
        remediations_copy = [dict(r) for r in st["remediations"] if isinstance(r, dict)]
        runs_copy = list(st["runs"])
        stage_rem_copy = dict(st["stage_remediation_passes"])
        active_pr_copy = dict(st["active_pr"]) if isinstance(st.get("active_pr"), dict) else None
        processed_prs_copy = {k: dict(v) for k, v in (st.get("processed_prs") or {}).items() if isinstance(v, dict)}
        watch_snapshot = dict(_PR_WATCH_STATUS.get(project_id) or {})
        any_running_now = any(
            stages_copy[s].get("status") in ("running", "post_processing") for s in STAGE_IDS
        ) or any(r.get("status") == "running" for r in remediations_copy)

    for sid in STAGE_IDS:
        rec = stages_copy[sid]
        raw_log = Path(rec["raw_log_path"]) if rec.get("raw_log_path") else None
        last_msg = Path(rec["last_message_path"]) if rec.get("last_message_path") else None
        hydrate_stage = (not sel_stage_clean) or (sid == sel_stage_clean)
        rec["has_log"] = bool(raw_log and raw_log.is_file())
        rec["has_report"] = bool(last_msg and last_msg.is_file())
        if hydrate_stage:
            rec["raw_log_tail"] = _safe_read_tail(raw_log, max_lines=clamped_tail)
            rec["last_message"] = _safe_read_text(last_msg)
        else:
            rec["raw_log_tail"] = ""
            rec["last_message"] = ""
        resolved = _resolve_stage_routing(sid, stage_overrides_copy)
        rec["model_source"] = resolved["model_source"]
        if sid == ORCHESTRATOR_STAGE_ID:
            rec.pop("provider", None)
            rec.pop("model", None)
            rec.pop("thinking", None)
        elif rec.get("status") == "idle" or resolved["model_source"] == "custom" or not rec.get("model"):
            rec["provider"] = resolved["provider"]
            rec["model"] = resolved["model"]
            rec["thinking"] = resolved["thinking"]
        if sid == QUALITY_GATES_STAGE_ID and not rec.get("command_label") and project_dir and project_dir.is_dir():
            _, label = detect_quality_gate_command(project_dir)
            rec["command_label"] = label

    target_rem_id = sel_rem_clean
    if sel_stage_clean and not target_rem_id and remediations_copy:
        target_rem_id = str(remediations_copy[0].get("id") or "")

    for rem in remediations_copy:
        raw_log = Path(rem["raw_log_path"]) if rem.get("raw_log_path") else None
        last_msg = Path(rem["last_message_path"]) if rem.get("last_message_path") else None
        hydrate_rem = (not sel_stage_clean) or (str(rem.get("id") or "") == target_rem_id)
        rem["has_log"] = bool(raw_log and raw_log.is_file())
        rem["has_report"] = bool(last_msg and last_msg.is_file())
        if hydrate_rem:
            rem["raw_log_tail"] = _safe_read_tail(raw_log, max_lines=clamped_tail)
            rem["last_message"] = _safe_read_text(last_msg)
        else:
            rem["raw_log_tail"] = ""
            rem["last_message"] = ""

    role_models = {
        "art-reviewer": _resolve_role_model("art-reviewer"),
        "code-reviewer": _resolve_role_model("code-reviewer"),
        "release": _resolve_role_model("release"),
        "remediation": _resolve_role_model("remediation"),
    }

    open_prs_annotated: list[dict[str, Any]] = []
    for raw_pr in watch_snapshot.get("open_matching_prs") or []:
        if not isinstance(raw_pr, dict):
            continue
        item = dict(raw_pr)
        pr_num = int(item.get("number") or 0)
        is_this_active = bool(
            any_running_now
            and active_pr_copy
            and int(active_pr_copy.get("number") or 0) == pr_num
        )
        proc_entry = processed_prs_copy.get(str(pr_num))
        if is_this_active:
            item["watch_status"] = "active"
        elif item.get("is_draft"):
            item["watch_status"] = "draft"
        elif _pr_already_processed({"processed_prs": processed_prs_copy}, item):
            item["watch_status"] = "processed"
            if isinstance(proc_entry, dict):
                item["processed_status"] = str(proc_entry.get("status") or "")
        else:
            item["watch_status"] = "queued"
        open_prs_annotated.append(item)

    return {
        "pipeline": {
            "id": PIPELINE_ID,
            "name": PIPELINE_NAME,
            "stages": [
                {
                    "id": spec["id"],
                    "index": spec["index"],
                    "name": spec["name"],
                    "short_name": spec["short_name"],
                    "skill": spec["skill"],
                    "kind": spec["kind"],
                    "role_key": spec["role_key"],
                    "status": stages_copy[spec["id"]].get("status") or "idle",
                    "verdict": stages_copy[spec["id"]].get("verdict") or "",
                }
                for spec in STAGE_SPECS
            ],
        },
        "project": {
            "id": project_id,
            "name": project.get("display_name") or project.get("name") or project_id,
            "path": project.get("path") or "",
            "github_slug": project.get("github_slug") or "",
            "local_cloned": bool(project.get("local_cloned", True)),
        },
        "config": {
            "thinking_levels": list(THINKING_LEVELS),
            "default_thinking": DEFAULT_THINKING,
            "default_threads": DEFAULT_THREADS,
            "min_threads": MIN_THREADS,
            "max_threads": MAX_THREADS,
            "model": DEFAULT_MODEL,
            "sandbox": DEFAULT_SANDBOX,
            "pr_title_marker": PR_TITLE_MARKER,
            "pr_poll_interval_seconds": PR_POLL_INTERVAL_SECONDS,
            "min_remediation_passes": MIN_REMEDIATION_PASSES,
            "max_remediation_passes_limit": MAX_REMEDIATION_PASSES,
            "skill_available": run_script.is_file() and next_ver_script.is_file(),
            "run_script": str(run_script),
            "role_models": role_models,
            "defaults_path": str(persistence_default_models_config_path()),
        },
        "settings": {
            "stage_remediation_passes": stage_rem_copy,
        },
        "stage_overrides": stage_overrides_copy,
        "active_pr": active_pr_copy,
        "pr_watch": {
            "enabled": True,
            "title_marker": PR_TITLE_MARKER,
            "poll_interval_seconds": PR_POLL_INTERVAL_SECONDS,
            "last_checked_utc": str(watch_snapshot.get("last_checked_utc") or ""),
            "last_error": str(watch_snapshot.get("last_error") or ""),
            "open_matching_prs": open_prs_annotated,
            "processed_prs": processed_prs_copy,
        },
        "stages": stages_copy,
        "remediations": remediations_copy,
        "runs": runs_copy,
    }


def _append_orch_log(log_path: Path | None, line: str) -> None:
    if log_path is None:
        return
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{_utc_now()}] {line}\n")
    except OSError:
        pass


def _execute_quality_gates_sync(
    project_id: str,
    project_dir: Path,
    orch_dir: Path,
    active_ctx: dict[str, Any],
) -> tuple[str, str]:
    """Execute Stage 2 (Deterministic Quality Gates). Returns (verdict, findings_summary)."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_id = f"gates-{stamp}-{uuid.uuid4().hex[:6]}"
    run_dir = _state_dir(orch_dir) / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    log_path = run_dir / "quality-gates.log"
    report_path = run_dir / "quality-gates.report.md"

    with _LOCK:
        st = _load_project_state(orch_dir)
        prev_attempt = int(st["stages"][QUALITY_GATES_STAGE_ID].get("attempt") or 0)
        _, base_branch = _git_branch_and_base(project_dir, st.get("active_pr"))
        gate_cmd, label = detect_quality_gate_command(project_dir, base_branch=base_branch)
        rec = _default_stage_record(QUALITY_GATES_STAGE_ID)
        rec.update(
            {
                "status": "running",
                "attempt": prev_attempt + 1,
                "run_id": run_id,
                "started_utc": _utc_now(),
                "started_epoch": time.time(),
                "raw_log_path": str(log_path),
                "last_message_path": str(report_path),
                "command_label": label,
            }
        )
        st["stages"][QUALITY_GATES_STAGE_ID] = rec
        _save_project_state(orch_dir, st)

    if gate_cmd is None:
        msg = "No deterministic quality-gate script or test suite detected in this repository; marked PASS."
        log_path.write_text(msg + "\n", encoding="utf-8")
        report_path.write_text(f"VERDICT: PASS\n\n{msg}\n", encoding="utf-8")
        with _LOCK:
            st = _load_project_state(orch_dir)
            r = st["stages"][QUALITY_GATES_STAGE_ID]
            r["status"] = "completed"
            r["verdict"] = "PASS"
            r["exit_code"] = 0
            r["finished_utc"] = _utc_now()
            r["elapsed_seconds"] = 0
            r["findings_summary"] = msg
            st["runs"] = ([_archive_run_entry(r)] + st["runs"])[:MAX_HISTORY_RUNS]
            _save_project_state(orch_dir, st)
        return "PASS", msg

    header = f"$ {' '.join(shlex.quote(c) for c in gate_cmd)}\n\n"
    log_path.write_text(header, encoding="utf-8")
    rc = 1
    proc: subprocess.Popen[str] | None = None
    try:
        with log_path.open("a", encoding="utf-8", buffering=1) as fh:
            proc = subprocess.Popen(
                gate_cmd,
                cwd=str(project_dir),
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
            with _LOCK:
                active_ctx["proc"] = proc
                if os.name == "nt":
                    active_ctx["job"] = _WindowsJob(proc)
                st = _load_project_state(orch_dir)
                st["stages"][QUALITY_GATES_STAGE_ID]["pid"] = proc.pid
                st["stages"][QUALITY_GATES_STAGE_ID]["pid_starttime"] = _get_pid_starttime(proc.pid)
                _save_project_state(orch_dir, st)
            try:
                rc = proc.wait(timeout=GATE_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                job = active_ctx.get("job")
                if job:
                    job.terminate()
                    job.wait_empty(timeout=2.0)
                else:
                    _terminate_pid(proc.pid)
                rc = 124
                fh.write(f"\nERROR: Deterministic quality gates timed out after {GATE_TIMEOUT_SECONDS}s.\n")
    except Exception as exc:
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"\nERROR: Failed to run quality gates: {exc}\n")
        rc = 1
    finally:
        with _LOCK:
            active_ctx["proc"] = None
            job = active_ctx.pop("job", None)
            if job:
                job.close()

    stopped = bool(active_ctx.get("stop_requested"))
    tail = _safe_read_tail(log_path, max_lines=120)
    verdict = "STOPPED" if stopped else ("PASS" if rc == 0 else "FAIL")
    summary = (
        "Stopped by user."
        if stopped
        else (f"All deterministic quality gates passed ({label})." if rc == 0 else tail[-4000:])
    )
    report_path.write_text(f"VERDICT: {verdict}\nCommand: {label}\nExit code: {rc}\n\n{tail}\n", encoding="utf-8")

    with _LOCK:
        st = _load_project_state(orch_dir)
        r = st["stages"][QUALITY_GATES_STAGE_ID]
        r["pid"] = None
        r["pid_starttime"] = ""
        r["exit_code"] = rc
        r["verdict"] = verdict
        r["status"] = "stopped" if stopped else ("completed" if rc == 0 else "failed")
        r["finished_utc"] = _utc_now()
        if r.get("started_epoch"):
            r["elapsed_seconds"] = max(0, int(time.time() - float(r["started_epoch"])))
        r["findings_summary"] = summary[:4000]
        if rc != 0 and not stopped:
            r["error"] = f"Quality gates failed (exit {rc})."
        st["runs"] = ([_archive_run_entry(r)] + st["runs"])[:MAX_HISTORY_RUNS]
        _save_project_state(orch_dir, st)
    return verdict, summary


def _build_reviewer_prompt(stage_id: str, project_dir: Path, base_branch: str, original_goal: str) -> str:
    git_ctx = _collect_git_change_context(project_dir, base_branch)
    goal_section = f"\nPull Request Context:\n{original_goal.strip()}\n" if original_goal.strip() else ""
    if stage_id == ART_REVIEWER_STAGE_ID:
        return (
            "You are running as Stage 3 (Art Reviewer) in the Persistence Pipeline.\n"
            f"{goal_section}\n"
            f"Repository context:\n{git_ctx}\n\n"
            "Instructions:\n"
            "1. Inspect the repository diff/changes strictly read-only. NEVER edit, create, or delete files.\n"
            "2. Check any art assets, shaders, textures, meshes, UI visuals, or art-pipeline scripts modified in this change.\n"
            "3. If NO art, visual, UI, or asset files were touched, output `VERDICT: SKIP` with a brief note.\n"
            "4. Otherwise evaluate visual/art quality and art-direction conformance and list any concrete blocking issues.\n"
            "5. End your report with an explicit final line: `VERDICT: PASS`, `VERDICT: SKIP`, or `VERDICT: FAIL`.\n"
        )
    return (
        "You are running as Stage 4 (Code Reviewer) in the Persistence Pipeline.\n"
        f"{goal_section}\n"
        f"Repository context:\n{git_ctx}\n\n"
        "Instructions:\n"
        "1. Review the repository diff/changes thoroughly (strictly read-only; do NOT modify files or commit).\n"
        "2. Check correctness, regressions, edge cases, security/error handling, and test coverage.\n"
        "3. List any blocking issues clearly with file paths and concrete fixes required.\n"
        "4. End your report with an explicit final line: `VERDICT: PASS` (if no blocking issues) or `VERDICT: FAIL`.\n"
    )


def _execute_review_stage_sync(
    stage_id: str,
    project_id: str,
    project_dir: Path,
    orch_dir: Path,
    active_ctx: dict[str, Any],
) -> tuple[str, str]:
    """Execute Stage 3 (Art Reviewer) or Stage 4 (Code Review) via pi-profile."""
    spec = STAGE_SPEC_BY_ID[stage_id]
    role_key = str(spec["role_key"])
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_id = f"{stage_id}-{stamp}-{uuid.uuid4().hex[:6]}"
    run_dir = _state_dir(orch_dir) / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    log_path = run_dir / f"{stage_id}.log"
    report_path = run_dir / f"{stage_id}.report.md"

    with _LOCK:
        st = _load_project_state(orch_dir)
        prev_attempt = int(st["stages"][stage_id].get("attempt") or 0)
        routing = _resolve_stage_routing(stage_id, st["stage_overrides"])
        active_pr = st.get("active_pr")
        _, base_branch = _git_branch_and_base(project_dir, active_pr)
        original_goal = _format_active_pr_context(active_pr)
        rec = _default_stage_record(stage_id)
        rec.update(
            {
                "status": "running",
                "attempt": prev_attempt + 1,
                "run_id": run_id,
                "started_utc": _utc_now(),
                "started_epoch": time.time(),
                "raw_log_path": str(log_path),
                "last_message_path": str(report_path),
                "provider": routing["provider"],
                "model": routing["model"],
                "thinking": routing["thinking"],
                "command_label": f"pi-profile {role_key} ({routing['provider']}/{routing['model']} {routing['thinking']})",
            }
        )
        st["stages"][stage_id] = rec
        _save_project_state(orch_dir, st)

    prompt_text = _build_reviewer_prompt(stage_id, project_dir, base_branch, original_goal)
    prompt_path = run_dir / f"{stage_id}.prompt.md"
    prompt_path.write_text(prompt_text, encoding="utf-8")
    cmd = [
        *_pi_profile_command(),
        role_key,
        "--",
        "-p",
        "--mode",
        "json",
        "--provider",
        routing["provider"],
        "--model",
        routing["model"],
        "--thinking",
        routing["thinking"],
        "--no-session",
        "--no-skills",
        "--no-prompt-templates",
        "--no-themes",
        "--approve",
        "--tools",
        "read,grep,find,ls",
    ]
    log_path.write_text(
        f"Stage: {spec['name']} ({stage_id})\n"
        f"Role:  {role_key} ({routing['provider']}/{routing['model']} thinking={routing['thinking']})\n"
        f"CWD:   {project_dir}\n\n",
        encoding="utf-8",
    )

    rc = 1
    proc: subprocess.Popen[str] | None = None
    try:
        with prompt_path.open("r", encoding="utf-8") as pfh, log_path.open("a", encoding="utf-8", buffering=1) as fh:
            proc = subprocess.Popen(
                cmd,
                cwd=str(project_dir),
                stdin=pfh,
                stdout=fh,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_clean_pi_env(),
                start_new_session=True,
            )
            with _LOCK:
                active_ctx["proc"] = proc
                if os.name == "nt":
                    active_ctx["job"] = _WindowsJob(proc)
                st = _load_project_state(orch_dir)
                st["stages"][stage_id]["pid"] = proc.pid
                st["stages"][stage_id]["pid_starttime"] = _get_pid_starttime(proc.pid)
                _save_project_state(orch_dir, st)
            try:
                rc = proc.wait(timeout=REVIEW_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                job = active_ctx.get("job")
                if job:
                    job.terminate()
                    job.wait_empty(timeout=2.0)
                else:
                    _terminate_pid(proc.pid)
                rc = 124
                fh.write(f"\nERROR: {spec['name']} timed out after {REVIEW_TIMEOUT_SECONDS}s.\n")
    except Exception as exc:
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"\nERROR: Failed to run {spec['name']}: {exc}\n")
        rc = 1
    finally:
        with _LOCK:
            active_ctx["proc"] = None
            job = active_ctx.pop("job", None)
            if job:
                job.close()

    stopped = bool(active_ctx.get("stop_requested"))
    assistant_text = extract_pi_assistant_text_from_file(log_path)
    tail_fallback = _safe_read_tail(log_path, max_lines=200)
    if stopped:
        verdict, summary = "STOPPED", "Stopped by user."
    else:
        verdict, summary = parse_review_verdict(assistant_text or tail_fallback, rc)

    report_path.write_text(assistant_text or tail_fallback, encoding="utf-8")

    with _LOCK:
        st = _load_project_state(orch_dir)
        r = st["stages"][stage_id]
        r["pid"] = None
        r["pid_starttime"] = ""
        r["exit_code"] = rc
        r["verdict"] = verdict
        r["status"] = "stopped" if stopped else ("completed" if _verdict_passed(verdict) else "failed")
        r["finished_utc"] = _utc_now()
        if r.get("started_epoch"):
            r["elapsed_seconds"] = max(0, int(time.time() - float(r["started_epoch"])))
        r["findings_summary"] = summary[:4000]
        if verdict == "FAIL" and not stopped:
            r["error"] = f"{spec['name']} reported issues (exit {rc})."
        st["runs"] = ([_archive_run_entry(r)] + st["runs"])[:MAX_HISTORY_RUNS]
        _save_project_state(orch_dir, st)

    return verdict, (assistant_text or summary)


def _execute_remediation_sync(
    project_id: str,
    project_dir: Path,
    orch_dir: Path,
    *,
    source_stage: str,
    findings_text: str,
    pass_number: int,
    active_ctx: dict[str, Any],
) -> tuple[bool, dict[str, Any]]:
    """Spawn a Codex remediation worker (--sandbox danger-full-access) and commit/push fixes."""
    run_script, _ = get_skill_scripts()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")

    with _LOCK:
        st = _load_project_state(orch_dir)
        active_pr = st.get("active_pr")
        rem_default = (
            _resolve_stage_routing(QUALITY_GATES_STAGE_ID, st["stage_overrides"])
            if source_stage == QUALITY_GATES_STAGE_ID and QUALITY_GATES_STAGE_ID in st["stage_overrides"]
            else _resolve_role_model("remediation")
        )
        rem_provider = str(rem_default.get("provider") or "openai-codex").strip()
        rem_model = str(rem_default.get("model") or DEFAULT_MODEL).strip()
        rem_thinking = str(rem_default.get("thinking") or DEFAULT_THINKING).strip().lower()
        use_codex = rem_provider == "openai-codex"
        if use_codex and rem_thinking not in THINKING_LEVELS:
            rem_thinking = DEFAULT_THINKING
        thinking = rem_thinking
        threads = DEFAULT_THREADS
        original_goal = _format_active_pr_context(active_pr)
        _, default_branch = _git_branch_and_base(project_dir, active_pr)
        st["remediation_seq"] = int(st.get("remediation_seq") or 0) + 1
        rem_num = st["remediation_seq"]
        rem_id = f"REM-{rem_num}"
        run_log_dir = _state_dir(orch_dir) / "runs" / f"{rem_id.lower()}-{stamp}-{uuid.uuid4().hex[:4]}"
        run_log_dir.mkdir(parents=True, exist_ok=True)
        prompt_path = run_log_dir / "remediation-prompt.md"
        prompt_text = build_remediation_prompt(
            source_stage=source_stage,
            findings_text=findings_text,
            original_goal=original_goal,
            pass_number=pass_number,
        )
        prompt_path.write_text(prompt_text, encoding="utf-8")

        rem_rec: dict[str, Any] = {
            "id": rem_id,
            "source_stage": source_stage,
            "pass_number": pass_number,
            "status": "running",
            "provider": rem_provider,
            "model": rem_model,
            "thinking": thinking,
            "threads": threads,
            "sandbox": DEFAULT_SANDBOX if use_codex else "",
            "monitor_pid": os.getpid(),
            "monitor_starttime": _get_pid_starttime(os.getpid()),
            "pid": None,
            "pid_starttime": "",
            "started_utc": _utc_now(),
            "finished_utc": "",
            "started_epoch": time.time(),
            "elapsed_seconds": 0,
            "exit_code": None,
            "session_id": "",
            "findings_summary": findings_text.strip()[:2000],
            "run_log_dir": str(run_log_dir),
            "raw_log_path": "",
            "last_message_path": "",
            "commit_sha": "",
            "pushed": False,
            "changes_made": True,
            "error": "",
        }
        st["remediations"] = ([rem_rec] + st["remediations"])[:MAX_REMEDIATION_RECORDS]
        st["stages"][ORCHESTRATOR_STAGE_ID]["active_remediation_id"] = rem_id
        _save_project_state(orch_dir, st)

    if use_codex and not run_script.is_file():
        err = f"Skill runner script not found: {run_script}"
        with _LOCK:
            st = _load_project_state(orch_dir)
            for r in st["remediations"]:
                if r.get("id") == rem_id:
                    r["status"] = "failed"
                    r["error"] = err
                    r["finished_utc"] = _utc_now()
                    rem_rec = dict(r)
                    break
            st["stages"][ORCHESTRATOR_STAGE_ID]["active_remediation_id"] = ""
            _save_project_state(orch_dir, st)
        return False, rem_rec

    is_git_repo_pre, fp_before = _git_tree_fingerprint(project_dir)

    stderr_text = ""
    rc = 1
    proc: subprocess.Popen[str] | None = None
    raw_log_path = ""
    last_msg_path = ""
    session_id = ""

    if use_codex:
        cmd = [
            _bash(),
            str(run_script),
            "--cd",
            str(project_dir),
            "--model",
            rem_model,
            "--effort",
            thinking,
            "--threads",
            str(threads),
            "--sandbox",
            DEFAULT_SANDBOX,
            "--timeout",
            f"{DEFAULT_REMEDIATION_HARD_MINUTES}m",
            "--prompt-file",
            str(prompt_path),
            "--log-dir",
            str(run_log_dir),
        ]
        rc, kv, stderr_text = _invoke_codex(cmd, project_dir, orch_dir, active_ctx, rem_id=rem_id)
        if not kv.get("STATUS"):
            rc = rc or 1
        found_raw, found_last = _discover_run_files(run_log_dir)
        raw_log_path = kv.get("RAW_LOG_FILE") or (str(found_raw) if found_raw else "")
        last_msg_path = kv.get("LAST_MESSAGE_FILE") or (str(found_last) if found_last else "")
        session_id = kv.get("SESSION_ID") or _extract_session_id_from_log(Path(raw_log_path) if raw_log_path else None)
    else:
        pi_log = run_log_dir / f"{rem_id.lower()}.log"
        pi_report = run_log_dir / f"{rem_id.lower()}.last.md"
        raw_log_path = str(pi_log)
        last_msg_path = str(pi_report)
        cmd = [
            *_pi_profile_command(),
            "implementer",
            "--",
            "-p",
            "--mode",
            "json",
            "--provider",
            rem_provider,
            "--model",
            rem_model,
            "--thinking",
            thinking,
            "--no-session",
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
            "--approve",
            "--exclude-tools",
            "subagent,openwiki_*",
        ]
        pi_log.write_text(
            f"Remediation {rem_id} ({source_stage} pass #{pass_number})\n"
            f"Runtime: pi-profile implementer ({rem_provider}/{rem_model} thinking={thinking})\n\n",
            encoding="utf-8",
        )
        try:
            with prompt_path.open("r", encoding="utf-8") as pfh, pi_log.open("a", encoding="utf-8", buffering=1) as fh:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(project_dir),
                    stdin=pfh,
                    stdout=fh,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=_clean_pi_env(),
                    start_new_session=True,
                )
                with _LOCK:
                    active_ctx["proc"] = proc
                    if os.name == "nt":
                        active_ctx["job"] = _WindowsJob(proc)
                    st = _load_project_state(orch_dir)
                    for r in st["remediations"]:
                        if r.get("id") == rem_id:
                            r["pid"] = proc.pid
                            r["pid_starttime"] = _get_pid_starttime(proc.pid)
                            r["raw_log_path"] = raw_log_path
                            r["last_message_path"] = last_msg_path
                            break
                    _save_project_state(orch_dir, st)
                try:
                    rc = proc.wait(timeout=DEFAULT_REMEDIATION_HARD_MINUTES * 60)
                except subprocess.TimeoutExpired:
                    job = active_ctx.get("job")
                    if job:
                        job.terminate()
                        job.wait_empty(timeout=2.0)
                    else:
                        _terminate_pid(proc.pid)
                    rc = 124
                    fh.write("\nERROR: Remediation timed out.\n")
        except Exception as exc:
            stderr_text = str(exc)
            rc = 1
        finally:
            with _LOCK:
                active_ctx["proc"] = None
                job = active_ctx.pop("job", None)
                if job:
                    job.close()
        pi_report.write_text(extract_pi_assistant_text_from_file(pi_log), encoding="utf-8")

    stopped = bool(active_ctx.get("stop_requested"))

    is_git_repo_post, fp_after = _git_tree_fingerprint(project_dir)
    changes_made = (not is_git_repo_pre) or (not is_git_repo_post) or (fp_before != fp_after)

    commit_sha = ""
    pushed = False
    git_note = ""
    if not stopped and rc == 0:
        commit_sha, pushed, git_note = _commit_and_push_remediation(
            project_dir,
            source_stage,
            pass_number,
            default_branch,
            active_pr=active_pr,
        )

    ok = (not stopped) and (rc == 0)
    with _LOCK:
        st = _load_project_state(orch_dir)
        for r in st["remediations"]:
            if r.get("id") == rem_id:
                r["pid"] = None
                r["pid_starttime"] = ""
                r["exit_code"] = rc
                r["status"] = "stopped" if stopped else ("completed" if rc == 0 else "failed")
                r["finished_utc"] = _utc_now()
                if r.get("started_epoch"):
                    r["elapsed_seconds"] = max(0, int(time.time() - float(r["started_epoch"])))
                r["raw_log_path"] = raw_log_path
                r["last_message_path"] = last_msg_path
                r["session_id"] = session_id
                r["commit_sha"] = commit_sha
                r["pushed"] = pushed
                r["changes_made"] = changes_made
                if not ok and not stopped:
                    r["error"] = (stderr_text.strip() or f"Remediation exited with code {rc}")[:2000]
                elif git_note and not commit_sha:
                    r["git_note"] = git_note
                rem_rec = dict(r)
                break
        st["stages"][ORCHESTRATOR_STAGE_ID]["active_remediation_id"] = ""
        _save_project_state(orch_dir, st)

    return ok, rem_rec


def _check_release_prerequisites(st: dict[str, Any]) -> tuple[bool, list[str]]:
    """Return (ok, missing_stage_names) verifying Gates, Art Reviewer, and Code Review all passed (or skipped)."""
    missing: list[str] = []
    for sid in RELEASE_PREREQ_STAGE_IDS:
        rec = st["stages"].get(sid) or {}
        if not (rec.get("status") == "completed" and _verdict_passed(rec.get("verdict"))):
            missing.append(STAGE_SPEC_BY_ID[sid]["name"])
    return (len(missing) == 0), missing


def _build_release_prompt(
    project_dir: Path,
    *,
    release_tag: str,
    branch_name: str,
    default_branch: str,
    pr_url: str,
    pr_title: str = "",
    is_resume: bool = False,
    pr_already_merged: bool = False,
) -> str:
    git_ctx = _collect_git_change_context(project_dir, default_branch)
    resume_note = (
        "RESUME MODE: Inspect existing build outputs, git tags, PR merge status, and GitHub Releases first. "
        "Complete any remaining build/merge/tag/release steps cleanly without duplicating already-merged work.\n\n"
        if is_resume
        else ""
    )
    pr_line = f"- Active PR: `{pr_url}`\n" if pr_url else ""
    title_line = f"- PR Title: `{pr_title}`\n" if pr_title else ""
    tag_hint = release_tag or "vX.Y.Z (next patch tag)"
    if pr_already_merged:
        pr_merge_step = (
            f"2. The active PR/branch has already been merged deterministically into `{default_branch}`. "
            f"Confirm you are on `{default_branch}` with the latest merged commits."
        )
    elif pr_url:
        pr_merge_step = (
            f"2. Merge the active PR (`{pr_url}`) into `{default_branch}` using "
            f"`gh pr merge {pr_url} --merge --delete-branch` (or `--merge` if branch deletion is managed by GitHub), "
            f"then run `git checkout {default_branch} && git pull origin {default_branch}`."
        )
    else:
        pr_merge_step = (
            f"2. Ensure `{branch_name or 'the feature branch'}` is pushed and merged into `{default_branch}` "
            f"(merge any open PR via `gh pr merge` or merge locally and push `{default_branch}`)."
        )
    return (
        "You are running as Stage 5 (Release Gate — PR Merge, Build & GitHub Release) in the Persistence Pipeline.\n"
        "All upstream verification stages (Deterministic Quality Gates, Art Reviewer, and Code Review) have PASSED.\n\n"
        f"{resume_note}"
        "RELEASE CONTEXT:\n"
        f"- Target Release Tag: `{tag_hint}`\n"
        f"- Active Branch: `{branch_name or 'HEAD'}`\n"
        f"- Default Branch: `{default_branch}`\n"
        f"{pr_line}"
        f"{title_line}\n"
        f"Repository context:\n{git_ctx}\n\n"
        "STAGE 5 RELEASE INSTRUCTIONS:\n"
        "1. Verify clean git status and run the repository's final verification and release build "
        "(e.g., `tools/verify-all.sh`, Shipping/release build + notices verification if applicable to this repo, or project build/package script).\n"
        f"{pr_merge_step}\n"
        f"3. Tag `{tag_hint}` on `{default_branch}` and push the tag to `origin`.\n"
        f"4. Publish the GitHub Release via `gh release create {tag_hint}` (attaching built release artifacts if produced) and clean up merged temporary local branches.\n"
        "5. Output a concise Release Completion Report ending with:\n"
        f"   RELEASE_TAG: {tag_hint}\n"
        "   RELEASE_URL: <https://github.com/.../releases/tag/...>\n"
        "   VERDICT: PASS (or VERDICT: FAIL if build, PR merge, or release failed)\n"
    )


def _ensure_pr_merged(
    project_dir: Path,
    *,
    pr_url: str,
    branch_name: str,
    default_branch: str,
    log_path: Path,
) -> tuple[bool, bool, str]:
    """Deterministically verify that the active PR / feature branch is merged into default_branch.
    If still open, merge it automatically via `gh pr merge` (or local git merge when no GitHub PR URL is present).
    Returns (ok, merged_verified, note_or_error).
    """
    def _log(msg: str) -> None:
        try:
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"\n[release-merge] {msg}\n")
        except OSError:
            pass

    if pr_url:
        gh_bin = shutil.which("gh") or "gh"

        def _gh_pr_is_merged() -> bool:
            vp = _run_cmd([gh_bin, "pr", "view", pr_url, "--json", "state"], cwd=project_dir, timeout=45)
            if vp.returncode != 0:
                return False
            try:
                info = json.loads(vp.stdout or "{}")
                return str(info.get("state") or "").upper() == "MERGED"
            except Exception:
                return False

        # 1. Check current PR state via gh
        if _gh_pr_is_merged():
            _log(f"Verified PR already MERGED: {pr_url}")
            return True, True, "PR already merged."

        # 2. PR is still open (or view returned non-merged) -> merge deterministically
        cur_before_p = _run_cmd(["git", "-C", str(project_dir), "rev-parse", "--abbrev-ref", "HEAD"], cwd=project_dir, timeout=15)
        cur_before = cur_before_p.stdout.strip() if cur_before_p.returncode == 0 else ""
        temp_branch = (
            cur_before
            if cur_before.startswith("persistence/pr-")
            else (branch_name if branch_name.startswith("persistence/pr-") else "")
        )
        _log(f"Merging active PR into {default_branch}: {pr_url}")
        merge_proc = _run_cmd([gh_bin, "pr", "merge", pr_url, "--merge", "--delete-branch"], cwd=project_dir, timeout=90)
        merged_ok = merge_proc.returncode == 0
        if not merged_ok:
            # `gh pr merge --delete-branch` can succeed on GitHub and fail locally if another worktree holds the branch
            if _gh_pr_is_merged():
                merged_ok = True
            else:
                # Retry without --delete-branch in case local checkout/worktree blocks branch deletion
                merge_proc = _run_cmd([gh_bin, "pr", "merge", pr_url, "--merge"], cwd=project_dir, timeout=90)
                merged_ok = merge_proc.returncode == 0 or _gh_pr_is_merged()
        if not merged_ok:
            err = (merge_proc.stderr or merge_proc.stdout or "gh pr merge failed").strip()
            _log(f"ERROR: Failed to merge PR {pr_url}: {err}")
            return False, False, f"Failed to merge PR ({pr_url}): {err}"

        _log(f"Merged PR successfully: {pr_url}")
        # Best-effort sync local default branch and clean up any temporary persistence/pr-* branch
        try:
            co_def = _run_cmd(["git", "-C", str(project_dir), "checkout", default_branch], cwd=project_dir, timeout=30)
            _run_cmd(["git", "-C", str(project_dir), "pull", "--ff-only", "origin", default_branch], cwd=project_dir, timeout=60)
            if co_def.returncode == 0 and temp_branch:
                _run_cmd(["git", "-C", str(project_dir), "branch", "-D", temp_branch], cwd=project_dir, timeout=15)
        except Exception:
            pass
        return True, True, f"Merged PR {pr_url} into {default_branch}."

    # Local branch fallback (no GitHub PR URL)
    if branch_name and default_branch and branch_name != default_branch:
        try:
            has_branch = _run_cmd(["git", "-C", str(project_dir), "rev-parse", "--verify", f"refs/heads/{branch_name}"], cwd=project_dir, timeout=15)
            has_default = _run_cmd(["git", "-C", str(project_dir), "rev-parse", "--verify", f"refs/heads/{default_branch}"], cwd=project_dir, timeout=15)
            if has_branch.returncode == 0 and has_default.returncode == 0:
                anc = _run_cmd(["git", "-C", str(project_dir), "merge-base", "--is-ancestor", branch_name, default_branch], cwd=project_dir, timeout=15)
                if anc.returncode == 0:
                    _log(f"Verified branch {branch_name} is already merged into {default_branch}.")
                    return True, True, f"Branch {branch_name} already merged into {default_branch}."
                _log(f"Merging branch {branch_name} into {default_branch}...")
                co = _run_cmd(["git", "-C", str(project_dir), "checkout", default_branch], cwd=project_dir, timeout=30)
                if co.returncode != 0:
                    err = (co.stderr or co.stdout).strip()
                    return False, False, f"Failed to checkout {default_branch} for merge: {err}"
                mg = _run_cmd(
                    ["git", "-C", str(project_dir), "merge", "--no-ff", branch_name, "-m", f"Merge branch '{branch_name}' into {default_branch}"],
                    cwd=project_dir,
                    timeout=60,
                )
                if mg.returncode != 0:
                    err = (mg.stderr or mg.stdout).strip()
                    return False, False, f"Failed to merge {branch_name} into {default_branch}: {err}"
                has_origin = _run_cmd(["git", "-C", str(project_dir), "remote", "get-url", "origin"], cwd=project_dir, timeout=10)
                if has_origin.returncode == 0 and has_origin.stdout.strip():
                    _run_cmd(["git", "-C", str(project_dir), "push", "origin", default_branch], cwd=project_dir, timeout=90)
                _log(f"Merged {branch_name} into {default_branch}.")
                return True, True, f"Merged {branch_name} into {default_branch}."
        except Exception as exc:
            return False, False, f"Branch merge check failed: {exc}"

    return True, False, ""


def _extract_release_metadata(text: str, fallback_tag: str = "") -> tuple[str, str]:
    tag_match = re.findall(r"(?im)^\s*(?:\*\*)?RELEASE[_\s-]*TAG(?:\*\*)?\s*:\s*`?([A-Za-z0-9._+-]+)`?", text)
    release_tag = tag_match[-1].strip() if tag_match else fallback_tag

    url_match = re.findall(r"(?im)^\s*(?:\*\*)?RELEASE[_\s-]*URL(?:\*\*)?\s*:\s*`?(https?://\S+?)`?\s*$", text)
    if url_match:
        release_url = url_match[-1].strip()
    else:
        gh_urls = re.findall(r"https?://github\.com/[^\s)\]`\"']+/releases/tag/[^\s)\]`\"']+", text)
        release_url = gh_urls[-1].strip() if gh_urls else ""
    return release_tag, release_url


def _execute_release_stage_sync(
    project_id: str,
    project_dir: Path,
    orch_dir: Path,
    active_ctx: dict[str, Any],
    *,
    is_resume: bool = False,
) -> tuple[str, str]:
    """Execute Stage 5 (Release — PR Merge, Build & GitHub Release) via pi-profile orchestrator."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_id = f"release-{stamp}-{uuid.uuid4().hex[:6]}"
    run_dir = _state_dir(orch_dir) / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    log_path = run_dir / "release.log"
    report_path = run_dir / "release.report.md"

    with _LOCK:
        st = _load_project_state(orch_dir)
        prev_attempt = int(st["stages"][RELEASE_STAGE_ID].get("attempt") or 0)
        routing = _resolve_stage_routing(RELEASE_STAGE_ID, st["stage_overrides"])
        active_pr = st.get("active_pr") if isinstance(st.get("active_pr"), dict) else {}
        branch_name, default_branch = _git_branch_and_base(project_dir, active_pr)
        pr_url = str(active_pr.get("url") or "")
        pr_title = str(active_pr.get("title") or "")
        release_tag = ""

    # Determine next patch release tag from repo tags/version via next-patch-version.sh
    _, next_ver_script = get_skill_scripts()
    if next_ver_script.is_file():
        try:
            vp = _run_cmd([_bash(), str(next_ver_script), "-C", str(project_dir)], cwd=project_dir, timeout=30)
            if vp.returncode == 0:
                vinfo = parse_kv_output(vp.stdout)
                release_tag = vinfo.get("NEXT_TAG") or ""
                if not default_branch and vinfo.get("DEFAULT_BRANCH"):
                    default_branch = vinfo["DEFAULT_BRANCH"]
        except Exception:
            pass

    with _LOCK:
        st = _load_project_state(orch_dir)
        rec = _default_stage_record(RELEASE_STAGE_ID)
        rec.update(
            {
                "status": "running",
                "attempt": prev_attempt + 1,
                "run_id": run_id,
                "started_utc": _utc_now(),
                "started_epoch": time.time(),
                "raw_log_path": str(log_path),
                "last_message_path": str(report_path),
                "provider": routing["provider"],
                "model": routing["model"],
                "thinking": routing["thinking"],
                "release_tag": release_tag,
                "pr_url": pr_url,
                "pr_merged": False,
                "branch_name": branch_name,
                "default_branch": default_branch,
                "command_label": f"pi-profile orchestrator ({routing['provider']}/{routing['model']} {routing['thinking']})",
            }
        )
        st["stages"][RELEASE_STAGE_ID] = rec
        _save_project_state(orch_dir, st)

    log_path.write_text(
        f"Stage: Release (Build & GitHub Release)\n"
        f"Role:  orchestrator ({routing['provider']}/{routing['model']} thinking={routing['thinking']})\n"
        f"Tag:   {release_tag or '(auto)'}  Branch: {branch_name or 'HEAD'} -> {default_branch}\n"
        f"CWD:   {project_dir}\n\n",
        encoding="utf-8",
    )

    # Step 1: Deterministically merge the active PR / feature branch into default_branch BEFORE running
    # build, tagging, and GitHub Release so tags/releases are never created on an unmerged branch.
    pr_merged = False
    if pr_url or (branch_name and default_branch and branch_name != default_branch):
        merge_ok, pr_merged, merge_note = _ensure_pr_merged(
            project_dir,
            pr_url=pr_url,
            branch_name=branch_name,
            default_branch=default_branch,
            log_path=log_path,
        )
        if not merge_ok:
            report_path.write_text(f"VERDICT: FAIL\n\n{merge_note}\n", encoding="utf-8")
            with _LOCK:
                st = _load_project_state(orch_dir)
                r = st["stages"][RELEASE_STAGE_ID]
                r["pid"] = None
                r["pid_starttime"] = ""
                r["exit_code"] = 1
                r["verdict"] = "FAIL"
                r["status"] = "failed"
                r["finished_utc"] = _utc_now()
                if r.get("started_epoch"):
                    r["elapsed_seconds"] = max(0, int(time.time() - float(r["started_epoch"])))
                r["release_tag"] = release_tag
                r["pr_url"] = pr_url
                r["pr_merged"] = False
                r["findings_summary"] = merge_note[:4000]
                r["error"] = merge_note
                st["runs"] = ([_archive_run_entry(r)] + st["runs"])[:MAX_HISTORY_RUNS]
                _save_project_state(orch_dir, st)
            return "FAIL", merge_note
        with _LOCK:
            st = _load_project_state(orch_dir)
            st["stages"][RELEASE_STAGE_ID]["pr_merged"] = pr_merged
            _save_project_state(orch_dir, st)

    prompt_text = _build_release_prompt(
        project_dir,
        release_tag=release_tag,
        branch_name=branch_name,
        default_branch=default_branch,
        pr_url=pr_url,
        pr_title=pr_title,
        is_resume=is_resume,
        pr_already_merged=pr_merged,
    )
    prompt_path = run_dir / "release.prompt.md"
    prompt_path.write_text(prompt_text, encoding="utf-8")
    cmd = [
        *_pi_profile_command(),
        "orchestrator",
        "--",
        "-p",
        "--mode",
        "json",
        "--provider",
        routing["provider"],
        "--model",
        routing["model"],
        "--thinking",
        routing["thinking"],
        "--no-session",
        "--no-skills",
        "--no-prompt-templates",
        "--no-themes",
        "--approve",
        "--exclude-tools",
        "subagent,openwiki_*",
    ]

    rc = 1
    proc: subprocess.Popen[str] | None = None
    try:
        with prompt_path.open("r", encoding="utf-8") as pfh, log_path.open("a", encoding="utf-8", buffering=1) as fh:
            proc = subprocess.Popen(
                cmd,
                cwd=str(project_dir),
                stdin=pfh,
                stdout=fh,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_clean_pi_env(),
                start_new_session=True,
            )
            with _LOCK:
                active_ctx["proc"] = proc
                if os.name == "nt":
                    active_ctx["job"] = _WindowsJob(proc)
                st = _load_project_state(orch_dir)
                st["stages"][RELEASE_STAGE_ID]["pid"] = proc.pid
                st["stages"][RELEASE_STAGE_ID]["pid_starttime"] = _get_pid_starttime(proc.pid)
                _save_project_state(orch_dir, st)
            try:
                rc = proc.wait(timeout=RELEASE_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                job = active_ctx.get("job")
                if job:
                    job.terminate()
                    job.wait_empty(timeout=2.0)
                else:
                    _terminate_pid(proc.pid)
                rc = 124
                fh.write(f"\nERROR: Release stage timed out after {RELEASE_TIMEOUT_SECONDS}s.\n")
    except Exception as exc:
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"\nERROR: Failed to run Release stage: {exc}\n")
        rc = 1
    finally:
        with _LOCK:
            active_ctx["proc"] = None
            job = active_ctx.pop("job", None)
            if job:
                job.close()

    stopped = bool(active_ctx.get("stop_requested"))
    assistant_text = extract_pi_assistant_text_from_file(log_path)
    tail_fallback = _safe_read_tail(log_path, max_lines=200)
    if stopped:
        verdict, summary = "STOPPED", "Stopped by user."
    else:
        verdict, summary = parse_review_verdict(assistant_text or tail_fallback, rc)
        if verdict == "SKIP":
            verdict = "FAIL"
            summary = "Release stage cannot be skipped; explicit VERDICT: PASS required."

    parsed_tag, parsed_url = _extract_release_metadata(assistant_text or tail_fallback, fallback_tag=release_tag)
    merge_err = ""
    if not stopped and verdict == "PASS" and not pr_merged and (pr_url or (branch_name and default_branch and branch_name != default_branch)):
        merge_ok, pr_merged, merge_note = _ensure_pr_merged(
            project_dir,
            pr_url=pr_url,
            branch_name=branch_name,
            default_branch=default_branch,
            log_path=log_path,
        )
        if not merge_ok:
            verdict = "FAIL"
            merge_err = merge_note
            summary = f"{summary}\n\n{merge_note}".strip()

    tag_verified = False
    if not stopped and verdict == "PASS" and parsed_tag:
        try:
            tv = _run_cmd(["git", "-C", str(project_dir), "rev-parse", "--verify", f"refs/tags/{parsed_tag}"], cwd=project_dir, timeout=15)
            tag_verified = tv.returncode == 0
        except Exception:
            tag_verified = False

    report_path.write_text(assistant_text or tail_fallback, encoding="utf-8")

    with _LOCK:
        st = _load_project_state(orch_dir)
        r = st["stages"][RELEASE_STAGE_ID]
        r["pid"] = None
        r["pid_starttime"] = ""
        r["exit_code"] = rc
        r["verdict"] = verdict
        r["status"] = "stopped" if stopped else ("completed" if verdict == "PASS" else "failed")
        r["finished_utc"] = _utc_now()
        if r.get("started_epoch"):
            r["elapsed_seconds"] = max(0, int(time.time() - float(r["started_epoch"])))
        r["release_tag"] = parsed_tag
        r["release_url"] = parsed_url
        r["pr_url"] = pr_url
        r["pr_merged"] = pr_merged
        r["tag_verified"] = tag_verified
        r["findings_summary"] = summary[:4000]
        if verdict == "FAIL" and not stopped:
            r["error"] = merge_err or f"Release stage failed (exit {rc})."
        st["runs"] = ([_archive_run_entry(r)] + st["runs"])[:MAX_HISTORY_RUNS]
        _save_project_state(orch_dir, st)

    return verdict, (assistant_text or summary)


def _run_orchestrator_loop_sync(
    project_id: str,
    project_dir: Path,
    orch_dir: Path,
    active_ctx: dict[str, Any],
    *,
    resume: bool = False,
) -> None:
    """Supervise Stage 2 (Quality Gates) -> Stage 3 (Art Reviewer) -> Stage 4 (Code Review),
    spawning Remediation tasks on any failure, then automatically run Stage 5 (Release)
    once all verification stages pass."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_id = f"orch-{stamp}-{uuid.uuid4().hex[:6]}"
    run_dir = _state_dir(orch_dir) / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    orch_log = run_dir / "orchestrator.log"
    orch_report = run_dir / "orchestrator.report.md"

    start_idx = 0
    resume_directly_to_release = False
    active_pr_snapshot: dict[str, Any] | None = None
    with _LOCK:
        st = _load_project_state(orch_dir)
        prev_attempt = int(st["stages"][ORCHESTRATOR_STAGE_ID].get("attempt") or 0)
        stage_rem_limits = dict(st["stage_remediation_passes"])
        active_pr_snapshot = dict(st["active_pr"]) if isinstance(st.get("active_pr"), dict) else None
        if resume:
            for idx, sid in enumerate(POST_EXEC_STAGE_IDS):
                srec = st["stages"][sid]
                if not (srec.get("status") == "completed" and _verdict_passed(srec.get("verdict"))):
                    start_idx = idx
                    break
            else:
                resume_directly_to_release = True
                start_idx = len(POST_EXEC_STAGE_IDS)
        first_step = RELEASE_STAGE_ID if resume_directly_to_release else POST_EXEC_STAGE_IDS[start_idx]
        passes_by_stage: dict[str, int] = {sid: 0 for sid in POST_EXEC_STAGE_IDS}
        for sid in POST_EXEC_STAGE_IDS:
            st["stages"][sid]["remediation_passes_used"] = 0
            st["stages"][sid]["remediation_passes_limit"] = stage_rem_limits[sid]
        rec = _default_stage_record(ORCHESTRATOR_STAGE_ID)
        rec.update(
            {
                "status": "running",
                "attempt": prev_attempt + 1,
                "run_id": run_id,
                "started_utc": _utc_now(),
                "started_epoch": time.time(),
                "raw_log_path": str(orch_log),
                "last_message_path": str(orch_report),
                "current_step": first_step,
                "remediation_passes_used": 0,
                "remediation_passes_by_stage": dict(passes_by_stage),
                "active_remediation_id": "",
            }
        )
        st["stages"][ORCHESTRATOR_STAGE_ID] = rec
        _save_project_state(orch_dir, st)

    pr_banner = (
        f" for PR #{active_pr_snapshot['number']} ({active_pr_snapshot.get('title') or ''})"
        if active_pr_snapshot and active_pr_snapshot.get("number")
        else ""
    )
    _append_orch_log(
        orch_log,
        f"Orchestrator {'resumed' if resume else 'started'}{pr_banner} at {first_step} "
        f"(run_id={run_id}, remediation_limits={stage_rem_limits}).",
    )
    stage_idx = start_idx
    final_status = "completed"
    final_verdict = "PASS"
    final_error = ""
    art_passed_head = ""
    art_passed_verdict = ""

    while stage_idx < len(POST_EXEC_STAGE_IDS):
        if active_ctx.get("stop_requested"):
            final_status = "stopped"
            final_verdict = "STOPPED"
            _append_orch_log(orch_log, "Stop requested; halting Orchestrator loop.")
            break

        sid = POST_EXEC_STAGE_IDS[stage_idx]

        # Optimization: after a non-art remediation (e.g. Code Review fix), skip redundant Art Reviewer
        # LLM re-run if Art Reviewer already passed/skipped in this run and no art/UI files changed since.
        if sid == ART_REVIEWER_STAGE_ID and art_passed_head:
            changed_since_art = _git_changed_files_since(project_dir, art_passed_head)
            if changed_since_art is not None and not _touches_art_or_ui_files(changed_since_art):
                _append_orch_log(
                    orch_log,
                    f"Skipping redundant Art Reviewer re-run (previous verdict={art_passed_verdict}; "
                    f"remediation touched no art/UI files: {changed_since_art[:10]}).",
                )
                stage_idx += 1
                continue

        with _LOCK:
            st = _load_project_state(orch_dir)
            stage_rem_limits = dict(st["stage_remediation_passes"])
            st["stages"][ORCHESTRATOR_STAGE_ID]["current_step"] = sid
            st["stages"][ORCHESTRATOR_STAGE_ID]["remediation_passes_used"] = sum(passes_by_stage.values())
            st["stages"][ORCHESTRATOR_STAGE_ID]["remediation_passes_by_stage"] = dict(passes_by_stage)
            _save_project_state(orch_dir, st)

        _append_orch_log(orch_log, f"Running {STAGE_SPEC_BY_ID[sid]['name']} ({sid})...")
        if sid == QUALITY_GATES_STAGE_ID:
            verdict, findings = _execute_quality_gates_sync(project_id, project_dir, orch_dir, active_ctx)
        else:
            verdict, findings = _execute_review_stage_sync(sid, project_id, project_dir, orch_dir, active_ctx)

        _append_orch_log(orch_log, f"Stage {sid} finished with verdict={verdict}.")
        if active_ctx.get("stop_requested") or verdict == "STOPPED":
            final_status = "stopped"
            final_verdict = "STOPPED"
            break

        if _verdict_passed(verdict):
            if sid == ART_REVIEWER_STAGE_ID:
                art_passed_head = _git_head_sha(project_dir)
                art_passed_verdict = verdict
            stage_idx += 1
            continue

        # Stage failed -> check this stage's own remediation pass budget
        stage_limit = int(stage_rem_limits.get(sid, DEFAULT_STAGE_REMEDIATION_PASSES[sid]))
        if passes_by_stage[sid] >= stage_limit:
            final_status = "failed"
            final_verdict = "FAIL"
            final_error = f"{STAGE_SPEC_BY_ID[sid]['name']} failed and its remediation budget ({stage_limit} passes) is exhausted."
            _append_orch_log(orch_log, f"FAIL: {final_error}")
            break

        passes_by_stage[sid] += 1
        stage_pass_num = passes_by_stage[sid]
        _append_orch_log(orch_log, f"Issues found in {sid} -> spawning Remediation pass {stage_pass_num}/{stage_limit}...")
        with _LOCK:
            st = _load_project_state(orch_dir)
            st["stages"][sid]["remediation_passes_used"] = stage_pass_num
            st["stages"][ORCHESTRATOR_STAGE_ID]["current_step"] = f"remediation:{sid}"
            st["stages"][ORCHESTRATOR_STAGE_ID]["remediation_passes_used"] = sum(passes_by_stage.values())
            st["stages"][ORCHESTRATOR_STAGE_ID]["remediation_passes_by_stage"] = dict(passes_by_stage)
            _save_project_state(orch_dir, st)

        rem_ok, rem_rec = _execute_remediation_sync(
            project_id,
            project_dir,
            orch_dir,
            source_stage=sid,
            findings_text=findings,
            pass_number=stage_pass_num,
            active_ctx=active_ctx,
        )
        _append_orch_log(
            orch_log,
            f"Remediation {rem_rec.get('id')} finished (status={rem_rec.get('status')}, "
            f"changes_made={rem_rec.get('changes_made')}, commit={rem_rec.get('commit_sha') or 'working-tree'}).",
        )
        if active_ctx.get("stop_requested"):
            final_status = "stopped"
            final_verdict = "STOPPED"
            break
        if not rem_ok:
            final_status = "failed"
            final_verdict = "FAIL"
            final_error = f"Remediation {rem_rec.get('id')} for {sid} failed: {rem_rec.get('error') or 'unknown error'}"
            _append_orch_log(orch_log, f"FAIL: {final_error}")
            break
        if rem_rec.get("changes_made") is False:
            final_status = "failed"
            final_verdict = "FAIL"
            final_error = (
                f"Remediation {rem_rec.get('id')} for {sid} exited 0 without modifying any files; "
                "halted re-verification loop to avoid repeating identical failure."
            )
            _append_orch_log(orch_log, f"FAIL: {final_error}")
            break

        _append_orch_log(orch_log, "Remediation succeeded -> re-verifying from Deterministic Quality Gates.")
        stage_idx = 0

    # Once Quality Gates, Art Reviewer, and Code Review ALL check out -> run Stage 5 (Release)
    if final_status == "completed" and not active_ctx.get("stop_requested"):
        with _LOCK:
            st = _load_project_state(orch_dir)
            st["stages"][ORCHESTRATOR_STAGE_ID]["current_step"] = RELEASE_STAGE_ID
            _save_project_state(orch_dir, st)
        _append_orch_log(orch_log, "All verification stages passed -> running Stage 5 (Release: PR Merge, Build & GitHub Release)...")
        rel_verdict, rel_summary = _execute_release_stage_sync(
            project_id,
            project_dir,
            orch_dir,
            active_ctx,
            is_resume=resume_directly_to_release,
        )
        _append_orch_log(orch_log, f"Stage {RELEASE_STAGE_ID} finished with verdict={rel_verdict}.")
        if active_ctx.get("stop_requested") or rel_verdict == "STOPPED":
            final_status = "stopped"
            final_verdict = "STOPPED"
        elif rel_verdict != "PASS":
            final_status = "failed"
            final_verdict = "FAIL"
            final_error = f"Release stage failed: {rel_summary[:400]}"

    summary_msg = (
        "All verification stages passed and Release (PR merge, build & GitHub Release) completed."
        if final_status == "completed"
        else (final_error or "Orchestrator stopped by user.")
    )
    total_passes_used = sum(passes_by_stage.values())
    _append_orch_log(orch_log, f"Orchestrator finished: status={final_status} verdict={final_verdict}. {summary_msg}")
    orch_report.write_text(
        f"# Persistence Orchestrator Report\n\n"
        f"- **Status:** `{final_status}`\n"
        f"- **Verdict:** `{final_verdict}`\n"
        f"- **Remediation passes used:** `{total_passes_used}` (`{passes_by_stage}`)\n\n"
        f"{summary_msg}\n",
        encoding="utf-8",
    )

    final_sha = _git_head_sha(project_dir)
    with _LOCK:
        st = _load_project_state(orch_dir)
        r = st["stages"][ORCHESTRATOR_STAGE_ID]
        r["status"] = final_status
        r["verdict"] = final_verdict
        r["exit_code"] = 0 if final_status == "completed" else 1
        r["current_step"] = ""
        r["remediation_passes_used"] = total_passes_used
        r["remediation_passes_by_stage"] = dict(passes_by_stage)
        r["findings_summary"] = summary_msg
        r["error"] = final_error
        r["finished_utc"] = _utc_now()
        if r.get("started_epoch"):
            r["elapsed_seconds"] = max(0, int(time.time() - float(r["started_epoch"])))
        if active_pr_snapshot and active_pr_snapshot.get("number"):
            pr_key = str(active_pr_snapshot["number"])
            proc_entry = dict(st["processed_prs"].get(pr_key) or {})
            proc_entry.update(
                {
                    "number": int(active_pr_snapshot["number"]),
                    "title": str(active_pr_snapshot.get("title") or ""),
                    "url": str(active_pr_snapshot.get("url") or ""),
                    "head_sha": str(proc_entry.get("head_sha") or active_pr_snapshot.get("head_sha") or ""),
                    "final_head_sha": final_sha or str(active_pr_snapshot.get("head_sha") or ""),
                    "status": final_status,
                    "verdict": final_verdict,
                    "finished_utc": _utc_now(),
                }
            )
            st["processed_prs"][pr_key] = proc_entry
        st["runs"] = ([_archive_run_entry(r)] + st["runs"])[:MAX_HISTORY_RUNS]
        _save_project_state(orch_dir, st)


def activate_pr(
    project: dict[str, Any],
    pr: dict[str, Any],
    *,
    source: str = "auto",
    force: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Grab an open [PERSISTENCE] pull request, check out its branch, and immediately activate Orchestrator."""
    project_id = str(project.get("id") or "")
    if not project.get("local_cloned", True) or not project.get("path"):
        return 400, {"error": "Project is not cloned locally. Clone it first before activating a PR."}

    project_dir = Path(project["path"])
    orch_dir = Path(project["orch_dir"]) if project.get("orch_dir") else (project_dir / ".orchestrator")
    if not project_dir.is_dir():
        return 400, {"error": f"Project directory does not exist: {project_dir}"}

    pr_num = int(pr.get("number") or 0)
    pr_title = str(pr.get("title") or "").strip()
    if pr_num <= 0:
        return 400, {"error": "Invalid pull request number."}
    if not force and not is_persistence_pr_title(pr_title):
        return 400, {"error": f"PR #{pr_num} title does not contain {PR_TITLE_MARKER}."}

    root = codex_guard.workspace_root(project_dir).resolve()
    active_ctx: dict[str, Any] = {
        "stage_id": ORCHESTRATOR_STAGE_ID,
        "run_id": f"pr-{pr_num}-{uuid.uuid4().hex[:6]}",
        "proc": None,
        "stop_requested": False,
        "starting": True,
        "thread": None,
    }

    ownership: ExitStack | None = None
    with _LOCK, ExitStack() as startup:
        if startup.enter_context(codex_guard.lease(root, "pipeline")) is None or codex_guard.busy(root):
            return 409, {"error": "Codex or Persistence pipeline is already running in this workspace."}
        st = _load_project_state(orch_dir)
        st = _reconcile_state_locked(project_id, orch_dir, st, project_dir=project_dir)
        busy, busy_stage = _is_project_busy_locked(project_id, st, project_dir=project_dir, check_pipeline_lease=False)
        if busy:
            return 409, {"error": f"Persistence pipeline is already running ({busy_stage})."}
        if not force and _pr_already_processed(st, pr):
            return 200, {"ok": True, "skipped": True, "reason": f"PR #{pr_num} revision already processed."}
        _ACTIVE_RUNS[project_id] = active_ctx
        ownership = startup.pop_all()

    # Fetch and check out the PR branch outside _LOCK while holding the pipeline lease + _ACTIVE_RUNS slot
    co_ok, checked_out_branch, co_err = _checkout_pr_branch(project_dir, pr)
    if not co_ok:
        with _LOCK:
            if _ACTIVE_RUNS.get(project_id) is active_ctx:
                _ACTIVE_RUNS.pop(project_id, None)
            watch_entry = dict(_PR_WATCH_STATUS.get(project_id) or {})
            watch_entry["last_error"] = co_err
            _PR_WATCH_STATUS[project_id] = watch_entry
            if ownership is not None:
                ownership.close()
        return 400, {"error": co_err}

    grabbed_utc = _utc_now()
    remote_head_branch = str(pr.get("head_branch") or "").strip()
    active_pr_record: dict[str, Any] = {
        "number": pr_num,
        "title": pr_title,
        "body": str(pr.get("body") or "")[:32000],
        "url": str(pr.get("url") or "").strip(),
        "head_branch": remote_head_branch or checked_out_branch,
        "local_branch": checked_out_branch or remote_head_branch,
        "base_branch": str(pr.get("base_branch") or "main").strip() or "main",
        "head_sha": str(pr.get("head_sha") or "").strip() or _git_head_sha(project_dir),
        "author": str(pr.get("author") or "").strip(),
        "is_draft": bool(pr.get("is_draft")),
        "grabbed_utc": grabbed_utc,
        "source": source,
    }

    with _LOCK:
        st = _load_project_state(orch_dir)
        st["workspace_root"] = str(root)
        st["active_pr"] = active_pr_record
        # Reset pipeline stages cleanly for the newly grabbed PR while preserving settings & model overrides
        for sid in STAGE_IDS:
            fresh = _default_stage_record(sid)
            if sid in POST_EXEC_STAGE_IDS:
                fresh["remediation_passes_limit"] = st["stage_remediation_passes"][sid]
            st["stages"][sid] = fresh
        st["processed_prs"][str(pr_num)] = {
            "number": pr_num,
            "title": pr_title,
            "url": active_pr_record["url"],
            "head_sha": active_pr_record["head_sha"],
            "final_head_sha": active_pr_record["head_sha"],
            "status": "running",
            "verdict": "",
            "grabbed_utc": grabbed_utc,
        }
        _save_project_state(orch_dir, st)

        watch_entry = dict(_PR_WATCH_STATUS.get(project_id) or {})
        watch_entry["last_error"] = ""
        _PR_WATCH_STATUS[project_id] = watch_entry

        def _runner() -> None:
            try:
                _run_orchestrator_loop_sync(project_id, project_dir, orch_dir, active_ctx, resume=False)
            finally:
                with _LOCK:
                    if _ACTIVE_RUNS.get(project_id) is active_ctx:
                        _ACTIVE_RUNS.pop(project_id, None)
                    if ownership is not None:
                        ownership.close()

        worker = threading.Thread(target=_runner, name=f"persistence-pr-{pr_num}", daemon=True)
        active_ctx["thread"] = worker
        active_ctx["starting"] = False
        try:
            worker.start()
        except Exception as exc:
            if _ACTIVE_RUNS.get(project_id) is active_ctx:
                _ACTIVE_RUNS.pop(project_id, None)
            if ownership is not None:
                ownership.close()
            return 500, {"error": f"Could not activate PR #{pr_num}: {exc}"}

    return 200, {
        "ok": True,
        "activated_pr": active_pr_record,
        "state": get_persistence_state(project),
    }


def poll_project_prs(
    project: dict[str, Any],
    *,
    auto_activate: bool = True,
) -> dict[str, Any]:
    """Poll open pull requests for a single project; auto-grab and activate the first matching [PERSISTENCE] PR."""
    project_id = str(project.get("id") or "")
    checked_utc = _utc_now()
    if not project.get("local_cloned", True) or not project.get("path"):
        return {
            "project": project_id,
            "checked_utc": checked_utc,
            "open_matching_prs": [],
            "activated_pr": None,
            "error": "",
        }
    project_dir = Path(project["path"])
    if not project_dir.is_dir():
        return {
            "project": project_id,
            "checked_utc": checked_utc,
            "open_matching_prs": [],
            "activated_pr": None,
            "error": "",
        }
    orch_dir = Path(project["orch_dir"]) if project.get("orch_dir") else (project_dir / ".orchestrator")

    matches, err = list_open_persistence_prs(project)
    with _LOCK:
        _PR_WATCH_STATUS[project_id] = {
            "last_checked_utc": checked_utc,
            "last_error": err,
            "open_matching_prs": [dict(m) for m in matches],
        }

    activated_pr: dict[str, Any] | None = None
    activation_err = err
    if auto_activate and not err and matches:
        with _LOCK:
            st = _load_project_state(orch_dir)
            st = _reconcile_state_locked(project_id, orch_dir, st, project_dir=project_dir)
            busy, _ = _is_project_busy_locked(project_id, st, project_dir=project_dir)
        if not busy:
            for candidate in matches:
                if candidate.get("is_draft"):
                    continue
                with _LOCK:
                    st_check = _load_project_state(orch_dir)
                    already_done = _pr_already_processed(st_check, candidate)
                if already_done:
                    continue
                code, resp = activate_pr(project, candidate, source="auto", force=False)
                if code == 200 and resp.get("activated_pr"):
                    activated_pr = resp["activated_pr"]
                    break
                if code == 409:
                    break
                if code >= 400 and resp.get("error"):
                    activation_err = str(resp["error"])
                    break

    return {
        "project": project_id,
        "checked_utc": checked_utc,
        "open_matching_prs": matches,
        "activated_pr": activated_pr,
        "error": activation_err,
    }


def poll_and_activate_projects(projects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Poll all locally cloned projects for open [PERSISTENCE] PRs and immediately activate matching PRs."""
    events: list[dict[str, Any]] = []
    for proj in projects:
        if not proj.get("local_cloned", True) or not proj.get("path"):
            continue
        res = poll_project_prs(proj, auto_activate=True)
        if res.get("activated_pr"):
            events.append(res)
    return events


def activate_pr_by_number(
    project: dict[str, Any],
    pr_number: int,
    *,
    force: bool = True,
) -> tuple[int, dict[str, Any]]:
    """Find an open PR by number (from cache or fresh gh poll) and immediately activate it."""
    if pr_number <= 0:
        return 400, {"error": f"Invalid pr_number: {pr_number}"}
    matches, err = list_open_persistence_prs(project)
    project_id = str(project.get("id") or "")
    if not err:
        with _LOCK:
            _PR_WATCH_STATUS[project_id] = {
                "last_checked_utc": _utc_now(),
                "last_error": "",
                "open_matching_prs": [dict(m) for m in matches],
            }
    target = next((m for m in matches if int(m.get("number") or 0) == pr_number), None)
    if target is None:
        if err:
            return 502, {"error": err}
        return 404, {"error": f"No open {PR_TITLE_MARKER} pull request #{pr_number} found."}
    return activate_pr(project, target, source="manual", force=force)


def start_stage(
    project: dict[str, Any],
    *,
    stage_id: str,
    thinking: str = "",
    provider: str = "",
    model: str = "",
    resume: bool = False,
) -> tuple[int, dict[str, Any]]:
    sid = str(stage_id or "").strip().lower()
    if sid not in STAGE_SPEC_BY_ID:
        return 400, {"error": f"Unknown Persistence stage: {stage_id}"}

    project_id = str(project.get("id") or "")
    if not project.get("local_cloned", True) or not project.get("path"):
        return 400, {"error": "Project is not cloned locally."}
    project_dir = Path(project["path"])
    orch_dir = Path(project["orch_dir"]) if project.get("orch_dir") else (project_dir / ".orchestrator")
    if not project_dir.is_dir():
        return 400, {"error": f"Project directory does not exist: {project_dir}"}

    root = codex_guard.workspace_root(project_dir).resolve()
    with _LOCK, ExitStack() as startup:
        if startup.enter_context(codex_guard.lease(root, "pipeline")) is None or codex_guard.busy(root):
            return 409, {"error": "Codex or Persistence pipeline is already running in this workspace. Wait for it to finish before retrying."}
        st = _load_project_state(orch_dir)
        st = _reconcile_state_locked(project_id, orch_dir, st, project_dir=project_dir)
        busy, busy_stage = _is_project_busy_locked(project_id, st, project_dir=project_dir, check_pipeline_lease=False)
        if busy:
            return 409, {"error": f"Persistence pipeline is already running ({busy_stage}). Stop it first."}

        if sid == RELEASE_STAGE_ID:
            prereq_ok, missing = _check_release_prerequisites(st)
            if not prereq_ok:
                return 400, {
                    "error": f"Cannot start Release stage until all verification stages pass. Pending/failed: {', '.join(missing)}."
                }

        st["workspace_root"] = str(root)
        prov_clean = str(provider or "").strip()
        mod_clean = str(model or "").strip()
        think_clean = str(thinking or "").strip().lower()
        if sid != ORCHESTRATOR_STAGE_ID and (prov_clean or mod_clean or think_clean):
            if think_clean and think_clean not in PERSISTENCE_VALID_THINKING_LEVELS:
                return 400, {"error": f"Invalid thinking level '{think_clean}' for {sid}."}
            base = _resolve_role_model(_default_role_for_stage(sid))
            cur_ov = dict(st["stage_overrides"].get(sid) or base)
            if prov_clean:
                cur_ov["provider"] = prov_clean
            if mod_clean:
                cur_ov["model"] = mod_clean
            if think_clean:
                cur_ov["thinking"] = think_clean
            if (
                cur_ov.get("provider") == base.get("provider")
                and cur_ov.get("model") == base.get("model")
                and cur_ov.get("thinking") == base.get("thinking")
            ):
                if sid in st["stage_overrides"]:
                    st["stage_overrides"].pop(sid, None)
            else:
                st["stage_overrides"][sid] = cur_ov
        _save_project_state(orch_dir, st)

        active_ctx: dict[str, Any] = {
            "stage_id": sid,
            "run_id": f"{sid}-{uuid.uuid4().hex[:6]}",
            "proc": None,
            "stop_requested": False,
            "thread": None,
        }

        def _runner() -> None:
            try:
                if sid == ORCHESTRATOR_STAGE_ID:
                    _run_orchestrator_loop_sync(project_id, project_dir, orch_dir, active_ctx, resume=resume)
                elif sid == QUALITY_GATES_STAGE_ID:
                    _execute_quality_gates_sync(project_id, project_dir, orch_dir, active_ctx)
                elif sid == RELEASE_STAGE_ID:
                    _execute_release_stage_sync(project_id, project_dir, orch_dir, active_ctx, is_resume=resume)
                else:
                    _execute_review_stage_sync(sid, project_id, project_dir, orch_dir, active_ctx)
            finally:
                with _LOCK:
                    if _ACTIVE_RUNS.get(project_id) is active_ctx:
                        _ACTIVE_RUNS.pop(project_id, None)
                    ownership.close()

        worker = threading.Thread(target=_runner, name=f"persistence-{sid}", daemon=True)
        active_ctx["thread"] = worker
        _ACTIVE_RUNS[project_id] = active_ctx
        ownership = startup.pop_all()
        try:
            worker.start()
        except Exception as exc:
            ownership.close()
            _ACTIVE_RUNS.pop(project_id, None)
            return 500, {"error": f"Could not start {sid}: {exc}"}

    return 200, {"ok": True, "state": get_persistence_state(project)}


def resume_stage(
    project: dict[str, Any],
    *,
    stage_id: str,
    provider: str = "",
    model: str = "",
    thinking: str = "",
) -> tuple[int, dict[str, Any]]:
    sid = str(stage_id or "").strip().lower()
    if sid not in STAGE_SPEC_BY_ID:
        return 400, {"error": f"Unknown Persistence stage: {stage_id}"}

    return start_stage(
        project,
        stage_id=sid,
        provider=provider,
        model=model,
        thinking=thinking,
        resume=True,
    )


def spawn_remediation(
    project: dict[str, Any],
    *,
    source_stage: str,
    findings: str = "",
) -> tuple[int, dict[str, Any]]:
    sid = str(source_stage or "").strip().lower()
    if sid not in POST_EXEC_STAGE_IDS:
        return 400, {"error": f"Remediation source_stage must be one of: {', '.join(POST_EXEC_STAGE_IDS)}"}

    project_id = str(project.get("id") or "")
    if not project.get("local_cloned", True) or not project.get("path"):
        return 400, {"error": "Project is not cloned locally."}
    project_dir = Path(project["path"])
    orch_dir = Path(project["orch_dir"]) if project.get("orch_dir") else (project_dir / ".orchestrator")
    if not project_dir.is_dir():
        return 400, {"error": f"Project directory does not exist: {project_dir}"}

    root = codex_guard.workspace_root(project_dir).resolve()
    with _LOCK, ExitStack() as startup:
        if startup.enter_context(codex_guard.lease(root, "pipeline")) is None or codex_guard.busy(root):
            return 409, {"error": "Codex or Persistence pipeline is already running in this workspace. Wait for it to finish before retrying."}
        st = _load_project_state(orch_dir)
        st = _reconcile_state_locked(project_id, orch_dir, st, project_dir=project_dir)
        busy, busy_stage = _is_project_busy_locked(project_id, st, project_dir=project_dir, check_pipeline_lease=False)
        if busy:
            return 409, {"error": f"Persistence pipeline is already running ({busy_stage}). Stop it first."}
        st["workspace_root"] = str(root)
        _save_project_state(orch_dir, st)

        stage_rec = st["stages"][sid]
        findings_clean = str(findings or "").strip() or str(stage_rec.get("findings_summary") or "").strip()
        if not findings_clean and stage_rec.get("last_message_path"):
            findings_clean = _safe_read_text(Path(stage_rec["last_message_path"]))
        if not findings_clean and stage_rec.get("raw_log_path"):
            findings_clean = _safe_read_tail(Path(stage_rec["raw_log_path"]), max_lines=100)
        if not findings_clean:
            findings_clean = f"Resolve all issues reported by {STAGE_SPEC_BY_ID[sid]['name']}."

        pass_num = sum(1 for r in st["remediations"] if isinstance(r, dict) and r.get("source_stage") == sid) + 1
        active_ctx: dict[str, Any] = {
            "stage_id": f"remediation:{sid}",
            "run_id": f"rem-{uuid.uuid4().hex[:6]}",
            "proc": None,
            "stop_requested": False,
            "thread": None,
        }

        def _runner() -> None:
            try:
                _execute_remediation_sync(
                    project_id,
                    project_dir,
                    orch_dir,
                    source_stage=sid,
                    findings_text=findings_clean,
                    pass_number=pass_num,
                    active_ctx=active_ctx,
                )
            finally:
                with _LOCK:
                    if _ACTIVE_RUNS.get(project_id) is active_ctx:
                        _ACTIVE_RUNS.pop(project_id, None)
                    ownership.close()

        worker = threading.Thread(target=_runner, name=f"persistence-rem-{sid}", daemon=True)
        active_ctx["thread"] = worker
        _ACTIVE_RUNS[project_id] = active_ctx
        ownership = startup.pop_all()
        try:
            worker.start()
        except Exception as exc:
            ownership.close()
            _ACTIVE_RUNS.pop(project_id, None)
            return 500, {"error": f"Could not start remediation for {sid}: {exc}"}

    return 200, {"ok": True, "state": get_persistence_state(project)}


def stop_active(project: dict[str, Any], stage_id: str | None = None) -> tuple[int, dict[str, Any]]:
    project_id = str(project.get("id") or "")
    orch_dir = Path(project["orch_dir"]) if project.get("orch_dir") else None

    proc: subprocess.Popen[str] | None = None
    job_ref: _WindowsJob | None = None
    active_ref: dict[str, Any] | None = None
    worker_thread: threading.Thread | None = None
    fallback_pids: list[tuple[int, str]] = []
    with _LOCK:
        active = _ACTIVE_RUNS.get(project_id)
        if active:
            active["stop_requested"] = True
            active_ref = active
            proc = active.get("proc")
            job_ref = active.get("job")
            if job_ref and job_ref.terminate():
                proc = None
            worker_thread = active.get("thread")
        st = _load_project_state(orch_dir)
        for sid in STAGE_IDS:
            p = st["stages"][sid].get("pid")
            if p:
                fallback_pids.append((int(p), str(st["stages"][sid].get("pid_starttime") or "")))
        for rem in st["remediations"]:
            if isinstance(rem, dict) and rem.get("pid"):
                fallback_pids.append((int(rem["pid"]), str(rem.get("pid_starttime") or "")))

    if proc is not None:
        _terminate_pid(proc.pid)
    for pid, start_ts in fallback_pids:
        _terminate_pid(pid, expected_starttime=start_ts)
    if job_ref is not None:
        job_ref.wait_empty(timeout=2.0)

    if worker_thread is not None and worker_thread.is_alive() and worker_thread is not threading.current_thread():
        worker_thread.join(timeout=5.0)

    with _LOCK:
        if active_ref is not None and _ACTIVE_RUNS.get(project_id) is active_ref:
            if worker_thread is None or not worker_thread.is_alive():
                _ACTIVE_RUNS.pop(project_id, None)
        if orch_dir is not None:
            st = _load_project_state(orch_dir)
            for sid in STAGE_IDS:
                r = st["stages"][sid]
                if r.get("status") in ("running", "post_processing"):
                    r["status"] = "stopped"
                    r["verdict"] = "STOPPED"
                    r["pid"] = None
                    r["pid_starttime"] = ""
                    r["finished_utc"] = _utc_now()
            for rem in st["remediations"]:
                if isinstance(rem, dict) and rem.get("status") == "running":
                    rem["status"] = "stopped"
                    rem["pid"] = None
                    rem["pid_starttime"] = ""
                    rem["finished_utc"] = _utc_now()
            _save_project_state(orch_dir, st)

    return 200, {"ok": True, "state": get_persistence_state(project)}


def reset_stage(project: dict[str, Any], stage_id: str) -> tuple[int, dict[str, Any]]:
    sid = str(stage_id or "").strip().lower()
    if sid not in STAGE_SPEC_BY_ID:
        return 400, {"error": f"Unknown Persistence stage: {stage_id}"}
    project_id = str(project.get("id") or "")
    project_dir = Path(project["path"]) if project.get("path") else None
    orch_dir = Path(project["orch_dir"]) if project.get("orch_dir") else None
    if orch_dir is None:
        return 400, {"error": "Project is not cloned locally."}

    with _LOCK:
        st = _load_project_state(orch_dir)
        st = _reconcile_state_locked(project_id, orch_dir, st, project_dir=project_dir)
        busy, busy_stage = _is_project_busy_locked(project_id, st, project_dir=project_dir)
        if busy:
            return 409, {"error": f"Cannot reset while {busy_stage} is running. Stop it first."}
        st["stages"][sid] = _default_stage_record(sid)
        st["stage_overrides"].pop(sid, None)
        _save_project_state(orch_dir, st)

    return 200, {"ok": True, "state": get_persistence_state(project)}


def set_stage_override(
    project: dict[str, Any],
    *,
    stage_id: str,
    provider: str = "",
    model: str = "",
    thinking: str = "",
    clear: bool = False,
) -> tuple[int, dict[str, Any]]:
    sid = str(stage_id or "").strip().lower()
    if sid not in STAGE_SPEC_BY_ID:
        return 400, {"error": f"Unknown Persistence stage: {stage_id}"}
    if sid == ORCHESTRATOR_STAGE_ID:
        return 400, {"error": "Stage 1 (Orchestrator) is deterministic supervision and does not use a model."}
    orch_dir = Path(project["orch_dir"]) if project.get("orch_dir") else None
    if orch_dir is None:
        return 400, {"error": "Project is not cloned locally."}

    with _LOCK:
        st = _load_project_state(orch_dir)
        if clear:
            st["stage_overrides"].pop(sid, None)
            _save_project_state(orch_dir, st)
            return 200, {"ok": True, "state": get_persistence_state(project)}

        prov_clean = str(provider or "").strip()
        mod_clean = str(model or "").strip()
        think_clean = str(thinking or "").strip().lower()
        if think_clean and think_clean not in PERSISTENCE_VALID_THINKING_LEVELS:
            return 400, {"error": f"Invalid thinking level '{think_clean}' for {sid}."}

        base = _resolve_role_model(_default_role_for_stage(sid))
        next_ov = {
            "provider": prov_clean or base["provider"],
            "model": mod_clean or base["model"],
            "thinking": think_clean or base["thinking"],
        }
        # If matches Persistence default exactly, drop override cleanly
        if (
            next_ov["provider"] == base["provider"]
            and next_ov["model"] == base["model"]
            and next_ov["thinking"] == base["thinking"]
        ):
            st["stage_overrides"].pop(sid, None)
        else:
            st["stage_overrides"][sid] = next_ov
        _save_project_state(orch_dir, st)

    return 200, {"ok": True, "state": get_persistence_state(project)}


def update_settings(
    project: dict[str, Any],
    *,
    stage_id: str | None = None,
    remediation_passes: int | None = None,
    stage_remediation_passes: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    orch_dir = Path(project["orch_dir"]) if project.get("orch_dir") else None
    if orch_dir is None:
        return 400, {"error": "Project is not cloned locally."}

    updates: dict[str, int] = {}
    if stage_id is not None:
        sid = str(stage_id).strip().lower()
        if sid not in POST_EXEC_STAGE_IDS:
            return 400, {"error": f"Remediation pass count can only be configured for: {', '.join(POST_EXEC_STAGE_IDS)}."}
        try:
            val = int(remediation_passes)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 400, {"error": f"Invalid remediation_passes: {remediation_passes}"}
        if val < MIN_REMEDIATION_PASSES or val > MAX_REMEDIATION_PASSES:
            return 400, {"error": f"remediation_passes must be between {MIN_REMEDIATION_PASSES} and {MAX_REMEDIATION_PASSES}."}
        updates[sid] = val

    if isinstance(stage_remediation_passes, dict):
        for raw_sid, raw_val in stage_remediation_passes.items():
            sid = str(raw_sid).strip().lower()
            if sid not in POST_EXEC_STAGE_IDS:
                return 400, {"error": f"Invalid remediation stage: {raw_sid}"}
            try:
                val = int(raw_val)
            except (TypeError, ValueError):
                return 400, {"error": f"Invalid remediation_passes for {sid}: {raw_val}"}
            if val < MIN_REMEDIATION_PASSES or val > MAX_REMEDIATION_PASSES:
                return 400, {"error": f"remediation_passes for {sid} must be between {MIN_REMEDIATION_PASSES} and {MAX_REMEDIATION_PASSES}."}
            updates[sid] = val

    with _LOCK:
        st = _load_project_state(orch_dir)
        for sid, val in updates.items():
            st["stage_remediation_passes"][sid] = val
            st["stages"][sid]["remediation_passes_limit"] = val
        _save_project_state(orch_dir, st)

    return 200, {"ok": True, "state": get_persistence_state(project)}
