"""Business logic for Plan Upload -> Software Architect technical-spec PR generation."""

from __future__ import annotations

import datetime
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any

from server import state
from server.services.models_service import load_user_default_models
from server.state import (
    FALLBACK_ROLE_DEFAULTS,
    PLAN_UPLOAD_MAX_BYTES,
    PLAN_UPLOAD_TIMEOUT_SEC,
    VALID_THINKING_LEVELS,
    VERSION_DIR_RE,
    _PLAN_UPLOAD_ACTIVE,
    _PLAN_UPLOAD_LOCK,
    _PR_CACHE,
    _PR_CACHE_LOCK,
    _clean_pi_child_env,
    _invalidate_project_cache,
    _unique_tmp_path,
    agent_registry,
    pid_alive,
    run_cmd,
    safe_read_json,
    srv_attr,
)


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
    tmp = _unique_tmp_path(sp)
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, sp)


def _find_architect_profile_json(project_dir: Path | None) -> Path | None:
    if project_dir and project_dir.is_dir():
        proj_p = project_dir / ".pi" / "profiles" / "software-architect.json"
        if proj_p.is_file():
            return proj_p
    global_p = Path(os.environ.get("PI_PROFILE_SWITCH_DIR") or (Path.home() / ".pi-profile-switch")) / "profiles" / "software-architect.json"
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
    sym = srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], timeout=5.0).strip()
    if sym.startswith("origin/"):
        cand = sym[len("origin/"):].strip()
        if cand:
            return cand
    for cand in ("main", "master"):
        if srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "rev-parse", "--verify", f"origin/{cand}"], timeout=5.0).strip():
            return cand
        if srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "rev-parse", "--verify", cand], timeout=5.0).strip():
            return cand
    cur = srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "rev-parse", "--abbrev-ref", "HEAD"], timeout=5.0).strip()
    return cur if cur and cur != "HEAD" else "main"


_SEMVER_CORE_RE = re.compile(r"\bv(\d+)\.(\d+)\.(\d+)\b")


def _infer_next_plan_version(project_dir: Path | None, plan_content: str = "") -> str:
    """Infer target vX.Y.Z from plan header (if unused) or increment highest existing semver."""
    existing: set[tuple[int, int, int]] = set()
    if project_dir and project_dir.is_dir():
        tags_raw = srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "tag", "-l"], timeout=5.0)
        for line in tags_raw.splitlines():
            m = _SEMVER_CORE_RE.search(line.strip())
            if m:
                existing.add((int(m.group(1)), int(m.group(2)), int(m.group(3))))
        branches_raw = srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "branch", "-a"], timeout=5.0)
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
            for f in specs_dir.iterdir():
                if f.is_file() and f.suffix == ".md":
                    m = _SEMVER_CORE_RE.search(f.name)
                    if m:
                        existing.add((int(m.group(1)), int(m.group(2)), int(m.group(3))))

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
            f"1. READ INPUTS: Read `{plan_path}` in full, along with `{doc_ref}`, `project-profile.json` (if present), `docs/decisions.md` (if present), and relevant codebase files referenced by the plan.",
            f"2. WRITE TECHNICAL SPEC ONLY: Create `docs/specs/{version}-technical-spec.md` translating the uploaded plan into a complete, deterministic, proportionate technical specification covering Overview & architecture, 3-part `ART-XXX` Contracts (if applicable), worktree-safe `ARCH-NNN` tickets under `## Implementation Tickets` with non-overlapping `Owns:` globs and `### Execution Plan`, traceable Test Plan, Version, and Risks & Technical Decisions. IMPORTANT — CHUNKED WRITING (ANTI-TRUNCATION): If the spec exceeds ~15 KB, build it incrementally across bounded turns (`write` then `edit`/append) so you never hit output token limits. CRITICAL: Do NOT create `docs/specs/{version}.md` (product spec) — leave it absent so the Product Manager pipeline watcher recognizes this as a technical-spec PR and hands it directly to Software Architect.",
            f"3. COMMIT, PUSH & OPEN PR: Stage and commit `docs/specs/{version}-technical-spec.md` (and `docs/decisions.md` only if material technical decisions were added) on branch `{branch}`, push `git push -u origin {branch}`, and open a GitHub Pull Request targeting `{base_branch}` (`gh pr create --base {base_branch} --head {branch} --title \"{version}: Technical Spec — <concise summary>\" --body ...`).",
            "4. STOP CLEANLY: Do NOT write implementation code, do NOT run implementation tickets, and do NOT merge the PR. Once pushed and the PR is open, report the PR URL and stop.",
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
    """Ensure the generated technical spec is committed, pushed to origin, and has an open GitHub PR."""
    tech_spec = wt_path / "docs" / "specs" / f"{version}-technical-spec.md"
    if not tech_spec.is_file() or not tech_spec.read_text(encoding="utf-8", errors="replace").strip():
        return False, None, "", f"Software Architect did not create `docs/specs/{version}-technical-spec.md`."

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
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if len(text) > max_chars:
        return text[-max_chars:]
    return text


