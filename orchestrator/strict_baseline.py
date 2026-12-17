#!/usr/bin/env python3
"""Shared Hard-Strict Baseline validators, hold/infra detectors, and hygiene helpers.

Used across BOTH orchestration tracks (Track A/Persistence PR pipeline and Track B DAG pipeline)
to enforce deterministic verification at every handoff edge:
- Machine-validated VERDICT_JSON and COMPLETION_REPORT_JSON schemas
- Explicit PR merge-hold detection ([VERIFY], Review only, Hold merge, DO NOT MERGE)
- Infrastructure/environment error classification (fail-fast without spawning AI remediation)
- Forbidden harness-path commit protection (.workflow-monitor, .env.local, Saved/, etc.)
- Log/command credential redaction and fenced-block stripping
"""

from __future__ import annotations

import json
import re
from typing import Any

# Paths that MUST NEVER be staged or committed by automated workers/remediators.
FORBIDDEN_HARNESS_PATHS: tuple[str, ...] = (
    ".workflow-monitor",
    ".orchestrator/",
    ".env.local",
    "Saved/",
    "Intermediate/",
    "DerivedDataCache/",
    "Binaries/",
)

# PR title markers accepted by the automated PR verification / release pipeline.
VERIFY_ONLY_MARKERS: tuple[str, ...] = ("[VERIFY]", "[REVIEW-ONLY]", "[REVIEW ONLY]")
AUTO_RELEASE_MARKERS: tuple[str, ...] = ("[AUTO-RELEASE]", "[PERSISTENT]", "[PERSISTENCE]")

_FENCED_CODE_BLOCK_RE = re.compile(
    r"(?ms)^[ \t]*(?:`{3,}|~{3,})[^\n]*\n.*?^[ \t]*(?:`{3,}|~{3,})[ \t]*$"
)

_VERDICT_JSON_BLOCK_RE = re.compile(
    r"(?ms)VERDICT_JSON\s*:\s*\n[ \t]*```(?:json)?[ \t]*\n(.*?)\n[ \t]*```"
)

_COMPLETION_REPORT_JSON_BLOCK_RE = re.compile(
    r"(?ms)COMPLETION_REPORT_JSON\s*:\s*\n[ \t]*```(?:json)?[ \t]*\n(.*?)\n[ \t]*```"
)

_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")

# Explicit human merge/release hold directives in PR title or body.
_MERGE_HOLD_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\[\s*(?:VERIFY|REVIEW[-_\s]*ONLY|HOLD|DO\s+NOT\s+MERGE|DNM|WIP)\s*\]"),
    re.compile(r"(?im)^\s*(?:\*\*|__)?\s*review\s+only\b"),
    re.compile(r"(?i)\b(?:please\s+)?hold\s+(?:the\s+)?(?:merge|release)(?:\s+and\s+(?:merge|release))?\b"),
    re.compile(r"(?i)\bdo\s+not\s+(?:auto[- ]?)?merge\b"),
    re.compile(r"(?i)\bdo\s+not\s+(?:auto[- ]?)?release\b"),
    re.compile(r"(?i)\bmerge(?:/release|\s+and\s+release)?\s+remains?\s+on\s+hold\b"),
    re.compile(r"(?im)^\s*WIP\s*[:\-]"),
)

# Infrastructure / missing-tool / broken-environment signatures that AI code remediation cannot fix.
_INFRA_ERROR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\[WinError\s+2\]", re.I),
    re.compile(r"\[Errno\s+2\]\s*No\s+such\s+file\s+or\s+directory", re.I),
    re.compile(r"\bFileNotFoundError\b"),
    re.compile(r"\bModuleNotFoundError\s*:\s*No\s+module\s+named\b", re.I),
    re.compile(r"\bImportError\s*:\s*No\s+module\s+named\b", re.I),
    re.compile(r"is\s+not\s+recognized\s+as\s+an\s+internal\s+or\s+external\s+command", re.I),
    re.compile(r":\s*command\s+not\s+found\b", re.I),
    re.compile(r"\bNo\s+deterministic\s+quality[- ]gate\s+script\b", re.I),
    re.compile(r"\bFailed\s+to\s+run\s+quality\s+gates:\s*\[WinError", re.I),
)

_CREDENTIAL_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(\bttyd\b[^\n]*?\s+-c\s+)(\S+)"), r"\1<REDACTED>"),
    (re.compile(r"((?:--token|--password|--api-key|-p)\s+)(\S+)", re.I), r"\1<REDACTED>"),
    (re.compile(r"((?:Authorization\s*:\s*Bearer|api[_-]?key|token|secret|password)\s*[=:]\s*)(\S+)", re.I), r"\1<REDACTED>"),
    (re.compile(r"\b(ghp_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,})\b"), "<REDACTED_SECRET>"),
)


def strip_fenced_blocks(text: str) -> str:
    """Remove fenced Markdown code blocks so quoted examples cannot spoof verdict scanners."""
    if not text:
        return ""
    return _FENCED_CODE_BLOCK_RE.sub("", text)


