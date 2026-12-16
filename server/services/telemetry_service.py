"""Business logic for provider quota usage, machine resource telemetry, and token accounting."""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from server import state
from server.state import (
    AGY_STALE_FALLBACK_SEC,
    SYSTEM_USAGE_CACHE_TTL_SEC,
    USAGE_CACHE_TTL_SEC,
    VERSION_DIR_RE,
    _AGY_LAST_GOOD_LOCK,
    _CPU_SAMPLE_LOCK,
    _SYSTEM_USAGE_CACHE,
    _SYSTEM_USAGE_CACHE_LOCK,
    _TOKEN_FILE_CACHE,
    _TOKEN_FILE_CACHE_LOCK,
    _TOKEN_FILE_CACHE_MAX,
    _USAGE_CACHE,
    _USAGE_CACHE_LOCK,
    _clean_pi_child_env,
    parse_iso_utc,
    run_cmd,
    safe_read_json,
    set_srv_attr,
    srv_attr,
)


def _format_window_label(seconds: int | None) -> str:
    if not seconds or seconds <= 0:
        return ""
    if seconds % 86400 == 0:
        return f"{seconds // 86400}d"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    return f"{max(1, seconds // 60)}m"


def _fetch_codex_quota_bars() -> list[dict[str, Any]]:
    """Fetch live OpenAI Codex quota usage via local OAuth token (never exposes secrets)."""
    auth_path = Path.home() / ".pi" / "agent" / "auth.json"
    if not auth_path.is_file():
        return []
    auth = safe_read_json(auth_path)
    if not isinstance(auth, dict):
        return []
    codex = auth.get("openai-codex")
    if not isinstance(codex, dict) or not codex.get("access"):
        return []

    req = urllib.request.Request(
        "https://chatgpt.com/backend-api/wham/usage",
        headers={
            "Authorization": f"Bearer {codex['access']}",
            "ChatGPT-Account-Id": str(codex.get("accountId") or ""),
            "Accept": "application/json",
            "User-Agent": "agent-workflow-monitor/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=6.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return [{
            "id": "codex-primary",
            "provider": "openai-codex",
            "label": "OpenAI Codex",
            "status": "error",
            "error": "Auth expired (re-login)" if exc.code in (401, 403) else f"HTTP {exc.code}",
        }]
    except Exception:
        return [{
            "id": "codex-primary",
            "provider": "openai-codex",
            "label": "OpenAI Codex",
            "status": "error",
            "error": "Unreachable",
        }]

    plan = str(data.get("plan_type") or "").strip()
    rl = data.get("rate_limit") or {}
    bars: list[dict[str, Any]] = []
    now = time.time()

    for idx, win_key in enumerate(("primary_window", "secondary_window")):
        win = rl.get(win_key)
        if not isinstance(win, dict):
            continue
        used_pct = float(win.get("used_percent") or 0.0)
        used_pct = max(0.0, min(100.0, used_pct))
        rem_pct = round(100.0 - used_pct, 1)
        win_lbl = _format_window_label(win.get("limit_window_seconds"))
        reset_after = win.get("reset_after_seconds")
        reset_at = win.get("reset_at")
        reset_utc = None
        if isinstance(reset_at, (int, float)) and reset_at > 0:
            reset_utc = datetime.datetime.fromtimestamp(reset_at, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if reset_after is None:
                reset_after = max(0, int(reset_at - now))
        suffix = f" ({win_lbl})" if win_lbl else ""
        bars.append({
            "id": f"codex-{win_key}",
            "provider": "openai-codex",
            "label": f"OpenAI Codex{suffix}",
            "detail": plan,
            "used_pct": round(used_pct, 1),
            "remaining_pct": rem_pct,
            "reset_in_sec": int(reset_after) if isinstance(reset_after, (int, float)) else None,
            "reset_at_utc": reset_utc,
            "status": "ok",
        })
    return bars


def _parse_agy_usage_output(stdout: str, now: float | None = None) -> list[dict[str, Any]]:
    """Parse tab-separated `agy usage` output into structured Antigravity quota bars."""
    ts_now = time.time() if now is None else now
    parsed: list[tuple[str, int, dict[str, Any]]] = []
    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "\t" in raw_line:
            parts = [p.strip() for p in raw_line.split("\t")]
        else:
            parts = [p.strip() for p in re.split(r"\s{2,}", line)]
        if len(parts) < 3:
            continue
        pool_raw, win_raw, pct_raw = parts[0], parts[1], parts[2]
        reset_raw = parts[3] if len(parts) >= 4 else ""
        pct_match = re.search(r"(\d+(?:\.\d+)?)\s*%", pct_raw)
        if not pct_match:
            continue
        val = max(0.0, min(100.0, float(pct_match.group(1))))
        win_low = win_raw.lower()
        if "used" in win_low and "remaining" not in win_low:
            used_pct = round(val, 1)
            rem_pct = round(100.0 - used_pct, 1)
        else:
            rem_pct = round(val, 1)
            used_pct = round(100.0 - rem_pct, 1)

        pool_low = pool_raw.lower()
        if "gemini" in pool_low:
            short_pool, pool_slug = "Gemini", "gemini"
        elif "claude" in pool_low and "gpt" in pool_low:
            short_pool, pool_slug = "Claude & GPT", "claude-gpt"
        elif "claude" in pool_low:
            short_pool, pool_slug = "Claude", "claude"
        else:
            short_pool = pool_raw or "Models"
            pool_slug = re.sub(r"[^a-z0-9]+", "-", pool_low).strip("-") or "pool"

        if "five hour" in win_low or "5 hour" in win_low or "5h" in win_low:
            win_short, win_slug, win_order = "5h", "5h", 0
        elif "weekly" in win_low or "7 day" in win_low or "7d" in win_low:
            win_short, win_slug, win_order = "7d", "7d", 1
        elif "daily" in win_low or "24h" in win_low or "24 hour" in win_low:
            win_short, win_slug, win_order = "24h", "24h", 0
        else:
            win_short = win_raw
            win_slug = re.sub(r"[^a-z0-9]+", "-", win_low).strip("-")
            win_order = 2

        reset_ts = parse_iso_utc(reset_raw) if reset_raw else None
        reset_in = max(0, int(reset_ts - ts_now)) if reset_ts is not None else None
        label = f"Antigravity · {short_pool} ({win_short})" if win_short else f"Antigravity · {short_pool}"
        bar_id = f"antigravity-{pool_slug}-{win_slug}" if win_slug else f"antigravity-{pool_slug}"
        parsed.append(
            (
                short_pool,
                win_order,
                {
                    "id": bar_id,
                    "provider": "antigravity",
                    "label": label,
                    "detail": "",
                    "used_pct": used_pct,
                    "remaining_pct": rem_pct,
                    "reset_in_sec": reset_in,
                    "reset_at_utc": reset_raw or None,
                    "status": "ok",
                },
            )
        )
    parsed.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in parsed]


