"""Business logic for GitHub repository slug resolution and spec PR discovery/caching."""

from __future__ import annotations

import base64
import datetime
import json
import os
import re
import shutil
import subprocess
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any
from urllib.parse import quote

from server.services.models_service import parse_spec_model_overrides
from server.services.projects_service import is_git_repo
from server.state import (
    GITHUB_PR_VERSION_RE,
    PR_CACHE_TTL_SEC,
    SPEC_PR_BRANCH_RE,
    VERSION_DIR_RE,
    _PR_CACHE,
    _PR_CACHE_LOCK,
    _PR_SPEC_CACHE,
    _PR_SPEC_CACHE_LOCK,
    _PR_SPEC_CACHE_MAX,
    _SLUG_CACHE,
    _SLUG_CACHE_LOCK,
    _command_output,
    _snapshot_future,
    pid_alive,
    run_cmd,
    safe_read_json,
    srv_attr,
    valid_github_slug,
)

_PR_CACHE_MAX = 128
_SLUG_CACHE_MAX = 256
_PR_SPEC_LRU_MAX = max(256, _PR_SPEC_CACHE_MAX)
_PR_SPEC_MISSING_MAX = 512
_PR_SPEC_MISSING_CACHE: OrderedDict[tuple[str, str, str], float] = OrderedDict()
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _lru_get(cache: dict[Any, Any], key: Any) -> Any:
    if key not in cache:
        return None
    if isinstance(cache, OrderedDict):
        cache.move_to_end(key)
        return cache[key]
    val = cache.pop(key)
    cache[key] = val
    return val


def _lru_set(cache: dict[Any, Any], key: Any, value: Any, maxsize: int) -> None:
    if key in cache:
        if isinstance(cache, OrderedDict):
            cache[key] = value
            cache.move_to_end(key)
        else:
            cache.pop(key)
            cache[key] = value
    else:
        cache[key] = value
    while len(cache) > maxsize:
        if isinstance(cache, OrderedDict):
            cache.popitem(last=False)
        else:
            cache.pop(next(iter(cache)), None)


def invalidate_pr_cache_for_project(project_dir: Path | None = None, github_slug: str | None = None) -> None:
    """Invalidate only the PR cache entries belonging to one project/slug."""
    p_norm = ""
    if project_dir is not None:
        try:
            p_norm = os.path.normcase(str(project_dir.resolve()))
        except OSError:
            p_norm = os.path.normcase(str(project_dir))
    slug_low = (github_slug or "").strip().lower()
    if not slug_low and project_dir is not None:
        with _SLUG_CACHE_LOCK:
            try:
                skey = str(project_dir.resolve())
            except OSError:
                skey = str(project_dir)
            slug_entry = _SLUG_CACHE.get(skey)
            if slug_entry and slug_entry[1]:
                slug_low = slug_entry[1].lower()
    pr_cache = srv_attr("_PR_CACHE", _PR_CACHE)
    with _PR_CACHE_LOCK:
        if not p_norm and not slug_low:
            pr_cache.clear()
            return
        for k in list(pr_cache.keys()):
            if not isinstance(k, tuple) or len(k) != 2:
                continue
            k_slug, k_dir = k
            if (p_norm and k_dir and os.path.normcase(str(k_dir)) == p_norm) or (slug_low and k_slug == slug_low):
                pr_cache.pop(k, None)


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
            cached = _lru_get(_SLUG_CACHE, key)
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
            _lru_set(_SLUG_CACHE, key, (mtime_ns, slug), _SLUG_CACHE_MAX)
    return slug


def _is_confirmed_gh_404(stderr: str, stdout: str) -> bool:
    """Return True only when GitHub explicitly confirmed 404 Not Found (never transient/rate-limit errors)."""
    combined = f"{stderr}\n{stdout}"
    low = combined.lower()
    if any(tok in low for tok in ("rate limit", "abuse", "timed out", "timeout", "connection", "502", "503", "504", "401", "403")):
        return False
    return ("http 404" in low) or ("404 not found" in low) or ('"status":"404"' in low) or ('"status": "404"' in low)


def _gh_fetch_spec_content(gh_bin: str, slug: str, rel: str, ref: str) -> tuple[str | None, bool]:
    """Fetch base64-encoded file content via `gh api`. Returns (decoded_text_or_None, confirmed_404)."""
    if not valid_github_slug(slug):
        return None, False
    encoded_rel = "/".join(quote(seg, safe="") for seg in rel.split("/"))
    encoded_ref = quote(ref, safe="")
    cmd = [gh_bin, "api", f"repos/{slug}/contents/{encoded_rel}?ref={encoded_ref}", "--jq", ".content"]

    run_cmd_fn = srv_attr("run_cmd", run_cmd)
    cmd_out_fn = srv_attr("_command_output", _command_output)
    if run_cmd_fn is not run_cmd or cmd_out_fn is not _command_output:
        raw_b64 = run_cmd_fn(cmd, timeout=6.0).strip()
        if not raw_b64:
            return None, False
        if raw_b64.startswith("{") and _is_confirmed_gh_404("", raw_b64):
            return None, True
        try:
            return base64.b64decode(raw_b64).decode("utf-8", errors="replace"), False
        except Exception:
            return None, False

    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=6.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None, False

    if proc.returncode == 0 and proc.stdout.strip():
        try:
            return base64.b64decode(proc.stdout.strip()).decode("utf-8", errors="replace"), False
        except Exception:
            return None, False
    if _is_confirmed_gh_404(proc.stderr or "", proc.stdout or ""):
        return None, True
    return None, False