def sanitize_command_line(text: str) -> str:
    """Redact credentials, tokens, and ttyd basic-auth pairs before writing logs."""
    out = str(text or "")
    for pat, repl in _CREDENTIAL_REDACT_PATTERNS:
        out = pat.sub(repl, out)
    return out


def is_forbidden_harness_path(rel_path: str) -> bool:
    """Return True if a repo-relative path is local harness/cache state that must never be committed."""
    norm = str(rel_path or "").strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return False
    for pref in FORBIDDEN_HARNESS_PATHS:
        p = pref.rstrip("/")
        if norm == p or norm.startswith(p + "/"):
            return True
    if norm.endswith(".lock") or norm.endswith(".exit.json"):
        return True
    return False


def detect_pr_merge_hold(title: str = "", body: str = "") -> tuple[bool, str]:
    """Detect whether a PR explicitly requests verification-only / merge hold."""
    title_s = str(title or "").strip()
    body_s = str(body or "").strip()
    for pat in _MERGE_HOLD_PATTERNS:
        m = pat.search(title_s)
        if m:
            return True, f"PR title hold directive matched: {m.group(0)!r}"
    # Strip fenced code blocks from PR body so code snippets don't false-trigger hold detection
    clean_body = strip_fenced_blocks(body_s)
    for pat in _MERGE_HOLD_PATTERNS:
        m = pat.search(clean_body)
        if m:
            return True, f"PR body hold directive matched: {m.group(0)!r}"
    return False, ""


def is_infra_or_env_error(text: str, returncode: int | None = None) -> tuple[bool, str]:
    """Classify tool/environment failures that MUST fail fast instead of triggering AI remediation."""
    if returncode == 127:
        return True, "Executable not found (exit 127)."
    sample = str(text or "")
    for pat in _INFRA_ERROR_PATTERNS:
        m = pat.search(sample)
        if m:
            return True, f"Environment/toolchain failure detected ({m.group(0).strip()})."
    return False, ""


def extract_verdict_json(text: str) -> tuple[dict[str, Any] | None, str]:
    """Extract the last VERDICT_JSON fenced JSON object from reviewer output."""
    if not text:
        return None, "Empty reviewer output."
    matches = _VERDICT_JSON_BLOCK_RE.findall(text)
    if not matches:
        return None, "Missing VERDICT_JSON fenced block."
    raw = matches[-1].strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f"Invalid VERDICT_JSON JSON syntax: {exc}"
    if not isinstance(parsed, dict):
        return None, "VERDICT_JSON must be a JSON object."
    return parsed, ""