def _find_agy_cli() -> str | None:
    agy_bin = shutil.which("agy")
    if agy_bin:
        return agy_bin
    local_bin = Path.home() / ".local" / "bin" / "agy"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    return None


def _fetch_antigravity_quota_bars_via_cli() -> tuple[bool, list[dict[str, Any]] | None]:
    """Fetch Antigravity quota pools strictly via the official `agy usage` CLI (Section 6 compliant)."""
    agy_bin = srv_attr("_find_agy_cli", _find_agy_cli)()
    if not agy_bin:
        return False, None
    try:
        proc = subprocess.run(
            [agy_bin, "usage"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=8,
            check=False,
            env=_clean_pi_child_env(),
        )
    except Exception:
        return True, None
    if proc.returncode != 0:
        return True, None
    bars = _parse_agy_usage_output(proc.stdout)
    return True, (bars if bars else None)


def _fetch_antigravity_quota_bars() -> list[dict[str, Any]]:
    """Fetch live Antigravity quota pools strictly via the official `agy usage` CLI (no direct OAuth token use)."""
    cli_installed, cli_bars = _fetch_antigravity_quota_bars_via_cli()
    now = time.monotonic()
    if cli_bars:
        with _AGY_LAST_GOOD_LOCK:
            set_srv_attr("_AGY_LAST_GOOD_BARS", (now, [dict(b) for b in cli_bars]))
        return cli_bars
    if not cli_installed:
        return []
    with _AGY_LAST_GOOD_LOCK:
        cached = srv_attr("_AGY_LAST_GOOD_BARS", state._AGY_LAST_GOOD_BARS)
    if cached and (now - cached[0]) < AGY_STALE_FALLBACK_SEC:
        stale_bars: list[dict[str, Any]] = []
        for item in cached[1]:
            copy = dict(item)
            copy["detail"] = "cached" if not copy.get("detail") else f"{copy['detail']} (cached)"
            stale_bars.append(copy)
        return stale_bars
    return [{
        "id": "antigravity-error",
        "provider": "antigravity",
        "label": "Antigravity",
        "status": "error",
        "error": "Unavailable (run agy login / agy usage)",
    }]


def _read_cpu_percent() -> float | None:
    try:
        def _sample() -> tuple[int, int]:
            line = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0]
            vals = [int(x) for x in line.split()[1:9]]
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
            total = sum(vals)
            return idle, total

        with _CPU_SAMPLE_LOCK:
            prev = srv_attr("_PREV_CPU_SAMPLE", state._PREV_CPU_SAMPLE)
        if prev is None:
            s1 = _sample()
            time.sleep(0.08)
            s2 = _sample()
        else:
            s1 = prev
            s2 = _sample()
        with _CPU_SAMPLE_LOCK:
            set_srv_attr("_PREV_CPU_SAMPLE", s2)
        d_total = s2[1] - s1[1]
        d_idle = s2[0] - s1[0]
        if d_total <= 0:
            return 0.0
        return round(max(0.0, min(100.0, (1.0 - (d_idle / d_total)) * 100.0)), 1)
    except Exception:
        return None


