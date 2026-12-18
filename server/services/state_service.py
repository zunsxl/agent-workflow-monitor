"""Business logic for assembling the live dashboard state snapshot."""

from __future__ import annotations

import datetime
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from server.services.audit_service import collect_audit_pipeline_state
from server.services.automation_service import get_automation_snapshot, get_stage_remediation_passes
from server.services.github_service import _get_cached_github_prs, _parse_github_slug, fetch_github_spec_prs
from server.services.models_service import get_role_defaults
from orchestrator import strict_baseline
from server.services.parsers_service import (
    _apply_remediation_rollup,
    _collect_git_refs,
    _current_review,
    _filter_superseded_remediation_tickets,
    _infer_remediation_parent,
    _load_and_parse_tech_spec,
    _parse_ticket_id_list,
    _read_git_status,
    _read_latest_run_log,
    _reverified_merge,
    _run_order,
    evaluate_watchdog_health,
    find_brief_file,
    get_live_processes,
    get_worktree_git_info,
    match_post_impl_stage,
    parse_architect_substeps,
    parse_log_metadata,
    parse_orchestrator_substeps,
    parse_pm_substeps,
    parse_review_stage_substeps,
    parse_ticket_substeps,
)
from server.services.pipeline_service import (
    _get_live_launched_pid,
    _is_runner_moved_past_stage,
    _meta_matches_version,
    _parse_pipeline_cli_tokens,
    _stage_reset_id_set,
)
from server.services.projects_service import (
    detect_versions,
    get_worktrees,
    inspect_pipeline_config,
    is_git_repo,
    resolve_orch_dir,
)
from server.services.telemetry_service import collect_token_telemetry
from server.state import (
    CACHE_TTL_SEC,
    FALLBACK_ROLE_DEFAULTS,
    MERGE_BRANCH_SUBJECT_RE,
    PIPELINE_ROLE_ALIASES,
    POST_EXEC_AUTO_START_STAGES,
    REVIEW_REMEDIATION_PASS_STAGES,
    STATUS_TTL_SEC,
    STATUS_WAIT_SEC,
    TICK_LOG_RE,
    WIP_COMMIT_RE,
    _CACHE,
    _CACHE_LOCK,
    _command_output,
    _snapshot_future,
    immutable_git_cache_get,
    immutable_git_cache_set,
    is_path_within,
    parse_iso_utc,
    pid_alive,
    run_cmd,
    safe_read_json,
    safe_read_tail,
    srv_attr,
    valid_git_ref,
)

_FULL_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")
_STATE_DIR_SIGS: dict[tuple[Any, ...], tuple[str, int, int]] = {}


def _dir_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _build_ps_stage_lookup(
    project_dir: Path | None,
    version: str,
    live_procs: list[dict[str, Any]],
) -> tuple[dict[str, list[int]], list[tuple[int, dict[str, str]]]]:
    """Parse `live_processes_raw` ONCE per snapshot into `(stage_start_pids_by_stage, run_pids)`."""
    stage_start_pids: dict[str, list[int]] = {}
    run_pids: list[tuple[int, dict[str, str]]] = []
    if not version or not live_procs:
        return stage_start_pids, run_pids
    repo_raw = str(project_dir) if project_dir is not None else ""
    repo_resolved = ""
    if project_dir is not None:
        try:
            repo_resolved = str(project_dir.resolve())
        except OSError:
            repo_resolved = repo_raw

    for p in live_procs:
        cmd = str(p.get("_full_cmd") or p.get("cmd") or "")
        parsed = _parse_pipeline_cli_tokens(cmd)
        if parsed is None:
            continue
        subcmd, flags, script_tok = parsed
        if subcmd not in ("stage-start", "run"):
            continue
        if flags.get("--version") != version:
            continue
        if repo_raw and project_dir is not None:
            flag_root = flags.get("--repo-root") or ""
            matched_repo = False
            if flag_root:
                try:
                    matched_repo = (flag_root == repo_raw) or (str(Path(flag_root).resolve()) == repo_resolved)
                except OSError:
                    matched_repo = flag_root == repo_raw
            else:
                try:
                    matched_repo = is_path_within(Path(script_tok), project_dir)
                except OSError:
                    matched_repo = False
            if not matched_repo:
                continue

        pid = p.get("pid")
        if not (isinstance(pid, int) and pid > 0 and srv_attr("pid_alive", pid_alive)(pid)):
            continue
        if subcmd == "stage-start":
            st_flag = flags.get("--stage") or ""
            if st_flag:
                stage_start_pids.setdefault(st_flag, []).append(pid)
        elif subcmd == "run":
            run_pids.append((pid, flags))
    return stage_start_pids, run_pids