def validate_verdict_payload(
    payload: dict[str, Any],
    *,
    expected_role: str = "",
    expected_head_sha: str = "",
) -> tuple[bool, list[str]]:
    """Strictly validate a VERDICT_JSON payload against schema/verdict.schema.json invariants."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return False, ["VERDICT_JSON payload must be an object."]

    required = (
        "schemaVersion",
        "role",
        "verdict",
        "head_sha",
        "merge_hold_detected",
        "checks_run",
        "blocking_issues",
    )
    for key in required:
        if key not in payload:
            errors.append(f"VERDICT_JSON missing required field '{key}'.")

    if payload.get("schemaVersion") != 1:
        errors.append(f"VERDICT_JSON schemaVersion must be 1, got {payload.get('schemaVersion')!r}.")

    role = str(payload.get("role") or "").strip()
    if role not in ("code-reviewer", "art-reviewer"):
        errors.append(f"VERDICT_JSON invalid role {role!r}.")
    elif expected_role and role != expected_role:
        errors.append(f"VERDICT_JSON role {role!r} does not match expected {expected_role!r}.")

    verdict = str(payload.get("verdict") or "").strip().upper()
    if verdict not in ("PASS", "FAIL", "SKIP"):
        errors.append(f"VERDICT_JSON invalid verdict {verdict!r} (must be PASS|FAIL|SKIP).")

    head_sha = str(payload.get("head_sha") or "").strip()
    if not _HEX_SHA_RE.match(head_sha):
        errors.append(f"VERDICT_JSON head_sha {head_sha!r} is not a valid 7-40 char git hex SHA.")
    elif expected_head_sha:
        exp = expected_head_sha.strip().lower()
        got = head_sha.lower()
        if not (exp.startswith(got) or got.startswith(exp)):
            errors.append(f"VERDICT_JSON head_sha {got[:12]} does not match reviewed HEAD {exp[:12]}.")

    if not isinstance(payload.get("merge_hold_detected"), bool):
        errors.append("VERDICT_JSON merge_hold_detected must be a boolean.")

    checks = payload.get("checks_run")
    if not isinstance(checks, list):
        errors.append("VERDICT_JSON checks_run must be a list.")
    else:
        for idx, chk in enumerate(checks):
            if not isinstance(chk, dict):
                errors.append(f"VERDICT_JSON checks_run[{idx}] must be an object.")
                continue
            if not str(chk.get("name") or "").strip():
                errors.append(f"VERDICT_JSON checks_run[{idx}].name is required.")
            if str(chk.get("status") or "").strip().upper() not in ("PASS", "FAIL", "SKIP", "NOT_RUN"):
                errors.append(f"VERDICT_JSON checks_run[{idx}].status invalid: {chk.get('status')!r}.")

    blocking = payload.get("blocking_issues")
    if not isinstance(blocking, list):
        errors.append("VERDICT_JSON blocking_issues must be a list.")
    else:
        for idx, issue in enumerate(blocking):
            if not isinstance(issue, dict):
                errors.append(f"VERDICT_JSON blocking_issues[{idx}] must be an object.")
                continue
            sev = str(issue.get("severity") or "").strip().upper()
            if sev not in ("CRITICAL", "HIGH"):
                errors.append(f"VERDICT_JSON blocking_issues[{idx}].severity must be CRITICAL or HIGH.")
            for fld in ("path", "summary", "fix"):
                if not str(issue.get(fld) or "").strip():
                    errors.append(f"VERDICT_JSON blocking_issues[{idx}].{fld} is required.")
        if blocking and verdict != "FAIL":
            errors.append(f"VERDICT_JSON contradiction: {len(blocking)} blocking_issues present but verdict={verdict!r} (must be FAIL).")

    return not errors, errors


def extract_completion_report_json(text: str) -> tuple[dict[str, Any] | None, str]:
    """Extract the last COMPLETION_REPORT_JSON fenced JSON object from worker output."""
    if not text:
        return None, "Empty worker output."
    matches = _COMPLETION_REPORT_JSON_BLOCK_RE.findall(text)
    if not matches:
        return None, "Missing COMPLETION_REPORT_JSON fenced block."
    raw = matches[-1].strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f"Invalid COMPLETION_REPORT_JSON syntax: {exc}"
    if not isinstance(parsed, dict):
        return None, "COMPLETION_REPORT_JSON must be a JSON object."
    return parsed, ""


def validate_completion_report_payload(
    payload: dict[str, Any],
    *,
    expected_ticket: str = "",
    expected_commit_sha: str = "",
) -> tuple[bool, list[str]]:
    """Strictly validate a COMPLETION_REPORT_JSON payload against schema/completion-report.schema.json."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return False, ["COMPLETION_REPORT_JSON payload must be an object."]

    required = (
        "schemaVersion",
        "ticket_id",
        "role",
        "branch",
        "commit_sha",
        "files_modified",
        "verification_results",
        "blockers",
    )
    for key in required:
        if key not in payload:
            errors.append(f"COMPLETION_REPORT_JSON missing required field '{key}'.")

    if payload.get("schemaVersion") != 1:
        errors.append(f"COMPLETION_REPORT_JSON schemaVersion must be 1, got {payload.get('schemaVersion')!r}.")

    tid = str(payload.get("ticket_id") or "").strip()
    if not tid:
        errors.append("COMPLETION_REPORT_JSON ticket_id is required.")
    elif expected_ticket and tid != expected_ticket:
        errors.append(f"COMPLETION_REPORT_JSON ticket_id {tid!r} != expected {expected_ticket!r}.")

    role = str(payload.get("role") or "").strip()
    if role not in ("implementer", "technical-artist"):
        errors.append(f"COMPLETION_REPORT_JSON invalid role {role!r}.")

    sha = str(payload.get("commit_sha") or "").strip()
    if not _HEX_SHA_RE.match(sha):
        errors.append(f"COMPLETION_REPORT_JSON commit_sha {sha!r} invalid.")
    elif expected_commit_sha:
        exp = expected_commit_sha.strip().lower()
        got = sha.lower()
        if not (exp.startswith(got) or got.startswith(exp)):
            errors.append(f"COMPLETION_REPORT_JSON commit_sha {got[:12]} != HEAD {exp[:12]}.")

    vr = payload.get("verification_results")
    if not isinstance(vr, list) or not vr:
        errors.append("COMPLETION_REPORT_JSON verification_results must be a non-empty list.")
    else:
        for idx, item in enumerate(vr):
            if not isinstance(item, dict):
                errors.append(f"COMPLETION_REPORT_JSON verification_results[{idx}] must be an object.")
                continue
            for fld in ("command", "summary"):
                if not str(item.get(fld) or "").strip():
                    errors.append(f"COMPLETION_REPORT_JSON verification_results[{idx}].{fld} is required.")
            st = str(item.get("status") or "").strip().upper()
            if st not in ("PASS", "FAIL", "SKIP", "NOT_RUN"):
                errors.append(f"COMPLETION_REPORT_JSON verification_results[{idx}].status invalid: {st!r}.")

    if not isinstance(payload.get("files_modified"), list):
        errors.append("COMPLETION_REPORT_JSON files_modified must be a list.")
    if not isinstance(payload.get("blockers"), list):
        errors.append("COMPLETION_REPORT_JSON blockers must be a list.")

    return not errors, errors
