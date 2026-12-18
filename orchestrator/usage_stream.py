"""Streaming native CLI (`agy` / `codex`) JSONL runner with live token telemetry and silent-error detection.

Consumes LF-delimited JSONL from `agy --output-format stream-json`, `codex exec --json`,
or legacy JSONL streams, writes compact progress + authoritative assistant text to the
dispatch log (preserving `audit.py` and monitor compatibility), atomically updates
`<orch>/<ver>/usage/<run_id>.usage.json`, and converts silent `rc=0` executor/media/
truncation failures into structured non-zero exits.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from platform_proc import atomic_write_json as _atomic_write_json  # noqa: E402

USAGE_FLUSH_DEBOUNCE_SEC = 2.5

EXECUTOR_ERROR_RE = re.compile(
    r"agent executor error|Output retries exhausted|Antigravity ACP request aborted",
    re.I,
)
MEDIA_BUDGET_RE = re.compile(
    r"mediaresolve:.*inline media budget exceeded|request media exceeds limit",
    re.I,
)
TRUNCATION_RE = re.compile(
    r"Response was truncated:.*output token limit"
    r"|reached its output token limit"
    r"|stopReason[=:\s\"']+length\b"
    r"|finish_reason[=:\s\"']+length\b"
    r"|\bMAX_TOKENS\b|\bmax_output_tokens\b",
    re.I,
)


_REAL_POPEN = subprocess.Popen


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_assistant_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "text":
                txt = str(blk.get("text") or "")
                if txt:
                    parts.append(txt)
        return "\n".join(parts)
    return ""


def _resolve_windows_shebang_cmd(cmd: list[str], env: dict[str, str]) -> list[str]:
    """On Windows, resolve PATH executables (including `#!` scripts and .cmd/.bat shims) using child env PATH."""
    if os.name != "nt" or not cmd or not cmd[0]:
        return cmd
    prog = cmd[0]
    path_env = env.get("PATH") or env.get("Path") or os.environ.get("PATH") or ""
    if os.sep in prog or "/" in prog:
        search_dirs: list[Path | None] = [None]
    else:
        search_dirs = [Path(d) for d in path_env.split(os.pathsep) if d]

    for base in search_dirs:
        cand = Path(prog) if base is None else (base / prog)
        if cand.is_file():
            suf = cand.suffix.lower()
            if suf in (".exe", ".com"):
                return [str(cand), *cmd[1:]]
            if suf in (".cmd", ".bat"):
                return ["cmd.exe", "/c", str(cand), *cmd[1:]]
            try:
                with cand.open("rb") as fh:
                    first_line = fh.readline(512).decode("utf-8", errors="replace").strip()
            except OSError:
                first_line = ""
            if first_line.startswith("#!"):
                interp = first_line[2:].strip()
                if interp and Path(interp).is_file():
                    return [interp, str(cand), *cmd[1:]]
        if base is not None and not Path(prog).suffix:
            for ext in (".exe", ".com", ".cmd", ".bat"):
                ext_cand = base / f"{prog}{ext}"
                if ext_cand.is_file():
                    if ext in (".cmd", ".bat"):
                        return ["cmd.exe", "/c", str(ext_cand), *cmd[1:]]
                    return [str(ext_cand), *cmd[1:]]
    return cmd


def _summarize_tool_args(tool_name: str, args: Any) -> str:
    if not isinstance(args, dict):
        return ""
    for key in ("command", "path", "pattern", "query"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            one_line = " ".join(val.strip().split())
            return f"{key}={one_line[:110]}"
    return ""


def run_streaming_agent(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    log_path: Path,
    usage_path: Path | None,
    ticket_id: str,
    run_id: str,
    provider: str,
    model: str,
    thinking: str,
    prompt_stdin_text: str | None = None,
    on_spawn: Callable[[Any], None] | None = None,
    popen_fn: Any = subprocess.Popen,
) -> dict[str, Any]:
    """Run an agent subprocess, parsing Pi JSONL if present and falling back cleanly to raw text."""
    usage_rec: dict[str, Any] = {
        "ticket_id": ticket_id,
        "run_id": run_id,
        "provider": provider,
        "model": model,
        "thinking": thinking,
        "input": 0,
        "output": 0,
        "cache_read": 0,
        "cache_write": 0,
        "reasoning": 0,
        "total_tokens": 0,
        "cost_usd": 0.0,
        "max_context_tokens": 0,
        "calls": 0,
        "turns": 0,
        "tool_calls": 0,
        "stop_reason": "",
        "error_message": "",
        "exit_code": None,
        "exit_reason": "",
        "wasted": False,
        "started_utc": _utc_now(),
        "updated_utc": _utc_now(),
    }

    saw_json_events = False
    last_assistant_text = ""
    detected_error_reason = ""
    detected_truncated = False
    last_flush_mono = 0.0
    prev_call_ctx_tokens = 0
    prev_cumulative_total = 0

    def _flush_usage(*, force: bool = False) -> None:
        nonlocal last_flush_mono
        if usage_path is None:
            return
        now_mono = time.monotonic()
        if not force and last_flush_mono > 0.0 and (now_mono - last_flush_mono) < USAGE_FLUSH_DEBOUNCE_SEC:
            return
        usage_rec["updated_utc"] = _utc_now()
        try:
            _atomic_write_json(usage_path, usage_rec)
            last_flush_mono = now_mono
        except OSError:
            pass

    if usage_path is not None:
        _flush_usage(force=True)

    use_pipe = popen_fn is _REAL_POPEN
    child_env = dict(env)
    child_env.setdefault("PYTHONUTF8", "1")
    child_env.setdefault("PYTHONIOENCODING", "utf-8")
    spawn_cmd = _resolve_windows_shebang_cmd(cmd, child_env) if use_pipe else cmd
    stdin_fh = None
    try:
        if prompt_stdin_text is not None and use_pipe:
            import tempfile

            stdin_payload = prompt_stdin_text
            if "--input-format" in cmd and "stream-json" in cmd:
                stdin_payload = json.dumps(
                    {"event": "user", "message": {"content": prompt_stdin_text}},
                    ensure_ascii=False,
                ) + "\n"
            stdin_fh = tempfile.TemporaryFile(mode="w+b")
            stdin_fh.write(stdin_payload.encode("utf-8"))
            stdin_fh.seek(0)
        with log_path.open("a", encoding="utf-8", buffering=1) as log_fh:
            proc = popen_fn(
                spawn_cmd,
                cwd=str(cwd),
                stdin=stdin_fh if stdin_fh is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE if use_pipe else log_fh,
                stderr=subprocess.STDOUT,
                env=child_env,
                start_new_session=True,
            )
            if on_spawn is not None:
                on_spawn(proc)

            if use_pipe and getattr(proc, "stdout", None) is not None:
                with proc.stdout as pipe_out:
                    while True:
                        raw_line = pipe_out.readline()
                        if not raw_line:
                            break
                        line_str = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                        if not line_str:
                            continue

                        parsed: dict[str, Any] | None = None
                        if line_str.startswith("{") and line_str.endswith("}"):
                            try:
                                obj = json.loads(line_str)
                                if isinstance(obj, dict) and (
                                    isinstance(obj.get("type"), str) or isinstance(obj.get("event"), str)
                                ):
                                    parsed = obj
                            except json.JSONDecodeError:
                                parsed = None

                        if parsed is None:
                            log_fh.write(line_str + "\n")
                            if MEDIA_BUDGET_RE.search(line_str):
                                detected_error_reason = "media_budget_exceeded"
                            elif EXECUTOR_ERROR_RE.search(line_str) and not detected_error_reason:
                                detected_error_reason = "executor_error"
                            if TRUNCATION_RE.search(line_str):
                                detected_truncated = True
                            continue

                        saw_json_events = True
                        ev_type = parsed.get("type") if isinstance(parsed.get("type"), str) else str(parsed.get("event") or "")

                        if ev_type == "turn_start":
                            usage_rec["turns"] += 1
                            _flush_usage(force=False)
                        elif ev_type == "tool_execution_start":
                            usage_rec["tool_calls"] += 1
                            tname = str(parsed.get("toolName") or "tool")
                            brief_arg = _summarize_tool_args(tname, parsed.get("args"))
                            log_fh.write(f"[turn {usage_rec['turns']}] tool={tname}" + (f" {brief_arg}" if brief_arg else "") + "\n")
                            _flush_usage(force=False)
                        elif ev_type == "message_end":
                            msg = parsed.get("message")
                            if isinstance(msg, dict) and msg.get("role") == "assistant":
                                u = msg.get("usage")
                                if isinstance(u, dict):
                                    inp = int(u.get("input") or 0)
                                    out = int(u.get("output") or 0)
                                    cr = int(u.get("cacheRead") or 0)
                                    cw = int(u.get("cacheWrite") or 0)
                                    reas = int(u.get("reasoning") or 0)
                                    tot = int(u.get("totalTokens") or (inp + out + cr + cw))
                                    cost_obj = u.get("cost")
                                    cost = (
                                        float(cost_obj.get("total") or 0.0)
                                        if isinstance(cost_obj, dict)
                                        else float(cost_obj or 0.0)
                                    )
                                    # Compute true single-turn context window size, never cumulative session total.
                                    # Some ACP providers emit an aggregate session summary on final message_end where
                                    # (inp + cr + cw) equals cumulative multi-turn token sums (>1M across dozens of turns).
                                    raw_ctx = inp + cr + cw
                                    turns_so_far = max(1, int(usage_rec["turns"] or usage_rec["calls"] + 1))
                                    if usage_rec["calls"] == 0 and turns_so_far > 1 and raw_ctx > 1_000_000:
                                        # Single summary event emitted at session end across many turns: estimate per-turn peak
                                        per_turn_ctx = raw_ctx // turns_so_far
                                    elif prev_call_ctx_tokens > 0 and raw_ctx > max(1_000_000, prev_cumulative_total):
                                        per_turn_ctx = max(0, raw_ctx - prev_cumulative_total)
                                    else:
                                        per_turn_ctx = raw_ctx
                                    prev_call_ctx_tokens = per_turn_ctx
                                    prev_cumulative_total += tot
                                    usage_rec["input"] += inp
                                    usage_rec["output"] += out
                                    usage_rec["cache_read"] += cr
                                    usage_rec["cache_write"] += cw
                                    usage_rec["reasoning"] += reas
                                    usage_rec["total_tokens"] += tot
                                    usage_rec["cost_usd"] = round(float(usage_rec["cost_usd"]) + cost, 6)
                                    usage_rec["calls"] += 1
                                    if per_turn_ctx > usage_rec["max_context_tokens"]:
                                        usage_rec["max_context_tokens"] = per_turn_ctx
                                if msg.get("provider"):
                                    usage_rec["provider"] = str(msg["provider"])
                                if msg.get("model"):
                                    usage_rec["model"] = str(msg["model"])
                                sr = str(msg.get("stopReason") or "")
                                if sr:
                                    usage_rec["stop_reason"] = sr
                                err_msg = str(msg.get("errorMessage") or "")
                                if err_msg:
                                    usage_rec["error_message"] = err_msg[:400]
                                    log_fh.write(f"[agent error] {err_msg}\n")
                                    if MEDIA_BUDGET_RE.search(err_msg):
                                        detected_error_reason = "media_budget_exceeded"
                                    elif not detected_error_reason:
                                        detected_error_reason = "executor_error"
                                if sr == "length":
                                    detected_truncated = True
                                txt = _extract_assistant_text(msg).strip()
                                if txt:
                                    last_assistant_text = txt
                                    if MEDIA_BUDGET_RE.search(txt):
                                        detected_error_reason = "media_budget_exceeded"
                                    elif EXECUTOR_ERROR_RE.search(txt) and not detected_error_reason:
                                        detected_error_reason = "executor_error"
                                _flush_usage(force=True)
                        elif ev_type == "agent_settled" and parsed.get("aborted"):
                            if not detected_error_reason:
                                detected_error_reason = "aborted"
                        # Native `agy --output-format stream-json` events
                        elif ev_type == "assistant":
                            usage_rec["turns"] = max(usage_rec["turns"], usage_rec["calls"] + 1)
                            msg = parsed.get("message")
                            if isinstance(msg, dict):
                                u = msg.get("usage")
                                if isinstance(u, dict):
                                    inp = int(u.get("input_tokens") or u.get("input") or 0)
                                    out = int(u.get("output_tokens") or u.get("output") or 0)
                                    cr = int(u.get("cache_read_input_tokens") or u.get("cacheRead") or 0)
                                    cw = int(u.get("cache_creation_input_tokens") or u.get("cacheWrite") or 0)
                                    tot = inp + out + cr + cw
                                    usage_rec["input"] += inp
                                    usage_rec["output"] += out
                                    usage_rec["cache_read"] += cr
                                    usage_rec["cache_write"] += cw
                                    usage_rec["total_tokens"] += tot
                                    usage_rec["calls"] += 1
                                    if (inp + cr + cw) > usage_rec["max_context_tokens"]:
                                        usage_rec["max_context_tokens"] = inp + cr + cw
                                if msg.get("model"):
                                    usage_rec["model"] = str(msg["model"])
                                sr = str(msg.get("stop_reason") or msg.get("stopReason") or "")
                                if sr:
                                    usage_rec["stop_reason"] = sr
                                    if sr in ("length", "max_tokens"):
                                        detected_truncated = True
                                content = msg.get("content")
                                if isinstance(content, list):
                                    for blk in content:
                                        if isinstance(blk, dict) and blk.get("type") == "tool_use":
                                            usage_rec["tool_calls"] += 1
                                            tname = str(blk.get("name") or "tool")
                                            brief_arg = _summarize_tool_args(tname, blk.get("input"))
                                            log_fh.write(
                                                f"[turn {usage_rec['turns']}] tool={tname}"
                                                + (f" {brief_arg}" if brief_arg else "")
                                                + "\n"
                                            )
                                txt = _extract_assistant_text(msg).strip()
                                if txt:
                                    last_assistant_text = txt
                                    if MEDIA_BUDGET_RE.search(txt):
                                        detected_error_reason = "media_budget_exceeded"
                                    elif EXECUTOR_ERROR_RE.search(txt) and not detected_error_reason:
                                        detected_error_reason = "executor_error"
                            _flush_usage(force=False)
                        elif ev_type == "result":
                            res_val = parsed.get("result")
                            u = res_val.get("usage") if isinstance(res_val, dict) else parsed.get("usage")
                            if isinstance(u, dict) and usage_rec["calls"] == 0:
                                inp = int(u.get("input_tokens") or u.get("input") or 0)
                                out = int(u.get("output_tokens") or u.get("output") or 0)
                                cr = int(u.get("cache_read_input_tokens") or u.get("cache_read_tokens") or u.get("cacheRead") or 0)
                                cw = int(u.get("cache_creation_input_tokens") or u.get("cacheWrite") or 0)
                                reas = int(u.get("thinking_tokens") or u.get("reasoning") or 0)
                                tot = int(u.get("total_tokens") or (inp + out + cr + cw))
                                usage_rec["input"] += inp
                                usage_rec["output"] += out
                                usage_rec["cache_read"] += cr
                                usage_rec["cache_write"] += cw
                                usage_rec["reasoning"] += reas
                                usage_rec["total_tokens"] += tot
                                usage_rec["calls"] += 1
                                if isinstance(res_val, dict) and res_val.get("num_turns"):
                                    usage_rec["turns"] = max(usage_rec["turns"], int(res_val["num_turns"]))
                                _flush_usage(force=True)
                            if isinstance(res_val, dict):
                                res_txt = str(res_val.get("response") or res_val.get("text") or "").strip()
                                if res_txt:
                                    last_assistant_text = res_txt
                                if str(res_val.get("status") or "").upper() == "ERROR" and not detected_error_reason:
                                    detected_error_reason = "executor_error"
                            if parsed.get("total_cost_usd") is not None:
                                try:
                                    usage_rec["cost_usd"] = round(float(parsed["total_cost_usd"]), 6)
                                except (TypeError, ValueError):
                                    pass
                            if parsed.get("is_error"):
                                err_txt = str(parsed.get("result") or parsed.get("error") or "agent error")
                                usage_rec["error_message"] = err_txt[:400]
                                log_fh.write(f"[agent error] {err_txt}\n")
                                if not detected_error_reason:
                                    detected_error_reason = "executor_error"
                            else:
                                res_txt = str(parsed.get("result") or "").strip()
                                if res_txt:
                                    last_assistant_text = res_txt
                            _flush_usage(force=True)
                        # Native `codex exec --json` events
                        elif ev_type == "turn.started":
                            usage_rec["turns"] += 1
                            _flush_usage(force=False)
                        elif ev_type == "item.started":
                            item = parsed.get("item")
                            if isinstance(item, dict) and item.get("type") == "command_execution":
                                usage_rec["tool_calls"] += 1
                                cmd_txt = " ".join(str(item.get("command") or "").strip().split())
                                log_fh.write(
                                    f"[turn {usage_rec['turns']}] tool=bash"
                                    + (f" command={cmd_txt[:110]}" if cmd_txt else "")
                                    + "\n"
                                )
                                _flush_usage(force=False)
                        elif ev_type == "item.completed":
                            item = parsed.get("item")
                            if isinstance(item, dict) and item.get("type") in ("agent_message", "message"):
                                txt = str(item.get("text") or _extract_assistant_text(item) or "").strip()
                                if txt:
                                    last_assistant_text = txt
                        elif ev_type == "turn.completed":
                            u = parsed.get("usage")
                            if isinstance(u, dict):
                                inp = int(u.get("input_tokens") or 0)
                                cr = int(u.get("cached_input_tokens") or 0)
                                out = int(u.get("output_tokens") or 0)
                                tot = inp + out
                                usage_rec["input"] += inp
                                usage_rec["cache_read"] += cr
                                usage_rec["output"] += out
                                usage_rec["total_tokens"] += tot
                                usage_rec["calls"] += 1
                                if inp > usage_rec["max_context_tokens"]:
                                    usage_rec["max_context_tokens"] = inp
                            _flush_usage(force=True)
                        elif ev_type in ("turn.failed", "error"):
                            err_obj = parsed.get("error")
                            err_msg = (
                                str(err_obj.get("message") or err_obj)
                                if isinstance(err_obj, dict)
                                else str(err_obj or parsed.get("message") or "codex error")
                            )
                            usage_rec["error_message"] = err_msg[:400]
                            log_fh.write(f"[agent error] {err_msg}\n")
                            if not detected_error_reason:
                                detected_error_reason = "executor_error"
                            _flush_usage(force=True)

            raw_rc = proc.wait()

            if saw_json_events and last_assistant_text:
                log_fh.write("\n" + last_assistant_text + "\n")

            # Promote silent rc=0 fatal executor/media/truncation failures to non-zero exit codes
            rc = raw_rc
            exit_reason = ""
            if detected_error_reason and (raw_rc != 0 or usage_rec["stop_reason"] in ("error", "aborted", "") or not last_assistant_text):
                exit_reason = detected_error_reason
                if rc == 0:
                    rc = 1
            elif detected_truncated and (raw_rc != 0 or usage_rec["stop_reason"] == "length"):
                exit_reason = "output_token_limit"
                if rc == 0 and usage_rec["stop_reason"] == "length":
                    rc = 1

            done = _utc_now()
            log_fh.write(f"\n=== ORCHESTRATOR CHILD EXIT code={rc} utc={done} ===\n")
            log_fh.flush()
    finally:
        if stdin_fh is not None:
            try:
                stdin_fh.close()
            except OSError:
                pass

    usage_rec["exit_code"] = rc
    usage_rec["exit_reason"] = exit_reason
    usage_rec["wasted"] = bool(rc != 0 or exit_reason not in ("", "ok"))
    usage_rec["completed_utc"] = done
    _flush_usage(force=True)

    return {
        "exit_code": rc,
        "raw_exit_code": raw_rc,
        "completed_utc": done,
        "output_truncated": detected_truncated,
        "exit_reason": exit_reason,
        "usage": usage_rec,
    }


def _cli_main(argv: list[str]) -> int:
    """Detached child runner entrypoint invoked by dispatch.py."""
    if len(argv) < 13:
        print("usage: usage_stream.py <prompt_file> <log_p> <exit_p> <meta_p> <usage_p> <ticket_id> <run_id> <packet> <expected_sha> <attempt> <provider> <model> <thinking> <cmd...>", file=sys.stderr)
        return 2
    import hashlib

    prompt_file = Path(argv[1])
    log_p = Path(argv[2])
    exit_p = Path(argv[3])
    meta_p = Path(argv[4])
    usage_p = Path(argv[5]) if argv[5] else None
    ticket_id = argv[6]
    run_id = argv[7]
    packet = argv[8]
    expected = argv[9]
    attempt = int(argv[10])
    provider, model, thinking = argv[11], argv[12], argv[13]
    prompt = prompt_file.read_text(encoding="utf-8")
    raw_cmd = list(argv[14:])
    use_stdin_prompt = (
        "__PROMPT_STDIN__" in raw_cmd
        or (raw_cmd and raw_cmd[-1] == "-" and "__PROMPT_PLACEHOLDER__" not in raw_cmd)
        or (os.name == "nt" and len(prompt.encode("utf-8")) > 20_000 and "__PROMPT_PLACEHOLDER__" in raw_cmd)
    )
    if use_stdin_prompt:
        # Remove `-- __PROMPT_PLACEHOLDER__` / `__PROMPT_STDIN__` and pipe prompt cleanly over stdin
        cleaned: list[str] = []
        skip_next = False
        for idx, tok in enumerate(raw_cmd):
            if skip_next:
                skip_next = False
                continue
            if tok == "--" and idx + 1 < len(raw_cmd) and raw_cmd[idx + 1] in ("__PROMPT_PLACEHOLDER__", "__PROMPT_STDIN__"):
                skip_next = True
                continue
            if tok in ("__PROMPT_PLACEHOLDER__", "__PROMPT_STDIN__"):
                continue
            cleaned.append(tok)
        cmd = cleaned
        prompt_stdin_text: str | None = prompt
    else:
        cmd = [prompt if a == "__PROMPT_PLACEHOLDER__" else a for a in raw_cmd]
        prompt_stdin_text = None

    received = ""
    if packet:
        try:
            received = hashlib.sha256(Path(packet).read_bytes()).hexdigest()
        except OSError as exc:
            with log_p.open("a", encoding="utf-8") as fh:
                print(f"Packet read failed: {exc}", file=fh)
        with log_p.open("a", encoding="utf-8") as fh:
            print(f"Packet receipt SHA256: {received or None}", file=fh)

    if received != expected:
        done = _utc_now()
        with log_p.open("a", encoding="utf-8") as fh:
            fh.write("Packet digest mismatch; refusing to start agent.\n")
            fh.write(f"\n=== ORCHESTRATOR CHILD EXIT code=2 utc={done} ===\n")
        rc = 2
        trunc = False
        reason = "packet_mismatch"
    else:
        res = run_streaming_agent(
            cmd,
            cwd=Path.cwd(),
            env=dict(os.environ),
            log_path=log_p,
            usage_path=usage_p,
            ticket_id=ticket_id,
            run_id=run_id,
            provider=provider,
            model=model,
            thinking=thinking,
            prompt_stdin_text=prompt_stdin_text,
        )
        rc = int(res["exit_code"])
        done = str(res["completed_utc"])
        trunc = bool(res["output_truncated"])
        reason = str(res["exit_reason"] or "")

    owned_by_other = False
    if meta_p.is_file():
        try:
            cur_m = json.loads(meta_p.read_text(encoding="utf-8"))
            if isinstance(cur_m, dict) and cur_m.get("run_id") and cur_m.get("run_id") != run_id:
                owned_by_other = True
        except Exception:
            pass

    if not owned_by_other:
        marker = {
            "run_id": run_id,
            "attempt": attempt,
            "brief_sha256": received,
            "exit_code": rc,
            "completed_utc": done,
            "log_file": str(log_p),
            "usage_file": str(usage_p) if usage_p else "",
            "output_truncated": trunc,
            "exit_reason": reason,
        }
        _atomic_write_json(exit_p, marker)
        try:
            if meta_p.is_file():
                cur_m2 = json.loads(meta_p.read_text(encoding="utf-8"))
                if isinstance(cur_m2, dict) and cur_m2.get("run_id") == run_id:
                    meta_p.unlink(missing_ok=True)
        except Exception:
            pass
    return rc


if __name__ == "__main__":
    raise SystemExit(_cli_main(sys.argv))
