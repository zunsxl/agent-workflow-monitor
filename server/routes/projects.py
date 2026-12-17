"""HTTP handlers for project discovery, agent registry inspection, and repo cloning."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from server import state
from server.state import agent_registry, get_agents_registry, get_project_profile, srv_attr


def handle_get(handler: Any, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    if path == "/api/projects":
        handler.send_json({"projects": handler.config.get_projects()})
        return True

    if path == "/api/agents":
        reg = get_agents_registry()
        payload: dict[str, Any] = {
            "agents_dir": reg.get("agents_dir") or "",
            "source": reg.get("source") or "fallback",
            "schemaVersion": reg.get("schemaVersion", 1),
            "fillerKeys": reg.get("fillerKeys") or [],
            "roles": reg.get("roles") or [],
            "role_aliases": reg.get("role_aliases") or [],
            "stages": reg.get("stages") or {},
        }
        role_q = (qs.get("role", [""])[0] or "").strip()
        if project_id or role_q:
            proj, _, err_status, err_msg = handler._resolve_strict_project(project_id)
            if proj is None:
                handler.send_json({"error": err_msg}, status=err_status)
                return True
            p_dir = Path(proj["path"]) if proj.get("path") else None
            prof = get_project_profile(p_dir)
            payload["project_profile"] = {
                "loaded": bool(prof.get("_loaded")),
                "path": prof.get("_path") or "",
                "project": prof.get("project") or {},
                "agents": prof.get("agents") or {},
            }
            if role_q:
                payload["rendered"] = agent_registry.render_role_profile(
                    role_q,
                    p_dir,
                    agents_dir=srv_attr("_ACTIVE_AGENTS_DIR", state._ACTIVE_AGENTS_DIR),
                    scan_roots=srv_attr("_ACTIVE_SCAN_ROOTS", state._ACTIVE_SCAN_ROOTS) or None,
                    project_profile=prof,
                )
        handler.send_json(payload)
        return True

    return False


def handle_post_clone(handler: Any, path: str, proj: dict[str, Any]) -> bool:
    if path != "/api/project/clone":
        return False
    status_code, resp = handler.config.clone_github_project(proj)
    handler.send_json(resp, status=status_code)
    return True
