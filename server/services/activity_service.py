"""Business logic for live process-tree inspection and human-readable activity summaries."""

from __future__ import annotations

import datetime
import os
import re
import time
from pathlib import Path
from typing import Any

from server.state import parse_iso_utc, run_cmd, srv_attr


def _get_ps_tree_rows() -> list[dict[str, Any]]:
    """Snapshot all visible processes (pid, ppid, cpu, etime, args) for child-tree tracing."""
    out = srv_attr("run_cmd", run_cmd)(["ps", "-eo", "pid,ppid,pcpu,etime,args"], timeout=3.0)
    rows: list[dict[str, Any]] = []
    for line in out.splitlines()[1:]:
        parts = line.strip().split(None, 4)
        if len(parts) < 5:
            continue
        pid_s, ppid_s, cpu_s, etime, args = parts
        if not pid_s.isdigit():
            continue
        try:
            cpu_val = float(cpu_s)
        except ValueError:
            cpu_val = 0.0
        rows.append({
            "pid": int(pid_s),
            "ppid": int(ppid_s) if ppid_s.isdigit() else 0,
            "cpu": cpu_val,
            "etime": etime,
            "args": args,
        })
    return rows


def _extract_ticket_id(text: str) -> str:
    m = re.search(r"\b((?:ARCH|TASK|REM\d*)-[A-Z0-9-]+)\b", text or "", re.IGNORECASE)
    return m.group(1).upper() if m else ""


def _describe_command_human(cmd: str, is_overseer: bool = False) -> tuple[str, str] | None:
    """Translate a raw subprocess command into (human_summary, category), or None for noisy wrappers."""
    raw = " ".join((cmd or "").strip().split())
    if not raw:
        return None
    low = raw.lower()

    # Skip internal runtime wrappers that don't tell the user what work is happening
    if (
        re.fullmatch(r"(?:/\S+/)?(?:pi|sh|bash|zsh)", low)
        or "agy acp" in low
        or "pi-profile " in low
        or "pipeline.py stage-start" in low
        or re.match(r"^(?:/bin/)?(?:sh|bash)\s+-c\s+git-lfs\s+filter-process", low)
    ):
        return None

    ticket = _extract_ticket_id(raw)
    ticket_suffix = f" for {ticket}" if ticket else ""

    # Only a standalone, recognized query is evidence of inspection. A path or
    # `git status` inside a shell script says nothing about its other actions.
    if is_overseer and re.fullmatch(
        r"(?:/\S+/)?(?:git status|ps (?:aux|-ef)|(?:cat|tail|head) [\w./-]+(?:\.log|\.json))(?: [\w./=-]+)*", low
    ):
        return ("Inspecting pipeline status (read-only command observed)", "inspect")

    if "git worktree add" in low or "git worktree prune" in low:
        branch_m = re.search(r"git\s+worktree\s+add\s+\S+\s+([A-Za-z0-9._/-]+)", raw)
        branch = branch_m.group(1) if branch_m else ""
        if not ticket and branch:
            ticket = _extract_ticket_id(branch)
            ticket_suffix = f" for {ticket}" if ticket else ""
        br_txt = f" ({branch})" if branch else ""
        lfs_txt = " and pulling Git LFS assets" if "lfs pull" in low else ""
        action = "Rebuilding" if "rm -rf" in low or "prune" in low else "Creating"
        return (f"{action} git worktree{ticket_suffix}{br_txt}{lfs_txt}", "git")

    if "git-lfs" in low or "git lfs" in low:
        return (f"Downloading Git LFS assets{ticket_suffix}", "git")

    if "build.bat" in low or "unrealbuildtool" in low or "msbuild" in low or "cl.exe" in low:
        target_m = re.search(r"build\.bat\s+([A-Za-z0-9_]+)", raw, re.IGNORECASE)
        target = f" ({target_m.group(1)})" if target_m else ""
        return (f"Compiling Unreal Engine C++ target{target}{ticket_suffix}", "build")

    if "unrealeditor-cmd" in low or "run_ue_steps.py" in low or "run_playtests.py" in low:
        if "playtest" in low:
            return (f"Running Unreal Engine automated playtests{ticket_suffix}", "test")
        return (f"Running Unreal Engine editor automation steps{ticket_suffix}", "build")

    if "sync_win_mirror" in low or "robocopy" in low or "rsync" in low:
        return (f"Syncing workspace files to the Windows build mirror{ticket_suffix}", "sync")

    if "dispatch.py" in low:
        if "verify-deferred" in low:
            return (f"Running deferred build/verification{ticket_suffix}", "verify")
        if "merge" in low:
            return (f"Merging completed work{ticket_suffix}", "git")
        return (f"Dispatching sub-agent work{ticket_suffix}", "dispatch")

    if "blender" in low or "build_all_meshes.py" in low or "pack_pbr_maps.py" in low or "render_contact_sheets.py" in low:
        if "contact_sheets" in low:
            return (f"Rendering visual contact sheets{ticket_suffix}", "art")
        if "pack_pbr" in low:
            return (f"Packing PBR texture maps{ticket_suffix}", "art")
        return (f"Generating 3D meshes and art assets in Blender{ticket_suffix}", "art")

    if any(tok in low for tok in ("run_gates.py", "verify-all.sh", "pytest", "unittest", "node --test", "npm test")):
        return (f"Running automated tests and quality gates{ticket_suffix}", "test")

    if re.search(r"\bgit merge(?:\s|$)", low):
        return (f"Merging branch changes{ticket_suffix}", "git")
    if "git rebase" in low:
        return (f"Rebasing branch{ticket_suffix}", "git")
    if "git push" in low:
        return (f"Pushing commits to GitHub{ticket_suffix}", "git")
    if "git commit" in low:
        return (f"Committing changes{ticket_suffix}", "git")
    if "git reset" in low:
        return (f"Checking out / resetting git files{ticket_suffix}", "git")
    if "gh pr " in low:
        return (f"Updating or checking GitHub pull request{ticket_suffix}", "command")
    if not is_overseer and ("git status" in low or "git diff" in low or "git log" in low):
        return (f"Inspecting repository status and changes{ticket_suffix}", "inspect")

    short = raw if len(raw) <= 110 else raw[:107] + "..."
    return (f"Running command: {short}", "command")


