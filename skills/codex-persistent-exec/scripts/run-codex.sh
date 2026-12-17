#!/usr/bin/env bash
set -euo pipefail

# Headless wrapper for Codex CLI persistent multi-agent execution.
# Reads the prompt from stdin (or --prompt-file), runs `codex exec ... -`,
# sets `-c approval_policy="<policy>"` (codex exec ignores top-level --ask-for-approval),
# captures the final assistant message via `-o`, stores raw stdout/stderr in a log file,
# and enforces a hard process timeout.

umask 077
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
CODEX_BIN="${CODEX_BIN:-codex}"
RESUME_SESSION=""
MODEL="gpt-6.3-astra"
EFFORT="persistent"
THREADS="6"
SANDBOX="workspace-write"
APPROVAL="never"
WORKDIR="$(pwd)"
WORKTREE=0
HARD_TIMEOUT="65m"
KILL_AFTER="30s"
SKIP_GIT_CHECK="auto" # auto | always | never
LOG_DIR="${TMPDIR:-/tmp}/codex-persistent-exec"
PROMPT_FILE_IN=""
EXTRA_ARGS=()

usage() {
  cat <<'EOF'
Usage: run-codex.sh [OPTIONS] [-- EXTRA_CODEX_EXEC_ARGS...] < prompt.txt

Options:
  -m, --model <MODEL>           Codex model (default: gpt-6.3-astra)
  -e, --effort <EFFORT>         Reasoning effort (default: persistent)
  -t, --threads <N>             Max concurrent agent threads per session (default: 6)
  -s, --sandbox <MODE>          read-only | workspace-write | danger-full-access (default: workspace-write)
  -a, --ask-for-approval <POL>  never | on-request (default: never; mapped to -c approval_policy="...")
  -C, --cd <DIR>                Working root directory (default: current directory)
      --worktree                Run Codex in a new managed Git worktree
      --resume-session <ID>     Continue this exact native Codex session (not --last)
      --timeout <DURATION>      Hard process timeout, e.g. 65m, 1800s, or 0 to disable (default: 65m)
      --kill-after <DURATION>   Grace period after SIGTERM before SIGKILL (default: 30s)
      --skip-git-repo-check     Always pass --skip-git-repo-check
      --no-auto-skip-git        Never auto-add --skip-git-repo-check
  -f, --prompt-file <FILE>      Read prompt from FILE instead of stdin
      --log-dir <DIR>           Directory for saved logs and last-message files
  -h, --help                    Show this help message
EOF
}

