#!/usr/bin/env python3
"""World Builder: isolated worker dispatch, checked integration and CPU Blender slots."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from world_builder_common import (  # noqa: E402
    DEFAULT_BLENDER_SEMAPHORE,
    DEFAULT_LEAD_MODEL,
    DEFAULT_LEAD_PROVIDER,
    DEFAULT_LEAD_THINKING,
    MAX_WORKERS_CAP,
    PREVIEW_EXTS,
    _clean_pi_env,
    _run_git,
    append_event,
    atomic_write_json,
    check_scope_paths,
    normalize_rel_path,
    nonregular_paths,
    parse_iso,
    path_matches_rule,
    read_json_safe,
    utc_now_iso,
)

WORKER_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,47}")
ACTIVE = ("spawning", "running")
READY = "ready_to_merge"
BUILD_PHASES = ("building", "wrapping_up", "draining_workers")


class ClosedWindow(RuntimeError):
    pass


class IntegrationBusy(RuntimeError):
    pass


class ScopeError(RuntimeError):
    def __init__(self, violations):
        super().__init__("Worker requested or edited forbidden or unleased paths.")
        self.violations = violations


def _emit(payload: Dict[str, Any], exit_code: int = 0) -> int:
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return exit_code


def _event(run_dir, kind, message, **details):
    # Losing diagnostics must not roll back ledger bookkeeping after a Git/OS action.
    try:
        append_event(run_dir, kind, message, **details)
    except OSError:
        pass


def _literal(raw: str) -> Optional[str]:
    if not isinstance(raw, str) or re.search(r"[\x00-\x1f\x7f*?\[\]:]", raw):
        return None
    norm = normalize_rel_path(raw)
    if not norm or norm.split('/')[0].casefold() == 'version':
        return None
    if any(p in ('', '.', '..') or p.casefold() == '.git' or p != p.strip() for p in norm.split('/')):
        return None
    return norm


def leases_overlap(lease_a: str, lease_b: str) -> bool:
    """Literal leases cover the named path and its descendants, not sibling prefixes."""
    a = normalize_rel_path(lease_a)
    b = normalize_rel_path(lease_b)
    return not a or not b or a == b or a.startswith(b + '/') or b.startswith(a + '/')


def validate_leases_against_scope(
    leases: Sequence[str], allow_paths: Sequence[str], deny_paths: Sequence[str],
) -> Tuple[bool, List[str], List[Dict[str, str]]]:
    normalized = set()
    violations = []
    for raw in leases or ['']:
        norm = _literal(raw)
        if not norm or not allow_paths:
            violations.append({'path': str(raw), 'reason': 'unsafe_or_empty_lease'})
            continue
        scope = check_scope_paths([norm], allow_paths, deny_paths)
        if not scope['ok']:
            violations.extend(scope['violations'])
            continue
        for rule in deny_paths:
            # A lease cannot grant a whole subtree containing a denied child.
            rule = rule.replace('\\', '/')
            prefix = re.split(r'[*?\[]', rule, 1)[0]
            if prefix != rule and not prefix.endswith('/'):
                prefix = prefix.rpartition('/')[0]
            if leases_overlap(norm, prefix):
                violations.append({'path': raw, 'reason': f'overlaps_denied:{rule}'})
                break
        else:
            normalized.add(norm)
    return not violations, sorted(normalized), violations


def _window(run_dir, *, spawn=False, hard_ts=float('inf'), stop_event=None):
    """Read the actual clock and saved state under the ledger lock, not at CLI entry."""
    state = read_json_safe(run_dir / 'run-state.json') or {}
    now = time.time()
    deadline = min(hard_ts, parse_iso(state.get('hard_deadline_at')) or 0)
    if (state.get('status') != 'running' or state.get('phase') not in BUILD_PHASES
            or now >= deadline or state.get('hard_stopped') or (run_dir / 'hard-stop.signal').exists()
            or (stop_event is not None and stop_event.is_set())):
        raise ClosedWindow('Build phase has ended or hard cutoff reached.')
    if spawn and (state['phase'] != 'building' or state.get('wrapping_up')
                  or (run_dir / 'wrap-up.signal').exists() or now >= (parse_iso(state.get('soft_deadline_at')) or 0)):
        raise ClosedWindow('Soft wrap-up is active; do not spawn new workers.')
    return state, deadline


def _cap(state, cfg):
    return max(1, min(MAX_WORKERS_CAP, int(state.get('max_workers', MAX_WORKERS_CAP)),
                      int(cfg.get('max_workers_cap', MAX_WORKERS_CAP))))


def _wrapper_start(run_dir, wid, pid):
    """Linux process birth tick + session leader + wrapper identity, never PID alone."""
    if type(pid) is not int or pid <= 1 or not WORKER_ID_RE.fullmatch(wid):
        return None
    try:
        proc = Path('/proc') / str(pid)
        fields = (proc / 'stat').read_bytes().rsplit(b') ', 1)[1].split()
        if fields[0] == b'Z' or int(fields[2]) != pid or int(fields[3]) != pid:
            return None
        argv = (proc / 'cmdline').read_bytes().split(b'\0')
        if argv[1:3] != [b'-c', WRAPPER.encode()] or argv[4] != os.fsencode(run_dir / 'workers' / f'{wid}.exit.json'):
            return None
        return int(fields[19])
    except (OSError, IndexError, ValueError):
        return None


def _owns_process(run_dir, wid, w):
    start = w.get('pid_start')
    return type(start) is int and start == _wrapper_start(run_dir, wid, w.get('pid'))


def _release(ledger, wid, status, **details):
    w = ledger['workers'][wid]
    w.update(status=status, ended_at=w.get('ended_at') or utc_now_iso(), **details)
    ledger['active_leases'].pop(wid, None)


def _refresh_worker_liveness(run_dir: Path, ledger: dict) -> bool:
    changed = False
    for wid, w in ledger['workers'].items():
        if w.get('status') != 'running':
            if w.get('status') not in ('spawning', READY) and wid in ledger['active_leases']:
                del ledger['active_leases'][wid]
                changed = True
            continue
        if not WORKER_ID_RE.fullmatch(wid):
            _release(ledger, wid, 'failed', exit_code=-1)
            changed = True
            continue
        exit_file = run_dir / 'workers' / f'{wid}.exit.json'
        # A worker cannot make itself ready just by writing a success file early.
        if _owns_process(run_dir, wid, w):
            continue
        info = read_json_safe(exit_file)
        rc = info.get('exit_code') if isinstance(info, dict) else None
        rc = rc if type(rc) is int else -1
        if rc == 0:
            w.update(status=READY, exit_code=0, ended_at=info.get('ended_at') or utc_now_iso())
        else:
            _release(ledger, wid, 'failed', exit_code=rc)
        changed = True
        _event(run_dir, 'worker_completed' if rc == 0 else 'worker_failed',
               f'Worker {wid} exited with code {rc}', worker_id=wid, exit_code=rc)
    return changed


@contextmanager
def _ledger(run_dir: Path, *, refresh=True):
    """Serialize reservation, launch, integration and drain across CLI processes."""
    with (run_dir / '.ledger.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = run_dir / 'ledger.json'
        ledger = read_json_safe(path)
        if not isinstance(ledger, dict) or not all(isinstance(ledger.get(k), dict) for k in ('workers', 'active_leases')):
            raise ValueError('Missing or invalid worker ledger.')
        changed = refresh and _refresh_worker_liveness(run_dir, ledger)
        if changed:
            atomic_write_json(path, ledger)
        before = json.dumps(ledger)
        try:
            yield ledger
        finally:
            if json.dumps(ledger) != before:
                atomic_write_json(path, ledger)


def _resolve_run_dir(cli_run_dir: Optional[str]) -> Path:
    raw = cli_run_dir or os.environ.get('WORKFLOW_WB_RUN_DIR', '')
    if not raw:
        raise SystemExit('WORKFLOW_WB_RUN_DIR is not set and --run-dir was not passed.')
    p = Path(raw).resolve()
    if not p.is_dir():
        raise SystemExit(f'Run directory does not exist: {p}')
    return p


def cmd_status(run_dir: Path) -> int:
    with _ledger(run_dir) as ledger:
        state = read_json_safe(run_dir / 'run-state.json') or {}
        cap = _cap(state, read_json_safe(run_dir / 'config.json') or {})
        workers = ledger['workers']
        running = [wid for wid, w in workers.items() if w.get('status') in ACTIVE]
        soft = parse_iso(state.get('soft_deadline_at'))
        hard = parse_iso(state.get('hard_deadline_at'))
        now = time.time()
        try:
            _window(run_dir, spawn=True)
            wrapping = bool(ledger.get('draining'))
        except ClosedWindow:
            wrapping = True
        return _emit({
            'ok': True, 'run_id': state.get('run_id'), 'tag': state.get('tag'), 'wrapping_up': wrapping,
            'soft_remaining_sec': max(0, int(soft - now)) if soft else None,
            'hard_remaining_sec': max(0, int(hard - now)) if hard else None,
            'max_workers_cap': cap, 'active_worker_count': len(running),
            'available_slots': max(0, cap - len(running)), 'running_workers': running,
            'ready_to_merge': [wid for wid, w in workers.items() if w.get('status') == READY],
            'merged_workers': [wid for wid, w in workers.items() if w.get('status') == 'merged'],
            'failed_workers': [wid for wid, w in workers.items()
                               if w.get('status') in ('failed', 'scope_rejected', 'conflict-skipped', 'terminated_at_cutoff')],
            'active_leases': ledger['active_leases'], 'recent_notes': ledger.get('notes', [])[-10:],
        })


def cmd_ledger_update(run_dir: Path, note: str) -> int:
    text = (note or '').strip()
    if not text:
        return _emit({'ok': False, 'error': 'Note cannot be empty.'}, 1)
    entry = {'ts': utc_now_iso(), 'note': text}
    with _ledger(run_dir) as ledger:
        notes = ledger.setdefault('notes', [])
        notes.append(entry)
        del notes[:-200]
    _event(run_dir, 'ledger_note', text)
    return _emit({'ok': True, 'entry': entry})


def _worker_command(worker_id, title, leases, prompt, cfg):
    worker_prompt = (
        f"World Builder Worker `{worker_id}` — {title}\n"
        f"SUBAGENT MINIMAL CONTRACT:\n"
        f"- Task: {prompt}\n"
        f"- STRICT WRITE LEASES (edit ONLY inside these paths): {', '.join(leases)}\n"
        f"- Hard-denied paths (NEVER touch): VERSION, {', '.join(cfg.get('deny_paths', []))}\n"
        f"- Expand existing world detail/assets ONLY. No new systems, no C++, no specs/config/gate edits.\n"
        f"- If running headless Blender, invoke it via `python3 \"$WORKFLOW_WB_DISPATCHER\" blender-run -- <blender-cmd> --cpu`.\n"
        f"- NEVER run UE5 import/assembly (`run_ue_steps.py`); UE5 runs serialized after worker merges.\n"
        f"- Verify modified `.py`/`.json` locally and report paths and checks. Leave changes in this checkout. "
        f"Do not run Git commands, publish, delegate, or modify monitor files. The dispatcher owns commits."
    )
    return [shutil.which('pi') or 'pi', '-p', '--mode', 'json', '--no-session', '--no-approve', '--no-mcp',
            '--tools', 'read,grep,find,ls,bash,edit,write', '--exclude-tools', 'subagent',
            '--provider', str(cfg.get('provider') or DEFAULT_LEAD_PROVIDER),
            '--model', str(cfg.get('model') or DEFAULT_LEAD_MODEL),
            '--thinking', str(cfg.get('thinking') or DEFAULT_LEAD_THINKING), worker_prompt]


WRAPPER = '''import datetime, json, os, subprocess, sys
log_path, exit_path = sys.argv[1:3]
with open(log_path, 'a', encoding='utf-8') as log:
    try:
        rc = subprocess.call(sys.argv[3:], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    except OSError as exc:
        print(exc, file=log)
        rc = 127
with open(exit_path + '.tmp', 'w') as f:
    json.dump({'exit_code': rc, 'ended_at': datetime.datetime.now(datetime.timezone.utc).isoformat()}, f)
os.replace(exit_path + '.tmp', exit_path)
sys.exit(rc)
'''


def _launch_worker_wrapper(worker_cmd, worktree_dir, log_file, exit_file, env):
    return subprocess.Popen(
        [sys.executable, '-c', WRAPPER, str(log_file), str(exit_file), *worker_cmd],
        cwd=str(worktree_dir), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, env=env, start_new_session=True, close_fds=True,
    )


def _git(cwd, *args, timeout=30):
    rc, out, err = _run_git(cwd, list(args), timeout=timeout)
    if rc:
        raise RuntimeError(f'git {args[0]} failed ({rc}): {(err or out).strip()[:400]}')
    return out


def _head(path):
    sha = _git(path, 'rev-parse', '--verify', 'HEAD').strip()
    if not re.fullmatch(r'[0-9a-f]{40,64}', sha):
        raise RuntimeError('Invalid Git HEAD.')
    return sha


def _worker_paths(state, wid):
    if not WORKER_ID_RE.fullmatch(wid):
        raise ValueError('Invalid worker id.')
    short_run = re.sub(r'[^A-Za-z0-9._-]+', '-', str(state['run_id']))[-24:]
    path = Path(state['project_dir']).parent / f'wbw-{short_run}-{wid}'
    return path, f"{state['tag']}-w-{wid}"


def _check_checkout(project, wt, branch):
    if (wt.is_symlink() or wt.resolve() == project.resolve() or not (wt / '.git').is_file()
            or _git(wt, 'rev-parse', '--show-toplevel').rstrip('\n') != str(wt.resolve())
            or _git(wt, 'symbolic-ref', 'HEAD').strip() != f'refs/heads/{branch}'
            or _git(wt, 'rev-parse', '--path-format=absolute', '--git-common-dir') !=
               _git(project, 'rev-parse', '--path-format=absolute', '--git-common-dir')):
        raise RuntimeError(f'Unexpected worktree or branch: {wt}')


def _check_worker(state, wid, w):
    wt, branch = _worker_paths(state, wid)
    if (w.get('id') != wid or w.get('branch') != branch or w.get('worktree_path') != str(wt)
            or wt.resolve() == Path(state['worktree_path']).resolve()
            or w.get('worktree_inode') != wt.stat().st_ino):
        raise RuntimeError(f'Unrecognized worker checkout: {wid}')
    _check_checkout(Path(state['project_dir']), wt, branch)
    return wt


def _cleanup(state, wid, w):
    """Only remove the exact checkout we created, never a path supplied by a worker."""
    if not w.get('worktree_inode') or w.get('cleaned'):
        return
    try:
        wt = _check_worker(state, wid, w)
        project = Path(state['project_dir'])
        sha = _head(wt)
        _git(project, 'worktree', 'remove', '--force', str(wt), timeout=60)
        _git(project, 'update-ref', '-d', 'refs/heads/' + w['branch'], sha)
        w['cleaned'] = True
        w.pop('cleanup_error', None)
    except Exception as exc:
        w['cleanup_error'] = str(exc)


def _reserve(run_dir, ledger, wid, title, leases_csv):
    state, _ = _window(run_dir, spawn=True)
    if ledger.get('draining'):
        raise ClosedWindow('Worker pool is draining.')
    cfg = read_json_safe(run_dir / 'config.json') or {}
    ok, leases, violations = validate_leases_against_scope(
        leases_csv.split(','), cfg.get('allow_paths', []), cfg.get('deny_paths', []))
    if not ok:
        raise ScopeError(violations)
    workers = ledger['workers']
    if wid in workers:
        raise ValueError(f'Worker ID {wid} already exists.')
    cap = _cap(state, cfg)
    if sum(w.get('status') in ACTIVE for w in workers.values()) >= cap:
        raise ValueError(f'Worker cap reached ({cap}).')
    for other, held in ledger['active_leases'].items():
        if any(leases_overlap(a, b) for a in leases for b in held):
            raise ValueError(f'Write-lease conflict with worker {other}.')
    integration = Path(state['worktree_path'])
    _check_checkout(Path(state['project_dir']), integration, state['branch'])
    wt, branch = _worker_paths(state, wid)
    if wt.exists() or wt.is_symlink():
        raise ValueError(f'Worker destination already exists: {wt}')
    worker = dict(id=wid, title=title or wid, leases=leases, branch=branch, worktree_path=str(wt),
                  base_sha=_head(integration), status='spawning', started_at=utc_now_iso(),
                  ended_at=None, pid=None, exit_code=None, retries=0)
    workers[wid] = worker
    ledger['active_leases'][wid] = leases
    return state, cfg, worker


def _nested():
    return bool(os.environ.get('WORKFLOW_WB_WORKER_ID')) or os.environ.get('PI_SUB_AGENT_DEPTH') not in (None, '', '0')


def cmd_spawn(run_dir: Path, worker_id: str, title: str, leases_csv: str, prompt: str) -> int:
    if _nested() or not WORKER_ID_RE.fullmatch(worker_id or ''):
        return _emit({'ok': False, 'error': 'Nested spawn or invalid worker ID.'}, 1)
    wid = worker_id
    try:
        with _ledger(run_dir) as ledger:
            state, cfg, w = _reserve(run_dir, ledger, wid, title, leases_csv)
    except ScopeError as exc:
        with _ledger(run_dir) as ledger:
            for item in exc.violations:
                ledger.setdefault('scope_violations', []).append({'ts': utc_now_iso(), 'source': f'lease:{wid}', **item})
        _event(run_dir, 'scope_violation', str(exc), worker_id=wid, violations=exc.violations)
        return _emit({'ok': False, 'error': str(exc), 'violations': exc.violations}, 1)
    except ClosedWindow as exc:
        return _emit({'ok': False, 'wrapping_up': True, 'error': str(exc)}, 2)
    except Exception as exc:
        return _emit({'ok': False, 'error': str(exc)}, 1)

    proc = None
    try:
        wt = Path(w['worktree_path'])
        cmd = _worker_command(wid, w['title'], w['leases'], prompt, cfg)
        env = _clean_pi_env({
            'PI_SUB_AGENT_DEPTH': '1',
            'WORKFLOW_WB_RUN_DIR': str(run_dir), 'WORKFLOW_WB_DISPATCHER': str(Path(__file__).resolve()),
            'WORKFLOW_WB_BLENDER_SEM': str(run_dir / 'blender-sem'), 'WORKFLOW_WB_WORKER_ID': wid,
            'WORKFLOW_WB_WORKTREE': str(wt), 'WORKFLOW_WB_LEASES': ','.join(w['leases']),
        })
        _, end = _window(run_dir, spawn=True)
        _git(Path(state['project_dir']), 'worktree', 'add', '-b', w['branch'], str(wt), w['base_sha'],
             timeout=max(0.01, min(300, end - time.time())))
        w['worktree_inode'] = wt.stat().st_ino
        log_file = run_dir / 'workers' / f'{wid}.log'
        exit_file = log_file.with_suffix('.exit.json')
        exit_file.unlink(missing_ok=True)
        with _ledger(run_dir) as ledger:
            _window(run_dir, spawn=True)
            if ledger.get('draining') or ledger['workers'][wid]['status'] != 'spawning':
                raise ClosedWindow('Reservation cancelled.')
            proc = _launch_worker_wrapper(cmd, wt, log_file, exit_file, env)
            # CLI invocations exit immediately. Long-lived callers also reap their wrappers.
            threading.Thread(target=proc.wait, daemon=True).start()
            start = _wrapper_start(run_dir, wid, proc.pid)
            if start is None and not exit_file.is_file():
                raise RuntimeError('Could not verify wrapper process.')
            w.update(pid=proc.pid, pid_start=start, status='running')
            ledger['workers'][wid] = w
    except Exception as exc:
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)  # unreaped child we just created
            except ProcessLookupError:
                pass
            except OSError as stop_error:
                w['stop_error'] = str(stop_error)
        if not w.get('stop_error'):
            _cleanup(state, wid, w)
        with _ledger(run_dir, refresh=False) as ledger:
            ledger['workers'][wid] = w
            _release(ledger, wid, 'failed', error=str(exc), exit_code=-1)
        _event(run_dir, 'worker_failed', str(exc), worker_id=wid)
        return _emit({'ok': False, 'error': str(exc)}, 2 if isinstance(exc, ClosedWindow) else 1)
    _event(run_dir, 'worker_spawned', f'Spawned worker {wid}', worker_id=wid, leases=w['leases'], pid=proc.pid)
    return _emit({'ok': True, 'worker': w})


def cmd_wait(run_dir: Path, ids_csv: Optional[str], any_mode: bool, timeout_sec: int) -> int:
    tracked = [s.strip() for s in (ids_csv or '').split(',') if s.strip()]
    deadline = time.monotonic() + max(1, timeout_sec)
    while True:
        with _ledger(run_dir) as ledger:
            workers = ledger['workers']
            if not tracked:
                tracked = [wid for wid, w in workers.items() if w.get('status') in (*ACTIVE, READY)]
            statuses = {wid: workers[wid].get('status') for wid in tracked if wid in workers}
            running = [wid for wid, status in statuses.items() if status in ACTIVE]
            done = [wid for wid in statuses if wid not in running]
            try:
                _window(run_dir)
                closed = False
            except ClosedWindow:
                closed = True
        if closed or not running or (any_mode and done) or time.monotonic() >= deadline:
            return _emit({'ok': True, 'tracked': tracked, 'running': running, 'done': done, 'statuses': statuses,
                          'wrapping_up': closed or (run_dir / 'wrap-up.signal').exists(),
                          'timed_out': bool(running and (closed or time.monotonic() >= deadline))})
        time.sleep(0.25)


def _zpaths(output):
    if not output:
        return []
    if not output.endswith('\0'):
        raise RuntimeError('Incomplete Git path list.')
    return output[:-1].split('\0')


def _dirty(wt):
    # Disabling rename detection exposes deletions (the source) and additions separately.
    output = _git(wt, 'status', '--porcelain=v1', '--no-renames', '--untracked-files=all', '-z')
    rows = _zpaths(output)
    if any(len(row) < 4 or row[2] != ' ' or 'R' in row[:2] for row in rows):
        raise RuntimeError('Unexpected Git status record.')
    return [row[3:] for row in rows]


def _check_paths(paths, leases, cfg):
    paths = sorted(set(paths))
    violations = check_scope_paths(paths, cfg['allow_paths'], cfg.get('deny_paths', []))['violations']
    for p in paths:
        if not p or _literal(p) != p or not any(path_matches_rule(p, lease) for lease in leases):
            violations.append({'path': p, 'reason': 'unsafe_or_outside_worker_lease'})
    if violations:
        raise ScopeError(violations)
    return paths


def _changes(wt, base, tip, leases, cfg):
    if not re.fullmatch('[0-9a-f]{40,64}', base):
        raise RuntimeError('Invalid worker base.')
    _git(wt, 'merge-base', '--is-ancestor', base, tip)
    # Check intermediate commits too; rebase can replay a change later reverted.
    history = _git(wt, 'log', '--format=', '--name-only', '-z', '--no-renames',
                   '--diff-merges=first-parent', f'{base}..{tip}')
    _check_paths(_zpaths(history), leases, cfg)
    unsafe = nonregular_paths(wt, base, tip)
    if unsafe:
        raise ScopeError([{'path': p, 'reason': 'symlink_or_submodule'} for p in unsafe])
    diff = _git(wt, 'diff', '--no-renames', '--name-only', '-z', base, tip, '--')
    return _check_paths(_zpaths(diff), leases, cfg)


def _ignored_previews(wt, integration, leases, cfg):
    paths = _zpaths(_git(wt, 'ls-files', '--others', '--ignored', '--exclude-standard', '-z', '--', 'Saved/Previews/'))
    previews = _check_paths([p for p in paths if Path(p).suffix.lower() in PREVIEW_EXTS], leases, cfg)
    for p in previews:
        src, dest = wt / p, integration / p
        if (not src.is_file() or src.resolve() != src or dest.resolve() != dest or dest.exists()
                or not p.startswith('Saved/Previews/')):
            raise ScopeError([{'path': p, 'reason': 'unsafe_or_existing_preview'}])
    return previews


def _integrate(run_dir, state, w, leases, cfg, window):
    wid = w['id']
    wt = _check_worker(state, wid, w)
    integration = Path(state['worktree_path'])
    _check_checkout(Path(state['project_dir']), integration, state['branch'])
    if _dirty(integration):
        raise IntegrationBusy('Integration worktree is dirty; stop and report the blocker.')
    head = _head(integration)
    base = w['base_sha']
    _git(integration, 'merge-base', '--is-ancestor', base, head)
    gitdir = Path(_git(integration, 'rev-parse', '--absolute-git-dir').strip())
    if any((gitdir / name).exists() for name in ('MERGE_HEAD', 'CHERRY_PICK_HEAD', 'rebase-merge', 'rebase-apply')):
        raise IntegrationBusy('Integration worktree has an operation in progress.')
    dirty = _check_paths(_dirty(wt), leases, cfg)
    if dirty:
        _git(wt, 'add', '-A')
        _check_paths(_dirty(wt), leases, cfg)
        unsafe = nonregular_paths(wt, '--cached', 'HEAD')
        if unsafe:
            raise ScopeError([{'path': p, 'reason': 'symlink_or_submodule'} for p in unsafe])
        _git(wt, 'commit', '-m', f"world-builder({wid}): {w['title']}")
    if _dirty(wt):
        raise RuntimeError('Worker checkout is still dirty.')
    previews = _ignored_previews(wt, integration, leases, cfg)
    changed = []
    for attempt in range(2):
        tip = _head(wt)
        changed = _changes(wt, base, tip, leases, cfg)
        if not changed:
            break
        if _head(integration) != head or _dirty(integration):
            raise IntegrationBusy('Integration worktree changed during merge.')
        remaining = window()
        rc, out, err = _run_git(
            integration, ['merge', '--no-ff', '--no-commit', '--no-autostash', '--no-overwrite-ignore', tip],
            timeout=min(60, remaining))
        if not (gitdir / 'MERGE_HEAD').is_file():
            raise RuntimeError(f'Git merge did not prepare a merge: {(err or out)[:400]}')
        committed = False
        try:
            if rc == 0:
                # Inspect the actual merge result too (e.g. integration-side renames).
                staged = _git(integration, 'diff', '--cached', '--name-only', '-z', '--no-renames', head, '--')
                changed = _check_paths(_zpaths(staged), leases, cfg)
                _git(integration, 'commit', '-m', f"merge(world-builder): {wid} — {w['title']}",
                     timeout=min(60, window()))
                committed = True
                w['merged_sha'] = _head(integration)
                break
            if not _git(integration, 'ls-files', '-u', '-z'):
                raise RuntimeError(f'Git merge failed: {(err or out)[:400]}')
        finally:
            if not committed and (gitdir / 'MERGE_HEAD').is_file():
                _git(integration, 'merge', '--abort')
        if attempt:
            return 'conflict-skipped'
        w['retries'] = 1
        _event(run_dir, 'worker_conflict_retry', f'Rebasing worker {wid} once', worker_id=wid)
        rc, out, err = _run_git(wt, ['rebase', '--onto', head, base], timeout=min(60, window()))
        if rc:
            if _git(wt, 'ls-files', '-u', '-z'):
                _git(wt, 'rebase', '--abort')
                return 'conflict-skipped'
            raise RuntimeError(f'Git rebase failed: {(err or out)[:400]}')
        _check_worker(state, wid, w)
        if _dirty(wt):
            raise RuntimeError('Rebased worker checkout is dirty.')
        base = head
    if not w.get('merged_sha'):
        window()  # Includes a preview-only result with no Git commit.
    for p in previews:
        dest = integration / p
        if dest.resolve() != dest or (wt / p).resolve() != wt / p:
            raise RuntimeError(f'Unsafe preview destination: {p}')
        dest.parent.mkdir(parents=True, exist_ok=True)
        with (wt / p).open('rb') as src, dest.open('xb') as out:
            shutil.copyfileobj(src, out)
    w['changed_files'] = sorted(set(changed + previews))
    return 'merged' if previews or w.get('merged_sha') else 'noop'


def _merge_locked(run_dir, ledger, wid, hard_ts=float('inf'), stop_event=None):
    def window():
        _, deadline = _window(run_dir, hard_ts=hard_ts, stop_event=stop_event)
        return max(0.001, deadline - time.time())

    state, _ = _window(run_dir, hard_ts=hard_ts, stop_event=stop_event)
    w = ledger['workers'].get(wid)
    if not w or w.get('status') != READY:
        raise ValueError(f'Worker {wid} is not ready to merge.')
    try:
        if type(w.get('exit_code')) is not int or w['exit_code'] != 0 or w.get('id') != wid:
            raise ValueError('No successful worker exit recorded.')
        cfg = read_json_safe(run_dir / 'config.json') or {}
        ok, leases, violations = validate_leases_against_scope(
            w.get('leases', []), cfg.get('allow_paths', []), cfg.get('deny_paths', []))
        if not ok or leases != ledger['active_leases'].get(wid):
            raise ScopeError(violations or [{'path': wid, 'reason': 'missing_or_changed_lease'}])
        status = _integrate(run_dir, state, w, leases, cfg, window)
    except IntegrationBusy as exc:
        # Never reset an integration checkout while a merge is blocked.
        if not ledger.get('draining'):
            return dict(ok=False, worker_id=wid, status=READY, error=str(exc))
        status = 'failed'
        w['error'] = str(exc)
    except ScopeError as exc:
        status = 'scope_rejected'
        w.update(violations=exc.violations, error=str(exc))
        for v in exc.violations:
            ledger.setdefault('scope_violations', []).append({'ts': utc_now_iso(), 'source': f'worker:{wid}', **v})
    except Exception as exc:
        status = 'terminated_at_cutoff' if isinstance(exc, ClosedWindow) else 'failed'
        w['error'] = str(exc)
    _release(ledger, wid, status)
    _cleanup(state, wid, w)
    event = 'scope_violation' if status == 'scope_rejected' else 'worker_' + status.replace('-', '_')
    result = {key: w[key] for key in ('changed_files', 'merged_sha', 'violations', 'error', 'cleanup_error') if key in w}
    _event(run_dir, event, f'Worker {wid}: {status}', worker_id=wid, **result)
    return dict(ok=status in ('merged', 'noop'), worker_id=wid, status=status, **result)


def cmd_merge(run_dir: Path, worker_id: str) -> int:
    try:
        with _ledger(run_dir) as ledger:
            if ledger.get('draining') or _nested():
                raise ValueError('Only the active lead can merge workers.')
            result = _merge_locked(run_dir, ledger, worker_id)
    except Exception as exc:
        return _emit({'ok': False, 'error': str(exc)}, 1)
    return _emit(result, 0 if result['ok'] else 3 if result['status'] == 'scope_rejected' else 1)


def drain_workers(run_dir: Path, hard_ts: float, stop_event) -> None:
    """Close admission, integrate successful results until cutoff, then retire the pool.

    Caller supplies an absolute Unix deadline and a threading.Event. The ledger is
    authoritative; the manager can sync it once this function returns.
    """
    try:
        while True:
            with _ledger(run_dir) as ledger:
                ledger['draining'] = True
                _window(run_dir, hard_ts=hard_ts, stop_event=stop_event)
                workers = ledger['workers']
                ready = next((wid for wid, w in workers.items() if w.get('status') == READY), None)
                if ready is not None:
                    _merge_locked(run_dir, ledger, ready, hard_ts, stop_event)
                    continue
                # A reservation has no running child. Its launch path observes
                # `draining` under this same lock and cleans up its own checkout.
                if not any(w.get('status') == 'running' for w in workers.values()):
                    return
            stop_event.wait(max(0, min(0.2, hard_ts - time.time())))
    except ClosedWindow:
        pass
    finally:
        with _ledger(run_dir, refresh=False) as ledger:
            ledger['draining'] = True
            state = read_json_safe(run_dir / 'run-state.json') or {}
            for wid, w in ledger['workers'].items():
                if w.get('status') in (*ACTIVE, READY):
                    if _owns_process(run_dir, wid, w):
                        try:
                            os.killpg(w['pid'], signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        except OSError as exc:
                            w['stop_error'] = str(exc)
                    _release(ledger, wid, 'terminated_at_cutoff')
                    _event(run_dir, 'worker_terminated', f'Stopped worker {wid}', worker_id=wid)
            ledger['active_leases'].clear()
            for wid, w in ledger['workers'].items():
                if not w.get('stop_error'):
                    _cleanup(state, wid, w)


def cmd_blender_run(run_dir: Optional[Path], cmd: Sequence[str], max_slots: int) -> int:
    if not cmd:
        return _emit({'ok': False, 'error': 'No command provided after `--`.'}, 1)
    cfg = read_json_safe(run_dir / 'config.json') if run_dir else {}
    if not isinstance(cfg, dict):
        return _emit({'ok': False, 'error': 'Invalid run configuration.'}, 1)
    slots = max(1, min(4, max_slots, int(cfg.get('blender_max_concurrent', DEFAULT_BLENDER_SEMAPHORE))))
    sem_dir = run_dir / 'blender-sem' if run_dir else Path(os.environ.get('WORKFLOW_WB_BLENDER_SEM', '/tmp/wb-blender-sem'))
    sem_dir.mkdir(parents=True, exist_ok=True)
    if any(re.search(r'(?i)(?:^|[=+])(gpu|cuda|optix|hip|metal|oneapi)(?:$|[+])', arg.lstrip('-')) for arg in cmd):
        return _emit({'ok': False, 'error': 'Blender must use CPU only.'}, 1)
    cmd = list(cmd)
    if Path(cmd[0]).name.lower() in ('blender', 'blender.exe') and '--cycles-device' not in cmd:
        if '--' not in cmd:
            cmd.append('--')
        cmd.extend(['--cycles-device', 'CPU'])
    env = dict(os.environ, WORKFLOW_WB_BLENDER_CPU_ONLY='1', CUDA_VISIBLE_DEVICES='', HIP_VISIBLE_DEVICES='')
    while True:
        for idx in range(slots):
            with (sem_dir / f'slot-{idx}.lock').open('a+') as fh:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                return subprocess.run(cmd, env=env).returncode
        time.sleep(0.25)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description='World Builder Worker Pool Dispatcher')
    parser.add_argument('--run-dir', default=None, help='Override WORKFLOW_WB_RUN_DIR')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('status', help='Show timer, worker cap, active slots, and leases')
    p_led = sub.add_parser('ledger-update', help='Append progress note to ledger.json')
    p_led.add_argument('--note', required=True)
    p_sp = sub.add_parser('spawn', help='Spawn an isolated worktree worker (cap 8)')
    p_sp.add_argument('--id', required=True)
    p_sp.add_argument('--title', default='')
    p_sp.add_argument('--leases', required=True, help='Comma-separated literal repo-relative write leases')
    p_sp.add_argument('--prompt', required=True)
    p_w = sub.add_parser('wait', help='Wait for worker completion')
    p_w.add_argument('--ids', default=None)
    p_w.add_argument('--any', dest='any_mode', action='store_true')
    p_w.add_argument('--timeout', type=int, default=300)
    p_m = sub.add_parser('merge', help='Scope-checked & lease-checked merge of a finished worker')
    p_m.add_argument('--id', required=True)
    p_bl = sub.add_parser('blender-run', help='Run headless Blender under max-4 CPU semaphore')
    p_bl.add_argument('--max-slots', type=int, default=DEFAULT_BLENDER_SEMAPHORE)
    p_bl.add_argument('cmd', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.command == 'blender-run':
        cmd = list(args.cmd)
        if cmd and cmd[0] == '--':
            cmd = cmd[1:]
        raw = args.run_dir or os.environ.get('WORKFLOW_WB_RUN_DIR')
        return cmd_blender_run(Path(raw).resolve() if raw else None, cmd, args.max_slots)
    run_dir = _resolve_run_dir(args.run_dir)
    if args.command == 'status':
        return cmd_status(run_dir)
    if args.command == 'ledger-update':
        return cmd_ledger_update(run_dir, args.note)
    if args.command == 'spawn':
        return cmd_spawn(run_dir, args.id, args.title, args.leases, args.prompt)
    if args.command == 'wait':
        return cmd_wait(run_dir, args.ids, args.any_mode, args.timeout)
    if args.command == 'merge':
        return cmd_merge(run_dir, args.id)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
