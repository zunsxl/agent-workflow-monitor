"""Business logic for project discovery, orchestrator module loading, worktrees, and MonitorConfig."""

from __future__ import annotations

import base64
import builtins
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any

from server import state
from server.state import (
    BUNDLED_ORCHESTRATOR_DIR,
    DEFAULT_ORCH_REL_CANDIDATES,
    GH_REPOS_CACHE_TTL_SEC,
    PROJECTS_CACHE_TTL_SEC,
    SAFE_ENV_KEYS,
    VERSION_DIR_RE,
    _CACHE,
    _CACHE_LOCK,
    _GH_OWNER_LOCK,
    _GH_REPOS_CACHE,
    _GH_REPOS_LOCK,
    _ORCH_MODS_CACHE,
    _ORCH_MODS_LOCK,
    _command_output,
    _invalidate_project_cache,
    _project_role_available,
    _resolve_pipeline_script,
    _snapshot_future,
    agent_registry,
    get_agents_registry,
    get_project_profile,
    is_path_within,
    run_cmd,
    safe_read_json,
    set_srv_attr,
    srv_attr,
    valid_github_slug,
    win_to_posix_path,
)

_GH_BACKOFF_BASE_SEC = 15.0
_GH_BACKOFF_MAX_SEC = 300.0
_GH_OWNER_FAIL_STREAK = 0
_GH_OWNER_BACKOFF_UNTIL = 0.0
_GH_REPOS_FAIL_STATE: dict[str, tuple[int, float]] = {}
_PIPELINE_CONFIG_CACHE_TTL_SEC = 15.0
_WORKTREES_CACHE_TTL_SEC = 5.0
WORKFLOW_MONITOR_MARKER_FILE = ".workflow-monitor"
_GH_MARKER_CACHE: dict[str, tuple[float, bool]] = {}
_GH_MARKER_LOCK = threading.Lock()


def _norm_path_key(path: Path) -> str:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    return os.path.normcase(str(resolved))


def _stat_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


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


def _marker_payload_enabled(raw: str) -> bool:
    """Interpret marker file contents: empty or non-JSON enables; JSON dict with enabled=false disables."""
    text = (raw or "").strip()
    if not text:
        return True
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return True
    if isinstance(parsed, dict) and parsed.get("enabled") is False:
        return False
    return True


def has_workflow_monitor_marker(path: Path) -> bool:
    """Return True if `path` opts into agent-workflow-monitor via a root `.workflow-monitor` file."""
    marker = path / WORKFLOW_MONITOR_MARKER_FILE
    if not marker.is_file():
        return False
    try:
        raw = marker.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return _marker_payload_enabled(raw)


def github_repo_has_workflow_monitor_marker(slug: str, force_refresh: bool = False) -> bool:
    """Check whether a GitHub repository contains the `.workflow-monitor` opt-in marker file."""
    if not slug or not valid_github_slug(slug):
        return False
    key = slug.lower()
    now = time.time()
    if not force_refresh:
        with _GH_MARKER_LOCK:
            cached = _GH_MARKER_CACHE.get(key)
            if cached and (now - cached[0]) < GH_REPOS_CACHE_TTL_SEC:
                return cached[1]

    gh_bin = shutil.which("gh")
    has_marker = False
    if gh_bin:
        raw = srv_attr("_command_output", _command_output)(
            [gh_bin, "api", f"repos/{slug}/contents/{WORKFLOW_MONITOR_MARKER_FILE}"],
            timeout=5.0,
        )
        if raw is not None and raw.strip():
            try:
                payload = json.loads(raw)
                if isinstance(payload, dict) and payload.get("type") == "file":
                    encoded = str(payload.get("content") or "")
                    if encoded:
                        try:
                            decoded = base64.b64decode(encoded).decode("utf-8", errors="replace")
                        except Exception:
                            decoded = ""
                        has_marker = _marker_payload_enabled(decoded)
                    else:
                        has_marker = True
            except json.JSONDecodeError:
                has_marker = False

    with _GH_MARKER_LOCK:
        _GH_MARKER_CACHE[key] = (time.time(), has_marker)
    return has_marker


def looks_like_monitored_project(path: Path, explicit_orch_rel: str | None = None) -> bool:
    """Return True if a Git repo opts into agent-workflow-monitor via `.workflow-monitor`."""
    if not is_git_repo(path):
        return False
    return has_workflow_monitor_marker(path)


