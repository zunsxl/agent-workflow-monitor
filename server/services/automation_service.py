"""Business logic for per-stage auto-start handoffs, PR watching, and background watcher loop."""

from __future__ import annotations

import datetime
import re
import sys
import threading
import time
from collections import OrderedDict
from http import HTTPStatus
from pathlib import Path
from typing import Any

from server.services.github_service import _parse_github_slug, fetch_github_spec_prs
from server.services.overseer_service import tick_overseer_watchers
from server.services.pipeline_service import (
    _find_live_stage_pid,
    _get_live_launched_pid,
    _meta_matches_version,
    run_stage_action,
    start_pipeline_run,
)
from server.services.projects_service import MonitorConfig, resolve_orch_dir
from server.state import (
    AUTO_START_POLL_SEC,
    DEFAULT_REMEDIATION_PASSES,
    HANDOFF_POLL_SEC,
    MAX_REMEDIATION_PASSES,
    MIN_REMEDIATION_PASSES,
    OVERSEER_HEARTBEAT_SEC,
    POST_EXEC_AUTO_START_STAGES,
    PR_CACHE_TTL_SEC,
    PRIMARY_AUTO_START_STAGES,
    REVIEW_REMEDIATION_PASS_STAGES,
    VERSION_DIR_RE,
    _AUTO_START_LOCK,
    _AUTO_START_STAGE_ALIASES,
    _AUTO_START_STATE,
    _CACHE,
    _CACHE_LOCK,
    _LAUNCH_LOCK,
    _PR_CACHE,
    _PR_CACHE_LOCK,
    _RESETTING_STAGES,
    _clean_pi_child_env,
    _coerce_remediation_passes,
    _invalidate_project_cache,
    _resolve_pipeline_script,
    _save_persisted_auto_start_stages,
    persistence_pipeline,
    pid_alive,
    safe_read_json,
    srv_attr,
)

_SEEN_KEYS_MAX = 2000
_SEEN_KEYS_ORDER: OrderedDict[str, None] = OrderedDict()
_HANDOFF_SEEN_ORDER: OrderedDict[str, None] = OrderedDict()
_PR_REUSE_FRESH_SEC = 25.0


def _add_bounded_seen_key(seen_set: set[str], order_map: OrderedDict[str, None], key: str) -> None:
    """Insert ``key`` into ``seen_set`` and prune oldest entries if size exceeds ``_SEEN_KEYS_MAX``."""
    # Re-sync if a test replaced or cleared seen_set externally.
    if not seen_set:
        order_map.clear()
    elif len(order_map) > len(seen_set) + 64:
        for stale_k in list(order_map.keys()):
            if stale_k not in seen_set:
                order_map.pop(stale_k, None)
    seen_set.add(key)
    order_map[key] = None
    order_map.move_to_end(key)
    while len(seen_set) > _SEEN_KEYS_MAX:
        if order_map:
            oldest, _ = order_map.popitem(last=False)
            seen_set.discard(oldest)
        else:
            seen_set.pop()


def _discard_seen_key(seen_set: set[str], order_map: OrderedDict[str, None], key: str) -> None:
    seen_set.discard(key)
    order_map.pop(key, None)


def _invalidate_automation_state_caches(config: MonitorConfig | None = None) -> None:
    """Invalidate dashboard state snapshots for monitored projects without wiping immutable caches or status polls."""
    if config is not None:
        try:
            projects = config.get_projects()
        except Exception:
            projects = []
        for proj in projects:
            pid = str(proj.get("id") or "")
            p_dir = Path(proj["path"]) if proj.get("path") else None
            o_dir = Path(proj["orch_dir"]) if proj.get("orch_dir") else (
                resolve_orch_dir(p_dir, config.explicit_orch_rel) if p_dir else None
            )
            _invalidate_project_cache(project_id=pid or None, orch_dir=o_dir, project_dir=p_dir)
    # Also evict any unattached "state" snapshots (e.g. direct collect_state calls) while keeping
    # git status polls, audit caches, project lists, and immutable git proofs intact.
    cache = srv_attr("_CACHE", _CACHE)
    with _CACHE_LOCK:
        for k in list(cache.keys()):
            if isinstance(k, tuple) and k and k[0] == "state":
                cache.pop(k, None)


