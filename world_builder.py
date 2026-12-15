#!/usr/bin/env python3
"""Manual World Builder runs. The supervisor owns the timer even if the HTTP server restarts."""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

if os.name == 'posix':
    import fcntl

from world_builder_common import (
    APP_DIR, DEFAULT_DURATION_SEC, DEFAULT_WORKERS_CAP, DEV_BRANCH_RE, DISPATCHER_SCRIPT,
    MAX_DURATION_SEC, MAX_WORKERS_CAP, MIN_DURATION_SEC, MIN_WORKERS_CAP, PREVIEW_EXTS, TAG_RE,
    TWOM_ALLOW_PATHS, TWOM_DENY_PATHS, _clean_pi_env, append_event, atomic_write_json,
    check_scope_paths, compute_two_stage_timings, dirty_paths, git, git_common_dir, head, iso_time,
    load_world_builder_config, normalize_rel_path, parse_iso, profile_file, read_events,
    read_json_safe, tail, utc_now_iso, zpaths,
)
from world_builder_audits import (
    AuditPipeline, archive_previews, check_identity, collect_worktree_previews,
    render_report_markdown, stop_group,
)

__all__ = [
    'DEFAULT_DURATION_SEC', 'DEFAULT_WORKERS_CAP', 'DEV_BRANCH_RE', 'MAX_DURATION_SEC',
    'MAX_WORKERS_CAP', 'MIN_DURATION_SEC', 'MIN_WORKERS_CAP', 'TWOM_ALLOW_PATHS',
    'TWOM_DENY_PATHS', 'WORLD_BUILDER_MANAGER', 'WorldBuilderManager', 'check_scope_paths',
    'check_world_builder_guard', 'compute_next_worldbuild_tag', 'compute_two_stage_timings',
    'list_world_builder_runs', 'load_world_builder_config', 'load_world_builder_run',
    'read_events', 'world_builder_root',
]

MAX_LEAD_AUTO_RESUMES = 3
STALL_SECONDS = 600
BUILD_PHASES = ('starting', 'building', 'wrapping_up', 'draining_workers')
STAGES = ('scope_diff', 'ue_import', 'validators', 'autofix', 'code_review', 'art_audit', 'perf_audit')
VERSION_RE = re.compile(r'v?(\d+)\.(\d+)\.(\d+)')


def compute_next_worldbuild_tag(project_dir: Path, base_branch='main', *, base_sha=None) -> dict:
    """Do not consider HEAD, unrelated releases or a dirty working copy when selecting the base."""
    sha = base_sha or head(project_dir, 'refs/heads/' + base_branch)
    candidates = []
    tags = git(project_dir, 'tag', '--merged', sha, '--list', 'v*')
    for tag in tags.splitlines():
        match = VERSION_RE.fullmatch(tag)
        if match:
            candidates.append(tuple(map(int, match.groups())))
    entry = git(project_dir, 'ls-tree', sha, '--', 'VERSION')
    if entry:
        if not entry.startswith(('100644 blob ', '100755 blob ')):
            raise RuntimeError('VERSION is not a regular file on the release branch')
        value = git(project_dir, 'show', sha + ':VERSION').strip()
        version = VERSION_RE.fullmatch(value)
        if version:
            candidates.append(tuple(map(int, version.groups())))
        elif not TAG_RE.fullmatch('v' + value.removeprefix('v')):
            raise RuntimeError('VERSION on the release branch is not a released version')
    if not candidates:
        raise RuntimeError('No released version on the base branch (expected VERSION or a merged vX.Y.Z tag)')
    major, minor, patch = max(candidates)
    stem = f'v{major}.{minor}.{patch + 1}-worldbuild'
    refs = git(project_dir, 'for-each-ref', '--format=%(refname)', 'refs/heads', 'refs/remotes', 'refs/tags')
    # :short becomes ambiguous once a tag and branch have the same spelling.
    used = {ref.rsplit('/', 1)[-1] for ref in refs.splitlines()}
    tag, index = stem, 1
    while tag in used:
        index += 1
        tag = f'{stem}.{index}'
    return dict(base_version=f'v{major}.{minor}.{patch}', next_tag=tag, next_version_file=tag[1:], repeat_index=index)


