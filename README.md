# Agent Workflow Monitor

A zero-dependency local web dashboard, project-agnostic orchestration engine (`orchestrator/`), and autonomous pipeline control plane for multi-agent workflows across any Git repository.

## Cross-Repository Architecture

- **`zunsxl/agents`** — Canonical, project-agnostic and model/provider-agnostic agent profiles (`registry.json` + `agents/*.md` with `{{PLACEHOLDER}}` filler sections).
- **Target Project Repository** (e.g. `zunsxl/the-winds-of-murim`) — Pure project source code, docs, and a root `project-profile.json` that populates the agnostic agent filler sections and build/review/verification settings.
- **`zunsxl/agent-workflow-monitor` (this repo)** — Workflow dashboard (`server.py`, `app.js`, `office3d.js`), orchestration engine (`orchestrator/`), and look-lock deck builder (`tools/art/`). Consumes `zunsxl/agents` + `<project>/project-profile.json` at runtime.

## Features
- **Project-Agnostic & GitHub Owner Discovery:** Auto-discovers non-archived GitHub repositories under your authenticated GitHub account (or `--github-owner <user>` / `WORKFLOW_GITHUB_OWNER`) alongside local checkouts under `--scan-root` (detecting `project-profile.json`, orchestrator logs, or technical specs), with one-click **Clone Locally** for remote-only repos.
- **Dynamic Agent & Project Hydration (`orchestrator/agent_registry.py`):** Loads role definitions, aliases, and stages from `zunsxl/agents/registry.json` and hydrates each `agents/<role>.md` template with the target repository's `project-profile.json` at dispatch time.
- **Bundled Orchestration Engine (`orchestrator/`):** Owns `pipeline.py`, `dispatch.py`, `watchdog.py` (v5.1), `audit.py`, `build_ticket_brief.py`, `common.py`, `run_history.py`, and `usage_stream.py` so target project repositories need zero orchestration code.
- **GitHub Open-PR Version Selector & Spec PR Watcher:** Tracks active versions from open `vX.Y.Z-spec` / `vX.Y.Z-impl` PRs, parses optional `## Workflow Model Overrides` from `docs/specs/vX.Y.Z.md`, and provides live per-role model controls persisted locally in `~/.config/agent-workflow-monitor/default-models.json`.
- **Unified End-to-End Pipeline Graph & External Overseer:** Visualizes `Product Manager → Software Architect → Orchestrator → Execution Pipeline (ARCH-NNN DAG) → Stage 1 Gates & Visual Review → Stage 2 Code Review → Release Gate`, supervised externally by the control-plane `overseer`.
- **Localhost & CSRF Hardened:** Binds `127.0.0.1` by default and protects mutating `POST` endpoints with per-process CSRF tokens and `Origin` checks.

## Quick Start

Requires Python 3.10+ (standard library only, no `pip install` needed).

```bash
# Auto-discover projects and sibling zunsxl/agents checkout under ~/projects
python3 server.py --port 8765

# Explicitly point at zunsxl/agents and scan a workspace root
python3 server.py --scan-root /path/to/workspace --agents-dir /path/to/agents --port 8765

# Or use the background lifecycle helper
./scripts/start_monitor.sh start   # start|restart|stop|status
```

Then open **http://localhost:8765** in your browser.

### Persistence Pipeline & Codex Remediation

The Persistence pipeline automatically polls open GitHub pull requests and immediately grabs and activates whenever an open PR title contains `[PERSISTENCE]` (checking out the PR branch and running `Orchestrator → Quality Gates → Art Reviewer → Code Review → Release`, with automatic Remediation on any failure).

Codex remediation uses `skills/codex-persistent-exec/` (Python 3.10+, Git, Bash, Codex CLI; use Git Bash on Windows). Set `CODEX_PERSISTENT_EXEC_SKILL_DIR` to use a compatible external skill instead. For the Pi slash command, install the whole directory under `~/.pi/agent/skills/` and run `/reload`.

One Codex invocation per worktree is allowed, even across separate log directories or monitor restarts. A duplicate gets HTTP 409 or standalone wrapper exit 75. OS locks release automatically; do not delete lock files. If the wrapper crashes, inspect `wrapper.stdout.log`, `wrapper.stderr.log` and the `run-*.log` in the run directory. No git commit or downstream stage starts without a verified result.

