# `server.py` Modular Refactor Plan (Strangler Pattern)

## Current Baseline Inventory
- **File:** `server.py` (14,331 lines, 236 top-level functions, 170 top-level constants/globals/locks, 3 classes: `MonitorConfig`, `MonitorHTTPServer`, `WorkflowHandler`).
- **Entrypoint / CLI:** `scripts/start_monitor.sh` invokes `python3 "${REPO_DIR}/server.py"`.
- **Frontend static contract:** `tests/test_frontend.mjs` reads `server.py` directly to verify relative ES modules imported by `office3d.js` (e.g. `"/office3d-nav.js"`) are listed in `server.py`.
- **Test import contract:** 8 Python test modules (`test_server.py`, `test_state_cache.py`, `test_overseer.py`, `test_e2e_pipeline.py`, `test_persistence_pipeline.py`, `test_persistence_e2e.py`, `test_agent_registry.py`, `test_reverification.py`) perform `import server` and reference 128 `server.<attr>` symbols, including 34 symbols patched via `unittest.mock.patch.object(server, ...)`.

### HTTP Routes Grouped by Domain
| Domain | Methods & Routes |
| --- | --- |
| **Static Assets** | `GET`/`HEAD` `/`, `/index.html`, `/favicon.ico`, `/styles.css`, `/app.js`, `/persistence-pipeline.js`, `/office3d.js`, `/office3d-nav.js` |
| **Shared Files & Media** | `GET` `/api/files`, `/api/images`, `/files/*`, `/images/*`, `/api/project-file`, `/api/pm-chat/pdf`, `/api/log`, `/api/brief`; `HEAD` `/files/*`, `/images/*`; `POST` `/api/files/upload`, `/api/images/upload`, `/api/files/delete`, `/api/images/delete` |
| **Telemetry (Usage & Tokens)** | `GET` `/api/usage`, `/api/tokens` |
| **Models & Defaults** | `GET` `/api/models`, `/api/defaults/models`; `POST` `/api/defaults/models` |
| **Audit** | `POST` `/api/audit/run` |
| **Persistence Pipeline** | `GET` `/api/persistence/state`; `POST` `/api/persistence/pr-watch/poll`, `/api/persistence/pr-watch/activate`, `/api/persistence/stage/override`, `/api/persistence/stage/action`, `/api/persistence/remediate`, `/api/persistence/settings` |
| **PM Chat** | `GET` `/api/pm-chat`; `POST` `/api/pm-chat/send`, `/api/pm-chat/stop`, `/api/pm-chat/reset` |
| **Plan Upload -> Tech Spec** | `GET` `/api/plan/status`; `POST` `/api/plan/upload`, `/api/plan/stop` |
| **Overseer** | `GET` `/api/overseer`; `POST` `/api/overseer/action` |
| **Projects & Agents** | `GET` `/api/projects`, `/api/agents`; `POST` `/api/project/clone` |
| **GitHub PRs** | `GET` `/api/github/prs` |
| **Automation** | `GET` `/api/automation`; `POST` `/api/automation` |
| **Pipeline & Stage Actions** | `POST` `/api/pipeline/start`, `/api/pipeline/stop`, `/api/pipeline/overrides`, `/api/stage/action` |
| **Dashboard State & Activity** | `GET` `/api/state`, `/api/activity` |

### Shared Globals, Caches & Locks (`server/state.py`)
- Paths & runtime singletons: `APP_DIR`, `BUNDLED_ORCHESTRATOR_DIR`, `_ACTIVE_AGENTS_DIR`, `_ACTIVE_SCAN_ROOTS`, `CSRF_TOKEN`, `_SERVER_BASE_URL`
- State/snapshot cache & executor: `_CACHE_LOCK`, `_CACHE`, `CACHE_TTL_SEC`, `PROJECTS_CACHE_TTL_SEC`, `AUDIT_STATE_CACHE_TTL_SEC`, `_STATUS_POOL`, `_STATUS_SLOTS`, `STATUS_TTL_SEC`, `STATUS_WAIT_SEC`
- Domain caches & locks: `_PR_CACHE*`, `_USAGE_CACHE*`, `_SYSTEM_USAGE_CACHE*`, `_AGY_LAST_GOOD*`, `_TOKEN_FILE_CACHE*`, `_AUDIT_LOCK`/`_AUDIT_ACTIVE`, `_PREV_CPU_SAMPLE`/`_CPU_SAMPLE_LOCK`, `_GH_OWNER*`, `_GH_REPOS*`, `_AUTO_START_LOCK`/`_AUTO_START_STATE`, `_LAUNCH_LOCK`/`_OVERRIDES_LOCK`/`_ACTIVE_LAUNCHES`/`_RESETTING_STAGES`, `_SLUG_CACHE*`, `_SPEC_PARSE_CACHE*`, `_LOG_META_CACHE*`, `_LOG_TAIL_CACHE*`, `_PR_SPEC_CACHE*`, `_PM_CHAT_LOCK`/`_PM_CHAT_ACTIVE`, `_PLAN_UPLOAD_LOCK`/`_PLAN_UPLOAD_ACTIVE`, `_OVERSEER_LOCK`/`_OVERSEER_ACTIVE`/`_OVERSEER_READY_SINCE`/`_OVERSEER_FAILED_SINCE`/`_OVERSEER_PR_MERGE_CACHE`/`_OVERSEER_HB_FLUSH_TS`, `_MODELS_CACHE*`, `_ORCH_MODS_CACHE*`
- Shared regexes, constants, and core OS/file/command primitives (`_command_output`, `run_cmd`, `safe_read_json`, `safe_read_tail`, `safe_read_head`, `parse_iso_utc`, `pid_alive`, `win_to_posix_path`, `_clean_pi_child_env`, `_invalidate_project_cache`, `_snapshot_future`, `get_agents_registry`, `get_project_profile`, `_resolve_pipeline_script`, `_project_role_available`).

