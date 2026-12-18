"""Business logic for standalone Optimization & Audit pipeline runs (PROC-006)."""

from __future__ import annotations

import datetime
import os
import shutil
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any

from orchestrator import agent_runtime
from server import state
from server.services.models_service import get_role_defaults
from server.state import (
    AUDIT_RUN_TIMEOUT_SEC,
    AUDIT_STATE_CACHE_TTL_SEC,
    FALLBACK_ROLE_DEFAULTS,
    VALID_THINKING_LEVELS,
    _AUDIT_ACTIVE,
    _AUDIT_LOCK,
    _clean_pi_child_env,
    _invalidate_project_cache,
    _project_role_available,
    _snapshot_future,
    agent_registry,
    get_project_profile,
    is_path_within,
    pid_alive,
    run_cmd,
    safe_getpgid,
    safe_read_json,
    safe_read_tail,
    srv_attr,
    terminate_process_tree,
    valid_cli_value,
)

_VALID_AUDIT_KINDS: frozenset[str] = frozenset({"perf-profile", "perf-audit", "art-audit"})
_PERF_DIR_MAX_DEPTH = 3


def _find_latest_profile_summary(perf_dir: Path, max_depth: int = _PERF_DIR_MAX_DEPTH) -> Path | None:
    """Bounded os.scandir() walk (<=max_depth levels) returning the newest profile-summary.json."""
    best_path: Path | None = None
    best_mtime = -1.0
    stack: list[tuple[Path, int]] = [(perf_dir, 0)]
    while stack:
        cur_dir, depth = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    name = entry.name
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if depth < max_depth and not name.startswith("."):
                                stack.append((Path(entry.path), depth + 1))
                        elif name == "profile-summary.json" and entry.is_file(follow_symlinks=False):
                            mtime = entry.stat(follow_symlinks=False).st_mtime
                            if mtime > best_mtime:
                                best_mtime = mtime
                                best_path = Path(entry.path)
                    except OSError:
                        continue
        except OSError:
            continue
    return best_path