def make_project_id(path: Path, existing_ids: set[str]) -> str:
    base = re.sub(r"[^a-zA-Z0-9._-]+", "-", path.name).strip("-") or "project"
    if base not in existing_ids:
        return base
    suffix = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:6]
    return f"{base}-{suffix}"


def detect_github_owner(explicit_owner: str | None = None) -> str | None:
    """Resolve GitHub owner from flag/env or authenticated `gh api user`."""
    global _GH_OWNER_FAIL_STREAK, _GH_OWNER_BACKOFF_UNTIL

    if explicit_owner and explicit_owner.strip():
        return explicit_owner.strip()
    env_owner = os.environ.get("WORKFLOW_GITHUB_OWNER", "").strip()
    if env_owner:
        return env_owner

    now = time.time()
    stale_login: str | None = None
    with _GH_OWNER_LOCK:
        cur_owner = srv_attr("_GH_OWNER_CACHE", state._GH_OWNER_CACHE)
        if cur_owner:
            if cur_owner[1]:
                if (now - cur_owner[0]) < 600.0:
                    return cur_owner[1]
                stale_login = cur_owner[1]
            elif now < _GH_OWNER_BACKOFF_UNTIL or (now - cur_owner[0]) < _GH_BACKOFF_BASE_SEC:
                return None
        elif now < _GH_OWNER_BACKOFF_UNTIL:
            return None

    def _refresh_owner() -> str | None:
        global _GH_OWNER_FAIL_STREAK, _GH_OWNER_BACKOFF_UNTIL
        t_now = time.time()
        gh_bin = shutil.which("gh")
        login: str | None = None
        if gh_bin:
            out = srv_attr("run_cmd", run_cmd)([gh_bin, "api", "user", "--jq", ".login"], timeout=5.0).strip()
            if out and re.fullmatch(r"[A-Za-z0-9-]+", out):
                login = out
        with _GH_OWNER_LOCK:
            cur = srv_attr("_GH_OWNER_CACHE", state._GH_OWNER_CACHE)
            if login:
                _GH_OWNER_FAIL_STREAK = 0
                _GH_OWNER_BACKOFF_UNTIL = 0.0
                set_srv_attr("_GH_OWNER_CACHE", (t_now, login))
                return login
            _GH_OWNER_FAIL_STREAK += 1
            backoff = min(_GH_BACKOFF_MAX_SEC, _GH_BACKOFF_BASE_SEC * (2 ** min(_GH_OWNER_FAIL_STREAK - 1, 5)))
            _GH_OWNER_BACKOFF_UNTIL = t_now + backoff
            if cur and cur[1]:
                # Retain last-good login while backing off on retries
                set_srv_attr("_GH_OWNER_CACHE", (t_now - 600.0 + backoff, cur[1]))
                return cur[1]
            set_srv_attr("_GH_OWNER_CACHE", (t_now, None))
            return None

    if stale_login is not None:
        # Stale-while-revalidate: refresh in background without blocking callers
        srv_attr("_snapshot_future", _snapshot_future)(("gh-owner",), _refresh_owner, 0, background=True)
        return stale_login

    return srv_attr("_snapshot_future", _snapshot_future)(("gh-owner",), _refresh_owner, 0).result()


