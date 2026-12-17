#!/usr/bin/env python3
"""Zero-dependency Look-Lock PDF builder for Agent Workflow Monitor.

Renders a structured look-lock JSON manifest + referenced mockup PNGs into a
print-styled HTML deck (with embedded base64 data URIs so images resolve cleanly
across WSL2 -> Windows) and converts it to `<version>-look-lock.pdf` on the
owner's Windows Desktop using headless Microsoft Edge (or Chrome fallback).

Zero third-party Python dependencies required.
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BROWSER_CANDIDATES: tuple[Path, ...] = (
    Path("/mnt/c/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"),
    Path("/mnt/c/Program Files/Microsoft/Edge/Application/msedge.exe"),
    Path("/mnt/c/Program Files/Google/Chrome/Application/chrome.exe"),
    Path("/mnt/c/Program Files (x86)/Google/Chrome/Application/chrome.exe"),
)

WIN_BROWSER_CANDIDATES: tuple[Path, ...] = (
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
)

VERSION_RE = re.compile(r"^v\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+)?$")

ALLOWED_IMAGE_EXTENSIONS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
MAX_IMAGE_BYTES: int = 25 * 1024 * 1024  # 25 MiB
_IMAGE_MIME_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

_CACHED_DESKTOP_DIR: Path | None = None


def _read_env_local_value(repo_root: Path, key: str) -> str:
    env_file = repo_root / ".env.local"
    if not env_file.is_file():
        return ""
    try:
        for raw in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""


def _win_path_to_posix(raw_path: str) -> Path:
    s = raw_path.strip().strip('"').strip("'")
    if os.name == "nt":
        return Path(s).expanduser()
    m = re.match(r"^([A-Za-z]):[/\\](.*)$", s)
    if m:
        drive = m.group(1).lower()
        rest = m.group(2).replace("\\", "/").lstrip("/")
        return Path(f"/mnt/{drive}/{rest}")
    return Path(s).expanduser()


def _detect_system_desktop_dir() -> Path:
    """Resolve the system/Windows Desktop directory using fast paths before PowerShell."""
    userprofile = os.environ.get("USERPROFILE", "").strip()
    if userprofile:
        cand = _win_path_to_posix(userprofile) / "Desktop"
        if cand.is_dir():
            return cand

    onedrive = os.environ.get("OneDrive", "").strip() or os.environ.get("OneDriveConsumer", "").strip()
    if onedrive:
        cand = _win_path_to_posix(onedrive) / "Desktop"
        if cand.is_dir():
            return cand

    if os.name != "nt":
        wsl_users_root = Path("/mnt/c/Users")
        if wsl_users_root.is_dir():
            user_name = (os.environ.get("LOGNAME") or os.environ.get("USER") or "").strip()
            if user_name and "/" not in user_name and "\\" not in user_name and ".." not in user_name:
                for cand in (
                    wsl_users_root / user_name / "Desktop",
                    wsl_users_root / user_name / "OneDrive" / "Desktop",
                ):
                    if cand.is_dir():
                        return cand

    ps_exe = shutil.which("powershell.exe")
    if ps_exe:
        try:
            proc = subprocess.run(
                [
                    ps_exe,
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "[Environment]::GetFolderPath('Desktop')",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=15,
                check=False,
            )
            win_desktop = proc.stdout.strip().splitlines()
            if proc.returncode == 0 and win_desktop:
                raw_win = win_desktop[-1].strip()
                if raw_win:
                    if os.name != "nt":
                        wslpath = shutil.which("wslpath")
                        if wslpath:
                            wp = subprocess.run(
                                [wslpath, "-u", raw_win],
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL,
                                text=True,
                                timeout=5,
                                check=False,
                            )
                            if wp.returncode == 0 and wp.stdout.strip():
                                return Path(wp.stdout.strip())
                    return _win_path_to_posix(raw_win)
        except Exception:
            pass

    return Path.home() / "Desktop"


def resolve_desktop_dir(repo_root: Path | None = None) -> Path:
    """Resolve the Windows Desktop directory dynamically, caching system detection once per process."""
    global _CACHED_DESKTOP_DIR
    env_val = os.environ.get("WIN_DESKTOP_DIR", "").strip()
    if not env_val and repo_root is not None:
        env_val = _read_env_local_value(repo_root, "WIN_DESKTOP_DIR")
    if env_val:
        return _win_path_to_posix(env_val)

    if _CACHED_DESKTOP_DIR is None:
        _CACHED_DESKTOP_DIR = _detect_system_desktop_dir()
    return _CACHED_DESKTOP_DIR


def find_headless_browser() -> Path | None:
    """Locate Microsoft Edge or Chrome executable for headless --print-to-pdf."""
    override = os.environ.get("LOOK_LOCK_BROWSER_BIN", "").strip()
    if override:
        p = _win_path_to_posix(override)
        if p.is_file():
            return p
    candidates = WIN_BROWSER_CANDIDATES if os.name == "nt" else BROWSER_CANDIDATES
    for cand in candidates:
        if cand.is_file():
            return cand
    for name in ("msedge.exe", "chrome.exe", "chromium", "chromium-browser", "google-chrome"):
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def _to_windows_path(path: Path) -> str:
    if os.name == "nt":
        return str(path.resolve())
    wslpath = shutil.which("wslpath")
    if wslpath:
        proc = subprocess.run(
            [wslpath, "-w", str(path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    return str(path)


def _windows_path_to_file_uri(win_path: str) -> str:
    """Convert a Windows path (drive or UNC) to a properly percent-encoded file:/// URI."""
    norm = win_path.replace("\\", "/")
    if norm.startswith("//"):
        parts = [seg for seg in norm.lstrip("/").split("/") if seg]
        encoded = "/".join(urllib.parse.quote(seg, safe="") for seg in parts)
        return f"file://{encoded}"
    m = re.match(r"^([A-Za-z]):/(.*)$", norm)
    if m:
        drive = m.group(1)
        rest_parts = m.group(2).split("/")
        encoded_rest = "/".join(urllib.parse.quote(seg, safe="") for seg in rest_parts)
        return f"file:///{drive}:/{encoded_rest}"
    parts = norm.lstrip("/").split("/")
    encoded = "/".join(urllib.parse.quote(seg, safe="") for seg in parts)
    return f"file:///{encoded}"