def check_world_builder_guard(project_dir: Path, orch_dir: Path, *, active_wb_run=None,
                              release_pipeline_active=False, open_dev_prs=None, pr_check_error='', cfg=None) -> dict:
    cfg = cfg or load_world_builder_config(project_dir)
    base = cfg['base_branch']
    hard, soft = [], []
    if not sys.platform.startswith('linux') or not Path('/proc/self/stat').is_file():
        hard.append('World Builder requires Linux or WSL with /proc for safe worker supervision.')
    if active_wb_run and active_wb_run.get('status') == 'running':
        hard.append(f"World Builder {active_wb_run.get('run_id')} already owns this repository.")
    if release_pipeline_active:
        hard.append('Release Pipeline is active on this repository.')
    if pr_check_error:
        hard.append(f'Cannot verify open development PRs: {pr_check_error}')
    for pr in open_dev_prs or []:
        branch = str(pr.get('headRefName') or pr.get('branch') or '')
        if DEV_BRANCH_RE.match(branch):
            soft.append(f"Open development PR #{pr.get('number', '?')} ({branch}).")
    sha = current = ''
    info = dict(next_tag=None, base_version=None)
    try:
        sha = head(project_dir, 'refs/heads/' + base)
        info = compute_next_worldbuild_tag(project_dir, base, base_sha=sha)
        current = git(project_dir, 'rev-parse', '--abbrev-ref', 'HEAD').strip()
        if current != base:
            soft.append(f"Checkout is on '{current}'; the run will use '{base}' only.")
        if DEV_BRANCH_RE.match(base):
            hard.append('Cannot use a development branch as a released baseline.')
        remote_ref = f'refs/remotes/origin/{base}'
        if git(project_dir, 'for-each-ref', '--format=%(refname)', remote_ref).strip():
            if head(project_dir, remote_ref) != sha:
                soft.append(f'{base} and origin/{base} differ. Synchronize the released branch first.')
        # Ignore only our own untracked logs, never modified tracked files in the same folder.
        records = zpaths(git(project_dir, 'status', '--porcelain=v1', '-z', '--no-renames', '-uall'))
        artifact_root = world_builder_root(orch_dir).resolve()
        changes = [row for row in records if not (row.startswith('?? ') and
                   (project_dir / row[3:]).resolve().is_relative_to(artifact_root))]
        if changes:
            soft.append(f'Checkout has {len(changes)} uncommitted change(s).')
    except (RuntimeError, OSError) as exc:
        hard.append(f'Could not verify released {base}: {exc}')
    return dict(allowed=not hard and not soft, can_override=bool(soft and not hard), hard_blocks=hard,
                soft_blocks=soft, reasons=hard + soft, base_branch=base, base_sha=sha, current_branch=current, **info)


def world_builder_root(orch_dir: Path) -> Path:
    return orch_dir / 'world-builder'


def load_world_builder_run(orch_dir: Path, run_id: str) -> dict | None:
    if not isinstance(run_id, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,254}', run_id) or '..' in run_id:
        return None
    root = world_builder_root(orch_dir)
    path = root / run_id
    if root.is_symlink() or path.is_symlink():
        return None
    data = read_json_safe(path / 'run-state.json')
    if not isinstance(data, dict) or data.get('run_id') != run_id:
        return None
    if data.get('run_dir') != str(path.resolve()) or data.get('orch_dir') != str(orch_dir.resolve()):
        return None
    return data


def list_world_builder_runs(orch_dir: Path, limit=25, project_dir=None) -> list[dict]:
    root = world_builder_root(orch_dir)
    if not root.is_dir() or root.is_symlink():
        return []
    states = []
    for entry in root.iterdir():
        state = load_world_builder_run(orch_dir, entry.name)
        if state and (not project_dir or state.get('project_dir') == str(project_dir.resolve())):
            states.append(state)
    return sorted(states, key=lambda r: r['started_at'], reverse=True)[:limit]


def _log_targets(run_dir: Path) -> list[str]:
    targets = ['lead']
    for folder, prefix in [('workers', 'worker'), ('audits', 'audit')]:
        directory = run_dir / folder
        if not directory.is_symlink():
            targets.extend(f'{prefix}:{p.stem}' for p in sorted(directory.glob('*.log'))
                           if p.is_file() and not p.is_symlink() and re.fullmatch(r'[\w.-]+', p.stem))
    return targets


def _save(run_dir, state):
    state['updated_at'] = utc_now_iso()
    atomic_write_json(run_dir / 'run-state.json', state)


def _sync_ledger(run_dir, state):
    ledger = read_json_safe(run_dir / 'ledger.json')
    if not isinstance(ledger, dict) or not isinstance(ledger.get('workers'), dict):
        raise RuntimeError('Worker ledger missing or invalid')
    state['workers'] = ledger['workers']
    state['scope_violations'] = list(ledger.get('scope_violations', []))


def _lock_path(project_dir: Path) -> Path:
    return git_common_dir(project_dir) / 'awm-world-builder.lock'


