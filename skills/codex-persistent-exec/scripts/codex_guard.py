"""Per-worktree, nonblocking Codex lease, shared with the monitor (stdlib only)."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")


def is_valid_session_id(value: str) -> bool:
    return bool(value and SESSION_ID_RE.fullmatch(value))


def extract_session_id(log_path: Path | None, max_lines: int = 200) -> str:
    if log_path is None or not log_path.is_file():
        return ""
    try:
        with log_path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx > max_lines:
                    break
                match = re.match(r"^\s*session id:\s*([^\s]+)\s*$", line.lstrip("\ufeff"), re.I)
                if match and is_valid_session_id(match[1]):
                    return match[1]
                if '"thread.started"' in line:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(event, dict) and event.get("type") == "thread.started":
                        tid = str(event.get("thread_id") or "").strip()
                        if is_valid_session_id(tid):
                            return tid
    except OSError:
        pass
    return ""


def workspace_root(directory: Path) -> Path:
    try:
        git = subprocess.run(["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return directory
    top = git.stdout.rstrip(b"\r\n")
    return Path(os.fsdecode(top)) if git.returncode == 0 and top else directory


def _lock_dir() -> Path:
    override = (os.environ.get("CODEX_PERSISTENT_EXEC_LOCK_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".cache" / "codex-persistent-exec"


@contextmanager
def lease(root: Path, name: str = "codex"):
    """Keep the same inode across attempts; a crash releases the OS lock automatically."""
    key = hashlib.sha256(os.fsencode(os.path.normcase(root.resolve()))).hexdigest()
    cache = _lock_dir()
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (cache / f"{key}.{name}.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            yield None
            return
        try:
            yield lock
        finally:
            if os.name == "nt":
                try:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass


def busy(root: Path, name: str = "codex") -> bool:
    with lease(root, name=name) as lock:
        return lock is None


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--extract-session":
        sid = extract_session_id(Path(sys.argv[2]))
        if sid:
            sys.stdout.buffer.write(f"{sid}\n".encode("ascii"))
            sys.stdout.buffer.flush()
        return 0
    # The guard, not the outer reporting shell, waits on Codex. Losing the
    # wrapper must not let another invocation into a still-active workspace.
    if len(sys.argv) < 4:
        print("Usage: codex_guard.py <workdir> <bash> <cmd...>", file=sys.stderr)
        return 2
    directory, bash, *cmd = sys.argv[1:]
    root = workspace_root(Path(directory))
    with lease(root) as lock:
        if lock is None:
            print(f"Codex already running in {root}; refusing duplicate run.", file=sys.stderr)
            return 75
        # Use the same Bash for npm shims, timeout and executable shell scripts
        # on Windows. MSYS misparses separate argv entries containing TOML
        # double quotes from CreateProcess. Quote each word for Bash instead.
        inherit = {} if os.name == "nt" else {"pass_fds": (lock.fileno(),)}
        child_ref: list[subprocess.Popen[bytes]] = []
        if os.name != "nt":
            # GNU timeout creates its own process group. Forward Stop to
            # it even when the monitor signalled the outer group only.
            def _forward_term(*_args):
                if child_ref:
                    child_ref[0].terminate()
            signal.signal(signal.SIGTERM, _forward_term)
        with subprocess.Popen([bash, "-c", "exec " + shlex.join(cmd)],
                              stdout=sys.stderr, **inherit) as child:
            child_ref.append(child)
            rc = child.wait()
        code = rc if rc >= 0 else 128 - rc
        sys.stdout.buffer.write(f"{code}\n".encode("ascii"))
        sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
