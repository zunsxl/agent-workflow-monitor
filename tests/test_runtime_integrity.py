"""Isolated regressions for dispatch, handoff, reset and watchdog telemetry (no Git or agents)."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
ORCH_DIR = SCRIPT_DIR.parent / "orchestrator"
if str(ORCH_DIR) not in sys.path:
    sys.path.insert(0, str(ORCH_DIR))

import common
import dispatch
import pipeline
import run_history
import watchdog


class RuntimeIntegrity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "main checkout"
        self.worker = Path(tmp.name) / "worker"
        self.worker.mkdir()
        self.version = "v0.2.2"
        self.runtime = common.orchestrator_runtime_dir(self.repo)
        self.ver = self.runtime / self.version
        self.ver.mkdir(parents=True)
        self.args = ["--repo-root", str(self.repo), "--version", self.version]

    def test_review_chain_rejects_missing_stale_and_negative_results(self):
        sha = "a" * 40
        def check():
            run_history.check_review_chain(self.ver, sha, release=True)
        with self.assertRaises(ValueError):
            check()
        for stage in ("STAGE1-GATES", "DESIGN-REVIEW-v0.2.2", "ART-REVIEW-v0.2.2", "CODE-REVIEW-v0.2.2"):
            _, _, log = run_history.reserve_dispatch(self.ver, stage)
            verdict = "APPROVED" if stage.startswith("CODE") else "PASS"
            decision = "- **Decision:** **PASS** (exit code `0`)" if stage == "STAGE1-GATES" else f"Verdict: {verdict}"
            log.write_text(f"Base SHA: {sha}\n{decision}\n=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-15T01:00:00Z ===\n")
        check()
        with self.assertRaises(ValueError):
            run_history.check_review_chain(self.ver, "b" * 40, release=True)
        log.write_text(log.read_text().replace("APPROVED", "REJECTED"))
        with self.assertRaises(ValueError):
            check()
        log.write_text(log.read_text().replace("REJECTED", "APPROVED"))
        time.sleep(0.02)
        run_history.reserve_dispatch(self.ver, "REM0-NEW")
        with self.assertRaises(ValueError):
            check()

    def test_worker_receives_run_pinned_packet_and_fresh_attempts(self):
        text = "packet\n" + "π" * 90000 + "\nverification map\n"
        argv = ["launch", *self.args, "--ticket", "REM0-TA", "--mode", "qg-fix", "--role", "implementer",
                "--runtime", "auto", "--spec", "test.md", "--worktree", str(self.worker), "--base-sha", "abcdef0",
                "--parent-id", "REM0-IMP", "--downstream-owner", "ARCH-009"]
        with (
            mock.patch.object(dispatch, "_preflight_launch_guards"),
            mock.patch.object(dispatch, "create_isolated_worktree"),
            mock.patch.object(dispatch, "build_review_brief_markdown", return_value=text),
            mock.patch.object(dispatch, "_spawn_detached_child", return_value=(1, 1, 1)) as spawn,
            redirect_stdout(io.StringIO()),
        ):
            for expected, requested in [(2, 2), (3, 2), (4, 1)]:
                self.assertEqual(dispatch.main([*argv, "--attempt", str(requested)]), 0)
                ctx, prompt = spawn.call_args.args
                self.assertEqual(ctx.attempt, expected)
                self.assertEqual("RESUME ATTEMPT" in prompt, requested > 1)
                self.assertTrue(ctx.brief_path.is_absolute())
                self.assertEqual(prompt.count(str(ctx.brief_path)), 2)
                self.assertEqual((self.worker / ctx.brief_path).read_text(encoding="utf-8"), text)
                sha = hashlib.sha256(text.encode()).hexdigest()
                self.assertIn(sha, prompt)
                meta = json.loads((self.runtime / "active/REM0-TA.json").read_text())
                self.assertEqual((meta["brief_sha256"], meta["attempt"]), (sha, expected))
                self.assertEqual((meta["parent_id"], meta["downstream_owner"]), ("REM0-IMP", "ARCH-009"))
            self.assertEqual(len({c.args[0].brief_path for c in spawn.call_args_list}), 3)
            self.assertEqual(len(list(self.ver.glob("*.log"))), 3)
            ctx.brief_path.write_text("tampered")
            with self.assertRaisesRegex(RuntimeError, "mismatched"):
                dispatch._preflight_brief(ctx)
            ctx.brief_path.unlink()
            with self.assertRaisesRegex(RuntimeError, "Unreadable"):
                dispatch._preflight_brief(ctx)
            self.worker.rmdir()
            with self.assertRaises(FileNotFoundError):
                dispatch.main(argv)
            self.assertEqual(spawn.call_count, 3)
            self.assertEqual(len(list(self.ver.glob("*.log"))), 3)

    def test_wrapper_verifies_receipt_before_agent_start(self):
        args = dispatch.argparse.ArgumentParser()
        dispatch._add_launch_parser(args.add_subparsers())
        parsed = args.parse_args(["launch", *self.args, "--ticket", "REM0-TA", "--mode", "qg-fix", "--role", "implementer",
                                  "--runtime", "auto", "--spec", "test.md", "--worktree", str(self.worker), "--base-sha", "abcdef0"])
        ctx = dispatch._resolve_launch_context(parsed, self.repo)
        ctx.brief_sha256 = hashlib.sha256(b"packet").hexdigest()
        marker = self.runtime / "active/REM0-TA.exit.json"
        child = [sys.executable, "-c", "print('test-agent-started')"]
        popen = subprocess.Popen
        wrappers = []

        def capture_wrapper(*args, **kwargs):
            wrappers.append(popen(*args, **kwargs))
            return wrappers[-1]

        for packet, rc in [("packet", 0), ("changed", 2)]:
            common.atomic_write_text(ctx.brief_path, packet)
            with (mock.patch.object(dispatch, "build_dispatch_command", return_value=child),
                  mock.patch.object(dispatch.subprocess, "Popen", side_effect=capture_wrapper)):
                dispatch._spawn_detached_child(ctx, "test prompt")
            self.assertEqual(wrappers[-1].wait(timeout=5), rc)
            result = json.loads(marker.read_text())
            self.assertEqual(result["exit_code"], rc)
            self.assertEqual(result["brief_sha256"], hashlib.sha256(packet.encode()).hexdigest())
            self.assertEqual("test-agent-started" in ctx.log_path.read_text().splitlines(), rc == 0)
            self.assertEqual(result["exit_reason"], "packet_mismatch" if rc else "")

    def test_reset_preserves_provenance_and_legacy_high_water(self):
        sid = "ARCH-006"
        stem = f"{sid}-20261214-213905"
        rid = stem + "-ffff"
        log = self.ver / f"{stem}.log"
        log.write_text(f"Ticket ID: {sid}\nRun ID: {rid}\nAttempt: 7\nCaused By: REM0-IMP\nDownstream Owner: ARCH-009\nBase SHA: abcdef0\n")
        sibling = self.ver / f"{sid}-FIX-20261214-214000.log"
        sibling.write_text("Attempt: 99\nBase SHA: 9999999\n")
        self.assertEqual(pipeline._latest_ticket_run_info(self.repo, self.version, sid), (7, "abcdef0"))
        common.atomic_write_text(self.ver / f"prompts/{rid}.prompt.txt", "prompt")
        common.atomic_write_text(self.ver / f"briefs/{rid}.md", "packet")
        common.atomic_write_text(self.ver / f"briefs/{sid}.md", "canonical")
        sibling_prompt = self.ver / f"prompts/{sid}-FIX-20261214-214000-beef.prompt.txt"
        sibling_prompt.write_text("other")
        common.atomic_write_json(self.runtime / f"active/{sid}.exit.json", {"version": self.version, "run_id": rid, "exit_code": -15})
        foreign = self.runtime / f"active/{sid}.json"
        common.atomic_write_json(foreign, {"version": "v0.2.1", "pid": 1})
        output = io.StringIO()
        with (mock.patch.object(pipeline, "run_git", return_value=subprocess.CompletedProcess([], 0, "", "")),
              mock.patch.object(pipeline, "_terminate_pgid") as terminate, redirect_stdout(output)):
            self.assertEqual(pipeline.main(["stage-reset", *self.args, "--stage", sid]), 0)
            terminate.assert_not_called()
        manifest = Path(json.loads(output.getvalue())["reset_manifest"])
        record = json.loads(manifest.read_text())
        self.assertEqual(record["status"], "reset")
        self.assertEqual(record["runs"][0]["Run ID"], rid)
        self.assertEqual(record["runs"][0]["Caused By"], "REM0-IMP")
        self.assertEqual(record["runs"][0]["Downstream Owner"], "ARCH-009")
        for name in (log.name, f"prompts/{rid}.prompt.txt", f"briefs/{rid}.md", f"briefs/{sid}.md", f"active/{sid}.exit.json"):
            self.assertTrue((manifest.parent / name).is_file(), name)
        self.assertFalse(log.exists())
        self.assertTrue(sibling.exists() and sibling_prompt.exists() and foreign.exists())
        self.assertEqual(pipeline._latest_ticket_run_info(self.repo, self.version, sid), (0, ""))
        self.assertEqual(run_history.reserve_dispatch(self.ver, sid, 2)[0], 8)

    def test_concurrent_attempts_are_distinct(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            runs = list(pool.map(lambda _: run_history.reserve_dispatch(self.ver, "ARCH-006", 2), range(6)))
        self.assertEqual(sorted(n for n, _, _ in runs), list(range(2, 8)))
        self.assertEqual(len({path for _, _, path in runs}), 6)

    def test_orchestrator_exit_zero_blocked_then_resumed(self):
        result = {"status": "blocked", "owner_action": "Resolve handoff", "outstanding_ids": ["ARCH-003", "STAGE1-GATES"]}

        def fake_child(cmd, **kwargs):
            prompt_files = sorted((self.ver / "prompts").glob("*.prompt.txt"))
            self.assertTrue(prompt_files)
            self.assertIn("ORCHESTRATOR_RESULT:", prompt_files[-1].read_text(encoding="utf-8"))
            kwargs["stdout"].write("ORCHESTRATOR_RESULT: " + json.dumps(result) + "\n")
            return mock.Mock(pid=9999999, wait=mock.Mock(return_value=0))

        with (
            mock.patch.object(pipeline, "run_git", return_value=subprocess.CompletedProcess([], 0, "abcdef0", "")),
            mock.patch.object(pipeline, "_ensure_watchdog"),
            mock.patch.object(pipeline.subprocess, "Popen", side_effect=fake_child),
        ):
            for attempt in (1, 2):
                rc = pipeline.main(["run", *self.args, "--skip-architect", "--resume-orchestrator"])
                self.assertEqual(rc, 3 if attempt == 1 else 0)
                state = json.loads((self.ver / "pipeline-state.json").read_text())
                stage = state["stages"]["ORCHESTRATOR"]
                marker = json.loads((self.runtime / "active/ORCHESTRATOR.exit.json").read_text())
                for target in (state, stage, marker):
                    for field, value in result.items():
                        self.assertEqual(target[field], value)
                self.assertEqual(stage["exit_code"], 0)
                self.assertEqual(marker["exit_code"], 0)
                self.assertEqual(marker["attempt"], attempt)
                self.assertEqual(state["completed_utc"] is None, attempt == 1)
                result = {"status": "completed", "owner_action": "", "outstanding_ids": []}

    def test_uncertified_completion_is_not_success(self):
        path = self.ver / "legacy.log"
        path.write_text("Halted before Stage 1. Pending: ARCH-006\nOwner action: inspect verification\n")
        legacy = pipeline._orchestrator_outcome(0, path)
        self.assertEqual(legacy["status"], "blocked")
        self.assertEqual(legacy["outstanding_ids"], ["ARCH-006"])
        self.assertEqual(legacy["owner_action"], "inspect verification")
        for body in ("", "OK", "ORCHESTRATOR_RESULT: broken", 'ORCHESTRATOR_RESULT: {"status":"completed","owner_action":"","outstanding_ids":["ARCH-002"]}'):
            path.write_text(body)
            self.assertEqual(pipeline._orchestrator_outcome(0, path)["status"], "blocked")
        path.write_text('ORCHESTRATOR_RESULT: {"status":"completed","owner_action":"","outstanding_ids":[]}')
        self.assertEqual(pipeline._orchestrator_outcome(1, path)["status"], "failed")

    def test_bounded_flat_directory_and_owned_scope(self):
        other = self.worker / "unrelated"
        other.mkdir()
        for n in range(20):
            (other / f"{n}.log").write_text("xx")
        owned = self.worker / "Source"
        owned.mkdir()
        (owned / "build.log").write_text("123")
        with mock.patch.object(watchdog, "FS_WALK_MAX_ENTRIES", 5):
            self.assertTrue(watchdog.walk_fs_signature(self.worker, None)[2])
            self.assertEqual(watchdog.walk_fs_signature(self.worker, None, bounds=["Source/**"])[1:], (3, False))
        with mock.patch.object(watchdog.time, "monotonic", side_effect=[0, 0, 0, 2]):
            self.assertEqual(watchdog._walk_bounded_dir(other, 1, None)[1:], (4, True))
        self.assertTrue(watchdog.walk_fs_signature(self.worker, None, timeout_sec=0)[2])

    def test_degradation_and_recovery_are_distinct_from_liveness(self):
        daemon = watchdog.WatchdogDaemon(self.repo, interval_sec=30)
        daemon.pid_path.write_text(str(daemon.my_pid))
        sid = "ARCH-006"
        meta = {"ticket_id": sid, "pid": 123, "run_id": "run1", "worktree": str(self.worker)}
        common.atomic_write_json(daemon.active_dir / f"{sid}.json", meta)
        procs = {123: {"state": "S", "ppid": 1, "pgid": 123, "starttime": 1}}
        with (
            mock.patch.object(daemon, "_check_disk_space"),
            mock.patch.object(watchdog, "query_windows_workers", return_value=({"crash": [], "ue": [], "dcc": []}, False, "")),
            mock.patch.object(watchdog, "scan_all_procs", return_value=procs),
            mock.patch.object(watchdog, "read_proc_io_bytes", return_value=None),
            mock.patch.object(watchdog, "walk_fs_signature", side_effect=[(10, 8, False), (9, 3, True), (8, 4, True), (10, 8, False)]),
        ):
            good = daemon.run_tick()["tickets"][sid]["last_fs_probe_success_epoch"]
            self.assertIsNotNone(good)
            for n in (1, 2):
                status = daemon.run_tick()
                self.assertEqual(status["state"], "RUNNING")
                self.assertTrue(status["degraded"])
                self.assertEqual(status["fs_probe_degraded_tickets"], [sid])
                self.assertEqual(status["tickets"][sid]["last_fs_probe_success_epoch"], good)
                self.assertEqual(status["tickets"][sid]["fs_probe_failures"], n)
                self.assertEqual(daemon.ticket_state[sid]["prev_fs_sig"], (10, 8))
            self.assertEqual(daemon.alerts_count, 1)
            ok, message, _ = watchdog.check_watchdog_health(self.repo)
            self.assertTrue(ok)
            self.assertIn("degraded", message)
            recovered = daemon.run_tick()
            self.assertFalse(recovered["degraded"])
            self.assertEqual(recovered["tickets"][sid]["fs_probe_failures"], 0)
            self.assertIsNone(daemon._init_ticket_state(sid, time.time(), "run2")["last_fs_probe_success_epoch"])

    def test_tick_deadline_shared_across_tickets(self):
        daemon = watchdog.WatchdogDaemon(self.repo, interval_sec=30)
        entries = [(self.worker, {"ticket_id": str(n)}) for n in range(4)]
        with (
            mock.patch.object(daemon, "_load_active_tickets", return_value=entries),
            mock.patch.object(daemon, "_check_disk_space"),
            mock.patch.object(watchdog, "query_windows_workers", return_value=({"crash": [], "ue": [], "dcc": []}, False, "")),
            mock.patch.object(watchdog, "scan_all_procs", return_value={}),
            mock.patch.object(daemon, "_evaluate_ticket", return_value=None) as evaluate,
            mock.patch.object(watchdog.time, "monotonic", side_effect=[0, 1, 1, 3, 5, 7, 7]),
        ):
            daemon.run_tick()
            deadlines = [call.args[0].fs_deadline for call in evaluate.call_args_list]
            self.assertEqual(deadlines[0], 2.5)
            self.assertLessEqual(max(deadlines), 7)