def _encode_image_data_uri(img_path: Path, max_bytes: int = MAX_IMAGE_BYTES) -> str | None:
    try:
        if not img_path.is_file():
            return None
        ext = img_path.suffix.lower()
        if ext not in ALLOWED_IMAGE_EXTENSIONS:
            return None
        st = img_path.stat()
        if st.st_size <= 0 or st.st_size > max_bytes:
            return None
        with img_path.open("rb") as fh:
            raw = fh.read(max_bytes + 1)
        if not raw or len(raw) > max_bytes:
            return None
    except OSError:
        return None
    mime = _IMAGE_MIME_TYPES.get(ext) or mimetypes.guess_type(str(img_path))[0] or "image/png"
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _resolve_image(raw_path: str, base_dirs: list[Path]) -> Path | None:
    if not raw_path or not isinstance(raw_path, str) or "\x00" in raw_path:
        return None
    norm_raw = raw_path.replace("\\", "/")
    if ".." in Path(norm_raw).parts:
        return None

    resolved_bases: list[Path] = []
    for base in base_dirs:
        try:
            resolved_bases.append(base.resolve())
        except OSError:
            continue
    if not resolved_bases:
        return None

    p = Path(raw_path)
    if p.is_absolute():
        try:
            cand = p.resolve()
        except OSError:
            return None
        if (
            any(cand.is_relative_to(base) for base in resolved_bases)
            and cand.suffix.lower() in ALLOWED_IMAGE_EXTENSIONS
            and cand.is_file()
        ):
            return cand
        return None

    for base in resolved_bases:
        try:
            cand = (base / p).resolve()
        except OSError:
            continue
        if (
            cand.is_relative_to(base)
            and cand.suffix.lower() in ALLOWED_IMAGE_EXTENSIONS
            and cand.is_file()
        ):
            return cand
    return None


