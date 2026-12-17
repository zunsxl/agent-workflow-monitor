"""Business logic for shared files, project media resolution, and look-lock PDF discovery."""

from __future__ import annotations

import datetime
import os
import re
import secrets
import shutil
import threading
import time
from collections import OrderedDict
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import quote

from platform_proc import atomic_write_bytes
from server.state import (
    VERSION_DIR_RE,
    get_project_profile,
    is_path_within,
    run_cmd,
    safe_read_json,
    srv_attr,
    win_to_posix_path,
)

_REAL_SHUTIL_WHICH = shutil.which
_WIN_DESKTOP_LOCK = threading.Lock()
_WIN_DESKTOP_RESOLVED = False
_WIN_DESKTOP_DIR: Path | None = None

_SHARED_FILES_CACHE_LOCK = threading.Lock()
_SHARED_FILES_CACHE: OrderedDict[str, tuple[float, tuple[tuple[str, int], ...], dict[str, Any]]] = OrderedDict()
_SHARED_FILES_CACHE_TTL_SEC = 2.0
_SHARED_FILES_CACHE_MAX = 16

SHARED_IMAGE_EXTS: set[str] = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif", ".bmp", ".svg"}
SHARED_FILE_MIMES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".avif": "image/avif",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    ".pdf": "application/pdf",
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".zip": "application/zip",
}
SHARED_SANDBOX_CSP_EXTS: set[str] = {".svg", ".html", ".htm", ".xml"}
SHARED_FILE_UPLOAD_MAX_BYTES = 50 * 1024 * 1024  # 50 MB per uploaded file

ALLOWED_MEDIA_PREFIXES: tuple[str, ...] = (
    "docs/references/",
    "ArtSource/",
    "Saved/Previews/",
    "Saved/PlaytestCaptures/",
    "tests/playtest/",
    ".pi/generated-images/",
)
ALLOWED_IMAGE_EXTS: set[str] = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
MEDIA_PATH_RE = re.compile(
    r"(?:docs/references|ArtSource|Saved/Previews|Saved/PlaytestCaptures|tests/playtest|\.pi/generated-images)/[A-Za-z0-9._/\- ]+\.(?:png|jpe?g|webp|gif)",
    re.IGNORECASE,
)
LOOK_LOCK_VER_MENTION_RE = re.compile(
    r"(?:(v\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+)?)-look-lock\.pdf|docs/references/(v\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+)?)/)",
    re.IGNORECASE,
)


def shared_files_dir() -> Path:
    """Return the shared drop-in folder where AI agents save files (images, PDFs, docs, etc.) for remote access."""
    explicit = os.environ.get("WORKFLOW_FILES_DIR", "").strip() or os.environ.get("WORKFLOW_IMAGES_DIR", "").strip()
    target = Path(explicit).expanduser() if explicit else (Path.home() / "agent-files")
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return target


def _classify_shared_file_kind(ext: str) -> str:
    e = ext.lower()
    if e in SHARED_IMAGE_EXTS:
        return "image"
    if e == ".pdf":
        return "pdf"
    if e in (".mp4", ".webm", ".mov", ".mkv", ".avi"):
        return "video"
    if e in (".mp3", ".wav", ".ogg", ".flac", ".m4a"):
        return "audio"
    if e in (".zip", ".tar", ".gz", ".tgz", ".7z", ".rar"):
        return "archive"
    if e in (".md", ".txt", ".log", ".json", ".yaml", ".yml", ".csv", ".tsv", ".html", ".htm", ".py", ".js", ".ts", ".cpp", ".h"):
        return "text"
    return "file"


def resolve_shared_file_path(rel_path: str) -> Path | None:
    """Safely resolve a relative file path inside shared_files_dir(), blocking traversal & hidden dotfiles."""
    clean = str(rel_path or "").replace("\\", "/").lstrip("/")
    if not clean or "\x00" in clean:
        return None
    parts = [p for p in clean.split("/") if p]
    if not parts or any(p in (".", "..") or p.startswith(".") for p in parts):
        return None
    root = shared_files_dir().resolve()
    try:
        candidate = (root / "/".join(parts)).resolve()
        candidate.relative_to(root)
    except (OSError, ValueError):
        return None
    if not candidate.is_file():
        return None
    return candidate


