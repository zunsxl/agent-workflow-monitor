#!/usr/bin/env python3
"""Comprehensive End-to-End (E2E) test suite for the Persistence Pipeline.

Exercises real HTTP requests through server.WorkflowHandler, real Git repositories
(branching, version bumping, committing, pushing to a bare remote), real process
groups, stubbed Codex/pi-profile/gh binaries, multi-stage Orchestrator supervision,
per-stage remediation loops, Stage 6 Release gating, Resume semantics, model routing
propagation, CSRF/Origin security, and crash recovery.
"""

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
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _init_git_repo_with_bare_remote(base_dir: Path, name: str = "e2e-repo") -> tuple[Path, Path]:
    bare = base_dir / f"{name}.git"
    bare.mkdir(parents=True)
    _git(bare, "init", "--bare", "-q", "-b", "main")

    repo = base_dir / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "e2e@example.com")
    _git(repo, "config", "user.name", "E2E Tester")
    _git(repo, "remote", "add", "origin", str(bare))

    (repo / "VERSION").write_text("v0.2.1\n", encoding="utf-8")
    (repo / "package.json").write_text('{\n  "name": "e2e-repo",\n  "version": "0.2.1"\n}\n', encoding="utf-8")
    (repo / "Cargo.toml").write_text('[package]\nname = "e2e-repo"\nversion = "9.9.9"\n', encoding="utf-8")
    (repo / "app.txt").write_text("initial\n", encoding="utf-8")
    (repo / ".orchestrator").mkdir()
    (repo / ".gitignore").write_text(".orchestrator/\n", encoding="utf-8")

    _git(repo, "add", "VERSION", "package.json", "Cargo.toml", "app.txt", ".gitignore")
    _git(repo, "commit", "-q", "-m", "Initial commit")
    _git(repo, "tag", "v0.2.1")
    _git(repo, "push", "-q", "-u", "origin", "main")
    _git(repo, "push", "-q", "origin", "v0.2.1")
    return repo, bare


