#!/usr/bin/env python3
"""Tests for the Persistence pipeline engine and HTTP endpoints (Stage 1: Codex Persistent Exec)."""

from __future__ import annotations

import json
import os
import stat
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

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "orchestrator") not in sys.path:
    sys.path.insert(0, str(ROOT / "orchestrator"))

import persistence_pipeline  # noqa: E402
import server  # noqa: E402


def _make_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class TestPersistencePipelineStage1(unittest.TestCase):
    def test_structured_prompt_and_version_manifest_bumping(self) -> None:
        prompt = persistence_pipeline.build_codex_persistent_prompt(
            "Refactor auth middleware\nTime budget: 90m",
            plan_filename="plan.md",
        )
        self.assertIn("<goal>", prompt)
        self.assertIn("Refactor auth middleware", prompt)
        self.assertNotIn("You have a 60-minute time budget", prompt)
        self.assertIn("Do NOT run `git commit`", prompt)
        self.assertIn("<final_report>", prompt)
        self.assertEqual(persistence_pipeline.parse_prompt_time_budget_minutes("Time budget: 90m"), 90)
        self.assertEqual(persistence_pipeline.parse_prompt_time_budget_minutes("Duration: 2 hours"), 120)
        self.assertIsNone(persistence_pipeline.parse_prompt_time_budget_minutes("Refactor auth middleware"))

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "package.json").write_text('{\n  "name": "demo",\n  "version": "1.2.3"\n}\n', encoding="utf-8")
            (repo / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "1.2.3"\n', encoding="utf-8")
            (repo / "Cargo.toml").write_text('[package]\nname = "demo"\nversion = "9.9.9"\n', encoding="utf-8")
            (repo / "VERSION").write_text("v1.2.3\n", encoding="utf-8")

            bumped = persistence_pipeline.bump_matching_version_manifests(repo, "1.2.3", "1.2.4")
            self.assertEqual(sorted(bumped), ["VERSION", "package.json", "pyproject.toml"])
            self.assertIn('"version": "1.2.4"', (repo / "package.json").read_text(encoding="utf-8"))
            self.assertIn('version = "1.2.4"', (repo / "pyproject.toml").read_text(encoding="utf-8"))
            self.assertEqual((repo / "VERSION").read_text(encoding="utf-8"), "v1.2.4\n")
            self.assertIn('version = "9.9.9"', (repo / "Cargo.toml").read_text(encoding="utf-8"))

    def test_stage1_validation_execution_stop_and_reset_over_http(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base_dir = Path(td)
            repo = base_dir / "demo-repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            (repo / ".orchestrator").mkdir()

            skill_dir = base_dir / "fake-skill"
            args_capture = base_dir / "captured-args.txt"
            _make_executable(
                skill_dir / "scripts" / "run-codex.sh",
                f"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$@" > "{args_capture}"
LOG_DIR=""
EFFORT=""
THREADS=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --log-dir) LOG_DIR="$2"; shift 2 ;;
    --effort) EFFORT="$2"; shift 2 ;;
    --threads) THREADS="$2"; shift 2 ;;
    *) shift ;;
  esac
done
mkdir -p "$LOG_DIR"
RAW_LOG="$LOG_DIR/run-test.log"
LAST_MSG="$LOG_DIR/run-test.last.md"
echo "session id: sess-abc123" > "$RAW_LOG"
echo "running with effort=$EFFORT threads=$THREADS" >> "$RAW_LOG"
echo "Completed task cleanly." > "$LAST_MSG"
echo "STATUS=ok"
echo "EXIT_CODE=0"
echo "ELAPSED_SECONDS=2"
echo "SESSION_ID=sess-abc123"
echo "RAW_LOG_FILE=$RAW_LOG"
echo "LAST_MESSAGE_FILE=$LAST_MSG"
echo "--- LAST MESSAGE ---"
cat "$LAST_MSG"
""",
            )
            _make_executable(
                skill_dir / "scripts" / "next-patch-version.sh",
                """#!/usr/bin/env bash
