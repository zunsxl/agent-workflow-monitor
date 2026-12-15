"""Local-only dispatcher tests: real disposable Git worktrees, never a Pi command."""

import datetime
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import world_builder_dispatch as dispatch


def git(repo, *args):
    return subprocess.check_output(['git', *args], cwd=repo, text=True, stderr=subprocess.PIPE).strip()


def iso(offset):
    return datetime.datetime.fromtimestamp(time.time() + offset, datetime.timezone.utc).isoformat()


class Dispatcher(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.repo = self.root / 'project'
        self.wt = self.root / 'integration'
        self.run_dir = self.root / 'run'
        (self.run_dir / 'workers').mkdir(parents=True)
        (self.repo / 'Art').mkdir(parents=True)
        (self.repo / 'Art/file').write_text('base')
        (self.repo / 'VERSION').write_text('1')
        (self.repo / '.gitignore').write_text('Saved/Previews/\n')
        git(self.repo, 'init', '-b', 'main')
        git(self.repo, 'config', 'user.name', 'Tester')
        git(self.repo, 'config', 'user.email', 'test@example.org')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')
        git(self.repo, 'worktree', 'add', '-b', 'build', str(self.wt))
        self.state = dict(project_dir=str(self.repo), worktree_path=str(self.wt), branch='build',
                          tag='build', run_id='sample', phase='building', status='running',
                          max_workers=99, hard_deadline_at=iso(300), soft_deadline_at=iso(200))
        self.cfg = dict(allow_paths=['Art/', 'Saved/Previews/', 'VERSION'], deny_paths=['Source/'])
        self.write('run-state', self.state)
        self.write('config', self.cfg)
        self.write('ledger', dict(workers={}, active_leases={}))
        self.enterContext(patch.dict(os.environ, PI_SUB_AGENT_DEPTH='0', WORKFLOW_WB_WORKER_ID=''))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.command = self.enterContext(patch.object(dispatch, '_worker_command', return_value=[sys.executable, '-c', 'pass']))
        launch = dispatch._launch_worker_wrapper
        self.children = []

        def launch_test(*args):
            proc = launch(*args)
            self.children.append(proc)
            return proc

        self.enterContext(patch.object(dispatch, '_launch_worker_wrapper', side_effect=launch_test))
        self.addCleanup(self.stop_pool)

    def stop_pool(self):
        dispatch.drain_workers(self.run_dir, 0, threading.Event())
        for child in self.children:
            child.wait(timeout=3)

    def write(self, name, data):
        dispatch.atomic_write_json(self.run_dir / (name + '.json'), data)

    def ledger(self):
        return json.loads((self.run_dir / 'ledger.json').read_text())

    def spawn(self, wid='a', leases='Art'):
        return dispatch.cmd_spawn(self.run_dir, wid, 'test', leases, 'test')

    def ready(self, wid='a', leases='Art'):
        self.assertEqual(self.spawn(wid, leases), 0, self.output.getvalue())
        self.children[-1].wait(timeout=3)
        dispatch.cmd_wait(self.run_dir, wid, False, 1)
        worker = self.ledger()['workers'][wid]
        self.assertEqual(worker['status'], 'ready_to_merge')
        return Path(worker['worktree_path'])

    def test_literal_leases_are_canonical_and_nonempty(self):
        check = dispatch.validate_leases_against_scope
        for bad in ([], [''], ['/Art'], ['C:/Art'], ['Art/../x'], ['Art/*'], ['Art/?'], ['Art/a[bc]'],
                    ['VERSION'], ['./VERSION/x'], ['Art', ''], ['Art/.git/index'], ['Art/x\ny']):
            with self.subTest(bad=bad):
                self.assertFalse(check(bad, self.cfg['allow_paths'], [])[0])
        self.assertFalse(check(['Art/'], ['Art/'], ['Art/private/'])[0])
        self.assertEqual(check(['./Art/z/', 'Art/a', 'Art/z'], ['Art/'], []), (True, ['Art/a', 'Art/z'], []))
        self.assertFalse(dispatch.leases_overlap('.Art', 'Art'))
        self.assertTrue(dispatch.leases_overlap('Art/a', 'Art/a/b'))
        self.assertFalse(dispatch.leases_overlap('Art/a', 'Art/ab'))

    def test_reservations_count_towards_hard_cap(self):
        ledger = self.ledger()
        for n in range(8):
            ledger['workers'][str(n)] = {'status': 'spawning'}
        self.write('ledger', ledger)
        self.assertEqual(self.spawn(), 1)
        self.output.truncate(0)
        self.output.seek(0)
        dispatch.cmd_status(self.run_dir)
        status = json.loads(self.output.getvalue())
        self.assertEqual((status['max_workers_cap'], status['active_worker_count'], status['available_slots']), (8, 8, 0))
        self.command.assert_not_called()

    def test_no_testing_override_nested_spawn_or_late_spawn(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            dispatch.main(['--run-dir', str(self.run_dir), 'spawn', '--id', 'a', '--leases', 'Art',
                           '--prompt', 'test', '--custom-cmd-json', '[]'])
        for env in ({'WORKFLOW_WB_WORKER_ID': 'w'}, {'PI_SUB_AGENT_DEPTH': '1'}):
            with patch.dict(os.environ, env):
                self.assertNotEqual(self.spawn(), 0)
        for state in (dict(soft_deadline_at=iso(-1)), dict(hard_deadline_at=iso(-1)),
                      dict(status='completed'), dict(phase='auditing_scope'), dict(phase='wrapping_up')):
            self.write('run-state', dict(self.state, **state))
            self.assertEqual(self.spawn(), 2)
        self.command.assert_not_called()

    def test_launch_failure_and_timer_race_release_slot_and_checkout(self):
        with patch.object(dispatch, '_launch_worker_wrapper', side_effect=OSError('spawn failed')):
            self.assertEqual(self.spawn(), 1)
        self.assertFalse(self.ledger()['active_leases'])
        self.assertFalse((self.root / 'wbw-sample-a').exists())
        self.command.side_effect = lambda *a: self.write('run-state', dict(self.state, soft_deadline_at=iso(-1)))
        self.assertEqual(self.spawn('b'), 2)
        self.assertFalse(self.ledger()['active_leases'])
        self.assertNotIn('wbw-', git(self.repo, 'worktree', 'list'))
        self.assertFalse(git(self.repo, 'branch', '--list', 'build-w-*'))

    def test_failed_and_malformed_exits_are_terminal_and_never_merged(self):
        self.command.return_value = [sys.executable, '-c', "open('Art/file', 'w').write('bad'); exit(7)"]
        for wid in ('a', 'b'):
            self.assertEqual(self.spawn(wid), 0)
            self.children[-1].wait(timeout=3)
            if wid == 'b':
                (self.run_dir / 'workers/b.exit.json').write_text('{}')
            self.assertEqual(dispatch.cmd_merge(self.run_dir, wid), 1)
            self.assertEqual(self.ledger()['workers'][wid]['status'], 'failed')
            self.assertFalse(self.ledger()['active_leases'])
        dispatch.drain_workers(self.run_dir, time.time() + 5, threading.Event())
        self.assertEqual((self.wt / 'Art/file').read_text(), 'base')
        self.assertNotIn('wbw-', git(self.repo, 'worktree', 'list'))

    def test_staged_and_committed_rename_source_and_nested_untracked(self):
        for wid in ('committed', 'staged', 'untracked'):
            wt = self.ready(wid)
            if wid == 'untracked':
                (wt / 'Art/allowed').write_text('good')
                (wt / 'Source/nested').mkdir(parents=True)
                (wt / 'Source/nested/secret -> name').write_text('bad')
            else:
                git(wt, 'mv', 'VERSION', 'Art/new name')
                if wid == 'committed':
                    git(wt, 'commit', '-m', 'rename')
            self.assertEqual(dispatch.cmd_merge(self.run_dir, wid), 3, self.output.getvalue())
            forbidden = 'Source/nested/secret -> name' if wid == 'untracked' else 'VERSION'
            self.assertIn(forbidden, [v['path'] for v in self.ledger()['workers'][wid]['violations']])
            self.assertFalse(self.ledger()['active_leases'])
        self.assertTrue((self.wt / 'VERSION').exists())
        self.assertFalse((self.wt / 'Art/allowed').exists())

    def test_diff_error_is_not_noop_or_merge(self):
        wt = self.ready()
        (wt / 'Art/file').write_text('changed')
        real = dispatch._run_git

        def fail_diff(repo, args, **kwargs):
            if args[0] == 'diff':
                return 128, '', 'cannot inspect changes'
            return real(repo, args, **kwargs)

        with patch.object(dispatch, '_run_git', side_effect=fail_diff):
            self.assertEqual(dispatch.cmd_merge(self.run_dir, 'a'), 1)
        self.assertEqual(self.ledger()['workers']['a']['status'], 'failed')
        self.assertFalse(self.ledger()['active_leases'])
        self.assertEqual((self.wt / 'Art/file').read_text(), 'base')

    def test_lead_dirty_state_is_preserved_and_worker_can_retry(self):
        wt = self.ready()
        (wt / 'Art/file').write_text('worker')
        (self.wt / 'Art/lead').write_text('lead')
        git(self.wt, 'add', '.')
        self.assertNotEqual(dispatch.cmd_merge(self.run_dir, 'a'), 0)
        self.assertEqual(git(self.wt, 'diff', '--cached', '--name-only'), 'Art/lead')
        self.assertEqual(self.ledger()['workers']['a']['status'], 'ready_to_merge')
        git(self.wt, 'commit', '-m', 'lead')
        self.assertEqual(dispatch.cmd_merge(self.run_dir, 'a'), 0)
        self.assertEqual((self.wt / 'Art/lead').read_text(), 'lead')
        self.assertEqual((self.wt / 'Art/file').read_text(), 'worker')

    def test_retry_rechecks_rebased_diff_against_new_base(self):
        wt = self.ready()
        (wt / 'Art/file').write_text('worker')
        (self.wt / 'Art/file').write_text('lead')
        git(self.wt, 'commit', '-am', 'lead')
        real = dispatch._run_git

        def rebase_with_extra_edit(repo, args, **kwargs):
            if args[:2] == ['rebase', '--onto']:
                git(repo, 'reset', '--hard', args[2])
                (wt / 'VERSION').write_text('forbidden')
                git(wt, 'commit', '-am', 'bad resolution')
                return 0, '', ''
            return real(repo, args, **kwargs)

        with patch.object(dispatch, '_run_git', side_effect=rebase_with_extra_edit):
            self.assertEqual(dispatch.cmd_merge(self.run_dir, 'a'), 3)
        self.assertEqual((self.wt / 'VERSION').read_text(), '1')
        self.assertEqual(self.ledger()['workers']['a']['retries'], 1)

    def test_one_conflict_retry_preserves_integration(self):
        wt = self.ready()
        (wt / 'Art/file').write_text('worker')
        (self.wt / 'Art/file').write_text('lead')
        git(self.wt, 'commit', '-am', 'lead')
        dispatch.cmd_merge(self.run_dir, 'a')
        worker = self.ledger()['workers']['a']
        self.assertEqual((worker['status'], worker['retries']), ('conflict-skipped', 1), worker)
        self.assertEqual((self.wt / 'Art/file').read_text(), 'lead')
        self.assertFalse(git(self.wt, 'status', '--porcelain'))
        self.assertFalse(self.ledger()['active_leases'])

    def test_serialized_merge_and_multi_commit_worker(self):
        wt = self.ready()
        for name in ('first file', 'second -> file'):
            (wt / 'Art' / name).write_text('ok')
            git(wt, 'add', '.')
            git(wt, 'commit', '-m', 'worker')
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: dispatch.cmd_merge(self.run_dir, 'a'), range(2)))
        self.assertEqual(sorted(results), [0, 1], self.output.getvalue())
        self.assertEqual(git(self.wt, 'rev-list', '--count', '--merges', 'HEAD'), '1')
        self.assertEqual((self.wt / 'Art/second -> file').read_text(), 'ok')

    def test_drain_waits_for_worker_and_preserves_ignored_preview(self):
        self.command.return_value = [sys.executable, '-c',
            "import time, pathlib; time.sleep(.1); pathlib.Path('Art/file').write_text('new'); "
            "p = pathlib.Path('Saved/Previews/test.png'); p.parent.mkdir(parents=True); p.write_bytes(b'png')"]
        self.assertEqual(self.spawn(leases='Art,Saved/Previews/'), 0)
        self.write('run-state', dict(self.state, phase='wrapping_up', soft_deadline_at=iso(-1)))
        dispatch.drain_workers(self.run_dir, time.time() + 5, threading.Event())
        self.assertEqual(self.ledger()['workers']['a']['status'], 'merged', self.ledger())
        self.assertEqual((self.wt / 'Art/file').read_text(), 'new')
        self.assertEqual((self.wt / 'Saved/Previews/test.png').read_bytes(), b'png')
        self.assertFalse(self.ledger()['active_leases'])
        self.assertNotIn('wbw-', git(self.repo, 'worktree', 'list'))

    def test_expired_merge_never_touches_integration_or_other_worktree(self):
        wt = self.ready()
        (wt / 'Art/file').write_text('late')
        self.write('run-state', dict(self.state, hard_deadline_at=iso(-1)))
        self.assertNotEqual(dispatch.cmd_merge(self.run_dir, 'a'), 0)
        ledger = self.ledger()
        ledger['workers']['other'] = dict(id='other', status='running', pid=os.getpid(), pid_start=1,
                                          branch='build', worktree_path=str(self.wt), worktree_inode=self.wt.stat().st_ino)
        self.write('ledger', ledger)
        with patch.object(os, 'killpg') as kill:
            dispatch.drain_workers(self.run_dir, time.time() + 10, threading.Event())
            kill.assert_not_called()
        self.assertFalse(wt.exists())
        self.assertEqual((self.wt / 'Art/file').read_text(), 'base')
        self.assertFalse(self.ledger()['active_leases'])

    def test_manual_stop_does_not_accept_early_exit_file(self):
        self.command.return_value = [sys.executable, '-c', 'import time; time.sleep(30)']
        self.assertEqual(self.spawn(), 0)
        (self.run_dir / 'workers/a.exit.json').write_text('{"exit_code":0}')
        self.assertEqual(dispatch.cmd_merge(self.run_dir, 'a'), 1)
        stop = threading.Event()
        stop.set()
        dispatch.drain_workers(self.run_dir, time.time() + 30, stop)
        self.assertEqual(self.ledger()['workers']['a']['status'], 'terminated_at_cutoff')
        self.assertLess(self.children[0].wait(timeout=2), 0)

    def test_stop_and_exception_clean_running_worker(self):
        self.command.return_value = [sys.executable, '-c', 'import time; time.sleep(30)']
        self.assertEqual(self.spawn(), 0)
        with patch.object(dispatch, '_window', side_effect=RuntimeError('interrupted')), self.assertRaises(RuntimeError):
            dispatch.drain_workers(self.run_dir, time.time() + 5, threading.Event())
        self.assertLess(self.children[0].wait(timeout=2), 0)
        self.assertEqual(self.ledger()['workers']['a']['status'], 'terminated_at_cutoff')
        self.assertFalse(self.ledger()['active_leases'])
        self.assertNotIn('wbw-', git(self.repo, 'worktree', 'list'))

    def test_blender_clamps_to_config_and_four_even_with_overrides(self):
        for configured, expected in [(9, 4), (2, 2)]:
            self.write('config', dict(self.cfg, blender_max_concurrent=configured))
            with patch.object(dispatch.fcntl, 'flock', side_effect=BlockingIOError) as lock, \
                    patch.object(dispatch.time, 'sleep', side_effect=TimeoutError), self.assertRaises(TimeoutError):
                dispatch.cmd_blender_run(self.run_dir, ['blender', '--cpu'], 99)
            self.assertEqual(lock.call_count, expected)
        with patch.object(subprocess, 'run') as run:
            self.assertEqual(dispatch.cmd_blender_run(self.run_dir, ['blender', '--cycles-device', 'CUDA'], 4), 1)
            run.assert_not_called()
            run.return_value.returncode = 0
            self.assertEqual(dispatch.cmd_blender_run(self.run_dir, ['blender', '-b'], 4), 0)
            self.assertEqual(run.call_args.args[0][-3:], ['--', '--cycles-device', 'CPU'])