def _index_briefs_dir(orch_dir: Path, version: str) -> tuple[dict[str, tuple[str, int]], list[str]]:
    """Scan `orch_dir/<version>/briefs` ONCE per snapshot into `{filename: (rel_posix_path, size)}`."""
    briefs_index: dict[str, tuple[str, int]] = {}
    if not version:
        return briefs_index, []
    briefs_dir = orch_dir / version / "briefs"
    if not briefs_dir.is_dir():
        return briefs_index, []
    try:
        orch_resolved = orch_dir.resolve()
    except OSError:
        orch_resolved = orch_dir
    try:
        with os.scandir(briefs_dir) as it:
            for entry in it:
                name = entry.name
                if not name.endswith(".md"):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    rel = Path(entry.path).resolve().relative_to(orch_resolved).as_posix()
                    briefs_index[name] = (rel, entry.stat().st_size)
                except (OSError, ValueError):
                    continue
    except OSError:
        pass
    return briefs_index, sorted(briefs_index.keys())


def _reconcile_failed_review_md(stage_id: str, md: dict[str, Any]) -> None:
    """Update review substep statuses in-place when verdict validation flips `completed` -> `failed`."""
    substeps = md.get("substeps") or []
    metrics = md.get("metrics") or []
    if stage_id == "STAGE1-GATES":
        parsed_codes = {
            str(g.get("key") or "").lower()
            for g in (md.get("gates") or [])
            if isinstance(g, dict) and g.get("key")
        }
        for s in substeps:
            if isinstance(s, dict):
                code = str(s.get("id") or "").removeprefix("gate-")
                if code not in parsed_codes:
                    s["status"] = "pending"
                    s["detail"] = "Pending"
    elif stage_id == "REVIEW-DESIGN":
        by_s = {s.get("id"): s for s in substeps if isinstance(s, dict)}
        rev_doc = by_s.get("review-doc")
        boards = by_s.get("boards")
        if boards and rev_doc and rev_doc.get("detail") in ("visual-review.md", "FAIL"):
            boards["status"] = "pending"
    elif stage_id == "REVIEW-ART":
        by_s = {s.get("id"): s for s in substeps if isinstance(s, dict)}
        prov = by_s.get("provenance")
        like = by_s.get("likeness")
        verdict_val = str(metrics[0].get("value") or "") if metrics and isinstance(metrics[0], dict) else ""
        if prov and verdict_val != "PASS":
            prov["status"] = "failed" if (like and like.get("status") == "failed") else "pending"
        if metrics and isinstance(metrics[0], dict) and metrics[0].get("value") == "COMPLETED":
            metrics[0]["value"] = "FAILED"
    elif stage_id == "CODE-REVIEW":
        has_gates = bool(md.get("gates"))
        for s in substeps:
            if not isinstance(s, dict):
                continue
            sid_s = s.get("id")
            if sid_s in ("diff", "verdict"):
                s["status"] = "failed"
            elif sid_s == "gates" and not has_gates:
                s["status"] = "pending"
                s["detail"] = "CQ · RC · SP"
        if metrics and isinstance(metrics[0], dict) and metrics[0].get("value") == "COMPLETED":
            metrics[0]["value"] = "FAILED"


