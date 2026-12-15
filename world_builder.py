#!/usr/bin/env python3
"""
World Builder Pipeline Engine for Agent Workflow Monitor.

A separate, manually triggered persistence-mode pipeline designed to run on a
clean released baseline (e.g. after v0.2.0 -> v0.2.1 -> v0.2.2 refinement) to
continuously expand world detail and asset vibrancy using:
  - A persistent Lead agent (`pi-profile world-builder`, openai-codex/gpt-6.3-astra)
  - Up to 8 worktree-isolated non-persistent worker sub-agents (cap of 8, managed
    by `world_builder_dispatch.py` with disjoint write leases)
  - A two-stage build timer (soft wrap-up at X - 10m, hard cutoff at X <= 60m)
  - Hard path allowlist/denylist scope enforcement on every merge & final diff
  - Serialized post-run UE5 import, deterministic validators (+ 1 bounded autofix),
    scoped code-reviewer, art-auditor, and opt-in performance-auditor
  - Structured logging (`run-state.json`, `events.jsonl`, `ledger.json`,
    `asset-delta.json`, `REPORT.md`, per-agent transcripts, and previews)

Python 3 standard library only.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import fnmatch
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

APP_DIR = Path(__file__).resolve().parent
DISPATCHER_SCRIPT = APP_DIR / "world_builder_dispatch.py"

MIN_DURATION_SEC = 300
MAX_DURATION_SEC = 3600
DEFAULT_DURATION_SEC = 3600
MIN_WORKERS_CAP = 1
MAX_WORKERS_CAP = 8
DEFAULT_WORKERS_CAP = 8
DEFAULT_BLENDER_SEMAPHORE = 4
DEFAULT_LEAD_PROVIDER = "openai-codex"
DEFAULT_LEAD_MODEL = "gpt-6.3-astra"
DEFAULT_LEAD_THINKING = "high"
MAX_LEAD_AUTO_RESUMES = 3

SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$")
DEV_BRANCH_RE = re.compile(r"^v\d+\.\d+\.\d+(?:[-.][0-9A-Za-z]+)*-(?:spec|impl)\b")
PREVIEW_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
CODE_REVIEW_EXTS = {".py", ".sh", ".json", ".ps1", ".yaml", ".yml"}

# Default scope & validator preset for The Winds of Murim / UE5 city repos
TWOM_ALLOW_PATHS = [
    "ArtSource/",
    "Staging/",
    "Content/Environment/",
    "Content/Data/",
    "tools/dcc/",
    "tools/city/",
    "tools/art/",
    "tools/terrain/",
    "tools/ue_import/",
    "Saved/Previews/",
    "VERSION",
]

TWOM_DENY_PATHS = [
    "Source/",
    "Config/",
    "quality-gates/",
    "docs/specs/",
    "docs/decisions.md",
    "tests/playtest/baselines/",
    "tools/orchestrator/",
    "TheWindsOfMurim.uproject",
    ".github/",
]

GENERIC_ALLOW_PATHS = [
    "ArtSource/",
    "Staging/",
    "Assets/",
    "Content/",
    "assets/",
    "content/",
    "world/",
    "levels/",
    "maps/",
    "Saved/Previews/",
    "VERSION",
]

GENERIC_DENY_PATHS = [
    "Source/",
    "src/",
    "Config/",
    "config/",
    "quality-gates/",
    "docs/specs/",
    "docs/decisions.md",
    "tools/orchestrator/",
    ".github/",
]


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def utc_now_iso() -> str:
    return utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return dt.datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_json_safe(path: Path, default: Any = None) -> Any:
    try:
        if not path.is_file():
            return default
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return default


def append_event(run_dir: Path, event_type: str, message: str = "", **details: Any) -> Dict[str, Any]:
    events_path = run_dir / "events.jsonl"
    events_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = run_dir / ".events.lock"
    entry: Dict[str, Any] = {
        "ts": utc_now_iso(),
        "type": event_type,
        "message": message,
    }
    if details:
        entry["details"] = details
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    with open(lock_path, "a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            with open(events_path, "a", encoding="utf-8") as efh:
                efh.write(line)
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
    return entry


def read_events(run_dir: Path, limit: int = 200) -> List[Dict[str, Any]]:
    events_path = run_dir / "events.jsonl"
    if not events_path.is_file():
        return []
    out: List[Dict[str, Any]] = []
    try:
        lines = events_path.read_text(encoding="utf-8", errors="replace").splitlines()
        for raw in lines[-max(1, limit):]:
            raw = raw.strip()
            if not raw:
                continue
            try:
                out.append(json.loads(raw))
            except json.JSONDecodeError:
                continue
    except OSError:
        return []
    return out


def compute_two_stage_timings(duration_sec: int) -> Tuple[int, int, int]:
    """
    Clamp duration to [MIN_DURATION_SEC, MAX_DURATION_SEC] (max 1 hour) and
    return (hard_duration_sec, soft_duration_sec, grace_sec).
    For 60m (3600s): soft = 50m (3000s), grace = 10m (600s), hard = 60m (3600s).
    """
    hard_sec = max(MIN_DURATION_SEC, min(MAX_DURATION_SEC, int(duration_sec)))
    grace_sec = min(600, max(60, int(round(hard_sec * 0.2))))
    if hard_sec == 3600:
        grace_sec = 600
    soft_sec = max(60, hard_sec - grace_sec)
    return hard_sec, soft_sec, hard_sec - soft_sec


def normalize_rel_path(path_str: str) -> Optional[str]:
    """Normalize a repo-relative path; return None if unsafe (absolute or traversal)."""
    if not path_str:
        return None
    cleaned = path_str.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/") or re.match(r"^[A-Za-z]:/", cleaned):
        return None
    parts = [p for p in cleaned.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def path_matches_rule(norm_path: str, rule: str) -> bool:
    """Match a normalized repo-relative path against a directory prefix, exact path, or glob."""
    raw = rule.replace("\\", "/").strip()
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw:
        return False
    if raw.endswith("/"):
        prefix = raw.rstrip("/")
        return norm_path == prefix or norm_path.startswith(prefix + "/")
    if any(ch in raw for ch in ("*", "?", "[")):
        return fnmatch.fnmatch(norm_path, raw) or fnmatch.fnmatch(norm_path + "/", raw)
    return norm_path == raw or norm_path.startswith(raw + "/")


def check_scope_paths(
    changed_paths: Sequence[str],
    allow_paths: Sequence[str],
    deny_paths: Sequence[str],
) -> Dict[str, Any]:
    """
    Validate changed paths against hard allowlist/denylist rules.
    Denylist always takes precedence over allowlist.
    """
    allowed: List[str] = []
    violations: List[Dict[str, str]] = []
    seen = set()
    for raw in changed_paths:
        norm = normalize_rel_path(raw)
        if norm is None:
            violations.append({"path": str(raw), "reason": "unsafe_or_non_relative_path"})
            continue
        if norm in seen:
            continue
        seen.add(norm)
        denied_rule = next((r for r in deny_paths if path_matches_rule(norm, r)), None)
        if denied_rule is not None:
            violations.append({"path": norm, "reason": f"denied_by:{denied_rule}"})
            continue
        if allow_paths:
            matched_allow = any(path_matches_rule(norm, r) for r in allow_paths)
            if not matched_allow:
                violations.append({"path": norm, "reason": "outside_allowlist"})
                continue
        allowed.append(norm)
    return {
        "ok": len(violations) == 0,
        "allowed": allowed,
        "violations": violations,
    }


def _run_git(cwd: Path, args: Sequence[str], timeout: int = 30) -> Tuple[int, str, str]:
    env = os.environ.copy()
    env.setdefault("GIT_OPTIONAL_LOCKS", "0")
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)


def _is_twom_like_repo(project_dir: Path) -> bool:
    return (
        (project_dir / "tools" / "city" / "build_layout.py").is_file()
        or (project_dir / "TheWindsOfMurim.uproject").is_file()
        or ((project_dir / "tools" / "ue_import" / "run_ue_steps.py").is_file() and (project_dir / "Staging").is_dir())
    )


def _python_bin_for_repo(project_dir: Path) -> str:
    venv_py = project_dir / ".venv" / "bin" / "python"
    if venv_py.is_file():
        return str(venv_py)
    return sys.executable or "python3"


def load_world_builder_config(project_dir: Path) -> Dict[str, Any]:
    """
    Load per-repo `.pi/world-builder.json` if present, merged over smart repo defaults.
    """
    twom = _is_twom_like_repo(project_dir)
    py_bin = _python_bin_for_repo(project_dir)
    default_validators: List[Dict[str, Any]] = []
    ue_import_cmd: Optional[List[str]] = None
    perf_profile_cmd: Optional[List[str]] = None

    if twom:
        if (project_dir / "tools" / "city" / "build_layout.py").is_file():
            default_validators.append(
                {"name": "city-layout", "cmd": [py_bin, "tools/city/build_layout.py", "--check"]}
            )
        if (project_dir / "tools" / "city" / "shuangjin_v3_validate.py").is_file():
            default_validators.append(
                {"name": "city-v3-validate", "cmd": [py_bin, "tools/city/shuangjin_v3_validate.py"]}
            )
        if (project_dir / "tools" / "art" / "lint_art.py").is_file():
            default_validators.append(
                {"name": "lint-art", "cmd": [py_bin, "tools/art/lint_art.py"]}
            )
        if (project_dir / "quality-gates" / "run_gates.py").is_file():
            default_validators.append(
                {
                    "name": "quality-gates",
                    "cmd": [
                        py_bin,
                        "quality-gates/run_gates.py",
                        "art-inventory",
                        "art-quality",
                        "security-privacy",
                        "code-quality",
                        "correctness-maintainability",
                    ],
                }
            )
        if (project_dir / "tools" / "ue_import" / "run_ue_steps.py").is_file():
            ue_import_cmd = [py_bin, "tools/ue_import/run_ue_steps.py"]
        if (project_dir / "tools" / "perf" / "run_perf_profile.py").is_file():
            perf_profile_cmd = [py_bin, "tools/perf/run_perf_profile.py", "--run-playtest"]

    cfg: Dict[str, Any] = {
        "preset": "the-winds-of-murim" if twom else "generic",
        "base_branch": "main",
        "max_workers_cap": DEFAULT_WORKERS_CAP,
        "blender_max_concurrent": DEFAULT_BLENDER_SEMAPHORE,
        "provider": DEFAULT_LEAD_PROVIDER,
        "model": DEFAULT_LEAD_MODEL,
        "thinking": DEFAULT_LEAD_THINKING,
        "allow_paths": list(TWOM_ALLOW_PATHS if twom else GENERIC_ALLOW_PATHS),
        "deny_paths": list(TWOM_DENY_PATHS if twom else GENERIC_DENY_PATHS),
        "ue_import_cmd": ue_import_cmd,
        "validators": default_validators,
        "perf_profile_cmd": perf_profile_cmd,
        "preview_dirs": ["Saved/Previews"],
        "config_source": "auto-detected",
    }

    cfg_file = project_dir / ".pi" / "world-builder.json"
    user_cfg = read_json_safe(cfg_file)
    if isinstance(user_cfg, dict):
        for key in (
            "base_branch",
            "max_workers_cap",
            "blender_max_concurrent",
            "provider",
            "model",
            "thinking",
            "allow_paths",
            "deny_paths",
            "ue_import_cmd",
            "validators",
            "perf_profile_cmd",
            "preview_dirs",
        ):
            if key in user_cfg and user_cfg[key] is not None:
                cfg[key] = user_cfg[key]
        cfg["config_source"] = str(cfg_file.relative_to(project_dir))

    # Enforce hard worker cap [1, 8]
    cfg["max_workers_cap"] = max(MIN_WORKERS_CAP, min(MAX_WORKERS_CAP, int(cfg.get("max_workers_cap", DEFAULT_WORKERS_CAP))))
    cfg["blender_max_concurrent"] = max(1, min(8, int(cfg.get("blender_max_concurrent", DEFAULT_BLENDER_SEMAPHORE))))
    return cfg


def _parse_semver_tuple(text: str) -> Optional[Tuple[int, int, int, str]]:
    m = SEMVER_RE.match((text or "").strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4) or "")


def compute_next_persistence_tag(project_dir: Path, base_branch: str = "main") -> Dict[str, Any]:
    """
    Resolve the highest released semantic version from:
      - `VERSION` file on `base_branch` (fallback HEAD / working tree)
      - Git tags matching `vX.Y.Z`
    Increment patch (e.g. v0.2.2 -> v0.2.3-persistence) and auto-suffix
    `.2`, `.3` if that tag/branch already exists.
    """
    candidates: List[Tuple[int, int, int]] = []

    # 1. VERSION file on base_branch
    rc, out, _ = _run_git(project_dir, ["show", f"{base_branch}:VERSION"])
    if rc != 0:
        rc, out, _ = _run_git(project_dir, ["show", "HEAD:VERSION"])
    if rc == 0 and out.strip():
        parsed = _parse_semver_tuple(out.strip())
        if parsed:
            candidates.append((parsed[0], parsed[1], parsed[2]))
    elif (project_dir / "VERSION").is_file():
        parsed = _parse_semver_tuple((project_dir / "VERSION").read_text(encoding="utf-8", errors="replace").strip())
        if parsed:
            candidates.append((parsed[0], parsed[1], parsed[2]))

    # 2. Existing git tags
    rc, tag_out, _ = _run_git(project_dir, ["tag", "-l", "v*"])
    existing_tags = set()
    if rc == 0:
        for line in tag_out.splitlines():
            t = line.strip()
            if not t:
                continue
            existing_tags.add(t)
            parsed = _parse_semver_tuple(t)
            if parsed and not parsed[3]:
                candidates.append((parsed[0], parsed[1], parsed[2]))

    # 3. Existing branches (local + remote) to avoid collisions
    existing_refs = set(existing_tags)
    rc, br_out, _ = _run_git(project_dir, ["for-each-ref", "--format=%(refname:short)", "refs/heads", "refs/remotes"])
    if rc == 0:
        for line in br_out.splitlines():
            ref = line.strip()
            if not ref:
                continue
            existing_refs.add(ref)
            if "/" in ref:
                existing_refs.add(ref.split("/", 1)[1])

    if candidates:
        maj, minor, patch = max(candidates)
        base_ver = f"v{maj}.{minor}.{patch}"
        next_base = f"v{maj}.{minor}.{patch + 1}-persistence"
    else:
        base_ver = "v0.0.0"
        next_base = "v0.0.1-persistence"

    tag = next_base
    suffix_num = 1
    while tag in existing_refs:
        suffix_num += 1
        tag = f"{next_base}.{suffix_num}"

    return {
        "base_version": base_ver,
        "next_tag": tag,
        "next_version_file": tag[1:] if tag.startswith("v") else tag,
        "repeat_index": suffix_num,
    }


def _resolve_base_branch(project_dir: Path, preferred: str = "main") -> Tuple[str, str]:
    """Return (resolved_branch_name, commit_sha) or ('', '')."""
    for candidate in (preferred, "main", "master", "HEAD"):
        rc, sha, _ = _run_git(project_dir, ["rev-parse", "--verify", f"{candidate}^{{commit}}"])
        if rc == 0 and sha.strip():
            return candidate, sha.strip()
    return "", ""


def check_world_builder_guard(
    project_dir: Path,
    orch_dir: Path,
    *,
    active_wb_run: Optional[Dict[str, Any]] = None,
    release_pipeline_active: bool = False,
    open_dev_prs: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Evaluate whether World Builder is allowed to launch on this repository.
    World Builder never runs while a version is in development unless the user
    explicitly checks Override Guard (hard mutual-exclusion locks are never overridable).
    """
    cfg = load_world_builder_config(project_dir)
    base_branch, base_sha = _resolve_base_branch(project_dir, cfg.get("base_branch", "main"))
    ver_info = compute_next_persistence_tag(project_dir, base_branch or "main")

    hard_blocks: List[str] = []
    soft_blocks: List[str] = []

    if active_wb_run and active_wb_run.get("status") == "running":
        hard_blocks.append(f"World Builder run {active_wb_run.get('run_id')} is already active on this repository.")

    if release_pipeline_active:
        hard_blocks.append("Release Pipeline is currently active on this repository (mutual exclusion enforced).")

    if not base_sha:
        hard_blocks.append("Repository has no valid base commit on main/master/HEAD.")

    # Check open spec/impl PRs
    dev_prs = []
    for pr in open_dev_prs or []:
        head_ref = str(pr.get("headRefName") or pr.get("branch") or "")
        if DEV_BRANCH_RE.match(head_ref):
            dev_prs.append(f"#{pr.get('number', '?')} ({head_ref})")
    if dev_prs:
        soft_blocks.append(f"Open in-development PR(s) detected: {', '.join(dev_prs)}.")

    # Check current checkout branch & working tree cleanliness
    rc, cur_br, _ = _run_git(project_dir, ["rev-parse", "--abbrev-ref", "HEAD"])
    current_branch = cur_br.strip() if rc == 0 else ""
    if current_branch and DEV_BRANCH_RE.match(current_branch):
        soft_blocks.append(f"Main checkout is currently on development branch '{current_branch}' (expected clean '{base_branch}').")

    rc, st_out, _ = _run_git(project_dir, ["status", "--porcelain"])
    dirty_lines = [ln for ln in st_out.splitlines() if ln.strip()] if rc == 0 else []
    if dirty_lines:
        soft_blocks.append(f"Main checkout has {len(dirty_lines)} uncommitted change(s).")

    return {
        "allowed": len(hard_blocks) == 0 and len(soft_blocks) == 0,
        "can_override": len(hard_blocks) == 0 and len(soft_blocks) > 0,
        "hard_blocks": hard_blocks,
        "soft_blocks": soft_blocks,
        "reasons": hard_blocks + soft_blocks,
        "base_branch": base_branch,
        "base_sha": base_sha,
        "current_branch": current_branch,
        **ver_info,
    }