def _collect_system_usage_bars(project_dir: Path) -> list[dict[str, Any]]:
    """Collect local CPU, RAM, Disk, and NVIDIA GPU/VRAM usage bars (zero third-party deps)."""
    bars: list[dict[str, Any]] = []

    cpu_pct = _read_cpu_percent()
    if cpu_pct is not None:
        bars.append({
            "id": "sys-cpu",
            "label": "CPU",
            "used_pct": cpu_pct,
            "detail": f"{cpu_pct:.0f}%",
        })

    try:
        meminfo: dict[str, int] = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                meminfo[parts[0].rstrip(":")] = int(parts[1])
        total_kb = meminfo.get("MemTotal", 0)
        avail_kb = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
        if total_kb > 0:
            used_kb = max(0, total_kb - avail_kb)
            ram_pct = round((used_kb / total_kb) * 100.0, 1)
            bars.append({
                "id": "sys-ram",
                "label": "RAM",
                "used_pct": ram_pct,
                "detail": f"{used_kb / (1024 * 1024):.1f}/{total_kb / (1024 * 1024):.0f} GB",
            })
    except Exception:
        pass

    smi = shutil.which("nvidia-smi")
    if smi:
        out = srv_attr("run_cmd", run_cmd)(
            [smi, "--query-gpu=name,utilization.gpu,memory.used,memory.total", "--format=csv,noheader,nounits"],
            timeout=2.0,
        ).strip()
        if out:
            first_line = out.splitlines()[0]
            parts = [p.strip() for p in first_line.split(",")]
            if len(parts) >= 4:
                gpu_name = parts[0].replace("NVIDIA GeForce ", "")
                try:
                    gpu_util = float(parts[1])
                    vram_used = float(parts[2])
                    vram_tot = float(parts[3])
                    vram_pct = round((vram_used / vram_tot) * 100.0, 1) if vram_tot > 0 else 0.0
                    bars.append({
                        "id": "sys-gpu",
                        "label": f"GPU ({gpu_name})",
                        "used_pct": round(gpu_util, 1),
                        "detail": f"{gpu_util:.0f}%",
                    })
                    bars.append({
                        "id": "sys-vram",
                        "label": "VRAM",
                        "used_pct": vram_pct,
                        "detail": f"{vram_used / 1024:.1f}/{vram_tot / 1024:.0f} GB",
                    })
                except ValueError:
                    pass

    try:
        du = shutil.disk_usage(project_dir if project_dir.exists() else Path.home())
        if du.total > 0:
            disk_pct = round((du.used / du.total) * 100.0, 1)
            bars.append({
                "id": "sys-disk",
                "label": "Disk",
                "used_pct": disk_pct,
                "detail": f"{du.free / (1024 ** 3):.0f} GB free",
            })
    except Exception:
        pass

    return bars


