"""HTTP handlers for model catalog and default model settings."""

from __future__ import annotations

from http import HTTPStatus
from pathlib import Path
from typing import Any

from server.services.models_service import (
    _normalize_pipeline_mode,
    list_available_models,
    save_user_default_models,
)
from server.state import persistence_pipeline


def handle_get(handler: Any, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    if path == "/api/models" or path == "/api/defaults/models":
        proj, _, err_status, err_msg = handler._resolve_strict_project(project_id)
        if proj is None:
            handler.send_json({"error": err_msg}, status=err_status)
            return True
        p_dir = Path(proj["path"]) if proj.get("path") else Path.home()
        pipeline_mode = _normalize_pipeline_mode((qs.get("pipeline", ["standard"])[0] or "standard"))
        handler.send_json(list_available_models(p_dir, pipeline=pipeline_mode))
        return True
    return False


def handle_post(handler: Any, path: str, body: dict[str, Any]) -> bool:
    if path != "/api/defaults/models":
        return False
    project_id = body.get("project")
    proj, _, err_status, err_msg = handler._resolve_strict_project(str(project_id) if project_id else None)
    if proj is None:
        handler.send_json({"error": err_msg}, status=err_status)
        return True
    p_dir = Path(proj["path"]) if proj.get("path") else Path.home()
    pipeline_mode = _normalize_pipeline_mode(body.get("pipeline"))
    reset_flag = bool(body.get("reset"))
    roles_updates = body.get("roles")
    if not reset_flag and not isinstance(roles_updates, dict) and body.get("role"):
        roles_updates = {
            str(body["role"]): {
                "provider": body.get("provider"),
                "model": body.get("model"),
                "thinking": body.get("thinking"),
            }
        }
    if pipeline_mode == "persistence":
        status_code, resp = persistence_pipeline.save_persistence_default_models(roles_updates, reset=reset_flag)
    else:
        status_code, resp = save_user_default_models(roles_updates, reset=reset_flag)
    if status_code == HTTPStatus.OK:
        catalog = list_available_models(p_dir, pipeline=pipeline_mode)
        resp.update(
            {
                "pipeline": pipeline_mode,
                "defaults": catalog["defaults"],
                "builtin_defaults": catalog["builtin_defaults"],
                "saved_defaults": catalog["saved_defaults"],
                "defaults_path": catalog["defaults_path"],
                "providers": catalog["providers"],
                "models": catalog["models"],
                "model_thinking_levels": catalog["model_thinking_levels"],
                "thinking_levels": catalog["thinking_levels"],
            }
        )
    handler.send_json(resp, status=status_code)
    return True
