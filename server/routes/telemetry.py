"""HTTP handlers for provider/system usage and token telemetry endpoints."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from server.services.telemetry_service import collect_token_telemetry, collect_usage_snapshot


def handle_get(handler: Any, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    if path == "/api/usage":
        proj, _, err_status, err_msg = handler._resolve_strict_project(project_id)
        if proj is None:
            handler.send_json({"error": err_msg}, status=err_status)
            return True
        refresh = handler.parse_bool_qs(qs, "refresh", False)
        p_dir = Path(proj["path"]) if proj.get("path") else Path.home()
        handler.send_json(collect_usage_snapshot(p_dir, force_refresh=refresh))
        return True

    if path == "/api/tokens":
        proj, _, err_status, err_msg = handler._resolve_strict_project(project_id)
        if proj is None:
            handler.send_json({"error": err_msg}, status=err_status)
            return True
        ver = (qs.get("version", [""])[0] or "").strip()
        o_dir = Path(proj["orch_dir"]) if proj.get("orch_dir") else None
        handler.send_json(collect_token_telemetry(o_dir, ver))
        return True

    return False
