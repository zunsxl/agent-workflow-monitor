#!/usr/bin/env bash
# Expose local Agent Workflow Monitor (127.0.0.1:8765) privately over HTTPS to your
# phone and other devices using `tailscale serve` (works with Windows or Linux Tailscale).
set -euo pipefail

PORT="${WORKFLOW_MONITOR_PORT:-8765}"
ACTION="${1:-on}"

if [[ ! "${PORT}" =~ ^[1-9][0-9]{0,4}$ ]] || (( PORT < 1 || PORT > 65535 )); then
  echo "ERROR: Invalid WORKFLOW_MONITOR_PORT '${PORT}' (must be an integer between 1 and 65535)." >&2
  exit 2
fi

find_tailscale() {
  if command -v tailscale >/dev/null 2>&1; then
    echo "tailscale"
    return 0
  fi
  for win_bin in \
    "/mnt/c/Program Files/Tailscale/tailscale.exe" \
    "/mnt/c/Program Files (x86)/Tailscale/tailscale.exe" \
    "/c/Program Files/Tailscale/tailscale.exe" \
    "/c/Program Files (x86)/Tailscale/tailscale.exe"; do
    if [[ -x "${win_bin}" ]]; then
      echo "${win_bin}"
      return 0
    fi
  done
  return 1
}

check_local_monitor() {
  local url="http://127.0.0.1:${PORT}/api/health"
  if command -v curl >/dev/null 2>&1; then
    curl -fsS --noproxy '*' --max-time 1.5 "${url}" >/dev/null 2>&1
    return $?
  fi
  local py="" cand
  for cand in python3 python; do
    if command -v "${cand}" >/dev/null 2>&1; then
      if "${cand}" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1; then
        py="${cand}"
        break
      fi
    fi
  done
  if [[ -n "${py}" ]]; then
    "${py}" - "${url}" <<'PY' >/dev/null 2>&1
import sys, urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open(sys.argv[1], timeout=1.5) as resp:
    sys.exit(0 if resp.status == 200 else 1)
PY
    return $?
  fi
  return 1
}

check_tailscale_auth() {
  local status_out
  if ! status_out="$("${TS_BIN}" status < /dev/null 2>&1)"; then
    echo "ERROR: Tailscale is not running or not authenticated." >&2
    if [[ -n "${status_out}" ]]; then
      echo "${status_out}" >&2
    fi
    echo "Sign into Tailscale (or run 'tailscale up') and re-run this script." >&2
    return 1
  fi
  return 0
}

disable_tailscale_serve() {
  local status_json=""
  local compact=""
  local have_json=0

  if status_json="$("${TS_BIN}" serve status --json < /dev/null 2>/dev/null | tr -d '\r')"; then
    have_json=1
    compact="$(printf '%s' "${status_json}" | tr -d '[:space:]')"
  fi

  if [[ "${have_json}" -eq 1 ]]; then
    if [[ -z "${compact}" || "${compact}" == "{}" || "${compact}" == "null" ]]; then
      echo "Tailscale Serve is already off (no active routes)."
      return 0
    fi
    local port_re="(127\\.0\\.0\\.1|localhost):${PORT}([^0-9]|$)"
    if [[ ! "${status_json}" =~ ${port_re} ]]; then
      echo "WARNING: No Tailscale Serve route targets 127.0.0.1:${PORT}; leaving unrelated routes untouched." >&2
      "${TS_BIN}" serve status < /dev/null >&2 || true
      echo "Run '\"${TS_BIN}\" serve reset' manually only if you intend to clear all Tailscale Serve routes." >&2
      return 0
    fi
  fi

  if "${TS_BIN}" serve --https=443 off < /dev/null >/dev/null 2>&1; then
    echo "Disabled Tailscale Serve HTTPS:443 route (http://127.0.0.1:${PORT})."
    return 0
  fi
  if "${TS_BIN}" serve off < /dev/null >/dev/null 2>&1; then
    echo "Disabled Tailscale Serve route (http://127.0.0.1:${PORT})."
    return 0
  fi

  echo "WARNING: Targeted 'tailscale serve --https=443 off' / 'tailscale serve off' failed or is unsupported." >&2
  echo "         Falling back to 'tailscale serve reset', which clears ALL Tailscale Serve routes on this node." >&2
  "${TS_BIN}" serve reset < /dev/null
  echo "Disabled Tailscale Serve via reset."
}

TS_BIN="$(find_tailscale || true)"
if [[ -z "${TS_BIN}" ]]; then
  cat >&2 <<'EOF'
Tailscale is not installed yet.
Install on Windows (recommended for WSL2):
  winget install Tailscale.Tailscale
Or download from https://tailscale.com/download (and install the Tailscale app on your phone).
Sign into the same account on both devices, then re-run:
  bash scripts/tailscale_setup.sh
EOF
  exit 1
fi

case "${ACTION}" in
  off|stop)
    disable_tailscale_serve
    ;;
  status)
    "${TS_BIN}" serve status < /dev/null
    ;;
  on|start)
    check_tailscale_auth
    if ! check_local_monitor; then
      echo "WARNING: Local Agent Workflow Monitor is not responding on http://127.0.0.1:${PORT}/api/health." >&2
      echo "         Start it with: bash scripts/start_monitor.sh start --port ${PORT}" >&2
    fi
    "${TS_BIN}" serve --bg "http://127.0.0.1:${PORT}" < /dev/null
    echo ""
    "${TS_BIN}" serve status < /dev/null
    cat <<'EOF'

SECURITY REMINDER:
  Agent Workflow Monitor is a local control plane with no built-in user authentication.
  Anyone permitted by your tailnet ACLs to reach this node over HTTPS can view projects,
  inspect logs, and trigger agent actions. Restrict access to your own devices in
  Tailscale Admin -> Access Controls (ACLs), and run:
    bash scripts/tailscale_setup.sh off
  when you no longer need remote access.
EOF
    ;;
  *)
    echo "Usage: $0 [on|off|status]" >&2
    exit 2
    ;;
esac
