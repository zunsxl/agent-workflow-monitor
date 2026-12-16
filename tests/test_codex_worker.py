"""Stage 1 regression tests using a real Bash wrapper but no Git or network operations."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

ORCHESTRATOR = Path(__file__).resolve().parents[1] / "orchestrator"
if str(ORCHESTRATOR) not in sys.path:
    sys.path.insert(0, str(ORCHESTRATOR))

import persistence_pipeline as pipeline  # noqa: E402


BASH = shutil.which(pipeline._bash())
WRAPPER = r"""#!/usr/bin/env bash
set -eu
args=("$@")
while (( $# )); do
    case "$1" in
        --log-dir) log_dir=$2; shift 2 ;;
        --resume-session) shift 2 ;;
        *) shift ;;
    esac
done
printf '%s\n' "${args[@]}" > "$log_dir/args.txt"
"""
OK = "echo STATUS=ok\necho EXIT_CODE=0\n"


@unittest.skipUnless(BASH, "Stage 1 needs Bash (Git Bash on Windows)")
class TestCodexWorker(unittest.TestCase):
    def setUp(self) -> None:
        stack = ExitStack()
        self.addCleanup(stack.close)
        base = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        repo = base / "test project"
        self.orch = repo / ".orchestrator"
        self.orch.mkdir(parents=True)
        self.project = {"id": base.name, "path": str(repo), "orch_dir": str(self.orch)}
        skill = base / "stub skill"
        self.runner = skill / "scripts" / "run-codex.sh"
        self.runner.parent.mkdir(parents=True)
        self.runner.with_name("next-patch-version.sh").write_bytes(b"#!/usr/bin/env bash\nexit 1\n")
        stack.enter_context(patch.dict(os.environ, {
            "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill),
            "CODEX_PERSISTENT_EXEC_LOCK_DIR": str(base / "locks"),
            "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "models.json"),
        }))
        stack.enter_context(patch.object(pipeline, "_git_branch_and_base", return_value=("main", "main")))
        self.pr = stack.enter_context(patch.object(pipeline, "run_post_codex_pr_automation", return_value={}))
        self.handoff = stack.enter_context(patch.object(pipeline, "_run_orchestrator_loop_sync"))
        stack.enter_context(patch.object(pipeline, "_ACTIVE_RUNS", {}))

    def _run(self, script: str, *, resume: bool = False) -> dict:
        # Write LF even on Windows. Exercise the actual launch, streams and persisted state.
        self.runner.write_bytes((WRAPPER + script + "\n").encode("utf-8"))
        with patch.object(threading, "excepthook") as uncaught:
            if resume:
                code, response = pipeline.resume_stage(self.project, stage_id=pipeline.STAGE1_ID)
            else:
                code, response = pipeline.start_stage1(self.project, plan_content="Fix café ☕")
            self.assertEqual(code, 200, response)
            project_id = self.project["id"]
            with pipeline._LOCK:
                thread = pipeline._ACTIVE_RUNS.get(project_id, {}).get("thread")
            if thread is not None:
                thread.join(timeout=15)
                self.assertFalse(thread.is_alive(), "Stage 1 worker did not exit")
            uncaught.assert_not_called()
        self.assertNotIn(project_id, pipeline._ACTIVE_RUNS)
        # Don't let get_persistence_state reconcile a stranded worker into a false pass.
        state = pipeline._load_project_state(self.orch)
        rec = state["stages"][pipeline.STAGE1_ID]
        self.assertIsNone(rec["pid"])
        self.assertTrue(rec["finished_utc"])
        self.assertTrue((Path(rec["run_log_dir"]) / "args.txt").is_file(), "Stub did not execute")
        self.assertTrue(state["runs"], "Stage 1 did not archive its result")
        for field in ("run_id", "status", "verdict", "session_id", "pr_url"):
            self.assertEqual(state["runs"][0][field], rec[field], field)
        return rec

    def _assert_rejected(self, rec: dict) -> None:
        self.pr.assert_not_called()
        self.handoff.assert_not_called()
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(rec["verdict"], "FAIL")
        self.assertTrue(rec["error"])

    def test_missing_or_inconsistent_metadata_never_triggers_pr_or_handoff(self) -> None:
        for metadata, rc in (
            ("", 0),
            ("", 1),
            ("", 124),
            ("STATUS=ok", 0),
            ("EXIT_CODE=0", 0),
            ("STATUS=timeout", 124),
            ("STATUS=ok\nEXIT_CODE=oops", 0),
            ("STATUS=unknown\nEXIT_CODE=0", 0),
            ("STATUS=error\nSTATUS=ok\nEXIT_CODE=0", 0),
            ("STATUS=error\nEXIT_CODE=1", 1),
            ("STATUS=ok\nEXIT_CODE=0", 1),
            ("STATUS=ok\nEXIT_CODE=1", 0),
            ("STATUS=ok\nEXIT_CODE=1", 1),
            ("STATUS=timeout\nEXIT_CODE=124", 1),
            ("STATUS=timeout\nEXIT_CODE=0", 0),
            ("STATUS=error\nEXIT_CODE=0", 0),
            ("--- LAST MESSAGE ---\nSTATUS=ok\nEXIT_CODE=0", 0),
        ):
            with self.subTest(metadata=metadata, rc=rc):
                self.pr.reset_mock()
                self.handoff.reset_mock()
                rec = self._run(f"printf '%s\\n' '{metadata}'\nexit {rc}")
                self._assert_rejected(rec)

    def test_crlf_log_recovers_session_and_second_crash_keeps_it(self) -> None:
        first = self._run(r"""
