"""Shared state caches, locks, constants, and core runtime singletons for Agent Workflow Monitor."""

from __future__ import annotations

import datetime
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

APP_DIR = Path(__file__).resolve().parent.parent
BUNDLED_ORCHESTRATOR_DIR = APP_DIR / "orchestrator"
if str(BUNDLED_ORCHESTRATOR_DIR) not in sys.path:
    sys.path.insert(0, str(BUNDLED_ORCHESTRATOR_DIR))

import agent_registry  # noqa: E402
import persistence_pipeline  # noqa: E402
from platform_proc import (  # noqa: E402
    EPHEMERAL_PI_ENV_KEYS,
    OUTPUT_TRUNCATED_RE as _PLATFORM_OUTPUT_TRUNCATED_RE,
    VALID_THINKING_LEVELS as _PLATFORM_VALID_THINKING_LEVELS,
    atomic_write_json,
    atomic_write_text,
    clean_pi_child_env,
    file_lock,
    is_path_within,
    pid_alive,
    pid_matches_identity,
    proc_start_ticks,
    safe_getpgid,
    terminate_process_tree,
    valid_cli_value,
    valid_git_ref,
    valid_github_slug,
)

_ACTIVE_AGENTS_DIR: Path | None = None
_ACTIVE_SCAN_ROOTS: list[Path] = []


def srv_attr(name: str, default: Any = None) -> Any:
    """Resolve an attribute on the top-level ``server`` module if loaded (preserves mock.patch on server.*)."""
    mod = sys.modules.get("server")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return default


def set_srv_attr(name: str, value: Any) -> None:
    """Update a scalar runtime attribute both in server.state and on top-level ``server`` if loaded."""
    globals()[name] = value
    mod = sys.modules.get("server")
    if mod is not None:
        setattr(mod, name, value)


def get_agents_registry() -> dict[str, Any]:
    """Load the canonical project-agnostic role/stage registry from ``zunsxl/agents``."""
    active_dir = srv_attr("_ACTIVE_AGENTS_DIR", _ACTIVE_AGENTS_DIR)
    active_roots = srv_attr("_ACTIVE_SCAN_ROOTS", _ACTIVE_SCAN_ROOTS)
    return agent_registry.load_agents_registry(
        agents_dir=active_dir,
        scan_roots=active_roots or None,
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
        bundled_dir = srv_attr("BUNDLED_ORCHESTRATOR_DIR", BUNDLED_ORCHESTRATOR_DIR)
        bundled = bundled_dir / "pipeline.py"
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
        if os.name == "posix":
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(str(tok_path), flags, 0o600)
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, (token + "\n").encode("utf-8"))
            finally:
                os.close(fd)
        else:
            tok_path.write_text(token + "\n", encoding="utf-8")
            try:
                os.chmod(tok_path, 0o600)
            except OSError:
                pass
    except OSError:
        pass
    return token


CSRF_TOKEN = _load_or_create_csrf_token()


class PathLRUCache:
    """Thread-safe bounded LRU cache keyed by resolved path (+ optional extra key).

    Stores ``(mtime_ns, size, value)`` in place per key so active files consume a
    single slot and evict only the single oldest entry instead of cliff-clearing.
    """

    def __init__(self, maxsize: int = 256) -> None:
        self._maxsize = max(1, int(maxsize))
        self._lock = threading.Lock()
        self._store: OrderedDict[Any, tuple[int, int, Any]] = OrderedDict()

    @staticmethod
    def _make_key(path: Path | str, extra_key: Any = None) -> Any:
        try:
            p_str = str(Path(path).resolve()) if isinstance(path, Path) else str(path)
        except OSError:
            p_str = str(path)
        return p_str if extra_key is None else (p_str, extra_key)

    def get(
        self,
        path: Path | str,
        mtime_ns: int,
        size: int,
        extra_key: Any = None,
    ) -> tuple[bool, Any]:
        """Return ``(True, value)`` on exact ``(mtime_ns, size)`` match, else ``(False, None)``."""
        key = self._make_key(path, extra_key)
        with self._lock:
            entry = self._store.get(key)
            if entry is not None and entry[0] == mtime_ns and entry[1] == size:
                self._store.move_to_end(key)
                return True, entry[2]
        return False, None

    def set(
        self,
        path: Path | str,
        mtime_ns: int,
        size: int,
        value: Any,
        extra_key: Any = None,
    ) -> None:
        """Store ``(mtime_ns, size, value)`` in place, evicting only the single oldest entry if full."""
        key = self._make_key(path, extra_key)
        with self._lock:
            self._store[key] = (mtime_ns, size, value)
            self._store.move_to_end(key)
            while len(self._store) > self._maxsize:
                self._store.popitem(last=False)

    def get_or_load(
        self,
        path: Path | str,
        loader: Callable[[], Any],
        *,
        mtime_ns: int | None = None,
        size: int | None = None,
        extra_key: Any = None,
    ) -> Any:
        """Return cached value if ``(mtime_ns, size)`` matches; otherwise call ``loader()`` outside the lock."""
        if mtime_ns is None or size is None:
            st = os.stat(path)
            mtime_ns = st.st_mtime_ns
            size = st.st_size
        hit, val = self.get(path, mtime_ns, size, extra_key=extra_key)
        if hit:
            return val
        val = loader()
        self.set(path, mtime_ns, size, val, extra_key=extra_key)
        return val

    def invalidate(self, path: Path | str, extra_key: Any = None) -> None:
        key = self._make_key(path, extra_key)
        with self._lock:
            self._store.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)


