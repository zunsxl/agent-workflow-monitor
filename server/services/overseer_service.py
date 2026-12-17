"""Business logic for the Pipeline Overseer supervisor agent and watchdog."""

from __future__ import annotations

import datetime
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from collections import OrderedDict
from http import HTTPStatus
from pathlib import Path
from typing import Any

from server import state
from server.services.models_service import get_role_defaults
from server.services.telemetry_service import _empty_token_bucket, collect_token_telemetry
from server.state import (
    BUNDLED_ORCHESTRATOR_DIR,
    CSRF_TOKEN,
    FALLBACK_ROLE_DEFAULTS,
    OVERSEER_ANOMALY_COOLDOWN_SEC,
    OVERSEER_CRITICAL_COOLDOWN_SEC,
    OVERSEER_HANDOFF_GRACE_SEC,
    OVERSEER_HB_DISK_FLUSH_SEC,
    OVERSEER_HEARTBEAT_SEC,
    OVERSEER_ORCH_RETRY_GRACE_SEC,
    OVERSEER_PERIODIC_CHECK_SEC,
    OVERSEER_PR_MERGE_CACHE_TTL_SEC,
    OVERSEER_SESSION_MAX_BYTES,
    OVERSEER_SESSION_MAX_TURNS,
    OVERSEER_STALL_IDLE_SEC,
    OVERSEER_TURN_TIMEOUT_SEC,
    OVERSEER_WARNING_COOLDOWN_SEC,
    PRIMARY_AUTO_START_STAGES,
    VERSION_DIR_RE,
    _OVERSEER_ACTIVE,
    _OVERSEER_FAILED_SINCE,
    _OVERSEER_HB_FLUSH_TS,
    _OVERSEER_LOCK,
    _OVERSEER_PR_MERGE_CACHE,
    _OVERSEER_READY_SINCE,
    _clean_pi_child_env,
    _invalidate_project_cache,
    agent_registry,
    atomic_write_text,
    file_lock,
    get_striped_lock,
    parse_iso_utc,
    pid_alive,
    proc_start_ticks,
    run_cmd,
    safe_getpgid,
    safe_read_json,
    safe_read_tail,
    srv_attr,
    terminate_process_tree,
    valid_github_slug,
)

_OVERSEER_STRIPE_META_LOCK = threading.Lock()
_OVERSEER_STRIPE_LOCKS: dict[tuple[str, str], threading.RLock] = {}
_OVERSEER_MAPS_LOCK = threading.Lock()
_OVERSEER_GENERATIONS: dict[tuple[str, str], int] = {}
_OVERSEER_HB_MEM: OrderedDict[tuple[str, str], str] = OrderedDict()
_OVERSEER_ARCHIVED_SKIP: OrderedDict[tuple[str, str], tuple[int, int, int, int]] = OrderedDict()
_OVERSEER_PR_MERGE_TTL_EFFECTIVE_SEC = max(45.0, float(OVERSEER_PR_MERGE_CACHE_TTL_SEC))
_OVERSEER_MAP_MAX = 512


def _overseer_key(orch_dir: Path, version: str) -> tuple[str, str]:
    try:
        o_key = str(orch_dir.resolve())
    except OSError:
        o_key = str(orch_dir)
    return (o_key, str(version))


def _overseer_version_lock(orch_dir: Path, version: str) -> threading.RLock:
    """Return a striped reentrant lock scoped to ``(orch_dir_resolved, version)``."""
    return get_striped_lock(_OVERSEER_STRIPE_LOCKS, _OVERSEER_STRIPE_META_LOCK, _overseer_key(orch_dir, version), reentrant=True)


def _bump_overseer_gen(key: tuple[str, str]) -> int:
    with _OVERSEER_MAPS_LOCK:
        gen = _OVERSEER_GENERATIONS.get(key, 0) + 1
        _OVERSEER_GENERATIONS[key] = gen
        if len(_OVERSEER_GENERATIONS) > _OVERSEER_MAP_MAX:
            _OVERSEER_GENERATIONS.pop(next(iter(_OVERSEER_GENERATIONS)), None)
        return gen


def _get_overseer_gen(key: tuple[str, str]) -> int:
    with _OVERSEER_MAPS_LOCK:
        return _OVERSEER_GENERATIONS.get(key, 0)


def _prune_bounded_map(mapping: dict[Any, Any], max_size: int = _OVERSEER_MAP_MAX) -> None:
    """Evict oldest entries from ``mapping`` while preserving insertion/timestamp order."""
    while len(mapping) > max_size:
        oldest_key = next(iter(mapping))
        mapping.pop(oldest_key, None)


