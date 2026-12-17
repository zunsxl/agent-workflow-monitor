#!/usr/bin/env python3
"""DAG-aware worktree launcher, wave monitor, and deferred verifier for the Orchestrator.

Subcommands:
- plan:            Compute the ready DAG frontier and detect ownership overlaps
- launch:          Pre-flight check, selective/full LFS worktree cut, brief slice, detached launch & registration
- wait:            Event-driven monitor waking immediately on first ticket exit (--any) or fatal alerts
- verify-deferred: Run serialized hardware verification directly without spawning a cold LLM
- checkpoint-wip:  Safely commit in-bounds partial work as a WIP checkpoint before resuming a truncated/failed ticket
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from build_ticket_brief import (  # noqa: E402
    ParsedTechSpec,
    TicketSpec,
    build_review_brief_markdown,
    build_ticket_brief_markdown,
    detect_version_label,
    parse_technical_spec,
    parse_technical_spec_tickets,
    resolve_default_brief_path,
)
from common import (  # noqa: E402
    FORBIDDEN_COMMIT_PREFIXES,
    ROLE_ROUTES,
    WATCHDOG_PROFILES,
    RoleRoute,
    atomic_write_json,
    atomic_write_text,
    clean_pi_child_env,
    expand_boundary_patterns,
    file_lock,
    find_boundary_overlaps,
    find_repo_root,
    load_run_overrides,
    matches_boundary,
    normalize_role_key,
    orchestrator_runtime_dir,
    pid_alive,
    pid_matches_identity,
    proc_start_ticks,
    project_worktree_prefix,
    read_proc_stat,
    resolve_gitdir,
    resolve_role_doc_path,
    resolve_role_routing,
    run_git,
    safe_getpgid,
    utc_now_iso,
    valid_git_ref,
)
from platform_proc import pid_alive as _platform_pid_alive  # noqa: E402
from run_history import reserve_dispatch  # noqa: E402
from watchdog import check_watchdog_health  # noqa: E402

BINARY_TREE_PREFIXES: tuple[str, ...] = ("Content/", "Staging/", "ArtSource/", "docs/references/")
CODE_REVIEW_OWNS: list[str] = ["Source/", "tools/", "quality-gates/", "tests/", "Content/Data/*.json"]
FATAL_ALERT_TOKENS: tuple[str, ...] = (
    "WARN_LOW_DISK",
    "ALERT_PATTERN:QUOTA_429",
    "ALERT_PATTERN:AUTH_FAILURE",
    "ALERT_PATTERN:ACP_ENV_BLOCKER",
    "ALERT_PATTERN:ENOSPC",
    "ALERT_PATTERN:OOM",
)


@dataclass
class LaunchContext:
    """Resolved parameters for a single headless child launch."""

    repo_root: Path
    ticket_id: str
    run_id: str
    version: str
    role: RoleRoute
    mode: str
    base_sha: str
    branch: str
    worktree: Path
    profile_name: str
    hardware_flag: str
    owns: list[str]
    shared_edits: list[str]
    lfs_mode: str
    brief_path: Path | None
    log_path: Path
    verify_cmd: str
    gate_cmd: str
    runtime: str
    provider: str
    model: str
    thinking: str
    mirror_dir: str
    attempt: int
    release_tier: str
    tech_spec_rel: str
    prod_spec_rel: str
    extra_instructions: str
    caused_by: str = ""
    downstream_owner: str = ""
    brief_sha256: str = ""
    resume: bool | None = None
    _parsed_spec: ParsedTechSpec | None = field(default=None, repr=False, compare=False)

    @property
    def is_resume(self) -> bool:
        return self.attempt > 1 if self.resume is None else self.resume


def _pid_is_live_for_meta(pid: int, expected_start_ticks: Any) -> bool:
    """Check PID liveness + creation-tick identity (while preserving unit test patches on `dispatch.pid_alive`)."""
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


def _load_active_metas(repo_root: Path) -> list[dict[str, Any]]:
    active_dir = orchestrator_runtime_dir(repo_root) / "active"
    if not active_dir.is_dir():
        return []
    metas: list[dict[str, Any]] = []
    for path in sorted(active_dir.glob("*.json")):
        if path.name.endswith(".exit.json"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or not data.get("ticket_id"):
            continue
        tid = str(data["ticket_id"])
        pid = data.get("pid")
        if isinstance(pid, int) and pid > 0:
            if not _pid_is_live_for_meta(pid, data.get("proc_start_ticks")):
                continue
        exit_p = active_dir / f"{tid}.exit.json"
        if exit_p.is_file():
            try:
                em = json.loads(exit_p.read_text(encoding="utf-8"))
                if isinstance(em, dict) and em.get("run_id") and em.get("run_id") == data.get("run_id"):
                    continue
            except (OSError, json.JSONDecodeError):
                pass
        metas.append(data)
    return metas


def _ticket_requires_hardware(ticket: TicketSpec) -> bool:
    hint = f"{ticket.hardware_notes} {ticket.verification_cmd}".lower()
    return any(tok in hint for tok in ("gpu", "serialized", "playtest", "ue5 editor", "exclusive", "--suite engine", "--suite playtest", "--suite all"))


def validate_ticket_dag_integrity(tickets: Sequence[TicketSpec]) -> list[str]:
    """Detect unknown/dangling Depends On references and dependency cycles via Kahn's topological sort."""
    errors: list[str] = []
    by_id = {t.ticket_id: t for t in tickets}
    in_degree: dict[str, int] = {t.ticket_id: 0 for t in tickets}
    dependents: dict[str, list[str]] = {t.ticket_id: [] for t in tickets}
    for t in tickets:
        for dep in t.depends_on:
            if dep == t.ticket_id:
                errors.append(f"Self-dependency cycle on ticket {t.ticket_id}.")
            elif dep not in by_id:
                errors.append(f"Ticket {t.ticket_id} depends on unknown ticket '{dep}'.")
            else:
                in_degree[t.ticket_id] += 1
                dependents[dep].append(t.ticket_id)
    queue = [tid for tid, deg in in_degree.items() if deg == 0]
    visited = 0
    while queue:
        cur = queue.pop(0)
        visited += 1
        for nxt in dependents[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)
    if visited < len(tickets):
        cyclic = sorted(tid for tid, deg in in_degree.items() if deg > 0)
        errors.append(f"Dependency cycle detected involving ticket(s): {', '.join(cyclic)}.")
    return errors


def compute_dag_plan(
    tickets: Sequence[TicketSpec],
    merged_ids: set[str],
    active_ids: set[str],
    active_boundaries: dict[str, list[str]],
    active_hw_busy: bool = False,
) -> dict[str, Any]:
    """Compute ready DAG frontier, conflict-free next wave, blocked tickets, and spec overlaps."""
    spec_overlaps = _find_same_group_overlaps(tickets)
    dag_incomparable_overlaps = _find_dag_incomparable_overlaps(tickets)
    ready: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []

    for ticket in tickets:
        if ticket.ticket_id in merged_ids or ticket.ticket_id in active_ids:
            continue
        missing_deps = [d for d in ticket.depends_on if d not in merged_ids]
        if missing_deps:
            blocked.append({"ticket_id": ticket.ticket_id, "reason": "unmet_dependencies", "waiting_on": missing_deps})
            continue
        t_bounds = ticket.owns + ticket.shared_edits
        active_conflicts = _check_conflicts_against_map(t_bounds, active_boundaries)
        if active_conflicts:
            blocked.append({"ticket_id": ticket.ticket_id, "reason": "active_boundary_overlap", "conflicts": active_conflicts})
            continue
        ready.append(
            {
                "ticket_id": ticket.ticket_id,
                "owner": ticket.owner,
                "role_key": ticket.role_key,
                "group": ticket.group,
                "owns": ticket.owns,
                "shared_edits": ticket.shared_edits,
                "needs_hardware": _ticket_requires_hardware(ticket),
                "verification_cmd": ticket.verification_cmd,
            }
        )

    next_wave = _select_conflict_free_wave(ready, active_hw_busy=active_hw_busy)
    return {
        "merged": sorted(merged_ids),
        "active": sorted(active_ids),
        "active_hardware_busy": active_hw_busy,
        "spec_same_group_overlaps": spec_overlaps,
        "spec_dag_incomparable_overlaps": dag_incomparable_overlaps,
        "ready": ready,
        "next_wave": next_wave,
        "blocked": blocked,
    }