def _collect_descendant_activities(
    root_pids: set[int],
    ps_rows: list[dict[str, Any]],
    is_overseer: bool = False,
) -> list[dict[str, str]]:
    """Walk descendant processes of root_pids and return deduplicated human-readable step items."""
    if not root_pids:
        return []
    children_by_ppid: dict[int, list[dict[str, Any]]] = {}
    by_pid: dict[int, dict[str, Any]] = {}
    for row in ps_rows:
        pid = int(row.get("pid") or 0)
        ppid = int(row.get("ppid") or 0)
        by_pid[pid] = row
        children_by_ppid.setdefault(ppid, []).append(row)

    visited: set[int] = set()
    queue: list[int] = [p for p in root_pids if p > 1 and p in by_pid]
    descendants: list[dict[str, Any]] = []
    while queue:
        cur = queue.pop(0)
        if cur in visited:
            continue
        visited.add(cur)
        if cur in by_pid:
            descendants.append(by_pid[cur])
        for child in children_by_ppid.get(cur, []):
            cpid = int(child.get("pid") or 0)
            if cpid and cpid not in visited:
                queue.append(cpid)

    steps: list[dict[str, str]] = []
    seen_labels: set[str] = set()
    for row in descendants:
        args = str(row.get("args") or "")
        described = _describe_command_human(args, is_overseer=is_overseer)
        if not described:
            continue
        label, category = described
        if label in seen_labels:
            continue
        seen_labels.add(label)
        short_raw = args if len(args) <= 180 else args[:177] + "..."
        steps.append({
            "summary": label,
            "category": category,
            "pid": str(row.get("pid") or ""),
            "etime": str(row.get("etime") or ""),
            "raw": short_raw,
        })
    # Classify the whole snapshot before limiting the number of displayed rows.
    return steps