def _active_run(project_dir: Path) -> dict | None:
    # The supervisor inherits the open file description. No PID guessing or stale locks on restart.
    path = _lock_path(project_dir)
    if os.name != 'posix' or not path.is_file() or path.is_symlink():
        return None
    with path.open('rb') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return None
        except BlockingIOError:
            folder = Path(os.fsdecode(stream.read()))
            if folder.is_absolute() and folder.parent.name == 'world-builder':
                state = load_world_builder_run(folder.parent.parent, folder.name)
                if state and state.get('status') == 'running':
                    return state
            return {'status': 'running', 'run_id': 'initializing', 'phase': 'starting'}


def _acquire_project(project):
    path = _lock_path(project)
    if path.is_symlink():
        raise ValueError('Invalid repository lock path')
    lock = path.open('a+b')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock.truncate(0)
        return lock
    except Exception:
        lock.close()
        raise


class RunControl:
    """File signals survive dashboard restarts and never race a run-state.json writer."""

    def __init__(self, root: Path):
        self.root = root

    def is_set(self):
        return self.cancelled() or (self.root / 'hard-stop.signal').exists()

    def wrapping(self):
        return self.is_set() or (self.root / 'wrap-up.signal').exists()

    def cancelled(self):
        return (self.root / 'cancel.signal').exists()

    def wait(self, seconds):
        end = time.monotonic() + seconds
        while not self.is_set() and time.monotonic() < end:
            time.sleep(max(0, min(.2, end - time.monotonic())))
        return self.is_set()

    @contextlib.contextmanager
    def hardware(self):
        # Serialized across supervisor processes, not merely within a dashboard thread.
        folder = Path.home() / '.cache/agent-workflow-monitor'
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / 'world-builder-ue.lock').open('a') as lock:
            while not self.cancelled():
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    time.sleep(.25)
                    continue
                yield
                return
            raise InterruptedError('Cancelled waiting for hardware')


def _lead_command(wt, state, cfg, resume):
    role = profile_file(wt, 'world-builder')
    root = Path(state['run_dir'])
    spec = role.parents[1] / 'agents/world-builder.md'
    if not spec.is_file():
        spec = wt / 'agents/world-builder.md'
    if not spec.is_file():
        spec = Path(os.environ.get('PI_PROFILE_SWITCH_DIR') or Path.home() / '.pi-profile-switch') / 'agents/world-builder.md'
    if not spec.is_file():
        raise ValueError('Missing World Builder role specification')
    brief = state['focus_brief'] or 'Survey the existing art direction, layout and assets for useful detail gaps.'
    prompt = (
        f"{'Resume' if resume else 'Start'} World Builder {state['tag']}. Read {spec} and {root / 'ledger.json'} "
        'and use python3 "$WORKFLOW_WB_DISPATCHER" status first. Use only that dispatcher for operations. '
        'Coordinate detail-only work, never edit the integration tree or use Git directly. '
        f"Use zero to {state['max_workers']} disjoint workers as useful, never a quota. "
        f"Allowed worker paths: {', '.join(p for p in cfg['allow_paths'] if p != 'VERSION')}. "
        f"Forbidden: VERSION, {', '.join(cfg['deny_paths'])}. No new systems or UE imports. "
        f"Stop spawning at {state['soft_deadline_at']} or earlier on wrap-up. Wait and merge checked work "
        f"before {state['hard_deadline_at']}. Use ledger-update for progress and blockers. "
        'When all useful work is finished or blocked, record why in the ledger and end your final response '
        'with the standalone line WB_COMPLETE.\nFocus (subject to these limits): ' + brief
    )
    return ['pi-profile', 'world-builder', '--', '-p', '--approve', '--no-mcp', '--exclude-tools', 'subagent',
            '--session', str(root / 'lead-session.jsonl'), '--provider', cfg['provider'], '--model', cfg['model'],
            '--thinking', cfg['thinking'], prompt]


