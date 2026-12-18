#!/usr/bin/env python3
"""Comprehensive End-to-End (E2E) test suite for the Persistence Pipeline.

Exercises real HTTP requests through server.WorkflowHandler, real Git repositories
(branching, PR checkout, committing, pushing to a bare remote), real process
groups, stubbed Codex/pi-profile/gh binaries, automatic [PERSISTENT] PR polling
& activation, multi-stage Orchestrator supervision, per-stage remediation loops,
Stage 5 Release gating, Resume semantics, model routing propagation, CSRF/Origin
security, and crash recovery.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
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


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _install_fake_gh(bin_dir: Path, script_py: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    py_path = bin_dir / "fake_gh.py"
    py_path.write_text(script_py, encoding="utf-8", newline="\n")
    _make_executable(bin_dir / "gh", f"#!/usr/bin/env bash\nexec {sys.executable!r} {str(py_path)!r} \"$@\"\n")
    (bin_dir / "gh.cmd").write_text(f'@"{sys.executable}" "{py_path}" %*\r\n', encoding="utf-8")
    return py_path


_TEMPLATE_GIT_LOCK = threading.Lock()
_TEMPLATE_GIT_DIR: str | None = None
_TEMPLATE_GIT_PAIR: tuple[Path, Path] | None = None


def _rm_readonly(func, path, _exc) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


_BASH_EMIT_VERDICT_FN = """_emit_verdict() {
  local role="$1" verdict="$2" note="$3"
  local sha
  sha="$(git rev-parse --verify HEAD 2>/dev/null || echo 1234567890abcdef)"
  python3 - "$role" "$verdict" "$sha" "$note" <<'PYEOF'
import json, sys
role, verdict, sha, note = sys.argv[1:5]
issues = [] if verdict in ("PASS", "SKIP") else [{"severity": "HIGH", "path": "src/fix.txt", "summary": note, "fix": "resolve blocking issue"}]
vj = {"schemaVersion": 1, "role": role, "verdict": verdict, "head_sha": sha, "merge_hold_detected": False, "checks_run": [], "blocking_issues": issues}
txt = f"{note}\\nVERDICT_JSON:\\n```json\\n{json.dumps(vj)}\\n```\\nVERDICT: {verdict}"
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": txt}]}}))
PYEOF
}
"""

_PY_EMIT_VERDICT_FN = """
def _emit_verdict(role, verdict, note):
    import json as _j, subprocess as _sp
    _p = _sp.run(["git", "rev-parse", "--verify", "HEAD"], stdout=_sp.PIPE, stderr=_sp.DEVNULL, text=True, check=False)
    _sha = (_p.stdout.strip() if _p.returncode == 0 and _p.stdout.strip() else "1234567890abcdef")
    _issues = [] if verdict in ("PASS", "SKIP") else [{"severity": "HIGH", "path": "src/fix.txt", "summary": note, "fix": "resolve blocking issue"}]
    _vj = {"schemaVersion": 1, "role": role, "verdict": verdict, "head_sha": _sha, "merge_hold_detected": False, "checks_run": [], "blocking_issues": _issues}
    _txt = f"{note}\\nVERDICT_JSON:\\n```json\\n{_j.dumps(_vj)}\\n```\\nVERDICT: {verdict}"
    print(_j.dumps({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": _txt}]}}))
"""


def _cleanup_git_template() -> None:
    global _TEMPLATE_GIT_DIR, _TEMPLATE_GIT_PAIR
    tpl_dir = _TEMPLATE_GIT_DIR
    _TEMPLATE_GIT_DIR = None
    _TEMPLATE_GIT_PAIR = None
    if tpl_dir and os.path.isdir(tpl_dir):
        if sys.version_info >= (3, 12):
            shutil.rmtree(tpl_dir, onexc=_rm_readonly)
        else:
            shutil.rmtree(tpl_dir, onerror=_rm_readonly)


atexit.register(_cleanup_git_template)


def _get_template_git_repo_pair() -> tuple[Path, Path]:
    global _TEMPLATE_GIT_DIR, _TEMPLATE_GIT_PAIR
    with _TEMPLATE_GIT_LOCK:
        if _TEMPLATE_GIT_PAIR is not None:
            tpl_repo, tpl_bare = _TEMPLATE_GIT_PAIR
            if tpl_repo.is_dir() and tpl_bare.is_dir():
                return tpl_repo, tpl_bare
        tpl_root = Path(tempfile.mkdtemp(prefix="e2e-git-template-"))
        _TEMPLATE_GIT_DIR = str(tpl_root)
        bare = tpl_root / "template.git"
        bare.mkdir(parents=True)
        _git(bare, "init", "--bare", "-q", "-b", "main")

        repo = tpl_root / "template"
        repo.mkdir(parents=True)
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.email", "e2e@example.com")
        _git(repo, "config", "user.name", "E2E Tester")
        _git(repo, "remote", "add", "origin", str(bare))

        (repo / "VERSION").write_text("v0.2.1\n", encoding="utf-8", newline="\n")
        (repo / "package.json").write_text('{\n  "name": "e2e-repo",\n  "version": "0.2.1"\n}\n', encoding="utf-8", newline="\n")
        (repo / "Cargo.toml").write_text('[package]\nname = "e2e-repo"\nversion = "9.9.9"\n', encoding="utf-8", newline="\n")
        (repo / "app.txt").write_text("initial\n", encoding="utf-8", newline="\n")
        (repo / ".orchestrator").mkdir()
        (repo / ".gitignore").write_text(".orchestrator/\n", encoding="utf-8", newline="\n")

        _git(repo, "add", "VERSION", "package.json", "Cargo.toml", "app.txt", ".gitignore")
        _git(repo, "commit", "-q", "-m", "Initial commit")
        _git(repo, "tag", "v0.2.1")
        _git(repo, "push", "-q", "-u", "origin", "main")
        _git(repo, "push", "-q", "origin", "v0.2.1")
        _TEMPLATE_GIT_PAIR = (repo, bare)
        return repo, bare


def _bare_branch_exists(bare: Path, branch: str) -> bool:
    if (bare / "refs" / "heads" / branch).is_file():
        return True
    packed = bare / "packed-refs"
    if packed.is_file():
        needle = f" refs/heads/{branch}"
        for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.endswith(needle):
                return True
    return False


def _push_feature_pr_branch(base_dir: Path, bare: Path, branch: str, filename: str, content: str, msg: str = "PR change") -> str:
    """Create a commit on `branch` from a lightweight local clone of `bare` and push it to `origin`."""
    clone_dir = base_dir / f".pr-author-{bare.name}"
    branch_exists = _bare_branch_exists(bare, branch)
    if not (clone_dir / ".git").exists():
        subprocess.run(["git", "clone", "-q", "--shared", str(bare), str(clone_dir)], check=True)
    else:
        _git(clone_dir, "fetch", "-q", "origin")

    if branch_exists:
        _git(clone_dir, "checkout", "-q", "-B", branch, f"origin/{branch}")
    else:
        _git(clone_dir, "checkout", "-q", "-B", branch, "origin/main")

    target = clone_dir / filename
    existed = target.is_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    if existed:
        _git(
            clone_dir,
            "-c",
            "user.email=author@example.com",
            "-c",
            "user.name=PR Author",
            "commit",
            "-q",
            "-m",
            msg,
            "--",
            filename,
        )
    else:
        _git(clone_dir, "add", filename)
        _git(
            clone_dir,
            "-c",
            "user.email=author@example.com",
            "-c",
            "user.name=PR Author",
            "commit",
            "-q",
            "-m",
            msg,
        )
    _git(clone_dir, "push", "-q", "origin", branch)
    ref_file = bare / "refs" / "heads" / branch
    if ref_file.is_file():
        return ref_file.read_text(encoding="utf-8").strip()
    return _git(clone_dir, "rev-parse", "HEAD").stdout.strip()


def _init_git_repo_with_bare_remote(base_dir: Path, name: str = "e2e-repo") -> tuple[Path, Path]:
    tpl_repo, tpl_bare = _get_template_git_repo_pair()
    bare = base_dir / f"{name}.git"
    repo = base_dir / name
    shutil.copytree(tpl_bare, bare)
    shutil.copytree(tpl_repo, repo)
    _git(repo, "remote", "set-url", "origin", str(bare))
    return repo, bare


class _LiveMonitorHarness:
    """Context manager spinning up a real ThreadingHTTPServer + isolated env vars."""

    def __init__(self, repo: Path, env_overrides: dict[str, str], *, github_slug: str = ""):
        self.repo = repo
        self.env_overrides = env_overrides
        self.github_slug = github_slug
        self._prev_env: dict[str, str | None] = {}
        self._prev_cfg = None
        self._prev_run_cmd = None
        self._prev_models_cache = None
        self.httpd: ThreadingHTTPServer | None = None
        self.base_url = ""
        self.project_id = ""

    def __enter__(self) -> "_LiveMonitorHarness":
        merged_env = {
            "PERSISTENCE_REVIEW_STAGGER_SEC": "0",
            "WORKFLOW_PERSISTENCE_WORKSPACES_DIR": str(self.repo.parent / ".monitor-workspaces"),
            **self.env_overrides,
        }
        for k, v in merged_env.items():
            self._prev_env[k] = os.environ.get(k)
            os.environ[k] = v
        self._prev_cfg = server.WorkflowHandler.config
        self._prev_run_cmd = server.run_cmd
        self._prev_models_cache = server._MODELS_CACHE
        orig_run_cmd = server.run_cmd

        def _fast_models_cmd(cmd, *args, **kwargs):
            if isinstance(cmd, (list, tuple)) and "--list-models" in cmd:
                return (
                    "provider model context max-out thinking images\n"
                    "antigravity gemini-4-neon 1M 64k yes yes\n"
                    "google-ai-ultra gemini-2.5-pro 1M 64k yes yes\n"
                    "openai-codex gpt-5.4 400k 128k yes yes\n"
                    "openai-codex gpt-6.3-astra 400k 128k yes yes\n"
                    "opencode-go deepseek-v4.1-flash 128k 16k yes no\n"
                )
            return orig_run_cmd(cmd, *args, **kwargs)

        server.run_cmd = _fast_models_cmd
        server._MODELS_CACHE = None
        cfg = server.MonitorConfig([self.repo], [])
        if self.github_slug:
            orig_get = cfg.get_projects

            def _patched():
                projs = orig_get()
                for p in projs:
                    p["github_slug"] = self.github_slug
                return projs

            cfg.get_projects = _patched  # type: ignore[method-assign]
        server.WorkflowHandler.config = cfg
        proj, _ = server.WorkflowHandler.config.resolve_project(None)
        self.project_id = proj["id"]
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
        port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        t = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        t.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
        server.WorkflowHandler.config = self._prev_cfg
        if self._prev_run_cmd is not None:
            server.run_cmd = self._prev_run_cmd
        server._MODELS_CACHE = self._prev_models_cache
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

    def wait_until(self, predicate, *, timeout: float = 15.0, interval: float = 0.02) -> dict:
        deadline = time.time() + timeout
        last_state: dict = {}
        while time.time() < deadline:
            code, st = self.get_json(f"/api/persistence/state?project={self.project_id}")
            if code == 200:
                last_state = st
                if predicate(st):
                    return st
            time.sleep(interval)
        raise AssertionError(f"Timed out waiting for persistence state predicate. Last state: {json.dumps(last_state, indent=2)}")


class TestPersistencePipelineE2E(unittest.TestCase):
    def test_e2e_1_full_happy_path_real_git_pr_orchestrator_and_github_release(self) -> None:
        """Full E2E: Auto PR Watcher detects open [PERSISTENT] PR -> checks out PR branch
        -> immediately activates Orchestrator -> Stage 2 Gates -> Stage 3 Art -> Stage 4 Code -> Stage 5 Release (merges PR & releases)."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, bare = _init_git_repo_with_bare_remote(base, "e2e-happy")
            # Put real deterministic verify script on main & push so PR branch inherits it
            _make_executable(
                repo / "tools" / "verify-all.sh",
                "#!/usr/bin/env bash\nset -euo pipefail\ngrep -q 'feature-implemented' app.txt\necho 'ALL CHECKS PASSED'\n",
            )
            _git(repo, "add", "tools/verify-all.sh")
            _git(repo, "commit", "-q", "-m", "Add verify script")
            _git(repo, "push", "-q", "origin", "main")

            # External author pushes feature PR branch to bare remote
            pr_sha = _push_feature_pr_branch(base, bare, "feat/persistence-42", "app.txt", "initial\nfeature-implemented\n", "Implement feature")

            bin_dir = base / "bin"
            gh_log = base / "gh-calls.log"
            pr_url = "https://github.com/zunsxl/e2e-happy/pull/42"
            _install_fake_gh(
                bin_dir,
                f"""import json, subprocess, sys
from pathlib import Path
Path({str(gh_log)!r}).open("a", encoding="utf-8").write(" ".join(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if args[:2] == ["pr", "list"]:
    print(json.dumps([{{
        "number": 42,
        "title": "[PERSISTENT] Implement feature cleanly",
        "body": "Ship feature-implemented in app.txt.",
        "headRefName": "feat/persistence-42",
        "baseRefName": "main",
        "headRefOid": {pr_sha!r},
        "url": {pr_url!r},
        "updatedAt": "2026-12-16T12:00:00Z",
        "createdAt": "2026-12-16T12:00:00Z",
        "author": {{"login": "alice"}},
        "isDraft": False,
        "state": "OPEN",
    }}]))
    sys.exit(0)
if args[:2] == ["pr", "view"]:
    print(json.dumps({{"state": "OPEN"}}))
    sys.exit(0)
if args[:2] == ["pr", "merge"]:
    repo_dir = {str(repo)!r}
    subprocess.run(["git", "-C", repo_dir, "fetch", "-q", "origin", "feat/persistence-42"], check=True)
    subprocess.run(["git", "-C", repo_dir, "checkout", "-q", "main"], check=True)
    subprocess.run(["git", "-C", repo_dir, "merge", "-q", "--no-ff", "FETCH_HEAD", "-m", "Merge PR #42"], check=True)
    subprocess.run(["git", "-C", repo_dir, "push", "-q", "origin", "main"], check=True)
    print("Merged pull request #42")
    sys.exit(0)
if args[:2] == ["release", "view"]:
    print("v0.2.1")
    sys.exit(0)
if args[:2] == ["repo", "view"]:
    print("main" if "defaultBranchRef" in " ".join(args) else json.dumps({{"name": "e2e-happy"}}))
    sys.exit(0)
sys.exit(0)
""",
            )

            skill_dir = base / "skill"
            real_next_ver = persistence_pipeline.BUNDLED_SKILL / "scripts/next-patch-version.sh"
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", real_next_ver.read_text(encoding="utf-8"))
            _make_executable(skill_dir / "scripts" / "run-codex.sh", "#!/usr/bin/env bash\nexit 0\n")

            fake_pi = base / "fake-pi-profile.sh"
            _make_executable(
                fake_pi,
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                + _BASH_EMIT_VERDICT_FN
                + """ROLE="${WORKFLOW_AGENT_ROLE:-implementer}"
if [[ "$ROLE" == "art-reviewer" ]]; then
  _emit_verdict "art-reviewer" "PASS" "No art regressions."
  exit 0
fi
if [[ "$ROLE" == "code-reviewer" ]]; then
  _emit_verdict "code-reviewer" "PASS" "Clean diff & tests green."
  exit 0
fi
if [[ "$ROLE" == "implementer" ]]; then
  git tag -f v0.2.2 >/dev/null 2>&1 || true
  git push -f origin refs/tags/v0.2.2 >/dev/null 2>&1 || true
  echo '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"Release build & GitHub Release published.\\nRELEASE_TAG: v0.2.2\\nRELEASE_URL: https://github.com/zunsxl/e2e-happy/releases/tag/v0.2.2\\nVERDICT: PASS"}]}}'
  exit 0
fi
exit 1
""",
            )

            env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_AGY_BIN": str(fake_pi),
                "PERSISTENCE_CODEX_BIN": str(fake_pi),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std-defaults.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers-defaults.json"),
                "CODEX_PERSISTENT_EXEC_LOCK_DIR": str(base / "locks"),
            }
            with _LiveMonitorHarness(repo, env, github_slug="zunsxl/e2e-happy") as h:
                # Repo starts on main without the PR change
                self.assertNotIn("feature-implemented", (repo / "app.txt").read_text(encoding="utf-8"))

                code, resp = h.post_json("/api/persistence/pr-watch/poll", {"project": h.project_id})
                self.assertEqual(code, 200)
                self.assertTrue(resp["ok"])
                self.assertEqual(resp["poll"]["activated_pr"]["number"], 42)

                final = h.wait_until(
                    lambda s: s["stages"]["orchestrator"]["status"] in ("completed", "failed", "stopped")
                    and s["stages"]["release"]["status"] in ("completed", "failed", "stopped"),
                    timeout=20.0,
                )

                # Verify grabbed PR metadata + full chain + deterministic merge into main
                self.assertEqual(final["active_pr"]["number"], 42)
                self.assertEqual(final["active_pr"]["head_branch"], "feat/persistence-42")
                self.assertEqual(final["stages"]["orchestrator"]["status"], "completed")
                self.assertEqual(final["stages"]["quality-gates"]["verdict"], "PASS")
                self.assertEqual(final["stages"]["art-reviewer"]["verdict"], "PASS")
                self.assertEqual(final["stages"]["code-review"]["verdict"], "PASS")
                self.assertEqual(final["stages"]["release"]["status"], "completed")
                self.assertEqual(final["stages"]["release"]["verdict"], "PASS")
                self.assertTrue(final["stages"]["release"]["pr_merged"])
                self.assertEqual(final["stages"]["release"]["pr_url"], pr_url)
                self.assertEqual(final["stages"]["release"]["release_tag"], "v0.2.2")
                self.assertEqual(
                    final["stages"]["release"]["release_url"],
                    "https://github.com/zunsxl/e2e-happy/releases/tag/v0.2.2",
                )
                self.assertIn("feature-implemented", (repo / "app.txt").read_text(encoding="utf-8"))
                self.assertIn(f"pr merge {pr_url} --merge", gh_log.read_text(encoding="utf-8"))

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
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                + _BASH_EMIT_VERDICT_FN
                + f"""ROLE="${{WORKFLOW_AGENT_ROLE:-implementer}}"
if [[ "$ROLE" == "art-reviewer" ]]; then
  if [[ ! -f "{art_fix}" ]]; then
    _emit_verdict "art-reviewer" "FAIL" "Missing art_fix.txt"
    exit 0
  fi
  _emit_verdict "art-reviewer" "PASS" "Art ok"
  exit 0
fi
if [[ "$ROLE" == "code-reviewer" ]]; then
  if [[ ! -f "{code_fix}" ]]; then
    _emit_verdict "code-reviewer" "FAIL" "Missing code_fix.txt"
    exit 0
  fi
  _emit_verdict "code-reviewer" "PASS" "Code ok"
  exit 0
fi
if [[ "$ROLE" == "implementer" ]]; then
  git tag -f v0.2.2 >/dev/null 2>&1 || true
  git push -f origin refs/tags/v0.2.2 >/dev/null 2>&1 || true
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
                "PERSISTENCE_AGY_BIN": str(fake_pi),
                "PERSISTENCE_CODEX_BIN": str(fake_pi),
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
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                + _BASH_EMIT_VERDICT_FN
                + f"""ROLE="${{WORKFLOW_AGENT_ROLE:-implementer}}"
echo "$ROLE" >> "{call_log}"
if [[ "$ROLE" == "art-reviewer" ]]; then
  _emit_verdict "art-reviewer" "PASS" "Art pass"
  exit 0
fi
if [[ "$ROLE" == "code-reviewer" ]]; then
  if [[ ! -f "{code_ok}" ]]; then
    _emit_verdict "code-reviewer" "FAIL" "Blocking bug"
    exit 0
  fi
  _emit_verdict "code-reviewer" "PASS" "Code pass"
  exit 0
fi
if [[ "$ROLE" == "implementer" ]]; then
  if [[ ! -f "{rel_ok}" ]]; then
    echo '{{"type":"message_end","message":{{"role":"assistant","content":[{{"type":"text","text":"Build failed\\nVERDICT: FAIL"}}]}}}}'
    exit 0
  fi
  git tag -f v0.2.2 >/dev/null 2>&1 || true
  git push -f origin refs/tags/v0.2.2 >/dev/null 2>&1 || true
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
                "PERSISTENCE_AGY_BIN": str(fake_pi),
                "PERSISTENCE_CODEX_BIN": str(fake_pi),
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
                self.assertEqual(calls_run2, ["code-reviewer", "implementer"])
                self.assertEqual(st2["stages"]["code-review"]["verdict"], "PASS")
                self.assertEqual(st2["stages"]["release"]["status"], "failed")

                # Fix release issue; resume Orchestrator -> jumps DIRECTLY to Release (skips Gates, Art, AND Code!)
                call_log.write_text("", encoding="utf-8")
                rel_ok.write_text("ok", encoding="utf-8")
                c, _ = h.post_json("/api/persistence/stage/action", {"project": h.project_id, "stage_id": "orchestrator", "action": "resume"})
                self.assertEqual(c, 200)
                st3 = h.wait_until(lambda s: s["stages"]["orchestrator"]["attempt"] == 3 and s["stages"]["orchestrator"]["status"] == "completed")
                calls_run3 = [ln.strip() for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(calls_run3, ["implementer"])
                self.assertEqual(st3["stages"]["release"]["status"], "completed")
                self.assertEqual(st3["stages"]["release"]["verdict"], "PASS")

    def test_e2e_4_pr_watch_ignores_drafts_and_non_persistence_prs_dedups_shas_and_reactivates_on_new_push(self) -> None:
        """Auto PR Watch ignores PRs without [PERSISTENT] and skips Draft [PERSISTENT] PRs,
        auto-activates ready [PERSISTENT] PRs, deduplicates already-processed head SHAs,
        and immediately re-activates when a new commit is pushed to the PR branch."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, bare = _init_git_repo_with_bare_remote(base, "e2e-prwatch")
            _make_executable(repo / "tools" / "verify-all.sh", "#!/usr/bin/env bash\necho PASS\n")
            _git(repo, "add", "tools/verify-all.sh")
            _git(repo, "commit", "-q", "-m", "Add verify script")
            _git(repo, "push", "-q", "origin", "main")

            pr_sha_1 = _push_feature_pr_branch(base, bare, "feat/pers-73", "app.txt", "initial\nrev-1\n", "Rev 1")
            pr_feed_file = base / "pr-feed.json"
            pr_url = "https://github.com/zunsxl/e2e-prwatch/pull/73"

            def _write_feed(prs: list[dict]) -> None:
                pr_feed_file.write_text(json.dumps(prs), encoding="utf-8")

            # Initially: a non-persistence PR and a Draft [PERSISTENT] PR -> NEITHER should auto-activate
            _write_feed([
                {
                    "number": 71,
                    "title": "Regular refactor PR",
                    "body": "No marker",
                    "headRefName": "feat/regular",
                    "baseRefName": "main",
                    "headRefOid": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    "url": "https://github.com/zunsxl/e2e-prwatch/pull/71",
                    "updatedAt": "2026-12-16T11:00:00Z",
                    "createdAt": "2026-12-16T11:00:00Z",
                    "author": {"login": "bob"},
                    "isDraft": False,
                    "state": "OPEN",
                },
                {
                    "number": 72,
                    "title": "[PERSISTENT] Draft WIP work",
                    "body": "Still in progress",
                    "headRefName": "feat/pers-72-draft",
                    "baseRefName": "main",
                    "headRefOid": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                    "url": "https://github.com/zunsxl/e2e-prwatch/pull/72",
                    "updatedAt": "2026-12-16T11:05:00Z",
                    "createdAt": "2026-12-16T11:05:00Z",
                    "author": {"login": "bob"},
                    "isDraft": True,
                    "state": "OPEN",
                },
            ])

            bin_dir = base / "bin"
            _install_fake_gh(
                bin_dir,
                f"""import json, sys
from pathlib import Path
args = sys.argv[1:]
if args[:2] == ["pr", "list"]:
    print(Path({str(pr_feed_file)!r}).read_text(encoding="utf-8"))
    sys.exit(0)
if args[:2] == ["pr", "view"]:
    print(json.dumps({{"state": "MERGED"}}))
    sys.exit(0)
if args[:2] == ["release", "view"]:
    print("v0.2.1")
    sys.exit(0)
if args[:2] == ["repo", "view"]:
    print("main" if "defaultBranchRef" in " ".join(args) else json.dumps({{"name": "e2e-prwatch"}}))
    sys.exit(0)
sys.exit(0)
""",
            )
            skill_dir = base / "skill"
            _make_executable(
                skill_dir / "scripts" / "next-patch-version.sh",
                "#!/usr/bin/env bash\necho IN_GIT_REPO=true\necho HAS_GITHUB_REMOTE=true\necho DEFAULT_BRANCH=main\necho NEXT_TAG=v0.2.2\n",
            )
            _make_executable(skill_dir / "scripts" / "run-codex.sh", "#!/usr/bin/env bash\nexit 0\n")

            fake_pi = base / "fake-pi.sh"
            _make_executable(
                fake_pi,
                "#!/usr/bin/env bash\n"
                + _BASH_EMIT_VERDICT_FN
                + """ROLE="${WORKFLOW_AGENT_ROLE:-implementer}"
cat >/dev/null || true
if [[ "$ROLE" == "implementer" ]]; then
  git tag -f v0.2.2 >/dev/null 2>&1 || true
  git push -f origin refs/tags/v0.2.2 >/dev/null 2>&1 || true
  echo '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"RELEASE_TAG: v0.2.2\\nRELEASE_URL: https://github.com/zunsxl/e2e-prwatch/releases/tag/v0.2.2\\nVERDICT: PASS"}]}}'
  exit 0
fi
_emit_verdict "$ROLE" "PASS" "Reviewed ok."
""",
            )

            env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_AGY_BIN": str(fake_pi),
                "PERSISTENCE_CODEX_BIN": str(fake_pi),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
                "CODEX_PERSISTENT_EXEC_LOCK_DIR": str(base / "locks"),
            }
            with _LiveMonitorHarness(repo, env, github_slug="zunsxl/e2e-prwatch") as h:
                # Poll 1: PR #71 ignored (no marker), PR #72 visible in watch list but NOT auto-activated (draft)
                c1, r1 = h.post_json("/api/persistence/pr-watch/poll", {"project": h.project_id})
                self.assertEqual(c1, 200)
                self.assertIsNone(r1["poll"]["activated_pr"])
                self.assertEqual([p["number"] for p in r1["poll"]["open_matching_prs"]], [72])
                self.assertEqual(r1["state"]["stages"]["orchestrator"]["status"], "idle")

                # Poll 2: Ready [PERSISTENT] PR #73 appears -> auto-grabbed & completes pipeline!
                _write_feed([
                    {
                        "number": 72,
                        "title": "[PERSISTENT] Draft WIP work",
                        "body": "Still in progress",
                        "headRefName": "feat/pers-72-draft",
                        "baseRefName": "main",
                        "headRefOid": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                        "url": "https://github.com/zunsxl/e2e-prwatch/pull/72",
                        "updatedAt": "2026-12-16T11:05:00Z",
                        "createdAt": "2026-12-16T11:05:00Z",
                        "author": {"login": "bob"},
                        "isDraft": True,
                        "state": "OPEN",
                    },
                    {
                        "number": 73,
                        "title": "Fix bug [persistent] in parser",
                        "body": "Ready for persistence pipeline.",
                        "headRefName": "feat/pers-73",
                        "baseRefName": "main",
                        "headRefOid": pr_sha_1,
                        "url": pr_url,
                        "updatedAt": "2026-12-16T11:10:00Z",
                        "createdAt": "2026-12-16T11:10:00Z",
                        "author": {"login": "alice"},
                        "isDraft": False,
                        "state": "OPEN",
                    },
                ])
                c2, r2 = h.post_json("/api/persistence/pr-watch/poll", {"project": h.project_id})
                self.assertEqual(c2, 200)
                self.assertEqual(r2["poll"]["activated_pr"]["number"], 73)
                st1 = h.wait_until(
                    lambda s: s["stages"]["orchestrator"]["status"] == "completed"
                    and s["stages"]["release"]["status"] == "completed"
                )
                self.assertEqual(st1["active_pr"]["head_sha"], pr_sha_1)
                ws1 = Path(st1["project"]["workspace_path"])
                self.assertIn("rev-1", (ws1 / "app.txt").read_text(encoding="utf-8"))
                self.assertEqual((repo / "app.txt").read_text(encoding="utf-8"), "initial\n")

                # Poll 3: Same PR #73 with same head_sha -> deduplicated (no duplicate activation!)
                c3, r3 = h.post_json("/api/persistence/pr-watch/poll", {"project": h.project_id})
                self.assertEqual(c3, 200)
                self.assertIsNone(r3["poll"]["activated_pr"])

                # Poll 4: New commit pushed to PR #73 (new head_sha) -> auto-reactivates cleanly!
                pr_sha_2 = _push_feature_pr_branch(base, bare, "feat/pers-73", "app.txt", "initial\nrev-1\nrev-2\n", "Rev 2")
                self.assertNotEqual(pr_sha_1, pr_sha_2)
                _write_feed([
                    {
                        "number": 73,
                        "title": "Fix bug [persistent] in parser",
                        "body": "Updated with rev-2.",
                        "headRefName": "feat/pers-73",
                        "baseRefName": "main",
                        "headRefOid": pr_sha_2,
                        "url": pr_url,
                        "updatedAt": "2026-12-16T11:20:00Z",
                        "createdAt": "2026-12-16T11:10:00Z",
                        "author": {"login": "alice"},
                        "isDraft": False,
                        "state": "OPEN",
                    },
                ])
                c4, r4 = h.post_json("/api/persistence/pr-watch/poll", {"project": h.project_id})
                self.assertEqual(c4, 200)
                self.assertEqual(r4["poll"]["activated_pr"]["number"], 73)
                self.assertEqual(r4["poll"]["activated_pr"]["head_sha"], pr_sha_2)
                st2 = h.wait_until(
                    lambda s: s["active_pr"]["head_sha"] == pr_sha_2
                    and s["stages"]["orchestrator"]["status"] == "completed"
                    and s["stages"]["release"]["status"] == "completed"
                )
                ws2 = Path(st2["project"]["workspace_path"])
                self.assertIn("rev-2", (ws2 / "app.txt").read_text(encoding="utf-8"))
                self.assertEqual(st2["pr_watch"]["processed_prs"]["73"]["head_sha"], pr_sha_2)

    def test_e2e_5_per_stage_model_overrides_and_isolated_defaults_propagate_to_pi_profile_argv(self) -> None:
        """Verify Persistence Default Models + per-stage overrides propagate exact --provider/--model/--thinking
        and tool restrictions to pi-profile for Art Reviewer, Code Review, and Stage 5 Release."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, _ = _init_git_repo_with_bare_remote(base, "e2e-models")
            argv_log = base / "pi-argv.jsonl"

            _make_executable(repo / "tools" / "verify-all.sh", "#!/usr/bin/env bash\necho PASS\n")
            fake_pi = base / "fake-pi.py"
            _make_executable(
                fake_pi,
                "#!/usr/bin/env python3\n"
                + _PY_EMIT_VERDICT_FN
                + f"""import json, os, subprocess, sys
role = os.environ.get("WORKFLOW_AGENT_ROLE", "implementer")
with open({str(argv_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"role": role, "argv": sys.argv[1:]}}) + "\\n")
if role == "implementer":
    subprocess.run(["git", "tag", "-f", "v0.2.2"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["git", "push", "-f", "origin", "refs/tags/v0.2.2"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "content": [{{"type": "text", "text": "RELEASE_TAG: v0.2.2\\nRELEASE_URL: https://github.com/zunsxl/e2e-models/releases/tag/v0.2.2\\nVERDICT: PASS"}}]}}}}))
else:
    _emit_verdict(role, "PASS", "Reviewed ok.")
""",
            )
            skill_dir = base / "skill"
            _make_executable(skill_dir / "scripts" / "run-codex.sh", "#!/usr/bin/env bash\nexit 0\n")
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", "#!/usr/bin/env bash\necho IN_GIT_REPO=true\necho HAS_GITHUB_REMOTE=false\n")

            env = {
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_AGY_BIN": str(fake_pi),
                "PERSISTENCE_CODEX_BIN": str(fake_pi),
                "PERSISTENCE_REVIEW_STAGGER_SEC": "0.35",
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
                "CODEX_PERSISTENT_EXEC_LOCK_DIR": str(base / "locks"),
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

                # Art Reviewer uses Persistence default (NOT Standard's deepseek) & strictly read-only `--mode plan`
                self.assertEqual(art_call["role"], "art-reviewer")
                self.assertIn("gemini-2.5-pro", art_call["argv"])
                self.assertIn("low", art_call["argv"])
                self.assertIn("--mode", art_call["argv"])
                self.assertEqual(art_call["argv"][art_call["argv"].index("--mode") + 1], "plan")

                # Code Review uses its per-stage override (openai-codex -> `codex exec -s read-only`)
                self.assertEqual(code_call["role"], "code-reviewer")
                self.assertEqual(code_call["argv"][0], "exec")
                self.assertIn("gpt-5.4", code_call["argv"])
                self.assertIn("model_reasoning_effort=medium", code_call["argv"])
                self.assertEqual(code_call["argv"][code_call["argv"].index("-s") + 1], "read-only")

                # Stage 5 Release uses its per-stage override (`agy --mode auto --effort xhigh`)
                self.assertEqual(rel_call["role"], "implementer")
                self.assertIn("gemini-4-neon", rel_call["argv"])
                self.assertIn("xhigh", rel_call["argv"])
                self.assertEqual(rel_call["argv"][rel_call["argv"].index("--mode") + 1], "auto")

    def test_e2e_6_security_csrf_origin_removed_stage1_stop_conflict_and_crash_recovery(self) -> None:
        """Verify CSRF/Origin rejection across all Persistence POST endpoints, 404 on removed Stage 1 endpoints,
        400 on invalid inputs, 409 busy guards, clean Stop, and dead-PID crash recovery."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, _ = _init_git_repo_with_bare_remote(base, "e2e-sec")
            started_flag = base / "gate-started.txt"
            _make_executable(
                repo / "tools" / "verify-all.sh",
                f"""#!/usr/bin/env bash
set -euo pipefail
echo started > "{started_flag.as_posix()}"
sleep 30
""",
            )
            skill_dir = base / "skill"
            _make_executable(skill_dir / "scripts" / "run-codex.sh", "#!/usr/bin/env bash\nexit 0\n")
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", "#!/usr/bin/env bash\necho IN_GIT_REPO=true\necho HAS_GITHUB_REMOTE=false\n")

            env = {
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
                "CODEX_PERSISTENT_EXEC_LOCK_DIR": str(base / "locks"),
            }
            with _LiveMonitorHarness(repo, env) as h:
                # 1. CSRF & Origin enforcement on EVERY Persistence POST endpoint
                post_endpoints = [
                    "/api/persistence/pr-watch/poll",
                    "/api/persistence/pr-watch/activate",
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

                # 2. Removed Stage 1 endpoints return 404 (not active)
                for removed_ep in (
                    "/api/persistence/stage1/start",
                    "/api/persistence/stage1/stop",
                    "/api/persistence/stage1/resume",
                    "/api/persistence/stage1/reset",
                ):
                    req = urllib.request.Request(
                        f"{h.base_url}{removed_ep}",
                        data=json.dumps({"project": h.project_id}).encode("utf-8"),
                        headers={
                            "Content-Type": "application/json",
                            "Origin": h.base_url,
                            "X-CSRF-Token": server.CSRF_TOKEN,
                        },
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req, timeout=5)
                    self.assertEqual(ctx.exception.code, 404, f"Removed endpoint {removed_ep} must return 404")

                # 3. Invalid pr_number & invalid settings / stage_id rejected with 400
                c_bad_pr, _ = h.post_json("/api/persistence/pr-watch/activate", {"project": h.project_id, "pr_number": "abc"})
                self.assertEqual(c_bad_pr, 400)
                c_bad_rem, _ = h.post_json("/api/persistence/settings", {"project": h.project_id, "stage_id": "orchestrator", "remediation_passes": 2})
                self.assertEqual(c_bad_rem, 400)
                c_oob_rem, _ = h.post_json("/api/persistence/settings", {"project": h.project_id, "stage_id": "code-review", "remediation_passes": 9})
                self.assertEqual(c_oob_rem, 400)

                # 4. Running stage blocks duplicate start & reset (409); Stop kills cleanly
                c_start, _ = h.post_json(
                    "/api/persistence/stage/action",
                    {"project": h.project_id, "stage_id": "quality-gates", "action": "start"},
                )
                self.assertEqual(c_start, 200)
                deadline = time.time() + 5.0
                while time.time() < deadline and not started_flag.is_file():
                    time.sleep(0.02)
                self.assertTrue(started_flag.is_file(), "Quality Gates script should have started")

                c_dup, _ = h.post_json(
                    "/api/persistence/stage/action",
                    {"project": h.project_id, "stage_id": "orchestrator", "action": "start"},
                )
                self.assertEqual(c_dup, 409)
                c_rst, _ = h.post_json(
                    "/api/persistence/stage/action",
                    {"project": h.project_id, "stage_id": "quality-gates", "action": "reset"},
                )
                self.assertEqual(c_rst, 409)

                c_stop, stop_body = h.post_json(
                    "/api/persistence/stage/action",
                    {"project": h.project_id, "stage_id": "quality-gates", "action": "stop"},
                )
                self.assertEqual(c_stop, 200)
                self.assertEqual(stop_body["state"]["stages"]["quality-gates"]["status"], "stopped")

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
        """When Stage 2 Quality Gates (or Remediation default) uses a non-Codex provider (e.g. antigravity/gemini-4-neon),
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
[[ -f "{gate_fix.as_posix()}" ]] || {{ echo "FAIL: need noncodex_fix.txt"; exit 1; }}
echo "PASS"
""",
            )
            fake_pi = base / "fake-pi.py"
            _make_executable(
                fake_pi,
                "#!/usr/bin/env python3\n"
                + _PY_EMIT_VERDICT_FN
                + f"""import json, os, pathlib, subprocess, sys
role = os.environ.get("WORKFLOW_AGENT_ROLE", "implementer")
prompt_in = sys.stdin.read()
with open({str(pi_calls_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"role": role, "argv": sys.argv[1:]}}) + "\\n")
if role == "implementer" and "Stage 5" not in prompt_in:
    pathlib.Path({str(gate_fix)!r}).write_text("fixed by pi-profile implementer\\n", encoding="utf-8")
    print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "content": [{{"type": "text", "text": "Fixed via pi-profile implementer."}}]}}}}))
    sys.exit(0)
