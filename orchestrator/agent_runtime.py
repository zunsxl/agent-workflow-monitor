#!/usr/bin/env python3
"""Native provider CLI runtime & dynamic role profile hydration.

Replaces legacy ``pi`` / ``pi-profile`` execution with direct invocation of native
provider CLIs (``agy`` for Antigravity/Gemini and ``codex`` for OpenAI Codex) using
dynamically hydrated role profiles built from:
  1. Base role profile in ``zunsxl/agents`` (``agents/<role>.md``)
  2. Project profile in the selected repository (``<repo>/project-profile.json``)
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any, Sequence

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import agent_registry  # noqa: E402
import platform_proc  # noqa: E402

CANONICAL_ROLE_MAP: dict[str, str] = {
    "planner": "planner",
    "product-manager": "planner",
    "pm-cold-review": "planner",
    "software-architect": "planner",
    "architect-cold-review": "planner",
    "orchestrator": "planner",
    "implementer": "implementer",
    "remediation": "implementer",
    "release": "implementer",
    "technical-artist": "technical-artist",
    "character-artist": "technical-artist",
    "art-reviewer": "art-reviewer",
    "designer": "art-reviewer",
    "code-reviewer": "code-reviewer",
    "code-review": "code-reviewer",
}

_CODEX_PROVIDERS = frozenset({"openai-codex", "codex", "openai"})
_AGY_PROVIDERS = frozenset({"antigravity", "google", "gemini", "agy"})

_AGY_EFFORT_MAP: dict[str, str] = {
    "off": "none",
    "none": "none",
    "minimal": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "max",
    "persistent": "max",
}

_CODEX_EFFORT_MAP: dict[str, str] = {
    "off": "low",
    "none": "low",
    "minimal": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "xhigh",
    "persistent": "xhigh",
}

# Curated native model catalog used alongside live CLI discovery (`agy models` / `codex`)
BUILTIN_NATIVE_MODELS: tuple[dict[str, Any], ...] = (
    {
        "provider": "antigravity",
        "model": "gemini-4-neon",
        "thinking": True,
        "thinking_levels": ["off", "low", "medium", "high", "xhigh", "max"],
    },
    {
        "provider": "antigravity",
        "model": "gemini-4-hydrogen",
        "thinking": True,
        "thinking_levels": ["off", "low", "medium", "high", "xhigh", "max"],
    },
    {
        "provider": "antigravity",
        "model": "gemini-4-carbon",
        "thinking": True,
        "thinking_levels": ["off", "low", "medium", "high", "xhigh", "max"],
    },
    {
        "provider": "openai-codex",
        "model": "gpt-6.3-astra",
        "thinking": True,
        "thinking_levels": ["low", "medium", "high", "xhigh"],
    },
    {
        "provider": "openai-codex",
        "model": "gpt-5.4",
        "thinking": True,
        "thinking_levels": ["low", "medium", "high", "xhigh"],
    },
    {
        "provider": "openai-codex",
        "model": "gpt-5.3-codex",
        "thinking": True,
        "thinking_levels": ["low", "medium", "high", "xhigh"],
    },
)


def canonical_role_id(role_id: str) -> str:
    """Resolve a role key or legacy alias to one of the 5 canonical ``zunsxl/agents`` role IDs."""
    key = str(role_id or "").strip().lower()
    return CANONICAL_ROLE_MAP.get(key, key or "implementer")


def hydrate_role_profile(
    role_id: str,
    project_root: Path | str | None,
    *,
    agents_dir: Path | str | None = None,
    scan_roots: Sequence[Path | str] | None = None,
    project_profile: dict[str, Any] | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Dynamically hydrate a role profile from ``zunsxl/agents`` + ``<repo>/project-profile.json``."""
    canon = canonical_role_id(role_id)
    res = agent_registry.render_role_profile(
        canon,
        project_root,
        agents_dir=agents_dir,
        scan_roots=scan_roots,
        project_profile=project_profile,
        strict=strict,
    )
    res["requested_role_id"] = role_id
    res["canonical_role_id"] = canon
    return res


def format_dynamic_profile_block(role_id: str, rendered: str) -> str:
    """Wrap hydrated role profile instructions in a standardized single-source prompt header."""
    body = (rendered or "").strip()
    if not body:
        return ""
    return (
        f"## Dynamic Role Profile Instructions ({role_id})\n"
        "(Hydrated from zunsxl/agents + project-profile.json — do NOT re-read role markdown or project-profile.json from disk.)\n\n"
        f"{body}"
    )


