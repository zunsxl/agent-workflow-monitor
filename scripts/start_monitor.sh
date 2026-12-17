#!/usr/bin/env bash
# Start, restart, stop, or inspect the local Agent Workflow Monitor server.
# Works from any working directory and safely survives laptop reboots.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
STATE_DIR="${XDG_CACHE_HOME:-$HOME/.cache}/agent-workflow-monitor"
PID_FILE="${STATE_DIR}/server.pid"
LOG_FILE="${STATE_DIR}/server.log"

# Optional persisted machine config (~/.config/agent-workflow-monitor/env)
CONFIG_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/agent-workflow-monitor/env"
if [[ -f "${CONFIG_FILE}" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "${CONFIG_FILE}"
  set +a
fi

ACTION="start"
HOST="${WORKFLOW_MONITOR_HOST:-127.0.0.1}"
PORT="${WORKFLOW_MONITOR_PORT:-8765}"
SCAN_ROOT="${WORKFLOW_SCAN_ROOTS:-}"
AGENTS_DIR="${WORKFLOW_AGENTS_DIR:-}"
NO_OPEN=0

if [[ $# -gt 0 ]]; then
  case "$1" in
    start|restart|stop|status)
      ACTION="$1"
      shift
      ;;
  esac
fi

require_arg() {
  local flag="$1"
  local argc="$2"
  if [[ "${argc}" -lt 2 ]]; then
    echo "ERROR: Missing value for ${flag}" >&2
    exit 2
  fi
}

validate_port() {
  local p="$1"
  if [[ ! "${p}" =~ ^[1-9][0-9]{0,4}$ ]] || (( p < 1 || p > 65535 )); then
    echo "ERROR: Invalid port '${p}' (must be an integer between 1 and 65535)." >&2
    exit 2
  fi
}

validate_host() {
  local h="$1"
  local host_re='^[][A-Za-z0-9.:_-]+$'
  if [[ -z "${h}" || ! "${h}" =~ ${host_re} ]]; then
    echo "ERROR: Invalid host '${h}'." >&2
    exit 2
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) require_arg "$1" $#; HOST="$2"; shift 2 ;;
    --host=*) HOST="${1#*=}"; shift ;;
    --port) require_arg "$1" $#; PORT="$2"; shift 2 ;;
    --port=*) PORT="${1#*=}"; shift ;;
    --scan-root) require_arg "$1" $#; SCAN_ROOT="$2"; shift 2 ;;
    --scan-root=*) SCAN_ROOT="${1#*=}"; shift ;;
    --agents-dir) require_arg "$1" $#; AGENTS_DIR="$2"; shift 2 ;;
    --agents-dir=*) AGENTS_DIR="${1#*=}"; shift ;;
    --no-open) NO_OPEN=1; shift ;;
    -h|--help)
      echo "Usage: $0 [start|restart|stop|status] [--host 127.0.0.1] [--port 8765] [--scan-root DIR] [--agents-dir DIR] [--no-open]"
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

validate_port "${PORT}"
validate_host "${HOST}"

case "${HOST}" in
  ""|0.0.0.0) PROBE_HOST="127.0.0.1" ;;
  "::"|"[::]") PROBE_HOST="[::1]" ;;
  *:*)
    if [[ "${HOST}" == \[*\] ]]; then
      PROBE_HOST="${HOST}"
    else
      PROBE_HOST="[${HOST}]"
    fi
    ;;
  *) PROBE_HOST="${HOST}" ;;
esac
HEALTH_URL="http://${PROBE_HOST}:${PORT}/api/health"

PYTHON_BIN=""
resolve_python() {
  if [[ -n "${PYTHON_BIN}" ]]; then
    echo "${PYTHON_BIN}"
    return 0
  fi
  local cand
  for cand in python3 python; do
    if command -v "${cand}" >/dev/null 2>&1; then
      if "${cand}" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1; then
        PYTHON_BIN="${cand}"
        echo "${PYTHON_BIN}"
        return 0
      fi
    fi
  done
  return 1
}

if [[ -z "${SCAN_ROOT}" ]]; then
  for cand in "$(dirname "${REPO_DIR}")" "${HOME}/Projects" "${HOME}/projects"; do
    if [[ -d "${cand}" ]]; then
      SCAN_ROOT="${cand}"
      break
    fi
  done
fi