def _find_same_group_overlaps(tickets: Sequence[TicketSpec]) -> list[dict[str, Any]]:
    by_group: dict[str, list[TicketSpec]] = {}
    for ticket in tickets:
        if ticket.group:
            by_group.setdefault(ticket.group, []).append(ticket)
    issues: list[dict[str, Any]] = []
    for group_name, group_tickets in by_group.items():
        for idx, left in enumerate(group_tickets):
            for right in group_tickets[idx + 1 :]:
                hits = find_boundary_overlaps(left.owns + left.shared_edits, right.owns + right.shared_edits)
                if hits:
                    issues.append({"group": group_name, "tickets": [left.ticket_id, right.ticket_id], "overlaps": hits})
    return issues


def _compute_transitive_ancestors(tickets: Sequence[TicketSpec]) -> dict[str, set[str]]:
    by_id = {t.ticket_id: t for t in tickets}
    memo: dict[str, set[str]] = {}

    def _collect(tid: str, visiting: set[str]) -> set[str]:
        if tid in memo:
            return memo[tid]
        anc: set[str] = set()
        for dep in by_id[tid].depends_on:
            if dep in by_id and dep not in visiting:
                anc.add(dep)
                anc.update(_collect(dep, visiting | {dep}))
        memo[tid] = anc
        return anc

    for ticket in tickets:
        _collect(ticket.ticket_id, {ticket.ticket_id})
    return memo


def _find_dag_incomparable_overlaps(tickets: Sequence[TicketSpec]) -> list[dict[str, Any]]:
    """Detect boundary overlaps between any pair of tickets without a transitive Depends-on order."""
    ancestors = _compute_transitive_ancestors(tickets)
    issues: list[dict[str, Any]] = []
    for idx, left in enumerate(tickets):
        for right in tickets[idx + 1 :]:
            if left.ticket_id in ancestors.get(right.ticket_id, set()):
                continue
            if right.ticket_id in ancestors.get(left.ticket_id, set()):
                continue
            hits = find_boundary_overlaps(left.owns + left.shared_edits, right.owns + right.shared_edits)
            if hits:
                issues.append(
                    {
                        "groups": [left.group, right.group],
                        "tickets": [left.ticket_id, right.ticket_id],
                        "overlaps": hits,
                    }
                )
    return issues


def _check_conflicts_against_map(bounds: Sequence[str], active_map: dict[str, list[str]]) -> list[dict[str, Any]]:
    conflicts: list[dict[str, Any]] = []
    for other_id, other_bounds in active_map.items():
        hits = find_boundary_overlaps(bounds, other_bounds)
        if hits:
            conflicts.append({"active_ticket": other_id, "overlaps": hits})
    return conflicts


def _select_conflict_free_wave(ready: Sequence[dict[str, Any]], active_hw_busy: bool = False) -> list[dict[str, Any]]:
    wave: list[dict[str, Any]] = []
    wave_bounds: list[str] = []
    hw_granted = active_hw_busy
    for entry in ready:
        bounds = entry["owns"] + entry["shared_edits"]
        if find_boundary_overlaps(bounds, wave_bounds):
            continue
        item = dict(entry)
        if entry["needs_hardware"]:
            item["recommended_hardware_flag"] = "GRANTED" if not hw_granted else "DEFERRED"
            hw_granted = True
        else:
            item["recommended_hardware_flag"] = "DEFERRED"
        wave.append(item)
        wave_bounds.extend(bounds)
    return wave


def _touches_binary_lfs_tree(pattern: str) -> bool:
    """Return True for binary Content/Staging trees, excluding plain-text Content/Data/ configs."""
    cleaned = pattern.strip().strip("`'\"").replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned == "Content/Data" or cleaned.startswith("Content/Data/"):
        return False
    return cleaned.startswith(("Content/", "Staging/"))


def decide_lfs_mode(requested: str, role_key: str, profile_name: str, bounds: Sequence[str]) -> str:
    """Resolve auto LFS mode: selective for non-UE5/review/designer tickets, full for UE5/DCC."""
    if requested in ("full", "selective"):
        return requested
    if role_key in ("code-reviewer", "art-reviewer", "designer"):
        return "selective"
    if profile_name in ("ENGINE_BUILD_IMPORT", "PACKAGED_PLAYTEST", "DCC_TERRAIN"):
        return "full"
    touches_content = any(_touches_binary_lfs_tree(p) for p in bounds)
    return "full" if touches_content else "selective"


