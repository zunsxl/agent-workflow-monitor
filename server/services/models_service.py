"""Business logic for native model discovery (`agy` / `codex`) and user/role defaults."""

from __future__ import annotations

import datetime
import fnmatch
import json
import os
import re
import shutil
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any

from orchestrator import agent_runtime
from server import state
from server.state import (
    FALLBACK_ROLE_DEFAULTS,
    MODEL_OVERRIDE_HEADING_RE,
    MODELS_CACHE_TTL_SEC,
    PIPELINE_ROLE_ALIASES,
    PathLRUCache,
    VALID_THINKING_LEVELS,
    _MODELS_CACHE_LOCK,
    _clean_pi_child_env,
    _invalidate_project_cache,
    _snapshot_future,
    atomic_write_json,
    persistence_pipeline,
    run_cmd,
    safe_read_json,
    set_srv_attr,
    srv_attr,
    valid_cli_value,
)

_MODELS_EMPTY_CACHE_TTL_SEC = 15.0
_MODELS_LAST_TTL_SEC: float = MODELS_CACHE_TTL_SEC
_USER_DEFAULTS_WRITE_LOCK = threading.Lock()
_USER_DEFAULTS_CACHE = PathLRUCache(maxsize=16)
_PI_PROFILE_FILE_CACHE = PathLRUCache(maxsize=256)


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


def _parse_user_default_models_file(path: Path) -> dict[str, dict[str, str]]:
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
        if prov and valid_cli_value(prov):
            entry["provider"] = prov
        if mod and valid_cli_value(mod):
            entry["model"] = mod
        if think and think in VALID_THINKING_LEVELS:
            entry["thinking"] = think
        if entry:
            result[rk] = entry
    return result


def load_user_default_models() -> dict[str, dict[str, str]]:
    """Load persisted user default model selections (provider/model/thinking per role) with mtime caching."""
    path = default_models_config_path()
    try:
        st = path.stat()
    except OSError:
        _USER_DEFAULTS_CACHE.invalidate(path)
        return {}
    cached = _USER_DEFAULTS_CACHE.get_or_load(
        path,
        lambda: _parse_user_default_models_file(path),
        mtime_ns=st.st_mtime_ns,
        size=st.st_size,
    )
    return {rk: dict(cfg) for rk, cfg in cached.items()}


