"""Business logic for interactive Product Manager (PM) chat sessions."""

from __future__ import annotations

import datetime
import os
import secrets
import shutil
import subprocess
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any

from server import state
from server.services.files_service import extract_pm_message_media
from server.services.github_service import invalidate_pr_cache_for_project
from server.services.models_service import load_user_default_models
from server.state import (
    APP_DIR,
    FALLBACK_ROLE_DEFAULTS,
    PM_CHAT_SESSION_MAX_BYTES,
    PM_CHAT_SESSION_MAX_TURNS,
    PM_CHAT_TURN_TIMEOUT_SEC,
    VALID_THINKING_LEVELS,
    _PM_CHAT_ACTIVE,
    _PM_CHAT_LOCK,
    _clean_pi_child_env,
    _invalidate_project_cache,
    agent_registry,
    atomic_write_json,
    get_striped_lock,
    pid_alive,
    safe_getpgid,
    safe_read_json,
    safe_read_tail,
    srv_attr,
    terminate_process_tree,
    valid_cli_value,
)

_PM_HISTORY_LOCKS_META = threading.Lock()
_PM_HISTORY_LOCKS: dict[str, threading.Lock] = {}


def _pm_history_lock(project_id: str) -> threading.Lock:
    return get_striped_lock(_PM_HISTORY_LOCKS, _PM_HISTORY_LOCKS_META, project_id)


def _pm_chat_dir(orch_dir: Path) -> Path:
    return orch_dir / "pm-chat"


def _find_pm_profile_json(project_dir: Path | None) -> Path | None:
    for fname in ("planner.json", "product-manager.json"):
        if project_dir and project_dir.is_dir():
            proj_p = project_dir / ".pi" / "profiles" / fname
            if proj_p.is_file():
                return proj_p
        global_p = Path(os.environ.get("PI_PROFILE_SWITCH_DIR") or (Path.home() / ".pi-profile-switch")) / "profiles" / fname
        if global_p.is_file():
            return global_p
    return None


def _pm_chat_defaults(project_dir: Path | None) -> dict[str, str]:
    defaults = dict(FALLBACK_ROLE_DEFAULTS.get("product-manager") or {"provider": "antigravity", "model": "gemini-4-neon", "thinking": "high"})
    pf = _find_pm_profile_json(project_dir)
    if pf:
        data = safe_read_json(pf)
        if isinstance(data, dict):
            if data.get("defaultProvider"):
                defaults["provider"] = str(data["defaultProvider"])
            if data.get("defaultModel"):
                defaults["model"] = str(data["defaultModel"])
            if data.get("defaultThinkingLevel"):
                defaults["thinking"] = str(data["defaultThinkingLevel"])
    saved_pm = load_user_default_models().get("product-manager")
    if isinstance(saved_pm, dict):
        defaults.update(saved_pm)
    return defaults


def _load_pm_profile_instructions(project_dir: Path) -> str:
    rendered = agent_registry.render_role_profile(
        "product-manager",
        project_dir,
        agents_dir=srv_attr("_ACTIVE_AGENTS_DIR", state._ACTIVE_AGENTS_DIR),
        scan_roots=srv_attr("_ACTIVE_SCAN_ROOTS", state._ACTIVE_SCAN_ROOTS) or None,
    ).get("rendered") or ""
    if rendered.strip():
        return rendered.strip()
    pf = _find_pm_profile_json(project_dir)
    if pf:
        data = safe_read_json(pf)
        if isinstance(data, dict) and data.get("instructions"):
            return str(data["instructions"]).strip()
    md = project_dir / "agents" / "product-manager.md"
    if md.is_file():
        return "You are operating as the Product Manager. Read `agents/product-manager.md` in full and follow it strictly."
    return ""


def _read_pm_history(orch_dir: Path) -> dict[str, Any]:
    hist_p = _pm_chat_dir(orch_dir) / "history.json"
    data = safe_read_json(hist_p)
    if isinstance(data, dict) and isinstance(data.get("messages"), list):
        return data
    return {"session_file": "", "messages": []}