def render_look_lock_html(
    manifest: dict[str, Any],
    base_dirs: list[Path],
    version_override: str | None = None,
) -> str:
    """Render a self-contained print-ready HTML document from a look-lock manifest."""
    version = version_override or str(manifest.get("version") or "v0.0.0")
    title = str(manifest.get("title") or f"{version} Look-Lock Options")
    release_tier = str(manifest.get("release_tier") or "Tier 2: Production")
    summary = str(manifest.get("summary") or "")
    cover_subtitle = str(manifest.get("subtitle") or "").strip()
    if not cover_subtitle:
        for base in base_dirs:
            prof_file = base / "project-profile.json"
            if prof_file.is_file():
                try:
                    prof = json.loads(prof_file.read_text(encoding="utf-8"))
                    sub = str(((prof.get("review_artifacts") or {}).get("look_lock_cover_subtitle")) or "").strip()
                    if sub:
                        cover_subtitle = sub
                        break
                    pname = str(((prof.get("project") or {}).get("name")) or "").strip()
                    if pname:
                        cover_subtitle = f"{pname} • Visual Look-Lock Review Deck"
                        break
                except (OSError, json.JSONDecodeError):
                    pass
    if not cover_subtitle:
        cover_subtitle = "Visual Look-Lock Review Deck"
    generated_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    items = manifest.get("items") or []
    defaults_block = manifest.get("proposed_defaults") or []

    esc = html.escape

    summary_rows: list[str] = []
    item_sections: list[str] = []

    for idx, item in enumerate(items, start=1):
        art_id = str(item.get("art_id") or f"ART-{idx:03d}")
        name = str(item.get("name") or art_id)
        feature_id = str(item.get("feature_id") or "")
        disposition = str(item.get("disposition") or "New")
        variants = str(item.get("variants") or "")
        readability = str(item.get("readability") or "")
        recommendation = str(item.get("recommendation") or "")
        budget_notes = str(item.get("budget_notes") or "")
        options = item.get("options") or []

        opt_labels = " / ".join(str(o.get("label") or "") for o in options if o.get("label"))
        summary_rows.append(
            f"<tr>"
            f"<td><strong>{esc(art_id)}</strong></td>"
            f"<td>{esc(name)}</td>"
            f"<td>{esc(feature_id or '—')}</td>"
            f"<td>{esc(disposition)}</td>"
            f"<td>{esc(opt_labels or 'A / B / C')}</td>"
            f"<td><span class='rec-pill'>{esc(recommendation or '—')}</span></td>"
            f"</tr>"
        )

        option_cards: list[str] = []
        for opt in options:
            label = str(opt.get("label") or "")
            opt_title = str(opt.get("title") or f"Option {label}")
            opt_desc = str(opt.get("summary") or opt.get("description") or "")
            tradeoffs = str(opt.get("tradeoffs") or "")
            palette = str(opt.get("palette") or "")
            img_raw = str(opt.get("image") or "")
            is_rec = bool(recommendation) and (
                label.strip().upper() == recommendation.strip().upper()
                or recommendation.strip().upper().startswith(f"{label.strip().upper()} ")
                or recommendation.strip().upper().startswith(f"{label.strip().upper()}:")
            )

            img_path = _resolve_image(img_raw, base_dirs)
            data_uri = _encode_image_data_uri(img_path) if img_path else None
            if data_uri:
                img_html = f"<img class='opt-img' src='{data_uri}' alt='{esc(art_id)} {esc(label)}' />"
            else:
                missing_note = f"Image not found: {img_raw}" if img_raw else "Text-only option"
                img_html = f"<div class='img-placeholder'>{esc(missing_note)}</div>"

            rec_badge = "<span class='rec-badge'>RECOMMENDED</span>" if is_rec else ""
            meta_bits = []
            if palette:
                meta_bits.append(f"<div><strong>Palette / Material:</strong> {esc(palette)}</div>")
            if tradeoffs:
                meta_bits.append(f"<div><strong>Readability &amp; Budget:</strong> {esc(tradeoffs)}</div>")
            meta_html = f"<div class='opt-meta'>{''.join(meta_bits)}</div>" if meta_bits else ""

            option_cards.append(
                f"<div class='opt-card {'is-rec' if is_rec else ''}'>"
                f"  <div class='opt-head'>"
                f"    <span class='opt-label'>Option {esc(label)}</span>"
                f"    {rec_badge}"
                f"  </div>"
                f"  <div class='opt-title'>{esc(opt_title)}</div>"
                f"  {img_html}"
                f"  <p class='opt-desc'>{esc(opt_desc)}</p>"
                f"  {meta_html}"
                f"</div>"
            )

        info_bits = []
        if feature_id:
            info_bits.append(f"<span><strong>Feature:</strong> {esc(feature_id)}</span>")
        if disposition:
            info_bits.append(f"<span><strong>Disposition:</strong> {esc(disposition)}</span>")
        if variants:
            info_bits.append(f"<span><strong>Variants:</strong> {esc(variants)}</span>")
        if recommendation:
            info_bits.append(f"<span><strong>Designer Pick:</strong> {esc(recommendation)}</span>")

        item_sections.append(
            f"<section class='art-page'>"
            f"  <div class='art-header'>"
            f"    <div>"
            f"      <div class='art-id'>{esc(art_id)}</div>"
            f"      <h2>{esc(name)}</h2>"
            f"    </div>"
            f"    <div class='art-chips'>{''.join(info_bits)}</div>"
            f"  </div>"
            f"  {f'<p class=\"art-note\"><strong>Readability Target:</strong> {esc(readability)}</p>' if readability else ''}"
            f"  {f'<p class=\"art-note\"><strong>Standing Budget Notes:</strong> {esc(budget_notes)}</p>' if budget_notes else ''}"
            f"  <div class='opt-grid cols-{min(3, max(1, len(options)))}'>{''.join(option_cards)}</div>"
            f"</section>"
        )

    defaults_html = ""
    if defaults_block:
        d_rows = []
        for d in defaults_block:
            d_rows.append(
                f"<tr>"
                f"<td><strong>{esc(str(d.get('id') or d.get('art_id') or ''))}</strong></td>"
                f"<td>{esc(str(d.get('item') or d.get('name') or ''))}</td>"
                f"<td>{esc(str(d.get('proposed_default') or d.get('default') or ''))}</td>"
                f"<td>{esc(str(d.get('alternative') or '—'))}</td>"
                f"</tr>"
            )
        defaults_html = (
            "<section class='art-page'>"
            "  <h2>Proposed Defaults (Reply \"Defaults OK\" or override by ID)</h2>"
            "  <table class='summary-table'>"
            "    <thead><tr><th>ID</th><th>Item</th><th>Proposed Default</th><th>Alternative</th></tr></thead>"
            f"    <tbody>{''.join(d_rows)}</tbody>"
            "  </table>"
            "</section>"
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline';" />
<title>{esc(version)} Look-Lock Review</title>
<style>
  @page {{
    size: landscape;
    margin: 12mm;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: "Segoe UI", -apple-system, BlinkMacSystemFont, sans-serif;
    background: #ffffff;
    color: #161b22;
    font-size: 11px;
    line-height: 1.45;
  }}
  .cover {{
    border-bottom: 2px solid #1f2937;
    padding-bottom: 12px;
    margin-bottom: 16px;
  }}
  .eyebrow {{
    text-transform: uppercase;
    letter-spacing: 0.08em;
    font-size: 10px;
    font-weight: 700;
    color: #0e7490;
  }}
  h1 {{
    margin: 4px 0 6px;
    font-size: 22px;
    color: #0f172a;
  }}
  h2 {{
    margin: 2px 0 8px;
    font-size: 16px;
    color: #0f172a;
  }}
  .cover-meta {{
    display: flex;
    gap: 18px;
    font-size: 11px;
    color: #475569;
  }}
  .cover-summary {{
    margin-top: 8px;
    color: #334155;
    max-width: 960px;
  }}
  .summary-table {{
    width: 100%;
    border-collapse: collapse;
    margin-top: 10px;
    font-size: 11px;
  }}
  .summary-table th, .summary-table td {{
    border: 1px solid #cbd5e1;
    padding: 6px 8px;
    text-align: left;
  }}
  .summary-table th {{
    background: #f1f5f9;
    font-weight: 700;
    color: #0f172a;
  }}
  .rec-pill {{
    display: inline-block;
    background: #ecfeff;
    color: #0e7490;
    border: 1px solid #a5f3fc;
    border-radius: 999px;
    padding: 1px 8px;
    font-weight: 700;
    font-size: 10px;
  }}
  .art-page {{
    page-break-before: always;
    break-before: page;
  }}
  .art-header {{
    display: flex;
    justify-content: space-between;
    align-items: flex-end;
    border-bottom: 1px solid #cbd5e1;
    padding-bottom: 6px;
    margin-bottom: 8px;
  }}
  .art-id {{
    font-size: 11px;
    font-weight: 700;
    color: #0e7490;
    letter-spacing: 0.05em;
  }}
  .art-chips {{
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
    font-size: 10.5px;
    color: #334155;
  }}
  .art-note {{
    margin: 4px 0 6px;
    color: #334155;
  }}
  .opt-grid {{
    display: grid;
    gap: 12px;
    margin-top: 10px;
  }}
  .opt-grid.cols-1 {{ grid-template-columns: 1fr; }}
  .opt-grid.cols-2 {{ grid-template-columns: repeat(2, 1fr); }}
  .opt-grid.cols-3 {{ grid-template-columns: repeat(3, 1fr); }}
  .opt-card {{
    border: 1px solid #cbd5e1;
    border-radius: 8px;
    padding: 10px;
    background: #f8fafc;
    break-inside: avoid;
  }}
  .opt-card.is-rec {{
    border: 2px solid #0891b2;
    background: #f0fdfa;
  }}
  .opt-head {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 4px;
  }}
  .opt-label {{
    font-weight: 800;
    font-size: 12px;
    color: #0f172a;
  }}
  .rec-badge {{
    background: #0891b2;
    color: #ffffff;
    font-size: 9px;
    font-weight: 700;
    padding: 2px 6px;
    border-radius: 4px;
    letter-spacing: 0.04em;
  }}
  .opt-title {{
    font-weight: 600;
    font-size: 12px;
    margin-bottom: 8px;
    color: #1e293b;
  }}
  .opt-img {{
    width: 100%;
    max-height: 290px;
    object-fit: contain;
    background: #0f172a;
    border-radius: 6px;
    border: 1px solid #cbd5e1;
    display: block;
    margin-bottom: 8px;
  }}
  .img-placeholder {{
    height: 180px;
    border: 1px dashed #94a3b8;
    border-radius: 6px;
    display: flex;
    align-items: center;
    justify-content: center;
    color: #64748b;
    background: #ffffff;
    margin-bottom: 8px;
    padding: 8px;
    text-align: center;
  }}
  .opt-desc {{
    margin: 0 0 6px;
    color: #1e293b;
  }}
  .opt-meta {{
    font-size: 10px;
    color: #475569;
    border-top: 1px solid #e2e8f0;
    padding-top: 6px;
    display: flex;
    flex-direction: column;
    gap: 3px;
  }}
