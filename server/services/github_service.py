"""Business logic for GitHub repository slug resolution and spec PR discovery/caching."""

from __future__ import annotations

import base64
import datetime
import json
import re
import shutil
import time
from pathlib import Path
from typing import Any

from server.services.models_service import parse_spec_model_overrides
from server.services.projects_service import is_git_repo
from server.state import (
    GITHUB_PR_VERSION_RE,
    PR_CACHE_TTL_SEC,
    SPEC_PR_BRANCH_RE,
    _PR_CACHE,
    _PR_CACHE_LOCK,
    _PR_SPEC_CACHE,
    _PR_SPEC_CACHE_LOCK,
    _PR_SPEC_CACHE_MAX,
    _SLUG_CACHE,
    _SLUG_CACHE_LOCK,
    _snapshot_future,
    pid_alive,
    run_cmd,
    safe_read_json,
    srv_attr,
)


def _parse_github_slug_from_git_config(cfg_path: Path) -> str | None:
    """Fast zero-subprocess origin remote parser for standard .git/config files."""
    try:
        text = cfg_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    in_origin = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_origin = line.lower() == '[remote "origin"]'
            continue
        if in_origin and "=" in line:
            k, v = line.split("=", 1)
            if k.strip().lower() == "url":
                m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", v.strip())
                return m.group(1) if m else None
    return None


def _resolve_git_config_file(resolved: Path) -> Path | None:
    """Resolve the actual git config path for a standard repo or linked worktree."""
    git_entry = resolved / ".git"
    if git_entry.is_dir():
        cfg = git_entry / "config"
        return cfg if cfg.is_file() else None
    if git_entry.is_file():
        try:
            first = git_entry.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
            if first.lower().startswith("gitdir:"):
                raw_gd = first.split(":", 1)[1].strip()
                gd = Path(raw_gd)
                if not gd.is_absolute():
                    gd = (resolved / gd).resolve()
                commondir_f = gd / "commondir"
                if commondir_f.is_file():
                    cd_rel = commondir_f.read_text(encoding="utf-8", errors="replace").strip()
                    cfg = (gd / cd_rel / "config").resolve()
                    if cfg.is_file():
                        return cfg
                cfg = gd / "config"
                if cfg.is_file():
                    return cfg
        except (OSError, IndexError):
            return None
    return None


def _parse_github_slug(project_dir: Path) -> str | None:
    try:
        resolved = project_dir.resolve()
    except OSError:
        resolved = project_dir
    key = str(resolved)
    cfg_path = _resolve_git_config_file(resolved)
    mtime_ns = 0
    if cfg_path is not None:
        try:
            mtime_ns = cfg_path.stat().st_mtime_ns
        except OSError:
            mtime_ns = 0

    if mtime_ns:
        with _SLUG_CACHE_LOCK:
            cached = _SLUG_CACHE.get(key)
            if cached and cached[0] == mtime_ns:
                return cached[1]

    slug: str | None = None
    if cfg_path is not None:
        slug = _parse_github_slug_from_git_config(cfg_path)
    if slug is None:
        # Fallback handles [include], insteadOf, or non-standard remote formatting
        remote = srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "remote", "get-url", "origin"], timeout=3.0).strip()
        if remote:
            m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", remote)
            slug = m.group(1) if m else None

    if mtime_ns:
        with _SLUG_CACHE_LOCK:
            if len(_SLUG_CACHE) > 256:
                _SLUG_CACHE.clear()
            _SLUG_CACHE[key] = (mtime_ns, slug)
    return slug


