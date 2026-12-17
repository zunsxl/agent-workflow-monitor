#!/usr/bin/env python3
"""Deterministic Section 4 post-run ticket audit and conflict-free branch integration CLI.

Subcommands:
- audit: Verify clean non-premature completion, git hygiene, strict Owns/Shared-edits
         file boundaries, baseline protection, watchdog alerts, and optional diff-scoped gates.
- merge: Merge a verified ticket branch into vX.Y.Z-impl conflict-free (auto-aborting on
         any conflict) and prune the finished isolated worktree.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from build_ticket_brief import parse_technical_spec_tickets  # noqa: E402
from strict_baseline import (  # noqa: E402
    extract_completion_report_json,
    extract_verdict_json,
    is_forbidden_harness_path,
    strip_fenced_blocks,
    validate_completion_report_payload,
    validate_verdict_payload,
)
from common import (  # noqa: E402
    FORBIDDEN_COMMIT_PREFIXES,
    OUTPUT_TRUNCATED_RE,
    ROLE_ROUTES,
    WIP_COMMIT_RE,
    expand_boundary_patterns,
    file_lock,
    find_repo_root,
    matches_boundary,
    normalize_role_key,
    orchestrator_runtime_dir,
    resolve_gitdir,
    run_git,
    valid_git_ref,
)

REPORT_MARKERS_RE = re.compile(
    r"(Completion Report|Ownership Audit|Verification Results|Proposed Material Decisions|"
    r"Overall Decision|Capture Table|Verdict\s*&\s*Scope|Remaining Findings)",
    re.I,
)
PREMATURE_IDLE_RE = re.compile(r"root agent idle;\s*waiting for", re.I)
CODE_REVIEW_APPROVED_RE = re.compile(
    r"^\s*(?:[-*+]\s+)?"
    r"(?:"
    r"[*`]{0,2}(?:overall\s+)?(?:verdict|decision)[*`]{0,2}\s*:\s*[*`]{0,2}\s*[*`]{0,2}APPROVED\b[*`]{0,2}(?!\s*[|/])"
    r"|[*`]{0,2}APPROVED\b[*`]{0,2}(?=\s*(?:$|[—–\-.:;!(]))"
    r")",
    re.IGNORECASE | re.MULTILINE,
)
CODE_REVIEW_NOT_APPROVED_RE = re.compile(
    r"^\s*(?:[-*+]\s+)?"
    r"(?:[*`]{0,2}(?:overall\s+)?(?:verdict|decision)[*`]{0,2}\s*:\s*[*`]{0,2}\s*)?"
    r"[*`]{0,2}NOT\s+APPROVED\b[*`]{0,2}",
    re.IGNORECASE | re.MULTILINE,
)
ALERT_SEVERITY_TOKENS: tuple[str, ...] = (
    "STALL_",
    "LIVELOCK_",
    "CRASH_DIALOG_DETECTED",
    "WARN_STALE_GIT_LOCK",
    "ALERT_PATTERN:",
    "WARN_LOW_DISK",
    "EXITED_PID_REUSED",
)


@dataclass
class AuditConfig:
    """Inputs for a deterministic Section 4 post-run audit."""

    repo_root: Path
    worktree: Path
    base_sha: str
    ticket_id: str
    role_key: str
    owns: list[str]
    shared_edits: list[str]
    log_file: Path | None = None
    spec_path: Path | None = None
    allow_baselines: bool = False
    run_gates: bool = False
    strict_schema: bool = False


@dataclass
class AuditResult:
    """Structured output of all deterministic post-run checks."""

    ticket_id: str
    passed: bool
    head_sha: str
    changed_files: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    checks: dict[str, Any] = field(default_factory=dict)


def _is_readonly_role(role_key: str) -> bool:
    route = ROLE_ROUTES.get(role_key)
    return bool(route and route.read_only)


def _load_exit_marker(repo_root: Path, ticket_id: str) -> dict[str, Any] | None:
    marker = orchestrator_runtime_dir(repo_root) / "active" / f"{ticket_id}.exit.json"
    if not marker.is_file():
        return None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _check_transcript(cfg: AuditConfig, exit_marker: dict[str, Any] | None) -> tuple[bool, list[str], dict[str, Any]]:
    failures: list[str] = []
    rc = exit_marker.get("exit_code") if exit_marker is not None else None
    marker_truncated = bool(exit_marker.get("output_truncated")) if exit_marker is not None else False
    info: dict[str, Any] = {
        "exit_code": rc,
        "report_present": False,
        "approved_clean": False,
        "output_truncated": marker_truncated,
        "exit_reason": str(exit_marker.get("exit_reason") or "") if exit_marker is not None else "",
        "truncated_after_clean_commit": False,
    }

    log_path = cfg.log_file
    if log_path is None and exit_marker and exit_marker.get("log_file"):
        log_path = Path(str(exit_marker["log_file"]))
    if log_path is None or not log_path.is_file():
        if rc is not None and rc != 0:
            failures.append(f"Non-zero child exit code: {rc}")
        failures.append(f"Missing archived child log transcript ({log_path or 'unspecified'})")
        return False, failures, info

    text = log_path.read_text(encoding="utf-8", errors="replace")
    output_truncated = marker_truncated or bool(OUTPUT_TRUNCATED_RE.search(text))
    info["output_truncated"] = output_truncated
    if output_truncated and rc != 0 and not info["exit_reason"]:
        info["exit_reason"] = "output_token_limit"

    is_ro = _is_readonly_role(cfg.role_key)
    verdict_json, vj_err = extract_verdict_json(text) if is_ro else (None, "")
    comp_json, cj_err = extract_completion_report_json(text) if not is_ro else (None, "")
    info["structured_schema_present"] = bool(verdict_json is not None or comp_json is not None)
    info["structured_schema_valid"] = False

    if verdict_json is not None:
        v_ok, v_errs = validate_verdict_payload(verdict_json)
        info["structured_schema_valid"] = v_ok
        if not v_ok:
            failures.extend(v_errs)
        elif str(verdict_json.get("verdict") or "").upper() == "FAIL":
            failures.append("Structured VERDICT_JSON reported verdict=FAIL.")
    elif comp_json is not None:
        c_ok, c_errs = validate_completion_report_payload(comp_json, expected_ticket=cfg.ticket_id)
        info["structured_schema_valid"] = c_ok
        if not c_ok:
            failures.extend(c_errs)
    elif cfg.strict_schema:
        failures.append(f"HARD_STRICT_SCHEMA_MISSING: {vj_err or cj_err}")

    stripped_text = strip_fenced_blocks(text)
    has_report = bool(info["structured_schema_present"] or REPORT_MARKERS_RE.search(stripped_text))
    info["report_present"] = has_report
    info["approved_clean"] = bool(
        (verdict_json is not None and str(verdict_json.get("verdict") or "").upper() == "PASS")
        or (
            bool(CODE_REVIEW_APPROVED_RE.search(stripped_text))
            and not bool(CODE_REVIEW_NOT_APPROVED_RE.search(stripped_text))
        )
    )

    if rc is not None and rc != 0 and not (rc == 1 and output_truncated):
        failures.append(f"Non-zero child exit code: {rc}")

    if not has_report:
        if output_truncated:
            failures.append(
                "OUTPUT_TOKEN_LIMIT_INCOMPLETE: model reached output token limit before emitting structured Completion Report / Review Verdict"
            )
        elif PREMATURE_IDLE_RE.search(text):
            failures.append("PREMATURE_EXIT_INCOMPLETE: transcript ended at 'root agent idle' without completion report")
        else:
            failures.append("PREMATURE_EXIT_INCOMPLETE: structured Completion Report / Review Verdict missing from transcript")
    return not failures, failures, info


def _check_git_hygiene(cfg: AuditConfig, approved_clean: bool) -> tuple[str, list[str], list[str]]:
    failures: list[str] = []
    if not valid_git_ref(cfg.base_sha):
        return "", [], [f"Invalid base_sha git ref: {cfg.base_sha!r}"]
    head_res = run_git(cfg.worktree, ["log", "-1", "--format=%H%x00%s", "HEAD"])
    if head_res.returncode != 0:
        return "", [], [f"Cannot resolve worktree HEAD: {head_res.stderr.strip()}"]
    head_raw = head_res.stdout.rstrip("\r\n")
    head_sha, _, head_subj = head_raw.partition("\x00")
    head_sha = head_sha.strip()
    head_subj = head_subj.strip()
    if not head_sha:
        return "", [], ["Cannot resolve worktree HEAD: empty git log output"]

    status_res = run_git(cfg.worktree, ["status", "--porcelain"])
    if status_res.stdout.strip():
        dirty = status_res.stdout.strip().splitlines()[:10]
        failures.append(f"Dirty worktree git status ({len(dirty)}+ entries): {'; '.join(dirty)}")

    gitdir = resolve_gitdir(cfg.worktree)
    if gitdir and gitdir.exists():
        locks = [p.name for p in gitdir.glob("*.lock")]
        if locks:
            failures.append(f"Stale git lock file(s) present: {', '.join(locks)}")

    diff_res = run_git(cfg.worktree, ["diff", "--name-only", f"{cfg.base_sha}..HEAD", "--"])
    if diff_res.returncode != 0:
        failures.append(f"git diff failed for {cfg.base_sha}..HEAD: {diff_res.stderr.strip()}")
        return head_sha, [], failures
    changed = [line.strip() for line in diff_res.stdout.splitlines() if line.strip()]

    is_readonly = _is_readonly_role(cfg.role_key)
    if is_readonly and (head_sha != cfg.base_sha or changed):
        failures.append(f"Read-only role {cfg.role_key} modified repository state ({len(changed)} files).")
    elif not is_readonly and head_sha == cfg.base_sha:
        if not (cfg.role_key == "code-reviewer" and approved_clean):
            failures.append("PREMATURE_EXIT_INCOMPLETE: authoring ticket made zero commits (HEAD == base_sha).")
    elif not is_readonly and head_sha != cfg.base_sha and WIP_COMMIT_RE.match(head_subj):
        failures.append(
            f"PREMATURE_EXIT_INCOMPLETE: HEAD ({head_sha[:8]}) is a WIP checkpoint commit ({head_subj!r}); resume verification and final commit required."
        )
    return head_sha, changed, failures


def _check_file_boundaries(cfg: AuditConfig, changed_files: Sequence[str]) -> list[str]:
    failures: list[str] = []
    allowed = expand_boundary_patterns(list(cfg.owns) + list(cfg.shared_edits))
    is_readonly = _is_readonly_role(cfg.role_key)
    for rel in changed_files:
        norm = rel.replace("\\", "/")
        if is_forbidden_harness_path(norm) or any(norm == pref.rstrip("/") or norm.startswith(pref) for pref in FORBIDDEN_COMMIT_PREFIXES):
            failures.append(f"Forbidden local/cache path committed: {norm}")
            continue
        if norm.startswith("tests/playtest/baselines/") and not cfg.allow_baselines:
            failures.append(f"Unauthorized baseline modification without --allow-baselines: {norm}")
            continue
        if is_readonly:
            failures.append(f"Read-only {cfg.role_key} changed file: {norm}")
        elif not allowed:
            failures.append(f"No Owns/Shared edits declared, but file changed: {norm}")
        elif not matches_boundary(norm, allowed):
            failures.append(f"Out-of-bounds edit outside Owns + Shared edits: {norm}")
    return failures


def _check_watchdog_alerts(repo_root: Path, ticket_id: str) -> list[str]:
    alerts_log = orchestrator_runtime_dir(repo_root) / "alerts.log"
    if not alerts_log.is_file():
        return []
    hits: list[str] = []
    ticket_re = re.compile(rf"\bticket={re.escape(ticket_id)}(?:\s|$)")
    for line in alerts_log.read_text(encoding="utf-8", errors="replace").splitlines():
        if ticket_re.search(line) and any(sev in line for sev in ALERT_SEVERITY_TOKENS):
            hits.append(line.strip())
    return hits


def _run_diff_gates(cfg: AuditConfig) -> tuple[bool, str]:
    gates_script = cfg.worktree / "quality-gates" / "run_gates.py"
    if not gates_script.is_file():
        return True, "quality-gates/run_gates.py not present (skipped)"
    cmd = [
        sys.executable,
        str(gates_script),
        "code-quality",
        "correctness-maintainability",
        "security-privacy",
        "--repo",
        str(cfg.worktree),
        "--base",
        cfg.base_sha,
        "--head",
        "HEAD",
    ]
    if cfg.spec_path:
        cmd.extend(["--spec", str(cfg.spec_path)])
    res = subprocess.run(cmd, cwd=str(cfg.worktree), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False)
    return res.returncode == 0, res.stdout.strip()


def run_ticket_audit(cfg: AuditConfig) -> AuditResult:
    """Execute all deterministic Section 4 checks for one completed child ticket."""
    failures: list[str] = []
    warnings: list[str] = []
    checks: dict[str, Any] = {}

    exit_marker = _load_exit_marker(cfg.repo_root, cfg.ticket_id)
    tr_ok, tr_fails, tr_info = _check_transcript(cfg, exit_marker)
    checks["transcript"] = tr_info
    failures.extend(tr_fails)

    head_sha, changed_files, git_fails = _check_git_hygiene(cfg, bool(tr_info.get("approved_clean")))
    checks["git_hygiene"] = {"head_sha": head_sha, "changed_count": len(changed_files), "passed": not git_fails}
    failures.extend(git_fails)

    bound_fails = _check_file_boundaries(cfg, changed_files)
    checks["file_boundaries"] = {"passed": not bound_fails, "violations": bound_fails}
    failures.extend(bound_fails)

    alert_hits = _check_watchdog_alerts(cfg.repo_root, cfg.ticket_id)
    checks["watchdog_alerts"] = {"count": len(alert_hits), "entries": alert_hits[-10:]}
    if alert_hits:
        warnings.append(f"Watchdog alerts recorded for {cfg.ticket_id} ({len(alert_hits)} line(s)) — verify resolution.")

    if cfg.run_gates and changed_files:
        gate_ok, gate_out = _run_diff_gates(cfg)
        checks["deterministic_gates"] = {"passed": gate_ok, "output_tail": gate_out.splitlines()[-20:]}
        if not gate_ok:
            failures.append("Diff-scoped deterministic quality gates failed (see checks.deterministic_gates).")

    # Safeguard for output-token-limit exit_code=1:
    # Only tolerate rc==1 when the child is an authoring ticket whose non-WIP commit,
    # clean worktree, strict file boundaries, completion report, and diff gates all passed.
    # Review-only roles and incomplete/uncommitted/WIP/dirty truncated runs MUST still fail.
    rc = tr_info.get("exit_code")
    is_truncated_exit_1 = bool(rc == 1 and tr_info.get("output_truncated"))
    is_review_role = _is_readonly_role(cfg.role_key) or cfg.role_key == "code-reviewer"
    if is_truncated_exit_1:
        if (
            not is_review_role
            and tr_ok
            and not git_fails
            and not bound_fails
            and not failures
            and head_sha
            and head_sha != cfg.base_sha
        ):
            tr_info["truncated_after_clean_commit"] = True
            warnings.append(
                "Output token limit reached during final Completion Report (exit_code=1), "
                "but clean non-WIP commit, strict file boundaries, and verification checks passed."
            )
        else:
            failures.append(
                "OUTPUT_TOKEN_LIMIT_INCOMPLETE: child exited with code 1 after hitting the output token limit "
                "before clean completion — checkpoint valid WIP edits (`dispatch.py checkpoint-wip`) and resume."
            )

    return AuditResult(
        ticket_id=cfg.ticket_id,
        passed=(not failures and tr_ok),
        head_sha=head_sha,
        changed_files=changed_files,
        failures=failures,
        warnings=warnings,
        checks=checks,
    )


def _resolve_boundaries(args: argparse.Namespace, repo_root: Path) -> tuple[str, list[str], list[str]]:
    owns = expand_boundary_patterns(args.owns or [])
    shared = expand_boundary_patterns(args.shared_edits or [])
    role_key = normalize_role_key(args.role) if args.role else ""
    if args.spec and (not owns or not role_key):
        spec_path = args.spec if args.spec.is_absolute() else (repo_root / args.spec).resolve()
        tickets = parse_technical_spec_tickets(spec_path)
        match = next((t for t in tickets if t.ticket_id == args.ticket), None)
        if match is not None:
            if not owns:
                owns = list(match.owns)
            if not shared:
                shared = list(match.shared_edits)
            if not role_key:
                role_key = match.role_key
    if not role_key:
        role_key = "implementer"
    return role_key, owns, shared


def cmd_audit(args: argparse.Namespace) -> int:
    repo_root = find_repo_root(args.repo_root)
    role_key, owns, shared = _resolve_boundaries(args, repo_root)
    spec_path = (args.spec if args.spec.is_absolute() else (repo_root / args.spec).resolve()) if args.spec else None
    cfg = AuditConfig(
        repo_root=repo_root,
        worktree=args.worktree.resolve(),
        base_sha=args.base_sha,
        ticket_id=args.ticket,
        role_key=role_key,
        owns=owns,
        shared_edits=shared,
        log_file=args.log_file.resolve() if args.log_file else None,
        spec_path=spec_path,
        allow_baselines=bool(args.allow_baselines),
        run_gates=bool(args.run_gates),
        strict_schema=bool(getattr(args, "strict_schema", False)),
    )
    res = run_ticket_audit(cfg)
    payload = {
        "ticket_id": res.ticket_id,
        "status": "PASS" if res.passed else "FAIL",
        "head_sha": res.head_sha,
        "changed_files": res.changed_files,
        "failures": res.failures,
        "warnings": res.warnings,
        "checks": res.checks,
    }
    print(json.dumps(payload, indent=2))
    return 0 if res.passed else 1


def cmd_merge(args: argparse.Namespace) -> int:
    repo_root = find_repo_root(args.repo_root)
    if not valid_git_ref(args.integration_branch):
        print(f"ERROR: Invalid integration branch ref: {args.integration_branch!r}", file=sys.stderr)
        return 2
    if not valid_git_ref(args.ticket_branch):
        print(f"ERROR: Invalid ticket branch ref: {args.ticket_branch!r}", file=sys.stderr)
        return 2

    lock_path = orchestrator_runtime_dir(repo_root) / "merge.lock"
    with file_lock(lock_path):
        status_res = run_git(repo_root, ["status", "--porcelain"])
        if status_res.stdout.strip():
            print("ERROR: Integration repository working tree is not clean. Refusing to merge.", file=sys.stderr)
            return 1

        co = run_git(repo_root, ["checkout", args.integration_branch])
        if co.returncode != 0:
            print(f"ERROR: Could not checkout {args.integration_branch}: {co.stderr.strip()}", file=sys.stderr)
            return 1

        msg = args.message or f"Merge {args.ticket_branch} into {args.integration_branch}"
        merge = run_git(repo_root, ["merge", "--no-ff", "-m", msg, args.ticket_branch], timeout=120)
        if merge.returncode != 0:
            run_git(repo_root, ["merge", "--abort"])
            print(
                json.dumps(
                    {
                        "merged": False,
                        "aborted": True,
                        "ticket_branch": args.ticket_branch,
                        "error": merge.stderr.strip() or merge.stdout.strip(),
                    },
                    indent=2,
                )
            )
            return 1

        new_head = run_git(repo_root, ["rev-parse", "HEAD"]).stdout.strip()
        pruned = False
        if args.worktree and not args.no_prune:
            wt_path = args.worktree.resolve()
            if wt_path.exists():
                rm = run_git(repo_root, ["worktree", "remove", "--", str(wt_path)], timeout=120)
                if rm.returncode == 0:
                    run_git(repo_root, ["worktree", "prune"])
                    pruned = True
        if args.ticket:
            exit_marker = orchestrator_runtime_dir(repo_root) / "active" / f"{args.ticket}.exit.json"
            exit_marker.unlink(missing_ok=True)

        print(
            json.dumps(
                {
                    "merged": True,
                    "integration_branch": args.integration_branch,
                    "ticket_branch": args.ticket_branch,
                    "new_head_sha": new_head,
                    "worktree_pruned": pruned,
                },
                indent=2,
            )
        )
        return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Deterministic Section 4 ticket audit and branch integration CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    pa = sub.add_parser("audit", help="Run deterministic post-run audit checks on a finished ticket worktree")
    pa.add_argument("--repo-root", type=Path, default=None)
    pa.add_argument("--worktree", type=Path, required=True)
    pa.add_argument("--base-sha", required=True)
    pa.add_argument("--ticket", required=True)
    pa.add_argument("--spec", type=Path, default=None)
    pa.add_argument("--role", default=None)
    pa.add_argument("--owns", nargs="*", default=None)
    pa.add_argument("--shared-edits", nargs="*", default=None)
    pa.add_argument("--log-file", type=Path, default=None)
    pa.add_argument("--allow-baselines", action="store_true")
    pa.add_argument("--run-gates", action="store_true")
    pa.add_argument("--strict-schema", action="store_true")

    pm = sub.add_parser("merge", help="Merge an audited ticket branch into vX.Y.Z-impl conflict-free and prune worktree")
    pm.add_argument("--repo-root", type=Path, default=None)
    pm.add_argument("--integration-branch", required=True)
    pm.add_argument("--ticket-branch", required=True)
    pm.add_argument("--worktree", type=Path, default=None)
    pm.add_argument("--ticket", default=None)
    pm.add_argument("--message", default=None)
    pm.add_argument("--no-prune", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "audit":
        return cmd_audit(args)
    return cmd_merge(args)


if __name__ == "__main__":
    raise SystemExit(main())
