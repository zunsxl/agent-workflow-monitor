"""Business logic for Plan Upload -> Software Architect technical-spec PR generation."""

from __future__ import annotations

import datetime
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from http import HTTPStatus
from pathlib import Path
from typing import Any

from server import state
from server.services.github_service import invalidate_pr_cache_for_project
from server.services.models_service import load_user_default_models
from server.state import (
    FALLBACK_ROLE_DEFAULTS,
    PLAN_UPLOAD_MAX_BYTES,
    PLAN_UPLOAD_TIMEOUT_SEC,
    VALID_THINKING_LEVELS,
    VERSION_DIR_RE,
    _PLAN_UPLOAD_ACTIVE,
    _PLAN_UPLOAD_LOCK,
    _clean_pi_child_env,
    _invalidate_project_cache,
    agent_registry,
    atomic_write_json,
    get_striped_lock,
    pid_alive,
    run_cmd,
    safe_getpgid,
    safe_read_json,
    safe_read_tail,
    srv_attr,
    terminate_process_tree,
    valid_cli_value,
    valid_git_ref,
)

_PLAN_DISK_LOCKS_META = threading.Lock()
_PLAN_DISK_LOCKS: dict[str, threading.Lock] = {}

_PLAN_VERSION_CACHE_LOCK = threading.Lock()
_PLAN_VERSION_CACHE: OrderedDict[str, tuple[float, tuple[int, int, int], frozenset[tuple[int, int, int]]]] = OrderedDict()
_PLAN_VERSION_CACHE_TTL_SEC = 30.0
_PLAN_VERSION_CACHE_MAX = 64


def _plan_disk_lock(project_id: str) -> threading.Lock:
    return get_striped_lock(_PLAN_DISK_LOCKS, _PLAN_DISK_LOCKS_META, project_id)


def _plan_ver_cache_key(project_dir: Path) -> str:
    try:
        return os.path.normcase(str(project_dir.resolve()))
    except OSError:
        return os.path.normcase(str(project_dir))


def _stat_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _invalidate_plan_version_cache(project_dir: Path | None = None) -> None:
    with _PLAN_VERSION_CACHE_LOCK:
        if project_dir is None:
            _PLAN_VERSION_CACHE.clear()
        else:
            _PLAN_VERSION_CACHE.pop(_plan_ver_cache_key(project_dir), None)


def _plan_upload_dir(orch_dir: Path) -> Path:
    return orch_dir / "plan-uploads"


def _plan_status_path(orch_dir: Path) -> Path:
    return _plan_upload_dir(orch_dir) / "latest-status.json"


def _read_plan_status_disk(orch_dir: Path | None) -> dict[str, Any] | None:
    if orch_dir is None:
        return None
    data = safe_read_json(_plan_status_path(orch_dir))
    return data if isinstance(data, dict) else None


def _write_plan_status_disk(orch_dir: Path, payload: dict[str, Any]) -> None:
    pdir = _plan_upload_dir(orch_dir)
    pdir.mkdir(parents=True, exist_ok=True)
    sp = _plan_status_path(orch_dir)
    atomic_write_json(sp, payload, indent=2)


def _find_architect_profile_json(project_dir: Path | None) -> Path | None:
    for fname in ("planner.json", "software-architect.json"):
        if project_dir and project_dir.is_dir():
            proj_p = project_dir / ".pi" / "profiles" / fname
            if proj_p.is_file():
                return proj_p
        global_p = Path(os.environ.get("PI_PROFILE_SWITCH_DIR") or (Path.home() / ".pi-profile-switch")) / "profiles" / fname
        if global_p.is_file():
            return global_p
    return None