</style>
</head>
<body>
  <header class="cover">
    <div class="eyebrow">{esc(cover_subtitle)}</div>
    <h1>{esc(title)}</h1>
    <div class="cover-meta">
      <span><strong>Version:</strong> {esc(version)}</span>
      <span><strong>Release Tier:</strong> {esc(release_tier)}</span>
      <span><strong>Items:</strong> {len(items)}</span>
      <span><strong>Generated:</strong> {esc(generated_utc)}</span>
    </div>
    {f'<p class="cover-summary">{esc(summary)}</p>' if summary else ''}
  </header>

  <section>
    <h2>Selection Summary</h2>
    <table class="summary-table">
      <thead>
        <tr>
          <th>ART ID</th>
          <th>Asset / Family</th>
          <th>Feature</th>
          <th>Disposition</th>
          <th>Options</th>
          <th>Designer Recommendation</th>
        </tr>
      </thead>
      <tbody>
        {''.join(summary_rows) if summary_rows else '<tr><td colspan="6">No ART-XXX look-lock items listed.</td></tr>'}
      </tbody>
    </table>
    <p style="margin-top:10px; color:#475569;">
      Reply in Product Manager chat with your picks (for example: <code>ART-001: B, ART-002: A, Defaults OK</code>).
      Illustrative mockups live under <code>docs/references/{esc(version)}/</code> and never ship as runtime assets.
    </p>
  </section>

  {''.join(item_sections)}
  {defaults_html}