def collect_usage_snapshot(project_dir: Path, force_refresh: bool = False) -> dict[str, Any]:
    """Return cached provider quota bars + lightly cached machine resource bars."""
    now = time.time()
    key = str(project_dir.resolve())
    providers_data: list[dict[str, Any]] | None = None
    checked_utc: str | None = None
    usage_cache = srv_attr("_USAGE_CACHE", _USAGE_CACHE)

    if not force_refresh:
        with _USAGE_CACHE_LOCK:
            cached = usage_cache.get(key)
            if cached and (now - cached[0]) < USAGE_CACHE_TTL_SEC:
                providers_data = cached[1]["providers"]
                checked_utc = cached[1]["checked_utc"]

    if providers_data is None:
        codex_fn = srv_attr("_fetch_codex_quota_bars", _fetch_codex_quota_bars)
        agy_fn = srv_attr("_fetch_antigravity_quota_bars", _fetch_antigravity_quota_bars)
        providers_data = codex_fn() + agy_fn()
        checked_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with _USAGE_CACHE_LOCK:
            usage_cache[key] = (now, {"providers": providers_data, "checked_utc": checked_utc})

    system_bars: list[dict[str, Any]] | None = None
    if not force_refresh:
        with _SYSTEM_USAGE_CACHE_LOCK:
            sys_cached = _SYSTEM_USAGE_CACHE.get(key)
            if sys_cached and (now - sys_cached[0]) < SYSTEM_USAGE_CACHE_TTL_SEC:
                system_bars = sys_cached[1]
    if system_bars is None:
        system_bars = _collect_system_usage_bars(project_dir)
        with _SYSTEM_USAGE_CACHE_LOCK:
            _SYSTEM_USAGE_CACHE[key] = (now, system_bars)

    return {
        "checked_utc": checked_utc,
        "providers": providers_data,
        "system": system_bars,
    }


def _empty_token_bucket() -> dict[str, Any]:
    return {
        "input": 0,
        "output": 0,
        "cache_read": 0,
        "cache_write": 0,
        "reasoning": 0,
        "total_tokens": 0,
        "cost_usd": 0.0,
        "max_context_tokens": 0,
        "calls": 0,
        "turns": 0,
        "runs": 0,
        "wasted_tokens": 0,
        "wasted_cost_usd": 0.0,
        "first_call_input": 0,
        "first_call_cache_read": 0,
        "cache_hit_pct": 0.0,
        "first_call_cache_hit_pct": None,
    }


