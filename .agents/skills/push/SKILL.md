---
name: push
description: >-
  Commit and push local agent-workflow-monitor changes to origin/main, reload the
  running agent-workflow-monitor server preserving its CLI flags, and verify health.
  Use when the user runs `/push` or asks to deploy/push and reload the monitor server.
---

# Push & Reload `agent-workflow-monitor`

Deploy local changes in `agent-workflow-monitor` by committing and pushing to `origin/main`, restarting the live `server.py` process with its existing flags, and verifying the HTTP health endpoints.

## Procedure

### 1. Inspect working tree & branch
- Verify the repository root is `agent-workflow-monitor` and check `git status --short` and `git branch --show-current`.
- Confirm you are on `main` (if on another branch, confirm with the user before merging or pushing to `main`).
- Never stage secret files (`.env`, credentials) or temporary logs (`server.log`, `Saved/`).

### 2. Commit and push to `origin/main`
- If there are uncommitted changes:
  - Stage the intended tracked/untracked project files (`git add ...`).
  - Commit with a concise, descriptive message summarizing the changes.
- Push to `origin main`:
  ```powershell
  git push origin main
  ```
- Record the pushed commit SHA (`git rev-parse --short HEAD`).

### 3. Reload the running `server.py` process
Detect the currently running `server.py` process so its exact runtime flags (`--host`, `--port`, `--scan-root`, `--agents-dir`, etc.) are preserved.

**Windows (PowerShell):**
```powershell
$existing = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match "agent-workflow-monitor[\\/]+server\.py" }
# Extract existing python executable and flags (or fall back to defaults below):
#   --host 0.0.0.0 --port 8765 --scan-root "<parent-of-repo>" --agents-dir "<parent-of-repo>/agents"
if ($existing) {
    $existing | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 1
}
$p = Start-Process -FilePath $pythonExe -ArgumentList $serverArgs -WorkingDirectory $repoRoot -WindowStyle Hidden -PassThru
Start-Sleep -Seconds 2
```

**Linux / macOS (Bash):**
```bash
# Capture existing server.py args if running, stop it cleanly, and relaunch detached:
pkill -f "agent-workflow-monitor/server.py" || true
sleep 1
nohup python3 server.py --host 0.0.0.0 --port 8765 --scan-root "$(dirname "$PWD")" --agents-dir "$(dirname "$PWD")/agents" >/dev/null 2>&1 &
sleep 2
```

### 4. Verify server health
Confirm the reloaded server responds with `200 OK` on its local port (default `8765`):
- `GET http://127.0.0.1:<port>/api/agents` -> `200`
- `GET http://127.0.0.1:<port>/api/models` -> `200`

### 5. Report summary
Reply concisely with:
- Commit SHA and `origin/main` push status
- New server PID, bind address/port, and flags used
- Health check results (`/api/agents` and `/api/models`)
