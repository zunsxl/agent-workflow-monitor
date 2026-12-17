"""HTTP handlers for standalone audit pipeline actions."""

from __future__ import annotations

from http import HTTPStatus
from pathlib import Path
from typing import Any

from server.services import audit_service
from server.services.audit_service import start_audit_run
from server.state import (
    _AUDIT_ACTIVE,
    _AUDIT_LOCK,
    _invalidate_project_cache,
    srv_attr,
    terminate_process_tree,
)

_VALID_AUDIT_KINDS: frozenset[str] = frozenset({"perf-profile", "perf-audit", "art-audit"})


def _stop_audit_fallback(project_dir: Path, orch_dir: Path, kind: str) -> tuple[HTTPStatus, dict[str, Any]]:
    if kind and kind not in _VALID_AUDIT_KINDS:
        return HTTPStatus.BAD_REQUEST, {"error": f"Unknown audit kind: {kind}"}
    proj_key = str(project_dir.resolve())
    to_stop: list[tuple[tuple[str, str], dict[str, Any]]] = []
    with _AUDIT_LOCK:
        for k, rec in list(_AUDIT_ACTIVE.items()):
            if k[0] == proj_key and (not kind or k[1] == kind):
                to_stop.append((k, rec))
                _AUDIT_ACTIVE.pop(k, None)
    if not to_stop:
        return HTTPStatus.OK, {"ok": True, "stopped": False, "kind": kind or "all", "stopped_kinds": []}
    term_fn = srv_attr("_terminate_pgid_or_pid")
    stopped_kinds: list[str] = []
    for k, rec in to_stop:
        pid = rec.get("pid")
        if isinstance(pid, int) and pid > 0:
            if callable(term_fn):
                term_fn(pid, pid)
            else:
                terminate_process_tree(pid, pid)
        stopped_kinds.append(k[1])
    _invalidate_project_cache(project_dir=project_dir, orch_dir=orch_dir)
    return HTTPStatus.OK, {
        "ok": True,
        "stopped": True,
        "kind": kind or (stopped_kinds[0] if len(stopped_kinds) == 1 else "all"),
        "stopped_kinds": stopped_kinds,
    }


def handle_post(handler: Any, path: str, body: dict[str, Any], project_dir: Path, orch_dir: Path) -> bool:
    if path == "/api/audit/run":
        kind = str(body.get("kind") or "").strip().lower()
        start_fn = srv_attr("start_audit_run", start_audit_run)
        status_code, resp = start_fn(project_dir, orch_dir, kind)
        handler.send_json(resp, status=status_code)
        return True
    if path == "/api/audit/stop":
        kind = str(body.get("kind") or "").strip().lower()
        stop_fn = srv_attr("stop_audit_run", getattr(audit_service, "stop_audit_run", None))
        if callable(stop_fn):
            status_code, resp = stop_fn(project_dir, orch_dir, kind)
        else:
            status_code, resp = _stop_audit_fallback(project_dir, orch_dir, kind)
        handler.send_json(resp, status=status_code)
        return True
    return False