def create_isolated_worktree(ctx: LaunchContext) -> None:
    """Create (or reuse on resume attempt > 1) an isolated Git worktree with optional selective LFS materialization."""
    if not valid_git_ref(ctx.branch):
        raise ValueError(f"Invalid branch ref: {ctx.branch!r}")
    if not valid_git_ref(ctx.base_sha):
        raise ValueError(f"Invalid base_sha ref: {ctx.base_sha!r}")
    if ctx.worktree.exists():
        if ctx.is_resume and ctx.worktree.is_dir() and (ctx.worktree / ".git").exists():
            gitdir = resolve_gitdir(ctx.worktree)
            if gitdir:
                for lock_f in gitdir.glob("*.lock"):
                    lock_f.unlink(missing_ok=True)
            env_local = ctx.repo_root / ".env.local"
            if env_local.is_file() and not (ctx.worktree / ".env.local").exists():
                shutil.copy2(env_local, ctx.worktree / ".env.local")
            return
        raise RuntimeError(f"Worktree path already exists: {ctx.worktree}")
    env = os.environ.copy()
    if ctx.lfs_mode == "selective":
        env["GIT_LFS_SKIP_SMUDGE"] = "1"
    branch_exists = run_git(ctx.repo_root, ["rev-parse", "--verify", f"refs/heads/{ctx.branch}"], timeout=10).returncode == 0
    if branch_exists and ctx.is_resume:
        wt_cmd = ["git", "-C", str(ctx.repo_root), "worktree", "add", str(ctx.worktree), ctx.branch]
    else:
        wt_cmd = ["git", "-C", str(ctx.repo_root), "worktree", "add", "-b", ctx.branch, str(ctx.worktree), ctx.base_sha]
    res = subprocess.run(
        wt_cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        # A full checkout hydrates UE LFS assets on mounted Windows drives.
        # Killing git mid-smudge leaves a registered but incomplete worktree.
        timeout=1800 if ctx.lfs_mode == "full" else 300,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git worktree add failed: {res.stderr.strip() or res.stdout.strip()}")

    if ctx.lfs_mode == "selective":
        lfs_includes = _selective_lfs_includes(ctx)
        if lfs_includes:
            pull = run_git(ctx.worktree, ["lfs", "pull", f"--include={','.join(lfs_includes)}"], timeout=300)
            if pull.returncode != 0:
                raise RuntimeError(f"Selective git lfs pull failed: {pull.stderr.strip()}")

    env_local = ctx.repo_root / ".env.local"
    if env_local.is_file():
        shutil.copy2(env_local, ctx.worktree / ".env.local")

    gitdir = resolve_gitdir(ctx.worktree)
    if gitdir and list(gitdir.glob("*.lock")):
        raise RuntimeError(f"Stale git lock detected in newly created worktree {ctx.worktree}")


def _selective_lfs_includes(ctx: LaunchContext) -> list[str]:
    includes: list[str] = []
    if ctx.role.role_key == "art-reviewer":
        includes.extend([f"docs/references/{ctx.version}/**", "docs/references/art-direction/**"])
    elif ctx.role.role_key == "designer":
        includes.extend(["ArtSource/**", f"docs/references/{ctx.version}/**"])
    for pat in ctx.owns + ctx.shared_edits:
        if any(pat.startswith(pref) for pref in BINARY_TREE_PREFIXES):
            inc = pat + "**" if pat.endswith("/") else pat
            if inc not in includes:
                includes.append(inc)
    return includes


def _load_role_instructions(repo_root: Path, profile_name: str) -> str:
    """Hydrate role instructions from ``zunsxl/agents`` + ``<repo>/project-profile.json``.

    Falls back to legacy ``<repo>/.pi/profiles/<role>.json`` only for isolated legacy test fixtures.
    """
    import agent_registry

    rendered = agent_registry.render_role_profile(profile_name, repo_root).get("rendered") or ""
    if rendered.strip():
        return rendered.strip()
    legacy_profile = repo_root / ".pi" / "profiles" / f"{profile_name}.json"
    if legacy_profile.is_file():
        data = json.loads(legacy_profile.read_text(encoding="utf-8"))
        return str(data.get("instructions", "")).strip()
    return ""


def build_child_prompt(ctx: LaunchContext) -> str:
    """Assemble the standardized child dispatch prompt with context-packet and shift-left rules."""
    sections: list[str] = []
    role_doc = resolve_role_doc_path(ctx.repo_root, ctx.role.role_key)
    # Single-source prompt hydration: inline hydrated role instructions ONCE for ALL providers
    # (never rely on stale ~/.pi-profile-switch/profiles/*.json addendums or ask the agent to re-read from disk).
    inlined_role = False
    if ctx.runtime == "pi-profile":
        instructions = _load_role_instructions(ctx.repo_root, ctx.role.profile_name)
        if instructions:
            sections.append(f"## Role Profile Instructions ({ctx.role.profile_name})\n\n{instructions}")
            inlined_role = True

    brief = str(ctx.brief_path.resolve()) if ctx.brief_path else "NONE"
    owns_str = ", ".join(ctx.owns) if ctx.owns else "NONE (read-only)"
    shared_str = ", ".join(ctx.shared_edits) if ctx.shared_edits else "None"
    mode_label = {
        "ticket": "N/A",
        "qg-fix": "Deterministic Quality-Gate Remediation",
        "remediation": "Scoped Remediation",
        "code-review": "Single-Pass Post-Gate Code Review",
        "visual-review": "Mode D: Visual Review",
        "art-review": "PROC-004 Read-Only Review",
    }.get(ctx.mode, ctx.mode)

    if inlined_role:
        rule_1 = (
            f"1. Your Role Profile Instructions are already inlined above — do NOT re-read {role_doc} or `project-profile.json` from disk. "
            f"Read the Compiled Ticket Context Packet ({brief}) in full before making any edits; consult full spec/decision files "
            "on demand only if a cross-section check is needed."
        )
    else:
        rule_1 = (
            f"1. Read {role_doc} and the Compiled Ticket Context Packet ({brief}) in full before making any edits; "
            "consult full spec/decision files on demand only if a cross-section check is needed."
        )

    rules = [
        rule_1,
        f"2. Work strictly inside this worktree on branch {ctx.branch}; verify `git diff --name-only {ctx.base_sha}..HEAD` stays 100% inside Owns + Shared edits before committing locally.",
        "3. Never invent/retune gameplay balance or budgets, weaken tests/linters/thresholds, or self-approve unbaselined Capture baselines.",
        "4. Return your role profile's exact structured Completion Report (or Review Output Format) with verbatim command outputs and PASS/FAIL counts.",
        "5. ANTI-STALL EXECUTION HYGIENE: Pass `-NoProfile -NonInteractive` and `< /dev/null` on every `powershell.exe`, `cmd.exe`, `UnrealEditor-Cmd.exe`, `RunUAT.bat`, or `blender.exe` call; never run `Get-PSDrive` or interactive prompts; bound all wait/poll loops; leave zero background processes running on exit.",
        f"6. ANTI-TRUNCATION OUTPUT BUDGETING: Never emit a huge file (>12 KB) or multi-hundred-line log dump in a single response/tool call. Build large edits incrementally across bounded turns, save verbose inventories and verbatim verification logs under gitignored `Saved/Previews/{ctx.ticket_id}/`, and keep your final Completion Report compact (<=6 KB) with concise PASS/FAIL counts and log paths so you never hit the model's output token limit (`stopReason=length`).",
        "7. STOP immediately after committing locally and outputting your report. Do NOT merge into vX.Y.Z-impl or main, do NOT push, do NOT open/write PRs, and do NOT spawn sub-agents.",
    ]
    if ctx.mode in ("art-review", "visual-review"):
        rules.append(
            "8. INLINE MEDIA BUDGET HYGIENE: Never read >8 high-resolution PNGs in a single turn or accumulate >20 MiB of raw images in context (avoids `mediaresolve: request inline media budget exceeded`). Prefer contact sheets or batched passes of <=6–8 images with concise per-batch notes."
        )

    payload = "\n".join(
        [
            f"ROLE PROFILE: Follow {role_doc} strictly (Mode: {mode_label}).",
            "",
            "ASSIGNMENT METADATA:",
            f"- Version: {ctx.version}",
            f"- Release Tier: {ctx.release_tier}",
            f"- Ticket ID: {ctx.ticket_id}",
            f"- Product Spec Path: {ctx.prod_spec_rel or 'N/A'}",
            f"- Technical Spec Path: {ctx.tech_spec_rel}",
            f"- Compiled Ticket Context Packet: {brief}",
            f"- Packet SHA256: {ctx.brief_sha256 or 'N/A'}",
            f"- Base Commit SHA: {ctx.base_sha}",
            f"- Worktree Branch: {ctx.branch}",
            "",
            "ALLOWED FILE BOUNDARIES (STRICT):",
            f"- Owns: {owns_str}",
            f"- Shared edits: {shared_str}",
            "",
            "VERIFICATION & HARDWARE ACCESS:",
            f"- Hardware Access Flag: {ctx.hardware_flag}",
            "  (If DEFERRED: run ONLY headless checks; do NOT run GPU-bound playtest/Measure/Capture or editor-locked engine suites.)",
            f"- Focused Verification Commands:\n  {ctx.verify_cmd or 'See Compiled Ticket Context Packet verification map'}",
            f"- Shift-Left Quality Gates (Run Before Final Commit):\n  {ctx.gate_cmd or 'NONE — read-only review'}",
            "",
            "EXECUTION & COMPLETION RULES:",
            *rules,
        ]
    )
    if ctx.is_resume:
        payload += (
            f"\n\nRESUME ATTEMPT {ctx.attempt} PROTOCOL:\n"
            f"- Inspect `git log --oneline {ctx.base_sha}..HEAD` and `git status --short` first so you preserve valid prior work (including any `WIP:` checkpoint commits) instead of redoing finished artifacts.\n"
            "- Finish only the remaining work, re-run verification & shift-left gates, and create a final non-WIP commit (do NOT start the final commit message with `WIP:`)."
        )
    if ctx.extra_instructions:
        payload += f"\n\nADDITIONAL ORCHESTRATOR INSTRUCTIONS:\n{ctx.extra_instructions}"
    sections.append(payload)
    return "\n\n---\n\n".join(sections)


def build_dispatch_command(ctx: LaunchContext, prompt_file: Path) -> list[str]:
    """Build the headless pi-profile invocation argument list (prompt read from file by wrapper)."""
    base = [
        "pi-profile",
        ctx.role.profile_name,
        "--",
        "-p",
        "--mode",
        "json",
        "--provider",
        ctx.provider,
        "--model",
        ctx.model,
        "--thinking",
        ctx.thinking,
        "--no-session",
        "--no-skills",
        "--no-prompt-templates",
        "--no-themes",
        "--approve",
    ]
    if ctx.role.read_only:
        base.extend(["--tools", "read,grep,find,ls"])
    else:
        base.extend(["--exclude-tools", "subagent,openwiki_*"])
    base.extend(["--", "__PROMPT_PLACEHOLDER__"])
    return base


def _write_log_header(ctx: LaunchContext, cmd_display: str) -> None:
    header_lines = [
        "=== ORCHESTRATOR CHILD DISPATCH ===",
        f"Ticket ID:    {ctx.ticket_id}",
        f"Run ID:       {ctx.run_id}",
        f"Attempt:      {ctx.attempt}",
    ]
    if ctx.caused_by:
        header_lines.append(f"Caused By:    {ctx.caused_by}")
    if ctx.downstream_owner:
        header_lines.append(f"Downstream Owner: {ctx.downstream_owner}")
    if ctx.brief_sha256:
        header_lines.append(f"Packet SHA256: {ctx.brief_sha256}")
    header_lines.extend(
        [
            f"Role Profile: {ctx.role.agent_doc} ({ctx.role.profile_name})",
            f"Runtime:      {ctx.runtime} (provider={ctx.provider}, model={ctx.model}, thinking={ctx.thinking})",
            f"Worktree:     {ctx.worktree}",
            f"Branch:       {ctx.branch}",
            f"Base SHA:     {ctx.base_sha}",
            f"Dispatch UTC: {utc_now_iso()}",
            f"Command:      {cmd_display}",
            "===================================",
            "",
        ]
    )
    atomic_write_text(ctx.log_path, "\n".join(header_lines))


def _usage_json_path(ctx: LaunchContext) -> Path:
    return orchestrator_runtime_dir(ctx.repo_root) / ctx.version / "usage" / f"{ctx.run_id}.usage.json"


def _spawn_detached_child(ctx: LaunchContext, prompt_text: str) -> tuple[int, int, int]:
    """Launch the child via streaming usage_stream.py runner (atomic exit marker + live token telemetry)."""
    wd_dir = orchestrator_runtime_dir(ctx.repo_root)
    prompts_dir = wd_dir / ctx.version / "prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    prompt_file = prompts_dir / f"{ctx.run_id}.prompt.txt"
    atomic_write_text(prompt_file, prompt_text)

    usage_path = _usage_json_path(ctx)
    usage_path.parent.mkdir(parents=True, exist_ok=True)

    cmd_template = build_dispatch_command(ctx, prompt_file)
    cmd_display = " ".join(shlex.quote(tok) for tok in cmd_template)
    _write_log_header(ctx, cmd_display)

    active_dir = wd_dir / "active"
    active_dir.mkdir(parents=True, exist_ok=True)
    exit_marker = active_dir / f"{ctx.ticket_id}.exit.json"
    meta_file = active_dir / f"{ctx.ticket_id}.json"
    exit_marker.unlink(missing_ok=True)

    env = clean_pi_child_env()
    env["WORKFLOW_WATCHDOG_TICKET"] = ctx.ticket_id
    env["WORKFLOW_WATCHDOG_RUN_ID"] = ctx.run_id
    env["TWOM_WATCHDOG_TICKET"] = ctx.ticket_id
    env["TWOM_WATCHDOG_RUN_ID"] = ctx.run_id
    if ctx.runtime == "pi-profile" and ctx.provider == "antigravity":
        env["ANTIGRAVITY_ACP_DANGEROUSLY_SKIP_PERMISSIONS"] = "1"
        env["ANTIGRAVITY_ACP_AUTO_APPROVE"] = "1"
        env["ANTIGRAVITY_ACP_MODE"] = "plan" if ctx.role.read_only else "auto"

    runner_script = SCRIPT_DIR / "usage_stream.py"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-u",
            str(runner_script),
            str(prompt_file),
            str(ctx.log_path),
            str(exit_marker),
            str(meta_file),
            str(usage_path),
            ctx.ticket_id,
            ctx.run_id,
            str(ctx.brief_path or ""),
            ctx.brief_sha256,
            str(ctx.attempt),
            ctx.provider,
            ctx.model,
            ctx.thinking,
            *cmd_template,
        ],
        cwd=str(ctx.worktree),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        start_new_session=True,
        close_fds=True,
    )
    pgid = safe_getpgid(proc.pid) or proc.pid
    start_ticks = proc_start_ticks(proc.pid) or 0
    return proc.pid, pgid, start_ticks


