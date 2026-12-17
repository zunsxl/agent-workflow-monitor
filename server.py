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
import gzip
import hashlib
import json
import mimetypes
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
import traceback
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
    PathLRUCache,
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
    _IMMUTABLE_GIT_CACHE,
    _IMMUTABLE_GIT_CACHE_MAX,
    _IMMUTABLE_GIT_LOCK,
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
    _STATIC_FILE_CACHE,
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
    atomic_write_json,
    atomic_write_text,
    auto_start_config_path,
    clean_pi_child_env,
    file_lock,
    get_agents_registry,
    get_project_profile,
    get_striped_lock,
    immutable_git_cache_get,
    immutable_git_cache_set,
    is_path_within,
    parse_iso_utc,
    persistence_pipeline,
    pid_alive,
    pid_matches_identity,
    proc_start_ticks,
    run_cmd,
    safe_getpgid,
    safe_read_head,
    safe_read_json,
    safe_read_tail,
    set_srv_attr,
    terminate_process_tree,
    valid_cli_value,
    valid_git_ref,
    valid_github_slug,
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
    WORKFLOW_MONITOR_MARKER_FILE,
    _is_linked_git_worktree,
    detect_github_owner,
    detect_versions,
    discover_projects,
    get_worktrees,
    github_repo_has_workflow_monitor_marker,
    has_workflow_monitor_marker,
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
    stop_audit_run,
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
    prewarm_models_async,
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
    "/vendor/three/three.module.js",
    "/vendor/three/OrbitControls.js",
    "/vendor/three/three.core.js",
)

