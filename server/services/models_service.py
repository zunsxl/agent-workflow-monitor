"""Business logic for model discovery, Pi catalog scoping, and user/repo role defaults."""

from __future__ import annotations

import datetime
import fnmatch
import json
import os
import re
import shutil
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any

from server import state
from server.state import (
    FALLBACK_ROLE_DEFAULTS,
    MODEL_OVERRIDE_HEADING_RE,
    MODELS_CACHE_TTL_SEC,
    PIPELINE_ROLE_ALIASES,
    VALID_THINKING_LEVELS,
    _CACHE,
    _CACHE_LOCK,
    _MODELS_CACHE_LOCK,
    _clean_pi_child_env,
    persistence_pipeline,
    run_cmd,
    safe_read_json,
    set_srv_attr,
    srv_attr,
)


def parse_spec_model_overrides(spec_text: str) -> dict[str, dict[str, str]]:
    """Parse optional `## Workflow Model Overrides` table from a product spec."""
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

        cells = [re.sub(r"\s+", " ", c.strip().strip("`*_")).strip() for c in stripped.strip("|").split("|")]
        if not cells or all(re.fullmatch(r":?-+:?", c or "-") for c in cells):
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

        role_key = PIPELINE_ROLE_ALIASES.get(raw_role.lower())
        if not role_key:
            continue

        def _norm(val: str) -> str:
            v = val.strip()
            return "" if (not v or v.lower() in ("default", "none", "-", "—", "n/a")) else v

        entry: dict[str, str] = {}
        p_val = _norm(provider)
        m_val = _norm(model)
        t_val = _norm(thinking).lower()
        if p_val:
            entry["provider"] = p_val
        if m_val:
            entry["model"] = m_val
        if t_val in VALID_THINKING_LEVELS:
            entry["thinking"] = t_val
        if entry:
            overrides[role_key] = entry

    return overrides


