"""HTTP handlers for the Persistence pipeline endpoints."""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

from server.state import persistence_pipeline


def handle_get(handler: Any, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    if path != "/api/persistence/state":
        return False
    proj, _ = handler.config.resolve_project(project_id)
    raw_tail = qs.get("tail", ["200"])[0] or "200"
    try:
        tail = max(10, min(int(raw_tail), 1000))
    except (TypeError, ValueError):
        handler.send_json({"error": f"Invalid tail parameter: {raw_tail}"}, status=HTTPStatus.BAD_REQUEST)
        return True
    sel_stage = (qs.get("stage", [""])[0] or "").strip() or None
    sel_rem = (qs.get("remediation", [""])[0] or "").strip() or None
    handler.send_json(
        persistence_pipeline.get_persistence_state(
            proj,
            tail_lines=tail,
            selected_stage=sel_stage,
            selected_remediation=sel_rem,
        )
    )
    return True


def handle_post(handler: Any, path: str, body: dict[str, Any], proj: dict[str, Any]) -> bool:
    if path == "/api/persistence/pr-watch/poll":
        auto_act = bool(body.get("auto_activate", True))
        poll_res = persistence_pipeline.poll_project_prs(proj, auto_activate=auto_act)
        handler.send_json(
            {
                "ok": True,
                "poll": poll_res,
                "state": persistence_pipeline.get_persistence_state(proj),
            },
            status=HTTPStatus.OK,
        )
        return True

    if path == "/api/persistence/pr-watch/activate":
        raw_num = body.get("pr_number")
        try:
            pr_num = int(raw_num)
        except (TypeError, ValueError):
            handler.send_json({"error": f"Invalid pr_number: {raw_num}"}, status=HTTPStatus.BAD_REQUEST)
            return True
        status_code, resp = persistence_pipeline.activate_pr_by_number(
            proj,
            pr_num,
            force=bool(body.get("force", True)),
        )
        handler.send_json(resp, status=status_code)
        return True

    if path == "/api/persistence/stage/override":
        status_code, resp = persistence_pipeline.set_stage_override(
            proj,
            stage_id=str(body.get("stage_id") or ""),
            provider=str(body.get("provider") or ""),
            model=str(body.get("model") or ""),
            thinking=str(body.get("thinking") or ""),
            clear=bool(body.get("clear")),
        )
        handler.send_json(resp, status=status_code)
        return True

    if path == "/api/persistence/stage/action":
        stage_id = str(body.get("stage_id") or "").strip().lower()
        action = str(body.get("action") or "").strip().lower()
        if action == "start":
            status_code, resp = persistence_pipeline.start_stage(
                proj,
                stage_id=stage_id,
                provider=str(body.get("provider") or ""),
                model=str(body.get("model") or ""),
                thinking=str(body.get("thinking") or ""),
            )
        elif action == "resume":
            status_code, resp = persistence_pipeline.resume_stage(
                proj,
                stage_id=stage_id,
                provider=str(body.get("provider") or ""),
                model=str(body.get("model") or ""),
                thinking=str(body.get("thinking") or ""),
            )
        elif action == "stop":
            status_code, resp = persistence_pipeline.stop_active(proj, stage_id=stage_id)
        elif action == "reset":
            status_code, resp = persistence_pipeline.reset_stage(proj, stage_id=stage_id)
        else:
            status_code, resp = HTTPStatus.BAD_REQUEST, {"error": f"Invalid Persistence stage action: {action}"}
        handler.send_json(resp, status=status_code)
        return True

    if path == "/api/persistence/remediate":
        status_code, resp = persistence_pipeline.spawn_remediation(
            proj,
            source_stage=str(body.get("source_stage") or ""),
            findings=str(body.get("findings") or ""),
        )
        handler.send_json(resp, status=status_code)
        return True

    if path == "/api/persistence/settings":
        status_code, resp = persistence_pipeline.update_settings(
            proj,
            stage_id=str(body.get("stage_id")).strip() if body.get("stage_id") is not None else None,
            remediation_passes=body.get("remediation_passes") if "remediation_passes" in body else None,
            stage_remediation_passes=body.get("stage_remediation_passes") if isinstance(body.get("stage_remediation_passes"), dict) else None,
        )
        handler.send_json(resp, status=status_code)
        return True

    return False