### Environment Variables
- `WORKFLOW_AGENTS_DIR`: Path to the local `zunsxl/agents` repository (auto-discovers `<scan-root>/agents` or `../agents` when omitted).
- `WORKFLOW_PROJECT_DIR` (or `PROJECT_DIR`): Default project directory if `--project` is omitted.
- `WORKFLOW_SCAN_ROOTS`: Path-separated (`:` on Linux/macOS, `;` on Windows) list of directories to scan for repositories.
- `WORKFLOW_ORCH_DIR`: Override the relative or absolute orchestrator runtime log directory (by default uses `project-profile.json` `paths.orchestrator_logs` or auto-detects `Saved/Logs/orchestrator`, `.orchestrator`, `logs/orchestrator`, `tmp/orchestrator`).
- `WORKFLOW_GITHUB_OWNER`: GitHub user/org for repository discovery.

## API Endpoints
- `GET /api/projects` — List discovered/configured projects and their live watchdog/active counts.
- `GET /api/agents[?project=<id>&role=<role>]` — Inspect the loaded `zunsxl/agents` registry and optionally preview a project-hydrated role profile.
- `GET /api/state?project=<id>&version=<ver>` — Full dashboard snapshot for a project and version.
- `GET /api/github/prs?project=<id>&refresh=0|1` — Poll GitHub for open `vX.Y.Z-spec` PRs and parse product-spec model overrides.
- `GET /api/models?project=<id>` — Live provider/model catalog and per-role local defaults.
- `GET /api/usage?project=<id>&refresh=0|1` — Live provider quota usage bars and local system resource bars (CPU, RAM, GPU/VRAM, Disk).
- `POST /api/pipeline/start` *(requires `X-CSRF-Token`)* — Launch `orchestrator/pipeline.py run` against the selected project.
- `POST /api/pipeline/stop` *(requires `X-CSRF-Token`)* — Stop an active pipeline run cleanly.
- `POST /api/pipeline/overrides` *(requires `X-CSRF-Token`)* — Persist per-role model overrides (`run-overrides.json`).
- `POST /api/stage/action` *(requires `X-CSRF-Token`)* — Execute `start`, `stop`, `resume`, or `reset` on an individual pipeline stage.
- `GET /api/automation` / `POST /api/automation` *(requires `X-CSRF-Token`)* — Inspect or toggle per-stage **Auto-Start** and remediation pass settings.
- `GET /api/overseer?project=<id>&version=<ver>` / `POST /api/overseer/action` *(requires `X-CSRF-Token`)* — Inspect or control the external **Overseer** (`wake`, `sleep`, `check`, `stop`, `reset`).
- `GET /api/pm-chat?project=<id>` / `POST /api/pm-chat/{send,stop,reset}` *(requires `X-CSRF-Token`)* — Interactive multi-turn chat with the project-hydrated `product-manager` role.
- `GET /api/log?project=<id>&file=<rel>&tail=220` — Tail of a child agent log inside the project's orchestrator runtime directory.
- `GET /api/brief?project=<id>&file=<rel>` — Compiled Ticket Context Packet markdown.

## Mobile / Phone Access via Tailscale

1. Install **Tailscale** on your workstation and mobile device under the same account.
2. Start the monitor locally (`./scripts/start_monitor.sh`) and expose it privately over HTTPS to your tailnet:
   ```bash
   ./scripts/tailscale_setup.sh        # runs: tailscale serve --bg http://127.0.0.1:8765
   ./scripts/tailscale_setup.sh status # prints your private https://<pc>.<tailnet>.ts.net URL
   ./scripts/tailscale_setup.sh off    # turns off Tailscale Serve
   ```

## Handoffs and Verification

- `Completed` records worker exit, not integration. Automatic and manual review launches require integration evidence, and subsequent reviews must match the current implementation commit and postdate their prerequisites. Reset or failed work invalidates older evidence.
- A nonzero exit can coexist with a genuine Git merge. Missing verification is shown as unknown, not inferred from the merge. Independently rechecked art tickets retain a SHA-256-bound report under `<version>/rechecks/<ticket>.log` and an entry in `reverified-merges.json`.
- Watchdog **degraded** indicates incomplete telemetry or slow polling separately from process liveness.

## Tests

```bash
npm test  # Python unittest discovery (server, orchestrator, agent registry, look-lock) + Node frontend tests
```