def _collect_audit_fs_metadata(project_dir: Path, orch_dir: Path | None) -> dict[str, Any]:
    """Cached filesystem/git probe for audit pipeline metadata (avoids per-poll git & rglob overhead)."""
    prof = get_project_profile(project_dir)
    perf_rel = str((prof.get("build") or {}).get("perf_profile_script") or "tools/perf/run_perf_profile.py").strip()
    has_perf_auditor = _project_role_available(project_dir, "code-reviewer") or _project_role_available(project_dir, "performance-auditor")
    has_art_auditor = _project_role_available(project_dir, "art-reviewer") or _project_role_available(project_dir, "art-auditor")
    perf_script = (project_dir / perf_rel) if perf_rel else None
    has_perf_harness = bool(
        perf_script is not None
        and is_path_within(perf_script, project_dir)
        and perf_script.is_file()
    )

    # Check if perf-audit pipeline exists on a sibling branch when not yet merged into active branch
    perf_branch_hint = ""
    is_git_fn = srv_attr("is_git_repo", lambda p: (p / ".git").exists())
    if not (has_perf_auditor and has_perf_harness) and is_git_fn(project_dir):
        br_out = srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "branch", "--list", "*perf-audit*"])
        if br_out.strip():
            perf_branch_hint = br_out.strip().splitlines()[0].lstrip("*+ ").strip()

    reports: list[dict[str, Any]] = []
    docs_dir = project_dir / "docs"
    if docs_dir.is_dir():
        by_kind: dict[str, list[tuple[float, str, int]]] = {"perf": [], "art": []}
        try:
            with os.scandir(docs_dir) as it:
                for entry in it:
                    name = entry.name
                    if not name.endswith(".md"):
                        continue
                    if name.startswith("perf_audit_findings_"):
                        kind = "perf"
                    elif name.startswith("art_audit_findings_"):
                        kind = "art"
                    else:
                        continue
                    try:
                        if not entry.is_file():
                            continue
                        st = entry.stat()
                        by_kind[kind].append((st.st_mtime, name, st.st_size))
                    except OSError:
                        continue
        except OSError:
            pass
        for kind in ("perf", "art"):
            by_kind[kind].sort(key=lambda x: x[0], reverse=True)
            for mtime, name, size_b in by_kind[kind][:8]:
                reports.append({
                    "name": name,
                    "rel_path": f"docs/{name}",
                    "kind": kind,
                    "size_kb": round(size_b / 1024.0, 1),
                    "mtime_utc": datetime.datetime.fromtimestamp(mtime, tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                })

    latest_profile: dict[str, Any] | None = None
    perf_dir = project_dir / "Saved" / "Perf"
    if perf_dir.is_dir():
        cand = _find_latest_profile_summary(perf_dir, max_depth=_PERF_DIR_MAX_DEPTH)
        if cand is not None:
            parsed = safe_read_json(cand)
            if isinstance(parsed, dict):
                latest_profile = {
                    "version": parsed.get("version", ""),
                    "git_sha": str(parsed.get("git_sha", ""))[:10],
                    "timestamp_utc": parsed.get("timestamp_utc", ""),
                    "telemetry": parsed.get("telemetry") or {},
                    "tech_debt": parsed.get("tech_debt") or {},
                }

    recent_runs: list[dict[str, Any]] = []
    audits_log_dir = (orch_dir / "audits") if orch_dir else (project_dir / "Saved" / "Logs" / "orchestrator" / "audits")
    if audits_log_dir.is_dir():
        log_entries: list[tuple[float, str, Path]] = []
        try:
            with os.scandir(audits_log_dir) as it:
                for entry in it:
                    if not entry.name.endswith(".log"):
                        continue
                    try:
                        if not entry.is_file():
                            continue
                        st = entry.stat()
                        log_entries.append((st.st_mtime, entry.name, Path(entry.path)))
                    except OSError:
                        continue
        except OSError:
            pass
        log_entries.sort(key=lambda x: x[0], reverse=True)
        for mtime, name, lpath in log_entries[:8]:
            tail_raw = safe_read_tail(lpath, max_lines=20, max_bytes=2048)
            tail = tail_raw[-600:].strip()
            status = "completed" if "AUDIT RUN EXIT code=0" in tail else ("failed" if "AUDIT RUN EXIT code=" in tail else "running")
            recent_runs.append({
                "name": name,
                "status": status,
                "mtime_utc": datetime.datetime.fromtimestamp(mtime, tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                "tail": tail.splitlines()[-1] if tail else "",
            })

    return {
        "has_perf_auditor": has_perf_auditor,
        "has_art_auditor": has_art_auditor,
        "has_perf_harness": has_perf_harness,
        "perf_branch_hint": perf_branch_hint,
        "reports": reports,
        "latest_profile": latest_profile,
        "recent_runs": recent_runs,
    }


def collect_audit_pipeline_state(
    project_dir: Path,
    orch_dir: Path | None,
    nodes: list[dict[str, Any]],
) -> dict[str, Any]:
    """Collect state for the separate Optimization & Audit pipeline (PROC-006)."""
    p_res = project_dir.resolve()
    o_res = orch_dir.resolve() if orch_dir else None
    snap_fn = srv_attr("_snapshot_future", _snapshot_future)
    fs_meta = snap_fn(
        ("audit-state", p_res, o_res),
        lambda: _collect_audit_fs_metadata(project_dir, orch_dir),
        AUDIT_STATE_CACHE_TTL_SEC,
    ).result()

    medium_debt: list[dict[str, Any]] = []
    total_med = 0
    for n in nodes:
        sd = n.get("stage_details") or {}
        ad = n.get("architect_details") or {}
        gates = list(sd.get("gates") or []) + list(ad.get("gates") or [])
        for g in gates:
            f = g.get("findings") or {}
            med = int(f.get("medium", 0) or 0)
            low = int(f.get("low", 0) or 0)
            if med > 0 or low > 0:
                total_med += med
                medium_debt.append({
                    "ticket_id": n.get("id", ""),
                    "gate_key": g.get("key", ""),
                    "gate_name": g.get("name", ""),
                    "decision": g.get("decision", ""),
                    "medium": med,
                    "low": low,
                })
    medium_debt.sort(key=lambda x: (-x["medium"], x["ticket_id"], x["gate_key"]))

    return {
        **fs_meta,
        "medium_debt": medium_debt,
        "total_medium_debt": total_med,
    }


def _build_audit_agent_cmd(
    role_name: str,
    project_dir: Path,
    rendered_dir: Path,
    rcfg: dict[str, str],
    prompt_text: str,
) -> tuple[list[str] | None, str, str, str]:
    """Build native (`agy` / `codex`) command and hydrated prompt for a read-only audit agent role."""
    eff_provider = str(rcfg.get("provider") or "antigravity").strip()
    eff_model = str(rcfg.get("model") or "gemini-4-neon").strip()
    eff_thinking = str(rcfg.get("thinking") or "high").strip().lower()
    if not valid_cli_value(eff_provider):
        return None, eff_provider, f"Invalid provider '{eff_provider}'.", ""
    if not valid_cli_value(eff_model):
        return None, eff_provider, f"Invalid model '{eff_model}'.", ""
    if eff_thinking not in VALID_THINKING_LEVELS:
        return None, eff_provider, f"Invalid thinking level '{eff_thinking}'.", ""

    resolved_rt = agent_runtime.normalize_runtime(eff_provider)
    if not agent_runtime.runtime_available(eff_provider):
        return None, eff_provider, f"Native CLI `{resolved_rt}` for provider '{eff_provider}' was not found in PATH.", ""

    active_agents_dir = srv_attr("_ACTIVE_AGENTS_DIR", state._ACTIVE_AGENTS_DIR)
    active_scan_roots = srv_attr("_ACTIVE_SCAN_ROOTS", state._ACTIVE_SCAN_ROOTS)
    rendered_doc = agent_registry.write_rendered_role_profile(
        role_name,
        project_dir,
        rendered_dir,
        agents_dir=active_agents_dir,
        scan_roots=active_scan_roots or None,
    )
    doc_ref = str(rendered_doc) if rendered_doc else f"agents/{role_name}.md"
    final_prompt = prompt_text.format(doc_ref=doc_ref)

    rendered_instr = (
        agent_runtime.hydrate_role_profile(
            role_name,
            project_dir,
            agents_dir=active_agents_dir,
            scan_roots=active_scan_roots or None,
        ).get("rendered")
        or ""
    ).strip()
    full_prompt = (
        f"{agent_runtime.format_dynamic_profile_block(role_name, rendered_instr)}\n\n---\n\n{final_prompt}"
        if rendered_instr
        else final_prompt
    )
    _, cmd = agent_runtime.build_headless_command(
        provider=eff_provider,
        model=eff_model,
        thinking=eff_thinking,
        read_only=True,
        cwd=project_dir,
        output_format="text",
        use_resolved_binary=True,
    )
    return cmd, eff_provider, "", full_prompt


def start_audit_run(project_dir: Path, orch_dir: Path | None, kind: str) -> tuple[HTTPStatus, dict[str, Any]]:
    """Launch a standalone Optimization / Audit pipeline run detached from feature milestones (PROC-006)."""
    if kind not in _VALID_AUDIT_KINDS:
        return HTTPStatus.BAD_REQUEST, {"error": f"Unknown audit kind: {kind}"}
    audit_key = (str(project_dir.resolve()), kind)
    pid_alive_fn = srv_attr("pid_alive", pid_alive)
    with _AUDIT_LOCK:
        active = _AUDIT_ACTIVE.get(audit_key)
        if active:
            apid = active.get("pid")
            if isinstance(apid, int) and apid > 0 and pid_alive_fn(apid):
                return HTTPStatus.CONFLICT, {"error": f"Audit run '{kind}' is already active (pid {apid})."}
            _AUDIT_ACTIVE.pop(audit_key, None)

    audits_dir = (orch_dir / "audits") if orch_dir else (project_dir / "Saved" / "Logs" / "orchestrator" / "audits")
    audits_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
    log_path = audits_dir / f"{kind}-{ts}.log"

    role_defaults = get_role_defaults(project_dir)
    prof = get_project_profile(project_dir)
    rendered_dir = (orch_dir or (project_dir / "Saved" / "Logs" / "orchestrator")) / "rendered-agents"
    eff_provider = ""
    audit_prompt_text = ""

    if kind == "perf-profile":
        perf_rel = str((prof.get("build") or {}).get("perf_profile_script") or "tools/perf/run_perf_profile.py").strip()
        script = (project_dir / perf_rel).resolve() if perf_rel else None
        if script is None or not is_path_within(script, project_dir) or not script.is_file():
            return HTTPStatus.BAD_REQUEST, {"error": f"{perf_rel} not found or outside project directory."}
        venv_py_posix = project_dir / ".venv" / "bin" / "python"
        venv_py_win = project_dir / ".venv" / "Scripts" / "python.exe"
        if venv_py_posix.is_file():
            py = str(venv_py_posix)
        elif venv_py_win.is_file():
            py = str(venv_py_win)
        else:
            py = sys.executable
        cmd = [py, str(script), "--markdown"]
    elif kind == "perf-audit":
        if not (_project_role_available(project_dir, "code-reviewer") or _project_role_available(project_dir, "performance-auditor")):
            return HTTPStatus.BAD_REQUEST, {"error": "code-reviewer profile not enabled or available for this project."}
        rcfg = role_defaults.get("code-reviewer") or role_defaults.get("performance-auditor") or FALLBACK_ROLE_DEFAULTS["code-reviewer"]
        built_cmd, eff_provider, err, audit_prompt_text = _build_audit_agent_cmd(
            "code-reviewer",
            project_dir,
            rendered_dir,
            rcfg,
            "Run read-only performance & MEDIUM tech-debt audit per {doc_ref} and report findings for docs/perf_audit_findings_vX.Y.Z.md.",
        )
        if built_cmd is None:
            return HTTPStatus.BAD_REQUEST, {"error": err}
        cmd = built_cmd
    else:
        if not (_project_role_available(project_dir, "art-reviewer") or _project_role_available(project_dir, "art-auditor")):
            return HTTPStatus.BAD_REQUEST, {"error": "art-reviewer profile not enabled or available for this project."}
        rcfg = role_defaults.get("art-reviewer") or role_defaults.get("art-auditor") or FALLBACK_ROLE_DEFAULTS["art-reviewer"]
        built_cmd, eff_provider, err, audit_prompt_text = _build_audit_agent_cmd(
            "art-reviewer",
            project_dir,
            rendered_dir,
            rcfg,
            "Run read-only art & rendering pipeline audit per {doc_ref} and report findings for docs/art_audit_findings_vX.Y.Z.md.",
        )
        if built_cmd is None:
            return HTTPStatus.BAD_REQUEST, {"error": err}
        cmd = built_cmd

    env = agent_runtime.build_runtime_env(agent_runtime.normalize_runtime(eff_provider) if eff_provider else None, read_only=True)

    try:
        prompt_fh = None
        if audit_prompt_text:
            audit_prompt_path = audits_dir / f"{kind}-{ts}.prompt.md"
            audit_prompt_path.write_text(audit_prompt_text, encoding="utf-8")
            resolved_rt = agent_runtime.normalize_runtime(eff_provider) if eff_provider else ""
            formatted_prompt = agent_runtime.format_stdin_prompt(resolved_rt, audit_prompt_text)
            if formatted_prompt != audit_prompt_text:
                stdin_path = audits_dir / f"{kind}-{ts}.stdin.jsonl"
                stdin_path.write_text(formatted_prompt, encoding="utf-8")
                prompt_fh = stdin_path.open("r", encoding="utf-8")
            else:
                prompt_fh = audit_prompt_path.open("r", encoding="utf-8")
        try:
            with log_path.open("w", encoding="utf-8", buffering=1) as lf:
                lf.write(f"=== AUDIT RUN START kind={kind} utc={ts}Z ===\n")
                lf.flush()
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(project_dir),
                    stdin=prompt_fh if prompt_fh is not None else subprocess.DEVNULL,
                    stdout=lf,
                    stderr=subprocess.STDOUT,
                    env=env,
                    start_new_session=True,
                )
        finally:
            if prompt_fh is not None:
                prompt_fh.close()
    except OSError as exc:
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to start audit run '{kind}': {exc}"}

    pgid = safe_getpgid(proc.pid)
    rec: dict[str, Any] = {
        "pid": proc.pid,
        "pgid": pgid,
        "started_ts": time.time(),
        "log": log_path.name,
        "stopped": False,
    }
    with _AUDIT_LOCK:
        _AUDIT_ACTIVE[audit_key] = rec
    _invalidate_project_cache(project_dir=project_dir, orch_dir=orch_dir)

    def _reap_audit() -> None:
        rc = -1
        reason = ""
        try:
            rc = proc.wait(timeout=AUDIT_RUN_TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            terminate_process_tree(proc.pid, pgid)
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            rc = -15
            reason = " reason=timeout"
        except Exception:
            pass
        finally:
            if rec.get("stopped") and not reason:
                reason = " reason=stopped"
            try:
                with log_path.open("a", encoding="utf-8") as lf_end:
                    done_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    lf_end.write(f"\n=== AUDIT RUN EXIT code={rc}{reason} utc={done_utc} ===\n")
            except OSError:
                pass
            with _AUDIT_LOCK:
                if (_AUDIT_ACTIVE.get(audit_key) or {}).get("pid") == proc.pid:
                    _AUDIT_ACTIVE.pop(audit_key, None)
            _invalidate_project_cache(project_dir=project_dir, orch_dir=orch_dir)

    threading.Thread(target=_reap_audit, daemon=True).start()
    return HTTPStatus.OK, {"ok": True, "kind": kind, "pid": proc.pid, "log": log_path.name}


def stop_audit_run(
    project_dir: Path,
    orch_dir: Path | None = None,
    kind: str = "",
) -> tuple[HTTPStatus, dict[str, Any]]:
    """Stop active standalone audit run(s) for `project_dir` using cross-platform process-tree termination."""
    clean_kind = str(kind or "").strip().lower()
    if clean_kind and clean_kind not in _VALID_AUDIT_KINDS:
        return HTTPStatus.BAD_REQUEST, {"error": f"Unknown audit kind: {clean_kind}"}

    proj_norm = os.path.normcase(str(project_dir.resolve()))
    to_stop: list[tuple[tuple[str, str], dict[str, Any]]] = []
    with _AUDIT_LOCK:
        for k, rec in list(_AUDIT_ACTIVE.items()):
            if os.path.normcase(str(k[0])) == proj_norm and (not clean_kind or k[1] == clean_kind):
                rec["stopped"] = True
                to_stop.append((k, rec))
                _AUDIT_ACTIVE.pop(k, None)

    if not to_stop:
        return HTTPStatus.OK, {
            "ok": True,
            "stopped": False,
            "kind": clean_kind or "all",
            "stopped_kinds": [],
        }

    stopped_kinds: list[str] = []
    for k, rec in to_stop:
        pid = rec.get("pid")
        pgid = rec.get("pgid")
        if isinstance(pid, int) and pid > 0:
            terminate_process_tree(pid, pgid if isinstance(pgid, int) else None)
        stopped_kinds.append(k[1])

    _invalidate_project_cache(project_dir=project_dir, orch_dir=orch_dir)
    return HTTPStatus.OK, {
        "ok": True,
        "stopped": True,
        "kind": clean_kind or (stopped_kinds[0] if len(stopped_kinds) == 1 else "all"),
        "stopped_kinds": stopped_kinds,
    }
