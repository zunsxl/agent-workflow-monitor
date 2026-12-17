#!/usr/bin/env python3
"""Cross-platform process, file locking, atomic I/O, and security validation primitives.

Shared canonical foundation used by both `orchestrator/` and `server/` so
behavior never drifts across Linux, WSL2, macOS, and native Windows.
"""

from __future__ import annotations

import contextlib
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import posixpath
import re
import signal
import subprocess
import tempfile
import threading
import time
from typing import Any, Iterator

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - native Windows
    _fcntl = None  # type: ignore[assignment]

try:
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - POSIX
    _msvcrt = None  # type: ignore[assignment]


VALID_THINKING_LEVELS: frozenset[str] = frozenset(
    {"off", "minimal", "low", "medium", "high", "xhigh", "max", "persistent"}
)

OUTPUT_TRUNCATED_RE = re.compile(
    r"(?:output truncated|stop[_\s-]*reason[\"'\s:=]+max[_\s-]*tokens|"
    r"finish[_\s-]*reason[\"'\s:=]+length|hit\s+(?:the\s+)?max[_\s-]*tokens?\s+limit|"
    r"truncated\s+due\s+to\s+(?:length|max[_\s-]*tokens))",
    re.IGNORECASE,
)

CLI_VALUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$")
GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@+-]{0,255}$")
GITHUB_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
TICKET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
VERSION_NAME_RE = re.compile(r"^v\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+)?$")

EPHEMERAL_PI_ENV_KEYS: tuple[str, ...] = (
    "PI_PROFILE",
    "PI_PROFILE_NAME",
    "PI_PROFILE_INSTANCE",
    "PI_PROFILE_INSTANCE_DIR",
    "PI_PROVIDER",
    "PI_MODEL",
    "PI_THINKING",
    "PI_REASONING_LEVEL",
    "PI_CODING_AGENT",
    "AI_AGENT",
    "ANTIGRAVITY_ACP_DANGEROUSLY_SKIP_PERMISSIONS",
    "ANTIGRAVITY_ACP_AUTO_APPROVE",
    "ANTIGRAVITY_ACP_MODE",
)

# ---------------------------------------------------------------------------
# Cached Windows kernel32 bindings (avoid repeated WinDLL allocation)
# ---------------------------------------------------------------------------

_KERNEL32_LOCK = threading.Lock()
_KERNEL32: Any = None


def _get_kernel32() -> Any:
    global _KERNEL32
    if os.name != "nt":
        return None
    if _KERNEL32 is not None:
        return _KERNEL32
    with _KERNEL32_LOCK:
        if _KERNEL32 is not None:
            return _KERNEL32
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        k32.GetProcessTimes.restype = wintypes.BOOL
        _KERNEL32 = k32
        return _KERNEL32


# ---------------------------------------------------------------------------
# Strict Input & Path Validators
# ---------------------------------------------------------------------------


def valid_cli_value(val: str) -> bool:
    """Validate provider/model/profile identifiers to prevent CLI flag injection."""
    s = str(val or "").strip()
    if not s or s.startswith("-"):
        return False
    return bool(CLI_VALUE_RE.fullmatch(s))


def valid_git_ref(ref: str) -> bool:
    """Validate a git branch, tag, or SHA reference against option injection and traversal."""
    s = str(ref or "").strip()
    if not s or s.startswith("-") or ".." in s or "//" in s or "@{" in s:
        return False
    if s.endswith("/") or s.endswith(".") or s.endswith(".lock"):
        return False
    if any(ch in s for ch in (" ", "\t", "\r", "\n", "~", "^", ":", "?", "*", "[", "\\", "\x00")):
        return False
    return bool(GIT_REF_RE.fullmatch(s))


def valid_github_slug(slug: str) -> bool:
    """Validate an owner/repo GitHub slug, rejecting traversal segments and option flags."""
    s = str(slug or "").strip()
    if not s or s.startswith("-") or not GITHUB_SLUG_RE.fullmatch(s):
        return False
    owner, repo = s.split("/", 1)
    if owner in (".", "..") or repo in (".", "..") or owner.startswith("-") or repo.startswith("-"):
        return False
    return True