def _write_pm_history(orch_dir: Path, data: dict[str, Any]) -> None:
    cdir = _pm_chat_dir(orch_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    hist_p = cdir / "history.json"
    atomic_write_json(hist_p, data, indent=2)


def get_pm_chat_state(project_id: str, project_dir: Path | None, orch_dir: Path | None) -> dict[str, Any]:
    if project_dir is None or orch_dir is None or not project_dir.is_dir():
        return {
            "available": False,
            "reason": "Clone this repository locally to chat with its Product Manager.",
            "busy": False,
            "defaults": _pm_chat_defaults(None),
            "messages": [],
            "live_output": "",
            "elapsed_sec": 0,
            "error": "",
        }

    pf = _find_pm_profile_json(project_dir)
    defaults = _pm_chat_defaults(project_dir)
    hist = _read_pm_history(orch_dir)

    with _PM_CHAT_LOCK:
        active = _PM_CHAT_ACTIVE.get(project_id)
        busy = bool(active and active.get("busy"))
        live_log_path = Path(active["log_file"]) if (active and active.get("log_file")) else None
        started_ts = float(active.get("started_ts") or 0.0) if active else 0.0
        last_err = str(active.get("error") or "") if active else ""
        active_model = active.get("model_cfg") if active else None

    live_output = ""
    if busy and live_log_path and live_log_path.is_file():
        live_output = safe_read_tail(live_log_path, max_lines=200, max_bytes=65536)

    return {
        "available": True,
        "has_pm_profile": bool(pf is not None),
        "cwd": str(project_dir),
        "busy": busy,
        "defaults": active_model or defaults,
        "session_file": hist.get("session_file") or "",
        "messages": hist.get("messages") or [],
        "live_output": live_output,
        "elapsed_sec": int(max(0.0, time.time() - started_ts)) if (busy and started_ts > 0) else 0,
        "error": last_err,
    }


def send_pm_chat_message(
    project_id: str,
    project_dir: Path,
    orch_dir: Path,
    user_message: str,
    provider: str = "",
    model: str = "",
    thinking: str = "",
) -> tuple[int, dict[str, Any]]:
    msg = user_message.strip()
    if not msg:
        return HTTPStatus.BAD_REQUEST, {"error": "Message is required."}

    req_provider = str(provider or "").strip()
    req_model = str(model or "").strip()
    req_thinking = str(thinking or "").strip().lower()
    if req_provider and not valid_cli_value(req_provider):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid provider '{req_provider}'."}
    if req_model and not valid_cli_value(req_model):
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid model '{req_model}'."}
    if req_thinking and req_thinking not in VALID_THINKING_LEVELS:
        return HTTPStatus.BAD_REQUEST, {"error": f"Invalid thinking level '{req_thinking}'."}

    defaults = _pm_chat_defaults(project_dir)
    cdir = _pm_chat_dir(orch_dir)
    turn_log = cdir / "current-turn.log"
    turn_token = secrets.token_hex(8)

    with _PM_CHAT_LOCK:
        cur = _PM_CHAT_ACTIVE.get(project_id)
        if cur and cur.get("busy"):
            return HTTPStatus.CONFLICT, {"error": "Product Manager is already responding to a message."}
        active_cfg = cur.get("model_cfg") if isinstance(cur, dict) and isinstance(cur.get("model_cfg"), dict) else None

        eff_provider = req_provider or (str(active_cfg.get("provider") or "").strip() if active_cfg else "") or defaults["provider"]
        eff_model = req_model or (str(active_cfg.get("model") or "").strip() if active_cfg else "") or defaults["model"]
        eff_thinking = req_thinking or (str(active_cfg.get("thinking") or "").strip().lower() if active_cfg else "") or defaults["thinking"]

        if not valid_cli_value(eff_provider):
            return HTTPStatus.BAD_REQUEST, {"error": f"Invalid provider '{eff_provider}'."}
        if not valid_cli_value(eff_model):
            return HTTPStatus.BAD_REQUEST, {"error": f"Invalid model '{eff_model}'."}
        if eff_thinking not in VALID_THINKING_LEVELS:
            return HTTPStatus.BAD_REQUEST, {"error": f"Invalid thinking level '{eff_thinking}'."}

        active_rec: dict[str, Any] = {
            "busy": True,
            "cancel_requested": False,
            "turn_token": turn_token,
            "pid": None,
            "pgid": None,
            "log_file": str(turn_log),
            "started_ts": time.time(),
            "error": "",
            "model_cfg": {"provider": eff_provider, "model": eff_model, "thinking": eff_thinking},
        }
        _PM_CHAT_ACTIVE[project_id] = active_rec

    # Perform history read/rotation/write under per-project striped lock outside global _PM_CHAT_LOCK
    rotated_recap = ""
    try:
        with _pm_history_lock(project_id):
            cdir.mkdir(parents=True, exist_ok=True)
            hist = _read_pm_history(orch_dir)
            session_file_str = str(hist.get("session_file") or "").strip()
            session_path = Path(session_file_str) if session_file_str else None
            sess_turns = int(hist.get("session_turn_count") or 0)
            needs_rotation = False
            if session_path and session_path.is_file():
                try:
                    sess_size = session_path.stat().st_size
                except OSError:
                    sess_size = 0
                if sess_size >= PM_CHAT_SESSION_MAX_BYTES or sess_turns >= srv_attr("PM_CHAT_SESSION_MAX_TURNS", PM_CHAT_SESSION_MAX_TURNS):
                    needs_rotation = True
            is_first_turn = not session_path or not session_path.is_file() or needs_rotation
            if is_first_turn:
                ts_id = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
                session_file = cdir / f"session-{ts_id}.jsonl"
                if session_path and session_file == session_path:
                    session_file = cdir / f"session-{ts_id}-{secrets.token_hex(2)}.jsonl"
                hist["session_file"] = str(session_file)
                hist["session_turn_count"] = 0
                if needs_rotation and hist.get("messages"):
                    recent_lines = []
                    for m in hist["messages"][-4:]:
                        r = str(m.get("role") or "")
                        t = str(m.get("text") or "").strip().replace("\n", " ")[:240]
                        if t:
                            recent_lines.append(f"- {r}: {t}")
                    if recent_lines:
                        rotated_recap = "Prior conversation recap (session rotated for token efficiency):\n" + "\n".join(recent_lines) + "\n\nCurrent owner message:\n"
            else:
                session_file = session_path

            now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            hist["messages"].append({
                "id": f"u-{int(time.time() * 1000)}",
                "role": "user",
                "text": msg,
                "utc": now_utc,
            })
            _write_pm_history(orch_dir, hist)
            turn_log.write_text("", encoding="utf-8")
    except Exception as exc:
        with _PM_CHAT_LOCK:
            if _PM_CHAT_ACTIVE.get(project_id) is active_rec:
                active_rec["busy"] = False
                active_rec["error"] = str(exc)
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to prepare PM chat turn: {exc}"}

    # Always pass identical --append-system-prompt + --no-skills across turns so Pi never mutates
    # sections.addendum or sections.skills (launch-XXXXXX paths) and breaks KV prefix caching.
    instr = _load_pm_profile_instructions(project_dir)
    parts: list[str] = []
    if instr:
        parts.append(f"## Role Profile Instructions (planner)\n\n{instr}")
    parts.append("Note: You are chatting interactively with the project owner inside Agent Workflow Monitor.")
    local_ll = project_dir / "tools" / "art" / "run_look_lock.py"
    monitor_ll = APP_DIR / "tools" / "art" / "run_look_lock.py"
    ll_script = local_ll if local_ll.is_file() else monitor_ll
    ll_cmd = (
        "python3 tools/art/run_look_lock.py --version vX.Y.Z --spec docs/specs/vX.Y.Z.md"
        if ll_script == local_ll
        else f"python3 {ll_script} --repo-root {project_dir} --version vX.Y.Z --spec docs/specs/vX.Y.Z.md"
    )
    parts.append(
        "## Product Manager Look-Lock & Spec PR Workflow\n"
        "- When visual/art look-lock options are needed during consultation, spawn the headless Designer Look-Lock workflow directly via bash:\n"
        f"  `{ll_cmd}`\n"
        "- This spawns `pi-profile designer` to generate A/B/C mockups under `docs/references/vX.Y.Z/`, writes `Saved/Logs/look-lock/vX.Y.Z/manifest.json`, and builds `vX.Y.Z-look-lock.pdf`.\n"
        "- In your reply, ALWAYS include the exact relative mockup paths (`docs/references/vX.Y.Z/ART-XXX-*.png`) alongside the A/B/C option summaries so Product Manager Chat renders every look-lock image inline in this same chat.\n"
        "- Once the owner picks their look-lock options and explicitly approves the product spec, lock the chosen directions in `docs/specs/vX.Y.Z.md`, branch `vX.Y.Z-spec`, commit & push `docs/specs/vX.Y.Z.md`, `docs/decisions.md`, and locked `docs/references/vX.Y.Z/` mockups, and open the GitHub PR `vX.Y.Z: Specify <summary>`."
    )
    append_sys_prompt = "\n\n".join(parts)

    pf = _find_pm_profile_json(project_dir)
    use_pi_profile = bool(shutil.which("pi-profile") and pf is not None)
    if use_pi_profile:
        cmd = [
            "pi-profile",
            "planner",
            "--",
            "-p",
            "--session",
            str(session_file),
            "--provider",
            eff_provider,
            "--model",
            eff_model,
            "--thinking",
            eff_thinking,
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
            "--approve",
        ]
    else:
        pi_bin = shutil.which("pi") or "pi"
        cmd = [
            pi_bin,
            "-p",
            "--session",
            str(session_file),
            "--provider",
            eff_provider,
            "--model",
            eff_model,
            "--thinking",
            eff_thinking,
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
            "--approve",
        ]
    if append_sys_prompt:
        cmd.extend(["--append-system-prompt", append_sys_prompt])
    cmd.extend(["--", (rotated_recap + msg) if rotated_recap else msg])

    def _is_turn_cancelled() -> bool:
        cur_now = _PM_CHAT_ACTIVE.get(project_id)
        return bool(
            active_rec.get("cancel_requested")
            or cur_now is not active_rec
            or (cur_now and cur_now.get("turn_token") != turn_token)
        )

    def _worker() -> None:
        env = _clean_pi_child_env()
        if eff_provider == "antigravity":
            env["ANTIGRAVITY_ACP_DANGEROUSLY_SKIP_PERMISSIONS"] = "1"
            env["ANTIGRAVITY_ACP_AUTO_APPROVE"] = "1"
            env["ANTIGRAVITY_ACP_MODE"] = "auto"

        rc = -1
        err_note = ""
        try:
            with _PM_CHAT_LOCK:
                if _is_turn_cancelled():
                    active_rec["busy"] = False
                    return
            with turn_log.open("w", encoding="utf-8", buffering=1) as fh:
                with _PM_CHAT_LOCK:
                    if _is_turn_cancelled():
                        active_rec["busy"] = False
                        return
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(project_dir),
                    stdin=subprocess.DEVNULL,
                    stdout=fh,
                    stderr=subprocess.STDOUT,
                    env=env,
                    start_new_session=True,
                )
                pgid = safe_getpgid(proc.pid)
                with _PM_CHAT_LOCK:
                    active_rec["pid"] = proc.pid
                    active_rec["pgid"] = pgid
                    cancelled_at_launch = _is_turn_cancelled()

                if cancelled_at_launch:
                    terminate_process_tree(proc.pid, pgid)
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        pass
                    with _PM_CHAT_LOCK:
                        active_rec["busy"] = False
                        active_rec["pid"] = None
                        active_rec["pgid"] = None
                    return

                try:
                    rc = proc.wait(timeout=PM_CHAT_TURN_TIMEOUT_SEC)
                except TypeError:
                    rc = proc.wait()
                except subprocess.TimeoutExpired:
                    terminate_process_tree(proc.pid, active_rec.get("pgid"))
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        pass
                    rc = -15
                    err_note = f"Product Manager turn timed out after {int(PM_CHAT_TURN_TIMEOUT_SEC)}s."
        except Exception as exc:
            err_note = str(exc)

        with _PM_CHAT_LOCK:
            stale = _is_turn_cancelled()
            if stale:
                active_rec["busy"] = False
                active_rec["pid"] = None
                active_rec["pgid"] = None
                return

        reply_text = ""
        if turn_log.is_file():
            reply_text = turn_log.read_text(encoding="utf-8", errors="replace").strip()
        if not reply_text and err_note:
            reply_text = f"Error invoking Product Manager: {err_note}"
        elif not reply_text:
            reply_text = f"(Product Manager exited with code {rc} without text output.)"

        turn_started_ts = float(active_rec.get("started_ts") or 0.0)
        media = extract_pm_message_media(project_dir, reply_text, turn_started_ts=turn_started_ts)
        done_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        # Write history outside global _PM_CHAT_LOCK under striped per-project lock
        with _pm_history_lock(project_id):
            with _PM_CHAT_LOCK:
                if _is_turn_cancelled():
                    active_rec["busy"] = False
                    active_rec["pid"] = None
                    active_rec["pgid"] = None
                    return
            hist_now = _read_pm_history(orch_dir)
            hist_now["session_turn_count"] = int(hist_now.get("session_turn_count") or 0) + 1
            hist_now["messages"].append({
                "id": f"a-{int(time.time() * 1000)}",
                "role": "assistant",
                "text": reply_text,
                "utc": done_utc,
                "model": f"{eff_provider}/{eff_model} ({eff_thinking})",
                "exit_code": rc,
                "images": media["images"],
                "look_lock": media["look_lock"],
                "pdf_versions": media["pdf_versions"],
            })
            _write_pm_history(orch_dir, hist_now)

        with _PM_CHAT_LOCK:
            active_rec["busy"] = False
            active_rec["pid"] = None
            active_rec["pgid"] = None
            active_rec["error"] = err_note if rc != 0 else ""

        invalidate_pr_cache_for_project(project_dir)
        _invalidate_project_cache(project_id=project_id, orch_dir=orch_dir, project_dir=project_dir)

    threading.Thread(target=_worker, daemon=True).start()
    return HTTPStatus.OK, get_pm_chat_state(project_id, project_dir, orch_dir)


