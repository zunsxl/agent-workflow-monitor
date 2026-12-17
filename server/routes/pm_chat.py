"""HTTP handlers for interactive Product Manager (PM) chat endpoints."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from server.services.pm_chat_service import (
    get_pm_chat_state,
    reset_pm_chat,
    send_pm_chat_message,
    stop_pm_chat_turn,
)


def handle_get(handler: Any, path: str, project_id: str | None) -> bool:
    if path != "/api/pm-chat":
        return False
    proj, _, err_status, err_msg = handler._resolve_strict_project(project_id)
    if proj is None:
        handler.send_json({"error": err_msg}, status=err_status)
        return True
    p_dir = Path(proj["path"]) if proj.get("path") else None
    o_dir = Path(proj["orch_dir"]) if proj.get("orch_dir") else None
    handler.send_json(get_pm_chat_state(proj["id"], p_dir, o_dir))
    return True


def handle_post(
    handler: Any,
    path: str,
    body: dict[str, Any],
    proj: dict[str, Any],
    project_dir: Path,
    orch_dir: Path,
) -> bool:
    if path == "/api/pm-chat/send":
        status_code, resp = send_pm_chat_message(
            project_id=proj["id"],
            project_dir=project_dir,
            orch_dir=orch_dir,
            user_message=str(body.get("message") or ""),
            provider=str(body.get("provider") or ""),
            model=str(body.get("model") or ""),
            thinking=str(body.get("thinking") or ""),
        )
        handler.send_json(resp, status=status_code)
        return True

    if path == "/api/pm-chat/stop":
        status_code, resp = stop_pm_chat_turn(proj["id"])
        handler.send_json(resp, status=status_code)
        return True

    if path == "/api/pm-chat/reset":
        status_code, resp = reset_pm_chat(proj["id"], project_dir, orch_dir)
        handler.send_json(resp, status=status_code)
        return True

    return False