printf 'starting\r\nsession id: sess-recovered\r\n' > "$log_dir/run-crash.log"
exit 23
""")
        self._assert_rejected(first)
        self.assertEqual(first["session_id"], "sess-recovered")
        self.assertEqual(Path(first["raw_log_path"]).name, "run-crash.log")
        second = self._run("exit 24", resume=True)
        self._assert_rejected(second)
        args = (Path(second["run_log_dir"]) / "args.txt").read_text(encoding="utf-8").splitlines()
        self.assertIn("--resume-session", args)
        self.assertEqual(args[args.index("--resume-session") + 1], "sess-recovered")
        self.assertEqual(second["attempt"], 2)
        self.assertEqual(second["session_id"], "sess-recovered")

    def _timeout(self) -> dict:
        self.pr.return_value = {
            "pr_url": "https://example.invalid/pull/42",
            "pr_draft": True,
            "version_bump": {"branch_name": "v1.2.3", "default_branch": "main"},
        }
        return self._run("echo STATUS=timeout\necho EXIT_CODE=124\necho SESSION_ID=sess-partial\nexit 124")

    def test_valid_timeout_runs_pr_without_handoff(self) -> None:
        rec = self._timeout()
        self.pr.assert_called_once()
        self.assertEqual(self.pr.call_args.kwargs["codex_status"], "timeout")
        self.handoff.assert_not_called()
        self.assertEqual(rec["status"], "timeout")
        self.assertEqual(rec["exit_code"], 124)
        self.assertEqual(rec["verdict"], "FAIL")
        self.assertEqual(rec["pr_url"], self.pr.return_value["pr_url"])
        self.assertTrue(rec["pr_draft"])

    def test_resume_crash_preserves_prior_draft_and_session(self) -> None:
        self._timeout()
        self.pr.reset_mock()
        resumed = self._run("exit 2", resume=True)
        self._assert_rejected(resumed)
        self.assertEqual(resumed["session_id"], "sess-partial")
        for field, value in self.pr.return_value.items():
            self.assertEqual(resumed[field], value, field)

    def test_pr_exception_fails_and_cleans_up_without_handoff(self) -> None:
        self.pr.side_effect = RuntimeError("PR helper crashed")
        rec = self._run(OK)
        self.pr.assert_called_once()
        self.handoff.assert_not_called()
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(rec["verdict"], "FAIL")
        self.assertIn("PR helper crashed", rec["error"] + rec["pr_error"])

    def test_invalid_utf8_on_both_streams_does_not_lose_unicode_or_valid_result(self) -> None:
        rec = self._run(r"""