def _register_with_watchdog(
    ctx: LaunchContext,
    pid: int,
    pgid: int,
    start_ticks: int,
    *,
    launching: bool = False,
) -> Path:
    prof = WATCHDOG_PROFILES[ctx.profile_name]
    meta = {
        "ticket_id": ctx.ticket_id,
        "version": ctx.version,
        "run_id": ctx.run_id,
        "pid": pid,
        "pgid": pgid,
        "proc_start_ticks": start_ticks,
        "profile": prof.name,
        "hardware_flag": ctx.hardware_flag,
        "role": ctx.role.role_key,
        "worktree": str(ctx.worktree),
        "base_sha": ctx.base_sha,
        "branch": ctx.branch,
        "owns": ctx.owns,
        "shared_edits": ctx.shared_edits,
        "log_file": str(ctx.log_path),
        "usage_file": str(_usage_json_path(ctx)),
        "brief_file": str(ctx.brief_path) if ctx.brief_path else "",
        "brief_sha256": ctx.brief_sha256,
        "downstream_owner": ctx.downstream_owner,
        "mirror_dir": ctx.mirror_dir,
        "dispatch_epoch": time.time(),
        "stall_sec": prof.stall_sec,
        "max_wall_sec": prof.max_wall_sec,
        "win_worker_scope": prof.win_worker_scope,
        "kill_win_on_stall": prof.kill_win_on_stall,
        "allow_agy_io_no_desc": prof.allow_agy_io_no_desc,
        "attempt": ctx.attempt,
        "is_authoring": not ctx.role.read_only,
    }
    if launching:
        meta["launching"] = True
    if ctx.caused_by:
        meta["parent_id"] = ctx.caused_by
        meta["caused_by"] = ctx.caused_by
        meta["attached_to"] = ctx.caused_by
    meta_path = orchestrator_runtime_dir(ctx.repo_root) / "active" / f"{ctx.ticket_id}.json"
    atomic_write_json(meta_path, meta)
    return meta_path


