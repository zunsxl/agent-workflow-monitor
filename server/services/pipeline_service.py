"""Business logic for pipeline execution, stage actions, run overrides, and subprocess lifecycle."""

from __future__ import annotations

import datetime
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any

from server.services.models_service import get_role_defaults
from server.services.overseer_service import wake_overseer
from server.services.projects_service import get_worktrees, is_git_repo, resolve_orch_dir
from server.state import (
    EXIT_FOOTER_RE,
    PIPELINE_ROLE_ALIASES,
    PRIMARY_AUTO_START_STAGES,
    VALID_THINKING_LEVELS,
    VERSION_DIR_RE,
    _ACTIVE_LAUNCHES,
    _AUTO_START_LOCK,
    _AUTO_START_STATE,
    _LAUNCH_LOCK,
    _OVERRIDES_LOCK,
    _RESETTING_STAGES,
    _invalidate_project_cache,
    _resolve_pipeline_script,
    _save_persisted_auto_start_stages,
    atomic_write_json,
    get_project_profile,
    get_striped_lock,
    is_path_within,
    pid_alive,
    run_cmd,
    safe_getpgid,
    safe_read_json,
    safe_read_tail,
    srv_attr,
    terminate_process_tree,
    valid_cli_value,
    valid_git_ref,
)

_VERSION_LOCKS_META = threading.Lock()
_VERSION_LOCKS: dict[tuple[str, str], threading.RLock] = {}


def _version_lock(orch_dir: Path, version: str) -> threading.RLock:
    """Return a striped reentrant lock scoped to ``(orch_dir_resolved, version)``."""
    try:
        o_key = str(orch_dir.resolve())
    except OSError:
        o_key = str(orch_dir)
    return get_striped_lock(_VERSION_LOCKS, _VERSION_LOCKS_META, (o_key, str(version)), reentrant=True)


def _popen_session_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        return {"creationflags": flags} if flags else {}
    return {"start_new_session": True}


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
    project_dir: Path | None = None,
) -> None:
    """Track an in-flight spawned pipeline/stage subprocess and reap it cleanly upon exit."""
    key = (str(orch_dir.resolve()), version, stage_id)
    pgid = safe_getpgid(proc.pid) or proc.pid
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
        _invalidate_project_cache(orch_dir=orch_dir, project_dir=project_dir)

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
            if isinstance(pid, int) and pid > 0 and srv_attr("pid_alive", pid_alive)(pid):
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
        if srv_attr("_terminate_pgid_or_pid", _terminate_pgid_or_pid)(entry.get("pgid"), entry.get("pid")):
            stopped.append(sid)
        proc = entry.get("proc")
        if proc is not None and hasattr(proc, "wait"):
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass
        with _LAUNCH_LOCK:
            if _ACTIVE_LAUNCHES.get(k) is entry:
                _ACTIVE_LAUNCHES.pop(k, None)
    return stopped


def _valid_cli_value(val: str) -> bool:
    return not val or valid_cli_value(val)


