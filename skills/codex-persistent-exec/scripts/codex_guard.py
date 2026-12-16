"""Per-worktree, nonblocking Codex lease, shared with the monitor (stdlib only)."""
from __future__ import annotations

import errno
import hashlib
import os
import shlex
import signal
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path


def workspace_root(directory: Path) -> Path:
    try:
        git = subprocess.run(["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
    except FileNotFoundError:
        return directory
    return Path(os.fsdecode(git.stdout.rstrip(b"\r\n"))) if git.returncode == 0 else directory


@contextmanager
def lease(root: Path, name: str = "codex"):
    """Keep the same inode across attempts; a crash releases the OS lock automatically."""
    key = hashlib.sha256(os.fsencode(os.path.normcase(root.resolve()))).hexdigest()
    cache = Path.home() / ".cache" / "codex-persistent-exec"
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (cache / f"{key}.{name}.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            yield None
            return
        yield lock


def busy(root: Path) -> bool:
    with lease(root) as lock:
        return lock is None


def main() -> int:
    # The guard, not the outer reporting shell, waits on Codex. Losing the
    # wrapper must not let another invocation into a still-active workspace.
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
        with subprocess.Popen([bash, "-c", "exec " + shlex.join(cmd)],
                              stdout=sys.stderr, **inherit) as child:
            if os.name != "nt":
                # GNU timeout creates its own process group. Forward Stop to
                # it even when the monitor signalled the outer group only.
                signal.signal(signal.SIGTERM, lambda *_: child.terminate())
            rc = child.wait()
        print(rc if rc >= 0 else 128 - rc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
