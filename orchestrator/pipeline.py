#!/usr/bin/env python3
"""End-to-end Autonomous Spec -> Architect -> Orchestrator Pipeline Controller.

Triggered by `agent-workflow-monitor` (or CLI) once a `vX.Y.Z-spec` PR is detected:
1. Resolves effective role model routing (`UI overrides` > `Product Spec overrides` > `ROLE_ROUTES` defaults)
   and writes gitignored `Saved/Logs/orchestrator/<version>/run-overrides.json`.
2. Ensures Watchdog v5.1 is running (`orchestrator/watchdog.py ensure`).
3. Stage 1 (`SOFTWARE-ARCHITECT`, Single-Agent Self-Loop):
   - Cuts an isolated selective-LFS worktree on `vX.Y.Z-spec`
   - Dispatches headless native CLI (`agy` or `codex`) with dynamically hydrated `zunsxl/agents` + `project-profile.json` instructions
   - Grants delegated authority to resolve genuine product/budget tradeoffs with detailed rationale logged
     in `docs/decisions.md`, `## Risks and Technical Decisions`, and the PR summary comment
   - Verifies `docs/specs/<version>-technical-spec.md` exists, is `Status: Approved`, and passes
     `requirements-architecture` + `security-privacy` deterministic quality gates
4. Stage 2 (`ORCHESTRATOR` Handoff):
   - Dispatches deterministic Python wave controller / native CLI (`agy` or `codex`) to execute the approved technical spec Execution Plan
     end-to-end on `<version>-impl` through Stage 3 merge, Win64 Shipping build, release, and cleanup.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import io
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from common import (  # noqa: E402
    FORBIDDEN_COMMIT_PREFIXES,
    ROLE_ALIASES,
    ROLE_ROUTES,
    VALID_THINKING_LEVELS,
    WATCHDOG_PROFILES,
    atomic_write_json,
    atomic_write_text,
    clean_pi_child_env,
    detect_output_truncation,
    find_repo_root,
    load_run_overrides,
    load_stage_auto_start,
    load_stage_remediation_passes,
    load_waive_perf_checks,
    orchestrator_runtime_dir,
    parse_spec_model_overrides,
    pid_alive,
    pid_matches_identity,
    proc_start_ticks,
    project_worktree_prefix,
    resolve_gitdir,
    resolve_role_doc_path,
    resolve_role_routing,
    run_git,
    safe_getpgid,
    terminate_process_tree,
    utc_now_iso,
    valid_git_ref,
)
from platform_proc import pid_alive as _platform_pid_alive  # noqa: E402
import audit as orch_audit  # noqa: E402
import dispatch as orch_dispatch  # noqa: E402
from build_ticket_brief import parse_technical_spec_tickets  # noqa: E402
from run_history import check_review_chain, dispatch_header, dispatch_logs, record_attempt, reserve_dispatch  # noqa: E402
from usage_stream import run_streaming_agent  # noqa: E402

STATUS_APPROVED_RE = re.compile(r"^\s*\*{0,2}Status\s*:?\*{0,2}\s*:?\s*Approved\b", re.IGNORECASE | re.MULTILINE)
_LOG_NOISE_LINE_RE = re.compile(r"^(?:\[turn \d+\] tool=|Packet receipt SHA256:)")
_HANDOFF_GATE_PASS_CACHE: dict[tuple[str, tuple[str, ...], str], bool] = {}


def _pid_is_live(pid: int, expected_start_ticks: Any = None) -> bool:
    """Check PID liveness + identity while respecting unit test mocks on `pipeline.pid_alive`."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if pid_alive is _platform_pid_alive:
        return pid_matches_identity(pid, expected_start_ticks)
    if not pid_alive(pid):
        return False
    if expected_start_ticks is None or str(expected_start_ticks).strip() == "":
        return True
    try:
        expected = int(expected_start_ticks)
    except (TypeError, ValueError):
        return True
    if expected <= 0:
        return True
    actual = proc_start_ticks(pid)
    return actual is None or actual == expected


def _safe_read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _meta_matches_version(meta: dict[str, Any], version: str) -> bool:
    if not version or version == "default":
        return True
    mver = str(meta.get("version") or "").strip()
    if mver:
        return mver == version
    for field in ("branch", "log_file"):
        raw = str(meta.get(field) or "").replace("\\", "/")
        if not raw:
            continue
        m = re.search(r"(?:^|/)(v\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+?)?)(?:-(?:spec|impl)(?:-|$)|/)", raw)
        if m:
            return m.group(1) == version
    return True


def pipeline_state_path(repo_root: Path, version: str) -> Path:
    return orchestrator_runtime_dir(repo_root) / version / "pipeline-state.json"


def run_overrides_path(repo_root: Path, version: str) -> Path:
    return orchestrator_runtime_dir(repo_root) / version / "run-overrides.json"


def _load_profile_instructions(repo_root: Path, profile_name: str) -> str:
    """Dynamically hydrate role instructions from ``zunsxl/agents`` + ``<repo>/project-profile.json``."""
    import agent_runtime

    rendered = agent_runtime.hydrate_role_profile(profile_name, repo_root).get("rendered") or ""
    return rendered.strip()


def _read_spec_text_from_ref(repo_root: Path, branch: str, version: str) -> str:
    rel = f"docs/specs/{version}.md"
    for ref in (f"origin/{branch}", branch, "HEAD"):
        res = run_git(repo_root, ["show", f"{ref}:{rel}"], timeout=10)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout
    local_p = repo_root / rel
    if local_p.is_file():
        return local_p.read_text(encoding="utf-8", errors="replace")
    return ""


def compute_effective_overrides(
    spec_text: str,
    ui_overrides: dict[str, Any] | None = None,
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]]:
    """Merge overrides with precedence: UI > Product Spec > ROLE_ROUTES defaults.

    Returns (effective_roles_map, spec_overrides_map).
    """
    spec_ov = parse_spec_model_overrides(spec_text)
    ui_clean: dict[str, dict[str, str]] = {}
    if isinstance(ui_overrides, dict):
        raw_roles = ui_overrides.get("roles", ui_overrides)
        raw_sources = ui_overrides.get("sources") if isinstance(ui_overrides.get("sources"), dict) else {}
        if isinstance(raw_roles, dict):
            for k, v in raw_roles.items():
                if not isinstance(v, dict):
                    continue
                rk = ROLE_ALIASES.get(str(k).strip().lower())
                if not rk:
                    continue
                src = str(raw_sources.get(k) or raw_sources.get(rk) or "custom").strip().lower()
                if src == "default":
                    continue
                entry: dict[str, str] = {}
                for field in ("provider", "model", "thinking"):
                    val = str(v.get(field) or "").strip()
                    if val and val.lower() not in ("default", "none", "-", "—"):
                        if field == "thinking" and val.lower() not in VALID_THINKING_LEVELS:
                            continue
                        entry[field] = val.lower() if field == "thinking" else val
                if entry:
                    ui_clean[rk] = entry

    effective: dict[str, dict[str, str]] = {}
    for role_key in ROLE_ROUTES:
        s_ov = spec_ov.get(role_key, {})
        u_ov = ui_clean.get(role_key, {})
        p, m, t = resolve_role_routing(
            role_key,
            runtime="auto",
            cli_provider=u_ov.get("provider") or s_ov.get("provider"),
            cli_model=u_ov.get("model") or s_ov.get("model"),
            cli_thinking=u_ov.get("thinking") or s_ov.get("thinking"),
        )
        source = "custom" if role_key in ui_clean else ("spec" if role_key in spec_ov else "default")
        effective[role_key] = {
            "provider": p,
            "model": m,
            "thinking": t,
            "source": source,
        }
    return effective, spec_ov


def _extract_agent_output_body(log_path: Path, max_chars: int = 24000) -> str:
    """Extract the clean model output body from a dispatch log (stripping header/footer and tool noise)."""
    if not log_path.is_file():
        return ""
    text = log_path.read_text(encoding="utf-8", errors="replace")
    sep = "==================================="
    if sep in text:
        text = text.split(sep, 1)[1]
    exit_marker = "\n=== ORCHESTRATOR CHILD EXIT "
    if exit_marker in text:
        text = text.rsplit(exit_marker, 1)[0]
    filtered_lines = [ln for ln in text.splitlines() if not _LOG_NOISE_LINE_RE.match(ln)]
    body = "\n".join(filtered_lines).strip()
    if body.startswith("{") and "'response':" in body:
        try:
            parsed_dict = ast.literal_eval(body)
        except (ValueError, SyntaxError):
            parsed_dict = None
        if isinstance(parsed_dict, dict) and isinstance(parsed_dict.get("response"), str):
            body = parsed_dict["response"].strip()
    if len(body) > max_chars:
        body = f"[... truncated to last {max_chars} chars; full log at {log_path} ...]\n" + body[-max_chars:]
    return body


def _parse_cold_review_outcome(text: str, step_tag: str) -> tuple[str, int | None, int | None]:
    """Extract (status, findings, accepted) from the latest `[<STEP_TAG>] COLD-REVIEW: ...` line."""
    pattern = re.compile(
        rf"\[{re.escape(step_tag)}\]\s+COLD-REVIEW:\s*pass=\d+\s+status=([A-Z_-]+)"
        r"(?:\s+findings=(\d+))?(?:\s+accepted=(\d+))?",
        re.IGNORECASE,
    )
    matches = list(pattern.finditer(text or ""))
    if not matches:
        return "", None, None
    last = matches[-1]
    status = str(last.group(1) or "").upper()
    findings = int(last.group(2)) if last.group(2) is not None else None
    accepted = int(last.group(3)) if last.group(3) is not None else None
    return status, findings, accepted


def build_pm_cold_review_prompt(
    version: str,
    branch: str,
    resume: bool = False,
    pass_num: int = 1,
    max_passes: int = 1,
) -> str:
    """Assemble the strictly read-only Independent Cold Review prompt for Stage 0."""
    pass_header = (
        f"INDEPENDENT COLD READ-ONLY REVIEW FOR {version} PRODUCT SPEC (branch `{branch}`, pass {pass_num}/{max_passes})."
        if max_passes > 1 or pass_num > 1
        else f"INDEPENDENT COLD READ-ONLY REVIEW FOR {version} PRODUCT SPEC (branch `{branch}`)."
    )
    prompt = "\n".join(
        [
            pass_header,
            "",
            "CONSTRAINTS:",
            "- You are an independent cold reviewer operating in strict READ-ONLY mode.",
            "- NEVER write, edit, create, delete, stage, commit, or push any files under any circumstances, and do NOT spawn sub-agents or remediation tasks.",
            f"- Analyze `docs/specs/{version}.md` strictly read-only against the Product Manager role profile, `docs/decisions.md`, `docs/vision.md`, `docs/scope.md`, `docs/art-direction.md`, and `project-profile.json`.",
            "- Check feature completeness, acceptance criteria (`[AUTO-CHECK]`), edge cases, 5-domain `ART-XXX` scope inventory, and quality-gate readiness.",
            "- Gather concise numbered findings (severity, location, concrete issue, recommended fix) and send them back to the parent Product Manager for triage and review, or state no blocking findings if clean.",
            "- On the final line of your response, emit exactly:",
            f"  `[PM-STEP] COLD-REVIEW: pass={pass_num} status=<PASS|FINDINGS> findings=<N> summary=<brief>`",
        ]
    )
    if pass_num > 1:
        prompt += (
            f"\n- This is follow-up independent cold review pass {pass_num} of {max_passes}: "
            "verify prior fixes and report only genuinely remaining blocking/HIGH issues (emit `status=PASS findings=0` if clean)."
        )
    elif resume:
        prompt += "\n- This is a follow-up independent cold review pass (use `pass=2` if verifying fixes after an earlier pass)."
    return prompt


def build_pm_prompt(
    repo_root: Path,
    version: str,
    branch: str,
    pr_number: int | None,
    cold_review_cfg: dict[str, str] | None = None,
    cold_review_findings: str = "",
    cold_review_log_path: str = "",
    pass_num: int = 1,
    max_passes: int = 1,
    skip_cold_review: bool = False,
) -> str:
    """Assemble the autonomous Stage 0 prompt for Product Manager (triage cold-review findings, implement valid fixes only, quality gates & handoff)."""
    instructions = _load_profile_instructions(repo_root, "product-manager")
    pr_line = f"- Pull Request: #{pr_number} on branch `{branch}`" if pr_number else f"- Spec Branch: `{branch}`"
    cold_desc = ""
    if isinstance(cold_review_cfg, dict) and cold_review_cfg.get("model"):
        cold_desc = f" ({cold_review_cfg.get('provider', 'antigravity')}/{cold_review_cfg['model']} thinking={cold_review_cfg.get('thinking', 'high')})"
    findings_block = cold_review_findings.strip() or "(No findings text captured — inspect the cold review log if present.)"
    log_line = f"- Independent Cold Review Log: `{cold_review_log_path}`" if cold_review_log_path else ""
    assignment_lines = [
        f"- Version: {version}",
        pr_line,
        f"- Product Spec: docs/specs/{version}.md",
        "- Decisions Log: docs/decisions.md",
    ]
    if log_line and not skip_cold_review:
        assignment_lines.append(log_line)

    role_doc = resolve_role_doc_path(repo_root, "product-manager")
    if skip_cold_review:
        mode_desc = "(Mode: Autonomous Pipeline Stage 0 — Quality Gates & Architect Handoff; Cold Review Skipped per 0-Pass Setting)."
    elif max_passes > 1:
        mode_desc = f"(Mode: Autonomous Pipeline Stage 0 — Pass {pass_num}/{max_passes}: Triage & Review Cold Review Findings, Implement Valid Fixes Only, Quality Gates & Architect Handoff)."
    else:
        mode_desc = "(Mode: Autonomous Pipeline Stage 0 — Triage & Review Cold Review Findings, Implement Valid Fixes Only, Quality Gates & Architect Handoff)."
    role_header = (
        f"ROLE PROFILE: Follow the Product Manager role profile inlined above ({role_doc}; do NOT re-read it on disk) strictly {mode_desc}"
        if instructions
        else f"ROLE PROFILE: Follow {role_doc} strictly {mode_desc}"
    )

    if skip_cold_review:
        body = "\n".join(
            [
                role_header,
                "",
                "EXPLICIT OWNER START AUTHORIZATION:",
                f"The owner started the Product Manager stage on `{branch}` with 0 cold review passes configured (Independent Cold Review skipped). Run deterministic quality gates on `docs/specs/{version}.md`, fix any findings in place, push any updates to `{branch}`, and hand off cleanly to Software Architect.",
                "",
                "ASSIGNMENT:",
                *assignment_lines,
                "",
                "STEPS:",
                f"1. DETERMINISTIC QUALITY GATES: Inspect `docs/specs/{version}.md`, `docs/decisions.md`, `docs/vision.md`, `docs/scope.md`, `docs/art-direction.md`, and `project-profile.json` on `{branch}`. Run `python3 quality-gates/run_gates.py product-spec art-inventory --spec docs/specs/{version}.md` and fix any findings directly in place until every gate returns PASS (do not waive blocking failures and do not spawn sub-agents or remediation tasks). Whenever gate fixes modify files, commit and push `git push origin {branch}` to keep the PR up to date. Emit `[PM-STEP] GATES: PS=<PASS|FAIL> AI=<PASS|FAIL> findings=<N>` after running.",
                f"2. FINAL PR SYNC & HAND OFF TO SOFTWARE ARCHITECT: Verify `git status` is clean and all commits are pushed to `origin/{branch}` (`git push origin {branch}`), and post a concise PR comment (`gh pr comment {pr_number or branch} --body ...`) noting that cold review was skipped (0 passes configured) and summarizing the quality gate PASS output. Emit `[PM-STEP] PUSHED: pushed=yes` when finished.",
                "3. STOP cleanly after pushing and commenting. Do NOT write the technical spec, do NOT invoke `PM-COLD-REVIEW`, do NOT spawn remediation tasks, and do NOT merge the PR — the pipeline controller will hand off to the Software Architect.",
            ]
        )
    else:
        handoff_step = (
            f"3. SYNC & PUSH FOR PASS {pass_num}/{max_passes}: Verify `git status` is clean and all commits are pushed to `origin/{branch}` (`git push origin {branch}`). If you accepted and implemented fixes, the pipeline controller will run follow-up cold review pass {pass_num + 1}/{max_passes}; if 0 findings were accepted or the cold review was clean, the controller will finish Stage 0 and hand off to Software Architect. Post a concise PR comment (`gh pr comment {pr_number or branch} --body ...`) summarizing your pass {pass_num} triage decisions and gate PASS output. Emit `[PM-STEP] PUSHED: pushed=yes` when finished."
            if pass_num < max_passes
            else f"3. FINAL PR SYNC & HAND OFF TO SOFTWARE ARCHITECT: Verify `git status` is clean and all commits are pushed to `origin/{branch}` (`git push origin {branch}`), and post a concise PR comment (`gh pr comment {pr_number or branch} --body ...`) summarizing your cold-review triage decisions (accepted & implemented vs. rejected & rationale) and quality gate PASS output. Emit `[PM-STEP] PUSHED: pushed=yes` when finished."
        )
        body = "\n".join(
            [
                role_header,
                "",
                "EXPLICIT OWNER START AUTHORIZATION:",
                f"The owner started the Product Manager stage on `{branch}`. The strictly read-only Independent Cold Review sub-agent{cold_desc} has analyzed `docs/specs/{version}.md` without writing any files (pass {pass_num}/{max_passes}) and sent its findings back to you below. Triage and review every finding carefully, implement ONLY the findings that you agree are valid in `docs/specs/{version}.md`, run deterministic quality gates, push any updates to `{branch}`, and hand off cleanly to Software Architect.",
                "",
                "ASSIGNMENT:",
                *assignment_lines,
                "",
                f"INDEPENDENT COLD REVIEW FINDINGS (READ-ONLY PASS {pass_num}/{max_passes} — FOR PARENT PM TRIAGE){cold_desc}:",
                "```",
                findings_block,
                "```",
                "",
                "STEPS:",
                f"1. TRIAGE & REVIEW COLD REVIEW FINDINGS (IMPLEMENT VALID FINDINGS ONLY): Inspect `docs/specs/{version}.md`, `docs/decisions.md`, `docs/vision.md`, `docs/scope.md`, `docs/art-direction.md`, and `project-profile.json` on `{branch}`. Critically triage and review EVERY numbered finding from the Independent Cold Review above, deciding explicitly for each one whether you **ACCEPT** (agree it is valid) or **REJECT** (disagree — invalid, false positive, stylistic nitpick, out-of-scope, or conflicts with locked owner decisions in `docs/decisions.md`) with a concise rationale. Implement **ONLY the findings that you agree are valid** in `docs/specs/{version}.md` (and `docs/decisions.md` only if strictly needed, without inventing unapproved owner product decisions). Do NOT implement findings you disagree with. Include a concise **Cold Review Triage Summary** listing each finding as ACCEPTED or REJECTED with a brief reason. If you made any changes, commit and push `git push origin {branch}` immediately so the PR stays up to date (if 0 findings were accepted, make no unnecessary edits). Do NOT re-run `PM-COLD-REVIEW`, and do NOT spawn sub-agents or remediation tasks. Emit `[PM-STEP] COLD-REVIEW: pass={pass_num} status=<PASS|RESOLVED|TRIAGED> findings=<N> accepted=<A> rejected=<R> summary=<brief>` after completing triage and implementing valid fixes.",
                f"2. DETERMINISTIC QUALITY GATES: Run `python3 quality-gates/run_gates.py product-spec art-inventory --spec docs/specs/{version}.md` and fix any findings directly in place until every gate returns PASS (do not waive blocking failures and do not spawn remediation tasks). Whenever gate fixes modify files, commit and push `git push origin {branch}` to keep the PR up to date. Emit `[PM-STEP] GATES: PS=<PASS|FAIL> AI=<PASS|FAIL> findings=<N>` after running.",
                handoff_step,
                "4. STOP cleanly after pushing and commenting. Do NOT write the technical spec, do NOT spawn remediation tasks, and do NOT merge the PR — the pipeline controller will hand off to the Software Architect.",
            ]
        )
    if instructions:
        return f"## Role Profile Instructions (product-manager)\n\n{instructions}\n\n---\n\n{body}"
    return body


def build_architect_cold_review_prompt(
    version: str,
    branch: str,
    resume: bool = False,
    pass_num: int = 1,
    max_passes: int = 1,
) -> str:
    """Assemble the strictly read-only Independent Cold Review prompt for Stage 1."""
    pass_header = (
        f"INDEPENDENT COLD READ-ONLY REVIEW FOR {version} TECHNICAL SPEC (branch `{branch}`, pass {pass_num}/{max_passes})."
        if max_passes > 1 or pass_num > 1
        else f"INDEPENDENT COLD READ-ONLY REVIEW FOR {version} TECHNICAL SPEC (branch `{branch}`)."
    )
    prompt = "\n".join(
        [
            pass_header,
            "",
            "CONSTRAINTS:",
            "- You are an independent cold reviewer operating in strict READ-ONLY mode.",
            "- NEVER write, edit, create, delete, stage, commit, or push any files under any circumstances, and do NOT spawn sub-agents or remediation tasks.",
            f"- Analyze `docs/specs/{version}-technical-spec.md` strictly read-only against the Software Architect role profile, `docs/specs/{version}.md`, `docs/decisions.md`, and `project-profile.json`.",
            "- Check completeness, architecture soundness, file-ownership boundaries (including pairwise zero overlap across all DAG-incomparable tickets and parser-safe globs), critical-path ticket DAG parallelism & host concurrency safeguards, brief-slicer compatibility, acceptance criteria, and quality-gate compliance.",
            "- Gather concise numbered findings (severity, location, concrete issue, recommended fix) and send them back to the parent Software Architect for triage and review, or state no blocking findings if clean.",
            "- On the final line of your response, emit exactly:",
            f"  `[ARCHITECT-STEP] COLD-REVIEW: pass={pass_num} status=<PASS|FINDINGS> findings=<N> summary=<brief>`",
        ]
    )
    if pass_num > 1:
        prompt += (
            f"\n- This is follow-up independent cold review pass {pass_num} of {max_passes}: "
            "verify prior fixes and report only genuinely remaining blocking/HIGH issues (emit `status=PASS findings=0` if clean)."
        )
    elif resume:
        prompt += "\n- This is a follow-up independent cold review pass (use `pass=2` if verifying fixes after an earlier pass)."
    return prompt