if role == "implementer":
    subprocess.run(["git", "tag", "-f", "v0.2.2"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["git", "push", "-f", "origin", "refs/tags/v0.2.2"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "content": [{{"type": "text", "text": "RELEASE_TAG: v0.2.2\\nRELEASE_URL: https://github.com/zunsxl/e2e-noncodex-rem/releases/tag/v0.2.2\\nVERDICT: PASS"}}]}}}}))
else:
    _emit_verdict(role, "PASS", "Reviewed ok.")
""",
            )
            skill_dir = base / "skill"
            # Intentionally make run-codex.sh fail if ever called — proving non-Codex remediation skips it!
            _make_executable(skill_dir / "scripts" / "run-codex.sh", "#!/usr/bin/env bash\necho 'SHOULD NOT CALL CODEX' >&2\nexit 99\n")
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", "#!/usr/bin/env bash\necho IN_GIT_REPO=true\necho HAS_GITHUB_REMOTE=false\n")

            env = {
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_AGY_BIN": str(fake_pi),
                "PERSISTENCE_CODEX_BIN": str(fake_pi),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
                "CODEX_PERSISTENT_EXEC_LOCK_DIR": str(base / "locks"),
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
                impl_calls = [c for c in calls if c["role"] == "implementer"]
                # 1 remediation call + 1 Stage 5 Release call (canonical 5-role profile)
                self.assertEqual(len(impl_calls), 2)
                self.assertIn("gemini-4-neon", impl_calls[0]["argv"])
                self.assertEqual(impl_calls[0]["argv"][impl_calls[0]["argv"].index("--mode") + 1], "auto")

    def test_e2e_8_stage5_fails_honestly_when_pr_merge_fails(self) -> None:
        """If an active [PERSISTENT] PR fails gh pr merge (e.g. merge conflict), Stage 5 Release MUST fail
        rather than falsely reporting PASS with an unmerged PR."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, bare = _init_git_repo_with_bare_remote(base, "e2e-merge-fail")
            _make_executable(repo / "tools" / "verify-all.sh", "#!/usr/bin/env bash\necho PASS\n")
            _git(repo, "add", "tools/verify-all.sh")
            _git(repo, "commit", "-q", "-m", "Add verify script")
            _git(repo, "push", "-q", "origin", "main")

            pr_sha = _push_feature_pr_branch(base, bare, "feat/conflict-55", "app.txt", "initial\nedit\n", "Edit app.txt")
            pr_url = "https://github.com/zunsxl/e2e-merge-fail/pull/55"
            bin_dir = base / "bin"
            _install_fake_gh(
                bin_dir,
                f"""import json, sys
args = sys.argv[1:]
if args[:2] == ["pr", "list"]:
    print(json.dumps([{{
        "number": 55,
        "title": "[PERSISTENT] Conflicting PR",
        "body": "Triggers merge conflict.",
        "headRefName": "feat/conflict-55",
        "baseRefName": "main",
        "headRefOid": {pr_sha!r},
        "url": {pr_url!r},
        "updatedAt": "2026-12-16T12:00:00Z",
        "createdAt": "2026-12-16T12:00:00Z",
        "author": {{"login": "alice"}},
        "isDraft": False,
        "state": "OPEN",
    }}]))
    sys.exit(0)
if args[:2] == ["pr", "view"]:
    print(json.dumps({{"state": "OPEN"}}))
    sys.exit(0)
if args[:2] == ["pr", "merge"]:
    sys.stderr.write("Pull request #55 is not mergeable: merge conflict\\n")
    sys.exit(1)
if args[:2] == ["release", "view"]:
    print("v0.2.1")
    sys.exit(0)
if args[:2] == ["repo", "view"]:
    print("main" if "defaultBranchRef" in " ".join(args) else json.dumps({{"name": "e2e-merge-fail"}}))
    sys.exit(0)
sys.exit(0)
""",
            )
            skill_dir = base / "skill"
            _make_executable(
                skill_dir / "scripts" / "next-patch-version.sh",
                "#!/usr/bin/env bash\necho IN_GIT_REPO=true\necho HAS_GITHUB_REMOTE=true\necho DEFAULT_BRANCH=main\necho NEXT_TAG=v0.2.2\n",
            )
            _make_executable(skill_dir / "scripts" / "run-codex.sh", "#!/usr/bin/env bash\nexit 0\n")

            fake_pi = base / "fake-pi.sh"
            _make_executable(
                fake_pi,
                "#!/usr/bin/env bash\n"
                + _BASH_EMIT_VERDICT_FN
                + """ROLE="${WORKFLOW_AGENT_ROLE:-implementer}"
cat >/dev/null || true
_emit_verdict "$ROLE" "PASS" "Reviewed ok."
""",
            )

            env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_AGY_BIN": str(fake_pi),
                "PERSISTENCE_CODEX_BIN": str(fake_pi),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
                "CODEX_PERSISTENT_EXEC_LOCK_DIR": str(base / "locks"),
            }
            with _LiveMonitorHarness(repo, env, github_slug="zunsxl/e2e-merge-fail") as h:
                c, resp = h.post_json("/api/persistence/pr-watch/poll", {"project": h.project_id})
                self.assertEqual(c, 200)
                self.assertEqual(resp["poll"]["activated_pr"]["number"], 55)
                final = h.wait_until(
                    lambda s: s["stages"]["orchestrator"]["status"] in ("completed", "failed", "stopped"),
                    timeout=15.0,
                )
                self.assertEqual(final["stages"]["release"]["status"], "failed")
                self.assertEqual(final["stages"]["release"]["verdict"], "FAIL")
                self.assertFalse(final["stages"]["release"]["pr_merged"])
                self.assertIn("Failed to merge PR", final["stages"]["release"]["error"])
                self.assertEqual(final["stages"]["orchestrator"]["status"], "failed")

    def test_e2e_9_large_jsonl_log_over_256kb_and_fail_closed_verdict_and_skip_preservation(self) -> None:
        """Verify >300KB JSONL logs do not truncate final VERDICT/RELEASE_TAG/RELEASE_URL,
        VERDICT: SKIP is preserved (not collapsed to PASS) while unlocking Release,
        and missing VERDICT fails closed instead of silently approving."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, _ = _init_git_repo_with_bare_remote(base, "e2e-large-verdict")
            mode_file = base / "code-mode.txt"
            mode_file.write_text("missing-verdict", encoding="utf-8")

            _make_executable(repo / "tools" / "verify-all.sh", "#!/usr/bin/env bash\necho PASS\n")
            fake_pi = base / "fake-pi-large.py"
            _make_executable(
                fake_pi,
                "#!/usr/bin/env python3\n"
                + _PY_EMIT_VERDICT_FN
                + f"""import json, os, pathlib, sys
