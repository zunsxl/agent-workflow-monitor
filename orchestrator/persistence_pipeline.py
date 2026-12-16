#!/usr/bin/env python3
"""Persistence Pipeline backend engine.

Implements the Persistence pipeline (separate from the Standard Spec/Orchestrator
pipeline):
  Stage 1: Codex Persistent Exec (/skill:codex-persistent-exec, --sandbox danger-full-access)
  Stage 2: Orchestrator (supervises Stages 3-5 and spawns Remediation on any issue)
  Stage 3: Deterministic Quality Gates (quality-gates/run_gates.py, verify-all.sh, or repo tests)
  Stage 4: Art Reviewer (pi-profile art-reviewer)
  Stage 5: Code Review (pi-profile code-reviewer)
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

STAGE1_ID = "codex-persistent-exec"
STAGE2_ID = "orchestrator"
STAGE3_ID = "quality-gates"
STAGE4_ID = "art-reviewer"
STAGE5_ID = "code-review"
STAGE6_ID = "release"

STAGE_SPECS: tuple[dict[str, Any], ...] = (
    {
        "id": STAGE1_ID,
        "index": 1,
        "name": "Codex Persistent Exec",
        "short_name": "Codex Exec",
        "skill": "/skill:codex-persistent-exec",
        "role_key": None,
        "kind": "codex",
    },
    {
        "id": STAGE2_ID,
        "index": 2,
        "name": "Orchestrator",
        "short_name": "Orchestrator",
        "skill": "Supervises Gates, Art, Code, Remediation & Release",
        "role_key": None,
        "kind": "orchestrator",
    },
    {
        "id": STAGE3_ID,
        "index": 3,
        "name": "Deterministic Quality Gates",
        "short_name": "Quality Gates",
        "skill": "quality-gates/run_gates.py",
        "role_key": None,
        "kind": "gates",
    },
    {
        "id": STAGE4_ID,
        "index": 4,
        "name": "Art Reviewer",
        "short_name": "Art Reviewer",
        "skill": "pi-profile art-reviewer",
        "role_key": "art-reviewer",
        "kind": "review",
    },
    {
        "id": STAGE5_ID,
        "index": 5,
        "name": "Code Review",
        "short_name": "Code Review",
        "skill": "pi-profile code-reviewer",
        "role_key": "code-reviewer",
        "kind": "review",
    },
    {
        "id": STAGE6_ID,
        "index": 6,
        "name": "Release",
        "short_name": "Release",
        "skill": "Merge PR, Build & GitHub Release",
        "role_key": "release",
        "kind": "release",
    },
)

STAGE_IDS: tuple[str, ...] = tuple(s["id"] for s in STAGE_SPECS)
STAGE_SPEC_BY_ID: dict[str, dict[str, Any]] = {s["id"]: s for s in STAGE_SPECS}
POST_EXEC_STAGE_IDS: tuple[str, ...] = (STAGE3_ID, STAGE4_ID, STAGE5_ID)
RELEASE_PREREQ_STAGE_IDS: tuple[str, ...] = (STAGE3_ID, STAGE4_ID, STAGE5_ID)

STAGE1_NAME = "Codex Persistent Exec"
STAGE1_SKILL = "/skill:codex-persistent-exec"

THINKING_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "persistent")
DEFAULT_THINKING = "persistent"
DEFAULT_THREADS = 6
MIN_THREADS = 1
MAX_THREADS = 16
DEFAULT_MODEL = "gpt-6.3-astra"
# Permanently run Codex Persistent Exec with danger-full-access sandbox
DEFAULT_SANDBOX = "danger-full-access"
DEFAULT_REMEDIATION_SOFT_MINUTES = 25
DEFAULT_REMEDIATION_HARD_MINUTES = 30
DEFAULT_MAX_REMEDIATION_PASSES = 2
MIN_REMEDIATION_PASSES = 0
MAX_REMEDIATION_PASSES = 5
DEFAULT_STAGE_REMEDIATION_PASSES: dict[str, int] = {
    STAGE3_ID: DEFAULT_MAX_REMEDIATION_PASSES,
    STAGE4_ID: DEFAULT_MAX_REMEDIATION_PASSES,
    STAGE5_ID: DEFAULT_MAX_REMEDIATION_PASSES,
}
MAX_HISTORY_RUNS = 20
MAX_REMEDIATION_RECORDS = 30
GATE_TIMEOUT_SECONDS = 1800
REVIEW_TIMEOUT_SECONDS = 1800
RELEASE_TIMEOUT_SECONDS = 3600
MAX_PLAN_BYTES = 1048576  # 1 MiB plan.md upload limit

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
            if cur.get("provider") and cur.get("model"):
                if rk == STAGE1_ID:
                    cur["thinking"] = DEFAULT_THINKING
                if cur.get("thinking"):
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


def parse_prompt_time_budget_minutes(plan_content: str) -> int | None:
    """Extract an optional time budget in minutes from the uploaded plan text, if present."""
    text = str(plan_content or "")
    # Prefer explicit budget phrasing first (e.g. "time budget: 90m", "budget of 2 hours", "timeout: 45 minutes")
    patterns = (
        r"(?i)(?:time\s*budget|budget|duration|limit|timeout)\s*(?::|is|of|=)?\s*(\d+)\s*(hours?|hrs?|h)\b",
        r"(?i)(?:time\s*budget|budget|duration|limit|timeout)\s*(?::|is|of|=)?\s*(\d+)\s*(minutes?|mins?|m)\b",
        r"(?i)\b(\d+)\s*-\s*(minute|min)\s+(?:time\s+)?budget\b",
        r"(?i)\b(\d+)\s*-\s*(hour|hr)\s+(?:time\s+)?budget\b",
    )
    for idx, pat in enumerate(patterns):
        m = re.search(pat, text)
        if not m:
            continue
        val = int(m.group(1))
        unit = m.group(2).lower()
        if val <= 0:
            continue
        mins = val * 60 if unit.startswith("h") else val
        return max(1, min(mins, 1440))
    return None


def build_codex_persistent_prompt(
    plan_content: str,
    *,
    plan_filename: str = "plan.md",
    is_resume: bool = False,
    prior_session_id: str = "",
) -> str:
    goal = plan_content.strip()
    resume_block = ""
    if is_resume:
        sess_note = f" (prior session `{prior_session_id}`)" if prior_session_id else ""
        resume_block = (
            f"RESUME MODE{sess_note}: Inspect `git status`, `git diff`, and recent commits first. "
            "Preserve all valid partial work already completed in the repository, finish every remaining "
            "item in the plan below, and re-run verification checks.\n\n"
        )
    return (
        "<goal>\n"
        f"{resume_block}"
        f"Execute the uploaded plan (`{plan_filename}`):\n\n"
        f"{goal}\n\n"
        "Delegate independent tasks to subagents where helpful. Follow any time budget specified in the plan above.\n"
        "</goal>\n\n"
        "<constraints>\n"
        "- Do NOT run `git commit`, `git push`, `git tag`, or switch branches. Leave all changes "
        "uncommitted in the working tree for post-run PR automation.\n"
        "- Run relevant tests/checks before finishing and record exact results.\n"
        "- If you reach your time budget before everything is complete, stop cleanly at a safe "
        "checkpoint and clearly list what is done vs. remaining.\n"
        "</constraints>\n\n"
        "<final_report>\n"
        "Provide a concise summary covering:\n"
        "1. What was accomplished\n"
        "2. Files changed\n"
        "3. Verification / tests run and their outcomes\n"
        "4. Remaining work or follow-ups (if any)\n"
        "</final_report>\n"
    )


def build_remediation_prompt(
    *,
    source_stage: str,
    findings_text: str,
    original_goal: str = "",
    pass_number: int = 1,
) -> str:
    stage_label = STAGE_SPEC_BY_ID.get(source_stage, {}).get("name", source_stage)
    goal_block = f"Original Stage 1 Goal:\n{original_goal.strip()}\n\n" if original_goal.strip() else ""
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
                # Ambiguous or concatenated reports must not authorize a PR.
                parsed[key] = ""
            else:
                parsed[key] = val.strip()
    return parsed


def _invoke_codex(cmd: list[str], project_dir: Path, orch_dir: Path, active: dict[str, Any],
                  *, run_id: str = "", rem_id: str = "") -> tuple[int, dict[str, str], str]:
    """Require a complete wrapper result, not just a successful shell exit."""
    proc = None
    try:
        with _LOCK:
            st = _load_project_state(orch_dir)
            rec = (next(r for r in st["remediations"] if r["id"] == rem_id) if rem_id
                   else st["stages"][STAGE1_ID])
            if active.get("stop_requested") or (run_id and rec.get("run_id") != run_id):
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


def _concise_summary_from_prompt(prompt: str, max_len: int = 72) -> str:
    first_line = ""
    for line in prompt.splitlines():
        cleaned = re.sub(r"^[#>*\-\s]+", "", line).strip()
        if cleaned:
            first_line = cleaned
            break
    if not first_line:
        return "Codex persistent exec changes"
    first_line = re.sub(r"\s+", " ", first_line).strip()
    if len(first_line) > max_len:
        return first_line[: max_len - 1].rstrip() + "…"
    return first_line


def bump_matching_version_manifests(
    project_dir: Path,
    current_version: str,
    next_version: str,
) -> list[str]:
    """Update top-level version files whose declared version matches current_version."""
    cur = (current_version or "").strip()
    nxt = (next_version or "").strip()
    if not cur or not nxt or cur == nxt:
        return []

    bumped: list[str] = []

    for name in ("package.json", "composer.json"):
        path = project_dir / name
        if not path.is_file():
            continue
        try:
            raw = path.read_text(encoding="utf-8")
            obj = json.loads(raw)
        except Exception:
            continue
        if isinstance(obj, dict) and obj.get("version") == cur:
            updated, count = re.subn(
                r'("version"\s*:\s*")' + re.escape(cur) + r'(")',
                r"\g<1>" + nxt + r"\g<2>",
                raw,
                count=1,
            )
            if count == 1:
                path.write_text(updated, encoding="utf-8")
                bumped.append(name)

    for name in ("pyproject.toml", "Cargo.toml"):
        path = project_dir / name
        if not path.is_file():
            continue
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            continue
        updated, count = re.subn(
            r'(?m)^(\s*version\s*=\s*["\'])' + re.escape(cur) + r'(["\']\s*)$',
            r"\g<1>" + nxt + r"\g<2>",
            raw,
            count=1,
        )
        if count == 1:
            path.write_text(updated, encoding="utf-8")
            bumped.append(name)

    for name in ("VERSION", "version.txt"):
        path = project_dir / name
        if not path.is_file():
            continue
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            continue
        stripped = raw.strip()
        if stripped == cur or stripped == f"v{cur}":
            prefix = "v" if stripped.startswith("v") else ""
            newline = "\n" if raw.endswith("\n") else ""
            path.write_text(f"{prefix}{nxt}{newline}", encoding="utf-8")
            bumped.append(name)

    return bumped


def _run_cmd(cmd: list[str], cwd: Path, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True, encoding="utf-8", errors="replace",
        timeout=timeout,
    )


def _git_branch_and_base(project_dir: Path, stage1_rec: dict[str, Any] | None = None) -> tuple[str, str]:
    branch = ""
    base = ""
    if stage1_rec and isinstance(stage1_rec.get("version_bump"), dict):
        vb = stage1_rec["version_bump"]
        branch = str(vb.get("branch_name") or "")
        base = str(vb.get("default_branch") or "")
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


def _script_supports_resume_session(run_script: Path) -> bool:
    try:
        return "--resume-session" in run_script.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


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


def _create_github_pr(
    project_dir: Path,
    *,
    default_branch: str,
    branch_name: str,
    pr_title: str,
    body_text: str,
    is_partial: bool,
    run_log_dir: Path | None = None,
) -> tuple[str, str]:
    """Create a GitHub PR using --body-file so large PR bodies stay off CLI argv. Returns (pr_url, error)."""
    cleanup_body = False
    if run_log_dir is not None:
        run_log_dir.mkdir(parents=True, exist_ok=True)
        body_path = run_log_dir / "pr-body.md"
        body_path.write_text(body_text, encoding="utf-8")
    else:
        fd, tmp_name = tempfile.mkstemp(prefix="pers-pr-body-", suffix=".md")
        os.close(fd)
        body_path = Path(tmp_name)
        body_path.write_text(body_text, encoding="utf-8")
        cleanup_body = True

    pr_cmd = [
        "gh",
        "pr",
        "create",
        "--base",
        default_branch,
        "--head",
        branch_name,
        "--title",
        pr_title,
        "--body-file",
        str(body_path),
    ]
    if is_partial:
        pr_cmd.append("--draft")

    try:
        pr_proc = _run_cmd(pr_cmd, cwd=project_dir, timeout=90)
    finally:
        if cleanup_body:
            body_path.unlink(missing_ok=True)

    if pr_proc.returncode != 0:
        return "", f"gh pr create failed: {(pr_proc.stderr or pr_proc.stdout).strip()}"

    url_match = re.search(r"https?://\S+", pr_proc.stdout or "")
    return (url_match.group(0) if url_match else (pr_proc.stdout or "").strip()), ""


def _build_pr_body(
    *,
    codex_status: str,
    current_tag: str,
    next_tag: str,
    bumped_files: list[str],
    branch_name: str,
    default_branch: str,
    session_id: str,
    is_partial: bool,
    raw_log_path: str,
    last_message: str,
) -> str:
    bump_line = f"{current_tag or 'none'} -> {next_tag}"
    if bumped_files:
        bump_line += f" (updated: {', '.join(bumped_files)})"
    body_parts = [
        f"## Persistence Pipeline — Stage 1 ({STAGE1_NAME})",
        "",
        f"- **Status:** `{codex_status}`",
        f"- **Version bump:** `{bump_line}`",
        f"- **Branch:** `{branch_name}` → `{default_branch}`",
    ]
    if session_id:
        body_parts.append(f"- **Codex Session ID:** `{session_id}`")
    if is_partial:
        if session_id:
            body_parts.append(f"- **Resume hint:** `codex exec resume {session_id}`")
        if raw_log_path:
            body_parts.append(f"- **Raw log:** `{raw_log_path}`")
    if last_message.strip():
        body_parts.extend(["", "## Final Report", "", last_message.strip()[:12000]])
    return "\n".join(body_parts) + "\n"


def run_post_codex_pr_automation(
    project_dir: Path,
    next_version_script: Path,
    *,
    prompt: str,
    codex_status: str,
    session_id: str,
    last_message: str,
    raw_log_path: str,
    is_resume: bool = False,
    prior_pr_url: str = "",
    prior_pr_draft: bool = False,
    prior_version_bump: dict[str, Any] | None = None,
    run_log_dir: Path | None = None,
) -> dict[str, Any]:
    """Run Sections 4 & 5 of /skill:codex-persistent-exec (patch bump + PR).
    On resume when already on the prior feature branch, updates that branch & existing PR
    (and recovers a missing PR if the initial `gh pr create` failed transiently).
    """
    result: dict[str, Any] = {
        "version_bump": prior_version_bump if is_resume and prior_version_bump else None,
        "pr_url": prior_pr_url if is_resume and prior_pr_url else "",
        "pr_draft": bool(prior_pr_draft) if is_resume else False,
        "pr_skipped_reason": "",
        "pr_error": "",
    }

    # If resuming on the existing feature branch created by the prior attempt, push updates to it
    if is_resume and isinstance(prior_version_bump, dict) and prior_version_bump.get("branch_name"):
        prior_branch = str(prior_version_bump["branch_name"])
        prior_default = str(prior_version_bump.get("default_branch") or "main")
        cur_p = _run_cmd(["git", "-C", str(project_dir), "rev-parse", "--abbrev-ref", "HEAD"], cwd=project_dir, timeout=15)
        cur_branch = cur_p.stdout.strip() if cur_p.returncode == 0 else ""
        if cur_branch == prior_branch and cur_branch != prior_default:
            summary = _concise_summary_from_prompt(prompt)
            next_tag = str(prior_version_bump.get("next_tag") or prior_branch)
            is_partial = codex_status != "ok"
            porcelain = _run_cmd(["git", "-C", str(project_dir), "status", "--porcelain", "--", ".", ":!.orchestrator"], cwd=project_dir, timeout=30)
            if porcelain.returncode == 0 and porcelain.stdout.strip():
                commit_msg = (
                    f"WIP {next_tag}: {summary} (resume)"
                    if is_partial
                    else f"{next_tag}: {summary} (resume)"
                )
                add_proc = _stage_all_changes(project_dir)
                if add_proc.returncode != 0:
                    result["pr_error"] = f"git add failed on resume: {(add_proc.stderr or add_proc.stdout).strip()}"
                    return result
                ci_proc = _run_cmd(["git", "-C", str(project_dir), "commit", "-m", commit_msg], cwd=project_dir, timeout=60)
                if ci_proc.returncode != 0:
                    result["pr_error"] = f"git commit failed on resume: {(ci_proc.stderr or ci_proc.stdout).strip()}"
                    return result
                push_proc = _run_cmd(["git", "-C", str(project_dir), "push", "origin", prior_branch], cwd=project_dir, timeout=120)
                if push_proc.returncode != 0:
                    result["pr_error"] = f"git push failed on resume: {(push_proc.stderr or push_proc.stdout).strip()}"
                    return result
            if prior_pr_url:
                if prior_pr_draft and not is_partial:
                    ready_proc = _run_cmd(["gh", "pr", "ready", prior_pr_url], cwd=project_dir, timeout=60)
                    if ready_proc.returncode == 0:
                        result["pr_draft"] = False
                elif not is_partial:
                    result["pr_draft"] = False
            else:
                # Recover missing PR if prior attempt pushed the branch but gh pr create failed
                origin_p = _run_cmd(["git", "-C", str(project_dir), "remote", "get-url", "origin"], cwd=project_dir, timeout=15)
                if origin_p.returncode == 0 and origin_p.stdout.strip():
                    pr_title = f"[WIP] {next_tag}: {summary}" if is_partial else f"{next_tag}: {summary}"
                    body_text = _build_pr_body(
                        codex_status=codex_status,
                        current_tag=str(prior_version_bump.get("current_tag") or ""),
                        next_tag=next_tag,
                        bumped_files=list(prior_version_bump.get("bumped_files") or []),
                        branch_name=prior_branch,
                        default_branch=prior_default,
                        session_id=session_id,
                        is_partial=is_partial,
                        raw_log_path=raw_log_path,
                        last_message=last_message,
                    )
                    pr_url, pr_err = _create_github_pr(
                        project_dir,
                        default_branch=prior_default,
                        branch_name=prior_branch,
                        pr_title=pr_title,
                        body_text=body_text,
                        is_partial=is_partial,
                        run_log_dir=run_log_dir,
                    )
                    if pr_err:
                        result["pr_error"] = pr_err
                    else:
                        result["pr_url"] = pr_url
                        result["pr_draft"] = is_partial
            return result

    if not next_version_script.is_file():
        result["pr_skipped_reason"] = f"Version helper script missing: {next_version_script}"
        return result

    ver_proc = _run_cmd([_bash(), str(next_version_script), "-C", str(project_dir)], cwd=project_dir, timeout=60)
    if ver_proc.returncode != 0:
        result["pr_error"] = (ver_proc.stderr or ver_proc.stdout or "next-patch-version.sh failed").strip()
        return result

    vinfo = parse_kv_output(ver_proc.stdout)
    if vinfo.get("IN_GIT_REPO") != "true":
        result["pr_skipped_reason"] = "Target directory is not a Git repository."
        return result
    if vinfo.get("HAS_GITHUB_REMOTE") != "true":
        result["pr_skipped_reason"] = "Repository has no GitHub remote."
        return result

    porcelain = _run_cmd(["git", "-C", str(project_dir), "status", "--porcelain", "--", ".", ":!.orchestrator"], cwd=project_dir, timeout=30)
    if porcelain.returncode != 0:
        result["pr_error"] = (porcelain.stderr or "git status failed").strip()
        return result
    if not porcelain.stdout.strip():
        result["pr_skipped_reason"] = "No file changes were produced; skipped branch and PR creation."
        return result

    current_tag = vinfo.get("CURRENT_TAG", "")
    current_version = vinfo.get("CURRENT_VERSION", "")
    next_version = vinfo.get("NEXT_VERSION", "")
    next_tag = vinfo.get("NEXT_TAG", "")
    branch_name = vinfo.get("BRANCH_NAME", "")
    default_branch = vinfo.get("DEFAULT_BRANCH", "") or "main"

    bumped_files = bump_matching_version_manifests(project_dir, current_version, next_version)
    result["version_bump"] = {
        "current_tag": current_tag,
        "current_version": current_version,
        "next_version": next_version,
        "next_tag": next_tag,
        "branch_name": branch_name,
        "default_branch": default_branch,
        "source": vinfo.get("SOURCE", ""),
        "bumped_files": bumped_files,
    }

    summary = _concise_summary_from_prompt(prompt)
    is_partial = codex_status != "ok"
    commit_msg = f"WIP {next_tag}: {summary}" if is_partial else f"{next_tag}: {summary}"
    pr_title = f"[WIP] {next_tag}: {summary}" if is_partial else f"{next_tag}: {summary}"

    co_proc = _run_cmd(["git", "-C", str(project_dir), "checkout", "-b", branch_name], cwd=project_dir, timeout=60)
    if co_proc.returncode != 0:
        result["pr_error"] = f"git checkout -b {branch_name} failed: {(co_proc.stderr or co_proc.stdout).strip()}"
        return result

    add_proc = _stage_all_changes(project_dir)
    if add_proc.returncode != 0:
        result["pr_error"] = f"git add -A failed: {(add_proc.stderr or add_proc.stdout).strip()}"
        return result

    ci_proc = _run_cmd(["git", "-C", str(project_dir), "commit", "-m", commit_msg], cwd=project_dir, timeout=60)
    if ci_proc.returncode != 0:
        result["pr_error"] = f"git commit failed: {(ci_proc.stderr or ci_proc.stdout).strip()}"
        return result

    push_proc = _run_cmd(["git", "-C", str(project_dir), "push", "-u", "origin", branch_name], cwd=project_dir, timeout=120)
    if push_proc.returncode != 0:
        result["pr_error"] = f"git push failed: {(push_proc.stderr or push_proc.stdout).strip()}"
        return result

    body_text = _build_pr_body(
        codex_status=codex_status,
        current_tag=current_tag,
        next_tag=next_tag,
        bumped_files=bumped_files,
        branch_name=branch_name,
        default_branch=default_branch,
        session_id=session_id,
        is_partial=is_partial,
        raw_log_path=raw_log_path,
        last_message=last_message,
    )
    pr_url, pr_err = _create_github_pr(
        project_dir,
        default_branch=default_branch,
        branch_name=branch_name,
        pr_title=pr_title,
        body_text=body_text,
        is_partial=is_partial,
        run_log_dir=run_log_dir,
    )
    if pr_err:
        result["pr_error"] = pr_err
        return result

    result["pr_url"] = pr_url
    result["pr_draft"] = is_partial
    return result


def _commit_and_push_remediation(project_dir: Path, source_stage: str, pass_number: int, default_branch: str) -> tuple[str, bool, str]:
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
            push = _run_cmd(["git", "-C", str(project_dir), "push", "origin", cur_branch], cwd=project_dir, timeout=120)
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
    if stage_id == STAGE1_ID:
        base.update(
            {
                "prompt": "",
                "plan_filename": "",
                "plan_size_bytes": 0,
                "plan_path": "",
                "thinking": DEFAULT_THINKING,
                "threads": DEFAULT_THREADS,
                "model": DEFAULT_MODEL,
                "sandbox": DEFAULT_SANDBOX,
                "codex_status": "",
                "session_id": "",
                "run_log_dir": "",
                "prompt_path": "",
                "version_bump": None,
                "pr_url": "",
                "pr_draft": False,
                "pr_skipped_reason": "",
                "pr_error": "",
            }
        )
    elif stage_id == STAGE2_ID:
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
    elif stage_id == STAGE6_ID:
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


def _default_stage1_record() -> dict[str, Any]:
    return _default_stage_record(STAGE1_ID)


def _default_role_for_stage(stage_id: str) -> str:
    if stage_id == STAGE1_ID:
        return "codex-persistent-exec"
    if stage_id == STAGE2_ID:
        return ""
    if stage_id == STAGE3_ID:
        return "remediation"
    if stage_id == STAGE4_ID:
        return "art-reviewer"
    if stage_id == STAGE5_ID:
        return "code-reviewer"
    if stage_id == STAGE6_ID:
        return "release"
    return ""


def _resolve_stage_routing(stage_id: str, stage_overrides: dict[str, dict[str, str]] | None = None) -> dict[str, str]:
    if stage_id == STAGE1_ID:
        return {
            "provider": "openai-codex",
            "model": DEFAULT_MODEL,
            "thinking": DEFAULT_THINKING,
            "model_source": "fixed",
        }
    if stage_id == STAGE2_ID:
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
        if sid in (STAGE1_ID, STAGE2_ID):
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
        if not isinstance(src, dict) and sid == STAGE1_ID and isinstance(raw.get("stage1"), dict):
            # Migrate legacy single-stage state cleanly
            src = raw["stage1"]
        if isinstance(src, dict):
            rec.update(src)
        if sid == STAGE1_ID:
            rec["sandbox"] = DEFAULT_SANDBOX
            rec["thinking"] = DEFAULT_THINKING
        elif sid == STAGE2_ID:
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

    return {
        "remediation_seq": remediation_seq,
        "stage_remediation_passes": stage_remediation_passes,
        "stage_overrides": stage_overrides,
        "stages": stages,
        "stage1": stages[STAGE1_ID],
        "remediations": remediations,
        "runs": runs,
    }


def _save_project_state(orch_dir: Path, payload: dict[str, Any]) -> None:
    payload["stage1"] = payload["stages"][STAGE1_ID]
    _write_json_atomic(_state_file(orch_dir), payload)


def _archive_run_entry(rec: dict[str, Any]) -> dict[str, Any]:
    return {
        "run_id": rec.get("run_id") or "",
        "stage_id": rec.get("stage_id") or STAGE1_ID,
        "status": rec.get("status") or "idle",
        "verdict": rec.get("verdict") or "",
        "prompt": (rec.get("prompt") or rec.get("findings_summary") or "")[:300],
        "thinking": rec.get("thinking") or DEFAULT_THINKING,
        "threads": rec.get("threads") or DEFAULT_THREADS,
        "model": rec.get("model") or DEFAULT_MODEL,
        "started_utc": rec.get("started_utc") or "",
        "finished_utc": rec.get("finished_utc") or "",
        "elapsed_seconds": rec.get("elapsed_seconds") or 0,
        "exit_code": rec.get("exit_code"),
        "session_id": rec.get("session_id") or "",
        "pr_url": rec.get("pr_url") or "",
        "pr_draft": bool(rec.get("pr_draft")),
        "pr_skipped_reason": rec.get("pr_skipped_reason") or "",
        "pr_error": rec.get("pr_error") or "",
        "error": rec.get("error") or "",
    }


def _resolve_workspace_root(st: dict[str, Any], project_dir: Path | None = None) -> Path | None:
    saved = st["stages"][STAGE1_ID].get("workspace_root")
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
    if active and active.get("thread") and active["thread"].is_alive():
        return True, str(active.get("stage_id") or "stage")
    root = _resolve_workspace_root(st, project_dir)
    if root is not None:
        if codex_guard.busy(root):
            return True, STAGE1_ID
        if check_pipeline_lease and codex_guard.busy(root, "stage1"):
            return True, STAGE1_ID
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
    is_running_in_mem = bool(active and active.get("thread") and active["thread"].is_alive())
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
            # Another monitor may still be starting the shell or creating the PR,
            # or a surviving Codex child may still hold the workspace OS lock after a wrapper crash.
            owner = rec.get("monitor_pid")
            supervised = owner and owner != os.getpid() and _pid_is_same_process(owner, rec.get("monitor_starttime", ""))
            pid_alive = _pid_is_same_process(rec.get("pid"), str(rec.get("pid_starttime") or ""))
            child_busy = sid == STAGE1_ID and rec.get("status") == "running" and _is_codex_active()
            if not supervised and not pid_alive and not child_busy:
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

        if sid == STAGE1_ID:
            run_log_dir = Path(rec["run_log_dir"]) if rec.get("run_log_dir") else None
            raw_log = Path(rec["raw_log_path"]) if rec.get("raw_log_path") else None
            last_msg = Path(rec["last_message_path"]) if rec.get("last_message_path") else None
            if (raw_log is None or not raw_log.is_file()) or (last_msg is None or not last_msg.is_file()):
                found_raw, found_last = _discover_run_files(run_log_dir)
                if found_raw and (raw_log is None or not raw_log.is_file()):
                    raw_log = found_raw
                    rec["raw_log_path"] = str(found_raw)
                    dirty = True
                if found_last and (last_msg is None or not last_msg.is_file()):
                    last_msg = found_last
                    rec["last_message_path"] = str(found_last)
                    dirty = True
            if not rec.get("session_id") and raw_log is not None:
                sid_val = _extract_session_id_from_log(raw_log)
                if sid_val:
                    rec["session_id"] = sid_val
                    dirty = True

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
        if sid == STAGE2_ID:
            rec.pop("provider", None)
            rec.pop("model", None)
            rec.pop("thinking", None)
        elif rec.get("status") == "idle" or resolved["model_source"] == "custom" or not rec.get("model"):
            rec["provider"] = resolved["provider"]
            rec["model"] = resolved["model"]
            rec["thinking"] = resolved["thinking"]
        if sid == STAGE1_ID:
            rec["thinking"] = DEFAULT_THINKING
            rec["runs"] = [r for r in runs_copy if r.get("stage_id", STAGE1_ID) == STAGE1_ID]
            if hydrate_stage:
                plan_path = Path(rec["plan_path"]) if rec.get("plan_path") else None
                rec["plan_content"] = _safe_read_text(plan_path, max_bytes=65536) if plan_path else str(rec.get("prompt") or "")[:65536]
            else:
                rec["plan_content"] = ""
        elif sid == STAGE3_ID and not rec.get("command_label") and project_dir and project_dir.is_dir():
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
    s1_default_model = DEFAULT_MODEL
    s1_default_thinking = DEFAULT_THINKING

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
            "default_thinking": s1_default_thinking,
            "default_threads": DEFAULT_THREADS,
            "min_threads": MIN_THREADS,
            "max_threads": MAX_THREADS,
            "model": s1_default_model,
            "sandbox": DEFAULT_SANDBOX,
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
        "stage1": stages_copy[STAGE1_ID],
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
    """Execute Stage 3 (Deterministic Quality Gates). Returns (verdict, findings_summary)."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_id = f"gates-{stamp}-{uuid.uuid4().hex[:6]}"
    run_dir = _state_dir(orch_dir) / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    log_path = run_dir / "quality-gates.log"
    report_path = run_dir / "quality-gates.report.md"

    with _LOCK:
        st = _load_project_state(orch_dir)
        prev_attempt = int(st["stages"][STAGE3_ID].get("attempt") or 0)
        _, base_branch = _git_branch_and_base(project_dir, st["stages"][STAGE1_ID])
        gate_cmd, label = detect_quality_gate_command(project_dir, base_branch=base_branch)
        rec = _default_stage_record(STAGE3_ID)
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
        st["stages"][STAGE3_ID] = rec
        _save_project_state(orch_dir, st)

    if gate_cmd is None:
        msg = "No deterministic quality-gate script or test suite detected in this repository; marked PASS."
        log_path.write_text(msg + "\n", encoding="utf-8")
        report_path.write_text(f"VERDICT: PASS\n\n{msg}\n", encoding="utf-8")
        with _LOCK:
            st = _load_project_state(orch_dir)
            r = st["stages"][STAGE3_ID]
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
                st = _load_project_state(orch_dir)
                st["stages"][STAGE3_ID]["pid"] = proc.pid
                st["stages"][STAGE3_ID]["pid_starttime"] = _get_pid_starttime(proc.pid)
                _save_project_state(orch_dir, st)
            try:
                rc = proc.wait(timeout=GATE_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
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
        r = st["stages"][STAGE3_ID]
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
    goal_section = f"\nOriginal Stage 1 Goal:\n{original_goal.strip()}\n" if original_goal.strip() else ""
    if stage_id == STAGE4_ID:
        return (
            "You are running as Stage 4 (Art Reviewer) in the Persistence Pipeline.\n"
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
        "You are running as Stage 5 (Code Reviewer) in the Persistence Pipeline.\n"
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
    """Execute Stage 4 (Art Reviewer) or Stage 5 (Code Review) via pi-profile."""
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
        s1 = st["stages"][STAGE1_ID]
        _, base_branch = _git_branch_and_base(project_dir, s1)
        original_goal = str(s1.get("prompt") or "")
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
                st = _load_project_state(orch_dir)
                st["stages"][stage_id]["pid"] = proc.pid
                st["stages"][stage_id]["pid_starttime"] = _get_pid_starttime(proc.pid)
                _save_project_state(orch_dir, st)
            try:
                rc = proc.wait(timeout=REVIEW_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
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
        s1 = st["stages"][STAGE1_ID]
        rem_default = (
            _resolve_stage_routing(STAGE3_ID, st["stage_overrides"])
            if source_stage == STAGE3_ID and STAGE3_ID in st["stage_overrides"]
            else _resolve_role_model("remediation")
        )
        rem_provider = str(rem_default.get("provider") or "openai-codex").strip()
        rem_model = str(rem_default.get("model") or DEFAULT_MODEL).strip()
        rem_thinking = str(rem_default.get("thinking") or DEFAULT_THINKING).strip().lower()
        use_codex = rem_provider == "openai-codex"
        if use_codex and rem_thinking not in THINKING_LEVELS:
            rem_thinking = DEFAULT_THINKING
        thinking = rem_thinking
        threads = int(s1.get("threads") or DEFAULT_THREADS)
        original_goal = str(s1.get("prompt") or "")
        _, default_branch = _git_branch_and_base(project_dir, s1)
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
        st["stages"][STAGE2_ID]["active_remediation_id"] = rem_id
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
            st["stages"][STAGE2_ID]["active_remediation_id"] = ""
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
                    _terminate_pid(proc.pid)
                    rc = 124
                    fh.write("\nERROR: Remediation timed out.\n")
        except Exception as exc:
            stderr_text = str(exc)
            rc = 1
        finally:
            with _LOCK:
                active_ctx["proc"] = None
        pi_report.write_text(extract_pi_assistant_text_from_file(pi_log), encoding="utf-8")

    stopped = bool(active_ctx.get("stop_requested"))

    is_git_repo_post, fp_after = _git_tree_fingerprint(project_dir)
    changes_made = (not is_git_repo_pre) or (not is_git_repo_post) or (fp_before != fp_after)

    commit_sha = ""
    pushed = False
    git_note = ""
    if not stopped and rc == 0:
        commit_sha, pushed, git_note = _commit_and_push_remediation(project_dir, source_stage, pass_number, default_branch)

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
        st["stages"][STAGE2_ID]["active_remediation_id"] = ""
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
    plan_filename: str,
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
    plan_line = f"- Source Plan: `{plan_filename}`\n" if plan_filename else ""
    tag_hint = release_tag or "vX.Y.Z (next patch tag)"
    if pr_already_merged:
        pr_merge_step = (
            f"2. Stage 1's PR/branch has already been merged deterministically into `{default_branch}`. "
            f"Confirm you are on `{default_branch}` with the latest merged commits."
        )
    elif pr_url:
        pr_merge_step = (
            f"2. Merge the Stage 1 PR (`{pr_url}`) into `{default_branch}` using "
            f"`gh pr merge {pr_url} --merge --delete-branch` (or `--merge` if branch deletion is managed by GitHub), "
            f"then run `git checkout {default_branch} && git pull origin {default_branch}`."
        )
    else:
        pr_merge_step = (
            f"2. Ensure `{branch_name or 'the feature branch'}` is pushed and merged into `{default_branch}` "
            f"(merge any open PR via `gh pr merge` or merge locally and push `{default_branch}`)."
        )
    return (
        "You are running as Stage 6 (Release Gate — PR Merge, Build & GitHub Release) in the Persistence Pipeline.\n"
        "All upstream verification stages (Deterministic Quality Gates, Art Reviewer, and Code Review) have PASSED.\n\n"
        f"{resume_note}"
        "RELEASE CONTEXT:\n"
        f"- Target Release Tag: `{tag_hint}`\n"
        f"- Active Branch: `{branch_name or 'HEAD'}`\n"
        f"- Default Branch: `{default_branch}`\n"
        f"{pr_line}"
        f"{plan_line}\n"
        f"Repository context:\n{git_ctx}\n\n"
        "STAGE 6 RELEASE INSTRUCTIONS:\n"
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


def _ensure_stage1_pr_merged(
    project_dir: Path,
    *,
    pr_url: str,
    branch_name: str,
    default_branch: str,
    log_path: Path,
) -> tuple[bool, bool, str]:
    """Deterministically verify that Stage 1's PR / feature branch is merged into default_branch.
    If still open after Stage 6's release agent finishes, merge it automatically via `gh pr merge`
    (or local git merge when no GitHub PR URL is present).
    Returns (ok, merged_verified, note_or_error).
    """
    def _log(msg: str) -> None:
        try:
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"\n[release-merge] {msg}\n")
        except OSError:
            pass

    if pr_url:
        # 1. Check current PR state via gh
        view_proc = _run_cmd(["gh", "pr", "view", pr_url, "--json", "state"], cwd=project_dir, timeout=45)
        if view_proc.returncode == 0:
            try:
                info = json.loads(view_proc.stdout or "{}")
                if str(info.get("state") or "").upper() == "MERGED":
                    _log(f"Verified PR already MERGED: {pr_url}")
                    return True, True, "PR already merged."
            except Exception:
                pass

        # 2. PR is still open (or view returned non-merged) -> merge deterministically
        _log(f"Merging Stage 1 PR into {default_branch}: {pr_url}")
        merge_proc = _run_cmd(["gh", "pr", "merge", pr_url, "--merge", "--delete-branch"], cwd=project_dir, timeout=90)
        if merge_proc.returncode != 0:
            # Retry without --delete-branch in case local checkout blocks branch deletion
            merge_proc = _run_cmd(["gh", "pr", "merge", pr_url, "--merge"], cwd=project_dir, timeout=90)
        if merge_proc.returncode != 0:
            err = (merge_proc.stderr or merge_proc.stdout or "gh pr merge failed").strip()
            _log(f"ERROR: Failed to merge PR {pr_url}: {err}")
            return False, False, f"Failed to merge Stage 1 PR ({pr_url}): {err}"

        _log(f"Merged PR successfully: {pr_url}")
        # Best-effort sync local default branch
        try:
            _run_cmd(["git", "-C", str(project_dir), "checkout", default_branch], cwd=project_dir, timeout=30)
            _run_cmd(["git", "-C", str(project_dir), "pull", "--ff-only", "origin", default_branch], cwd=project_dir, timeout=60)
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
    """Execute Stage 6 (Release — Build & GitHub Release) via pi-profile orchestrator."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_id = f"release-{stamp}-{uuid.uuid4().hex[:6]}"
    run_dir = _state_dir(orch_dir) / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    log_path = run_dir / "release.log"
    report_path = run_dir / "release.report.md"

    with _LOCK:
        st = _load_project_state(orch_dir)
        prev_attempt = int(st["stages"][STAGE6_ID].get("attempt") or 0)
        routing = _resolve_stage_routing(STAGE6_ID, st["stage_overrides"])
        s1 = st["stages"][STAGE1_ID]
        branch_name, default_branch = _git_branch_and_base(project_dir, s1)
        vb = s1.get("version_bump") if isinstance(s1.get("version_bump"), dict) else {}
        release_tag = str(vb.get("next_tag") or "")
        pr_url = str(s1.get("pr_url") or "")
        plan_filename = str(s1.get("plan_filename") or "")

    # If Stage 1 didn't capture a next_tag (e.g. standalone Release run), inspect next-patch-version.sh
    if not release_tag:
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
        rec = _default_stage_record(STAGE6_ID)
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
        st["stages"][STAGE6_ID] = rec
        _save_project_state(orch_dir, st)

    log_path.write_text(
        f"Stage: Release (Build & GitHub Release)\n"
        f"Role:  orchestrator ({routing['provider']}/{routing['model']} thinking={routing['thinking']})\n"
        f"Tag:   {release_tag or '(auto)'}  Branch: {branch_name or 'HEAD'} -> {default_branch}\n"
        f"CWD:   {project_dir}\n\n",
        encoding="utf-8",
    )

    # Step 1: Deterministically merge Stage 1 PR / feature branch into default_branch BEFORE running
    # build, tagging, and GitHub Release so tags/releases are never created on an unmerged branch.
    pr_merged = False
    if pr_url or (branch_name and default_branch and branch_name != default_branch):
        merge_ok, pr_merged, merge_note = _ensure_stage1_pr_merged(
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
                r = st["stages"][STAGE6_ID]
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
            st["stages"][STAGE6_ID]["pr_merged"] = pr_merged
            _save_project_state(orch_dir, st)

    prompt_text = _build_release_prompt(
        project_dir,
        release_tag=release_tag,
        branch_name=branch_name,
        default_branch=default_branch,
        pr_url=pr_url,
        plan_filename=plan_filename,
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
                st = _load_project_state(orch_dir)
                st["stages"][STAGE6_ID]["pid"] = proc.pid
                st["stages"][STAGE6_ID]["pid_starttime"] = _get_pid_starttime(proc.pid)
                _save_project_state(orch_dir, st)
            try:
                rc = proc.wait(timeout=RELEASE_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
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
        merge_ok, pr_merged, merge_note = _ensure_stage1_pr_merged(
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
        r = st["stages"][STAGE6_ID]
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
    """Supervise Stage 3 (Quality Gates) -> Stage 4 (Art Reviewer) -> Stage 5 (Code Review),
    spawning Remediation tasks on any failure, then automatically run Stage 6 (Release)
    once all verification stages pass."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_id = f"orch-{stamp}-{uuid.uuid4().hex[:6]}"
    run_dir = _state_dir(orch_dir) / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    orch_log = run_dir / "orchestrator.log"
    orch_report = run_dir / "orchestrator.report.md"

    start_idx = 0
    resume_directly_to_release = False
    with _LOCK:
        st = _load_project_state(orch_dir)
        prev_attempt = int(st["stages"][STAGE2_ID].get("attempt") or 0)
        stage_rem_limits = dict(st["stage_remediation_passes"])
        if resume:
            for idx, sid in enumerate(POST_EXEC_STAGE_IDS):
                srec = st["stages"][sid]
                if not (srec.get("status") == "completed" and _verdict_passed(srec.get("verdict"))):
                    start_idx = idx
                    break
            else:
                resume_directly_to_release = True
                start_idx = len(POST_EXEC_STAGE_IDS)
        first_step = STAGE6_ID if resume_directly_to_release else POST_EXEC_STAGE_IDS[start_idx]
        passes_by_stage: dict[str, int] = {sid: 0 for sid in POST_EXEC_STAGE_IDS}
        for sid in POST_EXEC_STAGE_IDS:
            st["stages"][sid]["remediation_passes_used"] = 0
            st["stages"][sid]["remediation_passes_limit"] = stage_rem_limits[sid]
        rec = _default_stage_record(STAGE2_ID)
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
        st["stages"][STAGE2_ID] = rec
        _save_project_state(orch_dir, st)

    _append_orch_log(
        orch_log,
        f"Orchestrator {'resumed' if resume else 'started'} at {first_step} "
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
        if sid == STAGE4_ID and art_passed_head:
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
            st["stages"][STAGE2_ID]["current_step"] = sid
            st["stages"][STAGE2_ID]["remediation_passes_used"] = sum(passes_by_stage.values())
            st["stages"][STAGE2_ID]["remediation_passes_by_stage"] = dict(passes_by_stage)
            _save_project_state(orch_dir, st)

        _append_orch_log(orch_log, f"Running {STAGE_SPEC_BY_ID[sid]['name']} ({sid})...")
        if sid == STAGE3_ID:
            verdict, findings = _execute_quality_gates_sync(project_id, project_dir, orch_dir, active_ctx)
        else:
            verdict, findings = _execute_review_stage_sync(sid, project_id, project_dir, orch_dir, active_ctx)

        _append_orch_log(orch_log, f"Stage {sid} finished with verdict={verdict}.")
        if active_ctx.get("stop_requested") or verdict == "STOPPED":
            final_status = "stopped"
            final_verdict = "STOPPED"
            break

        if _verdict_passed(verdict):
            if sid == STAGE4_ID:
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
            st["stages"][STAGE2_ID]["current_step"] = f"remediation:{sid}"
            st["stages"][STAGE2_ID]["remediation_passes_used"] = sum(passes_by_stage.values())
            st["stages"][STAGE2_ID]["remediation_passes_by_stage"] = dict(passes_by_stage)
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

    # Once Quality Gates, Art Reviewer, and Code Review ALL check out -> run Stage 6 (Release)
    if final_status == "completed" and not active_ctx.get("stop_requested"):
        with _LOCK:
            st = _load_project_state(orch_dir)
            st["stages"][STAGE2_ID]["current_step"] = STAGE6_ID
            _save_project_state(orch_dir, st)
        _append_orch_log(orch_log, "All verification stages passed -> running Stage 6 (Release: Build & GitHub Release)...")
        rel_verdict, rel_summary = _execute_release_stage_sync(
            project_id,
            project_dir,
            orch_dir,
            active_ctx,
            is_resume=resume_directly_to_release,
        )
        _append_orch_log(orch_log, f"Stage {STAGE6_ID} finished with verdict={rel_verdict}.")
        if active_ctx.get("stop_requested") or rel_verdict == "STOPPED":
            final_status = "stopped"
            final_verdict = "STOPPED"
        elif rel_verdict != "PASS":
            final_status = "failed"
            final_verdict = "FAIL"
            final_error = f"Release stage failed: {rel_summary[:400]}"

    summary_msg = (
        "All verification stages passed and Release (build & GitHub Release) completed."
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

    with _LOCK:
        st = _load_project_state(orch_dir)
        r = st["stages"][STAGE2_ID]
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
        st["runs"] = ([_archive_run_entry(r)] + st["runs"])[:MAX_HISTORY_RUNS]
        _save_project_state(orch_dir, st)


def _stage1_worker(
    project_id: str,
    project_dir: Path,
    orch_dir: Path,
    run_id: str,
    next_ver_script: Path,
    cmd: list[str],
    prompt_text: str,
    active_ctx: dict[str, Any],
    *,
    is_resume: bool = False,
    prior_pr_url: str = "",
    prior_pr_draft: bool = False,
    prior_version_bump: dict[str, Any] | None = None,
) -> None:
    returncode, kv, stderr_text = _invoke_codex(cmd, project_dir, orch_dir, active_ctx, run_id=run_id)

    run_log_dir: Path | None = None
    with _LOCK:
        st = _load_project_state(orch_dir)
        rec = st["stages"][STAGE1_ID]
        if rec.get("run_id") != run_id:
            return

        rec["pid"] = None
        rec["pid_starttime"] = ""
        rec["exit_code"] = returncode
        run_log_dir = Path(rec["run_log_dir"]) if rec.get("run_log_dir") else None
        found_raw, found_last = _discover_run_files(run_log_dir)

        raw_log_path = kv.get("RAW_LOG_FILE") or (str(found_raw) if found_raw else rec.get("raw_log_path") or "")
        last_msg_path = kv.get("LAST_MESSAGE_FILE") or (str(found_last) if found_last else rec.get("last_message_path") or "")
        rec["raw_log_path"] = raw_log_path
        rec["last_message_path"] = last_msg_path

        reported_session = kv.get("SESSION_ID") or _extract_session_id_from_log(Path(raw_log_path) if raw_log_path else None)
        session_id = reported_session or rec.get("session_id") or ""
        if is_resume and rec.get("session_id") and rec.get("session_id") != session_id:
            kv.pop("STATUS", None)
            stderr_text = "Native resume returned a different Codex session; no changes published."
        else:
            rec["session_id"] = session_id

        if re.fullmatch(r"[0-9]{1,12}", kv.get("ELAPSED_SECONDS", "")):
            rec["elapsed_seconds"] = int(kv["ELAPSED_SECONDS"])
        elif rec.get("started_epoch"):
            rec["elapsed_seconds"] = max(0, int(time.time() - float(rec["started_epoch"])))

        stopped = active_ctx.get("stop_requested")
        # A CLI launch/configuration error is not evidence of partial work.
        # Never scoop up unrelated dirty files into a draft PR on that path.
        if kv.get("STATUS") == "error" and not reported_session:
            kv.pop("STATUS", None)
            stderr_text = stderr_text or "Codex exited without starting a session. Check the raw log."
        if stopped or not kv.get("STATUS"):
            rec.update(status="stopped" if stopped else "failed", verdict="STOPPED" if stopped else "FAIL",
                       codex_status="stopped" if stopped else "error", finished_utc=_utc_now(),
                       error="" if stopped else stderr_text[:2000],
                       pr_skipped_reason="Run stopped by user." if stopped else "No verified Codex result; skipped PR creation.")
            st["runs"] = ([_archive_run_entry(rec)] + st["runs"])[:MAX_HISTORY_RUNS]
            _save_project_state(orch_dir, st)
            return

        codex_status = kv["STATUS"]
        rec["codex_status"] = codex_status
        if codex_status == "error" and stderr_text.strip() and not rec.get("error"):
            rec["error"] = stderr_text.strip()[:2000]

        rec["status"] = "post_processing"
        _save_project_state(orch_dir, st)

    last_message_text = _safe_read_text(Path(last_msg_path) if last_msg_path else None)
    pr_outcome = run_post_codex_pr_automation(
        project_dir=project_dir,
        next_version_script=next_ver_script,
        prompt=prompt_text,
        codex_status=codex_status,
        session_id=session_id,
        last_message=last_message_text,
        raw_log_path=raw_log_path,
        is_resume=is_resume,
        prior_pr_url=prior_pr_url,
        prior_pr_draft=prior_pr_draft,
        prior_version_bump=prior_version_bump,
        run_log_dir=run_log_dir,
    )

    should_auto_orchestrate = False
    with _LOCK:
        st = _load_project_state(orch_dir)
        rec = st["stages"][STAGE1_ID]
        if rec.get("run_id") == run_id:
            rec["version_bump"] = pr_outcome.get("version_bump")
            rec["pr_url"] = pr_outcome.get("pr_url") or ""
            rec["pr_draft"] = bool(pr_outcome.get("pr_draft"))
            rec["pr_skipped_reason"] = pr_outcome.get("pr_skipped_reason") or ""
            rec["pr_error"] = pr_outcome.get("pr_error") or ""
            if active_ctx.get("stop_requested"):
                rec.update(status="stopped", verdict="STOPPED")
            elif codex_status == "ok":
                rec["status"] = "completed"
                rec["verdict"] = "PASS"
                # Auto-handoff to Orchestrator is the only mode (always runs after Stage 1 completes)
                should_auto_orchestrate = not bool(active_ctx.get("stop_requested"))
            elif codex_status == "timeout":
                rec["status"] = "timeout"
                rec["verdict"] = "FAIL"
            else:
                rec["status"] = "failed"
                rec["verdict"] = "FAIL"
            rec["finished_utc"] = _utc_now()
            if rec.get("started_epoch"):
                rec["elapsed_seconds"] = max(rec.get("elapsed_seconds") or 0, int(time.time() - float(rec["started_epoch"])))
            st["runs"] = ([_archive_run_entry(rec)] + st["runs"])[:MAX_HISTORY_RUNS]
            _save_project_state(orch_dir, st)

    if should_auto_orchestrate and not active_ctx.get("stop_requested"):
        active_ctx["stage_id"] = STAGE2_ID
        _run_orchestrator_loop_sync(project_id, project_dir, orch_dir, active_ctx)


def _sanitize_plan_filename(raw_name: str) -> str:
    base = Path(str(raw_name or "plan.md")).name.strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    if not cleaned or cleaned in (".", ".."):
        return "plan.md"
    return cleaned[:120]


def start_stage1(
    project: dict[str, Any],
    *,
    prompt: str = "",
    plan_filename: str = "",
    plan_content: str = "",
    thinking: str = DEFAULT_THINKING,
    threads: int | str = DEFAULT_THREADS,
    provider: str = "",
    model: str = "",
    is_resume: bool = False,
) -> tuple[int, dict[str, Any]]:
    project_id = str(project.get("id") or "")
    if not project.get("local_cloned", True) or not project.get("path"):
        return 400, {"error": "Project is not cloned locally. Clone it first before running Persistence Stage 1."}

    project_dir = Path(project["path"])
    orch_dir = Path(project["orch_dir"]) if project.get("orch_dir") else (project_dir / ".orchestrator")
    if not project_dir.is_dir():
        return 400, {"error": f"Project directory does not exist: {project_dir}"}

    raw_plan = str(plan_content if plan_content else prompt or "").lstrip("\ufeff")
    plan_clean = raw_plan.strip()
    if not plan_clean:
        return 400, {"error": "Upload a plan.md file before starting Stage 1."}
    plan_bytes = len(raw_plan.encode("utf-8"))
    if plan_bytes > MAX_PLAN_BYTES:
        return 400, {"error": f"Uploaded plan exceeds 1 MB limit ({plan_bytes} bytes)."}
    safe_plan_name = _sanitize_plan_filename(plan_filename or "plan.md")

    # Stage 1 thinking is permanently pinned to persistent
    thinking_clean = DEFAULT_THINKING

    try:
        threads_int = int(threads)
    except (TypeError, ValueError):
        return 400, {"error": f"Invalid thread count: {threads}. Expected integer between {MIN_THREADS} and {MAX_THREADS}."}
    if threads_int < MIN_THREADS or threads_int > MAX_THREADS:
        return 400, {"error": f"Thread count must be between {MIN_THREADS} and {MAX_THREADS}."}

    run_script, next_ver_script = get_skill_scripts()
    if not run_script.is_file():
        return 500, {"error": f"Skill runner script not found: {run_script}"}

    root = codex_guard.workspace_root(project_dir).resolve()
    with _LOCK, ExitStack() as startup:
        # Serialize admission across project aliases and monitor processes before
        # checking out branches, writing plans or replacing a resumable record.
        if startup.enter_context(codex_guard.lease(root, "stage1")) is None or codex_guard.busy(root):
            return 409, {"error": "Codex is already running in this workspace. Wait for it to finish before retrying."}
        st = _load_project_state(orch_dir)
        st = _reconcile_state_locked(project_id, orch_dir, st, project_dir=project_dir)
        busy, busy_stage = _is_project_busy_locked(project_id, st, project_dir=project_dir, check_pipeline_lease=False)
        if busy:
            return 409, {"error": f"Persistence pipeline is already running ({busy_stage}). Stop it first before starting a new run."}

        # Stage 1 is permanently pinned to openai-codex / gpt-6.3-astra / persistent
        st["stage_overrides"].pop(STAGE1_ID, None)
        prev_s1 = st["stages"][STAGE1_ID]
        prev_attempt = int(prev_s1.get("attempt") or 0) if is_resume else 0
        prior_session_id = str(prev_s1.get("session_id") or "").strip() if is_resume else ""
        if prior_session_id and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", prior_session_id):
            return 400, {"error": "Invalid saved Codex session ID; refusing to resume a different session."}
        prior_pr_url = str(prev_s1.get("pr_url") or "") if is_resume else ""
        prior_pr_draft = bool(prev_s1.get("pr_draft")) if is_resume else False
        prior_version_bump = dict(prev_s1["version_bump"]) if (is_resume and isinstance(prev_s1.get("version_bump"), dict)) else None

        # On fresh Stage 1 start (not resume), if repo is cleanly sitting on a stale feature branch,
        # switch back to default_branch so we never branch new work off an unrelated prior branch.
        if not is_resume:
            cur_br, def_br = _git_branch_and_base(project_dir)
            if cur_br and def_br and cur_br != def_br:
                porcelain_pre = _run_cmd(
                    ["git", "-C", str(project_dir), "status", "--porcelain", "--", ".", ":!.orchestrator"],
                    cwd=project_dir,
                    timeout=15,
                )
                if porcelain_pre.returncode == 0 and not porcelain_pre.stdout.strip():
                    has_def = _run_cmd(
                        ["git", "-C", str(project_dir), "rev-parse", "--verify", f"refs/heads/{def_br}"],
                        cwd=project_dir,
                        timeout=10,
                    )
                    if has_def.returncode == 0:
                        _run_cmd(["git", "-C", str(project_dir), "checkout", def_br], cwd=project_dir, timeout=30)

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        run_id = f"pers-{stamp}-{uuid.uuid4().hex[:6]}"
        run_log_dir = _state_dir(orch_dir) / "runs" / run_id
        run_log_dir.mkdir(parents=True, exist_ok=True)

        plan_file_path = run_log_dir / ("plan.md" if safe_plan_name.lower() == "prompt.md" else safe_plan_name)
        plan_file_path.write_text(plan_clean + "\n", encoding="utf-8", newline="\n")

        structured_prompt = build_codex_persistent_prompt(
            plan_clean,
            plan_filename=safe_plan_name,
            is_resume=is_resume,
            prior_session_id=prior_session_id,
        )
        prompt_path = run_log_dir / "prompt.md"
        prompt_path.write_text(structured_prompt, encoding="utf-8", newline="\n")

        s1_provider = "openai-codex"
        s1_model = DEFAULT_MODEL
        prompt_budget_min = parse_prompt_time_budget_minutes(plan_clean)
        hard_timeout_arg = f"{prompt_budget_min + 5}m" if prompt_budget_min else "0"

        cmd = [
            _bash(),
            str(run_script),
            "--cd",
            str(project_dir),
            "--model",
            s1_model,
            "--effort",
            thinking_clean,
            "--threads",
            str(threads_int),
            "--sandbox",
            DEFAULT_SANDBOX,
            "--timeout",
            hard_timeout_arg,
            "--prompt-file",
            str(prompt_path),
            "--log-dir",
            str(run_log_dir),
        ]
        if prior_session_id:
            if _script_supports_resume_session(run_script):
                cmd.extend(["--resume-session", prior_session_id])
            else:
                # Original wrappers forward everything after -- to codex exec
                # and append '-' for stdin. Never select a global --last session.
                cmd.extend(["--", "resume", prior_session_id])

        rec = _default_stage_record(STAGE1_ID)
        rec.update(
            {
                "status": "running",
                "attempt": prev_attempt + 1,
                "run_id": run_id,
                "workspace_root": str(root),
                "monitor_pid": os.getpid(),
                "monitor_starttime": _get_pid_starttime(os.getpid()),
                "session_id": prior_session_id,
                "pr_url": prior_pr_url,
                "pr_draft": prior_pr_draft,
                "version_bump": prior_version_bump,
                "prompt": plan_clean,
                "plan_filename": safe_plan_name,
                "plan_size_bytes": plan_bytes,
                "plan_path": str(plan_file_path),
                "provider": s1_provider,
                "model": s1_model,
                "thinking": thinking_clean,
                "threads": threads_int,
                "sandbox": DEFAULT_SANDBOX,
                "started_utc": _utc_now(),
                "started_epoch": time.time(),
                "run_log_dir": str(run_log_dir),
                "prompt_path": str(prompt_path),
            }
        )
        st["stages"][STAGE1_ID] = rec
        _save_project_state(orch_dir, st)

        active_ctx: dict[str, Any] = {
            "stage_id": STAGE1_ID,
            "run_id": run_id,
            "proc": None,
            "stop_requested": False,
            "thread": None,
        }

        def fail_worker(exc: Exception) -> None:
            state = _load_project_state(orch_dir)
            record = state["stages"][active_ctx["stage_id"]]
            if active_ctx["stage_id"] == STAGE1_ID and record.get("run_id") != run_id:
                return
            record.update(status="failed", verdict="FAIL", pid=None, pid_starttime="", finished_utc=_utc_now(),
                          error=f"Persistence worker failed: {exc}"[:2000])
            if record.get("exit_code") is None:
                record["exit_code"] = 1
            state["runs"] = ([_archive_run_entry(record)] + state["runs"])[:MAX_HISTORY_RUNS]
            _save_project_state(orch_dir, state)

        def run() -> None:
            try:
                _stage1_worker(project_id, project_dir, orch_dir, run_id, next_ver_script, cmd, plan_clean, active_ctx,
                               is_resume=is_resume, prior_pr_url=prior_pr_url, prior_pr_draft=prior_pr_draft,
                               prior_version_bump=prior_version_bump)
            except Exception as exc:
                with _LOCK:
                    fail_worker(exc)
            finally:
                with _LOCK:
                    if _ACTIVE_RUNS.get(project_id) is active_ctx:
                        _ACTIVE_RUNS.pop(project_id, None)
                    ownership.close()

        worker = threading.Thread(target=run, name=f"persistence-stage1-{run_id}", daemon=True)
        active_ctx["thread"] = worker
        _ACTIVE_RUNS[project_id] = active_ctx
        ownership = startup.pop_all()
        try:
            worker.start()
        except Exception as exc:
            ownership.close()
            _ACTIVE_RUNS.pop(project_id, None)
            fail_worker(exc)
            return 500, {"error": f"Could not start Stage 1: {exc}"}

    return 200, {"ok": True, "state": get_persistence_state(project)}


def start_stage(
    project: dict[str, Any],
    *,
    stage_id: str,
    prompt: str = "",
    plan_filename: str = "",
    plan_content: str = "",
    thinking: str = "",
    threads: int | str = DEFAULT_THREADS,
    provider: str = "",
    model: str = "",
    resume: bool = False,
) -> tuple[int, dict[str, Any]]:
    sid = str(stage_id or "").strip().lower()
    if sid not in STAGE_SPEC_BY_ID:
        return 400, {"error": f"Unknown Persistence stage: {stage_id}"}
    if sid == STAGE1_ID:
        if resume:
            return resume_stage(project, stage_id=STAGE1_ID, threads=threads)
        return start_stage1(
            project,
            prompt=prompt,
            plan_filename=plan_filename,
            plan_content=plan_content,
            threads=threads,
            provider=provider,
            model=model,
        )

    project_id = str(project.get("id") or "")
    if not project.get("local_cloned", True) or not project.get("path"):
        return 400, {"error": "Project is not cloned locally."}
    project_dir = Path(project["path"])
    orch_dir = Path(project["orch_dir"]) if project.get("orch_dir") else (project_dir / ".orchestrator")
    if not project_dir.is_dir():
        return 400, {"error": f"Project directory does not exist: {project_dir}"}

    root = codex_guard.workspace_root(project_dir).resolve()
    with _LOCK, ExitStack() as startup:
        if startup.enter_context(codex_guard.lease(root, "stage1")) is None or codex_guard.busy(root):
            return 409, {"error": "Codex or Persistence pipeline is already running in this workspace. Wait for it to finish before retrying."}
        st = _load_project_state(orch_dir)
        st = _reconcile_state_locked(project_id, orch_dir, st, project_dir=project_dir)
        busy, busy_stage = _is_project_busy_locked(project_id, st, project_dir=project_dir, check_pipeline_lease=False)
        if busy:
            return 409, {"error": f"Persistence pipeline is already running ({busy_stage}). Stop it first."}

        if sid == STAGE6_ID:
            prereq_ok, missing = _check_release_prerequisites(st)
            if not prereq_ok:
                return 400, {
                    "error": f"Cannot start Release stage until all verification stages pass. Pending/failed: {', '.join(missing)}."
                }

        prov_clean = str(provider or "").strip()
        mod_clean = str(model or "").strip()
        think_clean = str(thinking or "").strip().lower()
        if sid != STAGE2_ID and (prov_clean or mod_clean or think_clean):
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
                    _save_project_state(orch_dir, st)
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
                if sid == STAGE2_ID:
                    _run_orchestrator_loop_sync(project_id, project_dir, orch_dir, active_ctx, resume=resume)
                elif sid == STAGE3_ID:
                    _execute_quality_gates_sync(project_id, project_dir, orch_dir, active_ctx)
                elif sid == STAGE6_ID:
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
    threads: int | str | None = None,
) -> tuple[int, dict[str, Any]]:
    sid = str(stage_id or "").strip().lower()
    if sid not in STAGE_SPEC_BY_ID:
        return 400, {"error": f"Unknown Persistence stage: {stage_id}"}

    if sid == STAGE1_ID:
        orch_dir = Path(project["orch_dir"]) if project.get("orch_dir") else None
        if orch_dir is None:
            return 400, {"error": "Project is not cloned locally."}
        with _LOCK:
            st = _load_project_state(orch_dir)
            s1 = st["stages"][STAGE1_ID]
            saved_plan_path = Path(s1["plan_path"]) if s1.get("plan_path") else None
            plan_text = str(s1.get("prompt") or "")
            if not plan_text and saved_plan_path:
                plan_text = _safe_read_text(saved_plan_path, max_bytes=MAX_PLAN_BYTES)
            plan_name = str(s1.get("plan_filename") or "plan.md")
            eff_threads = threads if threads not in (None, "") else int(s1.get("threads") or DEFAULT_THREADS)
        if not plan_text.strip():
            return 400, {"error": "No previous Stage 1 plan found to resume. Upload a plan.md and click Start."}
        return start_stage1(
            project,
            plan_filename=plan_name,
            plan_content=plan_text,
            threads=eff_threads,
            is_resume=True,
        )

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
        if startup.enter_context(codex_guard.lease(root, "stage1")) is None or codex_guard.busy(root):
            return 409, {"error": "Codex or Persistence pipeline is already running in this workspace. Wait for it to finish before retrying."}
        st = _load_project_state(orch_dir)
        st = _reconcile_state_locked(project_id, orch_dir, st, project_dir=project_dir)
        busy, busy_stage = _is_project_busy_locked(project_id, st, project_dir=project_dir, check_pipeline_lease=False)
        if busy:
            return 409, {"error": f"Persistence pipeline is already running ({busy_stage}). Stop it first."}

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
                    if sid == STAGE1_ID:
                        r["pr_skipped_reason"] = "Run was stopped by user; skipped PR creation."
            for rem in st["remediations"]:
                if isinstance(rem, dict) and rem.get("status") == "running":
                    rem["status"] = "stopped"
                    rem["pid"] = None
                    rem["pid_starttime"] = ""
                    rem["finished_utc"] = _utc_now()
            _save_project_state(orch_dir, st)

    return 200, {"ok": True, "state": get_persistence_state(project)}


def stop_stage1(project: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return stop_active(project, stage_id=STAGE1_ID)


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
    if sid == STAGE1_ID:
        return 400, {"error": "Stage 1 model is fixed to gpt-6.3-astra (persistent) and cannot be overridden."}
    if sid == STAGE2_ID:
        return 400, {"error": "Stage 2 (Orchestrator) is deterministic supervision and does not use a model."}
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
        think_clean = DEFAULT_THINKING if sid == STAGE1_ID else str(thinking or "").strip().lower()
        if sid != STAGE1_ID and think_clean and think_clean not in PERSISTENCE_VALID_THINKING_LEVELS:
            return 400, {"error": f"Invalid thinking level '{think_clean}' for {sid}."}

        base = _resolve_role_model(_default_role_for_stage(sid))
        next_ov = {
            "provider": prov_clean or base["provider"],
            "model": mod_clean or base["model"],
            "thinking": DEFAULT_THINKING if sid == STAGE1_ID else (think_clean or base["thinking"]),
        }
        # If matches Persistence default exactly, drop override cleanly
        if (
            next_ov["provider"] == base["provider"]
            and next_ov["model"] == base["model"]
            and next_ov["thinking"] == (DEFAULT_THINKING if sid == STAGE1_ID else base["thinking"])
        ):
            st["stage_overrides"].pop(sid, None)
        else:
            st["stage_overrides"][sid] = next_ov
        _save_project_state(orch_dir, st)

    return 200, {"ok": True, "state": get_persistence_state(project)}


def reset_stage1(project: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return reset_stage(project, STAGE1_ID)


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