class _LiveMonitorHarness:
    """Context manager spinning up a real ThreadingHTTPServer + isolated env vars."""

    def __init__(self, repo: Path, env_overrides: dict[str, str]):
        self.repo = repo
        self.env_overrides = env_overrides
        self._prev_env: dict[str, str | None] = {}
        self._prev_cfg = None
        self.httpd: ThreadingHTTPServer | None = None
        self.base_url = ""
        self.project_id = ""

    def __enter__(self) -> "_LiveMonitorHarness":
        for k, v in self.env_overrides.items():
            self._prev_env[k] = os.environ.get(k)
            os.environ[k] = v
        self._prev_cfg = server.WorkflowHandler.config
        server.WorkflowHandler.config = server.MonitorConfig([self.repo], [])
        proj, _ = server.WorkflowHandler.config.resolve_project(None)
        self.project_id = proj["id"]
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
        port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        t.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
        server.WorkflowHandler.config = self._prev_cfg
        for k, prev in self._prev_env.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev

    def get_json(self, path: str) -> tuple[int, dict]:
        req = urllib.request.Request(f"{self.base_url}{path}", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def post_json(
        self,
        path: str,
        payload: dict,
        *,
        csrf: str | None = server.CSRF_TOKEN,
        origin: str | None = "__default__",
    ) -> tuple[int, dict]:
        headers = {"Content-Type": "application/json"}
        if origin == "__default__":
            headers["Origin"] = self.base_url
        elif origin is not None:
            headers["Origin"] = origin
        if csrf is not None:
            headers["X-CSRF-Token"] = csrf
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def wait_until(self, predicate, *, timeout: float = 15.0) -> dict:
        deadline = time.time() + timeout
        last_state: dict = {}
        while time.time() < deadline:
            code, st = self.get_json(f"/api/persistence/state?project={self.project_id}")
            if code == 200:
                last_state = st
                if predicate(st):
                    return st
            time.sleep(0.08)
        raise AssertionError(f"Timed out waiting for persistence state predicate. Last state: {json.dumps(last_state, indent=2)}")


class TestPersistencePipelineE2E(unittest.TestCase):
    def test_e2e_1_full_happy_path_real_git_pr_orchestrator_and_github_release(self) -> None:
        """Full E2E: plan.md upload -> Stage 1 (real edit) -> patch bump + real git push + gh pr create
        -> mandatory Orchestrator -> Stage 3 Gates -> Stage 4 Art -> Stage 5 Code -> Stage 6 Release."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, bare = _init_git_repo_with_bare_remote(base, "e2e-happy")
            bin_dir = base / "bin"
            gh_log = base / "gh-calls.log"
            codex_args_log = base / "codex-args.log"

            # Fake `gh` CLI in PATH: repo view, release view, pr create, pr view, pr merge
            _make_executable(
                bin_dir / "gh",
                f"""#!/usr/bin/env bash
set -euo pipefail
echo "$*" >> "{gh_log}"
if [[ "$1" == "repo" && "$2" == "view" ]]; then
  if [[ "$*" == *"defaultBranchRef"* ]]; then
    echo "main"
  else
    echo '{{"name":"e2e-happy"}}'
  fi
  exit 0
fi
if [[ "$1" == "release" && "$2" == "view" ]]; then
  echo "v0.2.1"
  exit 0
fi
if [[ "$1" == "pr" && "$2" == "create" ]]; then
  echo "https://github.com/zunsxl/e2e-happy/pull/42"
  exit 0
fi
if [[ "$1" == "pr" && "$2" == "view" ]]; then
  echo '{{"state":"OPEN"}}'
  exit 0
fi
if [[ "$1" == "pr" && "$2" == "merge" ]]; then
  # Simulate GitHub merging v0.2.2 into main on the bare remote so git pull origin main receives v0.2.2
  git -C "{repo}" fetch -q origin v0.2.2
  git -C "{repo}" checkout -q main
  git -C "{repo}" merge -q --no-ff v0.2.2 -m "Merge pull request #42 from zunsxl/v0.2.2"
  git -C "{repo}" push -q origin main
  echo "Merged pull request #42"
  exit 0
fi
exit 0
""",
            )

            # Use the REAL next-patch-version.sh from the skill repo + stubbed run-codex.sh
            skill_dir = base / "skill"
            real_next_ver = Path("/home/andyblam/.pi/agent/skills/codex-persistent-exec/scripts/next-patch-version.sh")
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", real_next_ver.read_text(encoding="utf-8"))
            _make_executable(
                skill_dir / "scripts" / "run-codex.sh",
                f"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$@" > "{codex_args_log}"
LOG_DIR=""
WORKDIR=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --log-dir) LOG_DIR="$2"; shift 2 ;;
    --cd) WORKDIR="$2"; shift 2 ;;
    *) shift ;;
  esac
done
mkdir -p "$LOG_DIR"
# Produce a real code change in the repo working tree
echo "feature-implemented" >> "$WORKDIR/app.txt"
RAW_LOG="$LOG_DIR/run-1.log"
LAST_MSG="$LOG_DIR/run-1.last.md"
echo "session id: sess-happy-001" > "$RAW_LOG"
echo "Implemented feature cleanly." > "$LAST_MSG"
echo "STATUS=ok"
echo "EXIT_CODE=0"
echo "ELAPSED_SECONDS=3"
echo "SESSION_ID=sess-happy-001"
echo "RAW_LOG_FILE=$RAW_LOG"
echo "LAST_MESSAGE_FILE=$LAST_MSG"
echo "--- LAST MESSAGE ---"
cat "$LAST_MSG"
""",
            )

            # Real deterministic verify script
            _make_executable(
                repo / "tools" / "verify-all.sh",
                """#!/usr/bin/env bash
set -euo pipefail
grep -q "feature-implemented" app.txt
echo "ALL CHECKS PASSED"
""",
            )

            # Fake pi-profile for art-reviewer, code-reviewer, and Stage 6 orchestrator release
            fake_pi = base / "fake-pi-profile.sh"
            _make_executable(
                fake_pi,
                """#!/usr/bin/env bash
set -euo pipefail
ROLE="$1"
if [[ "$ROLE" == "art-reviewer" ]]; then
  echo '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"No art regressions.\\nVERDICT: PASS"}]}}'
  exit 0
fi
if [[ "$ROLE" == "code-reviewer" ]]; then
  echo '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"Clean diff & tests green.\\nVERDICT: PASS"}]}}'
  exit 0
fi
if [[ "$ROLE" == "orchestrator" ]]; then
  echo '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"Release build & GitHub Release published.\\nRELEASE_TAG: v0.2.2\\nRELEASE_URL: https://github.com/zunsxl/e2e-happy/releases/tag/v0.2.2\\nVERDICT: PASS"}]}}'
  exit 0
fi
exit 1
""",
            )

            env = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_PI_PROFILE_BIN": str(fake_pi),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std-defaults.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers-defaults.json"),
            }
            with _LiveMonitorHarness(repo, env) as h:
                code, resp = h.post_json(
                    "/api/persistence/stage1/start",
                    {
                        "project": h.project_id,
                        "plan_filename": "sprint-plan.md",
                        "plan_content": "# Sprint Plan\nTime budget: 45m\nAdd feature-implemented line to app.txt.\n",
                        "threads": 5,
                    },
                )
                self.assertEqual(code, 200)
                self.assertTrue(resp["ok"])

                final = h.wait_until(
                    lambda s: s["stages"]["orchestrator"]["status"] in ("completed", "failed", "stopped")
                    and s["stages"]["release"]["status"] in ("completed", "failed", "stopped"),
                    timeout=20.0,
                )

                # Verify Stage 1: args, version bump, real branch push, PR URL
                s1 = final["stages"]["codex-persistent-exec"]
                self.assertEqual(s1["status"], "completed")
                self.assertEqual(s1["plan_filename"], "sprint-plan.md")
                self.assertEqual(s1["pr_url"], "https://github.com/zunsxl/e2e-happy/pull/42")
                self.assertFalse(s1["pr_draft"])
                self.assertEqual(s1["version_bump"]["current_tag"], "v0.2.1")
                self.assertEqual(s1["version_bump"]["next_tag"], "v0.2.2")
                self.assertEqual(sorted(s1["version_bump"]["bumped_files"]), ["VERSION", "package.json"])
                # Unrelated Cargo.toml was NOT bumped
                self.assertIn('version = "9.9.9"', (repo / "Cargo.toml").read_text(encoding="utf-8"))
                self.assertEqual((repo / "VERSION").read_text(encoding="utf-8"), "v0.2.2\n")
                # Bare remote actually received the pushed branch v0.2.2!
                remote_branches = _git(bare, "branch", "--list").stdout
                self.assertIn("v0.2.2", remote_branches)

                # Verify exact Codex CLI arguments
                cargs = codex_args_log.read_text(encoding="utf-8")
                self.assertIn("--model\ngpt-6.3-astra\n", cargs)
                self.assertIn("--effort\npersistent\n", cargs)
                self.assertIn("--threads\n5\n", cargs)
                self.assertIn("--sandbox\ndanger-full-access\n", cargs)
                self.assertIn("--timeout\n50m\n", cargs)

                # Verify gh pr create was non-draft AND Stage 6 deterministically merged the PR!
                gh_calls = gh_log.read_text(encoding="utf-8")
                self.assertIn("pr create", gh_calls)
                self.assertNotIn("--draft", gh_calls)
                self.assertIn("pr merge https://github.com/zunsxl/e2e-happy/pull/42 --merge", gh_calls)

                # Verify full Orchestrator -> Gates -> Art -> Code -> Release chain passed with PR merged
                self.assertEqual(final["stages"]["orchestrator"]["status"], "completed")
                self.assertEqual(final["stages"]["quality-gates"]["verdict"], "PASS")
                self.assertEqual(final["stages"]["art-reviewer"]["verdict"], "PASS")
                self.assertEqual(final["stages"]["code-review"]["verdict"], "PASS")
                self.assertEqual(final["stages"]["release"]["status"], "completed")
                self.assertEqual(final["stages"]["release"]["verdict"], "PASS")
                self.assertTrue(final["stages"]["release"]["pr_merged"])
                self.assertEqual(final["stages"]["release"]["pr_url"], "https://github.com/zunsxl/e2e-happy/pull/42")
                self.assertEqual(final["stages"]["release"]["release_tag"], "v0.2.2")
                self.assertEqual(
                    final["stages"]["release"]["release_url"],
                    "https://github.com/zunsxl/e2e-happy/releases/tag/v0.2.2",
                )

    def test_e2e_2_multi_stage_remediation_real_commits_and_reverify_before_release(self) -> None:
        """Full E2E: Quality Gates fail -> REM-1 commits & pushes -> Art Reviewer fail -> REM-2 commits & pushes
        -> Code Review fail -> REM-3 commits & pushes -> Re-verify all PASS -> Stage 6 Release."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, bare = _init_git_repo_with_bare_remote(base, "e2e-rem")
            _git(repo, "checkout", "-q", "-b", "v0.2.2")
            _git(repo, "push", "-q", "-u", "origin", "v0.2.2")

            gate_fix = repo / "gate_fix.txt"
            art_fix = repo / "art_fix.txt"
            code_fix = repo / "code_fix.txt"

            _make_executable(
                repo / "tools" / "verify-all.sh",
                f"""#!/usr/bin/env bash
