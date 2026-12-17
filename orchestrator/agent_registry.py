#!/usr/bin/env python3
"""Project-agnostic agent registry and project-profile hydration engine.

Consumes canonical agnostic agent profiles from ``zunsxl/agents`` (``registry.json``
and ``agents/*.md``) and combines them with a target repository's ``project-profile.json``
to produce hydrated, project-specific role instructions at runtime.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sys
import threading
from pathlib import Path
from typing import Any, Sequence

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from platform_proc import atomic_write_text as _atomic_write_text  # noqa: E402

MONITOR_ROOT = Path(__file__).resolve().parent.parent
PLACEHOLDER_RE = re.compile(r"\{\{([A-Z0-9_]+)\}\}")

_CACHE_LOCK = threading.Lock()
_AGENTS_REGISTRY_CACHE: dict[tuple[str, int, int, int], dict[str, Any]] = {}
_PROJECT_PROFILE_CACHE: dict[tuple[str, str, int, int], dict[str, Any]] = {}
_RENDER_ROLE_CACHE: dict[tuple[str, str, int, int, str, str], dict[str, Any]] = {}

DEFAULT_FILLER_KEYS: tuple[str, ...] = (
    "PROJECT_NAME",
    "PROJECT_OVERVIEW",
    "ENGINE_AND_TOOLCHAIN",
    "CODEBASE_LAYOUT",
    "ARCHITECTURE_RULES",
    "ART_DIRECTION_SUMMARY",
    "ASSET_PIPELINE",
    "CHARACTER_PIPELINE",
    "SCALABILITY_AND_PERFORMANCE",
    "VERIFICATION_COMMANDS",
    "QUALITY_GATES",
    "REVIEW_AND_RELEASE_ARTIFACTS",
    "GOVERNANCE_DOCS",
)

# Structural fallback used only when a zunsxl/agents checkout is not available on disk
# (e.g., isolated unit test fixtures). Contains zero model/provider/project coupling.
FALLBACK_REGISTRY: dict[str, Any] = {
    "schemaVersion": 1,
    "placeholderSyntax": "{{KEY}}",
    "fillerKeys": list(DEFAULT_FILLER_KEYS),
    "roles": [
        {
            "id": "product-manager",
            "name": "Product Manager",
            "category": "planning",
            "ui_group": "Pipeline Leadership",
            "read_only": False,
            "profile": "agents/product-manager.md",
            "description": "Product specifications, art inventories, and decision records.",
            "stages": ["PRODUCT-MANAGER"],
        },
        {
            "id": "software-architect",
            "name": "Software Architect",
            "category": "planning",
            "ui_group": "Pipeline Leadership",
            "read_only": False,
            "profile": "agents/software-architect.md",
            "description": "Technical, pipeline, contract, and execution-plan specifications.",
            "stages": ["SOFTWARE-ARCHITECT"],
        },
        {
            "id": "orchestrator",
            "name": "Orchestrator",
            "category": "orchestration",
            "ui_group": "Pipeline Leadership",
            "read_only": False,
            "profile": "agents/orchestrator.md",
            "description": "Ticket-DAG streaming, auditing, reviews, and automated releases.",
            "stages": ["ORCHESTRATOR", "RELEASE-LOCK"],
        },
        {
            "id": "overseer",
            "name": "Overseer",
            "category": "observer",
            "ui_group": "External Pipeline Observer",
            "read_only": True,
            "control_plane": True,
            "profile": "agents/overseer.md",
            "description": "External pipeline observer and control-plane supervisor.",
            "stages": [],
        },
        {
            "id": "designer",
            "name": "Designer",
            "category": "execution",
            "ui_group": "Execution Specialists",
            "read_only": False,
            "profile": "agents/designer.md",
            "description": "Visual direction, look-lock decks, 2D source art, and capture reviews.",
            "stages": ["REVIEW-DESIGN"],
        },
        {
            "id": "implementer",
            "name": "Implementer",
            "category": "execution",
            "ui_group": "Execution Specialists",
            "read_only": False,
            "profile": "agents/implementer.md",
            "description": "Scoped implementation tickets, coupling hooks, and automated tests.",
            "stages": [],
        },
        {
            "id": "technical-artist",
            "name": "Technical Artist",
            "category": "execution",
            "ui_group": "Execution Specialists",
            "read_only": False,
            "profile": "agents/technical-artist.md",
            "description": "3D/procedural asset pipelines, shaders, lighting, VFX, and imports.",
            "stages": [],
        },
        {
            "id": "character-artist",
            "name": "Character Artist",
            "category": "execution",
            "ui_group": "Execution Specialists",
            "read_only": False,
            "profile": "agents/character-artist.md",
            "description": "Modular 3D characters, rigs, cloth, shaders, and animations.",
            "stages": [],
        },
        {
            "id": "art-reviewer",
            "name": "Art Reviewer",
            "category": "review",
            "ui_group": "Review & Quality Gates",
            "read_only": True,
            "profile": "agents/art-reviewer.md",
            "description": "Cold read-only visual likeness, framing, and provenance reviewer.",
            "stages": ["REVIEW-ART"],
        },
        {
            "id": "code-reviewer",
            "name": "Code Reviewer",
            "category": "review",
            "ui_group": "Review & Quality Gates",
            "read_only": False,
            "profile": "agents/code-reviewer.md",
            "description": "Active single-pass engineering review for correctness and DRY.",
            "stages": ["CODE-REVIEW"],
        },
        {
            "id": "art-auditor",
            "name": "Art Auditor",
            "category": "audit",
            "ui_group": "Standalone Audits",
            "read_only": True,
            "profile": "agents/art-auditor.md",
            "description": "Deep read-only technical art and pipeline gap auditor.",
            "stages": [],
        },
        {
            "id": "performance-auditor",
            "name": "Performance Auditor",
            "category": "audit",
            "ui_group": "Standalone Audits",
            "read_only": True,
            "profile": "agents/performance-auditor.md",
            "description": "Deep profiling, scalability, and tech-debt auditor.",
            "stages": [],
        },
    ],
    "role_aliases": [
        {
            "id": "pm-cold-review",
            "base_role": "product-manager",
            "name": "PM Cold Reviewer",
            "category": "review",
            "ui_group": "Pipeline Leadership",
            "read_only": True,
            "stages": ["PM-COLD-REVIEW"],
            "description": "Read-only cold review pass over a product specification.",
        },
        {
            "id": "architect-cold-review",
            "base_role": "software-architect",
            "name": "Architect Cold Reviewer",
            "category": "review",
            "ui_group": "Pipeline Leadership",
            "read_only": True,
            "stages": ["ARCHITECT-COLD-REVIEW"],
            "description": "Read-only cold review pass over a technical specification.",
        },
        {
            "id": "overseer-remediator",
            "base_role": "overseer",
            "name": "Overseer Remediator",
            "category": "observer",
            "ui_group": "External Pipeline Observer",
            "read_only": False,
            "stages": [],
            "description": "Escalation remediation pass triggered by Overseer.",
        },
    ],
    "stages": {
        "primary": [
            "PRODUCT-MANAGER",
            "SOFTWARE-ARCHITECT",
            "ORCHESTRATOR",
            "STAGE1-GATES",
            "REVIEW-DESIGN",
            "REVIEW-ART",
            "CODE-REVIEW",
            "RELEASE-LOCK",
        ],
        "post_execution": [
            "STAGE1-GATES",
            "REVIEW-DESIGN",
            "REVIEW-ART",
            "CODE-REVIEW",
            "RELEASE-LOCK",
        ],
        "nested_cold_reviews": [
            "PM-COLD-REVIEW",
            "ARCHITECT-COLD-REVIEW",
        ],
        "remediation_pass_stages": [
            "REVIEW-DESIGN",
            "REVIEW-ART",
        ],
    },
}

DEFAULT_PROJECT_PROFILE: dict[str, Any] = {
    "schemaVersion": 1,
    "project": {
        "name": "",
        "slug": "",
        "short_prefix": "",
        "description": "",
        "domain": "software",
        "engine": "",
        "primary_languages": [],
        "version_file": "VERSION",
        "release_artifact_prefix": "",
    },
    "paths": {
        "orchestrator_logs": "Saved/Logs/orchestrator",
        "look_lock_logs": "Saved/Logs/look-lock",
        "specs_dir": "docs/specs",
        "references_dir": "docs/references",
        "previews_dir": "Saved/Previews",
        "playtest_captures_dir": "Saved/PlaytestCaptures",
        "playtest_dir": "tests/playtest",
        "playtest_baselines_dir": "tests/playtest/baselines",
        "art_source_dir": "ArtSource",
        "staging_dir": "Staging",
        "content_dir": "Content",
        "source_dir": "Source",
        "config_dir": "Config",
        "decisions_doc": "docs/decisions.md",
        "vision_doc": "docs/vision.md",
        "scope_doc": "docs/scope.md",
        "art_direction_doc": "docs/art-direction.md",
        "art_manifest_doc": "ArtSource/ART_README.md",
        "media_roots": ["docs/references", "Saved/Previews", "tests/playtest"],
        "allowed_root_files": ["VERSION", "project-profile.json", ".clang-format", ".gitignore"],
    },
    "build": {
        "project_file_glob": "",
        "verify_script": "tools/verify-all.sh",
        "quality_gates_script": "quality-gates/run_gates.py",
        "perf_profile_script": "tools/perf/run_perf_profile.py",
        "engine_import_script": "",
        "playtest_script": "",
        "mirror_sync_script": "",
        "mirror_dir_env_key": "",
        "mirror_enable_env_key": "",
        "ddc_dir_env_key": "",
        "playtest_config_env_key": "",
        "build_cache_dirs": [],
        "env_var_prefixes": [],
    },
    "process_patterns": {
        "engine_tools": [],
        "art_tools": [],
        "test_patterns": [],
    },
    "review_artifacts": {
        "design_review_pattern": "tests/playtest/{version}-visual-review.md",
        "art_review_glob": "tests/playtest/{version}-art-review*.md",
        "baseline_dir_pattern": "tests/playtest/baselines/{version}",
        "look_lock_cover_subtitle": "Visual Look-Lock Review Deck",
        "art_audit_pattern": "docs/art_audit_findings_{version}.md",
        "perf_audit_pattern": "docs/perf_audit_findings_{version}.md",
    },
    "agents": {
        "enabled_roles": [],
        "art_pipeline_enabled": False,
        "character_pipeline_enabled": False,
    },
    "sections": {},
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = copy.deepcopy(val)
    return merged


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(name or "").strip().lower()).strip("-")
    return slug or "project"


def resolve_agents_dir(
    agents_dir: Path | str | None = None,
    scan_roots: Sequence[Path | str] | None = None,
) -> Path | None:
    """Locate the local ``zunsxl/agents`` checkout containing ``registry.json`` and ``agents/``."""
    candidates: list[Path] = []
    if agents_dir:
        candidates.append(Path(agents_dir).expanduser())
    env_dir = str(os.environ.get("WORKFLOW_AGENTS_DIR") or "").strip()
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    if scan_roots:
        for root in scan_roots:
            root_path = Path(root).expanduser()
            candidates.append(root_path / "agents")
    # Default sibling checkout next to agent-workflow-monitor (e.g. /mnt/d/Development/agents)
    candidates.append(MONITOR_ROOT.parent / "agents")

    seen: set[str] = set()
    for cand in candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)
        if (resolved / "registry.json").is_file() and (resolved / "agents").is_dir():
            return resolved
    # Second pass: tolerate a directory containing agents/*.md even before registry.json exists
    for cand in candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if (resolved / "agents").is_dir() and any((resolved / "agents").glob("*.md")):
            return resolved
    return None


def parse_frontmatter(markdown_text: str) -> tuple[dict[str, Any], str]:
    """Parse lightweight YAML frontmatter from an agnostic agent Markdown profile."""
    if not markdown_text.startswith("---\n"):
        return {}, markdown_text
    end_idx = markdown_text.find("\n---\n", 4)
    if end_idx == -1:
        return {}, markdown_text
    raw_fm = markdown_text[4:end_idx]
    body = markdown_text[end_idx + 5 :].lstrip("\n")
    meta: dict[str, Any] = {}
    current_list_key: str | None = None
    for raw_line in raw_fm.splitlines():
        line = raw_line.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.startswith("  - ") or line.startswith("- "):
            if current_list_key is not None:
                item = line.split("-", 1)[1].strip().strip('"').strip("'")
                meta.setdefault(current_list_key, []).append(item)
            continue
        if ":" in line:
            key, val = line.split(":", 1)
            key = key.strip()
            val = val.strip()
            if val == "":
                meta[key] = []
                current_list_key = key
            elif val == "[]":
                meta[key] = []
                current_list_key = None
            elif val.lower() in ("true", "false"):
                meta[key] = val.lower() == "true"
                current_list_key = None
            else:
                meta[key] = val.strip('"').strip("'")
                current_list_key = None
    return meta, body


def load_agents_registry(
    agents_dir: Path | str | None = None,
    scan_roots: Sequence[Path | str] | None = None,
) -> dict[str, Any]:
    """Load the role/alias/stage catalog from ``zunsxl/agents/registry.json`` with stat-keyed caching."""
    resolved = resolve_agents_dir(agents_dir=agents_dir, scan_roots=scan_roots)
    reg_mtime_ns = 0
    reg_size = 0
    agents_sub_mtime_ns = 0
    if resolved is not None:
        reg_file = resolved / "registry.json"
        try:
            st = reg_file.stat()
            reg_mtime_ns = st.st_mtime_ns
            reg_size = st.st_size
        except OSError:
            pass
        try:
            agents_sub_mtime_ns = (resolved / "agents").stat().st_mtime_ns
        except OSError:
            pass

    cache_key = (str(resolved) if resolved is not None else "", reg_mtime_ns, reg_size, agents_sub_mtime_ns)
    with _CACHE_LOCK:
        cached = _AGENTS_REGISTRY_CACHE.get(cache_key)
        if cached is not None:
            return copy.deepcopy(cached)

    raw = copy.deepcopy(FALLBACK_REGISTRY)
    source = "fallback"
    if resolved is not None and (resolved / "registry.json").is_file():
        try:
            loaded = json.loads((resolved / "registry.json").read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("roles"), list):
                raw = loaded
                source = str(resolved / "registry.json")
        except (OSError, json.JSONDecodeError):
            pass

    role_map: dict[str, dict[str, Any]] = {}
    for entry in raw.get("roles") or []:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        rid = str(entry["id"]).strip()
        item = dict(entry)
        item["base_role"] = rid
        item["is_alias"] = False
        if resolved is not None and item.get("profile"):
            profile_path = resolved / str(item["profile"])
            item["profile_path"] = str(profile_path) if profile_path.is_file() else ""
        else:
            item["profile_path"] = ""
        role_map[rid] = item

    for alias in raw.get("role_aliases") or []:
        if not isinstance(alias, dict) or not alias.get("id"):
            continue
        aid = str(alias["id"]).strip()
        base_id = str(alias.get("base_role") or aid).strip()
        base = role_map.get(base_id, {})
        item = dict(base)
        item.update(alias)
        item["id"] = aid
        item["base_role"] = base_id
        item["is_alias"] = True
        role_map[aid] = item

    all_role_ids = [str(r["id"]) for r in (raw.get("roles") or []) if isinstance(r, dict) and r.get("id")]
    for alias in raw.get("role_aliases") or []:
        if isinstance(alias, dict) and alias.get("id") and str(alias["id"]) not in all_role_ids:
            all_role_ids.append(str(alias["id"]))

    result = {
        "agents_dir": str(resolved) if resolved is not None else "",
        "source": source,
        "schemaVersion": int(raw.get("schemaVersion", 1) or 1),
        "fillerKeys": list(raw.get("fillerKeys") or DEFAULT_FILLER_KEYS),
        "roles": list(raw.get("roles") or []),
        "role_aliases": list(raw.get("role_aliases") or []),
        "role_map": role_map,
        "all_role_ids": all_role_ids,
        "stages": dict(raw.get("stages") or FALLBACK_REGISTRY["stages"]),
    }
    with _CACHE_LOCK:
        if len(_AGENTS_REGISTRY_CACHE) >= 128:
            _AGENTS_REGISTRY_CACHE.clear()
        _AGENTS_REGISTRY_CACHE[cache_key] = copy.deepcopy(result)
    return result


def load_project_profile(project_root: Path | str | None) -> dict[str, Any]:
    """Load and normalize ``<project_root>/project-profile.json`` with safe generic defaults and stat caching."""
    if project_root is None:
        base = copy.deepcopy(DEFAULT_PROJECT_PROFILE)
        base["_loaded"] = False
        base["_path"] = ""
        return base

    root = Path(project_root).expanduser().resolve()
    profile_path = root / "project-profile.json"
    mtime_ns = 0
    size = 0
    has_file = False
    try:
        st = profile_path.stat()
        if profile_path.is_file():
            mtime_ns = st.st_mtime_ns
            size = st.st_size
            has_file = True
    except OSError:
        pass

    cache_key = (str(root), str(profile_path) if has_file else "", mtime_ns, size)
    with _CACHE_LOCK:
        cached = _PROJECT_PROFILE_CACHE.get(cache_key)
        if cached is not None:
            return copy.deepcopy(cached)

    base = copy.deepcopy(DEFAULT_PROJECT_PROFILE)
    loaded = False
    if has_file:
        try:
            raw = json.loads(profile_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                base = _deep_merge(base, raw)
                loaded = True
        except (OSError, json.JSONDecodeError):
            pass

    proj = base["project"]
    if not str(proj.get("name") or "").strip():
        proj["name"] = root.name
    if not str(proj.get("slug") or "").strip():
        proj["slug"] = _slugify(root.name)
    if not str(proj.get("short_prefix") or "").strip():
        proj["short_prefix"] = re.sub(r"[^a-z0-9]", "", proj["slug"])[:12] or "proj"
    if not str(proj.get("release_artifact_prefix") or "").strip():
        proj["release_artifact_prefix"] = re.sub(r"[^A-Za-z0-9_-]+", "", proj["name"]) or proj["slug"]

    # Ensure look-lock cover subtitle reflects project name when not explicitly set
    review = base["review_artifacts"]
    if not loaded or not str(review.get("look_lock_cover_subtitle") or "").strip():
        review["look_lock_cover_subtitle"] = f"{proj['name']} • Visual Look-Lock Review Deck"

    base["_loaded"] = loaded
    base["_path"] = str(profile_path) if loaded else ""
    with _CACHE_LOCK:
        if len(_PROJECT_PROFILE_CACHE) >= 256:
            _PROJECT_PROFILE_CACHE.clear()
        _PROJECT_PROFILE_CACHE[cache_key] = copy.deepcopy(base)
    return base


def has_project_profile(project_root: Path | str | None) -> bool:
    if project_root is None:
        return False
    return (Path(project_root) / "project-profile.json").is_file()


def _resolve_role_template_candidate(
    role_id: str,
    agents_dir: Path | str | None = None,
    scan_roots: Sequence[Path | str] | None = None,
    project_root: Path | str | None = None,
) -> tuple[dict[str, Any], Path | None, str]:
    """Locate the first existing role template file without reading its body."""
    reg = load_agents_registry(agents_dir=agents_dir, scan_roots=scan_roots)
    entry = reg["role_map"].get(role_id) or {}
    base_role = str(entry.get("base_role") or role_id).strip()
    profile_path_str = str(entry.get("profile_path") or "")

    candidates: list[Path] = []
    if profile_path_str:
        candidates.append(Path(profile_path_str))
    if reg.get("agents_dir"):
        candidates.append(Path(reg["agents_dir"]) / "agents" / f"{base_role}.md")
    # Compatibility fallback for legacy/synthetic test fixtures that still ship local agents/<role>.md
    if project_root is not None:
        candidates.append(Path(project_root) / "agents" / f"{base_role}.md")

    for path in candidates:
        if path.is_file():
            return dict(entry), path, str(reg.get("source") or "")
    return dict(entry), None, str(reg.get("source") or "")


def _load_raw_role_template(
    role_id: str,
    agents_dir: Path | str | None = None,
    scan_roots: Sequence[Path | str] | None = None,
    project_root: Path | str | None = None,
) -> tuple[dict[str, Any], str, str]:
    """Return ``(metadata, body_template, source_path)`` for ``role_id``."""
    entry, path, _ = _resolve_role_template_candidate(
        role_id,
        agents_dir=agents_dir,
        scan_roots=scan_roots,
        project_root=project_root,
    )
    if path is not None:
        try:
            raw_text = path.read_text(encoding="utf-8")
            meta, body = parse_frontmatter(raw_text)
            merged_meta = dict(entry)
            merged_meta.update(meta)
            return merged_meta, body, str(path)
        except OSError:
            pass
    return dict(entry), "", ""


def build_filler_context(project_profile: dict[str, Any]) -> dict[str, str]:
    """Construct the ``{{KEY}} -> value`` substitution map from a normalized project profile."""
    proj = project_profile.get("project") or {}
    sections = project_profile.get("sections") or {}
    ctx: dict[str, str] = {
        "PROJECT_NAME": str(proj.get("name") or "Target Project"),
    }
    for key in DEFAULT_FILLER_KEYS:
        if key == "PROJECT_NAME":
            continue
        val = sections.get(key)
        if isinstance(val, str) and val.strip():
            ctx[key] = val.strip()
        elif isinstance(val, list) and val:
            ctx[key] = "\n".join(str(x) for x in val)
    # Also include any custom extra keys declared in sections
    for key, val in sections.items():
        if key not in ctx and isinstance(val, str) and val.strip():
            ctx[key] = val.strip()
    return ctx


def _hash_project_profile(profile: dict[str, Any]) -> str:
    raw = json.dumps(profile, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def render_role_profile(
    role_id: str,
    project_root: Path | str | None = None,
    *,
    agents_dir: Path | str | None = None,
    scan_roots: Sequence[Path | str] | None = None,
    project_profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Hydrate an agnostic role template from ``zunsxl/agents`` using ``project-profile.json``.

    Returns a dictionary containing ``role_id``, ``meta``, ``source_path``, ``rendered``,
    and ``missing_keys``. Results are cached by ``(role_key, role_mtime, profile_hash)``.
    """
    profile = project_profile if project_profile is not None else load_project_profile(project_root)
    profile_hash = _hash_project_profile(profile)
    entry, tpl_path, reg_source = _resolve_role_template_candidate(
        role_id,
        agents_dir=agents_dir,
        scan_roots=scan_roots,
        project_root=project_root,
    )
    tpl_mtime_ns = 0
    tpl_size = 0
    tpl_path_str = ""
    if tpl_path is not None:
        tpl_path_str = str(tpl_path)
        try:
            st = tpl_path.stat()
            tpl_mtime_ns = st.st_mtime_ns
            tpl_size = st.st_size
        except OSError:
            tpl_path = None
            tpl_path_str = ""

    cache_key = (role_id, tpl_path_str, tpl_mtime_ns, tpl_size, profile_hash, reg_source)
    with _CACHE_LOCK:
        cached = _RENDER_ROLE_CACHE.get(cache_key)
        if cached is not None:
            return copy.deepcopy(cached)

    meta = dict(entry)
    body = ""
    source_path = tpl_path_str
    if tpl_path is not None:
        try:
            raw_text = tpl_path.read_text(encoding="utf-8")
            fm_meta, body = parse_frontmatter(raw_text)
            meta.update(fm_meta)
        except OSError:
            body = ""
            source_path = ""

    if not body:
        result = {
            "role_id": role_id,
            "meta": meta,
            "source_path": source_path,
            "rendered": "",
            "missing_keys": [],
        }
    else:
        ctx = build_filler_context(profile)
        missing: list[str] = []

        def _replace(match: re.Match[str]) -> str:
            key = match.group(1)
            if key in ctx and ctx[key]:
                return ctx[key]
            if key not in missing:
                missing.append(key)
            return f"_Not specified in project-profile.json (`{key}`); inspect repository docs directly._"

        rendered = PLACEHOLDER_RE.sub(_replace, body)
        result = {
            "role_id": role_id,
            "meta": meta,
            "source_path": source_path,
            "rendered": rendered,
            "missing_keys": missing,
        }

    with _CACHE_LOCK:
        if len(_RENDER_ROLE_CACHE) >= 256:
            _RENDER_ROLE_CACHE.clear()
        _RENDER_ROLE_CACHE[cache_key] = copy.deepcopy(result)
    return result


def write_rendered_role_profile(
    role_id: str,
    project_root: Path | str,
    dest_dir: Path | str,
    *,
    agents_dir: Path | str | None = None,
    scan_roots: Sequence[Path | str] | None = None,
) -> Path | None:
    """Render and atomically write a project-hydrated role spec to ``<dest_dir>/<role_id>.md``."""
    result = render_role_profile(
        role_id,
        project_root,
        agents_dir=agents_dir,
        scan_roots=scan_roots,
    )
    rendered = result.get("rendered") or ""
    if not rendered.strip():
        return None
    out_dir = Path(dest_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{role_id}.md"
    if out_path.is_file():
        try:
            if out_path.read_text(encoding="utf-8") == rendered:
                return out_path
        except OSError:
            pass
    _atomic_write_text(out_path, rendered)
    return out_path
