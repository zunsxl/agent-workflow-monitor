"""HTTP handlers for standalone audit pipeline actions."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from server.services.audit_service import start_audit_run


def handle_post(handler: Any, path: str, body: dict[str, Any], project_dir: Path, orch_dir: Path) -> bool:
    if path != "/api/audit/run":
        return False
    kind = str(body.get("kind") or "").strip().lower()
    status_code, resp = start_audit_run(project_dir, orch_dir, kind)
    handler.send_json(resp, status=status_code)
    return True