role = os.environ.get("WORKFLOW_AGENT_ROLE", "implementer")
prompt_from_stdin = sys.stdin.read()
assert len(prompt_from_stdin.strip()) > 20, "Prompt must be delivered on stdin rather than CLI argv"
# Emit >300 KB of streaming tool/progress JSONL BEFORE the final assistant verdict
pad = "X" * 1024
for i in range(320):
    print(json.dumps({{"type": "tool_result", "index": i, "content": pad}}))
if role == "art-reviewer":
    _emit_verdict("art-reviewer", "SKIP", "No visual files modified.")
    sys.exit(0)
if role == "code-reviewer":
    mode = pathlib.Path({str(mode_file)!r}).read_text(encoding="utf-8").strip()
    if mode == "missing-verdict":
        print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "content": [{{"type": "text", "text": "Here are some thoughts with no explicit verdict line."}}]}}}}))
    else:
        _emit_verdict("code-reviewer", "PASS", "All clear after inspection.")
    sys.exit(0)
if role == "implementer":
    import subprocess
    subprocess.run(["git", "tag", "-f", "v0.2.2"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["git", "push", "-f", "origin", "refs/tags/v0.2.2"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "content": [{{"type": "text", "text": "Published release.\\nRELEASE_TAG: v0.2.2\\nRELEASE_URL: https://github.com/zunsxl/e2e-large-verdict/releases/tag/v0.2.2\\nVERDICT: PASS"}}]}}}}))
    sys.exit(0)