set -euo pipefail
echo "IN_GIT_REPO=true"
echo "HAS_GITHUB_REMOTE=false"
echo "DEFAULT_BRANCH="
echo "CURRENT_TAG="
echo "CURRENT_VERSION="
echo "NEXT_VERSION="
echo "NEXT_TAG="
echo "BRANCH_NAME="
echo "SOURCE=none"
""",
            )

            # Provide fast passing quality-gates, reviewers & release so Stage 1's mandatory auto-handoff to Orchestrator succeeds cleanly
            _make_executable(repo / "tools" / "verify-all.sh", "#!/usr/bin/env bash\necho PASS\n")
            fake_pi = base_dir / "fake-pi-stage1.sh"
            _make_executable(
                fake_pi,
                """#!/usr/bin/env bash
ROLE="$1"
if [[ "$ROLE" == "orchestrator" ]]; then
  echo '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"Build & release complete.\\nRELEASE_TAG: v0.0.1\\nRELEASE_URL: https://github.com/zunsxl/demo-repo/releases/tag/v0.0.1\\nVERDICT: PASS"}]}}'
  exit 0
fi
echo '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"VERDICT: PASS"}]}}'
exit 0
""",
            )
            prev_pi = os.environ.get("PERSISTENCE_PI_PROFILE_BIN")
            os.environ["PERSISTENCE_PI_PROFILE_BIN"] = str(fake_pi)
            prev_env = os.environ.get("CODEX_PERSISTENT_EXEC_SKILL_DIR")
            os.environ["CODEX_PERSISTENT_EXEC_SKILL_DIR"] = str(skill_dir)
            prev_lock = os.environ.get("CODEX_PERSISTENT_EXEC_LOCK_DIR")
            os.environ["CODEX_PERSISTENT_EXEC_LOCK_DIR"] = str(base_dir / "locks")
            prev_cfg = server.WorkflowHandler.config
            server.WorkflowHandler.config = server.MonitorConfig([repo], [])
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                proj, _ = server.WorkflowHandler.config.resolve_project(None)
                proj_id = proj["id"]

                # 1. GET state
                with urllib.request.urlopen(f"{base}/api/persistence/state?project={proj_id}", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    st = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(st["pipeline"]["id"], "persistence")
                self.assertEqual(st["pipeline"]["name"], "Persistence")
                self.assertEqual(st["config"]["default_thinking"], "persistent")
                self.assertEqual(st["config"]["default_threads"], 6)
                self.assertTrue(st["config"]["skill_available"])
                self.assertEqual(st["stage1"]["status"], "idle")
                self.assertNotIn("auto_orchestrate", st["settings"])

                def post_json(endpoint: str, payload: dict, csrf: str | None = server.CSRF_TOKEN) -> tuple[int, dict]:
                    headers = {"Content-Type": "application/json", "Origin": base}
                    if csrf is not None:
                        headers["X-CSRF-Token"] = csrf
                    req = urllib.request.Request(
                        f"{base}{endpoint}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5) as r:
                            return r.status, json.loads(r.read().decode("utf-8"))
                    except urllib.error.HTTPError as e:
                        return e.code, json.loads(e.read().decode("utf-8"))

                # 2. Missing CSRF rejected
                code, _ = post_json("/api/persistence/stage1/start", {"project": proj_id, "plan_content": "# Plan"}, csrf=None)
                self.assertEqual(code, 403)

                # 3. Validation errors
                code, body = post_json("/api/persistence/stage1/start", {"project": proj_id, "plan_content": "  ", "threads": 6})
                self.assertEqual(code, 400)
                self.assertIn("plan.md", body["error"].lower())

                code, body = post_json("/api/persistence/stage1/start", {"project": proj_id, "plan_content": "# Plan", "threads": 99})
                self.assertEqual(code, 400)
                self.assertIn("thread", body["error"].lower())

                # 4. Valid start with uploaded plan.md (time budget in plan: 45m -> hard timeout 50m)
                code, body = post_json(
                    "/api/persistence/stage1/start",
                    {
                        "project": proj_id,
                        "plan_filename": "feature-plan.md",
                        "plan_content": "# Feature Plan\nTime budget: 45m\nImplement health endpoint.\n",
                        "threads": 4,
                    },
                )
                self.assertEqual(code, 200)
                self.assertTrue(body["ok"])

                # Wait for Stage 1 AND its mandatory Orchestrator auto-handoff to complete
                deadline = time.time() + 10.0
                final_state = None
                while time.time() < deadline:
                    with urllib.request.urlopen(f"{base}/api/persistence/state?project={proj_id}", timeout=5) as resp:
                        final_state = json.loads(resp.read().decode("utf-8"))
                    if (
                        final_state["stage1"]["status"] in ("completed", "failed", "timeout", "stopped")
                        and final_state["stages"]["orchestrator"]["status"] in ("completed", "failed", "stopped")
                    ):
                        break
                    time.sleep(0.08)

                assert final_state is not None
                s1 = final_state["stage1"]
                self.assertEqual(s1["status"], "completed")
                self.assertEqual(s1["attempt"], 1)
                self.assertEqual(s1["plan_filename"], "feature-plan.md")
                self.assertEqual(s1["thinking"], "persistent")
                self.assertEqual(s1["threads"], 4)
                self.assertEqual(s1["sandbox"], "danger-full-access")
                self.assertEqual(s1["session_id"], "sess-abc123")
                self.assertIn("running with effort=persistent threads=4", s1["raw_log_tail"])
                self.assertIn("Completed task cleanly.", s1["last_message"])
                self.assertIn("no GitHub remote", s1["pr_skipped_reason"])
                # Mandatory auto-handoff ran Orchestrator -> Gates -> Art -> Code Review -> Release
                self.assertEqual(final_state["stages"]["orchestrator"]["status"], "completed")
                self.assertEqual(final_state["stages"]["quality-gates"]["verdict"], "PASS")
                self.assertEqual(final_state["stages"]["art-reviewer"]["verdict"], "PASS")
                self.assertEqual(final_state["stages"]["code-review"]["verdict"], "PASS")
                self.assertEqual(final_state["stages"]["release"]["status"], "completed")
                self.assertEqual(final_state["stages"]["release"]["verdict"], "PASS")
                self.assertEqual(final_state["stages"]["release"]["release_tag"], "v0.0.1")
                self.assertEqual(
                    final_state["stages"]["release"]["release_url"],
                    "https://github.com/zunsxl/demo-repo/releases/tag/v0.0.1",
                )

                captured = args_capture.read_text(encoding="utf-8")
                self.assertIn("--model\ngpt-6.3-astra\n", captured)
                self.assertIn("--effort\npersistent\n", captured)
                self.assertIn("--threads\n4\n", captured)
                self.assertIn("--sandbox\ndanger-full-access\n", captured)
                self.assertIn("--timeout\n50m\n", captured)

                # Stage 1 Resume works from saved plan without re-uploading and increments attempt to 2
                first_orch_run_id = final_state["stages"]["orchestrator"]["run_id"]
                code_res, _ = post_json(
                    "/api/persistence/stage/action",
                    {"project": proj_id, "stage_id": "codex-persistent-exec", "action": "resume"},
                )
                self.assertEqual(code_res, 200)
                deadline = time.time() + 10.0
                resumed_state = None
                while time.time() < deadline:
                    with urllib.request.urlopen(f"{base}/api/persistence/state?project={proj_id}", timeout=5) as resp:
                        resumed_state = json.loads(resp.read().decode("utf-8"))
                    if (
                        resumed_state["stage1"]["attempt"] == 2
                        and resumed_state["stage1"]["status"] == "completed"
                        and resumed_state["stages"]["orchestrator"]["run_id"] != first_orch_run_id
                        and resumed_state["stages"]["orchestrator"]["status"] == "completed"
                    ):
                        break
                    time.sleep(0.08)
                assert resumed_state is not None
                self.assertEqual(resumed_state["stage1"]["attempt"], 2)
                self.assertEqual(resumed_state["stage1"]["plan_filename"], "feature-plan.md")

                # Stage 1 override is rejected (Stage 1 is permanently fixed to gpt-6.3-astra / persistent)
                code_s1_ov, _ = post_json(
                    "/api/persistence/stage/override",
                    {"project": proj_id, "stage_id": "codex-persistent-exec", "provider": "antigravity", "model": "gemini-4-neon"},
                )
                self.assertEqual(code_s1_ov, 400)

                # Per-stage override endpoint works for Stages 2-5 and persists in state
                code, ov_body = post_json(
                    "/api/persistence/stage/override",
                    {
                        "project": proj_id,
                        "stage_id": "code-review",
                        "provider": "openai-codex",
                        "model": "gpt-5.4",
                        "thinking": "medium",
                    },
                )
                self.assertEqual(code, 200)
                self.assertEqual(ov_body["state"]["stages"]["code-review"]["provider"], "openai-codex")
                self.assertEqual(ov_body["state"]["stages"]["code-review"]["model"], "gpt-5.4")
                self.assertEqual(ov_body["state"]["stages"]["code-review"]["thinking"], "medium")
                self.assertEqual(ov_body["state"]["stages"]["code-review"]["model_source"], "custom")

                # 5. Reset returns to idle while preserving run history
                code, body = post_json("/api/persistence/stage1/reset", {"project": proj_id})
                self.assertEqual(code, 200)
                self.assertEqual(body["state"]["stage1"]["status"], "idle")
                self.assertGreaterEqual(len(body["state"]["stage1"]["runs"]), 2)

                # 6. Stop terminates an active long-running Stage 1 worker cleanly
                _make_executable(
                    skill_dir / "scripts" / "run-codex.sh",
                    """#!/usr/bin/env bash