def _copy_state_response(
    payload: dict[str, Any],
    projects_list: list[dict[str, Any]],
    project_name_override: str | None,
    github_url: str,
) -> dict[str, Any]:
    """Return a mutation-safe shallow copy of a cached snapshot with caller-specific cosmetic fields applied."""
    out = dict(payload)
    out["projects"] = projects_list
    if isinstance(payload.get("project"), dict):
        proj_copy = dict(payload["project"])
        if project_name_override:
            proj_copy["name"] = project_name_override
            gh_s = str(proj_copy.get("github_slug") or "")
            proj_copy["display_name"] = gh_s or project_name_override
        if github_url:
            proj_copy["github_url"] = github_url
        out["project"] = proj_copy
    if isinstance(payload.get("summary"), dict):
        out["summary"] = dict(payload["summary"])
    if isinstance(payload.get("nodes"), list):
        out["nodes"] = [dict(n) if isinstance(n, dict) else n for n in payload["nodes"]]
    if isinstance(payload.get("edges"), list):
        out["edges"] = list(payload["edges"])
    if isinstance(payload.get("alerts"), list):
        out["alerts"] = list(payload["alerts"])
    return out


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
    # Strip cosmetic fields (project_name_override, github_url) from cache key so UI and watcher share snapshots.
    base_key = ("state", project_id, effective_dir, orch_dir, has_local, github_slug)
    key = (*base_key, requested_version)

    def snapshot():
        return srv_attr("_collect_state_snapshot", _collect_state_snapshot)(
            effective_dir, orch_dir, has_local, project_id, requested_version, github_slug,
            project_name_override, github_url, fresh=fresh,
        )

    if fresh:
        payload = snapshot()
        if has_local:
            cache = srv_attr("_CACHE", _CACHE)
            r_ver = str(payload["project"].get("version") or "") if (isinstance(payload, dict) and isinstance(payload.get("project"), dict)) else ""
            with _CACHE_LOCK:
                for ck in (key, (*base_key, None), (*base_key, r_ver) if r_ver else None):
                    if ck is None:
                        continue
                    ent = cache.get(ck)
                    if ent is not None and ent[0] is not None:
                        cache.pop(ck, None)
                    _STATE_DIR_SIGS.pop(ck, None)
    else:
        if has_local:
            cache = srv_attr("_CACHE", _CACHE)
            with _CACHE_LOCK:
                sig = _STATE_DIR_SIGS.get(key)
                ent = cache.get(key)
                if sig is not None and ent is not None and ent[0] is not None:
                    sig_ver, saved_ver_mt, saved_act_mt = sig
                    cur_ver_mt = _dir_mtime_ns(orch_dir / sig_ver) if sig_ver else 0
                    cur_act_mt = _dir_mtime_ns(orch_dir / "active")
                    if cur_ver_mt != saved_ver_mt or cur_act_mt != saved_act_mt:
                        cache.pop(key, None)
                        _STATE_DIR_SIGS.pop(key, None)
                        if requested_version is None and sig_ver:
                            cache.pop((*base_key, sig_ver), None)
                            _STATE_DIR_SIGS.pop((*base_key, sig_ver), None)
                        elif requested_version is not None:
                            cache.pop((*base_key, None), None)
                            _STATE_DIR_SIGS.pop((*base_key, None), None)
        fut = srv_attr("_snapshot_future", _snapshot_future)(key, snapshot, srv_attr("CACHE_TTL_SEC", CACHE_TTL_SEC))
        payload = fut.result()
        # Alias resolved version <-> None so UI (requested_version=None) and watcher/overseer
        # (requested_version="v0.2.0") share the same cached snapshot without double computation.
        if isinstance(payload, dict) and isinstance(payload.get("project"), dict):
            resolved_ver = str(payload["project"].get("version") or "")
            versions_list = payload["project"].get("versions") or []
            if resolved_ver:
                dir_sig = (
                    resolved_ver,
                    _dir_mtime_ns(orch_dir / resolved_ver) if has_local else 0,
                    _dir_mtime_ns(orch_dir / "active") if has_local else 0,
                )
                cache = srv_attr("_CACHE", _CACHE)
                with _CACHE_LOCK:
                    if len(_STATE_DIR_SIGS) >= 512:
                        _STATE_DIR_SIGS.clear()
                    entry = cache.get(key)
                    if entry is not None and entry[1] is fut and entry[0] is not None:
                        if has_local:
                            _STATE_DIR_SIGS[key] = dir_sig
                        if requested_version is None:
                            alias_k = (*base_key, resolved_ver)
                            if alias_k not in cache:
                                cache[alias_k] = entry
                                if has_local:
                                    _STATE_DIR_SIGS[alias_k] = dir_sig
                        elif versions_list and resolved_ver == versions_list[0]:
                            alias_k = (*base_key, None)
                            if alias_k not in cache:
                                cache[alias_k] = entry
                                if has_local:
                                    _STATE_DIR_SIGS[alias_k] = dir_sig
    return _copy_state_response(payload, projects_list, project_name_override, github_url)


