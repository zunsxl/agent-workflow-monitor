"""HTTP handlers for GitHub PR discovery endpoints."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from server.services.github_service import fetch_github_spec_prs
from server.state import srv_attr


def handle_get(handler: Any, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    if path != "/api/github/prs":
        return False
    proj, _, err_status, err_msg = handler._resolve_strict_project(project_id)
    if proj is None:
        handler.send_json({"error": err_msg}, status=err_status)
        return True
    refresh = (qs.get("refresh", ["0"])[0] or "0").lower() in ("1", "true", "yes")
    p_dir = Path(proj["path"]) if proj.get("path") else None
    o_dir = Path(proj["orch_dir"]) if proj.get("orch_dir") else None
    fetch_fn = srv_attr("fetch_github_spec_prs", fetch_github_spec_prs)
    data = fetch_fn(p_dir, o_dir, force_refresh=refresh, github_slug=proj.get("github_slug") or None)
    handler.send_json(data)
    return True