set -euo pipefail
sleep 30
""",
                )
                code, _ = post_json(
                    "/api/persistence/stage1/start",
                    {"project": proj_id, "plan_filename": "long.md", "plan_content": "# Long running task", "threads": 6},
                )
                self.assertEqual(code, 200)
                # Duplicate start while running returns 409
                code_dup, _ = post_json(
                    "/api/persistence/stage1/start",
                    {"project": proj_id, "plan_filename": "second.md", "plan_content": "# Second task", "threads": 6},
                )
                self.assertEqual(code_dup, 409)

                code_stop, stop_body = post_json("/api/persistence/stage1/stop", {"project": proj_id})
                self.assertEqual(code_stop, 200)
                self.assertEqual(stop_body["state"]["stage1"]["status"], "stopped")
            finally:
                httpd.shutdown()
                httpd.server_close()
                server.WorkflowHandler.config = prev_cfg
                if prev_env is None:
                    os.environ.pop("CODEX_PERSISTENT_EXEC_SKILL_DIR", None)
                else:
                    os.environ["CODEX_PERSISTENT_EXEC_SKILL_DIR"] = prev_env
                if prev_pi is None:
                    os.environ.pop("PERSISTENCE_PI_PROFILE_BIN", None)
                else:
                    os.environ["PERSISTENCE_PI_PROFILE_BIN"] = prev_pi
                if prev_lock is None:
                    os.environ.pop("CODEX_PERSISTENT_EXEC_LOCK_DIR", None)
                else:
                    os.environ["CODEX_PERSISTENT_EXEC_LOCK_DIR"] = prev_lock

    def test_orchestrator_supervises_gates_art_code_and_spawns_remediation_on_issues(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base_dir = Path(td)
            repo = base_dir / "orch-demo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            (repo / ".orchestrator").mkdir()

            # Quality gate script fails until marker file `.gate-fixed` is created by Remediation
            gate_marker = repo / ".gate-fixed"
            _make_executable(
                repo / "tools" / "verify-all.sh",
                f"""#!/usr/bin/env bash