def _build(root, state, cfg, control):
    soft, hard = parse_iso(state['soft_deadline_at']), parse_iso(state['hard_deadline_at'])
    wt = Path(state['worktree_path'])
    env = _clean_pi_env(dict(WORKFLOW_WB_RUN_DIR=root, WORKFLOW_WB_DISPATCHER=DISPATCHER_SCRIPT,
                             WORKFLOW_WB_MAX_WORKERS=state['max_workers'], WORKFLOW_WB_WORKTREE=wt,
                             WORKFLOW_WB_BLENDER_SEM=root / 'blender-sem', WORKFLOW_WB_TAG=state['tag']))
    log = root / 'lead.log'
    for attempt in range(MAX_LEAD_AUTO_RESUMES + 1):
        if control.wrapping() or time.time() >= soft:
            return
        cmd = _lead_command(wt, state, cfg, attempt > 0)
        state['lead_resumes'] = attempt
        _save(root, state)
        append_event(root, 'lead_resumed' if attempt else 'lead_started', f'Lead attempt {attempt + 1}')
        with log.open('a', encoding='utf-8') as stream:
            stream.write(f'\n=== LEAD ATTEMPT {attempt + 1} ({utc_now_iso()}) ===\n')
            stream.flush()
            proc = subprocess.Popen(cmd, cwd=wt, env=env, stdin=subprocess.DEVNULL, stdout=stream,
                                    stderr=subprocess.STDOUT, start_new_session=True)
            stalled = False
            progress = time.monotonic()
            last_activity = None
            try:
                while proc.poll() is None:
                    now = time.time()
                    if now >= hard or control.is_set():
                        state['hard_stopped'] = True
                        (root / 'hard-stop.signal').touch()
                        append_event(root, 'hard_cutoff', 'Stopping build processes at cutoff')
                        stop_group(proc, grace=0)
                        return
                    if not state['wrapping_up'] and (now >= soft or control.wrapping()):
                        state.update(wrapping_up=True, phase='wrapping_up')
                        (root / 'wrap-up.signal').touch()
                        append_event(root, 'soft_wrap_up', 'No new dispatches; draining active work')
                    _sync_ledger(root, state)
                    activity = tuple(p.stat().st_mtime_ns for p in (root / 'ledger.json', root / 'lead-session.jsonl',
                                                                   log, *(root / 'workers').glob('*.log')) if p.is_file())
                    if last_activity != activity:
                        last_activity, progress = activity, time.monotonic()
                    elif time.monotonic() - progress >= STALL_SECONDS:
                        stalled = True
                        append_event(root, 'lead_stalled', 'No session, ledger or worker activity for ten minutes')
                        break
                    _save(root, state)
                    control.wait(min(1, hard - now))
            finally:
                stop_group(proc, grace=min(2, max(0, hard - time.time())))
        rc = proc.returncode
        state['lead_exit_code'] = rc
        append_event(root, 'lead_exit', f'Lead exit {rc}', exit_code=rc)
        if control.is_set() or time.time() >= hard:
            return
        complete = tail(log, 4096).strip().splitlines()[-1:] == ['WB_COMPLETE']
        if rc == 0 and (complete or control.wrapping() or time.time() >= soft):
            return
        if control.wrapping() or soft - time.time() <= 120 or attempt >= MAX_LEAD_AUTO_RESUMES:
            raise RuntimeError('Lead stalled' if stalled else f'Lead exited without completing the run (exit {rc})')
        append_event(root, 'lead_early_exit', 'Resuming the existing session without extending its deadline')
        control.wait(2)


def _restore_checkpoint(root, state, cfg):
    wt = check_identity(state)
    dirty = dirty_paths(wt)
    if dirty:
        result = check_scope_paths(dirty, cfg['allow_paths'], cfg['deny_paths'])
        if 'VERSION' in dirty:
            result['violations'].append({'path': 'VERSION', 'reason': 'monitor_only'})
        # Only the owned, disposable integration tree is restored. This includes the index.
        git(wt, 'reset', '--hard', 'HEAD')
        git(wt, 'clean', '-fd')
        append_event(root, 'dirty_state_cleaned', 'Restored the last checkpoint', paths=dirty)
        if result['violations']:
            state['scope_violations'].extend(result['violations'])
            append_event(root, 'scope_violation', 'Uncommitted forbidden changes', violations=result['violations'])
            raise RuntimeError('Integration checkout had unauthorized edits')
        if dirty_paths(wt):
            raise RuntimeError('Integration checkout is still dirty')


def _finish(root, state, cfg, data, status, error=''):
    state.update(status=status, phase=status, error=error or None, ended_at=utc_now_iso())
    for key, check in state['audits'].items():
        if check['status'] in ('pending', 'running'):
            check.update(status='skipped', summary='Not reached')
    state['log_targets'] = _log_targets(root)
    previews = read_json_safe(root / 'previews.json', [])
    if not data:
        data = read_json_safe(root / 'asset-delta.json', {})
    try:
        report = render_report_markdown(state, data, previews)
        (root / 'REPORT.md').write_text(report, encoding='utf-8')
        append_event(root, 'run_' + status, error or f"{state['tag']} {status}")
    finally:
        _save(root, state)