set -euo pipefail
[[ -f "{gate_fix}" ]] || {{ echo "GATE FAIL: missing gate_fix.txt"; exit 1; }}
echo "GATE PASS"
""",
            )

            fake_pi = base / "fake-pi.sh"
            _make_executable(
                fake_pi,
                f"""#!/usr/bin/env bash
set -euo pipefail
ROLE="$1"
if [[ "$ROLE" == "art-reviewer" ]]; then
  if [[ ! -f "{art_fix}" ]]; then
    echo '{{"type":"message_end","message":{{"role":"assistant","content":[{{"type":"text","text":"Missing art_fix.txt\\nVERDICT: FAIL"}}]}}}}'
    exit 0
  fi
  echo '{{"type":"message_end","message":{{"role":"assistant","content":[{{"type":"text","text":"Art ok\\nVERDICT: PASS"}}]}}}}'
  exit 0
fi
if [[ "$ROLE" == "code-reviewer" ]]; then
  if [[ ! -f "{code_fix}" ]]; then
    echo '{{"type":"message_end","message":{{"role":"assistant","content":[{{"type":"text","text":"Missing code_fix.txt\\nVERDICT: FAIL"}}]}}}}'
    exit 0
  fi
  echo '{{"type":"message_end","message":{{"role":"assistant","content":[{{"type":"text","text":"Code ok\\nVERDICT: PASS"}}]}}}}'
  exit 0
fi
if [[ "$ROLE" == "orchestrator" ]]; then
  echo '{{"type":"message_end","message":{{"role":"assistant","content":[{{"type":"text","text":"RELEASE_TAG: v0.2.2\\nRELEASE_URL: https://github.com/zunsxl/e2e-rem/releases/tag/v0.2.2\\nVERDICT: PASS"}}]}}}}'
  exit 0
fi
exit 1
""",
            )

            skill_dir = base / "skill"
            _make_executable(
                skill_dir / "scripts" / "run-codex.sh",
                f"""#!/usr/bin/env bash
set -euo pipefail
LOG_DIR=""
PROMPT_FILE=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --log-dir) LOG_DIR="$2"; shift 2 ;;
    --prompt-file) PROMPT_FILE="$2"; shift 2 ;;
    *) shift ;;
  esac
done
mkdir -p "$LOG_DIR"
RAW_LOG="$LOG_DIR/run-rem.log"
LAST_MSG="$LOG_DIR/run-rem.last.md"
if grep -q "quality-gates" "$PROMPT_FILE"; then
  echo "fixed gate" > "{gate_fix}"
  echo "Fixed quality-gates" > "$LAST_MSG"
elif grep -q "art-reviewer" "$PROMPT_FILE"; then
  echo "fixed art" > "{art_fix}"
  echo "Fixed art-reviewer" > "$LAST_MSG"
elif grep -q "code-review" "$PROMPT_FILE"; then
  echo "fixed code" > "{code_fix}"
  echo "Fixed code-review" > "$LAST_MSG"
