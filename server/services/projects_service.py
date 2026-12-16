"""Business logic for project discovery, orchestrator module loading, worktrees, and MonitorConfig."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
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
    _project_role_available,
    _resolve_pipeline_script,
    _snapshot_future,
    agent_registry,
    get_agents_registry,
    get_project_profile,
    run_cmd,
    safe_read_json,
    set_srv_attr,
    srv_attr,
    win_to_posix_path,
)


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

    now = time.time()
    with _GH_OWNER_LOCK:
        cur_owner = srv_attr("_GH_OWNER_CACHE", state._GH_OWNER_CACHE)
        if cur_owner:
            ttl = 600.0 if cur_owner[1] else 15.0
            if (now - cur_owner[0]) < ttl:
                return cur_owner[1]

    gh_bin = shutil.which("gh")
    login: str | None = None
    if gh_bin:
        out = srv_attr("run_cmd", run_cmd)([gh_bin, "api", "user", "--jq", ".login"], timeout=5.0).strip()
        if out and re.fullmatch(r"[A-Za-z0-9-]+", out):
            login = out
    with _GH_OWNER_LOCK:
        cur_owner = srv_attr("_GH_OWNER_CACHE", state._GH_OWNER_CACHE)
        if login or not cur_owner or not cur_owner[1]:
            set_srv_attr("_GH_OWNER_CACHE", (now, login))
        else:
            return cur_owner[1]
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
        slug = srv_attr("_parse_github_slug")(resolved)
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

    gh_repos = srv_attr("list_github_owner_repos", list_github_owner_repos)(github_owner) if github_owner else []
    gh_by_slug = {r["slug"].lower(): r for r in gh_repos}

    # Include local clones of any repo owned by `github_owner` even if not yet initialized with orchestrator logs
    for r in gh_repos:
        matched = local_by_slug.get(r["slug"].lower()) or local_by_name.get(r["name"].lower())
        if matched:
            add_path(matched)

    # Fallback: if nothing found locally or on GitHub, include current working directory
    if not ordered_paths and not gh_repos:
        cwd = Path.cwd().resolve()
        top = srv_attr("run_cmd", run_cmd)(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], timeout=2.0).strip()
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
        wd_health = srv_attr("evaluate_watchdog_health")(orch_dir, status_json, time.time())
        active_count = int(status_json.get("active_count") or 0) if wd_health["healthy"] else 0
        if active_count == 0 and (orch_dir / "active").is_dir():
            active_count = sum(
                1 for f in (orch_dir / "active").glob("*.json") if not f.name.endswith(".exit.json")
            )
        slug = srv_attr("_parse_github_slug")(p)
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


def get_worktrees(project_dir: Path) -> list[dict[str, str]]:
    if not is_git_repo(project_dir):
        return []
    out = srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "worktree", "list", "--porcelain"])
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
            srv_attr("_CACHE", _CACHE).clear()
        with _GH_REPOS_LOCK:
            _GH_REPOSsrv_attr("_CACHE", _CACHE).clear()
        return HTTPStatus.OK, {"cloned": True, "path": str(dest), "slug": slug, "id": proj["id"]}


