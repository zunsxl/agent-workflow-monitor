"""Business logic for standalone Optimization & Audit pipeline runs (PROC-006)."""

from __future__ import annotations

import datetime
import shlex
import shutil
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any

from server import state
from server.services.models_service import get_role_defaults
from server.state import (
    AUDIT_RUN_TIMEOUT_SEC,
    AUDIT_STATE_CACHE_TTL_SEC,
    FALLBACK_ROLE_DEFAULTS,
    _AUDIT_ACTIVE,
    _AUDIT_LOCK,
    _clean_pi_child_env,
    _invalidate_project_cache,
    _project_role_available,
    _snapshot_future,
    agent_registry,
    get_project_profile,
    pid_alive,
    run_cmd,
    safe_read_json,
    srv_attr,
)


def _collect_audit_fs_metadata(project_dir: Path, orch_dir: Path | None) -> dict[str, Any]:
    """Cached filesystem/git probe for audit pipeline metadata (avoids per-poll git & rglob overhead)."""
    prof = get_project_profile(project_dir)
    perf_rel = str((prof.get("build") or {}).get("perf_profile_script") or "tools/perf/run_perf_profile.py").strip()
    has_perf_auditor = _project_role_available(project_dir, "performance-auditor")
    has_art_auditor = _project_role_available(project_dir, "art-auditor")
    has_perf_harness = bool(perf_rel and (project_dir / perf_rel).is_file())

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
        for kind, pat in (("perf", "perf_audit_findings_*.md"), ("art", "art_audit_findings_*.md")):
            for fp in sorted(docs_dir.glob(pat), key=lambda p: p.stat().st_mtime, reverse=True)[:8]:
                try:
                    st = fp.stat()
                    reports.append({
                        "name": fp.name,
                        "rel_path": f"docs/{fp.name}",
                        "kind": kind,
                        "size_kb": round(st.st_size / 1024.0, 1),
                        "mtime_utc": datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                    })
                except OSError:
                    continue

    latest_profile: dict[str, Any] | None = None
    perf_dir = project_dir / "Saved" / "Perf"
    if perf_dir.is_dir():
        candidates = sorted(perf_dir.rglob("profile-summary.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for cand in candidates[:1]:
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
        for lf in sorted(audits_log_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)[:8]:
            try:
                st = lf.stat()
                tail = lf.read_text(encoding="utf-8", errors="replace")[-600:].strip()
                status = "completed" if "AUDIT RUN EXIT code=0" in tail else ("failed" if "AUDIT RUN EXIT code=" in tail else "running")
                recent_runs.append({
                    "name": lf.name,
                    "status": status,
                    "mtime_utc": datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                    "tail": tail.splitlines()[-1] if tail else "",
                })
            except OSError:
                continue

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


def start_audit_run(project_dir: Path, orch_dir: Path | None, kind: str) -> tuple[HTTPStatus, dict[str, Any]]:
    """Launch a standalone Optimization / Audit pipeline run detached from feature milestones (PROC-006)."""
    if kind not in ("perf-profile", "perf-audit", "art-audit"):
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
    active_agents_dir = srv_attr("_ACTIVE_AGENTS_DIR", state._ACTIVE_AGENTS_DIR)
    active_scan_roots = srv_attr("_ACTIVE_SCAN_ROOTS", state._ACTIVE_SCAN_ROOTS)

    if kind == "perf-profile":
        perf_rel = str((prof.get("build") or {}).get("perf_profile_script") or "tools/perf/run_perf_profile.py").strip()
        script = project_dir / perf_rel
        if not script.is_file():
            return HTTPStatus.BAD_REQUEST, {"error": f"{perf_rel} not found on active branch."}
        py = str(project_dir / ".venv" / "bin" / "python") if (project_dir / ".venv" / "bin" / "python").is_file() else sys.executable
        cmd = [py, str(script), "--markdown"]
    elif kind == "perf-audit":
        if not _project_role_available(project_dir, "performance-auditor"):
            return HTTPStatus.BAD_REQUEST, {"error": "performance-auditor profile not enabled or available for this project."}
        if not shutil.which("pi-profile"):
            return HTTPStatus.BAD_REQUEST, {"error": "pi-profile CLI not found in PATH."}
        rendered_doc = agent_registry.write_rendered_role_profile(
            "performance-auditor", project_dir, rendered_dir, agents_dir=active_agents_dir, scan_roots=active_scan_roots or None
        )
        doc_ref = str(rendered_doc) if rendered_doc else "agents/performance-auditor.md"
        rcfg = role_defaults.get("performance-auditor") or FALLBACK_ROLE_DEFAULTS["performance-auditor"]
        cmd = [
            "pi-profile", "performance-auditor", "--", "-p",
            "--provider", str(rcfg.get("provider") or "antigravity"),
            "--model", str(rcfg.get("model") or "gemini-4-neon"),
            "--thinking", str(rcfg.get("thinking") or "high"),
            "--no-session", "--no-skills", "--no-prompt-templates", "--no-themes",
            "--exclude-tools", "subagent,openwiki_*", "--approve", "--",
            f"Run Mode A read-only performance & MEDIUM tech-debt audit per {doc_ref} and open a PR with docs/perf_audit_findings_vX.Y.Z.md.",
        ]
    else:
        if not _project_role_available(project_dir, "art-auditor"):
            return HTTPStatus.BAD_REQUEST, {"error": "art-auditor profile not enabled or available for this project."}
        if not shutil.which("pi-profile"):
            return HTTPStatus.BAD_REQUEST, {"error": "pi-profile CLI not found in PATH."}
        rendered_doc = agent_registry.write_rendered_role_profile(
            "art-auditor", project_dir, rendered_dir, agents_dir=active_agents_dir, scan_roots=active_scan_roots or None
        )
        doc_ref = str(rendered_doc) if rendered_doc else "agents/art-auditor.md"
        rcfg = role_defaults.get("art-auditor") or FALLBACK_ROLE_DEFAULTS["art-auditor"]
        cmd = [
            "pi-profile", "art-auditor", "--", "-p",
            "--provider", str(rcfg.get("provider") or "antigravity"),
            "--model", str(rcfg.get("model") or "gemini-4-neon"),
            "--thinking", str(rcfg.get("thinking") or "high"),
            "--no-session", "--no-skills", "--no-prompt-templates", "--no-themes",
            "--exclude-tools", "subagent,openwiki_*", "--approve", "--",
            f"Run read-only art & rendering pipeline audit per {doc_ref} and open a PR with docs/art_audit_findings_vX.Y.Z.md.",
        ]

    wrapper = (
        f"cd {shlex.quote(str(project_dir))} && "
        + " ".join(shlex.quote(c) for c in cmd)
        + "; rc=$?; echo \"=== AUDIT RUN EXIT code=$rc utc=$(date -u +%Y-%m-%dT%H:%M:%SZ) ===\"; exit $rc"
    )
    with log_path.open("w", encoding="utf-8") as lf:
        lf.write(f"=== AUDIT RUN START kind={kind} utc={ts}Z ===\n")
        proc = subprocess.Popen(
            ["bash", "-lc", wrapper],
            cwd=str(project_dir),
            stdin=subprocess.DEVNULL,
            stdout=lf,
            stderr=subprocess.STDOUT,
            env=_clean_pi_child_env(),
            start_new_session=True,
        )

    with _AUDIT_LOCK:
        _AUDIT_ACTIVE[audit_key] = {"pid": proc.pid, "started_ts": time.time(), "log": log_path.name}
    _invalidate_project_cache(project_dir=project_dir, orch_dir=orch_dir)

    def _reap_audit() -> None:
        try:
            proc.wait(timeout=AUDIT_RUN_TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            term_fn = srv_attr("_terminate_pgid_or_pid")
            if term_fn is not None:
                term_fn(proc.pid, proc.pid)
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            try:
                with log_path.open("a", encoding="utf-8") as lf_err:
                    lf_err.write(f"\n=== AUDIT RUN EXIT code=-15 reason=timeout utc={datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} ===\n")
            except OSError:
                pass
        except Exception:
            pass
        finally:
            with _AUDIT_LOCK:
                if (_AUDIT_ACTIVE.get(audit_key) or {}).get("pid") == proc.pid:
                    _AUDIT_ACTIVE.pop(audit_key, None)
            _invalidate_project_cache(project_dir=project_dir, orch_dir=orch_dir)

    threading.Thread(target=_reap_audit, daemon=True).start()
    return HTTPStatus.OK, {"ok": True, "kind": kind, "pid": proc.pid, "log": log_path.name}