def _valid_role_cli_value(val: str) -> bool:
    if not val:
        return True
    s = str(val).strip()
    if not s or s.startswith("-"):
        return False
    norm = PIPELINE_ROLE_ALIASES.get(s.lower())
    if norm:
        return True
    return valid_cli_value(s)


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
    if (branch and not valid_git_ref(branch)) or (head_sha and not valid_git_ref(head_sha)):
        return HTTPStatus.BAD_REQUEST, {"error": "Invalid branch or head_sha value"}
    if isinstance(overrides, dict):
        for rk, rv in overrides.items():
            if not isinstance(rv, dict):
                continue
            for field in ("provider", "model"):
                fval = str(rv.get(field) or "").strip()
                if fval and not valid_cli_value(fval):
                    return HTTPStatus.BAD_REQUEST, {"error": f"Invalid {field} '{fval}' for {rk}"}
            tval = str(rv.get("thinking") or "").strip().lower()
            if tval and tval not in VALID_THINKING_LEVELS:
                return HTTPStatus.BAD_REQUEST, {"error": f"Invalid thinking level '{tval}' for {rk}"}

    ver_dir = orch_dir / version
    ver_dir.mkdir(parents=True, exist_ok=True)
    role_defaults = get_role_defaults(project_dir)

    with _version_lock(orch_dir, version):
        orch_key = str(orch_dir.resolve())
        with _LAUNCH_LOCK:
            resetting = any(k[0] == orch_key and k[1] == version for k in _RESETTING_STAGES)
        if resetting:
            return HTTPStatus.CONFLICT, {"error": f"Stage reset is in progress for {version}. Retry once reset completes."}
        existing = safe_read_json(ver_dir / "pipeline-state.json") or {}
        rpid = existing.get("runner_pid")
        if existing.get("status") == "running" and isinstance(rpid, int) and srv_attr("pid_alive", pid_alive)(rpid):
            return HTTPStatus.CONFLICT, {"error": f"Pipeline already running for {version} (pid={rpid})."}
        if isinstance(existing.get("stages"), dict):
            for st_id, st_obj in existing["stages"].items():
                if isinstance(st_obj, dict) and st_obj.get("status") == "running":
                    spid = st_obj.get("pid")
                    if isinstance(spid, int) and spid > 0 and srv_attr("pid_alive", pid_alive)(spid):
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
                    if isinstance(apid, int) and apid > 0 and srv_attr("pid_alive", pid_alive)(apid):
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
        atomic_write_json(ov_path, {"roles": merged_roles}, indent=2)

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
        with runner_log.open("a", encoding="utf-8") as fh:
            proc = subprocess.Popen(
                cmd,
                cwd=str(project_dir),
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                env=srv_attr("_remediation_pass_child_env")(),
                close_fds=True,
                **_popen_session_kwargs(),
            )
        _register_launched_proc(orch_dir, version, "__PIPELINE__", proc, project_dir=project_dir)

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

    _invalidate_project_cache(project_id=project_id, orch_dir=orch_dir, project_dir=project_dir)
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
                atomic_write_json(fp, payload, indent=2)

    if cleared or removed_files:
        _invalidate_project_cache(orch_dir=orch_dir)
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
        if sp.get("status") == "running" and isinstance(rpid, int) and rpid > 0 and srv_attr("pid_alive", pid_alive)(rpid):
            return {"*"}
        stages = sp.get("stages")
        if isinstance(stages, dict):
            for sid, st_obj in stages.items():
                if not isinstance(st_obj, dict):
                    continue
                pid = st_obj.get("pid")
                if isinstance(pid, int) and pid > 0 and srv_attr("pid_alive", pid_alive)(pid):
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
            if isinstance(pid, int) and pid > 0 and srv_attr("pid_alive", pid_alive)(pid):
                sid = str(meta.get("ticket_id") or af.stem)
                mapped_sid = srv_attr("match_post_impl_stage")(sid, version) or sid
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
            if isinstance(pid, int) and pid > 0 and srv_attr("pid_alive", pid_alive)(pid):
                if k_sid == "__PIPELINE__":
                    return {"*"}
                mapped_sid = srv_attr("match_post_impl_stage")(k_sid, version) or k_sid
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
                    if field == "thinking":
                        if val.lower() not in VALID_THINKING_LEVELS:
                            return HTTPStatus.BAD_REQUEST, {
                                "error": f"Invalid thinking level '{val}' for {rk}. Valid: {', '.join(VALID_THINKING_LEVELS)}"
                            }
                        cur[field] = val.lower()
                    else:
                        if not valid_cli_value(val):
                            return HTTPStatus.BAD_REQUEST, {
                                "error": f"Invalid {field} '{val}' for {rk}."
                            }
                        cur[field] = val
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
            atomic_write_json(ov_path, payload, indent=2)

    _invalidate_project_cache(orch_dir=orch_dir)
    return HTTPStatus.OK, {
        "saved": True,
        "version": version,
        "updated": updated_keys,
        "cleared": cleared_keys,
        "roles": roles_map,
        "sources": sources_map,
    }