def _batch_fetch_pr_specs_graphql(
    gh_bin: str,
    project_dir: Path | None,
    slug: str,
    candidates: list[tuple[str, str]],
) -> dict[tuple[str, str], str]:
    """Batch-fetch product specs for multiple uncached (version, head_sha) pairs in a single GraphQL request.

    Transparently returns {} on any failure so callers fall back to per-PR `gh api` / `git show`.
    """
    if not valid_github_slug(slug) or len(candidates) <= 1:
        return {}
    owner, repo_name = slug.split("/", 1)
    p_str = str(project_dir.resolve()) if project_dir else ""
    slug_low = slug.lower()

    query_items: list[tuple[int, str, str, str]] = []
    for idx, (version, head_sha) in enumerate(candidates):
        sha_clean = (head_sha or "").strip()
        if not sha_clean or not _HEX_SHA_RE.fullmatch(sha_clean):
            continue
        if not VERSION_DIR_RE.match(version):
            continue
        rel = f"docs/specs/{version}.md"
        pos_key = (slug_low, p_str, version, sha_clean)
        neg_key = (slug_low, sha_clean, rel)
        with _PR_SPEC_CACHE_LOCK:
            if pos_key in _PR_SPEC_CACHE or neg_key in _PR_SPEC_MISSING_CACHE:
                continue
        query_items.append((idx, version, sha_clean, rel))

    if len(query_items) <= 1:
        return {}

    fields: list[str] = []
    for i, (_, _, sha_clean, rel) in enumerate(query_items):
        fields.append(f'c{i}: object(oid: "{sha_clean}") {{ oid }}')
        fields.append(f's{i}: object(expression: "{sha_clean}:{rel}") {{ ... on Blob {{ text }} }}')

    query = (
        "query($owner: String!, $name: String!) { "
        "repository(owner: $owner, name: $name) { "
        + " ".join(fields)
        + " } }"
    )
    raw = srv_attr("run_cmd", run_cmd)(
        [gh_bin, "api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={repo_name}"],
        timeout=8.0,
    ).strip()
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(payload, dict) or payload.get("errors"):
        return {}
    repo_obj = (payload.get("data") or {}).get("repository")
    if not isinstance(repo_obj, dict):
        return {}

    fetched: dict[tuple[str, str], str] = {}
    now_mono = time.monotonic()
    with _PR_SPEC_CACHE_LOCK:
        for i, (_, version, sha_clean, rel) in enumerate(query_items):
            blob = repo_obj.get(f"s{i}")
            commit_obj = repo_obj.get(f"c{i}")
            pos_key = (slug_low, p_str, version, sha_clean)
            neg_key = (slug_low, sha_clean, rel)
            if isinstance(blob, dict) and isinstance(blob.get("text"), str) and blob["text"].strip():
                text = blob["text"]
                _lru_set(_PR_SPEC_CACHE, pos_key, text, _PR_SPEC_LRU_MAX)
                _PR_SPEC_MISSING_CACHE.pop(neg_key, None)
                fetched[(version, sha_clean)] = text
            elif isinstance(commit_obj, dict) and commit_obj.get("oid"):
                # Commit exists on GitHub and blob is null -> confirmed missing at immutable SHA
                _lru_set(_PR_SPEC_MISSING_CACHE, neg_key, now_mono, _PR_SPEC_MISSING_MAX)
                fetched[(version, sha_clean)] = ""
    return fetched


