#!/usr/bin/env python3
"""Shared repository, git, process, and file-boundary helpers for Orchestrator CLI tools."""

from __future__ import annotations

import json
import os
import posixpath
import re
import subprocess
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import agent_registry  # noqa: E402
import platform_proc  # noqa: E402
from platform_proc import (  # noqa: E402
    OUTPUT_TRUNCATED_RE as _PLATFORM_OUTPUT_TRUNCATED_RE,
    VALID_THINKING_LEVELS,
    atomic_write_json,
    atomic_write_text,
    file_lock,
    pid_alive,
    pid_matches_identity,
    proc_start_ticks,
    safe_getpgid,
    safe_glob_match,
    terminate_process_tree,
    valid_cli_value,
    valid_git_ref,
)


@dataclass(frozen=True)
class WatchdogProfile:
    """Timeout and Windows worker-scope settings for a dispatched ticket class."""

    name: str
    stall_sec: int
    max_wall_sec: int
    win_worker_scope: str
    kill_win_on_stall: int
    allow_agy_io_no_desc: int


@dataclass(frozen=True)
class RoleRoute:
    """Default provider/model/thinking routing and agent profile paths for an Execution Plan role."""

    role_key: str
    profile_name: str
    agent_doc: str
    pi_model: str
    pi_thinking: str
    agy_model: str
    pi_provider: str = "antigravity"
    read_only: bool = False


WATCHDOG_PROFILES: dict[str, WatchdogProfile] = {
    "HEADLESS_FAST": WatchdogProfile("HEADLESS_FAST", 480, 2400, "none", 0, 0),
    "DCC_TERRAIN": WatchdogProfile("DCC_TERRAIN", 600, 3600, "dcc", 1, 0),
    "ENGINE_BUILD_IMPORT": WatchdogProfile("ENGINE_BUILD_IMPORT", 900, 7200, "ue", 1, 0),
    "PACKAGED_PLAYTEST": WatchdogProfile("PACKAGED_PLAYTEST", 900, 7200, "ue", 1, 0),
    "READ_ONLY_REVIEW": WatchdogProfile("READ_ONLY_REVIEW", 900, 2700, "none", 0, 1),
    "PIPELINE_STAGE": WatchdogProfile("PIPELINE_STAGE", 1200, 14400, "none", 0, 1),
    "ORCHESTRATOR": WatchdogProfile("ORCHESTRATOR", 1200, 86400, "none", 0, 1),
}

ROLE_ROUTES: dict[str, RoleRoute] = {
    "planner": RoleRoute(
        "planner",
        "planner",
        "agents/planner.md",
        "gemini-4-neon",
        "high",
        "gemini-4-neon-high",
    ),
    "implementer": RoleRoute(
        "implementer",
        "implementer",
        "agents/implementer.md",
        "gemini-4-hydrogen",
        "high",
        "gemini-4-hydrogen-high",
    ),
    "technical-artist": RoleRoute(
        "technical-artist",
        "technical-artist",
        "agents/technical-artist.md",
        "gpt-6.3-astra",
        "high",
        "gemini-4-neon-high",
        pi_provider="openai-codex",
    ),
    "art-reviewer": RoleRoute(
        "art-reviewer",
        "art-reviewer",
        "agents/art-reviewer.md",
        "gemini-4-neon",
        "high",
        "gemini-4-neon-high",
        read_only=True,
    ),
    "code-reviewer": RoleRoute(
        "code-reviewer",
        "code-reviewer",
        "agents/code-reviewer.md",
        "gemini-4-neon",
        "high",
        "gemini-4-neon-high",
        read_only=True,
    ),
    # Legacy compatibility keys routed cleanly onto the 5 canonical roles
    "character-artist": RoleRoute(
        "character-artist",
        "technical-artist",
        "agents/technical-artist.md",
        "gpt-6.3-astra",
        "high",
        "gemini-4-neon-high",
        pi_provider="openai-codex",
    ),
    "designer": RoleRoute(
        "designer",
        "art-reviewer",
        "agents/art-reviewer.md",
        "gemini-4-neon",
        "high",
        "gemini-4-neon-high",
        read_only=True,
    ),
    "product-manager": RoleRoute(
        "product-manager",
        "planner",
        "agents/planner.md",
        "gemini-4-neon",
        "high",
        "gemini-4-neon-high",
    ),
    "pm-cold-review": RoleRoute(
        "pm-cold-review",
        "planner",
        "agents/planner.md",
        "gemini-4-neon",
        "high",
        "gemini-4-neon-high",
        pi_provider="antigravity",
        read_only=True,
    ),
    "software-architect": RoleRoute(
        "software-architect",
        "planner",
        "agents/planner.md",
        "gemini-4-neon",
        "high",
        "gemini-4-neon-high",
    ),
    "architect-cold-review": RoleRoute(
        "architect-cold-review",
        "planner",
        "agents/planner.md",
        "gemini-4-neon",
        "high",
        "gemini-4-neon-high",
        pi_provider="antigravity",
        read_only=True,
    ),
    "orchestrator": RoleRoute(
        "orchestrator",
        "planner",
        "agents/planner.md",
        "gemini-4-neon",
        "high",
        "gemini-4-neon-high",
    ),
}

