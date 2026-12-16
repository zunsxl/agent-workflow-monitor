"""HTTP handlers for dashboard state and pipeline activity summary endpoints."""

from __future__ import annotations

from http import HTTPStatus
from pathlib import Path
from typing import Any

from server.services.activity_service import build_pipeline_activity_summary
from server.services.state_service import collect_state
from server.state import srv_attr


def handle_get(handler: Any, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    if path not in ("/api/state", "/api/activity"):
        return False
    version = qs.get("version", [None])[0]
    proj, projects = handler.config.resolve_project(project_id)
    if project_id and project_id != proj["id"]:
        matches = [p for p in projects if p.get("github_slug") == project_id]
        if len(matches) != 1:
            status = HTTPStatus.CONFLICT if matches else HTTPStatus.NOT_FOUND
            handler.send_json({"error": "Unknown or ambiguous project; select a checkout ID"}, status=status)
            return True
    p_dir = Path(proj["path"]) if proj.get("path") else None
    o_dir = Path(proj["orch_dir"]) if proj.get("orch_dir") else None
    collect_fn = srv_attr("collect_state", collect_state)
    state_data = collect_fn(
        p_dir,
        project_id=proj["id"],
        projects_list=projects,
        requested_version=version,
        explicit_orch_rel=str(o_dir) if o_dir else handler.config.explicit_orch_rel,
        github_slug=proj.get("github_slug") or None,
        local_cloned=bool(proj.get("local_cloned", True)),
        project_name_override=proj.get("name"),
        github_url=str(proj.get("github_url") or ""),
    )
    if path == "/api/activity":
        state_data = build_pipeline_activity_summary(state_data, orch_dir=o_dir)
    handler.send_json(state_data)
    return True