def _terminate_pgid_or_pid(pgid: Any, pid: Any) -> bool:
    """Terminate a child process or process group cleanly across POSIX and Windows."""
    pgid_i = pgid if isinstance(pgid, int) and pgid > 0 else None
    pid_i = pid if isinstance(pid, int) and pid > 0 else None
    if pgid_i is None and pid_i is None:
        return False
    my_pid = os.getpid()
    my_pgid = safe_getpgid(my_pid)
    if pid_i == my_pid:
        return False
    if pgid_i == my_pgid:
        pgid_i = None
        if pid_i is None:
            return False
    target_pid = pid_i if pid_i is not None else pgid_i
    return terminate_process_tree(target_pid, pgid_i)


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
        srv_attr("_terminate_pgid_or_pid", _terminate_pgid_or_pid)(meta.get("pgid"), meta.get("pid"))
        log_file = str(meta.get("log_file") or "")
        already_exited = False
        if log_file:
            log_path = Path(log_file)
            if is_path_within(log_path, orch_dir) and log_path.is_file():
                try:
                    tail = safe_read_tail(log_path, max_lines=20)
                    if EXIT_FOOTER_RE.search(tail):
                        already_exited = True
                    else:
                        with log_path.open("a", encoding="utf-8") as fh:
                            fh.write(f"\n=== ORCHESTRATOR CHILD EXIT code=-15 utc={done_utc} ===\n")
                except OSError:
                    pass
        exit_path = active_dir / f"{tid}.exit.json"
        try:
            if not already_exited or not exit_path.is_file():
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
                atomic_write_json(exit_path, exit_payload, indent=2)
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
    cand_pgid = safe_getpgid(pid)
    my_pgid = safe_getpgid(os.getpid())
    if cand_pgid and cand_pgid > 0 and cand_pgid != my_pgid:
        pgid = cand_pgid
    return srv_attr("_terminate_pgid_or_pid", _terminate_pgid_or_pid)(pgid, pid)


