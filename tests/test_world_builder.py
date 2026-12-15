#!/usr/bin/env python3
"""Unit, dispatcher, lifecycle, and HTTP tests for the World Builder Pipeline."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import server  # noqa: E402
import world_builder as wb  # noqa: E402
import world_builder_dispatch as wbd  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_sample_twom_repo(root: Path, version: str = "0.2.2") -> Path:
    repo = root / "the-winds-of-murim"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")

    (repo / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    (repo / "TheWindsOfMurim.uproject").write_text("{}\n", encoding="utf-8")
    (repo / "Staging" / "Meshes" / "Shuangjin" / "Details").mkdir(parents=True, exist_ok=True)
    (repo / "Staging" / "Meshes" / "Shuangjin" / "Details" / "README.txt").write_text("base\n", encoding="utf-8")
    (repo / "tools" / "dcc").mkdir(parents=True, exist_ok=True)
    (repo / "tools" / "dcc" / "build_shuangjin_details.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tools" / "city").mkdir(parents=True, exist_ok=True)
    (repo / "tools" / "city" / "build_layout.py").write_text("# layout\n", encoding="utf-8")
    (repo / "Source" / "MurimCore").mkdir(parents=True, exist_ok=True)
    (repo / "Source" / "MurimCore" / "Core.cpp").write_text("// core\n", encoding="utf-8")
    (repo / "Saved" / "Logs" / "orchestrator").mkdir(parents=True, exist_ok=True)

    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", f"Initial v{version}")
    _git(repo, "tag", f"v{version}")
    return repo


class TestWorldBuilderCore(unittest.TestCase):
    def test_two_stage_timings_and_1hr_cap(self) -> None:
        hard, soft, grace = wb.compute_two_stage_timings(3600)
        self.assertEqual((hard, soft, grace), (3600, 3000, 600))

        # Clamp > 1 hour down to 60m
        hard_over, soft_over, grace_over = wb.compute_two_stage_timings(99999)
        self.assertEqual((hard_over, soft_over, grace_over), (3600, 3000, 600))

        # Clamp tiny value up to 5m minimum
        hard_low, soft_low, grace_low = wb.compute_two_stage_timings(30)
        self.assertEqual(hard_low, wb.MIN_DURATION_SEC)
        self.assertLess(soft_low, hard_low)
        self.assertEqual(soft_low + grace_low, hard_low)

    def test_scope_allowlist_and_denylist(self) -> None:
        res_ok = wb.check_scope_paths(
            [
                "Staging/Meshes/Shuangjin/Details/lantern.fbx",
                "tools/dcc/build_shuangjin_details.py",
                "Content/Data/SJ_Stalls_D1_01.json",
                "Saved/Previews/d1_sheet.png",
                "VERSION",
            ],
            wb.TWOM_ALLOW_PATHS,
            wb.TWOM_DENY_PATHS,
        )
        self.assertTrue(res_ok["ok"])
        self.assertEqual(len(res_ok["allowed"]), 5)

        res_bad = wb.check_scope_paths(
            [
                "Source/MurimCore/Core.cpp",
                "Config/DefaultGame.ini",
                "quality-gates/run_gates.py",
                "docs/specs/v0.2.2.md",
                "../escape.txt",
                "README.md",
            ],
            wb.TWOM_ALLOW_PATHS,
            wb.TWOM_DENY_PATHS,
        )
        self.assertFalse(res_bad["ok"])
        self.assertEqual(len(res_bad["violations"]), 6)
        reasons = {v["path"]: v["reason"] for v in res_bad["violations"]}
        self.assertTrue(reasons["Source/MurimCore/Core.cpp"].startswith("denied_by:"))
        self.assertEqual(reasons["README.md"], "outside_allowlist")

    def test_version_increment_and_repeat_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_sample_twom_repo(Path(td), "0.2.2")
            info = wb.compute_next_persistence_tag(repo, "main")
            self.assertEqual(info["base_version"], "v0.2.2")
            self.assertEqual(info["next_tag"], "v0.2.3-persistence")
            self.assertEqual(info["next_version_file"], "0.2.3-persistence")

            # Simulate existing v0.2.3-persistence tag -> next run suffixes .2
            _git(repo, "tag", "v0.2.3-persistence")
            info2 = wb.compute_next_persistence_tag(repo, "main")
            self.assertEqual(info2["next_tag"], "v0.2.3-persistence.2")

            _git(repo, "branch", "v0.2.3-persistence.2")
            info3 = wb.compute_next_persistence_tag(repo, "main")
            self.assertEqual(info3["next_tag"], "v0.2.3-persistence.3")

    def test_in_dev_guard_and_mutual_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_sample_twom_repo(Path(td), "0.2.2")
            orch = repo / "Saved" / "Logs" / "orchestrator"

            # Clean main -> allowed
            g_clean = wb.check_world_builder_guard(repo, orch)
            self.assertTrue(g_clean["allowed"])
            self.assertEqual(g_clean["next_tag"], "v0.2.3-persistence")

            # Open spec PR -> soft block (overridable)
            g_pr = wb.check_world_builder_guard(
                repo,
                orch,
                open_dev_prs=[{"number": 42, "headRefName": "v0.2.3-spec"}],
            )
            self.assertFalse(g_pr["allowed"])
            self.assertTrue(g_pr["can_override"])
            self.assertEqual(len(g_pr["hard_blocks"]), 0)

            # Active release pipeline -> hard block (NOT overridable)
            g_rel = wb.check_world_builder_guard(repo, orch, release_pipeline_active=True)
            self.assertFalse(g_rel["allowed"])
            self.assertFalse(g_rel["can_override"])
            self.assertTrue(any("Release Pipeline" in r for r in g_rel["hard_blocks"]))

            # Dirty tree -> soft block
            (repo / "Staging" / "Meshes" / "Shuangjin" / "Details" / "dirty.txt").write_text("x\n", encoding="utf-8")
            g_dirty = wb.check_world_builder_guard(repo, orch)
            self.assertFalse(g_dirty["allowed"])
            self.assertTrue(g_dirty["can_override"])


class TestWorldBuilderDispatcherAndLifecycle(unittest.TestCase):
    def test_worker_cap_disjoint_leases_scope_rejection_and_clean_merge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_sample_twom_repo(Path(td), "0.2.2")
            orch = repo / "Saved" / "Logs" / "orchestrator"
            mgr = wb.WorldBuilderManager()

            def _lead_driver(wt: Path, st: dict) -> int:
                run_dir = Path(st["run_dir"])
                # 1. Spawn worker 1 inside Staging/Meshes/Shuangjin/Details/
                cmd_w1 = json.dumps(
                    [
                        sys.executable,
                        "-c",
                        (
                            "import pathlib, subprocess;"
                            "p = pathlib.Path('Staging/Meshes/Shuangjin/Details/lantern_d1.txt');"
                            "p.write_text('lantern mesh\\n');"
                            "subprocess.check_call(['git','add','-A']);"
                            "subprocess.check_call(['git','commit','-m','add lantern d1'])"
                        ),
                    ]
                )
                rc1 = wbd.main(
                    [
                        "--run-dir",
                        str(run_dir),
                        "spawn",
                        "--id",
                        "w1-d1",
                        "--title",
                        "D1 lanterns",
                        "--leases",
                        "Staging/Meshes/Shuangjin/Details/lantern_d1.txt",
                        "--prompt",
                        "add lantern",
                        "--custom-cmd-json",
                        cmd_w1,
                    ]
                )
                assert rc1 == 0

                # 2. Overlapping lease MUST be rejected while w1-d1 holds it
                rc_overlap = wbd.main(
                    [
                        "--run-dir",
                        str(run_dir),
                        "spawn",
                        "--id",
                        "w2-overlap",
                        "--title",
                        "Overlap test",
                        "--leases",
                        "Staging/Meshes/Shuangjin/Details/",
                        "--prompt",
                        "overlap",
                        "--custom-cmd-json",
                        cmd_w1,
                    ]
                )
                assert rc_overlap == 1

                # 3. Denied path lease MUST be rejected BEFORE spawning
                rc_denied = wbd.main(
                    [
                        "--run-dir",
                        str(run_dir),
                        "spawn",
                        "--id",
                        "w-denied",
                        "--title",
                        "Forbidden C++",
                        "--leases",
                        "Source/MurimCore/Core.cpp",
                        "--prompt",
                        "bad",
                        "--custom-cmd-json",
                        cmd_w1,
                    ]
                )
                assert rc_denied == 1

                # 4. Spawn worker 2 on a disjoint lease that illegally edits Source/MurimCore/Core.cpp
                cmd_rogue = json.dumps(
                    [
                        sys.executable,
                        "-c",
                        (
                            "import pathlib, subprocess;"
                            "pathlib.Path('Source/MurimCore/Core.cpp').write_text('// hacked\\n');"
                            "subprocess.check_call(['git','add','-A']);"
                            "subprocess.check_call(['git','commit','-m','rogue cpp edit'])"
                        ),
                    ]
                )
                rc2 = wbd.main(
                    [
                        "--run-dir",
                        str(run_dir),
                        "spawn",
                        "--id",
                        "w2-rogue",
                        "--title",
                        "Rogue worker",
                        "--leases",
                        "tools/dcc/build_shuangjin_details.py",
                        "--prompt",
                        "edit dcc",
                        "--custom-cmd-json",
                        cmd_rogue,
                    ]
                )
                assert rc2 == 0

                # 5. Wait for both workers (event-driven)
                assert wbd.main(["--run-dir", str(run_dir), "wait", "--ids", "w1-d1,w2-rogue", "--timeout", "30"]) == 0

                # 6. Merge w1-d1 -> succeeds; merge w2-rogue -> rejected with scope violation (exit 3)
                assert wbd.main(["--run-dir", str(run_dir), "merge", "--id", "w1-d1"]) == 0
                assert wbd.main(["--run-dir", str(run_dir), "merge", "--id", "w2-rogue"]) == 3

                # 7. Test wrap-up signal blocks further spawns
                (run_dir / "wrap-up.signal").write_text("now\n", encoding="utf-8")
                rc_wrap = wbd.main(
                    [
                        "--run-dir",
                        str(run_dir),
                        "spawn",
                        "--id",
                        "w3-late",
                        "--title",
                        "Late worker",
                        "--leases",
                        "tools/dcc/build_shuangjin_details.py",
                        "--prompt",
                        "late",
                        "--custom-cmd-json",
                        cmd_w1,
                    ]
                )
                assert rc_wrap == 2
                return 0

            code, resp = mgr.start_run(
                repo,
                orch,
                duration_sec=3600,
                max_workers=8,
                focus_brief="Shuangjin D1 lanterns",
                dry_run_runner=_lead_driver,
            )
            self.assertEqual(code, 200)
            run_id = resp["run"]["run_id"]

            # Wait for lifecycle thread to finish
            deadline = time.time() + 20
            while mgr.is_running(repo) and time.time() < deadline:
                time.sleep(0.1)

            final = wb.load_world_builder_run(orch, run_id)
            self.assertIsNotNone(final)
            self.assertEqual(final["status"], "completed")
            self.assertTrue(final["local_tag_created"])
            self.assertEqual(final["tag"], "v0.2.3-persistence")

            wt = Path(final["worktree_path"])
            self.assertTrue((wt / "Staging" / "Meshes" / "Shuangjin" / "Details" / "lantern_d1.txt").is_file())
            self.assertEqual((wt / "Source" / "MurimCore" / "Core.cpp").read_text(encoding="utf-8"), "// core\n")
            self.assertEqual((wt / "VERSION").read_text(encoding="utf-8").strip(), "0.2.3-persistence")

            # Verify local tag & report & events exist
            tags = _git(repo, "tag", "-l").splitlines()
            self.assertIn("v0.2.3-persistence", tags)
            run_dir = Path(final["run_dir"])
            self.assertTrue((run_dir / "REPORT.md").is_file())
            self.assertTrue((run_dir / "asset-delta.json").is_file())
            events = wb.read_events(run_dir)
            ev_types = {e["type"] for e in events}
            self.assertIn("worker_merged", ev_types)
            self.assertIn("scope_violation", ev_types)
            self.assertIn("tag_created", ev_types)

            # Cleanup worktree preserves branch & tag
            c_code, c_resp = mgr.cleanup_worktree(repo, orch, run_id)
            self.assertEqual(c_code, 200)
            self.assertFalse(wt.exists())
            self.assertIn("v0.2.3-persistence", _git(repo, "tag", "-l").splitlines())

    def test_worker_cap_enforces_upper_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_sample_twom_repo(Path(td), "0.2.2")
            orch = repo / "Saved" / "Logs" / "orchestrator"
            mgr = wb.WorldBuilderManager()

            def _cap_driver(wt: Path, st: dict) -> int:
                run_dir = Path(st["run_dir"])
                sleep_cmd = json.dumps([sys.executable, "-c", "import time; time.sleep(2.5)"])
                assert (
                    wbd.main(
                        [
                            "--run-dir",
                            str(run_dir),
                            "spawn",
                            "--id",
                            "w1",
                            "--leases",
                            "Staging/Meshes/Shuangjin/Details/a.txt",
                            "--prompt",
                            "a",
                            "--custom-cmd-json",
                            sleep_cmd,
                        ]
                    )
                    == 0
                )
                assert (
                    wbd.main(
                        [
                            "--run-dir",
                            str(run_dir),
                            "spawn",
                            "--id",
                            "w2",
                            "--leases",
                            "Staging/Meshes/Shuangjin/Details/b.txt",
                            "--prompt",
                            "b",
                            "--custom-cmd-json",
                            sleep_cmd,
                        ]
                    )
                    == 0
                )
                # Cap is 2 -> 3rd concurrent spawn MUST fail
                rc3 = wbd.main(
                    [
                        "--run-dir",
                        str(run_dir),
                        "spawn",
                        "--id",
                        "w3",
                        "--leases",
                        "Staging/Meshes/Shuangjin/Details/c.txt",
                        "--prompt",
                        "c",
                        "--custom-cmd-json",
                        sleep_cmd,
                    ]
                )
                assert rc3 == 1
                assert wbd.main(["--run-dir", str(run_dir), "wait", "--ids", "w1,w2", "--timeout", "15"]) == 0
                return 0

            code, resp = mgr.start_run(repo, orch, max_workers=2, dry_run_runner=_cap_driver)
            self.assertEqual(code, 200)
            deadline = time.time() + 20
            while mgr.is_running(repo) and time.time() < deadline:
                time.sleep(0.1)
            final = wb.load_world_builder_run(orch, resp["run"]["run_id"])
            self.assertEqual(final["status"], "completed")
            mgr.cleanup_worktree(repo, orch, resp["run"]["run_id"])

    def test_blender_semaphore_runs_command(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "ran.txt"
            os.environ["WORKFLOW_WB_BLENDER_SEM"] = str(Path(td) / "sem")
            try:
                rc = wbd.main(
                    [
                        "blender-run",
                        "--max-slots",
                        "4",
                        "--",
                        sys.executable,
                        "-c",
                        f"import os, pathlib; pathlib.Path({str(out_file)!r}).write_text(os.environ.get('WORKFLOW_WB_BLENDER_CPU_ONLY',''))",
                    ]
                )
                self.assertEqual(rc, 0)
                self.assertEqual(out_file.read_text(encoding="utf-8"), "1")
            finally:
                os.environ.pop("WORKFLOW_WB_BLENDER_SEM", None)


class TestWorldBuilderHTTP(unittest.TestCase):
    def test_http_endpoints_csrf_and_mutual_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_sample_twom_repo(Path(td), "0.2.2")
            old_cfg = server.WorkflowHandler.config
            server.WorkflowHandler.config = server.MonitorConfig([repo], [])
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                # 1. GET /api/world-builder/state
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/world-builder/state") as r:
                    self.assertEqual(r.status, 200)
                    data = json.loads(r.read().decode("utf-8"))
                self.assertTrue(data["ok"])
                self.assertTrue(data["guard"]["allowed"])
                self.assertEqual(data["guard"]["next_tag"], "v0.2.3-persistence")
                self.assertEqual(data["config"]["max_workers_cap"], 8)

                # 2. POST without CSRF token -> 403
                req_no_csrf = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/world-builder/start",
                    data=json.dumps({"duration_sec": 3600}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_no_csrf)
                self.assertEqual(ctx.exception.code, 403)

                # 3. POST /api/world-builder/wrap-up when idle -> 404
                req_wrap = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/world-builder/wrap-up",
                    data=json.dumps({}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-CSRF-Token": server.CSRF_TOKEN,
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(req_wrap)
                self.assertEqual(ctx2.exception.code, 404)
            finally:
                httpd.shutdown()
                httpd.server_close()
                server.WorkflowHandler.config = old_cfg


if __name__ == "__main__":
    unittest.main()