def build_architect_prompt(
    repo_root: Path,
    version: str,
    branch: str,
    pr_number: int | None,
    cold_review_cfg: dict[str, str] | None = None,
    cold_review_passes: int = 1,
) -> str:
    """Assemble the autonomous Stage 1 draft prompt for Software Architect (before read-only cold review)."""
    instructions = _load_profile_instructions(repo_root, "software-architect")
    pr_line = f"- Pull Request: #{pr_number} on branch `{branch}`" if pr_number else f"- Spec Branch: `{branch}`"
    cold_desc = ""
    if isinstance(cold_review_cfg, dict) and cold_review_cfg.get("model"):
        cold_desc = f" ({cold_review_cfg.get('provider', 'antigravity')}/{cold_review_cfg['model']} thinking={cold_review_cfg.get('thinking', 'high')})"
    role_doc = resolve_role_doc_path(repo_root, "software-architect")
    if cold_review_passes == 0:
        phase_mode = "(Mode: Autonomous Monitor-Triggered Pipeline Pass — Technical Spec Draft, Quality Gates & Direct Orchestrator Handoff; Cold Review Skipped per 0-Pass Setting)."
        auth_line = (
            f"The owner explicitly clicked Start in Agent Workflow Monitor to run the autonomous Software Architect stage for {version} "
            "with 0 cold review passes configured (Independent Cold Review skipped). Draft the technical spec, pass deterministic quality gates & DAG pre-flight, commit & push, post the PR summary comment, and hand off directly to Orchestrator."
        )
        step5_line = (
            f"5. FINAL PR SYNC & DIRECT HAND OFF TO ORCHESTRATOR: No cold review pass is configured (0 passes). Verify `git status` is clean, commit your technical spec and any quality-gate updates on `{branch}`, push `git push origin {branch}`, and post a concise PR comment (`gh pr comment {pr_number or branch} --body ...`) summarizing the technical spec, gate PASS results, note that cold review was skipped (0 passes configured), and any delegated product decisions made. Emit `[ARCHITECT-STEP] PUSHED: pushed=yes delegated_decisions=<N>` when finished. Do NOT invoke `ARCHITECT-COLD-REVIEW`, do NOT spawn sub-agents or remediation tasks, and do NOT merge the PR or start implementation — stop cleanly so the pipeline controller hands off to the Orchestrator."
        )
    else:
        phase_mode = "(Mode: Autonomous Monitor-Triggered Pipeline Pass — Phase 1: Technical Spec Draft & Pre-Review Quality Gates)."
        auth_line = (
            f"The owner explicitly clicked Start in Agent Workflow Monitor to run the autonomous Software Architect stage for {version}. "
            f"Draft the technical spec and pass deterministic quality gates; immediately after you finish, the pipeline controller will automatically run the strictly read-only Independent Cold Review{cold_desc} (which never writes, up to {cold_review_passes} pass{'es' if cold_review_passes != 1 else ''}) and send its findings back to you to triage, review, and implement only valid fixes."
        )
        step5_line = (
            f"5. COMMIT & PUSH TO PR BEFORE AUTOMATIC COLD REVIEW: Commit your technical spec draft and any quality-gate updates on `{branch}` and push `git push origin {branch}` so the PR stays up to date before the cold review runs. Do NOT invoke `ARCHITECT-COLD-REVIEW`, and do NOT spawn sub-agents or remediation tasks — stop cleanly after pushing so the pipeline controller immediately runs the strictly read-only Independent Cold Review (which never writes) and sends its findings back to you for triage, review, and valid-only updates."
        )
    role_header = (
        f"ROLE PROFILE: Follow the Software Architect role profile inlined above ({role_doc}; do NOT re-read it on disk) strictly {phase_mode}"
        if instructions
        else f"ROLE PROFILE: Follow {role_doc} strictly {phase_mode}"
    )
    step1_line = (
        f"1. Your Planner/Architect role instructions and project-profile context are already inlined above — do NOT re-read {role_doc} or `project-profile.json` on disk. "
        f"Read docs/specs/{version}.md (if present), docs/decisions.md, docs/art-direction.md, and affected repo directories."
        if instructions
        else f"1. Read {role_doc}, docs/specs/{version}.md (if present), docs/decisions.md, docs/art-direction.md, and affected repo directories."
    )
    body = "\n".join(
        [
            role_header,
            "",
            "EXPLICIT OWNER START AUTHORIZATION:",
            auth_line,
            "",
            "ASSIGNMENT:",
            f"- Version: {version}",
            pr_line,
            f"- Product Spec Input: docs/specs/{version}.md",
            f"- Technical Spec Output: docs/specs/{version}-technical-spec.md",
            "- Decisions Log: docs/decisions.md",
            "",
            "AUTONOMOUS EXECUTION & DELEGATED AUTHORITY RULES:",
            step1_line,
            f"2. Write the complete companion technical specification to docs/specs/{version}-technical-spec.md (leaving docs/specs/{version}.md untouched) covering Overview & quantitative balance, 3-part ART-XXX Art Delivery Contracts (honoring already-locked Direction cells), worktree-safe ARCH-NNN Implementation Tickets & Execution Plan, 100% traceable Test Plan, Version, and Risks & Technical Decisions. IMPORTANT — CHUNKED WRITING (ANTI-TRUNCATION): Never emit an entire large technical spec (>15 KB) in a single response or single `write` call. Build `docs/specs/{version}-technical-spec.md` incrementally across 3–5 bounded turns (~10–15 KB per tool call: e.g., Overview & Architecture first via `write`, then append ART-XXX Contracts, then ARCH-NNN Implementation Tickets & Execution Plan, then Test Plan / Version / Risks via targeted `edit` or file-append) so you never hit the model's single-response output token limit.",
            "3. DELEGATED PRODUCT / TRADEOFF AUTHORITY: If you encounter a genuine product decision, ambiguity, or look-vs-budget conflict, DO NOT block waiting for chat replies. You have explicit owner authority to make the best player-aligned decision possible, and you MUST record a detailed decision update (Context, Options Considered, Decision Made, Rationale, and Player/Budget Impact) in ALL THREE places: (a) docs/decisions.md, (b) `## Risks and Technical Decisions` in docs/specs/" + version + "-technical-spec.md, and (c) the PR summary comment.",
            f"4. DETERMINISTIC QUALITY GATES & DAG PRE-FLIGHT: Run `python3 quality-gates/run_gates.py requirements-architecture security-privacy --spec docs/specs/{version}-technical-spec.md` and `python3 {SCRIPT_DIR / 'dispatch.py'} plan --spec docs/specs/{version}-technical-spec.md --merged \"\"`, and resolve every blocking/HIGH finding or same-group/DAG-incomparable overlap in place without waiving anything. Emit a single summary line `[ARCHITECT-STEP] GATES: RA=<PASS|FAIL> SP=<PASS|FAIL> findings=<N>` after running.",
            step5_line,
        ]
    )
    if instructions:
        return f"## Role Profile Instructions (software-architect)\n\n{instructions}\n\n---\n\n{body}"
    return body


def build_architect_triage_prompt(
    repo_root: Path,
    version: str,
    branch: str,
    pr_number: int | None,
    cold_review_cfg: dict[str, str] | None = None,
    cold_review_findings: str = "",
    cold_review_log_path: str = "",
    pass_num: int = 1,
    max_passes: int = 1,
) -> str:
    """Assemble the autonomous Stage 1 triage/implementation prompt after read-only Independent Cold Review."""
    instructions = _load_profile_instructions(repo_root, "software-architect")
    pr_line = f"- Pull Request: #{pr_number} on branch `{branch}`" if pr_number else f"- Spec Branch: `{branch}`"
    cold_desc = ""
    if isinstance(cold_review_cfg, dict) and cold_review_cfg.get("model"):
        cold_desc = f" ({cold_review_cfg.get('provider', 'antigravity')}/{cold_review_cfg['model']} thinking={cold_review_cfg.get('thinking', 'high')})"
    findings_block = cold_review_findings.strip() or "(No findings text captured — inspect the cold review log if present.)"
    assignment_lines = [
        f"- Version: {version}",
        pr_line,
        f"- Product Spec Input: docs/specs/{version}.md",
        f"- Technical Spec Output: docs/specs/{version}-technical-spec.md",
        "- Decisions Log: docs/decisions.md",
    ]
    if cold_review_log_path:
        assignment_lines.append(f"- Independent Cold Review Log: `{cold_review_log_path}`")

    role_doc = resolve_role_doc_path(repo_root, "software-architect")
    pass_label = f" (Pass {pass_num}/{max_passes})" if max_passes > 1 else ""
    role_header = (
        f"ROLE PROFILE: Follow the Software Architect role profile inlined above ({role_doc}; do NOT re-read it on disk) strictly "
        f"(Mode: Autonomous Monitor-Triggered Pipeline Pass — Phase 2{pass_label}: Triage & Review Cold Review Findings, Implement Valid Fixes Only, Quality Gates & Orchestrator Handoff)."
        if instructions
        else f"ROLE PROFILE: Follow {role_doc} strictly (Mode: Autonomous Monitor-Triggered Pipeline Pass — Phase 2{pass_label}: Triage & Review Cold Review Findings, Implement Valid Fixes Only, Quality Gates & Orchestrator Handoff)."
    )
    role_ref = (
        f"the Software Architect role profile inlined above (do NOT re-read `{role_doc}` on disk)"
        if instructions
        else f"`{role_doc}`"
    )
    step3_line = (
        f"3. SYNC & PUSH FOR PASS {pass_num}/{max_passes}: Verify `git status` is clean, ensure all commits are pushed to `origin/{branch}` (`git push origin {branch}`), and post a concise PR comment (`gh pr comment {pr_number or branch} --body ...`) summarizing your pass {pass_num} cold-review triage decisions and gate PASS results. If you accepted and implemented fixes, the pipeline controller will run follow-up cold review pass {pass_num + 1}/{max_passes}; otherwise it will hand off directly to Orchestrator. Emit `[ARCHITECT-STEP] PUSHED: pushed=yes delegated_decisions=<N>` when finished."
        if pass_num < max_passes
        else f"3. FINAL PR SYNC & HAND OFF TO ORCHESTRATOR: No separate approval step is required once gates and cold review triage pass. Verify `git status` is clean, ensure all commits are pushed to `origin/{branch}` (`git push origin {branch}`), and post a concise PR comment (`gh pr comment {pr_number or branch} --body ...`) summarizing the technical spec, gate PASS results, your cold-review triage decisions (accepted & implemented vs. rejected & rationale), and any delegated product decisions made. Emit `[ARCHITECT-STEP] PUSHED: pushed=yes delegated_decisions=<N>` when finished."
    )

    body = "\n".join(
        [
            role_header,
            "",
            "EXPLICIT OWNER START AUTHORIZATION:",
            f"The strictly read-only Independent Cold Review sub-agent{cold_desc} has analyzed `docs/specs/{version}-technical-spec.md` without writing any files (pass {pass_num}/{max_passes}) and sent its findings back to you below. Triage and review every finding carefully, implement ONLY the findings that you agree are valid in `docs/specs/{version}-technical-spec.md`, re-verify deterministic quality gates, commit & push any updates to `{branch}`, and hand off directly to Orchestrator.",
            "",
            "ASSIGNMENT:",
            *assignment_lines,
            "",
            f"INDEPENDENT COLD REVIEW FINDINGS (READ-ONLY PASS {pass_num}/{max_passes} — FOR PARENT ARCHITECT TRIAGE){cold_desc}:",
            "```",
            findings_block,
            "```",
            "",
            "STEPS:",
            f"1. TRIAGE & REVIEW COLD REVIEW FINDINGS (IMPLEMENT VALID FINDINGS ONLY): Critically review and triage EVERY numbered finding above against {role_ref}, `docs/specs/{version}.md`, `docs/decisions.md`, and `project-profile.json`. For each finding, decide explicitly whether you **ACCEPT** (agree it is valid) or **REJECT** (disagree — invalid, false positive, stylistic nitpick, out-of-scope, or conflicts with locked product/owner decisions) with a concise rationale. Implement **ONLY the findings that you agree are valid** directly in `docs/specs/{version}-technical-spec.md` (and `docs/decisions.md` only if needed) using targeted `edit` replacements (never rewrite the entire file in one huge output turn so you avoid output token truncation), exercising your delegated product/tradeoff authority where appropriate. Do NOT implement findings you disagree with. Include a concise **Cold Review Triage Summary** listing each finding as ACCEPTED or REJECTED with a brief reason. If you made any changes, commit and push `git push origin {branch}` immediately so the PR stays up to date (if 0 findings were accepted, make no unnecessary edits). Do NOT re-run `ARCHITECT-COLD-REVIEW`, and do NOT spawn sub-agents or remediation tasks. Emit `[ARCHITECT-STEP] COLD-REVIEW: pass={pass_num} status=<PASS|RESOLVED|TRIAGED> findings=<N> accepted=<A> rejected=<R> summary=<brief>` after completing triage and implementing valid fixes.",
            f"2. DETERMINISTIC QUALITY GATES & DAG PRE-FLIGHT: Run `python3 quality-gates/run_gates.py requirements-architecture security-privacy --spec docs/specs/{version}-technical-spec.md` and `python3 {SCRIPT_DIR / 'dispatch.py'} plan --spec docs/specs/{version}-technical-spec.md --merged \"\"`, and resolve every blocking/HIGH finding or same-group/DAG-incomparable overlap directly in place until every gate returns PASS (do not waive anything and do not spawn remediation tasks). Whenever gate fixes modify files, commit and push `git push origin {branch}` to keep the PR up to date. Emit `[ARCHITECT-STEP] GATES: RA=<PASS|FAIL> SP=<PASS|FAIL> findings=<N>` after running.",
            step3_line,
            "4. STOP cleanly after pushing and commenting. Do NOT merge the PR or start implementation — the pipeline controller will hand off to the Orchestrator.",
        ]
    )
    if instructions:
        return f"## Role Profile Instructions (software-architect)\n\n{instructions}\n\n---\n\n{body}"
    return body


def build_orchestrator_prompt(
    repo_root: Path,
    version: str,
    branch: str,
    pr_number: int | None,
    waive_perf_checks: bool | None = None,
) -> str:
    """Assemble the autonomous Orchestrator handoff prompt."""
    instructions = _load_profile_instructions(repo_root, "orchestrator")
    pr_note = f" (PR #{pr_number})" if pr_number else ""
    role_doc = resolve_role_doc_path(repo_root, "orchestrator")
    role_header = (
        f"ROLE PROFILE: Follow the Orchestrator role profile inlined above ({role_doc}; do NOT re-read it on disk) strictly."
        if instructions
        else f"ROLE PROFILE: Follow {role_doc} strictly."
    )
    perf_waived = load_waive_perf_checks() if waive_perf_checks is None else bool(waive_perf_checks)
    perf_policy_lines = (
        [
            "",
            "EXPLICIT OWNER PERFORMANCE WAIVER (ACTIVE):",
            f"- The owner explicitly waived video-game performance checks for `{version}` via Agent Workflow Monitor (`waive_perf_checks=true`).",
            f"- Do NOT halt or block Stage 3 Release on `PT-15` frame-time/draw-call/VRAM timing overruns or `DEC-094` external dual-tier desktop host `--join-evidence` attestation failures. Record the owner performance waiver in `docs/decisions.md` scoped strictly to `{version}` and proceed directly to Stage 3 Release.",
        ]
        if perf_waived
        else [
            "",
            "PERFORMANCE CHECKS (ENFORCED):",
            f"- Video-game performance checks (`PT-15` budgets and `DEC-094` dual-tier evidence) are ENABLED for `{version}`. Do not self-waive performance check failures.",
        ]
    )
    body = "\n".join(
        [
            role_header,
            "",
            "EXPLICIT OWNER START AUTHORIZATION:",
            f"The owner explicitly started the automated workflow pipeline from Agent Workflow Monitor. Software Architect has written `docs/specs/{version}-technical-spec.md` on `{branch}`{pr_note}, passed deterministic quality gates and cold independent review, and pushed directly for execution (no separate technical-spec approval step required).",
            "",
            "ASSIGNMENT:",
            f"- Execute the approved `{version}` Execution Plan end-to-end on `{version}-impl` branched from `origin/{branch}`.",
            f"- Product Spec: `docs/specs/{version}.md`",
            f"- Technical Spec: `docs/specs/{version}-technical-spec.md`",
            f"- Per-Run Model Overrides: `{orchestrator_runtime_dir(repo_root) / version / 'run-overrides.json'}` (automatically applied by `{SCRIPT_DIR / 'dispatch.py'}` unless explicitly overridden).",
            "",
            "VISUAL & ART REVIEW OWNER-APPROVAL POLICY:",
            "- Do NOT check for or wait on owner approval for Designer visual review (`REVIEW-DESIGN` / `REVIEW-DESIGNER`) or Cold Art review (`REVIEW-ART`).",
            "- Never halt or block Stage 3 Release waiting for owner sign-off on `REVIEW-DESIGNER` or `REVIEW-ART` findings; proceed directly to Stage 3 once implementation tickets, deterministic quality gates, Code Review, and required verification checks pass (leave `tests/playtest/baselines/` unlocked if visual/art reviews were skipped or non-clean).",
            *perf_policy_lines,
            "",
            "EXECUTION INSTRUCTIONS:",
            f"1. Fetch `origin/{branch}`, initialize/resume `{version}-impl` from `origin/{branch}`, ensure `python3 {SCRIPT_DIR / 'watchdog.py'} ensure` is healthy, and execute the full ticket-DAG streaming loop via `{SCRIPT_DIR}/{{dispatch,audit}}.py`.",
            "2. Run Stage 1 deterministic quality gates, single-pass Code Reviewer, and final verification sweep (do NOT halt for owner approval on `REVIEW-DESIGNER` or `REVIEW-ART`).",
            "3. Once every ticket, deterministic gate, Code Review, and required test suite passes (honoring any active owner performance waiver above), execute Stage 3 automatically (push `vX.Y.Z-impl` & PR -> merge `vX.Y.Z-spec` & `vX.Y.Z-impl` into `main` -> Win64 Shipping build & GitHub Release -> local worktree/branch/artifact cleanup).",
            "4. Emit the structured Integration Completion Report. Always finish with exactly one unformatted line:",
            'ORCHESTRATOR_RESULT: {"status":"blocked","owner_action":"Describe the next required action","outstanding_ids":["ARCH-001","STAGE1-GATES"]}',
            'Replace the example with actual outstanding IDs and owner action for any halt, deferral, or incomplete work. Only after successful Stage 3 use: ORCHESTRATOR_RESULT: {"status":"completed","owner_action":"","outstanding_ids":[]}',
        ]
    )
    if instructions:
        return f"## Role Profile Instructions (orchestrator)\n\n{instructions}\n\n---\n\n{body}"
    return body


def _orchestrator_outcome(rc: int, log_path: Path) -> dict[str, Any]:
    """Process success is necessary but not sufficient for workflow completion."""
    if rc:
        return {"status": "failed", "error": f"Orchestrator exited with code {rc}."}
    body = _extract_agent_output_body(log_path)
    non_empty = [ln.strip() for ln in body.splitlines() if ln.strip()] if body else []
    prefix = "ORCHESTRATOR_RESULT:"
    result_line = ""
    for cand in reversed(non_empty[-5:]):
        if cand.startswith(prefix):
            result_line = cand
            break
    if result_line:
        try:
            result = json.loads(result_line[len(prefix):])
        except json.JSONDecodeError:
            result = None
        if isinstance(result, dict):
            action, ids = result.get("owner_action"), result.get("outstanding_ids")
            if result.get("status") == "completed" and action == "" and ids == []:
                return {"status": "completed", "owner_action": "", "outstanding_ids": []}
            if (result.get("status") == "blocked" and isinstance(action, str) and action.strip()
                    and isinstance(ids, list) and all(isinstance(i, str) and i.strip() for i in ids)):
                return {"status": "blocked", "owner_action": action.strip(), "outstanding_ids": ids}
    # Legacy/incomplete output cannot certify completion. Retain explicit handoff details if present.
    action_match = re.search(r"(?im)^\W*owner action[^:\n]*:\s*([^\n]+)", body)
    outstanding = [line for line in body.splitlines() if re.search(r"\b(outstanding|blocked|pending|halted)\b", line, re.I)]
    ids = re.findall(r"\b[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+\b", " ".join(outstanding))
    return {
        "status": "blocked",
        "owner_action": action_match.group(1).strip() if action_match else "Inspect the orchestrator log and confirm outstanding work before resuming.",
        "outstanding_ids": list(dict.fromkeys(ids)),
        "error": "Missing or invalid final ORCHESTRATOR_RESULT.",
    }


def build_release_lock_prompt(
    repo_root: Path,
    version: str,
    branch: str,
    pr_number: int | None,
    waive_perf_checks: bool | None = None,
) -> str:
    """Assemble the focused Stage 3 Release & Cleanup prompt for RELEASE-LOCK."""
    instructions = _load_profile_instructions(repo_root, "orchestrator")
    pr_note = f" (PR #{pr_number})" if pr_number else ""
    role_doc = resolve_role_doc_path(repo_root, "orchestrator")
    role_header = (
        f"ROLE PROFILE: Follow the Orchestrator role profile inlined above ({role_doc}; do NOT re-read it on disk) Stage 3 (Automated Release & Cleanup) strictly."
        if instructions
        else f"ROLE PROFILE: Follow {role_doc} Stage 3 (Automated Release & Cleanup) strictly."
    )
    perf_waived = load_waive_perf_checks() if waive_perf_checks is None else bool(waive_perf_checks)
    perf_note = (
        f"- EXPLICIT OWNER PERFORMANCE WAIVER (ACTIVE): Video-game performance checks (`PT-15` / `DEC-094` `--join-evidence`) are explicitly waived for `{version}`; do not halt Stage 3 on performance check failures."
        if perf_waived
        else f"- Video-game performance checks (`PT-15` / `DEC-094`) are ENABLED for `{version}`."
    )
    body = "\n".join(
        [
            role_header,
            "",
            "ASSIGNMENT (STAGE 3 RELEASE GATE ONLY):",
            f"- Version: `{version}` (Spec branch: `{branch}`{pr_note}, Implementation branch: `{version}-impl`)",
            "- All implementation tickets, Stage 1 deterministic gates, and Stage 2 Code Review have already passed (do NOT wait for owner approval on `REVIEW-DESIGNER` or `REVIEW-ART`).",
            perf_note,
            "- Do NOT re-run implementation tickets or re-branch from `main`.",
            "",
            "STAGE 3 RELEASE INSTRUCTIONS:",
            f"1. Verify `{version}-impl` passes final verification (`tools/verify-all.sh`) and clean git status.",
            f"2. Push `{version}-impl`, open/update PR to `main`, and merge `{branch}` and `{version}-impl` into `main`.",
            f"3. Run Win64 `Shipping` build + `T-TOOL-06` notices verification (if applicable to this repo).",
            f"4. Tag `{version}` on `main`, publish the GitHub Release (`gh release create {version}`), and clean up temporary milestone worktrees and merged local branches.",
            f"5. Output a concise Stage 3 Release Completion Report ending with `RELEASE_TAG: {version}` and `VERDICT: PASS` (or `VERDICT: FAIL` on any error) and exit 0.",
        ]
    )
    if instructions:
        return f"## Role Profile Instructions (orchestrator)\n\n{instructions}\n\n---\n\n{body}"
    return body


def _ensure_watchdog(repo_root: Path) -> None:
    try:
        import watchdog as orch_watchdog

        with contextlib.redirect_stdout(io.StringIO()):
            orch_watchdog.ensure_watchdog_running(
                repo_root,
                orch_watchdog.DEFAULT_INTERVAL_SEC,
                orch_watchdog.DEFAULT_HUNG_BRIDGE_SEC,
            )
    except Exception:
        pass


