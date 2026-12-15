#!/usr/bin/env python3
"""
World Builder Worker Pool Dispatcher CLI.

Invoked by the persistent Lead World Builder (`pi-profile world-builder`) via
`$WORKFLOW_WB_DISPATCHER` to coordinate up to 8 concurrent isolated-worktree
worker sub-agents (cap of 8 — Lead spawns only as many disjoint lanes as needed):

Subcommands:
  status        Show timer remaining, wrap-up state, active workers, and leases
  ledger-update Append a structured progress note to ledger.json
  spawn         Create an isolated worker worktree + launch non-persistent worker
  wait          Blocking event-driven wait for worker completion (zero token burn)
  merge         Scope-checked & lease-checked merge back with 1 conflict retry
  blender-run   Execute headless Blender under the max-4 CPU semaphore

Python 3 standard library only.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from world_builder import (  # noqa: E402
    DEFAULT_BLENDER_SEMAPHORE,
    DEFAULT_LEAD_MODEL,
    DEFAULT_LEAD_PROVIDER,
    DEFAULT_LEAD_THINKING,
    MAX_WORKERS_CAP,
    _clean_pi_env,
    _run_git,
    append_event,
    atomic_write_json,
    check_scope_paths,
    normalize_rel_path,
    parse_iso,
    path_matches_rule,
    read_json_safe,
    utc_now_iso,
)

WORKER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")


def _emit(payload: Dict[str, Any], exit_code: int = 0) -> int:
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return exit_code


def _pid_alive(pid: Optional[int]) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def _lease_base(lease: str) -> str:
    cleaned = lease.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.rstrip("/")
    # Strip trailing glob segments for prefix overlap checks
    parts = []
    for part in cleaned.split("/"):
        if any(ch in part for ch in ("*", "?", "[")):
            break
        parts.append(part)
    return "/".join(parts)


def leases_overlap(lease_a: str, lease_b: str) -> bool:
    """Return True if two repo-relative path/directory/glob leases could overlap."""
    a = lease_a.replace("\\", "/").strip().lstrip("./")
    b = lease_b.replace("\\", "/").strip().lstrip("./")
    if not a or not b:
        return False
    if a == b:
        return True
    if path_matches_rule(a.rstrip("/"), b) or path_matches_rule(b.rstrip("/"), a):
        return True
    ba = _lease_base(a)
    bb = _lease_base(b)
    if not ba or not bb:
        return True
    return ba == bb or ba.startswith(bb + "/") or bb.startswith(ba + "/")


def validate_leases_against_scope(
    leases: Sequence[str],
    allow_paths: Sequence[str],
    deny_paths: Sequence[str],
) -> Tuple[bool, List[str], List[Dict[str, str]]]:
    """Ensure every requested write lease is safe, non-denied, and inside allow_paths."""
    normalized: List[str] = []
    violations: List[Dict[str, str]] = []
    for raw in leases:
        cleaned = raw.replace("\\", "/").strip()
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        is_dir = cleaned.endswith("/")
        sample = _lease_base(cleaned) or cleaned.rstrip("/")
        norm_sample = normalize_rel_path(sample)
        if not norm_sample:
            violations.append({"path": raw, "reason": "unsafe_or_empty_lease"})
            continue
        res = check_scope_paths([norm_sample], allow_paths, deny_paths)
        if not res["ok"]:
            violations.extend(res["violations"])
            continue
        # Also block a broad directory lease that contains a denied subpath (e.g. root)
        for d in deny_paths:
            if leases_overlap(cleaned, d):
                violations.append({"path": raw, "reason": f"overlaps_denied:{d}"})
                break
        else:
            normalized.append(norm_sample + ("/" if is_dir else ""))
    return len(violations) == 0, normalized, violations


def _ledger_lock_path(run_dir: Path) -> Path:
    return run_dir / ".ledger.lock"


def _refresh_worker_liveness(run_dir: Path, ledger: Dict[str, Any]) -> bool:
    """Check running workers for completed wrapper exit files or dead PIDs."""
    workers = ledger.get("workers") or {}
    changed = False
    for wid, w in workers.items():
        if w.get("status") != "running":
            continue
        exit_file = run_dir / "workers" / f"{wid}.exit.json"
        if exit_file.is_file():
            info = read_json_safe(exit_file) or {}
            rc = info.get("exit_code", 0)
            w["exit_code"] = rc
            w["ended_at"] = info.get("ended_at") or utc_now_iso()
            w["status"] = "ready_to_merge" if rc == 0 else "failed"
            changed = True
            append_event(
                run_dir,
                "worker_completed" if rc == 0 else "worker_failed",
                f"Worker {wid} exited with code {rc}",
                worker_id=wid,
                exit_code=rc,
            )
            continue
        if not _pid_alive(w.get("pid")):
            w["ended_at"] = utc_now_iso()
            w["status"] = "failed"
            w["exit_code"] = -1
            changed = True
            append_event(run_dir, "worker_failed", f"Worker {wid} process disappeared unexpectedly", worker_id=wid)
    return changed


def _with_ledger(run_dir: Path, fn) -> Any:
    lock_path = _ledger_lock_path(run_dir)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            ledger = read_json_safe(run_dir / "ledger.json") or {
                "workers": {},
                "active_leases": {},
                "notes": [],
                "scope_violations": [],
            }
            if _refresh_worker_liveness(run_dir, ledger):
                atomic_write_json(run_dir / "ledger.json", ledger)
            result, dirty = fn(ledger)
            if dirty:
                atomic_write_json(run_dir / "ledger.json", ledger)
            return result
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)


def _resolve_run_dir(cli_run_dir: Optional[str]) -> Path:
    raw = cli_run_dir or os.environ.get("WORKFLOW_WB_RUN_DIR", "")
    if not raw:
        raise SystemExit("WORKFLOW_WB_RUN_DIR is not set and --run-dir was not passed.")
    p = Path(raw).resolve()
    if not p.is_dir():
        raise SystemExit(f"Run directory does not exist: {p}")
    return p


def cmd_status(run_dir: Path) -> int:
    state = read_json_safe(run_dir / "run-state.json") or {}
    wrapping_up = (run_dir / "wrap-up.signal").is_file() or bool(state.get("wrapping_up"))
    soft_ts = parse_iso(state.get("soft_deadline_at"))
    hard_ts = parse_iso(state.get("hard_deadline_at"))
    now = time.time()

    def _inspect(ledger: Dict[str, Any]):
        workers = ledger.get("workers") or {}
        running = [wid for wid, w in workers.items() if w.get("status") == "running"]
        ready = [wid for wid, w in workers.items() if w.get("status") == "ready_to_merge"]
        merged = [wid for wid, w in workers.items() if w.get("status") == "merged"]
        failed = [
            wid
            for wid, w in workers.items()
            if w.get("status") in ("failed", "scope_rejected", "conflict-skipped", "terminated_at_cutoff")
        ]
        return (
            {
                "ok": True,
                "run_id": state.get("run_id"),
                "tag": state.get("tag"),
                "wrapping_up": wrapping_up,
                "soft_remaining_sec": max(0, int(soft_ts - now)) if soft_ts else None,
                "hard_remaining_sec": max(0, int(hard_ts - now)) if hard_ts else None,
                "max_workers_cap": int(state.get("max_workers") or MAX_WORKERS_CAP),
                "active_worker_count": len(running),
                "available_slots": max(0, int(state.get("max_workers") or MAX_WORKERS_CAP) - len(running)),
                "running_workers": running,
                "ready_to_merge": ready,
                "merged_workers": merged,
                "failed_workers": failed,
                "active_leases": ledger.get("active_leases") or {},
                "recent_notes": (ledger.get("notes") or [])[-10:],
            },
            False,
        )

    return _emit(_with_ledger(run_dir, _inspect))


def cmd_ledger_update(run_dir: Path, note: str) -> int:
    text = (note or "").strip()
    if not text:
        return _emit({"ok": False, "error": "Note cannot be empty."}, 1)

    def _update(ledger: Dict[str, Any]):
        notes = ledger.setdefault("notes", [])
        entry = {"ts": utc_now_iso(), "note": text}
        notes.append(entry)
        if len(notes) > 200:
            del notes[:-200]
        return {"ok": True, "entry": entry}, True

    res = _with_ledger(run_dir, _update)
    append_event(run_dir, "ledger_note", text)
    return _emit(res)


def _worker_prompt(
    worker_id: str,
    title: str,
    leases: Sequence[str],
    prompt: str,
    cfg: Dict[str, Any],
) -> str:
    return (
        f"World Builder Worker `{worker_id}` — {title}\n"
        f"SUBAGENT MINIMAL CONTRACT:\n"
        f"- Task: {prompt}\n"
        f"- STRICT WRITE LEASES (edit ONLY inside these paths): {', '.join(leases)}\n"
        f"- Hard-denied paths (NEVER touch): {', '.join(cfg.get('deny_paths', []))}\n"
        f"- Expand existing world detail/assets ONLY. No new systems, no C++, no specs/config/gate edits.\n"
        f"- If running headless Blender, invoke it via `python3 \"$WORKFLOW_WB_DISPATCHER\" blender-run -- <blender-cmd> --cpu`.\n"
        f"- NEVER run UE5 import/assembly (`run_ue_steps.py`); UE5 runs serialized after worker merges.\n"
        f"- Verify any modified `.py`/`.json` locally, then commit ALL your changes on this worker branch "
        f"with a concise commit message before exiting."
    )


def _launch_worker_wrapper(
    worker_cmd: List[str],
    worktree_dir: Path,
    log_file: Path,
    exit_file: Path,
    env: Dict[str, str],
) -> subprocess.Popen:
    """
    Launch worker via a tiny Python wrapper subprocess so exit code is always
    recorded atomically to `exit_file` even after the CLI command returns.
    """
    wrapper_code = (
        "import datetime, json, os, subprocess, sys\n"
        "log_path, exit_path = sys.argv[1], sys.argv[2]\n"
        "cmd = sys.argv[3:]\n"
        "with open(log_path, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(f'=== WORKER START {datetime.datetime.now(datetime.timezone.utc).isoformat()} ===\\n')\n"
        "    fh.flush()\n"
        "    rc = subprocess.call(cmd, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT)\n"
        "    fh.write(f'\\n=== WORKER EXIT code={rc} {datetime.datetime.now(datetime.timezone.utc).isoformat()} ===\\n')\n"
        "tmp = exit_path + '.tmp'\n"
        "with open(tmp, 'w', encoding='utf-8') as ef:\n"
        "    json.dump({'exit_code': rc, 'ended_at': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}, ef)\n"
        "os.replace(tmp, exit_path)\n"
        "sys.exit(rc)\n"
    )
    return subprocess.Popen(
        [sys.executable, "-c", wrapper_code, str(log_file), str(exit_file), *worker_cmd],
        cwd=str(worktree_dir),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        start_new_session=True,
        close_fds=True,
    )


def cmd_spawn(
    run_dir: Path,
    worker_id: str,
    title: str,
    leases_csv: str,
    prompt: str,
    custom_cmd_json: Optional[str] = None,
) -> int:
    if not WORKER_ID_RE.match(worker_id or ""):
        return _emit({"ok": False, "error": f"Invalid worker id '{worker_id}'."}, 1)

    state = read_json_safe(run_dir / "run-state.json") or {}
    cfg = read_json_safe(run_dir / "config.json") or {}
    if not state or not cfg:
        return _emit({"ok": False, "error": "Missing run-state.json or config.json in run_dir."}, 1)

    if (run_dir / "wrap-up.signal").is_file() or state.get("wrapping_up"):
        return _emit(
            {
                "ok": False,
                "wrapping_up": True,
                "error": "Soft wrap-up is active; do not spawn new workers. Wait for and merge in-flight workers.",
            },
            2,
        )

    raw_leases = [s.strip() for s in (leases_csv or "").split(",") if s.strip()]
    if not raw_leases:
        return _emit({"ok": False, "error": "At least one disjoint write lease (--leases) is required."}, 1)

    scope_ok, norm_leases, violations = validate_leases_against_scope(
        raw_leases,
        cfg.get("allow_paths", []),
        cfg.get("deny_paths", []),
    )
    if not scope_ok:
        append_event(
            run_dir,
            "scope_violation",
            f"Rejected worker '{worker_id}' spawn due to forbidden write lease(s)",
            worker_id=worker_id,
            violations=violations,
        )
        return _emit({"ok": False, "error": "Requested write leases violate scope rules.", "violations": violations}, 1)

    project_dir = Path(state["project_dir"])
    integration_wt = Path(state["worktree_path"])
    tag = str(state["tag"])
    max_workers = max(1, min(MAX_WORKERS_CAP, int(state.get("max_workers") or MAX_WORKERS_CAP)))

    # Reserve slot + disjoint leases under ledger lock BEFORE creating worktree
    def _reserve(ledger: Dict[str, Any]):
        workers = ledger.setdefault("workers", {})
        if worker_id in workers:
            return {"ok": False, "error": f"Worker ID '{worker_id}' already exists in this run."}, False
        running = [wid for wid, w in workers.items() if w.get("status") == "running"]
        if len(running) >= max_workers:
            return {
                "ok": False,
                "error": f"Worker cap reached ({len(running)}/{max_workers} active). Wait/merge before spawning more.",
                "active_workers": running,
                "max_workers_cap": max_workers,
            }, False

        active_leases: Dict[str, List[str]] = ledger.setdefault("active_leases", {})
        conflicts: List[Dict[str, str]] = []
        for other_wid, other_list in active_leases.items():
            for nl in norm_leases:
                for ol in other_list:
                    if leases_overlap(nl, ol):
                        conflicts.append({"requested": nl, "held_by": other_wid, "held_lease": ol})
        if conflicts:
            return {
                "ok": False,
                "error": "Disjoint write-lease conflict with active worker(s). Split or sequence shared files.",
                "lease_conflicts": conflicts,
            }, False

        rc_head, base_sha, _ = _run_git(integration_wt, ["rev-parse", "HEAD"])
        if rc_head != 0 or not base_sha.strip():
            return {"ok": False, "error": "Could not resolve integration worktree HEAD."}, False

        worker_branch = f"{tag}-w-{worker_id}"
        short_run = re.sub(r"[^A-Za-z0-9._-]+", "-", str(state["run_id"]))[-24:]
        worker_wt = project_dir.parent / f"wbw-{short_run}-{worker_id}"
        active_leases[worker_id] = list(norm_leases)
        workers[worker_id] = {
            "id": worker_id,
            "title": title or worker_id,
            "leases": list(norm_leases),
            "branch": worker_branch,
            "worktree_path": str(worker_wt),
            "base_sha": base_sha.strip(),
            "status": "spawning",
            "started_at": utc_now_iso(),
            "ended_at": None,
            "pid": None,
            "exit_code": None,
            "retries": 0,
        }
        return {"ok": True, "worker": workers[worker_id]}, True

    reserved = _with_ledger(run_dir, _reserve)
    if not reserved.get("ok"):
        return _emit(reserved, 1)

    w_info = reserved["worker"]
    worker_wt = Path(w_info["worktree_path"])
    worker_branch = w_info["branch"]
    base_sha = w_info["base_sha"]

    rc_wt, out_wt, err_wt = _run_git(
        project_dir,
        ["worktree", "add", "-b", worker_branch, str(worker_wt), base_sha],
        timeout=60,
    )
    if rc_wt != 0:
        def _rollback(ledger: Dict[str, Any]):
            ledger.get("workers", {}).pop(worker_id, None)
            ledger.get("active_leases", {}).pop(worker_id, None)
            return None, True
        _with_ledger(run_dir, _rollback)
        return _emit({"ok": False, "error": f"Failed to create worker worktree: {(err_wt or out_wt).strip()}"}, 1)

    # Build worker command (non-persistent, same model as Lead, --no-mcp, no nested subagent)
    if custom_cmd_json:
        worker_cmd = json.loads(custom_cmd_json)
    else:
        pi_bin = shutil.which("pi") or "pi"
        w_prompt = _worker_prompt(worker_id, title or worker_id, norm_leases, prompt, cfg)
        worker_cmd = [
            pi_bin,
            "-p",
            "--no-session",
            "--approve",
            "--no-mcp",
            "--exclude-tools",
            "subagent",
            "--provider",
            str(cfg.get("provider") or DEFAULT_LEAD_PROVIDER),
            "--model",
            str(cfg.get("model") or DEFAULT_LEAD_MODEL),
            "--thinking",
            str(cfg.get("thinking") or DEFAULT_LEAD_THINKING),
            w_prompt,
        ]

    worker_env = _clean_pi_env(
        {
            "PI_SUB_AGENT_DEPTH": "1",
            "OPENAI_CODEX_EFFORT_MODE": "default",
            "WORKFLOW_WB_RUN_DIR": str(run_dir),
            "WORKFLOW_WB_DISPATCHER": str(Path(__file__).resolve()),
            "WORKFLOW_WB_BLENDER_SEM": str(run_dir / "blender-sem"),
            "WORKFLOW_WB_WORKER_ID": worker_id,
            "WORKFLOW_WB_LEASES": ",".join(norm_leases),
        }
    )

    log_file = run_dir / "workers" / f"{worker_id}.log"
    exit_file = run_dir / "workers" / f"{worker_id}.exit.json"
    if exit_file.exists():
        exit_file.unlink()

    proc = _launch_worker_wrapper(worker_cmd, worker_wt, log_file, exit_file, worker_env)

    def _mark_running(ledger: Dict[str, Any]):
        w = ledger["workers"][worker_id]
        w["pid"] = proc.pid
        w["status"] = "running"
        return w, True

    updated_w = _with_ledger(run_dir, _mark_running)
    append_event(
        run_dir,
        "worker_spawned",
        f"Spawned worker {worker_id}: {title or worker_id}",
        worker_id=worker_id,
        leases=norm_leases,
        pid=proc.pid,
    )
    return _emit({"ok": True, "worker": updated_w})


def cmd_wait(run_dir: Path, ids_csv: Optional[str], any_mode: bool, timeout_sec: int) -> int:
    target_ids = [s.strip() for s in (ids_csv or "").split(",") if s.strip()]
    deadline = time.monotonic() + max(1, timeout_sec)

    while True:
        def _check(ledger: Dict[str, Any]):
            workers = ledger.get("workers") or {}
            tracked = target_ids if target_ids else [
                wid for wid, w in workers.items() if w.get("status") in ("running", "ready_to_merge")
            ]
            done = [wid for wid in tracked if wid in workers and workers[wid].get("status") != "running"]
            still_running = [wid for wid in tracked if wid in workers and workers[wid].get("status") == "running"]
            return {
                "tracked": tracked,
                "done": done,
                "running": still_running,
                "statuses": {wid: workers[wid].get("status") for wid in tracked if wid in workers},
            }, False

        snap = _with_ledger(run_dir, _check)
        wrapping_up = (run_dir / "wrap-up.signal").is_file()
        if not snap["running"]:
            return _emit({"ok": True, "wrapping_up": wrapping_up, **snap})
        if any_mode and snap["done"]:
            return _emit({"ok": True, "wrapping_up": wrapping_up, **snap})
        if time.monotonic() >= deadline:
            return _emit({"ok": True, "timed_out": True, "wrapping_up": wrapping_up, **snap})
        time.sleep(0.5)


def _cleanup_worker_worktree(project_dir: Path, worker_wt: Path, worker_branch: str) -> None:
    if worker_wt.exists():
        _run_git(project_dir, ["worktree", "remove", "--force", str(worker_wt)], timeout=60)
    _run_git(project_dir, ["branch", "-D", worker_branch], timeout=30)


def cmd_merge(run_dir: Path, worker_id: str) -> int:
    state = read_json_safe(run_dir / "run-state.json") or {}
    cfg = read_json_safe(run_dir / "config.json") or {}
    project_dir = Path(state["project_dir"])
    integration_wt = Path(state["worktree_path"])

    def _get_worker(ledger: Dict[str, Any]):
        w = (ledger.get("workers") or {}).get(worker_id)
        return dict(w) if isinstance(w, dict) else None, False

    w = _with_ledger(run_dir, _get_worker)
    if not w:
        return _emit({"ok": False, "error": f"Worker '{worker_id}' not found."}, 1)
    if w.get("status") == "running":
        return _emit({"ok": False, "error": f"Worker '{worker_id}' is still running. Call `wait` first."}, 1)

    worker_wt = Path(w["worktree_path"])
    worker_branch = str(w["branch"])
    base_sha = str(w["base_sha"])
    leases: List[str] = list(w.get("leases") or [])

    # Auto-commit any clean allowlisted uncommitted work if worker forgot final commit?
    # Better: check dirty files first and inspect diff including staged/unstaged.
    if worker_wt.is_dir():
        rc_st, st_out, _ = _run_git(worker_wt, ["status", "--porcelain"])
        if rc_st == 0 and st_out.strip():
            dirty_paths = [ln[3:].strip().split(" -> ")[-1] for ln in st_out.splitlines() if len(ln) > 3]
            sc_dirty = check_scope_paths(dirty_paths, cfg.get("allow_paths", []), cfg.get("deny_paths", []))
            if sc_dirty["ok"] and all(any(path_matches_rule(p, ls) for ls in leases) for p in sc_dirty["allowed"]):
                _run_git(worker_wt, ["add", "-A"])
                _run_git(worker_wt, ["commit", "-m", f"world-builder({worker_id}): {w.get('title', 'detail pass')}"])
            else:
                # Scope violation on uncommitted files — reject immediately
                violations = list(sc_dirty["violations"])
                for p in sc_dirty["allowed"]:
                    if not any(path_matches_rule(p, ls) for ls in leases):
                        violations.append({"path": p, "reason": "outside_worker_lease"})
                return _reject_scope(run_dir, project_dir, worker_id, worker_wt, worker_branch, violations)

    # Inspect all changed files in worker branch vs its base_sha
    rc_diff, diff_out, _ = _run_git(project_dir, ["diff", "--name-only", f"{base_sha}..{worker_branch}"])
    changed = [ln.strip() for ln in (diff_out.splitlines() if rc_diff == 0 else []) if ln.strip()]

    if not changed:
        _cleanup_worker_worktree(project_dir, worker_wt, worker_branch)
        def _mark_noop(ledger: Dict[str, Any]):
            ledger["workers"][worker_id]["status"] = "noop"
            ledger.get("active_leases", {}).pop(worker_id, None)
            return None, True
        _with_ledger(run_dir, _mark_noop)
        append_event(run_dir, "worker_noop", f"Worker {worker_id} produced no file changes", worker_id=worker_id)
        return _emit({"ok": True, "status": "noop", "worker_id": worker_id, "changed_files": []})

    # 1. Hard scope allow/deny check
    sc = check_scope_paths(changed, cfg.get("allow_paths", []), cfg.get("deny_paths", []))
    violations = list(sc["violations"])
    # 2. Lease check
    for p in sc["allowed"]:
        if not any(path_matches_rule(p, ls) for ls in leases):
            violations.append({"path": p, "reason": "outside_worker_lease"})
    if violations:
        return _reject_scope(run_dir, project_dir, worker_id, worker_wt, worker_branch, violations)

    # Attempt clean merge into integration worktree
    rc_m, out_m, err_m = _run_git(
        integration_wt,
        ["merge", "--no-ff", "-m", f"merge(world-builder): {worker_id} — {w.get('title', '')}", worker_branch],
        timeout=60,
    )
    if rc_m != 0:
        # Abort failed merge and attempt 1 rebase retry in worker worktree
        _run_git(integration_wt, ["merge", "--abort"])
        append_event(
            run_dir,
            "worker_conflict_retry",
            f"Merge conflict on {worker_id}; attempting 1 rebase retry",
            worker_id=worker_id,
        )
        rc_ih, int_head, _ = _run_git(integration_wt, ["rev-parse", "HEAD"])
        rebased_ok = False
        if rc_ih == 0 and int_head.strip() and worker_wt.is_dir():
            rc_rb, _, _ = _run_git(worker_wt, ["rebase", int_head.strip()], timeout=60)
            if rc_rb == 0:
                rc_m2, _, _ = _run_git(
                    integration_wt,
                    ["merge", "--no-ff", "-m", f"merge(world-builder): {worker_id} (rebased)", worker_branch],
                    timeout=60,
                )
                if rc_m2 == 0:
                    rebased_ok = True
                else:
                    _run_git(integration_wt, ["merge", "--abort"])
            else:
                _run_git(worker_wt, ["rebase", "--abort"])

        if not rebased_ok:
            _cleanup_worker_worktree(project_dir, worker_wt, worker_branch)
            def _mark_conflict(ledger: Dict[str, Any]):
                ledger["workers"][worker_id]["status"] = "conflict-skipped"
                ledger["workers"][worker_id]["retries"] = 1
                ledger.get("active_leases", {}).pop(worker_id, None)
                return None, True
            _with_ledger(run_dir, _mark_conflict)
            append_event(
                run_dir,
                "worker_conflict_skipped",
                f"Worker {worker_id} marked conflict-skipped after 1 retry; other workers unaffected",
                worker_id=worker_id,
                error=(err_m or out_m).strip()[:400],
            )
            return _emit(
                {
                    "ok": False,
                    "status": "conflict-skipped",
                    "worker_id": worker_id,
                    "error": "Merge conflict persisted after 1 retry; isolated and skipped cleanly.",
                },
                0,
            )

    # Clean merge succeeded!
    rc_sha, merge_sha, _ = _run_git(integration_wt, ["rev-parse", "HEAD"])
    _cleanup_worker_worktree(project_dir, worker_wt, worker_branch)

    def _mark_merged(ledger: Dict[str, Any]):
        ledger["workers"][worker_id]["status"] = "merged"
        ledger["workers"][worker_id]["merged_sha"] = merge_sha.strip() if rc_sha == 0 else None
        ledger["workers"][worker_id]["changed_files"] = changed
        ledger.get("active_leases", {}).pop(worker_id, None)
        return ledger["workers"][worker_id], True

    merged_w = _with_ledger(run_dir, _mark_merged)
    append_event(
        run_dir,
        "worker_merged",
        f"Merged worker {worker_id} ({len(changed)} file(s))",
        worker_id=worker_id,
        merged_sha=merged_w.get("merged_sha"),
        changed_count=len(changed),
    )
    return _emit({"ok": True, "status": "merged", "worker_id": worker_id, "changed_files": changed, "merged_sha": merged_w.get("merged_sha")})


def _reject_scope(
    run_dir: Path,
    project_dir: Path,
    worker_id: str,
    worker_wt: Path,
    worker_branch: str,
    violations: List[Dict[str, str]],
) -> int:
    _cleanup_worker_worktree(project_dir, worker_wt, worker_branch)

    def _mark_rejected(ledger: Dict[str, Any]):
        ledger["workers"][worker_id]["status"] = "scope_rejected"
        ledger["workers"][worker_id]["violations"] = violations
        ledger.get("active_leases", {}).pop(worker_id, None)
        sv = ledger.setdefault("scope_violations", [])
        for v in violations:
            sv.append({"ts": utc_now_iso(), "source": f"worker:{worker_id}", **v})
        return None, True

    _with_ledger(run_dir, _mark_rejected)
    append_event(
        run_dir,
        "scope_violation",
        f"REJECTED worker {worker_id} merge: {len(violations)} out-of-scope/denied file edit(s)",
        worker_id=worker_id,
        violations=violations,
    )
    return _emit(
        {
            "ok": False,
            "status": "scope_rejected",
            "worker_id": worker_id,
            "violations": violations,
            "error": "Worker touched forbidden or unleased paths; branch rejected and discarded.",
        },
        3,
    )


def cmd_blender_run(run_dir: Optional[Path], cmd: Sequence[str], max_slots: int) -> int:
    """
    Acquire one of `max_slots` (default 4) flock slots before executing headless
    Blender so parallel workers never exhaust RAM/GPU.
    """
    if not cmd:
        return _emit({"ok": False, "error": "No command provided after `--`."}, 1)

    sem_dir_raw = os.environ.get("WORKFLOW_WB_BLENDER_SEM")
    sem_dir = Path(sem_dir_raw) if sem_dir_raw else ((run_dir / "blender-sem") if run_dir else Path("/tmp/wb-blender-sem"))
    sem_dir.mkdir(parents=True, exist_ok=True)
    slots = max(1, min(8, int(max_slots)))

    acquired_fh = None
    while acquired_fh is None:
        for idx in range(slots):
            lock_file = sem_dir / f"slot-{idx}.lock"
            fh = open(lock_file, "a+", encoding="utf-8")
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired_fh = fh
                break
            except BlockingIOError:
                fh.close()
        if acquired_fh is None:
            time.sleep(0.25)

    try:
        env = os.environ.copy()
        env["WORKFLOW_WB_BLENDER_CPU_ONLY"] = "1"
        proc = subprocess.run(list(cmd), env=env)
        return proc.returncode
    finally:
        try:
            fcntl.flock(acquired_fh.fileno(), fcntl.LOCK_UN)
            acquired_fh.close()
        except OSError:
            pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="World Builder Worker Pool Dispatcher")
    parser.add_argument("--run-dir", default=None, help="Override WORKFLOW_WB_RUN_DIR")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Show timer, worker cap, active slots, and leases")

    p_led = sub.add_parser("ledger-update", help="Append progress note to ledger.json")
    p_led.add_argument("--note", required=True)

    p_sp = sub.add_parser("spawn", help="Spawn an isolated worktree worker (cap 8)")
    p_sp.add_argument("--id", required=True)
    p_sp.add_argument("--title", default="")
    p_sp.add_argument("--leases", required=True, help="Comma-separated disjoint repo-relative write leases")
    p_sp.add_argument("--prompt", required=True)
    p_sp.add_argument("--custom-cmd-json", default=None, help="Internal/testing override command JSON array")

    p_w = sub.add_parser("wait", help="Blocking event-driven wait for worker completion")
    p_w.add_argument("--ids", default=None, help="Comma-separated worker IDs (default: all active)")
    p_w.add_argument("--any", dest="any_mode", action="store_true", help="Return as soon as any worker finishes")
    p_w.add_argument("--timeout", type=int, default=300)

    p_m = sub.add_parser("merge", help="Scope-checked & lease-checked merge of a finished worker")
    p_m.add_argument("--id", required=True)

    p_bl = sub.add_parser("blender-run", help="Run headless Blender under max-4 CPU semaphore")
    p_bl.add_argument("--max-slots", type=int, default=DEFAULT_BLENDER_SEMAPHORE)
    p_bl.add_argument("cmd", nargs=argparse.REMAINDER)

    args = parser.parse_args(argv)

    if args.command == "blender-run":
        cmd = list(args.cmd)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        rd = Path(args.run_dir).resolve() if args.run_dir else (Path(os.environ["WORKFLOW_WB_RUN_DIR"]).resolve() if os.environ.get("WORKFLOW_WB_RUN_DIR") else None)
        return cmd_blender_run(rd, cmd, args.max_slots)

    run_dir = _resolve_run_dir(args.run_dir)
    if args.command == "status":
        return cmd_status(run_dir)
    if args.command == "ledger-update":
        return cmd_ledger_update(run_dir, args.note)
    if args.command == "spawn":
        return cmd_spawn(run_dir, args.id, args.title, args.leases, args.prompt, args.custom_cmd_json)
    if args.command == "wait":
        return cmd_wait(run_dir, args.ids, args.any_mode, args.timeout)
    if args.command == "merge":
        return cmd_merge(run_dir, args.id)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
