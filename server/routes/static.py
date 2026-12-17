"""HTTP handlers for static frontend assets, vendored modules, and favicon."""

from __future__ import annotations

from http import HTTPStatus
from pathlib import Path
from typing import Any

from server.state import APP_DIR, is_path_within

STATIC_ASSET_PATHS: tuple[str, ...] = (
    "/styles.css",
    "/app.js",
    "/persistence-pipeline.js",
    "/office3d.js",
    "/office3d-nav.js",
    "/vendor/three/three.module.js",
    "/vendor/three/OrbitControls.js",
    "/vendor/three/three.core.js",
)
_STATIC_ASSET_SET: frozenset[str] = frozenset(STATIC_ASSET_PATHS)


def _resolve_static_asset(path: str) -> Path | None:
    if path not in _STATIC_ASSET_SET:
        return None
    target = (APP_DIR / path.lstrip("/")).resolve()
    if not is_path_within(target, APP_DIR):
        return None
    return target


def _send_favicon_no_content(handler: Any) -> None:
    handler.send_response(HTTPStatus.NO_CONTENT)
    handler.send_header("Content-Length", "0")
    if hasattr(handler, "_send_connection_headers"):
        handler._send_connection_headers(HTTPStatus.NO_CONTENT)
    else:
        handler.send_header("Connection", "close")
    handler.end_headers()


def handle_head(handler: Any, path: str) -> bool:
    if path in ("/", "/index.html"):
        handler.send_file(APP_DIR / "index.html", head_only=True)
        return True
    target = _resolve_static_asset(path)
    if target is not None:
        handler.send_file(target, head_only=True)
        return True
    if path == "/favicon.ico":
        _send_favicon_no_content(handler)
        return True
    return False


def handle_get(handler: Any, path: str) -> bool:
    if path == "/favicon.ico":
        _send_favicon_no_content(handler)
        return True
    if path == "/" or path == "/index.html":
        handler.send_file(APP_DIR / "index.html")
        return True
    target = _resolve_static_asset(path)
    if target is not None:
        handler.send_file(target)
        return True
    return False