def _parse_pipeline_cli_tokens(cmd: str) -> tuple[str, dict[str, str], str] | None:
    """Parse a `pipeline.py` command line into `(subcommand, flags_map, script_token)` using exact tokens."""
    if "pipeline.py" not in cmd:
        return None
    try:
        raw_tokens = shlex.split(cmd, posix=(os.name != "nt"))
    except ValueError:
        raw_tokens = cmd.split()
    tokens = [
        (t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"') else t)
        for t in raw_tokens
    ]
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
    procs = live_procs if live_procs is not None else srv_attr("get_live_processes")(project_dir.name if project_dir else "")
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
            if isinstance(pid, int) and pid > 0 and srv_attr("pid_alive", pid_alive)(pid):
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
                if isinstance(pid, int) and pid > 0 and srv_attr("pid_alive", pid_alive)(pid):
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
                if isinstance(pid, int) and pid > 0 and srv_attr("pid_alive", pid_alive)(pid):
                    return pid
        if pstate.get("status") == "running" and stage_id in ("PRODUCT-MANAGER", "SOFTWARE-ARCHITECT", "ORCHESTRATOR", "RELEASE-LOCK"):
            rpid = pstate.get("runner_pid")
            if isinstance(rpid, int) and rpid > 0 and srv_attr("pid_alive", pid_alive)(rpid):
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
            wts = srv_attr("get_worktrees", get_worktrees)(project_dir) if is_git_repo(project_dir) else []
            _, spec_text = srv_attr("read_tech_spec_text")(project_dir, wts, version)
            spec_tickets, _ = srv_attr("parse_tech_spec")(spec_text)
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
                run = srv_attr("parse_log_metadata")(path, orch_dir)
            except OSError:
                continue
            if run["ticket_id"] != sid:
                continue
            record = {k: run[k] for k in ("ticket_id", "run_id", "dispatch_utc", "rel_path", "exit_code", "attempt")}
            act = active if active.get("run_id") == run["run_id"] else {}
            prompt = srv_attr("_remediation_prompt")(orch_dir, version, sid, run, exact=True)
            record.update(srv_attr("_remediation_lineage")(sid, act, [run], prompt))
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
                    srv_attr("_terminate_pgid_or_pid", _terminate_pgid_or_pid)(st_obj.get("pgid"), st_obj.get("pid"))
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
                if stage_was_running and isinstance(rpid, int) and rpid > 0 and srv_attr("pid_alive", pid_alive)(rpid):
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
                    atomic_write_json(sp, state, indent=2)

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
                            if srv_attr("parse_log_metadata")(fp, orch_dir).get("ticket_id") != sid:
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
                for wt in srv_attr("get_worktrees", get_worktrees)(project_dir):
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
                        srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "worktree", "remove", "--force", str(spec_wt)], timeout=90.0)
                        if spec_wt.exists():
                            shutil.rmtree(spec_wt, ignore_errors=True)
                        removed_worktrees.append(str(spec_wt))
                if spec_cands:
                    srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "worktree", "prune"], timeout=15.0)
        elif stage_id not in ("ORCHESTRATOR", "RELEASE-LOCK"):
            branch_names = {f"{version}-impl-{sid}" for sid in ids}
            if stage_id == "CODE-REVIEW":
                branch_names.add(f"{version}-impl-code-review")
            protected_branches = {"main", "master", f"{version}-spec", f"{version}-impl"}
            all_wts = srv_attr("get_worktrees", get_worktrees)(project_dir)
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
                    srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "worktree", "remove", "--force", str(wp)], timeout=90.0)
                    if wp.exists():
                        shutil.rmtree(wp, ignore_errors=True)
                    removed_worktrees.append(str(wp))
            srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "worktree", "prune"], timeout=15.0)
            for bname in sorted(branch_names):
                if bname not in protected_branches and valid_git_ref(bname):
                    srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "branch", "-D", bname], timeout=15.0)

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
        "removed_files": [Path(p).as_posix() for p in removed_files],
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
    if branch and not valid_git_ref(branch):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid branch: {branch}"}
    if role and not _valid_role_cli_value(role):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid role: {role}"}
    for field_name, field_val in (("provider", provider), ("model", model), ("thinking", thinking)):
        if not _valid_cli_value(field_val):
            return HTTPStatus.BAD_REQUEST, {"error": f"Invalid {field_name}: {field_val}"}
    if thinking and thinking.strip().lower() not in VALID_THINKING_LEVELS:
        return HTTPStatus.BAD_REQUEST, {
            "error": f"Invalid thinking level '{thinking}'. Valid: {', '.join(VALID_THINKING_LEVELS)}"
        }

    post_stage = srv_attr("match_post_impl_stage")(stage_id.replace("_", "-"), version)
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
                data["removed_files"] = sorted(
                    {Path(str(p)).as_posix() for p in ((data.get("removed_files") or []) + (fb.get("removed_files") or []))}
                )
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
            _invalidate_project_cache(project_id=project_id, orch_dir=orch_dir, project_dir=project_dir)
            if stage_id in PRIMARY_AUTO_START_STAGES and stage_id != "PRODUCT-MANAGER":
                sup_tok = srv_attr("_capture_handoff_upstream_token")(project_dir, orch_dir, version, stage_id)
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
        with _version_lock(orch_dir, version):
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
                        if srv_attr("_terminate_pgid_or_pid", _terminate_pgid_or_pid)(st_obj.get("pgid"), st_obj.get("pid")):
                            launched_stopped.append(sid)
        _invalidate_project_cache(project_id=project_id, orch_dir=orch_dir, project_dir=project_dir)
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

    # action in ("start", "resume"): perform potentially slow `ps` probe outside version lock,
    # then perform atomic fast check-and-spawn under the striped per-(orch_dir, version) lock.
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

    # Recollect outside the version lock. Neither the UI cache nor a watcher
    # decision is authorization to start (or resume) a review/release.
    gate = None
    if post_stage:
        try:
            evidence = srv_attr("_handoff_files")(orch_dir, version, stage_id=stage_id)
            state = srv_attr("collect_state")(project_dir, project_id or project_dir.name, [], requested_version=version,
                                  explicit_orch_rel=str(orch_dir.resolve()), fresh=True)
            if state["project"]["version"] == version:
                gate = next((n for n in state["nodes"] if n["kind"] == "milestone" and n["id"] == stage_id), None)
        except Exception:
            return HTTPStatus.CONFLICT, {"error": f"Cannot verify prerequisites for {stage_id}"}

    with _version_lock(orch_dir, version):
        orch_res_str = str(orch_dir.resolve())
        with _LAUNCH_LOCK:
            resetting = any(key[:2] == (orch_res_str, version) for key in _RESETTING_STAGES)
        if resetting:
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
                with _LAUNCH_LOCK:
                    still_resetting = any(key[:2] == (orch_res_str, version) for key in _RESETTING_STAGES)
                valid = (
                    gate and gate["prereqs_met"] and gate["status"] in ("ready", "failed")
                    and (not branch or branch == gate["launch_branch"])
                    and not still_resetting
                    and srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "rev-parse", "--verify",
                                 f"refs/heads/{version}-impl"]).strip() == gate["integration_sha"]
                    and evidence == srv_attr("_handoff_files")(orch_dir, version, stage_id=stage_id)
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

        child_env = srv_attr("_remediation_pass_child_env")(stage_id)
        if gate:
            child_env["WORKFLOW_INTEGRATION_SHA"] = gate["integration_sha"]
        runner_log = ver_dir / f"stage-action-{stage_id}.log"
        with runner_log.open("a", encoding="utf-8") as fh:
            proc = subprocess.Popen(
                cmd,
                cwd=str(project_dir),
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                env=child_env,
                close_fds=True,
                **_popen_session_kwargs(),
            )
        _register_launched_proc(orch_dir, version, stage_id, proc, role=role, project_dir=project_dir)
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
    _invalidate_project_cache(project_id=project_id, orch_dir=orch_dir, project_dir=project_dir)
    return HTTPStatus.OK, {
        "ok": True,
        "action": action,
        "version": version,
        "stage": stage_id,
        "pid": proc.pid,
        "log_file": str(runner_log),
    }