def _extract_log_blocker_hint(orch_dir: Path | None, rel_path: str | None) -> str:
    """Extract a concise human-readable blocker line from the tail of a stage log, if present."""
    if not orch_dir or not rel_path:
        return ""
    try:
        target = (orch_dir / rel_path).resolve()
        if not str(target).startswith(str(orch_dir.resolve()) + os.sep) or not target.is_file():
            return ""
        text = target.read_text(encoding="utf-8", errors="replace")[-6000:]
    except OSError:
        return ""
    for pattern in (
        r"(?:Environmental Blocker|Blocker)\s*[—:-]\s*([^\n]+)",
        r"Action Required[^:\n]*:\s*([^\n]+)",
        r"SDK validation failed:\s*([^\n]+)",
    ):
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            cleaned = re.sub(r"[*`]+", "", m.group(1)).strip()
            return cleaned[:220]
    return ""


def _humanize_duration(sec: int | float | None) -> str:
    if sec is None:
        return ""
    s = max(0, int(sec))
    if s < 60:
        return f"{s}s"
    m, rem = divmod(s, 60)
    if m < 60:
        return f"{m}m {rem}s"
    h, m = divmod(m, 60)
    return f"{h}h {m}m"


def build_pipeline_activity_summary(
    state: dict[str, Any],
    orch_dir: Path | None = None,
    ps_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a plain-English, zero-token live briefing of what the pipeline and overseer are doing."""
    proj = state.get("project") or {}
    version = str(proj.get("version") or "")
    proj_name = str(proj.get("display_name") or proj.get("name") or proj.get("id") or "Project")
    nodes = state.get("nodes") or []
    pipeline_state = state.get("pipeline_state") or {}
    overseer = state.get("overseer") or {}
    watchdog_health = state.get("watchdog_health") or {}
    alerts = state.get("alerts") or []

    rows = ps_rows if ps_rows is not None else _get_ps_tree_rows()

    # 1. Identify active work (running stages/tickets) and trace their live child commands
    active_work: list[dict[str, Any]] = []
    for n in nodes:
        if n.get("status") != "running":
            continue
        nid = str(n.get("id") or "")
        role_key = str(n.get("role_key") or "")
        title = str(n.get("title") or nid)
        live = n.get("live") or {}
        runs = n.get("runs") or []
        latest_run = runs[-1] if runs else {}

        # Only follow this run's recorded PID. Role, version and repository
        # names can all be shared by unrelated checkouts on the same host.
        active = n.get("active_meta") or {}
        stage = (pipeline_state.get("stages") or {}).get(nid) or {}
        anchor = active if active.get("pid") else live
        if not anchor.get("pid") and stage.get("status") == "running":
            anchor = stage
        pid = anchor.get("pid")
        if not pid and nid == "ORCHESTRATOR" and pipeline_state.get("status") == "running" and (
            stage.get("status") == "running" or str(pipeline_state.get("phase") or "").upper() == nid
        ):
            pid = pipeline_state.get("runner_pid")
        run_id = active.get("run_id") or latest_run.get("run_id")
        if run_id and anchor.get("run_id") not in (None, "", run_id):
            pid = None
        root_pids = {int(pid)} if str(pid).isdigit() else set()
        steps = _collect_descendant_activities(root_pids, rows)[:6]
        elapsed_sec = live.get("elapsed_sec") if isinstance(live, dict) else None
        if elapsed_sec is None and latest_run.get("dispatch_utc"):
            dts = parse_iso_utc(latest_run.get("dispatch_utc"))
            if dts is not None:
                elapsed_sec = max(0, int(time.time() - dts))

        if steps:
            primary_action = steps[0]["summary"]
        else:
            primary_action = "Activity unknown (no matching command observed)"

        active_work.append({
            "id": nid,
            "kind": str(n.get("kind") or "ticket"),
            "title": title,
            "role": str(n.get("owner") or role_key or "Agent"),
            "branch": str(n.get("branch") or ""),
            "elapsed": _humanize_duration(elapsed_sec),
            "what_it_is_doing": primary_action,
            "current_steps": steps,
            "log_rel_path": latest_run.get("rel_path") or "",
        })

    # 2. Translate Overseer state into plain English
    ov_status = str(overseer.get("status") or "sleeping")
    ov_busy = bool(overseer.get("busy"))
    ov_pid = int(overseer["pid"]) if str(overseer.get("pid")).isdigit() else 0
    ov_trigger = str(overseer.get("active_trigger") or "")
    ov_elapsed = _humanize_duration(overseer.get("elapsed_sec")) if ov_busy else ""
    ov_steps = _collect_descendant_activities({ov_pid} if ov_pid else set(), rows, is_overseer=True) if ov_busy else []

    trigger_map = {
        "anomaly:watchdog_alert": "a watchdog alert",
        "anomaly:stage_failed": "a failed pipeline stage",
        "anomaly:failed_stage": "a failed pipeline stage",
        "anomaly:stage_truncated": "a truncated agent output",
        "anomaly:truncated_output": "a truncated agent output",
        "anomaly:stalled_stage": "a stalled stage",
        "anomaly:missed_handoff": "a missed stage handoff",
        "anomaly:dead_pid": "a dead worker process",
        "anomaly:watchdog_unhealthy": "an unhealthy watchdog daemon",
        "anomaly:release_waiting_merge": "a completed release awaiting PR merge",
        "manual_check": "a manual check request",
        "periodic_health_check": "a scheduled health check-in",
        "periodic_checkin": "a scheduled health check-in",
    }
    trigger_human = trigger_map.get(ov_trigger, ov_trigger.replace("_", " ") if ov_trigger else "")

    is_read_only_inspection = bool(ov_steps) and all(s["category"] == "inspect" for s in ov_steps)
    if ov_busy:
        ov_summary = f"Current turn: {trigger_human or 'trigger unknown'} ({ov_elapsed or 'just started'}). "
        changes = [s for s in ov_steps if s["category"] in ("git", "dispatch", "sync")]
        if changes:
            ov_badge = "Intervening"
            ov_summary += changes[0]["summary"]
        elif is_read_only_inspection:
            ov_badge = "Inspecting (read-only)"
            ov_summary += "Only inspection commands observed in this snapshot."
        else:
            ov_badge = "Activity unknown"
            ov_summary += "Current activity cannot be determined from the process snapshot."
    elif ov_status == "awake":
        ov_badge = "Watching (idle)"
        ov_summary = "Awake and monitoring the pipeline at zero token cost; will only run a turn if an anomaly occurs."
    else:
        ov_badge = "Sleeping"
        ov_summary = "Asleep — not actively monitoring this run."

    ov_findings = str(overseer.get("last_summary") or "").strip()
    if ov_findings.startswith("(Overseer exited with code -9"):
        ov_findings = ""

    overseer_info = {
        "status": ov_status,
        "busy": ov_busy,
        "badge": ov_badge,
        "summary": ov_summary,
        "trigger_human": trigger_human,
        "is_read_only_inspection": is_read_only_inspection,
        "current_steps": ov_steps[:6],
        "last_findings": ov_findings[:320],
        "log_rel_path": str(overseer.get("log_rel_path") or ""),
    }

    # 3. Progress & Up Next
    ticket_nodes = [n for n in nodes if n.get("kind") == "ticket"]
    total_tasks = len(ticket_nodes)
    done_tasks = sum(n.get("status") in ("completed", "merged") for n in ticket_nodes)
    ready_nodes = [n for n in ticket_nodes if n.get("status") == "ready"]
    unmerged_completed = [n for n in ticket_nodes if n.get("status") == "completed"]
    blocked_nodes = [n for n in ticket_nodes if n.get("status") in ("blocked", "pending")]
    failed_nodes = [n for n in nodes if n.get("status") == "failed"]
    pct = int(round((done_tasks / total_tasks) * 100)) if total_tasks > 0 else 0

    up_next: list[str] = []
    if unmerged_completed:
        ids = ", ".join(str(n.get("id")) for n in unmerged_completed[:3])
        up_next.append(f"Verify & merge completed ticket(s): {ids}")
    if ready_nodes:
        ids = ", ".join(str(n.get("id")) for n in ready_nodes[:4])
        up_next.append(f"Ready to start next: {ids}")
    if blocked_nodes:
        ids = ", ".join(str(n.get("id")) for n in blocked_nodes[:4])
        more = f" (+{len(blocked_nodes) - 4} more)" if len(blocked_nodes) > 4 else ""
        up_next.append(f"Waiting tickets: {ids}{more}")
    post_milestones = [n for n in nodes if n.get("kind") == "milestone" and n.get("status") not in ("completed", "merged")]
    if post_milestones:
        parallel_ids = {"STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART"}
        reviews = [str(n["id"]) for n in post_milestones if n["id"] in parallel_ids]
        gates = [str(n["id"]) for n in post_milestones if n["id"] not in parallel_ids]
        if reviews:
            gates.insert(0, "Parallel: " + " + ".join(reviews) if len(reviews) > 1 else reviews[0])
        up_next.append("Remaining release gates: " + " → ".join(gates))

    # 4. Blockers & Warnings
    blockers: list[dict[str, str]] = []
    for fn in failed_nodes:
        reason = str(fn.get("exit_reason") or fn.get("block_reason") or "exited with an error")
        blockers.append({
            "severity": "error",
            "title": f"{fn.get('id')} failed",
            "detail": reason,
        })
    for tn in ticket_nodes:
        if tn.get("status") not in ("completed", "merged"):
            continue
        steps = {s["id"]: s for s in tn.get("substeps") or (tn.get("stage_details") or {}).get("substeps") or []}
        checks = [steps.get(k) or {"detail": f"{k} unknown"} for k in ("verify", "gates")]
        outstanding = [s for s in checks if s.get("status") != "completed"]
        if outstanding:
            failed = any(s.get("status") == "failed" for s in outstanding)
            blockers.append({
                "severity": "error" if failed else "warning",
                "title": f"{tn.get('id')} {tn['status']} — verification {'failed' if failed else 'unknown'}",
                "detail": " · ".join(str(s.get("detail") or "Missing check evidence") for s in outstanding),
            })
    for tn in nodes:
        if tn.get("output_truncated") and tn.get("status") != "merged":
            blockers.append({
                "severity": "warning",
                "title": f"{tn.get('id')} hit output token limit",
                "detail": "Its output was truncated and may need a resume or retry.",
            })

    orch_node = next((n for n in nodes if n.get("id") == "ORCHESTRATOR"), None)
    remaining_work = len(ready_nodes) + len(blocked_nodes) + len(unmerged_completed)
    if pipeline_state.get("status") == "blocked":
        blockers.insert(0, {"severity": "error", "title": "Orchestrator blocked",
                            "detail": pipeline_state.get("owner_action") or pipeline_state.get("error") or "Check the latest dispatch."})
    elif orch_node and orch_node.get("status") == "completed" and remaining_work > 0 and not active_work:
        orch_runs = orch_node.get("runs") or []
        orch_log = orch_runs[-1].get("rel_path") if orch_runs else ""
        hint = _extract_log_blocker_hint(orch_dir, orch_log)
        detail = hint or f"Orchestrator stopped with exit code 0 while {remaining_work} task(s) are still unfinished."
        blockers.append({
            "severity": "warning",
            "title": "Orchestrator paused early with unfinished tasks",
            "detail": detail,
        })

    pre_exec_non_watchdog = {"PRODUCT-MANAGER", "PM-COLD-REVIEW", "SOFTWARE-ARCHITECT", "ARCHITECT-COLD-REVIEW"}
    active_exec_work = [w for w in active_work if w.get("id") not in pre_exec_non_watchdog]
    if active_exec_work and watchdog_health.get("degraded"):
        blockers.append({"severity": "warning", "title": "Watchdog telemetry degraded",
                         "detail": ", ".join(watchdog_health.get("degraded_reasons") or []) or "Heartbeat exceeded polling interval"})
    if active_exec_work and not watchdog_health.get("healthy"):
        blockers.append({
            "severity": "warning",
            "title": "Watchdog is not healthy",
            "detail": str(watchdog_health.get("reason") or watchdog_health.get("state") or "offline"),
        })

    now_epoch = time.time()
    wd_status = state.get("watchdog") if isinstance(state.get("watchdog"), dict) else {}
    wd_updated_ts = parse_iso_utc(wd_status.get("updated_utc")) if wd_status else None
    wd_crash_empty = bool("crash_dialogs" in wd_status and not wd_status.get("crash_dialogs"))
    for line in alerts[:5]:
        sline = str(line)
        if "WARN_PROBE_TIMEOUT" in sline:
            continue
        if re.search(r"(?:_|\b)(?:RESOLVED|CLEARED|RECOVERED)\b", sline, re.I):
            continue
        ver_m = re.search(r"\bversion=([^\s]+)", sline)
        if ver_m and version and ver_m.group(1) != version:
            continue
        stamp_m = re.match(r"^(\d{4}-\d\d-\d\dT\S+)\s+", sline)
        if stamp_m:
            ts = parse_iso_utc(stamp_m.group(1))
            if ts is not None and (now_epoch - ts) > 7200.0:
                continue
            if "CRASH_DIALOG_DETECTED" in sline and wd_crash_empty and wd_updated_ts and ts and wd_updated_ts > ts:
                continue
        if re.search(r"\b(?:ALERT_PATTERN|STALL_TIMEOUT|LIVELOCK|CRASH_DIALOG_DETECTED|PRE_KILL_DIAGNOSTICS|ACP_ENV_BLOCKER|DISK_LOW|LOW_DISK|OOM|ENOSPC)\b", sline):
            blockers.append({
                "severity": "warning",
                "title": "Recent watchdog alert",
                "detail": sline[:200],
            })
            break

    # 5. Recent completed/merged milestones
    recent_milestones: list[str] = []
    for n in reversed(nodes):
        if n.get("status") in ("merged", "completed") and n.get("kind") in ("ticket", "milestone", "pipeline"):
            label = "merged" if n.get("status") == "merged" else "completed"
            recent_milestones.append(f"{n.get('id')} ({label})")
            if len(recent_milestones) >= 6:
                break

    # 6. Top-level human-readable Headline & Narrative
    ver_label = f" {version}" if version else ""
    if active_work:
        lead = active_work[0]
        tone = "attention" if any(b["severity"] == "error" for b in blockers) else "running"
        headline = f"{lead['id']} is actively running{ver_label}"
        extra = f" (+{len(active_work) - 1} other active)" if len(active_work) > 1 else ""
        summary_text = (
            f"{lead['id']} is currently: {lead['what_it_is_doing']}{extra}. "
            f"Ticket progress: {done_tasks} of {total_tasks} done ({pct}%)."
        )
    elif blockers:
        tone = "attention"
        headline = f"Pipeline{ver_label} needs attention"
        summary_text = f"{blockers[0]['title']} — {blockers[0]['detail']}"
    elif total_tasks > 0 and done_tasks >= total_tasks and not post_milestones and not unmerged_completed:
        tone = "completed"
        headline = f"Pipeline{ver_label} is complete"
        summary_text = f"All {total_tasks} tasks and release gates for {proj_name}{ver_label} have finished."
    else:
        tone = "idle"
        headline = f"Pipeline{ver_label} is currently idle"
        summary_text = (
            f"No agents are running right now. {done_tasks} of {total_tasks} tasks are done"
            + (f", with {len(ready_nodes)} ready to run." if ready_nodes else ".")
        )

    return {
        "generated_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "project_id": str(proj.get("id") or ""),
        "project_name": proj_name,
        "version": version,
        "tone": tone,
        "headline": headline,
        "summary": summary_text,
        "progress": {
            "completed": done_tasks,
            "total": total_tasks,
            "running": sum(n.get("status") == "running" for n in ticket_nodes),
            "active_agents": len(active_work),
            "ready": len(ready_nodes),
            "blocked": len(blocked_nodes),
            "failed": sum(n.get("status") == "failed" for n in ticket_nodes),
            "pct": pct,
        },
        "active_work": active_work,
        "overseer": overseer_info,
        "blockers": blockers,
        "up_next": up_next,
        "recent_milestones": recent_milestones,
    }


