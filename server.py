#!/usr/bin/env python3
"""
Agent Workflow Monitor Server
Project-agnostic, read-only live dashboard for multi-agent orchestrator sessions.
Uses Python 3 standard library only (zero external dependencies).

Supports:
- Auto-discovering multiple Git repositories under --scan-root (or explicit --project paths)
- Dynamic orchestrator runtime directory detection (Saved/Logs/orchestrator, .orchestrator, logs/orchestrator)
- Optional integration with a repository's tools/orchestrator/{build_ticket_brief,dispatch}.py toolkit
- Watchdog v5.0 / v5.1 telemetry, DAG frontier, git worktrees, live logs, and context packets
"""

from __future__ import annotations

import argparse
import base64
import datetime
import fnmatch
import hashlib
import importlib.util
import json
import mimetypes
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, unquote, urlparse
import urllib.error
import urllib.request

APP_DIR = Path(__file__).resolve().parent
BUNDLED_ORCHESTRATOR_DIR = APP_DIR / "orchestrator"
if str(BUNDLED_ORCHESTRATOR_DIR) not in sys.path:
    sys.path.insert(0, str(BUNDLED_ORCHESTRATOR_DIR))

import agent_registry  # noqa: E402
import persistence_pipeline  # noqa: E402

_ACTIVE_AGENTS_DIR: Path | None = None
_ACTIVE_SCAN_ROOTS: list[Path] = []


def get_agents_registry() -> dict[str, Any]:
    """Load the canonical project-agnostic role/stage registry from ``zunsxl/agents``."""
    return agent_registry.load_agents_registry(
        agents_dir=_ACTIVE_AGENTS_DIR,
        scan_roots=_ACTIVE_SCAN_ROOTS or None,
    )


def get_project_profile(project_dir: Path | None) -> dict[str, Any]:
    """Load and normalize ``<project_dir>/project-profile.json`` with safe generic defaults."""
    return agent_registry.load_project_profile(project_dir)


def _resolve_pipeline_script(project_dir: Path) -> Path | None:
    """Resolve the orchestrator pipeline controller.

    Returns the project's ``tools/orchestrator/pipeline.py`` override if present, or
    the monitor's bundled ``orchestrator/pipeline.py`` for repositories that opt in via
    ``project-profile.json``. Bare log-only repositories return ``None``.
    """
    override = project_dir / "tools" / "orchestrator" / "pipeline.py"
    if override.is_file():
        return override
    if agent_registry.has_project_profile(project_dir):
        bundled = BUNDLED_ORCHESTRATOR_DIR / "pipeline.py"
        if bundled.is_file():
            return bundled
    return None


def _project_role_available(project_dir: Path, role_id: str) -> bool:
    """Return True if ``role_id`` is available via ``zunsxl/agents`` + ``project-profile.json`` (or legacy repo docs)."""
    prof = get_project_profile(project_dir)
    if prof.get("_loaded"):
        enabled = (prof.get("agents") or {}).get("enabled_roles") or []
        if enabled:
            return role_id in enabled
        if role_id in ("art-reviewer", "art-auditor", "designer"):
            return bool((prof.get("agents") or {}).get("art_pipeline_enabled"))
        if role_id == "character-artist":
            return bool((prof.get("agents") or {}).get("character_pipeline_enabled"))
        return role_id in get_agents_registry().get("role_map", {})
    if (project_dir / "agents" / f"{role_id}.md").is_file():
        return True
    return False


def _load_or_create_csrf_token() -> str:
    """Persist CSRF token per user cache dir (0600) so monitor restarts don't break open browser tabs."""
    explicit = os.environ.get("WORKFLOW_CSRF_TOKEN_FILE", "").strip()
    if explicit:
        tok_path = Path(explicit).expanduser()
    else:
        xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
        base = Path(xdg).expanduser() if xdg else (Path.home() / ".cache")
        tok_path = base / "agent-workflow-monitor" / "csrf.token"
    try:
        if tok_path.is_file():
            existing = tok_path.read_text(encoding="utf-8").strip()
            if len(existing) >= 32:
                return existing
    except OSError:
        pass
    token = secrets.token_hex(24)
    try:
        tok_path.parent.mkdir(parents=True, exist_ok=True)
        tok_path.write_text(token + "\n", encoding="utf-8")
        os.chmod(tok_path, 0o600)
    except OSError:
        pass
    return token


CSRF_TOKEN = _load_or_create_csrf_token()

_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple[Any, ...], tuple[float | None, Future]] = {}
CACHE_TTL_SEC = 4.0
PROJECTS_CACHE_TTL_SEC = 15.0
AUDIT_STATE_CACHE_TTL_SEC = 30.0
_STATUS_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="git-status")
_STATUS_SLOTS = threading.BoundedSemaphore(12)
STATUS_TTL_SEC = 5.0
STATUS_WAIT_SEC = 0.15  # Shared by all worktrees in one dashboard snapshot.


def _invalidate_project_cache(
    project_id: str | None = None,
    *,
    orch_dir: Path | None = None,
    project_dir: Path | None = None,
    include_projects: bool = False,
) -> None:
    """Invalidate cached dashboard snapshots scoped to a single project rather than wiping all projects."""
    if not project_id and orch_dir is None and project_dir is None:
        with _CACHE_LOCK:
            _CACHE.clear()
        return
    o_res = orch_dir.resolve() if orch_dir is not None else None
    p_res = project_dir.resolve() if project_dir is not None else None
    with _CACHE_LOCK:
        for k in list(_CACHE.keys()):
            if not isinstance(k, tuple) or not k:
                continue
            tag = k[0]
            if include_projects and tag == "projects":
                _CACHE.pop(k, None)
                continue
            if tag in ("state", "status", "audit-state", "tokens"):
                if (
                    (project_id and project_id in k)
                    or (o_res is not None and o_res in k)
                    or (p_res is not None and p_res in k)
                ):
                    _CACHE.pop(k, None)


def _snapshot_future(key: tuple[Any, ...], collect: Callable[[], Any], ttl: float, *, background: bool = False) -> Future:
    """Share in-flight reads without holding the cache lock across I/O or waits."""
    with _CACHE_LOCK:
        now = time.monotonic()
        entry = _CACHE.get(key)
        if entry and (entry[0] is None or now < entry[0]):
            return entry[1]
        if len(_CACHE) >= 256:
            for old_key, (expiry, _) in list(_CACHE.items()):
                if expiry is not None and (now >= expiry or len(_CACHE) >= 256):
                    del _CACHE[old_key]
        future = Future()
        if background and not _STATUS_SLOTS.acquire(blocking=False):
            future.set_result(None)  # Saturated: unknown, never clean.
            return future
        _CACHE[key] = (None, future)

    def run() -> None:
        try:
            result = collect()
        except BaseException as exc:
            with _CACHE_LOCK:
                if _CACHE.get(key) == (None, future):
                    del _CACHE[key]
            future.set_exception(exc)
        else:
            with _CACHE_LOCK:
                # A reset during collection may have cleared or replaced this flight.
                if _CACHE.get(key) == (None, future):
                    if ttl > 0:
                        _CACHE[key] = (time.monotonic() + ttl, future)
                    else:
                        del _CACHE[key]
            future.set_result(result)
        finally:
            if background:
                _STATUS_SLOTS.release()

    if background:
        try:
            _STATUS_POOL.submit(run)
        except RuntimeError:  # Shutting down; don't leave waiters or a slot stranded.
            _STATUS_SLOTS.release()
            future.set_result(None)
            with _CACHE_LOCK:
                if _CACHE.get(key) == (None, future):
                    del _CACHE[key]
    else:
        run()
    return future

_PR_CACHE_LOCK = threading.Lock()
_PR_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
PR_CACHE_TTL_SEC = 45.0

_USAGE_CACHE_LOCK = threading.Lock()
_USAGE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
USAGE_CACHE_TTL_SEC = 60.0
_SYSTEM_USAGE_CACHE_LOCK = threading.Lock()
_SYSTEM_USAGE_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
SYSTEM_USAGE_CACHE_TTL_SEC = 10.0
_AGY_LAST_GOOD_LOCK = threading.Lock()
_AGY_LAST_GOOD_BARS: tuple[float, list[dict[str, Any]]] | None = None
AGY_STALE_FALLBACK_SEC = 600.0
_TOKEN_FILE_CACHE_LOCK = threading.Lock()
_TOKEN_FILE_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}
_TOKEN_FILE_CACHE_MAX = 512
_AUDIT_LOCK = threading.Lock()
_AUDIT_ACTIVE: dict[tuple[str, str], dict[str, Any]] = {}
AUDIT_RUN_TIMEOUT_SEC = 3600.0
_PREV_CPU_SAMPLE: tuple[int, int] | None = None

_GH_OWNER_LOCK = threading.Lock()
_GH_OWNER_CACHE: tuple[float, str | None] | None = None
_GH_REPOS_LOCK = threading.Lock()
_GH_REPOS_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
GH_REPOS_CACHE_TTL_SEC = 60.0

_BOOT_AGENTS_REG = agent_registry.load_agents_registry()
_BOOT_STAGES = _BOOT_AGENTS_REG.get("stages") or {}
PRIMARY_AUTO_START_STAGES: tuple[str, ...] = tuple(
    _BOOT_STAGES.get("primary")
    or (
        "PRODUCT-MANAGER",
        "SOFTWARE-ARCHITECT",
        "ORCHESTRATOR",
        "STAGE1-GATES",
        "REVIEW-DESIGN",
        "REVIEW-ART",
        "CODE-REVIEW",
        "RELEASE-LOCK",
    )
)
POST_EXEC_AUTO_START_STAGES: tuple[str, ...] = tuple(
    _BOOT_STAGES.get("post_execution")
    or (
        "STAGE1-GATES",
        "REVIEW-DESIGN",
        "REVIEW-ART",
        "CODE-REVIEW",
        "RELEASE-LOCK",
    )
)
REVIEW_REMEDIATION_PASS_STAGES: tuple[str, ...] = tuple(
    _BOOT_STAGES.get("remediation_pass_stages")
    or (
        "REVIEW-DESIGN",
        "REVIEW-ART",
    )
)
DEFAULT_REMEDIATION_PASSES: int = 1
MIN_REMEDIATION_PASSES: int = 0
MAX_REMEDIATION_PASSES: int = 5
_AUTO_START_STAGE_ALIASES: dict[str, str] = {
    "pm": "PRODUCT-MANAGER",
    "product-manager": "PRODUCT-MANAGER",
    "product_manager": "PRODUCT-MANAGER",
    "sa": "SOFTWARE-ARCHITECT",
    "architect": "SOFTWARE-ARCHITECT",
    "software-architect": "SOFTWARE-ARCHITECT",
    "software_architect": "SOFTWARE-ARCHITECT",
    "orch": "ORCHESTRATOR",
    "orchestrator": "ORCHESTRATOR",
    "stage1-gates": "STAGE1-GATES",
    "stage1_gates": "STAGE1-GATES",
    "quality-gates": "STAGE1-GATES",
    "quality_gates": "STAGE1-GATES",
    "review-design": "REVIEW-DESIGN",
    "review_design": "REVIEW-DESIGN",
    "design-review": "REVIEW-DESIGN",
    "design_review": "REVIEW-DESIGN",
    "review-art": "REVIEW-ART",
    "review_art": "REVIEW-ART",
    "art-review": "REVIEW-ART",
    "art_review": "REVIEW-ART",
    "code-review": "CODE-REVIEW",
    "code_review": "CODE-REVIEW",
    "release-lock": "RELEASE-LOCK",
    "release_lock": "RELEASE-LOCK",
    "release-gate": "RELEASE-LOCK",
    "release_gate": "RELEASE-LOCK",
}


def auto_start_config_path() -> Path:
    """Path where per-stage Auto-Start flags are persisted so pipeline.py and server.py stay in sync."""
    explicit = os.environ.get("WORKFLOW_AUTO_START_FILE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "agent-workflow-monitor" / "auto-start.json"


def _load_persisted_auto_start_stages() -> dict[str, bool]:
    stages = {sid: False for sid in PRIMARY_AUTO_START_STAGES}
    path = auto_start_config_path()
    data: Any = None
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = None
    raw = data.get("stages") if isinstance(data, dict) else None
    if isinstance(raw, dict):
        # Keep PRODUCT-MANAGER PR auto-start off on fresh server boot (safety default); restore handoff stages.
        for sid in PRIMARY_AUTO_START_STAGES:
            if sid != "PRODUCT-MANAGER" and sid in raw:
                stages[sid] = bool(raw[sid])
    return stages


def _coerce_remediation_passes(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str) and raw.strip().lstrip("+-").isdigit():
        try:
            val = int(raw.strip())
        except ValueError:
            return None
    else:
        return None
    if MIN_REMEDIATION_PASSES <= val <= MAX_REMEDIATION_PASSES:
        return val
    return None


def _load_persisted_remediation_passes() -> dict[str, int]:
    passes = {sid: DEFAULT_REMEDIATION_PASSES for sid in REVIEW_REMEDIATION_PASS_STAGES}
    path = auto_start_config_path()
    data: Any = None
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = None
    raw = data.get("remediation_passes") if isinstance(data, dict) else None
    if isinstance(raw, dict):
        for sid in REVIEW_REMEDIATION_PASS_STAGES:
            if sid in raw:
                coerced = _coerce_remediation_passes(raw[sid])
                if coerced is not None:
                    passes[sid] = coerced
    return passes


def _load_persisted_reset_suppressed() -> dict[tuple[str, str, str], str]:
    suppressed: dict[tuple[str, str, str], str] = {}
    path = auto_start_config_path()
    data: Any = None
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = None
    raw = data.get("reset_suppressed") if isinstance(data, dict) else None
    if isinstance(raw, dict):
        for raw_k, raw_v in raw.items():
            if not isinstance(raw_k, str) or not isinstance(raw_v, str):
                continue
            parts = raw_k.split("\x1f")
            if len(parts) == 3 and all(parts):
                suppressed[(parts[0], parts[1], parts[2])] = raw_v
    return suppressed


def _save_persisted_auto_start_stages(
    stages: dict[str, bool],
    remediation_passes: dict[str, int] | None = None,
    reset_suppressed: dict[tuple[str, str, str], str] | None = None,
) -> None:
    path = auto_start_config_path()
    if remediation_passes is None or reset_suppressed is None:
        if "_AUTO_START_LOCK" in globals() and "_AUTO_START_STATE" in globals():
            with _AUTO_START_LOCK:
                if remediation_passes is None:
                    rem_source = dict(_AUTO_START_STATE.get("remediation_passes") or {})
                else:
                    rem_source = remediation_passes
                if reset_suppressed is None:
                    sup_source = dict(_AUTO_START_STATE.get("reset_suppressed") or {})
                else:
                    sup_source = reset_suppressed
        else:
            rem_source = remediation_passes if remediation_passes is not None else _load_persisted_remediation_passes()
            sup_source = reset_suppressed if reset_suppressed is not None else _load_persisted_reset_suppressed()
    else:
        rem_source = remediation_passes
        sup_source = reset_suppressed
    rem_payload: dict[str, int] = {}
    for sid in REVIEW_REMEDIATION_PASS_STAGES:
        coerced = _coerce_remediation_passes(rem_source.get(sid))
        rem_payload[sid] = coerced if coerced is not None else DEFAULT_REMEDIATION_PASSES
    sup_payload: dict[str, str] = {}
    for sk, sv in sup_source.items():
        if isinstance(sk, tuple) and len(sk) == 3 and isinstance(sv, str):
            sup_payload["\x1f".join(str(x) for x in sk)] = sv
    payload = {
        "updated_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stages": {sid: bool(stages.get(sid, False)) for sid in PRIMARY_AUTO_START_STAGES},
        "remediation_passes": rem_payload,
        "reset_suppressed": sup_payload,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = _unique_tmp_path(path)
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


_AUTO_START_LOCK = threading.Lock()
_AUTO_START_STATE: dict[str, Any] = {
    "enabled": False,
    "armed_utc": None,
    "seen_keys": set(),
    "handoff_seen_keys": set(),
    "reset_suppressed": _load_persisted_reset_suppressed(),
    "last_event": None,
    "stages": _load_persisted_auto_start_stages(),
    "remediation_passes": _load_persisted_remediation_passes(),
}
AUTO_START_POLL_SEC = 30.0
HANDOFF_POLL_SEC = 5.0

_LAUNCH_LOCK = threading.RLock()
_OVERRIDES_LOCK = threading.RLock()
_ACTIVE_LAUNCHES: dict[tuple[str, str, str], dict[str, Any]] = {}
_RESETTING_STAGES: set[tuple[str, str, str]] = set()


def _unique_tmp_path(path: Path) -> Path:
    return path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}.{threading.get_ident()}")

_SLUG_CACHE_LOCK = threading.Lock()
_SLUG_CACHE: dict[str, tuple[int, str | None]] = {}

_SPEC_PARSE_CACHE_LOCK = threading.Lock()
_SPEC_PARSE_CACHE: dict[tuple[str, str, str], tuple[str | None, str, list[dict[str, Any]], list[dict[str, Any]], list[Any]]] = {}
_SPEC_PARSE_CACHE_MAX = 64

_LOG_META_CACHE_LOCK = threading.Lock()
_LOG_META_CACHE: dict[tuple[str, int, int, str], dict[str, Any]] = {}
_LOG_META_CACHE_MAX = 512

_LOG_TAIL_CACHE_LOCK = threading.Lock()
_LOG_TAIL_CACHE: dict[tuple[str, int, int, int], str] = {}
_LOG_TAIL_CACHE_MAX = 64

_PR_SPEC_CACHE_LOCK = threading.Lock()
_PR_SPEC_CACHE: dict[tuple[str, str, str, str], str] = {}
_PR_SPEC_CACHE_MAX = 128

_CPU_SAMPLE_LOCK = threading.Lock()

_PM_CHAT_LOCK = threading.Lock()
_PM_CHAT_ACTIVE: dict[str, dict[str, Any]] = {}
PM_CHAT_SESSION_MAX_TURNS = 16
PM_CHAT_SESSION_MAX_BYTES = 256 * 1024
PM_CHAT_TURN_TIMEOUT_SEC = 600.0

_PLAN_UPLOAD_LOCK = threading.Lock()
_PLAN_UPLOAD_ACTIVE: dict[str, dict[str, Any]] = {}
PLAN_UPLOAD_MAX_BYTES = 1024 * 1024
PLAN_UPLOAD_TIMEOUT_SEC = 1800.0

_OVERSEER_LOCK = threading.RLock()
_OVERSEER_ACTIVE: dict[tuple[str, str], dict[str, Any]] = {}
_OVERSEER_READY_SINCE: dict[tuple[str, str, str], float] = {}
_OVERSEER_FAILED_SINCE: dict[tuple[str, str, str], float] = {}
_OVERSEER_PR_MERGE_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_OVERSEER_HB_FLUSH_TS: dict[tuple[str, str], float] = {}
_SERVER_BASE_URL: str = ""
OVERSEER_HEARTBEAT_SEC = 15.0
OVERSEER_HB_DISK_FLUSH_SEC = 60.0
OVERSEER_ANOMALY_COOLDOWN_SEC = 180.0
OVERSEER_WARNING_COOLDOWN_SEC = 1800.0
OVERSEER_CRITICAL_COOLDOWN_SEC = 300.0
OVERSEER_ORCH_RETRY_GRACE_SEC = 45.0
OVERSEER_HANDOFF_GRACE_SEC = 60.0
OVERSEER_STALL_IDLE_SEC = 900.0
OVERSEER_PERIODIC_CHECK_SEC = 0.0
OVERSEER_TURN_TIMEOUT_SEC = 900.0
OVERSEER_SESSION_MAX_TURNS = 6
OVERSEER_SESSION_MAX_BYTES = 192 * 1024
OVERSEER_PR_MERGE_CACHE_TTL_SEC = 20.0

_MODELS_CACHE_LOCK = threading.Lock()
_MODELS_CACHE: tuple[float, tuple[Any, ...], dict[str, Any]] | None = None
MODELS_CACHE_TTL_SEC = 300.0

_ORCH_MODS_LOCK = threading.Lock()
_ORCH_MODS_CACHE: dict[str, tuple[tuple[tuple[str, int, int], ...] | None, dict[str, Any] | None]] = {}

SPEC_PR_BRANCH_RE = re.compile(r"^(v\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+)?)-spec$")
GITHUB_PR_VERSION_RE = re.compile(r"^(v\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+)?)-(?:spec|impl)$")
MODEL_OVERRIDE_HEADING_RE = re.compile(
    r"^#{2,3}\s+(?:Workflow\s+Model\s+Overrides|Agent\s+Model\s+Overrides|Model\s+Overrides|Model\s+Routing)\b",
    re.IGNORECASE,
)
VALID_THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
PIPELINE_ROLE_ALIASES: dict[str, str] = {
    "product manager": "product-manager",
    "product-manager": "product-manager",
    "pm": "product-manager",
    "pm cold review": "pm-cold-review",
    "pm-cold-review": "pm-cold-review",
    "software architect": "software-architect",
    "software-architect": "software-architect",
    "architect": "software-architect",
    "architect cold review": "architect-cold-review",
    "architect-cold-review": "architect-cold-review",
    "cold review": "architect-cold-review",
    "cold-review": "architect-cold-review",
    "cold reviewer": "architect-cold-review",
    "cold-reviewer": "architect-cold-review",
    "orchestrator": "orchestrator",
    "implementer": "implementer",
    "technical artist": "technical-artist",
    "technical-artist": "technical-artist",
    "character artist": "character-artist",
    "character-artist": "character-artist",
    "designer": "designer",
    "art reviewer": "art-reviewer",
    "art-reviewer": "art-reviewer",
    "art auditor": "art-auditor",
    "art-auditor": "art-auditor",
    "performance auditor": "performance-auditor",
    "performance-auditor": "performance-auditor",
    "perf auditor": "performance-auditor",
    "perf-auditor": "performance-auditor",
    "code reviewer": "code-reviewer",
    "code-reviewer": "code-reviewer",
    "overseer": "overseer",
    "pipeline overseer": "overseer",
    "pipeline-overseer": "overseer",
    "pipeline supervisor": "overseer",
    "pipeline-supervisor": "overseer",
    "overseer remediator": "overseer-remediator",
    "overseer-remediator": "overseer-remediator",
    "remediator": "overseer-remediator",
}
FALLBACK_ROLE_DEFAULTS: dict[str, dict[str, str]] = {
    "product-manager": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"},
    "pm-cold-review": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"},
    "software-architect": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"},
    "architect-cold-review": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"},
    "orchestrator": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"},
    "implementer": {"provider": "antigravity", "model": "gemini-4-hydrogen", "thinking": "high"},
    "technical-artist": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "high"},
    "character-artist": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"},
    "designer": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "high"},
    "art-reviewer": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"},
    "art-auditor": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"},
    "performance-auditor": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"},
    "code-reviewer": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"},
    "overseer": {"provider": "opencode-go", "model": "deepseek-v4.1-flash", "thinking": "low"},
    "overseer-remediator": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"},
}

DEFAULT_ORCH_REL_CANDIDATES: tuple[str, ...] = (
    "Saved/Logs/orchestrator",
    ".orchestrator",
    "logs/orchestrator",
    "tmp/orchestrator",
)

# Non-secret .env.local keys safe to inspect for optional build mirror / pipeline status
SAFE_ENV_KEYS = {
    "WIN_MIRROR_DIR",
    "USE_WIN_MIRROR",
    "UE_DDC_DIR",
    "PLAYTEST_CONFIG",
    "UE_PLAYTEST_CONFIG",
}

EXIT_FOOTER_RE = re.compile(
    r"^===\s*ORCHESTRATOR CHILD EXIT\s+code=(-?\d+)\s+utc=([^\s=]+)\s*===\s*$",
    re.M,
)
OUTPUT_TRUNCATED_RE = re.compile(
    r"Response was truncated:.*output token limit|reached its output token limit"
    r"|(?:stopReason|finish_reason|finishReason)\s*[=:\s\"']+(?:length|MAX_TOKENS|max_output_tokens)\b"
    r"|truncated\s+(?:due\s+to|at|by)\s+(?:MAX_TOKENS|max_output_tokens)\b",
    re.I,
)
EXECUTOR_ERROR_RE = re.compile(
    r"(?im)^\s*(?:⚠\s*)?agent executor error:|mediaresolve:\s*request inline media budget exceeded",
)
WIP_COMMIT_RE = re.compile(r"^WIP(?:\s*[:\-(\[]|\b)", re.I)
MERGE_BRANCH_SUBJECT_RE = re.compile(
    r"^Merge\s+(?:branch\s+|[^\s'\"]+\s+\()?['\"]?([^\s'\"()]+)['\"]?\)?(?:\s+into\s+|$)",
    re.I,
)
RUNTIME_LINE_RE = re.compile(
    r"^(?P<runtime>[^\s(]+)(?:\s*\((?P<meta>[^)]*)\))?"
)
TICK_LOG_RE = re.compile(
    r"^\[?([^\]\s]+)\]?\s+TICK\s+seq=(\d+)\s+active=(\d+)\s+(?:win_workers|win)=(\d+)"
    r"(?:\s+crash=(\d+))?\s+tick_ms=(\d+)(?:\s+win_probe_ok=(True|False))?"
)
TICKET_ID_RE = re.compile(r"^[A-Z]{2,10}-\d+[A-Z0-9-]*$")
VERSION_DIR_RE = re.compile(r"^v\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+)?$")


def _command_output(cmd: list[str], timeout: float = 4.0, *, env: dict[str, str] | None = None) -> str | None:
    """Distinguish empty Git stdout from a timeout, spawn error or failed exit."""
    try:
        run_env: dict[str, str] | None = env
        is_git = bool(cmd and os.path.basename(str(cmd[0])).lower() in ("git", "git.exe"))
        if is_git:
            run_env = dict(os.environ if run_env is None else run_env)
            run_env["GIT_OPTIONAL_LOCKS"] = "0"
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
            check=False,
            env=run_env,
        )
        # Non-Git callers historically consume diagnostic output even on failure.
        return proc.stdout if proc.returncode == 0 or not is_git else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def run_cmd(cmd: list[str], timeout: float = 4.0, *, env: dict[str, str] | None = None) -> str:
    return _command_output(cmd, timeout, env=env) or ""


def safe_read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None


def safe_read_tail(path: Path, max_lines: int = 120, max_bytes: int = 131072) -> str:
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            raw = f.read()
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        if len(lines) > max_lines:
            lines = lines[-max_lines:]
        return "\n".join(lines)
    except Exception:
        return ""


def safe_read_head(path: Path, max_bytes: int = 131072) -> tuple[str, bool]:
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            raw = f.read(max_bytes)
        text = raw.decode("utf-8", errors="replace")
        return text, size > max_bytes
    except Exception:
        return "", False


def parse_iso_utc(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        dt = datetime.datetime.strptime(ts.strip(), "%Y-%m-%dT%H:%M:%SZ")
        return dt.replace(tzinfo=datetime.timezone.utc).timestamp()
    except Exception:
        return None


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    if os.name == "posix":
        stat_p = Path(f"/proc/{pid}/stat")
        try:
            raw = stat_p.read_text(encoding="utf-8", errors="replace")
            state = raw.rsplit(") ", 1)[1].split()[0]
            if state in ("Z", "X"):
                return False
        except (OSError, IndexError):
            pass
    return True


def win_to_posix_path(raw: str) -> Path | None:
    if not raw:
        return None
    s = raw.strip().strip('"').strip("'")
    if not s:
        return None
    m = re.match(r"^([A-Za-z]):[/\\](.*)$", s)
    if m:
        drive = m.group(1).lower()
        rest = m.group(2).replace("\\", "/").lstrip("/")
        return Path(f"/mnt/{drive}/{rest}")
    return Path(s)


def resolve_orch_dir(project_dir: Path, explicit_rel: str | None = None) -> Path:
    """Locate the orchestrator runtime directory for a repository."""
    if explicit_rel:
        p = Path(explicit_rel)
        return p if p.is_absolute() else (project_dir / p)
    for rel in DEFAULT_ORCH_REL_CANDIDATES:
        cand = project_dir / rel
        if cand.is_dir():
            return cand
    return project_dir / DEFAULT_ORCH_REL_CANDIDATES[0]


def is_git_repo(path: Path) -> bool:
    return (path / ".git").exists()


def _is_linked_git_worktree(path: Path) -> bool:
    """Return True if `path` is a secondary git worktree (`.git` file pointing to `.git/worktrees/...`)."""
    dot_git = path / ".git"
    if not dot_git.is_file():
        return False
    try:
        txt = dot_git.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return False
    m = re.match(r"^gitdir:\s*(.+)$", txt, re.I)
    if not m:
        return False
    gdir = m.group(1).strip().replace("\\", "/")
    return "/worktrees/" in gdir or "/.git/worktrees/" in gdir


def looks_like_monitored_project(path: Path, explicit_orch_rel: str | None = None) -> bool:
    """Return True if a Git repo has project-profile.json, orchestrator logs, toolkit, or technical specs."""
    if not is_git_repo(path):
        return False
    if (path / "project-profile.json").is_file():
        return True
    if explicit_orch_rel and (path / explicit_orch_rel).is_dir():
        return True
    for rel in DEFAULT_ORCH_REL_CANDIDATES:
        if (path / rel).is_dir():
            return True
    if (path / "tools" / "orchestrator" / "watchdog.py").is_file():
        return True
    if (path / "docs" / "specs").is_dir() and any((path / "docs" / "specs").glob("*-technical-spec.md")):
        return True
    return False


def make_project_id(path: Path, existing_ids: set[str]) -> str:
    base = re.sub(r"[^a-zA-Z0-9._-]+", "-", path.name).strip("-") or "project"
    if base not in existing_ids:
        return base
    suffix = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:6]
    return f"{base}-{suffix}"


def detect_github_owner(explicit_owner: str | None = None) -> str | None:
    """Resolve GitHub owner from flag/env or authenticated `gh api user`."""
    if explicit_owner and explicit_owner.strip():
        return explicit_owner.strip()
    env_owner = os.environ.get("WORKFLOW_GITHUB_OWNER", "").strip()
    if env_owner:
        return env_owner

    global _GH_OWNER_CACHE
    now = time.time()
    with _GH_OWNER_LOCK:
        if _GH_OWNER_CACHE:
            ttl = 600.0 if _GH_OWNER_CACHE[1] else 15.0
            if (now - _GH_OWNER_CACHE[0]) < ttl:
                return _GH_OWNER_CACHE[1]

    gh_bin = shutil.which("gh")
    login: str | None = None
    if gh_bin:
        out = run_cmd([gh_bin, "api", "user", "--jq", ".login"], timeout=5.0).strip()
        if out and re.fullmatch(r"[A-Za-z0-9-]+", out):
            login = out
    with _GH_OWNER_LOCK:
        if login or not _GH_OWNER_CACHE or not _GH_OWNER_CACHE[1]:
            _GH_OWNER_CACHE = (now, login)
        else:
            return _GH_OWNER_CACHE[1]
    return login


def list_github_owner_repos(owner: str, force_refresh: bool = False) -> list[dict[str, Any]]:
    """List all non-archived GitHub repositories under `owner` via `gh repo list`."""
    if not owner:
        return []
    now = time.time()
    key = owner.lower()
    prev_repos: list[dict[str, Any]] | None = None
    with _GH_REPOS_LOCK:
        cached = _GH_REPOS_CACHE.get(key)
        if cached:
            prev_repos = list(cached[1])
            ttl = GH_REPOS_CACHE_TTL_SEC if cached[1] else 15.0
            if not force_refresh and (now - cached[0]) < ttl:
                return list(cached[1])

    gh_bin = shutil.which("gh")
    repos: list[dict[str, Any]] = []
    parsed_ok = False
    if gh_bin:
        raw = _command_output(
            [
                gh_bin,
                "repo",
                "list",
                owner,
                "--limit",
                "100",
                "--json",
                "name,nameWithOwner,url,isArchived,isPrivate,pushedAt",
            ],
            timeout=8.0,
        )
        if raw is not None and raw.strip():
            try:
                items = json.loads(raw)
                if isinstance(items, list):
                    parsed_ok = True
                    for item in items:
                        if not isinstance(item, dict) or item.get("isArchived"):
                            continue
                        name = str(item.get("name") or "").strip()
                        slug = str(item.get("nameWithOwner") or f"{owner}/{name}").strip()
                        if not name:
                            continue
                        repos.append({
                            "name": name,
                            "slug": slug,
                            "url": str(item.get("url") or f"https://github.com/{slug}"),
                            "is_private": bool(item.get("isPrivate")),
                            "pushed_at": str(item.get("pushedAt") or ""),
                        })
            except json.JSONDecodeError:
                pass

    if not parsed_ok and prev_repos:
        return prev_repos
    with _GH_REPOS_LOCK:
        _GH_REPOS_CACHE[key] = (now, repos)
    return list(repos)


def discover_projects(
    explicit_projects: list[Path],
    scan_roots: list[Path],
    explicit_orch_rel: str | None = None,
    github_owner: str | None = None,
) -> list[dict[str, Any]]:
    """Build the deduplicated registry of projects from local checkouts and GitHub owner repos."""
    seen_paths: set[Path] = set()
    ordered_paths: list[Path] = []
    local_by_slug: dict[str, Path] = {}
    local_by_name: dict[str, Path] = {}

    def index_local_repo(p: Path) -> None:
        resolved = p.resolve()
        if not is_git_repo(resolved):
            return
        local_by_name.setdefault(resolved.name.lower(), resolved)
        slug = _parse_github_slug(resolved)
        if slug:
            local_by_slug[slug.lower()] = resolved

    def add_path(p: Path) -> None:
        resolved = p.resolve()
        if resolved not in seen_paths and resolved.is_dir():
            seen_paths.add(resolved)
            ordered_paths.append(resolved)

    for p in explicit_projects:
        add_path(p)
        index_local_repo(p)

    for root in scan_roots:
        r = root.resolve()
        if not r.is_dir():
            continue
        index_local_repo(r)
        if looks_like_monitored_project(r, explicit_orch_rel):
            add_path(r)
        try:
            children = sorted(r.iterdir(), key=lambda x: x.name.lower())
        except OSError:
            continue
        for child in children:
            if not child.is_dir() or child.name.startswith("."):
                continue
            if _is_linked_git_worktree(child):
                continue
            index_local_repo(child)
            if looks_like_monitored_project(child, explicit_orch_rel):
                add_path(child)

    gh_repos = list_github_owner_repos(github_owner) if github_owner else []
    gh_by_slug = {r["slug"].lower(): r for r in gh_repos}

    # Include local clones of any repo owned by `github_owner` even if not yet initialized with orchestrator logs
    for r in gh_repos:
        matched = local_by_slug.get(r["slug"].lower()) or local_by_name.get(r["name"].lower())
        if matched:
            add_path(matched)

    # Fallback: if nothing found locally or on GitHub, include current working directory
    if not ordered_paths and not gh_repos:
        cwd = Path.cwd().resolve()
        top = run_cmd(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], timeout=2.0).strip()
        if top:
            add_path(Path(top))
        else:
            add_path(cwd)

    projects: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    included_slugs: set[str] = set()

    for p in ordered_paths:
        pid = make_project_id(p, used_ids)
        used_ids.add(pid)
        orch_dir = resolve_orch_dir(p, explicit_orch_rel)
        status_json = safe_read_json(orch_dir / "status.json") or {}
        wd_health = evaluate_watchdog_health(orch_dir, status_json, time.time())
        active_count = int(status_json.get("active_count") or 0) if wd_health["healthy"] else 0
        if active_count == 0 and (orch_dir / "active").is_dir():
            active_count = sum(
                1 for f in (orch_dir / "active").glob("*.json") if not f.name.endswith(".exit.json")
            )
        slug = _parse_github_slug(p)
        if slug:
            included_slugs.add(slug.lower())
        gh_info = gh_by_slug.get((slug or "").lower())
        projects.append({
            "id": pid,
            "name": p.name,
            "display_name": slug or p.name,
            "path": str(p),
            "orch_dir": str(orch_dir),
            "github_slug": slug or "",
            "github_url": (gh_info or {}).get("url") or (f"https://github.com/{slug}" if slug else ""),
            "local_cloned": True,
            "watchdog_healthy": wd_health["healthy"],
            "watchdog_state": wd_health["state"],
            "active_count": active_count,
            "has_toolkit": (p / "tools" / "orchestrator" / "dispatch.py").is_file(),
            "pushed_at": (gh_info or {}).get("pushed_at", ""),
        })

    # Add GitHub-only repos under `github_owner` that aren't cloned locally yet
    for r in gh_repos:
        if r["slug"].lower() in included_slugs:
            continue
        pid = re.sub(r"[^a-zA-Z0-9._-]+", "-", r["name"]).strip("-") or "repo"
        if pid in used_ids:
            pid = f"{pid}-gh"
        used_ids.add(pid)
        projects.append({
            "id": pid,
            "name": r["name"],
            "display_name": r["slug"],
            "path": "",
            "orch_dir": "",
            "github_slug": r["slug"],
            "github_url": r["url"],
            "local_cloned": False,
            "watchdog_healthy": False,
            "watchdog_state": "REMOTE",
            "active_count": 0,
            "has_toolkit": False,
            "pushed_at": r.get("pushed_at", ""),
        })

    # Prefer active / toolkit / local projects first, then alphabetical
    if not explicit_projects and len(projects) > 1:
        projects.sort(
            key=lambda item: (
                not item["watchdog_healthy"],
                -item["active_count"],
                not item["has_toolkit"],
                not item["local_cloned"],
                item["name"].lower(),
            )
        )

    return projects


def load_orchestrator_modules(project_dir: Path) -> dict[str, Any] | None:
    """Load orchestrator/{common,build_ticket_brief,dispatch}.py in isolation.

    Uses a repository's ``tools/orchestrator/`` override if present, or the monitor's
    bundled ``orchestrator/`` engine for repositories with ``project-profile.json``.
    Returns ``None`` for bare log-only repositories.
    """
    local_override = project_dir / "tools" / "orchestrator"
    use_override = (
        (local_override / "common.py").is_file()
        and (local_override / "build_ticket_brief.py").is_file()
        and (local_override / "dispatch.py").is_file()
    )
    if use_override:
        orch_tools = local_override
    elif agent_registry.has_project_profile(project_dir):
        orch_tools = BUNDLED_ORCHESTRATOR_DIR
    else:
        return None
    key = str(orch_tools.resolve())
    required = ("common.py", "build_ticket_brief.py", "dispatch.py") + tuple(
        name for name in ("watchdog.py", "run_history.py") if (orch_tools / name).is_file()
    )
    sig_items: list[tuple[str, int, int]] = []
    for name in required:
        try:
            st = (orch_tools / name).stat()
        except OSError:
            sig_items = []
            break
        sig_items.append((name, st.st_mtime_ns, st.st_size))
    sig: tuple[tuple[str, int, int], ...] | None = tuple(sig_items) if len(sig_items) == len(required) else None

    with _ORCH_MODS_LOCK:
        cached = _ORCH_MODS_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1]

        if sig is None:
            _ORCH_MODS_CACHE[key] = (None, None)
            return None

        # Temporarily prepend orch_tools so intra-toolkit imports resolve for this project
        orch_str = str(orch_tools)
        saved_sys_path = list(sys.path)
        saved_modules = {m: sys.modules.get(m) for m in ("common", "build_ticket_brief", "dispatch", "watchdog", "run_history")}
        try:
            for m in list(saved_modules):
                sys.modules.pop(m, None)
            sys.path.insert(0, orch_str)

            loaded: dict[str, Any] = {}
            for mod_name in ("common", "build_ticket_brief", "dispatch"):
                spec = importlib.util.spec_from_file_location(mod_name, orch_tools / f"{mod_name}.py")
                if spec is None or spec.loader is None:
                    raise ImportError(f"Cannot load {mod_name}")
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                spec.loader.exec_module(mod)
                loaded[mod_name] = mod

            result = {
                "common": loaded["common"],
                "brief": loaded["build_ticket_brief"],
                "dispatch": loaded["dispatch"],
            }
            _ORCH_MODS_CACHE[key] = (sig, result)
            return result
        except Exception:
            _ORCH_MODS_CACHE[key] = (sig, None)
            return None
        finally:
            sys.path[:] = saved_sys_path
            for m, prev in saved_modules.items():
                if prev is None:
                    sys.modules.pop(m, None)
                else:
                    sys.modules[m] = prev


def inspect_pipeline_config(project_dir: Path, active_metas: list[dict[str, Any]]) -> dict[str, Any]:
    """Inspect optional build mirror, DDC, and project pipeline capabilities from project-profile.json & zunsxl/agents."""
    prof = get_project_profile(project_dir)
    build_cfg = prof.get("build") or {}
    proj_meta = prof.get("project") or {}

    allowed_env_keys = set(SAFE_ENV_KEYS)
    for kname in ("mirror_dir_env_key", "mirror_enable_env_key", "ddc_dir_env_key", "playtest_config_env_key"):
        kv = str(build_cfg.get(kname) or "").strip()
        if kv:
            allowed_env_keys.add(kv)

    env_vals: dict[str, str] = {}
    env_path = project_dir / ".env.local"
    if env_path.is_file():
        try:
            for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k in allowed_env_keys:
                    env_vals[k] = v.strip().strip('"').strip("'")
        except OSError:
            pass

    mirror_env_key = str(build_cfg.get("mirror_dir_env_key") or "").strip()
    mirror_enable_key = str(build_cfg.get("mirror_enable_env_key") or "").strip()
    ddc_env_key = str(build_cfg.get("ddc_dir_env_key") or "").strip()
    pt_env_key = str(build_cfg.get("playtest_config_env_key") or "").strip()

    mirror_raw = (
        (env_vals.get(mirror_env_key) if mirror_env_key else "")
        or env_vals.get("WIN_MIRROR_DIR")
        or ""
    )
    if not mirror_raw:
        for m in active_metas:
            if m.get("mirror_dir"):
                mirror_raw = str(m["mirror_dir"])
                break

    ddc_raw = (env_vals.get(ddc_env_key) if ddc_env_key else "") or env_vals.get("UE_DDC_DIR") or ""
    use_mirror = (
        (env_vals.get(mirror_enable_key) if mirror_enable_key else "")
        or env_vals.get("USE_WIN_MIRROR")
        or ""
    ) in ("1", "true", "True", "yes")
    playtest_config = (
        (env_vals.get(pt_env_key) if pt_env_key else "")
        or env_vals.get("UE_PLAYTEST_CONFIG")
        or env_vals.get("PLAYTEST_CONFIG")
        or ""
    )

    mirror_posix = win_to_posix_path(mirror_raw)
    ddc_posix = win_to_posix_path(ddc_raw)

    mirror_exists = bool(mirror_posix and mirror_posix.is_dir())
    warm_intermediate = bool(mirror_posix and (mirror_posix / "Intermediate").is_dir())
    warm_cooked = bool(mirror_posix and (mirror_posix / "Saved" / "Cooked").is_dir())
    warm_ddc = bool(
        (ddc_posix and ddc_posix.is_dir())
        or (mirror_posix and (mirror_posix / "DerivedDataCache").is_dir())
    )

    proj_glob = str(build_cfg.get("project_file_glob") or "*.uproject").strip()
    has_uproject = bool(proj_glob and any(project_dir.glob(proj_glob)))
    qg_rel = str(build_cfg.get("quality_gates_script") or "quality-gates/run_gates.py").strip()
    has_quality_gates = bool(qg_rel and (project_dir / qg_rel).is_file())
    has_art_review = _project_role_available(project_dir, "art-reviewer")
    has_design_review = _project_role_available(project_dir, "designer")
    has_code_review = _project_role_available(project_dir, "code-reviewer")
    has_art_auditor = _project_role_available(project_dir, "art-auditor")
    has_perf_auditor = _project_role_available(project_dir, "performance-auditor")
    perf_rel = str(build_cfg.get("perf_profile_script") or "tools/perf/run_perf_profile.py").strip()
    has_perf_harness = bool(perf_rel and (project_dir / perf_rel).is_file())
    engine_import_rel = str(build_cfg.get("engine_import_script") or "tools/ue_import/run_ue_steps.py").strip()
    playtest_rel = str(build_cfg.get("playtest_script") or "tests/playtest/run_playtests.py").strip()
    mirror_script_rel = str(build_cfg.get("mirror_sync_script") or "").strip()
    has_mirror_script = bool(
        (mirror_script_rel and (project_dir / mirror_script_rel).is_file())
        or (project_dir / "tools" / "sync_win_mirror.sh").is_file()
        or (project_dir / "tools" / "orchestrator" / "sync_win_mirror.sh").is_file()
    )

    docs_dir = project_dir / "docs"
    audit_reports: list[str] = []
    if docs_dir.is_dir():
        for pat in ("perf_audit_findings_*.md", "art_audit_findings_*.md"):
            for fp in sorted(docs_dir.glob(pat), reverse=True)[:4]:
                audit_reports.append(fp.name)

    pipe_script = _resolve_pipeline_script(project_dir)
    if (project_dir / "tools" / "orchestrator" / "watchdog.py").is_file():
        wd_script: Path | None = project_dir / "tools" / "orchestrator" / "watchdog.py"
    elif agent_registry.has_project_profile(project_dir) and (BUNDLED_ORCHESTRATOR_DIR / "watchdog.py").is_file():
        wd_script = BUNDLED_ORCHESTRATOR_DIR / "watchdog.py"
    else:
        wd_script = None
    reg = get_agents_registry()

    return {
        "orchestrator_toolkit": bool(wd_script and wd_script.is_file()),
        "has_pipeline_runner": bool(pipe_script and pipe_script.is_file()),
        "project_profile_loaded": bool(prof.get("_loaded")),
        "project_engine": str(proj_meta.get("engine") or ""),
        "agents_source": str(reg.get("source") or "fallback"),
        "has_uproject": has_uproject,
        "has_quality_gates": has_quality_gates,
        "has_art_review": has_art_review,
        "has_design_review": has_design_review,
        "has_code_review": has_code_review,
        "has_art_auditor": has_art_auditor,
        "has_perf_auditor": has_perf_auditor,
        "has_perf_harness": has_perf_harness,
        "audit_reports": audit_reports,
        "ue_step_chaining": bool(engine_import_rel and (project_dir / engine_import_rel).is_file()),
        "mirror_script": has_mirror_script,
        "mirror_configured": bool(mirror_raw),
        "mirror_enabled": use_mirror,
        "mirror_dir": mirror_raw,
        "mirror_exists": mirror_exists,
        "warm_intermediate": warm_intermediate,
        "warm_cooked": warm_cooked,
        "warm_ddc": warm_ddc,
        "ddc_dir": ddc_raw,
        "playtest_config": playtest_config or ("Development" if has_uproject else ""),
        "batch_playtest": bool(playtest_rel and (project_dir / playtest_rel).is_file()),
    }


def _collect_audit_fs_metadata(project_dir: Path, orch_dir: Path | None) -> dict[str, Any]:
    """Cached filesystem/git probe for audit pipeline metadata (avoids per-poll git & rglob overhead)."""
    prof = get_project_profile(project_dir)
    perf_rel = str((prof.get("build") or {}).get("perf_profile_script") or "tools/perf/run_perf_profile.py").strip()
    has_perf_auditor = _project_role_available(project_dir, "performance-auditor")
    has_art_auditor = _project_role_available(project_dir, "art-auditor")
    has_perf_harness = bool(perf_rel and (project_dir / perf_rel).is_file())

    # Check if perf-audit pipeline exists on a sibling branch when not yet merged into active branch
    perf_branch_hint = ""
    if not (has_perf_auditor and has_perf_harness) and is_git_repo(project_dir):
        br_out = run_cmd(["git", "-C", str(project_dir), "branch", "--list", "*perf-audit*"])
        if br_out.strip():
            perf_branch_hint = br_out.strip().splitlines()[0].lstrip("*+ ").strip()

    reports: list[dict[str, Any]] = []
    docs_dir = project_dir / "docs"
    if docs_dir.is_dir():
        for kind, pat in (("perf", "perf_audit_findings_*.md"), ("art", "art_audit_findings_*.md")):
            for fp in sorted(docs_dir.glob(pat), key=lambda p: p.stat().st_mtime, reverse=True)[:8]:
                try:
                    st = fp.stat()
                    reports.append({
                        "name": fp.name,
                        "rel_path": f"docs/{fp.name}",
                        "kind": kind,
                        "size_kb": round(st.st_size / 1024.0, 1),
                        "mtime_utc": datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                    })
                except OSError:
                    continue

    latest_profile: dict[str, Any] | None = None
    perf_dir = project_dir / "Saved" / "Perf"
    if perf_dir.is_dir():
        candidates = sorted(perf_dir.rglob("profile-summary.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for cand in candidates[:1]:
            parsed = safe_read_json(cand)
            if isinstance(parsed, dict):
                latest_profile = {
                    "version": parsed.get("version", ""),
                    "git_sha": str(parsed.get("git_sha", ""))[:10],
                    "timestamp_utc": parsed.get("timestamp_utc", ""),
                    "telemetry": parsed.get("telemetry") or {},
                    "tech_debt": parsed.get("tech_debt") or {},
                }

    recent_runs: list[dict[str, Any]] = []
    audits_log_dir = (orch_dir / "audits") if orch_dir else (project_dir / "Saved" / "Logs" / "orchestrator" / "audits")
    if audits_log_dir.is_dir():
        for lf in sorted(audits_log_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)[:8]:
            try:
                st = lf.stat()
                tail = lf.read_text(encoding="utf-8", errors="replace")[-600:].strip()
                status = "completed" if "AUDIT RUN EXIT code=0" in tail else ("failed" if "AUDIT RUN EXIT code=" in tail else "running")
                recent_runs.append({
                    "name": lf.name,
                    "status": status,
                    "mtime_utc": datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                    "tail": tail.splitlines()[-1] if tail else "",
                })
            except OSError:
                continue

    return {
        "has_perf_auditor": has_perf_auditor,
        "has_art_auditor": has_art_auditor,
        "has_perf_harness": has_perf_harness,
        "perf_branch_hint": perf_branch_hint,
        "reports": reports,
        "latest_profile": latest_profile,
        "recent_runs": recent_runs,
    }


def collect_audit_pipeline_state(
    project_dir: Path,
    orch_dir: Path | None,
    nodes: list[dict[str, Any]],
) -> dict[str, Any]:
    """Collect state for the separate Optimization & Audit pipeline (PROC-006)."""
    p_res = project_dir.resolve()
    o_res = orch_dir.resolve() if orch_dir else None
    fs_meta = _snapshot_future(
        ("audit-state", p_res, o_res),
        lambda: _collect_audit_fs_metadata(project_dir, orch_dir),
        AUDIT_STATE_CACHE_TTL_SEC,
    ).result()

    medium_debt: list[dict[str, Any]] = []
    total_med = 0
    for n in nodes:
        sd = n.get("stage_details") or {}
        ad = n.get("architect_details") or {}
        gates = list(sd.get("gates") or []) + list(ad.get("gates") or [])
        for g in gates:
            f = g.get("findings") or {}
            med = int(f.get("medium", 0) or 0)
            low = int(f.get("low", 0) or 0)
            if med > 0 or low > 0:
                total_med += med
                medium_debt.append({
                    "ticket_id": n.get("id", ""),
                    "gate_key": g.get("key", ""),
                    "gate_name": g.get("name", ""),
                    "decision": g.get("decision", ""),
                    "medium": med,
                    "low": low,
                })
    medium_debt.sort(key=lambda x: (-x["medium"], x["ticket_id"], x["gate_key"]))

    return {
        **fs_meta,
        "medium_debt": medium_debt,
        "total_medium_debt": total_med,
    }


EPHEMERAL_PI_ENV_KEYS = (
    "PI_SESSION_FILE",
    "PI_SESSION_ID",
    "PI_PROVIDER",
    "PI_MODEL",
    "PI_REASONING_LEVEL",
    "PI_CODING_AGENT",
    "AI_AGENT",
)


def _clean_pi_child_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Strip ephemeral pi-profile launch state so dispatched workers resolve the real ~/.pi/agent dir."""
    env = dict(os.environ if base_env is None else base_env)
    agent_dir = env.get("PI_CODING_AGENT_DIR", "")
    if ".pi-profile-switch/instances/" in agent_dir.replace("\\", "/"):
        env.pop("PI_CODING_AGENT_DIR", None)
    for key in EPHEMERAL_PI_ENV_KEYS:
        env.pop(key, None)
    path_val = env.get("PATH")
    if path_val and ".pi-profile-switch/instances/" in path_val.replace("\\", "/"):
        cleaned_parts = [
            part for part in path_val.split(os.pathsep)
            if ".pi-profile-switch/instances/" not in part.replace("\\", "/")
        ]
        env["PATH"] = os.pathsep.join(cleaned_parts)
    return env


def start_audit_run(project_dir: Path, orch_dir: Path | None, kind: str) -> tuple[HTTPStatus, dict[str, Any]]:
    """Launch a standalone Optimization / Audit pipeline run detached from feature milestones (PROC-006)."""
    if kind not in ("perf-profile", "perf-audit", "art-audit"):
        return HTTPStatus.BAD_REQUEST, {"error": f"Unknown audit kind: {kind}"}
    audit_key = (str(project_dir.resolve()), kind)
    with _AUDIT_LOCK:
        active = _AUDIT_ACTIVE.get(audit_key)
        if active:
            apid = active.get("pid")
            if isinstance(apid, int) and apid > 0 and pid_alive(apid):
                return HTTPStatus.CONFLICT, {"error": f"Audit run '{kind}' is already active (pid {apid})."}
            _AUDIT_ACTIVE.pop(audit_key, None)

    audits_dir = (orch_dir / "audits") if orch_dir else (project_dir / "Saved" / "Logs" / "orchestrator" / "audits")
    audits_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
    log_path = audits_dir / f"{kind}-{ts}.log"

    role_defaults = get_role_defaults(project_dir)
    prof = get_project_profile(project_dir)
    rendered_dir = (orch_dir or (project_dir / "Saved" / "Logs" / "orchestrator")) / "rendered-agents"
    if kind == "perf-profile":
        perf_rel = str((prof.get("build") or {}).get("perf_profile_script") or "tools/perf/run_perf_profile.py").strip()
        script = project_dir / perf_rel
        if not script.is_file():
            return HTTPStatus.BAD_REQUEST, {"error": f"{perf_rel} not found on active branch."}
        py = str(project_dir / ".venv" / "bin" / "python") if (project_dir / ".venv" / "bin" / "python").is_file() else sys.executable
        cmd = [py, str(script), "--markdown"]
    elif kind == "perf-audit":
        if not _project_role_available(project_dir, "performance-auditor"):
            return HTTPStatus.BAD_REQUEST, {"error": "performance-auditor profile not enabled or available for this project."}
        if not shutil.which("pi-profile"):
            return HTTPStatus.BAD_REQUEST, {"error": "pi-profile CLI not found in PATH."}
        rendered_doc = agent_registry.write_rendered_role_profile(
            "performance-auditor", project_dir, rendered_dir, agents_dir=_ACTIVE_AGENTS_DIR, scan_roots=_ACTIVE_SCAN_ROOTS or None
        )
        doc_ref = str(rendered_doc) if rendered_doc else "agents/performance-auditor.md"
        rcfg = role_defaults.get("performance-auditor") or FALLBACK_ROLE_DEFAULTS["performance-auditor"]
        cmd = [
            "pi-profile", "performance-auditor", "--", "-p",
            "--provider", str(rcfg.get("provider") or "antigravity"),
            "--model", str(rcfg.get("model") or "gemini-4-neon"),
            "--thinking", str(rcfg.get("thinking") or "high"),
            "--no-session", "--no-skills", "--no-prompt-templates", "--no-themes",
            "--exclude-tools", "subagent,openwiki_*", "--approve", "--",
            f"Run Mode A read-only performance & MEDIUM tech-debt audit per {doc_ref} and open a PR with docs/perf_audit_findings_vX.Y.Z.md.",
        ]
    else:
        if not _project_role_available(project_dir, "art-auditor"):
            return HTTPStatus.BAD_REQUEST, {"error": "art-auditor profile not enabled or available for this project."}
        if not shutil.which("pi-profile"):
            return HTTPStatus.BAD_REQUEST, {"error": "pi-profile CLI not found in PATH."}
        rendered_doc = agent_registry.write_rendered_role_profile(
            "art-auditor", project_dir, rendered_dir, agents_dir=_ACTIVE_AGENTS_DIR, scan_roots=_ACTIVE_SCAN_ROOTS or None
        )
        doc_ref = str(rendered_doc) if rendered_doc else "agents/art-auditor.md"
        rcfg = role_defaults.get("art-auditor") or FALLBACK_ROLE_DEFAULTS["art-auditor"]
        cmd = [
            "pi-profile", "art-auditor", "--", "-p",
            "--provider", str(rcfg.get("provider") or "antigravity"),
            "--model", str(rcfg.get("model") or "gemini-4-neon"),
            "--thinking", str(rcfg.get("thinking") or "high"),
            "--no-session", "--no-skills", "--no-prompt-templates", "--no-themes",
            "--exclude-tools", "subagent,openwiki_*", "--approve", "--",
            f"Run read-only art & rendering pipeline audit per {doc_ref} and open a PR with docs/art_audit_findings_vX.Y.Z.md.",
        ]

    wrapper = (
        f"cd {shlex.quote(str(project_dir))} && "
        + " ".join(shlex.quote(c) for c in cmd)
        + "; rc=$?; echo \"=== AUDIT RUN EXIT code=$rc utc=$(date -u +%Y-%m-%dT%H:%M:%SZ) ===\"; exit $rc"
    )
    with log_path.open("w", encoding="utf-8") as lf:
        lf.write(f"=== AUDIT RUN START kind={kind} utc={ts}Z ===\n")
        proc = subprocess.Popen(
            ["bash", "-lc", wrapper],
            cwd=str(project_dir),
            stdin=subprocess.DEVNULL,
            stdout=lf,
            stderr=subprocess.STDOUT,
            env=_clean_pi_child_env(),
            start_new_session=True,
        )

    with _AUDIT_LOCK:
        _AUDIT_ACTIVE[audit_key] = {"pid": proc.pid, "started_ts": time.time(), "log": log_path.name}
    _invalidate_project_cache(project_dir=project_dir, orch_dir=orch_dir)

    def _reap_audit() -> None:
        try:
            proc.wait(timeout=AUDIT_RUN_TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            _terminate_pgid_or_pid(proc.pid, proc.pid)
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            try:
                with log_path.open("a", encoding="utf-8") as lf_err:
                    lf_err.write(f"\n=== AUDIT RUN EXIT code=-15 reason=timeout utc={datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} ===\n")
            except OSError:
                pass
        except Exception:
            pass
        finally:
            with _AUDIT_LOCK:
                if (_AUDIT_ACTIVE.get(audit_key) or {}).get("pid") == proc.pid:
                    _AUDIT_ACTIVE.pop(audit_key, None)
            _invalidate_project_cache(project_dir=project_dir, orch_dir=orch_dir)

    threading.Thread(target=_reap_audit, daemon=True).start()
    return HTTPStatus.OK, {"ok": True, "kind": kind, "pid": proc.pid, "log": log_path.name}


def get_worktrees(project_dir: Path) -> list[dict[str, str]]:
    if not is_git_repo(project_dir):
        return []
    out = run_cmd(["git", "-C", str(project_dir), "worktree", "list", "--porcelain"])
    worktrees: list[dict[str, str]] = []
    cur: dict[str, str] = {}
    for line in out.splitlines():
        if not line.strip():
            if cur:
                worktrees.append(cur)
                cur = {}
            continue
        if line.startswith("worktree "):
            cur["path"] = line[len("worktree "):].strip()
        elif line.startswith("HEAD "):
            cur["head"] = line[len("HEAD "):].strip()
        elif line.startswith("branch "):
            ref = line[len("branch "):].strip()
            cur["branch"] = ref.removeprefix("refs/heads/")
        elif line == "detached":
            cur["branch"] = "(detached)"
    if cur:
        worktrees.append(cur)
    return worktrees


def detect_versions(
    project_dir: Path,
    orch_dir: Path,
    worktrees: list[dict[str, str]],
    extra_versions: list[str] | None = None,
) -> list[str]:
    versions: set[str] = set()
    if extra_versions:
        for v in extra_versions:
            if VERSION_DIR_RE.match(v):
                versions.add(v)
    if orch_dir.is_dir():
        for entry in orch_dir.iterdir():
            if entry.is_dir() and VERSION_DIR_RE.match(entry.name):
                versions.add(entry.name)
    for wt in worktrees:
        ver = _extract_version_from_text(wt.get("branch", ""))
        if ver:
            versions.add(ver)
    specs_dir = project_dir / "docs" / "specs"
    if specs_dir.is_dir():
        for f in specs_dir.glob("v*-technical-spec.md"):
            m = re.match(r"^(v\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+)?)-technical-spec\.md$", f.name)
            if m:
                versions.add(m.group(1))
        for f in specs_dir.glob("v*.md"):
            if f.name.endswith("-technical-spec.md"):
                continue
            m = re.match(r"^(v\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+)?)\.md$", f.name)
            if m:
                versions.add(m.group(1))

    def ver_key(v: str) -> tuple[int, ...]:
        nums = re.findall(r"\d+", v)
        return tuple(int(x) for x in nums) if nums else (0,)

    return sorted(versions, key=ver_key, reverse=True)


def parse_spec_model_overrides(spec_text: str) -> dict[str, dict[str, str]]:
    """Parse optional `## Workflow Model Overrides` table from a product spec."""
    if not spec_text:
        return {}

    overrides: dict[str, dict[str, str]] = {}
    in_section = False
    header_cols: list[str] | None = None

    for raw_line in spec_text.splitlines():
        stripped = raw_line.strip()
        if MODEL_OVERRIDE_HEADING_RE.match(stripped):
            in_section = True
            header_cols = None
            continue
        if in_section and re.match(r"^#{1,3}\s+", stripped):
            in_section = False
            header_cols = None
            continue
        if not in_section or not stripped.startswith("|"):
            continue

        cells = [re.sub(r"\s+", " ", c.strip().strip("`*_")).strip() for c in stripped.strip("|").split("|")]
        if not cells or all(re.fullmatch(r":?-+:?", c or "-") for c in cells):
            continue

        lower_cells = [c.lower() for c in cells]
        if header_cols is None and "role" in lower_cells:
            header_cols = lower_cells
            continue

        if header_cols:
            col_map = {header_cols[i]: (cells[i] if i < len(cells) else "") for i in range(len(header_cols))}
            raw_role = col_map.get("role", "")
            provider = col_map.get("provider", "")
            model = col_map.get("model", "")
            thinking = col_map.get("thinking", "") or col_map.get("thinking level", "")
        else:
            raw_role = cells[0] if len(cells) > 0 else ""
            provider = cells[1] if len(cells) > 1 else ""
            model = cells[2] if len(cells) > 2 else ""
            thinking = cells[3] if len(cells) > 3 else ""

        role_key = PIPELINE_ROLE_ALIASES.get(raw_role.lower())
        if not role_key:
            continue

        def _norm(val: str) -> str:
            v = val.strip()
            return "" if (not v or v.lower() in ("default", "none", "-", "—", "n/a")) else v

        entry: dict[str, str] = {}
        p_val = _norm(provider)
        m_val = _norm(model)
        t_val = _norm(thinking).lower()
        if p_val:
            entry["provider"] = p_val
        if m_val:
            entry["model"] = m_val
        if t_val in VALID_THINKING_LEVELS:
            entry["thinking"] = t_val
        if entry:
            overrides[role_key] = entry

    return overrides


def default_models_config_path() -> Path:
    """Path where user-configured Default Models are persisted across restarts."""
    explicit = os.environ.get("WORKFLOW_DEFAULT_MODELS_FILE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "agent-workflow-monitor" / "default-models.json"


def load_user_default_models() -> dict[str, dict[str, str]]:
    """Load persisted user default model selections (provider/model/thinking per role)."""
    path = default_models_config_path()
    data = safe_read_json(path)
    if not isinstance(data, dict):
        return {}
    raw_roles = data.get("roles", data)
    if not isinstance(raw_roles, dict):
        return {}
    result: dict[str, dict[str, str]] = {}
    for k, v in raw_roles.items():
        if not isinstance(v, dict):
            continue
        rk = PIPELINE_ROLE_ALIASES.get(str(k).strip().lower())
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
        if think and think in VALID_THINKING_LEVELS:
            entry["thinking"] = think
        if entry:
            result[rk] = entry
    return result


def save_user_default_models(
    roles_updates: dict[str, Any] | None = None,
    *,
    reset: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Persist or reset user Default Models in ~/.config/agent-workflow-monitor/default-models.json."""
    path = default_models_config_path()
    if reset:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to reset defaults: {exc}"}
        with _CACHE_LOCK:
            _CACHE.clear()
        return HTTPStatus.OK, {
            "ok": True,
            "reset": True,
            "path": str(path),
            "saved_defaults": {},
            "updated_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    if not isinstance(roles_updates, dict):
        return HTTPStatus.BAD_REQUEST, {"error": "Expected 'roles' object mapping role keys to {provider, model, thinking}."}

    existing = load_user_default_models()
    merged: dict[str, dict[str, str]] = {rk: dict(cfg) for rk, cfg in existing.items()}

    for raw_role, cfg in roles_updates.items():
        rk = PIPELINE_ROLE_ALIASES.get(str(raw_role).strip().lower())
        if not rk:
            continue
        if cfg is None:
            merged.pop(rk, None)
            continue
        if not isinstance(cfg, dict):
            continue
        cur = dict(merged.get(rk) or FALLBACK_ROLE_DEFAULTS.get(rk) or {})
        prov = str(cfg.get("provider") or "").strip()
        mod = str(cfg.get("model") or "").strip()
        think = str(cfg.get("thinking") or "").strip().lower()
        if prov:
            cur["provider"] = prov
        if mod:
            cur["model"] = mod
        if think:
            if think not in VALID_THINKING_LEVELS:
                return HTTPStatus.BAD_REQUEST, {"error": f"Invalid thinking level '{think}' for {rk}."}
            cur["thinking"] = think
        if cur.get("provider") and cur.get("model") and cur.get("thinking"):
            merged[rk] = {
                "provider": cur["provider"],
                "model": cur["model"],
                "thinking": cur["thinking"],
            }

    updated_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "updated_utc": updated_utc,
        "roles": merged,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to write default models: {exc}"}

    with _CACHE_LOCK:
        _CACHE.clear()

    return HTTPStatus.OK, {
        "ok": True,
        "reset": False,
        "path": str(path),
        "saved_defaults": merged,
        "updated_utc": updated_utc,
    }


def get_builtin_role_defaults(project_dir: Path) -> dict[str, dict[str, str]]:
    """Resolve built-in repo/toolkit role defaults before applying saved user defaults."""
    defaults = {k: dict(v) for k, v in FALLBACK_ROLE_DEFAULTS.items()}
    mods = load_orchestrator_modules(project_dir)
    if mods and hasattr(mods["common"], "ROLE_ROUTES"):
        for rk, route in mods["common"].ROLE_ROUTES.items():
            defaults[rk] = {
                "provider": getattr(route, "pi_provider", "antigravity"),
                "model": getattr(route, "pi_model", "gemini-4-neon"),
                "thinking": getattr(route, "pi_thinking", "high"),
            }
    profiles_dir = project_dir / ".pi" / "profiles"
    if profiles_dir.is_dir():
        for rk in list(defaults.keys()):
            pf = profiles_dir / f"{rk}.json"
            if not pf.is_file():
                continue
            data = safe_read_json(pf)
            if isinstance(data, dict):
                if data.get("defaultProvider"):
                    defaults[rk]["provider"] = str(data["defaultProvider"])
                if data.get("defaultModel"):
                    defaults[rk]["model"] = str(data["defaultModel"])
                if data.get("defaultThinkingLevel"):
                    defaults[rk]["thinking"] = str(data["defaultThinkingLevel"])
    return defaults


def get_role_defaults(project_dir: Path) -> dict[str, dict[str, str]]:
    """Resolve effective role defaults (saved user defaults > repo/.pi/profiles > fallbacks)."""
    defaults = get_builtin_role_defaults(project_dir)
    user_saved = load_user_default_models()
    for rk, cfg in user_saved.items():
        base = dict(defaults.get(rk) or FALLBACK_ROLE_DEFAULTS.get(rk) or {})
        base.update(cfg)
        defaults[rk] = base
    return defaults


def _format_window_label(seconds: int | None) -> str:
    if not seconds or seconds <= 0:
        return ""
    if seconds % 86400 == 0:
        return f"{seconds // 86400}d"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    return f"{max(1, seconds // 60)}m"


def _fetch_codex_quota_bars() -> list[dict[str, Any]]:
    """Fetch live OpenAI Codex quota usage via local OAuth token (never exposes secrets)."""
    auth_path = Path.home() / ".pi" / "agent" / "auth.json"
    if not auth_path.is_file():
        return []
    auth = safe_read_json(auth_path)
    if not isinstance(auth, dict):
        return []
    codex = auth.get("openai-codex")
    if not isinstance(codex, dict) or not codex.get("access"):
        return []

    req = urllib.request.Request(
        "https://chatgpt.com/backend-api/wham/usage",
        headers={
            "Authorization": f"Bearer {codex['access']}",
            "ChatGPT-Account-Id": str(codex.get("accountId") or ""),
            "Accept": "application/json",
            "User-Agent": "agent-workflow-monitor/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=6.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return [{
            "id": "codex-primary",
            "provider": "openai-codex",
            "label": "OpenAI Codex",
            "status": "error",
            "error": "Auth expired (re-login)" if exc.code in (401, 403) else f"HTTP {exc.code}",
        }]
    except Exception:
        return [{
            "id": "codex-primary",
            "provider": "openai-codex",
            "label": "OpenAI Codex",
            "status": "error",
            "error": "Unreachable",
        }]

    plan = str(data.get("plan_type") or "").strip()
    rl = data.get("rate_limit") or {}
    bars: list[dict[str, Any]] = []
    now = time.time()

    for idx, win_key in enumerate(("primary_window", "secondary_window")):
        win = rl.get(win_key)
        if not isinstance(win, dict):
            continue
        used_pct = float(win.get("used_percent") or 0.0)
        used_pct = max(0.0, min(100.0, used_pct))
        rem_pct = round(100.0 - used_pct, 1)
        win_lbl = _format_window_label(win.get("limit_window_seconds"))
        reset_after = win.get("reset_after_seconds")
        reset_at = win.get("reset_at")
        reset_utc = None
        if isinstance(reset_at, (int, float)) and reset_at > 0:
            reset_utc = datetime.datetime.fromtimestamp(reset_at, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if reset_after is None:
                reset_after = max(0, int(reset_at - now))
        suffix = f" ({win_lbl})" if win_lbl else ""
        bars.append({
            "id": f"codex-{win_key}",
            "provider": "openai-codex",
            "label": f"OpenAI Codex{suffix}",
            "detail": plan,
            "used_pct": round(used_pct, 1),
            "remaining_pct": rem_pct,
            "reset_in_sec": int(reset_after) if isinstance(reset_after, (int, float)) else None,
            "reset_at_utc": reset_utc,
            "status": "ok",
        })
    return bars


def _parse_agy_usage_output(stdout: str, now: float | None = None) -> list[dict[str, Any]]:
    """Parse tab-separated `agy usage` output into structured Antigravity quota bars."""
    ts_now = time.time() if now is None else now
    parsed: list[tuple[str, int, dict[str, Any]]] = []
    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "\t" in raw_line:
            parts = [p.strip() for p in raw_line.split("\t")]
        else:
            parts = [p.strip() for p in re.split(r"\s{2,}", line)]
        if len(parts) < 3:
            continue
        pool_raw, win_raw, pct_raw = parts[0], parts[1], parts[2]
        reset_raw = parts[3] if len(parts) >= 4 else ""
        pct_match = re.search(r"(\d+(?:\.\d+)?)\s*%", pct_raw)
        if not pct_match:
            continue
        val = max(0.0, min(100.0, float(pct_match.group(1))))
        win_low = win_raw.lower()
        if "used" in win_low and "remaining" not in win_low:
            used_pct = round(val, 1)
            rem_pct = round(100.0 - used_pct, 1)
        else:
            rem_pct = round(val, 1)
            used_pct = round(100.0 - rem_pct, 1)

        pool_low = pool_raw.lower()
        if "gemini" in pool_low:
            short_pool, pool_slug = "Gemini", "gemini"
        elif "claude" in pool_low and "gpt" in pool_low:
            short_pool, pool_slug = "Claude & GPT", "claude-gpt"
        elif "claude" in pool_low:
            short_pool, pool_slug = "Claude", "claude"
        else:
            short_pool = pool_raw or "Models"
            pool_slug = re.sub(r"[^a-z0-9]+", "-", pool_low).strip("-") or "pool"

        if "five hour" in win_low or "5 hour" in win_low or "5h" in win_low:
            win_short, win_slug, win_order = "5h", "5h", 0
        elif "weekly" in win_low or "7 day" in win_low or "7d" in win_low:
            win_short, win_slug, win_order = "7d", "7d", 1
        elif "daily" in win_low or "24h" in win_low or "24 hour" in win_low:
            win_short, win_slug, win_order = "24h", "24h", 0
        else:
            win_short = win_raw
            win_slug = re.sub(r"[^a-z0-9]+", "-", win_low).strip("-")
            win_order = 2

        reset_ts = parse_iso_utc(reset_raw) if reset_raw else None
        reset_in = max(0, int(reset_ts - ts_now)) if reset_ts is not None else None
        label = f"Antigravity · {short_pool} ({win_short})" if win_short else f"Antigravity · {short_pool}"
        bar_id = f"antigravity-{pool_slug}-{win_slug}" if win_slug else f"antigravity-{pool_slug}"
        parsed.append(
            (
                short_pool,
                win_order,
                {
                    "id": bar_id,
                    "provider": "antigravity",
                    "label": label,
                    "detail": "",
                    "used_pct": used_pct,
                    "remaining_pct": rem_pct,
                    "reset_in_sec": reset_in,
                    "reset_at_utc": reset_raw or None,
                    "status": "ok",
                },
            )
        )
    parsed.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in parsed]


def _find_agy_cli() -> str | None:
    agy_bin = shutil.which("agy")
    if agy_bin:
        return agy_bin
    local_bin = Path.home() / ".local" / "bin" / "agy"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    return None


def _fetch_antigravity_quota_bars_via_cli() -> tuple[bool, list[dict[str, Any]] | None]:
    """Fetch Antigravity quota pools strictly via the official `agy usage` CLI (Section 6 compliant)."""
    agy_bin = _find_agy_cli()
    if not agy_bin:
        return False, None
    try:
        proc = subprocess.run(
            [agy_bin, "usage"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=8,
            check=False,
            env=_clean_pi_child_env(),
        )
    except Exception:
        return True, None
    if proc.returncode != 0:
        return True, None
    bars = _parse_agy_usage_output(proc.stdout)
    return True, (bars if bars else None)


def _fetch_antigravity_quota_bars() -> list[dict[str, Any]]:
    """Fetch live Antigravity quota pools strictly via the official `agy usage` CLI (no direct OAuth token use)."""
    global _AGY_LAST_GOOD_BARS
    cli_installed, cli_bars = _fetch_antigravity_quota_bars_via_cli()
    now = time.monotonic()
    if cli_bars:
        with _AGY_LAST_GOOD_LOCK:
            _AGY_LAST_GOOD_BARS = (now, [dict(b) for b in cli_bars])
        return cli_bars
    if not cli_installed:
        return []
    with _AGY_LAST_GOOD_LOCK:
        cached = _AGY_LAST_GOOD_BARS
    if cached and (now - cached[0]) < AGY_STALE_FALLBACK_SEC:
        stale_bars: list[dict[str, Any]] = []
        for item in cached[1]:
            copy = dict(item)
            copy["detail"] = "cached" if not copy.get("detail") else f"{copy['detail']} (cached)"
            stale_bars.append(copy)
        return stale_bars
    return [{
        "id": "antigravity-error",
        "provider": "antigravity",
        "label": "Antigravity",
        "status": "error",
        "error": "Unavailable (run agy login / agy usage)",
    }]


def _read_cpu_percent() -> float | None:
    global _PREV_CPU_SAMPLE
    try:
        def _sample() -> tuple[int, int]:
            line = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0]
            vals = [int(x) for x in line.split()[1:9]]
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
            total = sum(vals)
            return idle, total

        with _CPU_SAMPLE_LOCK:
            prev = _PREV_CPU_SAMPLE
        if prev is None:
            s1 = _sample()
            time.sleep(0.08)
            s2 = _sample()
        else:
            s1 = prev
            s2 = _sample()
        with _CPU_SAMPLE_LOCK:
            _PREV_CPU_SAMPLE = s2
        d_total = s2[1] - s1[1]
        d_idle = s2[0] - s1[0]
        if d_total <= 0:
            return 0.0
        return round(max(0.0, min(100.0, (1.0 - (d_idle / d_total)) * 100.0)), 1)
    except Exception:
        return None


def _collect_system_usage_bars(project_dir: Path) -> list[dict[str, Any]]:
    """Collect local CPU, RAM, Disk, and NVIDIA GPU/VRAM usage bars (zero third-party deps)."""
    bars: list[dict[str, Any]] = []

    cpu_pct = _read_cpu_percent()
    if cpu_pct is not None:
        bars.append({
            "id": "sys-cpu",
            "label": "CPU",
            "used_pct": cpu_pct,
            "detail": f"{cpu_pct:.0f}%",
        })

    try:
        meminfo: dict[str, int] = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                meminfo[parts[0].rstrip(":")] = int(parts[1])
        total_kb = meminfo.get("MemTotal", 0)
        avail_kb = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
        if total_kb > 0:
            used_kb = max(0, total_kb - avail_kb)
            ram_pct = round((used_kb / total_kb) * 100.0, 1)
            bars.append({
                "id": "sys-ram",
                "label": "RAM",
                "used_pct": ram_pct,
                "detail": f"{used_kb / (1024 * 1024):.1f}/{total_kb / (1024 * 1024):.0f} GB",
            })
    except Exception:
        pass

    smi = shutil.which("nvidia-smi")
    if smi:
        out = run_cmd(
            [smi, "--query-gpu=name,utilization.gpu,memory.used,memory.total", "--format=csv,noheader,nounits"],
            timeout=2.0,
        ).strip()
        if out:
            first_line = out.splitlines()[0]
            parts = [p.strip() for p in first_line.split(",")]
            if len(parts) >= 4:
                gpu_name = parts[0].replace("NVIDIA GeForce ", "")
                try:
                    gpu_util = float(parts[1])
                    vram_used = float(parts[2])
                    vram_tot = float(parts[3])
                    vram_pct = round((vram_used / vram_tot) * 100.0, 1) if vram_tot > 0 else 0.0
                    bars.append({
                        "id": "sys-gpu",
                        "label": f"GPU ({gpu_name})",
                        "used_pct": round(gpu_util, 1),
                        "detail": f"{gpu_util:.0f}%",
                    })
                    bars.append({
                        "id": "sys-vram",
                        "label": "VRAM",
                        "used_pct": vram_pct,
                        "detail": f"{vram_used / 1024:.1f}/{vram_tot / 1024:.0f} GB",
                    })
                except ValueError:
                    pass

    try:
        du = shutil.disk_usage(project_dir if project_dir.exists() else Path.home())
        if du.total > 0:
            disk_pct = round((du.used / du.total) * 100.0, 1)
            bars.append({
                "id": "sys-disk",
                "label": "Disk",
                "used_pct": disk_pct,
                "detail": f"{du.free / (1024 ** 3):.0f} GB free",
            })
    except Exception:
        pass

    return bars


def collect_usage_snapshot(project_dir: Path, force_refresh: bool = False) -> dict[str, Any]:
    """Return cached provider quota bars + lightly cached machine resource bars."""
    now = time.time()
    key = str(project_dir.resolve())
    providers_data: list[dict[str, Any]] | None = None
    checked_utc: str | None = None

    if not force_refresh:
        with _USAGE_CACHE_LOCK:
            cached = _USAGE_CACHE.get(key)
            if cached and (now - cached[0]) < USAGE_CACHE_TTL_SEC:
                providers_data = cached[1]["providers"]
                checked_utc = cached[1]["checked_utc"]

    if providers_data is None:
        providers_data = _fetch_codex_quota_bars() + _fetch_antigravity_quota_bars()
        checked_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with _USAGE_CACHE_LOCK:
            _USAGE_CACHE[key] = (now, {"providers": providers_data, "checked_utc": checked_utc})

    system_bars: list[dict[str, Any]] | None = None
    if not force_refresh:
        with _SYSTEM_USAGE_CACHE_LOCK:
            sys_cached = _SYSTEM_USAGE_CACHE.get(key)
            if sys_cached and (now - sys_cached[0]) < SYSTEM_USAGE_CACHE_TTL_SEC:
                system_bars = sys_cached[1]
    if system_bars is None:
        system_bars = _collect_system_usage_bars(project_dir)
        with _SYSTEM_USAGE_CACHE_LOCK:
            _SYSTEM_USAGE_CACHE[key] = (now, system_bars)

    return {
        "checked_utc": checked_utc,
        "providers": providers_data,
        "system": system_bars,
    }


def _empty_token_bucket() -> dict[str, Any]:
    return {
        "input": 0,
        "output": 0,
        "cache_read": 0,
        "cache_write": 0,
        "reasoning": 0,
        "total_tokens": 0,
        "cost_usd": 0.0,
        "max_context_tokens": 0,
        "calls": 0,
        "turns": 0,
        "runs": 0,
        "wasted_tokens": 0,
        "wasted_cost_usd": 0.0,
        "first_call_input": 0,
        "first_call_cache_read": 0,
        "cache_hit_pct": 0.0,
        "first_call_cache_hit_pct": None,
    }


def _finalize_token_bucket(b: dict[str, Any]) -> dict[str, Any]:
    out = dict(b)
    out["cost_usd"] = round(float(out.get("cost_usd") or 0.0), 6)
    out["wasted_cost_usd"] = round(float(out.get("wasted_cost_usd") or 0.0), 6)
    denom = int(out["input"]) + int(out["cache_read"]) + int(out["cache_write"])
    out["cache_hit_pct"] = round((int(out["cache_read"]) / denom) * 100.0, 1) if denom > 0 else 0.0
    fc_denom = int(out.get("first_call_input") or 0) + int(out.get("first_call_cache_read") or 0)
    out["first_call_cache_hit_pct"] = (
        round((int(out["first_call_cache_read"]) / fc_denom) * 100.0, 1) if fc_denom > 0 else None
    )
    out.pop("first_call_input", None)
    out.pop("first_call_cache_read", None)
    return out


def _merge_token_bucket(dst: dict[str, Any], src: dict[str, Any]) -> None:
    for k in ("input", "output", "cache_read", "cache_write", "reasoning", "total_tokens",
              "calls", "turns", "runs", "wasted_tokens", "first_call_input", "first_call_cache_read"):
        dst[k] = int(dst.get(k) or 0) + int(src.get(k) or 0)
    dst["cost_usd"] = float(dst.get("cost_usd") or 0.0) + float(src.get("cost_usd") or 0.0)
    dst["wasted_cost_usd"] = float(dst.get("wasted_cost_usd") or 0.0) + float(src.get("wasted_cost_usd") or 0.0)
    dst["max_context_tokens"] = max(int(dst.get("max_context_tokens") or 0), int(src.get("max_context_tokens") or 0))


def _parse_session_jsonl_usage(path: Path) -> dict[str, Any]:
    """Parse Pi session JSONL token & cost telemetry (mtime/size cached)."""
    try:
        st = path.stat()
    except OSError:
        return {"bucket": _empty_token_bucket(), "models": {}}
    ckey = (str(path), st.st_mtime_ns, st.st_size)
    with _TOKEN_FILE_CACHE_LOCK:
        cached = _TOKEN_FILE_CACHE.get(ckey)
        if cached is not None:
            return cached

    bucket = _empty_token_bucket()
    bucket["runs"] = 1
    models: dict[str, dict[str, Any]] = {}
    awaiting_first_call = False

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") != "message":
                    continue
                msg = obj.get("message")
                if not isinstance(msg, dict):
                    continue
                role = msg.get("role")
                if role == "user":
                    bucket["turns"] += 1
                    awaiting_first_call = True
                elif role == "assistant":
                    u = msg.get("usage")
                    if not isinstance(u, dict):
                        continue
                    inp = int(u.get("input") or 0)
                    out = int(u.get("output") or 0)
                    cr = int(u.get("cacheRead") or 0)
                    cw = int(u.get("cacheWrite") or 0)
                    reas = int(u.get("reasoning") or 0)
                    tot = int(u.get("totalTokens") or (inp + out + cr + cw))
                    cost_obj = u.get("cost")
                    cost = float(cost_obj.get("total") or 0.0) if isinstance(cost_obj, dict) else float(cost_obj or 0.0)
                    ctx = inp + cr + cw
                    bucket["input"] += inp
                    bucket["output"] += out
                    bucket["cache_read"] += cr
                    bucket["cache_write"] += cw
                    bucket["reasoning"] += reas
                    bucket["total_tokens"] += tot
                    bucket["cost_usd"] += cost
                    bucket["calls"] += 1
                    if ctx > bucket["max_context_tokens"]:
                        bucket["max_context_tokens"] = ctx
                    if awaiting_first_call and (inp + cr) > 0:
                        bucket["first_call_input"] += inp
                        bucket["first_call_cache_read"] += cr
                        awaiting_first_call = False
                    mkey = f"{msg.get('provider') or 'unknown'}/{msg.get('model') or 'unknown'}"
                    mb = models.setdefault(mkey, _empty_token_bucket())
                    mb["input"] += inp
                    mb["output"] += out
                    mb["cache_read"] += cr
                    mb["cache_write"] += cw
                    mb["reasoning"] += reas
                    mb["total_tokens"] += tot
                    mb["cost_usd"] += cost
                    mb["calls"] += 1
                    if ctx > mb["max_context_tokens"]:
                        mb["max_context_tokens"] = ctx
    except OSError:
        pass

    result = {"bucket": bucket, "models": models}
    with _TOKEN_FILE_CACHE_LOCK:
        if len(_TOKEN_FILE_CACHE) >= _TOKEN_FILE_CACHE_MAX:
            _TOKEN_FILE_CACHE.clear()
        _TOKEN_FILE_CACHE[ckey] = result
    return result


def _parse_worker_usage_json(path: Path) -> dict[str, Any] | None:
    """Parse per-run worker usage JSON written by dispatch.py / pipeline.py --mode json."""
    try:
        st = path.stat()
    except OSError:
        return None
    ckey = (str(path), st.st_mtime_ns, st.st_size)
    with _TOKEN_FILE_CACHE_LOCK:
        cached = _TOKEN_FILE_CACHE.get(ckey)
        if cached is not None:
            return cached
    data = safe_read_json(path)
    if not isinstance(data, dict):
        return None
    inp = int(data.get("input") or 0)
    out = int(data.get("output") or 0)
    cr = int(data.get("cache_read") or data.get("cacheRead") or 0)
    cw = int(data.get("cache_write") or data.get("cacheWrite") or 0)
    reas = int(data.get("reasoning") or 0)
    tot = int(data.get("total_tokens") or data.get("totalTokens") or (inp + out + cr + cw))
    cost = float(data.get("cost_usd") or data.get("cost") or 0.0)
    rc = data.get("exit_code")
    wasted = bool(
        data.get("wasted")
        or (rc is not None and rc != 0)
        or str(data.get("exit_reason") or "").strip() not in ("", "ok")
    )
    bucket = _empty_token_bucket()
    bucket.update({
        "input": inp,
        "output": out,
        "cache_read": cr,
        "cache_write": cw,
        "reasoning": reas,
        "total_tokens": tot,
        "cost_usd": cost,
        "max_context_tokens": int(data.get("max_context_tokens") or 0),
        "calls": int(data.get("calls") or 0),
        "turns": int(data.get("turns") or 0),
        "runs": 1,
        "wasted_tokens": tot if wasted else 0,
        "wasted_cost_usd": cost if wasted else 0.0,
    })
    prov = str(data.get("provider") or "unknown")
    mod = str(data.get("model") or "unknown")
    rec = {
        "stage_id": str(data.get("ticket_id") or data.get("stage_id") or path.stem),
        "run_id": str(data.get("run_id") or path.stem),
        "model_key": f"{prov}/{mod}",
        "thinking": str(data.get("thinking") or ""),
        "exit_code": rc,
        "exit_reason": str(data.get("exit_reason") or ""),
        "wasted": wasted,
        "bucket": bucket,
    }
    with _TOKEN_FILE_CACHE_LOCK:
        if len(_TOKEN_FILE_CACHE) >= _TOKEN_FILE_CACHE_MAX:
            _TOKEN_FILE_CACHE.clear()
        _TOKEN_FILE_CACHE[ckey] = rec
    return rec


def collect_token_telemetry(orch_dir: Path | None, version: str) -> dict[str, Any]:
    """Aggregate exact token usage, cache efficiency, context peaks, and retry waste across a run."""
    totals = _empty_token_bucket()
    workers_b = _empty_token_bucket()
    overseer_b = _empty_token_bucket()
    pm_chat_b = _empty_token_bucket()
    by_stage_map: dict[str, dict[str, Any]] = {}
    by_model_map: dict[str, dict[str, Any]] = {}
    tracked_runs = 0
    overseer_sessions = 0

    if orch_dir is not None and orch_dir.is_dir():
        if version and VERSION_DIR_RE.match(version):
            ver_dir = orch_dir / version
            usage_dir = ver_dir / "usage"
            if usage_dir.is_dir():
                for uf in sorted(usage_dir.glob("*.usage.json")):
                    rec = _parse_worker_usage_json(uf)
                    if not rec:
                        continue
                    tracked_runs += 1
                    b = rec["bucket"]
                    _merge_token_bucket(totals, b)
                    _merge_token_bucket(workers_b, b)
                    st_entry = by_stage_map.setdefault(
                        rec["stage_id"],
                        {"stage_id": rec["stage_id"], "model": rec["model_key"], **_empty_token_bucket()},
                    )
                    st_entry["model"] = rec["model_key"]
                    _merge_token_bucket(st_entry, b)
                    mb = by_model_map.setdefault(rec["model_key"], _empty_token_bucket())
                    _merge_token_bucket(mb, b)

            ov_dir = ver_dir / "overseer"
            if ov_dir.is_dir():
                for sf in sorted(ov_dir.glob("session-*.jsonl")):
                    parsed = _parse_session_jsonl_usage(sf)
                    b = parsed["bucket"]
                    if b["calls"] == 0 and b["total_tokens"] == 0:
                        continue
                    overseer_sessions += 1
                    tracked_runs += 1
                    _merge_token_bucket(totals, b)
                    _merge_token_bucket(overseer_b, b)
                    st_entry = by_stage_map.setdefault(
                        "OVERSEER",
                        {"stage_id": "OVERSEER", "model": "", **_empty_token_bucket()},
                    )
                    _merge_token_bucket(st_entry, b)
                    for mkey, mb_src in parsed["models"].items():
                        st_entry["model"] = mkey
                        mb = by_model_map.setdefault(mkey, _empty_token_bucket())
                        _merge_token_bucket(mb, mb_src)

        pm_dir = orch_dir / "pm-chat"
        if pm_dir.is_dir():
            for sf in sorted(pm_dir.glob("session-*.jsonl")):
                parsed = _parse_session_jsonl_usage(sf)
                b = parsed["bucket"]
                if b["calls"] == 0 and b["total_tokens"] == 0:
                    continue
                tracked_runs += 1
                _merge_token_bucket(totals, b)
                _merge_token_bucket(pm_chat_b, b)
                st_entry = by_stage_map.setdefault(
                    "PM-CHAT",
                    {"stage_id": "PM-CHAT", "model": "", **_empty_token_bucket()},
                )
                _merge_token_bucket(st_entry, b)
                for mkey, mb_src in parsed["models"].items():
                    st_entry["model"] = mkey
                    mb = by_model_map.setdefault(mkey, _empty_token_bucket())
                    _merge_token_bucket(mb, mb_src)

    by_stage = [
        {"stage_id": sid, "model": entry.get("model", ""), **_finalize_token_bucket(entry)}
        for sid, entry in sorted(by_stage_map.items(), key=lambda kv: -int(kv[1].get("total_tokens") or 0))
    ]
    by_model = [
        {"model": mkey, **_finalize_token_bucket(entry)}
        for mkey, entry in sorted(by_model_map.items(), key=lambda kv: -int(kv[1].get("total_tokens") or 0))
    ]
    fin_totals = _finalize_token_bucket(totals)
    fin_totals["tracked_runs"] = tracked_runs
    fin_overseer = _finalize_token_bucket(overseer_b)
    fin_overseer["sessions"] = overseer_sessions
    return {
        "version": version,
        "totals": fin_totals,
        "by_source": {
            "workers": _finalize_token_bucket(workers_b),
            "overseer": fin_overseer,
            "pm_chat": _finalize_token_bucket(pm_chat_b),
        },
        "by_stage": by_stage,
        "by_model": by_model,
    }


def _pi_agent_dir() -> Path:
    """Resolve the real Pi agent configuration directory (~/.pi/agent or PI_CODING_AGENT_DIR)."""
    env = _clean_pi_child_env()
    raw = str(env.get("PI_CODING_AGENT_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".pi" / "agent"


def _file_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _split_model_thinking_suffix(pattern: str) -> tuple[str, str | None]:
    """Split an optional ':<thinking>' suffix from a Pi model pattern."""
    if ":" not in pattern:
        return pattern, None
    base, suffix = pattern.rsplit(":", 1)
    lvl = suffix.strip().lower()
    if lvl in VALID_THINKING_LEVELS:
        return base, lvl
    return pattern, None


def _load_pi_model_metadata(agent_dir: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """Load per-model reasoning and thinkingLevelMap metadata from Pi's models-store.json and models.json."""
    meta: dict[tuple[str, str], dict[str, Any]] = {}

    store_data = safe_read_json(agent_dir / "models-store.json")
    if isinstance(store_data, dict):
        for prov_name, prov_cfg in store_data.items():
            if not isinstance(prov_cfg, dict):
                continue
            models_arr = prov_cfg.get("models")
            if not isinstance(models_arr, list):
                continue
            for item in models_arr:
                if not isinstance(item, dict):
                    continue
                mod_id = str(item.get("id") or "").strip()
                prov = str(item.get("provider") or prov_name or "").strip()
                if not prov or not mod_id:
                    continue
                entry: dict[str, Any] = {"reasoning": bool(item.get("reasoning", False))}
                if isinstance(item.get("thinkingLevelMap"), dict):
                    entry["thinkingLevelMap"] = dict(item["thinkingLevelMap"])
                meta[(prov.lower(), mod_id.lower())] = entry

    models_json = safe_read_json(agent_dir / "models.json")
    if isinstance(models_json, dict) and isinstance(models_json.get("providers"), dict):
        for prov_name, prov_cfg in models_json["providers"].items():
            if not isinstance(prov_cfg, dict):
                continue
            prov = str(prov_name).strip()
            if not prov:
                continue
            custom_models = prov_cfg.get("models")
            if isinstance(custom_models, list):
                for item in custom_models:
                    if not isinstance(item, dict):
                        continue
                    mod_id = str(item.get("id") or "").strip()
                    if not mod_id:
                        continue
                    key = (prov.lower(), mod_id.lower())
                    cur = dict(meta.get(key) or {"reasoning": bool(item.get("reasoning", False))})
                    if "reasoning" in item:
                        cur["reasoning"] = bool(item["reasoning"])
                    if isinstance(item.get("thinkingLevelMap"), dict):
                        merged_tmap = dict(cur.get("thinkingLevelMap") or {})
                        merged_tmap.update(item["thinkingLevelMap"])
                        cur["thinkingLevelMap"] = merged_tmap
                    meta[key] = cur
            overrides = prov_cfg.get("modelOverrides")
            if isinstance(overrides, dict):
                for mod_id, ov in overrides.items():
                    if not isinstance(ov, dict):
                        continue
                    key = (prov.lower(), str(mod_id).strip().lower())
                    cur = dict(meta.get(key) or {"reasoning": True})
                    if "reasoning" in ov:
                        cur["reasoning"] = bool(ov["reasoning"])
                    if isinstance(ov.get("thinkingLevelMap"), dict):
                        merged_tmap = dict(cur.get("thinkingLevelMap") or {})
                        merged_tmap.update(ov["thinkingLevelMap"])
                        cur["thinkingLevelMap"] = merged_tmap
                    meta[key] = cur

    return meta


def _compute_model_thinking_levels(
    meta: dict[str, Any] | None,
    *,
    fallback_thinking: bool = True,
) -> list[str]:
    """Compute supported thinking levels for a model, matching Pi's getSupportedThinkingLevels."""
    if meta is not None:
        if not meta.get("reasoning", False):
            return ["off"]
        tmap = meta.get("thinkingLevelMap")
        if isinstance(tmap, dict):
            levels: list[str] = []
            for lvl in VALID_THINKING_LEVELS:
                if lvl in tmap and tmap[lvl] is None:
                    continue
                if lvl in ("xhigh", "max") and lvl not in tmap:
                    continue
                levels.append(lvl)
            return levels or ["off"]
        return ["off", "minimal", "low", "medium", "high"]
    if not fallback_thinking:
        return ["off"]
    return ["off", "minimal", "low", "medium", "high", "xhigh"]


def _load_pi_enabled_models(agent_dir: Path) -> list[str]:
    """Load Pi's scoped/enabled models list from settings.json (the /models selector scope)."""
    settings = safe_read_json(agent_dir / "settings.json")
    if not isinstance(settings, dict):
        return []
    raw = settings.get("enabledModels")
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if isinstance(item, str) and str(item).strip()]


def _filter_models_by_pi_scope(
    models_list: list[dict[str, Any]],
    enabled_patterns: list[str],
    meta_map: dict[tuple[str, str], dict[str, Any]],
) -> list[dict[str, Any]]:
    """Filter available models to those matching Pi's enabledModels (/models) scope."""
    if not enabled_patterns:
        return list(models_list)

    scoped: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def _add(entry: dict[str, Any]) -> None:
        key = (str(entry["provider"]).lower(), str(entry["model"]).lower())
        if key not in seen:
            seen.add(key)
            scoped.append(entry)

    for raw_pattern in enabled_patterns:
        base, _ = _split_model_thinking_suffix(raw_pattern.strip())
        if not base:
            continue
        base_low = base.lower()
        is_glob = any(ch in base for ch in ("*", "?", "["))
        matches: list[dict[str, Any]] = []

        if models_list:
            if is_glob:
                # Exact match first (handles model IDs containing brackets)
                exact = [
                    m for m in models_list
                    if f"{m['provider']}/{m['model']}".lower() == base_low
                    or str(m["model"]).lower() == base_low
                ]
                if exact:
                    matches = exact
                else:
                    matches = [
                        m for m in models_list
                        if fnmatch.fnmatchcase(f"{m['provider']}/{m['model']}".lower(), base_low)
                        or fnmatch.fnmatchcase(str(m["model"]).lower(), base_low)
                    ]
            elif "/" in base:
                matches = [
                    m for m in models_list
                    if f"{m['provider']}/{m['model']}".lower() == base_low
                ]
            else:
                exact = [m for m in models_list if str(m["model"]).lower() == base_low]
                if exact:
                    matches = exact
                else:
                    matches = [m for m in models_list if base_low in str(m["model"]).lower()]

            for m in matches:
                _add(m)
        elif "/" in base and not is_glob:
            # Fallback when `pi` binary isn't installed in this environment: synthesize literal provider/model
            prov, mod = base.split("/", 1)
            prov, mod = prov.strip(), mod.strip()
            if prov and mod:
                meta = meta_map.get((prov.lower(), mod.lower()))
                t_levels = _compute_model_thinking_levels(meta, fallback_thinking=True)
                _add(
                    {
                        "provider": prov,
                        "model": mod,
                        "thinking": t_levels != ["off"],
                        "thinking_levels": t_levels,
                    }
                )

    return scoped


def _normalize_pipeline_mode(raw: str | None) -> str:
    val = str(raw or "").strip().lower()
    if val in ("persistence", "v2"):
        return "persistence"
    return "standard"


def list_available_models(project_dir: Path, *, pipeline: str = "standard") -> dict[str, Any]:
    """Return available providers/models limited to Pi's /models catalog (enabledModels scope when set)."""
    global _MODELS_CACHE
    now = time.time()
    agent_dir = _pi_agent_dir()
    cache_sig = (
        str(agent_dir),
        _file_mtime_ns(agent_dir / "settings.json"),
        _file_mtime_ns(agent_dir / "models-store.json"),
        _file_mtime_ns(agent_dir / "models.json"),
    )
    catalog: dict[str, Any] | None = None
    with _MODELS_CACHE_LOCK:
        if _MODELS_CACHE and _MODELS_CACHE[1] == cache_sig and (now - _MODELS_CACHE[0]) < MODELS_CACHE_TTL_SEC:
            catalog = _MODELS_CACHE[2]

    if catalog is None:
        meta_map = _load_pi_model_metadata(agent_dir)
        enabled_patterns = _load_pi_enabled_models(agent_dir)
        raw_models: list[dict[str, Any]] = []
        pi_bin = shutil.which("pi")
        if pi_bin:
            out = run_cmd([pi_bin, "--list-models"], timeout=8.0, env=_clean_pi_child_env())
            for line in out.splitlines():
                stripped = line.strip()
                if not stripped or stripped.lower().startswith("provider "):
                    continue
                parts = stripped.split()
                if len(parts) >= 2:
                    prov, mod = parts[0], parts[1]
                    cli_thinking = (parts[4].lower() == "yes") if len(parts) >= 5 else True
                    meta = meta_map.get((prov.lower(), mod.lower()))
                    t_levels = _compute_model_thinking_levels(meta, fallback_thinking=cli_thinking)
                    raw_models.append(
                        {
                            "provider": prov,
                            "model": mod,
                            "thinking": t_levels != ["off"],
                            "thinking_levels": t_levels,
                        }
                    )

        filtered_models = _filter_models_by_pi_scope(raw_models, enabled_patterns, meta_map)
        providers: dict[str, list[str]] = {}
        model_thinking_levels: dict[str, list[str]] = {}
        union_thinking: set[str] = set()
        for entry in filtered_models:
            prov, mod = entry["provider"], entry["model"]
            providers.setdefault(prov, [])
            if mod not in providers[prov]:
                providers[prov].append(mod)
            t_levels = list(entry.get("thinking_levels") or ["off"])
            model_thinking_levels[f"{prov}/{mod}"] = t_levels
            union_thinking.update(t_levels)

        ordered_thinking = [lvl for lvl in VALID_THINKING_LEVELS if lvl in union_thinking] or list(VALID_THINKING_LEVELS)
        catalog = {
            "providers": providers,
            "models": filtered_models,
            "model_thinking_levels": model_thinking_levels,
            "thinking_levels": ordered_thinking,
            "scoped": bool(enabled_patterns),
        }
        with _MODELS_CACHE_LOCK:
            _MODELS_CACHE = (now, cache_sig, catalog)

    pipeline_mode = _normalize_pipeline_mode(pipeline)
    if pipeline_mode == "persistence":
        builtin_defaults = persistence_pipeline.get_builtin_persistence_default_models()
        saved_defaults = persistence_pipeline.load_persistence_default_models()
        defaults = persistence_pipeline.get_effective_persistence_default_models()
        defaults_path = str(persistence_pipeline.persistence_default_models_config_path())
    else:
        builtin_defaults = get_builtin_role_defaults(project_dir)
        saved_defaults = load_user_default_models()
        defaults = get_role_defaults(project_dir)
        defaults_path = str(default_models_config_path())

    providers_out: dict[str, list[str]] = {k: list(v) for k, v in catalog["providers"].items()}
    model_thinking_out: dict[str, list[str]] = {k: list(v) for k, v in catalog["model_thinking_levels"].items()}
    thinking_levels_out = list(catalog["thinking_levels"])

    if pipeline_mode == "persistence":
        if "persistent" not in thinking_levels_out:
            thinking_levels_out.append("persistent")
        for key, levels in list(model_thinking_out.items()):
            if key.startswith("openai-codex/") and "persistent" not in levels:
                model_thinking_out[key] = list(levels) + ["persistent"]
        # Ensure built-in codex model is selectable in Persistence even if not in Pi's enabledModels
        for cfg in list(defaults.values()) + list(builtin_defaults.values()):
            p, m = cfg["provider"], cfg["model"]
            if p == "openai-codex":
                providers_out.setdefault(p, [])
                if m not in providers_out[p]:
                    providers_out[p].append(m)
                pm_key = f"{p}/{m}"
                if pm_key not in model_thinking_out:
                    model_thinking_out[pm_key] = ["low", "medium", "high", "xhigh", "persistent"]
                elif "persistent" not in model_thinking_out[pm_key]:
                    model_thinking_out[pm_key] = list(model_thinking_out[pm_key]) + ["persistent"]

    # Only fall back to role defaults if Pi's /models catalog could not be discovered at all
    if not providers_out:
        for cfg in list(defaults.values()) + list(builtin_defaults.values()):
            p, m = cfg["provider"], cfg["model"]
            providers_out.setdefault(p, [])
            if m not in providers_out[p]:
                providers_out[p].append(m)

    return {
        "pipeline": pipeline_mode,
        "providers": providers_out,
        "models": catalog["models"],
        "model_thinking_levels": model_thinking_out,
        "thinking_levels": thinking_levels_out,
        "scoped": bool(catalog.get("scoped", False)),
        "defaults": defaults,
        "builtin_defaults": builtin_defaults,
        "saved_defaults": saved_defaults,
        "defaults_path": defaults_path,
    }


def _parse_github_slug_from_git_config(cfg_path: Path) -> str | None:
    """Fast zero-subprocess origin remote parser for standard .git/config files."""
    try:
        text = cfg_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    in_origin = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_origin = line.lower() == '[remote "origin"]'
            continue
        if in_origin and "=" in line:
            k, v = line.split("=", 1)
            if k.strip().lower() == "url":
                m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", v.strip())
                return m.group(1) if m else None
    return None


def _resolve_git_config_file(resolved: Path) -> Path | None:
    """Resolve the actual git config path for a standard repo or linked worktree."""
    git_entry = resolved / ".git"
    if git_entry.is_dir():
        cfg = git_entry / "config"
        return cfg if cfg.is_file() else None
    if git_entry.is_file():
        try:
            first = git_entry.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
            if first.lower().startswith("gitdir:"):
                raw_gd = first.split(":", 1)[1].strip()
                gd = Path(raw_gd)
                if not gd.is_absolute():
                    gd = (resolved / gd).resolve()
                commondir_f = gd / "commondir"
                if commondir_f.is_file():
                    cd_rel = commondir_f.read_text(encoding="utf-8", errors="replace").strip()
                    cfg = (gd / cd_rel / "config").resolve()
                    if cfg.is_file():
                        return cfg
                cfg = gd / "config"
                if cfg.is_file():
                    return cfg
        except (OSError, IndexError):
            return None
    return None


def _parse_github_slug(project_dir: Path) -> str | None:
    try:
        resolved = project_dir.resolve()
    except OSError:
        resolved = project_dir
    key = str(resolved)
    cfg_path = _resolve_git_config_file(resolved)
    mtime_ns = 0
    if cfg_path is not None:
        try:
            mtime_ns = cfg_path.stat().st_mtime_ns
        except OSError:
            mtime_ns = 0

    if mtime_ns:
        with _SLUG_CACHE_LOCK:
            cached = _SLUG_CACHE.get(key)
            if cached and cached[0] == mtime_ns:
                return cached[1]

    slug: str | None = None
    if cfg_path is not None:
        slug = _parse_github_slug_from_git_config(cfg_path)
    if slug is None:
        # Fallback handles [include], insteadOf, or non-standard remote formatting
        remote = run_cmd(["git", "-C", str(project_dir), "remote", "get-url", "origin"], timeout=3.0).strip()
        if remote:
            m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", remote)
            slug = m.group(1) if m else None

    if mtime_ns:
        with _SLUG_CACHE_LOCK:
            if len(_SLUG_CACHE) > 256:
                _SLUG_CACHE.clear()
            _SLUG_CACHE[key] = (mtime_ns, slug)
    return slug


def _fetch_pr_product_spec_text(
    project_dir: Path | None,
    slug: str | None,
    version: str,
    branch: str,
    head_sha: str,
) -> str:
    rel = f"docs/specs/{version}.md"
    sha_clean = (head_sha or "").strip()
    cache_key = ((slug or "").lower(), str(project_dir.resolve()) if project_dir else "", version, sha_clean)
    if sha_clean:
        with _PR_SPEC_CACHE_LOCK:
            cached_text = _PR_SPEC_CACHE.get(cache_key)
        if cached_text is not None:
            return cached_text

    # Fast local git lookup at exact immutable head_sha (avoids 200ms+ GitHub API round-trip when fetched)
    if sha_clean and project_dir and project_dir.is_dir() and is_git_repo(project_dir):
        local_sha_out = run_cmd(["git", "-C", str(project_dir), "show", f"{sha_clean}:{rel}"], timeout=3.0)
        if local_sha_out.strip():
            with _PR_SPEC_CACHE_LOCK:
                if len(_PR_SPEC_CACHE) >= _PR_SPEC_CACHE_MAX:
                    _PR_SPEC_CACHE.clear()
                _PR_SPEC_CACHE[cache_key] = local_sha_out
            return local_sha_out

    if slug and shutil.which("gh"):
        ref = sha_clean or branch
        raw_b64 = run_cmd(
            ["gh", "api", f"repos/{slug}/contents/{rel}?ref={ref}", "--jq", ".content"],
            timeout=6.0,
        ).strip()
        if raw_b64:
            try:
                decoded = base64.b64decode(raw_b64).decode("utf-8", errors="replace")
                if sha_clean and decoded.strip():
                    with _PR_SPEC_CACHE_LOCK:
                        if len(_PR_SPEC_CACHE) >= _PR_SPEC_CACHE_MAX:
                            _PR_SPEC_CACHE.clear()
                        _PR_SPEC_CACHE[cache_key] = decoded
                return decoded
            except Exception:
                pass
    if project_dir and project_dir.is_dir():
        for ref in (sha_clean, f"origin/{branch}", branch):
            if not ref:
                continue
            out = run_cmd(["git", "-C", str(project_dir), "show", f"{ref}:{rel}"], timeout=3.0)
            if out.strip():
                return out
        local_p = project_dir / rel
        if local_p.is_file():
            return local_p.read_text(encoding="utf-8", errors="replace")
    return ""


def _sort_versions_desc(versions: set[str] | list[str]) -> list[str]:
    def ver_key(v: str) -> tuple[int, ...]:
        nums = re.findall(r"\d+", v)
        return tuple(int(x) for x in nums) if nums else (0,)

    return sorted(set(versions), key=ver_key, reverse=True)


def fetch_github_spec_prs(
    project_dir: Path | None,
    orch_dir: Path | None,
    force_refresh: bool = False,
    github_slug: str | None = None,
) -> dict[str, Any]:
    """Poll GitHub via `gh pr list --state open` for open versions & `vX.Y.Z-spec` PRs."""
    slug = (github_slug or "").strip() or (_parse_github_slug(project_dir) if project_dir and project_dir.is_dir() else None)
    key = ((slug or "").lower(), str(project_dir.resolve()) if project_dir else "")
    if not force_refresh:
        with _PR_CACHE_LOCK:
            cached = _PR_CACHE.get(key)
        if cached and time.monotonic() - cached[0] < PR_CACHE_TTL_SEC:
            return _annotate_prs_with_pipeline_state(cached[1], orch_dir)
    raw = _snapshot_future(("prs", *key), lambda: _poll_github_prs(project_dir, slug, key), 0).result()
    return _annotate_prs_with_pipeline_state(raw, orch_dir)


def _poll_github_prs(project_dir: Path | None, slug: str | None, key: tuple[str, str]) -> dict[str, Any]:

    if not slug:
        res = {
            "checked_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "repo": None,
            "prs": [],
            "github_versions": [],
            "version_meta": {},
            "error": "No GitHub origin remote",
        }
        with _PR_CACHE_LOCK:
            _PR_CACHE[key] = (time.monotonic(), res)
        return res

    gh_bin = shutil.which("gh")
    if not gh_bin:
        res = {
            "checked_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "repo": slug,
            "prs": [],
            "github_versions": [],
            "version_meta": {},
            "error": "gh CLI not found",
        }
        with _PR_CACHE_LOCK:
            _PR_CACHE[key] = (time.monotonic(), res)
        return res

    raw = run_cmd(
        [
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
            "number,title,headRefName,headRefOid,url,updatedAt,author,isDraft,state",
        ],
        timeout=8.0,
    )
    prs: list[dict[str, Any]] = []
    gh_versions_set: set[str] = set()
    version_meta: dict[str, dict[str, Any]] = {}
    err = ""
    if not raw.strip():
        err = "gh pr list failed or timed out"
    else:
        try:
            items = json.loads(raw)
        except json.JSONDecodeError:
            items = []
            err = "Failed to parse gh pr list output"
        if not isinstance(items, list):
            items = []
            err = "Unexpected gh pr list payload"
        for item in items:
            if not isinstance(item, dict):
                continue
            head_ref = str(item.get("headRefName") or "")
            pr_state = str(item.get("state") or "OPEN").upper()
            if pr_state != "OPEN":
                continue
            vm = GITHUB_PR_VERSION_RE.match(head_ref)
            if vm:
                ver = vm.group(1)
                gh_versions_set.add(ver)
                cur = version_meta.get(ver)
                # Prefer spec PR metadata if both -spec and -impl PRs are open
                if cur is None or SPEC_PR_BRANCH_RE.match(head_ref):
                    version_meta[ver] = {
                        "state": pr_state,
                        "pr_number": int(item.get("number") or 0),
                        "branch": head_ref,
                        "url": str(item.get("url") or ""),
                    }

            m = SPEC_PR_BRANCH_RE.match(head_ref)
            if not m:
                continue
            version = m.group(1)
            head_sha = str(item.get("headRefOid") or "")
            spec_text = _fetch_pr_product_spec_text(project_dir, slug, version, head_ref, head_sha)
            spec_overrides = parse_spec_model_overrides(spec_text)
            author = item.get("author") or {}
            prs.append({
                "number": int(item.get("number") or 0),
                "title": str(item.get("title") or ""),
                "version": version,
                "branch": head_ref,
                "head_sha": head_sha,
                "url": str(item.get("url") or ""),
                "updated_at": str(item.get("updatedAt") or ""),
                "author": str(author.get("login") or "") if isinstance(author, dict) else "",
                "is_draft": bool(item.get("isDraft")),
                "has_product_spec": bool(spec_text.strip()),
                "spec_overrides": spec_overrides,
            })

    if err:
        with _PR_CACHE_LOCK:
            prev_cached = _PR_CACHE.get(key)
        if prev_cached and (prev_cached[1].get("github_versions") or prev_cached[1].get("prs")):
            fallback = dict(prev_cached[1])
            fallback["checked_utc"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            fallback["error"] = err
            return fallback

    res = {
        "checked_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repo": slug,
        "prs": prs,
        "github_versions": _sort_versions_desc(gh_versions_set),
        "version_meta": version_meta,
        "error": err,
    }
    with _PR_CACHE_LOCK:
        _PR_CACHE[key] = (time.monotonic(), res)
    return res


def _annotate_prs_with_pipeline_state(payload: dict[str, Any], orch_dir: Path | None) -> dict[str, Any]:
    out = dict(payload)
    annotated: list[dict[str, Any]] = []
    for pr in payload.get("prs", []):
        p = dict(pr)
        pstate = (safe_read_json(orch_dir / p["version"] / "pipeline-state.json") if orch_dir else None) or {}
        runner_pid = pstate.get("runner_pid")
        runner_alive = bool(isinstance(runner_pid, int) and pid_alive(runner_pid))
        status = str(pstate.get("status") or "idle")
        if status == "running" and not runner_alive:
            # Check if stage pids are still alive before calling it stopped
            stages = pstate.get("stages") or {}
            any_stage_alive = any(
                isinstance(s, dict) and isinstance(s.get("pid"), int) and pid_alive(s["pid"])
                for s in stages.values()
            )
            if not any_stage_alive:
                status = "stopped"
        p["pipeline_status"] = status
        p["pipeline_phase"] = str(pstate.get("phase") or "")
        p["pipeline_head_sha"] = str(pstate.get("head_sha") or "")
        p["pipeline_error"] = str(pstate.get("error") or "")
        p["is_new"] = (status == "idle") or (bool(p["head_sha"]) and p["pipeline_head_sha"] != p["head_sha"] and status != "running")
        annotated.append(p)
    out["prs"] = annotated
    return out


def _get_cached_github_prs(project_dir: Path, orch_dir: Path) -> dict[str, Any]:
    slug = _parse_github_slug(project_dir) if project_dir.is_dir() else None
    key = ((slug or "").lower(), str(project_dir.resolve()))
    with _PR_CACHE_LOCK:
        cached = _PR_CACHE.get(key)
    if cached:
        return _annotate_prs_with_pipeline_state(cached[1], orch_dir)
    return {"checked_utc": None, "repo": slug, "prs": [], "error": ""}


def _extract_version_from_text(raw: str) -> str | None:
    if not raw:
        return None
    s = raw.strip().replace("\\", "/")
    # 1. Explicit spec/impl branch pattern (handles pre-release versions like v0.2.0-rc1-impl-ARCH-001)
    m = re.match(r"^(v\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+?)?)-(?:spec|impl)(?:-|$)", s)
    if m:
        return m.group(1)
    # 2. Path with directory components (e.g. /orch/v0.2.0-rc1/ARCH-001.log or feat/v0.2.0-impl-ARCH-001)
    if "/" in s:
        parts = [p for p in s.split("/") if p]
        for seg in parts:
            bm = re.match(r"^(v\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+?)?)-(?:spec|impl)(?:-|$)", seg)
            if bm:
                return bm.group(1)
        # Check parent directory segments only (skip leaf filename like v0.2.0-ARCH-001.log)
        for seg in parts[:-1]:
            if VERSION_DIR_RE.match(seg):
                return seg
        leaf = parts[-1]
        if "." not in leaf or re.fullmatch(r"v\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+)?", leaf) and not leaf.lower().endswith((".log", ".json", ".md", ".txt")):
            if VERSION_DIR_RE.match(leaf):
                return leaf
        m_leaf = re.match(r"^(v\d+\.\d+\.\d+)-", leaf)
        if m_leaf:
            return m_leaf.group(1)
        return None
    # 3. Bare version string (including pre-release like v0.2.0-rc1)
    if VERSION_DIR_RE.match(s) and not s.lower().endswith((".log", ".json", ".md", ".txt")):
        return s
    # 4. Fallback for arbitrary prefixed branch/filename like v0.2.0-feature
    m2 = re.match(r"^(v\d+\.\d+\.\d+)-", s)
    if m2:
        return m2.group(1)
    return None


def _meta_matches_version(meta: dict[str, Any], version: str) -> bool:
    """Return True if an active/*.json metadata object belongs to `version` (or has no version info)."""
    if not version or version == "default":
        return True
    meta_ver = str(meta.get("version") or "").strip()
    if meta_ver:
        return meta_ver == version
    br_ver = _extract_version_from_text(str(meta.get("branch") or ""))
    if br_ver:
        return br_ver == version
    log_ver = _extract_version_from_text(str(meta.get("log_file") or ""))
    if log_ver:
        return log_ver == version
    return True


def _register_launched_proc(
    orch_dir: Path,
    version: str,
    stage_id: str,
    proc: subprocess.Popen[Any],
    *,
    role: str = "",
) -> None:
    """Track an in-flight spawned pipeline/stage subprocess and reap it cleanly upon exit."""
    key = (str(orch_dir.resolve()), version, stage_id)
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = proc.pid
    entry = {
        "pid": proc.pid,
        "pgid": pgid,
        "proc": proc,
        "stage_id": stage_id,
        "version": version,
        "role": role,
        "started_ts": time.time(),
    }
    with _LAUNCH_LOCK:
        _ACTIVE_LAUNCHES[key] = entry

    def _reap() -> None:
        try:
            proc.wait()
        except Exception:
            pass
        with _LAUNCH_LOCK:
            cur = _ACTIVE_LAUNCHES.get(key)
            if cur is entry:
                _ACTIVE_LAUNCHES.pop(key, None)
        with _CACHE_LOCK:
            _CACHE.clear()

    threading.Thread(target=_reap, daemon=True).start()


def _get_live_launched_pid(orch_dir: Path, version: str, stage_ids: list[str] | set[str]) -> int | None:
    """Return a live PID from the in-memory launch registry for any of `stage_ids`."""
    orch_key = str(orch_dir.resolve())
    with _LAUNCH_LOCK:
        for sid in stage_ids:
            entry = _ACTIVE_LAUNCHES.get((orch_key, version, sid))
            if not entry:
                continue
            proc = entry.get("proc")
            pid = entry.get("pid")
            if proc is not None and proc.poll() is not None:
                _ACTIVE_LAUNCHES.pop((orch_key, version, sid), None)
                continue
            if isinstance(pid, int) and pid > 0 and pid_alive(pid):
                return pid
            _ACTIVE_LAUNCHES.pop((orch_key, version, sid), None)
    return None


def _terminate_launched_procs(
    orch_dir: Path,
    version: str | None = None,
    stage_ids: set[str] | None = None,
) -> list[str]:
    """Terminate matching server-tracked launched processes (covers startup window & STAGE1-GATES)."""
    orch_key = str(orch_dir.resolve())
    targets: list[tuple[tuple[str, str, str], dict[str, Any]]] = []
    with _LAUNCH_LOCK:
        for k, entry in list(_ACTIVE_LAUNCHES.items()):
            k_orch, k_ver, k_sid = k
            if k_orch != orch_key:
                continue
            if version and k_ver != version:
                continue
            if stage_ids is not None and k_sid not in stage_ids:
                continue
            targets.append((k, entry))

    stopped: list[str] = []
    for k, entry in targets:
        _, _, sid = k
        if _terminate_pgid_or_pid(entry.get("pgid"), entry.get("pid")):
            stopped.append(sid)
        with _LAUNCH_LOCK:
            if _ACTIVE_LAUNCHES.get(k) is entry:
                _ACTIVE_LAUNCHES.pop(k, None)
    return stopped


def _valid_cli_value(val: str) -> bool:
    return not val or not val.lstrip().startswith("-")


def start_pipeline_run(
    project_dir: Path,
    orch_dir: Path,
    version: str,
    branch: str,
    pr_number: int | None,
    head_sha: str,
    overrides: dict[str, Any] | None,
    skip_architect: bool = False,
    project_id: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Spawn detached orchestrator `pipeline.py run` for the given spec PR."""
    pipeline_script = _resolve_pipeline_script(project_dir)
    if pipeline_script is None or not pipeline_script.is_file():
        return HTTPStatus.BAD_REQUEST, {"error": f"Pipeline runner not found for {project_dir}"}
    if not VERSION_DIR_RE.match(version):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid version: {version}"}
    if not _valid_cli_value(branch) or not _valid_cli_value(head_sha):
        return HTTPStatus.BAD_REQUEST, {"error": "Invalid branch or head_sha value"}

    ver_dir = orch_dir / version
    ver_dir.mkdir(parents=True, exist_ok=True)
    role_defaults = get_role_defaults(project_dir)

    with _LAUNCH_LOCK:
        orch_key = str(orch_dir.resolve())
        if any(k[0] == orch_key and k[1] == version for k in _RESETTING_STAGES):
            return HTTPStatus.CONFLICT, {"error": f"Stage reset is in progress for {version}. Retry once reset completes."}
        existing = safe_read_json(ver_dir / "pipeline-state.json") or {}
        rpid = existing.get("runner_pid")
        if existing.get("status") == "running" and isinstance(rpid, int) and pid_alive(rpid):
            return HTTPStatus.CONFLICT, {"error": f"Pipeline already running for {version} (pid={rpid})."}
        if isinstance(existing.get("stages"), dict):
            for st_id, st_obj in existing["stages"].items():
                if isinstance(st_obj, dict) and st_obj.get("status") == "running":
                    spid = st_obj.get("pid")
                    if isinstance(spid, int) and spid > 0 and pid_alive(spid):
                        return HTTPStatus.CONFLICT, {
                            "error": f"Pipeline stage {st_id} is already running for {version} (pid={spid})."
                        }

        launched_pid = _get_live_launched_pid(
            orch_dir,
            version,
            ["__PIPELINE__", "PRODUCT-MANAGER", "SOFTWARE-ARCHITECT", "ORCHESTRATOR"],
        )
        if launched_pid is not None:
            return HTTPStatus.CONFLICT, {"error": f"Pipeline already running for {version} (pid={launched_pid})."}

        active_dir = orch_dir / "active"
        if active_dir.is_dir():
            for primary_sid in ("PRODUCT-MANAGER", "PM-COLD-REVIEW", "SOFTWARE-ARCHITECT", "ARCHITECT-COLD-REVIEW", "ORCHESTRATOR"):
                ameta = safe_read_json(active_dir / f"{primary_sid}.json")
                if isinstance(ameta, dict) and _meta_matches_version(ameta, version):
                    apid = ameta.get("pid")
                    if isinstance(apid, int) and apid > 0 and pid_alive(apid):
                        return HTTPStatus.CONFLICT, {
                            "error": f"Pipeline stage {primary_sid} is already running for {version} (pid={apid})."
                        }

        existing_ov = safe_read_json(ver_dir / "run-overrides.json") or {}
        existing_sources = (
            existing_ov.get("sources") if isinstance(existing_ov, dict) and isinstance(existing_ov.get("sources"), dict) else {}
        )
        merged_roles: dict[str, Any] = {}
        if isinstance(existing_ov, dict) and isinstance(existing_ov.get("roles"), dict):
            for rk, rv in existing_ov["roles"].items():
                if not isinstance(rv, dict):
                    continue
                if str(existing_sources.get(rk) or "custom").strip().lower() == "default":
                    continue
                merged_roles[rk] = dict(rv)
        if isinstance(overrides, dict):
            for rk, rv in overrides.items():
                if not isinstance(rv, dict):
                    continue
                norm_rk = PIPELINE_ROLE_ALIASES.get(str(rk).strip().lower(), rk)
                if _matches_role_default(rv, role_defaults.get(norm_rk)):
                    merged_roles.pop(norm_rk, None)
                    continue
                merged_roles[norm_rk] = dict(rv)

        ov_path = ver_dir / "ui-overrides.json"
        tmp_ov = _unique_tmp_path(ov_path)
        tmp_ov.write_text(json.dumps({"roles": merged_roles}, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_ov, ov_path)

        cmd = [
            sys.executable,
            str(pipeline_script),
            "run",
            "--repo-root",
            str(project_dir),
            "--version",
            version,
            "--branch",
            branch or f"{version}-spec",
            "--overrides-json",
            str(ov_path),
        ]
        if pr_number:
            cmd.extend(["--pr", str(pr_number)])
        if head_sha:
            cmd.extend(["--head-sha", head_sha])
        if skip_architect:
            cmd.append("--skip-architect")

        runner_log = ver_dir / "pipeline-runner.log"
        fh = runner_log.open("a", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(project_dir),
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                env=_remediation_pass_child_env(),
                start_new_session=True,
                close_fds=True,
            )
        finally:
            fh.close()
        _register_launched_proc(orch_dir, version, "__PIPELINE__", proc)

    try:
        wake_overseer(
            project_id=project_id or project_dir.name,
            project_dir=project_dir,
            orch_dir=orch_dir,
            version=version,
            pr_number=pr_number,
            branch=branch or f"{version}-spec",
            reason="product_manager_pr_grab",
        )
    except Exception:
        pass

    with _CACHE_LOCK:
        _CACHE.clear()
    return HTTPStatus.OK, {
        "started": True,
        "pid": proc.pid,
        "version": version,
        "branch": branch or f"{version}-spec",
        "pr_number": pr_number,
        "log_file": str(runner_log),
    }


def _matches_role_default(
    cfg: dict[str, str],
    default_cfg: dict[str, str] | None,
) -> bool:
    if not isinstance(cfg, dict) or not isinstance(default_cfg, dict) or not default_cfg:
        return False
    for field in ("provider", "model", "thinking"):
        a = str(cfg.get(field) or "").strip()
        b = str(default_cfg.get(field) or "").strip()
        if field == "thinking":
            a, b = a.lower(), b.lower()
        if a != b:
            return False
    return True


def clear_run_overrides(
    orch_dir: Path,
    version: str,
    role_keys: list[str] | set[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Remove per-role overrides (or all overrides when role_keys is None) for a version.

    Cleans both run-overrides.json and ui-overrides.json, unlinking either file if empty.
    Returns (cleared_role_keys, removed_file_names).
    """
    if not version or not VERSION_DIR_RE.match(version):
        return [], []
    ver_dir = orch_dir / version
    if not ver_dir.is_dir():
        return [], []

    target_set: set[str] | None = None
    if role_keys is not None:
        target_set = set()
        for raw_k in role_keys:
            rk = PIPELINE_ROLE_ALIASES.get(str(raw_k).strip().lower())
            if rk:
                target_set.add(rk)
        if not target_set:
            return [], []

    cleared: set[str] = set()
    removed_files: list[str] = []

    with _OVERRIDES_LOCK:
        for fname in ("run-overrides.json", "ui-overrides.json"):
            fp = ver_dir / fname
            if not fp.is_file():
                continue
            existing = safe_read_json(fp)
            if not isinstance(existing, dict):
                fp.unlink(missing_ok=True)
                removed_files.append(fname)
                continue
            roles_map = dict(existing.get("roles") or {}) if isinstance(existing.get("roles"), dict) else {}
            sources_map = dict(existing.get("sources") or {}) if isinstance(existing.get("sources"), dict) else {}
            if target_set is None:
                cleared.update(roles_map.keys())
                cleared.update(sources_map.keys())
                fp.unlink(missing_ok=True)
                removed_files.append(fname)
                continue

            changed = False
            for rk in list(roles_map.keys()):
                norm = PIPELINE_ROLE_ALIASES.get(str(rk).strip().lower(), rk)
                if rk in target_set or norm in target_set:
                    roles_map.pop(rk, None)
                    cleared.add(norm)
                    changed = True
            for rk in list(sources_map.keys()):
                norm = PIPELINE_ROLE_ALIASES.get(str(rk).strip().lower(), rk)
                if rk in target_set or norm in target_set:
                    sources_map.pop(rk, None)
                    cleared.add(norm)
                    changed = True

            if not changed:
                continue

            if not roles_map:
                fp.unlink(missing_ok=True)
                removed_files.append(fname)
            else:
                payload = dict(existing)
                payload["roles"] = roles_map
                if "sources" in existing or fname == "run-overrides.json":
                    payload["sources"] = sources_map
                payload["updated_utc"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                tmp = _unique_tmp_path(fp)
                tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
                os.replace(tmp, fp)

    if cleared or removed_files:
        with _CACHE_LOCK:
            _CACHE.clear()
    return sorted(cleared), removed_files


def _live_role_keys_for_version(orch_dir: Path, version: str) -> set[str]:
    """Return normalized role_keys with an active live process for this version ('*' if pipeline runner is live)."""
    live_roles: set[str] = set()
    stage_to_roles = {
        "PRODUCT-MANAGER": ("product-manager", "pm-cold-review"),
        "PM-COLD-REVIEW": ("pm-cold-review",),
        "SOFTWARE-ARCHITECT": ("software-architect", "architect-cold-review"),
        "ARCHITECT-COLD-REVIEW": ("architect-cold-review",),
        "ORCHESTRATOR": ("orchestrator",),
        "STAGE1-GATES": ("orchestrator",),
        "RELEASE-LOCK": ("orchestrator",),
        "REVIEW-DESIGN": ("designer",),
        "REVIEW-ART": ("art-reviewer",),
        "CODE-REVIEW": ("code-reviewer",),
    }
    ver_dir = orch_dir / version
    sp = safe_read_json(ver_dir / "pipeline-state.json")
    if isinstance(sp, dict):
        rpid = sp.get("runner_pid")
        if sp.get("status") == "running" and isinstance(rpid, int) and rpid > 0 and pid_alive(rpid):
            return {"*"}
        stages = sp.get("stages")
        if isinstance(stages, dict):
            for sid, st_obj in stages.items():
                if not isinstance(st_obj, dict):
                    continue
                pid = st_obj.get("pid")
                if isinstance(pid, int) and pid > 0 and pid_alive(pid):
                    for rk in stage_to_roles.get(str(sid), ()):
                        live_roles.add(rk)
    active_dir = orch_dir / "active"
    if active_dir.is_dir():
        for af in active_dir.glob("*.json"):
            if af.name.endswith(".exit.json"):
                continue
            meta = safe_read_json(af)
            if not isinstance(meta, dict):
                continue
            if not _meta_matches_version(meta, version):
                continue
            pid = meta.get("pid")
            if isinstance(pid, int) and pid > 0 and pid_alive(pid):
                sid = str(meta.get("ticket_id") or af.stem)
                mapped_sid = match_post_impl_stage(sid, version) or sid
                for rk in stage_to_roles.get(mapped_sid, ()):
                    live_roles.add(rk)
                rk = PIPELINE_ROLE_ALIASES.get(str(meta.get("role") or "").strip().lower())
                if rk:
                    live_roles.add(rk)
    orch_key = str(orch_dir.resolve())
    with _LAUNCH_LOCK:
        for (k_orch, k_ver, k_sid), entry in list(_ACTIVE_LAUNCHES.items()):
            if k_orch != orch_key or k_ver != version:
                continue
            pid = entry.get("pid")
            if isinstance(pid, int) and pid > 0 and pid_alive(pid):
                if k_sid == "__PIPELINE__":
                    return {"*"}
                mapped_sid = match_post_impl_stage(k_sid, version) or k_sid
                for rk in stage_to_roles.get(mapped_sid, ()):
                    live_roles.add(rk)
                rk = PIPELINE_ROLE_ALIASES.get(str(entry.get("role") or "").strip().lower())
                if rk:
                    live_roles.add(rk)
    ov_st = safe_read_json(orch_dir / version / "overseer" / "state.json")
    if isinstance(ov_st, dict) and str(ov_st.get("status") or "").lower() in ("awake", "intervening"):
        live_roles.add("overseer")
        live_roles.add("overseer-remediator")
    return live_roles


def clear_stale_run_overrides_on_startup(projects: list[dict[str, Any]]) -> list[str]:
    """On a fresh monitor start, clear stale per-run model overrides for idle stages so pickers adhere to defaults."""
    cleaned: list[str] = []
    for proj in projects:
        if proj.get("local_cloned") is False:
            continue
        orch_raw = proj.get("orch_dir")
        if not orch_raw:
            continue
        orch_dir = Path(orch_raw)
        if not orch_dir.is_dir():
            continue
        for child in sorted(orch_dir.iterdir()):
            if not child.is_dir() or not VERSION_DIR_RE.match(child.name):
                continue
            ov_files = [child / "run-overrides.json", child / "ui-overrides.json"]
            if not any(f.is_file() for f in ov_files):
                continue
            live_roles = _live_role_keys_for_version(orch_dir, child.name)
            if "*" in live_roles:
                continue
            if not live_roles:
                cleared, removed = clear_run_overrides(orch_dir, child.name, role_keys=None)
                if cleared or removed:
                    cleaned.append(f"{proj.get('id', orch_dir.name)}/{child.name}")
            else:
                existing_keys: set[str] = set()
                for fp in ov_files:
                    d = safe_read_json(fp)
                    if isinstance(d, dict) and isinstance(d.get("roles"), dict):
                        existing_keys.update(d["roles"].keys())
                stale_keys = [
                    k for k in existing_keys
                    if PIPELINE_ROLE_ALIASES.get(str(k).strip().lower(), k) not in live_roles
                ]
                if stale_keys:
                    cleared, removed = clear_run_overrides(orch_dir, child.name, role_keys=stale_keys)
                    if cleared or removed:
                        cleaned.append(f"{proj.get('id', orch_dir.name)}/{child.name}")
    return cleaned


def save_run_overrides(
    orch_dir: Path,
    version: str,
    roles_updates: dict[str, Any],
    role_defaults: dict[str, dict[str, str]] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Persist per-role model overrides to Saved/Logs/orchestrator/<version>/run-overrides.json."""
    if not version or not VERSION_DIR_RE.match(version):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid version: {version}"}
    if not isinstance(roles_updates, dict) or not roles_updates:
        return HTTPStatus.BAD_REQUEST, {"error": "Expected non-empty roles object"}

    ver_dir = orch_dir / version
    ver_dir.mkdir(parents=True, exist_ok=True)
    ov_path = ver_dir / "run-overrides.json"

    with _OVERRIDES_LOCK:
        existing = safe_read_json(ov_path) or {}
        roles_map: dict[str, dict[str, str]] = dict(existing.get("roles") or {}) if isinstance(existing, dict) else {}
        sources_map: dict[str, str] = dict(existing.get("sources") or {}) if isinstance(existing, dict) else {}

        updated_keys: list[str] = []
        cleared_keys: list[str] = []
        for raw_k, raw_v in roles_updates.items():
            rk = PIPELINE_ROLE_ALIASES.get(str(raw_k).strip().lower())
            if not rk or not isinstance(raw_v, dict):
                continue
            cur = dict(roles_map.get(rk) or (role_defaults.get(rk) if isinstance(role_defaults, dict) else None) or {})
            for field in ("provider", "model", "thinking"):
                val = str(raw_v.get(field) or "").strip()
                if val:
                    if field == "thinking" and val.lower() not in VALID_THINKING_LEVELS:
                        return HTTPStatus.BAD_REQUEST, {
                            "error": f"Invalid thinking level '{val}' for {rk}. Valid: {', '.join(VALID_THINKING_LEVELS)}"
                        }
                    cur[field] = val.lower() if field == "thinking" else val
            if cur:
                if isinstance(role_defaults, dict) and _matches_role_default(cur, role_defaults.get(rk)):
                    roles_map.pop(rk, None)
                    sources_map.pop(rk, None)
                    cleared_keys.append(rk)
                    updated_keys.append(rk)
                else:
                    roles_map[rk] = cur
                    sources_map[rk] = "custom"
                    updated_keys.append(rk)

        if not updated_keys:
            return HTTPStatus.BAD_REQUEST, {"error": "No valid role overrides supplied"}

        if not roles_map:
            ov_path.unlink(missing_ok=True)
        else:
            payload = {
                "version": version,
                "updated_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "roles": roles_map,
                "sources": sources_map,
            }
            tmp = _unique_tmp_path(ov_path)
            tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, ov_path)

    with _CACHE_LOCK:
        _CACHE.clear()
    return HTTPStatus.OK, {
        "saved": True,
        "version": version,
        "updated": updated_keys,
        "cleared": cleared_keys,
        "roles": roles_map,
        "sources": sources_map,
    }


def _terminate_pgid_or_pid(pgid: Any, pid: Any) -> bool:
    """Terminate a child process group (SIGTERM -> brief wait -> SIGKILL)."""
    pgid_i = pgid if isinstance(pgid, int) and pgid > 0 else None
    pid_i = pid if isinstance(pid, int) and pid > 0 else None
    if pgid_i is None and pid_i is None:
        return False
    my_pid = os.getpid()
    try:
        my_pgid = os.getpgid(my_pid)
    except OSError:
        my_pgid = my_pid
    if pid_i == my_pid:
        return False
    if pgid_i == my_pgid:
        pgid_i = None
        if pid_i is None:
            return False

    sent = False
    for sig in (signal.SIGTERM, signal.SIGKILL):
        alive_now = False
        if pgid_i is not None:
            try:
                os.killpg(pgid_i, sig)
                sent = True
                alive_now = True
            except (ProcessLookupError, PermissionError, OSError):
                pass
        if pid_i is not None and pid_alive(pid_i):
            try:
                os.kill(pid_i, sig)
                sent = True
                alive_now = True
            except (ProcessLookupError, PermissionError, OSError):
                pass
        if not alive_now or sig == signal.SIGKILL:
            break
        for _ in range(10):
            pg_alive = False
            if pgid_i is not None:
                try:
                    os.killpg(pgid_i, 0)
                    pg_alive = True
                except ProcessLookupError:
                    pg_alive = False
                except (PermissionError, OSError):
                    pg_alive = True
            p_alive = bool(pid_i is not None and pid_alive(pid_i))
            if not pg_alive and not p_alive:
                break
            time.sleep(0.15)
    return sent


def _terminate_active_files(
    orch_dir: Path,
    stage_ids: set[str] | None = None,
    version: str | None = None,
) -> list[str]:
    """Ensure active/<tid>.json processes are terminated and replaced with .exit.json markers."""
    active_dir = orch_dir / "active"
    stopped_ids: list[str] = []
    if not active_dir.is_dir():
        return stopped_ids
    done_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for mf in sorted(active_dir.glob("*.json")):
        if mf.name.endswith(".exit.json"):
            continue
        meta = safe_read_json(mf)
        if not isinstance(meta, dict):
            continue
        tid = str(meta.get("ticket_id") or mf.stem)
        if stage_ids is not None and tid not in stage_ids and mf.stem not in stage_ids:
            continue
        if version and not _meta_matches_version(meta, version):
            continue
        _terminate_pgid_or_pid(meta.get("pgid"), meta.get("pid"))
        log_file = str(meta.get("log_file") or "")
        already_exited = False
        if log_file and Path(log_file).is_file():
            try:
                tail = safe_read_tail(Path(log_file), max_lines=20)
                if EXIT_FOOTER_RE.search(tail):
                    already_exited = True
                else:
                    with Path(log_file).open("a", encoding="utf-8") as fh:
                        fh.write(f"\n=== ORCHESTRATOR CHILD EXIT code=-15 utc={done_utc} ===\n")
            except OSError:
                pass
        exit_path = active_dir / f"{tid}.exit.json"
        try:
            if not already_exited or not exit_path.is_file():
                tmp = _unique_tmp_path(exit_path)
                exit_payload: dict[str, Any] = {
                    "run_id": str(meta.get("run_id") or tid),
                    "exit_code": -15,
                    "completed_utc": done_utc,
                    "log_file": log_file,
                    "stopped_by_user": True,
                }
                meta_ver = str(meta.get("version") or version or "").strip()
                if meta_ver:
                    exit_payload["version"] = meta_ver
                meta_br = str(meta.get("branch") or "").strip()
                if meta_br:
                    exit_payload["branch"] = meta_br
                tmp.write_text(json.dumps(exit_payload, indent=2) + "\n", encoding="utf-8")
                os.replace(tmp, exit_path)
            mf.unlink(missing_ok=True)
        except OSError:
            pass
        stopped_ids.append(tid)
    return stopped_ids


def _stage_reset_id_set(stage_id: str, version: str) -> list[str]:
    ids = [stage_id]
    if stage_id == "PRODUCT-MANAGER":
        ids.append("PM-COLD-REVIEW")
    elif stage_id == "SOFTWARE-ARCHITECT":
        ids.append("ARCHITECT-COLD-REVIEW")
    elif stage_id == "REVIEW-DESIGN":
        ids.extend([f"DESIGN-REVIEW-{version}", f"REVIEW-DESIGN-{version}", "DESIGN-REVIEW"])
    elif stage_id == "REVIEW-ART":
        ids.extend([f"ART-REVIEW-{version}", f"REVIEW-ART-{version}", "ART-REVIEW"])
    elif stage_id == "CODE-REVIEW":
        ids.append(f"CODE-REVIEW-{version}")
    elif stage_id == "STAGE1-GATES":
        ids.extend([f"QUALITY-GATES-{version}", f"STAGE1-GATES-{version}", "QUALITY-GATES"])
    elif stage_id == "RELEASE-LOCK":
        ids.extend([f"RELEASE-LOCK-{version}", f"RELEASE-GATE-{version}", "RELEASE-GATE"])
    return ids


def _terminate_pid_tree(pid: int) -> bool:
    """Terminate a process and its process group (when isolated from this server's PGID)."""
    if pid <= 0:
        return False
    pgid: int | None = None
    try:
        cand_pgid = os.getpgid(pid)
        if cand_pgid > 0 and cand_pgid != os.getpgid(os.getpid()):
            pgid = cand_pgid
    except OSError:
        pgid = None
    return _terminate_pgid_or_pid(pgid, pid)


def _parse_pipeline_cli_tokens(cmd: str) -> tuple[str, dict[str, str], str] | None:
    """Parse a `pipeline.py` command line into `(subcommand, flags_map, script_token)` using exact tokens."""
    if "pipeline.py" not in cmd:
        return None
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()
    script_idx = -1
    for i, tok in enumerate(tokens):
        if tok == "pipeline.py" or tok.endswith("/pipeline.py") or tok.endswith("\\pipeline.py"):
            script_idx = i
            break
    if script_idx < 0 or script_idx + 1 >= len(tokens):
        return None
    subcmd = tokens[script_idx + 1]
    flags: dict[str, str] = {}
    i = script_idx + 2
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("--"):
            if "=" in tok:
                k, v = tok.split("=", 1)
                flags[k] = v
            elif i + 1 < len(tokens) and not tokens[i + 1].startswith("--"):
                flags[tok] = tokens[i + 1]
                i += 1
            else:
                flags[tok] = "1"
        i += 1
    return subcmd, flags, tokens[script_idx]


def _is_runner_moved_past_stage(
    pipeline_state: dict[str, Any] | None,
    stage_id: str,
    pid: int | None,
) -> bool:
    """Return True when `pid` is the pipeline runner recorded in `pipeline_state` and `stage_id` is already terminal.

    `pipeline.py stage-start --stage <STAGE>` (and `pipeline.py run`) stays alive in the same runner
    process when handing off to downstream stages (e.g. SOFTWARE-ARCHITECT -> ORCHESTRATOR). Checking
    `runner_pid == pid` avoids marking a completed/skipped/failed stage as running while preserving
    the startup window when a brand-new runner PID is spawned to re-run that stage.
    """
    if not isinstance(pipeline_state, dict) or not isinstance(pid, int) or pid <= 0:
        return False
    if stage_id not in ("PRODUCT-MANAGER", "SOFTWARE-ARCHITECT", "ORCHESTRATOR", "RELEASE-LOCK"):
        return False
    runner_pid = pipeline_state.get("runner_pid")
    if not isinstance(runner_pid, int) or runner_pid != pid:
        return False
    stages = pipeline_state.get("stages") or {}
    st_obj = stages.get(stage_id)
    if not isinstance(st_obj, dict):
        return False
    return str(st_obj.get("status") or "") in ("completed", "skipped", "failed")


def _find_live_ps_stage_pid(
    project_dir: Path | None,
    version: str,
    stage_id: str,
    live_procs: list[dict[str, Any]] | None = None,
    pipeline_state: dict[str, Any] | None = None,
) -> int | None:
    """Detect a running `pipeline.py stage-start` / `pipeline.py run` process matching exact `(project, version, stage_id)`."""
    if not version:
        return None
    procs = live_procs if live_procs is not None else get_live_processes(project_dir.name if project_dir else "")
    if not procs:
        return None
    repo_resolved = str(project_dir.resolve()) if project_dir is not None else ""
    repo_raw = str(project_dir) if project_dir is not None else ""
    stage_aliases = set(_stage_reset_id_set(stage_id, version))
    pm_terminal = False
    if stage_id == "PRODUCT-MANAGER" and isinstance(pipeline_state, dict):
        pm_st = str(((pipeline_state.get("stages") or {}).get("PRODUCT-MANAGER") or {}).get("status") or "")
        pm_terminal = pm_st in ("completed", "skipped", "failed")

    for p in procs:
        cmd = str(p.get("_full_cmd") or p.get("cmd") or "")
        parsed = _parse_pipeline_cli_tokens(cmd)
        if parsed is None:
            continue
        subcmd, flags, script_tok = parsed
        if subcmd not in ("stage-start", "run"):
            continue
        if flags.get("--version") != version:
            continue
        if repo_raw:
            flag_root = flags.get("--repo-root") or ""
            matched_repo = False
            if flag_root:
                try:
                    matched_repo = (flag_root == repo_raw) or (str(Path(flag_root).resolve()) == repo_resolved)
                except OSError:
                    matched_repo = flag_root == repo_raw
            else:
                try:
                    script_p = Path(script_tok).resolve()
                    matched_repo = str(script_p).startswith(repo_resolved + os.sep)
                except OSError:
                    matched_repo = False
            if not matched_repo:
                continue

        is_match = False
        if subcmd == "stage-start":
            is_match = flags.get("--stage") in stage_aliases
        elif subcmd == "run":
            if stage_id == "PRODUCT-MANAGER" and not pm_terminal and "--skip-pm" not in flags:
                is_match = True
            elif stage_id in ("SOFTWARE-ARCHITECT", "ORCHESTRATOR", "RELEASE-LOCK") and isinstance(pipeline_state, dict):
                st_dict = (pipeline_state.get("stages") or {}).get(stage_id)
                st_val = str((st_dict or {}).get("status") or "").lower()
                phase = str(pipeline_state.get("phase") or "").upper().replace("_", "-")
                if st_val == "running" or (phase == stage_id and st_val not in ("completed", "skipped", "failed")):
                    is_match = True
        if is_match:
            pid = p.get("pid")
            if isinstance(pid, int) and pid > 0 and pid_alive(pid):
                if _is_runner_moved_past_stage(pipeline_state, stage_id, pid):
                    continue
                return pid
    return None


def _find_live_stage_pid(
    orch_dir: Path,
    version: str,
    stage_id: str,
    project_dir: Path | None = None,
    check_ps: bool = False,
) -> int | None:
    """Return a live PID if `stage_id` (or its mapped alias / nested cold review / active runner) is already running."""
    check_ids = _stage_reset_id_set(stage_id, version)

    launch_check_ids = list(check_ids)
    if stage_id in ("PRODUCT-MANAGER", "SOFTWARE-ARCHITECT", "ORCHESTRATOR", "RELEASE-LOCK"):
        launch_check_ids.append("__PIPELINE__")
    if stage_id == "RELEASE-LOCK":
        launch_check_ids.append("ORCHESTRATOR")
    elif stage_id == "ORCHESTRATOR":
        launch_check_ids.append("RELEASE-LOCK")

    launched_pid = _get_live_launched_pid(orch_dir, version, launch_check_ids)
    if launched_pid is not None:
        return launched_pid

    active_dir = orch_dir / "active"
    if active_dir.is_dir():
        active_check_ids = list(check_ids)
        if stage_id == "RELEASE-LOCK" and "ORCHESTRATOR" not in active_check_ids:
            active_check_ids.append("ORCHESTRATOR")
        for sid in active_check_ids:
            meta = safe_read_json(active_dir / f"{sid}.json")
            if isinstance(meta, dict) and _meta_matches_version(meta, version):
                pid = meta.get("pid")
                if isinstance(pid, int) and pid > 0 and pid_alive(pid):
                    return pid

    pstate = safe_read_json(orch_dir / version / "pipeline-state.json")
    if isinstance(pstate, dict):
        stages = pstate.get("stages") or {}
        state_check_ids = list(check_ids)
        if stage_id == "RELEASE-LOCK" and "ORCHESTRATOR" not in state_check_ids:
            state_check_ids.append("ORCHESTRATOR")
        for sid in state_check_ids:
            st_obj = stages.get(sid)
            if isinstance(st_obj, dict) and st_obj.get("status") == "running":
                pid = st_obj.get("pid")
                if isinstance(pid, int) and pid > 0 and pid_alive(pid):
                    return pid
        if pstate.get("status") == "running" and stage_id in ("PRODUCT-MANAGER", "SOFTWARE-ARCHITECT", "ORCHESTRATOR", "RELEASE-LOCK"):
            rpid = pstate.get("runner_pid")
            if isinstance(rpid, int) and rpid > 0 and pid_alive(rpid):
                return rpid

    if check_ps:
        ps_pid = _find_live_ps_stage_pid(project_dir, version, stage_id, pipeline_state=pstate if isinstance(pstate, dict) else None)
        if ps_pid is not None:
            return ps_pid
    return None


def _role_keys_for_stage(
    project_dir: Path,
    orch_dir: Path,
    version: str,
    stage_id: str,
    role: str = "",
) -> list[str]:
    """Resolve the role override key(s) associated with a stage (including nested cold-review stages)."""
    stage_map = {
        "PRODUCT-MANAGER": ["product-manager", "pm-cold-review"],
        "PM-COLD-REVIEW": ["pm-cold-review"],
        "SOFTWARE-ARCHITECT": ["software-architect", "architect-cold-review"],
        "ARCHITECT-COLD-REVIEW": ["architect-cold-review"],
        "ORCHESTRATOR": ["orchestrator"],
        "STAGE1-GATES": [],
        "RELEASE-LOCK": [],
        "REVIEW-DESIGN": ["designer"],
        "REVIEW-ART": ["art-reviewer"],
        "CODE-REVIEW": ["code-reviewer"],
    }
    keys: list[str] = list(stage_map.get(stage_id, []))
    if role:
        rk = PIPELINE_ROLE_ALIASES.get(str(role).strip().lower())
        if rk and rk not in keys:
            keys.append(rk)
    if not keys and project_dir.is_dir():
        # Fall back to technical spec ticket owner lookup for execution tickets when role wasn't explicitly passed
        try:
            wts = get_worktrees(project_dir) if is_git_repo(project_dir) else []
            _, spec_text = read_tech_spec_text(project_dir, wts, version)
            spec_tickets, _ = parse_tech_spec(spec_text)
            for t in spec_tickets:
                if t.get("id") == stage_id:
                    rk = PIPELINE_ROLE_ALIASES.get(str(t.get("owner") or "").strip().lower())
                    if rk:
                        keys.append(rk)
                    break
        except Exception:
            pass
    return keys


def _reset_dispatches(orch_dir: Path, version: str, stage_id: str) -> list[dict[str, Any]]:
    """Capture identifiers before either the toolkit or fallback removes the logs."""
    records = []
    for sid in _stage_reset_id_set(stage_id, version):
        active = safe_read_json(orch_dir / "active" / f"{sid}.json")
        if not isinstance(active, dict) or not _meta_matches_version(active, version):
            active = {}
        for path in (orch_dir / version).glob(f"{sid}*.log"):
            if not path.is_file() or path.is_symlink():
                continue
            try:
                run = parse_log_metadata(path, orch_dir)
            except OSError:
                continue
            if run["ticket_id"] != sid:
                continue
            record = {k: run[k] for k in ("ticket_id", "run_id", "dispatch_utc", "rel_path", "exit_code", "attempt")}
            act = active if active.get("run_id") == run["run_id"] else {}
            prompt = _remediation_prompt(orch_dir, version, sid, run, exact=True)
            record.update(_remediation_lineage(sid, act, [run], prompt))
            records.append(record)
    return records


def _reset_stage_fallback(
    project_dir: Path,
    orch_dir: Path,
    version: str,
    stage_id: str,
    role: str = "",
) -> dict[str, Any]:
    """Server-side fallback to reset a stage/ticket to pre-run state even on older repo branches."""
    ids = _stage_reset_id_set(stage_id, version)
    id_set = set(ids)
    removed_files: list[str] = []
    removed_worktrees: list[str] = []
    cleared_overrides: list[str] = []

    # 1. Stop active processes & remove version-matching active/<id>.json + active/<id>.exit.json
    launch_kill_ids = set(id_set)
    if stage_id in ("PRODUCT-MANAGER", "SOFTWARE-ARCHITECT", "ORCHESTRATOR"):
        launch_kill_ids.add("__PIPELINE__")
    _terminate_launched_procs(orch_dir, version=version, stage_ids=launch_kill_ids)
    _terminate_active_files(orch_dir, stage_ids=id_set, version=version)
    ps_pid = _find_live_ps_stage_pid(project_dir, version, stage_id)
    if ps_pid is not None:
        _terminate_pid_tree(ps_pid)
    active_dir = orch_dir / "active"
    if active_dir.is_dir():
        for sid in ids:
            for fname in (f"{sid}.json", f"{sid}.exit.json"):
                fp = active_dir / fname
                if not fp.is_file():
                    continue
                fmeta = safe_read_json(fp)
                if isinstance(fmeta, dict) and not _meta_matches_version(fmeta, version):
                    continue
                fp.unlink(missing_ok=True)
                removed_files.append(f"active/{fname}")

    # 2. Reset pipeline-state.json entry if present
    ver_dir = orch_dir / version
    sp = ver_dir / "pipeline-state.json"
    if sp.is_file():
        state = safe_read_json(sp)
        if isinstance(state, dict) and isinstance(state.get("stages"), dict):
            stages = state["stages"]
            stage_was_running = any(
                isinstance(stages.get(sid), dict) and stages[sid].get("status") == "running" for sid in ids
            )
            mutated_state = False
            for sid in ids:
                st_obj = stages.get(sid)
                if isinstance(st_obj, dict) and (
                    st_obj.get("status") != "pending" or st_obj.get("pid") or st_obj.get("log_file") or st_obj.get("run_id")
                ):
                    mutated_state = True
                    _terminate_pgid_or_pid(st_obj.get("pgid"), st_obj.get("pid"))
                    st_obj["status"] = "pending"
                    st_obj["pid"] = None
                    st_obj["pgid"] = None
                    st_obj["log_file"] = ""
                    st_obj["exit_code"] = None
                    if "handoff_note" in st_obj:
                        st_obj["handoff_note"] = ""
                    if "run_id" in st_obj:
                        st_obj["run_id"] = ""
            if mutated_state:
                rpid = state.get("runner_pid")
                if stage_was_running and isinstance(rpid, int) and rpid > 0 and pid_alive(rpid):
                    _terminate_pid_tree(rpid)
                    state["runner_pid"] = None
                any_progressed = any(
                    isinstance(v, dict) and v.get("status") not in ("pending", "", None)
                    for v in stages.values()
                )
                if not any_progressed:
                    sp.unlink(missing_ok=True)
                    removed_files.append(sp.name)
                else:
                    if state.get("status") in ("failed", "stopped") or stage_was_running:
                        state["status"] = "stopped"
                        state["error"] = ""
                    state["updated_utc"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    tmp = _unique_tmp_path(sp)
                    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
                    os.replace(tmp, sp)

    # 3. Remove stage logs, prompts, briefs (exact ticket-ID matching to avoid prefix collisions)
    if ver_dir.is_dir():
        for sid in ids:
            sid_esc = re.escape(sid)
            ts_log_re = re.compile(rf"^{sid_esc}-\d{{8}}-\d{{6}}(?:-[A-Za-z0-9]+)?\.log$")
            ts_prompt_re = re.compile(rf"^{sid_esc}-(?:\d{{8}}-\d{{6}}|\d+)(?:\b|[-.])")
            for pat in (f"{sid}-*.log", f"{sid}.log", f"stage-action-{sid}.log"):
                for fp in ver_dir.glob(pat):
                    if not fp.is_file():
                        continue
                    if fp.name not in (f"{sid}.log", f"stage-action-{sid}.log") and not ts_log_re.match(fp.name):
                        try:
                            if parse_log_metadata(fp, orch_dir).get("ticket_id") != sid:
                                continue
                        except OSError:
                            continue
                    fp.unlink(missing_ok=True)
                    removed_files.append(fp.name)
            prompts_dir = ver_dir / "prompts"
            if prompts_dir.is_dir():
                for fp in prompts_dir.glob(f"{sid}-*"):
                    if fp.is_file() and ts_prompt_re.match(fp.name):
                        fp.unlink(missing_ok=True)
                        removed_files.append(f"prompts/{fp.name}")
            briefs_dir = ver_dir / "briefs"
            if briefs_dir.is_dir():
                for fp in briefs_dir.glob(f"{sid}.*"):
                    if fp.is_file():
                        fp.unlink(missing_ok=True)
                        removed_files.append(f"briefs/{fp.name}")

    # 4. Clean up isolated ticket/spec/review worktrees & unmerged stage branches
    if is_git_repo(project_dir):
        if stage_id in ("PRODUCT-MANAGER", "SOFTWARE-ARCHITECT"):
            other = "SOFTWARE-ARCHITECT" if stage_id == "PRODUCT-MANAGER" else "PRODUCT-MANAGER"
            if _find_live_stage_pid(orch_dir, version, other) is None:
                spec_cands: list[Path] = []
                for wt in get_worktrees(project_dir):
                    if wt.get("path") and str(wt.get("branch") or "") == f"{version}-spec":
                        wp = Path(wt["path"]).resolve()
                        if wp != project_dir.resolve() and wp not in spec_cands:
                            spec_cands.append(wp)
                wt_prefix = str((get_project_profile(project_dir).get("project") or {}).get("short_prefix") or "proj")
                legacy_spec_wt = (project_dir.parent / f"{wt_prefix}-{version}-spec").resolve()
                if legacy_spec_wt.exists() and legacy_spec_wt != project_dir.resolve() and legacy_spec_wt not in spec_cands:
                    spec_cands.append(legacy_spec_wt)
                for spec_wt in spec_cands:
                    if spec_wt.exists() and spec_wt != project_dir.resolve():
                        run_cmd(["git", "-C", str(project_dir), "worktree", "remove", "--force", str(spec_wt)], timeout=90.0)
                        if spec_wt.exists():
                            shutil.rmtree(spec_wt, ignore_errors=True)
                        removed_worktrees.append(str(spec_wt))
                if spec_cands:
                    run_cmd(["git", "-C", str(project_dir), "worktree", "prune"], timeout=15.0)
        elif stage_id not in ("ORCHESTRATOR", "RELEASE-LOCK"):
            branch_names = {f"{version}-impl-{sid}" for sid in ids}
            if stage_id == "CODE-REVIEW":
                branch_names.add(f"{version}-impl-code-review")
            protected_branches = {"main", "master", f"{version}-spec", f"{version}-impl"}
            all_wts = get_worktrees(project_dir)
            wt_branch_by_path: dict[Path, str] = {}
            for wt in all_wts:
                if wt.get("path"):
                    wt_branch_by_path[Path(wt["path"]).resolve()] = str(wt.get("branch") or "")
            wt_prefix = str((get_project_profile(project_dir).get("project") or {}).get("short_prefix") or "proj")
            wt_cands: list[Path] = []
            for sid in ids:
                cand = (project_dir.parent / f"{wt_prefix}-{sid}").resolve()
                if cand == project_dir.resolve() or cand in wt_cands:
                    continue
                # Guard: never delete an unversioned worktree currently checked out on another version's branch
                cand_br = wt_branch_by_path.get(cand, "")
                cand_ver = _extract_version_from_text(cand_br) if cand_br else None
                if cand_ver and cand_ver != version:
                    continue
                wt_cands.append(cand)
            for wp, wbr in wt_branch_by_path.items():
                if wbr in branch_names and wp != project_dir.resolve() and wp not in wt_cands:
                    wt_cands.append(wp)
            for wp in wt_cands:
                if wp.exists() and wp != project_dir.resolve():
                    run_cmd(["git", "-C", str(project_dir), "worktree", "remove", "--force", str(wp)], timeout=90.0)
                    if wp.exists():
                        shutil.rmtree(wp, ignore_errors=True)
                    removed_worktrees.append(str(wp))
            run_cmd(["git", "-C", str(project_dir), "worktree", "prune"], timeout=15.0)
            for bname in sorted(branch_names):
                if bname not in protected_branches:
                    run_cmd(["git", "-C", str(project_dir), "branch", "-D", bname], timeout=15.0)

    # 5. Clear any per-run model overrides for this stage (and nested cold-review stage) back to defaults
    role_keys = _role_keys_for_stage(project_dir, orch_dir, version, stage_id, role=role)
    if role_keys:
        ov_cleared, ov_removed = clear_run_overrides(orch_dir, version, role_keys=role_keys)
        cleared_overrides.extend(ov_cleared)
        removed_files.extend(ov_removed)

    return {
        "reset": True,
        "version": version,
        "stage": stage_id,
        "removed_files": removed_files,
        "removed_worktrees": removed_worktrees,
        "cleared_overrides": sorted(set(cleared_overrides)),
    }


def run_stage_action(
    project_dir: Path,
    orch_dir: Path,
    version: str,
    stage_id: str,
    action: str,
    branch: str = "",
    pr_number: int | None = None,
    role: str = "",
    provider: str = "",
    model: str = "",
    thinking: str = "",
    project_id: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Execute Start, Stop, or Resume for an individual pipeline stage."""
    pipeline_script = _resolve_pipeline_script(project_dir)
    if pipeline_script is None or not pipeline_script.is_file():
        return HTTPStatus.BAD_REQUEST, {"error": f"Pipeline runner not found for {project_dir}"}
    if not version or not VERSION_DIR_RE.match(version):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid version: {version}"}
    if action not in ("start", "stop", "resume", "reset"):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid stage action: {action}"}
    if not stage_id or not re.fullmatch(r"[A-Za-z0-9._-]+", stage_id):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid stage_id: {stage_id}"}
    for field_name, field_val in (("branch", branch), ("role", role), ("provider", provider), ("model", model), ("thinking", thinking)):
        if not _valid_cli_value(field_val):
            return HTTPStatus.BAD_REQUEST, {"error": f"Invalid {field_name}: {field_val}"}

    post_stage = match_post_impl_stage(stage_id.replace("_", "-"), version)
    if post_stage:
        stage_id = post_stage

    if action == "reset":
        reset_key = (str(orch_dir.resolve()), version, stage_id)
        with _LAUNCH_LOCK:
            _RESETTING_STAGES.add(reset_key)
        try:
            # Keep a durable fence even if the toolkit deletes all logs for a
            # remediation. A missing reset ticket is not a successful retry.
            reset_dir = orch_dir / version / ".monitor-resets"
            reset_dir.mkdir(parents=True, exist_ok=True)
            (reset_dir / f"{stage_id}.reset").touch()
            dispatches = _reset_dispatches(orch_dir, version, stage_id)
            proc: subprocess.CompletedProcess[str] | None = None
            try:
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(pipeline_script),
                        "stage-reset",
                        "--repo-root",
                        str(project_dir),
                        "--version",
                        version,
                        "--stage",
                        stage_id,
                    ],
                    cwd=str(project_dir),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=90,
                    check=False,
                )
            except (subprocess.TimeoutExpired, OSError):
                proc = None
            data: dict[str, Any] = {}
            if proc is not None and proc.returncode == 0:
                try:
                    parsed = json.loads(proc.stdout)
                    if isinstance(parsed, dict):
                        data = parsed
                except json.JSONDecodeError:
                    pass
            # Run server-side fallback sweep for any leftover artifacts (handles stubs, older branches,
            # or timeouts) while preserving pipeline.py's reset state when already updated.
            fb = _reset_stage_fallback(project_dir, orch_dir, version, stage_id, role=role)
            if not data:
                data = fb
            else:
                data["removed_files"] = sorted(set((data.get("removed_files") or []) + (fb.get("removed_files") or [])))
                data["removed_worktrees"] = sorted(set((data.get("removed_worktrees") or []) + (fb.get("removed_worktrees") or [])))
                data["cleared_overrides"] = sorted(set((data.get("cleared_overrides") or []) + (fb.get("cleared_overrides") or [])))
            data["reset"] = True
            data["action"] = "reset"
            # History is separate from live dispatch logs and never participates in gating.
            removed = [r for r in dispatches if not (orch_dir / r["rel_path"]).exists()]
            if removed:
                utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                try:
                    history = orch_dir / version / "monitor-resets.jsonl"
                    history.parent.mkdir(parents=True, exist_ok=True)
                    with history.open("a", encoding="utf-8") as fh:
                        for r in removed:
                            fh.write(json.dumps({**r, "reset_utc": utc, "stage": stage_id}) + "\n")
                except OSError as exc:
                    data["history_warning"] = f"Could not record reset history: {exc}"
            with _CACHE_LOCK:
                _CACHE.clear()
            if stage_id in PRIMARY_AUTO_START_STAGES and stage_id != "PRODUCT-MANAGER":
                sup_tok = _capture_handoff_upstream_token(project_dir, orch_dir, version, stage_id)
                if sup_tok is not None:
                    with _AUTO_START_LOCK:
                        _AUTO_START_STATE.setdefault("reset_suppressed", {})[reset_key] = sup_tok
                        stages_copy = dict(_AUTO_START_STATE.get("stages") or {})
                        sup_copy = dict(_AUTO_START_STATE.get("reset_suppressed") or {})
                    _save_persisted_auto_start_stages(stages_copy, reset_suppressed=sup_copy)
            return HTTPStatus.OK, data
        finally:
            with _LAUNCH_LOCK:
                _RESETTING_STAGES.discard(reset_key)

    if action == "stop":
        proc = None
        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    str(pipeline_script),
                    "stage-stop",
                    "--repo-root",
                    str(project_dir),
                    "--version",
                    version,
                    "--stage",
                    stage_id,
                ],
                cwd=str(project_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            proc = None
        # Safety net runs even if pipeline.py stage-stop failed (older branch / startup window / STAGE1-GATES)
        cleanup_ids = set(_stage_reset_id_set(stage_id, version))
        if stage_id in ("PRODUCT-MANAGER", "SOFTWARE-ARCHITECT", "ORCHESTRATOR"):
            cleanup_ids.add("__PIPELINE__")
        launched_stopped = _terminate_launched_procs(orch_dir, version=version, stage_ids=cleanup_ids)
        extra_stopped = _terminate_active_files(orch_dir, stage_ids=cleanup_ids, version=version)
        ps_pid = _find_live_ps_stage_pid(project_dir, version, stage_id)
        if ps_pid is not None and _terminate_pid_tree(ps_pid):
            launched_stopped.append(stage_id)
        pstate = safe_read_json(orch_dir / version / "pipeline-state.json")
        if isinstance(pstate, dict) and isinstance(pstate.get("stages"), dict):
            for sid in cleanup_ids:
                st_obj = pstate["stages"].get(sid)
                if isinstance(st_obj, dict) and st_obj.get("status") == "running":
                    if _terminate_pgid_or_pid(st_obj.get("pgid"), st_obj.get("pid")):
                        launched_stopped.append(sid)
        with _CACHE_LOCK:
            _CACHE.clear()
        if (proc is None or proc.returncode != 0) and not extra_stopped and not launched_stopped:
            err_msg = (
                "Stage stop timed out"
                if proc is None
                else (proc.stderr.strip() or proc.stdout.strip() or "Stage stop failed")
            )
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": err_msg}
        try:
            data = json.loads(proc.stdout) if proc is not None else {}
            if not isinstance(data, dict) or not data:
                data = {"stopped": True, "version": version, "stage": stage_id}
        except json.JSONDecodeError:
            data = {"stopped": True, "version": version, "stage": stage_id}
        if extra_stopped or launched_stopped:
            data["stopped"] = True
            if extra_stopped:
                data["cleaned_active"] = extra_stopped
            if launched_stopped:
                data["stopped_launched"] = sorted(set(launched_stopped))
        data["action"] = "stop"
        return HTTPStatus.OK, data

    # action in ("start", "resume"): perform potentially slow `ps` probe outside _LAUNCH_LOCK,
    # then perform atomic fast check-and-spawn under _LAUNCH_LOCK.
    role_defaults = get_role_defaults(project_dir)
    norm_role = PIPELINE_ROLE_ALIASES.get(role.strip().lower()) if role else None
    req_cfg = {
        k: (v.lower() if k == "thinking" else v)
        for k, v in (("provider", provider), ("model", model), ("thinking", thinking))
        if v
    }
    matches_default = bool(norm_role and req_cfg and _matches_role_default(req_cfg, role_defaults.get(norm_role)))

    ps_pstate = safe_read_json(orch_dir / version / "pipeline-state.json")
    ps_live_pid = _find_live_ps_stage_pid(
        project_dir,
        version,
        stage_id,
        pipeline_state=ps_pstate if isinstance(ps_pstate, dict) else None,
    )
    if ps_live_pid is not None:
        return HTTPStatus.CONFLICT, {
            "error": f"Stage {stage_id} is already running (PID {ps_live_pid}). Stop it first before starting again.",
            "already_running": True,
            "pid": ps_live_pid,
            "stage": stage_id,
            "version": version,
        }

    # Recollect outside the launch lock. Neither the UI cache nor a watcher
    # decision is authorization to start (or resume) a review/release.
    gate = None
    if post_stage:
        try:
            evidence = _handoff_files(orch_dir, version, stage_id=stage_id)
            state = collect_state(project_dir, project_id or project_dir.name, [], requested_version=version,
                                  explicit_orch_rel=str(orch_dir.resolve()), fresh=True)
            if state["project"]["version"] == version:
                gate = next((n for n in state["nodes"] if n["kind"] == "milestone" and n["id"] == stage_id), None)
        except Exception:
            return HTTPStatus.CONFLICT, {"error": f"Cannot verify prerequisites for {stage_id}"}

    with _LAUNCH_LOCK:
        if any(key[:2] == (str(orch_dir.resolve()), version) for key in _RESETTING_STAGES):
            return HTTPStatus.CONFLICT, {"error": f"Stage reset is in progress for {version}. Retry once reset completes."}
        live_pid = _find_live_stage_pid(orch_dir, version, stage_id, project_dir=project_dir, check_ps=False)
        if live_pid is not None:
            return HTTPStatus.CONFLICT, {
                "error": f"Stage {stage_id} is already running (PID {live_pid}). Stop it first before starting again.",
                "already_running": True,
                "pid": live_pid,
                "stage": stage_id,
                "version": version,
            }

        if post_stage:
            try:
                valid = (
                    gate and gate["prereqs_met"] and gate["status"] in ("ready", "failed")
                    and (not branch or branch == gate["launch_branch"])
                    and not any(key[:2] == (str(orch_dir.resolve()), version) for key in _RESETTING_STAGES)
                    and run_cmd(["git", "-C", str(project_dir), "rev-parse", "--verify",
                                 f"refs/heads/{version}-impl"]).strip() == gate["integration_sha"]
                    and evidence == _handoff_files(orch_dir, version, stage_id=stage_id)
                )
            except OSError:
                valid = False
            if not valid:
                return HTTPStatus.CONFLICT, {"error": f"{stage_id}: current integration or prerequisites not verified"}
            branch = gate["launch_branch"]

        # Persist custom overrides, or clear any stale custom override when user explicitly selected the role default.
        if role and req_cfg:
            if not matches_default:
                save_run_overrides(
                    orch_dir,
                    version,
                    {role: {"provider": provider, "model": model, "thinking": thinking}},
                    role_defaults=role_defaults,
                )
            elif norm_role:
                clear_run_overrides(orch_dir, version, role_keys=[norm_role])

        ver_dir = orch_dir / version
        ver_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            sys.executable,
            str(pipeline_script),
            "stage-start",
            "--repo-root",
            str(project_dir),
            "--version",
            version,
            "--stage",
            stage_id,
            "--mode",
            action,
        ]
        if branch:
            cmd.extend(["--branch", branch])
        if pr_number:
            cmd.extend(["--pr", str(pr_number)])
        if role:
            cmd.extend(["--role", role])
        if not matches_default:
            if provider:
                cmd.extend(["--provider", provider])
            if model:
                cmd.extend(["--model", model])
            if thinking:
                cmd.extend(["--thinking", thinking])

        child_env = _remediation_pass_child_env(stage_id)
        if gate:
            child_env["WORKFLOW_INTEGRATION_SHA"] = gate["integration_sha"]
        runner_log = ver_dir / f"stage-action-{stage_id}.log"
        fh = runner_log.open("a", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(project_dir),
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                env=child_env,
                start_new_session=True,
                close_fds=True,
            )
        finally:
            fh.close()
        _register_launched_proc(orch_dir, version, stage_id, proc, role=role)
    if stage_id == "PRODUCT-MANAGER" and action in ("start", "resume"):
        try:
            wake_overseer(
                project_id=project_id or project_dir.name,
                project_dir=project_dir,
                orch_dir=orch_dir,
                version=version,
                pr_number=pr_number,
                branch=branch or f"{version}-spec",
                reason="product_manager_stage_start",
            )
        except Exception:
            pass
    with _CACHE_LOCK:
        _CACHE.clear()
    return HTTPStatus.OK, {
        "ok": True,
        "action": action,
        "version": version,
        "stage": stage_id,
        "pid": proc.pid,
        "log_file": str(runner_log),
    }


SHARED_IMAGE_EXTS: set[str] = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif", ".bmp", ".svg"}
SHARED_FILE_MIMES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".avif": "image/avif",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    ".pdf": "application/pdf",
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".zip": "application/zip",
}
SHARED_SANDBOX_CSP_EXTS: set[str] = {".svg", ".html", ".htm", ".xml"}


def shared_files_dir() -> Path:
    """Return the shared drop-in folder where AI agents save files (images, PDFs, docs, etc.) for remote access."""
    explicit = os.environ.get("WORKFLOW_FILES_DIR", "").strip() or os.environ.get("WORKFLOW_IMAGES_DIR", "").strip()
    target = Path(explicit).expanduser() if explicit else (Path.home() / "agent-files")
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return target


def _classify_shared_file_kind(ext: str) -> str:
    e = ext.lower()
    if e in SHARED_IMAGE_EXTS:
        return "image"
    if e == ".pdf":
        return "pdf"
    if e in (".mp4", ".webm", ".mov", ".mkv", ".avi"):
        return "video"
    if e in (".mp3", ".wav", ".ogg", ".flac", ".m4a"):
        return "audio"
    if e in (".zip", ".tar", ".gz", ".tgz", ".7z", ".rar"):
        return "archive"
    if e in (".md", ".txt", ".log", ".json", ".yaml", ".yml", ".csv", ".tsv", ".html", ".htm", ".py", ".js", ".ts", ".cpp", ".h"):
        return "text"
    return "file"


def resolve_shared_file_path(rel_path: str) -> Path | None:
    """Safely resolve a relative file path inside shared_files_dir(), blocking traversal & hidden dotfiles."""
    clean = str(rel_path or "").replace("\\", "/").lstrip("/")
    if not clean or "\x00" in clean:
        return None
    parts = [p for p in clean.split("/") if p]
    if not parts or any(p in (".", "..") or p.startswith(".") for p in parts):
        return None
    root = shared_files_dir().resolve()
    try:
        candidate = (root / "/".join(parts)).resolve()
        candidate.relative_to(root)
    except (OSError, ValueError):
        return None
    if not candidate.is_file():
        return None
    return candidate


def list_shared_files() -> dict[str, Any]:
    """List all shared AI files recursively (newest first) with direct /files/<rel_path> URLs."""
    root = shared_files_dir().resolve()
    items: list[dict[str, Any]] = []
    if root.is_dir():
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in sorted(dirnames) if not d.startswith(".")]
            base = Path(dirpath)
            for fname in filenames:
                if fname.startswith("."):
                    continue
                fpath = base / fname
                try:
                    resolved = fpath.resolve()
                    rel = resolved.relative_to(root).as_posix()
                    st = resolved.stat()
                except (OSError, ValueError):
                    continue
                if not resolved.is_file():
                    continue
                folder = str(Path(rel).parent.as_posix())
                if folder == ".":
                    folder = ""
                ext = fpath.suffix.lower()
                kind = _classify_shared_file_kind(ext)
                items.append({
                    "name": fname,
                    "rel_path": rel,
                    "folder": folder,
                    "ext": ext.lstrip("."),
                    "kind": kind,
                    "is_image": kind == "image",
                    "url": "/files/" + "/".join(quote(seg, safe="") for seg in rel.split("/")),
                    "size_bytes": int(st.st_size),
                    "mtime": float(st.st_mtime),
                    "mtime_utc": datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                })
    items.sort(key=lambda x: (-x["mtime"], x["rel_path"].lower()))
    return {
        "dir": str(root),
        "count": len(items),
        "files": items,
        "images": [i for i in items if i["is_image"]],
    }


SHARED_FILE_UPLOAD_MAX_BYTES = 50 * 1024 * 1024  # 50 MB per uploaded file


def save_shared_file(
    filename: str,
    data: bytes,
    folder: str = "",
    overwrite: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Safely save an uploaded file inside shared_files_dir() and return the refreshed listing."""
    if not isinstance(data, (bytes, bytearray)):
        return HTTPStatus.BAD_REQUEST, {"error": "Invalid file payload"}
    if len(data) > SHARED_FILE_UPLOAD_MAX_BYTES:
        max_mb = SHARED_FILE_UPLOAD_MAX_BYTES // (1024 * 1024)
        return HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": f"File exceeds maximum upload size ({max_mb} MB)."}

    clean_name = str(filename or "").strip()
    if (
        not clean_name
        or "\x00" in clean_name
        or "/" in clean_name
        or "\\" in clean_name
        or clean_name in (".", "..")
        or clean_name.startswith(".")
    ):
        return HTTPStatus.BAD_REQUEST, {"error": "Invalid filename"}

    clean_folder = str(folder or "").replace("\\", "/").strip().strip("/")
    folder_parts: list[str] = []
    if clean_folder:
        if "\x00" in clean_folder:
            return HTTPStatus.BAD_REQUEST, {"error": "Invalid folder path"}
        raw_parts = clean_folder.split("/")
        for part in raw_parts:
            p = part.strip()
            if not p or p in (".", "..") or p.startswith("."):
                return HTTPStatus.BAD_REQUEST, {"error": "Invalid folder path"}
            folder_parts.append(p)

    root = shared_files_dir().resolve()
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to access shared files directory: {exc}"}

    target_dir = root.joinpath(*folder_parts) if folder_parts else root
    try:
        resolved_dir = target_dir.resolve()
        resolved_dir.relative_to(root)
    except (OSError, ValueError):
        return HTTPStatus.BAD_REQUEST, {"error": "Invalid folder path"}

    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to create folder: {exc}"}

    candidate = target_dir / clean_name
    if not overwrite and candidate.exists():
        stem = candidate.stem
        suffix = candidate.suffix
        found = None
        for idx in range(1, 10000):
            alt = target_dir / f"{stem}-{idx}{suffix}"
            if not alt.exists():
                found = alt
                break
        if found is None:
            return HTTPStatus.CONFLICT, {"error": "Too many files with the same name"}
        candidate = found

    if candidate.exists() and candidate.is_symlink():
        return HTTPStatus.BAD_REQUEST, {"error": "Cannot overwrite symlink"}

    try:
        candidate.parent.resolve().relative_to(root)
    except (OSError, ValueError):
        return HTTPStatus.BAD_REQUEST, {"error": "Invalid target path"}

    tmp_path = target_dir / f".upload-{secrets.token_hex(8)}.tmp"
    try:
        tmp_path.write_bytes(bytes(data))
        os.replace(tmp_path, candidate)
    except OSError as exc:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to save file: {exc}"}

    try:
        rel = candidate.resolve().relative_to(root).as_posix()
    except (OSError, ValueError):
        rel = "/".join(folder_parts + [candidate.name])

    listing = list_shared_files()
    listing["ok"] = True
    listing["uploaded"] = {
        "name": candidate.name,
        "rel_path": rel,
        "folder": "/".join(folder_parts),
        "url": "/files/" + "/".join(quote(seg, safe="") for seg in rel.split("/")),
        "size_bytes": len(data),
    }
    return HTTPStatus.OK, listing


def delete_shared_file(rel_path: str) -> tuple[int, dict[str, Any]]:
    """Delete one file inside shared_files_dir() and return the refreshed listing."""
    target = resolve_shared_file_path(rel_path)
    if target is None:
        return HTTPStatus.NOT_FOUND, {"error": "File not found"}
    try:
        target.unlink()
    except OSError as exc:
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to delete file: {exc}"}
    listing = list_shared_files()
    listing["ok"] = True
    listing["deleted"] = rel_path
    return HTTPStatus.OK, listing


# Backwards-compatible aliases
shared_images_dir = shared_files_dir
resolve_shared_image_path = resolve_shared_file_path
list_shared_images = list_shared_files
delete_shared_image = delete_shared_file


ALLOWED_MEDIA_PREFIXES: tuple[str, ...] = (
    "docs/references/",
    "ArtSource/",
    "Saved/Previews/",
    "Saved/PlaytestCaptures/",
    "tests/playtest/",
    ".pi/generated-images/",
)
ALLOWED_IMAGE_EXTS: set[str] = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
MEDIA_PATH_RE = re.compile(
    r"(?:docs/references|ArtSource|Saved/Previews|Saved/PlaytestCaptures|tests/playtest|\.pi/generated-images)/[A-Za-z0-9._/\- ]+\.(?:png|jpe?g|webp|gif)",
    re.IGNORECASE,
)
LOOK_LOCK_VER_MENTION_RE = re.compile(
    r"(?:(v\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+)?)-look-lock\.pdf|docs/references/(v\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+)?)/)",
    re.IGNORECASE,
)


def _allowed_media_prefixes(project_dir: Path | None) -> tuple[str, ...]:
    prefixes = list(ALLOWED_MEDIA_PREFIXES)
    if project_dir and project_dir.is_dir():
        prof = get_project_profile(project_dir)
        for root in (prof.get("paths") or {}).get("media_roots") or []:
            norm = str(root or "").strip().replace("\\", "/").strip("/")
            if norm:
                pref = norm + "/"
                if pref not in prefixes:
                    prefixes.append(pref)
    return tuple(prefixes)


def _resolve_safe_project_media(project_dir: Path, rel_path: str) -> Path | None:
    """Resolve a repo-relative image path strictly inside allowed visual directories."""
    if not rel_path or not project_dir.is_dir():
        return None
    norm = rel_path.strip().replace("\\", "/").lstrip("./")
    if not any(norm.startswith(pref) for pref in _allowed_media_prefixes(project_dir)):
        return None
    base = project_dir.resolve()
    target = (base / norm).resolve()
    if not str(target).startswith(str(base) + os.sep):
        return None
    if target.suffix.lower() not in ALLOWED_IMAGE_EXTS or not target.is_file():
        return None
    return target


def _resolve_look_lock_pdf(project_dir: Path, version: str) -> Path | None:
    """Locate `<version>-look-lock.pdf` in Saved/Logs/look-lock or Windows Desktop."""
    if not version or not VERSION_DIR_RE.match(version):
        return None
    fname = f"{version}-look-lock.pdf"
    mirror = project_dir / "Saved" / "Logs" / "look-lock" / version / fname
    if mirror.is_file():
        return mirror
    # Check env / .env.local WIN_DESKTOP_DIR
    env_desk = os.environ.get("WIN_DESKTOP_DIR", "").strip()
    if not env_desk and (project_dir / ".env.local").is_file():
        try:
            for raw in (project_dir / ".env.local").read_text(encoding="utf-8", errors="replace").splitlines():
                if raw.strip().startswith("WIN_DESKTOP_DIR="):
                    env_desk = raw.split("=", 1)[1].strip().strip('"').strip("'")
                    break
        except OSError:
            pass
    if env_desk:
        dp = win_to_posix_path(env_desk)
        if dp and (dp / fname).is_file():
            return dp / fname
    # Dynamic Windows Desktop fallback on WSL2
    ps_exe = shutil.which("powershell.exe")
    if ps_exe:
        win_desk = run_cmd(
            [ps_exe, "-NoProfile", "-NonInteractive", "-Command", "[Environment]::GetFolderPath('Desktop')"],
            timeout=4.0,
        ).strip().splitlines()
        if win_desk:
            dp = win_to_posix_path(win_desk[-1].strip())
            if dp and (dp / fname).is_file():
                return dp / fname
    home_desk = Path.home() / "Desktop" / fname
    return home_desk if home_desk.is_file() else None


def extract_pm_message_media(
    project_dir: Path,
    reply_text: str,
    turn_started_ts: float = 0.0,
) -> dict[str, Any]:
    """Discover inline images & look-lock mockup decks referenced or generated during a PM turn."""
    if not project_dir.is_dir():
        return {"images": [], "look_lock": [], "pdf_versions": []}

    mentioned_versions: list[str] = []
    for m in LOOK_LOCK_VER_MENTION_RE.finditer(reply_text or ""):
        v = m.group(1) or m.group(2)
        if v and v not in mentioned_versions:
            mentioned_versions.append(v)

    # Also detect any look-lock manifest written/updated during this turn
    ll_root = project_dir / "Saved" / "Logs" / "look-lock"
    if ll_root.is_dir() and turn_started_ts > 0:
        for mf in sorted(ll_root.glob("v*/manifest.json")):
            try:
                if mf.stat().st_mtime >= (turn_started_ts - 2.0):
                    ver = mf.parent.name
                    if ver not in mentioned_versions:
                        mentioned_versions.append(ver)
            except OSError:
                continue

    look_lock_decks: list[dict[str, Any]] = []
    used_img_paths: set[str] = set()
    pdf_versions: list[str] = []

    for ver in mentioned_versions:
        if _resolve_look_lock_pdf(project_dir, ver) is not None and ver not in pdf_versions:
            pdf_versions.append(ver)
        mf = ll_root / ver / "manifest.json"
        if mf.is_file():
            mdata = safe_read_json(mf)
            if isinstance(mdata, dict) and isinstance(mdata.get("items"), list):
                deck_items: list[dict[str, Any]] = []
                for item in mdata["items"]:
                    if not isinstance(item, dict):
                        continue
                    rec = str(item.get("recommendation") or "").strip().upper()
                    opts_out: list[dict[str, Any]] = []
                    for opt in item.get("options") or []:
                        if not isinstance(opt, dict):
                            continue
                        raw_img = str(opt.get("image") or "").strip().replace("\\", "/").lstrip("./")
                        if not raw_img or _resolve_safe_project_media(project_dir, raw_img) is None:
                            continue
                        used_img_paths.add(raw_img)
                        lbl = str(opt.get("label") or "").strip()
                        is_rec = bool(rec) and (lbl.upper() == rec or rec.startswith(f"{lbl.upper()} ") or rec.startswith(f"{lbl.upper()}:"))
                        opts_out.append({
                            "label": lbl,
                            "title": str(opt.get("title") or f"Option {lbl}"),
                            "summary": str(opt.get("summary") or opt.get("description") or "")[:180],
                            "image": raw_img,
                            "is_recommended": is_rec,
                        })
                    if opts_out:
                        deck_items.append({
                            "art_id": str(item.get("art_id") or ""),
                            "name": str(item.get("name") or ""),
                            "recommendation": str(item.get("recommendation") or ""),
                            "options": opts_out,
                        })
                if deck_items:
                    look_lock_decks.append({
                        "version": ver,
                        "title": str(mdata.get("title") or f"{ver} Look-Lock Options"),
                        "pdf_available": ver in pdf_versions,
                        "items": deck_items,
                    })

    images: list[dict[str, str]] = []
    # Explicit image paths mentioned in the assistant reply
    for m in MEDIA_PATH_RE.finditer(reply_text or ""):
        rel = m.group(0).strip().replace("\\", "/").lstrip("./")
        if rel in used_img_paths:
            continue
        if _resolve_safe_project_media(project_dir, rel) is not None:
            used_img_paths.add(rel)
            images.append({"path": rel, "label": Path(rel).stem})

    # If a docs/references/vX.Y.Z/ folder was mentioned without a manifest, include its images
    if not look_lock_decks and mentioned_versions:
        for ver in mentioned_versions:
            ref_dir = project_dir / "docs" / "references" / ver
            if ref_dir.is_dir():
                for img_f in sorted(ref_dir.iterdir()):
                    if img_f.is_file() and img_f.suffix.lower() in ALLOWED_IMAGE_EXTS:
                        rel = img_f.relative_to(project_dir).as_posix()
                        if rel not in used_img_paths:
                            used_img_paths.add(rel)
                            images.append({"path": rel, "label": img_f.stem})

    return {
        "images": images[:24],
        "look_lock": look_lock_decks,
        "pdf_versions": pdf_versions,
    }


def _pm_chat_dir(orch_dir: Path) -> Path:
    return orch_dir / "pm-chat"


def _find_pm_profile_json(project_dir: Path | None) -> Path | None:
    if project_dir and project_dir.is_dir():
        proj_p = project_dir / ".pi" / "profiles" / "product-manager.json"
        if proj_p.is_file():
            return proj_p
    global_p = Path(os.environ.get("PI_PROFILE_SWITCH_DIR") or (Path.home() / ".pi-profile-switch")) / "profiles" / "product-manager.json"
    if global_p.is_file():
        return global_p
    return None


def _pm_chat_defaults(project_dir: Path | None) -> dict[str, str]:
    defaults = dict(FALLBACK_ROLE_DEFAULTS.get("product-manager") or {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"})
    pf = _find_pm_profile_json(project_dir)
    if pf:
        data = safe_read_json(pf)
        if isinstance(data, dict):
            if data.get("defaultProvider"):
                defaults["provider"] = str(data["defaultProvider"])
            if data.get("defaultModel"):
                defaults["model"] = str(data["defaultModel"])
            if data.get("defaultThinkingLevel"):
                defaults["thinking"] = str(data["defaultThinkingLevel"])
    saved_pm = load_user_default_models().get("product-manager")
    if isinstance(saved_pm, dict):
        defaults.update(saved_pm)
    return defaults


def _load_pm_profile_instructions(project_dir: Path) -> str:
    rendered = agent_registry.render_role_profile(
        "product-manager",
        project_dir,
        agents_dir=_ACTIVE_AGENTS_DIR,
        scan_roots=_ACTIVE_SCAN_ROOTS or None,
    ).get("rendered") or ""
    if rendered.strip():
        return rendered.strip()
    pf = _find_pm_profile_json(project_dir)
    if pf:
        data = safe_read_json(pf)
        if isinstance(data, dict) and data.get("instructions"):
            return str(data["instructions"]).strip()
    md = project_dir / "agents" / "product-manager.md"
    if md.is_file():
        return "You are operating as the Product Manager. Read `agents/product-manager.md` in full and follow it strictly."
    return ""


def _read_pm_history(orch_dir: Path) -> dict[str, Any]:
    hist_p = _pm_chat_dir(orch_dir) / "history.json"
    data = safe_read_json(hist_p)
    if isinstance(data, dict) and isinstance(data.get("messages"), list):
        return data
    return {"session_file": "", "messages": []}


def _write_pm_history(orch_dir: Path, data: dict[str, Any]) -> None:
    cdir = _pm_chat_dir(orch_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    hist_p = cdir / "history.json"
    tmp = _unique_tmp_path(hist_p)
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, hist_p)


def get_pm_chat_state(project_id: str, project_dir: Path | None, orch_dir: Path | None) -> dict[str, Any]:
    if project_dir is None or orch_dir is None or not project_dir.is_dir():
        return {
            "available": False,
            "reason": "Clone this repository locally to chat with its Product Manager.",
            "busy": False,
            "defaults": _pm_chat_defaults(None),
            "messages": [],
            "live_output": "",
            "elapsed_sec": 0,
            "error": "",
        }

    pf = _find_pm_profile_json(project_dir)
    defaults = _pm_chat_defaults(project_dir)
    hist = _read_pm_history(orch_dir)

    with _PM_CHAT_LOCK:
        active = _PM_CHAT_ACTIVE.get(project_id)
        busy = bool(active and active.get("busy"))
        live_log_path = Path(active["log_file"]) if (active and active.get("log_file")) else None
        started_ts = float(active.get("started_ts") or 0.0) if active else 0.0
        last_err = str(active.get("error") or "") if active else ""
        active_model = active.get("model_cfg") if active else None

    live_output = ""
    if busy and live_log_path and live_log_path.is_file():
        live_output = safe_read_tail(live_log_path, max_lines=200, max_bytes=65536)

    return {
        "available": True,
        "has_pm_profile": bool(pf is not None),
        "cwd": str(project_dir),
        "busy": busy,
        "defaults": active_model or defaults,
        "session_file": hist.get("session_file") or "",
        "messages": hist.get("messages") or [],
        "live_output": live_output,
        "elapsed_sec": int(max(0.0, time.time() - started_ts)) if (busy and started_ts > 0) else 0,
        "error": last_err,
    }


def send_pm_chat_message(
    project_id: str,
    project_dir: Path,
    orch_dir: Path,
    user_message: str,
    provider: str = "",
    model: str = "",
    thinking: str = "",
) -> tuple[int, dict[str, Any]]:
    msg = user_message.strip()
    if not msg:
        return HTTPStatus.BAD_REQUEST, {"error": "Message is required."}

    defaults = _pm_chat_defaults(project_dir)
    with _PM_CHAT_LOCK:
        cur = _PM_CHAT_ACTIVE.get(project_id)
        if cur and cur.get("busy"):
            return HTTPStatus.CONFLICT, {"error": "Product Manager is already responding to a message."}
        active_cfg = cur.get("model_cfg") if isinstance(cur, dict) and isinstance(cur.get("model_cfg"), dict) else None

        eff_provider = provider.strip() or (str(active_cfg.get("provider") or "").strip() if active_cfg else "") or defaults["provider"]
        eff_model = model.strip() or (str(active_cfg.get("model") or "").strip() if active_cfg else "") or defaults["model"]
        eff_thinking = thinking.strip().lower() or (str(active_cfg.get("thinking") or "").strip().lower() if active_cfg else "") or defaults["thinking"]

        cdir = _pm_chat_dir(orch_dir)
        cdir.mkdir(parents=True, exist_ok=True)
        hist = _read_pm_history(orch_dir)
        session_file_str = str(hist.get("session_file") or "").strip()
        session_path = Path(session_file_str) if session_file_str else None
        sess_turns = int(hist.get("session_turn_count") or 0)
        needs_rotation = False
        if session_path and session_path.is_file():
            try:
                sess_size = session_path.stat().st_size
            except OSError:
                sess_size = 0
            if sess_size >= PM_CHAT_SESSION_MAX_BYTES or sess_turns >= PM_CHAT_SESSION_MAX_TURNS:
                needs_rotation = True
        is_first_turn = not session_path or not session_path.is_file() or needs_rotation
        rotated_recap = ""
        if is_first_turn:
            ts_id = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
            session_file = cdir / f"session-{ts_id}.jsonl"
            if session_path and session_file == session_path:
                session_file = cdir / f"session-{ts_id}-{secrets.token_hex(2)}.jsonl"
            hist["session_file"] = str(session_file)
            hist["session_turn_count"] = 0
            if needs_rotation and hist.get("messages"):
                recent_lines = []
                for m in hist["messages"][-4:]:
                    r = str(m.get("role") or "")
                    t = str(m.get("text") or "").strip().replace("\n", " ")[:240]
                    if t:
                        recent_lines.append(f"- {r}: {t}")
                if recent_lines:
                    rotated_recap = "Prior conversation recap (session rotated for token efficiency):\n" + "\n".join(recent_lines) + "\n\nCurrent owner message:\n"
        else:
            session_file = session_path

        now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        hist["messages"].append({
            "id": f"u-{int(time.time() * 1000)}",
            "role": "user",
            "text": msg,
            "utc": now_utc,
        })
        _write_pm_history(orch_dir, hist)

        turn_log = cdir / "current-turn.log"
        turn_log.write_text("", encoding="utf-8")

        active_rec: dict[str, Any] = {
            "busy": True,
            "pid": None,
            "pgid": None,
            "log_file": str(turn_log),
            "started_ts": time.time(),
            "error": "",
            "model_cfg": {"provider": eff_provider, "model": eff_model, "thinking": eff_thinking},
        }
        _PM_CHAT_ACTIVE[project_id] = active_rec

    # Always pass identical --append-system-prompt + --no-skills across turns so Pi never mutates
    # sections.addendum or sections.skills (launch-XXXXXX paths) and breaks KV prefix caching.
    instr = _load_pm_profile_instructions(project_dir)
    parts: list[str] = []
    if instr:
        parts.append(f"## Role Profile Instructions (product-manager)\n\n{instr}")
    parts.append("Note: You are chatting interactively with the project owner inside Agent Workflow Monitor.")
    local_ll = project_dir / "tools" / "art" / "run_look_lock.py"
    monitor_ll = Path(__file__).resolve().parent / "tools" / "art" / "run_look_lock.py"
    ll_script = local_ll if local_ll.is_file() else monitor_ll
    ll_cmd = (
        "python3 tools/art/run_look_lock.py --version vX.Y.Z --spec docs/specs/vX.Y.Z.md"
        if ll_script == local_ll
        else f"python3 {ll_script} --repo-root {project_dir} --version vX.Y.Z --spec docs/specs/vX.Y.Z.md"
    )
    parts.append(
        "## Product Manager Look-Lock & Spec PR Workflow\n"
        "- When visual/art look-lock options are needed during consultation, spawn the headless Designer Look-Lock workflow directly via bash:\n"
        f"  `{ll_cmd}`\n"
        "- This spawns `pi-profile designer` to generate A/B/C mockups under `docs/references/vX.Y.Z/`, writes `Saved/Logs/look-lock/vX.Y.Z/manifest.json`, and builds `vX.Y.Z-look-lock.pdf`.\n"
        "- In your reply, ALWAYS include the exact relative mockup paths (`docs/references/vX.Y.Z/ART-XXX-*.png`) alongside the A/B/C option summaries so Product Manager Chat renders every look-lock image inline in this same chat.\n"
        "- Once the owner picks their look-lock options and explicitly approves the product spec, lock the chosen directions in `docs/specs/vX.Y.Z.md`, branch `vX.Y.Z-spec`, commit & push `docs/specs/vX.Y.Z.md`, `docs/decisions.md`, and locked `docs/references/vX.Y.Z/` mockups, and open the GitHub PR `vX.Y.Z: Specify <summary>`."
    )
    append_sys_prompt = "\n\n".join(parts)

    pf = _find_pm_profile_json(project_dir)
    use_pi_profile = bool(shutil.which("pi-profile") and pf is not None)
    if use_pi_profile:
        cmd = [
            "pi-profile",
            "product-manager",
            "--",
            "-p",
            "--session",
            str(session_file),
            "--provider",
            eff_provider,
            "--model",
            eff_model,
            "--thinking",
            eff_thinking,
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
            "--approve",
        ]
    else:
        pi_bin = shutil.which("pi") or "pi"
        cmd = [
            pi_bin,
            "-p",
            "--session",
            str(session_file),
            "--provider",
            eff_provider,
            "--model",
            eff_model,
            "--thinking",
            eff_thinking,
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
            "--approve",
        ]
    if append_sys_prompt:
        cmd.extend(["--append-system-prompt", append_sys_prompt])
    cmd.extend(["--", (rotated_recap + msg) if rotated_recap else msg])

    def _worker() -> None:
        env = _clean_pi_child_env()
        if eff_provider == "antigravity":
            env["ANTIGRAVITY_ACP_DANGEROUSLY_SKIP_PERMISSIONS"] = "1"
            env["ANTIGRAVITY_ACP_AUTO_APPROVE"] = "1"
            env["ANTIGRAVITY_ACP_MODE"] = "auto"

        rc = -1
        err_note = ""
        try:
            with turn_log.open("w", encoding="utf-8", buffering=1) as fh:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(project_dir),
                    stdin=subprocess.DEVNULL,
                    stdout=fh,
                    stderr=subprocess.STDOUT,
                    env=env,
                    start_new_session=True,
                )
                with _PM_CHAT_LOCK:
                    active_rec["pid"] = proc.pid
                    try:
                        active_rec["pgid"] = os.getpgid(proc.pid)
                    except OSError:
                        active_rec["pgid"] = proc.pid
                try:
                    rc = proc.wait(timeout=PM_CHAT_TURN_TIMEOUT_SEC)
                except TypeError:
                    rc = proc.wait()
                except subprocess.TimeoutExpired:
                    _terminate_pgid_or_pid(active_rec.get("pgid"), proc.pid)
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        pass
                    rc = -15
                    err_note = f"Product Manager turn timed out after {int(PM_CHAT_TURN_TIMEOUT_SEC)}s."
        except Exception as exc:
            err_note = str(exc)

        reply_text = ""
        if turn_log.is_file():
            reply_text = turn_log.read_text(encoding="utf-8", errors="replace").strip()
        if not reply_text and err_note:
            reply_text = f"Error invoking Product Manager: {err_note}"
        elif not reply_text:
            reply_text = f"(Product Manager exited with code {rc} without text output.)"

        turn_started_ts = float(active_rec.get("started_ts") or 0.0)
        media = extract_pm_message_media(project_dir, reply_text, turn_started_ts=turn_started_ts)
        done_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with _PM_CHAT_LOCK:
            hist_now = _read_pm_history(orch_dir)
            hist_now["session_turn_count"] = int(hist_now.get("session_turn_count") or 0) + 1
            hist_now["messages"].append({
                "id": f"a-{int(time.time() * 1000)}",
                "role": "assistant",
                "text": reply_text,
                "utc": done_utc,
                "model": f"{eff_provider}/{eff_model} ({eff_thinking})",
                "exit_code": rc,
                "images": media["images"],
                "look_lock": media["look_lock"],
                "pdf_versions": media["pdf_versions"],
            })
            _write_pm_history(orch_dir, hist_now)
            active_rec["busy"] = False
            active_rec["pid"] = None
            active_rec["pgid"] = None
            active_rec["error"] = err_note if rc != 0 else ""

        with _PR_CACHE_LOCK:
            _PR_CACHE.clear()
        _invalidate_project_cache(project_id=project_id, orch_dir=orch_dir, project_dir=project_dir)

    threading.Thread(target=_worker, daemon=True).start()
    return HTTPStatus.OK, get_pm_chat_state(project_id, project_dir, orch_dir)


def stop_pm_chat_turn(project_id: str) -> tuple[int, dict[str, Any]]:
    import signal as _sig

    with _PM_CHAT_LOCK:
        active = _PM_CHAT_ACTIVE.get(project_id)
        if not active or not active.get("busy"):
            return HTTPStatus.OK, {"stopped": False, "reason": "Not running"}
        pgid = active.get("pgid")
        pid = active.get("pid")

    for sig in (_sig.SIGTERM, _sig.SIGKILL):
        alive = False
        if isinstance(pgid, int) and pgid > 0:
            try:
                os.killpg(pgid, sig)
                alive = True
            except (ProcessLookupError, PermissionError):
                pass
        elif isinstance(pid, int) and pid > 0 and pid_alive(pid):
            try:
                os.kill(pid, sig)
                alive = True
            except (ProcessLookupError, PermissionError):
                pass
        if not alive or sig == _sig.SIGKILL:
            break
        time.sleep(0.6)

    with _PM_CHAT_LOCK:
        if project_id in _PM_CHAT_ACTIVE:
            _PM_CHAT_ACTIVE[project_id]["busy"] = False
    return HTTPStatus.OK, {"stopped": True}


def reset_pm_chat(project_id: str, project_dir: Path, orch_dir: Path) -> tuple[int, dict[str, Any]]:
    stop_pm_chat_turn(project_id)
    with _PM_CHAT_LOCK:
        _PM_CHAT_ACTIVE.pop(project_id, None)
        _write_pm_history(orch_dir, {"session_file": "", "messages": []})
    return HTTPStatus.OK, get_pm_chat_state(project_id, project_dir, orch_dir)


def _plan_upload_dir(orch_dir: Path) -> Path:
    return orch_dir / "plan-uploads"


def _plan_status_path(orch_dir: Path) -> Path:
    return _plan_upload_dir(orch_dir) / "latest-status.json"


def _read_plan_status_disk(orch_dir: Path | None) -> dict[str, Any] | None:
    if orch_dir is None:
        return None
    data = safe_read_json(_plan_status_path(orch_dir))
    return data if isinstance(data, dict) else None


def _write_plan_status_disk(orch_dir: Path, payload: dict[str, Any]) -> None:
    pdir = _plan_upload_dir(orch_dir)
    pdir.mkdir(parents=True, exist_ok=True)
    sp = _plan_status_path(orch_dir)
    tmp = _unique_tmp_path(sp)
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, sp)


def _find_architect_profile_json(project_dir: Path | None) -> Path | None:
    if project_dir and project_dir.is_dir():
        proj_p = project_dir / ".pi" / "profiles" / "software-architect.json"
        if proj_p.is_file():
            return proj_p
    global_p = Path(os.environ.get("PI_PROFILE_SWITCH_DIR") or (Path.home() / ".pi-profile-switch")) / "profiles" / "software-architect.json"
    if global_p.is_file():
        return global_p
    return None


def _architect_plan_defaults(project_dir: Path | None) -> dict[str, str]:
    defaults = dict(
        FALLBACK_ROLE_DEFAULTS.get("software-architect")
        or {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"}
    )
    pf = _find_architect_profile_json(project_dir)
    if pf:
        data = safe_read_json(pf)
        if isinstance(data, dict):
            if data.get("defaultProvider"):
                defaults["provider"] = str(data["defaultProvider"])
            if data.get("defaultModel"):
                defaults["model"] = str(data["defaultModel"])
            if data.get("defaultThinkingLevel"):
                defaults["thinking"] = str(data["defaultThinkingLevel"])
    saved_sa = load_user_default_models().get("software-architect")
    if isinstance(saved_sa, dict):
        defaults.update(saved_sa)
    return defaults


def _load_architect_profile_instructions(project_dir: Path) -> str:
    rendered = agent_registry.render_role_profile(
        "software-architect",
        project_dir,
        agents_dir=_ACTIVE_AGENTS_DIR,
        scan_roots=_ACTIVE_SCAN_ROOTS or None,
    ).get("rendered") or ""
    if rendered.strip():
        return rendered.strip()
    pf = _find_architect_profile_json(project_dir)
    if pf:
        data = safe_read_json(pf)
        if isinstance(data, dict) and data.get("instructions"):
            return str(data["instructions"]).strip()
    md = project_dir / "agents" / "software-architect.md"
    if md.is_file():
        return "You are operating as the Software Architect. Read `agents/software-architect.md` in full and follow it strictly."
    return ""


def _resolve_default_base_branch(project_dir: Path) -> str:
    sym = run_cmd(["git", "-C", str(project_dir), "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], timeout=5.0).strip()
    if sym.startswith("origin/"):
        cand = sym[len("origin/"):].strip()
        if cand:
            return cand
    for cand in ("main", "master"):
        if run_cmd(["git", "-C", str(project_dir), "rev-parse", "--verify", f"origin/{cand}"], timeout=5.0).strip():
            return cand
        if run_cmd(["git", "-C", str(project_dir), "rev-parse", "--verify", cand], timeout=5.0).strip():
            return cand
    cur = run_cmd(["git", "-C", str(project_dir), "rev-parse", "--abbrev-ref", "HEAD"], timeout=5.0).strip()
    return cur if cur and cur != "HEAD" else "main"


_SEMVER_CORE_RE = re.compile(r"\bv(\d+)\.(\d+)\.(\d+)\b")


def _infer_next_plan_version(project_dir: Path | None, plan_content: str = "") -> str:
    """Infer target vX.Y.Z from plan header (if unused) or increment highest existing semver."""
    existing: set[tuple[int, int, int]] = set()
    if project_dir and project_dir.is_dir():
        tags_raw = run_cmd(["git", "-C", str(project_dir), "tag", "-l"], timeout=5.0)
        for line in tags_raw.splitlines():
            m = _SEMVER_CORE_RE.search(line.strip())
            if m:
                existing.add((int(m.group(1)), int(m.group(2)), int(m.group(3))))
        branches_raw = run_cmd(["git", "-C", str(project_dir), "branch", "-a"], timeout=5.0)
        for line in branches_raw.splitlines():
            ref = line.strip().lstrip("* ").strip()
            if "->" in ref:
                continue
            ref_tail = ref.rsplit("/", 1)[-1]
            if ref_tail.endswith(("-spec", "-impl")):
                m = _SEMVER_CORE_RE.search(ref_tail)
                if m:
                    existing.add((int(m.group(1)), int(m.group(2)), int(m.group(3))))
        specs_dir = project_dir / "docs" / "specs"
        if specs_dir.is_dir():
            for f in specs_dir.iterdir():
                if f.is_file() and f.suffix == ".md":
                    m = _SEMVER_CORE_RE.search(f.name)
                    if m:
                        existing.add((int(m.group(1)), int(m.group(2)), int(m.group(3))))

    if plan_content:
        head_text = "\n".join(plan_content.splitlines()[:40])
        for m in _SEMVER_CORE_RE.finditer(head_text):
            cand = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if cand not in existing:
                return f"v{cand[0]}.{cand[1]}.{cand[2]}"

    if existing:
        hi = max(existing)
        return f"v{hi[0]}.{hi[1]}.{hi[2] + 1}"
    return "v0.1.0"


def _prepare_plan_spec_worktree(project_dir: Path, version: str, branch: str, base_branch: str) -> Path:
    """Create an isolated selective-LFS worktree on `<branch>` off the repo's default base branch."""
    has_origin = bool(run_cmd(["git", "-C", str(project_dir), "remote", "get-url", "origin"], timeout=5.0).strip())
    if has_origin:
        subprocess.run(
            ["git", "-C", str(project_dir), "fetch", "origin", base_branch],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )

    start_ref = "HEAD"
    for cand in (f"origin/{base_branch}", base_branch, "HEAD"):
        chk = subprocess.run(
            ["git", "-C", str(project_dir), "rev-parse", "--verify", cand],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
            check=False,
        )
        if chk.returncode == 0 and chk.stdout.strip():
            start_ref = cand
            break

    safe_proj = re.sub(r"[^A-Za-z0-9._-]+", "-", project_dir.name).strip("-") or "repo"
    wt_path = (project_dir.parent / f"{safe_proj}-plan-{version}-spec").resolve()
    if wt_path.exists():
        subprocess.run(
            ["git", "-C", str(project_dir), "worktree", "remove", "--force", str(wt_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)
    subprocess.run(
        ["git", "-C", str(project_dir), "worktree", "prune"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=False,
    )

    env = os.environ.copy()
    env["GIT_LFS_SKIP_SMUDGE"] = "1"
    add = subprocess.run(
        ["git", "-C", str(project_dir), "worktree", "add", "-B", branch, str(wt_path), start_ref],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        timeout=180,
        check=False,
    )
    if add.returncode != 0:
        raise RuntimeError(f"git worktree add failed for {branch}: {add.stderr.strip() or add.stdout.strip()}")

    env_local = project_dir / ".env.local"
    if env_local.is_file():
        shutil.copy2(env_local, wt_path / ".env.local")
    return wt_path


def _cleanup_plan_spec_worktree(project_dir: Path, wt_path: Path | None) -> None:
    if wt_path is None:
        return
    subprocess.run(
        ["git", "-C", str(project_dir), "worktree", "remove", "--force", str(wt_path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=60,
        check=False,
    )
    if wt_path.exists():
        shutil.rmtree(wt_path, ignore_errors=True)
    subprocess.run(
        ["git", "-C", str(project_dir), "worktree", "prune"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=False,
    )


def _build_plan_to_tech_spec_prompt(
    project_dir: Path,
    version: str,
    branch: str,
    base_branch: str,
    plan_path: Path,
    filename: str,
    doc_ref: str,
) -> str:
    return "\n".join(
        [
            f"ROLE PROFILE: Follow {doc_ref} strictly (Mode: Owner-Uploaded Plan -> Technical Spec PR).",
            "",
            "EXPLICIT OWNER START AUTHORIZATION:",
            f"The project owner uploaded `{filename}` via Agent Workflow Monitor and explicitly authorized you to act as Software Architect to turn this plan into a complete technical specification for `{version}`, commit and push branch `{branch}`, and open a GitHub Pull Request targeting `{base_branch}`.",
            "",
            "ASSIGNMENT:",
            f"- Version: {version}",
            f"- Target Branch: `{branch}` (already checked out in this isolated worktree off `{base_branch}`)",
            f"- Uploaded Plan File (read in full): `{plan_path}`",
            f"- Technical Spec Output: `docs/specs/{version}-technical-spec.md`",
            "",
            "STEPS:",
            f"1. READ INPUTS: Read `{plan_path}` in full, along with `{doc_ref}`, `project-profile.json` (if present), `docs/decisions.md` (if present), and relevant codebase files referenced by the plan.",
            f"2. WRITE TECHNICAL SPEC ONLY: Create `docs/specs/{version}-technical-spec.md` translating the uploaded plan into a complete, deterministic, proportionate technical specification covering Overview & architecture, 3-part `ART-XXX` Contracts (if applicable), worktree-safe `ARCH-NNN` tickets under `## Implementation Tickets` with non-overlapping `Owns:` globs and `### Execution Plan`, traceable Test Plan, Version, and Risks & Technical Decisions. IMPORTANT — CHUNKED WRITING (ANTI-TRUNCATION): If the spec exceeds ~15 KB, build it incrementally across bounded turns (`write` then `edit`/append) so you never hit output token limits. CRITICAL: Do NOT create `docs/specs/{version}.md` (product spec) — leave it absent so the Product Manager pipeline watcher recognizes this as a technical-spec PR and hands it directly to Software Architect.",
            f"3. COMMIT, PUSH & OPEN PR: Stage and commit `docs/specs/{version}-technical-spec.md` (and `docs/decisions.md` only if material technical decisions were added) on branch `{branch}`, push `git push -u origin {branch}`, and open a GitHub Pull Request targeting `{base_branch}` (`gh pr create --base {base_branch} --head {branch} --title \"{version}: Technical Spec — <concise summary>\" --body ...`).",
            "4. STOP CLEANLY: Do NOT write implementation code, do NOT run implementation tickets, and do NOT merge the PR. Once pushed and the PR is open, report the PR URL and stop.",
        ]
    )


def _finalize_plan_pr(
    project_dir: Path,
    wt_path: Path,
    version: str,
    branch: str,
    base_branch: str,
    filename: str,
) -> tuple[bool, int | None, str, str]:
    """Ensure the generated technical spec is committed, pushed to origin, and has an open GitHub PR."""
    tech_spec = wt_path / "docs" / "specs" / f"{version}-technical-spec.md"
    if not tech_spec.is_file() or not tech_spec.read_text(encoding="utf-8", errors="replace").strip():
        return False, None, "", f"Software Architect did not create `docs/specs/{version}-technical-spec.md`."

    st = subprocess.run(
        ["git", "-C", str(wt_path), "status", "--porcelain"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=30,
        check=False,
    )
    if st.returncode == 0 and st.stdout.strip():
        subprocess.run(
            ["git", "-C", str(wt_path), "add", "-A"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            check=False,
        )
        cm = subprocess.run(
            ["git", "-C", str(wt_path), "commit", "-m", f"{version}: add technical spec from {filename}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
            check=False,
        )
        if cm.returncode != 0 and "nothing to commit" not in (cm.stdout + cm.stderr).lower():
            return False, None, "", f"git commit failed: {(cm.stderr or cm.stdout).strip()}"

    has_origin = bool(run_cmd(["git", "-C", str(wt_path), "remote", "get-url", "origin"], timeout=5.0).strip())
    if has_origin:
        push = subprocess.run(
            ["git", "-C", str(wt_path), "push", "-u", "origin", branch],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=120,
            check=False,
        )
        if push.returncode != 0:
            return False, None, "", f"git push origin {branch} failed: {(push.stderr or push.stdout).strip()}"

    pr_number: int | None = None
    pr_url = ""
    gh_bin = shutil.which("gh")
    slug = _parse_github_slug(project_dir)
    if gh_bin and has_origin:
        view_cmd = [gh_bin, "pr", "view", branch, "--json", "number,url,state"]
        if slug:
            view_cmd.extend(["--repo", slug])
        vp = subprocess.run(
            view_cmd,
            cwd=str(wt_path),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            check=False,
        )
        if vp.returncode == 0 and vp.stdout.strip():
            try:
                vdata = json.loads(vp.stdout)
                if isinstance(vdata, dict) and str(vdata.get("state") or "").upper() == "OPEN":
                    pr_number = int(vdata.get("number") or 0) or None
                    pr_url = str(vdata.get("url") or "").strip()
            except (json.JSONDecodeError, ValueError, TypeError):
                pass

        if not pr_url:
            create_cmd = [
                gh_bin,
                "pr",
                "create",
                "--base",
                base_branch,
                "--head",
                branch,
                "--title",
                f"{version}: Technical Spec",
                "--body",
                f"Technical specification generated from uploaded plan (`{filename}`) by Software Architect.",
            ]
            if slug:
                create_cmd.extend(["--repo", slug])
            cp = subprocess.run(
                create_cmd,
                cwd=str(wt_path),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=45,
                check=False,
            )
            if cp.returncode != 0:
                return False, None, "", f"gh pr create failed: {(cp.stderr or cp.stdout).strip()}"
            for line in (cp.stdout or "").splitlines():
                line_s = line.strip()
                if line_s.startswith("http"):
                    pr_url = line_s
                    m_num = re.search(r"/pull/(\d+)\b", pr_url)
                    if m_num:
                        pr_number = int(m_num.group(1))
                    break
            if not pr_number:
                vp2 = subprocess.run(
                    view_cmd,
                    cwd=str(wt_path),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=20,
                    check=False,
                )
                if vp2.returncode == 0 and vp2.stdout.strip():
                    try:
                        vdata2 = json.loads(vp2.stdout)
                        if isinstance(vdata2, dict):
                            pr_number = int(vdata2.get("number") or 0) or None
                            pr_url = pr_url or str(vdata2.get("url") or "").strip()
                    except (json.JSONDecodeError, ValueError, TypeError):
                        pass

    return True, pr_number, pr_url, ""


def _read_plan_log_tail(log_file: str, max_chars: int = 8000) -> str:
    if not log_file:
        return ""
    p = Path(log_file)
    if not p.is_file():
        return ""
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if len(text) > max_chars:
        return text[-max_chars:]
    return text


def get_plan_upload_status(
    project_id: str,
    project_dir: Path | None,
    orch_dir: Path | None,
) -> dict[str, Any]:
    defaults = _architect_plan_defaults(project_dir)
    suggested_version = _infer_next_plan_version(project_dir) if (project_dir and project_dir.is_dir()) else "v0.1.0"
    available = bool(project_dir and project_dir.is_dir() and (shutil.which("pi-profile") or shutil.which("pi")))

    with _PLAN_UPLOAD_LOCK:
        active = dict(_PLAN_UPLOAD_ACTIVE.get(project_id) or {})

    if active:
        pid = active.get("pid")
        if active.get("busy") and isinstance(pid, int) and pid > 0 and not pid_alive(pid):
            # Keep active record until worker thread finalizes; only report non-busy if thread already cleared it
            pass
        run_view = {
            k: v
            for k, v in active.items()
            if k not in ("worktree", "pgid")
        }
        run_view["log_tail"] = _read_plan_log_tail(str(active.get("log_file") or ""))
        return {
            "project": project_id,
            "available": available,
            "suggested_version": suggested_version,
            "defaults": defaults,
            "busy": bool(active.get("busy")),
            "run": run_view,
        }

    disk = _read_plan_status_disk(orch_dir)
    if disk:
        run_view = dict(disk)
        if run_view.get("status") == "running":
            rpid = run_view.get("pid")
            if not (isinstance(rpid, int) and rpid > 0 and pid_alive(rpid)):
                run_view["status"] = "stopped"
        run_view["log_tail"] = _read_plan_log_tail(str(run_view.get("log_file") or ""))
        return {
            "project": project_id,
            "available": available,
            "suggested_version": suggested_version,
            "defaults": defaults,
            "busy": run_view.get("status") == "running",
            "run": run_view,
        }

    return {
        "project": project_id,
        "available": available,
        "suggested_version": suggested_version,
        "defaults": defaults,
        "busy": False,
        "run": None,
    }


def start_plan_to_tech_spec(
    config: MonitorConfig | None,
    project_id: str,
    project_dir: Path,
    orch_dir: Path,
    filename: str,
    content: str,
    version: str = "",
    provider: str = "",
    model: str = "",
    thinking: str = "",
) -> tuple[int, dict[str, Any]]:
    raw_content = str(content or "")
    if not raw_content.strip():
        return HTTPStatus.BAD_REQUEST, {"error": "Uploaded plan.md content is empty."}
    if len(raw_content.encode("utf-8")) > PLAN_UPLOAD_MAX_BYTES:
        return HTTPStatus.BAD_REQUEST, {"error": f"Uploaded plan exceeds maximum size ({PLAN_UPLOAD_MAX_BYTES // 1024} KB)."}

    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(str(filename or "plan.md")).name).strip("-") or "plan.md"
    if not safe_name.lower().endswith((".md", ".markdown", ".txt")):
        safe_name = f"{safe_name}.md"

    req_ver = str(version or "").strip()
    if req_ver:
        if not VERSION_DIR_RE.match(req_ver):
            return HTTPStatus.BAD_REQUEST, {"error": f"Invalid version '{req_ver}'. Expected semver like v0.2.4."}
        target_version = req_ver
    else:
        target_version = _infer_next_plan_version(project_dir, raw_content)

    branch = f"{target_version}-spec"
    base_branch = _resolve_default_base_branch(project_dir)

    defaults = _architect_plan_defaults(project_dir)
    eff_provider = str(provider or "").strip() or defaults["provider"]
    eff_model = str(model or "").strip() or defaults["model"]
    eff_thinking = str(thinking or "").strip().lower() or defaults["thinking"]
    if eff_thinking not in VALID_THINKING_LEVELS:
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid thinking level '{eff_thinking}'."}

    pf = _find_architect_profile_json(project_dir)
    use_pi_profile = bool(shutil.which("pi-profile") and pf is not None)
    pi_bin = shutil.which("pi")
    if not use_pi_profile and not pi_bin:
        return HTTPStatus.BAD_REQUEST, {"error": "Neither `pi-profile` nor `pi` CLI was found in PATH."}

    with _PLAN_UPLOAD_LOCK:
        cur = _PLAN_UPLOAD_ACTIVE.get(project_id)
        if cur and cur.get("busy"):
            return HTTPStatus.CONFLICT, {
                "error": f"A plan-to-spec run for {cur.get('version') or 'this project'} is already in progress."
            }

        pdir = _plan_upload_dir(orch_dir)
        pdir.mkdir(parents=True, exist_ok=True)
        ts_id = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
        run_id = f"plan-{target_version}-{ts_id}-{secrets.token_hex(2)}"
        plan_path = pdir / f"{run_id}-{safe_name}"
        plan_path.write_text(raw_content, encoding="utf-8")
        log_path = pdir / f"{run_id}.log"
        now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        active_rec: dict[str, Any] = {
            "id": run_id,
            "busy": True,
            "status": "running",
            "filename": safe_name,
            "plan_path": str(plan_path),
            "version": target_version,
            "branch": branch,
            "base_branch": base_branch,
            "provider": eff_provider,
            "model": eff_model,
            "thinking": eff_thinking,
            "pid": None,
            "pgid": None,
            "worktree": "",
            "started_utc": now_utc,
            "completed_utc": "",
            "pr_number": None,
            "pr_url": "",
            "error": "",
            "log_file": str(log_path),
        }
        _PLAN_UPLOAD_ACTIVE[project_id] = active_rec
        _write_plan_status_disk(
            orch_dir,
            {k: v for k, v in active_rec.items() if k not in ("busy", "worktree", "pgid")},
        )

    rendered_dir = orch_dir / "rendered-agents"
    rendered_doc = agent_registry.write_rendered_role_profile(
        "software-architect",
        project_dir,
        rendered_dir,
        agents_dir=_ACTIVE_AGENTS_DIR,
        scan_roots=_ACTIVE_SCAN_ROOTS or None,
    )
    doc_ref = str(rendered_doc) if rendered_doc else "agents/software-architect.md"
    instr = _load_architect_profile_instructions(project_dir)
    prompt = _build_plan_to_tech_spec_prompt(
        project_dir=project_dir,
        version=target_version,
        branch=branch,
        base_branch=base_branch,
        plan_path=plan_path,
        filename=safe_name,
        doc_ref=doc_ref,
    )

    if use_pi_profile:
        cmd = [
            "pi-profile",
            "software-architect",
            "--",
            "-p",
            "--provider",
            eff_provider,
            "--model",
            eff_model,
            "--thinking",
            eff_thinking,
            "--no-session",
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
            "--exclude-tools",
            "subagent,openwiki_*",
            "--approve",
        ]
    else:
        cmd = [
            str(pi_bin),
            "-p",
            "--provider",
            eff_provider,
            "--model",
            eff_model,
            "--thinking",
            eff_thinking,
            "--no-session",
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
            "--exclude-tools",
            "subagent,openwiki_*",
            "--approve",
        ]
    if instr:
        cmd.extend(["--append-system-prompt", f"## Role Profile Instructions (software-architect)\n\n{instr}"])
    cmd.extend(["--", prompt])

    def _worker() -> None:
        wt_path: Path | None = None
        env = _clean_pi_child_env()
        if eff_provider == "antigravity":
            env["ANTIGRAVITY_ACP_DANGEROUSLY_SKIP_PERMISSIONS"] = "1"
            env["ANTIGRAVITY_ACP_AUTO_APPROVE"] = "1"
            env["ANTIGRAVITY_ACP_MODE"] = "auto"

        final_status = "failed"
        err_msg = ""
        pr_number: int | None = None
        pr_url = ""

        try:
            with log_path.open("w", encoding="utf-8", buffering=1) as lf:
                lf.write(
                    f"=== PLAN UPLOAD -> SOFTWARE ARCHITECT START ===\n"
                    f"Run ID:   {run_id}\n"
                    f"Plan:     {safe_name} ({plan_path})\n"
                    f"Version:  {target_version} (branch {branch} off {base_branch})\n"
                    f"Model:    {eff_provider}/{eff_model} (thinking={eff_thinking})\n"
                    f"UTC:      {now_utc}\n"
                    f"===============================================\n"
                )
                wt_path = _prepare_plan_spec_worktree(project_dir, target_version, branch, base_branch)
                with _PLAN_UPLOAD_LOCK:
                    active_rec["worktree"] = str(wt_path)
                lf.write(f"Worktree: {wt_path}\n\n")

                proc = subprocess.Popen(
                    cmd,
                    cwd=str(wt_path),
                    stdin=subprocess.DEVNULL,
                    stdout=lf,
                    stderr=subprocess.STDOUT,
                    env=env,
                    start_new_session=True,
                )
                with _PLAN_UPLOAD_LOCK:
                    active_rec["pid"] = proc.pid
                    try:
                        active_rec["pgid"] = os.getpgid(proc.pid)
                    except OSError:
                        active_rec["pgid"] = proc.pid

                try:
                    rc = proc.wait(timeout=PLAN_UPLOAD_TIMEOUT_SEC)
                except subprocess.TimeoutExpired:
                    _terminate_pgid_or_pid(active_rec.get("pgid"), proc.pid)
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        pass
                    rc = -15
                    err_msg = f"Software Architect timed out after {int(PLAN_UPLOAD_TIMEOUT_SEC)}s."

                lf.write(
                    f"\n=== SOFTWARE ARCHITECT EXIT code={rc} utc={datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} ===\n"
                )

                with _PLAN_UPLOAD_LOCK:
                    was_stopped = active_rec.get("status") == "stopped"

                if was_stopped:
                    final_status = "stopped"
                    err_msg = ""
                elif rc == 0:
                    ok_pr, pr_number, pr_url, fin_err = _finalize_plan_pr(
                        project_dir=project_dir,
                        wt_path=wt_path,
                        version=target_version,
                        branch=branch,
                        base_branch=base_branch,
                        filename=safe_name,
                    )
                    if ok_pr:
                        final_status = "completed"
                        if pr_url:
                            lf.write(f"PR Ready: {pr_url}\n")
                    else:
                        final_status = "failed"
                        err_msg = fin_err
                        lf.write(f"Finalize error: {fin_err}\n")
                else:
                    final_status = "failed"
                    if not err_msg:
                        err_msg = f"Software Architect exited with code {rc}."
        except Exception as exc:
            final_status = "failed"
            err_msg = str(exc)
            try:
                with log_path.open("a", encoding="utf-8") as lf:
                    lf.write(f"\n=== PLAN UPLOAD ERROR: {exc} ===\n")
            except OSError:
                pass
        finally:
            _cleanup_plan_spec_worktree(project_dir, wt_path)
            done_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            with _PLAN_UPLOAD_LOCK:
                if active_rec.get("status") == "stopped":
                    final_status = "stopped"
                active_rec["busy"] = False
                active_rec["status"] = final_status
                active_rec["completed_utc"] = done_utc
                active_rec["pr_number"] = pr_number
                active_rec["pr_url"] = pr_url
                active_rec["error"] = err_msg
                active_rec["pid"] = None
                active_rec["pgid"] = None
                active_rec["worktree"] = ""
                snapshot_disk = {k: v for k, v in active_rec.items() if k not in ("busy", "worktree", "pgid")}
            _write_plan_status_disk(orch_dir, snapshot_disk)
            _invalidate_project_cache(project_id=project_id, project_dir=project_dir, orch_dir=orch_dir)
            if final_status == "completed":
                with _PR_CACHE_LOCK:
                    _PR_CACHE.clear()
                try:
                    fetch_github_spec_prs(project_dir, orch_dir, force_refresh=True)
                except Exception:
                    pass
                if config is not None:
                    try:
                        check_and_auto_start_new_prs(config, force_refresh=True)
                    except Exception:
                        pass

    threading.Thread(target=_worker, daemon=True).start()
    return HTTPStatus.OK, get_plan_upload_status(project_id, project_dir, orch_dir)


def stop_plan_to_tech_spec(
    project_id: str,
    project_dir: Path | None,
    orch_dir: Path | None,
) -> tuple[int, dict[str, Any]]:
    with _PLAN_UPLOAD_LOCK:
        cur = _PLAN_UPLOAD_ACTIVE.get(project_id)
        if not cur or not cur.get("busy"):
            return HTTPStatus.OK, get_plan_upload_status(project_id, project_dir, orch_dir)
        cur["status"] = "stopped"
        pid = cur.get("pid")
        pgid = cur.get("pgid")
    _terminate_pgid_or_pid(pgid if isinstance(pgid, int) else None, pid if isinstance(pid, int) else None)
    return HTTPStatus.OK, get_plan_upload_status(project_id, project_dir, orch_dir)


def get_stage_remediation_passes(stage_id: str) -> int:
    norm = normalize_auto_start_stage(stage_id) or str(stage_id or "").strip().upper()
    with _AUTO_START_LOCK:
        rem = _AUTO_START_STATE.get("remediation_passes") or {}
        coerced = _coerce_remediation_passes(rem.get(norm))
    return coerced if coerced is not None else DEFAULT_REMEDIATION_PASSES


def _remediation_pass_child_env(stage_id: str | None = None) -> dict[str, str]:
    env = _clean_pi_child_env()
    design_passes = get_stage_remediation_passes("REVIEW-DESIGN")
    art_passes = get_stage_remediation_passes("REVIEW-ART")
    env["WORKFLOW_REVIEW_DESIGN_REMEDIATION_PASSES"] = str(design_passes)
    env["WORKFLOW_REVIEW_ART_REMEDIATION_PASSES"] = str(art_passes)
    if stage_id in REVIEW_REMEDIATION_PASS_STAGES:
        env["WORKFLOW_STAGE_REMEDIATION_PASSES"] = str(get_stage_remediation_passes(stage_id))
    return env


def get_automation_snapshot() -> dict[str, Any]:
    with _AUTO_START_LOCK:
        stages = dict(_AUTO_START_STATE.get("stages") or {sid: False for sid in PRIMARY_AUTO_START_STAGES})
        stages["PRODUCT-MANAGER"] = bool(_AUTO_START_STATE["enabled"])
        rem_raw = _AUTO_START_STATE.get("remediation_passes") or {}
        rem_passes: dict[str, int] = {}
        for sid in REVIEW_REMEDIATION_PASS_STAGES:
            coerced = _coerce_remediation_passes(rem_raw.get(sid))
            rem_passes[sid] = coerced if coerced is not None else DEFAULT_REMEDIATION_PASSES
        return {
            "enabled": bool(_AUTO_START_STATE["enabled"]),
            "armed_utc": _AUTO_START_STATE["armed_utc"],
            "seen_count": len(_AUTO_START_STATE["seen_keys"]),
            "last_event": _AUTO_START_STATE["last_event"],
            "stages": {sid: bool(stages.get(sid, False)) for sid in PRIMARY_AUTO_START_STAGES},
            "remediation_passes": rem_passes,
        }


def _pr_seen_key(project_id: str, pr: dict[str, Any]) -> str:
    return f"{project_id}:{pr.get('version','')}:{pr.get('number',0)}:{pr.get('head_sha','')}"


def set_automation_enabled(config: MonitorConfig, enabled: bool) -> dict[str, Any]:
    """Enable or disable automatic pipeline start (Product Manager stage) for newly detected open vX.Y.Z-spec PRs."""
    if not enabled:
        with _AUTO_START_LOCK:
            _AUTO_START_STATE["enabled"] = False
            _AUTO_START_STATE["armed_utc"] = None
            _AUTO_START_STATE["seen_keys"] = set()
            _AUTO_START_STATE.setdefault("stages", {sid: False for sid in PRIMARY_AUTO_START_STAGES})
            _AUTO_START_STATE["stages"]["PRODUCT-MANAGER"] = False
            stages_copy = dict(_AUTO_START_STATE["stages"])
        _save_persisted_auto_start_stages(stages_copy)
        with _CACHE_LOCK:
            _CACHE.clear()
        return get_automation_snapshot()

    # Snapshot already-open PRs so arming automation only triggers on genuinely NEW PRs / commits
    seen: set[str] = set()
    for proj in config.get_projects():
        if not proj.get("local_cloned") or not proj.get("path"):
            continue
        p_dir = Path(proj["path"])
        if _resolve_pipeline_script(p_dir) is None:
            continue
        o_dir = Path(proj["orch_dir"]) if proj.get("orch_dir") else resolve_orch_dir(p_dir, config.explicit_orch_rel)
        snap = fetch_github_spec_prs(p_dir, o_dir, force_refresh=False, github_slug=proj.get("github_slug") or None)
        for pr in snap.get("prs", []):
            seen.add(_pr_seen_key(proj["id"], pr))

    with _AUTO_START_LOCK:
        _AUTO_START_STATE["enabled"] = True
        _AUTO_START_STATE["armed_utc"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _AUTO_START_STATE["seen_keys"] = seen
        _AUTO_START_STATE.setdefault("stages", {sid: False for sid in PRIMARY_AUTO_START_STAGES})
        _AUTO_START_STATE["stages"]["PRODUCT-MANAGER"] = True
        stages_copy = dict(_AUTO_START_STATE["stages"])
    _save_persisted_auto_start_stages(stages_copy)
    with _CACHE_LOCK:
        _CACHE.clear()
    return get_automation_snapshot()


def normalize_auto_start_stage(raw_stage: str) -> str | None:
    key = str(raw_stage or "").strip().lower()
    return _AUTO_START_STAGE_ALIASES.get(key)


def set_stage_auto_start(
    config: MonitorConfig,
    stage_id: str,
    enabled: bool,
    *,
    trigger_handoffs: bool = True,
) -> tuple[int, dict[str, Any]]:
    """Enable or disable Auto-Start for a supported pipeline, review, or release stage."""
    norm = normalize_auto_start_stage(stage_id)
    if not norm:
        supported = ", ".join(PRIMARY_AUTO_START_STAGES)
        return HTTPStatus.BAD_REQUEST, {"error": f"Unsupported auto-start stage '{stage_id}'. Expected one of: {supported}."}
    if norm == "PRODUCT-MANAGER":
        return HTTPStatus.OK, set_automation_enabled(config, enabled)

    with _AUTO_START_LOCK:
        _AUTO_START_STATE.setdefault("stages", {sid: False for sid in PRIMARY_AUTO_START_STAGES})
        _AUTO_START_STATE["stages"][norm] = bool(enabled)
        reset_sup = _AUTO_START_STATE.setdefault("reset_suppressed", {})
        for rk in [k for k in reset_sup if len(k) == 3 and k[2] == norm]:
            reset_sup.pop(rk, None)
        if not enabled:
            _AUTO_START_STATE["handoff_seen_keys"] = {
                k for k in _AUTO_START_STATE.get("handoff_seen_keys", set()) if f":{norm}:" not in k
            }
        stages_copy = dict(_AUTO_START_STATE["stages"])
        sup_copy = dict(reset_sup)
    _save_persisted_auto_start_stages(stages_copy, reset_suppressed=sup_copy)
    with _CACHE_LOCK:
        _CACHE.clear()

    if enabled and trigger_handoffs:
        check_and_auto_start_handoffs(config)

    return HTTPStatus.OK, get_automation_snapshot()


def set_stage_remediation_passes(stage_id: str, passes: Any) -> tuple[int, dict[str, Any]]:
    """Configure the allowed number of remediation passes for REVIEW-DESIGN or REVIEW-ART."""
    norm = normalize_auto_start_stage(stage_id)
    if norm not in REVIEW_REMEDIATION_PASS_STAGES:
        supported = ", ".join(REVIEW_REMEDIATION_PASS_STAGES)
        return HTTPStatus.BAD_REQUEST, {
            "error": f"Unsupported remediation pass stage '{stage_id}'. Expected one of: {supported}."
        }
    parsed = _coerce_remediation_passes(passes)
    if parsed is None:
        return HTTPStatus.BAD_REQUEST, {
            "error": f"Invalid remediation_passes '{passes}'. Expected integer between {MIN_REMEDIATION_PASSES} and {MAX_REMEDIATION_PASSES}."
        }

    with _AUTO_START_LOCK:
        _AUTO_START_STATE.setdefault("stages", {sid: False for sid in PRIMARY_AUTO_START_STAGES})
        rem = _AUTO_START_STATE.setdefault(
            "remediation_passes",
            {sid: DEFAULT_REMEDIATION_PASSES for sid in REVIEW_REMEDIATION_PASS_STAGES},
        )
        rem[norm] = parsed
        stages_copy = dict(_AUTO_START_STATE["stages"])
        rem_copy = dict(rem)
    _save_persisted_auto_start_stages(stages_copy, remediation_passes=rem_copy)
    with _CACHE_LOCK:
        _CACHE.clear()
    return HTTPStatus.OK, get_automation_snapshot()


def _handoff_files(orch_dir: Path, version: str, *, stage_id: str = "") -> dict[Path, tuple[int, int]]:
    """Detect a concurrent dispatch, exit or reset during the launch check."""
    root = orch_dir / version
    files: dict[Path, tuple[int, int]] = {}
    ignored_exact = {"pipeline-runner.log", "health.log", "alerts.log", "monitor.log"}
    stage1_siblings = {"STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART"}
    ignore_siblings = (stage1_siblings - {stage_id}) if stage_id in stage1_siblings else set()
    for folder, pattern in (
        (root, "*.log"),
        (root, "*.json"),
        (root / "rechecks", "*.log"),
        (root / ".monitor-resets", "*.reset"),
        (orch_dir / "active", "*.json"),
    ):
        if not folder.is_dir():
            continue
        for path in folder.glob(pattern):
            name = path.name
            if name in ignored_exact or name.startswith("stage-action-"):
                continue
            # A continuously-running supervisor ORCHESTRATOR log, parallel Stage 1 sibling logs,
            # or unrelated active versions must not cause spurious TOCTOU rejections.
            if folder == root and name.startswith("ORCHESTRATOR-") and name.endswith(".log"):
                continue
            if ignore_siblings:
                stem = name[:-len(".exit.json")] if name.endswith(".exit.json") else path.stem
                ts_m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]+?)-\d{8}-\d{6}$", stem)
                cand_tid = ts_m.group(1) if ts_m else stem
                mapped = match_post_impl_stage(cand_tid, version)
                if mapped in ignore_siblings:
                    continue
            if folder == orch_dir / "active":
                meta = safe_read_json(path)
                if isinstance(meta, dict) and not _meta_matches_version(meta, version):
                    continue
            try:
                stat = path.stat()
            except OSError:
                continue
            files[path] = (stat.st_mtime_ns, stat.st_size)
    return files


def _compute_post_exec_dep_sig(node: dict[str, Any], by_id: dict[str, dict[str, Any]], version: str) -> str:
    deps = set(node.get("depends_on") or [])
    deps.update(tid for tid, n in by_id.items() if n.get("kind") == "ticket")
    if "CODE-REVIEW" in deps:
        deps.update(by_id["CODE-REVIEW"].get("depends_on") or [])
    dep_parts = [node.get("integration_sha") or version]
    for d in sorted(deps):
        dn = by_id.get(d) or {}
        d_runs = dn.get("runs") or []
        last_r = d_runs[-1] if d_runs else {}
        last_tok = str(last_r.get("run_id") or last_r.get("completed_utc") or len(d_runs))
        dep_parts.append(f"{d}:{dn.get('status', '')}:{len(d_runs)}:{last_tok}")
    return ",".join(dep_parts) or version


def _capture_handoff_upstream_token(
    project_dir: Path,
    orch_dir: Path,
    version: str,
    stage_id: str,
) -> str | None:
    """Capture the current upstream token for `stage_id` right after an explicit Reset so watcher doesn't immediately re-hijack."""
    if stage_id in ("SOFTWARE-ARCHITECT", "ORCHESTRATOR"):
        pstate = safe_read_json(orch_dir / version / "pipeline-state.json")
        if not isinstance(pstate, dict):
            return None
        stages = pstate.get("stages") or {}
        if stage_id == "SOFTWARE-ARCHITECT":
            pm_st = stages.get("PRODUCT-MANAGER") or {}
            if pm_st.get("status") in ("completed", "skipped"):
                return str(pm_st.get("run_id") or pstate.get("updated_utc") or "")
        elif stage_id == "ORCHESTRATOR":
            sa_st = stages.get("SOFTWARE-ARCHITECT") or {}
            if sa_st.get("status") == "completed":
                return str(sa_st.get("run_id") or pstate.get("updated_utc") or "")
        return None
    if stage_id in POST_EXEC_AUTO_START_STAGES:
        try:
            st = collect_state(
                project_dir=project_dir,
                project_id=project_dir.name,
                projects_list=[],
                requested_version=version,
                explicit_orch_rel=str(orch_dir),
                local_cloned=True,
            )
            by_id = {n["id"]: n for n in (st.get("nodes") or []) if isinstance(n, dict) and n.get("id")}
            node = by_id.get(stage_id)
            if node and node.get("status") == "ready":
                return _compute_post_exec_dep_sig(node, by_id, version)
        except Exception:
            return None
    return None


def check_and_auto_start_handoffs(config: MonitorConfig) -> list[dict[str, Any]]:
    """Auto-start enabled pipeline, review, or release stages when their upstream handoff is complete."""
    with _AUTO_START_LOCK:
        stages_cfg = dict(_AUTO_START_STATE.get("stages") or {})
        sa_auto = bool(stages_cfg.get("SOFTWARE-ARCHITECT"))
        orch_auto = bool(stages_cfg.get("ORCHESTRATOR"))
        post_auto = [sid for sid in POST_EXEC_AUTO_START_STAGES if stages_cfg.get(sid)]
    if not (sa_auto or orch_auto or post_auto):
        return []

    started_events: list[dict[str, Any]] = []
    all_projects = config.get_projects()
    for proj in all_projects:
        if not proj.get("local_cloned") or not proj.get("path"):
            continue
        p_dir = Path(proj["path"])
        if _resolve_pipeline_script(p_dir) is None:
            continue
        o_dir = Path(proj["orch_dir"]) if proj.get("orch_dir") else resolve_orch_dir(p_dir, config.explicit_orch_rel)
        if not o_dir.is_dir():
            continue
        o_dir_key = str(o_dir.resolve())
        gh_slug = (proj.get("github_slug") or "").strip() or _parse_github_slug(p_dir)
        active_gh_versions: set[str] | None = None
        if gh_slug:
            gh_snap = fetch_github_spec_prs(p_dir, o_dir, force_refresh=False, github_slug=gh_slug)
            # Only apply strict closed-version filtering when GitHub responded cleanly (or cached versions exist)
            if not gh_snap.get("error") or gh_snap.get("github_versions"):
                active_gh_versions = set(gh_snap.get("github_versions") or [])
        for ver_dir in sorted(o_dir.iterdir()):
            if not ver_dir.is_dir() or ver_dir.name == "active" or not VERSION_DIR_RE.match(ver_dir.name):
                continue
            pstate = safe_read_json(ver_dir / "pipeline-state.json")
            pstate_dict = pstate if isinstance(pstate, dict) else {}
            rpid = pstate_dict.get("runner_pid")
            if pstate_dict.get("status") == "running" and isinstance(rpid, int) and pid_alive(rpid):
                continue
            stages = pstate_dict.get("stages") or {}
            version = str(pstate_dict.get("version") or ver_dir.name)
            if not VERSION_DIR_RE.match(version):
                continue
            # Fast-path: on GitHub-backed repos, skip historical/closed version dirs before invoking collect_state
            if active_gh_versions is not None and version not in active_gh_versions:
                continue
            if _get_live_launched_pid(o_dir, version, ["__PIPELINE__"]) is not None:
                continue
            branch = str(pstate_dict.get("branch") or f"{version}-spec")
            pr_num = pstate_dict.get("pr_number")
            pr_int: int | None = None
            if pr_num not in (None, ""):
                try:
                    pr_int = int(pr_num)
                except (TypeError, ValueError):
                    pr_int = None

            candidates: list[tuple[str, str, str, str]] = []
            if pstate_dict:
                pm_st = stages.get("PRODUCT-MANAGER") or {}
                sa_st = stages.get("SOFTWARE-ARCHITECT") or {}
                orch_st = stages.get("ORCHESTRATOR") or {}

                if (
                    sa_auto
                    and pm_st.get("status") in ("completed", "skipped")
                    and str(sa_st.get("status") or "pending") in ("pending", "")
                    and _find_live_stage_pid(o_dir, version, "SOFTWARE-ARCHITECT", project_dir=p_dir) is None
                ):
                    candidates.append(
                        ("SOFTWARE-ARCHITECT", "software-architect", branch, str(pm_st.get("run_id") or pstate_dict.get("updated_utc") or ""))
                    )
                elif (
                    orch_auto
                    and sa_st.get("status") in ("completed", "skipped")
                    and str(orch_st.get("status") or "pending") in ("pending", "")
                    and _find_live_stage_pid(o_dir, version, "ORCHESTRATOR", project_dir=p_dir) is None
                ):
                    candidates.append(
                        ("ORCHESTRATOR", "orchestrator", branch, str(sa_st.get("run_id") or pstate_dict.get("updated_utc") or ""))
                    )

            if post_auto:
                try:
                    st = collect_state(
                        project_dir=p_dir,
                        project_id=str(proj["id"]),
                        projects_list=all_projects,
                        requested_version=version,
                        explicit_orch_rel=config.explicit_orch_rel,
                        github_slug=proj.get("github_slug") or None,
                        local_cloned=True,
                        project_name_override=proj.get("name"),
                        github_url=str(proj.get("github_url") or ""),
                        fresh=False,
                    )
                    # Guard: on GitHub-backed repos, closed/stale local version dirs must NOT evaluate an active PR's state
                    if str((st.get("project") or {}).get("version") or "") != version:
                        st = None
                except Exception:
                    st = None
                if isinstance(st, dict):
                    by_id = {n["id"]: n for n in (st.get("nodes") or []) if isinstance(n, dict) and n.get("id")}
                    orch_node = by_id.get("ORCHESTRATOR")
                    if orch_node and orch_node.get("status") == "running":
                        post_auto_targets: list[str] = []
                    else:
                        post_auto_targets = post_auto
                    for sid in post_auto_targets:
                        node = by_id.get(sid)
                        if not node or not node.get("prereqs_met") or node.get("status") != "ready" or node.get("stopped_by_user"):
                            continue
                        if _find_live_stage_pid(o_dir, version, sid, project_dir=p_dir) is not None:
                            continue
                        dep_sig = _compute_post_exec_dep_sig(node, by_id, version)
                        target_br = node["launch_branch"]
                        candidates.append(
                            (
                                sid,
                                str(node.get("role_key") or ""),
                                target_br,
                                dep_sig,
                            )
                        )

            for target_stage, role_key, target_branch, upstream_token in candidates:
                with _LAUNCH_LOCK:
                    if (o_dir_key, version, target_stage) in _RESETTING_STAGES:
                        continue
                sup_key = (o_dir_key, version, target_stage)
                hkey = f"{proj['id']}:{version}:{target_stage}:{upstream_token}"
                with _AUTO_START_LOCK:
                    reset_sup = _AUTO_START_STATE.setdefault("reset_suppressed", {})
                    if sup_key in reset_sup:
                        if reset_sup[sup_key] == upstream_token:
                            continue
                        reset_sup.pop(sup_key, None)
                    seen_h = _AUTO_START_STATE.setdefault("handoff_seen_keys", set())
                    if hkey in seen_h:
                        continue
                    seen_h.add(hkey)
                status_code, resp = run_stage_action(
                    project_dir=p_dir,
                    orch_dir=o_dir,
                    version=version,
                    stage_id=target_stage,
                    action="start",
                    branch=target_branch,
                    pr_number=pr_int,
                    role=role_key,
                )
                if status_code == HTTPStatus.CONFLICT:
                    with _AUTO_START_LOCK:
                        _AUTO_START_STATE.get("handoff_seen_keys", set()).discard(hkey)
                    continue
                ev = {
                    "time_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "project": proj["id"],
                    "pr_number": pr_int,
                    "version": version,
                    "stage": target_stage,
                    "started": status_code == HTTPStatus.OK,
                    "pid": resp.get("pid"),
                    "error": resp.get("error", ""),
                }
                with _AUTO_START_LOCK:
                    _AUTO_START_STATE["last_event"] = ev
                started_events.append(ev)
    return started_events


def check_and_auto_start_new_prs(config: MonitorConfig, force_refresh: bool = True) -> list[dict[str, Any]]:
    """Scan local toolkit repos for newly opened vX.Y.Z-spec PRs and auto-start when armed."""
    with _AUTO_START_LOCK:
        if not _AUTO_START_STATE["enabled"]:
            return []

    started_events: list[dict[str, Any]] = []
    for proj in config.get_projects():
        if not proj.get("local_cloned") or not proj.get("path"):
            continue
        p_dir = Path(proj["path"])
        if _resolve_pipeline_script(p_dir) is None:
            continue
        o_dir = Path(proj["orch_dir"]) if proj.get("orch_dir") else resolve_orch_dir(p_dir, config.explicit_orch_rel)
        snap = fetch_github_spec_prs(p_dir, o_dir, force_refresh=force_refresh, github_slug=proj.get("github_slug") or None)
        for pr in snap.get("prs", []):
            if pr.get("is_draft") or pr.get("pipeline_status") == "running":
                continue
            skey = _pr_seen_key(proj["id"], pr)
            with _AUTO_START_LOCK:
                if not _AUTO_START_STATE["enabled"] or skey in _AUTO_START_STATE["seen_keys"]:
                    continue
                _AUTO_START_STATE["seen_keys"].add(skey)

            status_code, resp = start_pipeline_run(
                project_dir=p_dir,
                orch_dir=o_dir,
                version=str(pr.get("version") or ""),
                branch=str(pr.get("branch") or ""),
                pr_number=int(pr.get("number") or 0) or None,
                head_sha=str(pr.get("head_sha") or ""),
                overrides=pr.get("spec_overrides") if isinstance(pr.get("spec_overrides"), dict) else {},
                project_id=str(proj["id"]),
            )
            if status_code == HTTPStatus.CONFLICT:
                with _AUTO_START_LOCK:
                    _AUTO_START_STATE.get("seen_keys", set()).discard(skey)
                continue
            ev = {
                "time_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "project": proj["id"],
                "pr_number": pr.get("number"),
                "version": pr.get("version"),
                "started": status_code == HTTPStatus.OK,
                "pid": resp.get("pid"),
                "error": resp.get("error", ""),
            }
            with _AUTO_START_LOCK:
                _AUTO_START_STATE["last_event"] = ev
            started_events.append(ev)
    return started_events


def _overseer_dir(orch_dir: Path, version: str) -> Path:
    return orch_dir / version / "overseer"


def _find_overseer_profile_json(project_dir: Path | None) -> Path | None:
    if project_dir and project_dir.is_dir():
        proj_p = project_dir / ".pi" / "profiles" / "overseer.json"
        if proj_p.is_file():
            return proj_p
    global_p = (
        Path(os.environ.get("PI_PROFILE_SWITCH_DIR") or (Path.home() / ".pi-profile-switch"))
        / "profiles"
        / "overseer.json"
    )
    if global_p.is_file():
        return global_p
    return None


def _find_overseer_spec_md(project_dir: Path | None) -> Path | None:
    if project_dir and project_dir.is_dir():
        proj_md = project_dir / "agents" / "overseer.md"
        if proj_md.is_file():
            return proj_md
    global_md = (
        Path(os.environ.get("PI_PROFILE_SWITCH_DIR") or (Path.home() / ".pi-profile-switch"))
        / "agents"
        / "overseer.md"
    )
    if global_md.is_file():
        return global_md
    return None


def _load_overseer_profile_instructions(project_dir: Path | None) -> str:
    rendered = agent_registry.render_role_profile(
        "overseer",
        project_dir,
        agents_dir=_ACTIVE_AGENTS_DIR,
        scan_roots=_ACTIVE_SCAN_ROOTS or None,
    ).get("rendered") or ""
    if rendered.strip():
        return rendered.strip()
    pf = _find_overseer_profile_json(project_dir)
    if pf:
        data = safe_read_json(pf)
        if isinstance(data, dict) and data.get("instructions"):
            return str(data["instructions"]).strip()
    md = _find_overseer_spec_md(project_dir)
    if md:
        return f"You are operating as the Overseer. Read `{md}` in full and follow it strictly."
    return (
        "You are operating as the Overseer outside the pipeline. Stay strictly control-plane only; "
        "delegate infra/merge/remediation beyond control-plane to a higher-capable model agent."
    )


def _resolve_overseer_models(
    project_dir: Path | None,
    orch_dir: Path | None,
    version: str,
) -> tuple[dict[str, str], dict[str, str]]:
    """Resolve effective (overseer_cfg, remediator_cfg) honoring run overrides > user defaults > fallback."""
    defaults = get_role_defaults(project_dir) if (project_dir and project_dir.is_dir()) else {
        k: dict(v) for k, v in FALLBACK_ROLE_DEFAULTS.items()
    }
    ov_cfg = dict(defaults.get("overseer") or FALLBACK_ROLE_DEFAULTS["overseer"])
    rem_cfg = dict(defaults.get("overseer-remediator") or FALLBACK_ROLE_DEFAULTS["overseer-remediator"])

    if orch_dir and version and VERSION_DIR_RE.match(version):
        raw_ov = safe_read_json(orch_dir / version / "run-overrides.json")
        roles_map = raw_ov.get("roles") if isinstance(raw_ov, dict) and isinstance(raw_ov.get("roles"), dict) else {}
        for target_cfg, role_key in ((ov_cfg, "overseer"), (rem_cfg, "overseer-remediator")):
            override = roles_map.get(role_key)
            if isinstance(override, dict):
                if override.get("provider"):
                    target_cfg["provider"] = str(override["provider"]).strip()
                if override.get("model"):
                    target_cfg["model"] = str(override["model"]).strip()
                if override.get("thinking"):
                    target_cfg["thinking"] = str(override["thinking"]).strip().lower()
    return ov_cfg, rem_cfg


def _default_overseer_state(version: str = "", project_id: str = "") -> dict[str, Any]:
    return {
        "status": "sleeping",
        "project_id": project_id,
        "version": version,
        "pr_number": None,
        "branch": "",
        "woken_utc": None,
        "woken_reason": "",
        "slept_utc": None,
        "slept_reason": "",
        "last_heartbeat_utc": None,
        "last_turn_utc": None,
        "last_turn_trigger": "",
        "last_verdict": "",
        "last_summary": "",
        "last_success_verdict": "",
        "last_success_utc": None,
        "rate_limit_count": 0,
        "retry_after_ts": 0.0,
        "session_file": "",
        "session_turn_count": 0,
        "turn_count": 0,
        "intervention_count": 0,
        "delegation_count": 0,
        "seen_anomalies": {},
        "anomaly_retry_ts": {},
        "anomaly_cooldown_ts": {},
        "busy": False,
        "pid": None,
        "pgid": None,
        "turn_started_ts": 0.0,
        "active_trigger": "",
        "log_file": "",
        "last_error": "",
        "pr_merged_confirmed": False,
        "release_lock_completed": False,
    }


def _read_overseer_state(orch_dir: Path, version: str, project_id: str = "") -> dict[str, Any]:
    base = _default_overseer_state(version=version, project_id=project_id)
    if not version or not VERSION_DIR_RE.match(version):
        return base
    data = safe_read_json(_overseer_dir(orch_dir, version) / "state.json")
    if isinstance(data, dict):
        base.update(data)
    if not base.get("version"):
        base["version"] = version
    if project_id and not base.get("project_id"):
        base["project_id"] = project_id
    return base


def _write_overseer_state(orch_dir: Path, version: str, st: dict[str, Any]) -> None:
    if not version or not VERSION_DIR_RE.match(version):
        return
    odir = _overseer_dir(orch_dir, version)
    odir.mkdir(parents=True, exist_ok=True)
    path = odir / "state.json"
    tmp = _unique_tmp_path(path)
    tmp.write_text(json.dumps(st, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _append_overseer_journal(orch_dir: Path, version: str, entry: dict[str, Any]) -> None:
    if not version or not VERSION_DIR_RE.match(version):
        return
    odir = _overseer_dir(orch_dir, version)
    odir.mkdir(parents=True, exist_ok=True)
    jpath = odir / "journal.jsonl"
    rec = dict(entry)
    rec.setdefault("utc", datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    try:
        with jpath.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _read_overseer_journal(orch_dir: Path, version: str, limit: int = 30) -> list[dict[str, Any]]:
    if not version or not VERSION_DIR_RE.match(version):
        return []
    jpath = _overseer_dir(orch_dir, version) / "journal.jsonl"
    if not jpath.is_file():
        return []
    entries: list[dict[str, Any]] = []
    try:
        for line in jpath.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    entries.append(obj)
            except json.JSONDecodeError:
                continue
    except OSError:
        return []
    return entries[-limit:][::-1]


def _overseer_check_interval_sec() -> float:
    raw = os.environ.get("WORKFLOW_OVERSEER_CHECK_INTERVAL_SEC", "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return OVERSEER_PERIODIC_CHECK_SEC


def _overseer_turn_timeout_sec() -> float:
    raw = os.environ.get("WORKFLOW_OVERSEER_TURN_TIMEOUT_SEC", "").strip()
    if raw:
        try:
            return max(30.0, float(raw))
        except ValueError:
            pass
    return OVERSEER_TURN_TIMEOUT_SEC


def _check_pr_merged_status(
    project_dir: Path,
    version: str,
    pr_number: int | None = None,
    github_slug: str | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Query GitHub CLI (`gh`) to verify whether the milestone PR has been merged."""
    slug = (github_slug or "").strip() or (_parse_github_slug(project_dir) or "")
    cache_key = (slug or str(project_dir.resolve()), f"{version}:{pr_number or ''}")
    now = time.monotonic()
    with _OVERSEER_LOCK:
        cached = _OVERSEER_PR_MERGE_CACHE.get(cache_key)
        if cached and not force_refresh and (now - cached[0]) < OVERSEER_PR_MERGE_CACHE_TTL_SEC:
            return dict(cached[1])

    result: dict[str, Any] = {
        "checked": False,
        "merged": False,
        "state": "UNKNOWN",
        "merged_at": "",
        "pr_number": pr_number,
        "error": "",
    }
    if not slug or not shutil.which("gh"):
        result["error"] = "GitHub repository or `gh` CLI unavailable."
        with _OVERSEER_LOCK:
            _OVERSEER_PR_MERGE_CACHE[cache_key] = (now, dict(result))
        return result

    def _has_open_impl_pr() -> bool:
        out_open = run_cmd(
            [
                "gh", "pr", "list",
                "--repo", slug,
                "--state", "open",
                "--head", f"{version}-impl",
                "--limit", "5",
                "--json", "number,headRefName",
            ],
            timeout=10.0,
        )
        if not out_open:
            return False
        try:
            arr_open = json.loads(out_open)
            return isinstance(arr_open, list) and any(
                isinstance(x, dict) and str(x.get("headRefName") or "") == f"{version}-impl"
                for x in arr_open
            )
        except json.JSONDecodeError:
            return False

    try:
        if pr_number:
            cmd = [
                "gh", "pr", "view", str(pr_number),
                "--repo", slug,
                "--json", "state,mergedAt,number,headRefName,url",
            ]
            out = run_cmd(cmd, timeout=10.0)
            if out:
                pdata = json.loads(out)
                if isinstance(pdata, dict):
                    state_s = str(pdata.get("state") or "").upper()
                    merged_at = str(pdata.get("mergedAt") or "")
                    head_ref = str(pdata.get("headRefName") or "")
                    result["checked"] = True
                    result["state"] = state_s or "UNKNOWN"
                    result["merged_at"] = merged_at
                    result["pr_number"] = pdata.get("number") or pr_number
                    is_merged_pr = bool(state_s == "MERGED" or merged_at)
                    # Do not sleep early if an earlier -spec PR merged while the -impl PR is still OPEN.
                    if is_merged_pr and head_ref == f"{version}-spec" and _has_open_impl_pr():
                        result["merged"] = False
                        result["state"] = "OPEN"
                    else:
                        result["merged"] = is_merged_pr
        if not result["merged"]:
            cmd_list = [
                "gh", "pr", "list",
                "--repo", slug,
                "--state", "merged",
                "--limit", "50",
                "--json", "number,headRefName,mergedAt,url",
            ]
            out_list = run_cmd(cmd_list, timeout=10.0)
            if out_list:
                arr = json.loads(out_list)
                if isinstance(arr, list):
                    result["checked"] = True
                    impl_match = None
                    spec_match = None
                    for item in arr:
                        if not isinstance(item, dict):
                            continue
                        head = str(item.get("headRefName") or "")
                        if head == f"{version}-impl" and impl_match is None:
                            impl_match = item
                        elif head == f"{version}-spec" and spec_match is None:
                            spec_match = item
                    chosen = impl_match
                    if chosen is None and spec_match is not None and not _has_open_impl_pr():
                        chosen = spec_match
                    if chosen is not None:
                        result["merged"] = True
                        result["state"] = "MERGED"
                        result["merged_at"] = str(chosen.get("mergedAt") or "")
                        result["pr_number"] = chosen.get("number") or result["pr_number"]
                    if not result["merged"] and result["state"] == "UNKNOWN":
                        result["state"] = "OPEN"
    except Exception as exc:
        result["error"] = str(exc)

    with _OVERSEER_LOCK:
        _OVERSEER_PR_MERGE_CACHE[cache_key] = (now, dict(result))
    return result


def _is_release_lock_completed(
    state_payload: dict[str, Any] | None,
    pstate: dict[str, Any] | None = None,
) -> bool:
    if isinstance(state_payload, dict):
        for n in (state_payload.get("nodes") or []):
            if isinstance(n, dict) and n.get("id") == "RELEASE-LOCK":
                return str(n.get("status") or "").lower() in ("completed", "merged")
    if isinstance(pstate, dict):
        stages = pstate.get("stages") or {}
        rel = stages.get("RELEASE-LOCK") if isinstance(stages, dict) else None
        if isinstance(rel, dict) and str(rel.get("status") or "").lower() in ("completed", "merged"):
            return True
    return False


def _strip_quoted_markdown_blocks(text: str) -> str:
    """Remove fenced code blocks and markdown blockquotes so quoted pipeline errors don't look like transport errors."""
    out: list[str] = []
    in_fence = False
    for line in text.splitlines():
        s = line.lstrip()
        if s.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or s.startswith(">"):
            continue
        out.append(line)
    return "\n".join(out)


def _overseer_rate_limited(text: str) -> bool:
    cleaned = _strip_quoted_markdown_blocks(text)
    return bool(re.search(
        r"(?im)^\s*(?:error[: ]+)?(?:(?:HTTP(?:/\S+)?\s+|status(?: code)?[ :=]+)?429\b"
        r"|too many requests\b|rate limit exceeded\b)", cleaned,
    ))


def _parse_overseer_verdict(
    reply_text: str, exit_code: int | None = 0, *, cancelled: bool = False, error: str = "",
) -> tuple[str, str]:
    """A report is authoritative only after a successful invocation."""
    if cancelled or exit_code in (-2, -9, -15):
        return "CANCELLED", f"Overseer turn cancelled (exit {exit_code})."
    if _overseer_rate_limited(reply_text + "\n" + error):
        return "FAILED", "Overseer provider rate limited (HTTP 429)."
    if error or exit_code != 0:
        return "FAILED", error[:260] or f"Overseer exited with code {exit_code}."
    cleaned_reply = _strip_quoted_markdown_blocks(reply_text)
    if re.search(r"(?im)^\s*(?:error:|HTTP(?:/\S+)?\s+[45]\d\d\b|[45]\d\d:|error invoking overseer:)", cleaned_reply):
        return "FAILED", "Overseer transport error: " + reply_text[-220:]
    m_v = re.search(
        r"\*\*Verdict:\*\*[ \t]*`?(HEALTHY|INTERVENED|DELEGATED|ESCALATED|READY_TO_SLEEP)\b`?",
        reply_text,
        re.IGNORECASE,
    )
    if not m_v:
        return "UNPARSEABLE", "Overseer returned no recognized verdict."
    verdict = m_v.group(1).upper()
    summary = ""
    m_obs = re.search(r"\*\*Observation:\*\*\s*(.+)", reply_text)
    if m_obs:
        summary = m_obs.group(1).strip()
    if not summary:
        for line in reply_text.splitlines():
            clean = line.strip().lstrip("#-* ").strip()
            if clean and not clean.lower().startswith("overseer report"):
                summary = clean
                break
    if len(summary) > 260:
        summary = summary[:257] + "..."
    return verdict, summary


def _finish_overseer_turn(
    orch_dir: Path,
    version: str,
    st: dict[str, Any],
    rc: int | None,
    error: str = "",
    *,
    recovered_after_restart: bool = False,
) -> None:
    """Commit the turn once, under _OVERSEER_LOCK, including interrupted turns after restart."""
    text = safe_read_tail(_overseer_dir(orch_dir, version) / "current-turn.log", max_lines=500).strip()
    cancel_req = bool(st.pop("cancel_requested", False))
    if recovered_after_restart and not cancel_req and text:
        rec_verdict, rec_summary = _parse_overseer_verdict(text, 0, cancelled=False, error="")
        if rec_verdict in ("HEALTHY", "INTERVENED", "DELEGATED", "ESCALATED", "READY_TO_SLEEP"):
            verdict = rec_verdict
            summary = rec_summary
        else:
            verdict, summary = _parse_overseer_verdict(text, rc, cancelled=cancel_req, error=error)
    else:
        verdict, summary = _parse_overseer_verdict(text, rc, cancelled=cancel_req, error=error)
    now = time.time()
    utc = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    anomalies = st.pop("active_anomalies", [])
    trigger = st.get("active_trigger", "")
    model = st.pop("active_model", "")
    st.update(
        status="sleeping" if st.get("status") == "sleeping" else "awake",
        busy=False, pid=None, pgid=None, proc_start_ticks=None, active_trigger="",
        last_turn_utc=utc, last_turn_trigger=trigger, last_verdict=verdict, last_summary=summary,
        turn_count=int(st.get("turn_count") or 0) + 1,
        session_turn_count=int(st.get("session_turn_count") or 0) + 1,
        last_error="", retry_after_ts=0.0,
    )
    if verdict in ("FAILED", "CANCELLED", "UNPARSEABLE"):
        st["last_error"] = summary
        if verdict == "FAILED" and _overseer_rate_limited(text + "\n" + error):
            count = min(5, int(st.get("rate_limit_count") or 0) + 1)
            st["rate_limit_count"] = count
            delay = OVERSEER_ANOMALY_COOLDOWN_SEC * 2 ** (count - 1)
            retry = re.search(r"(?im)\bretry-after:\s*(\d{1,8})", text)
            st["retry_after_ts"] = now + max(delay, int(retry[1]) if retry else 0)
        elif anomalies:
            # Suppress only the failed inspection's incidents, never a new critical alert.
            st.setdefault("anomaly_retry_ts", {}).update({
                a["key"]: now + OVERSEER_ANOMALY_COOLDOWN_SEC for a in anomalies if a.get("key")
            })
    else:
        st.update(last_success_utc=utc, last_success_verdict=verdict, rate_limit_count=0)
        st.setdefault("seen_anomalies", {}).update({a["key"]: now for a in anomalies if a.get("key")})
        cooldowns = st.setdefault("anomaly_cooldown_ts", {})
        for a in anomalies:
            if a.get("key"):
                cd = OVERSEER_CRITICAL_COOLDOWN_SEC if a.get("severity") == "critical" else OVERSEER_WARNING_COOLDOWN_SEC
                cooldowns[a["key"]] = now + cd
        if verdict in ("INTERVENED", "DELEGATED"):
            st["intervention_count"] = int(st.get("intervention_count") or 0) + 1
        if verdict == "DELEGATED":
            st["delegation_count"] = int(st.get("delegation_count") or 0) + 1
    _write_overseer_state(orch_dir, version, st)
    _append_overseer_journal(orch_dir, version, {
        "type": "turn", "utc": utc, "trigger": trigger, "verdict": verdict, "exit_code": rc,
        "model": model, "anomalies": [a.get("summary") for a in anomalies[:5]],
        "summary": summary, "output_tail": text[-4000:],
    })


def _overseer_process_start(pid: int) -> str | None:
    """Linux PID reuse guard; a zombie cannot be running a turn."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
        return "dead" if fields[0] in ("Z", "X") else fields[19]
    except (OSError, IndexError, UnicodeError):
        return None


def _overseer_claim_log(path: Path) -> Any:
    # The child inherits this lease on stdout, even if the monitor exits before publishing its PID.
    fh = path.open("a", encoding="utf-8", buffering=1)
    try:
        if os.name == "posix":
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except BlockingIOError:
        fh.close()
        return None
    except Exception:
        fh.close()
        raise


def _overseer_busy(orch_dir: Path, version: str, st: dict[str, Any]) -> bool:
    """Shared locked check for heartbeat, manual triggers, cancellation and snapshots."""
    key = (str(orch_dir.resolve()), version)
    if (_OVERSEER_ACTIVE.get(key) or {}).get("busy"):
        return True
    if not st.get("busy") and st.get("status") != "intervening":
        return False
    pid = st.get("pid")
    if isinstance(pid, int) and pid > 0 and pid_alive(pid):
        start = _overseer_process_start(pid)
        expected = st.get("proc_start_ticks")
        if start != "dead" and (not start or not expected or start == str(expected)):
            return True
    lease = _overseer_claim_log(_overseer_dir(orch_dir, version) / "current-turn.log")
    if lease is None:
        return True
    with lease:
        _finish_overseer_turn(
            orch_dir,
            version,
            st,
            None,
            "Monitor restarted; Overseer exit status unavailable.",
            recovered_after_restart=True,
        )
    return False


def _cancel_overseer_turn(orch_dir: Path, version: str, st: dict[str, Any]) -> bool:
    if not _overseer_busy(orch_dir, version, st):
        return False
    rec = _OVERSEER_ACTIVE.get((str(orch_dir.resolve()), version))
    pid = st.get("pid")
    if rec:
        rec["cancel_requested"] = True
        pid = rec.get("pid")
    else:
        # Only terminate a recovered session leader with a matching process identity.
        if not pid or st.get("pgid") != pid:
            return False
        if st.get("proc_start_ticks"):
            if _overseer_process_start(pid) != str(st["proc_start_ticks"]):
                return False
        else:
            try:
                argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
                session = st.get("session_file")
                if not session or argv[argv.index(b"--session") + 1] != os.fsencode(session):
                    return False
            except (OSError, ValueError, IndexError):
                return False
    if pid and not _terminate_pgid_or_pid(pid if st.get("pgid") == pid else None, pid):
        return False
    st["cancel_requested"] = True
    return True


def wake_overseer(
    project_id: str,
    project_dir: Path,
    orch_dir: Path,
    version: str,
    pr_number: int | None = None,
    branch: str = "",
    reason: str = "product_manager_pr_grab",
) -> dict[str, Any]:
    """Transition Overseer to AWAKE for (project, version) when PM detects/grabs a PR or owner wakes it."""
    if not version or not VERSION_DIR_RE.match(version):
        return _default_overseer_state(version=version, project_id=project_id)
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with _OVERSEER_LOCK:
        st = _read_overseer_state(orch_dir, version, project_id=project_id)
        was_awake = st.get("status") in ("awake", "intervening")
        st["project_id"] = project_id or st.get("project_id") or project_dir.name
        st["version"] = version
        if pr_number:
            st["pr_number"] = int(pr_number)
        if branch:
            st["branch"] = branch
        elif not st.get("branch"):
            st["branch"] = f"{version}-spec"
        if not was_awake:
            st["status"] = "awake"
            st["woken_utc"] = now_utc
            st["woken_reason"] = reason
            st["slept_utc"] = None
            st["slept_reason"] = ""
            st["pr_merged_confirmed"] = False
            st["release_lock_completed"] = False
            st["last_error"] = ""
            st["last_heartbeat_utc"] = now_utc
            _write_overseer_state(orch_dir, version, st)
            _append_overseer_journal(
                orch_dir,
                version,
                {
                    "type": "wake",
                    "utc": now_utc,
                    "reason": reason,
                    "pr_number": st.get("pr_number"),
                    "branch": st.get("branch"),
                    "summary": f"Overseer awoken ({reason}) for {version}"
                    + (f" PR #{st['pr_number']}" if st.get("pr_number") else ""),
                },
            )
        else:
            _write_overseer_state(orch_dir, version, st)
    _invalidate_project_cache(project_id=project_id, orch_dir=orch_dir, project_dir=project_dir)
    return st


def sleep_overseer(
    orch_dir: Path,
    version: str,
    reason: str = "release_lock_completed_and_pr_merged",
    release_lock_completed: bool | None = None,
    pr_merged_confirmed: bool | None = None,
) -> dict[str, Any]:
    """Put Overseer back to SLEEP once RELEASE-LOCK finishes and PR is merged (or explicit owner sleep)."""
    if not version or not VERSION_DIR_RE.match(version):
        return _default_overseer_state(version=version)
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with _OVERSEER_LOCK:
        st = _read_overseer_state(orch_dir, version)
        _cancel_overseer_turn(orch_dir, version, st)
        was_sleeping = st.get("status") == "sleeping"
        st["status"] = "sleeping"
        st["slept_utc"] = now_utc
        st["slept_reason"] = reason
        if release_lock_completed is not None:
            st["release_lock_completed"] = bool(release_lock_completed)
        if pr_merged_confirmed is not None:
            st["pr_merged_confirmed"] = bool(pr_merged_confirmed)
        _write_overseer_state(orch_dir, version, st)
        if not was_sleeping:
            _append_overseer_journal(
                orch_dir,
                version,
                {
                    "type": "sleep",
                    "utc": now_utc,
                    "reason": reason,
                    "release_lock_completed": st.get("release_lock_completed", False),
                    "pr_merged_confirmed": st.get("pr_merged_confirmed", False),
                    "summary": f"Overseer put to sleep ({reason}) for {version}.",
                },
            )
    _invalidate_project_cache(orch_dir=orch_dir)
    return st


def _overseer_watchdog_incidents(
    alerts: list[str],
    nodes: list[dict[str, Any]],
    version: str,
    *,
    watchdog_status: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Watchdog lines are newest first. Ignore diagnostic continuations, transient probe blips, and superseded runs."""
    by_id = {str(n.get("id")): n for n in nodes}
    incidents: dict[str, dict[str, Any]] = {}
    resolved: set[str] = set()
    wd_updated_ts = (
        parse_iso_utc(watchdog_status.get("updated_utc"))
        if isinstance(watchdog_status, dict)
        else None
    )
    wd_crash_dialogs_empty = bool(
        isinstance(watchdog_status, dict)
        and "crash_dialogs" in watchdog_status
        and not watchdog_status.get("crash_dialogs")
    )
    for raw in alerts[:20]:
        line = str(raw).strip()
        match = re.match(r"(?:(\d{4}-\d\d-\d\dT\S+)\s+)?(?:===\s+)?([\w:-]+)", line)
        if not match:
            continue
        stamp, code = match.groups()
        code = code.upper()
        if not any(tok in code for tok in ("ALERT_PATTERN", "STALL", "CRASH", "DEAD", "KILL", "DISK_LOW",
                                          "LOW_DISK", "ACP_ENV_BLOCKER", "TIMEOUT", "STALE_GIT_LOCK")):
            continue
        fields = dict(re.findall(r"\b(ticket(?:_id)?|run(?:_id)?|log|probe|version)=([^\s]+)", line))
        if fields.get("version", version) != version:
            continue
        ticket = fields.get("ticket") or fields.get("ticket_id") or "WATCHDOG"
        node = by_id.get(ticket, {})
        if node.get("status") in ("completed", "merged") or node.get("stopped_by_user"):
            continue
        latest = (node.get("runs") or [{}])[-1]
        current = (node.get("live") or {}).get("run_id") or node.get("run_id") or latest.get("run_id")
        run = fields.get("run_id") or fields.get("run") or Path(fields.get("log", "")).stem
        if run and current and run != current:
            # A dispatch log filename omits the random suffix of its run ID.
            if not fields.get("log") or not re.fullmatch(re.escape(run) + r"-[a-f0-9]{4}", current):
                continue
            run = current
        if code == "WARN_PROBE_TIMEOUT" and fields.get("probe") == "fs_walk":
            # Supervisor / non-authoring pipeline stages do not own worktree authoring progress.
            if ticket == "ORCHESTRATOR" or node.get("kind") == "pipeline":
                continue
            live = node.get("live") or {}
            observed = parse_iso_utc(stamp) if stamp else None
            if live.get("fs_probe_ok") is True:
                if observed and (live.get("last_fs_probe_success_epoch") or 0) > observed:
                    continue
                if "fs_probe_failures" in live and int(live.get("fs_probe_failures") or 0) == 0:
                    continue
            # Require persistent consecutive failures (>=3) when watchdog reports failure counters.
            if "fs_probe_failures" in live and int(live.get("fs_probe_failures") or 0) < 3:
                continue
        if code == "WARN_PROBE_TIMEOUT" and fields.get("probe") == "win_probe":
            observed = parse_iso_utc(stamp) if stamp else None
            if isinstance(watchdog_status, dict) and watchdog_status.get("win_probe_ok") is True:
                if wd_updated_ts and observed and wd_updated_ts > observed:
                    continue
        if "CRASH_DIALOG" in code and "CLEARED" not in code and "RESOLVED" not in code and stamp:
            observed = parse_iso_utc(stamp)
            if wd_crash_dialogs_empty and wd_updated_ts and observed and wd_updated_ts > observed:
                continue
        if stamp and (parse_iso_utc(stamp) or float("inf")) < (parse_iso_utc(latest.get("dispatch_utc")) or 0):
            continue
        kind = re.sub(r"_(RESOLVED|CLEARED|RECOVERED)$", "", code).removesuffix("_DETECTED")
        if fields.get("probe"):
            kind += ":" + fields["probe"]
        key = f"watchdog_alert:{run or current or version}:{ticket}:{kind}"
        if key in incidents or key in resolved:
            continue
        if re.search(r"(?:_|\b)(RESOLVED|CLEARED|RECOVERED)\b", code) or re.search(r"\bresolved=true\b", line, re.I):
            resolved.add(key)
            continue
        critical = any(tok in code for tok in ("CRASH", "DEAD", "KILL", "LOW_DISK", "DISK_LOW", "ACP_ENV_BLOCKER", "OOM", "ENOSPC"))
        incidents[key] = {
            "key": key, "kind": "watchdog_alert", "severity": "critical" if critical else "warning",
            "stage_id": ticket, "summary": f"Watchdog alert: {line[:180]}",
        }
    return list(incidents.values())


def detect_overseer_anomalies(
    project_dir: Path,
    orch_dir: Path,
    version: str,
    state_payload: dict[str, Any],
    overseer_state: dict[str, Any],
    pr_merge_info: dict[str, Any] | None = None,
    now_ts: float | None = None,
) -> list[dict[str, Any]]:
    """Deterministic zero-token anomaly detector evaluated by the monitor heartbeat while Overseer is awake."""
    now = now_ts if now_ts is not None else time.time()
    anomalies: list[dict[str, Any]] = []
    nodes = [n for n in (state_payload.get("nodes") or []) if isinstance(n, dict)]
    o_key = str(orch_dir.resolve())
    auto_stages = (state_payload.get("automation") or {}).get("stages") or {}
    pre_exec_non_watchdog = {"PRODUCT-MANAGER", "PM-COLD-REVIEW", "SOFTWARE-ARCHITECT", "ARCHITECT-COLD-REVIEW"}
    any_exec_running = False
    orch_running = any(
        str(n.get("id") or "") == "ORCHESTRATOR" and str(n.get("status") or "").lower() == "running"
        for n in nodes
    )
    active_dir = orch_dir / "active"

    for n in nodes:
        nid = str(n.get("id") or "")
        st = str(n.get("status") or "").lower()
        runs = n.get("runs") or []
        last_run = runs[-1] if runs else {}
        run_sig = str(last_run.get("run_id") or last_run.get("completed_utc") or len(runs))

        if st == "running":
            if nid not in pre_exec_non_watchdog:
                any_exec_running = True
            live = n.get("live") if isinstance(n.get("live"), dict) else {}
            idle_sec = float(live.get("idle_sec") or 0.0)
            live_pid = live.get("pid")
            live_run_id = str(live.get("run_id") or "")
            exit_marker = safe_read_json(active_dir / f"{nid}.exit.json") if active_dir.is_dir() else None
            exited_cleanly = bool(
                (isinstance(exit_marker, dict) and exit_marker.get("exit_code") == 0 and (
                    not live_run_id or not exit_marker.get("run_id") or exit_marker.get("run_id") == live_run_id
                ))
                or (
                    last_run.get("exit_code") == 0
                    and last_run.get("completed_utc")
                    and (not live_run_id or last_run.get("run_id") == live_run_id)
                )
            )
            if isinstance(live_pid, int) and live_pid > 0 and not pid_alive(live_pid) and not exited_cleanly:
                anomalies.append({
                    "key": f"dead_pid:{nid}:{live_pid}",
                    "kind": "dead_pid",
                    "severity": "critical",
                    "stage_id": nid,
                    "summary": f"Stage {nid} is marked running but pid={live_pid} is no longer alive.",
                })
            elif idle_sec >= OVERSEER_STALL_IDLE_SEC and nid != "ORCHESTRATOR":
                anomalies.append({
                    "key": f"stalled_stage:{nid}:{run_sig}",
                    "kind": "stalled_stage",
                    "severity": "warning",
                    "stage_id": nid,
                    "summary": f"Stage {nid} has been idle for {int(idle_sec)}s without log/FS progress.",
                })

        fail_key = (o_key, version, f"{nid}:{run_sig}")
        if st == "failed" and not n.get("stopped_by_user"):
            # When ORCHESTRATOR is actively supervising execution tickets, give it a brief
            # window to retry/split/supersede a failed ticket before waking Overseer.
            if orch_running and n.get("kind") == "ticket":
                with _OVERSEER_LOCK:
                    fail_since = _OVERSEER_FAILED_SINCE.setdefault(fail_key, now)
                if (now - fail_since) >= OVERSEER_ORCH_RETRY_GRACE_SEC:
                    anomalies.append({
                        "key": f"stage_failed:{nid}:{run_sig}",
                        "kind": "stage_failed",
                        "severity": "critical",
                        "stage_id": nid,
                        "summary": f"Stage {nid} failed (exit_reason={n.get('exit_reason') or last_run.get('exit_code') or 'error'}).",
                    })
            else:
                anomalies.append({
                    "key": f"stage_failed:{nid}:{run_sig}",
                    "kind": "stage_failed",
                    "severity": "critical",
                    "stage_id": nid,
                    "summary": f"Stage {nid} failed (exit_reason={n.get('exit_reason') or last_run.get('exit_code') or 'error'}).",
                })
        else:
            with _OVERSEER_LOCK:
                _OVERSEER_FAILED_SINCE.pop(fail_key, None)

        if n.get("output_truncated") and st not in ("completed", "merged"):
            anomalies.append({
                "key": f"stage_truncated:{nid}:{run_sig}",
                "kind": "stage_truncated",
                "severity": "critical",
                "stage_id": nid,
                "summary": f"Stage {nid} hit output_token_limit without cleanly merging.",
            })

        ready_key = (o_key, version, nid)
        if st == "ready" and not n.get("stopped_by_user") and nid in PRIMARY_AUTO_START_STAGES and bool(auto_stages.get(nid)):
            with _OVERSEER_LOCK:
                first_seen = _OVERSEER_READY_SINCE.setdefault(ready_key, now)
            if (now - first_seen) >= OVERSEER_HANDOFF_GRACE_SEC:
                anomalies.append({
                    "key": f"missed_handoff:{nid}",
                    "kind": "missed_handoff",
                    "severity": "warning",
                    "stage_id": nid,
                    "summary": f"Auto-start stage {nid} has been ready for {int(now - first_seen)}s without launching.",
                })
        else:
            with _OVERSEER_LOCK:
                _OVERSEER_READY_SINCE.pop(ready_key, None)

    wd_health = state_payload.get("watchdog_health") if isinstance(state_payload.get("watchdog_health"), dict) else {}
    if any_exec_running and wd_health and wd_health.get("healthy") is False:
        wd_state = wd_health.get("state") or wd_health.get("status") or "down"
        anomalies.append({
            "key": f"watchdog_unhealthy:{wd_state}",
            "kind": "watchdog_unhealthy",
            "severity": "warning",
            "stage_id": "WATCHDOG",
            "summary": f"Watchdog unhealthy while pipeline stages are active: {wd_health.get('reason') or wd_state}.",
        })

    anomalies.extend(_overseer_watchdog_incidents(
        state_payload.get("alerts") or [],
        nodes,
        version,
        watchdog_status=state_payload.get("watchdog") if isinstance(state_payload.get("watchdog"), dict) else None,
    ))

    release_done = _is_release_lock_completed(state_payload, state_payload.get("pipeline_state"))
    if release_done and isinstance(pr_merge_info, dict) and pr_merge_info.get("checked") and not pr_merge_info.get("merged"):
        anomalies.append({
            "key": f"release_waiting_merge:{version}:{pr_merge_info.get('state') or 'OPEN'}",
            "kind": "release_waiting_merge",
            "severity": "warning",
            "stage_id": "RELEASE-LOCK",
            "summary": f"RELEASE-LOCK completed for {version}, but GitHub PR is still {pr_merge_info.get('state') or 'OPEN'} (not merged).",
        })

    return sorted(anomalies, key=lambda a: a["severity"] != "critical")


def _build_overseer_turn_prompt(
    project_id: str,
    project_dir: Path,
    orch_dir: Path,
    version: str,
    trigger: str,
    anomalies: list[dict[str, Any]],
    state_payload: dict[str, Any] | None,
    pr_merge_info: dict[str, Any] | None,
    overseer_state: dict[str, Any],
    remediator_cfg: dict[str, str],
    *,
    session_rotated_recap: list[dict[str, Any]] | None = None,
) -> str:
    nodes_summary: list[dict[str, Any]] = []
    completed_ids: list[str] = []
    merged_ids: list[str] = []
    if isinstance(state_payload, dict):
        for n in (state_payload.get("nodes") or []):
            if not isinstance(n, dict):
                continue
            st_val = str(n.get("status") or "").lower()
            exit_reason = str(n.get("exit_reason") or "")
            truncated = bool(n.get("output_truncated"))
            stopped_by_user = bool(n.get("stopped_by_user"))
            if st_val in ("completed", "merged") and not exit_reason and not truncated and not stopped_by_user:
                if st_val == "merged":
                    merged_ids.append(str(n.get("id") or ""))
                else:
                    completed_ids.append(str(n.get("id") or ""))
                continue
            item: dict[str, Any] = {
                "id": n.get("id"),
                "kind": n.get("kind"),
                "status": n.get("status"),
                "role_key": n.get("role_key"),
            }
            if truncated:
                item["output_truncated"] = True
            if exit_reason:
                item["exit_reason"] = exit_reason
            if stopped_by_user:
                item["stopped_by_user"] = True
            live = n.get("live")
            if isinstance(live, dict):
                if live.get("idle_sec") is not None:
                    item["live_idle_sec"] = live.get("idle_sec")
                if live.get("elapsed_sec") is not None:
                    item["live_elapsed_sec"] = live.get("elapsed_sec")
                if live.get("delta_worker_cpu") is not None:
                    item["delta_worker_cpu"] = live.get("delta_worker_cpu")
            nodes_summary.append(item)
    wd_health = (state_payload or {}).get("watchdog_health") or {}
    alerts = [str(a)[:240] for a in ((state_payload or {}).get("alerts") or [])[:5]]
    context_blob: dict[str, Any] = {
        "project_id": project_id,
        "project_dir": str(project_dir),
        "orch_dir": str(orch_dir),
        "version": version,
        "pr_number": overseer_state.get("pr_number"),
        "branch": overseer_state.get("branch"),
        "trigger": trigger,
        "anomalies": anomalies[:10],
        "release_lock_completed": _is_release_lock_completed(state_payload, (state_payload or {}).get("pipeline_state")),
        "pr_merge_info": pr_merge_info or {},
        "watchdog_health": wd_health,
        "recent_alerts": alerts,
        "completed_stages": {"completed": completed_ids, "merged": merged_ids},
        "active_or_pending_stages": nodes_summary,
        "prior_turns": overseer_state.get("turn_count", 0),
        "prior_interventions": overseer_state.get("intervention_count", 0),
        "prior_delegations": overseer_state.get("delegation_count", 0),
        "escalation_remediator_model": remediator_cfg,
    }
    if session_rotated_recap:
        context_blob["recent_journal_recap"] = session_rotated_recap
    context_json = json.dumps(context_blob, indent=2, ensure_ascii=False)
    # Guard against Linux MAX_ARG_STRLEN (128 KiB): write oversized context to file instead of argv.
    if len(context_json.encode("utf-8")) > 40000:
        ctx_path = _overseer_dir(orch_dir, version) / "current-context.json"
        try:
            ctx_path.parent.mkdir(parents=True, exist_ok=True)
            ctx_path.write_text(context_json + "\n", encoding="utf-8")
            compact_blob = {
                "project_id": project_id,
                "version": version,
                "trigger": trigger,
                "anomalies": anomalies[:5],
                "full_context_file": str(ctx_path),
                "note": "Full snapshot written to full_context_file to stay within CLI argument bounds.",
            }
            context_json = json.dumps(compact_blob, indent=2, ensure_ascii=False)
        except OSError:
            context_json = context_json[:36000] + "\n... (truncated)"
    return (
        f"Overseer Wake Turn — Trigger: `{trigger}` for `{project_id}` (`{version}`)\n\n"
        "You sit OUTSIDE the pipeline as a strictly control-plane observer. "
        "Inspect the snapshot below, check logs/files ONLY if needed, intervene ONLY if warranted via safe control-plane actions "
        f"(using `$WORKFLOW_MONITOR_URL` with `X-CSRF-Token: $WORKFLOW_CSRF_TOKEN` or `{BUNDLED_ORCHESTRATOR_DIR}/{{pipeline,watchdog}}.py`), "
        "and NEVER edit repository code/specs/art/git history directly. "
        "TOKEN EFFICIENCY: On routine or healthy checks, verify live state in AT MOST 1 batched bash command; never read full orchestrator source files (e.g. watchdog.py) unless diagnosing a confirmed crash. "
        "If an infra, git/merge, tooling, or stubborn remediation issue exceeds control-plane scope, spawn a DIFFERENT agent "
        f"with the higher-capable escalation model (`--provider {remediator_cfg['provider']} --model {remediator_cfg['model']} "
        f"--thinking {remediator_cfg['thinking']}`, also available in `$OVERSEER_ESCALATION_*` env vars), verify its result, "
        "and then resume the pipeline via control-plane action.\n\n"
        "```json\n"
        + context_json
        + "\n```\n\n"
        "Finish with the required `### Overseer Report` block."
    )


def trigger_overseer_turn(
    project_id: str,
    project_dir: Path,
    orch_dir: Path,
    version: str,
    trigger: str = "manual_check",
    anomalies: list[dict[str, Any]] | None = None,
    state_payload: dict[str, Any] | None = None,
    pr_merge_info: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Invoke one asynchronous Overseer inspection/intervention turn on its persistent session."""
    if not version or not VERSION_DIR_RE.match(version):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid version: {version}"}

    key = (str(orch_dir.resolve()), version)
    anomalies_list = list(anomalies or [])
    ov_cfg, rem_cfg = _resolve_overseer_models(project_dir, orch_dir, version)

    with _OVERSEER_LOCK:
        odir = _overseer_dir(orch_dir, version)
        odir.mkdir(parents=True, exist_ok=True)
        st = _read_overseer_state(orch_dir, version, project_id=project_id)
        if _overseer_busy(orch_dir, version, st):
            return HTTPStatus.CONFLICT, {"error": f"Overseer is already running a turn for {version}."}
        automatic = trigger.startswith("anomaly:") or trigger == "periodic_health_check"
        if automatic and st.get("status") == "sleeping":
            return HTTPStatus.CONFLICT, {"error": "Overseer is sleeping."}
        if time.time() < st["retry_after_ts"]:
            return HTTPStatus.TOO_MANY_REQUESTS, {"error": "Overseer retry deferred.", "retry_after_ts": st["retry_after_ts"]}
        if st.get("status") == "sleeping":
            now_wake = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            st["woken_utc"] = st.get("woken_utc") or now_wake
            st["woken_reason"] = st.get("woken_reason") or trigger
            st["slept_utc"] = None
            st["slept_reason"] = ""

        session_file_str = str(st.get("session_file") or "").strip()
        session_path = Path(session_file_str) if session_file_str else None
        needs_rotation = False
        if session_path and session_path.is_file():
            try:
                sess_size = session_path.stat().st_size
            except OSError:
                sess_size = 0
            if (
                sess_size >= OVERSEER_SESSION_MAX_BYTES
                or int(st.get("session_turn_count") or 0) >= OVERSEER_SESSION_MAX_TURNS
            ):
                needs_rotation = True
        is_first_turn = not session_path or not session_path.is_file() or needs_rotation
        rotated_recap: list[dict[str, Any]] | None = None
        if is_first_turn:
            ts_id = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
            session_file = odir / f"session-{ts_id}.jsonl"
            if session_path and session_file == session_path:
                session_file = odir / f"session-{ts_id}-{secrets.token_hex(2)}.jsonl"
            st["session_file"] = str(session_file)
            st["session_turn_count"] = 0
            if needs_rotation:
                prior_entries = _read_overseer_journal(orch_dir, version, limit=5)
                rotated_recap = [
                    {
                        "utc": e.get("utc"),
                        "trigger": e.get("trigger"),
                        "verdict": e.get("verdict"),
                        "summary": str(e.get("summary") or "")[:200],
                    }
                    for e in reversed(prior_entries)
                    if e.get("type") == "turn"
                ]
        else:
            session_file = session_path

        cmd = _overseer_command(project_id, project_dir, orch_dir, version, trigger, anomalies_list,
                                state_payload, pr_merge_info, st, ov_cfg, rem_cfg, session_file, is_first_turn,
                                session_rotated_recap=rotated_recap)
        turn_log = odir / "current-turn.log"
        fh = _overseer_claim_log(turn_log)
        if fh is None:
            return HTTPStatus.CONFLICT, {"error": "Overseer turn log is in use."}
        started_ts = time.time()
        st.update(
            status="intervening", busy=True, pid=None, pgid=None, proc_start_ticks=None,
            active_trigger=trigger, turn_started_ts=started_ts, log_file=str(turn_log), last_error="",
            active_anomalies=anomalies_list, cancel_requested=False,
            active_model=f"{ov_cfg['provider']}/{ov_cfg['model']} ({ov_cfg['thinking']})",
        )
        try:
            fh.truncate(0)
            _write_overseer_state(orch_dir, version, st)
        except Exception:
            fh.close()
            raise
        active_rec: dict[str, Any] = {"busy": True, "pid": None, "started_ts": started_ts}
        _OVERSEER_ACTIVE[key] = active_rec

    def _finish(rc: int | None, error: str = "") -> None:
        with _OVERSEER_LOCK, fh:
            if _OVERSEER_ACTIVE.get(key) is not active_rec:
                return
            _OVERSEER_ACTIVE.pop(key)
            current = _read_overseer_state(orch_dir, version)
            if current.get("turn_started_ts") != started_ts:
                return
            _finish_overseer_turn(orch_dir, version, current, rc, error)
        _invalidate_project_cache(project_id=project_id, orch_dir=orch_dir, project_dir=project_dir)

    def _worker() -> None:
        rc = None
        error = ""
        try:
            env = _overseer_child_env(ov_cfg, rem_cfg)
            with _OVERSEER_LOCK:
                if _OVERSEER_ACTIVE.get(key) is not active_rec or active_rec.get("cancel_requested"):
                    return
                current = _read_overseer_state(orch_dir, version)
                if current.get("turn_started_ts") != started_ts or current.get("cancel_requested"):
                    return
                proc = subprocess.Popen(
                    cmd, cwd=str(project_dir), stdin=subprocess.DEVNULL, stdout=fh,
                    stderr=subprocess.STDOUT, env=env, start_new_session=True,
                )
                active_rec["pid"] = proc.pid
                current.update(pid=proc.pid, pgid=proc.pid, proc_start_ticks=_overseer_process_start(proc.pid))
                try:
                    _write_overseer_state(orch_dir, version, current)
                except OSError as exc:
                    # Still reap the child and retain the lease if PID publication fails.
                    error = str(exc)
            turn_timeout = _overseer_turn_timeout_sec()
            try:
                rc = proc.wait(timeout=turn_timeout)
            except TypeError:
                rc = proc.wait()
            except subprocess.TimeoutExpired:
                _terminate_pgid_or_pid(proc.pid, proc.pid)
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
                rc = None
                error = f"Overseer turn timed out after {int(turn_timeout)}s."
        except Exception as exc:
            error = str(exc)
        finally:
            _finish(rc, error)

    try:
        threading.Thread(target=_worker, daemon=True).start()
    except RuntimeError as exc:
        _finish(None, str(exc))
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)}
    _invalidate_project_cache(project_id=project_id, orch_dir=orch_dir, project_dir=project_dir)
    return HTTPStatus.OK, {
        "ok": True, "started": True, "version": version, "trigger": trigger,
        "model": ov_cfg, "remediator_model": rem_cfg,
    }


def _overseer_command(
    project_id: str, project_dir: Path, orch_dir: Path, version: str, trigger: str,
    anomalies_list: list[dict[str, Any]], state_payload: dict[str, Any] | None,
    pr_merge_info: dict[str, Any] | None, st: dict[str, Any], ov_cfg: dict[str, str],
    rem_cfg: dict[str, str], session_file: Path, is_first_turn: bool,
    *, session_rotated_recap: list[dict[str, Any]] | None = None,
) -> list[str]:
    prompt_msg = _build_overseer_turn_prompt(
        project_id=project_id,
        project_dir=project_dir,
        orch_dir=orch_dir,
        version=version,
        trigger=trigger,
        anomalies=anomalies_list,
        state_payload=state_payload,
        pr_merge_info=pr_merge_info,
        overseer_state=st,
        remediator_cfg=rem_cfg,
        session_rotated_recap=session_rotated_recap,
    )

    # Always pass identical --append-system-prompt + --no-skills --no-context-files across turns so
    # sections.addendum and sections.skills never drift (fixes 0.9% KV cache hit bug on launch-XXXXXX dirs).
    instr = _load_overseer_profile_instructions(project_dir)
    spec_md = _find_overseer_spec_md(project_dir)
    parts = [f"## Role Profile Instructions (overseer)\n\n{instr}"]
    if spec_md:
        parts.append(f"Canonical role specification: `{spec_md}`.")
    append_sys_prompt = "\n\n".join(parts)

    pf = _find_overseer_profile_json(project_dir)
    use_pi_profile = bool(shutil.which("pi-profile") and pf is not None)
    if use_pi_profile:
        cmd = [
            "pi-profile",
            "overseer",
            "--",
            "-p",
            "--session",
            str(session_file),
            "--provider",
            ov_cfg["provider"],
            "--model",
            ov_cfg["model"],
            "--thinking",
            ov_cfg["thinking"],
            "--no-skills",
            "--no-context-files",
            "--no-prompt-templates",
            "--no-themes",
            "--exclude-tools",
            "openwiki_*",
            "--approve",
        ]
    else:
        pi_bin = shutil.which("pi") or "pi"
        cmd = [
            pi_bin,
            "-p",
            "--session",
            str(session_file),
            "--tools",
            "read,grep,find,ls,bash",
            "--provider",
            ov_cfg["provider"],
            "--model",
            ov_cfg["model"],
            "--thinking",
            ov_cfg["thinking"],
            "--no-skills",
            "--no-context-files",
            "--no-prompt-templates",
            "--no-themes",
            "--approve",
        ]
    if append_sys_prompt:
        cmd.extend(["--append-system-prompt", append_sys_prompt])
    cmd.extend(["--", prompt_msg])
    return cmd


def _overseer_child_env(ov_cfg: dict[str, str], rem_cfg: dict[str, str]) -> dict[str, str]:
    env = _clean_pi_child_env()
    if ov_cfg["provider"] == "antigravity":
        env["ANTIGRAVITY_ACP_DANGEROUSLY_SKIP_PERMISSIONS"] = "1"
        env["ANTIGRAVITY_ACP_AUTO_APPROVE"] = "1"
        env["ANTIGRAVITY_ACP_MODE"] = "auto"
    if _SERVER_BASE_URL:
        env["WORKFLOW_MONITOR_URL"] = _SERVER_BASE_URL
    env["WORKFLOW_CSRF_TOKEN"] = CSRF_TOKEN
    env["OVERSEER_ESCALATION_PROVIDER"] = rem_cfg["provider"]
    env["OVERSEER_ESCALATION_MODEL"] = rem_cfg["model"]
    env["OVERSEER_ESCALATION_THINKING"] = rem_cfg["thinking"]
    return env


def stop_overseer_turn(orch_dir: Path, version: str) -> tuple[int, dict[str, Any]]:
    if not version or not VERSION_DIR_RE.match(version):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid version: {version}"}
    with _OVERSEER_LOCK:
        st = _read_overseer_state(orch_dir, version)
        stopped = _cancel_overseer_turn(orch_dir, version, st)
        _write_overseer_state(orch_dir, version, st)
    _invalidate_project_cache(orch_dir=orch_dir)
    return HTTPStatus.OK, {"ok": True, "stopped": stopped, "version": version}


def reset_overseer_state(orch_dir: Path, version: str) -> tuple[int, dict[str, Any]]:
    if not version or not VERSION_DIR_RE.match(version):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid version: {version}"}
    odir = _overseer_dir(orch_dir, version)
    with _OVERSEER_LOCK:
        st = _read_overseer_state(orch_dir, version)
        if _overseer_busy(orch_dir, version, st):
            _cancel_overseer_turn(orch_dir, version, st)
            _write_overseer_state(orch_dir, version, st)
            return HTTPStatus.CONFLICT, {"error": "Overseer turn is still active. Retry reset after it exits."}
        if odir.is_dir():
            shutil.rmtree(odir)
    _invalidate_project_cache(orch_dir=orch_dir)
    return HTTPStatus.OK, {"ok": True, "reset": True, "version": version}


def get_overseer_snapshot(
    project_id: str,
    project_dir: Path | None,
    orch_dir: Path | None,
    version: str,
) -> dict[str, Any]:
    ov_cfg, rem_cfg = _resolve_overseer_models(project_dir, orch_dir, version)
    if not orch_dir or not version or not VERSION_DIR_RE.match(version):
        base = _default_overseer_state(version=version, project_id=project_id)
        base.update({
            "model_cfg": ov_cfg,
            "remediator_cfg": rem_cfg,
            "elapsed_sec": 0,
            "live_output": "",
            "log_rel_path": "",
            "journal": [],
            "profile_found": _find_overseer_profile_json(project_dir) is not None,
        })
        return base

    key = (str(orch_dir.resolve()), version)
    with _OVERSEER_LOCK:
        st = _read_overseer_state(orch_dir, version, project_id=project_id)
        rec = _OVERSEER_ACTIVE.get(key)
        busy = _overseer_busy(orch_dir, version, st)
        started_ts = float((rec or {}).get("started_ts") or st.get("turn_started_ts") or 0.0)
        log_path_str = str((rec or {}).get("log_file") or st.get("log_file") or "")

    live_output = ""
    log_rel = ""
    if log_path_str:
        lp = Path(log_path_str)
        if lp.is_file():
            if busy:
                live_output = safe_read_tail(lp, max_lines=80)
            try:
                log_rel = str(lp.relative_to(orch_dir))
            except ValueError:
                log_rel = ""

    st["busy"] = busy
    if busy and st["status"] != "sleeping":
        st["status"] = "intervening"
    st["model_cfg"] = ov_cfg
    st["remediator_cfg"] = rem_cfg
    st["elapsed_sec"] = int(max(0.0, time.time() - started_ts)) if (busy and started_ts > 0) else 0
    st["live_output"] = live_output
    st["log_rel_path"] = log_rel
    st["journal"] = _read_overseer_journal(orch_dir, version, limit=25)
    st["profile_found"] = _find_overseer_profile_json(project_dir) is not None
    st["session_max_turns"] = OVERSEER_SESSION_MAX_TURNS
    st["session_max_bytes"] = OVERSEER_SESSION_MAX_BYTES
    tok_data = collect_token_telemetry(orch_dir, version)
    st["token_usage"] = (tok_data.get("by_source") or {}).get("overseer") or _empty_token_bucket()
    return st


def tick_overseer_watchers(
    config: MonitorConfig,
    now_ts: float | None = None,
    *,
    spawn_turns: bool = True,
) -> list[dict[str, Any]]:
    """Run one deterministic Option-A Overseer heartbeat pass across monitored projects."""
    now = now_ts if now_ts is not None else time.time()
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    events: list[dict[str, Any]] = []
    all_projects = config.get_projects()

    for proj in all_projects:
        if not proj.get("local_cloned") or not proj.get("path"):
            continue
        p_dir = Path(proj["path"])
        o_dir = Path(proj["orch_dir"]) if proj.get("orch_dir") else resolve_orch_dir(p_dir, config.explicit_orch_rel)
        if not o_dir.is_dir():
            continue
        gh_slug = (proj.get("github_slug") or "").strip() or _parse_github_slug(p_dir)

        for ver_dir in sorted(o_dir.iterdir()):
            if not ver_dir.is_dir() or ver_dir.name == "active" or not VERSION_DIR_RE.match(ver_dir.name):
                continue
            version = ver_dir.name
            pstate = safe_read_json(ver_dir / "pipeline-state.json")
            pstate_dict = pstate if isinstance(pstate, dict) else {}
            ov_st = _read_overseer_state(o_dir, version, project_id=str(proj["id"]))

            # 1. Auto-wake if Product Manager grabbed/started a PR (or --skip-pm pipeline is active)
            # and Overseer hasn't woken yet; avoid waking archived historical milestones.
            stages_dict = pstate_dict.get("stages") if isinstance(pstate_dict.get("stages"), dict) else {}
            pm_st = stages_dict.get("PRODUCT-MANAGER")
            pm_status = str(pm_st.get("status") or "").lower() if isinstance(pm_st, dict) else ""
            sa_status = str((stages_dict.get("SOFTWARE-ARCHITECT") or {}).get("status") or "").lower()
            orch_status = str((stages_dict.get("ORCHESTRATOR") or {}).get("status") or "").lower()
            rel_status = str((stages_dict.get("RELEASE-LOCK") or {}).get("status") or "").lower()
            p_updated_ts = parse_iso_utc(pstate_dict.get("updated_utc"))
            is_archived_old = bool(
                str(pstate_dict.get("status") or "").lower() in ("completed", "stopped")
                and rel_status in ("completed", "merged")
                and p_updated_ts is not None
                and (now - p_updated_ts) > 86400.0
            )
            pm_grabbed = pm_status in ("running", "completed") or (
                pm_status == "skipped" and (sa_status == "running" or orch_status == "running")
            )
            if (
                pm_grabbed
                and not is_archived_old
                and ov_st.get("status") == "sleeping"
                and not ov_st.get("woken_utc")
                and not ov_st.get("slept_reason")
            ):
                pr_raw = pstate_dict.get("pr_number")
                pr_int = int(pr_raw) if isinstance(pr_raw, int) or (isinstance(pr_raw, str) and pr_raw.isdigit()) else None
                ov_st = wake_overseer(
                    project_id=str(proj["id"]),
                    project_dir=p_dir,
                    orch_dir=o_dir,
                    version=version,
                    pr_number=pr_int,
                    branch=str(pstate_dict.get("branch") or f"{version}-spec"),
                    reason="product_manager_pr_grab" if pm_status != "skipped" else "pipeline_skip_pm_start",
                )
                events.append({"event": "wake", "project": proj["id"], "version": version, "pr_number": pr_int})

            if ov_st.get("status") not in ("awake", "intervening"):
                continue

            # 2. Evaluate pipeline state + sleep gate (RELEASE-LOCK completed AND GitHub PR merged)
            try:
                st_payload = collect_state(
                    project_dir=p_dir,
                    project_id=str(proj["id"]),
                    projects_list=all_projects,
                    requested_version=version,
                    explicit_orch_rel=config.explicit_orch_rel,
                    github_slug=gh_slug or None,
                    local_cloned=True,
                    project_name_override=proj.get("name"),
                    github_url=str(proj.get("github_url") or ""),
                )
            except Exception:
                continue

            release_done = _is_release_lock_completed(st_payload, pstate_dict)
            pr_num = ov_st.get("pr_number") or pstate_dict.get("pr_number")
            pr_int_val: int | None = None
            if pr_num not in (None, ""):
                try:
                    pr_int_val = int(pr_num)
                except (TypeError, ValueError):
                    pr_int_val = None

            pr_merge_info: dict[str, Any] = {"checked": False, "merged": False, "state": "UNKNOWN", "pr_number": pr_int_val}
            if release_done:
                pr_merge_info = _check_pr_merged_status(
                    p_dir,
                    version,
                    pr_number=pr_int_val,
                    github_slug=gh_slug,
                    force_refresh=False,
                )

            with _OVERSEER_LOCK:
                ov_now = _read_overseer_state(o_dir, version, project_id=str(proj["id"]))
                if ov_now.get("status") == "sleeping":
                    continue
                hb_key = (str(o_dir.resolve()), version)
                state_changed = (
                    bool(ov_now.get("release_lock_completed")) != bool(release_done)
                    or bool(ov_now.get("pr_merged_confirmed")) != bool(pr_merge_info.get("merged"))
                    or (bool(pr_int_val) and not ov_now.get("pr_number"))
                )
                ov_now["last_heartbeat_utc"] = now_utc
                ov_now["release_lock_completed"] = release_done
                ov_now["pr_merged_confirmed"] = bool(pr_merge_info.get("merged"))
                if pr_int_val and not ov_now.get("pr_number"):
                    ov_now["pr_number"] = pr_int_val
                last_flush = _OVERSEER_HB_FLUSH_TS.get(hb_key, 0.0)
                if state_changed or (now - last_flush) >= OVERSEER_HB_DISK_FLUSH_SEC:
                    _write_overseer_state(o_dir, version, ov_now)
                    _OVERSEER_HB_FLUSH_TS[hb_key] = now

            # Strict sleep condition: ONLY when RELEASE-LOCK is finished AND PR is merged
            if release_done and pr_merge_info.get("merged"):
                sleep_overseer(
                    o_dir,
                    version,
                    reason="release_lock_completed_and_pr_merged",
                    release_lock_completed=True,
                    pr_merged_confirmed=True,
                )
                events.append({
                    "event": "sleep",
                    "project": proj["id"],
                    "version": version,
                    "pr_number": pr_merge_info.get("pr_number") or pr_int_val,
                })
                continue

            # 3. Keep acknowledgements while the incident remains in the window, plus warning cooldowns
            # so oscillating transient warnings (e.g. fs_walk blips) do not re-trigger turns every few minutes.
            with _OVERSEER_LOCK:
                ov_now = _read_overseer_state(o_dir, version, project_id=str(proj["id"]))
                if ov_now["status"] == "sleeping" or _overseer_busy(o_dir, version, ov_now):
                    continue
                if now < ov_now["retry_after_ts"]:
                    continue
                anomalies = detect_overseer_anomalies(
                    p_dir, o_dir, version, st_payload, ov_now, pr_merge_info, now,
                )
                seen = ov_now.get("seen_anomalies") or {}
                retry = ov_now.get("anomaly_retry_ts") or {}
                cooldowns = ov_now.get("anomaly_cooldown_ts") or {}
                active_cooldowns = {k: v for k, v in cooldowns.items() if isinstance(v, (int, float)) and v > now}
                deferred = {a["key"]: retry[a["key"]] for a in anomalies if retry.get(a["key"], 0) > now}
                fresh = [
                    a for a in anomalies
                    if a["key"] not in seen
                    and a["key"] not in deferred
                    and a["key"] not in active_cooldowns
                ]
                retained = {a["key"]: seen[a["key"]] for a in anomalies if a["key"] in seen}
                if not spawn_turns:  # Simulated heartbeat: no worker will commit the acknowledgement.
                    retained.update({a["key"]: now for a in fresh})
                    for a in fresh:
                        if a.get("key"):
                            cd = OVERSEER_CRITICAL_COOLDOWN_SEC if a.get("severity") == "critical" else OVERSEER_WARNING_COOLDOWN_SEC
                            active_cooldowns[a["key"]] = now + cd
                if retained != seen or retry != deferred or active_cooldowns != cooldowns:
                    ov_now["anomaly_retry_ts"] = deferred
                    ov_now["seen_anomalies"] = retained
                    ov_now["anomaly_cooldown_ts"] = active_cooldowns
                    _write_overseer_state(o_dir, version, ov_now)

            event = {"project": proj["id"], "version": version}
            if fresh:
                event.update(event="anomaly_turn", trigger=f"anomaly:{fresh[0]['kind']}", anomalies=fresh)
            else:
                interval = _overseer_check_interval_sec()
                ref_ts = parse_iso_utc(ov_now.get("last_turn_utc")) or parse_iso_utc(ov_now.get("woken_utc"))
                if interval <= 0 or not ref_ts or now - ref_ts < interval:
                    continue
                event.update(event="periodic_turn", trigger="periodic_health_check")
            if spawn_turns:
                code, _ = trigger_overseer_turn(
                    project_id=str(proj["id"]), project_dir=p_dir, orch_dir=o_dir, version=version,
                    trigger=event["trigger"], anomalies=fresh, state_payload=st_payload, pr_merge_info=pr_merge_info,
                )
                if code != HTTPStatus.OK:
                    continue
            events.append(event)
    return events


def _automation_watcher_loop(config: MonitorConfig, stop_event: threading.Event) -> None:
    last_pr_poll = 0.0
    last_overseer_hb = 0.0
    while not stop_event.wait(HANDOFF_POLL_SEC):
        now = time.monotonic()
        if (now - last_pr_poll) >= AUTO_START_POLL_SEC:
            last_pr_poll = now
            try:
                check_and_auto_start_new_prs(config, force_refresh=True)
            except Exception as exc:
                print(f"[watcher] PR poll error: {exc}", file=sys.stderr, flush=True)
        try:
            check_and_auto_start_handoffs(config)
        except Exception as exc:
            print(f"[watcher] handoff check error: {exc}", file=sys.stderr, flush=True)
        if (now - last_overseer_hb) >= OVERSEER_HEARTBEAT_SEC:
            last_overseer_hb = now
            try:
                tick_overseer_watchers(config)
            except Exception as exc:
                print(f"[watcher] overseer heartbeat error: {exc}", file=sys.stderr, flush=True)


def stop_pipeline_run(project_dir: Path, version: str, orch_dir: Path | None = None) -> tuple[int, dict[str, Any]]:
    """Invoke orchestrator `pipeline.py stop` to halt an active pipeline and its version-scoped workers."""
    pipeline_script = _resolve_pipeline_script(project_dir)
    if pipeline_script is None or not pipeline_script.is_file():
        return HTTPStatus.BAD_REQUEST, {"error": f"Pipeline runner not found for {project_dir}"}
    if not VERSION_DIR_RE.match(version):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid version: {version}"}

    proc: subprocess.CompletedProcess[str] | None = None
    try:
        proc = subprocess.run(
            [sys.executable, str(pipeline_script), "stop", "--repo-root", str(project_dir), "--version", version],
            cwd=str(project_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=20,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        proc = None
    eff_orch_dir = orch_dir or resolve_orch_dir(project_dir, None)
    launched_stopped = _terminate_launched_procs(eff_orch_dir, version=version, stage_ids=None)
    extra_stopped = _terminate_active_files(eff_orch_dir, stage_ids=None, version=version)
    pstate = safe_read_json(eff_orch_dir / version / "pipeline-state.json")
    if isinstance(pstate, dict):
        rpid = pstate.get("runner_pid")
        if isinstance(rpid, int) and rpid > 0 and pid_alive(rpid) and _terminate_pid_tree(rpid):
            launched_stopped.append("__PIPELINE__")
        if isinstance(pstate.get("stages"), dict):
            for sid, st_obj in pstate["stages"].items():
                if isinstance(st_obj, dict) and st_obj.get("status") == "running":
                    if _terminate_pgid_or_pid(st_obj.get("pgid"), st_obj.get("pid")):
                        launched_stopped.append(str(sid))
    with _CACHE_LOCK:
        _CACHE.clear()
    if (proc is None or proc.returncode != 0) and not extra_stopped and not launched_stopped:
        err_msg = (
            "Pipeline stop timed out"
            if proc is None
            else (proc.stderr.strip() or proc.stdout.strip() or "Failed to stop pipeline")
        )
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": err_msg}
    try:
        parsed = json.loads(proc.stdout) if proc is not None else {}
        data = parsed if isinstance(parsed, dict) and parsed else {"stopped": True, "version": version}
    except json.JSONDecodeError:
        data = {"stopped": True, "version": version}
    if extra_stopped or launched_stopped:
        data["stopped"] = True
        if extra_stopped:
            data["stopped_workers"] = extra_stopped
        if launched_stopped:
            data["stopped_launched"] = sorted(set(launched_stopped))
    return HTTPStatus.OK, data


def _collect_git_refs(project_dir: Path) -> tuple[dict[str, str], dict[str, str], set[str]] | None:
    """Fetch all local branches, remote tracking branches, and tags in one fast `git for-each-ref` call."""
    local_branches: dict[str, str] = {}
    remote_branches: dict[str, str] = {}
    tags: set[str] = set()
    if not is_git_repo(project_dir):
        return local_branches, remote_branches, tags
    out = _command_output(
        ["git", "-C", str(project_dir), "for-each-ref", "--format=%(refname)\t%(objectname)"],
        timeout=3.0,
    )
    if out is None:
        return None
    for line in out.splitlines():
        if "\t" not in line:
            return None
        ref, sha = line.split("\t", 1)
        ref = ref.strip()
        sha = sha.strip()
        if ref.startswith("refs/heads/"):
            local_branches[ref[len("refs/heads/"):]] = sha
        elif ref.startswith("refs/remotes/"):
            remote_branches[ref[len("refs/remotes/"):]] = sha
        elif ref.startswith("refs/tags/"):
            tags.add(ref[len("refs/tags/"):])
    return local_branches, remote_branches, tags


def read_tech_spec_text(
    project_dir: Path,
    worktrees: list[dict[str, str]],
    version: str,
    local_branches: dict[str, str] | None = None,
    remote_branches: dict[str, str] | None = None,
) -> tuple[str | None, str]:
    rel_candidates = (
        Path("docs") / "specs" / f"{version}-technical-spec.md",
        Path("docs") / "specs" / f"{version}-spec.md",
        Path("specs") / f"{version}-technical-spec.md",
    )
    candidates: list[Path] = []
    for rel in rel_candidates:
        for wt in worktrees:
            br = wt.get("branch", "")
            if br in (f"{version}-impl", f"{version}-spec") or br.startswith(f"{version}-"):
                candidates.append(Path(wt["path"]) / rel)
        candidates.append(project_dir / rel)

    for p in candidates:
        if p.is_file():
            try:
                return str(p), p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                pass

    if is_git_repo(project_dir):
        known_refs: set[str] | None = None
        if local_branches is not None or remote_branches is not None:
            known_refs = set(local_branches or ()) | set(remote_branches or ())
        for ref in (f"{version}-impl", f"{version}-spec", f"origin/{version}-impl", f"origin/{version}-spec", "main", "HEAD"):
            if known_refs is not None and ref != "HEAD" and ref not in known_refs:
                continue
            for rel in rel_candidates:
                rel_posix = rel.as_posix()
                out = run_cmd(
                    ["git", "-C", str(project_dir), "show", f"{ref}:{rel_posix}"],
                    timeout=3.0,
                )
                if out and "## Implementation Tickets" in out:
                    return f"git:{ref}:{rel_posix}", out
    return None, ""


def _load_and_parse_tech_spec(
    project_dir: Path,
    worktrees: list[dict[str, str]],
    version: str,
    local_branches: dict[str, str],
    remote_branches: dict[str, str],
) -> tuple[str | None, str, list[dict[str, Any]], list[dict[str, Any]], list[Any], dict[str, Any] | None]:
    """Read, parse, and toolkit-enrich a version's technical spec with fingerprint caching."""
    rel_candidates = (
        Path("docs") / "specs" / f"{version}-technical-spec.md",
        Path("docs") / "specs" / f"{version}-spec.md",
        Path("specs") / f"{version}-technical-spec.md",
    )
    file_fp: str | None = None
    for rel in rel_candidates:
        for wt in worktrees:
            br = wt.get("branch", "")
            if br in (f"{version}-impl", f"{version}-spec") or br.startswith(f"{version}-"):
                cand = Path(wt["path"]) / rel
                if cand.is_file():
                    try:
                        st = cand.stat()
                        file_fp = f"file:{cand}:{st.st_mtime_ns}:{st.st_size}"
                        break
                    except OSError:
                        pass
        if file_fp:
            break
        cand = project_dir / rel
        if cand.is_file():
            try:
                st = cand.stat()
                file_fp = f"file:{cand}:{st.st_mtime_ns}:{st.st_size}"
                break
            except OSError:
                pass

    if file_fp is None:
        head_sha = next((w.get("head") or "" for w in worktrees if Path(w.get("path", "")).resolve() == project_dir.resolve()), "")
        ref_parts = [
            f"{r}={local_branches.get(r) or remote_branches.get(r) or ''}"
            for r in (f"{version}-impl", f"{version}-spec", f"origin/{version}-impl", f"origin/{version}-spec", "main")
        ]
        ref_parts.append(f"HEAD={head_sha}")
        file_fp = "git:" + "|".join(ref_parts)

    cache_key = (str(project_dir.resolve()), version, file_fp)
    with _SPEC_PARSE_CACHE_LOCK:
        cached = _SPEC_PARSE_CACHE.get(cache_key)
    if cached is not None:
        c_path, c_text, c_tickets, c_groups, c_parsed = cached
        mods = load_orchestrator_modules(project_dir)
        tickets_copy = [
            {
                **t,
                "depends_on": list(t.get("depends_on") or []),
                "checks": list(t.get("checks") or []),
                "owns": list(t.get("owns") or []),
                "shared_edits": list(t.get("shared_edits") or []),
            }
            for t in c_tickets
        ]
        groups_copy = [{**g, "tickets": list(g.get("tickets") or [])} for g in c_groups]
        return c_path, c_text, tickets_copy, groups_copy, list(c_parsed), mods

    spec_path, spec_text = read_tech_spec_text(
        project_dir,
        worktrees,
        version,
        local_branches=local_branches,
        remote_branches=remote_branches,
    )
    spec_tickets, spec_groups = parse_tech_spec(spec_text)
    parsed_toolkit_specs, orch_mods = enrich_tickets_with_toolkit(project_dir, spec_path, spec_text, spec_tickets)

    stored_tickets = [
        {
            **t,
            "depends_on": list(t.get("depends_on") or []),
            "checks": list(t.get("checks") or []),
            "owns": list(t.get("owns") or []),
            "shared_edits": list(t.get("shared_edits") or []),
        }
        for t in spec_tickets
    ]
    stored_groups = [{**g, "tickets": list(g.get("tickets") or [])} for g in spec_groups]
    with _SPEC_PARSE_CACHE_LOCK:
        if len(_SPEC_PARSE_CACHE) >= _SPEC_PARSE_CACHE_MAX:
            _SPEC_PARSE_CACHE.clear()
        _SPEC_PARSE_CACHE[cache_key] = (spec_path, spec_text, stored_tickets, stored_groups, list(parsed_toolkit_specs))

    return spec_path, spec_text, spec_tickets, spec_groups, parsed_toolkit_specs, orch_mods


def strip_md_links(text: str) -> str:
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = text.replace("`", "").replace("**", "")
    return re.sub(r"\s+", " ", text).strip()


def parse_tech_spec(spec_text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse ## Implementation Tickets and ### Execution Plan from a technical spec."""
    if not spec_text:
        return [], []

    lines = spec_text.splitlines()
    tickets: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []

    in_tickets = False
    in_exec_plan = False

    for line in lines:
        stripped = line.strip()
        if re.match(r"^##\s+Implementation Tickets\b", stripped, re.I):
            in_tickets = True
            in_exec_plan = False
            continue
        if re.match(r"^#{2,3}\s+Execution Plan\b", stripped, re.I):
            in_tickets = False
            in_exec_plan = True
            continue
        if (in_tickets or in_exec_plan) and re.match(r"^##\s+", stripped):
            in_tickets = False
            in_exec_plan = False
            continue

        if in_tickets and stripped.startswith("|"):
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if len(cells) >= 5:
                tid = strip_md_links(cells[0])
                if TICKET_ID_RE.match(tid):
                    title = strip_md_links(cells[1])
                    owner = strip_md_links(cells[2])
                    scope_raw = strip_md_links(cells[3])
                    deps_raw = strip_md_links(cells[4])
                    deps = [d for d in re.findall(r"\b[A-Z]{2,10}-\d+(?:[A-Z0-9-]*[A-Z0-9])?\b", deps_raw) if d != tid]
                    acs = re.findall(r"\b(?:AC|F|ART|REQ)-\d+\b", cells[5]) if len(cells) > 5 else []
                    checks = (
                        re.findall(r"\b(?:T-CORE|T-ENG|T-TOOL|LINT-ART|PT|TEST|QA|CHK)-\d+\b", cells[6])
                        if len(cells) > 6
                        else []
                    )
                    tickets.append({
                        "id": tid,
                        "title": title,
                        "owner": owner,
                        "scope": scope_raw[:420] + ("..." if len(scope_raw) > 420 else ""),
                        "depends_on": deps,
                        "acs_count": len(set(acs)),
                        "checks": sorted(set(checks))[:12],
                        "owns": [],
                        "shared_edits": [],
                        "hardware_notes": "",
                        "verification_cmd": "",
                    })

        if in_exec_plan and stripped.startswith("|"):
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if len(cells) >= 3:
                gname_raw = strip_md_links(cells[0]).strip("`* ")
                if re.match(r"^(?:(?:Group|Stage|Wave|Phase)\s*#?\s*\d+|\d+)(?:\b|$)", gname_raw, re.I):
                    gtickets = re.findall(r"\b[A-Z]{2,10}-\d+(?:[A-Z0-9-]*[A-Z0-9])?\b", cells[1])
                    if gtickets:
                        gname = f"Group {gname_raw}" if re.fullmatch(r"\d+", gname_raw) else gname_raw
                        parallel = cells[2].strip().lower() in ("yes", "true", "parallel")
                        notes = strip_md_links(cells[3]) if len(cells) > 3 else ""
                        groups.append({
                            "name": gname,
                            "tickets": gtickets,
                            "parallel": parallel,
                            "notes": notes[:280] + ("..." if len(notes) > 280 else ""),
                        })

    return tickets, groups


def enrich_tickets_with_toolkit(
    project_dir: Path,
    spec_path: str | None,
    spec_text: str,
    spec_tickets: list[dict[str, Any]],
) -> tuple[list[Any], dict[str, Any] | None]:
    """Use the project's tools/orchestrator/build_ticket_brief.py when available for exact Owns/Shared edits."""
    mods = load_orchestrator_modules(project_dir)
    if not mods or not spec_text:
        return [], mods

    brief_mod = mods["brief"]
    tmp_path: Path | None = None
    try:
        if spec_path and not spec_path.startswith("git:") and Path(spec_path).is_file():
            target = Path(spec_path)
        else:
            with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8", delete=False) as tf:
                tf.write(spec_text)
                tmp_path = Path(tf.name)
            target = tmp_path

        parsed_specs = brief_mod.parse_technical_spec_tickets(target)
        by_id = {t.ticket_id: t for t in parsed_specs}
        for t in spec_tickets:
            ps = by_id.get(t["id"])
            if ps:
                t["owns"] = list(ps.owns)
                t["shared_edits"] = list(ps.shared_edits)
                t["hardware_notes"] = ps.hardware_notes
                t["verification_cmd"] = ps.verification_cmd
                t["role_key"] = ps.role_key
        return parsed_specs, mods
    except Exception:
        return [], mods
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def parse_log_metadata(
    log_path: Path,
    orch_dir: Path,
    exit_markers: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Extract dispatch header and exit footer from orchestrator child logs (v5.0 & v5.1+ formats)."""
    stat = log_path.stat()
    size = stat.st_size
    mtime_ns = stat.st_mtime_ns
    try:
        resolved_log = str(log_path.resolve())
        resolved_orch = str(orch_dir.resolve())
    except OSError:
        resolved_log = str(log_path)
        resolved_orch = str(orch_dir)

    ts_name_match = re.match(r"^([A-Z0-9][A-Z0-9._-]+?)-\d{8}-\d{6}\.log$", log_path.name)
    fname_tid = ts_name_match.group(1) if ts_name_match else log_path.stem
    marker_sig = ""
    if exit_markers:
        relevant_markers: list[tuple[str, dict[str, Any]]] = []
        if fname_tid in exit_markers and isinstance(exit_markers[fname_tid], dict):
            relevant_markers.append((fname_tid, exit_markers[fname_tid]))
        else:
            for em_tid, em_val in exit_markers.items():
                if not isinstance(em_val, dict):
                    continue
                lf = str(em_val.get("log_file") or "")
                if lf and Path(lf).name == log_path.name:
                    relevant_markers.append((em_tid, em_val))
        if relevant_markers:
            parts = [
                (
                    f"{em_tid}:{em_val.get('run_id')}:{em_val.get('exit_code')}:{em_val.get('completed_utc')}:"
                    f"{em_val.get('output_truncated')}:{em_val.get('exit_reason')}:{em_val.get('stopped_by_user')}:"
                    f"{em_val.get('termination_reason')}"
                )
                for em_tid, em_val in relevant_markers
            ]
            marker_sig = "|".join(sorted(parts))

    cache_key = (f"{resolved_orch}|{resolved_log}", mtime_ns, size, marker_sig)
    with _LOG_META_CACHE_LOCK:
        cached_meta = _LOG_META_CACHE.get(cache_key)
    if cached_meta is not None:
        return dict(cached_meta)

    head_text = ""
    tail_text = ""
    read_failed = False
    try:
        with log_path.open("rb") as f:
            head_text = f.read(8192).decode("utf-8", errors="replace")
            if size > 8192:
                f.seek(max(0, size - 32768))
                tail_text = f.read(32768).decode("utf-8", errors="replace")
            else:
                tail_text = head_text
    except Exception:
        read_failed = True

    def find_field(text: str, key: str) -> str | None:
        m = re.search(rf"^{re.escape(key)}:[ \t]*(.*)$", text, re.M)
        return m.group(1).strip() if m else None

    header = re.split(r"^={5,}\s*$", head_text, maxsplit=1, flags=re.M)[0]
    raw_ticket_id = find_field(header, "Ticket ID")
    ticket_id = raw_ticket_id or fname_tid

    dispatch_utc = find_field(header, "Dispatch UTC")
    raw_run_id = find_field(header, "Run ID")
    run_id = raw_run_id or log_path.stem
    attempt_str = find_field(header, "Attempt") or find_field(head_text, "Attempt")
    role_raw = find_field(header, "Role Profile") or find_field(head_text, "Role Profile") or ""
    runtime_raw = find_field(header, "Runtime") or find_field(head_text, "Runtime") or ""
    model_raw = find_field(header, "Model Route") or find_field(head_text, "Model Route") or ""
    branch = find_field(header, "Branch")
    worktree = find_field(header, "Worktree")
    base_sha = find_field(header, "Base SHA") or ""
    caused_by = (find_field(header, "Caused By") or find_field(header, "Parent ID")
                 or find_field(header, "Parent Ticket") or find_field(header, "Attached To") or "")
    supersedes_raw = find_field(header, "Supersedes") or ""
    supersedes = _parse_ticket_id_list(supersedes_raw, exclude=ticket_id)
    pid_str = find_field(header, "PID") or ""

    role = ""
    if role_raw:
        paren_m = re.search(r"\(([^)]+)\)", role_raw)
        if "/" in role_raw and paren_m:
            role = paren_m.group(1).strip()
        else:
            role = role_raw.split("(")[0].strip()

    runtime = ""
    provider = ""
    model = ""
    thinking = ""
    if runtime_raw:
        rm = RUNTIME_LINE_RE.match(runtime_raw.strip())
        if rm:
            runtime = rm.group("runtime") or ""
            meta_str = rm.group("meta") or ""
            pm = re.search(r"provider=([^,\s)]+)", meta_str)
            mm = re.search(r"model=([^,\s)]+)", meta_str)
            tm = re.search(r"thinking=([^,\s)]+)", meta_str)
            if pm:
                provider = pm.group(1)
            if mm:
                model = mm.group(1)
            if tm:
                thinking = tm.group(1)
    if not model and model_raw:
        prov_match = re.search(r"--provider\s+([^\s]+)", model_raw)
        if prov_match:
            provider = prov_match.group(1)
        model_match = re.search(r"--model\s+([^\s]+)", model_raw)
        model = model_match.group(1) if model_match else model_raw.split("(")[0].strip()
        think_match = re.search(r"--thinking\s+([^\s]+)", model_raw)
        if think_match:
            thinking = think_match.group(1)

    exit_code: int | None = None
    completed_utc: str | None = None

    footer_matches = list(EXIT_FOOTER_RE.finditer(tail_text))
    if footer_matches:
        last_m = footer_matches[-1]
        try:
            exit_code = int(last_m.group(1))
        except ValueError:
            exit_code = None
        completed_utc = last_m.group(2).strip()
    else:
        exit_code_str = find_field(tail_text, "Exit Code")
        completed_utc = find_field(tail_text, "Completed UTC")
        if exit_code_str is not None:
            try:
                exit_code = int(exit_code_str)
            except ValueError:
                exit_code = None

    marker_output_truncated = False
    marker_exit_reason = ""
    stopped_by_user = False
    termination_reason = ""
    if exit_markers and ticket_id in exit_markers:
        em = exit_markers[ticket_id]
        if em.get("run_id") == run_id or str(log_path) == str(em.get("log_file", "")):
            if exit_code is None and isinstance(em.get("exit_code"), int):
                exit_code = em["exit_code"]
            if not completed_utc and em.get("completed_utc"):
                completed_utc = str(em["completed_utc"])
            if em.get("output_truncated"):
                marker_output_truncated = True
            if em.get("exit_reason"):
                marker_exit_reason = str(em["exit_reason"])
            if em.get("stopped_by_user"):
                stopped_by_user = True
            if em.get("termination_reason"):
                termination_reason = str(em["termination_reason"])

    start_ts = parse_iso_utc(dispatch_utc)
    end_ts = parse_iso_utc(completed_utc)
    duration_sec = int(end_ts - start_ts) if (start_ts and end_ts and end_ts >= start_ts) else None
    output_truncated = bool(
        marker_output_truncated
        or OUTPUT_TRUNCATED_RE.search(head_text)
        or OUTPUT_TRUNCATED_RE.search(tail_text)
    )
    # Detect silent exit_code=0 agent executor failures (e.g. inline media budget exceeded with no report body).
    tail_non_header = tail_text
    if "===" in tail_non_header:
        parts_body = re.split(r"^={5,}\s*$", tail_non_header, maxsplit=1, flags=re.M)
        if len(parts_body) == 2:
            tail_non_header = parts_body[1]
    tail_without_footer = EXIT_FOOTER_RE.sub("", tail_non_header).strip()
    executor_error = bool(
        exit_code == 0
        and EXECUTOR_ERROR_RE.search(tail_without_footer)
        and len(tail_without_footer) < 2500
    )
    exit_reason = (
        marker_exit_reason
        or ("output_token_limit" if (output_truncated and exit_code != 0) else "")
        or ("executor_error" if executor_error else "")
        or termination_reason
        or ("stopped_by_user" if stopped_by_user else "")
    )
    is_dispatch_log = bool(
        "=== ORCHESTRATOR CHILD DISPATCH ===" in head_text
        or raw_ticket_id is not None
        or raw_run_id is not None
        or dispatch_utc is not None
        or bool(role_raw)
        or bool(footer_matches)
        or exit_code is not None
        or ts_name_match is not None
    )

    try:
        rel_log = str(log_path.relative_to(orch_dir))
    except ValueError:
        rel_log = log_path.name

    result = {
        "ticket_id": ticket_id,
        "run_id": run_id,
        "attempt": attempt_str or "",
        "role": role,
        "runtime": runtime,
        "provider": provider,
        "model": model,
        "thinking": thinking,
        "branch": branch or "",
        "worktree": worktree or "",
        "base_sha": base_sha,
        "caused_by": caused_by,
        "downstream_owner": find_field(header, "Downstream Owner") or "",
        "supersedes": supersedes,
        "pid": int(pid_str) if re.fullmatch(r"[0-9]{1,10}", pid_str) else None,
        "dispatch_utc": dispatch_utc,
        "completed_utc": completed_utc,
        "duration_sec": duration_sec,
        "exit_code": exit_code,
        "output_truncated": output_truncated,
        "executor_error": executor_error,
        "exit_reason": exit_reason,
        "stopped_by_user": stopped_by_user,
        "termination_reason": termination_reason,
        "is_dispatch_log": is_dispatch_log,
        "size_bytes": size,
        "mtime": stat.st_mtime,
        "rel_path": rel_log,
    }
    if not read_failed:
        with _LOG_META_CACHE_LOCK:
            if len(_LOG_META_CACHE) >= _LOG_META_CACHE_MAX:
                _LOG_META_CACHE.clear()
            _LOG_META_CACHE[cache_key] = dict(result)
    return result


def _read_git_status(root: str) -> tuple[int, list[dict[str, str]]] | None:
    # Large DrvFS + LFS indexes can take several seconds even when clean.
    # Background reads have their own bounded pool; snapshots only wait STATUS_WAIT_SEC.
    timeout = 30.0 if re.match(r"^/mnt/[a-z]/", root) else 3.0
    out = _command_output(["git", "--no-optional-locks", "-C", root, "status", "--short"], timeout=timeout)
    if out is None:
        return None
    lines = out.splitlines()
    if any(len(line) < 4 or line[2] != " " for line in lines):
        return None
    return len(lines), [{"status": line[:2].strip(), "path": line[3:].strip()} for line in lines[:80]]


def _git_history(root: str, ref: str, base_sha: str | None) -> tuple[list[dict[str, str]], int | None]:
    out = _command_output(["git", "-C", root, "log", "--format=%h|%s|%ci", "-n", "5", ref], timeout=3.0)
    commits = []
    for line in (out or "").splitlines():
        sha, _, rest = line.partition("|")
        subject, sep, date = rest.rpartition("|")
        if not sha or not sep or not date:
            return [], None
        commits.append({"sha": sha, "subject": subject, "date": date})
    ahead = None
    if commits and base_sha:
        cnt = run_cmd(["git", "-C", root, "rev-list", "--count", f"{base_sha}..{ref}"], timeout=3.0).strip()
        if cnt.isdecimal():
            ahead = int(cnt)
    return commits, ahead


def get_worktree_git_info(
    project_dir: Path | None,
    wt_path: Path | None,
    branch_name: str,
    base_sha: str | None = None,
    existing_branches: set[str] | None = None,
    *,
    tip_sha: str | None = None,
    status_future: Future | None = None,
    status_deadline: float = 0,
) -> dict[str, Any]:
    if wt_path is None and (project_dir is None or not is_git_repo(project_dir)
                            or (existing_branches is not None and branch_name not in existing_branches)):
        return {"exists": False, "worktree_status": "absent", "dirty_count": None, "ahead_count": None}

    root = str(wt_path or project_dir)
    if tip_sha:
        # History is immutable for a fixed pair of object IDs. Never cache by branch name alone.
        commits, ahead = _snapshot_future(
            ("history", root, tip_sha, base_sha), lambda: _git_history(root, tip_sha, base_sha), 30.0,
        ).result()
    else:
        commits, ahead = _git_history(root, "HEAD" if wt_path else branch_name, base_sha)

    status = None
    if status_future is not None:
        try:
            status = status_future.result(timeout=max(0, status_deadline - time.monotonic()))
        except FutureTimeout:
            pass  # A later snapshot can consume the finished poll.
    elif wt_path is not None and wt_path.is_dir():
        status = _read_git_status(root)
    dirty_count, changes = status if status is not None else (None, [])
    return {
        "exists": True,
        "worktree_status": ("absent" if wt_path is None else "unknown" if status is None
                            else "dirty" if dirty_count else "clean"),
        "dirty_known": status is not None,
        "dirty_count": dirty_count,
        "changes": changes,
        "history_known": bool(commits),
        "commits": commits,
        "ahead_count": ahead,
    }


def get_live_processes(project_name: str) -> list[dict[str, Any]]:
    out = run_cmd(["ps", "-eo", "pid,ppid,pcpu,pmem,etime,tty,args"], timeout=3.0)
    procs: list[dict[str, Any]] = []
    role_tokens = (
        "implementer",
        "designer",
        "technical-artist",
        "character-artist",
        "art-reviewer",
        "code-reviewer",
        "art-auditor",
        "software-architect",
        "product-manager",
        "reviewer",
        "qa",
    )
    orch_cli_tokens = (
        "orchestrator/dispatch.py",
        "orchestrator/audit.py",
        "orchestrator/build_ticket_brief.py",
        "orchestrator/pipeline.py",
    )
    pipeline_tokens = (
        "sync_win_mirror.sh",
        "run_ue_steps.py",
        "run_playtests.py",
        "build_all_meshes.py",
        "pack_pbr_maps.py",
        "render_contact_sheets.py",
        "verify-all.sh",
        "run_gates.py",
    )

    my_pid = os.getpid()
    proj_low = project_name.lower()

    for line in out.splitlines()[1:]:
        parts = line.strip().split(None, 6)
        if len(parts) < 7:
            continue
        pid_s, ppid_s, cpu, mem, etime, tty, args = parts
        if not pid_s.isdigit() or int(pid_s) == my_pid:
            continue
        low = args.lower()
        kind = None
        if "subagent_watchdog.py" in low or "orchestrator/watchdog.py" in low or ("watchdog.py" in low and "run" in low):
            kind = "watchdog"
        elif any(tok in low for tok in orch_cli_tokens):
            kind = "orchestrator_cli"
        elif any(tok in low for tok in pipeline_tokens):
            kind = "pipeline_worker"
        elif "pi-profile" in low and any(r in low for r in role_tokens):
            kind = "subagent"
        elif "orchestrator child exit" in low or "__prompt_placeholder__" in low or (proj_low and proj_low in low and "agent-workflow-monitor" not in low):
            kind = "subagent_wrapper"
        elif (
            re.search(r"(^|/)(pi|claude|codex)(\s|$)", low)
            or "pi-profile" in low
            or "agy acp" in low
        ):
            kind = "agent_runtime"

        if kind:
            short_cmd = args if len(args) <= 140 else args[:137] + "..."
            procs.append({
                "pid": int(pid_s),
                "ppid": int(ppid_s) if ppid_s.isdigit() else 0,
                "cpu": float(cpu),
                "mem": float(mem),
                "etime": etime,
                "tty": tty,
                "kind": kind,
                "cmd": short_cmd,
                "_full_cmd": args,
            })
    return procs


def evaluate_watchdog_health(orch_dir: Path, status_json: dict[str, Any], now: float) -> dict[str, Any]:
    """Evaluate watchdog liveness and heartbeat freshness matching watchdog v5.0/v5.1 rules."""
    def _safe_int(val: Any, default: int = 0) -> int:
        try:
            return int(val)
        except (TypeError, ValueError):
            return default

    state = str(status_json.get("state") or "OFFLINE")
    version = str(status_json.get("version") or "")
    interval_sec = max(1, _safe_int(status_json.get("interval_sec"), 30))
    updated_utc = status_json.get("updated_utc")
    updated_ts = parse_iso_utc(updated_utc)
    age_sec = int(max(0.0, now - updated_ts)) if updated_ts is not None else None

    status_pid = _safe_int(status_json.get("watchdog_pid"), 0)
    pid = status_pid
    pid_path = orch_dir / "watchdog.pid"
    if pid_path.is_file():
        try:
            parts = pid_path.read_text(encoding="utf-8", errors="replace").strip().split()
            if parts and parts[0].isdigit():
                file_pid = int(parts[0])
                # Prefer watchdog.pid unless it is dead while status.json reports a live watchdog PID.
                if pid_alive(file_pid) or not (status_pid > 0 and pid_alive(status_pid)):
                    pid = file_pid
        except OSError:
            pass

    alive = pid_alive(pid) if pid > 0 else False
    stale_limit = 2 * max(1, interval_sec) + 5
    stale = bool(state == "RUNNING" and (age_sec is None or age_sec > stale_limit))
    healthy = bool(state == "RUNNING" and alive and not stale)

    reason = "healthy"
    if state != "RUNNING":
        reason = state.lower()
    elif not alive:
        reason = f"pid {pid} not alive"
    elif stale:
        reason = f"heartbeat stale ({age_sec}s > {stale_limit}s)"

    tick_ms = _safe_int(status_json.get("tick_ms"), 0)
    return {
        "healthy": healthy,
        "degraded": bool(
            state == "RUNNING"
            and (
                status_json.get("degraded")
                or status_json.get("fs_probe_ok") is False
                or tick_ms > interval_sec * 1000
            )
        ),
        "degraded_reasons": status_json.get("degraded_reasons") or [],
        "stale": stale,
        "pid_alive": alive,
        "pid": pid,
        "state": state,
        "version": version,
        "interval_sec": interval_sec,
        "age_sec": age_sec,
        "reason": reason,
        "win_probe_ok": status_json.get("win_probe_ok", True),
        "crash_dialogs": status_json.get("crash_dialogs") or [],
    }


def find_brief_file(orch_dir: Path, version: str, ticket_id: str, active_meta: dict[str, Any] | None) -> tuple[str | None, int]:
    """Locate compiled Ticket Context Packet markdown for a ticket."""
    candidates: list[Path] = []
    if active_meta and active_meta.get("brief_file"):
        candidates.append(Path(str(active_meta["brief_file"])))
    briefs_dir = orch_dir / version / "briefs"
    candidates.append(briefs_dir / f"{ticket_id}.md")
    if briefs_dir.is_dir():
        for p in sorted(briefs_dir.glob(f"{ticket_id}*.md")):
            candidates.append(p)

    orch_resolved = orch_dir.resolve()
    for p in candidates:
        if p.is_file():
            try:
                rel = str(p.resolve().relative_to(orch_resolved))
                return rel, p.stat().st_size
            except Exception:
                continue
    return None, 0


GATE_SECTION_RE = re.compile(
    r"##\s+Gate:\s*(?P<name>[^\n]+)\n(?P<body>(?:(?!##\s+Gate:)[\s\S])*?)(?=\n##\s+Gate:|\Z)",
    re.MULTILINE,
)
GATE_DECISION_RE = re.compile(r"\*\*Decision:\*\*\s*\*\*(PASS|FAIL|BLOCKED)\*\*", re.IGNORECASE)
GATE_FINDINGS_RE = re.compile(
    r"\*\*Findings:\*\*\s*Critical=(\d+),\s*High=(\d+),\s*Medium=(\d+),\s*Low=(\d+)",
    re.IGNORECASE,
)
ARCH_STEP_GATES_RE = re.compile(
    r"\[ARCHITECT-STEP\]\s*GATES:\s*RA=(PASS|FAIL|BLOCKED)\s+SP=(PASS|FAIL|BLOCKED)(?:\s+findings=(\d+))?",
    re.IGNORECASE,
)
ARCH_STEP_COLD_RE = re.compile(
    r"\[ARCHITECT-STEP\]\s*COLD-REVIEW:\s*pass=(\d+)\s+status=([A-Z_-]+)(?:\s+findings=(\d+))?(?:\s+accepted=(\d+))?(?:\s+rejected=(\d+))?(?:\s+summary=(.+))?",
    re.IGNORECASE,
)
ARCH_STEP_APPROVED_RE = re.compile(
    r"\[ARCHITECT-STEP\]\s*(?:PUSHED|APPROVED):\s*pushed=(\w+)(?:\s+delegated_decisions=(\d+))?",
    re.IGNORECASE,
)
PM_STEP_GATES_RE = re.compile(
    r"\[PM-STEP\]\s*GATES:\s*PS=(PASS|FAIL|BLOCKED)\s+AI=(PASS|FAIL|BLOCKED)(?:\s+findings=(\d+))?",
    re.IGNORECASE,
)
PM_STEP_COLD_RE = re.compile(
    r"\[PM-STEP\]\s*COLD-REVIEW:\s*pass=(\d+)\s+status=([A-Z_-]+)(?:\s+findings=(\d+))?(?:\s+accepted=(\d+))?(?:\s+rejected=(\d+))?(?:\s+summary=(.+))?",
    re.IGNORECASE,
)
PM_STEP_HANDOFF_RE = re.compile(
    r"\[PM-STEP\]\s*(?:PUSHED|HANDOFF):\s*pushed=(\w+)",
    re.IGNORECASE,
)
SPEC_APPROVED_RE = re.compile(r"^\s*\*{0,2}Status\s*:?\*{0,2}\s*:?\s*Approved\b", re.IGNORECASE | re.MULTILINE)


def _read_latest_run_log(orch_dir: Path, runs: list[dict[str, Any]], max_bytes: int = 262144) -> str:
    if not runs:
        return ""
    latest_rel = runs[-1].get("rel_path")
    if not latest_rel:
        return ""
    lp = orch_dir / latest_rel
    if not lp.is_file():
        return ""
    try:
        st = lp.stat()
        key = (str(lp.resolve()), st.st_mtime_ns, st.st_size, max_bytes)
        with _LOG_TAIL_CACHE_LOCK:
            cached = _LOG_TAIL_CACHE.get(key)
        if cached is not None:
            return cached
        with lp.open("rb") as fh:
            if st.st_size > max_bytes:
                fh.seek(st.st_size - max_bytes)
            text = fh.read().decode("utf-8", errors="replace")
        with _LOG_TAIL_CACHE_LOCK:
            if len(_LOG_TAIL_CACHE) >= _LOG_TAIL_CACHE_MAX:
                _LOG_TAIL_CACHE.clear()
            _LOG_TAIL_CACHE[key] = text
        return text
    except OSError:
        return ""


_KNOWN_GATE_NAMES_RE = (
    r"Requirements\s*(?:&|and)\s*Architecture|requirements-architecture|"
    r"Code\s+Quality(?:\s*(?:&|and)\s*Design)?|code-quality|"
    r"(?:Code\s+)?Correctness\s*(?:&|and)\s*Maintainability|correctness-maintainability|"
    r"Security\s*(?:&|and)\s*Privacy|security-privacy|"
    r"(?:Scoped\s+)?Art[- ]Quality|art-quality|"
    r"Art\s+Inventory|art-inventory|"
    r"Product\s+Spec|product-spec"
)
_GATE_SUMMARY_LINE_RE = re.compile(
    rf"^\s*(?:[-*•]\s*|\|\s*)?(?P<name>{_KNOWN_GATE_NAMES_RE})\s*(?::|\|)\s*(?P<decision>PASS|FAIL|BLOCKED)\b(?P<rest>.*)$",
    re.IGNORECASE,
)
_GATE_INLINE_SLUG_RE = re.compile(
    r"\b(?P<name>requirements-architecture|code-quality|correctness-maintainability|security-privacy|"
    r"art-quality|art-inventory|product-spec)\s+(?P<decision>PASS|FAIL|BLOCKED)\b(?:\s*\((?P<meta>[^)]*)\))?",
    re.IGNORECASE,
)
_GATE_ART_TALLY_RE = re.compile(
    r"(?:^|[\s|*-])(?:scoped\s+)?art[- ]quality\s*[:|—–-]\s*(\d+)\s+PASS\b[, /·|]+(\d+)\s+FAIL\b",
    re.IGNORECASE,
)
_GATE_FINDINGS_SHORT_RE = re.compile(
    r"(?:Critical|C)\s*=\s*(\d+)\s*,\s*(?:High|H)\s*=\s*(\d+)\s*,\s*(?:Medium|M)\s*=\s*(\d+)(?:\s*,\s*(?:Low|L)\s*=\s*(\d+))?",
    re.IGNORECASE,
)
_GATE_FINDINGS_SLASH_RE = re.compile(r"\|\s*(\d+)\s*/\s*(\d+)\s*/\s*(\d+)\s*/\s*(\d+)\s*(?:\||$)")
_GATE_CMD_SINGLE_RE = re.compile(
    r"run_gates\.py\s+(requirements-architecture|code-quality|correctness-maintainability|security-privacy|"
    r"art-quality|art-inventory|product-spec)(?:\s+--|\s*$)",
    re.IGNORECASE,
)
_GATE_PLAIN_DECISION_RE = re.compile(r"^\s*(?:[-*•]\s*)?Decision\s*:\s*(PASS|FAIL|BLOCKED)\b", re.IGNORECASE)


def _classify_gate_key(gname: str) -> str:
    low = gname.lower()
    if "requirement" in low or "architecture" in low:
        return "RA"
    if "security" in low or "privacy" in low:
        return "SP"
    if "art" in low and "quality" in low:
        return "AQ"
    if "art" in low and "inventory" in low:
        return "AI"
    if "product" in low and "spec" in low:
        return "PS"
    if "quality" in low and "art" not in low:
        return "CQ"
    if "correctness" in low or "maintainability" in low:
        return "RC"
    return gname[:12]


def _parse_gate_findings(text: str) -> dict[str, int] | None:
    m = _GATE_FINDINGS_SHORT_RE.search(text)
    if m:
        return {
            "critical": int(m.group(1)),
            "high": int(m.group(2)),
            "medium": int(m.group(3)),
            "low": int(m.group(4) or 0),
        }
    m = _GATE_FINDINGS_SLASH_RE.search(text)
    if m:
        return {
            "critical": int(m.group(1)),
            "high": int(m.group(2)),
            "medium": int(m.group(3)),
            "low": int(m.group(4)),
        }
    return None


def _record_gate_entry(
    gates_map: dict[str, dict[str, Any]],
    gname: str,
    decision: str,
    findings: dict[str, int] | None,
) -> None:
    key = _classify_gate_key(gname)
    dec = decision.upper()
    has_warnings = bool(dec == "PASS" and findings and findings.get("medium", 0) > 0)
    gates_map[key] = {
        "key": key,
        "name": gname,
        "decision": dec,
        "findings": findings,
        "has_warnings": has_warnings,
    }


def _extract_gate_results(log_text: str) -> tuple[dict[str, dict[str, Any]], int]:
    """Parse `## Gate: ...` blocks and structured gate summaries from `quality-gates/run_gates.py` output."""
    gates_map: dict[str, dict[str, Any]] = {}
    gate_runs = 0
    raw_keys: set[str] = set()

    # 1. Exact raw markdown `## Gate: ...` blocks (authoritative when present).
    for m in GATE_SECTION_RE.finditer(log_text):
        gname = m.group("name").strip()
        body = m.group("body")
        dec_m = GATE_DECISION_RE.search(body)
        if not dec_m:
            continue
        decision = dec_m.group(1).upper()
        f_m = GATE_FINDINGS_RE.search(body)
        findings = (
            {
                "critical": int(f_m.group(1)),
                "high": int(f_m.group(2)),
                "medium": int(f_m.group(3)),
                "low": int(f_m.group(4)),
            }
            if f_m
            else _parse_gate_findings(body)
        )
        key = _classify_gate_key(gname)
        _record_gate_entry(gates_map, gname, decision, findings)
        raw_keys.add(key)
        gate_runs += 1

    # 2. Structured completion-report summaries (tables, bullets, inline slug verdicts, single-gate command blocks).
    lines = log_text.splitlines()
    pending_cmd_gate: tuple[str, int] | None = None
    for idx, raw_line in enumerate(lines):
        line = raw_line.replace("**", "").replace("`", "")
        stripped = line.strip()

        cmd_m = _GATE_CMD_SINGLE_RE.search(line)
        if cmd_m:
            pending_cmd_gate = (cmd_m.group(1).strip(), idx)
            continue
        if pending_cmd_gate is not None:
            cmd_name, cmd_idx = pending_cmd_gate
            if idx - cmd_idx > 14 or stripped.startswith("## ") or "run_gates.py" in line:
                pending_cmd_gate = None
            else:
                dec_m = _GATE_PLAIN_DECISION_RE.match(line)
                if dec_m:
                    key = _classify_gate_key(cmd_name)
                    if key not in raw_keys:
                        lookahead = "\n".join(
                            l.replace("**", "").replace("`", "") for l in lines[idx : min(len(lines), idx + 4)]
                        )
                        _record_gate_entry(gates_map, cmd_name, dec_m.group(1), _parse_gate_findings(lookahead))
                        gate_runs += 1
                    pending_cmd_gate = None
                    continue

        art_m = _GATE_ART_TALLY_RE.search(line)
        if art_m and "AQ" not in raw_keys:
            pass_n, fail_n = int(art_m.group(1)), int(art_m.group(2))
            if pass_n > 0 or fail_n > 0:
                _record_gate_entry(gates_map, "Art Quality", "FAIL" if fail_n else "PASS", None)
                gate_runs += 1

        sum_m = _GATE_SUMMARY_LINE_RE.match(line)
        if sum_m:
            gname = sum_m.group("name").strip()
            key = _classify_gate_key(gname)
            if key not in raw_keys:
                rest = sum_m.group("rest") or ""
                findings = _parse_gate_findings(rest)
                if findings is None and idx + 1 < len(lines):
                    nxt = lines[idx + 1].replace("**", "").replace("`", "")
                    if not _GATE_SUMMARY_LINE_RE.match(nxt):
                        findings = _parse_gate_findings(nxt)
                _record_gate_entry(gates_map, gname, sum_m.group("decision"), findings)
                gate_runs += 1
            continue

        for slug_m in _GATE_INLINE_SLUG_RE.finditer(line):
            gname = slug_m.group("name").strip()
            key = _classify_gate_key(gname)
            if key not in raw_keys:
                meta = slug_m.group("meta") or ""
                _record_gate_entry(gates_map, gname, slug_m.group("decision"), _parse_gate_findings(meta))
                gate_runs += 1

    return gates_map, gate_runs


_TICKET_CHECK_ID = r"(?:T-CORE|T-ENG|T-TOOL|LINT-ART|PT|TEST|QA|CHK)-\d+"
_TICKET_CHECK_RANGE = re.compile(
    r"\b(?P<prefix>T-CORE|T-ENG|T-TOOL|LINT-ART|PT|TEST|QA|CHK)-(?P<start>\d+)\s*[–—-]\s*"
    r"(?:(?P=prefix)-)?(?P<end>\d+)\b(?:\))?[ :|=–—-]+(?P<result>PASS(?:ED)?|FAIL(?:ED)?|BLOCKED)\b",
    re.I,
)
_TICKET_RESULT = re.compile(
    rf"\b(?P<name>{_TICKET_CHECK_ID}|(?:full|scoped)[ -]+(?:art[- ]?)?lint(?:_art\.py)?|"
    r"(?:render|blender\s+cpu|intermediate(?:\s+render)?|cycles|rhi|ue5)\s+checkpoints?|"
    r"verify-all\.sh|pytest|unittest)\b(?:\))?[ :|=–—-]+(?P<result>PASS(?:ED)?|FAIL(?:ED)?|BLOCKED|SKIP(?:PED)?)\b",
    re.I,
)
_TICKET_SUBTEST_RESULT = re.compile(
    rf"^\s*\|\s*(?P<name>{_TICKET_CHECK_ID})\s+(?P<sub>[A-Za-z][A-Za-z0-9_.-]*(?:\s+[A-Za-z][A-Za-z0-9_.-]*)?)\s*\|\s*"
    r"(?P<result>PASS(?:ED)?|FAIL(?:ED)?|BLOCKED|SKIP(?:PED)?)\b",
    re.I,
)
_TICKET_PREFIX_RESULT = re.compile(
    rf"(?:\[(?P<bv>PASS(?:ED)?|FAIL(?:ED)?|BLOCKED|SKIP(?:PED)?)\]|"
    rf"(?:^|\|\s*)(?P<pv>PASS(?:ED)?|FAIL(?:ED)?|BLOCKED|SKIP(?:PED)?))\s+(?P<name>{_TICKET_CHECK_ID})\b",
    re.I,
)
_TICKET_VERIFY_ALL_TABLE = re.compile(
    r"verify-all\.sh\b(?P<args>[^|\n]*)\|\s*(?P<result>PASS(?:ED)?|FAIL(?:ED)?|BLOCKED)\b",
    re.I,
)
_TICKET_UE_AUTO_TABLE = re.compile(
    r"(?:UnrealEditor-Cmd(?:\.exe)?|Automation\s+RunTests|[A-Za-z0-9_]+Game\.(?:Runtime|UI|VfxAssets|Core))\b"
    r"[^|\n]*\|\s*(?P<result>PASS(?:ED)?|FAIL(?:ED)?|BLOCKED)\b",
    re.I,
)
_TICKET_UNDERSCORE_CHECK = re.compile(
    r"\b(?P<prefix>T_CORE|T_ENG|T_TOOL)_(?P<num>\d+)(?:_[A-Za-z0-9]+)?\b"
    r"(?:\))?[ :|=–—-]+(?P<result>PASS(?:ED)?|FAIL(?:ED)?|BLOCKED|SKIP(?:PED)?)\b",
    re.I,
)
_REMEDIATION_TICKET_RE = re.compile(r"^(?:REM\d*|QG-FIX|CR-FIX)-", re.I)
_TICKET_RENDER_INSPECTED = re.compile(
    r"\binspected\b[^\n]*(?:contact\s+sheets?|cycles(?:\s+oidn)?\s+(?:sheets?|renders?)|"
    r"oidn\s+(?:sheets?|views?|street\s+contact\s+sheets?)|movierenderpipeline\s+frames?|"
    r"rhi\s+tiles?|ART-\d+[^\n]*\.png)[^\n]*\blocked\b[^\n]*\bboards?\b",
    re.I,
)
_TICKET_UNITTEST_SINGLE = re.compile(
    r"\bRan\s+[1-9]\d*\s+tests?\s+in\s+[\d.]+s\s*[—–-]+\s*(OK|FAILED)\b",
    re.I,
)
_TICKET_TEST_FUNC_ID = re.compile(
    r"\btest_(t_core|t_eng|t_tool|lint_art|pt|test|qa|chk)_(\d+)(?:_|\b)",
    re.I,
)
_LINT_ART_ALL_PASS_RE = re.compile(
    r"\b(?:post-import|full)\s+lint\s*:\s*12\s+PASS\b[, /·|]+0\s+FAIL\b",
    re.I,
)
_LINT_ART_SKIP_LIST_RE = re.compile(
    r"\bLINT-ART\s*:\s*(\d+)\s+PASS\b[, /·|]+0\s+FAIL\b[, /·|]+(\d+)\s+SKIP\s*\(([0-9,\s]+)\)",
    re.I,
)


def _norm_verdict(verdict: str) -> str:
    return {"PASSED": "PASS", "FAILED": "FAIL", "SKIPPED": "SKIP"}.get(verdict.upper(), verdict.upper())


def _ticket_verification(log: str, checks: list[str], art: bool) -> tuple[str, str, str]:
    """Report only observed results. Scoped lint never clears an outstanding full run."""
    results: dict[str, str] = {}
    required = {str(c).upper() for c in checks if re.fullmatch(_TICKET_CHECK_ID, str(c), re.I)}
    if art:
        required.add("Render checkpoint")
    log = re.sub(
        r"^Ran [1-9]\d* tests?[^\n]*\n\s*(OK|FAILED)\b",
        lambda m: "unittest PASS" if m[1] == "OK" else "unittest FAIL",
        log,
        flags=re.M,
    )
    has_sources_ok = False
    has_layout_check_ok = False
    for line in log.splitlines():
        line = line.replace("**", "").replace("`", "")
        if re.search(r"\bSOURCES_OK\b", line):
            has_sources_ok = True
        if re.search(r"\bLAYOUT_CHECK_OK\b", line):
            has_layout_check_ok = True

        # Single-line unittest summary (e.g. "Ran 4 tests in 2.175s — OK (test_t_tool_04_..., test_t_tool_08_...)")
        ut_single = _TICKET_UNITTEST_SINGLE.search(line)
        if ut_single:
            ut_verdict = "PASS" if ut_single.group(1).upper() == "OK" else "FAIL"
            results["unittest"] = ut_verdict
            for fm in _TICKET_TEST_FUNC_ID.finditer(line):
                cid = f"{fm.group(1).upper().replace('_', '-')}-{fm.group(2)}"
                if results.get(cid) != "FAIL":
                    results[cid] = ut_verdict

        # A tally is one outcome, not a PASS followed by an unrelated FAIL.
        tally = re.search(r"\b(\d+)\s+PASS\b[, /·|]+(\d+)\s+FAIL\b(?:[, /·|]+(\d+)\s+SKIP\b)?", line, re.I)
        if tally:
            prefix = line[:tally.start()]
            scope = re.search(r"\b(full|scoped)\b[^;]*\blint", prefix, re.I)
            name = f"{scope[1].title()} lint" if scope else "Check tally"
            results[name] = "FAIL" if int(tally[2]) else ("SKIP" if int(tally[3] or 0) or not int(tally[1]) else "PASS")
            if int(tally[2]) and name == "Check tally":
                # A later, unlabeled success cannot establish the same scope.
                results["Unresolved failures"] = "FAIL"

        # Full 12/12 post-import lint PASS or explicit LINT-ART pass/skip breakdown
        if _LINT_ART_ALL_PASS_RE.search(line):
            for cid in sorted(required):
                if cid.startswith("LINT-ART-") and results.get(cid) != "FAIL":
                    results[cid] = "PASS"
        skip_m = _LINT_ART_SKIP_LIST_RE.search(line)
        if skip_m:
            pass_n, skip_n = int(skip_m.group(1)), int(skip_m.group(2))
            skipped_nums = {int(n) for n in re.findall(r"\d+", skip_m.group(3))}
            if pass_n + skip_n == 12 and len(skipped_nums) == skip_n:
                for cid in sorted(required):
                    if cid.startswith("LINT-ART-"):
                        num = int(cid.rsplit("-", 1)[1])
                        if num not in skipped_nums and results.get(cid) != "FAIL":
                            results[cid] = "PASS"

        # Explicit check-ID ranges (e.g. "T-CORE-01–T-CORE-19 PASS", "| LINT-ART-01–12 | PASS")
        for rm in _TICKET_CHECK_RANGE.finditer(line):
            prefix = rm.group("prefix").upper()
            s_str, e_str = rm.group("start"), rm.group("end")
            s_num, e_num = int(s_str), int(e_str)
            verdict = _norm_verdict(rm.group("result"))
            if 0 <= e_num - s_num <= 30:
                width = max(len(s_str), len(e_str))
                matched_req = False
                for n in range(s_num, e_num + 1):
                    cid = f"{prefix}-{n:0{width}d}"
                    if cid in required:
                        matched_req = True
                        if results.get(cid) != "FAIL":
                            results[cid] = verdict
                if not matched_req:
                    results[f"{prefix}-{s_str}–{e_str}"] = verdict

        # Prefix verdict format ("[PASS] LINT-ART-05:", "[FAIL] LINT-ART-12:", "PASS LINT-ART-01 ...")
        for pm in _TICKET_PREFIX_RESULT.finditer(line):
            verdict = _norm_verdict(pm.group("bv") or pm.group("pv") or "")
            name = pm.group("name").upper()
            if name.startswith("LINT-ART-"):
                qualifier = line[:pm.start()].rsplit(";", 1)[-1]
                if re.search(r"\bscoped\b", qualifier, re.I) or re.match(r"\s*\(scoped\b", line[pm.end():], re.I):
                    name = "Scoped " + name
            if verdict == "FAIL" or results.get(name) != "FAIL":
                results[name] = verdict

        # Table rows with subtest suffix (e.g. "| T-ENG-16 NativeBuilder | PASS |")
        sub_m = _TICKET_SUBTEST_RESULT.match(line)
        if sub_m:
            name = sub_m.group("name").upper()
            sub_label = sub_m.group("sub").strip()
            verdict = _norm_verdict(sub_m.group("result"))
            if name.startswith("LINT-ART-") and re.search(r"\bscoped\b", sub_label, re.I):
                name = "Scoped " + name
            if verdict == "FAIL" or results.get(name) != "FAIL":
                results[name] = verdict

        # verify-all.sh / UE automation command rows in markdown tables
        va_m = _TICKET_VERIFY_ALL_TABLE.search(line)
        if va_m:
            suite_m = re.search(r"--suite\s+(\w+)", va_m.group("args") or "", re.I)
            vname = f"verify-all.sh ({suite_m.group(1).lower()})" if suite_m else "verify-all.sh"
            results[vname] = _norm_verdict(va_m.group("result"))
        else:
            ue_m = _TICKET_UE_AUTO_TABLE.search(line)
            if ue_m:
                ue_verdict = _norm_verdict(ue_m.group("result"))
                if ue_verdict == "FAIL" or results.get("UE automation") != "FAIL":
                    results["UE automation"] = ue_verdict

        # Underscore UE automation check IDs (e.g. "T_ENG_30_SavedGpuVfxAudit | PASS")
        for um in _TICKET_UNDERSCORE_CHECK.finditer(line):
            cid = f"{um.group('prefix').upper().replace('_', '-')}-{um.group('num')}"
            u_verdict = _norm_verdict(um.group("result"))
            if u_verdict == "FAIL" or results.get(cid) != "FAIL":
                results[cid] = u_verdict

        # Suffix verdict format (existing)
        for m in _TICKET_RESULT.finditer(line):
            name, verdict = m["name"].lower(), _norm_verdict(m["result"])
            if name.startswith(("full", "scoped")):
                name = "Full lint" if name.startswith("full") else "Scoped lint"
            elif "checkpoint" in name:
                name = "Render checkpoint"
            elif re.fullmatch(_TICKET_CHECK_ID, name, re.I):
                name = name.upper()
                if name.startswith("LINT-ART-"):
                    qualifier = line[:m.start()].rsplit(";", 1)[-1]
                    if re.search(r"\bscoped\b", qualifier, re.I) or re.match(r"\s*\(scoped\b", line[m.end():], re.I):
                        name = "Scoped " + name
            results[name] = verdict

        # Art intermediate render checkpoint inspection against locked boards
        if art and _TICKET_RENDER_INSPECTED.search(line):
            if results.get("Render checkpoint") not in ("FAIL", "BLOCKED"):
                results["Render checkpoint"] = "PASS"

        tests = re.fullmatch(r"[= ]*((?:\d+ (?:passed|failed|errors?|skipped)[, ]*)+)in [\d.]+s[= ]*", line)
        if tests:
            results["pytest"] = "FAIL" if re.search(r"[1-9]\d* (?:failed|error)", tests[1]) else (
                "PASS" if re.search(r"[1-9]\d* passed", tests[1]) else "SKIP"
            )

    if has_sources_ok and has_layout_check_ok and "T-TOOL-08" in required and results.get("T-TOOL-08") != "FAIL":
        results["T-TOOL-08"] = "PASS"

    if any(k.startswith("Scoped ") for k in results):
        required.add("Full lint")
    missing = required - results.keys()
    failed = any(v in ("FAIL", "BLOCKED") for v in results.values())
    has_concrete_pass = any(
        v == "PASS" for k, v in results.items() if k not in {"Render checkpoint", "Check tally"}
    )
    blocking_skip = any(
        v == "SKIP" and (k in required or not (required and not missing and has_concrete_pass))
        for k, v in results.items()
    )
    partial = bool(missing) or blocking_skip or not has_concrete_pass
    status = "failed" if failed else ("unknown" if partial else "completed")
    parts = [f"{k}: {v}" for k, v in results.items()]
    if missing:
        parts.append("Unknown: " + ", ".join(sorted(missing)))
    elif status == "unknown":
        parts.append("Checks unknown")
    return status, " · ".join(parts), results.get("Render checkpoint", "Unknown" if art else "N/A")


def parse_ticket_substeps(
    orch_dir: Path,
    node: dict[str, Any],
) -> dict[str, Any]:
    """Extract live Context, Authoring, Verification, Shift-Left Gates, and Merge sub-steps for an ARCH-NNN ticket."""
    st = node["status"]
    runs = node.get("runs") or []
    git = node.get("git") or {}
    latest = runs[-1] if runs else {}
    current_id = (node.get("active_meta") or {}).get("run_id") or (node.get("live") or {}).get("run_id")
    stale = (current_id and latest.get("run_id") != current_id) or (st == "running" and latest.get("exit_code") is not None)
    log_text = "" if stale else _read_latest_run_log(orch_dir, runs)
    role_key = node.get("role_key") or ""
    terminal = st in ("completed", "merged", "failed")

    # 1. Context & Worktree
    has_brief = bool(node.get("brief_rel_path"))
    has_wt = bool(git.get("exists"))
    if has_brief or has_wt or runs:
        ctx_st = "completed"
        ctx_det = "Packet + WT" if (has_brief and has_wt) else ("Packet ready" if has_brief else "Worktree ready")
    else:
        ctx_st = "pending"
        ctx_det = "Queued"

    # 2. Authoring & Commits
    ahead = git.get("ahead_count")
    dirty = git.get("dirty_count")
    if ahead and st in ("completed", "merged"):
        auth_st = "completed"
        auth_det = f"{ahead} commit{'s' if ahead != 1 else ''}"
    elif st == "running":
        auth_st = "running"
        auth_det = f"{dirty} edited" if dirty else (f"{ahead} committed" if ahead else "Authoring...")
    elif st == "failed":
        auth_st = "failed"
        auth_det = " / ".join(detail for detail in (
            f"{dirty} dirty" if dirty else "", f"{ahead} commits" if ahead else "",
        ) if detail) or "Failed"
    elif st == "completed" and ahead is None:
        auth_st = "pending"
        auth_det = "Git history unknown"
    elif st in ("completed", "merged"):
        auth_st = "completed"
        auth_det = "Committed"
    else:
        auth_st = "pending"
        auth_det = "Not started"

    # 3. Focused Verification & Intermediate Render Checkpoints
    is_art_role = role_key in ("technical-artist", "character-artist", "designer")
    is_remediation = bool(_REMEDIATION_TICKET_RE.match(str(node.get("id") or "")))
    ver_st, ver_det, render_result = _ticket_verification(
        log_text,
        node.get("checks") or [],
        is_art_role and not is_remediation,
    )
    if not terminal and ver_st == "unknown":
        ver_st = "pending"
        if st == "running" and re.search(r"verify-all\.sh|unittest|pytest|lint_art\.py|render checkpoint|UnrealEditor-Cmd", log_text, re.I):
            ver_st = "running"

    # 4. Shift-Left Deterministic Quality Gates (CQ / RC / SP)
    gates_map, gate_runs = _extract_gate_results(log_text)
    gates_map = {k: g for k, g in gates_map.items() if k in {"CQ", "RC", "SP", "AQ"}}
    if gates_map:
        g_st = "completed" if all(g["decision"] == "PASS" for g in gates_map.values()) else "failed"
        parts: list[str] = []
        for k, g in gates_map.items():
            med = int((g.get("findings") or {}).get("medium", 0) or 0)
            if g["decision"] == "PASS" and med > 0:
                parts.append(f"{k}: PASS ({med} MED)")
            else:
                parts.append(f"{k}: {g['decision']}")
        g_det = " · ".join(parts)
    elif "run_gates.py" in log_text and st == "running":
        g_st = "running"
        g_det = "Running CQ/RC/SP..."
    elif terminal:
        g_st = "unknown"
        g_det = "Shift-left unknown"
    else:
        g_st = "pending"
        g_det = "CQ · RC · SP"

    if node.get("reverification") and st == "merged":
        ver_st = g_st = "completed"
        ver_det = g_det = f"Reverified PASS · {node['reverification']}"
        if is_art_role:
            render_result = "PASS"

    # 5. Audit & Merge to vX.Y.Z-impl
    has_report = bool(re.search(r"##\s*Completion\s+Report|Verification\s+Results", log_text, re.I))
    if st == "merged":
        m_st = "completed"
        m_det = "Merged"
    elif st == "completed" and (ahead is None or git.get("worktree_status") == "unknown" or git.get("merge_known") is False):
        m_st = "pending"
        m_det = "Git status unknown"
    elif st == "completed" and dirty:
        m_st = "pending"
        m_det = "Uncommitted changes"
    elif st == "completed":
        m_st = "running" if not has_report else "completed"
        m_det = "Ready to merge"
    elif st == "failed":
        m_st = "failed"
        m_det = "Audit blocked"
    else:
        m_st = "pending"
        m_det = "Pending merge"

    substeps = [
        {"id": "author", "label": "Authoring", "status": auth_st, "detail": auth_det},
        {"id": "verify", "label": "Verification", "status": ver_st, "detail": ver_det},
        {"id": "gates", "label": "Shift-Left Gates", "status": g_st, "detail": g_det},
        {"id": "merge", "label": "Audit & Merge", "status": m_st, "detail": m_det},
    ]
    metrics = [
        {"label": "Context Packet", "value": ctx_det},
        {"label": "Shift-Left Runs", "value": str(gate_runs) if gate_runs else "0"},
        {"label": "Render Checkpoint", "value": render_result},
        {"label": "Completion Report", "value": "Present" if has_report else "Pending"},
    ]
    return {
        "title": f"{node['id']} Gate & Verification Breakdown",
        "substeps": substeps,
        "gates": list(gates_map.values()),
        "metrics": metrics,
        "notes": [f"{s['label']}: {s['detail']}" for s in substeps if s["id"] in ("verify", "gates") and s["status"] in ("unknown", "failed")],
    }


_TICKET_ID_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_REMEDIATION_WAVE_RE = re.compile(r"^((?:REM\d+|QG-FIX|CR-FIX))-", re.IGNORECASE)


def _parse_ticket_id_list(raw: Any, exclude: str = "") -> list[str]:
    """Parse a comma/whitespace-separated ticket ID list into unique normalized IDs."""
    items: list[str] = []
    if isinstance(raw, (list, tuple, set)):
        tokens = [str(v or "").strip() for v in raw]
    elif isinstance(raw, str):
        tokens = [tok.strip("` \t\r\n") for tok in re.split(r"[,;\s]+", raw) if tok.strip()]
    else:
        tokens = []
    excl = str(exclude or "").strip()
    seen: set[str] = set()
    for tok in tokens:
        if not tok or tok == excl or tok in seen:
            continue
        if _TICKET_ID_TOKEN_RE.fullmatch(tok):
            seen.add(tok)
            items.append(tok)
    return items


def _filter_superseded_remediation_tickets(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    node_status_map: dict[str, str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Remove superseded dynamic remediation tickets from the active board while preserving history.

    A dynamic remediation ticket is considered superseded when it is not running/merged/completed and:
    1. Another ticket explicitly declares it via `Supersedes:` (dispatch header or active_meta.supersedes), OR
    2. It is a failed, non-live remediation ticket whose worktree is absent and a later merged remediation
       ticket in the same wave shares its (role_key, caused_by, downstream_owner, base_sha).
    """
    ticket_nodes = [n for n in nodes if n.get("kind") == "ticket" and n.get("id")]
    by_id = {str(n["id"]): n for n in ticket_nodes}

    explicit_replacers: dict[str, list[str]] = {}
    for n in ticket_nodes:
        rid = str(n["id"])
        # A failed/blocked replacer must not hide an earlier failed ticket (also prevents mutual cycles).
        if n.get("status") not in ("running", "merged", "completed"):
            continue
        declared: list[str] = []
        act = n.get("active_meta") or {}
        if isinstance(act, dict):
            declared.extend(_parse_ticket_id_list(act.get("supersedes"), exclude=rid))
        declared.extend(_parse_ticket_id_list(n.get("supersedes"), exclude=rid))
        for r in (n.get("runs") or []):
            if isinstance(r, dict):
                declared.extend(_parse_ticket_id_list(r.get("supersedes"), exclude=rid))
        for target_id in dict.fromkeys(declared):
            if target_id in by_id:
                explicit_replacers.setdefault(target_id, []).append(rid)

    def _latest_run_meta(node: dict[str, Any]) -> dict[str, Any]:
        runs = node.get("runs") or []
        last = runs[-1] if runs and isinstance(runs[-1], dict) else {}
        caused = str(last.get("caused_by") or node.get("attached_to") or node.get("parent_id") or "").strip()
        downstream = str(last.get("downstream_owner") or node.get("downstream_owner") or "").strip()
        base_sha = str(last.get("base_sha") or "").strip()
        dispatch_utc = str(last.get("dispatch_utc") or "").strip()
        completed_utc = str(last.get("completed_utc") or "").strip()
        return {
            "caused_by": caused,
            "downstream_owner": downstream,
            "base_sha": base_sha,
            "dispatch_utc": dispatch_utc,
            "completed_utc": completed_utc,
            "exit_code": last.get("exit_code"),
            "rel_path": str(last.get("rel_path") or ""),
        }

    superseded_map: dict[str, dict[str, Any]] = {}
    for n in ticket_nodes:
        tid = str(n["id"])
        if not _REMEDIATION_TICKET_RE.match(tid):
            continue
        if n.get("status") in ("running", "merged", "completed"):
            continue
        meta = _latest_run_meta(n)

        replacers = explicit_replacers.get(tid) or []
        reason = "explicit_supersedes" if replacers else ""

        if not replacers and n.get("status") == "failed" and not n.get("live"):
            git_info = n.get("git") or {}
            wt_absent = (git_info.get("worktree_status") == "absent") or not n.get("worktree")
            wave_m = _REMEDIATION_WAVE_RE.match(tid)
            role_key = str(n.get("role_key") or "").strip()
            if (
                wt_absent
                and wave_m
                and role_key
                and meta["caused_by"]
                and meta["downstream_owner"]
                and meta["base_sha"]
            ):
                wave_prefix = wave_m.group(1).upper() + "-"
                inferred: list[str] = []
                for cand in ticket_nodes:
                    cid = str(cand["id"])
                    if cid == tid or not cid.upper().startswith(wave_prefix):
                        continue
                    if cand.get("status") not in ("merged", "completed"):
                        continue
                    if str(cand.get("role_key") or "").strip() != role_key:
                        continue
                    cmeta = _latest_run_meta(cand)
                    if (
                        cmeta["caused_by"] == meta["caused_by"]
                        and cmeta["downstream_owner"] == meta["downstream_owner"]
                        and cmeta["base_sha"] == meta["base_sha"]
                        and (not meta["dispatch_utc"] or not cmeta["dispatch_utc"] or cmeta["dispatch_utc"] >= meta["dispatch_utc"])
                    ):
                        inferred.append(cid)
                if inferred:
                    replacers = inferred
                    reason = "inferred_split_merged"

        if replacers:
            superseded_map[tid] = {
                "id": tid,
                "superseded_by": replacers,
                "reason": reason,
                "status": str(n.get("status") or ""),
                "role_key": str(n.get("role_key") or ""),
                "caused_by": meta["caused_by"],
                "downstream_owner": meta["downstream_owner"],
                "exit_code": meta["exit_code"],
                "completed_utc": meta["completed_utc"] or meta["dispatch_utc"],
                "rel_path": meta["rel_path"],
            }

    if not superseded_map:
        return nodes, edges, []

    superseded_ids = set(superseded_map.keys())
    for sid in superseded_ids:
        node_status_map.pop(sid, None)
    filtered_nodes = [n for n in nodes if str(n.get("id") or "") not in superseded_ids]
    filtered_edges = [
        e for e in edges
        if str(e.get("from") or "") not in superseded_ids and str(e.get("to") or "") not in superseded_ids
    ]
    return filtered_nodes, filtered_edges, list(superseded_map.values())


def _apply_remediation_rollup(ticket_nodes: list[dict[str, Any]]) -> None:
    """Roll up attached remediation ticket outcomes onto merged parent tickets."""
    by_id = {n["id"]: n for n in ticket_nodes if n.get("id")}
    children_by_parent: dict[str, list[dict[str, Any]]] = {}
    for n in ticket_nodes:
        tid = str(n.get("id") or "")
        if not _REMEDIATION_TICKET_RE.match(tid):
            continue
        parent_id = str(n.get("attached_to") or n.get("caused_by") or n.get("parent_id") or "")
        if parent_id and parent_id != tid and parent_id in by_id:
            children_by_parent.setdefault(parent_id, []).append(n)

    def _child_cleanly_passed(ch: dict[str, Any]) -> bool:
        if ch.get("status") != "merged":
            return False
        csubs = {s.get("id"): s for s in (ch.get("substeps") or []) if isinstance(s, dict)}
        return (
            (csubs.get("verify") or {}).get("status") == "completed"
            and (csubs.get("gates") or {}).get("status") == "completed"
        )

    for parent_id, children in children_by_parent.items():
        parent = by_id[parent_id]
        if parent.get("status") != "merged":
            continue
        substeps = parent.get("substeps") or []
        by_step = {s.get("id"): s for s in substeps if isinstance(s, dict)}
        failed_steps = [
            by_step[k]
            for k in ("verify", "gates")
            if (by_step.get(k) or {}).get("status") == "failed"
        ]
        if not failed_steps:
            continue

        if all(_child_cleanly_passed(ch) for ch in children):
            child_ids = [str(ch["id"]) for ch in children]
            label = ", ".join(child_ids)
            for step in failed_steps:
                orig = str(step.get("detail") or "")
                step["status"] = "completed"
                step["detail"] = f"Remediated PASS · {label}" + (f" (was: {orig})" if orig else "")
            parent["remediated_by"] = child_ids
            sd = parent.get("stage_details")
            if isinstance(sd, dict):
                sd["substeps"] = substeps
                sd["notes"] = [
                    f"{s['label']}: {s['detail']}"
                    for s in substeps
                    if s.get("id") in ("verify", "gates") and s.get("status") in ("unknown", "failed")
                ]
        else:
            pending_desc = ", ".join(
                f"{ch['id']} ({ch.get('status') or 'pending'})"
                for ch in children
                if not _child_cleanly_passed(ch)
            )
            if pending_desc:
                tag = f"Remediating: {pending_desc}"
                for step in failed_steps:
                    det = str(step.get("detail") or "")
                    if tag not in det:
                        step["detail"] = f"{det} · {tag}" if det else tag
                sd = parent.get("stage_details")
                if isinstance(sd, dict):
                    sd["substeps"] = substeps
                    sd["notes"] = [
                        f"{s['label']}: {s['detail']}"
                        for s in substeps
                        if s.get("id") in ("verify", "gates") and s.get("status") in ("unknown", "failed")
                    ]


def parse_orchestrator_substeps(
    watchdog_health: dict[str, Any],
    ticket_nodes: list[dict[str, Any]],
    node_status_map: dict[str, str],
    orch_status: str,
) -> dict[str, Any]:
    """Build live phase breakdown for the Orchestrator stage."""
    done_states = {"completed", "merged"}
    wd_ok = bool(watchdog_health.get("healthy"))
    wd_st = "completed" if wd_ok else ("running" if orch_status == "running" else "pending")
    wd_signal = "degraded" if watchdog_health.get("degraded") else "healthy"
    wd_det = f"v{watchdog_health.get('version') or '5.1'} {wd_signal}" if wd_ok else str(watchdog_health.get("state") or "Offline")

    total_t = len(ticket_nodes)
    done_t = sum(1 for n in ticket_nodes if n["status"] in done_states)
    run_t = sum(1 for n in ticket_nodes if n["status"] == "running")
    fail_t = sum(1 for n in ticket_nodes if n["status"] == "failed")
    if total_t > 0 and done_t == total_t:
        dag_st = "completed"
        dag_det = f"{done_t}/{total_t} merged"
    elif run_t > 0:
        dag_st = "running"
        dag_det = f"{done_t}/{total_t} done · {run_t} live"
    elif fail_t > 0:
        dag_st = "failed"
        dag_det = f"{done_t}/{total_t} done · {fail_t} failed"
    else:
        dag_st = "pending"
        dag_det = f"0/{total_t} tickets" if total_t else "Awaiting tech spec"

    s1_ids = [sid for sid in ("STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART") if sid in node_status_map]
    if s1_ids:
        s1_states = [node_status_map[sid] for sid in s1_ids]
        if all(x in done_states for x in s1_states):
            s1_st, s1_det = "completed", "All PASS"
        elif any(x == "running" for x in s1_states):
            s1_st, s1_det = "running", "In progress"
        elif any(x == "failed" for x in s1_states):
            s1_st, s1_det = "failed", "Remediation needed"
        else:
            s1_st, s1_det = "pending", "Gates + Visual"
    else:
        s1_st, s1_det = "pending", "Gates + Visual"

    cr_raw = node_status_map.get("CODE-REVIEW", "pending")
    cr_st = "completed" if cr_raw in done_states else ("running" if cr_raw == "running" else ("failed" if cr_raw == "failed" else "pending"))
    cr_det = cr_raw.upper() if cr_raw != "pending" else "Single pass"

    rel_raw = node_status_map.get("RELEASE-LOCK", "pending")
    rel_st = "completed" if rel_raw in done_states else ("running" if rel_raw == "running" else ("failed" if rel_raw == "failed" else "pending"))
    rel_det = rel_raw.upper() if rel_raw != "pending" else "PR · Merge · Win64"

    substeps = [
        {"id": "watchdog", "label": "Watchdog v5.1", "status": wd_st, "detail": wd_det},
        {"id": "dag", "label": "Ticket DAG", "status": dag_st, "detail": dag_det},
        {"id": "stage1", "label": "Stage 1 Gates & Art", "status": s1_st, "detail": s1_det},
        {"id": "stage2", "label": "Stage 2 Code Review", "status": cr_st, "detail": cr_det},
        {"id": "stage3", "label": "Stage 3 Release", "status": rel_st, "detail": rel_det},
    ]
    return {
        "title": "Orchestrator Execution Breakdown",
        "substeps": substeps,
        "gates": [],
        "metrics": [
            {"label": "Watchdog", "value": wd_det},
            {"label": "Tickets Merged", "value": f"{done_t} / {total_t}"},
            {"label": "Active Workers", "value": str(run_t)},
            {"label": "Stage 3 Release", "value": rel_det},
        ],
        "notes": [],
    }


def parse_review_stage_substeps(
    project_dir: Path,
    orch_dir: Path,
    version: str,
    node: dict[str, Any],
    known_tags: set[str] | None = None,
) -> dict[str, Any]:
    """Extract live gate/review/release sub-steps for STAGE1-GATES, REVIEW-DESIGN, REVIEW-ART, CODE-REVIEW, RELEASE-LOCK."""
    sid = node["id"]
    st = node["status"]
    runs = node.get("runs") or []
    log_text = _read_latest_run_log(orch_dir, runs)
    gates_map, gate_runs = _extract_gate_results(log_text)
    notes: list[str] = []

    if sid == "STAGE1-GATES":
        substeps = []
        for code, lbl in (("CQ", "Code Quality"), ("RC", "Correctness"), ("SP", "Security & Privacy"), ("AQ", "Art Quality")):
            g = gates_map.get(code)
            if g:
                dec = g["decision"]
                gst = "completed" if dec == "PASS" else ("running" if st == "running" else "failed")
                f = g.get("findings")
                det = f"{dec} ({f['critical']}/{f['high']}/{f['medium']}/{f['low']})" if f else dec
            elif st == "running":
                gst, det = "running", "Scanning..."
            elif st == "completed":
                gst, det = "completed", "PASS"
            else:
                gst, det = "pending", "Pending"
            substeps.append({"id": f"gate-{code.lower()}", "label": lbl, "status": gst, "detail": det})
        return {
            "title": "Stage 1 Deterministic Quality Gates",
            "substeps": substeps,
            "gates": list(gates_map.values()),
            "metrics": [{"label": "Gate Checks Parsed", "value": str(gate_runs)}],
            "notes": notes,
        }

    if sid == "REVIEW-DESIGN":
        rev_cfg = (get_project_profile(project_dir).get("review_artifacts") or {})
        design_pat = str(rev_cfg.get("design_review_pattern") or "tests/playtest/{version}-visual-review.md")
        bl_pat = str(rev_cfg.get("baseline_dir_pattern") or "tests/playtest/baselines/{version}")
        review_doc = project_dir / design_pat.replace("{version}", version)
        try:
            doc_text = review_doc.read_text(encoding="utf-8", errors="replace") if review_doc.is_file() else ""
        except OSError:
            doc_text = ""
        pass_cnt = len(re.findall(r"\|\s*PASS\s*\|", doc_text, re.I))
        fail_cnt = len(re.findall(r"\|\s*FAIL\s*\|", doc_text, re.I))
        verdict_matches = re.findall(r"\b(?:Verdict|Overall)\s*[:*]+\s*(PASS|FAIL)\b", doc_text or log_text, re.I)
        latest_verdict = verdict_matches[-1].upper() if verdict_matches else ""
        post_rem_pass = latest_verdict == "PASS"
        explicit_fail = latest_verdict == "FAIL"
        baselines_dir = project_dir / bl_pat.replace("{version}", version)
        bl_count = len(list(baselines_dir.glob("*.png"))) if baselines_dir.is_dir() else 0

        s_ref = "completed" if (doc_text or st == "completed") else ("running" if st == "running" else "pending")
        if post_rem_pass or (doc_text and fail_cnt == 0 and not explicit_fail):
            s_doc = "completed"
        elif explicit_fail or fail_cnt > 0:
            s_doc = "failed"
        else:
            s_doc = "running" if st == "running" else "pending"
        if post_rem_pass and fail_cnt > 0:
            doc_det = f"PASS (post-remediation · {pass_cnt} PASS / {fail_cnt} initial FAIL)"
        elif pass_cnt or fail_cnt:
            doc_det = f"{pass_cnt} PASS · {fail_cnt} FAIL"
        elif explicit_fail:
            doc_det = "FAIL"
        else:
            doc_det = "Written" if doc_text else "visual-review.md"
        s_bl = "completed" if bl_count > 0 else "pending"
        bl_det = f"{bl_count} locked" if bl_count > 0 else "Awaiting remediation / lock"

        substeps = [
            {"id": "boards", "label": "Side-by-Side Boards", "status": s_ref, "detail": "Look-Dev vs PT-N"},
            {"id": "review-doc", "label": "Visual Review", "status": s_doc, "detail": doc_det},
            {"id": "baselines", "label": "Baseline Lock", "status": s_bl, "detail": bl_det},
        ]
        return {
            "title": "Designer Mode D Visual Review Breakdown",
            "substeps": substeps,
            "gates": [],
            "metrics": [
                {"label": "PT-N PASS / FAIL", "value": "PASS (post-remediation)" if (post_rem_pass and fail_cnt > 0) else (f"{pass_cnt} / {fail_cnt}" if (pass_cnt or fail_cnt) else (latest_verdict or "—"))},
                {"label": "Locked Baselines", "value": str(bl_count)},
                {"label": "Remediation Passes", "value": str(get_stage_remediation_passes("REVIEW-DESIGN"))},
            ],
            "notes": notes,
        }

    if sid == "REVIEW-ART":
        rev_cfg = (get_project_profile(project_dir).get("review_artifacts") or {})
        art_glob = str(rev_cfg.get("art_review_glob") or "tests/playtest/{version}-art-review*.md").replace("{version}", version)
        art_parent = (project_dir / art_glob).parent
        art_name_glob = Path(art_glob).name
        art_docs = sorted(art_parent.glob(art_name_glob)) if art_parent.is_dir() else []
        try:
            doc_text = art_docs[-1].read_text(encoding="utf-8", errors="replace") if art_docs else ""
        except OSError:
            doc_text = ""
        verdict_matches = re.findall(r"\b(?:Verdict|Overall)\s*[:*]+\s*(PASS|FAIL)\b", doc_text or log_text, re.I)
        verdict = verdict_matches[-1].upper() if verdict_matches else ""
        pass_cnt = len(re.findall(r"\|\s*PASS\s*\|", doc_text, re.I))
        fail_cnt = len(re.findall(r"\|\s*FAIL\s*\|", doc_text, re.I))
        art_failed = verdict == "FAIL" or (fail_cnt > 0 and verdict != "PASS")

        c_st = "completed" if (runs or doc_text or st == "completed") else "pending"
        l_st = "completed" if verdict == "PASS" else ("failed" if art_failed else ("running" if st == "running" else "pending"))
        if verdict == "PASS" and fail_cnt > 0:
            l_det = f"PASS (post-remediation · {pass_cnt} PASS / {fail_cnt} initial FAIL)"
        elif pass_cnt or fail_cnt:
            l_det = f"{pass_cnt} PASS · {fail_cnt} FAIL"
        else:
            l_det = verdict or "PROC-004 check"
        p_st = "completed" if (verdict == "PASS" or (st == "completed" and not art_failed)) else ("failed" if art_failed else "pending")

        substeps = [
            {"id": "cold", "label": "Cold Read-Only", "status": c_st, "detail": "plan mode (isolated)"},
            {"id": "likeness", "label": "Likeness & Framing", "status": l_st, "detail": l_det},
            {"id": "provenance", "label": "Provenance Gate", "status": p_st, "detail": verdict or "ART-RULE-003"},
        ]
        return {
            "title": "Cold Independent Art Reviewer (PROC-004)",
            "substeps": substeps,
            "gates": [],
            "metrics": [
                {"label": "Verdict", "value": verdict or ("FAIL" if art_failed else st.upper())},
                {"label": "Review Reports", "value": str(len(art_docs))},
                {"label": "Remediation Passes", "value": str(get_stage_remediation_passes("REVIEW-ART"))},
            ],
            "notes": notes,
        }

    if sid == "CODE-REVIEW":
        v_explicit = re.findall(r"(?:\bVerdict\s*[:*]+\s*|\*\*)(APPROVED|CHANGES\s+APPLIED|BLOCKED)\b", log_text, re.I)
        v_all = v_explicit or re.findall(r"\b(APPROVED|CHANGES\s+APPLIED|BLOCKED)\b", log_text, re.I)
        verdict = re.sub(r"\s+", " ", v_all[-1]).upper() if v_all else ""
        rem_m = re.search(r"Remaining\s+Findings[^:\n]*:\s*(\d+|None|0)", log_text, re.I)
        rem_txt = rem_m.group(1) if rem_m else "0"

        d_st = "completed" if st == "completed" else ("running" if st == "running" else ("failed" if st == "failed" else "pending"))
        if gates_map:
            all_pass = all(g["decision"] == "PASS" for g in gates_map.values())
            g_st = "completed" if all_pass else ("running" if st == "running" else "failed")
            g_det = " · ".join(f"{k}: {g['decision']}" for k, g in gates_map.items())
        elif st == "completed":
            g_st, g_det = "completed", "PASS"
        elif st == "running":
            g_st, g_det = "running", "Running CQ/RC/SP..."
        else:
            g_st, g_det = "pending", "CQ · RC · SP"

        v_st = (
            "failed"
            if (verdict == "BLOCKED" or st == "failed")
            else ("completed" if (verdict in ("APPROVED", "CHANGES APPLIED") or st == "completed") else "pending")
        )
        substeps = [
            {"id": "diff", "label": "Single-Pass Diff", "status": d_st, "detail": "Source/tools/tests"},
            {"id": "gates", "label": "Scoped Gates", "status": g_st, "detail": g_det},
            {"id": "verdict", "label": "Review Verdict", "status": v_st, "detail": verdict or "Pending"},
        ]
        return {
            "title": "Stage 2 Independent Code Review Breakdown",
            "substeps": substeps,
            "gates": list(gates_map.values()),
            "metrics": [
                {"label": "Verdict", "value": verdict or st.upper()},
                {"label": "Remaining Findings", "value": rem_txt},
            ],
            "notes": notes,
        }

    # RELEASE-LOCK (Stage 3 Automated PR, Merge, Win64 Shipping Build, Release & Cleanup)
    if known_tags is not None:
        has_tag = bool(version and version in known_tags)
    else:
        has_tag = bool(run_cmd(["git", "-C", str(project_dir), "tag", "-l", version], timeout=2.0).strip()) if (version and is_git_repo(project_dir)) else False
    s_done = st == "completed" or has_tag
    substeps = [
        {"id": "pr-merge", "label": "PR & Merge to main", "status": "completed" if s_done else ("running" if st == "running" else "pending"), "detail": "spec + impl -> main"},
        {"id": "win64", "label": "Win64 Shipping & T-TOOL-06", "status": "completed" if s_done else ("running" if st == "running" else "pending"), "detail": "BuildCookRun + Notices"},
        {"id": "release", "label": "GitHub Release & Cleanup", "status": "completed" if s_done else "pending", "detail": f"Tag {version}" if has_tag else "gh release + prune"},
    ]
    return {
        "title": "Stage 3 Release & Cleanup Breakdown",
        "substeps": substeps,
        "gates": [],
        "metrics": [{"label": "Release Tag", "value": version if has_tag else "Not tagged yet"}],
        "notes": notes,
    }


def parse_pm_substeps(
    orch_dir: Path,
    pm_runs: list[dict[str, Any]],
    pm_state: dict[str, Any],
    pm_status: str,
    matching_pr: dict[str, Any] | None,
    has_prod_spec_file: bool,
    cold_runs: list[dict[str, Any]] | None = None,
    cold_stage_running: bool = False,
) -> dict[str, Any]:
    """Extract live PR Detection, Cold Review, Quality Gates, and Architect Handoff telemetry for Product Manager."""
    log_text = _read_latest_run_log(orch_dir, pm_runs)
    cold_log_text = _read_latest_run_log(orch_dir, cold_runs or [])
    combined_cold_log = f"{cold_log_text}\n{log_text}" if cold_log_text else log_text

    skipped_tech_debt = bool(pm_state.get("skipped_tech_debt"))
    if skipped_tech_debt:
        pr_detail = f"PR #{matching_pr['number']} ({matching_pr['branch']})" if matching_pr else "Technical-debt spec PR"
        handoff_note = str(
            pm_state.get("handoff_note")
            or "Technical-debt PR (technical-spec only) — auto-handed off to Software Architect."
        )
        return {
            "title": "Product Manager Breakdown",
            "substeps": [
                {"id": "pr-detect", "label": "Detect & Grab PR", "status": "completed", "detail": pr_detail},
                {"id": "cold-review", "label": "Cold Review", "status": "completed", "detail": "Skipped (tech-debt PR)"},
                {"id": "gates", "label": "Quality Gates", "status": "completed", "detail": "Skipped (tech-debt PR)"},
                {"id": "handoff", "label": "Architect Handoff", "status": "completed", "detail": "Auto-handed off to SA"},
            ],
            "gates": [],
            "gate_runs": 0,
            "cold_review": {
                "status": "completed",
                "passes": 0,
                "verdict": "SKIPPED",
                "findings": 0,
                "summary": "Technical-debt PR (technical-spec only)",
            },
            "handoff": {
                "status": "completed",
                "pushed": False,
                "handoff_note": handoff_note,
            },
            "metrics": [
                {"label": "Cold Independent Review", "value": "SKIPPED (tech-debt PR)"},
                {"label": "Quality Gate Runs", "value": "0 (skipped)"},
                {"label": "Architect Handoff", "value": "Auto-handed off to SA"},
            ],
        }

    # 1. Detect & Grab Latest Spec PR
    if matching_pr:
        pr_det_status = "completed"
        pr_det_detail = f"PR #{matching_pr['number']} ({matching_pr['branch']})"
    elif has_prod_spec_file or pm_runs or pm_status == "completed":
        pr_det_status = "completed"
        pr_det_detail = "Product spec detected"
    elif pm_status == "running":
        pr_det_status = "running"
        pr_det_detail = "Fetching spec PR..."
    else:
        pr_det_status = "pending"
        pr_det_detail = "Awaiting vX.Y.Z-spec PR"

    # 2. Cold Independent Sub-Agent Review (Read-Only) -> Parent PM Triage & Valid-Only Implementation
    cold_passes = 0
    cold_findings: int | None = None
    cold_accepted: int | None = None
    cold_rejected: int | None = None
    cold_summary = ""
    cold_verdict = ""
    for cm in PM_STEP_COLD_RE.finditer(combined_cold_log):
        cold_passes = max(cold_passes, int(cm.group(1)))
        cold_verdict = cm.group(2).upper()
        if cm.group(3) is not None:
            cold_findings = int(cm.group(3))
        if cm.group(4) is not None:
            cold_accepted = int(cm.group(4))
        if cm.group(5) is not None:
            cold_rejected = int(cm.group(5))
        if cm.group(6):
            cold_summary = cm.group(6).strip()[:220]

    raw_cold_mentions = bool(
        re.search(r"(?:readOnly\s*[:=]\s*true|cold\s+(?:sub-?agent|independent)\s+review|PM-COLD-REVIEW|subagent)", combined_cold_log, re.I)
    )
    if cold_stage_running:
        cold_status = "running"
        cold_detail = "Read-only cold reviewer analyzing spec..."
        cold_passes = max(cold_passes, 1)
    elif cold_verdict:
        if cold_verdict in ("PASS", "RESOLVED", "TRIAGED", "APPROVED", "CLEAN") or pm_status == "completed":
            cold_status = "completed"
        elif pm_status == "running":
            cold_status = "running"
        else:
            cold_status = "failed"
        if cold_verdict == "FINDINGS" and pm_status == "running":
            cold_detail = (
                f"Pass {cold_passes} · PM triaging {cold_findings} findings..."
                if cold_findings is not None
                else f"Pass {cold_passes} · PM triaging findings..."
            )
        elif cold_accepted is not None and cold_rejected is not None:
            tot = cold_findings if cold_findings is not None else (cold_accepted + cold_rejected)
            cold_detail = f"Pass {cold_passes} · {cold_verdict} ({cold_accepted}/{tot} valid, {cold_rejected} rejected)"
        else:
            f_txt = f" ({cold_findings} findings)" if cold_findings is not None else ""
            cold_detail = f"Pass {cold_passes} · {cold_verdict}{f_txt}"
    elif raw_cold_mentions:
        cold_status = "running" if pm_status == "running" else ("completed" if pm_status == "completed" else "failed")
        cold_detail = "Cold review active..." if pm_status == "running" else ("Completed" if pm_status == "completed" else "Interrupted")
        cold_passes = max(cold_passes, 1)
    elif pm_status == "completed":
        cold_status = "completed"
        cold_detail = "Triaged"
    else:
        cold_status = "pending"
        cold_detail = "Read-only review → PM triage"

    # 3. Deterministic Quality Gates (product-spec + art-inventory) + Resolve Findings
    gates_map, gate_runs = _extract_gate_results(log_text)
    for gm in PM_STEP_GATES_RE.finditer(log_text):
        gates_map.setdefault("PS", {"key": "PS", "name": "Product Spec", "decision": gm.group(1).upper(), "findings": None})
        gates_map["PS"]["decision"] = gm.group(1).upper()
        gates_map.setdefault("AI", {"key": "AI", "name": "Art Inventory", "decision": gm.group(2).upper(), "findings": None})
        gates_map["AI"]["decision"] = gm.group(2).upper()
        gate_runs = max(gate_runs, 1)

    handoff_note = str(pm_state.get("handoff_note") or "")
    if not gates_map and "quality gates PASS" in handoff_note:
        gates_map["PS"] = {"key": "PS", "name": "Product Spec", "decision": "PASS", "findings": None}
        gates_map["AI"] = {"key": "AI", "name": "Art Inventory", "decision": "PASS", "findings": None}
        gate_runs = 1

    if gates_map:
        all_pass = all(g["decision"] == "PASS" for g in gates_map.values())
        any_fail = any(g["decision"] in ("FAIL", "BLOCKED") for g in gates_map.values())
        gates_status = "completed" if all_pass else ("running" if (pm_status == "running" and any_fail) else "failed")
        gates_detail = " · ".join(f"{k}: {g['decision']}" for k, g in gates_map.items())
    elif "run_gates.py" in log_text and pm_status == "running":
        gates_status = "running"
        gates_detail = "Running quality gates..."
    elif pm_status == "completed":
        gates_status = "completed"
        gates_detail = "Verified"
    else:
        gates_status = "pending"
        gates_detail = "Product Spec & Art Inventory"

    # 4. Push & Handoff to Software Architect
    hm = list(PM_STEP_HANDOFF_RE.finditer(log_text))
    pushed = bool(hm and hm[-1].group(1).lower() in ("yes", "true", "1")) or ("git push" in log_text and pm_status == "completed")
    if pushed or pm_status == "completed":
        handoff_status = "completed"
        handoff_detail = "Pushed · Ready for Architect" if pushed else "Ready for Architect"
    elif pm_status == "running" and cold_status == "completed" and gates_status == "completed":
        handoff_status = "running"
        handoff_detail = "Pushing & handing off..."
    elif pm_status == "failed":
        handoff_status = "failed"
        handoff_detail = "Handoff blocked"
    else:
        handoff_status = "pending"
        handoff_detail = "Handoff to Software Architect"

    substeps = [
        {"id": "pr-detect", "label": "Detect & Grab PR", "status": pr_det_status, "detail": pr_det_detail},
        {"id": "cold-review", "label": "Cold Review", "status": cold_status, "detail": cold_detail},
        {"id": "gates", "label": "Quality Gates", "status": gates_status, "detail": gates_detail},
        {"id": "handoff", "label": "Architect Handoff", "status": handoff_status, "detail": handoff_detail},
    ]
    cr_label = cold_verdict or ("COMPLETED" if cold_status == "completed" else cold_status.upper())
    triage_suffix = ""
    if cold_accepted is not None and cold_rejected is not None:
        triage_suffix = f" ({cold_accepted} accepted, {cold_rejected} rejected)"
    metrics = [
        {
            "label": "Cold Independent Review",
            "value": f"{cr_label}{f' (Pass {cold_passes})' if cold_passes else ''}{f' · {cold_findings} findings' if cold_findings is not None else ''}{triage_suffix}",
        },
        {
            "label": "Spec PR",
            "value": f"#{matching_pr['number']} ({matching_pr['branch']})" if matching_pr else "Awaiting PR",
        },
    ]
    return {
        "title": "Product Manager Verification Breakdown",
        "substeps": substeps,
        "gates": list(gates_map.values()),
        "gate_runs": gate_runs,
        "metrics": metrics,
        "cold_review": {
            "status": cold_status,
            "passes": cold_passes,
            "verdict": cold_verdict or ("COMPLETED" if cold_status == "completed" else ""),
            "findings": cold_findings,
            "accepted": cold_accepted,
            "rejected": cold_rejected,
            "summary": cold_summary,
        },
        "handoff_note": handoff_note,
    }


def parse_architect_substeps(
    orch_dir: Path,
    arch_runs: list[dict[str, Any]],
    arch_state: dict[str, Any],
    arch_status: str,
    spec_text: str,
    spec_tickets: list[dict[str, Any]],
    cold_runs: list[dict[str, Any]] | None = None,
    cold_stage_running: bool = False,
) -> dict[str, Any]:
    """Extract live Draft, Quality Gates, Cold Review, and Approve/Push telemetry for Software Architect."""
    log_text = _read_latest_run_log(orch_dir, arch_runs)
    cold_log_text = _read_latest_run_log(orch_dir, cold_runs or [])
    combined_cold_log = f"{cold_log_text}\n{log_text}" if cold_log_text else log_text

    # 1. Draft Technical Spec
    has_spec = bool(spec_text and spec_text.strip())
    ticket_cnt = len(spec_tickets)
    if has_spec:
        draft_status = "completed"
        draft_detail = f"{ticket_cnt} ticket{'s' if ticket_cnt != 1 else ''}" if ticket_cnt else "Spec written"
    elif arch_status == "running":
        draft_status = "running"
        draft_detail = "Drafting spec..."
    elif arch_status == "failed":
        draft_status = "failed"
        draft_detail = "No spec produced"
    else:
        draft_status = "pending"
        draft_detail = "Pending"

    # 2. Deterministic Quality Gates (requirements-architecture + security-privacy)
    gates_map, gate_runs = _extract_gate_results(log_text)

    for gm in ARCH_STEP_GATES_RE.finditer(log_text):
        gates_map.setdefault("RA", {"key": "RA", "name": "Requirements & Architecture", "decision": gm.group(1).upper(), "findings": None})
        gates_map["RA"]["decision"] = gm.group(1).upper()
        gates_map.setdefault("SP", {"key": "SP", "name": "Security & Privacy", "decision": gm.group(2).upper(), "findings": None})
        gates_map["SP"]["decision"] = gm.group(2).upper()
        gate_runs = max(gate_runs, 1)

    handoff_note = str(arch_state.get("handoff_note") or "")
    if not gates_map and "quality gates PASS" in handoff_note:
        gates_map["RA"] = {"key": "RA", "name": "Requirements & Architecture", "decision": "PASS", "findings": None}
        gates_map["SP"] = {"key": "SP", "name": "Security & Privacy", "decision": "PASS", "findings": None}
        gate_runs = 1

    if gates_map:
        all_pass = all(g["decision"] == "PASS" for g in gates_map.values())
        any_fail = any(g["decision"] in ("FAIL", "BLOCKED") for g in gates_map.values())
        gates_status = "completed" if all_pass else ("running" if (arch_status == "running" and any_fail) else "failed")
        gates_detail = " · ".join(f"{k}: {g['decision']}" for k, g in gates_map.items())
    elif "run_gates.py" in log_text and arch_status == "running":
        gates_status = "running"
        gates_detail = "Running gates..."
    elif arch_status == "completed" and has_spec:
        gates_status = "completed"
        gates_detail = "Verified"
    else:
        gates_status = "pending"
        gates_detail = "RA & SP gates"

    # 3. Cold Independent Sub-Agent Review (Read-Only) -> Parent Software Architect Triage & Valid-Only Implementation
    cold_passes = 0
    cold_findings: int | None = None
    cold_accepted: int | None = None
    cold_rejected: int | None = None
    cold_summary = ""
    cold_verdict = ""
    for cm in ARCH_STEP_COLD_RE.finditer(combined_cold_log):
        cold_passes = max(cold_passes, int(cm.group(1)))
        cold_verdict = cm.group(2).upper()
        if cm.group(3) is not None:
            cold_findings = int(cm.group(3))
        if cm.group(4) is not None:
            cold_accepted = int(cm.group(4))
        if cm.group(5) is not None:
            cold_rejected = int(cm.group(5))
        if cm.group(6):
            cold_summary = cm.group(6).strip()[:220]

    raw_cold_mentions = bool(
        re.search(r"(?:readOnly\s*[:=]\s*true|cold\s+(?:sub-?agent|independent)\s+review|ARCHITECT-COLD-REVIEW|subagent)", combined_cold_log, re.I)
    )
    if cold_stage_running:
        cold_status = "running"
        cold_detail = "Read-only cold reviewer analyzing tech spec..."
        cold_passes = max(cold_passes, 1)
    elif cold_verdict:
        if cold_verdict in ("PASS", "RESOLVED", "TRIAGED", "APPROVED", "CLEAN") or arch_status == "completed":
            cold_status = "completed"
        elif arch_status == "running":
            cold_status = "running"
        else:
            cold_status = "failed"
        if cold_verdict == "FINDINGS" and arch_status == "running":
            cold_detail = (
                f"Pass {cold_passes} · Architect triaging {cold_findings} findings..."
                if cold_findings is not None
                else f"Pass {cold_passes} · Architect triaging findings..."
            )
        elif cold_accepted is not None and cold_rejected is not None:
            tot = cold_findings if cold_findings is not None else (cold_accepted + cold_rejected)
            cold_detail = f"Pass {cold_passes} · {cold_verdict} ({cold_accepted}/{tot} valid, {cold_rejected} rejected)"
        else:
            f_txt = f" ({cold_findings} findings)" if cold_findings is not None else ""
            cold_detail = f"Pass {cold_passes} · {cold_verdict}{f_txt}"
    elif raw_cold_mentions:
        if arch_status == "running":
            cold_status = "running"
            cold_detail = "Cold review active..."
        elif arch_status == "completed":
            cold_status = "completed"
            cold_detail = "Completed"
        else:
            cold_status = "failed"
            cold_detail = "Interrupted"
        cold_passes = max(cold_passes, 1)
    elif arch_status == "completed" and has_spec:
        cold_status = "completed"
        cold_detail = "Triaged"
    else:
        cold_status = "pending"
        cold_detail = "Read-only review → Architect triage"

    # 4. Push & Direct Handoff (no separate technical-spec approval step required)
    app_m = list(ARCH_STEP_APPROVED_RE.finditer(log_text))
    delegated_count = 0
    if app_m:
        last_a = app_m[-1]
        if last_a.group(2):
            delegated_count = int(last_a.group(2))
    if delegated_count == 0 and spec_text:
        delegated_count = len(re.findall(r"Delegated\s+Architect\s+Decision", spec_text, re.I))

    pushed = bool(app_m and app_m[-1].group(1).lower() in ("yes", "true", "1")) or ("git push" in log_text and arch_status == "completed")
    if pushed or (arch_status == "completed" and has_spec):
        handoff_status = "completed"
        handoff_detail = "Pushed · Ready for Orch" if pushed else "Ready for Orchestrator"
    elif arch_status == "running" and gates_status == "completed" and cold_status == "completed":
        handoff_status = "running"
        handoff_detail = "Pushing & handing off..."
    elif arch_status == "failed":
        handoff_status = "failed"
        handoff_detail = "Handoff blocked"
    else:
        handoff_status = "pending"
        handoff_detail = "Auto-handoff after review"

    substeps = [
        {"id": "draft", "label": "Draft Spec", "status": draft_status, "detail": draft_detail},
        {"id": "gates", "label": "Quality Gates", "status": gates_status, "detail": gates_detail},
        {"id": "cold-review", "label": "Cold Review", "status": cold_status, "detail": cold_detail},
        {"id": "handoff", "label": "Push & Handoff", "status": handoff_status, "detail": handoff_detail},
    ]

    return {
        "substeps": substeps,
        "gates": list(gates_map.values()),
        "gate_runs": gate_runs,
        "cold_review": {
            "status": cold_status,
            "passes": cold_passes,
            "verdict": cold_verdict or ("COMPLETED" if cold_status == "completed" else ""),
            "findings": cold_findings,
            "accepted": cold_accepted,
            "rejected": cold_rejected,
            "summary": cold_summary,
        },
        "approval": {
            "status": handoff_status,
            "pushed": pushed,
            "delegated_decisions": delegated_count,
            "handoff_note": handoff_note,
        },
    }


def match_post_impl_stage(ticket_id: str, version: str) -> str | None:
    """Map real orchestrator post-impl run IDs (e.g. CODE-REVIEW-v0.2.0) to canonical milestone nodes."""
    up = ticket_id.upper()
    v_up = version.upper()
    if up in ("STAGE1-GATES", "QUALITY-GATES", f"QUALITY-GATES-{v_up}", f"STAGE1-GATES-{v_up}"):
        return "STAGE1-GATES"
    if up in ("REVIEW-DESIGN", "DESIGN-REVIEW", f"DESIGN-REVIEW-{v_up}", f"REVIEW-DESIGN-{v_up}"):
        return "REVIEW-DESIGN"
    if up in ("REVIEW-ART", "ART-REVIEW", f"ART-REVIEW-{v_up}", f"REVIEW-ART-{v_up}"):
        return "REVIEW-ART"
    if up in ("CODE-REVIEW", f"CODE-REVIEW-{v_up}"):
        return "CODE-REVIEW"
    if up in ("RELEASE-LOCK", "RELEASE-GATE", f"RELEASE-LOCK-{v_up}", f"RELEASE-GATE-{v_up}"):
        return "RELEASE-LOCK"
    return None


_REM_ROLE_TOKENS: dict[str, str] = {
    "IMP": "implementer",
    "IMPLEMENTER": "implementer",
    "TA": "technical-artist",
    "TECH-ART": "technical-artist",
    "TECHART": "technical-artist",
    "TECHNICAL-ARTIST": "technical-artist",
    "CA": "character-artist",
    "CHAR-ART": "character-artist",
    "CHARART": "character-artist",
    "CHARACTER-ARTIST": "character-artist",
    "DES": "designer",
    "DESIGNER": "designer",
}


def _owns_patterns_overlap(a: str, b: str) -> bool:
    """Return True when two normalized owns/path patterns overlap (exact, prefix, or glob)."""
    pa = a.strip().strip("`'\"").replace("\\", "/").rstrip("/")
    pb = b.strip().strip("`'\"").replace("\\", "/").rstrip("/")
    if not pa or not pb:
        return False
    if pa == pb:
        return True
    if pa.startswith(pb + "/") or pb.startswith(pa + "/"):
        return True
    if any(ch in pa for ch in "*?[") and fnmatch.fnmatchcase(pb, pa):
        return True
    if any(ch in pb for ch in "*?[") and fnmatch.fnmatchcase(pa, pb):
        return True
    pa_base = re.split(r"[*?\[]", pa, maxsplit=1)[0].rstrip("/")
    pb_base = re.split(r"[*?\[]", pb, maxsplit=1)[0].rstrip("/")
    if pa_base and pb_base and (pa_base == pb_base or pa_base.startswith(pb_base + "/") or pb_base.startswith(pa_base + "/")):
        return True
    return False


def _extract_prompt_focus_text(prompt_text: str) -> str:
    """Prioritize task-specific metadata & orchestrator instructions over role boilerplate."""
    parts: list[str] = []
    for marker in ("ADDITIONAL ORCHESTRATOR INSTRUCTIONS:", "ASSIGNMENT METADATA:"):
        idx = prompt_text.find(marker)
        if idx != -1:
            parts.append(prompt_text[idx:idx + 12288])
    if parts:
        return "\n".join(parts)
    return prompt_text[:16384]


def _remediation_prompt(orch_dir: Path, version: str, tid: str, run: dict[str, Any], *, exact: bool = False) -> str:
    if not version or not re.fullmatch(r"[A-Za-z0-9._-]+", tid):
        return ""
    pdir = orch_dir / version / "prompts"
    run_id = str(run.get("run_id") or "")
    files = sorted(pdir.glob(f"{tid}-*.prompt.txt"), reverse=True)
    if not files:
        return ""
    path = next((p for p in files if p.name == f"{run_id}.prompt.txt"), None)
    if not path and exact:
        return ""
    return _extract_prompt_focus_text(safe_read_head(path or files[0], max_bytes=65536)[0])


def _remediation_lineage(tid: str, act: dict[str, Any], runs: list[dict[str, Any]], prompt: str) -> dict[str, str]:
    """Keep the immediate cause distinct from the DAG column and handoff recipient."""
    def field(*keys: str) -> str:
        for source in (act, *reversed(runs)):
            for key in keys:
                value = str(source.get(key) or "").strip()
                if value != tid and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value):
                    return value
        return ""

    parent = field("parent_id", "parent_ticket", "caused_by", "upstream_ticket", "attached_to")
    downstream = field("downstream_owner", "downstream_ticket")
    ticket = r"\b([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+)\b"
    if not downstream:
        match = re.search(r"(?i:\b(?:downstream|hand[ -]?off to|owned by)\b)[^\n]{0,40}?" + ticket, prompt)
        if match:
            downstream = match[1]
    if not parent:
        match = re.search(r"(?i:\b(?:upstream|parent|caused by|after merged|with merged)\b)[^\n]{0,32}?" + ticket, prompt)
        if match and match[1] not in (tid, downstream):
            parent = match[1]
        else:
            refs = set(re.findall(r"\b(?:REM\d*|QG-FIX|CR-FIX)(?:-[A-Z0-9]+)+\b", prompt)) - {tid, downstream}
            if len(refs) == 1:
                parent = refs.pop()
    return {"parent_id": parent, "downstream_owner": downstream}


def _infer_remediation_parent(
    tid: str,
    act: dict[str, Any],
    runs: list[dict[str, Any]],
    spec_tickets: list[dict[str, Any]],
    ticket_group_map: dict[str, dict[str, Any]],
    available_stage_ids: set[str],
    orch_dir: Path,
    version: str,
    extra_parent_map: dict[str, str] | None = None,
    lineage: dict[str, str] | None = None,
) -> str:
    """Infer the causing ticket or pipeline stage ID for an error/blocker/remediation task."""
    spec_ids = [t["id"] for t in spec_tickets]
    spec_id_set = set(spec_ids)
    valid_parents = spec_id_set | available_stage_ids
    extra_parents = extra_parent_map or {}

    def _resolve_candidate(raw_val: str) -> str:
        val = raw_val.strip()
        if not val or val == tid:
            return ""
        if val in valid_parents:
            return val
        if val in extra_parents and extra_parents[val] in valid_parents:
            return extra_parents[val]
        return ""

    # 1. An explicit upstream beats incidental mentions of a later integration owner.
    last_run = runs[-1] if runs else {}
    prompt = _remediation_prompt(orch_dir, version, tid, last_run)
    links = _remediation_lineage(tid, act, runs, prompt)
    if not links["downstream_owner"] and runs:
        report = _read_latest_run_log(orch_dir, runs)
        recipient = re.search(r"(?im)^\s*\*{0,2}`?((?:ARCH|TASK)-\d+)`?\s*(?:[/—:-]\s*LINT-ART-|[—:-]\s*(?:regenerate|resolve|rerun))", report)
        if recipient:
            links["downstream_owner"] = recipient[1].upper()
    if lineage is not None:
        lineage.update(links)
    if links["parent_id"]:
        resolved_parent = _resolve_candidate(links["parent_id"])
        if resolved_parent:
            return resolved_parent
        # Only fall back to ORCHESTRATOR immediately if parent_id explicitly came from a structured header;
        # otherwise allow steps 2-6 to recover from prose tokens like LINT-ART-05 or T-CORE-01.
        explicit_hdr = bool(
            (act.get("caused_by") or act.get("parent_id") or act.get("parent_ticket") or act.get("attached_to"))
            or any(r.get("caused_by") for r in runs if isinstance(r, dict))
        )
        if explicit_hdr and "ORCHESTRATOR" in available_stage_ids:
            return "ORCHESTRATOR"
    if links["downstream_owner"]:
        spec_tickets = [t for t in spec_tickets if t["id"] != links["downstream_owner"]]
        spec_ids = [t["id"] for t in spec_tickets]

    up = tid.upper()

    # 2. Direct spec ticket ID embedded in tid (e.g., ARCH-004-FIX, QG-FIX-ARCH-004, REM-ARCH-004)
    for sid in sorted(spec_ids, key=len, reverse=True):
        if re.search(rf"(?<![A-Z0-9]){re.escape(sid.upper())}(?![A-Z0-9])", up):
            return sid

    # 3. Group + role hint in tid (e.g., QG-FIX-IMP-G2, REM-TA-G3)
    grp_m = re.search(r"(?:^|[-_])G(\d+)(?:$|[-_])", up)
    if grp_m:
        grp_num = int(grp_m.group(1))
        grp_label_re = re.compile(rf"\bgroup\s*{grp_num}\b", re.I)
        grp_candidates = [
            t
            for t in spec_tickets
            if grp_label_re.search(str((ticket_group_map.get(t["id"]) or {}).get("name") or ""))
            or int((ticket_group_map.get(t["id"]) or {}).get("index") or -1) == grp_num
        ]
        if grp_candidates:
            role_hint = ""
            for tok, rkey in _REM_ROLE_TOKENS.items():
                if re.search(rf"(?<![A-Z0-9]){re.escape(tok)}(?![A-Z0-9])", up):
                    role_hint = rkey
                    break
            if not role_hint:
                raw_role = str(act.get("role") or (runs[-1].get("role") if runs else "") or "").strip().lower()
                role_hint = PIPELINE_ROLE_ALIASES.get(raw_role, raw_role)
            if role_hint:
                role_matches = [
                    t
                    for t in grp_candidates
                    if (
                        t.get("role_key")
                        or PIPELINE_ROLE_ALIASES.get(str(t.get("owner") or "").strip().lower(), "")
                    )
                    == role_hint
                ]
                if role_matches:
                    return role_matches[0]["id"]
            if len(grp_candidates) == 1:
                return grp_candidates[0]["id"]

    # 4. Prompt / log / brief text inspection (task-focused prompt sections + full prompt up to 64 KiB)
    task_texts: list[str] = [prompt] if prompt else []
    brief_texts: list[str] = []
    if last_run.get("rel_path"):
        lp = orch_dir / str(last_run["rel_path"])
        if lp.is_file():
            try:
                task_texts.append(lp.read_text(encoding="utf-8", errors="replace")[:8192])
            except OSError:
                pass
    if version:
        bpath = orch_dir / version / "briefs" / f"{tid}.md"
        if bpath.is_file():
            try:
                brief_texts.append(bpath.read_text(encoding="utf-8", errors="replace")[:4096])
            except OSError:
                pass

    if spec_ids:
        combined_probe = "\n".join(task_texts + brief_texts)
        if combined_probe:
            kw_m = re.search(
                r"(?:fix(?:es|ing)?|remediat\w*|block(?:er|ed|ing)?|caused\s+by|failed|from\s+ticket|parent|sync\w*)\b[^\n]{0,80}?\b("
                + "|".join(re.escape(sid) for sid in sorted(spec_ids, key=len, reverse=True))
                + r")\b",
                combined_probe,
                re.I,
            )
            if kw_m:
                matched_up = kw_m.group(1).upper()
                for sid in spec_ids:
                    if sid.upper() == matched_up:
                        return sid
            for corpus in ("\n".join(task_texts), combined_probe):
                if not corpus:
                    continue
                mentioned: list[str] = []
                for sid in spec_ids:
                    if re.search(rf"(?<![A-Z0-9]){re.escape(sid)}(?![A-Z0-9])", corpus, re.I):
                        mentioned.append(sid)
                if len(mentioned) == 1:
                    return mentioned[0]

    # 4b. Chained remediation reference (e.g., REM0-TA-SYNC referencing REM0-IMP-LAYOUT)
    if extra_parents and task_texts:
        task_blob = "\n".join(task_texts)
        for other_id in sorted(extra_parents.keys(), key=len, reverse=True):
            if other_id == tid:
                continue
            parent_val = extra_parents[other_id]
            if parent_val in valid_parents and re.search(
                rf"(?<![A-Z0-9]){re.escape(other_id)}(?![A-Z0-9])", task_blob, re.I
            ):
                return parent_val

    # 5. Owns path overlap scoring (exact, prefix, or glob; unique strict winner, role tie-break)
    rem_owns = [p.strip().rstrip("/") for p in (act.get("owns") or []) if isinstance(p, str) and p.strip()]
    if rem_owns:
        raw_role = str(act.get("role") or (runs[-1].get("role") if runs else "") or "").strip().lower()
        rem_role = PIPELINE_ROLE_ALIASES.get(raw_role, raw_role)
        scored: list[tuple[int, int, str]] = []
        for t in spec_tickets:
            t_owns = [p.strip().rstrip("/") for p in (t.get("owns") or []) if isinstance(p, str) and p.strip()]
            if not t_owns:
                continue
            overlap_cnt = sum(1 for rp in rem_owns if any(_owns_patterns_overlap(rp, tp) for tp in t_owns))
            if overlap_cnt > 0:
                t_role = t.get("role_key") or PIPELINE_ROLE_ALIASES.get(str(t.get("owner") or "").strip().lower(), "")
                role_match = 1 if (rem_role and t_role == rem_role) else 0
                scored.append((overlap_cnt, role_match, t["id"]))
        if scored:
            scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
            best_cnt, best_role, best_id = scored[0]
            if len(scored) == 1 or scored[1][0] < best_cnt or (scored[1][0] == best_cnt and scored[1][1] < best_role):
                return best_id

    # 6. Stage-level remediation prefixes
    if up.startswith(("CR-FIX", "CODE-REVIEW-FIX", "REM-CR")) and "CODE-REVIEW" in available_stage_ids:
        return "CODE-REVIEW"
    if up.startswith(("ART-REM", "ART-FIX", "VISUAL-REM", "VISUAL-FIX", "REM1-", "REM-", "REM_")):
        if "REVIEW-ART" in available_stage_ids:
            return "REVIEW-ART"
        if "REVIEW-DESIGN" in available_stage_ids:
            return "REVIEW-DESIGN"
    if up.startswith(("QG-FIX", "QG-", "GATE-FIX")) and "STAGE1-GATES" in available_stage_ids:
        return "STAGE1-GATES"
    if up.startswith(("REM0-", "REM0_")) and "ORCHESTRATOR" in available_stage_ids:
        return "ORCHESTRATOR"

    return ""


def _run_order(run: dict[str, Any]) -> tuple[float, float]:
    # Copying or appending to an old log must not supersede a newer attempt.
    modified = run["mtime"]
    started = parse_iso_utc(run.get("dispatch_utc"))
    if not started:
        match = re.search(r"-(\d{8}-\d{6})\.log$", run["rel_path"])
        if match:
            try:
                dt = datetime.datetime.strptime(match[1], "%Y%m%d-%H%M%S")
                started = dt.replace(tzinfo=datetime.timezone.utc).timestamp()
            except ValueError:
                pass
    return (started or parse_iso_utc(run.get("completed_utc")) or modified, modified)


def _reverified_merge(directory: Path, receipts: Any, tid: str, run: dict[str, Any], tip: str) -> str:
    """An external recheck is valid only for this exact dispatch and merged side tip."""
    item = receipts.get(tid) if isinstance(receipts, dict) else None
    if not isinstance(item, dict) or not tip or not run.get("run_id"):
        return ""
    if item.get("tip") != tip or item.get("run_id") != run["run_id"] or item.get("result") != "PASS":
        return ""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", tid):
        return ""
    report = directory / "rechecks" / f"{tid}.log"
    try:
        if report.stat().st_size > 2**20 or not report.resolve().is_relative_to(directory.resolve()):
            return ""
        raw = report.read_bytes()
    except OSError:
        return ""
    if not raw or hashlib.sha256(raw).hexdigest() != item.get("sha256"):
        return ""
    text = raw.decode("utf-8", errors="replace")
    if not text.startswith(f"Reverified: {tid} {tip} {run['run_id']}\n") or not text.rstrip().endswith("Reverification: PASS"):
        return ""
    if re.search(r"(?im)^\s*(?:\[FAIL\]|[-* ]*Decision[^\n]*\b(?:FAIL|BLOCKED)\b|rc=(?!0\s*$))", text):
        return ""
    if not all(marker in text for marker in ("Focused checks: PASS", "Shift-left: PASS")):
        return ""
    needs_art = ("Render checkpoint:" in text) or ("Art Quality" in text) or ("art-quality" in text.lower())
    if needs_art and "Render checkpoint: PASS" not in text:
        return ""
    gates, _ = _extract_gate_results(text)
    req_gates = ("CQ", "RC", "SP", "AQ") if needs_art else ("CQ", "RC", "SP")
    if not all((gates.get(k) or {}).get("decision") == "PASS" for k in req_gates):
        return ""
    return f"{directory.name}/rechecks/{tid}.log"


def _current_review(
    run: dict[str, Any],
    sha: str,
    upstream: list[dict[str, Any]],
    min_start: datetime.datetime | None = None,
) -> bool:
    start = parse_iso_utc(run.get("dispatch_utc"))
    end = parse_iso_utc(run.get("completed_utc"))
    if (not sha or run.get("base_sha") != sha or not start or not end or start > end
            or run.get("output_truncated") or run.get("stopped_by_user")):
        return False
    if min_start and start < min_start:
        return False
    for prior in upstream:
        finished = parse_iso_utc(prior.get("completed_utc"))
        if not finished or start < finished or (start == finished and run["mtime"] < prior["mtime"]):
            return False
    return True


def collect_state(
    project_dir: Path | None,
    project_id: str,
    projects_list: list[dict[str, Any]],
    requested_version: str | None = None,
    explicit_orch_rel: str | None = None,
    github_slug: str | None = None,
    local_cloned: bool = True,
    project_name_override: str | None = None,
    github_url: str = "",
    fresh: bool = False,
) -> dict[str, Any]:
    # Defensive compatibility if callers accidentally pass (project_dir, orch_dir_path, version_str)
    if isinstance(project_id, Path):
        if explicit_orch_rel is None:
            explicit_orch_rel = str(project_id)
        if isinstance(projects_list, str) and requested_version is None:
            requested_version = projects_list
            projects_list = []
        project_id = project_dir.name if isinstance(project_dir, Path) else project_id.name
    elif isinstance(projects_list, str):
        if requested_version is None:
            requested_version = projects_list
        projects_list = []

    has_local = bool(local_cloned and project_dir is not None and project_dir.is_dir())
    effective_dir = project_dir.resolve() if project_dir else Path.home()
    orch_dir = resolve_orch_dir(effective_dir, explicit_orch_rel).resolve() if has_local else Path("/nonexistent-remote-orch")
    key = ("state", project_id, effective_dir, orch_dir, has_local, github_slug, requested_version,
           project_name_override, github_url)
    def snapshot():
        return _collect_state_snapshot(
            effective_dir, orch_dir, has_local, project_id, requested_version, github_slug,
            project_name_override, github_url, fresh=fresh,
        )
    payload = snapshot() if fresh else _snapshot_future(key, snapshot, CACHE_TTL_SEC).result()
    return {**payload, "projects": projects_list}


def _collect_state_snapshot(
    effective_dir: Path, orch_dir: Path, has_local: bool, project_id: str, requested_version: str | None,
    github_slug: str | None, project_name_override: str | None, github_url: str, *, fresh: bool = False,
) -> dict[str, Any]:
    now = time.time()
    worktrees = get_worktrees(effective_dir) if has_local else []
    refs = _collect_git_refs(effective_dir) if has_local else None
    local_branches, remote_branches, git_tags = refs or ({}, {}, set())
    # A successful worktree listing always includes the main checkout. An empty
    # listing is not proof that every worker tree has been removed.
    inventory_known = bool(worktrees) and refs is not None
    existing_branch_names = set(local_branches)
    status_deadline = None
    git_info_cache: dict[tuple[str, str, str], dict[str, Any]] = {}

    def _cached_git_info(wt_p: Path | None, br_name: str, b_sha: str | None,
                         run: dict[str, Any] | None = None) -> dict[str, Any]:
        nonlocal status_deadline
        gkey = (str(wt_p) if wt_p else "", br_name, b_sha or "")
        if gkey not in git_info_cache:
            tip = local_branches.get(br_name)
            poll = None
            if wt_p is not None and not (fresh and run):
                if status_deadline is None:
                    status_deadline = time.monotonic() + STATUS_WAIT_SEC
                # Never promote an exit using a clean poll from a running or previous attempt.
                attempt = ((run or {}).get("run_id"), (run or {}).get("exit_code"))
                poll = _snapshot_future(
                    ("status", project_id, effective_dir, orch_dir, wt_p, br_name, tip, attempt),
                    lambda: _read_git_status(str(wt_p)), STATUS_TTL_SEC, background=True,
                )
            git_info_cache[gkey] = get_worktree_git_info(
                effective_dir if has_local else None, wt_p, br_name, b_sha,
                existing_branches=existing_branch_names, tip_sha=tip,
                status_future=poll, status_deadline=status_deadline or 0,
            )
            if not inventory_known and has_local and is_git_repo(effective_dir):
                git_info_cache[gkey].update(worktree_status="unknown", dirty_known=False, dirty_count=None)
        return git_info_cache[gkey]

    gh_slug = (github_slug or "").strip() or (_parse_github_slug(effective_dir) if has_local else None)
    if gh_slug:
        gh_snapshot = fetch_github_spec_prs(effective_dir if has_local else None, orch_dir if has_local else None, force_refresh=False, github_slug=gh_slug)
        versions = list(gh_snapshot.get("github_versions") or [])
        version_source = "github"
        version = requested_version if (requested_version in versions) else (versions[0] if versions else "")
    else:
        gh_snapshot = _get_cached_github_prs(effective_dir, orch_dir)
        versions = detect_versions(effective_dir, orch_dir, worktrees)
        version_source = "local"
        version = requested_version if (requested_version in versions) else (versions[0] if versions else "default")

    pipeline_state = safe_read_json(orch_dir / version / "pipeline-state.json") if (has_local and version) else {}
    pipeline_state = pipeline_state or {}
    raw_run_overrides = safe_read_json(orch_dir / version / "run-overrides.json") if (has_local and version) else {}
    raw_run_overrides = raw_run_overrides if isinstance(raw_run_overrides, dict) else {}
    role_defaults = get_role_defaults(effective_dir) if has_local else {k: dict(v) for k, v in FALLBACK_ROLE_DEFAULTS.items()}
    matching_pr = next((p for p in gh_snapshot.get("prs", []) if p.get("version") == version), None)
    spec_overrides_map = (matching_pr.get("spec_overrides") or {}) if isinstance(matching_pr, dict) else {}
    raw_saved_roles = (raw_run_overrides.get("roles") or {}) if isinstance(raw_run_overrides.get("roles"), dict) else {}
    raw_saved_sources = (raw_run_overrides.get("sources") or {}) if isinstance(raw_run_overrides.get("sources"), dict) else {}
    # Filter out non-override "default" snapshots so stage pickers always adhere to live Default Models
    saved_roles_map: dict[str, Any] = {}
    saved_sources_map: dict[str, str] = {}
    for rk, rcfg in raw_saved_roles.items():
        if not isinstance(rcfg, dict):
            continue
        rsrc = str(raw_saved_sources.get(rk) or "custom").strip().lower()
        if rsrc == "default":
            continue
        saved_roles_map[rk] = rcfg
        saved_sources_map[rk] = rsrc
    run_overrides = {
        **raw_run_overrides,
        "roles": saved_roles_map,
        "sources": saved_sources_map,
    } if saved_roles_map else {}

    def resolve_stage_routing(role_key: str) -> tuple[str, str, str, str]:
        if not role_key:
            return "", "", "", ""
        d = role_defaults.get(role_key, {})
        s = spec_overrides_map.get(role_key, {}) if isinstance(spec_overrides_map, dict) else {}
        r = saved_roles_map.get(role_key, {}) if isinstance(saved_roles_map, dict) else {}
        prov = r.get("provider") or s.get("provider") or d.get("provider", "")
        mod = r.get("model") or s.get("model") or d.get("model", "")
        think = r.get("thinking") or s.get("thinking") or d.get("thinking", "")
        if role_key in saved_roles_map:
            src = str(saved_sources_map.get(role_key) or "custom")
        elif role_key in spec_overrides_map:
            src = "spec"
        else:
            src = "default"
        return prov, mod, think, src
    if pipeline_state.get("status") == "running":
        rpid = pipeline_state.get("runner_pid")
        if isinstance(rpid, int) and not pid_alive(rpid):
            any_stage_alive = any(
                isinstance(s, dict) and isinstance(s.get("pid"), int) and pid_alive(s["pid"])
                for s in (pipeline_state.get("stages") or {}).values()
            )
            if not any_stage_alive:
                pipeline_state["status"] = "stopped"

    status_json = safe_read_json(orch_dir / "status.json") or {}
    watchdog_health = evaluate_watchdog_health(orch_dir, status_json, now)

    active_meta: dict[str, dict[str, Any]] = {}
    other_version_active_tids: set[str] = set()
    exit_markers: dict[str, dict[str, Any]] = {}
    active_dir = orch_dir / "active"
    if active_dir.is_dir():
        active_files = sorted(active_dir.glob("*.json"))
        # Read .exit.json markers first so finished runs aren't treated as live if active/<tid>.json lingers.
        for f in active_files:
            if not f.name.endswith(".exit.json"):
                continue
            data = safe_read_json(f)
            if not isinstance(data, dict):
                continue
            tid = f.name[: -len(".exit.json")]
            if _meta_matches_version(data, version):
                exit_markers[tid] = data
        for f in active_files:
            if f.name.endswith(".exit.json"):
                continue
            data = safe_read_json(f)
            if not isinstance(data, dict) or not data.get("ticket_id"):
                continue
            tid = str(data["ticket_id"])
            if not _meta_matches_version(data, version):
                other_version_active_tids.add(tid)
                continue
            raw_pid = data.get("pid")
            pid_i: int | None = None
            if isinstance(raw_pid, int):
                pid_i = raw_pid
            elif isinstance(raw_pid, str) and raw_pid.strip().isdigit():
                pid_i = int(raw_pid.strip())
            if pid_i is not None and pid_i > 0 and not pid_alive(pid_i):
                continue
            em = exit_markers.get(tid)
            if isinstance(em, dict):
                act_run = str(data.get("run_id") or "")
                em_run = str(em.get("run_id") or "")
                if act_run and em_run and act_run == em_run and (pid_i is None or not pid_alive(pid_i)):
                    continue
            active_meta[tid] = data

    # Parse version logs (or root orchestrator logs if no version folder exists)
    ver_log_dir = orch_dir / version if (orch_dir / version).is_dir() else orch_dir
    raw_log_metas: list[dict[str, Any]] = []
    if ver_log_dir.is_dir():
        log_entries: list[tuple[float, Path]] = []
        for log_file in ver_log_dir.glob("*.log"):
            if (
                log_file.name in ("health.log", "alerts.log", "pipeline-runner.log", "monitor.log")
                or log_file.name.startswith("stage-action-")
            ):
                continue
            try:
                log_entries.append((log_file.stat().st_mtime, log_file))
            except OSError:
                continue
        for _, log_file in sorted(log_entries, key=lambda item: item[0]):
            try:
                raw_log_metas.append(parse_log_metadata(log_file, orch_dir, exit_markers=exit_markers))
            except OSError:
                continue

    # Parse technical spec & enrich with project's tools/orchestrator toolkit (cached by file mtime / git SHA)
    if has_local:
        spec_path, spec_text, spec_tickets, spec_groups, parsed_toolkit_specs, orch_mods = _load_and_parse_tech_spec(
            effective_dir,
            worktrees,
            version,
            local_branches=local_branches,
            remote_branches=remote_branches,
        )
    else:
        spec_path, spec_text, spec_tickets, spec_groups, parsed_toolkit_specs, orch_mods = None, "", [], [], [], None

    ticket_group_map: dict[str, dict[str, Any]] = {}
    for idx, g in enumerate(spec_groups):
        for tid in g["tickets"]:
            ticket_group_map[tid] = {
                "index": idx + 1,
                "name": g["name"],
                "parallel": g["parallel"],
            }

    def immutable_git(*args: str) -> str:
        # Only cache object-ID queries; live branch, status and launch checks must remain fresh.
        def query():
            return run_cmd(["git", "-C", str(effective_dir), *args]).strip()
        if fresh:
            return query()
        return _snapshot_future(("git-proof", effective_dir, args), query, 60.0).result()

    # Find impl branch HEAD to check merged tickets (reusing single git for-each-ref snapshot)
    impl_merged_branches: set[str] = set()
    impl_merge_by_parent: dict[str, dict[str, Any]] = {}
    impl_merge_by_branch: dict[str, dict[str, Any]] = {}
    impl_base_sha = local_branches.get(f"{version}-impl")
    merge_known = False
    if impl_base_sha and inventory_known:
        merged_out = _command_output(["git", "-C", str(effective_dir), "branch", "--merged", impl_base_sha], timeout=3.0)
        for line in (merged_out or "").splitlines():
            b = line.strip().lstrip("*+ ").strip()
            if b:
                impl_merged_branches.add(b)
        merges_out = _command_output(
            [
                "git",
                "-C",
                str(effective_dir),
                "log",
                "--merges",
                "--first-parent",
                "--format=%h|%P|%ct|%s",
                "-n",
                "200",
                impl_base_sha,
            ],
            timeout=3.0,
        )
        merge_known = merged_out is not None and merges_out is not None
        for line in (merges_out or "").splitlines():
            parts = line.split("|", 3)
            if len(parts) != 4:
                continue
            m_sha, parents_str, epoch_str, subj = parts
            parents = [p.strip() for p in parents_str.split() if p.strip()]
            try:
                m_epoch = int(epoch_str.strip())
            except ValueError:
                m_epoch = 0
            mc_info = {"sha": m_sha.strip(), "subject": subj.strip(), "epoch": m_epoch,
                       "tip": parents[1] if len(parents) == 2 else ""}
            for p_sha in parents[1:]:
                impl_merge_by_parent.setdefault(p_sha, mc_info)
            bm = MERGE_BRANCH_SUBJECT_RE.match(subj.strip())
            if bm:
                impl_merge_by_branch.setdefault(bm.group(1), mc_info)

    spec_ids = {t["id"] for t in spec_tickets}
    pre_exec_ids = {
        "PRODUCT-MANAGER",
        "PM-COLD-REVIEW",
        "SOFTWARE-ARCHITECT",
        "ARCHITECT-COLD-REVIEW",
        "ORCHESTRATOR",
    }
    runs_by_ticket: dict[str, list[dict[str, Any]]] = {}
    all_runs: list[dict[str, Any]] = []
    for meta in raw_log_metas:
        tid = meta["ticket_id"]
        if not meta.get("is_dispatch_log") and (
            tid not in spec_ids
            and tid not in pre_exec_ids
            and tid not in active_meta
            and not match_post_impl_stage(tid, version)
        ):
            continue
        runs_by_ticket.setdefault(tid, []).append(meta)
        all_runs.append(meta)
    for tid, attempts in runs_by_ticket.items():
        if tid not in pre_exec_ids:
            attempts.sort(key=_run_order)
    resets: dict[str, float] = {}
    resets_dir = orch_dir / version / ".monitor-resets"
    if resets_dir.is_dir():
        for p in resets_dir.glob("*.reset"):
            try:
                resets[p.stem] = p.stat().st_mtime
            except OSError:
                continue
    approvals = safe_read_json(orch_dir / version / "approved-noops.json")
    receipts = safe_read_json(orch_dir / version / "reverified-merges.json")
    stage_ticket_ids: dict[str, list[str]] = {}
    extra_tickets: list[dict[str, Any]] = []
    seen_extra: set[str] = set()
    pipeline = (
        inspect_pipeline_config(effective_dir, list(active_meta.values()))
        if has_local
        else {
            "orchestrator_toolkit": False,
            "has_pipeline_runner": False,
            "has_uproject": False,
            "has_quality_gates": False,
            "has_art_review": False,
            "has_design_review": False,
            "has_code_review": False,
            "ue_step_chaining": False,
            "mirror_script": False,
            "mirror_configured": False,
            "mirror_enabled": False,
            "mirror_dir": "",
            "mirror_exists": False,
            "warm_intermediate": False,
            "warm_cooked": False,
            "warm_ddc": False,
            "ddc_dir": "",
            "playtest_config": "",
            "batch_playtest": False,
        }
    )

    available_stage_ids: set[str] = set()
    if (
        version
        and (
            pipeline.get("has_pipeline_runner")
            or pipeline_state
            or "PRODUCT-MANAGER" in runs_by_ticket
            or "SOFTWARE-ARCHITECT" in runs_by_ticket
            or "ORCHESTRATOR" in runs_by_ticket
            or "PRODUCT-MANAGER" in active_meta
            or "SOFTWARE-ARCHITECT" in active_meta
            or "ORCHESTRATOR" in active_meta
            or matching_pr
        )
    ):
        available_stage_ids.add("ORCHESTRATOR")
    if spec_tickets:
        if pipeline["has_quality_gates"]:
            available_stage_ids.add("STAGE1-GATES")
        if pipeline["has_design_review"]:
            available_stage_ids.add("REVIEW-DESIGN")
        if pipeline["has_art_review"]:
            available_stage_ids.add("REVIEW-ART")
        if pipeline["has_code_review"]:
            available_stage_ids.add("CODE-REVIEW")

    extra_parent_map: dict[str, str] = {}
    for tid in list(runs_by_ticket.keys()) + list(active_meta.keys()):
        if tid in spec_ids or tid in pre_exec_ids or tid in seen_extra:
            continue
        stage_key = match_post_impl_stage(tid, version)
        if stage_key:
            stage_ticket_ids.setdefault(stage_key, [])
            if tid not in stage_ticket_ids[stage_key]:
                stage_ticket_ids[stage_key].append(tid)
            continue
        seen_extra.add(tid)
        runs = runs_by_ticket.get(tid, [])
        last = runs[-1] if runs else {}
        act = active_meta.get(tid) or {}
        lineage: dict[str, str] = {}
        attached_parent = _infer_remediation_parent(
            tid,
            act,
            runs,
            spec_tickets,
            ticket_group_map,
            available_stage_ids,
            orch_dir,
            version,
            extra_parent_map=extra_parent_map,
            lineage=lineage,
        )
        if attached_parent:
            extra_parent_map[tid] = attached_parent
        extra_tickets.append({
            "id": tid,
            "title": f"Task / Remediation ({tid})",
            "owner": act.get("role") or last.get("role") or "Agent",
            "scope": "Dispatched during orchestrator run.",
            "depends_on": [],
            "acs_count": 0,
            "checks": [],
            "owns": list(act.get("owns") or []),
            "shared_edits": list(act.get("shared_edits") or []),
            "hardware_notes": "",
            "verification_cmd": "",
            "attached_to": attached_parent,
            **lineage,
        })

    # Resolve chains independently of log iteration order, keeping the direct parent for display.
    extra_by_id = {et["id"]: et for et in extra_tickets}
    for et in extra_tickets:
        parent = et["parent_id"]
        seen = {et["id"]}
        while parent in extra_by_id and parent not in seen:
            seen.add(parent)
            upstream = extra_by_id[parent]
            parent = upstream["parent_id"] or upstream["attached_to"]
        if parent in spec_ids or parent in available_stage_ids:
            et["attached_to"] = parent
        elif not et["attached_to"] and extra_parent_map:
            tid = et["id"]
            et["attached_to"] = _infer_remediation_parent(
                tid, active_meta.get(tid) or {}, runs_by_ticket.get(tid, []), spec_tickets,
                ticket_group_map, available_stage_ids, orch_dir, version, extra_parent_map=extra_parent_map,
            )
        if et["attached_to"] in ticket_group_map:
            ticket_group_map[et["id"]] = dict(ticket_group_map[et["attached_to"]])

    combined_tickets = spec_tickets + extra_tickets

    # Compute topological wave fallback for tickets not placed in an explicit Execution Plan group
    # (skipping remediation tickets attached to a parent ticket or post-impl stage).
    ungrouped_ids = [
        t["id"]
        for t in combined_tickets
        if t["id"] not in ticket_group_map and not t.get("attached_to")
    ]
    if ungrouped_ids:
        deps_by_id = {t["id"]: list(t.get("depends_on") or []) for t in combined_tickets}
        base_col = len(spec_groups) + 1
        computed_col: dict[str, int] = {}
        visiting: set[str] = set()

        def resolve_col(tid: str) -> int:
            if tid in ticket_group_map:
                return int(ticket_group_map[tid]["index"])
            if tid in computed_col:
                return computed_col[tid]
            if tid in visiting:
                return base_col
            visiting.add(tid)
            col_idx = base_col
            for dep in deps_by_id.get(tid, []):
                if dep in deps_by_id or dep in ticket_group_map:
                    col_idx = max(col_idx, resolve_col(dep) + 1)
            visiting.discard(tid)
            computed_col[tid] = col_idx
            return col_idx

        for tid in ungrouped_ids:
            resolve_col(tid)

        col_counts: dict[int, int] = {}
        for tid in ungrouped_ids:
            c = computed_col[tid]
            col_counts[c] = col_counts.get(c, 0) + 1
        distinct_cols = sorted(col_counts.keys())
        multi_wave = len(distinct_cols) > 1
        for tid in ungrouped_ids:
            c = computed_col[tid]
            wave_num = distinct_cols.index(c) + 1
            if not spec_groups and multi_wave:
                glabel = f"Wave {wave_num}"
            elif multi_wave:
                glabel = f"Tasks / Wave {wave_num}"
            else:
                glabel = "Tasks / Remediation"
            ticket_group_map[tid] = {
                "index": c,
                "name": glabel,
                "parallel": col_counts[c] > 1,
            }

    wt_by_branch = {w.get("branch", ""): w for w in worktrees}
    raw_status_tickets = status_json.get("tickets", {}) if isinstance(status_json, dict) else {}
    status_tickets: dict[str, Any] = {}
    if isinstance(raw_status_tickets, dict):
        for st_tid, st_val in raw_status_tickets.items():
            if not isinstance(st_val, dict):
                continue
            # Never bleed an active ticket from another version into the requested version
            if st_tid in other_version_active_tids:
                continue
            if not _meta_matches_version(st_val, version):
                continue
            # Ignore stale watchdog snapshots for tickets that were already stopped/exited
            em = exit_markers.get(st_tid)
            if isinstance(em, dict):
                st_run = str(st_val.get("run_id") or "")
                em_run = str(em.get("run_id") or "")
                if not st_run or not em_run or st_run == em_run:
                    st_pid_chk = st_val.get("pid")
                    if not (isinstance(st_pid_chk, int) and st_pid_chk > 0 and pid_alive(st_pid_chk)):
                        continue
            if st_tid not in active_meta:
                if not watchdog_health["healthy"]:
                    continue
                st_pid = st_val.get("pid")
                if not (isinstance(st_pid, int) and st_pid > 0 and pid_alive(st_pid)):
                    continue
            status_tickets[st_tid] = st_val

    live_processes_raw = get_live_processes(project_name_override or effective_dir.name) if has_local else []

    def _has_live_stage_process(sid: str) -> bool:
        if not has_local or not version:
            return False
        pstate_dict = pipeline_state if isinstance(pipeline_state, dict) else None
        alias_ids = _stage_reset_id_set(sid, version)
        launched_pid = _get_live_launched_pid(orch_dir, version, alias_ids)
        if launched_pid is not None and not _is_runner_moved_past_stage(pstate_dict, sid, launched_pid):
            return True
        if _find_live_ps_stage_pid(
            effective_dir,
            version,
            sid,
            live_procs=live_processes_raw,
            pipeline_state=pstate_dict,
        ) is not None:
            return True
        return False

    live_processes = [{k: v for k, v in p.items() if k != "_full_cmd"} for p in live_processes_raw]

    nodes: list[dict[str, Any]] = []
    node_status_map: dict[str, str] = {}

    for t in combined_tickets:
        tid = t["id"]
        runs = runs_by_ticket.get(tid, [])
        latest_run = runs[-1] if runs else None
        act = active_meta.get(tid)
        live_stat = status_tickets.get(tid) if (watchdog_health["healthy"] or act is not None) else None

        branch_name = (
            (act or {}).get("branch")
            or (latest_run or {}).get("branch")
            or (f"{version}-impl-{tid}" if version != "default" else tid)
        )
        wt = wt_by_branch.get(branch_name)
        wt_path = Path(wt["path"]) if wt else (Path(act["worktree"]) if act and act.get("worktree") else None)
        run_base_sha = (act or {}).get("base_sha") or (latest_run or {}).get("base_sha") or ""
        base_sha = run_base_sha or impl_base_sha

        git_info = _cached_git_info(wt_path, branch_name, base_sha, latest_run)
        git_info["merge_known"] = merge_known
        ahead_count = git_info.get("ahead_count")
        branch_tip_sha = local_branches.get(branch_name) or ""
        # Never fall back to an older merge by name for a live (possibly
        # recreated) branch. For a pruned branch inspect the actual side tip.
        merge_commit = (impl_merge_by_parent.get(branch_tip_sha) if branch_tip_sha
                        else impl_merge_by_branch.get(branch_name))
        merged_tip = branch_tip_sha or (merge_commit or {}).get("tip", "")
        latest_commit_subject = (
            str(git_info["commits"][0].get("subject") or "")
            if git_info.get("commits")
            else ""
        )
        landed_at = (merge_commit or {}).get("epoch", 0)
        if merged_tip and (not branch_tip_sha or (not merge_commit and branch_name in impl_merged_branches)):
            tip_info = immutable_git("show", "-s", "--format=%ct|%s", merged_tip)
            epoch, _, latest_commit_subject = tip_info.partition("|")
            if not merge_commit and epoch.isdigit():
                landed_at = int(epoch)  # fast-forward integration
        is_wip_tip = bool(WIP_COMMIT_RE.match(latest_commit_subject))

        is_running = bool(act or live_stat or _has_live_stage_process(tid))
        has_executor_err = bool(latest_run and latest_run.get("executor_error"))
        has_clean_exit = bool(latest_run and latest_run.get("exit_code") == 0 and not has_executor_err)
        has_failed_exit = bool(
            latest_run
            and not is_running
            and (latest_run.get("exit_code") is None or latest_run.get("exit_code") != 0 or has_executor_err)
        )
        run = latest_run or {}
        dispatched = parse_iso_utc(run.get("dispatch_utc"))
        finished = parse_iso_utc(run.get("completed_utc"))
        is_reset_stale = bool(
            tid in resets and (not latest_run or float(latest_run.get("mtime") or 0) <= resets[tid])
        )
        current_run = bool(
            impl_base_sha and not is_running and dispatched and finished and dispatched <= finished
            and run["mtime"] > resets.get(tid, 0) and dispatched >= int(resets.get(tid, 0))
            and not run.get("stopped_by_user")
            and merge_known and (
                (wt_path is None and git_info.get("worktree_status") == "absent")
                or (wt and wt.get("head") == branch_tip_sha and git_info.get("dirty_known")
                    and git_info.get("dirty_count") == 0)
            )
        )
        is_merged = bool(
            current_run and merged_tip and latest_commit_subject and not is_wip_tip
            and (not branch_tip_sha or (git_info.get("history_known") and ahead_count is not None and ahead_count > 0))
            and branch_name != f"{version}-impl" and landed_at >= dispatched
            and (branch_name in impl_merged_branches or (not branch_tip_sha and merge_commit))
            and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", run_base_sha)
            and merged_tip != run_base_sha
        )
        if is_merged:
            ancestor = immutable_git("merge-base", run_base_sha, merged_tip)
            if not ancestor:
                git_info["merge_known"] = False
            is_merged = bool(ancestor and ancestor.strip() == run_base_sha)
        merged_after_nonzero_exit = is_merged and has_failed_exit
        # A local operator may approve a no-op for ONE successful run on ONE
        # integration. Never infer approval from worker output or an empty diff.
        approval = approvals.get(tid) if isinstance(approvals, dict) else None
        approved_noop = bool(
            current_run and has_clean_exit and run_base_sha == impl_base_sha
            and (not branch_tip_sha or branch_tip_sha == impl_base_sha)
            and isinstance(approval, dict) and approval.get("approved") is True
            and approval.get("run_id") == run["run_id"] and approval.get("integration_sha") == impl_base_sha
        )
        # Preserve actual merges with a warning, but a failed remediation
        # cannot authorize another stage even if its branch was merged.
        proof = _reverified_merge(orch_dir / version, receipts, tid, run, merged_tip) if is_merged and tid in spec_ids else ""
        integrated = approved_noop or (is_merged and (has_clean_exit or proof != "" or (tid in spec_ids and run["output_truncated"])))

        if is_running:
            status = "running"
        elif is_merged:
            status = "merged"
        elif is_reset_stale:
            status = "pending"
        elif has_clean_exit and not is_wip_tip and not run.get("stopped_by_user") and not run.get("output_truncated"):
            status = "completed"
        elif has_failed_exit or is_wip_tip:
            status = "failed"
        elif ahead_count is not None and ahead_count > 0 and not is_wip_tip and not run.get("stopped_by_user"):
            status = "completed"
        else:
            status = "pending"

        node_status_map[tid] = status
        grp = ticket_group_map.get(tid, {"index": len(spec_groups) + 1, "name": "Tasks / Remediation", "parallel": True})

        role = t["owner"] or (act or {}).get("role") or (latest_run or {}).get("role") or "Agent"
        role_key = t.get("role_key") or PIPELINE_ROLE_ALIASES.get(str(role).strip().lower(), "")
        eff_prov, eff_mod, eff_think, eff_src = resolve_stage_routing(role_key)
        provider = (latest_run or {}).get("provider") or eff_prov
        model = (latest_run or {}).get("model") or eff_mod
        thinking = (latest_run or {}).get("thinking") or eff_think
        runtime = (latest_run or {}).get("runtime") or ""
        owns = list((act or {}).get("owns") or t.get("owns") or [])
        shared_edits = list((act or {}).get("shared_edits") or t.get("shared_edits") or [])
        brief_rel, brief_bytes = find_brief_file(orch_dir, version, tid, act)

        nodes.append({
            "id": tid,
            "kind": "ticket",
            "title": t["title"],
            "owner": role,
            "role_key": role_key,
            "model_source": eff_src,
            "provider": provider,
            "model": model,
            "thinking": thinking,
            "runtime": runtime,
            "scope": t["scope"],
            "depends_on": t["depends_on"],
            "checks": t["checks"],
            "acs_count": t["acs_count"],
            "owns": owns,
            "shared_edits": shared_edits,
            "hardware_flag": (act or {}).get("hardware_flag") or "",
            "needs_hardware": False,
            "next_wave": False,
            "block_reason": "",
            "mirror_dir": (act or {}).get("mirror_dir") or "",
            "brief_rel_path": brief_rel,
            "brief_bytes": brief_bytes,
            "group_index": grp["index"],
            "group_name": grp["name"],
            "parallel": grp["parallel"],
            "attached_to": t.get("attached_to") or "",
            "parent_id": t.get("parent_id") or t.get("attached_to") or "",
            "downstream_owner": t.get("downstream_owner") or "",
            "status": status,
            "integration_verified": integrated,
            "reverification": proof,
            "approved_noop": approved_noop,
            "merged_with_warning": bool(merged_after_nonzero_exit),
            "output_truncated": bool(latest_run and latest_run.get("output_truncated")),
            "exit_reason": str((latest_run or {}).get("exit_reason") or ""),
            "stopped_by_user": bool(latest_run and latest_run.get("stopped_by_user")),
            "merge_commit": (
                {"sha": merge_commit["sha"], "subject": merge_commit["subject"]}
                if (is_merged and merge_commit)
                else None
            ),
            "branch": branch_name,
            "worktree": str(wt_path) if wt_path else "",
            "live": live_stat,
            "active_meta": act,
            "runs": runs,
            "git": git_info,
        })

    integrated_ids = {n["id"] for n in nodes if n["integration_verified"]}

    # Compute DAG streaming plan when project provides tools/orchestrator/dispatch.py
    done_states = {"completed", "merged"}
    dag_plan: dict[str, Any] = {
        "next_wave": [],
        "spec_same_group_overlaps": [],
        "spec_dag_incomparable_overlaps": [],
        "active_hardware_busy": False,
        "ready": [],
        "blocked": [],
    }
    if parsed_toolkit_specs and orch_mods:
        try:
            dispatch_mod = orch_mods["dispatch"]
            merged_ids = integrated_ids
            active_ids = {tid for tid, st in node_status_map.items() if st == "running"}
            active_bounds = {
                tid: list(meta.get("owns") or []) + list(meta.get("shared_edits") or [])
                for tid, meta in active_meta.items()
            }
            active_hw_busy = any(meta.get("hardware_flag") == "GRANTED" for meta in active_meta.values())
            dag_plan = dispatch_mod.compute_dag_plan(
                parsed_toolkit_specs,
                merged_ids=merged_ids,
                active_ids=active_ids,
                active_boundaries=active_bounds,
                active_hw_busy=active_hw_busy,
            )
        except Exception:
            pass

    dag_plan["next_wave"] = [w for w in dag_plan.get("next_wave", [])
                             if node_status_map.get(w["ticket_id"]) == "pending"]
    next_wave_map = {item["ticket_id"]: item for item in dag_plan.get("next_wave", [])}
    ready_plan_map = {item["ticket_id"]: item for item in dag_plan.get("ready", [])}
    blocked_plan_map = {item["ticket_id"]: item for item in dag_plan.get("blocked", [])}

    for n in nodes:
        tid = n["id"]
        plan_entry = next_wave_map.get(tid) or ready_plan_map.get(tid)
        if plan_entry:
            n["needs_hardware"] = bool(plan_entry.get("needs_hardware"))
        if tid in next_wave_map:
            n["next_wave"] = True
            if not n["hardware_flag"]:
                n["hardware_flag"] = next_wave_map[tid].get("recommended_hardware_flag", "")

        if n["status"] == "pending":
            b_entry = blocked_plan_map.get(tid)
            if b_entry and b_entry.get("reason") == "active_boundary_overlap":
                n["status"] = "blocked"
                conflicts = [c.get("active_ticket", "?") for c in b_entry.get("conflicts", [])]
                n["block_reason"] = f"Owns overlap with {', '.join(conflicts)}"
            else:
                deps = n["depends_on"]
                if not deps or all(d in integrated_ids for d in deps):
                    n["status"] = "ready"
                else:
                    n["status"] = "blocked"
            node_status_map[tid] = n["status"]

    edges: list[dict[str, Any]] = []
    for n in nodes:
        for dep in n["depends_on"]:
            edges.append({
                "from": dep,
                "to": n["id"],
                "active": n["status"] in ("running", "ready") and node_status_map.get(dep) in done_states,
                "done": n["status"] in done_states and node_status_map.get(dep) in done_states,
            })

    # Pre-execution pipeline stages (Product Manager -> Software Architect -> Orchestrator)
    has_pre_exec = bool(
        version
        and (
            pipeline.get("has_pipeline_runner")
            or pipeline_state
            or "PRODUCT-MANAGER" in runs_by_ticket
            or "SOFTWARE-ARCHITECT" in runs_by_ticket
            or "ORCHESTRATOR" in runs_by_ticket
            or "PRODUCT-MANAGER" in active_meta
            or "SOFTWARE-ARCHITECT" in active_meta
            or "ORCHESTRATOR" in active_meta
            or matching_pr
        )
    )
    if has_pre_exec:
        group_shift = 3
        for n in nodes:
            n["group_index"] = int(n.get("group_index") or 1) + group_shift

        stages_state = pipeline_state.get("stages") or {}
        pm_state = stages_state.get("PRODUCT-MANAGER") or {}
        pm_cold_state = stages_state.get("PM-COLD-REVIEW") or {}
        arch_state = stages_state.get("SOFTWARE-ARCHITECT") or {}
        orch_state = stages_state.get("ORCHESTRATOR") or {}
        runner_pid = pipeline_state.get("runner_pid")
        runner_alive = bool(isinstance(runner_pid, int) and pid_alive(runner_pid))

        pm_cold_runs = runs_by_ticket.get("PM-COLD-REVIEW", [])
        pm_cold_active = active_meta.get("PM-COLD-REVIEW")
        pm_cold_live = status_tickets.get("PM-COLD-REVIEW") if (watchdog_health["healthy"] or pm_cold_active is not None) else None
        pm_cold_pid = pm_cold_state.get("pid")
        pm_cold_running = bool(
            pm_cold_active
            or pm_cold_live
            or (str(pm_cold_state.get("status") or "") == "running" and isinstance(pm_cold_pid, int) and pid_alive(pm_cold_pid))
        )

        has_prod_spec_file = bool(
            (has_local and (effective_dir / "docs" / "specs" / f"{version}.md").is_file())
            or (matching_pr and matching_pr.get("has_product_spec"))
            or spec_path
        )

        def build_pre_stage(
            sid: str,
            title: str,
            owner: str,
            role_key: str,
            scope: str,
            deps: list[str],
            gidx: int,
            gname: str,
            stage_meta: dict[str, Any],
            default_branch: str,
            fallback_completed: bool,
            prereq_done: bool,
            extra_running: bool = False,
            extra_live: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            runs = runs_by_ticket.get(sid, [])
            latest = runs[-1] if runs else None
            act = active_meta.get(sid)
            live_stat = (status_tickets.get(sid) if (watchdog_health["healthy"] or act is not None) else None) or extra_live
            st_meta = str(stage_meta.get("status") or "")
            stage_pid = stage_meta.get("pid")
            stage_running = bool(
                act
                or live_stat
                or extra_running
                or (
                    st_meta == "running"
                    and (
                        (isinstance(stage_pid, int) and pid_alive(stage_pid))
                        or (stage_pid is None and runner_alive)
                    )
                )
            )

            latest_clean = bool(latest and latest.get("exit_code") == 0 and not latest.get("executor_error"))
            if stage_running:
                st = "running"
            elif st_meta == "blocked" or (sid == "ORCHESTRATOR" and pipeline_state.get("status") == "blocked"):
                st = "blocked"
            elif st_meta == "failed" and (not latest_clean or stage_meta.get("run_id") != (latest or {}).get("run_id")):
                st = "failed"
            elif st_meta in ("completed", "skipped") or latest_clean or fallback_completed:
                st = "completed"
            elif st_meta == "failed" or (latest and (latest.get("exit_code") is None or latest.get("exit_code") != 0 or latest.get("executor_error"))):
                st = "failed"
            elif prereq_done:
                st = "ready"
            else:
                st = "blocked"

            node_status_map[sid] = st
            eff_prov, eff_mod, eff_think, eff_src = resolve_stage_routing(role_key)
            prov = (latest or {}).get("provider") or stage_meta.get("provider") or eff_prov
            mod = (latest or {}).get("model") or stage_meta.get("model") or eff_mod
            think = (latest or {}).get("thinking") or stage_meta.get("thinking") or eff_think
            br = (act or {}).get("branch") or (latest or {}).get("branch") or default_branch
            wt = wt_by_branch.get(br)
            wt_path = Path(wt["path"]) if wt else (Path(act["worktree"]) if act and act.get("worktree") else None)
            git_info = _cached_git_info(wt_path, br, (act or {}).get("base_sha")) if (runs or act or wt) else {"exists": False}

            return {
                "id": sid,
                "kind": "pipeline",
                "title": title,
                "owner": owner,
                "role_key": role_key,
                "model_source": eff_src,
                "provider": prov,
                "model": mod,
                "thinking": think,
                "runtime": (latest or {}).get("runtime") or "pi-profile",
                "scope": scope,
                "depends_on": deps,
                "checks": [],
                "acs_count": 0,
                "owns": (
                    [f"docs/specs/{version}.md"]
                    if sid == "PRODUCT-MANAGER"
                    else ([f"docs/specs/{version}-technical-spec.md"] if sid == "SOFTWARE-ARCHITECT" else [])
                ),
                "shared_edits": [],
                "hardware_flag": "",
                "needs_hardware": False,
                "next_wave": False,
                "block_reason": (stage_meta.get("owner_action") or pipeline_state.get("owner_action") or "") if (
                    st_meta == "blocked" or (sid == "ORCHESTRATOR" and pipeline_state.get("status") == "blocked")
                ) else "",
                "mirror_dir": "",
                "brief_rel_path": None,
                "brief_bytes": 0,
                "group_index": gidx,
                "group_name": gname,
                "parallel": False,
                "status": st,
                "output_truncated": bool(latest and latest.get("output_truncated")),
                "exit_reason": str((latest or {}).get("exit_reason") or ""),
                "stopped_by_user": bool(latest and latest.get("stopped_by_user")),
                "branch": br,
                "worktree": str(wt_path) if wt_path else "",
                "live": live_stat,
                "active_meta": act,
                "runs": runs,
                "git": git_info,
            }

        pm_title = (
            f"PR #{matching_pr['number']}: Cold Review & Gates ({version})"
            if matching_pr
            else (f"Product Spec, Cold Review & Gates ({version})" if has_prod_spec_file else f"Awaiting {version}-spec PR")
        )
        pm_scope = (
            f"Detects latest PR #{matching_pr['number']} ({matching_pr['branch']} — {matching_pr['url']}), spawns read-only independent cold reviewer (never writes) to analyze the product spec, returns findings to parent Product Manager to triage, review & implement only valid findings, runs product-spec & art-inventory quality gates, then hands off to Software Architect."
            if matching_pr
            else f"Detects latest {version}-spec PR, spawns read-only independent cold reviewer (never writes) to analyze the product spec, returns findings to parent Product Manager to triage, review & implement only valid findings, runs quality gates, then hands off to Software Architect."
        )
        pm_node = build_pre_stage(
            "PRODUCT-MANAGER",
            pm_title,
            "Product Manager",
            "product-manager",
            pm_scope,
            [],
            0,
            "Product Manager",
            pm_state,
            (matching_pr or {}).get("branch") or pipeline_state.get("branch") or f"{version}-spec",
            fallback_completed=bool((spec_tickets or arch_state.get("status") in ("running", "completed")) and not pm_state),
            prereq_done=bool(matching_pr or has_prod_spec_file),
            extra_running=pm_cold_running or _has_live_stage_process("PRODUCT-MANAGER"),
            extra_live=pm_cold_live if pm_cold_running else None,
        )
        pm_telemetry = parse_pm_substeps(
            orch_dir=orch_dir,
            pm_runs=runs_by_ticket.get("PRODUCT-MANAGER", []),
            pm_state=pm_state,
            pm_status=pm_node["status"],
            matching_pr=matching_pr,
            has_prod_spec_file=has_prod_spec_file,
            cold_runs=pm_cold_runs,
            cold_stage_running=pm_cold_running,
        )
        pm_node["substeps"] = pm_telemetry["substeps"]
        pm_node["stage_details"] = pm_telemetry
        pm_cold_prov, pm_cold_mod, pm_cold_think, pm_cold_src = resolve_stage_routing("pm-cold-review")
        pm_cold_st = (
            "running"
            if pm_cold_running
            else (
                str(pm_cold_state.get("status") or "")
                if str(pm_cold_state.get("status") or "") in ("completed", "failed")
                else (
                    pm_telemetry["cold_review"]["status"]
                    if pm_telemetry["cold_review"]["status"] in ("completed", "failed")
                    else ("ready" if (matching_pr or has_prod_spec_file) else "pending")
                )
            )
        )
        pm_node["cold_review_stage"] = {
            "id": "PM-COLD-REVIEW",
            "role_key": "pm-cold-review",
            "label": "Independent Cold Review (PM)",
            "status": pm_cold_st,
            "provider": pm_cold_prov,
            "model": pm_cold_mod,
            "thinking": pm_cold_think,
            "model_source": pm_cold_src,
            "runs": pm_cold_runs,
            "active_meta": pm_cold_active,
        }
        if pm_cold_runs:
            pm_node["runs"] = sorted(
                (pm_node.get("runs") or []) + pm_cold_runs,
                key=lambda r: str(r.get("dispatch_utc") or r.get("run_id") or ""),
            )

        pm_done = node_status_map.get("PRODUCT-MANAGER") in done_states
        cold_state = stages_state.get("ARCHITECT-COLD-REVIEW") or {}
        cold_runs = runs_by_ticket.get("ARCHITECT-COLD-REVIEW", [])
        cold_active = active_meta.get("ARCHITECT-COLD-REVIEW")
        cold_live = status_tickets.get("ARCHITECT-COLD-REVIEW") if (watchdog_health["healthy"] or cold_active is not None) else None
        cold_pid = cold_state.get("pid")
        cold_stage_running = bool(
            cold_active
            or cold_live
            or (str(cold_state.get("status") or "") == "running" and isinstance(cold_pid, int) and pid_alive(cold_pid))
        )
        arch_node = build_pre_stage(
            "SOFTWARE-ARCHITECT",
            f"Technical Spec, Gates & Cold Review ({version})",
            "Software Architect",
            "software-architect",
            f"Drafts docs/specs/{version}-technical-spec.md from {version}-spec PR, spawns read-only independent cold reviewer (never writes) to analyze the technical spec, returns findings to parent Software Architect to triage, review & implement only valid findings, runs requirements-architecture & security-privacy gates, then hands off directly to Orchestrator.",
            ["PRODUCT-MANAGER"],
            1,
            "Software Architect",
            arch_state,
            f"{version}-spec",
            fallback_completed=bool(spec_tickets and not arch_state),
            prereq_done=pm_done,
            extra_running=cold_stage_running or _has_live_stage_process("SOFTWARE-ARCHITECT"),
            extra_live=cold_live if cold_stage_running else None,
        )
        arch_telemetry = parse_architect_substeps(
            orch_dir=orch_dir,
            arch_runs=runs_by_ticket.get("SOFTWARE-ARCHITECT", []),
            arch_state=arch_state,
            arch_status=arch_node["status"],
            spec_text=spec_text,
            spec_tickets=spec_tickets,
            cold_runs=cold_runs,
            cold_stage_running=cold_stage_running,
        )
        arch_node["substeps"] = arch_telemetry["substeps"]
        arch_node["architect_details"] = arch_telemetry
        cold_prov, cold_mod, cold_think, cold_src = resolve_stage_routing("architect-cold-review")
        cold_st = (
            "running"
            if cold_stage_running
            else (
                str(cold_state.get("status") or "")
                if str(cold_state.get("status") or "") in ("completed", "failed")
                else (
                    arch_telemetry["cold_review"]["status"]
                    if arch_telemetry["cold_review"]["status"] in ("completed", "failed")
                    else ("ready" if (spec_text and spec_text.strip()) else "pending")
                )
            )
        )
        arch_node["cold_review_stage"] = {
            "id": "ARCHITECT-COLD-REVIEW",
            "role_key": "architect-cold-review",
            "label": "Independent Cold Review",
            "status": cold_st,
            "provider": cold_prov,
            "model": cold_mod,
            "thinking": cold_think,
            "model_source": cold_src,
            "runs": cold_runs,
            "active_meta": cold_active,
        }
        if cold_runs:
            arch_node["runs"] = sorted(
                (arch_node.get("runs") or []) + cold_runs,
                key=lambda r: str(r.get("dispatch_utc") or r.get("run_id") or ""),
            )
        any_ticket_running = any(n["status"] == "running" for n in nodes)
        all_tickets_done = bool(spec_tickets) and spec_ids <= integrated_ids
        orch_node = build_pre_stage(
            "ORCHESTRATOR",
            f"Execution Pipeline Handoff ({version})",
            "Orchestrator",
            "orchestrator",
            f"Executes approved docs/specs/{version}-technical-spec.md on {version}-impl: DAG streaming, quality gates, visual & code review, Stage 3 merge & Win64 release.",
            ["SOFTWARE-ARCHITECT"],
            2,
            "Orchestrator",
            orch_state,
            f"{version}-impl",
            fallback_completed=all_tickets_done and not orch_state,
            prereq_done=(node_status_map.get("SOFTWARE-ARCHITECT") in done_states),
            extra_running=_has_live_stage_process("ORCHESTRATOR"),
        )
        if orch_node["status"] == "ready" and any_ticket_running and not orch_state:
            orch_node["status"] = "running"
            node_status_map["ORCHESTRATOR"] = "running"

        pre_nodes = [pm_node, arch_node, orch_node]
        pre_edges = [
            {
                "from": "PRODUCT-MANAGER",
                "to": "SOFTWARE-ARCHITECT",
                "active": arch_node["status"] in ("running", "ready") and pm_done,
                "done": arch_node["status"] in done_states and pm_done,
            },
            {
                "from": "SOFTWARE-ARCHITECT",
                "to": "ORCHESTRATOR",
                "active": orch_node["status"] in ("running", "ready") and arch_node["status"] in done_states,
                "done": orch_node["status"] in done_states and arch_node["status"] in done_states,
            },
        ]
        # Connect Orchestrator to root execution tickets (skip remediation tasks attached to a parent)
        for n in nodes:
            if not n.get("depends_on") and not n.get("attached_to"):
                pre_edges.append({
                    "from": "ORCHESTRATOR",
                    "to": n["id"],
                    "active": n["status"] in ("running", "ready") and orch_node["status"] in ("running", "completed", "merged"),
                    "done": n["status"] in done_states and orch_node["status"] in ("running", "completed", "merged"),
                })

        nodes = pre_nodes + nodes
        edges = pre_edges + edges

    # Remove superseded dynamic remediation tickets from the active board while preserving audit history.
    # Run before post-implementation milestone gating so superseded failed tickets do not block Stage 1.
    nodes, edges, superseded_tickets = _filter_superseded_remediation_tickets(nodes, edges, node_status_map)
    superseded_ids = {str(s.get("id") or "") for s in superseded_tickets}

    # Post-implementation review milestones (adapted dynamically to project capabilities)
    if nodes and spec_tickets and (
        pipeline["has_quality_gates"]
        or pipeline["has_design_review"]
        or pipeline["has_art_review"]
        or pipeline["has_code_review"]
    ):
        all_dep_targets = {d for t in spec_tickets for d in t["depends_on"]}
        leaf_ticket_ids = [t["id"] for t in spec_tickets if t["id"] not in all_dep_targets]
        if not leaf_ticket_ids:
            leaf_ticket_ids = [spec_tickets[-1]["id"]]
        # Remediation attachment controls layout, not authorization. Every
        # active implementation and fix must be accounted for, even after a reset,
        # unless an integrated replacement explicitly declared Supersedes: <reset_id>.
        reset_tickets = set(resets) - pre_exec_ids - set(POST_EXEC_AUTO_START_STAGES)
        superseded_reset_ids: set[str] = set()
        if reset_tickets:
            for n in nodes:
                if n.get("kind") != "ticket" or n.get("id") not in integrated_ids:
                    continue
                for r in (n.get("runs") or []):
                    if isinstance(r, dict):
                        for sup_id in _parse_ticket_id_list(r.get("supersedes"), exclude=str(n.get("id") or "")):
                            if sup_id in reset_tickets:
                                superseded_reset_ids.add(sup_id)
        all_impl_done = bool(
            impl_base_sha and ((spec_ids | seen_extra | reset_tickets) - superseded_ids - superseded_reset_ids) <= integrated_ids
        )
        ticket_runs = [runs_by_ticket[tid][-1] for tid in integrated_ids]
        orch_running = node_status_map.get("ORCHESTRATOR") == "running"
        for sid in pre_exec_ids:
            prior = runs_by_ticket.get(sid, [])
            if sid in resets:
                if sid == "PRODUCT-MANAGER" and str(((pipeline_state.get("stages") or {}).get("PRODUCT-MANAGER") or {}).get("status") or "") == "skipped":
                    continue
                if sid == "ORCHESTRATOR" and orch_running and prior and prior[-1]["mtime"] > resets[sid]:
                    continue
                if not prior or prior[-1]["mtime"] <= resets[sid] or prior[-1]["exit_code"] != 0:
                    all_impl_done = False
        # ORCHESTRATOR is an end-to-end supervisor that stays running while
        # driving Stage 1, remediation, CODE-REVIEW, and Stage 3. Allow it to
        # remain running once all implementation tickets are integrated, while
        # still requiring a non-running orchestrator to have exited 0 and
        # superseding reviews started before a restarted orchestrator run.
        execution = runs_by_ticket.get("ORCHESTRATOR", [])
        orch_min_start = parse_iso_utc(execution[-1].get("dispatch_utc")) if execution else None
        if execution and not orch_running:
            all_impl_done &= execution[-1]["exit_code"] == 0
        if has_pre_exec:
            all_impl_done &= not any(
                node_status_map.get(sid) in ("running", "failed")
                for sid in (pre_exec_ids - {"ORCHESTRATOR"})
            )
            all_impl_done &= (
                node_status_map.get("ORCHESTRATOR") not in ("failed", "blocked")
                and pipeline_state.get("status") != "blocked"
            )
        review_runs: dict[str, dict[str, Any]] = {}

        def build_stage_node(
            stage_id: str,
            title: str,
            owner: str,
            scope: str,
            deps: list[str],
            group_idx: int,
            group_name: str,
            parallel: bool,
            default_branch: str,
            prereqs_done: bool,
        ) -> dict[str, Any]:
            mapped_tids = stage_ticket_ids.get(stage_id) or [stage_id]
            runs: list[dict[str, Any]] = []
            for mtid in mapped_tids:
                runs.extend(runs_by_ticket.get(mtid, []))
            runs.sort(key=_run_order)
            latest = runs[-1] if runs else None
            act = None
            live_stat = None
            primary_tid = mapped_tids[-1]
            for mtid in mapped_tids:
                if act is None and active_meta.get(mtid):
                    act = active_meta[mtid]
                    primary_tid = mtid
                if live_stat is None and (watchdog_health["healthy"] or active_meta.get(mtid) is not None):
                    ls = status_tickets.get(mtid)
                    if ls:
                        live_stat = ls
                        primary_tid = mtid
            br = (act or {}).get("branch") or (latest or {}).get("branch") or default_branch
            wt = wt_by_branch.get(br)
            wt_path = Path(wt["path"]) if wt else (Path(act["worktree"]) if act and act.get("worktree") else None)
            git_info = (
                _cached_git_info(wt_path, br, (act or {}).get("base_sha") or impl_base_sha)
                if (runs or act or wt)
                else {"exists": False}
            )
            brief_rel, brief_bytes = find_brief_file(orch_dir, version, primary_tid, act)
            stage_running = bool(act or live_stat or _has_live_stage_process(stage_id))
            release_tagged = bool(stage_id == "RELEASE-LOCK" and version and version in git_tags and prereqs_done)

            upstream = ticket_runs + [review_runs[d] for d in deps if d in review_runs]
            latest_after_reset = bool(latest and latest["mtime"] > resets.get(stage_id, 0))
            latest_on_current_sha = bool(
                latest and (not impl_base_sha or not latest.get("base_sha") or latest.get("base_sha") == impl_base_sha)
            )
            current = bool(latest and prereqs_done and latest_after_reset
                           and not latest.get("executor_error")
                           and _current_review(latest, impl_base_sha, upstream, min_start=orch_min_start))
            if stage_running:
                st = "running"
            elif not prereqs_done:
                st = "blocked"
            elif release_tagged:
                st = "completed"
            elif latest and latest_after_reset and latest_on_current_sha and (
                latest.get("exit_code") != 0 or latest.get("executor_error")
            ):
                st = "failed"
            elif current:
                st = "completed"
            else:
                st = "ready"

            stage_role_key = PIPELINE_ROLE_ALIASES.get(str(owner).strip().lower(), "")
            eff_prov, eff_mod, eff_think, eff_src = resolve_stage_routing(stage_role_key)
            node_obj: dict[str, Any] = {
                "id": stage_id,
                "kind": "milestone",
                "prereqs_met": prereqs_done,
                "integration_sha": impl_base_sha,
                "launch_branch": default_branch,
                "title": title,
                "owner": owner,
                "role_key": stage_role_key,
                "model_source": eff_src,
                "provider": (latest or {}).get("provider") or eff_prov,
                "model": (latest or {}).get("model") or eff_mod,
                "thinking": (latest or {}).get("thinking") or eff_think,
                "runtime": (latest or {}).get("runtime") or "",
                "scope": scope,
                "depends_on": deps,
                "checks": [],
                "acs_count": 0,
                "owns": list((act or {}).get("owns") or []),
                "shared_edits": list((act or {}).get("shared_edits") or []),
                "hardware_flag": (act or {}).get("hardware_flag") or "",
                "needs_hardware": False,
                "next_wave": False,
                "block_reason": ("Integration or required reviews not verified" if st == "blocked" else
                                 "Previous result is stale or missing integration evidence" if st == "ready" and latest else ""),
                "mirror_dir": (act or {}).get("mirror_dir") or "",
                "brief_rel_path": brief_rel,
                "brief_bytes": brief_bytes,
                "group_index": group_idx,
                "group_name": group_name,
                "parallel": parallel,
                "status": st,
                "output_truncated": bool(latest and latest.get("output_truncated")),
                "exit_reason": str((latest or {}).get("exit_reason") or ""),
                "stopped_by_user": bool(latest and latest.get("stopped_by_user")),
                "branch": default_branch if st in ("failed", "ready") else br,
                "worktree": str(wt_path) if wt_path else "",
                "live": live_stat,
                "active_meta": act,
                "runs": runs,
                "git": git_info,
            }

            if stage_id in REVIEW_REMEDIATION_PASS_STAGES:
                node_obj["remediation_passes"] = get_stage_remediation_passes(stage_id)

            # Evaluate gate/review verdicts BEFORE marking downstream stages ready (prevents FAIL/BLOCKED auto-handoffs)
            md = parse_review_stage_substeps(effective_dir, orch_dir, version, node_obj, known_tags=git_tags)
            if st == "completed" and not stage_running:
                verdict_failed = False
                sub_by_id = {s["id"]: s for s in (md.get("substeps") or []) if isinstance(s, dict) and s.get("id")}
                if stage_id == "STAGE1-GATES":
                    verdict_failed = any(
                        isinstance(g, dict) and g.get("decision") in ("FAIL", "BLOCKED")
                        for g in (md.get("gates") or [])
                    )
                elif stage_id == "REVIEW-DESIGN":
                    verdict_failed = (sub_by_id.get("review-doc") or {}).get("status") == "failed"
                elif stage_id == "REVIEW-ART":
                    verdict_failed = (
                        (sub_by_id.get("likeness") or {}).get("status") == "failed"
                        or (sub_by_id.get("provenance") or {}).get("status") == "failed"
                    )
                elif stage_id == "CODE-REVIEW":
                    verdict_failed = (
                        (sub_by_id.get("verdict") or {}).get("status") == "failed"
                        or (sub_by_id.get("gates") or {}).get("status") == "failed"
                    )
                if stage_id != "RELEASE-LOCK":
                    # Require an affirmative verdict in THIS log, not just a
                    # zero exit, inferred substep status or a previous report.
                    text = _read_latest_run_log(orch_dir, runs).replace("*", "").replace("`", "")
                    structured_verdicts = re.findall(
                        r"(?im)^\s*(?:[-*]\s+)?(?:overall|verdict|decision|result|final\s+verdict)\s*:\s*"
                        r"(PASS|FAIL|BLOCKED|APPROVED|CHANGES APPLIED|REJECTED)\b",
                        text,
                    )
                    standalone_verdicts = re.findall(
                        r"(?im)^\s*(PASS|FAIL|BLOCKED|APPROVED|CHANGES APPLIED|REJECTED)\s*$",
                        text,
                    )
                    verdicts = structured_verdicts or standalone_verdicts
                    allowed = {"APPROVED", "CHANGES APPLIED"} if stage_id == "CODE-REVIEW" else {"PASS"}
                    if stage_id == "STAGE1-GATES" and not verdicts and (md.get("gates") or []):
                        gate_decs = [str(g.get("decision") or "").upper() for g in md["gates"] if isinstance(g, dict)]
                        if gate_decs and all(d == "PASS" for d in gate_decs):
                            verdicts = ["PASS"]
                    verdict_failed |= not verdicts or verdicts[-1].upper() not in allowed
                    # For non-remediation stages (STAGE1-GATES, CODE-REVIEW), reject any earlier FAIL/BLOCKED
                    # unless a later structured verdict supersedes it during an in-stage remediation pass.
                    if stage_id not in REVIEW_REMEDIATION_PASS_STAGES:
                        if structured_verdicts:
                            verdict_failed |= structured_verdicts[-1].upper() in {"BLOCKED", "FAIL", "REJECTED"}
                        else:
                            verdict_failed |= any(v.upper() in {"BLOCKED", "FAIL", "REJECTED"} for v in verdicts)
                    if stage_id == "CODE-REVIEW":
                        rem_matches = re.findall(r"(?i)Remaining Findings\s*:\s*(\d+)", text)
                        if rem_matches and int(rem_matches[-1]) > 0:
                            verdict_failed = True
                if verdict_failed:
                    st = "failed"
                    node_obj["status"] = st
                    md = parse_review_stage_substeps(effective_dir, orch_dir, version, node_obj, known_tags=git_tags)

            node_obj["substeps"] = md["substeps"]
            node_obj["stage_details"] = md
            if st == "completed" and latest:
                review_runs[stage_id] = latest
            node_status_map[stage_id] = st
            return node_obj

        next_group_idx = max(
            (int(n.get("group_index") or 0) for n in nodes if not n.get("attached_to")),
            default=len(spec_groups),
        ) + 1
        review_nodes: list[dict[str, Any]] = []
        stage1_ids: list[str] = []

        if pipeline["has_quality_gates"]:
            review_nodes.append(
                build_stage_node(
                    "STAGE1-GATES",
                    "Deterministic Quality Gates",
                    "Orchestrator",
                    f"Stage 1: deterministic quality gate sweep on integrated {version}-impl commit.",
                    leaf_ticket_ids,
                    next_group_idx,
                    "Stage 1: Gates & Visual Review" if (pipeline["has_design_review"] or pipeline["has_art_review"]) else "Stage 1: Quality Gates",
                    True,
                    f"{version}-impl",
                    all_impl_done,
                )
            )
            stage1_ids.append("STAGE1-GATES")

        if pipeline["has_design_review"]:
            review_nodes.append(
                build_stage_node(
                    "REVIEW-DESIGN",
                    "Designer Visual Review",
                    "Designer",
                    f"Stage 1 (Parallel): visual review of {version} candidate outputs.",
                    leaf_ticket_ids,
                    next_group_idx,
                    "Stage 1: Gates & Visual Review",
                    True,
                    f"{version}-impl",
                    all_impl_done,
                )
            )
            stage1_ids.append("REVIEW-DESIGN")

        if pipeline["has_art_review"]:
            review_nodes.append(
                build_stage_node(
                    "REVIEW-ART",
                    "Cold Art Reviewer",
                    "Art Reviewer",
                    "Stage 1 (Parallel, Read-Only): independent likeness, framing & provenance review.",
                    leaf_ticket_ids,
                    next_group_idx,
                    "Stage 1: Gates & Visual Review",
                    True,
                    f"{version}-impl",
                    all_impl_done,
                )
            )
            stage1_ids.append("REVIEW-ART")

        prev_ids = stage1_ids or leaf_ticket_ids
        prev_done = all_impl_done and all(sid in review_runs for sid in stage1_ids)
        if stage1_ids:
            next_group_idx += 1

        if pipeline["has_code_review"]:
            review_nodes.append(
                build_stage_node(
                    "CODE-REVIEW",
                    f"Independent Code Reviewer ({version})",
                    "Code Reviewer",
                    f"Stage 2: single-pass independent code review across integrated {version}-impl diff.",
                    prev_ids,
                    next_group_idx,
                    "Stage 2: Code Review",
                    False,
                    f"{version}-impl-code-review",
                    prev_done,
                )
            )
            prev_ids = ["CODE-REVIEW"]
            prev_done = prev_done and "CODE-REVIEW" in review_runs
            next_group_idx += 1

        release_branch = str(pipeline_state.get("branch") or f"{version}-spec")
        if release_branch in ("main", "master"):
            release_branch = f"{version}-spec"
        review_nodes.append(
            build_stage_node(
                "RELEASE-LOCK",
                "Final Verification & Release Gate",
                "Orchestrator",
                f"Final verification sweep & baseline/release lock for {version}.",
                prev_ids,
                next_group_idx,
                "Release Gate",
                False,
                release_branch,
                prev_done,
            )
        )

        nodes.extend(review_nodes)
        for rn in review_nodes:
            for dep in rn["depends_on"]:
                edges.append({
                    "from": dep,
                    "to": rn["id"],
                    "active": rn["status"] in ("running", "ready") and node_status_map.get(dep) in done_states,
                    "done": rn["status"] in done_states and node_status_map.get(dep) in done_states,
                })

    # Null exit is not liveness. Match the dispatch, not the (often reused) attempt number.
    for n in nodes:
        stage = (pipeline_state.get("stages") or {}).get(n["id"]) or {}
        current = n.get("active_meta") or n.get("live") or (stage if stage.get("status") == "running" else {})
        pid = current.get("pid")
        live_id = current.get("run_id") if (
            n["status"] == "running" and type(pid) is int and pid > 0 and pid_alive(pid)
        ) else None
        runs = n.get("runs") or []
        live_run = next((r for r in reversed(runs) if live_id and r["run_id"] == live_id), None)
        for number, run in enumerate(runs, 1):
            run["dispatch_number"] = number
            run["is_live"] = bool(
                run is live_run and run["exit_code"] is None and not run.get("completed_utc")
                and (run.get("pid") is None or run["pid"] == pid)
            )

    # Ensure every attached remediation inherits its parent node's column group metadata
    parent_by_id = {pn["id"]: pn for pn in nodes}
    for n in nodes:
        parent_id = n.get("attached_to")
        if parent_id and parent_id in parent_by_id:
            pnode = parent_by_id[parent_id]
            n["group_index"] = pnode["group_index"]
            n["group_name"] = pnode["group_name"]
            n["parallel"] = pnode["parallel"]

    # Attach live gate/verification/review sub-steps to every pipeline stage node
    ticket_nodes_all = [n for n in nodes if n["kind"] == "ticket"]
    for n in nodes:
        if n["id"] == "SOFTWARE-ARCHITECT":
            continue
        if n["id"] == "ORCHESTRATOR":
            od = parse_orchestrator_substeps(watchdog_health, ticket_nodes_all, node_status_map, n["status"])
            n["substeps"] = od["substeps"]
            n["stage_details"] = od
        elif n["kind"] == "ticket":
            td = parse_ticket_substeps(orch_dir, n)
            n["substeps"] = td["substeps"]
            n["stage_details"] = td
        elif n["kind"] == "milestone" and not n.get("stage_details"):
            md = parse_review_stage_substeps(effective_dir, orch_dir, version, n, known_tags=git_tags)
            n["substeps"] = md["substeps"]
            n["stage_details"] = md

    _apply_remediation_rollup(ticket_nodes_all)

    # Activity timeline
    timeline: list[dict[str, Any]] = []
    # Historical merges can outlive dispatch files. Don't recreate runnable nodes or infer a reset.
    historical_merges = {}
    for branch, merge in impl_merge_by_branch.items():
        prefix = f"{version}-impl-"
        tid = branch.removeprefix(prefix)
        if not branch.startswith(prefix) or tid in parent_by_id or not re.match(r"^(REM\d*|QG-FIX|CR-FIX)-", tid):
            continue
        historical_merges[tid] = merge["sha"]
        timeline.append({
            "time": datetime.datetime.fromtimestamp(merge["epoch"], datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "type": "merge", "ticket": tid, "message": f"{tid} merge {merge['sha']} — dispatch unavailable",
        })
    reset_history = []
    for line in safe_read_tail(orch_dir / version / "monitor-resets.jsonl", max_lines=100).splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or not all(isinstance(entry.get(k), str) for k in ("ticket_id", "run_id", "reset_utc")):
            continue
        reset_history.append(entry)
        timeline.append({"time": entry["reset_utc"], "type": "reset", "ticket": entry["ticket_id"],
                         "message": f"Reset {entry['ticket_id']} — dispatch {entry['run_id']} removed"})
    for sup in superseded_tickets:
        if sup.get("completed_utc"):
            replacers = ", ".join(sup.get("superseded_by") or [])
            timeline.append({
                "time": sup["completed_utc"],
                "type": "superseded",
                "ticket": sup["id"],
                "role": sup.get("role_key", ""),
                "message": f"{sup['id']} superseded by {replacers}",
            })
    for r in all_runs:
        if r.get("dispatch_utc"):
            att = f", dispatch #{r['dispatch_number']}" if r.get("dispatch_number") else ""
            if r.get("attempt"):
                att += f", reported attempt {r['attempt']}"
            timeline.append({
                "time": r["dispatch_utc"],
                "type": "dispatch",
                "ticket": r["ticket_id"],
                "role": r.get("role", ""),
                "model": r.get("model", ""),
                "message": f"Dispatched {r['ticket_id']} ({r.get('role') or 'agent'}{att})",
            })
        if r.get("completed_utc"):
            ok = r.get("exit_code") == 0
            dur = f" in {r['duration_sec']}s" if r.get("duration_sec") is not None else ""
            reason_note = " (output token limit)" if (not ok and r.get("output_truncated")) else ""
            latest_for_tid = (runs_by_ticket.get(r["ticket_id"]) or [None])[-1]
            merged_note = (
                " — verified merged"
                if (not ok and latest_for_tid is r and node_status_map.get(r["ticket_id"]) == "merged")
                else ""
            )
            timeline.append({
                "time": r["completed_utc"],
                "type": "complete" if (ok or bool(merged_note)) else "fail",
                "ticket": r["ticket_id"],
                "role": r.get("role", ""),
                "model": r.get("model", ""),
                "message": f"{r['ticket_id']} exited with code {r.get('exit_code')}{dur}{reason_note}{merged_note}",
            })
    timeline.sort(key=lambda e: e["time"], reverse=True)

    health_lines = [l for l in safe_read_tail(orch_dir / "health.log", max_lines=40).splitlines() if l.strip()]
    raw_alert_lines = [l for l in safe_read_tail(orch_dir / "alerts.log", max_lines=160).splitlines() if l.strip()]
    # Filter out untimestamped PRE_KILL_DIAGNOSTICS continuation blobs (e.g. 219KB GIT_STATUS lines)
    # and cap individual alert lines so neither /api/state nor Overseer prompts ever explode in size.
    alert_lines: list[str] = []
    for raw_al in raw_alert_lines:
        stripped = raw_al.strip()
        if raw_al[:1].isspace() and re.match(
            r"^(?:PROC\s+pid=|WIN\[|GIT_STATUS:|LOG_TAIL:|={3,}|Ticket ID:|Run ID:|Profile:|Worktree:|Branch:|Base SHA:|Dispatch UTC:)",
            stripped,
        ):
            continue
        if len(stripped) > 280:
            stripped = stripped[:277] + "..."
        alert_lines.append(stripped)

    ticks: list[dict[str, Any]] = []
    for hl in health_lines:
        m = TICK_LOG_RE.match(hl)
        if m:
            ticks.append({
                "time": m.group(1),
                "seq": int(m.group(2)),
                "active": int(m.group(3)),
                "win": int(m.group(4)),
                "crash": int(m.group(5)) if m.group(5) is not None else 0,
                "tick_ms": int(m.group(6)),
                "win_probe_ok": (m.group(7) != "False") if m.group(7) is not None else True,
            })

    previews: list[str] = []
    preview_dir = ver_log_dir / "previews"
    if preview_dir.is_dir():
        previews = [str(p.relative_to(orch_dir)) for p in sorted(preview_dir.glob("*.png"))]

    ticket_nodes = [n for n in nodes if n["kind"] == "ticket"]
    summary = {
        "total": len(ticket_nodes),
        "running": sum(1 for n in ticket_nodes if n["status"] == "running"),
        "completed": sum(1 for n in ticket_nodes if n["status"] in ("completed", "merged")),
        "ready": sum(1 for n in ticket_nodes if n["status"] == "ready"),
        "blocked": sum(1 for n in ticket_nodes if n["status"] == "blocked"),
        "failed": sum(1 for n in ticket_nodes if n["status"] == "failed"),
        "next_wave": len(dag_plan.get("next_wave", [])),
    }

    proj_name = project_name_override or (effective_dir.name if has_local else (gh_slug.split("/")[-1] if gh_slug else project_id))
    payload = {
        "server_time_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "project": {
            "id": project_id,
            "name": proj_name,
            "display_name": gh_slug or proj_name,
            "path": str(effective_dir) if has_local else "",
            "orch_dir": str(orch_dir) if has_local else "",
            "github_slug": gh_slug or "",
            "github_url": github_url or (f"https://github.com/{gh_slug}" if gh_slug else ""),
            "local_cloned": has_local,
            "version": version,
            "versions": versions if version_source == "github" else (versions or [version]),
            "version_source": version_source,
            "version_meta": gh_snapshot.get("version_meta") or {},
            "spec_path": str(spec_path) if spec_path else None,
        },
        "summary": summary,
        "watchdog": status_json,
        "watchdog_health": watchdog_health,
        "pipeline": pipeline,
        "audits": collect_audit_pipeline_state(effective_dir, orch_dir, nodes) if has_local else {
            "has_perf_auditor": False,
            "has_art_auditor": False,
            "has_perf_harness": False,
            "perf_branch_hint": "",
            "reports": [],
            "latest_profile": None,
            "medium_debt": [],
            "total_medium_debt": 0,
            "recent_runs": [],
        },
        "pipeline_state": pipeline_state,
        "role_defaults": role_defaults,
        "run_overrides": run_overrides,
        "automation": get_automation_snapshot(),
        "overseer": get_overseer_snapshot(
            project_id=project_id,
            project_dir=effective_dir if has_local else None,
            orch_dir=orch_dir if has_local else None,
            version=version,
        ),
        "token_summary": collect_token_telemetry(orch_dir if has_local else None, version),
        "github_prs": gh_snapshot,
        "dag_plan": {
            "next_wave": [w.get("ticket_id") for w in dag_plan.get("next_wave", [])],
            "spec_same_group_overlaps": dag_plan.get("spec_same_group_overlaps", []),
            "spec_dag_incomparable_overlaps": dag_plan.get("spec_dag_incomparable_overlaps", []),
            "active_hardware_busy": dag_plan.get("active_hardware_busy", False),
        },
        "ticks": ticks,
        "alerts": alert_lines[-20:][::-1],
        "processes": live_processes,
        "worktrees": worktrees,
        "groups": spec_groups,
        "nodes": nodes,
        "edges": edges,
        "timeline": timeline[:40],
        "superseded_tickets": superseded_tickets,
        "reset_history": reset_history,
        "historical_merges": historical_merges,
        "previews": previews,
    }

    return payload


def _get_ps_tree_rows() -> list[dict[str, Any]]:
    """Snapshot all visible processes (pid, ppid, cpu, etime, args) for child-tree tracing."""
    out = run_cmd(["ps", "-eo", "pid,ppid,pcpu,etime,args"], timeout=3.0)
    rows: list[dict[str, Any]] = []
    for line in out.splitlines()[1:]:
        parts = line.strip().split(None, 4)
        if len(parts) < 5:
            continue
        pid_s, ppid_s, cpu_s, etime, args = parts
        if not pid_s.isdigit():
            continue
        try:
            cpu_val = float(cpu_s)
        except ValueError:
            cpu_val = 0.0
        rows.append({
            "pid": int(pid_s),
            "ppid": int(ppid_s) if ppid_s.isdigit() else 0,
            "cpu": cpu_val,
            "etime": etime,
            "args": args,
        })
    return rows


def _extract_ticket_id(text: str) -> str:
    m = re.search(r"\b((?:ARCH|TASK|REM\d*)-[A-Z0-9-]+)\b", text or "", re.IGNORECASE)
    return m.group(1).upper() if m else ""


def _describe_command_human(cmd: str, is_overseer: bool = False) -> tuple[str, str] | None:
    """Translate a raw subprocess command into (human_summary, category), or None for noisy wrappers."""
    raw = " ".join((cmd or "").strip().split())
    if not raw:
        return None
    low = raw.lower()

    # Skip internal runtime wrappers that don't tell the user what work is happening
    if (
        re.fullmatch(r"(?:/\S+/)?(?:pi|sh|bash|zsh)", low)
        or "agy acp" in low
        or "pi-profile " in low
        or "pipeline.py stage-start" in low
        or re.match(r"^(?:/bin/)?(?:sh|bash)\s+-c\s+git-lfs\s+filter-process", low)
    ):
        return None

    ticket = _extract_ticket_id(raw)
    ticket_suffix = f" for {ticket}" if ticket else ""

    # Only a standalone, recognized query is evidence of inspection. A path or
    # `git status` inside a shell script says nothing about its other actions.
    if is_overseer and re.fullmatch(
        r"(?:/\S+/)?(?:git status|ps (?:aux|-ef)|(?:cat|tail|head) [\w./-]+(?:\.log|\.json))(?: [\w./=-]+)*", low
    ):
        return ("Inspecting pipeline status (read-only command observed)", "inspect")

    if "git worktree add" in low or "git worktree prune" in low:
        branch_m = re.search(r"git\s+worktree\s+add\s+\S+\s+([A-Za-z0-9._/-]+)", raw)
        branch = branch_m.group(1) if branch_m else ""
        if not ticket and branch:
            ticket = _extract_ticket_id(branch)
            ticket_suffix = f" for {ticket}" if ticket else ""
        br_txt = f" ({branch})" if branch else ""
        lfs_txt = " and pulling Git LFS assets" if "lfs pull" in low else ""
        action = "Rebuilding" if "rm -rf" in low or "prune" in low else "Creating"
        return (f"{action} git worktree{ticket_suffix}{br_txt}{lfs_txt}", "git")

    if "git-lfs" in low or "git lfs" in low:
        return (f"Downloading Git LFS assets{ticket_suffix}", "git")

    if "build.bat" in low or "unrealbuildtool" in low or "msbuild" in low or "cl.exe" in low:
        target_m = re.search(r"build\.bat\s+([A-Za-z0-9_]+)", raw, re.IGNORECASE)
        target = f" ({target_m.group(1)})" if target_m else ""
        return (f"Compiling Unreal Engine C++ target{target}{ticket_suffix}", "build")

    if "unrealeditor-cmd" in low or "run_ue_steps.py" in low or "run_playtests.py" in low:
        if "playtest" in low:
            return (f"Running Unreal Engine automated playtests{ticket_suffix}", "test")
        return (f"Running Unreal Engine editor automation steps{ticket_suffix}", "build")

    if "sync_win_mirror" in low or "robocopy" in low or "rsync" in low:
        return (f"Syncing workspace files to the Windows build mirror{ticket_suffix}", "sync")

    if "dispatch.py" in low:
        if "verify-deferred" in low:
            return (f"Running deferred build/verification{ticket_suffix}", "verify")
        if "merge" in low:
            return (f"Merging completed work{ticket_suffix}", "git")
        return (f"Dispatching sub-agent work{ticket_suffix}", "dispatch")

    if "blender" in low or "build_all_meshes.py" in low or "pack_pbr_maps.py" in low or "render_contact_sheets.py" in low:
        if "contact_sheets" in low:
            return (f"Rendering visual contact sheets{ticket_suffix}", "art")
        if "pack_pbr" in low:
            return (f"Packing PBR texture maps{ticket_suffix}", "art")
        return (f"Generating 3D meshes and art assets in Blender{ticket_suffix}", "art")

    if any(tok in low for tok in ("run_gates.py", "verify-all.sh", "pytest", "unittest", "node --test", "npm test")):
        return (f"Running automated tests and quality gates{ticket_suffix}", "test")

    if re.search(r"\bgit merge(?:\s|$)", low):
        return (f"Merging branch changes{ticket_suffix}", "git")
    if "git rebase" in low:
        return (f"Rebasing branch{ticket_suffix}", "git")
    if "git push" in low:
        return (f"Pushing commits to GitHub{ticket_suffix}", "git")
    if "git commit" in low:
        return (f"Committing changes{ticket_suffix}", "git")
    if "git reset" in low:
        return (f"Checking out / resetting git files{ticket_suffix}", "git")
    if "gh pr " in low:
        return (f"Updating or checking GitHub pull request{ticket_suffix}", "command")
    if not is_overseer and ("git status" in low or "git diff" in low or "git log" in low):
        return (f"Inspecting repository status and changes{ticket_suffix}", "inspect")

    short = raw if len(raw) <= 110 else raw[:107] + "..."
    return (f"Running command: {short}", "command")


def _collect_descendant_activities(
    root_pids: set[int],
    ps_rows: list[dict[str, Any]],
    is_overseer: bool = False,
) -> list[dict[str, str]]:
    """Walk descendant processes of root_pids and return deduplicated human-readable step items."""
    if not root_pids:
        return []
    children_by_ppid: dict[int, list[dict[str, Any]]] = {}
    by_pid: dict[int, dict[str, Any]] = {}
    for row in ps_rows:
        pid = int(row.get("pid") or 0)
        ppid = int(row.get("ppid") or 0)
        by_pid[pid] = row
        children_by_ppid.setdefault(ppid, []).append(row)

    visited: set[int] = set()
    queue: list[int] = [p for p in root_pids if p > 1 and p in by_pid]
    descendants: list[dict[str, Any]] = []
    while queue:
        cur = queue.pop(0)
        if cur in visited:
            continue
        visited.add(cur)
        if cur in by_pid:
            descendants.append(by_pid[cur])
        for child in children_by_ppid.get(cur, []):
            cpid = int(child.get("pid") or 0)
            if cpid and cpid not in visited:
                queue.append(cpid)

    steps: list[dict[str, str]] = []
    seen_labels: set[str] = set()
    for row in descendants:
        args = str(row.get("args") or "")
        described = _describe_command_human(args, is_overseer=is_overseer)
        if not described:
            continue
        label, category = described
        if label in seen_labels:
            continue
        seen_labels.add(label)
        short_raw = args if len(args) <= 180 else args[:177] + "..."
        steps.append({
            "summary": label,
            "category": category,
            "pid": str(row.get("pid") or ""),
            "etime": str(row.get("etime") or ""),
            "raw": short_raw,
        })
    # Classify the whole snapshot before limiting the number of displayed rows.
    return steps


def _extract_log_blocker_hint(orch_dir: Path | None, rel_path: str | None) -> str:
    """Extract a concise human-readable blocker line from the tail of a stage log, if present."""
    if not orch_dir or not rel_path:
        return ""
    try:
        target = (orch_dir / rel_path).resolve()
        if not str(target).startswith(str(orch_dir.resolve()) + os.sep) or not target.is_file():
            return ""
        text = target.read_text(encoding="utf-8", errors="replace")[-6000:]
    except OSError:
        return ""
    for pattern in (
        r"(?:Environmental Blocker|Blocker)\s*[—:-]\s*([^\n]+)",
        r"Action Required[^:\n]*:\s*([^\n]+)",
        r"SDK validation failed:\s*([^\n]+)",
    ):
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            cleaned = re.sub(r"[*`]+", "", m.group(1)).strip()
            return cleaned[:220]
    return ""


def _humanize_duration(sec: int | float | None) -> str:
    if sec is None:
        return ""
    s = max(0, int(sec))
    if s < 60:
        return f"{s}s"
    m, rem = divmod(s, 60)
    if m < 60:
        return f"{m}m {rem}s"
    h, m = divmod(m, 60)
    return f"{h}h {m}m"


def build_pipeline_activity_summary(
    state: dict[str, Any],
    orch_dir: Path | None = None,
    ps_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a plain-English, zero-token live briefing of what the pipeline and overseer are doing."""
    proj = state.get("project") or {}
    version = str(proj.get("version") or "")
    proj_name = str(proj.get("display_name") or proj.get("name") or proj.get("id") or "Project")
    nodes = state.get("nodes") or []
    pipeline_state = state.get("pipeline_state") or {}
    overseer = state.get("overseer") or {}
    watchdog_health = state.get("watchdog_health") or {}
    alerts = state.get("alerts") or []

    rows = ps_rows if ps_rows is not None else _get_ps_tree_rows()

    # 1. Identify active work (running stages/tickets) and trace their live child commands
    active_work: list[dict[str, Any]] = []
    for n in nodes:
        if n.get("status") != "running":
            continue
        nid = str(n.get("id") or "")
        role_key = str(n.get("role_key") or "")
        title = str(n.get("title") or nid)
        live = n.get("live") or {}
        runs = n.get("runs") or []
        latest_run = runs[-1] if runs else {}

        # Only follow this run's recorded PID. Role, version and repository
        # names can all be shared by unrelated checkouts on the same host.
        active = n.get("active_meta") or {}
        stage = (pipeline_state.get("stages") or {}).get(nid) or {}
        anchor = active if active.get("pid") else live
        if not anchor.get("pid") and stage.get("status") == "running":
            anchor = stage
        pid = anchor.get("pid")
        if not pid and nid == "ORCHESTRATOR" and pipeline_state.get("status") == "running" and (
            stage.get("status") == "running" or str(pipeline_state.get("phase") or "").upper() == nid
        ):
            pid = pipeline_state.get("runner_pid")
        run_id = active.get("run_id") or latest_run.get("run_id")
        if run_id and anchor.get("run_id") not in (None, "", run_id):
            pid = None
        root_pids = {int(pid)} if str(pid).isdigit() else set()
        steps = _collect_descendant_activities(root_pids, rows)[:6]
        elapsed_sec = live.get("elapsed_sec") if isinstance(live, dict) else None
        if elapsed_sec is None and latest_run.get("dispatch_utc"):
            dts = parse_iso_utc(latest_run.get("dispatch_utc"))
            if dts is not None:
                elapsed_sec = max(0, int(time.time() - dts))

        if steps:
            primary_action = steps[0]["summary"]
        else:
            primary_action = "Activity unknown (no matching command observed)"

        active_work.append({
            "id": nid,
            "kind": str(n.get("kind") or "ticket"),
            "title": title,
            "role": str(n.get("owner") or role_key or "Agent"),
            "branch": str(n.get("branch") or ""),
            "elapsed": _humanize_duration(elapsed_sec),
            "what_it_is_doing": primary_action,
            "current_steps": steps,
            "log_rel_path": latest_run.get("rel_path") or "",
        })

    # 2. Translate Overseer state into plain English
    ov_status = str(overseer.get("status") or "sleeping")
    ov_busy = bool(overseer.get("busy"))
    ov_pid = int(overseer["pid"]) if str(overseer.get("pid")).isdigit() else 0
    ov_trigger = str(overseer.get("active_trigger") or "")
    ov_elapsed = _humanize_duration(overseer.get("elapsed_sec")) if ov_busy else ""
    ov_steps = _collect_descendant_activities({ov_pid} if ov_pid else set(), rows, is_overseer=True) if ov_busy else []

    trigger_map = {
        "anomaly:watchdog_alert": "a watchdog alert",
        "anomaly:stage_failed": "a failed pipeline stage",
        "anomaly:failed_stage": "a failed pipeline stage",
        "anomaly:stage_truncated": "a truncated agent output",
        "anomaly:truncated_output": "a truncated agent output",
        "anomaly:stalled_stage": "a stalled stage",
        "anomaly:missed_handoff": "a missed stage handoff",
        "anomaly:dead_pid": "a dead worker process",
        "anomaly:watchdog_unhealthy": "an unhealthy watchdog daemon",
        "anomaly:release_waiting_merge": "a completed release awaiting PR merge",
        "manual_check": "a manual check request",
        "periodic_health_check": "a scheduled health check-in",
        "periodic_checkin": "a scheduled health check-in",
    }
    trigger_human = trigger_map.get(ov_trigger, ov_trigger.replace("_", " ") if ov_trigger else "")

    is_read_only_inspection = bool(ov_steps) and all(s["category"] == "inspect" for s in ov_steps)
    if ov_busy:
        ov_summary = f"Current turn: {trigger_human or 'trigger unknown'} ({ov_elapsed or 'just started'}). "
        changes = [s for s in ov_steps if s["category"] in ("git", "dispatch", "sync")]
        if changes:
            ov_badge = "Intervening"
            ov_summary += changes[0]["summary"]
        elif is_read_only_inspection:
            ov_badge = "Inspecting (read-only)"
            ov_summary += "Only inspection commands observed in this snapshot."
        else:
            ov_badge = "Activity unknown"
            ov_summary += "Current activity cannot be determined from the process snapshot."
    elif ov_status == "awake":
        ov_badge = "Watching (idle)"
        ov_summary = "Awake and monitoring the pipeline at zero token cost; will only run a turn if an anomaly occurs."
    else:
        ov_badge = "Sleeping"
        ov_summary = "Asleep — not actively monitoring this run."

    ov_findings = str(overseer.get("last_summary") or "").strip()
    if ov_findings.startswith("(Overseer exited with code -9"):
        ov_findings = ""

    overseer_info = {
        "status": ov_status,
        "busy": ov_busy,
        "badge": ov_badge,
        "summary": ov_summary,
        "trigger_human": trigger_human,
        "is_read_only_inspection": is_read_only_inspection,
        "current_steps": ov_steps[:6],
        "last_findings": ov_findings[:320],
        "log_rel_path": str(overseer.get("log_rel_path") or ""),
    }

    # 3. Progress & Up Next
    ticket_nodes = [n for n in nodes if n.get("kind") == "ticket"]
    total_tasks = len(ticket_nodes)
    done_tasks = sum(n.get("status") in ("completed", "merged") for n in ticket_nodes)
    ready_nodes = [n for n in ticket_nodes if n.get("status") == "ready"]
    unmerged_completed = [n for n in ticket_nodes if n.get("status") == "completed"]
    blocked_nodes = [n for n in ticket_nodes if n.get("status") in ("blocked", "pending")]
    failed_nodes = [n for n in nodes if n.get("status") == "failed"]
    pct = int(round((done_tasks / total_tasks) * 100)) if total_tasks > 0 else 0

    up_next: list[str] = []
    if unmerged_completed:
        ids = ", ".join(str(n.get("id")) for n in unmerged_completed[:3])
        up_next.append(f"Verify & merge completed ticket(s): {ids}")
    if ready_nodes:
        ids = ", ".join(str(n.get("id")) for n in ready_nodes[:4])
        up_next.append(f"Ready to start next: {ids}")
    if blocked_nodes:
        ids = ", ".join(str(n.get("id")) for n in blocked_nodes[:4])
        more = f" (+{len(blocked_nodes) - 4} more)" if len(blocked_nodes) > 4 else ""
        up_next.append(f"Waiting tickets: {ids}{more}")
    post_milestones = [n for n in nodes if n.get("kind") == "milestone" and n.get("status") not in ("completed", "merged")]
    if post_milestones:
        parallel_ids = {"STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART"}
        reviews = [str(n["id"]) for n in post_milestones if n["id"] in parallel_ids]
        gates = [str(n["id"]) for n in post_milestones if n["id"] not in parallel_ids]
        if reviews:
            gates.insert(0, "Parallel: " + " + ".join(reviews) if len(reviews) > 1 else reviews[0])
        up_next.append("Remaining release gates: " + " → ".join(gates))

    # 4. Blockers & Warnings
    blockers: list[dict[str, str]] = []
    for fn in failed_nodes:
        reason = str(fn.get("exit_reason") or fn.get("block_reason") or "exited with an error")
        blockers.append({
            "severity": "error",
            "title": f"{fn.get('id')} failed",
            "detail": reason,
        })
    for tn in ticket_nodes:
        if tn.get("status") not in ("completed", "merged"):
            continue
        steps = {s["id"]: s for s in tn.get("substeps") or (tn.get("stage_details") or {}).get("substeps") or []}
        checks = [steps.get(k) or {"detail": f"{k} unknown"} for k in ("verify", "gates")]
        outstanding = [s for s in checks if s.get("status") != "completed"]
        if outstanding:
            failed = any(s.get("status") == "failed" for s in outstanding)
            blockers.append({
                "severity": "error" if failed else "warning",
                "title": f"{tn.get('id')} {tn['status']} — verification {'failed' if failed else 'unknown'}",
                "detail": " · ".join(str(s.get("detail") or "Missing check evidence") for s in outstanding),
            })
    for tn in nodes:
        if tn.get("output_truncated") and tn.get("status") != "merged":
            blockers.append({
                "severity": "warning",
                "title": f"{tn.get('id')} hit output token limit",
                "detail": "Its output was truncated and may need a resume or retry.",
            })

    orch_node = next((n for n in nodes if n.get("id") == "ORCHESTRATOR"), None)
    remaining_work = len(ready_nodes) + len(blocked_nodes) + len(unmerged_completed)
    if pipeline_state.get("status") == "blocked":
        blockers.insert(0, {"severity": "error", "title": "Orchestrator blocked",
                            "detail": pipeline_state.get("owner_action") or pipeline_state.get("error") or "Check the latest dispatch."})
    elif orch_node and orch_node.get("status") == "completed" and remaining_work > 0 and not active_work:
        orch_runs = orch_node.get("runs") or []
        orch_log = orch_runs[-1].get("rel_path") if orch_runs else ""
        hint = _extract_log_blocker_hint(orch_dir, orch_log)
        detail = hint or f"Orchestrator stopped with exit code 0 while {remaining_work} task(s) are still unfinished."
        blockers.append({
            "severity": "warning",
            "title": "Orchestrator paused early with unfinished tasks",
            "detail": detail,
        })

    pre_exec_non_watchdog = {"PRODUCT-MANAGER", "PM-COLD-REVIEW", "SOFTWARE-ARCHITECT", "ARCHITECT-COLD-REVIEW"}
    active_exec_work = [w for w in active_work if w.get("id") not in pre_exec_non_watchdog]
    if active_exec_work and watchdog_health.get("degraded"):
        blockers.append({"severity": "warning", "title": "Watchdog telemetry degraded",
                         "detail": ", ".join(watchdog_health.get("degraded_reasons") or []) or "Heartbeat exceeded polling interval"})
    if active_exec_work and not watchdog_health.get("healthy"):
        blockers.append({
            "severity": "warning",
            "title": "Watchdog is not healthy",
            "detail": str(watchdog_health.get("reason") or watchdog_health.get("state") or "offline"),
        })

    now_epoch = time.time()
    wd_status = state.get("watchdog") if isinstance(state.get("watchdog"), dict) else {}
    wd_updated_ts = parse_iso_utc(wd_status.get("updated_utc")) if wd_status else None
    wd_crash_empty = bool("crash_dialogs" in wd_status and not wd_status.get("crash_dialogs"))
    for line in alerts[:5]:
        sline = str(line)
        if "WARN_PROBE_TIMEOUT" in sline:
            continue
        if re.search(r"(?:_|\b)(?:RESOLVED|CLEARED|RECOVERED)\b", sline, re.I):
            continue
        ver_m = re.search(r"\bversion=([^\s]+)", sline)
        if ver_m and version and ver_m.group(1) != version:
            continue
        stamp_m = re.match(r"^(\d{4}-\d\d-\d\dT\S+)\s+", sline)
        if stamp_m:
            ts = parse_iso_utc(stamp_m.group(1))
            if ts is not None and (now_epoch - ts) > 7200.0:
                continue
            if "CRASH_DIALOG_DETECTED" in sline and wd_crash_empty and wd_updated_ts and ts and wd_updated_ts > ts:
                continue
        if re.search(r"\b(?:ALERT_PATTERN|STALL_TIMEOUT|LIVELOCK|CRASH_DIALOG_DETECTED|PRE_KILL_DIAGNOSTICS|ACP_ENV_BLOCKER|DISK_LOW|LOW_DISK|OOM|ENOSPC)\b", sline):
            blockers.append({
                "severity": "warning",
                "title": "Recent watchdog alert",
                "detail": sline[:200],
            })
            break

    # 5. Recent completed/merged milestones
    recent_milestones: list[str] = []
    for n in reversed(nodes):
        if n.get("status") in ("merged", "completed") and n.get("kind") in ("ticket", "milestone", "pipeline"):
            label = "merged" if n.get("status") == "merged" else "completed"
            recent_milestones.append(f"{n.get('id')} ({label})")
            if len(recent_milestones) >= 6:
                break

    # 6. Top-level human-readable Headline & Narrative
    ver_label = f" {version}" if version else ""
    if active_work:
        lead = active_work[0]
        tone = "attention" if any(b["severity"] == "error" for b in blockers) else "running"
        headline = f"{lead['id']} is actively running{ver_label}"
        extra = f" (+{len(active_work) - 1} other active)" if len(active_work) > 1 else ""
        summary_text = (
            f"{lead['id']} is currently: {lead['what_it_is_doing']}{extra}. "
            f"Ticket progress: {done_tasks} of {total_tasks} done ({pct}%)."
        )
    elif blockers:
        tone = "attention"
        headline = f"Pipeline{ver_label} needs attention"
        summary_text = f"{blockers[0]['title']} — {blockers[0]['detail']}"
    elif total_tasks > 0 and done_tasks >= total_tasks and not post_milestones and not unmerged_completed:
        tone = "completed"
        headline = f"Pipeline{ver_label} is complete"
        summary_text = f"All {total_tasks} tasks and release gates for {proj_name}{ver_label} have finished."
    else:
        tone = "idle"
        headline = f"Pipeline{ver_label} is currently idle"
        summary_text = (
            f"No agents are running right now. {done_tasks} of {total_tasks} tasks are done"
            + (f", with {len(ready_nodes)} ready to run." if ready_nodes else ".")
        )

    return {
        "generated_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "project_id": str(proj.get("id") or ""),
        "project_name": proj_name,
        "version": version,
        "tone": tone,
        "headline": headline,
        "summary": summary_text,
        "progress": {
            "completed": done_tasks,
            "total": total_tasks,
            "running": sum(n.get("status") == "running" for n in ticket_nodes),
            "active_agents": len(active_work),
            "ready": len(ready_nodes),
            "blocked": len(blocked_nodes),
            "failed": sum(n.get("status") == "failed" for n in ticket_nodes),
            "pct": pct,
        },
        "active_work": active_work,
        "overseer": overseer_info,
        "blockers": blockers,
        "up_next": up_next,
        "recent_milestones": recent_milestones,
    }


class MonitorConfig:
    def __init__(
        self,
        explicit_projects: list[Path],
        scan_roots: list[Path],
        explicit_orch_rel: str | None = None,
        github_owner: str | None = None,
        agents_dir: Path | None = None,
    ) -> None:
        self.explicit_projects = explicit_projects
        self.scan_roots = scan_roots
        self.explicit_orch_rel = explicit_orch_rel
        self.github_owner = github_owner
        self.agents_dir = agents_dir
        global _ACTIVE_AGENTS_DIR, _ACTIVE_SCAN_ROOTS
        _ACTIVE_AGENTS_DIR = agents_dir
        _ACTIVE_SCAN_ROOTS = list(scan_roots)

    def get_projects(self) -> list[dict[str, Any]]:
        # Cache project discovery briefly to avoid full scan_roots walks on every HTTP request.
        return _snapshot_future(("projects", self), self._discover_projects, PROJECTS_CACHE_TTL_SEC).result()

    def _discover_projects(self) -> list[dict[str, Any]]:
        owner = self.github_owner
        if owner is None and not self.explicit_projects:
            owner = detect_github_owner()
        return discover_projects(
            self.explicit_projects,
            self.scan_roots,
            self.explicit_orch_rel,
            github_owner=owner,
        )

    def resolve_project(self, requested_id: str | None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        projects = self.get_projects()
        if requested_id:
            for item in projects:
                if item["id"] == requested_id or item.get("github_slug") == requested_id:
                    return item, projects
        return projects[0], projects

    def clone_github_project(self, proj: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        slug = str(proj.get("github_slug") or "").strip()
        if not slug:
            return HTTPStatus.BAD_REQUEST, {"error": "Project has no GitHub slug"}
        repo_name = slug.split("/")[-1]
        if not re.fullmatch(r"[A-Za-z0-9._-]+", repo_name):
            return HTTPStatus.BAD_REQUEST, {"error": f"Invalid repository name: {repo_name}"}
        target_root = self.scan_roots[0] if self.scan_roots else (Path.home() / "Projects")
        target_root.mkdir(parents=True, exist_ok=True)
        dest = (target_root / repo_name).resolve()
        if dest.exists():
            return HTTPStatus.CONFLICT, {"error": f"Destination already exists: {dest}"}
        gh_bin = shutil.which("gh")
        cmd = [gh_bin, "repo", "clone", slug, str(dest)] if gh_bin else ["git", "clone", f"https://github.com/{slug}.git", str(dest)]
        try:
            proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=180, check=False)
        except subprocess.TimeoutExpired:
            return HTTPStatus.GATEWAY_TIMEOUT, {"error": f"Cloning {slug} timed out after 180s."}
        except OSError as exc:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to run clone command: {exc}"}
        if proc.returncode != 0:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": proc.stderr.strip() or proc.stdout.strip() or "Clone failed"}
        with _CACHE_LOCK:
            _CACHE.clear()
        with _GH_REPOS_LOCK:
            _GH_REPOS_CACHE.clear()
        return HTTPStatus.OK, {"cloned": True, "path": str(dest), "slug": slug, "id": proj["id"]}


class MonitorHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


class WorkflowHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    config: MonitorConfig = MonitorConfig([], [])

    def log_message(self, format: str, *args: Any) -> None:
        return

    def send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_file(self, path: Path, head_only: bool = False) -> None:
        if not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return
        mime, _ = mimetypes.guess_type(str(path))
        raw = path.read_bytes()
        if path.name == "index.html":
            html_str = raw.decode("utf-8", errors="replace")
            meta_tag = f'<meta name="csrf-token" content="{CSRF_TOKEN}" />'
            if "</head>" in html_str:
                html_str = html_str.replace("</head>", f"  {meta_tag}\n</head>", 1)
            raw = html_str.encode("utf-8")
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header(
                "Content-Type",
                f"{mime or 'application/octet-stream'}; charset=utf-8"
                if (mime or "").startswith("text/") or mime == "application/javascript"
                else (mime or "application/octet-stream"),
            )
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            if not head_only:
                self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_shared_file(self, raw_rel: str, head_only: bool = False) -> None:
        rel = unquote(raw_rel)
        target = resolve_shared_file_path(rel)
        if target is None:
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return
        ext = target.suffix.lower()
        mime = SHARED_FILE_MIMES.get(ext) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        try:
            raw = target.read_bytes()
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND, "File unreadable")
            return
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Content-Disposition", "inline")
            self.send_header("X-Content-Type-Options", "nosniff")
            if ext in SHARED_SANDBOX_CSP_EXTS:
                self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            if not head_only:
                self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_HEAD(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path.startswith("/files/"):
            self.send_shared_file(path[len("/files/"):], head_only=True)
            return
        if path.startswith("/images/"):
            self.send_shared_file(path[len("/images/"):], head_only=True)
            return
        if path in ("/", "/index.html"):
            self.send_file(APP_DIR / "index.html", head_only=True)
            return
        if path in ("/styles.css", "/app.js", "/persistence-pipeline.js", "/office3d.js", "/office3d-nav.js"):
            self.send_file(APP_DIR / path.lstrip("/"), head_only=True)
            return
        if path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        self.send_response(HTTPStatus.NOT_FOUND)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def _verify_post_security(self) -> tuple[bool, str]:
        token = (self.headers.get("X-CSRF-Token") or "").strip()
        if not token or not secrets.compare_digest(token, CSRF_TOKEN):
            return False, "Missing or invalid X-CSRF-Token"
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            parsed_o = urlparse(origin)
            o_host = (parsed_o.hostname or "").lower()
            allowed_hosts = {"localhost", "127.0.0.1", "::1"}
            for hdr_name in ("Host", "X-Forwarded-Host"):
                raw_h = (self.headers.get(hdr_name) or "").strip()
                if raw_h:
                    first_h = raw_h.split(",")[0].strip()
                    hp = urlparse(f"http://{first_h}")
                    if hp.hostname:
                        allowed_hosts.add(hp.hostname.lower())
            extra_env = os.environ.get("WORKFLOW_ALLOW_ORIGINS", "")
            for tok in extra_env.split(","):
                tok = tok.strip()
                if tok:
                    ep = urlparse(tok if "://" in tok else f"http://{tok}")
                    if ep.hostname:
                        allowed_hosts.add(ep.hostname.lower())
            if o_host not in allowed_hosts:
                return False, f"Forbidden Origin: {origin}"
        return True, ""

    def _read_json_body(self, max_bytes: int = 262144) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            return None
        if length <= 0 or length > max_bytes:
            return None
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _resolve_strict_project(
        self,
        project_id: str | None,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], int, str]:
        proj, projects = self.config.resolve_project(project_id)
        if project_id and project_id != proj["id"]:
            matches = [p for p in projects if p.get("github_slug") == project_id]
            if len(matches) != 1:
                status = HTTPStatus.CONFLICT if matches else HTTPStatus.NOT_FOUND
                return None, projects, status, "Unknown or ambiguous project; select a checkout ID"
            proj = matches[0]
        return proj, projects, HTTPStatus.OK, ""

    def _resolve_orch_file(self, project_id: str | None, rel: str) -> Path | None:
        if not rel:
            return None
        proj, _, err_status, _ = self._resolve_strict_project(project_id)
        if proj is None or err_status != HTTPStatus.OK:
            return None
        if not proj.get("local_cloned", True) or not str(proj.get("orch_dir") or "").strip():
            return None
        orch_dir = Path(proj["orch_dir"]).resolve()
        target = (orch_dir / rel).resolve()
        if not str(target).startswith(str(orch_dir) + os.sep) or not target.is_file():
            return None
        return target

    def do_GET(self) -> None:
        try:
            self._handle_get()
        except Exception as exc:
            print(f"[http] GET {self.path} error: {exc}", file=sys.stderr, flush=True)
            self.send_json({"error": f"Internal server error: {exc}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    def _handle_get(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        project_id = qs.get("project", [None])[0]

        if path in ("/api/files", "/api/images"):
            self.send_json(list_shared_files())
            return

        if path.startswith("/files/"):
            self.send_shared_file(path[len("/files/"):], head_only=False)
            return

        if path.startswith("/images/"):
            self.send_shared_file(path[len("/images/"):], head_only=False)
            return

        if path == "/api/projects":
            self.send_json({"projects": self.config.get_projects()})
            return

        if path == "/api/agents":
            reg = get_agents_registry()
            payload: dict[str, Any] = {
                "agents_dir": reg.get("agents_dir") or "",
                "source": reg.get("source") or "fallback",
                "schemaVersion": reg.get("schemaVersion", 1),
                "fillerKeys": reg.get("fillerKeys") or [],
                "roles": reg.get("roles") or [],
                "role_aliases": reg.get("role_aliases") or [],
                "stages": reg.get("stages") or {},
            }
            role_q = (qs.get("role", [""])[0] or "").strip()
            if project_id or role_q:
                proj, _ = self.config.resolve_project(project_id)
                p_dir = Path(proj["path"]) if proj.get("path") else None
                prof = get_project_profile(p_dir)
                payload["project_profile"] = {
                    "loaded": bool(prof.get("_loaded")),
                    "path": prof.get("_path") or "",
                    "project": prof.get("project") or {},
                    "agents": prof.get("agents") or {},
                }
                if role_q:
                    payload["rendered"] = agent_registry.render_role_profile(
                        role_q,
                        p_dir,
                        agents_dir=_ACTIVE_AGENTS_DIR,
                        scan_roots=_ACTIVE_SCAN_ROOTS or None,
                        project_profile=prof,
                    )
            self.send_json(payload)
            return

        if path == "/api/automation":
            self.send_json(get_automation_snapshot())
            return

        if path == "/api/pm-chat":
            proj, _ = self.config.resolve_project(project_id)
            p_dir = Path(proj["path"]) if proj.get("path") else None
            o_dir = Path(proj["orch_dir"]) if proj.get("orch_dir") else None
            self.send_json(get_pm_chat_state(proj["id"], p_dir, o_dir))
            return

        if path == "/api/plan/status":
            proj, _ = self.config.resolve_project(project_id)
            p_dir = Path(proj["path"]) if proj.get("path") else None
            o_dir = Path(proj["orch_dir"]) if proj.get("orch_dir") else None
            self.send_json(get_plan_upload_status(proj["id"], p_dir, o_dir))
            return

        if path == "/api/overseer":
            proj, _ = self.config.resolve_project(project_id)
            version = qs.get("version", [""])[0] or ""
            p_dir = Path(proj["path"]) if proj.get("path") else None
            o_dir = Path(proj["orch_dir"]) if proj.get("orch_dir") else None
            self.send_json(get_overseer_snapshot(proj["id"], p_dir, o_dir, version))
            return

        if path in ("/api/state", "/api/activity"):
            version = qs.get("version", [None])[0]
            proj, projects = self.config.resolve_project(project_id)
            if project_id and project_id != proj["id"]:
                matches = [p for p in projects if p.get("github_slug") == project_id]
                if len(matches) != 1:
                    status = HTTPStatus.CONFLICT if matches else HTTPStatus.NOT_FOUND
                    self.send_json({"error": "Unknown or ambiguous project; select a checkout ID"}, status=status)
                    return
            p_dir = Path(proj["path"]) if proj.get("path") else None
            o_dir = Path(proj["orch_dir"]) if proj.get("orch_dir") else None
            state_data = collect_state(
                p_dir,
                project_id=proj["id"],
                projects_list=projects,
                requested_version=version,
                explicit_orch_rel=str(o_dir) if o_dir else self.config.explicit_orch_rel,
                github_slug=proj.get("github_slug") or None,
                local_cloned=bool(proj.get("local_cloned", True)),
                project_name_override=proj.get("name"),
                github_url=str(proj.get("github_url") or ""),
            )
            if path == "/api/activity":
                state_data = build_pipeline_activity_summary(state_data, orch_dir=o_dir)
            self.send_json(state_data)
            return

        if path == "/api/project-file":
            rel = qs.get("path", [""])[0]
            proj, _ = self.config.resolve_project(project_id)
            if not proj.get("path"):
                self.send_error(HTTPStatus.NOT_FOUND, "Project not cloned locally")
                return
            target = _resolve_safe_project_media(Path(proj["path"]), rel)
            if target is None:
                self.send_error(HTTPStatus.NOT_FOUND, "Media file not found")
                return
            self.send_file(target)
            return

        if path == "/api/pm-chat/pdf":
            ver = qs.get("version", [""])[0]
            proj, _ = self.config.resolve_project(project_id)
            if not proj.get("path"):
                self.send_error(HTTPStatus.NOT_FOUND, "Project not cloned locally")
                return
            pdf_target = _resolve_look_lock_pdf(Path(proj["path"]), ver)
            if pdf_target is None:
                self.send_error(HTTPStatus.NOT_FOUND, "Look-lock PDF not found")
                return
            self.send_file(pdf_target)
            return

        if path == "/api/github/prs":
            proj, _, err_status, err_msg = self._resolve_strict_project(project_id)
            if proj is None:
                self.send_json({"error": err_msg}, status=err_status)
                return
            refresh = (qs.get("refresh", ["0"])[0] or "0").lower() in ("1", "true", "yes")
            p_dir = Path(proj["path"]) if proj.get("path") else None
            o_dir = Path(proj["orch_dir"]) if proj.get("orch_dir") else None
            data = fetch_github_spec_prs(p_dir, o_dir, force_refresh=refresh, github_slug=proj.get("github_slug") or None)
            self.send_json(data)
            return

        if path == "/api/persistence/state":
            proj, _ = self.config.resolve_project(project_id)
            raw_tail = qs.get("tail", ["200"])[0] or "200"
            try:
                tail = max(10, min(int(raw_tail), 1000))
            except (TypeError, ValueError):
                self.send_json({"error": f"Invalid tail parameter: {raw_tail}"}, status=HTTPStatus.BAD_REQUEST)
                return
            sel_stage = (qs.get("stage", [""])[0] or "").strip() or None
            sel_rem = (qs.get("remediation", [""])[0] or "").strip() or None
            self.send_json(
                persistence_pipeline.get_persistence_state(
                    proj,
                    tail_lines=tail,
                    selected_stage=sel_stage,
                    selected_remediation=sel_rem,
                )
            )
            return

        if path == "/api/models" or path == "/api/defaults/models":
            proj, _ = self.config.resolve_project(project_id)
            p_dir = Path(proj["path"]) if proj.get("path") else Path.home()
            pipeline_mode = _normalize_pipeline_mode((qs.get("pipeline", ["standard"])[0] or "standard"))
            self.send_json(list_available_models(p_dir, pipeline=pipeline_mode))
            return

        if path == "/api/usage":
            proj, _ = self.config.resolve_project(project_id)
            refresh = (qs.get("refresh", ["0"])[0] or "0").lower() in ("1", "true", "yes")
            p_dir = Path(proj["path"]) if proj.get("path") else Path.home()
            self.send_json(collect_usage_snapshot(p_dir, force_refresh=refresh))
            return

        if path == "/api/tokens":
            proj, _, err_status, err_msg = self._resolve_strict_project(project_id)
            if proj is None:
                self.send_json({"error": err_msg}, status=err_status)
                return
            ver = (qs.get("version", [""])[0] or "").strip()
            o_dir = Path(proj["orch_dir"]) if proj.get("orch_dir") else None
            self.send_json(collect_token_telemetry(o_dir, ver))
            return

        if path == "/api/log":
            rel = qs.get("file", [""])[0]
            raw_tail = qs.get("tail", ["200"])[0] or "200"
            try:
                tail = max(1, min(int(raw_tail), 1000))
            except (TypeError, ValueError):
                self.send_json({"error": f"Invalid tail parameter: {raw_tail}"}, status=HTTPStatus.BAD_REQUEST)
                return
            target = self._resolve_orch_file(project_id, rel)
            if target is None:
                self.send_json({"error": "Log file not found"}, status=HTTPStatus.NOT_FOUND)
                return
            content = safe_read_tail(target, max_lines=tail)
            self.send_json({
                "file": rel,
                "size_bytes": target.stat().st_size,
                "content": content,
            })
            return

        if path == "/api/brief":
            rel = qs.get("file", [""])[0]
            target = self._resolve_orch_file(project_id, rel)
            if target is None:
                self.send_json({"error": "Brief file not found"}, status=HTTPStatus.NOT_FOUND)
                return
            if qs.get("download", [""])[0] == "1":
                # Stream the complete packet without an unbounded JSON allocation.
                try:
                    source = target.open("rb")
                except OSError:
                    self.send_json({"error": "Brief unavailable"}, status=HTTPStatus.NOT_FOUND)
                    return
                with source:
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(target.name)}")
                    self.send_header("Content-Length", str(os.fstat(source.fileno()).st_size))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        shutil.copyfileobj(source, self.wfile)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                return
            content, truncated = safe_read_head(target, max_bytes=1024 * 1024)
            self.send_json({
                "file": rel,
                "size_bytes": target.stat().st_size,
                "truncated": truncated,
                "content": content,
            })
            return

        if path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return

        if path == "/" or path == "/index.html":
            self.send_file(APP_DIR / "index.html")
            return

        if path in ("/styles.css", "/app.js", "/persistence-pipeline.js", "/office3d.js", "/office3d-nav.js"):
            self.send_file(APP_DIR / path.lstrip("/"))
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:
        try:
            self._handle_post()
        except Exception as exc:
            print(f"[http] POST {self.path} error: {exc}", file=sys.stderr, flush=True)
            self.send_json({"error": f"Internal server error: {exc}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    @staticmethod
    def _coerce_strict_bool(val: Any) -> bool | None:
        if isinstance(val, bool):
            return val
        if isinstance(val, int) and val in (0, 1):
            return bool(val)
        if isinstance(val, str):
            low = val.strip().lower()
            if low in ("true", "1", "yes", "on"):
                return True
            if low in ("false", "0", "no", "off", ""):
                return False
        return None

    def _handle_post(self) -> None:
        ok, err = self._verify_post_security()
        if not ok:
            self.send_json({"error": err}, status=HTTPStatus.FORBIDDEN)
            return

        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/api/files/upload", "/api/images/upload"):
            content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if content_type == "application/json":
                max_json = (SHARED_FILE_UPLOAD_MAX_BYTES * 4 // 3) + 65536
                body = self._read_json_body(max_bytes=max_json)
                if body is None:
                    self.send_json({"error": "Invalid JSON body"}, status=HTTPStatus.BAD_REQUEST)
                    return
                filename = str(body.get("name") or body.get("filename") or "").strip()
                folder = str(body.get("folder") or "").strip()
                overwrite = bool(body.get("overwrite"))
                if "content_base64" in body:
                    try:
                        raw_bytes = base64.b64decode(str(body.get("content_base64") or ""), validate=True)
                    except Exception:
                        self.send_json({"error": "Invalid base64 content"}, status=HTTPStatus.BAD_REQUEST)
                        return
                elif "content" in body:
                    raw_bytes = str(body.get("content") or "").encode("utf-8")
                else:
                    self.send_json({"error": "Missing file content"}, status=HTTPStatus.BAD_REQUEST)
                    return
                status_code, resp = save_shared_file(filename, raw_bytes, folder=folder, overwrite=overwrite)
                self.send_json(resp, status=status_code)
                return

            qs = parse_qs(parsed.query)
            filename = unquote((qs.get("name", [""])[0] or self.headers.get("X-File-Name") or "").strip())
            folder = unquote((qs.get("folder", [""])[0] or self.headers.get("X-File-Folder") or "").strip())
            overwrite_raw = (qs.get("overwrite", [""])[0] or "").strip().lower()
            overwrite = overwrite_raw in ("1", "true", "yes")
            try:
                length = int(self.headers.get("Content-Length") or "-1")
            except ValueError:
                length = -1
            if length < 0:
                self.send_json({"error": "Invalid Content-Length"}, status=HTTPStatus.BAD_REQUEST)
                return
            if length > SHARED_FILE_UPLOAD_MAX_BYTES:
                max_mb = SHARED_FILE_UPLOAD_MAX_BYTES // (1024 * 1024)
                self.send_json(
                    {"error": f"File exceeds maximum upload size ({max_mb} MB)."},
                    status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                )
                return
            raw_bytes = self.rfile.read(length) if length > 0 else b""
            status_code, resp = save_shared_file(filename, raw_bytes, folder=folder, overwrite=overwrite)
            self.send_json(resp, status=status_code)
            return

        max_body = (
            2097152
            if path in ("/api/plan/upload", "/api/persistence/stage1/start", "/api/persistence/stage/action")
            else 262144
        )
        body = self._read_json_body(max_bytes=max_body)
        if body is None:
            self.send_json({"error": "Invalid JSON body"}, status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/automation":
            if body.get("stage"):
                stage_raw = str(body["stage"])
                handled = False
                if "remediation_passes" in body:
                    status_code, resp = set_stage_remediation_passes(stage_raw, body.get("remediation_passes"))
                    if status_code != HTTPStatus.OK:
                        self.send_json(resp, status=status_code)
                        return
                    handled = True
                if "enabled" in body or not handled:
                    en_val = self._coerce_strict_bool(body.get("enabled"))
                    if en_val is None:
                        self.send_json({"error": f"Invalid boolean for enabled: {body.get('enabled')!r}"}, status=HTTPStatus.BAD_REQUEST)
                        return
                    status_code, resp = set_stage_auto_start(self.config, stage_raw, en_val)
                    self.send_json(resp, status=status_code)
                    return
                self.send_json(get_automation_snapshot())
                return
            if isinstance(body.get("stages"), dict) or isinstance(body.get("remediation_passes"), dict):
                parsed_stages: list[tuple[str, bool]] = []
                parsed_passes: list[tuple[str, Any]] = []
                if isinstance(body.get("stages"), dict):
                    for raw_st, val in body["stages"].items():
                        norm = normalize_auto_start_stage(str(raw_st))
                        if not norm:
                            self.send_json({"error": f"Unsupported auto-start stage '{raw_st}'."}, status=HTTPStatus.BAD_REQUEST)
                            return
                        en_val = self._coerce_strict_bool(val)
                        if en_val is None:
                            self.send_json({"error": f"Invalid boolean for stage '{raw_st}': {val!r}"}, status=HTTPStatus.BAD_REQUEST)
                            return
                        parsed_stages.append((norm, en_val))
                if isinstance(body.get("remediation_passes"), dict):
                    for raw_st, val in body["remediation_passes"].items():
                        norm = normalize_auto_start_stage(str(raw_st))
                        if norm not in REVIEW_REMEDIATION_PASS_STAGES:
                            self.send_json({"error": f"Unsupported remediation pass stage '{raw_st}'."}, status=HTTPStatus.BAD_REQUEST)
                            return
                        if _coerce_remediation_passes(val) is None:
                            self.send_json({"error": f"Invalid remediation_passes '{val}'."}, status=HTTPStatus.BAD_REQUEST)
                            return
                        parsed_passes.append((norm, val))
                any_enabled = False
                for norm, en_val in parsed_stages:
                    status_code, resp = set_stage_auto_start(self.config, norm, en_val, trigger_handoffs=False)
                    if status_code != HTTPStatus.OK:
                        self.send_json(resp, status=status_code)
                        return
                    if en_val and norm != "PRODUCT-MANAGER":
                        any_enabled = True
                for norm, val in parsed_passes:
                    status_code, resp = set_stage_remediation_passes(norm, val)
                    if status_code != HTTPStatus.OK:
                        self.send_json(resp, status=status_code)
                        return
                if any_enabled:
                    check_and_auto_start_handoffs(self.config)
                self.send_json(get_automation_snapshot())
                return
            en_val = self._coerce_strict_bool(body.get("enabled"))
            if en_val is None:
                self.send_json({"error": f"Invalid boolean for enabled: {body.get('enabled')!r}"}, status=HTTPStatus.BAD_REQUEST)
                return
            snap = set_automation_enabled(self.config, en_val)
            self.send_json(snap)
            return

        if path in ("/api/files/delete", "/api/images/delete"):
            rel_path = str(body.get("rel_path") or "").strip()
            status_code, resp = delete_shared_file(rel_path)
            self.send_json(resp, status=status_code)
            return

        if path == "/api/defaults/models":
            project_id = body.get("project")
            proj, _ = self.config.resolve_project(str(project_id) if project_id else None)
            p_dir = Path(proj["path"]) if proj.get("path") else Path.home()
            pipeline_mode = _normalize_pipeline_mode(body.get("pipeline"))
            reset_flag = bool(body.get("reset"))
            roles_updates = body.get("roles")
            if not reset_flag and not isinstance(roles_updates, dict) and body.get("role"):
                roles_updates = {
                    str(body["role"]): {
                        "provider": body.get("provider"),
                        "model": body.get("model"),
                        "thinking": body.get("thinking"),
                    }
                }
            if pipeline_mode == "persistence":
                status_code, resp = persistence_pipeline.save_persistence_default_models(roles_updates, reset=reset_flag)
            else:
                status_code, resp = save_user_default_models(roles_updates, reset=reset_flag)
            if status_code == HTTPStatus.OK:
                catalog = list_available_models(p_dir, pipeline=pipeline_mode)
                resp.update(
                    {
                        "pipeline": pipeline_mode,
                        "defaults": catalog["defaults"],
                        "builtin_defaults": catalog["builtin_defaults"],
                        "saved_defaults": catalog["saved_defaults"],
                        "defaults_path": catalog["defaults_path"],
                        "providers": catalog["providers"],
                        "models": catalog["models"],
                        "model_thinking_levels": catalog["model_thinking_levels"],
                        "thinking_levels": catalog["thinking_levels"],
                    }
                )
            self.send_json(resp, status=status_code)
            return

        project_id = body.get("project")
        proj, _, err_status, err_msg = self._resolve_strict_project(str(project_id) if project_id else None)
        if proj is None:
            self.send_json({"error": err_msg}, status=err_status)
            return

        if path == "/api/project/clone":
            status_code, resp = self.config.clone_github_project(proj)
            self.send_json(resp, status=status_code)
            return

        if not proj.get("local_cloned", True) or not proj.get("path"):
            self.send_json({"error": f"Project {proj.get('display_name') or proj['name']} is not cloned locally yet. Click 'Clone Locally' first."}, status=HTTPStatus.BAD_REQUEST)
            return

        project_dir = Path(proj["path"])
        orch_dir = Path(proj["orch_dir"])

        if path == "/api/pm-chat/send":
            status_code, resp = send_pm_chat_message(
                project_id=proj["id"],
                project_dir=project_dir,
                orch_dir=orch_dir,
                user_message=str(body.get("message") or ""),
                provider=str(body.get("provider") or ""),
                model=str(body.get("model") or ""),
                thinking=str(body.get("thinking") or ""),
            )
            self.send_json(resp, status=status_code)
            return

        if path == "/api/pm-chat/stop":
            status_code, resp = stop_pm_chat_turn(proj["id"])
            self.send_json(resp, status=status_code)
            return

        if path == "/api/pm-chat/reset":
            status_code, resp = reset_pm_chat(proj["id"], project_dir, orch_dir)
            self.send_json(resp, status=status_code)
            return

        if path == "/api/persistence/stage1/start":
            status_code, resp = persistence_pipeline.start_stage1(
                proj,
                prompt=str(body.get("prompt") or ""),
                plan_filename=str(body.get("plan_filename") or body.get("filename") or ""),
                plan_content=str(body.get("plan_content") or body.get("content") or ""),
                threads=body.get("threads", persistence_pipeline.DEFAULT_THREADS),
            )
            self.send_json(resp, status=status_code)
            return

        if path == "/api/persistence/stage1/stop":
            status_code, resp = persistence_pipeline.stop_stage1(proj)
            self.send_json(resp, status=status_code)
            return

        if path == "/api/persistence/stage1/resume":
            status_code, resp = persistence_pipeline.resume_stage(
                proj,
                stage_id=persistence_pipeline.STAGE1_ID,
                threads=body.get("threads"),
            )
            self.send_json(resp, status=status_code)
            return

        if path == "/api/persistence/stage1/reset":
            status_code, resp = persistence_pipeline.reset_stage1(proj)
            self.send_json(resp, status=status_code)
            return

        if path == "/api/persistence/stage/override":
            status_code, resp = persistence_pipeline.set_stage_override(
                proj,
                stage_id=str(body.get("stage_id") or ""),
                provider=str(body.get("provider") or ""),
                model=str(body.get("model") or ""),
                thinking=str(body.get("thinking") or ""),
                clear=bool(body.get("clear")),
            )
            self.send_json(resp, status=status_code)
            return

        if path == "/api/persistence/stage/action":
            stage_id = str(body.get("stage_id") or "").strip().lower()
            action = str(body.get("action") or "").strip().lower()
            if action == "start":
                status_code, resp = persistence_pipeline.start_stage(
                    proj,
                    stage_id=stage_id,
                    prompt=str(body.get("prompt") or ""),
                    plan_filename=str(body.get("plan_filename") or body.get("filename") or ""),
                    plan_content=str(body.get("plan_content") or body.get("content") or ""),
                    provider=str(body.get("provider") or ""),
                    model=str(body.get("model") or ""),
                    thinking=str(body.get("thinking") or ""),
                    threads=body.get("threads", persistence_pipeline.DEFAULT_THREADS),
                )
            elif action == "resume":
                status_code, resp = persistence_pipeline.resume_stage(
                    proj,
                    stage_id=stage_id,
                    provider=str(body.get("provider") or ""),
                    model=str(body.get("model") or ""),
                    thinking=str(body.get("thinking") or ""),
                    threads=body.get("threads"),
                )
            elif action == "stop":
                status_code, resp = persistence_pipeline.stop_active(proj, stage_id=stage_id)
            elif action == "reset":
                status_code, resp = persistence_pipeline.reset_stage(proj, stage_id=stage_id)
            else:
                status_code, resp = HTTPStatus.BAD_REQUEST, {"error": f"Invalid Persistence stage action: {action}"}
            self.send_json(resp, status=status_code)
            return

        if path == "/api/persistence/remediate":
            status_code, resp = persistence_pipeline.spawn_remediation(
                proj,
                source_stage=str(body.get("source_stage") or ""),
                findings=str(body.get("findings") or ""),
            )
            self.send_json(resp, status=status_code)
            return

        if path == "/api/persistence/settings":
            status_code, resp = persistence_pipeline.update_settings(
                proj,
                stage_id=str(body.get("stage_id")).strip() if body.get("stage_id") is not None else None,
                remediation_passes=body.get("remediation_passes") if "remediation_passes" in body else None,
                stage_remediation_passes=body.get("stage_remediation_passes") if isinstance(body.get("stage_remediation_passes"), dict) else None,
            )
            self.send_json(resp, status=status_code)
            return

        if path == "/api/plan/upload":
            status_code, resp = start_plan_to_tech_spec(
                config=self.config,
                project_id=proj["id"],
                project_dir=project_dir,
                orch_dir=orch_dir,
                filename=str(body.get("filename") or "plan.md"),
                content=str(body.get("content") or ""),
                version=str(body.get("version") or ""),
                provider=str(body.get("provider") or ""),
                model=str(body.get("model") or ""),
                thinking=str(body.get("thinking") or ""),
            )
            self.send_json(resp, status=status_code)
            return

        if path == "/api/plan/stop":
            status_code, resp = stop_plan_to_tech_spec(proj["id"], project_dir, orch_dir)
            self.send_json(resp, status=status_code)
            return

        if path == "/api/overseer/action":
            version = str(body.get("version") or "").strip()
            action = str(body.get("action") or "").strip().lower()
            branch = str(body.get("branch") or "").strip()
            reason = str(body.get("reason") or "").strip()
            pr_num = body.get("pr_number")
            pr_int: int | None = None
            if pr_num not in (None, ""):
                try:
                    pr_int = int(pr_num)
                except (TypeError, ValueError):
                    self.send_json({"error": f"Invalid pr_number: {pr_num}"}, status=HTTPStatus.BAD_REQUEST)
                    return
            if not version or not VERSION_DIR_RE.match(version):
                self.send_json({"error": f"Invalid version: {version}"}, status=HTTPStatus.BAD_REQUEST)
                return
            if action == "wake":
                st = wake_overseer(
                    project_id=proj["id"],
                    project_dir=project_dir,
                    orch_dir=orch_dir,
                    version=version,
                    pr_number=pr_int,
                    branch=branch,
                    reason=reason or "manual_wake",
                )
                self.send_json({"ok": True, "action": "wake", "overseer": get_overseer_snapshot(proj["id"], project_dir, orch_dir, version), "state": st})
                return
            if action == "sleep":
                st = sleep_overseer(orch_dir, version, reason=reason or "manual_sleep")
                self.send_json({"ok": True, "action": "sleep", "overseer": get_overseer_snapshot(proj["id"], project_dir, orch_dir, version), "state": st})
                return
            if action == "check":
                st_payload = collect_state(
                    project_dir=project_dir,
                    project_id=proj["id"],
                    projects_list=self.config.get_projects(),
                    requested_version=version,
                    explicit_orch_rel=self.config.explicit_orch_rel,
                    github_slug=proj.get("github_slug") or None,
                    local_cloned=True,
                    project_name_override=proj.get("name"),
                    github_url=str(proj.get("github_url") or ""),
                    fresh=True,
                )
                if str((st_payload.get("project") or {}).get("version") or "") != version:
                    st_payload = None
                status_code, resp = trigger_overseer_turn(
                    project_id=proj["id"],
                    project_dir=project_dir,
                    orch_dir=orch_dir,
                    version=version,
                    trigger=reason or "manual_check",
                    anomalies=[],
                    state_payload=st_payload,
                )
                self.send_json(resp, status=status_code)
                return
            if action == "stop":
                status_code, resp = stop_overseer_turn(orch_dir, version)
                self.send_json(resp, status=status_code)
                return
            if action == "reset":
                status_code, resp = reset_overseer_state(orch_dir, version)
                self.send_json(resp, status=status_code)
                return
            self.send_json({"error": f"Unsupported overseer action: {action}"}, status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/pipeline/start":
            version = str(body.get("version") or "").strip()
            branch = str(body.get("branch") or f"{version}-spec").strip()
            pr_num = body.get("pr_number")
            pr_int: int | None = None
            if pr_num not in (None, ""):
                try:
                    pr_int = int(pr_num)
                except (TypeError, ValueError):
                    self.send_json({"error": f"Invalid pr_number: {pr_num}"}, status=HTTPStatus.BAD_REQUEST)
                    return
            head_sha = str(body.get("head_sha") or "").strip()
            overrides = body.get("overrides") if isinstance(body.get("overrides"), dict) else {}
            skip_arch = bool(body.get("skip_architect"))
            status_code, resp = start_pipeline_run(
                project_dir=project_dir,
                orch_dir=orch_dir,
                version=version,
                branch=branch,
                pr_number=pr_int,
                head_sha=head_sha,
                overrides=overrides,
                skip_architect=skip_arch,
                project_id=proj["id"],
            )
            self.send_json(resp, status=status_code)
            return

        if path == "/api/pipeline/stop":
            version = str(body.get("version") or "").strip()
            status_code, resp = stop_pipeline_run(project_dir=project_dir, version=version, orch_dir=orch_dir)
            self.send_json(resp, status=status_code)
            return

        if path == "/api/pipeline/overrides":
            version = str(body.get("version") or "").strip()
            roles_updates = body.get("roles")
            if not isinstance(roles_updates, dict) and body.get("role"):
                roles_updates = {
                    str(body["role"]): {
                        "provider": body.get("provider"),
                        "model": body.get("model"),
                        "thinking": body.get("thinking"),
                    }
                }
            status_code, resp = save_run_overrides(
                orch_dir,
                version,
                roles_updates if isinstance(roles_updates, dict) else {},
                role_defaults=get_role_defaults(project_dir),
            )
            self.send_json(resp, status=status_code)
            return

        if path == "/api/audit/run":
            kind = str(body.get("kind") or "").strip().lower()
            status_code, resp = start_audit_run(project_dir, orch_dir, kind)
            self.send_json(resp, status=status_code)
            return

        if path == "/api/stage/action":
            version = str(body.get("version") or "").strip()
            stage_id = str(body.get("stage_id") or "").strip()
            action = str(body.get("action") or "").strip().lower()
            branch = str(body.get("branch") or "").strip()
            pr_num = body.get("pr_number")
            pr_int: int | None = None
            if pr_num not in (None, ""):
                try:
                    pr_int = int(pr_num)
                except (TypeError, ValueError):
                    self.send_json({"error": f"Invalid pr_number: {pr_num}"}, status=HTTPStatus.BAD_REQUEST)
                    return
            status_code, resp = run_stage_action(
                project_dir=project_dir,
                orch_dir=orch_dir,
                version=version,
                stage_id=stage_id,
                action=action,
                branch=branch,
                pr_number=pr_int,
                role=str(body.get("role") or "").strip(),
                provider=str(body.get("provider") or "").strip(),
                model=str(body.get("model") or "").strip(),
                thinking=str(body.get("thinking") or "").strip(),
                project_id=proj["id"],
            )
            self.send_json(resp, status=status_code)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Project-Agnostic Agent Workflow Monitor")
    parser.add_argument(
        "--project",
        action="append",
        default=[],
        help="Explicit project repository directory to monitor (repeatable). Falls back to PROJECT_DIR env var.",
    )
    parser.add_argument(
        "--scan-root",
        action="append",
        default=[],
        help="Directory to scan for Git repositories with orchestrator sessions (repeatable). Falls back to WORKFLOW_SCAN_ROOTS (colon-separated) or ~/projects.",
    )
    parser.add_argument(
        "--orch-dir",
        default=os.environ.get("WORKFLOW_ORCH_DIR") or None,
        help="Optional relative or absolute path override for the orchestrator runtime directory.",
    )
    parser.add_argument(
        "--agents-dir",
        default=os.environ.get("WORKFLOW_AGENTS_DIR") or None,
        help="Path to the zunsxl/agents repository containing registry.json and agents/*.md (defaults to WORKFLOW_AGENTS_DIR or <scan-root>/agents).",
    )
    parser.add_argument(
        "--github-owner",
        default=os.environ.get("WORKFLOW_GITHUB_OWNER") or None,
        help="GitHub user/org whose repositories populate the project selector (defaults to authenticated `gh` user).",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    return parser


def resolve_cli_paths(args: argparse.Namespace) -> tuple[list[Path], list[Path]]:
    explicit_projects = [Path(p).expanduser().resolve() for p in args.project if p]
    env_project = os.environ.get("WORKFLOW_PROJECT_DIR") or os.environ.get("PROJECT_DIR")
    if env_project and not explicit_projects:
        explicit_projects.append(Path(env_project).expanduser().resolve())

    scan_roots = [Path(r).expanduser().resolve() for r in args.scan_root if r]
    env_roots = os.environ.get("WORKFLOW_SCAN_ROOTS", "")
    if env_roots and not scan_roots:
        for tok in env_roots.split(os.pathsep):
            if tok.strip():
                scan_roots.append(Path(tok.strip()).expanduser().resolve())

    if not explicit_projects and not scan_roots:
        default_projects_dir = Path.home() / "projects"
        if default_projects_dir.is_dir():
            scan_roots.append(default_projects_dir.resolve())
        else:
            scan_roots.append(Path.cwd().resolve())

    return explicit_projects, scan_roots


def main() -> None:
    cleaned = _clean_pi_child_env()
    os.environ.clear()
    os.environ.update(cleaned)
    parser = build_arg_parser()
    args = parser.parse_args()
    explicit_projects, scan_roots = resolve_cli_paths(args)

    agents_dir = Path(args.agents_dir).expanduser().resolve() if getattr(args, "agents_dir", None) else None
    WorkflowHandler.config = MonitorConfig(
        explicit_projects=explicit_projects,
        scan_roots=scan_roots,
        explicit_orch_rel=args.orch_dir,
        github_owner=args.github_owner,
        agents_dir=agents_dir,
    )
    projects = WorkflowHandler.config.get_projects()
    clear_stale_run_overrides_on_startup(projects)
    watched_summary = ", ".join(f"{p['name']} ({p['path']})" for p in projects)

    stop_event = threading.Event()
    watcher_thread = threading.Thread(
        target=_automation_watcher_loop,
        args=(WorkflowHandler.config, stop_event),
        daemon=True,
    )
    watcher_thread.start()

    global _SERVER_BASE_URL
    _SERVER_BASE_URL = f"http://127.0.0.1:{args.port}"
    server = MonitorHTTPServer((args.host, args.port), WorkflowHandler)
    print(
        f"Agent Workflow Monitor listening on http://localhost:{args.port} (projects: {watched_summary})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        server.server_close()


if __name__ == "__main__":
    main()