set -euo pipefail
if [[ ! -f "{gate_marker}" ]]; then
  echo "FAIL: missing .gate-fixed marker"
  exit 1
fi
echo "PASS: all deterministic quality gates green"
""",
            )

            # Fake pi-profile: art-reviewer always PASS; code-reviewer fails until `.code-fixed` exists; orchestrator runs Stage 6 Release
            code_marker = repo / ".code-fixed"
            fake_pi = base_dir / "fake-pi-profile.sh"
            _make_executable(
                fake_pi,
                f"""#!/usr/bin/env bash
set -euo pipefail
ROLE="$1"
if [[ "$ROLE" == "art-reviewer" ]]; then
  echo '{{"type":"message_end","message":{{"role":"assistant","content":[{{"type":"text","text":"Art check complete.\\nVERDICT: PASS"}}]}}}}'
  exit 0
fi
if [[ "$ROLE" == "code-reviewer" ]]; then
  if [[ ! -f "{code_marker}" ]]; then
    echo '{{"type":"message_end","message":{{"role":"assistant","content":[{{"type":"text","text":"Found bug: missing .code-fixed.\\nVERDICT: FAIL"}}]}}}}'
    exit 0
  fi
  echo '{{"type":"message_end","message":{{"role":"assistant","content":[{{"type":"text","text":"Code looks solid.\\nVERDICT: PASS"}}]}}}}'
  exit 0
