"""Business logic for provider quota usage, machine resource telemetry, and token accounting."""

from __future__ import annotations

import ctypes
import datetime
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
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
    _USAGE_CACHE,
    _USAGE_CACHE_LOCK,
    _clean_pi_child_env,
    parse_iso_utc,
    run_cmd,
    safe_read_json,
    set_srv_attr,
    srv_attr,
)

_REAL_SHUTIL_WHICH = shutil.which
_WHICH_CACHE_LOCK = threading.Lock()
_WHICH_CACHE: dict[str, str | None] = {}

_USAGE_FETCH_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="usage-quota")
_USAGE_INFLIGHT_LOCK = threading.Lock()
_USAGE_INFLIGHT_FUTURE: Future | None = None

_DISK_USAGE_CACHE_LOCK = threading.Lock()
_DISK_USAGE_CACHE: OrderedDict[Any, tuple[float, dict[str, Any]]] = OrderedDict()
_DISK_USAGE_CACHE_MAX = 32

_SYSTEM_SAMPLER_LOCK = threading.Lock()
_SYSTEM_SAMPLER_THREAD: threading.Thread | None = None
_SYSTEM_SAMPLER_WAKE = threading.Event()
_SYSTEM_SAMPLER_INTERVAL_SEC = 5.0
_SYSTEM_SAMPLER_IDLE_EXIT_SEC = 60.0
_LAST_USAGE_QUERY_MONO = 0.0

_TOKEN_FILE_LRU_MAX = 2048
_TOKEN_AGG_CACHE_LOCK = threading.Lock()
_TOKEN_AGG_CACHE: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
_TOKEN_AGG_CACHE_MAX = 64


def _cached_which(name: str) -> str | None:
    """Cache shutil.which lookups once per process while still honoring test mocks on shutil.which."""
    which_fn = shutil.which
    if which_fn is not _REAL_SHUTIL_WHICH:
        return which_fn(name)
    with _WHICH_CACHE_LOCK:
        if name in _WHICH_CACHE:
            return _WHICH_CACHE[name]
    found = _REAL_SHUTIL_WHICH(name)
    with _WHICH_CACHE_LOCK:
        _WHICH_CACHE[name] = found
    return found


def _lru_get(cache: dict[Any, Any], key: Any) -> Any:
    if key not in cache:
        return None
    if isinstance(cache, OrderedDict):
        cache.move_to_end(key)
        return cache[key]
    val = cache.pop(key)
    cache[key] = val
    return val


def _lru_set(cache: dict[Any, Any], key: Any, value: Any, maxsize: int) -> None:
    if key in cache:
        if isinstance(cache, OrderedDict):
            cache[key] = value
            cache.move_to_end(key)
        else:
            cache.pop(key)
            cache[key] = value
    else:
        cache[key] = value
    while len(cache) > maxsize:
        if isinstance(cache, OrderedDict):
            cache.popitem(last=False)
        else:
            cache.pop(next(iter(cache)), None)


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
    agy_bin = _cached_which("agy")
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


def _sample_cpu_counters() -> tuple[int, int] | None:
    """Return raw (idle_ticks, total_ticks) from /proc/stat (POSIX) or GetSystemTimes (Windows)."""
    proc_stat = Path("/proc/stat")
    if proc_stat.is_file():
        line = proc_stat.read_text(encoding="utf-8").splitlines()[0]
        vals = [int(x) for x in line.split()[1:9]]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        total = sum(vals)
        return idle, total
    if os.name == "nt":
        class _FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

        idle_ft = _FILETIME()
        kernel_ft = _FILETIME()
        user_ft = _FILETIME()
        if ctypes.windll.kernel32.GetSystemTimes(
            ctypes.byref(idle_ft),
            ctypes.byref(kernel_ft),
            ctypes.byref(user_ft),
        ):
            idle = (idle_ft.dwHighDateTime << 32) | idle_ft.dwLowDateTime
            kernel = (kernel_ft.dwHighDateTime << 32) | kernel_ft.dwLowDateTime
            user = (user_ft.dwHighDateTime << 32) | user_ft.dwLowDateTime
            # On Windows, kernel time includes idle time
            total = kernel + user
            return idle, total
    return None