</body>
</html>
"""


def _needs_no_sandbox(is_windows_exe: bool) -> bool:
    """Only pass --no-sandbox on Linux/WSL browsers when required; never on native Windows."""
    if os.name == "nt" or is_windows_exe:
        return False
    if os.environ.get("LOOK_LOCK_NO_SANDBOX", "").strip().lower() in ("1", "true", "yes"):
        return True
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return True
    if Path("/.dockerenv").exists():
        return True
    try:
        proc_ver = Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower()
        if "microsoft" in proc_ver or "wsl" in proc_ver:
            return True
    except OSError:
        pass
    return False


def convert_html_to_pdf(html_content: str, output_pdf: Path, browser_path: Path | None = None) -> Path:
    """Convert HTML string to PDF via headless Windows Edge/Chrome without third-party deps."""
    browser = browser_path or find_headless_browser()
    if browser is None:
        raise RuntimeError(
            "No headless browser found for zero-dependency PDF export. "
            "Install Microsoft Edge/Chrome or set LOOK_LOCK_BROWSER_BIN."
        )

    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    is_windows_exe = browser.suffix.lower() == ".exe"

    # Place temp HTML alongside output PDF so Windows Edge can read it without UNC/WSL path issues
    tmp_dir = output_pdf.parent if is_windows_exe else Path(tempfile.gettempdir())
    tmp_html: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=tmp_dir,
            prefix=".look-lock-",
            suffix=".html",
            delete=False,
        ) as fh:
            fh.write(html_content)
            tmp_html = Path(fh.name)

        sandbox_flags = ["--no-sandbox"] if _needs_no_sandbox(is_windows_exe) else []
        if is_windows_exe:
            win_out = _to_windows_path(output_pdf)
            win_html = _to_windows_path(tmp_html)
            html_uri = _windows_path_to_file_uri(win_html)
            cmd = [
                str(browser),
                "--headless=new",
                "--disable-gpu",
                *sandbox_flags,
                "--no-pdf-header-footer",
                f"--print-to-pdf={win_out}",
                html_uri,
            ]
        else:
            cmd = [
                str(browser),
                "--headless",
                "--disable-gpu",
                *sandbox_flags,
                "--no-pdf-header-footer",
                f"--print-to-pdf={output_pdf}",
                tmp_html.resolve().as_uri(),
            ]

        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=90,
            check=False,
        )
        if proc.returncode != 0 or not output_pdf.is_file() or output_pdf.stat().st_size == 0:
            raise RuntimeError(
                f"Headless PDF conversion failed (rc={proc.returncode}): "
                f"{(proc.stderr or proc.stdout).strip()[:400]}"
            )
        return output_pdf
    finally:
        if tmp_html is not None:
            tmp_html.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build vX.Y.Z-look-lock.pdf on Windows Desktop (zero-dependency)")
    parser.add_argument("--manifest", type=Path, required=True, help="Path to look-lock JSON manifest")
    parser.add_argument("--version", default=None, help="Version label (e.g. v0.2.0); defaults to manifest.version")
    parser.add_argument("--repo-root", type=Path, default=None, help="Repository root for relative image lookup")
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional explicit PDF output path (defaults to <Windows Desktop>/<version>-look-lock.pdf)",
    )
    parser.add_argument("--html-only", type=Path, default=None, help="Write HTML to path and skip PDF conversion")
    args = parser.parse_args(argv)

    manifest_path = args.manifest.resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    version = args.version or str(manifest.get("version") or "").strip()
    if not version or not VERSION_RE.match(version) or ".." in version or "/" in version or "\\" in version:
        raise SystemExit(f"Invalid or missing version label: '{version}' (expected vX.Y.Z)")

    repo_root = args.repo_root.resolve() if args.repo_root else Path.cwd().resolve()
    base_dirs = [repo_root, manifest_path.parent]
    html_text = render_look_lock_html(manifest, base_dirs=base_dirs, version_override=version)

    if args.html_only is not None:
        args.html_only.parent.mkdir(parents=True, exist_ok=True)
        args.html_only.write_text(html_text, encoding="utf-8")
        print(json.dumps({"version": version, "html_path": str(args.html_only.resolve())}, indent=2))
        return 0

    if args.output is not None:
        out_pdf = args.output.expanduser().resolve()
    else:
        desktop = resolve_desktop_dir(repo_root)
        out_pdf = desktop / f"{version}-look-lock.pdf"

    convert_html_to_pdf(html_text, out_pdf)

    # Mirror a gitignored copy inside Saved/Logs/look-lock/<version>/ so local web UI can serve it cleanly
    mirror_pdf: Path | None = None
    if (repo_root / ".git").exists():
        mirror_dir = repo_root / "Saved" / "Logs" / "look-lock" / version
        mirror_dir.mkdir(parents=True, exist_ok=True)
        mirror_cand = (mirror_dir / f"{version}-look-lock.pdf").resolve()
        if mirror_cand != out_pdf.resolve():
            shutil.copy2(out_pdf, mirror_cand)
        mirror_pdf = mirror_cand

    print(
        json.dumps(
            {
                "version": version,
                "pdf_path": str(out_pdf),
                "mirror_pdf_path": str(mirror_pdf) if mirror_pdf else "",
                "size_bytes": out_pdf.stat().st_size,
                "items": len(manifest.get("items") or []),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
