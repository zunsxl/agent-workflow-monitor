#!/usr/bin/env python3
"""
Agent Workflow Monitor Server
Project-agnostic, read-only live dashboard for multi-agent orchestrator sessions.
Uses Python 3 standard library only (zero external dependencies).

Supports:
- Auto-discovering multiple Git repositories under --scan-root (or explicit --project paths)
- Dynamic orchestrator runtime directory detection (Saved/Logs/orchestrator, .orchestrator, logs/orchestrator)
- Optional integration with a repository's tools/orchestrator/{build_ticket_brief,dispatch}.py toolkit
- Watchdog v5.0 / v5.1 telemetry, DAG frontier, git worktrees, live logs, and context packets
"""

from __future__ import annotations

import argparse
import base64
import datetime
import fnmatch
import hashlib
import importlib.util
import json
import mimetypes
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, unquote, urlparse
import urllib.error
import urllib.request

APP_DIR = Path(__file__).resolve().parent
__path__ = [str(APP_DIR / "server")]
if __spec__ is not None:
    __spec__.submodule_search_locations = __path__
if __name__ == "__main__":
    sys.modules.setdefault("server", sys.modules[__name__])

from server.state import (  # noqa: E402
    AGY_STALE_FALLBACK_SEC,
    AUDIT_RUN_TIMEOUT_SEC,
    AUDIT_STATE_CACHE_TTL_SEC,
    AUTO_START_POLL_SEC,
    BUNDLED_ORCHESTRATOR_DIR,
    CACHE_TTL_SEC,
    CSRF_TOKEN,
    DEFAULT_ORCH_REL_CANDIDATES,
    DEFAULT_REMEDIATION_PASSES,
    EPHEMERAL_PI_ENV_KEYS,
    EXECUTOR_ERROR_RE,
    EXIT_FOOTER_RE,
    FALLBACK_ROLE_DEFAULTS,
    GH_REPOS_CACHE_TTL_SEC,
    GITHUB_PR_VERSION_RE,
    HANDOFF_POLL_SEC,
    MAX_REMEDIATION_PASSES,
    MERGE_BRANCH_SUBJECT_RE,
    MIN_REMEDIATION_PASSES,
    MODEL_OVERRIDE_HEADING_RE,
    MODELS_CACHE_TTL_SEC,
    OUTPUT_TRUNCATED_RE,
    OVERSEER_ANOMALY_COOLDOWN_SEC,
    OVERSEER_CRITICAL_COOLDOWN_SEC,
    OVERSEER_HANDOFF_GRACE_SEC,
    OVERSEER_HB_DISK_FLUSH_SEC,
    OVERSEER_HEARTBEAT_SEC,
    OVERSEER_ORCH_RETRY_GRACE_SEC,
    OVERSEER_PERIODIC_CHECK_SEC,
    OVERSEER_PR_MERGE_CACHE_TTL_SEC,
    OVERSEER_SESSION_MAX_BYTES,
    OVERSEER_SESSION_MAX_TURNS,
    OVERSEER_STALL_IDLE_SEC,
    OVERSEER_TURN_TIMEOUT_SEC,
    OVERSEER_WARNING_COOLDOWN_SEC,
    PIPELINE_ROLE_ALIASES,
    PLAN_UPLOAD_MAX_BYTES,
    PLAN_UPLOAD_TIMEOUT_SEC,
    PM_CHAT_SESSION_MAX_BYTES,
    PM_CHAT_SESSION_MAX_TURNS,
    PM_CHAT_TURN_TIMEOUT_SEC,
    POST_EXEC_AUTO_START_STAGES,
    PR_CACHE_TTL_SEC,
    PRIMARY_AUTO_START_STAGES,
    PROJECTS_CACHE_TTL_SEC,
    REVIEW_REMEDIATION_PASS_STAGES,
    RUNTIME_LINE_RE,
    SAFE_ENV_KEYS,
    SPEC_PR_BRANCH_RE,
    STATUS_TTL_SEC,
    STATUS_WAIT_SEC,
    SYSTEM_USAGE_CACHE_TTL_SEC,
    TICK_LOG_RE,
    TICKET_ID_RE,
    USAGE_CACHE_TTL_SEC,
    VALID_THINKING_LEVELS,
    VERSION_DIR_RE,
    WIP_COMMIT_RE,
    _ACTIVE_AGENTS_DIR,
    _ACTIVE_LAUNCHES,
    _ACTIVE_SCAN_ROOTS,
    _AGY_LAST_GOOD_BARS,
    _AGY_LAST_GOOD_LOCK,
    _AUDIT_ACTIVE,
    _AUDIT_LOCK,
    _AUTO_START_LOCK,
    _AUTO_START_STAGE_ALIASES,
    _AUTO_START_STATE,
    _BOOT_AGENTS_REG,
    _BOOT_STAGES,
    _CACHE,
    _CACHE_LOCK,
    _CPU_SAMPLE_LOCK,
    _GH_OWNER_CACHE,
    _GH_OWNER_LOCK,
    _GH_REPOS_CACHE,
    _GH_REPOS_LOCK,
    _LAUNCH_LOCK,
    _LOG_META_CACHE,
    _LOG_META_CACHE_LOCK,
    _LOG_META_CACHE_MAX,
    _LOG_TAIL_CACHE,
    _LOG_TAIL_CACHE_LOCK,
    _LOG_TAIL_CACHE_MAX,
    _MODELS_CACHE,
    _MODELS_CACHE_LOCK,
    _ORCH_MODS_CACHE,
    _ORCH_MODS_LOCK,
    _OVERSEER_ACTIVE,
    _OVERSEER_FAILED_SINCE,
    _OVERSEER_HB_FLUSH_TS,
    _OVERSEER_LOCK,
    _OVERSEER_PR_MERGE_CACHE,
    _OVERSEER_READY_SINCE,
    _OVERRIDES_LOCK,
    _PLAN_UPLOAD_ACTIVE,
    _PLAN_UPLOAD_LOCK,
    _PM_CHAT_ACTIVE,
    _PM_CHAT_LOCK,
    _PR_CACHE,
    _PR_CACHE_LOCK,
    _PR_SPEC_CACHE,
    _PR_SPEC_CACHE_LOCK,
    _PR_SPEC_CACHE_MAX,
    _PREV_CPU_SAMPLE,
    _RESETTING_STAGES,
    _SERVER_BASE_URL,
    _SLUG_CACHE,
    _SLUG_CACHE_LOCK,
    _SPEC_PARSE_CACHE,
    _SPEC_PARSE_CACHE_LOCK,
    _SPEC_PARSE_CACHE_MAX,
    _STATUS_POOL,
    _STATUS_SLOTS,
    _SYSTEM_USAGE_CACHE,
    _SYSTEM_USAGE_CACHE_LOCK,
    _TOKEN_FILE_CACHE,
    _TOKEN_FILE_CACHE_LOCK,
    _TOKEN_FILE_CACHE_MAX,
    _USAGE_CACHE,
    _USAGE_CACHE_LOCK,
    _clean_pi_child_env,
    _coerce_remediation_passes,
    _command_output,
    _invalidate_project_cache,
    _load_or_create_csrf_token,
    _load_persisted_auto_start_stages,
    _load_persisted_remediation_passes,
    _load_persisted_reset_suppressed,
    _project_role_available,
    _resolve_pipeline_script,
    _save_persisted_auto_start_stages,
    _snapshot_future,
    _unique_tmp_path,
    agent_registry,
    auto_start_config_path,
    get_agents_registry,
    get_project_profile,
    parse_iso_utc,
    persistence_pipeline,
    pid_alive,
    run_cmd,
    safe_read_head,
    safe_read_json,
    safe_read_tail,
    set_srv_attr,
    win_to_posix_path,
)
from server.services.files_service import (  # noqa: E402
    ALLOWED_IMAGE_EXTS,
    ALLOWED_MEDIA_PREFIXES,
    LOOK_LOCK_VER_MENTION_RE,
    MEDIA_PATH_RE,
    SHARED_FILE_MIMES,
    SHARED_FILE_UPLOAD_MAX_BYTES,
    SHARED_IMAGE_EXTS,
    SHARED_SANDBOX_CSP_EXTS,
    _allowed_media_prefixes,
    _classify_shared_file_kind,
    _resolve_look_lock_pdf,
    _resolve_safe_project_media,
    delete_shared_file,
    delete_shared_image,
    extract_pm_message_media,
    list_shared_files,
    list_shared_images,
    resolve_shared_file_path,
    resolve_shared_image_path,
    save_shared_file,
    shared_files_dir,
    shared_images_dir,
)
from server.routes import audit as audit_routes  # noqa: E402
from server.routes import automation as automation_routes  # noqa: E402
from server.routes import dashboard as dashboard_routes  # noqa: E402
from server.routes import files as files_routes  # noqa: E402
from server.routes import github as github_routes  # noqa: E402
from server.routes import models as models_routes  # noqa: E402
from server.routes import overseer as overseer_routes  # noqa: E402
from server.routes import persistence as persistence_routes  # noqa: E402
from server.routes import pipeline as pipeline_routes  # noqa: E402
from server.routes import plan as plan_routes  # noqa: E402
from server.routes import pm_chat as pm_chat_routes  # noqa: E402
from server.routes import projects as projects_routes  # noqa: E402
from server.routes import static as static_routes  # noqa: E402
from server.routes import telemetry as telemetry_routes  # noqa: E402
from server.services.activity_service import (  # noqa: E402
    _collect_descendant_activities,
    _describe_command_human,
    _extract_log_blocker_hint,
    _extract_ticket_id,
    _get_ps_tree_rows,
    _humanize_duration,
    build_pipeline_activity_summary,
)
from server.services.parsers_service import (  # noqa: E402
    ARCH_STEP_APPROVED_RE,
    ARCH_STEP_COLD_RE,
    ARCH_STEP_GATES_RE,
    GATE_DECISION_RE,
    GATE_FINDINGS_RE,
    GATE_SECTION_RE,
    PM_STEP_COLD_RE,
    PM_STEP_GATES_RE,
    PM_STEP_HANDOFF_RE,
    SPEC_APPROVED_RE,
    _GATE_ART_TALLY_RE,
    _GATE_CMD_SINGLE_RE,
    _GATE_FINDINGS_SHORT_RE,
    _GATE_FINDINGS_SLASH_RE,
    _GATE_INLINE_SLUG_RE,
    _GATE_PLAIN_DECISION_RE,
    _GATE_SUMMARY_LINE_RE,
    _KNOWN_GATE_NAMES_RE,
    _LINT_ART_ALL_PASS_RE,
    _LINT_ART_SKIP_LIST_RE,
    _REM_ROLE_TOKENS,
    _REMEDIATION_TICKET_RE,
    _REMEDIATION_WAVE_RE,
    _TICKET_CHECK_ID,
    _TICKET_CHECK_RANGE,
    _TICKET_ID_TOKEN_RE,
    _TICKET_PREFIX_RESULT,
    _TICKET_RENDER_INSPECTED,
    _TICKET_RESULT,
    _TICKET_SUBTEST_RESULT,
    _TICKET_TEST_FUNC_ID,
    _TICKET_UE_AUTO_TABLE,
    _TICKET_UNDERSCORE_CHECK,
    _TICKET_UNITTEST_SINGLE,
    _TICKET_VERIFY_ALL_TABLE,
    _apply_remediation_rollup,
    _classify_gate_key,
    _collect_git_refs,
    _current_review,
    _extract_gate_results,
    _extract_prompt_focus_text,
    _filter_superseded_remediation_tickets,
    _git_history,
    _infer_remediation_parent,
    _load_and_parse_tech_spec,
    _norm_verdict,
    _owns_patterns_overlap,
    _parse_gate_findings,
    _parse_ticket_id_list,
    _read_git_status,
    _read_latest_run_log,
    _record_gate_entry,
    _remediation_lineage,
    _remediation_prompt,
    _reverified_merge,
    _run_order,
    _ticket_verification,
    enrich_tickets_with_toolkit,
    evaluate_watchdog_health,
    find_brief_file,
    get_live_processes,
    get_worktree_git_info,
    match_post_impl_stage,
    parse_architect_substeps,
    parse_log_metadata,
    parse_orchestrator_substeps,
    parse_pm_substeps,
    parse_review_stage_substeps,
    parse_tech_spec,
    parse_ticket_substeps,
    read_tech_spec_text,
    strip_md_links,
)
from server.services.state_service import (  # noqa: E402
    _collect_state_snapshot,
    collect_state,
)
from server.services.automation_service import (  # noqa: E402
    _automation_watcher_loop,
    _capture_handoff_upstream_token,
    _compute_post_exec_dep_sig,
    _handoff_files,
    _pr_seen_key,
    _remediation_pass_child_env,
    check_and_auto_start_handoffs,
    check_and_auto_start_new_prs,
    get_automation_snapshot,
    get_stage_remediation_passes,
    normalize_auto_start_stage,
    set_automation_enabled,
    set_stage_auto_start,
    set_stage_remediation_passes,
)
from server.services.pipeline_service import (  # noqa: E402
    _extract_version_from_text,
    _find_live_ps_stage_pid,
    _find_live_stage_pid,
    _get_live_launched_pid,
    _is_runner_moved_past_stage,
    _live_role_keys_for_version,
    _matches_role_default,
    _meta_matches_version,
    _parse_pipeline_cli_tokens,
    _register_launched_proc,
    _reset_dispatches,
    _reset_stage_fallback,
    _role_keys_for_stage,
    _stage_reset_id_set,
    _terminate_active_files,
    _terminate_launched_procs,
    _terminate_pgid_or_pid,
    _terminate_pid_tree,
    _valid_cli_value,
    clear_run_overrides,
    clear_stale_run_overrides_on_startup,
    run_stage_action,
    save_run_overrides,
    start_pipeline_run,
    stop_pipeline_run,
)
from server.services.github_service import (  # noqa: E402
    _annotate_prs_with_pipeline_state,
    _fetch_pr_product_spec_text,
    _get_cached_github_prs,
    _parse_github_slug,
    _parse_github_slug_from_git_config,
    _poll_github_prs,
    _resolve_git_config_file,
    _sort_versions_desc,
    fetch_github_spec_prs,
)
from server.services.projects_service import (  # noqa: E402
    MonitorConfig,
    _is_linked_git_worktree,
    detect_github_owner,
    detect_versions,
    discover_projects,
    get_worktrees,
    inspect_pipeline_config,
    is_git_repo,
    list_github_owner_repos,
    load_orchestrator_modules,
    looks_like_monitored_project,
    make_project_id,
    resolve_orch_dir,
)
from server.services.overseer_service import (  # noqa: E402
    _append_overseer_journal,
    _build_overseer_turn_prompt,
    _cancel_overseer_turn,
    _check_pr_merged_status,
    _default_overseer_state,
    _find_overseer_profile_json,
    _find_overseer_spec_md,
    _finish_overseer_turn,
    _is_release_lock_completed,
    _load_overseer_profile_instructions,
    _overseer_busy,
    _overseer_check_interval_sec,
    _overseer_child_env,
    _overseer_claim_log,
    _overseer_command,
    _overseer_dir,
    _overseer_process_start,
    _overseer_rate_limited,
    _overseer_turn_timeout_sec,
    _overseer_watchdog_incidents,
    _parse_overseer_verdict,
    _read_overseer_journal,
    _read_overseer_state,
    _resolve_overseer_models,
    _strip_quoted_markdown_blocks,
    _write_overseer_state,
    detect_overseer_anomalies,
    get_overseer_snapshot,
    reset_overseer_state,
    sleep_overseer,
    stop_overseer_turn,
    tick_overseer_watchers,
    trigger_overseer_turn,
    wake_overseer,
)
from server.services.plan_service import (  # noqa: E402
    _SEMVER_CORE_RE,
    _architect_plan_defaults,
    _build_plan_to_tech_spec_prompt,
    _cleanup_plan_spec_worktree,
    _finalize_plan_pr,
    _find_architect_profile_json,
    _infer_next_plan_version,
    _load_architect_profile_instructions,
    _plan_status_path,
    _plan_upload_dir,
    _prepare_plan_spec_worktree,
    _read_plan_log_tail,
    _read_plan_status_disk,
    _resolve_default_base_branch,
    _write_plan_status_disk,
    get_plan_upload_status,
    start_plan_to_tech_spec,
    stop_plan_to_tech_spec,
)
from server.services.pm_chat_service import (  # noqa: E402
    _find_pm_profile_json,
    _load_pm_profile_instructions,
    _pm_chat_defaults,
    _pm_chat_dir,
    _read_pm_history,
    _write_pm_history,
    get_pm_chat_state,
    reset_pm_chat,
    send_pm_chat_message,
    stop_pm_chat_turn,
)
from server.services.audit_service import (  # noqa: E402
    _collect_audit_fs_metadata,
    collect_audit_pipeline_state,
    start_audit_run,
)
from server.services.models_service import (  # noqa: E402
    _compute_model_thinking_levels,
    _file_mtime_ns,
    _filter_models_by_pi_scope,
    _load_pi_enabled_models,
    _load_pi_model_metadata,
    _normalize_pipeline_mode,
    _pi_agent_dir,
    _split_model_thinking_suffix,
    default_models_config_path,
    get_builtin_role_defaults,
    get_role_defaults,
    list_available_models,
    load_user_default_models,
    parse_spec_model_overrides,
    save_user_default_models,
)
from server.services.telemetry_service import (  # noqa: E402
    _collect_system_usage_bars,
    _empty_token_bucket,
    _fetch_antigravity_quota_bars,
    _fetch_antigravity_quota_bars_via_cli,
    _fetch_codex_quota_bars,
    _finalize_token_bucket,
    _find_agy_cli,
    _format_window_label,
    _merge_token_bucket,
    _parse_agy_usage_output,
    _parse_session_jsonl_usage,
    _parse_worker_usage_json,
    _read_cpu_percent,
    collect_token_telemetry,
    collect_usage_snapshot,
)

