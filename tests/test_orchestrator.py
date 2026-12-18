#!/usr/bin/env python3
"""Unit tests for tools/orchestrator/{common,watchdog,build_ticket_brief,dispatch,audit}.py."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
ORCH_DIR = REPO_ROOT / "orchestrator"
if str(ORCH_DIR) not in sys.path:
    sys.path.insert(0, str(ORCH_DIR))

import audit as orch_audit  # noqa: E402
import build_ticket_brief as btb  # noqa: E402
import common as orch_common  # noqa: E402
import dispatch as orch_dispatch  # noqa: E402
import pipeline as orch_pipeline  # noqa: E402
import watchdog as orch_wd  # noqa: E402


class TestCommonBoundaries(unittest.TestCase):
    def test_boundary_matching_and_braces(self) -> None:
        patterns = ["VERSION", "Source/MurimGame/{Public,Private}/Core/", "Content/Data/*.json"]
        self.assertTrue(orch_common.matches_boundary("VERSION", patterns))
        self.assertTrue(orch_common.matches_boundary("Source/MurimGame/Public/Core/Clock.h", patterns))
        self.assertTrue(orch_common.matches_boundary("Source/MurimGame/Private/Core/Clock.cpp", patterns))
        self.assertTrue(orch_common.matches_boundary("Content/Data/WeatherConfig.json", patterns))
        self.assertFalse(orch_common.matches_boundary("Content/Data/WeatherConfig.csv", patterns))
        self.assertFalse(orch_common.matches_boundary("Source/MurimGame/Private/UI/Hud.cpp", patterns))

    def test_overlap_detection(self) -> None:
        self.assertTrue(orch_common.find_boundary_overlaps(["Source/MurimGame/"], ["Source/MurimGame/Private/UI/"]))
        self.assertTrue(orch_common.find_boundary_overlaps(["Content/Data/*.json"], ["Content/Data/WeatherConfig.json"]))
        self.assertFalse(orch_common.find_boundary_overlaps(["Content/Data/*.json"], ["Content/Data/*.csv"]))
        self.assertFalse(orch_common.find_boundary_overlaps(["Source/MurimCore/"], ["Staging/Terrain/"]))
        # Disjoint filename-prefix globs and sibling directories must not false-overlap.
        self.assertFalse(orch_common.find_boundary_overlaps(["Staging/City/Catalog*"], ["Staging/City/Rooms/"]))
        self.assertFalse(orch_common.find_boundary_overlaps(["Content/Data/SJ_Buildings*.json"], ["Content/Data/SJ_Water*.json"]))
        self.assertFalse(orch_common.find_boundary_overlaps(["Staging/Meshes/*_D.png"], ["Staging/Meshes/*_H.png"]))
        self.assertFalse(orch_common.find_boundary_overlaps(["Staging/City/Cat"], ["Staging/City/Catalog*"]))
        # True overlapping globs remain conservatively detected.
        self.assertTrue(orch_common.find_boundary_overlaps(["Staging/City/Catalog*"], ["Staging/City/"]))
        self.assertTrue(orch_common.find_boundary_overlaps(["Staging/City/Catalog*"], ["Staging/City/Catalog/sub.json"]))
        self.assertTrue(orch_common.find_boundary_overlaps(["Staging/Meshes/*_D.png"], ["Staging/Meshes/Sub/"]))

    def test_role_route_defaults_and_registry_alignment(self) -> None:
        import agent_registry

        reg = agent_registry.load_agents_registry()
        self.assertEqual(
            set(reg["role_map"].keys()),
            {"planner", "implementer", "technical-artist", "code-reviewer", "art-reviewer"},
        )
        ta = orch_common.ROLE_ROUTES["technical-artist"]
        self.assertEqual((ta.pi_provider, ta.pi_model, ta.pi_thinking), ("openai-codex", "gpt-6.3-astra", "high"))
        impl = orch_common.ROLE_ROUTES["implementer"]
        self.assertEqual((impl.pi_provider, impl.pi_model, impl.pi_thinking), ("antigravity", "gemini-4-hydrogen", "high"))
        self.assertTrue(orch_common.ROLE_ROUTES["code-reviewer"].read_only)
        self.assertTrue(orch_common.ROLE_ROUTES["art-reviewer"].read_only)


def _make_sample_spec_repo(root: Path) -> tuple[Path, Path]:
    """Create a self-contained synthetic spec repository for standalone orchestrator unit tests."""
    (root / "docs" / "specs").mkdir(parents=True, exist_ok=True)
    filler_lines = "\n".join(f"- **DEC-{i:03d}:** Unrelated historical decision {i} with long archived context." for i in range(1, 300))
    (root / "docs" / "decisions.md").write_text(
        "# Decisions\n\n"
        "## Standing rules\n"
        "- **PROC-001:** Role separation.\n"
        "- **PROC-004:** Cold independent art review.\n"
        "- **DEC-083:** Deterministic staging invariants.\n\n"
        "## Historical decisions\n"
        f"{filler_lines}\n",
        encoding="utf-8",
    )
    art001_filler = "\n".join(f"Detailed terrain pipeline line {i} unrelated to ARCH-002." for i in range(150))
    tech_spec = root / "docs" / "specs" / "v0.1.6-technical-spec.md"
    tech_spec.write_text(
        "# Technical Spec v0.1.6\n\n"
        "- **Product spec:** [v0.1.6](v0.1.6.md)\n"
        "- **Release Tier:** Tier 2: Production\n\n"
        "## Overview\n\nCore architecture overview.\n\n"
        "## Art Delivery Contracts\n\n"
        f"### ART-001 — Terrain Base\nBase terrain contract.\n{art001_filler}\n\n"
        "### ART-015 — Courtyard Props\nProps contract per DEC-083.\n\n"
        "## Implementation Tickets\n\n"
        "| ID | Title | Owner | Scope and contract | Depends on | ACs | Checks |\n"
        "|---|---|---|---|---|---|---|\n"
        "| ARCH-001 | Core rules | Implementer | ART-001–ART-005. **Owns:** `Source/Core/`. **Shared edits:** None. | None | F-01 | T-CORE-14 |\n"
        "| ARCH-002 | Courtyard props | Technical Artist | ART-015 per DEC-083. **Owns:** `tools/dcc/props.py`, `Staging/Props/`. **Shared edits:** None. | None | F-02 | LINT-ART-01 |\n"
        "| ARCH-003 | Materials | Technical Artist | ART-002. **Owns:** `tools/ue_import/materials.py`. **Shared edits:** None. | None | F-02 | LINT-ART-02 |\n"
        "| ARCH-004 | Level assembly | Technical Artist | Assemble level. **Owns:** `Content/Maps/Main.umap`. **Shared edits:** None. | ARCH-002, ARCH-003 | F-03 | T-ENG-01 |\n"
        "| ARCH-005 | UI HUD | Implementer | HUD. **Owns:** `Source/UI/`. **Shared edits:** None. | ARCH-001 | F-04 | T-ENG-02 |\n"
        "| ARCH-006 | Playtest scripts | Implementer | **Owns:** `tests/playtest/scripts/PT-01.json`–`tests/playtest/scripts/PT-22.json`, `tests/playtest/run_playtests.py`. **Shared edits:** None. | ARCH-004 | F-05 | PT-01..PT-22 |\n"
        "| ARCH-007 | Release polish | Designer | **Owns:** `ArtSource/Icons/`. **Shared edits:** None. | ARCH-005 | F-06 | LINT-ART-03 |\n\n"
        "### Execution Plan\n\n"
        "| Group | Tickets | Parallel | Notes |\n"
        "|---|---|---|---|\n"
        "| 1 | ARCH-001, ARCH-002, ARCH-003 | Yes | Headless parallel |\n"
        "| 2 | ARCH-004, ARCH-005 | Yes | Assembly and UI |\n"
        "| 3 | ARCH-006, ARCH-007 | Yes | Playtests and icons |\n\n"
        "## Test Plan\n\n"
        "| ID | Release check | Kind | Scenario | Pass | Evidence |\n"
        "|---|---|---|---|---|---|\n"
        "| PT-15 | RC-1 | Measure | Budget canary | p95 <= 16.6ms | metrics.json |\n"
        "| LINT-ART-01 | AQ-1 | Assert | Props lint | exit 0 | lint.log |\n",
        encoding="utf-8",
    )
    prod_spec = root / "docs" / "specs" / "v0.1.6.md"
    prod_spec.write_text(
        "# Product Spec v0.1.6\n\n- **Release Tier:** Tier 2: Production\n\n## Art requirements\n\n"
        "| ID | Feature | Variants | Disposition | Direction |\n"
        "|---|---|---|---|---|\n"
        "| ART-015 | F-02 | 3 | New | Locked |\n",
        encoding="utf-8",
    )
    return tech_spec, prod_spec


class TestTicketBriefSlicer(unittest.TestCase):
    def test_parse_v016_spec_dag_and_ranges(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            spec, _ = _make_sample_spec_repo(Path(td))
            tickets = {t.ticket_id: t for t in btb.parse_technical_spec_tickets(spec)}
            self.assertEqual(len(tickets), 7)
            self.assertEqual(tickets["ARCH-004"].depends_on, ["ARCH-002", "ARCH-003"])
            self.assertEqual(len(tickets["ARCH-001"].art_ids), 5)
            self.assertIn("T-CORE-14", tickets["ARCH-001"].checks)
            self.assertIn("tests/playtest/scripts/PT-22.json", tickets["ARCH-006"].owns)
            self.assertEqual(len(tickets["ARCH-006"].owns), 23)

    def test_brief_size_reduction_and_content(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec, _ = _make_sample_spec_repo(root)
            brief = btb.build_ticket_brief_markdown(root, spec, "ARCH-002")
            raw_bytes = spec.stat().st_size + (root / "docs" / "decisions.md").stat().st_size
            self.assertLess(len(brief.encode("utf-8")), raw_bytes * 0.65)
            self.assertIn("ARCH-002", brief)
            self.assertIn("ART-015", brief)
            self.assertIn("DEC-083", brief)
            self.assertIn("LINT-ART-01", brief)
            self.assertNotIn("### ART-001 —", brief)

    def test_cold_art_review_brief_marks_independence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec, _ = _make_sample_spec_repo(root)
            brief = btb.build_review_brief_markdown(root, spec, "art-review")
            self.assertIn("COLD INDEPENDENCE", brief)
            self.assertIn("visual-review.md", brief)

    def test_t_tool_10_table_filter_adjacent_final_and_boundaries(self) -> None:
        """T-TOOL-10: consume table headers once, never buffer data as headers, preserve boundaries & exact IDs."""
        sample = (
            "### Sample Checks\n\n"
            "| ID | Desc |\n"
            "|---|---|\n"
            "| PT-01 | first |\n"
            "| PT-02 | adjacent second |\n"
            "| PT-03 | adjacent third |\n"
            "| PT-10 | non-matching prefix trap |\n"
            "| PT-29 | final row |\n\n"
            "Between tables prose.\n\n"
            "| ID | Other |\n"
            "|---|---|\n"
            "| AC-001 | mentions PT-01 |\n"
            "| AC-002 | final second table |\n"
        )
        filtered = btb._filter_table_lines_by_ids(sample, {"PT-01", "PT-02", "PT-03", "PT-29", "AC-002"})
        self.assertIn("| PT-01 | first |", filtered)
        self.assertIn("| PT-02 | adjacent second |", filtered)
        self.assertIn("| PT-03 | adjacent third |", filtered)
        self.assertIn("| PT-29 | final row |", filtered)
        self.assertNotIn("| PT-10 |", filtered)
        self.assertNotIn("| AC-001 |", filtered)
        self.assertIn("| AC-002 | final second table |", filtered)
        self.assertEqual(filtered.count("| ID | Desc |"), 1)
        self.assertEqual(filtered.count("| ID | Other |"), 1)

    def test_t_tool_10_v021_all_tickets_and_review_modes(self) -> None:
        """T-TOOL-10: compile all 12 v0.2.1 tickets and 3 review modes losslessly against raw source sections."""
        twom_root = REPO_ROOT.parent / "the-winds-of-murim"
        tech_spec = twom_root / "docs" / "specs" / "v0.2.1-technical-spec.md"
        prod_spec = twom_root / "docs" / "specs" / "v0.2.1.md"
        if not (tech_spec.is_file() and prod_spec.is_file()):
            self.skipTest("Optional sibling the-winds-of-murim v0.2.1 specs not present")
        tech_text = tech_spec.read_text(encoding="utf-8")
        prod_text = prod_spec.read_text(encoding="utf-8")

        _, tech_sections = btb.parse_markdown_sections(tech_text)
        _, prod_sections = btb.parse_markdown_sections(prod_text)

        # Extract canonical source sections directly from raw markdown (never slicer output as oracle).
        packaged_proto = next(s.body for s in tech_sections if s.title.strip() == "Packaged evidence protocol")
        route_proto = next(s.body for s in tech_sections if s.title.strip() == "Route, water and performance protocols")
        vmap_body = next(s.body for s in tech_sections if s.title.strip() == "Per-ticket verification map")
        art_part1 = next(s.body for s in tech_sections if "Part 1" in s.title and "ART-003" in s.title)
        art_part23 = next(s.body for s in tech_sections if "Parts 2 and 3" in s.title and "ART-003" in s.title)
        pt_table_body = next(s.body for s in tech_sections if s.title.strip() == "Automated playtests")

        vmap_lines = vmap_body.splitlines()
        vmap_legend = next(ln for ln in vmap_lines if ln.startswith("Use project Python,"))
        exact_engine_seq = next(ln for ln in vmap_lines if ln.startswith("**Exact engine sequence.**"))
        full_verif = next(ln for ln in vmap_lines if ln.startswith("**Full verification.**"))

        # Map source check ID -> exact raw line from tech spec Test Plan tables.
        source_check_rows: dict[str, str] = {}
        for sec in tech_sections:
            if sec.title.strip() in ("Headless and engine checks", "Tool and staging checks", "Automated playtests"):
                for ln in sec.body.splitlines():
                    if ln.strip().startswith("|") and not btb._MD_TABLE_SEP_RE.match(ln.strip()):
                        first = btb.split_md_row(ln)[0]
                        for cid in btb.expand_prefixed_ids(first, {"T-CORE", "T-TOOL", "T-ENG", "LINT-ART", "PT"}):
                            source_check_rows[cid] = ln

        # Map source product ID -> exact raw line from product spec tables.
        source_prod_rows: dict[str, str] = {}
        for sec in prod_sections:
            for ln in sec.body.splitlines():
                if ln.strip().startswith("|") and not btb._MD_TABLE_SEP_RE.match(ln.strip()):
                    first = btb.split_md_row(ln)[0]
                    for pid in btb.expand_prefixed_ids(first, {"F", "CE", "EC", "AC", "ART"}):
                        source_prod_rows[pid] = ln

        tickets = btb.parse_technical_spec_tickets(tech_spec)
        self.assertEqual(len(tickets), 12)

        for ticket in tickets:
            brief = btb.build_ticket_brief_markdown(twom_root, tech_spec, ticket.ticket_id, prod_spec, "v0.2.1")
            # Both Test Plan prose protocols verbatim.
            self.assertIn(packaged_proto, brief, f"{ticket.ticket_id} missing Packaged evidence protocol")
            self.assertIn(route_proto, brief, f"{ticket.ticket_id} missing Route/water/perf protocol")
            # Verification legend, own row, exact engine sequence and full verification.
            self.assertIn(vmap_legend, brief, f"{ticket.ticket_id} missing verification legend")
            self.assertIn(exact_engine_seq, brief, f"{ticket.ticket_id} missing exact engine sequence")
            self.assertIn(full_verif, brief, f"{ticket.ticket_id} missing full verification")
            own_vmap_row = next(
                ln for ln in vmap_lines
                if ln.strip().startswith("|") and ticket.ticket_id in btb.TICKET_ID_RE.findall(btb.split_md_row(ln)[0])
            )
            self.assertIn(own_vmap_row, brief, f"{ticket.ticket_id} missing own verification row")
            # Every assigned check row present verbatim.
            for cid in ticket.checks:
                self.assertIn(cid, source_check_rows, f"Source check {cid} not found in tech spec")
                self.assertIn(source_check_rows[cid], brief, f"{ticket.ticket_id} missing check row {cid}")
            # Every linked product F/CE/EC/AC/ART row present verbatim.
            for pid in sorted(set(ticket.acs) | set(ticket.art_ids)):
                self.assertIn(pid, source_prod_rows, f"Source product row {pid} not found in product spec")
                self.assertIn(source_prod_rows[pid], brief, f"{ticket.ticket_id} missing product row {pid}")

        # All 3 review modes.
        all_pt_rows = [
            ln for ln in pt_table_body.splitlines()
            if ln.strip().startswith("|") and btb.expand_prefixed_ids(btb.split_md_row(ln)[0], {"PT"})
        ]
        self.assertEqual(len(all_pt_rows), 29)

        for mode in ("code-review", "visual-review", "art-review"):
            brief = btb.build_review_brief_markdown(twom_root, tech_spec, mode, prod_spec, "v0.2.1")
            self.assertIn(art_part1, brief, f"{mode} missing full Art Delivery Contracts Part 1")
            self.assertIn(art_part23, brief, f"{mode} missing full Art Delivery Contracts Parts 2 and 3")
            self.assertIn(packaged_proto, brief, f"{mode} missing Packaged evidence protocol")
            self.assertIn(route_proto, brief, f"{mode} missing Route/water/perf protocol")
            if mode in ("visual-review", "art-review"):
                for pt_row in all_pt_rows:
                    self.assertIn(pt_row, brief, f"{mode} missing PT row: {pt_row[:40]}")
            if mode == "art-review":
                self.assertIn("COLD INDEPENDENCE", brief)
                self.assertNotIn("Overall Verdict:", brief)
                self.assertNotIn("District Verdict:", brief)


class TestDispatchDagAndWait(unittest.TestCase):
    def test_dag_unlocks_arch004_while_arch001_active(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            spec, _ = _make_sample_spec_repo(Path(td))
            tickets = btb.parse_technical_spec_tickets(spec)
            tmap = {t.ticket_id: t for t in tickets}
            plan = orch_dispatch.compute_dag_plan(
                tickets,
                merged_ids={"ARCH-002", "ARCH-003"},
                active_ids={"ARCH-001"},
                active_boundaries={"ARCH-001": tmap["ARCH-001"].owns},
                active_hw_busy=True,
            )
            self.assertEqual(plan["spec_same_group_overlaps"], [])
            ready_ids = [r["ticket_id"] for r in plan["ready"]]
            self.assertEqual(ready_ids, ["ARCH-004"])
            self.assertEqual(plan["next_wave"][0]["recommended_hardware_flag"], "DEFERRED")

    def test_lfs_mode_auto_selection(self) -> None:
        self.assertEqual(orch_dispatch.decide_lfs_mode("auto", "code-reviewer", "HEADLESS_FAST", ["Source/"]), "selective")
        self.assertEqual(orch_dispatch.decide_lfs_mode("auto", "art-reviewer", "READ_ONLY_REVIEW", []), "selective")
        self.assertEqual(orch_dispatch.decide_lfs_mode("auto", "implementer", "HEADLESS_FAST", ["Source/MurimCore/"]), "selective")
        self.assertEqual(
            orch_dispatch.decide_lfs_mode("auto", "implementer", "HEADLESS_FAST", ["Source/MurimCore/", "Content/Data/ShuangjinBounds.json"]),
            "selective",
        )
        self.assertEqual(orch_dispatch.decide_lfs_mode("auto", "implementer", "HEADLESS_FAST", ["Content/Environment/Shuangjin/"]), "full")
        self.assertEqual(orch_dispatch.decide_lfs_mode("auto", "technical-artist", "ENGINE_BUILD_IMPORT", ["Content/Core/"]), "full")

    def test_dag_incomparable_overlaps_detect_cross_group_conflicts(self) -> None:
        t1 = btb.TicketSpec(
            ticket_id="ARCH-001",
            title="Seed",
            owner="Implementer",
            role_key="implementer",
            scope_text="",
            depends_on=[],
            owns=["Content/Data/Shuangjin.json", "quality-gates/tests/test_gates.py"],
            group="1",
        )
        t2 = btb.TicketSpec(
            ticket_id="ARCH-002",
            title="Designer",
            owner="Designer",
            role_key="designer",
            scope_text="",
            depends_on=[],
            owns=["ArtSource/Concepts_2D/Shuangjin/"],
            shared_edits=["quality-gates/tests/test_gates.py"],
            group="2",
        )
        t3 = btb.TicketSpec(
            ticket_id="ARCH-003",
            title="Ordered consumer",
            owner="Implementer",
            role_key="implementer",
            scope_text="",
            depends_on=["ARCH-001"],
            owns=["Source/MurimGame/Automation/"],
            shared_edits=["quality-gates/tests/test_gates.py"],
            group="3",
        )
        plan = orch_dispatch.compute_dag_plan([t1, t2, t3], set(), set(), {})
        self.assertEqual(plan["spec_same_group_overlaps"], [])
        pairs = [tuple(item["tickets"]) for item in plan["spec_dag_incomparable_overlaps"]]
        # ARCH-001 & ARCH-002 (and ARCH-002 & ARCH-003) are cross-group & incomparable -> flagged;
        # ARCH-001 & ARCH-003 are ordered via depends_on -> NOT flagged.
        self.assertIn(("ARCH-001", "ARCH-002"), pairs)
        self.assertIn(("ARCH-002", "ARCH-003"), pairs)
        self.assertNotIn(("ARCH-001", "ARCH-003"), pairs)

    def test_wait_any_returns_on_first_exit_marker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            active = root / "Saved" / "Logs" / "orchestrator" / "active"
            active.mkdir(parents=True)
            orch_common.atomic_write_json(active / "ARCH-002.exit.json", {"run_id": "r2", "exit_code": 0})
            orch_common.atomic_write_json(active / "ARCH-001.json", {"ticket_id": "ARCH-001", "pid": 999999})
            with mock.patch.object(orch_dispatch, "pid_alive", return_value=True):
                with mock.patch("sys.stdout") as fake_out:
                    buf: list[str] = []
                    fake_out.write.side_effect = buf.append
                    rc = orch_dispatch.main(
                        ["wait", "--repo-root", str(root), "--tickets", "ARCH-001,ARCH-002", "--any", "--timeout", "2", "--poll-sec", "0.25"]
                    )
            self.assertEqual(rc, 0)
            parsed = json.loads("".join(buf))
            self.assertIn("ARCH-002", parsed["completed"])
            self.assertEqual(parsed["still_running"], ["ARCH-001"])


class TestWatchdogV51(unittest.TestCase):
    def test_harness_process_classification(self) -> None:
        self.assertTrue(orch_wd.is_agent_harness_proc("agy", "agy acp"))
        self.assertTrue(orch_wd.is_agent_harness_proc("pi", "pi -p"))
        self.assertTrue(orch_wd.is_agent_harness_proc("pi-profile", "pi-profile implementer -- -p"))
        self.assertTrue(orch_wd.is_agent_harness_proc("node", "node /usr/local/bin/pi-profile implementer -- -p"))
        self.assertTrue(orch_wd.is_agent_harness_proc("node", "node /opt/pi/dist/pi.js -p"))
        self.assertFalse(orch_wd.is_agent_harness_proc("python3", "python3 tools/art/lint_art.py"))
        self.assertFalse(orch_wd.is_agent_harness_proc("node", "node scripts/build_docs.js"))

    def test_quarantine_corrupt_meta_and_acp_patterns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wd = orch_wd.WatchdogDaemon(repo_root=root, interval_sec=5)
            wd.active_dir.mkdir(parents=True)
            (wd.active_dir / "BROKEN.json").write_text("{not valid json", encoding="utf-8")
            loaded = wd._load_active_tickets()
            self.assertEqual(loaded, [])
            self.assertTrue((wd.active_dir / "BROKEN.json.bad").is_file())

            log_file = root / "child.log"
            log_file.write_text("line1\nError: Official agy CLI not found\n", encoding="utf-8")
            alerts = wd._scan_log_tail("ARCH-001", log_file, {}, time.time())
            self.assertIn("ALERT_PATTERN:ACP_ENV_BLOCKER", alerts)

    def test_split_harness_excludes_pi_from_worker_cpu(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wd = orch_wd.WatchdogDaemon(repo_root=Path(td), interval_sec=5)
            tree = {
                100: {"pid": 100, "comm": "python3", "state": "S", "ppid": 1, "pgid": 100, "utime": 5, "stime": 1, "starttime": 1},
                101: {"pid": 101, "comm": "node", "state": "S", "ppid": 100, "pgid": 100, "utime": 50, "stime": 5, "starttime": 2},
                102: {"pid": 102, "comm": "agy", "state": "S", "ppid": 101, "pgid": 100, "utime": 40, "stime": 4, "starttime": 3},
                103: {"pid": 103, "comm": "clang", "state": "R", "ppid": 101, "pgid": 100, "utime": 90, "stime": 10, "starttime": 4},
            }
            cmdlines = {101: "node /usr/bin/pi -p", 102: "agy acp", 103: "clang -c foo.cpp"}
            with mock.patch.object(orch_wd, "read_proc_cmdline", side_effect=lambda p: cmdlines.get(p, "")):
                harness, workers = wd._split_harness_and_workers(100, tree)
            self.assertEqual(sorted(harness), [100, 101, 102])
            self.assertEqual(list(workers.keys()), [103])


class TestAuditAndMerge(unittest.TestCase):
    def _init_temp_repo(self, root: Path) -> str:
        subprocess.run(["git", "init", "-b", "v0.2.0-impl", str(root)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
        (root / ".gitignore").write_text("Saved/\n.env.local\n", encoding="utf-8")
        (root / "Source").mkdir()
        (root / "Source" / "ok.cpp").write_text("// init\n", encoding="utf-8")
        (root / "Other").mkdir()
        (root / "Other" / "nope.txt").write_text("init\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "."], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "-m", "init"], check=True, stdout=subprocess.DEVNULL)
        return subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()

    def test_audit_pass_fail_and_merge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "repo"
            repo.mkdir()
            base_sha = self._init_temp_repo(repo)
            wt = base / "twom-ARCH-001"
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "-b", "v0.2.0-impl-ARCH-001", str(wt), base_sha], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            (wt / "Source" / "ok.cpp").write_text("// updated\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt), "add", "Source/ok.cpp"], check=True)
            subprocess.run(["git", "-C", str(wt), "commit", "-m", "ARCH-001 edit"], check=True, stdout=subprocess.DEVNULL)

            log_file = repo / "Saved" / "Logs" / "orchestrator" / "v0.2.0" / "ARCH-001.log"
            orch_common.atomic_write_text(log_file, "## Completion Report\n- Verification Results: PASS\n")
            orch_common.atomic_write_json(
                repo / "Saved" / "Logs" / "orchestrator" / "active" / "ARCH-001.exit.json",
                {"run_id": "r1", "exit_code": 0, "log_file": str(log_file)},
            )

            pass_res = orch_audit.run_ticket_audit(
                orch_audit.AuditConfig(repo, wt, base_sha, "ARCH-001", "implementer", ["Source/"], [])
            )
            self.assertTrue(pass_res.passed, pass_res.failures)

            # Out-of-bounds edit fails audit
            (wt / "Other" / "nope.txt").write_text("bad\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt), "add", "Other/nope.txt"], check=True)
            subprocess.run(["git", "-C", str(wt), "commit", "-m", "bad edit"], check=True, stdout=subprocess.DEVNULL)
            fail_res = orch_audit.run_ticket_audit(
                orch_audit.AuditConfig(repo, wt, base_sha, "ARCH-001", "implementer", ["Source/"], [])
            )
            self.assertFalse(fail_res.passed)
            self.assertTrue(any("Out-of-bounds" in f for f in fail_res.failures))

            # Reset bad commit and test clean merge + prune
            subprocess.run(["git", "-C", str(wt), "reset", "--hard", "HEAD~1"], check=True, stdout=subprocess.DEVNULL)
            rc = orch_audit.main(
                [
                    "merge",
                    "--repo-root",
                    str(repo),
                    "--integration-branch",
                    "v0.2.0-impl",
                    "--ticket-branch",
                    "v0.2.0-impl-ARCH-001",
                    "--worktree",
                    str(wt),
                    "--ticket",
                    "ARCH-001",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertFalse(wt.exists())

    def test_clean_code_reviewer_approved_without_commits_passes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "repo"
            repo.mkdir()
            base_sha = self._init_temp_repo(repo)
            log_file = repo / "Saved" / "Logs" / "orchestrator" / "v0.2.0" / "CODE-REVIEW.log"
            orch_common.atomic_write_text(log_file, "## Verdict & Scope\nAPPROVED — 0 findings.\n")
            orch_common.atomic_write_json(
                repo / "Saved" / "Logs" / "orchestrator" / "active" / "CODE-REVIEW.exit.json",
                {"run_id": "rcr", "exit_code": 0, "log_file": str(log_file)},
            )
            res = orch_audit.run_ticket_audit(
                orch_audit.AuditConfig(repo, repo, base_sha, "CODE-REVIEW", "code-reviewer", ["Source/"], [])
            )
            self.assertTrue(res.passed, res.failures)

    def test_premature_exit_and_baseline_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "repo"
            repo.mkdir()
            base_sha = self._init_temp_repo(repo)
            wt = base / "twom-ARCH-002"
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "-b", "v0.2.0-impl-ARCH-002", str(wt), base_sha], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            (wt / "tests" / "playtest" / "baselines").mkdir(parents=True)
            (wt / "tests" / "playtest" / "baselines" / "PT-01.png").write_bytes(b"png")
            subprocess.run(["git", "-C", str(wt), "add", "tests/playtest/baselines/PT-01.png"], check=True)
            subprocess.run(["git", "-C", str(wt), "commit", "-m", "baseline touch"], check=True, stdout=subprocess.DEVNULL)

            log_file = repo / "Saved" / "Logs" / "orchestrator" / "v0.2.0" / "ARCH-002.log"
            orch_common.atomic_write_text(log_file, "root agent idle; waiting for input\n")
            orch_common.atomic_write_json(
                repo / "Saved" / "Logs" / "orchestrator" / "active" / "ARCH-002.exit.json",
                {"run_id": "r2", "exit_code": 0, "log_file": str(log_file)},
            )
            res = orch_audit.run_ticket_audit(
                orch_audit.AuditConfig(repo, wt, base_sha, "ARCH-002", "technical-artist", ["tests/playtest/baselines/"], [])
            )
            self.assertFalse(res.passed)
            self.assertTrue(any("PREMATURE_EXIT_INCOMPLETE" in f for f in res.failures))
            self.assertTrue(any("Unauthorized baseline" in f for f in res.failures))

            orch_common.atomic_write_text(log_file, "## Completion Report\nBaseline promoted.\n")
            allowed_res = orch_audit.run_ticket_audit(
                orch_audit.AuditConfig(
                    repo, wt, base_sha, "ARCH-002", "technical-artist", ["tests/playtest/baselines/"], [], allow_baselines=True
                )
            )
            self.assertTrue(allowed_res.passed, allowed_res.failures)


class TestPipelineAndSpecModelOverrides(unittest.TestCase):
    def test_parse_spec_model_overrides_and_precedence(self) -> None:
        spec_text = """