def _invalidate_shared_files_cache(root: Path | None = None) -> None:
    with _SHARED_FILES_CACHE_LOCK:
        if root is None:
            _SHARED_FILES_CACHE.clear()
            return
        try:
            key = os.path.normcase(str(root.resolve()))
        except OSError:
            key = os.path.normcase(str(root))
        _SHARED_FILES_CACHE.pop(key, None)


def _dir_mtimes_match(dir_mtimes: tuple[tuple[str, int], ...]) -> bool:
    for dpath, expected_ns in dir_mtimes:
        try:
            if os.stat(dpath).st_mtime_ns != expected_ns:
                return False
        except OSError:
            return False
    return True


def list_shared_files() -> dict[str, Any]:
    """List all shared AI files recursively (newest first) using os.scandir() with 2s mtime-validated cache."""
    root = shared_files_dir().resolve()
    cache_key = os.path.normcase(str(root))
    now_mono = time.monotonic()

    with _SHARED_FILES_CACHE_LOCK:
        cached = _SHARED_FILES_CACHE.get(cache_key)
        if cached is not None:
            _SHARED_FILES_CACHE.move_to_end(cache_key)
    if cached is not None and (now_mono - cached[0]) < _SHARED_FILES_CACHE_TTL_SEC:
        if _dir_mtimes_match(cached[1]):
            res = cached[2]
            return {
                "dir": res["dir"],
                "count": res["count"],
                "files": list(res["files"]),
                "images": list(res["images"]),
            }

    items: list[dict[str, Any]] = []
    dir_mtimes: list[tuple[str, int]] = []

    if root.is_dir():
        stack: list[Path] = [root]
        while stack:
            cur_dir = stack.pop()
            try:
                dir_mtimes.append((str(cur_dir), os.stat(cur_dir).st_mtime_ns))
            except OSError:
                continue
            subdirs: list[Path] = []
            try:
                with os.scandir(cur_dir) as it:
                    for entry in it:
                        name = entry.name
                        if name.startswith("."):
                            continue
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                subdirs.append(Path(entry.path))
                                continue
                            if not entry.is_file(follow_symlinks=True):
                                continue
                            fpath = Path(entry.path)
                            resolved = fpath.resolve()
                            if not is_path_within(resolved, root):
                                continue
                            rel = resolved.relative_to(root).as_posix()
                            st = entry.stat(follow_symlinks=True)
                        except (OSError, ValueError):
                            continue
                        folder = str(Path(rel).parent.as_posix())
                        if folder == ".":
                            folder = ""
                        ext = fpath.suffix.lower()
                        kind = _classify_shared_file_kind(ext)
                        items.append({
                            "name": name,
                            "rel_path": rel,
                            "folder": folder,
                            "ext": ext.lstrip("."),
                            "kind": kind,
                            "is_image": kind == "image",
                            "url": "/files/" + "/".join(quote(seg, safe="") for seg in rel.split("/")),
                            "size_bytes": int(st.st_size),
                            "mtime": float(st.st_mtime),
                            "mtime_utc": datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        })
            except OSError:
                continue
            subdirs.sort(key=lambda p: p.name.lower(), reverse=True)
            stack.extend(subdirs)

    items.sort(key=lambda x: (-x["mtime"], x["rel_path"].lower()))
    result = {
        "dir": str(root),
        "count": len(items),
        "files": items,
        "images": [i for i in items if i["is_image"]],
    }
    with _SHARED_FILES_CACHE_LOCK:
        _SHARED_FILES_CACHE[cache_key] = (now_mono, tuple(dir_mtimes), result)
        _SHARED_FILES_CACHE.move_to_end(cache_key)
        while len(_SHARED_FILES_CACHE) > _SHARED_FILES_CACHE_MAX:
            _SHARED_FILES_CACHE.popitem(last=False)
    return {
        "dir": result["dir"],
        "count": result["count"],
        "files": list(result["files"]),
        "images": list(result["images"]),
    }