fi
echo "session id: rem-sess" > "$RAW_LOG"
echo "STATUS=ok"
echo "EXIT_CODE=0"
echo "ELAPSED_SECONDS=1"
echo "SESSION_ID=rem-sess"
echo "RAW_LOG_FILE=$RAW_LOG"
echo "LAST_MESSAGE_FILE=$LAST_MSG"
""",
            )
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", "#!/usr/bin/env bash\necho IN_GIT_REPO=true\necho HAS_GITHUB_REMOTE=false\n")

            env = {
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_PI_PROFILE_BIN": str(fake_pi),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
            }
            with _LiveMonitorHarness(repo, env) as h:
                # Set distinct per-stage remediation counts: 1 each
                for sid in ("quality-gates", "art-reviewer", "code-review"):
                    c, _ = h.post_json("/api/persistence/settings", {"project": h.project_id, "stage_id": sid, "remediation_passes": 1})
                    self.assertEqual(c, 200)

                c, _ = h.post_json("/api/persistence/stage/action", {"project": h.project_id, "stage_id": "orchestrator", "action": "start"})
                self.assertEqual(c, 200)

                final = h.wait_until(
                    lambda s: s["stages"]["orchestrator"]["status"] in ("completed", "failed", "stopped"),
                    timeout=20.0,
                )
                self.assertEqual(final["stages"]["orchestrator"]["status"], "completed")
                self.assertEqual(final["stages"]["orchestrator"]["remediation_passes_used"], 3)
                self.assertEqual(
                    final["stages"]["orchestrator"]["remediation_passes_by_stage"],
                    {"quality-gates": 1, "art-reviewer": 1, "code-review": 1},
                )
                self.assertEqual(final["stages"]["release"]["status"], "completed")
                self.assertEqual(final["stages"]["release"]["verdict"], "PASS")

                # Verify Stage 1 PR was merged into main locally too on E2E #2 (local branch merge fallback)
                self.assertTrue(final["stages"]["release"]["pr_merged"])
                self.assertEqual(_git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "main")
                self.assertTrue((repo / "code_fix.txt").is_file(), "Feature branch commits must be merged into main")

                # Verify all 3 remediation commits were created and pushed to origin/v0.2.2
                self.assertEqual(len(final["remediations"]), 3)
                self.assertTrue(all(r["commit_sha"] and r["pushed"] for r in final["remediations"]))
                remote_log = _git(bare, "log", "--oneline", "v0.2.2").stdout
                self.assertIn("fix(quality-gates): remediation pass 1", remote_log)
                self.assertIn("fix(art-reviewer): remediation pass 1", remote_log)
                self.assertIn("fix(code-review): remediation pass 1", remote_log)

    def test_e2e_3_budget_exhaustion_blocks_release_and_orchestrator_resume_skips_passed(self) -> None:
        """Verify 0-pass remediation budget halts Orchestrator & blocks Release, then Orchestrator Resume
        skips already-passed stages and finishes Code Review -> Release (and Release Resume jumps straight to Release)."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, _ = _init_git_repo_with_bare_remote(base, "e2e-resume")
            call_log = base / "stage-calls.log"
            code_ok = repo / ".code-ok"
            rel_ok = repo / ".rel-ok"

            _make_executable(
                repo / "tools" / "verify-all.sh",
                f"""#!/usr/bin/env bash
echo "quality-gates" >> "{call_log}"
echo "PASS"
""",
            )
            fake_pi = base / "fake-pi.sh"
            _make_executable(
                fake_pi,
                f"""#!/usr/bin/env bash
set -euo pipefail
ROLE="$1"
echo "$ROLE" >> "{call_log}"
if [[ "$ROLE" == "art-reviewer" ]]; then
  echo '{{"type":"message_end","message":{{"role":"assistant","content":[{{"type":"text","text":"VERDICT: PASS"}}]}}}}'
  exit 0
fi
if [[ "$ROLE" == "code-reviewer" ]]; then
  if [[ ! -f "{code_ok}" ]]; then
    echo '{{"type":"message_end","message":{{"role":"assistant","content":[{{"type":"text","text":"Blocking bug\\nVERDICT: FAIL"}}]}}}}'
    exit 0
  fi
  echo '{{"type":"message_end","message":{{"role":"assistant","content":[{{"type":"text","text":"VERDICT: PASS"}}]}}}}'
  exit 0
fi
if [[ "$ROLE" == "orchestrator" ]]; then
  if [[ ! -f "{rel_ok}" ]]; then
    echo '{{"type":"message_end","message":{{"role":"assistant","content":[{{"type":"text","text":"Build failed\\nVERDICT: FAIL"}}]}}}}'
    exit 0
  fi
  echo '{{"type":"message_end","message":{{"role":"assistant","content":[{{"type":"text","text":"RELEASE_TAG: v0.2.2\\nRELEASE_URL: https://github.com/zunsxl/e2e-resume/releases/tag/v0.2.2\\nVERDICT: PASS"}}]}}}}'
  exit 0
fi
exit 1
""",
            )
            skill_dir = base / "skill"
            _make_executable(skill_dir / "scripts" / "run-codex.sh", "#!/usr/bin/env bash\nexit 0\n")
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", "#!/usr/bin/env bash\necho IN_GIT_REPO=true\necho HAS_GITHUB_REMOTE=false\n")

            env = {
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_PI_PROFILE_BIN": str(fake_pi),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
            }
            with _LiveMonitorHarness(repo, env) as h:
                # Set code-review remediation budget = 0
                c, _ = h.post_json("/api/persistence/settings", {"project": h.project_id, "stage_id": "code-review", "remediation_passes": 0})
                self.assertEqual(c, 200)

                # Run 1: Gates PASS, Art PASS, Code FAIL (0 budget) -> Orchestrator fails, Release stays idle!
                c, _ = h.post_json("/api/persistence/stage/action", {"project": h.project_id, "stage_id": "orchestrator", "action": "start"})
                self.assertEqual(c, 200)
                st1 = h.wait_until(lambda s: s["stages"]["orchestrator"]["status"] == "failed")
                self.assertEqual(st1["stages"]["quality-gates"]["verdict"], "PASS")
                self.assertEqual(st1["stages"]["art-reviewer"]["verdict"], "PASS")
                self.assertEqual(st1["stages"]["code-review"]["verdict"], "FAIL")
                self.assertEqual(st1["stages"]["release"]["status"], "idle")
                self.assertEqual(len(st1["remediations"]), 0)

                # Manual Release start must be blocked with 400
                c_rel, _ = h.post_json("/api/persistence/stage/action", {"project": h.project_id, "stage_id": "release", "action": "start"})
                self.assertEqual(c_rel, 400)

                # Fix code issue; resume Orchestrator -> skips Gates & Art, runs Code Review (PASS), then Release (FAIL)
                call_log.write_text("", encoding="utf-8")
                code_ok.write_text("ok", encoding="utf-8")
                c, _ = h.post_json("/api/persistence/stage/action", {"project": h.project_id, "stage_id": "orchestrator", "action": "resume"})
                self.assertEqual(c, 200)
                st2 = h.wait_until(lambda s: s["stages"]["orchestrator"]["attempt"] == 2 and s["stages"]["orchestrator"]["status"] == "failed")
                calls_run2 = [ln.strip() for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(calls_run2, ["code-reviewer", "orchestrator"])
                self.assertEqual(st2["stages"]["code-review"]["verdict"], "PASS")
                self.assertEqual(st2["stages"]["release"]["status"], "failed")

                # Fix release issue; resume Orchestrator -> jumps DIRECTLY to Release (skips Gates, Art, AND Code!)
                call_log.write_text("", encoding="utf-8")
                rel_ok.write_text("ok", encoding="utf-8")
                c, _ = h.post_json("/api/persistence/stage/action", {"project": h.project_id, "stage_id": "orchestrator", "action": "resume"})
                self.assertEqual(c, 200)
                st3 = h.wait_until(lambda s: s["stages"]["orchestrator"]["attempt"] == 3 and s["stages"]["orchestrator"]["status"] == "completed")
                calls_run3 = [ln.strip() for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(calls_run3, ["orchestrator"])
                self.assertEqual(st3["stages"]["release"]["status"], "completed")
                self.assertEqual(st3["stages"]["release"]["verdict"], "PASS")

    def test_e2e_4_timeout_draft_wip_pr_and_stage1_resume_completes_pipeline(self) -> None:
        """Stage 1 timeout opens Draft [WIP] PR with resume hint and does NOT trigger Orchestrator;
        Stage 1 Resume preserves prior session note, completes cleanly, and triggers Orchestrator -> Release."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, _ = _init_git_repo_with_bare_remote(base, "e2e-timeout")
            bin_dir = base / "bin"
            gh_log = base / "gh.log"
            prompt_seen = base / "prompt-seen.txt"
            mode_file = base / "codex-mode.txt"
            mode_file.write_text("timeout", encoding="utf-8")

            _make_executable(
                bin_dir / "gh",
                f"""#!/usr/bin/env bash
set -euo pipefail
echo "$*" >> "{gh_log}"
if [[ "$1" == "repo" && "$2" == "view" ]]; then
  [[ "$*" == *"defaultBranchRef"* ]] && echo "main" || echo '{{"name":"e2e-timeout"}}'
  exit 0
fi
if [[ "$1" == "release" && "$2" == "view" ]]; then echo "v0.2.1"; exit 0; fi
if [[ "$1" == "pr" && "$2" == "create" ]]; then echo "https://github.com/zunsxl/e2e-timeout/pull/77"; exit 0; fi
exit 0
""",
            )
            skill_dir = base / "skill"
            real_next_ver = Path("/home/andyblam/.pi/agent/skills/codex-persistent-exec/scripts/next-patch-version.sh")
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", real_next_ver.read_text(encoding="utf-8"))
            _make_executable(
                skill_dir / "scripts" / "run-codex.sh",
                f"""#!/usr/bin/env bash
set -euo pipefail
LOG_DIR=""
WORKDIR=""
PROMPT_FILE=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --log-dir) LOG_DIR="$2"; shift 2 ;;
    --cd) WORKDIR="$2"; shift 2 ;;
    --prompt-file) PROMPT_FILE="$2"; shift 2 ;;
    *) shift ;;
  esac