def list_github_owner_repos(owner: str, force_refresh: bool = False) -> list[dict[str, Any]]:
    """List all non-archived GitHub repositories under `owner` via `gh repo list`."""
    if not owner:
        return []
    now = time.time()
    key = owner.lower()
    repos_cache = srv_attr("_GH_REPOS_CACHE", _GH_REPOS_CACHE)
    prev_repos: list[dict[str, Any]] | None = None
    stale_repos: list[dict[str, Any]] | None = None
    with _GH_REPOS_LOCK:
        cached = repos_cache.get(key)
        fail_streak, backoff_until = _GH_REPOS_FAIL_STATE.get(key, (0, 0.0))
        if cached:
            prev_repos = list(cached[1])
            if not force_refresh:
                if cached[1]:
                    if (now - cached[0]) < GH_REPOS_CACHE_TTL_SEC or now < backoff_until:
                        return list(cached[1])
                    stale_repos = list(cached[1])
                elif now < backoff_until or (now - cached[0]) < _GH_BACKOFF_BASE_SEC:
                    return []
        elif not force_refresh and now < backoff_until:
            return []

    def _fetch_repos() -> list[dict[str, Any]]:
        t_now = time.time()
        gh_bin = shutil.which("gh")
        repos: list[dict[str, Any]] = []
        parsed_ok = False
        if gh_bin:
            raw = srv_attr("_command_output", _command_output)(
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

        with _GH_REPOS_LOCK:
            cur_cache = srv_attr("_GH_REPOS_CACHE", _GH_REPOS_CACHE)
            existing = cur_cache.get(key)
            fallback_repos = list(existing[1]) if (existing and existing[1]) else prev_repos
            if parsed_ok:
                _GH_REPOS_FAIL_STATE.pop(key, None)
                cur_cache[key] = (t_now, repos)
                return list(repos)
            streak = _GH_REPOS_FAIL_STATE.get(key, (0, 0.0))[0] + 1
            backoff = min(_GH_BACKOFF_MAX_SEC, _GH_BACKOFF_BASE_SEC * (2 ** min(streak - 1, 5)))
            _GH_REPOS_FAIL_STATE[key] = (streak, t_now + backoff)
            if fallback_repos:
                return list(fallback_repos)
            cur_cache[key] = (t_now, repos)
            return list(repos)

    if stale_repos is not None and not force_refresh:
        srv_attr("_snapshot_future", _snapshot_future)(("gh-repos", key), _fetch_repos, 0, background=True)
        return stale_repos

    flight_key = ("gh-repos-force", key) if force_refresh else ("gh-repos", key)
    return srv_attr("_snapshot_future", _snapshot_future)(flight_key, _fetch_repos, 0).result()


def discover_projects(
    explicit_projects: list[Path],
    scan_roots: list[Path],
    explicit_orch_rel: str | None = None,
    github_owner: str | None = None,
) -> list[dict[str, Any]]:
    """Build the deduplicated registry of projects from local checkouts and GitHub owner repos."""
    seen_paths: set[str] = set()
    ordered_paths: list[Path] = []
    local_by_slug: dict[str, Path] = {}
    local_by_name: dict[str, Path] = {}
    slug_by_path: dict[str, str | None] = {}
    parse_slug_fn = srv_attr("_parse_github_slug")

    def _get_slug(resolved: Path, norm_key: str) -> str | None:
        if norm_key in slug_by_path:
            return slug_by_path[norm_key]
        slug = parse_slug_fn(resolved) if parse_slug_fn is not None else None
        slug_by_path[norm_key] = slug
        return slug

    def index_local_repo(p: Path) -> None:
        try:
            resolved = p.resolve()
        except OSError:
            resolved = p
        norm_key = os.path.normcase(str(resolved))
        if norm_key in slug_by_path:
            return
        if not is_git_repo(resolved):
            return
        local_by_name.setdefault(resolved.name.lower(), resolved)
        slug = _get_slug(resolved, norm_key)
        if slug:
            local_by_slug[slug.lower()] = resolved

    def add_path(p: Path) -> None:
        try:
            resolved = p.resolve()
        except OSError:
            resolved = p
        norm_key = os.path.normcase(str(resolved))
        if norm_key not in seen_paths and resolved.is_dir():
            seen_paths.add(norm_key)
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

    gh_repos = srv_attr("list_github_owner_repos", list_github_owner_repos)(github_owner) if github_owner else []
    gh_by_slug = {r["slug"].lower(): r for r in gh_repos}
    excluded_local_slugs: set[str] = set()

    # Include local clones of repos owned by `github_owner` only if they have `.workflow-monitor`
    for r in gh_repos:
        matched = local_by_slug.get(r["slug"].lower()) or local_by_name.get(r["name"].lower())
        if matched:
            if has_workflow_monitor_marker(matched):
                add_path(matched)
            else:
                excluded_local_slugs.add(r["slug"].lower())

    # Fallback: if nothing found locally or on GitHub and no scan roots were provided,
    # include current working directory only when it opts in via `.workflow-monitor`.
    if not ordered_paths and not gh_repos and not scan_roots:
        cwd = Path.cwd().resolve()
        top = srv_attr("run_cmd", run_cmd)(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], timeout=2.0).strip()
        candidate = Path(top) if top else cwd
        if has_workflow_monitor_marker(candidate):
            add_path(candidate)

    projects: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    included_slugs: set[str] = set()
    eval_wd_fn = srv_attr("evaluate_watchdog_health")

    for p in ordered_paths:
        pid = make_project_id(p, used_ids)
        used_ids.add(pid)
        orch_dir = resolve_orch_dir(p, explicit_orch_rel)
        status_json = safe_read_json(orch_dir / "status.json") or {}
        wd_health = eval_wd_fn(orch_dir, status_json, time.time())
        active_count = int(status_json.get("active_count") or 0) if wd_health["healthy"] else 0
        if active_count == 0 and (orch_dir / "active").is_dir():
            active_count = sum(
                1 for f in (orch_dir / "active").glob("*.json") if not f.name.endswith(".exit.json")
            )
        norm_key = os.path.normcase(str(p))
        slug = _get_slug(p, norm_key) if is_git_repo(p) else None
        if slug:
            included_slugs.add(slug.lower())
        gh_info = gh_by_slug.get((slug or "").lower())
        projects.append({
            "id": pid,
            "name": p.name,
            "display_name": slug or p.name,
            "path": str(p),
            "orch_dir": orch_dir.as_posix(),
            "github_slug": slug or "",
            "github_url": (gh_info or {}).get("url") or (f"https://github.com/{slug}" if slug else ""),
            "local_cloned": True,
            "watchdog_healthy": wd_health["healthy"],
            "watchdog_state": wd_health["state"],
            "active_count": active_count,
            "has_toolkit": (p / "tools" / "orchestrator" / "dispatch.py").is_file(),
            "pushed_at": (gh_info or {}).get("pushed_at", ""),
        })

    # Add GitHub-only repos under `github_owner` that aren't cloned locally yet and opt in via `.workflow-monitor`
    gh_marker_fn = srv_attr("github_repo_has_workflow_monitor_marker", github_repo_has_workflow_monitor_marker)
    for r in gh_repos:
        slug_lc = r["slug"].lower()
        if slug_lc in included_slugs or slug_lc in excluded_local_slugs:
            continue
        if not gh_marker_fn(r["slug"]):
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