def get_plan_upload_status(
    project_id: str,
    project_dir: Path | None,
    orch_dir: Path | None,
) -> dict[str, Any]:
    defaults = _architect_plan_defaults(project_dir)
    suggested_version = _infer_next_plan_version(project_dir) if (project_dir and project_dir.is_dir()) else "v0.1.0"
    available = bool(project_dir and project_dir.is_dir() and (shutil.which("pi-profile") or shutil.which("pi")))

    with _PLAN_UPLOAD_LOCK:
        active = dict(_PLAN_UPLOAD_ACTIVE.get(project_id) or {})

    if active:
        pid = active.get("pid")
        if active.get("busy") and isinstance(pid, int) and pid > 0 and not srv_attr("pid_alive", pid_alive)(pid):
            # Keep active record until worker thread finalizes; only report non-busy if thread already cleared it
            pass
        run_view = {
            k: v
            for k, v in active.items()
            if k not in ("worktree", "pgid")
        }
        run_view["log_tail"] = _read_plan_log_tail(str(active.get("log_file") or ""))
        return {
            "project": project_id,
            "available": available,
            "suggested_version": suggested_version,
            "defaults": defaults,
            "busy": bool(active.get("busy")),
            "run": run_view,
        }

    disk = _read_plan_status_disk(orch_dir)
    if disk:
        run_view = dict(disk)
        if run_view.get("status") == "running":
            rpid = run_view.get("pid")
            if not (isinstance(rpid, int) and rpid > 0 and srv_attr("pid_alive", pid_alive)(rpid)):
                run_view["status"] = "stopped"
        run_view["log_tail"] = _read_plan_log_tail(str(run_view.get("log_file") or ""))
        return {
            "project": project_id,
            "available": available,
            "suggested_version": suggested_version,
            "defaults": defaults,
            "busy": run_view.get("status") == "running",
            "run": run_view,
        }

    return {
        "project": project_id,
        "available": available,
        "suggested_version": suggested_version,
        "defaults": defaults,
        "busy": False,
        "run": None,
    }


