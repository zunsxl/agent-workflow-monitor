"""World Builder server boundaries; no network, CLI, Pi or real workers."""

import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import server


class WorldBuilderServerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "game"
        self.orch = self.repo / ".orchestrator"
        self.orch.mkdir(parents=True)
        (self.repo / ".git").mkdir()
        (self.repo / ".git/config").write_text('[remote "origin"]\nurl = https://github.com/Org/Game.git\n')
        self.script = self.repo / "tools/orchestrator/pipeline.py"
        self.script.parent.mkdir(parents=True)
        self.script.touch()
        self.project = dict(id="game", name="Game", github_slug="Org/Game", path=str(self.repo),
                            orch_dir=str(self.orch), local_cloned=True)
        self.projects = [self.project]
        self.config = server.MonitorConfig([], [])
        self.config.get_projects = lambda: self.projects
        self.manager = mock.Mock()
        self.manager.is_running.return_value = False
        self.manager.collect_ui_state.side_effect = lambda *args, **kw: {"ok": True, **kw}
        def guarded_start(*args, **kw):
            blocked = kw["pr_check_error"] or kw["open_dev_prs"] or kw["release_pipeline_active"]
            return (409 if blocked else 200), kw

        self.manager.start_run.side_effect = guarded_start
        self.manager.trigger_hard_stop.return_value = self.manager.trigger_wrap_up.return_value = (200, {"ok": True})
        self.auto = {"enabled": True, "seen_keys": set(), "stages": {"SOFTWARE-ARCHITECT": True}}
        for key, val in {"_CACHE": {}, "_PR_CACHE": {}, "_REPO_LOCKS": {}, "_SLUG_CACHE": {},
                         "_OVERSEER_ACTIVE": {}, "_ACTIVE_LAUNCHES": {}, "_AUTO_START_STATE": self.auto,
                         "WORLD_BUILDER_MANAGER": self.manager}.items():
            self.patch(server, key, new=val)
        self.patch(server.subprocess, "run", side_effect=AssertionError("unexpected subprocess"))
        self.spawn = self.patch(server.subprocess, "Popen", side_effect=AssertionError("unexpected launch"))
        self.patch(server, "get_role_defaults", return_value={})
        self.patch(server, "_find_live_ps_stage_pid", return_value=None)
        self.patch(server, "_fetch_pr_product_spec_text", return_value="")
        self.patch(server.shutil, "which", return_value="gh")
        self.gh = self.patch(server, "run_cmd", return_value="[]")

    def patch(self, obj, name, **kw):
        patch = mock.patch.object(obj, name, **kw)
        self.addCleanup(patch.stop)
        return patch.start()

    def request(self, action, body=None, **headers):
        h = object.__new__(server.WorkflowHandler)
        h.config = self.config
        h.path = action if action.startswith("/") else "/api/world-builder/" + action
        h.send_json = mock.Mock()
        if body is None:
            h.do_GET()
        else:
            payload = json.dumps(body).encode()
            h.headers = {"Content-Length": str(len(payload)), "X-CSRF-Token": server.CSRF_TOKEN, **headers}
            h.rfile = io.BytesIO(payload)
            h.do_POST()
        h.send_json.assert_called_once()
        args, kw = h.send_json.call_args
        return kw.get("status", 200), args[0]

    def linked(self, name):
        path = self.root / name
        path.mkdir()
        gd = self.repo / ".git/worktrees" / name
        gd.mkdir(parents=True)
        (gd / "commondir").write_text("../..\n")
        (path / ".git").write_text(f"gitdir: {gd}\n")
        (path / ".orchestrator").mkdir()
        (path / "tools/orchestrator").mkdir(parents=True)
        (path / "tools/orchestrator/pipeline.py").touch()
        return dict(self.project, id=name, path=str(path), orch_dir=str(path / ".orchestrator"))

    def test_cache_by_checkout_and_slug_preserves_both_heads_but_pm_only_sees_spec(self):
        self.gh.return_value = json.dumps([
            {"number": 1, "headRefName": "v1.2.3-impl"}, {"number": 2, "headRefName": "v1.2.3-spec"},
            {"number": 3, "headRefName": "v1.2.4-impl", "state": "CLOSED"}, {"number": 4, "headRefName": "other"}])
        snap = server.fetch_github_spec_prs(self.repo, self.orch, github_slug="org/game")
        self.assertEqual([p["number"] for p in snap["prs"]], [2])
        self.assertEqual(self.request("state")[1]["open_dev_prs"],
                         [{"number": 1, "branch": "v1.2.3-impl"}, {"number": 2, "branch": "v1.2.3-spec"}])
        self.gh.assert_called_once()
        other = self.linked("other")
        self.projects.append(other)
        self.gh.return_value = "[]"
        self.assertEqual(self.request("state?project=other")[1]["open_dev_prs"], [])
        self.assertEqual(self.gh.call_count, 2)

    def test_launch_forces_refresh_even_after_warm_clean_result_and_fails_closed(self):
        for suffix in ("impl", "spec"):
            with self.subTest(suffix=suffix):
                server._PR_CACHE.clear()
                self.gh.return_value = json.dumps([{"number": 23, "headRefName": "v1.2.3-" + suffix}])
                code, args = self.request("start", {})
                self.assertEqual(code, 409)
                self.assertEqual(args["open_dev_prs"][0]["number"], 23)
                self.gh.return_value = "[]"
                self.assertEqual(self.request("start", {})[0], 200)
                self.gh.return_value = ""
                code, args = self.request("start", {})
                self.assertEqual(code, 409)
                self.assertTrue(args["pr_check_error"])
                self.assertTrue(self.request("state")[1]["pr_check_error"])
        for raw in ("invalid", "{}", "[{}]", json.dumps([{"headRefName": "other"}] * 50)):
            self.gh.return_value = raw
            self.assertTrue(self.request("start", {})[1]["pr_check_error"])
        self.gh.side_effect = TimeoutError("offline")
        self.assertIn("offline", self.request("start", {})[1]["pr_check_error"])

    def test_only_confirmed_local_only_repository_skips_github(self):
        self.project["github_slug"] = ""
        self.patch(server, "_parse_github_slug", return_value=None)
        remote = self.patch(server, "_command_output", return_value="")
        self.assertEqual(self.request("start", {})[0], 200)
        for response in (None, "origin\n"):
            remote.return_value = response
            self.assertTrue(self.request("start", {})[1]["pr_check_error"])
        self.gh.assert_not_called()

    def test_rejects_wrong_checkout_without_falling_back_to_first(self):
        self.projects += [self.linked("second"), dict(self.project, id="remote", github_slug="Org/Remote",
                                                     local_cloned=False, path="", orch_dir="")]
        for project, expected in (("missing", 404), ("Org/Game", 409), ("remote", 400), ("", 400)):
            for endpoint in ("state", "log", "preview"):
                self.assertEqual(self.request(f"{endpoint}?project={project}")[0], expected)
            for endpoint in ("start", "stop", "wrap-up", "draft-pr", "cleanup", "/api/pipeline/start", "/api/stage/action"):
                self.assertEqual(self.request(endpoint, {"project": project})[0], expected)
        self.assertEqual(self.request("start", {})[0], 409)
        self.assertEqual(self.request("state?project=game&project=second")[0], 400)
        self.projects.append(dict(self.project))
        self.assertEqual(self.request("start", {"project": "game"})[0], 409)
        self.assertFalse(self.manager.mock_calls)

    def test_csrf_and_invalid_fields_never_start_or_signal_a_run(self):
        for action in ("start", "wrap-up", "stop", "draft-pr", "cleanup"):
            for headers in ({"X-CSRF-Token": ""}, {"X-CSRF-Token": "no"}, {"X-CSRF-Token": "é"},
                            {"Origin": "https://untrusted.invalid"}, {"Origin": "http://["}):
                self.assertEqual(self.request(action, {}, **headers)[0], 403)
        for body in ([1], {"project": []}, {"project": None}, {"duration_sec": "bad"}, {"duration_sec": 3601},
                     {"duration_sec": 299}, {"max_workers": 0}, {"max_workers": 9}, {"max_workers": 1.5},
                     {"max_workers": True}, {"override_guard": "false"}, {"include_perf_audit": 1}, {"focus_brief": {}}):
            self.assertEqual(self.request("start", body)[0], 400, body)
        for action in ("stop", "wrap-up", "draft-pr", "cleanup"):
            for value in (None, "", [], "../other"):
                self.assertEqual(self.request(action, {"run_id": value})[0], 400)
        self.assertEqual(self.request("stop", {"skip_audits": "false"})[0], 400)
        self.assertEqual(self.request("log?run=a&tail=oops")[0], 400)
        self.assertFalse(self.manager.mock_calls)
        self.gh.assert_not_called()

    def test_config_errors_are_bad_requests(self):
        self.manager.start_run.side_effect = self.manager.collect_ui_state.side_effect = ValueError("invalid config")
        for action, body in (("state", None), ("start", {})):
            code, result = self.request(action, body)
            self.assertEqual((code, result["error"]), (400, "invalid config"))

    def test_signals_compare_run_id_and_checkout(self):
        for action, method in (("wrap-up", self.manager.trigger_wrap_up), ("stop", self.manager.trigger_hard_stop)):
            self.manager.get_active_run.return_value = {"run_id": "new"}
            self.assertEqual(self.request(action, {"run_id": "old"})[0], 409)
            self.manager.get_active_run.return_value = {"run_id": "new", "project_dir": str(self.root / "other")}
            self.assertEqual(self.request(action, {"run_id": "new"})[0], 409)
            method.assert_not_called()
            self.manager.get_active_run.return_value = {"run_id": "new", "project_dir": str(self.repo)}
            self.assertEqual(self.request(action, {"run_id": "new"})[0], 200)
            method.assert_called_once()

    def test_discovery_and_automation_exclude_integration_and_worker_worktrees(self):
        self.projects[:] = [self.linked("wb-game-v1.2.3-worldbuild"), self.linked("wbw-run-01")]
        repos = [{"name": "Game", "slug": "Org/Game", "url": "https://github.com/Org/Game"}]
        self.patch(server, "list_github_owner_repos", return_value=repos)
        discovered = server.discover_projects([], [self.root], github_owner="Org")
        self.assertEqual([p["path"] for p in discovered], [str(self.repo)])
        self.assertEqual(server.check_and_auto_start_new_prs(self.config), [])
        self.assertEqual(server.check_and_auto_start_handoffs(self.config), [])
        self.assertEqual(server.tick_overseer_watchers(self.config), [])
        self.gh.assert_not_called()

    def test_release_active_after_restart_across_worktrees_and_versions(self):
        sibling = self.linked("sibling")
        self.projects.append(sibling)
        version = Path(sibling["orch_dir"]) / "v1.2.3"
        version.mkdir()
        self.patch(server, "pid_alive", side_effect=lambda pid: pid == 12)
        for state in ({"runner_pid": 12, "status": "running"},
                      {"stages": {"FOO": {"status": "running", "pid": 12}}}):
            (version / "pipeline-state.json").write_text(json.dumps(state))
            self.assertTrue(self.request("state?project=game")[1]["release_pipeline_active"])
            code, args = self.request("start", {"project": "game", "override_guard": True})
            self.assertEqual(code, 409)
            self.assertTrue(args["release_pipeline_active"])
        (version / "pipeline-state.json").write_text('{"status":"running","runner_pid":11}')
        self.assertFalse(self.request("state?project=game")[1]["release_pipeline_active"])

    def test_direct_and_automatic_release_launches_blocked_without_consuming_new_pr(self):
        self.manager.is_running.return_value = True
        self.assertEqual(server.start_pipeline_run(self.repo, self.orch, "v1.2.3", "", None, "", {})[0], 409)
        for action in ("start", "resume"):
            self.assertEqual(server.run_stage_action(self.repo, self.orch, "v1.2.3", "ARCH-001", action)[0], 409)
        self.assertEqual(server.check_and_auto_start_new_prs(self.config), [])
        self.assertEqual(server.check_and_auto_start_handoffs(self.config), [])
        self.gh.assert_not_called()
        self.manager.is_running.side_effect = [False, True]  # Starts between watcher scan and atomic check.
        self.gh.return_value = '[{"number":1,"headRefName":"v1.2.3-spec"}]'
        self.assertEqual(server.check_and_auto_start_new_prs(self.config), [])
        self.assertEqual(self.auto["seen_keys"], set())
        self.spawn.assert_not_called()

    def test_release_registration_blocks_world_builder_before_any_pid_files_exist(self):
        proc = mock.Mock(pid=12345678)
        proc.poll.return_value = None
        self.spawn.side_effect = None
        self.spawn.return_value = proc
        self.patch(server, "wake_overseer")
        self.patch(server.os, "getpgid", return_value=proc.pid)
        self.patch(server.threading.Thread, "start")  # Don't run the reaper for the fake process.
        self.assertEqual(server.start_pipeline_run(self.repo, self.orch, "v1.2.3", "", None, "", {})[0], 200)
        self.projects[:] = [self.linked("other")]
        self.assertTrue(self.request("start", {})[1]["release_pipeline_active"])
        proc.poll.return_value = 0
        self.assertFalse(self.request("start", {})[1]["release_pipeline_active"])

    def test_launch_gate_covers_manager_registration_across_worktrees(self):
        sibling = self.linked("other")
        entered, release, ready = threading.Event(), threading.Event(), threading.Event()
        result = []

        def launch(*args, **kwargs):
            entered.set()
            if not release.wait(3):
                raise AssertionError("release not signalled")
            self.manager.is_running.return_value = True
            return 200, {"ok": True}

        def stage():
            ready.set()
            result.append(server.run_stage_action(Path(sibling["path"]), Path(sibling["orch_dir"]),
                                                  "v1.2.3", "ARCH-001", "resume")[0])

        self.manager.start_run.side_effect = launch
        wb = threading.Thread(target=lambda: result.append(self.request("start", {})[0]), daemon=True)
        runner = threading.Thread(target=stage, daemon=True)
        wb.start()
        try:
            self.assertTrue(entered.wait(2))
            runner.start()
            self.assertTrue(ready.wait(2))
            self.assertTrue(server._repo_launch_lock(Path(sibling["path"])).locked())
            self.assertTrue(server._LAUNCH_LOCK.acquire(blocking=False))
            server._LAUNCH_LOCK.release()
        finally:
            release.set()
        wb.join(3)
        runner.join(3)
        self.assertCountEqual(result, [200, 409])
        self.spawn.assert_not_called()