def _finalize_token_bucket(b: dict[str, Any]) -> dict[str, Any]:
    out = dict(b)
    out["cost_usd"] = round(float(out.get("cost_usd") or 0.0), 6)
    out["wasted_cost_usd"] = round(float(out.get("wasted_cost_usd") or 0.0), 6)
    denom = int(out["input"]) + int(out["cache_read"]) + int(out["cache_write"])
    out["cache_hit_pct"] = round((int(out["cache_read"]) / denom) * 100.0, 1) if denom > 0 else 0.0
    fc_denom = int(out.get("first_call_input") or 0) + int(out.get("first_call_cache_read") or 0)
    out["first_call_cache_hit_pct"] = (
        round((int(out["first_call_cache_read"]) / fc_denom) * 100.0, 1) if fc_denom > 0 else None
    )
    out.pop("first_call_input", None)
    out.pop("first_call_cache_read", None)
    return out


def _merge_token_bucket(dst: dict[str, Any], src: dict[str, Any]) -> None:
    for k in ("input", "output", "cache_read", "cache_write", "reasoning", "total_tokens",
              "calls", "turns", "runs", "wasted_tokens", "first_call_input", "first_call_cache_read"):
        dst[k] = int(dst.get(k) or 0) + int(src.get(k) or 0)
    dst["cost_usd"] = float(dst.get("cost_usd") or 0.0) + float(src.get("cost_usd") or 0.0)
    dst["wasted_cost_usd"] = float(dst.get("wasted_cost_usd") or 0.0) + float(src.get("wasted_cost_usd") or 0.0)
    dst["max_context_tokens"] = max(int(dst.get("max_context_tokens") or 0), int(src.get("max_context_tokens") or 0))


def _parse_session_jsonl_usage(path: Path) -> dict[str, Any]:
    """Parse Pi session JSONL token & cost telemetry (mtime/size cached)."""
    try:
        st = path.stat()
    except OSError:
        return {"bucket": _empty_token_bucket(), "models": {}}
    ckey = (str(path), st.st_mtime_ns, st.st_size)
    with _TOKEN_FILE_CACHE_LOCK:
        cached = _TOKEN_FILE_CACHE.get(ckey)
        if cached is not None:
            return cached

    bucket = _empty_token_bucket()
    bucket["runs"] = 1
    models: dict[str, dict[str, Any]] = {}
    awaiting_first_call = False

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") != "message":
                    continue
                msg = obj.get("message")
                if not isinstance(msg, dict):
                    continue
                role = msg.get("role")
                if role == "user":
                    bucket["turns"] += 1
                    awaiting_first_call = True
                elif role == "assistant":
                    u = msg.get("usage")
                    if not isinstance(u, dict):
                        continue
                    inp = int(u.get("input") or 0)
                    out = int(u.get("output") or 0)
                    cr = int(u.get("cacheRead") or 0)
                    cw = int(u.get("cacheWrite") or 0)
                    reas = int(u.get("reasoning") or 0)
                    tot = int(u.get("totalTokens") or (inp + out + cr + cw))
                    cost_obj = u.get("cost")
                    cost = float(cost_obj.get("total") or 0.0) if isinstance(cost_obj, dict) else float(cost_obj or 0.0)
                    ctx = inp + cr + cw
                    bucket["input"] += inp
                    bucket["output"] += out
                    bucket["cache_read"] += cr
                    bucket["cache_write"] += cw
                    bucket["reasoning"] += reas
                    bucket["total_tokens"] += tot
                    bucket["cost_usd"] += cost
                    bucket["calls"] += 1
                    if ctx > bucket["max_context_tokens"]:
                        bucket["max_context_tokens"] = ctx
                    if awaiting_first_call and (inp + cr) > 0:
                        bucket["first_call_input"] += inp
                        bucket["first_call_cache_read"] += cr
                        awaiting_first_call = False
                    mkey = f"{msg.get('provider') or 'unknown'}/{msg.get('model') or 'unknown'}"
                    mb = models.setdefault(mkey, _empty_token_bucket())
                    mb["input"] += inp
                    mb["output"] += out
                    mb["cache_read"] += cr
                    mb["cache_write"] += cw
                    mb["reasoning"] += reas
                    mb["total_tokens"] += tot
                    mb["cost_usd"] += cost
                    mb["calls"] += 1
                    if ctx > mb["max_context_tokens"]:
                        mb["max_context_tokens"] = ctx
    except OSError:
        pass

    result = {"bucket": bucket, "models": models}
    with _TOKEN_FILE_CACHE_LOCK:
        if len(_TOKEN_FILE_CACHE) >= _TOKEN_FILE_CACHE_MAX:
            _TOKEN_FILE_CACHE.clear()
        _TOKEN_FILE_CACHE[ckey] = result
    return result