def _preflight_launch_guards(ctx: LaunchContext) -> None:
    ok, msg, status = check_watchdog_health(ctx.repo_root)
    if not ok:
        wd_script = Path(__file__).resolve().parent / "watchdog.py"
        raise RuntimeError(f"Watchdog pre-flight failed ({msg}). Run `python3 {wd_script} ensure` first.")
    disk_map = status.get("disk_free_gb", {})
    for target, free_gb in disk_map.items():
        if float(free_gb) < 5.0:
            raise RuntimeError(f"Low disk pre-flight block: {target} has {free_gb} GiB free (< 5 GiB).")
    if ctx.hardware_flag == "GRANTED" and int(status.get("win_workers", 0)) > 0:
        raise RuntimeError(
            f"Exclusive Hardware Verification block: win_workers={status.get('win_workers')} ({status.get('win_names')})."
        )
    active_metas = _load_active_metas(ctx.repo_root)
    for other in active_metas:
        if other.get("ticket_id") == ctx.ticket_id:
            raise RuntimeError(f"Ticket {ctx.ticket_id} is already registered as active.")
        if ctx.hardware_flag == "GRANTED" and (
            other.get("hardware_flag") == "GRANTED" or other.get("win_worker_scope") == "ue"
        ):
            raise RuntimeError(
                f"Exclusive Hardware Verification block: {other.get('ticket_id')} already holds hardware access."
            )
        other_bounds = list(other.get("owns", [])) + list(other.get("shared_edits", []))
        hits = find_boundary_overlaps(ctx.owns + ctx.shared_edits, other_bounds)
        if hits:
            raise RuntimeError(f"Zero-overlap block: {ctx.ticket_id} overlaps active {other.get('ticket_id')}: {hits}")


def _resolve_launch_context(args: argparse.Namespace, repo_root: Path) -> LaunchContext:
    tech_spec = args.spec if args.spec.is_absolute() else (repo_root / args.spec).resolve()
    prod_spec = (args.product_spec if args.product_spec.is_absolute() else (repo_root / args.product_spec).resolve()) if args.product_spec else None
    version = detect_version_label(tech_spec, args.version)

    parsed_spec: ParsedTechSpec | None = None
    ticket_spec: TicketSpec | None = None
    if args.mode == "ticket":
        parsed_spec = parse_technical_spec(tech_spec)
        ticket_spec = parsed_spec.ticket_map.get(args.ticket)
    elif tech_spec.is_file():
        try:
            parsed_spec = parse_technical_spec(tech_spec)
        except ValueError:
            parsed_spec = None

    role_key = normalize_role_key(args.role) if args.role else _infer_role_key(args.mode, ticket_spec)
    role = ROLE_ROUTES[role_key]
    owns = expand_boundary_patterns(args.owns) if args.owns else _default_owns(args.mode, ticket_spec, version=version)
    shared = expand_boundary_patterns(args.shared_edits) if args.shared_edits else (ticket_spec.shared_edits if ticket_spec else [])

    base_sha = args.base_sha or run_git(repo_root, ["rev-parse", "HEAD"]).stdout.strip()
    branch = args.branch or f"{version}-impl-{args.ticket}"
    if base_sha and not valid_git_ref(base_sha):
        raise ValueError(f"Invalid base_sha git ref: {base_sha!r}")
    if not valid_git_ref(branch):
        raise ValueError(f"Invalid branch git ref: {branch!r}")
    prefix = project_worktree_prefix(repo_root)
    worktree = args.worktree.resolve() if args.worktree else (repo_root.parent / f"{prefix}-{args.ticket}").resolve()
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_id = f"{args.ticket}-{ts}-{secrets.token_hex(2)}"
    log_path = orchestrator_runtime_dir(repo_root) / version / f"{args.ticket}-{ts}.log"

    run_overrides = load_run_overrides(repo_root, version)
    provider, model, thinking = resolve_role_routing(
        role_key,
        runtime=args.runtime,
        cli_provider=args.provider,
        cli_model=args.model,
        cli_thinking=args.thinking,
        run_overrides=run_overrides,
        force_cli=bool(getattr(args, "force_cli_model", False)),
    )
    if args.profile:
        profile_name = args.profile
    elif role.read_only or args.mode == "visual-review":
        profile_name = "READ_ONLY_REVIEW"
    elif ticket_spec is not None and _ticket_requires_hardware(ticket_spec):
        profile_name = "ENGINE_BUILD_IMPORT"
    else:
        profile_name = "HEADLESS_FAST"
    lfs_mode = decide_lfs_mode(args.lfs_mode, role.role_key, profile_name, owns + shared)
    gate_cmd = args.gate_cmd if args.gate_cmd is not None else _default_shift_left_gate(role, base_sha, tech_spec, repo_root)
    verify_cmd = args.verify_cmd or (ticket_spec.verification_cmd if ticket_spec else "")

    brief_path = None if args.no_brief else resolve_default_brief_path(repo_root, version, args.ticket)
    tech_rel = tech_spec.relative_to(repo_root).as_posix() if tech_spec.is_relative_to(repo_root) else tech_spec.as_posix()
    prod_rel = prod_spec.relative_to(repo_root).as_posix() if (prod_spec and prod_spec.is_relative_to(repo_root)) else (prod_spec.as_posix() if prod_spec else "")

    return LaunchContext(
        repo_root=repo_root,
        ticket_id=args.ticket,
        run_id=run_id,
        version=version,
        role=role,
        mode=args.mode,
        base_sha=base_sha,
        branch=branch,
        worktree=worktree,
        profile_name=profile_name,
        hardware_flag=args.hardware,
        owns=owns,
        shared_edits=shared,
        lfs_mode=lfs_mode,
        brief_path=brief_path,
        log_path=log_path,
        verify_cmd=verify_cmd,
        gate_cmd=gate_cmd,
        runtime=args.runtime,
        provider=provider,
        model=model,
        thinking=thinking,
        mirror_dir=args.mirror_dir or "",
        attempt=args.attempt,
        release_tier=args.release_tier,
        tech_spec_rel=tech_rel,
        prod_spec_rel=prod_rel,
        extra_instructions=args.extra_instructions or "",
        caused_by=(getattr(args, "caused_by", "") or "").strip(),
        downstream_owner=(getattr(args, "downstream_owner", "") or "").strip(),
        resume=args.attempt > 1,
        _parsed_spec=parsed_spec,
    )


def _infer_role_key(mode: str, ticket_spec: TicketSpec | None) -> str:
    if ticket_spec is not None:
        return ticket_spec.role_key
    mode_defaults = {"code-review": "code-reviewer", "art-review": "art-reviewer", "visual-review": "art-reviewer"}
    if mode in mode_defaults:
        return mode_defaults[mode]
    raise ValueError("--role is required when ticket ID is not an ARCH-NNN row in the technical spec.")


def _default_owns(mode: str, ticket_spec: TicketSpec | None, version: str = "") -> list[str]:
    if ticket_spec is not None:
        return list(ticket_spec.owns)
    if mode == "code-review":
        return list(CODE_REVIEW_OWNS)
    if mode == "visual-review":
        ver = version or "v0.0.0"
        return [f"tests/playtest/{ver}-visual-review.md", f"tests/playtest/baselines/{ver}/**"]
    return []


def _default_shift_left_gate(role: RoleRoute, base_sha: str, tech_spec: Path, repo_root: Path) -> str:
    if role.read_only:
        return "NONE — read-only review"
    spec_rel = tech_spec.relative_to(repo_root).as_posix() if tech_spec.is_relative_to(repo_root) else str(tech_spec)
    return (
        f"python3 quality-gates/run_gates.py code-quality correctness-maintainability security-privacy "
        f"--base {base_sha} --head HEAD --spec {spec_rel}"
    )