def _load_isolated_orch_bundle(
    orch_tools: Path,
    dir_hash: str,
    sig_hash: str,
) -> dict[str, Any]:
    """Load orchestrator sibling modules under unique synthetic names without mutating sys.path or global sys.modules."""
    is_bundled = _norm_path_key(orch_tools) == _norm_path_key(BUNDLED_ORCHESTRATOR_DIR)
    shared_singletons = {"agent_registry", "platform_proc"} if is_bundled else set()
    sibling_py: set[str] = set()
    try:
        for entry in os.scandir(orch_tools):
            if entry.is_file() and entry.name.endswith(".py") and not entry.name.startswith("__"):
                stem = entry.name[:-3]
                if stem not in shared_singletons:
                    sibling_py.add(stem)
    except OSError:
        pass

    bundle_lock = threading.RLock()
    local_loaded: dict[str, Any] = {}
    real_import = builtins.__import__

    def _load_one(mod_name: str) -> Any:
        with bundle_lock:
            existing = local_loaded.get(mod_name)
            if existing is not None:
                return existing
            mod_path = orch_tools / f"{mod_name}.py"
            synth_name = f"_orch_dyn_{dir_hash}_{sig_hash}_{mod_name}"
            spec = importlib.util.spec_from_file_location(synth_name, mod_path)
            if spec is None or spec.loader is None:
                raise ImportError(f"Cannot load {mod_name} from {mod_path}")
            mod = importlib.util.module_from_spec(spec)
            scoped_builtins = dict(builtins.__dict__)
            scoped_builtins["__import__"] = _scoped_import
            mod.__dict__["__builtins__"] = scoped_builtins
            # Register under unique synthetic name before exec so dataclasses/circular imports work
            local_loaded[mod_name] = mod
            sys.modules[synth_name] = mod
            try:
                spec.loader.exec_module(mod)
            except BaseException:
                local_loaded.pop(mod_name, None)
                sys.modules.pop(synth_name, None)
                raise
            return mod

    def _scoped_import(
        name: str,
        globals_: dict[str, Any] | None = None,
        locals_: dict[str, Any] | None = None,
        fromlist: tuple[str, ...] | list[str] = (),
        level: int = 0,
    ) -> Any:
        if level == 0 and "." not in name and name in sibling_py:
            return _load_one(name)
        return real_import(name, globals_, locals_, fromlist, level)

    common_mod = _load_one("common")
    brief_mod = _load_one("build_ticket_brief")
    dispatch_mod = _load_one("dispatch")
    return {
        "common": common_mod,
        "brief": brief_mod,
        "dispatch": dispatch_mod,
    }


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
    resolved_tools = orch_tools.resolve()
    key = os.path.normcase(str(resolved_tools))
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

        dir_hash = hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]
        sig_hash = hashlib.sha1(repr(sig).encode("utf-8")).hexdigest()[:8]
        try:
            result = _load_isolated_orch_bundle(resolved_tools, dir_hash, sig_hash)
            _ORCH_MODS_CACHE[key] = (sig, result)
            return result
        except Exception:
            _ORCH_MODS_CACHE[key] = (sig, None)
            return None