def _parse_worker_usage_json(path: Path) -> dict[str, Any] | None:
    """Parse per-run worker usage JSON written by dispatch.py / pipeline.py --mode json."""
    try:
        st = path.stat()
    except OSError:
        return None
    ckey = (str(path), st.st_mtime_ns, st.st_size)
    with _TOKEN_FILE_CACHE_LOCK:
        cached = _TOKEN_FILE_CACHE.get(ckey)
        if cached is not None:
            return cached
    data = safe_read_json(path)
    if not isinstance(data, dict):
        return None
    inp = int(data.get("input") or 0)
    out = int(data.get("output") or 0)
    cr = int(data.get("cache_read") or data.get("cacheRead") or 0)
    cw = int(data.get("cache_write") or data.get("cacheWrite") or 0)
    reas = int(data.get("reasoning") or 0)
    tot = int(data.get("total_tokens") or data.get("totalTokens") or (inp + out + cr + cw))
    cost = float(data.get("cost_usd") or data.get("cost") or 0.0)
    rc = data.get("exit_code")
    wasted = bool(
        data.get("wasted")
        or (rc is not None and rc != 0)
        or str(data.get("exit_reason") or "").strip() not in ("", "ok")
    )
    bucket = _empty_token_bucket()
    bucket.update({
        "input": inp,
        "output": out,
        "cache_read": cr,
        "cache_write": cw,
        "reasoning": reas,
        "total_tokens": tot,
        "cost_usd": cost,
        "max_context_tokens": int(data.get("max_context_tokens") or 0),
        "calls": int(data.get("calls") or 0),
        "turns": int(data.get("turns") or 0),
        "runs": 1,
        "wasted_tokens": tot if wasted else 0,
        "wasted_cost_usd": cost if wasted else 0.0,
    })
    prov = str(data.get("provider") or "unknown")
    mod = str(data.get("model") or "unknown")
    rec = {
        "stage_id": str(data.get("ticket_id") or data.get("stage_id") or path.stem),
        "run_id": str(data.get("run_id") or path.stem),
        "model_key": f"{prov}/{mod}",
        "thinking": str(data.get("thinking") or ""),
        "exit_code": rc,
        "exit_reason": str(data.get("exit_reason") or ""),
        "wasted": wasted,
        "bucket": bucket,
    }
    with _TOKEN_FILE_CACHE_LOCK:
        if len(_TOKEN_FILE_CACHE) >= _TOKEN_FILE_CACHE_MAX:
            _TOKEN_FILE_CACHE.clear()
        _TOKEN_FILE_CACHE[ckey] = rec
    return rec


