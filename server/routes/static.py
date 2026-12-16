"""HTTP handlers for static frontend assets and favicon."""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

from server.state import APP_DIR

STATIC_ASSET_PATHS: tuple[str, ...] = (
    "/styles.css",
    "/app.js",
    "/persistence-pipeline.js",
    "/office3d.js",
    "/office3d-nav.js",
)


def handle_head(handler: Any, path: str) -> bool:
    if path in ("/", "/index.html"):
        handler.send_file(APP_DIR / "index.html", head_only=True)
        return True
    if path in STATIC_ASSET_PATHS:
        handler.send_file(APP_DIR / path.lstrip("/"), head_only=True)
        return True
    if path == "/favicon.ico":
        handler.send_response(HTTPStatus.NO_CONTENT)
        handler.send_header("Content-Length", "0")
        handler.send_header("Connection", "close")
        handler.end_headers()
        return True
    return False


def handle_get(handler: Any, path: str) -> bool:
    if path == "/favicon.ico":
        handler.send_response(HTTPStatus.NO_CONTENT)
        handler.send_header("Content-Length", "0")
        handler.send_header("Connection", "close")
        handler.end_headers()
        return True
    if path == "/" or path == "/index.html":
        handler.send_file(APP_DIR / "index.html")
        return True
    if path in STATIC_ASSET_PATHS:
        handler.send_file(APP_DIR / path.lstrip("/"))
        return True
    return False