def default_models_config_path() -> Path:
    """Path where user-configured Default Models are persisted across restarts."""
    explicit = os.environ.get("WORKFLOW_DEFAULT_MODELS_FILE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "agent-workflow-monitor" / "default-models.json"


def load_user_default_models() -> dict[str, dict[str, str]]:
    """Load persisted user default model selections (provider/model/thinking per role)."""
    path = default_models_config_path()
    data = safe_read_json(path)
    if not isinstance(data, dict):
        return {}
    raw_roles = data.get("roles", data)
    if not isinstance(raw_roles, dict):
        return {}
    result: dict[str, dict[str, str]] = {}
    for k, v in raw_roles.items():
        if not isinstance(v, dict):
            continue
        rk = PIPELINE_ROLE_ALIASES.get(str(k).strip().lower())
        if not rk:
            continue
        entry: dict[str, str] = {}
        prov = str(v.get("provider") or "").strip()
        mod = str(v.get("model") or "").strip()
        think = str(v.get("thinking") or "").strip().lower()
        if prov:
            entry["provider"] = prov
        if mod:
            entry["model"] = mod
        if think and think in VALID_THINKING_LEVELS:
            entry["thinking"] = think
        if entry:
            result[rk] = entry
    return result


def save_user_default_models(
    roles_updates: dict[str, Any] | None = None,
    *,
    reset: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Persist or reset user Default Models in ~/.config/agent-workflow-monitor/default-models.json."""
    path = default_models_config_path()
    cache = srv_attr("_CACHE", _CACHE)
    if reset:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to reset defaults: {exc}"}
        with _CACHE_LOCK:
            cache.clear()
        return HTTPStatus.OK, {
            "ok": True,
            "reset": True,
            "path": str(path),
            "saved_defaults": {},
            "updated_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    if not isinstance(roles_updates, dict):
        return HTTPStatus.BAD_REQUEST, {"error": "Expected 'roles' object mapping role keys to {provider, model, thinking}."}

    existing = load_user_default_models()
    merged: dict[str, dict[str, str]] = {rk: dict(cfg) for rk, cfg in existing.items()}

    for raw_role, cfg in roles_updates.items():
        rk = PIPELINE_ROLE_ALIASES.get(str(raw_role).strip().lower())
        if not rk:
            continue
        if cfg is None:
            merged.pop(rk, None)
            continue
        if not isinstance(cfg, dict):
            continue
        cur = dict(merged.get(rk) or FALLBACK_ROLE_DEFAULTS.get(rk) or {})
        prov = str(cfg.get("provider") or "").strip()
        mod = str(cfg.get("model") or "").strip()
        think = str(cfg.get("thinking") or "").strip().lower()
        if prov:
            cur["provider"] = prov
        if mod:
            cur["model"] = mod
        if think:
            if think not in VALID_THINKING_LEVELS:
                return HTTPStatus.BAD_REQUEST, {"error": f"Invalid thinking level '{think}' for {rk}."}
            cur["thinking"] = think
        if cur.get("provider") and cur.get("model") and cur.get("thinking"):
            merged[rk] = {
                "provider": cur["provider"],
                "model": cur["model"],
                "thinking": cur["thinking"],
            }

    updated_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "updated_utc": updated_utc,
        "roles": merged,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to write default models: {exc}"}

    with _CACHE_LOCK:
        cache.clear()

    return HTTPStatus.OK, {
        "ok": True,
        "reset": False,
        "path": str(path),
        "saved_defaults": merged,
        "updated_utc": updated_utc,
    }


def get_builtin_role_defaults(project_dir: Path) -> dict[str, dict[str, str]]:
    """Resolve built-in repo/toolkit role defaults before applying saved user defaults."""
    defaults = {k: dict(v) for k, v in FALLBACK_ROLE_DEFAULTS.items()}
    load_mods_fn = srv_attr("load_orchestrator_modules")
    mods = load_mods_fn(project_dir) if load_mods_fn is not None else None
    if mods and hasattr(mods["common"], "ROLE_ROUTES"):
        for rk, route in mods["common"].ROLE_ROUTES.items():
            defaults[rk] = {
                "provider": getattr(route, "pi_provider", "antigravity"),
                "model": getattr(route, "pi_model", "gemini-4-neon"),
                "thinking": getattr(route, "pi_thinking", "high"),
            }
    profiles_dir = project_dir / ".pi" / "profiles"
    if profiles_dir.is_dir():
        for rk in list(defaults.keys()):
            pf = profiles_dir / f"{rk}.json"
            if not pf.is_file():
                continue
            data = safe_read_json(pf)
            if isinstance(data, dict):
                if data.get("defaultProvider"):
                    defaults[rk]["provider"] = str(data["defaultProvider"])
                if data.get("defaultModel"):
                    defaults[rk]["model"] = str(data["defaultModel"])
                if data.get("defaultThinkingLevel"):
                    defaults[rk]["thinking"] = str(data["defaultThinkingLevel"])
    return defaults


def get_role_defaults(project_dir: Path) -> dict[str, dict[str, str]]:
    """Resolve effective role defaults (saved user defaults > repo/.pi/profiles > fallbacks)."""
    defaults = get_builtin_role_defaults(project_dir)
    user_saved = load_user_default_models()
    for rk, cfg in user_saved.items():
        base = dict(defaults.get(rk) or FALLBACK_ROLE_DEFAULTS.get(rk) or {})
        base.update(cfg)
        defaults[rk] = base
    return defaults


def _pi_agent_dir() -> Path:
    """Resolve the real Pi agent configuration directory (~/.pi/agent or PI_CODING_AGENT_DIR)."""
    env = _clean_pi_child_env()
    raw = str(env.get("PI_CODING_AGENT_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".pi" / "agent"


def _file_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _split_model_thinking_suffix(pattern: str) -> tuple[str, str | None]:
    """Split an optional ':<thinking>' suffix from a Pi model pattern."""
    if ":" not in pattern:
        return pattern, None
    base, suffix = pattern.rsplit(":", 1)
    lvl = suffix.strip().lower()
    if lvl in VALID_THINKING_LEVELS:
        return base, lvl
    return pattern, None


def _load_pi_model_metadata(agent_dir: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """Load per-model reasoning and thinkingLevelMap metadata from Pi's models-store.json and models.json."""
    meta: dict[tuple[str, str], dict[str, Any]] = {}

    store_data = safe_read_json(agent_dir / "models-store.json")
    if isinstance(store_data, dict):
        for prov_name, prov_cfg in store_data.items():
            if not isinstance(prov_cfg, dict):
                continue
            models_arr = prov_cfg.get("models")
            if not isinstance(models_arr, list):
                continue
            for item in models_arr:
                if not isinstance(item, dict):
                    continue
                mod_id = str(item.get("id") or "").strip()
                prov = str(item.get("provider") or prov_name or "").strip()
                if not prov or not mod_id:
                    continue
                entry: dict[str, Any] = {"reasoning": bool(item.get("reasoning", False))}
                if isinstance(item.get("thinkingLevelMap"), dict):
                    entry["thinkingLevelMap"] = dict(item["thinkingLevelMap"])
                meta[(prov.lower(), mod_id.lower())] = entry

    models_json = safe_read_json(agent_dir / "models.json")
    if isinstance(models_json, dict) and isinstance(models_json.get("providers"), dict):
        for prov_name, prov_cfg in models_json["providers"].items():
            if not isinstance(prov_cfg, dict):
                continue
            prov = str(prov_name).strip()
            if not prov:
                continue
            custom_models = prov_cfg.get("models")
            if isinstance(custom_models, list):
                for item in custom_models:
                    if not isinstance(item, dict):
                        continue
                    mod_id = str(item.get("id") or "").strip()
                    if not mod_id:
                        continue
                    key = (prov.lower(), mod_id.lower())
                    cur = dict(meta.get(key) or {"reasoning": bool(item.get("reasoning", False))})
                    if "reasoning" in item:
                        cur["reasoning"] = bool(item["reasoning"])
                    if isinstance(item.get("thinkingLevelMap"), dict):
                        merged_tmap = dict(cur.get("thinkingLevelMap") or {})
                        merged_tmap.update(item["thinkingLevelMap"])
                        cur["thinkingLevelMap"] = merged_tmap
                    meta[key] = cur
            overrides = prov_cfg.get("modelOverrides")
            if isinstance(overrides, dict):
                for mod_id, ov in overrides.items():
                    if not isinstance(ov, dict):
                        continue
                    key = (prov.lower(), str(mod_id).strip().lower())
                    cur = dict(meta.get(key) or {"reasoning": True})
                    if "reasoning" in ov:
                        cur["reasoning"] = bool(ov["reasoning"])
                    if isinstance(ov.get("thinkingLevelMap"), dict):
                        merged_tmap = dict(cur.get("thinkingLevelMap") or {})
                        merged_tmap.update(ov["thinkingLevelMap"])
                        cur["thinkingLevelMap"] = merged_tmap
                    meta[key] = cur

    return meta


def _compute_model_thinking_levels(
    meta: dict[str, Any] | None,
    *,
    fallback_thinking: bool = True,
) -> list[str]:
    """Compute supported thinking levels for a model, matching Pi's getSupportedThinkingLevels."""
    if meta is not None:
        if not meta.get("reasoning", False):
            return ["off"]
        tmap = meta.get("thinkingLevelMap")
        if isinstance(tmap, dict):
            levels: list[str] = []
            for lvl in VALID_THINKING_LEVELS:
                if lvl in tmap and tmap[lvl] is None:
                    continue
                if lvl in ("xhigh", "max") and lvl not in tmap:
                    continue
                levels.append(lvl)
            return levels or ["off"]
        return ["off", "minimal", "low", "medium", "high"]
    if not fallback_thinking:
        return ["off"]
    return ["off", "minimal", "low", "medium", "high", "xhigh"]


def _load_pi_enabled_models(agent_dir: Path) -> list[str]:
    """Load Pi's scoped/enabled models list from settings.json (the /models selector scope)."""
    settings = safe_read_json(agent_dir / "settings.json")
    if not isinstance(settings, dict):
        return []
    raw = settings.get("enabledModels")
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if isinstance(item, str) and str(item).strip()]


def _filter_models_by_pi_scope(
    models_list: list[dict[str, Any]],
    enabled_patterns: list[str],
    meta_map: dict[tuple[str, str], dict[str, Any]],
) -> list[dict[str, Any]]:
    """Filter available models to those matching Pi's enabledModels (/models) scope."""
    if not enabled_patterns:
        return list(models_list)

    scoped: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def _add(entry: dict[str, Any]) -> None:
        key = (str(entry["provider"]).lower(), str(entry["model"]).lower())
        if key not in seen:
            seen.add(key)
            scoped.append(entry)

    for raw_pattern in enabled_patterns:
        base, _ = _split_model_thinking_suffix(raw_pattern.strip())
        if not base:
            continue
        base_low = base.lower()
        is_glob = any(ch in base for ch in ("*", "?", "["))
        matches: list[dict[str, Any]] = []

        if models_list:
            if is_glob:
                # Exact match first (handles model IDs containing brackets)
                exact = [
                    m for m in models_list
                    if f"{m['provider']}/{m['model']}".lower() == base_low
                    or str(m["model"]).lower() == base_low
                ]
                if exact:
                    matches = exact
                else:
                    matches = [
                        m for m in models_list
                        if fnmatch.fnmatchcase(f"{m['provider']}/{m['model']}".lower(), base_low)
                        or fnmatch.fnmatchcase(str(m["model"]).lower(), base_low)
                    ]
            elif "/" in base:
                matches = [
                    m for m in models_list
                    if f"{m['provider']}/{m['model']}".lower() == base_low
                ]
            else:
                exact = [m for m in models_list if str(m["model"]).lower() == base_low]
                if exact:
                    matches = exact
                else:
                    matches = [m for m in models_list if base_low in str(m["model"]).lower()]

            for m in matches:
                _add(m)
        elif "/" in base and not is_glob:
            # Fallback when `pi` binary isn't installed in this environment: synthesize literal provider/model
            prov, mod = base.split("/", 1)
            prov, mod = prov.strip(), mod.strip()
            if prov and mod:
                meta = meta_map.get((prov.lower(), mod.lower()))
                t_levels = _compute_model_thinking_levels(meta, fallback_thinking=True)
                _add(
                    {
                        "provider": prov,
                        "model": mod,
                        "thinking": t_levels != ["off"],
                        "thinking_levels": t_levels,
                    }
                )

    return scoped


def _normalize_pipeline_mode(raw: str | None) -> str:
    val = str(raw or "").strip().lower()
    if val in ("persistence", "v2"):
        return "persistence"
    return "standard"


def list_available_models(project_dir: Path, *, pipeline: str = "standard") -> dict[str, Any]:
    """Return available providers/models limited to Pi's /models catalog (enabledModels scope when set)."""
    now = time.time()
    agent_dir = _pi_agent_dir()
    cache_sig = (
        str(agent_dir),
        _file_mtime_ns(agent_dir / "settings.json"),
        _file_mtime_ns(agent_dir / "models-store.json"),
        _file_mtime_ns(agent_dir / "models.json"),
    )
    catalog: dict[str, Any] | None = None
    with _MODELS_CACHE_LOCK:
        cur_cache = srv_attr("_MODELS_CACHE", state._MODELS_CACHE)
        if cur_cache and cur_cache[1] == cache_sig and (now - cur_cache[0]) < MODELS_CACHE_TTL_SEC:
            catalog = cur_cache[2]

    if catalog is None:
        meta_map = _load_pi_model_metadata(agent_dir)
        enabled_patterns = _load_pi_enabled_models(agent_dir)
        raw_models: list[dict[str, Any]] = []
        pi_bin = shutil.which("pi")
        if pi_bin:
            out = srv_attr("run_cmd", run_cmd)([pi_bin, "--list-models"], timeout=8.0, env=_clean_pi_child_env())
            for line in out.splitlines():
                stripped = line.strip()
                if not stripped or stripped.lower().startswith("provider "):
                    continue
                parts = stripped.split()
                if len(parts) >= 2:
                    prov, mod = parts[0], parts[1]
                    cli_thinking = (parts[4].lower() == "yes") if len(parts) >= 5 else True
                    meta = meta_map.get((prov.lower(), mod.lower()))
                    t_levels = _compute_model_thinking_levels(meta, fallback_thinking=cli_thinking)
                    raw_models.append(
                        {
                            "provider": prov,
                            "model": mod,
                            "thinking": t_levels != ["off"],
                            "thinking_levels": t_levels,
                        }
                    )

        filtered_models = _filter_models_by_pi_scope(raw_models, enabled_patterns, meta_map)
        providers: dict[str, list[str]] = {}
        model_thinking_levels: dict[str, list[str]] = {}
        union_thinking: set[str] = set()
        for entry in filtered_models:
            prov, mod = entry["provider"], entry["model"]
            providers.setdefault(prov, [])
            if mod not in providers[prov]:
                providers[prov].append(mod)
            t_levels = list(entry.get("thinking_levels") or ["off"])
            model_thinking_levels[f"{prov}/{mod}"] = t_levels
            union_thinking.update(t_levels)

        ordered_thinking = [lvl for lvl in VALID_THINKING_LEVELS if lvl in union_thinking] or list(VALID_THINKING_LEVELS)
        catalog = {
            "providers": providers,
            "models": filtered_models,
            "model_thinking_levels": model_thinking_levels,
            "thinking_levels": ordered_thinking,
            "scoped": bool(enabled_patterns),
        }
        with _MODELS_CACHE_LOCK:
            set_srv_attr("_MODELS_CACHE", (now, cache_sig, catalog))

    pipeline_mode = _normalize_pipeline_mode(pipeline)
    if pipeline_mode == "persistence":
        builtin_defaults = persistence_pipeline.get_builtin_persistence_default_models()
        saved_defaults = persistence_pipeline.load_persistence_default_models()
        defaults = persistence_pipeline.get_effective_persistence_default_models()
        defaults_path = str(persistence_pipeline.persistence_default_models_config_path())
    else:
        builtin_defaults = get_builtin_role_defaults(project_dir)
        saved_defaults = load_user_default_models()
        defaults = get_role_defaults(project_dir)
        defaults_path = str(default_models_config_path())

    providers_out: dict[str, list[str]] = {k: list(v) for k, v in catalog["providers"].items()}
    model_thinking_out: dict[str, list[str]] = {k: list(v) for k, v in catalog["model_thinking_levels"].items()}
    thinking_levels_out = list(catalog["thinking_levels"])

    if pipeline_mode == "persistence":
        if "persistent" not in thinking_levels_out:
            thinking_levels_out.append("persistent")
        for key, levels in list(model_thinking_out.items()):
            if key.startswith("openai-codex/") and "persistent" not in levels:
                model_thinking_out[key] = list(levels) + ["persistent"]
        # Ensure built-in codex model is selectable in Persistence even if not in Pi's enabledModels
        for cfg in list(defaults.values()) + list(builtin_defaults.values()):
            p, m = cfg["provider"], cfg["model"]
            if p == "openai-codex":
                providers_out.setdefault(p, [])
                if m not in providers_out[p]:
                    providers_out[p].append(m)
                pm_key = f"{p}/{m}"
                if pm_key not in model_thinking_out:
                    model_thinking_out[pm_key] = ["low", "medium", "high", "xhigh", "persistent"]
                elif "persistent" not in model_thinking_out[pm_key]:
                    model_thinking_out[pm_key] = list(model_thinking_out[pm_key]) + ["persistent"]

    # Only fall back to role defaults if Pi's /models catalog could not be discovered at all
    if not providers_out:
        for cfg in list(defaults.values()) + list(builtin_defaults.values()):
            p, m = cfg["provider"], cfg["model"]
            providers_out.setdefault(p, [])
            if m not in providers_out[p]:
                providers_out[p].append(m)

    return {
        "pipeline": pipeline_mode,
        "providers": providers_out,
        "models": catalog["models"],
        "model_thinking_levels": model_thinking_out,
        "thinking_levels": thinking_levels_out,
        "scoped": bool(catalog.get("scoped", False)),
        "defaults": defaults,
        "builtin_defaults": builtin_defaults,
        "saved_defaults": saved_defaults,
        "defaults_path": defaults_path,
    }