def _materialize_brief(ctx: LaunchContext, args: argparse.Namespace) -> None:
    if ctx.brief_path is None:
        return
    repo_root, version = ctx.repo_root, ctx.version
    tech_spec = args.spec if args.spec.is_absolute() else (repo_root / args.spec)
    prod_spec = (args.product_spec if args.product_spec.is_absolute() else (repo_root / args.product_spec)) if args.product_spec else None
    spec_kwargs: dict[str, Any] = {"parsed_spec": ctx._parsed_spec} if ctx._parsed_spec is not None else {}
    if args.mode == "ticket" and args.ticket.startswith("ARCH-"):
        md = build_ticket_brief_markdown(repo_root, tech_spec, args.ticket, prod_spec, version, **spec_kwargs)
    elif args.mode in ("code-review", "visual-review", "art-review"):
        md = build_review_brief_markdown(repo_root, tech_spec, args.mode, prod_spec, version, **spec_kwargs)
    else:
        md = build_review_brief_markdown(
            repo_root,
            tech_spec,
            "remediation",
            prod_spec,
            version,
            ticket_id=ctx.ticket_id,
            owns=ctx.owns + ctx.shared_edits,
            extra_instructions=ctx.extra_instructions,
            caused_by=ctx.caused_by,
            **spec_kwargs,
        )
    if not md.strip():
        raise RuntimeError(f"Empty context packet for {ctx.ticket_id}")
    # Pin the worker's copy; a retry or dry-run must not change a running worker's packet.
    canonical = ctx.brief_path
    ctx.brief_path = resolve_default_brief_path(repo_root, version, ctx.run_id).resolve()
    ctx.brief_sha256 = hashlib.sha256(md.encode("utf-8")).hexdigest()
    atomic_write_text(ctx.brief_path, md)
    if not args.dry_run:
        _preflight_brief(ctx)
        atomic_write_text(canonical, md)


def _preflight_brief(ctx: LaunchContext) -> None:
    """Verify worktree existence and context packet SHA-256 in-process before spawning the detached child."""
    if not ctx.worktree.is_dir():
        raise FileNotFoundError(f"Worktree directory does not exist: {ctx.worktree}")
    if ctx.brief_path is None:
        return
    resolved_brief = ctx.brief_path if ctx.brief_path.is_absolute() else (ctx.worktree / ctx.brief_path)
    try:
        digest = hashlib.sha256(resolved_brief.read_bytes()).hexdigest()
    except OSError as exc:
        raise RuntimeError(f"Unreadable context packet from {ctx.worktree}: {ctx.brief_path} ({exc})") from exc
    if digest != ctx.brief_sha256:
        raise RuntimeError(f"Unreadable or mismatched context packet from {ctx.worktree}: {ctx.brief_path}")


def cmd_plan(args: argparse.Namespace) -> int:
    repo_root = find_repo_root(args.repo_root)
    tech_spec = args.spec if args.spec.is_absolute() else (repo_root / args.spec).resolve()
    tickets = parse_technical_spec_tickets(tech_spec)
    merged_ids = {t.strip() for t in (args.merged or "").split(",") if t.strip()}
    active_metas = _load_active_metas(repo_root)
    active_ids = {str(m["ticket_id"]) for m in active_metas}
    active_ids.update(t.strip() for t in (args.active or "").split(",") if t.strip())
    active_bounds: dict[str, list[str]] = {
        str(m["ticket_id"]): list(m.get("owns", [])) + list(m.get("shared_edits", [])) for m in active_metas
    }
    ticket_map = {t.ticket_id: t for t in tickets}
    active_hw_busy = any(
        m.get("hardware_flag") == "GRANTED" or m.get("win_worker_scope") == "ue" for m in active_metas
    )
    for aid in active_ids:
        if aid not in active_bounds and aid in ticket_map:
            active_bounds[aid] = ticket_map[aid].owns + ticket_map[aid].shared_edits
            if _ticket_requires_hardware(ticket_map[aid]):
                active_hw_busy = True

    plan = compute_dag_plan(tickets, merged_ids, active_ids, active_bounds, active_hw_busy=active_hw_busy)
    print(json.dumps(plan, indent=2))
    return 1 if (plan["spec_same_group_overlaps"] or plan["spec_dag_incomparable_overlaps"]) else 0


def cmd_launch(args: argparse.Namespace) -> int:
    repo_root = find_repo_root(args.repo_root)
    ctx = _resolve_launch_context(args, repo_root)
    if args.dry_run:
        _materialize_brief(ctx, args)
        prompt = build_child_prompt(ctx)
        summary = {
            "dry_run": True,
            "ticket_id": ctx.ticket_id,
            "role": ctx.role.role_key,
            "branch": ctx.branch,
            "worktree": str(ctx.worktree),
            "lfs_mode": ctx.lfs_mode,
            "profile": ctx.profile_name,
            "hardware_flag": ctx.hardware_flag,
            "brief_path": str(ctx.brief_path) if ctx.brief_path else "",
            "owns": ctx.owns,
            "shared_edits": ctx.shared_edits,
            "caused_by": ctx.caused_by,
            "prompt_bytes": len(prompt.encode("utf-8")),
        }
        print(json.dumps(summary, indent=2))
        return 0

    orch_dir = orchestrator_runtime_dir(repo_root)
    my_pid = os.getpid()
    my_pgid = safe_getpgid(my_pid) or my_pid
    my_start = proc_start_ticks(my_pid) or 0
    reserved_meta_path: Path | None = None
    reserved_log = False

    # Short critical section: guard zero-overlap / hardware exclusivity and reserve active/<ticket>.json atomically.
    with file_lock(orch_dir / "launch.lock"):
        _preflight_launch_guards(ctx)
        reserved_meta_path = _register_with_watchdog(ctx, my_pid, my_pgid, my_start, launching=True)

    try:
        create_isolated_worktree(ctx)
        ctx.attempt, ctx.run_id, ctx.log_path = reserve_dispatch(ctx.log_path.parent, ctx.ticket_id, ctx.attempt)
        reserved_log = True
        _materialize_brief(ctx, args)
        prompt = build_child_prompt(ctx)
        # Update active reservation with final run_id / attempt / brief_sha256 BEFORE spawning child.
        reserved_meta_path = _register_with_watchdog(ctx, my_pid, my_pgid, my_start, launching=True)
        pid, pgid, start_ticks = _spawn_detached_child(ctx, prompt)
    except Exception:
        # A reservation is not a dispatched run. Clean up uncommitted log and active reservation.
        if reserved_log:
            ctx.log_path.unlink(missing_ok=True)
        if reserved_meta_path is not None and reserved_meta_path.is_file():
            try:
                cur_m = json.loads(reserved_meta_path.read_text(encoding="utf-8"))
                if isinstance(cur_m, dict) and cur_m.get("pid") == my_pid and cur_m.get("launching"):
                    reserved_meta_path.unlink(missing_ok=True)
            except (OSError, json.JSONDecodeError):
                pass
        raise

    # Only finalize active meta with child PID if the child did not already exit and write its own .exit.json.
    exit_marker = orch_dir / "active" / f"{ctx.ticket_id}.exit.json"
    already_exited = False
    if exit_marker.is_file():
        try:
            em = json.loads(exit_marker.read_text(encoding="utf-8"))
            if isinstance(em, dict) and em.get("run_id") == ctx.run_id:
                already_exited = True
        except (OSError, json.JSONDecodeError):
            pass
    meta_path = orch_dir / "active" / f"{ctx.ticket_id}.json"
    if not already_exited:
        meta_path = _register_with_watchdog(ctx, pid, pgid, start_ticks)
    else:
        meta_path.unlink(missing_ok=True)

    print(
        json.dumps(
            {
                "dispatched": True,
                "ticket_id": ctx.ticket_id,
                "attempt": ctx.attempt,
                "brief_sha256": ctx.brief_sha256,
                "downstream_owner": ctx.downstream_owner,
                "run_id": ctx.run_id,
                "pid": pid,
                "pgid": pgid,
                "branch": ctx.branch,
                "worktree": str(ctx.worktree),
                "lfs_mode": ctx.lfs_mode,
                "brief_path": str(ctx.brief_path) if ctx.brief_path else "",
                "log_path": str(ctx.log_path),
                "meta_path": str(meta_path),
                "caused_by": ctx.caused_by,
            },
            indent=2,
        )
    )
    return 0