# v0.3.0 Spec
**Status:** Approved

## Workflow Model Overrides

| Role | Provider | Model | Thinking |
| :--- | :--- | :--- | :--- |
| Software Architect | openai-codex | gpt-6.3-astra | high |
| Orchestrator | antigravity | gemini-4-neon | default |
| Implementer | antigravity | claude-opus-5-5 | medium |
"""
        parsed = orch_common.parse_spec_model_overrides(spec_text)
        self.assertEqual(parsed["software-architect"], {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "high"})
        self.assertEqual(parsed["orchestrator"], {"provider": "antigravity", "model": "gemini-4-neon"})
        self.assertEqual(parsed["implementer"], {"provider": "antigravity", "model": "claude-opus-5-5", "thinking": "medium"})

        effective, _ = orch_pipeline.compute_effective_overrides(
            spec_text,
            ui_overrides={"orchestrator": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "medium"}},
        )
        # UI override wins over spec
        self.assertEqual(effective["orchestrator"]["provider"], "openai-codex")
        self.assertEqual(effective["orchestrator"]["source"], "custom")
        # Spec override wins over default
        self.assertEqual(effective["software-architect"]["model"], "gpt-6.3-astra")
        self.assertEqual(effective["software-architect"]["source"], "spec")
        # Unspecified role reverts to default
        self.assertEqual(effective["technical-artist"]["provider"], "openai-codex")
        self.assertEqual(effective["technical-artist"]["model"], "gpt-6.3-astra")
        self.assertEqual(effective["technical-artist"]["source"], "default")

    def test_load_run_overrides_and_resolve_role_routing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ov_path = root / "Saved" / "Logs" / "orchestrator" / "v0.3.0" / "run-overrides.json"
            orch_common.atomic_write_json(
                ov_path,
                {"roles": {"implementer": {"provider": "antigravity", "model": "claude-opus-5-5", "thinking": "medium"}}},
            )
            loaded = orch_common.load_run_overrides(root, "v0.3.0")
            self.assertEqual(
                orch_common.resolve_role_routing("implementer", run_overrides=loaded),
                ("antigravity", "claude-opus-5-5", "medium"),
            )
            # Default precedence: run-overrides.json (UI/Spec) beats default CLI flags
            self.assertEqual(
                orch_common.resolve_role_routing("implementer", cli_model="gemini-4-hydrogen", run_overrides=loaded),
                ("antigravity", "claude-opus-5-5", "medium"),
            )
            # Explicit force_cli=True supersedes run-overrides.json
            self.assertEqual(
                orch_common.resolve_role_routing(
                    "implementer", cli_model="gemini-4-hydrogen", run_overrides=loaded, force_cli=True
                ),
                ("antigravity", "gemini-4-hydrogen", "medium"),
            )

    def test_verify_architect_handoff_requires_tickets_without_approval_gate(self) -> None:
        """Hard-Strict Baseline: verify_architect_handoff rejects missing tickets AND unapproved drafts AND DAG overlaps."""
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            spec = wt / "docs" / "specs" / "v0.3.0-technical-spec.md"
            spec.parent.mkdir(parents=True)
            spec.write_text("# v0.3.0 Technical Spec\nNo tickets yet.\n", encoding="utf-8")
            ok, msg = orch_pipeline.verify_architect_handoff(wt, "v0.3.0")
            self.assertFalse(ok)
            self.assertIn("Implementation Tickets", msg)

            # Unapproved draft MUST be rejected under Hard-Strict Baseline
            spec.write_text("# v0.3.0 Technical Spec\n**Status:** Draft\n\n## Implementation Tickets\n", encoding="utf-8")
            ok_draft, msg_draft = orch_pipeline.verify_architect_handoff(wt, "v0.3.0")
            self.assertFalse(ok_draft)
            self.assertIn("Status: Approved", msg_draft)

            # Approved spec with valid disjoint ticket table passes
            spec.write_text(
                "# v0.3.0 Technical Spec\n**Status:** Approved\n\n"
                "## Implementation Tickets\n\n"
                "| ID | Title | Owner | Scope and contract | Depends on | ACs | Checks |\n"
                "|---|---|---|---|---|---|---|\n"
                "| `ARCH-001` | Core | `Implementer` | `Owns:` `Source/a.cpp` | None | `AC-001` | `T-01` |\n",
                encoding="utf-8",
            )
            ok2, _ = orch_pipeline.verify_architect_handoff(wt, "v0.3.0")
            self.assertTrue(ok2)

    def test_architect_prompt_contains_delegated_decision_authority(self) -> None:
        prompt = orch_pipeline.build_architect_prompt(
            REPO_ROOT,
            "v0.3.0",
            "v0.3.0-spec",
            42,
            cold_review_cfg={"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"},
        )
        self.assertIn("DELEGATED PRODUCT / TRADEOFF AUTHORITY", prompt)
        self.assertIn("ARCHITECT-COLD-REVIEW", prompt)
        self.assertIn("dispatch.py plan", prompt)
        self.assertIn("antigravity/gemini-4-neon", prompt)
        self.assertIn("#42", prompt)

    def test_stage_stop_marks_exit_and_preserves_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            active = root / "Saved" / "Logs" / "orchestrator" / "active"
            active.mkdir(parents=True)
            log_p = root / "Saved" / "Logs" / "orchestrator" / "v0.3.0" / "ARCH-001.log"
            orch_common.atomic_write_text(log_p, "working...\n")
            orch_common.atomic_write_json(
                active / "ARCH-001.json",
                {"ticket_id": "ARCH-001", "run_id": "r1", "pid": 0, "pgid": 0, "log_file": str(log_p)},
            )
            with mock.patch.object(orch_pipeline, "_terminate_pgid"):
                rc = orch_pipeline.main(["stage-stop", "--repo-root", str(root), "--version", "v0.3.0", "--stage", "ARCH-001"])
            self.assertEqual(rc, 0)
            self.assertFalse((active / "ARCH-001.json").exists())
            exit_data = json.loads((active / "ARCH-001.exit.json").read_text(encoding="utf-8"))
            self.assertTrue(exit_data["stopped_by_user"])
            self.assertEqual(exit_data["exit_code"], -15)

    def test_stage_start_persists_override_and_dry_runs_architect(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rc = orch_pipeline.main(
                [
                    "stage-start",
                    "--repo-root",
                    str(root),
                    "--version",
                    "v0.3.0",
                    "--stage",
                    "SOFTWARE-ARCHITECT",
                    "--mode",
                    "resume",
                    "--provider",
                    "openai-codex",
                    "--model",
                    "gpt-6.3-astra",
                    "--thinking",
                    "medium",
                    "--dry-run",
                ]
            )
            self.assertEqual(rc, 0)
            ov = orch_common.load_run_overrides(root, "v0.3.0")
            self.assertEqual(ov["software-architect"], {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "medium"})

    def test_executed_pi_profile_commands_match_configured_overrides_end_to_end(self) -> None:
        """Verify that user-configured per-role overrides are the exact flags executed by pi-profile."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "docs" / "specs").mkdir(parents=True)
            (root / "docs" / "specs" / "v0.9.0.md").write_text("# v0.9.0 Product Spec\n", encoding="utf-8")
            (root / "docs" / "specs" / "v0.9.0-technical-spec.md").write_text(
                "# v0.9.0 Technical Spec\n\n## Implementation Tickets\n", encoding="utf-8"
            )

            # Create executable fake `agy` and `codex` shims that log exact executed argv & stdin
            shim_dir = root / "fake-bin"
            shim_dir.mkdir()
            exec_log = root / "native-cli-execs.jsonl"
            for bin_name in ("agy", "codex"):
                shim = shim_dir / bin_name
                shim.write_text(
                    f"#!{sys.executable}\n"
                    "import json, os, sys\n"
                    "from pathlib import Path\n"
                    f"log_p = Path({str(exec_log)!r})\n"
                    "stdin_txt = sys.stdin.read()\n"
                    "rec = {\n"
                    f"    'bin': {bin_name!r},\n"
                    "    'argv': sys.argv[1:],\n"
                    "    'stdin_len': len(stdin_txt),\n"
                    "    'ticket_env': os.environ.get('TWOM_WATCHDOG_TICKET'),\n"
                    "}\n"
                    "with log_p.open('a', encoding='utf-8') as fh:\n"
                    "    fh.write(json.dumps(rec) + '\\n')\n"
                    "print('[ARCHITECT-STEP] COLD-REVIEW: pass=1 status=PASS findings=0 summary=clean')\n",
                    encoding="utf-8",
                )
                shim.chmod(0o755)

            # Default check: architect-cold-review defaults to antigravity / gemini-4-neon / high & read_only=True
            cr_route = orch_common.ROLE_ROUTES["architect-cold-review"]
            self.assertEqual((cr_route.pi_provider, cr_route.pi_model, cr_route.pi_thinking, cr_route.read_only), ("antigravity", "gemini-4-neon", "high", True))

            # Persist custom overrides for all pipeline roles
            custom_overrides = {
                "software-architect": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "medium"},
                "architect-cold-review": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"},
                "orchestrator": {"provider": "google-ai-ultra", "model": "gemini-2.5-pro", "thinking": "low"},
                "implementer": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "xhigh"},
                "technical-artist": {"provider": "antigravity", "model": "gemini-4-hydrogen", "thinking": "medium"},
                "character-artist": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "low"},
                "designer": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"},
                "art-reviewer": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "high"},
                "code-reviewer": {"provider": "antigravity", "model": "gemini-4-hydrogen", "thinking": "medium"},
            }
            orch_common.atomic_write_json(
                orch_pipeline.run_overrides_path(root, "v0.9.0"),
                {"version": "v0.9.0", "roles": custom_overrides, "sources": {k: "custom" for k in custom_overrides}},
            )

            patched_env = os.environ.copy()
            patched_env["PATH"] = f"{shim_dir}{os.pathsep}{patched_env.get('PATH', '')}"
            patched_env.pop("ANTIGRAVITY_ACP_AUTO_APPROVE", None)
            patched_env.pop("ANTIGRAVITY_ACP_MODE", None)

            with mock.patch.dict(os.environ, patched_env, clear=True):
                # 1. Execute ARCHITECT-COLD-REVIEW with default/configured antigravity/gemini-4-neon/high
                rc1 = orch_pipeline.main(
                    [
                        "stage-start",
                        "--repo-root",
                        str(root),
                        "--version",
                        "v0.9.0",
                        "--stage",
                        "ARCHITECT-COLD-REVIEW",
                        "--mode",
                        "start",
                    ]
                )
                self.assertEqual(rc1, 0)

                # 2. Switch ARCHITECT-COLD-REVIEW via CLI override to openai-codex/gpt-6.3-astra/low and resume
                rc2 = orch_pipeline.main(
                    [
                        "stage-start",
                        "--repo-root",
                        str(root),
                        "--version",
                        "v0.9.0",
                        "--stage",
                        "ARCHITECT-COLD-REVIEW",
                        "--mode",
                        "resume",
                        "--provider",
                        "openai-codex",
                        "--model",
                        "gpt-6.3-astra",
                        "--thinking",
                        "low",
                    ]
                )
                self.assertEqual(rc2, 0)

                # 3. Execute _run_stage_agent directly for SOFTWARE-ARCHITECT & ORCHESTRATOR using resolved overrides
                loaded = orch_common.load_run_overrides(root, "v0.9.0")
                for sid, rkey, allow_sub in [
                    ("SOFTWARE-ARCHITECT", "software-architect", True),
                    ("ORCHESTRATOR", "orchestrator", False),
                ]:
                    prov, mod, think = orch_common.resolve_role_routing(rkey, run_overrides=loaded)
                    rc, _ = orch_pipeline._run_stage_agent(
                        repo_root=root,
                        version="v0.9.0",
                        stage_id=sid,
                        role_key=rkey,
                        cwd=root,
                        branch="v0.9.0-spec",
                        base_sha="HEAD",
                        provider=prov,
                        model=mod,
                        thinking=think,
                        prompt_text="smoke test",
                        allow_subagent=allow_sub,
                    )
                    self.assertEqual(rc, 0)

            execs = [json.loads(ln) for ln in exec_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(execs), 4)

            # Assert execution #1 (cold review on antigravity/gemini-4-neon/high -> native `agy`, strictly read-only `--mode plan`)
            a1 = execs[0]["argv"]
            self.assertEqual(execs[0]["bin"], "agy")
            self.assertEqual(a1[a1.index("--model") + 1], "gemini-4-neon")
            self.assertEqual(a1[a1.index("--effort") + 1], "high")
            self.assertEqual(a1[a1.index("--mode") + 1], "plan")
            self.assertEqual(execs[0]["ticket_env"], "ARCHITECT-COLD-REVIEW")
            self.assertGreater(execs[0]["stdin_len"], 0)

            # Assert execution #2 (cold review switched to openai-codex/gpt-6.3-astra/low -> native `codex exec -s read-only`)
            a2 = execs[1]["argv"]
            self.assertEqual(execs[1]["bin"], "codex")
            self.assertEqual(a2[0], "exec")
            self.assertEqual(a2[a2.index("--model") + 1], "gpt-6.3-astra")
            self.assertIn("model_reasoning_effort=low", a2)
            self.assertEqual(a2[a2.index("-s") + 1], "read-only")

            # Assert execution #3 (SOFTWARE-ARCHITECT routed onto openai-codex -> native `codex exec -s danger-full-access`)
            a3 = execs[2]["argv"]
            self.assertEqual(execs[2]["bin"], "codex")
            self.assertEqual(a3[0], "exec")
            self.assertEqual(a3[a3.index("--model") + 1], "gpt-6.3-astra")
            self.assertIn("model_reasoning_effort=medium", a3)
            self.assertEqual(a3[a3.index("-s") + 1], "danger-full-access")

            # Assert execution #4 (ORCHESTRATOR routed onto google-ai-ultra -> native `agy --mode auto`)
            a4 = execs[3]["argv"]
            self.assertEqual(execs[3]["bin"], "agy")
            self.assertEqual(a4[a4.index("--model") + 1], "gemini-2.5-pro")
            self.assertEqual(a4[a4.index("--effort") + 1], "low")
            self.assertEqual(a4[a4.index("--mode") + 1], "auto")
            self.assertEqual(a4[a4.index("--output-format") + 1], "stream-json")

            # 4. Verify dispatch.py resolves and builds exact pi-profile commands for every ticket & review role
            loaded_after = orch_common.load_run_overrides(root, "v0.9.0")
            for role_key in ("implementer", "technical-artist", "character-artist", "designer", "art-reviewer", "code-reviewer"):
                expected = custom_overrides[role_key]
                # Even if CLI passes stale defaults without force_cli, run-overrides.json MUST win
                prov, mod, think = orch_common.resolve_role_routing(
                    role_key,
                    cli_provider="wrong-provider",
                    cli_model="wrong-model",
                    cli_thinking="off",
                    run_overrides=loaded_after,
                    force_cli=False,
                )
                self.assertEqual((prov, mod, think), (expected["provider"], expected["model"], expected["thinking"]))
                role_obj = orch_common.ROLE_ROUTES[role_key]
                ctx = orch_dispatch.LaunchContext(
                    repo_root=root,
                    ticket_id=f"T-{role_key}",
                    run_id=f"T-{role_key}-1",
                    version="v0.9.0",
                    role=role_obj,
                    mode="ticket",
                    base_sha="HEAD",
                    branch="v0.9.0-impl",
                    worktree=root,
                    profile_name="HEADLESS_FAST",
                    hardware_flag="DEFERRED",
                    owns=[],
                    shared_edits=[],
                    lfs_mode="none",
                    brief_path=root / "brief.md",
                    log_path=root / "run.log",
                    verify_cmd="",
                    gate_cmd="",
                    runtime="auto",
                    provider=prov,
                    model=mod,
                    thinking=think,
                    mirror_dir="",
                    attempt=1,
                    release_tier="Tier 2: Production",
                    tech_spec_rel="docs/specs/v0.9.0-technical-spec.md",
                    prod_spec_rel="docs/specs/v0.9.0.md",
                    extra_instructions="",
                )
                cmd = orch_dispatch.build_dispatch_command(ctx, root / "prompt.txt")
                expected_rt = "codex" if expected["provider"] == "openai-codex" else "agy"
                self.assertEqual(cmd[0], expected_rt)
                self.assertEqual(cmd[cmd.index("--model") + 1], expected["model"])
                if expected_rt == "codex":
                    self.assertIn(f"model_reasoning_effort={expected['thinking']}", cmd)
                    self.assertEqual(cmd[cmd.index("-s") + 1], "read-only" if role_obj.read_only else "danger-full-access")
                else:
                    self.assertEqual(cmd[cmd.index("--effort") + 1], expected["thinking"])
                    self.assertEqual(cmd[cmd.index("--mode") + 1], "plan" if role_obj.read_only else "auto")

    def test_worktree_resolves_primary_repo_runtime_dir_for_overrides(self) -> None:
        """Linked git worktrees must resolve Saved/Logs/orchestrator to the primary repo root."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            main_repo = root / "main-repo"
            main_repo.mkdir()
            subprocess.run(["git", "-C", str(main_repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(main_repo), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(main_repo), "config", "user.email", "test@example.com"], check=True)
            (main_repo / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(main_repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(main_repo), "commit", "-q", "-m", "init"], check=True)

            wt_dir = root / "wt-spec"
            subprocess.run(
                ["git", "-C", str(main_repo), "worktree", "add", "-q", "-b", "v0.9.9-spec", str(wt_dir)],
                check=True,
            )
            try:
                self.assertEqual(orch_common.resolve_primary_repo_root(wt_dir), main_repo.resolve())
                self.assertEqual(
                    orch_common.orchestrator_runtime_dir(wt_dir),
                    main_repo.resolve() / "Saved" / "Logs" / "orchestrator",
                )
            finally:
                subprocess.run(["git", "-C", str(main_repo), "worktree", "remove", "--force", str(wt_dir)], check=False)

    def test_pm_start_runs_cold_review_then_pm_gates_and_architect_handoff(self) -> None:
        """Starting PRODUCT-MANAGER runs read-only PM-COLD-REVIEW first, passes findings to PM, runs gates, then hands off to Software Architect."""
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "agents").mkdir(parents=True)
            (repo / "docs" / "specs" / "v0.9.5.md").write_text("# v0.9.5 Product Spec\n", encoding="utf-8")
            (repo / "docs" / "specs" / "v0.9.5-technical-spec.md").write_text(
                "# v0.9.5 Tech Spec\n\n## Implementation Tickets\n", encoding="utf-8"
            )
            (repo / "agents" / "product-manager.md").write_text("# PM\n", encoding="utf-8")
            (repo / "agents" / "software-architect.md").write_text("# Architect\n", encoding="utf-8")
            (repo / "agents" / "orchestrator.md").write_text("# Orchestrator\n", encoding="utf-8")

            calls: list[dict[str, object]] = []
            ver_dir = repo / "Saved" / "Logs" / "orchestrator" / "v0.9.5"
            ver_dir.mkdir(parents=True)

            def fake_run_stage_agent(**kwargs):
                sid = kwargs["stage_id"]
                calls.append(dict(kwargs))
                log_p = ver_dir / f"{sid}-{len(calls)}.log"
                if sid == "PM-COLD-REVIEW":
                    log_p.write_text(
                        "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                        "Ticket ID: PM-COLD-REVIEW\n"
                        "===================================\n"
                        "1. [P1] Add missing river dock edge case to docs/specs/v0.9.5.md.\n"
                        "[PM-STEP] COLD-REVIEW: pass=1 status=FINDINGS findings=1 summary=Missing dock edge case\n"
                        "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-13T18:00:00Z ===\n",
                        encoding="utf-8",
                    )
                elif sid == "ARCHITECT-COLD-REVIEW":
                    log_p.write_text(
                        "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                        "Ticket ID: ARCHITECT-COLD-REVIEW\n"
                        "===================================\n"
                        "1. [P1] Clarify ARCH-002 file ownership boundary in docs/specs/v0.9.5-technical-spec.md.\n"
                        "[ARCHITECT-STEP] COLD-REVIEW: pass=1 status=FINDINGS findings=1 summary=Clarify ARCH-002 owns\n"
                        "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-13T18:02:00Z ===\n",
                        encoding="utf-8",
                    )
                else:
                    log_p.write_text(
                        "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                        "===================================\n"
                        'ORCHESTRATOR_RESULT: {"status":"completed","owner_action":"","outstanding_ids":[]}\n'
                        "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-13T18:01:00Z ===\n",
                        encoding="utf-8",
                    )
                if kwargs.get("state_cb"):
                    kwargs["state_cb"](12345, 12345, str(log_p), f"{sid}-run-{len(calls)}")
                return 0, log_p

            args = orch_pipeline.argparse.Namespace(
                repo_root=repo,
                version="v0.9.5",
                stage="PRODUCT-MANAGER",
                mode="start",
                branch="v0.9.5-spec",
                pr=21,
                role="product-manager",
                provider="",
                model="",
                thinking="",
                dry_run=False,
            )

            with (
                mock.patch.object(orch_pipeline, "find_repo_root", return_value=repo),
                mock.patch.object(orch_pipeline, "_read_spec_text_from_ref", return_value="# v0.9.5\n"),
                mock.patch.object(orch_pipeline, "_ensure_watchdog"),
                mock.patch.object(orch_pipeline, "_prepare_spec_worktree", return_value=(repo, "abc123")),
                mock.patch.object(orch_pipeline, "_cleanup_spec_worktree"),
                mock.patch.object(orch_pipeline, "run_git"),
                mock.patch.object(orch_pipeline, "_run_stage_agent", side_effect=fake_run_stage_agent),
                mock.patch.object(orch_pipeline, "verify_pm_handoff", return_value=(True, "quality gates PASS")) as mock_pm_gate,
                mock.patch.object(orch_pipeline, "verify_architect_handoff", return_value=(True, "arch gates PASS")),
                mock.patch.object(orch_pipeline, "_sync_spec_worktree_to_pr", return_value=(True, "Synced")) as mock_sync_pr,
                mock.patch.object(
                    orch_pipeline,
                    "load_stage_auto_start",
                    return_value={"PRODUCT-MANAGER": True, "SOFTWARE-ARCHITECT": True, "ORCHESTRATOR": True},
                ),
            ):
                rc = orch_pipeline.cmd_stage_start(args)

            self.assertEqual(rc, 0)
            self.assertEqual(
                [c["stage_id"] for c in calls],
                [
                    "PM-COLD-REVIEW",
                    "PRODUCT-MANAGER",
                    "SOFTWARE-ARCHITECT",
                    "ARCHITECT-COLD-REVIEW",
                    "SOFTWARE-ARCHITECT",
                    "ORCHESTRATOR",
                ],
            )
            pm_cold_call, pm_call, arch_draft_call, arch_cold_call, arch_triage_call = calls[:5]
            self.assertEqual(pm_cold_call["role_key"], "pm-cold-review")
            self.assertTrue(orch_common.ROLE_ROUTES["pm-cold-review"].read_only)
            self.assertFalse(pm_cold_call["allow_subagent"])
            self.assertIn("never write", str(pm_cold_call["prompt_text"]).lower())
            self.assertIn("triage and review", str(pm_cold_call["prompt_text"]).lower())
            self.assertEqual(pm_call["role_key"], "product-manager")
            self.assertFalse(pm_call["allow_subagent"])
            self.assertIn("Add missing river dock edge case", str(pm_call["prompt_text"]))
            self.assertIn("triage & review cold review findings", str(pm_call["prompt_text"]).lower())
            self.assertIn("only the findings that you agree are valid", str(pm_call["prompt_text"]).lower())
            self.assertIn("quality-gates/run_gates.py product-spec art-inventory", str(pm_call["prompt_text"]))
            self.assertIn("do not spawn remediation tasks", str(pm_call["prompt_text"]).lower())

            self.assertEqual(arch_draft_call["role_key"], "software-architect")
            self.assertFalse(arch_draft_call["allow_subagent"])
            self.assertEqual(arch_cold_call["role_key"], "architect-cold-review")
            self.assertTrue(orch_common.ROLE_ROUTES["architect-cold-review"].read_only)
            self.assertFalse(arch_cold_call["allow_subagent"])
            self.assertIn("never write", str(arch_cold_call["prompt_text"]).lower())
            self.assertIn("triage and review", str(arch_cold_call["prompt_text"]).lower())
            self.assertEqual(arch_triage_call["role_key"], "software-architect")
            self.assertFalse(arch_triage_call["allow_subagent"])
            self.assertIn("Clarify ARCH-002 file ownership boundary", str(arch_triage_call["prompt_text"]))
            self.assertIn("triage & review cold review findings", str(arch_triage_call["prompt_text"]).lower())
            self.assertIn("only the findings that you agree are valid", str(arch_triage_call["prompt_text"]).lower())
            mock_pm_gate.assert_called_once_with(repo, "v0.9.5")
            # PR sync must run after PM updates, after SA draft, and after SA cold-review triage/gates
            self.assertEqual(mock_sync_pr.call_count, 3)

    def test_pm_cold_review_read_only_guard_reverts_writes_and_fails(self) -> None:
        """If PM-COLD-REVIEW ever mutates the worktree, the pipeline reverts all writes, fails, and never runs parent PM."""
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "agents").mkdir(parents=True)
            original_spec = "# v0.9.6 Product Spec\n\nOriginal untouched content.\n"
            (repo / "docs" / "specs" / "v0.9.6.md").write_text(original_spec, encoding="utf-8")
            (repo / "agents" / "product-manager.md").write_text("# PM\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
            base_sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()

            ver_dir = repo / "Saved" / "Logs" / "orchestrator" / "v0.9.6"
            ver_dir.mkdir(parents=True)
            called_stages: list[str] = []

            def rogue_cold_review(**kwargs):
                sid = kwargs["stage_id"]
                called_stages.append(sid)
                log_p = ver_dir / f"{sid}-1.log"
                log_p.write_text("rogue edit\n", encoding="utf-8")
                # Rogue cold reviewer tries to edit the product spec and create a new file
                (repo / "docs" / "specs" / "v0.9.6.md").write_text("# CORRUPTED BY COLD REVIEWER\n", encoding="utf-8")
                (repo / "docs" / "specs" / "stray-note.md").write_text("stray\n", encoding="utf-8")
                return 0, log_p

            args = orch_pipeline.argparse.Namespace(
                repo_root=repo,
                version="v0.9.6",
                branch="v0.9.6-spec",
                pr=25,
                head_sha="",
                overrides_json=None,
                skip_pm=False,
                resume_pm=False,
                skip_architect=False,
                resume_architect=False,
                resume_orchestrator=False,
                dry_run=False,
            )

            with (
                mock.patch.object(orch_pipeline, "find_repo_root", return_value=repo),
                mock.patch.object(orch_pipeline, "_read_spec_text_from_ref", return_value=original_spec),
                mock.patch.object(orch_pipeline, "_ensure_watchdog"),
                mock.patch.object(orch_pipeline, "_prepare_spec_worktree", return_value=(repo, base_sha)),
                mock.patch.object(orch_pipeline, "_cleanup_spec_worktree"),
                mock.patch.object(orch_pipeline, "_run_stage_agent", side_effect=rogue_cold_review),
                mock.patch.object(
                    orch_pipeline,
                    "load_stage_auto_start",
                    return_value={"PRODUCT-MANAGER": True, "SOFTWARE-ARCHITECT": False, "ORCHESTRATOR": False},
                ),
            ):
                rc = orch_pipeline.cmd_run(args)

            self.assertEqual(rc, 1)
            self.assertEqual(called_stages, ["PM-COLD-REVIEW"])
            # Unauthorized writes must be completely reverted
            self.assertEqual((repo / "docs" / "specs" / "v0.9.6.md").read_text(encoding="utf-8"), original_spec)
            self.assertFalse((repo / "docs" / "specs" / "stray-note.md").exists())
            pstate = json.loads((ver_dir / "pipeline-state.json").read_text(encoding="utf-8"))
            self.assertEqual(pstate["stages"]["PM-COLD-REVIEW"]["status"], "failed")
            self.assertEqual(pstate["stages"]["PRODUCT-MANAGER"]["status"], "failed")
            self.assertIn("Read-only violation", pstate["error"])

    def test_pm_cold_review_read_only_guard_passes_when_worktree_unchanged(self) -> None:
        """A strictly read-only PM-COLD-REVIEW passes the worktree guard and sends findings to parent PM for triage."""
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "agents").mkdir(parents=True)
            original_spec = "# v0.9.7 Product Spec\n\nInitial draft.\n"
            (repo / "docs" / "specs" / "v0.9.7.md").write_text(original_spec, encoding="utf-8")
            (repo / "agents" / "product-manager.md").write_text("# PM\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
            base_sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()

            ver_dir = repo / "Saved" / "Logs" / "orchestrator" / "v0.9.7"
            ver_dir.mkdir(parents=True)
            called: list[dict[str, object]] = []

            def clean_stage_agent(**kwargs):
                sid = kwargs["stage_id"]
                called.append(dict(kwargs))
                log_p = ver_dir / f"{sid}-{len(called)}.log"
                if sid == "PM-COLD-REVIEW":
                    log_p.write_text(
                        "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                        "===================================\n"
                        "1. [HIGH] Fix missing AC-004.\n"
                        "2. [LOW] Nitpick title wording.\n"
                        "[PM-STEP] COLD-REVIEW: pass=1 status=FINDINGS findings=2 summary=1 HIGH, 1 LOW\n"
                        "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-14T18:00:00Z ===\n",
                        encoding="utf-8",
                    )
                else:
                    log_p.write_text(
                        "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                        "===================================\n"
                        "[PM-STEP] COLD-REVIEW: pass=1 status=TRIAGED findings=2 accepted=1 rejected=1 summary=Fixed AC-004; rejected title nitpick\n"
                        "[PM-STEP] GATES: PS=PASS AI=PASS findings=0\n"
                        "[PM-STEP] PUSHED: pushed=yes\n"
                        "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-14T18:02:00Z ===\n",
                        encoding="utf-8",
                    )
                return 0, log_p

            args = orch_pipeline.argparse.Namespace(
                repo_root=repo,
                version="v0.9.7",
                branch="v0.9.7-spec",
                pr=26,
                head_sha="",
                overrides_json=None,
                skip_pm=False,
                resume_pm=False,
                skip_architect=False,
                resume_architect=False,
                resume_orchestrator=False,
                dry_run=False,
            )

            with (
                mock.patch.object(orch_pipeline, "find_repo_root", return_value=repo),
                mock.patch.object(orch_pipeline, "_read_spec_text_from_ref", return_value=original_spec),
                mock.patch.object(orch_pipeline, "_ensure_watchdog"),
                mock.patch.object(orch_pipeline, "_prepare_spec_worktree", return_value=(repo, base_sha)),
                mock.patch.object(orch_pipeline, "_cleanup_spec_worktree"),
                mock.patch.object(orch_pipeline, "_run_stage_agent", side_effect=clean_stage_agent),
                mock.patch.object(orch_pipeline, "verify_pm_handoff", return_value=(True, "quality gates PASS")),
                mock.patch.object(orch_pipeline, "_sync_spec_worktree_to_pr", return_value=(True, "Synced")),
                mock.patch.object(
                    orch_pipeline,
                    "load_stage_auto_start",
                    return_value={"PRODUCT-MANAGER": True, "SOFTWARE-ARCHITECT": False, "ORCHESTRATOR": False},
                ),
            ):
                rc = orch_pipeline.cmd_run(args)

            self.assertEqual(rc, 0)
            self.assertEqual([c["stage_id"] for c in called], ["PM-COLD-REVIEW", "PRODUCT-MANAGER"])
            pm_prompt = str(called[1]["prompt_text"])
            self.assertIn("Fix missing AC-004", pm_prompt)
            self.assertIn("Nitpick title wording", pm_prompt)
            self.assertIn("accepted=<A> rejected=<R>", pm_prompt)

    def test_architect_cold_review_read_only_guard_reverts_writes_and_fails(self) -> None:
        """If ARCHITECT-COLD-REVIEW ever mutates the worktree, the pipeline reverts all writes, fails, and never runs parent SA triage."""
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "agents").mkdir(parents=True)
            prod_spec = "# v0.9.8 Product Spec\n"
            original_tech = "# v0.9.8 Technical Spec\n\n## Implementation Tickets\nOriginal untouched draft.\n"
            (repo / "docs" / "specs" / "v0.9.8.md").write_text(prod_spec, encoding="utf-8")
            (repo / "docs" / "specs" / "v0.9.8-technical-spec.md").write_text(original_tech, encoding="utf-8")
            (repo / "agents" / "software-architect.md").write_text("# Architect\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
            base_sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()

            ver_dir = repo / "Saved" / "Logs" / "orchestrator" / "v0.9.8"
            ver_dir.mkdir(parents=True)
            called_stages: list[str] = []

            def stage_agent(**kwargs):
                sid = kwargs["stage_id"]
                called_stages.append(sid)
                log_p = ver_dir / f"{sid}-{len(called_stages)}.log"
                log_p.write_text("run\n", encoding="utf-8")
                if sid == "ARCHITECT-COLD-REVIEW":
                    # Rogue cold reviewer tries to edit the technical spec and create a stray file
                    (repo / "docs" / "specs" / "v0.9.8-technical-spec.md").write_text(
                        "# CORRUPTED BY ARCHITECT COLD REVIEWER\n", encoding="utf-8"
                    )
                    (repo / "docs" / "specs" / "stray-arch-note.md").write_text("stray\n", encoding="utf-8")
                return 0, log_p

            args = orch_pipeline.argparse.Namespace(
                repo_root=repo,
                version="v0.9.8",
                branch="v0.9.8-spec",
                pr=27,
                head_sha="",
                overrides_json=None,
                skip_pm=True,
                resume_pm=False,
                skip_architect=False,
                resume_architect=False,
                resume_orchestrator=False,
                dry_run=False,
            )

            with (
                mock.patch.object(orch_pipeline, "find_repo_root", return_value=repo),
                mock.patch.object(orch_pipeline, "_read_spec_text_from_ref", return_value=prod_spec),
                mock.patch.object(orch_pipeline, "_ensure_watchdog"),
                mock.patch.object(orch_pipeline, "_prepare_spec_worktree", return_value=(repo, base_sha)),
                mock.patch.object(orch_pipeline, "_cleanup_spec_worktree"),
                mock.patch.object(orch_pipeline, "_run_stage_agent", side_effect=stage_agent),
                mock.patch.object(orch_pipeline, "_sync_spec_worktree_to_pr", return_value=(True, "Synced")),
                mock.patch.object(
                    orch_pipeline,
                    "load_stage_auto_start",
                    return_value={"PRODUCT-MANAGER": False, "SOFTWARE-ARCHITECT": True, "ORCHESTRATOR": False},
                ),
            ):
                rc = orch_pipeline.cmd_run(args)

            self.assertEqual(rc, 1)
            # Draft ran, then ARCHITECT-COLD-REVIEW violated read-only -> parent SA triage MUST NOT run
            self.assertEqual(called_stages, ["SOFTWARE-ARCHITECT", "ARCHITECT-COLD-REVIEW"])
            self.assertEqual(
                (repo / "docs" / "specs" / "v0.9.8-technical-spec.md").read_text(encoding="utf-8"),
                original_tech,
            )
            self.assertFalse((repo / "docs" / "specs" / "stray-arch-note.md").exists())
            pstate = json.loads((ver_dir / "pipeline-state.json").read_text(encoding="utf-8"))
            self.assertEqual(pstate["stages"]["ARCHITECT-COLD-REVIEW"]["status"], "failed")
            self.assertEqual(pstate["stages"]["SOFTWARE-ARCHITECT"]["status"], "failed")
            self.assertIn("Read-only violation", pstate["error"])

    def test_architect_cold_review_read_only_guard_passes_when_worktree_unchanged(self) -> None:
        """A strictly read-only ARCHITECT-COLD-REVIEW passes the worktree guard and sends findings to parent SA for triage."""
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "agents").mkdir(parents=True)
            prod_spec = "# v0.9.9 Product Spec\n"
            original_tech = "# v0.9.9 Technical Spec\n\n## Implementation Tickets\nInitial draft.\n"
            (repo / "docs" / "specs" / "v0.9.9.md").write_text(prod_spec, encoding="utf-8")
            (repo / "docs" / "specs" / "v0.9.9-technical-spec.md").write_text(original_tech, encoding="utf-8")
            (repo / "agents" / "software-architect.md").write_text("# Architect\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
            base_sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()

            ver_dir = repo / "Saved" / "Logs" / "orchestrator" / "v0.9.9"
            ver_dir.mkdir(parents=True)
            called: list[dict[str, object]] = []

            def clean_stage_agent(**kwargs):
                sid = kwargs["stage_id"]
                called.append(dict(kwargs))
                log_p = ver_dir / f"{sid}-{len(called)}.log"
                if sid == "ARCHITECT-COLD-REVIEW":
                    log_p.write_text(
                        "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                        "===================================\n"
                        "1. [HIGH] Fix ARCH-003 Owns overlap with ARCH-004.\n"
                        "2. [LOW] Rename helper module.\n"
                        "[ARCHITECT-STEP] COLD-REVIEW: pass=1 status=FINDINGS findings=2 summary=1 HIGH, 1 LOW\n"
                        "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-14T19:00:00Z ===\n",
                        encoding="utf-8",
                    )
                else:
                    log_p.write_text(
                        "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                        "===================================\n"
                        "[ARCHITECT-STEP] COLD-REVIEW: pass=1 status=TRIAGED findings=2 accepted=1 rejected=1 summary=Fixed ARCH-003 overlap; rejected rename nitpick\n"
                        "[ARCHITECT-STEP] GATES: RA=PASS SP=PASS findings=0\n"
                        "[ARCHITECT-STEP] PUSHED: pushed=yes delegated_decisions=0\n"
                        "=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-14T19:02:00Z ===\n",
                        encoding="utf-8",
                    )
                return 0, log_p

            args = orch_pipeline.argparse.Namespace(
                repo_root=repo,
                version="v0.9.9",
                branch="v0.9.9-spec",
                pr=28,
                head_sha="",
                overrides_json=None,
                skip_pm=True,
                resume_pm=False,
                skip_architect=False,
                resume_architect=False,
                resume_orchestrator=False,
                dry_run=False,
            )

            with (
                mock.patch.object(orch_pipeline, "find_repo_root", return_value=repo),
                mock.patch.object(orch_pipeline, "_read_spec_text_from_ref", return_value=prod_spec),
                mock.patch.object(orch_pipeline, "_ensure_watchdog"),
                mock.patch.object(orch_pipeline, "_prepare_spec_worktree", return_value=(repo, base_sha)),
                mock.patch.object(orch_pipeline, "_cleanup_spec_worktree"),
                mock.patch.object(orch_pipeline, "_run_stage_agent", side_effect=clean_stage_agent),
                mock.patch.object(orch_pipeline, "verify_architect_handoff", return_value=(True, "quality gates PASS")),
                mock.patch.object(orch_pipeline, "_sync_spec_worktree_to_pr", return_value=(True, "Synced")),
                mock.patch.object(
                    orch_pipeline,
                    "load_stage_auto_start",
                    return_value={"PRODUCT-MANAGER": False, "SOFTWARE-ARCHITECT": True, "ORCHESTRATOR": False},
                ),
            ):
                rc = orch_pipeline.cmd_run(args)

            self.assertEqual(rc, 0)
            self.assertEqual([c["stage_id"] for c in called], ["SOFTWARE-ARCHITECT", "ARCHITECT-COLD-REVIEW", "SOFTWARE-ARCHITECT"])
            triage_prompt = str(called[2]["prompt_text"])
            self.assertIn("Fix ARCH-003 Owns overlap", triage_prompt)
            self.assertIn("Rename helper module", triage_prompt)
            self.assertIn("accepted=<A> rejected=<R>", triage_prompt)
            self.assertIn("only the findings that you agree are valid", triage_prompt.lower())

    def test_stage_stop_product_manager_also_stops_active_cold_review(self) -> None:
        """Stopping PRODUCT-MANAGER cleanly stops an in-flight PM-COLD-REVIEW too."""
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            ver_dir = repo / "Saved" / "Logs" / "orchestrator" / "v0.9.6"
            active_dir = repo / "Saved" / "Logs" / "orchestrator" / "active"
            ver_dir.mkdir(parents=True)
            active_dir.mkdir(parents=True)

            (ver_dir / "pipeline-state.json").write_text(
                json.dumps(
                    {
                        "version": "v0.9.6",
                        "status": "running",
                        "runner_pid": 999999,
                        "stages": {
                            "PRODUCT-MANAGER": {"status": "running", "pid": None, "pgid": None},
                            "PM-COLD-REVIEW": {"status": "running", "pid": 999998, "pgid": 999998},
                        },
                    }
                ),
                encoding="utf-8",
            )
            (active_dir / "PM-COLD-REVIEW.json").write_text(
                json.dumps({"ticket_id": "PM-COLD-REVIEW", "pid": 999998, "pgid": 999998, "run_id": "cold-1"}),
                encoding="utf-8",
            )

            args = orch_pipeline.argparse.Namespace(repo_root=repo, version="v0.9.6", stage="PRODUCT-MANAGER")
            with (
                mock.patch.object(orch_pipeline, "find_repo_root", return_value=repo),
                mock.patch.object(orch_pipeline, "_terminate_pgid") as mock_term,
            ):
                rc = orch_pipeline.cmd_stage_stop(args)

            self.assertEqual(rc, 0)
            self.assertGreaterEqual(mock_term.call_count, 1)
            self.assertFalse((active_dir / "PM-COLD-REVIEW.json").exists())
            self.assertTrue((active_dir / "PM-COLD-REVIEW.exit.json").is_file())
            updated = json.loads((ver_dir / "pipeline-state.json").read_text(encoding="utf-8"))
            self.assertEqual(updated["status"], "stopped")
            self.assertEqual(updated["stages"]["PRODUCT-MANAGER"]["status"], "stopped")
            self.assertEqual(updated["stages"]["PM-COLD-REVIEW"]["status"], "stopped")

    def test_stage_stop_software_architect_also_stops_active_cold_review(self) -> None:
        """Stopping SOFTWARE-ARCHITECT cleanly stops an in-flight ARCHITECT-COLD-REVIEW too."""
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            ver_dir = repo / "Saved" / "Logs" / "orchestrator" / "v0.9.7"
            active_dir = repo / "Saved" / "Logs" / "orchestrator" / "active"
            ver_dir.mkdir(parents=True)
            active_dir.mkdir(parents=True)

            (ver_dir / "pipeline-state.json").write_text(
                json.dumps(
                    {
                        "version": "v0.9.7",
                        "status": "running",
                        "runner_pid": 999999,
                        "stages": {
                            "SOFTWARE-ARCHITECT": {"status": "running", "pid": None, "pgid": None},
                            "ARCHITECT-COLD-REVIEW": {"status": "running", "pid": 999997, "pgid": 999997},
                        },
                    }
                ),
                encoding="utf-8",
            )
            (active_dir / "ARCHITECT-COLD-REVIEW.json").write_text(
                json.dumps({"ticket_id": "ARCHITECT-COLD-REVIEW", "pid": 999997, "pgid": 999997, "run_id": "arch-cold-1"}),
                encoding="utf-8",
            )

            args = orch_pipeline.argparse.Namespace(repo_root=repo, version="v0.9.7", stage="SOFTWARE-ARCHITECT")
            with (
                mock.patch.object(orch_pipeline, "find_repo_root", return_value=repo),
                mock.patch.object(orch_pipeline, "_terminate_pgid") as mock_term,
            ):
                rc = orch_pipeline.cmd_stage_stop(args)

            self.assertEqual(rc, 0)
            self.assertGreaterEqual(mock_term.call_count, 1)
            self.assertFalse((active_dir / "ARCHITECT-COLD-REVIEW.json").exists())
            self.assertTrue((active_dir / "ARCHITECT-COLD-REVIEW.exit.json").is_file())
            updated = json.loads((ver_dir / "pipeline-state.json").read_text(encoding="utf-8"))
            self.assertEqual(updated["status"], "stopped")
            self.assertEqual(updated["stages"]["SOFTWARE-ARCHITECT"]["status"], "stopped")
            self.assertEqual(updated["stages"]["ARCHITECT-COLD-REVIEW"]["status"], "stopped")

    def test_user_default_models_file_precedence_below_overrides_above_builtin(self) -> None:
        """Persisted default-models.json overrides built-in ROLE_ROUTES, while per-run overrides still win."""
        with tempfile.TemporaryDirectory() as td:
            defaults_path = Path(td) / "default-models.json"
            defaults_path.write_text(
                json.dumps(
                    {
                        "roles": {
                            "pm-cold-review": {
                                "provider": "openai-codex",
                                "model": "gpt-6.3-astra",
                                "thinking": "medium",
                            },
                            "implementer": {
                                "provider": "openai-codex",
                                "model": "gpt-6.3-astra",
                                "thinking": "low",
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"WORKFLOW_DEFAULT_MODELS_FILE": str(defaults_path)}):
                # Without per-run overrides, persisted defaults apply as source="default"
                eff, _ = orch_pipeline.compute_effective_overrides("# No table\n", {})
                self.assertEqual(eff["pm-cold-review"]["provider"], "openai-codex")
                self.assertEqual(eff["pm-cold-review"]["model"], "gpt-6.3-astra")
                self.assertEqual(eff["pm-cold-review"]["thinking"], "medium")
                self.assertEqual(eff["pm-cold-review"]["source"], "default")

                # Per-run override takes precedence over persisted default
                p, m, t = orch_common.resolve_role_routing(
                    "implementer",
                    run_overrides={"implementer": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"}},
                )
                self.assertEqual((p, m, t), ("antigravity", "gemini-4-neon", "high"))

    def test_stage_auto_start_gates_handoffs_when_disabled(self) -> None:
        """When SA or Orchestrator Auto-Start is disabled, pipeline.py stops cleanly after upstream handoff."""
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "agents").mkdir(parents=True)
            (repo / "docs" / "specs" / "v0.9.8.md").write_text("# v0.9.8\n", encoding="utf-8")
            (repo / "agents" / "product-manager.md").write_text("# PM\n", encoding="utf-8")
            (repo / "agents" / "software-architect.md").write_text("# SA\n", encoding="utf-8")
            (repo / "agents" / "orchestrator.md").write_text("# Orch\n", encoding="utf-8")
            ver_dir = repo / "Saved" / "Logs" / "orchestrator" / "v0.9.8"
            ver_dir.mkdir(parents=True)

            auto_file = repo / "auto-start.json"
            auto_file.write_text(
                json.dumps({"stages": {"PRODUCT-MANAGER": False, "SOFTWARE-ARCHITECT": False, "ORCHESTRATOR": False}}),
                encoding="utf-8",
            )

            calls: list[str] = []

            def fake_run(**kwargs):
                sid = kwargs["stage_id"]
                calls.append(sid)
                lp = ver_dir / f"{sid}-{len(calls)}.log"
                lp.write_text("OK\n", encoding="utf-8")
                if kwargs.get("state_cb"):
                    kwargs["state_cb"](111, 111, str(lp), f"{sid}-{len(calls)}")
                return 0, lp

            pm_args = orch_pipeline.argparse.Namespace(
                repo_root=repo,
                version="v0.9.8",
                stage="PRODUCT-MANAGER",
                mode="start",
                branch="v0.9.8-spec",
                pr=21,
                role="product-manager",
                provider="",
                model="",
                thinking="",
                dry_run=False,
            )

            with (
                mock.patch.dict(os.environ, {"WORKFLOW_AUTO_START_FILE": str(auto_file)}),
                mock.patch.object(orch_pipeline, "find_repo_root", return_value=repo),
                mock.patch.object(orch_pipeline, "_read_spec_text_from_ref", return_value="# v0.9.8\n"),
                mock.patch.object(orch_pipeline, "_ensure_watchdog"),
                mock.patch.object(orch_pipeline, "_prepare_spec_worktree", return_value=(repo, "abc")),
                mock.patch.object(orch_pipeline, "_cleanup_spec_worktree"),
                mock.patch.object(orch_pipeline, "run_git"),
                mock.patch.object(orch_pipeline, "_run_stage_agent", side_effect=fake_run),
                mock.patch.object(orch_pipeline, "verify_pm_handoff", return_value=(True, "PASS")),
                mock.patch.object(orch_pipeline, "verify_architect_handoff", return_value=(True, "PASS")),
                mock.patch.object(orch_pipeline, "_sync_spec_worktree_to_pr", return_value=(True, "Synced")),
            ):
                rc1 = orch_pipeline.cmd_stage_start(pm_args)
                self.assertEqual(rc1, 0)
                self.assertEqual(calls, ["PM-COLD-REVIEW", "PRODUCT-MANAGER"])
                st1 = json.loads((ver_dir / "pipeline-state.json").read_text(encoding="utf-8"))
                self.assertEqual(st1["phase"], "awaiting-architect")
                self.assertEqual(st1["stages"]["PRODUCT-MANAGER"]["status"], "completed")
                self.assertEqual(st1["stages"]["SOFTWARE-ARCHITECT"]["status"], "pending")

                # Now manually start SOFTWARE-ARCHITECT with ORCHESTRATOR auto-start still OFF
                sa_args = orch_pipeline.argparse.Namespace(**{**vars(pm_args), "stage": "SOFTWARE-ARCHITECT", "role": "software-architect"})
                rc2 = orch_pipeline.cmd_stage_start(sa_args)
                self.assertEqual(rc2, 0)
                self.assertEqual(
                    calls,
                    ["PM-COLD-REVIEW", "PRODUCT-MANAGER", "SOFTWARE-ARCHITECT", "ARCHITECT-COLD-REVIEW", "SOFTWARE-ARCHITECT"],
                )
                st2 = json.loads((ver_dir / "pipeline-state.json").read_text(encoding="utf-8"))
                self.assertEqual(st2["phase"], "awaiting-orchestrator")
                # Completed PRODUCT-MANAGER must be preserved (not reset to skipped)
                self.assertEqual(st2["stages"]["PRODUCT-MANAGER"]["status"], "completed")
                self.assertEqual(st2["stages"]["SOFTWARE-ARCHITECT"]["status"], "completed")
                self.assertEqual(st2["stages"]["ORCHESTRATOR"]["status"], "pending")

    def test_sync_spec_worktree_to_pr_commits_and_pushes_updates(self) -> None:
        """_sync_spec_worktree_to_pr commits dirty changes and pushes ahead commits to origin/<branch>."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            remote = root / "origin.git"
            repo = root / "repo"
            subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
            subprocess.run(["git", "clone", "-q", str(remote), str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "v0.9.9-spec"], check=True)
            (repo / "docs").mkdir()
            (repo / "docs" / "spec.md").write_text("# v1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "initial spec"], check=True)
            subprocess.run(["git", "-C", str(repo), "push", "-q", "-u", "origin", "v0.9.9-spec"], check=True)

            # 1. Dirty uncommitted edit -> auto-committed and pushed to origin/v0.9.9-spec
            (repo / "docs" / "spec.md").write_text("# v2 cold review fix\n", encoding="utf-8")
            ok1, note1 = orch_pipeline._sync_spec_worktree_to_pr(repo, repo, "v0.9.9-spec", "apply cold review fix")
            self.assertTrue(ok1, note1)
            local_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            remote_sha = subprocess.check_output(["git", "-C", str(remote), "rev-parse", "refs/heads/v0.9.9-spec"], text=True).strip()
            self.assertEqual(local_sha, remote_sha)

            # 2. Already committed local commit (not yet pushed) -> pushed to origin/v0.9.9-spec
            (repo / "docs" / "spec.md").write_text("# v3 gate fix\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "gate fix"], check=True)
            ok2, note2 = orch_pipeline._sync_spec_worktree_to_pr(repo, repo, "v0.9.9-spec", "unused")
            self.assertTrue(ok2, note2)
            local_sha2 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            remote_sha2 = subprocess.check_output(["git", "-C", str(remote), "rev-parse", "refs/heads/v0.9.9-spec"], text=True).strip()
            self.assertEqual(local_sha2, remote_sha2)

            # 3. Clean and already pushed -> no-op success, HEAD unchanged
            ok3, note3 = orch_pipeline._sync_spec_worktree_to_pr(repo, repo, "v0.9.9-spec", "unused")
            self.assertTrue(ok3, note3)
            self.assertIn("already up to date", note3)
            self.assertEqual(
                subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip(),
                local_sha2,
            )

    def test_duplicate_stage_start_rejected_and_architect_prompt_enforces_chunked_writing(self) -> None:
        """Duplicate stage-start is rejected while a live run exists, and architect prompts enforce chunked writes."""
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "agents").mkdir(parents=True)
            (repo / "agents" / "software-architect.md").write_text("# SA\n", encoding="utf-8")
            active_dir = repo / "Saved" / "Logs" / "orchestrator" / "active"
            ver_dir = repo / "Saved" / "Logs" / "orchestrator" / "v0.9.9"
            active_dir.mkdir(parents=True)
            ver_dir.mkdir(parents=True)

            draft_prompt = orch_pipeline.build_architect_prompt(repo, "v0.9.9", "v0.9.9-spec", 21)
            self.assertIn("CHUNKED WRITING (ANTI-TRUNCATION)", draft_prompt)
            triage_prompt = orch_pipeline.build_architect_triage_prompt(
                repo, "v0.9.9", "v0.9.9-spec", 21, cold_review_findings="1. Minor fix"
            )
            self.assertIn("output token truncation", triage_prompt)

            # Active live process with PID != os.getpid() must block duplicate stage-start
            other_pid = os.getpid() + 100000
            (active_dir / "SOFTWARE-ARCHITECT.json").write_text(
                json.dumps({"ticket_id": "SOFTWARE-ARCHITECT", "pid": other_pid, "run_id": "live-1"}),
                encoding="utf-8",
            )
            args = orch_pipeline.argparse.Namespace(
                repo_root=repo,
                version="v0.9.9",
                stage="SOFTWARE-ARCHITECT",
                mode="start",
                branch="v0.9.9-spec",
                pr=21,
                role="software-architect",
                provider="",
                model="",
                thinking="",
                dry_run=False,
            )
            with (
                mock.patch.object(orch_pipeline, "find_repo_root", return_value=repo),
                mock.patch.object(orch_pipeline, "pid_alive", side_effect=lambda p: p == other_pid),
                mock.patch.object(orch_pipeline, "_run_stage_agent") as mock_run,
            ):
                rc = orch_pipeline.cmd_stage_start(args)
            self.assertEqual(rc, 2)
            mock_run.assert_not_called()

    def test_cmd_stop_terminates_active_ticket_workers_as_well_as_stages(self) -> None:
        """pipeline.py stop must stop active ticket workers (e.g. ARCH-001 Implementer) in addition to pipeline stages."""
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            ver_dir = repo / "Saved" / "Logs" / "orchestrator" / "v0.9.10"
            active_dir = repo / "Saved" / "Logs" / "orchestrator" / "active"
            ver_dir.mkdir(parents=True)
            active_dir.mkdir(parents=True)

            (ver_dir / "pipeline-state.json").write_text(
                json.dumps(
                    {
                        "version": "v0.9.10",
                        "status": "running",
                        "runner_pid": 999999,
                        "stages": {
                            "ORCHESTRATOR": {"status": "running", "pid": 999995, "pgid": 999995},
                        },
                    }
                ),
                encoding="utf-8",
            )
            (active_dir / "ORCHESTRATOR.json").write_text(
                json.dumps({"ticket_id": "ORCHESTRATOR", "pid": 999995, "pgid": 999995, "run_id": "orch-1"}),
                encoding="utf-8",
            )
            (active_dir / "ARCH-001.json").write_text(
                json.dumps({"ticket_id": "ARCH-001", "pid": 999994, "pgid": 999994, "run_id": "arch1-1"}),
                encoding="utf-8",
            )

            args = orch_pipeline.argparse.Namespace(repo_root=repo, version="v0.9.10")
            with (
                mock.patch.object(orch_pipeline, "find_repo_root", return_value=repo),
                mock.patch.object(orch_pipeline, "_terminate_pgid") as mock_term,
            ):
                rc = orch_pipeline.cmd_stop(args)

            self.assertEqual(rc, 0)
            self.assertGreaterEqual(mock_term.call_count, 2)
            self.assertFalse((active_dir / "ORCHESTRATOR.json").exists())
            self.assertFalse((active_dir / "ARCH-001.json").exists())
            self.assertTrue((active_dir / "ORCHESTRATOR.exit.json").is_file())
            self.assertTrue((active_dir / "ARCH-001.exit.json").is_file())
            arch_exit = json.loads((active_dir / "ARCH-001.exit.json").read_text(encoding="utf-8"))
            self.assertTrue(arch_exit["stopped_by_user"])

    def test_cmd_stage_reset_reverts_pre_stage_and_ticket_cleanly(self) -> None:
        """pipeline.py stage-reset clears stage/ticket logs, markers, pipeline-state entry, and isolated worktree."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

            wt_arch = root / "twom-ARCH-001"
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "v0.9.11-impl-ARCH-001", str(wt_arch)], check=True)

            ver_dir = repo / "Saved" / "Logs" / "orchestrator" / "v0.9.11"
            active_dir = repo / "Saved" / "Logs" / "orchestrator" / "active"
            (ver_dir / "prompts").mkdir(parents=True)
            (ver_dir / "briefs").mkdir(parents=True)
            active_dir.mkdir(parents=True)

            (ver_dir / "SOFTWARE-ARCHITECT-1.log").write_text("sa log", encoding="utf-8")
            (ver_dir / "ARCHITECT-COLD-REVIEW-1.log").write_text("cr log", encoding="utf-8")
            (active_dir / "SOFTWARE-ARCHITECT.exit.json").write_text("{}", encoding="utf-8")
            (active_dir / "ARCHITECT-COLD-REVIEW.exit.json").write_text("{}", encoding="utf-8")
            (ver_dir / "ARCH-001-1.log").write_text("t log", encoding="utf-8")
            (ver_dir / "briefs" / "ARCH-001.md").write_text("brief", encoding="utf-8")
            (active_dir / "ARCH-001.exit.json").write_text("{}", encoding="utf-8")

            (ver_dir / "pipeline-state.json").write_text(
                json.dumps(
                    {
                        "version": "v0.9.11",
                        "status": "failed",
                        "error": "sa failed",
                        "stages": {
                            "PRODUCT-MANAGER": {"status": "completed"},
                            "SOFTWARE-ARCHITECT": {"status": "failed", "exit_code": 1},
                            "ARCHITECT-COLD-REVIEW": {"status": "completed", "exit_code": 0},
                        },
                    }
                ),
                encoding="utf-8",
            )

            with mock.patch.object(orch_pipeline, "find_repo_root", return_value=repo):
                rc1 = orch_pipeline.cmd_stage_reset(
                    orch_pipeline.argparse.Namespace(repo_root=repo, version="v0.9.11", stage="SOFTWARE-ARCHITECT")
                )
                rc2 = orch_pipeline.cmd_stage_reset(
                    orch_pipeline.argparse.Namespace(repo_root=repo, version="v0.9.11", stage="ARCH-001")
                )

            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)
            self.assertFalse((ver_dir / "SOFTWARE-ARCHITECT-1.log").exists())
            self.assertFalse((ver_dir / "ARCHITECT-COLD-REVIEW-1.log").exists())
            self.assertFalse((ver_dir / "ARCH-001-1.log").exists())
            self.assertFalse((ver_dir / "briefs" / "ARCH-001.md").exists())
            self.assertFalse(wt_arch.exists())
            pstate = json.loads((ver_dir / "pipeline-state.json").read_text(encoding="utf-8"))
            self.assertEqual(pstate["stages"]["PRODUCT-MANAGER"]["status"], "completed")
            self.assertEqual(pstate["stages"]["SOFTWARE-ARCHITECT"]["status"], "pending")
            self.assertEqual(pstate["stages"]["ARCHITECT-COLD-REVIEW"]["status"], "pending")


class TestAntiTruncationAndRecovery(unittest.TestCase):
    def _init_git_repo(self, path: Path) -> str:
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
        (path / "README.md").write_text("base\n", encoding="utf-8")
        (path / ".gitignore").write_text("Saved/\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(path), "add", "."], check=True)
        subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "init"], check=True)
        return subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()

    def test_child_prompt_includes_anti_truncation_and_resume_rules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            (repo / ".pi" / "profiles").mkdir(parents=True)
            (repo / ".pi" / "profiles" / "technical-artist.json").write_text(
                json.dumps({"instructions": "Role instructions."}),
                encoding="utf-8",
            )
            role = orch_common.ROLE_ROUTES["technical-artist"]
            ctx1 = orch_dispatch.LaunchContext(
                repo_root=repo,
                version="v0.2.1",
                release_tier="Tier 2: Production",
                ticket_id="ARCH-012",
                role=role,
                mode="ticket",
                base_sha="abc1234",
                branch="v0.2.1-impl-ARCH-012",
                worktree=repo,
                tech_spec_rel="docs/specs/v0.2.1-technical-spec.md",
                prod_spec_rel="docs/specs/v0.2.1.md",
                brief_path=None,
                owns=["Staging/Meshes/Shuangjin/Props/"],
                shared_edits=[],
                verify_cmd="bash tools/verify-all.sh --suite art",
                gate_cmd="python3 quality-gates/run_gates.py",
                hardware_flag="DEFERRED",
                profile_name="DCC_TERRAIN",
                runtime="pi-profile",
                provider="openai-codex",
                model="gpt-6.3-astra",
                thinking="high",
                mirror_dir="",
                run_id="ARCH-012-1",
                log_path=repo / "log.txt",
                lfs_mode="auto",
                extra_instructions="",
                attempt=1,
            )
            p1 = orch_dispatch.build_child_prompt(ctx1)
            self.assertIn("ANTI-TRUNCATION OUTPUT BUDGETING", p1)
            self.assertIn("Saved/Previews/ARCH-012/", p1)
            self.assertNotIn("RESUME ATTEMPT", p1)

            ctx2 = orch_dispatch.LaunchContext(**{**ctx1.__dict__, "attempt": 2})
            p2 = orch_dispatch.build_child_prompt(ctx2)
            self.assertIn("RESUME ATTEMPT 2 PROTOCOL", p2)
            self.assertIn("WIP:", p2)

    def test_spawn_wrapper_records_output_truncated_in_exit_marker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            active = repo / "Saved" / "Logs" / "orchestrator" / "active"
            ver = repo / "Saved" / "Logs" / "orchestrator" / "v0.2.1"
            active.mkdir(parents=True)
            ver.mkdir(parents=True)
            log_path = ver / "ARCH-012-1.log"
            ctx = orch_dispatch.LaunchContext(
                repo_root=repo,
                version="v0.2.1",
                release_tier="Tier 2: Production",
                ticket_id="ARCH-012",
                role=orch_common.ROLE_ROUTES["technical-artist"],
                mode="ticket",
                base_sha="abc1234",
                branch="v0.2.1-impl-ARCH-012",
                worktree=repo,
                tech_spec_rel="docs/specs/v0.2.1-technical-spec.md",
                prod_spec_rel="",
                brief_path=None,
                owns=["a.txt"],
                shared_edits=[],
                verify_cmd="",
                gate_cmd="",
                hardware_flag="DEFERRED",
                profile_name="HEADLESS_FAST",
                runtime="pi-profile",
                provider="openai-codex",
                model="gpt-6.3-astra",
                thinking="high",
                mirror_dir="",
                run_id="ARCH-012-trunc",
                log_path=log_path,
                lfs_mode="auto",
                extra_instructions="",
                attempt=1,
            )
            fake_cmd = [
                sys.executable,
                "-c",
                "import sys; print('Response was truncated: the model reached its output token limit.'); sys.exit(1)",
            ]
            with mock.patch.object(orch_dispatch, "build_dispatch_command", return_value=fake_cmd):
                orch_dispatch._spawn_detached_child(ctx, "hello")

            exit_marker = active / "ARCH-012.exit.json"
            deadline = time.monotonic() + 10.0
            while not exit_marker.is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(exit_marker.is_file(), "Exit marker should be written by wrapper")
            data = json.loads(exit_marker.read_text(encoding="utf-8"))
            self.assertEqual(data["exit_code"], 1)
            self.assertTrue(data["output_truncated"])
            self.assertEqual(data["exit_reason"], "output_token_limit")

    def test_audit_truncated_safeguards_pass_only_after_clean_non_wip_commit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            base_sha = self._init_git_repo(repo)
            active = repo / "Saved" / "Logs" / "orchestrator" / "active"
            ver = repo / "Saved" / "Logs" / "orchestrator" / "v0.2.1"
            active.mkdir(parents=True)
            ver.mkdir(parents=True)

            # 1. Authoring ticket with clean non-WIP commit + report + strict Owns + truncated exit 1 -> PASS with warning
            (repo / "owned.txt").write_text("done\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "owned.txt"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "ARCH-012: complete work"], check=True)
            log_ok = ver / "ARCH-012.log"
            log_ok.write_text(
                "Response was truncated: the model reached its output token limit.\n"
                "## ARCH-012 Completion Report\nOwnership Audit: 1/1 in bounds.\n",
                encoding="utf-8",
            )
            orch_common.atomic_write_json(
                active / "ARCH-012.exit.json",
                {
                    "run_id": "r1",
                    "exit_code": 1,
                    "log_file": str(log_ok),
                    "output_truncated": True,
                    "exit_reason": "output_token_limit",
                },
            )
            res_ok = orch_audit.run_ticket_audit(
                orch_audit.AuditConfig(
                    repo_root=repo,
                    worktree=repo,
                    base_sha=base_sha,
                    ticket_id="ARCH-012",
                    role_key="technical-artist",
                    owns=["owned.txt"],
                    shared_edits=[],
                    log_file=log_ok,
                    run_gates=False,
                )
            )
            self.assertTrue(res_ok.passed, f"Expected pass with warning, got failures={res_ok.failures}")
            self.assertTrue(res_ok.checks["transcript"]["truncated_after_clean_commit"])
            self.assertTrue(any("Output token limit reached" in w for w in res_ok.warnings))

            # 2. Same commit, but read-only art-reviewer role -> MUST FAIL (never waive truncated review verdicts)
            res_review = orch_audit.run_ticket_audit(
                orch_audit.AuditConfig(
                    repo_root=repo,
                    worktree=repo,
                    base_sha=subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip(),
                    ticket_id="ARCH-012",
                    role_key="art-reviewer",
                    owns=[],
                    shared_edits=[],
                    log_file=log_ok,
                    run_gates=False,
                )
            )
            self.assertFalse(res_review.passed)
            self.assertTrue(any("OUTPUT_TOKEN_LIMIT_INCOMPLETE" in f for f in res_review.failures))

            # 3. Missing completion report on truncated exit -> MUST FAIL
            log_norep = ver / "ARCH-006.log"
            log_norep.write_text("Response was truncated: the model reached its output token limit.\n", encoding="utf-8")
            orch_common.atomic_write_json(
                active / "ARCH-006.exit.json",
                {"run_id": "r2", "exit_code": 1, "log_file": str(log_norep), "output_truncated": True},
            )
            res_norep = orch_audit.run_ticket_audit(
                orch_audit.AuditConfig(
                    repo_root=repo,
                    worktree=repo,
                    base_sha=base_sha,
                    ticket_id="ARCH-006",
                    role_key="technical-artist",
                    owns=["owned.txt"],
                    shared_edits=[],
                    log_file=log_norep,
                    run_gates=False,
                )
            )
            self.assertFalse(res_norep.passed)
            self.assertTrue(any("OUTPUT_TOKEN_LIMIT_INCOMPLETE" in f for f in res_norep.failures))

            # 4. Non-truncation exit_code=1 -> MUST STILL FAIL even with clean commit + report
            log_err = ver / "ARCH-099.log"
            log_err.write_text("## ARCH-099 Completion Report\nAssertionError: test failed\n", encoding="utf-8")
            orch_common.atomic_write_json(
                active / "ARCH-099.exit.json",
                {"run_id": "r3", "exit_code": 1, "log_file": str(log_err), "output_truncated": False},
            )
            res_err = orch_audit.run_ticket_audit(
                orch_audit.AuditConfig(
                    repo_root=repo,
                    worktree=repo,
                    base_sha=base_sha,
                    ticket_id="ARCH-099",
                    role_key="technical-artist",
                    owns=["owned.txt"],
                    shared_edits=[],
                    log_file=log_err,
                    run_gates=False,
                )
            )
            self.assertFalse(res_err.passed)
            self.assertTrue(any("Non-zero child exit code: 1" in f for f in res_err.failures))

            # 5. WIP checkpoint tip commit -> MUST FAIL audit even with exit_code=0 or truncated exit_code=1
            (repo / "owned.txt").write_text("partial\n", encoding="utf-8")
            rc_wip, wip_info = orch_dispatch.checkpoint_wip_worktree(
                repo, "ARCH-012", owns=["owned.txt"], reason="output token limit"
            )
            self.assertEqual(rc_wip, 0)
            self.assertTrue(wip_info["committed"])
            self.assertTrue(wip_info["message"].startswith("WIP: ARCH-012"))

            res_wip = orch_audit.run_ticket_audit(
                orch_audit.AuditConfig(
                    repo_root=repo,
                    worktree=repo,
                    base_sha=base_sha,
                    ticket_id="ARCH-012",
                    role_key="technical-artist",
                    owns=["owned.txt"],
                    shared_edits=[],
                    log_file=log_ok,
                    run_gates=False,
                )
            )
            self.assertFalse(res_wip.passed)
            self.assertTrue(any("WIP checkpoint commit" in f for f in res_wip.failures))

            # 6. checkpoint-wip MUST refuse out-of-bounds dirty files
            (repo / "unowned.txt").write_text("oops\n", encoding="utf-8")
            rc_oob, oob_info = orch_dispatch.checkpoint_wip_worktree(
                repo, "ARCH-012", owns=["owned.txt"]
            )
            self.assertEqual(rc_oob, 1)
            self.assertFalse(oob_info["committed"])
            self.assertIn("out_of_bounds:unowned.txt", oob_info["violations"])

    def test_pm_auto_handoff_to_sa_when_pr_has_only_technical_spec(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "tech-debt-repo"
            specs_dir = repo / "docs" / "specs"
            specs_dir.mkdir(parents=True)
            # Only technical-spec exists (no v0.9.1.md product spec) -> technical-debt PR
            (specs_dir / "v0.9.1-technical-spec.md").write_text(
                "# Technical Spec v0.9.1\n\n## Implementation Tickets\n",
                encoding="utf-8",
            )
            called_stages: list[str] = []

            def fake_run_stage_agent(**kwargs):
                called_stages.append(str(kwargs["stage_id"]))
                log_p = repo / "Saved" / "Logs" / "orchestrator" / "v0.9.1" / f"{kwargs['stage_id']}.log"
                log_p.parent.mkdir(parents=True, exist_ok=True)
                log_p.write_text("ok\n", encoding="utf-8")
                return 0, log_p

            with (
                mock.patch.object(orch_pipeline, "find_repo_root", return_value=repo),
                mock.patch.object(orch_pipeline, "_ensure_watchdog"),
                mock.patch.object(orch_pipeline, "_prepare_spec_worktree", return_value=(repo, "abc123")),
                mock.patch.object(orch_pipeline, "_cleanup_spec_worktree"),
                mock.patch.object(orch_pipeline, "_run_stage_agent", side_effect=fake_run_stage_agent),
                mock.patch.object(orch_pipeline, "verify_architect_handoff", return_value=(True, "ok")),
                mock.patch.object(orch_pipeline, "_sync_spec_worktree_to_pr", return_value=(True, "pushed")),
                mock.patch.object(
                    orch_pipeline,
                    "load_stage_auto_start",
                    return_value={"SOFTWARE-ARCHITECT": False, "ORCHESTRATOR": False},
                ),
            ):
                rc = orch_pipeline.main(
                    [
                        "run",
                        "--repo-root",
                        str(repo),
                        "--version",
                        "v0.9.1",
                        "--branch",
                        "v0.9.1-spec",
                        "--pr",
                        "42",
                    ]
                )

            self.assertEqual(rc, 0)
            # PM-COLD-REVIEW and PRODUCT-MANAGER must NOT run; SA runs immediately even with SA auto-start False
            self.assertNotIn("PM-COLD-REVIEW", called_stages)
            self.assertNotIn("PRODUCT-MANAGER", called_stages)
            self.assertIn("SOFTWARE-ARCHITECT", called_stages)

            state = json.loads(orch_pipeline.pipeline_state_path(repo, "v0.9.1").read_text(encoding="utf-8"))
            self.assertEqual(state["stages"]["PRODUCT-MANAGER"]["status"], "completed")
            self.assertTrue(state["stages"]["PRODUCT-MANAGER"].get("skipped_tech_debt"))
            self.assertEqual(state["stages"]["PM-COLD-REVIEW"]["status"], "skipped")
            self.assertEqual(state["stages"]["SOFTWARE-ARCHITECT"]["status"], "completed")

    def test_locate_tech_spec_from_git_refs_stage1_gates_and_dedicated_release_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare = root / "origin.git"
            repo = root / "repo"
            subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            (repo / "quality-gates").mkdir(parents=True)
            gate_args_log = root / "gate_args.json"
            (repo / "quality-gates" / "run_gates.py").write_text(
                f"import json, sys\nfrom pathlib import Path\nPath({str(gate_args_log)!r}).write_text(json.dumps(sys.argv[1:]))\n"
                "print('## Gate: Code Quality\\n**Decision:** **PASS**')\nsys.exit(0)\n",
                encoding="utf-8",
            )
            (repo / "agents").mkdir()
            (repo / "agents" / "orchestrator.md").write_text("# orch\n", encoding="utf-8")
            (repo / "README.md").write_text("# repo\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
            subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)
            subprocess.run(["git", "-C", str(repo), "push", "-q", "-u", "origin", "main"], check=True)

            # Commit technical spec ONLY on origin/v0.9.5-spec, then return repo_root to main & delete local spec branch
            subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "v0.9.5-spec"], check=True)
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "v0.9.5-technical-spec.md").write_text(
                "# Tech Spec v0.9.5\n\n## Implementation Tickets\n"
                "| ID | Title | Owner | Scope and contract | Depends On | ACs | Checks |\n"
                "|---|---|---|---|---|---|---|\n"
                "| ARCH-001 | Core | Implementer | **Owns:** `src/a.txt` | None | AC-1 | T-1 |\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "spec"], check=True)
            subprocess.run(["git", "-C", str(repo), "push", "-q", "-u", "origin", "v0.9.5-spec"], check=True)
            subprocess.run(["git", "-C", str(repo), "checkout", "-q", "main"], check=True)
            subprocess.run(["git", "-C", str(repo), "branch", "-D", "v0.9.5-spec"], check=True)

            # 1. _locate_tech_spec materializes from origin/v0.9.5-spec even when repo_root is on main
            found_spec = orch_pipeline._locate_tech_spec(repo, "v0.9.5")
            self.assertIsNotNone(found_spec)
            self.assertTrue(found_spec.is_file())

            # 2. STAGE1-GATES executes run_gates.py with all 4 Stage 1 gates and writes active/STAGE1-GATES.exit.json
            subprocess.run(["git", "-C", str(repo), "branch", "v0.9.5-impl", "HEAD"], check=True)
            rc_s1 = orch_pipeline.main(
                ["stage-start", "--repo-root", str(repo), "--version", "v0.9.5", "--stage", "STAGE1-GATES", "--mode", "start"]
            )
            self.assertEqual(rc_s1, 0)
            gate_argv = json.loads(gate_args_log.read_text(encoding="utf-8"))
            for g in ("code-quality", "correctness-maintainability", "security-privacy", "art-quality"):
                self.assertIn(g, gate_argv)
            active_dir = orch_common.orchestrator_runtime_dir(repo) / "active"
            self.assertFalse((active_dir / "STAGE1-GATES.json").exists())
            self.assertTrue((active_dir / "STAGE1-GATES.exit.json").is_file())

            # 3. RELEASE-LOCK uses dedicated RELEASE-LOCK stage (not ORCHESTRATOR rerun) and normalizes branch="main"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_rel = orch_pipeline.main(
                    [
                        "stage-start",
                        "--repo-root",
                        str(repo),
                        "--version",
                        "v0.9.5",
                        "--stage",
                        "RELEASE-LOCK",
                        "--mode",
                        "start",
                        "--branch",
                        "main",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc_rel, 0)
            rel_payload = json.loads(buf.getvalue())
            self.assertEqual(rel_payload["stage"], "RELEASE-LOCK")
            self.assertEqual(rel_payload["branch"], "v0.9.5-spec")

    def test_checkpoint_wip_cli_with_spec_resume_worktree_and_visual_review_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            (repo / "docs" / "specs").mkdir(parents=True)
            spec_p = repo / "docs" / "specs" / "v0.9.6-technical-spec.md"
            spec_p.write_text(
                "# Tech Spec v0.9.6\n\n## Implementation Tickets\n"
                "| ID | Title | Owner | Scope and contract | Depends On | ACs | Checks |\n"
                "|---|---|---|---|---|---|---|\n"
                "| ARCH-001 | Core | Implementer | **Owns:** `src/a.txt` | None | AC-1 | T-1 |\n",
                encoding="utf-8",
            )
            (repo / "src").mkdir()
            (repo / "src" / "a.txt").write_text("v1\n", encoding="utf-8")
            (repo / "outside.txt").write_text("secret\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
            base_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], stdout=subprocess.PIPE, text=True, check=True).stdout.strip()

            # 1. checkpoint-wip CLI with --spec works cleanly without AttributeError
            (repo / "src" / "a.txt").write_text("v2 wip\n", encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_wip = orch_dispatch.main(
                    [
                        "checkpoint-wip",
                        "--repo-root",
                        str(repo),
                        "--worktree",
                        str(repo),
                        "--ticket",
                        "ARCH-001",
                        "--spec",
                        str(spec_p),
                    ]
                )
            self.assertEqual(rc_wip, 0)
            wip_res = json.loads(buf.getvalue())
            self.assertTrue(wip_res["committed"])
            self.assertIn("WIP: ARCH-001", wip_res["message"])

            # 2. Out-of-bounds rename (outside.txt -> src/a.txt) must be rejected by checkpoint_wip_worktree
            subprocess.run(["git", "-C", str(repo), "mv", "-f", "outside.txt", "src/a.txt"], check=True)
            rc_oob, oob_res = orch_dispatch.checkpoint_wip_worktree(repo, "ARCH-001", owns=["src/a.txt"])
            self.assertEqual(rc_oob, 1)
            self.assertTrue(any("outside.txt" in v for v in oob_res.get("violations", [])))
            subprocess.run(["git", "-C", str(repo), "reset", "--hard", "HEAD"], check=True)

            # 3. create_isolated_worktree with attempt=2 reuses existing worktree & cleans stale lock
            wt_p = root / "twom-ARCH-001"
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "v0.9.6-impl-ARCH-001", str(wt_p), base_sha], check=True)
            gitdir = orch_common.resolve_gitdir(wt_p)
            (gitdir / "index.lock").write_text("stale", encoding="utf-8")
            ctx = orch_dispatch.LaunchContext(
                repo_root=repo,
                version="v0.9.6",
                ticket_id="ARCH-001",
                run_id="ARCH-001-r2",
                mode="ticket",
                role=orch_common.ROLE_ROUTES["implementer"],
                branch="v0.9.6-impl-ARCH-001",
                base_sha=base_sha,
                worktree=wt_p,
                lfs_mode="selective",
                profile_name="HEADLESS_FAST",
                hardware_flag="DEFERRED",
                owns=["src/a.txt"],
                shared_edits=[],
                brief_path=None,
                log_path=root / "a.log",
                verify_cmd="",
                gate_cmd="",
                runtime="pi-profile",
                provider="antigravity",
                model="gemini-4-hydrogen",
                thinking="high",
                mirror_dir="",
                attempt=2,
                release_tier="Tier 1",
                tech_spec_rel="docs/specs/v0.9.6-technical-spec.md",
                prod_spec_rel="",
                extra_instructions="",
            )
            orch_dispatch.create_isolated_worktree(ctx)
            self.assertFalse((gitdir / "index.lock").exists())

            # 4. REVIEW-DESIGN (visual-review) defaults to non-empty owns & READ_ONLY_REVIEW profile
            rd_owns = orch_dispatch._default_owns("visual-review", None, version="v0.9.6")
            self.assertIn("tests/playtest/v0.9.6-visual-review.md", rd_owns)
            self.assertTrue(any("baselines/v0.9.6" in p for p in rd_owns))

    def test_watchdog_fs_skip_fatal_patterns_targeted_kill_and_exit_marker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            orch_dir = repo / "Saved" / "Logs" / "orchestrator"
            (orch_dir / "active").mkdir(parents=True)
            (repo / "src").mkdir()
            (repo / "src" / "main.cpp").write_text("// ok\n", encoding="utf-8")

            # 1. walk_fs_signature skips Saved/Logs/orchestrator so watchdog writes don't reset idle_sec
            sig1 = orch_wd.walk_fs_signature(repo, None, skip_paths={orch_dir})
            time.sleep(0.02)
            (orch_dir / "status.json").write_text('{"seq": 1}\n', encoding="utf-8")
            (orch_dir / "health.log").write_text("TICK seq=1\n" * 10, encoding="utf-8")
            sig2 = orch_wd.walk_fs_signature(repo, None, skip_paths={orch_dir})
            self.assertEqual(sig1[:2], sig2[:2])

            # 2. FATAL_PATTERNS do not false-trigger on bare 401/403/429 numbers, but match HTTP/error status lines
            by_name = {name: rx for name, rx, _ in orch_wd.FATAL_PATTERNS}
            self.assertIsNone(by_name["AUTH_FAILURE"].search("Compiled Actor.cpp line 401 (403 warnings)"))
            self.assertIsNone(by_name["QUOTA_429"].search("Vertex count: 429 triangles"))
            self.assertIsNotNone(by_name["AUTH_FAILURE"].search("HTTP 401 Unauthorized"))
            self.assertIsNotNone(by_name["QUOTA_429"].search("status=429 RESOURCE_EXHAUSTED"))

            # 3. _targeted_win_kill excludes PowerShell $PID from matching itself
            captured_cmds: list[list[str]] = []
            wd = orch_wd.WatchdogDaemon(repo, interval_sec=30, hung_bridge_sec=120)
            with (
                mock.patch.object(orch_wd.shutil, "which", return_value="/usr/bin/powershell.exe"),
                mock.patch.object(
                    orch_wd.subprocess,
                    "run",
                    side_effect=lambda cmd, **kw: (captured_cmds.append(cmd), subprocess.CompletedProcess(cmd, 0, "1\n", ""))[1],
                ),
            ):
                self.assertTrue(wd._targeted_win_kill("ARCH-001", ["twom-ARCH-001"]))
            self.assertIn("$_.ProcessId -ne $PID", captured_cmds[0][-1])

            # 4. _terminate_ticket writes atomic .exit.json with termination_reason & appends exit footer to log
            log_p = orch_dir / "v0.9.7" / "ARCH-001-20261214.log"
            log_p.parent.mkdir(parents=True)
            log_p.write_text("=== ORCHESTRATOR CHILD DISPATCH ===\nTicket ID: ARCH-001\n", encoding="utf-8")
            meta_p = orch_dir / "active" / "ARCH-001.json"
            meta = {"ticket_id": "ARCH-001", "run_id": "r-stall", "pid": 0, "pgid": 0, "log_file": str(log_p)}
            meta_p.write_text(json.dumps(meta), encoding="utf-8")
            req = orch_wd.TeardownRequest(
                reason="STALL_TIMEOUT",
                meta=meta,
                meta_path=meta_p,
                tstate={"last_progress_epoch": time.time(), "last_fs_epoch": time.time()},
                tree={},
                win_grouped={"ue": [], "dcc": [], "crash": []},
                active_metas=[meta],
            )
            wd._terminate_ticket(req)
            self.assertFalse(meta_p.exists())
            em = json.loads((orch_dir / "active" / "ARCH-001.exit.json").read_text(encoding="utf-8"))
            self.assertEqual(em["exit_code"], -15)
            self.assertEqual(em["termination_reason"], "stall_timeout")
            self.assertIn("=== ORCHESTRATOR CHILD EXIT code=-15", log_p.read_text(encoding="utf-8"))

    def test_stage_reset_cold_review_persists_version_scoped_stop_and_clean_env(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            orch_dir = repo / "Saved" / "Logs" / "orchestrator"
            (orch_dir / "active").mkdir(parents=True)
            (orch_dir / "v0.9.8").mkdir(parents=True)
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)

            # 1. stage-reset PM-COLD-REVIEW persists pending to pipeline-state.json
            sp = orch_pipeline.pipeline_state_path(repo, "v0.9.8")
            sp.write_text(
                json.dumps(
                    {
                        "version": "v0.9.8",
                        "status": "completed",
                        "stages": {
                            "PRODUCT-MANAGER": {"status": "completed"},
                            "PM-COLD-REVIEW": {"status": "completed", "exit_code": 0},
                        },
                    }
                ),
                encoding="utf-8",
            )
            rc_rst = orch_pipeline.main(
                ["stage-reset", "--repo-root", str(repo), "--version", "v0.9.8", "--stage", "PM-COLD-REVIEW"]
            )
            self.assertEqual(rc_rst, 0)
            after = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(after["stages"]["PM-COLD-REVIEW"]["status"], "pending")

            # 2. cmd_stop --version v0.9.8 does NOT kill active v0.9.7 worker
            (orch_dir / "active" / "ARCH-001.json").write_text(
                json.dumps({"ticket_id": "ARCH-001", "version": "v0.9.7", "branch": "v0.9.7-impl-ARCH-001", "pid": os.getpid()}),
                encoding="utf-8",
            )
            (orch_dir / "active" / "ARCH-002.json").write_text(
                json.dumps({"ticket_id": "ARCH-002", "version": "v0.9.8", "branch": "v0.9.8-impl-ARCH-002", "pid": 999991}),
                encoding="utf-8",
            )
            with mock.patch.object(orch_pipeline, "_terminate_pgid"):
                orch_pipeline.main(["stop", "--repo-root", str(repo), "--version", "v0.9.8"])
            self.assertTrue((orch_dir / "active" / "ARCH-001.json").is_file(), "v0.9.7 worker must survive v0.9.8 stop")
            self.assertFalse((orch_dir / "active" / "ARCH-002.json").exists(), "v0.9.8 worker must be stopped")

            # 3. load_run_overrides filters source="default" entries & _load_active_metas ignores completed exit markers
            (orch_dir / "v0.9.8" / "run-overrides.json").write_text(
                json.dumps(
                    {
                        "roles": {
                            "orchestrator": {"provider": "openai-codex", "model": "stale-def", "thinking": "low"},
                            "implementer": {"provider": "openai-codex", "model": "gpt-6.3-astra", "thinking": "high"},
                        },
                        "sources": {"orchestrator": "default", "implementer": "custom"},
                    }
                ),
                encoding="utf-8",
            )
            ov = orch_common.load_run_overrides(repo, "v0.9.8")
            self.assertNotIn("orchestrator", ov)
            self.assertIn("implementer", ov)

            (orch_dir / "active" / "ARCH-001.exit.json").write_text(
                json.dumps({"run_id": "", "exit_code": 0}),
                encoding="utf-8",
            )
            (orch_dir / "active" / "ARCH-003.json").write_text(
                json.dumps({"ticket_id": "ARCH-003", "run_id": "done-r1", "pid": os.getpid()}),
                encoding="utf-8",
            )
            (orch_dir / "active" / "ARCH-003.exit.json").write_text(
                json.dumps({"run_id": "done-r1", "exit_code": 0}),
                encoding="utf-8",
            )
            live_metas = orch_dispatch._load_active_metas(repo)
            self.assertNotIn("ARCH-003", [m["ticket_id"] for m in live_metas])

            # 4. clean_pi_child_env strips ephemeral pi-profile & ACP vars
            cleaned = orch_common.clean_pi_child_env(
                {
                    "PATH": "/tmp/pi-user/.pi-profile-switch/instances/abc:/usr/bin",
                    "PI_SESSION_ID": "ephemeral",
                    "PI_CODING_AGENT_DIR": "/tmp/inst",
                    "ANTIGRAVITY_ACP_MODE": "auto",
                    "HOME": "/tmp/pi-user",
                }
            )
            self.assertNotIn("PI_SESSION_ID", cleaned)
            self.assertNotIn("PI_CODING_AGENT_DIR", cleaned)
            self.assertNotIn("ANTIGRAVITY_ACP_MODE", cleaned)
            self.assertEqual(cleaned["PATH"], "/usr/bin")

    def test_fs_walk_timeout_suppresses_livelock_and_run_id_resets_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "Saved" / "Logs" / "orchestrator" / "active").mkdir(parents=True)
            daemon = orch_wd.WatchdogDaemon(repo_root=repo, interval_sec=30)

            # 1. Changing run_id resets stale per-ticket state (e.g. last_fs_epoch from attempt 1)
            s1 = daemon._init_ticket_state("ARCH-006", now=1000.0, run_id="run-1")
            s1["last_fs_epoch"] = 100.0
            s2 = daemon._init_ticket_state("ARCH-006", now=2000.0, run_id="run-2")
            self.assertEqual(s2["run_id"], "run-2")
            self.assertEqual(s2["last_fs_epoch"], 2000.0)

            # 2. When fs_walk times out, LIVELOCK_NO_FS_PROGRESS must NOT fire
            s2["last_fs_epoch"] = 0.0
            s2["last_progress_epoch"] = 2500.0
            s2["fs_probe_timed_out"] = True
            ctx = orch_wd.TicketEvalContext(
                now=2600.0,
                meta={
                    "ticket_id": "ARCH-006",
                    "dispatch_epoch": 1000.0,
                    "stall_sec": 600,
                    "max_wall_sec": 3600,
                    "is_authoring": True,
                },
                meta_path=repo / "Saved" / "Logs" / "orchestrator" / "active" / "ARCH-006.json",
                all_procs={},
                win_grouped={},
                win_probe_ok=True,
                active_metas=[],
            )
            self.assertIsNone(daemon._check_breach_reason(ctx, s2, log_size=1024))

            # 3. Once fs_walk succeeds again, LIVELOCK_NO_FS_PROGRESS fires normally
            s2["fs_probe_timed_out"] = False
            self.assertEqual(daemon._check_breach_reason(ctx, s2, log_size=1024), "LIVELOCK_NO_FS_PROGRESS")

    def test_orchestrator_supervisor_stays_awake_while_children_active(self) -> None:
        self.assertIn("ORCHESTRATOR", orch_common.WATCHDOG_PROFILES)
        self.assertGreaterEqual(orch_common.WATCHDOG_PROFILES["ORCHESTRATOR"].max_wall_sec, 86400)

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "Saved" / "Logs" / "orchestrator" / "active").mkdir(parents=True)
            daemon = orch_wd.WatchdogDaemon(repo_root=repo, interval_sec=30)
            tstate = daemon._init_ticket_state("ORCHESTRATOR", now=1000.0, run_id="orch-1")
            tstate["last_progress_epoch"] = 1000.0

            orch_meta = {
                "ticket_id": "ORCHESTRATOR",
                "version": "v0.2.2",
                "pid": 100,
                "dispatch_epoch": 1000.0,
                "stall_sec": 1200,
                "max_wall_sec": 14400,
                "is_authoring": False,
                "is_supervisor": True,
            }
            child_meta = {"ticket_id": "ARCH-008", "version": "v0.2.2", "pid": 200}
            ctx_with_child = orch_wd.TicketEvalContext(
                now=20000.0,  # past both stall_sec and max_wall_sec
                meta=orch_meta,
                meta_path=repo / "Saved" / "Logs" / "orchestrator" / "active" / "ORCHESTRATOR.json",
                all_procs={100: {"state": "S"}, 200: {"state": "S"}},
                win_grouped={},
                win_probe_ok=True,
                active_metas=[orch_meta, child_meta],
            )
            self.assertTrue(daemon._has_active_children(ctx_with_child))
            self.assertIsNone(daemon._check_breach_reason(ctx_with_child, tstate, log_size=1024, has_active_children=True))
            # Log flood still fires even with active children
            self.assertEqual(
                daemon._check_breach_reason(ctx_with_child, tstate, log_size=orch_wd.MAX_LOG_BYTES_DEFAULT + 1, has_active_children=True),
                "LIVELOCK_LOG_FLOOD",
            )

            # With no active children in same version, normal breach rules apply
            ctx_no_child = orch_wd.TicketEvalContext(
                now=20000.0,
                meta=orch_meta,
                meta_path=repo / "Saved" / "Logs" / "orchestrator" / "active" / "ORCHESTRATOR.json",
                all_procs={100: {"state": "S"}},
                win_grouped={},
                win_probe_ok=True,
                active_metas=[orch_meta],
            )
            self.assertFalse(daemon._has_active_children(ctx_no_child))
            self.assertEqual(daemon._check_breach_reason(ctx_no_child, tstate, log_size=1024, has_active_children=False), "LIVELOCK_MAX_WALL")

    def test_run_git_disables_optional_locks_for_readonly_subcommands(self) -> None:
        captured: list[tuple[list[str], dict[str, str] | None]] = []

        def fake_run(cmd, *args, **kwargs):
            captured.append((list(cmd), kwargs.get("env")))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(orch_common.subprocess, "run", side_effect=fake_run):
            orch_common.run_git(Path("/tmp/repo"), ["status", "--short"], timeout=10)
            orch_common.run_git(Path("/tmp/repo"), ["merge", "--no-ff", "feat"], timeout=60)

        self.assertEqual(len(captured), 2)
        status_cmd, status_env = captured[0]
        self.assertEqual(status_cmd, ["git", "--no-optional-locks", "-C", "/tmp/repo", "status", "--short"])
        self.assertIsNotNone(status_env)
        assert status_env is not None
        self.assertEqual(status_env.get("GIT_OPTIONAL_LOCKS"), "0")

        merge_cmd, merge_env = captured[1]
        self.assertEqual(merge_cmd, ["git", "-C", "/tmp/repo", "merge", "--no-ff", "feat"])
        self.assertIsNone(merge_env)

    def test_dispatch_caused_by_persists_to_log_header_and_active_meta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / "Saved" / "Logs" / "orchestrator" / "v0.9.0").mkdir(parents=True)
            (repo / "Saved" / "Logs" / "orchestrator" / "active").mkdir(parents=True)
            log_path = repo / "Saved" / "Logs" / "orchestrator" / "v0.9.0" / "REM0-TA-SYNC-20261214-231913.log"

            parser = orch_dispatch.argparse.ArgumentParser()
            sub = parser.add_subparsers(dest="command")
            orch_dispatch._add_launch_parser(sub)
            ns1 = parser.parse_args(["launch", "--spec", "spec.md", "--ticket", "REM0-TA-SYNC", "--caused-by", "ARCH-007"])
            self.assertEqual(ns1.caused_by, "ARCH-007")
            ns2 = parser.parse_args(["launch", "--spec", "spec.md", "--ticket", "REM1-TA", "--attached-to", "REVIEW-ART"])
            self.assertEqual(ns2.caused_by, "REVIEW-ART")

            ctx = orch_dispatch.LaunchContext(
                repo_root=repo,
                ticket_id="REM0-TA-SYNC",
                run_id="REM0-TA-SYNC-1",
                version="v0.9.0",
                role=orch_common.ROLE_ROUTES["technical-artist"],
                mode="ticket",
                base_sha="abc1234",
                branch="v0.9.0-impl-REM0-TA-SYNC",
                worktree=repo,
                profile_name="DCC_TERRAIN",
                hardware_flag="DEFERRED",
                owns=["Staging/Terrain/"],
                shared_edits=[],
                lfs_mode="full",
                brief_path=None,
                log_path=log_path,
                verify_cmd="",
                gate_cmd="",
                runtime="pi-profile",
                provider="openai-codex",
                model="gpt-6.3-astra",
                thinking="high",
                mirror_dir="",
                attempt=1,
                release_tier="Tier 2: Production",
                tech_spec_rel="docs/specs/v0.9.0-technical-spec.md",
                prod_spec_rel="",
                extra_instructions="",
                caused_by="ARCH-007",
            )
            orch_dispatch._write_log_header(ctx, "pi-profile technical-artist")
            header_txt = log_path.read_text(encoding="utf-8")
            self.assertIn("Caused By:    ARCH-007", header_txt)

            meta_path = orch_dispatch._register_with_watchdog(ctx, pid=12345, pgid=12345, start_ticks=1)
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(meta["caused_by"], "ARCH-007")
            self.assertEqual(meta["attached_to"], "ARCH-007")
            self.assertTrue(meta["usage_file"].endswith(f"{ctx.run_id}.usage.json"))

    def test_usage_stream_captures_tokens_and_promotes_silent_executor_errors(self) -> None:
        import usage_stream

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_ok = root / "ok.log"
            usage_ok = root / "ok.usage.json"
            fake_json_py = (
                "import json; "
                "print(json.dumps({'type':'turn_start'})); "
                "print(json.dumps({'type':'tool_execution_start','toolName':'bash','args':{'command':'echo hi'}})); "
                "print(json.dumps({'type':'message_end','message':{'role':'assistant','provider':'antigravity','model':'gemini-4-hydrogen',"
                "'stopReason':'stop','content':[{'type':'text','text':'### Completion Report\\n- Status: PASS'}],"
                "'usage':{'input':1200,'output':300,'cacheRead':4800,'cacheWrite':0,'totalTokens':6300,'cost':{'total':0.015}}}}));"
            )
            res = usage_stream.run_streaming_agent(
                [sys.executable, "-c", fake_json_py],
                cwd=root,
                env=dict(os.environ),
                log_path=log_ok,
                usage_path=usage_ok,
                ticket_id="ARCH-001",
                run_id="ARCH-001-r1",
                provider="antigravity",
                model="gemini-4-hydrogen",
                thinking="high",
            )
            self.assertEqual(res["exit_code"], 0)
            u = json.loads(usage_ok.read_text(encoding="utf-8"))
            self.assertEqual(u["total_tokens"], 6300)
            self.assertEqual(u["cache_read"], 4800)
            self.assertEqual(u["tool_calls"], 1)
            self.assertFalse(u["wasted"])
            self.assertIn("### Completion Report", log_ok.read_text(encoding="utf-8"))

            # Silent rc=0 mediaresolve budget error must be promoted to exit_code=1 + media_budget_exceeded
            log_err = root / "err.log"
            usage_err = root / "err.usage.json"
            fake_err_py = "print('⚠ agent executor error: resolving message[129] media: mediaresolve: request inline media budget exceeded')"
            res_err = usage_stream.run_streaming_agent(
                [sys.executable, "-c", fake_err_py],
                cwd=root,
                env=dict(os.environ),
                log_path=log_err,
                usage_path=usage_err,
                ticket_id="REVIEW-ART",
                run_id="REVIEW-ART-r1",
                provider="antigravity",
                model="gemini-4-neon",
                thinking="high",
            )
            self.assertEqual(res_err["exit_code"], 1)
            self.assertEqual(res_err["exit_reason"], "media_budget_exceeded")
            self.assertTrue(json.loads(usage_err.read_text(encoding="utf-8"))["wasted"])

    def test_watchdog_soft_wall_extension_usage_heartbeat_and_skip_dirs(self) -> None:
        self.assertTrue({".pi", "node_modules", "Binaries", "Intermediate"}.issubset(orch_wd.FS_SKIP_DIRS))
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / "Saved" / "Logs" / "orchestrator" / "active").mkdir(parents=True)
            daemon = orch_wd.WatchdogDaemon(repo, interval_sec=30)
            meta = {
                "ticket_id": "ARCH-010",
                "version": "v0.2.2",
                "run_id": "ARCH-010-r1",
                "pid": 100,
                "dispatch_epoch": 1000.0,
                "stall_sec": 900,
                "max_wall_sec": 7200,
                "is_authoring": True,
            }
            ctx = orch_wd.TicketEvalContext(
                now=8250.0,  # 7250s elapsed (> 7200s max_wall_sec)
                meta=meta,
                meta_path=repo / "Saved" / "Logs" / "orchestrator" / "active" / "ARCH-010.json",
                all_procs={100: {"state": "S"}},
                win_grouped={},
                win_probe_ok=True,
                active_metas=[meta],
            )
            tstate = daemon._init_ticket_state("ARCH-010", 8200.0, "ARCH-010-r1")
            # Active progress extends wall cap instead of killing mid-work
            self.assertIsNone(daemon._check_breach_reason(ctx, tstate, log_size=1024, active_progress=True))
            self.assertGreaterEqual(tstate["effective_max_wall_sec"], 7200 + orch_wd.WALL_EXTENSION_STEP_SEC)
            # Without active progress past effective cap, hard LIVELOCK_MAX_WALL fires
            ctx_hard = orch_wd.TicketEvalContext(
                now=17000.0,
                meta=meta,
                meta_path=ctx.meta_path,
                all_procs={100: {"state": "S"}},
                win_grouped={},
                win_probe_ok=True,
                active_metas=[meta],
            )
            self.assertEqual(daemon._check_breach_reason(ctx_hard, tstate, log_size=1024, active_progress=True), "LIVELOCK_MAX_WALL")

    def test_brief_plain_section_scoping_art_row_filtering_and_remediation_brief(self) -> None:
        minor, major = btb._expand_section_number_ranges("Organic layout §§2.1–2.4 and §§1–3")
        self.assertEqual(minor, {"2.1", "2.2", "2.3", "2.4"})
        self.assertEqual(major, {"1", "2", "3"})

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec, prod = _make_sample_spec_repo(root)
            full_cr = btb.build_review_brief_markdown(root, spec, "code-review", prod, "v0.1.6")
            scoped_rem = btb.build_remediation_brief_markdown(
                root,
                spec,
                "REM1-IMP-VERIFY",
                owns=["tests/playtest/v0.1.6-playtest-report.md"],
                extra_instructions="Re-run PT-15 and update report.",
                caused_by="CODE-REVIEW",
                product_spec_path=prod,
                version_label="v0.1.6",
            )
            self.assertLess(len(scoped_rem.encode("utf-8")), len(full_cr.encode("utf-8")))
            self.assertIn("REM1-IMP-VERIFY", scoped_rem)
            self.assertIn("PT-15", scoped_rem)

    def test_deterministic_wave_controller_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
            spec, _ = _make_sample_spec_repo(root)
            subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
            subprocess.run(
                ["git", "-C", str(root), "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "init"],
                check=True,
            )
            rc, msg = orch_pipeline.run_deterministic_wave_controller(
                repo_root=root,
                version="v0.1.6",
                spec_path=spec,
                prod_spec_path=None,
                impl_branch="HEAD",
                effective_roles={},
                dry_run=True,
            )
            self.assertEqual(rc, 0)
            self.assertIn("Dry-run wave plan", msg)

    def test_wave_escalation_result_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_ok = Path(td) / "esc-ok.log"
            log_ok.write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "===================================\n"
                + json.dumps(
                    {
                        "event": "result",
                        "result": {
                            "status": "SUCCESS",
                            "response": (
                                "Resolved conflict on shared header and verified tests.\n"
                                'ORCHESTRATOR_ESCALATION_RESULT: {"action":"merged","ticket_id":"ARCH-001","summary":"Resolved merge conflict and merged ARCH-001","extra_instructions":"","resolved_tickets":["ARCH-001"]}\n'
                            ),
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            res = orch_pipeline._parse_wave_escalation_result(0, log_ok)
            self.assertTrue(res["ok"])
            self.assertEqual(res["action"], "merged")
            self.assertEqual(res["ticket_id"], "ARCH-001")
            self.assertEqual(res["resolved_tickets"], ["ARCH-001"])

            res_bad_rc = orch_pipeline._parse_wave_escalation_result(1, log_ok)
            self.assertFalse(res_bad_rc["ok"])
            self.assertEqual(res_bad_rc["action"], "halt")

            log_missing = Path(td) / "esc-missing.log"
            log_missing.write_text("No structured directive here\n", encoding="utf-8")
            res_missing = orch_pipeline._parse_wave_escalation_result(0, log_missing)
            self.assertFalse(res_missing["ok"])
            self.assertEqual(res_missing["action"], "halt")

    def test_wave_controller_escalates_on_merge_conflict_and_verifies_git(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            git_env = {"user.name": "Test", "user.email": "test@example.com"}

            def _git(*args: str) -> None:
                subprocess.run(["git", "-C", str(root), *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

            def _commit(msg: str) -> None:
                subprocess.run(
                    ["git", "-C", str(root), "-c", f"user.name={git_env['user.name']}", "-c", f"user.email={git_env['user.email']}", "commit", "-q", "-m", msg],
                    check=True,
                )

            _git("init", "-q", "-b", "v0.1.6-impl")
            (root / ".gitignore").write_text("Saved/\n", encoding="utf-8")
            spec_dir = root / "docs" / "specs"
            spec_dir.mkdir(parents=True, exist_ok=True)
            spec = spec_dir / "v0.1.6-technical-spec.md"
            spec.write_text(
                "# Technical Spec v0.1.6\n\n"
                "## Implementation Tickets\n\n"
                "| ID | Title | Owner | Scope and contract | Depends on | ACs | Checks |\n"
                "|---|---|---|---|---|---|---|\n"
                "| ARCH-001 | Core Fix | Implementer | Fix core module. **Owns:** `src/core.py`. **Shared edits:** None. | None | F-01 | T-01 |\n",
                encoding="utf-8",
            )
            (root / "src").mkdir()
            (root / "src" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
            _git("add", "-A")
            _commit("init")

            # Create conflicting ticket branch + worktree
            wt_path = (root.parent / f"{orch_pipeline.project_worktree_prefix(root)}-ARCH-001").resolve()
            _git("worktree", "add", "-b", "v0.1.6-impl-ARCH-001", str(wt_path), "v0.1.6-impl")
            (wt_path / "src" / "core.py").write_text("VALUE = 2  # ticket change\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt_path), "add", "-A"], check=True)
            subprocess.run(
                ["git", "-C", str(wt_path), "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "ARCH-001 change"],
                check=True,
            )

            # Advance integration branch with conflicting edit
            (root / "src" / "core.py").write_text("VALUE = 3  # integration change\n", encoding="utf-8")
            _git("add", "-A")
            _commit("conflicting integration change")

            active_dir = orch_pipeline.orchestrator_runtime_dir(root) / "active"
            active_dir.mkdir(parents=True, exist_ok=True)

            def _fake_dispatch_main(argv: list[str]) -> int:
                if argv and argv[0] == "launch":
                    (active_dir / "ARCH-001.exit.json").write_text(
                        json.dumps({"exit_code": 0, "log_file": ""}),
                        encoding="utf-8",
                    )
                return 0

            escalations_seen: list[dict[str, object]] = []

            def _fake_escalate(**kwargs: object) -> dict[str, object]:
                escalations_seen.append(dict(kwargs))
                # Executive LLM resolves conflict cleanly onto v0.1.6-impl
                (root / "src" / "core.py").write_text("VALUE = 23  # merged both\n", encoding="utf-8")
                _git("add", "-A")
                _commit("Merge ARCH-001 (v0.1.6-impl-ARCH-001) into v0.1.6-impl (executive resolution)")
                return {
                    "ok": True,
                    "action": "merged",
                    "ticket_id": "ARCH-001",
                    "summary": "Resolved conflict in src/core.py and committed to v0.1.6-impl.",
                    "extra_instructions": "",
                    "resolved_tickets": ["ARCH-001"],
                }

            with mock.patch.object(orch_pipeline, "_ensure_watchdog"), \
                 mock.patch.object(orch_pipeline.orch_dispatch, "main", side_effect=_fake_dispatch_main), \
                 mock.patch.object(orch_pipeline.orch_audit, "main", return_value=0), \
                 mock.patch.object(orch_pipeline, "_invoke_wave_escalation", side_effect=_fake_escalate):
                rc, msg = orch_pipeline.run_deterministic_wave_controller(
                    repo_root=root,
                    version="v0.1.6",
                    spec_path=spec,
                    prod_spec_path=None,
                    impl_branch="v0.1.6-impl",
                    effective_roles={"orchestrator": {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"}},
                    max_escalations=2,
                )
            self.assertEqual(rc, 0, msg)
            self.assertEqual(len(escalations_seen), 1)
            self.assertEqual(escalations_seen[0]["reason"], "merge_conflict")
            self.assertEqual(escalations_seen[0]["ticket_id"], "ARCH-001")
            self.assertIn("CONFLICT", str(escalations_seen[0]["diagnostic_output"]))
            self.assertIn("1 bounded executive LLM escalation", msg)

    def test_wave_controller_escalates_on_max_retries_with_retry_guidance_and_budget(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "-C", str(root), "init", "-q", "-b", "v0.1.6-impl"], check=True)
            spec_dir = root / "docs" / "specs"
            spec_dir.mkdir(parents=True, exist_ok=True)
            spec = spec_dir / "v0.1.6-technical-spec.md"
            spec.write_text(
                "# Technical Spec v0.1.6\n\n"
                "## Implementation Tickets\n\n"
                "| ID | Title | Owner | Scope and contract | Depends on | ACs | Checks |\n"
                "|---|---|---|---|---|---|---|\n"
                "| ARCH-001 | Core Fix | Implementer | Fix core module. **Owns:** `src/core.py`. **Shared edits:** None. | None | F-01 | T-01 |\n",
                encoding="utf-8",
            )
            (root / "src").mkdir()
            (root / "src" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
            subprocess.run(
                ["git", "-C", str(root), "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "init"],
                check=True,
            )

            wt_path = (root.parent / f"{orch_pipeline.project_worktree_prefix(root)}-ARCH-001").resolve()
            wt_path.mkdir(parents=True, exist_ok=True)
            active_dir = orch_pipeline.orchestrator_runtime_dir(root) / "active"
            active_dir.mkdir(parents=True, exist_ok=True)

            launch_extra_seen: list[str] = []
            audit_calls = {"n": 0}

            def _fake_dispatch_main(argv: list[str]) -> int:
                if argv and argv[0] == "launch":
                    extra = argv[argv.index("--extra-instructions") + 1] if "--extra-instructions" in argv else ""
                    launch_extra_seen.append(extra)
                    (active_dir / "ARCH-001.exit.json").write_text(
                        json.dumps({"exit_code": 0, "log_file": ""}),
                        encoding="utf-8",
                    )
                return 0

            def _fake_audit_main(argv: list[str]) -> int:
                audit_calls["n"] += 1
                if audit_calls["n"] <= 2:
                    print("AUDIT_FAIL: missing unit test for edge case")
                    return 1
                return 0

            escalation_reasons: list[str] = []

            def _fake_escalate(**kwargs: object) -> dict[str, object]:
                escalation_reasons.append(str(kwargs["reason"]))
                return {
                    "ok": True,
                    "action": "retry_ticket",
                    "ticket_id": "ARCH-001",
                    "summary": "Diagnosed missing edge-case test; retry with explicit guidance.",
                    "extra_instructions": "Add test_edge_case in tests/test_core.py before committing.",
                    "resolved_tickets": [],
                }

            with mock.patch.object(orch_pipeline, "_ensure_watchdog"), \
                 mock.patch.object(orch_pipeline.orch_dispatch, "main", side_effect=_fake_dispatch_main), \
                 mock.patch.object(orch_pipeline.orch_dispatch, "checkpoint_wip_worktree"), \
                 mock.patch.object(orch_pipeline.orch_audit, "main", side_effect=_fake_audit_main), \
                 mock.patch.object(orch_pipeline.orch_audit, "cmd_merge", return_value=0), \
                 mock.patch.object(orch_pipeline, "_invoke_wave_escalation", side_effect=_fake_escalate):
                rc, msg = orch_pipeline.run_deterministic_wave_controller(
                    repo_root=root,
                    version="v0.1.6",
                    spec_path=spec,
                    prod_spec_path=None,
                    impl_branch="v0.1.6-impl",
                    effective_roles={},
                    max_retries=1,
                    max_escalations=2,
                )
            self.assertEqual(rc, 0, msg)
            self.assertEqual(escalation_reasons, ["max_retries_exceeded"])
            # Attempt 2 got audit failure context; Attempt 3 got executive escalation guidance
            self.assertEqual(len(launch_extra_seen), 3)
            self.assertEqual(launch_extra_seen[0], "")
            self.assertIn("AUDIT_FAIL: missing unit test for edge case", launch_extra_seen[1])
            self.assertIn("EXECUTIVE ORCHESTRATOR ESCALATION GUIDANCE", launch_extra_seen[2])
            self.assertIn("Add test_edge_case", launch_extra_seen[2])

    def test_wave_controller_halts_when_escalation_budget_exhausted_or_skip_ticket(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "-C", str(root), "init", "-q", "-b", "v0.1.6-impl"], check=True)
            spec_dir = root / "docs" / "specs"
            spec_dir.mkdir(parents=True, exist_ok=True)
            spec = spec_dir / "v0.1.6-technical-spec.md"
            spec.write_text(
                "# Technical Spec v0.1.6\n\n"
                "## Implementation Tickets\n\n"
                "| ID | Title | Owner | Scope and contract | Depends on | ACs | Checks |\n"
                "|---|---|---|---|---|---|---|\n"
                "| ARCH-001 | Core Fix | Implementer | Fix core module. **Owns:** `src/core.py`. **Shared edits:** None. | None | F-01 | T-01 |\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
            subprocess.run(
                ["git", "-C", str(root), "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "init"],
                check=True,
            )

            # 1. With max_escalations=0, launch failure halts immediately without summoning LLM
            with mock.patch.object(orch_pipeline, "_ensure_watchdog"), \
                 mock.patch.object(orch_pipeline.orch_dispatch, "main", return_value=2), \
                 mock.patch.object(orch_pipeline, "_invoke_wave_escalation") as mock_esc:
                rc, msg = orch_pipeline.run_deterministic_wave_controller(
                    repo_root=root,
                    version="v0.1.6",
                    spec_path=spec,
                    prod_spec_path=None,
                    impl_branch="v0.1.6-impl",
                    effective_roles={},
                    max_escalations=0,
                )
            self.assertEqual(rc, 1)
            mock_esc.assert_not_called()

            # 2. Executive LLM can make an executive skip_ticket decision to unblock completion
            def _skip_escalate(**kwargs: object) -> dict[str, object]:
                return {
                    "ok": True,
                    "action": "skip_ticket",
                    "ticket_id": "ARCH-001",
                    "summary": "Already superseded by prior commit.",
                    "extra_instructions": "",
                    "resolved_tickets": ["ARCH-001"],
                }

            with mock.patch.object(orch_pipeline, "_ensure_watchdog"), \
                 mock.patch.object(orch_pipeline.orch_dispatch, "main", return_value=2), \
                 mock.patch.object(orch_pipeline, "_invoke_wave_escalation", side_effect=_skip_escalate):
                rc2, msg2 = orch_pipeline.run_deterministic_wave_controller(
                    repo_root=root,
                    version="v0.1.6",
                    spec_path=spec,
                    prod_spec_path=None,
                    impl_branch="v0.1.6-impl",
                    effective_roles={},
                    max_escalations=1,
                )
            self.assertEqual(rc2, 0, msg2)
            self.assertIn("executive skipped: ARCH-001", msg2)

    def test_stage_remediation_passes_loader_and_cold_review_prompts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            auto_file = Path(td) / "auto-start.json"
            auto_file.write_text(
                json.dumps(
                    {
                        "remediation_passes": {
                            "PRODUCT-MANAGER": 0,
                            "SOFTWARE-ARCHITECT": 3,
                            "REVIEW-ART": 2,
                        }
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"WORKFLOW_AUTO_START_FILE": str(auto_file)}):
                loaded = orch_common.load_stage_remediation_passes()
            self.assertEqual(loaded["PRODUCT-MANAGER"], 0)
            self.assertEqual(loaded["SOFTWARE-ARCHITECT"], 3)
            self.assertEqual(loaded["REVIEW-ART"], 2)
            self.assertEqual(loaded["CODE-REVIEW"], 1)

            # Outcome parser handles pass, findings, and accepted counts
            st, findings, accepted = orch_pipeline._parse_cold_review_outcome(
                "[ARCHITECT-STEP] COLD-REVIEW: pass=2 status=RESOLVED findings=3 accepted=0 rejected=3 summary=none",
                "ARCHITECT-STEP",
            )
            self.assertEqual((st, findings, accepted), ("RESOLVED", 3, 0))

            # 0-pass PM prompt skips cold review; multi-pass prompts embed pass numbers
            pm_skip = orch_pipeline.build_pm_prompt(Path(td), "v0.9.0", "v0.9.0-spec", 42, skip_cold_review=True)
            self.assertIn("0 cold review passes configured", pm_skip)
            self.assertNotIn("INDEPENDENT COLD REVIEW FINDINGS", pm_skip)

            arch_skip = orch_pipeline.build_architect_prompt(Path(td), "v0.9.0", "v0.9.0-spec", 42, cold_review_passes=0)
            self.assertIn("0 cold review passes configured", arch_skip)
            self.assertIn("DIRECT HAND OFF TO ORCHESTRATOR", arch_skip)

            arch_cr2 = orch_pipeline.build_architect_cold_review_prompt("v0.9.0", "v0.9.0-spec", pass_num=2, max_passes=3)
            self.assertIn("pass 2/3", arch_cr2)
            self.assertIn("pass=2 status=<PASS|FINDINGS>", arch_cr2)


if __name__ == "__main__":
    unittest.main()