def normalize_runtime(provider: str | None, requested_runtime: str | None = None) -> str:
    """Resolve the native CLI runtime (``agy`` or ``codex``) for a given provider."""
    req = str(requested_runtime or "").strip().lower()
    if req in ("agy", "codex"):
        return req
    prov = str(provider or "").strip().lower()
    if prov in _CODEX_PROVIDERS:
        return "codex"
    if prov in _AGY_PROVIDERS:
        return "agy"
    if "codex" in prov or "openai" in prov:
        return "codex"
    return "agy"


def agy_effort_for_thinking(thinking: str | None) -> str:
    return _AGY_EFFORT_MAP.get(str(thinking or "high").strip().lower(), "high")


def codex_effort_for_thinking(thinking: str | None) -> str:
    return _CODEX_EFFORT_MAP.get(str(thinking or "high").strip().lower(), "high")


def _git_bash() -> str:
    if os.name == "nt":
        git = shutil.which("git")
        if git:
            for parent in Path(git).parents:
                candidate = parent / "bin" / "bash.exe"
                if candidate.is_file():
                    return str(candidate)
    return shutil.which("bash") or "bash"


def resolve_runtime_binary(runtime: str) -> str | None:
    """Locate the native CLI executable for ``agy`` or ``codex``."""
    rt = normalize_runtime(None, runtime)
    if rt == "codex":
        for env_key in ("WORKFLOW_CODEX_BIN", "PERSISTENCE_CODEX_BIN"):
            raw = (os.environ.get(env_key) or "").strip()
            if raw:
                return raw
        return shutil.which("codex")
    for env_key in ("WORKFLOW_AGY_BIN", "PERSISTENCE_AGY_BIN"):
        raw = (os.environ.get(env_key) or "").strip()
        if raw:
            return raw
    return shutil.which("agy")


def resolve_runtime_command_prefix(runtime: str) -> list[str]:
    """Return an argv prefix safe for ``subprocess.Popen`` on both Windows and POSIX."""
    rt = normalize_runtime(None, runtime)
    binary = resolve_runtime_binary(rt) or rt
    if os.name == "nt":
        resolved = shutil.which(binary) or binary
        path = Path(resolved)
        suffix = path.suffix.lower()
        if suffix in (".cmd", ".bat"):
            # Prefer sibling npm bash shim when present to avoid cmd.exe quoting pitfalls
            shim = path.with_suffix("")
            if shim.is_file():
                return [_git_bash(), str(shim)]
            return ["cmd.exe", "/c", str(path)]
        if suffix == ".ps1":
            shim = path.with_suffix("")
            if shim.is_file():
                return [_git_bash(), str(shim)]
            cmd_shim = path.with_suffix(".cmd")
            if cmd_shim.is_file():
                return ["cmd.exe", "/c", str(cmd_shim)]
            return ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(path)]
        if suffix == ".sh":
            return [_git_bash(), str(path)]
        if path.is_file() and suffix not in (".exe", ".com"):
            try:
                with path.open("rb") as fh:
                    first_line = fh.readline(128)
                if first_line.startswith(b"#!"):
                    if b"python" in first_line.lower():
                        return [sys.executable, str(path)]
                    return [_git_bash(), str(path)]
            except OSError:
                pass
        return [str(resolved)]
    return [binary]


def runtime_available(provider: str | None = None, requested_runtime: str | None = None) -> bool:
    """Return True if the required native CLI (or any native CLI when provider is None) is installed."""
    if provider is not None or requested_runtime is not None:
        rt = normalize_runtime(provider, requested_runtime)
        return bool(resolve_runtime_binary(rt))
    return bool(resolve_runtime_binary("agy") or resolve_runtime_binary("codex"))