def _read_fatal_alerts(repo_root: Path, since_size: int, target_tickets: Sequence[str] | None = None) -> list[str]:
    alerts_log = orchestrator_runtime_dir(repo_root) / "alerts.log"
    if not alerts_log.is_file():
        return []
    try:
        sz = alerts_log.stat().st_size
        offset = since_size if sz >= since_size else 0
        with alerts_log.open("rb") as fh:
            fh.seek(offset)
            text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    target_patterns = [re.compile(rf"\bticket={re.escape(t)}(?:\s|$)") for t in (target_tickets or []) if t]
    out: list[str] = []
    for line in text.splitlines():
        if not any(tok in line for tok in FATAL_ALERT_TOKENS):
            continue
        if target_patterns and "ticket=" in line:
            if not any(pat.search(line) for pat in target_patterns):
                continue
        out.append(line)
    return out


def cmd_wait(args: argparse.Namespace) -> int:
    repo_root = find_repo_root(args.repo_root)
    active_dir = orchestrator_runtime_dir(repo_root) / "active"
    alerts_log = orchestrator_runtime_dir(repo_root) / "alerts.log"
    initial_alerts_size = alerts_log.stat().st_size if alerts_log.is_file() else 0
    targets = [t.strip() for t in args.tickets.split(",") if t.strip()]
    if not targets:
        print("ERROR: --tickets requires at least one ticket ID.", file=sys.stderr)
        return 2

    json_cache: dict[Path, tuple[int, int, dict[str, Any] | None]] = {}

    def _read_cached_dict(path: Path) -> dict[str, Any] | None:
        try:
            st = path.stat()
        except OSError:
            json_cache.pop(path, None)
            return None
        cached = json_cache.get(path)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            val = loaded if isinstance(loaded, dict) else None
        except (OSError, json.JSONDecodeError):
            val = None
        json_cache[path] = (st.st_mtime_ns, st.st_size, val)
        return val

    deadline = time.monotonic() + args.timeout
    while True:
        completed: dict[str, Any] = {}
        running: list[str] = []
        for tid in targets:
            exit_file = active_dir / f"{tid}.exit.json"
            meta_file = active_dir / f"{tid}.json"
            meta = _read_cached_dict(meta_file)
            em = _read_cached_dict(exit_file)

            # Only accept .exit.json if there is no newer live active meta with a different run_id
            if em is not None:
                if meta is not None and meta.get("run_id") and em.get("run_id") and em.get("run_id") != meta.get("run_id"):
                    mpid = int(meta.get("pid", 0) or 0)
                    if mpid > 0 and _pid_is_live_for_meta(mpid, meta.get("proc_start_ticks")):
                        running.append(tid)
                        continue
                completed[tid] = em
            elif meta is not None:
                mpid = int(meta.get("pid", 0) or 0)
                if mpid > 0 and _pid_is_live_for_meta(mpid, meta.get("proc_start_ticks")):
                    running.append(tid)
                else:
                    completed[tid] = {"exit_code": None, "note": "process_exited_without_marker"}
            else:
                completed[tid] = {"exit_code": None, "note": "unregistered"}

        fatal = _read_fatal_alerts(repo_root, initial_alerts_size, target_tickets=targets)
        done_now = (bool(completed) and args.any) or (not running) or bool(fatal)
        if done_now or time.monotonic() >= deadline:
            result = {
                "completed": completed,
                "still_running": running,
                "fatal_alerts": fatal,
                "timed_out": not done_now,
            }
            print(json.dumps(result, indent=2))
            return 2 if fatal else (124 if not done_now else 0)
        time.sleep(max(0.25, args.poll_sec))


def cmd_verify_deferred(args: argparse.Namespace) -> int:
    repo_root = find_repo_root(args.repo_root)
    worktree = args.worktree.resolve()
    if args.base and not valid_git_ref(args.base):
        print(f"ERROR: Invalid --base git ref: {args.base!r}", file=sys.stderr)
        return 2
    if args.suite in ("engine", "playtest", "all"):
        ok, msg, status = check_watchdog_health(repo_root)
        if ok and int(status.get("win_workers", 0)) > 0:
            print(f"BLOCKED: Exclusive Hardware Verification active (win_workers={status.get('win_workers')}).", file=sys.stderr)
            return 2
        active_hw = [
            m.get("ticket_id")
            for m in _load_active_metas(repo_root)
            if m.get("hardware_flag") == "GRANTED" or m.get("win_worker_scope") == "ue"
        ]
        if active_hw:
            print(f"BLOCKED: Exclusive Hardware Verification held by active tickets {active_hw}.", file=sys.stderr)
            return 2
        if not ok:
            print(f"WARN: Watchdog not running ({msg}); proceeding with direct verification.", file=sys.stderr)

    cmd = ["bash", "tools/verify-all.sh", "--suite", args.suite]
    if args.filter:
        cmd.extend(["--filter", args.filter])
    if args.spec:
        cmd.extend(["--spec", args.spec.as_posix()])
    if args.base:
        cmd.extend(["--base", args.base])

    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    label = args.log_label or f"{worktree.name}-{args.suite}"
    log_path = orchestrator_runtime_dir(repo_root) / "verify" / f"{label}-{ts}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8") as fh:
        fh.write(f"=== DIRECT DEFERRED VERIFICATION ({utc_now_iso()}) ===\nWorktree: {worktree}\nCommand: {' '.join(cmd)}\n\n")
        proc = subprocess.run(cmd, cwd=str(worktree), stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT, check=False)
        fh.write(f"\n=== EXIT CODE: {proc.returncode} ===\n")
    print(json.dumps({"suite": args.suite, "worktree": str(worktree), "exit_code": proc.returncode, "log_path": str(log_path)}, indent=2))
    return proc.returncode


def _add_plan_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("plan", help="Compute ready ticket DAG frontier and detect ownership overlaps")
    p.add_argument("--repo-root", type=Path, default=None)
    p.add_argument("--spec", type=Path, required=True)
    p.add_argument("--merged", default="", help="Comma-separated already merged ARCH-NNN IDs")
    p.add_argument("--active", default="", help="Optional extra comma-separated active ARCH-NNN IDs")


