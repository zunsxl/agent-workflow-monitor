"""HTTP handlers for Pipeline Overseer state and control actions."""

from __future__ import annotations

from http import HTTPStatus
from pathlib import Path
from typing import Any

from server.services.overseer_service import (
    get_overseer_snapshot,
    reset_overseer_state,
    sleep_overseer,
    stop_overseer_turn,
    trigger_overseer_turn,
    wake_overseer,
)
from server.state import VERSION_DIR_RE, srv_attr


def handle_get(handler: Any, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    if path != "/api/overseer":
        return False
    proj, _, err_status, err_msg = handler._resolve_strict_project(project_id)
    if proj is None:
        handler.send_json({"error": err_msg}, status=err_status)
        return True
    version = qs.get("version", [""])[0] or ""
    p_dir = Path(proj["path"]) if proj.get("path") else None
    o_dir = Path(proj["orch_dir"]) if proj.get("orch_dir") else None
    handler.send_json(get_overseer_snapshot(proj["id"], p_dir, o_dir, version))
    return True


def handle_post(
    handler: Any,
    path: str,
    body: dict[str, Any],
    proj: dict[str, Any],
    project_dir: Path,
    orch_dir: Path,
) -> bool:
    if path != "/api/overseer/action":
        return False
    version = str(body.get("version") or "").strip()
    action = str(body.get("action") or "").strip().lower()
    branch = str(body.get("branch") or "").strip()
    reason = str(body.get("reason") or "").strip()
    pr_int, pr_err = handler.parse_optional_int(body.get("pr_number"), "pr_number")
    if pr_err:
        handler.send_json({"error": pr_err}, status=HTTPStatus.BAD_REQUEST)
        return True
    if not version or not VERSION_DIR_RE.match(version):
        handler.send_json({"error": f"Invalid version: {version}"}, status=HTTPStatus.BAD_REQUEST)
        return True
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
        handler.send_json({"ok": True, "action": "wake", "overseer": get_overseer_snapshot(proj["id"], project_dir, orch_dir, version), "state": st})
        return True
    if action == "sleep":
        st = sleep_overseer(orch_dir, version, reason=reason or "manual_sleep")
        handler.send_json({"ok": True, "action": "sleep", "overseer": get_overseer_snapshot(proj["id"], project_dir, orch_dir, version), "state": st})
        return True
    if action == "check":
        collect_state_fn = srv_attr("collect_state")
        st_payload = collect_state_fn(
            project_dir=project_dir,
            project_id=proj["id"],
            projects_list=handler.config.get_projects(),
            requested_version=version,
            explicit_orch_rel=handler.config.explicit_orch_rel,
            github_slug=proj.get("github_slug") or None,
            local_cloned=True,
            project_name_override=proj.get("name"),
            github_url=str(proj.get("github_url") or ""),
            fresh=True,
        )
        if str((st_payload.get("project") or {}).get("version") or "") != version:
            st_payload = None
        trigger_fn = srv_attr("trigger_overseer_turn", trigger_overseer_turn)
        status_code, resp = trigger_fn(
            project_id=proj["id"],
            project_dir=project_dir,
            orch_dir=orch_dir,
            version=version,
            trigger=reason or "manual_check",
            anomalies=[],
            state_payload=st_payload,
        )
        handler.send_json(resp, status=status_code)
        return True
    if action == "stop":
        status_code, resp = stop_overseer_turn(orch_dir, version)
        handler.send_json(resp, status=status_code)
        return True
    if action == "reset":
        status_code, resp = reset_overseer_state(orch_dir, version)
        handler.send_json(resp, status=status_code)
        return True
    handler.send_json({"error": f"Unsupported overseer action: {action}"}, status=HTTPStatus.BAD_REQUEST)
    return True