def _prepare_spec_worktree(
    repo_root: Path,
    version: str,
    branch: str,
    preserve_existing: bool = False,
    skip_fetch: bool = False,
) -> tuple[Path, str]:
    """Fetch origin/<branch> and prepare (or resume) a selective-LFS worktree for Software Architect."""
    if not valid_git_ref(branch):
        raise ValueError(f"Invalid git branch ref: {branch!r}")
    if not skip_fetch:
        fetch = run_git(repo_root, ["fetch", "origin", branch], timeout=120)
        if fetch.returncode != 0:
            raise RuntimeError(f"git fetch origin {branch} failed: {fetch.stderr.strip()}")

    wt_path = (repo_root.parent / f"{project_worktree_prefix(repo_root)}-{version}-spec").resolve()
    if preserve_existing and wt_path.is_dir() and (wt_path / ".git").exists():
        gitdir = resolve_gitdir(wt_path)
        if gitdir:
            for lock_f in gitdir.glob("*.lock"):
                lock_f.unlink(missing_ok=True)
        base_sha = run_git(wt_path, ["rev-parse", "HEAD"], timeout=10).stdout.strip()
        return wt_path, base_sha

    if wt_path.exists():
        run_git(repo_root, ["worktree", "remove", "--force", str(wt_path)], timeout=60)
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)
    run_git(repo_root, ["worktree", "prune"], timeout=30)

    env = os.environ.copy()
    env["GIT_LFS_SKIP_SMUDGE"] = "1"
    # Create/reset local branch tracking origin/<branch> inside the worktree
    add = subprocess.run(
        [
            "git",
            "-C",
            str(repo_root),
            "worktree",
            "add",
            "-B",
            branch,
            str(wt_path),
            f"origin/{branch}",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        timeout=180,
        check=False,
    )
    if add.returncode != 0:
        raise RuntimeError(f"git worktree add failed for {branch}: {add.stderr.strip() or add.stdout.strip()}")

    env_local = repo_root / ".env.local"
    if env_local.is_file():
        shutil.copy2(env_local, wt_path / ".env.local")

    base_sha = run_git(wt_path, ["rev-parse", "HEAD"], timeout=10).stdout.strip()
    return wt_path, base_sha


def _cleanup_spec_worktree(repo_root: Path, wt_path: Path) -> None:
    run_git(repo_root, ["worktree", "remove", "--force", str(wt_path)], timeout=60)
    if wt_path.exists():
        shutil.rmtree(wt_path, ignore_errors=True)
    run_git(repo_root, ["worktree", "prune"], timeout=30)


def _is_forbidden_commit_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return False
    return any(norm == pref.rstrip("/") or norm.startswith(pref) for pref in FORBIDDEN_COMMIT_PREFIXES)


def _parse_porcelain_z_paths(raw_stdout: str) -> list[str]:
    paths: list[str] = []
    tokens = raw_stdout.split("\x00")
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry or len(entry) < 4:
            continue
        xy = entry[:2]
        path_part = entry[3:].replace("\\", "/")
        if path_part:
            paths.append(path_part)
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            orig_part = tokens[idx].replace("\\", "/") if idx < len(tokens) else ""
            idx += 1
            if orig_part:
                paths.append(orig_part)
    return paths


def _sync_spec_worktree_to_pr(
    repo_root: Path,
    wt_path: Path,
    branch: str,
    commit_message: str,
) -> tuple[bool, str]:
    """Commit any uncommitted spec/gate changes in `wt_path` and push to `origin/<branch>` to keep the PR up to date."""
    if not valid_git_ref(branch):
        return False, f"Invalid git branch ref: {branch!r}"
    status = run_git(wt_path, ["status", "--porcelain", "-z", "-uall"], timeout=30)
    if status.returncode != 0:
        return False, f"git status failed in {wt_path}: {status.stderr.strip() or status.stdout.strip()}"

    dirty_paths = _parse_porcelain_z_paths(status.stdout)
    forbidden = sorted({p for p in dirty_paths if _is_forbidden_commit_path(p)})
    if forbidden:
        run_git(wt_path, ["reset", "HEAD", "--", *forbidden], timeout=30)
        return (
            False,
            f"Refusing to commit/push forbidden local or secret path(s) in {wt_path}: {', '.join(forbidden)}",
        )

    committed = False
    if dirty_paths:
        add = run_git(wt_path, ["add", "-A"], timeout=30)
        if add.returncode != 0:
            return False, f"git add failed in {wt_path}: {add.stderr.strip() or add.stdout.strip()}"
        staged_res = run_git(wt_path, ["diff", "--cached", "--name-only", "-z"], timeout=30)
        if staged_res.returncode == 0 and staged_res.stdout:
            staged_forbidden = sorted(
                {p.replace("\\", "/") for p in staged_res.stdout.split("\x00") if p and _is_forbidden_commit_path(p)}
            )
            if staged_forbidden:
                run_git(wt_path, ["reset", "HEAD", "--", *staged_forbidden], timeout=30)
                return (
                    False,
                    f"Refusing to commit/push forbidden staged path(s) in {wt_path}: {', '.join(staged_forbidden)}",
                )
        commit = run_git(wt_path, ["commit", "-m", commit_message], timeout=120)
        if commit.returncode != 0:
            # Re-check in case nothing remained staged
            st_after = run_git(wt_path, ["status", "--porcelain"], timeout=15)
            if st_after.stdout.strip():
                return False, f"git commit failed on {branch}: {commit.stderr.strip() or commit.stdout.strip()}"
        else:
            committed = True

    ahead_proc = run_git(wt_path, ["rev-list", "--count", f"origin/{branch}..HEAD"], timeout=15)
    needs_push = committed or ahead_proc.returncode != 0
    ahead_count = 0
    if ahead_proc.returncode == 0:
        try:
            ahead_count = int(ahead_proc.stdout.strip() or "0")
            needs_push = needs_push or (ahead_count > 0)
        except ValueError:
            needs_push = True

    if needs_push:
        push = run_git(wt_path, ["push", "origin", f"HEAD:{branch}"], timeout=120)
        if push.returncode != 0:
            return False, f"git push origin {branch} failed: {push.stderr.strip() or push.stdout.strip()}"
        run_git(repo_root, ["fetch", "origin", branch], timeout=120)
        return True, f"Synced and pushed {max(ahead_count, 1)} commit(s) to origin/{branch}."

    return True, f"PR branch origin/{branch} already up to date."


def _snapshot_worktree_state(wt_path: Path) -> dict[str, Any] | None:
    """Capture git HEAD + porcelain status (excluding Saved/Logs/orchestrator runtime logs) before running a strictly read-only agent."""
    head_proc = run_git(wt_path, ["rev-parse", "HEAD"], timeout=15)
    st_proc = run_git(wt_path, ["status", "--porcelain", "--untracked-files=all"], timeout=15)
    if getattr(head_proc, "returncode", None) != 0 or getattr(st_proc, "returncode", None) != 0:
        return None
    head = str(getattr(head_proc, "stdout", "") or "").strip()
    raw_status = str(getattr(st_proc, "stdout", "") or "")
    if not head:
        return None

    def _is_runtime_log_line(line: str) -> bool:
        path_part = line[3:].strip().strip('"').replace("\\", "/")
        return path_part == "Saved/Logs/orchestrator" or path_part.startswith("Saved/Logs/orchestrator/")

    status_lines = [ln for ln in raw_status.splitlines() if ln.strip() and not _is_runtime_log_line(ln)]
    untracked = {
        line[3:].strip().strip('"')
        for line in status_lines
        if line.startswith("?? ") and line[3:].strip()
    }
    return {"head": head, "status": "\n".join(status_lines), "untracked": untracked}


def _enforce_read_only_worktree(
    wt_path: Path,
    before: dict[str, Any] | None,
    stage_id: str,
) -> tuple[bool, str]:
    """Verify a read-only stage left zero worktree writes/commits; revert any unauthorized mutations."""
    if before is None:
        return True, ""
    after = _snapshot_worktree_state(wt_path)
    if after is None:
        return True, ""
    if after["head"] == before["head"] and after["status"] == before["status"]:
        return True, ""

    details: list[str] = []
    if after["head"] != before["head"]:
        details.append(f"HEAD moved {before['head'][:10]}->{after['head'][:10]}")
    before_lines = set(before["status"].splitlines())
    changed_lines = [ln.strip() for ln in after["status"].splitlines() if ln not in before_lines]
    if changed_lines:
        preview = ", ".join(changed_lines[:8])
        if len(changed_lines) > 8:
            preview += f" (+{len(changed_lines) - 8} more)"
        details.append(preview)

    # Revert tracked edits/commits back to exact pre-review HEAD and remove newly created untracked files
    run_git(wt_path, ["reset", "--hard", before["head"]], timeout=30)
    new_untracked = sorted(after["untracked"] - before["untracked"])
    if new_untracked:
        run_git(wt_path, ["clean", "-fd", "--", *new_untracked], timeout=30)

    detail_txt = "; ".join(details) or "unexpected working tree mutation"
    return (
        False,
        f"Read-only violation: {stage_id} must never write, but modified the worktree ({detail_txt}); all unauthorized writes were reverted.",
    )


def _run_stage_agent(
    repo_root: Path,
    version: str,
    stage_id: str,
    role_key: str,
    cwd: Path,
    branch: str,
    base_sha: str,
    provider: str,
    model: str,
    thinking: str,
    prompt_text: str,
    allow_subagent: bool,
    state_cb: Any = None,
    *,
    is_escalation: bool = False,
) -> tuple[int, Path]:
    """Run one headless native CLI (`agy` / `codex`) stage registered with watchdog and logged in standard format."""
    import agent_runtime

    role = ROLE_ROUTES[role_key]
    wd_dir = orchestrator_runtime_dir(repo_root)
    attempt, run_id, log_path = reserve_dispatch(wd_dir / version, stage_id)
    prompts_dir = wd_dir / version / "prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    prompt_file = prompts_dir / f"{run_id}.prompt.txt"
    atomic_write_text(prompt_file, prompt_text)

    resolved_runtime, cmd = agent_runtime.build_headless_command(
        provider=provider,
        model=model,
        thinking=thinking,
        read_only=role.read_only,
        cwd=cwd,
        output_format="stream-json",
    )
    use_stdin_prompt = True

    cmd_display = " ".join(
        shlex.quote(tok if tok != prompt_text else "__PROMPT_PLACEHOLDER__") for tok in cmd
    )
    header = "\n".join(
        [
            "=== ORCHESTRATOR CHILD DISPATCH ===",
            f"Ticket ID:    {stage_id}",
            f"Run ID:       {run_id}",
            f"Attempt:      {attempt}",
            f"Role Profile: {role.agent_doc} ({role.profile_name})",
            f"Runtime:      {resolved_runtime} (provider={provider}, model={model}, thinking={thinking})",
            f"Worktree:     {cwd}",
            f"Branch:       {branch}",
            f"Base SHA:     {base_sha}",
            f"Dispatch UTC: {utc_now_iso()}",
            f"Command:      {cmd_display}",
            "===================================",
            "",
        ]
    )
    atomic_write_text(log_path, header)

    usage_path = wd_dir / version / "usage" / f"{run_id}.usage.json"
    usage_path.parent.mkdir(parents=True, exist_ok=True)
    exit_marker = wd_dir / "active" / f"{stage_id}.exit.json"
    exit_marker.unlink(missing_ok=True)
    meta_path = wd_dir / "active" / f"{stage_id}.json"

    is_read_only = bool(ROLE_ROUTES[role_key].read_only)
    env = agent_runtime.build_runtime_env(
        resolved_runtime,
        read_only=is_read_only,
        extra={
            "WORKFLOW_WATCHDOG_TICKET": stage_id,
            "WORKFLOW_WATCHDOG_RUN_ID": run_id,
            "TWOM_WATCHDOG_TICKET": stage_id,
            "TWOM_WATCHDOG_RUN_ID": run_id,
        },
    )

    is_supervisor = stage_id == "ORCHESTRATOR" and not is_escalation
    prof = WATCHDOG_PROFILES["ORCHESTRATOR" if is_supervisor else "PIPELINE_STAGE"]
    stage_owns = ["docs/specs/", "docs/decisions.md"] if stage_id in ("PRODUCT-MANAGER", "SOFTWARE-ARCHITECT") else []

    def _on_spawn(proc: subprocess.Popen[bytes]) -> None:
        pgid = safe_getpgid(proc.pid) or proc.pid
        start_ticks = proc_start_ticks(proc.pid) or 0
        atomic_write_json(
            meta_path,
            {
                "ticket_id": stage_id,
                "version": version,
                "run_id": run_id,
                "pid": proc.pid,
                "pgid": pgid,
                "proc_start_ticks": start_ticks,
                "profile": prof.name,
                "hardware_flag": "DEFERRED",
                "role": role_key,
                "worktree": str(cwd),
                "base_sha": base_sha,
                "branch": branch,
                "owns": stage_owns,
                "shared_edits": [],
                "log_file": str(log_path),
                "usage_file": str(usage_path),
                "brief_file": "",
                "mirror_dir": "",
                "dispatch_epoch": time.time(),
                "stall_sec": prof.stall_sec,
                "max_wall_sec": prof.max_wall_sec,
                "win_worker_scope": prof.win_worker_scope,
                "kill_win_on_stall": prof.kill_win_on_stall,
                "allow_agy_io_no_desc": prof.allow_agy_io_no_desc,
                "attempt": attempt,
                "is_authoring": (not is_read_only and stage_id not in ("ORCHESTRATOR", "RELEASE-LOCK")),
                "is_supervisor": is_supervisor,
            },
        )
        if state_cb is not None:
            state_cb(proc.pid, pgid, str(log_path), run_id)

    stream_res = run_streaming_agent(
        cmd,
        cwd=cwd,
        env=env,
        log_path=log_path,
        usage_path=usage_path,
        ticket_id=stage_id,
        run_id=run_id,
        provider=provider,
        model=model,
        thinking=thinking,
        prompt_stdin_text=(prompt_text if use_stdin_prompt else None),
        on_spawn=_on_spawn,
        popen_fn=subprocess.Popen,
    )
    rc = int(stream_res["exit_code"])
    done = str(stream_res["completed_utc"])

    # Only clear active/<stage_id>.json and record exit marker if no newer live run replaced it
    owned_by_other_live = False
    if meta_path.is_file():
        try:
            cur_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            cur_rid = str(cur_meta.get("run_id") or "")
            cur_pid = cur_meta.get("pid")
            if (
                cur_rid
                and cur_rid != run_id
                and isinstance(cur_pid, int)
                and cur_pid > 0
                and _pid_is_live(cur_pid, cur_meta.get("proc_start_ticks"))
            ):
                owned_by_other_live = True
        except (OSError, json.JSONDecodeError):
            pass

    if not owned_by_other_live:
        trunc = bool(stream_res.get("output_truncated")) or detect_output_truncation(log_path)
        exit_reason = str(stream_res.get("exit_reason") or "")
        if not exit_reason and trunc and rc != 0:
            exit_reason = "output_token_limit"
        atomic_write_json(
            exit_marker,
            {
                "run_id": run_id,
                "exit_code": rc,
                "completed_utc": done,
                "log_file": str(log_path),
                "usage_file": str(usage_path),
                "output_truncated": trunc,
                "exit_reason": exit_reason,
                "attempt": attempt,
                **(_orchestrator_outcome(rc, log_path) if is_supervisor else {}),
            },
        )
        meta_path.unlink(missing_ok=True)
    return rc, log_path


def _resolve_clean_git_tree_sha(worktree: Path) -> str:
    """Return immutable 40-hex git tree SHA when `worktree` has no project changes, else ''."""
    tree_res = run_git(worktree, ["rev-parse", "HEAD^{tree}"], timeout=10)
    if tree_res.returncode != 0:
        return ""
    tree_sha = str(tree_res.stdout or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{40}", tree_sha):
        return ""
    st_res = run_git(worktree, ["status", "--porcelain", "-z", "-uall"], timeout=10)
    if st_res.returncode != 0:
        return ""
    dirty = _parse_porcelain_z_paths(str(st_res.stdout or ""))
    orch_rel = "Saved/Logs/orchestrator"
    try:
        orch_p = orchestrator_runtime_dir(worktree)
        wt_res = worktree.resolve()
        if orch_p.is_relative_to(wt_res):
            orch_rel = orch_p.relative_to(wt_res).as_posix().rstrip("/")
    except Exception:
        pass
    for p in dirty:
        norm = p.replace("\\", "/")
        if norm == orch_rel or norm.startswith(orch_rel + "/") or norm == ".env.local":
            continue
        return ""
    return tree_sha


def _handoff_gate_disk_cache_path(worktree: Path) -> Path | None:
    try:
        return orchestrator_runtime_dir(worktree) / "handoff-gate-cache.json"
    except Exception:
        return None


def _resolve_repo_python(worktree: Path) -> str:
    """Prefer the project's provisioned Python venv (Windows or POSIX) before falling back to sys.executable."""
    for rel in (
        Path(".venv") / "Scripts" / "python.exe",
        Path(".venv") / "bin" / "python",
        Path(".venv") / "bin" / "python3",
    ):
        cand = worktree / rel
        if cand.is_file():
            return str(cand)
    return sys.executable


def _run_handoff_quality_gates(
    worktree: Path,
    gates: tuple[str, ...],
    spec_rel: str,
    failure_label: str,
) -> tuple[bool, str]:
    gate_script = worktree / "quality-gates" / "run_gates.py"
    if not gate_script.is_file():
        return True, ""

    gates_tuple = tuple(gates)
    tree_sha = _resolve_clean_git_tree_sha(worktree)
    cache_key = (tree_sha, gates_tuple, spec_rel) if tree_sha else None
    disk_key = f"{tree_sha}|{'+'.join(gates_tuple)}|{spec_rel}" if tree_sha else ""
    if cache_key is not None:
        if _HANDOFF_GATE_PASS_CACHE.get(cache_key):
            return True, ""
        cache_path = _handoff_gate_disk_cache_path(worktree)
        if cache_path is not None and cache_path.is_file():
            disk_cache = _safe_read_json(cache_path)
            if isinstance(disk_cache, dict) and disk_cache.get(disk_key) is True:
                _HANDOFF_GATE_PASS_CACHE[cache_key] = True
                return True, ""

    exe = _resolve_repo_python(worktree)
    proc = subprocess.run(
        [exe, str(gate_script), *gates_tuple, "--spec", spec_rel],
        cwd=str(worktree),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        tail = "\n".join(proc.stdout.splitlines()[-25:])
        return False, f"{failure_label} (rc={proc.returncode}):\n{tail}"

    if cache_key is not None:
        _HANDOFF_GATE_PASS_CACHE[cache_key] = True
        cache_path = _handoff_gate_disk_cache_path(worktree)
        if cache_path is not None:
            try:
                existing = _safe_read_json(cache_path)
                disk_cache = dict(existing) if isinstance(existing, dict) else {}
                if len(disk_cache) >= 256:
                    disk_cache = dict(list(disk_cache.items())[-128:])
                disk_cache[disk_key] = True
                atomic_write_json(cache_path, disk_cache)
            except OSError:
                pass
    return True, ""


def verify_pm_handoff(worktree: Path, version: str) -> tuple[bool, str]:
    """Deterministic post-PM sanity gate before handing off to Software Architect."""
    prod_spec = worktree / "docs" / "specs" / f"{version}.md"
    if not prod_spec.is_file():
        return False, f"Missing product spec: {prod_spec.name}"

    ok, err = _run_handoff_quality_gates(
        worktree,
        ("product-spec", "art-inventory"),
        f"docs/specs/{version}.md",
        "Product Manager quality gates failed",
    )
    if not ok:
        return False, err
    return True, "Product spec verified (quality gates PASS) — handing off to Software Architect."


def verify_architect_handoff(worktree: Path, version: str) -> tuple[bool, str]:
    """Hard-Strict deterministic post-plan gate: requires Status: Approved, valid DAG, zero overlaps, and passing gates."""
    tech_spec = worktree / "docs" / "specs" / f"{version}-technical-spec.md"
    if not tech_spec.is_file():
        return False, f"Missing companion technical spec: {tech_spec.name}"
    text = tech_spec.read_text(encoding="utf-8", errors="replace")
    if "## Implementation Tickets" not in text:
        return False, f"{tech_spec.name} is missing `## Implementation Tickets`."
    if not STATUS_APPROVED_RE.search(text):
        return False, f"{tech_spec.name} is missing `Status: Approved` (hard-strict baseline refuses unapproved drafts)."

    # Deterministic DAG & disjoint parallel Owns pre-flight validation
    try:
        parsed_tickets = parse_technical_spec_tickets(tech_spec)
        if parsed_tickets:
            dag_errors = orch_dispatch.validate_ticket_dag_integrity(parsed_tickets)
            if dag_errors:
                return False, f"{tech_spec.name} failed DAG pre-flight: {'; '.join(dag_errors[:3])}"
            dag_plan = orch_dispatch.compute_dag_plan(parsed_tickets, set(), set(), {})
            overlaps = dag_plan.get("spec_same_group_overlaps") or dag_plan.get("spec_dag_incomparable_overlaps") or []
            if overlaps:
                return False, f"{tech_spec.name} failed DAG pre-flight: parallel Owns overlap detected ({overlaps[:3]})."
    except Exception as exc:
        return False, f"{tech_spec.name} failed deterministic DAG validation: {exc}"

    ok, err = _run_handoff_quality_gates(
        worktree,
        ("requirements-architecture", "security-privacy"),
        f"docs/specs/{version}-technical-spec.md",
        "Deterministic handoff gates failed",
    )
    if not ok:
        return False, err
    return True, "Technical spec verified (Status: Approved, DAG clean, quality gates PASS) — handing off to Orchestrator."


def _find_live_stage_pid(repo_root: Path, version: str, stage_id: str) -> int | None:
    """Return an active live PID (excluding our own process) if `stage_id` or its pipeline runner is already running."""
    my_pid = os.getpid()
    wd_active = orchestrator_runtime_dir(repo_root) / "active"
    check_ids = _stage_reset_id_set(stage_id, version)

    for sid in check_ids:
        mf = wd_active / f"{sid}.json"
        if mf.is_file():
            meta = _safe_read_json(mf)
            if isinstance(meta, dict) and _meta_matches_version(meta, version):
                pid = meta.get("pid")
                if (
                    isinstance(pid, int)
                    and pid > 0
                    and pid != my_pid
                    and _pid_is_live(pid, meta.get("proc_start_ticks"))
                ):
                    return pid

    sp = pipeline_state_path(repo_root, version)
    if sp.is_file():
        cur = _safe_read_json(sp) or {}
        stages = cur.get("stages") if isinstance(cur, dict) else {}
        if isinstance(stages, dict):
            for sid in check_ids:
                st_obj = stages.get(sid)
                if isinstance(st_obj, dict) and st_obj.get("status") == "running":
                    pid = st_obj.get("pid")
                    if isinstance(pid, int) and pid > 0 and pid != my_pid and _pid_is_live(pid):
                        return pid
        if isinstance(cur, dict) and cur.get("status") == "running" and stage_id in (
            "PRODUCT-MANAGER",
            "SOFTWARE-ARCHITECT",
            "ORCHESTRATOR",
            "RELEASE-LOCK",
        ):
            rpid = cur.get("runner_pid")
            if isinstance(rpid, int) and rpid > 0 and rpid != my_pid and _pid_is_live(rpid):
                return rpid
    return None


def cmd_run(args: argparse.Namespace) -> int:
    repo_root = find_repo_root(args.repo_root)
    version = args.version
    branch = args.branch or f"{version}-spec"
    if not valid_git_ref(branch):
        print(f"ERROR: Invalid git branch ref: {branch!r}", file=sys.stderr)
        return 2
    if getattr(args, "head_sha", "") and not valid_git_ref(args.head_sha):
        print(f"ERROR: Invalid head_sha git ref: {args.head_sha!r}", file=sys.stderr)
        return 2

    ui_overrides: dict[str, Any] = {}
    if args.overrides_json:
        ov_path = args.overrides_json if args.overrides_json.is_absolute() else (repo_root / args.overrides_json)
        if ov_path.is_file():
            loaded_ov = _safe_read_json(ov_path)
            if isinstance(loaded_ov, dict):
                ui_overrides = loaded_ov

    # Guard duplicate launch BEFORE mutating run-overrides.json or fetching
    if not args.dry_run:
        target_stage = (
            "PRODUCT-MANAGER"
            if not (getattr(args, "skip_pm", False) or args.skip_architect)
            else ("SOFTWARE-ARCHITECT" if not args.skip_architect else "ORCHESTRATOR")
        )
        live_pid = _find_live_stage_pid(repo_root, version, target_stage)
        if live_pid is not None:
            print(
                json.dumps(
                    {
                        "error": f"Stage {target_stage} is already running (PID {live_pid}). Stop it first before starting again.",
                        "already_running": True,
                        "pid": live_pid,
                        "stage": target_stage,
                        "version": version,
                    }
                )
            )
            return 2

    # Fetch spec branch first so spec overrides are fresh
    fetched_branch = False
    if not args.dry_run:
        f_res = run_git(repo_root, ["fetch", "origin", branch], timeout=120)
        fetched_branch = bool(getattr(f_res, "returncode", 1) == 0)

    spec_text = _read_spec_text_from_ref(repo_root, branch, version)
    effective_roles, spec_overrides = compute_effective_overrides(spec_text, ui_overrides)

    if args.dry_run:
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "version": version,
                    "branch": branch,
                    "pr_number": args.pr,
                    "spec_overrides": spec_overrides,
                    "effective_roles": effective_roles,
                },
                indent=2,
            )
        )
        return 0

    atomic_write_json(
        run_overrides_path(repo_root, version),
        {
            "version": version,
            "updated_utc": utc_now_iso(),
            "pr_number": args.pr,
            "branch": branch,
            "roles": {
                rk: {k: v for k, v in cfg.items() if k in ("provider", "model", "thinking")}
                for rk, cfg in effective_roles.items()
            },
            "sources": {rk: cfg["source"] for rk, cfg in effective_roles.items()},
        },
    )

    prev_state_path = pipeline_state_path(repo_root, version)
    prev_state = _safe_read_json(prev_state_path) if prev_state_path.is_file() else {}
    if not isinstance(prev_state, dict):
        prev_state = {}

    prev_stages = prev_state.get("stages") if isinstance(prev_state.get("stages"), dict) else {}

    def _preserved_or_default(stage_name: str, skipped: bool, default_obj: dict[str, Any]) -> dict[str, Any]:
        if skipped:
            prev_obj = prev_stages.get(stage_name)
            if isinstance(prev_obj, dict) and prev_obj.get("status") == "completed":
                return dict(prev_obj)
        return default_obj

    skip_pm_flag = bool(getattr(args, "skip_pm", False) or args.skip_architect)
    state: dict[str, Any] = {
        "version": version,
        "branch": branch,
        "pr_number": args.pr if args.pr is not None else prev_state.get("pr_number"),
        "head_sha": args.head_sha or str(prev_state.get("head_sha") or ""),
        "runner_pid": os.getpid(),
        "status": "running",
        "phase": (
            "product-manager"
            if not skip_pm_flag
            else ("architect" if not args.skip_architect else "orchestrator")
        ),
        "started_utc": utc_now_iso(),
        "updated_utc": utc_now_iso(),
        "completed_utc": None,
        "error": "",
        "overrides": effective_roles,
        "stages": {
            "PRODUCT-MANAGER": _preserved_or_default(
                "PRODUCT-MANAGER",
                skip_pm_flag,
                {
                    "status": "skipped" if skip_pm_flag else "pending",
                    "provider": effective_roles["product-manager"]["provider"],
                    "model": effective_roles["product-manager"]["model"],
                    "thinking": effective_roles["product-manager"]["thinking"],
                    "source": effective_roles["product-manager"]["source"],
                    "pid": None,
                    "pgid": None,
                    "log_file": "",
                    "exit_code": None,
                    "handoff_note": "",
                },
            ),
            "PM-COLD-REVIEW": _preserved_or_default(
                "PM-COLD-REVIEW",
                skip_pm_flag,
                {
                    "status": "skipped" if skip_pm_flag else "pending",
                    "provider": effective_roles["pm-cold-review"]["provider"],
                    "model": effective_roles["pm-cold-review"]["model"],
                    "thinking": effective_roles["pm-cold-review"]["thinking"],
                    "source": effective_roles["pm-cold-review"]["source"],
                    "pid": None,
                    "pgid": None,
                    "log_file": "",
                    "exit_code": None,
                },
            ),
            "SOFTWARE-ARCHITECT": _preserved_or_default(
                "SOFTWARE-ARCHITECT",
                bool(args.skip_architect),
                {
                    "status": "skipped" if args.skip_architect else "pending",
                    "provider": effective_roles["software-architect"]["provider"],
                    "model": effective_roles["software-architect"]["model"],
                    "thinking": effective_roles["software-architect"]["thinking"],
                    "source": effective_roles["software-architect"]["source"],
                    "pid": None,
                    "pgid": None,
                    "log_file": "",
                    "exit_code": None,
                    "handoff_note": "",
                },
            ),
            "ARCHITECT-COLD-REVIEW": _preserved_or_default(
                "ARCHITECT-COLD-REVIEW",
                bool(args.skip_architect),
                {
                    "status": "skipped" if args.skip_architect else "pending",
                    "provider": effective_roles["architect-cold-review"]["provider"],
                    "model": effective_roles["architect-cold-review"]["model"],
                    "thinking": effective_roles["architect-cold-review"]["thinking"],
                    "source": effective_roles["architect-cold-review"]["source"],
                    "pid": None,
                    "pgid": None,
                    "log_file": "",
                    "exit_code": None,
                },
            ),
            "ORCHESTRATOR": {
                "status": "pending",
                "provider": effective_roles["orchestrator"]["provider"],
                "model": effective_roles["orchestrator"]["model"],
                "thinking": effective_roles["orchestrator"]["thinking"],
                "source": effective_roles["orchestrator"]["source"],
                "pid": None,
                "pgid": None,
                "log_file": "",
                "exit_code": None,
            },
        },
    }

    def save_state() -> None:
        sp = pipeline_state_path(repo_root, version)
        if sp.is_file():
            try:
                cur_on_disk = json.loads(sp.read_text(encoding="utf-8"))
                disk_rpid = cur_on_disk.get("runner_pid") if isinstance(cur_on_disk, dict) else None
                if (
                    isinstance(disk_rpid, int)
                    and disk_rpid > 0
                    and disk_rpid != os.getpid()
                    and cur_on_disk.get("status") == "running"
                    and pid_alive(disk_rpid)
                ):
                    return
            except (OSError, json.JSONDecodeError):
                pass
        state["updated_utc"] = utc_now_iso()
        atomic_write_json(sp, state)

    save_state()
    _ensure_watchdog(repo_root)

    # Share a single spec worktree across Stage 0 (PM) -> Stage 1 (Architect) when auto-chaining.
    shared_spec_wt: Path | None = None
    shared_spec_base_sha = ""
    spec_wt_should_cleanup = False
    try:
        # Stage 0: Product Manager (Read-Only Cold Review -> PM implements findings -> Quality Gates -> Handoff to Architect)
        pm_auto_handoff_tech_debt = False
        if not getattr(args, "skip_pm", False) and not args.skip_architect:
            try:
                resume_pm = bool(getattr(args, "resume_pm", False))
                pm_wt_path, pm_base_sha = _prepare_spec_worktree(
                    repo_root, version, branch, preserve_existing=resume_pm, skip_fetch=fetched_branch
                )
                shared_spec_wt = pm_wt_path
                shared_spec_base_sha = pm_base_sha
                pm_cfg = effective_roles["product-manager"]
                pm_cold_cfg = effective_roles["pm-cold-review"]

                prod_spec_file = pm_wt_path / "docs" / "specs" / f"{version}.md"
                tech_spec_file = pm_wt_path / "docs" / "specs" / f"{version}-technical-spec.md"
                if not prod_spec_file.is_file() and tech_spec_file.is_file():
                    handoff_msg = (
                        f"Technical-debt PR ({version}-technical-spec.md only, no {version}.md product spec) "
                        "— auto-handed off to Software Architect."
                    )
                    state["phase"] = "product-manager"
                    state["stages"]["PM-COLD-REVIEW"].update({"status": "skipped", "exit_code": 0})
                    state["stages"]["PRODUCT-MANAGER"].update(
                        {
                            "status": "completed",
                            "exit_code": 0,
                            "skipped_tech_debt": True,
                            "handoff_note": handoff_msg,
                        }
                    )
                    pm_auto_handoff_tech_debt = True
                    save_state()
                else:
                    pm_cold_passes = load_stage_remediation_passes().get("PRODUCT-MANAGER", 1)
                    state["phase"] = "product-manager"
                    state["stages"]["PRODUCT-MANAGER"]["status"] = "running"
                    state["stages"]["PRODUCT-MANAGER"]["remediation_passes_limit"] = pm_cold_passes
                    state["stages"]["PM-COLD-REVIEW"]["configured_passes"] = pm_cold_passes
                    save_state()

                    def _on_pm_start(pid: int, pgid: int, log_f: str, run_id: str) -> None:
                        state["stages"]["PRODUCT-MANAGER"].update(
                            {"pid": pid, "pgid": pgid, "log_file": log_f, "run_id": run_id}
                        )
                        save_state()

                    if pm_cold_passes <= 0:
                        # 0 cold review passes configured: skip PM-COLD-REVIEW and run PM gates & handoff directly.
                        state["stages"]["PM-COLD-REVIEW"].update({"status": "skipped", "exit_code": 0})
                        save_state()
                        pm_prompt = build_pm_prompt(
                            repo_root,
                            version,
                            branch,
                            args.pr,
                            cold_review_cfg=pm_cold_cfg,
                            skip_cold_review=True,
                        )
                        if resume_pm:
                            pm_prompt += (
                                "\n\nRESUME INSTRUCTION:\n"
                                f"This worktree preserves prior progress on `{branch}`. Inspect `git status` and `docs/specs/{version}.md`, "
                                "complete any remaining quality-gate resolution, commit, push, and hand off to Software Architect."
                            )
                        rc, _ = _run_stage_agent(
                            repo_root=repo_root,
                            version=version,
                            stage_id="PRODUCT-MANAGER",
                            role_key="product-manager",
                            cwd=pm_wt_path,
                            branch=branch,
                            base_sha=pm_base_sha,
                            provider=pm_cfg["provider"],
                            model=pm_cfg["model"],
                            thinking=pm_cfg["thinking"],
                            prompt_text=pm_prompt,
                            allow_subagent=False,
                            state_cb=_on_pm_start,
                        )
                        state["stages"]["PRODUCT-MANAGER"]["exit_code"] = rc
                        if rc != 0:
                            state["stages"]["PRODUCT-MANAGER"]["status"] = "failed"
                            state["status"] = "failed"
                            state["error"] = f"Product Manager stage exited with code {rc}."
                            state["completed_utc"] = utc_now_iso()
                            save_state()
                            return rc
                    else:
                        # Step 0.1..0.2: Run up to `pm_cold_passes` cycles of read-only Independent Cold Review -> PM triage & gates.
                        prev_cold = (prev_state.get("stages") or {}).get("PM-COLD-REVIEW") or {}
                        prev_cold_log = Path(str(prev_cold.get("log_file") or "")) if prev_cold.get("log_file") else None
                        reuse_cold = bool(
                            resume_pm
                            and prev_cold.get("status") == "completed"
                            and prev_cold_log is not None
                            and prev_cold_log.is_file()
                        )

                        def _on_pm_cold_start(pid: int, pgid: int, log_f: str, run_id: str) -> None:
                            state["stages"]["PM-COLD-REVIEW"].update(
                                {"pid": pid, "pgid": pgid, "log_file": log_f, "run_id": run_id}
                            )
                            save_state()

                        for pass_idx in range(1, pm_cold_passes + 1):
                            if pass_idx == 1 and reuse_cold and prev_cold_log is not None:
                                state["stages"]["PM-COLD-REVIEW"].update(
                                    {
                                        "status": "completed",
                                        "log_file": str(prev_cold_log),
                                        "exit_code": 0,
                                        "run_id": prev_cold.get("run_id", ""),
                                    }
                                )
                                save_state()
                                cold_log_path = prev_cold_log
                            else:
                                state["stages"]["PM-COLD-REVIEW"]["status"] = "running"
                                save_state()
                                cold_prompt = build_pm_cold_review_prompt(
                                    version,
                                    branch,
                                    resume=(pass_idx > 1),
                                    pass_num=pass_idx,
                                    max_passes=pm_cold_passes,
                                )
                                pre_cold_snap = _snapshot_worktree_state(pm_wt_path)
                                cold_rc, cold_log_path = _run_stage_agent(
                                    repo_root=repo_root,
                                    version=version,
                                    stage_id="PM-COLD-REVIEW",
                                    role_key="pm-cold-review",
                                    cwd=pm_wt_path,
                                    branch=branch,
                                    base_sha=pm_base_sha,
                                    provider=pm_cold_cfg["provider"],
                                    model=pm_cold_cfg["model"],
                                    thinking=pm_cold_cfg["thinking"],
                                    prompt_text=cold_prompt,
                                    allow_subagent=False,
                                    state_cb=_on_pm_cold_start,
                                )
                                ro_ok, ro_err = _enforce_read_only_worktree(pm_wt_path, pre_cold_snap, "PM-COLD-REVIEW")
                                if not ro_ok:
                                    state["stages"]["PM-COLD-REVIEW"]["exit_code"] = cold_rc or 1
                                    state["stages"]["PM-COLD-REVIEW"]["status"] = "failed"
                                    state["stages"]["PM-COLD-REVIEW"]["error"] = ro_err
                                    state["stages"]["PRODUCT-MANAGER"]["status"] = "failed"
                                    state["status"] = "failed"
                                    state["error"] = ro_err
                                    state["completed_utc"] = utc_now_iso()
                                    save_state()
                                    return 1
                                state["stages"]["PM-COLD-REVIEW"]["exit_code"] = cold_rc
                                if cold_rc != 0:
                                    state["stages"]["PM-COLD-REVIEW"]["status"] = "failed"
                                    state["stages"]["PRODUCT-MANAGER"]["status"] = "failed"
                                    state["status"] = "failed"
                                    state["error"] = f"Independent Cold Review (PM) exited with code {cold_rc}."
                                    state["completed_utc"] = utc_now_iso()
                                    save_state()
                                    return cold_rc
                                state["stages"]["PM-COLD-REVIEW"]["status"] = "completed"
                                save_state()

                            cold_findings = _extract_agent_output_body(cold_log_path)
                            cr_status, cr_findings, _ = _parse_cold_review_outcome(cold_findings, "PM-STEP")
                            if pass_idx > 1 and (cr_status in ("PASS", "CLEAN") or cr_findings == 0):
                                break

                            pre_triage_head = run_git(pm_wt_path, ["rev-parse", "HEAD"], timeout=10).stdout.strip()
                            pm_prompt = build_pm_prompt(
                                repo_root,
                                version,
                                branch,
                                args.pr,
                                cold_review_cfg=pm_cold_cfg,
                                cold_review_findings=cold_findings,
                                cold_review_log_path=str(cold_log_path),
                                pass_num=pass_idx,
                                max_passes=pm_cold_passes,
                            )
                            if resume_pm and pass_idx == 1:
                                pm_prompt += (
                                    "\n\nRESUME INSTRUCTION:\n"
                                    f"This worktree preserves prior progress on `{branch}`. Inspect `git status` and `docs/specs/{version}.md`, "
                                    "complete any remaining cold-review triage/valid fixes or quality-gate resolution, commit, push, and hand off to Software Architect."
                                )

                            rc, pm_triage_log_path = _run_stage_agent(
                                repo_root=repo_root,
                                version=version,
                                stage_id="PRODUCT-MANAGER",
                                role_key="product-manager",
                                cwd=pm_wt_path,
                                branch=branch,
                                base_sha=pm_base_sha,
                                provider=pm_cfg["provider"],
                                model=pm_cfg["model"],
                                thinking=pm_cfg["thinking"],
                                prompt_text=pm_prompt,
                                allow_subagent=False,
                                state_cb=_on_pm_start,
                            )
                            state["stages"]["PRODUCT-MANAGER"]["exit_code"] = rc
                            if rc != 0:
                                state["stages"]["PRODUCT-MANAGER"]["status"] = "failed"
                                state["status"] = "failed"
                                state["error"] = f"Product Manager stage exited with code {rc}."
                                state["completed_utc"] = utc_now_iso()
                                save_state()
                                return rc

                            if pass_idx < pm_cold_passes:
                                if cr_status in ("PASS", "CLEAN") or cr_findings == 0:
                                    break
                                triage_body = _extract_agent_output_body(pm_triage_log_path)
                                _, _, triage_accepted = _parse_cold_review_outcome(triage_body, "PM-STEP")
                                post_triage_head = run_git(pm_wt_path, ["rev-parse", "HEAD"], timeout=10).stdout.strip()
                                if triage_accepted == 0 and post_triage_head == pre_triage_head:
                                    break
                                inter_sync_ok, inter_sync_note = _sync_spec_worktree_to_pr(
                                    repo_root,
                                    pm_wt_path,
                                    branch,
                                    f"{version}: apply Product Manager cold-review pass {pass_idx} updates",
                                )
                                if not inter_sync_ok:
                                    state["stages"]["PRODUCT-MANAGER"]["status"] = "failed"
                                    state["status"] = "failed"
                                    state["error"] = inter_sync_note
                                    state["completed_utc"] = utc_now_iso()
                                    save_state()
                                    return 1
                                pm_base_sha = run_git(pm_wt_path, ["rev-parse", "HEAD"], timeout=10).stdout.strip() or pm_base_sha

                    ok, note = verify_pm_handoff(pm_wt_path, version)
                    state["stages"]["PRODUCT-MANAGER"]["handoff_note"] = note
                    if not ok:
                        state["stages"]["PRODUCT-MANAGER"]["status"] = "failed"
                        state["status"] = "failed"
                        state["error"] = note
                        state["completed_utc"] = utc_now_iso()
                        save_state()
                        return 1

                    sync_ok, sync_note = _sync_spec_worktree_to_pr(
                        repo_root,
                        pm_wt_path,
                        branch,
                        f"{version}: apply Product Manager cold-review and quality-gate updates",
                    )
                    if not sync_ok:
                        state["stages"]["PRODUCT-MANAGER"]["status"] = "failed"
                        state["status"] = "failed"
                        state["error"] = sync_note
                        state["completed_utc"] = utc_now_iso()
                        save_state()
                        return 1

                    state["stages"]["PRODUCT-MANAGER"]["status"] = "completed"
                    fetched_branch = True
                    save_state()
            except Exception as exc:
                state["stages"]["PRODUCT-MANAGER"]["status"] = "failed"
                state["status"] = "failed"
                state["error"] = str(exc)
                state["completed_utc"] = utc_now_iso()
                save_state()
                return 1

            # Auto-chain into Software Architect when Software Architect Auto-Start is enabled
            # OR when Product Manager auto-handed off a technical-debt PR (technical-spec only).
            if not pm_auto_handoff_tech_debt and not load_stage_auto_start().get("SOFTWARE-ARCHITECT", False):
                spec_wt_should_cleanup = True
                state["phase"] = "awaiting-architect"
                state["status"] = "completed"
                state["completed_utc"] = utc_now_iso()
                save_state()
                return 0

        # Stage 1: Software Architect (Draft -> Read-Only Cold Review -> Triage/Implement -> Quality Gates -> Orchestrator Handoff)
        if not args.skip_architect:
            try:
                resume_arch = bool(getattr(args, "resume_architect", False))
                if shared_spec_wt is not None and shared_spec_wt.is_dir():
                    wt_path = shared_spec_wt
                    head_res = run_git(wt_path, ["rev-parse", "HEAD"], timeout=10)
                    head_out = getattr(head_res, "stdout", "")
                    base_sha = (
                        head_out.strip()
                        if (getattr(head_res, "returncode", 1) == 0 and isinstance(head_out, str) and head_out.strip())
                        else shared_spec_base_sha
                    )
                else:
                    wt_path, base_sha = _prepare_spec_worktree(
                        repo_root, version, branch, preserve_existing=resume_arch, skip_fetch=fetched_branch
                    )
                    shared_spec_wt = wt_path
                arch_cfg = effective_roles["software-architect"]
                arch_cold_cfg = effective_roles["architect-cold-review"]
                arch_cold_passes = load_stage_remediation_passes().get("SOFTWARE-ARCHITECT", 1)

                state["phase"] = "architect"
                state["stages"]["SOFTWARE-ARCHITECT"]["status"] = "running"
                state["stages"]["SOFTWARE-ARCHITECT"]["remediation_passes_limit"] = arch_cold_passes
                state["stages"]["ARCHITECT-COLD-REVIEW"]["configured_passes"] = arch_cold_passes
                save_state()

                def _on_arch_start(pid: int, pgid: int, log_f: str, run_id: str) -> None:
                    state["stages"]["SOFTWARE-ARCHITECT"].update(
                        {"pid": pid, "pgid": pgid, "log_file": log_f, "run_id": run_id}
                    )
                    save_state()

                prev_arch_cold = (prev_state.get("stages") or {}).get("ARCHITECT-COLD-REVIEW") or {}
                prev_arch_cold_log = Path(str(prev_arch_cold.get("log_file") or "")) if prev_arch_cold.get("log_file") else None
                reuse_arch_cold = bool(
                    arch_cold_passes > 0
                    and resume_arch
                    and prev_arch_cold.get("status") == "completed"
                    and prev_arch_cold_log is not None
                    and prev_arch_cold_log.is_file()
                )

                # Step 1.1: Software Architect drafts technical spec & resolves initial quality gates.
                if not reuse_arch_cold:
                    arch_prompt = build_architect_prompt(
                        repo_root,
                        version,
                        branch,
                        args.pr,
                        cold_review_cfg=arch_cold_cfg,
                        cold_review_passes=arch_cold_passes,
                    )
                    if resume_arch:
                        arch_prompt += (
                            "\n\nRESUME INSTRUCTION (MODEL SWITCH / CONTINUATION):\n"
                            "This worktree preserves prior partial draft work on `"
                            + branch
                            + "`. Inspect `git status`, `git diff`, and `docs/specs/"
                            + version
                            + "-technical-spec.md` first, keep all valid progress, finish any remaining sections, "
                            + (
                                "and pass deterministic quality gates to hand off directly to Orchestrator."
                                if arch_cold_passes <= 0
                                else "and pass deterministic quality gates so the pipeline controller can immediately run the read-only Independent Cold Review."
                            )
                        )

                    draft_rc, _ = _run_stage_agent(
                        repo_root=repo_root,
                        version=version,
                        stage_id="SOFTWARE-ARCHITECT",
                        role_key="software-architect",
                        cwd=wt_path,
                        branch=branch,
                        base_sha=base_sha,
                        provider=arch_cfg["provider"],
                        model=arch_cfg["model"],
                        thinking=arch_cfg["thinking"],
                        prompt_text=arch_prompt,
                        allow_subagent=False,
                        state_cb=_on_arch_start,
                    )
                    state["stages"]["SOFTWARE-ARCHITECT"]["exit_code"] = draft_rc
                    if draft_rc != 0:
                        state["stages"]["SOFTWARE-ARCHITECT"]["status"] = "failed"
                        state["status"] = "failed"
                        state["error"] = f"Software Architect draft pass exited with code {draft_rc}."
                        state["completed_utc"] = utc_now_iso()
                        save_state()
                        return draft_rc

                    draft_sync_ok, draft_sync_note = _sync_spec_worktree_to_pr(
                        repo_root,
                        wt_path,
                        branch,
                        f"{version}: draft technical spec and pass pre-review quality gates",
                    )
                    if not draft_sync_ok:
                        state["stages"]["SOFTWARE-ARCHITECT"]["status"] = "failed"
                        state["status"] = "failed"
                        state["error"] = draft_sync_note
                        state["completed_utc"] = utc_now_iso()
                        save_state()
                        return 1

                if arch_cold_passes <= 0:
                    # 0 cold review passes configured: skip ARCHITECT-COLD-REVIEW and triage, hand off directly.
                    state["stages"]["ARCHITECT-COLD-REVIEW"].update({"status": "skipped", "exit_code": 0})
                    save_state()
                else:
                    def _on_arch_cold_start(pid: int, pgid: int, log_f: str, run_id: str) -> None:
                        state["stages"]["ARCHITECT-COLD-REVIEW"].update(
                            {"pid": pid, "pgid": pgid, "log_file": log_f, "run_id": run_id}
                        )
                        save_state()

                    for pass_idx in range(1, arch_cold_passes + 1):
                        # Step 1.2: Read-only Independent Cold Review analyzes the technical spec and returns findings.
                        if pass_idx == 1 and reuse_arch_cold and prev_arch_cold_log is not None:
                            state["stages"]["ARCHITECT-COLD-REVIEW"].update(
                                {
                                    "status": "completed",
                                    "log_file": str(prev_arch_cold_log),
                                    "exit_code": 0,
                                    "run_id": prev_arch_cold.get("run_id", ""),
                                }
                            )
                            save_state()
                            arch_cold_log_path = prev_arch_cold_log
                        else:
                            state["stages"]["ARCHITECT-COLD-REVIEW"]["status"] = "running"
                            save_state()

                            arch_cold_prompt = build_architect_cold_review_prompt(
                                version,
                                branch,
                                resume=(pass_idx > 1),
                                pass_num=pass_idx,
                                max_passes=arch_cold_passes,
                            )
                            pre_arch_cold_snap = _snapshot_worktree_state(wt_path)
                            cold_rc, arch_cold_log_path = _run_stage_agent(
                                repo_root=repo_root,
                                version=version,
                                stage_id="ARCHITECT-COLD-REVIEW",
                                role_key="architect-cold-review",
                                cwd=wt_path,
                                branch=branch,
                                base_sha=base_sha,
                                provider=arch_cold_cfg["provider"],
                                model=arch_cold_cfg["model"],
                                thinking=arch_cold_cfg["thinking"],
                                prompt_text=arch_cold_prompt,
                                allow_subagent=False,
                                state_cb=_on_arch_cold_start,
                            )
                            arch_ro_ok, arch_ro_err = _enforce_read_only_worktree(wt_path, pre_arch_cold_snap, "ARCHITECT-COLD-REVIEW")
                            if not arch_ro_ok:
                                state["stages"]["ARCHITECT-COLD-REVIEW"]["exit_code"] = cold_rc or 1
                                state["stages"]["ARCHITECT-COLD-REVIEW"]["status"] = "failed"
                                state["stages"]["ARCHITECT-COLD-REVIEW"]["error"] = arch_ro_err
                                state["stages"]["SOFTWARE-ARCHITECT"]["status"] = "failed"
                                state["status"] = "failed"
                                state["error"] = arch_ro_err
                                state["completed_utc"] = utc_now_iso()
                                save_state()
                                return 1
                            state["stages"]["ARCHITECT-COLD-REVIEW"]["exit_code"] = cold_rc
                            if cold_rc != 0:
                                state["stages"]["ARCHITECT-COLD-REVIEW"]["status"] = "failed"
                                state["stages"]["SOFTWARE-ARCHITECT"]["status"] = "failed"
                                state["status"] = "failed"
                                state["error"] = f"Independent Cold Review (Architect) exited with code {cold_rc}."
                                state["completed_utc"] = utc_now_iso()
                                save_state()
                                return cold_rc
                            state["stages"]["ARCHITECT-COLD-REVIEW"]["status"] = "completed"
                            save_state()

                        arch_cold_findings = _extract_agent_output_body(arch_cold_log_path)
                        cr_status, cr_findings, _ = _parse_cold_review_outcome(arch_cold_findings, "ARCHITECT-STEP")
                        if pass_idx > 1 and (cr_status in ("PASS", "CLEAN") or cr_findings == 0):
                            break

                        pre_triage_head = run_git(wt_path, ["rev-parse", "HEAD"], timeout=10).stdout.strip()
                        # Step 1.3: Parent Software Architect triages & implements cold-review findings, re-runs gates, pushes & hands off.
                        triage_prompt = build_architect_triage_prompt(
                            repo_root,
                            version,
                            branch,
                            args.pr,
                            cold_review_cfg=arch_cold_cfg,
                            cold_review_findings=arch_cold_findings,
                            cold_review_log_path=str(arch_cold_log_path),
                            pass_num=pass_idx,
                            max_passes=arch_cold_passes,
                        )
                        if resume_arch and reuse_arch_cold and pass_idx == 1:
                            triage_prompt += (
                                "\n\nRESUME INSTRUCTION:\n"
                                f"This worktree preserves prior progress on `{branch}`. Inspect `git status` and `docs/specs/{version}-technical-spec.md`, "
                                "complete any remaining cold-review triage or quality-gate fixes, commit, push, and hand off directly to Orchestrator."
                            )

                        rc, arch_triage_log_path = _run_stage_agent(
                            repo_root=repo_root,
                            version=version,
                            stage_id="SOFTWARE-ARCHITECT",
                            role_key="software-architect",
                            cwd=wt_path,
                            branch=branch,
                            base_sha=base_sha,
                            provider=arch_cfg["provider"],
                            model=arch_cfg["model"],
                            thinking=arch_cfg["thinking"],
                            prompt_text=triage_prompt,
                            allow_subagent=False,
                            state_cb=_on_arch_start,
                        )
                        state["stages"]["SOFTWARE-ARCHITECT"]["exit_code"] = rc
                        if rc != 0:
                            state["stages"]["SOFTWARE-ARCHITECT"]["status"] = "failed"
                            state["status"] = "failed"
                            state["error"] = f"Software Architect exited with code {rc}."
                            state["completed_utc"] = utc_now_iso()
                            save_state()
                            return rc

                        if pass_idx < arch_cold_passes:
                            if cr_status in ("PASS", "CLEAN") or cr_findings == 0:
                                break
                            triage_body = _extract_agent_output_body(arch_triage_log_path)
                            _, _, triage_accepted = _parse_cold_review_outcome(triage_body, "ARCHITECT-STEP")
                            post_triage_head = run_git(wt_path, ["rev-parse", "HEAD"], timeout=10).stdout.strip()
                            if triage_accepted == 0 and post_triage_head == pre_triage_head:
                                break
                            inter_sync_ok, inter_sync_note = _sync_spec_worktree_to_pr(
                                repo_root,
                                wt_path,
                                branch,
                                f"{version}: apply Software Architect cold-review pass {pass_idx} updates",
                            )
                            if not inter_sync_ok:
                                state["stages"]["SOFTWARE-ARCHITECT"]["status"] = "failed"
                                state["status"] = "failed"
                                state["error"] = inter_sync_note
                                state["completed_utc"] = utc_now_iso()
                                save_state()
                                return 1
                            base_sha = run_git(wt_path, ["rev-parse", "HEAD"], timeout=10).stdout.strip() or base_sha

                ok, note = verify_architect_handoff(wt_path, version)
                state["stages"]["SOFTWARE-ARCHITECT"]["handoff_note"] = note
                if not ok:
                    state["stages"]["SOFTWARE-ARCHITECT"]["status"] = "failed"
                    state["status"] = "failed"
                    state["error"] = note
                    state["completed_utc"] = utc_now_iso()
                    save_state()
                    return 1

                # Ensure all cold-review triage and quality-gate changes are committed & pushed to the PR
                sync_ok, sync_note = _sync_spec_worktree_to_pr(
                    repo_root,
                    wt_path,
                    branch,
                    f"{version}: apply Software Architect cold-review triage and quality-gate updates",
                )
                if not sync_ok:
                    state["stages"]["SOFTWARE-ARCHITECT"]["status"] = "failed"
                    state["status"] = "failed"
                    state["error"] = sync_note
                    state["completed_utc"] = utc_now_iso()
                    save_state()
                    return 1

                state["stages"]["SOFTWARE-ARCHITECT"]["status"] = "completed"
                spec_wt_should_cleanup = True
                fetched_branch = True
                save_state()
            except Exception as exc:
                state["stages"]["SOFTWARE-ARCHITECT"]["status"] = "failed"
                state["status"] = "failed"
                state["error"] = str(exc)
                state["completed_utc"] = utc_now_iso()
                save_state()
                return 1

            # Only auto-chain into Orchestrator if Orchestrator Auto-Start is enabled.
            if not load_stage_auto_start().get("ORCHESTRATOR", False):
                state["phase"] = "awaiting-orchestrator"
                state["status"] = "completed"
                state["completed_utc"] = utc_now_iso()
                save_state()
                return 0
    finally:
        if shared_spec_wt is not None and spec_wt_should_cleanup:
            _cleanup_spec_worktree(repo_root, shared_spec_wt)

    # Stage 2: Orchestrator Handoff
    try:
        if not fetched_branch:
            run_git(repo_root, ["fetch", "origin", branch], timeout=120)
        base_sha = run_git(repo_root, ["rev-parse", f"origin/{branch}"], timeout=15).stdout.strip()
        if not base_sha:
            base_sha = run_git(repo_root, ["rev-parse", "HEAD"], timeout=15).stdout.strip()

        orch_cfg = effective_roles["orchestrator"]
        orch_prompt = build_orchestrator_prompt(repo_root, version, branch, args.pr)
        if bool(getattr(args, "resume_orchestrator", False)):
            orch_prompt += (
                "\n\nRESUME INSTRUCTION (MODEL SWITCH / CONTINUATION):\n"
                f"Resume `{version}-impl` from its current merged commits and existing worktrees without reverting valid progress, "
                f"honoring updated per-role models in `Saved/Logs/orchestrator/{version}/run-overrides.json`."
            )
        state["phase"] = "orchestrator"
        state["stages"]["ORCHESTRATOR"]["status"] = "running"
        save_state()

        def _on_orch_start(pid: int, pgid: int, log_f: str, run_id: str) -> None:
            state["stages"]["ORCHESTRATOR"].update(
                {"pid": pid, "pgid": pgid, "log_file": log_f, "run_id": run_id}
            )
            save_state()

        if bool(getattr(args, "wave_controller", False)):
            state["phase"] = "orchestrator"
            state["stages"]["ORCHESTRATOR"]["status"] = "running"
            save_state()
            wave_rc, wave_summary = run_deterministic_wave_controller(
                repo_root=repo_root,
                version=version,
                spec_path=repo_root / "docs" / "specs" / f"{version}-technical-spec.md",
                prod_spec_path=repo_root / "docs" / "specs" / f"{version}.md",
                impl_branch=f"{version}-impl",
                effective_roles=effective_roles,
                max_escalations=getattr(args, "max_escalations", None),
                state_cb=_on_orch_start,
                dry_run=bool(args.dry_run),
            )
            state["stages"]["ORCHESTRATOR"].update(exit_code=wave_rc, status="completed" if wave_rc == 0 else "failed", handoff_note=wave_summary)
            state["status"] = "completed" if wave_rc == 0 else "failed"
            state["completed_utc"] = utc_now_iso()
            save_state()
            return wave_rc

        rc, orch_log = _run_stage_agent(
            repo_root=repo_root,
            version=version,
            stage_id="ORCHESTRATOR",
            role_key="orchestrator",
            cwd=repo_root,
            branch=f"{version}-impl",
            base_sha=base_sha,
            provider=orch_cfg["provider"],
            model=orch_cfg["model"],
            thinking=orch_cfg["thinking"],
            prompt_text=orch_prompt,
            allow_subagent=False,
            state_cb=_on_orch_start,
        )
        outcome = _orchestrator_outcome(rc, orch_log)
        state["stages"]["ORCHESTRATOR"].update(exit_code=rc, **outcome)
        state.update(outcome)
        blocked = outcome["status"] == "blocked"
        state["completed_utc"] = None if blocked else utc_now_iso()
        save_state()
        return 3 if blocked else rc
    except Exception as exc:
        state["stages"]["ORCHESTRATOR"]["status"] = "failed"
        state["status"] = "failed"
        state["error"] = str(exc)
        state["completed_utc"] = utc_now_iso()
        save_state()
        return 1