done
mkdir -p "$LOG_DIR"
cp "$PROMPT_FILE" "{prompt_seen}"
MODE="$(cat "{mode_file}")"
RAW_LOG="$LOG_DIR/run.log"
LAST_MSG="$LOG_DIR/run.last.md"
echo "session id: sess-to-99" > "$RAW_LOG"
if [[ "$MODE" == "timeout" ]]; then
  echo "partial-edit" >> "$WORKDIR/app.txt"
  echo "Partial progress before timeout." > "$LAST_MSG"
  echo "STATUS=timeout"
  echo "EXIT_CODE=124"
  echo "ELAPSED_SECONDS=5"
  echo "SESSION_ID=sess-to-99"
  echo "RAW_LOG_FILE=$RAW_LOG"
  echo "LAST_MESSAGE_FILE=$LAST_MSG"
  exit 124
fi
echo "finished-edit" >> "$WORKDIR/app.txt"
echo "Finished remaining work." > "$LAST_MSG"
echo "STATUS=ok"
echo "EXIT_CODE=0"
echo "ELAPSED_SECONDS=2"
echo "SESSION_ID=sess-resumed-100"
echo "RAW_LOG_FILE=$RAW_LOG"
echo "LAST_MESSAGE_FILE=$LAST_MSG"
exit 0
""",
            )
            _make_executable(repo / "tools" / "verify-all.sh", "#!/usr/bin/env bash\necho PASS\n")
            fake_pi = base / "fake-pi.sh"
            _make_executable(
                fake_pi,
                """#!/usr/bin/env bash
