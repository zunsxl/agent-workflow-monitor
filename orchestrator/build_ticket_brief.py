#!/usr/bin/env python3
"""Deterministic lossless Ticket Context Packet slicer and Execution Plan DAG parser.

Extracts exact verbatim sections from docs/specs/vX.Y.Z-technical-spec.md,
docs/specs/vX.Y.Z.md, and docs/decisions.md so ephemeral child agents start with
focused ~15-35 KiB context packets instead of re-reading ~350-450 KiB of full docs.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Sequence

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from common import (  # noqa: E402
    atomic_write_text,
    expand_boundary_patterns,
    find_repo_root,
    normalize_role_key,
    orchestrator_runtime_dir,
    project_profile,
)

DEFAULT_REVIEW_DECISION_IDS: tuple[str, ...] = ("DEC-093", "DEC-094", "DEC-095")
DEFAULT_PIVOT_DECISION_SECTION: str = "open-world pivot decisions (`v0.2.0+`)"
PRODUCT_SPEC_VISUAL_SLICE_THRESHOLD: int = 24 * 1024
_VISUAL_REVIEW_PROD_SECTION_RE = re.compile(
    r"(?:visual|art|look|aesthetic|acceptance|criteria|\bAC\b|capture|playtest|camera|"
    r"lighting|character|environment|material|shader|\bUI\b|\bHUD\b|budget|quality|"
    r"scope|overview|release|tier|feature|inventory|direction|framing|silhouette|style|palette)",
    re.IGNORECASE,
)

TICKET_ID_RE = re.compile(r"\bARCH-\d+\b")
DEC_ID_RE = re.compile(r"\bDEC-\d+\b")
ANCHOR_RE = re.compile(r"\]\(#([a-z0-9\-_]+)\)")
PREFIXED_RANGE_RE = re.compile(
    r"`?\b(ART|F|AC|CE|EC|PT|T-CORE|T-TOOL|T-ENG|LINT-ART)-(\d+)\b`?\s*[–\-]\s*`?(?:(?:ART|F|AC|CE|EC|PT|T-CORE|T-TOOL|T-ENG|LINT-ART)-)?(\d+)\b`?"
)
PREFIXED_SINGLE_RE = re.compile(r"\b(ART|F|AC|CE|EC|PT|T-CORE|T-TOOL|T-ENG|LINT-ART)-(\d+)\b")
FILE_RANGE_RE = re.compile(r"`([^`]*?)(\d+)([^`/]*)`\s*[–\-]\s*`([^`]*?)(\d+)([^`/]*)`")
BACKTICK_RE = re.compile(r"`([^`]+)`")
VERSION_RE = re.compile(r"\bv(\d+\.\d+\.\d+(?:-proto)?)\b")


@dataclass
class MarkdownSection:
    """One heading-delimited section from a markdown document."""

    level: int
    title: str
    slug: str
    body: str


@dataclass
class TicketSpec:
    """Parsed ARCH-NNN ticket metadata and strict ownership boundaries."""

    ticket_id: str
    title: str
    owner: str
    role_key: str
    scope_text: str
    depends_on: list[str] = field(default_factory=list)
    acs: list[str] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)
    art_ids: list[str] = field(default_factory=list)
    dec_ids: list[str] = field(default_factory=list)
    overview_anchors: list[str] = field(default_factory=list)
    owns: list[str] = field(default_factory=list)
    shared_edits: list[str] = field(default_factory=list)
    group: str = ""
    verification_cmd: str = ""
    hardware_notes: str = ""


@dataclass
class ParsedTechSpec:
    """Single-pass parsed technical spec reused across planning, launch, and brief slicing."""

    path: Path
    text: str
    preamble: str
    sections: list[MarkdownSection]
    tickets: list[TicketSpec]
    ticket_map: dict[str, TicketSpec]


def slugify_heading(title: str) -> str:
    """Match GitHub-flavored markdown heading anchor slug generation with collapsed hyphens."""
    cleaned = re.sub(r"[`*_]", "", title.lower())
    cleaned = re.sub(r"[^a-z0-9\s\-]", "", cleaned)
    return re.sub(r"-+", "-", re.sub(r"\s+", "-", cleaned.strip()))


def parse_markdown_sections(text: str) -> tuple[str, list[MarkdownSection]]:
    """Split markdown into (preamble_before_first_h2, list_of_heading_sections)."""
    lines = text.splitlines()
    preamble: list[str] = []
    sections: list[MarkdownSection] = []
    cur_level = 0
    cur_title = ""
    cur_buf: list[str] = []
    in_fence = False

    for line in lines:
        if line.strip().startswith("```"):
            in_fence = not in_fence
        match = re.match(r"^(#{2,4})\s+(.+?)\s*$", line) if not in_fence else None
        if match:
            if cur_title:
                sections.append(MarkdownSection(cur_level, cur_title, slugify_heading(cur_title), "\n".join(cur_buf)))
            cur_level = len(match.group(1))
            cur_title = match.group(2)
            cur_buf = [line]
        elif cur_title:
            cur_buf.append(line)
        else:
            preamble.append(line)
    if cur_title:
        sections.append(MarkdownSection(cur_level, cur_title, slugify_heading(cur_title), "\n".join(cur_buf)))
    return "\n".join(preamble), sections


def split_md_row(line: str) -> list[str]:
    """Split a markdown pipe table row into stripped cell strings, respecting backticks and \\| escapes."""
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith("\\|"):
        stripped = stripped[:-1]
    cells: list[str] = []
    buf: list[str] = []
    code_ticks = 0
    i = 0
    n = len(stripped)
    while i < n:
        ch = stripped[i]
        if ch == "\\" and code_ticks == 0 and i + 1 < n and stripped[i + 1] == "|":
            buf.append("|")
            i += 2
            continue
        if ch == "`":
            j = i
            while j < n and stripped[j] == "`":
                j += 1
            run = j - i
            if code_ticks == 0:
                code_ticks = run
            elif run == code_ticks:
                code_ticks = 0
            buf.append(stripped[i:j])
            i = j
            continue
        if ch == "|" and code_ticks == 0:
            cells.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    cells.append("".join(buf).strip())
    return cells


def parse_md_table(section_body: str) -> list[dict[str, str]]:
    """Parse the first markdown table inside section_body into header-keyed row dicts."""
    lines = [ln for ln in section_body.splitlines() if ln.strip().startswith("|")]
    if len(lines) < 3:
        return []
    headers = [h.strip() for h in split_md_row(lines[0])]
    rows: list[dict[str, str]] = []
    for line in lines[2:]:
        cells = split_md_row(line)
        if len(cells) < len(headers):
            cells.extend([""] * (len(headers) - len(cells)))
        rows.append({headers[idx]: cells[idx] for idx in range(len(headers))})
    return rows


def expand_prefixed_ids(text: str, allowed_prefixes: set[str] | None = None) -> list[str]:
    """Extract and expand prefixed IDs and numeric ranges (e.g. ART-001–ART-007)."""
    found: list[str] = []
    seen: set[str] = set()
    for match in PREFIXED_RANGE_RE.finditer(text):
        prefix, start_s, end_s = match.group(1), match.group(2), match.group(3)
        if allowed_prefixes and prefix not in allowed_prefixes:
            continue
        width = len(start_s)
        start_n, end_n = int(start_s), int(end_s)
        if end_n < start_n or (end_n - start_n) > 200:
            continue
        for num in range(start_n, end_n + 1):
            token = f"{prefix}-{num:0{width}d}"
            if token not in seen:
                seen.add(token)
                found.append(token)
    for match in PREFIXED_SINGLE_RE.finditer(text):
        prefix, num_s = match.group(1), match.group(2)
        if allowed_prefixes and prefix not in allowed_prefixes:
            continue
        token = f"{prefix}-{num_s}"
        if token not in seen:
            seen.add(token)
            found.append(token)
    return found


def _looks_like_repo_path(token: str, allowed_root_files: Sequence[str] | None = None) -> bool:
    cleaned = token.strip()
    if not cleaned or " " in cleaned or cleaned.lower() in ("none", "n/a"):
        return False
    roots = set(allowed_root_files or ("VERSION", "project-profile.json", ".clang-format", ".gitignore"))
    if cleaned in roots or cleaned.endswith(".uproject"):
        return True
    return "/" in cleaned or "." in cleaned


def _extract_paths_from_clause(clause: str) -> list[str]:
    """Extract repo paths from a markdown Owns/Shared-edits clause, expanding file ranges."""
    paths: list[str] = []
    cleaned_clause = clause
    for match in FILE_RANGE_RE.finditer(clause):
        pref_a, start_s, suf_a = match.group(1), match.group(2), match.group(3)
        pref_b, end_s, suf_b = match.group(4), match.group(5), match.group(6)
        if pref_a == pref_b and suf_a == suf_b and int(end_s) >= int(start_s) and (int(end_s) - int(start_s)) <= 100:
            width = len(start_s)
            for num in range(int(start_s), int(end_s) + 1):
                paths.append(f"{pref_a}{num:0{width}d}{suf_a}")
            cleaned_clause = cleaned_clause.replace(match.group(0), " ")
    for tok in BACKTICK_RE.findall(cleaned_clause):
        if _looks_like_repo_path(tok):
            paths.append(tok)
    return expand_boundary_patterns(paths)


def _extract_inline_boundaries(text: str) -> tuple[list[str], list[str]]:
    owns_match = re.search(r"\*\*Owns:\*\*\s*(.+?)(?:\.\s*\*\*Shared edits:\*\*|\*\*Shared edits:\*\*|$)", text, re.S)
    shared_match = re.search(r"\*\*Shared edits:\*\*\s*(.+?)(?:\.\s*$|$)", text, re.S)
    owns = _extract_paths_from_clause(owns_match.group(1)) if owns_match else []
    shared = _extract_paths_from_clause(shared_match.group(1)) if shared_match else []
    return owns, shared


def _extract_notes_owns(notes: str, ticket_ids: Sequence[str]) -> dict[str, tuple[list[str], list[str]]]:
    """Extract per-ticket Owns and Shared edits from an Execution Plan Notes cell."""
    extracted: dict[str, tuple[list[str], list[str]]] = {}
    if len(ticket_ids) == 1:
        tid = ticket_ids[0]
        owns_m = re.search(r"\bowns\b\s+(.+?)(?:\.\s+[A-Z]|;\s*(?:zero|Branch|Serialized|Harness)|$)", notes, re.I)
        shared_m = re.search(r"(?:shared edits?|calibration edits?\s+to)\s+(.+?)(?:\)|\.|$)", notes, re.I)
        owns = _extract_paths_from_clause(owns_m.group(1)) if owns_m else []
        shared = _extract_paths_from_clause(shared_m.group(1)) if shared_m else []
        if owns or shared:
            extracted[tid] = (owns, shared)
        return extracted

    pattern = re.compile(r"`?(ARCH-\d+)`?\s+owns\s+(.+?)(?=;\s*`?ARCH-\d+`?\s+owns|;\s*zero|\.\s+[A-Z]|$)", re.I)
    for match in pattern.finditer(notes):
        tid = match.group(1)
        owns = _extract_paths_from_clause(match.group(2))
        if owns:
            extracted[tid] = (owns, [])
    return extracted


def _apply_execution_plan(tickets: dict[str, TicketSpec], sections: Sequence[MarkdownSection]) -> None:
    exec_sec = next((s for s in sections if s.title.strip().lower() == "execution plan"), None)
    if exec_sec is None:
        return
    for row in parse_md_table(exec_sec.body):
        group_name = re.sub(r"[*_`]", "", row.get("Group", "")).strip()
        row_tids = TICKET_ID_RE.findall(row.get("Tickets", ""))
        notes = row.get("Notes", "")
        notes_bounds = _extract_notes_owns(notes, row_tids)
        for tid in row_tids:
            if tid not in tickets:
                continue
            tickets[tid].group = group_name
            n_owns, n_shared = notes_bounds.get(tid, ([], []))
            if not tickets[tid].owns and n_owns:
                tickets[tid].owns = n_owns
            if not tickets[tid].shared_edits and n_shared:
                tickets[tid].shared_edits = n_shared


def _apply_verification_map(tickets: dict[str, TicketSpec], sections: Sequence[MarkdownSection]) -> None:
    vmap_sec = next((s for s in sections if "per-ticket verification map" in s.title.lower()), None)
    if vmap_sec is None:
        return
    for row in parse_md_table(vmap_sec.body):
        tids = TICKET_ID_RE.findall(row.get("Ticket", ""))
        if not tids or tids[0] not in tickets:
            continue
        cmd_key = next((k for k in row if "command" in k.lower() or "verification" in k.lower()), "")
        hw_key = next((k for k in row if "hardware" in k.lower() or "serial" in k.lower()), "")
        if cmd_key:
            tickets[tids[0]].verification_cmd = row[cmd_key]
        if hw_key:
            tickets[tids[0]].hardware_notes = row[hw_key]


def parse_technical_spec(tech_spec_path: Path) -> ParsedTechSpec:
    """Read and parse a technical spec once into preamble, sections, and ARCH-NNN ticket metadata."""
    text = tech_spec_path.read_text(encoding="utf-8", errors="replace")
    preamble, sections = parse_markdown_sections(text)
    impl_sec = next((s for s in sections if s.title.strip().lower() == "implementation tickets"), None)
    if impl_sec is None:
        raise ValueError(f"Missing '## Implementation Tickets' section in {tech_spec_path}")

    tickets: dict[str, TicketSpec] = {}
    ordered_ids: list[str] = []
    for row in parse_md_table(impl_sec.body):
        tids = TICKET_ID_RE.findall(row.get("ID", ""))
        if not tids:
            continue
        tid = tids[0]
        owner = row.get("Owner", "").strip("`*_ ")
        scope = row.get("Scope and contract", "")
        acs_cell = row.get("ACs", "")
        checks_cell = row.get("Checks", "")
        owns, shared = _extract_inline_boundaries(scope)
        spec = TicketSpec(
            ticket_id=tid,
            title=row.get("Title", "").strip(),
            owner=owner,
            role_key=normalize_role_key(owner),
            scope_text=scope,
            depends_on=TICKET_ID_RE.findall(row.get("Depends on", "")),
            acs=expand_prefixed_ids(acs_cell, {"F", "AC", "CE", "EC", "ART"}),
            checks=expand_prefixed_ids(checks_cell, {"T-CORE", "T-TOOL", "T-ENG", "LINT-ART", "PT"}),
            art_ids=expand_prefixed_ids(f"{scope} {acs_cell}", {"ART"}),
            dec_ids=sorted(set(DEC_ID_RE.findall(scope))),
            overview_anchors=list(dict.fromkeys(ANCHOR_RE.findall(scope))),
            owns=owns,
            shared_edits=shared,
        )
        tickets[tid] = spec
        ordered_ids.append(tid)

    _apply_execution_plan(tickets, sections)
    _apply_verification_map(tickets, sections)
    ordered = [tickets[tid] for tid in ordered_ids]
    return ParsedTechSpec(
        path=tech_spec_path,
        text=text,
        preamble=preamble,
        sections=sections,
        tickets=ordered,
        ticket_map=tickets,
    )


def parse_technical_spec_tickets(
    tech_spec_path: Path,
    *,
    parsed_spec: ParsedTechSpec | None = None,
) -> list[TicketSpec]:
    """Parse all ARCH-NNN tickets, dependencies, boundaries, and verification commands."""
    if parsed_spec is not None:
        return list(parsed_spec.tickets)
    return parse_technical_spec(tech_spec_path).tickets


def detect_version_label(tech_spec_path: Path, explicit: str | None) -> str:
    """Resolve version label like v0.1.6 from explicit flag or technical spec filename."""
    if explicit:
        return explicit if explicit.startswith("v") else f"v{explicit}"
    match = VERSION_RE.search(tech_spec_path.name)
    return f"v{match.group(1)}" if match else "v0.0.0"


def _is_v020_or_newer(version_label: str) -> bool:
    nums = [int(x) for x in re.findall(r"\d+", version_label)[:3]]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums) >= (0, 2, 0)


def _profile_decision_config(repo_root: Path) -> tuple[Path, set[str], str]:
    """Resolve profile-overridable decisions doc path, default review decision IDs, and pivot section label."""
    try:
        prof = project_profile(repo_root)
    except Exception:
        prof = {}
    paths = prof.get("paths") or {}
    review = prof.get("review_artifacts") or {}
    decisions_cfg = prof.get("decisions") or {}

    decisions_rel = str(paths.get("decisions_doc") or "docs/decisions.md").strip() or "docs/decisions.md"
    raw_ids = review.get("review_decision_ids") or decisions_cfg.get("review_decision_ids")
    if isinstance(raw_ids, list) and any(str(x).strip() for x in raw_ids):
        dec_ids = {str(x).strip() for x in raw_ids if str(x).strip()}
    else:
        dec_ids = set(DEFAULT_REVIEW_DECISION_IDS)

    pivot_label = str(
        review.get("pivot_decision_section")
        or decisions_cfg.get("pivot_decision_section")
        or DEFAULT_PIVOT_DECISION_SECTION
    ).strip()
    return repo_root / Path(decisions_rel), dec_ids, pivot_label or DEFAULT_PIVOT_DECISION_SECTION


def slice_decisions(
    decisions_path: Path,
    version_label: str,
    cited_decs: set[str],
    *,
    include_art_rules: bool = True,
    include_pivot_full: bool = False,
    pivot_section_title: str = DEFAULT_PIVOT_DECISION_SECTION,
) -> str:
    """Extract active standing rules, current version decisions, optional art rules, and cited DEC-* bullets."""
    if not decisions_path.is_file():
        return ""
    text = decisions_path.read_text(encoding="utf-8", errors="replace")
    _, sections = parse_markdown_sections(text)
    keep_titles = {"standing rules", f"{version_label.lower()} decisions"}
    if include_art_rules:
        keep_titles.add("art sourcing rules")
    if include_pivot_full and _is_v020_or_newer(version_label) and pivot_section_title:
        keep_titles.add(pivot_section_title.strip().lower())

    kept_blocks: list[str] = []
    captured_decs: set[str] = set()
    for sec in sections:
        title_l = sec.title.strip().lower()
        if title_l in keep_titles or (version_label.lower() in title_l and "decision" in title_l):
            kept_blocks.append(sec.body)
            captured_decs.update(DEC_ID_RE.findall(sec.body))

    missing_decs = cited_decs - captured_decs
    if missing_decs:
        extra_bullets: list[str] = []
        for line in text.splitlines():
            line_decs = set(DEC_ID_RE.findall(line))
            if line.lstrip().startswith("- **DEC-") and (line_decs & missing_decs):
                extra_bullets.append(line)
        if extra_bullets:
            kept_blocks.append("### Explicitly Cited Earlier Decisions\n\n" + "\n".join(extra_bullets))
    return "\n\n".join(kept_blocks)


def _expand_section_number_ranges(scope_text: str) -> tuple[set[str], set[str]]:
    """Expand plain & linked Overview section references ('§2.1–2.4', '§§1–3', '§2.4') into (minor_nums, major_nums)."""
    minor_nums: set[str] = set()
    major_nums: set[str] = set()
    # Minor ranges: §2.1–2.4 or §§2.1–§2.5
    for match in re.finditer(r"§{1,2}(\d+)\.(\d+)(?:\]\([^)]*\))?\s*[–\-]\s*(?:\[)?§?(?:\d+\.)?(\d+)", scope_text):
        major, start_m, end_m = int(match.group(1)), int(match.group(2)), int(match.group(3))
        if end_m >= start_m and (end_m - start_m) <= 20:
            for minor in range(start_m, end_m + 1):
                minor_nums.add(f"{major}.{minor}")
    # Major ranges: §§1–3 or §2–3 (not immediately followed by a decimal)
    for match in re.finditer(r"§{1,2}(\d+)(?!\.\d)(?:\]\([^)]*\))?\s*[–\-]\s*(?:\[)?§?(\d+)(?!\.\d)", scope_text):
        start_maj, end_maj = int(match.group(1)), int(match.group(2))
        if end_maj >= start_maj and (end_maj - start_maj) <= 15:
            for maj in range(start_maj, end_maj + 1):
                major_nums.add(str(maj))
    # Single minor refs: §2.4
    for match in re.finditer(r"§{1,2}(\d+\.\d+)\b", scope_text):
        minor_nums.add(match.group(1))
    # Single major refs: §1, §3 (not followed by .digit)
    for match in re.finditer(r"§{1,2}(\d+)(?!\.\d)\b", scope_text):
        major_nums.add(match.group(1))
    return minor_nums, major_nums


def _select_overview_sections(
    sections: Sequence[MarkdownSection],
    anchors: Sequence[str],
    scope_text: str = "",
) -> list[str]:
    in_overview = False
    overview_secs: list[MarkdownSection] = []
    for sec in sections:
        if sec.level == 2:
            in_overview = sec.title.strip().lower() == "overview"
            continue
        if in_overview:
            overview_secs.append(sec)

    minor_nums, major_nums = _expand_section_number_ranges(scope_text)
    if not anchors and not minor_nums and not major_nums:
        return [s.body for s in overview_secs]

    anchor_set = {re.sub(r"-+", "-", a.lower()) for a in anchors}
    matched: list[str] = []
    # Always preserve §1 / scope-boundary / prohibition subsections so global ticket guardrails are never silently dropped.
    boundary_re = re.compile(r"^(?:1(?:\.0)?\b|.*(?:scope|boundar|prohibition|invariant|ownership|baseline))", re.I)
    for sec in overview_secs:
        title_s = sec.title.strip()
        sec_minor = re.match(r"^(\d+\.\d+)\b", title_s)
        sec_major = re.match(r"^(\d+)\b", title_s)
        minor_hit = sec_minor is not None and (
            sec_minor.group(1) in minor_nums or sec_minor.group(1).split(".")[0] in major_nums
        )
        major_hit = sec_major is not None and sec_major.group(1) in major_nums
        boundary_hit = bool(boundary_re.search(title_s))
        if (
            sec.slug in anchor_set
            or any(a in sec.slug for a in anchor_set)
            or minor_hit
            or major_hit
            or boundary_hit
        ):
            matched.append(sec.body)
    return matched if matched else [s.body for s in overview_secs]


def _select_art_sections(sections: Sequence[MarkdownSection], art_ids: Sequence[str]) -> list[str]:
    in_art = False
    wanted = set(art_ids)
    selected: list[str] = []
    for sec in sections:
        if sec.level == 2:
            in_art = sec.title.strip().lower() == "art delivery contracts"
            continue
        if not in_art:
            continue
        sec_arts = set(expand_prefixed_ids(sec.title, {"ART"}))
        if not sec_arts:
            if not wanted:
                continue
            if _has_markdown_table(sec.body):
                filtered = _filter_table_lines_by_ids(sec.body, wanted)
                if filtered:
                    selected.append(filtered)
            else:
                selected.append(sec.body)
        elif sec_arts & wanted:
            # Consolidated multi-ART tables (e.g. ART-003–ART-033): keep only rows matching this ticket's ART IDs.
            if _has_markdown_table(sec.body) and len(sec_arts) > len(sec_arts & wanted):
                filtered = _filter_table_lines_by_ids(sec.body, wanted)
                selected.append(filtered if filtered else sec.body)
            else:
                selected.append(sec.body)
    return selected


TABLE_ID_PREFIXES = {"T-CORE", "T-TOOL", "T-ENG", "LINT-ART", "PT", "F", "AC", "CE", "EC", "ART"}
_MD_TABLE_SEP_RE = re.compile(r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?$")


def _has_markdown_table(section_body: str) -> bool:
    lines = section_body.splitlines()
    for idx in range(len(lines) - 1):
        if lines[idx].strip().startswith("|") and _MD_TABLE_SEP_RE.match(lines[idx + 1].strip()):
            return True
    return False


def _select_all_art_contract_sections(sections: Sequence[MarkdownSection]) -> list[str]:
    in_art = False
    selected: list[str] = []
    for sec in sections:
        if sec.level == 2:
            in_art = sec.title.strip().lower() == "art delivery contracts"
            if in_art and sec.body.strip() != f"## {sec.title}":
                selected.append(sec.body)
            continue
        if in_art:
            selected.append(sec.body)
    return selected


def _select_test_plan_prose_sections(sections: Sequence[MarkdownSection]) -> list[str]:
    in_test = False
    prose: list[str] = []
    for sec in sections:
        if sec.level == 2:
            in_test = sec.title.strip().lower() == "test plan"
            continue
        if not in_test:
            continue
        title_l = sec.title.lower()
        if "acceptance-criterion" in title_l or "per-ticket verification map" in title_l:
            continue
        if not _has_markdown_table(sec.body):
            prose.append(sec.body)
    return prose


def _filter_table_lines_by_ids(section_body: str, wanted_ids: set[str]) -> str:
    if not wanted_ids:
        return ""
    lines = section_body.splitlines()
    preserved_prose: list[str] = []
    table_outputs: list[list[str]] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if line.strip().startswith("|") and idx + 1 < len(lines) and _MD_TABLE_SEP_RE.match(lines[idx + 1].strip()):
            header_line = line
            sep_line = lines[idx + 1]
            idx += 2
            matched_table_rows: list[str] = []
            while idx < len(lines) and lines[idx].strip().startswith("|"):
                row_line = lines[idx]
                cells = split_md_row(row_line)
                first_cell = cells[0] if cells else ""
                row_ids = set(expand_prefixed_ids(first_cell, TABLE_ID_PREFIXES))
                if row_ids & wanted_ids:
                    matched_table_rows.append(row_line)
                idx += 1
            if matched_table_rows:
                table_outputs.append([header_line, sep_line, *matched_table_rows])
            continue
        # Preserve section headings AND contract prose/bullets (e.g. Part 1/Part 2 rules) so rules are never silently stripped.
        if line.strip() or (preserved_prose and preserved_prose[-1] != ""):
            preserved_prose.append(line)
        idx += 1
    if not table_outputs:
        return ""
    while preserved_prose and not preserved_prose[-1].strip():
        preserved_prose.pop()
    out: list[str] = list(preserved_prose)
    for t_idx, tbl in enumerate(table_outputs):
        if t_idx > 0 or out:
            out.append("")
        out.extend(tbl)
    return "\n".join(out)


def _select_test_plan_slice(sections: Sequence[MarkdownSection], ticket: TicketSpec) -> list[str]:
    in_test = False
    wanted_checks = set(ticket.checks)
    out: list[str] = []
    for sec in sections:
        if sec.level == 2:
            in_test = sec.title.strip().lower() == "test plan"
            continue
        if not in_test:
            continue
        title_l = sec.title.lower()
        if "acceptance-criterion" in title_l:
            continue
        if "per-ticket verification map" in title_l:
            filtered = _filter_verification_row(sec.body, ticket.ticket_id)
            if filtered:
                out.append(filtered)
            continue
        if not _has_markdown_table(sec.body):
            out.append(sec.body)
            continue
        filtered = _filter_table_lines_by_ids(sec.body, wanted_checks)
        if filtered:
            out.append(filtered)
    return out


def _filter_verification_row(section_body: str, ticket_id: str) -> str:
    lines = section_body.splitlines()
    out: list[str] = []
    matched = False
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if line.strip().startswith("|") and idx + 1 < len(lines) and _MD_TABLE_SEP_RE.match(lines[idx + 1].strip()):
            header_line = line
            sep_line = lines[idx + 1]
            idx += 2
            matched_rows: list[str] = []
            while idx < len(lines) and lines[idx].strip().startswith("|"):
                row_line = lines[idx]
                cells = split_md_row(row_line)
                first_cell = cells[0] if cells else ""
                if ticket_id in TICKET_ID_RE.findall(first_cell):
                    matched_rows.append(row_line)
                    matched = True
                idx += 1
            if matched_rows:
                out.extend([header_line, sep_line, *matched_rows])
            continue
        out.append(line)
        idx += 1
    return "\n".join(out) if matched else ""


def slice_product_spec(product_spec_path: Path | None, wanted_ids: set[str]) -> str:
    """Extract header/Release Tier plus matching F/CE/EC/AC/ART table rows from docs/specs/vX.Y.Z.md."""
    if product_spec_path is None or not product_spec_path.is_file():
        return ""
    text = product_spec_path.read_text(encoding="utf-8", errors="replace")
    preamble, sections = parse_markdown_sections(text)
    chunks = [preamble.strip()] if preamble.strip() else []
    for sec in sections:
        if _has_markdown_table(sec.body):
            filtered = _filter_table_lines_by_ids(sec.body, wanted_ids)
            if filtered:
                chunks.append(filtered)
    return "\n\n".join(chunks)


def _format_assignment_header(
    sources_note: str,
    ticket: TicketSpec,
    downstream: Sequence[str],
    version: str,
) -> list[str]:
    return [
        f"# Compiled Ticket Context Packet — {ticket.ticket_id} ({version})",
        "",
        f"> Lossless verbatim slice generated by `orchestrator/build_ticket_brief.py`. {sources_note}",
        "",
        "## Assignment Summary",
        f"- **Ticket:** `{ticket.ticket_id}` — {ticket.title}",
        f"- **Owner / Role:** `{ticket.owner}` (`{ticket.role_key}`)",
        f"- **Execution Group:** `{ticket.group or 'Unspecified'}`",
        f"- **Depends On:** `{', '.join(ticket.depends_on) if ticket.depends_on else 'None'}`",
        f"- **Downstream Dependents:** `{', '.join(downstream) if downstream else 'None'}`",
        f"- **Owns:** {', '.join(f'`{p}`' for p in ticket.owns) if ticket.owns else '`None`'}",
        f"- **Shared Edits:** {', '.join(f'`{p}`' for p in ticket.shared_edits) if ticket.shared_edits else '`None`'}",
        f"- **Linked ART IDs:** `{', '.join(ticket.art_ids) if ticket.art_ids else 'None'}`",
        f"- **Required Checks:** `{', '.join(ticket.checks) if ticket.checks else 'None'}`",
        "",
        "### Verbatim Ticket Contract",
        ticket.scope_text,
    ]


def _slice_product_spec_for_review(product_spec_path: Path, repo_root: Path) -> str:
    """Keep full product spec when compact, or slice to visual/ART/AC/relevant sections when large."""
    text = product_spec_path.read_text(encoding="utf-8", errors="replace").strip()
    if not text:
        return ""
    if len(text.encode("utf-8")) <= PRODUCT_SPEC_VISUAL_SLICE_THRESHOLD:
        return text
    preamble, sections = parse_markdown_sections(text)
    prod_rel = (
        product_spec_path.relative_to(repo_root).as_posix()
        if product_spec_path.is_relative_to(repo_root)
        else product_spec_path.as_posix()
    )
    chunks: list[str] = [
        f"> Focused visual/ART/AC slice from `{prod_rel}` (consult full product spec on demand if needed)."
    ]
    if preamble.strip():
        chunks.append(preamble.strip())
    kept_any = False
    for sec in sections:
        if _VISUAL_REVIEW_PROD_SECTION_RE.search(sec.title) or (
            _has_markdown_table(sec.body)
            and bool(expand_prefixed_ids(sec.body, {"ART", "AC", "PT"}))
        ):
            chunks.append(sec.body)
            kept_any = True
    return "\n\n".join(chunks) if kept_any else text


MAX_BRIEF_BYTES = max(16_384, int(os.environ.get("WORKFLOW_MAX_BRIEF_BYTES") or 196_608))


def _enforce_brief_byte_cap(text: str, max_bytes: int = MAX_BRIEF_BYTES) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    notice = (
        f"\n\n> [BRIEF TRUNCATED at {max_bytes} bytes from {len(encoded)} bytes to enforce context hygiene. "
        "Consult the canonical source spec file on disk for omitted trailing sections.]\n"
    )
    budget = max(4096, max_bytes - len(notice.encode("utf-8")))
    clipped = encoded[:budget].decode("utf-8", errors="ignore").rstrip()
    return clipped + notice


def build_ticket_brief_markdown(
    repo_root: Path,
    tech_spec_path: Path,
    ticket_id: str,
    product_spec_path: Path | None = None,
    version_label: str | None = None,
    *,
    parsed_spec: ParsedTechSpec | None = None,
) -> str:
    """Compile a lossless verbatim Ticket Context Packet for one ARCH-NNN ticket."""
    parsed = parsed_spec if parsed_spec is not None else parse_technical_spec(tech_spec_path)
    tickets = parsed.tickets
    ticket_map = parsed.ticket_map
    if ticket_id not in ticket_map:
        raise ValueError(f"Ticket '{ticket_id}' not found in {tech_spec_path}. Available: {', '.join(ticket_map)}")
    ticket = ticket_map[ticket_id]
    version = detect_version_label(tech_spec_path, version_label)

    preamble, sections = parsed.preamble, parsed.sections
    version_sec = next((s.body for s in sections if s.level == 2 and s.title.strip().lower() == "version"), "")
    decisions_path, _, pivot_label = _profile_decision_config(repo_root)
    decisions_slice = slice_decisions(
        decisions_path,
        version,
        set(ticket.dec_ids),
        include_art_rules=bool(ticket.art_ids),
        pivot_section_title=pivot_label,
    )
    overview_blocks = _select_overview_sections(sections, ticket.overview_anchors, ticket.scope_text)
    art_blocks = _select_art_sections(sections, ticket.art_ids)
    test_blocks = _select_test_plan_slice(sections, ticket)
    prod_slice = slice_product_spec(product_spec_path, set(ticket.art_ids) | set(ticket.acs))
    downstream = [t.ticket_id for t in tickets if ticket.ticket_id in t.depends_on]

    tech_rel = tech_spec_path.relative_to(repo_root).as_posix() if tech_spec_path.is_relative_to(repo_root) else tech_spec_path.as_posix()
    prod_rel = (
        f", `{product_spec_path.relative_to(repo_root).as_posix()}`"
        if product_spec_path and product_spec_path.is_file() and product_spec_path.is_relative_to(repo_root)
        else (f", `{product_spec_path.as_posix()}`" if product_spec_path and product_spec_path.is_file() else "")
    )
    sources_note = (
        f"Canonical sources: `{tech_rel}`, "
        f"`docs/decisions.md`, `project-profile.json`{prod_rel}. "
        "Consult full source docs only on demand for cross-section checks."
    )
    parts = [
        *_format_assignment_header(sources_note, ticket, downstream, version),
        "",
        "## Technical Spec Header & Version",
        preamble.strip(),
        version_sec.strip(),
        "",
        "## Applicable Decisions (`docs/decisions.md`)",
        decisions_slice.strip(),
    ]
    if prod_slice.strip():
        parts.extend(["", "## Applicable Product Spec Slice", prod_slice.strip()])
    if overview_blocks:
        parts.extend(["", "## Referenced Technical Overview Sections", *overview_blocks])
    if art_blocks:
        parts.extend(["", "## Linked Art Delivery Contracts", *art_blocks])
    if test_blocks:
        parts.extend(["", "## Linked Test Plan & Verification Map", *test_blocks])
    return _enforce_brief_byte_cap("\n".join(p for p in parts if p is not None).strip() + "\n")


def build_review_brief_markdown(
    repo_root: Path,
    tech_spec_path: Path,
    mode: str,
    product_spec_path: Path | None = None,
    version_label: str | None = None,
    *,
    ticket_id: str = "",
    owns: Sequence[str] = (),
    extra_instructions: str = "",
    caused_by: str = "",
    parsed_spec: ParsedTechSpec | None = None,
) -> str:
    """Compile a focused lossless context packet for code-review, visual-review, cold art-review, or remediation."""
    if mode in ("remediation", "qg-fix"):
        return build_remediation_brief_markdown(
            repo_root,
            tech_spec_path,
            ticket_id or "REMEDIATION",
            owns=owns,
            extra_instructions=extra_instructions,
            caused_by=caused_by,
            product_spec_path=product_spec_path,
            version_label=version_label,
            parsed_spec=parsed_spec,
        )
    version = detect_version_label(tech_spec_path, version_label)
    if parsed_spec is not None:
        preamble, sections = parsed_spec.preamble, parsed_spec.sections
    else:
        tech_text = tech_spec_path.read_text(encoding="utf-8", errors="replace")
        preamble, sections = parse_markdown_sections(tech_text)
    decisions_path, default_review_decs, pivot_label = _profile_decision_config(repo_root)
    cited_decs = set(DEC_ID_RE.findall(preamble)) | default_review_decs
    decisions_slice = slice_decisions(
        decisions_path,
        version,
        cited_decs,
        pivot_section_title=pivot_label,
    )

    parts = [
        f"# Compiled Review Context Packet — {mode} ({version})",
        "",
        f"> Lossless verbatim slice generated by `orchestrator/build_ticket_brief.py` (mode=`{mode}`).",
    ]
    if mode == "art-review":
        parts.append(
            "> **COLD INDEPENDENCE (`PROC-004`):** Prior `tests/playtest/vX.Y.Z-visual-review.md` "
            "pass/fail verdicts are intentionally excluded. Score every candidate PNG fresh against "
            "`docs/references/` and `docs/art-direction.md`."
        )
    parts.extend(["", "## Technical Spec Header", preamble.strip(), "", "## Applicable Decisions", decisions_slice.strip()])

    art_secs = _select_all_art_contract_sections(sections)
    test_prose = _select_test_plan_prose_sections(sections)
    if mode == "code-review":
        overview = _select_overview_sections(sections, [])
        parts.extend(["", "## Overview & Contracts", *overview])
        if art_secs:
            parts.extend(["", "## Art Delivery Contracts", *art_secs])
        if test_prose:
            parts.extend(["", "## Test Plan Protocols", *test_prose])
    else:
        pt_secs = [s.body for s in sections if "automated playtests" in s.title.lower()]
        if product_spec_path and product_spec_path.is_file():
            sliced_prod = _slice_product_spec_for_review(product_spec_path, repo_root)
            if sliced_prod:
                parts.extend(["", "## Product Spec", sliced_prod])
        if art_secs:
            parts.extend(["", "## Art Delivery Contracts", *art_secs])
        if test_prose:
            parts.extend(["", "## Test Plan Protocols", *test_prose])
        if pt_secs:
            parts.extend(["", "## Automated Playtest Capture Scenarios", *pt_secs])
    return _enforce_brief_byte_cap("\n".join(parts).strip() + "\n")


def build_remediation_brief_markdown(
    repo_root: Path,
    tech_spec_path: Path,
    ticket_id: str,
    *,
    owns: Sequence[str] = (),
    extra_instructions: str = "",
    caused_by: str = "",
    product_spec_path: Path | None = None,
    version_label: str | None = None,
    parsed_spec: ParsedTechSpec | None = None,
) -> str:
    """Compile a tightly scoped context packet for REM*/QG-FIX remediation tickets instead of dumping a full review blob."""
    version = detect_version_label(tech_spec_path, version_label)
    if parsed_spec is not None:
        preamble, sections = parsed_spec.preamble, parsed_spec.sections
    else:
        tech_text = tech_spec_path.read_text(encoding="utf-8", errors="replace")
        preamble, sections = parse_markdown_sections(tech_text)
    scope_blob = " ".join([ticket_id, caused_by, *owns, extra_instructions])

    cited_arts = sorted(set(expand_prefixed_ids(scope_blob, {"ART"})))
    cited_checks = sorted(set(expand_prefixed_ids(scope_blob, {"T-CORE", "T-TOOL", "T-ENG", "LINT-ART", "PT"})))
    cited_acs = sorted(set(expand_prefixed_ids(scope_blob, {"F", "CE", "EC", "AC"})))
    cited_decs = set(DEC_ID_RE.findall(preamble)) | set(DEC_ID_RE.findall(scope_blob))

    decisions_path, _, pivot_label = _profile_decision_config(repo_root)
    decisions_slice = slice_decisions(
        decisions_path,
        version,
        cited_decs,
        include_art_rules=bool(cited_arts),
        pivot_section_title=pivot_label,
    )
    tech_rel = tech_spec_path.relative_to(repo_root).as_posix() if tech_spec_path.is_relative_to(repo_root) else tech_spec_path.as_posix()
    parts = [
        f"# Compiled Remediation Context Packet — {ticket_id} ({version})",
        "",
        f"> Scoped verbatim packet generated by `orchestrator/build_ticket_brief.py` (mode=`remediation`).",
        f"> Consult `{tech_rel}` or `docs/decisions.md` on demand only if a cross-section check is needed.",
        "",
        "## Remediation Scope",
        f"- **Ticket ID:** `{ticket_id}`",
        f"- **Caused By:** `{caused_by or 'N/A'}`",
        f"- **Owns:** {', '.join(f'`{p}`' for p in owns) if owns else 'See dispatch instructions'}",
        f"- **Referenced ART IDs:** {', '.join(cited_arts) if cited_arts else 'None'}",
        f"- **Referenced Checks:** {', '.join(cited_checks) if cited_checks else 'None'}",
        "",
        "## Technical Spec Header",
        preamble.strip(),
        "",
        "## Applicable Decisions",
        decisions_slice.strip(),
    ]

    minor_nums, major_nums = _expand_section_number_ranges(scope_blob)
    if minor_nums or major_nums:
        ov_blocks = _select_overview_sections(sections, [], scope_blob)
        if ov_blocks:
            parts.extend(["", "## Referenced Technical Overview Sections", *ov_blocks])

    if cited_arts:
        art_blocks = _select_art_sections(sections, cited_arts)
        if art_blocks:
            parts.extend(["", "## Linked Art Delivery Contracts", *art_blocks])

    if cited_checks:
        check_set = set(cited_checks)
        check_blocks: list[str] = []
        in_test = False
        for sec in sections:
            if sec.level == 2:
                in_test = sec.title.strip().lower() == "test plan"
                continue
            if not in_test:
                continue
            if _has_markdown_table(sec.body):
                filtered = _filter_table_lines_by_ids(sec.body, check_set)
                if filtered:
                    check_blocks.append(filtered)
        if check_blocks:
            parts.extend(["", "## Referenced Test Plan Checks", *check_blocks])

    if cited_arts or cited_acs:
        prod_slice = slice_product_spec(product_spec_path, set(cited_arts) | set(cited_acs))
        if prod_slice.strip():
            parts.extend(["", "## Referenced Product Spec Rows", prod_slice.strip()])

    return "\n".join(parts).strip() + "\n"


def resolve_default_brief_path(repo_root: Path, version_label: str, label: str) -> Path:
    """Return default gitignored output path under Saved/Logs/orchestrator/<version>/briefs/."""
    safe = re.sub(r"[^A-Za-z0-9._\-]", "_", label)
    return orchestrator_runtime_dir(repo_root) / version_label / "briefs" / f"{safe}.md"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Compile deterministic lossless Ticket Context Packets or dump ticket DAG JSON.")
    parser.add_argument("--repo-root", type=Path, default=None, help="Repository root path")
    parser.add_argument("--spec", type=Path, required=True, help="Path to docs/specs/vX.Y.Z-technical-spec.md")
    parser.add_argument("--product-spec", type=Path, default=None, help="Optional path to docs/specs/vX.Y.Z.md")
    parser.add_argument("--version", default=None, help="Optional version label override (e.g. v0.2.0)")
    parser.add_argument("--ticket", default=None, help="ARCH-NNN ticket ID to slice")
    parser.add_argument(
        "--mode",
        choices=("ticket", "code-review", "visual-review", "art-review"),
        default="ticket",
        help="Brief compilation mode (default: ticket)",
    )
    parser.add_argument("--output", type=Path, default=None, help="Output brief file path (defaults under Saved/Logs/orchestrator)")
    parser.add_argument("--json-plan", action="store_true", help="Print parsed ticket DAG JSON to stdout and exit")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    repo_root = find_repo_root(args.repo_root)
    tech_spec = args.spec if args.spec.is_absolute() else (repo_root / args.spec).resolve()
    prod_spec = None
    if args.product_spec is not None:
        prod_spec = args.product_spec if args.product_spec.is_absolute() else (repo_root / args.product_spec).resolve()
    version = detect_version_label(tech_spec, args.version)

    if args.json_plan:
        tickets = parse_technical_spec_tickets(tech_spec)
        payload: dict[str, Any] = {
            "version": version,
            "spec": tech_spec.relative_to(repo_root).as_posix() if tech_spec.is_relative_to(repo_root) else str(tech_spec),
            "tickets": [asdict(t) for t in tickets],
        }
        print(json.dumps(payload, indent=2))
        return 0

    if args.mode == "ticket":
        if not args.ticket:
            print("ERROR: --ticket ARCH-NNN is required in ticket mode.", file=sys.stderr)
            return 2
        content = build_ticket_brief_markdown(repo_root, tech_spec, args.ticket, prod_spec, version)
        out_path = args.output or resolve_default_brief_path(repo_root, version, args.ticket)
    else:
        content = build_review_brief_markdown(repo_root, tech_spec, args.mode, prod_spec, version)
        out_path = args.output or resolve_default_brief_path(repo_root, version, f"{args.mode}-{version}")

    atomic_write_text(out_path, content)
    print(f"BRIEF_WRITTEN path={out_path} bytes={len(content.encode('utf-8'))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