printf 'diagnostic: \377\n'
printf 'warning: \376\n' >&2
printf '完成 ☕ \377\n' > "$log_dir/report-雪.md"
printf 'LAST_MESSAGE_FILE=%s\n' "$log_dir/report-雪.md"
""" + OK)
        self.assertEqual(rec["status"], "completed")
        self.assertEqual(rec["verdict"], "PASS")
        self.pr.assert_called_once()
        self.assertEqual(self.pr.call_args.kwargs["last_message"], "完成 ☕ \ufffd")
        self.assertEqual(self.pr.call_args.kwargs["prompt"], "Fix café ☕")
        self.handoff.assert_called_once()


    def test_utf8_preview_and_json_session_recovery(self) -> None:
        log = self.orch / "test.log"
        log.write_bytes('雪☕'.encode())
        self.assertEqual(pipeline._safe_read_text(log, max_bytes=4), '雪\n\n[Truncated 3 bytes]')
        log.write_bytes(b'bad: \xff\r\n{"type":"thread.started","thread_id":"native-2"}\r\n')
        self.assertEqual(pipeline._extract_session_id_from_log(log), 'native-2')
        # Flag-like or malformed session IDs in logs must be ignored.
        log.write_bytes(b'session id: --last\r\n{"type":"thread.started","thread_id":"--all"}\r\n')
        self.assertEqual(pipeline._extract_session_id_from_log(log), '')

    def test_duplicate_project_alias_during_post_processing(self) -> None:
        def during_pr(**_kwargs):
            alias = dict(self.project, id="same-worktree", orch_dir=str(self.orch.parent / "other"))
            self.duplicate_code, _ = pipeline.start_stage1(alias, plan_content="second plan")
            self.stage_code, _ = pipeline.start_stage(alias, stage_id=pipeline.STAGE2_ID)
            self.reset_code, _ = pipeline.reset_stage(alias, pipeline.STAGE1_ID)
            return {}

        self.pr.side_effect = during_pr
        rec = self._run(OK)
        self.assertEqual(rec["status"], "completed")
        self.assertEqual(self.duplicate_code, 409)
        self.assertEqual(self.stage_code, 409)
        self.assertEqual(self.reset_code, 409)
        self.assertFalse((self.orch.parent / "other").exists())
        self.handoff.assert_called_once()

    def test_external_wrapper_fallback_rejects_mismatched_resume_session(self) -> None:
        # Wrapper without --resume-session uses `-- resume <id>` fallback; mismatch must still fail closed.
        first = self._run("echo STATUS=timeout\necho EXIT_CODE=124\necho SESSION_ID=sess-orig\nexit 124")
        self.assertEqual(first["session_id"], "sess-orig")
        self.pr.reset_mock()
        no_flag_wrapper = r"""#!/usr/bin/env bash
set -eu
args=("$@")
while (( $# )); do
    case "$1" in
        --log-dir) log_dir=$2; shift 2 ;;
        *) shift ;;
    esac
