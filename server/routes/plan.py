"""HTTP handlers for Plan Upload -> Software Architect PR generation endpoints."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from server.services.plan_service import (
    get_plan_upload_status,
    start_plan_to_tech_spec,
    stop_plan_to_tech_spec,
)


def handle_get(handler: Any, path: str, project_id: str | None) -> bool:
    if path != "/api/plan/status":
        return False
    proj, _, err_status, err_msg = handler._resolve_strict_project(project_id)
    if proj is None:
        handler.send_json({"error": err_msg}, status=err_status)
        return True
    p_dir = Path(proj["path"]) if proj.get("path") else None
    o_dir = Path(proj["orch_dir"]) if proj.get("orch_dir") else None
    handler.send_json(get_plan_upload_status(proj["id"], p_dir, o_dir))
    return True


def handle_post(
    handler: Any,
    path: str,
    body: dict[str, Any],
    proj: dict[str, Any],
    project_dir: Path,
    orch_dir: Path,
) -> bool:
    if path == "/api/plan/upload":
        status_code, resp = start_plan_to_tech_spec(
            config=handler.config,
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
        handler.send_json(resp, status=status_code)
        return True

    if path == "/api/plan/stop":
        status_code, resp = stop_plan_to_tech_spec(proj["id"], project_dir, orch_dir)
        handler.send_json(resp, status=status_code)
        return True

    return False