def _terminate_pgid(pgid: int | None, pid: int | None) -> None:
    terminate_process_tree(pid, pgid, grace_sec=1.5)


def _terminate_runner_pid(rpid: Any) -> bool:
    """Terminate pipeline runner_pid FIRST (SIGTERM -> brief wait -> SIGKILL) to prevent state-overwrite races."""
    if not isinstance(rpid, int) or rpid <= 0 or rpid == os.getpid() or not _pid_is_live(rpid):
        return False
    return terminate_process_tree(rpid, grace_sec=1.8)


def cmd_stop(args: argparse.Namespace) -> int:
    repo_root = find_repo_root(args.repo_root)
    version = args.version
    sp = pipeline_state_path(repo_root, version)
    wd_active = orchestrator_runtime_dir(repo_root) / "active"

    stopped_any = False
    stopped_workers: list[str] = []

    if sp.is_file():
        state = _safe_read_json(sp) or {}
        if isinstance(state, dict):
            # Kill runner_pid FIRST so it cannot wake up and overwrite pipeline-state.json with "failed"
            if _terminate_runner_pid(state.get("runner_pid")):
                stopped_any = True

            for stage in (state.get("stages") or {}).values():
                if isinstance(stage, dict) and stage.get("status") == "running":
                    _terminate_pgid(stage.get("pgid"), stage.get("pid"))
                    stage["status"] = "stopped"
                    stopped_any = True

            state["status"] = "stopped"
            state["updated_utc"] = utc_now_iso()
            state["completed_utc"] = utc_now_iso()
            atomic_write_json(sp, state)

    # Terminate ONLY version-matching active stage and ticket worker processes
    if wd_active.is_dir():
        done_utc = utc_now_iso()
        for meta_file in sorted(wd_active.glob("*.json")):
            if meta_file.name.endswith(".exit.json"):
                continue
            meta = _safe_read_json(meta_file)
            if not isinstance(meta, dict):
                continue
            if not _meta_matches_version(meta, version):
                continue
            stopped_any = True
            tid = _finalize_stopped_worker_meta(wd_active, meta_file, meta, meta_file.stem, done_utc)
            stopped_workers.append(tid)

    if not sp.is_file() and not stopped_workers:
        print(json.dumps({"stopped": False, "reason": "No pipeline state or active workers found"}))
        return 0

    print(json.dumps({"stopped": stopped_any or bool(stopped_workers), "version": version, "stopped_workers": stopped_workers}))
    return 0


