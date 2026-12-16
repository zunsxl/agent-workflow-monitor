"""HTTP handlers for shared files, project media, look-lock PDFs, logs, and briefs."""

from __future__ import annotations

import base64
import os
import shutil
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote

from server.services.files_service import (
    SHARED_FILE_UPLOAD_MAX_BYTES,
    _resolve_look_lock_pdf,
    _resolve_safe_project_media,
    delete_shared_file,
    list_shared_files,
    save_shared_file,
)
from server.state import safe_read_head, safe_read_tail


def handle_head(handler: Any, path: str) -> bool:
    if path.startswith("/files/"):
        handler.send_shared_file(path[len("/files/"):], head_only=True)
        return True
    if path.startswith("/images/"):
        handler.send_shared_file(path[len("/images/"):], head_only=True)
        return True
    return False


def handle_get(handler: Any, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    if path in ("/api/files", "/api/images"):
        handler.send_json(list_shared_files())
        return True

    if path.startswith("/files/"):
        handler.send_shared_file(path[len("/files/"):], head_only=False)
        return True

    if path.startswith("/images/"):
        handler.send_shared_file(path[len("/images/"):], head_only=False)
        return True

    if path == "/api/project-file":
        rel = qs.get("path", [""])[0]
        proj, _ = handler.config.resolve_project(project_id)
        if not proj.get("path"):
            handler.send_error(HTTPStatus.NOT_FOUND, "Project not cloned locally")
            return True
        target = _resolve_safe_project_media(Path(proj["path"]), rel)
        if target is None:
            handler.send_error(HTTPStatus.NOT_FOUND, "Media file not found")
            return True
        handler.send_file(target)
        return True

    if path == "/api/pm-chat/pdf":
        ver = qs.get("version", [""])[0]
        proj, _ = handler.config.resolve_project(project_id)
        if not proj.get("path"):
            handler.send_error(HTTPStatus.NOT_FOUND, "Project not cloned locally")
            return True
        pdf_target = _resolve_look_lock_pdf(Path(proj["path"]), ver)
        if pdf_target is None:
            handler.send_error(HTTPStatus.NOT_FOUND, "Look-lock PDF not found")
            return True
        handler.send_file(pdf_target)
        return True

    if path == "/api/log":
        rel = qs.get("file", [""])[0]
        raw_tail = qs.get("tail", ["200"])[0] or "200"
        try:
            tail = max(1, min(int(raw_tail), 1000))
        except (TypeError, ValueError):
            handler.send_json({"error": f"Invalid tail parameter: {raw_tail}"}, status=HTTPStatus.BAD_REQUEST)
            return True
        target = handler._resolve_orch_file(project_id, rel)
        if target is None:
            handler.send_json({"error": "Log file not found"}, status=HTTPStatus.NOT_FOUND)
            return True
        content = safe_read_tail(target, max_lines=tail)
        handler.send_json({
            "file": rel,
            "size_bytes": target.stat().st_size,
            "content": content,
        })
        return True

    if path == "/api/brief":
        rel = qs.get("file", [""])[0]
        target = handler._resolve_orch_file(project_id, rel)
        if target is None:
            handler.send_json({"error": "Brief file not found"}, status=HTTPStatus.NOT_FOUND)
            return True
        if qs.get("download", [""])[0] == "1":
            # Stream the complete packet without an unbounded JSON allocation.
            try:
                source = target.open("rb")
            except OSError:
                handler.send_json({"error": "Brief unavailable"}, status=HTTPStatus.NOT_FOUND)
                return True
            with source:
                handler.send_response(HTTPStatus.OK)
                handler.send_header("Content-Type", "application/octet-stream")
                handler.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(target.name)}")
                handler.send_header("Content-Length", str(os.fstat(source.fileno()).st_size))
                handler.send_header("Cache-Control", "no-store")
                handler.send_header("Connection", "close")
                handler.end_headers()
                try:
                    shutil.copyfileobj(source, handler.wfile)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            return True
        content, truncated = safe_read_head(target, max_bytes=1024 * 1024)
        handler.send_json({
            "file": rel,
            "size_bytes": target.stat().st_size,
            "truncated": truncated,
            "content": content,
        })
        return True

    return False


def handle_post_upload(handler: Any, parsed: Any, path: str) -> bool:
    if path not in ("/api/files/upload", "/api/images/upload"):
        return False
    content_type = (handler.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if content_type == "application/json":
        max_json = (SHARED_FILE_UPLOAD_MAX_BYTES * 4 // 3) + 65536
        body = handler._read_json_body(max_bytes=max_json)
        if body is None:
            handler.send_json({"error": "Invalid JSON body"}, status=HTTPStatus.BAD_REQUEST)
            return True
        filename = str(body.get("name") or body.get("filename") or "").strip()
        folder = str(body.get("folder") or "").strip()
        overwrite = bool(body.get("overwrite"))
        if "content_base64" in body:
            try:
                raw_bytes = base64.b64decode(str(body.get("content_base64") or ""), validate=True)
            except Exception:
                handler.send_json({"error": "Invalid base64 content"}, status=HTTPStatus.BAD_REQUEST)
                return True
        elif "content" in body:
            raw_bytes = str(body.get("content") or "").encode("utf-8")
        else:
            handler.send_json({"error": "Missing file content"}, status=HTTPStatus.BAD_REQUEST)
            return True
        status_code, resp = save_shared_file(filename, raw_bytes, folder=folder, overwrite=overwrite)
        handler.send_json(resp, status=status_code)
        return True

    qs = parse_qs(parsed.query)
    filename = unquote((qs.get("name", [""])[0] or handler.headers.get("X-File-Name") or "").strip())
    folder = unquote((qs.get("folder", [""])[0] or handler.headers.get("X-File-Folder") or "").strip())
    overwrite_raw = (qs.get("overwrite", [""])[0] or "").strip().lower()
    overwrite = overwrite_raw in ("1", "true", "yes")
    try:
        length = int(handler.headers.get("Content-Length") or "-1")
    except ValueError:
        length = -1
    if length < 0:
        handler.send_json({"error": "Invalid Content-Length"}, status=HTTPStatus.BAD_REQUEST)
        return True
    if length > SHARED_FILE_UPLOAD_MAX_BYTES:
        max_mb = SHARED_FILE_UPLOAD_MAX_BYTES // (1024 * 1024)
        handler.send_json(
            {"error": f"File exceeds maximum upload size ({max_mb} MB)."},
            status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
        )
        return True
    raw_bytes = handler.rfile.read(length) if length > 0 else b""
    status_code, resp = save_shared_file(filename, raw_bytes, folder=folder, overwrite=overwrite)
    handler.send_json(resp, status=status_code)
    return True


def handle_post_delete(handler: Any, path: str, body: dict[str, Any]) -> bool:
    if path not in ("/api/files/delete", "/api/images/delete"):
        return False
    rel_path = str(body.get("rel_path") or "").strip()
    status_code, resp = delete_shared_file(rel_path)
    handler.send_json(resp, status=status_code)
    return True