echo '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"RELEASE_TAG: v0.2.2\\nRELEASE_URL: https://github.com/zunsxl/e2e-timeout/releases/tag/v0.2.2\\nVERDICT: PASS"}]}}'
""",
            )

            env = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_PI_PROFILE_BIN": str(fake_pi),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
            }
            with _LiveMonitorHarness(repo, env) as h:
                c, _ = h.post_json(
                    "/api/persistence/stage1/start",
                    {"project": h.project_id, "plan_filename": "big-plan.md", "plan_content": "# Big Plan\nDo lots of work.\n", "threads": 6},
                )
                self.assertEqual(c, 200)
                st_to = h.wait_until(lambda s: s["stage1"]["status"] == "timeout")
                self.assertTrue(st_to["stage1"]["pr_draft"])
                self.assertEqual(st_to["stage1"]["pr_url"], "https://github.com/zunsxl/e2e-timeout/pull/77")
                self.assertEqual(st_to["stages"]["orchestrator"]["status"], "idle")
                gh_txt = gh_log.read_text(encoding="utf-8")
                self.assertIn("--draft", gh_txt)
                self.assertIn("[WIP] v0.2.2:", gh_txt)
                self.assertIn("codex exec resume sess-to-99", gh_txt)

                # Now Resume Stage 1 -> completes -> automatically triggers Orchestrator -> Release
                mode_file.write_text("ok", encoding="utf-8")
                c, _ = h.post_json(
                    "/api/persistence/stage/action",
                    {"project": h.project_id, "stage_id": "codex-persistent-exec", "action": "resume"},
                )
                self.assertEqual(c, 200)
                st_done = h.wait_until(
                    lambda s: s["stage1"]["attempt"] == 2
                    and s["stage1"]["status"] == "completed"
                    and s["stages"]["release"]["status"] == "completed"
                )
                self.assertIn("RESUME MODE (prior session `sess-to-99`)", prompt_seen.read_text(encoding="utf-8"))
                self.assertEqual(st_done["stages"]["release"]["verdict"], "PASS")
                # Resume updated the existing v0.2.2 PR branch, marked Draft PR ready, and Stage 6 merged it into main (no duplicate PR!)
                self.assertEqual(st_done["stage1"]["pr_url"], "https://github.com/zunsxl/e2e-timeout/pull/77")
                self.assertFalse(st_done["stage1"]["pr_draft"])
                self.assertTrue(st_done["stages"]["release"]["pr_merged"])
                self.assertEqual(_git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "main")
                self.assertNotIn("v0.2.2-2", _git(repo, "branch", "--list").stdout)
                gh_after = gh_log.read_text(encoding="utf-8")
                self.assertEqual(gh_after.count("pr create"), 1, "Resume must NOT create a duplicate PR")
                self.assertIn("pr ready https://github.com/zunsxl/e2e-timeout/pull/77", gh_after)
                self.assertIn("pr merge https://github.com/zunsxl/e2e-timeout/pull/77 --merge", gh_after)

    def test_e2e_5_per_stage_model_overrides_and_isolated_defaults_propagate_to_pi_profile_argv(self) -> None:
        """Verify Persistence Default Models + per-stage overrides propagate exact --provider/--model/--thinking
        and tool restrictions to pi-profile for Art Reviewer, Code Review, and Stage 6 Release."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, _ = _init_git_repo_with_bare_remote(base, "e2e-models")
            argv_log = base / "pi-argv.jsonl"

            _make_executable(repo / "tools" / "verify-all.sh", "#!/usr/bin/env bash\necho PASS\n")
            fake_pi = base / "fake-pi.py"
            _make_executable(
                fake_pi,
                f"""#!/usr/bin/env python3
import json, sys
with open("{argv_log}", "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "content": [{{"type": "text", "text": "RELEASE_TAG: v0.2.2\\nRELEASE_URL: https://github.com/zunsxl/e2e-models/releases/tag/v0.2.2\\nVERDICT: PASS"}}]}}}}))
""",
            )
            skill_dir = base / "skill"
            _make_executable(skill_dir / "scripts" / "run-codex.sh", "#!/usr/bin/env bash\nexit 0\n")
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", "#!/usr/bin/env bash\necho IN_GIT_REPO=true\necho HAS_GITHUB_REMOTE=false\n")

            env = {
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_PI_PROFILE_BIN": str(fake_pi),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
            }
            with _LiveMonitorHarness(repo, env) as h:
                # Set Standard default to something completely different to prove zero bleed-through
                h.post_json(
                    "/api/defaults/models",
                    {"project": h.project_id, "pipeline": "standard", "roles": {"art-reviewer": {"provider": "opencode-go", "model": "deepseek-v4.1-flash", "thinking": "low"}}},
                )
                # Set Persistence default for art-reviewer
                h.post_json(
                    "/api/defaults/models",
                    {"project": h.project_id, "pipeline": "persistence", "roles": {"art-reviewer": {"provider": "google-ai-ultra", "model": "gemini-2.5-pro", "thinking": "low"}}},
                )
                # Set per-stage overrides for code-review and release
                h.post_json(
                    "/api/persistence/stage/override",
                    {"project": h.project_id, "stage_id": "code-review", "provider": "openai-codex", "model": "gpt-5.4", "thinking": "medium"},
                )
                h.post_json(
                    "/api/persistence/stage/override",
                    {"project": h.project_id, "stage_id": "release", "provider": "antigravity", "model": "gemini-4-neon", "thinking": "xhigh"},
                )

                h.post_json("/api/persistence/stage/action", {"project": h.project_id, "stage_id": "orchestrator", "action": "start"})
                h.wait_until(lambda s: s["stages"]["orchestrator"]["status"] == "completed")

                calls = [json.loads(line) for line in argv_log.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertEqual(len(calls), 3)
                art_call, code_call, rel_call = calls

                # Art Reviewer uses Persistence default (NOT Standard's deepseek) & strictly read-only tools
                self.assertEqual(art_call[0], "art-reviewer")
                self.assertIn("google-ai-ultra", art_call)
                self.assertIn("gemini-2.5-pro", art_call)
                self.assertIn("low", art_call)
                self.assertIn("--tools", art_call)
                self.assertIn("read,grep,find,ls", art_call)

                # Code Review uses its per-stage override & read-only tools
                self.assertEqual(code_call[0], "code-reviewer")
                self.assertIn("openai-codex", code_call)
                self.assertIn("gpt-5.4", code_call)
                self.assertIn("medium", code_call)
                self.assertIn("--tools", code_call)

                # Stage 6 Release uses its per-stage override & full build/release tools (NOT read-only!)
                self.assertEqual(rel_call[0], "orchestrator")
                self.assertIn("antigravity", rel_call)
                self.assertIn("gemini-4-neon", rel_call)
                self.assertIn("xhigh", rel_call)
                self.assertNotIn("--tools", rel_call)
                self.assertIn("--exclude-tools", rel_call)

    def test_e2e_6_security_csrf_origin_size_limit_stop_conflict_and_crash_recovery(self) -> None:
        """Verify CSRF/Origin rejection across all Persistence POST endpoints, >1MB plan rejection,
        --timeout 0 when no time budget in plan, 409 busy guards, clean Stop, and dead-PID crash recovery."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, _ = _init_git_repo_with_bare_remote(base, "e2e-sec")
            args_file = base / "no-budget-args.txt"
            skill_dir = base / "skill"
            _make_executable(
                skill_dir / "scripts" / "run-codex.sh",
                f"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$@" > "{args_file}"
sleep 30
""",
            )
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", "#!/usr/bin/env bash\necho IN_GIT_REPO=true\necho HAS_GITHUB_REMOTE=false\n")

            env = {
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
            }
            with _LiveMonitorHarness(repo, env) as h:
                # 1. CSRF & Origin enforcement on EVERY Persistence POST endpoint
                post_endpoints = [
                    "/api/persistence/stage1/start",
                    "/api/persistence/stage1/stop",
                    "/api/persistence/stage1/resume",
                    "/api/persistence/stage1/reset",
                    "/api/persistence/stage/action",
                    "/api/persistence/stage/override",
                    "/api/persistence/remediate",
                    "/api/persistence/settings",
                ]
                for ep in post_endpoints:
                    c_no_csrf, _ = h.post_json(ep, {"project": h.project_id}, csrf=None)
                    self.assertEqual(c_no_csrf, 403, f"Missing CSRF must be rejected on {ep}")
                    c_bad_csrf, _ = h.post_json(ep, {"project": h.project_id}, csrf="wrong-token")
                    self.assertEqual(c_bad_csrf, 403, f"Invalid CSRF must be rejected on {ep}")
                    c_bad_orig, _ = h.post_json(ep, {"project": h.project_id}, origin="https://evil.example.com")
                    self.assertEqual(c_bad_orig, 403, f"Cross-origin POST must be rejected on {ep}")

                # 2. > 1 MB plan.md upload rejected cleanly with 400
                oversized_plan = "A" * (1048576 + 100)
                c_big, big_body = h.post_json(
                    "/api/persistence/stage1/start",
                    {"project": h.project_id, "plan_filename": "huge.md", "plan_content": oversized_plan, "threads": 6},
                )
                self.assertEqual(c_big, 400)
                self.assertIn("1 MB", big_body["error"])

                # 3. Invalid settings / stage_id rejected with 400
                c_bad_rem, _ = h.post_json("/api/persistence/settings", {"project": h.project_id, "stage_id": "orchestrator", "remediation_passes": 2})
                self.assertEqual(c_bad_rem, 400)
                c_oob_rem, _ = h.post_json("/api/persistence/settings", {"project": h.project_id, "stage_id": "code-review", "remediation_passes": 9})
                self.assertEqual(c_oob_rem, 400)

                # 4. Plan without time budget -> passes --timeout 0; running stage blocks duplicate start & reset (409); Stop kills cleanly
                c_start, _ = h.post_json(
                    "/api/persistence/stage1/start",
                    {"project": h.project_id, "plan_filename": "no-budget.md", "plan_content": "# No Budget Plan\nBuild X.\n", "threads": 6},
                )
                self.assertEqual(c_start, 200)
                # Wait briefly for wrapper script to write args
                deadline = time.time() + 5.0
                while time.time() < deadline and not args_file.is_file():
                    time.sleep(0.05)
                self.assertIn("--timeout\n0\n", args_file.read_text(encoding="utf-8"))

                c_dup, _ = h.post_json(
                    "/api/persistence/stage/action",
                    {"project": h.project_id, "stage_id": "orchestrator", "action": "start"},
                )
                self.assertEqual(c_dup, 409)
                c_rst, _ = h.post_json(
                    "/api/persistence/stage/action",
                    {"project": h.project_id, "stage_id": "codex-persistent-exec", "action": "reset"},
                )
                self.assertEqual(c_rst, 409)

                c_stop, stop_body = h.post_json("/api/persistence/stage1/stop", {"project": h.project_id})
                self.assertEqual(c_stop, 200)
                self.assertEqual(stop_body["state"]["stage1"]["status"], "stopped")

                # 5. Simulate monitor crash leaving dead PID in state.json -> GET state reconciles cleanly to failed
                state_file = repo / ".orchestrator" / "persistence" / "state.json"
                raw = json.loads(state_file.read_text(encoding="utf-8"))
                raw["stages"]["code-review"]["status"] = "running"
                raw["stages"]["code-review"]["pid"] = 999999
                state_file.write_text(json.dumps(raw), encoding="utf-8")

                c_rec, rec_state = h.get_json(f"/api/persistence/state?project={h.project_id}")
                self.assertEqual(c_rec, 200)
                self.assertEqual(rec_state["stages"]["code-review"]["status"], "failed")
                self.assertIn("exited unexpectedly", rec_state["stages"]["code-review"]["error"])

    def test_e2e_7_non_codex_remediation_provider_routes_to_pi_profile_implementer(self) -> None:
        """When Stage 3 (or Remediation default) uses a non-Codex provider (e.g. antigravity/gemini-4-neon),
        Remediation routes cleanly through pi-profile implementer instead of run-codex.sh."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, _ = _init_git_repo_with_bare_remote(base, "e2e-noncodex-rem")
            _git(repo, "checkout", "-q", "-b", "v0.2.2")
            _git(repo, "push", "-q", "-u", "origin", "v0.2.2")

            gate_fix = repo / "noncodex_fix.txt"
            pi_calls_log = base / "pi-calls.jsonl"
            _make_executable(
                repo / "tools" / "verify-all.sh",
                f"""#!/usr/bin/env bash
