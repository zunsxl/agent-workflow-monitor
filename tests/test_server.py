#!/usr/bin/env python3
"""Unit tests for the project-agnostic Agent Workflow Monitor server."""

from __future__ import annotations

import json
import os
import re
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
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import server  # noqa: E402
if __package__:
    from .test_e2e_pipeline import _git, _init_git_repo, _merge_ticket, _write_run
else:
    from test_e2e_pipeline import _git, _init_git_repo, _merge_ticket, _write_run


class TestProjectDiscoveryAndParsing(unittest.TestCase):
    def test_discover_multiple_projects_and_custom_orch_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo_a = base / "alpha-app"
            repo_b = base / "beta-game"
            ignored = base / "not-a-repo"
            for r in (repo_a, repo_b):
                r.mkdir()
                (r / ".git").mkdir(exist_ok=True)
            ignored.mkdir()

            # alpha-app uses .orchestrator and opts in via .workflow-monitor
            (repo_a / ".orchestrator" / "v1.0.0").mkdir(parents=True)
            (repo_a / ".workflow-monitor").write_text('{"enabled": true}\n', encoding="utf-8")
            # beta-game uses Saved/Logs/orchestrator and opts in via empty .workflow-monitor
            (repo_b / "Saved" / "Logs" / "orchestrator" / "v0.2.0").mkdir(parents=True)
            (repo_b / ".workflow-monitor").write_text("", encoding="utf-8")
            # unmarked-repo has .orchestrator but NO .workflow-monitor -> must be ignored
            unmarked = base / "unmarked-repo"
            unmarked.mkdir()
            (unmarked / ".git").mkdir(exist_ok=True)
            (unmarked / ".orchestrator" / "v1.0.0").mkdir(parents=True)
            # disabled-repo has .workflow-monitor with enabled=false -> must be ignored
            disabled = base / "disabled-repo"
            disabled.mkdir()
            (disabled / ".git").mkdir(exist_ok=True)
            (disabled / ".workflow-monitor").write_text('{"enabled": false}\n', encoding="utf-8")

            projects = server.discover_projects([], [base])
            ids = {p["id"] for p in projects}
            self.assertEqual(ids, {"alpha-app", "beta-game"})
            by_id = {p["id"]: p for p in projects}
            self.assertTrue(by_id["alpha-app"]["orch_dir"].endswith(".orchestrator"))
            self.assertTrue(by_id["beta-game"]["orch_dir"].endswith("Saved/Logs/orchestrator"))

    def test_generic_ticket_spec_parsing(self) -> None:
        spec_text = """
## Implementation Tickets

| ID | Title | Owner | Scope | Depends On | ACs | Checks |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| TASK-001 | Core API | Implementer | Build REST API | None | AC-01, AC-02 | TEST-01 |
| TASK-002 | UI Client | Designer | Build dashboard | TASK-001 | AC-03 | QA-01 |

### Execution Plan

| Group | Tickets | Parallel | Notes |
| :--- | :--- | :--- | :--- |
| Group 1 | TASK-001 | No | Foundation |
| Group 2 | TASK-002 | Yes | Frontend |
"""
        tickets, groups = server.parse_tech_spec(spec_text)
        self.assertEqual([t["id"] for t in tickets], ["TASK-001", "TASK-002"])
        self.assertEqual(tickets[1]["depends_on"], ["TASK-001"])
        self.assertEqual(tickets[0]["checks"], ["TEST-01"])
        self.assertEqual(len(groups), 2)
        self.assertTrue(groups[1]["parallel"])

    def test_dispatch_liveness_requires_matching_run_and_pid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            orch = repo / "Saved/Logs/orchestrator"
            ver = orch / "v0.6.0"
            ver.mkdir(parents=True)
            (orch / "active").mkdir()
            for i in range(2):
                path = ver / f"ARCH-006-{i}.log"
                path.write_text(f"Ticket ID: ARCH-006\nRun ID: run-{i}\nAttempt: 2\nPID: {os.getpid()}\n"
                                f"Dispatch UTC: 2026-12-14T21:0{i}:00Z\n", encoding="utf-8")
                os.utime(path, (100 + i, 100 + i))
            for pid, run_id, expected in ((os.getpid(), "run-1", True), (os.getppid(), "run-1", False),
                                          (os.getpid(), "unrelated", False), (None, "run-1", False)):
                (orch / "active/ARCH-006.json").write_text(json.dumps({
                    "ticket_id": "ARCH-006", "run_id": run_id, "pid": pid, "version": ver.name,
                }), encoding="utf-8")
                server._CACHE.clear()
                st = server.collect_state(repo, orch, ver.name)
                runs = next(n for n in st["nodes"] if n["id"] == "ARCH-006")["runs"]
                self.assertEqual([r["is_live"] for r in runs], [False, expected])
                self.assertEqual([r["dispatch_number"] for r in runs], [1, 2])
                self.assertEqual([r["attempt"] for r in runs], ["2", "2"])

    def test_log_metadata_supports_provider_model_and_exit_footer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            orch = Path(td)
            log_p = orch / "v1.0.0" / "TASK-002-20261212-120000.log"
            log_p.parent.mkdir(parents=True)
            log_p.write_text(
                "\n".join(
                    [
                        "=== ORCHESTRATOR CHILD DISPATCH ===",
                        "Ticket ID:    TASK-002",
                        "Run ID:       TASK-002-20261212-120000-ab12",
                        "Role Profile: agents/designer.md (designer)",
                        "Runtime:      pi-profile (provider=openai-codex, model=gpt-6.3-astra, thinking=high)",
                        "Worktree:     /tmp/wt-task-002",
                        "Branch:       v1.0.0-impl-TASK-002",
                        "Base SHA:     deadbeef",
                        "Dispatch UTC: 2026-12-12T12:00:00Z",
                        "===================================",
                        "done",
                        "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-12T12:03:20Z ===",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            meta = server.parse_log_metadata(log_p, orch)
            self.assertEqual(meta["ticket_id"], "TASK-002")
            self.assertEqual(meta["role"], "designer")
            self.assertEqual(meta["provider"], "openai-codex")
            self.assertEqual(meta["model"], "gpt-6.3-astra")
            self.assertEqual(meta["thinking"], "high")
            self.assertEqual(meta["exit_code"], 0)
            self.assertEqual(meta["duration_sec"], 200)

    def test_tick_log_regex_v50_and_v51(self) -> None:
        v50 = "[2026-12-13T00:19:21Z] TICK seq=100 active=1 win=2 tick_ms=1553"
        v51 = "2026-12-13T00:25:00Z TICK seq=101 active=2 win_workers=3 crash=1 tick_ms=420 win_probe_ok=True"
        m50 = server.TICK_LOG_RE.match(v50)
        m51 = server.TICK_LOG_RE.match(v51)
        self.assertIsNotNone(m50)
        self.assertIsNotNone(m51)
        assert m50 and m51
        self.assertEqual(int(m50.group(4)), 2)
        self.assertEqual(int(m50.group(6)), 1553)
        self.assertEqual(int(m51.group(4)), 3)
        self.assertEqual(int(m51.group(5)), 1)
        self.assertEqual(int(m51.group(6)), 420)

    def test_collect_state_on_generic_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "demo-service"
            repo.mkdir()
            (repo / ".git").mkdir(exist_ok=True)
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "v1.0.0-technical-spec.md").write_text(
                """
## Implementation Tickets

| ID | Title | Owner | Scope | Depends On | ACs | Checks |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| ENG-001 | Setup DB | Implementer | Add migrations | None | AC-01 | TEST-01 |

### Execution Plan

| Group | Tickets | Parallel | Notes |
| :--- | :--- | :--- | :--- |
| Group 1 | ENG-001 | No | Initial |
""",
                encoding="utf-8",
            )
            orch = repo / ".orchestrator" / "v1.0.0"
            orch.mkdir(parents=True)
            (repo / ".orchestrator" / "status.json").write_text(
                json.dumps({"state": "STOPPED", "version": "5.1.0", "heartbeat_seq": 4}),
                encoding="utf-8",
            )
            projects = server.discover_projects([repo], [])
            state = server.collect_state(repo, projects[0]["id"], projects)
            self.assertEqual(state["project"]["name"], "demo-service")
            self.assertEqual(state["project"]["version"], "v1.0.0")
            self.assertEqual(state["summary"]["total"], 1)
            self.assertEqual(state["summary"]["ready"], 1)
            self.assertEqual(state["nodes"][0]["id"], "ENG-001")
            # No quality-gates or agents/*.md in this minimal repo -> no forced art/code review stages
            self.assertEqual(len(state["nodes"]), 1)

    def test_parse_spec_model_overrides_table(self) -> None:
        md = """
# v0.3.0 Spec
## Workflow Model Overrides
| Role | Provider | Model | Thinking |
| :--- | :--- | :--- | :--- |
| Software Architect | openai-codex | gpt-6.3-astra | high |
| Orchestrator | antigravity | gemini-4-neon | default |
| Implementer | antigravity | claude-opus-5-5 | medium |
"""
        parsed = server.parse_spec_model_overrides(md)
        self.assertEqual(parsed["software-architect"], {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "high"})
        self.assertEqual(parsed["orchestrator"], {"provider": "antigravity", "model": "gemini-4-neon"})
        self.assertEqual(parsed["implementer"], {"provider": "antigravity", "model": "claude-opus-5-5", "thinking": "medium"})

    def test_pre_execution_pipeline_nodes_and_edges(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "murim-demo"
            repo.mkdir()
            (repo / ".git").mkdir(exist_ok=True)
            (repo / "tools" / "orchestrator").mkdir(parents=True)
            (repo / "tools" / "orchestrator" / "pipeline.py").write_text("# stub\n", encoding="utf-8")
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "v0.3.0.md").write_text("# v0.3.0\n**Status:** Approved\n", encoding="utf-8")
            (repo / "docs" / "specs" / "v0.3.0-technical-spec.md").write_text(
                """
## Implementation Tickets

| ID | Title | Owner | Scope | Depends On | ACs | Checks |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| ARCH-001 | Core | Implementer | Core rules | None | AC-01 | T-CORE-01 |

### Execution Plan

| Group | Tickets | Parallel | Notes |
| :--- | :--- | :--- | :--- |
| Group 1 | ARCH-001 | No | Core |
""",
                encoding="utf-8",
            )
            orch = repo / "Saved" / "Logs" / "orchestrator" / "v0.3.0"
            orch.mkdir(parents=True)
            (orch / "pipeline-state.json").write_text(
                json.dumps(
                    {
                        "version": "v0.3.0",
                        "status": "running",
                        "phase": "architect",
                        "stages": {
                            "SOFTWARE-ARCHITECT": {
                                "status": "completed",
                                "provider": "antigravity",
                                "model": "gemini-4-neon",
                                "thinking": "high",
                            },
                            "ORCHESTRATOR": {
                                "status": "pending",
                                "provider": "antigravity",
                                "model": "gemini-4-neon",
                                "thinking": "high",
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            projects = server.discover_projects([repo], [])
            state = server.collect_state(repo, projects[0]["id"], projects, requested_version="v0.3.0")
            ids = [n["id"] for n in state["nodes"]]
            self.assertEqual(ids[:4], ["PRODUCT-MANAGER", "SOFTWARE-ARCHITECT", "ORCHESTRATOR", "ARCH-001"])
            by_id = {n["id"]: n for n in state["nodes"]}
            self.assertEqual(by_id["PRODUCT-MANAGER"]["role_key"], "product-manager")
            self.assertEqual([s["id"] for s in by_id["PRODUCT-MANAGER"]["substeps"]], ["pr-detect", "cold-review", "gates", "handoff"])
            self.assertEqual(by_id["PRODUCT-MANAGER"]["cold_review_stage"]["id"], "PM-COLD-REVIEW")
            self.assertEqual(by_id["SOFTWARE-ARCHITECT"]["status"], "completed")
            self.assertEqual(by_id["ORCHESTRATOR"]["status"], "ready")
            edge_pairs = {(e["from"], e["to"]) for e in state["edges"]}
            self.assertIn(("PRODUCT-MANAGER", "SOFTWARE-ARCHITECT"), edge_pairs)
            self.assertIn(("SOFTWARE-ARCHITECT", "ORCHESTRATOR"), edge_pairs)
            self.assertIn(("ORCHESTRATOR", "ARCH-001"), edge_pairs)

    def test_http_csrf_protection_and_index_token_injection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "csrf-repo"
            repo.mkdir()
            (repo / ".git").mkdir(exist_ok=True)
            (repo / ".orchestrator").mkdir()

            prev_cfg = server.WorkflowHandler.config
            server.WorkflowHandler.config = server.MonitorConfig([repo], [])
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as resp:
                    html_body = resp.read().decode("utf-8")
                    self.assertIn(f'name="csrf-token" content="{server.CSRF_TOKEN}"', html_body)

                # POST without CSRF token must be 403 Forbidden
                req_bad = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/pipeline/start",
                    data=json.dumps({"version": "v0.3.0"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_bad, timeout=3)
                self.assertEqual(ctx.exception.code, 403)

                # POST with valid CSRF token reaches handler (400 because pipeline.py is absent)
                req_ok = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/pipeline/start",
                    data=json.dumps({"project": "csrf-repo", "version": "v0.3.0"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-CSRF-Token": server.CSRF_TOKEN},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(req_ok, timeout=3)
                self.assertEqual(ctx2.exception.code, 400)

                # POST /api/pipeline/overrides persists per-stage model selection
                req_ov = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/pipeline/overrides",
                    data=json.dumps({
                        "project": "csrf-repo",
                        "version": "v0.3.0",
                        "role": "implementer",
                        "provider": "antigravity",
                        "model": "claude-opus-5-5",
                        "thinking": "medium",
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-CSRF-Token": server.CSRF_TOKEN},
                    method="POST",
                )
                with urllib.request.urlopen(req_ov, timeout=3) as resp_ov:
                    ov_data = json.loads(resp_ov.read().decode("utf-8"))
                    self.assertTrue(ov_data["saved"])
                    self.assertEqual(ov_data["roles"]["implementer"]["model"], "claude-opus-5-5")
                saved_file = repo / ".orchestrator" / "v0.3.0" / "run-overrides.json"
                self.assertTrue(saved_file.is_file())

                # POST /api/stage/action validates CSRF & returns 400 when pipeline.py absent
                req_st = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/stage/action",
                    data=json.dumps({
                        "project": "csrf-repo",
                        "version": "v0.3.0",
                        "stage_id": "SOFTWARE-ARCHITECT",
                        "action": "stop",
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-CSRF-Token": server.CSRF_TOKEN},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx3:
                    urllib.request.urlopen(req_st, timeout=3)
                self.assertEqual(ctx3.exception.code, 400)

                # Tailscale Serve forwarded Origin matching X-Forwarded-Host is allowed (reaches handler -> 200)
                req_ts = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/automation",
                    data=json.dumps({"enabled": False}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-CSRF-Token": server.CSRF_TOKEN,
                        "Origin": "https://my-pc.tailnet-abc.ts.net",
                        "X-Forwarded-Host": "my-pc.tailnet-abc.ts.net",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req_ts, timeout=3) as resp_ts:
                    self.assertEqual(resp_ts.status, 200)

                # Cross-site mismatched Origin must still be 403 Forbidden
                req_evil = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/automation",
                    data=json.dumps({"enabled": True}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-CSRF-Token": server.CSRF_TOKEN,
                        "Origin": "https://evil.example",
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_evil:
                    urllib.request.urlopen(req_evil, timeout=3)
                self.assertEqual(ctx_evil.exception.code, 403)
            finally:
                httpd.shutdown()
                httpd.server_close()
                server.WorkflowHandler.config = prev_cfg

    def test_github_backed_repo_tracks_versions_strictly_from_github(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "gh-repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "remote", "add", "origin", "https://github.com/zunsxl/gh-repo.git"],
                check=True,
            )
            # Create a local-only version that does NOT exist on GitHub
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "v9.9.9.md").write_text("# local only\n", encoding="utf-8")
            (repo / ".orchestrator" / "v9.9.9").mkdir(parents=True)

            fake_gh = {
                "checked_utc": "2026-12-13T02:00:00Z",
                "repo": "zunsxl/gh-repo",
                "prs": [
                    {
                        "number": 19,
                        "title": "v0.2.0: Specify",
                        "version": "v0.2.0",
                        "branch": "v0.2.0-spec",
                        "head_sha": "abc123",
                        "url": "https://github.com/zunsxl/gh-repo/pull/19",
                        "has_product_spec": True,
                        "spec_overrides": {},
                        "pipeline_status": "idle",
                        "is_new": True,
                    }
                ],
                "github_versions": ["v0.2.0"],
                "version_meta": {
                    "v0.2.0": {"state": "OPEN", "pr_number": 19, "branch": "v0.2.0-spec", "url": ""},
                },
                "error": "",
            }
            server._CACHE.clear()
            projects = server.discover_projects([repo], [])
            with mock.patch.object(server, "fetch_github_spec_prs", return_value=fake_gh):
                state = server.collect_state(repo, projects[0]["id"], projects)
            self.assertEqual(state["project"]["version_source"], "github")
            self.assertEqual(state["project"]["versions"], ["v0.2.0"])
            self.assertEqual(state["project"]["version"], "v0.2.0")
            self.assertNotIn("v9.9.9", state["project"]["versions"])

            # When there are zero open PRs on GitHub, versions is empty and no stale nodes appear
            empty_gh = dict(fake_gh, prs=[], github_versions=[], version_meta={})
            server._CACHE.clear()
            with mock.patch.object(server, "fetch_github_spec_prs", return_value=empty_gh):
                state_empty = server.collect_state(repo, projects[0]["id"], projects)
            self.assertEqual(state_empty["project"]["versions"], [])
            self.assertEqual(state_empty["project"]["version"], "")
            self.assertEqual(state_empty["nodes"], [])

    def test_collect_usage_snapshot_returns_provider_and_system_bars(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            fake_codex = [{"id": "codex-primary", "provider": "openai-codex", "label": "OpenAI Codex (7d)", "used_pct": 11.0, "remaining_pct": 89.0, "status": "ok"}]
            fake_agy = [{"id": "antigravity-claude", "provider": "antigravity", "label": "Antigravity · Claude", "used_pct": 0.0, "remaining_pct": 100.0, "status": "ok"}]
            server._USAGE_CACHE.clear()
            with (
                mock.patch.object(server, "_fetch_codex_quota_bars", return_value=fake_codex),
                mock.patch.object(server, "_fetch_antigravity_quota_bars", return_value=fake_agy),
            ):
                snap = server.collect_usage_snapshot(repo, force_refresh=True)
            self.assertEqual(len(snap["providers"]), 2)
            self.assertTrue(any(b["id"] == "sys-disk" for b in snap["system"]))
            self.assertEqual(snap["providers"][0]["used_pct"], 11.0)

    def test_parse_agy_usage_output_and_cli_quota_bars(self) -> None:
        sample_out = "\n".join(
            [
                "Gemini Models\tWeekly Limit Remaining\t89%\t2026-12-20T00:55:51Z",
                "Gemini Models\tFive Hour Limit Remaining\t96%\t2026-12-14T16:08:26Z",
                "Claude and GPT models\tWeekly Limit Remaining\t98%\t2026-12-19T01:31:50Z",
                "Claude and GPT models\tFive Hour Limit Remaining\t100%\t",
            ]
        )
        now_ts = server.parse_iso_utc("2026-12-14T15:00:00Z")
        bars = server._parse_agy_usage_output(sample_out, now=now_ts)
        self.assertEqual(
            [b["id"] for b in bars],
            [
                "antigravity-claude-gpt-5h",
                "antigravity-claude-gpt-7d",
                "antigravity-gemini-5h",
                "antigravity-gemini-7d",
            ],
        )
        by_id = {b["id"]: b for b in bars}
        self.assertEqual(by_id["antigravity-gemini-5h"]["label"], "Antigravity · Gemini (5h)")
        self.assertEqual(by_id["antigravity-gemini-5h"]["remaining_pct"], 96.0)
        self.assertEqual(by_id["antigravity-gemini-5h"]["used_pct"], 4.0)
        self.assertEqual(by_id["antigravity-gemini-5h"]["reset_in_sec"], 4106)
        self.assertEqual(by_id["antigravity-claude-gpt-5h"]["remaining_pct"], 100.0)
        self.assertIsNone(by_id["antigravity-claude-gpt-5h"]["reset_at_utc"])

        fake_proc = mock.Mock(returncode=0, stdout=sample_out, stderr="")
        with (
            mock.patch.object(server.shutil, "which", return_value="/usr/local/bin/agy"),
            mock.patch.object(server.subprocess, "run", return_value=fake_proc),
        ):
            cli_bars = server._fetch_antigravity_quota_bars()
        self.assertEqual(len(cli_bars), 4)
        self.assertEqual(cli_bars[0]["id"], "antigravity-claude-gpt-5h")

    def test_parse_architect_substeps_extracts_gates_cold_review_and_approval(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            orch = Path(td)
            log_p = orch / "v0.2.0" / "SOFTWARE-ARCHITECT-20261213-020000.log"
            log_p.parent.mkdir(parents=True)
            log_p.write_text(
                "\n".join(
                    [
                        "## Gate: Requirements & Architecture",
                        "- **Decision:** **PASS** (exit code `0`)",
                        "- **Findings:** Critical=0, High=0, Medium=1, Low=2",
                        "## Gate: Security & Privacy",
                        "- **Decision:** **PASS** (exit code `0`)",
                        "- **Findings:** Critical=0, High=0, Medium=0, Low=0",
                        "[ARCHITECT-STEP] COLD-REVIEW: pass=1 status=RESOLVED findings=3 summary=Fixed ARCH-004 owns overlap and PT-15 threshold",
                        "[ARCHITECT-STEP] PUSHED: pushed=yes delegated_decisions=1",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            details = server.parse_architect_substeps(
                orch_dir=orch,
                arch_runs=[{"rel_path": "v0.2.0/SOFTWARE-ARCHITECT-20261213-020000.log"}],
                arch_state={"status": "completed", "handoff_note": "Technical spec verified (quality gates PASS) — handing off to Orchestrator."},
                arch_status="completed",
                spec_text="# v0.2.0 Technical Spec\nDelegated Architect Decision: Capped lanterns at 40.\n",
                spec_tickets=[{"id": "ARCH-001"}, {"id": "ARCH-002"}],
            )
            by_step = {s["id"]: s for s in details["substeps"]}
            self.assertEqual(by_step["draft"]["status"], "completed")
            self.assertEqual(by_step["draft"]["detail"], "2 tickets")
            self.assertEqual(by_step["gates"]["status"], "completed")
            self.assertIn("RA: PASS", by_step["gates"]["detail"])
            self.assertIn("SP: PASS", by_step["gates"]["detail"])
            self.assertEqual(by_step["cold-review"]["status"], "completed")
            self.assertEqual(details["cold_review"]["passes"], 1)
            self.assertEqual(details["cold_review"]["findings"], 3)
            self.assertEqual(by_step["handoff"]["status"], "completed")
            self.assertEqual(details["approval"]["delegated_decisions"], 1)

    def test_ticket_and_review_stage_substeps_extract_shift_left_gates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            orch = Path(td)
            log_p = orch / "v0.2.0" / "ARCH-001-20261213-021000.log"
            log_p.parent.mkdir(parents=True)
            log_p.write_text(
                "\n".join(
                    [
                        "Ran 14 tests in 0.2s\nOK",
                        "## Gate: Code Quality & Design",
                        "- **Decision:** **PASS** (exit code `0`)",
                        "- **Findings:** Critical=0, High=0, Medium=0, Low=0",
                        "## Gate: Security & Privacy",
                        "- **Decision:** **PASS** (exit code `0`)",
                        "- **Findings:** Critical=0, High=0, Medium=0, Low=0",
                        "## Completion Report",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            node = {
                "id": "ARCH-001",
                "status": "merged",
                "role_key": "implementer",
                "brief_rel_path": "v0.2.0/briefs/ARCH-001.md",
                "git": {"exists": True, "ahead_count": 2, "dirty_count": 0},
                "runs": [{"rel_path": "v0.2.0/ARCH-001-20261213-021000.log"}],
            }
            td_res = server.parse_ticket_substeps(orch, node)
            by_step = {s["id"]: s for s in td_res["substeps"]}
            self.assertEqual(by_step["author"]["status"], "completed")
            self.assertEqual(by_step["verify"]["status"], "completed")
            self.assertEqual(by_step["gates"]["status"], "completed")
            self.assertIn("CQ: PASS", by_step["gates"]["detail"])
            self.assertIn("SP: PASS", by_step["gates"]["detail"])
            self.assertEqual(by_step["merge"]["status"], "completed")

    def test_ticket_evidence_is_run_specific_and_independent_of_merge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            orch = Path(td)
            (orch / "old.log").write_text("Ran 6 tests in 0.1s\nOK\n## Gate: Code Quality\n**Decision:** **PASS**")
            (orch / "latest.log").write_text("PASS: 24 assets; Saved/Previews/sheet.png\nwatchdog teardown")
            node = {
                "kind": "ticket", "id": "ARCH-006", "role_key": "technical-artist", "status": "merged",
                "runs": [{"rel_path": "old.log"}, {"rel_path": "latest.log", "exit_code": -15}],
            }
            details = server.parse_ticket_substeps(orch, node)
            steps = {s["id"]: s for s in details["substeps"]}
            self.assertEqual(steps["merge"]["detail"], "Merged")
            self.assertEqual(steps["verify"]["status"], "unknown")
            self.assertEqual(steps["gates"]["status"], "unknown")
            self.assertNotIn("PASS", str(details))
            self.assertIn("Render checkpoint", steps["verify"]["detail"])
            node["substeps"] = details["substeps"]
            act = server.build_pipeline_activity_summary({"nodes": [node]}, ps_rows=[])
            self.assertEqual(act["progress"]["completed"], 1)
            self.assertEqual(act["tone"], "attention")
            self.assertIn("ARCH-006 merged — verification unknown", act["blockers"][0]["title"])
            self.assertEqual(act["blockers"][0]["severity"], "warning")
            node.update(status="running", active_meta={"run_id": "new"}, runs=[{"rel_path": "old.log", "run_id": "old"}])
            self.assertNotIn("PASS", str(server.parse_ticket_substeps(orch, node)))

    def test_ticket_evidence_full_lint_failure_survives_scoped_success(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            orch = Path(td)
            log = orch / "rem.log"
            node = {"id": "REM0-TA-SYNC", "kind": "ticket", "status": "merged", "role_key": "technical-artist",
                    "runs": [{"rel_path": log.name, "exit_code": 0}]}
            log.write_text("Full lint: **10 PASS, 1 FAIL, 1 SKIP**\nScoped lint PASS\n"
                           "Render checkpoint: PASS\n## Gate: Art Quality\n**Decision:** **PASS**\n")
            node.update(server.parse_ticket_substeps(orch, node))
            steps = {s["id"]: s for s in node["substeps"]}
            self.assertEqual(steps["gates"]["status"], "completed")
            self.assertEqual(steps["verify"]["status"], "failed")
            self.assertIn("Full lint: FAIL", steps["verify"]["detail"])
            self.assertIn("Scoped lint: PASS", steps["verify"]["detail"])
            act = server.build_pipeline_activity_summary({"nodes": [node]}, ps_rows=[])
            self.assertEqual(act["blockers"][0]["severity"], "error")
            self.assertIn("Full lint: FAIL", act["blockers"][0]["detail"])
            self.assertEqual(server._ticket_verification("Scoped lint: PASS", [], False)[0], "unknown")
            self.assertEqual(server._ticket_verification("Full lint FAIL; Scoped lint PASS", [], False)[0], "failed")
            self.assertEqual(server._ticket_verification("Full lint: PASS\nRender checkpoint: PASS", [], True)[0], "completed")
            self.assertEqual(server._ticket_verification("T-CORE-01 PASS", ["T-ENG-06"], False)[0], "unknown")
            self.assertEqual(server._ticket_verification("T-ENG-06 FAIL\n19 passed in 3.0s", [], False)[0], "failed")
            self.assertEqual(server._ticket_verification("LINT-ART-12 FAIL\nLINT-ART-12 PASS (scoped)", [], False)[0], "failed")
            self.assertEqual(server._ticket_verification("10 PASS, 1 FAIL, 1 SKIP\n10 PASS, 0 FAIL", [], False)[0], "failed")

    def test_ticket_evidence_parses_structured_report_formats_honestly(self) -> None:
        # 1. Single-line unittest summary with test_<check_id>_* methods + bullet gate summary
        log_arch1 = (
            "`Ran 4 tests in 2.175s — OK` (`test_t_tool_04_contract`, `test_t_tool_08_invariants`)\n"
            "- `Code Quality & Design`: **PASS** (exit `0`, `Critical=0, High=0, Medium=0, Low=0`)\n"
            "- `Code Correctness & Maintainability`: **PASS** (exit `0`, `Critical=0, High=0, Medium=1, Low=0`)\n"
            "- `Security & Privacy`: **PASS** (exit `0`, `Critical=0, High=0, Medium=0, Low=0`)\n"
        )
        ver_st, ver_det, _ = server._ticket_verification(log_arch1, ["T-TOOL-04", "T-TOOL-08"], False)
        self.assertEqual(ver_st, "completed")
        self.assertIn("T-TOOL-04: PASS", ver_det)
        self.assertIn("T-TOOL-08: PASS", ver_det)
        gates, _ = server._extract_gate_results(log_arch1)
        self.assertEqual(gates["CQ"]["decision"], "PASS")
        self.assertEqual(gates["RC"]["findings"]["medium"], 1)
        self.assertEqual(gates["SP"]["decision"], "PASS")

        # 2. Prefix [PASS] lint_art output + non-blocking out-of-scope SKIP tally + locked-board inspection
        log_arch8 = (
            "**7 PASS / 0 FAIL / 5 SKIP**\n"
            "[PASS] LINT-ART-05: FBX invariants\n"
            "[PASS] LINT-ART-06: Triangle budgets\n"
            "[PASS] LINT-ART-11: Clearances\n"
            "[PASS] LINT-ART-12: Closed inventory\n"
            "**Intermediate checkpoints:** Inspected 39 grouped 1024² CPU Cycles OIDN sheets against the locked boards.\n"
        )
        ver_st, ver_det, render_res = server._ticket_verification(
            log_arch8, ["LINT-ART-05", "LINT-ART-06", "LINT-ART-11", "LINT-ART-12"], True
        )
        self.assertEqual(ver_st, "completed")
        self.assertEqual(render_res, "PASS")
        self.assertNotIn("Unknown:", ver_det)

        # 3. Single-gate command failure (art-quality FAIL) stays failed even when CQ/RC/SP table passes
        log_arch4 = (
            "python3 quality-gates/run_gates.py art-quality --spec docs/specs/v0.2.2-technical-spec.md\n"
            "Decision: FAIL (exit code 1)\n"
            "Findings: Critical=0, High=13, Medium=0, Low=0\n"
            "| Code Quality & Design | PASS | 0 / 0 / 0 / 0 |\n"
            "| Correctness & Maintainability | PASS | 0 / 0 / 1 / 0 |\n"
            "| Security & Privacy | PASS | 0 / 0 / 0 / 0 |\n"
        )
        gates4, _ = server._extract_gate_results(log_arch4)
        self.assertEqual(gates4["AQ"]["decision"], "FAIL")
        self.assertEqual(gates4["AQ"]["findings"]["high"], 13)
        self.assertEqual(gates4["CQ"]["decision"], "PASS")
        self.assertEqual(gates4["RC"]["findings"]["medium"], 1)
        self.assertEqual(gates4["SP"]["decision"], "PASS")

        # 4. Subtest table rows & plural render checkpoints: real failure stays failed with zero false Unknowns
        log_arch9 = (
            "- Post-import lint: **12 PASS, 0 FAIL**.\n"
            "- Art-quality: **8 PASS, 0 FAIL**.\n"
            "**Real-RHI D3D12 — import and render checkpoints PASS**\n"
            "**Engine automation — 5 PASS, 1 FAIL**\n"
            "| T-ENG-13 | FAIL — four particle-count assertions |\n"
            "| T-ENG-16 NativeBuilder | PASS |\n"
            "| T-ENG-16 PhaseA | PASS |\n"
            "| T-ENG-28 | PASS |\n"
            "| T-ENG-30 Runtime | PASS |\n"
            "| T-ENG-30 SavedGpuVfxAudit | PASS |\n"
            "Code Quality: PASS\nCritical=0, High=0, Medium=0, Low=0\n"
            "Correctness & Maintainability: PASS\nCritical=0, High=0, Medium=1, Low=0\n"
            "Security & Privacy: PASS\nCritical=0, High=0, Medium=0, Low=0\n"
        )
        ver_st, ver_det, render_res = server._ticket_verification(
            log_arch9, ["LINT-ART-01", "LINT-ART-12", "T-ENG-13", "T-ENG-16", "T-ENG-28", "T-ENG-30"], True
        )
        self.assertEqual(ver_st, "failed")
        self.assertEqual(render_res, "PASS")
        self.assertIn("T-ENG-13: FAIL", ver_det)
        self.assertIn("T-ENG-16: PASS", ver_det)
        self.assertIn("T-ENG-30: PASS", ver_det)
        self.assertNotIn("Unknown:", ver_det)
        gates9, _ = server._extract_gate_results(log_arch9)
        self.assertEqual(gates9["AQ"]["decision"], "PASS")
        self.assertEqual(gates9["CQ"]["decision"], "PASS")
        self.assertEqual(gates9["RC"]["decision"], "PASS")
        self.assertEqual(gates9["SP"]["decision"], "PASS")

        # 5. Inline slug gate summary + check range expansion
        log_arch3 = (
            "| `tools/verify-all.sh --suite core` | **PASS** (exit `0`) | `19/19` `T-CORE-01`–`T-CORE-19` PASS |\n"
            "| `quality-gates/run_gates.py ...` | **PASS** | `code-quality` PASS (C=0,H=0,M=44); `correctness-maintainability` PASS (C=0,H=0,M=1); `security-privacy` PASS (C=0,H=0,M=0) |\n"
        )
        ver_st, ver_det, _ = server._ticket_verification(log_arch3, ["T-CORE-01", "T-CORE-19"], False)
        self.assertEqual(ver_st, "completed")
        self.assertIn("T-CORE-01: PASS", ver_det)
        self.assertIn("T-CORE-19: PASS", ver_det)
        gates3, _ = server._extract_gate_results(log_arch3)
        self.assertEqual(gates3["CQ"]["findings"]["medium"], 44)
        self.assertEqual(gates3["RC"]["findings"]["medium"], 1)
        self.assertEqual(gates3["SP"]["decision"], "PASS")

        # 6. Required check explicitly skipped still stays unknown
        self.assertEqual(server._ticket_verification("[SKIP] LINT-ART-05: skipped", ["LINT-ART-05"], False)[0], "unknown")

        # 7. Underscore UE automation IDs and UnrealEditor-Cmd table rows
        log_rem_ta = (
            "| Real-RHI SavedGpuVfxAudit | `MurimGame.VfxAssets.T_ENG_30_SavedGpuVfxAudit` | **PASS** |\n"
            "| Real-RHI Runtime | `UnrealEditor-Cmd.exe ... MurimGame.Runtime` | **PASS** (16/16 PASS) |\n"
        )
        ver_st, ver_det, _ = server._ticket_verification(log_rem_ta, [], False)
        self.assertEqual(ver_st, "completed")
        self.assertIn("T-ENG-30: PASS", ver_det)
        self.assertIn("UE automation: PASS", ver_det)

    def test_remediation_rollup_updates_parent_only_when_all_children_merge_green(self) -> None:
        def mk_node(tid: str, status: str, ver: str, gates: str, attached: str = "") -> dict:
            subs = [
                {"id": "author", "label": "Authoring", "status": "completed", "detail": "Committed"},
                {"id": "verify", "label": "Verification", "status": ver, "detail": f"v={ver}"},
                {"id": "gates", "label": "Shift-Left Gates", "status": gates, "detail": f"g={gates}"},
                {"id": "merge", "label": "Audit & Merge", "status": "completed" if status == "merged" else "pending", "detail": status},
            ]
            return {
                "id": tid, "kind": "ticket", "status": status, "attached_to": attached,
                "substeps": subs, "stage_details": {"substeps": subs, "notes": []},
            }

        # Running child keeps parent RED with "Remediating:" tag
        p_run = mk_node("ARCH-009", "merged", "failed", "completed")
        c_run = mk_node("REM0-TA-WINDGUST", "running", "pending", "pending", attached="ARCH-009")
        server._apply_remediation_rollup([p_run, c_run])
        self.assertEqual(p_run["substeps"][1]["status"], "failed")
        self.assertIn("Remediating: REM0-TA-WINDGUST (running)", p_run["substeps"][1]["detail"])

        # Merged child with unknown/failed checks keeps parent RED
        p_unk = mk_node("ARCH-009", "merged", "failed", "completed")
        c_unk = mk_node("REM0-TA-WINDGUST", "merged", "unknown", "completed", attached="ARCH-009")
        server._apply_remediation_rollup([p_unk, c_unk])
        self.assertEqual(p_unk["substeps"][1]["status"], "failed")

        # Multi-child: one green + one running still keeps parent RED
        p_multi = mk_node("ARCH-009", "merged", "failed", "completed")
        c1 = mk_node("REM0-IMP-VFX", "merged", "completed", "completed", attached="ARCH-009")
        c2 = mk_node("REM0-TA-WINDGUST", "running", "pending", "pending", attached="ARCH-009")
        server._apply_remediation_rollup([p_multi, c1, c2])
        self.assertEqual(p_multi["substeps"][1]["status"], "failed")
        self.assertIn("REM0-TA-WINDGUST (running)", p_multi["substeps"][1]["detail"])

        # All attached children merged with verify=completed & gates=completed -> parent turns GREEN
        p_ok = mk_node("ARCH-009", "merged", "failed", "completed")
        c_ok = mk_node("REM0-TA-WINDGUST", "merged", "completed", "completed", attached="ARCH-009")
        server._apply_remediation_rollup([p_ok, c_ok])
        self.assertEqual(p_ok["substeps"][1]["status"], "completed")
        self.assertIn("Remediated PASS · REM0-TA-WINDGUST", p_ok["substeps"][1]["detail"])
        self.assertEqual(p_ok["remediated_by"], ["REM0-TA-WINDGUST"])
        self.assertEqual(p_ok["stage_details"]["notes"], [])

        # Parent with unknown (not failed) stays untouched
        p_arch3 = mk_node("ARCH-003", "merged", "unknown", "completed")
        c_arch3 = mk_node("REM0-IMP-GATES", "merged", "completed", "completed", attached="ARCH-003")
        server._apply_remediation_rollup([p_arch3, c_arch3])
        self.assertEqual(p_arch3["substeps"][1]["status"], "unknown")

    def test_github_owner_project_discovery_merges_local_and_remote_only_repos(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            local_repo = base / "alpha-repo"
            local_repo.mkdir()
            subprocess.run(["git", "-C", str(local_repo), "init", "-q"], check=True)
            subprocess.run(
                ["git", "-C", str(local_repo), "remote", "add", "origin", "https://github.com/myorg/alpha-repo.git"],
                check=True,
            )
            (local_repo / ".workflow-monitor").write_text('{"enabled": true}\n', encoding="utf-8")
            local_unmarked = base / "gamma-unmarked"
            local_unmarked.mkdir()
            subprocess.run(["git", "-C", str(local_unmarked), "init", "-q"], check=True)
            subprocess.run(
                ["git", "-C", str(local_unmarked), "remote", "add", "origin", "https://github.com/myorg/gamma-unmarked.git"],
                check=True,
            )
            fake_repos = [
                {"name": "alpha-repo", "slug": "myorg/alpha-repo", "url": "https://github.com/myorg/alpha-repo", "is_private": False, "pushed_at": ""},
                {"name": "beta-remote", "slug": "myorg/beta-remote", "url": "https://github.com/myorg/beta-remote", "is_private": False, "pushed_at": ""},
                {"name": "gamma-unmarked", "slug": "myorg/gamma-unmarked", "url": "https://github.com/myorg/gamma-unmarked", "is_private": False, "pushed_at": ""},
                {"name": "delta-remote-unmarked", "slug": "myorg/delta-remote-unmarked", "url": "https://github.com/myorg/delta-remote-unmarked", "is_private": False, "pushed_at": ""},
            ]
            with (
                mock.patch.object(server, "list_github_owner_repos", return_value=fake_repos),
                mock.patch.object(
                    server,
                    "github_repo_has_workflow_monitor_marker",
                    side_effect=lambda slug: slug == "myorg/beta-remote",
                ),
            ):
                projects = server.discover_projects([], [base], github_owner="myorg")
            by_id = {p["id"]: p for p in projects}
            self.assertIn("alpha-repo", by_id)
            self.assertIn("beta-remote", by_id)
            self.assertNotIn("gamma-unmarked", by_id)
            self.assertNotIn("delta-remote-unmarked", by_id)
            self.assertTrue(by_id["alpha-repo"]["local_cloned"])
            self.assertFalse(by_id["beta-remote"]["local_cloned"])
            self.assertEqual(by_id["beta-remote"]["github_slug"], "myorg/beta-remote")

            # collect_state works cleanly on a GitHub-only (not cloned locally) repo
            server._CACHE.clear()
            empty_gh = {"checked_utc": "2026-12-13T02:00:00Z", "repo": "myorg/beta-remote", "prs": [], "github_versions": [], "version_meta": {}, "error": ""}
            with mock.patch.object(server, "fetch_github_spec_prs", return_value=empty_gh):
                st = server.collect_state(
                    None,
                    project_id="beta-remote",
                    projects_list=projects,
                    github_slug="myorg/beta-remote",
                    local_cloned=False,
                    project_name_override="beta-remote",
                )
            self.assertFalse(st["project"]["local_cloned"])
            self.assertEqual(st["project"]["display_name"], "myorg/beta-remote")
            self.assertEqual(st["project"]["versions"], [])

    def test_automation_toggle_off_by_default_and_auto_starts_only_new_prs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "auto-repo"
            repo.mkdir()
            (repo / ".git").mkdir(exist_ok=True)
            (repo / "tools" / "orchestrator").mkdir(parents=True)
            (repo / "tools" / "orchestrator" / "pipeline.py").write_text("# stub\n", encoding="utf-8")

            cfg = server.MonitorConfig([repo], [])
            # Off by default
            server.set_automation_enabled(cfg, False)
            self.assertFalse(server.get_automation_snapshot()["enabled"])

            existing_pr = {
                "prs": [{"number": 10, "version": "v0.1.0", "branch": "v0.1.0-spec", "head_sha": "aaa", "pipeline_status": "idle", "spec_overrides": {}}],
                "github_versions": ["v0.1.0"],
                "version_meta": {},
            }
            new_pr = {
                "prs": [
                    {"number": 10, "version": "v0.1.0", "branch": "v0.1.0-spec", "head_sha": "aaa", "pipeline_status": "idle", "spec_overrides": {}},
                    {"number": 11, "version": "v0.2.0", "branch": "v0.2.0-spec", "head_sha": "bbb", "pipeline_status": "idle", "spec_overrides": {"orchestrator": {"model": "gemini-4-neon"}}},
                ],
                "github_versions": ["v0.2.0", "v0.1.0"],
                "version_meta": {},
            }

            with mock.patch.object(server, "fetch_github_spec_prs", return_value=existing_pr):
                snap = server.set_automation_enabled(cfg, True)
            self.assertTrue(snap["enabled"])
            self.assertEqual(snap["seen_count"], 1)

            # Polling with a brand-new PR #11 auto-starts ONLY PR #11 (not pre-existing PR #10)
            launched: list[dict[str, object]] = []

            def fake_start(**kwargs: object) -> tuple[int, dict[str, object]]:
                launched.append(dict(kwargs))
                return 200, {"started": True, "pid": 4242}

            with (
                mock.patch.object(server, "fetch_github_spec_prs", return_value=new_pr),
                mock.patch.object(server, "start_pipeline_run", side_effect=fake_start),
            ):
                events = server.check_and_auto_start_new_prs(cfg, force_refresh=True)
                # Second poll with same PRs must NOT double-launch
                events_again = server.check_and_auto_start_new_prs(cfg, force_refresh=True)

            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["pr_number"], 11)
            self.assertEqual(events[0]["version"], "v0.2.0")
            self.assertEqual(len(launched), 1)
            self.assertEqual(events_again, [])

            # Reset back to off
            server.set_automation_enabled(cfg, False)

    def test_pm_chat_state_and_reset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "pm-demo"
            repo.mkdir()
            (repo / "agents").mkdir()
            (repo / "agents" / "product-manager.md").write_text("# PM\n", encoding="utf-8")
            (repo / ".pi" / "profiles").mkdir(parents=True)
            (repo / ".pi" / "profiles" / "product-manager.json").write_text(
                json.dumps({"defaultProvider": "antigravity", "defaultModel": "gemini-4-neon", "defaultThinkingLevel": "high"}),
                encoding="utf-8",
            )
            orch = repo / ".orchestrator"
            orch.mkdir()

            st = server.get_pm_chat_state("pm-demo", repo, orch)
            self.assertTrue(st["available"])
            self.assertTrue(st["has_pm_profile"])
            self.assertFalse(st["busy"])
            self.assertEqual(st["defaults"]["model"], "gemini-4-neon")
            self.assertEqual(st["messages"], [])

            # Remote-only repo reports unavailable gracefully
            st_rem = server.get_pm_chat_state("remote-only", None, None)
            self.assertFalse(st_rem["available"])

            # Reset writes clean history
            rc, reset_st = server.reset_pm_chat("pm-demo", repo, orch)
            self.assertEqual(rc, 200)
            self.assertEqual(reset_st["messages"], [])

    def test_pm_media_extraction_and_safe_file_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "media-demo"
            ref_dir = repo / "docs" / "references" / "v0.3.0"
            ref_dir.mkdir(parents=True)
            img_a = ref_dir / "ART-001-A.png"
            img_b = ref_dir / "ART-001-B.png"
            img_a.write_bytes(b"\x89PNG\r\n\x1a\n")
            img_b.write_bytes(b"\x89PNG\r\n\x1a\n")
            (repo / ".env.local").write_text("SECRET=nope\n", encoding="utf-8")

            ll_dir = repo / "Saved" / "Logs" / "look-lock" / "v0.3.0"
            ll_dir.mkdir(parents=True)
            (ll_dir / "v0.3.0-look-lock.pdf").write_bytes(b"%PDF-1.4\n")
            (ll_dir / "manifest.json").write_text(
                json.dumps(
                    {
                        "version": "v0.3.0",
                        "title": "v0.3.0 Look Lock",
                        "items": [
                            {
                                "art_id": "ART-001",
                                "name": "Lantern",
                                "recommendation": "B",
                                "options": [
                                    {"label": "A", "title": "Bronze", "image": "docs/references/v0.3.0/ART-001-A.png"},
                                    {"label": "B", "title": "Jade", "image": "docs/references/v0.3.0/ART-001-B.png"},
                                ],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            # Safe resolver allows docs/references/*.png and blocks secrets/traversal
            self.assertIsNotNone(server._resolve_safe_project_media(repo, "docs/references/v0.3.0/ART-001-A.png"))
            self.assertIsNone(server._resolve_safe_project_media(repo, ".env.local"))
            self.assertIsNone(server._resolve_safe_project_media(repo, "docs/references/../../.env.local"))

            media = server.extract_pm_message_media(repo, "Saved v0.3.0-look-lock.pdf to your Desktop!", turn_started_ts=0.0)
            self.assertEqual(media["pdf_versions"], ["v0.3.0"])
            self.assertEqual(len(media["look_lock"]), 1)
            opts = media["look_lock"][0]["items"][0]["options"]
            self.assertEqual([o["label"] for o in opts], ["A", "B"])
            self.assertTrue(opts[1]["is_recommended"])

    def test_pipeline_model_overrides_propagate_through_http_state_and_stage_execution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "demo-proj"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "tools" / "orchestrator").mkdir(parents=True)
            (orch / "v0.9.0").mkdir(parents=True)

            # Minimal product + technical spec with one implementer ticket
            (repo / "docs" / "specs" / "v0.9.0.md").write_text("# v0.9.0 Product Spec\n", encoding="utf-8")
            (repo / "docs" / "specs" / "v0.9.0-technical-spec.md").write_text(
                "# v0.9.0 Technical Spec\n\n"
                "## Implementation Tickets\n\n"
                "| Ticket ID | Title | Owner | Owns | Shared edits | Depends On | Verification |\n"
                "| --- | --- | --- | --- | --- | --- | --- |\n"
                "| ARCH-001 | Build Core | Implementer | `src/core.py` | — | — | `pytest` |\n",
                encoding="utf-8",
            )

            # Fake pipeline.py that captures every invoked CLI command + overrides JSON contents
            capture_path = root / "pipeline-invocations.jsonl"
            fake_pipeline = repo / "tools" / "orchestrator" / "pipeline.py"
            fake_pipeline.write_text(
                "import json, sys\n"
                "from pathlib import Path\n"
                f"cap = Path({str(capture_path)!r})\n"
                "argv = sys.argv[1:]\n"
                "ov_json = None\n"
                "if '--overrides-json' in argv:\n"
                "    idx = argv.index('--overrides-json')\n"
                "    p = Path(argv[idx + 1])\n"
                "    if p.is_file():\n"
                "        ov_json = json.loads(p.read_text(encoding='utf-8'))\n"
                "rec = {'argv': argv, 'overrides_json': ov_json}\n"
                "with cap.open('a', encoding='utf-8') as fh:\n"
                "    fh.write(json.dumps(rec) + '\\n')\n",
                encoding="utf-8",
            )

            (repo / ".git").mkdir(exist_ok=True)
            prev_cfg = server.WorkflowHandler.config
            prev_def_env = os.environ.get("WORKFLOW_DEFAULT_MODELS_FILE")
            prev_run_cmd = server.run_cmd
            prev_models_cache = server._MODELS_CACHE

            def _fast_models_cmd(cmd, *args, **kwargs):
                if isinstance(cmd, (list, tuple)) and "--list-models" in cmd:
                    return (
                        "provider model context max-out thinking images\n"
                        "antigravity gemini-4-neon 1M 64k yes yes\n"
                        "antigravity gemini-4-hydrogen 1M 64k yes yes\n"
                        "openai-codex gpt-6.3-astra 400k 128k yes yes\n"
                    )
                return prev_run_cmd(cmd, *args, **kwargs)

            server.run_cmd = _fast_models_cmd
            server._MODELS_CACHE = None
            os.environ["WORKFLOW_DEFAULT_MODELS_FILE"] = str(root / "default-models.json")
            server.WorkflowHandler.config = server.MonitorConfig([repo], [])
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                index_html = urllib.request.urlopen(f"{base}/").read().decode("utf-8")
                m = re.search(r'<meta name="csrf-token" content="([^"]+)"', index_html)
                self.assertIsNotNone(m)
                csrf = m.group(1)

                def post_json(path: str, payload: dict) -> dict:
                    req = urllib.request.Request(
                        f"{base}{path}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
                        method="POST",
                    )
                    with urllib.request.urlopen(req) as resp:
                        self.assertEqual(resp.status, 200)
                        return json.loads(resp.read().decode("utf-8"))

                # 1. Verify default for architect-cold-review is antigravity / gemini-4-neon / high
                models_resp = json.loads(urllib.request.urlopen(f"{base}/api/models?project=demo-proj").read().decode("utf-8"))
                self.assertEqual(
                    models_resp["defaults"]["architect-cold-review"],
                    {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"},
                )

                # 2. Configure custom models via POST /api/pipeline/overrides for every key stage
                configured = {
                    "software-architect": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "medium"},
                    "architect-cold-review": {"provider": "antigravity", "model": "gemini-4-hydrogen", "thinking": "xhigh"},
                    "orchestrator": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "low"},
                    "implementer": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "high"},
                }
                for role_key, rcfg in configured.items():
                    res = post_json(
                        "/api/pipeline/overrides",
                        {"project": "demo-proj", "version": "v0.9.0", "role": role_key, **rcfg},
                    )
                    self.assertTrue(res["saved"])

                # 3. Verify GET /api/state reflects every configured provider/model/thinking
                st = json.loads(
                    urllib.request.urlopen(f"{base}/api/state?project=demo-proj&version=v0.9.0&refresh=1").read().decode("utf-8")
                )
                nodes_by_id = {n["id"]: n for n in st["nodes"]}
                arch = nodes_by_id["SOFTWARE-ARCHITECT"]
                self.assertEqual((arch["provider"], arch["model"], arch["thinking"]), ("openai-codex", "gpt-6.3-astra", "medium"))
                self.assertEqual(arch["model_source"], "custom")
                cr = arch["cold_review_stage"]
                self.assertEqual((cr["provider"], cr["model"], cr["thinking"]), ("antigravity", "gemini-4-hydrogen", "xhigh"))
                self.assertEqual(cr["model_source"], "custom")
                orch_n = nodes_by_id["ORCHESTRATOR"]
                self.assertEqual((orch_n["provider"], orch_n["model"], orch_n["thinking"]), ("antigravity", "gemini-4-neon", "low"))
                impl_n = nodes_by_id["ARCH-001"]
                self.assertEqual((impl_n["provider"], impl_n["model"], impl_n["thinking"]), ("openai-codex", "gpt-6.3-astra", "high"))

                # 4. Trigger stage-action Start for ARCHITECT-COLD-REVIEW with a fresh override & verify executed CLI args
                act_res = post_json(
                    "/api/stage/action",
                    {
                        "project": "demo-proj",
                        "version": "v0.9.0",
                        "stage_id": "ARCHITECT-COLD-REVIEW",
                        "action": "start",
                        "branch": "v0.9.0-spec",
                        "role": "architect-cold-review",
                        "provider": "openai-codex",
                        "model": "gpt-6.3-astra",
                        "thinking": "low",
                    },
                )
                self.assertTrue(act_res["ok"])

                # 5. Trigger pipeline/start with empty overrides={} and verify saved run-overrides.json roles are preserved
                start_res = post_json(
                    "/api/pipeline/start",
                    {
                        "project": "demo-proj",
                        "version": "v0.9.0",
                        "branch": "v0.9.0-spec",
                        "overrides": {},
                    },
                )
                self.assertTrue(start_res["started"])

                # Wait briefly for the two detached fake pipeline.py invocations to finish writing
                deadline = time.time() + 5.0
                records = []
                while time.time() < deadline:
                    if capture_path.is_file():
                        lines = [ln for ln in capture_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                        if len(lines) >= 2:
                            records = [json.loads(ln) for ln in lines]
                            break
                    time.sleep(0.02)
                self.assertEqual(len(records), 2, f"Expected 2 captured pipeline invocations, got {records}")

                stage_rec = next(r for r in records if r["argv"][0] == "stage-start")
                self.assertIn("--stage", stage_rec["argv"])
                self.assertEqual(stage_rec["argv"][stage_rec["argv"].index("--stage") + 1], "ARCHITECT-COLD-REVIEW")
                self.assertEqual(stage_rec["argv"][stage_rec["argv"].index("--role") + 1], "architect-cold-review")
                self.assertEqual(stage_rec["argv"][stage_rec["argv"].index("--provider") + 1], "openai-codex")
                self.assertEqual(stage_rec["argv"][stage_rec["argv"].index("--model") + 1], "gpt-6.3-astra")
                self.assertEqual(stage_rec["argv"][stage_rec["argv"].index("--thinking") + 1], "low")

                run_rec = next(r for r in records if r["argv"][0] == "run")
                self.assertIsInstance(run_rec["overrides_json"], dict)
                merged_roles = run_rec["overrides_json"]["roles"]
                self.assertEqual(merged_roles["software-architect"], {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "medium"})
                self.assertEqual(merged_roles["architect-cold-review"], {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "low"})
                self.assertEqual(merged_roles["orchestrator"], {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "low"})
                self.assertEqual(merged_roles["implementer"], {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "high"})
            finally:
                server._terminate_launched_procs(orch, version="v0.9.0")
                httpd.shutdown()
                httpd.server_close()
                server.WorkflowHandler.config = prev_cfg
                server.run_cmd = prev_run_cmd
                server._MODELS_CACHE = prev_models_cache
                if prev_def_env is None:
                    os.environ.pop("WORKFLOW_DEFAULT_MODELS_FILE", None)
                else:
                    os.environ["WORKFLOW_DEFAULT_MODELS_FILE"] = prev_def_env

    def test_static_assets_head_and_get_and_no_pm_chat_button(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "static-demo"
            repo.mkdir()
            (repo / ".git").mkdir(exist_ok=True)
            (repo / ".orchestrator").mkdir()

            prev_cfg = server.WorkflowHandler.config
            server.WorkflowHandler.config = server.MonitorConfig([repo], [])
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                for path, expected_ct in [
                    ("/", "text/html"),
                    ("/index.html", "text/html"),
                    ("/styles.css", "text/css"),
                    ("/app.js", "text/javascript"),
                    ("/persistence-pipeline.js", "text/javascript"),
                    ("/office3d.js", "text/javascript"),
                    ("/office3d-nav.js", "text/javascript"),
                ]:
                    req_head = urllib.request.Request(f"{base}{path}", method="HEAD")
                    with urllib.request.urlopen(req_head, timeout=3) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn(expected_ct, resp.headers.get("Content-Type", ""))
                        self.assertEqual(resp.read(), b"")

                    with urllib.request.urlopen(f"{base}{path}", timeout=3) as resp:
                        self.assertEqual(resp.status, 200)
                        body = resp.read().decode("utf-8")
                        self.assertGreater(len(body), 100)
                        if path in ("/", "/index.html"):
                            self.assertIn(f'name="csrf-token" content="{server.CSRF_TOKEN}"', body)
                            self.assertNotIn('id="btn-pm-chat"', body)
                            self.assertNotIn('id="agent-hub-view"', body)
                            self.assertNotIn('id="page-switch"', body)

                # Favicon returns 204 No Content
                with urllib.request.urlopen(f"{base}/favicon.ico", timeout=3) as resp:
                    self.assertEqual(resp.status, 204)

                # Unknown route returns 404
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"{base}/does-not-exist", timeout=3)
                self.assertEqual(ctx.exception.code, 404)
            finally:
                httpd.shutdown()
                httpd.server_close()
                server.WorkflowHandler.config = prev_cfg

    def test_origin_validation_and_csrf_across_all_post_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "sec-demo"
            repo.mkdir()
            (repo / ".git").mkdir(exist_ok=True)
            (repo / ".orchestrator").mkdir()

            prev_cfg = server.WorkflowHandler.config
            server.WorkflowHandler.config = server.MonitorConfig([repo], [])
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                # Every POST endpoint must reject missing CSRF with 403
                for ep in (
                    "/api/automation",
                    "/api/pipeline/overrides",
                    "/api/pipeline/stop",
                    "/api/stage/action",
                    "/api/pm-chat/reset",
                    "/api/project/clone",
                ):
                    req = urllib.request.Request(
                        f"{base}{ep}",
                        data=b"{}",
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req, timeout=3)
                    self.assertEqual(ctx.exception.code, 403, f"Expected 403 without CSRF on {ep}")

                # External untrusted Origin must be rejected even with a valid CSRF token
                req_evil = urllib.request.Request(
                    f"{base}/api/automation",
                    data=json.dumps({"enabled": False}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-CSRF-Token": server.CSRF_TOKEN,
                        "Origin": "https://evil.example.com",
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_evil:
                    urllib.request.urlopen(req_evil, timeout=3)
                self.assertEqual(ctx_evil.exception.code, 403)

                # Localhost & Tailscale Serve (via X-Forwarded-Host) origins are permitted
                for ok_origin, extra_hdrs in [
                    (f"http://127.0.0.1:{port}", {}),
                    ("https://my-box.tail1234.ts.net", {"X-Forwarded-Host": "my-box.tail1234.ts.net"}),
                ]:
                    req_ok = urllib.request.Request(
                        f"{base}/api/automation",
                        data=json.dumps({"enabled": False}).encode("utf-8"),
                        headers={
                            "Content-Type": "application/json",
                            "X-CSRF-Token": server.CSRF_TOKEN,
                            "Origin": ok_origin,
                            **extra_hdrs,
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(req_ok, timeout=3) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertFalse(json.loads(resp.read().decode("utf-8"))["enabled"])
            finally:
                httpd.shutdown()
                httpd.server_close()
                server.WorkflowHandler.config = prev_cfg

    def test_log_brief_project_file_and_pdf_endpoints_with_traversal_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "files-demo"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            (orch / "v0.5.0" / "briefs").mkdir(parents=True)
            (repo / "docs" / "references" / "v0.5.0").mkdir(parents=True)
            (repo / "Saved" / "Logs" / "look-lock" / "v0.5.0").mkdir(parents=True)
            (repo / ".git").mkdir(exist_ok=True)

            (orch / "v0.5.0" / "ARCH-001.log").write_text("line 1\nline 2\n", encoding="utf-8", newline="\n")
            packet = "# Brief ARCH-001\n" + "a" * 171021 + "\nVerification map: ✓\n"
            packet_path = orch / "v0.5.0" / "briefs" / "ARCH-001.md"
            packet_path.write_text(packet, encoding="utf-8", newline="\n")
            (repo / "secret.txt").write_text("TOP SECRET", encoding="utf-8")
            (repo / "docs" / "references" / "v0.5.0" / "mock.png").write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")
            (repo / "Saved" / "Logs" / "look-lock" / "v0.5.0" / "v0.5.0-look-lock.pdf").write_bytes(b"%PDF-1.4\nFAKE")

            prev_cfg = server.WorkflowHandler.config
            server.WorkflowHandler.config = server.MonitorConfig([repo], [])
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"

                # Valid log & brief
                log_res = json.loads(
                    urllib.request.urlopen(f"{base}/api/log?project=files-demo&file=v0.5.0/ARCH-001.log", timeout=3).read().decode("utf-8")
                )
                self.assertIn("line 2", log_res["content"])

                brief_res = json.loads(
                    urllib.request.urlopen(f"{base}/api/brief?project=files-demo&file=v0.5.0/briefs/ARCH-001.md", timeout=3).read().decode("utf-8")
                )
                self.assertEqual(packet, brief_res["content"])
                self.assertFalse(brief_res["truncated"])
                packet_path.write_text(packet * 8, encoding="utf-8", newline="\n")
                url = f"{base}/api/brief?project=files-demo&file=v0.5.0/briefs/ARCH-001.md"
                preview = json.loads(urllib.request.urlopen(url, timeout=3).read())
                self.assertTrue(preview["truncated"])
                self.assertLess(len(preview["content"]), preview["size_bytes"])
                with urllib.request.urlopen(url + "&download=1", timeout=3) as response:
                    self.assertIn("attachment", response.headers["Content-Disposition"])
                    self.assertEqual(response.read(), packet_path.read_bytes())

                # Path traversal blocked on /api/log and /api/brief
                for bad_url in (
                    f"{base}/api/log?project=files-demo&file=../../../secret.txt",
                    f"{base}/api/brief?project=files-demo&file=../../../secret.txt",
                    f"{base}/api/brief?project=files-demo&file=../../../secret.txt&download=1",
                    f"{base}/api/project-file?project=files-demo&path=secret.txt",
                    f"{base}/api/project-file?project=files-demo&path=docs/references/../../secret.txt",
                    f"{base}/api/pm-chat/pdf?project=files-demo&version=../../bad",
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(bad_url, timeout=3)
                    self.assertIn(ctx.exception.code, (400, 403, 404), f"Traversal should fail on {bad_url}")

                # Valid project image & look-lock PDF
                with urllib.request.urlopen(
                    f"{base}/api/project-file?project=files-demo&path=docs/references/v0.5.0/mock.png", timeout=3
                ) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("image/png", resp.headers.get("Content-Type", ""))
                    self.assertTrue(resp.read().startswith(b"\x89PNG"))

                with urllib.request.urlopen(
                    f"{base}/api/pm-chat/pdf?project=files-demo&version=v0.5.0", timeout=3
                ) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("application/pdf", resp.headers.get("Content-Type", ""))
                    self.assertTrue(resp.read().startswith(b"%PDF"))
            finally:
                httpd.shutdown()
                httpd.server_close()
                server.WorkflowHandler.config = prev_cfg

    def test_pm_chat_stage_stop_and_api_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "pm-http-demo"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            (repo / "tools" / "orchestrator").mkdir(parents=True)
            (repo / "agents").mkdir(parents=True)
            (repo / "agents" / "product-manager.md").write_text("# PM\n", encoding="utf-8")
            (orch / "v0.6.0").mkdir(parents=True)
            (repo / ".git").mkdir(exist_ok=True)

            # Fake pipeline.py supporting stage-stop
            (repo / "tools" / "orchestrator" / "pipeline.py").write_text(
                "import json, sys\n"
                "if len(sys.argv) > 1 and sys.argv[1] == 'stage-stop':\n"
                "    st = sys.argv[sys.argv.index('--stage') + 1] if '--stage' in sys.argv else ''\n"
                "    print(json.dumps({'stopped': True, 'stage': st}))\n",
                encoding="utf-8",
            )

            prev_cfg = server.WorkflowHandler.config
            server.WorkflowHandler.config = server.MonitorConfig([repo], [])
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                hdrs = {"Content-Type": "application/json", "X-CSRF-Token": server.CSRF_TOKEN}

                # GET /api/projects, /api/usage, /api/pm-chat
                projs = json.loads(urllib.request.urlopen(f"{base}/api/projects", timeout=3).read().decode("utf-8"))
                self.assertTrue(any(p["id"] == "pm-http-demo" for p in projs["projects"]))

                usage = json.loads(urllib.request.urlopen(f"{base}/api/usage?project=pm-http-demo", timeout=3).read().decode("utf-8"))
                self.assertIn("system", usage)

                chat_st = json.loads(
                    urllib.request.urlopen(f"{base}/api/pm-chat?project=pm-http-demo", timeout=3).read().decode("utf-8")
                )
                self.assertTrue(chat_st["available"])

                # Removed Agent Hub endpoints must return 404
                for removed_ep in (
                    "/api/agent-chat/profiles?project=pm-http-demo",
                    "/api/agent-chat?project=pm-http-demo&agent=product-manager",
                    "/api/agent-chat/commands?project=pm-http-demo&agent=product-manager",
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_gone:
                        urllib.request.urlopen(f"{base}{removed_ep}", timeout=3)
                    self.assertEqual(ctx_gone.exception.code, 404)

                # Empty message to /api/pm-chat/send returns 400
                req_empty = urllib.request.Request(
                    f"{base}/api/pm-chat/send",
                    data=json.dumps({"project": "pm-http-demo", "message": "   "}).encode("utf-8"),
                    headers=hdrs,
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_empty:
                    urllib.request.urlopen(req_empty, timeout=3)
                self.assertEqual(ctx_empty.exception.code, 400)

                # Reset & stop on pm-chat return 200
                for ep, body in [
                    ("/api/pm-chat/reset", {"project": "pm-http-demo"}),
                    ("/api/pm-chat/stop", {"project": "pm-http-demo"}),
                ]:
                    req = urllib.request.Request(f"{base}{ep}", data=json.dumps(body).encode("utf-8"), headers=hdrs, method="POST")
                    with urllib.request.urlopen(req, timeout=3) as resp:
                        self.assertEqual(resp.status, 200)

                # Stage stop via /api/stage/action works for ARCHITECT-COLD-REVIEW
                req_stop = urllib.request.Request(
                    f"{base}/api/stage/action",
                    data=json.dumps(
                        {
                            "project": "pm-http-demo",
                            "version": "v0.6.0",
                            "stage_id": "ARCHITECT-COLD-REVIEW",
                            "action": "stop",
                        }
                    ).encode("utf-8"),
                    headers=hdrs,
                    method="POST",
                )
                with urllib.request.urlopen(req_stop, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    data = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(data["stopped"])
                    self.assertEqual(data["action"], "stop")
                    self.assertEqual(data["stage"], "ARCHITECT-COLD-REVIEW")

                # Invalid stage_id / action / version return 400
                for bad_payload in [
                    {"project": "pm-http-demo", "version": "v0.6.0", "stage_id": "../bad", "action": "start"},
                    {"project": "pm-http-demo", "version": "v0.6.0", "stage_id": "SOFTWARE-ARCHITECT", "action": "nuke"},
                    {"project": "pm-http-demo", "version": "badver", "stage_id": "SOFTWARE-ARCHITECT", "action": "start"},
                ]:
                    req_bad = urllib.request.Request(
                        f"{base}/api/stage/action",
                        data=json.dumps(bad_payload).encode("utf-8"),
                        headers=hdrs,
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
                        urllib.request.urlopen(req_bad, timeout=3)
                    self.assertEqual(ctx_bad.exception.code, 400)
            finally:
                httpd.shutdown()
                httpd.server_close()
                server.WorkflowHandler.config = prev_cfg

    def test_architect_cold_review_stage_runs_and_telemetry_merge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "cold-telemetry"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver = orch / "v0.7.0"
            (repo / "docs" / "specs").mkdir(parents=True)
            ver.mkdir(parents=True)
            (repo / ".git").mkdir(exist_ok=True)

            (repo / "docs" / "specs" / "v0.7.0.md").write_text("# Product Spec\n", encoding="utf-8")
            (repo / "docs" / "specs" / "v0.7.0-technical-spec.md").write_text(
                "# Technical Spec\n\n## Implementation Tickets\n"
                "| Ticket ID | Title | Owner | Owns | Shared edits | Depends On | Verification |\n"
                "| --- | --- | --- | --- | --- | --- | --- |\n"
                "| ARCH-001 | Core | Implementer | `a.py` | — | — | `pytest` |\n",
                encoding="utf-8",
            )
            (ver / "SOFTWARE-ARCHITECT-20261213-010000.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID:    SOFTWARE-ARCHITECT\n"
                "Run ID:       SOFTWARE-ARCHITECT-1\n"
                "Role Profile: agents/software-architect.md (software-architect)\n"
                "Runtime:      pi-profile (provider=antigravity, model=gemini-4-neon, thinking=high)\n"
                "Dispatch UTC: 2026-12-13T01:00:00Z\n"
                "===================================\n"
                "[ARCHITECT-STEP] GATES: RA=PASS SP=PASS findings=0\n"
                "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-13T01:05:00Z ===\n",
                encoding="utf-8",
            )
            (ver / "ARCHITECT-COLD-REVIEW-20261213-010600.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID:    ARCHITECT-COLD-REVIEW\n"
                "Run ID:       ARCHITECT-COLD-REVIEW-1\n"
                "Role Profile: agents/software-architect.md (software-architect)\n"
                "Runtime:      pi-profile (provider=antigravity, model=gemini-4-neon, thinking=high)\n"
                "Dispatch UTC: 2026-12-13T01:06:00Z\n"
                "===================================\n"
                "[ARCHITECT-STEP] COLD-REVIEW: pass=1 status=PASS findings=0 summary=Spec verified clean\n"
                "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-13T01:08:00Z ===\n",
                encoding="utf-8",
            )

            st = server.collect_state(repo, orch, "v0.7.0")
            arch = next(n for n in st["nodes"] if n["id"] == "SOFTWARE-ARCHITECT")
            self.assertEqual(len(arch["runs"]), 2)
            self.assertEqual(arch["cold_review_stage"]["id"], "ARCHITECT-COLD-REVIEW")
            self.assertEqual(arch["cold_review_stage"]["status"], "completed")
            self.assertEqual(len(arch["cold_review_stage"]["runs"]), 1)
            cr = arch["architect_details"]["cold_review"]
            self.assertEqual(cr["verdict"], "PASS")
            self.assertEqual(cr["passes"], 1)
            self.assertEqual(cr["findings"], 0)
            self.assertIn("Spec verified clean", cr["summary"])

            # While ARCHITECT-COLD-REVIEW is actively running, parent SOFTWARE-ARCHITECT must report running
            active = orch / "active"
            active.mkdir(parents=True, exist_ok=True)
            (active / "ARCHITECT-COLD-REVIEW.json").write_text(
                json.dumps({"ticket_id": "ARCHITECT-COLD-REVIEW", "pid": server.os.getpid(), "role": "architect-cold-review"}),
                encoding="utf-8",
            )
            server._CACHE.clear()
            st_running = server.collect_state(repo, orch, "v0.7.0")
            arch_running = next(n for n in st_running["nodes"] if n["id"] == "SOFTWARE-ARCHITECT")
            self.assertEqual(arch_running["status"], "running")
            self.assertEqual(arch_running["cold_review_stage"]["status"], "running")

    def test_pm_stage_logs_do_not_spawn_remediation_nodes_and_track_cold_review(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "pm-no-remediation"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver = orch / "v0.8.0"
            active = orch / "active"
            (repo / "docs" / "specs").mkdir(parents=True)
            ver.mkdir(parents=True)
            active.mkdir(parents=True)
            (repo / ".git").mkdir(exist_ok=True)
            (repo / "docs" / "specs" / "v0.8.0.md").write_text("# Product Spec v0.8.0\n", encoding="utf-8")

            # Runner log written by /api/stage/action plus stage logs must NOT spawn remediation tickets
            (ver / "stage-action-PRODUCT-MANAGER.log").write_text("", encoding="utf-8")
            (ver / "PM-COLD-REVIEW-20261213-010000.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID:    PM-COLD-REVIEW\n"
                "Run ID:       PM-COLD-REVIEW-1\n"
                "Role Profile: agents/product-manager.md (product-manager)\n"
                "Runtime:      pi-profile (provider=antigravity, model=gemini-4-neon, thinking=high)\n"
                "Dispatch UTC: 2026-12-13T01:00:00Z\n"
                "===================================\n"
                "[PM-STEP] COLD-REVIEW: pass=1 status=FINDINGS findings=2 summary=Missing AC edge case\n"
                "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-13T01:01:00Z ===\n",
                encoding="utf-8",
            )
            (ver / "PRODUCT-MANAGER-20261213-010200.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID:    PRODUCT-MANAGER\n"
                "Run ID:       PRODUCT-MANAGER-1\n"
                "Role Profile: agents/product-manager.md (product-manager)\n"
                "Runtime:      pi-profile (provider=antigravity, model=gemini-4-neon, thinking=high)\n"
                "Dispatch UTC: 2026-12-13T01:02:00Z\n"
                "===================================\n"
                "[PM-STEP] COLD-REVIEW: pass=1 status=RESOLVED findings=2 summary=Resolved both findings\n"
                "[PM-STEP] GATES: PS=PASS AI=PASS findings=0\n"
                "[PM-STEP] PUSHED: pushed=yes\n"
                "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-13T01:05:00Z ===\n",
                encoding="utf-8",
            )

            st = server.collect_state(repo, orch, "v0.8.0")
            ids = [n["id"] for n in st["nodes"]]
            self.assertEqual(ids, ["PRODUCT-MANAGER", "SOFTWARE-ARCHITECT", "ORCHESTRATOR"])
            pm = next(n for n in st["nodes"] if n["id"] == "PRODUCT-MANAGER")
            self.assertEqual(pm["status"], "completed")
            self.assertEqual(pm["stage_details"]["cold_review"]["status"], "completed")
            self.assertEqual(pm["stage_details"]["cold_review"]["verdict"], "RESOLVED")

            # While PM-COLD-REVIEW is actively running, PRODUCT-MANAGER must report running (not ready)
            (active / "PM-COLD-REVIEW.json").write_text(
                json.dumps({"ticket_id": "PM-COLD-REVIEW", "pid": server.os.getpid(), "role": "pm-cold-review"}),
                encoding="utf-8",
            )
            server._CACHE.clear()
            st_running = server.collect_state(repo, orch, "v0.8.0")
            self.assertEqual([n["id"] for n in st_running["nodes"]], ["PRODUCT-MANAGER", "SOFTWARE-ARCHITECT", "ORCHESTRATOR"])
            pm_running = next(n for n in st_running["nodes"] if n["id"] == "PRODUCT-MANAGER")
            self.assertEqual(pm_running["status"], "running")
            self.assertEqual(pm_running["cold_review_stage"]["status"], "running")

    def test_pm_stage_triage_telemetry_tracks_accepted_and_rejected_findings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "pm-triage"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver = orch / "v0.8.1"
            active = orch / "active"
            (repo / "docs" / "specs").mkdir(parents=True)
            ver.mkdir(parents=True)
            active.mkdir(parents=True)
            (repo / ".git").mkdir(exist_ok=True)
            (repo / "docs" / "specs" / "v0.8.1.md").write_text("# Product Spec v0.8.1\n", encoding="utf-8")

            # 1. Read-only PM-COLD-REVIEW completes with 4 findings; parent PM is now running to triage
            (ver / "PM-COLD-REVIEW-20261214-010000.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID:    PM-COLD-REVIEW\n"
                "Run ID:       PM-COLD-REVIEW-1\n"
                "Role Profile: agents/product-manager.md (product-manager)\n"
                "Runtime:      pi-profile (provider=antigravity, model=gemini-4-neon, thinking=high)\n"
                "Dispatch UTC: 2026-12-14T01:00:00Z\n"
                "===================================\n"
                "[PM-STEP] COLD-REVIEW: pass=1 status=FINDINGS findings=4 summary=2 valid, 2 questionable\n"
                "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-14T01:01:00Z ===\n",
                encoding="utf-8",
            )
            (active / "PRODUCT-MANAGER.json").write_text(
                json.dumps({"ticket_id": "PRODUCT-MANAGER", "pid": server.os.getpid(), "role": "product-manager"}),
                encoding="utf-8",
            )
            server._CACHE.clear()
            st_triaging = server.collect_state(repo, orch, "v0.8.1")
            pm_triaging = next(n for n in st_triaging["nodes"] if n["id"] == "PRODUCT-MANAGER")
            self.assertEqual(pm_triaging["status"], "running")
            cr_sub_triaging = next(s for s in pm_triaging["substeps"] if s["id"] == "cold-review")
            self.assertEqual(cr_sub_triaging["status"], "running")
            self.assertIn("PM triaging 4 findings", cr_sub_triaging["detail"])
            self.assertIn("never writes", pm_triaging["scope"].lower())
            self.assertIn("triage", pm_triaging["scope"].lower())

            # 2. Parent PM finishes triaging: accepts 2 valid findings, rejects 2 invalid findings
            (active / "PRODUCT-MANAGER.json").unlink()
            (ver / "PRODUCT-MANAGER-20261214-010200.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID:    PRODUCT-MANAGER\n"
                "Run ID:       PRODUCT-MANAGER-1\n"
                "Role Profile: agents/product-manager.md (product-manager)\n"
                "Runtime:      pi-profile (provider=antigravity, model=gemini-4-neon, thinking=high)\n"
                "Dispatch UTC: 2026-12-14T01:02:00Z\n"
                "===================================\n"
                "[PM-STEP] COLD-REVIEW: pass=1 status=TRIAGED findings=4 accepted=2 rejected=2 summary=Implemented 2 valid fixes; rejected 2 out-of-scope suggestions\n"
                "[PM-STEP] GATES: PS=PASS AI=PASS findings=0\n"
                "[PM-STEP] PUSHED: pushed=yes\n"
                "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-14T01:05:00Z ===\n",
                encoding="utf-8",
            )
            server._CACHE.clear()
            st_done = server.collect_state(repo, orch, "v0.8.1")
            pm_done = next(n for n in st_done["nodes"] if n["id"] == "PRODUCT-MANAGER")
            self.assertEqual(pm_done["status"], "completed")
            cr = pm_done["stage_details"]["cold_review"]
            self.assertEqual(cr["status"], "completed")
            self.assertEqual(cr["verdict"], "TRIAGED")
            self.assertEqual(cr["findings"], 4)
            self.assertEqual(cr["accepted"], 2)
            self.assertEqual(cr["rejected"], 2)
            cr_sub_done = next(s for s in pm_done["substeps"] if s["id"] == "cold-review")
            self.assertIn("2/4 valid, 2 rejected", cr_sub_done["detail"])

    def test_architect_stage_triage_telemetry_tracks_accepted_and_rejected_findings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "arch-triage"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver = orch / "v0.8.2"
            active = orch / "active"
            (repo / "docs" / "specs").mkdir(parents=True)
            ver.mkdir(parents=True)
            active.mkdir(parents=True)
            (repo / ".git").mkdir(exist_ok=True)
            (repo / "docs" / "specs" / "v0.8.2.md").write_text("# Product Spec v0.8.2\n", encoding="utf-8")
            (repo / "docs" / "specs" / "v0.8.2-technical-spec.md").write_text(
                "# Technical Spec v0.8.2\n\n## Implementation Tickets\n", encoding="utf-8"
            )

            # 1. Read-only ARCHITECT-COLD-REVIEW completes with 5 findings; parent SOFTWARE-ARCHITECT is now triaging
            (ver / "ARCHITECT-COLD-REVIEW-20261214-020000.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID:    ARCHITECT-COLD-REVIEW\n"
                "Run ID:       ARCHITECT-COLD-REVIEW-1\n"
                "Role Profile: agents/software-architect.md (software-architect)\n"
                "Runtime:      pi-profile (provider=antigravity, model=gemini-4-neon, thinking=high)\n"
                "Dispatch UTC: 2026-12-14T02:00:00Z\n"
                "===================================\n"
                "[ARCHITECT-STEP] COLD-REVIEW: pass=1 status=FINDINGS findings=5 summary=3 valid, 2 nitpicks\n"
                "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-14T02:01:00Z ===\n",
                encoding="utf-8",
            )
            (active / "SOFTWARE-ARCHITECT.json").write_text(
                json.dumps({"ticket_id": "SOFTWARE-ARCHITECT", "pid": server.os.getpid(), "role": "software-architect"}),
                encoding="utf-8",
            )
            server._CACHE.clear()
            st_triaging = server.collect_state(repo, orch, "v0.8.2")
            arch_triaging = next(n for n in st_triaging["nodes"] if n["id"] == "SOFTWARE-ARCHITECT")
            self.assertEqual(arch_triaging["status"], "running")
            cr_sub_triaging = next(s for s in arch_triaging["substeps"] if s["id"] == "cold-review")
            self.assertEqual(cr_sub_triaging["status"], "running")
            self.assertIn("Architect triaging 5 findings", cr_sub_triaging["detail"])
            self.assertIn("never writes", arch_triaging["scope"].lower())
            self.assertIn("only valid findings", arch_triaging["scope"].lower())

            # 2. Parent SOFTWARE-ARCHITECT finishes triaging: accepts 3 valid findings, rejects 2 invalid findings
            (active / "SOFTWARE-ARCHITECT.json").unlink()
            (ver / "SOFTWARE-ARCHITECT-20261214-020200.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID:    SOFTWARE-ARCHITECT\n"
                "Run ID:       SOFTWARE-ARCHITECT-2\n"
                "Role Profile: agents/software-architect.md (software-architect)\n"
                "Runtime:      pi-profile (provider=antigravity, model=gemini-4-neon, thinking=high)\n"
                "Dispatch UTC: 2026-12-14T02:02:00Z\n"
                "===================================\n"
                "[ARCHITECT-STEP] COLD-REVIEW: pass=1 status=TRIAGED findings=5 accepted=3 rejected=2 summary=Fixed 3 valid DAG/contract issues; rejected 2 nitpicks\n"
                "[ARCHITECT-STEP] GATES: RA=PASS SP=PASS findings=0\n"
                "[ARCHITECT-STEP] PUSHED: pushed=yes delegated_decisions=0\n"
                "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-14T02:05:00Z ===\n",
                encoding="utf-8",
            )
            server._CACHE.clear()
            st_done = server.collect_state(repo, orch, "v0.8.2")
            arch_done = next(n for n in st_done["nodes"] if n["id"] == "SOFTWARE-ARCHITECT")
            self.assertEqual(arch_done["status"], "completed")
            cr = arch_done["architect_details"]["cold_review"]
            self.assertEqual(cr["status"], "completed")
            self.assertEqual(cr["verdict"], "TRIAGED")
            self.assertEqual(cr["findings"], 5)
            self.assertEqual(cr["accepted"], 3)
            self.assertEqual(cr["rejected"], 2)
            cr_sub_done = next(s for s in arch_done["substeps"] if s["id"] == "cold-review")
            self.assertIn("3/5 valid, 2 rejected", cr_sub_done["detail"])

    def test_default_models_persist_and_reset_via_http_api(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "defaults-repo"
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "tools" / "orchestrator").mkdir(parents=True)
            (repo / "tools" / "orchestrator" / "pipeline.py").write_text("# runner\n", encoding="utf-8")
            (repo / ".git").mkdir(exist_ok=True)
            (repo / "docs" / "specs" / "v0.9.0.md").write_text("# Spec\n", encoding="utf-8")

            defaults_file = Path(td) / "default-models.json"
            cfg = server.MonitorConfig([repo], [])
            prev_cfg = server.WorkflowHandler.config
            prev_run_cmd = server.run_cmd
            prev_models_cache = server._MODELS_CACHE

            def _fast_models_cmd(cmd, *args, **kwargs):
                if isinstance(cmd, (list, tuple)) and "--list-models" in cmd:
                    return (
                        "provider model context max-out thinking images\n"
                        "antigravity gemini-4-neon 1M 64k yes yes\n"
                        "antigravity gemini-4-hydrogen 1M 64k yes yes\n"
                        "openai-codex gpt-6.3-astra 400k 128k yes yes\n"
                    )
                return prev_run_cmd(cmd, *args, **kwargs)

            server.run_cmd = _fast_models_cmd
            server._MODELS_CACHE = None
            server.WorkflowHandler.config = cfg
            httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            t.start()
            prev_env = server.os.environ.get("WORKFLOW_DEFAULT_MODELS_FILE")
            server.os.environ["WORKFLOW_DEFAULT_MODELS_FILE"] = str(defaults_file)
            try:
                base = f"http://127.0.0.1:{port}"
                # Missing CSRF must be rejected with 403
                bad_req = urllib.request.Request(
                    f"{base}/api/defaults/models",
                    data=json.dumps({"roles": {"pm-cold-review": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "medium"}}}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Origin": base},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_403:
                    urllib.request.urlopen(bad_req, timeout=3)
                self.assertEqual(ctx_403.exception.code, 403)

                # Save persisted defaults with valid CSRF
                save_req = urllib.request.Request(
                    f"{base}/api/defaults/models",
                    data=json.dumps(
                        {
                            "project": repo.name,
                            "roles": {
                                "pm-cold-review": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "medium"},
                                "product-manager": {"provider": "antigravity", "model": "gemini-4-hydrogen", "thinking": "high"},
                            },
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Origin": base, "X-CSRF-Token": server.CSRF_TOKEN},
                    method="POST",
                )
                with urllib.request.urlopen(save_req, timeout=5) as resp:
                    saved = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(saved["ok"])
                self.assertTrue(defaults_file.is_file())
                self.assertEqual(saved["defaults"]["pm-cold-review"]["model"], "gpt-6.3-astra")
                self.assertEqual(saved["defaults"]["pm-cold-review"]["thinking"], "medium")
                self.assertEqual(saved["saved_defaults"]["product-manager"]["model"], "gemini-4-hydrogen")

                # /api/state reflects the saved defaults as "default" (not "custom" per-run override)
                with urllib.request.urlopen(f"{base}/api/state?project={repo.name}&version=v0.9.0", timeout=5) as resp:
                    st = json.loads(resp.read().decode("utf-8"))
                pm = next(n for n in st["nodes"] if n["id"] == "PRODUCT-MANAGER")
                self.assertEqual(pm["model"], "gemini-4-hydrogen")
                self.assertEqual(pm["model_source"], "default")
                self.assertEqual(pm["cold_review_stage"]["model"], "gpt-6.3-astra")
                self.assertEqual(pm["cold_review_stage"]["thinking"], "medium")

                # Reset clears persisted file and reverts to built-in defaults
                reset_req = urllib.request.Request(
                    f"{base}/api/defaults/models",
                    data=json.dumps({"project": repo.name, "reset": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Origin": base, "X-CSRF-Token": server.CSRF_TOKEN},
                    method="POST",
                )
                with urllib.request.urlopen(reset_req, timeout=5) as resp:
                    reset_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(reset_data["ok"])
                self.assertTrue(reset_data["reset"])
                self.assertFalse(defaults_file.exists())
                self.assertEqual(reset_data["saved_defaults"], {})
            finally:
                if prev_env is None:
                    server.os.environ.pop("WORKFLOW_DEFAULT_MODELS_FILE", None)
                else:
                    server.os.environ["WORKFLOW_DEFAULT_MODELS_FILE"] = prev_env
                httpd.shutdown()
                httpd.server_close()
                server.WorkflowHandler.config = prev_cfg
                server.run_cmd = prev_run_cmd
                server._MODELS_CACHE = prev_models_cache

    def test_per_stage_auto_start_toggles_and_handoff_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "auto-stages-repo"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver = orch / "v0.9.1"
            (repo / "tools" / "orchestrator").mkdir(parents=True)
            (repo / "tools" / "orchestrator" / "pipeline.py").write_text("# runner\n", encoding="utf-8")
            ver.mkdir(parents=True)
            (repo / ".git").mkdir(exist_ok=True)

            auto_file = Path(td) / "auto-start.json"
            cfg = server.MonitorConfig([repo], [])
            prev_env = server.os.environ.get("WORKFLOW_AUTO_START_FILE")
            server.os.environ["WORKFLOW_AUTO_START_FILE"] = str(auto_file)
            try:
                # Reset all 3 stage toggles OFF
                for sid in ("PRODUCT-MANAGER", "SOFTWARE-ARCHITECT", "ORCHESTRATOR"):
                    code, _ = server.set_stage_auto_start(cfg, sid, False)
                    self.assertEqual(code, 200)

                # Simulate PM completed handoff -> awaiting Software Architect
                (ver / "pipeline-state.json").write_text(
                    json.dumps(
                        {
                            "version": "v0.9.1",
                            "branch": "v0.9.1-spec",
                            "pr_number": 21,
                            "status": "completed",
                            "phase": "awaiting-architect",
                            "stages": {
                                "PRODUCT-MANAGER": {"status": "completed", "run_id": "pm-1"},
                                "SOFTWARE-ARCHITECT": {"status": "pending"},
                                "ORCHESTRATOR": {"status": "pending"},
                            },
                        }
                    ),
                    encoding="utf-8",
                )

                launched: list[dict[str, object]] = []

                def fake_stage_action(**kwargs: object) -> tuple[int, dict[str, object]]:
                    launched.append(dict(kwargs))
                    return 200, {"ok": True, "pid": 5151}

                with mock.patch.object(server, "run_stage_action", side_effect=fake_stage_action):
                    code, snap = server.set_stage_auto_start(cfg, "SOFTWARE-ARCHITECT", True)
                self.assertEqual(code, 200)
                self.assertTrue(snap["stages"]["SOFTWARE-ARCHITECT"])
                self.assertTrue(auto_file.is_file())
                self.assertEqual(len(launched), 1)
                self.assertEqual(launched[0]["stage_id"], "SOFTWARE-ARCHITECT")
                self.assertEqual(launched[0]["action"], "start")

                # Simulate Software Architect completed handoff -> awaiting Orchestrator
                (ver / "pipeline-state.json").write_text(
                    json.dumps(
                        {
                            "version": "v0.9.1",
                            "branch": "v0.9.1-spec",
                            "pr_number": 21,
                            "status": "completed",
                            "phase": "awaiting-orchestrator",
                            "stages": {
                                "PRODUCT-MANAGER": {"status": "completed", "run_id": "pm-1"},
                                "SOFTWARE-ARCHITECT": {"status": "completed", "run_id": "sa-1"},
                                "ORCHESTRATOR": {"status": "pending"},
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                with mock.patch.object(server, "run_stage_action", side_effect=fake_stage_action):
                    code, snap = server.set_stage_auto_start(cfg, "ORCHESTRATOR", True)
                self.assertEqual(code, 200)
                self.assertTrue(snap["stages"]["ORCHESTRATOR"])
                self.assertEqual(len(launched), 2)
                self.assertEqual(launched[1]["stage_id"], "ORCHESTRATOR")
                self.assertEqual(launched[1]["action"], "start")

                # Cleanly disable back to OFF
                for sid in ("PRODUCT-MANAGER", "SOFTWARE-ARCHITECT", "ORCHESTRATOR"):
                    server.set_stage_auto_start(cfg, sid, False)
            finally:
                if prev_env is None:
                    server.os.environ.pop("WORKFLOW_AUTO_START_FILE", None)
                else:
                    server.os.environ["WORKFLOW_AUTO_START_FILE"] = prev_env

    def test_duplicate_stage_start_rejected_and_live_ps_overrides_stale_failed_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "dup-guard-repo"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver = orch / "v0.9.2"
            active = orch / "active"
            (repo / "tools" / "orchestrator").mkdir(parents=True)
            (repo / "tools" / "orchestrator" / "pipeline.py").write_text("# runner\n", encoding="utf-8")
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "v0.9.2.md").write_text("# Spec\n", encoding="utf-8")
            ver.mkdir(parents=True)
            active.mkdir(parents=True)
            (repo / ".git").mkdir(exist_ok=True)

            # 1. Duplicate start while active/<stage>.json has a live PID returns 409 Conflict
            (active / "SOFTWARE-ARCHITECT.json").write_text(
                json.dumps({"ticket_id": "SOFTWARE-ARCHITECT", "pid": server.os.getpid()}),
                encoding="utf-8",
            )
            code, resp = server.run_stage_action(
                project_dir=repo,
                orch_dir=orch,
                version="v0.9.2",
                stage_id="SOFTWARE-ARCHITECT",
                action="start",
            )
            self.assertEqual(code, 409)
            self.assertTrue(resp.get("already_running"))
            self.assertEqual(resp.get("pid"), server.os.getpid())

            # 2. Even if active marker was cleared & pipeline-state says failed, a live pipeline.py ps entry reports running
            (active / "SOFTWARE-ARCHITECT.json").unlink()
            (ver / "pipeline-state.json").write_text(
                json.dumps(
                    {
                        "version": "v0.9.2",
                        "status": "failed",
                        "runner_pid": 999999,
                        "stages": {
                            "PRODUCT-MANAGER": {"status": "completed"},
                            "SOFTWARE-ARCHITECT": {"status": "failed", "pid": 999998, "exit_code": 1},
                        },
                    }
                ),
                encoding="utf-8",
            )
            fake_ps = [
                {
                    "pid": server.os.getpid(),
                    "ppid": 1,
                    "cpu": 1.0,
                    "mem": 0.5,
                    "etime": "05:00",
                    "tty": "?",
                    "kind": "orchestrator_cli",
                    "cmd": "python3 tools/orchestrator/pipeline.py stage-start ...",
                    "_full_cmd": f"python3 {repo}/tools/orchestrator/pipeline.py stage-start --repo-root {repo} --version v0.9.2 --stage SOFTWARE-ARCHITECT --mode start",
                }
            ]
            server._CACHE.clear()
            with mock.patch.object(server, "get_live_processes", return_value=fake_ps):
                st = server.collect_state(repo, orch, "v0.9.2")
            sa = next(n for n in st["nodes"] if n["id"] == "SOFTWARE-ARCHITECT")
            self.assertEqual(sa["status"], "running")

    def test_shared_images_listing_direct_serving_traversal_block_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "img-repo"
            repo.mkdir()
            (repo / ".git").mkdir(exist_ok=True)
            img_dir = Path(td) / "agent-images"
            (img_dir / "v0.2.1").mkdir(parents=True)
            png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
            (img_dir / "hero.png").write_bytes(png_bytes)
            (img_dir / "v0.2.1" / "river view.png").write_bytes(png_bytes)
            (img_dir / ".hidden.png").write_bytes(png_bytes)
            (img_dir / "notes.txt").write_text("design notes\n", encoding="utf-8", newline="\n")

            cfg = server.MonitorConfig([repo], [])
            prev_cfg = server.WorkflowHandler.config
            server.WorkflowHandler.config = cfg
            httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            t.start()
            prev_env = server.os.environ.get("WORKFLOW_FILES_DIR")
            server.os.environ["WORKFLOW_FILES_DIR"] = str(img_dir)
            try:
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(f"{base}/api/files", timeout=5) as resp:
                    listing = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(listing["count"], 3)
                rels = {i["rel_path"] for i in listing["files"]}
                self.assertEqual(rels, {"hero.png", "v0.2.1/river view.png", "notes.txt"})

                # Direct image GET with URL-encoded space works
                sub_item = next(i for i in listing["files"] if i["rel_path"] == "v0.2.1/river view.png")
                with urllib.request.urlopen(f"{base}{sub_item['url']}", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Content-Type"), "image/png")
                    self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                    self.assertEqual(resp.read(), png_bytes)

                # Direct non-image file GET works too
                with urllib.request.urlopen(f"{base}/files/notes.txt", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("text/plain", resp.headers.get("Content-Type") or "")
                    self.assertEqual(resp.read().decode("utf-8"), "design notes\n")

                # Traversal and hidden dotfiles return 404
                for bad_path in ("/files/.hidden.png", "/files/..%2Fnotes.txt", "/images/.hidden.png"):
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(f"{base}{bad_path}", timeout=3)
                    self.assertEqual(ctx.exception.code, 404)

                # Delete requires CSRF
                bad_del = urllib.request.Request(
                    f"{base}/api/files/delete",
                    data=json.dumps({"rel_path": "hero.png"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Origin": base},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_403:
                    urllib.request.urlopen(bad_del, timeout=3)
                self.assertEqual(ctx_403.exception.code, 403)

                # Delete with valid CSRF succeeds and removes file
                ok_del = urllib.request.Request(
                    f"{base}/api/files/delete",
                    data=json.dumps({"rel_path": "hero.png"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Origin": base, "X-CSRF-Token": server.CSRF_TOKEN},
                    method="POST",
                )
                with urllib.request.urlopen(ok_del, timeout=5) as resp:
                    del_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(del_data["ok"])
                self.assertEqual(del_data["count"], 2)
                self.assertFalse((img_dir / "hero.png").exists())

                # Upload requires CSRF
                bad_up = urllib.request.Request(
                    f"{base}/api/files/upload?name=unauth.txt",
                    data=b"blocked",
                    headers={"Content-Type": "application/octet-stream", "Origin": base},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_up_403:
                    urllib.request.urlopen(bad_up, timeout=3)
                self.assertEqual(ctx_up_403.exception.code, 403)

                # Raw binary upload succeeds and is immediately downloadable
                up_req = urllib.request.Request(
                    f"{base}/api/files/upload?name=diagram.png",
                    data=png_bytes,
                    headers={
                        "Content-Type": "image/png",
                        "Origin": base,
                        "X-CSRF-Token": server.CSRF_TOKEN,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(up_req, timeout=5) as resp:
                    up_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(up_data["ok"])
                self.assertEqual(up_data["uploaded"]["rel_path"], "diagram.png")
                self.assertEqual(up_data["count"], 3)
                with urllib.request.urlopen(f"{base}/files/diagram.png", timeout=5) as resp:
                    self.assertEqual(resp.read(), png_bytes)

                # Duplicate upload auto-deduplicates instead of clobbering
                dup_req = urllib.request.Request(
                    f"{base}/api/files/upload?name=diagram.png",
                    data=b"second-copy",
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Origin": base,
                        "X-CSRF-Token": server.CSRF_TOKEN,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(dup_req, timeout=5) as resp:
                    dup_data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(dup_data["uploaded"]["rel_path"], "diagram-1.png")
                self.assertEqual((img_dir / "diagram.png").read_bytes(), png_bytes)
                self.assertEqual((img_dir / "diagram-1.png").read_bytes(), b"second-copy")

                # Subfolder upload and JSON base64 upload work
                sub_up_req = urllib.request.Request(
                    f"{base}/api/files/upload?name=brief.txt&folder=refs%2Fv1",
                    data=b"hello subfolder",
                    headers={
                        "Content-Type": "text/plain",
                        "Origin": base,
                        "X-CSRF-Token": server.CSRF_TOKEN,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(sub_up_req, timeout=5) as resp:
                    sub_up_data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(sub_up_data["uploaded"]["rel_path"], "refs/v1/brief.txt")
                self.assertEqual((img_dir / "refs" / "v1" / "brief.txt").read_bytes(), b"hello subfolder")

                json_up_req = urllib.request.Request(
                    f"{base}/api/files/upload",
                    data=json.dumps({
                        "name": "encoded.txt",
                        "folder": "json-dir",
                        "content_base64": server.base64.b64encode(b"b64 payload").decode("ascii"),
                    }).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Origin": base,
                        "X-CSRF-Token": server.CSRF_TOKEN,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(json_up_req, timeout=5) as resp:
                    json_up_data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(json_up_data["uploaded"]["rel_path"], "json-dir/encoded.txt")
                self.assertEqual((img_dir / "json-dir" / "encoded.txt").read_bytes(), b"b64 payload")

                # Path traversal and hidden dotfiles are rejected with 400
                for bad_qs in (
                    "name=.secret",
                    "name=..%2Fevil.txt",
                    "name=ok.txt&folder=..%2Fescape",
                    "name=ok.txt&folder=.hidden",
                ):
                    bad_req = urllib.request.Request(
                        f"{base}/api/files/upload?{bad_qs}",
                        data=b"nope",
                        headers={
                            "Content-Type": "application/octet-stream",
                            "Origin": base,
                            "X-CSRF-Token": server.CSRF_TOKEN,
                        },
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx_400:
                        urllib.request.urlopen(bad_req, timeout=3)
                    self.assertEqual(ctx_400.exception.code, 400)
            finally:
                if prev_env is None:
                    server.os.environ.pop("WORKFLOW_FILES_DIR", None)
                else:
                    server.os.environ["WORKFLOW_FILES_DIR"] = prev_env
                httpd.shutdown()
                httpd.server_close()
                server.WorkflowHandler.config = prev_cfg

    def test_csrf_persists_stop_cleans_workers_and_stale_watchdog_status_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tok_file = Path(td) / "csrf.token"
            with mock.patch.dict(server.os.environ, {"WORKFLOW_CSRF_TOKEN_FILE": str(tok_file)}):
                tok1 = server._load_or_create_csrf_token()
                tok2 = server._load_or_create_csrf_token()
            self.assertEqual(tok1, tok2)
            self.assertTrue(tok_file.is_file())

            repo = Path(td) / "stop-repo"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver = orch / "v0.9.3"
            active = orch / "active"
            (repo / "tools" / "orchestrator").mkdir(parents=True)
            # Stub pipeline.py that doesn't touch active/ARCH-001.json (simulating older branch checkout)
            (repo / "tools" / "orchestrator" / "pipeline.py").write_text(
                'import json; print(json.dumps({"stopped": True}))\n', encoding="utf-8"
            )
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "v0.9.3.md").write_text("# Spec\n", encoding="utf-8")
            (repo / "docs" / "specs" / "v0.9.3-technical-spec.md").write_text(
                "# Tech\n\n## Implementation Tickets\n"
                "| Ticket ID | Title | Owner | Owns | Shared edits | Depends On | Verification |\n"
                "| --- | --- | --- | --- | --- | --- | --- |\n"
                "| ARCH-001 | Core | Implementer | `a.py` | — | — | `pytest` |\n",
                encoding="utf-8",
            )
            ver.mkdir(parents=True)
            active.mkdir(parents=True)
            (repo / ".git").mkdir(exist_ok=True)

            (active / "ARCH-001.json").write_text(
                json.dumps({"ticket_id": "ARCH-001", "pid": 999991, "pgid": 999991, "run_id": "arch1-run"}),
                encoding="utf-8",
            )
            with mock.patch.object(server, "_terminate_pgid_or_pid") as mock_term:
                code, resp = server.stop_pipeline_run(repo, "v0.9.3", orch_dir=orch)
            self.assertEqual(code, 200)
            self.assertTrue(resp["stopped"])
            self.assertIn("ARCH-001", resp.get("stopped_workers", []))
            mock_term.assert_called_once_with(999991, 999991)
            self.assertFalse((active / "ARCH-001.json").exists())
            self.assertTrue((active / "ARCH-001.exit.json").is_file())

            # Stale watchdog status.json with dead PID must NOT make ARCH-001 or ORCHESTRATOR look running
            (orch / "status.json").write_text(
                json.dumps(
                    {
                        "version": "5.1.0",
                        "state": "RUNNING",
                        "watchdog_pid": server.os.getpid(),
                        "updated_utc": server.datetime.datetime.now(server.datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "tickets": {
                            "ORCHESTRATOR": {"pid": 999990, "elapsed_sec": 30},
                            "ARCH-001": {"pid": 999991, "elapsed_sec": 20},
                        },
                    }
                ),
                encoding="utf-8",
            )
            server._CACHE.clear()
            st = server.collect_state(repo, orch, "v0.9.3")
            by_id = {n["id"]: n for n in st["nodes"]}
            self.assertNotEqual(by_id["ORCHESTRATOR"]["status"], "running")
            self.assertNotEqual(by_id["ARCH-001"]["status"], "running")

    def test_stage_reset_reverts_stage_and_ticket_to_pre_run_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "reset-repo"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver = orch / "v0.9.4"
            active = orch / "active"
            (repo / "tools" / "orchestrator").mkdir(parents=True)
            (repo / "tools" / "orchestrator" / "pipeline.py").write_text("# stub without stage-reset\n", encoding="utf-8")
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "v0.9.4.md").write_text("# Spec\n", encoding="utf-8")
            (repo / "docs" / "specs" / "v0.9.4-technical-spec.md").write_text(
                "# Tech\n\n## Implementation Tickets\n"
                "| Ticket ID | Title | Owner | Owns | Shared edits | Depends On | Verification |\n"
                "| --- | --- | --- | --- | --- | --- | --- |\n"
                "| ARCH-001 | Core | Implementer | `a.py` | — | — | `pytest` |\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

            wt_arch = root / "twom-ARCH-001"
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "v0.9.4-impl-ARCH-001", str(wt_arch)], check=True)

            (ver / "prompts").mkdir(parents=True)
            (ver / "briefs").mkdir(parents=True)
            active.mkdir(parents=True)
            (ver / "ARCH-001-20261213-180000.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\nTicket ID: ARCH-001\n===================================\n=== ORCHESTRATOR CHILD EXIT code=1 utc=2026-12-13T18:01:00Z ===\n",
                encoding="utf-8",
            )
            (ver / "prompts" / "ARCH-001-1.prompt.txt").write_text("prompt", encoding="utf-8")
            (ver / "briefs" / "ARCH-001.md").write_text("brief", encoding="utf-8")
            (active / "ARCH-001.exit.json").write_text('{"exit_code": 1}', encoding="utf-8")

            (ver / "ORCHESTRATOR-20261213-180000.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\nTicket ID: ORCHESTRATOR\n===================================\n=== ORCHESTRATOR CHILD EXIT code=1 utc=2026-12-13T18:01:00Z ===\n",
                encoding="utf-8",
            )
            (active / "ORCHESTRATOR.exit.json").write_text('{"exit_code": 1}', encoding="utf-8")
            (ver / "pipeline-state.json").write_text(
                json.dumps(
                    {
                        "version": "v0.9.4",
                        "status": "failed",
                        "error": "orch failed",
                        "stages": {
                            "PRODUCT-MANAGER": {"status": "completed"},
                            "SOFTWARE-ARCHITECT": {"status": "completed"},
                            "ORCHESTRATOR": {"status": "failed", "exit_code": 1, "log_file": "x"},
                        },
                    }
                ),
                encoding="utf-8",
            )

            # Reset ARCH-001 -> removes log, prompt, brief, exit marker, worktree, and branch
            code1, resp1 = server.run_stage_action(repo, orch, "v0.9.4", "ARCH-001", "reset")
            self.assertEqual(code1, 200)
            self.assertTrue(resp1["reset"])
            self.assertFalse(wt_arch.exists())
            self.assertFalse((ver / "ARCH-001-20261213-180000.log").exists())
            self.assertFalse((active / "ARCH-001.exit.json").exists())

            # Reset ORCHESTRATOR -> reverts ORCHESTRATOR to ready/pending while preserving PM & SA completed
            code2, resp2 = server.run_stage_action(repo, orch, "v0.9.4", "ORCHESTRATOR", "reset")
            self.assertEqual(code2, 200)
            self.assertTrue(resp2["reset"])
            self.assertFalse((ver / "ORCHESTRATOR-20261213-180000.log").exists())
            pstate = json.loads((ver / "pipeline-state.json").read_text(encoding="utf-8"))
            self.assertEqual(pstate["stages"]["PRODUCT-MANAGER"]["status"], "completed")
            self.assertEqual(pstate["stages"]["SOFTWARE-ARCHITECT"]["status"], "completed")
            self.assertEqual(pstate["stages"]["ORCHESTRATOR"]["status"], "pending")

            server._CACHE.clear()
            st = server.collect_state(repo, orch, "v0.9.4")
            by_id = {n["id"]: n for n in st["nodes"]}
            self.assertEqual(by_id["ARCH-001"]["status"], "ready")
            self.assertEqual(by_id["ARCH-001"]["runs"], [])
            self.assertEqual(by_id["ORCHESTRATOR"]["status"], "ready")
            self.assertEqual(by_id["ORCHESTRATOR"]["runs"], [])
            self.assertEqual([r["ticket_id"] for r in st["reset_history"]], ["ARCH-001", "ORCHESTRATOR"])
            self.assertEqual(st["reset_history"][0]["rel_path"], "v0.9.4/ARCH-001-20261213-180000.log")
            self.assertEqual(len([e for e in st["timeline"] if e["type"] == "reset"]), 2)

    def test_parse_tech_spec_numeric_execution_plan_groups(self) -> None:
        spec_text = """
## Implementation Tickets

| ID | Title | Owner | Scope | Depends On |
|---|---|---|---|---|
| ARCH-001 | Core ABI | Implementer | Base types | None |
| ARCH-002 | Playtest | Implementer | Tests | ARCH-001 |
| ARCH-003 | Art Kit | Technical Artist | Meshes | ARCH-001 |
| ARCH-004 | Assembly | Implementer | Merge | ARCH-002, ARCH-003 |

### Execution Plan

| Group | Tickets | Parallel | Notes |
|---|---|---|---|
| 1 | ARCH-001 | No | Foundation |
| 2 | ARCH-002, ARCH-003 | Yes | Parallel track |
| 3 | ARCH-004 | No | Final join |
"""
        tickets, groups = server.parse_tech_spec(spec_text)
        self.assertEqual(len(tickets), 4)
        self.assertEqual(len(groups), 3)
        self.assertEqual([g["name"] for g in groups], ["Group 1", "Group 2", "Group 3"])
        self.assertEqual(groups[0]["tickets"], ["ARCH-001"])
        self.assertFalse(groups[0]["parallel"])
        self.assertEqual(groups[1]["tickets"], ["ARCH-002", "ARCH-003"])
        self.assertTrue(groups[1]["parallel"])
        self.assertEqual(groups[2]["tickets"], ["ARCH-004"])

    def test_topological_wave_fallback_for_ungrouped_tickets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "demo-repo"
            orch = repo / ".orchestrator"
            (orch / "v0.3.0").mkdir(parents=True)
            spec_dir = repo / "docs" / "specs"
            spec_dir.mkdir(parents=True)
            # No ### Execution Plan section at all — should still layer into Wave 1/2/3 by depends_on
            (spec_dir / "v0.3.0-technical-spec.md").write_text(
                "\n".join(
                    [
                        "## Implementation Tickets",
                        "| ID | Title | Owner | Scope | Depends On |",
                        "|---|---|---|---|---|",
                        "| TASK-001 | Root | Implementer | Base | None |",
                        "| TASK-002 | Branch A | Implementer | A | TASK-001 |",
                        "| TASK-003 | Branch B | Designer | B | TASK-001 |",
                        "| TASK-004 | Join | Implementer | Join | TASK-002, TASK-003 |",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            server._CACHE.clear()
            st = server.collect_state(repo, orch, "v0.3.0")
            by_id = {n["id"]: n for n in st["nodes"]}
            self.assertLess(by_id["TASK-001"]["group_index"], by_id["TASK-002"]["group_index"])
            self.assertEqual(by_id["TASK-002"]["group_index"], by_id["TASK-003"]["group_index"])
            self.assertLess(by_id["TASK-002"]["group_index"], by_id["TASK-004"]["group_index"])
            self.assertTrue(by_id["TASK-002"]["parallel"])
            self.assertFalse(by_id["TASK-001"]["parallel"])

    def test_fresh_startup_clears_stale_run_overrides_and_preserves_live_stage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "startup-repo"
            orch = repo / ".orchestrator"
            idle_dir = orch / "v0.4.0"
            live_dir = orch / "v0.4.1"
            active_dir = orch / "active"
            idle_dir.mkdir(parents=True)
            live_dir.mkdir(parents=True)
            active_dir.mkdir(parents=True)

            stale_payload = {
                "version": "v0.4.0",
                "roles": {
                    "software-architect": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "low"},
                    "implementer": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "high"},
                },
                "sources": {"software-architect": "custom", "implementer": "custom"},
            }
            (idle_dir / "run-overrides.json").write_text(json.dumps(stale_payload), encoding="utf-8")
            (idle_dir / "ui-overrides.json").write_text(json.dumps({"roles": stale_payload["roles"]}), encoding="utf-8")

            live_payload = {
                "version": "v0.4.1",
                "roles": {
                    "software-architect": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "low"},
                    "implementer": {"provider": "antigravity", "model": "gemini-4-hydrogen", "thinking": "xhigh"},
                },
                "sources": {"software-architect": "custom", "implementer": "custom"},
            }
            (live_dir / "run-overrides.json").write_text(json.dumps(live_payload), encoding="utf-8")
            (active_dir / "ARCH-001.json").write_text(
                json.dumps({"ticket_id": "ARCH-001", "version": "v0.4.1", "role": "implementer", "pid": os.getpid()}),
                encoding="utf-8",
            )

            cleaned = server.clear_stale_run_overrides_on_startup(
                [{"id": "startup-repo", "path": str(repo), "orch_dir": str(orch), "local_cloned": True}]
            )
            self.assertIn("startup-repo/v0.4.0", cleaned)
            self.assertIn("startup-repo/v0.4.1", cleaned)
            self.assertFalse((idle_dir / "run-overrides.json").exists())
            self.assertFalse((idle_dir / "ui-overrides.json").exists())

            rem = json.loads((live_dir / "run-overrides.json").read_text(encoding="utf-8"))
            self.assertEqual(list(rem["roles"].keys()), ["implementer"])
            self.assertNotIn("software-architect", rem["roles"])

    def test_stage_reset_clears_stage_and_nested_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "reset-ov-repo"
            orch = repo / ".orchestrator"
            ver = orch / "v0.5.0"
            ver.mkdir(parents=True)
            spec_dir = repo / "docs" / "specs"
            spec_dir.mkdir(parents=True)
            (spec_dir / "v0.5.0-technical-spec.md").write_text(
                "\n".join(
                    [
                        "## Implementation Tickets",
                        "| ID | Title | Owner | Scope | Depends On |",
                        "|---|---|---|---|---|",
                        "| ARCH-001 | Core | Implementer | Base | None |",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            pipe = repo / "tools" / "orchestrator" / "pipeline.py"
            pipe.parent.mkdir(parents=True)
            pipe.write_text("#!/usr/bin/env python3\nimport json\nprint(json.dumps({'reset': True}))\n", encoding="utf-8")

            server.save_run_overrides(
                orch,
                "v0.5.0",
                {
                    "software-architect": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "low"},
                    "architect-cold-review": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "medium"},
                    "implementer": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "xhigh"},
                    "orchestrator": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "low"},
                },
            )
            (ver / "ui-overrides.json").write_text(
                json.dumps(
                    {
                        "roles": {
                            "software-architect": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "low"},
                            "architect-cold-review": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "medium"},
                            "implementer": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "xhigh"},
                            "orchestrator": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "low"},
                        }
                    }
                ),
                encoding="utf-8",
            )

            # Reset SOFTWARE-ARCHITECT -> clears both software-architect and nested architect-cold-review overrides
            code1, resp1 = server.run_stage_action(repo, orch, "v0.5.0", "SOFTWARE-ARCHITECT", "reset")
            self.assertEqual(code1, 200)
            self.assertEqual(resp1["cleared_overrides"], ["architect-cold-review", "software-architect"])
            ov = json.loads((ver / "run-overrides.json").read_text(encoding="utf-8"))
            self.assertNotIn("software-architect", ov["roles"])
            self.assertNotIn("architect-cold-review", ov["roles"])
            self.assertIn("implementer", ov["roles"])
            self.assertIn("orchestrator", ov["roles"])

            # Reset ARCH-001 (without passing role explicitly -> resolves Implementer from spec)
            code2, resp2 = server.run_stage_action(repo, orch, "v0.5.0", "ARCH-001", "reset")
            self.assertEqual(code2, 200)
            self.assertEqual(resp2["cleared_overrides"], ["implementer"])

            # Reset ORCHESTRATOR -> clears last override and removes run-overrides.json & ui-overrides.json cleanly
            code3, resp3 = server.run_stage_action(repo, orch, "v0.5.0", "ORCHESTRATOR", "reset")
            self.assertEqual(code3, 200)
            self.assertEqual(resp3["cleared_overrides"], ["orchestrator"])
            self.assertFalse((ver / "run-overrides.json").exists())
            self.assertFalse((ver / "ui-overrides.json").exists())

            server._CACHE.clear()
            st = server.collect_state(repo, orch, "v0.5.0")
            self.assertEqual(st["run_overrides"], {})
            by_id = {n["id"]: n for n in st["nodes"]}
            self.assertEqual(by_id["SOFTWARE-ARCHITECT"]["model_source"], "default")
            self.assertEqual(by_id["SOFTWARE-ARCHITECT"]["cold_review_stage"]["model_source"], "default")

    def test_default_source_entries_and_default_start_do_not_shadow_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "def-adhere-repo"
            orch = repo / ".orchestrator"
            ver = orch / "v0.6.0"
            ver.mkdir(parents=True)
            pipe = repo / "tools" / "orchestrator" / "pipeline.py"
            pipe.parent.mkdir(parents=True)
            pipe.write_text("#!/usr/bin/env python3\nimport sys\nprint('ok')\n", encoding="utf-8")

            # Write a "default"-sourced snapshot with an outdated model -> collect_state must ignore it
            (ver / "run-overrides.json").write_text(
                json.dumps(
                    {
                        "version": "v0.6.0",
                        "roles": {"orchestrator": {"provider": "openai-codex", "model": "stale-old-model", "thinking": "low"}},
                        "sources": {"orchestrator": "default"},
                    }
                ),
                encoding="utf-8",
            )
            defaults = server.get_role_defaults(repo)
            server._CACHE.clear()
            st = server.collect_state(repo, orch, "v0.6.0")
            self.assertEqual(st["run_overrides"], {})
            by_id = {n["id"]: n for n in st["nodes"]}
            self.assertEqual(by_id["ORCHESTRATOR"]["model"], defaults["orchestrator"]["model"])
            self.assertEqual(by_id["ORCHESTRATOR"]["model_source"], "default")

            # Starting a stage with its exact Default values must not create a custom override
            (ver / "run-overrides.json").unlink(missing_ok=True)
            def_orch = defaults["orchestrator"]
            try:
                code, _ = server.run_stage_action(
                    repo,
                    orch,
                    "v0.6.0",
                    "ORCHESTRATOR",
                    "start",
                    role="orchestrator",
                    provider=def_orch["provider"],
                    model=def_orch["model"],
                    thinking=def_orch["thinking"],
                )
                self.assertEqual(code, 200)
                self.assertFalse((ver / "run-overrides.json").exists())
            finally:
                server._terminate_launched_procs(orch, version="v0.6.0")

    def test_post_execution_stage_auto_start_toggles_and_handoffs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "post-auto-repo"
            orch = repo / ".orchestrator"
            ver = orch / "v0.7.0"
            ver.mkdir(parents=True)
            (repo / "tools" / "orchestrator").mkdir(parents=True)
            (repo / "tools" / "orchestrator" / "pipeline.py").write_text("# stub\n", encoding="utf-8")
            (repo / "quality-gates").mkdir(parents=True)
            (repo / "quality-gates" / "run_gates.py").write_text("# stub\n", encoding="utf-8")
            (repo / "agents").mkdir(parents=True)
            (repo / "agents" / "designer.md").write_text("# designer\n", encoding="utf-8")
            (repo / "agents" / "art-reviewer.md").write_text("# art reviewer\n", encoding="utf-8")
            (repo / "agents" / "code-reviewer.md").write_text("# code reviewer\n", encoding="utf-8")
            spec_dir = repo / "docs" / "specs"
            spec_dir.mkdir(parents=True)
            (spec_dir / "v0.7.0-technical-spec.md").write_text(
                "\n".join(
                    [
                        "## Implementation Tickets",
                        "| ID | Title | Owner | Scope | Depends On |",
                        "|---|---|---|---|---|",
                        "| ARCH-001 | Core | Implementer | Base | None |",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            _init_git_repo(repo)
            _git(repo, "checkout", "-qb", "v0.7.0-impl")
            sha = _merge_ticket(repo, ver, "ARCH-001", "20261213-120000", "core")

            auto_file = Path(td) / "auto-start.json"
            cfg = server.MonitorConfig([repo], [])
            prev_env = server.os.environ.get("WORKFLOW_AUTO_START_FILE")
            server.os.environ["WORKFLOW_AUTO_START_FILE"] = str(auto_file)
            post_stages = ("STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART", "CODE-REVIEW", "RELEASE-LOCK")
            try:
                for sid in server.PRIMARY_AUTO_START_STAGES:
                    server.set_stage_auto_start(cfg, sid, False)

                launched: list[dict[str, object]] = []

                def fake_stage_action(**kwargs: object) -> tuple[int, dict[str, object]]:
                    launched.append(dict(kwargs))
                    return 200, {"ok": True, "pid": 7171}

                # Enable Stage 1: Gates & Visual Review auto-start toggles -> auto-launches ready Stage 1 stages
                with mock.patch.object(server, "run_stage_action", side_effect=fake_stage_action):
                    for sid in ("STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART"):
                        code, snap = server.set_stage_auto_start(cfg, sid, True)
                        self.assertEqual(code, 200)
                        self.assertTrue(snap["stages"][sid])

                self.assertEqual(
                    [x["stage_id"] for x in launched],
                    ["STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART"],
                )

                # Enable CODE-REVIEW and RELEASE-LOCK while still pending -> persisted but NOT launched yet
                with mock.patch.object(server, "run_stage_action", side_effect=fake_stage_action):
                    for sid in ("CODE-REVIEW", "RELEASE-LOCK"):
                        code, snap = server.set_stage_auto_start(cfg, sid, True)
                        self.assertEqual(code, 200)
                        self.assertTrue(snap["stages"][sid])
                self.assertEqual(len(launched), 3)

                # Verify persistence across fresh reload
                reloaded = server._load_persisted_auto_start_stages()
                for sid in post_stages:
                    self.assertTrue(reloaded[sid], f"Expected {sid} to persist in auto-start.json")

                # Complete Stage 1 stages -> CODE-REVIEW becomes ready and auto-launches
                for tid in ("QUALITY-GATES-v0.7.0", "DESIGN-REVIEW-v0.7.0", "ART-REVIEW-v0.7.0"):
                    _write_run(ver, tid, "20261213-121000", sha, "Overall: PASS")
                server._CACHE.clear()
                with mock.patch.object(server, "run_stage_action", side_effect=fake_stage_action):
                    server.check_and_auto_start_handoffs(cfg)
                self.assertEqual([x["stage_id"] for x in launched], ["STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART", "CODE-REVIEW"])

                # Complete CODE-REVIEW -> RELEASE-LOCK becomes ready and auto-launches
                _write_run(ver, "CODE-REVIEW-v0.7.0", "20261213-122000", sha, "Verdict: APPROVED")
                server._CACHE.clear()
                with mock.patch.object(server, "run_stage_action", side_effect=fake_stage_action):
                    server.check_and_auto_start_handoffs(cfg)
                self.assertEqual(
                    [x["stage_id"] for x in launched],
                    ["STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART", "CODE-REVIEW", "RELEASE-LOCK"],
                )

                for sid in server.PRIMARY_AUTO_START_STAGES:
                    server.set_stage_auto_start(cfg, sid, False)
            finally:
                if prev_env is None:
                    server.os.environ.pop("WORKFLOW_AUTO_START_FILE", None)
                else:
                    server.os.environ["WORKFLOW_AUTO_START_FILE"] = prev_env

    def test_e2e_full_execution_pipeline_lifecycle_over_http(self) -> None:
        """Full E2E test over real HTTP + real git repo + subprocess pipeline runner from PM -> Release Gate."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "e2e-proj"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver = orch / "v0.10.0"
            active_dir = orch / "active"
            ver.mkdir(parents=True)
            active_dir.mkdir(parents=True)
            (repo / "tools" / "orchestrator").mkdir(parents=True)
            (repo / "quality-gates").mkdir(parents=True)
            (repo / "quality-gates" / "run_gates.py").write_text("# gates\n", encoding="utf-8")
            (repo / "agents").mkdir(parents=True)
            for ag in ("designer.md", "art-reviewer.md", "code-reviewer.md"):
                (repo / "agents" / ag).write_text(f"# {ag}\n", encoding="utf-8")
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "v0.10.0.md").write_text("# Product Spec v0.10.0\n", encoding="utf-8")
            (repo / "docs" / "specs" / "v0.10.0-technical-spec.md").write_text(
                "\n".join(
                    [
                        "# v0.10.0 Technical Spec",
                        "",
                        "## Implementation Tickets",
                        "| ID | Title | Owner | Scope | Depends On | ACs | Checks |",
                        "|---|---|---|---|---|---|---|",
                        "| ARCH-001 | Core Engine | Implementer | Build core | None | AC-01 | T-CORE-01 |",
                        "| ARCH-002A | Followup Polish | Technical Artist | Polish shaders | ARCH-001 | AC-02 | LINT-ART-01 |",
                        "",
                        "### Execution Plan",
                        "| Group | Tickets | Parallel | Notes |",
                        "|---|---|---|---|",
                        "| 1 | ARCH-001 | No | Base |",
                        "| 2 | ARCH-002A | No | Dependent suffixed ticket |",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            # Initialize a real Git repo with main, v0.10.0-impl, and a merged ticket branch v0.10.0-impl-ARCH-001
            def git(*args: str) -> str:
                res = subprocess.run(
                    ["git", "-C", str(repo), *args],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    check=True,
                )
                return res.stdout.strip()

            git("init", "-q", "-b", "main")
            git("config", "user.email", "e2e@example.com")
            git("config", "user.name", "E2E Runner")
            git("add", ".")
            git("commit", "-q", "-m", "initial commit")
            base_sha = git("rev-parse", "HEAD")
            git("checkout", "-q", "-b", "v0.10.0-impl")
            # Simulate ARCH-001 branch with a real commit that gets merged back into v0.10.0-impl
            git("checkout", "-q", "-b", "v0.10.0-impl-ARCH-001")
            (repo / "arch001.txt").write_text("implemented\n", encoding="utf-8")
            git("add", "arch001.txt")
            git("commit", "-q", "-m", "ARCH-001: core implementation")
            git("checkout", "-q", "v0.10.0-impl")
            git("merge", "-q", "--no-ff", "v0.10.0-impl-ARCH-001", "-m", "Merge ARCH-001")

            # Realistic stub pipeline.py that simulates long-running STAGE1-GATES (no active/*.json!) & quick stages
            invocations_file = root / "invocations.jsonl"
            stage1_hold_flag = root / "hold-stage1.flag"
            pipeline_py = repo / "tools" / "orchestrator" / "pipeline.py"
            pipeline_py.write_text(
                "import json, os, sys, time\n"
                "from pathlib import Path\n"
                f"INV = Path({str(invocations_file)!r})\n"
                f"HOLD = Path({str(stage1_hold_flag)!r})\n"
                "argv = sys.argv[1:]\n"
                "cmd = argv[0] if argv else ''\n"
                "def opt(name, default=''):\n"
                "    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else default\n"
                "repo = Path(opt('--repo-root', os.getcwd()))\n"
                "ver = opt('--version', 'v0.10.0')\n"
                "stage = opt('--stage', '')\n"
                "ver_dir = repo / 'Saved' / 'Logs' / 'orchestrator' / ver\n"
                "ver_dir.mkdir(parents=True, exist_ok=True)\n"
                "with INV.open('a', encoding='utf-8') as fh:\n"
                "    fh.write(json.dumps({'cmd': cmd, 'stage': stage, 'ver': ver, 'argv': argv}) + '\\n')\n"
                "if cmd == 'stage-stop':\n"
                "    print(json.dumps({'stopped': True, 'stage': stage, 'version': ver}))\n"
                "    sys.exit(0)\n"
                "if cmd == 'stage-reset':\n"
                "    print(json.dumps({'reset': True, 'stage': stage, 'version': ver}))\n"
                "    sys.exit(0)\n"
                "if cmd == 'stop':\n"
                "    print(json.dumps({'stopped': True, 'version': ver}))\n"
                "    sys.exit(0)\n"
                "if cmd == 'stage-start' and stage == 'STAGE1-GATES':\n"
                "    # Real pipeline.py writes STAGE1-GATES log WITHOUT creating active/STAGE1-GATES.json\n"
                "    lp = ver_dir / f'STAGE1-GATES-{int(time.time())}.log'\n"
                "    lp.write_text('=== ORCHESTRATOR CHILD DISPATCH ===\\nTicket ID: STAGE1-GATES\\nDispatch UTC: 2026-12-13T14:59:00Z\\n===================================\\nRunning gates...\\n', encoding='utf-8')\n"
                "    while HOLD.exists():\n"
                "        time.sleep(0.05)\n"
                "    with lp.open('a', encoding='utf-8') as fh:\n"
                "        fh.write('## Gate: Code Quality\\n**Decision:** **PASS**\\n=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-13T15:00:00Z ===\\n')\n"
                "    sys.exit(0)\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )

            # Both tickets must land before manual or automatic reviews.
            (ver / "ARCH-001-20261213-140000.log").write_text(
                f"=== ORCHESTRATOR CHILD DISPATCH ===\n"
                f"Ticket ID: ARCH-001\n"
                f"Run ID: arch001-run1\nDispatch UTC: 2026-12-13T14:00:00Z\n"
                f"Branch: v0.10.0-impl-ARCH-001\n"
                f"Base SHA: {base_sha}\n"
                f"===================================\n"
                f"=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-13T14:05:00Z ===\n",
                encoding="utf-8",
            )
            sha = _merge_ticket(repo, ver, "ARCH-002A", "20261213-141000", "arch002a-run1")

            auto_file = root / "auto-start.json"
            cfg = server.MonitorConfig([repo], [])
            prev_cfg = server.WorkflowHandler.config
            prev_auto_env = server.os.environ.get("WORKFLOW_AUTO_START_FILE")
            server.os.environ["WORKFLOW_AUTO_START_FILE"] = str(auto_file)
            server.WorkflowHandler.config = cfg
            httpd = server.MonitorHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"

            def get_json(path: str) -> tuple[int, dict[str, object]]:
                try:
                    with urllib.request.urlopen(f"{base}{path}", timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as err:
                    return err.code, json.loads(err.read().decode("utf-8"))

            def post_json(path: str, payload: dict[str, object]) -> tuple[int, dict[str, object]]:
                req = urllib.request.Request(
                    f"{base}{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-CSRF-Token": server.CSRF_TOKEN},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as err:
                    return err.code, json.loads(err.read().decode("utf-8"))

            try:
                for sid in server.PRIMARY_AUTO_START_STAGES:
                    server.set_stage_auto_start(cfg, sid, False)
                with server._CACHE_LOCK:
                    server._CACHE.clear()

                # 1. Verify merged ticket detection (ARCH-001 ahead_count=1 vs base_sha STILL reports merged!)
                #    and suffixed ticket ID parsing (ARCH-002A depends_on ARCH-001 -> Group 2)
                code, st = get_json("/api/state?project=e2e-proj&version=v0.10.0")
                self.assertEqual(code, 200)
                by_id = {n["id"]: n for n in st["nodes"]}
                self.assertEqual(by_id["ARCH-001"]["status"], "merged")
                self.assertEqual(by_id["ARCH-002A"]["status"], "merged")
                self.assertEqual(by_id["ARCH-002A"]["depends_on"], ["ARCH-001"])
                self.assertEqual(by_id["STAGE1-GATES"]["status"], "ready")
                self.assertEqual(by_id["REVIEW-DESIGN"]["status"], "ready")
                self.assertEqual(by_id["REVIEW-ART"]["status"], "ready")
                self.assertEqual(by_id["CODE-REVIEW"]["status"], "blocked")
                self.assertEqual(by_id["RELEASE-LOCK"]["status"], "blocked")

                # 2. Start long-running STAGE1-GATES (which writes log without active/*.json):
                #    must report status="running" (NOT "failed"!) and reject duplicate launch with 409!
                stage1_hold_flag.write_text("hold\n", encoding="utf-8")
                code, s1_start = post_json(
                    "/api/stage/action",
                    {"project": "e2e-proj", "version": "v0.10.0", "stage_id": "STAGE1-GATES", "action": "start", "role": "orchestrator"},
                )
                self.assertEqual(code, 200)
                self.assertTrue(s1_start["ok"])
                # Wait briefly for STAGE1-GATES stub to write its partial log without exit footer
                deadline = time.time() + 3.0
                while time.time() < deadline and not list(ver.glob("STAGE1-GATES-*.log")):
                    time.sleep(0.02)

                with server._CACHE_LOCK:
                    server._CACHE.clear()
                code, st_live = get_json("/api/state?project=e2e-proj&version=v0.10.0")
                self.assertEqual(code, 200)
                by_id_live = {n["id"]: n for n in st_live["nodes"]}
                self.assertEqual(by_id_live["STAGE1-GATES"]["status"], "running")

                # Duplicate start while STAGE1-GATES is live must return 409 Conflict
                dup_code, dup_resp = post_json(
                    "/api/stage/action",
                    {"project": "e2e-proj", "version": "v0.10.0", "stage_id": "STAGE1-GATES", "action": "start", "role": "orchestrator"},
                )
                self.assertEqual(dup_code, 409)
                self.assertTrue(dup_resp.get("already_running"))

                # Stop STAGE1-GATES cleanly -> terminates server-tracked process group
                stop_code, stop_resp = post_json(
                    "/api/stage/action",
                    {"project": "e2e-proj", "version": "v0.10.0", "stage_id": "STAGE1-GATES", "action": "stop"},
                )
                self.assertEqual(stop_code, 200)
                self.assertTrue(stop_resp.get("stopped"))
                stage1_hold_flag.unlink(missing_ok=True)
                # Wait for stopped process to exit
                deadline = time.time() + 3.0
                while time.time() < deadline and server._find_live_stage_pid(orch, "v0.10.0", "STAGE1-GATES", project_dir=repo) is not None:
                    time.sleep(0.02)
                self.assertIsNone(server._find_live_stage_pid(orch, "v0.10.0", "STAGE1-GATES", project_dir=repo))

                # 3. Complete Stage 1 (STAGE1-GATES + DESIGN-REVIEW + ART-REVIEW), enable CODE-REVIEW Auto-start,
                #    verify handoff fires AND subsequent GET /api/state returns valid JSON with full projects list!
                for tid in ("QUALITY-GATES-v0.10.0", "DESIGN-REVIEW-v0.10.0", "ART-REVIEW-v0.10.0"):
                    _write_run(ver, tid, "20261213-150100", sha, "Overall: PASS")
                with server._CACHE_LOCK:
                    server._CACHE.clear()

                auto_code, auto_resp = post_json("/api/automation", {"stage": "CODE-REVIEW", "enabled": True})
                self.assertEqual(auto_code, 200)
                self.assertTrue(auto_resp["stages"]["CODE-REVIEW"])
                self.assertEqual(auto_resp["last_event"]["stage"], "CODE-REVIEW")
                self.assertTrue(auto_resp["last_event"]["started"])

                # CRITICAL regression check: GET /api/state immediately after handoff MUST NOT crash or lose projects!
                code, st_after_handoff = get_json("/api/state?project=e2e-proj")
                self.assertEqual(code, 200)
                self.assertEqual(st_after_handoff["project"]["id"], "e2e-proj")
                self.assertIsInstance(st_after_handoff["projects"], list)
                self.assertGreaterEqual(len(st_after_handoff["projects"]), 1)

                # 4. Complete CODE-REVIEW & create RELEASE-LOCK-v0.10.0 log + git tag -> maps to RELEASE-LOCK (no remediation node!)
                _write_run(ver, "CODE-REVIEW-v0.10.0", "20261213-150500", sha, "Verdict: APPROVED")
                _write_run(ver, "RELEASE-LOCK-v0.10.0", "20261213-151000", sha, "Released")
                git("tag", "v0.10.0")
                with server._CACHE_LOCK:
                    server._CACHE.clear()
                code, st_final = get_json("/api/state?project=e2e-proj&version=v0.10.0")
                self.assertEqual(code, 200)
                final_ids = [n["id"] for n in st_final["nodes"]]
                self.assertNotIn("RELEASE-LOCK-v0.10.0", final_ids)
                by_id_final = {n["id"]: n for n in st_final["nodes"]}
                self.assertEqual(by_id_final["CODE-REVIEW"]["status"], "completed")
                self.assertEqual(by_id_final["RELEASE-LOCK"]["status"], "completed")
                self.assertEqual(len(by_id_final["RELEASE-LOCK"]["runs"]), 1)
                self.assertEqual(by_id_final["RELEASE-LOCK"]["stage_details"]["metrics"][0]["value"], "v0.10.0")

                # 5. HTTP input validation returns 400 cleanly instead of 500
                bad_tail_code, _ = get_json("/api/log?project=e2e-proj&file=v0.10.0/ARCH-001-20261213-140000.log&tail=notanint")
                self.assertEqual(bad_tail_code, 400)
                bad_pr_code, _ = post_json(
                    "/api/stage/action",
                    {"project": "e2e-proj", "version": "v0.10.0", "stage_id": "ARCH-001", "action": "start", "pr_number": "abc"},
                )
                self.assertEqual(bad_pr_code, 400)

                for sid in server.PRIMARY_AUTO_START_STAGES:
                    server.set_stage_auto_start(cfg, sid, False)
            finally:
                stage1_hold_flag.unlink(missing_ok=True)
                httpd.shutdown()
                httpd.server_close()
                server.WorkflowHandler.config = prev_cfg
                if prev_auto_env is None:
                    server.os.environ.pop("WORKFLOW_AUTO_START_FILE", None)
                else:
                    server.os.environ["WORKFLOW_AUTO_START_FILE"] = prev_auto_env

    def test_e2e_post_exec_duplicate_guard_stop_reset_and_version_isolation(self) -> None:
        """Verify multi-version isolation, mapped review stop/reset cleanup, re-run handoffs, and override filtering."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "iso-repo"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver1 = orch / "v0.1.0"
            ver2 = orch / "v0.2.0"
            active_dir = orch / "active"
            ver1.mkdir(parents=True)
            ver2.mkdir(parents=True)
            active_dir.mkdir(parents=True)
            (repo / "tools" / "orchestrator").mkdir(parents=True)
            (repo / "tools" / "orchestrator" / "pipeline.py").write_text(
                'import json; print(json.dumps({"stopped": True, "reset": True}))\n',
                encoding="utf-8",
            )
            (repo / "quality-gates").mkdir(parents=True)
            (repo / "quality-gates" / "run_gates.py").write_text("# gates\n", encoding="utf-8")
            (repo / "agents").mkdir(parents=True)
            (repo / "agents" / "designer.md").write_text("# designer\n", encoding="utf-8")
            (repo / "docs" / "specs").mkdir(parents=True)
            spec_body = (
                "## Implementation Tickets\n"
                "| ID | Title | Owner | Scope | Depends On |\n"
                "|---|---|---|---|---|\n"
                "| ARCH-001 | Core | Implementer | Base | None |\n"
            )
            (repo / "docs" / "specs" / "v0.1.0-technical-spec.md").write_text(spec_body, encoding="utf-8")
            (repo / "docs" / "specs" / "v0.2.0-technical-spec.md").write_text(spec_body, encoding="utf-8")

            subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "iso@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Iso"], check=True)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

            # Create a real worktree & branch matching pipeline.py's REVIEW-DESIGN naming: twom-DESIGN-REVIEW-v0.2.0
            rev_wt = root / "twom-DESIGN-REVIEW-v0.2.0"
            subprocess.run(
                ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "v0.2.0-impl-DESIGN-REVIEW-v0.2.0", str(rev_wt)],
                check=True,
            )

            # 1. Version isolation & dead-PID filtering in active/*.json
            (active_dir / "ARCH-001.json").write_text(
                json.dumps({"ticket_id": "ARCH-001", "branch": "v0.1.0-impl-ARCH-001", "pid": os.getpid()}),
                encoding="utf-8",
            )
            (active_dir / "DESIGN-REVIEW-v0.2.0.json").write_text(
                json.dumps({"ticket_id": "DESIGN-REVIEW-v0.2.0", "branch": "v0.2.0-impl-DESIGN-REVIEW-v0.2.0", "pid": os.getpid()}),
                encoding="utf-8",
            )
            (active_dir / "STALE-DEAD.json").write_text(
                json.dumps({"ticket_id": "STALE-DEAD", "branch": "v0.2.0-impl-STALE-DEAD", "pid": 999997}),
                encoding="utf-8",
            )

            projects = server.discover_projects([repo], [])
            with server._CACHE_LOCK:
                server._CACHE.clear()
            st_v2 = server.collect_state(repo, projects[0]["id"], projects, requested_version="v0.2.0")
            by_v2 = {n["id"]: n for n in st_v2["nodes"]}
            # ARCH-001 is live on v0.1.0, so it must NOT show as running on v0.2.0
            self.assertEqual(by_v2["ARCH-001"]["status"], "ready")
            # Mapped REVIEW-DESIGN active marker MUST show REVIEW-DESIGN running on v0.2.0
            self.assertEqual(by_v2["REVIEW-DESIGN"]["status"], "running")
            # Dead-PID stale active marker must NOT spawn a running node
            self.assertNotIn("STALE-DEAD", by_v2)

            # 2. Duplicate start on REVIEW-DESIGN must be rejected with 409 because DESIGN-REVIEW-v0.2.0.json is live!
            dup_code, dup_resp = server.run_stage_action(repo, orch, "v0.2.0", "REVIEW-DESIGN", "start", role="designer")
            self.assertEqual(dup_code, 409)
            self.assertEqual(dup_resp["pid"], os.getpid())

            # 3. stop_pipeline_run("v0.2.0") must terminate ONLY v0.2.0 workers and preserve v0.1.0's active worker!
            with mock.patch.object(server, "_terminate_pgid_or_pid", return_value=True):
                stop_code, stop_resp = server.stop_pipeline_run(repo, "v0.2.0", orch_dir=orch)
            self.assertEqual(stop_code, 200)
            self.assertTrue((active_dir / "ARCH-001.json").is_file(), "v0.1.0 worker must not be touched when stopping v0.2.0")
            self.assertFalse((active_dir / "DESIGN-REVIEW-v0.2.0.json").exists(), "v0.2.0 worker must be cleaned up")

            # 4. stage-reset on REVIEW-DESIGN must remove mapped worktree twom-DESIGN-REVIEW-v0.2.0 & its branch!
            res_code, res_resp = server.run_stage_action(repo, orch, "v0.2.0", "REVIEW-DESIGN", "reset", role="designer")
            self.assertEqual(res_code, 200)
            self.assertTrue(res_resp["reset"])
            self.assertFalse(rev_wt.exists(), "Mapped review worktree twom-DESIGN-REVIEW-v0.2.0 should be removed on reset")
            br_out = subprocess.run(
                ["git", "-C", str(repo), "branch", "--list", "v0.2.0-impl-DESIGN-REVIEW-v0.2.0"],
                stdout=subprocess.PIPE,
                text=True,
                check=True,
            ).stdout.strip()
            self.assertEqual(br_out, "")

            # 5. Upstream ticket reset + re-run (new run_id) must re-trigger downstream STAGE1-GATES Auto-start!
            (active_dir / "ARCH-001.json").unlink(missing_ok=True)
            _git(repo, "checkout", "-qb", "v0.2.0-impl")
            _merge_ticket(repo, ver2, "ARCH-001", "20261213-160000", "run-first")
            auto_file = root / "auto-start-iso.json"
            cfg = server.MonitorConfig([repo], [])
            prev_env = server.os.environ.get("WORKFLOW_AUTO_START_FILE")
            server.os.environ["WORKFLOW_AUTO_START_FILE"] = str(auto_file)
            launched_stages: list[tuple[str, str]] = []

            def fake_launch(**kwargs: object) -> tuple[int, dict[str, object]]:
                launched_stages.append((str(kwargs.get("version")), str(kwargs.get("stage_id"))))
                return 200, {"ok": True, "pid": 8282}

            try:
                for sid in server.PRIMARY_AUTO_START_STAGES:
                    server.set_stage_auto_start(cfg, sid, False)
                with server._CACHE_LOCK:
                    server._CACHE.clear()
                with mock.patch.object(server, "run_stage_action", side_effect=fake_launch):
                    server.set_stage_auto_start(cfg, "STAGE1-GATES", True)
                self.assertEqual(launched_stages, [("v0.2.0", "STAGE1-GATES")])

                # Now reset ARCH-001 and re-run it with a new Run ID -> STAGE1-GATES must auto-start again!
                (ver2 / "ARCH-001-20261213-160000.log").unlink()
                _merge_ticket(repo, ver2, "ARCH-001", "20261213-161000", "run-second")
                with server._CACHE_LOCK:
                    server._CACHE.clear()
                with mock.patch.object(server, "run_stage_action", side_effect=fake_launch):
                    server.check_and_auto_start_handoffs(cfg)
                self.assertEqual(launched_stages, [("v0.2.0", "STAGE1-GATES"), ("v0.2.0", "STAGE1-GATES")])

                # 6. GitHub-backed repo guard: closed/stale local ver1 (v0.1.0) must NEVER trigger using open v0.2.0!
                launched_stages.clear()
                fake_gh = {
                    "checked_utc": "2026-12-13T16:20:00Z",
                    "repo": "owner/iso-repo",
                    "prs": [],
                    "github_versions": ["v0.2.0"],
                    "version_meta": {"v0.2.0": {"state": "OPEN", "pr_number": 9, "branch": "v0.2.0-impl", "url": ""}},
                    "error": "",
                }
                with (
                    mock.patch.object(server, "_parse_github_slug", return_value="owner/iso-repo"),
                    mock.patch.object(server, "fetch_github_spec_prs", return_value=fake_gh),
                    mock.patch.object(server, "run_stage_action", side_effect=fake_launch),
                ):
                    with server._CACHE_LOCK:
                        server._CACHE.clear()
                    server.check_and_auto_start_handoffs(cfg)
                self.assertTrue(
                    all(v == "v0.2.0" for v, _ in launched_stages),
                    f"Closed local version v0.1.0 must never launch handoffs on GitHub-backed repo: {launched_stages}",
                )

                # 7. start_pipeline_run strips source="default" entries from run-overrides.json
                (ver2 / "run-overrides.json").write_text(
                    json.dumps(
                        {
                            "version": "v0.2.0",
                            "roles": {
                                "orchestrator": {"provider": "openai-codex", "model": "stale-default", "thinking": "low"},
                                "implementer": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "xhigh"},
                            },
                            "sources": {"orchestrator": "default", "implementer": "custom"},
                        }
                    ),
                    encoding="utf-8",
                )
                code_sp, _ = server.start_pipeline_run(repo, orch, "v0.2.0", "v0.2.0-spec", 9, "", {})
                self.assertEqual(code_sp, 200)
                ui_ov = json.loads((ver2 / "ui-overrides.json").read_text(encoding="utf-8"))
                self.assertNotIn("orchestrator", ui_ov["roles"])
                self.assertIn("implementer", ui_ov["roles"])

                for sid in server.PRIMARY_AUTO_START_STAGES:
                    server.set_stage_auto_start(cfg, sid, False)
            finally:
                if prev_env is None:
                    server.os.environ.pop("WORKFLOW_AUTO_START_FILE", None)
                else:
                    server.os.environ["WORKFLOW_AUTO_START_FILE"] = prev_env

    def test_e2e_review_regressions_token_matching_prerelease_and_stop_fallback(self) -> None:
        """Verify exact ps token matching, pre-release versions, cross-version reset safety, and stage-stop fallback."""
        # 1. Pre-release version extraction must preserve -rc1 and ignore leaf filenames
        self.assertEqual(server._extract_version_from_text("v0.2.0-rc1"), "v0.2.0-rc1")
        self.assertEqual(server._extract_version_from_text("v0.2.0-rc1-spec"), "v0.2.0-rc1")
        self.assertEqual(server._extract_version_from_text("v0.2.0-rc1-impl-ARCH-001"), "v0.2.0-rc1")
        self.assertEqual(server._extract_version_from_text("v0.2.0-impl-DESIGN-REVIEW-v0.2.0"), "v0.2.0")
        self.assertEqual(server._extract_version_from_text("/repo/Saved/Logs/orchestrator/v0.2.0-rc1/ARCH-001.log"), "v0.2.0-rc1")
        self.assertEqual(server._extract_version_from_text("/orch/v0.2.0-ARCH-001.log"), "v0.2.0")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "tok-repo"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver1 = orch / "v0.1.0"
            ver2 = orch / "v0.2.0"
            active_dir = orch / "active"
            ver1.mkdir(parents=True)
            ver2.mkdir(parents=True)
            active_dir.mkdir(parents=True)
            (repo / "tools" / "orchestrator").mkdir(parents=True)
            # Stub pipeline.py where stage-stop exits 1 (simulating old branch / error)
            (repo / "tools" / "orchestrator" / "pipeline.py").write_text(
                "import sys\n"
                "if len(sys.argv) > 1 and sys.argv[1] == 'stage-stop':\n"
                "    sys.stderr.write('unsupported subcommand\\n')\n"
                "    sys.exit(1)\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

            # 2. Exact token matching in _find_live_ps_stage_pid:
            #    ARCH-1 must NOT match ARCH-10; stage-stop must NOT match stage-start; completed PM must NOT match run
            fake_procs = [
                {
                    "pid": os.getpid(),
                    "_full_cmd": f"python3 {repo}/tools/orchestrator/pipeline.py stage-start --repo-root {repo} --version v0.2.0 --stage ARCH-10 --mode start",
                },
                {
                    "pid": os.getpid(),
                    "_full_cmd": f"python3 {repo}/tools/orchestrator/pipeline.py stage-stop --repo-root {repo} --version v0.2.0 --stage ARCH-2",
                },
                {
                    "pid": os.getpid(),
                    "_full_cmd": f"python3 {repo}/tools/orchestrator/pipeline.py run --repo-root {repo} --version v0.2.0 --branch v0.2.0-spec",
                },
            ]
            self.assertIsNone(server._find_live_ps_stage_pid(repo, "v0.2.0", "ARCH-1", live_procs=fake_procs))
            self.assertEqual(server._find_live_ps_stage_pid(repo, "v0.2.0", "ARCH-10", live_procs=fake_procs), os.getpid())
            self.assertIsNone(server._find_live_ps_stage_pid(repo, "v0.2.0", "ARCH-2", live_procs=fake_procs))
            self.assertIsNone(
                server._find_live_ps_stage_pid(
                    repo,
                    "v0.2.0",
                    "PRODUCT-MANAGER",
                    live_procs=fake_procs,
                    pipeline_state={"stages": {"PRODUCT-MANAGER": {"status": "completed"}}},
                )
            )
            self.assertEqual(
                server._find_live_ps_stage_pid(
                    repo,
                    "v0.2.0",
                    "PRODUCT-MANAGER",
                    live_procs=fake_procs,
                    pipeline_state={"stages": {"PRODUCT-MANAGER": {"status": "pending"}}},
                ),
                os.getpid(),
            )

            # 3. Resetting ARCH-001 on v0.2.0 MUST NOT delete v0.1.0's active/ARCH-001.json OR twom-ARCH-001 on v0.1.0!
            wt_v1 = root / "twom-ARCH-001"
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "v0.1.0-impl-ARCH-001", str(wt_v1)], check=True)
            (active_dir / "ARCH-001.json").write_text(
                json.dumps({"ticket_id": "ARCH-001", "branch": "v0.1.0-impl-ARCH-001", "pid": os.getpid()}),
                encoding="utf-8",
            )
            res_code, _ = server.run_stage_action(repo, orch, "v0.2.0", "ARCH-001", "reset")
            self.assertEqual(res_code, 200)
            self.assertTrue((active_dir / "ARCH-001.json").is_file(), "Reset on v0.2.0 must not delete v0.1.0 active marker")
            self.assertTrue(wt_v1.is_dir(), "Reset on v0.2.0 must not remove v0.1.0 worktree twom-ARCH-001")

            # 4. stage-stop safety net MUST still clean active workers and return 200 even when pipeline.py stage-stop exits 1
            (active_dir / "DESIGN-REVIEW-v0.2.0.json").write_text(
                json.dumps({"ticket_id": "DESIGN-REVIEW-v0.2.0", "branch": "v0.2.0-impl-DESIGN-REVIEW-v0.2.0", "pid": 999992}),
                encoding="utf-8",
            )
            with mock.patch.object(server, "_terminate_pgid_or_pid", return_value=True):
                st_code, st_resp = server.run_stage_action(repo, orch, "v0.2.0", "REVIEW-DESIGN", "stop")
            self.assertEqual(st_code, 200)
            self.assertTrue(st_resp.get("stopped"))
            self.assertFalse((active_dir / "DESIGN-REVIEW-v0.2.0.json").exists())

    def test_merged_status_safeguards_for_truncated_and_nonzero_exits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "safeguard-repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)

            docs_dir = repo / "docs" / "specs"
            docs_dir.mkdir(parents=True)
            (docs_dir / "v0.3.0-technical-spec.md").write_text(
                "\n".join(
                    [
                        "# v0.3.0 Technical Spec",
                        "## Implementation Tickets",
                        "| ID | Title | Owner | Scope | Depends On | ACs | Checks |",
                        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
                        "| ARCH-001 | Merged after truncation | Technical Artist | Owns: a.txt | None | AC-01 | LINT-01 |",
                        "| ARCH-002 | Zero commit failure | Technical Artist | Owns: b.txt | None | AC-02 | LINT-02 |",
                        "| ARCH-003 | Unmerged truncation | Technical Artist | Owns: c.txt | None | AC-03 | LINT-03 |",
                        "| ARCH-004 | WIP commit failure | Technical Artist | Owns: d.txt | None | AC-04 | LINT-04 |",
                        "| ARCH-005 | Failed rerun after earlier merge | Technical Artist | Owns: e.txt | None | AC-05 | LINT-05 |",
                        "| ARCH-006 | Downstream consumer | Implementer | Owns: f.txt | ARCH-001 | AC-06 | TEST-01 |",
                        "| ARCH-007 | Dirty worktree after merge | Technical Artist | Owns: g.txt | None | AC-07 | LINT-07 |",
                        "",
                        "### Execution Plan",
                        "| Group | Tickets | Parallel | Notes |",
                        "| :--- | :--- | :--- | :--- |",
                        "| Group 1 | ARCH-001, ARCH-002, ARCH-003, ARCH-004, ARCH-005, ARCH-007 | Yes | Parallel |",
                        "| Group 2 | ARCH-006 | No | Downstream |",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
            subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "v0.3.0-impl"], check=True)
            base_sha = subprocess.check_output(
                ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
            ).strip()

            # 1. ARCH-001: committed real work AND merged into v0.3.0-impl, even though log exited 1 due to output token limit
            subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "v0.3.0-impl-ARCH-001"], check=True)
            (repo / "a.txt").write_text("arch-001 done\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "ARCH-001: complete assets"], check=True)
            subprocess.run(["git", "-C", str(repo), "checkout", "-q", "v0.3.0-impl"], check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
                    "merge",
                    "--no-ff",
                    "-q",
                    "v0.3.0-impl-ARCH-001",
                    "-m",
                    "Merge v0.3.0-impl-ARCH-001 into v0.3.0-impl",
                ],
                check=True,
            )

            # 2. ARCH-002: branch exists at base_sha (0 commits -> git branch --merged includes it!) and exited 1
            subprocess.run(["git", "-C", str(repo), "branch", "v0.3.0-impl-ARCH-002", base_sha], check=True)

            # 3. ARCH-003: committed work, truncated exit 1, NOT merged into v0.3.0-impl
            subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "v0.3.0-impl-ARCH-003", base_sha], check=True)
            (repo / "c.txt").write_text("arch-003 unmerged\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "c.txt"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "ARCH-003: partial work"], check=True)
            subprocess.run(["git", "-C", str(repo), "checkout", "-q", "v0.3.0-impl"], check=True)

            # 4. ARCH-004: WIP commit merged (safeguard must NOT treat a WIP tip as verified merged on non-zero exit)
            subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "v0.3.0-impl-ARCH-004", base_sha], check=True)
            (repo / "d.txt").write_text("wip\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "d.txt"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "WIP: ARCH-004 partial before truncation"], check=True)
            subprocess.run(["git", "-C", str(repo), "checkout", "-q", "v0.3.0-impl"], check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
                    "merge",
                    "--no-ff",
                    "-q",
                    "v0.3.0-impl-ARCH-004",
                    "-m",
                    "Merge v0.3.0-impl-ARCH-004 into v0.3.0-impl",
                ],
                check=True,
            )

            # 5. ARCH-005: merged earlier, then re-dispatched from post-merge base_sha and failed with 0 new commits
            subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "v0.3.0-impl-ARCH-005", base_sha], check=True)
            (repo / "e.txt").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "e.txt"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "ARCH-005: attempt 1"], check=True)
            subprocess.run(["git", "-C", str(repo), "checkout", "-q", "v0.3.0-impl"], check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
                    "merge",
                    "--no-ff",
                    "-q",
                    "v0.3.0-impl-ARCH-005",
                    "-m",
                    "Merge v0.3.0-impl-ARCH-005 into v0.3.0-impl",
                ],
                check=True,
            )
            post_merge_sha = subprocess.check_output(
                ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
            ).strip()

            # 6. ARCH-007: merged commit, BUT worktree still exists with uncommitted dirty changes -> MUST stay failed
            wt_arch7 = root / "wt-ARCH-007"
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "v0.3.0-impl-ARCH-007", str(wt_arch7), base_sha], check=True)
            (wt_arch7 / "g.txt").write_text("g1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt_arch7), "add", "g.txt"], check=True)
            subprocess.run(["git", "-C", str(wt_arch7), "commit", "-q", "-m", "ARCH-007: committed"], check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
                    "merge",
                    "--no-ff",
                    "-q",
                    "v0.3.0-impl-ARCH-007",
                    "-m",
                    "Merge v0.3.0-impl-ARCH-007 into v0.3.0-impl",
                ],
                check=True,
            )
            (wt_arch7 / "g.txt").write_text("dirty uncommitted edit\n", encoding="utf-8")

            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver = orch / "v0.3.0"
            ver.mkdir(parents=True)

            def write_log(tid: str, b_sha: str, truncated: bool) -> None:
                body = (
                    "Response was truncated: the model reached its output token limit.\n"
                    if truncated
                    else "Fatal error during verification.\n"
                )
                (ver / f"{tid}-20261213-210000.log").write_text(
                    "\n".join(
                        [
                            "=== ORCHESTRATOR CHILD DISPATCH ===",
                            f"Ticket ID:    {tid}",
                            f"Run ID:       {tid}-20261213-210000-aaaa",
                            "Role Profile: agents/technical-artist.md (technical-artist)",
                            "Runtime:      pi-profile (provider=openai-codex, model=gpt-6.3-astra, thinking=high)",
                            f"Branch:       v0.3.0-impl-{tid}",
                            f"Base SHA:     {b_sha}",
                            "Dispatch UTC: 2026-12-13T21:00:00Z",
                            "===================================",
                            body,
                            "=== ORCHESTRATOR CHILD EXIT code=1 utc=2026-12-13T21:10:00Z ===",
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )

            write_log("ARCH-001", base_sha, truncated=True)
            write_log("ARCH-002", base_sha, truncated=False)
            write_log("ARCH-003", base_sha, truncated=True)
            write_log("ARCH-004", base_sha, truncated=True)
            write_log("ARCH-005", post_merge_sha, truncated=False)
            write_log("ARCH-007", base_sha, truncated=True)

            state = server.collect_state(repo, "safeguard-repo", [], requested_version="v0.3.0")
            nodes = {n["id"]: n for n in state["nodes"]}

            # ARCH-001 must be promoted to merged with warning + merge_commit, unblocking ARCH-006
            self.assertEqual(nodes["ARCH-001"]["status"], "merged")
            self.assertTrue(nodes["ARCH-001"]["merged_with_warning"])
            self.assertTrue(nodes["ARCH-001"]["output_truncated"])
            self.assertEqual(nodes["ARCH-001"]["exit_reason"], "output_token_limit")
            self.assertIsNotNone(nodes["ARCH-001"]["merge_commit"])
            self.assertEqual(nodes["ARCH-006"]["status"], "ready")

            # Safeguards: ARCH-002 (0 commits), ARCH-003 (unmerged), ARCH-004 (WIP tip), ARCH-005 (failed rerun) stay failed
            self.assertEqual(nodes["ARCH-002"]["status"], "failed")
            self.assertFalse(nodes["ARCH-002"]["merged_with_warning"])

            self.assertEqual(nodes["ARCH-003"]["status"], "failed")
            self.assertFalse(nodes["ARCH-003"]["merged_with_warning"])
            self.assertTrue(nodes["ARCH-003"]["output_truncated"])
            self.assertEqual(nodes["ARCH-003"]["exit_reason"], "output_token_limit")

            self.assertEqual(nodes["ARCH-004"]["status"], "failed")
            self.assertFalse(nodes["ARCH-004"]["merged_with_warning"])

            self.assertEqual(nodes["ARCH-005"]["status"], "failed")
            self.assertFalse(nodes["ARCH-005"]["merged_with_warning"])

            self.assertEqual(nodes["ARCH-007"]["status"], "failed")
            self.assertFalse(nodes["ARCH-007"]["merged_with_warning"])

            # Timeline marks ARCH-001 as verified merged + output token limit
            arch1_events = [e for e in state["timeline"] if e["ticket"] == "ARCH-001" and e["type"] == "complete"]
            self.assertEqual(len(arch1_events), 1)
            self.assertIn("output token limit", arch1_events[0]["message"])
            self.assertIn("verified merged", arch1_events[0]["message"])

    def test_non_dispatch_logs_do_not_spawn_failed_remediation_nodes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "non-dispatch-log-repo"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver = orch / "v0.4.0"
            (repo / "docs" / "specs").mkdir(parents=True)
            ver.mkdir(parents=True)
            (repo / ".git").mkdir(exist_ok=True)
            (repo / "docs" / "specs" / "v0.4.0-technical-spec.md").write_text(
                "# Technical Spec v0.4.0\n\n"
                "| Ticket | Title | Owner | Scope | Dependencies | ACs | Checks |\n"
                "|---|---|---|---|---|---|---|\n"
                "| ARCH-001 | Core build | Implementer | Owns: a.txt | None | AC-01 | LINT-01 |\n",
                encoding="utf-8",
            )
            # Ad-hoc verification log without dispatch header or timestamped run filename
            (ver / "g3-art-suite.log").write_text(
                "=== The Winds of Murim Verification ===\n"
                "Suite:  art\n"
                "[FAIL] LINT-ART-12: missing Placement_D1.json\n"
                "Decision: FAIL\n"
                "ART_SUITE_EXIT=1\n",
                encoding="utf-8",
            )
            # Legitimate remediation dispatch log must still be recognized
            (ver / "QG-FIX-IMP-G2-20261213-211621.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID:    QG-FIX-IMP-G2\n"
                "Run ID:       QG-FIX-IMP-G2-1\n"
                "Role Profile: agents/implementer.md (implementer)\n"
                "Dispatch UTC: 2026-12-13T21:16:21Z\n"
                "===================================\n"
                "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-13T21:20:00Z ===\n",
                encoding="utf-8",
            )

            projects = server.discover_projects([repo], [])
            state = server.collect_state(repo, projects[0]["id"], projects, requested_version="v0.4.0")
            nodes = {n["id"]: n for n in state["nodes"]}

            self.assertNotIn("g3-art-suite", nodes)
            self.assertIn("QG-FIX-IMP-G2", nodes)
            self.assertEqual(nodes["QG-FIX-IMP-G2"]["status"], "completed")
            self.assertEqual(state["summary"]["failed"], 0)
            self.assertFalse(any(e.get("ticket") == "g3-art-suite" for e in state["timeline"]))

    def test_clean_pi_child_env_strips_ephemeral_pi_profile_instance_state(self) -> None:
        dirty = {
            "HOME": "/home/test",
            "PI_CODING_AGENT_DIR": "/home/test/.pi-profile-switch/instances/launch-dead123",
            "PI_SESSION_FILE": "/home/test/.pi-profile-switch/instances/launch-dead123/sessions/s.jsonl",
            "PI_SESSION_ID": "abc",
            "PI_PROVIDER": "antigravity",
            "PI_MODEL": "gemini-4-neon",
            "PI_REASONING_LEVEL": "high",
            "PI_CODING_AGENT": "true",
            "AI_AGENT": "pi",
            "PATH": "/home/test/.pi-profile-switch/instances/launch-dead123/bin:/usr/local/bin:/usr/bin",
        }
        cleaned = server._clean_pi_child_env(dirty)
        self.assertNotIn("PI_CODING_AGENT_DIR", cleaned)
        self.assertNotIn("PI_SESSION_FILE", cleaned)
        self.assertNotIn("PI_SESSION_ID", cleaned)
        self.assertNotIn("PI_PROVIDER", cleaned)
        self.assertNotIn("PI_MODEL", cleaned)
        self.assertNotIn("PI_REASONING_LEVEL", cleaned)
        self.assertNotIn("PI_CODING_AGENT", cleaned)
        self.assertNotIn("AI_AGENT", cleaned)
        self.assertEqual(cleaned["PATH"], "/usr/local/bin:/usr/bin")

        # Explicit non-ephemeral PI_CODING_AGENT_DIR must be preserved
        custom = {"HOME": "/home/test", "PI_CODING_AGENT_DIR": "/custom/pi-agent"}
        self.assertEqual(server._clean_pi_child_env(custom)["PI_CODING_AGENT_DIR"], "/custom/pi-agent")

    def test_load_orchestrator_modules_reloads_on_mtime_change_and_forwards_dag_overlaps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = root / "sample-proj"
            (proj / "docs" / "specs").mkdir(parents=True)
            (proj / "Saved" / "Logs" / "orchestrator" / "v0.8.0").mkdir(parents=True)
            (proj / "docs" / "specs" / "v0.8.0-technical-spec.md").write_text(
                "# Technical Spec\n\n"
                "## Implementation Tickets\n\n"
                "| ID | Title | Owner | Scope and contract | Depends on | ACs | Checks |\n"
                "|---|---|---|---|---|---|---|\n"
                "| ARCH-001 | Seed | Implementer | **Owns:** `quality-gates/tests/test_gates.py`. **Shared edits:** None. | None | F-01 | T-CORE-01 |\n"
                "| ARCH-002 | Parallel | Designer | **Owns:** `ArtSource/`. **Shared edits:** `quality-gates/tests/test_gates.py`. | None | F-02 | LINT-ART-01 |\n\n"
                "### Execution Plan\n\n"
                "| Group | Tickets | Parallel | Notes |\n"
                "|---|---|---|---|\n"
                "| 1 | ARCH-001 | No | Seed |\n"
                "| 2 | ARCH-002 | No | Independent |\n",
                encoding="utf-8",
            )

            # Before tools/orchestrator exists -> returns None
            self.assertIsNone(server.load_orchestrator_modules(proj))

            orch_dir = proj / "tools" / "orchestrator"
            orch_dir.mkdir(parents=True)
            (orch_dir / "common.py").write_text("TOOLKIT_REV = 1\n", encoding="utf-8")
            (orch_dir / "build_ticket_brief.py").write_text(
                "from dataclasses import dataclass, field\n"
                "@dataclass\n"
                "class TicketSpec:\n"
                "    ticket_id: str\n"
                "    owns: list = field(default_factory=list)\n"
                "    shared_edits: list = field(default_factory=list)\n"
                "    hardware_notes: str = ''\n"
                "    verification_cmd: str = ''\n"
                "    role_key: str = 'implementer'\n"
                "def parse_technical_spec_tickets(_path):\n"
                "    return [\n"
                "        TicketSpec('ARCH-001', ['quality-gates/tests/test_gates.py'], [], '', '', 'implementer'),\n"
                "        TicketSpec('ARCH-002', ['ArtSource/'], ['quality-gates/tests/test_gates.py'], '', '', 'designer'),\n"
                "    ]\n",
                encoding="utf-8",
            )
            (orch_dir / "dispatch.py").write_text(
                "DISPATCH_REV = 1\n"
                "def compute_dag_plan(specs, merged_ids, active_ids, active_boundaries, active_hw_busy=False):\n"
                "    return {\n"
                "        'next_wave': [],\n"
                "        'ready': [],\n"
                "        'blocked': [],\n"
                "        'active_hardware_busy': active_hw_busy,\n"
                "        'spec_same_group_overlaps': [],\n"
                "        'spec_dag_incomparable_overlaps': [\n"
                "            {'groups': ['1', '2'], 'tickets': ['ARCH-001', 'ARCH-002'], 'overlaps': [('quality-gates/tests/test_gates.py', 'quality-gates/tests/test_gates.py')]}\n"
                "        ],\n"
                "    }\n",
                encoding="utf-8",
            )

            # Once toolkit files appear, cache invalidates automatically and loads rev 1
            mods1 = server.load_orchestrator_modules(proj)
            self.assertIsNotNone(mods1)
            self.assertEqual(mods1["dispatch"].DISPATCH_REV, 1)
            # Identical stat -> returns exact cached dict without re-exec
            mods1_again = server.load_orchestrator_modules(proj)
            self.assertIs(mods1, mods1_again)

            # Mutate dispatch.py on disk -> cache reloads automatically without restart
            (orch_dir / "dispatch.py").write_text(
                (orch_dir / "dispatch.py").read_text(encoding="utf-8").replace("DISPATCH_REV = 1", "DISPATCH_REV = 2  # updated"),
                encoding="utf-8",
            )
            mods2 = server.load_orchestrator_modules(proj)
            self.assertIsNotNone(mods2)
            self.assertIsNot(mods1, mods2)
            self.assertEqual(mods2["dispatch"].DISPATCH_REV, 2)

            # collect_state forwards spec_dag_incomparable_overlaps in dag_plan payload
            server._CACHE.clear()
            state = server.collect_state(proj, proj.name, [], requested_version="v0.8.0")
            dag_overlaps = state["dag_plan"].get("spec_dag_incomparable_overlaps", [])
            self.assertEqual(len(dag_overlaps), 1)
            self.assertEqual(dag_overlaps[0]["tickets"], ["ARCH-001", "ARCH-002"])
            self.assertEqual(dag_overlaps[0]["groups"], ["1", "2"])

    def test_review_design_and_review_art_post_remediation_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            playtest_dir = proj / "tests" / "playtest"
            playtest_dir.mkdir(parents=True)
            (playtest_dir / "v0.3.0-visual-review.md").write_text(
                "| PT-01 | ART-001 | Vista | PASS | ok |\n"
                "| PT-02 | ART-002 | Street | FAIL | lighting |\n"
                "\n## Post-Remediation Addendum\nOverall: PASS\n",
                encoding="utf-8",
            )
            (playtest_dir / "v0.3.0-art-review-v1.md").write_text(
                "Overall: FAIL\n"
                "| PT-01 | ART-001 | Vista | PASS | ok |\n"
                "| PT-02 | ART-002 | Street | FAIL | lighting |\n"
                "\n## Post-Remediation Addendum\nOverall: PASS\n",
                encoding="utf-8",
            )

            orch_dir = proj / "Saved" / "Logs" / "orchestrator"
            orch_dir.mkdir(parents=True)
            design_bd = server.parse_review_stage_substeps(
                proj, orch_dir, "v0.3.0", {"id": "REVIEW-DESIGN", "status": "completed"}
            )
            design_doc_step = next(s for s in design_bd["substeps"] if s["id"] == "review-doc")
            self.assertEqual(design_doc_step["status"], "completed")
            self.assertIn("post-remediation", design_doc_step["detail"])

            art_bd = server.parse_review_stage_substeps(
                proj, orch_dir, "v0.3.0", {"id": "REVIEW-ART", "status": "completed"}
            )
            art_likeness = next(s for s in art_bd["substeps"] if s["id"] == "likeness")
            art_prov = next(s for s in art_bd["substeps"] if s["id"] == "provenance")
            self.assertEqual(art_likeness["status"], "completed")
            self.assertEqual(art_prov["status"], "completed")
            self.assertEqual(art_bd["metrics"][0]["value"], "PASS")

    def test_remediation_tickets_attach_to_causing_ticket_instead_of_separate_column(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "rem-attach-repo"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver = orch / "v0.5.0"
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "agents").mkdir(parents=True)
            (repo / "quality-gates").mkdir(parents=True)
            (repo / "agents" / "art-reviewer.md").write_text("# art reviewer\n", encoding="utf-8")
            (repo / "quality-gates" / "run_gates.py").write_text("# gates\n", encoding="utf-8")
            ver.mkdir(parents=True)
            (ver / "prompts").mkdir(parents=True)
            (repo / ".git").mkdir(exist_ok=True)
            (repo / "docs" / "specs" / "v0.5.0-technical-spec.md").write_text(
                "# Technical Spec v0.5.0\n\n"
                "## Implementation Tickets\n\n"
                "| ID | Title | Owner | Scope | Depends On | ACs | Checks |\n"
                "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
                "| ARCH-001 | Core | Implementer | Owns: a.cpp | None | AC-01 | T-01 |\n"
                "| ARCH-002 | Gameplay | Implementer | Owns: b.cpp | ARCH-001 | AC-02 | T-02 |\n"
                "| ARCH-003 | Materials | Technical Artist | Owns: c.uasset | ARCH-001 | AC-03 | T-03 |\n\n"
                "### Execution Plan\n\n"
                "| Group | Tickets | Parallel | Notes |\n"
                "| :--- | :--- | :--- | :--- |\n"
                "| Group 1 | ARCH-001 | No | Foundation |\n"
                "| Group 2 | ARCH-002, ARCH-003 | Yes | Gameplay & Materials |\n",
                encoding="utf-8",
            )
            # 1. Direct ticket ID remediation -> attaches to ARCH-001
            (ver / "ARCH-001-FIX-20261213-210000.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID:    ARCH-001-FIX\n"
                "Run ID:       ARCH-001-FIX-1\n"
                "Role Profile: agents/implementer.md (implementer)\n"
                "Dispatch UTC: 2026-12-13T21:00:00Z\n"
                "===================================\n"
                "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-13T21:05:00Z ===\n",
                encoding="utf-8",
            )
            # 2. Group + role remediation -> attaches to Group 2 Implementer (ARCH-002)
            (ver / "QG-FIX-IMP-G2-20261213-211000.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID:    QG-FIX-IMP-G2\n"
                "Run ID:       QG-FIX-IMP-G2-1\n"
                "Role Profile: agents/implementer.md (implementer)\n"
                "Dispatch UTC: 2026-12-13T21:10:00Z\n"
                "===================================\n"
                "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-13T21:12:00Z ===\n",
                encoding="utf-8",
            )
            # 3. Prompt-referenced remediation -> attaches to ARCH-003
            (ver / "FIX-SHADER-20261213-211500.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID:    FIX-SHADER\n"
                "Run ID:       FIX-SHADER-1\n"
                "Role Profile: agents/technical-artist.md (technical-artist)\n"
                "Dispatch UTC: 2026-12-13T21:15:00Z\n"
                "===================================\n"
                "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-13T21:18:00Z ===\n",
                encoding="utf-8",
            )
            (ver / "prompts" / "FIX-SHADER-1.prompt.txt").write_text(
                "Remediation for blocker caused by ARCH-003 shader compile error.\n",
                encoding="utf-8",
            )
            # 4. Stage-level visual review remediation -> attaches to REVIEW-ART
            (ver / "REM1-TA-20261213-212000.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID:    REM1-TA\n"
                "Run ID:       REM1-TA-1\n"
                "Role Profile: agents/technical-artist.md (technical-artist)\n"
                "Dispatch UTC: 2026-12-13T21:20:00Z\n"
                "===================================\n"
                "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-13T21:25:00Z ===\n",
                encoding="utf-8",
            )

            projects = server.discover_projects([repo], [])
            state = server.collect_state(repo, projects[0]["id"], projects, requested_version="v0.5.0")
            nodes = {n["id"]: n for n in state["nodes"]}

            self.assertEqual(nodes["ARCH-001-FIX"]["attached_to"], "ARCH-001")
            self.assertEqual(nodes["ARCH-001-FIX"]["group_index"], nodes["ARCH-001"]["group_index"])

            self.assertEqual(nodes["QG-FIX-IMP-G2"]["attached_to"], "ARCH-002")
            self.assertEqual(nodes["QG-FIX-IMP-G2"]["group_index"], nodes["ARCH-002"]["group_index"])

            self.assertEqual(nodes["FIX-SHADER"]["attached_to"], "ARCH-003")
            self.assertEqual(nodes["FIX-SHADER"]["group_index"], nodes["ARCH-003"]["group_index"])

            self.assertEqual(nodes["REM1-TA"]["attached_to"], "REVIEW-ART")
            self.assertEqual(nodes["REM1-TA"]["group_index"], nodes["REVIEW-ART"]["group_index"])

            # No separate Tasks / Remediation column should be created
            self.assertFalse(any(n["group_name"] == "Tasks / Remediation" for n in state["nodes"]))
            # No root ORCHESTRATOR -> remediation edges should exist for attached tickets
            self.assertFalse(
                any(
                    e["from"] == "ORCHESTRATOR" and e["to"] in ("ARCH-001-FIX", "QG-FIX-IMP-G2", "FIX-SHADER", "REM1-TA")
                    for e in state["edges"]
                )
            )

    def test_parse_pm_substeps_for_tech_debt_auto_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            orch = Path(td) / "orch"
            orch.mkdir(parents=True)
            bd = server.parse_pm_substeps(
                orch_dir=orch,
                pm_runs=[],
                pm_state={
                    "status": "completed",
                    "skipped_tech_debt": True,
                    "handoff_note": "Technical-debt PR (v0.9.1-technical-spec.md only) — auto-handed off to Software Architect.",
                },
                pm_status="completed",
                matching_pr={"number": 42, "branch": "v0.9.1-spec"},
                has_prod_spec_file=False,
            )
            by_id = {s["id"]: s for s in bd["substeps"]}
            self.assertEqual(by_id["pr-detect"]["status"], "completed")
            self.assertEqual(by_id["cold-review"]["status"], "completed")
            self.assertIn("Skipped", by_id["cold-review"]["detail"])
            self.assertEqual(by_id["gates"]["status"], "completed")
            self.assertIn("Skipped", by_id["gates"]["detail"])
            self.assertEqual(by_id["handoff"]["status"], "completed")
            self.assertIn("Auto-handed off to SA", by_id["handoff"]["detail"])

    def test_review_remediation_passes_api_persistence_validation_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "rem-passes-proj"
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "Saved" / "Logs" / "orchestrator" / "v0.3.0").mkdir(parents=True)
            (repo / "docs" / "specs" / "v0.3.0-technical-spec.md").write_text(
                "# Technical Spec v0.3.0\n\n"
                "## Implementation Tickets\n\n"
                "| ID | Title | Owner | Scope | Depends On | ACs | Checks |\n"
                "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
                "| ARCH-001 | Core feature | Implementer | Owns: a.cpp | None | AC-01 | T-01 |\n\n"
                "### Execution Plan\n\n"
                "| Group | Tickets | Parallel | Notes |\n"
                "| :--- | :--- | :--- | :--- |\n"
                "| Group 1 | ARCH-001 | Yes | Core |\n",
                encoding="utf-8",
            )
            (repo / "agents").mkdir(parents=True)
            (repo / "agents" / "designer.md").write_text("# Designer\n", encoding="utf-8")
            (repo / "agents" / "art-reviewer.md").write_text("# Art Reviewer\n", encoding="utf-8")
            (repo / "quality-gates").mkdir(parents=True)
            (repo / "quality-gates" / "run_gates.py").write_text("print('ok')\n", encoding="utf-8")
            (repo / "tools" / "orchestrator").mkdir(parents=True)
            (repo / "tools" / "orchestrator" / "pipeline.py").write_text("print('ok')\n", encoding="utf-8")

            auto_file = Path(td) / "auto-start.json"
            prev_env = os.environ.get("WORKFLOW_AUTO_START_FILE")
            with server._AUTO_START_LOCK:
                prev_state = {
                    "enabled": server._AUTO_START_STATE.get("enabled"),
                    "stages": dict(server._AUTO_START_STATE.get("stages") or {}),
                    "remediation_passes": dict(server._AUTO_START_STATE.get("remediation_passes") or {}),
                }
            os.environ["WORKFLOW_AUTO_START_FILE"] = str(auto_file)
            try:
                with server._AUTO_START_LOCK:
                    server._AUTO_START_STATE["stages"] = {sid: False for sid in server.PRIMARY_AUTO_START_STAGES}
                    server._AUTO_START_STATE["remediation_passes"] = {
                        sid: server.DEFAULT_REMEDIATION_PASSES for sid in server.REVIEW_REMEDIATION_PASS_STAGES
                    }

                cfg = server.MonitorConfig([repo], [])
                server.WorkflowHandler.config = cfg
                httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
                port = httpd.server_address[1]
                t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
                t.start()
                try:
                    # 1. Default snapshot
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/automation") as resp:
                        snap = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(snap["remediation_passes"], {"REVIEW-DESIGN": 1, "REVIEW-ART": 1})

                    # 2. Single-stage update via POST /api/automation
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/automation",
                        data=json.dumps({"stage": "REVIEW-DESIGN", "remediation_passes": 3}).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-CSRF-Token": server.CSRF_TOKEN},
                        method="POST",
                    )
                    with urllib.request.urlopen(req) as resp:
                        snap2 = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(snap2["remediation_passes"]["REVIEW-DESIGN"], 3)
                    self.assertEqual(snap2["remediation_passes"]["REVIEW-ART"], 1)

                    # 3. Bulk update via POST /api/automation
                    req_bulk = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/automation",
                        data=json.dumps({"remediation_passes": {"REVIEW-ART": 0}}).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-CSRF-Token": server.CSRF_TOKEN},
                        method="POST",
                    )
                    with urllib.request.urlopen(req_bulk) as resp:
                        snap3 = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(snap3["remediation_passes"], {"REVIEW-DESIGN": 3, "REVIEW-ART": 0})

                    # 4. Persistence survives reload & toggling auto-start preserves remediation_passes
                    self.assertEqual(
                        server._load_persisted_remediation_passes(),
                        {"REVIEW-DESIGN": 3, "REVIEW-ART": 0},
                    )
                    st_code, snap4 = server.set_stage_auto_start(cfg, "REVIEW-DESIGN", True)
                    self.assertEqual(st_code, 200)
                    self.assertTrue(snap4["stages"]["REVIEW-DESIGN"])
                    self.assertEqual(snap4["remediation_passes"], {"REVIEW-DESIGN": 3, "REVIEW-ART": 0})
                    self.assertEqual(
                        server._load_persisted_remediation_passes(),
                        {"REVIEW-DESIGN": 3, "REVIEW-ART": 0},
                    )

                    # 5. Child env propagation
                    env_design = server._remediation_pass_child_env("REVIEW-DESIGN")
                    self.assertEqual(env_design["WORKFLOW_REVIEW_DESIGN_REMEDIATION_PASSES"], "3")
                    self.assertEqual(env_design["WORKFLOW_REVIEW_ART_REMEDIATION_PASSES"], "0")
                    self.assertEqual(env_design["WORKFLOW_STAGE_REMEDIATION_PASSES"], "3")

                    # 6. Validation errors (unsupported stage, out-of-range, bool)
                    for bad_payload in (
                        {"stage": "CODE-REVIEW", "remediation_passes": 2},
                        {"stage": "REVIEW-DESIGN", "remediation_passes": -1},
                        {"stage": "REVIEW-ART", "remediation_passes": 6},
                        {"stage": "REVIEW-DESIGN", "remediation_passes": True},
                    ):
                        bad_req = urllib.request.Request(
                            f"http://127.0.0.1:{port}/api/automation",
                            data=json.dumps(bad_payload).encode("utf-8"),
                            headers={"Content-Type": "application/json", "X-CSRF-Token": server.CSRF_TOKEN},
                            method="POST",
                        )
                        with self.assertRaises(urllib.error.HTTPError) as ctx:
                            urllib.request.urlopen(bad_req)
                        self.assertEqual(ctx.exception.code, 400)

                    # 7. Exposed on collect_state nodes + metrics
                    projects = server.discover_projects([repo], [])
                    st = server.collect_state(repo, projects[0]["id"], projects, requested_version="v0.3.0")
                    by_id = {n["id"]: n for n in st["nodes"]}
                    self.assertEqual(by_id["REVIEW-DESIGN"]["remediation_passes"], 3)
                    self.assertEqual(by_id["REVIEW-ART"]["remediation_passes"], 0)
                    self.assertEqual(st["automation"]["remediation_passes"], {"REVIEW-DESIGN": 3, "REVIEW-ART": 0})
                    design_metrics = {m["label"]: m["value"] for m in by_id["REVIEW-DESIGN"]["stage_details"]["metrics"]}
                    art_metrics = {m["label"]: m["value"] for m in by_id["REVIEW-ART"]["stage_details"]["metrics"]}
                    self.assertEqual(design_metrics["Remediation Passes"], "3")
                    self.assertEqual(art_metrics["Remediation Passes"], "0")
                finally:
                    httpd.shutdown()
                    httpd.server_close()
            finally:
                if prev_env is None:
                    os.environ.pop("WORKFLOW_AUTO_START_FILE", None)
                else:
                    os.environ["WORKFLOW_AUTO_START_FILE"] = prev_env
                with server._AUTO_START_LOCK:
                    server._AUTO_START_STATE["enabled"] = prev_state["enabled"]
                    server._AUTO_START_STATE["stages"] = prev_state["stages"]
                    server._AUTO_START_STATE["remediation_passes"] = prev_state["remediation_passes"]

    def test_handoff_runner_pid_does_not_keep_completed_stage_running(self) -> None:
        """A pipeline.py stage-start runner that handed off to a downstream stage must not keep the completed stage running."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "handoff-repo"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver_dir = orch / "v0.2.2"
            active_dir = orch / "active"
            ver_dir.mkdir(parents=True)
            active_dir.mkdir(parents=True)
            (repo / "tools" / "orchestrator").mkdir(parents=True)
            (repo / "tools" / "orchestrator" / "pipeline.py").write_text("# stub\n", encoding="utf-8")
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "v0.2.2.md").write_text("# Product Spec v0.2.2\n", encoding="utf-8")
            (repo / "docs" / "specs" / "v0.2.2-technical-spec.md").write_text(
                "# Technical Spec v0.2.2\n\n### Ticket ARCH-001: Core\n- **Owner:** Implementer\n- **Owns:** `src/`\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

            live_pid = os.getpid()
            pstate = {
                "version": "v0.2.2",
                "branch": "v0.2.2-spec",
                "runner_pid": live_pid,
                "status": "running",
                "phase": "orchestrator",
                "stages": {
                    "PRODUCT-MANAGER": {"status": "completed", "exit_code": 0},
                    "SOFTWARE-ARCHITECT": {
                        "status": "completed",
                        "exit_code": 0,
                        "handoff_note": "Technical spec verified — handing off to Orchestrator.",
                    },
                    "ORCHESTRATOR": {
                        "status": "running",
                        "pid": live_pid,
                        "pgid": live_pid,
                        "exit_code": None,
                    },
                },
            }
            (ver_dir / "pipeline-state.json").write_text(json.dumps(pstate), encoding="utf-8")
            (active_dir / "ORCHESTRATOR.json").write_text(
                json.dumps({"ticket_id": "ORCHESTRATOR", "version": "v0.2.2", "pid": live_pid, "branch": "v0.2.2-impl"}),
                encoding="utf-8",
            )

            fake_procs = [
                {
                    "pid": live_pid,
                    "_full_cmd": (
                        f"python3 {repo}/tools/orchestrator/pipeline.py stage-start "
                        f"--repo-root {repo} --version v0.2.2 --stage SOFTWARE-ARCHITECT --mode resume"
                    ),
                }
            ]

            # 1. _find_live_ps_stage_pid ignores the runner PID once SOFTWARE-ARCHITECT is terminal in pipeline_state
            self.assertIsNone(
                server._find_live_ps_stage_pid(
                    repo,
                    "v0.2.2",
                    "SOFTWARE-ARCHITECT",
                    live_procs=fake_procs,
                    pipeline_state=pstate,
                )
            )
            # Startup window preserved: if a brand-new runner PID (different from runner_pid) is spawned, it still matches
            stale_runner_state = dict(pstate, runner_pid=live_pid + 999999)
            self.assertEqual(
                server._find_live_ps_stage_pid(
                    repo,
                    "v0.2.2",
                    "SOFTWARE-ARCHITECT",
                    live_procs=fake_procs,
                    pipeline_state=stale_runner_state,
                ),
                live_pid,
            )

            # 2. Full collect_state classifies SOFTWARE-ARCHITECT as completed even when both
            #    _ACTIVE_LAUNCHES and ps still hold the handed-off runner PID
            orch_key = str(orch.resolve())
            launch_key = (orch_key, "v0.2.2", "SOFTWARE-ARCHITECT")
            projects = server.discover_projects([repo], [])
            orig_get_live = server.get_live_processes
            try:
                server.get_live_processes = lambda _name="": list(fake_procs)
                with server._LAUNCH_LOCK:
                    server._ACTIVE_LAUNCHES[launch_key] = {"pid": live_pid, "proc": None, "role": "software-architect"}
                with server._CACHE_LOCK:
                    server._CACHE.clear()

                st = server.collect_state(repo, projects[0]["id"], projects, requested_version="v0.2.2")
                by_id = {n["id"]: n for n in st["nodes"]}
                self.assertEqual(by_id["SOFTWARE-ARCHITECT"]["status"], "completed")
                self.assertEqual(by_id["ORCHESTRATOR"]["status"], "running")

                # 3. Startup window on collect_state: a NEW runner PID (not matching pipeline_state.runner_pid)
                #    keeps SOFTWARE-ARCHITECT as running until pipeline-state.json updates
                (ver_dir / "pipeline-state.json").write_text(json.dumps(stale_runner_state), encoding="utf-8")
                with server._CACHE_LOCK:
                    server._CACHE.clear()
                st_rerun = server.collect_state(repo, projects[0]["id"], projects, requested_version="v0.2.2")
                by_id_rerun = {n["id"]: n for n in st_rerun["nodes"]}
                self.assertEqual(by_id_rerun["SOFTWARE-ARCHITECT"]["status"], "running")
            finally:
                server.get_live_processes = orig_get_live
                with server._LAUNCH_LOCK:
                    server._ACTIVE_LAUNCHES.pop(launch_key, None)

    def test_merge_without_dispatch_is_history_not_an_actionable_ticket(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            orch = repo / "Saved/Logs/orchestrator"
            (orch / "v0.2.2").mkdir(parents=True)
            (repo / ".git").mkdir()
            merge = "e53cc7a9|abc def|1797292800|Merge v0.2.2-impl-QG-FIX-IMP-GATE into v0.2.2-impl"
            with mock.patch.object(server, "_collect_git_refs", return_value=({"v0.2.2-impl": "abc"}, {}, set())), \
                 mock.patch.object(server, "get_worktrees", return_value=[{"path": str(repo), "head": "abc", "branch": "v0.2.2-impl"}]), \
                 mock.patch.object(server, "_command_output", side_effect=lambda cmd, *args, **kw: merge if "--merges" in cmd else ""):
                state = server.collect_state(repo, orch, "v0.2.2")
            self.assertEqual(state["historical_merges"], {"QG-FIX-IMP-GATE": "e53cc7a9"})
            self.assertNotIn("QG-FIX-IMP-GATE", [n["id"] for n in state["nodes"]])
            self.assertTrue(any(e["type"] == "merge" for e in state["timeline"]))
            self.assertFalse(state["reset_history"])

    def test_merge_branch_subject_regex_matches_orchestrator_format(self) -> None:
        cases = [
            ("Merge branch 'v0.2.2-impl-ARCH-006' into v0.2.2-impl", "v0.2.2-impl-ARCH-006"),
            ("Merge v0.2.2-impl-ARCH-006 into v0.2.2-impl", "v0.2.2-impl-ARCH-006"),
            ("Merge ARCH-006 (v0.2.2-impl-ARCH-006) into v0.2.2-impl", "v0.2.2-impl-ARCH-006"),
            ("Merge 'v0.2.2-impl-ARCH-006' into v0.2.2-impl", "v0.2.2-impl-ARCH-006"),
        ]
        for subject, expected_branch in cases:
            m = server.MERGE_BRANCH_SUBJECT_RE.match(subject)
            self.assertIsNotNone(m, f"Expected match for: {subject}")
            self.assertEqual(m.group(1), expected_branch)

    def test_git_status_poll_disables_optional_locks(self) -> None:
        captured: list[tuple[list[str], dict[str, str] | None]] = []

        def fake_subprocess_run(cmd, *args, **kwargs):
            captured.append((list(cmd), kwargs.get("env")))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "wt"
            wt.mkdir()
            with mock.patch.object(server.subprocess, "run", side_effect=fake_subprocess_run):
                server.get_worktree_git_info(
                    project_dir=Path(tmp),
                    wt_path=wt,
                    branch_name="v0.2.2-impl-ARCH-009",
                )
        status_calls = [item for item in captured if "status" in item[0]]
        self.assertTrue(status_calls, f"Expected git status call, got: {captured}")
        cmd, env = status_calls[0]
        self.assertIn("--no-optional-locks", cmd)
        self.assertIsNotNone(env)
        assert env is not None
        self.assertEqual(env.get("GIT_OPTIONAL_LOCKS"), "0")

    def test_stage_reset_falls_back_cleanly_on_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver = orch / "v0.2.2"
            ver.mkdir(parents=True)
            pipe = repo / "tools" / "orchestrator" / "pipeline.py"
            pipe.parent.mkdir(parents=True)
            pipe.write_text("#!/usr/bin/env python3\n", encoding="utf-8")

            def raise_timeout(*args, **kwargs):
                raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs.get("timeout", 90))

            with mock.patch.object(server.subprocess, "run", side_effect=raise_timeout):
                status, resp = server.run_stage_action(
                    repo,
                    orch,
                    "v0.2.2",
                    "REM0-IMP-LAYOUT",
                    "reset",
                )
        self.assertEqual(status, server.HTTPStatus.OK)
        self.assertTrue(resp.get("reset"))
        self.assertEqual(resp.get("action"), "reset")

    def test_remediation_attachment_explicit_log_header_long_prompt_owns_scoring_and_rem0(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "rem-attach-advanced"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver = orch / "v0.6.0"
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "agents").mkdir(parents=True)
            (repo / "quality-gates").mkdir(parents=True)
            (repo / "tools" / "orchestrator").mkdir(parents=True)
            (repo / "agents" / "orchestrator.md").write_text("# orchestrator\n", encoding="utf-8")
            (repo / "quality-gates" / "run_gates.py").write_text("# gates\n", encoding="utf-8")
            (repo / "tools" / "orchestrator" / "pipeline.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            (ver / "prompts").mkdir(parents=True)
            (orch / "active").mkdir(parents=True)
            (repo / ".git").mkdir(exist_ok=True)
            (repo / "docs" / "specs" / "v0.6.0-technical-spec.md").write_text(
                "# Technical Spec v0.6.0\n\n"
                "## Implementation Tickets\n\n"
                "| ID | Title | Owner | Scope | Depends On | ACs | Checks |\n"
                "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
                "| ARCH-001 | Layout | Implementer | Owns: tools/city/ | None | AC-01 | T-01 |\n"
                "| ARCH-004 | Terrain | Technical Artist | Owns: tools/dcc/common.py, Staging/Terrain/, Staging/Catalog/ | ARCH-001 | AC-04 | T-04 |\n"
                "| ARCH-007 | Streets | Technical Artist | Owns: Staging/Streets/ | ARCH-004 | AC-07 | T-07 |\n\n"
                "### Execution Plan\n\n"
                "| Group | Tickets | Parallel | Notes |\n"
                "| :--- | :--- | :--- | :--- |\n"
                "| Group 1 | ARCH-001 | No | Layout |\n"
                "| Group 2 | ARCH-004 | No | Terrain |\n"
                "| Group 3 | ARCH-007 | No | Streets |\n",
                encoding="utf-8",
            )
            # 1. Explicit Caused By header in dispatch log (no active JSON remaining) -> attaches to ARCH-007
            (ver / "REM0-EXPLICIT-20261214-210000.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID:    REM0-EXPLICIT\n"
                "Run ID:       REM0-EXPLICIT-1\n"
                "Caused By:    ARCH-007\n"
                "Role Profile: agents/technical-artist.md (technical-artist)\n"
                "Dispatch UTC: 2026-12-14T21:00:00Z\n"
                "===================================\n"
                "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-14T21:05:00Z ===\n",
                encoding="utf-8",
            )
            # 2. Long prompt (>5 KiB boilerplate) with ADDITIONAL ORCHESTRATOR INSTRUCTIONS at tail -> attaches to ARCH-001
            (ver / "REM0-LONG-PROMPT-20261214-211000.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID:    REM0-LONG-PROMPT\n"
                "Run ID:       REM0-LONG-PROMPT-1\n"
                "Role Profile: agents/implementer.md (implementer)\n"
                "Dispatch UTC: 2026-12-14T21:10:00Z\n"
                "===================================\n"
                "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-14T21:12:00Z ===\n",
                encoding="utf-8",
            )
            (ver / "prompts" / "REM0-LONG-PROMPT-1.prompt.txt").write_text(
                ("Role boilerplate instructions. " * 250)
                + "\nADDITIONAL ORCHESTRATOR INSTRUCTIONS:\n"
                + "Fix layout regressions caused by ARCH-001 berth spacing.\n",
                encoding="utf-8",
            )
            # 3. Chained remediation referencing REM0-LONG-PROMPT -> inherits ARCH-001
            (ver / "REM0-CHAINED-20261214-211500.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID:    REM0-CHAINED\n"
                "Run ID:       REM0-CHAINED-1\n"
                "Role Profile: agents/technical-artist.md (technical-artist)\n"
                "Dispatch UTC: 2026-12-14T21:15:00Z\n"
                "===================================\n"
                "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-14T21:18:00Z ===\n",
                encoding="utf-8",
            )
            (ver / "prompts" / "REM0-CHAINED-1.prompt.txt").write_text(
                "ADDITIONAL ORCHESTRATOR INSTRUCTIONS:\n"
                "Sync staging artifacts after merged REM0-LONG-PROMPT.\n",
                encoding="utf-8",
            )
            (ver / "REM0-TA-SYNC-1.log").write_text(
                "Ticket ID: REM0-TA-SYNC\nRun ID: REM0-TA-SYNC-1\nExit Code: 0\n", encoding="utf-8")
            (ver / "prompts/REM0-TA-SYNC-1.prompt.txt").write_text(
                "Sync for downstream owner ARCH-007. Upstream: REM0-IMP-LAYOUT.\n", encoding="utf-8")
            # 4. Unmatched REM0-* remediation -> attaches to ORCHESTRATOR instead of orphan column
            (ver / "REM0-ORCH-CLEANUP-20261214-212000.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID:    REM0-ORCH-CLEANUP\n"
                "Run ID:       REM0-ORCH-CLEANUP-1\n"
                "Role Profile: agents/technical-artist.md (technical-artist)\n"
                "Dispatch UTC: 2026-12-14T21:20:00Z\n"
                "===================================\n"
                "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-14T21:22:00Z ===\n",
                encoding="utf-8",
            )

            projects = server.discover_projects([repo], [])
            state = server.collect_state(repo, projects[0]["id"], projects, requested_version="v0.6.0")
            nodes = {n["id"]: n for n in state["nodes"]}

            self.assertEqual(nodes["REM0-EXPLICIT"]["attached_to"], "ARCH-007")
            self.assertEqual(nodes["REM0-LONG-PROMPT"]["attached_to"], "ARCH-001")
            self.assertEqual(nodes["REM0-CHAINED"]["attached_to"], "ARCH-001")
            self.assertEqual(nodes["REM0-CHAINED"]["parent_id"], "REM0-LONG-PROMPT")
            self.assertEqual(nodes["REM0-TA-SYNC"]["attached_to"], "ORCHESTRATOR")
            self.assertEqual(nodes["REM0-TA-SYNC"]["parent_id"], "REM0-IMP-LAYOUT")
            self.assertEqual(nodes["REM0-TA-SYNC"]["downstream_owner"], "ARCH-007")
            self.assertEqual(nodes["REM0-ORCH-CLEANUP"]["attached_to"], "ORCHESTRATOR")
            self.assertEqual(nodes["REM0-ORCH-CLEANUP"]["group_index"], nodes["ORCHESTRATOR"]["group_index"])
            self.assertFalse(any(n["group_name"] == "Tasks / Remediation" for n in state["nodes"]))

            # 5. Multi-ticket owns overlap selects the unique strict winner (ARCH-004: 3 vs ARCH-007: 1)
            inferred = server._infer_remediation_parent(
                "REM0-OWNS-SYNC",
                {
                    "role": "technical-artist",
                    "owns": [
                        "tools/dcc/common.py",
                        "Staging/Terrain/T_Map.png",
                        "Staging/Catalog/Catalog.json",
                        "Staging/Streets/Road.fbx",
                    ],
                },
                [],
                [
                    {"id": "ARCH-004", "owner": "Technical Artist", "owns": ["tools/dcc/common.py", "Staging/Terrain/", "Staging/Catalog/"]},
                    {"id": "ARCH-007", "owner": "Technical Artist", "owns": ["Staging/Streets/"]},
                ],
                {},
                {"ORCHESTRATOR", "STAGE1-GATES"},
                orch,
                "v0.6.0",
            )
            self.assertEqual(inferred, "ARCH-004")

    def test_list_available_models_limits_to_pi_enabled_models_and_per_model_thinking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            agent_dir = root / "pi-agent"
            agent_dir.mkdir()

            (agent_dir / "settings.json").write_text(
                json.dumps(
                    {
                        "enabledModels": [
                            "antigravity/gemini-4-neon",
                            "openai-codex/gpt-6.3-astra:high",
                            "opencode-go/deepseek-*",
                        ]
                    }
                ),
                encoding="utf-8",
            )
            (agent_dir / "models-store.json").write_text(
                json.dumps(
                    {
                        "antigravity": {
                            "models": [
                                {
                                    "id": "gemini-4-neon",
                                    "provider": "antigravity",
                                    "reasoning": True,
                                    "thinkingLevelMap": {
                                        "off": None,
                                        "minimal": None,
                                        "low": "low",
                                        "medium": "medium",
                                        "high": "high",
                                        "xhigh": "xhigh",
                                        "max": None,
                                    },
                                },
                                {
                                    "id": "claude-opus-5-5",
                                    "provider": "antigravity",
                                    "reasoning": True,
                                },
                            ]
                        },
                        "openai-codex": {
                            "models": [
                                {
                                    "id": "gpt-6.3-astra",
                                    "provider": "openai-codex",
                                    "reasoning": True,
                                    "thinkingLevelMap": {
                                        "off": None,
                                        "minimal": "low",
                                        "low": "low",
                                        "medium": "medium",
                                        "high": "high",
                                        "xhigh": "xhigh",
                                        "max": "max",
                                    },
                                }
                            ]
                        },
                        "opencode-go": {
                            "models": [
                                {
                                    "id": "deepseek-v4.1-flash",
                                    "provider": "opencode-go",
                                    "reasoning": True,
                                    "thinkingLevelMap": {
                                        "off": None,
                                        "minimal": None,
                                        "low": "low",
                                        "medium": None,
                                        "high": "high",
                                        "xhigh": None,
                                        "max": "max",
                                    },
                                },
                                {
                                    "id": "grok-4.7",
                                    "provider": "opencode-go",
                                    "reasoning": False,
                                },
                            ]
                        },
                    }
                ),
                encoding="utf-8",
            )

            cli_output = "\n".join(
                [
                    "provider         model                 context  max-out  thinking  images",
                    "antigravity      claude-opus-5-5       250K     128K     yes       yes",
                    "antigravity      gemini-4-neon         1.0M     65.5K    yes       yes",
                    "antigravity      gemini-4-hydrogen     1.0M     262.1K   yes       yes",
                    "openai-codex     gpt-6.3-astra         1M       128K     yes       yes",
                    "openai-codex     gpt-5.6-luna          272K     128K     yes       yes",
                    "opencode-go      deepseek-v4.1-flash   1.0M     384K     yes       yes",
                    "opencode-go      grok-4.7              500K     500K     no        yes",
                ]
            )

            prev_cache = server._MODELS_CACHE
            server._MODELS_CACHE = None
            with mock.patch.dict(os.environ, {"PI_CODING_AGENT_DIR": str(agent_dir)}), \
                 mock.patch.object(server.shutil, "which", return_value="/usr/bin/pi"), \
                 mock.patch.object(server, "run_cmd", return_value=cli_output):
                try:
                    res = server.list_available_models(repo)
                    self.assertTrue(res["scoped"])
                    # Strictly limited to enabledModels (defaults like gemini-4-hydrogen must NOT be re-injected)
                    self.assertEqual(
                        res["providers"],
                        {
                            "antigravity": ["gemini-4-neon"],
                            "openai-codex": ["gpt-6.3-astra"],
                            "opencode-go": ["deepseek-v4.1-flash"],
                        },
                    )
                    self.assertEqual(
                        res["model_thinking_levels"]["antigravity/gemini-4-neon"],
                        ["low", "medium", "high", "xhigh"],
                    )
                    self.assertEqual(
                        res["model_thinking_levels"]["openai-codex/gpt-6.3-astra"],
                        ["minimal", "low", "medium", "high", "xhigh", "max"],
                    )
                    self.assertEqual(
                        res["model_thinking_levels"]["opencode-go/deepseek-v4.1-flash"],
                        ["low", "high", "max"],
                    )

                    # Updating settings.json to empty enabledModels invalidates cache and exposes full pi --list-models
                    time.sleep(0.01)
                    (agent_dir / "settings.json").write_text(json.dumps({"enabledModels": []}), encoding="utf-8")
                    res_all = server.list_available_models(repo)
                    self.assertFalse(res_all["scoped"])
                    self.assertIn("claude-opus-5-5", res_all["providers"]["antigravity"])
                    self.assertEqual(res_all["model_thinking_levels"]["opencode-go/grok-4.7"], ["off"])
                finally:
                    server._MODELS_CACHE = prev_cache

    def test_overseer_lifecycle_wake_on_pm_grab_stay_awake_on_failure_and_sleep_only_on_release_and_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "demo-proj"
            (repo / "tools" / "orchestrator").mkdir(parents=True)
            orch_dir = repo / "Saved" / "Logs" / "orchestrator"
            ver_dir = orch_dir / "v0.9.0"
            ver_dir.mkdir(parents=True)
            (repo / ".git").mkdir(exist_ok=True)

            # Minimal stub pipeline.py so start_pipeline_run succeeds immediately
            stub_pipe = repo / "tools" / "orchestrator" / "pipeline.py"
            stub_pipe.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n", encoding="utf-8")

            # 1. Verify default models: Overseer = DeepSeek V4.1 Flash (opencode-go/deepseek-v4.1-flash), Remediator = higher-capable
            with mock.patch.dict(os.environ, {"WORKFLOW_DEFAULT_MODELS_FILE": str(root / "no-defaults.json")}, clear=False):
                ov_cfg, rem_cfg = server._resolve_overseer_models(repo, orch_dir, "v0.9.0")
                self.assertEqual(ov_cfg, {"provider": "opencode-go", "model": "deepseek-v4.1-flash", "thinking": "low"})
                self.assertEqual(rem_cfg, {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"})

                # 2. Starts sleeping before PM grabs a PR
                snap0 = server.get_overseer_snapshot("demo-proj", repo, orch_dir, "v0.9.0")
                self.assertEqual(snap0["status"], "sleeping")

                # 3. Starting pipeline (PM grabs PR #42) wakes Overseer automatically
                st_code, start_resp = server.start_pipeline_run(
                    project_dir=repo,
                    orch_dir=orch_dir,
                    version="v0.9.0",
                    branch="v0.9.0-spec",
                    pr_number=42,
                    head_sha="abc1234",
                    overrides={},
                )
                self.assertEqual(st_code, server.HTTPStatus.OK)
                self.assertTrue(start_resp["started"])

                snap_awake = server.get_overseer_snapshot("demo-proj", repo, orch_dir, "v0.9.0")
                self.assertEqual(snap_awake["status"], "awake")
                self.assertEqual(snap_awake["pr_number"], 42)
                self.assertEqual(snap_awake["woken_reason"], "product_manager_pr_grab")
                self.assertEqual(snap_awake["journal"][0]["type"], "wake")

                # 4. Stage failure keeps Overseer AWAKE and triggers deterministic anomaly detection
                cfg = server.MonitorConfig([repo], [])
                failed_state = {
                    "nodes": [
                        {"id": "PRODUCT-MANAGER", "status": "completed", "runs": [{"run_id": "pm1"}]},
                        {
                            "id": "SOFTWARE-ARCHITECT",
                            "status": "failed",
                            "exit_reason": "non_zero_exit",
                            "output_truncated": False,
                            "stopped_by_user": False,
                            "runs": [{"run_id": "sa1", "exit_code": 1}],
                        },
                        {"id": "RELEASE-LOCK", "status": "blocked", "runs": []},
                    ],
                    "automation": {"stages": {}},
                    "watchdog_health": {"healthy": True},
                    "alerts": [],
                    "pipeline_state": {"stages": {"RELEASE-LOCK": {"status": "pending"}}},
                }
                with mock.patch.object(server, "collect_state", return_value=failed_state):
                    evs = server.tick_overseer_watchers(cfg, now_ts=1000.0, spawn_turns=False)
                self.assertTrue(any(e["event"] == "anomaly_turn" for e in evs))
                anom_ev = next(e for e in evs if e["event"] == "anomaly_turn")
                self.assertEqual(anom_ev["trigger"], "anomaly:stage_failed")
                snap_after_fail = server.get_overseer_snapshot("demo-proj", repo, orch_dir, "v0.9.0")
                self.assertEqual(snap_after_fail["status"], "awake")
                self.assertFalse(snap_after_fail["release_lock_completed"])
                self.assertFalse(snap_after_fail["pr_merged_confirmed"])

                # 5. RELEASE-LOCK finished BUT GitHub PR NOT merged yet -> MUST STAY AWAKE & raise release_waiting_merge
                rel_done_state = {
                    "nodes": [
                        {"id": "PRODUCT-MANAGER", "status": "completed", "runs": [{"run_id": "pm1"}]},
                        {"id": "RELEASE-LOCK", "status": "completed", "runs": [{"run_id": "rel1"}]},
                    ],
                    "automation": {"stages": {}},
                    "watchdog_health": {"healthy": True},
                    "alerts": [],
                    "pipeline_state": {"stages": {"RELEASE-LOCK": {"status": "completed"}}},
                }
                with mock.patch.object(server, "collect_state", return_value=rel_done_state), \
                     mock.patch.object(
                         server,
                         "_check_pr_merged_status",
                         return_value={"checked": True, "merged": False, "state": "OPEN", "pr_number": 42},
                     ):
                    evs_wait = server.tick_overseer_watchers(cfg, now_ts=2000.0, spawn_turns=False)
                self.assertTrue(any(e["event"] == "anomaly_turn" and e["trigger"] == "anomaly:release_waiting_merge" for e in evs_wait))
                snap_wait = server.get_overseer_snapshot("demo-proj", repo, orch_dir, "v0.9.0")
                self.assertEqual(snap_wait["status"], "awake")
                self.assertTrue(snap_wait["release_lock_completed"])
                self.assertFalse(snap_wait["pr_merged_confirmed"])

                # 6. RELEASE-LOCK finished AND GitHub PR confirmed MERGED -> Overseer goes to SLEEP!
                with mock.patch.object(server, "collect_state", return_value=rel_done_state), \
                     mock.patch.object(
                         server,
                         "_check_pr_merged_status",
                         return_value={"checked": True, "merged": True, "state": "MERGED", "pr_number": 42, "merged_at": "2026-12-14T20:00:00Z"},
                     ):
                    evs_sleep = server.tick_overseer_watchers(cfg, now_ts=2100.0, spawn_turns=False)
                self.assertTrue(any(e["event"] == "sleep" for e in evs_sleep))
                snap_slept = server.get_overseer_snapshot("demo-proj", repo, orch_dir, "v0.9.0")
                self.assertEqual(snap_slept["status"], "sleeping")
                self.assertEqual(snap_slept["slept_reason"], "release_lock_completed_and_pr_merged")
                self.assertTrue(snap_slept["release_lock_completed"])
                self.assertTrue(snap_slept["pr_merged_confirmed"])

                # 7. Verdict parser & HTTP endpoints (/api/overseer and /api/overseer/action)
                v1, s1 = server._parse_overseer_verdict(
                    "### Overseer Report\n- **Verdict:** `DELEGATED`\n- **Observation:** Spawned higher-capable agent for merge conflict."
                )
                self.assertEqual(v1, "DELEGATED")
                self.assertIn("merge conflict", s1)

                prev_cfg = server.WorkflowHandler.config
                server.WorkflowHandler.config = cfg
                httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
                port = httpd.server_address[1]
                th = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
                th.start()
                try:
                    base = f"http://127.0.0.1:{port}"
                    index_html = urllib.request.urlopen(f"{base}/").read().decode("utf-8")
                    csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', index_html).group(1)

                    ov_get = json.loads(
                        urllib.request.urlopen(f"{base}/api/overseer?project=demo-proj&version=v0.9.0").read().decode("utf-8")
                    )
                    self.assertEqual(ov_get["status"], "sleeping")

                    req_wake = urllib.request.Request(
                        f"{base}/api/overseer/action",
                        data=json.dumps({"project": "demo-proj", "version": "v0.9.0", "action": "wake", "pr_number": 42}).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
                        method="POST",
                    )
                    with urllib.request.urlopen(req_wake) as resp:
                        body_wake = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body_wake["ok"])
                    self.assertEqual(body_wake["overseer"]["status"], "awake")

                    st_get = json.loads(
                        urllib.request.urlopen(f"{base}/api/state?project=demo-proj&version=v0.9.0&refresh=1").read().decode("utf-8")
                    )
                    self.assertEqual(st_get["overseer"]["status"], "awake")
                    self.assertEqual(st_get["overseer"]["model_cfg"]["model"], "deepseek-v4.1-flash")

                    act_get = json.loads(
                        urllib.request.urlopen(f"{base}/api/activity?project=demo-proj&version=v0.9.0").read().decode("utf-8")
                    )
                    self.assertIn("headline", act_get)
                    self.assertIn("summary", act_get)
                    self.assertEqual(act_get["overseer"]["badge"], "Watching (idle)")
                finally:
                    server._terminate_launched_procs(orch_dir, version="v0.9.0")
                    httpd.shutdown()
                    httpd.server_close()
                    server.WorkflowHandler.config = prev_cfg

    def test_activity_requires_current_process_ancestry_and_observed_overseer_commands(self) -> None:
        node = {"id": "ORCHESTRATOR", "kind": "pipeline", "role_key": "orchestrator", "status": "running",
                "live": {"pid": 50, "run_id": "this"}, "runs": [{"run_id": "this"}]}
        ov = {"busy": True, "pid": 60, "intervention_count": 3, "delegation_count": 1}
        state = {"project": {"name": "demo", "version": "v1"}, "nodes": [node], "overseer": ov}
        rows = [
            {"pid": 50, "ppid": 1, "args": "pi-profile orchestrator"},
            {"pid": 51, "ppid": 50, "args": "pytest"},
            {"pid": 55, "ppid": 1, "args": "pi-profile orchestrator demo v1 --stage ORCHESTRATOR"},
            {"pid": 56, "ppid": 55, "args": "git merge FOREIGN"},
            {"pid": 60, "ppid": 1, "args": "pi-profile overseer"},
        ]
        act = server.build_pipeline_activity_summary(state, ps_rows=rows)
        self.assertNotIn("FOREIGN", str(act))
        self.assertEqual([s["pid"] for s in act["active_work"][0]["current_steps"]], ["51"])
        self.assertEqual(act["overseer"]["badge"], "Activity unknown")
        node["live"]["run_id"] = "old"
        rows.append({"pid": 61, "ppid": 60, "args": "git status"})
        act = server.build_pipeline_activity_summary(state, ps_rows=rows)
        self.assertEqual(act["active_work"][0]["current_steps"], [])
        self.assertTrue(act["overseer"]["is_read_only_inspection"])
        node.pop("live")
        ov.update(intervention_count=0, delegation_count=0)
        rows.append({"pid": 62, "ppid": 60, "args": "git merge ARCH-006"})
        act = server.build_pipeline_activity_summary(state, ps_rows=rows)
        self.assertIn("unknown", act["active_work"][0]["what_it_is_doing"])
        self.assertFalse(act["overseer"]["is_read_only_inspection"])
        self.assertEqual(act["overseer"]["badge"], "Intervening")
        self.assertIn("Merging", act["overseer"]["summary"])
        rows[-1]["args"] = "git merge-base HEAD main"
        act = server.build_pipeline_activity_summary(state, ps_rows=rows)
        self.assertEqual(act["overseer"]["badge"], "Activity unknown")

    def test_activity_counts_only_tickets_and_lists_all_gates(self) -> None:
        gates = ["STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART", "CODE-REVIEW", "RELEASE-LOCK"]
        nodes = [{"kind": "milestone", "id": g, "status": "blocked"} for g in gates]
        nodes.extend([{"kind": "pipeline", "id": "ORCHESTRATOR", "status": "running"},
                      {"kind": "ticket", "id": "ARCH-003", "status": "running"},
                      {"kind": "ticket", "id": "ARCH-009", "status": "blocked"}])
        act = server.build_pipeline_activity_summary({"nodes": nodes}, ps_rows=[])
        self.assertEqual(act["progress"]["total"], 2)
        self.assertEqual(act["progress"]["active_agents"], 2)
        self.assertEqual(act["progress"]["running"], 1)
        self.assertEqual(act["progress"]["blocked"], 1)
        self.assertIn("Parallel: STAGE1-GATES + REVIEW-DESIGN + REVIEW-ART → CODE-REVIEW → RELEASE-LOCK", act["up_next"][-1])

    def test_pipeline_activity_summary_translates_child_processes_and_overseer(self) -> None:
        state = {
            "project": {"id": "twom", "name": "the-winds-of-murim", "display_name": "zunsxl/the-winds-of-murim", "version": "v0.2.2"},
            "summary": {"total": 13, "completed": 9, "running": 1, "ready": 1, "blocked": 3, "failed": 0},
            "pipeline_state": {"runner_pid": 5000, "status": "running", "phase": "orchestrator"},
            "watchdog_health": {"healthy": True, "state": "RUNNING"},
            "alerts": ["2026-12-15T00:44:16Z WARN_PROBE_TIMEOUT probe=fs_walk ticket=ORCHESTRATOR"],
            "overseer": {
                "status": "intervening",
                "busy": True,
                "pid": 6000,
                "elapsed_sec": 45,
                "active_trigger": "anomaly:watchdog_alert",
                "intervention_count": 0,
                "delegation_count": 0,
                "last_summary": "",
                "log_rel_path": "v0.2.2/overseer/current-turn.log",
            },
            "nodes": [
                {
                    "id": "ORCHESTRATOR",
                    "kind": "pipeline",
                    "title": "Execution Pipeline Handoff (v0.2.2)",
                    "owner": "Orchestrator",
                    "role_key": "orchestrator",
                    "branch": "v0.2.2-impl",
                    "status": "running",
                    "live": {"pid": 5000, "elapsed_sec": 125},
                    "runs": [{"rel_path": "v0.2.2/ORCHESTRATOR-test.log"}],
                },
                {"id": "ARCH-003", "kind": "ticket", "status": "completed", "substeps": [
                    {"id": "verify", "status": "completed"}, {"id": "gates", "status": "completed"},
                ]},
                {"id": "ARCH-009", "kind": "ticket", "status": "ready"},
                {"id": "ARCH-010", "kind": "ticket", "status": "blocked"},
                {"id": "RELEASE-LOCK", "kind": "milestone", "status": "blocked"},
            ],
        }
        ps_rows = [
            {"pid": 5000, "ppid": 1, "cpu": 0.1, "etime": "02:05", "args": "python3 tools/orchestrator/pipeline.py stage-start --stage ORCHESTRATOR"},
            {"pid": 5001, "ppid": 5000, "cpu": 2.0, "etime": "02:04", "args": "pi"},
            {"pid": 5002, "ppid": 5001, "cpu": 3.5, "etime": "00:30", "args": "/bin/bash -c rm -rf ../twom-ARCH-003 && git worktree add ../twom-ARCH-003 v0.2.2-impl-ARCH-003 && git -C ../twom-ARCH-003 lfs pull"},
            {"pid": 6000, "ppid": 1, "cpu": 0.5, "etime": "00:45", "args": "node pi-profile overseer"},
            {"pid": 6001, "ppid": 6000, "cpu": 1.0, "etime": "00:10", "args": "git status --porcelain=v1 -b"},
        ]

        act = server.build_pipeline_activity_summary(state, ps_rows=ps_rows)
        self.assertEqual(act["tone"], "running")
        self.assertIn("ORCHESTRATOR", act["headline"])
        self.assertEqual(len(act["active_work"]), 1)
        self.assertIn("Rebuilding git worktree for ARCH-003", act["active_work"][0]["what_it_is_doing"])
        self.assertIn("v0.2.2-impl-ARCH-003", act["active_work"][0]["what_it_is_doing"])
        self.assertIn("Git LFS", act["active_work"][0]["what_it_is_doing"])
        self.assertEqual(act["overseer"]["badge"], "Inspecting (read-only)")
        self.assertTrue(act["overseer"]["is_read_only_inspection"])
        self.assertIn("read-only", act["overseer"]["current_steps"][0]["summary"].lower())
        # Benign fs_walk timeout should not spam blockers
        self.assertEqual(act["blockers"], [])

    def test_parse_dispatch_log_supersedes_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orch_dir = Path(tmp) / "Saved" / "Logs" / "orchestrator"
            ver_dir = orch_dir / "v0.2.2"
            ver_dir.mkdir(parents=True, exist_ok=True)
            log_path = ver_dir / "REM1-IMP-LAYOUT-20261215-104331.log"
            log_path.write_text(
                "\n".join(
                    [
                        "=== ORCHESTRATOR CHILD DISPATCH ===",
                        "Ticket ID:    REM1-IMP-LAYOUT",
                        "Run ID:       REM1-IMP-LAYOUT-20261215-104331-0fef",
                        "Attempt:      1",
                        "Caused By:    REVIEW-DESIGN",
                        "Downstream Owner: REM1-TA-WORLD-VISUALS",
                        "Supersedes:   REM1-IMP-CORE-LAYOUT, REM1-IMP-LEGACY, REM1-IMP-LAYOUT",
                        "Branch:       v0.2.2-impl-REM1-IMP-LAYOUT",
                        "Base SHA:     6a34f2c3ed32670a8460894560bd5eb7ea6cc788",
                        "Dispatch UTC: 2026-12-15T10:43:31Z",
                        "===================================",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            meta = server.parse_log_metadata(log_path, orch_dir)
            self.assertEqual(meta["supersedes"], ["REM1-IMP-CORE-LAYOUT", "REM1-IMP-LEGACY"])

    def test_filter_superseded_remediation_tickets_explicit_and_inferred(self) -> None:
        nodes = [
            {"id": "REVIEW-DESIGN", "kind": "milestone", "status": "completed"},
            {"id": "ARCH-001", "kind": "ticket", "status": "failed", "role_key": "implementer", "runs": []},
            {
                "id": "REM1-IMP-EXPLICIT-OLD",
                "kind": "ticket",
                "status": "failed",
                "role_key": "implementer",
                "runs": [{"exit_code": 1, "completed_utc": "2026-12-15T10:00:00Z", "rel_path": "v0.2.2/old.log"}],
            },
            {
                "id": "REM1-IMP-EXPLICIT-NEW",
                "kind": "ticket",
                "status": "running",
                "role_key": "implementer",
                "runs": [{"supersedes": ["REM1-IMP-EXPLICIT-OLD", "ARCH-001"]}],
            },
            {
                "id": "REM1-IMP-CORE-LAYOUT",
                "kind": "ticket",
                "status": "failed",
                "role_key": "implementer",
                "attached_to": "REVIEW-DESIGN",
                "downstream_owner": "REM1-TA-WORLD-VISUALS",
                "worktree": "",
                "live": None,
                "git": {"worktree_status": "absent"},
                "runs": [
                    {
                        "caused_by": "REVIEW-DESIGN",
                        "downstream_owner": "REM1-TA-WORLD-VISUALS",
                        "base_sha": "6a34f2c3",
                        "dispatch_utc": "2026-12-15T10:20:23Z",
                        "completed_utc": "2026-12-15T10:40:46Z",
                        "exit_code": -15,
                        "rel_path": "v0.2.2/REM1-IMP-CORE-LAYOUT.log",
                    }
                ],
            },
            {
                "id": "REM1-IMP-LAYOUT",
                "kind": "ticket",
                "status": "merged",
                "role_key": "implementer",
                "attached_to": "REVIEW-DESIGN",
                "downstream_owner": "REM1-TA-WORLD-VISUALS",
                "runs": [
                    {
                        "caused_by": "REVIEW-DESIGN",
                        "downstream_owner": "REM1-TA-WORLD-VISUALS",
                        "base_sha": "6a34f2c3",
                        "dispatch_utc": "2026-12-15T10:43:31Z",
                        "completed_utc": "2026-12-15T11:05:00Z",
                        "exit_code": 0,
                    }
                ],
            },
            {
                "id": "REM1-IMP-UNREPLACED",
                "kind": "ticket",
                "status": "failed",
                "role_key": "implementer",
                "attached_to": "CODE-REVIEW",
                "downstream_owner": "",
                "worktree": "",
                "live": None,
                "git": {"worktree_status": "absent"},
                "runs": [
                    {
                        "caused_by": "CODE-REVIEW",
                        "downstream_owner": "",
                        "base_sha": "deadbeef",
                        "dispatch_utc": "2026-12-15T12:00:00Z",
                        "completed_utc": "2026-12-15T12:10:00Z",
                        "exit_code": 1,
                    }
                ],
            },
        ]
        edges = [
            {"from": "REVIEW-DESIGN", "to": "REM1-IMP-CORE-LAYOUT"},
            {"from": "REVIEW-DESIGN", "to": "REM1-IMP-LAYOUT"},
            {"from": "REM1-IMP-EXPLICIT-OLD", "to": "REM1-IMP-EXPLICIT-NEW"},
        ]
        status_map = {n["id"]: n["status"] for n in nodes}

        kept_nodes, kept_edges, superseded = server._filter_superseded_remediation_tickets(nodes, edges, status_map)
        kept_ids = {n["id"] for n in kept_nodes}
        sup_by_id = {s["id"]: s for s in superseded}

        self.assertNotIn("REM1-IMP-EXPLICIT-OLD", kept_ids)
        self.assertNotIn("REM1-IMP-CORE-LAYOUT", kept_ids)
        self.assertIn("REM1-IMP-EXPLICIT-NEW", kept_ids)
        self.assertIn("REM1-IMP-LAYOUT", kept_ids)
        self.assertIn("REM1-IMP-UNREPLACED", kept_ids)
        # Spec tickets are never hidden even if referenced in Supersedes
        self.assertIn("ARCH-001", kept_ids)

        self.assertEqual(sup_by_id["REM1-IMP-EXPLICIT-OLD"]["reason"], "explicit_supersedes")
        self.assertEqual(sup_by_id["REM1-IMP-EXPLICIT-OLD"]["superseded_by"], ["REM1-IMP-EXPLICIT-NEW"])
        self.assertEqual(sup_by_id["REM1-IMP-CORE-LAYOUT"]["reason"], "inferred_split_merged")
        self.assertEqual(sup_by_id["REM1-IMP-CORE-LAYOUT"]["superseded_by"], ["REM1-IMP-LAYOUT"])

        self.assertEqual(kept_edges, [{"from": "REVIEW-DESIGN", "to": "REM1-IMP-LAYOUT"}])
        self.assertNotIn("REM1-IMP-CORE-LAYOUT", status_map)
        self.assertNotIn("REM1-IMP-EXPLICIT-OLD", status_map)

    def test_discover_projects_skips_linked_git_worktrees(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            main_repo = root / "my-game"
            main_repo.mkdir()
            subprocess.run(["git", "-C", str(main_repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(main_repo), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(main_repo), "config", "user.email", "test@example.com"], check=True)
            (main_repo / "tools" / "orchestrator").mkdir(parents=True)
            (main_repo / "tools" / "orchestrator" / "watchdog.py").write_text("# wd\n", encoding="utf-8")
            (main_repo / ".workflow-monitor").write_text('{"enabled": true}\n', encoding="utf-8")
            subprocess.run(["git", "-C", str(main_repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(main_repo), "commit", "-q", "-m", "init"], check=True)
            wt_dir = root / "my-game-ARCH-001"
            subprocess.run(["git", "-C", str(main_repo), "worktree", "add", "-q", "-b", "v0.1.0-impl-ARCH-001", str(wt_dir)], check=True)

            self.assertTrue(server._is_linked_git_worktree(wt_dir))
            self.assertFalse(server._is_linked_git_worktree(main_repo))
            projects = server.discover_projects([], [root])
            self.assertEqual([p["id"] for p in projects], ["my-game"])

    def test_alerts_continuation_stripping_executor_error_and_api_hardening(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "hardened-repo"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver = orch / "v0.8.0"
            ver.mkdir(parents=True)
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "v0.8.0-technical-spec.md").write_text(
                "## Implementation Tickets\n"
                "| ID | Title | Owner | Scope | Depends On |\n"
                "| --- | --- | --- | --- | --- |\n"
                "| ARCH-001 | Core | Implementer | a | None |\n",
                encoding="utf-8",
            )
            (repo / ".git").mkdir(exist_ok=True)
            # Write alerts.log containing a huge 200KB indented GIT_STATUS continuation line
            (orch / "alerts.log").write_text(
                "2026-12-15T10:00:00Z PRE_KILL_DIAGNOSTICS ticket=ARCH-001 reason=STALL\n"
                + "  GIT_STATUS: " + ("M file.uasset | " * 15000) + "\n"
                + "  PROC pid=123 ppid=1 cmd=python\n"
                + "2026-12-15T10:01:00Z WARN_PROBE_TIMEOUT probe=fs_walk ticket=ORCHESTRATOR\n",
                encoding="utf-8",
            )
            # Silent exit_code=0 executor error log must be detected as failed (not completed)
            (ver / "ARCH-001-20261215-100000.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID: ARCH-001\nRun ID: ARCH-001-r1\nDispatch UTC: 2026-12-15T10:00:00Z\n"
                "===================================\n"
                "⚠ agent executor error: mediaresolve: request inline media budget exceeded\n"
                "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-15T10:00:10Z ===\n",
                encoding="utf-8",
            )
            # Prose mentioning MAX_TOKENS constant in code must NOT false-trigger OUTPUT_TRUNCATED_RE
            self.assertIsNone(server.OUTPUT_TRUNCATED_RE.search("const MAX_TOKENS = 8192; // max_output_tokens config"))
            self.assertIsNotNone(server.OUTPUT_TRUNCATED_RE.search("finish_reason: MAX_TOKENS"))

            st = server.collect_state(repo, "hardened-repo", [], requested_version="v0.8.0", fresh=True)
            self.assertTrue(all(len(a) <= 280 for a in st["alerts"]))
            self.assertFalse(any("GIT_STATUS:" in a for a in st["alerts"]))
            arch1 = next(n for n in st["nodes"] if n["id"] == "ARCH-001")
            self.assertEqual(arch1["status"], "failed")
            self.assertEqual(arch1["exit_reason"], "executor_error")

            # Remote/uncloned project must NEVER resolve files relative to server CWD
            handler = object.__new__(server.WorkflowHandler)
            handler.config = mock.Mock()
            handler.config.resolve_project.return_value = (
                {"id": "remote-repo", "local_cloned": False, "orch_dir": ""},
                [{"id": "remote-repo", "local_cloned": False, "orch_dir": ""}],
            )
            self.assertIsNone(handler._resolve_orch_file("remote-repo", "server.py"))

            # stop_pipeline_run handles TimeoutExpired without crashing
            pipe = repo / "tools" / "orchestrator" / "pipeline.py"
            pipe.parent.mkdir(parents=True)
            pipe.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            with mock.patch.object(server.subprocess, "run", side_effect=subprocess.TimeoutExpired("pipeline.py", 20)):
                code, resp = server.stop_pipeline_run(repo, "v0.8.0", orch_dir=orch)
            self.assertEqual(code, server.HTTPStatus.INTERNAL_SERVER_ERROR)
            self.assertIn("timed out", resp["error"].lower())

    def test_antigravity_quota_bars_never_reads_oauth_token_or_calls_cloudcode(self) -> None:
        server._AGY_LAST_GOOD_BARS = None
        # 1. When agy CLI is installed and fails, never call urllib.request.urlopen (no direct OAuth fallback)
        fake_fail = mock.Mock(returncode=1, stdout="", stderr="not logged in")
        with (
            mock.patch.object(server, "_find_agy_cli", return_value="/usr/local/bin/agy"),
            mock.patch.object(server.subprocess, "run", return_value=fake_fail),
            mock.patch.object(server.urllib.request, "urlopen", side_effect=AssertionError("OAuth fallback must not exist")),
        ):
            bars = server._fetch_antigravity_quota_bars()
        self.assertEqual(len(bars), 1)
        self.assertEqual(bars[0]["status"], "error")
        self.assertIn("agy", bars[0]["error"].lower())

        # 2. When agy CLI succeeds then transiently fails, stale-good cache is returned without OAuth calls
        sample_out = "Gemini Models\tWeekly Limit Remaining\t80%\t2026-12-20T00:00:00Z\n"
        with (
            mock.patch.object(server, "_find_agy_cli", return_value="/usr/local/bin/agy"),
            mock.patch.object(server.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=sample_out, stderr="")),
        ):
            ok_bars = server._fetch_antigravity_quota_bars()
        self.assertEqual(len(ok_bars), 1)
        with (
            mock.patch.object(server, "_find_agy_cli", return_value="/usr/local/bin/agy"),
            mock.patch.object(server.subprocess, "run", side_effect=subprocess.TimeoutExpired("agy", 8)),
            mock.patch.object(server.urllib.request, "urlopen", side_effect=AssertionError("OAuth fallback must not exist")),
        ):
            cached_bars = server._fetch_antigravity_quota_bars()
        self.assertEqual(len(cached_bars), 1)
        self.assertEqual(cached_bars[0]["status"], "ok")
        self.assertIn("cached", cached_bars[0]["detail"])

        # 3. When agy CLI is not installed, return empty list cleanly
        server._AGY_LAST_GOOD_BARS = None
        with mock.patch.object(server, "_find_agy_cli", return_value=None):
            self.assertEqual(server._fetch_antigravity_quota_bars(), [])

    def test_collect_token_telemetry_aggregates_workers_overseer_and_pm_chat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            orch = Path(td)
            usage_dir = orch / "v0.3.0" / "usage"
            ov_dir = orch / "v0.3.0" / "overseer"
            pm_dir = orch / "pm-chat"
            usage_dir.mkdir(parents=True)
            ov_dir.mkdir(parents=True)
            pm_dir.mkdir(parents=True)

            (usage_dir / "ARCH-001-r1.usage.json").write_text(json.dumps({
                "ticket_id": "ARCH-001", "run_id": "ARCH-001-r1", "provider": "antigravity",
                "model": "gemini-4-hydrogen", "thinking": "high", "exit_code": 0, "exit_reason": "",
                "input": 20000, "output": 2000, "cache_read": 80000, "cache_write": 0,
                "total_tokens": 102000, "cost_usd": 0.12, "max_context_tokens": 50000, "calls": 5, "turns": 5,
            }), encoding="utf-8")
            (usage_dir / "ARCH-001-r0.usage.json").write_text(json.dumps({
                "ticket_id": "ARCH-001", "run_id": "ARCH-001-r0", "provider": "antigravity",
                "model": "gemini-4-hydrogen", "thinking": "high", "exit_code": -15, "exit_reason": "stall_timeout",
                "input": 10000, "output": 500, "cache_read": 0, "cache_write": 0,
                "total_tokens": 10500, "cost_usd": 0.03, "max_context_tokens": 10000, "calls": 1, "turns": 1,
            }), encoding="utf-8")
            (ov_dir / "session-20261215-010000.jsonl").write_text(
                "\n".join([
                    json.dumps({"type": "message", "message": {"role": "user", "content": "turn 1"}}),
                    json.dumps({"type": "message", "message": {"role": "assistant", "provider": "opencode-go", "model": "deepseek-v4.1-flash",
                                "usage": {"input": 1000, "output": 200, "cacheRead": 9000, "cacheWrite": 0, "totalTokens": 10200, "cost": {"total": 0.002}}}}),
                ]) + "\n",
                encoding="utf-8",
            )
            (pm_dir / "session-20261215-010000.jsonl").write_text(
                "\n".join([
                    json.dumps({"type": "message", "message": {"role": "user", "content": "hi"}}),
                    json.dumps({"type": "message", "message": {"role": "assistant", "provider": "antigravity", "model": "gemini-4-neon",
                                "usage": {"input": 500, "output": 100, "cacheRead": 500, "cacheWrite": 0, "totalTokens": 1100, "cost": {"total": 0.01}}}}),
                ]) + "\n",
                encoding="utf-8",
            )

            tel = server.collect_token_telemetry(orch, "v0.3.0")
            self.assertEqual(tel["totals"]["total_tokens"], 123800)
            self.assertEqual(tel["totals"]["wasted_tokens"], 10500)
            self.assertAlmostEqual(tel["totals"]["wasted_cost_usd"], 0.03, places=5)
            self.assertAlmostEqual(tel["totals"]["cost_usd"], 0.162, places=5)
            self.assertEqual(tel["by_source"]["overseer"]["first_call_cache_hit_pct"], 90.0)
            self.assertEqual(tel["by_source"]["workers"]["runs"], 2)
            self.assertEqual(tel["by_source"]["pm_chat"]["total_tokens"], 1100)

    def test_pm_chat_consistent_system_prompt_no_skills_and_session_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            (repo / "agents").mkdir(parents=True)
            (repo / "agents" / "product-manager.md").write_text("# PM\n", encoding="utf-8")
            captured_cmds: list[list[str]] = []

            def fake_popen(cmd, *args, stdout, **kwargs):
                captured_cmds.append(list(cmd))
                # create session file on disk so turn 2 detects it
                if "--session" in cmd:
                    sp = Path(cmd[cmd.index("--session") + 1])
                    sp.parent.mkdir(parents=True, exist_ok=True)
                    sp.write_text('{"type":"session"}\n', encoding="utf-8")
                stdout.write("PM reply ok\n")
                return mock.Mock(pid=999991, wait=mock.Mock(return_value=0))

            with (
                mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen),
                mock.patch.object(server, "PM_CHAT_SESSION_MAX_TURNS", 2),
            ):
                for idx in range(3):
                    code, _ = server.send_pm_chat_message("pm-proj", repo, orch, f"hello {idx}")
                    self.assertEqual(code, server.HTTPStatus.OK)
                    for _ in range(100):
                        if not server.get_pm_chat_state("pm-proj", repo, orch)["busy"]:
                            break
                        time.sleep(0.01)

            self.assertEqual(len(captured_cmds), 3)
            # Every turn passes --no-skills and identical --append-system-prompt (fixes Turn 2 cache bust & Look-Lock drop)
            for cmd in captured_cmds:
                self.assertIn("--no-skills", cmd)
                self.assertIn("--append-system-prompt", cmd)
            sys0 = captured_cmds[0][captured_cmds[0].index("--append-system-prompt") + 1]
            sys1 = captured_cmds[1][captured_cmds[1].index("--append-system-prompt") + 1]
            self.assertEqual(sys0, sys1)
            # Turn 3 rotated to a new session after hitting PM_CHAT_SESSION_MAX_TURNS=2
            sess0 = captured_cmds[0][captured_cmds[0].index("--session") + 1]
            sess1 = captured_cmds[1][captured_cmds[1].index("--session") + 1]
            sess2 = captured_cmds[2][captured_cmds[2].index("--session") + 1]
            self.assertEqual(sess0, sess1)
            self.assertNotEqual(sess1, sess2)
            self.assertIn("Prior conversation recap", captured_cmds[2][-1])

    def test_audit_run_concurrency_guard_blocks_duplicate_launch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "agents").mkdir(parents=True)
            (repo / "agents" / "art-auditor.md").write_text("# Art Auditor\n", encoding="utf-8")
            release = threading.Event()

            def slow_wait(timeout=None):
                release.wait(2)
                return 0

            with (
                mock.patch.object(server.shutil, "which", return_value="/usr/bin/pi-profile"),
                mock.patch.object(server.subprocess, "Popen", return_value=mock.Mock(pid=os.getpid(), wait=slow_wait)),
                mock.patch.object(server, "pid_alive", return_value=True),
            ):
                try:
                    c1, r1 = server.start_audit_run(repo, None, "art-audit")
                    self.assertEqual(c1, server.HTTPStatus.OK)
                    c2, r2 = server.start_audit_run(repo, None, "art-audit")
                    self.assertEqual(c2, server.HTTPStatus.CONFLICT)
                finally:
                    release.set()
                    time.sleep(0.05)

    def test_infer_next_plan_version_from_tags_specs_and_plan_header(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "plan-ver-repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "v0.2.2-technical-spec.md").write_text("# Spec\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
            subprocess.run(["git", "-C", str(repo), "tag", "v0.2.3"], check=True)

            # No version in plan -> increments highest existing tag v0.2.3 -> v0.2.4
            self.assertEqual(server._infer_next_plan_version(repo, "# Refactor combat input\n"), "v0.2.4")
            # Unused explicit version in plan header -> uses it
            self.assertEqual(server._infer_next_plan_version(repo, "# Plan for v0.3.0\n"), "v0.3.0")
            # Already-taken version in plan header -> falls back to next unused semver v0.2.4
            self.assertEqual(server._infer_next_plan_version(repo, "# Follow-up from v0.2.2\n"), "v0.2.4")

    def test_plan_upload_triggers_software_architect_finalizes_pr_and_notifies_pm_watcher(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare = root / "origin.git"
            repo = root / "demo-repo"
            orch = repo / "Saved" / "Logs" / "orchestrator"
            orch.mkdir(parents=True)
            subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)
            (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
            subprocess.run(["git", "-C", str(repo), "push", "-q", "-u", "origin", "main"], check=True)

            prof_dir = repo / ".pi" / "profiles"
            prof_dir.mkdir(parents=True)
            (prof_dir / "software-architect.json").write_text(
                json.dumps({"instructions": "Act as Software Architect."}),
                encoding="utf-8",
            )

            captured_cmd: list[str] = []
            captured_cwd: list[str] = []
            pr_refresh_calls: list[bool] = []
            auto_start_calls: list[bool] = []

            real_popen = subprocess.Popen

            def fake_popen(cmd, cwd=None, stdout=None, **kwargs):
                if not cmd or cmd[0] not in ("pi-profile", "pi"):
                    return real_popen(cmd, cwd=cwd, stdout=stdout, **kwargs)
                captured_cmd.extend(cmd)
                captured_cwd.append(str(cwd or ""))
                # Simulate Software Architect writing docs/specs/v0.1.0-technical-spec.md in the worktree
                wt = Path(str(cwd))
                spec_f = wt / "docs" / "specs" / "v0.1.0-technical-spec.md"
                spec_f.parent.mkdir(parents=True, exist_ok=True)
                spec_f.write_text("# Technical Spec v0.1.0\n\n## Implementation Tickets\n", encoding="utf-8")
                if stdout is not None and hasattr(stdout, "write"):
                    stdout.write("Generated docs/specs/v0.1.0-technical-spec.md\n")
                return mock.Mock(pid=os.getpid(), wait=lambda timeout=None: 0)

            def fake_finalize(project_dir, wt_path, version, branch, base_branch, filename):
                # Verify real file was written in isolated worktree and NOT product spec
                self.assertTrue((wt_path / "docs" / "specs" / f"{version}-technical-spec.md").is_file())
                self.assertFalse((wt_path / "docs" / "specs" / f"{version}.md").is_file())
                return True, 77, "https://github.com/org/demo-repo/pull/77", ""

            fake_cfg = mock.Mock()
            with (
                mock.patch.object(server.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"),
                mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen),
                mock.patch.object(server, "_finalize_plan_pr", side_effect=fake_finalize),
                mock.patch.object(
                    server,
                    "fetch_github_spec_prs",
                    side_effect=lambda *a, **kw: pr_refresh_calls.append(bool(kw.get("force_refresh"))) or {"prs": []},
                ),
                mock.patch.object(
                    server,
                    "check_and_auto_start_new_prs",
                    side_effect=lambda *a, **kw: auto_start_calls.append(bool(kw.get("force_refresh"))) or [],
                ),
            ):
                # Validation checks first
                c_empty, _ = server.start_plan_to_tech_spec(fake_cfg, "demo-repo", repo, orch, "plan.md", "   ")
                self.assertEqual(c_empty, server.HTTPStatus.BAD_REQUEST)
                c_badv, _ = server.start_plan_to_tech_spec(fake_cfg, "demo-repo", repo, orch, "plan.md", "# Plan", version="bad")
                self.assertEqual(c_badv, server.HTTPStatus.BAD_REQUEST)

                # Launch valid plan upload
                code, resp = server.start_plan_to_tech_spec(
                    config=fake_cfg,
                    project_id="demo-repo",
                    project_dir=repo,
                    orch_dir=orch,
                    filename="plan.md",
                    content="# My Plan\nBuild modular inventory.\n",
                    version="",
                    provider="openai-codex",
                    model="gpt-6.3-astra",
                    thinking="medium",
                )
                self.assertEqual(code, server.HTTPStatus.OK)
                self.assertEqual(resp["run"]["version"], "v0.1.0")
                self.assertEqual(resp["run"]["branch"], "v0.1.0-spec")

                # Wait for background worker to finish
                deadline = time.time() + 10.0
                final_status = resp
                while time.time() < deadline:
                    final_status = server.get_plan_upload_status("demo-repo", repo, orch)
                    if not final_status["busy"]:
                        break
                    time.sleep(0.05)

                self.assertFalse(final_status["busy"])
                self.assertEqual(final_status["run"]["status"], "completed")
                self.assertEqual(final_status["run"]["pr_number"], 77)
                self.assertEqual(final_status["run"]["pr_url"], "https://github.com/org/demo-repo/pull/77")

                # Verify pi-profile software-architect invoked with selected provider/model/thinking
                self.assertEqual(captured_cmd[:2], ["pi-profile", "software-architect"])
                self.assertEqual(captured_cmd[captured_cmd.index("--provider") + 1], "openai-codex")
                self.assertEqual(captured_cmd[captured_cmd.index("--model") + 1], "gpt-6.3-astra")
                self.assertEqual(captured_cmd[captured_cmd.index("--thinking") + 1], "medium")
                # Verify isolated worktree was used and cleaned up afterwards
                self.assertTrue(captured_cwd and captured_cwd[0] != str(repo))
                self.assertFalse(Path(captured_cwd[0]).exists())
                # Verify PR cache refresh & PM auto-start watcher were triggered
                self.assertTrue(pr_refresh_calls and pr_refresh_calls[0])
                self.assertTrue(auto_start_calls and auto_start_calls[0])

            with server._PLAN_UPLOAD_LOCK:
                server._PLAN_UPLOAD_ACTIVE.pop("demo-repo", None)


if __name__ == "__main__":
    unittest.main()