def _clean_pi_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = os.environ.copy()
    for var in (
        "PI_SESSION_FILE",
        "PI_SESSION_ID",
        "PI_PROVIDER",
        "PI_MODEL",
        "PI_REASONING_LEVEL",
        "PI_CODING_AGENT",
        "AI_AGENT",
        "PI_SUB_AGENT_DEPTH",
        "OPENAI_CODEX_EFFORT_MODE",
        "OPENAI_CODEX_PERSISTENT_SECONDS",
        "OPENAI_CODEX_PERSISTENT_DEADLINE_ISO",
    ):
        env.pop(var, None)
    agent_dir = env.get("PI_CODING_AGENT_DIR", "")
    if ".pi-profile-switch/instances/" in agent_dir:
        env.pop("PI_CODING_AGENT_DIR", None)
    if "PATH" in env:
        parts = [p for p in env["PATH"].split(os.pathsep) if ".pi-profile-switch/instances/" not in p]
        env["PATH"] = os.pathsep.join(parts)
    if extra:
        env.update({k: str(v) for k, v in extra.items() if v is not None})
    return env


def _find_profile_json(project_dir: Path, role: str) -> Optional[Path]:
    local = project_dir / ".pi" / "profiles" / f"{role}.json"
    if local.is_file():
        return local
    switch_dir = Path(os.environ.get("PI_PROFILE_SWITCH_DIR", str(Path.home() / ".pi-profile-switch")))
    glob = switch_dir / "profiles" / f"{role}.json"
    if glob.is_file():
        return glob
    return None