def _architect_plan_defaults(project_dir: Path | None) -> dict[str, str]:
    defaults = dict(
        FALLBACK_ROLE_DEFAULTS.get("software-architect")
        or {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"}
    )
    pf = _find_architect_profile_json(project_dir)
    if pf:
        data = safe_read_json(pf)
        if isinstance(data, dict):
            if data.get("defaultProvider"):
                defaults["provider"] = str(data["defaultProvider"])
            if data.get("defaultModel"):
                defaults["model"] = str(data["defaultModel"])
            if data.get("defaultThinkingLevel"):
                defaults["thinking"] = str(data["defaultThinkingLevel"])
    saved_sa = load_user_default_models().get("software-architect")
    if isinstance(saved_sa, dict):
        defaults.update(saved_sa)
    return defaults


def _load_architect_profile_instructions(project_dir: Path) -> str:
    rendered = agent_registry.render_role_profile(
        "software-architect",
        project_dir,
        agents_dir=srv_attr("_ACTIVE_AGENTS_DIR", state._ACTIVE_AGENTS_DIR),
        scan_roots=srv_attr("_ACTIVE_SCAN_ROOTS", state._ACTIVE_SCAN_ROOTS) or None,
    ).get("rendered") or ""
    if rendered.strip():
        return rendered.strip()
    pf = _find_architect_profile_json(project_dir)
    if pf:
        data = safe_read_json(pf)
        if isinstance(data, dict) and data.get("instructions"):
            return str(data["instructions"]).strip()
    md = project_dir / "agents" / "software-architect.md"
    if md.is_file():
        return "You are operating as the Software Architect. Read `agents/software-architect.md` in full and follow it strictly."
    return ""


def _resolve_default_base_branch(project_dir: Path) -> str:
    run_cmd_fn = srv_attr("run_cmd", run_cmd)
    refs_raw = run_cmd_fn(
        [
            "git",
            "-C",
            str(project_dir),
            "for-each-ref",
            "--format=%(refname)\t%(symref)",
            "refs/remotes/origin/HEAD",
            "refs/remotes/origin/main",
            "refs/remotes/origin/master",
            "refs/heads/main",
            "refs/heads/master",
        ],
        timeout=5.0,
    )
    present_refs: set[str] = set()
    origin_head_sym = ""
    for line in refs_raw.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 1)
        refname = parts[0].strip()
        symref = parts[1].strip() if len(parts) > 1 else ""
        if refname:
            present_refs.add(refname)
        if refname == "refs/remotes/origin/HEAD" and symref:
            origin_head_sym = symref

    if origin_head_sym.startswith("refs/remotes/origin/"):
        cand = origin_head_sym[len("refs/remotes/origin/"):].strip()
        if cand and valid_git_ref(cand):
            return cand
    for cand in ("main", "master"):
        if f"refs/remotes/origin/{cand}" in present_refs or f"refs/heads/{cand}" in present_refs:
            return cand
    cur = run_cmd_fn(["git", "-C", str(project_dir), "rev-parse", "--abbrev-ref", "HEAD"], timeout=5.0).strip()
    return cur if cur and cur != "HEAD" and valid_git_ref(cur) else "main"


_SEMVER_CORE_RE = re.compile(r"\bv(\d+)\.(\d+)\.(\d+)\b")