fi
if [[ "$ROLE" == "orchestrator" ]]; then
  echo '{{"type":"message_end","message":{{"role":"assistant","content":[{{"type":"text","text":"Built artifacts and published GitHub Release.\\nRELEASE_TAG: v0.1.0\\nRELEASE_URL: https://github.com/zunsxl/orch-demo/releases/tag/v0.1.0\\nVERDICT: PASS"}}]}}}}'
  exit 0
fi
exit 1
""",
            )

            # Fake run-codex.sh used by Remediation: checks --sandbox danger-full-access and creates fix markers
            skill_dir = base_dir / "fake-skill"
            rem_sandbox_log = base_dir / "rem-sandbox.log"
            _make_executable(
                skill_dir / "scripts" / "run-codex.sh",
                f"""#!/usr/bin/env bash
set -euo pipefail
LOG_DIR=""
SANDBOX=""
PROMPT_FILE=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --log-dir) LOG_DIR="$2"; shift 2 ;;
    --sandbox) SANDBOX="$2"; shift 2 ;;
    --prompt-file) PROMPT_FILE="$2"; shift 2 ;;
    *) shift ;;
  esac
done
echo "$SANDBOX" >> "{rem_sandbox_log}"
mkdir -p "$LOG_DIR"
RAW_LOG="$LOG_DIR/run-rem.log"
LAST_MSG="$LOG_DIR/run-rem.last.md"
if grep -q "quality-gates" "$PROMPT_FILE"; then
  touch "{gate_marker}"
  echo "Fixed quality-gates issue" > "$LAST_MSG"
elif grep -q "code-review" "$PROMPT_FILE"; then
  touch "{code_marker}"
  echo "Fixed code-review issue" > "$LAST_MSG"