SAFE_INLINE_SHARED_EXTS: frozenset[str] = frozenset({
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".ico",
    ".avif",
    ".pdf",
    ".txt",
    ".md",
    ".json",
    ".csv",
    ".log",
    ".mp4",
    ".webm",
    ".ogg",
    ".mp3",
    ".wav",
})
SHARED_FILE_CSP = "sandbox; default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'"
_COMPRESSIBLE_STATIC_EXTS: frozenset[str] = frozenset({
    ".html",
    ".htm",
    ".css",
    ".js",
    ".mjs",
    ".json",
    ".txt",
    ".md",
    ".svg",
})
_STATIC_GZIP_MAX_BYTES = 2 * 1024 * 1024
_STREAM_CHUNK_BYTES = 65536
_KEEP_ALIVE_MAX_REQUESTS = 100
_KEEP_ALIVE_TIMEOUT_SEC = 15
_SOCKET_TIMEOUT_SEC = 30.0
_AUTO_ETAG_JSON_PATHS: frozenset[str] = frozenset({"/api/state", "/api/persistence/state"})
_IMPORTMAP_SCRIPT_RE = re.compile(
    r'<script\b[^>]*type=["\']importmap["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})
_LOOPBACK_CLIENT_IPS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"})


def parse_bool_qs(qs: dict[str, list[str]], key: str, default: bool = False) -> bool:
    """Parse a boolean query-string parameter safely."""
    raw = (qs.get(key, [""])[0] or "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def parse_int_qs(
    qs: dict[str, list[str]],
    key: str,
    default: int,
    *,
    min_val: int | None = None,
    max_val: int | None = None,
) -> tuple[int | None, str]:
    """Parse and optionally clamp an integer query-string parameter."""
    raw_list = qs.get(key)
    raw = (raw_list[0] if raw_list else "") or ""
    if not raw.strip():
        val = default
    else:
        try:
            val = int(raw.strip())
        except (TypeError, ValueError):
            return None, f"Invalid {key} parameter: {raw}"
    if min_val is not None:
        val = max(min_val, val)
    if max_val is not None:
        val = min(max_val, val)
    return val, ""


def parse_optional_int(raw: Any, name: str = "value") -> tuple[int | None, str]:
    """Parse an optional JSON integer field, rejecting booleans and malformed values."""
    if raw in (None, ""):
        return None, ""
    if isinstance(raw, bool):
        return None, f"Invalid {name}: {raw}"
    try:
        return int(raw), ""
    except (TypeError, ValueError):
        return None, f"Invalid {name}: {raw}"


def _build_index_csp(has_vendor_three: bool, extra_script_tokens: tuple[str, ...] = ()) -> str:
    script_parts = ["'self'", *extra_script_tokens]
    if not has_vendor_three:
        script_parts.append("https://cdn.jsdelivr.net")
    return (
        f"default-src 'self'; "
        f"script-src {' '.join(script_parts)}; "
        f"style-src 'self' 'unsafe-inline'; "
        f"img-src 'self' data: blob:; "
        f"font-src 'self' data:; "
        f"connect-src 'self'; "
        f"object-src 'none'; "
        f"base-uri 'self'; "
        f"frame-ancestors 'none'"
    )


def _load_index_html_entry(path: Path, csrf_token: str) -> tuple[bytes, bytes | None, tuple[str, ...]]:
    with path.open("rb") as fh:
        raw_disk = fh.read()
    html_str = raw_disk.decode("utf-8", errors="replace")
    meta_tag = f'<meta name="csrf-token" content="{csrf_token}" />'
    if "</head>" in html_str:
        html_str = html_str.replace("</head>", f"  {meta_tag}\n</head>", 1)
    importmap_hashes: list[str] = []
    for match in _IMPORTMAP_SCRIPT_RE.finditer(html_str):
        digest = base64.b64encode(hashlib.sha256(match.group(1).encode("utf-8")).digest()).decode("ascii")
        importmap_hashes.append(f"'sha256-{digest}'")
    raw_out = html_str.encode("utf-8")
    gz_out = gzip.compress(raw_out, compresslevel=6) if len(raw_out) > 1024 else None
    return raw_out, gz_out, tuple(importmap_hashes)


def _load_compressible_asset_entry(path: Path) -> tuple[bytes, bytes | None]:
    with path.open("rb") as fh:
        raw = fh.read()
    gz = gzip.compress(raw, compresslevel=6) if len(raw) > 1024 else None
    return raw, gz


def _parse_byte_range(range_header: str, file_size: int) -> tuple[str, int, int]:
    """Parse a single HTTP ``Range: bytes=...`` header per RFC 7233.

    Returns ``("none", 0, max(0, file_size - 1))`` if not a single byte range,
    ``("ok", start, end)`` if satisfiable, or ``("unsatisfiable", 0, 0)``.
    """
    hdr = (range_header or "").strip()
    if not hdr or not hdr.lower().startswith("bytes="):
        return "none", 0, max(0, file_size - 1)
    spec = hdr[6:].strip()
    if not spec or "," in spec or "-" not in spec:
        return "none", 0, max(0, file_size - 1)
    start_s, end_s = spec.split("-", 1)
    start_s = start_s.strip()
    end_s = end_s.strip()
    if file_size <= 0:
        return "unsatisfiable", 0, 0
    try:
        if not start_s:
            if not end_s:
                return "unsatisfiable", 0, 0
            suffix = int(end_s)
            if suffix <= 0:
                return "unsatisfiable", 0, 0
            start = max(0, file_size - suffix)
            end = file_size - 1
        else:
            start = int(start_s)
            if start < 0 or start >= file_size:
                return "unsatisfiable", 0, 0
            if not end_s:
                end = file_size - 1
            else:
                end = int(end_s)
                if end < start:
                    return "unsatisfiable", 0, 0
                end = min(end, file_size - 1)
    except ValueError:
        return "none", 0, max(0, file_size - 1)
    return "ok", start, end


class MonitorHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64
    max_concurrent_requests = 64

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._req_semaphore = threading.BoundedSemaphore(self.max_concurrent_requests)
        super().__init__(*args, **kwargs)

    def process_request(self, request: Any, client_address: Any) -> None:
        self._req_semaphore.acquire()
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._req_semaphore.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._req_semaphore.release()


def _handle_head_health(handler: WorkflowHandler, path: str) -> bool:
    handler.send_response(HTTPStatus.OK)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", "0")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler._send_connection_headers(HTTPStatus.OK)
    handler.end_headers()
    return True


def _handle_get_health(handler: WorkflowHandler, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    handler.send_json({"ok": True, "pid": os.getpid(), "status": "ok"})
    return True


def _dispatch_static_head(handler: WorkflowHandler, path: str) -> bool:
    return static_routes.handle_head(handler, path)


def _dispatch_files_get(handler: WorkflowHandler, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    return files_routes.handle_get(handler, path, qs, project_id)


def _dispatch_projects_get(handler: WorkflowHandler, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    return projects_routes.handle_get(handler, path, qs, project_id)


def _dispatch_automation_get(handler: WorkflowHandler, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    return automation_routes.handle_get(handler, path)


def _dispatch_pm_chat_get(handler: WorkflowHandler, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    return pm_chat_routes.handle_get(handler, path, project_id)


def _dispatch_plan_get(handler: WorkflowHandler, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    return plan_routes.handle_get(handler, path, project_id)


def _dispatch_overseer_get(handler: WorkflowHandler, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    return overseer_routes.handle_get(handler, path, qs, project_id)


def _dispatch_dashboard_get(handler: WorkflowHandler, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    return dashboard_routes.handle_get(handler, path, qs, project_id)


def _dispatch_github_get(handler: WorkflowHandler, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    return github_routes.handle_get(handler, path, qs, project_id)


def _dispatch_persistence_get(handler: WorkflowHandler, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    return persistence_routes.handle_get(handler, path, qs, project_id)


def _dispatch_models_get(handler: WorkflowHandler, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    return models_routes.handle_get(handler, path, qs, project_id)


def _dispatch_telemetry_get(handler: WorkflowHandler, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    return telemetry_routes.handle_get(handler, path, qs, project_id)


def _dispatch_static_get(handler: WorkflowHandler, path: str, qs: dict[str, list[str]], project_id: str | None) -> bool:
    return static_routes.handle_get(handler, path)


def _dispatch_files_upload_post(handler: WorkflowHandler, parsed: Any, path: str) -> bool:
    return files_routes.handle_post_upload(handler, parsed, path)


def _dispatch_automation_post(handler: WorkflowHandler, path: str, body: dict[str, Any]) -> bool:
    return automation_routes.handle_post(handler, path, body)


def _dispatch_files_delete_post(handler: WorkflowHandler, path: str, body: dict[str, Any]) -> bool:
    return files_routes.handle_post_delete(handler, path, body)


def _dispatch_models_post(handler: WorkflowHandler, path: str, body: dict[str, Any]) -> bool:
    return models_routes.handle_post(handler, path, body)


def _dispatch_project_clone_post(handler: WorkflowHandler, path: str, proj: dict[str, Any]) -> bool:
    return projects_routes.handle_post_clone(handler, path, proj)


def _dispatch_pm_chat_post(
    handler: WorkflowHandler,
    path: str,
    body: dict[str, Any],
    proj: dict[str, Any],
    project_dir: Path,
    orch_dir: Path,
) -> bool:
    return pm_chat_routes.handle_post(handler, path, body, proj, project_dir, orch_dir)


def _dispatch_persistence_post(
    handler: WorkflowHandler,
    path: str,
    body: dict[str, Any],
    proj: dict[str, Any],
    project_dir: Path,
    orch_dir: Path,
) -> bool:
    return persistence_routes.handle_post(handler, path, body, proj)


def _dispatch_plan_post(
    handler: WorkflowHandler,
    path: str,
    body: dict[str, Any],
    proj: dict[str, Any],
    project_dir: Path,
    orch_dir: Path,
) -> bool:
    return plan_routes.handle_post(handler, path, body, proj, project_dir, orch_dir)


def _dispatch_overseer_post(
    handler: WorkflowHandler,
    path: str,
    body: dict[str, Any],
    proj: dict[str, Any],
    project_dir: Path,
    orch_dir: Path,
) -> bool:
    return overseer_routes.handle_post(handler, path, body, proj, project_dir, orch_dir)


def _dispatch_pipeline_post(
    handler: WorkflowHandler,
    path: str,
    body: dict[str, Any],
    proj: dict[str, Any],
    project_dir: Path,
    orch_dir: Path,
) -> bool:
    return pipeline_routes.handle_post(handler, path, body, proj, project_dir, orch_dir)


def _dispatch_audit_post(
    handler: WorkflowHandler,
    path: str,
    body: dict[str, Any],
    proj: dict[str, Any],
    project_dir: Path,
    orch_dir: Path,
) -> bool:
    return audit_routes.handle_post(handler, path, body, project_dir, orch_dir)


HEAD_ROUTES: dict[str, Callable[..., bool]] = {
    "/api/health": _handle_head_health,
    "/": _dispatch_static_head,
    "/index.html": _dispatch_static_head,
    "/favicon.ico": _dispatch_static_head,
    **{asset_path: _dispatch_static_head for asset_path in STATIC_ASSET_PATHS},
}

GET_ROUTES: dict[str, Callable[..., bool]] = {
    "/api/health": _handle_get_health,
    "/api/files": _dispatch_files_get,
    "/api/images": _dispatch_files_get,
    "/api/project-file": _dispatch_files_get,
    "/api/pm-chat/pdf": _dispatch_files_get,
    "/api/log": _dispatch_files_get,
    "/api/brief": _dispatch_files_get,
    "/api/projects": _dispatch_projects_get,
    "/api/agents": _dispatch_projects_get,
    "/api/automation": _dispatch_automation_get,
    "/api/pm-chat": _dispatch_pm_chat_get,
    "/api/plan/status": _dispatch_plan_get,
    "/api/overseer": _dispatch_overseer_get,
    "/api/state": _dispatch_dashboard_get,
    "/api/activity": _dispatch_dashboard_get,
    "/api/github/prs": _dispatch_github_get,
    "/api/persistence/state": _dispatch_persistence_get,
    "/api/models": _dispatch_models_get,
    "/api/defaults/models": _dispatch_models_get,
    "/api/usage": _dispatch_telemetry_get,
    "/api/tokens": _dispatch_telemetry_get,
    "/": _dispatch_static_get,
    "/index.html": _dispatch_static_get,
    "/favicon.ico": _dispatch_static_get,
    **{asset_path: _dispatch_static_get for asset_path in STATIC_ASSET_PATHS},
}

POST_ROUTES: dict[str, tuple[str, Callable[..., bool]]] = {
    "/api/files/upload": ("upload", _dispatch_files_upload_post),
    "/api/images/upload": ("upload", _dispatch_files_upload_post),
    "/api/automation": ("global", _dispatch_automation_post),
    "/api/files/delete": ("global", _dispatch_files_delete_post),
    "/api/images/delete": ("global", _dispatch_files_delete_post),
    "/api/defaults/models": ("global", _dispatch_models_post),
    "/api/project/clone": ("project_clone", _dispatch_project_clone_post),
    "/api/pm-chat/send": ("project", _dispatch_pm_chat_post),
    "/api/pm-chat/stop": ("project", _dispatch_pm_chat_post),
    "/api/pm-chat/reset": ("project", _dispatch_pm_chat_post),
    "/api/persistence/pr-watch/poll": ("project", _dispatch_persistence_post),
    "/api/persistence/pr-watch/activate": ("project", _dispatch_persistence_post),
    "/api/persistence/stage/override": ("project", _dispatch_persistence_post),
    "/api/persistence/stage/action": ("project", _dispatch_persistence_post),
    "/api/persistence/remediate": ("project", _dispatch_persistence_post),
    "/api/persistence/settings": ("project", _dispatch_persistence_post),
    "/api/plan/upload": ("project", _dispatch_plan_post),
    "/api/plan/stop": ("project", _dispatch_plan_post),
    "/api/overseer/action": ("project", _dispatch_overseer_post),
    "/api/pipeline/start": ("project", _dispatch_pipeline_post),
    "/api/pipeline/stop": ("project", _dispatch_pipeline_post),
    "/api/pipeline/overrides": ("project", _dispatch_pipeline_post),
    "/api/stage/action": ("project", _dispatch_pipeline_post),
    "/api/audit/run": ("project", _dispatch_audit_post),
    "/api/audit/stop": ("project", _dispatch_audit_post),
}


class WorkflowHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    config: MonitorConfig = MonitorConfig([], [])
    HEAD_ROUTES = HEAD_ROUTES
    GET_ROUTES = GET_ROUTES
    POST_ROUTES = POST_ROUTES
    parse_bool_qs = staticmethod(parse_bool_qs)
    parse_int_qs = staticmethod(parse_int_qs)
    parse_optional_int = staticmethod(parse_optional_int)

    def setup(self) -> None:
        self._ka_requests = 0
        if getattr(self, "request", None) is not None and hasattr(self.request, "settimeout"):
            try:
                self.request.settimeout(_SOCKET_TIMEOUT_SEC)
            except OSError:
                pass
        super().setup()

    def handle_one_request(self) -> None:
        self._ka_requests = getattr(self, "_ka_requests", 0) + 1
        super().handle_one_request()

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _should_keep_alive(self, status: int) -> bool:
        if self.protocol_version != "HTTP/1.1":
            return False
        if getattr(self, "request_version", "HTTP/1.1") != "HTTP/1.1":
            return False
        if int(status) >= 400:
            return False
        hdrs = getattr(self, "headers", None)
        conn_hdr = (hdrs.get("Connection") or "").lower() if hdrs is not None else ""
        if any(tok.strip() == "close" for tok in conn_hdr.split(",")):
            return False
        if getattr(self, "_ka_requests", 0) >= _KEEP_ALIVE_MAX_REQUESTS:
            return False
        return True

    def _send_connection_headers(self, status: int) -> None:
        if self._should_keep_alive(status):
            self.close_connection = False
            self.send_header("Connection", "keep-alive")
            self.send_header("Keep-Alive", f"timeout={_KEEP_ALIVE_TIMEOUT_SEC}, max={_KEEP_ALIVE_MAX_REQUESTS}")
        else:
            self.close_connection = True
            self.send_header("Connection", "close")

    def _accepts_gzip(self) -> bool:
        hdrs = getattr(self, "headers", None)
        if hdrs is None:
            return False
        ae = (hdrs.get("Accept-Encoding") or "").lower()
        if "gzip" not in ae:
            return False
        for part in ae.split(","):
            tok = part.strip()
            if tok == "gzip" or tok.startswith("gzip;"):
                compact = tok.replace(" ", "")
                if ";q=0" in compact and not re.search(r";q=0\.0*[1-9]", compact):
                    return False
                return True
        return False

    def _etag_matches(self, etag: str) -> bool:
        hdrs = getattr(self, "headers", None)
        if hdrs is None:
            return False
        inm = (hdrs.get("If-None-Match") or "").strip()
        if not inm:
            return False
        if inm == "*":
            return True
        target = etag.strip()
        target_bare = target[2:] if target.startswith("W/") else target
        for part in inm.split(","):
            cand = part.strip()
            if not cand:
                continue
            cand_bare = cand[2:] if cand.startswith("W/") else cand
            if cand == target or cand_bare == target_bare:
                return True
        return False

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        req_path = urlparse(getattr(self, "path", "") or "").path
        if req_path.startswith("/api/") and getattr(self, "command", "") != "HEAD":
            try:
                phrase = HTTPStatus(code).phrase
            except ValueError:
                phrase = "Error"
            self.send_json({"error": message or phrase}, status=code)
            return
        self.close_connection = True
        super().send_error(code, message, explain)

    def send_json(
        self,
        data: Any,
        status: int = HTTPStatus.OK,
        *,
        etag: str | None = None,
        enable_etag: bool = False,
    ) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        req_path = urlparse(getattr(self, "path", "") or "").path
        req_cmd = getattr(self, "command", "GET")
        use_etag = bool(etag) or (
            int(status) == int(HTTPStatus.OK)
            and req_cmd in ("GET", "HEAD")
            and (enable_etag or req_path in _AUTO_ETAG_JSON_PATHS)
        )
        etag_val: str | None = None
        if use_etag:
            etag_val = etag or f'W/"{hashlib.blake2b(raw, digest_size=16).hexdigest()}"'
            if self._etag_matches(etag_val):
                try:
                    self.send_response(HTTPStatus.NOT_MODIFIED)
                    self.send_header("ETag", etag_val)
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Vary", "Accept-Encoding")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Content-Length", "0")
                    self._send_connection_headers(HTTPStatus.NOT_MODIFIED)
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    self.close_connection = True
                return

        compressed = False
        body = raw
        if int(status) != int(HTTPStatus.NOT_MODIFIED) and len(raw) > 1024 and self._accepts_gzip():
            body = gzip.compress(raw, compresslevel=6)
            compressed = True

        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            if compressed:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            elif etag_val:
                self.send_header("Vary", "Accept-Encoding")
            if etag_val:
                self.send_header("ETag", etag_val)
                self.send_header("Cache-Control", "no-cache")
            else:
                self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self._send_connection_headers(status)
            self.end_headers()
            if req_cmd != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True

    def send_file(self, path: Path, head_only: bool = False) -> None:
        try:
            st = path.stat()
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return
        if not stat.S_ISREG(st.st_mode):
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return

        ext = path.suffix.lower()
        mime, _ = mimetypes.guess_type(str(path))
        if ext in (".js", ".mjs"):
            mime = "text/javascript"
        elif ext == ".css":
            mime = "text/css"
        elif ext in (".html", ".htm"):
            mime = "text/html"
        is_text_mime = bool((mime or "").startswith("text/") or mime in ("application/javascript", "application/json"))
        content_type = (
            f"{mime}; charset=utf-8"
            if (mime and is_text_mime and "charset=" not in mime)
            else (mime or "application/octet-stream")
        )

        is_index = path.name == "index.html"
        has_vendor_three = (APP_DIR / "vendor" / "three" / "three.module.js").is_file() if is_index else False
        if is_index:
            csrf_tag = hashlib.sha256(CSRF_TOKEN.encode("utf-8")).hexdigest()[:12]
            etag = f'W/"{st.st_mtime_ns}-{st.st_size}-{csrf_tag}-{int(has_vendor_three)}"'
        else:
            etag = f'W/"{st.st_mtime_ns}-{st.st_size}"'

        def _send_index_security_headers(extra_script_tokens: tuple[str, ...] = ()) -> None:
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("Content-Security-Policy", _build_index_csp(has_vendor_three, extra_script_tokens))

        if self._etag_matches(etag):
            try:
                self.send_response(HTTPStatus.NOT_MODIFIED)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Vary", "Accept-Encoding")
                if is_index:
                    hit, cached = _STATIC_FILE_CACHE.get(
                        path, st.st_mtime_ns, st.st_size, extra_key=("index", CSRF_TOKEN)
                    )
                    _send_index_security_headers(cached[2] if hit else ())
                self.send_header("Content-Length", "0")
                self._send_connection_headers(HTTPStatus.NOT_MODIFIED)
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.close_connection = True
            return

        if head_only:
            content_len = st.st_size
            extra_tokens: tuple[str, ...] = ()
            if is_index:
                hit, cached = _STATIC_FILE_CACHE.get(
                    path, st.st_mtime_ns, st.st_size, extra_key=("index", CSRF_TOKEN)
                )
                if hit:
                    content_len = len(cached[0])
                    extra_tokens = cached[2]
            try:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(content_len))
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Vary", "Accept-Encoding")
                if is_index:
                    _send_index_security_headers(extra_tokens)
                self._send_connection_headers(HTTPStatus.OK)
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.close_connection = True
            return

        wants_gzip = self._accepts_gzip()

        if is_index:
            try:
                raw_out, gz_out, extra_tokens = _STATIC_FILE_CACHE.get_or_load(
                    path,
                    lambda: _load_index_html_entry(path, CSRF_TOKEN),
                    mtime_ns=st.st_mtime_ns,
                    size=st.st_size,
                    extra_key=("index", CSRF_TOKEN),
                )
            except OSError:
                self.send_error(HTTPStatus.NOT_FOUND, "Not found")
                return
            use_gz = wants_gzip and gz_out is not None
            body = gz_out if use_gz else raw_out
            assert body is not None
            try:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", content_type)
                if use_gz:
                    self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Content-Type-Options", "nosniff")
                _send_index_security_headers(extra_tokens)
                self.send_header("Content-Length", str(len(body)))
                self._send_connection_headers(HTTPStatus.OK)
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.close_connection = True
            return

        if ext in _COMPRESSIBLE_STATIC_EXTS and 1024 < st.st_size <= _STATIC_GZIP_MAX_BYTES and wants_gzip:
            try:
                _, gz_out = _STATIC_FILE_CACHE.get_or_load(
                    path,
                    lambda: _load_compressible_asset_entry(path),
                    mtime_ns=st.st_mtime_ns,
                    size=st.st_size,
                    extra_key="asset",
                )
            except OSError:
                self.send_error(HTTPStatus.NOT_FOUND, "Not found")
                return
            if gz_out is not None:
                try:
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Vary", "Accept-Encoding")
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Content-Length", str(len(gz_out)))
                    self._send_connection_headers(HTTPStatus.OK)
                    self.end_headers()
                    self.wfile.write(gz_out)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    self.close_connection = True
                return

        try:
            source = path.open("rb")
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return
        with source:
            st_fd = os.fstat(source.fileno())
            file_size = st_fd.st_size
            etag = f'W/"{st_fd.st_mtime_ns}-{file_size}"'
            try:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(file_size))
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Content-Type-Options", "nosniff")
                if ext in _COMPRESSIBLE_STATIC_EXTS:
                    self.send_header("Vary", "Accept-Encoding")
                self._send_connection_headers(HTTPStatus.OK)
                self.end_headers()
                shutil.copyfileobj(source, self.wfile, length=_STREAM_CHUNK_BYTES)
                if source.tell() != file_size:
                    self.close_connection = True
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.close_connection = True

    def send_shared_file(self, raw_rel: str, head_only: bool = False) -> None:
        rel = unquote(raw_rel)
        target = resolve_shared_file_path(rel)
        if target is None:
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return
        try:
            st = target.stat()
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND, "File unreadable")
            return
        if not stat.S_ISREG(st.st_mode):
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return

        ext = target.suffix.lower()
        mime = SHARED_FILE_MIMES.get(ext) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        disposition = (
            "inline"
            if ext in SAFE_INLINE_SHARED_EXTS
            else f"attachment; filename*=UTF-8''{quote(target.name)}"
        )
        etag = f'W/"{st.st_mtime_ns}-{st.st_size}"'

        if self._etag_matches(etag):
            try:
                self.send_response(HTTPStatus.NOT_MODIFIED)
                self.send_header("ETag", etag)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Disposition", disposition)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", SHARED_FILE_CSP)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", "0")
                self._send_connection_headers(HTTPStatus.NOT_MODIFIED)
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.close_connection = True
            return

        hdrs = getattr(self, "headers", None)
        range_hdr = (hdrs.get("Range") or "") if hdrs is not None else ""

        if head_only:
            r_state, start, end = _parse_byte_range(range_hdr, st.st_size)
            if r_state == "unsatisfiable":
                try:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{st.st_size}")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Content-Security-Policy", SHARED_FILE_CSP)
                    self.send_header("Content-Length", "0")
                    self._send_connection_headers(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    self.close_connection = True
                return
            status = HTTPStatus.PARTIAL_CONTENT if r_state == "ok" else HTTPStatus.OK
            content_len = (end - start + 1) if r_state == "ok" else st.st_size
            try:
                self.send_response(status)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(content_len))
                self.send_header("Accept-Ranges", "bytes")
                if r_state == "ok":
                    self.send_header("Content-Range", f"bytes {start}-{end}/{st.st_size}")
                self.send_header("Content-Disposition", disposition)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", SHARED_FILE_CSP)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self._send_connection_headers(status)
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.close_connection = True
            return

        try:
            source = target.open("rb")
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND, "File unreadable")
            return
        with source:
            st_fd = os.fstat(source.fileno())
            file_size = st_fd.st_size
            etag = f'W/"{st_fd.st_mtime_ns}-{file_size}"'
            r_state, start, end = _parse_byte_range(range_hdr, file_size)
            if r_state == "unsatisfiable":
                try:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Content-Security-Policy", SHARED_FILE_CSP)
                    self.send_header("Content-Length", "0")
                    self._send_connection_headers(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    self.close_connection = True
                return

            status = HTTPStatus.PARTIAL_CONTENT if r_state == "ok" else HTTPStatus.OK
            content_len = (end - start + 1) if r_state == "ok" else file_size
            try:
                self.send_response(status)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(content_len))
                self.send_header("Accept-Ranges", "bytes")
                if r_state == "ok":
                    self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                self.send_header("Content-Disposition", disposition)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", SHARED_FILE_CSP)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self._send_connection_headers(status)
                self.end_headers()
                if r_state == "ok":
                    source.seek(start)
                    remaining = content_len
                    while remaining > 0:
                        chunk = source.read(min(_STREAM_CHUNK_BYTES, remaining))
                        if not chunk:
                            self.close_connection = True
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                else:
                    shutil.copyfileobj(source, self.wfile, length=_STREAM_CHUNK_BYTES)
                    if source.tell() != file_size:
                        self.close_connection = True
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.close_connection = True

    def do_HEAD(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        route_fn = HEAD_ROUTES.get(path)
        if route_fn is not None and route_fn(self, path):
            return
        if path.startswith(("/files/", "/images/")) and files_routes.handle_head(self, path):
            return
        if path.startswith("/vendor/") and static_routes.handle_head(self, path):
            return
        self.send_response(HTTPStatus.NOT_FOUND)
        self.send_header("Content-Length", "0")
        self._send_connection_headers(HTTPStatus.NOT_FOUND)
        self.end_headers()

    def _verify_post_security(self) -> tuple[bool, str]:
        hdrs = getattr(self, "headers", None)
        token = ((hdrs.get("X-CSRF-Token") if hdrs is not None else "") or "").strip()
        if not token or not secrets.compare_digest(token, CSRF_TOKEN):
            return False, "Missing or invalid X-CSRF-Token"

        sec_fetch_site = ((hdrs.get("Sec-Fetch-Site") if hdrs is not None else "") or "").strip().lower()
        if sec_fetch_site == "cross-site":
            return False, "Forbidden cross-site request"

        origin = ((hdrs.get("Origin") if hdrs is not None else "") or "").strip()
        if origin:
            parsed_o = urlparse(origin)
            o_scheme = (parsed_o.scheme or "").lower()
            o_host = (parsed_o.hostname or "").lower()
            try:
                o_port = parsed_o.port
            except ValueError:
                return False, f"Forbidden Origin: {origin}"
            if o_scheme not in ("http", "https") or not o_host:
                return False, f"Forbidden Origin: {origin}"
            eff_o_port = o_port if o_port is not None else (443 if o_scheme == "https" else 80)

            allowed_host_ports: set[tuple[str, int]] = set()

            def _add_allowed(host: str, port: int | None, *, include_loopback_aliases: bool = False) -> None:
                h = host.lower().strip("[]")
                if not h:
                    return
                hosts = _LOOPBACK_HOSTS if (include_loopback_aliases and h in _LOOPBACK_HOSTS) else {h}
                ports = (port,) if port is not None else (80, 443)
                for hh in hosts:
                    for pp in ports:
                        allowed_host_ports.add((hh, pp))

            srv_obj = getattr(self, "server", None)
            srv_addr = getattr(srv_obj, "server_address", None)
            if isinstance(srv_addr, tuple) and len(srv_addr) >= 2 and isinstance(srv_addr[1], int) and srv_addr[1] > 0:
                _add_allowed("127.0.0.1", srv_addr[1], include_loopback_aliases=True)

            raw_host = ((hdrs.get("Host") if hdrs is not None else "") or "").strip()
            if raw_host:
                first_h = raw_host.split(",")[0].strip()
                hp = urlparse(f"http://{first_h}")
                try:
                    h_port = hp.port
                except ValueError:
                    h_port = None
                if hp.hostname:
                    _add_allowed(hp.hostname, h_port, include_loopback_aliases=True)
            elif not allowed_host_ports:
                _add_allowed("127.0.0.1", None, include_loopback_aliases=True)

            client_addr = getattr(self, "client_address", None)
            client_ip = str(client_addr[0]).strip().lower() if isinstance(client_addr, tuple) and client_addr else ""
            trust_proxy = client_ip in _LOOPBACK_CLIENT_IPS or os.environ.get("WORKFLOW_TRUST_PROXY") == "1"
            if trust_proxy and hdrs is not None:
                raw_fh = (hdrs.get("X-Forwarded-Host") or "").strip()
                if raw_fh:
                    first_fh = raw_fh.split(",")[0].strip()
                    fhp = urlparse(f"http://{first_fh}")
                    try:
                        fh_port = fhp.port
                    except ValueError:
                        fh_port = None
                    if fhp.hostname:
                        _add_allowed(fhp.hostname, fh_port)
                        if fh_port is None:
                            raw_fp = (hdrs.get("X-Forwarded-Port") or "").split(",")[0].strip()
                            if raw_fp.isdigit():
                                _add_allowed(fhp.hostname, int(raw_fp))

            extra_env = os.environ.get("WORKFLOW_ALLOW_ORIGINS", "")
            for tok in extra_env.split(","):
                tok = tok.strip()
                if not tok:
                    continue
                if "://" in tok:
                    ep = urlparse(tok)
                    try:
                        ep_port = ep.port
                    except ValueError:
                        continue
                    if ep.hostname:
                        if ep_port is not None:
                            _add_allowed(ep.hostname, ep_port)
                        else:
                            _add_allowed(ep.hostname, 443 if (ep.scheme or "").lower() == "https" else 80)
                else:
                    ep = urlparse(f"http://{tok}")
                    try:
                        ep_port = ep.port
                    except ValueError:
                        continue
                    if ep.hostname:
                        _add_allowed(ep.hostname, ep_port)

            if (o_host, eff_o_port) not in allowed_host_ports:
                return False, f"Forbidden Origin: {origin}"
        return True, ""

    def _read_json_body_checked(self, max_bytes: int = 262144) -> tuple[int, dict[str, Any] | None, str]:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            return int(HTTPStatus.BAD_REQUEST), None, "Invalid Content-Length"
        if length <= 0:
            return int(HTTPStatus.BAD_REQUEST), None, "Invalid JSON body"
        if length > max_bytes:
            return (
                int(HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
                None,
                f"Payload too large (limit {max_bytes} bytes)",
            )
        raw = self.rfile.read(length)
        if len(raw) != length:
            self.close_connection = True
            return int(HTTPStatus.BAD_REQUEST), None, "Incomplete request body"
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return int(HTTPStatus.BAD_REQUEST), None, "Invalid JSON body"
        if not isinstance(data, dict):
            return int(HTTPStatus.BAD_REQUEST), None, "Invalid JSON body"
        return int(HTTPStatus.OK), data, ""

    def _read_json_body(self, max_bytes: int = 262144) -> dict[str, Any] | None:
        status_code, data, _ = self._read_json_body_checked(max_bytes=max_bytes)
        return data if status_code == int(HTTPStatus.OK) else None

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
        if not rel or "\x00" in rel:
            return None
        proj, _, err_status, _ = self._resolve_strict_project(project_id)
        if proj is None or err_status != HTTPStatus.OK:
            return None
        if not proj.get("local_cloned", True) or not str(proj.get("orch_dir") or "").strip():
            return None
        orch_dir = Path(proj["orch_dir"]).resolve()
        target = (orch_dir / rel).resolve()
        if target == orch_dir or not is_path_within(target, orch_dir) or not target.is_file():
            return None
        return target

    def do_GET(self) -> None:
        try:
            self._handle_get()
        except Exception:
            print(f"[http] GET {self.path} error:", file=sys.stderr, flush=True)
            traceback.print_exc(file=sys.stderr)
            self.send_json({"error": "Internal server error"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    def _handle_get(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        project_id = qs.get("project", [None])[0]

        route_fn = GET_ROUTES.get(path)
        if route_fn is not None and route_fn(self, path, qs, project_id):
            return

        if path.startswith(("/files/", "/images/")) and files_routes.handle_get(self, path, qs, project_id):
            return

        if path.startswith("/vendor/") and static_routes.handle_get(self, path):
            return

        if path.startswith("/api/"):
            self.send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
        else:
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:
        try:
            self._handle_post()
        except Exception:
            print(f"[http] POST {self.path} error:", file=sys.stderr, flush=True)
            traceback.print_exc(file=sys.stderr)
            self.send_json({"error": "Internal server error"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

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

        route_entry = POST_ROUTES.get(path)
        if route_entry is None:
            if path.startswith("/api/"):
                self.send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            else:
                self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return

        scope, route_fn = route_entry
        if scope == "upload":
            route_fn(self, parsed, path)
            return

        max_body = (
            2097152
            if path in ("/api/plan/upload", "/api/persistence/stage/action")
            else 262144
        )
        body_status, body, body_err = self._read_json_body_checked(max_bytes=max_body)
        if body is None:
            self.send_json({"error": body_err}, status=body_status)
            return

        if scope == "global":
            route_fn(self, path, body)
            return

        project_id = body.get("project")
        proj, _, err_status, err_msg = self._resolve_strict_project(str(project_id) if project_id else None)
        if proj is None:
            self.send_json({"error": err_msg}, status=err_status)
            return

        if scope == "project_clone":
            route_fn(self, path, proj)
            return

        if not proj.get("local_cloned", True) or not proj.get("path"):
            self.send_json(
                {"error": f"Project {proj.get('display_name') or proj['name']} is not cloned locally yet. Click 'Clone Locally' first."},
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        project_dir = Path(proj["path"])
        orch_dir = Path(proj["orch_dir"])
        if route_fn(self, path, body, proj, project_dir, orch_dir):
            return

        if path.startswith("/api/"):
            self.send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
        else:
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
    try:
        first_local = next((Path(p["path"]) for p in projects if p.get("local_cloned") and p.get("path")), None)
        prewarm_models_async(first_local)
    except Exception:
        pass

    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print(
            f"[security] WARNING: Monitor bound to non-loopback address {args.host}:{args.port}. "
            "Prefer 127.0.0.1 + Tailscale Serve with ACLs.",
            file=sys.stderr,
            flush=True,
        )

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