def _finalize_stopped_worker_meta(
    wd_active: Path,
    meta_file: Path,
    meta: dict[str, Any],
    fallback_tid: str,
    done_utc: str,
) -> str:
    """Terminate an active worker metadata entry, append exit marker safely, and write .exit.json."""
    _terminate_pgid(meta.get("pgid"), meta.get("pid"))
    tid = str(meta.get("ticket_id") or fallback_tid)
    log_file = str(meta.get("log_file") or "")
    if log_file and Path(log_file).is_file():
        try:
            with Path(log_file).open("a", encoding="utf-8") as fh:
                fh.write(f"\n=== ORCHESTRATOR CHILD EXIT code=-15 utc={done_utc} ===\n")
        except OSError:
            pass
    atomic_write_json(
        wd_active / f"{tid}.exit.json",
        {
            "run_id": str(meta.get("run_id") or tid),
            "exit_code": -15,
            "completed_utc": done_utc,
            "log_file": log_file,
            "stopped_by_user": True,
        },
    )
    meta_file.unlink(missing_ok=True)
    return tid


def cmd_status(args: argparse.Namespace) -> int:
    repo_root = find_repo_root(args.repo_root)
    sp = pipeline_state_path(repo_root, args.version)
    if not sp.is_file():
        print(json.dumps({"exists": False, "version": args.version}))
        return 0
    state = _safe_read_json(sp)
    if not isinstance(state, dict):
        print(json.dumps({"exists": False, "version": args.version, "error": "Corrupt pipeline-state.json"}))
        return 0
    rpid = state.get("runner_pid")
    state["runner_alive"] = bool(isinstance(rpid, int) and pid_alive(rpid))
    print(json.dumps(state, indent=2))
    return 0


def _persist_single_role_override(
    repo_root: Path,
    version: str,
    role_key: str,
    provider: str | None,
    model: str | None,
    thinking: str | None,
) -> None:
    if not role_key or not any((provider, model, thinking)):
        return
    ov_path = run_overrides_path(repo_root, version)
    existing = _safe_read_json(ov_path)
    if not isinstance(existing, dict):
        existing = {}
    roles = dict(existing.get("roles") or {})
    sources = dict(existing.get("sources") or {})
    cur = dict(roles.get(role_key) or {})
    if provider:
        cur["provider"] = provider
    if model:
        cur["model"] = model
    if thinking and thinking.strip().lower() in VALID_THINKING_LEVELS:
        cur["thinking"] = thinking.strip().lower()
    if not cur:
        return
    roles[role_key] = cur
    sources[role_key] = "custom"
    payload = dict(existing)
    payload.update(
        {
            "version": version,
            "updated_utc": utc_now_iso(),
            "roles": roles,
            "sources": sources,
        }
    )
    atomic_write_json(ov_path, payload)


def _find_active_stage_file(active_dir: Path, stage_id: str, version: str) -> Path | None:
    for cand in _stage_reset_id_set(stage_id, version):
        p = active_dir / f"{cand}.json"
        if p.is_file():
            meta = _safe_read_json(p)
            if isinstance(meta, dict) and not _meta_matches_version(meta, version):
                continue
            return p
    return None


def cmd_stage_stop(args: argparse.Namespace) -> int:
    """Stop a single running stage cleanly while preserving its worktree for Resume."""
    repo_root = find_repo_root(args.repo_root)
    version = args.version
    stage_id = args.stage.strip()
    wd_active = orchestrator_runtime_dir(repo_root) / "active"

    stopped = False
    sp = pipeline_state_path(repo_root, version)
    stage_ids_to_stop = [stage_id]
    if stage_id == "PRODUCT-MANAGER":
        stage_ids_to_stop.append("PM-COLD-REVIEW")
    elif stage_id == "SOFTWARE-ARCHITECT":
        stage_ids_to_stop.append("ARCHITECT-COLD-REVIEW")

    primary_pipeline_stages = (
        "PRODUCT-MANAGER",
        "PM-COLD-REVIEW",
        "SOFTWARE-ARCHITECT",
        "ARCHITECT-COLD-REVIEW",
        "ORCHESTRATOR",
        "RELEASE-LOCK",
    )
    if stage_id in primary_pipeline_stages and sp.is_file():
        state = _safe_read_json(sp)
        if isinstance(state, dict):
            # Kill runner_pid FIRST (including when stopping a nested cold-review so runner doesn't overwrite to "failed")
            if _terminate_runner_pid(state.get("runner_pid")):
                stopped = True
            for sid in stage_ids_to_stop:
                st_obj = (state.get("stages") or {}).get(sid)
                if isinstance(st_obj, dict):
                    if st_obj.get("pgid") or st_obj.get("pid"):
                        _terminate_pgid(st_obj.get("pgid"), st_obj.get("pid"))
                        stopped = True
                    if sid == stage_id or st_obj.get("status") == "running":
                        st_obj["status"] = "stopped"
            if stage_id not in ("PM-COLD-REVIEW", "ARCHITECT-COLD-REVIEW"):
                state["status"] = "stopped"
            state["updated_utc"] = utc_now_iso()
            atomic_write_json(sp, state)

    for sid in stage_ids_to_stop:
        meta_file = _find_active_stage_file(wd_active, sid, version)
        if meta_file and meta_file.is_file():
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                meta = {}
            stopped = True
            _finalize_stopped_worker_meta(wd_active, meta_file, meta, sid, utc_now_iso())

    print(json.dumps({"stopped": stopped, "version": version, "stage": stage_id}))
    return 0


def _locate_version_spec_file(repo_root: Path, version: str, filename: str) -> Path | None:
    """Locate a version spec file in repo_root, sibling worktrees, or materialize it from git refs."""
    rel = Path("docs") / "specs" / filename
    prefix = project_worktree_prefix(repo_root)
    candidates: list[Path] = [
        repo_root / rel,
        repo_root.parent / f"{prefix}-{version}-spec" / rel,
        repo_root.parent / f"{prefix}-{version}-impl" / rel,
    ]
    # Also inspect any active registered git worktree on <version>-impl or <version>-spec
    wt_list = run_git(repo_root, ["worktree", "list", "--porcelain"], timeout=10)
    if wt_list.returncode == 0:
        cur_wt: Path | None = None
        for line in wt_list.stdout.splitlines():
            if line.startswith("worktree "):
                cur_wt = Path(line.split(" ", 1)[1].strip())
            elif line.startswith("branch ") and cur_wt is not None:
                br = line.split(" ", 1)[1].strip().removeprefix("refs/heads/")
                if br in (f"{version}-impl", f"{version}-spec") or br.startswith(f"{version}-impl-"):
                    cand = cur_wt / rel
                    if cand not in candidates:
                        candidates.append(cand)
    for cand in candidates:
        if cand.is_file():
            return cand

    # Fallback: read from git branches / origin refs and materialize into gitignored orchestrator cache
    for ref in (f"{version}-impl", f"origin/{version}-impl", f"{version}-spec", f"origin/{version}-spec"):
        res = run_git(repo_root, ["show", f"{ref}:docs/specs/{filename}"], timeout=10)
        if res.returncode == 0 and res.stdout.strip():
            cache_path = orchestrator_runtime_dir(repo_root) / version / f"cached-{filename}"
            atomic_write_text(cache_path, res.stdout)
            return cache_path
    return None


def _locate_tech_spec(repo_root: Path, version: str) -> Path | None:
    return _locate_version_spec_file(repo_root, version, f"{version}-technical-spec.md")