check_health() {
  if command -v curl >/dev/null 2>&1; then
    curl -fsS --noproxy '*' --max-time 1.5 "${HEALTH_URL}" >/dev/null 2>&1
    return $?
  fi
  local py
  py="$(resolve_python || true)"
  if [[ -z "${py}" ]]; then
    return 1
  fi
  "${py}" - "${HEALTH_URL}" <<'PY' >/dev/null 2>&1
import sys, urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open(sys.argv[1], timeout=1.5) as resp:
    sys.exit(0 if resp.status == 200 else 1)
PY
}

wait_for_health() {
  local server_pid="${1:-}"
  if command -v curl >/dev/null 2>&1; then
    local i
    for (( i = 0; i < 20; i++ )); do
      if curl -fsS --noproxy '*' --max-time 1.5 "${HEALTH_URL}" >/dev/null 2>&1; then
        return 0
      fi
      if [[ -n "${server_pid}" ]] && ! kill -0 "${server_pid}" 2>/dev/null; then
        curl -fsS --noproxy '*' --max-time 1.5 "${HEALTH_URL}" >/dev/null 2>&1 && return 0
        return 1
      fi
      sleep 0.25
    done
    return 1
  fi
  local py
  py="$(resolve_python || true)"
  if [[ -z "${py}" ]]; then
    return 1
  fi
  # Single Python process wait-loop instead of spawning 20+ interpreters
  "${py}" - "${HEALTH_URL}" <<'PY' >/dev/null 2>&1
import sys, time, urllib.request
url = sys.argv[1]
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
deadline = time.monotonic() + 5.0
while True:
    try:
        with opener.open(url, timeout=1.5) as resp:
            if resp.status == 200:
                sys.exit(0)
    except Exception:
        pass
    if time.monotonic() >= deadline:
        sys.exit(1)
    time.sleep(0.25)
PY
}

get_posix_cmdline() {
  local pid="$1"
  [[ "${pid}" =~ ^[1-9][0-9]*$ ]] || return 0
  if [[ -r "/proc/${pid}/cmdline" ]]; then
    tr '\0' ' ' < "/proc/${pid}/cmdline" 2>/dev/null | tr -d '\r' || true
  elif command -v ps >/dev/null 2>&1; then
    ps -o args= -p "${pid}" 2>/dev/null | tr -d '\r' || true
  fi
}

cmdline_matches_monitor() {
  local cmdline="$1"
  [[ -n "${cmdline}" ]] || return 1
  local server_re='(^|[/\\[:space:]"'\''])server\.py([[:space:]"'\'']|$)'
  [[ "${cmdline}" =~ ${server_re} ]] || return 1
  if [[ "${cmdline}" == *"pgrep "* || "${cmdline}" == *"start_monitor.sh"* ]]; then
    return 1
  fi
  local port_re='(^|[[:space:]])--port([[:space:]]+|=)([^[:space:]"'\'']+)'
  if [[ "${cmdline}" =~ ${port_re} ]]; then
    [[ "${BASH_REMATCH[3]}" == "${PORT}" ]] || return 1
  fi
  return 0
}

win_pid_matches_monitor() {
  local wp="$1"
  [[ "${wp}" =~ ^[1-9][0-9]*$ ]] || return 1

  # Fast pre-filter with tasklist.exe before paying PowerShell startup cost
  if command -v tasklist.exe >/dev/null 2>&1; then
    local tl_out tl_lower
    tl_out="$(MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' tasklist.exe /FI "PID eq ${wp}" /FO CSV /NH 2>/dev/null | tr -d '\r' || true)"
    if [[ -n "${tl_out}" ]]; then
      tl_lower="$(printf '%s' "${tl_out}" | tr '[:upper:]' '[:lower:]')"
      if [[ "${tl_lower}" != *"python"* && "${tl_lower}" != *'"py.exe"'* ]]; then
        return 1
      fi
    fi
  fi

  local win_cmd=""
  if command -v powershell.exe >/dev/null 2>&1; then
    win_cmd="$(powershell.exe -NoProfile -NonInteractive -Command \
      "try { (Get-CimInstance Win32_Process -Filter 'ProcessId=${wp}').CommandLine } catch { (Get-WmiObject Win32_Process -Filter 'ProcessId=${wp}').CommandLine }" \
      < /dev/null 2>/dev/null | tr -d '\r' || true)"
  elif command -v wmic.exe >/dev/null 2>&1; then
    win_cmd="$(MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' wmic.exe process where "ProcessId=${wp}" get CommandLine /VALUE < /dev/null 2>/dev/null | tr -d '\r' || true)"
  fi

  cmdline_matches_monitor "${win_cmd}"
}