def _supervise(root: Path, lead_runner=None):
    from world_builder_dispatch import drain_workers

    state = read_json_safe(root / 'run-state.json')
    cfg = read_json_safe(root / 'config.json')
    control = RunControl(root)
    hard = parse_iso(state['hard_deadline_at'])
    data = None
    try:
        state['phase'] = 'building'
        _save(root, state)
        try:
            if lead_runner is None:
                _build(root, state, cfg, control)
            elif lead_runner(Path(state['worktree_path']), state):
                raise RuntimeError('Lead failed')
        except BaseException:
            drain_workers(root, 0, control)
            _sync_ledger(root, state)
            raise
        state.update(phase='draining_workers', wrapping_up=True)
        _save(root, state)
        drain_workers(root, hard, control)
        _sync_ledger(root, state)
        state['hard_stopped'] = control.is_set() or time.time() >= hard
        if any(w.get('stop_error') for w in state['workers'].values()):
            raise RuntimeError('A worker could not be stopped; integration blocked')
        _restore_checkpoint(root, state, cfg)
        if control.cancelled():
            raise InterruptedError('Stopped by user; audits skipped')
        pipeline = AuditPipeline(root, state, cfg, lambda: _save(root, state), control.hardware, control.cancelled)
        data = pipeline.run()
        state['phase'] = 'finalizing'
        _save(root, state)
        wt = check_identity(state)
        archive_previews(root, wt, cfg)
        if control.cancelled():
            raise InterruptedError('Cancelled before publication')
        if (dirty_paths(wt) or head(wt) != data['head_sha'] or not data['scope']['ok']
                or any(a['status'] not in ('passed', 'skipped') for a in state['audits'].values())):
            raise RuntimeError('Final checkout does not match the verified audit result')
        state['audited_sha'] = data['head_sha']
        git(wt, 'tag', '-a', state['tag'], '-m', f"World Builder {state['run_id']}", data['head_sha'])
        state['local_tag_created'] = True
        append_event(root, 'tag_created', f"Created local tag {state['tag']}", sha=data['head_sha'])
        _finish(root, state, cfg, data, 'completed')
    except Exception as exc:
        with contextlib.suppress(OSError, RuntimeError, ValueError):
            if not (root / 'previews.json').is_file():
                archive_previews(root, check_identity(state), cfg)
        _finish(root, state, cfg, data, 'stopped' if isinstance(exc, InterruptedError) else 'failed', str(exc) or repr(exc))


def _reap(proc, root):
    rc = proc.wait()
    state = read_json_safe(root / 'run-state.json')
    if state and state['status'] == 'running':
        _finish(root, state, {}, None, 'failed', f'Supervisor exited unexpectedly ({rc}); inspect supervisor.log')


def _launch(root, lock, lead_runner):
    if lead_runner is not None:
        # Inject a local runner only from Python tests, never via the HTTP or dispatcher APIs.
        def run():
            with lock:
                _supervise(root, lead_runner)
        threading.Thread(target=run, daemon=True).start()
        return
    with (root / 'supervisor.log').open('a') as log:
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--supervise', str(root)],
                                pass_fds=(lock.fileno(),), cwd=APP_DIR, env=_clean_pi_env(),
                                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    lock.close()  # The inherited flock lives until the supervisor exits, including post-run audits.
    threading.Thread(target=_reap, args=(proc, root), daemon=True).start()