def stop_pm_chat_turn(project_id: str) -> tuple[int, dict[str, Any]]:
    with _PM_CHAT_LOCK:
        active = _PM_CHAT_ACTIVE.get(project_id)
        if not active or not active.get("busy"):
            return HTTPStatus.OK, {"stopped": False, "reason": "Not running"}
        active["cancel_requested"] = True
        active["busy"] = False
        pgid = active.get("pgid")
        pid = active.get("pid")

    pid_alive_fn = srv_attr("pid_alive", pid_alive)
    if isinstance(pid, int) and pid > 0 and pid_alive_fn(pid):
        terminate_process_tree(pid, pgid if isinstance(pgid, int) else None)
    elif isinstance(pgid, int) and pgid > 0 and os.name == "posix" and pid_alive_fn(pgid):
        terminate_process_tree(pgid, pgid)

    with _PM_CHAT_LOCK:
        cur = _PM_CHAT_ACTIVE.get(project_id)
        if cur is active:
            cur["busy"] = False
            cur["pid"] = None
            cur["pgid"] = None
    return HTTPStatus.OK, {"stopped": True}


def reset_pm_chat(project_id: str, project_dir: Path, orch_dir: Path) -> tuple[int, dict[str, Any]]:
    stop_pm_chat_turn(project_id)
    with _PM_CHAT_LOCK:
        prev = _PM_CHAT_ACTIVE.pop(project_id, None)
        if prev is not None:
            prev["cancel_requested"] = True
            prev["busy"] = False
    with _pm_history_lock(project_id):
        _write_pm_history(orch_dir, {"session_file": "", "messages": []})
    return HTTPStatus.OK, get_pm_chat_state(project_id, project_dir, orch_dir)


