"""Version-local dispatch history. A reset retires evidence, not attempt numbers."""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from common import atomic_write_json  # noqa: E402
from platform_proc import file_lock  # noqa: E402

_REVIEW_LOG_MAX_SCAN_BYTES = 2 * 1024 * 1024
_EXIT_ZERO_LINE_RE = re.compile(r"^=== ORCHESTRATOR CHILD EXIT code=0 utc=\S+ ===$")
_CHANGE_LOG_RE = re.compile(r"^(?:ARCH-|TASK-|REM\d*-|QG-|CR-FIX-|ART-FIX-|VISUAL-FIX-)")
_REMAINING_FINDINGS_RE = re.compile(r"Remaining Findings\s*:\s*[1-9]", re.IGNORECASE)
_VERDICT_LABELED_RE = re.compile(
    r"^\s*(?:[-+•]\s+)?(?:(?:overall\s+)?(?:verdict|decision)|overall)\s*:\s*"
    r"(PASS|FAIL|BLOCKED|NOT APPROVED|APPROVED|CHANGES APPLIED|REJECTED)\b",
    re.IGNORECASE,
)
_VERDICT_STANDALONE_POS_RE = re.compile(
    r"^\s*(?:[-+•]\s+)?(PASS|APPROVED|CHANGES APPLIED)\b(?!\s*[:=]\s*\d)",
    re.IGNORECASE,
)
_VERDICT_STANDALONE_NEG_RE = re.compile(
    r"^\s*(?:[-+•]\s+)?(FAIL|BLOCKED|NOT APPROVED|REJECTED)\b"
    r"(?!\s*(?:[:=]\s*(?:0\b|none\b|n/a\b)|\(\s*0\s*\)))",
    re.IGNORECASE,
)
_NEGATIVE_VERDICTS = frozenset({"FAIL", "BLOCKED", "REJECTED", "NOT APPROVED"})


def dispatch_logs(directory: Path, ticket: str) -> list[Path]:
    # A prefix glob alone also matches e.g. ARCH-001-FIX when resetting ARCH-001.
    if not directory.is_dir():
        return []
    pattern = re.compile(rf"{re.escape(ticket)}-\d+(?:-\d{{6}})?\.log")
    found: list[Path] = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name.endswith(".log") and pattern.fullmatch(entry.name):
                    found.append(Path(entry.path))
    except OSError:
        return []
    found.sort()
    return found


def dispatch_header(path: Path) -> dict[str, str]:
    with path.open("rb") as fh:
        text = fh.read(8192).decode("utf-8", errors="replace").split("===================================", 1)[0]
    headers = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep and key in {"Ticket ID", "Run ID", "Base SHA", "Attempt", "Caused By", "Downstream Owner", "Packet SHA256"}:
            headers[key] = value.strip()
    return headers


def _high_water(directory: Path, ticket: str, *, min_mtime_ns: int | None = None) -> int:
    if not directory.is_dir():
        return 0
    pattern = re.compile(rf"{re.escape(ticket)}-\d+(?:-\d{{6}})?\.log")
    matched_count = 0
    highest = 0
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.name.endswith(".log") or not pattern.fullmatch(entry.name):
                    continue
                matched_count += 1
                if min_mtime_ns is not None:
                    try:
                        if entry.stat().st_mtime_ns < min_mtime_ns:
                            continue
                    except OSError:
                        continue
                try:
                    raw = dispatch_header(Path(entry.path)).get("Attempt", "")
                except OSError:
                    continue
                if raw.isdecimal():
                    highest = max(highest, int(raw))
    except OSError:
        return 0
    # Legacy stage logs have no Attempt header.
    return max(highest, matched_count)


def record_attempt(directory: Path, ticket: str, minimum: int | None = None) -> int:
    """Reserve a unique number, or checkpoint the existing high-water mark before reset."""
    directory.mkdir(parents=True, exist_ok=True)
    counter = directory / "attempts.json"
    with file_lock(directory / "attempts.lock"):
        counter_mtime_ns: int | None = None
        if counter.exists():
            try:
                counter_mtime_ns = counter.stat().st_mtime_ns
                counts = json.loads(counter.read_text(encoding="utf-8"))
                if not isinstance(counts, dict):
                    counts = {}
            except (OSError, json.JSONDecodeError):
                counts = {}
        else:
            counts = {}
        recorded = counts.get(ticket)
        skip_before = counter_mtime_ns if (recorded is not None and counter_mtime_ns is not None) else None
        prior = max(int(recorded or 0), _high_water(directory, ticket, min_mtime_ns=skip_before))
        counts[ticket] = prior if minimum is None else max(minimum, prior + 1)
        atomic_write_json(counter, counts)
        return counts[ticket]


