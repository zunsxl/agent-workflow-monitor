#!/usr/bin/env python3
"""Unit tests for orchestrator/agent_registry.py and cross-repo consumption of zunsxl/agents + project-profile.json."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

MONITOR_ROOT = Path(__file__).resolve().parent.parent
ORCH_DIR = MONITOR_ROOT / "orchestrator"
for p in (str(MONITOR_ROOT), str(ORCH_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import agent_registry  # noqa: E402
import server  # noqa: E402


class TestAgentRegistryAndHydration(unittest.TestCase):
    def _create_fake_agents_repo(self, root: Path) -> Path:
        agents_repo = root / "agents"
        (agents_repo / "agents").mkdir(parents=True)
        (agents_repo / "registry.json").write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "fillerKeys": ["PROJECT_NAME", "ENGINE_AND_TOOLCHAIN", "CODEBASE_LAYOUT"],
                    "roles": [
                        {
                            "id": "implementer",
                            "name": "Implementer",
                            "category": "execution",
                            "read_only": False,
                            "profile": "agents/implementer.md",
                            "description": "Implements tickets.",
                            "stages": [],
                        },
                        {
                            "id": "art-reviewer",
                            "name": "Art Reviewer",
                            "category": "review",
                            "read_only": True,
                            "profile": "agents/art-reviewer.md",
                            "description": "Reviews art.",
                            "stages": ["REVIEW-ART"],
                        },
                    ],
                    "role_aliases": [
                        {
                            "id": "pm-cold-review",
                            "base_role": "implementer",
                            "name": "Cold Reviewer",
                            "read_only": True,
                        }
                    ],
                    "stages": {
                        "primary": ["PRODUCT-MANAGER", "SOFTWARE-ARCHITECT", "ORCHESTRATOR", "RELEASE-LOCK"],
                        "post_execution": ["RELEASE-LOCK"],
                        "nested_cold_reviews": [],
                        "remediation_pass_stages": [],
                    },
                }
            ),
            encoding="utf-8",
        )
        (agents_repo / "agents" / "implementer.md").write_text(
            "---\nid: implementer\nname: Implementer\nread_only: false\n---\n\n"
            "# Role: Implementer for {{PROJECT_NAME}}\n\n"
            "## Engine\n{{ENGINE_AND_TOOLCHAIN}}\n\n"
            "## Layout\n{{CODEBASE_LAYOUT}}\n",
            encoding="utf-8",
        )
        (agents_repo / "agents" / "art-reviewer.md").write_text(
            "---\nid: art-reviewer\nname: Art Reviewer\nread_only: true\n---\n\n"
            "# Role: Art Reviewer for {{PROJECT_NAME}}\n",
            encoding="utf-8",
        )
        return agents_repo

    def _create_fake_project_repo(self, root: Path, name: str = "Starlight Engine") -> Path:
        proj = root / "starlight"
        proj.mkdir(parents=True)
        subprocess.run(["git", "-C", str(proj), "init", "-q"], check=True)
        (proj / "project-profile.json").write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "project": {
                        "name": name,
                        "slug": "starlight",
                        "short_prefix": "star",
                        "engine": "Godot 4.4",
                        "primary_languages": ["Rust", "GDScript"],
                    },
                    "paths": {
                        "orchestrator_logs": ".orchestrator",
                        "media_roots": ["docs/references", "custom_previews"],
                    },
                    "build": {
                        "mirror_dir_env_key": "STAR_MIRROR_DIR",
                        "mirror_enable_env_key": "STAR_USE_MIRROR",
                        "quality_gates_script": "quality-gates/run_gates.py",
                    },
                    "agents": {
                        "enabled_roles": ["implementer"],
                        "art_pipeline_enabled": False,
                    },
                    "sections": {
                        "ENGINE_AND_TOOLCHAIN": "Godot 4.4 + Rust gdext",
                    },
                }
            ),
            encoding="utf-8",
        )
        return proj

    def test_load_registry_and_hydrate_project_profile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agents_repo = self._create_fake_agents_repo(root)
            proj = self._create_fake_project_repo(root)

            reg = agent_registry.load_agents_registry(agents_dir=agents_repo)
            self.assertEqual(Path(reg["agents_dir"]), agents_repo.resolve())
            self.assertIn("implementer", reg["role_map"])
            self.assertTrue(reg["role_map"]["art-reviewer"]["read_only"])
            self.assertTrue(reg["role_map"]["pm-cold-review"]["is_alias"])

            rendered = agent_registry.render_role_profile("implementer", proj, agents_dir=agents_repo)
            self.assertIn("# Role: Implementer for Starlight Engine", rendered["rendered"])
            self.assertIn("Godot 4.4 + Rust gdext", rendered["rendered"])
            self.assertIn("CODEBASE_LAYOUT", rendered["missing_keys"])
            self.assertNotIn("{{PROJECT_NAME}}", rendered["rendered"])
            self.assertNotIn("{{ENGINE_AND_TOOLCHAIN}}", rendered["rendered"])

            out_file = agent_registry.write_rendered_role_profile(
                "implementer", proj, proj / ".orchestrator" / "rendered-agents", agents_dir=agents_repo
            )
            self.assertIsNotNone(out_file)
            assert out_file is not None
            self.assertTrue(out_file.is_file())
            self.assertIn("Starlight Engine", out_file.read_text(encoding="utf-8"))

    def test_server_discovers_project_profile_and_uses_bundled_orchestrator(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agents_repo = self._create_fake_agents_repo(root)
            proj = self._create_fake_project_repo(root)

            # Repo without .workflow-monitor is NOT discovered; adding .workflow-monitor opts it in
            self.assertFalse(server.looks_like_monitored_project(proj))
            (proj / ".workflow-monitor").write_text('{"enabled": true}\n', encoding="utf-8")
            self.assertTrue(server.looks_like_monitored_project(proj))
            self.assertEqual(
                server._resolve_pipeline_script(proj),
                server.BUNDLED_ORCHESTRATOR_DIR / "pipeline.py",
            )

            with mock.patch.object(server, "_ACTIVE_AGENTS_DIR", agents_repo):
                cfg = server.inspect_pipeline_config(proj, [])
                self.assertTrue(cfg["orchestrator_toolkit"])
                self.assertTrue(cfg["has_pipeline_runner"])
                self.assertTrue(cfg["project_profile_loaded"])
                self.assertEqual(cfg["project_engine"], "Godot 4.4")
                self.assertFalse(cfg["has_art_review"])
                self.assertFalse(cfg["has_art_auditor"])

    def test_real_sibling_agents_and_murim_profile_hydrate_zero_missing(self) -> None:
        """If sibling zunsxl/agents and the-winds-of-murim exist locally, verify all 12 roles hydrate cleanly."""
        sibling_agents = MONITOR_ROOT.parent / "agents"
        sibling_twom = MONITOR_ROOT.parent / "the-winds-of-murim"
        if not ((sibling_agents / "registry.json").is_file() and (sibling_twom / "project-profile.json").is_file()):
            self.skipTest("Sibling zunsxl/agents or the-winds-of-murim checkout not present")
        reg = agent_registry.load_agents_registry(agents_dir=sibling_agents)
        self.assertEqual(len(reg["roles"]), 5)
        self.assertEqual(
            {r["id"] for r in reg["roles"]},
            {"planner", "implementer", "technical-artist", "code-reviewer", "art-reviewer"},
        )
        for role in reg["roles"]:
            res = agent_registry.render_role_profile(role["id"], sibling_twom, agents_dir=sibling_agents, strict=True)
            self.assertTrue(res["rendered"].strip(), f"Empty render for {role['id']}")
            self.assertEqual(res["missing_keys"], [], f"Missing keys for {role['id']}: {res['missing_keys']}")
            self.assertIn("The Winds of Murim", res["rendered"])


if __name__ == "__main__":
    unittest.main()