find_server_pids() {
  local raw_pids=""
  if command -v pgrep >/dev/null 2>&1; then
    raw_pids="$(
      {
        pgrep -f "${REPO_DIR}/server.py" 2>/dev/null || true
        pgrep -f "agent-workflow-monitor/server.py" 2>/dev/null || true
        pgrep -f "server.py" 2>/dev/null || true
      } | sort -u
    )"
  fi
  local p cmdline
  for p in ${raw_pids}; do
    [[ "${p}" =~ ^[1-9][0-9]*$ ]] || continue
    [[ "${p}" -eq $$ ]] && continue
    cmdline="$(get_posix_cmdline "${p}")"
    if cmdline_matches_monitor "${cmdline}"; then
      echo "${p}"
    fi
  done
}

stop_monitor() {
  local candidate_pids=()
  local verified_pids=()
  local seen_pids=" "
  local remove_pid_file=0

  if [[ -f "${PID_FILE}" ]]; then
    local saved_pid saved_cmd
    saved_pid="$(tr -d '[:space:]' < "${PID_FILE}" 2>/dev/null || true)"
    if [[ "${saved_pid}" =~ ^[1-9][0-9]*$ ]] && kill -0 "${saved_pid}" 2>/dev/null; then
      saved_cmd="$(get_posix_cmdline "${saved_pid}")"
      if cmdline_matches_monitor "${saved_cmd}"; then
        candidate_pids+=("${saved_pid}")
        remove_pid_file=1
      elif [[ "${saved_cmd}" != *"server.py"* ]]; then
        # Stale/recycled PID file pointing to an unrelated process; clear without killing it
        remove_pid_file=1
      fi
    else
      remove_pid_file=1
    fi
  fi

  local found p
  found="$(find_server_pids)"
  for p in ${found}; do
    candidate_pids+=("${p}")
  done

  local stopped=0
  local cmdline
  for p in "${candidate_pids[@]}"; do
    [[ "${p}" =~ ^[1-9][0-9]*$ ]] || continue
    [[ "${p}" -eq $$ ]] && continue
    [[ "${seen_pids}" == *" ${p} "* ]] && continue
    seen_pids="${seen_pids}${p} "
    if kill -0 "${p}" 2>/dev/null; then
      cmdline="$(get_posix_cmdline "${p}")"
      if cmdline_matches_monitor "${cmdline}"; then
        kill "${p}" 2>/dev/null || true
        verified_pids+=("${p}")
        stopped=1
      fi
    fi
  done

  if [[ "${remove_pid_file}" -eq 1 ]]; then
    rm -f "${PID_FILE}"
  fi

  if [[ "${stopped}" -eq 0 ]] && command -v netstat.exe >/dev/null 2>&1 && command -v taskkill.exe >/dev/null 2>&1; then
    local win_pids wp
    win_pids="$(
      {
        netstat.exe -ano -p tcp 2>/dev/null || true
        if [[ "${HOST}" == *:* ]]; then
          netstat.exe -ano -p tcpv6 2>/dev/null || true
        fi
      } | tr -d '\r' | awk -v port=":${PORT}" '$2 ~ (port "$") && $4 == "LISTENING" {print $5}' | sort -u || true
    )"
    for wp in ${win_pids}; do
      if [[ "${wp}" =~ ^[1-9][0-9]*$ ]]; then
        if win_pid_matches_monitor "${wp}"; then
          if MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' taskkill.exe /F /PID "${wp}" >/dev/null 2>&1; then
            stopped=1
          fi
        else
          echo "WARNING: Refusing to terminate Windows PID ${wp} on port ${PORT} (could not verify server.py command line)." >&2
        fi
      fi
    done
  fi

  if [[ "${#verified_pids[@]}" -gt 0 ]]; then
    # Poll up to 1.5s (30 x 0.05s) for graceful exit before SIGKILL
    local i alive
    for (( i = 0; i < 30; i++ )); do
      alive=0
      for p in "${verified_pids[@]}"; do
        if kill -0 "${p}" 2>/dev/null; then
          alive=1
          break
        fi
      done
      if [[ "${alive}" -eq 0 ]]; then
        break
      fi
      sleep 0.05
    done
    for p in "${verified_pids[@]}"; do
      if kill -0 "${p}" 2>/dev/null; then
        kill -9 "${p}" 2>/dev/null || true
      fi
    done
  fi

  if [[ "${stopped}" -eq 1 ]]; then
    echo "Stopped Agent Workflow Monitor."
  else
    echo "Agent Workflow Monitor was not running."
  fi
}