def get_striped_lock(
    table: dict[Any, Any],
    meta_lock: Any,
    key: Any,
    *,
    reentrant: bool = False,
) -> Any:
    """Return a per-key lock from ``table``, creating it under ``meta_lock`` if absent."""
    with meta_lock:
        lock = table.get(key)
        if lock is None:
            lock = threading.RLock() if reentrant else threading.Lock()
            table[key] = lock
        return lock


_IMMUTABLE_GIT_LOCK = threading.Lock()
_IMMUTABLE_GIT_CACHE: OrderedDict[Any, Any] = OrderedDict()
_IMMUTABLE_GIT_CACHE_MAX = 1024


def immutable_git_cache_get(key: Any) -> tuple[bool, Any]:
    with _IMMUTABLE_GIT_LOCK:
        if key in _IMMUTABLE_GIT_CACHE:
            _IMMUTABLE_GIT_CACHE.move_to_end(key)
            return True, _IMMUTABLE_GIT_CACHE[key]
    return False, None


def immutable_git_cache_set(key: Any, value: Any) -> None:
    with _IMMUTABLE_GIT_LOCK:
        _IMMUTABLE_GIT_CACHE[key] = value
        _IMMUTABLE_GIT_CACHE.move_to_end(key)
        while len(_IMMUTABLE_GIT_CACHE) > _IMMUTABLE_GIT_CACHE_MAX:
            _IMMUTABLE_GIT_CACHE.popitem(last=False)


_STATIC_FILE_CACHE = PathLRUCache(maxsize=64)

_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple[Any, ...], tuple[float | None, Future]] = {}
CACHE_TTL_SEC = 4.0
PROJECTS_CACHE_TTL_SEC = 15.0
AUDIT_STATE_CACHE_TTL_SEC = 30.0
_STATUS_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="git-status")
_STATUS_SLOTS = threading.BoundedSemaphore(16)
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
    cache = srv_attr("_CACHE", _CACHE)
    if not project_id and orch_dir is None and project_dir is None:
        with _CACHE_LOCK:
            cache.clear()
        return
    o_res = orch_dir.resolve() if orch_dir is not None else None
    p_res = project_dir.resolve() if project_dir is not None else None
    with _CACHE_LOCK:
        for k in list(cache.keys()):
            if not isinstance(k, tuple) or not k:
                continue
            tag = k[0]
            if include_projects and tag == "projects":
                cache.pop(k, None)
                continue
            if tag in ("state", "status", "audit-state", "tokens"):
                if (
                    (project_id and project_id in k)
                    or (o_res is not None and o_res in k)
                    or (p_res is not None and p_res in k)
                ):
                    cache.pop(k, None)


def _snapshot_future(key: tuple[Any, ...], collect: Callable[[], Any], ttl: float, *, background: bool = False) -> Future:
    """Share in-flight reads without holding the cache lock across I/O or waits."""
    cache = srv_attr("_CACHE", _CACHE)
    clock = srv_attr("time", time)
    with _CACHE_LOCK:
        now = clock.monotonic()
        entry = cache.get(key)
        if entry and (entry[0] is None or now < entry[0]):
            return entry[1]
        if len(cache) >= 256:
            for old_key, (expiry, _) in list(cache.items()):
                if expiry is not None and (now >= expiry or len(cache) >= 256):
                    del cache[old_key]
        future: Future = Future()
        if background and not _STATUS_SLOTS.acquire(blocking=False):
            future.set_result(None)  # Saturated: unknown, never clean.
            return future
        cache[key] = (None, future)

    def run() -> None:
        try:
            result = collect()
        except BaseException as exc:
            with _CACHE_LOCK:
                if cache.get(key) == (None, future):
                    del cache[key]
            future.set_exception(exc)
        else:
            with _CACHE_LOCK:
                # A reset during collection may have cleared or replaced this flight.
                if cache.get(key) == (None, future):
                    if ttl > 0:
                        cache[key] = (clock.monotonic() + ttl, future)
                    else:
                        del cache[key]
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
                if cache.get(key) == (None, future):
                    del cache[key]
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


def _unique_tmp_path(path: Path) -> Path:
    return path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}.{threading.get_ident()}")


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
        atomic_write_json(path, payload, indent=2)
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
_THINKING_LEVEL_ORDER: tuple[str, ...] = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
VALID_THINKING_LEVELS: tuple[str, ...] = tuple(
    lvl for lvl in _THINKING_LEVEL_ORDER if lvl in _PLATFORM_VALID_THINKING_LEVELS
)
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
    f"(?:{_PLATFORM_OUTPUT_TRUNCATED_RE.pattern})"
    r"|Response was truncated:.*output token limit|reached its output token limit"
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

def _clean_pi_child_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Strip ephemeral pi-profile launch state so dispatched workers resolve the real ~/.pi/agent dir."""
    return clean_pi_child_env(base_env, strip_all_agent_dir=False)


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
    cmd_output_fn = srv_attr("_command_output", _command_output)
    return cmd_output_fn(cmd, timeout, env=env) or ""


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