def _build_pi_command(
    project_dir: Path,
    role: str,
    prompt: str,
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    thinking: Optional[str] = None,
    session_file: Optional[Path] = None,
    no_mcp: bool = False,
    exclude_subagent: bool = True,
) -> List[str]:
    pi_profile = shutil.which("pi-profile")
    profile_json = _find_profile_json(project_dir, role)
    args: List[str] = ["-p", "--approve"]
    if session_file is not None:
        args.extend(["--session", str(session_file)])
    else:
        args.append("--no-session")
    if provider and model:
        args.extend(["--provider", provider, "--model", model])
    elif model:
        args.extend(["--model", model])
    if thinking:
        args.extend(["--thinking", thinking])
    if no_mcp:
        args.append("--no-mcp")
    if exclude_subagent:
        args.extend(["--exclude-tools", "subagent"])
    args.append(prompt)

    if pi_profile and profile_json is not None:
        return [pi_profile, role, "--", *args]
    pi_bin = shutil.which("pi") or "pi"
    return [pi_bin, *args]


def _terminate_proc_group(proc: Optional[subprocess.Popen], grace: float = 5.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (OSError, ProcessLookupError):
        try:
            proc.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.2)
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            proc.kill()
        except OSError:
            pass


def _categorize_asset_path(rel_path: str) -> str:
    low = rel_path.lower()
    if low.startswith("staging/meshes/") or low.endswith((".fbx", ".glb", ".gltf", ".blend")):
        return "meshes_3d"
    if low.startswith("content/data/") or low.startswith("staging/city/"):
        return "city_data"
    if low.startswith("tools/dcc/"):
        return "dcc_generators"
    if low.startswith("tools/city/") or low.startswith("tools/terrain/"):
        return "city_terrain_tools"
    if low.startswith("tools/ue_import/"):
        return "ue_import_tools"
    if low.startswith("content/environment/") or low.endswith((".uasset", ".umap")):
        return "ue_assets"
    if low.startswith("artsource/") or low.startswith("staging/textures/") or low.endswith((".png", ".tga", ".exr")):
        return "textures_2d"
    if low.startswith("saved/previews/"):
        return "previews"
    return "other"