def _locate_prod_spec(repo_root: Path, version: str) -> Path | None:
    return _locate_version_spec_file(repo_root, version, f"{version}.md")


def _find_worktree_for_branch(repo_root: Path, branch_name: str) -> Path | None:
    wt_list = run_git(repo_root, ["worktree", "list", "--porcelain"], timeout=10)
    if wt_list.returncode != 0:
        return None
    cur_wt: Path | None = None
    for line in wt_list.stdout.splitlines():
        if line.startswith("worktree "):
            cur_wt = Path(line.split(" ", 1)[1].strip())
        elif line.startswith("branch ") and cur_wt is not None:
            br = line.split(" ", 1)[1].strip().removeprefix("refs/heads/")
            if br == branch_name and cur_wt.is_dir():
                return cur_wt
    return None


def _latest_ticket_run_info(repo_root: Path, version: str, ticket_id: str) -> tuple[int, str]:
    """Return prior attempt and base for this ticket, never a similarly named remediation."""
    logs = dispatch_logs(orchestrator_runtime_dir(repo_root) / version, ticket_id)
    if not logs:
        return 0, ""
    header = dispatch_header(logs[-1])
    base = header.get("Base SHA", "")
    attempt = header.get("Attempt", "")
    prior = max(len(logs), int(attempt) if attempt.isdecimal() else 0)
    return prior, base if re.fullmatch(r"[0-9a-fA-F]{7,40}", base) else ""