def _role_available_with_profile(
    project_dir: Path,
    role_id: str,
    prof: dict[str, Any],
    role_map: dict[str, Any],
) -> bool:
    """Profile-reusing role availability check (avoids reloading project-profile.json 5x)."""
    override_fn = srv_attr("_project_role_available", _project_role_available)
    if override_fn is not _project_role_available:
        return bool(override_fn(project_dir, role_id))
    if prof.get("_loaded"):
        enabled = (prof.get("agents") or {}).get("enabled_roles") or []
        if enabled:
            return role_id in enabled
        if role_id in ("art-reviewer", "art-auditor", "designer"):
            return bool((prof.get("agents") or {}).get("art_pipeline_enabled"))
        if role_id == "character-artist":
            return bool((prof.get("agents") or {}).get("character_pipeline_enabled"))
        return role_id in role_map
    return (project_dir / "agents" / f"{role_id}.md").is_file()


def _build_pipeline_config(project_dir: Path, meta_mirror_raw: str) -> dict[str, Any]:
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
        or meta_mirror_raw
    )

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

    reg = get_agents_registry()
    role_map = reg.get("role_map", {})

    proj_glob = str(build_cfg.get("project_file_glob") or "*.uproject").strip()
    has_uproject = bool(proj_glob and any(project_dir.glob(proj_glob)))
    qg_rel = str(build_cfg.get("quality_gates_script") or "quality-gates/run_gates.py").strip()
    has_quality_gates = bool(qg_rel and (project_dir / qg_rel).is_file())
    has_art_review = _role_available_with_profile(project_dir, "art-reviewer", prof, role_map)
    has_design_review = False  # Merged into unified cold read-only REVIEW-ART in 5-role Hard-Strict Baseline
    has_code_review = _role_available_with_profile(project_dir, "code-reviewer", prof, role_map)
    has_art_auditor = has_art_review or _role_available_with_profile(project_dir, "art-auditor", prof, role_map)
    has_perf_auditor = has_code_review or _role_available_with_profile(project_dir, "performance-auditor", prof, role_map)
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
    elif prof.get("_loaded") and (BUNDLED_ORCHESTRATOR_DIR / "watchdog.py").is_file():
        wd_script = BUNDLED_ORCHESTRATOR_DIR / "watchdog.py"
    else:
        wd_script = None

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


def inspect_pipeline_config(project_dir: Path, active_metas: list[dict[str, Any]]) -> dict[str, Any]:
    """Inspect optional build mirror, DDC, and project pipeline capabilities from project-profile.json & zunsxl/agents."""
    meta_mirror_raw = ""
    for m in active_metas:
        if m.get("mirror_dir"):
            meta_mirror_raw = str(m["mirror_dir"])
            break

    base_ttl = float(srv_attr("CACHE_TTL_SEC", state.CACHE_TTL_SEC))
    ttl = _PIPELINE_CONFIG_CACHE_TTL_SEC if base_ttl > 0 else 0.0
    if ttl <= 0:
        return _build_pipeline_config(project_dir, meta_mirror_raw)

    cache_key = (
        "pipeline-cfg",
        _norm_path_key(project_dir),
        meta_mirror_raw,
        _stat_mtime_ns(project_dir / "project-profile.json"),
        _stat_mtime_ns(project_dir / ".env.local"),
        _stat_mtime_ns(project_dir / "agents"),
        _stat_mtime_ns(project_dir / "docs"),
    )
    res = srv_attr("_snapshot_future", _snapshot_future)(
        cache_key,
        lambda: _build_pipeline_config(project_dir, meta_mirror_raw),
        ttl,
    ).result()
    return dict(res)


