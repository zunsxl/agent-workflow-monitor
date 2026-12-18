"""Codex remediation worker & bundled runner regression tests (real Bash wrapper, no network)."""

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


@unittest.skipUnless(BASH, "Codex remediation needs Bash (Git Bash on Windows)")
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
        stack.enter_context(patch.object(pipeline, "_git_branch_and_base", return_value=("feat/pr", "main")))
        stack.enter_context(patch.object(pipeline, "_git_tree_fingerprint", return_value=(False, "")))
        self.publish = stack.enter_context(
            patch.object(pipeline, "_commit_and_push_remediation", return_value=("abc1234", True, ""))
        )
        stack.enter_context(patch.object(pipeline, "_ACTIVE_RUNS", {}))

    def _run_remediation(self, script: str) -> dict:
        self.runner.write_bytes((WRAPPER + script + "\n").encode("utf-8"))
        with patch.object(threading, "excepthook") as uncaught:
            code, response = pipeline.spawn_remediation(
                self.project,
                source_stage=pipeline.QUALITY_GATES_STAGE_ID,
                findings="Fix café ☕",
            )
            self.assertEqual(code, 200, response)
            project_id = self.project["id"]
            with pipeline._LOCK:
                thread = pipeline._ACTIVE_RUNS.get(project_id, {}).get("thread")
            if thread is not None:
                thread.join(timeout=15)
                self.assertFalse(thread.is_alive(), "Remediation worker did not exit")
            uncaught.assert_not_called()
        self.assertNotIn(project_id, pipeline._ACTIVE_RUNS)
        state = pipeline._load_project_state(self.orch)
        self.assertTrue(state["remediations"], "Remediation record missing")
        rec = state["remediations"][0]
        self.assertIsNone(rec["pid"])
        self.assertTrue(rec["finished_utc"])
        self.assertTrue((Path(rec["run_log_dir"]) / "args.txt").is_file(), "Stub did not execute")
        return rec

    def test_missing_or_inconsistent_metadata_never_commits(self) -> None:
        all_cases = (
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
        )
        # 1. Verify all 17 malformed/inconsistent metadata cases directly in-process
        #    through parse_kv_output + _invoke_codex + _execute_remediation_sync.
        self.runner.write_bytes(WRAPPER.encode("utf-8"))

        class _NoopJob:
            handle = None

            def __init__(self, _proc) -> None:
                pass

            def terminate(self) -> bool:
                return False

            def close(self) -> None:
                pass

        for idx, (metadata, rc) in enumerate(all_cases, start=1):
            with self.subTest(in_process=True, metadata=metadata, rc=rc):
                self.publish.reset_mock()

                class _FakePopen:
                    pid = os.getpid()

                    def __init__(self, _cmd, *, stdout=None, stderr=None, **_kw) -> None:
                        if stdout is not None:
                            stdout.write((metadata + "\n").encode("utf-8"))
                            stdout.flush()

                    def wait(self, timeout=None) -> int:
                        return rc

                    def poll(self) -> int:
                        return rc

                with (
                    patch.object(pipeline.subprocess, "Popen", _FakePopen),
                    patch.object(pipeline, "_WindowsJob", _NoopJob),
                    patch.object(pipeline.codex_guard, "workspace_root", return_value=self.orch.parent),
                ):
                    ok, rec = pipeline._execute_remediation_sync(
                        self.project["id"],
                        self.orch.parent,
                        self.orch,
                        source_stage=pipeline.QUALITY_GATES_STAGE_ID,
                        findings_text="Fix café ☕",
                        pass_number=idx,
                        active_ctx={},
                    )
                self.assertFalse(ok)
                self.publish.assert_not_called()
                self.assertEqual(rec["status"], "failed")
                self.assertTrue(rec["error"])

        # 2. Execute 3 representative end-to-end Bash wrapper cases through the real
        #    worker thread + codex_guard.py.
        for label, metadata, rc in (
            ("missing_status", "EXIT_CODE=0", 0),
            ("status_ok_rc_1", "STATUS=ok\nEXIT_CODE=0", 1),
            ("early_sigkill_137", "", 137),
        ):
            with self.subTest(e2e_bash=label, metadata=metadata, rc=rc):
                self.publish.reset_mock()
                rec = self._run_remediation(f"printf '%s\\n' '{metadata}'\nexit {rc}")
                self.publish.assert_not_called()
                self.assertEqual(rec["status"], "failed")
                self.assertTrue(rec["error"])

    def test_invalid_utf8_on_both_streams_does_not_lose_unicode_or_valid_result(self) -> None:
        rec = self._run_remediation(r"""
printf 'diagnostic: \377\n'
printf 'warning: \376\n' >&2
printf '完成 ☕ \377\n' > "$log_dir/report-雪.md"
printf 'LAST_MESSAGE_FILE=%s\n' "$log_dir/report-雪.md"
""" + OK)
        self.assertEqual(rec["status"], "completed")
        self.publish.assert_called_once()
        self.assertEqual(pipeline._safe_read_text(Path(rec["last_message_path"])), "完成 ☕ \ufffd")

    def test_utf8_preview_and_json_session_recovery(self) -> None:
        log = self.orch / "test.log"
        log.write_bytes("雪☕".encode())
        self.assertEqual(pipeline._safe_read_text(log, max_bytes=4), "雪\n\n[Truncated 3 bytes]")
        log.write_bytes(b'bad: \xff\r\n{"type":"thread.started","thread_id":"native-2"}\r\n')
        self.assertEqual(pipeline._extract_session_id_from_log(log), "native-2")
        # Flag-like or malformed session IDs in logs must be ignored.
        log.write_bytes(b'session id: --last\r\n{"type":"thread.started","thread_id":"--all"}\r\n')
        self.assertEqual(pipeline._extract_session_id_from_log(log), "")

    def test_reconcile_waits_for_surviving_codex_child_then_marks_failed(self) -> None:
        root = self.orch.parent.resolve()
        st = pipeline._load_project_state(self.orch)
        run_dir = self.orch / "persistence" / "runs" / "rem-crash"
        run_dir.mkdir(parents=True)
        (run_dir / "run-1.log").write_bytes(b"session id: sess-live\r\n")
        st["workspace_root"] = str(root)
        st["remediations"].append({
            "id": "REM-1",
            "source_stage": pipeline.QUALITY_GATES_STAGE_ID,
            "pass_number": 1,
            "status": "running",
            "sandbox": pipeline.DEFAULT_SANDBOX,
            "run_log_dir": str(run_dir),
            "raw_log_path": "",
            "last_message_path": "",
            "pid": 99999999,
            "pid_starttime": "stale",
            "monitor_pid": 99999998,
            "monitor_starttime": "stale",
        })
        pipeline._save_project_state(self.orch, st)
        with pipeline.codex_guard.lease(root) as lock:
            self.assertIsNotNone(lock)
            while_alive = pipeline.get_persistence_state(self.project)["remediations"][0]
            self.assertEqual(while_alive["status"], "running")
            self.assertEqual(while_alive["session_id"], "sess-live")
        after_exit = pipeline.get_persistence_state(self.project)["remediations"][0]
        self.assertEqual(after_exit["status"], "failed")
        self.assertEqual(after_exit["session_id"], "sess-live")

    def test_native_runtime_command_wraps_extensionless_shebang_on_windows(self) -> None:
        import agent_runtime

        shim = self.orch / "agy-shim"
        shim.write_bytes(b"#!/usr/bin/env bash\necho ok\n")
        with patch.dict(os.environ, {"WORKFLOW_AGY_BIN": str(shim)}):
            cmd = agent_runtime.resolve_runtime_command_prefix("agy")
        if os.name == "nt":
            self.assertEqual(cmd, [pipeline._bash(), str(shim)])
        else:
            self.assertEqual(cmd, [str(shim)])

    def test_remediation_crash_never_commits(self) -> None:
        self.runner.write_bytes((WRAPPER + "echo 'bad output'\nexit 0\n").encode())
        ok, rec = pipeline._execute_remediation_sync(
            self.project["id"],
            self.orch.parent,
            self.orch,
            source_stage=pipeline.QUALITY_GATES_STAGE_ID,
            findings_text="repair",
            pass_number=1,
            active_ctx={},
        )
        self.assertFalse(ok)
        self.assertEqual(rec["status"], "failed")
        self.publish.assert_not_called()

    def test_thread_start_failure_does_not_strand_admission_lock(self) -> None:
        self.runner.write_bytes(WRAPPER.encode())
        with (patch.object(pipeline.codex_guard, "workspace_root", return_value=self.orch.parent),
              patch.object(threading.Thread, "start", side_effect=RuntimeError("no threads"))):
            code, _ = pipeline.spawn_remediation(
                self.project,
                source_stage=pipeline.QUALITY_GATES_STAGE_ID,
                findings="first attempt",
            )
        self.assertEqual(code, 500)
        self.assertFalse(pipeline._ACTIVE_RUNS)
        self.assertEqual(self._run_remediation(OK)["status"], "completed")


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
                self.assertEqual(
                    pipeline.activate_pr(
                        project,
                        {"number": 7, "title": "[PERSISTENT] Dup", "head_branch": "feat/x", "base_branch": "main"},
                    )[0],
                    409,
                )
                self.assertEqual(pipeline.start_stage(project, stage_id=pipeline.ORCHESTRATOR_STAGE_ID)[0], 409)
                self.assertEqual(pipeline.spawn_remediation(project, source_stage=pipeline.QUALITY_GATES_STAGE_ID)[0], 409)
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
