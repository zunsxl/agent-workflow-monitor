"""HTTP handlers for pipeline start/stop, model overrides, and stage actions."""

from __future__ import annotations

from http import HTTPStatus
from pathlib import Path
from typing import Any

from server.services.models_service import get_role_defaults
from server.services.pipeline_service import (
    run_stage_action,
    save_run_overrides,
    start_pipeline_run,
    stop_pipeline_run,
)
from server.state import srv_attr


def handle_post(
    handler: Any,
    path: str,
    body: dict[str, Any],
    proj: dict[str, Any],
    project_dir: Path,
    orch_dir: Path,
) -> bool:
    if path == "/api/pipeline/start":
        version = str(body.get("version") or "").strip()
        branch = str(body.get("branch") or f"{version}-spec").strip()
        pr_num = body.get("pr_number")
        pr_int: int | None = None
        if pr_num not in (None, ""):
            try:
                pr_int = int(pr_num)
            except (TypeError, ValueError):
                handler.send_json({"error": f"Invalid pr_number: {pr_num}"}, status=HTTPStatus.BAD_REQUEST)
                return True
        head_sha = str(body.get("head_sha") or "").strip()
        overrides = body.get("overrides") if isinstance(body.get("overrides"), dict) else {}
        skip_arch = bool(body.get("skip_architect"))
        start_fn = srv_attr("start_pipeline_run", start_pipeline_run)
        status_code, resp = start_fn(
            project_dir=project_dir,
            orch_dir=orch_dir,
            version=version,
            branch=branch,
            pr_number=pr_int,
            head_sha=head_sha,
            overrides=overrides,
            skip_architect=skip_arch,
            project_id=proj["id"],
        )
        handler.send_json(resp, status=status_code)
        return True

    if path == "/api/pipeline/stop":
        version = str(body.get("version") or "").strip()
        status_code, resp = stop_pipeline_run(project_dir=project_dir, version=version, orch_dir=orch_dir)
        handler.send_json(resp, status=status_code)
        return True

    if path == "/api/pipeline/overrides":
        version = str(body.get("version") or "").strip()
        roles_updates = body.get("roles")
        if not isinstance(roles_updates, dict) and body.get("role"):
            roles_updates = {
                str(body["role"]): {
                    "provider": body.get("provider"),
                    "model": body.get("model"),
                    "thinking": body.get("thinking"),
                }
            }
        status_code, resp = save_run_overrides(
            orch_dir,
            version,
            roles_updates if isinstance(roles_updates, dict) else {},
            role_defaults=get_role_defaults(project_dir),
        )
        handler.send_json(resp, status=status_code)
        return True

    if path == "/api/stage/action":
        version = str(body.get("version") or "").strip()
        stage_id = str(body.get("stage_id") or "").strip()
        action = str(body.get("action") or "").strip().lower()
        branch = str(body.get("branch") or "").strip()
        pr_num = body.get("pr_number")
        pr_int: int | None = None
        if pr_num not in (None, ""):
            try:
                pr_int = int(pr_num)
            except (TypeError, ValueError):
                handler.send_json({"error": f"Invalid pr_number: {pr_num}"}, status=HTTPStatus.BAD_REQUEST)
                return True
        stage_action_fn = srv_attr("run_stage_action", run_stage_action)
        status_code, resp = stage_action_fn(
            project_dir=project_dir,
            orch_dir=orch_dir,
            version=version,
            stage_id=stage_id,
            action=action,
            branch=branch,
            pr_number=pr_int,
            role=str(body.get("role") or "").strip(),
            provider=str(body.get("provider") or "").strip(),
            model=str(body.get("model") or "").strip(),
            thinking=str(body.get("thinking") or "").strip(),
            project_id=proj["id"],
        )
        handler.send_json(resp, status=status_code)
        return True

    return False