def stop_pipeline_run(project_dir: Path, version: str, orch_dir: Path | None = None) -> tuple[int, dict[str, Any]]:
    """Invoke orchestrator `pipeline.py stop` to halt an active pipeline and its version-scoped workers."""
    pipeline_script = _resolve_pipeline_script(project_dir)
    if pipeline_script is None or not pipeline_script.is_file():
        return HTTPStatus.BAD_REQUEST, {"error": f"Pipeline runner not found for {project_dir}"}
    if not VERSION_DIR_RE.match(version):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid version: {version}"}

    eff_orch_dir = orch_dir or resolve_orch_dir(project_dir, None)
    with _version_lock(eff_orch_dir, version):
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
        launched_stopped = _terminate_launched_procs(eff_orch_dir, version=version, stage_ids=None)
        extra_stopped = _terminate_active_files(eff_orch_dir, stage_ids=None, version=version)
        pstate = safe_read_json(eff_orch_dir / version / "pipeline-state.json")
        if isinstance(pstate, dict):
            rpid = pstate.get("runner_pid")
            if isinstance(rpid, int) and rpid > 0 and srv_attr("pid_alive", pid_alive)(rpid) and _terminate_pid_tree(rpid):
                launched_stopped.append("__PIPELINE__")
            if isinstance(pstate.get("stages"), dict):
                for sid, st_obj in pstate["stages"].items():
                    if isinstance(st_obj, dict) and st_obj.get("status") == "running":
                        if srv_attr("_terminate_pgid_or_pid", _terminate_pgid_or_pid)(st_obj.get("pgid"), st_obj.get("pid")):
                            launched_stopped.append(str(sid))
    _invalidate_project_cache(orch_dir=eff_orch_dir, project_dir=project_dir)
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