def _fetch_pr_product_spec_text(
    project_dir: Path | None,
    slug: str | None,
    version: str,
    branch: str,
    head_sha: str,
) -> str:
    rel = f"docs/specs/{version}.md"
    sha_clean = (head_sha or "").strip()
    cache_key = ((slug or "").lower(), str(project_dir.resolve()) if project_dir else "", version, sha_clean)
    if sha_clean:
        with _PR_SPEC_CACHE_LOCK:
            cached_text = _PR_SPEC_CACHE.get(cache_key)
        if cached_text is not None:
            return cached_text

    # Fast local git lookup at exact immutable head_sha (avoids 200ms+ GitHub API round-trip when fetched)
    if sha_clean and project_dir and project_dir.is_dir() and is_git_repo(project_dir):
        local_sha_out = srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "show", f"{sha_clean}:{rel}"], timeout=3.0)
        if local_sha_out.strip():
            with _PR_SPEC_CACHE_LOCK:
                if len(_PR_SPEC_CACHE) >= _PR_SPEC_CACHE_MAX:
                    _PR_SPEC_CACHE.clear()
                _PR_SPEC_CACHE[cache_key] = local_sha_out
            return local_sha_out

    if slug and shutil.which("gh"):
        ref = sha_clean or branch
        raw_b64 = srv_attr("run_cmd", run_cmd)(
            ["gh", "api", f"repos/{slug}/contents/{rel}?ref={ref}", "--jq", ".content"],
            timeout=6.0,
        ).strip()
        if raw_b64:
            try:
                decoded = base64.b64decode(raw_b64).decode("utf-8", errors="replace")
                if sha_clean and decoded.strip():
                    with _PR_SPEC_CACHE_LOCK:
                        if len(_PR_SPEC_CACHE) >= _PR_SPEC_CACHE_MAX:
                            _PR_SPEC_CACHE.clear()
                        _PR_SPEC_CACHE[cache_key] = decoded
                return decoded
            except Exception:
                pass
    if project_dir and project_dir.is_dir():
        for ref in (sha_clean, f"origin/{branch}", branch):
            if not ref:
                continue
            out = srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "show", f"{ref}:{rel}"], timeout=3.0)
            if out.strip():
                return out
        local_p = project_dir / rel
        if local_p.is_file():
            return local_p.read_text(encoding="utf-8", errors="replace")
    return ""


def _sort_versions_desc(versions: set[str] | list[str]) -> list[str]:
    def ver_key(v: str) -> tuple[int, ...]:
        nums = re.findall(r"\d+", v)
        return tuple(int(x) for x in nums) if nums else (0,)

    return sorted(set(versions), key=ver_key, reverse=True)


def fetch_github_spec_prs(
    project_dir: Path | None,
    orch_dir: Path | None,
    force_refresh: bool = False,
    github_slug: str | None = None,
) -> dict[str, Any]:
    """Poll GitHub via `gh pr list --state open` for open versions & `vX.Y.Z-spec` PRs."""
    slug = (github_slug or "").strip() or (srv_attr("_parse_github_slug", _parse_github_slug)(project_dir) if project_dir and project_dir.is_dir() else None)
    key = ((slug or "").lower(), str(project_dir.resolve()) if project_dir else "")
    if not force_refresh:
        with _PR_CACHE_LOCK:
            cached = srv_attr("_PR_CACHE", _PR_CACHE).get(key)
        if cached and srv_attr("time", time).monotonic() - cached[0] < PR_CACHE_TTL_SEC:
            return _annotate_prs_with_pipeline_state(cached[1], orch_dir)
    raw = srv_attr("_snapshot_future", _snapshot_future)(("prs", *key), lambda: _poll_github_prs(project_dir, slug, key), 0).result()
    return _annotate_prs_with_pipeline_state(raw, orch_dir)


