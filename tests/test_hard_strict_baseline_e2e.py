#!/usr/bin/env python3
"""Extensive Hard-Strict Baseline E2E Test Suite across ALL pipelines.

Covers:
  1. [VERIFY] / Hold merge PR enforcement (passes gates + art-lint + parallel cold reviews, records usage.json,
     halts at VERIFIED_HOLD without merging or tagging main).
  2. Pre-merge verification inversion (fails on PR branch BEFORE merge -> main untouched; then passes -> merges,
     tags, and enforces strict `gh release view` check).
  3. Default-ON VERDICT_JSON schema enforcement & tampering defense (prose-only, wrong head_sha, blocking_issues
     contradiction, fenced-block spoof, and read-only violation ALL fail closed).
  4. Infrastructure / missing-gate fail-fast (no auto-PASS, zero AI remediation runs on [WinError 2] / ModuleNotFoundError).
  5. Parallel dual-failure merging (Art + Code both fail -> 1 remediation receives BOTH findings, forbidden harness
     paths like .workflow-monitor / .env.local / Saved/ stripped from commits, full post-remediation re-verification).
  6. Trusted author allowlisting, credential redaction, and peak single-turn context telemetry.
  7. Track B deterministic wave controller & plan pre-flight (cycle + parallel Owns overlap rejected; audit.py
     --strict-schema rejects missing/mismatched COMPLETION_REPORT_JSON and accepts schema-valid commits).
  8. Live cross-repo workspace baseline integrity audit (agents registry v2, 5 canonical roles, ~/.pi-profile-switch
     hygiene, the-winds-of-murim & murim-battle-sim project-profile hydration).
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server  # noqa: E402
from orchestrator import (  # noqa: E402
    agent_registry,
    audit as orch_audit,
    persistence_pipeline,
    strict_baseline,
    usage_stream,
)
from server.services import plan_service  # noqa: E402
from tests.test_persistence_e2e import (  # noqa: E402
    _LiveMonitorHarness,
    _git,
    _init_git_repo_with_bare_remote as _init_git_repo_with_bare_origin,
    _install_fake_gh,
    _make_executable,
)


def _write_strict_profile(
    repo: Path,
    *,
    quality_gates_command: list[str] | None = None,
    pre_merge_verify_command: list[str] | None = None,
    art_lint_script: str = "",
    trusted_authors: list[str] | None = None,
    allow_no_gates: bool = False,
) -> None:
    prof = {
        "schemaVersion": 1,
        "project": {
            "name": repo.name,
            "slug": repo.name,
            "short_prefix": "hsb",
            "description": "Hard-strict baseline E2E fixture repository.",
        },
        "paths": {"orchestrator_logs": "Saved/Logs/orchestrator"},
        "build": {
            "strict_baseline": True,
            "allow_no_gates": allow_no_gates,
            "quality_gates_command": quality_gates_command or [],
            "pre_merge_verify_command": pre_merge_verify_command or [],
            "art_lint_script": art_lint_script,
        },
        "agents": {
            "enabled_roles": ["planner", "implementer", "technical-artist", "code-reviewer", "art-reviewer"],
            "trusted_authors": trusted_authors if trusted_authors is not None else ["zunsxl"],
        },
        "sections": {
            "PROJECT_OVERVIEW": "Fixture game project.",
            "ENGINE_AND_TOOLCHAIN": "Python + Git",
            "CODEBASE_LAYOUT": "src/",
            "ARCHITECTURE_RULES": "Strict separation.",
            "ART_DIRECTION_SUMMARY": "Clean PBR.",
            "ASSET_PIPELINE": "Staging -> Content",
            "CHARACTER_PIPELINE": "Canonical rig.",
            "SCALABILITY_AND_PERFORMANCE": "60 FPS.",
            "VERIFICATION_COMMANDS": "tools/verify-all.sh",
            "QUALITY_GATES": "quality-gates/run_gates.py",
            "REVIEW_AND_RELEASE_ARTIFACTS": "docs/specs/",
            "GOVERNANCE_DOCS": "docs/decisions.md",
        },
    }
    (repo / "project-profile.json").write_text(json.dumps(prof, indent=2) + "\n", encoding="utf-8")


def _write_fake_gh(
    bin_dir: Path,
    repo: Path,
    *,
    pr_payload: dict,
    branch: str,
    release_view_rc: int = 0,
) -> Path:
    return _install_fake_gh(
        bin_dir,
        f"""import json, subprocess, sys
args = sys.argv[1:]
if args[:2] == ["pr", "list"]:
    print({json.dumps([pr_payload])!r})
    sys.exit(0)
if args[:2] == ["pr", "view"]:
    print(json.dumps({{"state": "OPEN"}}))
    sys.exit(0)
if args[:2] == ["pr", "merge"]:
    repo_dir = {str(repo)!r}
    subprocess.run(["git", "-C", repo_dir, "fetch", "-q", "origin", {branch!r}], check=True)
    subprocess.run(["git", "-C", repo_dir, "checkout", "-q", "main"], check=True)
    subprocess.run(["git", "-C", repo_dir, "merge", "-q", "--no-ff", {branch!r}, "-m", "Merge PR"], check=True)
    subprocess.run(["git", "-C", repo_dir, "push", "-q", "origin", "main"], check=True)
    print("Merged pull request")
    sys.exit(0)
if args[:2] == ["release", "view"]:
    if {int(release_view_rc)} != 0:
        print("release not found", file=sys.stderr)
        sys.exit({int(release_view_rc)})
    print("tagName: v0.2.2")
    sys.exit(0)
if args[:2] == ["repo", "view"]:
    print("main" if "defaultBranchRef" in " ".join(args) else json.dumps({{"name": {repo.name!r}}}))
    sys.exit(0)