def compute_asset_delta(worktree_dir: Path, base_sha: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Compute file changes, category breakdowns, commit log, and scope verdict."""
    rc, status_out, _ = _run_git(worktree_dir, ["diff", "--name-status", f"{base_sha}..HEAD"])
    added: List[str] = []
    modified: List[str] = []
    deleted: List[str] = []
    all_changed: List[str] = []
    by_category: Dict[str, Dict[str, int]] = {}

    if rc == 0:
        for line in status_out.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            code = parts[0].strip()
            path = parts[-1].strip()
            if not path:
                continue
            all_changed.append(path)
            cat = _categorize_asset_path(path)
            bucket = by_category.setdefault(cat, {"added": 0, "modified": 0, "deleted": 0})
            if code.startswith("A"):
                added.append(path)
                bucket["added"] += 1
            elif code.startswith("D"):
                deleted.append(path)
                bucket["deleted"] += 1
            else:
                modified.append(path)
                bucket["modified"] += 1

    scope = check_scope_paths(all_changed, cfg.get("allow_paths", []), cfg.get("deny_paths", []))

    rc_log, log_out, _ = _run_git(
        worktree_dir,
        ["log", "--no-merges", "--format=%H|%cI|%s", f"{base_sha}..HEAD"],
    )
    commits: List[Dict[str, str]] = []
    if rc_log == 0:
        for line in log_out.splitlines():
            bits = line.split("|", 2)
            if len(bits) == 3:
                commits.append({"sha": bits[0], "ts": bits[1], "subject": bits[2]})

    rc_stat, shortstat, _ = _run_git(worktree_dir, ["diff", "--shortstat", f"{base_sha}..HEAD"])

    return {
        "generated_at": utc_now_iso(),
        "base_sha": base_sha,
        "head_sha": _run_git(worktree_dir, ["rev-parse", "HEAD"])[1].strip(),
        "total_changed": len(all_changed),
        "added_count": len(added),
        "modified_count": len(modified),
        "deleted_count": len(deleted),
        "shortstat": shortstat.strip() if rc_stat == 0 else "",
        "by_category": by_category,
        "added": added[:300],
        "modified": modified[:300],
        "deleted": deleted[:300],
        "commits": commits[:200],
        "scope": scope,
    }


def collect_worktree_previews(worktree_dir: Path, preview_dirs: Sequence[str], limit: int = 80) -> List[Dict[str, Any]]:
    previews: List[Dict[str, Any]] = []
    if not worktree_dir.is_dir():
        return previews
    for rel_dir in preview_dirs:
        norm_dir = normalize_rel_path(rel_dir)
        if not norm_dir:
            continue
        root = worktree_dir / norm_dir
        if not root.is_dir():
            continue
        for p in sorted(root.rglob("*"), key=lambda x: x.stat().st_mtime if x.is_file() else 0, reverse=True):
            if not p.is_file() or p.suffix.lower() not in PREVIEW_EXTS:
                continue
            try:
                rel = p.relative_to(worktree_dir).as_posix()
                st = p.stat()
            except OSError:
                continue
            previews.append(
                {
                    "path": rel,
                    "name": p.name,
                    "size_bytes": st.st_size,
                    "mtime": dt.datetime.fromtimestamp(st.st_mtime, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            )
            if len(previews) >= limit:
                return previews
    return previews


def render_report_markdown(
    state: Dict[str, Any],
    asset_delta: Dict[str, Any],
    previews: Sequence[Dict[str, Any]],
) -> str:
    lines: List[str] = []
    lines.append(f"# World Builder Run Report — `{state.get('tag')}`")
    lines.append("")
    lines.append(f"- **Run ID:** `{state.get('run_id')}`")
    lines.append(f"- **Status / Phase:** `{state.get('status')}` (`{state.get('phase')}`)")
    lines.append(f"- **Base:** `{state.get('base_branch')}` @ `{state.get('base_version')}` (`{str(state.get('base_sha', ''))[:10]}`)")
    lines.append(f"- **Branch / Local Tag:** `{state.get('branch')}` (tag created: `{bool(state.get('local_tag_created'))}`)")
    lines.append(f"- **Worktree:** `{state.get('worktree_path')}`")
    lines.append(f"- **Timer Budget:** `{state.get('duration_sec', 0) // 60}m` hard / `{state.get('soft_duration_sec', 0) // 60}m` soft wrap-up")
    lines.append(f"- **Worker Cap:** up to `{state.get('max_workers', DEFAULT_WORKERS_CAP)}` concurrent isolated worktree workers")
    if state.get("focus_brief"):
        lines.append(f"- **Focus Brief:** {state.get('focus_brief')}")
    lines.append("")

    # Scope verdict
    scope = asset_delta.get("scope") or {}
    scope_ok = bool(scope.get("ok", True))
    lines.append("## Scope & Diff Audit")
    lines.append(f"- **Scope Verdict:** {'PASS' if scope_ok else 'FAIL'}")
    lines.append(
        f"- **Files Changed:** `{asset_delta.get('total_changed', 0)}` "
        f"(+{asset_delta.get('added_count', 0)} added, ~{asset_delta.get('modified_count', 0)} modified, -{asset_delta.get('deleted_count', 0)} deleted)"
    )
    if asset_delta.get("shortstat"):
        lines.append(f"- **Diff Stat:** `{asset_delta['shortstat']}`")
    violations = scope.get("violations") or []
    if violations:
        lines.append("")
        lines.append("### Scope Violations")
        for v in violations:
            lines.append(f"- `{v.get('path')}` — `{v.get('reason')}`")
    lines.append("")

    # Asset delta by category
    by_cat = asset_delta.get("by_category") or {}
    if by_cat:
        lines.append("## Asset & Detail Breakdown")
        lines.append("| Category | Added | Modified | Deleted |")
        lines.append("| --- | ---: | ---: | ---: |")
        for cat, counts in sorted(by_cat.items()):
            lines.append(f"| `{cat}` | {counts.get('added', 0)} | {counts.get('modified', 0)} | {counts.get('deleted', 0)} |")
        lines.append("")

    # Workers summary
    workers = state.get("workers") or {}
    if workers:
        lines.append(f"## Worker Sub-Agents ({len(workers)} spawned, cap {state.get('max_workers', DEFAULT_WORKERS_CAP)})")
        lines.append("| Worker ID | Status | Title | Leases |")
        lines.append("| --- | --- | --- | --- |")
        for wid, w in sorted(workers.items()):
            leases = ", ".join(w.get("leases") or [])
            lines.append(f"| `{wid}` | `{w.get('status')}` | {w.get('title', '')} | `{leases}` |")
        lines.append("")

    # Post-run audits
    audits = state.get("audits") or {}
    if audits:
        lines.append("## Post-Run Audits")
        lines.append("| Stage | Status | Summary |")
        lines.append("| --- | --- | --- |")
        for stage_key in ("scope_diff", "ue_import", "validators", "autofix", "code_review", "art_audit", "perf_audit"):
            if stage_key not in audits:
                continue
            a = audits[stage_key]
            lines.append(f"| `{stage_key}` | `{a.get('status', 'pending')}` | {a.get('summary', '')} |")
        lines.append("")

    # Commits
    commits = asset_delta.get("commits") or []
    if commits:
        lines.append(f"## Checkpoint Commits ({len(commits)})")
        for c in commits[:40]:
            lines.append(f"- `{c['sha'][:8]}` {c['subject']}")
        lines.append("")

    # Previews
    if previews:
        lines.append(f"## Visual Previews ({len(previews)})")
        for p in previews[:30]:
            lines.append(f"- `{p['path']}`")
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def world_builder_root(orch_dir: Path) -> Path:
    return orch_dir / "world-builder"


def list_world_builder_runs(orch_dir: Path, limit: int = 25) -> List[Dict[str, Any]]:
    root = world_builder_root(orch_dir)
    if not root.is_dir():
        return []
    runs: List[Dict[str, Any]] = []
    for entry in root.iterdir():
        if not entry.is_dir():
            continue
        st = read_json_safe(entry / "run-state.json")
        if isinstance(st, dict) and st.get("run_id"):
            runs.append(st)
    runs.sort(key=lambda r: str(r.get("started_at") or ""), reverse=True)
    return runs[:limit]


def load_world_builder_run(orch_dir: Path, run_id: str) -> Optional[Dict[str, Any]]:
    if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id:
        return None
    st = read_json_safe(world_builder_root(orch_dir) / run_id / "run-state.json")
    return st if isinstance(st, dict) else None


class WorldBuilderManager:
    """
    Controls World Builder runs across all monitored repositories:
      - At most 1 active World Builder run per project
      - Two-stage build timer (soft wrap-up -> hard cutoff)
      - Lead auto-resume on unexpected crash while budget remains
      - Serialized UE5 import lock across runs
      - 6-stage post-run audit pipeline + local tagging + Draft PR + cleanup
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._ue_lock = threading.Lock()
        self._active: Dict[str, Dict[str, Any]] = {}  # project_key -> runtime handle

    def _project_key(self, project_dir: Path) -> str:
        try:
            return str(project_dir.resolve())
        except OSError:
            return str(project_dir)

    def get_active_run(self, project_dir: Path) -> Optional[Dict[str, Any]]:
        key = self._project_key(project_dir)
        with self._lock:
            handle = self._active.get(key)
            if not handle:
                return None
            run_dir = handle["run_dir"]
        st = read_json_safe(run_dir / "run-state.json")
        if isinstance(st, dict) and st.get("status") == "running":
            return st
        return None

    def is_running(self, project_dir: Path) -> bool:
        return self.get_active_run(project_dir) is not None

    def _save_state(self, run_dir: Path, state: Dict[str, Any]) -> None:
        state["updated_at"] = utc_now_iso()
        atomic_write_json(run_dir / "run-state.json", state)

    def _sync_workers_from_ledger(self, run_dir: Path, state: Dict[str, Any]) -> None:
        ledger = read_json_safe(run_dir / "ledger.json")
        if isinstance(ledger, dict) and isinstance(ledger.get("workers"), dict):
            state["workers"] = ledger["workers"]
        if isinstance(ledger, dict) and isinstance(ledger.get("scope_violations"), list):
            state["scope_violations"] = ledger["scope_violations"]

    def start_run(
        self,
        project_dir: Path,
        orch_dir: Path,
        *,
        duration_sec: int = DEFAULT_DURATION_SEC,
        max_workers: int = DEFAULT_WORKERS_CAP,
        focus_brief: str = "",
        include_perf_audit: bool = False,
        override_guard: bool = False,
        release_pipeline_active: bool = False,
        open_dev_prs: Optional[Sequence[Dict[str, Any]]] = None,
        dry_run_runner: Optional[Callable[[Path, Dict[str, Any]], int]] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        key = self._project_key(project_dir)
        with self._lock:
            active_state = self.get_active_run(project_dir)
            guard = check_world_builder_guard(
                project_dir,
                orch_dir,
                active_wb_run=active_state,
                release_pipeline_active=release_pipeline_active,
                open_dev_prs=open_dev_prs,
            )
            if guard["hard_blocks"]:
                return 409, {"ok": False, "error": " ".join(guard["hard_blocks"]), "guard": guard}
            if guard["soft_blocks"] and not override_guard:
                return 409, {
                    "ok": False,
                    "error": "Launch blocked by in-development guard. Check Override Guard to force.",
                    "guard": guard,
                }

            cfg = load_world_builder_config(project_dir)
            hard_sec, soft_sec, grace_sec = compute_two_stage_timings(duration_sec)
            cap = max(MIN_WORKERS_CAP, min(cfg["max_workers_cap"], int(max_workers)))

            ts_slug = utc_now().strftime("%Y%m%d-%H%M%S")
            tag = guard["next_tag"]
            run_id = f"{tag}-{ts_slug}"
            run_dir = world_builder_root(orch_dir) / run_id
            (run_dir / "workers").mkdir(parents=True, exist_ok=True)
            (run_dir / "audits").mkdir(parents=True, exist_ok=True)
            (run_dir / "blender-sem").mkdir(parents=True, exist_ok=True)

            # Isolated integration worktree as sibling of project_dir
            safe_proj = re.sub(r"[^A-Za-z0-9._-]+", "-", project_dir.name).strip("-") or "repo"
            worktree_dir = project_dir.parent / f"wb-{safe_proj}-{tag}"
            if worktree_dir.exists():
                worktree_dir = project_dir.parent / f"wb-{safe_proj}-{run_id}"

            rc, out, err = _run_git(
                project_dir,
                ["worktree", "add", "-b", tag, str(worktree_dir), guard["base_sha"]],
                timeout=60,
            )
            if rc != 0:
                return 500, {
                    "ok": False,
                    "error": f"Failed to create isolated World Builder worktree: {(err or out).strip()}",
                }

            # Bump VERSION on the isolated branch so the persistence build identifies itself
            ver_text = guard["next_version_file"]
            try:
                (worktree_dir / "VERSION").write_text(ver_text + "\n", encoding="utf-8")
                _run_git(worktree_dir, ["add", "VERSION"])
                _run_git(
                    worktree_dir,
                    ["commit", "-m", f"chore(world-builder): initialize {tag} baseline"],
                )
            except OSError:
                pass

            now_dt = utc_now()
            soft_dt = now_dt + dt.timedelta(seconds=soft_sec)
            hard_dt = now_dt + dt.timedelta(seconds=hard_sec)

            state: Dict[str, Any] = {
                "run_id": run_id,
                "project_dir": str(project_dir),
                "orch_dir": str(orch_dir),
                "run_dir": str(run_dir),
                "tag": tag,
                "branch": tag,
                "base_branch": guard["base_branch"],
                "base_version": guard["base_version"],
                "base_sha": guard["base_sha"],
                "worktree_path": str(worktree_dir),
                "worktree_exists": True,
                "status": "running",
                "phase": "starting",
                "started_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "updated_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "ended_at": None,
                "duration_sec": hard_sec,
                "soft_duration_sec": soft_sec,
                "grace_sec": grace_sec,
                "soft_deadline_at": soft_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "hard_deadline_at": hard_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "max_workers": cap,
                "blender_max_concurrent": cfg["blender_max_concurrent"],
                "provider": cfg["provider"],
                "model": cfg["model"],
                "thinking": cfg["thinking"],
                "focus_brief": (focus_brief or "").strip(),
                "include_perf_audit": bool(include_perf_audit),
                "override_guard": bool(override_guard),
                "wrapping_up": False,
                "hard_stopped": False,
                "skip_audits": False,
                "lead_resumes": 0,
                "workers": {},
                "scope_violations": [],
                "audits": {
                    "scope_diff": {"status": "pending", "summary": ""},
                    "ue_import": {"status": "pending", "summary": ""},
                    "validators": {"status": "pending", "summary": ""},
                    "autofix": {"status": "pending", "summary": ""},
                    "code_review": {"status": "pending", "summary": ""},
                    "art_audit": {"status": "pending", "summary": ""},
                    "perf_audit": {
                        "status": "pending" if include_perf_audit else "skipped",
                        "summary": "" if include_perf_audit else "Not enabled at launch",
                    },
                },
                "local_tag_created": False,
                "draft_pr_url": None,
                "error": None,
            }

            atomic_write_json(run_dir / "config.json", cfg)
            atomic_write_json(
                run_dir / "ledger.json",
                {
                    "run_id": run_id,
                    "tag": tag,
                    "max_workers": cap,
                    "created_at": state["started_at"],
                    "notes": [],
                    "workers": {},
                    "active_leases": {},
                    "scope_violations": [],
                },
            )
            self._save_state(run_dir, state)
            append_event(
                run_dir,
                "run_started",
                f"Started World Builder {tag} ({hard_sec // 60}m hard / {soft_sec // 60}m soft, cap {cap} workers)",
                base_version=guard["base_version"],
                base_sha=guard["base_sha"],
                max_workers=cap,
                include_perf_audit=bool(include_perf_audit),
            )

            stop_event = threading.Event()
            wrap_event = threading.Event()
            handle: Dict[str, Any] = {
                "run_id": run_id,
                "run_dir": run_dir,
                "worktree_dir": worktree_dir,
                "project_dir": project_dir,
                "stop_event": stop_event,
                "wrap_event": wrap_event,
                "lead_proc": None,
                "skip_audits": False,
            }
            self._active[key] = handle

            thread = threading.Thread(
                target=self._run_lifecycle,
                args=(key, handle, state, cfg, dry_run_runner),
                daemon=True,
                name=f"world-builder-{run_id}",
            )
            handle["thread"] = thread
            thread.start()

            return 200, {"ok": True, "run": state}

    def trigger_wrap_up(self, project_dir: Path) -> Tuple[int, Dict[str, Any]]:
        key = self._project_key(project_dir)
        with self._lock:
            handle = self._active.get(key)
            if not handle:
                return 404, {"ok": False, "error": "No active World Builder run for this project."}
            run_dir: Path = handle["run_dir"]
            handle["wrap_event"].set()
            try:
                (run_dir / "wrap-up.signal").write_text(utc_now_iso() + "\n", encoding="utf-8")
            except OSError:
                pass
            st = read_json_safe(run_dir / "run-state.json") or {}
            if st:
                st["wrapping_up"] = True
                if st.get("phase") == "building":
                    st["phase"] = "wrapping_up"
                self._save_state(run_dir, st)
            append_event(run_dir, "soft_wrap_up", "Manual Wrap Up Now triggered by user")
            return 200, {"ok": True, "run": st}

    def trigger_hard_stop(self, project_dir: Path, *, skip_audits: bool = False) -> Tuple[int, Dict[str, Any]]:
        key = self._project_key(project_dir)
        with self._lock:
            handle = self._active.get(key)
            if not handle:
                return 404, {"ok": False, "error": "No active World Builder run for this project."}
            run_dir: Path = handle["run_dir"]
            handle["skip_audits"] = bool(skip_audits)
            handle["wrap_event"].set()
            handle["stop_event"].set()
            try:
                (run_dir / "wrap-up.signal").write_text(utc_now_iso() + "\n", encoding="utf-8")
                (run_dir / "hard-stop.signal").write_text(utc_now_iso() + "\n", encoding="utf-8")
            except OSError:
                pass
            _terminate_proc_group(handle.get("lead_proc"), grace=3.0)
            st = read_json_safe(run_dir / "run-state.json") or {}
            if st:
                st["hard_stopped"] = True
                st["skip_audits"] = bool(skip_audits)
                self._save_state(run_dir, st)
            append_event(
                run_dir,
                "hard_cutoff",
                f"Manual Hard Stop triggered (skip_audits={bool(skip_audits)})",
            )
            return 200, {"ok": True, "run": st}

    def _build_lead_prompt(self, state: Dict[str, Any], cfg: Dict[str, Any], is_resume: bool = False) -> str:
        allow_str = ", ".join(cfg.get("allow_paths", []))
        deny_str = ", ".join(cfg.get("deny_paths", []))
        focus = state.get("focus_brief") or (
            "No custom focus brief provided. Inspect docs/art-direction.md, existing city/world layout, "
            "and current assets to select the highest-impact unfinished detail and vibrancy areas."
        )
        prefix = (
            "SESSION RESUME: Re-read `$WORKFLOW_WB_RUN_DIR/ledger.json`, run `python3 \"$WORKFLOW_WB_DISPATCHER\" status`, "
            "and inspect `git status --short` before taking any action. Continue expanding world detail until soft wrap-up.\n\n"
            if is_resume
            else ""
        )
        return (
            f"{prefix}"
            f"World Builder Run `{state['tag']}` (base `{state['base_version']}` on isolated branch `{state['branch']}`).\n"
            f"Hard build ceiling: `{state['hard_deadline_at']}` | Soft wrap-up deadline: `{state['soft_deadline_at']}`.\n"
            f"Worker pool cap: up to `{state['max_workers']}` concurrent isolated worktree workers "
            f"(only spawn as many disjoint lanes as needed, 1..{state['max_workers']}).\n"
            f"Focus Brief: {focus}\n\n"
            f"STRICT SCOPE BOUNDARIES:\n"
            f"- Allowed paths ONLY: {allow_str}\n"
            f"- Hard-denied paths (NEVER touch): {deny_str}\n"
            f"- NO new gameplay systems, NO C++ changes, NO spec/config/gate edits.\n"
            f"- Use `python3 \"$WORKFLOW_WB_DISPATCHER\"` (`status`, `ledger-update`, `spawn`, `wait`, `merge`, `blender-run`) "
            f"to coordinate isolated worker sub-agents, enforce disjoint write leases, and merge clean checkpoints.\n"
            f"- NEVER run UE5 import/assembly inside parallel workers; it runs once serialized after your build window ends.\n"
            f"- When `wrapping_up` is true or your persistence deadline arrives, stop spawning new workers, "
            f"wait/merge in-flight clean workers, commit cleanly, and exit."
        )

    def _kill_straggler_workers(self, run_dir: Path, project_dir: Path) -> None:
        ledger = read_json_safe(run_dir / "ledger.json")
        if not isinstance(ledger, dict):
            return
        workers = ledger.get("workers") or {}
        changed = False
        for wid, w in workers.items():
            pid = w.get("pid")
            if w.get("status") == "running" and isinstance(pid, int) and pid > 0:
                try:
                    os.killpg(os.getpgid(pid), signal.SIGTERM)
                except (OSError, ProcessLookupError):
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
                time.sleep(0.5)
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                except (OSError, ProcessLookupError):
                    pass
                w["status"] = "terminated_at_cutoff"
                w["ended_at"] = utc_now_iso()
                changed = True
                append_event(run_dir, "worker_terminated", f"Worker {wid} force-stopped at hard cutoff", worker_id=wid)
            wt = w.get("worktree_path")
            if wt and Path(wt).exists():
                _run_git(project_dir, ["worktree", "remove", "--force", str(wt)])
        if changed:
            ledger["active_leases"] = {}
            atomic_write_json(run_dir / "ledger.json", ledger)

    def _clean_uncommitted_dirty_state(self, worktree_dir: Path, run_dir: Path) -> None:
        rc, st_out, _ = _run_git(worktree_dir, ["status", "--porcelain"])
        if rc == 0 and st_out.strip():
            _run_git(worktree_dir, ["checkout", "--", "."])
            _run_git(worktree_dir, ["clean", "-fd"])
            append_event(
                run_dir,
                "dirty_state_cleaned",
                "Reverted half-finished uncommitted files back to last clean checkpoint commit",
            )

    def _run_subprocess_to_log(
        self,
        cmd: Sequence[str],
        cwd: Path,
        log_path: Path,
        env: Optional[Dict[str, str]] = None,
        timeout: int = 1800,
    ) -> Tuple[int, str]:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(f"\n=== CMD: {' '.join(cmd)} ({utc_now_iso()}) ===\n")
                fh.flush()
                proc = subprocess.Popen(
                    list(cmd),
                    cwd=str(cwd),
                    stdin=subprocess.DEVNULL,
                    stdout=fh,
                    stderr=subprocess.STDOUT,
                    env=env or os.environ.copy(),
                    start_new_session=True,
                    close_fds=True,
                )
                try:
                    rc = proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    _terminate_proc_group(proc, grace=5.0)
                    fh.write(f"\n=== TIMEOUT after {timeout}s ===\n")
                    rc = 124
                fh.write(f"\n=== EXIT code={rc} ({utc_now_iso()}) ===\n")
        except OSError as exc:
            log_path.write_text(f"Spawn error: {exc}\n", encoding="utf-8")
            return 127, str(exc)

        tail = ""
        try:
            text = log_path.read_text(encoding="utf-8", errors="replace")
            tail = text[-4000:]
        except OSError:
            pass
        return rc, tail

    def _run_post_audits(
        self,
        handle: Dict[str, Any],
        state: Dict[str, Any],
        cfg: Dict[str, Any],
    ) -> Dict[str, Any]:
        run_dir: Path = handle["run_dir"]
        worktree_dir: Path = handle["worktree_dir"]
        project_dir: Path = handle["project_dir"]
        audits = state["audits"]
        base_sha = state["base_sha"]

        # 1. Scope & Diff Audit
        state["phase"] = "auditing_scope"
        self._save_state(run_dir, state)
        append_event(run_dir, "audit_stage_start", "Running Scope & Diff Audit", stage="scope_diff")
        asset_delta = compute_asset_delta(worktree_dir, base_sha, cfg)
        atomic_write_json(run_dir / "asset-delta.json", asset_delta)
        scope = asset_delta["scope"]
        if scope["ok"]:
            audits["scope_diff"] = {
                "status": "passed",
                "summary": f"{asset_delta['total_changed']} changed files — all inside allowlist",
            }
        else:
            audits["scope_diff"] = {
                "status": "failed",
                "summary": f"{len(scope['violations'])} scope violation(s) detected",
                "violations": scope["violations"],
            }
            for v in scope["violations"]:
                state["scope_violations"].append({"ts": utc_now_iso(), "source": "final_diff", **v})
            append_event(
                run_dir,
                "scope_violation",
                f"Final diff found {len(scope['violations'])} forbidden path edit(s)",
                violations=scope["violations"],
            )
        append_event(run_dir, "audit_stage_result", audits["scope_diff"]["summary"], stage="scope_diff", status=audits["scope_diff"]["status"])
        self._save_state(run_dir, state)

        # 2. UE5 Headless Import & Assembly (strictly serialized 1-at-a-time)
        ue_cmd = cfg.get("ue_import_cmd")
        if ue_cmd and (worktree_dir / ue_cmd[1]).exists() if len(ue_cmd) > 1 else bool(ue_cmd):
            state["phase"] = "importing_ue"
            self._save_state(run_dir, state)
            append_event(run_dir, "audit_stage_start", "Running serialized UE5 import & assembly", stage="ue_import")
            with self._ue_lock:
                rc, _ = self._run_subprocess_to_log(
                    ue_cmd,
                    worktree_dir,
                    run_dir / "audits" / "ue-import.log",
                    timeout=1800,
                )
            if rc == 0:
                # Commit imported assets if any were generated inside allowlist
                rc_st, st_out, _ = _run_git(worktree_dir, ["status", "--porcelain"])
                if rc_st == 0 and st_out.strip():
                    changed_now = [ln[3:].strip() for ln in st_out.splitlines() if len(ln) > 3]
                    sc = check_scope_paths(changed_now, cfg["allow_paths"], cfg["deny_paths"])
                    if sc["ok"]:
                        _run_git(worktree_dir, ["add", "-A"])
                        _run_git(worktree_dir, ["commit", "-m", f"chore(world-builder): UE5 headless import for {state['tag']}"])
                audits["ue_import"] = {"status": "passed", "summary": "Serialized UE5 import/assembly succeeded"}
            else:
                audits["ue_import"] = {"status": "failed", "summary": f"UE5 import exited with code {rc} (see audits/ue-import.log)"}
        else:
            audits["ue_import"] = {"status": "skipped", "summary": "No UE5 import step configured for this repository"}
        append_event(run_dir, "audit_stage_result", audits["ue_import"]["summary"], stage="ue_import", status=audits["ue_import"]["status"])
        self._save_state(run_dir, state)

        # 3. Deterministic Validators (+ at most 1 bounded auto-fix pass)
        state["phase"] = "validating"
        self._save_state(run_dir, state)
        append_event(run_dir, "audit_stage_start", "Running deterministic validators", stage="validators")

        def run_validators_once(log_suffix: str) -> Tuple[bool, List[Dict[str, Any]], str]:
            results: List[Dict[str, Any]] = []
            failures_text: List[str] = []
            # Always py_compile modified .py files
            rc_diff, diff_out, _ = _run_git(worktree_dir, ["diff", "--name-only", f"{base_sha}..HEAD"])
            mod_py = [
                p.strip()
                for p in (diff_out.splitlines() if rc_diff == 0 else [])
                if p.strip().endswith(".py") and (worktree_dir / p.strip()).is_file()
            ]
            if mod_py:
                py_bin = _python_bin_for_repo(worktree_dir)
                rc_py, tail_py = self._run_subprocess_to_log(
                    [py_bin, "-m", "py_compile", *mod_py],
                    worktree_dir,
                    run_dir / "audits" / f"validators-pycompile{log_suffix}.log",
                    timeout=180,
                )
                results.append({"name": "py_compile", "status": "passed" if rc_py == 0 else "failed", "code": rc_py})
                if rc_py != 0:
                    failures_text.append(f"[py_compile exit={rc_py}]\n{tail_py}")

            for v in cfg.get("validators") or []:
                vname = str(v.get("name") or "validator")
                vcmd = v.get("cmd") or []
                if not vcmd:
                    continue
                rc_v, tail_v = self._run_subprocess_to_log(
                    vcmd,
                    worktree_dir,
                    run_dir / "audits" / f"validator-{vname}{log_suffix}.log",
                    timeout=600,
                )
                results.append({"name": vname, "status": "passed" if rc_v == 0 else "failed", "code": rc_v})
                if rc_v != 0:
                    failures_text.append(f"[{vname} exit={rc_v}]\n{tail_v}")

            all_ok = all(r["status"] == "passed" for r in results)
            return all_ok, results, "\n\n".join(failures_text)

        val_ok, val_results, val_err_text = run_validators_once("")
        if not val_results:
            audits["validators"] = {"status": "skipped", "summary": "No deterministic validators applicable", "checks": []}
            audits["autofix"] = {"status": "skipped", "summary": "No failures to fix"}
        elif val_ok:
            audits["validators"] = {
                "status": "passed",
                "summary": f"All {len(val_results)} deterministic check(s) passed",
                "checks": val_results,
            }
            audits["autofix"] = {"status": "skipped", "summary": "Validators passed on first run"}
        else:
            # 1 bounded auto-fix pass for hard deterministic failures only
            state["phase"] = "autofix"
            self._save_state(run_dir, state)
            append_event(run_dir, "autofix_started", "Running 1 bounded deterministic auto-fix pass")
            fix_prompt = (
                "BOUNDED DETERMINISTIC AUTO-FIX PASS (1 attempt only).\n"
                "Fix ONLY the hard deterministic validator/lint/compile failures below inside allowed paths:\n"
                f"Allowed paths: {', '.join(cfg['allow_paths'])}\n"
                f"Denied paths: {', '.join(cfg['deny_paths'])}\n"
                "Do NOT modify systems, specs, or quality gates. Commit your clean fix before exiting.\n\n"
                f"FAILURES:\n{val_err_text[-6000:]}"
            )
            fix_cmd = _build_pi_command(
                project_dir,
                "world-builder",
                fix_prompt,
                provider=cfg["provider"],
                model=cfg["model"],
                thinking=cfg["thinking"],
                session_file=None,
                no_mcp=True,
                exclude_subagent=True,
            )
            fix_env = _clean_pi_env({"PI_SUB_AGENT_DEPTH": "1", "OPENAI_CODEX_EFFORT_MODE": "default"})
            rc_fix, _ = self._run_subprocess_to_log(
                fix_cmd,
                worktree_dir,
                run_dir / "audits" / "autofix.log",
                env=fix_env,
                timeout=600,
            )
            # Scope-check any auto-fix changes before re-validating
            self._clean_uncommitted_dirty_state(worktree_dir, run_dir)
            val_ok2, val_results2, _ = run_validators_once("-after-autofix")
            audits["autofix"] = {
                "status": "passed" if val_ok2 else "failed",
                "summary": "Auto-fix resolved deterministic failures" if val_ok2 else f"Auto-fix ran (exit={rc_fix}) but deterministic failures remain",
            }
            audits["validators"] = {
                "status": "passed" if val_ok2 else "failed",
                "summary": (
                    f"Passed after 1 auto-fix pass ({len(val_results2)} checks)"
                    if val_ok2
                    else f"{sum(1 for r in val_results2 if r['status'] != 'passed')}/{len(val_results2)} checks still failing"
                ),
                "checks": val_results2,
            }
            append_event(run_dir, "autofix_result", audits["autofix"]["summary"], status=audits["autofix"]["status"])
        append_event(run_dir, "audit_stage_result", audits["validators"]["summary"], stage="validators", status=audits["validators"]["status"])
        self._save_state(run_dir, state)

        # Refresh asset delta after UE import / auto-fix
        asset_delta = compute_asset_delta(worktree_dir, base_sha, cfg)
        atomic_write_json(run_dir / "asset-delta.json", asset_delta)

        # 4. Scoped Code Review (automatically runs when .py/.sh/.json changed)
        changed_code_files = [
            p
            for p in (asset_delta.get("added", []) + asset_delta.get("modified", []))
            if Path(p).suffix.lower() in CODE_REVIEW_EXTS
        ]
        if changed_code_files:
            state["phase"] = "code_review"
            self._save_state(run_dir, state)
            append_event(
                run_dir,
                "audit_stage_start",
                f"Running scoped code-reviewer on {len(changed_code_files)} script/data file(s)",
                stage="code_review",
            )
            cr_prompt = (
                f"World Builder Scoped Code Review for `{state['tag']}` (diff `{base_sha}..HEAD`).\n"
                f"Review ONLY these modified script/JSON files inside allowlisted paths: {', '.join(changed_code_files[:60])}.\n"
                f"Check Python/shell hygiene, JSON schemaVersion/64 KiB partition limits, DRY/dead code, and security.\n"
                f"NEVER touch denied paths ({', '.join(cfg['deny_paths'])}) or binary art assets.\n"
                "Apply only safe refactors within allowlisted files if needed, commit cleanly, and output a concise verdict."
            )
            cr_cmd = _build_pi_command(
                project_dir,
                "code-reviewer",
                cr_prompt,
                session_file=None,
                no_mcp=True,
                exclude_subagent=True,
            )
            rc_cr, _ = self._run_subprocess_to_log(
                cr_cmd,
                worktree_dir,
                run_dir / "audits" / "code-review.log",
                env=_clean_pi_env({"PI_SUB_AGENT_DEPTH": "1", "OPENAI_CODEX_EFFORT_MODE": "default"}),
                timeout=600,
            )
            audits["code_review"] = {
                "status": "passed" if rc_cr == 0 else "failed",
                "summary": f"Reviewed {len(changed_code_files)} script/JSON file(s) (exit={rc_cr})",
            }
        else:
            audits["code_review"] = {
                "status": "skipped",
                "summary": "No .py/.sh/.json files modified",
            }
        append_event(run_dir, "audit_stage_result", audits["code_review"]["summary"], stage="code_review", status=audits["code_review"]["status"])
        self._save_state(run_dir, state)

        # 5. Art Auditor (read-only)
        state["phase"] = "art_audit"
        self._save_state(run_dir, state)
        append_event(run_dir, "audit_stage_start", "Running read-only art-auditor", stage="art_audit")
        art_prompt = (
            f"Read-only Art Audit for World Builder run `{state['tag']}` (diff `{base_sha}..HEAD`).\n"
            "Inspect newly added/modified world assets, staging meshes, city placement data, materials/PCG, "
            "and Saved/Previews/ contact sheets against docs/art-direction.md.\n"
            "Do NOT create new branches or push PRs; output a concise structured findings summary directly."
        )
        art_cmd = _build_pi_command(
            project_dir,
            "art-auditor",
            art_prompt,
            session_file=None,
            no_mcp=True,
            exclude_subagent=True,
        )
        rc_art, _ = self._run_subprocess_to_log(
            art_cmd,
            worktree_dir,
            run_dir / "audits" / "art-audit.log",
            env=_clean_pi_env({"PI_SUB_AGENT_DEPTH": "1", "OPENAI_CODEX_EFFORT_MODE": "default"}),
            timeout=600,
        )
        audits["art_audit"] = {
            "status": "passed" if rc_art == 0 else "failed",
            "summary": f"Art audit completed (exit={rc_art}; see audits/art-audit.log)",
        }
        append_event(run_dir, "audit_stage_result", audits["art_audit"]["summary"], stage="art_audit", status=audits["art_audit"]["status"])
        self._save_state(run_dir, state)

        # 6. Optional Package + Playtest + Performance Auditor
        if state.get("include_perf_audit"):
            state["phase"] = "perf_audit"
            self._save_state(run_dir, state)
            append_event(run_dir, "audit_stage_start", "Running opt-in Package + Playtest + performance-auditor", stage="perf_audit")
            perf_cmd = cfg.get("perf_profile_cmd")
            rc_prof = 0
            if perf_cmd:
                with self._ue_lock:
                    rc_prof, _ = self._run_subprocess_to_log(
                        [*perf_cmd, "--version", state["tag"]],
                        worktree_dir,
                        run_dir / "audits" / "perf-profile.log",
                        timeout=1800,
                    )
            pa_prompt = (
                f"Read-only Performance Audit for World Builder run `{state['tag']}`.\n"
                "Inspect Saved/Perf telemetry (if generated) and newly added assets/scenes for draw-call, "
                "instance-density, VRAM, and LOD risks. Output a concise structured report directly (do not push branches)."
            )
            pa_cmd = _build_pi_command(
                project_dir,
                "performance-auditor",
                pa_prompt,
                session_file=None,
                no_mcp=True,
                exclude_subagent=True,
            )
            rc_pa, _ = self._run_subprocess_to_log(
                pa_cmd,
                worktree_dir,
                run_dir / "audits" / "perf-audit.log",
                env=_clean_pi_env({"PI_SUB_AGENT_DEPTH": "1", "OPENAI_CODEX_EFFORT_MODE": "default"}),
                timeout=600,
            )
            ok_perf = rc_prof == 0 and rc_pa == 0
            audits["perf_audit"] = {
                "status": "passed" if ok_perf else "failed",
                "summary": f"Perf profile (exit={rc_prof}) + performance-auditor (exit={rc_pa})",
            }
            append_event(run_dir, "audit_stage_result", audits["perf_audit"]["summary"], stage="perf_audit", status=audits["perf_audit"]["status"])
            self._save_state(run_dir, state)

        # Final refreshed asset delta after any code-review refactors
        asset_delta = compute_asset_delta(worktree_dir, base_sha, cfg)
        atomic_write_json(run_dir / "asset-delta.json", asset_delta)
        return asset_delta

    def _run_lifecycle(
        self,
        key: str,
        handle: Dict[str, Any],
        state: Dict[str, Any],
        cfg: Dict[str, Any],
        dry_run_runner: Optional[Callable[[Path, Dict[str, Any]], int]] = None,
    ) -> None:
        run_dir: Path = handle["run_dir"]
        worktree_dir: Path = handle["worktree_dir"]
        project_dir: Path = handle["project_dir"]
        stop_event: threading.Event = handle["stop_event"]
        wrap_event: threading.Event = handle["wrap_event"]

        soft_ts = parse_iso(state["soft_deadline_at"]) or (time.time() + state["soft_duration_sec"])
        hard_ts = parse_iso(state["hard_deadline_at"]) or (time.time() + state["duration_sec"])

        try:
            state["phase"] = "building"
            self._save_state(run_dir, state)

            # Build Phase: continuous persistent Lead session with auto-resume on early crash
            attempt = 0
            while not stop_event.is_set() and time.time() < hard_ts:
                attempt += 1
                is_resume = attempt > 1
                if is_resume:
                    state["lead_resumes"] = attempt - 1
                    append_event(run_dir, "lead_resumed", f"Auto-resuming Lead World Builder (attempt {attempt})")
                    self._save_state(run_dir, state)
                else:
                    append_event(run_dir, "lead_started", f"Launched persistent Lead World Builder ({cfg['provider']}/{cfg['model']})")

                if dry_run_runner is not None:
                    rc = dry_run_runner(worktree_dir, state)
                else:
                    prompt = self._build_lead_prompt(state, cfg, is_resume=is_resume)
                    lead_session = run_dir / "lead-session.jsonl"
                    cmd = _build_pi_command(
                        project_dir,
                        "world-builder",
                        prompt,
                        provider=cfg["provider"],
                        model=cfg["model"],
                        thinking=cfg["thinking"],
                        session_file=lead_session,
                        no_mcp=False,
                        exclude_subagent=True,
                    )
                    lead_env = _clean_pi_env(
                        {
                            "OPENAI_CODEX_EFFORT_MODE": "persistent",
                            "OPENAI_CODEX_PERSISTENT_SECONDS": str(state["soft_duration_sec"]),
                            "OPENAI_CODEX_PERSISTENT_DEADLINE_ISO": state["soft_deadline_at"],
                            "WORKFLOW_WB_RUN_DIR": str(run_dir),
                            "WORKFLOW_WB_WORKTREE": str(worktree_dir),
                            "WORKFLOW_WB_PROJECT_DIR": str(project_dir),
                            "WORKFLOW_WB_DISPATCHER": str(DISPATCHER_SCRIPT),
                            "WORKFLOW_WB_BLENDER_SEM": str(run_dir / "blender-sem"),
                            "WORKFLOW_WB_MAX_WORKERS": str(state["max_workers"]),
                            "WORKFLOW_WB_TAG": state["tag"],
                        }
                    )
                    lead_log = run_dir / "lead.log"
                    with open(lead_log, "a", encoding="utf-8") as fh:
                        fh.write(f"\n=== LEAD ATTEMPT {attempt} ({utc_now_iso()}) ===\n")
                        fh.flush()
                        proc = subprocess.Popen(
                            cmd,
                            cwd=str(worktree_dir),
                            stdin=subprocess.DEVNULL,
                            stdout=fh,
                            stderr=subprocess.STDOUT,
                            env=lead_env,
                            start_new_session=True,
                            close_fds=True,
                        )
                        handle["lead_proc"] = proc

                        while proc.poll() is None:
                            now = time.time()
                            self._sync_workers_from_ledger(run_dir, state)
                            if not state["wrapping_up"] and (wrap_event.is_set() or now >= soft_ts):
                                state["wrapping_up"] = True
                                state["phase"] = "wrapping_up"
                                try:
                                    (run_dir / "wrap-up.signal").write_text(utc_now_iso() + "\n", encoding="utf-8")
                                except OSError:
                                    pass
                                append_event(
                                    run_dir,
                                    "soft_wrap_up",
                                    "Soft wrap-up deadline reached — blocking new worker spawns while in-flight workers finish",
                                )
                                self._save_state(run_dir, state)

                            if stop_event.is_set() or now >= hard_ts:
                                state["hard_stopped"] = True
                                append_event(
                                    run_dir,
                                    "hard_cutoff",
                                    "Hard build cutoff reached — terminating remaining build processes",
                                )
                                _terminate_proc_group(proc, grace=5.0)
                                break

                            self._save_state(run_dir, state)
                            time.sleep(1.0)

                        rc = proc.poll() if proc.poll() is not None else -1
                        fh.write(f"\n=== LEAD EXIT attempt={attempt} code={rc} ({utc_now_iso()}) ===\n")
                        handle["lead_proc"] = None

                self._sync_workers_from_ledger(run_dir, state)
                # Decide whether to auto-resume on unexpected early exit
                remaining_to_soft = soft_ts - time.time()
                if (
                    dry_run_runner is None
                    and rc != 0
                    and not state["wrapping_up"]
                    and not stop_event.is_set()
                    and remaining_to_soft > 120
                    and attempt <= MAX_LEAD_AUTO_RESUMES
                ):
                    append_event(
                        run_dir,
                        "lead_early_exit",
                        f"Lead exited unexpectedly with code {rc} with {int(remaining_to_soft)}s remaining; auto-resuming",
                        exit_code=rc,
                    )
                    time.sleep(2.0)
                    continue
                break

            # Always kill straggler workers & clean uncommitted dirty files before audits
            self._kill_straggler_workers(run_dir, project_dir)
            self._clean_uncommitted_dirty_state(worktree_dir, run_dir)
            self._sync_workers_from_ledger(run_dir, state)

            # Post-run audits (unless user requested pure abort with skip_audits)
            if handle.get("skip_audits"):
                asset_delta = compute_asset_delta(worktree_dir, state["base_sha"], cfg)
                atomic_write_json(run_dir / "asset-delta.json", asset_delta)
                state["status"] = "stopped"
                state["phase"] = "stopped"
            else:
                if dry_run_runner is not None:
                    # Lightweight audit execution for test dry runs
                    asset_delta = compute_asset_delta(worktree_dir, state["base_sha"], cfg)
                    atomic_write_json(run_dir / "asset-delta.json", asset_delta)
                    state["audits"]["scope_diff"] = {
                        "status": "passed" if asset_delta["scope"]["ok"] else "failed",
                        "summary": f"{asset_delta['total_changed']} changed files",
                    }
                    state["audits"]["ue_import"] = {"status": "skipped", "summary": "Dry run"}
                    state["audits"]["validators"] = {"status": "skipped", "summary": "Dry run"}
                    state["audits"]["autofix"] = {"status": "skipped", "summary": "Dry run"}
                    state["audits"]["code_review"] = {"status": "skipped", "summary": "Dry run"}
                    state["audits"]["art_audit"] = {"status": "skipped", "summary": "Dry run"}
                else:
                    asset_delta = self._run_post_audits(handle, state, cfg)

                # Finalize: generate REPORT.md, collect previews, create local git tag
                state["phase"] = "finalizing"
                self._save_state(run_dir, state)

                previews = collect_worktree_previews(worktree_dir, cfg.get("preview_dirs", ["Saved/Previews"]))
                atomic_write_json(run_dir / "previews.json", previews)

                # Create local git tag on integration branch HEAD
                rc_tag, _, tag_err = _run_git(
                    worktree_dir,
                    ["tag", "-a", state["tag"], "-m", f"World Builder persistence run {state['run_id']}"],
                )
                if rc_tag == 0:
                    state["local_tag_created"] = True
                    append_event(run_dir, "tag_created", f"Created local git tag {state['tag']}", tag=state["tag"])
                else:
                    append_event(run_dir, "tag_warning", f"Could not create tag {state['tag']}: {tag_err.strip()}")

                state["status"] = "completed"
                state["phase"] = "completed"
                report_md = render_report_markdown(state, asset_delta, previews)
                (run_dir / "REPORT.md").write_text(report_md, encoding="utf-8")

            state["ended_at"] = utc_now_iso()
            self._save_state(run_dir, state)
            append_event(run_dir, "run_completed", f"World Builder run {state['tag']} finished ({state['status']})")
        except Exception as exc:
            state["status"] = "failed"
            state["phase"] = "failed"
            state["error"] = str(exc)
            state["ended_at"] = utc_now_iso()
            self._save_state(run_dir, state)
            append_event(run_dir, "run_failed", f"World Builder crashed: {exc}")
        finally:
            with self._lock:
                if self._active.get(key) is handle:
                    self._active.pop(key, None)

    def create_draft_pr(self, project_dir: Path, orch_dir: Path, run_id: str) -> Tuple[int, Dict[str, Any]]:
        st = load_world_builder_run(orch_dir, run_id)
        if not st:
            return 404, {"ok": False, "error": f"Run '{run_id}' not found."}
        if st.get("status") == "running":
            return 409, {"ok": False, "error": "Cannot create Draft PR while run is still in progress."}
        branch = str(st.get("branch") or "")
        base_branch = str(st.get("base_branch") or "main")
        run_dir = world_builder_root(orch_dir) / run_id
        report_file = run_dir / "REPORT.md"

        rc_push, out_push, err_push = _run_git(project_dir, ["push", "-u", "origin", branch], timeout=120)
        if rc_push != 0:
            return 500, {"ok": False, "error": f"git push failed: {(err_push or out_push).strip()}"}

        gh_bin = shutil.which("gh")
        if not gh_bin:
            return 500, {"ok": False, "error": "GitHub CLI (`gh`) not found on PATH."}

        cmd = [
            gh_bin,
            "pr",
            "create",
            "--draft",
            "--base",
            base_branch,
            "--head",
            branch,
            "--title",
            f"World Builder: {st.get('tag')}",
        ]
        if report_file.is_file():
            cmd.extend(["--body-file", str(report_file)])
        else:
            cmd.extend(["--body", f"World Builder persistence run `{run_id}`."])

        try:
            proc = subprocess.run(cmd, cwd=str(project_dir), capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 500, {"ok": False, "error": f"gh pr create failed: {exc}"}

        if proc.returncode != 0:
            return 500, {"ok": False, "error": (proc.stderr or proc.stdout).strip() or "gh pr create failed"}

        pr_url = (proc.stdout or "").strip().splitlines()[-1].strip() if (proc.stdout or "").strip() else ""
        st["draft_pr_url"] = pr_url
        self._save_state(run_dir, st)
        append_event(run_dir, "draft_pr_created", f"Created Draft PR: {pr_url}", url=pr_url)
        return 200, {"ok": True, "url": pr_url, "run": st}

    def cleanup_worktree(self, project_dir: Path, orch_dir: Path, run_id: str) -> Tuple[int, Dict[str, Any]]:
        st = load_world_builder_run(orch_dir, run_id)
        if not st:
            return 404, {"ok": False, "error": f"Run '{run_id}' not found."}
        if st.get("status") == "running":
            return 409, {"ok": False, "error": "Cannot clean up worktree while run is active."}
        wt_str = str(st.get("worktree_path") or "")
        if not wt_str:
            return 400, {"ok": False, "error": "No worktree path recorded."}
        wt_path = Path(wt_str).resolve()
        proj_resolved = project_dir.resolve()
        if wt_path == proj_resolved or not wt_path.name.startswith("wb-"):
            return 400, {"ok": False, "error": "Refusing to remove non-world-builder worktree path."}

        if wt_path.exists():
            rc, out, err = _run_git(project_dir, ["worktree", "remove", "--force", str(wt_path)], timeout=60)
            if rc != 0:
                return 500, {"ok": False, "error": f"git worktree remove failed: {(err or out).strip()}"}
        _run_git(project_dir, ["worktree", "prune"])

        run_dir = world_builder_root(orch_dir) / run_id
        st["worktree_exists"] = False
        self._save_state(run_dir, st)
        append_event(run_dir, "worktree_cleaned", f"Removed worktree {wt_path} (branch & local tag preserved)")
        return 200, {"ok": True, "run": st}

    def collect_ui_state(
        self,
        project_dir: Path,
        orch_dir: Path,
        *,
        selected_run_id: Optional[str] = None,
        release_pipeline_active: bool = False,
        open_dev_prs: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        cfg = load_world_builder_config(project_dir)
        active = self.get_active_run(project_dir)
        guard = check_world_builder_guard(
            project_dir,
            orch_dir,
            active_wb_run=active,
            release_pipeline_active=release_pipeline_active,
            open_dev_prs=open_dev_prs,
        )
        runs = list_world_builder_runs(orch_dir, limit=25)
        for r in runs:
            wt = r.get("worktree_path")
            r["worktree_exists"] = bool(wt and Path(wt).exists())

        current: Optional[Dict[str, Any]] = None
        if selected_run_id:
            current = load_world_builder_run(orch_dir, selected_run_id)
        if current is None:
            current = active or (runs[0] if runs else None)

        events: List[Dict[str, Any]] = []
        asset_delta: Optional[Dict[str, Any]] = None
        report_md = ""
        previews: List[Dict[str, Any]] = []
        ledger: Optional[Dict[str, Any]] = None

        if current:
            run_dir = world_builder_root(orch_dir) / str(current["run_id"])
            wt_str = current.get("worktree_path")
            current["worktree_exists"] = bool(wt_str and Path(wt_str).exists())
            events = read_events(run_dir, limit=250)
            asset_delta = read_json_safe(run_dir / "asset-delta.json")
            ledger = read_json_safe(run_dir / "ledger.json")
            if isinstance(ledger, dict) and isinstance(ledger.get("workers"), dict):
                current["workers"] = ledger["workers"]
            if (run_dir / "REPORT.md").is_file():
                try:
                    report_md = (run_dir / "REPORT.md").read_text(encoding="utf-8", errors="replace")
                except OSError:
                    report_md = ""
            saved_previews = read_json_safe(run_dir / "previews.json")
            if isinstance(saved_previews, list):
                previews = saved_previews
            elif wt_str and Path(wt_str).is_dir():
                previews = collect_worktree_previews(Path(wt_str), cfg.get("preview_dirs", ["Saved/Previews"]))

        return {
            "ok": True,
            "config": cfg,
            "guard": guard,
            "active_run_id": active.get("run_id") if active else None,
            "is_running": active is not None,
            "current_run": current,
            "runs": [
                {
                    "run_id": r.get("run_id"),
                    "tag": r.get("tag"),
                    "status": r.get("status"),
                    "phase": r.get("phase"),
                    "started_at": r.get("started_at"),
                    "ended_at": r.get("ended_at"),
                    "duration_sec": r.get("duration_sec"),
                    "max_workers": r.get("max_workers"),
                    "worktree_exists": r.get("worktree_exists"),
                    "draft_pr_url": r.get("draft_pr_url"),
                }
                for r in runs
            ],
            "events": events,
            "asset_delta": asset_delta,
            "report_md": report_md,
            "previews": previews,
            "ledger": ledger,
        }

    def read_log(
        self,
        orch_dir: Path,
        run_id: str,
        target: str = "lead",
        tail_bytes: int = 120_000,
    ) -> Tuple[int, Dict[str, Any]]:
        st = load_world_builder_run(orch_dir, run_id)
        if not st:
            return 404, {"ok": False, "error": f"Run '{run_id}' not found."}
        run_dir = world_builder_root(orch_dir) / run_id

        log_path: Optional[Path] = None
        if target == "lead":
            log_path = run_dir / "lead.log"
        elif target.startswith("worker:"):
            wid = target.split(":", 1)[1]
            if re.fullmatch(r"[A-Za-z0-9._-]+", wid):
                log_path = run_dir / "workers" / f"{wid}.log"
        elif target.startswith("audit:"):
            aid = target.split(":", 1)[1]
            if re.fullmatch(r"[A-Za-z0-9._-]+", aid):
                log_path = run_dir / "audits" / f"{aid}.log"
                if not log_path.is_file():
                    # Match validator-* or similar
                    matches = sorted((run_dir / "audits").glob(f"*{aid}*.log"))
                    if matches:
                        log_path = matches[-1]
        if log_path is None:
            return 400, {"ok": False, "error": f"Invalid log target '{target}'."}
        if not log_path.is_file():
            return 200, {"ok": True, "target": target, "exists": False, "content": "", "size_bytes": 0}

        try:
            size = log_path.stat().st_size
            with open(log_path, "rb") as fh:
                if size > tail_bytes:
                    fh.seek(size - tail_bytes)
                raw = fh.read()
            text = raw.decode("utf-8", errors="replace")
            return 200, {
                "ok": True,
                "target": target,
                "exists": True,
                "content": text,
                "size_bytes": size,
                "truncated": size > tail_bytes,
            }
        except OSError as exc:
            return 500, {"ok": False, "error": str(exc)}

    def resolve_preview_file(self, orch_dir: Path, run_id: str, rel_path: str) -> Optional[Path]:
        st = load_world_builder_run(orch_dir, run_id)
        if not st:
            return None
        wt_str = st.get("worktree_path")
        if not wt_str:
            return None
        norm = normalize_rel_path(rel_path)
        if not norm:
            return None
        wt_dir = Path(wt_str).resolve()
        candidate = (wt_dir / norm).resolve()
        try:
            candidate.relative_to(wt_dir)
        except ValueError:
            return None
        if candidate.suffix.lower() not in PREVIEW_EXTS or not candidate.is_file():
            return None
        return candidate


WORLD_BUILDER_MANAGER = WorldBuilderManager()
