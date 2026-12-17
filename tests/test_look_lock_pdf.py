#!/usr/bin/env python3
"""Unit tests for tools/art/build_look_lock_pdf.py and tools/art/run_look_lock.py."""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
ART_DIR = REPO_ROOT / "tools" / "art"
if str(ART_DIR) not in sys.path:
    sys.path.insert(0, str(ART_DIR))

import build_look_lock_pdf as look_pdf  # noqa: E402
import run_look_lock as look_run  # noqa: E402

# Minimal valid 1x1 PNG
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class TestLookLockTools(unittest.TestCase):
    def test_render_html_embeds_base64_images_and_recommendations(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            img = root / "docs" / "references" / "v0.3.0" / "ART-001-A.png"
            img.parent.mkdir(parents=True)
            img.write_bytes(TINY_PNG)

            manifest = {
                "version": "v0.3.0",
                "title": "v0.3.0 Look Lock",
                "release_tier": "Tier 2: Production",
                "summary": "Core courtyard visual lock",
                "items": [
                    {
                        "art_id": "ART-001",
                        "name": "Courtyard Lantern",
                        "feature_id": "F-01",
                        "disposition": "New",
                        "variants": "3",
                        "recommendation": "A",
                        "options": [
                            {
                                "label": "A",
                                "title": "Aged Bronze",
                                "image": "docs/references/v0.3.0/ART-001-A.png",
                                "summary": "Warm patina.",
                                "palette": "Bronze & paper",
                                "tradeoffs": "High silhouette contrast",
                            }
                        ],
                    }
                ],
                "proposed_defaults": [
                    {"id": "D1", "item": "Hover border", "proposed_default": "Gold rim", "alternative": "Jade rim"}
                ],
            }
            html_out = look_pdf.render_look_lock_html(manifest, base_dirs=[root])
            self.assertIn("data:image/png;base64,", html_out)
            self.assertIn("RECOMMENDED", html_out)
            self.assertIn("Courtyard Lantern", html_out)
            self.assertIn("Proposed Defaults", html_out)
            self.assertIn(
                '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src data:; style-src \'unsafe-inline\';" />',
                html_out,
            )

    def test_resolve_image_blocks_traversal_and_non_image_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            outer = Path(td)
            repo = outer / "repo"
            ref_dir = repo / "docs" / "references" / "v0.3.0"
            ref_dir.mkdir(parents=True)

            valid_png = ref_dir / "valid.png"
            valid_png.write_bytes(TINY_PNG)
            outside_png = outer / "outside.png"
            outside_png.write_bytes(TINY_PNG)
            dot_env = repo / ".env"
            dot_env.write_text("SECRET=1\n", encoding="utf-8")
            fake_svg = ref_dir / "evil.svg"
            fake_svg.write_text("<svg onload='alert(1)'/>", encoding="utf-8")
            fake_txt = ref_dir / "notes.txt"
            fake_txt.write_text("hello", encoding="utf-8")

            self.assertEqual(
                look_pdf._resolve_image("docs/references/v0.3.0/valid.png", [repo]),
                valid_png.resolve(),
            )
            self.assertIsNone(look_pdf._resolve_image("../outside.png", [repo]))
            self.assertIsNone(look_pdf._resolve_image("docs/references/../../../outside.png", [repo]))
            self.assertIsNone(look_pdf._resolve_image(str(outside_png.resolve()), [repo]))
            self.assertIsNone(look_pdf._resolve_image(".env", [repo]))
            self.assertIsNone(look_pdf._resolve_image("docs/references/v0.3.0/evil.svg", [repo]))
            self.assertIsNone(look_pdf._resolve_image("docs/references/v0.3.0/notes.txt", [repo]))

    def test_cli_html_only_and_real_pdf_if_browser_present(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest_path = root / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "version": "v0.3.0",
                        "title": "v0.3.0 Test Deck",
                        "items": [
                            {
                                "art_id": "ART-001",
                                "name": "Bamboo Gate",
                                "recommendation": "B",
                                "options": [{"label": "B", "title": "Weathered Bamboo", "summary": "Natural grain."}],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            html_path = root / "out.html"
            rc = look_pdf.main(["--manifest", str(manifest_path), "--repo-root", str(root), "--html-only", str(html_path)])
            self.assertEqual(rc, 0)
            self.assertTrue(html_path.is_file())
            html_text = html_path.read_text(encoding="utf-8")
            self.assertIn("Bamboo Gate", html_text)
            self.assertIn("Content-Security-Policy", html_text)
            self.assertIn("default-src 'none'", html_text)

            if os.environ.get("LOOK_LOCK_BROWSER_E2E", "1") == "1" and look_pdf.find_headless_browser() is not None:
                pdf_path = root / "v0.3.0-look-lock.pdf"
                rc2 = look_pdf.main(["--manifest", str(manifest_path), "--repo-root", str(root), "--output", str(pdf_path)])
                self.assertEqual(rc2, 0)
                self.assertTrue(pdf_path.is_file())
                self.assertTrue(pdf_path.read_bytes().startswith(b"%PDF-"))

    def test_run_look_lock_defaults_and_dry_run(self) -> None:
        self.assertEqual(look_run.DEFAULT_PROVIDER, "openai-codex")
        self.assertEqual(look_run.DEFAULT_MODEL, "gpt-6.3-astra")
        self.assertEqual(look_run.DEFAULT_THINKING, "medium")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec = root / "docs" / "specs" / "v0.3.0.md"
            spec.parent.mkdir(parents=True)
            spec.write_text("# v0.3.0\n**Status:** Draft 1\n", encoding="utf-8")
            rc = look_run.main(["--repo-root", str(root), "--version", "v0.3.0", "--spec", str(spec), "--dry-run"])
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