def _collect_state_snapshot(
    effective_dir: Path, orch_dir: Path, has_local: bool, project_id: str, requested_version: str | None,
    github_slug: str | None, project_name_override: str | None, github_url: str, *, fresh: bool = False,
) -> dict[str, Any]:
    now = time.time()
    worktrees = srv_attr("get_worktrees", get_worktrees)(effective_dir) if has_local else []
    refs = srv_attr("_collect_git_refs", _collect_git_refs)(effective_dir) if has_local else None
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
                    status_deadline = srv_attr("time", time).monotonic() + STATUS_WAIT_SEC
                # Never promote an exit using a clean poll from a running or previous attempt.
                attempt = ((run or {}).get("run_id"), (run or {}).get("exit_code"))
                poll = srv_attr("_snapshot_future", _snapshot_future)(
                    ("status", project_id, effective_dir, orch_dir, wt_p, br_name, tip, attempt),
                    lambda: srv_attr("_read_git_status", _read_git_status)(str(wt_p)), STATUS_TTL_SEC, background=True,
                )
            git_info_cache[gkey] = get_worktree_git_info(
                effective_dir if has_local else None, wt_p, br_name, b_sha,
                existing_branches=existing_branch_names, tip_sha=tip,
                status_future=poll, status_deadline=status_deadline or 0,
            )
            if not inventory_known and has_local and is_git_repo(effective_dir):
                git_info_cache[gkey].update(worktree_status="unknown", dirty_known=False, dirty_count=None)
        return git_info_cache[gkey]

    gh_slug = (github_slug or "").strip() or (srv_attr("_parse_github_slug", _parse_github_slug)(effective_dir) if has_local else None)
    if gh_slug:
        gh_snapshot = srv_attr("fetch_github_spec_prs", fetch_github_spec_prs)(effective_dir if has_local else None, orch_dir if has_local else None, force_refresh=False, github_slug=gh_slug)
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
        if isinstance(rpid, int) and not srv_attr("pid_alive", pid_alive)(rpid):
            any_stage_alive = any(
                isinstance(s, dict) and isinstance(s.get("pid"), int) and srv_attr("pid_alive", pid_alive)(s["pid"])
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
            if pid_i is not None and pid_i > 0 and not srv_attr("pid_alive", pid_alive)(pid_i):
                continue
            em = exit_markers.get(tid)
            if isinstance(em, dict):
                act_run = str(data.get("run_id") or "")
                em_run = str(em.get("run_id") or "")
                if act_run and em_run and act_run == em_run and (pid_i is None or not srv_attr("pid_alive", pid_alive)(pid_i)):
                    continue
            active_meta[tid] = data

    # Parse version logs (or root orchestrator logs if no version folder exists) using os.scandir()
    ver_log_dir = orch_dir / version if (orch_dir / version).is_dir() else orch_dir
    raw_log_metas: list[dict[str, Any]] = []
    if ver_log_dir.is_dir():
        log_entries: list[tuple[float, Path]] = []
        try:
            with os.scandir(ver_log_dir) as it:
                for entry in it:
                    name = entry.name
                    if not name.endswith(".log"):
                        continue
                    if (
                        name in ("health.log", "alerts.log", "pipeline-runner.log", "monitor.log")
                        or name.startswith("stage-action-")
                    ):
                        continue
                    try:
                        if not entry.is_file():
                            continue
                        log_entries.append((entry.stat().st_mtime, Path(entry.path)))
                    except OSError:
                        continue
        except OSError:
            pass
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
        # Validate refs and cache full-SHA object-ID proofs permanently in _IMMUTABLE_GIT_CACHE.
        def query() -> str:
            return srv_attr("run_cmd", run_cmd)(["git", "-C", str(effective_dir), *args]).strip()

        is_full_sha_query = False
        if args and args[0] == "show" and len(args) >= 4:
            if not valid_git_ref(args[3]):
                return ""
            is_full_sha_query = bool(_FULL_GIT_SHA_RE.fullmatch(args[3]))
        elif args and args[0] == "merge-base" and len(args) >= 3:
            if not (valid_git_ref(args[1]) and valid_git_ref(args[2])):
                return ""
            is_full_sha_query = bool(_FULL_GIT_SHA_RE.fullmatch(args[1]) and _FULL_GIT_SHA_RE.fullmatch(args[2]))

        if is_full_sha_query:
            imm_key = ("git-proof", str(effective_dir), args)
            hit, cached = immutable_git_cache_get(imm_key)
            if hit:
                return cached
            out = query()
            if out:
                immutable_git_cache_set(imm_key, out)
            return out
        if fresh:
            return query()
        return srv_attr("_snapshot_future", _snapshot_future)(("git-proof", effective_dir, args), query, 60.0).result()

    # Find impl branch HEAD to check merged tickets (reusing single git for-each-ref snapshot)
    impl_merged_branches: set[str] = set()
    impl_merge_by_parent: dict[str, dict[str, Any]] = {}
    impl_merge_by_branch: dict[str, dict[str, Any]] = {}
    impl_base_sha = local_branches.get(f"{version}-impl")
    merge_known = False
    if impl_base_sha and inventory_known and valid_git_ref(impl_base_sha):
        is_full_impl_sha = bool(_FULL_GIT_SHA_RE.fullmatch(impl_base_sha))
        branches_sig = tuple(sorted(local_branches.items()))
        merged_key = ("branch-merged", str(effective_dir), impl_base_sha, branches_sig)
        merged_hit = False
        merged_out: str | None = None
        if is_full_impl_sha:
            merged_hit, cached_merged = immutable_git_cache_get(merged_key)
            if merged_hit:
                impl_merged_branches = set(cached_merged)
        if not merged_hit:
            merged_out = srv_attr("_command_output", _command_output)(
                ["git", "-C", str(effective_dir), "branch", "--merged", impl_base_sha],
                timeout=3.0,
            )
            for line in (merged_out or "").splitlines():
                b = line.strip().lstrip("*+ ").strip()
                if b:
                    impl_merged_branches.add(b)
            if is_full_impl_sha and merged_out is not None:
                immutable_git_cache_set(merged_key, frozenset(impl_merged_branches))

        merges_key = ("impl-merges", str(effective_dir), impl_base_sha)
        merges_hit = False
        merges_out: str | None = None
        if is_full_impl_sha:
            merges_hit, cached_merges = immutable_git_cache_get(merges_key)
            if merges_hit:
                c_by_parent, c_by_branch = cached_merges
                impl_merge_by_parent = dict(c_by_parent)
                impl_merge_by_branch = dict(c_by_branch)
        if not merges_hit:
            merges_out = srv_attr("_command_output", _command_output)(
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
                    "--",
                ],
                timeout=3.0,
            )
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
            if is_full_impl_sha and merges_out is not None:
                immutable_git_cache_set(merges_key, (dict(impl_merge_by_parent), dict(impl_merge_by_branch)))

        merge_known = (merged_hit or merged_out is not None) and (merges_hit or merges_out is not None)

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
                    if not (isinstance(st_pid_chk, int) and st_pid_chk > 0 and srv_attr("pid_alive", pid_alive)(st_pid_chk)):
                        continue
            if st_tid not in active_meta:
                if not watchdog_health["healthy"]:
                    continue
                st_pid = st_val.get("pid")
                if not (isinstance(st_pid, int) and st_pid > 0 and srv_attr("pid_alive", pid_alive)(st_pid)):
                    continue
            status_tickets[st_tid] = st_val

    live_processes_raw = srv_attr("get_live_processes", get_live_processes)(project_name_override or effective_dir.name) if has_local else []
    ps_stage_start_pids, ps_run_pids = _build_ps_stage_lookup(effective_dir if has_local else None, version, live_processes_raw)
    pstate_dict = pipeline_state if isinstance(pipeline_state, dict) else None
    pm_terminal = bool(
        pstate_dict
        and str(((pstate_dict.get("stages") or {}).get("PRODUCT-MANAGER") or {}).get("status") or "")
        in ("completed", "skipped", "failed")
    )
    pstate_phase = str((pstate_dict or {}).get("phase") or "").upper().replace("_", "-")
    pstate_stages = (pstate_dict or {}).get("stages") or {}

    def _has_live_stage_process(sid: str) -> bool:
        if not has_local or not version:
            return False
        alias_ids = _stage_reset_id_set(sid, version)
        launched_pid = _get_live_launched_pid(orch_dir, version, alias_ids)
        if launched_pid is not None and not _is_runner_moved_past_stage(pstate_dict, sid, launched_pid):
            return True
        for alias in alias_ids:
            for pid in ps_stage_start_pids.get(alias, ()):
                if not _is_runner_moved_past_stage(pstate_dict, sid, pid):
                    return True
        if ps_run_pids:
            for pid, flags in ps_run_pids:
                is_match = False
                if sid == "PRODUCT-MANAGER" and not pm_terminal and "--skip-pm" not in flags:
                    is_match = True
                elif sid in ("SOFTWARE-ARCHITECT", "ORCHESTRATOR", "RELEASE-LOCK") and pstate_dict is not None:
                    st_dict = pstate_stages.get(sid)
                    st_val = str((st_dict or {}).get("status") or "").lower()
                    if st_val == "running" or (pstate_phase == sid and st_val not in ("completed", "skipped", "failed")):
                        is_match = True
                if is_match and not _is_runner_moved_past_stage(pstate_dict, sid, pid):
                    return True
        return False

    briefs_index, briefs_sorted_names = _index_briefs_dir(orch_dir, version) if has_local else ({}, [])
    orch_resolved = orch_dir.resolve() if has_local else orch_dir

    def _lookup_brief(tid: str, act_meta: dict[str, Any] | None) -> tuple[str | None, int]:
        if act_meta and act_meta.get("brief_file"):
            p = Path(str(act_meta["brief_file"]))
            if p.is_file():
                try:
                    rel = p.resolve().relative_to(orch_resolved).as_posix()
                    return rel, p.stat().st_size
                except (OSError, ValueError):
                    pass
        exact = briefs_index.get(f"{tid}.md")
        if exact is not None:
            return exact
        if briefs_sorted_names:
            for name in briefs_sorted_names:
                if name.startswith(tid):
                    return briefs_index[name]
        return None, 0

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
        brief_rel, brief_bytes = _lookup_brief(tid, act)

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
        runner_alive = bool(isinstance(runner_pid, int) and srv_attr("pid_alive", pid_alive)(runner_pid))

        pm_cold_runs = runs_by_ticket.get("PM-COLD-REVIEW", [])
        pm_cold_active = active_meta.get("PM-COLD-REVIEW")
        pm_cold_live = status_tickets.get("PM-COLD-REVIEW") if (watchdog_health["healthy"] or pm_cold_active is not None) else None
        pm_cold_pid = pm_cold_state.get("pid")
        pm_cold_running = bool(
            pm_cold_active
            or pm_cold_live
            or (str(pm_cold_state.get("status") or "") == "running" and isinstance(pm_cold_pid, int) and srv_attr("pid_alive", pid_alive)(pm_cold_pid))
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
                        (isinstance(stage_pid, int) and srv_attr("pid_alive", pid_alive)(stage_pid))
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

            node_dict: dict[str, Any] = {
                "id": sid,
                "kind": "pipeline",
                "title": title,
                "owner": owner,
                "role_key": role_key,
                "model_source": eff_src,
                "provider": prov,
                "model": mod,
                "thinking": think,
                "runtime": (latest or {}).get("runtime") or ("codex" if "codex" in prov.lower() else "agy"),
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
            if sid in REVIEW_REMEDIATION_PASS_STAGES:
                node_dict["remediation_passes"] = get_stage_remediation_passes(sid)
            return node_dict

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
                if str(pm_cold_state.get("status") or "") in ("completed", "failed", "skipped")
                else (
                    pm_telemetry["cold_review"]["status"]
                    if pm_telemetry["cold_review"]["status"] in ("completed", "failed", "skipped")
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
            or (str(cold_state.get("status") or "") == "running" and isinstance(cold_pid, int) and srv_attr("pid_alive", pid_alive)(cold_pid))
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
                if str(cold_state.get("status") or "") in ("completed", "failed", "skipped")
                else (
                    arch_telemetry["cold_review"]["status"]
                    if arch_telemetry["cold_review"]["status"] in ("completed", "failed", "skipped")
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
            brief_rel, brief_bytes = _lookup_brief(primary_tid, act)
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
                # Hard-Strict Baseline: EVERY post-execution stage (including RELEASE-LOCK) requires an affirmative
                # verdict outside fenced code blocks, not merely exit code 0.
                raw_log_text = _read_latest_run_log(orch_dir, runs)
                text = strict_baseline.strip_fenced_blocks(raw_log_text).replace("*", "").replace("`", "")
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
                allowed = (
                    {"APPROVED", "CHANGES APPLIED", "PASS"}
                    if stage_id == "CODE-REVIEW"
                    else {"PASS", "APPROVED"}
                )
                if stage_id == "STAGE1-GATES" and not verdicts and (md.get("gates") or []):
                    gate_decs = [str(g.get("decision") or "").upper() for g in md["gates"] if isinstance(g, dict)]
                    if gate_decs and all(d == "PASS" for d in gate_decs):
                        verdicts = ["PASS"]
                if stage_id == "RELEASE-LOCK" and not verdicts and version in (git_tags or set()):
                    verdicts = ["PASS"]
                verdict_failed |= not verdicts or verdicts[-1].upper() not in allowed
                # For non-remediation stages (STAGE1-GATES, CODE-REVIEW, RELEASE-LOCK), reject any earlier FAIL/BLOCKED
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
                    _reconcile_failed_review_md(stage_id, md)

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
            n["status"] == "running" and type(pid) is int and pid > 0 and srv_attr("pid_alive", pid_alive)(pid)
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
        previews = [p.relative_to(orch_dir).as_posix() for p in sorted(preview_dir.glob("*.png"))]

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

    token_summary = collect_token_telemetry(orch_dir if has_local else None, version)
    overseer_snapshot = {"status": "retired", "retired": True, "busy": False, "anomalies": []}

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
        "overseer": overseer_snapshot,
        "token_summary": token_summary,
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