---

## Namespace Package & Compatibility Design
Python resolves a regular package (`server/__init__.py`) ahead of a sibling module (`server.py`), which would shadow `server.py` whenever tests run `import server`.
To keep `server.py` as both the canonical module (`import server`) and executable entry point (`python3 server.py`) while hosting submodules under `server/`:
1. Keep `server/` as a PEP 420 namespace package (no `server/__init__.py`; subpackages `server/routes/__init__.py` and `server/services/__init__.py` exist normally).
2. Configure `__path__` (and `__spec__.submodule_search_locations`) at the top of `server.py`, plus `sys.modules.setdefault("server", sys.modules[__name__])` when run as `__main__`.
3. Provide a lightweight `srv_attr(name, default)` helper in `server/state.py` so services transparently honor runtime monkeypatches made via `unittest.mock.patch.object(server, ...)` in existing tests without changing a single test.
4. Keep `STATIC_ASSET_PATHS` (including `"/office3d-nav.js"`, etc.) declared in `server.py` so `tests/test_frontend.mjs` continues to pass unchanged.

---

## Ordered Extraction Slices (Phase 2)

1. **Slice 1 — Shared State, Static Assets & Shared Files/Media**
   - `server/state.py`
   - `server/services/files_service.py`
   - `server/routes/static.py`, `server/routes/files.py`
2. **Slice 2 — Usage, Quota & Token Telemetry**
   - `server/services/telemetry_service.py`
   - `server/routes/telemetry.py`
3. **Slice 3 — Model Discovery & Role Defaults**
   - `server/services/models_service.py`
   - `server/routes/models.py`
4. **Slice 4 — Audit & Persistence Pipeline**
   - `server/services/audit_service.py`
   - `server/routes/audit.py`, `server/routes/persistence.py`
5. **Slice 5 — PM Chat & Plan-to-Tech-Spec Upload**
   - `server/services/pm_chat_service.py`, `server/services/plan_service.py`
   - `server/routes/pm_chat.py`, `server/routes/plan.py`
6. **Slice 6 — Overseer Agent & Watchdog**
   - `server/services/overseer_service.py`
   - `server/routes/overseer.py`
7. **Slice 7 — Projects Discovery, Agent Registry & GitHub PRs**
   - `server/services/projects_service.py`, `server/services/github_service.py`
   - `server/routes/projects.py`, `server/routes/github.py`
8. **Slice 8 — Pipeline Execution, Stage Actions & Automation**
   - `server/services/pipeline_service.py`, `server/services/automation_service.py`
   - `server/routes/pipeline.py`, `server/routes/automation.py`
9. **Slice 9 — Dashboard State, Parsers & Activity Summary**
   - `server/services/parsers_service.py`, `server/services/state_service.py`, `server/services/activity_service.py`
   - `server/routes/dashboard.py`

---

## Verification Gate (Per Slice)
After each slice:
1. Run `uv run --with pytest pytest tests/test_server.py tests/test_state_cache.py tests/test_runtime_integrity.py` (noting baseline Windows-only POSIX failures such as `fcntl` in `orchestrator/run_history.py` and `os.getpgid` in `test_server.py` — zero regressions allowed).
2. Run domain-relevant additional tests (`test_overseer.py`, `test_agent_registry.py`, `test_persistence_pipeline.py`, `test_persistence_e2e.py`, `test_reverification.py`, `test_frontend.mjs`).
3. Commit the single slice cleanly (`refactor(server): extract <domain> routes and service`).