def _scan_review_log_bounded(log_path: Path) -> tuple[bool, list[str], bool]:
    """Stream a review log line-by-line (bounded to tail window) without multi-copy memory spikes."""
    try:
        size = log_path.stat().st_size
    except OSError:
        return False, [], False

    verdicts: list[str] = []
    has_remaining_findings = False
    last_non_empty = ""

    in_fence = False
    with log_path.open("rb") as fh:
        if size > _REVIEW_LOG_MAX_SCAN_BYTES:
            fh.seek(size - _REVIEW_LOG_MAX_SCAN_BYTES)
            # Discard partial first line after mid-file seek
            fh.readline()
        for raw_line in fh:
            raw_str = raw_line.decode("utf-8", errors="replace")
            raw_stripped = raw_str.strip()
            if not raw_stripped:
                continue
            last_non_empty = raw_stripped.replace("*", "").replace("`", "")
            if raw_stripped.startswith("```") or raw_stripped.startswith("~~~"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            line = raw_str.replace("*", "").replace("`", "")
            if _REMAINING_FINDINGS_RE.search(line):
                has_remaining_findings = True
            m = _VERDICT_LABELED_RE.match(line)
            if m:
                verdicts.append(m.group(1).upper())
                continue
            m = _VERDICT_STANDALONE_NEG_RE.match(line)
            if m:
                verdicts.append(m.group(1).upper())
                continue
            m = _VERDICT_STANDALONE_POS_RE.match(line)
            if m:
                verdicts.append(m.group(1).upper())

    exited_clean = bool(_EXIT_ZERO_LINE_RE.match(last_non_empty))
    return exited_clean, verdicts, has_remaining_findings


def check_review_chain(directory: Path, sha: str, *, release: bool) -> None:
    """Recheck standalone CLI handoffs against the same integration and live evidence."""
    v = directory.name
    required = {
        "STAGE1-GATES": ["STAGE1-GATES", f"STAGE1-GATES-{v}", f"QUALITY-GATES-{v}"],
        "REVIEW-ART": ["REVIEW-ART", f"ART-REVIEW-{v}", f"REVIEW-ART-{v}"],
    }
    if release:
        required["CODE-REVIEW"] = ["CODE-REVIEW", f"CODE-REVIEW-{v}"]

    # List the version directory ONCE instead of running 11+ separate globs.
    log_entries: list[tuple[Path, str, int]] = []
    changes: list[int] = []
    if directory.is_dir():
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if not entry.name.endswith(".log"):
                        continue
                    try:
                        mtime_ns = entry.stat().st_mtime_ns
                    except OSError:
                        continue
                    path = Path(entry.path)
                    log_entries.append((path, entry.name, mtime_ns))
                    if _CHANGE_LOG_RE.match(entry.name):
                        changes.append(mtime_ns)
        except OSError:
            pass

    resets_dir = directory / ".monitor-resets"
    if resets_dir.is_dir():
        try:
            with os.scandir(resets_dir) as entries:
                for entry in entries:
                    if not entry.name.endswith(".reset"):
                        continue
                    stem = entry.name[:-6]
                    if stem not in ("RELEASE-LOCK", "CODE-REVIEW"):
                        try:
                            changes.append(entry.stat().st_mtime_ns)
                        except OSError:
                            continue
        except OSError:
            pass

    threshold = max(changes, default=0)
    latest_review = 0
    for stage, names in required.items():
        stage_pat = re.compile(rf"(?:{'|'.join(re.escape(name) for name in names)})-\d+(?:-\d{{6}})?\.log")
        candidates = [item for item in log_entries if stage_pat.fullmatch(item[1])]
        if not candidates:
            raise ValueError(f"Missing {stage} evidence")
        log, _, changed = max(candidates, key=lambda item: item[2])
        if dispatch_header(log).get("Base SHA") != sha or changed < threshold:
            raise ValueError(f"Stale {stage} evidence")
        exited_clean, verdicts, has_remaining = _scan_review_log_bounded(log)
        if not exited_clean:
            raise ValueError(f"Incomplete or failed {stage}")
        allowed = {"APPROVED", "CHANGES APPLIED"} if stage == "CODE-REVIEW" else {"PASS"}
        if not verdicts or verdicts[-1] not in allowed or _NEGATIVE_VERDICTS.intersection(verdicts):
            raise ValueError(f"Missing or negative {stage} verdict")
        if stage == "CODE-REVIEW" and (changed < latest_review or has_remaining):
            raise ValueError("Code review is stale or has outstanding findings")
        latest_review = max(latest_review, changed)


def reserve_dispatch(directory: Path, ticket: str, minimum: int = 1) -> tuple[int, str, Path]:
    """Keep the monitor's second-resolution filename format without overwriting a fast retry."""
    attempt = record_attempt(directory, ticket, minimum)
    stamp = datetime.now(timezone.utc)
    while True:
        stem = f"{ticket}-{stamp:%Y%m%d-%H%M%S}"
        path = directory / f"{stem}.log"
        try:
            path.touch(exist_ok=False)
        except FileExistsError:
            stamp += timedelta(seconds=1)
            continue
        return attempt, f"{stem}-{secrets.token_hex(2)}", path