def _poll_github_prs(project_dir: Path | None, slug: str | None, key: tuple[str, str]) -> dict[str, Any]:

    if not slug:
        res = {
            "checked_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "repo": None,
            "prs": [],
            "github_versions": [],
            "version_meta": {},
            "error": "No GitHub origin remote",
        }
        with _PR_CACHE_LOCK:
            srv_attr("_PR_CACHE", _PR_CACHE)[key] = (srv_attr("time", time).monotonic(), res)
        return res

    gh_bin = shutil.which("gh")
    if not gh_bin:
        res = {
            "checked_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "repo": slug,
            "prs": [],
            "github_versions": [],
            "version_meta": {},
            "error": "gh CLI not found",
        }
        with _PR_CACHE_LOCK:
            srv_attr("_PR_CACHE", _PR_CACHE)[key] = (srv_attr("time", time).monotonic(), res)
        return res

    raw = srv_attr("run_cmd", run_cmd)(
        [
            gh_bin,
            "pr",
            "list",
            "--repo",
            slug,
            "--state",
            "open",
            "--limit",
            "50",
            "--json",
            "number,title,headRefName,headRefOid,url,updatedAt,author,isDraft,state",
        ],
        timeout=8.0,
    )
    prs: list[dict[str, Any]] = []
    gh_versions_set: set[str] = set()
    version_meta: dict[str, dict[str, Any]] = {}
    err = ""
    if not raw.strip():
        err = "gh pr list failed or timed out"
    else:
        try:
            items = json.loads(raw)
        except json.JSONDecodeError:
            items = []
            err = "Failed to parse gh pr list output"
        if not isinstance(items, list):
            items = []
            err = "Unexpected gh pr list payload"
        for item in items:
            if not isinstance(item, dict):
                continue
            head_ref = str(item.get("headRefName") or "")
            pr_state = str(item.get("state") or "OPEN").upper()
            if pr_state != "OPEN":
                continue
            vm = GITHUB_PR_VERSION_RE.match(head_ref)
            if vm:
                ver = vm.group(1)
                gh_versions_set.add(ver)
                cur = version_meta.get(ver)
                # Prefer spec PR metadata if both -spec and -impl PRs are open
                if cur is None or SPEC_PR_BRANCH_RE.match(head_ref):
                    version_meta[ver] = {
                        "state": pr_state,
                        "pr_number": int(item.get("number") or 0),
                        "branch": head_ref,
                        "url": str(item.get("url") or ""),
                    }

            m = SPEC_PR_BRANCH_RE.match(head_ref)
            if not m:
                continue
            version = m.group(1)
            head_sha = str(item.get("headRefOid") or "")
            spec_text = srv_attr("_fetch_pr_product_spec_text", _fetch_pr_product_spec_text)(project_dir, slug, version, head_ref, head_sha)
            spec_overrides = parse_spec_model_overrides(spec_text)
            author = item.get("author") or {}
            prs.append({
                "number": int(item.get("number") or 0),
                "title": str(item.get("title") or ""),
                "version": version,
                "branch": head_ref,
                "head_sha": head_sha,
                "url": str(item.get("url") or ""),
                "updated_at": str(item.get("updatedAt") or ""),
                "author": str(author.get("login") or "") if isinstance(author, dict) else "",
                "is_draft": bool(item.get("isDraft")),
                "has_product_spec": bool(spec_text.strip()),
                "spec_overrides": spec_overrides,
            })

    if err:
        with _PR_CACHE_LOCK:
            prev_cached = srv_attr("_PR_CACHE", _PR_CACHE).get(key)
        if prev_cached and (prev_cached[1].get("github_versions") or prev_cached[1].get("prs")):
            fallback = dict(prev_cached[1])
            fallback["checked_utc"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            fallback["error"] = err
            return fallback

    res = {
        "checked_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repo": slug,
        "prs": prs,
        "github_versions": _sort_versions_desc(gh_versions_set),
        "version_meta": version_meta,
        "error": err,
    }
    with _PR_CACHE_LOCK:
        srv_attr("_PR_CACHE", _PR_CACHE)[key] = (srv_attr("time", time).monotonic(), res)
    return res


def _annotate_prs_with_pipeline_state(payload: dict[str, Any], orch_dir: Path | None) -> dict[str, Any]:
    out = dict(payload)
    annotated: list[dict[str, Any]] = []
    for pr in payload.get("prs", []):
        p = dict(pr)
        pstate = (safe_read_json(orch_dir / p["version"] / "pipeline-state.json") if orch_dir else None) or {}
        runner_pid = pstate.get("runner_pid")
        runner_alive = bool(isinstance(runner_pid, int) and srv_attr("pid_alive", pid_alive)(runner_pid))
        status = str(pstate.get("status") or "idle")
        if status == "running" and not runner_alive:
            # Check if stage pids are still alive before calling it stopped
            stages = pstate.get("stages") or {}
            any_stage_alive = any(
                isinstance(s, dict) and isinstance(s.get("pid"), int) and srv_attr("pid_alive", pid_alive)(s["pid"])
                for s in stages.values()
            )
            if not any_stage_alive:
                status = "stopped"
        p["pipeline_status"] = status
        p["pipeline_phase"] = str(pstate.get("phase") or "")
        p["pipeline_head_sha"] = str(pstate.get("head_sha") or "")
        p["pipeline_error"] = str(pstate.get("error") or "")
        p["is_new"] = (status == "idle") or (bool(p["head_sha"]) and p["pipeline_head_sha"] != p["head_sha"] and status != "running")
        annotated.append(p)
    out["prs"] = annotated
    return out


def _get_cached_github_prs(project_dir: Path, orch_dir: Path) -> dict[str, Any]:
    slug = srv_attr("_parse_github_slug", _parse_github_slug)(project_dir) if project_dir.is_dir() else None
    key = ((slug or "").lower(), str(project_dir.resolve()))
    with _PR_CACHE_LOCK:
        cached = srv_attr("_PR_CACHE", _PR_CACHE).get(key)
    if cached:
        return _annotate_prs_with_pipeline_state(cached[1], orch_dir)
    return {"checked_utc": None, "repo": slug, "prs": [], "error": ""}