set -euo pipefail
[[ -f "{gate_fix}" ]] || {{ echo "FAIL: need noncodex_fix.txt"; exit 1; }}
echo "PASS"
""",
            )
            fake_pi = base / "fake-pi.py"
            _make_executable(
                fake_pi,
                f"""#!/usr/bin/env python3
import json, pathlib, sys
role = sys.argv[1]
with open("{pi_calls_log}", "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
if role == "implementer":
    pathlib.Path("{gate_fix}").write_text("fixed by pi-profile implementer\\n", encoding="utf-8")
    print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "content": [{{"type": "text", "text": "Fixed via pi-profile implementer."}}]}}}}))
    sys.exit(0)
print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "content": [{{"type": "text", "text": "RELEASE_TAG: v0.2.2\\nRELEASE_URL: https://github.com/zunsxl/e2e-noncodex-rem/releases/tag/v0.2.2\\nVERDICT: PASS"}}]}}}}))
""",
            )
            skill_dir = base / "skill"
            # Intentionally make run-codex.sh fail if ever called — proving non-Codex remediation skips it!
            _make_executable(skill_dir / "scripts" / "run-codex.sh", "#!/usr/bin/env bash\necho 'SHOULD NOT CALL CODEX' >&2\nexit 99\n")
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", "#!/usr/bin/env bash\necho IN_GIT_REPO=true\necho HAS_GITHUB_REMOTE=false\n")

            env = {
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_PI_PROFILE_BIN": str(fake_pi),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
            }
            with _LiveMonitorHarness(repo, env) as h:
                c, _ = h.post_json(
                    "/api/persistence/stage/override",
                    {"project": h.project_id, "stage_id": "quality-gates", "provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"},
                )
                self.assertEqual(c, 200)

                c, _ = h.post_json("/api/persistence/stage/action", {"project": h.project_id, "stage_id": "orchestrator", "action": "start"})
                self.assertEqual(c, 200)

                final = h.wait_until(lambda s: s["stages"]["orchestrator"]["status"] in ("completed", "failed", "stopped"), timeout=15.0)
                self.assertEqual(final["stages"]["orchestrator"]["status"], "completed")
                self.assertEqual(final["stages"]["release"]["verdict"], "PASS")
                self.assertEqual(len(final["remediations"]), 1)
                self.assertEqual(final["remediations"][0]["provider"], "antigravity")
                self.assertEqual(final["remediations"][0]["model"], "gemini-4-neon")
                self.assertTrue(final["remediations"][0]["commit_sha"])

                calls = [json.loads(ln) for ln in pi_calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                impl_calls = [c for c in calls if c[0] == "implementer"]
                self.assertEqual(len(impl_calls), 1)
                self.assertIn("antigravity", impl_calls[0])
                self.assertIn("gemini-4-neon", impl_calls[0])

    def test_e2e_8_stage6_fails_honestly_when_pr_merge_fails(self) -> None:
        """If Stage 1 opened a PR and gh pr merge fails (e.g. merge conflict), Stage 6 MUST fail
        rather than falsely reporting PASS with an unmerged PR."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, _ = _init_git_repo_with_bare_remote(base, "e2e-merge-fail")
            bin_dir = base / "bin"

            _make_executable(
                bin_dir / "gh",
                """#!/usr/bin/env bash
set -euo pipefail
if [[ "$1" == "repo" && "$2" == "view" ]]; then
  [[ "$*" == *"defaultBranchRef"* ]] && echo "main" || echo '{"name":"e2e-merge-fail"}'
  exit 0
fi
if [[ "$1" == "release" && "$2" == "view" ]]; then echo "v0.2.1"; exit 0; fi
if [[ "$1" == "pr" && "$2" == "create" ]]; then echo "https://github.com/zunsxl/e2e-merge-fail/pull/55"; exit 0; fi
if [[ "$1" == "pr" && "$2" == "view" ]]; then echo '{"state":"OPEN"}'; exit 0; fi
if [[ "$1" == "pr" && "$2" == "merge" ]]; then
  echo "Pull request #55 is not mergeable: merge conflict" >&2
  exit 1
fi
exit 0
""",
            )
            skill_dir = base / "skill"
            real_next_ver = Path("/home/andyblam/.pi/agent/skills/codex-persistent-exec/scripts/next-patch-version.sh")
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", real_next_ver.read_text(encoding="utf-8"))
            _make_executable(
                skill_dir / "scripts" / "run-codex.sh",
                """#!/usr/bin/env bash
set -euo pipefail
LOG_DIR=""
WORKDIR=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --log-dir) LOG_DIR="$2"; shift 2 ;;
    --cd) WORKDIR="$2"; shift 2 ;;
    *) shift ;;
  esac
done
mkdir -p "$LOG_DIR"
echo "edit" >> "$WORKDIR/app.txt"
echo "ok" > "$LOG_DIR/run.last.md"
echo "session id: s1" > "$LOG_DIR/run.log"
echo "STATUS=ok"
echo "EXIT_CODE=0"
echo "ELAPSED_SECONDS=1"
echo "SESSION_ID=s1"
echo "RAW_LOG_FILE=$LOG_DIR/run.log"
echo "LAST_MESSAGE_FILE=$LOG_DIR/run.last.md"
""",
            )
            _make_executable(repo / "tools" / "verify-all.sh", "#!/usr/bin/env bash\necho PASS\n")
            fake_pi = base / "fake-pi.sh"
            _make_executable(
                fake_pi,
                """#!/usr/bin/env bash
echo '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"VERDICT: PASS"}]}}'
""",
            )

            env = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_PI_PROFILE_BIN": str(fake_pi),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
            }
            with _LiveMonitorHarness(repo, env) as h:
                c, _ = h.post_json(
                    "/api/persistence/stage1/start",
                    {"project": h.project_id, "plan_filename": "plan.md", "plan_content": "# Plan\nEdit app.txt.\n", "threads": 4},
                )
                self.assertEqual(c, 200)
                final = h.wait_until(
                    lambda s: s["stages"]["orchestrator"]["status"] in ("completed", "failed", "stopped"),
                    timeout=15.0,
                )
                self.assertEqual(final["stages"]["release"]["status"], "failed")
                self.assertEqual(final["stages"]["release"]["verdict"], "FAIL")
                self.assertFalse(final["stages"]["release"]["pr_merged"])
                self.assertIn("Failed to merge Stage 1 PR", final["stages"]["release"]["error"])
                self.assertEqual(final["stages"]["orchestrator"]["status"], "failed")


if __name__ == "__main__":
    unittest.main()