def save_user_default_models(
    roles_updates: dict[str, Any] | None = None,
    *,
    reset: bool = False,
    project_id: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Persist or reset user Default Models in ~/.config/agent-workflow-monitor/default-models.json."""
    path = default_models_config_path()
    if reset:
        with _USER_DEFAULTS_WRITE_LOCK:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to reset defaults: {exc}"}
            _USER_DEFAULTS_CACHE.invalidate(path)
        _invalidate_project_cache(project_id=project_id)
        return HTTPStatus.OK, {
            "ok": True,
            "reset": True,
            "path": str(path),
            "saved_defaults": {},
            "updated_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    if not isinstance(roles_updates, dict):
        return HTTPStatus.BAD_REQUEST, {"error": "Expected 'roles' object mapping role keys to {provider, model, thinking}."}

    with _USER_DEFAULTS_WRITE_LOCK:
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
                if not valid_cli_value(prov):
                    return HTTPStatus.BAD_REQUEST, {"error": f"Invalid provider '{prov}' for {rk}."}
                cur["provider"] = prov
            if mod:
                if not valid_cli_value(mod):
                    return HTTPStatus.BAD_REQUEST, {"error": f"Invalid model '{mod}' for {rk}."}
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
            atomic_write_json(path, payload, indent=2)
        except OSError as exc:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to write default models: {exc}"}
        _USER_DEFAULTS_CACHE.invalidate(path)

    _invalidate_project_cache(project_id=project_id)

    return HTTPStatus.OK, {
        "ok": True,
        "reset": False,
        "path": str(path),
        "saved_defaults": merged,
        "updated_utc": updated_utc,
    }


def _read_pi_profile_defaults(pf: Path, mtime_ns: int, size: int) -> dict[str, str]:
    def _load() -> dict[str, str]:
        data = safe_read_json(pf)
        out: dict[str, str] = {}
        if isinstance(data, dict):
            if data.get("defaultProvider"):
                out["provider"] = str(data["defaultProvider"])
            if data.get("defaultModel"):
                out["model"] = str(data["defaultModel"])
            if data.get("defaultThinkingLevel"):
                out["thinking"] = str(data["defaultThinkingLevel"])
        return out

    return _PI_PROFILE_FILE_CACHE.get_or_load(pf, _load, mtime_ns=mtime_ns, size=size)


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
    return defaults


def _merge_role_defaults(
    builtin_defaults: dict[str, dict[str, str]],
    user_saved: dict[str, dict[str, str]],
) -> dict[str, dict[str, str]]:
    defaults = {k: dict(v) for k, v in builtin_defaults.items()}
    for rk, cfg in user_saved.items():
        base = dict(defaults.get(rk) or FALLBACK_ROLE_DEFAULTS.get(rk) or {})
        base.update(cfg)
        defaults[rk] = base
    return defaults


def get_role_defaults(project_dir: Path) -> dict[str, dict[str, str]]:
    """Resolve effective role defaults (saved user defaults > repo/.pi/profiles > fallbacks)."""
    return _merge_role_defaults(get_builtin_role_defaults(project_dir), load_user_default_models())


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


_AGY_EFFORT_SUFFIX_MAP: dict[str, str] = {
    "off": "off",
    "none": "off",
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "max",
}
_DEFAULT_AGY_THINKING_LEVELS: tuple[str, ...] = ("off", "low", "medium", "high", "xhigh", "max")


def _split_agy_model_effort_suffix(model_id: str) -> tuple[str, str | None]:
    """Split a trailing '-<effort>' suffix emitted by `agy models`.

    Example: 'gemini-4-neon-high' -> ('gemini-4-neon', 'high').
    Models without an effort suffix (e.g. 'gemini-pro-orchestrator-neon') are returned unchanged.
    """
    raw = str(model_id or "").strip()
    if "-" not in raw:
        return raw, None
    base, suffix = raw.rsplit("-", 1)
    if not base:
        return raw, None
    mapped = _AGY_EFFORT_SUFFIX_MAP.get(suffix.lower())
    if mapped is not None:
        return base, mapped
    return raw, None


def _compute_models_cache_sig(agent_dir: Path) -> tuple[Any, ...]:
    custom_file = Path(os.environ["WORKFLOW_MODELS_CATALOG_FILE"]).expanduser() if os.environ.get("WORKFLOW_MODELS_CATALOG_FILE") else None
    return (
        "native-v2",
        str(agent_runtime.resolve_runtime_binary("agy") or ""),
        str(agent_runtime.resolve_runtime_binary("codex") or ""),
        _file_mtime_ns(custom_file) if custom_file else 0,
    )


def _discover_agy_cli_models() -> list[dict[str, Any]]:
    """Best-effort discovery of Antigravity models via `agy models`.

    `agy models` enumerates each model+effort variant as a separate slug
    (e.g. `gemini-4-neon-low`, `gemini-4-neon-medium`, `gemini-4-neon-high`,
    `gemini-4-neon-xhigh`). Collapse effort-suffixed slugs back into their base
    model ID and aggregate the advertised thinking levels per base model so the
    Model and Thinking selectors stay separate.
    """
    agy_bin = agent_runtime.resolve_runtime_binary("agy")
    if not agy_bin:
        return []
    try:
        out = srv_attr("run_cmd", run_cmd)([agy_bin, "models"], timeout=6.0, env=_clean_pi_child_env())
    except Exception:
        return []
    grouped: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for raw_line in (out or "").splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith(("fetching", "error:", "please sign in", "available", "model ", "---")):
            continue
        tok = line.lstrip("*-• ").split()[0].strip("`,:")
        if not tok or "/" in tok or not valid_cli_value(tok):
            continue
        if tok.lower() in ("name", "id", "provider", "description", "status"):
            continue
        base_model, effort = _split_agy_model_effort_suffix(tok)
        if not base_model or not valid_cli_value(base_model):
            continue
        key = base_model.lower()
        if key not in grouped:
            grouped[key] = {"model": base_model, "levels": set()}
            order.append(key)
        if effort is not None:
            grouped[key]["levels"].add(effort)

    found: list[dict[str, Any]] = []
    for key in order:
        info = grouped[key]
        raw_levels: set[str] = info["levels"]
        if raw_levels:
            t_levels = [lvl for lvl in VALID_THINKING_LEVELS if lvl in raw_levels]
        else:
            t_levels = list(_DEFAULT_AGY_THINKING_LEVELS)
        if not t_levels:
            t_levels = list(_DEFAULT_AGY_THINKING_LEVELS)
        found.append(
            {
                "provider": "antigravity",
                "model": info["model"],
                "thinking": t_levels != ["off"],
                "thinking_levels": t_levels,
            }
        )
    return found


def _fetch_models_catalog(agent_dir: Path, cache_sig: tuple[Any, ...]) -> dict[str, Any]:
    global _MODELS_LAST_TTL_SEC
    now = time.time()
    raw_models: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    def _add_model(entry: dict[str, Any]) -> None:
        prov = str(entry.get("provider") or "").strip()
        mod = str(entry.get("model") or "").strip()
        if not prov or not mod:
            return
        k = (prov.lower(), mod.lower())
        if k in seen_keys:
            return
        seen_keys.add(k)
        t_levels = [str(lvl).strip().lower() for lvl in (entry.get("thinking_levels") or []) if str(lvl).strip().lower() in VALID_THINKING_LEVELS]
        if not t_levels:
            t_levels = ["off", "low", "medium", "high", "xhigh"]
        raw_models.append(
            {
                "provider": prov,
                "model": mod,
                "thinking": t_levels != ["off"],
                "thinking_levels": t_levels,
            }
        )

    # 1. Optional user-provided custom models catalog JSON
    custom_raw = (os.environ.get("WORKFLOW_MODELS_CATALOG_FILE") or "").strip()
    if custom_raw:
        custom_data = safe_read_json(Path(custom_raw).expanduser())
        if isinstance(custom_data, dict) and isinstance(custom_data.get("models"), list):
            for item in custom_data["models"]:
                if isinstance(item, dict):
                    _add_model(item)
        elif isinstance(custom_data, list):
            for item in custom_data:
                if isinstance(item, dict):
                    _add_model(item)

    # 2. Live `agy models` discovery when signed in
    for item in _discover_agy_cli_models():
        _add_model(item)

    # 3. Built-in curated native models (`antigravity` + `openai-codex`)
    for item in agent_runtime.BUILTIN_NATIVE_MODELS:
        _add_model(item)

    providers: dict[str, list[str]] = {}
    model_thinking_levels: dict[str, list[str]] = {}
    union_thinking: set[str] = set()
    for entry in raw_models:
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
        "models": raw_models,
        "model_thinking_levels": model_thinking_levels,
        "thinking_levels": ordered_thinking,
        "scoped": False,
    }

    with _MODELS_CACHE_LOCK:
        _MODELS_LAST_TTL_SEC = MODELS_CACHE_TTL_SEC if providers else _MODELS_EMPTY_CACHE_TTL_SEC
        set_srv_attr("_MODELS_CACHE", (now, cache_sig, catalog))
    return catalog


def prewarm_models_async() -> None:
    """Safely prewarm Pi's model catalog in the background if not already cached."""
    agent_dir = _pi_agent_dir()
    cache_sig = _compute_models_cache_sig(agent_dir)
    now = time.time()
    with _MODELS_CACHE_LOCK:
        cur_cache = srv_attr("_MODELS_CACHE", state._MODELS_CACHE)
        ttl = _MODELS_LAST_TTL_SEC if cur_cache else MODELS_CACHE_TTL_SEC
        if cur_cache and cur_cache[1] == cache_sig and (now - cur_cache[0]) < ttl:
            return
    try:
        srv_attr("_snapshot_future", _snapshot_future)(
            ("models-catalog", cache_sig),
            lambda: _fetch_models_catalog(agent_dir, cache_sig),
            0,
            background=True,
        )
    except Exception:
        pass


def list_available_models(project_dir: Path, *, pipeline: str = "standard") -> dict[str, Any]:
    """Return available providers/models limited to Pi's /models catalog (enabledModels scope when set)."""
    now = time.time()
    agent_dir = _pi_agent_dir()
    cache_sig = _compute_models_cache_sig(agent_dir)
    catalog: dict[str, Any] | None = None
    stale_catalog: dict[str, Any] | None = None

    with _MODELS_CACHE_LOCK:
        cur_cache = srv_attr("_MODELS_CACHE", state._MODELS_CACHE)
        if cur_cache and cur_cache[1] == cache_sig:
            ttl = _MODELS_LAST_TTL_SEC if cur_cache[2].get("providers") else _MODELS_EMPTY_CACHE_TTL_SEC
            if (now - cur_cache[0]) < ttl:
                catalog = cur_cache[2]
            elif cur_cache[2].get("providers"):
                stale_catalog = cur_cache[2]

    if catalog is None:
        if stale_catalog is not None:
            # Stale-while-revalidate when config signature is unchanged
            srv_attr("_snapshot_future", _snapshot_future)(
                ("models-catalog", cache_sig),
                lambda: _fetch_models_catalog(agent_dir, cache_sig),
                0,
                background=True,
            )
            catalog = stale_catalog
        else:
            # Coalesce concurrent misses synchronously via _snapshot_future
            catalog = srv_attr("_snapshot_future", _snapshot_future)(
                ("models-catalog", cache_sig),
                lambda: _fetch_models_catalog(agent_dir, cache_sig),
                0,
            ).result()

    pipeline_mode = _normalize_pipeline_mode(pipeline)
    if pipeline_mode == "persistence":
        builtin_defaults = persistence_pipeline.get_builtin_persistence_default_models()
        saved_defaults = persistence_pipeline.load_persistence_default_models()
        defaults = persistence_pipeline.get_effective_persistence_default_models()
        defaults_path = str(persistence_pipeline.persistence_default_models_config_path())
    else:
        builtin_defaults = get_builtin_role_defaults(project_dir)
        saved_defaults = load_user_default_models()
        defaults = _merge_role_defaults(builtin_defaults, saved_defaults)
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