sys.exit(1)
""",
            )
            skill_dir = base / "skill"
            _make_executable(skill_dir / "scripts" / "run-codex.sh", "#!/usr/bin/env bash\nexit 0\n")
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", "#!/usr/bin/env bash\necho IN_GIT_REPO=true\necho HAS_GITHUB_REMOTE=false\n")

            env = {
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_AGY_BIN": str(fake_pi),
                "PERSISTENCE_CODEX_BIN": str(fake_pi),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
                "CODEX_PERSISTENT_EXEC_LOCK_DIR": str(base / "locks"),
            }
            with _LiveMonitorHarness(repo, env) as h:
                h.post_json("/api/persistence/settings", {"project": h.project_id, "stage_id": "code-review", "remediation_passes": 0})
                c, _ = h.post_json("/api/persistence/stage/action", {"project": h.project_id, "stage_id": "orchestrator", "action": "start"})
                self.assertEqual(c, 200)
                st1 = h.wait_until(lambda s: s["stages"]["orchestrator"]["status"] in ("completed", "failed", "stopped"), timeout=20.0)
                # Art Reviewer >300KB log preserved VERDICT: SKIP
                self.assertEqual(st1["stages"]["art-reviewer"]["status"], "completed")
                self.assertEqual(st1["stages"]["art-reviewer"]["verdict"], "SKIP")
                # Code Review exited 0 with NO VERDICT line -> MUST fail closed and block Release!
                self.assertEqual(st1["stages"]["code-review"]["status"], "failed")
                self.assertEqual(st1["stages"]["code-review"]["verdict"], "FAIL")
                self.assertIn("Missing required VERDICT_JSON", st1["stages"]["code-review"]["findings_summary"])
                self.assertEqual(st1["stages"]["release"]["status"], "idle")
                self.assertEqual(st1["stages"]["orchestrator"]["status"], "failed")

                # Now emit VERDICT: PASS on Code Review and resume Orchestrator -> skips passed/SKIPped stages,
                # runs Code Review + Stage 5 Release (>300KB log extracts tag & URL cleanly)
                mode_file.write_text("pass", encoding="utf-8")
                c, _ = h.post_json("/api/persistence/stage/action", {"project": h.project_id, "stage_id": "orchestrator", "action": "resume"})
                self.assertEqual(c, 200)
                st2 = h.wait_until(lambda s: s["stages"]["orchestrator"]["attempt"] == 2 and s["stages"]["orchestrator"]["status"] in ("completed", "failed"), timeout=20.0)
                self.assertEqual(st2["stages"]["orchestrator"]["status"], "completed")
                self.assertEqual(st2["stages"]["art-reviewer"]["verdict"], "SKIP")
                self.assertEqual(st2["stages"]["code-review"]["verdict"], "PASS")
                self.assertEqual(st2["stages"]["release"]["status"], "completed")
                self.assertEqual(st2["stages"]["release"]["release_tag"], "v0.2.2")
                self.assertEqual(
                    st2["stages"]["release"]["release_url"],
                    "https://github.com/zunsxl/e2e-large-verdict/releases/tag/v0.2.2",
                )

    def test_e2e_10_start_preserves_default_routing_orchestrator_rejects_override_and_clear_resets(self) -> None:
        """Starting a stage with default routing must NOT create a sticky Custom override;
        Stage 1 Orchestrator rejects model overrides cleanly; clear=true reverts Custom back to Default."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, _ = _init_git_repo_with_bare_remote(base, "e2e-routing")
            _make_executable(repo / "tools" / "verify-all.sh", "#!/usr/bin/env bash\necho PASS\n")
            fake_pi = base / "fake-pi.sh"
            _make_executable(
                fake_pi,
                "#!/usr/bin/env bash\n"
                + _BASH_EMIT_VERDICT_FN
                + """ROLE="${WORKFLOW_AGENT_ROLE:-implementer}"
cat >/dev/null || true
_emit_verdict "$ROLE" "PASS" "Reviewed ok."
""",
            )
            skill_dir = base / "skill"
            _make_executable(skill_dir / "scripts" / "run-codex.sh", "#!/usr/bin/env bash\nexit 0\n")
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", "#!/usr/bin/env bash\necho IN_GIT_REPO=true\necho HAS_GITHUB_REMOTE=false\n")

            env = {
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_AGY_BIN": str(fake_pi),
                "PERSISTENCE_CODEX_BIN": str(fake_pi),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
            }
            with _LiveMonitorHarness(repo, env) as h:
                # Stage 2 override rejected with 400
                c_s2, err_s2 = h.post_json(
                    "/api/persistence/stage/override",
                    {"project": h.project_id, "stage_id": "orchestrator", "provider": "antigravity", "model": "gemini-4-neon", "thinking": "xhigh"},
                )
                self.assertEqual(c_s2, 400)
                self.assertIn("deterministic supervision", err_s2["error"])

                # Starting Code Review while sending the exact default routing keeps model_source == "default"
                c_start, _ = h.post_json(
                    "/api/persistence/stage/action",
                    {
                        "project": h.project_id,
                        "stage_id": "code-review",
                        "action": "start",
                        "provider": "antigravity",
                        "model": "gemini-4-neon",
                        "thinking": "high",
                    },
                )
                self.assertEqual(c_start, 200)
                st = h.wait_until(lambda s: s["stages"]["code-review"]["status"] == "completed")
                self.assertEqual(st["stages"]["code-review"]["model_source"], "default")
                self.assertNotIn("code-review", st["stage_overrides"])
                self.assertEqual(st["stages"]["orchestrator"]["model_source"], "none")
                self.assertNotIn("orchestrator", st["config"]["role_models"])

                # Setting a custom override marks custom; clear=true reverts to default
                c_ov, ov_body = h.post_json(
                    "/api/persistence/stage/override",
                    {"project": h.project_id, "stage_id": "code-review", "provider": "openai-codex", "model": "gpt-5.4", "thinking": "medium"},
                )
                self.assertEqual(c_ov, 200)
                self.assertEqual(ov_body["state"]["stages"]["code-review"]["model_source"], "custom")
                self.assertIn("code-review", ov_body["state"]["stage_overrides"])

                c_clr, clr_body = h.post_json(
                    "/api/persistence/stage/override",
                    {"project": h.project_id, "stage_id": "code-review", "clear": True},
                )
                self.assertEqual(c_clr, 200)
                self.assertEqual(clr_body["state"]["stages"]["code-review"]["model_source"], "default")
                self.assertNotIn("code-review", clr_body["state"]["stage_overrides"])

    def test_e2e_11_remediation_monotonic_ids_past_30_and_noop_halt_and_smart_art_skip(self) -> None:
        """Verify: (1) Remediation IDs stay monotonically increasing past 30 records (REM-31, REM-32);
        (2) A no-op remediation (0 file changes) halts the Orchestrator loop cleanly;
        (3) Code Review remediation touching non-art files skips redundant Art Reviewer re-run,
            whereas touching an art/CSS file re-runs Art Reviewer."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, _ = _init_git_repo_with_bare_remote(base, "e2e-rem-smart")
            _git(repo, "checkout", "-b", "v0.2.2")
            _git(repo, "push", "-u", "origin", "v0.2.2")

            rem_behavior = base / "rem-behavior.txt"
            rem_behavior.write_text("noop", encoding="utf-8")
            art_calls_file = base / "art-calls.log"
            code_fix_file = repo / "code_fix.py"
            css_fix_file = repo / "ui" / "theme.css"

            _make_executable(repo / "tools" / "verify-all.sh", "#!/usr/bin/env bash\necho PASS\n")
            fake_pi = base / "fake-pi.py"
            _make_executable(
                fake_pi,
                "#!/usr/bin/env python3\n"
                + _PY_EMIT_VERDICT_FN
                + f"""import json, os, pathlib, sys