die() {
  echo "ERROR: $*" >&2
  exit 2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -m|--model)
      [[ $# -ge 2 ]] || die "Missing value for $1"
      MODEL="$2"; shift 2 ;;
    -e|--effort)
      [[ $# -ge 2 ]] || die "Missing value for $1"
      EFFORT="$2"; shift 2 ;;
    -t|--threads)
      [[ $# -ge 2 ]] || die "Missing value for $1"
      THREADS="$2"; shift 2 ;;
    -s|--sandbox)
      [[ $# -ge 2 ]] || die "Missing value for $1"
      SANDBOX="$2"; shift 2 ;;
    -a|--ask-for-approval)
      [[ $# -ge 2 ]] || die "Missing value for $1"
      APPROVAL="$2"; shift 2 ;;
    -C|--cd)
      [[ $# -ge 2 ]] || die "Missing value for $1"
      WORKDIR="$2"; shift 2 ;;
    --worktree)
      WORKTREE=1; shift ;;
    --resume-session)
      [[ $# -ge 2 && "$2" =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ ]] || die "Invalid or missing session ID"
      RESUME_SESSION="$2"; shift 2 ;;
    --timeout)
      [[ $# -ge 2 ]] || die "Missing value for $1"
      HARD_TIMEOUT="$2"; shift 2 ;;
    --kill-after)
      [[ $# -ge 2 ]] || die "Missing value for $1"
      KILL_AFTER="$2"; shift 2 ;;
    --skip-git-repo-check)
      SKIP_GIT_CHECK="always"; shift ;;
    --no-auto-skip-git)
      SKIP_GIT_CHECK="never"; shift ;;
    -f|--prompt-file)
      [[ $# -ge 2 ]] || die "Missing value for $1"
      PROMPT_FILE_IN="$2"; shift 2 ;;
    --log-dir)
      [[ $# -ge 2 ]] || die "Missing value for $1"
      LOG_DIR="$2"; shift 2 ;;
    -h|--help)
      usage; exit 0 ;;
    --)
      shift
      EXTRA_ARGS=("$@")
      break ;;
    *)
      die "Unknown argument: $1 (use --help)" ;;
  esac
done

# Validate inputs
[[ -d "$WORKDIR" ]] || die "Working directory does not exist: $WORKDIR"
WORKDIR="$(cd "$WORKDIR" && pwd -P)"
if command -v cygpath >/dev/null 2>&1; then
  WORKDIR="$(cygpath -m "$WORKDIR")"
fi

[[ "$MODEL" =~ ^[A-Za-z0-9][A-Za-z0-9._:/@+-]*$ ]] || die "Invalid --model value: $MODEL"
[[ "$EFFORT" =~ ^[a-zA-Z0-9_-]+$ ]] || die "Invalid --effort value: $EFFORT"
[[ "$THREADS" =~ ^[1-9][0-9]*$ ]] || die "--threads must be a positive integer, got: $THREADS"

case "$SANDBOX" in
  read-only|workspace-write|danger-full-access) ;;
  *) die "Invalid --sandbox mode: $SANDBOX" ;;
esac

case "$APPROVAL" in
  never|on-request) ;;
  *) die "Invalid --ask-for-approval policy: $APPROVAL" ;;
esac

if ! command -v "$CODEX_BIN" >/dev/null 2>&1; then
  die "Codex binary not found or not executable: $CODEX_BIN"
fi

if [[ -n "$RESUME_SESSION" && "$WORKTREE" -eq 1 ]]; then
  die "Resume in the existing worktree; do not use --worktree"
fi

select_python() {
  if [[ -n "${CODEX_WRAPPER_PYTHON:-}" ]]; then
    if [[ -x "$CODEX_WRAPPER_PYTHON" ]] || command -v "$CODEX_WRAPPER_PYTHON" >/dev/null 2>&1; then
      printf '%s\n' "$CODEX_WRAPPER_PYTHON"
      return 0
    fi
  fi
  # On MINGW/MSYS/CYGWIN Windows, prefer native Windows Python (os.name == "nt")
  # so lock-key normalization and msvcrt locks match the monitor server.
  case "$(uname -s 2>/dev/null || true)" in
    MINGW*|MSYS*|CYGWIN*)
      local cand
      while IFS= read -r cand; do
        [[ -n "$cand" ]] || continue
        if "$cand" -c 'import os,sys; sys.exit(0 if os.name == "nt" else 1)' >/dev/null 2>&1; then
          printf '%s\n' "$cand"
          return 0
        fi
      done < <(type -aP python python3 2>/dev/null || true)
      if command -v py >/dev/null 2>&1; then
        cand="$(py -3 -c 'import os,sys; print(sys.executable) if os.name == "nt" else sys.exit(1)' 2>/dev/null | tr -d '\r' || true)"
        if [[ -n "$cand" ]]; then
          if command -v cygpath >/dev/null 2>&1; then
            cand="$(cygpath -u "$cand")"
          fi
          if [[ -x "$cand" ]]; then
            printf '%s\n' "$cand"
            return 0
          fi
        fi
      fi
      ;;
  esac
  if command -v python3 >/dev/null 2>&1; then
    printf '%s\n' "python3"
    return 0
  fi
  if command -v python >/dev/null 2>&1; then
    printf '%s\n' "python"
    return 0
  fi
  return 1
}

PYTHON="$(select_python)" || die "Python 3 is required for the workspace lock"

# Detect git repo state
IN_GIT_REPO=0
if git -C "$WORKDIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  IN_GIT_REPO=1
fi

if [[ "$WORKTREE" -eq 1 && "$IN_GIT_REPO" -eq 0 ]]; then
  die "--worktree requires a Git repository, but $WORKDIR is not inside one"
fi

ADD_SKIP_GIT=0
if [[ "$SKIP_GIT_CHECK" == "always" ]]; then
  ADD_SKIP_GIT=1
elif [[ "$SKIP_GIT_CHECK" == "auto" && "$IN_GIT_REPO" -eq 0 ]]; then
  ADD_SKIP_GIT=1
fi

# Prepare log and output files
mkdir -p "$LOG_DIR"
if command -v cygpath >/dev/null 2>&1; then
  LOG_DIR="$(cygpath -m "$LOG_DIR")"
fi
STAMP="$(date +%Y%m%d-%H%M%S)"
RAW_LOG_FILE="$(mktemp "${LOG_DIR}/run-${STAMP}-XXXXXX.log")"
LAST_MSG_FILE="${RAW_LOG_FILE%.log}.last.md"
PROMPT_TMP="$(mktemp "${LOG_DIR}/prompt-${STAMP}-XXXXXX.txt")"
: > "$LAST_MSG_FILE"

cleanup() {
  rm -f "$PROMPT_TMP"
}
trap cleanup EXIT

# Read prompt from --prompt-file or stdin
if [[ -n "$PROMPT_FILE_IN" ]]; then
  [[ -r "$PROMPT_FILE_IN" ]] || die "Prompt file is not readable: $PROMPT_FILE_IN"
  cat "$PROMPT_FILE_IN" > "$PROMPT_TMP"
else
  if [[ -t 0 ]]; then
    die "Prompt must be provided on stdin or via --prompt-file"
  fi
  cat > "$PROMPT_TMP"
fi

if ! grep -q '[^[:space:]]' "$PROMPT_TMP"; then
  die "Prompt is empty"
fi

# Assemble exact Codex command.
# Note: On codex-cli 0.177.4, `codex exec --ask-for-approval` errors with exit 2 and
# top-level `codex --ask-for-approval never exec` is silently ignored (falls back to on-request).
# Passing `-c approval_policy="..."` to `codex exec` reliably sets `approval: never`.
CMD=(
  "$CODEX_BIN"
  exec
  -m "$MODEL"
  -c "model_reasoning_effort=\"$EFFORT\""
  -c "agents.max_concurrent_threads_per_session=$THREADS"
  -c "approval_policy=\"$APPROVAL\""
  --sandbox "$SANDBOX"
  -C "$WORKDIR"
  --color never
)

if [[ "$WORKTREE" -eq 1 ]]; then
  CMD+=(--worktree)
fi

if [[ "$ADD_SKIP_GIT" -eq 1 ]]; then
  CMD+=(--skip-git-repo-check)
fi

if [[ ${#EXTRA_ARGS[@]} -gt 0 ]]; then
  CMD+=("${EXTRA_ARGS[@]}")
fi

# -C, --sandbox and --color are exec options, NOT resume options.
if [[ -n "$RESUME_SESSION" ]]; then
  CMD+=(resume -o "$LAST_MSG_FILE" "$RESUME_SESSION" -)
else
  CMD+=(-o "$LAST_MSG_FILE" -)
fi

parse_duration_secs() {
  local raw="$1"
  if [[ "$raw" =~ ^([0-9]+)s?$ ]]; then
    printf '%s\n' "${BASH_REMATCH[1]}"
  elif [[ "$raw" =~ ^([0-9]+)m$ ]]; then
    printf '%d\n' "$((10#${BASH_REMATCH[1]} * 60))"
  elif [[ "$raw" =~ ^([0-9]+)h$ ]]; then
    printf '%d\n' "$((10#${BASH_REMATCH[1]} * 3600))"
  elif [[ "$raw" =~ ^([0-9]+)d$ ]]; then
    printf '%d\n' "$((10#${BASH_REMATCH[1]} * 86400))"
  fi
}

GUARD_SCRIPT="$SCRIPT_DIR/codex_guard.py"
GUARD_BASH="$BASH"
if command -v cygpath >/dev/null 2>&1; then
  GUARD_SCRIPT="$(cygpath -m "$GUARD_SCRIPT")"
  GUARD_BASH="$(cygpath -m "$GUARD_BASH")"
fi

START_EPOCH="$(date +%s)"
TIMED_OUT=0
HARD_TIMEOUT_SECS=""
if [[ "$HARD_TIMEOUT" != "0" && "$HARD_TIMEOUT" != "none" ]]; then
  HARD_TIMEOUT_SECS="$(parse_duration_secs "$HARD_TIMEOUT")"
  CMD=(timeout --signal=TERM --kill-after="$KILL_AFTER" "$HARD_TIMEOUT" "${CMD[@]}")
fi
# Only the guard's stdout carries the child exit code. A guard failure or
# duplicate is NOT a completed Codex run and must not authorize a WIP PR.
EXIT_CODE="$("$PYTHON" -X utf8 "$GUARD_SCRIPT" "$WORKDIR" "$GUARD_BASH" "${CMD[@]}" \
  < "$PROMPT_TMP" 2> "$RAW_LOG_FILE")" || {
  rc=$?
  tail -n 10 "$RAW_LOG_FILE" >&2
  exit "$rc"
}
[[ "$EXIT_CODE" =~ ^[0-9]+$ ]] || die "No exit code received from Codex guard"
END_EPOCH="$(date +%s)"
ELAPSED_SECS=$((END_EPOCH - START_EPOCH))
if [[ "$HARD_TIMEOUT" != "0" && "$HARD_TIMEOUT" != "none" ]]; then
  if [[ "$EXIT_CODE" -eq 124 ]]; then
    TIMED_OUT=1
  elif [[ "$EXIT_CODE" -eq 137 && ( -z "$HARD_TIMEOUT_SECS" || $((ELAPSED_SECS + 2)) -ge "$HARD_TIMEOUT_SECS" ) ]]; then
    TIMED_OUT=1
  fi
fi

if [[ "$EXIT_CODE" -eq 0 ]]; then
  STATUS="ok"
elif [[ "$TIMED_OUT" -eq 1 ]]; then
  STATUS="timeout"
else
  STATUS="error"
fi

SESSION_ID="$("$PYTHON" -X utf8 "$GUARD_SCRIPT" --extract-session "$RAW_LOG_FILE" 2>/dev/null || true)"
if [[ "$STATUS" == error && -z "$SESSION_ID" ]]; then
  tail -n 10 "$RAW_LOG_FILE" >&2
  exit "$EXIT_CODE"
fi
SESSION_ID="${SESSION_ID:-$RESUME_SESSION}"
if [[ -n "$RESUME_SESSION" && "$SESSION_ID" != "$RESUME_SESSION" ]]; then
  die "Codex returned a different session than requested; refusing post-processing"
fi

# Print structured metadata for Pi
printf 'STATUS=%s\n' "$STATUS"
printf 'EXIT_CODE=%d\n' "$EXIT_CODE"
printf 'ELAPSED_SECONDS=%d\n' "$ELAPSED_SECS"
printf 'SESSION_ID=%s\n' "$SESSION_ID"
printf 'WORKDIR=%s\n' "$WORKDIR"
printf 'IN_GIT_REPO=%s\n' "$([[ "$IN_GIT_REPO" -eq 1 ]] && echo true || echo false)"
printf 'WORKTREE=%s\n' "$([[ "$WORKTREE" -eq 1 ]] && echo true || echo false)"
printf 'SKIP_GIT_REPO_CHECK=%s\n' "$([[ "$ADD_SKIP_GIT" -eq 1 ]] && echo true || echo false)"
printf 'MODEL=%s\n' "$MODEL"
printf 'EFFORT=%s\n' "$EFFORT"
printf 'THREADS=%s\n' "$THREADS"
printf 'SANDBOX=%s\n' "$SANDBOX"
printf 'APPROVAL=%s\n' "$APPROVAL"
printf 'HARD_TIMEOUT=%s\n' "$HARD_TIMEOUT"
printf 'LAST_MESSAGE_FILE=%s\n' "$LAST_MSG_FILE"
printf 'RAW_LOG_FILE=%s\n' "$RAW_LOG_FILE"

echo "--- LAST MESSAGE ---"
if [[ -s "$LAST_MSG_FILE" ]]; then
  MSG_BYTES="$(wc -c < "$LAST_MSG_FILE")"
  if [[ "$MSG_BYTES" -le 32768 ]]; then
    cat "$LAST_MSG_FILE"
    # Ensure trailing newline when -o omits it
    [[ "$(tail -c 1 "$LAST_MSG_FILE" | wc -l)" -eq 1 ]] || printf '\n'
  else
    "$PYTHON" -X utf8 -c 'import sys; sys.stdout.buffer.write(sys.stdin.buffer.read(32768).decode("utf-8", "ignore").encode())' < "$LAST_MSG_FILE"
    printf '\n\n[Truncated %d bytes; read full output at %s]\n' "$((MSG_BYTES - 32768))" "$LAST_MSG_FILE"
  fi
else
  echo "(No final message written to -o; showing tail of raw log)"
  tail -n 60 "$RAW_LOG_FILE" || true
fi

exit "$EXIT_CODE"