def _read_cpu_percent(*, allow_sleep: bool = True) -> float | None:
    try:
        with _CPU_SAMPLE_LOCK:
            prev = srv_attr("_PREV_CPU_SAMPLE", state._PREV_CPU_SAMPLE)
            if prev is None:
                s1 = _sample_cpu_counters()
                if s1 is None:
                    return None
                if not allow_sleep:
                    set_srv_attr("_PREV_CPU_SAMPLE", s1)
                    return None
                time.sleep(0.08)
                s2 = _sample_cpu_counters()
                if s2 is None:
                    set_srv_attr("_PREV_CPU_SAMPLE", s1)
                    return None
            else:
                s1 = prev
                s2 = _sample_cpu_counters()
                if s2 is None:
                    return None
            set_srv_attr("_PREV_CPU_SAMPLE", s2)
        d_total = s2[1] - s1[1]
        d_idle = s2[0] - s1[0]
        if d_total <= 0:
            return 0.0
        return round(max(0.0, min(100.0, (1.0 - (d_idle / d_total)) * 100.0)), 1)
    except Exception:
        return None


def _read_ram_bar() -> dict[str, Any] | None:
    try:
        meminfo_p = Path("/proc/meminfo")
        if meminfo_p.is_file():
            meminfo: dict[str, int] = {}
            for line in meminfo_p.read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    meminfo[parts[0].rstrip(":")] = int(parts[1])
            total_kb = meminfo.get("MemTotal", 0)
            avail_kb = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
            if total_kb > 0:
                used_kb = max(0, total_kb - avail_kb)
                ram_pct = round((used_kb / total_kb) * 100.0, 1)
                return {
                    "id": "sys-ram",
                    "label": "RAM",
                    "used_pct": ram_pct,
                    "detail": f"{used_kb / (1024 * 1024):.1f}/{total_kb / (1024 * 1024):.0f} GB",
                }
        elif os.name == "nt":
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_uint32),
                    ("dwMemoryLoad", ctypes.c_uint32),
                    ("ullTotalPhys", ctypes.c_uint64),
                    ("ullAvailPhys", ctypes.c_uint64),
                    ("ullTotalPageFile", ctypes.c_uint64),
                    ("ullAvailPageFile", ctypes.c_uint64),
                    ("ullTotalVirtual", ctypes.c_uint64),
                    ("ullAvailVirtual", ctypes.c_uint64),
                    ("ullAvailExtendedVirtual", ctypes.c_uint64),
                ]

            mem = _MEMORYSTATUSEX()
            mem.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)) and mem.ullTotalPhys > 0:
                total_b = int(mem.ullTotalPhys)
                avail_b = int(mem.ullAvailPhys)
                used_b = max(0, total_b - avail_b)
                ram_pct = round((used_b / total_b) * 100.0, 1)
                return {
                    "id": "sys-ram",
                    "label": "RAM",
                    "used_pct": ram_pct,
                    "detail": f"{used_b / (1024 ** 3):.1f}/{total_b / (1024 ** 3):.0f} GB",
                }
    except Exception:
        pass
    return None


def _read_gpu_bars() -> list[dict[str, Any]]:
    bars: list[dict[str, Any]] = []
    smi = _cached_which("nvidia-smi")
    if not smi:
        return bars
    try:
        out = srv_attr("run_cmd", run_cmd)(
            [smi, "--query-gpu=name,utilization.gpu,memory.used,memory.total", "--format=csv,noheader,nounits"],
            timeout=2.0,
        ).strip()
    except Exception:
        return bars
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
    return bars