def cmd_stage_start(args: argparse.Namespace) -> int:
    """Start or resume a single stage (with newly selected model overrides)."""
    repo_root = find_repo_root(args.repo_root)
    version = args.version
    stage_id = args.stage.strip()
    mode = args.mode
    branch = args.branch or f"{version}-spec"
    if branch in ("main", "master"):
        branch = f"{version}-spec"
    if not valid_git_ref(branch):
        print(f"ERROR: Invalid git branch ref: {branch!r}", file=sys.stderr)
        return 2

    role_key = ROLE_ALIASES.get((args.role or "").strip().lower(), "")
    if not role_key:
        role_defaults_by_stage = {
            "PRODUCT-MANAGER": "product-manager",
            "PM-COLD-REVIEW": "pm-cold-review",
            "SOFTWARE-ARCHITECT": "software-architect",
            "ARCHITECT-COLD-REVIEW": "architect-cold-review",
            "ORCHESTRATOR": "orchestrator",
            "REVIEW-DESIGN": "designer",
            "REVIEW-ART": "art-reviewer",
            "CODE-REVIEW": "code-reviewer",
            "STAGE1-GATES": "orchestrator",
            "RELEASE-LOCK": "orchestrator",
        }
        role_key = role_defaults_by_stage.get(stage_id, "")

    if not args.dry_run:
        live_pid = _find_live_stage_pid(repo_root, version, stage_id)
        if live_pid is not None:
            print(
                json.dumps(
                    {
                        "error": f"Stage {stage_id} is already running (PID {live_pid}). Stop it first before starting again.",
                        "already_running": True,
                        "pid": live_pid,
                        "stage": stage_id,
                        "version": version,
                    }
                )
            )
            return 2

    if role_key:
        _persist_single_role_override(repo_root, version, role_key, args.provider, args.model, args.thinking)

    if stage_id == "PM-COLD-REVIEW":
        spec_text = _read_spec_text_from_ref(repo_root, branch, version)
        ui_ov = load_run_overrides(repo_root, version)
        effective_roles, _ = compute_effective_overrides(spec_text, ui_ov)
        cold_cfg = effective_roles.get("pm-cold-review") or {
            "provider": args.provider or "antigravity",
            "model": args.model or "gemini-4-neon",
            "thinking": args.thinking or "high",
            "source": "default",
        }
        if args.dry_run:
            print(json.dumps({"dry_run": True, "stage": stage_id, "role": "pm-cold-review", "routing": cold_cfg}))
            return 0
        if (repo_root / "docs" / "specs" / f"{version}.md").is_file():
            wt_path = repo_root
            base_sha = run_git(wt_path, ["rev-parse", "HEAD"], timeout=10).stdout.strip() or "HEAD"
        else:
            wt_path, base_sha = _prepare_spec_worktree(repo_root, version, branch, preserve_existing=True)
        sp = pipeline_state_path(repo_root, version)
        state = json.loads(sp.read_text(encoding="utf-8")) if sp.is_file() else {"version": version, "branch": branch, "stages": {}}
        state.setdefault("stages", {})
        state["stages"]["PM-COLD-REVIEW"] = {
            "status": "running",
            "provider": cold_cfg["provider"],
            "model": cold_cfg["model"],
            "thinking": cold_cfg["thinking"],
            "source": cold_cfg.get("source", "default"),
            "started_utc": utc_now_iso(),
        }
        state["updated_utc"] = utc_now_iso()
        atomic_write_json(sp, state)

        def _on_pm_cold_start(pid: int, pgid: int, log_f: str, run_id: str) -> None:
            state["stages"]["PM-COLD-REVIEW"].update(
                {"pid": pid, "pgid": pgid, "log_file": log_f, "run_id": run_id}
            )
            state["updated_utc"] = utc_now_iso()
            atomic_write_json(sp, state)

        cold_prompt = build_pm_cold_review_prompt(version, branch, resume=(mode == "resume"))
        pre_cold_snap = _snapshot_worktree_state(wt_path)

        rc, log_path = _run_stage_agent(
            repo_root=repo_root,
            version=version,
            stage_id="PM-COLD-REVIEW",
            role_key="pm-cold-review",
            cwd=wt_path,
            branch=branch,
            base_sha=base_sha,
            provider=cold_cfg["provider"],
            model=cold_cfg["model"],
            thinking=cold_cfg["thinking"],
            prompt_text=cold_prompt,
            allow_subagent=False,
            state_cb=_on_pm_cold_start,
        )
        ro_ok, ro_err = _enforce_read_only_worktree(wt_path, pre_cold_snap, "PM-COLD-REVIEW")
        if not ro_ok:
            state["stages"]["PM-COLD-REVIEW"]["exit_code"] = rc or 1
            state["stages"]["PM-COLD-REVIEW"]["status"] = "failed"
            state["stages"]["PM-COLD-REVIEW"]["error"] = ro_err
            state["stages"]["PM-COLD-REVIEW"]["completed_utc"] = utc_now_iso()
            state["updated_utc"] = utc_now_iso()
            atomic_write_json(sp, state)
            print(ro_err, file=sys.stderr)
            return 1
        state["stages"]["PM-COLD-REVIEW"]["exit_code"] = rc
        state["stages"]["PM-COLD-REVIEW"]["status"] = "completed" if rc == 0 else "failed"
        state["stages"]["PM-COLD-REVIEW"]["completed_utc"] = utc_now_iso()
        state["updated_utc"] = utc_now_iso()
        atomic_write_json(sp, state)
        if log_path.is_file():
            print(log_path.read_text(encoding="utf-8", errors="replace"))
        return rc

    if stage_id == "PRODUCT-MANAGER":
        run_args = argparse.Namespace(
            repo_root=repo_root,
            version=version,
            branch=branch,
            pr=args.pr,
            head_sha="",
            overrides_json=run_overrides_path(repo_root, version) if run_overrides_path(repo_root, version).is_file() else None,
            skip_pm=False,
            resume_pm=(mode == "resume"),
            skip_architect=False,
            resume_architect=False,
            resume_orchestrator=False,
            dry_run=args.dry_run,
        )
        return cmd_run(run_args)

    if stage_id == "ARCHITECT-COLD-REVIEW":
        spec_text = _read_spec_text_from_ref(repo_root, branch, version)
        ui_ov = load_run_overrides(repo_root, version)
        effective_roles, _ = compute_effective_overrides(spec_text, ui_ov)
        cold_cfg = effective_roles.get("architect-cold-review") or {
            "provider": args.provider or "antigravity",
            "model": args.model or "gemini-4-neon",
            "thinking": args.thinking or "high",
            "source": "default",
        }
        if args.dry_run:
            print(json.dumps({"dry_run": True, "stage": stage_id, "role": "architect-cold-review", "routing": cold_cfg}))
            return 0
        if (repo_root / "docs" / "specs" / f"{version}-technical-spec.md").is_file():
            wt_path = repo_root
            base_sha = run_git(wt_path, ["rev-parse", "HEAD"], timeout=10).stdout.strip() or "HEAD"
        else:
            wt_path, base_sha = _prepare_spec_worktree(repo_root, version, branch, preserve_existing=True)
        sp = pipeline_state_path(repo_root, version)
        state = json.loads(sp.read_text(encoding="utf-8")) if sp.is_file() else {"version": version, "branch": branch, "stages": {}}
        state.setdefault("stages", {})
        state["stages"]["ARCHITECT-COLD-REVIEW"] = {
            "status": "running",
            "provider": cold_cfg["provider"],
            "model": cold_cfg["model"],
            "thinking": cold_cfg["thinking"],
            "source": cold_cfg.get("source", "default"),
            "started_utc": utc_now_iso(),
        }
        state["updated_utc"] = utc_now_iso()
        atomic_write_json(sp, state)

        def _on_cold_start(pid: int, pgid: int, log_f: str, run_id: str) -> None:
            state["stages"]["ARCHITECT-COLD-REVIEW"].update(
                {"pid": pid, "pgid": pgid, "log_file": log_f, "run_id": run_id}
            )
            state["updated_utc"] = utc_now_iso()
            atomic_write_json(sp, state)

        cold_prompt = build_architect_cold_review_prompt(version, branch, resume=(mode == "resume"))
        pre_arch_cold_snap = _snapshot_worktree_state(wt_path)

        rc, log_path = _run_stage_agent(
            repo_root=repo_root,
            version=version,
            stage_id="ARCHITECT-COLD-REVIEW",
            role_key="architect-cold-review",
            cwd=wt_path,
            branch=branch,
            base_sha=base_sha,
            provider=cold_cfg["provider"],
            model=cold_cfg["model"],
            thinking=cold_cfg["thinking"],
            prompt_text=cold_prompt,
            allow_subagent=False,
            state_cb=_on_cold_start,
        )
        arch_ro_ok, arch_ro_err = _enforce_read_only_worktree(wt_path, pre_arch_cold_snap, "ARCHITECT-COLD-REVIEW")
        if not arch_ro_ok:
            state["stages"]["ARCHITECT-COLD-REVIEW"]["exit_code"] = rc or 1
            state["stages"]["ARCHITECT-COLD-REVIEW"]["status"] = "failed"
            state["stages"]["ARCHITECT-COLD-REVIEW"]["error"] = arch_ro_err
            state["stages"]["ARCHITECT-COLD-REVIEW"]["completed_utc"] = utc_now_iso()
            state["updated_utc"] = utc_now_iso()
            atomic_write_json(sp, state)
            print(arch_ro_err, file=sys.stderr)
            return 1
        state["stages"]["ARCHITECT-COLD-REVIEW"]["exit_code"] = rc
        state["stages"]["ARCHITECT-COLD-REVIEW"]["status"] = "completed" if rc == 0 else "failed"
        state["stages"]["ARCHITECT-COLD-REVIEW"]["completed_utc"] = utc_now_iso()
        state["updated_utc"] = utc_now_iso()
        atomic_write_json(sp, state)
        if log_path.is_file():
            print(log_path.read_text(encoding="utf-8", errors="replace"))
        return rc

    if stage_id == "SOFTWARE-ARCHITECT":
        run_args = argparse.Namespace(
            repo_root=repo_root,
            version=version,
            branch=branch,
            pr=args.pr,
            head_sha="",
            overrides_json=run_overrides_path(repo_root, version) if run_overrides_path(repo_root, version).is_file() else None,
            skip_pm=True,
            resume_pm=False,
            skip_architect=False,
            resume_architect=(mode == "resume"),
            resume_orchestrator=False,
            dry_run=args.dry_run,
        )
        return cmd_run(run_args)

    if stage_id == "ORCHESTRATOR":
        run_args = argparse.Namespace(
            repo_root=repo_root,
            version=version,
            branch=branch,
            pr=args.pr,
            head_sha="",
            overrides_json=run_overrides_path(repo_root, version) if run_overrides_path(repo_root, version).is_file() else None,
            skip_architect=True,
            resume_architect=False,
            resume_orchestrator=(mode == "resume"),
            dry_run=args.dry_run,
        )
        return cmd_run(run_args)

    integration = ""
    if not args.dry_run and stage_id in {"STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART", "CODE-REVIEW", "RELEASE-LOCK"}:
        integration = run_git(repo_root, ["rev-parse", "--verify", f"refs/heads/{version}-impl"]).stdout.strip()
        expected = os.environ.get("WORKFLOW_INTEGRATION_SHA", integration)
        if not integration or integration != expected:
            print("ERROR: Missing or changed implementation head; refresh this handoff.", file=sys.stderr)
            return 2
        if stage_id in {"CODE-REVIEW", "RELEASE-LOCK"}:
            try:
                check_review_chain(orchestrator_runtime_dir(repo_root) / version, integration,
                                   release=stage_id == "RELEASE-LOCK")
            except (ValueError, OSError) as exc:
                print(f"ERROR: Review prerequisites: {exc}", file=sys.stderr)
                return 2

    if stage_id == "RELEASE-LOCK":
        spec_text = _read_spec_text_from_ref(repo_root, branch, version)
        ui_ov = load_run_overrides(repo_root, version)
        effective_roles, _ = compute_effective_overrides(spec_text, ui_ov)
        rel_cfg = effective_roles.get("orchestrator") or {
            "provider": args.provider or "antigravity",
            "model": args.model or "gemini-4-neon",
            "thinking": args.thinking or "high",
            "source": "default",
        }
        if args.dry_run:
            print(
                json.dumps(
                    {
                        "dry_run": True,
                        "stage": "RELEASE-LOCK",
                        "version": version,
                        "branch": branch,
                        "role": "orchestrator",
                        "routing": rel_cfg,
                    },
                    indent=2,
                )
            )
            return 0
        _ensure_watchdog(repo_root)
        base_sha = integration
        sp = pipeline_state_path(repo_root, version)
        state = _safe_read_json(sp) if sp.is_file() else {}
        if not isinstance(state, dict):
            state = {}
        state.setdefault("version", version)
        state.setdefault("branch", branch)
        state.setdefault("stages", {})
        state["stages"]["RELEASE-LOCK"] = {
            "status": "running",
            "provider": rel_cfg["provider"],
            "model": rel_cfg["model"],
            "thinking": rel_cfg["thinking"],
            "source": rel_cfg.get("source", "default"),
            "started_utc": utc_now_iso(),
        }
        state["updated_utc"] = utc_now_iso()
        atomic_write_json(sp, state)

        def _on_rel_start(pid: int, pgid: int, log_f: str, run_id: str) -> None:
            state["stages"]["RELEASE-LOCK"].update({"pid": pid, "pgid": pgid, "log_file": log_f, "run_id": run_id})
            state["updated_utc"] = utc_now_iso()
            atomic_write_json(sp, state)

        rel_prompt = build_release_lock_prompt(repo_root, version, branch, args.pr)
        rc, _ = _run_stage_agent(
            repo_root=repo_root,
            version=version,
            stage_id="RELEASE-LOCK",
            role_key="orchestrator",
            cwd=repo_root,
            branch=branch,
            base_sha=base_sha,
            provider=rel_cfg["provider"],
            model=rel_cfg["model"],
            thinking=rel_cfg["thinking"],
            prompt_text=rel_prompt,
            allow_subagent=False,
            state_cb=_on_rel_start,
        )
        state["stages"]["RELEASE-LOCK"]["exit_code"] = rc
        state["stages"]["RELEASE-LOCK"]["status"] = "completed" if rc == 0 else "failed"
        state["stages"]["RELEASE-LOCK"]["completed_utc"] = utc_now_iso()
        state["updated_utc"] = utc_now_iso()
        atomic_write_json(sp, state)
        return rc

    tech_spec = _locate_tech_spec(repo_root, version)
    if tech_spec is None:
        print(f"ERROR: Cannot start stage {stage_id}: docs/specs/{version}-technical-spec.md not found locally or in git refs.", file=sys.stderr)
        return 2

    if stage_id == "STAGE1-GATES":
        impl_wt = _find_worktree_for_branch(repo_root, f"{version}-impl")
        run_cwd = impl_wt if impl_wt else repo_root
        gate_script = run_cwd / "quality-gates" / "run_gates.py"
        if gate_script.is_file():
            exe = _resolve_repo_python(run_cwd)
            gate_cmd = [
                exe,
                str(gate_script),
                "code-quality",
                "correctness-maintainability",
                "security-privacy",
                "art-quality",
                "--run-tests",
                "--spec",
                str(tech_spec),
            ]
        else:
            gate_cmd = ["bash", "tools/verify-all.sh", "--suite", "gates", "--spec", str(tech_spec)]
        if args.dry_run:
            print(json.dumps({"dry_run": True, "stage": stage_id, "cwd": str(run_cwd), "cmd": gate_cmd, "spec": str(tech_spec)}))
            return 0
        if run_git(run_cwd, ["rev-parse", "HEAD"]).stdout.strip() != integration:
            print("ERROR: Gate checkout does not match the current integration.", file=sys.stderr)
            return 2
        wd_dir = orchestrator_runtime_dir(repo_root)
        attempt, run_id, log_path = reserve_dispatch(wd_dir / version, stage_id)
        active_dir = wd_dir / "active"
        active_dir.mkdir(parents=True, exist_ok=True)
        meta_path = active_dir / "STAGE1-GATES.json"
        exit_marker = active_dir / "STAGE1-GATES.exit.json"
        exit_marker.unlink(missing_ok=True)
        header = (
            f"=== ORCHESTRATOR CHILD DISPATCH ===\n"
            f"Ticket ID:    STAGE1-GATES\n"
            f"Run ID:       {run_id}\n"
            f"Attempt:      {attempt}\n"
            f"Role Profile: {resolve_role_doc_path(repo_root, 'orchestrator')} (orchestrator)\n"
            f"Runtime:      {Path(gate_cmd[0]).name}\n"
            f"Worktree:     {run_cwd}\n"
            f"Branch:       {version}-impl\n"
            f"Base SHA:     {integration}\n"
            f"Dispatch UTC: {utc_now_iso()}\n"
            f"Command:      {' '.join(shlex.quote(c) for c in gate_cmd)}\n"
            f"===================================\n\n"
        )
        atomic_write_text(log_path, header)
        rc = 1
        with log_path.open("a", encoding="utf-8", buffering=1) as fh:
            proc = subprocess.Popen(
                gate_cmd,
                cwd=str(run_cwd),
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            pgid = safe_getpgid(proc.pid) or proc.pid
            atomic_write_json(
                meta_path,
                {
                    "ticket_id": "STAGE1-GATES",
                    "attempt": attempt,
                    "version": version,
                    "run_id": run_id,
                    "pid": proc.pid,
                    "pgid": pgid,
                    "proc_start_ticks": proc_start_ticks(proc.pid) or 0,
                    "profile": "HEADLESS_FAST",
                    "role": "orchestrator",
                    "worktree": str(run_cwd),
                    "branch": f"{version}-impl",
                    "log_file": str(log_path),
                    "dispatch_epoch": time.time(),
                    "stall_sec": 1800,
                    "max_wall_sec": 1800,
                    "is_authoring": False,
                },
            )
            try:
                rc = proc.wait(timeout=1800)
            except subprocess.TimeoutExpired:
                _terminate_pgid(pgid, proc.pid)
                rc = 124
                fh.write("\nERROR: STAGE1-GATES timed out after 1800s.\n")
            done = utc_now_iso()
            fh.write(f"\n=== ORCHESTRATOR CHILD EXIT code={rc} utc={done} ===\n")
            fh.flush()
        atomic_write_json(
            exit_marker,
            {
                "run_id": run_id,
                "exit_code": rc,
                "completed_utc": done,
                "log_file": str(log_path),
                "exit_reason": "timeout" if rc == 124 else "",
            },
        )
        meta_path.unlink(missing_ok=True)
        return rc

    # Ticket (ARCH-NNN) or Review Stage (REVIEW-DESIGN / REVIEW-ART / CODE-REVIEW)
    dispatch_mode = {
        "REVIEW-DESIGN": "visual-review",
        "REVIEW-ART": "art-review",
        "CODE-REVIEW": "code-review",
    }.get(stage_id, "ticket")
    ticket_id = {
        "REVIEW-DESIGN": f"DESIGN-REVIEW-{version}",
        "REVIEW-ART": f"ART-REVIEW-{version}",
        "CODE-REVIEW": f"CODE-REVIEW-{version}",
    }.get(stage_id, stage_id)

    prior_runs, prior_base_sha = _latest_ticket_run_info(repo_root, version, ticket_id)
    attempt_num = (prior_runs + 1) if mode == "resume" else 1
    if integration and mode == "resume" and prior_base_sha and prior_base_sha != integration:
        print("ERROR: Cannot resume a review on a superseded implementation. Start a fresh review.", file=sys.stderr)
        return 2
    base_sha = integration or (prior_base_sha if (mode == "resume" and prior_base_sha) else "")
    if not base_sha:
        base_sha = run_git(repo_root, ["rev-parse", "--verify", f"{version}-impl"], timeout=10).stdout.strip()
    if not base_sha:
        base_sha = run_git(repo_root, ["rev-parse", "HEAD"], timeout=10).stdout.strip()

    wt_path = (repo_root.parent / f"{project_worktree_prefix(repo_root)}-{ticket_id}").resolve()
    branch_name = f"{version}-impl-{ticket_id}"
    prod_spec = _locate_prod_spec(repo_root, version)

    extra = ""
    if mode == "resume":
        extra = (
            "RESUME WITH UPDATED MODEL: This worktree preserves prior partial work. "
            "Inspect `git status`, `git diff`, and recent commits first; preserve valid edits inside Owns + Shared edits, "
            "complete remaining work and verification/shift-left gates, commit locally, and output your Completion Report."
        )

    launch_argv = [
        "launch",
        "--repo-root",
        str(repo_root),
        "--spec",
        str(tech_spec),
        "--version",
        version,
        "--ticket",
        ticket_id,
        "--mode",
        dispatch_mode,
        "--base-sha",
        base_sha,
        "--branch",
        branch_name,
        "--worktree",
        str(wt_path),
        "--attempt",
        str(attempt_num),
    ]
    if prod_spec and prod_spec.is_file():
        launch_argv.extend(["--product-spec", str(prod_spec)])
    if role_key:
        launch_argv.extend(["--role", role_key])
    if args.provider:
        launch_argv.extend(["--provider", args.provider])
    if args.model:
        launch_argv.extend(["--model", args.model])
    if args.thinking:
        launch_argv.extend(["--thinking", args.thinking])
    if extra:
        launch_argv.extend(["--extra-instructions", extra])
    if args.dry_run:
        launch_argv.append("--dry-run")

    if args.dry_run:
        return orch_dispatch.main(launch_argv)

    _ensure_watchdog(repo_root)

    # Fresh Start: if an old worktree/branch exists and isn't active, remove cleanly before dispatch.py launch
    if mode == "start":
        if wt_path.exists():
            run_git(repo_root, ["worktree", "remove", "--force", str(wt_path)], timeout=60)
            if wt_path.exists():
                shutil.rmtree(wt_path, ignore_errors=True)
            run_git(repo_root, ["worktree", "prune"], timeout=30)
        if run_git(repo_root, ["rev-parse", "--verify", f"refs/heads/{branch_name}"], timeout=10).returncode == 0:
            run_git(repo_root, ["branch", "-D", branch_name], timeout=15)

    return orch_dispatch.main(launch_argv)


def _stage_reset_id_set(stage_id: str, version: str) -> list[str]:
    """Return all stage/ticket IDs whose logs and active markers belong to `stage_id`."""
    ids = [stage_id]
    if stage_id == "PRODUCT-MANAGER":
        ids.append("PM-COLD-REVIEW")
    elif stage_id == "SOFTWARE-ARCHITECT":
        ids.append("ARCHITECT-COLD-REVIEW")
    elif stage_id == "REVIEW-DESIGN":
        ids.extend([f"DESIGN-REVIEW-{version}", f"REVIEW-DESIGN-{version}"])
    elif stage_id == "REVIEW-ART":
        ids.extend([f"ART-REVIEW-{version}", f"REVIEW-ART-{version}"])
    elif stage_id == "CODE-REVIEW":
        ids.append(f"CODE-REVIEW-{version}")
    elif stage_id == "STAGE1-GATES":
        ids.extend([f"QUALITY-GATES-{version}", f"STAGE1-GATES-{version}"])
    elif stage_id == "RELEASE-LOCK":
        ids.extend([f"RELEASE-LOCK-{version}", f"RELEASE-GATE-{version}"])
    return ids


def cmd_stage_reset(args: argparse.Namespace) -> int:
    """Reset one pipeline stage or ticket back to its pre-run state (stop if running, clear logs/markers/worktree)."""
    repo_root = find_repo_root(args.repo_root)
    version = args.version
    stage_id = args.stage.strip()
    orch_dir = orchestrator_runtime_dir(repo_root)
    wd_active = orch_dir / "active"
    ver_dir = orch_dir / version

    ids_to_clear = _stage_reset_id_set(stage_id, version)
    removed_files: list[str] = []
    removed_worktrees: list[str] = []

    # Persist a tombstone before retiring any evidence. Interrupted resets remain visible.
    reset_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(4)
    archive = ver_dir / "resets" / reset_id
    manifest = archive / "reset.json"
    sp = pipeline_state_path(repo_root, version)
    prior = _safe_read_json(sp) or {}
    stages_before = prior.get("stages", {}) if isinstance(prior, dict) else {}
    tombstone = {
        "reset_id": reset_id, "version": version, "stage": stage_id, "started_utc": utc_now_iso(),
        "status": "in_progress", "ids": ids_to_clear,
        "prior_stages": {sid: stages_before[sid] for sid in ids_to_clear if sid in stages_before},
        "last_attempts": {sid: record_attempt(ver_dir, sid) for sid in ids_to_clear},
        "runs": [{"log": path.name, **dispatch_header(path)} for sid in ids_to_clear for path in dispatch_logs(ver_dir, sid)],
    }
    atomic_write_json(manifest, tombstone)

    def retire(path: Path, relative: str) -> None:
        dest = archive / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        path.replace(dest)
        removed_files.append(relative)

    # 1. Stop any running processes for this stage (and nested cold review) — runner_pid FIRST!
    if sp.is_file():
        state = _safe_read_json(sp) or {}
        stages = state.get("stages") if isinstance(state, dict) else {}
        if isinstance(stages, dict):
            stage_was_active_phase = any(
                isinstance(stages.get(sid), dict) and stages[sid].get("status") == "running" for sid in ids_to_clear
            )
            if stage_was_active_phase:
                _terminate_runner_pid(state.get("runner_pid"))
            mutated_state = False
            for sid in ids_to_clear:
                st_obj = stages.get(sid)
                if isinstance(st_obj, dict):
                    mutated_state = True
                    if st_obj.get("status") == "running" and (st_obj.get("pgid") or st_obj.get("pid")):
                        _terminate_pgid(st_obj.get("pgid"), st_obj.get("pid"))
                    st_obj["status"] = "pending"
                    st_obj["pid"] = None
                    st_obj["pgid"] = None
                    st_obj["log_file"] = ""
                    st_obj["exit_code"] = None
                    for key in ("owner_action", "outstanding_ids", "error", "completed_utc"):
                        st_obj.pop(key, None)
                    if "handoff_note" in st_obj:
                        st_obj["handoff_note"] = ""
                    if "run_id" in st_obj:
                        st_obj["run_id"] = ""
            if mutated_state or stage_id in ("PRODUCT-MANAGER", "SOFTWARE-ARCHITECT", "ORCHESTRATOR", "RELEASE-LOCK"):
                any_progressed = any(
                    isinstance(v, dict) and v.get("status") not in ("pending", "skipped", "", None)
                    for v in stages.values()
                )
                if not any_progressed:
                    sp.unlink(missing_ok=True)
                    removed_files.append(sp.name)
                else:
                    if stage_id == "ORCHESTRATOR":
                        state.pop("owner_action", None)
                        state.pop("outstanding_ids", None)
                    if stage_id == "ORCHESTRATOR" or state.get("status") in ("failed", "stopped") or stage_was_active_phase:
                        state["status"] = "pending"
                        state["completed_utc"] = None
                        state["error"] = ""
                    state["updated_utc"] = utc_now_iso()
                    atomic_write_json(sp, state)

    # 2. Terminate and delete version-matching active/<id>.json and active/<id>.exit.json
    if wd_active.is_dir():
        for sid in ids_to_clear:
            mf = wd_active / f"{sid}.json"
            if mf.is_file():
                meta = _safe_read_json(mf)
                if not isinstance(meta, dict) or _meta_matches_version(meta, version):
                    if isinstance(meta, dict):
                        _terminate_pgid(meta.get("pgid"), meta.get("pid"))
                    if mf.exists():
                        retire(mf, f"active/{mf.name}")
            ef = wd_active / f"{sid}.exit.json"
            if ef.is_file():
                emeta = _safe_read_json(ef)
                if not isinstance(emeta, dict) or _meta_matches_version(emeta, version):
                    retire(ef, f"active/{ef.name}")

    # 3. Move evidence out of the live namespace, preserving sibling remediation runs.
    for sid in ids_to_clear:
        logs = dispatch_logs(ver_dir, sid) + [ver_dir / f"{sid}.log", ver_dir / f"stage-action-{sid}.log"]
        for path in logs:
            if path.is_file():
                retire(path, path.name)
        artifact = re.compile(rf"{re.escape(sid)}(?:-\d+(?:-\d{{6}})?(?:-[0-9a-f]+)?)?\..+")
        for folder in ("prompts", "briefs"):
            for path in (ver_dir / folder).glob("*"):
                if artifact.fullmatch(path.name) and path.is_file():
                    retire(path, f"{folder}/{path.name}")

    # 4. Remove isolated stage/ticket worktrees (never deletes main, <version>-spec, <version>-impl, or sibling versions)
    if stage_id in ("PRODUCT-MANAGER", "SOFTWARE-ARCHITECT"):
        other_stage = "SOFTWARE-ARCHITECT" if stage_id == "PRODUCT-MANAGER" else "PRODUCT-MANAGER"
        if _find_live_stage_pid(repo_root, version, other_stage) is None:
            spec_wt = (repo_root.parent / f"{project_worktree_prefix(repo_root)}-{version}-spec").resolve()
            if spec_wt.exists():
                _cleanup_spec_worktree(repo_root, spec_wt)
                removed_worktrees.append(str(spec_wt))
    elif stage_id not in ("ORCHESTRATOR", "RELEASE-LOCK"):
        branch_names = {f"{version}-impl-{sid}" for sid in ids_to_clear}
        if stage_id == "CODE-REVIEW":
            branch_names.add(f"{version}-impl-code-review")
        protected = {"main", "master", f"{version}-spec", f"{version}-impl"}
        wt_branch_by_path: dict[Path, str] = {}
        wt_list = run_git(repo_root, ["worktree", "list", "--porcelain"], timeout=15)
        if wt_list.returncode == 0:
            cur_wt: Path | None = None
            for line in wt_list.stdout.splitlines():
                if line.startswith("worktree "):
                    cur_wt = Path(line.split(" ", 1)[1].strip()).resolve()
                elif line.startswith("branch ") and cur_wt is not None:
                    br = line.split(" ", 1)[1].strip().removeprefix("refs/heads/")
                    wt_branch_by_path[cur_wt] = br
        wt_candidates: list[Path] = []
        for sid in ids_to_clear:
            cand = (repo_root.parent / f"{project_worktree_prefix(repo_root)}-{sid}").resolve()
            if cand == repo_root.resolve() or cand in wt_candidates:
                continue
            cand_br = wt_branch_by_path.get(cand, "")
            if cand_br and not _meta_matches_version({"branch": cand_br}, version):
                continue
            wt_candidates.append(cand)
        for wp, wbr in wt_branch_by_path.items():
            if wbr in branch_names and wp != repo_root.resolve() and wp not in wt_candidates:
                wt_candidates.append(wp)
        for wt_path in wt_candidates:
            if wt_path.exists() and wt_path != repo_root.resolve():
                run_git(repo_root, ["worktree", "remove", "--force", str(wt_path)], timeout=60)
                if wt_path.exists():
                    shutil.rmtree(wt_path, ignore_errors=True)
                removed_worktrees.append(str(wt_path))
        run_git(repo_root, ["worktree", "prune"], timeout=30)
        for bname in sorted(branch_names):
            if bname not in protected:
                run_git(repo_root, ["branch", "-D", bname], timeout=15)

    tombstone.update(status="reset", completed_utc=utc_now_iso(), removed_files=removed_files, removed_worktrees=removed_worktrees)
    atomic_write_json(manifest, tombstone)
    print(
        json.dumps(
            {
                "reset": True,
                "reset_manifest": str(manifest),
                "version": version,
                "stage": stage_id,
                "removed_files": removed_files,
                "removed_worktrees": removed_worktrees,
            }
        )
    )
    return 0


def _discover_merged_tickets(repo_root: Path, impl_branch: str) -> set[str]:
    """Infer already-merged ARCH-N tickets on impl_branch from git merge commits."""
    merged: set[str] = set()
    if not valid_git_ref(impl_branch):
        return merged
    res = run_git(repo_root, ["log", "--merges", "--first-parent", "-n", "200", "--format=%s", impl_branch], timeout=15)
    if res.returncode == 0:
        for line in res.stdout.splitlines():
            for tid in re.findall(r"\bARCH-\d+\b", line):
                merged.add(tid)
    return merged


DEFAULT_WAVE_MAX_ESCALATIONS = 3
MAX_WAVE_ESCALATIONS_LIMIT = 10
WAVE_ESCALATION_RESULT_PREFIX = "ORCHESTRATOR_ESCALATION_RESULT:"
VALID_WAVE_ESCALATION_ACTIONS = frozenset({"merged", "retry_ticket", "resume_loop", "skip_ticket", "halt"})


def _resolve_wave_max_escalations(explicit: int | None = None) -> int:
    raw = explicit
    if raw is None:
        env_val = (os.environ.get("WORKFLOW_ORCHESTRATOR_MAX_ESCALATIONS") or "").strip()
        if env_val:
            try:
                raw = int(env_val)
            except ValueError:
                raw = DEFAULT_WAVE_MAX_ESCALATIONS
        else:
            raw = DEFAULT_WAVE_MAX_ESCALATIONS
    return max(0, min(int(raw), MAX_WAVE_ESCALATIONS_LIMIT))


def _tail_text(text: str, max_chars: int = 4000) -> str:
    cleaned = (text or "").strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return "...(truncated)...\n" + cleaned[-max_chars:]


def _extract_escalation_text(log_path: Path) -> str:
    """Extract readable assistant output from a dispatch log (unpacking native agy/codex JSONL when present)."""
    import agent_runtime

    raw_body = _extract_agent_output_body(log_path)
    if not raw_body:
        return ""
    extracted, saw_jsonl = agent_runtime.extract_assistant_text_from_jsonl(raw_body)
    if saw_jsonl and extracted:
        return extracted
    return raw_body


def _read_log_tail_safe(log_file_str: str, max_chars: int = 4000) -> str:
    if not log_file_str:
        return ""
    p = Path(log_file_str)
    if not p.is_file():
        return ""
    try:
        body = _extract_escalation_text(p)
        if not body:
            body = p.read_text(encoding="utf-8", errors="replace")
        return _tail_text(body, max_chars=max_chars)
    except OSError:
        return ""


def _build_wave_escalation_prompt(
    *,
    repo_root: Path,
    version: str,
    spec_path: Path,
    impl_branch: str,
    reason: str,
    detail: str,
    escalation_index: int,
    max_escalations: int,
    merged_ids: set[str],
    remaining_ids: list[str],
    ticket_id: str = "",
    ticket_branch: str = "",
    worktree: Path | None = None,
    diagnostic_output: str = "",
    log_tail: str = "",
) -> str:
    """Build a focused executive-authority prompt for one bounded Orchestrator LLM escalation turn."""
    instructions = _load_profile_instructions(repo_root, "orchestrator")
    lines = [
        f"BOUNDED ORCHESTRATOR EXECUTIVE ESCALATION ({escalation_index}/{max_escalations})",
        f"- Trigger Reason: {reason}",
        f"- Summary: {detail}",
        f"- Repository Root: `{repo_root}`",
        f"- Version: `{version}`",
        f"- Integration Branch: `{impl_branch}`",
        f"- Technical Spec: `{spec_path}`",
        f"- Merged Tickets ({len(merged_ids)}): {', '.join(sorted(merged_ids)) or 'none'}",
        f"- Remaining Tickets ({len(remaining_ids)}): {', '.join(remaining_ids) or 'none'}",
    ]
    if ticket_id:
        lines.append(f"- Failing / Blocked Ticket: `{ticket_id}`")
    if ticket_branch:
        lines.append(f"- Ticket Branch: `{ticket_branch}`")
    if worktree is not None:
        lines.append(f"- Ticket Worktree: `{worktree}` (exists={worktree.is_dir()})")

    if diagnostic_output:
        lines.extend(["", "DIAGNOSTIC / AUDIT / MERGE OUTPUT:", "```", _tail_text(diagnostic_output, 4000), "```"])
    if log_tail:
        lines.extend(["", "LATEST TICKET LOG TAIL:", "```", _tail_text(log_tail, 3500), "```"])

    lines.extend(
        [
            "",
            "EXECUTIVE MANDATE:",
            "The deterministic Python wave controller encountered a tricky blocker that would otherwise force it to exit.",
            "You have full executive decision-making authority for this SINGLE bounded turn to inspect the repository, branches, worktrees, specs, and logs and resolve the blocker:",
            "1. For merge conflicts or integration issues: inspect both branches, resolve conflicts cleanly while preserving all valid work, run relevant verification/tests, commit cleanly onto the integration branch (or fix the ticket branch so a clean merge succeeds), and ensure `repo_root` has a clean working tree with no leftover `MERGE_HEAD`.",
            "2. For repeated ticket failures / audit rejections: diagnose the root cause (code bug, ownership/boundary issue, bad test, worktree state, or spec mismatch). Either resolve and integrate the ticket directly (`merged`), or fix the environmental/spec blocker and return concrete instructions for a fresh retry (`retry_ticket`).",
            "3. For launch failures, missing branches, stale locks, or stalled DAG frontiers: repair git/worktree/active-lock/spec state directly and instruct the wave controller to continue (`resume_loop`).",
            "4. If a ticket is already satisfied, duplicated, or obsolete, you may make the executive call to mark it resolved (`skip_ticket`) with a clear justification.",
            "5. If the blocker genuinely requires human intervention (e.g., missing secrets, contradictory product requirements, hardware outage), stop cleanly (`halt`) with an exact actionable diagnosis.",
            "6. NEVER enter a polling loop or run `dispatch.py wait` — resolve the issue and return control immediately to the Python wave controller.",
            "",
            "REQUIRED FINAL OUTPUT LINE:",
            "Emit this exact single-line JSON directive as the final non-empty line of your response:",
            f'{WAVE_ESCALATION_RESULT_PREFIX} {{"action":"merged|retry_ticket|resume_loop|skip_ticket|halt","ticket_id":"{ticket_id}","summary":"Concise summary of root cause and executive action taken","extra_instructions":"Optional concrete guidance for retry_ticket","resolved_tickets":[]}}',
        ]
    )
    body = "\n".join(lines)
    if instructions:
        return f"## Role Profile Instructions (orchestrator)\n\n{instructions}\n\n---\n\n{body}"
    return body


def _parse_wave_escalation_result(rc: int, log_path: Path) -> dict[str, Any]:
    """Parse structured ORCHESTRATOR_ESCALATION_RESULT JSON from a bounded escalation turn log."""
    if rc != 0:
        return {
            "ok": False,
            "action": "halt",
            "ticket_id": "",
            "summary": f"Bounded LLM escalation exited with code {rc}.",
            "extra_instructions": "",
            "resolved_tickets": [],
        }
    body = _extract_escalation_text(log_path)
    lines = [ln.strip() for ln in (body or "").splitlines() if ln.strip()]
    prefix_low = WAVE_ESCALATION_RESULT_PREFIX.lower()
    for raw_ln in reversed(lines[-40:]):
        cleaned = raw_ln.strip("`*-• \t")
        idx = cleaned.lower().find(prefix_low)
        if idx == -1:
            continue
        json_part = cleaned[idx + len(WAVE_ESCALATION_RESULT_PREFIX):].strip().strip("`")
        try:
            obj = json.loads(json_part)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        action = str(obj.get("action") or "").strip().lower()
        if action not in VALID_WAVE_ESCALATION_ACTIONS:
            continue
        tid = str(obj.get("ticket_id") or "").strip()
        summary = str(obj.get("summary") or "").strip() or f"Executive escalation selected action={action}."
        extra = str(obj.get("extra_instructions") or "").strip()
        raw_resolved = obj.get("resolved_tickets")
        resolved: list[str] = []
        if isinstance(raw_resolved, list):
            resolved = [str(x).strip() for x in raw_resolved if isinstance(x, str) and str(x).strip()]
        return {
            "ok": True,
            "action": action,
            "ticket_id": tid,
            "summary": summary,
            "extra_instructions": extra,
            "resolved_tickets": resolved,
        }
    return {
        "ok": False,
        "action": "halt",
        "ticket_id": "",
        "summary": "Bounded LLM escalation finished without a valid ORCHESTRATOR_ESCALATION_RESULT directive.",
        "extra_instructions": "",
        "resolved_tickets": [],
    }


def _repo_has_clean_integration_state(repo_root: Path) -> tuple[bool, str]:
    """Verify repo_root has no dangling merge/rebase state and no uncommitted tracked changes."""
    mh = run_git(repo_root, ["rev-parse", "-q", "--verify", "MERGE_HEAD"], timeout=10)
    if mh.returncode == 0 and mh.stdout.strip():
        return False, "Repository still has an unresolved MERGE_HEAD."
    st = run_git(repo_root, ["status", "--porcelain", "--untracked-files=no"], timeout=10)
    if st.returncode != 0:
        return False, f"git status failed: {st.stderr.strip()}"
    if st.stdout.strip():
        return False, f"Integration working tree has uncommitted tracked changes: {st.stdout.strip()[:240]}"
    return True, ""


def _verify_ticket_integrated(
    repo_root: Path,
    impl_branch: str,
    ticket_id: str,
    ticket_branch: str,
    *,
    impl_head_before: str = "",
) -> bool:
    """Mechanically verify that ticket_id was integrated into impl_branch."""
    if not valid_git_ref(impl_branch):
        return False
    if ticket_id in _discover_merged_tickets(repo_root, impl_branch):
        return True
    if ticket_branch and valid_git_ref(ticket_branch):
        chk_ref = run_git(repo_root, ["rev-parse", "-q", "--verify", f"refs/heads/{ticket_branch}"], timeout=10)
        if chk_ref.returncode == 0 and chk_ref.stdout.strip():
            anc = run_git(repo_root, ["merge-base", "--is-ancestor", ticket_branch, impl_branch], timeout=10)
            if anc.returncode == 0:
                return True
    cur_head = run_git(repo_root, ["rev-parse", "--verify", impl_branch], timeout=10).stdout.strip()
    if cur_head and impl_head_before and cur_head != impl_head_before:
        rng = f"{impl_head_before}..{cur_head}"
        log_res = run_git(repo_root, ["log", "--format=%s", rng], timeout=15)
        if log_res.returncode == 0 and re.search(rf"\b{re.escape(ticket_id)}\b", log_res.stdout):
            return True
    return False


def _invoke_wave_escalation(
    *,
    repo_root: Path,
    version: str,
    spec_path: Path,
    impl_branch: str,
    effective_roles: dict[str, dict[str, Any]],
    reason: str,
    detail: str,
    escalation_index: int,
    max_escalations: int,
    merged_ids: set[str],
    remaining_ids: list[str],
    ticket_id: str = "",
    ticket_branch: str = "",
    worktree: Path | None = None,
    diagnostic_output: str = "",
    log_tail: str = "",
    state_cb: Any = None,
) -> dict[str, Any]:
    """Summon one bounded executive LLM turn under the orchestrator role to resolve a wave blocker."""
    default_route = ROLE_ROUTES["orchestrator"]
    orch_cfg = effective_roles.get("orchestrator") or {}
    provider = str(orch_cfg.get("provider") or default_route.pi_provider or "antigravity").strip()
    model = str(orch_cfg.get("model") or default_route.pi_model or "gemini-4-neon").strip()
    thinking = str(orch_cfg.get("thinking") or default_route.pi_thinking or "high").strip()

    base_sha = run_git(repo_root, ["rev-parse", "--verify", impl_branch], timeout=15).stdout.strip()
    if not base_sha:
        base_sha = run_git(repo_root, ["rev-parse", "HEAD"], timeout=15).stdout.strip()

    prompt = _build_wave_escalation_prompt(
        repo_root=repo_root,
        version=version,
        spec_path=spec_path,
        impl_branch=impl_branch,
        reason=reason,
        detail=detail,
        escalation_index=escalation_index,
        max_escalations=max_escalations,
        merged_ids=merged_ids,
        remaining_ids=remaining_ids,
        ticket_id=ticket_id,
        ticket_branch=ticket_branch,
        worktree=worktree,
        diagnostic_output=diagnostic_output,
        log_tail=log_tail,
    )
    rc, log_path = _run_stage_agent(
        repo_root=repo_root,
        version=version,
        stage_id="ORCHESTRATOR",
        role_key="orchestrator",
        cwd=repo_root,
        branch=impl_branch,
        base_sha=base_sha,
        provider=provider,
        model=model,
        thinking=thinking,
        prompt_text=prompt,
        allow_subagent=False,
        state_cb=state_cb,
        is_escalation=True,
    )
    parsed = _parse_wave_escalation_result(rc, log_path)
    parsed["exit_code"] = rc
    parsed["log_path"] = str(log_path)
    return parsed


def run_deterministic_wave_controller(
    repo_root: Path,
    version: str,
    spec_path: Path,
    prod_spec_path: Path | None,
    impl_branch: str,
    effective_roles: dict[str, dict[str, Any]],
    *,
    max_retries: int = 2,
    max_escalations: int | None = None,
    state_cb: Any = None,
    dry_run: bool = False,
) -> tuple[int, str]:
    """Zero-token deterministic Python DAG wave controller with bounded executive LLM escalation.

    Handles DAG planning, conflict-free wave dispatch, waiting, deterministic audit.py checks,
    and clean `--no-ff` merges in pure Python. Whenever a tricky situation or exit condition
    occurs (merge conflict, max retries exceeded, launch failure, stalled DAG frontier, missing
    branch, or unexpected wave error), summons a bounded executive Orchestrator LLM turn to
    diagnose and resolve the blocker before resuming the deterministic loop.
    """
    if not valid_git_ref(impl_branch):
        return 1, f"Invalid implementation branch ref: {impl_branch!r}"
    if not spec_path.is_file():
        return 1, f"Technical spec not found: {spec_path}"
    tickets = parse_technical_spec_tickets(spec_path)
    if not tickets:
        return 1, f"No ARCH-NNN tickets parsed from {spec_path}"
    ticket_map = {t.ticket_id: t for t in tickets}
    all_ids = set(ticket_map)
    merged_ids = _discover_merged_tickets(repo_root, impl_branch) & all_ids
    attempts: dict[str, int] = {tid: 0 for tid in all_ids}
    launched_base_shas: dict[str, str] = {}
    retry_instructions: dict[str, str] = {}
    last_failure_context: dict[str, str] = {}
    skipped_tickets: dict[str, str] = {}
    escalation_budget = _resolve_wave_max_escalations(max_escalations)
    escalation_count = 0
    escalation_notes: list[str] = []

    if dry_run:
        plan = orch_dispatch.compute_dag_plan(
            tickets,
            merged_ids=merged_ids,
            active_ids=set(),
            active_boundaries={},
            active_hw_busy=False,
        )
        wave_ids = [r["ticket_id"] for r in plan.get("next_wave") or []]
        return 0, f"Dry-run wave plan: {len(merged_ids)}/{len(all_ids)} merged, next wave={wave_ids}"

    _ensure_watchdog(repo_root)
    wd_dir = orchestrator_runtime_dir(repo_root)
    active_dir = wd_dir / "active"
    spec_rel = spec_path.relative_to(repo_root).as_posix() if spec_path.is_relative_to(repo_root) else spec_path.as_posix()
    prod_rel = (
        prod_spec_path.relative_to(repo_root).as_posix()
        if prod_spec_path and prod_spec_path.is_file() and prod_spec_path.is_relative_to(repo_root)
        else ""
    )

    def _escalate(
        reason: str,
        detail: str,
        *,
        ticket_id: str = "",
        ticket_branch: str = "",
        worktree: Path | None = None,
        diagnostic_output: str = "",
        log_file_str: str = "",
    ) -> tuple[bool, str]:
        nonlocal escalation_count, tickets, ticket_map, all_ids, merged_ids
        if escalation_count >= escalation_budget:
            suffix = (
                f" (bounded LLM escalation budget exhausted: {escalation_count}/{escalation_budget})"
                if escalation_budget > 0
                else ""
            )
            return False, f"{detail}{suffix}"

        escalation_count += 1
        impl_head_before = run_git(repo_root, ["rev-parse", "--verify", impl_branch], timeout=10).stdout.strip()
        remaining = sorted(all_ids - merged_ids)
        decision = _invoke_wave_escalation(
            repo_root=repo_root,
            version=version,
            spec_path=spec_path,
            impl_branch=impl_branch,
            effective_roles=effective_roles,
            reason=reason,
            detail=detail,
            escalation_index=escalation_count,
            max_escalations=escalation_budget,
            merged_ids=merged_ids,
            remaining_ids=remaining,
            ticket_id=ticket_id,
            ticket_branch=ticket_branch,
            worktree=worktree,
            diagnostic_output=diagnostic_output,
            log_tail=_read_log_tail_safe(log_file_str),
            state_cb=state_cb,
        )
        action = str(decision.get("action") or "halt")
        summary = str(decision.get("summary") or detail)
        escalation_notes.append(f"#{escalation_count}[{reason}->{action}]: {summary}")

        # Always refresh mechanically discovered merges from git after executive action
        merged_ids |= (_discover_merged_tickets(repo_root, impl_branch) & all_ids)

        if not decision.get("ok") or action == "halt":
            return False, f"Escalation #{escalation_count} ({reason}) halted: {summary}"

        if action == "merged":
            clean_ok, clean_err = _repo_has_clean_integration_state(repo_root)
            if not clean_ok:
                return False, f"Escalation #{escalation_count} ({reason}) reported 'merged' but {clean_err}"
            targets = [t for t in (decision.get("resolved_tickets") or []) if t in all_ids]
            if not targets:
                cand_tid = str(decision.get("ticket_id") or ticket_id).strip()
                if cand_tid and cand_tid in all_ids:
                    targets = [cand_tid]
            verified: list[str] = []
            for tid in targets:
                t_br = f"{version}-impl-{tid}"
                if _verify_ticket_integrated(
                    repo_root, impl_branch, tid, t_br, impl_head_before=impl_head_before
                ):
                    merged_ids.add(tid)
                    verified.append(tid)
                    (active_dir / f"{tid}.exit.json").unlink(missing_ok=True)
                    retry_instructions.pop(tid, None)
                    last_failure_context.pop(tid, None)
                    continue
                # If the executive LLM resolved conflicts on the ticket branch without merging yet,
                # attempt the deterministic merge automatically now.
                t_wt = (repo_root.parent / f"{project_worktree_prefix(repo_root)}-{tid}").resolve()
                m_args = argparse.Namespace(
                    repo_root=repo_root,
                    integration_branch=impl_branch,
                    ticket_branch=t_br,
                    worktree=t_wt if t_wt.is_dir() else None,
                    ticket=tid,
                    message=f"Merge {tid} ({t_br}) into {impl_branch}",
                    no_prune=False,
                )
                m_buf = io.StringIO()
                with contextlib.redirect_stdout(m_buf):
                    mrc = orch_audit.cmd_merge(m_args)
                if mrc == 0:
                    merged_ids.add(tid)
                    verified.append(tid)
                    (active_dir / f"{tid}.exit.json").unlink(missing_ok=True)
                    retry_instructions.pop(tid, None)
                    last_failure_context.pop(tid, None)
            if verified or merged_ids == all_ids:
                return True, summary
            return (
                False,
                f"Escalation #{escalation_count} ({reason}) reported 'merged' for {targets or [ticket_id]}, "
                f"but git verification did not confirm integration into {impl_branch}: {summary}",
            )

        if action == "retry_ticket":
            tid = str(decision.get("ticket_id") or ticket_id).strip()
            if tid and tid in all_ids:
                attempts[tid] = min(attempts.get(tid, 0), max_retries)
                guidance = str(decision.get("extra_instructions") or summary).strip()
                if guidance:
                    retry_instructions[tid] = f"EXECUTIVE ORCHESTRATOR ESCALATION GUIDANCE:\n{guidance}"
                (active_dir / f"{tid}.exit.json").unlink(missing_ok=True)
                return True, summary
            return False, f"Escalation #{escalation_count} ({reason}) requested retry_ticket without a valid ticket ID: {summary}"

        if action == "skip_ticket":
            targets = [t for t in (decision.get("resolved_tickets") or []) if t in all_ids]
            if not targets:
                cand_tid = str(decision.get("ticket_id") or ticket_id).strip()
                if cand_tid and cand_tid in all_ids:
                    targets = [cand_tid]
            if not targets:
                return False, f"Escalation #{escalation_count} ({reason}) requested skip_ticket without a valid ticket ID: {summary}"
            for tid in targets:
                merged_ids.add(tid)
                skipped_tickets[tid] = summary
                (active_dir / f"{tid}.exit.json").unlink(missing_ok=True)
                retry_instructions.pop(tid, None)
                last_failure_context.pop(tid, None)
            return True, summary

        if action == "resume_loop":
            if spec_path.is_file():
                refreshed = parse_technical_spec_tickets(spec_path)
                if refreshed:
                    tickets = refreshed
                    ticket_map = {t.ticket_id: t for t in tickets}
                    all_ids = set(ticket_map)
                    for tid in all_ids:
                        attempts.setdefault(tid, 0)
                    merged_ids = (merged_ids | _discover_merged_tickets(repo_root, impl_branch)) & all_ids
            cand_tid = str(decision.get("ticket_id") or ticket_id).strip()
            if cand_tid and cand_tid in all_ids:
                if attempts.get(cand_tid, 0) > max_retries:
                    attempts[cand_tid] = max_retries
                extra = str(decision.get("extra_instructions") or "").strip()
                if extra:
                    retry_instructions[cand_tid] = f"EXECUTIVE ORCHESTRATOR ESCALATION GUIDANCE:\n{extra}"
                (active_dir / f"{cand_tid}.exit.json").unlink(missing_ok=True)
            return True, summary

        return False, f"Escalation #{escalation_count} ({reason}) returned unsupported action {action!r}: {summary}"

    while merged_ids != all_ids:
        try:
            active_metas = orch_dispatch._load_active_metas(repo_root)
            active_ids = {str(m["ticket_id"]) for m in active_metas if str(m.get("ticket_id")) in all_ids}
            active_bounds = {
                str(m["ticket_id"]): list(m.get("owns", [])) + list(m.get("shared_edits", []))
                for m in active_metas
            }
            active_hw_busy = any(
                m.get("hardware_flag") == "GRANTED" or m.get("win_worker_scope") == "ue" for m in active_metas
            )
            plan = orch_dispatch.compute_dag_plan(
                tickets,
                merged_ids=merged_ids,
                active_ids=active_ids,
                active_boundaries=active_bounds,
                active_hw_busy=active_hw_busy,
            )
            wave_items = list(plan.get("next_wave") or [])
            base_sha = run_git(repo_root, ["rev-parse", "--verify", impl_branch], timeout=15).stdout.strip()
            if not base_sha:
                ok, emsg = _escalate(
                    "base_sha_error",
                    f"Unable to resolve base SHA for implementation branch {impl_branch!r}.",
                )
                if ok:
                    continue
                return 1, emsg

            launched_any = False
            reenter_loop = False
            wait_tickets: set[str] = set(active_ids)
            for item in wave_items:
                tid = str(item["ticket_id"])
                attempts[tid] = attempts.get(tid, 0) + 1
                if attempts[tid] > (max_retries + 1):
                    wt_path = (repo_root.parent / f"{project_worktree_prefix(repo_root)}-{tid}").resolve()
                    ok, emsg = _escalate(
                        "max_retries_exceeded",
                        f"Ticket {tid} exceeded max retries ({max_retries}).",
                        ticket_id=tid,
                        ticket_branch=f"{version}-impl-{tid}",
                        worktree=wt_path,
                        diagnostic_output=last_failure_context.get(tid, ""),
                    )
                    if ok:
                        reenter_loop = True
                        break
                    return 1, emsg

                hw_flag = str(item.get("recommended_hardware_flag") or "DEFERRED")
                launch_argv = [
                    "launch",
                    "--repo-root", str(repo_root),
                    "--spec", spec_rel,
                    "--version", version,
                    "--ticket", tid,
                    "--base-sha", base_sha,
                    "--branch", f"{version}-impl-{tid}",
                    "--attempt", str(attempts[tid]),
                    "--hardware", hw_flag,
                ]
                if prod_rel:
                    launch_argv.extend(["--product-spec", prod_rel])
                extra_instr = retry_instructions.pop(tid, "") or last_failure_context.get(tid, "")
                if extra_instr:
                    launch_argv.extend(["--extra-instructions", extra_instr])
                l_buf = io.StringIO()
                try:
                    with contextlib.redirect_stdout(l_buf):
                        lrc = orch_dispatch.main(launch_argv)
                except Exception as exc:
                    wt_path = (repo_root.parent / f"{project_worktree_prefix(repo_root)}-{tid}").resolve()
                    ok, emsg = _escalate(
                        "launch_failure",
                        f"Failed to launch {tid}: {exc}",
                        ticket_id=tid,
                        ticket_branch=f"{version}-impl-{tid}",
                        worktree=wt_path,
                        diagnostic_output=f"{exc}\n{l_buf.getvalue().strip()}",
                    )
                    if ok:
                        reenter_loop = True
                        break
                    return 1, emsg
                if lrc != 0:
                    wt_path = (repo_root.parent / f"{project_worktree_prefix(repo_root)}-{tid}").resolve()
                    l_out = l_buf.getvalue().strip()
                    ok, emsg = _escalate(
                        "launch_failure",
                        f"Failed to launch {tid}: {l_out[:300]}",
                        ticket_id=tid,
                        ticket_branch=f"{version}-impl-{tid}",
                        worktree=wt_path,
                        diagnostic_output=l_out,
                    )
                    if ok:
                        reenter_loop = True
                        break
                    return 1, emsg
                launched_base_shas[tid] = base_sha
                wait_tickets.add(tid)
                launched_any = True

            if reenter_loop:
                continue

            if not active_ids and not launched_any:
                remaining = sorted(all_ids - merged_ids)
                ok, emsg = _escalate(
                    "stalled_frontier",
                    f"Wave controller stalled with unmerged tickets and no ready frontier: {remaining}",
                    diagnostic_output=json.dumps(plan, indent=2),
                )
                if ok:
                    continue
                return 1, emsg

            # Deterministic zero-token wait for first active ticket to finish
            if wait_tickets:
                w_buf = io.StringIO()
                with contextlib.redirect_stdout(w_buf):
                    orch_dispatch.main(
                        [
                            "wait",
                            "--repo-root", str(repo_root),
                            "--tickets", ",".join(sorted(wait_tickets)),
                            "--any",
                            "--timeout", "7200",
                        ]
                    )

            # Process newly completed exit markers
            for ef in sorted(active_dir.glob("ARCH-*.exit.json")) if active_dir.is_dir() else []:
                tid = ef.name.removesuffix(".exit.json")
                if tid not in all_ids or tid in merged_ids:
                    continue
                em = _safe_read_json(ef) or {}
                rc = em.get("exit_code")
                wt_path = (repo_root.parent / f"{project_worktree_prefix(repo_root)}-{tid}").resolve()
                br_name = f"{version}-impl-{tid}"
                log_file_str = str(em.get("log_file") or "")
                ticket_base = launched_base_shas.get(tid, "")
                if not ticket_base and log_file_str and Path(log_file_str).is_file():
                    ticket_base = dispatch_header(Path(log_file_str)).get("Base SHA", "")
                if not ticket_base:
                    ticket_base = base_sha

                if rc == 0 and wt_path.is_dir():
                    audit_argv = [
                        "audit",
                        "--repo-root", str(repo_root),
                        "--spec", spec_rel,
                        "--ticket", tid,
                        "--worktree", str(wt_path),
                        "--base-sha", ticket_base,
                        "--run-gates",
                    ]
                    if os.environ.get("WORKFLOW_STRICT_SCHEMA", "1").strip().lower() not in ("0", "false", "no", "off"):
                        audit_argv.append("--strict-schema")
                    if log_file_str:
                        audit_argv.extend(["--log-file", log_file_str])
                    a_buf = io.StringIO()
                    with contextlib.redirect_stdout(a_buf):
                        arc = orch_audit.main(audit_argv)
                    if arc == 0:
                        merge_args = argparse.Namespace(
                            repo_root=repo_root,
                            integration_branch=impl_branch,
                            ticket_branch=br_name,
                            worktree=wt_path,
                            ticket=tid,
                            message=f"Merge {tid} ({br_name}) into {impl_branch}",
                            no_prune=False,
                        )
                        m_buf = io.StringIO()
                        with contextlib.redirect_stdout(m_buf):
                            mrc = orch_audit.cmd_merge(merge_args)
                        if mrc == 0:
                            merged_ids.add(tid)
                            last_failure_context.pop(tid, None)
                            ef.unlink(missing_ok=True)
                            continue
                        ok, emsg = _escalate(
                            "merge_conflict",
                            f"Merge conflict integrating {tid} ({br_name}) into {impl_branch}.",
                            ticket_id=tid,
                            ticket_branch=br_name,
                            worktree=wt_path,
                            diagnostic_output=m_buf.getvalue().strip(),
                            log_file_str=log_file_str,
                        )
                        if ok:
                            base_sha = run_git(repo_root, ["rev-parse", "--verify", impl_branch], timeout=15).stdout.strip() or base_sha
                            if merged_ids == all_ids:
                                break
                            continue
                        return 1, emsg
                    last_failure_context[tid] = (
                        f"Previous attempt for {tid} exited 0 but FAILED deterministic audit.py checks (rc={arc}):\n"
                        f"{_tail_text(a_buf.getvalue(), 2000)}"
                    )
                else:
                    last_failure_context[tid] = (
                        f"Previous attempt for {tid} failed (exit_code={rc}, worktree_exists={wt_path.is_dir()}).\n"
                        f"{_read_log_tail_safe(log_file_str, 1500)}"
                    )

                # Failure or audit rejection: checkpoint valid WIP and allow next loop iteration to retry
                if wt_path.is_dir():
                    t_spec = ticket_map[tid]
                    orch_dispatch.checkpoint_wip_worktree(
                        wt_path,
                        tid,
                        owns=t_spec.owns,
                        shared_edits=t_spec.shared_edits,
                    )
                ef.unlink(missing_ok=True)
        except Exception as exc:
            ok, emsg = _escalate(
                "wave_error",
                f"Unexpected wave controller error: {exc}",
                diagnostic_output=repr(exc),
            )
            if ok:
                continue
            return 1, emsg

    extra_summary = ""
    if escalation_count:
        extra_summary += f" ({escalation_count} bounded executive LLM escalation{'s' if escalation_count != 1 else ''})"
    if skipped_tickets:
        extra_summary += f" [executive skipped: {', '.join(sorted(skipped_tickets))}]"
    return (
        0,
        f"Deterministic wave controller merged all {len(merged_ids)}/{len(all_ids)} tickets cleanly into {impl_branch}{extra_summary}.",
    )


def cmd_run_waves(args: argparse.Namespace) -> int:
    repo_root = find_repo_root(args.repo_root)
    version = args.version.strip()
    spec_path = args.spec if args.spec and args.spec.is_absolute() else (repo_root / (args.spec or f"docs/specs/{version}-technical-spec.md"))
    prod_path = repo_root / f"docs/specs/{version}.md"
    impl_branch = args.branch or f"{version}-impl"
    if not valid_git_ref(impl_branch):
        print(json.dumps({"ok": False, "version": version, "branch": impl_branch, "summary": f"Invalid git ref: {impl_branch!r}"}))
        return 2
    spec_text = _read_spec_text_from_ref(repo_root, f"{version}-spec", version)
    ui_ov = load_run_overrides(repo_root, version)
    effective_roles, _ = compute_effective_overrides(spec_text, ui_ov)
    rc, msg = run_deterministic_wave_controller(
        repo_root=repo_root,
        version=version,
        spec_path=spec_path,
        prod_spec_path=prod_path if prod_path.is_file() else None,
        impl_branch=impl_branch,
        effective_roles=effective_roles,
        max_retries=int(args.max_retries),
        max_escalations=getattr(args, "max_escalations", None),
        dry_run=bool(args.dry_run),
    )
    print(json.dumps({"ok": rc == 0, "version": version, "branch": impl_branch, "summary": msg}))
    return rc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Autonomous PR -> Software Architect -> Orchestrator Pipeline CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    pr = sub.add_parser("run", help="Run Software Architect -> Orchestrator pipeline for a vX.Y.Z-spec PR")
    pr.add_argument("--repo-root", type=Path, default=None)
    pr.add_argument("--version", required=True, help="Version label (e.g. v0.2.0)")
    pr.add_argument("--branch", default=None, help="Spec branch name (defaults to <version>-spec)")
    pr.add_argument("--pr", type=int, default=None, help="GitHub pull request number")
    pr.add_argument("--head-sha", default="", help="Detected PR head commit SHA")
    pr.add_argument("--overrides-json", type=Path, default=None, help="Optional JSON file with UI model overrides")
    pr.add_argument("--skip-pm", action="store_true", help="Skip Product Manager stage and start at Software Architect")
    pr.add_argument("--resume-pm", action="store_true", help="Preserve existing spec worktree and resume Product Manager stage")
    pr.add_argument("--skip-architect", action="store_true", help="Jump directly to Orchestrator handoff")
    pr.add_argument("--resume-architect", action="store_true", help="Preserve existing spec worktree and resume Software Architect")
    pr.add_argument("--resume-orchestrator", action="store_true", help="Resume Orchestrator from existing vX.Y.Z-impl progress")
    pr.add_argument("--wave-controller", action="store_true", help="Execute ticket waves via deterministic zero-token Python wave controller with bounded executive LLM escalation")
    pr.add_argument("--max-escalations", type=int, default=None, help="Max bounded executive LLM escalations for the wave controller (default: 3 or WORKFLOW_ORCHESTRATOR_MAX_ESCALATIONS)")
    pr.add_argument("--dry-run", action="store_true")

    prw = sub.add_parser("run-waves", help="Run deterministic zero-token Python DAG wave controller for ARCH-NNN tickets")
    prw.add_argument("--repo-root", type=Path, default=None)
    prw.add_argument("--version", required=True)
    prw.add_argument("--spec", type=Path, default=None)
    prw.add_argument("--branch", default=None)
    prw.add_argument("--max-retries", type=int, default=2)
    prw.add_argument("--max-escalations", type=int, default=None)
    prw.add_argument("--dry-run", action="store_true")

    ps = sub.add_parser("status", help="Inspect pipeline-state.json for a version")
    ps.add_argument("--repo-root", type=Path, default=None)
    ps.add_argument("--version", required=True)

    pt = sub.add_parser("stop", help="Stop an active pipeline run for a version")
    pt.add_argument("--repo-root", type=Path, default=None)
    pt.add_argument("--version", required=True)

    pst = sub.add_parser("stage-stop", help="Stop one active stage while preserving its worktree for Resume")
    pst.add_argument("--repo-root", type=Path, default=None)
    pst.add_argument("--version", required=True)
    pst.add_argument("--stage", required=True)

    psr = sub.add_parser("stage-reset", help="Reset one stage or ticket back to its pre-run state")
    psr.add_argument("--repo-root", type=Path, default=None)
    psr.add_argument("--version", required=True)
    psr.add_argument("--stage", required=True)

    pss = sub.add_parser("stage-start", help="Start or resume one stage with updated model overrides")
    pss.add_argument("--repo-root", type=Path, default=None)
    pss.add_argument("--version", required=True)
    pss.add_argument("--stage", required=True)
    pss.add_argument("--mode", choices=("start", "resume"), default="start")
    pss.add_argument("--branch", default=None)
    pss.add_argument("--pr", type=int, default=None)
    pss.add_argument("--role", default=None)
    pss.add_argument("--provider", default=None)
    pss.add_argument("--model", default=None)
    pss.add_argument("--thinking", default=None)
    pss.add_argument("--dry-run", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "run":
        return cmd_run(args)
    if args.command == "run-waves":
        return cmd_run_waves(args)
    if args.command == "stop":
        return cmd_stop(args)
    if args.command == "stage-stop":
        return cmd_stage_stop(args)
    if args.command == "stage-reset":
        return cmd_stage_reset(args)
    if args.command == "stage-start":
        return cmd_stage_start(args)
    return cmd_status(args)


if __name__ == "__main__":
    raise SystemExit(main())