STATIC_ASSET_PATHS: tuple[str, ...] = (
    "/styles.css",
    "/app.js",
    "/persistence-pipeline.js",
    "/office3d.js",
    "/office3d-nav.js",
)


class MonitorHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


class WorkflowHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    config: MonitorConfig = MonitorConfig([], [])

    def log_message(self, format: str, *args: Any) -> None:
        return

    def send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_file(self, path: Path, head_only: bool = False) -> None:
        if not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return
        mime, _ = mimetypes.guess_type(str(path))
        raw = path.read_bytes()
        if path.name == "index.html":
            html_str = raw.decode("utf-8", errors="replace")
            meta_tag = f'<meta name="csrf-token" content="{CSRF_TOKEN}" />'
            if "</head>" in html_str:
                html_str = html_str.replace("</head>", f"  {meta_tag}\n</head>", 1)
            raw = html_str.encode("utf-8")
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header(
                "Content-Type",
                f"{mime or 'application/octet-stream'}; charset=utf-8"
                if (mime or "").startswith("text/") or mime == "application/javascript"
                else (mime or "application/octet-stream"),
            )
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            if not head_only:
                self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_shared_file(self, raw_rel: str, head_only: bool = False) -> None:
        rel = unquote(raw_rel)
        target = resolve_shared_file_path(rel)
        if target is None:
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return
        ext = target.suffix.lower()
        mime = SHARED_FILE_MIMES.get(ext) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        try:
            raw = target.read_bytes()
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND, "File unreadable")
            return
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Content-Disposition", "inline")
            self.send_header("X-Content-Type-Options", "nosniff")
            if ext in SHARED_SANDBOX_CSP_EXTS:
                self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            if not head_only:
                self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_HEAD(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if files_routes.handle_head(self, path) or static_routes.handle_head(self, path):
            return
        self.send_response(HTTPStatus.NOT_FOUND)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def _verify_post_security(self) -> tuple[bool, str]:
        token = (self.headers.get("X-CSRF-Token") or "").strip()
        if not token or not secrets.compare_digest(token, CSRF_TOKEN):
            return False, "Missing or invalid X-CSRF-Token"
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            parsed_o = urlparse(origin)
            o_host = (parsed_o.hostname or "").lower()
            allowed_hosts = {"localhost", "127.0.0.1", "::1"}
            for hdr_name in ("Host", "X-Forwarded-Host"):
                raw_h = (self.headers.get(hdr_name) or "").strip()
                if raw_h:
                    first_h = raw_h.split(",")[0].strip()
                    hp = urlparse(f"http://{first_h}")
                    if hp.hostname:
                        allowed_hosts.add(hp.hostname.lower())
            extra_env = os.environ.get("WORKFLOW_ALLOW_ORIGINS", "")
            for tok in extra_env.split(","):
                tok = tok.strip()
                if tok:
                    ep = urlparse(tok if "://" in tok else f"http://{tok}")
                    if ep.hostname:
                        allowed_hosts.add(ep.hostname.lower())
            if o_host not in allowed_hosts:
                return False, f"Forbidden Origin: {origin}"
        return True, ""

    def _read_json_body(self, max_bytes: int = 262144) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            return None
        if length <= 0 or length > max_bytes:
            return None
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _resolve_strict_project(
        self,
        project_id: str | None,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], int, str]:
        proj, projects = self.config.resolve_project(project_id)
        if project_id and project_id != proj["id"]:
            matches = [p for p in projects if p.get("github_slug") == project_id]
            if len(matches) != 1:
                status = HTTPStatus.CONFLICT if matches else HTTPStatus.NOT_FOUND
                return None, projects, status, "Unknown or ambiguous project; select a checkout ID"
            proj = matches[0]
        return proj, projects, HTTPStatus.OK, ""

    def _resolve_orch_file(self, project_id: str | None, rel: str) -> Path | None:
        if not rel:
            return None
        proj, _, err_status, _ = self._resolve_strict_project(project_id)
        if proj is None or err_status != HTTPStatus.OK:
            return None
        if not proj.get("local_cloned", True) or not str(proj.get("orch_dir") or "").strip():
            return None
        orch_dir = Path(proj["orch_dir"]).resolve()
        target = (orch_dir / rel).resolve()
        if not str(target).startswith(str(orch_dir) + os.sep) or not target.is_file():
            return None
        return target

    def do_GET(self) -> None:
        try:
            self._handle_get()
        except Exception as exc:
            print(f"[http] GET {self.path} error: {exc}", file=sys.stderr, flush=True)
            self.send_json({"error": f"Internal server error: {exc}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    def _handle_get(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        project_id = qs.get("project", [None])[0]

        if files_routes.handle_get(self, path, qs, project_id):
            return

        if projects_routes.handle_get(self, path, qs, project_id):
            return

        if automation_routes.handle_get(self, path):
            return

        if pm_chat_routes.handle_get(self, path, project_id):
            return

        if plan_routes.handle_get(self, path, project_id):
            return

        if overseer_routes.handle_get(self, path, qs, project_id):
            return

        if dashboard_routes.handle_get(self, path, qs, project_id):
            return

        if github_routes.handle_get(self, path, qs, project_id):
            return

        if persistence_routes.handle_get(self, path, qs, project_id):
            return

        if models_routes.handle_get(self, path, qs, project_id):
            return

        if telemetry_routes.handle_get(self, path, qs, project_id):
            return

        if static_routes.handle_get(self, path):
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:
        try:
            self._handle_post()
        except Exception as exc:
            print(f"[http] POST {self.path} error: {exc}", file=sys.stderr, flush=True)
            self.send_json({"error": f"Internal server error: {exc}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    @staticmethod
    def _coerce_strict_bool(val: Any) -> bool | None:
        if isinstance(val, bool):
            return val
        if isinstance(val, int) and val in (0, 1):
            return bool(val)
        if isinstance(val, str):
            low = val.strip().lower()
            if low in ("true", "1", "yes", "on"):
                return True
            if low in ("false", "0", "no", "off", ""):
                return False
        return None

    def _handle_post(self) -> None:
        ok, err = self._verify_post_security()
        if not ok:
            self.send_json({"error": err}, status=HTTPStatus.FORBIDDEN)
            return

        parsed = urlparse(self.path)
        path = parsed.path

        if files_routes.handle_post_upload(self, parsed, path):
            return

        max_body = (
            2097152
            if path in ("/api/plan/upload", "/api/persistence/stage/action")
            else 262144
        )
        body = self._read_json_body(max_bytes=max_body)
        if body is None:
            self.send_json({"error": "Invalid JSON body"}, status=HTTPStatus.BAD_REQUEST)
            return

        if automation_routes.handle_post(self, path, body):
            return

        if files_routes.handle_post_delete(self, path, body):
            return

        if models_routes.handle_post(self, path, body):
            return

        project_id = body.get("project")
        proj, _, err_status, err_msg = self._resolve_strict_project(str(project_id) if project_id else None)
        if proj is None:
            self.send_json({"error": err_msg}, status=err_status)
            return

        if projects_routes.handle_post_clone(self, path, proj):
            return

        if not proj.get("local_cloned", True) or not proj.get("path"):
            self.send_json({"error": f"Project {proj.get('display_name') or proj['name']} is not cloned locally yet. Click 'Clone Locally' first."}, status=HTTPStatus.BAD_REQUEST)
            return

        project_dir = Path(proj["path"])
        orch_dir = Path(proj["orch_dir"])

        if pm_chat_routes.handle_post(self, path, body, proj, project_dir, orch_dir):
            return

        if persistence_routes.handle_post(self, path, body, proj):
            return

        if plan_routes.handle_post(self, path, body, proj, project_dir, orch_dir):
            return

        if overseer_routes.handle_post(self, path, body, proj, project_dir, orch_dir):
            return

        if pipeline_routes.handle_post(self, path, body, proj, project_dir, orch_dir):
            return

        if audit_routes.handle_post(self, path, body, project_dir, orch_dir):
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Project-Agnostic Agent Workflow Monitor")
    parser.add_argument(
        "--project",
        action="append",
        default=[],
        help="Explicit project repository directory to monitor (repeatable). Falls back to PROJECT_DIR env var.",
    )
    parser.add_argument(
        "--scan-root",
        action="append",
        default=[],
        help="Directory to scan for Git repositories with orchestrator sessions (repeatable). Falls back to WORKFLOW_SCAN_ROOTS (colon-separated) or ~/projects.",
    )
    parser.add_argument(
        "--orch-dir",
        default=os.environ.get("WORKFLOW_ORCH_DIR") or None,
        help="Optional relative or absolute path override for the orchestrator runtime directory.",
    )
    parser.add_argument(
        "--agents-dir",
        default=os.environ.get("WORKFLOW_AGENTS_DIR") or None,
        help="Path to the zunsxl/agents repository containing registry.json and agents/*.md (defaults to WORKFLOW_AGENTS_DIR or <scan-root>/agents).",
    )
    parser.add_argument(
        "--github-owner",
        default=os.environ.get("WORKFLOW_GITHUB_OWNER") or None,
        help="GitHub user/org whose repositories populate the project selector (defaults to authenticated `gh` user).",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    return parser


def resolve_cli_paths(args: argparse.Namespace) -> tuple[list[Path], list[Path]]:
    explicit_projects = [Path(p).expanduser().resolve() for p in args.project if p]
    env_project = os.environ.get("WORKFLOW_PROJECT_DIR") or os.environ.get("PROJECT_DIR")
    if env_project and not explicit_projects:
        explicit_projects.append(Path(env_project).expanduser().resolve())

    scan_roots = [Path(r).expanduser().resolve() for r in args.scan_root if r]
    env_roots = os.environ.get("WORKFLOW_SCAN_ROOTS", "")
    if env_roots and not scan_roots:
        for tok in env_roots.split(os.pathsep):
            if tok.strip():
                scan_roots.append(Path(tok.strip()).expanduser().resolve())

    if not explicit_projects and not scan_roots:
        default_projects_dir = Path.home() / "projects"
        if default_projects_dir.is_dir():
            scan_roots.append(default_projects_dir.resolve())
        else:
            scan_roots.append(Path.cwd().resolve())

    return explicit_projects, scan_roots


def main() -> None:
    cleaned = _clean_pi_child_env()
    os.environ.clear()
    os.environ.update(cleaned)
    parser = build_arg_parser()
    args = parser.parse_args()
    explicit_projects, scan_roots = resolve_cli_paths(args)

    agents_dir = Path(args.agents_dir).expanduser().resolve() if getattr(args, "agents_dir", None) else None
    WorkflowHandler.config = MonitorConfig(
        explicit_projects=explicit_projects,
        scan_roots=scan_roots,
        explicit_orch_rel=args.orch_dir,
        github_owner=args.github_owner,
        agents_dir=agents_dir,
    )
    projects = WorkflowHandler.config.get_projects()
    clear_stale_run_overrides_on_startup(projects)
    watched_summary = ", ".join(f"{p['name']} ({p['path']})" for p in projects)

    stop_event = threading.Event()
    watcher_thread = threading.Thread(
        target=_automation_watcher_loop,
        args=(WorkflowHandler.config, stop_event),
        daemon=True,
    )
    watcher_thread.start()

    set_srv_attr("_SERVER_BASE_URL", f"http://127.0.0.1:{args.port}")
    server = MonitorHTTPServer((args.host, args.port), WorkflowHandler)
    print(
        f"Agent Workflow Monitor listening on http://localhost:{args.port} (projects: {watched_summary})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        server.server_close()


if __name__ == "__main__":
    main()