class WorldBuilderManager:
    def get_active_run(self, project_dir):
        return _active_run(project_dir)

    def is_running(self, project_dir):
        return self.get_active_run(project_dir) is not None

    def start_run(self, project_dir, orch_dir, *, duration_sec=DEFAULT_DURATION_SEC,
                  max_workers=DEFAULT_WORKERS_CAP, focus_brief='', include_perf_audit=False,
                  override_guard=False, release_pipeline_active=False, open_dev_prs=None,
                  pr_check_error='', dry_run_runner=None):
        project_dir, orch_dir = project_dir.resolve(), orch_dir.resolve()
        cfg = load_world_builder_config(project_dir)
        guard = check_world_builder_guard(project_dir, orch_dir, active_wb_run=self.get_active_run(project_dir),
                                          release_pipeline_active=release_pipeline_active, open_dev_prs=open_dev_prs,
                                          pr_check_error=pr_check_error, cfg=cfg)
        if guard['hard_blocks'] or (guard['soft_blocks'] and not override_guard):
            return 409, dict(ok=False, error=' '.join(guard['reasons']), guard=guard)
        if include_perf_audit and (not cfg['package_cmd'] or not cfg['perf_profile_cmd']):
            return 400, dict(ok=False, error='Configure both package_cmd and perf_profile_cmd for performance review.')
        if dry_run_runner is None and (not shutil.which('pi-profile') or not shutil.which('pi')):
            return 400, dict(ok=False, error='Install Pi and pi-profile-switch before starting World Builder.')
        if world_builder_root(orch_dir).is_symlink():
            return 400, dict(ok=False, error='Refusing a symlinked run directory')
        try:
            lock = _acquire_project(project_dir)
        except BlockingIOError:
            return 409, dict(ok=False, error='World Builder already owns this repository.')
        tag = guard['next_tag']
        run_id = f"{tag}-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{secrets.token_hex(4)}"
        root = world_builder_root(orch_dir) / run_id
        name = re.sub('[^a-zA-Z0-9._-]', '-', project_dir.name)
        wt = project_dir.parent / f'wb-{name}-{tag}'
        created = False
        try:
            if wt.exists() or wt.is_symlink():
                raise RuntimeError(f'Integration destination already exists: {wt}')
            if head(project_dir, 'refs/heads/' + guard['base_branch']) != guard['base_sha']:
                raise RuntimeError('Released branch changed during launch; refresh and retry')
            root.mkdir(parents=True, mode=0o700)
            lock.write(os.fsencode(root))
            lock.flush()
            for subdir in ('workers', 'audits', 'blender-sem'):
                (root / subdir).mkdir()
            git(project_dir, 'worktree', 'add', '-b', tag, str(wt), guard['base_sha'], timeout=300)
            created = True
            if dry_run_runner is None:
                for role in ('world-builder', 'art-auditor', 'code-reviewer'):
                    profile_file(wt, role)
                if include_perf_audit:
                    profile_file(wt, 'performance-auditor')
            if (wt / 'VERSION').is_symlink() or dirty_paths(wt):
                raise RuntimeError('Cannot initialize a dirty or linked VERSION checkout')
            (wt / 'VERSION').write_text(guard['next_version_file'] + '\n', encoding='utf-8')
            git(wt, 'add', '--', 'VERSION')
            git(wt, 'commit', '-m', f'chore(world-builder): initialize {tag} baseline')
            initial_sha = head(wt)
            if dirty_paths(wt) or git(wt, 'diff', '--name-only', '-z', guard['base_sha'], initial_sha) != 'VERSION\0':
                raise RuntimeError('Unexpected changes in the VERSION checkpoint')
            hard, soft, grace = compute_two_stage_timings(duration_sec)
            cap = min(cfg['max_workers_cap'], max(MIN_WORKERS_CAP, max_workers))
            now = time.time()
            state = dict(run_id=run_id, project_dir=str(project_dir), orch_dir=str(orch_dir), run_dir=str(root),
                         tag=tag, branch=tag, base_branch=guard['base_branch'], base_version=guard['base_version'],
                         base_sha=guard['base_sha'], initial_sha=initial_sha, worktree_path=str(wt),
                         worktree_inode=wt.stat().st_ino, worktree_exists=True, status='running', phase='starting',
                         started_at=iso_time(now), ended_at=None, duration_sec=hard, soft_duration_sec=soft,
                         grace_sec=grace, soft_deadline_at=iso_time(now + soft), hard_deadline_at=iso_time(now + hard),
                         max_workers=cap, blender_max_concurrent=cfg['blender_max_concurrent'],
                         provider=cfg['provider'], model=cfg['model'], thinking=cfg['thinking'],
                         focus_brief=focus_brief.strip(), include_perf_audit=include_perf_audit,
                         override_guard=override_guard, wrapping_up=False, hard_stopped=False, lead_resumes=0,
                         workers={}, scope_violations=[], local_tag_created=False, draft_pr_url=None, error=None,
                         audits={k: dict(status='pending', summary='') for k in STAGES})
            if not include_perf_audit:
                state['audits']['perf_audit'].update(status='skipped', summary='Not enabled at launch')
            atomic_write_json(root / 'config.json', cfg)
            atomic_write_json(root / 'ledger.json', dict(run_id=run_id, tag=tag, max_workers=cap, notes=[],
                                                         workers={}, active_leases={}, scope_violations=[]))
            _save(root, state)
            append_event(root, 'run_started', f'{tag}: up to {cap} workers', base_sha=guard['base_sha'],
                         initial_sha=initial_sha, overrides=guard['soft_blocks'] if override_guard else [])
            _launch(root, lock, dry_run_runner)
            return 200, dict(ok=True, run=state)
        except Exception as exc:
            # Only roll back a checkout created here. Never force-remove a pre-existing or dirty one.
            if created:
                with contextlib.suppress(RuntimeError, OSError):
                    sha = head(wt)
                    if not dirty_paths(wt) or dirty_paths(wt) == ['VERSION']:
                        if dirty_paths(wt):
                            git(wt, 'reset', '--hard', 'HEAD')
                        if not dirty_paths(wt):
                            git(project_dir, 'worktree', 'remove', str(wt), timeout=90)
                            git(project_dir, 'update-ref', '-d', 'refs/heads/' + tag, sha)
            lock.close()
            return 500, dict(ok=False, error=f'World Builder initialization failed: {exc}')

    def _signal(self, project_dir, *, stop=False, skip_audits=False):
        state = self.get_active_run(project_dir)
        if not state or state.get('project_dir') != str(project_dir.resolve()):
            return 404, dict(ok=False, error='No active World Builder run for this checkout.')
        root = Path(state['run_dir'])
        building = state['phase'] in BUILD_PHASES
        if (not building and not stop) or state['phase'] == 'finalizing':
            return 409, dict(ok=False, error='Build phase already finished.')
        if stop and (skip_audits or not building):
            (root / 'cancel.signal').touch()
        if stop:
            (root / 'hard-stop.signal').touch()
        (root / 'wrap-up.signal').touch()
        append_event(root, 'stop_requested' if stop else 'wrap_requested', 'Manual control requested',
                     cancel_audits=skip_audits or not building)
        return 200, dict(ok=True, run=state)

    def trigger_wrap_up(self, project_dir):
        return self._signal(project_dir)

    def trigger_hard_stop(self, project_dir, *, skip_audits=False):
        return self._signal(project_dir, stop=True, skip_audits=skip_audits)

    def _postrun(self, action, project_dir, orch_dir, run_id):
        project_dir = project_dir.resolve()
        try:
            with _acquire_project(project_dir):
                state = load_world_builder_run(orch_dir, run_id)
                if not state or state.get('project_dir') != str(project_dir):
                    return 404, dict(ok=False, error='Unknown World Builder run for this checkout')
                tag = state.get('tag', '')
                if (not TAG_RE.fullmatch(tag) or state.get('branch') != tag or not run_id.startswith(tag + '-')
                        or state.get('status') not in ('completed', 'failed', 'stopped')):
                    return 409, dict(ok=False, error='Invalid or unfinished World Builder run')
                root = Path(state['run_dir'])
                if action == 'cleanup':
                    if state.get('worktree_exists'):
                        wt = check_identity(state)
                        if dirty_paths(wt):
                            return 409, dict(ok=False, error='Worktree has uncommitted changes; preserve them before cleanup.')
                        git(project_dir, 'worktree', 'remove', str(wt), timeout=120)
                        state['worktree_exists'] = False
                        _save(root, state)
                        append_event(root, 'worktree_cleaned', 'Worktree removed; refs and archived previews retained')
                    return 200, dict(ok=True, run=state)
                return self._publish(project_dir, root, state)
        except BlockingIOError:
            return 409, dict(ok=False, error='World Builder is busy on this repository')
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as exc:
            return 409, dict(ok=False, error=str(exc))

    def cleanup_worktree(self, project_dir, orch_dir, run_id):
        return self._postrun('cleanup', project_dir, orch_dir, run_id)

    def create_draft_pr(self, project_dir, orch_dir, run_id):
        return self._postrun('draft-pr', project_dir, orch_dir, run_id)

    @staticmethod
    def _publish(project, root, state):
        if state.get('draft_pr_url'):
            return 200, dict(ok=True, run=state, url=state['draft_pr_url'])
        sha, tag = state.get('audited_sha'), state['tag']
        data = read_json_safe(root / 'asset-delta.json', {})
        if (state['status'] != 'completed' or not state.get('local_tag_created') or not sha
                or data.get('head_sha') != sha or not data.get('scope', {}).get('ok')
                or head(project, 'refs/heads/' + tag) != sha or head(project, 'refs/tags/' + tag) != sha
                or any(state['audits'].get(k, {}).get('status') not in ('passed', 'skipped') for k in STAGES)):
            return 409, dict(ok=False, error='Draft PR requires the exact successfully audited branch and local tag.')
        if not shutil.which('gh'):
            return 400, dict(ok=False, error='GitHub CLI is not installed')
        body = render_report_markdown(state, data, [], public=True)
        # Pin the source object. A short refspec is ambiguous when the tag has the same name.
        git(project, 'push', '--no-follow-tags', 'origin', f'{sha}:refs/heads/{tag}', timeout=120)
        cmd = ['gh', 'pr', 'create', '--draft', '--base', state['base_branch'], '--head', tag,
               '--title', f'World Builder: {tag}', '--body', body]
        result = subprocess.run(cmd, cwd=project, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
        url = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ''
        if result.returncode or not re.fullmatch(r'https://[^\s/]+/[^\s/]+/[^\s/]+/pull/\d+', url):
            return 502, dict(ok=False, error=result.stderr.strip() or 'GitHub did not confirm a draft PR')
        state['draft_pr_url'] = url
        _save(root, state)
        append_event(root, 'draft_pr_created', url)
        return 200, dict(ok=True, url=url, run=state)

    def collect_ui_state(self, project_dir, orch_dir, *, selected_run_id=None, release_pipeline_active=False,
                         open_dev_prs=None, pr_check_error=''):
        cfg = load_world_builder_config(project_dir)
        active = self.get_active_run(project_dir)
        guard = check_world_builder_guard(project_dir, orch_dir, active_wb_run=active, cfg=cfg,
                                          release_pipeline_active=release_pipeline_active,
                                          open_dev_prs=open_dev_prs, pr_check_error=pr_check_error)
        if active and active.get('project_dir') != str(project_dir.resolve()):
            active = None  # Block this checkout without exposing another checkout's controls.
        runs = list_world_builder_runs(orch_dir, project_dir=project_dir)
        current = active or (runs[0] if runs else None)
        if selected_run_id:
            current = load_world_builder_run(orch_dir, selected_run_id)
            if not current or current.get('project_dir') != str(project_dir.resolve()):
                raise ValueError('Selected run not found for this checkout')
        fields = ('run_id', 'tag', 'status', 'phase', 'started_at', 'ended_at', 'duration_sec', 'max_workers',
                  'worktree_exists', 'draft_pr_url')
        payload = dict(ok=True, config=cfg, guard=guard, current_run=current, is_running=bool(active),
                       active_run_id=active['run_id'] if active else None, events=[], report_md='', log_targets=[],
                       asset_delta=None, previews=[], ledger=None, runs=[{k: r.get(k) for k in fields} for r in runs])
        if not current:
            return payload
        root = Path(current['run_dir'])
        ledger = read_json_safe(root / 'ledger.json', {})
        wt = Path(current['worktree_path'])
        current['worktree_exists'] = bool(current.get('worktree_exists') and wt.is_dir() and not wt.is_symlink())
        if current['status'] == 'running':
            current['workers'] = ledger.get('workers', {})
            if current['phase'] in BUILD_PHASES:
                current['scope_violations'] = ledger.get('scope_violations', [])
            if not active:
                current.update(status='failed', phase='failed', error='Supervisor no longer holds the repository lock')
        previews = read_json_safe(root / 'previews.json')
        if previews is None and current['worktree_exists']:
            previews = collect_worktree_previews(wt, cfg['preview_dirs'])
        payload.update(events=read_events(root, 250), report_md=tail(root / 'REPORT.md', 500_000),
                       log_targets=_log_targets(root), asset_delta=read_json_safe(root / 'asset-delta.json'),
                       previews=previews or [], ledger=ledger)
        return payload

    def read_log(self, orch_dir, run_id, target='lead', tail_bytes=120_000):
        state = load_world_builder_run(orch_dir, run_id)
        if not state:
            return 404, dict(ok=False, error='Unknown run')
        root = Path(state['run_dir'])
        if target == 'lead':
            path = root / 'lead.log'
        elif re.fullmatch(r'(worker|audit):[A-Za-z0-9][A-Za-z0-9._-]*', target):
            kind, name = target.split(':')
            path = root / (kind + 's') / (name + '.log')
        else:
            return 400, dict(ok=False, error='Invalid log target')
        if path.resolve() != path or not path.is_file():
            return 200, dict(ok=True, target=target, exists=False, content='', size_bytes=0)
        size = path.stat().st_size
        return 200, dict(ok=True, target=target, exists=True, content=tail(path, tail_bytes),
                         size_bytes=size, truncated=size > tail_bytes)

    def resolve_preview_file(self, orch_dir, run_id, rel_path):
        state = load_world_builder_run(orch_dir, run_id)
        norm = normalize_rel_path(rel_path)
        if (not state or not norm or not norm.startswith('Saved/Previews/') or norm != rel_path
                or Path(norm).suffix.lower() not in PREVIEW_EXTS):
            return None
        root = Path(state['run_dir'])
        archived = read_json_safe(root / 'previews.json')
        if archived is not None:
            if not any(p['path'] == norm for p in archived):
                return None
            candidate = root / 'previews' / norm
        elif state.get('worktree_exists') and state['status'] == 'running':
            candidate = Path(state['worktree_path']) / norm
        else:
            return None
        return candidate if candidate.resolve() == candidate and candidate.is_file() else None


WORLD_BUILDER_MANAGER = WorldBuilderManager()

if __name__ == '__main__':
    if len(sys.argv) != 3 or sys.argv[1] != '--supervise':
        raise SystemExit('World Builder runs must be launched from the monitor.')
    _supervise(Path(sys.argv[2]))