def _fetch_pr_product_spec_text(
    project_dir: Path | None,
    slug: str | None,
    version: str,
    branch: str,
    head_sha: str,
) -> str:
    rel = f"docs/specs/{version}.md"
    sha_clean = (head_sha or "").strip()
    slug_low = (slug or "").strip().lower()
    p_str = str(project_dir.resolve()) if project_dir else ""
    cache_key = (slug_low, p_str, version, sha_clean)
    neg_key = (slug_low, sha_clean, rel)

    if sha_clean:
        with _PR_SPEC_CACHE_LOCK:
            cached_text = _lru_get(_PR_SPEC_CACHE, cache_key)
            if cached_text is not None:
                return cached_text
            if slug_low and _lru_get(_PR_SPEC_MISSING_CACHE, neg_key) is not None:
                return ""

    # Fast local git lookup at exact immutable head_sha (avoids 200ms+ GitHub API round-trip when fetched)
    has_local_git = bool(project_dir and project_dir.is_dir() and is_git_repo(project_dir))
    if sha_clean and has_local_git and project_dir is not None:
        local_sha_out = srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "show", f"{sha_clean}:{rel}"], timeout=3.0)
        if local_sha_out.strip():
            with _PR_SPEC_CACHE_LOCK:
                _lru_set(_PR_SPEC_CACHE, cache_key, local_sha_out, _PR_SPEC_LRU_MAX)
                if slug_low:
                    _PR_SPEC_MISSING_CACHE.pop(neg_key, None)
            return local_sha_out

    gh_bin = shutil.which("gh")
    if slug and gh_bin:
        ref = sha_clean or branch
        decoded, confirmed_404 = _gh_fetch_spec_content(gh_bin, slug, rel, ref)
        if decoded is not None and decoded.strip():
            if sha_clean:
                with _PR_SPEC_CACHE_LOCK:
                    _lru_set(_PR_SPEC_CACHE, cache_key, decoded, _PR_SPEC_LRU_MAX)
                    _PR_SPEC_MISSING_CACHE.pop(neg_key, None)
            return decoded
        if confirmed_404 and sha_clean:
            with _PR_SPEC_CACHE_LOCK:
                _lru_set(_PR_SPEC_MISSING_CACHE, neg_key, time.monotonic(), _PR_SPEC_MISSING_MAX)
            return ""

    if project_dir and project_dir.is_dir():
        # sha_clean was already queried above when has_local_git is True; avoid duplicate subprocess
        fallback_refs = (f"origin/{branch}", branch) if has_local_git else (sha_clean, f"origin/{branch}", branch)
        for ref in fallback_refs:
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
    pr_cache = srv_attr("_PR_CACHE", _PR_CACHE)
    stale_payload: dict[str, Any] | None = None

    if not force_refresh:
        with _PR_CACHE_LOCK:
            cached = _lru_get(pr_cache, key)
        if cached:
            if srv_attr("time", time).monotonic() - cached[0] < PR_CACHE_TTL_SEC:
                return _annotate_prs_with_pipeline_state(cached[1], orch_dir)
            stale_payload = cached[1]

    if stale_payload is not None and not force_refresh:
        # Stale-while-revalidate: refresh in background via _STATUS_POOL so /api/state never blocks
        srv_attr("_snapshot_future", _snapshot_future)(
            ("prs", *key),
            lambda: _poll_github_prs(project_dir, slug, key),
            0,
            background=True,
        )
        return _annotate_prs_with_pipeline_state(stale_payload, orch_dir)

    raw = srv_attr("_snapshot_future", _snapshot_future)(("prs", *key), lambda: _poll_github_prs(project_dir, slug, key), 0).result()
    return _annotate_prs_with_pipeline_state(raw, orch_dir)


def _poll_github_prs(project_dir: Path | None, slug: str | None, key: tuple[str, str]) -> dict[str, Any]:
    pr_cache = srv_attr("_PR_CACHE", _PR_CACHE)
    if not slug or not valid_github_slug(slug):
        res = {
            "checked_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "repo": None,
            "prs": [],
            "github_versions": [],
            "version_meta": {},
            "error": "No GitHub origin remote" if not slug else f"Invalid GitHub slug: {slug}",
        }
        with _PR_CACHE_LOCK:
            _lru_set(pr_cache, key, (srv_attr("time", time).monotonic(), res), _PR_CACHE_MAX)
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
            _lru_set(pr_cache, key, (srv_attr("time", time).monotonic(), res), _PR_CACHE_MAX)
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
    spec_pr_items: list[tuple[dict[str, Any], str, str, str]] = []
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
            spec_pr_items.append((item, version, head_ref, head_sha))

        # Batch uncached SHAs in a single GraphQL request when >1 spec PR needs fetching
        fetch_spec_fn = srv_attr("_fetch_pr_product_spec_text", _fetch_pr_product_spec_text)
        batch_specs: dict[tuple[str, str], str] = {}
        if len(spec_pr_items) > 1 and fetch_spec_fn is _fetch_pr_product_spec_text:
            batch_specs = _batch_fetch_pr_specs_graphql(
                gh_bin,
                project_dir,
                slug,
                [(ver, sha) for _, ver, _, sha in spec_pr_items],
            )

        for item, version, head_ref, head_sha in spec_pr_items:
            bkey = (version, head_sha.strip())
            if bkey in batch_specs:
                spec_text = batch_specs[bkey]
            else:
                spec_text = fetch_spec_fn(project_dir, slug, version, head_ref, head_sha)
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
            prev_cached = _lru_get(pr_cache, key)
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
        _lru_set(pr_cache, key, (srv_attr("time", time).monotonic(), res), _PR_CACHE_MAX)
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