def _git_worktree_mtimes(project_dir: Path) -> tuple[int, int]:
    """Return (HEAD_mtime_ns, worktrees_dir_mtime_ns) for a git checkout or linked worktree."""
    dot_git = project_dir / ".git"
    git_dir = dot_git
    common_dir = dot_git
    if dot_git.is_file():
        try:
            first = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
            if first.lower().startswith("gitdir:"):
                raw_gd = first.split(":", 1)[1].strip()
                gd = Path(raw_gd)
                git_dir = gd if gd.is_absolute() else (project_dir / gd).resolve()
                commondir_f = git_dir / "commondir"
                if commondir_f.is_file():
                    cd_rel = commondir_f.read_text(encoding="utf-8", errors="replace").strip()
                    common_dir = (git_dir / cd_rel).resolve()
                else:
                    common_dir = git_dir
        except (OSError, IndexError):
            return 0, 0
    return _stat_mtime_ns(git_dir / "HEAD"), _stat_mtime_ns(common_dir / "worktrees")


def _parse_worktrees_output(out: str) -> list[dict[str, str]]:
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


def get_worktrees(project_dir: Path) -> list[dict[str, str]]:
    if not is_git_repo(project_dir):
        return []
    base_ttl = float(srv_attr("CACHE_TTL_SEC", state.CACHE_TTL_SEC))
    ttl = _WORKTREES_CACHE_TTL_SEC if base_ttl > 0 else 0.0
    head_mtime, wt_mtime = _git_worktree_mtimes(project_dir)

    def _collect() -> list[dict[str, str]]:
        out = srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "worktree", "list", "--porcelain"])
        return _parse_worktrees_output(out)

    if ttl <= 0:
        return _collect()

    cache_key = ("worktrees", _norm_path_key(project_dir), head_mtime, wt_mtime)
    res = srv_attr("_snapshot_future", _snapshot_future)(cache_key, _collect, ttl).result()
    if not res:
        # Don't cache transient empty git failures when repo exists
        cache = srv_attr("_CACHE", _CACHE)
        with _CACHE_LOCK:
            cache.pop(cache_key, None)
        return []
    return [dict(item) for item in res]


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
        ver = srv_attr("_extract_version_from_text")(wt.get("branch", ""))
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
        set_srv_attr("_ACTIVE_AGENTS_DIR", agents_dir)
        set_srv_attr("_ACTIVE_SCAN_ROOTS", list(scan_roots))

    def get_projects(self) -> list[dict[str, Any]]:
        # Cache project discovery briefly to avoid full scan_roots walks on every HTTP request.
        return srv_attr("_snapshot_future", _snapshot_future)(("projects", self), self._discover_projects, PROJECTS_CACHE_TTL_SEC).result()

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
        if not valid_github_slug(slug):
            return HTTPStatus.BAD_REQUEST, {"error": f"Invalid GitHub repository slug: {slug}"}
        repo_name = slug.split("/")[-1]
        if not re.fullmatch(r"[A-Za-z0-9._-]+", repo_name) or repo_name in (".", "..") or repo_name.startswith("-"):
            return HTTPStatus.BAD_REQUEST, {"error": f"Invalid repository name: {repo_name}"}
        target_root = (self.scan_roots[0] if self.scan_roots else (Path.home() / "Projects")).resolve()
        target_root.mkdir(parents=True, exist_ok=True)
        dest = (target_root / repo_name).resolve()
        if not is_path_within(dest, target_root) or dest == target_root:
            return HTTPStatus.BAD_REQUEST, {"error": f"Invalid destination path: {dest}"}
        if dest.exists():
            return HTTPStatus.CONFLICT, {"error": f"Destination already exists: {dest}"}
        gh_bin = shutil.which("gh")
        cmd = (
            [gh_bin, "repo", "clone", slug, str(dest)]
            if gh_bin
            else ["git", "clone", "--", f"https://github.com/{slug}.git", str(dest)]
        )
        try:
            proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=180, check=False)
        except subprocess.TimeoutExpired:
            return HTTPStatus.GATEWAY_TIMEOUT, {"error": f"Cloning {slug} timed out after 180s."}
        except OSError as exc:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to run clone command: {exc}"}
        if proc.returncode != 0:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": proc.stderr.strip() or proc.stdout.strip() or "Clone failed"}
        proj_id = str(proj.get("id") or "")
        _invalidate_project_cache(project_id=proj_id or None, project_dir=dest, include_projects=True)
        if slug and slug != proj_id:
            _invalidate_project_cache(project_id=slug, include_projects=False)
        with _GH_REPOS_LOCK:
            srv_attr("_GH_REPOS_CACHE", _GH_REPOS_CACHE).clear()
            _GH_REPOS_FAIL_STATE.clear()
        return HTTPStatus.OK, {"cloned": True, "path": str(dest), "slug": slug, "id": proj["id"]}