role = os.environ.get("WORKFLOW_AGENT_ROLE", "implementer")
_ = sys.stdin.read()
if role == "art-reviewer":
    with open({str(art_calls_file)!r}, "a", encoding="utf-8") as fh:
        fh.write("art\\n")
    _emit_verdict("art-reviewer", "SKIP", "No art issues.")
    sys.exit(0)
if role == "code-reviewer":
    if not pathlib.Path({str(code_fix_file)!r}).is_file() and not pathlib.Path({str(css_fix_file)!r}).is_file():
        _emit_verdict("code-reviewer", "FAIL", "Fix required.")
    else:
        _emit_verdict("code-reviewer", "PASS", "Fixed.")
    sys.exit(0)
if role == "implementer":
    import subprocess
    subprocess.run(["git", "tag", "-f", "v0.2.2"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["git", "push", "-f", "origin", "refs/tags/v0.2.2"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "content": [{{"type": "text", "text": "RELEASE_TAG: v0.2.2\\nRELEASE_URL: https://github.com/zunsxl/e2e-rem-smart/releases/tag/v0.2.2\\nVERDICT: PASS"}}]}}}}))
    sys.exit(0)
sys.exit(1)
""",
            )
            skill_dir = base / "skill"
            _make_executable(
                skill_dir / "scripts" / "run-codex.sh",
                f"""#!/usr/bin/env bash
set -euo pipefail
LOG_DIR=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --log-dir) LOG_DIR="$2"; shift 2 ;;
    *) shift ;;
  esac
done
mkdir -p "$LOG_DIR"
MODE="$(cat "{rem_behavior.as_posix()}")"
if [[ "$MODE" == "py-edit" ]]; then
  echo "print('fixed')" > "{code_fix_file.as_posix()}"
elif [[ "$MODE" == "css-edit" ]]; then
  mkdir -p "$(dirname "{css_fix_file.as_posix()}")"
  echo "body {{ color: red; }}" > "{css_fix_file.as_posix()}"