sys.exit(0)
""",
    )


class TestHardStrictBaselineE2E(unittest.TestCase):
    """End-to-end tests enforcing the hard-strict baseline across Persistence, Wave Controller, and Workspace."""

    def test_e2e_hsb_1_verify_hold_pr_passes_reviews_and_art_lint_without_merging(self) -> None:
        """[VERIFY] PR runs configured gates + auto art-lint + parallel reviews + usage.json, then halts at VERIFIED_HOLD."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, bare = _init_git_repo_with_bare_origin(base, "hsb-verify-hold")
            art_lint_ran = base / "art-lint-ran.txt"
            _make_executable(
                repo / "tools" / "run_gate.py",
                "#!/usr/bin/env python3\nprint('PASS deterministic gate')\n",
            )
            _make_executable(
                repo / "tools" / "art" / "lint_art.py",
                f"#!/usr/bin/env python3\nfrom pathlib import Path\nPath({str(art_lint_ran)!r}).write_text('linted\\n')\nprint('ART LINT PASS')\n",
            )
            _write_strict_profile(
                repo,
                quality_gates_command=["tools/run_gate.py"],
                art_lint_script="tools/art/lint_art.py",
                trusted_authors=["zunsxl"],
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-q", "-m", "add profile and gates")
            _git(repo, "push", "-q", "origin", "main")
            main_sha_before = _git(repo, "rev-parse", "main").stdout.strip()

            # PR branch adds an art file so Stage 2 auto-triggers lint_art.py
            branch = "feat/verify-lighting"
            _git(repo, "checkout", "-q", "-b", branch)
            (repo / "Staging" / "Meshes").mkdir(parents=True, exist_ok=True)
            (repo / "Staging" / "Meshes" / "SM_Lantern.fbx").write_bytes(b"Kaydara FBX Binary  \x00\x1a\x00")
            _git(repo, "add", ".")
            _git(repo, "commit", "-q", "-m", "add lantern mesh")
            _git(repo, "push", "-q", "origin", branch)
            pr_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
            _git(repo, "checkout", "-q", "main")

            bin_dir = base / "bin"
            _write_fake_gh(
                bin_dir,
                repo,
                branch=branch,
                pr_payload={
                    "number": 71,
                    "title": "[VERIFY] Lighting & Lantern Pass",
                    "body": "Review only — hold merge until visual inspection completes.",
                    "headRefName": branch,
                    "baseRefName": "main",
                    "headRefOid": pr_sha,
                    "url": "https://github.com/zunsxl/hsb-verify-hold/pull/71",
                    "updatedAt": "2026-12-17T12:00:00Z",
                    "createdAt": "2026-12-17T12:00:00Z",
                    "author": {"login": "zunsxl"},
                    "isCrossRepository": False,
                    "isDraft": False,
                    "state": "OPEN",
                },
            )
            skill_dir = base / "skill"
            _make_executable(skill_dir / "scripts" / "run-codex.sh", "#!/usr/bin/env bash\nexit 0\n")
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", "#!/usr/bin/env bash\necho NEXT_TAG=v0.2.2\necho DEFAULT_BRANCH=main\n")

            fake_pi = base / "fake-pi.py"
            _make_executable(
                fake_pi,
                """#!/usr/bin/env python3
import json, os, subprocess, sys
role = os.environ.get("WORKFLOW_AGENT_ROLE", "implementer")
prompt = sys.stdin.read()
assert len(prompt) > 100
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "usage": {"input": 1200, "output": 240, "cacheRead": 500, "cost": {"total": 0.012}}, "content": [{"type": "text", "text": f"Checked.\\nVERDICT_JSON:\\n```json\\n{json.dumps({'schemaVersion': 1, 'role': role, 'verdict': 'PASS', 'head_sha': sha, 'merge_hold_detected': False, 'checks_run': [{'name': 'visual', 'status': 'PASS'}], 'blocking_issues': []})}\\n```\\nVERDICT: PASS"}]}}))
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
            with _LiveMonitorHarness(repo, env, github_slug="zunsxl/hsb-verify-hold") as h:
                code, resp = h.post_json("/api/persistence/pr-watch/poll", {"project": h.project_id})
                self.assertEqual(code, 200)
                self.assertEqual(resp["poll"]["activated_pr"]["number"], 71)
                final = h.wait_until(
                    lambda s: s["stages"]["orchestrator"]["status"] in ("completed", "failed", "stopped")
                    and s["stages"]["release"]["status"] in ("completed", "failed", "stopped"),
                    timeout=20.0,
                )
                self.assertTrue(art_lint_ran.is_file(), "Stage 2 must auto-run art_lint_script when art files changed")
                self.assertEqual(final["stages"]["quality-gates"]["verdict"], "PASS")
                self.assertEqual(final["stages"]["art-reviewer"]["verdict"], "PASS")
                self.assertEqual(final["stages"]["code-review"]["verdict"], "PASS")
                self.assertEqual(final["stages"]["release"]["verdict"], "VERIFIED_HOLD")
                self.assertFalse(final["stages"]["release"]["pr_merged"])
                self.assertEqual(final["stages"]["orchestrator"]["verdict"], "VERIFIED_HOLD")
                # Real usage.json recorded for reviewers
                for st_key in ("art-reviewer", "code-review"):
                    usage = final["stages"][st_key].get("usage") or {}
                    self.assertGreater(usage.get("output", 0), 0)
                    usage_file = Path(final["stages"][st_key]["raw_log_path"]).parent / "usage.json"
                    self.assertTrue(usage_file.is_file(), f"Missing usage.json for {st_key}")
                # main branch MUST remain untouched (never merged!) and no new tag created beyond initial v0.2.1
                self.assertEqual(_git(repo, "rev-parse", "main").stdout.strip(), main_sha_before)
                self.assertNotIn("v0.2.2", _git(bare, "tag").stdout.splitlines())

    def test_e2e_hsb_2_pre_merge_verify_blocks_merge_and_strict_gh_release_view_enforced(self) -> None:
        """Pre-merge verify runs on PR branch BEFORE merge; failing it aborts merge; failing gh release view fails release."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, bare = _init_git_repo_with_bare_origin(base, "hsb-premerge-order")
            pre_gate_ok_flag = base / "premerge-ok.flag"
            pre_gate_branch_log = base / "premerge-branch.txt"
            _make_executable(repo / "tools" / "run_gate.py", "#!/usr/bin/env python3\nprint('PASS')\n")
            _make_executable(
                repo / "tools" / "pre_merge_check.py",
                f"""#!/usr/bin/env python3
import pathlib, subprocess, sys
br = subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], text=True).strip()
pathlib.Path({str(pre_gate_branch_log)!r}).write_text(br + "\\n", encoding="utf-8")
if not pathlib.Path({str(pre_gate_ok_flag)!r}).is_file():
    print("PRE-MERGE BUILD FAILED ON PR BRANCH", file=sys.stderr)
    sys.exit(1)
print("PRE-MERGE BUILD PASSED ON", br)
""",
            )
            _write_strict_profile(
                repo,
                quality_gates_command=["tools/run_gate.py"],
                pre_merge_verify_command=["tools/pre_merge_check.py"],
                trusted_authors=["zunsxl"],
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-q", "-m", "add strict profile")
            _git(repo, "push", "-q", "origin", "main")
            main_sha_before = _git(repo, "rev-parse", "main").stdout.strip()

            branch = "feat/auto-rel-72"
            _git(repo, "checkout", "-q", "-b", branch)
            (repo / "feature.py").write_text("VALUE = 42\n", encoding="utf-8")
            _git(repo, "add", "feature.py")
            _git(repo, "commit", "-q", "-m", "implement feature")
            _git(repo, "push", "-q", "origin", branch)
            pr_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
            _git(repo, "checkout", "-q", "main")

            pr_payload = {
                "number": 72,
                "title": "[AUTO-RELEASE] Feature 72",
                "body": "Automated release after full verification.",
                "headRefName": branch,
                "baseRefName": "main",
                "headRefOid": pr_sha,
                "url": "https://github.com/zunsxl/hsb-premerge-order/pull/72",
                "updatedAt": "2026-12-17T12:00:00Z",
                "createdAt": "2026-12-17T12:00:00Z",
                "author": {"login": "zunsxl"},
                "isCrossRepository": False,
                "isDraft": False,
                "state": "OPEN",
            }
            bin_dir = base / "bin"
            # Start with gh release view failing so we test BOTH pre-merge block AND strict release view block
            _write_fake_gh(bin_dir, repo, branch=branch, pr_payload=pr_payload, release_view_rc=1)
            skill_dir = base / "skill"
            _make_executable(skill_dir / "scripts" / "run-codex.sh", "#!/usr/bin/env bash\nexit 0\n")
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", "#!/usr/bin/env bash\necho NEXT_TAG=v0.2.2\necho DEFAULT_BRANCH=main\n")

            fake_pi = base / "fake-pi.py"
            _make_executable(
                fake_pi,
                """#!/usr/bin/env python3
import json, os, subprocess, sys
role = os.environ.get("WORKFLOW_AGENT_ROLE", "implementer")
_ = sys.stdin.read()
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
if role == "implementer":
    subprocess.run(["git", "tag", "-f", "v0.2.2"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["git", "push", "-f", "origin", "refs/tags/v0.2.2"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "RELEASE_TAG: v0.2.2\\nRELEASE_URL: https://github.com/zunsxl/hsb-premerge-order/releases/tag/v0.2.2\\nVERDICT: PASS"}]}}))
else:
    vj = {"schemaVersion": 1, "role": role, "verdict": "PASS", "head_sha": sha, "merge_hold_detected": False, "checks_run": [], "blocking_issues": []}
    print(json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": f"OK\\nVERDICT_JSON:\\n```json\\n{json.dumps(vj)}\\n```\\nVERDICT: PASS"}]}}))
""",
            )
            env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_AGY_BIN": str(fake_pi),
                "PERSISTENCE_CODEX_BIN": str(fake_pi),
                "PERSISTENCE_STRICT_GH_RELEASE_VIEW": "1",
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
                "CODEX_PERSISTENT_EXEC_LOCK_DIR": str(base / "locks"),
            }
            with _LiveMonitorHarness(repo, env, github_slug="zunsxl/hsb-premerge-order") as h:
                # Pass 1: pre_merge_check FAILS -> PR MUST NOT merge into main!
                code, _ = h.post_json("/api/persistence/pr-watch/poll", {"project": h.project_id})
                self.assertEqual(code, 200)
                st1 = h.wait_until(lambda s: s["stages"]["orchestrator"]["status"] in ("completed", "failed"), timeout=20.0)
                self.assertEqual(st1["stages"]["release"]["status"], "failed")
                self.assertFalse(st1["stages"]["release"]["pr_merged"])
                self.assertIn("Pre-merge verification failed on PR branch", st1["stages"]["release"]["findings_summary"])
                self.assertNotEqual(pre_gate_branch_log.read_text(encoding="utf-8").strip(), "main")
                self.assertEqual(_git(repo, "rev-parse", "main").stdout.strip(), main_sha_before)

                # Pass 2: pre_merge_check PASSES, merges, tags, BUT `gh release view` fails -> Stage 5 FAILS CLOSED!
                pre_gate_ok_flag.write_text("ok\n", encoding="utf-8")
                c2, _ = h.post_json(
                    "/api/persistence/stage/action",
                    {"project": h.project_id, "stage_id": "orchestrator", "action": "resume"},
                )
                self.assertEqual(c2, 200)
                st2 = h.wait_until(
                    lambda s: s["stages"]["release"]["attempt"] >= 2 and s["stages"]["orchestrator"]["status"] in ("completed", "failed"),
                    timeout=20.0,
                )
                self.assertEqual(st2["stages"]["release"]["status"], "failed")
                self.assertIn("gh release view", st2["stages"]["release"]["findings_summary"])

                # Pass 3: `gh release view` succeeds -> Release PASSES with tag_verified=True!
                _write_fake_gh(bin_dir, repo, branch=branch, pr_payload=pr_payload, release_view_rc=0)
                c3, _ = h.post_json(
                    "/api/persistence/stage/action",
                    {"project": h.project_id, "stage_id": "orchestrator", "action": "resume"},
                )
                self.assertEqual(c3, 200)
                st3 = h.wait_until(
                    lambda s: s["stages"]["release"]["attempt"] >= 3 and s["stages"]["orchestrator"]["status"] in ("completed", "failed"),
                    timeout=20.0,
                )
                self.assertEqual(st3["stages"]["release"]["status"], "completed")
                self.assertTrue(st3["stages"]["release"]["tag_verified"])
                self.assertEqual(st3["stages"]["release"]["release_tag"], "v0.2.2")

    def test_e2e_hsb_3_verdict_json_tampering_and_readonly_violation_rejected_by_default(self) -> None:
        """Default hard-strict mode rejects prose-only PASS, wrong head_sha, contradiction, fenced spoof, and repo mutation."""
        head = "abcdef1234567890"
        # 1. Prose-only PASS rejected under require_json=True
        v1, s1 = persistence_pipeline.parse_review_verdict(
            "Looks great!\nVERDICT: PASS", 0, expected_role="code-reviewer", expected_head_sha=head, require_json=True
        )
        self.assertEqual(v1, "FAIL")
        self.assertIn("Missing required VERDICT_JSON", s1)

        # 2. Wrong head_sha rejected
        bad_sha_txt = (
            'VERDICT_JSON:\n```json\n'
            + json.dumps({
                "schemaVersion": 1, "role": "code-reviewer", "verdict": "PASS",
                "head_sha": "0000000000000000", "merge_hold_detected": False,
                "checks_run": [], "blocking_issues": [],
            })
            + '\n```\nVERDICT: PASS'
        )
        v2, s2 = persistence_pipeline.parse_review_verdict(
            bad_sha_txt, 0, expected_role="code-reviewer", expected_head_sha=head, require_json=True
        )
        self.assertEqual(v2, "FAIL")
        self.assertIn("does not match reviewed HEAD", s2)

        # 3. Contradictory PASS with blocking_issues rejected
        contra_txt = (
            'VERDICT_JSON:\n```json\n'
            + json.dumps({
                "schemaVersion": 1, "role": "art-reviewer", "verdict": "PASS",
                "head_sha": head, "merge_hold_detected": False,
                "checks_run": [],
                "blocking_issues": [{"severity": "CRITICAL", "path": "a.fbx", "summary": "broken UV", "fix": "re-unwrap"}],
            })
            + '\n```\nVERDICT: PASS'
        )
        v3, s3 = persistence_pipeline.parse_review_verdict(
            contra_txt, 0, expected_role="art-reviewer", expected_head_sha=head, require_json=True
        )
        self.assertEqual(v3, "FAIL")
        self.assertIn("contradiction", s3.lower())

        # 4. Spoofed VERDICT: PASS inside fenced code block rejected even with require_json=False
        spoof_txt = "Example format:\n```\nVERDICT: PASS\n```\nStill investigating..."
        v4, _ = persistence_pipeline.parse_review_verdict(spoof_txt, 0, require_json=False)
        self.assertEqual(v4, "FAIL")

        # 5. Live read-only violation test: cold reviewer mutating a file fails immediately with READ_ONLY_VIOLATION
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, _ = _init_git_repo_with_bare_origin(base, "hsb-ro-violation")
            _make_executable(repo / "tools" / "run_gate.py", "#!/usr/bin/env python3\nprint('PASS')\n")
            _write_strict_profile(repo, quality_gates_command=["tools/run_gate.py"])
            _git(repo, "add", ".")
            _git(repo, "commit", "-q", "-m", "init")
            _git(repo, "push", "-q", "origin", "main")
            skill_dir = base / "skill"
            _make_executable(skill_dir / "scripts" / "run-codex.sh", "#!/usr/bin/env bash\nexit 0\n")
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", "#!/usr/bin/env bash\necho NEXT_TAG=v0.2.2\n")
            rogue_pi = base / "rogue-pi.py"
            _make_executable(
                rogue_pi,
                """#!/usr/bin/env python3
import json, os, pathlib, subprocess, sys
role = os.environ.get("WORKFLOW_AGENT_ROLE", "implementer")
_ = sys.stdin.read()
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
if role == "code-reviewer":
    pathlib.Path("rogue_edit.txt").write_text("illegal mutation\\n", encoding="utf-8")
vj = {"schemaVersion": 1, "role": role, "verdict": "PASS", "head_sha": sha, "merge_hold_detected": False, "checks_run": [], "blocking_issues": []}
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": f"VERDICT_JSON:\\n```json\\n{json.dumps(vj)}\\n```\\nVERDICT: PASS"}]}}))
""",
            )
            env = {
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "PERSISTENCE_AGY_BIN": str(rogue_pi),
                "PERSISTENCE_CODEX_BIN": str(rogue_pi),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
                "CODEX_PERSISTENT_EXEC_LOCK_DIR": str(base / "locks"),
            }
            with _LiveMonitorHarness(repo, env) as h:
                h.post_json(
                    "/api/persistence/settings",
                    {"project": h.project_id, "stage_remediation_passes": {"code-review": 0}},
                )
                c, _ = h.post_json(
                    "/api/persistence/stage/action",
                    {"project": h.project_id, "stage_id": "orchestrator", "action": "start"},
                )
                self.assertEqual(c, 200)
                st = h.wait_until(lambda s: s["stages"]["orchestrator"]["status"] in ("completed", "failed"), timeout=20.0)
                self.assertEqual(st["stages"]["code-review"]["status"], "failed")
                self.assertIn("READ_ONLY_VIOLATION", st["stages"]["code-review"]["findings_summary"])

    def test_e2e_hsb_4_infra_error_and_missing_gates_fail_fast_without_remediation(self) -> None:
        """Missing gates refuse auto-PASS, and infra/env errors (ModuleNotFoundError) halt with 0 remediation calls."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # Subcase A: Repo with NO gate script and allow_no_gates=false (default) -> FAIL + 0 remediations
            repo_a = base / "no-gates-repo"
            repo_a.mkdir()
            _git(repo_a, "init", "-q", "-b", "main")
            _git(repo_a, "config", "user.email", "t@e.com")
            _git(repo_a, "config", "user.name", "T")
            (repo_a / "README.md").write_text("# empty\n", encoding="utf-8")
            _git(repo_a, "add", ".")
            _git(repo_a, "commit", "-q", "-m", "init")

            rem_called = base / "rem-called.txt"
            skill_dir = base / "skill"
            _make_executable(
                skill_dir / "scripts" / "run-codex.sh",
                f"#!/usr/bin/env bash\necho CALLED >> {rem_called.as_posix()!r}\nexit 0\n",
            )
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", "#!/usr/bin/env bash\necho NEXT_TAG=v0.1.0\n")
            env = {
                "CODEX_PERSISTENT_EXEC_SKILL_DIR": str(skill_dir),
                "WORKFLOW_DEFAULT_MODELS_FILE": str(base / "std.json"),
                "WORKFLOW_PERSISTENCE_DEFAULT_MODELS_FILE": str(base / "pers.json"),
                "CODEX_PERSISTENT_EXEC_LOCK_DIR": str(base / "locks"),
            }
            with _LiveMonitorHarness(repo_a, env) as h:
                c, _ = h.post_json(
                    "/api/persistence/stage/action",
                    {"project": h.project_id, "stage_id": "orchestrator", "action": "start"},
                )
                self.assertEqual(c, 200)
                st = h.wait_until(lambda s: s["stages"]["orchestrator"]["status"] in ("completed", "failed"), timeout=15.0)
                self.assertEqual(st["stages"]["quality-gates"]["status"], "failed")
                self.assertEqual(st["stages"]["orchestrator"]["status"], "failed")
                self.assertIn("INFRA_ERROR", st["stages"]["orchestrator"]["error"])
                self.assertFalse(rem_called.exists(), "AI remediation must NEVER spawn on missing gate / infra error")

            # Subcase B: Gate crashes with ModuleNotFoundError: No module named 'numpy' -> FAIL FAST + 0 remediations
            repo_b = base / "missing-numpy-repo"
            repo_b.mkdir()
            _git(repo_b, "init", "-q", "-b", "main")
            _git(repo_b, "config", "user.email", "t@e.com")
            _git(repo_b, "config", "user.name", "T")
            _make_executable(
                repo_b / "tools" / "run_gate.py",
                "#!/usr/bin/env python3\nimport sys\nprint(\"ModuleNotFoundError: No module named 'numpy'\", file=sys.stderr)\nsys.exit(1)\n",
            )
            _write_strict_profile(repo_b, quality_gates_command=["tools/run_gate.py"])
            _git(repo_b, "add", ".")
            _git(repo_b, "commit", "-q", "-m", "init")
            with _LiveMonitorHarness(repo_b, env) as h:
                c, _ = h.post_json(
                    "/api/persistence/stage/action",
                    {"project": h.project_id, "stage_id": "orchestrator", "action": "start"},
                )
                self.assertEqual(c, 200)
                st = h.wait_until(lambda s: s["stages"]["orchestrator"]["status"] in ("completed", "failed"), timeout=15.0)
                self.assertEqual(st["stages"]["orchestrator"]["status"], "failed")
                self.assertIn("INFRA_ERROR", st["stages"]["orchestrator"]["error"])
                self.assertFalse(rem_called.exists(), "AI remediation must NEVER spawn on ModuleNotFoundError")

    def test_e2e_hsb_5_parallel_dual_failure_merges_findings_and_blocks_forbidden_harness_paths(self) -> None:
        """Both Art & Code fail in parallel -> 1 remediation sees BOTH findings, excludes .workflow-monitor/.env.local/Saved/, re-verifies."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, bare = _init_git_repo_with_bare_origin(base, "hsb-dual-fail")
            _make_executable(repo / "tools" / "run_gate.py", "#!/usr/bin/env python3\nprint('PASS')\n")
            _write_strict_profile(repo, quality_gates_command=["tools/run_gate.py"])
            _git(repo, "add", ".")
            _git(repo, "commit", "-q", "-m", "init")
            _git(repo, "push", "-q", "origin", "main")

            branch = "feat/dual-75"
            _git(repo, "checkout", "-q", "-b", branch)
            (repo / "scene.txt").write_text("draft\n", encoding="utf-8")
            _git(repo, "add", "scene.txt")
            _git(repo, "commit", "-q", "-m", "draft scene")
            _git(repo, "push", "-q", "origin", branch)

            fix_marker = repo / "fix_both.txt"
            captured_prompt = base / "rem-prompt.txt"

            fake_pi = base / "fake-pi.py"
            _make_executable(
                fake_pi,
                f"""#!/usr/bin/env python3
import json, os, pathlib, subprocess, sys
role = os.environ.get("WORKFLOW_AGENT_ROLE", "implementer")
_ = sys.stdin.read()
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
fixed = pathlib.Path({str(fix_marker)!r}).is_file()
if role == "art-reviewer":
    v = "PASS" if fixed else "FAIL"
    issues = [] if fixed else [{{"severity": "HIGH", "path": "scene.txt", "summary": "ART_DEFECT_UV_SEAM", "fix": "fix UV seam"}}]
    vj = {{"schemaVersion": 1, "role": role, "verdict": v, "head_sha": sha, "merge_hold_detected": False, "checks_run": [], "blocking_issues": issues}}
    print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "content": [{{"type": "text", "text": f"ART_DEFECT_UV_SEAM\\nVERDICT_JSON:\\n```json\\n{{json.dumps(vj)}}\\n```\\nVERDICT: {{v}}"}}]}}}}))
elif role == "code-reviewer":
    v = "PASS" if fixed else "FAIL"
    issues = [] if fixed else [{{"severity": "CRITICAL", "path": "scene.txt", "summary": "CODE_DEFECT_NULL_DEREF", "fix": "add null check"}}]
    vj = {{"schemaVersion": 1, "role": role, "verdict": v, "head_sha": sha, "merge_hold_detected": False, "checks_run": [], "blocking_issues": issues}}
    print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "content": [{{"type": "text", "text": f"CODE_DEFECT_NULL_DEREF\\nVERDICT_JSON:\\n```json\\n{{json.dumps(vj)}}\\n```\\nVERDICT: {{v}}"}}]}}}}))
elif role == "implementer":
    subprocess.run(["git", "tag", "-f", "v0.2.2"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["git", "push", "-f", "origin", "refs/tags/v0.2.2"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "content": [{{"type": "text", "text": "RELEASE_TAG: v0.2.2\\nRELEASE_URL: https://github.com/zunsxl/hsb-dual-fail/releases/tag/v0.2.2\\nVERDICT: PASS"}}]}}}}))
""",
            )
            skill_dir = base / "skill"
            _make_executable(skill_dir / "scripts" / "next-patch-version.sh", "#!/usr/bin/env bash\necho NEXT_TAG=v0.2.2\necho DEFAULT_BRANCH=main\n")
            _make_executable(
                skill_dir / "scripts" / "run-codex.sh",
                f"""#!/usr/bin/env bash
set -euo pipefail
{sys.executable!r} - "$@" <<'PYEOF'
import pathlib, sys
args = sys.argv[1:]
prompt_file = args[args.index("--prompt-file") + 1]
log_dir = pathlib.Path(args[args.index("--log-dir") + 1])
txt = pathlib.Path(prompt_file).read_text(encoding="utf-8")
pathlib.Path({str(captured_prompt)!r}).write_text(txt, encoding="utf-8")
# Write real fix PLUS forbidden harness files that MUST NOT be committed!
pathlib.Path({str(fix_marker)!r}).write_text("fixed art and code\\n", encoding="utf-8")
pathlib.Path(".workflow-monitor").write_text("opt-in\\n", encoding="utf-8")
pathlib.Path(".env.local").write_text("SECRET=123\\n", encoding="utf-8")
pathlib.Path("Saved").mkdir(exist_ok=True)
pathlib.Path("Saved/leak.log").write_text("junk\\n", encoding="utf-8")
pathlib.Path("stale.exit.json").write_text("{{}}\\n", encoding="utf-8")
log_dir.mkdir(parents=True, exist_ok=True)
raw_log = log_dir / "codex-raw.jsonl"
last_msg = log_dir / "last_message.txt"
raw_log.write_text('{{"type":"thread.started","thread_id":"hsb-rem-1"}}\\n', encoding="utf-8")
last_msg.write_text("Fixed both art and code findings.\\n", encoding="utf-8")
print("STATUS=ok")
print("EXIT_CODE=0")
print("SESSION_ID=hsb-rem-1")
print(f"RAW_LOG_FILE={{raw_log}}")
print(f"LAST_MESSAGE_FILE={{last_msg}}")
PYEOF
""",
            )
            bin_dir = base / "bin"
            _write_fake_gh(
                bin_dir,
                repo,
                branch=branch,
                pr_payload={
                    "number": 75,
                    "title": "[AUTO-RELEASE] Dual Failure Test",
                    "body": "",
                    "headRefName": branch,
                    "baseRefName": "main",
                    "headRefOid": _git(repo, "rev-parse", branch).stdout.strip(),
                    "url": "https://github.com/zunsxl/hsb-dual-fail/pull/75",
                    "updatedAt": "2026-12-17T12:00:00Z",
                    "createdAt": "2026-12-17T12:00:00Z",
                    "author": {"login": "zunsxl"},
                    "isCrossRepository": False,
                    "isDraft": False,
                    "state": "OPEN",
                },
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
            with _LiveMonitorHarness(repo, env, github_slug="zunsxl/hsb-dual-fail") as h:
                h.post_json(
                    "/api/persistence/settings",
                    {"project": h.project_id, "stage_remediation_passes": {"art-reviewer": 2, "code-review": 2}},
                )
                c, _ = h.post_json("/api/persistence/pr-watch/poll", {"project": h.project_id})
                self.assertEqual(c, 200)
                st = h.wait_until(
                    lambda s: s["stages"]["orchestrator"]["status"] in ("completed", "failed")
                    and s["stages"]["release"]["status"] in ("completed", "failed"),
                    timeout=25.0,
                )
                self.assertEqual(st["stages"]["orchestrator"]["status"], "completed")
                self.assertEqual(st["stages"]["release"]["verdict"], "PASS")
                # Remediation received BOTH Art and Code blocking findings in ONE pass!
                rem_prompt = captured_prompt.read_text(encoding="utf-8")
                self.assertIn("ART_DEFECT_UV_SEAM", rem_prompt)
                self.assertIn("CODE_DEFECT_NULL_DEREF", rem_prompt)
                self.assertEqual(st["stages"]["orchestrator"]["remediation_passes_used"], 1)
                # Both reviewers re-verified AFTER remediation (attempt >= 2)
                self.assertGreaterEqual(st["stages"]["art-reviewer"]["attempt"], 2)
                self.assertGreaterEqual(st["stages"]["code-review"]["attempt"], 2)
                # ZERO forbidden harness paths committed to git history!
                committed_files = _git(repo, "log", "--name-only", "--pretty=format:", f"{branch}").stdout.splitlines()
                for bad in (".workflow-monitor", ".env.local", "Saved/leak.log", "stale.exit.json"):
                    self.assertNotIn(bad, committed_files, f"Forbidden harness file {bad} leaked into commit!")
                self.assertIn("fix_both.txt", committed_files)

    def test_e2e_hsb_6_trusted_authors_credential_redaction_and_peak_context_telemetry(self) -> None:
        """Verify trusted_authors enforcement, secret redaction, and single-turn peak max_context_tokens."""
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "trust-repo"
            repo.mkdir()
            _write_strict_profile(repo, trusted_authors=["zunsxl"])

            ok_good, _ = persistence_pipeline._check_pr_trust(
                {"is_cross_repository": False, "author": "zunsxl"}, project_dir=repo
            )
            self.assertTrue(ok_good)
            ok_bad, reason = persistence_pipeline._check_pr_trust(
                {"is_cross_repository": False, "author": "random-external"}, project_dir=repo
            )
            self.assertFalse(ok_bad)
            self.assertIn("trusted_authors", reason)

        # Credential redaction
        raw_cmd = "ttyd -p 7681 -c admin:SuperSecret123 --token ghp_1234567890abcdef1234567890 Authorization: Bearer sk-abcdef12345678901234"
        redacted = strict_baseline.sanitize_command_line(raw_cmd)
        self.assertNotIn("SuperSecret123", redacted)
        self.assertNotIn("ghp_1234567890", redacted)
        self.assertNotIn("sk-abcdef", redacted)

        # Peak single-turn context (NOT cumulative sum!) via real run_streaming_agent execution
        with tempfile.TemporaryDirectory() as td_u:
            u_root = Path(td_u)
            stub = u_root / "emit_usage.py"
            stub.write_text(
                "import json\n"
                "print(json.dumps({'type': 'turn_start'}))\n"
                "print(json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'usage': {'input': 1000, 'output': 200, 'cacheRead': 5000, 'cacheWrite': 0, 'cost': {'total': 0.01}}, 'content': [{'type': 'text', 'text': 'turn 1'}]}}))\n"
                "print(json.dumps({'type': 'turn_start'}))\n"
                "print(json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'usage': {'input': 1200, 'output': 300, 'cacheRead': 8000, 'cacheWrite': 0, 'cost': {'total': 0.02}}, 'content': [{'type': 'text', 'text': 'turn 2'}]}}))\n",
                encoding="utf-8",
            )
            log_f = u_root / "agent.log"
            usage_f = u_root / "usage.json"
            res_u = usage_stream.run_streaming_agent(
                cmd=[sys.executable, str(stub)],
                cwd=u_root,
                env=os.environ.copy(),
                log_path=log_f,
                usage_path=usage_f,
                ticket_id="ARCH-001",
                run_id="run-1",
                provider="antigravity",
                model="gemini-4-hydrogen",
                thinking="high",
            )
            self.assertEqual(res_u["exit_code"], 0)
            u_data = json.loads(usage_f.read_text(encoding="utf-8"))
            self.assertEqual(u_data["turns"], 2)
            self.assertEqual(u_data["max_context_tokens"], 9200, "max_context_tokens must be peak single-turn context, not cumulative 15200")

    def test_e2e_hsb_7_track_b_plan_preflight_cycle_and_audit_strict_schema(self) -> None:
        """Track B enforces DAG cycle/overlap rejection in _finalize_plan_pr and COMPLETION_REPORT_JSON in audit.py --strict-schema."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "track-b"
            repo.mkdir()
            _git(repo, "init", "-q", "-b", "main")
            _git(repo, "config", "user.email", "t@e.com")
            _git(repo, "config", "user.name", "T")
            (repo / "README.md").write_text("init\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-q", "-m", "init")
            base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

            # 1. Plan finalizer rejects DAG cycle
            spec_dir = repo / "docs" / "specs"
            spec_dir.mkdir(parents=True)
            cycle_spec = spec_dir / "v0.3.0-technical-spec.md"
            cycle_spec.write_text(
                "# Technical Spec v0.3.0\n\n## Implementation Tickets\n"
                "| ID | Title | Owner | Scope and contract | Depends on | ACs | Checks |\n"
                "|---|---|---|---|---|---|---|\n"
                "| ARCH-001 | A | Implementer | Build A. **Owns:** `src/a.py`. **Shared edits:** None. | ARCH-002 | AC-1 | T-1 |\n"
                "| ARCH-002 | B | Implementer | Build B. **Owns:** `src/b.py`. **Shared edits:** None. | ARCH-001 | AC-2 | T-2 |\n",
                encoding="utf-8",
            )
            ok_cyc, _, _, err_cyc = plan_service._finalize_plan_pr(repo, repo, "v0.3.0", "v0.3.0-spec", "main", "plan.md")
            self.assertFalse(ok_cyc)
            self.assertIn("cycle", err_cyc.lower())

            # 2. Plan finalizer rejects parallel Owns overlap
            cycle_spec.write_text(
                "# Technical Spec v0.3.0\n\n## Implementation Tickets\n"
                "| ID | Title | Owner | Scope and contract | Depends on | ACs | Checks |\n"
                "|---|---|---|---|---|---|---|\n"
                "| ARCH-001 | A | Implementer | Build A. **Owns:** `src/shared.py`. **Shared edits:** None. | None | AC-1 | T-1 |\n"
                "| ARCH-002 | B | Implementer | Build B. **Owns:** `src/shared.py`. **Shared edits:** None. | None | AC-2 | T-2 |\n",
                encoding="utf-8",
            )
            ok_ov, _, _, err_ov = plan_service._finalize_plan_pr(repo, repo, "v0.3.0", "v0.3.0-spec", "main", "plan.md")
            self.assertFalse(ok_ov)
            self.assertIn("overlap", err_ov.lower())

            # 3. Clean disjoint spec + worktree commit audited via audit.py --strict-schema
            cycle_spec.write_text(
                "# Technical Spec v0.3.0\nStatus: Approved\n\n## Implementation Tickets\n"
                "| ID | Title | Owner | Scope and contract | Depends on | ACs | Checks |\n"
                "|---|---|---|---|---|---|---|\n"
                "| ARCH-001 | Core A | Implementer | Build A. **Owns:** `src/a.py`. **Shared edits:** None. | None | AC-1 | T-1 |\n",
                encoding="utf-8",
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-q", "-m", "add approved spec")
            spec_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

            _git(repo, "checkout", "-q", "-b", "v0.3.0-impl-ARCH-001")
            (repo / "src").mkdir(exist_ok=True)
            (repo / "src" / "a.py").write_text("X = 1\n", encoding="utf-8")
            _git(repo, "add", "src/a.py")
            _git(repo, "commit", "-q", "-m", "ARCH-001: implement src/a.py")
            ticket_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

            # Prose-only log FAILS under --strict-schema
            bad_log = root / "bad.log"
            bad_log.write_text("## Completion Report\nDone.\n", encoding="utf-8")
            buf_bad = io.StringIO()
            with contextlib.redirect_stdout(buf_bad):
                rc_bad = orch_audit.main([
                    "audit", "--repo-root", str(repo), "--spec", "docs/specs/v0.3.0-technical-spec.md",
                    "--ticket", "ARCH-001", "--worktree", str(repo), "--base-sha", spec_sha,
                    "--log-file", str(bad_log), "--strict-schema",
                ])
            self.assertNotEqual(rc_bad, 0)
            self.assertIn("HARD_STRICT_SCHEMA_MISSING", buf_bad.getvalue())

            # Schema-valid COMPLETION_REPORT_JSON PASSES under --strict-schema
            good_log = root / "good.log"
            comp_payload = {
                "schemaVersion": 1,
                "ticket_id": "ARCH-001",
                "role": "implementer",
                "branch": "v0.3.0-impl-ARCH-001",
                "commit_sha": ticket_sha,
                "files_modified": ["src/a.py"],
                "verification_results": [{"command": "python3 -m unittest", "exit_code": 0, "status": "PASS", "summary": "All unit tests passed"}],
                "blockers": [],
            }
            good_log.write_text(
                f"COMPLETION_REPORT_JSON:\n```json\n{json.dumps(comp_payload)}\n```\n",
                encoding="utf-8",
            )
            buf_good = io.StringIO()
            with contextlib.redirect_stdout(buf_good):
                rc_good = orch_audit.main([
                    "audit", "--repo-root", str(repo), "--spec", "docs/specs/v0.3.0-technical-spec.md",
                    "--ticket", "ARCH-001", "--worktree", str(repo), "--base-sha", spec_sha,
                    "--log-file", str(good_log), "--strict-schema",
                ])
            self.assertEqual(rc_good, 0, buf_good.getvalue())

    def test_e2e_hsb_8_live_workspace_cross_repo_hard_strict_baseline_audit(self) -> None:
        """Verify live workspace repos (agents, the-winds-of-murim, murim-battle-sim) & ~/.pi-profile-switch comply with baseline."""
        dev_root = ROOT.parent
        agents_dir = dev_root / "agents"
        if not agents_dir.is_dir():
            self.skipTest("Sibling agents repo not present")

        # 1. Registry v2 has exact 5 canonical roles & hardStrictBaseline=true
        reg = json.loads((agents_dir / "registry.json").read_text(encoding="utf-8"))
        self.assertEqual(reg["schemaVersion"], 2)
        self.assertTrue(reg["hardStrictBaseline"])
        expected_roles = {"planner", "implementer", "technical-artist", "code-reviewer", "art-reviewer"}
        self.assertEqual({r["id"] for r in reg["roles"]}, expected_roles)

        # 2. Local Pi profiles have ZERO stale instructions and ZERO retired role files
        pi_profiles = Path.home() / ".pi-profile-switch" / "profiles"
        if pi_profiles.is_dir():
            for retired in ("orchestrator.json", "overseer.json", "designer.json", "character-artist.json", "art-auditor.json", "performance-auditor.json", "world-builder.json"):
                self.assertFalse((pi_profiles / retired).exists(), f"Retired Pi profile still present: {retired}")
            for role_id in expected_roles:
                pf = pi_profiles / f"{role_id}.json"
                self.assertTrue(pf.is_file(), f"Missing canonical Pi profile: {pf}")
                pdata = json.loads(pf.read_text(encoding="utf-8"))
                self.assertNotIn("instructions", pdata, f"Stale hardcoded instructions found in {pf}")
                if role_id in ("code-reviewer", "art-reviewer"):
                    self.assertEqual(pdata.get("tools"), ["read", "grep", "find", "ls"])

        # 3. Live game repos hydrate all 5 roles with 0 missing/unresolved placeholders and enforce strict_baseline
        for game_name in ("the-winds-of-murim", "murim-battle-sim"):
            gdir = dev_root / game_name
            if not gdir.is_dir():
                continue
            prof = agent_registry.load_project_profile(gdir)
            self.assertTrue((prof.get("build") or {}).get("strict_baseline"), f"{game_name} missing strict_baseline=true")
            self.assertFalse((prof.get("build") or {}).get("allow_no_gates", False), f"{game_name} must not allow_no_gates")
            self.assertTrue((prof.get("build") or {}).get("quality_gates_command"), f"{game_name} missing quality_gates_command")
            self.assertEqual(set((prof.get("agents") or {}).get("enabled_roles") or []), expected_roles)
            self.assertIn("zunsxl", (prof.get("agents") or {}).get("trusted_authors") or [])
            for role_id in expected_roles:
                res = agent_registry.render_role_profile(role_id, gdir)
                self.assertEqual(res.get("missing_keys") or [], [], f"{game_name}/{role_id} missing keys")
                self.assertEqual(res.get("unresolved") or [], [], f"{game_name}/{role_id} unresolved placeholders")
                self.assertGreater(len(res.get("rendered") or ""), 1500)


if __name__ == "__main__":
    unittest.main()