def _collect_global_system_bars(*, allow_cpu_sleep: bool = True, include_gpu: bool = True) -> list[dict[str, Any]]:
    """Collect machine-wide CPU, RAM, and optional NVIDIA GPU/VRAM bars."""
    bars: list[dict[str, Any]] = []
    cpu_pct = _read_cpu_percent(allow_sleep=allow_cpu_sleep)
    if cpu_pct is not None:
        bars.append({
            "id": "sys-cpu",
            "label": "CPU",
            "used_pct": cpu_pct,
            "detail": f"{cpu_pct:.0f}%",
        })
    ram_bar = _read_ram_bar()
    if ram_bar is not None:
        bars.append(ram_bar)
    if include_gpu:
        bars.extend(_read_gpu_bars())
    return bars


def _disk_mount_key(target: Path) -> Any:
    try:
        resolved = target.resolve()
    except OSError:
        resolved = target
    drive = os.path.splitdrive(str(resolved))[0].upper()
    try:
        st_dev = os.stat(resolved).st_dev
    except OSError:
        st_dev = 0
    if drive:
        return (drive, st_dev)
    return st_dev if st_dev else str(resolved)


def _read_disk_bar(project_dir: Path, *, force_refresh: bool = False) -> dict[str, Any] | None:
    target = project_dir if project_dir.exists() else Path.home()
    mkey = _disk_mount_key(target)
    now = time.time()
    if not force_refresh:
        with _DISK_USAGE_CACHE_LOCK:
            cached = _lru_get(_DISK_USAGE_CACHE, mkey)
            if cached and (now - cached[0]) < SYSTEM_USAGE_CACHE_TTL_SEC:
                return dict(cached[1])
    try:
        du = shutil.disk_usage(target)
        if du.total > 0:
            disk_pct = round((du.used / du.total) * 100.0, 1)
            bar = {
                "id": "sys-disk",
                "label": "Disk",
                "used_pct": disk_pct,
                "detail": f"{du.free / (1024 ** 3):.0f} GB free",
            }
            with _DISK_USAGE_CACHE_LOCK:
                _lru_set(_DISK_USAGE_CACHE, mkey, (now, bar), _DISK_USAGE_CACHE_MAX)
            return dict(bar)
    except Exception:
        pass
    return None


def _collect_system_usage_bars(project_dir: Path) -> list[dict[str, Any]]:
    """Collect local CPU, RAM, Disk, and NVIDIA GPU/VRAM usage bars (zero third-party deps)."""
    bars = _collect_global_system_bars(allow_cpu_sleep=True, include_gpu=True)
    disk_bar = _read_disk_bar(project_dir, force_refresh=True)
    if disk_bar is not None:
        bars.append(disk_bar)
    return bars


def _system_sampler_loop() -> None:
    global _SYSTEM_SAMPLER_THREAD
    try:
        while True:
            try:
                bars = _collect_global_system_bars(allow_cpu_sleep=True, include_gpu=True)
                with _SYSTEM_USAGE_CACHE_LOCK:
                    _SYSTEM_USAGE_CACHE["global"] = (time.time(), bars)
            except Exception:
                pass
            _SYSTEM_SAMPLER_WAKE.wait(_SYSTEM_SAMPLER_INTERVAL_SEC)
            _SYSTEM_SAMPLER_WAKE.clear()
            if (time.monotonic() - _LAST_USAGE_QUERY_MONO) > _SYSTEM_SAMPLER_IDLE_EXIT_SEC:
                break
    finally:
        with _SYSTEM_SAMPLER_LOCK:
            if _SYSTEM_SAMPLER_THREAD is threading.current_thread():
                _SYSTEM_SAMPLER_THREAD = None


def _ensure_system_sampler_started(*, wake: bool = False) -> None:
    global _SYSTEM_SAMPLER_THREAD, _LAST_USAGE_QUERY_MONO
    _LAST_USAGE_QUERY_MONO = time.monotonic()
    with _SYSTEM_SAMPLER_LOCK:
        if _SYSTEM_SAMPLER_THREAD is not None and _SYSTEM_SAMPLER_THREAD.is_alive():
            if wake:
                _SYSTEM_SAMPLER_WAKE.set()
            return
        t = threading.Thread(target=_system_sampler_loop, name="system-telemetry-sampler", daemon=True)
        _SYSTEM_SAMPLER_THREAD = t
        t.start()