fi
echo "session id: rem-x" > "$LOG_DIR/run.log"
echo "done" > "$LOG_DIR/run.last.md"
echo "STATUS=ok"
echo "EXIT_CODE=0"
echo "ELAPSED_SECONDS=1"
echo "SESSION_ID=rem-x"
echo "RAW_LOG_FILE=$LOG_DIR/run.log"
echo "LAST_MESSAGE_FILE=$LOG_DIR/run.last.md"
""",
            )
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", "#!/usr/bin/env bash\necho IN_GIT_REPO=true\necho HAS_GITHUB_REMOTE=false\n")

            # Pre-seed 30 remediations so next IDs must be REM-31 and REM-32 (never colliding!)
            state_path = repo / ".orchestrator" / "persistence" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            seed_rems = [{"id": f"REM-{i}", "source_stage": "code-review", "status": "completed"} for i in range(30, 0, -1)]
            state_path.write_text(json.dumps({"remediations": seed_rems}, indent=2), encoding="utf-8")

            env = {
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_AGY_BIN": str(fake_pi),
                "PERSISTENCE_CODEX_BIN": str(fake_pi),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
                "CODEX_PERSISTENT_EXEC_LOCK_DIR": str(base / "locks"),
            }
            with _LiveMonitorHarness(repo, env) as h:
                # 1. No-op remediation -> spawns REM-31, detects changes_made=False, halts Orchestrator cleanly
                h.post_json("/api/persistence/settings", {"project": h.project_id, "stage_id": "code-review", "remediation_passes": 3})
                c, _ = h.post_json("/api/persistence/stage/action", {"project": h.project_id, "stage_id": "orchestrator", "action": "start"})
                self.assertEqual(c, 200)
                st_noop = h.wait_until(lambda s: s["stages"]["orchestrator"]["status"] in ("completed", "failed", "stopped"), timeout=15.0)
                self.assertEqual(st_noop["stages"]["orchestrator"]["status"], "failed")
                self.assertIn("without modifying any files", st_noop["stages"]["orchestrator"]["error"])
                self.assertEqual(st_noop["remediations"][0]["id"], "REM-31")
                self.assertFalse(st_noop["remediations"][0]["changes_made"])

                # 2. Non-art remediation (code_fix.py) -> spawns REM-32 (monotonic!) and skips redundant Art Reviewer re-run!
                art_calls_file.write_text("", encoding="utf-8")
                rem_behavior.write_text("py-edit", encoding="utf-8")
                c, _ = h.post_json("/api/persistence/stage/action", {"project": h.project_id, "stage_id": "orchestrator", "action": "start"})
                self.assertEqual(c, 200)
                st_py = h.wait_until(lambda s: s["stages"]["orchestrator"]["attempt"] == 2 and s["stages"]["orchestrator"]["status"] in ("completed", "failed"), timeout=20.0)
                self.assertEqual(st_py["stages"]["orchestrator"]["status"], "completed")
                self.assertEqual(st_py["remediations"][0]["id"], "REM-32")
                self.assertTrue(st_py["remediations"][0]["changes_made"])
                art_calls = [ln for ln in art_calls_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(len(art_calls), 1, "Art Reviewer must NOT re-run when remediation touched only code_fix.py")

                # 3. Art/CSS remediation (ui/theme.css) -> MUST re-run Art Reviewer!
                _git(repo, "checkout", "-b", "v0.2.3")
                _git(repo, "push", "-u", "origin", "v0.2.3")
                code_fix_file.unlink()
                _git(repo, "add", "-A")
                _git(repo, "commit", "-m", "reset for css test")
                _git(repo, "push", "origin", "v0.2.3")
                art_calls_file.write_text("", encoding="utf-8")
                rem_behavior.write_text("css-edit", encoding="utf-8")
                c, _ = h.post_json("/api/persistence/stage/action", {"project": h.project_id, "stage_id": "orchestrator", "action": "start"})
                self.assertEqual(c, 200)
                st_css = h.wait_until(lambda s: s["stages"]["orchestrator"]["attempt"] == 3 and s["stages"]["orchestrator"]["status"] in ("completed", "failed"), timeout=20.0)
                self.assertEqual(st_css["stages"]["orchestrator"]["status"], "completed")
                self.assertEqual(st_css["remediations"][0]["id"], "REM-33")
                art_calls_css = [ln for ln in art_calls_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(len(art_calls_css), 2, "Art Reviewer MUST re-run when remediation touched ui/theme.css")

    def test_e2e_12_stage5_premerges_before_release_agent_and_verifies_git_tag(self) -> None:
        """Stage 5 Release deterministically merges the active [PERSISTENT] PR BEFORE invoking the Release agent,
        never invokes Release agent when merge fails, and verifies created git tags."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, bare = _init_git_repo_with_bare_remote(base, "e2e-premerge")
            _make_executable(repo / "tools" / "verify-all.sh", "#!/usr/bin/env bash\necho PASS\n")
            _git(repo, "add", "tools/verify-all.sh")
            _git(repo, "commit", "-q", "-m", "Add verify script")
            _git(repo, "push", "-q", "origin", "main")

            pr_sha = _push_feature_pr_branch(base, bare, "feat/premerge-88", "app.txt", "initial\nship-feature\n", "Ship feature")
            pr_url = "https://github.com/zunsxl/e2e-premerge/pull/88"

            bin_dir = base / "bin"
            merge_mode = base / "merge-mode.txt"
            merge_mode.write_text("fail", encoding="utf-8")
            rel_agent_ran = base / "rel-agent-ran.log"

            _install_fake_gh(
                bin_dir,
                f"""import json, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
if args[:2] == ["pr", "list"]:
    print(json.dumps([{{
        "number": 88,
        "title": "[PERSISTENT] Pre-merge release verification",
        "body": "Ship feature cleanly.",
        "headRefName": "feat/premerge-88",
        "baseRefName": "main",
        "headRefOid": {pr_sha!r},
        "url": {pr_url!r},
        "updatedAt": "2026-12-16T12:00:00Z",
        "createdAt": "2026-12-16T12:00:00Z",
        "author": {{"login": "alice"}},
        "isDraft": False,
        "state": "OPEN",
    }}]))
    sys.exit(0)
if args[:2] == ["pr", "view"]:
    print(json.dumps({{"state": "OPEN"}}))
    sys.exit(0)
if args[:2] == ["pr", "merge"]:
    if Path({str(merge_mode)!r}).read_text(encoding="utf-8").strip() == "fail":
        sys.stderr.write("merge conflict\\n")
        sys.exit(1)
    repo_dir = {str(repo)!r}
    subprocess.run(["git", "-C", repo_dir, "fetch", "-q", "origin", "feat/premerge-88"], check=True)
    subprocess.run(["git", "-C", repo_dir, "checkout", "-q", "main"], check=True)
    subprocess.run(["git", "-C", repo_dir, "merge", "-q", "--no-ff", "FETCH_HEAD", "-m", "Merge PR #88"], check=True)
    subprocess.run(["git", "-C", repo_dir, "push", "-q", "origin", "main"], check=True)
    sys.exit(0)
if args[:2] == ["release", "view"]:
    print("v0.2.1")
    sys.exit(0)
if args[:2] == ["repo", "view"]:
    print("main" if "defaultBranchRef" in " ".join(args) else json.dumps({{"name": "e2e-premerge"}}))
    sys.exit(0)
sys.exit(0)
""",
            )
            skill_dir = base / "skill"
            _make_executable(
                skill_dir / "scripts" / "next-patch-version.sh",
                "#!/usr/bin/env bash\necho IN_GIT_REPO=true\necho HAS_GITHUB_REMOTE=true\necho DEFAULT_BRANCH=main\necho NEXT_TAG=v0.2.2\n",
            )
            _make_executable(skill_dir / "scripts" / "run-codex.sh", "#!/usr/bin/env bash\nexit 0\n")

            fake_pi = base / "fake-pi.sh"
            _make_executable(
                fake_pi,
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                + _BASH_EMIT_VERDICT_FN
                + f"""ROLE="${{WORKFLOW_AGENT_ROLE:-implementer}}"
cat >/dev/null || true
if [[ "$ROLE" == "implementer" ]]; then
  BRANCH="$(git rev-parse --abbrev-ref HEAD)"
  echo "branch=$BRANCH" >> "{rel_agent_ran.as_posix()}"
  # Tag the already-merged main branch and push to origin
  git tag -f v0.2.2
  git push -f origin refs/tags/v0.2.2 >/dev/null 2>&1 || true
  echo '{{"type":"message_end","message":{{"role":"assistant","content":[{{"type":"text","text":"RELEASE_TAG: v0.2.2\\nRELEASE_URL: https://github.com/zunsxl/e2e-premerge/releases/tag/v0.2.2\\nVERDICT: PASS"}}]}}}}'
  exit 0
fi
_emit_verdict "$ROLE" "PASS" "Reviewed ok."
""",
            )

            env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_AGY_BIN": str(fake_pi),
                "PERSISTENCE_CODEX_BIN": str(fake_pi),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
                "CODEX_PERSISTENT_EXEC_LOCK_DIR": str(base / "locks"),
            }
            with _LiveMonitorHarness(repo, env, github_slug="zunsxl/e2e-premerge") as h:
                # Run 1: merge fails -> Stage 5 Release fails BEFORE running Release agent!
                c, resp = h.post_json("/api/persistence/pr-watch/poll", {"project": h.project_id})
                self.assertEqual(c, 200)
                self.assertEqual(resp["poll"]["activated_pr"]["number"], 88)
                st1 = h.wait_until(lambda s: s["stages"]["orchestrator"]["status"] in ("completed", "failed", "stopped"), timeout=15.0)
                self.assertEqual(st1["stages"]["release"]["status"], "failed")
                self.assertFalse(rel_agent_ran.exists(), "Release agent must NOT run if deterministic PR merge fails")

                # Run 2: resolve merge conflict & resume Stage 5 Release -> PR merges FIRST, agent runs on `main`, tag verified!
                merge_mode.write_text("ok", encoding="utf-8")
                c, _ = h.post_json("/api/persistence/stage/action", {"project": h.project_id, "stage_id": "release", "action": "resume"})
                self.assertEqual(c, 200)
                st2 = h.wait_until(lambda s: s["stages"]["release"]["attempt"] == 2 and s["stages"]["release"]["status"] in ("completed", "failed"), timeout=15.0)
                self.assertEqual(st2["stages"]["release"]["status"], "completed")
                self.assertTrue(st2["stages"]["release"]["pr_merged"])
                self.assertTrue(st2["stages"]["release"]["tag_verified"])
                self.assertEqual(rel_agent_ran.read_text(encoding="utf-8").strip(), "branch=main")

    def test_e2e_13_pr_watch_manual_activate_from_stale_branch_and_dirty_tree_guard(self) -> None:
        """PR activation refuses dirty working trees cleanly without corrupting files;
        once clean, manual /api/persistence/pr-watch/activate switches from a stale local branch
        to the [PERSISTENT] PR branch and completes the full pipeline."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, bare = _init_git_repo_with_bare_remote(base, "e2e-recover")
            _make_executable(repo / "tools" / "verify-all.sh", "#!/usr/bin/env bash\necho PASS\n")
            _git(repo, "add", "tools/verify-all.sh")
            _git(repo, "commit", "-q", "-m", "Add verify script")
            _git(repo, "push", "-q", "origin", "main")

            pr_sha = _push_feature_pr_branch(base, bare, "feat/recover-91", "app.txt", "initial\nrecovered-change\n", "PR #91 change")
            pr_url = "https://github.com/zunsxl/e2e-recover/pull/91"

            # Put repo on a stale local feature branch before PR activation
            _git(repo, "checkout", "-q", "-b", "stale-old-branch")

            bin_dir = base / "bin"
            _install_fake_gh(
                bin_dir,
                f"""import json, subprocess, sys
args = sys.argv[1:]
if args[:2] == ["pr", "list"]:
    print(json.dumps([{{
        "number": 91,
        "title": "[PERSISTENT] Recover from stale branch",
        "body": "Test stale branch checkout and dirty tree guard.",
        "headRefName": "feat/recover-91",
        "baseRefName": "main",
        "headRefOid": {pr_sha!r},
        "url": {pr_url!r},
        "updatedAt": "2026-12-16T12:00:00Z",
        "createdAt": "2026-12-16T12:00:00Z",
        "author": {{"login": "alice"}},
        "isDraft": False,
        "state": "OPEN",
    }}]))
    sys.exit(0)
if args[:2] == ["pr", "view"]:
    print(json.dumps({{"state": "OPEN"}}))
    sys.exit(0)
if args[:2] == ["pr", "merge"]:
    repo_dir = {str(repo)!r}
    from pathlib import Path
    merge_dir = Path({str(base)!r}) / ".gh-merge-91"
    if not merge_dir.exists():
        subprocess.run(["git", "clone", "-q", {str(bare)!r}, str(merge_dir)], check=True)
    subprocess.run(["git", "-C", str(merge_dir), "config", "user.email", "gh@example.com"], check=True)
    subprocess.run(["git", "-C", str(merge_dir), "config", "user.name", "GitHub"], check=True)
    subprocess.run(["git", "-C", str(merge_dir), "fetch", "-q", "origin", "feat/recover-91"], check=True)
    subprocess.run(["git", "-C", str(merge_dir), "checkout", "-q", "main"], check=True)
    subprocess.run(["git", "-C", str(merge_dir), "merge", "-q", "--no-ff", "FETCH_HEAD", "-m", "Merge PR #91"], check=True)
    subprocess.run(["git", "-C", str(merge_dir), "push", "-q", "origin", "main"], check=True)
    sys.exit(0)
if args[:2] == ["release", "view"]:
    print("v0.2.1")
    sys.exit(0)
if args[:2] == ["repo", "view"]:
    print("main" if "defaultBranchRef" in " ".join(args) else json.dumps({{"name": "e2e-recover"}}))
    sys.exit(0)
sys.exit(0)
""",
            )
            skill_dir = base / "skill"
            _make_executable(
                skill_dir / "scripts" / "next-patch-version.sh",
                "#!/usr/bin/env bash\necho IN_GIT_REPO=true\necho HAS_GITHUB_REMOTE=true\necho DEFAULT_BRANCH=main\necho NEXT_TAG=v0.2.2\n",
            )
            _make_executable(skill_dir / "scripts" / "run-codex.sh", "#!/usr/bin/env bash\nexit 0\n")

            fake_pi = base / "fake-pi.sh"
            _make_executable(
                fake_pi,
                "#!/usr/bin/env bash\n"
                + _BASH_EMIT_VERDICT_FN
                + """ROLE="${WORKFLOW_AGENT_ROLE:-implementer}"
cat >/dev/null || true
if [[ "$ROLE" == "implementer" ]]; then
  git tag -f v0.2.2 >/dev/null 2>&1 || true
  git push -f origin refs/tags/v0.2.2 >/dev/null 2>&1 || true
  echo '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"RELEASE_TAG: v0.2.2\\nRELEASE_URL: https://github.com/zunsxl/e2e-recover/releases/tag/v0.2.2\\nVERDICT: PASS"}]}}'
  exit 0
