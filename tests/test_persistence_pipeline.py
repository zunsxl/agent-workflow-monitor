#!/usr/bin/env python3
"""Tests for the PR-driven Persistence pipeline engine and HTTP endpoints."""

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


def _install_fake_gh(bin_dir: Path, script_py: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    py_path = bin_dir / "fake_gh.py"
    py_path.write_text(script_py, encoding="utf-8", newline="\n")
    _make_executable(bin_dir / "gh", f"#!/usr/bin/env bash\nexec {sys.executable!r} {str(py_path)!r} \"$@\"\n")
    (bin_dir / "gh.cmd").write_text(f'@"{sys.executable}" "{py_path}" %*\r\n', encoding="utf-8")
    return py_path


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )


class TestPersistencePipeline(unittest.TestCase):
    def test_pr_title_matching_and_removed_stage1_endpoints(self) -> None:
        self.assertTrue(persistence_pipeline.is_persistence_pr_title("[PERSISTENT] Add telemetry"))
        self.assertTrue(persistence_pipeline.is_persistence_pr_title("feat: ship [persistent] pipeline"))
        self.assertTrue(persistence_pipeline.is_persistence_pr_title("Fix bug [Persistent]"))
        self.assertFalse(persistence_pipeline.is_persistence_pr_title("Regular feature PR"))
        self.assertFalse(persistence_pipeline.is_persistence_pr_title("persistent without brackets"))
        self.assertFalse(persistence_pipeline.is_persistence_pr_title(""))

        self.assertEqual(
            list(persistence_pipeline.STAGE_IDS),
            ["orchestrator", "quality-gates", "art-reviewer", "code-review", "release"],
        )
        self.assertEqual([s["index"] for s in persistence_pipeline.STAGE_SPECS], [1, 2, 3, 4, 5])
        self.assertNotIn("codex-persistent-exec", persistence_pipeline.STAGE_SPEC_BY_ID)
        self.assertFalse(hasattr(persistence_pipeline, "start_stage1"))

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "demo-repo"
            repo.mkdir()
            _git(repo, "init", "-q")
            (repo / ".orchestrator").mkdir()

            prev_cfg = server.WorkflowHandler.config
            server.WorkflowHandler.config = server.MonitorConfig([repo], [])
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                proj, _ = server.WorkflowHandler.config.resolve_project(None)
                proj_id = proj["id"]

                with urllib.request.urlopen(f"{base}/api/persistence/state?project={proj_id}", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    st = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(st["pipeline"]["id"], "persistence")
                self.assertEqual(
                    [s["id"] for s in st["pipeline"]["stages"]],
                    ["orchestrator", "quality-gates", "art-reviewer", "code-review", "release"],
                )
                self.assertNotIn("stage1", st)
                self.assertTrue(st["pr_watch"]["enabled"])
                self.assertEqual(st["pr_watch"]["title_marker"], "[PERSISTENT]")

                def post_raw(endpoint: str, payload: dict) -> int:
                    req = urllib.request.Request(
                        f"{base}{endpoint}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json", "Origin": base, "X-CSRF-Token": server.CSRF_TOKEN},
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5) as r:
                            return r.status
                    except urllib.error.HTTPError as e:
                        return e.code

                # Legacy Stage 1 endpoints are removed (404)
                self.assertEqual(post_raw("/api/persistence/stage1/start", {"project": proj_id}), 404)
                self.assertEqual(post_raw("/api/persistence/stage1/stop", {"project": proj_id}), 404)
                self.assertEqual(post_raw("/api/persistence/stage1/reset", {"project": proj_id}), 404)
                # Unknown legacy stage_id rejected with 400
                self.assertEqual(
                    post_raw(
                        "/api/persistence/stage/action",
                        {"project": proj_id, "stage_id": "codex-persistent-exec", "action": "start"},
                    ),
                    400,
                )
            finally:
                httpd.shutdown()
                httpd.server_close()
                server.WorkflowHandler.config = prev_cfg

    def test_pr_watch_automatically_grabs_persistence_pr_and_activates_over_http(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base_dir = Path(td)
            bare = base_dir / "demo.git"
            bare.mkdir()
            _git(bare, "init", "--bare", "-q", "-b", "main")

            # Seed remote with main + feature PR branch `feat/auto-pers`
            seed = base_dir / "seed"
            seed.mkdir()
            _git(seed, "init", "-q", "-b", "main")
            with (seed / ".git" / "config").open("a", encoding="utf-8", newline="\n") as cfg_fh:
                cfg_fh.write("[user]\n\temail = dev@example.com\n\tname = Dev\n")
            _git(seed, "remote", "add", "origin", str(bare))
            (seed / "app.txt").write_text("base\n", encoding="utf-8")
            (seed / ".gitignore").write_text(".orchestrator/\n", encoding="utf-8")
            _make_executable(
                seed / "tools" / "verify-all.sh",
                "#!/usr/bin/env bash\nset -euo pipefail\ngrep -q 'from-pr' app.txt\necho 'PASS'\n",
            )
            _git(seed, "add", ".")
            _git(seed, "commit", "-q", "-m", "initial")
            _git(seed, "tag", "v0.1.0")
            _git(seed, "push", "-q", "-u", "origin", "main")
            _git(seed, "push", "-q", "origin", "v0.1.0")

            # Local monitor repo clone starts on `main` (does NOT have feat/auto-pers checked out!)
            repo = base_dir / "demo-repo"
            _git(base_dir, "clone", "-q", "--shared", str(bare), str(repo))
            with (repo / ".git" / "config").open("a", encoding="utf-8", newline="\n") as cfg_fh:
                cfg_fh.write("[user]\n\temail = dev@example.com\n\tname = Dev\n")
            (repo / ".orchestrator").mkdir()

            # Push a PR branch from seed
            _git(seed, "checkout", "-q", "-b", "feat/auto-pers")
            (seed / "app.txt").write_text("base\nfrom-pr\n", encoding="utf-8")
            _git(seed, "add", "app.txt")
            _git(seed, "commit", "-q", "-m", "feat: add pr change")
            _git(seed, "push", "-q", "-u", "origin", "feat/auto-pers")
            pr_sha_1 = _git(seed, "rev-parse", "HEAD").stdout.strip()

            # Fake gh CLI backed by a mutable JSON file of open PRs
            pr_fixture = base_dir / "prs.json"
            gh_log = base_dir / "gh.log"
            pr_url = "https://github.com/zunsxl/demo-repo/pull/42"
            pr_fixture.write_text(
                json.dumps(
                    [
                        {
                            "number": 40,
                            "title": "Regular non-persistence PR",
                            "body": "ignored",
                            "headRefName": "feat/other",
                            "baseRefName": "main",
                            "headRefOid": "deadbeef",
                            "url": "https://github.com/zunsxl/demo-repo/pull/40",
                            "updatedAt": "2026-12-16T10:00:00Z",
                            "createdAt": "2026-12-16T10:00:00Z",
                            "author": {"login": "alice"},
                            "isDraft": False,
                            "state": "OPEN",
                        },
                        {
                            "number": 41,
                            "title": "[PERSISTENT] Draft WIP PR",
                            "body": "not ready yet",
                            "headRefName": "feat/wip",
                            "baseRefName": "main",
                            "headRefOid": "cafebabe",
                            "url": "https://github.com/zunsxl/demo-repo/pull/41",
                            "updatedAt": "2026-12-16T10:01:00Z",
                            "createdAt": "2026-12-16T10:01:00Z",
                            "author": {"login": "bob"},
                            "isDraft": True,
                            "state": "OPEN",
                        },
                        {
                            "number": 42,
                            "title": "[PERSISTENT] Ship auto-grab feature",
                            "body": "Automatically grabbed by Persistence Pipeline.",
                            "headRefName": "feat/auto-pers",
                            "baseRefName": "main",
                            "headRefOid": pr_sha_1,
                            "url": pr_url,
                            "updatedAt": "2026-12-16T10:02:00Z",
                            "createdAt": "2026-12-16T10:02:00Z",
                            "author": {"login": "carol"},
                            "isDraft": False,
                            "state": "OPEN",
                        },
                    ]
                ),
                encoding="utf-8",
            )
            bin_dir = base_dir / "bin"
            _install_fake_gh(
                bin_dir,
                f"""import json, sys
from pathlib import Path
Path({str(gh_log)!r}).open("a", encoding="utf-8").write(" ".join(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if args[:2] == ["pr", "list"]:
    print(Path({str(pr_fixture)!r}).read_text(encoding="utf-8"))
    sys.exit(0)
if args[:2] == ["pr", "view"]:
    print(json.dumps({{"state": "OPEN"}}))
    sys.exit(0)
if args[:2] == ["pr", "merge"]:
    print("Merged PR")
    sys.exit(0)
sys.exit(0)
""",
            )

            fake_pi = base_dir / "fake-pi.sh"
            _make_executable(
                fake_pi,
                """#!/usr/bin/env bash
ROLE="${WORKFLOW_AGENT_ROLE:-implementer}"
HEAD_SHA="$(git rev-parse --verify HEAD 2>/dev/null || echo 1234567890abcdef)"
if [[ "$ROLE" == "implementer" ]]; then
  git tag -f v0.1.1 >/dev/null 2>&1 || true
  git push -f origin refs/tags/v0.1.1 >/dev/null 2>&1 || true
  echo '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"Released.\\nRELEASE_TAG: v0.1.1\\nRELEASE_URL: https://github.com/zunsxl/demo-repo/releases/tag/v0.1.1\\nVERDICT: PASS"}]}}'
  exit 0
fi
printf '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"Reviewed.\\nVERDICT_JSON:\\n```json\\n{\\"schemaVersion\\":1,\\"role\\":\\"%s\\",\\"verdict\\":\\"PASS\\",\\"head_sha\\":\\"%s\\",\\"merge_hold_detected\\":false,\\"checks_run\\":[],\\"blocking_issues\\":[]}\\n```\\nVERDICT: PASS"}]}}\\n' "$ROLE" "$HEAD_SHA"
exit 0
""",
            )
            skill_dir = base_dir / "fake-skill"
            _make_executable(skill_dir / "scripts" / "run-codex.sh", "#!/usr/bin/env bash\nexit 0\n")
            _make_executable(
                skill_dir / "scripts" / "next-patch-version.sh",
                "#!/usr/bin/env bash\necho NEXT_TAG=v0.1.1\necho DEFAULT_BRANCH=main\n",
            )

            prev_env = {
                k: os.environ.get(k)
                for k in (
                    "PATH",
                    "PERSISTENCE_AGY_BIN",
                    "PERSISTENCE_CODEX_BIN",
                    "CODEX_PERSISTENT_EXEC_SKILL_DIR",
                    "CODEX_PERSISTENT_EXEC_LOCK_DIR",
                    "PERSISTENCE_REVIEW_STAGGER_SEC",
                    "WORKFLOW_PERSISTENCE_WORKSPACES_DIR",
                )
            }
            os.environ["PATH"] = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
            os.environ["PERSISTENCE_AGY_BIN"] = str(fake_pi)
            os.environ["PERSISTENCE_CODEX_BIN"] = str(fake_pi)
            os.environ["CODEX_PERSISTENT_EXEC_SKILL_DIR"] = str(skill_dir)
            os.environ["CODEX_PERSISTENT_EXEC_LOCK_DIR"] = str(base_dir / "locks")
            os.environ["PERSISTENCE_REVIEW_STAGGER_SEC"] = "0"
            os.environ["WORKFLOW_PERSISTENCE_WORKSPACES_DIR"] = str(base_dir / "monitor-workspaces")

            prev_cfg = server.WorkflowHandler.config
            cfg = server.MonitorConfig([repo], [])
            # Set github_slug directly on project discovery for local bare-remote test
            orig_get_projects = cfg.get_projects

            def patched_get_projects():
                projs = orig_get_projects()
                for p in projs:
                    p["github_slug"] = "zunsxl/demo-repo"
                return projs

            cfg.get_projects = patched_get_projects  # type: ignore[method-assign]
            server.WorkflowHandler.config = cfg
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                proj, _ = cfg.resolve_project(None)
                proj_id = proj["id"]

                def post_json(endpoint: str, payload: dict) -> tuple[int, dict]:
                    req = urllib.request.Request(
                        f"{base}{endpoint}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json", "Origin": base, "X-CSRF-Token": server.CSRF_TOKEN},
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=8) as r:
                            return r.status, json.loads(r.read().decode("utf-8"))
                    except urllib.error.HTTPError as e:
                        return e.code, json.loads(e.read().decode("utf-8"))

                # 1. Poll PRs -> automatically grabs PR #42 ([PERSISTENT]), skips #40 (no marker) & #41 (draft), activates!
                code, poll_resp = post_json("/api/persistence/pr-watch/poll", {"project": proj_id})
                self.assertEqual(code, 200)
                self.assertTrue(poll_resp["ok"])
                activated = poll_resp["poll"]["activated_pr"]
                self.assertIsNotNone(activated)
                self.assertEqual(activated["number"], 42)
                self.assertEqual(activated["head_branch"], "feat/auto-pers")
                self.assertEqual(activated["source"], "auto")

                # Wait for full Orchestrator -> Gates -> Art -> Code -> Release completion
                deadline = time.time() + 15.0
                final_state = None
                while time.time() < deadline:
                    with urllib.request.urlopen(f"{base}/api/persistence/state?project={proj_id}", timeout=5) as r:
                        final_state = json.loads(r.read().decode("utf-8"))
                    if final_state["stages"]["orchestrator"]["status"] in ("completed", "failed", "stopped"):
                        break
                    time.sleep(0.02)

                assert final_state is not None
                self.assertEqual(final_state["active_pr"]["number"], 42)
                self.assertEqual(final_state["stages"]["orchestrator"]["status"], "completed")
                self.assertEqual(final_state["stages"]["quality-gates"]["verdict"], "PASS")
                self.assertEqual(final_state["stages"]["art-reviewer"]["verdict"], "PASS")
                self.assertEqual(final_state["stages"]["code-review"]["verdict"], "PASS")
                self.assertEqual(final_state["stages"]["release"]["status"], "completed")
                self.assertTrue(final_state["stages"]["release"]["pr_merged"])
                self.assertEqual(final_state["stages"]["release"]["pr_url"], pr_url)
                self.assertEqual(final_state["project"]["workspace_mode"], "remote-isolated")
                ws_path = Path(final_state["project"]["workspace_path"])
                self.assertTrue(ws_path.is_dir())
                self.assertNotEqual(ws_path.resolve(), repo.resolve())
                self.assertIn("from-pr", _git(ws_path, "show", "feat/auto-pers:app.txt").stdout)
                # User's local checkout must stay untouched on main
                self.assertEqual(_git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "main")
                self.assertIn(f"pr merge {pr_url}", gh_log.read_text(encoding="utf-8"))

                # 2. Polling again with the SAME head_sha does NOT re-trigger PR #42
                code2, poll2 = post_json("/api/persistence/pr-watch/poll", {"project": proj_id})
                self.assertEqual(code2, 200)
                self.assertIsNone(poll2["poll"]["activated_pr"])

                # 3. Push a NEW commit to PR #42 (new head_sha) -> polling again automatically re-activates!
                (seed / "app.txt").write_text("base\nfrom-pr\ncommit-2\n", encoding="utf-8")
                _git(seed, "add", "app.txt")
                _git(seed, "commit", "-q", "-m", "feat: follow-up commit")
                _git(seed, "push", "-q", "origin", "feat/auto-pers")
                pr_sha_2 = _git(seed, "rev-parse", "HEAD").stdout.strip()
                prs = json.loads(pr_fixture.read_text(encoding="utf-8"))
                prs[2]["headRefOid"] = pr_sha_2
                pr_fixture.write_text(json.dumps(prs), encoding="utf-8")

                # Dirty files in the user's local checkout must NOT block remote PR activation
                (repo / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
                code3, poll3 = post_json("/api/persistence/pr-watch/poll", {"project": proj_id})
                self.assertEqual(code3, 200)
                self.assertIsNotNone(poll3["poll"]["activated_pr"])
                self.assertEqual(poll3["poll"]["activated_pr"]["head_sha"], pr_sha_2)
                self.assertTrue((repo / "dirty.txt").is_file(), "User's local dirty file must remain untouched")

                deadline = time.time() + 15.0
                while time.time() < deadline:
                    with urllib.request.urlopen(f"{base}/api/persistence/state?project={proj_id}", timeout=5) as r:
                        st3 = json.loads(r.read().decode("utf-8"))
                    if st3["stages"]["orchestrator"]["status"] in ("completed", "failed", "stopped"):
                        break
                    time.sleep(0.02)
                self.assertEqual(st3["stages"]["orchestrator"]["status"], "completed")
                self.assertIn("commit-2", _git(ws_path, "show", "feat/auto-pers:app.txt").stdout)
            finally:
                httpd.shutdown()
                httpd.server_close()
                server.WorkflowHandler.config = prev_cfg
                for k, v in prev_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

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

            # Fake pi-profile: art-reviewer always PASS; code-reviewer fails until `.code-fixed` exists; orchestrator runs Stage 5 Release
            code_marker = repo / ".code-fixed"
            fake_pi = base_dir / "fake-pi-profile.sh"
            _make_executable(
                fake_pi,
                f"""#!/usr/bin/env bash
set -euo pipefail
ROLE="${{WORKFLOW_AGENT_ROLE:-implementer}}"
HEAD_SHA="$(git rev-parse --verify HEAD 2>/dev/null || echo 1234567890abcdef)"
emit_verdict() {{
  python3 - "$1" "$2" "$3" "$4" <<'PY'
import json, sys
role, verdict, head_sha, note = sys.argv[1:5]
issues = [] if verdict == "PASS" else [{{"severity": "HIGH", "path": ".code-fixed", "summary": note, "fix": "create .code-fixed"}}]
vjson = {{"schemaVersion": 1, "role": role, "verdict": verdict, "head_sha": head_sha, "merge_hold_detected": False, "checks_run": [], "blocking_issues": issues}}
text = f"{{note}}\\nVERDICT_JSON:\\n```json\\n{{json.dumps(vjson)}}\\n```\\nVERDICT: {{verdict}}"
print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "content": [{{"type": "text", "text": text}}]}}}}))
PY
}}
if [[ "$ROLE" == "art-reviewer" ]]; then
  emit_verdict "art-reviewer" "PASS" "$HEAD_SHA" "Art check complete."
  exit 0
fi
if [[ "$ROLE" == "code-reviewer" ]]; then
  if [[ ! -f "{code_marker}" ]]; then
    emit_verdict "code-reviewer" "FAIL" "$HEAD_SHA" "Found bug: missing .code-fixed."
    exit 0
  fi
  emit_verdict "code-reviewer" "PASS" "$HEAD_SHA" "Code looks solid."
  exit 0
fi
if [[ "$ROLE" == "implementer" ]]; then
  git tag -f v0.1.0 >/dev/null 2>&1 || true
  git push -f origin refs/tags/v0.1.0 >/dev/null 2>&1 || true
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
            prev_agy = os.environ.get("PERSISTENCE_AGY_BIN")
            prev_codex = os.environ.get("PERSISTENCE_CODEX_BIN")
            prev_pers_def = os.environ.get("WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE")
            prev_lock = os.environ.get("CODEX_PERSISTENT_EXEC_LOCK_DIR")
            prev_stagger = os.environ.get("PERSISTENCE_REVIEW_STAGGER_SEC")
            os.environ["CODEX_PERSISTENT_EXEC_SKILL_DIR"] = str(skill_dir)
            os.environ["PERSISTENCE_AGY_BIN"] = str(fake_pi)
            os.environ["PERSISTENCE_CODEX_BIN"] = str(fake_pi)
            os.environ["WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE"] = str(base_dir / "pers-defaults.json")
            os.environ["CODEX_PERSISTENT_EXEC_LOCK_DIR"] = str(base_dir / "locks")
            os.environ["PERSISTENCE_REVIEW_STAGGER_SEC"] = "0"
            prev_cfg = server.WorkflowHandler.config
            server.WorkflowHandler.config = server.MonitorConfig([repo], [])
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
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

                # Configure per-stage remediation pass counts on Stages 2, 3, 4 independently
                for sid, lim in (("quality-gates", 1), ("art-reviewer", 0), ("code-review", 3)):
                    c_set, set_body = post_json(
                        "/api/persistence/settings",
                        {"project": proj_id, "stage_id": sid, "remediation_passes": lim},
                    )
                    self.assertEqual(c_set, 200)
                    self.assertEqual(set_body["state"]["settings"]["stage_remediation_passes"][sid], lim)

                # Start Orchestrator (Stage 1) -> runs Gates (1 rem), Art (0 rem), Code (1 rem <= 3), then Stage 5 Release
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
                    time.sleep(0.02)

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
                if prev_agy is None:
                    os.environ.pop("PERSISTENCE_AGY_BIN", None)
                else:
                    os.environ["PERSISTENCE_AGY_BIN"] = prev_agy
                if prev_codex is None:
                    os.environ.pop("PERSISTENCE_CODEX_BIN", None)
                else:
                    os.environ["PERSISTENCE_CODEX_BIN"] = prev_codex
                if prev_pers_def is None:
                    os.environ.pop("WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE", None)
                else:
                    os.environ["WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE"] = prev_pers_def
                if prev_lock is None:
                    os.environ.pop("CODEX_PERSISTENT_EXEC_LOCK_DIR", None)
                else:
                    os.environ["CODEX_PERSISTENT_EXEC_LOCK_DIR"] = prev_lock
                if prev_stagger is None:
                    os.environ.pop("PERSISTENCE_REVIEW_STAGGER_SEC", None)
                else:
                    os.environ["PERSISTENCE_REVIEW_STAGGER_SEC"] = prev_stagger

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
            prev_run_cmd = server.run_cmd
            prev_models_cache = server._MODELS_CACHE

            def _fast_run_cmd(cmd, *args, **kwargs):
                if isinstance(cmd, (list, tuple)) and "--list-models" in cmd:
                    return (
                        "provider model context max-out thinking images\n"
                        "antigravity gemini-4-neon 1M 64k yes yes\n"
                        "google-ai-ultra gemini-2.5-pro 1M 64k yes yes\n"
                        "openai-codex gpt-5.4 400k 128k yes yes\n"
                        "openai-codex gpt-6.3-astra 400k 128k yes yes\n"
                    )
                return prev_run_cmd(cmd, *args, **kwargs)

            server.run_cmd = _fast_run_cmd
            server._MODELS_CACHE = None
            server.WorkflowHandler.config = server.MonitorConfig([repo], [])
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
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
                    with urllib.request.urlopen(req, timeout=15) as r:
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

                with urllib.request.urlopen(f"{base}/api/models?project={proj_id}&pipeline=standard", timeout=15) as r:
                    std_cat = json.loads(r.read().decode("utf-8"))
                with urllib.request.urlopen(f"{base}/api/models?project={proj_id}&pipeline=persistence", timeout=15) as r:
                    pers_cat = json.loads(r.read().decode("utf-8"))
                with urllib.request.urlopen(f"{base}/api/persistence/state?project={proj_id}", timeout=15) as r:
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

                with urllib.request.urlopen(f"{base}/api/models?project={proj_id}&pipeline=standard", timeout=15) as r:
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
                server.run_cmd = prev_run_cmd
                server._MODELS_CACHE = prev_models_cache
                if prev_std is None:
                    os.environ.pop("WORKFLOW_DEFAULT_MODELS_FILE", None)
                else:
                    os.environ["WORKFLOW_DEFAULT_MODELS_FILE"] = prev_std
                if prev_pers is None:
                    os.environ.pop("WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE", None)
                else:
                    os.environ["WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE"] = prev_pers

    def test_remote_isolated_workspace_ignores_local_dirty_tree_and_supports_remote_only_projects(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base_dir = Path(td)
            bare = base_dir / "remote.git"
            bare.mkdir()
            _git(bare, "init", "--bare", "-q", "-b", "main")

            seed = base_dir / "seed"
            seed.mkdir()
            _git(seed, "init", "-q", "-b", "main")
            with (seed / ".git" / "config").open("a", encoding="utf-8", newline="\n") as cfg_fh:
                cfg_fh.write("[user]\n\temail = dev@example.com\n\tname = Dev\n")
            _git(seed, "remote", "add", "origin", str(bare))
            (seed / "app.txt").write_text("base\n", encoding="utf-8")
            _make_executable(
                seed / "tools" / "verify-all.sh",
                "#!/usr/bin/env bash\nset -euo pipefail\ngrep -q 'remote-pr' app.txt\n",
            )
            _git(seed, "add", ".")
            _git(seed, "commit", "-q", "-m", "initial")
            _git(seed, "push", "-q", "-u", "origin", "main")

            # Local user checkout with dirty uncommitted edits and a different branch
            local_repo = base_dir / "local-checkout"
            _git(base_dir, "clone", "-q", str(bare), str(local_repo))
            _git(local_repo, "checkout", "-q", "-b", "user/local-wip")
            (local_repo / "app.txt").write_text("UNCOMMITTED LOCAL WIP\n", encoding="utf-8")
            (local_repo / "untracked.txt").write_text("dirty\n", encoding="utf-8")
            (local_repo / ".orchestrator").mkdir()

            # Push PR branch directly to remote
            _git(seed, "checkout", "-q", "-b", "feat/remote-pr")
            (seed / "app.txt").write_text("base\nremote-pr\n", encoding="utf-8")
            _git(seed, "add", "app.txt")
            _git(seed, "commit", "-q", "-m", "feat: remote PR change")
            _git(seed, "push", "-q", "-u", "origin", "feat/remote-pr")
            pr_sha = _git(seed, "rev-parse", "HEAD").stdout.strip()

            prev_ws_env = os.environ.get("WORKFLOW_PERSISTENCE_WORKSPACES_DIR")
            os.environ["WORKFLOW_PERSISTENCE_WORKSPACES_DIR"] = str(base_dir / "ws-cache")
            try:
                # 1. Local checkout exists with dirty tree & different branch -> isolated workspace clones remote cleanly
                proj_with_local = {
                    "id": "demo-local",
                    "name": "demo-local",
                    "display_name": "zunsxl/demo-remote",
                    "path": str(local_repo),
                    "orch_dir": str(local_repo / ".orchestrator"),
                    "github_slug": "zunsxl/demo-remote",
                    "github_url": str(bare),
                    "local_cloned": True,
                }
                ok, exec_dir, is_iso, err = persistence_pipeline._ensure_monitor_workspace(proj_with_local)
                self.assertTrue(ok, err)
                self.assertTrue(is_iso)
                assert exec_dir is not None
                self.assertNotEqual(exec_dir.resolve(), local_repo.resolve())

                co_ok, br, co_err = persistence_pipeline._checkout_pr_branch(
                    exec_dir,
                    {"number": 7, "head_branch": "feat/remote-pr", "base_branch": "main", "head_sha": pr_sha},
                    clean_workspace=True,
                )
                self.assertTrue(co_ok, co_err)
                self.assertEqual(br, "feat/remote-pr")
                self.assertEqual(_git(exec_dir, "rev-parse", "HEAD").stdout.strip(), pr_sha)
                # User's local checkout must remain untouched on user/local-wip with its dirty files intact!
                self.assertEqual(_git(local_repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "user/local-wip")
                self.assertEqual((local_repo / "app.txt").read_text(encoding="utf-8"), "UNCOMMITTED LOCAL WIP\n")
                self.assertTrue((local_repo / "untracked.txt").is_file())

                # 2. Remote-only project (local_cloned=False, path="", orch_dir="") works completely without a local clone
                proj_remote_only = {
                    "id": "demo-remote-only",
                    "name": "demo-remote-only",
                    "display_name": "zunsxl/demo-remote",
                    "path": "",
                    "orch_dir": "",
                    "github_slug": "zunsxl/demo-remote",
                    "github_url": str(bare),
                    "local_cloned": False,
                }
                st = persistence_pipeline.get_persistence_state(proj_remote_only)
                self.assertEqual(st["project"]["workspace_mode"], "remote-isolated")
                self.assertTrue(st["project"]["has_remote"])
                self.assertFalse(st["project"]["local_cloned"])

                ok2, exec_dir2, is_iso2, err2 = persistence_pipeline._ensure_monitor_workspace(proj_remote_only)
                self.assertTrue(ok2, err2)
                self.assertTrue(is_iso2)
                assert exec_dir2 is not None
                # Even though `git clone --no-checkout` has a valid HEAD on main, _ensure_workspace_has_head
                # must check out the active PR branch and populate the working tree!
                head_ok, head_err = persistence_pipeline._ensure_workspace_has_head(
                    exec_dir2,
                    {"number": 7, "head_branch": "feat/remote-pr", "base_branch": "main", "head_sha": pr_sha},
                    is_isolated=True,
                )
                self.assertTrue(head_ok, head_err)
                self.assertEqual(_git(exec_dir2, "rev-parse", "HEAD").stdout.strip(), pr_sha)
                self.assertEqual(_git(exec_dir2, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "feat/remote-pr")
                self.assertIn("remote-pr", (exec_dir2 / "app.txt").read_text(encoding="utf-8"))
            finally:
                if prev_ws_env is None:
                    os.environ.pop("WORKFLOW_PERSISTENCE_WORKSPACES_DIR", None)
                else:
                    os.environ["WORKFLOW_PERSISTENCE_WORKSPACES_DIR"] = prev_ws_env


if __name__ == "__main__":
    unittest.main()