def start_plan_to_tech_spec(
    config: MonitorConfig | None,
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

    defaults = _architect_plan_defaults(project_dir)
    eff_provider = str(provider or "").strip() or defaults["provider"]
    eff_model = str(model or "").strip() or defaults["model"]
    eff_thinking = str(thinking or "").strip().lower() or defaults["thinking"]
    if eff_thinking not in VALID_THINKING_LEVELS:
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid thinking level '{eff_thinking}'."}

    pf = _find_architect_profile_json(project_dir)
    use_pi_profile = bool(shutil.which("pi-profile") and pf is not None)
    pi_bin = shutil.which("pi")
    if not use_pi_profile and not pi_bin:
        return HTTPStatus.BAD_REQUEST, {"error": "Neither `pi-profile` nor `pi` CLI was found in PATH."}

    with _PLAN_UPLOAD_LOCK:
        cur = _PLAN_UPLOAD_ACTIVE.get(project_id)
        if cur and cur.get("busy"):
            return HTTPStatus.CONFLICT, {
                "error": f"A plan-to-spec run for {cur.get('version') or 'this project'} is already in progress."
            }

        pdir = _plan_upload_dir(orch_dir)
        pdir.mkdir(parents=True, exist_ok=True)
        ts_id = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
        run_id = f"plan-{target_version}-{ts_id}-{secrets.token_hex(2)}"
        plan_path = pdir / f"{run_id}-{safe_name}"
        plan_path.write_text(raw_content, encoding="utf-8")
        log_path = pdir / f"{run_id}.log"
        now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        active_rec: dict[str, Any] = {
            "id": run_id,
            "busy": True,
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
        _write_plan_status_disk(
            orch_dir,
            {k: v for k, v in active_rec.items() if k not in ("busy", "worktree", "pgid")},
        )

    rendered_dir = orch_dir / "rendered-agents"
    rendered_doc = agent_registry.write_rendered_role_profile(
        "software-architect",
        project_dir,
        rendered_dir,
        agents_dir=srv_attr("_ACTIVE_AGENTS_DIR", state._ACTIVE_AGENTS_DIR),
        scan_roots=srv_attr("_ACTIVE_SCAN_ROOTS", state._ACTIVE_SCAN_ROOTS) or None,
    )
    doc_ref = str(rendered_doc) if rendered_doc else "agents/software-architect.md"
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
            "software-architect",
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
        cmd.extend(["--append-system-prompt", f"## Role Profile Instructions (software-architect)\n\n{instr}"])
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
                wt_path = _prepare_plan_spec_worktree(project_dir, target_version, branch, base_branch)
                with _PLAN_UPLOAD_LOCK:
                    active_rec["worktree"] = str(wt_path)
                lf.write(f"Worktree: {wt_path}\n\n")

                proc = subprocess.Popen(
                    cmd,
                    cwd=str(wt_path),
                    stdin=subprocess.DEVNULL,
                    stdout=lf,
                    stderr=subprocess.STDOUT,
                    env=env,
                    start_new_session=True,
                )
                with _PLAN_UPLOAD_LOCK:
                    active_rec["pid"] = proc.pid
                    try:
                        active_rec["pgid"] = os.getpgid(proc.pid)
                    except OSError:
                        active_rec["pgid"] = proc.pid

                try:
                    rc = proc.wait(timeout=PLAN_UPLOAD_TIMEOUT_SEC)
                except subprocess.TimeoutExpired:
                    srv_attr("_terminate_pgid_or_pid")(active_rec.get("pgid"), proc.pid)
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
                    was_stopped = active_rec.get("status") == "stopped"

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
                if active_rec.get("status") == "stopped":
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
                snapshot_disk = {k: v for k, v in active_rec.items() if k not in ("busy", "worktree", "pgid")}
            _write_plan_status_disk(orch_dir, snapshot_disk)
            _invalidate_project_cache(project_id=project_id, project_dir=project_dir, orch_dir=orch_dir)
            if final_status == "completed":
                with _PR_CACHE_LOCK:
                    srv_attr("_PR_CACHE", _PR_CACHE).clear()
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
    with _PLAN_UPLOAD_LOCK:
        cur = _PLAN_UPLOAD_ACTIVE.get(project_id)
        if not cur or not cur.get("busy"):
            return HTTPStatus.OK, get_plan_upload_status(project_id, project_dir, orch_dir)
        cur["status"] = "stopped"
        pid = cur.get("pid")
        pgid = cur.get("pgid")
    srv_attr("_terminate_pgid_or_pid")(pgid if isinstance(pgid, int) else None, pid if isinstance(pid, int) else None)
    return HTTPStatus.OK, get_plan_upload_status(project_id, project_dir, orch_dir)