fi
_emit_verdict "$ROLE" "PASS" "Reviewed ok."
""",
            )

            env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_AGY_BIN": str(fake_pi),
                "PERSISTENCE_CODEX_BIN": str(fake_pi),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
                "CODEX_PERSISTENT_EXEC_LOCK_DIR": str(base / "locks"),
            }
            with _LiveMonitorHarness(repo, env, github_slug="zunsxl/e2e-recover") as h:
                # 1. Dirty uncommitted edit on a stale local branch must NOT block remote PR activation or clobber user's local work
                (repo / "app.txt").write_text("dirty-local-edit\n", encoding="utf-8")
                c_ok, ok_resp = h.post_json("/api/persistence/pr-watch/activate", {"project": h.project_id, "pr_number": 91})
                self.assertEqual(c_ok, 200)
                self.assertEqual(ok_resp["activated_pr"]["number"], 91)
                self.assertEqual(ok_resp["activated_pr"]["source"], "manual")
                st_done = h.wait_until(
                    lambda s: s["stages"]["orchestrator"]["status"] == "completed"
                    and s["stages"]["release"]["status"] == "completed",
                    timeout=15.0,
                )
                self.assertTrue(st_done["stages"]["release"]["pr_merged"])
                ws_done = Path(st_done["project"]["workspace_path"])
                self.assertEqual(_git(ws_done, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "main")
                self.assertIn("recovered-change", (ws_done / "app.txt").read_text(encoding="utf-8"))
                # User's local checkout remains completely untouched on stale-old-branch with its dirty edit intact
                self.assertEqual(_git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "stale-old-branch")
                self.assertEqual((repo / "app.txt").read_text(encoding="utf-8"), "dirty-local-edit\n")

                # 3. Unknown PR number returns 404 cleanly
                c_404, _ = h.post_json("/api/persistence/pr-watch/activate", {"project": h.project_id, "pr_number": 9999})
                self.assertEqual(c_404, 404)

    def test_e2e_14_lazy_state_hydration_concurrent_default_saves_and_pid_reuse_guard(self) -> None:
        """Verify: (1) ?stage=...&remediation=... hydrates only requested logs/reports;
        (2) concurrent save_persistence_default_models calls never corrupt JSON;
        (3) PID reuse (live PID with mismatched pid_starttime) is reconciled as dead and never signaled."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, _ = _init_git_repo_with_bare_remote(base, "e2e-perf-safe")
            runs_dir = repo / ".orchestrator" / "persistence" / "runs"
            runs_dir.mkdir(parents=True, exist_ok=True)

            orch_log = runs_dir / "orch.log"
            cr_log = runs_dir / "cr.log"
            rem1_log = runs_dir / "rem1.log"
            rem2_log = runs_dir / "rem2.log"
            orch_log.write_text("orchestrator-log-line\n", encoding="utf-8")
            cr_log.write_text("code-review-log-line\n", encoding="utf-8")
            rem1_log.write_text("rem1-log-line\n", encoding="utf-8")
            rem2_log.write_text("rem2-log-line\n", encoding="utf-8")

            state_file = repo / ".orchestrator" / "persistence" / "state.json"
            state_file.write_text(
                json.dumps(
                    {
                        "active_pr": {
                            "number": 77,
                            "title": "[PERSISTENT] Lazy hydration test PR",
                            "head_branch": "feat/lazy-77",
                            "base_branch": "main",
                            "head_sha": "abc1234",
                            "url": "https://github.com/zunsxl/e2e-perf-safe/pull/77",
                        },
                        "stages": {
                            "orchestrator": {
                                "status": "completed",
                                "verdict": "PASS",
                                "raw_log_path": str(orch_log),
                            },
                            "code-review": {
                                "status": "completed",
                                "verdict": "PASS",
                                "raw_log_path": str(cr_log),
                            },
                            # Simulate PID reuse: current process PID is alive, but pid_starttime is mismatched!
                            "art-reviewer": {
                                "status": "running",
                                "pid": os.getpid(),
                                "pid_starttime": "999999999999",
                            },
                        },
                        "remediations": [
                            {"id": "REM-2", "source_stage": "code-review", "status": "completed", "raw_log_path": str(rem2_log)},
                            {"id": "REM-1", "source_stage": "quality-gates", "status": "completed", "raw_log_path": str(rem1_log)},
                        ],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            env = {
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
            }
            with _LiveMonitorHarness(repo, env) as h:
                # 1. Lazy hydration for stage=code-review & remediation=REM-1 + PID reuse reconciliation
                c, st = h.get_json(f"/api/persistence/state?project={h.project_id}&stage=code-review&remediation=REM-1")
                self.assertEqual(c, 200)
                self.assertEqual(st["active_pr"]["number"], 77)
                self.assertIn("code-review-log-line", st["stages"]["code-review"]["raw_log_tail"])
                self.assertEqual(st["stages"]["orchestrator"]["raw_log_tail"], "")
                self.assertTrue(st["stages"]["orchestrator"]["has_log"])
                rem_by_id = {r["id"]: r for r in st["remediations"]}
                self.assertIn("rem1-log-line", rem_by_id["REM-1"]["raw_log_tail"])
                self.assertEqual(rem_by_id["REM-2"]["raw_log_tail"], "")
                self.assertTrue(rem_by_id["REM-2"]["has_log"])
                # PID reuse guard: live os.getpid() with wrong pid_starttime reconciled as failed (never killed!)
                self.assertEqual(st["stages"]["art-reviewer"]["status"], "failed")
                self.assertIsNone(st["stages"]["art-reviewer"]["pid"])

                # 2. Requesting stage=orchestrator hydrates Stage 1 Orchestrator log
                c1, st1 = h.get_json(f"/api/persistence/state?project={h.project_id}&stage=orchestrator")
                self.assertEqual(c1, 200)
                self.assertIn("orchestrator-log-line", st1["stages"]["orchestrator"]["raw_log_tail"])
                self.assertEqual(st1["stages"]["code-review"]["raw_log_tail"], "")

                # 3. Concurrent saves to Persistence default models never race or corrupt JSON
                errors: list[Exception] = []

                def _writer(idx: int) -> None:
                    try:
                        think = "low" if idx % 2 == 0 else "high"
                        sc, _ = h.post_json(
                            "/api/defaults/models",
                            {"project": h.project_id, "pipeline": "persistence", "roles": {"code-reviewer": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": think}}},
                        )
                        if sc != 200:
                            errors.append(RuntimeError(f"HTTP {sc}"))
                    except Exception as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=_writer, args=(i,)) for i in range(10)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10)
                self.assertEqual(errors, [])
                pers_cfg = json.loads((base / "pers.json").read_text(encoding="utf-8"))
                self.assertIn("code-reviewer", pers_cfg["roles"])

    def test_e2e_15_pr_checkout_falls_back_when_branch_used_by_another_worktree_and_pushes_remediation_to_pr_branch(self) -> None:
        """When another linked Git worktree already holds the PR's head branch (e.g. v0.2.6),
        PR checkout falls back to `persistence/pr-<num>`, remediation commits push directly to
        `origin/v0.2.6`, and Release succeeds even if `gh pr merge --delete-branch` errors on local delete."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, bare = _init_git_repo_with_bare_remote(base, "e2e-worktree")
            _make_executable(
                repo / "tools" / "verify-all.sh",
                "#!/usr/bin/env bash\nset -euo pipefail\ntest -f wt_fix.txt || { echo 'MISSING wt_fix.txt'; exit 1; }\necho PASS\n",
            )
            _git(repo, "add", "tools/verify-all.sh")
            _git(repo, "commit", "-q", "-m", "Add verify script")
            _git(repo, "push", "-q", "origin", "main")

            # Create a linked Git worktree that holds `v0.2.6` (exact Codex worktree scenario)
            other_wt = base / "codex-worktree"
            _git(repo, "worktree", "add", "-q", "-b", "v0.2.6", str(other_wt), "main")
            (other_wt / "app.txt").write_text("initial\nfrom-worktree-v026\n", encoding="utf-8")
            _git(other_wt, "add", "app.txt")
            _git(other_wt, "commit", "-q", "-m", "PR #30 work in linked worktree")
            _git(other_wt, "push", "-q", "-u", "origin", "v0.2.6")
            pr_sha = _git(other_wt, "rev-parse", "HEAD").stdout.strip()

            pr_url = "https://github.com/zunsxl/e2e-worktree/pull/30"
            merged_flag = base / "pr-merged.flag"
            bin_dir = base / "bin"
            _install_fake_gh(
                bin_dir,
                f"""import json, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
merged_flag = Path({str(merged_flag)!r})
if args[:2] == ["pr", "list"]:
    print(json.dumps([{{
        "number": 30,
        "title": "[PERSISTENT] v0.2.6 worktree PR",
        "body": "Opened from linked worktree.",
        "headRefName": "v0.2.6",
        "baseRefName": "main",
        "headRefOid": {pr_sha!r},
        "url": {pr_url!r},
        "updatedAt": "2026-12-16T12:00:00Z",
        "createdAt": "2026-12-16T12:00:00Z",
        "author": {{"login": "alice"}},
        "isDraft": False,
        "state": "OPEN",
    }}]))
    sys.exit(0)
if args[:2] == ["pr", "view"]:
    print(json.dumps({{"state": "MERGED" if merged_flag.exists() else "OPEN"}}))
    sys.exit(0)
if args[:2] == ["pr", "merge"]:
    # Merge on bare remote (simulating GitHub merge), then fail exit 1 if --delete-branch was passed
    # to mimic gh failing to delete local branch locked by another worktree!
    if not merged_flag.exists():
        repo_dir = {str(repo)!r}
        subprocess.run(["git", "-C", repo_dir, "fetch", "-q", "origin", "v0.2.6"], check=True)
        subprocess.run(["git", "-C", repo_dir, "checkout", "-q", "main"], check=True)
        subprocess.run(["git", "-C", repo_dir, "merge", "-q", "--no-ff", "origin/v0.2.6", "-m", "Merge PR #30"], check=True)
        subprocess.run(["git", "-C", repo_dir, "push", "-q", "origin", "main"], check=True)
        merged_flag.write_text("merged", encoding="utf-8")
    if "--delete-branch" in args:
        sys.stderr.write("error: Cannot delete branch 'v0.2.6' used by worktree\\n")
        sys.exit(1)
    sys.exit(0)
if args[:2] == ["release", "view"]:
    print("v0.2.1")
    sys.exit(0)
if args[:2] == ["repo", "view"]:
    print("main" if "defaultBranchRef" in " ".join(args) else json.dumps({{"name": "e2e-worktree"}}))
    sys.exit(0)
sys.exit(0)
""",
            )

            skill_dir = base / "skill"
            _make_executable(
                skill_dir / "scripts" / "next-patch-version.sh",
                "#!/usr/bin/env bash\necho IN_GIT_REPO=true\necho HAS_GITHUB_REMOTE=true\necho DEFAULT_BRANCH=main\necho NEXT_TAG=v0.2.6\n",
            )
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
echo "fixed-in-remediation" > "$WORKDIR/wt_fix.txt"
echo "session id: rem-wt-30" > "$LOG_DIR/run.log"
echo "Added wt_fix.txt." > "$LOG_DIR/run.last.md"
echo "STATUS=ok"
echo "EXIT_CODE=0"
echo "ELAPSED_SECONDS=1"
echo "SESSION_ID=rem-wt-30"
echo "RAW_LOG_FILE=$LOG_DIR/run.log"
echo "LAST_MESSAGE_FILE=$LOG_DIR/run.last.md"
""",
            )
            fake_pi = base / "fake-pi.sh"
            _make_executable(
                fake_pi,
                "#!/usr/bin/env bash\n"
                + _BASH_EMIT_VERDICT_FN
                + """ROLE="${WORKFLOW_AGENT_ROLE:-implementer}"
cat >/dev/null || true
if [[ "$ROLE" == "implementer" ]]; then
  git tag -f v0.2.6 >/dev/null 2>&1 || true
  git push -f origin refs/tags/v0.2.6 >/dev/null 2>&1 || true
  echo '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"RELEASE_TAG: v0.2.6\\nRELEASE_URL: https://github.com/zunsxl/e2e-worktree/releases/tag/v0.2.6\\nVERDICT: PASS"}]}}'
  exit 0
fi
_emit_verdict "$ROLE" "PASS" "Reviewed ok."
""",
            )

            env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_AGY_BIN": str(fake_pi),
                "PERSISTENCE_CODEX_BIN": str(fake_pi),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
                "CODEX_PERSISTENT_EXEC_LOCK_DIR": str(base / "locks"),
            }
            with _LiveMonitorHarness(repo, env, github_slug="zunsxl/e2e-worktree") as h:
                c, resp = h.post_json("/api/persistence/pr-watch/poll", {"project": h.project_id})
                self.assertEqual(c, 200)
                self.assertEqual(resp["poll"]["activated_pr"]["number"], 30)
                self.assertEqual(resp["poll"]["activated_pr"]["head_branch"], "v0.2.6")
                # Isolated remote clone checks out v0.2.6 cleanly with zero worktree conflict!
                self.assertEqual(resp["poll"]["activated_pr"]["local_branch"], "v0.2.6")

                final = h.wait_until(
                    lambda s: s["stages"]["orchestrator"]["status"] in ("completed", "failed", "stopped")
                    and s["stages"]["release"]["status"] in ("completed", "failed", "stopped"),
                    timeout=20.0,
                )
                self.assertEqual(final["stages"]["orchestrator"]["status"], "completed")
                self.assertEqual(final["stages"]["release"]["status"], "completed")
                self.assertTrue(final["stages"]["release"]["pr_merged"])
                self.assertEqual(len(final["remediations"]), 1)
                self.assertTrue(final["remediations"][0]["pushed"])

                # Remediation commit MUST have pushed to origin's `v0.2.6`, NOT created `origin/persistence/pr-30`!
                bare_heads = _git(bare, "for-each-ref", "--format=%(refname)", "refs/heads").stdout.splitlines()
                self.assertIn("refs/heads/v0.2.6", bare_heads)
                self.assertNotIn("refs/heads/persistence/pr-30", bare_heads)
                bare_v026_sha = _git(bare, "rev-parse", "refs/heads/v0.2.6").stdout.strip()
                self.assertNotEqual(bare_v026_sha, pr_sha, "Remediation commit must advance origin/v0.2.6")

                # Isolated workspace is back on main with both PR + remediation files merged
                ws_wt = Path(final["project"]["workspace_path"])
                self.assertEqual(_git(ws_wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "main")
                self.assertIn("from-worktree-v026", (ws_wt / "app.txt").read_text(encoding="utf-8"))
                self.assertTrue((ws_wt / "wt_fix.txt").is_file())

    def test_e2e_16_remediation_push_failure_fails_closed_and_blocks_release(self) -> None:
        """When remote rejects remediation `git push` (non-fast-forward), remediation fails closed
        (`status == 'failed'`) and Stage 5 Release MUST NOT merge unremediated remote commits."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, bare = _init_git_repo_with_bare_remote(base, "e2e-push-fail")
            _make_executable(
                repo / "tools" / "verify-all.sh",
                "#!/usr/bin/env bash\nset -euo pipefail\ntest -f push_fix.txt || { echo 'MISSING push_fix.txt'; exit 1; }\necho PASS\n",
            )
            _git(repo, "add", "tools/verify-all.sh")
            _git(repo, "commit", "-q", "-m", "Add verify script")
            _git(repo, "push", "-q", "origin", "main")

            pr_sha = _push_feature_pr_branch(base, bare, "feat/push-fail-96", "app.txt", "initial\npr-96\n", "PR #96")
            pr_url = "https://github.com/zunsxl/e2e-push-fail/pull/96"
            gh_log = base / "gh-calls.log"
            release_log = base / "release-called.log"

            bin_dir = base / "bin"
            _install_fake_gh(
                bin_dir,
                f"""import json, sys
from pathlib import Path
Path({str(gh_log)!r}).open("a", encoding="utf-8").write(" ".join(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if args[:2] == ["pr", "list"]:
    print(json.dumps([{{
        "number": 96,
        "title": "[PERSISTENT] Remediation push failure fails closed",
        "body": "Verify non-fast-forward push rejection blocks release.",
        "headRefName": "feat/push-fail-96",
        "baseRefName": "main",
        "headRefOid": {pr_sha!r},
        "url": {pr_url!r},
        "updatedAt": "2026-12-16T12:00:00Z",
        "createdAt": "2026-12-16T12:00:00Z",
        "author": {{"login": "alice"}},
        "authorAssociation": "OWNER",
        "isCrossRepository": False,
        "isDraft": False,
        "state": "OPEN",
    }}]))
    sys.exit(0)
if args[:2] == ["pr", "view"]:
    print(json.dumps({{"state": "OPEN"}}))
    sys.exit(0)
if args[:2] == ["release", "view"]:
    print("v0.2.1")
    sys.exit(0)
if args[:2] == ["repo", "view"]:
    print("main" if "defaultBranchRef" in " ".join(args) else json.dumps({{"name": "e2e-push-fail"}}))
    sys.exit(0)
sys.exit(0)
""",
            )

            skill_dir = base / "skill"
            _make_executable(
                skill_dir / "scripts" / "next-patch-version.sh",
                "#!/usr/bin/env bash\necho IN_GIT_REPO=true\necho HAS_GITHUB_REMOTE=true\necho DEFAULT_BRANCH=main\necho NEXT_TAG=v0.2.2\n",
            )
            _make_executable(
                skill_dir / "scripts" / "run-codex.sh",
                f"""#!/usr/bin/env bash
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
echo "fixed-locally" > "$WORKDIR/push_fix.txt"
# Advance bare remote branch concurrently so remediation's `git push` hits a real non-fast-forward rejection
BARE="{bare.as_posix()}"
REMOTE_TIP="$(git --git-dir="$BARE" rev-parse refs/heads/feat/push-fail-96)"
REMOTE_TREE="$(git --git-dir="$BARE" rev-parse "${{REMOTE_TIP}}^{{tree}}")"
DIVERGED_SHA="$(GIT_AUTHOR_NAME=Other GIT_AUTHOR_EMAIL=other@example.com GIT_COMMITTER_NAME=Other GIT_COMMITTER_EMAIL=other@example.com git --git-dir="$BARE" commit-tree "$REMOTE_TREE" -p "$REMOTE_TIP" -m "Concurrent remote push")"
git --git-dir="$BARE" update-ref refs/heads/feat/push-fail-96 "$DIVERGED_SHA"
echo "session id: rem-push-96" > "$LOG_DIR/run.log"
echo "Added push_fix.txt." > "$LOG_DIR/run.last.md"
echo "STATUS=ok"
echo "EXIT_CODE=0"
echo "ELAPSED_SECONDS=1"
echo "SESSION_ID=rem-push-96"
echo "RAW_LOG_FILE=$LOG_DIR/run.log"
echo "LAST_MESSAGE_FILE=$LOG_DIR/run.last.md"
""",
            )
            fake_pi = base / "fake-pi.sh"
            _make_executable(
                fake_pi,
                "#!/usr/bin/env bash\n"
                + _BASH_EMIT_VERDICT_FN
                + f"""ROLE="${{WORKFLOW_AGENT_ROLE:-implementer}}"
cat >/dev/null || true
if [[ "$ROLE" == "implementer" || "$ROLE" == "orchestrator" ]]; then
  echo "release-invoked" >> "{release_log.as_posix()}"
  echo '{{"type":"message_end","message":{{"role":"assistant","content":[{{"type":"text","text":"VERDICT: PASS"}}]}}}}'
  exit 0
fi
_emit_verdict "$ROLE" "PASS" "Reviewed ok."
""",
            )

            env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_AGY_BIN": str(fake_pi),
                "PERSISTENCE_CODEX_BIN": str(fake_pi),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
                "CODEX_PERSISTENT_EXEC_LOCK_DIR": str(base / "locks"),
            }
            with _LiveMonitorHarness(repo, env, github_slug="zunsxl/e2e-push-fail") as h:
                c, resp = h.post_json("/api/persistence/pr-watch/poll", {"project": h.project_id})
                self.assertEqual(c, 200)
                self.assertTrue(resp["ok"])
                self.assertEqual(resp["poll"]["activated_pr"]["number"], 96)

                final = h.wait_until(
                    lambda s: s["stages"]["orchestrator"]["status"] in ("completed", "failed", "stopped"),
                    timeout=20.0,
                )
                # Remediation MUST fail closed on rejected push
                self.assertEqual(len(final["remediations"]), 1)
                rem = final["remediations"][0]
                self.assertEqual(rem["status"], "failed")
                self.assertFalse(rem["pushed"])
                self.assertTrue(rem["commit_sha"], "Local commit should be created before push rejection")
                self.assertIn("git push", rem["error"].lower())

                # Orchestrator halts failed and Stage 5 Release MUST NOT run or merge unremediated remote commits
                self.assertEqual(final["stages"]["orchestrator"]["status"], "failed")
                self.assertEqual(final["stages"]["release"]["status"], "idle")
                self.assertFalse(final["stages"]["release"]["pr_merged"])
                self.assertFalse(release_log.exists(), "Release agent must NEVER run after remediation push failure")
                self.assertNotIn("pr merge", gh_log.read_text(encoding="utf-8"))

                # Manual Stage 5 Release start must also be blocked (400)
                c_rel, _ = h.post_json(
                    "/api/persistence/stage/action",
                    {"project": h.project_id, "stage_id": "release", "action": "start"},
                )
                self.assertEqual(c_rel, 400)

    def test_e2e_17_untrusted_fork_pr_blocked_from_auto_activation(self) -> None:
        """When `gh pr list` returns an external fork PR (`isCrossRepository: true`, `authorAssociation: 'NONE'`)
        with `[PERSISTENT]`, auto-poll MUST refuse to auto-activate it and keep Orchestrator idle."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, bare = _init_git_repo_with_bare_remote(base, "e2e-fork-block")
            pr_sha = _push_feature_pr_branch(base, bare, "feat/fork-97", "app.txt", "initial\nfork-change\n", "Fork PR #97")
            pr_url_97 = "https://github.com/zunsxl/e2e-fork-block/pull/97"
            pr_url_98 = "https://github.com/zunsxl/e2e-fork-block/pull/98"

            bin_dir = base / "bin"
            _install_fake_gh(
                bin_dir,
                f"""import json, sys
args = sys.argv[1:]
if args[:2] == ["pr", "list"]:
    print(json.dumps([
        {{
            "number": 97,
            "title": "[PERSISTENT] Untrusted external fork PR",
            "body": "Attempt auto-activation from external fork.",
            "headRefName": "feat/fork-97",
            "baseRefName": "main",
            "headRefOid": {pr_sha!r},
            "url": {pr_url_97!r},
            "updatedAt": "2026-12-16T12:00:00Z",
            "createdAt": "2026-12-16T12:00:00Z",
            "author": {{"login": "external-user"}},
            "authorAssociation": "NONE",
            "isCrossRepository": True,
            "isDraft": False,
            "state": "OPEN",
        }},
        {{
            "number": 98,
            "title": "[PERSISTENT] First-time contributor untrusted PR",
            "body": "Untrusted author association.",
            "headRefName": "feat/fork-97",
            "baseRefName": "main",
            "headRefOid": {pr_sha!r},
            "url": {pr_url_98!r},
            "updatedAt": "2026-12-16T12:05:00Z",
            "createdAt": "2026-12-16T12:05:00Z",
            "author": {{"login": "newcomer"}},
            "authorAssociation": "FIRST_TIME_CONTRIBUTOR",
            "isCrossRepository": False,
            "isDraft": False,
            "state": "OPEN",
        }},
    ]))
    sys.exit(0)
sys.exit(0)
""",
            )

            skill_dir = base / "skill"
            _make_executable(skill_dir / "scripts" / "run-codex.sh", "#!/usr/bin/env bash\nexit 0\n")
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", "#!/usr/bin/env bash\necho IN_GIT_REPO=true\necho HAS_GITHUB_REMOTE=false\n")

            env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
                "CODEX_PERSISTENT_EXEC_LOCK_DIR": str(base / "locks"),
            }
            with _LiveMonitorHarness(repo, env, github_slug="zunsxl/e2e-fork-block") as h:
                c, resp = h.post_json("/api/persistence/pr-watch/poll", {"project": h.project_id})
                self.assertEqual(c, 200)
                self.assertTrue(resp["ok"])
                self.assertIsNone(resp["poll"]["activated_pr"], "External fork / untrusted PR must NOT auto-activate")
                self.assertEqual([p["number"] for p in resp["poll"]["open_matching_prs"]], [97, 98])
                fork_pr = resp["poll"]["open_matching_prs"][0]
                self.assertTrue(fork_pr["is_cross_repository"])
                self.assertEqual(fork_pr["author_association"], "NONE")

                # Orchestrator stays completely idle, no active PR set, watch_status marked untrusted, git stayed on main
                st = resp["state"]
                self.assertEqual(st["stages"]["orchestrator"]["status"], "idle")
                self.assertIsNone(st["active_pr"])
                watch_by_num = {p["number"]: p for p in st["pr_watch"]["open_matching_prs"]}
                self.assertEqual(watch_by_num[97]["watch_status"], "untrusted")
                self.assertEqual(watch_by_num[98]["watch_status"], "untrusted")
                self.assertEqual(_git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "main")
                self.assertNotIn("fork-change", (repo / "app.txt").read_text(encoding="utf-8"))

                # Direct non-forced activate_pr also rejects external fork PR with 403
                proj, _ = server.WorkflowHandler.config.resolve_project(h.project_id)
                code_403, err_403 = persistence_pipeline.activate_pr(proj, fork_pr, source="auto", force=False)
                self.assertEqual(code_403, 403)
                self.assertIn("cross-repository", err_403["error"])
                c_after, st_after = h.get_json(f"/api/persistence/state?project={h.project_id}")
                self.assertEqual(c_after, 200)
                self.assertEqual(st_after["stages"]["orchestrator"]["status"], "idle")


if __name__ == "__main__":
    unittest.main()