def _collect_existing_plan_versions(project_dir: Path) -> frozenset[tuple[int, int, int]]:
    """Collect existing semver tuples from tags, branches, and docs/specs with a 30s mtime-checked cache."""
    ckey = _plan_ver_cache_key(project_dir)
    mtime_sig = (
        _stat_mtime_ns(project_dir / "docs" / "specs"),
        _stat_mtime_ns(project_dir / ".git" / "refs" / "tags"),
        _stat_mtime_ns(project_dir / ".git" / "packed-refs"),
    )
    now_mono = time.monotonic()
    with _PLAN_VERSION_CACHE_LOCK:
        cached = _PLAN_VERSION_CACHE.get(ckey)
        if cached is not None and (now_mono - cached[0]) < _PLAN_VERSION_CACHE_TTL_SEC and cached[1] == mtime_sig:
            _PLAN_VERSION_CACHE.move_to_end(ckey)
            return cached[2]

    existing: set[tuple[int, int, int]] = set()
    run_cmd_fn = srv_attr("run_cmd", run_cmd)
    tags_raw = run_cmd_fn(["git", "-C", str(project_dir), "tag", "-l"], timeout=5.0)
    for line in tags_raw.splitlines():
        m = _SEMVER_CORE_RE.search(line.strip())
        if m:
            existing.add((int(m.group(1)), int(m.group(2)), int(m.group(3))))
    branches_raw = run_cmd_fn(["git", "-C", str(project_dir), "branch", "-a"], timeout=5.0)
    for line in branches_raw.splitlines():
        ref = line.strip().lstrip("* ").strip()
        if "->" in ref:
            continue
        ref_tail = ref.rsplit("/", 1)[-1]
        if ref_tail.endswith(("-spec", "-impl")):
            m = _SEMVER_CORE_RE.search(ref_tail)
            if m:
                existing.add((int(m.group(1)), int(m.group(2)), int(m.group(3))))
    specs_dir = project_dir / "docs" / "specs"
    if specs_dir.is_dir():
        try:
            with os.scandir(specs_dir) as it:
                for entry in it:
                    if entry.name.endswith(".md") and entry.is_file():
                        m = _SEMVER_CORE_RE.search(entry.name)
                        if m:
                            existing.add((int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except OSError:
            pass

    frozen = frozenset(existing)
    with _PLAN_VERSION_CACHE_LOCK:
        _PLAN_VERSION_CACHE[ckey] = (now_mono, mtime_sig, frozen)
        _PLAN_VERSION_CACHE.move_to_end(ckey)
        while len(_PLAN_VERSION_CACHE) > _PLAN_VERSION_CACHE_MAX:
            _PLAN_VERSION_CACHE.popitem(last=False)
    return frozen


def _infer_next_plan_version(project_dir: Path | None, plan_content: str = "") -> str:
    """Infer target vX.Y.Z from plan header (if unused) or increment highest existing semver."""
    existing: frozenset[tuple[int, int, int]] = (
        _collect_existing_plan_versions(project_dir) if (project_dir and project_dir.is_dir()) else frozenset()
    )

    if plan_content:
        head_text = "\n".join(plan_content.splitlines()[:40])
        for m in _SEMVER_CORE_RE.finditer(head_text):
            cand = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if cand not in existing:
                return f"v{cand[0]}.{cand[1]}.{cand[2]}"

    if existing:
        hi = max(existing)
        return f"v{hi[0]}.{hi[1]}.{hi[2] + 1}"
    return "v0.1.0"


def _prepare_plan_spec_worktree(project_dir: Path, version: str, branch: str, base_branch: str) -> Path:
    """Create an isolated selective-LFS worktree on `<branch>` off the repo's default base branch."""
    has_origin = bool(srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "remote", "get-url", "origin"], timeout=5.0).strip())
    if has_origin:
        subprocess.run(
            ["git", "-C", str(project_dir), "fetch", "origin", base_branch],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )

    start_ref = "HEAD"
    for cand in (f"origin/{base_branch}", base_branch, "HEAD"):
        chk = subprocess.run(
            ["git", "-C", str(project_dir), "rev-parse", "--verify", cand],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
            check=False,
        )
        if chk.returncode == 0 and chk.stdout.strip():
            start_ref = cand
            break

    safe_proj = re.sub(r"[^A-Za-z0-9._-]+", "-", project_dir.name).strip("-") or "repo"
    wt_path = (project_dir.parent / f"{safe_proj}-plan-{version}-spec").resolve()
    if wt_path.exists():
        subprocess.run(
            ["git", "-C", str(project_dir), "worktree", "remove", "--force", str(wt_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)
    subprocess.run(
        ["git", "-C", str(project_dir), "worktree", "prune"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=False,
    )

    env = os.environ.copy()
    env["GIT_LFS_SKIP_SMUDGE"] = "1"
    add = subprocess.run(
        ["git", "-C", str(project_dir), "worktree", "add", "-B", branch, str(wt_path), start_ref],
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

    env_local = project_dir / ".env.local"
    if env_local.is_file():
        shutil.copy2(env_local, wt_path / ".env.local")
    return wt_path


def _cleanup_plan_spec_worktree(project_dir: Path, wt_path: Path | None) -> None:
    if wt_path is None:
        return
    subprocess.run(
        ["git", "-C", str(project_dir), "worktree", "remove", "--force", str(wt_path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=60,
        check=False,
    )
    if wt_path.exists():
        shutil.rmtree(wt_path, ignore_errors=True)
    subprocess.run(
        ["git", "-C", str(project_dir), "worktree", "prune"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=False,
    )


def _build_plan_to_tech_spec_prompt(
    project_dir: Path,
    version: str,
    branch: str,
    base_branch: str,
    plan_path: Path,
    filename: str,
    doc_ref: str,
) -> str:
    return "\n".join(
        [
            f"ROLE PROFILE: Follow {doc_ref} strictly (Mode: Owner-Uploaded Plan -> Technical Spec PR).",
            "",
            "EXPLICIT OWNER START AUTHORIZATION:",
            f"The project owner uploaded `{filename}` via Agent Workflow Monitor and explicitly authorized you to act as Software Architect to turn this plan into a complete technical specification for `{version}`, commit and push branch `{branch}`, and open a GitHub Pull Request targeting `{base_branch}`.",
            "",
            "ASSIGNMENT:",
            f"- Version: {version}",
            f"- Target Branch: `{branch}` (already checked out in this isolated worktree off `{base_branch}`)",
            f"- Uploaded Plan File (read in full): `{plan_path}`",
            f"- Technical Spec Output: `docs/specs/{version}-technical-spec.md`",
            "",
            "STEPS:",
            f"1. READ INPUTS: Your Planner role instructions and project-profile context are already provided in the system prompt — do NOT re-read `{doc_ref}` or `project-profile.json` from disk. Read `{plan_path}` in full, plus `docs/decisions.md` (if present) and relevant codebase files referenced by the plan.",
            f"2. WRITE TECHNICAL SPEC ONLY: Create `docs/specs/{version}-technical-spec.md` translating the uploaded plan into a complete, deterministic, proportionate technical specification covering Header (`Status: Approved` once gates pass), Overview & architecture, 3-part `ART-XXX` Contracts (if applicable), worktree-safe `ARCH-NNN` tickets under `## Implementation Tickets` assigning only canonical owners (`Implementer` or `Technical Artist`) with non-overlapping `Owns:` globs and `### Execution Plan`, traceable Test Plan, Version, and Risks & Technical Decisions. IMPORTANT — CHUNKED WRITING (ANTI-TRUNCATION): If the spec exceeds ~15 KB, build it incrementally across bounded turns (`write` then `edit`/append) so you never hit output token limits.",
            f"3. DETERMINISTIC PRE-FLIGHT GATES: Run quality gates (`requirements-architecture`, `security-privacy`) and DAG pre-flight (`dispatch.py plan`) on `docs/specs/{version}-technical-spec.md` before committing.",
            f"4. COMMIT, PUSH & OPEN PR: Stage and commit `docs/specs/{version}-technical-spec.md` (and `docs/decisions.md` only if material technical decisions were added) on branch `{branch}`, push `git push -u origin {branch}`, and open a GitHub Pull Request targeting `{base_branch}` (`gh pr create --base {base_branch} --head {branch} --title \"{version}: Technical Spec — <concise summary>\" --body ...`).",
            "5. STOP CLEANLY: Do NOT write implementation code, do NOT run implementation tickets, and do NOT merge the PR. Once pushed and the PR is open, report the PR URL and stop.",
        ]
    )


def _finalize_plan_pr(
    project_dir: Path,
    wt_path: Path,
    version: str,
    branch: str,
    base_branch: str,
    filename: str,
) -> tuple[bool, int | None, str, str]:
    """Hard-Strict Plan Finalizer: deterministically validates spec structure, DAG overlaps, and quality gates BEFORE pushing/opening PR."""
    tech_spec = wt_path / "docs" / "specs" / f"{version}-technical-spec.md"
    if not tech_spec.is_file() or not tech_spec.read_text(encoding="utf-8", errors="replace").strip():
        return False, None, "", f"Planner did not create `docs/specs/{version}-technical-spec.md`."

    spec_text = tech_spec.read_text(encoding="utf-8", errors="replace")
    if "## Implementation Tickets" not in spec_text:
        return False, None, "", f"`docs/specs/{version}-technical-spec.md` is missing `## Implementation Tickets`."

    # Deterministic DAG & disjoint parallel Owns check when spec has ticket table
    try:
        from orchestrator import build_ticket_brief as orch_btb, dispatch as orch_dispatch

        try:
            parsed_tickets = orch_btb.parse_technical_spec_tickets(tech_spec)
        except ValueError:
            parsed_tickets = []
        if parsed_tickets:
            dag_errors = orch_dispatch.validate_ticket_dag_integrity(parsed_tickets)
            if dag_errors:
                return False, None, "", f"Spec failed DAG pre-flight: {'; '.join(dag_errors[:3])}"
            dag_plan = orch_dispatch.compute_dag_plan(parsed_tickets, set(), set(), {})
            overlaps = dag_plan.get("spec_same_group_overlaps") or dag_plan.get("spec_dag_incomparable_overlaps") or []
            if overlaps:
                return False, None, "", f"Spec failed DAG pre-flight: parallel Owns overlap detected ({overlaps[:3]})."
    except Exception as exc:
        return False, None, "", f"Spec failed DAG pre-flight validation: {exc}"

    # Deterministic quality gates when quality-gates/run_gates.py exists in worktree
    gate_script = wt_path / "quality-gates" / "run_gates.py"
    if gate_script.is_file():
        py_cand = wt_path / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        py_exe = str(py_cand) if py_cand.is_file() else sys.executable
        gp = subprocess.run(
            [py_exe, str(gate_script), "requirements-architecture", "security-privacy", "--spec", f"docs/specs/{version}-technical-spec.md"],
            cwd=str(wt_path),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=120,
            check=False,
        )
        if gp.returncode != 0:
            tail = "\n".join((gp.stdout or "").splitlines()[-20:])
            return False, None, "", f"Spec quality gates failed (rc={gp.returncode}):\n{tail}"

    st = subprocess.run(
        ["git", "-C", str(wt_path), "status", "--porcelain"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=30,
        check=False,
    )
    if st.returncode == 0 and st.stdout.strip():
        subprocess.run(
            ["git", "-C", str(wt_path), "add", "-A"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            check=False,
        )
        cm = subprocess.run(
            ["git", "-C", str(wt_path), "commit", "-m", f"{version}: add technical spec from {filename}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
            check=False,
        )
        if cm.returncode != 0 and "nothing to commit" not in (cm.stdout + cm.stderr).lower():
            return False, None, "", f"git commit failed: {(cm.stderr or cm.stdout).strip()}"

    has_origin = bool(srv_attr("run_cmd", run_cmd)(["git", "-C", str(wt_path), "remote", "get-url", "origin"], timeout=5.0).strip())
    if has_origin:
        push = subprocess.run(
            ["git", "-C", str(wt_path), "push", "-u", "origin", branch],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=120,
            check=False,
        )
        if push.returncode != 0:
            return False, None, "", f"git push origin {branch} failed: {(push.stderr or push.stdout).strip()}"

    pr_number: int | None = None
    pr_url = ""
    gh_bin = shutil.which("gh")
    slug = srv_attr("_parse_github_slug")(project_dir)
    if gh_bin and has_origin:
        view_cmd = [gh_bin, "pr", "view", branch, "--json", "number,url,state"]
        if slug:
            view_cmd.extend(["--repo", slug])
        vp = subprocess.run(
            view_cmd,
            cwd=str(wt_path),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            check=False,
        )
        if vp.returncode == 0 and vp.stdout.strip():
            try:
                vdata = json.loads(vp.stdout)
                if isinstance(vdata, dict) and str(vdata.get("state") or "").upper() == "OPEN":
                    pr_number = int(vdata.get("number") or 0) or None
                    pr_url = str(vdata.get("url") or "").strip()
            except (json.JSONDecodeError, ValueError, TypeError):
                pass

        if not pr_url:
            create_cmd = [
                gh_bin,
                "pr",
                "create",
                "--base",
                base_branch,
                "--head",
                branch,
                "--title",
                f"{version}: Technical Spec",
                "--body",
                f"Technical specification generated from uploaded plan (`{filename}`) by Software Architect.",
            ]
            if slug:
                create_cmd.extend(["--repo", slug])
            cp = subprocess.run(
                create_cmd,
                cwd=str(wt_path),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=45,
                check=False,
            )
            if cp.returncode != 0:
                return False, None, "", f"gh pr create failed: {(cp.stderr or cp.stdout).strip()}"
            for line in (cp.stdout or "").splitlines():
                line_s = line.strip()
                if line_s.startswith("http"):
                    pr_url = line_s
                    m_num = re.search(r"/pull/(\d+)\b", pr_url)
                    if m_num:
                        pr_number = int(m_num.group(1))
                    break
            if not pr_number:
                vp2 = subprocess.run(
                    view_cmd,
                    cwd=str(wt_path),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=20,
                    check=False,
                )
                if vp2.returncode == 0 and vp2.stdout.strip():
                    try:
                        vdata2 = json.loads(vp2.stdout)
                        if isinstance(vdata2, dict):
                            pr_number = int(vdata2.get("number") or 0) or None
                            pr_url = pr_url or str(vdata2.get("url") or "").strip()
                    except (json.JSONDecodeError, ValueError, TypeError):
                        pass

    return True, pr_number, pr_url, ""


def _read_plan_log_tail(log_file: str, max_chars: int = 8000) -> str:
    if not log_file:
        return ""
    p = Path(log_file)
    if not p.is_file():
        return ""
    tail = safe_read_tail(p, max_lines=250, max_bytes=max(max_chars * 2, 16384))
    if len(tail) > max_chars:
        return tail[-max_chars:]
    return tail


def get_plan_upload_status(
    project_id: str,
    project_dir: Path | None,
    orch_dir: Path | None,
) -> dict[str, Any]:
    defaults = _architect_plan_defaults(project_dir)
    available = bool(project_dir and project_dir.is_dir() and (shutil.which("pi-profile") or shutil.which("pi")))

    with _PLAN_UPLOAD_LOCK:
        active = dict(_PLAN_UPLOAD_ACTIVE.get(project_id) or {})

    if active:
        is_busy = bool(active.get("busy"))
        # Skip git subprocesses for version inference while a run is actively executing
        if is_busy:
            suggested_version = str(active.get("version") or "v0.1.0")
        else:
            suggested_version = _infer_next_plan_version(project_dir) if (project_dir and project_dir.is_dir()) else "v0.1.0"
        run_view = {
            k: v
            for k, v in active.items()
            if k not in ("worktree", "pgid", "cancel_requested")
        }
        run_view["log_tail"] = _read_plan_log_tail(str(active.get("log_file") or ""))
        return {
            "project": project_id,
            "available": available,
            "suggested_version": suggested_version,
            "defaults": defaults,
            "busy": is_busy,
            "run": run_view,
        }

    disk = _read_plan_status_disk(orch_dir)
    if disk:
        run_view = dict(disk)
        if run_view.get("status") == "running":
            rpid = run_view.get("pid")
            if not (isinstance(rpid, int) and rpid > 0 and srv_attr("pid_alive", pid_alive)(rpid)):
                run_view["status"] = "stopped"
        is_busy = run_view.get("status") == "running"
        if is_busy:
            suggested_version = str(run_view.get("version") or "v0.1.0")
        else:
            suggested_version = _infer_next_plan_version(project_dir) if (project_dir and project_dir.is_dir()) else "v0.1.0"
        run_view["log_tail"] = _read_plan_log_tail(str(run_view.get("log_file") or ""))
        return {
            "project": project_id,
            "available": available,
            "suggested_version": suggested_version,
            "defaults": defaults,
            "busy": is_busy,
            "run": run_view,
        }

    suggested_version = _infer_next_plan_version(project_dir) if (project_dir and project_dir.is_dir()) else "v0.1.0"
    return {
        "project": project_id,
        "available": available,
        "suggested_version": suggested_version,
        "defaults": defaults,
        "busy": False,
        "run": None,
    }


def start_plan_to_tech_spec(
    config: Any,
    project_id: str,
    project_dir: Path,
    orch_dir: Path,
    filename: str,
    content: str,
    version: str = "",
    provider: str = "",
    model: str = "",
    thinking: str = "",
) -> tuple[int, dict[str, Any]]:
    raw_content = str(content or "")
    if not raw_content.strip():
        return HTTPStatus.BAD_REQUEST, {"error": "Uploaded plan.md content is empty."}
    if len(raw_content.encode("utf-8")) > PLAN_UPLOAD_MAX_BYTES:
        return HTTPStatus.BAD_REQUEST, {"error": f"Uploaded plan exceeds maximum size ({PLAN_UPLOAD_MAX_BYTES // 1024} KB)."}

    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(str(filename or "plan.md")).name).strip("-") or "plan.md"
    if not safe_name.lower().endswith((".md", ".markdown", ".txt")):
        safe_name = f"{safe_name}.md"

    req_ver = str(version or "").strip()
    if req_ver:
        if not VERSION_DIR_RE.match(req_ver):
            return HTTPStatus.BAD_REQUEST, {"error": f"Invalid version '{req_ver}'. Expected semver like v0.2.4."}
        target_version = req_ver
    else:
        target_version = _infer_next_plan_version(project_dir, raw_content)

    branch = f"{target_version}-spec"
    base_branch = _resolve_default_base_branch(project_dir)
    if not valid_git_ref(branch) or not valid_git_ref(base_branch):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid git branch reference ({branch} / {base_branch})."}

    defaults = _architect_plan_defaults(project_dir)
    eff_provider = str(provider or "").strip() or defaults["provider"]
    eff_model = str(model or "").strip() or defaults["model"]
    eff_thinking = str(thinking or "").strip().lower() or defaults["thinking"]
    if not valid_cli_value(eff_provider):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid provider '{eff_provider}'."}
    if not valid_cli_value(eff_model):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid model '{eff_model}'."}
    if eff_thinking not in VALID_THINKING_LEVELS:
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid thinking level '{eff_thinking}'."}

    pf = _find_architect_profile_json(project_dir)
    use_pi_profile = bool(shutil.which("pi-profile") and pf is not None)
    pi_bin = shutil.which("pi")
    if not use_pi_profile and not pi_bin:
        return HTTPStatus.BAD_REQUEST, {"error": "Neither `pi-profile` nor `pi` CLI was found in PATH."}

    pdir = _plan_upload_dir(orch_dir)
    ts_id = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_id = f"plan-{target_version}-{ts_id}-{secrets.token_hex(2)}"
    plan_path = pdir / f"{run_id}-{safe_name}"
    log_path = pdir / f"{run_id}.log"
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    with _PLAN_UPLOAD_LOCK:
        cur = _PLAN_UPLOAD_ACTIVE.get(project_id)
        if cur and cur.get("busy"):
            return HTTPStatus.CONFLICT, {
                "error": f"A plan-to-spec run for {cur.get('version') or 'this project'} is already in progress."
            }

        active_rec: dict[str, Any] = {
            "id": run_id,
            "busy": True,
            "cancel_requested": False,
            "status": "running",
            "filename": safe_name,
            "plan_path": str(plan_path),
            "version": target_version,
            "branch": branch,
            "base_branch": base_branch,
            "provider": eff_provider,
            "model": eff_model,
            "thinking": eff_thinking,
            "pid": None,
            "pgid": None,
            "worktree": "",
            "started_utc": now_utc,
            "completed_utc": "",
            "pr_number": None,
            "pr_url": "",
            "error": "",
            "log_file": str(log_path),
        }
        _PLAN_UPLOAD_ACTIVE[project_id] = active_rec
        initial_disk = {k: v for k, v in active_rec.items() if k not in ("busy", "worktree", "pgid", "cancel_requested")}

    # Perform disk writes outside global _PLAN_UPLOAD_LOCK under striped per-project lock
    try:
        with _plan_disk_lock(project_id):
            pdir.mkdir(parents=True, exist_ok=True)
            plan_path.write_text(raw_content, encoding="utf-8")
            _write_plan_status_disk(orch_dir, initial_disk)
    except OSError as exc:
        with _PLAN_UPLOAD_LOCK:
            if _PLAN_UPLOAD_ACTIVE.get(project_id) is active_rec:
                active_rec["busy"] = False
                active_rec["status"] = "failed"
                active_rec["error"] = str(exc)
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to write plan file: {exc}"}

    rendered_dir = orch_dir / "rendered-agents"
    rendered_doc = agent_registry.write_rendered_role_profile(
        "planner",
        project_dir,
        rendered_dir,
        agents_dir=srv_attr("_ACTIVE_AGENTS_DIR", state._ACTIVE_AGENTS_DIR),
        scan_roots=srv_attr("_ACTIVE_SCAN_ROOTS", state._ACTIVE_SCAN_ROOTS) or None,
    )
    doc_ref = str(rendered_doc) if rendered_doc else "agents/planner.md"
    instr = _load_architect_profile_instructions(project_dir)
    prompt = _build_plan_to_tech_spec_prompt(
        project_dir=project_dir,
        version=target_version,
        branch=branch,
        base_branch=base_branch,
        plan_path=plan_path,
        filename=safe_name,
        doc_ref=doc_ref,
    )

    if use_pi_profile:
        cmd = [
            "pi-profile",
            "planner",
            "--",
            "-p",
            "--provider",
            eff_provider,
            "--model",
            eff_model,
            "--thinking",
            eff_thinking,
            "--no-session",
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
            "--exclude-tools",
            "subagent,openwiki_*",
            "--approve",
        ]
    else:
        cmd = [
            str(pi_bin),
            "-p",
            "--provider",
            eff_provider,
            "--model",
            eff_model,
            "--thinking",
            eff_thinking,
            "--no-session",
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
            "--exclude-tools",
            "subagent,openwiki_*",
            "--approve",
        ]
    if instr:
        cmd.extend(["--append-system-prompt", f"## Role Profile Instructions (planner)\n\n{instr}"])
    cmd.extend(["--", prompt])

    def _worker() -> None:
        wt_path: Path | None = None
        env = _clean_pi_child_env()
        if eff_provider == "antigravity":
            env["ANTIGRAVITY_ACP_DANGEROUSLY_SKIP_PERMISSIONS"] = "1"
            env["ANTIGRAVITY_ACP_AUTO_APPROVE"] = "1"
            env["ANTIGRAVITY_ACP_MODE"] = "auto"

        final_status = "failed"
        err_msg = ""
        pr_number: int | None = None
        pr_url = ""

        try:
            with log_path.open("w", encoding="utf-8", buffering=1) as lf:
                lf.write(
                    f"=== PLAN UPLOAD -> SOFTWARE ARCHITECT START ===\n"
                    f"Run ID:   {run_id}\n"
                    f"Plan:     {safe_name} ({plan_path})\n"
                    f"Version:  {target_version} (branch {branch} off {base_branch})\n"
                    f"Model:    {eff_provider}/{eff_model} (thinking={eff_thinking})\n"
                    f"UTC:      {now_utc}\n"
                    f"===============================================\n"
                )
                with _PLAN_UPLOAD_LOCK:
                    if active_rec.get("cancel_requested") or active_rec.get("status") == "stopped":
                        final_status = "stopped"
                        return

                wt_path = _prepare_plan_spec_worktree(project_dir, target_version, branch, base_branch)
                with _PLAN_UPLOAD_LOCK:
                    active_rec["worktree"] = str(wt_path)
                    if active_rec.get("cancel_requested") or active_rec.get("status") == "stopped":
                        final_status = "stopped"
                        return
                lf.write(f"Worktree: {wt_path}\n\n")

                with _PLAN_UPLOAD_LOCK:
                    if active_rec.get("cancel_requested") or active_rec.get("status") == "stopped":
                        final_status = "stopped"
                        return
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(wt_path),
                    stdin=subprocess.DEVNULL,
                    stdout=lf,
                    stderr=subprocess.STDOUT,
                    env=env,
                    start_new_session=True,
                )
                pgid = safe_getpgid(proc.pid)
                with _PLAN_UPLOAD_LOCK:
                    active_rec["pid"] = proc.pid
                    active_rec["pgid"] = pgid
                    cancelled_at_launch = bool(active_rec.get("cancel_requested") or active_rec.get("status") == "stopped")

                if cancelled_at_launch:
                    terminate_process_tree(proc.pid, pgid)
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        pass
                    final_status = "stopped"
                    return

                try:
                    rc = proc.wait(timeout=PLAN_UPLOAD_TIMEOUT_SEC)
                except subprocess.TimeoutExpired:
                    terminate_process_tree(proc.pid, active_rec.get("pgid"))
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        pass
                    rc = -15
                    err_msg = f"Software Architect timed out after {int(PLAN_UPLOAD_TIMEOUT_SEC)}s."

                lf.write(
                    f"\n=== SOFTWARE ARCHITECT EXIT code={rc} utc={datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} ===\n"
                )

                with _PLAN_UPLOAD_LOCK:
                    was_stopped = bool(active_rec.get("cancel_requested") or active_rec.get("status") == "stopped")

                if was_stopped:
                    final_status = "stopped"
                    err_msg = ""
                elif rc == 0:
                    ok_pr, pr_number, pr_url, fin_err = srv_attr("_finalize_plan_pr", _finalize_plan_pr)(
                        project_dir=project_dir,
                        wt_path=wt_path,
                        version=target_version,
                        branch=branch,
                        base_branch=base_branch,
                        filename=safe_name,
                    )
                    if ok_pr:
                        final_status = "completed"
                        if pr_url:
                            lf.write(f"PR Ready: {pr_url}\n")
                    else:
                        final_status = "failed"
                        err_msg = fin_err
                        lf.write(f"Finalize error: {fin_err}\n")
                else:
                    final_status = "failed"
                    if not err_msg:
                        err_msg = f"Software Architect exited with code {rc}."
        except Exception as exc:
            final_status = "failed"
            err_msg = str(exc)
            try:
                with log_path.open("a", encoding="utf-8") as lf:
                    lf.write(f"\n=== PLAN UPLOAD ERROR: {exc} ===\n")
            except OSError:
                pass
        finally:
            _cleanup_plan_spec_worktree(project_dir, wt_path)
            done_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            with _PLAN_UPLOAD_LOCK:
                if active_rec.get("cancel_requested") or active_rec.get("status") == "stopped":
                    final_status = "stopped"
                active_rec["busy"] = False
                active_rec["status"] = final_status
                active_rec["completed_utc"] = done_utc
                active_rec["pr_number"] = pr_number
                active_rec["pr_url"] = pr_url
                active_rec["error"] = err_msg
                active_rec["pid"] = None
                active_rec["pgid"] = None
                active_rec["worktree"] = ""
                snapshot_disk = {k: v for k, v in active_rec.items() if k not in ("busy", "worktree", "pgid", "cancel_requested")}
            with _plan_disk_lock(project_id):
                _write_plan_status_disk(orch_dir, snapshot_disk)
            _invalidate_plan_version_cache(project_dir)
            _invalidate_project_cache(project_id=project_id, project_dir=project_dir, orch_dir=orch_dir)
            if final_status == "completed":
                invalidate_pr_cache_for_project(project_dir)
                try:
                    srv_attr("fetch_github_spec_prs")(project_dir, orch_dir, force_refresh=True)
                except Exception:
                    pass
                if config is not None:
                    try:
                        srv_attr("check_and_auto_start_new_prs")(config, force_refresh=True)
                    except Exception:
                        pass

    threading.Thread(target=_worker, daemon=True).start()
    return HTTPStatus.OK, get_plan_upload_status(project_id, project_dir, orch_dir)


def stop_plan_to_tech_spec(
    project_id: str,
    project_dir: Path | None,
    orch_dir: Path | None,
) -> tuple[int, dict[str, Any]]:
    pid: Any = None
    pgid: Any = None
    with _PLAN_UPLOAD_LOCK:
        cur = _PLAN_UPLOAD_ACTIVE.get(project_id)
        if cur and cur.get("busy"):
            cur["cancel_requested"] = True
            cur["status"] = "stopped"
            pid = cur.get("pid")
            pgid = cur.get("pgid")
    if isinstance(pid, int) and pid > 0:
        terminate_process_tree(pid, pgid if isinstance(pgid, int) else None)
    return HTTPStatus.OK, get_plan_upload_status(project_id, project_dir, orch_dir)