def build_headless_command(
    *,
    provider: str,
    model: str,
    thinking: str,
    read_only: bool = False,
    cwd: Path | str | None = None,
    output_format: str = "stream-json",
    last_message_path: Path | str | None = None,
    conversation_id: str | None = None,
    runtime: str | None = None,
    prompt_arg: str | None = None,
    use_resolved_binary: bool = False,
) -> tuple[str, list[str]]:
    """Build a native headless CLI command (``agy`` or ``codex``) for the requested provider.

    When ``prompt_arg`` is None, the command reads the prompt from stdin (``-`` for codex,
    NDJSON ``--input-format stream-json`` for ``agy`` — use :func:`format_stdin_prompt`).
    When ``prompt_arg`` is provided, ``agy`` receives ``-p=<prompt_arg>`` after all flags so
    ``-p`` never consumes ``--output-format`` as its prompt value.
    """
    rt = normalize_runtime(provider, runtime)
    prefix = resolve_runtime_command_prefix(rt) if use_resolved_binary else [rt]

    if rt == "codex":
        cmd: list[str] = [
            *prefix,
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
        ]
        if output_format in ("stream-json", "json"):
            cmd.append("--json")
        if cwd is not None:
            cmd.extend(["--cd", str(cwd)])
        cmd.extend(
            [
                "--model",
                model,
                "-c",
                f"model_reasoning_effort={codex_effort_for_thinking(thinking)}",
                "-s",
                "read-only" if read_only else "danger-full-access",
            ]
        )
        if last_message_path is not None:
            cmd.extend(["-o", str(last_message_path)])
        cmd.append(prompt_arg if prompt_arg is not None else "-")
        return rt, cmd

    # Default: Google Antigravity CLI (`agy`)
    # When reading from stdin (prompt_arg is None), `agy` requires `--input-format stream-json`
    # paired with `--output-format stream-json` (without `-p`, which takes a required string arg).
    # When an explicit prompt_arg is given, attach it via `-p=<prompt>` after all flags so `-p`
    # can never consume `--output-format` as its prompt value.
    if prompt_arg is None:
        cmd = [
            *prefix,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--model",
            model,
            "--effort",
            agy_effort_for_thinking(thinking),
            "--mode",
            "plan" if read_only else "auto",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
        ]
        if conversation_id:
            cmd.extend(["--conversation", conversation_id])
        return rt, cmd

    agy_fmt = output_format if output_format in ("text", "json", "stream-json") else "stream-json"
    cmd = [
        *prefix,
        "--output-format",
        agy_fmt,
        "--model",
        model,
        "--effort",
        agy_effort_for_thinking(thinking),
        "--mode",
        "plan" if read_only else "auto",
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
    ]
    if conversation_id:
        cmd.extend(["--conversation", conversation_id])
    cmd.append(f"-p={prompt_arg}")
    return rt, cmd


def format_stdin_prompt(runtime: str, prompt_text: str) -> str:
    """Encode ``prompt_text`` for the native CLI's stdin protocol.

    - ``agy`` (``--input-format stream-json``): one NDJSON ``user`` event line.
    - ``codex`` (``codex exec ... -``): raw UTF-8 prompt text.
    """
    if (runtime or "").strip().lower() == "agy":
        return json.dumps(
            {"event": "user", "message": {"content": prompt_text}},
            ensure_ascii=False,
        ) + "\n"
    return prompt_text


def build_runtime_env(
    runtime: str | None = None,
    *,
    read_only: bool = False,
    role: str = "",
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return a clean child environment for native ``agy`` / ``codex`` executions."""
    env = platform_proc.clean_pi_child_env()
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if role:
        env["WORKFLOW_AGENT_ROLE"] = role
    if extra:
        env.update(extra)
    return env


def _content_blocks_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") in ("text", "output_text"):
                txt = str(blk.get("text") or "")
                if txt:
                    parts.append(txt)
        return "\n".join(parts)
    return ""


def extract_assistant_text_from_jsonl(raw_text: str) -> tuple[str, bool]:
    """Extract the final assistant text from ``agy stream-json``, ``codex --json``, or legacy JSONL.

    Returns ``(text, saw_json_events)``. If no JSONL events are present, returns ``(raw_text, False)``.
    """
    saw_json = False
    last_text = ""
    for raw_line in (raw_text or "").splitlines():
        line = raw_line.strip()
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        ev_type = obj.get("type") if isinstance(obj.get("type"), str) else obj.get("event")
        if not isinstance(ev_type, str):
            continue
        saw_json = True
        # agy / stream-json result event (`{"event":"result","result":{"response":"..."}}` or `{"type":"result","result":"..."}`)
        if ev_type == "result":
            res_val = obj.get("result")
            if isinstance(res_val, dict):
                res_txt = str(res_val.get("response") or res_val.get("text") or "").strip()
            else:
                res_txt = str(res_val or obj.get("text") or "").strip()
            if res_txt:
                last_text = res_txt
        # agy / stream-json assistant message event
        elif ev_type == "assistant":
            msg = obj.get("message")
            if isinstance(msg, dict):
                txt = _content_blocks_to_text(msg.get("content")).strip()
                if txt:
                    last_text = txt
            elif isinstance(obj.get("text"), str) and obj["text"].strip():
                last_text = obj["text"].strip()
        # codex exec --json item.completed event
        elif ev_type == "item.completed":
            item = obj.get("item")
            if isinstance(item, dict) and item.get("type") in ("agent_message", "message"):
                txt = str(item.get("text") or _content_blocks_to_text(item.get("content")) or "").strip()
                if txt:
                    last_text = txt
        # Legacy Pi JSONL message_end event
        elif ev_type == "message_end":
            msg = obj.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                txt = _content_blocks_to_text(msg.get("content")).strip()
                if txt:
                    last_text = txt
    if saw_json:
        return last_text, True
    return raw_text, False