def _pr_cache_needs_refresh(project_dir: Path, github_slug: str | None) -> bool:
    """Return False when cached PR data is fresher than 25s so periodic polling avoids duplicate `gh pr list` calls."""
    slug = (github_slug or "").strip() or (srv_attr("_parse_github_slug", _parse_github_slug)(project_dir) if project_dir.is_dir() else None)
    key = ((slug or "").lower(), str(project_dir.resolve()))
    with _PR_CACHE_LOCK:
        cached = srv_attr("_PR_CACHE", _PR_CACHE).get(key)
    if not cached:
        return True
    age = srv_attr("time", time).monotonic() - float(cached[0])
    fresh_window = min(_PR_REUSE_FRESH_SEC, float(srv_attr("PR_CACHE_TTL_SEC", PR_CACHE_TTL_SEC)))
    return age >= fresh_window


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
            _SEEN_KEYS_ORDER.clear()
            _AUTO_START_STATE.setdefault("stages", {sid: False for sid in PRIMARY_AUTO_START_STAGES})
            _AUTO_START_STATE["stages"]["PRODUCT-MANAGER"] = False
            stages_copy = dict(_AUTO_START_STATE["stages"])
        _save_persisted_auto_start_stages(stages_copy)
        _invalidate_automation_state_caches(config)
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
        snap = srv_attr("fetch_github_spec_prs", fetch_github_spec_prs)(p_dir, o_dir, force_refresh=False, github_slug=proj.get("github_slug") or None)
        for pr in snap.get("prs", []):
            seen.add(_pr_seen_key(proj["id"], pr))

    with _AUTO_START_LOCK:
        _AUTO_START_STATE["enabled"] = True
        _AUTO_START_STATE["armed_utc"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _SEEN_KEYS_ORDER.clear()
        bounded_seen: set[str] = set()
        for sk in seen:
            _add_bounded_seen_key(bounded_seen, _SEEN_KEYS_ORDER, sk)
        _AUTO_START_STATE["seen_keys"] = bounded_seen
        _AUTO_START_STATE.setdefault("stages", {sid: False for sid in PRIMARY_AUTO_START_STAGES})
        _AUTO_START_STATE["stages"]["PRODUCT-MANAGER"] = True
        stages_copy = dict(_AUTO_START_STATE["stages"])
    _save_persisted_auto_start_stages(stages_copy)
    _invalidate_automation_state_caches(config)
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
            kept = {
                k for k in _AUTO_START_STATE.get("handoff_seen_keys", set()) if f":{norm}:" not in k
            }
            _AUTO_START_STATE["handoff_seen_keys"] = kept
            for stale_k in [k for k in _HANDOFF_SEEN_ORDER if k not in kept]:
                _HANDOFF_SEEN_ORDER.pop(stale_k, None)
        stages_copy = dict(_AUTO_START_STATE["stages"])
        sup_copy = dict(reset_sup)
    _save_persisted_auto_start_stages(stages_copy, reset_suppressed=sup_copy)
    _invalidate_automation_state_caches(config)

    if enabled and trigger_handoffs:
        srv_attr("check_and_auto_start_handoffs", check_and_auto_start_handoffs)(config)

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
    _invalidate_automation_state_caches(None)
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
                mapped = srv_attr("match_post_impl_stage")(cand_tid, version)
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
            st = srv_attr("collect_state")(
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
        gh_slug = (proj.get("github_slug") or "").strip() or srv_attr("_parse_github_slug", _parse_github_slug)(p_dir)
        active_gh_versions: set[str] | None = None
        if gh_slug:
            gh_snap = srv_attr("fetch_github_spec_prs", fetch_github_spec_prs)(p_dir, o_dir, force_refresh=False, github_slug=gh_slug)
            # Only apply strict closed-version filtering when GitHub responded cleanly (or cached versions exist)
            if not gh_snap.get("error") or gh_snap.get("github_versions"):
                active_gh_versions = set(gh_snap.get("github_versions") or [])
        for ver_dir in sorted(o_dir.iterdir()):
            if not ver_dir.is_dir() or ver_dir.name == "active" or not VERSION_DIR_RE.match(ver_dir.name):
                continue
            pstate = safe_read_json(ver_dir / "pipeline-state.json")
            pstate_dict = pstate if isinstance(pstate, dict) else {}
            rpid = pstate_dict.get("runner_pid")
            if pstate_dict.get("status") == "running" and isinstance(rpid, int) and srv_attr("pid_alive", pid_alive)(rpid):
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
                    st = srv_attr("collect_state")(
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
                    _add_bounded_seen_key(seen_h, _HANDOFF_SEEN_ORDER, hkey)
                status_code, resp = srv_attr("run_stage_action", run_stage_action)(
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
                        _discard_seen_key(_AUTO_START_STATE.get("handoff_seen_keys", set()), _HANDOFF_SEEN_ORDER, hkey)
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
        gh_slug = proj.get("github_slug") or None
        eff_force = True if force_refresh else _pr_cache_needs_refresh(p_dir, gh_slug)
        snap = srv_attr("fetch_github_spec_prs", fetch_github_spec_prs)(p_dir, o_dir, force_refresh=eff_force, github_slug=gh_slug)
        for pr in snap.get("prs", []):
            if pr.get("is_draft") or pr.get("pipeline_status") == "running":
                continue
            skey = _pr_seen_key(proj["id"], pr)
            with _AUTO_START_LOCK:
                if not _AUTO_START_STATE["enabled"] or skey in _AUTO_START_STATE["seen_keys"]:
                    continue
                _add_bounded_seen_key(_AUTO_START_STATE["seen_keys"], _SEEN_KEYS_ORDER, skey)

            status_code, resp = srv_attr("start_pipeline_run", start_pipeline_run)(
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
                    _discard_seen_key(_AUTO_START_STATE.get("seen_keys", set()), _SEEN_KEYS_ORDER, skey)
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


def _automation_watcher_loop(config: MonitorConfig, stop_event: threading.Event) -> None:
    """Decoupled background loops: fast 5s local handoffs + overseer never stall behind 30s GitHub `gh` polls."""

    def _pr_poll_worker() -> None:
        last_pr_poll = 0.0
        last_persistence_pr_poll = -persistence_pipeline.PR_POLL_INTERVAL_SECONDS
        while True:
            poll_sec = max(0.05, float(srv_attr("AUTO_START_POLL_SEC", AUTO_START_POLL_SEC)))
            handoff_sec = max(0.05, float(srv_attr("HANDOFF_POLL_SEC", HANDOFF_POLL_SEC)))
            persist_sec = max(1.0, float(persistence_pipeline.PR_POLL_INTERVAL_SECONDS))
            wait_sec = min(poll_sec, handoff_sec, persist_sec, 1.0)
            if stop_event.wait(wait_sec):
                return
            now = time.monotonic()
            if (now - last_pr_poll) >= poll_sec:
                last_pr_poll = now
                try:
                    # Reuse cached PR metadata when <25s old to avoid duplicate `gh pr list` calls.
                    srv_attr("check_and_auto_start_new_prs", check_and_auto_start_new_prs)(config, force_refresh=False)
                except Exception as exc:
                    print(f"[watcher] PR poll error: {exc}", file=sys.stderr, flush=True)
            if (now - last_persistence_pr_poll) >= persist_sec:
                last_persistence_pr_poll = now
                try:
                    persistence_pipeline.poll_and_activate_projects(config.get_projects())
                except Exception as exc:
                    print(f"[watcher] persistence PR poll error: {exc}", file=sys.stderr, flush=True)

    pr_thread = threading.Thread(target=_pr_poll_worker, name="automation-pr-poller", daemon=True)
    pr_thread.start()

    last_overseer_hb = 0.0
    try:
        while not stop_event.wait(srv_attr("HANDOFF_POLL_SEC", HANDOFF_POLL_SEC)):
            now = time.monotonic()
            try:
                srv_attr("check_and_auto_start_handoffs", check_and_auto_start_handoffs)(config)
            except Exception as exc:
                print(f"[watcher] handoff check error: {exc}", file=sys.stderr, flush=True)
            if (now - last_overseer_hb) >= OVERSEER_HEARTBEAT_SEC:
                last_overseer_hb = now
                try:
                    srv_attr("tick_overseer_watchers", tick_overseer_watchers)(config)
                except Exception as exc:
                    print(f"[watcher] overseer heartbeat error: {exc}", file=sys.stderr, flush=True)
    finally:
        pr_thread.join(timeout=1.5)