def _fetch_provider_usage_parallel() -> dict[str, Any]:
    """Fetch Codex and Antigravity quota bars concurrently in a bounded 2-worker pool."""
    codex_fn = srv_attr("_fetch_codex_quota_bars", _fetch_codex_quota_bars)
    agy_fn = srv_attr("_fetch_antigravity_quota_bars", _fetch_antigravity_quota_bars)
    try:
        fut_codex = _USAGE_FETCH_POOL.submit(codex_fn)
        fut_agy = _USAGE_FETCH_POOL.submit(agy_fn)
        codex_bars = fut_codex.result()
        agy_bars = fut_agy.result()
    except RuntimeError:
        codex_bars = codex_fn()
        agy_bars = agy_fn()
    checked_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "providers": list(codex_bars or []) + list(agy_bars or []),
        "checked_utc": checked_utc,
    }
    usage_cache = srv_attr("_USAGE_CACHE", _USAGE_CACHE)
    with _USAGE_CACHE_LOCK:
        usage_cache["global"] = (time.time(), payload)
    return payload


def _start_or_join_provider_refresh(*, background: bool = False, force_new: bool = False) -> Future:
    """Single-flight coalesced provider usage refresh."""
    global _USAGE_INFLIGHT_FUTURE
    with _USAGE_INFLIGHT_LOCK:
        existing = _USAGE_INFLIGHT_FUTURE
        if not force_new and existing is not None and not existing.done():
            return existing
        fut: Future = Future()
        if not force_new:
            _USAGE_INFLIGHT_FUTURE = fut

    def _run() -> None:
        global _USAGE_INFLIGHT_FUTURE
        try:
            res = _fetch_provider_usage_parallel()
        except BaseException as exc:
            fut.set_exception(exc)
        else:
            fut.set_result(res)
        finally:
            with _USAGE_INFLIGHT_LOCK:
                if _USAGE_INFLIGHT_FUTURE is fut:
                    _USAGE_INFLIGHT_FUTURE = None

    if background:
        threading.Thread(target=_run, name="usage-refresh-bg", daemon=True).start()
    else:
        _run()
    return fut


def collect_usage_snapshot(project_dir: Path, force_refresh: bool = False) -> dict[str, Any]:
    """Return globally cached provider quota bars + machine resource bars + per-mount disk bar."""
    now = time.time()
    usage_cache = srv_attr("_USAGE_CACHE", _USAGE_CACHE)
    providers_data: list[dict[str, Any]] | None = None
    checked_utc: str | None = None
    stale_entry: dict[str, Any] | None = None

    if not force_refresh:
        with _USAGE_CACHE_LOCK:
            cached = usage_cache.get("global")
            if cached:
                if (now - cached[0]) < USAGE_CACHE_TTL_SEC:
                    providers_data = cached[1]["providers"]
                    checked_utc = cached[1]["checked_utc"]
                else:
                    stale_entry = cached[1]

    if providers_data is None:
        if stale_entry is not None and not force_refresh:
            # Stale-while-revalidate: trigger single-flight background refresh, return stale immediately
            _start_or_join_provider_refresh(background=True, force_new=False)
            providers_data = stale_entry["providers"]
            checked_utc = stale_entry["checked_utc"]
        else:
            fresh = _start_or_join_provider_refresh(background=False, force_new=force_refresh).result()
            providers_data = fresh["providers"]
            checked_utc = fresh["checked_utc"]

    # Lazy background system sampler keeps CPU/RAM/GPU warm without blocking HTTP handlers
    _ensure_system_sampler_started(wake=force_refresh)
    global_sys_bars: list[dict[str, Any]] | None = None
    with _SYSTEM_USAGE_CACHE_LOCK:
        sys_cached = _SYSTEM_USAGE_CACHE.get("global")
        if sys_cached:
            global_sys_bars = [dict(b) for b in sys_cached[1]]

    if global_sys_bars is None:
        # Cold non-blocking fallback before sampler completes its first tick (no 80ms sleep or 400ms nvidia-smi)
        global_sys_bars = _collect_global_system_bars(allow_cpu_sleep=False, include_gpu=False)

    disk_bar = _read_disk_bar(project_dir, force_refresh=force_refresh)
    system_bars = list(global_sys_bars)
    if disk_bar is not None:
        system_bars.append(disk_bar)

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