def is_path_within(target: Path, base: Path) -> bool:
    """Strict resolved path containment check (handles Windows case-insensitivity)."""
    try:
        t = target.resolve()
        b = base.resolve()
    except OSError:
        return False
    try:
        return t.is_relative_to(b)
    except AttributeError:  # pragma: no cover - Python <3.9
        try:
            t.relative_to(b)
            return True
        except ValueError:
            return False


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX path glob where `*` matches within a single segment and `**` crosses `/`."""
    i = 0
    n = len(pattern)
    out: list[str] = ["^"]
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                i += 2
                if i < n and pattern[i] == "/":
                    i += 1
                    out.append("(?:.*/)?")
                else:
                    out.append(".*")
            else:
                i += 1
                out.append("[^/]*")
        elif ch == "?":
            i += 1
            out.append("[^/]")
        elif ch == "[":
            j = i + 1
            if j < n and pattern[j] in ("!", "^"):
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(ch))
                i += 1
            else:
                stuff = pattern[i + 1 : j].replace("\\", "\\\\")
                if stuff.startswith("!"):
                    stuff = "^" + stuff[1:]
                out.append(f"[{stuff}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


_GLOB_REGEX_CACHE: dict[str, re.Pattern[str]] = {}
_GLOB_CACHE_LOCK = threading.Lock()


def safe_glob_match(rel_path: str, pattern: str) -> bool:
    """Match a repo-relative POSIX path against a glob pattern without `*` crossing `/` or `..`."""
    raw_p = str(rel_path or "").replace("\\", "/")
    raw_pat = str(pattern or "").replace("\\", "/")
    if not raw_p or not raw_pat:
        return False
    if raw_p.startswith("/") or raw_pat.startswith("/"):
        return False
    p_parts = [seg for seg in raw_p.split("/") if seg]
    pat_parts = [seg for seg in raw_pat.split("/") if seg]
    if ".." in p_parts or ".." in pat_parts:
        return False
    norm_p = posixpath.normpath(raw_p).rstrip("/")
    norm_pat = posixpath.normpath(raw_pat).rstrip("/")
    if norm_p.startswith("..") or norm_pat.startswith(".."):
        return False
    with _GLOB_CACHE_LOCK:
        rx = _GLOB_REGEX_CACHE.get(norm_pat)
        if rx is None:
            if len(_GLOB_REGEX_CACHE) >= 2048:
                _GLOB_REGEX_CACHE.clear()
            rx = _glob_to_regex(norm_pat)
            _GLOB_REGEX_CACHE[norm_pat] = rx
    return bool(rx.match(norm_p))


# ---------------------------------------------------------------------------
# Environment Hygiene
# ---------------------------------------------------------------------------


def clean_pi_child_env(
    base_env: dict[str, str] | None = None,
    *,
    strip_all_agent_dir: bool = False,
) -> dict[str, str]:
    """Strip ephemeral pi-profile-switch instance / ACP state from a child environment.

    Handles both native `os.pathsep` and POSIX `:` PATH strings safely on Windows.
    """
    env = dict(os.environ if base_env is None else base_env)
    agent_dir = env.get("PI_CODING_AGENT_DIR", "")
    if strip_all_agent_dir or ".pi-profile-switch/instances/" in agent_dir.replace("\\", "/"):
        env.pop("PI_CODING_AGENT_DIR", None)
    for k in list(env.keys()):
        if k in EPHEMERAL_PI_ENV_KEYS or k.startswith("PI_SESSION_"):
            env.pop(k, None)
    raw_path = env.get("PATH")
    if raw_path and ".pi-profile-switch/instances/" in raw_path.replace("\\", "/"):
        sep = os.pathsep
        if sep not in raw_path and ":" in raw_path and not re.match(r"^[A-Za-z]:[/\\]", raw_path):
            sep = ":"
        parts = [
            p for p in raw_path.split(sep)
            if ".pi-profile-switch/instances/" not in p.replace("\\", "/")
        ]
        env["PATH"] = sep.join(parts)
    return env


# ---------------------------------------------------------------------------
# Cross-Platform Advisory File Locking
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def file_lock(
    lock_path: Path,
    *,
    blocking: bool = True,
    timeout: float | None = None,
) -> Iterator[Any]:
    """Acquire an exclusive cross-platform advisory file lock (fcntl on POSIX, msvcrt on Windows).

    Yields the open file object; raises `BlockingIOError` if `blocking=False` (or `timeout` expires)
    and another holder owns the lock.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+b")
    try:
        if os.name == "nt" and _msvcrt is not None:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\x00")
                fh.flush()
            deadline = (time.monotonic() + timeout) if timeout is not None else None
            while True:
                fh.seek(0)
                try:
                    _msvcrt.locking(fh.fileno(), _msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if not blocking:
                        raise BlockingIOError(f"Lock busy: {lock_path}") from exc
                    if deadline is not None and time.monotonic() >= deadline:
                        raise BlockingIOError(f"Lock timeout: {lock_path}") from exc
                    time.sleep(0.02)
        elif _fcntl is not None:
            flags = _fcntl.LOCK_EX
            if not blocking or timeout is not None:
                flags |= _fcntl.LOCK_NB
            deadline = (time.monotonic() + timeout) if timeout is not None else None
            while True:
                try:
                    _fcntl.flock(fh.fileno(), flags)
                    break
                except BlockingIOError:
                    if not blocking:
                        raise
                    if deadline is not None and time.monotonic() >= deadline:
                        raise
                    time.sleep(0.02)
        yield fh
    finally:
        try:
            if os.name == "nt" and _msvcrt is not None:
                fh.seek(0)
                _msvcrt.locking(fh.fileno(), _msvcrt.LK_UNLCK, 1)
            elif _fcntl is not None:
                _fcntl.flock(fh.fileno(), _fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            fh.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Thread-Safe & Windows-Safe Atomic File Writes
# ---------------------------------------------------------------------------


def atomic_write_bytes(path: Path, data: bytes, *, fsync: bool = True, retries: int = 5) -> None:
    """Atomically write bytes via unique temp file in target dir + optional fsync + Windows retry."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(data)
            fh.flush()
            if fsync:
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
        last_err: OSError | None = None
        for attempt in range(max(1, retries)):
            try:
                os.replace(tmp_path, path)
                tmp_path = None
                return
            except PermissionError as exc:
                last_err = exc
                if os.name != "nt" or attempt + 1 >= retries:
                    raise
                time.sleep(0.02 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def atomic_write_text(path: Path, content: str, *, fsync: bool = True) -> None:
    """Atomically write UTF-8 LF text without platform CRLF drift."""
    atomic_write_bytes(path, content.encode("utf-8"), fsync=fsync)


def atomic_write_json(path: Path, payload: Any, *, indent: int = 2, fsync: bool = True) -> None:
    """Atomically serialize JSON to disk with fsync and Windows rename retries."""
    text = json.dumps(payload, indent=indent) + "\n"
    atomic_write_text(path, text, fsync=fsync)


# ---------------------------------------------------------------------------
# Cross-Platform Process Inspection & Termination
# ---------------------------------------------------------------------------


def proc_start_ticks(pid: int) -> int | None:
    """Return a monotonic process creation timestamp/ticks identifier for PID-reuse defense."""
    if pid <= 0:
        return None
    if os.name == "posix":
        stat_p = Path(f"/proc/{pid}/stat")
        try:
            raw = stat_p.read_text(encoding="utf-8", errors="replace")
            rparen = raw.rfind(")")
            if rparen == -1:
                return None
            fields = raw[rparen + 2 :].split()
            if len(fields) > 19:
                return int(fields[19])
        except (OSError, ValueError):
            return None
        return None
    if os.name == "nt":
        k32 = _get_kernel32()
        if k32 is None:
            return None
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return None
        try:
            creation = wintypes.FILETIME()
            exit_t = wintypes.FILETIME()
            kernel_t = wintypes.FILETIME()
            user_t = wintypes.FILETIME()
            if not k32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_t),
                ctypes.byref(kernel_t),
                ctypes.byref(user_t),
            ):
                return None
            return (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
        finally:
            k32.CloseHandle(handle)
    return None


def pid_alive(pid: int) -> bool:
    """Check whether `pid` is currently alive (excludes Linux zombies; safe on native Windows)."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        k32 = _get_kernel32()
        if k32 is not None:
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                err = ctypes.get_last_error()
                # ERROR_ACCESS_DENIED (5) means process exists but is protected
                return err == 5
            try:
                code = wintypes.DWORD(0)
                if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return int(code.value) == STILL_ACTIVE
                return True
            finally:
                k32.CloseHandle(handle)
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except OSError:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    stat_p = Path(f"/proc/{pid}/stat")
    try:
        raw = stat_p.read_text(encoding="utf-8", errors="replace")
        state = raw.rsplit(") ", 1)[1].split()[0]
        if state in ("Z", "X"):
            return False
    except (OSError, IndexError):
        pass
    return True


def pid_matches_identity(pid: int, expected_start_ticks: int | str | None) -> bool:
    """Return True if `pid` is alive and (when expected start ticks are known) matches identity."""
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
    if actual is None:
        return True
    return actual == expected


def safe_getpgid(pid: int) -> int | None:
    """Return process group ID on POSIX, or `pid` safely on Windows (never raises AttributeError)."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    getpgid_fn = getattr(os, "getpgid", None)
    if getpgid_fn is None:
        return pid
    try:
        return int(getpgid_fn(pid))
    except OSError:
        return pid


def terminate_process_tree(
    pid: int | None,
    pgid: int | None = None,
    *,
    grace_sec: float = 1.5,
) -> bool:
    """Terminate a process or process group cleanly across POSIX and Windows without killing self."""
    if not pid or pid <= 0:
        return False
    my_pid = os.getpid()
    if pid == my_pid:
        return False
    if os.name == "nt":
        if not pid_alive(pid):
            return False
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
            return True
        except OSError:
            try:
                os.kill(pid, signal.SIGTERM)
                return True
            except OSError:
                return False

    my_pgid = safe_getpgid(my_pid)
    target_pgid = pgid if (isinstance(pgid, int) and pgid > 0) else safe_getpgid(pid)
    use_pg = bool(target_pgid and target_pgid > 0 and target_pgid != my_pgid and hasattr(os, "killpg"))
    signaled = False
    try:
        if use_pg and target_pgid is not None:
            os.killpg(target_pgid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
        signaled = True
    except ProcessLookupError:
        return False
    except OSError:
        try:
            os.kill(pid, signal.SIGTERM)
            signaled = True
        except OSError:
            return False

    deadline = time.monotonic() + max(0.0, grace_sec)
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return signaled
        time.sleep(0.05)

    sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
    try:
        if use_pg and target_pgid is not None:
            os.killpg(target_pgid, sigkill)
        else:
            os.kill(pid, sigkill)
    except OSError:
        try:
            os.kill(pid, sigkill)
        except OSError:
            pass
    return signaled