done
printf '%s\n' "${args[@]}" > "$log_dir/args.txt"
echo STATUS=ok
echo EXIT_CODE=0
echo SESSION_ID=sess-other
"""
        self.runner.write_bytes(no_flag_wrapper.encode("utf-8"))
        with patch.object(threading, "excepthook") as uncaught:
            code, resp = pipeline.resume_stage(self.project, stage_id=pipeline.STAGE1_ID)
            self.assertEqual(code, 200, resp)
            with pipeline._LOCK:
                thread = pipeline._ACTIVE_RUNS.get(self.project["id"], {}).get("thread")
            if thread is not None:
                thread.join(timeout=15)
            uncaught.assert_not_called()
        rec = pipeline._load_project_state(self.orch)["stages"][pipeline.STAGE1_ID]
        self._assert_rejected(rec)
        self.assertEqual(rec["session_id"], "sess-orig")

    def test_reconcile_waits_for_surviving_codex_child_then_marks_failed(self) -> None:
        root = self.orch.parent.resolve()
        st = pipeline._load_project_state(self.orch)
        run_dir = self.orch / "persistence" / "runs" / "run-crash"
        run_dir.mkdir(parents=True)
        (run_dir / "run-1.log").write_bytes(b"session id: sess-live\r\n")
        st["stages"][pipeline.STAGE1_ID].update(
            status="running",
            run_id="run-crash",
            workspace_root=str(root),
            run_log_dir=str(run_dir),
            pid=99999999,
            pid_starttime="stale",
            monitor_pid=99999998,
            monitor_starttime="stale",
        )
        pipeline._save_project_state(self.orch, st)
        with pipeline.codex_guard.lease(root) as lock:
            self.assertIsNotNone(lock)
            while_alive = pipeline.get_persistence_state(self.project)["stage1"]
            self.assertEqual(while_alive["status"], "running")
            self.assertEqual(while_alive["session_id"], "sess-live")
        after_exit = pipeline.get_persistence_state(self.project)["stage1"]
        self.assertEqual(after_exit["status"], "failed")
        self.assertEqual(after_exit["verdict"], "FAIL")
        self.assertEqual(after_exit["session_id"], "sess-live")

    def test_pi_profile_command_wraps_extensionless_shebang_on_windows(self) -> None:
        shim = self.orch / "pi-profile-shim"
        shim.write_bytes(b"#!/usr/bin/env bash\necho ok\n")
        with patch.dict(os.environ, {"PERSISTENCE_PI_PROFILE_BIN": str(shim)}):
            cmd = pipeline._pi_profile_command()
        if os.name == "nt":
            self.assertEqual(cmd, [pipeline._bash(), str(shim)])
        else:
            self.assertEqual(cmd, [str(shim)])

    def test_remediation_crash_never_commits(self) -> None:
        self.runner.write_bytes((WRAPPER + "echo 'bad output'\nexit 0\n").encode())
        with (patch.object(pipeline, "_commit_and_push_remediation") as publish,
              patch.object(pipeline, "_git_tree_fingerprint", return_value=(False, ""))):
            ok, rec = pipeline._execute_remediation_sync(
                self.project["id"], self.orch.parent, self.orch, source_stage=pipeline.STAGE3_ID,
                findings_text="repair", pass_number=1, active_ctx={},
            )
        self.assertFalse(ok)
        self.assertEqual(rec["status"], "failed")
        publish.assert_not_called()

    def test_thread_start_failure_does_not_strand_admission_lock(self) -> None:
        self.runner.write_bytes(WRAPPER.encode())
        with (patch.object(pipeline.codex_guard, "workspace_root", return_value=self.orch.parent),
              patch.object(threading.Thread, "start", side_effect=RuntimeError("no threads"))):
            code, _ = pipeline.start_stage1(self.project, plan_content="first attempt")
        self.assertEqual(code, 500)
        self.assertFalse(pipeline._ACTIVE_RUNS)
        self.assertEqual(self._run(OK)["status"], "completed")


@unittest.skipUnless(BASH, "requires Bash")
class TestBundledRunner(unittest.TestCase):
    def setUp(self) -> None:
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="work 雪 ")))
        self.logs = self.root / "run logs"
        self.script = pipeline.BUNDLED_SKILL / "scripts/run-codex.sh"
        self.fake = self.root / "fake codex"
        self.fake.write_bytes(br'''#!/usr/bin/env bash
set -eu
printf 'invoked\n' >> calls
printf '%s\n' "$@" > args
printf 'session id: native-42\r\n'
while (( $# )); do
    if [[ $1 == -o ]]; then cat > "$2"; break; fi
    shift
done
if [[ -f hold ]]; then
    touch ready
    for ((i=0; i<200; i++)); do [[ -f hold ]] || break; sleep .05; done
fi
''')
        self.fake.chmod(0o755)
        self.lock_dir = self.root / "locks"
        stack.enter_context(patch.dict(os.environ, {"CODEX_PERSISTENT_EXEC_LOCK_DIR": str(self.lock_dir)}))
        self.env = {
            **os.environ,
            "CODEX_BIN": str(self.fake),
            "CODEX_WRAPPER_PYTHON": sys.executable,
            "CODEX_PERSISTENT_EXEC_LOCK_DIR": str(self.lock_dir),
        }
        self.cmd = [BASH, str(self.script), "--cd", str(self.root), "--timeout", "0", "--log-dir", str(self.logs)]

    def invoke(self, *args):
        return subprocess.run([*self.cmd, *args], input="café ☕\n".encode(), cwd=self.root,
                              capture_output=True, timeout=12, env=self.env)

    def test_native_resume_argv_stdin_and_utf8(self) -> None:
        result = self.invoke("--resume-session", "native-42")
        self.assertEqual(result.returncode, 0, result.stderr)
        args = (self.root / "args").read_text(encoding="utf-8").splitlines()
        self.assertEqual(args[0], "exec")
        self.assertIn('approval_policy="never"', args)
        self.assertLess(args.index("--sandbox"), args.index("resume"))
        self.assertLess(args.index("-C"), args.index("resume"))
        self.assertEqual(args[-5:-3], ["resume", "-o"])
        self.assertEqual(args[-2:], ["native-42", "-"])
        meta = pipeline.parse_kv_output(result.stdout.decode("utf-8"))
        self.assertEqual(meta["SESSION_ID"], "native-42")
        self.assertEqual(Path(meta["LAST_MESSAGE_FILE"]).read_bytes(), "café ☕\n".encode())
        self.assertNotEqual(self.invoke("--resume-session", "--last").returncode, 0)
        self.assertEqual((self.root / "calls").read_bytes(), b"invoked\n")

    def test_guard_survives_wrapper_death_and_releases_after_child(self) -> None:
        hold = self.root / "hold"
        hold.touch()
        prompt = self.root / "plan"
        prompt.write_bytes(b"hello")
        with subprocess.Popen([*self.cmd, "-f", str(prompt)], cwd=self.root, env=self.env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as wrapper:
            try:
                self.wait_for((self.root / "ready").is_file)
                wrapper.kill()
                wrapper.wait(timeout=5)
                duplicate = self.invoke("--log-dir", str(self.root / "other"))
                self.assertEqual(duplicate.returncode, 75, duplicate.stderr)
                self.assertNotIn(b"STATUS=", duplicate.stdout)
                project = {"id": "alias", "path": str(self.root), "orch_dir": str(self.root / "orch")}
                self.assertEqual(pipeline.start_stage1(project, plan_content="duplicate")[0], 409)
                self.assertEqual(pipeline.start_stage(project, stage_id=pipeline.STAGE2_ID)[0], 409)
                self.assertEqual(pipeline.spawn_remediation(project, source_stage=pipeline.STAGE3_ID)[0], 409)
                self.assertFalse((self.root / "orch").exists())
                self.assertEqual((self.root / "calls").read_bytes(), b"invoked\n")
            finally:
                hold.unlink(missing_ok=True)
                self.wait_for(lambda: not pipeline.codex_guard.busy(self.root))
        self.assertEqual(self.invoke().returncode, 0)

    def test_json_session_extraction_and_early_137_not_timeout(self) -> None:
        json_fake = self.root / "fake-json"
        json_fake.write_bytes(br'''#!/usr/bin/env bash
set -eu
printf '{"type":"thread.started","thread_id":"json-sess-99"}\r\n'
if [[ "${FAKE_EXIT:-0}" != "0" ]]; then
    exit "$FAKE_EXIT"
fi
while (( $# )); do
    if [[ $1 == -o ]]; then cat > "$2"; break; fi
    shift
done
''')
        json_fake.chmod(0o755)
        env = {**self.env, "CODEX_BIN": str(json_fake), "MSYS_NO_PATHCONV": "1"}
        ok_res = subprocess.run(
            [BASH, str(self.script), "--cd", str(self.root), "--timeout", "0", "--log-dir", str(self.logs), "--", "--json"],
            input=b"hello\n", cwd=self.root, capture_output=True, timeout=12, env=env,
        )
        self.assertEqual(ok_res.returncode, 0, ok_res.stderr)
        meta = pipeline.parse_kv_output(ok_res.stdout.decode("utf-8"))
        self.assertEqual(meta["SESSION_ID"], "json-sess-99")
        self.assertEqual(meta["STATUS"], "ok")

        # Early exit 137 (e.g. OOM/external SIGKILL) with a 60m budget must NOT be reported as timeout.
        kill_res = subprocess.run(
            [BASH, str(self.script), "--cd", str(self.root), "--timeout", "60m", "--log-dir", str(self.logs)],
            input=b"hello\n", cwd=self.root, capture_output=True, timeout=12,
            env={**env, "FAKE_EXIT": "137"},
        )
        self.assertEqual(kill_res.returncode, 137, kill_res.stderr)
        kill_meta = pipeline.parse_kv_output(kill_res.stdout.decode("utf-8"))
        self.assertEqual(kill_meta["STATUS"], "error")
        self.assertEqual(kill_meta["SESSION_ID"], "json-sess-99")

    def test_guard_rejects_empty_command_and_locks_nonempty_lockfile(self) -> None:
        guard = pipeline.BUNDLED_SKILL / "scripts/codex_guard.py"
        bad = subprocess.run([sys.executable, str(guard), str(self.root), BASH], capture_output=True, timeout=10)
        self.assertEqual(bad.returncode, 2)
        # Pre-populate the lock file with bytes to ensure Windows msvcrt.locking still locks byte 0.
        with pipeline.codex_guard.lease(self.root) as lock:
            self.assertIsNotNone(lock)
            lock.write(b"stale-bytes")
            lock.flush()
            self.assertTrue(pipeline.codex_guard.busy(self.root))
        self.assertFalse(pipeline.codex_guard.busy(self.root))

    def wait_for(self, predicate) -> None:
        deadline = time.monotonic() + 6
        while not predicate():
            self.assertLess(time.monotonic(), deadline, "runner did not reach expected state")
            time.sleep(.05)


if __name__ == "__main__":
    unittest.main()