rotate_log_if_needed() {
  local max_bytes=$((10 * 1024 * 1024))
  if [[ -f "${LOG_FILE}" ]]; then
    local size
    size="$(wc -c < "${LOG_FILE}" 2>/dev/null | tr -d '[:space:]' || echo 0)"
    if [[ "${size}" =~ ^[0-9]+$ ]] && (( size > max_bytes )); then
      mv -f "${LOG_FILE}" "${LOG_FILE}.1" 2>/dev/null || : > "${LOG_FILE}"
    fi
  fi
}

open_browser() {
  local url="http://localhost:${PORT}"
  if [[ "${NO_OPEN}" -eq 1 ]]; then
    return 0
  fi
  if command -v cmd.exe >/dev/null 2>&1; then
    MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' cmd.exe /c start "" "${url}" < /dev/null >/dev/null 2>&1 || true
  elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "${url}" >/dev/null 2>&1 &
  elif command -v open >/dev/null 2>&1; then
    open "${url}" >/dev/null 2>&1 || true
  fi
}

case "${ACTION}" in
  status)
    if check_health; then
      pids="$(find_server_pids | tr '\n' ' ' | xargs || true)"
      echo "RUNNING on http://localhost:${PORT} (pid=${pids:-unknown}, scan-root=${SCAN_ROOT}, log=${LOG_FILE})"
      exit 0
    else
      echo "STOPPED (port ${PORT} not responding)"
      exit 1
    fi
    ;;
  stop)
    stop_monitor
    exit 0
    ;;
  restart)
    stop_monitor
    ;;
  start)
    if check_health; then
      pids="$(find_server_pids | tr '\n' ' ' | xargs || true)"
      echo "Agent Workflow Monitor already running on http://localhost:${PORT} (pid=${pids:-unknown})"
      open_browser
      exit 0
    fi
    ;;
esac

mkdir -p "${STATE_DIR}"
rotate_log_if_needed

PYTHON_EXEC="$(resolve_python || true)"
if [[ -z "${PYTHON_EXEC}" ]]; then
  echo "ERROR: Python 3.9+ not found (tried 'python3' and 'python')." >&2
  exit 1
fi

# Strip ephemeral pi-profile instance env vars when launched from inside a Pi session
# so dispatched child agents always resolve the real ~/.pi/agent directory.
if [[ "${PI_CODING_AGENT_DIR:-}" == *"/.pi-profile-switch/instances/"* || "${PI_CODING_AGENT_DIR:-}" == *"\\.pi-profile-switch\\instances\\"* ]]; then
  unset PI_CODING_AGENT_DIR
fi
unset PI_SESSION_FILE PI_SESSION_ID PI_PROVIDER PI_MODEL PI_REASONING_LEVEL PI_CODING_AGENT AI_AGENT
if [[ "${PATH:-}" == *"/.pi-profile-switch/instances/"* || "${PATH:-}" == *"\\.pi-profile-switch\\instances\\"* ]]; then
  _clean_path=""
  IFS=':' read -r -a _path_parts <<< "${PATH}"
  for _p in "${_path_parts[@]}"; do
    [[ "${_p}" == *"/.pi-profile-switch/instances/"* || "${_p}" == *"\\.pi-profile-switch\\instances\\"* ]] && continue
    _clean_path="${_clean_path:+${_clean_path}:}${_p}"
  done
  PATH="${_clean_path}"
  export PATH
fi
SERVER_ARGS=(
  --host "${HOST}"
  --port "${PORT}"
  --scan-root "${SCAN_ROOT}"
)
if [[ -n "${AGENTS_DIR}" ]]; then
  SERVER_ARGS+=(--agents-dir "${AGENTS_DIR}")
fi
nohup "${PYTHON_EXEC}" "${REPO_DIR}/server.py" \
  "${SERVER_ARGS[@]}" \
  >> "${LOG_FILE}" 2>&1 < /dev/null &
SERVER_PID=$!
echo "${SERVER_PID}" > "${PID_FILE}"
disown 2>/dev/null || true

if wait_for_health "${SERVER_PID}"; then
  echo "Started Agent Workflow Monitor on http://localhost:${PORT} (pid=${SERVER_PID}, host=${HOST}, scan-root=${SCAN_ROOT})"
  open_browser
  exit 0
fi

echo "ERROR: Agent Workflow Monitor failed to start on port ${PORT}. Recent log:" >&2
tail -n 20 "${LOG_FILE}" >&2 || true
exit 1