def _apply_jsonl_obj(
    obj: dict[str, Any],
    bucket: dict[str, Any],
    models: dict[str, dict[str, Any]],
    awaiting_first_call: bool,
) -> bool:
    if obj.get("type") != "message":
        return awaiting_first_call
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return awaiting_first_call
    role = msg.get("role")
    if role == "user":
        bucket["turns"] += 1
        return True
    if role == "assistant":
        u = msg.get("usage")
        if not isinstance(u, dict):
            return awaiting_first_call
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
    return awaiting_first_call


def _parse_session_jsonl_usage(path: Path) -> dict[str, Any]:
    """Parse Pi session JSONL token & cost telemetry incrementally with in-place LRU caching."""
    try:
        st = path.stat()
    except OSError:
        return {"bucket": _empty_token_bucket(), "models": {}}

    ckey = str(path)
    token_cache = srv_attr("_TOKEN_FILE_CACHE", _TOKEN_FILE_CACHE)
    start_offset = 0
    bucket = _empty_token_bucket()
    bucket["runs"] = 1
    models: dict[str, dict[str, Any]] = {}
    awaiting_first_call = False

    with _TOKEN_FILE_CACHE_LOCK:
        cached = _lru_get(token_cache, ckey)
        if isinstance(cached, tuple) and len(cached) == 5 and cached[0] == "jsonl":
            _, prev_mtime_ns, prev_size, prev_offset, prev_state = cached
            if prev_mtime_ns == st.st_mtime_ns and prev_size == st.st_size:
                return {"bucket": prev_state["bucket"], "models": prev_state["models"]}
            # Incremental append: copy prior accumulated state and seek to prev_offset
            if st.st_size >= prev_size and 0 <= prev_offset <= st.st_size:
                start_offset = prev_offset
                bucket = dict(prev_state["bucket"])
                models = {mk: dict(mv) for mk, mv in prev_state["models"].items()}
                awaiting_first_call = bool(prev_state.get("awaiting_first_call", False))

    new_offset = start_offset
    try:
        with path.open("rb") as fh:
            if start_offset > 0:
                fh.seek(start_offset)
            while True:
                raw_line = fh.readline()
                if not raw_line:
                    break
                ends_nl = raw_line.endswith(b"\n")
                stripped = raw_line.strip()
                if not stripped:
                    if ends_nl:
                        new_offset += len(raw_line)
                    continue
                # Pre-filter lines lacking "usage" or "user" before invoking json.loads
                if b'"usage"' not in stripped and b'"user"' not in stripped:
                    if ends_nl:
                        new_offset += len(raw_line)
                    else:
                        # Might be a partial line still being written; only advance if valid JSON
                        try:
                            json.loads(stripped.decode("utf-8", errors="replace"))
                            new_offset += len(raw_line)
                        except json.JSONDecodeError:
                            break
                    continue
                try:
                    obj = json.loads(stripped.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    if ends_nl:
                        new_offset += len(raw_line)
                        continue
                    # Mid-write partial line at EOF: retry from new_offset on next poll
                    break
                new_offset += len(raw_line)
                if isinstance(obj, dict):
                    awaiting_first_call = _apply_jsonl_obj(obj, bucket, models, awaiting_first_call)
    except OSError:
        pass

    parsed_state = {
        "bucket": bucket,
        "models": models,
        "awaiting_first_call": awaiting_first_call,
    }
    with _TOKEN_FILE_CACHE_LOCK:
        _lru_set(
            token_cache,
            ckey,
            ("jsonl", st.st_mtime_ns, st.st_size, new_offset, parsed_state),
            _TOKEN_FILE_LRU_MAX,
        )
    return {"bucket": bucket, "models": models}


def _parse_worker_usage_json(path: Path) -> dict[str, Any] | None:
    """Parse per-run worker usage JSON written by dispatch.py / pipeline.py --mode json."""
    try:
        st = path.stat()
    except OSError:
        return None
    ckey = str(path)
    token_cache = srv_attr("_TOKEN_FILE_CACHE", _TOKEN_FILE_CACHE)
    with _TOKEN_FILE_CACHE_LOCK:
        cached = _lru_get(token_cache, ckey)
        if isinstance(cached, tuple) and len(cached) == 4 and cached[0] == "worker":
            _, prev_mtime_ns, prev_size, prev_rec = cached
            if prev_mtime_ns == st.st_mtime_ns and prev_size == st.st_size:
                return prev_rec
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
        _lru_set(token_cache, ckey, ("worker", st.st_mtime_ns, st.st_size, rec), _TOKEN_FILE_LRU_MAX)
    return rec


def _dir_mtime_ns(path: Path | None) -> int:
    if path is None:
        return 0
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _file_sig(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return 0, 0


def collect_token_telemetry(orch_dir: Path | None, version: str) -> dict[str, Any]:
    """Aggregate exact token usage, cache efficiency, context peaks, and retry waste across a run."""
    usage_dir: Path | None = None
    ov_dir: Path | None = None
    pm_dir: Path | None = None
    agg_key: tuple[str, str] | None = None
    dir_sig: tuple[int, int, int] = (0, 0, 0)

    if orch_dir is not None and orch_dir.is_dir():
        try:
            orch_norm = os.path.normcase(str(orch_dir.resolve()))
        except OSError:
            orch_norm = os.path.normcase(str(orch_dir))
        agg_key = (orch_norm, version)
        if version and VERSION_DIR_RE.match(version):
            ver_dir = orch_dir / version
            usage_dir = ver_dir / "usage"
            ov_dir = ver_dir / "overseer"
        pm_dir = orch_dir / "pm-chat"
        dir_sig = (_dir_mtime_ns(usage_dir), _dir_mtime_ns(ov_dir), _dir_mtime_ns(pm_dir))

        with _TOKEN_AGG_CACHE_LOCK:
            cached_agg = _lru_get(_TOKEN_AGG_CACHE, agg_key)
        if cached_agg is not None and cached_agg["dir_sig"] == dir_sig:
            tracked_files: list[tuple[Path, int, int]] = cached_agg["tracked_files"]
            if all(_file_sig(p) == (m_ns, sz) for p, m_ns, sz in tracked_files):
                return cached_agg["result"]

    totals = _empty_token_bucket()
    workers_b = _empty_token_bucket()
    overseer_b = _empty_token_bucket()
    pm_chat_b = _empty_token_bucket()
    by_stage_map: dict[str, dict[str, Any]] = {}
    by_model_map: dict[str, dict[str, Any]] = {}
    tracked_runs = 0
    overseer_sessions = 0
    tracked_session_files: list[tuple[Path, int, int]] = []

    if orch_dir is not None and orch_dir.is_dir():
        if usage_dir is not None and usage_dir.is_dir():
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

        if ov_dir is not None and ov_dir.is_dir():
            ov_files = sorted(ov_dir.glob("session-*.jsonl"))
            for sf in ov_files:
                m_ns, sz = _file_sig(sf)
                tracked_session_files.append((sf, m_ns, sz))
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

        if pm_dir is not None and pm_dir.is_dir():
            pm_files = sorted(pm_dir.glob("session-*.jsonl"))
            for sf in pm_files:
                m_ns, sz = _file_sig(sf)
                tracked_session_files.append((sf, m_ns, sz))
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
    result = {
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
    if agg_key is not None:
        # Keep validation cheap: track up to the 8 newest active session files alongside the 3 dir mtimes
        tracked_subset = sorted(tracked_session_files, key=lambda item: item[1], reverse=True)[:8]
        with _TOKEN_AGG_CACHE_LOCK:
            _lru_set(
                _TOKEN_AGG_CACHE,
                agg_key,
                {"dir_sig": dir_sig, "tracked_files": tracked_subset, "result": result},
                _TOKEN_AGG_CACHE_MAX,
            )
    return result
