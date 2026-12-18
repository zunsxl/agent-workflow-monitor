#!/usr/bin/env python3
"""Unit tests for native CLI runtime (`agy` / `codex`) and dynamic profile hydration."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
ORCH = ROOT / "orchestrator"
if str(ORCH) not in sys.path:
    sys.path.insert(0, str(ORCH))

import agent_registry  # noqa: E402
import agent_runtime  # noqa: E402
import common  # noqa: E402
import dispatch  # noqa: E402
import persistence_pipeline  # noqa: E402
import usage_stream  # noqa: E402


def _make_fake_agents_repo(base: Path) -> Path:
    agents_repo = base / "agents"
    (agents_repo / "agents").mkdir(parents=True, exist_ok=True)
    registry = {
        "schemaVersion": 2,
        "placeholderSyntax": "{{KEY}}",
        "hardStrictBaseline": True,
        "fillerKeys": list(agent_registry.DEFAULT_FILLER_KEYS),
        "roles": [
            {
                "id": "planner",
                "name": "Planner",
                "category": "planning",
                "ui_group": "Planning",
                "read_only": False,
                "profile": "agents/planner.md",
                "stages": ["PLANNER"],
                "required_sections": ["PROJECT_NAME"],
            },
            {
                "id": "implementer",
                "name": "Implementer",
                "category": "execution",
                "ui_group": "Execution Workers",
                "read_only": False,
                "profile": "agents/implementer.md",
                "stages": [],
                "required_sections": ["PROJECT_NAME"],
            },
            {
                "id": "technical-artist",
                "name": "Technical Artist",
                "category": "execution",
                "ui_group": "Execution Workers",
                "read_only": False,
                "profile": "agents/technical-artist.md",
                "stages": [],
                "required_sections": ["PROJECT_NAME"],
            },
            {
                "id": "code-reviewer",
                "name": "Code Reviewer",
                "category": "review",
                "ui_group": "Cold Read-Only Reviewers",
                "read_only": True,
                "profile": "agents/code-reviewer.md",
                "stages": ["CODE-REVIEW"],
                "required_sections": ["PROJECT_NAME"],
            },
            {
                "id": "art-reviewer",
                "name": "Art Reviewer",
                "category": "review",
                "ui_group": "Cold Read-Only Reviewers",
                "read_only": True,
                "profile": "agents/art-reviewer.md",
                "stages": ["ART-REVIEW"],
                "required_sections": ["PROJECT_NAME"],
            },
        ],
    }
    (agents_repo / "registry.json").write_text(json.dumps(registry), encoding="utf-8")
    for role_id in ("planner", "implementer", "technical-artist", "code-reviewer", "art-reviewer"):
        (agents_repo / "agents" / f"{role_id}.md").write_text(
            f"---\nid: {role_id}\n---\n# Base {role_id} Profile for {{{{PROJECT_NAME}}}}\n\n"
            f"Toolchain: {{{{ENGINE_AND_TOOLCHAIN}}}}\n",
            encoding="utf-8",
        )
    return agents_repo


def _make_fake_project(base: Path, name: str = "DemoProject") -> Path:
    proj = base / "repo"
    proj.mkdir(parents=True, exist_ok=True)
    profile = {
        "schemaVersion": 2,
        "project": {"name": name, "id": "demo-project"},
        "sections": {
            "ENGINE_AND_TOOLCHAIN": "Python 3.12 + pytest",
            "VERIFICATION_COMMANDS": "pytest -q",
        },
    }
    (proj / "project-profile.json").write_text(json.dumps(profile), encoding="utf-8")
    return proj


class TestAgentRuntimeAndDynamicProfiles(unittest.TestCase):
    def test_provider_routing_and_command_builders(self) -> None:
        rt_agy, cmd_agy = agent_runtime.build_headless_command(
            provider="antigravity",
            model="gemini-4-neon",
            thinking="high",
            read_only=True,
            output_format="stream-json",
        )
        self.assertEqual(rt_agy, "agy")
        self.assertEqual(cmd_agy[0], "agy")
        self.assertIn("--mode", cmd_agy)
        self.assertEqual(cmd_agy[cmd_agy.index("--mode") + 1], "plan")
        self.assertEqual(cmd_agy[cmd_agy.index("--effort") + 1], "high")
        self.assertNotIn("pi-profile", cmd_agy)

        rt_codex, cmd_codex = agent_runtime.build_headless_command(
            provider="openai-codex",
            model="gpt-6.3-astra",
            thinking="persistent",
            read_only=False,
            cwd=Path("/tmp/work"),
            output_format="stream-json",
        )
        self.assertEqual(rt_codex, "codex")
        self.assertEqual(cmd_codex[:2], ["codex", "exec"])
        self.assertIn("--json", cmd_codex)
        self.assertEqual(cmd_codex[cmd_codex.index("-s") + 1], "danger-full-access")
        self.assertEqual(cmd_codex[-1], "-")
        self.assertIn("model_reasoning_effort=xhigh", cmd_codex)

        _, cmd_codex_ro = agent_runtime.build_headless_command(
            provider="openai-codex",
            model="gpt-5.4",
            thinking="medium",
            read_only=True,
            output_format="stream-json",
        )
        self.assertEqual(cmd_codex_ro[cmd_codex_ro.index("-s") + 1], "read-only")

    def test_dynamic_profile_hydration_for_both_pipelines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agents_repo = _make_fake_agents_repo(root)
            proj = _make_fake_project(root, name="WindsDemo")

            # Even if a legacy .pi/profiles file exists, it must NOT be used
            legacy_dir = proj / ".pi" / "profiles"
            legacy_dir.mkdir(parents=True, exist_ok=True)
            (legacy_dir / "implementer.json").write_text(
                json.dumps({"instructions": "LEGACY PI PROFILE SHOULD NEVER BE USED"}),
                encoding="utf-8",
            )

            with mock.patch.dict("os.environ", {"WORKFLOW_AGENTS_DIR": str(agents_repo)}):
                # Standard pipeline: dispatch prompt + command
                ctx = dispatch.LaunchContext(
                    repo_root=proj,
                    ticket_id="ARCH-001",
                    run_id="ARCH-001-20260101-000000-aa",
                    version="v0.1.0",
                    role=common.ROLE_ROUTES["implementer"],
                    mode="ticket",
                    base_sha="deadbeef",
                    branch="v0.1.0-impl-ARCH-001",
                    worktree=proj,
                    profile_name="HEADLESS_FAST",
                    hardware_flag="DEFERRED",
                    owns=["src/"],
                    shared_edits=[],
                    lfs_mode="selective",
                    brief_path=None,
                    log_path=proj / "run.log",
                    verify_cmd="pytest",
                    gate_cmd="pytest",
                    runtime="auto",
                    provider="antigravity",
                    model="gemini-4-hydrogen",
                    thinking="high",
                    mirror_dir="",
                    attempt=1,
                    release_tier="Tier 2: Production",
                    tech_spec_rel="docs/specs/v0.1.0-technical-spec.md",
                    prod_spec_rel="",
                    extra_instructions="",
                )
                prompt = dispatch.build_child_prompt(ctx)
                self.assertIn("Base implementer Profile for WindsDemo", prompt)
                self.assertIn("Python 3.12 + pytest", prompt)
                self.assertNotIn("LEGACY PI PROFILE SHOULD NEVER BE USED", prompt)

                cmd = dispatch.build_dispatch_command(ctx, proj / "prompt.txt")
                self.assertEqual(cmd[0], "agy")
                self.assertIn("__PROMPT_STDIN__", cmd)
                self.assertNotIn("pi-profile", cmd)

                # Persistence pipeline: reviewer, remediation, and release prompts all dynamically hydrated
                rev_prompt = persistence_pipeline._build_reviewer_prompt(
                    persistence_pipeline.CODE_REVIEW_STAGE_ID,
                    proj,
                    "main",
                    "PR #1",
                    git_ctx="diff --git a/x.py b/x.py",
                )
                self.assertIn("Base code-reviewer Profile for WindsDemo", rev_prompt)
                self.assertIn("Python 3.12 + pytest", rev_prompt)

                rem_prompt = persistence_pipeline.build_remediation_prompt(
                    source_stage=persistence_pipeline.CODE_REVIEW_STAGE_ID,
                    findings_text="Fix null check",
                    project_dir=proj,
                )
                self.assertIn("Base implementer Profile for WindsDemo", rem_prompt)

                art_rem_prompt = persistence_pipeline.build_remediation_prompt(
                    source_stage=persistence_pipeline.ART_REVIEWER_STAGE_ID,
                    findings_text="Fix material rough map",
                    project_dir=proj,
                )
                self.assertIn("Base technical-artist Profile for WindsDemo", art_rem_prompt)

                rel_prompt = persistence_pipeline._build_release_prompt(
                    proj,
                    release_tag="v0.1.1",
                    branch_name="feat/test",
                    default_branch="main",
                    pr_url="https://github.com/example/repo/pull/1",
                )
                self.assertIn("Base implementer Profile for WindsDemo", rel_prompt)

    def test_native_jsonl_extraction_for_agy_and_codex(self) -> None:
        agy_stream = "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "model": "gemini-4-neon",
                            "content": [{"type": "text", "text": "Inspecting diff..."}],
                            "usage": {"input_tokens": 1200, "output_tokens": 80, "cache_read_input_tokens": 300},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "result",
                        "result": "All good.\nVERDICT: PASS",
                        "total_cost_usd": 0.0125,
                    }
                ),
            ]
        )
        self.assertEqual(persistence_pipeline.extract_pi_assistant_text(agy_stream), "All good.\nVERDICT: PASS")

        codex_stream = "\n".join(
            [
                json.dumps({"type": "turn.started"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Checked.\nVERDICT: PASS"}}),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 900, "cached_input_tokens": 100, "output_tokens": 45}}),
            ]
        )
        self.assertEqual(persistence_pipeline.extract_pi_assistant_text(codex_stream), "Checked.\nVERDICT: PASS")

        with tempfile.TemporaryDirectory() as td:
            agy_log = Path(td) / "agy.log"
            agy_log.write_text(agy_stream + "\n", encoding="utf-8")
            u_agy = persistence_pipeline._extract_usage_from_pi_log(agy_log)
            self.assertEqual(u_agy["input"], 1200)
            self.assertEqual(u_agy["output"], 80)
            self.assertEqual(u_agy["cache_read"], 300)
            self.assertAlmostEqual(u_agy["cost_usd"], 0.0125, places=6)

            codex_log = Path(td) / "codex.log"
            codex_log.write_text(codex_stream + "\n", encoding="utf-8")
            u_codex = persistence_pipeline._extract_usage_from_pi_log(codex_log)
            self.assertEqual(u_codex["input"], 900)
            self.assertEqual(u_codex["output"], 45)
            self.assertEqual(u_codex["turns"], 1)

    def test_agy_headless_flag_order_and_stream_json_stdin_regression(self) -> None:
        """Regression for REM-4 exit code 2: `-p` must never precede `--output-format`."""
        # Stdin mode (prompt_arg=None): uses --input-format stream-json + --output-format stream-json, no bare -p
        rt_stdin, cmd_stdin = agent_runtime.build_headless_command(
            provider="antigravity",
            model="gemini-4-neon",
            thinking="medium",
            read_only=False,
            output_format="text",
        )
        self.assertEqual(rt_stdin, "agy")
        self.assertNotIn("-p", cmd_stdin)
        self.assertEqual(cmd_stdin[cmd_stdin.index("--input-format") + 1], "stream-json")
        self.assertEqual(cmd_stdin[cmd_stdin.index("--output-format") + 1], "stream-json")

        # Explicit prompt_arg mode: attaches prompt via -p=<prompt> after all flags
        rt_arg, cmd_arg = agent_runtime.build_headless_command(
            provider="antigravity",
            model="gemini-4-neon",
            thinking="high",
            read_only=True,
            output_format="json",
            prompt_arg="--check this prompt",
        )
        self.assertEqual(rt_arg, "agy")
        self.assertNotIn("-p", cmd_arg)
        self.assertNotIn("--input-format", cmd_arg)
        self.assertEqual(cmd_arg[cmd_arg.index("--output-format") + 1], "json")
        self.assertEqual(cmd_arg[-1], "-p=--check this prompt")

        # Stdin prompt encoding
        encoded = agent_runtime.format_stdin_prompt("agy", "Fix REM-4\nline 2")
        self.assertTrue(encoded.endswith("\n"))
        obj = json.loads(encoded)
        self.assertEqual(obj, {"event": "user", "message": {"content": "Fix REM-4\nline 2"}})
        self.assertEqual(agent_runtime.format_stdin_prompt("codex", "raw text"), "raw text")

        # Persistence pipeline stdin helper writes .stdin.jsonl for agy and keeps .prompt.md for codex
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "remediation-prompt.md"
            p.write_text("Fix art issue", encoding="utf-8")
            agy_stdin = persistence_pipeline._stdin_prompt_file("agy", p, "Fix art issue")
            self.assertEqual(agy_stdin.name, "remediation-prompt.stdin.jsonl")
            self.assertEqual(
                json.loads(agy_stdin.read_text(encoding="utf-8")),
                {"event": "user", "message": {"content": "Fix art issue"}},
            )
            self.assertEqual(persistence_pipeline._stdin_prompt_file("codex", p, "Fix art issue"), p)

            # Native agy stream-json {"event":"result","result":{"response":...,"usage":...}} parsing
            native_agy = "\n".join(
                [
                    json.dumps({"event": "init", "conversation_id": "conv-1"}),
                    json.dumps(
                        {
                            "event": "result",
                            "result": {
                                "conversation_id": "conv-1",
                                "status": "SUCCESS",
                                "response": "Fixed.\nVERDICT: PASS\n",
                                "num_turns": 2,
                                "usage": {
                                    "input_tokens": 5000,
                                    "output_tokens": 250,
                                    "thinking_tokens": 120,
                                    "cache_read_tokens": 4000,
                                    "total_tokens": 5250,
                                },
                            },
                        }
                    ),
                ]
            )
            extracted, saw = agent_runtime.extract_assistant_text_from_jsonl(native_agy)
            self.assertTrue(saw)
            self.assertEqual(extracted, "Fixed.\nVERDICT: PASS")
            self.assertEqual(persistence_pipeline.extract_pi_assistant_text(native_agy), "Fixed.\nVERDICT: PASS")

            native_log = Path(td) / "native-agy.log"
            native_log.write_text(native_agy + "\n", encoding="utf-8")
            u = persistence_pipeline._extract_usage_from_pi_log(native_log)
            self.assertEqual(u["input"], 5000)
            self.assertEqual(u["output"], 250)
            self.assertEqual(u["cache_read"], 4000)
            self.assertEqual(u["reasoning"], 120)
            self.assertEqual(u["total_tokens"], 5250)
            self.assertEqual(u["turns"], 2)


if __name__ == "__main__":
    unittest.main()