def _add_launch_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("launch", help="Cut worktree, slice context packet, launch detached child & register watchdog")
    p.add_argument("--repo-root", type=Path, default=None)
    p.add_argument("--spec", type=Path, required=True)
    p.add_argument("--product-spec", type=Path, default=None)
    p.add_argument("--version", default=None)
    p.add_argument("--release-tier", default="Tier 2: Production")
    p.add_argument("--ticket", required=True)
    p.add_argument("--role", default=None)
    p.add_argument("--mode", choices=("ticket", "qg-fix", "code-review", "visual-review", "art-review"), default="ticket")
    p.add_argument("--base-sha", default=None)
    p.add_argument("--branch", default=None)
    p.add_argument("--worktree", type=Path, default=None)
    p.add_argument("--profile", choices=tuple(WATCHDOG_PROFILES), default=None)
    p.add_argument("--hardware", choices=("GRANTED", "DEFERRED"), default="DEFERRED")
    p.add_argument("--runtime", choices=("pi-profile",), default="pi-profile")
    p.add_argument("--provider", default=None)
    p.add_argument("--model", default=None)
    p.add_argument("--thinking", default=None)
    p.add_argument("--force-cli-model", action="store_true", help="Let CLI --provider/--model/--thinking supersede run-overrides.json")
    p.add_argument("--lfs-mode", choices=("auto", "full", "selective"), default="auto")
    p.add_argument("--owns", nargs="*", default=None)
    p.add_argument("--shared-edits", nargs="*", default=None)
    p.add_argument("--verify-cmd", default=None)
    p.add_argument("--gate-cmd", default=None)
    p.add_argument("--mirror-dir", default=None)
    p.add_argument("--attempt", type=int, default=1)
    p.add_argument(
        "--caused-by",
        "--attached-to",
        "--parent-id",
        dest="caused_by",
        default="",
        help="Optional causing spec ticket ID or pipeline stage ID (e.g. ARCH-007, STAGE1-GATES, REVIEW-ART) for remediation dispatches",
    )
    p.add_argument("--downstream-owner", default="", help="Separate downstream consumer of the remediation, not its parent")
    p.add_argument("--extra-instructions", default="")
    p.add_argument("--no-brief", action="store_true")
    p.add_argument("--dry-run", action="store_true")


def checkpoint_wip_worktree(
    worktree: Path,
    ticket_id: str,
    owns: Sequence[str],
    shared_edits: Sequence[str] = (),
    reason: str = "output token limit",
) -> tuple[int, dict[str, Any]]:
    """Safely commit in-bounds dirty worktree edits as a WIP checkpoint before resume."""
    worktree = worktree.resolve()
    status_res = run_git(worktree, ["status", "--porcelain", "-z", "-uall"])
    if status_res.returncode != 0:
        return 2, {"committed": False, "error": f"git status failed: {status_res.stderr.strip()}"}

    dirty_files: list[str] = []
    boundary_check_files: list[str] = []
    tokens = status_res.stdout.split("\x00")
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry or len(entry) < 4:
            continue
        xy = entry[:2]
        path_part = Path(entry[3:]).as_posix() if "\\" in entry[3:] else entry[3:]
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            orig_raw = tokens[idx] if idx < len(tokens) else ""
            idx += 1
            orig_clean = Path(orig_raw).as_posix() if "\\" in orig_raw else orig_raw
            if orig_clean:
                boundary_check_files.append(orig_clean)
            if path_part:
                dirty_files.append(path_part)
                boundary_check_files.append(path_part)
            continue
        if path_part:
            dirty_files.append(path_part)
            boundary_check_files.append(path_part)

    if not dirty_files:
        head = run_git(worktree, ["rev-parse", "--short", "HEAD"]).stdout.strip()
        return 0, {"committed": False, "reason": "working_tree_clean", "head_sha": head, "files": []}

    allowed = expand_boundary_patterns(list(owns) + list(shared_edits))
    violations: list[str] = []
    for rel in boundary_check_files:
        if any(rel == pref.rstrip("/") or rel.startswith(pref) for pref in FORBIDDEN_COMMIT_PREFIXES):
            violations.append(f"forbidden:{rel}")
        elif not allowed or not matches_boundary(rel, allowed):
            violations.append(f"out_of_bounds:{rel}")

    if violations:
        return 1, {
            "committed": False,
            "error": "Refusing WIP checkpoint because dirty files fall outside Owns + Shared edits.",
            "violations": violations,
            "files": dirty_files,
        }

    add_res = run_git(worktree, ["add", "--", *dirty_files], timeout=120)
    if add_res.returncode != 0:
        return 2, {"committed": False, "error": f"git add failed: {add_res.stderr.strip()}"}

    msg = f"WIP: {ticket_id} checkpoint before resume ({reason})"
    commit_res = run_git(worktree, ["commit", "-m", msg], timeout=120)
    if commit_res.returncode != 0:
        return 2, {"committed": False, "error": f"git commit failed: {commit_res.stderr.strip()}"}

    wip_sha = run_git(worktree, ["rev-parse", "HEAD"]).stdout.strip()
    return 0, {"committed": True, "wip_sha": wip_sha, "message": msg, "files": dirty_files}


def cmd_checkpoint_wip(args: argparse.Namespace) -> int:
    owns = list(args.owns or [])
    shared = list(args.shared_edits or [])
    if args.spec and not owns:
        spec_path = args.spec if args.spec.is_absolute() else (find_repo_root(args.repo_root) / args.spec)
        if spec_path.is_file():
            tickets = parse_technical_spec_tickets(spec_path)
            spec_ticket = next((t for t in tickets if t.ticket_id == args.ticket), None)
            if spec_ticket:
                owns = list(spec_ticket.owns)
                shared = list(spec_ticket.shared_edits)
    rc, payload = checkpoint_wip_worktree(
        args.worktree,
        args.ticket,
        owns=owns,
        shared_edits=shared,
        reason=args.reason,
    )
    print(json.dumps(payload, indent=2))
    return rc


def _add_wait_and_verify_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    pw = sub.add_parser("wait", help="Wait for first (--any) or all tickets in a wave to finish")
    pw.add_argument("--repo-root", type=Path, default=None)
    pw.add_argument("--tickets", required=True, help="Comma-separated ticket IDs")
    pw.add_argument("--any", action="store_true", help="Return immediately when the first ticket finishes")
    pw.add_argument("--timeout", type=int, default=3600)
    pw.add_argument("--poll-sec", type=float, default=2.0)

    pv = sub.add_parser("verify-deferred", help="Run tools/verify-all.sh directly for a DEFERRED worktree")
    pv.add_argument("--repo-root", type=Path, default=None)
    pv.add_argument("--worktree", type=Path, required=True)
    pv.add_argument("--suite", required=True, choices=("gates", "core", "engine", "art", "playtest", "build", "all"))
    pv.add_argument("--filter", default=None)
    pv.add_argument("--spec", type=Path, default=None)
    pv.add_argument("--base", default=None)
    pv.add_argument("--log-label", default=None)

    pc = sub.add_parser("checkpoint-wip", help="Safely commit in-bounds partial worktape edits as WIP before resume")
    pc.add_argument("--repo-root", type=Path, default=None)
    pc.add_argument("--worktree", type=Path, required=True)
    pc.add_argument("--ticket", required=True)
    pc.add_argument("--spec", type=Path, default=None)
    pc.add_argument("--owns", nargs="*", default=None)
    pc.add_argument("--shared-edits", nargs="*", default=None)
    pc.add_argument("--reason", default="output token limit")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Orchestrator DAG scheduler, launcher & monitor CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    _add_plan_parser(sub)
    _add_launch_parser(sub)
    _add_wait_and_verify_parsers(sub)
    args = parser.parse_args(argv)

    if args.command == "plan":
        return cmd_plan(args)
    if args.command == "launch":
        return cmd_launch(args)
    if args.command == "wait":
        return cmd_wait(args)
    if args.command == "checkpoint-wip":
        return cmd_checkpoint_wip(args)
    return cmd_verify_deferred(args)


if __name__ == "__main__":
    raise SystemExit(main())