ROLE_ALIASES: dict[str, str] = {
    "planner": "planner",
    "lead planner": "planner",
    "lead-planner": "planner",
    "product manager": "product-manager",
    "product-manager": "product-manager",
    "pm": "product-manager",
    "pm cold review": "pm-cold-review",
    "pm-cold-review": "pm-cold-review",
    "implementer": "implementer",
    "technical artist": "technical-artist",
    "technical-artist": "technical-artist",
    "character artist": "character-artist",
    "character-artist": "character-artist",
    "designer": "designer",
    "art reviewer": "art-reviewer",
    "art-reviewer": "art-reviewer",
    "code reviewer": "code-reviewer",
    "code-reviewer": "code-reviewer",
    "software architect": "software-architect",
    "software-architect": "software-architect",
    "architect": "software-architect",
    "architect cold review": "architect-cold-review",
    "architect-cold-review": "architect-cold-review",
    "cold review": "architect-cold-review",
    "cold-review": "architect-cold-review",
    "cold reviewer": "architect-cold-review",
    "cold-reviewer": "architect-cold-review",
    "orchestrator": "orchestrator",
}

MODEL_OVERRIDE_HEADING_RE = re.compile(
    r"^#{2,3}\s+(?:Workflow\s+Model\s+Overrides|Agent\s+Model\s+Overrides|Model\s+Overrides|Model\s+Routing)\b",
    re.IGNORECASE,
)


def _clean_md_cell(cell: str) -> str:
    return re.sub(r"\s+", " ", cell.strip().strip("`*_")).strip()


def parse_spec_model_overrides(spec_text: str) -> dict[str, dict[str, str]]:
    """Parse optional `## Workflow Model Overrides` table from a product spec.

    Expected Markdown columns: `| Role | Provider | Model | Thinking |` (case-insensitive).
    Blank cells or `default`/`-`/`—` omit that field so repo defaults remain in effect.
    """
    if not spec_text:
        return {}

    overrides: dict[str, dict[str, str]] = {}
    in_section = False
    header_cols: list[str] | None = None

    for raw_line in spec_text.splitlines():
        stripped = raw_line.strip()
        if MODEL_OVERRIDE_HEADING_RE.match(stripped):
            in_section = True
            header_cols = None
            continue
        if in_section and re.match(r"^#{1,3}\s+", stripped):
            in_section = False
            header_cols = None
            continue
        if not in_section or not stripped.startswith("|"):
            continue

        cells = [_clean_md_cell(c) for c in stripped.strip("|").split("|")]
        if not cells:
            continue
        if all(re.fullmatch(r":?-+:?", c or "-") for c in cells):
            continue

        lower_cells = [c.lower() for c in cells]
        if header_cols is None and "role" in lower_cells:
            header_cols = lower_cells
            continue

        if header_cols:
            col_map = {header_cols[i]: (cells[i] if i < len(cells) else "") for i in range(len(header_cols))}
            raw_role = col_map.get("role", "")
            provider = col_map.get("provider", "")
            model = col_map.get("model", "")
            thinking = col_map.get("thinking", "") or col_map.get("thinking level", "")
        else:
            raw_role = cells[0] if len(cells) > 0 else ""
            provider = cells[1] if len(cells) > 1 else ""
            model = cells[2] if len(cells) > 2 else ""
            thinking = cells[3] if len(cells) > 3 else ""

        role_clean = raw_role.lower()
        if role_clean not in ROLE_ALIASES:
            continue
        role_key = ROLE_ALIASES[role_clean]

        def _norm_val(val: str) -> str:
            v = val.strip()
            if not v or v.lower() in ("default", "none", "-", "—", "n/a"):
                return ""
            return v

        entry: dict[str, str] = {}
        p_val = _norm_val(provider)
        m_val = _norm_val(model)
        t_val = _norm_val(thinking).lower()
        if p_val:
            entry["provider"] = p_val
        if m_val:
            entry["model"] = m_val
        if t_val and t_val in VALID_THINKING_LEVELS:
            entry["thinking"] = t_val
        if entry:
            overrides[role_key] = entry

    return overrides