def collect_token_telemetry(orch_dir: Path | None, version: str) -> dict[str, Any]:
    """Aggregate exact token usage, cache efficiency, context peaks, and retry waste across a run."""
    totals = _empty_token_bucket()
    workers_b = _empty_token_bucket()
    overseer_b = _empty_token_bucket()
    pm_chat_b = _empty_token_bucket()
    by_stage_map: dict[str, dict[str, Any]] = {}
    by_model_map: dict[str, dict[str, Any]] = {}
    tracked_runs = 0
    overseer_sessions = 0

    if orch_dir is not None and orch_dir.is_dir():
        if version and VERSION_DIR_RE.match(version):
            ver_dir = orch_dir / version
            usage_dir = ver_dir / "usage"
            if usage_dir.is_dir():
                for uf in sorted(usage_dir.glob("*.usage.json")):
                    rec = _parse_worker_usage_json(uf)
                    if not rec:
                        continue
                    tracked_runs += 1
                    b = rec["bucket"]
                    _merge_token_bucket(totals, b)
                    _merge_token_bucket(workers_b, b)
                    st_entry = by_stage_map.setdefault(
                        rec["stage_id"],
                        {"stage_id": rec["stage_id"], "model": rec["model_key"], **_empty_token_bucket()},
                    )
                    st_entry["model"] = rec["model_key"]
                    _merge_token_bucket(st_entry, b)
                    mb = by_model_map.setdefault(rec["model_key"], _empty_token_bucket())
                    _merge_token_bucket(mb, b)

            ov_dir = ver_dir / "overseer"
            if ov_dir.is_dir():
                for sf in sorted(ov_dir.glob("session-*.jsonl")):
                    parsed = _parse_session_jsonl_usage(sf)
                    b = parsed["bucket"]
                    if b["calls"] == 0 and b["total_tokens"] == 0:
                        continue
                    overseer_sessions += 1
                    tracked_runs += 1
                    _merge_token_bucket(totals, b)
                    _merge_token_bucket(overseer_b, b)
                    st_entry = by_stage_map.setdefault(
                        "OVERSEER",
                        {"stage_id": "OVERSEER", "model": "", **_empty_token_bucket()},
                    )
                    _merge_token_bucket(st_entry, b)
                    for mkey, mb_src in parsed["models"].items():
                        st_entry["model"] = mkey
                        mb = by_model_map.setdefault(mkey, _empty_token_bucket())
                        _merge_token_bucket(mb, mb_src)

        pm_dir = orch_dir / "pm-chat"
        if pm_dir.is_dir():
            for sf in sorted(pm_dir.glob("session-*.jsonl")):
                parsed = _parse_session_jsonl_usage(sf)
                b = parsed["bucket"]
                if b["calls"] == 0 and b["total_tokens"] == 0:
                    continue
                tracked_runs += 1
                _merge_token_bucket(totals, b)
                _merge_token_bucket(pm_chat_b, b)
                st_entry = by_stage_map.setdefault(
                    "PM-CHAT",
                    {"stage_id": "PM-CHAT", "model": "", **_empty_token_bucket()},
                )
                _merge_token_bucket(st_entry, b)
                for mkey, mb_src in parsed["models"].items():
                    st_entry["model"] = mkey
                    mb = by_model_map.setdefault(mkey, _empty_token_bucket())
                    _merge_token_bucket(mb, mb_src)

    by_stage = [
        {"stage_id": sid, "model": entry.get("model", ""), **_finalize_token_bucket(entry)}
        for sid, entry in sorted(by_stage_map.items(), key=lambda kv: -int(kv[1].get("total_tokens") or 0))
    ]
    by_model = [
        {"model": mkey, **_finalize_token_bucket(entry)}
        for mkey, entry in sorted(by_model_map.items(), key=lambda kv: -int(kv[1].get("total_tokens") or 0))
    ]
    fin_totals = _finalize_token_bucket(totals)
    fin_totals["tracked_runs"] = tracked_runs
    fin_overseer = _finalize_token_bucket(overseer_b)
    fin_overseer["sessions"] = overseer_sessions
    return {
        "version": version,
        "totals": fin_totals,
        "by_source": {
            "workers": _finalize_token_bucket(workers_b),
            "overseer": fin_overseer,
            "pm_chat": _finalize_token_bucket(pm_chat_b),
        },
        "by_stage": by_stage,
        "by_model": by_model,
    }