def save_shared_file(
    filename: str,
    data: bytes,
    folder: str = "",
    overwrite: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Safely save an uploaded file inside shared_files_dir() and return the refreshed listing."""
    if not isinstance(data, (bytes, bytearray)):
        return HTTPStatus.BAD_REQUEST, {"error": "Invalid file payload"}
    if len(data) > SHARED_FILE_UPLOAD_MAX_BYTES:
        max_mb = SHARED_FILE_UPLOAD_MAX_BYTES // (1024 * 1024)
        return HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": f"File exceeds maximum upload size ({max_mb} MB)."}

    clean_name = str(filename or "").strip()
    if (
        not clean_name
        or "\x00" in clean_name
        or "/" in clean_name
        or "\\" in clean_name
        or clean_name in (".", "..")
        or clean_name.startswith(".")
    ):
        return HTTPStatus.BAD_REQUEST, {"error": "Invalid filename"}

    clean_folder = str(folder or "").replace("\\", "/").strip().strip("/")
    folder_parts: list[str] = []
    if clean_folder:
        if "\x00" in clean_folder:
            return HTTPStatus.BAD_REQUEST, {"error": "Invalid folder path"}
        raw_parts = clean_folder.split("/")
        for part in raw_parts:
            p = part.strip()
            if not p or p in (".", "..") or p.startswith("."):
                return HTTPStatus.BAD_REQUEST, {"error": "Invalid folder path"}
            folder_parts.append(p)

    root = shared_files_dir().resolve()
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to access shared files directory: {exc}"}

    target_dir = root.joinpath(*folder_parts) if folder_parts else root
    if not is_path_within(target_dir, root):
        return HTTPStatus.BAD_REQUEST, {"error": "Invalid folder path"}

    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to create folder: {exc}"}

    candidate = target_dir / clean_name
    if not overwrite and (candidate.exists() or candidate.is_symlink()):
        stem = candidate.stem
        suffix = candidate.suffix
        found = None
        for idx in range(1, 10000):
            alt = target_dir / f"{stem}-{idx}{suffix}"
            if not alt.exists() and not alt.is_symlink():
                found = alt
                break
        if found is None:
            return HTTPStatus.CONFLICT, {"error": "Too many files with the same name"}
        candidate = found

    # Check is_symlink() directly so dangling symlinks are also rejected
    if candidate.is_symlink():
        return HTTPStatus.BAD_REQUEST, {"error": "Cannot overwrite symlink"}

    if not is_path_within(candidate.parent, root):
        return HTTPStatus.BAD_REQUEST, {"error": "Invalid target path"}

    raw_bytes = bytes(data)
    try:
        # Write raw bytes cleanly in binary mode to preserve exact line endings (LF/CRLF) on Windows
        atomic_write_bytes(candidate, raw_bytes, fsync=True)
    except OSError as exc:
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to save file: {exc}"}

    _invalidate_shared_files_cache(root)
    try:
        rel = candidate.resolve().relative_to(root).as_posix()
    except (OSError, ValueError):
        rel = "/".join(folder_parts + [candidate.name])

    listing = list_shared_files()
    listing["ok"] = True
    listing["uploaded"] = {
        "name": candidate.name,
        "rel_path": rel,
        "folder": "/".join(folder_parts),
        "url": "/files/" + "/".join(quote(seg, safe="") for seg in rel.split("/")),
        "size_bytes": len(raw_bytes),
    }
    return HTTPStatus.OK, listing


def delete_shared_file(rel_path: str) -> tuple[int, dict[str, Any]]:
    """Delete one file inside shared_files_dir() and return the refreshed listing."""
    target = resolve_shared_file_path(rel_path)
    if target is None:
        return HTTPStatus.NOT_FOUND, {"error": "File not found"}
    try:
        target.unlink()
    except OSError as exc:
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to delete file: {exc}"}
    _invalidate_shared_files_cache(shared_files_dir())
    listing = list_shared_files()
    listing["ok"] = True
    listing["deleted"] = rel_path
    return HTTPStatus.OK, listing


# Backwards-compatible aliases
shared_images_dir = shared_files_dir
resolve_shared_image_path = resolve_shared_file_path
list_shared_images = list_shared_files
delete_shared_image = delete_shared_file


def _allowed_media_prefixes(project_dir: Path | None) -> tuple[str, ...]:
    prefixes = list(ALLOWED_MEDIA_PREFIXES)
    if project_dir and project_dir.is_dir():
        prof = get_project_profile(project_dir)
        for root in (prof.get("paths") or {}).get("media_roots") or []:
            norm = str(root or "").strip().replace("\\", "/").strip("/")
            if norm:
                pref = norm + "/"
                if pref not in prefixes:
                    prefixes.append(pref)
    return tuple(prefixes)


def _resolve_safe_project_media(project_dir: Path, rel_path: str) -> Path | None:
    """Resolve a repo-relative image path strictly inside allowed visual directories."""
    if not rel_path or "\x00" in rel_path or not project_dir.is_dir():
        return None
    norm = rel_path.strip().replace("\\", "/").lstrip("./")
    if not norm or norm.startswith("/"):
        return None
    try:
        base = project_dir.resolve()
        target = (base / norm).resolve()
    except OSError:
        return None
    if not is_path_within(target, base):
        return None
    prefixes = _allowed_media_prefixes(project_dir)
    if not any(
        is_path_within(base / pref.rstrip("/"), base) and is_path_within(target, base / pref.rstrip("/"))
        for pref in prefixes
    ):
        return None
    if target.suffix.lower() not in ALLOWED_IMAGE_EXTS or not target.is_file():
        return None
    return target


def _resolve_windows_desktop_dir() -> Path | None:
    """Resolve Windows Desktop directory via powershell.exe at most once per process."""
    global _WIN_DESKTOP_RESOLVED, _WIN_DESKTOP_DIR
    run_cmd_fn = srv_attr("run_cmd", run_cmd)
    which_fn = shutil.which
    is_mocked = (run_cmd_fn is not run_cmd) or (which_fn is not _REAL_SHUTIL_WHICH)

    if not is_mocked:
        with _WIN_DESKTOP_LOCK:
            if _WIN_DESKTOP_RESOLVED:
                return _WIN_DESKTOP_DIR

    resolved_dir: Path | None = None
    ps_exe = which_fn("powershell.exe")
    if ps_exe:
        win_desk = run_cmd_fn(
            [ps_exe, "-NoProfile", "-NonInteractive", "-Command", "[Environment]::GetFolderPath('Desktop')"],
            timeout=4.0,
        ).strip().splitlines()
        if win_desk:
            resolved_dir = win_to_posix_path(win_desk[-1].strip())

    if not is_mocked:
        with _WIN_DESKTOP_LOCK:
            _WIN_DESKTOP_DIR = resolved_dir
            _WIN_DESKTOP_RESOLVED = True
    return resolved_dir


def _resolve_look_lock_pdf(project_dir: Path, version: str) -> Path | None:
    """Locate `<version>-look-lock.pdf` in Saved/Logs/look-lock or Windows Desktop."""
    if not version or not VERSION_DIR_RE.match(version):
        return None
    fname = f"{version}-look-lock.pdf"
    mirror = project_dir / "Saved" / "Logs" / "look-lock" / version / fname
    if mirror.is_file():
        return mirror
    # Check env / .env.local WIN_DESKTOP_DIR
    env_desk = os.environ.get("WIN_DESKTOP_DIR", "").strip()
    if not env_desk and (project_dir / ".env.local").is_file():
        try:
            for raw in (project_dir / ".env.local").read_text(encoding="utf-8", errors="replace").splitlines():
                if raw.strip().startswith("WIN_DESKTOP_DIR="):
                    env_desk = raw.split("=", 1)[1].strip().strip('"').strip("'")
                    break
        except OSError:
            pass
    if env_desk:
        dp = win_to_posix_path(env_desk)
        if dp and (dp / fname).is_file():
            return dp / fname
    home_desk = Path.home() / "Desktop" / fname
    if home_desk.is_file():
        return home_desk
    # Dynamic Windows Desktop fallback (cached once per process to avoid repeated WSL2 powershell spawns)
    win_dp = _resolve_windows_desktop_dir()
    if win_dp and (win_dp / fname).is_file():
        return win_dp / fname
    return None


def extract_pm_message_media(
    project_dir: Path,
    reply_text: str,
    turn_started_ts: float = 0.0,
) -> dict[str, Any]:
    """Discover inline images & look-lock mockup decks referenced or generated during a PM turn."""
    if not project_dir.is_dir():
        return {"images": [], "look_lock": [], "pdf_versions": []}

    mentioned_versions: list[str] = []
    for m in LOOK_LOCK_VER_MENTION_RE.finditer(reply_text or ""):
        v = m.group(1) or m.group(2)
        if v and v not in mentioned_versions:
            mentioned_versions.append(v)

    # Also detect any look-lock manifest written/updated during this turn
    ll_root = project_dir / "Saved" / "Logs" / "look-lock"
    if ll_root.is_dir() and turn_started_ts > 0:
        for mf in sorted(ll_root.glob("v*/manifest.json")):
            try:
                if mf.stat().st_mtime >= (turn_started_ts - 2.0):
                    ver = mf.parent.name
                    if ver not in mentioned_versions:
                        mentioned_versions.append(ver)
            except OSError:
                continue

    look_lock_decks: list[dict[str, Any]] = []
    used_img_paths: set[str] = set()
    pdf_versions: list[str] = []

    for ver in mentioned_versions:
        if _resolve_look_lock_pdf(project_dir, ver) is not None and ver not in pdf_versions:
            pdf_versions.append(ver)
        mf = ll_root / ver / "manifest.json"
        if mf.is_file():
            mdata = safe_read_json(mf)
            if isinstance(mdata, dict) and isinstance(mdata.get("items"), list):
                deck_items: list[dict[str, Any]] = []
                for item in mdata["items"]:
                    if not isinstance(item, dict):
                        continue
                    rec = str(item.get("recommendation") or "").strip().upper()
                    opts_out: list[dict[str, Any]] = []
                    for opt in item.get("options") or []:
                        if not isinstance(opt, dict):
                            continue
                        raw_img = str(opt.get("image") or "").strip().replace("\\", "/").lstrip("./")
                        if not raw_img or _resolve_safe_project_media(project_dir, raw_img) is None:
                            continue
                        used_img_paths.add(raw_img)
                        lbl = str(opt.get("label") or "").strip()
                        is_rec = bool(rec) and (lbl.upper() == rec or rec.startswith(f"{lbl.upper()} ") or rec.startswith(f"{lbl.upper()}:"))
                        opts_out.append({
                            "label": lbl,
                            "title": str(opt.get("title") or f"Option {lbl}"),
                            "summary": str(opt.get("summary") or opt.get("description") or "")[:180],
                            "image": raw_img,
                            "is_recommended": is_rec,
                        })
                    if opts_out:
                        deck_items.append({
                            "art_id": str(item.get("art_id") or ""),
                            "name": str(item.get("name") or ""),
                            "recommendation": str(item.get("recommendation") or ""),
                            "options": opts_out,
                        })
                if deck_items:
                    look_lock_decks.append({
                        "version": ver,
                        "title": str(mdata.get("title") or f"{ver} Look-Lock Options"),
                        "pdf_available": ver in pdf_versions,
                        "items": deck_items,
                    })

    images: list[dict[str, str]] = []
    # Explicit image paths mentioned in the assistant reply
    for m in MEDIA_PATH_RE.finditer(reply_text or ""):
        rel = m.group(0).strip().replace("\\", "/").lstrip("./")
        if rel in used_img_paths:
            continue
        if _resolve_safe_project_media(project_dir, rel) is not None:
            used_img_paths.add(rel)
            images.append({"path": rel, "label": Path(rel).stem})

    # If a docs/references/vX.Y.Z/ folder was mentioned without a manifest, include its images
    if not look_lock_decks and mentioned_versions:
        for ver in mentioned_versions:
            ref_dir = project_dir / "docs" / "references" / ver
            if ref_dir.is_dir():
                for img_f in sorted(ref_dir.iterdir()):
                    if img_f.is_file() and img_f.suffix.lower() in ALLOWED_IMAGE_EXTS:
                        rel = img_f.relative_to(project_dir).as_posix()
                        if rel not in used_img_paths:
                            used_img_paths.add(rel)
                            images.append({"path": rel, "label": img_f.stem})

    return {
        "images": images[:24],
        "look_lock": look_lock_decks,
        "pdf_versions": pdf_versions,
    }