fi
echo "session id: rem-sess-1" > "$RAW_LOG"
echo "STATUS=ok"
echo "EXIT_CODE=0"
echo "ELAPSED_SECONDS=1"
echo "SESSION_ID=rem-sess-1"
echo "RAW_LOG_FILE=$RAW_LOG"
echo "LAST_MESSAGE_FILE=$LAST_MSG"
echo "--- LAST MESSAGE ---"
cat "$LAST_MSG"
""",
            )
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", "#!/usr/bin/env bash\necho IN_GIT_REPO=true\necho HAS_GITHUB_REMOTE=false\n")

            prev_skill = os.environ.get("CODEX_PERSISTENT_EXEC_SKILL_DIR")
            prev_pi = os.environ.get("PERSISTENCE_PI_PROFILE_BIN")
            prev_pers_def = os.environ.get("WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE")
            prev_lock = os.environ.get("CODEX_PERSISTENT_EXEC_LOCK_DIR")
            os.environ["CODEX_PERSISTENT_EXEC_SKILL_DIR"] = str(skill_dir)
            os.environ["PERSISTENCE_PI_PROFILE_BIN"] = str(fake_pi)
            os.environ["WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE"] = str(base_dir / "pers-defaults.json")
            os.environ["CODEX_PERSISTENT_EXEC_LOCK_DIR"] = str(base_dir / "locks")
            prev_cfg = server.WorkflowHandler.config
            server.WorkflowHandler.config = server.MonitorConfig([repo], [])
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                proj, _ = server.WorkflowHandler.config.resolve_project(None)
                proj_id = proj["id"]

                def post_json(endpoint: str, payload: dict) -> tuple[int, dict]:
                    req = urllib.request.Request(
                        f"{base}{endpoint}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json", "Origin": base, "X-CSRF-Token": server.CSRF_TOKEN},
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5) as r:
                            return r.status, json.loads(r.read().decode("utf-8"))
                    except urllib.error.HTTPError as e:
                        return e.code, json.loads(e.read().decode("utf-8"))

                # Release stage cannot be started manually before Gates, Art Reviewer, and Code Review pass
                code_premature, err_premature = post_json(
                    "/api/persistence/stage/action",
                    {"project": proj_id, "stage_id": "release", "action": "start"},
                )
                self.assertEqual(code_premature, 400)
                self.assertIn("verification stages pass", err_premature["error"])

                # Configure per-stage remediation pass counts on Stages 3, 4, 5 independently
                for sid, lim in (("quality-gates", 1), ("art-reviewer", 0), ("code-review", 3)):
                    c_set, set_body = post_json(
                        "/api/persistence/settings",
                        {"project": proj_id, "stage_id": sid, "remediation_passes": lim},
                    )
                    self.assertEqual(c_set, 200)
                    self.assertEqual(set_body["state"]["settings"]["stage_remediation_passes"][sid], lim)

                # Start Orchestrator (Stage 2) -> runs Gates (1 rem), Art (0 rem), Code (1 rem <= 3), then Stage 6 Release
                code, _ = post_json(
                    "/api/persistence/stage/action",
                    {"project": proj_id, "stage_id": "orchestrator", "action": "start"},
                )
                self.assertEqual(code, 200)

                deadline = time.time() + 15.0
                final_state = None
                while time.time() < deadline:
                    with urllib.request.urlopen(f"{base}/api/persistence/state?project={proj_id}", timeout=5) as resp:
                        final_state = json.loads(resp.read().decode("utf-8"))
                    if final_state["stages"]["orchestrator"]["status"] in ("completed", "failed", "stopped"):
                        break
                    time.sleep(0.1)

                assert final_state is not None
                orch = final_state["stages"]["orchestrator"]
                self.assertEqual(orch["status"], "completed")
                self.assertEqual(orch["verdict"], "PASS")
                self.assertEqual(orch["remediation_passes_used"], 2)

                self.assertEqual(final_state["stages"]["quality-gates"]["verdict"], "PASS")
                self.assertEqual(final_state["stages"]["art-reviewer"]["verdict"], "PASS")
                self.assertEqual(final_state["stages"]["code-review"]["verdict"], "PASS")
                self.assertEqual(final_state["stages"]["release"]["status"], "completed")
                self.assertEqual(final_state["stages"]["release"]["verdict"], "PASS")
                self.assertEqual(final_state["stages"]["release"]["release_tag"], "v0.1.0")
                self.assertEqual(
                    final_state["stages"]["release"]["release_url"],
                    "https://github.com/zunsxl/orch-demo/releases/tag/v0.1.0",
                )

                rems = final_state["remediations"]
                self.assertEqual(len(rems), 2)
                sources = {r["source_stage"] for r in rems}
                self.assertEqual(sources, {"quality-gates", "code-review"})
                self.assertTrue(all(r["status"] == "completed" for r in rems))
                # Every remediation used --sandbox danger-full-access
                sandboxes = [ln.strip() for ln in rem_sandbox_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(sandboxes, ["danger-full-access", "danger-full-access"])
            finally:
                httpd.shutdown()
                httpd.server_close()
                server.WorkflowHandler.config = prev_cfg
                if prev_skill is None:
                    os.environ.pop("CODEX_PERSISTENT_EXEC_SKILL_DIR", None)
                else:
                    os.environ["CODEX_PERSISTENT_EXEC_SKILL_DIR"] = prev_skill
                if prev_pi is None:
                    os.environ.pop("PERSISTENCE_PI_PROFILE_BIN", None)
                else:
                    os.environ["PERSISTENCE_PI_PROFILE_BIN"] = prev_pi
                if prev_pers_def is None:
                    os.environ.pop("WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE", None)
                else:
                    os.environ["WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE"] = prev_pers_def
                if prev_lock is None:
                    os.environ.pop("CODEX_PERSISTENT_EXEC_LOCK_DIR", None)
                else:
                    os.environ["CODEX_PERSISTENT_EXEC_LOCK_DIR"] = prev_lock

    def test_default_models_are_strictly_isolated_between_standard_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base_dir = Path(td)
            repo = base_dir / "iso-demo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            (repo / ".orchestrator").mkdir()

            std_file = base_dir / "std-defaults.json"
            pers_file = base_dir / "pers-defaults.json"
            prev_std = os.environ.get("WORKFLOW_DEFAULT_MODELS_FILE")
            prev_pers = os.environ.get("WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE")
            os.environ["WORKFLOW_DEFAULT_MODELS_FILE"] = str(std_file)
            os.environ["WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE"] = str(pers_file)
            prev_cfg = server.WorkflowHandler.config
            server.WorkflowHandler.config = server.MonitorConfig([repo], [])
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                proj, _ = server.WorkflowHandler.config.resolve_project(None)
                proj_id = proj["id"]

                def post_json(endpoint: str, payload: dict) -> tuple[int, dict]:
                    req = urllib.request.Request(
                        f"{base}{endpoint}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json", "Origin": base, "X-CSRF-Token": server.CSRF_TOKEN},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return r.status, json.loads(r.read().decode("utf-8"))

                # Save Standard code-reviewer default
                code, std_resp = post_json(
                    "/api/defaults/models",
                    {
                        "project": proj_id,
                        "pipeline": "standard",
                        "roles": {"code-reviewer": {"provider": "openai-codex", "model": "gpt-5.4", "thinking": "low"}},
                    },
                )
                self.assertEqual(code, 200)
                self.assertEqual(std_resp["pipeline"], "standard")
                self.assertEqual(std_resp["defaults"]["code-reviewer"]["model"], "gpt-5.4")

                # Save different Persistence code-reviewer & remediation defaults
                code, pers_resp = post_json(
                    "/api/defaults/models",
                    {
                        "project": proj_id,
                        "pipeline": "persistence",
                        "roles": {
                            "code-reviewer": {"provider": "google-ai-ultra", "model": "gemini-2.5-pro", "thinking": "medium"},
                            "remediation": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "xhigh"},
                        },
                    },
                )
                self.assertEqual(code, 200)
                self.assertEqual(pers_resp["pipeline"], "persistence")
                self.assertEqual(pers_resp["defaults"]["code-reviewer"]["model"], "gemini-2.5-pro")
                self.assertEqual(pers_resp["defaults"]["remediation"]["thinking"], "xhigh")
                self.assertNotIn("codex-persistent-exec", pers_resp["defaults"])

                # Verify both files exist independently and GET endpoints return distinct isolated defaults
                self.assertTrue(std_file.is_file())
                self.assertTrue(pers_file.is_file())

                with urllib.request.urlopen(f"{base}/api/models?project={proj_id}&pipeline=standard", timeout=5) as r:
                    std_cat = json.loads(r.read().decode("utf-8"))
                with urllib.request.urlopen(f"{base}/api/models?project={proj_id}&pipeline=persistence", timeout=5) as r:
                    pers_cat = json.loads(r.read().decode("utf-8"))
                with urllib.request.urlopen(f"{base}/api/persistence/state?project={proj_id}", timeout=5) as r:
                    pers_state = json.loads(r.read().decode("utf-8"))

                self.assertEqual(std_cat["defaults"]["code-reviewer"]["model"], "gpt-5.4")
                self.assertEqual(pers_cat["defaults"]["code-reviewer"]["model"], "gemini-2.5-pro")
                self.assertEqual(pers_state["stages"]["code-review"]["model"], "gemini-2.5-pro")
                self.assertEqual(pers_state["config"]["model"], "gpt-6.3-astra")
                self.assertEqual(pers_state["config"]["default_thinking"], "persistent")

                # Resetting Persistence defaults must NOT touch Standard's saved defaults
                code, reset_resp = post_json(
                    "/api/defaults/models",
                    {"project": proj_id, "pipeline": "persistence", "reset": True},
                )
                self.assertEqual(code, 200)
                self.assertEqual(reset_resp["saved_defaults"], {})

                with urllib.request.urlopen(f"{base}/api/models?project={proj_id}&pipeline=standard", timeout=5) as r:
                    std_after = json.loads(r.read().decode("utf-8"))
                self.assertEqual(
                    std_after["defaults"]["code-reviewer"]["model"],
                    "gpt-5.4",
                    "Resetting Persistence defaults must leave Standard defaults untouched",
                )
            finally:
                httpd.shutdown()
                httpd.server_close()
                server.WorkflowHandler.config = prev_cfg
                if prev_std is None:
                    os.environ.pop("WORKFLOW_DEFAULT_MODELS_FILE", None)
                else:
                    os.environ["WORKFLOW_DEFAULT_MODELS_FILE"] = prev_std
                if prev_pers is None:
                    os.environ.pop("WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE", None)
                else:
                    os.environ["WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE"] = prev_pers


if __name__ == "__main__":
    unittest.main()