def load_run_overrides(repo_root: Path, version: str) -> dict[str, dict[str, str]]:
    """Load gitignored per-version model overrides written by pipeline.py / workflow monitor."""
    path = orchestrator_runtime_dir(repo_root) / version / "run-overrides.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    roles_raw = data.get("roles", data) if isinstance(data, dict) else {}
    sources_raw = data.get("sources") if isinstance(data, dict) and isinstance(data.get("sources"), dict) else {}
    if not isinstance(roles_raw, dict):
        return {}
    result: dict[str, dict[str, str]] = {}
    for k, v in roles_raw.items():
        if not isinstance(v, dict):
            continue
        rk = ROLE_ALIASES.get(str(k).strip().lower())
        if not rk:
            continue
        src = str(sources_raw.get(k) or sources_raw.get(rk) or "custom").strip().lower()
        if src == "default":
            continue
        clean: dict[str, str] = {}
        for field in ("provider", "model", "thinking"):
            val = str(v.get(field) or "").strip()
            if val:
                if field == "thinking" and val.lower() not in VALID_THINKING_LEVELS:
                    continue
                clean[field] = val.lower() if field == "thinking" else val
        if clean:
            result[rk] = clean
    return result


def default_models_config_path() -> Path:
    """Path where Agent Workflow Monitor persists user-configured Default Models."""
    explicit = os.environ.get("WORKFLOW_DEFAULT_MODELS_FILE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "agent-workflow-monitor" / "default-models.json"


def auto_start_config_path() -> Path:
    """Path where Agent Workflow Monitor persists per-stage Auto-Start toggles."""
    explicit = os.environ.get("WORKFLOW_AUTO_START_FILE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "agent-workflow-monitor" / "auto-start.json"


def load_stage_auto_start() -> dict[str, bool]:
    """Load persisted per-stage Auto-Start flags matching Agent Workflow Monitor."""
    defaults = {
        "PRODUCT-MANAGER": False,
        "SOFTWARE-ARCHITECT": False,
        "ORCHESTRATOR": False,
        "STAGE1-GATES": False,
        "REVIEW-DESIGN": False,
        "REVIEW-ART": False,
        "CODE-REVIEW": False,
        "RELEASE-LOCK": False,
    }
    path = auto_start_config_path()
    if not path.is_file():
        return defaults
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return defaults
    raw = data.get("stages") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return defaults
    for key in list(defaults.keys()):
        if key in raw:
            defaults[key] = bool(raw[key])
    return defaults


def load_stage_remediation_passes() -> dict[str, int]:
    """Load persisted per-stage pass counts (0..5, default 1) matching Agent Workflow Monitor."""
    defaults: dict[str, int] = {
        "PRODUCT-MANAGER": 1,
        "SOFTWARE-ARCHITECT": 1,
        "REVIEW-DESIGN": 1,
        "REVIEW-ART": 1,
        "CODE-REVIEW": 1,
    }
    path = auto_start_config_path()
    if not path.is_file():
        return defaults
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return defaults
    raw = data.get("remediation_passes") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return defaults
    for key in list(defaults.keys()):
        if key not in raw:
            continue
        val = raw[key]
        if isinstance(val, bool) or val is None:
            continue
        if isinstance(val, int):
            parsed = val
        elif isinstance(val, str) and val.strip().lstrip("+-").isdigit():
            try:
                parsed = int(val.strip())
            except ValueError:
                continue
        else:
            continue
        if 0 <= parsed <= 5:
            defaults[key] = parsed
    return defaults


def load_waive_perf_checks() -> bool:
    """Return True when video-game performance checks (PT-15 / DEC-094) are waived by the owner."""
    env_override = os.environ.get("WORKFLOW_WAIVE_PERF_CHECKS", "").strip().lower()
    if env_override in ("1", "true", "yes", "on"):
        return True
    if env_override in ("0", "false", "no", "off"):
        return False
    path = auto_start_config_path()
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if isinstance(data, dict) and "waive_perf_checks" in data:
        return bool(data.get("waive_perf_checks"))
    return False


EPHEMERAL_PI_ENV_KEYS: tuple[str, ...] = tuple(
    dict.fromkeys(("PI_CODING_AGENT_DIR", *platform_proc.EPHEMERAL_PI_ENV_KEYS))
)


def clean_pi_child_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a clean environment for child agent runs without leaked ephemeral instance/ACP state."""
    return platform_proc.clean_pi_child_env(base_env, strip_all_agent_dir=True)


_USER_DEFAULT_MODELS_LOCK = threading.Lock()
_USER_DEFAULT_MODELS_CACHE: tuple[tuple[str, int, int], dict[str, dict[str, str]]] | None = None


def load_user_default_models() -> dict[str, dict[str, str]]:
    """Load persisted user default model selections (applied below run/spec overrides, above ROLE_ROUTES)."""
    global _USER_DEFAULT_MODELS_CACHE
    path = default_models_config_path()
    try:
        st = path.stat()
    except OSError:
        return {}
    if not path.is_file():
        return {}
    sig = (str(path), st.st_mtime_ns, st.st_size)
    with _USER_DEFAULT_MODELS_LOCK:
        if _USER_DEFAULT_MODELS_CACHE is not None and _USER_DEFAULT_MODELS_CACHE[0] == sig:
            return {k: dict(v) for k, v in _USER_DEFAULT_MODELS_CACHE[1].items()}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    roles_raw = data.get("roles", data) if isinstance(data, dict) else {}
    if not isinstance(roles_raw, dict):
        return {}
    result: dict[str, dict[str, str]] = {}
    for k, v in roles_raw.items():
        if not isinstance(v, dict):
            continue
        rk = ROLE_ALIASES.get(str(k).strip().lower())
        if not rk:
            continue
        clean: dict[str, str] = {}
        for field in ("provider", "model", "thinking"):
            val = str(v.get(field) or "").strip()
            if val:
                clean[field] = val.lower() if field == "thinking" else val
        if clean.get("thinking") and clean["thinking"] not in VALID_THINKING_LEVELS:
            clean.pop("thinking", None)
        if clean:
            result[rk] = clean
    with _USER_DEFAULT_MODELS_LOCK:
        _USER_DEFAULT_MODELS_CACHE = (sig, {k: dict(v) for k, v in result.items()})
    return result


def resolve_role_routing(
    role_key: str,
    runtime: str = "auto",
    cli_provider: str | None = None,
    cli_model: str | None = None,
    cli_thinking: str | None = None,
    run_overrides: dict[str, dict[str, str]] | None = None,
    force_cli: bool = False,
) -> tuple[str, str, str]:
    """Resolve effective (provider, model, thinking).

    Default precedence: run_overrides (UI/Spec) > CLI > saved user defaults > ROLE_ROUTES so
    Orchestrator default CLI flags cannot accidentally clobber owner selections in
    `run-overrides.json`, while persisted Default Models automatically apply to all runs without
    needing per-run overrides. Pass `force_cli=True` to explicitly supersede `run-overrides.json`.
    """
    role = ROLE_ROUTES[role_key]
    ov = (run_overrides or {}).get(role_key, {})
    user_def = load_user_default_models().get(role_key, {})
    default_provider = user_def.get("provider") or role.pi_provider
    default_model = user_def.get("model") or role.pi_model
    default_thinking = user_def.get("thinking") or role.pi_thinking
    if force_cli:
        provider = cli_provider or ov.get("provider") or default_provider
        model = cli_model or ov.get("model") or default_model
        thinking = cli_thinking or ov.get("thinking") or default_thinking
    else:
        provider = ov.get("provider") or cli_provider or default_provider
        model = ov.get("model") or cli_model or default_model
        thinking = ov.get("thinking") or cli_thinking or default_thinking
    return provider, model, thinking

BINARY_LFS_EXTENSIONS: tuple[str, ...] = (
    ".uasset",
    ".umap",
    ".fbx",
    ".glb",
    ".blend",
    ".terrain",
    ".png",
    ".exr",
    ".tga",
    ".wav",
)


def normalize_role_key(raw_role: str) -> str:
    """Normalize a spec Owner label or profile name into a canonical ROLE_ROUTES key."""
    cleaned = raw_role.strip().strip("`*_").lower()
    if cleaned in ROLE_ALIASES:
        return ROLE_ALIASES[cleaned]
    raise ValueError(f"Unknown role '{raw_role}'. Expected one of: {', '.join(sorted(ROLE_ROUTES))}")


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 Z format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def find_repo_root(explicit: Path | None = None) -> Path:
    """Resolve the git repository top-level root dynamically (never hardcode user paths)."""
    if explicit is not None:
        return explicit.resolve()
    out = subprocess.check_output(
        ["git", "rev-parse", "--show-toplevel"],
        stdin=subprocess.DEVNULL,
        text=True,
    ).strip()
    return Path(out).resolve()


def resolve_primary_repo_root(repo_root: Path) -> Path:
    """If `repo_root` is a linked git worktree, resolve the primary repository root without spawning git."""
    resolved = repo_root.resolve()
    dot_git = resolved / ".git"
    if not dot_git.is_file():
        return resolved

    # Pure-Python fast path: parse `.git` (`gitdir: ...`) + `commondir`
    try:
        raw_git = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        if raw_git.startswith("gitdir:"):
            gitdir_raw = raw_git.split(":", 1)[1].strip()
            gitdir = Path(gitdir_raw)
            gitdir = gitdir.resolve() if gitdir.is_absolute() else (resolved / gitdir).resolve()
            commondir_file = gitdir / "commondir"
            if commondir_file.is_file():
                rel_common = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                if rel_common:
                    cpath = Path(rel_common)
                    common_dir = cpath.resolve() if cpath.is_absolute() else (gitdir / cpath).resolve()
                    if common_dir.is_dir():
                        return common_dir.parent if common_dir.name == ".git" else resolved
    except OSError:
        pass

    # Fallback to git only if `.git` / `commondir` was unreadable
    res = run_git(resolved, ["rev-parse", "--git-common-dir"], timeout=10)
    if res.returncode == 0 and res.stdout.strip():
        common_dir = Path(res.stdout.strip())
        if not common_dir.is_absolute():
            common_dir = (resolved / common_dir).resolve()
        else:
            common_dir = common_dir.resolve()
        if common_dir.name == ".git":
            return common_dir.parent
    return resolved


def project_profile(repo_root: Path) -> dict[str, Any]:
    """Load the normalized ``project-profile.json`` for ``repo_root``."""
    return agent_registry.load_project_profile(resolve_primary_repo_root(repo_root))


def project_worktree_prefix(repo_root: Path) -> str:
    """Return the short worktree directory prefix for ``repo_root`` from ``project-profile.json``."""
    prof = project_profile(repo_root)
    prefix = str((prof.get("project") or {}).get("short_prefix") or "").strip()
    return prefix or "proj"


def resolve_role_doc_path(repo_root: Path, role_key: str) -> str:
    """Render a project-hydrated role spec from ``zunsxl/agents`` + ``project-profile.json``.

    Writes the hydrated Markdown to ``<orch_dir>/rendered-agents/<role>.md`` so child agents
    can read a concrete file on disk; falls back to legacy ``<repo>/agents/<role>.md`` when
    no ``zunsxl/agents`` checkout is available.
    """
    primary = resolve_primary_repo_root(repo_root)
    base_role = ROLE_ROUTES[role_key].profile_name if role_key in ROLE_ROUTES else role_key
    rendered_dir = orchestrator_runtime_dir(primary) / "rendered-agents"
    written = agent_registry.write_rendered_role_profile(base_role, primary, rendered_dir)
    if written is not None and written.is_file():
        return str(written)
    legacy = primary / "agents" / f"{base_role}.md"
    if legacy.is_file():
        return f"agents/{base_role}.md"
    return f"agents/{base_role}.md"


def orchestrator_runtime_dir(repo_root: Path) -> Path:
    """Return the gitignored local orchestrator runtime directory (always anchored on primary repo root)."""
    primary = resolve_primary_repo_root(repo_root)
    prof = agent_registry.load_project_profile(primary)
    rel = str((prof.get("paths") or {}).get("orchestrator_logs") or "Saved/Logs/orchestrator").strip()
    return primary / Path(rel)


_READONLY_GIT_SUBCOMMANDS = frozenset({
    "status",
    "diff",
    "diff-index",
    "diff-files",
    "log",
    "show",
    "rev-parse",
    "rev-list",
    "merge-tree",
    "ls-files",
    "ls-tree",
    "cat-file",
    "describe",
    "grep",
})


def run_git(repo_dir: Path, args: Sequence[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    """Run a non-interactive git command inside repo_dir with explicit timeout.

    Read-only queries automatically disable git's optional index locks so background
    status/diff probes cannot leave stale .git/index.lock files or collide with active merges.
    """
    git_args = list(args)
    has_flag = "--no-optional-locks" in git_args
    first_subcmd = next((a for a in git_args if not a.startswith("-")), "")
    is_readonly = has_flag or first_subcmd in _READONLY_GIT_SUBCOMMANDS
    cmd = ["git"]
    env: dict[str, str] | None = None
    if is_readonly:
        env = dict(os.environ)
        env["GIT_OPTIONAL_LOCKS"] = "0"
        if not has_flag:
            cmd.append("--no-optional-locks")
    cmd.extend(["-C", Path(repo_dir).as_posix(), *git_args])
    return subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        check=False,
        env=env,
    )


def resolve_gitdir(worktree: Path) -> Path | None:
    """Resolve the real gitdir path for a regular checkout or linked git worktree."""
    dot_git = worktree / ".git"
    if dot_git.is_dir():
        return dot_git
    if not dot_git.is_file():
        return None
    try:
        content = dot_git.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not content.startswith("gitdir:"):
        return None
    target = Path(content.split(":", 1)[1].strip())
    return target if target.is_absolute() else (worktree / target).resolve()


def read_proc_stat(pid: int) -> dict[str, Any] | None:
    """Parse Linux /proc/<pid>/stat safely, returning None when the process no longer exists."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lparen = raw.find("(")
    rparen = raw.rfind(")")
    if lparen == -1 or rparen <= lparen:
        return None
    rest = raw[rparen + 2 :].split()
    if len(rest) < 20:
        return None
    try:
        return {
            "pid": pid,
            "comm": raw[lparen + 1 : rparen],
            "state": rest[0],
            "ppid": int(rest[1]),
            "pgid": int(rest[2]),
            "utime": int(rest[11]),
            "stime": int(rest[12]),
            "starttime": int(rest[19]),
        }
    except (ValueError, IndexError):
        return None


def read_proc_cmdline(pid: int) -> str:
    """Read NUL-delimited /proc/<pid>/cmdline as a single space-joined string."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()


def read_proc_io_bytes(pid: int) -> int | None:
    """Sum rchar + wchar from /proc/<pid>/io, returning None if unreadable."""
    try:
        text = Path(f"/proc/{pid}/io").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    total = 0
    found = False
    for line in text.splitlines():
        if not line.startswith(("rchar:", "wchar:")):
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            total += int(parts[1])
            found = True
    return total if found else None


def proc_has_env_token(pid: int, token: str) -> bool:
    """Return True if /proc/<pid>/environ contains the exact UTF-8 token."""
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return False
    return token.encode("utf-8") in raw


def normalize_boundary_pattern(raw: str) -> str:
    """Normalize a repo-relative path or glob pattern for consistent comparison."""
    cleaned = raw.strip().strip("`'\"").replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned.endswith("/") and len(cleaned) > 1:
        return posixpath.normpath(cleaned) + "/"
    return posixpath.normpath(cleaned) if cleaned else ""


def _pattern_has_glob(pattern: str) -> bool:
    return any(ch in pattern for ch in ("*", "?", "["))


def _expand_braces(pattern: str) -> list[str]:
    """Expand single-level brace expressions like Source/Game/{Public,Private}/Core/."""
    open_idx = pattern.find("{")
    close_idx = pattern.find("}", open_idx + 1) if open_idx != -1 else -1
    if open_idx == -1 or close_idx == -1:
        return [pattern]
    prefix = pattern[:open_idx]
    suffix = pattern[close_idx + 1 :]
    options = [opt.strip() for opt in pattern[open_idx + 1 : close_idx].split(",") if opt.strip()]
    expanded: list[str] = []
    for opt in options:
        expanded.extend(_expand_braces(f"{prefix}{opt}{suffix}"))
    return expanded


def expand_boundary_patterns(patterns: Sequence[str]) -> list[str]:
    """Normalize and expand brace expressions across a list of ownership patterns."""
    result: list[str] = []
    for raw in patterns:
        norm = normalize_boundary_pattern(raw)
        if not norm or norm.lower() in ("none", "n/a"):
            continue
        for item in _expand_braces(norm):
            cleaned = normalize_boundary_pattern(item)
            if cleaned and cleaned not in result:
                result.append(cleaned)
    return result


def matches_single_pattern(rel_path: str, pattern: str) -> bool:
    """Return True if repo-relative POSIX path matches a single normalized boundary pattern."""
    raw_p = str(rel_path or "").strip().strip("`'\"").replace("\\", "/")
    raw_pat = str(pattern or "").strip().strip("`'\"").replace("\\", "/")
    if not raw_p or not raw_pat:
        return False
    if raw_p.startswith("/") or raw_pat.startswith("/"):
        return False
    if ".." in [seg for seg in raw_p.split("/") if seg] or ".." in [seg for seg in raw_pat.split("/") if seg]:
        return False
    path = normalize_boundary_pattern(raw_p).rstrip("/")
    pat = normalize_boundary_pattern(raw_pat)
    if not path or not pat or path.startswith(("/", "..")) or pat.startswith(("/", "..")):
        return False
    if pat.endswith("/"):
        return path == pat[:-1] or path.startswith(pat)
    if _pattern_has_glob(pat):
        if safe_glob_match(path, pat):
            return True
        if pat.endswith("/**") and (path == pat[:-3] or path.startswith(pat[:-2])):
            return True
        return False
    return path == pat or path.startswith(pat + "/")


def matches_boundary(rel_path: str, patterns: Sequence[str]) -> bool:
    """Return True if rel_path falls inside any expanded Owns/Shared edits pattern."""
    return any(matches_single_pattern(rel_path, pat) for pat in expand_boundary_patterns(patterns))


def _literal_prefix_before_glob(pattern: str) -> str:
    """Return exact literal text before the first wildcard, or a dir prefix for non-globs."""
    cut = len(pattern)
    for ch in ("*", "?", "["):
        idx = pattern.find(ch)
        if idx != -1 and idx < cut:
            cut = idx
    if cut < len(pattern):
        return pattern[:cut]
    return pattern.rstrip("/") + "/"


def _literal_suffix_after_glob(pattern: str) -> str:
    """Return exact literal text after the last wildcard when the pattern constrains endings."""
    if not _pattern_has_glob(pattern) or pattern.endswith(("/", "/**", "/*")):
        return ""
    last_wild = max(pattern.rfind("*"), pattern.rfind("?"), pattern.rfind("]"))
    if last_wild == -1 or last_wild + 1 >= len(pattern):
        return ""
    return pattern[last_wild + 1 :]


def patterns_overlap(pat_a: str, pat_b: str) -> bool:
    """Conservatively return True if two ownership patterns can match a common file."""
    a = normalize_boundary_pattern(pat_a)
    b = normalize_boundary_pattern(pat_b)
    if not a or not b:
        return False
    if a == b:
        return True
    if matches_single_pattern(a.rstrip("/"), b) or matches_single_pattern(b.rstrip("/"), a):
        return True
    if _pattern_has_glob(a) or _pattern_has_glob(b):
        lit_a = _literal_prefix_before_glob(a)
        lit_b = _literal_prefix_before_glob(b)
        if lit_a and lit_b and not (lit_a.startswith(lit_b) or lit_b.startswith(lit_a)):
            return False
        suf_a = _literal_suffix_after_glob(a)
        suf_b = _literal_suffix_after_glob(b)
        if suf_a and suf_b and not (suf_a.endswith(suf_b) or suf_b.endswith(suf_a)):
            return False
        if not a.endswith("/") and not b.endswith("/"):
            ext_a = Path(a).suffix.lower() if not _pattern_has_glob(Path(a).suffix) else ""
            ext_b = Path(b).suffix.lower() if not _pattern_has_glob(Path(b).suffix) else ""
            if ext_a and ext_b and ext_a != ext_b:
                return False
        return True
    return False


def find_boundary_overlaps(
    patterns_a: Sequence[str],
    patterns_b: Sequence[str],
) -> list[tuple[str, str]]:
    """Return all overlapping (pattern_a, pattern_b) pairs across two boundary lists."""
    exp_a = expand_boundary_patterns(patterns_a)
    exp_b = expand_boundary_patterns(patterns_b)
    overlaps: list[tuple[str, str]] = []
    for a in exp_a:
        for b in exp_b:
            if patterns_overlap(a, b):
                overlaps.append((a, b))
    return overlaps


OUTPUT_TRUNCATED_RE = re.compile(
    rf"(?:{_PLATFORM_OUTPUT_TRUNCATED_RE.pattern})"
    r"|Response was truncated:.*output token limit|reached its output token limit"
    r"|stopReason[=:\s\"']+length\b|finish_reason[=:\s\"']+length\b"
    r"|\bMAX_TOKENS\b|\bmax_output_tokens\b",
    re.I,
)
WIP_COMMIT_RE = re.compile(r"^WIP(?:\s*[:\-(\[]|\b)", re.I)
FORBIDDEN_COMMIT_PREFIXES: tuple[str, ...] = (
    ".env.local",
    ".workflow-monitor",
    ".orchestrator/",
    "Saved/Logs/orchestrator/",
    "Binaries/",
    "Intermediate/",
    "DerivedDataCache/",
    ".venv/",
)


def detect_output_truncation(log_path: Path, max_window: int = 32768) -> bool:
    """Return True if the child log head or tail contains an output-token truncation banner."""
    if not log_path.is_file():
        return False
    try:
        size = log_path.stat().st_size
        with log_path.open("rb") as fh:
            head = fh.read(8192).decode("utf-8", errors="replace")
            if size > 8192:
                fh.seek(max(0, size - max_window))
                tail = fh.read(max_window).decode("utf-8", errors="replace")
            else:
                tail = head
    except OSError:
        return False
    return bool(OUTPUT_TRUNCATED_RE.search(head) or OUTPUT_TRUNCATED_RE.search(tail))