def _stat_sig(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def _terminate_overseer_proc(pgid: Any, pid: Any) -> bool:
    """Cross-platform Overseer termination honoring server._terminate_pgid_or_pid mocks in tests."""
    fn = srv_attr("_terminate_pgid_or_pid")
    if callable(fn):
        return bool(fn(pgid, pid))
    pid_i = pid if isinstance(pid, int) and pid > 0 else None
    pgid_i = pgid if isinstance(pgid, int) and pgid > 0 else None
    target_pid = pid_i if pid_i is not None else pgid_i
    return terminate_process_tree(target_pid, pgid_i)


def _overseer_popen_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        return {"creationflags": flags} if flags else {}
    return {"start_new_session": True}


class _OverseerLogLease:
    """Cross-platform writable turn-log proxy pairing a log file handle with a platform_proc file_lock."""

    def __init__(self, fh: Any, lock_cm: Any) -> None:
        self._fh = fh
        self._lock_cm = lock_cm
        self._closed = False

    def fileno(self) -> int:
        return self._fh.fileno()

    def write(self, s: str) -> int:
        n = self._fh.write(s)
        self._fh.flush()
        return n

    def flush(self) -> None:
        self._fh.flush()

    def truncate(self, size: int | None = None) -> int:
        if size is None:
            return self._fh.truncate()
        return self._fh.truncate(size)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._fh.flush()
        except OSError:
            pass
        try:
            self._fh.close()
        except OSError:
            pass
        if self._lock_cm is not None:
            try:
                self._lock_cm.__exit__(None, None, None)
            except Exception:
                pass

    def __enter__(self) -> _OverseerLogLease:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def _overseer_dir(orch_dir: Path, version: str) -> Path:
    return orch_dir / version / "overseer"


def _find_overseer_profile_json(project_dir: Path | None) -> Path | None:
    if project_dir and project_dir.is_dir():
        proj_p = project_dir / ".pi" / "profiles" / "overseer.json"
        if proj_p.is_file():
            return proj_p
    global_p = (
        Path(os.environ.get("PI_PROFILE_SWITCH_DIR") or (Path.home() / ".pi-profile-switch"))
        / "profiles"
        / "overseer.json"
    )
    if global_p.is_file():
        return global_p
    return None


def _find_overseer_spec_md(project_dir: Path | None) -> Path | None:
    if project_dir and project_dir.is_dir():
        proj_md = project_dir / "agents" / "overseer.md"
        if proj_md.is_file():
            return proj_md
    global_md = (
        Path(os.environ.get("PI_PROFILE_SWITCH_DIR") or (Path.home() / ".pi-profile-switch"))
        / "agents"
        / "overseer.md"
    )
    if global_md.is_file():
        return global_md
    return None


def _load_overseer_profile_instructions(project_dir: Path | None) -> str:
    rendered = agent_registry.render_role_profile(
        "overseer",
        project_dir,
        agents_dir=srv_attr("_ACTIVE_AGENTS_DIR", state._ACTIVE_AGENTS_DIR),
        scan_roots=srv_attr("_ACTIVE_SCAN_ROOTS", state._ACTIVE_SCAN_ROOTS) or None,
    ).get("rendered") or ""
    if rendered.strip():
        return rendered.strip()
    pf = _find_overseer_profile_json(project_dir)
    if pf:
        data = safe_read_json(pf)
        if isinstance(data, dict) and data.get("instructions"):
            return str(data["instructions"]).strip()
    md = _find_overseer_spec_md(project_dir)
    if md:
        return f"You are operating as the Overseer. Read `{md}` in full and follow it strictly."
    return (
        "You are operating as the Overseer outside the pipeline. Stay strictly control-plane only; "
        "delegate infra/merge/remediation beyond control-plane to a higher-capable model agent."
    )


def _resolve_overseer_models(
    project_dir: Path | None,
    orch_dir: Path | None,
    version: str,
    role_defaults: dict[str, dict[str, str]] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Resolve effective (overseer_cfg, remediator_cfg) honoring run overrides > user defaults > fallback."""
    if isinstance(role_defaults, dict):
        defaults = role_defaults
    elif project_dir and project_dir.is_dir():
        defaults = get_role_defaults(project_dir)
    else:
        defaults = {k: dict(v) for k, v in FALLBACK_ROLE_DEFAULTS.items()}
    ov_cfg = dict(defaults.get("overseer") or FALLBACK_ROLE_DEFAULTS["overseer"])
    rem_cfg = dict(defaults.get("overseer-remediator") or FALLBACK_ROLE_DEFAULTS["overseer-remediator"])

    if orch_dir and version and VERSION_DIR_RE.match(version):
        raw_ov = safe_read_json(orch_dir / version / "run-overrides.json")
        roles_map = raw_ov.get("roles") if isinstance(raw_ov, dict) and isinstance(raw_ov.get("roles"), dict) else {}
        for target_cfg, role_key in ((ov_cfg, "overseer"), (rem_cfg, "overseer-remediator")):
            override = roles_map.get(role_key)
            if isinstance(override, dict):
                if override.get("provider"):
                    target_cfg["provider"] = str(override["provider"]).strip()
                if override.get("model"):
                    target_cfg["model"] = str(override["model"]).strip()
                if override.get("thinking"):
                    target_cfg["thinking"] = str(override["thinking"]).strip().lower()
    return ov_cfg, rem_cfg


def _default_overseer_state(version: str = "", project_id: str = "") -> dict[str, Any]:
    return {
        "status": "sleeping",
        "project_id": project_id,
        "version": version,
        "pr_number": None,
        "branch": "",
        "woken_utc": None,
        "woken_reason": "",
        "slept_utc": None,
        "slept_reason": "",
        "last_heartbeat_utc": None,
        "last_turn_utc": None,
        "last_turn_trigger": "",
        "last_verdict": "",
        "last_summary": "",
        "last_success_verdict": "",
        "last_success_utc": None,
        "rate_limit_count": 0,
        "retry_after_ts": 0.0,
        "session_file": "",
        "session_turn_count": 0,
        "turn_count": 0,
        "intervention_count": 0,
        "delegation_count": 0,
        "seen_anomalies": {},
        "anomaly_retry_ts": {},
        "anomaly_cooldown_ts": {},
        "busy": False,
        "pid": None,
        "pgid": None,
        "turn_started_ts": 0.0,
        "active_trigger": "",
        "log_file": "",
        "last_error": "",
        "pr_merged_confirmed": False,
        "release_lock_completed": False,
    }


def _read_overseer_state(orch_dir: Path, version: str, project_id: str = "") -> dict[str, Any]:
    base = _default_overseer_state(version=version, project_id=project_id)
    if not version or not VERSION_DIR_RE.match(version):
        return base
    data = safe_read_json(_overseer_dir(orch_dir, version) / "state.json")
    if isinstance(data, dict):
        base.update(data)
    if not base.get("version"):
        base["version"] = version
    if project_id and not base.get("project_id"):
        base["project_id"] = project_id
    return base


def _write_overseer_state(orch_dir: Path, version: str, st: dict[str, Any]) -> None:
    if not version or not VERSION_DIR_RE.match(version):
        return
    odir = _overseer_dir(orch_dir, version)
    odir.mkdir(parents=True, exist_ok=True)
    path = odir / "state.json"
    atomic_write_text(path, json.dumps(st, indent=2, ensure_ascii=False) + "\n")


def _append_overseer_journal(orch_dir: Path, version: str, entry: dict[str, Any]) -> None:
    if not version or not VERSION_DIR_RE.match(version):
        return
    odir = _overseer_dir(orch_dir, version)
    odir.mkdir(parents=True, exist_ok=True)
    jpath = odir / "journal.jsonl"
    rec = dict(entry)
    rec.setdefault("utc", datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    try:
        with jpath.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _read_overseer_journal(orch_dir: Path, version: str, limit: int = 30) -> list[dict[str, Any]]:
    if not version or not VERSION_DIR_RE.match(version):
        return []
    jpath = _overseer_dir(orch_dir, version) / "journal.jsonl"
    if not jpath.is_file():
        return []
    tail_lines = max(limit * 2, 60)
    max_bytes = max(limit * 8192, 262144)
    raw_tail = safe_read_tail(jpath, max_lines=tail_lines, max_bytes=max_bytes)
    if not raw_tail:
        return []
    entries: list[dict[str, Any]] = []
    for line in raw_tail.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                entries.append(obj)
        except json.JSONDecodeError:
            continue
    return entries[-limit:][::-1]


def _overseer_check_interval_sec() -> float:
    raw = os.environ.get("WORKFLOW_OVERSEER_CHECK_INTERVAL_SEC", "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return OVERSEER_PERIODIC_CHECK_SEC


def _overseer_turn_timeout_sec() -> float:
    raw = os.environ.get("WORKFLOW_OVERSEER_TURN_TIMEOUT_SEC", "").strip()
    if raw:
        try:
            return max(30.0, float(raw))
        except ValueError:
            pass
    return OVERSEER_TURN_TIMEOUT_SEC


def _check_pr_merged_status(
    project_dir: Path,
    version: str,
    pr_number: int | None = None,
    github_slug: str | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Query GitHub CLI (`gh`) via a single `--state all` call (45s TTL) to verify whether the milestone PR merged."""
    slug = (github_slug or "").strip() or (srv_attr("_parse_github_slug")(project_dir) or "")
    cache_key = (slug or str(project_dir.resolve()), f"{version}:{pr_number or ''}")
    now = time.monotonic()
    with _OVERSEER_MAPS_LOCK:
        cached = _OVERSEER_PR_MERGE_CACHE.get(cache_key)
        if cached and not force_refresh and (now - cached[0]) < _OVERSEER_PR_MERGE_TTL_EFFECTIVE_SEC:
            return dict(cached[1])

    result: dict[str, Any] = {
        "checked": False,
        "merged": False,
        "state": "UNKNOWN",
        "merged_at": "",
        "pr_number": pr_number,
        "error": "",
    }
    if not slug or not valid_github_slug(slug) or not shutil.which("gh"):
        result["error"] = "GitHub repository or `gh` CLI unavailable."
        with _OVERSEER_MAPS_LOCK:
            _OVERSEER_PR_MERGE_CACHE[cache_key] = (now, dict(result))
            _prune_bounded_map(_OVERSEER_PR_MERGE_CACHE, max_size=256)
        return result

    def _has_open_impl_pr() -> bool:
        out_open = srv_attr("run_cmd", run_cmd)(
            [
                "gh", "pr", "list",
                "--repo", slug,
                "--state", "open",
                "--head", f"{version}-impl",
                "--limit", "5",
                "--json", "number,headRefName",
            ],
            timeout=10.0,
        )
        if not out_open:
            return False
        try:
            arr_open = json.loads(out_open)
            return isinstance(arr_open, list) and any(
                isinstance(x, dict) and str(x.get("headRefName") or "") == f"{version}-impl"
                for x in arr_open
            )
        except json.JSONDecodeError:
            return False

    try:
        out_all = srv_attr("run_cmd", run_cmd)(
            [
                "gh", "pr", "list",
                "--repo", slug,
                "--state", "all",
                "--limit", "50",
                "--json", "number,state,mergedAt,headRefName",
            ],
            timeout=10.0,
        )
        if out_all:
            arr = json.loads(out_all)
            if isinstance(arr, list):
                result["checked"] = True
                has_state_field = any(isinstance(x, dict) and "state" in x for x in arr)
                impl_open = None
                impl_merged = None
                spec_merged = None
                by_num = None
                for item in arr:
                    if not isinstance(item, dict):
                        continue
                    head = str(item.get("headRefName") or "")
                    st_u = str(item.get("state") or "").upper()
                    merged_at = str(item.get("mergedAt") or "")
                    is_m = bool(st_u == "MERGED" or merged_at)
                    is_o = bool(st_u == "OPEN" or (not st_u and not is_m))
                    if pr_number and item.get("number") == pr_number and by_num is None:
                        by_num = item
                    if head == f"{version}-impl":
                        if is_m and impl_merged is None:
                            impl_merged = item
                        elif is_o and impl_open is None:
                            impl_open = item
                    elif head == f"{version}-spec":
                        if is_m and spec_merged is None:
                            spec_merged = item

                if impl_merged is not None:
                    result["merged"] = True
                    result["state"] = "MERGED"
                    result["merged_at"] = str(impl_merged.get("mergedAt") or "")
                    result["pr_number"] = impl_merged.get("number") or result["pr_number"]
                elif impl_open is not None:
                    result["merged"] = False
                    result["state"] = "OPEN"
                    result["pr_number"] = impl_open.get("number") or result["pr_number"]
                elif spec_merged is not None:
                    # Do not sleep early if an earlier -spec PR merged while the -impl PR is still OPEN.
                    # Real `gh --state all` always includes `state` + open PRs in one call; legacy mocks
                    # without `state` fall back to probing open -impl PRs.
                    open_impl = False if has_state_field else _has_open_impl_pr()
                    if open_impl:
                        result["merged"] = False
                        result["state"] = "OPEN"
                    else:
                        result["merged"] = True
                        result["state"] = "MERGED"
                        result["merged_at"] = str(spec_merged.get("mergedAt") or "")
                        result["pr_number"] = spec_merged.get("number") or result["pr_number"]
                elif by_num is not None:
                    st_u = str(by_num.get("state") or "").upper()
                    merged_at = str(by_num.get("mergedAt") or "")
                    is_m = bool(st_u == "MERGED" or merged_at)
                    result["merged"] = is_m
                    result["state"] = "MERGED" if is_m else (st_u or "OPEN")
                    result["merged_at"] = merged_at
                    result["pr_number"] = by_num.get("number") or result["pr_number"]
                else:
                    result["state"] = "OPEN"
    except Exception as exc:
        result["error"] = str(exc)

    with _OVERSEER_MAPS_LOCK:
        _OVERSEER_PR_MERGE_CACHE[cache_key] = (now, dict(result))
        _prune_bounded_map(_OVERSEER_PR_MERGE_CACHE, max_size=256)
    return result


def _is_release_lock_completed(
    state_payload: dict[str, Any] | None,
    pstate: dict[str, Any] | None = None,
) -> bool:
    if isinstance(state_payload, dict):
        for n in (state_payload.get("nodes") or []):
            if isinstance(n, dict) and n.get("id") == "RELEASE-LOCK":
                return str(n.get("status") or "").lower() in ("completed", "merged")
    if isinstance(pstate, dict):
        stages = pstate.get("stages") or {}
        rel = stages.get("RELEASE-LOCK") if isinstance(stages, dict) else None
        if isinstance(rel, dict) and str(rel.get("status") or "").lower() in ("completed", "merged"):
            return True
    return False


def _strip_quoted_markdown_blocks(text: str) -> str:
    """Remove fenced code blocks and markdown blockquotes so quoted pipeline errors don't look like transport errors."""
    out: list[str] = []
    in_fence = False
    for line in text.splitlines():
        s = line.lstrip()
        if s.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or s.startswith(">"):
            continue
        out.append(line)
    return "\n".join(out)


def _overseer_rate_limited(text: str) -> bool:
    cleaned = _strip_quoted_markdown_blocks(text)
    return bool(re.search(
        r"(?im)^\s*(?:error[: ]+)?(?:(?:HTTP(?:/\S+)?\s+|status(?: code)?[ :=]+)?429\b"
        r"|too many requests\b|rate limit exceeded\b)", cleaned,
    ))


def _parse_overseer_verdict(
    reply_text: str, exit_code: int | None = 0, *, cancelled: bool = False, error: str = "",
) -> tuple[str, str]:
    """A report is authoritative only after a successful invocation."""
    if cancelled or exit_code in (-2, -9, -15):
        return "CANCELLED", f"Overseer turn cancelled (exit {exit_code})."
    if _overseer_rate_limited(reply_text + "\n" + error):
        return "FAILED", "Overseer provider rate limited (HTTP 429)."
    if error or exit_code != 0:
        return "FAILED", error[:260] or f"Overseer exited with code {exit_code}."
    cleaned_reply = _strip_quoted_markdown_blocks(reply_text)
    if re.search(r"(?im)^\s*(?:error:|HTTP(?:/\S+)?\s+[45]\d\d\b|[45]\d\d:|error invoking overseer:)", cleaned_reply):
        return "FAILED", "Overseer transport error: " + reply_text[-220:]
    m_v = re.search(
        r"\*\*Verdict:\*\*[ \t]*`?(HEALTHY|INTERVENED|DELEGATED|ESCALATED|READY_TO_SLEEP)\b`?",
        reply_text,
        re.IGNORECASE,
    )
    if not m_v:
        return "UNPARSEABLE", "Overseer returned no recognized verdict."
    verdict = m_v.group(1).upper()
    summary = ""
    m_obs = re.search(r"\*\*Observation:\*\*\s*(.+)", reply_text)
    if m_obs:
        summary = m_obs.group(1).strip()
    if not summary:
        for line in reply_text.splitlines():
            clean = line.strip().lstrip("#-* ").strip()
            if clean and not clean.lower().startswith("overseer report"):
                summary = clean
                break
    if len(summary) > 260:
        summary = summary[:257] + "..."
    return verdict, summary


def _finish_overseer_turn(
    orch_dir: Path,
    version: str,
    st: dict[str, Any],
    rc: int | None,
    error: str = "",
    *,
    recovered_after_restart: bool = False,
) -> None:
    """Commit the turn once, under _OVERSEER_LOCK, including interrupted turns after restart."""
    text = safe_read_tail(_overseer_dir(orch_dir, version) / "current-turn.log", max_lines=500).strip()
    cancel_req = bool(st.pop("cancel_requested", False))
    if recovered_after_restart and not cancel_req and text:
        rec_verdict, rec_summary = _parse_overseer_verdict(text, 0, cancelled=False, error="")
        if rec_verdict in ("HEALTHY", "INTERVENED", "DELEGATED", "ESCALATED", "READY_TO_SLEEP"):
            verdict = rec_verdict
            summary = rec_summary
        else:
            verdict, summary = _parse_overseer_verdict(text, rc, cancelled=cancel_req, error=error)
    else:
        verdict, summary = _parse_overseer_verdict(text, rc, cancelled=cancel_req, error=error)
    now = time.time()
    utc = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    anomalies = st.pop("active_anomalies", [])
    trigger = st.get("active_trigger", "")
    model = st.pop("active_model", "")
    st.update(
        status="sleeping" if st.get("status") == "sleeping" else "awake",
        busy=False, pid=None, pgid=None, proc_start_ticks=None, active_trigger="",
        last_turn_utc=utc, last_turn_trigger=trigger, last_verdict=verdict, last_summary=summary,
        turn_count=int(st.get("turn_count") or 0) + 1,
        session_turn_count=int(st.get("session_turn_count") or 0) + 1,
        last_error="", retry_after_ts=0.0,
    )
    if verdict in ("FAILED", "CANCELLED", "UNPARSEABLE"):
        st["last_error"] = summary
        if verdict == "FAILED" and _overseer_rate_limited(text + "\n" + error):
            count = min(5, int(st.get("rate_limit_count") or 0) + 1)
            st["rate_limit_count"] = count
            delay = OVERSEER_ANOMALY_COOLDOWN_SEC * 2 ** (count - 1)
            retry = re.search(r"(?im)\bretry-after:\s*(\d{1,8})", text)
            st["retry_after_ts"] = now + max(delay, int(retry[1]) if retry else 0)
        elif anomalies:
            # Suppress only the failed inspection's incidents, never a new critical alert.
            st.setdefault("anomaly_retry_ts", {}).update({
                a["key"]: now + OVERSEER_ANOMALY_COOLDOWN_SEC for a in anomalies if a.get("key")
            })
    else:
        st.update(last_success_utc=utc, last_success_verdict=verdict, rate_limit_count=0)
        st.setdefault("seen_anomalies", {}).update({a["key"]: now for a in anomalies if a.get("key")})
        cooldowns = st.setdefault("anomaly_cooldown_ts", {})
        for a in anomalies:
            if a.get("key"):
                cd = OVERSEER_CRITICAL_COOLDOWN_SEC if a.get("severity") == "critical" else OVERSEER_WARNING_COOLDOWN_SEC
                cooldowns[a["key"]] = now + cd
        if verdict in ("INTERVENED", "DELEGATED"):
            st["intervention_count"] = int(st.get("intervention_count") or 0) + 1
        if verdict == "DELEGATED":
            st["delegation_count"] = int(st.get("delegation_count") or 0) + 1
    _write_overseer_state(orch_dir, version, st)
    _append_overseer_journal(orch_dir, version, {
        "type": "turn", "utc": utc, "trigger": trigger, "verdict": verdict, "exit_code": rc,
        "model": model, "anomalies": [a.get("summary") for a in anomalies[:5]],
        "summary": summary, "output_tail": text[-4000:],
    })


def _overseer_process_start(pid: int) -> str | None:
    """Cross-platform PID reuse guard; a Linux zombie cannot be running a turn."""
    if os.name == "posix":
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
            return "dead" if fields[0] in ("Z", "X") else fields[19]
        except (OSError, IndexError, UnicodeError):
            return None
    ticks = proc_start_ticks(pid)
    return str(ticks) if ticks is not None else None


def _overseer_claim_log(path: Path) -> Any:
    """Claim exclusive turn-log lease across POSIX (child-inheritable flock) and Windows (platform_proc.file_lock)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        # The child inherits this lease on stdout, even if the monitor exits before publishing its PID.
        fh = path.open("a", encoding="utf-8", buffering=1)
        try:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except BlockingIOError:
            fh.close()
            return None
        except Exception:
            fh.close()
            raise
    # On Windows, msvcrt byte-locks are mandatory and would block concurrent log tail readers on
    # current-turn.log itself; lock a sibling `.lock` file via cross-platform `file_lock` instead.
    lock_cm = file_lock(path.with_suffix(".lock"), blocking=False)
    try:
        lock_cm.__enter__()
    except BlockingIOError:
        return None
    try:
        fh = path.open("a", encoding="utf-8", buffering=1)
    except Exception:
        lock_cm.__exit__(None, None, None)
        raise
    return _OverseerLogLease(fh, lock_cm)


def _overseer_busy(orch_dir: Path, version: str, st: dict[str, Any]) -> bool:
    """Shared locked check for heartbeat, manual triggers, cancellation and snapshots."""
    key = _overseer_key(orch_dir, version)
    with _OVERSEER_MAPS_LOCK:
        is_active = bool((_OVERSEER_ACTIVE.get(key) or {}).get("busy"))
    if is_active:
        return True
    if not st.get("busy") and st.get("status") != "intervening":
        return False
    pid = st.get("pid")
    if isinstance(pid, int) and pid > 0 and srv_attr("pid_alive", pid_alive)(pid):
        start = srv_attr("_overseer_process_start", _overseer_process_start)(pid)
        expected = st.get("proc_start_ticks")
        if start != "dead" and (not start or not expected or start == str(expected)):
            return True
    lease = _overseer_claim_log(_overseer_dir(orch_dir, version) / "current-turn.log")
    if lease is None:
        return True
    with lease:
        _finish_overseer_turn(
            orch_dir,
            version,
            st,
            None,
            "Monitor restarted; Overseer exit status unavailable.",
            recovered_after_restart=True,
        )
    return False


def _prepare_cancel_overseer_turn(
    orch_dir: Path,
    version: str,
    st: dict[str, Any],
) -> tuple[bool, int | None, int | None, bool]:
    """Validate and stage cancellation under the per-version lock without running termination I/O under lock.

    Returns ``(can_cancel, kill_pgid, kill_pid, had_in_memory_rec)``.
    """
    if not _overseer_busy(orch_dir, version, st):
        return False, None, None, False
    key = _overseer_key(orch_dir, version)
    with _OVERSEER_MAPS_LOCK:
        rec = _OVERSEER_ACTIVE.get(key)
    pid = st.get("pid")
    pgid: int | None = pid if st.get("pgid") == pid else None
    if rec is not None:
        rec["cancel_requested"] = True
        pid = rec.get("pid")
        pgid = rec.get("pgid") if rec.get("pgid") else (pid if st.get("pgid") == pid else None)
        return True, pgid, pid if isinstance(pid, int) and pid > 0 else None, True

    # Only terminate a recovered session leader with a matching process identity.
    if not isinstance(pid, int) or pid <= 0 or st.get("pgid") != pid:
        return False, None, None, False
    if st.get("proc_start_ticks"):
        if srv_attr("_overseer_process_start", _overseer_process_start)(pid) != str(st["proc_start_ticks"]):
            return False, None, None, False
    else:
        if os.name != "posix":
            return False, None, None, False
        try:
            argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            session = st.get("session_file")
            if not session or argv[argv.index(b"--session") + 1] != os.fsencode(session):
                return False, None, None, False
        except (OSError, ValueError, IndexError):
            return False, None, None, False
    return True, pid, pid, False


def _cancel_overseer_turn(orch_dir: Path, version: str, st: dict[str, Any]) -> bool:
    can_cancel, kill_pgid, kill_pid, _ = _prepare_cancel_overseer_turn(orch_dir, version, st)
    if not can_cancel:
        return False
    if kill_pid and not _terminate_overseer_proc(kill_pgid, kill_pid):
        return False
    st["cancel_requested"] = True
    return True


def wake_overseer(
    project_id: str,
    project_dir: Path,
    orch_dir: Path,
    version: str,
    pr_number: int | None = None,
    branch: str = "",
    reason: str = "product_manager_pr_grab",
) -> dict[str, Any]:
    """Transition Overseer to AWAKE for (project, version) when PM detects/grabs a PR or owner wakes it."""
    if not version or not VERSION_DIR_RE.match(version):
        return _default_overseer_state(version=version, project_id=project_id)
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    key = _overseer_key(orch_dir, version)
    vlock = _overseer_version_lock(orch_dir, version)
    journal_entry: dict[str, Any] | None = None
    with vlock:
        st = _read_overseer_state(orch_dir, version, project_id=project_id)
        was_awake = st.get("status") in ("awake", "intervening")
        st["project_id"] = project_id or st.get("project_id") or project_dir.name
        st["version"] = version
        if pr_number:
            st["pr_number"] = int(pr_number)
        if branch:
            st["branch"] = branch
        elif not st.get("branch"):
            st["branch"] = f"{version}-spec"
        if not was_awake:
            st["status"] = "awake"
            st["woken_utc"] = now_utc
            st["woken_reason"] = reason
            st["slept_utc"] = None
            st["slept_reason"] = ""
            st["pr_merged_confirmed"] = False
            st["release_lock_completed"] = False
            st["last_error"] = ""
            st["last_heartbeat_utc"] = now_utc
            _write_overseer_state(orch_dir, version, st)
            journal_entry = {
                "type": "wake",
                "utc": now_utc,
                "reason": reason,
                "pr_number": st.get("pr_number"),
                "branch": st.get("branch"),
                "summary": f"Overseer awoken ({reason}) for {version}"
                + (f" PR #{st['pr_number']}" if st.get("pr_number") else ""),
            }
        else:
            _write_overseer_state(orch_dir, version, st)
        _bump_overseer_gen(key)
        with _OVERSEER_MAPS_LOCK:
            _OVERSEER_ARCHIVED_SKIP.pop(key, None)
            _OVERSEER_HB_MEM[key] = now_utc
            _prune_bounded_map(_OVERSEER_HB_MEM)
        st_out = dict(st)
    if journal_entry is not None:
        _append_overseer_journal(orch_dir, version, journal_entry)
    _invalidate_project_cache(project_id=project_id, orch_dir=orch_dir, project_dir=project_dir)
    return st_out


def sleep_overseer(
    orch_dir: Path,
    version: str,
    reason: str = "release_lock_completed_and_pr_merged",
    release_lock_completed: bool | None = None,
    pr_merged_confirmed: bool | None = None,
) -> dict[str, Any]:
    """Put Overseer back to SLEEP once RELEASE-LOCK finishes and PR is merged (or explicit owner sleep)."""
    if not version or not VERSION_DIR_RE.match(version):
        return _default_overseer_state(version=version)
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    key = _overseer_key(orch_dir, version)
    vlock = _overseer_version_lock(orch_dir, version)
    journal_entry: dict[str, Any] | None = None
    with vlock:
        st = _read_overseer_state(orch_dir, version)
        can_cancel, kill_pgid, kill_pid, had_rec = _prepare_cancel_overseer_turn(orch_dir, version, st)
        if can_cancel and had_rec and kill_pid is None:
            st["cancel_requested"] = True
        was_sleeping = st.get("status") == "sleeping"
        st["status"] = "sleeping"
        st["slept_utc"] = now_utc
        st["slept_reason"] = reason
        if release_lock_completed is not None:
            st["release_lock_completed"] = bool(release_lock_completed)
        if pr_merged_confirmed is not None:
            st["pr_merged_confirmed"] = bool(pr_merged_confirmed)
        _write_overseer_state(orch_dir, version, st)
        _bump_overseer_gen(key)
        with _OVERSEER_MAPS_LOCK:
            _OVERSEER_HB_MEM.pop(key, None)
            _OVERSEER_ARCHIVED_SKIP.pop(key, None)
        if not was_sleeping:
            journal_entry = {
                "type": "sleep",
                "utc": now_utc,
                "reason": reason,
                "release_lock_completed": st.get("release_lock_completed", False),
                "pr_merged_confirmed": st.get("pr_merged_confirmed", False),
                "summary": f"Overseer put to sleep ({reason}) for {version}.",
            }
        st_out = dict(st)

    # Terminate live turn process OUTSIDE per-version lock.
    if can_cancel and kill_pid:
        if _terminate_overseer_proc(kill_pgid, kill_pid):
            with vlock:
                st_now = _read_overseer_state(orch_dir, version)
                st_now["cancel_requested"] = True
                _write_overseer_state(orch_dir, version, st_now)
                st_out = dict(st_now)
    if journal_entry is not None:
        _append_overseer_journal(orch_dir, version, journal_entry)
    _invalidate_project_cache(orch_dir=orch_dir)
    return st_out


def _overseer_watchdog_incidents(
    alerts: list[str],
    nodes: list[dict[str, Any]],
    version: str,
    *,
    watchdog_status: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Watchdog lines are newest first. Ignore diagnostic continuations, transient probe blips, and superseded runs."""
    by_id = {str(n.get("id")): n for n in nodes}
    incidents: dict[str, dict[str, Any]] = {}
    resolved: set[str] = set()
    wd_updated_ts = (
        parse_iso_utc(watchdog_status.get("updated_utc"))
        if isinstance(watchdog_status, dict)
        else None
    )
    wd_crash_dialogs_empty = bool(
        isinstance(watchdog_status, dict)
        and "crash_dialogs" in watchdog_status
        and not watchdog_status.get("crash_dialogs")
    )
    for raw in alerts[:20]:
        line = str(raw).strip()
        match = re.match(r"(?:(\d{4}-\d\d-\d\dT\S+)\s+)?(?:===\s+)?([\w:-]+)", line)
        if not match:
            continue
        stamp, code = match.groups()
        code = code.upper()
        if not any(tok in code for tok in ("ALERT_PATTERN", "STALL", "CRASH", "DEAD", "KILL", "DISK_LOW",
                                          "LOW_DISK", "ACP_ENV_BLOCKER", "TIMEOUT", "STALE_GIT_LOCK")):
            continue
        fields = dict(re.findall(r"\b(ticket(?:_id)?|run(?:_id)?|log|probe|version)=([^\s]+)", line))
        if fields.get("version", version) != version:
            continue
        ticket = fields.get("ticket") or fields.get("ticket_id") or "WATCHDOG"
        node = by_id.get(ticket, {})
        if node.get("status") in ("completed", "merged") or node.get("stopped_by_user"):
            continue
        latest = (node.get("runs") or [{}])[-1]
        current = (node.get("live") or {}).get("run_id") or node.get("run_id") or latest.get("run_id")
        run = fields.get("run_id") or fields.get("run") or Path(fields.get("log", "")).stem
        if run and current and run != current:
            # A dispatch log filename omits the random suffix of its run ID.
            if not fields.get("log") or not re.fullmatch(re.escape(run) + r"-[a-f0-9]{4}", current):
                continue
            run = current
        if code == "WARN_PROBE_TIMEOUT" and fields.get("probe") == "fs_walk":
            # Supervisor / non-authoring pipeline stages do not own worktree authoring progress.
            if ticket == "ORCHESTRATOR" or node.get("kind") == "pipeline":
                continue
            live = node.get("live") or {}
            observed = parse_iso_utc(stamp) if stamp else None
            if live.get("fs_probe_ok") is True:
                if observed and (live.get("last_fs_probe_success_epoch") or 0) > observed:
                    continue
                if "fs_probe_failures" in live and int(live.get("fs_probe_failures") or 0) == 0:
                    continue
            # Require persistent consecutive failures (>=3) when watchdog reports failure counters.
            if "fs_probe_failures" in live and int(live.get("fs_probe_failures") or 0) < 3:
                continue
        if code == "WARN_PROBE_TIMEOUT" and fields.get("probe") == "win_probe":
            observed = parse_iso_utc(stamp) if stamp else None
            if isinstance(watchdog_status, dict) and watchdog_status.get("win_probe_ok") is True:
                if wd_updated_ts and observed and wd_updated_ts > observed:
                    continue
        if "CRASH_DIALOG" in code and "CLEARED" not in code and "RESOLVED" not in code and stamp:
            observed = parse_iso_utc(stamp)
            if wd_crash_dialogs_empty and wd_updated_ts and observed and wd_updated_ts > observed:
                continue
        if stamp and (parse_iso_utc(stamp) or float("inf")) < (parse_iso_utc(latest.get("dispatch_utc")) or 0):
            continue
        kind = re.sub(r"_(RESOLVED|CLEARED|RECOVERED)$", "", code).removesuffix("_DETECTED")
        if fields.get("probe"):
            kind += ":" + fields["probe"]
        key = f"watchdog_alert:{run or current or version}:{ticket}:{kind}"
        if key in incidents or key in resolved:
            continue
        if re.search(r"(?:_|\b)(RESOLVED|CLEARED|RECOVERED)\b", code) or re.search(r"\bresolved=true\b", line, re.I):
            resolved.add(key)
            continue
        critical = any(tok in code for tok in ("CRASH", "DEAD", "KILL", "LOW_DISK", "DISK_LOW", "ACP_ENV_BLOCKER", "OOM", "ENOSPC"))
        incidents[key] = {
            "key": key, "kind": "watchdog_alert", "severity": "critical" if critical else "warning",
            "stage_id": ticket, "summary": f"Watchdog alert: {line[:180]}",
        }
    return list(incidents.values())


def detect_overseer_anomalies(
    project_dir: Path,
    orch_dir: Path,
    version: str,
    state_payload: dict[str, Any],
    overseer_state: dict[str, Any],
    pr_merge_info: dict[str, Any] | None = None,
    now_ts: float | None = None,
) -> list[dict[str, Any]]:
    """Deterministic zero-token anomaly detector evaluated by the monitor heartbeat while Overseer is awake."""
    now = now_ts if now_ts is not None else time.time()
    anomalies: list[dict[str, Any]] = []
    nodes = [n for n in (state_payload.get("nodes") or []) if isinstance(n, dict)]
    o_key = str(orch_dir.resolve())
    auto_stages = (state_payload.get("automation") or {}).get("stages") or {}
    pre_exec_non_watchdog = {"PRODUCT-MANAGER", "PM-COLD-REVIEW", "SOFTWARE-ARCHITECT", "ARCHITECT-COLD-REVIEW"}
    any_exec_running = False
    orch_running = any(
        str(n.get("id") or "") == "ORCHESTRATOR" and str(n.get("status") or "").lower() == "running"
        for n in nodes
    )
    active_dir = orch_dir / "active"

    for n in nodes:
        nid = str(n.get("id") or "")
        st = str(n.get("status") or "").lower()
        runs = n.get("runs") or []
        last_run = runs[-1] if runs else {}
        run_sig = str(last_run.get("run_id") or last_run.get("completed_utc") or len(runs))

        if st == "running":
            if nid not in pre_exec_non_watchdog:
                any_exec_running = True
            live = n.get("live") if isinstance(n.get("live"), dict) else {}
            idle_sec = float(live.get("idle_sec") or 0.0)
            live_pid = live.get("pid")
            live_run_id = str(live.get("run_id") or "")
            exit_marker = safe_read_json(active_dir / f"{nid}.exit.json") if active_dir.is_dir() else None
            exited_cleanly = bool(
                (isinstance(exit_marker, dict) and exit_marker.get("exit_code") == 0 and (
                    not live_run_id or not exit_marker.get("run_id") or exit_marker.get("run_id") == live_run_id
                ))
                or (
                    last_run.get("exit_code") == 0
                    and last_run.get("completed_utc")
                    and (not live_run_id or last_run.get("run_id") == live_run_id)
                )
            )
            if isinstance(live_pid, int) and live_pid > 0 and not srv_attr("pid_alive", pid_alive)(live_pid) and not exited_cleanly:
                anomalies.append({
                    "key": f"dead_pid:{nid}:{live_pid}",
                    "kind": "dead_pid",
                    "severity": "critical",
                    "stage_id": nid,
                    "summary": f"Stage {nid} is marked running but pid={live_pid} is no longer alive.",
                })
            elif idle_sec >= OVERSEER_STALL_IDLE_SEC and nid != "ORCHESTRATOR":
                anomalies.append({
                    "key": f"stalled_stage:{nid}:{run_sig}",
                    "kind": "stalled_stage",
                    "severity": "warning",
                    "stage_id": nid,
                    "summary": f"Stage {nid} has been idle for {int(idle_sec)}s without log/FS progress.",
                })

        fail_key = (o_key, version, f"{nid}:{run_sig}")
        if st == "failed" and not n.get("stopped_by_user"):
            # When ORCHESTRATOR is actively supervising execution tickets, give it a brief
            # window to retry/split/supersede a failed ticket before waking Overseer.
            if orch_running and n.get("kind") == "ticket":
                with _OVERSEER_MAPS_LOCK:
                    fail_since = _OVERSEER_FAILED_SINCE.setdefault(fail_key, now)
                    _prune_bounded_map(_OVERSEER_FAILED_SINCE)
                if (now - fail_since) >= OVERSEER_ORCH_RETRY_GRACE_SEC:
                    anomalies.append({
                        "key": f"stage_failed:{nid}:{run_sig}",
                        "kind": "stage_failed",
                        "severity": "critical",
                        "stage_id": nid,
                        "summary": f"Stage {nid} failed (exit_reason={n.get('exit_reason') or last_run.get('exit_code') or 'error'}).",
                    })
            else:
                anomalies.append({
                    "key": f"stage_failed:{nid}:{run_sig}",
                    "kind": "stage_failed",
                    "severity": "critical",
                    "stage_id": nid,
                    "summary": f"Stage {nid} failed (exit_reason={n.get('exit_reason') or last_run.get('exit_code') or 'error'}).",
                })
        else:
            with _OVERSEER_MAPS_LOCK:
                _OVERSEER_FAILED_SINCE.pop(fail_key, None)

        if n.get("output_truncated") and st not in ("completed", "merged"):
            anomalies.append({
                "key": f"stage_truncated:{nid}:{run_sig}",
                "kind": "stage_truncated",
                "severity": "critical",
                "stage_id": nid,
                "summary": f"Stage {nid} hit output_token_limit without cleanly merging.",
            })

        ready_key = (o_key, version, nid)
        if st == "ready" and not n.get("stopped_by_user") and nid in PRIMARY_AUTO_START_STAGES and bool(auto_stages.get(nid)):
            with _OVERSEER_MAPS_LOCK:
                first_seen = _OVERSEER_READY_SINCE.setdefault(ready_key, now)
                _prune_bounded_map(_OVERSEER_READY_SINCE)
            if (now - first_seen) >= OVERSEER_HANDOFF_GRACE_SEC:
                anomalies.append({
                    "key": f"missed_handoff:{nid}",
                    "kind": "missed_handoff",
                    "severity": "warning",
                    "stage_id": nid,
                    "summary": f"Auto-start stage {nid} has been ready for {int(now - first_seen)}s without launching.",
                })
        else:
            with _OVERSEER_MAPS_LOCK:
                _OVERSEER_READY_SINCE.pop(ready_key, None)

    wd_health = state_payload.get("watchdog_health") if isinstance(state_payload.get("watchdog_health"), dict) else {}
    if any_exec_running and wd_health and wd_health.get("healthy") is False:
        wd_state = wd_health.get("state") or wd_health.get("status") or "down"
        anomalies.append({
            "key": f"watchdog_unhealthy:{wd_state}",
            "kind": "watchdog_unhealthy",
            "severity": "warning",
            "stage_id": "WATCHDOG",
            "summary": f"Watchdog unhealthy while pipeline stages are active: {wd_health.get('reason') or wd_state}.",
        })

    anomalies.extend(_overseer_watchdog_incidents(
        state_payload.get("alerts") or [],
        nodes,
        version,
        watchdog_status=state_payload.get("watchdog") if isinstance(state_payload.get("watchdog"), dict) else None,
    ))

    release_done = _is_release_lock_completed(state_payload, state_payload.get("pipeline_state"))
    if release_done and isinstance(pr_merge_info, dict) and pr_merge_info.get("checked") and not pr_merge_info.get("merged"):
        anomalies.append({
            "key": f"release_waiting_merge:{version}:{pr_merge_info.get('state') or 'OPEN'}",
            "kind": "release_waiting_merge",
            "severity": "warning",
            "stage_id": "RELEASE-LOCK",
            "summary": f"RELEASE-LOCK completed for {version}, but GitHub PR is still {pr_merge_info.get('state') or 'OPEN'} (not merged).",
        })

    return sorted(anomalies, key=lambda a: a["severity"] != "critical")


def _build_overseer_turn_prompt(
    project_id: str,
    project_dir: Path,
    orch_dir: Path,
    version: str,
    trigger: str,
    anomalies: list[dict[str, Any]],
    state_payload: dict[str, Any] | None,
    pr_merge_info: dict[str, Any] | None,
    overseer_state: dict[str, Any],
    remediator_cfg: dict[str, str],
    *,
    session_rotated_recap: list[dict[str, Any]] | None = None,
) -> str:
    nodes_summary: list[dict[str, Any]] = []
    completed_ids: list[str] = []
    merged_ids: list[str] = []
    if isinstance(state_payload, dict):
        for n in (state_payload.get("nodes") or []):
            if not isinstance(n, dict):
                continue
            st_val = str(n.get("status") or "").lower()
            exit_reason = str(n.get("exit_reason") or "")
            truncated = bool(n.get("output_truncated"))
            stopped_by_user = bool(n.get("stopped_by_user"))
            if st_val in ("completed", "merged") and not exit_reason and not truncated and not stopped_by_user:
                if st_val == "merged":
                    merged_ids.append(str(n.get("id") or ""))
                else:
                    completed_ids.append(str(n.get("id") or ""))
                continue
            item: dict[str, Any] = {
                "id": n.get("id"),
                "kind": n.get("kind"),
                "status": n.get("status"),
                "role_key": n.get("role_key"),
            }
            if truncated:
                item["output_truncated"] = True
            if exit_reason:
                item["exit_reason"] = exit_reason
            if stopped_by_user:
                item["stopped_by_user"] = True
            live = n.get("live")
            if isinstance(live, dict):
                if live.get("idle_sec") is not None:
                    item["live_idle_sec"] = live.get("idle_sec")
                if live.get("elapsed_sec") is not None:
                    item["live_elapsed_sec"] = live.get("elapsed_sec")
                if live.get("delta_worker_cpu") is not None:
                    item["delta_worker_cpu"] = live.get("delta_worker_cpu")
            nodes_summary.append(item)
    wd_health = (state_payload or {}).get("watchdog_health") or {}
    alerts = [str(a)[:240] for a in ((state_payload or {}).get("alerts") or [])[:5]]
    context_blob: dict[str, Any] = {
        "project_id": project_id,
        "project_dir": str(project_dir),
        "orch_dir": str(orch_dir),
        "version": version,
        "pr_number": overseer_state.get("pr_number"),
        "branch": overseer_state.get("branch"),
        "trigger": trigger,
        "anomalies": anomalies[:10],
        "release_lock_completed": _is_release_lock_completed(state_payload, (state_payload or {}).get("pipeline_state")),
        "pr_merge_info": pr_merge_info or {},
        "watchdog_health": wd_health,
        "recent_alerts": alerts,
        "completed_stages": {"completed": completed_ids, "merged": merged_ids},
        "active_or_pending_stages": nodes_summary,
        "prior_turns": overseer_state.get("turn_count", 0),
        "prior_interventions": overseer_state.get("intervention_count", 0),
        "prior_delegations": overseer_state.get("delegation_count", 0),
        "escalation_remediator_model": remediator_cfg,
    }
    if session_rotated_recap:
        context_blob["recent_journal_recap"] = session_rotated_recap
    context_json = json.dumps(context_blob, indent=2, ensure_ascii=False)
    # Guard against Linux MAX_ARG_STRLEN (128 KiB): write oversized context to file instead of argv.
    if len(context_json.encode("utf-8")) > 40000:
        ctx_path = _overseer_dir(orch_dir, version) / "current-context.json"
        try:
            ctx_path.parent.mkdir(parents=True, exist_ok=True)
            ctx_path.write_text(context_json + "\n", encoding="utf-8")
            compact_blob = {
                "project_id": project_id,
                "version": version,
                "trigger": trigger,
                "anomalies": anomalies[:5],
                "full_context_file": str(ctx_path),
                "note": "Full snapshot written to full_context_file to stay within CLI argument bounds.",
            }
            context_json = json.dumps(compact_blob, indent=2, ensure_ascii=False)
        except OSError:
            context_json = context_json[:36000] + "\n... (truncated)"
    return (
        f"Overseer Wake Turn — Trigger: `{trigger}` for `{project_id}` (`{version}`)\n\n"
        "You sit OUTSIDE the pipeline as a strictly control-plane observer. "
        "Inspect the snapshot below, check logs/files ONLY if needed, intervene ONLY if warranted via safe control-plane actions "
        f"(using `$WORKFLOW_MONITOR_URL` with `X-CSRF-Token: $WORKFLOW_CSRF_TOKEN` or `{BUNDLED_ORCHESTRATOR_DIR}/{{pipeline,watchdog}}.py`), "
        "and NEVER edit repository code/specs/art/git history directly. "
        "TOKEN EFFICIENCY: On routine or healthy checks, verify live state in AT MOST 1 batched bash command; never read full orchestrator source files (e.g. watchdog.py) unless diagnosing a confirmed crash. "
        "If an infra, git/merge, tooling, or stubborn remediation issue exceeds control-plane scope, spawn a DIFFERENT agent "
        f"with the higher-capable escalation model (`--provider {remediator_cfg['provider']} --model {remediator_cfg['model']} "
        f"--thinking {remediator_cfg['thinking']}`, also available in `$OVERSEER_ESCALATION_*` env vars), verify its result, "
        "and then resume the pipeline via control-plane action.\n\n"
        "```json\n"
        + context_json
        + "\n```\n\n"
        "Finish with the required `### Overseer Report` block."
    )


def trigger_overseer_turn(
    project_id: str,
    project_dir: Path,
    orch_dir: Path,
    version: str,
    trigger: str = "manual_check",
    anomalies: list[dict[str, Any]] | None = None,
    state_payload: dict[str, Any] | None = None,
    pr_merge_info: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Invoke one asynchronous Overseer inspection/intervention turn on its persistent session."""
    if not version or not VERSION_DIR_RE.match(version):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid version: {version}"}

    key = _overseer_key(orch_dir, version)
    vlock = _overseer_version_lock(orch_dir, version)
    anomalies_list = list(anomalies or [])
    ov_cfg, rem_cfg = _resolve_overseer_models(project_dir, orch_dir, version)

    # Short state transition under per-version lock; journal reads, prompt/cmd building, and Popen happen outside lock.
    with vlock:
        odir = _overseer_dir(orch_dir, version)
        odir.mkdir(parents=True, exist_ok=True)
        st = _read_overseer_state(orch_dir, version, project_id=project_id)
        if _overseer_busy(orch_dir, version, st):
            return HTTPStatus.CONFLICT, {"error": f"Overseer is already running a turn for {version}."}
        automatic = trigger.startswith("anomaly:") or trigger == "periodic_health_check"
        if automatic and st.get("status") == "sleeping":
            return HTTPStatus.CONFLICT, {"error": "Overseer is sleeping."}
        if time.time() < st["retry_after_ts"]:
            return HTTPStatus.TOO_MANY_REQUESTS, {"error": "Overseer retry deferred.", "retry_after_ts": st["retry_after_ts"]}
        if st.get("status") == "sleeping":
            now_wake = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            st["woken_utc"] = st.get("woken_utc") or now_wake
            st["woken_reason"] = st.get("woken_reason") or trigger
            st["slept_utc"] = None
            st["slept_reason"] = ""

        session_file_str = str(st.get("session_file") or "").strip()
        session_path = Path(session_file_str) if session_file_str else None
        needs_rotation = False
        if session_path and session_path.is_file():
            try:
                sess_size = session_path.stat().st_size
            except OSError:
                sess_size = 0
            if (
                sess_size >= OVERSEER_SESSION_MAX_BYTES
                or int(st.get("session_turn_count") or 0) >= OVERSEER_SESSION_MAX_TURNS
            ):
                needs_rotation = True
        is_first_turn = not session_path or not session_path.is_file() or needs_rotation
        if is_first_turn:
            ts_id = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
            session_file = odir / f"session-{ts_id}.jsonl"
            if session_path and session_file == session_path:
                session_file = odir / f"session-{ts_id}-{secrets.token_hex(2)}.jsonl"
            st["session_file"] = str(session_file)
            st["session_turn_count"] = 0
        else:
            session_file = session_path

        turn_log = odir / "current-turn.log"
        fh = _overseer_claim_log(turn_log)
        if fh is None:
            return HTTPStatus.CONFLICT, {"error": "Overseer turn log is in use."}
        started_ts = time.time()
        st.update(
            status="intervening", busy=True, pid=None, pgid=None, proc_start_ticks=None,
            active_trigger=trigger, turn_started_ts=started_ts, log_file=str(turn_log), last_error="",
            active_anomalies=anomalies_list, cancel_requested=False,
            active_model=f"{ov_cfg['provider']}/{ov_cfg['model']} ({ov_cfg['thinking']})",
        )
        try:
            fh.truncate(0)
            _write_overseer_state(orch_dir, version, st)
        except Exception:
            fh.close()
            raise
        gen = _bump_overseer_gen(key)
        active_rec: dict[str, Any] = {
            "busy": True,
            "pid": None,
            "pgid": None,
            "started_ts": started_ts,
            "log_file": str(turn_log),
            "gen": gen,
        }
        with _OVERSEER_MAPS_LOCK:
            _OVERSEER_ACTIVE[key] = active_rec
            _OVERSEER_ARCHIVED_SKIP.pop(key, None)
        st_snapshot = dict(st)

    def _finish(rc: int | None, error: str = "") -> None:
        with vlock, fh:
            with _OVERSEER_MAPS_LOCK:
                if _OVERSEER_ACTIVE.get(key) is not active_rec:
                    return
                _OVERSEER_ACTIVE.pop(key, None)
            current = _read_overseer_state(orch_dir, version)
            if current.get("turn_started_ts") != started_ts:
                return
            _finish_overseer_turn(orch_dir, version, current, rc, error)
            _bump_overseer_gen(key)
        _invalidate_project_cache(project_id=project_id, orch_dir=orch_dir, project_dir=project_dir)

    def _worker() -> None:
        rc = None
        error = ""
        try:
            # Build env, journal recap, and command completely OUTSIDE lock acquisition.
            env = srv_attr("_overseer_child_env", _overseer_child_env)(ov_cfg, rem_cfg)
            rotated_recap: list[dict[str, Any]] | None = None
            if needs_rotation:
                prior_entries = _read_overseer_journal(orch_dir, version, limit=5)
                rotated_recap = [
                    {
                        "utc": e.get("utc"),
                        "trigger": e.get("trigger"),
                        "verdict": e.get("verdict"),
                        "summary": str(e.get("summary") or "")[:200],
                    }
                    for e in reversed(prior_entries)
                    if e.get("type") == "turn"
                ]
            cmd = _overseer_command(
                project_id,
                project_dir,
                orch_dir,
                version,
                trigger,
                anomalies_list,
                state_payload,
                pr_merge_info,
                st_snapshot,
                ov_cfg,
                rem_cfg,
                session_file,
                is_first_turn,
                session_rotated_recap=rotated_recap,
            )

            # Fast pre-spawn cancellation/generation check under short per-version lock.
            with vlock:
                with _OVERSEER_MAPS_LOCK:
                    still_ours = _OVERSEER_ACTIVE.get(key) is active_rec
                if not still_ours or _get_overseer_gen(key) != gen or active_rec.get("cancel_requested"):
                    return
                current = _read_overseer_state(orch_dir, version)
                if current.get("turn_started_ts") != started_ts or current.get("cancel_requested"):
                    return

            # Spawn subprocess OUTSIDE lock so slow process launches never block snapshots or other versions.
            proc = subprocess.Popen(
                cmd,
                cwd=str(project_dir),
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                env=env,
                **_overseer_popen_kwargs(),
            )
            proc_pid = proc.pid
            proc_pgid = safe_getpgid(proc_pid) or proc_pid
            proc_start = srv_attr("_overseer_process_start", _overseer_process_start)(proc_pid)

            cancelled_during_spawn = False
            with vlock:
                with _OVERSEER_MAPS_LOCK:
                    still_ours = _OVERSEER_ACTIVE.get(key) is active_rec
                if not still_ours or _get_overseer_gen(key) != gen or active_rec.get("cancel_requested"):
                    cancelled_during_spawn = True
                else:
                    active_rec["pid"] = proc_pid
                    active_rec["pgid"] = proc_pgid
                    current = _read_overseer_state(orch_dir, version)
                    if current.get("turn_started_ts") != started_ts or current.get("cancel_requested"):
                        cancelled_during_spawn = True
                    else:
                        current.update(pid=proc_pid, pgid=proc_pgid, proc_start_ticks=proc_start)
                        try:
                            _write_overseer_state(orch_dir, version, current)
                        except OSError as exc:
                            # Still reap the child and retain the lease if PID publication fails.
                            error = str(exc)

            if cancelled_during_spawn:
                _terminate_overseer_proc(proc_pgid, proc_pid)
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
                return

            turn_timeout = _overseer_turn_timeout_sec()
            try:
                rc = proc.wait(timeout=turn_timeout)
            except TypeError:
                rc = proc.wait()
            except subprocess.TimeoutExpired:
                _terminate_overseer_proc(proc_pgid, proc_pid)
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
                rc = None
                error = f"Overseer turn timed out after {int(turn_timeout)}s."
        except Exception as exc:
            error = str(exc)
        finally:
            _finish(rc, error)

    try:
        threading.Thread(target=_worker, daemon=True).start()
    except RuntimeError as exc:
        _finish(None, str(exc))
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)}
    _invalidate_project_cache(project_id=project_id, orch_dir=orch_dir, project_dir=project_dir)
    return HTTPStatus.OK, {
        "ok": True, "started": True, "version": version, "trigger": trigger,
        "model": ov_cfg, "remediator_model": rem_cfg,
    }


def _overseer_command(
    project_id: str, project_dir: Path, orch_dir: Path, version: str, trigger: str,
    anomalies_list: list[dict[str, Any]], state_payload: dict[str, Any] | None,
    pr_merge_info: dict[str, Any] | None, st: dict[str, Any], ov_cfg: dict[str, str],
    rem_cfg: dict[str, str], session_file: Path, is_first_turn: bool,
    *, session_rotated_recap: list[dict[str, Any]] | None = None,
) -> list[str]:
    prompt_msg = _build_overseer_turn_prompt(
        project_id=project_id,
        project_dir=project_dir,
        orch_dir=orch_dir,
        version=version,
        trigger=trigger,
        anomalies=anomalies_list,
        state_payload=state_payload,
        pr_merge_info=pr_merge_info,
        overseer_state=st,
        remediator_cfg=rem_cfg,
        session_rotated_recap=session_rotated_recap,
    )

    # Always pass identical --append-system-prompt + --no-skills --no-context-files across turns so
    # sections.addendum and sections.skills never drift (fixes 0.9% KV cache hit bug on launch-XXXXXX dirs).
    instr = _load_overseer_profile_instructions(project_dir)
    spec_md = _find_overseer_spec_md(project_dir)
    parts = [f"## Role Profile Instructions (overseer)\n\n{instr}"]
    if spec_md:
        parts.append(f"Canonical role specification: `{spec_md}`.")
    append_sys_prompt = "\n\n".join(parts)

    pf = _find_overseer_profile_json(project_dir)
    use_pi_profile = bool(shutil.which("pi-profile") and pf is not None)
    if use_pi_profile:
        cmd = [
            "pi-profile",
            "overseer",
            "--",
            "-p",
            "--session",
            str(session_file),
            "--provider",
            ov_cfg["provider"],
            "--model",
            ov_cfg["model"],
            "--thinking",
            ov_cfg["thinking"],
            "--no-skills",
            "--no-context-files",
            "--no-prompt-templates",
            "--no-themes",
            "--exclude-tools",
            "openwiki_*",
            "--approve",
        ]
    else:
        pi_bin = shutil.which("pi") or "pi"
        cmd = [
            pi_bin,
            "-p",
            "--session",
            str(session_file),
            "--tools",
            "read,grep,find,ls,bash",
            "--provider",
            ov_cfg["provider"],
            "--model",
            ov_cfg["model"],
            "--thinking",
            ov_cfg["thinking"],
            "--no-skills",
            "--no-context-files",
            "--no-prompt-templates",
            "--no-themes",
            "--approve",
        ]
    if append_sys_prompt:
        cmd.extend(["--append-system-prompt", append_sys_prompt])
    cmd.extend(["--", prompt_msg])
    return cmd


def _overseer_child_env(ov_cfg: dict[str, str], rem_cfg: dict[str, str]) -> dict[str, str]:
    env = _clean_pi_child_env()
    if ov_cfg["provider"] == "antigravity":
        env["ANTIGRAVITY_ACP_DANGEROUSLY_SKIP_PERMISSIONS"] = "1"
        env["ANTIGRAVITY_ACP_AUTO_APPROVE"] = "1"
        env["ANTIGRAVITY_ACP_MODE"] = "auto"
    if srv_attr("_SERVER_BASE_URL", state._SERVER_BASE_URL):
        env["WORKFLOW_MONITOR_URL"] = srv_attr("_SERVER_BASE_URL", state._SERVER_BASE_URL)
    env["WORKFLOW_CSRF_TOKEN"] = CSRF_TOKEN
    env["OVERSEER_ESCALATION_PROVIDER"] = rem_cfg["provider"]
    env["OVERSEER_ESCALATION_MODEL"] = rem_cfg["model"]
    env["OVERSEER_ESCALATION_THINKING"] = rem_cfg["thinking"]
    return env


def stop_overseer_turn(orch_dir: Path, version: str) -> tuple[int, dict[str, Any]]:
    if not version or not VERSION_DIR_RE.match(version):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid version: {version}"}
    vlock = _overseer_version_lock(orch_dir, version)
    with vlock:
        st = _read_overseer_state(orch_dir, version)
        can_cancel, kill_pgid, kill_pid, had_rec = _prepare_cancel_overseer_turn(orch_dir, version, st)
        if not can_cancel:
            return HTTPStatus.OK, {"ok": True, "stopped": False, "version": version}
        if had_rec and kill_pid is None:
            st["cancel_requested"] = True
            _write_overseer_state(orch_dir, version, st)
            _invalidate_project_cache(orch_dir=orch_dir)
            return HTTPStatus.OK, {"ok": True, "stopped": True, "version": version}

    # Terminate live child process OUTSIDE lock.
    stopped = bool(kill_pid and _terminate_overseer_proc(kill_pgid, kill_pid))
    if stopped:
        with vlock:
            st_now = _read_overseer_state(orch_dir, version)
            st_now["cancel_requested"] = True
            _write_overseer_state(orch_dir, version, st_now)
    _invalidate_project_cache(orch_dir=orch_dir)
    return HTTPStatus.OK, {"ok": True, "stopped": stopped, "version": version}


def reset_overseer_state(orch_dir: Path, version: str) -> tuple[int, dict[str, Any]]:
    if not version or not VERSION_DIR_RE.match(version):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid version: {version}"}
    odir = _overseer_dir(orch_dir, version)
    key = _overseer_key(orch_dir, version)
    vlock = _overseer_version_lock(orch_dir, version)
    trash_dir: Path | None = None
    direct_rmtree = False
    busy = False
    can_cancel = False
    kill_pgid: int | None = None
    kill_pid: int | None = None

    with vlock:
        st = _read_overseer_state(orch_dir, version)
        busy = _overseer_busy(orch_dir, version, st)
        if busy:
            can_cancel, kill_pgid, kill_pid, had_rec = _prepare_cancel_overseer_turn(orch_dir, version, st)
            if can_cancel and had_rec and kill_pid is None:
                st["cancel_requested"] = True
                _write_overseer_state(orch_dir, version, st)
        else:
            _bump_overseer_gen(key)
            with _OVERSEER_MAPS_LOCK:
                _OVERSEER_HB_MEM.pop(key, None)
                _OVERSEER_ARCHIVED_SKIP.pop(key, None)
            if odir.is_dir():
                cand_trash = odir.parent / f".overseer-reset-{secrets.token_hex(4)}"
                try:
                    odir.rename(cand_trash)
                    trash_dir = cand_trash
                except OSError:
                    direct_rmtree = True

    if busy:
        if can_cancel and kill_pid and _terminate_overseer_proc(kill_pgid, kill_pid):
            with vlock:
                st_now = _read_overseer_state(orch_dir, version)
                st_now["cancel_requested"] = True
                _write_overseer_state(orch_dir, version, st_now)
        return HTTPStatus.CONFLICT, {"error": "Overseer turn is still active. Retry reset after it exits."}

    # Recursive deletion happens OUTSIDE lock.
    if trash_dir is not None:
        shutil.rmtree(trash_dir, ignore_errors=True)
    elif direct_rmtree and odir.is_dir():
        shutil.rmtree(odir, ignore_errors=True)
    _invalidate_project_cache(orch_dir=orch_dir)
    return HTTPStatus.OK, {"ok": True, "reset": True, "version": version}


def get_overseer_snapshot(
    project_id: str,
    project_dir: Path | None,
    orch_dir: Path | None,
    version: str,
    token_summary: dict[str, Any] | None = None,
    role_defaults: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    ov_cfg, rem_cfg = _resolve_overseer_models(project_dir, orch_dir, version, role_defaults=role_defaults)
    if not orch_dir or not version or not VERSION_DIR_RE.match(version):
        base = _default_overseer_state(version=version, project_id=project_id)
        base.update({
            "model_cfg": ov_cfg,
            "remediator_cfg": rem_cfg,
            "elapsed_sec": 0,
            "live_output": "",
            "log_rel_path": "",
            "journal": [],
            "profile_found": _find_overseer_profile_json(project_dir) is not None,
        })
        return base

    key = _overseer_key(orch_dir, version)
    vlock = _overseer_version_lock(orch_dir, version)
    with vlock:
        st = _read_overseer_state(orch_dir, version, project_id=project_id)
        with _OVERSEER_MAPS_LOCK:
            rec = _OVERSEER_ACTIVE.get(key)
            mem_hb = _OVERSEER_HB_MEM.get(key)
        busy = _overseer_busy(orch_dir, version, st)
        started_ts = float((rec or {}).get("started_ts") or st.get("turn_started_ts") or 0.0)
        log_path_str = str((rec or {}).get("log_file") or st.get("log_file") or "")

    if mem_hb and st.get("status") in ("awake", "intervening"):
        disk_hb = str(st.get("last_heartbeat_utc") or "")
        if not disk_hb or mem_hb > disk_hb:
            st["last_heartbeat_utc"] = mem_hb

    live_output = ""
    log_rel = ""
    if log_path_str:
        lp = Path(log_path_str)
        if lp.is_file():
            if busy:
                live_output = safe_read_tail(lp, max_lines=80)
            try:
                log_rel = lp.relative_to(orch_dir).as_posix()
            except ValueError:
                log_rel = ""

    st["busy"] = busy
    if busy and st["status"] != "sleeping":
        st["status"] = "intervening"
    st["model_cfg"] = ov_cfg
    st["remediator_cfg"] = rem_cfg
    st["elapsed_sec"] = int(max(0.0, time.time() - started_ts)) if (busy and started_ts > 0) else 0
    st["live_output"] = live_output
    st["log_rel_path"] = log_rel
    st["journal"] = _read_overseer_journal(orch_dir, version, limit=25)
    st["profile_found"] = _find_overseer_profile_json(project_dir) is not None
    st["session_max_turns"] = OVERSEER_SESSION_MAX_TURNS
    st["session_max_bytes"] = OVERSEER_SESSION_MAX_BYTES
    tok_data = token_summary if token_summary is not None else collect_token_telemetry(orch_dir, version)
    st["token_usage"] = (tok_data.get("by_source") or {}).get("overseer") or _empty_token_bucket()
    return st


def tick_overseer_watchers(
    config: MonitorConfig,
    now_ts: float | None = None,
    *,
    spawn_turns: bool = True,
) -> list[dict[str, Any]]:
    """Run one deterministic Option-A Overseer heartbeat pass across monitored projects."""
    now = now_ts if now_ts is not None else time.time()
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    events: list[dict[str, Any]] = []
    all_projects = config.get_projects()

    for proj in all_projects:
        if not proj.get("local_cloned") or not proj.get("path"):
            continue
        p_dir = Path(proj["path"])
        o_dir = Path(proj["orch_dir"]) if proj.get("orch_dir") else srv_attr("resolve_orch_dir")(p_dir, config.explicit_orch_rel)
        if not o_dir.is_dir():
            continue
        gh_slug = (proj.get("github_slug") or "").strip() or srv_attr("_parse_github_slug")(p_dir)

        for ver_dir in sorted(o_dir.iterdir()):
            if not ver_dir.is_dir() or ver_dir.name == "active" or not VERSION_DIR_RE.match(ver_dir.name):
                continue
            version = ver_dir.name
            key = _overseer_key(o_dir, version)
            pstate_path = ver_dir / "pipeline-state.json"
            ov_state_path = _overseer_dir(o_dir, version) / "state.json"
            pstate_sig = _stat_sig(pstate_path)
            ov_sig = _stat_sig(ov_state_path)
            combined_sig = (pstate_sig[0], pstate_sig[1], ov_sig[0], ov_sig[1])

            # Fast-path: skip archived sleeping versions whose pipeline-state.json and overseer state.json haven't changed.
            with _OVERSEER_MAPS_LOCK:
                if _OVERSEER_ARCHIVED_SKIP.get(key) == combined_sig:
                    continue

            pstate = safe_read_json(pstate_path)
            pstate_dict = pstate if isinstance(pstate, dict) else {}
            vlock = _overseer_version_lock(o_dir, version)

            # Read overseer/state.json ONCE per tick.
            with vlock:
                ov_st = _read_overseer_state(o_dir, version, project_id=str(proj["id"]))
                gen_at_read = _get_overseer_gen(key)

            # 1. Auto-wake if Product Manager grabbed/started a PR (or --skip-pm pipeline is active)
            # and Overseer hasn't woken yet; avoid waking archived historical milestones.
            stages_dict = pstate_dict.get("stages") if isinstance(pstate_dict.get("stages"), dict) else {}
            pm_st = stages_dict.get("PRODUCT-MANAGER")
            pm_status = str(pm_st.get("status") or "").lower() if isinstance(pm_st, dict) else ""
            sa_status = str((stages_dict.get("SOFTWARE-ARCHITECT") or {}).get("status") or "").lower()
            orch_status = str((stages_dict.get("ORCHESTRATOR") or {}).get("status") or "").lower()
            rel_status = str((stages_dict.get("RELEASE-LOCK") or {}).get("status") or "").lower()
            p_updated_ts = parse_iso_utc(pstate_dict.get("updated_utc"))
            is_archived_old = bool(
                str(pstate_dict.get("status") or "").lower() in ("completed", "stopped")
                and rel_status in ("completed", "merged")
                and p_updated_ts is not None
                and (now - p_updated_ts) > 86400.0
            )
            pm_grabbed = pm_status in ("running", "completed") or (
                pm_status == "skipped" and (sa_status == "running" or orch_status == "running")
            )
            if (
                pm_grabbed
                and not is_archived_old
                and ov_st.get("status") == "sleeping"
                and not ov_st.get("woken_utc")
                and not ov_st.get("slept_reason")
            ):
                pr_raw = pstate_dict.get("pr_number")
                pr_int = int(pr_raw) if isinstance(pr_raw, int) or (isinstance(pr_raw, str) and pr_raw.isdigit()) else None
                ov_st = wake_overseer(
                    project_id=str(proj["id"]),
                    project_dir=p_dir,
                    orch_dir=o_dir,
                    version=version,
                    pr_number=pr_int,
                    branch=str(pstate_dict.get("branch") or f"{version}-spec"),
                    reason="product_manager_pr_grab" if pm_status != "skipped" else "pipeline_skip_pm_start",
                )
                gen_at_read = _get_overseer_gen(key)
                events.append({"event": "wake", "project": proj["id"], "version": version, "pr_number": pr_int})

            if ov_st.get("status") not in ("awake", "intervening"):
                if ov_st.get("status") == "sleeping" and ov_st.get("slept_reason"):
                    with _OVERSEER_MAPS_LOCK:
                        _OVERSEER_ARCHIVED_SKIP[key] = combined_sig
                        _OVERSEER_ARCHIVED_SKIP.move_to_end(key)
                        _prune_bounded_map(_OVERSEER_ARCHIVED_SKIP)
                continue

            # 2. Evaluate pipeline state + sleep gate (RELEASE-LOCK completed AND GitHub PR merged)
            try:
                st_payload = srv_attr("collect_state")(
                    project_dir=p_dir,
                    project_id=str(proj["id"]),
                    projects_list=all_projects,
                    requested_version=version,
                    explicit_orch_rel=config.explicit_orch_rel,
                    github_slug=gh_slug or None,
                    local_cloned=True,
                    project_name_override=proj.get("name"),
                    github_url=str(proj.get("github_url") or ""),
                )
            except Exception:
                continue

            release_done = _is_release_lock_completed(st_payload, pstate_dict)
            pr_num = ov_st.get("pr_number") or pstate_dict.get("pr_number")
            pr_int_val: int | None = None
            if pr_num not in (None, ""):
                try:
                    pr_int_val = int(pr_num)
                except (TypeError, ValueError):
                    pr_int_val = None

            pr_merge_info: dict[str, Any] = {"checked": False, "merged": False, "state": "UNKNOWN", "pr_number": pr_int_val}
            if release_done:
                pr_merge_info = srv_attr("_check_pr_merged_status", _check_pr_merged_status)(
                    p_dir,
                    version,
                    pr_number=pr_int_val,
                    github_slug=gh_slug,
                    force_refresh=False,
                )

            # Keep last_heartbeat_utc in memory; only write state.json when meaningful state changed.
            with _OVERSEER_MAPS_LOCK:
                _OVERSEER_HB_MEM[key] = now_utc
                _OVERSEER_HB_MEM.move_to_end(key)
                _prune_bounded_map(_OVERSEER_HB_MEM)

            # Strict sleep condition: ONLY when RELEASE-LOCK is finished AND PR is merged
            if release_done and pr_merge_info.get("merged"):
                sleep_overseer(
                    o_dir,
                    version,
                    reason="release_lock_completed_and_pr_merged",
                    release_lock_completed=True,
                    pr_merged_confirmed=True,
                )
                events.append({
                    "event": "sleep",
                    "project": proj["id"],
                    "version": version,
                    "pr_number": pr_merge_info.get("pr_number") or pr_int_val,
                })
                continue

            # Persist meaningful release/PR field transitions (if any) and check busy/retry gate under short lock.
            with vlock:
                if _get_overseer_gen(key) != gen_at_read:
                    ov_st = _read_overseer_state(o_dir, version, project_id=str(proj["id"]))
                    gen_at_read = _get_overseer_gen(key)
                if ov_st.get("status") == "sleeping":
                    continue
                state_changed = (
                    bool(ov_st.get("release_lock_completed")) != bool(release_done)
                    or bool(ov_st.get("pr_merged_confirmed")) != bool(pr_merge_info.get("merged"))
                    or (bool(pr_int_val) and not ov_st.get("pr_number"))
                )
                if state_changed:
                    ov_st["last_heartbeat_utc"] = now_utc
                    ov_st["release_lock_completed"] = release_done
                    ov_st["pr_merged_confirmed"] = bool(pr_merge_info.get("merged"))
                    if pr_int_val and not ov_st.get("pr_number"):
                        ov_st["pr_number"] = pr_int_val
                    _write_overseer_state(o_dir, version, ov_st)
                if _overseer_busy(o_dir, version, ov_st):
                    continue
                if now < ov_st["retry_after_ts"]:
                    continue
                ov_snap = dict(ov_st)

            # 3. Run anomaly detection (including active/*.exit.json disk scans) OUTSIDE lock.
            anomalies = detect_overseer_anomalies(
                p_dir, o_dir, version, st_payload, ov_snap, pr_merge_info, now,
            )

            # Reconcile acknowledgements & cooldowns under short per-version lock (reusing ov_st when unchanged).
            with vlock:
                if _get_overseer_gen(key) != gen_at_read:
                    ov_st = _read_overseer_state(o_dir, version, project_id=str(proj["id"]))
                if ov_st["status"] == "sleeping" or _overseer_busy(o_dir, version, ov_st):
                    continue
                if now < ov_st["retry_after_ts"]:
                    continue
                seen = ov_st.get("seen_anomalies") or {}
                retry = ov_st.get("anomaly_retry_ts") or {}
                cooldowns = ov_st.get("anomaly_cooldown_ts") or {}
                active_cooldowns = {k: v for k, v in cooldowns.items() if isinstance(v, (int, float)) and v > now}
                deferred = {a["key"]: retry[a["key"]] for a in anomalies if retry.get(a["key"], 0) > now}
                fresh = [
                    a for a in anomalies
                    if a["key"] not in seen
                    and a["key"] not in deferred
                    and a["key"] not in active_cooldowns
                ]
                retained = {a["key"]: seen[a["key"]] for a in anomalies if a["key"] in seen}
                if not spawn_turns:  # Simulated heartbeat: no worker will commit the acknowledgement.
                    retained.update({a["key"]: now for a in fresh})
                    for a in fresh:
                        if a.get("key"):
                            cd = OVERSEER_CRITICAL_COOLDOWN_SEC if a.get("severity") == "critical" else OVERSEER_WARNING_COOLDOWN_SEC
                            active_cooldowns[a["key"]] = now + cd
                if retained != seen or retry != deferred or active_cooldowns != cooldowns:
                    ov_st["anomaly_retry_ts"] = deferred
                    ov_st["seen_anomalies"] = retained
                    ov_st["anomaly_cooldown_ts"] = active_cooldowns
                    _write_overseer_state(o_dir, version, ov_st)
                last_turn_utc = ov_st.get("last_turn_utc")
                woken_utc = ov_st.get("woken_utc")

            event = {"project": proj["id"], "version": version}
            if fresh:
                event.update(event="anomaly_turn", trigger=f"anomaly:{fresh[0]['kind']}", anomalies=fresh)
            else:
                interval = _overseer_check_interval_sec()
                ref_ts = parse_iso_utc(last_turn_utc) or parse_iso_utc(woken_utc)
                if interval <= 0 or not ref_ts or now - ref_ts < interval:
                    continue
                event.update(event="periodic_turn", trigger="periodic_health_check")
            if spawn_turns:
                code, _ = srv_attr("trigger_overseer_turn", trigger_overseer_turn)(
                    project_id=str(proj["id"]), project_dir=p_dir, orch_dir=o_dir, version=version,
                    trigger=event["trigger"], anomalies=fresh, state_payload=st_payload, pr_merge_info=pr_merge_info,
                )
                if code != HTTPStatus.OK:
                    continue
            events.append(event)
    return events


