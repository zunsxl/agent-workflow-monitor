"""Business logic for git/log/spec/gate/substep parsing, watchdog health, and remediation lineage."""

from __future__ import annotations

import datetime
import fnmatch
import hashlib
import os
import re
import tempfile
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future, TimeoutError as FutureTimeout
from pathlib import Path
from typing import Any

from server.services.automation_service import get_stage_remediation_passes
from server.services.projects_service import is_git_repo, load_orchestrator_modules
from server.state import (
    EXECUTOR_ERROR_RE,
    EXIT_FOOTER_RE,
    OUTPUT_TRUNCATED_RE,
    PIPELINE_ROLE_ALIASES,
    RUNTIME_LINE_RE,
    TICKET_ID_RE,
    _LOG_META_CACHE,
    _LOG_META_CACHE_LOCK,
    _LOG_META_CACHE_MAX,
    _LOG_TAIL_CACHE,
    _LOG_TAIL_CACHE_LOCK,
    _LOG_TAIL_CACHE_MAX,
    _SPEC_PARSE_CACHE,
    _SPEC_PARSE_CACHE_LOCK,
    _SPEC_PARSE_CACHE_MAX,
    _command_output,
    _snapshot_future,
    get_project_profile,
    immutable_git_cache_get,
    immutable_git_cache_set,
    is_path_within,
    parse_iso_utc,
    pid_alive,
    run_cmd,
    safe_read_head,
    set_srv_attr,
    srv_attr,
    valid_git_ref,
)

# Path-keyed OrderedDict LRU caches bound onto server.state + top-level server so tests
# calling server._LOG_TAIL_CACHE.clear() / _LOG_META_CACHE.clear() / _SPEC_PARSE_CACHE.clear()
# continue to work while growing active logs consume 1 slot and evict only the oldest 1 entry.
_LOG_TAIL_LRU: OrderedDict[Any, Any] = OrderedDict()
_LOG_META_LRU: OrderedDict[Any, Any] = OrderedDict()
_SPEC_PARSE_LRU: OrderedDict[Any, Any] = OrderedDict()
set_srv_attr("_LOG_TAIL_CACHE", _LOG_TAIL_LRU)
set_srv_attr("_LOG_META_CACHE", _LOG_META_LRU)
set_srv_attr("_SPEC_PARSE_CACHE", _SPEC_PARSE_LRU)

_GATE_RESULTS_CACHE_LOCK = threading.Lock()
_GATE_RESULTS_CACHE: OrderedDict[tuple[str, int, int], tuple[dict[str, dict[str, Any]], int]] = OrderedDict()
_GATE_RESULTS_CACHE_MAX = 256

_TICKET_VERIF_CACHE_LOCK = threading.Lock()
_TICKET_VERIF_CACHE: OrderedDict[tuple[str, int, int, tuple[str, ...], bool], tuple[str, str, str]] = OrderedDict()
_TICKET_VERIF_CACHE_MAX = 256

_REVERIFIED_MERGE_CACHE_LOCK = threading.Lock()
_REVERIFIED_MERGE_CACHE: OrderedDict[tuple[str, int, int, str, str, str, str], str] = OrderedDict()
_REVERIFIED_MERGE_CACHE_MAX = 256

_REM_PARENT_CACHE_LOCK = threading.Lock()
_REM_PARENT_CACHE: OrderedDict[tuple[str, str, Any], tuple[str, dict[str, str]]] = OrderedDict()
_REM_PARENT_CACHE_MAX = 512

_PS_ROWS_CACHE_LOCK = threading.Lock()
_PS_ROWS_CACHE: tuple[float, list[dict[str, Any]]] | None = None
_PS_ROWS_TTL_SEC = 1.5

_FULL_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")


def _lru_touch_get(cache: Any, key: Any) -> tuple[bool, Any]:
    """Fetch ``key`` from an OrderedDict (or plain dict if mocked) and mark it MRU."""
    if key not in cache:
        return False, None
    val = cache[key]
    if isinstance(cache, OrderedDict):
        cache.move_to_end(key)
    else:
        del cache[key]
        cache[key] = val
    return True, val


def _lru_put(cache: Any, key: Any, value: Any, maxsize: int) -> None:
    """Insert/update ``key`` in-place as MRU and evict only the oldest 1 entry when over ``maxsize``."""
    if isinstance(cache, OrderedDict):
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > maxsize:
            cache.popitem(last=False)
    else:
        if key in cache:
            del cache[key]
        cache[key] = value
        while len(cache) > maxsize:
            cache.pop(next(iter(cache)), None)


def _get_cached_ps_rows(ttl_sec: float = _PS_ROWS_TTL_SEC) -> list[dict[str, Any]]:
    """Return a 1.5s short-TTL cached `ps -eo` snapshot (gracefully empty on native Windows)."""
    global _PS_ROWS_CACHE
    if os.name == "nt":
        return []
    now = time.monotonic()
    with _PS_ROWS_CACHE_LOCK:
        cached = _PS_ROWS_CACHE
        if cached is not None and (now - cached[0]) < ttl_sec:
            return [dict(r) for r in cached[1]]
    out = srv_attr("run_cmd", run_cmd)(["ps", "-eo", "pid,ppid,pcpu,pmem,etime,tty,args"], timeout=3.0)
    rows: list[dict[str, Any]] = []
    for line in (out or "").splitlines()[1:]:
        parts = line.strip().split(None, 6)
        if len(parts) < 7:
            continue
        pid_s, ppid_s, cpu_s, mem_s, etime, tty, args = parts
        if not pid_s.isdigit():
            continue
        try:
            cpu_val = float(cpu_s)
        except ValueError:
            cpu_val = 0.0
        try:
            mem_val = float(mem_s)
        except ValueError:
            mem_val = 0.0
        rows.append({
            "pid": int(pid_s),
            "ppid": int(ppid_s) if ppid_s.isdigit() else 0,
            "cpu": cpu_val,
            "mem": mem_val,
            "etime": etime,
            "tty": tty,
            "args": args,
        })
    with _PS_ROWS_CACHE_LOCK:
        _PS_ROWS_CACHE = (time.monotonic(), rows)
    return [dict(r) for r in rows]


def _collect_git_refs(project_dir: Path) -> tuple[dict[str, str], dict[str, str], set[str]] | None:
    """Fetch all local branches, remote tracking branches, and tags in one fast `git for-each-ref` call."""
    local_branches: dict[str, str] = {}
    remote_branches: dict[str, str] = {}
    tags: set[str] = set()
    if not is_git_repo(project_dir):
        return local_branches, remote_branches, tags
    out = srv_attr("_command_output", _command_output)(
        ["git", "-C", str(project_dir), "for-each-ref", "--format=%(refname)\t%(objectname)"],
        timeout=3.0,
    )
    if out is None:
        return None
    for line in out.splitlines():
        if "\t" not in line:
            return None
        ref, sha = line.split("\t", 1)
        ref = ref.strip()
        sha = sha.strip()
        if ref.startswith("refs/heads/"):
            local_branches[ref[len("refs/heads/"):]] = sha
        elif ref.startswith("refs/remotes/"):
            remote_branches[ref[len("refs/remotes/"):]] = sha
        elif ref.startswith("refs/tags/"):
            tags.add(ref[len("refs/tags/"):])
    return local_branches, remote_branches, tags


def read_tech_spec_text(
    project_dir: Path,
    worktrees: list[dict[str, str]],
    version: str,
    local_branches: dict[str, str] | None = None,
    remote_branches: dict[str, str] | None = None,
) -> tuple[str | None, str]:
    rel_candidates = (
        Path("docs") / "specs" / f"{version}-technical-spec.md",
        Path("docs") / "specs" / f"{version}-spec.md",
        Path("specs") / f"{version}-technical-spec.md",
    )
    candidates: list[Path] = []
    for rel in rel_candidates:
        for wt in worktrees:
            br = wt.get("branch", "")
            if br in (f"{version}-impl", f"{version}-spec") or br.startswith(f"{version}-"):
                candidates.append(Path(wt["path"]) / rel)
        candidates.append(project_dir / rel)

    for p in candidates:
        if p.is_file():
            try:
                return str(p), p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                pass

    if is_git_repo(project_dir):
        if local_branches is None and remote_branches is None:
            refs = srv_attr("_collect_git_refs", _collect_git_refs)(project_dir)
            if refs is not None:
                local_branches, remote_branches, _ = refs
        ref_sha_map: dict[str, str] = {}
        if local_branches:
            ref_sha_map.update(local_branches)
        if remote_branches:
            ref_sha_map.update(remote_branches)
        known_refs: set[str] | None = set(ref_sha_map) if (local_branches is not None or remote_branches is not None) else None
        head_sha = ""
        try:
            proj_res = project_dir.resolve()
        except OSError:
            proj_res = project_dir
        for wt in worktrees:
            try:
                if Path(wt.get("path", "")).resolve() == proj_res:
                    head_sha = str(wt.get("head") or "")
                    break
            except OSError:
                continue

        rel_posix_list = [rel.as_posix() for rel in rel_candidates]
        seen_shas: set[str] = set()
        for ref in (f"{version}-impl", f"{version}-spec", f"origin/{version}-impl", f"origin/{version}-spec", "main", "HEAD"):
            if not valid_git_ref(ref):
                continue
            if known_refs is not None:
                if ref == "HEAD":
                    if not head_sha and not known_refs:
                        continue
                elif ref not in known_refs:
                    continue
            ref_sha = head_sha if ref == "HEAD" else ref_sha_map.get(ref, "")
            if ref_sha:
                if ref_sha in seen_shas:
                    continue
                seen_shas.add(ref_sha)

            ls_out = srv_attr("_command_output", _command_output)(
                ["git", "-C", str(project_dir), "ls-tree", "--name-only", ref, "--", *rel_posix_list],
                timeout=3.0,
            )
            if ls_out is None:
                continue
            present = {line.strip() for line in ls_out.splitlines() if line.strip()}
            if not present:
                continue
            for rel_posix in rel_posix_list:
                if rel_posix not in present:
                    continue
                out = srv_attr("run_cmd", run_cmd)(
                    ["git", "-C", str(project_dir), "show", f"{ref}:{rel_posix}"],
                    timeout=3.0,
                )
                if out and "## Implementation Tickets" in out:
                    return f"git:{ref}:{rel_posix}", out
    return None, ""


def _load_and_parse_tech_spec(
    project_dir: Path,
    worktrees: list[dict[str, str]],
    version: str,
    local_branches: dict[str, str],
    remote_branches: dict[str, str],
) -> tuple[str | None, str, list[dict[str, Any]], list[dict[str, Any]], list[Any], dict[str, Any] | None]:
    """Read, parse, and toolkit-enrich a version's technical spec with fingerprint caching."""
    rel_candidates = (
        Path("docs") / "specs" / f"{version}-technical-spec.md",
        Path("docs") / "specs" / f"{version}-spec.md",
        Path("specs") / f"{version}-technical-spec.md",
    )
    file_fp: str | None = None
    for rel in rel_candidates:
        for wt in worktrees:
            br = wt.get("branch", "")
            if br in (f"{version}-impl", f"{version}-spec") or br.startswith(f"{version}-"):
                cand = Path(wt["path"]) / rel
                if cand.is_file():
                    try:
                        st = cand.stat()
                        file_fp = f"file:{cand}:{st.st_mtime_ns}:{st.st_size}"
                        break
                    except OSError:
                        pass
        if file_fp:
            break
        cand = project_dir / rel
        if cand.is_file():
            try:
                st = cand.stat()
                file_fp = f"file:{cand}:{st.st_mtime_ns}:{st.st_size}"
                break
            except OSError:
                pass

    if file_fp is None:
        head_sha = next((w.get("head") or "" for w in worktrees if Path(w.get("path", "")).resolve() == project_dir.resolve()), "")
        ref_parts = [
            f"{r}={local_branches.get(r) or remote_branches.get(r) or ''}"
            for r in (f"{version}-impl", f"{version}-spec", f"origin/{version}-impl", f"origin/{version}-spec", "main")
        ]
        ref_parts.append(f"HEAD={head_sha}")
        file_fp = "git:" + "|".join(ref_parts)

    cache_key = (str(project_dir.resolve()), version)
    spec_cache = srv_attr("_SPEC_PARSE_CACHE", _SPEC_PARSE_LRU)
    with _SPEC_PARSE_CACHE_LOCK:
        hit, entry = _lru_touch_get(spec_cache, cache_key)
        cached = entry[1] if (hit and isinstance(entry, tuple) and len(entry) == 2 and entry[0] == file_fp) else None
    if cached is not None:
        c_path, c_text, c_tickets, c_groups, c_parsed = cached
        mods = load_orchestrator_modules(project_dir)
        tickets_copy = [
            {
                **t,
                "depends_on": list(t.get("depends_on") or []),
                "checks": list(t.get("checks") or []),
                "owns": list(t.get("owns") or []),
                "shared_edits": list(t.get("shared_edits") or []),
            }
            for t in c_tickets
        ]
        groups_copy = [{**g, "tickets": list(g.get("tickets") or [])} for g in c_groups]
        return c_path, c_text, tickets_copy, groups_copy, list(c_parsed), mods

    spec_path, spec_text = read_tech_spec_text(
        project_dir,
        worktrees,
        version,
        local_branches=local_branches,
        remote_branches=remote_branches,
    )
    spec_tickets, spec_groups = parse_tech_spec(spec_text)
    parsed_toolkit_specs, orch_mods = enrich_tickets_with_toolkit(project_dir, spec_path, spec_text, spec_tickets)

    stored_tickets = [
        {
            **t,
            "depends_on": list(t.get("depends_on") or []),
            "checks": list(t.get("checks") or []),
            "owns": list(t.get("owns") or []),
            "shared_edits": list(t.get("shared_edits") or []),
        }
        for t in spec_tickets
    ]
    stored_groups = [{**g, "tickets": list(g.get("tickets") or [])} for g in spec_groups]
    with _SPEC_PARSE_CACHE_LOCK:
        _lru_put(
            spec_cache,
            cache_key,
            (file_fp, (spec_path, spec_text, stored_tickets, stored_groups, list(parsed_toolkit_specs))),
            _SPEC_PARSE_CACHE_MAX,
        )

    return spec_path, spec_text, spec_tickets, spec_groups, parsed_toolkit_specs, orch_mods


def strip_md_links(text: str) -> str:
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = text.replace("`", "").replace("**", "")
    return re.sub(r"\s+", " ", text).strip()


def parse_tech_spec(spec_text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse ## Implementation Tickets and ### Execution Plan from a technical spec."""
    if not spec_text:
        return [], []

    lines = spec_text.splitlines()
    tickets: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []

    in_tickets = False
    in_exec_plan = False

    for line in lines:
        stripped = line.strip()
        if re.match(r"^##\s+Implementation Tickets\b", stripped, re.I):
            in_tickets = True
            in_exec_plan = False
            continue
        if re.match(r"^#{2,3}\s+Execution Plan\b", stripped, re.I):
            in_tickets = False
            in_exec_plan = True
            continue
        if (in_tickets or in_exec_plan) and re.match(r"^##\s+", stripped):
            in_tickets = False
            in_exec_plan = False
            continue

        if in_tickets and stripped.startswith("|"):
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if len(cells) >= 5:
                tid = strip_md_links(cells[0])
                if TICKET_ID_RE.match(tid):
                    title = strip_md_links(cells[1])
                    owner = strip_md_links(cells[2])
                    scope_raw = strip_md_links(cells[3])
                    deps_raw = strip_md_links(cells[4])
                    deps = [d for d in re.findall(r"\b[A-Z]{2,10}-\d+(?:[A-Z0-9-]*[A-Z0-9])?\b", deps_raw) if d != tid]
                    acs = re.findall(r"\b(?:AC|F|ART|REQ)-\d+\b", cells[5]) if len(cells) > 5 else []
                    checks = (
                        re.findall(r"\b(?:T-CORE|T-ENG|T-TOOL|LINT-ART|PT|TEST|QA|CHK)-\d+\b", cells[6])
                        if len(cells) > 6
                        else []
                    )
                    tickets.append({
                        "id": tid,
                        "title": title,
                        "owner": owner,
                        "scope": scope_raw[:420] + ("..." if len(scope_raw) > 420 else ""),
                        "depends_on": deps,
                        "acs_count": len(set(acs)),
                        "checks": sorted(set(checks))[:12],
                        "owns": [],
                        "shared_edits": [],
                        "hardware_notes": "",
                        "verification_cmd": "",
                    })

        if in_exec_plan and stripped.startswith("|"):
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if len(cells) >= 3:
                gname_raw = strip_md_links(cells[0]).strip("`* ")
                if re.match(r"^(?:(?:Group|Stage|Wave|Phase)\s*#?\s*\d+|\d+)(?:\b|$)", gname_raw, re.I):
                    gtickets = re.findall(r"\b[A-Z]{2,10}-\d+(?:[A-Z0-9-]*[A-Z0-9])?\b", cells[1])
                    if gtickets:
                        gname = f"Group {gname_raw}" if re.fullmatch(r"\d+", gname_raw) else gname_raw
                        parallel = cells[2].strip().lower() in ("yes", "true", "parallel")
                        notes = strip_md_links(cells[3]) if len(cells) > 3 else ""
                        groups.append({
                            "name": gname,
                            "tickets": gtickets,
                            "parallel": parallel,
                            "notes": notes[:280] + ("..." if len(notes) > 280 else ""),
                        })

    return tickets, groups


def enrich_tickets_with_toolkit(
    project_dir: Path,
    spec_path: str | None,
    spec_text: str,
    spec_tickets: list[dict[str, Any]],
) -> tuple[list[Any], dict[str, Any] | None]:
    """Use the project's tools/orchestrator/build_ticket_brief.py when available for exact Owns/Shared edits."""
    mods = load_orchestrator_modules(project_dir)
    if not mods or not spec_text:
        return [], mods

    brief_mod = mods["brief"]
    tmp_path: Path | None = None
    try:
        if spec_path and not spec_path.startswith("git:") and Path(spec_path).is_file():
            target = Path(spec_path)
        else:
            with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8", delete=False) as tf:
                tf.write(spec_text)
                tmp_path = Path(tf.name)
            target = tmp_path

        parsed_specs = brief_mod.parse_technical_spec_tickets(target)
        by_id = {t.ticket_id: t for t in parsed_specs}
        for t in spec_tickets:
            ps = by_id.get(t["id"])
            if ps:
                t["owns"] = list(ps.owns)
                t["shared_edits"] = list(ps.shared_edits)
                t["hardware_notes"] = ps.hardware_notes
                t["verification_cmd"] = ps.verification_cmd
                t["role_key"] = ps.role_key
        return parsed_specs, mods
    except Exception:
        return [], mods
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def parse_log_metadata(
    log_path: Path,
    orch_dir: Path,
    exit_markers: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Extract dispatch header and exit footer from orchestrator child logs (v5.0 & v5.1+ formats)."""
    stat = log_path.stat()
    size = stat.st_size
    mtime_ns = stat.st_mtime_ns
    try:
        resolved_log = str(log_path.resolve())
        resolved_orch = str(orch_dir.resolve())
    except OSError:
        resolved_log = str(log_path)
        resolved_orch = str(orch_dir)

    ts_name_match = re.match(r"^([A-Z0-9][A-Z0-9._-]+?)-\d{8}-\d{6}\.log$", log_path.name)
    fname_tid = ts_name_match.group(1) if ts_name_match else log_path.stem
    marker_sig = ""
    if exit_markers:
        relevant_markers: list[tuple[str, dict[str, Any]]] = []
        if fname_tid in exit_markers and isinstance(exit_markers[fname_tid], dict):
            relevant_markers.append((fname_tid, exit_markers[fname_tid]))
        else:
            for em_tid, em_val in exit_markers.items():
                if not isinstance(em_val, dict):
                    continue
                lf = str(em_val.get("log_file") or "")
                if lf and Path(lf).name == log_path.name:
                    relevant_markers.append((em_tid, em_val))
        if relevant_markers:
            parts = [
                (
                    f"{em_tid}:{em_val.get('run_id')}:{em_val.get('exit_code')}:{em_val.get('completed_utc')}:"
                    f"{em_val.get('output_truncated')}:{em_val.get('exit_reason')}:{em_val.get('stopped_by_user')}:"
                    f"{em_val.get('termination_reason')}"
                )
                for em_tid, em_val in relevant_markers
            ]
            marker_sig = "|".join(sorted(parts))

    cache_key = (resolved_log, resolved_orch)
    meta_cache = srv_attr("_LOG_META_CACHE", _LOG_META_LRU)
    with _LOG_META_CACHE_LOCK:
        hit, entry = _lru_touch_get(meta_cache, cache_key)
        cached_meta = (
            entry[2][1]
            if (
                hit
                and isinstance(entry, tuple)
                and len(entry) == 3
                and entry[0] == mtime_ns
                and entry[1] == size
                and isinstance(entry[2], tuple)
                and entry[2][0] == marker_sig
            )
            else None
        )
    if cached_meta is not None:
        return dict(cached_meta)

    head_text = ""
    tail_text = ""
    read_failed = False
    try:
        with log_path.open("rb") as f:
            head_text = f.read(8192).decode("utf-8", errors="replace")
            if size > 8192:
                f.seek(max(0, size - 32768))
                tail_text = f.read(32768).decode("utf-8", errors="replace")
            else:
                tail_text = head_text
    except Exception:
        read_failed = True

    def find_field(text: str, key: str) -> str | None:
        m = re.search(rf"^{re.escape(key)}:[ \t]*(.*)$", text, re.M)
        return m.group(1).strip() if m else None

    header = re.split(r"^={5,}\s*$", head_text, maxsplit=1, flags=re.M)[0]
    raw_ticket_id = find_field(header, "Ticket ID")
    ticket_id = raw_ticket_id or fname_tid

    dispatch_utc = find_field(header, "Dispatch UTC")
    raw_run_id = find_field(header, "Run ID")
    run_id = raw_run_id or log_path.stem
    attempt_str = find_field(header, "Attempt") or find_field(head_text, "Attempt")
    role_raw = find_field(header, "Role Profile") or find_field(head_text, "Role Profile") or ""
    runtime_raw = find_field(header, "Runtime") or find_field(head_text, "Runtime") or ""
    model_raw = find_field(header, "Model Route") or find_field(head_text, "Model Route") or ""
    branch = find_field(header, "Branch")
    worktree = find_field(header, "Worktree")
    base_sha = find_field(header, "Base SHA") or ""
    caused_by = (find_field(header, "Caused By") or find_field(header, "Parent ID")
                 or find_field(header, "Parent Ticket") or find_field(header, "Attached To") or "")
    supersedes_raw = find_field(header, "Supersedes") or ""
    supersedes = _parse_ticket_id_list(supersedes_raw, exclude=ticket_id)
    pid_str = find_field(header, "PID") or ""

    role = ""
    if role_raw:
        paren_m = re.search(r"\(([^)]+)\)", role_raw)
        if "/" in role_raw and paren_m:
            role = paren_m.group(1).strip()
        else:
            role = role_raw.split("(")[0].strip()

    runtime = ""
    provider = ""
    model = ""
    thinking = ""
    if runtime_raw:
        rm = RUNTIME_LINE_RE.match(runtime_raw.strip())
        if rm:
            runtime = rm.group("runtime") or ""
            meta_str = rm.group("meta") or ""
            pm = re.search(r"provider=([^,\s)]+)", meta_str)
            mm = re.search(r"model=([^,\s)]+)", meta_str)
            tm = re.search(r"thinking=([^,\s)]+)", meta_str)
            if pm:
                provider = pm.group(1)
            if mm:
                model = mm.group(1)
            if tm:
                thinking = tm.group(1)
    if not model and model_raw:
        prov_match = re.search(r"--provider\s+([^\s]+)", model_raw)
        if prov_match:
            provider = prov_match.group(1)
        model_match = re.search(r"--model\s+([^\s]+)", model_raw)
        model = model_match.group(1) if model_match else model_raw.split("(")[0].strip()
        think_match = re.search(r"--thinking\s+([^\s]+)", model_raw)
        if think_match:
            thinking = think_match.group(1)

    exit_code: int | None = None
    completed_utc: str | None = None

    footer_matches = list(EXIT_FOOTER_RE.finditer(tail_text))
    if footer_matches:
        last_m = footer_matches[-1]
        try:
            exit_code = int(last_m.group(1))
        except ValueError:
            exit_code = None
        completed_utc = last_m.group(2).strip()
    else:
        exit_code_str = find_field(tail_text, "Exit Code")
        completed_utc = find_field(tail_text, "Completed UTC")
        if exit_code_str is not None:
            try:
                exit_code = int(exit_code_str)
            except ValueError:
                exit_code = None

    marker_output_truncated = False
    marker_exit_reason = ""
    stopped_by_user = False
    termination_reason = ""
    if exit_markers and ticket_id in exit_markers:
        em = exit_markers[ticket_id]
        if em.get("run_id") == run_id or str(log_path) == str(em.get("log_file", "")):
            if exit_code is None and isinstance(em.get("exit_code"), int):
                exit_code = em["exit_code"]
            if not completed_utc and em.get("completed_utc"):
                completed_utc = str(em["completed_utc"])
            if em.get("output_truncated"):
                marker_output_truncated = True
            if em.get("exit_reason"):
                marker_exit_reason = str(em["exit_reason"])
            if em.get("stopped_by_user"):
                stopped_by_user = True
            if em.get("termination_reason"):
                termination_reason = str(em["termination_reason"])

    start_ts = parse_iso_utc(dispatch_utc)
    end_ts = parse_iso_utc(completed_utc)
    duration_sec = int(end_ts - start_ts) if (start_ts and end_ts and end_ts >= start_ts) else None
    output_truncated = bool(
        marker_output_truncated
        or OUTPUT_TRUNCATED_RE.search(head_text)
        or OUTPUT_TRUNCATED_RE.search(tail_text)
    )
    # Detect silent exit_code=0 agent executor failures (e.g. inline media budget exceeded with no report body).
    tail_non_header = tail_text
    if "===" in tail_non_header:
        parts_body = re.split(r"^={5,}\s*$", tail_non_header, maxsplit=1, flags=re.M)
        if len(parts_body) == 2:
            tail_non_header = parts_body[1]
    tail_without_footer = EXIT_FOOTER_RE.sub("", tail_non_header).strip()
    executor_error = bool(
        exit_code == 0
        and EXECUTOR_ERROR_RE.search(tail_without_footer)
        and len(tail_without_footer) < 2500
    )
    exit_reason = (
        marker_exit_reason
        or ("output_token_limit" if (output_truncated and exit_code != 0) else "")
        or ("executor_error" if executor_error else "")
        or termination_reason
        or ("stopped_by_user" if stopped_by_user else "")
    )
    is_dispatch_log = bool(
        "=== ORCHESTRATOR CHILD DISPATCH ===" in head_text
        or raw_ticket_id is not None
        or raw_run_id is not None
        or dispatch_utc is not None
        or bool(role_raw)
        or bool(footer_matches)
        or exit_code is not None
        or ts_name_match is not None
    )

    try:
        rel_log = log_path.relative_to(orch_dir).as_posix()
    except ValueError:
        rel_log = log_path.name

    result = {
        "ticket_id": ticket_id,
        "run_id": run_id,
        "attempt": attempt_str or "",
        "role": role,
        "runtime": runtime,
        "provider": provider,
        "model": model,
        "thinking": thinking,
        "branch": branch or "",
        "worktree": worktree or "",
        "base_sha": base_sha,
        "caused_by": caused_by,
        "downstream_owner": find_field(header, "Downstream Owner") or "",
        "supersedes": supersedes,
        "pid": int(pid_str) if re.fullmatch(r"[0-9]{1,10}", pid_str) else None,
        "dispatch_utc": dispatch_utc,
        "completed_utc": completed_utc,
        "duration_sec": duration_sec,
        "exit_code": exit_code,
        "output_truncated": output_truncated,
        "executor_error": executor_error,
        "exit_reason": exit_reason,
        "stopped_by_user": stopped_by_user,
        "termination_reason": termination_reason,
        "is_dispatch_log": is_dispatch_log,
        "size_bytes": size,
        "mtime": stat.st_mtime,
        "rel_path": rel_log,
    }
    if not read_failed:
        with _LOG_META_CACHE_LOCK:
            _lru_put(meta_cache, cache_key, (mtime_ns, size, (marker_sig, dict(result))), _LOG_META_CACHE_MAX)
    return result


def _read_git_status(root: str) -> tuple[int, list[dict[str, str]]] | None:
    # Large DrvFS + LFS indexes can take several seconds even when clean.
    # Background reads have their own bounded pool; snapshots only wait STATUS_WAIT_SEC.
    timeout = 30.0 if re.match(r"^/mnt/[a-z]/", root) else 3.0
    out = srv_attr("_command_output", _command_output)(["git", "--no-optional-locks", "-C", root, "status", "--short"], timeout=timeout)
    if out is None:
        return None
    lines = out.splitlines()
    if any(len(line) < 4 or line[2] != " " for line in lines):
        return None
    return len(lines), [{"status": line[:2].strip(), "path": line[3:].strip()} for line in lines[:80]]


def _git_history(root: str, ref: str, base_sha: str | None) -> tuple[list[dict[str, str]], int | None]:
    if not valid_git_ref(ref):
        return [], None
    if base_sha and not valid_git_ref(base_sha):
        base_sha = None
    out = srv_attr("_command_output", _command_output)(
        ["git", "-C", root, "log", "--format=%h|%s|%ci", "-n", "5", ref, "--"],
        timeout=3.0,
    )
    commits = []
    for line in (out or "").splitlines():
        sha, _, rest = line.partition("|")
        subject, sep, date = rest.rpartition("|")
        if not sha or not sep or not date:
            return [], None
        commits.append({"sha": sha, "subject": subject, "date": date})
    ahead = None
    if commits and base_sha:
        cnt = srv_attr("run_cmd", run_cmd)(
            ["git", "-C", root, "rev-list", "--count", f"{base_sha}..{ref}", "--"],
            timeout=3.0,
        ).strip()
        if cnt.isdecimal():
            ahead = int(cnt)
    return commits, ahead


def get_worktree_git_info(
    project_dir: Path | None,
    wt_path: Path | None,
    branch_name: str,
    base_sha: str | None = None,
    existing_branches: set[str] | None = None,
    *,
    tip_sha: str | None = None,
    status_future: Future | None = None,
    status_deadline: float = 0,
) -> dict[str, Any]:
    if wt_path is None and (project_dir is None or not is_git_repo(project_dir)
                            or (existing_branches is not None and branch_name not in existing_branches)):
        return {"exists": False, "worktree_status": "absent", "dirty_count": None, "ahead_count": None}

    root = str(wt_path or project_dir)
    safe_base = base_sha if (base_sha and valid_git_ref(base_sha)) else None
    if tip_sha and valid_git_ref(tip_sha):
        is_immutable_pair = bool(
            _FULL_GIT_SHA_RE.fullmatch(tip_sha)
            and (safe_base is None or _FULL_GIT_SHA_RE.fullmatch(safe_base))
        )
        if is_immutable_pair:
            imm_key = ("history", root, tip_sha, safe_base)
            hit, cached_hist = immutable_git_cache_get(imm_key)
            if hit:
                c_commits, ahead = cached_hist
                commits = [dict(c) for c in c_commits]
            else:
                commits, ahead = _git_history(root, tip_sha, safe_base)
                if commits and (safe_base is None or ahead is not None):
                    immutable_git_cache_set(imm_key, ([dict(c) for c in commits], ahead))
        else:
            # History is immutable for a fixed pair of object IDs. Never cache by branch name alone.
            commits, ahead = srv_attr("_snapshot_future", _snapshot_future)(
                ("history", root, tip_sha, safe_base), lambda: _git_history(root, tip_sha, safe_base), 30.0,
            ).result()
    else:
        target_ref = "HEAD" if wt_path else branch_name
        commits, ahead = _git_history(root, target_ref, safe_base) if valid_git_ref(target_ref) else ([], None)

    status = None
    if status_future is not None:
        try:
            status = status_future.result(timeout=max(0, status_deadline - srv_attr("time", time).monotonic()))
        except FutureTimeout:
            pass  # A later snapshot can consume the finished poll.
    elif wt_path is not None and wt_path.is_dir():
        status = srv_attr("_read_git_status", _read_git_status)(root)
    dirty_count, changes = status if status is not None else (None, [])
    return {
        "exists": True,
        "worktree_status": ("absent" if wt_path is None else "unknown" if status is None
                            else "dirty" if dirty_count else "clean"),
        "dirty_known": status is not None,
        "dirty_count": dirty_count,
        "changes": changes,
        "history_known": bool(commits),
        "commits": commits,
        "ahead_count": ahead,
    }


def get_live_processes(project_name: str) -> list[dict[str, Any]]:
    rows = _get_cached_ps_rows()
    procs: list[dict[str, Any]] = []
    role_tokens = (
        "implementer",
        "designer",
        "technical-artist",
        "character-artist",
        "art-reviewer",
        "code-reviewer",
        "art-auditor",
        "software-architect",
        "product-manager",
        "reviewer",
        "qa",
    )
    orch_cli_tokens = (
        "orchestrator/dispatch.py",
        "orchestrator/audit.py",
        "orchestrator/build_ticket_brief.py",
        "orchestrator/pipeline.py",
    )
    pipeline_tokens = (
        "sync_win_mirror.sh",
        "run_ue_steps.py",
        "run_playtests.py",
        "build_all_meshes.py",
        "pack_pbr_maps.py",
        "render_contact_sheets.py",
        "verify-all.sh",
        "run_gates.py",
    )

    my_pid = os.getpid()
    proj_low = project_name.lower()

    for row in rows:
        pid = int(row.get("pid") or 0)
        if pid <= 0 or pid == my_pid:
            continue
        args = str(row.get("args") or "")
        low = args.lower()
        kind = None
        if "subagent_watchdog.py" in low or "orchestrator/watchdog.py" in low or ("watchdog.py" in low and "run" in low):
            kind = "watchdog"
        elif any(tok in low for tok in orch_cli_tokens):
            kind = "orchestrator_cli"
        elif any(tok in low for tok in pipeline_tokens):
            kind = "pipeline_worker"
        elif "pi-profile" in low and any(r in low for r in role_tokens):
            kind = "subagent"
        elif "orchestrator child exit" in low or "__prompt_placeholder__" in low or (proj_low and proj_low in low and "agent-workflow-monitor" not in low):
            kind = "subagent_wrapper"
        elif (
            re.search(r"(^|/|\\)(agy|codex|pi|claude)(?:\.exe)?(\s|$)", low)
            or "pi-profile" in low
            or "agy acp" in low
        ):
            kind = "agent_runtime"

        if kind:
            short_cmd = args if len(args) <= 140 else args[:137] + "..."
            procs.append({
                "pid": pid,
                "ppid": int(row.get("ppid") or 0),
                "cpu": float(row.get("cpu") or 0.0),
                "mem": float(row.get("mem") or 0.0),
                "etime": str(row.get("etime") or ""),
                "tty": str(row.get("tty") or ""),
                "kind": kind,
                "cmd": short_cmd,
                "_full_cmd": args,
            })
    return procs


def evaluate_watchdog_health(orch_dir: Path, status_json: dict[str, Any], now: float) -> dict[str, Any]:
    """Evaluate watchdog liveness and heartbeat freshness matching watchdog v5.0/v5.1 rules."""
    def _safe_int(val: Any, default: int = 0) -> int:
        try:
            return int(val)
        except (TypeError, ValueError):
            return default

    state = str(status_json.get("state") or "OFFLINE")
    version = str(status_json.get("version") or "")
    interval_sec = max(1, _safe_int(status_json.get("interval_sec"), 30))
    updated_utc = status_json.get("updated_utc")
    updated_ts = parse_iso_utc(updated_utc)
    age_sec = int(max(0.0, now - updated_ts)) if updated_ts is not None else None

    status_pid = _safe_int(status_json.get("watchdog_pid"), 0)
    pid = status_pid
    pid_path = orch_dir / "watchdog.pid"
    if pid_path.is_file():
        try:
            parts = pid_path.read_text(encoding="utf-8", errors="replace").strip().split()
            if parts and parts[0].isdigit():
                file_pid = int(parts[0])
                # Prefer watchdog.pid unless it is dead while status.json reports a live watchdog PID.
                if srv_attr("pid_alive", pid_alive)(file_pid) or not (status_pid > 0 and srv_attr("pid_alive", pid_alive)(status_pid)):
                    pid = file_pid
        except OSError:
            pass

    alive = srv_attr("pid_alive", pid_alive)(pid) if pid > 0 else False
    stale_limit = 2 * max(1, interval_sec) + 5
    stale = bool(state == "RUNNING" and (age_sec is None or age_sec > stale_limit))
    healthy = bool(state == "RUNNING" and alive and not stale)

    reason = "healthy"
    if state != "RUNNING":
        reason = state.lower()
    elif not alive:
        reason = f"pid {pid} not alive"
    elif stale:
        reason = f"heartbeat stale ({age_sec}s > {stale_limit}s)"

    tick_ms = _safe_int(status_json.get("tick_ms"), 0)
    return {
        "healthy": healthy,
        "degraded": bool(
            state == "RUNNING"
            and (
                status_json.get("degraded")
                or status_json.get("fs_probe_ok") is False
                or tick_ms > interval_sec * 1000
            )
        ),
        "degraded_reasons": status_json.get("degraded_reasons") or [],
        "stale": stale,
        "pid_alive": alive,
        "pid": pid,
        "state": state,
        "version": version,
        "interval_sec": interval_sec,
        "age_sec": age_sec,
        "reason": reason,
        "win_probe_ok": status_json.get("win_probe_ok", True),
        "crash_dialogs": status_json.get("crash_dialogs") or [],
    }


def find_brief_file(orch_dir: Path, version: str, ticket_id: str, active_meta: dict[str, Any] | None) -> tuple[str | None, int]:
    """Locate compiled Ticket Context Packet markdown for a ticket."""
    candidates: list[Path] = []
    if active_meta and active_meta.get("brief_file"):
        candidates.append(Path(str(active_meta["brief_file"])))
    briefs_dir = orch_dir / version / "briefs"
    candidates.append(briefs_dir / f"{ticket_id}.md")
    if briefs_dir.is_dir():
        for p in sorted(briefs_dir.glob(f"{ticket_id}*.md")):
            candidates.append(p)

    orch_resolved = orch_dir.resolve()
    for p in candidates:
        if p.is_file():
            try:
                rel = p.resolve().relative_to(orch_resolved).as_posix()
                return rel, p.stat().st_size
            except Exception:
                continue
    return None, 0


_GATE_SECTION_SPLIT_RE = re.compile(r"(?m)^##\s+Gate:\s*")
GATE_SECTION_RE = re.compile(
    r"##\s+Gate:\s*(?P<name>[^\n]+)\n(?P<body>(?:(?!##\s+Gate:)[\s\S])*?)(?=\n##\s+Gate:|\Z)",
    re.MULTILINE,
)
GATE_DECISION_RE = re.compile(r"\*\*Decision:\*\*\s*\*\*(PASS|FAIL|BLOCKED)\*\*", re.IGNORECASE)
GATE_FINDINGS_RE = re.compile(
    r"\*\*Findings:\*\*\s*Critical=(\d+),\s*High=(\d+),\s*Medium=(\d+),\s*Low=(\d+)",
    re.IGNORECASE,
)
ARCH_STEP_GATES_RE = re.compile(
    r"\[ARCHITECT-STEP\]\s*GATES:\s*RA=(PASS|FAIL|BLOCKED)\s+SP=(PASS|FAIL|BLOCKED)(?:\s+findings=(\d+))?",
    re.IGNORECASE,
)
ARCH_STEP_COLD_RE = re.compile(
    r"\[ARCHITECT-STEP\]\s*COLD-REVIEW:\s*pass=(\d+)\s+status=([A-Z_-]+)(?:\s+findings=(\d+))?(?:\s+accepted=(\d+))?(?:\s+rejected=(\d+))?(?:\s+summary=(.+))?",
    re.IGNORECASE,
)
ARCH_STEP_APPROVED_RE = re.compile(
    r"\[ARCHITECT-STEP\]\s*(?:PUSHED|APPROVED):\s*pushed=(\w+)(?:\s+delegated_decisions=(\d+))?",
    re.IGNORECASE,
)
PM_STEP_GATES_RE = re.compile(
    r"\[PM-STEP\]\s*GATES:\s*PS=(PASS|FAIL|BLOCKED)\s+AI=(PASS|FAIL|BLOCKED)(?:\s+findings=(\d+))?",
    re.IGNORECASE,
)
PM_STEP_COLD_RE = re.compile(
    r"\[PM-STEP\]\s*COLD-REVIEW:\s*pass=(\d+)\s+status=([A-Z_-]+)(?:\s+findings=(\d+))?(?:\s+accepted=(\d+))?(?:\s+rejected=(\d+))?(?:\s+summary=(.+))?",
    re.IGNORECASE,
)
PM_STEP_HANDOFF_RE = re.compile(
    r"\[PM-STEP\]\s*(?:PUSHED|HANDOFF):\s*pushed=(\w+)",
    re.IGNORECASE,
)
SPEC_APPROVED_RE = re.compile(r"^\s*\*{0,2}Status\s*:?\*{0,2}\s*:?\s*Approved\b", re.IGNORECASE | re.MULTILINE)


def _read_latest_run_log_with_stat(
    orch_dir: Path,
    runs: list[dict[str, Any]],
    max_bytes: int = 262144,
) -> tuple[str, int, int, str]:
    """Read tail of latest run log with path-keyed LRU caching; returns ``(resolved_path, mtime_ns, size, text)``."""
    if not runs:
        return "", 0, 0, ""
    latest_rel = runs[-1].get("rel_path")
    if not latest_rel:
        return "", 0, 0, ""
    lp = orch_dir / latest_rel
    if not lp.is_file():
        return "", 0, 0, ""
    try:
        st = lp.stat()
        resolved_lp = str(lp.resolve())
        key = (resolved_lp, max_bytes)
        tail_cache = srv_attr("_LOG_TAIL_CACHE", _LOG_TAIL_LRU)
        with _LOG_TAIL_CACHE_LOCK:
            hit, entry = _lru_touch_get(tail_cache, key)
            if hit and isinstance(entry, tuple) and len(entry) == 3 and entry[0] == st.st_mtime_ns and entry[1] == st.st_size:
                return resolved_lp, st.st_mtime_ns, st.st_size, entry[2]
        with lp.open("rb") as fh:
            if st.st_size > max_bytes:
                fh.seek(st.st_size - max_bytes)
            text = fh.read().decode("utf-8", errors="replace")
        with _LOG_TAIL_CACHE_LOCK:
            _lru_put(tail_cache, key, (st.st_mtime_ns, st.st_size, text), _LOG_TAIL_CACHE_MAX)
        return resolved_lp, st.st_mtime_ns, st.st_size, text
    except OSError:
        return "", 0, 0, ""


def _read_latest_run_log(orch_dir: Path, runs: list[dict[str, Any]], max_bytes: int = 262144) -> str:
    return _read_latest_run_log_with_stat(orch_dir, runs, max_bytes=max_bytes)[3]


_KNOWN_GATE_NAMES_RE = (
    r"Requirements\s*(?:&|and)\s*Architecture|requirements-architecture|"
    r"Code\s+Quality(?:\s*(?:&|and)\s*Design)?|code-quality|"
    r"(?:Code\s+)?Correctness\s*(?:&|and)\s*Maintainability|correctness-maintainability|"
    r"Security\s*(?:&|and)\s*Privacy|security-privacy|"
    r"(?:Scoped\s+)?Art[- ]Quality|art-quality|"
    r"Art\s+Inventory|art-inventory|"
    r"Product\s+Spec|product-spec"
)
_GATE_SUMMARY_LINE_RE = re.compile(
    rf"^\s*(?:[-*•]\s*|\|\s*)?(?P<name>{_KNOWN_GATE_NAMES_RE})\s*(?::|\|)\s*(?P<decision>PASS|FAIL|BLOCKED)\b(?P<rest>.*)$",
    re.IGNORECASE,
)
_GATE_INLINE_SLUG_RE = re.compile(
    r"\b(?P<name>requirements-architecture|code-quality|correctness-maintainability|security-privacy|"
    r"art-quality|art-inventory|product-spec)\s+(?P<decision>PASS|FAIL|BLOCKED)\b(?:\s*\((?P<meta>[^)]*)\))?",
    re.IGNORECASE,
)
_GATE_ART_TALLY_RE = re.compile(
    r"(?:^|[\s|*-])(?:scoped\s+)?art[- ]quality\s*[:|—–-]\s*(\d+)\s+PASS\b[, /·|]+(\d+)\s+FAIL\b",
    re.IGNORECASE,
)
_GATE_FINDINGS_SHORT_RE = re.compile(
    r"(?:Critical|C)\s*=\s*(\d+)\s*,\s*(?:High|H)\s*=\s*(\d+)\s*,\s*(?:Medium|M)\s*=\s*(\d+)(?:\s*,\s*(?:Low|L)\s*=\s*(\d+))?",
    re.IGNORECASE,
)
_GATE_FINDINGS_SLASH_RE = re.compile(r"\|\s*(\d+)\s*/\s*(\d+)\s*/\s*(\d+)\s*/\s*(\d+)\s*(?:\||$)")
_GATE_CMD_SINGLE_RE = re.compile(
    r"run_gates\.py\s+(requirements-architecture|code-quality|correctness-maintainability|security-privacy|"
    r"art-quality|art-inventory|product-spec)(?:\s+--|\s*$)",
    re.IGNORECASE,
)
_GATE_PLAIN_DECISION_RE = re.compile(r"^\s*(?:[-*•]\s*)?Decision\s*:\s*(PASS|FAIL|BLOCKED)\b", re.IGNORECASE)


def _classify_gate_key(gname: str) -> str:
    low = gname.lower()
    if "requirement" in low or "architecture" in low:
        return "RA"
    if "security" in low or "privacy" in low:
        return "SP"
    if "art" in low and "quality" in low:
        return "AQ"
    if "art" in low and "inventory" in low:
        return "AI"
    if "product" in low and "spec" in low:
        return "PS"
    if "quality" in low and "art" not in low:
        return "CQ"
    if "correctness" in low or "maintainability" in low:
        return "RC"
    return gname[:12]


def _parse_gate_findings(text: str) -> dict[str, int] | None:
    m = _GATE_FINDINGS_SHORT_RE.search(text)
    if m:
        return {
            "critical": int(m.group(1)),
            "high": int(m.group(2)),
            "medium": int(m.group(3)),
            "low": int(m.group(4) or 0),
        }
    m = _GATE_FINDINGS_SLASH_RE.search(text)
    if m:
        return {
            "critical": int(m.group(1)),
            "high": int(m.group(2)),
            "medium": int(m.group(3)),
            "low": int(m.group(4)),
        }
    return None


def _record_gate_entry(
    gates_map: dict[str, dict[str, Any]],
    gname: str,
    decision: str,
    findings: dict[str, int] | None,
) -> None:
    key = _classify_gate_key(gname)
    dec = decision.upper()
    has_warnings = bool(dec == "PASS" and findings and findings.get("medium", 0) > 0)
    gates_map[key] = {
        "key": key,
        "name": gname,
        "decision": dec,
        "findings": findings,
        "has_warnings": has_warnings,
    }


def _extract_gate_results(log_text: str) -> tuple[dict[str, dict[str, Any]], int]:
    """Parse `## Gate: ...` blocks and structured gate summaries from `quality-gates/run_gates.py` output."""
    gates_map: dict[str, dict[str, Any]] = {}
    gate_runs = 0
    raw_keys: set[str] = set()

    # 1. Exact raw markdown `## Gate: ...` blocks (authoritative when present) via O(n) split.
    sections = _GATE_SECTION_SPLIT_RE.split(log_text)
    for chunk in sections[1:]:
        name_line, sep, body = chunk.partition("\n")
        if not sep:
            continue
        gname = name_line.strip()
        if not gname:
            continue
        dec_m = GATE_DECISION_RE.search(body)
        if not dec_m:
            continue
        decision = dec_m.group(1).upper()
        f_m = GATE_FINDINGS_RE.search(body)
        findings = (
            {
                "critical": int(f_m.group(1)),
                "high": int(f_m.group(2)),
                "medium": int(f_m.group(3)),
                "low": int(f_m.group(4)),
            }
            if f_m
            else _parse_gate_findings(body)
        )
        key = _classify_gate_key(gname)
        _record_gate_entry(gates_map, gname, decision, findings)
        raw_keys.add(key)
        gate_runs += 1

    # 2. Structured completion-report summaries (tables, bullets, inline slug verdicts, single-gate command blocks).
    lines = log_text.splitlines()
    pending_cmd_gate: tuple[str, int] | None = None
    for idx, raw_line in enumerate(lines):
        line = raw_line.replace("**", "").replace("`", "")
        stripped = line.strip()

        cmd_m = _GATE_CMD_SINGLE_RE.search(line)
        if cmd_m:
            pending_cmd_gate = (cmd_m.group(1).strip(), idx)
            continue
        if pending_cmd_gate is not None:
            cmd_name, cmd_idx = pending_cmd_gate
            if idx - cmd_idx > 14 or stripped.startswith("## ") or "run_gates.py" in line:
                pending_cmd_gate = None
            else:
                dec_m = _GATE_PLAIN_DECISION_RE.match(line)
                if dec_m:
                    key = _classify_gate_key(cmd_name)
                    if key not in raw_keys:
                        lookahead = "\n".join(
                            l.replace("**", "").replace("`", "") for l in lines[idx : min(len(lines), idx + 4)]
                        )
                        _record_gate_entry(gates_map, cmd_name, dec_m.group(1), _parse_gate_findings(lookahead))
                        gate_runs += 1
                    pending_cmd_gate = None
                    continue

        art_m = _GATE_ART_TALLY_RE.search(line)
        if art_m and "AQ" not in raw_keys:
            pass_n, fail_n = int(art_m.group(1)), int(art_m.group(2))
            if pass_n > 0 or fail_n > 0:
                _record_gate_entry(gates_map, "Art Quality", "FAIL" if fail_n else "PASS", None)
                gate_runs += 1

        sum_m = _GATE_SUMMARY_LINE_RE.match(line)
        if sum_m:
            gname = sum_m.group("name").strip()
            key = _classify_gate_key(gname)
            if key not in raw_keys:
                rest = sum_m.group("rest") or ""
                findings = _parse_gate_findings(rest)
                if findings is None and idx + 1 < len(lines):
                    nxt = lines[idx + 1].replace("**", "").replace("`", "")
                    if not _GATE_SUMMARY_LINE_RE.match(nxt):
                        findings = _parse_gate_findings(nxt)
                _record_gate_entry(gates_map, gname, sum_m.group("decision"), findings)
                gate_runs += 1
            continue

        for slug_m in _GATE_INLINE_SLUG_RE.finditer(line):
            gname = slug_m.group("name").strip()
            key = _classify_gate_key(gname)
            if key not in raw_keys:
                meta = slug_m.group("meta") or ""
                _record_gate_entry(gates_map, gname, slug_m.group("decision"), _parse_gate_findings(meta))
                gate_runs += 1

    return gates_map, gate_runs


def _extract_gate_results_cached(
    log_path: str,
    mtime_ns: int,
    size: int,
    log_text: str,
) -> tuple[dict[str, dict[str, Any]], int]:
    """LRU-cached wrapper around `_extract_gate_results` for file-backed logs."""
    if not log_path or not log_text:
        return _extract_gate_results(log_text)
    key = (log_path, mtime_ns, size)
    with _GATE_RESULTS_CACHE_LOCK:
        hit, cached = _lru_touch_get(_GATE_RESULTS_CACHE, key)
    if hit:
        c_map, c_runs = cached
        return {k: dict(v) for k, v in c_map.items()}, c_runs
    gates_map, gate_runs = _extract_gate_results(log_text)
    stored = ({k: dict(v) for k, v in gates_map.items()}, gate_runs)
    with _GATE_RESULTS_CACHE_LOCK:
        _lru_put(_GATE_RESULTS_CACHE, key, stored, _GATE_RESULTS_CACHE_MAX)
    return gates_map, gate_runs


_TICKET_CHECK_ID = r"(?:T-CORE|T-ENG|T-TOOL|LINT-ART|PT|TEST|QA|CHK)-\d+"
_TICKET_CHECK_ID_RE = re.compile(_TICKET_CHECK_ID, re.I)
_TICKET_UNITTEST_MULTILINE_RE = re.compile(r"^Ran [1-9]\d* tests?[^\n]*\r?\n\s*(OK|FAILED)\b", re.M)
_TICKET_SOURCES_OK_RE = re.compile(r"\bSOURCES_OK\b")
_TICKET_LAYOUT_CHECK_OK_RE = re.compile(r"\bLAYOUT_CHECK_OK\b")
_TICKET_TALLY_RE = re.compile(r"\b(\d+)\s+PASS\b[, /·|]+(\d+)\s+FAIL\b(?:[, /·|]+(\d+)\s+SKIP\b)?", re.I)
_TICKET_TALLY_SCOPE_RE = re.compile(r"\b(full|scoped)\b[^;]*\blint", re.I)
_TICKET_DIGITS_RE = re.compile(r"\d+")
_TICKET_SCOPED_WORD_RE = re.compile(r"\bscoped\b", re.I)
_TICKET_SCOPED_PAREN_RE = re.compile(r"\s*\(scoped\b", re.I)
_TICKET_SUITE_ARG_RE = re.compile(r"--suite\s+(\w+)", re.I)
_TICKET_PYTEST_LINE_RE = re.compile(r"[= ]*((?:\d+ (?:passed|failed|errors?|skipped)[, ]*)+)in [\d.]+s[= ]*")
_TICKET_PYTEST_FAIL_RE = re.compile(r"[1-9]\d* (?:failed|error)")
_TICKET_PYTEST_PASS_RE = re.compile(r"[1-9]\d* passed")
_TICKET_VERIFY_RUNNING_RE = re.compile(r"verify-all\.sh|unittest|pytest|lint_art\.py|render checkpoint|UnrealEditor-Cmd", re.I)
_TICKET_REPORT_HEADER_RE = re.compile(r"##\s*Completion\s+Report|Verification\s+Results", re.I)
_TICKET_CHECK_RANGE = re.compile(
    r"\b(?P<prefix>T-CORE|T-ENG|T-TOOL|LINT-ART|PT|TEST|QA|CHK)-(?P<start>\d+)\s*[–—-]\s*"
    r"(?:(?P=prefix)-)?(?P<end>\d+)\b(?:\))?[ :|=–—-]+(?P<result>PASS(?:ED)?|FAIL(?:ED)?|BLOCKED)\b",
    re.I,
)
_TICKET_RESULT = re.compile(
    rf"\b(?P<name>{_TICKET_CHECK_ID}|(?:full|scoped)[ -]+(?:art[- ]?)?lint(?:_art\.py)?|"
    r"(?:render|blender\s+cpu|intermediate(?:\s+render)?|cycles|rhi|ue5)\s+checkpoints?|"
    r"verify-all\.sh|pytest|unittest)\b(?:\))?[ :|=–—-]+(?P<result>PASS(?:ED)?|FAIL(?:ED)?|BLOCKED|SKIP(?:PED)?)\b",
    re.I,
)
_TICKET_SUBTEST_RESULT = re.compile(
    rf"^\s*\|\s*(?P<name>{_TICKET_CHECK_ID})\s+(?P<sub>[A-Za-z][A-Za-z0-9_.-]*(?:\s+[A-Za-z][A-Za-z0-9_.-]*)?)\s*\|\s*"
    r"(?P<result>PASS(?:ED)?|FAIL(?:ED)?|BLOCKED|SKIP(?:PED)?)\b",
    re.I,
)
_TICKET_PREFIX_RESULT = re.compile(
    rf"(?:\[(?P<bv>PASS(?:ED)?|FAIL(?:ED)?|BLOCKED|SKIP(?:PED)?)\]|"
    rf"(?:^|\|\s*)(?P<pv>PASS(?:ED)?|FAIL(?:ED)?|BLOCKED|SKIP(?:PED)?))\s+(?P<name>{_TICKET_CHECK_ID})\b",
    re.I,
)
_TICKET_VERIFY_ALL_TABLE = re.compile(
    r"verify-all\.sh\b(?P<args>[^|\n]*)\|\s*(?P<result>PASS(?:ED)?|FAIL(?:ED)?|BLOCKED)\b",
    re.I,
)
_TICKET_UE_AUTO_TABLE = re.compile(
    r"(?:UnrealEditor-Cmd(?:\.exe)?|Automation\s+RunTests|[A-Za-z0-9_]+Game\.(?:Runtime|UI|VfxAssets|Core))\b"
    r"[^|\n]*\|\s*(?P<result>PASS(?:ED)?|FAIL(?:ED)?|BLOCKED)\b",
    re.I,
)
_TICKET_UNDERSCORE_CHECK = re.compile(
    r"\b(?P<prefix>T_CORE|T_ENG|T_TOOL)_(?P<num>\d+)(?:_[A-Za-z0-9]+)?\b"
    r"(?:\))?[ :|=–—-]+(?P<result>PASS(?:ED)?|FAIL(?:ED)?|BLOCKED|SKIP(?:PED)?)\b",
    re.I,
)
_REMEDIATION_TICKET_RE = re.compile(r"^(?:REM\d*|QG-FIX|CR-FIX)-", re.I)
_TICKET_RENDER_INSPECTED = re.compile(
    r"\binspected\b[^\n]*(?:contact\s+sheets?|cycles(?:\s+oidn)?\s+(?:sheets?|renders?)|"
    r"oidn\s+(?:sheets?|views?|street\s+contact\s+sheets?)|movierenderpipeline\s+frames?|"
    r"rhi\s+tiles?|ART-\d+[^\n]*\.png)[^\n]*\blocked\b[^\n]*\bboards?\b",
    re.I,
)
_TICKET_UNITTEST_SINGLE = re.compile(
    r"\bRan\s+[1-9]\d*\s+tests?\s+in\s+[\d.]+s\s*[—–-]+\s*(OK|FAILED)\b",
    re.I,
)
_TICKET_TEST_FUNC_ID = re.compile(
    r"\btest_(t_core|t_eng|t_tool|lint_art|pt|test|qa|chk)_(\d+)(?:_|\b)",
    re.I,
)
_LINT_ART_ALL_PASS_RE = re.compile(
    r"\b(?:post-import|full)\s+lint\s*:\s*12\s+PASS\b[, /·|]+0\s+FAIL\b",
    re.I,
)
_LINT_ART_SKIP_LIST_RE = re.compile(
    r"\bLINT-ART\s*:\s*(\d+)\s+PASS\b[, /·|]+0\s+FAIL\b[, /·|]+(\d+)\s+SKIP\s*\(([0-9,\s]+)\)",
    re.I,
)


def _norm_verdict(verdict: str) -> str:
    return {"PASSED": "PASS", "FAILED": "FAIL", "SKIPPED": "SKIP"}.get(verdict.upper(), verdict.upper())


def _ticket_verification(log: str, checks: list[str], art: bool) -> tuple[str, str, str]:
    """Report only observed results. Scoped lint never clears an outstanding full run."""
    results: dict[str, str] = {}
    required = {str(c).upper() for c in checks if _TICKET_CHECK_ID_RE.fullmatch(str(c))}
    if art:
        required.add("Render checkpoint")
    log = _TICKET_UNITTEST_MULTILINE_RE.sub(
        lambda m: "unittest PASS" if m[1] == "OK" else "unittest FAIL",
        log,
    )
    has_sources_ok = False
    has_layout_check_ok = False
    for line in log.splitlines():
        line = line.replace("**", "").replace("`", "")
        if _TICKET_SOURCES_OK_RE.search(line):
            has_sources_ok = True
        if _TICKET_LAYOUT_CHECK_OK_RE.search(line):
            has_layout_check_ok = True

        # Single-line unittest summary (e.g. "Ran 4 tests in 2.175s — OK (test_t_tool_04_..., test_t_tool_08_...)")
        ut_single = _TICKET_UNITTEST_SINGLE.search(line)
        if ut_single:
            ut_verdict = "PASS" if ut_single.group(1).upper() == "OK" else "FAIL"
            results["unittest"] = ut_verdict
            for fm in _TICKET_TEST_FUNC_ID.finditer(line):
                cid = f"{fm.group(1).upper().replace('_', '-')}-{fm.group(2)}"
                if results.get(cid) != "FAIL":
                    results[cid] = ut_verdict

        # A tally is one outcome, not a PASS followed by an unrelated FAIL.
        tally = _TICKET_TALLY_RE.search(line)
        if tally:
            prefix = line[:tally.start()]
            scope = _TICKET_TALLY_SCOPE_RE.search(prefix)
            name = f"{scope[1].title()} lint" if scope else "Check tally"
            results[name] = "FAIL" if int(tally[2]) else ("SKIP" if int(tally[3] or 0) or not int(tally[1]) else "PASS")
            if int(tally[2]) and name == "Check tally":
                # A later, unlabeled success cannot establish the same scope.
                results["Unresolved failures"] = "FAIL"

        # Full 12/12 post-import lint PASS or explicit LINT-ART pass/skip breakdown
        if _LINT_ART_ALL_PASS_RE.search(line):
            for cid in sorted(required):
                if cid.startswith("LINT-ART-") and results.get(cid) != "FAIL":
                    results[cid] = "PASS"
        skip_m = _LINT_ART_SKIP_LIST_RE.search(line)
        if skip_m:
            pass_n, skip_n = int(skip_m.group(1)), int(skip_m.group(2))
            skipped_nums = {int(n) for n in _TICKET_DIGITS_RE.findall(skip_m.group(3))}
            if pass_n + skip_n == 12 and len(skipped_nums) == skip_n:
                for cid in sorted(required):
                    if cid.startswith("LINT-ART-"):
                        num = int(cid.rsplit("-", 1)[1])
                        if num not in skipped_nums and results.get(cid) != "FAIL":
                            results[cid] = "PASS"

        # Explicit check-ID ranges (e.g. "T-CORE-01–T-CORE-19 PASS", "| LINT-ART-01–12 | PASS")
        for rm in _TICKET_CHECK_RANGE.finditer(line):
            prefix = rm.group("prefix").upper()
            s_str, e_str = rm.group("start"), rm.group("end")
            s_num, e_num = int(s_str), int(e_str)
            verdict = _norm_verdict(rm.group("result"))
            if 0 <= e_num - s_num <= 30:
                width = max(len(s_str), len(e_str))
                matched_req = False
                for n in range(s_num, e_num + 1):
                    cid = f"{prefix}-{n:0{width}d}"
                    if cid in required:
                        matched_req = True
                        if results.get(cid) != "FAIL":
                            results[cid] = verdict
                if not matched_req:
                    results[f"{prefix}-{s_str}–{e_str}"] = verdict

        # Prefix verdict format ("[PASS] LINT-ART-05:", "[FAIL] LINT-ART-12:", "PASS LINT-ART-01 ...")
        for pm in _TICKET_PREFIX_RESULT.finditer(line):
            verdict = _norm_verdict(pm.group("bv") or pm.group("pv") or "")
            name = pm.group("name").upper()
            if name.startswith("LINT-ART-"):
                qualifier = line[:pm.start()].rsplit(";", 1)[-1]
                if _TICKET_SCOPED_WORD_RE.search(qualifier) or _TICKET_SCOPED_PAREN_RE.match(line[pm.end():]):
                    name = "Scoped " + name
            if verdict == "FAIL" or results.get(name) != "FAIL":
                results[name] = verdict

        # Table rows with subtest suffix (e.g. "| T-ENG-16 NativeBuilder | PASS |")
        sub_m = _TICKET_SUBTEST_RESULT.match(line)
        if sub_m:
            name = sub_m.group("name").upper()
            sub_label = sub_m.group("sub").strip()
            verdict = _norm_verdict(sub_m.group("result"))
            if name.startswith("LINT-ART-") and _TICKET_SCOPED_WORD_RE.search(sub_label):
                name = "Scoped " + name
            if verdict == "FAIL" or results.get(name) != "FAIL":
                results[name] = verdict

        # verify-all.sh / UE automation command rows in markdown tables
        va_m = _TICKET_VERIFY_ALL_TABLE.search(line)
        if va_m:
            suite_m = _TICKET_SUITE_ARG_RE.search(va_m.group("args") or "")
            vname = f"verify-all.sh ({suite_m.group(1).lower()})" if suite_m else "verify-all.sh"
            results[vname] = _norm_verdict(va_m.group("result"))
        else:
            ue_m = _TICKET_UE_AUTO_TABLE.search(line)
            if ue_m:
                ue_verdict = _norm_verdict(ue_m.group("result"))
                if ue_verdict == "FAIL" or results.get("UE automation") != "FAIL":
                    results["UE automation"] = ue_verdict

        # Underscore UE automation check IDs (e.g. "T_ENG_30_SavedGpuVfxAudit | PASS")
        for um in _TICKET_UNDERSCORE_CHECK.finditer(line):
            cid = f"{um.group('prefix').upper().replace('_', '-')}-{um.group('num')}"
            u_verdict = _norm_verdict(um.group("result"))
            if u_verdict == "FAIL" or results.get(cid) != "FAIL":
                results[cid] = u_verdict

        # Suffix verdict format (existing)
        for m in _TICKET_RESULT.finditer(line):
            name, verdict = m["name"].lower(), _norm_verdict(m["result"])
            if name.startswith(("full", "scoped")):
                name = "Full lint" if name.startswith("full") else "Scoped lint"
            elif "checkpoint" in name:
                name = "Render checkpoint"
            elif _TICKET_CHECK_ID_RE.fullmatch(name):
                name = name.upper()
                if name.startswith("LINT-ART-"):
                    qualifier = line[:m.start()].rsplit(";", 1)[-1]
                    if _TICKET_SCOPED_WORD_RE.search(qualifier) or _TICKET_SCOPED_PAREN_RE.match(line[m.end():]):
                        name = "Scoped " + name
            results[name] = verdict

        # Art intermediate render checkpoint inspection against locked boards
        if art and _TICKET_RENDER_INSPECTED.search(line):
            if results.get("Render checkpoint") not in ("FAIL", "BLOCKED"):
                results["Render checkpoint"] = "PASS"

        tests = _TICKET_PYTEST_LINE_RE.fullmatch(line)
        if tests:
            results["pytest"] = "FAIL" if _TICKET_PYTEST_FAIL_RE.search(tests[1]) else (
                "PASS" if _TICKET_PYTEST_PASS_RE.search(tests[1]) else "SKIP"
            )

    if has_sources_ok and has_layout_check_ok and "T-TOOL-08" in required and results.get("T-TOOL-08") != "FAIL":
        results["T-TOOL-08"] = "PASS"

    if any(k.startswith("Scoped ") for k in results):
        required.add("Full lint")
    missing = required - results.keys()
    failed = any(v in ("FAIL", "BLOCKED") for v in results.values())
    has_concrete_pass = any(
        v == "PASS" for k, v in results.items() if k not in {"Render checkpoint", "Check tally"}
    )
    blocking_skip = any(
        v == "SKIP" and (k in required or not (required and not missing and has_concrete_pass))
        for k, v in results.items()
    )
    partial = bool(missing) or blocking_skip or not has_concrete_pass
    status = "failed" if failed else ("unknown" if partial else "completed")
    parts = [f"{k}: {v}" for k, v in results.items()]
    if missing:
        parts.append("Unknown: " + ", ".join(sorted(missing)))
    elif status == "unknown":
        parts.append("Checks unknown")
    return status, " · ".join(parts), results.get("Render checkpoint", "Unknown" if art else "N/A")


def _ticket_verification_cached(
    log_path: str,
    mtime_ns: int,
    size: int,
    log: str,
    checks: list[str],
    art: bool,
) -> tuple[str, str, str]:
    """LRU-cached wrapper around `_ticket_verification` keyed by `(log_path, mtime_ns, size, checks_tuple, art_bool)`."""
    if not log_path or not log:
        return _ticket_verification(log, checks, art)
    key = (log_path, mtime_ns, size, tuple(str(c) for c in checks), bool(art))
    with _TICKET_VERIF_CACHE_LOCK:
        hit, cached = _lru_touch_get(_TICKET_VERIF_CACHE, key)
    if hit:
        return cached
    res = _ticket_verification(log, checks, art)
    with _TICKET_VERIF_CACHE_LOCK:
        _lru_put(_TICKET_VERIF_CACHE, key, res, _TICKET_VERIF_CACHE_MAX)
    return res


def parse_ticket_substeps(
    orch_dir: Path,
    node: dict[str, Any],
) -> dict[str, Any]:
    """Extract live Context, Authoring, Verification, Shift-Left Gates, and Merge sub-steps for an ARCH-NNN ticket."""
    st = node["status"]
    runs = node.get("runs") or []
    git = node.get("git") or {}
    latest = runs[-1] if runs else {}
    current_id = (node.get("active_meta") or {}).get("run_id") or (node.get("live") or {}).get("run_id")
    stale = (current_id and latest.get("run_id") != current_id) or (st == "running" and latest.get("exit_code") is not None)
    if stale:
        log_key, log_mtime_ns, log_size, log_text = "", 0, 0, ""
    else:
        log_key, log_mtime_ns, log_size, log_text = _read_latest_run_log_with_stat(orch_dir, runs)
    role_key = node.get("role_key") or ""
    terminal = st in ("completed", "merged", "failed")

    # 1. Context & Worktree
    has_brief = bool(node.get("brief_rel_path"))
    has_wt = bool(git.get("exists"))
    if has_brief or has_wt or runs:
        ctx_st = "completed"
        ctx_det = "Packet + WT" if (has_brief and has_wt) else ("Packet ready" if has_brief else "Worktree ready")
    else:
        ctx_st = "pending"
        ctx_det = "Queued"

    # 2. Authoring & Commits
    ahead = git.get("ahead_count")
    dirty = git.get("dirty_count")
    if ahead and st in ("completed", "merged"):
        auth_st = "completed"
        auth_det = f"{ahead} commit{'s' if ahead != 1 else ''}"
    elif st == "running":
        auth_st = "running"
        auth_det = f"{dirty} edited" if dirty else (f"{ahead} committed" if ahead else "Authoring...")
    elif st == "failed":
        auth_st = "failed"
        auth_det = " / ".join(detail for detail in (
            f"{dirty} dirty" if dirty else "", f"{ahead} commits" if ahead else "",
        ) if detail) or "Failed"
    elif st == "completed" and ahead is None:
        auth_st = "pending"
        auth_det = "Git history unknown"
    elif st in ("completed", "merged"):
        auth_st = "completed"
        auth_det = "Committed"
    else:
        auth_st = "pending"
        auth_det = "Not started"

    # 3. Focused Verification & Intermediate Render Checkpoints
    is_art_role = role_key in ("technical-artist", "character-artist", "designer")
    is_remediation = bool(_REMEDIATION_TICKET_RE.match(str(node.get("id") or "")))
    ver_st, ver_det, render_result = _ticket_verification_cached(
        log_key,
        log_mtime_ns,
        log_size,
        log_text,
        node.get("checks") or [],
        is_art_role and not is_remediation,
    )
    if not terminal and ver_st == "unknown":
        ver_st = "pending"
        if st == "running" and _TICKET_VERIFY_RUNNING_RE.search(log_text):
            ver_st = "running"

    # 4. Shift-Left Deterministic Quality Gates (CQ / RC / SP)
    gates_map, gate_runs = _extract_gate_results_cached(log_key, log_mtime_ns, log_size, log_text)
    gates_map = {k: g for k, g in gates_map.items() if k in {"CQ", "RC", "SP", "AQ"}}
    if gates_map:
        g_st = "completed" if all(g["decision"] == "PASS" for g in gates_map.values()) else "failed"
        parts: list[str] = []
        for k, g in gates_map.items():
            med = int((g.get("findings") or {}).get("medium", 0) or 0)
            if g["decision"] == "PASS" and med > 0:
                parts.append(f"{k}: PASS ({med} MED)")
            else:
                parts.append(f"{k}: {g['decision']}")
        g_det = " · ".join(parts)
    elif "run_gates.py" in log_text and st == "running":
        g_st = "running"
        g_det = "Running CQ/RC/SP..."
    elif terminal:
        g_st = "unknown"
        g_det = "Shift-left unknown"
    else:
        g_st = "pending"
        g_det = "CQ · RC · SP"

    if node.get("reverification") and st == "merged":
        ver_st = g_st = "completed"
        ver_det = g_det = f"Reverified PASS · {node['reverification']}"
        if is_art_role:
            render_result = "PASS"

    # 5. Audit & Merge to vX.Y.Z-impl
    has_report = bool(_TICKET_REPORT_HEADER_RE.search(log_text))
    if st == "merged":
        m_st = "completed"
        m_det = "Merged"
    elif st == "completed" and (ahead is None or git.get("worktree_status") == "unknown" or git.get("merge_known") is False):
        m_st = "pending"
        m_det = "Git status unknown"
    elif st == "completed" and dirty:
        m_st = "pending"
        m_det = "Uncommitted changes"
    elif st == "completed":
        m_st = "running" if not has_report else "completed"
        m_det = "Ready to merge"
    elif st == "failed":
        m_st = "failed"
        m_det = "Audit blocked"
    else:
        m_st = "pending"
        m_det = "Pending merge"

    substeps = [
        {"id": "author", "label": "Authoring", "status": auth_st, "detail": auth_det},
        {"id": "verify", "label": "Verification", "status": ver_st, "detail": ver_det},
        {"id": "gates", "label": "Shift-Left Gates", "status": g_st, "detail": g_det},
        {"id": "merge", "label": "Audit & Merge", "status": m_st, "detail": m_det},
    ]
    metrics = [
        {"label": "Context Packet", "value": ctx_det},
        {"label": "Shift-Left Runs", "value": str(gate_runs) if gate_runs else "0"},
        {"label": "Render Checkpoint", "value": render_result},
        {"label": "Completion Report", "value": "Present" if has_report else "Pending"},
    ]
    return {
        "title": f"{node['id']} Gate & Verification Breakdown",
        "substeps": substeps,
        "gates": list(gates_map.values()),
        "metrics": metrics,
        "notes": [f"{s['label']}: {s['detail']}" for s in substeps if s["id"] in ("verify", "gates") and s["status"] in ("unknown", "failed")],
    }


_TICKET_ID_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_REMEDIATION_WAVE_RE = re.compile(r"^((?:REM\d+|QG-FIX|CR-FIX))-", re.IGNORECASE)


def _parse_ticket_id_list(raw: Any, exclude: str = "") -> list[str]:
    """Parse a comma/whitespace-separated ticket ID list into unique normalized IDs."""
    items: list[str] = []
    if isinstance(raw, (list, tuple, set)):
        tokens = [str(v or "").strip() for v in raw]
    elif isinstance(raw, str):
        tokens = [tok.strip("` \t\r\n") for tok in re.split(r"[,;\s]+", raw) if tok.strip()]
    else:
        tokens = []
    excl = str(exclude or "").strip()
    seen: set[str] = set()
    for tok in tokens:
        if not tok or tok == excl or tok in seen:
            continue
        if _TICKET_ID_TOKEN_RE.fullmatch(tok):
            seen.add(tok)
            items.append(tok)
    return items


def _filter_superseded_remediation_tickets(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    node_status_map: dict[str, str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Remove superseded dynamic remediation tickets from the active board while preserving history.

    A dynamic remediation ticket is considered superseded when it is not running/merged/completed and:
    1. Another ticket explicitly declares it via `Supersedes:` (dispatch header or active_meta.supersedes), OR
    2. It is a failed, non-live remediation ticket whose worktree is absent and a later merged remediation
       ticket in the same wave shares its (role_key, caused_by, downstream_owner, base_sha).
    """
    ticket_nodes = [n for n in nodes if n.get("kind") == "ticket" and n.get("id")]
    by_id = {str(n["id"]): n for n in ticket_nodes}

    explicit_replacers: dict[str, list[str]] = {}
    for n in ticket_nodes:
        rid = str(n["id"])
        # A failed/blocked replacer must not hide an earlier failed ticket (also prevents mutual cycles).
        if n.get("status") not in ("running", "merged", "completed"):
            continue
        declared: list[str] = []
        act = n.get("active_meta") or {}
        if isinstance(act, dict):
            declared.extend(_parse_ticket_id_list(act.get("supersedes"), exclude=rid))
        declared.extend(_parse_ticket_id_list(n.get("supersedes"), exclude=rid))
        for r in (n.get("runs") or []):
            if isinstance(r, dict):
                declared.extend(_parse_ticket_id_list(r.get("supersedes"), exclude=rid))
        for target_id in dict.fromkeys(declared):
            if target_id in by_id:
                explicit_replacers.setdefault(target_id, []).append(rid)

    def _latest_run_meta(node: dict[str, Any]) -> dict[str, Any]:
        runs = node.get("runs") or []
        last = runs[-1] if runs and isinstance(runs[-1], dict) else {}
        caused = str(last.get("caused_by") or node.get("attached_to") or node.get("parent_id") or "").strip()
        downstream = str(last.get("downstream_owner") or node.get("downstream_owner") or "").strip()
        base_sha = str(last.get("base_sha") or "").strip()
        dispatch_utc = str(last.get("dispatch_utc") or "").strip()
        completed_utc = str(last.get("completed_utc") or "").strip()
        return {
            "caused_by": caused,
            "downstream_owner": downstream,
            "base_sha": base_sha,
            "dispatch_utc": dispatch_utc,
            "completed_utc": completed_utc,
            "exit_code": last.get("exit_code"),
            "rel_path": str(last.get("rel_path") or ""),
        }

    superseded_map: dict[str, dict[str, Any]] = {}
    for n in ticket_nodes:
        tid = str(n["id"])
        if not _REMEDIATION_TICKET_RE.match(tid):
            continue
        if n.get("status") in ("running", "merged", "completed"):
            continue
        meta = _latest_run_meta(n)

        replacers = explicit_replacers.get(tid) or []
        reason = "explicit_supersedes" if replacers else ""

        if not replacers and n.get("status") == "failed" and not n.get("live"):
            git_info = n.get("git") or {}
            wt_absent = (git_info.get("worktree_status") == "absent") or not n.get("worktree")
            wave_m = _REMEDIATION_WAVE_RE.match(tid)
            role_key = str(n.get("role_key") or "").strip()
            if (
                wt_absent
                and wave_m
                and role_key
                and meta["caused_by"]
                and meta["downstream_owner"]
                and meta["base_sha"]
            ):
                wave_prefix = wave_m.group(1).upper() + "-"
                inferred: list[str] = []
                for cand in ticket_nodes:
                    cid = str(cand["id"])
                    if cid == tid or not cid.upper().startswith(wave_prefix):
                        continue
                    if cand.get("status") not in ("merged", "completed"):
                        continue
                    if str(cand.get("role_key") or "").strip() != role_key:
                        continue
                    cmeta = _latest_run_meta(cand)
                    if (
                        cmeta["caused_by"] == meta["caused_by"]
                        and cmeta["downstream_owner"] == meta["downstream_owner"]
                        and cmeta["base_sha"] == meta["base_sha"]
                        and (not meta["dispatch_utc"] or not cmeta["dispatch_utc"] or cmeta["dispatch_utc"] >= meta["dispatch_utc"])
                    ):
                        inferred.append(cid)
                if inferred:
                    replacers = inferred
                    reason = "inferred_split_merged"

        if replacers:
            superseded_map[tid] = {
                "id": tid,
                "superseded_by": replacers,
                "reason": reason,
                "status": str(n.get("status") or ""),
                "role_key": str(n.get("role_key") or ""),
                "caused_by": meta["caused_by"],
                "downstream_owner": meta["downstream_owner"],
                "exit_code": meta["exit_code"],
                "completed_utc": meta["completed_utc"] or meta["dispatch_utc"],
                "rel_path": meta["rel_path"],
            }

    if not superseded_map:
        return nodes, edges, []

    superseded_ids = set(superseded_map.keys())
    for sid in superseded_ids:
        node_status_map.pop(sid, None)
    filtered_nodes = [n for n in nodes if str(n.get("id") or "") not in superseded_ids]
    filtered_edges = [
        e for e in edges
        if str(e.get("from") or "") not in superseded_ids and str(e.get("to") or "") not in superseded_ids
    ]
    return filtered_nodes, filtered_edges, list(superseded_map.values())


def _apply_remediation_rollup(ticket_nodes: list[dict[str, Any]]) -> None:
    """Roll up attached remediation ticket outcomes onto merged parent tickets."""
    by_id = {n["id"]: n for n in ticket_nodes if n.get("id")}
    children_by_parent: dict[str, list[dict[str, Any]]] = {}
    for n in ticket_nodes:
        tid = str(n.get("id") or "")
        if not _REMEDIATION_TICKET_RE.match(tid):
            continue
        parent_id = str(n.get("attached_to") or n.get("caused_by") or n.get("parent_id") or "")
        if parent_id and parent_id != tid and parent_id in by_id:
            children_by_parent.setdefault(parent_id, []).append(n)

    def _child_cleanly_passed(ch: dict[str, Any]) -> bool:
        if ch.get("status") != "merged":
            return False
        csubs = {s.get("id"): s for s in (ch.get("substeps") or []) if isinstance(s, dict)}
        return (
            (csubs.get("verify") or {}).get("status") == "completed"
            and (csubs.get("gates") or {}).get("status") == "completed"
        )

    for parent_id, children in children_by_parent.items():
        parent = by_id[parent_id]
        if parent.get("status") != "merged":
            continue
        substeps = parent.get("substeps") or []
        by_step = {s.get("id"): s for s in substeps if isinstance(s, dict)}
        failed_steps = [
            by_step[k]
            for k in ("verify", "gates")
            if (by_step.get(k) or {}).get("status") == "failed"
        ]
        if not failed_steps:
            continue

        if all(_child_cleanly_passed(ch) for ch in children):
            child_ids = [str(ch["id"]) for ch in children]
            label = ", ".join(child_ids)
            for step in failed_steps:
                orig = str(step.get("detail") or "")
                step["status"] = "completed"
                step["detail"] = f"Remediated PASS · {label}" + (f" (was: {orig})" if orig else "")
            parent["remediated_by"] = child_ids
            sd = parent.get("stage_details")
            if isinstance(sd, dict):
                sd["substeps"] = substeps
                sd["notes"] = [
                    f"{s['label']}: {s['detail']}"
                    for s in substeps
                    if s.get("id") in ("verify", "gates") and s.get("status") in ("unknown", "failed")
                ]
        else:
            pending_desc = ", ".join(
                f"{ch['id']} ({ch.get('status') or 'pending'})"
                for ch in children
                if not _child_cleanly_passed(ch)
            )
            if pending_desc:
                tag = f"Remediating: {pending_desc}"
                for step in failed_steps:
                    det = str(step.get("detail") or "")
                    if tag not in det:
                        step["detail"] = f"{det} · {tag}" if det else tag
                sd = parent.get("stage_details")
                if isinstance(sd, dict):
                    sd["substeps"] = substeps
                    sd["notes"] = [
                        f"{s['label']}: {s['detail']}"
                        for s in substeps
                        if s.get("id") in ("verify", "gates") and s.get("status") in ("unknown", "failed")
                    ]


def parse_orchestrator_substeps(
    watchdog_health: dict[str, Any],
    ticket_nodes: list[dict[str, Any]],
    node_status_map: dict[str, str],
    orch_status: str,
) -> dict[str, Any]:
    """Build live phase breakdown for the Orchestrator stage."""
    done_states = {"completed", "merged"}
    wd_ok = bool(watchdog_health.get("healthy"))
    wd_st = "completed" if wd_ok else ("running" if orch_status == "running" else "pending")
    wd_signal = "degraded" if watchdog_health.get("degraded") else "healthy"
    wd_det = f"v{watchdog_health.get('version') or '5.1'} {wd_signal}" if wd_ok else str(watchdog_health.get("state") or "Offline")

    total_t = len(ticket_nodes)
    done_t = sum(1 for n in ticket_nodes if n["status"] in done_states)
    run_t = sum(1 for n in ticket_nodes if n["status"] == "running")
    fail_t = sum(1 for n in ticket_nodes if n["status"] == "failed")
    if total_t > 0 and done_t == total_t:
        dag_st = "completed"
        dag_det = f"{done_t}/{total_t} merged"
    elif run_t > 0:
        dag_st = "running"
        dag_det = f"{done_t}/{total_t} done · {run_t} live"
    elif fail_t > 0:
        dag_st = "failed"
        dag_det = f"{done_t}/{total_t} done · {fail_t} failed"
    else:
        dag_st = "pending"
        dag_det = f"0/{total_t} tickets" if total_t else "Awaiting tech spec"

    s1_ids = [sid for sid in ("STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART") if sid in node_status_map]
    if s1_ids:
        s1_states = [node_status_map[sid] for sid in s1_ids]
        if all(x in done_states for x in s1_states):
            s1_st, s1_det = "completed", "All PASS"
        elif any(x == "running" for x in s1_states):
            s1_st, s1_det = "running", "In progress"
        elif any(x == "failed" for x in s1_states):
            s1_st, s1_det = "failed", "Remediation needed"
        else:
            s1_st, s1_det = "pending", "Gates + Visual"
    else:
        s1_st, s1_det = "pending", "Gates + Visual"

    cr_raw = node_status_map.get("CODE-REVIEW", "pending")
    cr_st = "completed" if cr_raw in done_states else ("running" if cr_raw == "running" else ("failed" if cr_raw == "failed" else "pending"))
    cr_det = cr_raw.upper() if cr_raw != "pending" else "Single pass"

    rel_raw = node_status_map.get("RELEASE-LOCK", "pending")
    rel_st = "completed" if rel_raw in done_states else ("running" if rel_raw == "running" else ("failed" if rel_raw == "failed" else "pending"))
    rel_det = rel_raw.upper() if rel_raw != "pending" else "PR · Merge · Win64"

    substeps = [
        {"id": "watchdog", "label": "Watchdog v5.1", "status": wd_st, "detail": wd_det},
        {"id": "dag", "label": "Ticket DAG", "status": dag_st, "detail": dag_det},
        {"id": "stage1", "label": "Stage 1 Gates & Art", "status": s1_st, "detail": s1_det},
        {"id": "stage2", "label": "Stage 2 Code Review", "status": cr_st, "detail": cr_det},
        {"id": "stage3", "label": "Stage 3 Release", "status": rel_st, "detail": rel_det},
    ]
    return {
        "title": "Orchestrator Execution Breakdown",
        "substeps": substeps,
        "gates": [],
        "metrics": [
            {"label": "Watchdog", "value": wd_det},
            {"label": "Tickets Merged", "value": f"{done_t} / {total_t}"},
            {"label": "Active Workers", "value": str(run_t)},
            {"label": "Stage 3 Release", "value": rel_det},
        ],
        "notes": [],
    }


def parse_review_stage_substeps(
    project_dir: Path,
    orch_dir: Path,
    version: str,
    node: dict[str, Any],
    known_tags: set[str] | None = None,
) -> dict[str, Any]:
    """Extract live gate/review/release sub-steps for STAGE1-GATES, REVIEW-DESIGN, REVIEW-ART, CODE-REVIEW, RELEASE-LOCK."""
    sid = node["id"]
    st = node["status"]
    runs = node.get("runs") or []
    log_key, log_mtime_ns, log_size, log_text = _read_latest_run_log_with_stat(orch_dir, runs)
    gates_map, gate_runs = _extract_gate_results_cached(log_key, log_mtime_ns, log_size, log_text)
    notes: list[str] = []

    if sid == "STAGE1-GATES":
        substeps = []
        for code, lbl in (("CQ", "Code Quality"), ("RC", "Correctness"), ("SP", "Security & Privacy"), ("AQ", "Art Quality")):
            g = gates_map.get(code)
            if g:
                dec = g["decision"]
                gst = "completed" if dec == "PASS" else ("running" if st == "running" else "failed")
                f = g.get("findings")
                det = f"{dec} ({f['critical']}/{f['high']}/{f['medium']}/{f['low']})" if f else dec
            elif st == "running":
                gst, det = "running", "Scanning..."
            elif st == "completed":
                gst, det = "completed", "PASS"
            else:
                gst, det = "pending", "Pending"
            substeps.append({"id": f"gate-{code.lower()}", "label": lbl, "status": gst, "detail": det})
        return {
            "title": "Stage 1 Deterministic Quality Gates",
            "substeps": substeps,
            "gates": list(gates_map.values()),
            "metrics": [{"label": "Gate Checks Parsed", "value": str(gate_runs)}],
            "notes": notes,
        }

    if sid == "REVIEW-DESIGN":
        rev_cfg = (get_project_profile(project_dir).get("review_artifacts") or {})
        design_pat = str(rev_cfg.get("design_review_pattern") or "tests/playtest/{version}-visual-review.md")
        bl_pat = str(rev_cfg.get("baseline_dir_pattern") or "tests/playtest/baselines/{version}")
        review_doc = project_dir / design_pat.replace("{version}", version)
        doc_text = ""
        if is_path_within(review_doc, project_dir) and review_doc.is_file():
            try:
                doc_text = review_doc.read_text(encoding="utf-8", errors="replace")
            except OSError:
                doc_text = ""
        pass_cnt = len(re.findall(r"\|\s*PASS\s*\|", doc_text, re.I))
        fail_cnt = len(re.findall(r"\|\s*FAIL\s*\|", doc_text, re.I))
        verdict_matches = re.findall(r"\b(?:Verdict|Overall)\s*[:*]+\s*(PASS|FAIL)\b", doc_text or log_text, re.I)
        latest_verdict = verdict_matches[-1].upper() if verdict_matches else ""
        post_rem_pass = latest_verdict == "PASS"
        explicit_fail = latest_verdict == "FAIL"
        baselines_dir = project_dir / bl_pat.replace("{version}", version)
        bl_count = (
            sum(1 for p in baselines_dir.glob("*.png") if is_path_within(p, project_dir))
            if (is_path_within(baselines_dir, project_dir) and baselines_dir.is_dir())
            else 0
        )

        s_ref = "completed" if (doc_text or st == "completed") else ("running" if st == "running" else "pending")
        if post_rem_pass or (doc_text and fail_cnt == 0 and not explicit_fail):
            s_doc = "completed"
        elif explicit_fail or fail_cnt > 0:
            s_doc = "failed"
        else:
            s_doc = "running" if st == "running" else "pending"
        if post_rem_pass and fail_cnt > 0:
            doc_det = f"PASS (post-remediation · {pass_cnt} PASS / {fail_cnt} initial FAIL)"
        elif pass_cnt or fail_cnt:
            doc_det = f"{pass_cnt} PASS · {fail_cnt} FAIL"
        elif explicit_fail:
            doc_det = "FAIL"
        else:
            doc_det = "Written" if doc_text else "visual-review.md"
        s_bl = "completed" if bl_count > 0 else "pending"
        bl_det = f"{bl_count} locked" if bl_count > 0 else "Awaiting remediation / lock"

        substeps = [
            {"id": "boards", "label": "Side-by-Side Boards", "status": s_ref, "detail": "Look-Dev vs PT-N"},
            {"id": "review-doc", "label": "Visual Review", "status": s_doc, "detail": doc_det},
            {"id": "baselines", "label": "Baseline Lock", "status": s_bl, "detail": bl_det},
        ]
        return {
            "title": "Designer Mode D Visual Review Breakdown",
            "substeps": substeps,
            "gates": [],
            "metrics": [
                {"label": "PT-N PASS / FAIL", "value": "PASS (post-remediation)" if (post_rem_pass and fail_cnt > 0) else (f"{pass_cnt} / {fail_cnt}" if (pass_cnt or fail_cnt) else (latest_verdict or "—"))},
                {"label": "Locked Baselines", "value": str(bl_count)},
                {"label": "Remediation Passes", "value": str(get_stage_remediation_passes("REVIEW-DESIGN"))},
            ],
            "notes": notes,
        }

    if sid == "REVIEW-ART":
        rev_cfg = (get_project_profile(project_dir).get("review_artifacts") or {})
        art_glob = str(rev_cfg.get("art_review_glob") or "tests/playtest/{version}-art-review*.md").replace("{version}", version)
        art_target = project_dir / art_glob
        art_parent = art_target.parent
        art_name_glob = Path(art_glob).name
        art_docs = (
            sorted(p for p in art_parent.glob(art_name_glob) if p.is_file() and is_path_within(p, project_dir))
            if (is_path_within(art_parent, project_dir) and art_parent.is_dir())
            else []
        )
        try:
            doc_text = art_docs[-1].read_text(encoding="utf-8", errors="replace") if art_docs else ""
        except OSError:
            doc_text = ""
        verdict_matches = re.findall(r"\b(?:Verdict|Overall)\s*[:*]+\s*(PASS|FAIL)\b", doc_text or log_text, re.I)
        verdict = verdict_matches[-1].upper() if verdict_matches else ""
        pass_cnt = len(re.findall(r"\|\s*PASS\s*\|", doc_text, re.I))
        fail_cnt = len(re.findall(r"\|\s*FAIL\s*\|", doc_text, re.I))
        art_failed = verdict == "FAIL" or (fail_cnt > 0 and verdict != "PASS")

        c_st = "completed" if (runs or doc_text or st == "completed") else "pending"
        l_st = "completed" if verdict == "PASS" else ("failed" if art_failed else ("running" if st == "running" else "pending"))
        if verdict == "PASS" and fail_cnt > 0:
            l_det = f"PASS (post-remediation · {pass_cnt} PASS / {fail_cnt} initial FAIL)"
        elif pass_cnt or fail_cnt:
            l_det = f"{pass_cnt} PASS · {fail_cnt} FAIL"
        else:
            l_det = verdict or "PROC-004 check"
        p_st = "completed" if (verdict == "PASS" or (st == "completed" and not art_failed)) else ("failed" if art_failed else "pending")

        substeps = [
            {"id": "cold", "label": "Cold Read-Only", "status": c_st, "detail": "plan mode (isolated)"},
            {"id": "likeness", "label": "Likeness & Framing", "status": l_st, "detail": l_det},
            {"id": "provenance", "label": "Provenance Gate", "status": p_st, "detail": verdict or "ART-RULE-003"},
        ]
        return {
            "title": "Cold Independent Art Reviewer (PROC-004)",
            "substeps": substeps,
            "gates": [],
            "metrics": [
                {"label": "Verdict", "value": verdict or ("FAIL" if art_failed else st.upper())},
                {"label": "Review Reports", "value": str(len(art_docs))},
                {"label": "Remediation Passes", "value": str(get_stage_remediation_passes("REVIEW-ART"))},
            ],
            "notes": notes,
        }

    if sid == "CODE-REVIEW":
        v_explicit = re.findall(r"(?:\bVerdict\s*[:*]+\s*|\*\*)(APPROVED|CHANGES\s+APPLIED|BLOCKED)\b", log_text, re.I)
        v_all = v_explicit or re.findall(r"\b(APPROVED|CHANGES\s+APPLIED|BLOCKED)\b", log_text, re.I)
        verdict = re.sub(r"\s+", " ", v_all[-1]).upper() if v_all else ""
        rem_m = re.search(r"Remaining\s+Findings[^:\n]*:\s*(\d+|None|0)", log_text, re.I)
        rem_txt = rem_m.group(1) if rem_m else "0"

        d_st = "completed" if st == "completed" else ("running" if st == "running" else ("failed" if st == "failed" else "pending"))
        if gates_map:
            all_pass = all(g["decision"] == "PASS" for g in gates_map.values())
            g_st = "completed" if all_pass else ("running" if st == "running" else "failed")
            g_det = " · ".join(f"{k}: {g['decision']}" for k, g in gates_map.items())
        elif st == "completed":
            g_st, g_det = "completed", "PASS"
        elif st == "running":
            g_st, g_det = "running", "Running CQ/RC/SP..."
        else:
            g_st, g_det = "pending", "CQ · RC · SP"

        v_st = (
            "failed"
            if (verdict == "BLOCKED" or st == "failed")
            else ("completed" if (verdict in ("APPROVED", "CHANGES APPLIED") or st == "completed") else "pending")
        )
        substeps = [
            {"id": "diff", "label": "Single-Pass Diff", "status": d_st, "detail": "Source/tools/tests"},
            {"id": "gates", "label": "Scoped Gates", "status": g_st, "detail": g_det},
            {"id": "verdict", "label": "Review Verdict", "status": v_st, "detail": verdict or "Pending"},
        ]
        return {
            "title": "Stage 2 Independent Code Review Breakdown",
            "substeps": substeps,
            "gates": list(gates_map.values()),
            "metrics": [
                {"label": "Verdict", "value": verdict or st.upper()},
                {"label": "Remaining Findings", "value": rem_txt},
            ],
            "notes": notes,
        }

    # RELEASE-LOCK (Stage 3 Automated PR, Merge, Win64 Shipping Build, Release & Cleanup)
    if known_tags is not None:
        has_tag = bool(version and version in known_tags)
    else:
        has_tag = bool(srv_attr("run_cmd", run_cmd)(["git", "-C", str(project_dir), "tag", "-l", version], timeout=2.0).strip()) if (version and is_git_repo(project_dir)) else False
    s_done = st == "completed" or has_tag
    substeps = [
        {"id": "pr-merge", "label": "PR & Merge to main", "status": "completed" if s_done else ("running" if st == "running" else "pending"), "detail": "spec + impl -> main"},
        {"id": "win64", "label": "Win64 Shipping & T-TOOL-06", "status": "completed" if s_done else ("running" if st == "running" else "pending"), "detail": "BuildCookRun + Notices"},
        {"id": "release", "label": "GitHub Release & Cleanup", "status": "completed" if s_done else "pending", "detail": f"Tag {version}" if has_tag else "gh release + prune"},
    ]
    return {
        "title": "Stage 3 Release & Cleanup Breakdown",
        "substeps": substeps,
        "gates": [],
        "metrics": [{"label": "Release Tag", "value": version if has_tag else "Not tagged yet"}],
        "notes": notes,
    }


def parse_pm_substeps(
    orch_dir: Path,
    pm_runs: list[dict[str, Any]],
    pm_state: dict[str, Any],
    pm_status: str,
    matching_pr: dict[str, Any] | None,
    has_prod_spec_file: bool,
    cold_runs: list[dict[str, Any]] | None = None,
    cold_stage_running: bool = False,
) -> dict[str, Any]:
    """Extract live PR Detection, Cold Review, Quality Gates, and Architect Handoff telemetry for Product Manager."""
    log_key, log_mtime_ns, log_size, log_text = _read_latest_run_log_with_stat(orch_dir, pm_runs)
    cold_log_text = _read_latest_run_log(orch_dir, cold_runs or [])
    combined_cold_log = f"{cold_log_text}\n{log_text}" if cold_log_text else log_text

    skipped_tech_debt = bool(pm_state.get("skipped_tech_debt"))
    if skipped_tech_debt:
        pr_detail = f"PR #{matching_pr['number']} ({matching_pr['branch']})" if matching_pr else "Technical-debt spec PR"
        handoff_note = str(
            pm_state.get("handoff_note")
            or "Technical-debt PR (technical-spec only) — auto-handed off to Software Architect."
        )
        return {
            "title": "Product Manager Breakdown",
            "substeps": [
                {"id": "pr-detect", "label": "Detect & Grab PR", "status": "completed", "detail": pr_detail},
                {"id": "cold-review", "label": "Cold Review", "status": "completed", "detail": "Skipped (tech-debt PR)"},
                {"id": "gates", "label": "Quality Gates", "status": "completed", "detail": "Skipped (tech-debt PR)"},
                {"id": "handoff", "label": "Architect Handoff", "status": "completed", "detail": "Auto-handed off to SA"},
            ],
            "gates": [],
            "gate_runs": 0,
            "cold_review": {
                "status": "completed",
                "passes": 0,
                "verdict": "SKIPPED",
                "findings": 0,
                "summary": "Technical-debt PR (technical-spec only)",
            },
            "handoff": {
                "status": "completed",
                "pushed": False,
                "handoff_note": handoff_note,
            },
            "metrics": [
                {"label": "Cold Independent Review", "value": "SKIPPED (tech-debt PR)"},
                {"label": "Quality Gate Runs", "value": "0 (skipped)"},
                {"label": "Architect Handoff", "value": "Auto-handed off to SA"},
            ],
        }

    # 1. Detect & Grab Latest Spec PR
    if matching_pr:
        pr_det_status = "completed"
        pr_det_detail = f"PR #{matching_pr['number']} ({matching_pr['branch']})"
    elif has_prod_spec_file or pm_runs or pm_status == "completed":
        pr_det_status = "completed"
        pr_det_detail = "Product spec detected"
    elif pm_status == "running":
        pr_det_status = "running"
        pr_det_detail = "Fetching spec PR..."
    else:
        pr_det_status = "pending"
        pr_det_detail = "Awaiting vX.Y.Z-spec PR"

    # 2. Cold Independent Sub-Agent Review (Read-Only) -> Parent PM Triage & Valid-Only Implementation
    cold_passes = 0
    cold_findings: int | None = None
    cold_accepted: int | None = None
    cold_rejected: int | None = None
    cold_summary = ""
    cold_verdict = ""
    for cm in PM_STEP_COLD_RE.finditer(combined_cold_log):
        cold_passes = max(cold_passes, int(cm.group(1)))
        cold_verdict = cm.group(2).upper()
        if cm.group(3) is not None:
            cold_findings = int(cm.group(3))
        if cm.group(4) is not None:
            cold_accepted = int(cm.group(4))
        if cm.group(5) is not None:
            cold_rejected = int(cm.group(5))
        if cm.group(6):
            cold_summary = cm.group(6).strip()[:220]

    raw_cold_mentions = bool(
        re.search(r"(?:readOnly\s*[:=]\s*true|cold\s+(?:sub-?agent|independent)\s+review|PM-COLD-REVIEW|subagent)", combined_cold_log, re.I)
    )
    pm_configured_passes = get_stage_remediation_passes("PRODUCT-MANAGER")
    if cold_stage_running:
        cold_status = "running"
        cold_detail = "Read-only cold reviewer analyzing spec..."
        cold_passes = max(cold_passes, 1)
    elif cold_verdict:
        if cold_verdict in ("PASS", "RESOLVED", "TRIAGED", "APPROVED", "CLEAN") or pm_status == "completed":
            cold_status = "completed"
        elif pm_status == "running":
            cold_status = "running"
        else:
            cold_status = "failed"
        if cold_verdict == "FINDINGS" and pm_status == "running":
            cold_detail = (
                f"Pass {cold_passes} · PM triaging {cold_findings} findings..."
                if cold_findings is not None
                else f"Pass {cold_passes} · PM triaging findings..."
            )
        elif cold_accepted is not None and cold_rejected is not None:
            tot = cold_findings if cold_findings is not None else (cold_accepted + cold_rejected)
            cold_detail = f"Pass {cold_passes} · {cold_verdict} ({cold_accepted}/{tot} valid, {cold_rejected} rejected)"
        else:
            f_txt = f" ({cold_findings} findings)" if cold_findings is not None else ""
            cold_detail = f"Pass {cold_passes} · {cold_verdict}{f_txt}"
    elif raw_cold_mentions:
        cold_status = "running" if pm_status == "running" else ("completed" if pm_status == "completed" else "failed")
        cold_detail = "Cold review active..." if pm_status == "running" else ("Completed" if pm_status == "completed" else "Interrupted")
        cold_passes = max(cold_passes, 1)
    elif pm_configured_passes == 0:
        cold_status = "completed" if pm_status == "completed" else "pending"
        cold_detail = "Skipped (0 passes configured)"
    elif pm_status == "completed":
        cold_status = "completed"
        cold_detail = "Triaged"
    else:
        cold_status = "pending"
        cold_detail = "Read-only review → PM triage"

    # 3. Deterministic Quality Gates (product-spec + art-inventory) + Resolve Findings
    gates_map, gate_runs = _extract_gate_results_cached(log_key, log_mtime_ns, log_size, log_text)
    for gm in PM_STEP_GATES_RE.finditer(log_text):
        gates_map.setdefault("PS", {"key": "PS", "name": "Product Spec", "decision": gm.group(1).upper(), "findings": None})
        gates_map["PS"]["decision"] = gm.group(1).upper()
        gates_map.setdefault("AI", {"key": "AI", "name": "Art Inventory", "decision": gm.group(2).upper(), "findings": None})
        gates_map["AI"]["decision"] = gm.group(2).upper()
        gate_runs = max(gate_runs, 1)

    handoff_note = str(pm_state.get("handoff_note") or "")
    if not gates_map and "quality gates PASS" in handoff_note:
        gates_map["PS"] = {"key": "PS", "name": "Product Spec", "decision": "PASS", "findings": None}
        gates_map["AI"] = {"key": "AI", "name": "Art Inventory", "decision": "PASS", "findings": None}
        gate_runs = 1

    if gates_map:
        all_pass = all(g["decision"] == "PASS" for g in gates_map.values())
        any_fail = any(g["decision"] in ("FAIL", "BLOCKED") for g in gates_map.values())
        gates_status = "completed" if all_pass else ("running" if (pm_status == "running" and any_fail) else "failed")
        gates_detail = " · ".join(f"{k}: {g['decision']}" for k, g in gates_map.items())
    elif "run_gates.py" in log_text and pm_status == "running":
        gates_status = "running"
        gates_detail = "Running quality gates..."
    elif pm_status == "completed":
        gates_status = "completed"
        gates_detail = "Verified"
    else:
        gates_status = "pending"
        gates_detail = "Product Spec & Art Inventory"

    # 4. Push & Handoff to Software Architect
    hm = list(PM_STEP_HANDOFF_RE.finditer(log_text))
    pushed = bool(hm and hm[-1].group(1).lower() in ("yes", "true", "1")) or ("git push" in log_text and pm_status == "completed")
    if pushed or pm_status == "completed":
        handoff_status = "completed"
        handoff_detail = "Pushed · Ready for Architect" if pushed else "Ready for Architect"
    elif pm_status == "running" and cold_status == "completed" and gates_status == "completed":
        handoff_status = "running"
        handoff_detail = "Pushing & handing off..."
    elif pm_status == "failed":
        handoff_status = "failed"
        handoff_detail = "Handoff blocked"
    else:
        handoff_status = "pending"
        handoff_detail = "Handoff to Software Architect"

    substeps = [
        {"id": "pr-detect", "label": "Detect & Grab PR", "status": pr_det_status, "detail": pr_det_detail},
        {"id": "cold-review", "label": "Cold Review", "status": cold_status, "detail": cold_detail},
        {"id": "gates", "label": "Quality Gates", "status": gates_status, "detail": gates_detail},
        {"id": "handoff", "label": "Architect Handoff", "status": handoff_status, "detail": handoff_detail},
    ]
    cr_label = cold_verdict or ("COMPLETED" if cold_status == "completed" else cold_status.upper())
    triage_suffix = ""
    if cold_accepted is not None and cold_rejected is not None:
        triage_suffix = f" ({cold_accepted} accepted, {cold_rejected} rejected)"
    metrics = [
        {
            "label": "Cold Independent Review",
            "value": (
                "SKIPPED (0 passes)"
                if (pm_configured_passes == 0 and not cold_passes and not cold_verdict)
                else f"{cr_label}{f' (Pass {cold_passes})' if cold_passes else ''}{f' · {cold_findings} findings' if cold_findings is not None else ''}{triage_suffix}"
            ),
        },
        {"label": "Cold Review Passes", "value": str(pm_configured_passes)},
        {
            "label": "Spec PR",
            "value": f"#{matching_pr['number']} ({matching_pr['branch']})" if matching_pr else "Awaiting PR",
        },
    ]
    return {
        "title": "Product Manager Verification Breakdown",
        "substeps": substeps,
        "gates": list(gates_map.values()),
        "gate_runs": gate_runs,
        "metrics": metrics,
        "cold_review": {
            "status": cold_status,
            "passes": cold_passes,
            "configured_passes": pm_configured_passes,
            "verdict": cold_verdict or ("SKIPPED" if (pm_configured_passes == 0 and not cold_passes) else ("COMPLETED" if cold_status == "completed" else "")),
            "findings": cold_findings,
            "accepted": cold_accepted,
            "rejected": cold_rejected,
            "summary": cold_summary,
        },
        "handoff_note": handoff_note,
    }


def parse_architect_substeps(
    orch_dir: Path,
    arch_runs: list[dict[str, Any]],
    arch_state: dict[str, Any],
    arch_status: str,
    spec_text: str,
    spec_tickets: list[dict[str, Any]],
    cold_runs: list[dict[str, Any]] | None = None,
    cold_stage_running: bool = False,
) -> dict[str, Any]:
    """Extract live Draft, Quality Gates, Cold Review, and Approve/Push telemetry for Software Architect."""
    log_key, log_mtime_ns, log_size, log_text = _read_latest_run_log_with_stat(orch_dir, arch_runs)
    cold_log_text = _read_latest_run_log(orch_dir, cold_runs or [])
    combined_cold_log = f"{cold_log_text}\n{log_text}" if cold_log_text else log_text

    # 1. Draft Technical Spec
    has_spec = bool(spec_text and spec_text.strip())
    ticket_cnt = len(spec_tickets)
    if has_spec:
        draft_status = "completed"
        draft_detail = f"{ticket_cnt} ticket{'s' if ticket_cnt != 1 else ''}" if ticket_cnt else "Spec written"
    elif arch_status == "running":
        draft_status = "running"
        draft_detail = "Drafting spec..."
    elif arch_status == "failed":
        draft_status = "failed"
        draft_detail = "No spec produced"
    else:
        draft_status = "pending"
        draft_detail = "Pending"

    # 2. Deterministic Quality Gates (requirements-architecture + security-privacy)
    gates_map, gate_runs = _extract_gate_results_cached(log_key, log_mtime_ns, log_size, log_text)

    for gm in ARCH_STEP_GATES_RE.finditer(log_text):
        gates_map.setdefault("RA", {"key": "RA", "name": "Requirements & Architecture", "decision": gm.group(1).upper(), "findings": None})
        gates_map["RA"]["decision"] = gm.group(1).upper()
        gates_map.setdefault("SP", {"key": "SP", "name": "Security & Privacy", "decision": gm.group(2).upper(), "findings": None})
        gates_map["SP"]["decision"] = gm.group(2).upper()
        gate_runs = max(gate_runs, 1)

    handoff_note = str(arch_state.get("handoff_note") or "")
    if not gates_map and "quality gates PASS" in handoff_note:
        gates_map["RA"] = {"key": "RA", "name": "Requirements & Architecture", "decision": "PASS", "findings": None}
        gates_map["SP"] = {"key": "SP", "name": "Security & Privacy", "decision": "PASS", "findings": None}
        gate_runs = 1

    if gates_map:
        all_pass = all(g["decision"] == "PASS" for g in gates_map.values())
        any_fail = any(g["decision"] in ("FAIL", "BLOCKED") for g in gates_map.values())
        gates_status = "completed" if all_pass else ("running" if (arch_status == "running" and any_fail) else "failed")
        gates_detail = " · ".join(f"{k}: {g['decision']}" for k, g in gates_map.items())
    elif "run_gates.py" in log_text and arch_status == "running":
        gates_status = "running"
        gates_detail = "Running gates..."
    elif arch_status == "completed" and has_spec:
        gates_status = "completed"
        gates_detail = "Verified"
    else:
        gates_status = "pending"
        gates_detail = "RA & SP gates"

    # 3. Cold Independent Sub-Agent Review (Read-Only) -> Parent Software Architect Triage & Valid-Only Implementation
    cold_passes = 0
    cold_findings: int | None = None
    cold_accepted: int | None = None
    cold_rejected: int | None = None
    cold_summary = ""
    cold_verdict = ""
    for cm in ARCH_STEP_COLD_RE.finditer(combined_cold_log):
        cold_passes = max(cold_passes, int(cm.group(1)))
        cold_verdict = cm.group(2).upper()
        if cm.group(3) is not None:
            cold_findings = int(cm.group(3))
        if cm.group(4) is not None:
            cold_accepted = int(cm.group(4))
        if cm.group(5) is not None:
            cold_rejected = int(cm.group(5))
        if cm.group(6):
            cold_summary = cm.group(6).strip()[:220]

    raw_cold_mentions = bool(
        re.search(r"(?:readOnly\s*[:=]\s*true|cold\s+(?:sub-?agent|independent)\s+review|ARCHITECT-COLD-REVIEW|subagent)", combined_cold_log, re.I)
    )
    arch_configured_passes = get_stage_remediation_passes("SOFTWARE-ARCHITECT")
    if cold_stage_running:
        cold_status = "running"
        cold_detail = "Read-only cold reviewer analyzing tech spec..."
        cold_passes = max(cold_passes, 1)
    elif cold_verdict:
        if cold_verdict in ("PASS", "RESOLVED", "TRIAGED", "APPROVED", "CLEAN") or arch_status == "completed":
            cold_status = "completed"
        elif arch_status == "running":
            cold_status = "running"
        else:
            cold_status = "failed"
        if cold_verdict == "FINDINGS" and arch_status == "running":
            cold_detail = (
                f"Pass {cold_passes} · Architect triaging {cold_findings} findings..."
                if cold_findings is not None
                else f"Pass {cold_passes} · Architect triaging findings..."
            )
        elif cold_accepted is not None and cold_rejected is not None:
            tot = cold_findings if cold_findings is not None else (cold_accepted + cold_rejected)
            cold_detail = f"Pass {cold_passes} · {cold_verdict} ({cold_accepted}/{tot} valid, {cold_rejected} rejected)"
        else:
            f_txt = f" ({cold_findings} findings)" if cold_findings is not None else ""
            cold_detail = f"Pass {cold_passes} · {cold_verdict}{f_txt}"
    elif raw_cold_mentions:
        if arch_status == "running":
            cold_status = "running"
            cold_detail = "Cold review active..."
        elif arch_status == "completed":
            cold_status = "completed"
            cold_detail = "Completed"
        else:
            cold_status = "failed"
            cold_detail = "Interrupted"
        cold_passes = max(cold_passes, 1)
    elif arch_configured_passes == 0:
        cold_status = "completed" if (arch_status == "completed" and has_spec) else "pending"
        cold_detail = "Skipped (0 passes configured)"
    elif arch_status == "completed" and has_spec:
        cold_status = "completed"
        cold_detail = "Triaged"
    else:
        cold_status = "pending"
        cold_detail = "Read-only review → Architect triage"

    # 4. Push & Direct Handoff (no separate technical-spec approval step required)
    app_m = list(ARCH_STEP_APPROVED_RE.finditer(log_text))
    delegated_count = 0
    if app_m:
        last_a = app_m[-1]
        if last_a.group(2):
            delegated_count = int(last_a.group(2))
    if delegated_count == 0 and spec_text:
        delegated_count = len(re.findall(r"Delegated\s+Architect\s+Decision", spec_text, re.I))

    pushed = bool(app_m and app_m[-1].group(1).lower() in ("yes", "true", "1")) or ("git push" in log_text and arch_status == "completed")
    if pushed or (arch_status == "completed" and has_spec):
        handoff_status = "completed"
        handoff_detail = "Pushed · Ready for Orch" if pushed else "Ready for Orchestrator"
    elif arch_status == "running" and gates_status == "completed" and cold_status == "completed":
        handoff_status = "running"
        handoff_detail = "Pushing & handing off..."
    elif arch_status == "failed":
        handoff_status = "failed"
        handoff_detail = "Handoff blocked"
    else:
        handoff_status = "pending"
        handoff_detail = "Auto-handoff after review"

    substeps = [
        {"id": "draft", "label": "Draft Spec", "status": draft_status, "detail": draft_detail},
        {"id": "gates", "label": "Quality Gates", "status": gates_status, "detail": gates_detail},
        {"id": "cold-review", "label": "Cold Review", "status": cold_status, "detail": cold_detail},
        {"id": "handoff", "label": "Push & Handoff", "status": handoff_status, "detail": handoff_detail},
    ]

    return {
        "substeps": substeps,
        "gates": list(gates_map.values()),
        "gate_runs": gate_runs,
        "cold_review": {
            "status": cold_status,
            "passes": cold_passes,
            "configured_passes": arch_configured_passes,
            "verdict": cold_verdict or ("SKIPPED" if (arch_configured_passes == 0 and not cold_passes) else ("COMPLETED" if cold_status == "completed" else "")),
            "findings": cold_findings,
            "accepted": cold_accepted,
            "rejected": cold_rejected,
            "summary": cold_summary,
        },
        "approval": {
            "status": handoff_status,
            "pushed": pushed,
            "delegated_decisions": delegated_count,
            "handoff_note": handoff_note,
        },
    }


def match_post_impl_stage(ticket_id: str, version: str) -> str | None:
    """Map real orchestrator post-impl run IDs (e.g. CODE-REVIEW-v0.2.0) to canonical milestone nodes."""
    up = ticket_id.upper()
    v_up = version.upper()
    if up in ("STAGE1-GATES", "QUALITY-GATES", f"QUALITY-GATES-{v_up}", f"STAGE1-GATES-{v_up}"):
        return "STAGE1-GATES"
    if up in ("REVIEW-DESIGN", "DESIGN-REVIEW", f"DESIGN-REVIEW-{v_up}", f"REVIEW-DESIGN-{v_up}"):
        return "REVIEW-DESIGN"
    if up in ("REVIEW-ART", "ART-REVIEW", f"ART-REVIEW-{v_up}", f"REVIEW-ART-{v_up}"):
        return "REVIEW-ART"
    if up in ("CODE-REVIEW", f"CODE-REVIEW-{v_up}"):
        return "CODE-REVIEW"
    if up in ("RELEASE-LOCK", "RELEASE-GATE", f"RELEASE-LOCK-{v_up}", f"RELEASE-GATE-{v_up}"):
        return "RELEASE-LOCK"
    return None


_REM_ROLE_TOKENS: dict[str, str] = {
    "IMP": "implementer",
    "IMPLEMENTER": "implementer",
    "TA": "technical-artist",
    "TECH-ART": "technical-artist",
    "TECHART": "technical-artist",
    "TECHNICAL-ARTIST": "technical-artist",
    "CA": "character-artist",
    "CHAR-ART": "character-artist",
    "CHARART": "character-artist",
    "CHARACTER-ARTIST": "character-artist",
    "DES": "designer",
    "DESIGNER": "designer",
}


def _owns_patterns_overlap(a: str, b: str) -> bool:
    """Return True when two normalized owns/path patterns overlap (exact, prefix, or glob)."""
    pa = a.strip().strip("`'\"").replace("\\", "/").rstrip("/")
    pb = b.strip().strip("`'\"").replace("\\", "/").rstrip("/")
    if not pa or not pb:
        return False
    if pa == pb:
        return True
    if pa.startswith(pb + "/") or pb.startswith(pa + "/"):
        return True
    if any(ch in pa for ch in "*?[") and fnmatch.fnmatchcase(pb, pa):
        return True
    if any(ch in pb for ch in "*?[") and fnmatch.fnmatchcase(pa, pb):
        return True
    pa_base = re.split(r"[*?\[]", pa, maxsplit=1)[0].rstrip("/")
    pb_base = re.split(r"[*?\[]", pb, maxsplit=1)[0].rstrip("/")
    if pa_base and pb_base and (pa_base == pb_base or pa_base.startswith(pb_base + "/") or pb_base.startswith(pa_base + "/")):
        return True
    return False


def _extract_prompt_focus_text(prompt_text: str) -> str:
    """Prioritize task-specific metadata & orchestrator instructions over role boilerplate."""
    parts: list[str] = []
    for marker in ("ADDITIONAL ORCHESTRATOR INSTRUCTIONS:", "ASSIGNMENT METADATA:"):
        idx = prompt_text.find(marker)
        if idx != -1:
            parts.append(prompt_text[idx:idx + 12288])
    if parts:
        return "\n".join(parts)
    return prompt_text[:16384]


def _remediation_prompt(orch_dir: Path, version: str, tid: str, run: dict[str, Any], *, exact: bool = False) -> str:
    if not version or not re.fullmatch(r"[A-Za-z0-9._-]+", tid):
        return ""
    pdir = orch_dir / version / "prompts"
    run_id = str(run.get("run_id") or "")
    files = sorted(pdir.glob(f"{tid}-*.prompt.txt"), reverse=True)
    if not files:
        return ""
    path = next((p for p in files if p.name == f"{run_id}.prompt.txt"), None)
    if not path and exact:
        return ""
    return _extract_prompt_focus_text(safe_read_head(path or files[0], max_bytes=65536)[0])


def _remediation_lineage(tid: str, act: dict[str, Any], runs: list[dict[str, Any]], prompt: str) -> dict[str, str]:
    """Keep the immediate cause distinct from the DAG column and handoff recipient."""
    def field(*keys: str) -> str:
        for source in (act, *reversed(runs)):
            for key in keys:
                value = str(source.get(key) or "").strip()
                if value != tid and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value):
                    return value
        return ""

    parent = field("parent_id", "parent_ticket", "caused_by", "upstream_ticket", "attached_to")
    downstream = field("downstream_owner", "downstream_ticket")
    ticket = r"\b([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+)\b"
    if not downstream:
        match = re.search(r"(?i:\b(?:downstream|hand[ -]?off to|owned by)\b)[^\n]{0,40}?" + ticket, prompt)
        if match:
            downstream = match[1]
    if not parent:
        match = re.search(r"(?i:\b(?:upstream|parent|caused by|after merged|with merged)\b)[^\n]{0,32}?" + ticket, prompt)
        if match and match[1] not in (tid, downstream):
            parent = match[1]
        else:
            refs = set(re.findall(r"\b(?:REM\d*|QG-FIX|CR-FIX)(?:-[A-Z0-9]+)+\b", prompt)) - {tid, downstream}
            if len(refs) == 1:
                parent = refs.pop()
    return {"parent_id": parent, "downstream_owner": downstream}


def _infer_remediation_parent(
    tid: str,
    act: dict[str, Any],
    runs: list[dict[str, Any]],
    spec_tickets: list[dict[str, Any]],
    ticket_group_map: dict[str, dict[str, Any]],
    available_stage_ids: set[str],
    orch_dir: Path,
    version: str,
    extra_parent_map: dict[str, str] | None = None,
    lineage: dict[str, str] | None = None,
) -> str:
    """Infer the causing ticket or pipeline stage ID for an error/blocker/remediation task."""
    last_run = runs[-1] if runs else {}
    run_id = str(last_run.get("run_id") or "")
    try:
        orch_res = str(orch_dir.resolve())
    except OSError:
        orch_res = str(orch_dir)

    prompts_mtime_ns = 0
    brief_stat_sig: tuple[int, int] = (0, 0)
    if version:
        pdir = orch_dir / version / "prompts"
        try:
            prompts_mtime_ns = pdir.stat().st_mtime_ns
        except OSError:
            prompts_mtime_ns = 0
        bpath_probe = orch_dir / version / "briefs" / f"{tid}.md"
        try:
            bst = bpath_probe.stat()
            brief_stat_sig = (bst.st_mtime_ns, bst.st_size)
        except OSError:
            brief_stat_sig = (0, 0)

    spec_fp = (
        orch_res,
        version,
        tuple(
            (
                t["id"],
                tuple(t.get("owns") or ()),
                str(t.get("role_key") or t.get("owner") or ""),
                int((ticket_group_map.get(t["id"]) or {}).get("index") or 0),
                str((ticket_group_map.get(t["id"]) or {}).get("name") or ""),
            )
            for t in spec_tickets
        ),
        tuple(sorted(available_stage_ids)),
        tuple(sorted((extra_parent_map or {}).items())),
        (
            str(act.get("run_id") or ""),
            str(act.get("caused_by") or ""),
            str(act.get("parent_id") or ""),
            str(act.get("parent_ticket") or ""),
            str(act.get("attached_to") or ""),
            str(act.get("upstream_ticket") or ""),
            str(act.get("downstream_owner") or ""),
            str(act.get("downstream_ticket") or ""),
            str(act.get("role") or ""),
            tuple(act.get("owns") or ()),
        ),
        (
            str(last_run.get("rel_path") or ""),
            last_run.get("mtime"),
            last_run.get("size_bytes"),
            str(last_run.get("caused_by") or ""),
            str(last_run.get("downstream_owner") or ""),
            str(last_run.get("role") or ""),
        ),
        prompts_mtime_ns,
        brief_stat_sig,
    )
    cache_key = (tid, run_id, spec_fp)
    with _REM_PARENT_CACHE_LOCK:
        hit, cached_val = _lru_touch_get(_REM_PARENT_CACHE, cache_key)
    if hit:
        cached_parent, cached_links = cached_val
        if lineage is not None:
            lineage.update(cached_links)
        return cached_parent

    spec_ids = [t["id"] for t in spec_tickets]
    spec_id_set = set(spec_ids)
    valid_parents = spec_id_set | available_stage_ids
    extra_parents = extra_parent_map or {}

    def _resolve_candidate(raw_val: str) -> str:
        val = raw_val.strip()
        if not val or val == tid:
            return ""
        if val in valid_parents:
            return val
        if val in extra_parents and extra_parents[val] in valid_parents:
            return extra_parents[val]
        return ""

    # 1. An explicit upstream beats incidental mentions of a later integration owner.
    prompt = _remediation_prompt(orch_dir, version, tid, last_run)
    links = _remediation_lineage(tid, act, runs, prompt)
    if not links["downstream_owner"] and runs:
        report = _read_latest_run_log(orch_dir, runs)
        recipient = re.search(r"(?im)^\s*\*{0,2}`?((?:ARCH|TASK)-\d+)`?\s*(?:[/—:-]\s*LINT-ART-|[—:-]\s*(?:regenerate|resolve|rerun))", report)
        if recipient:
            links["downstream_owner"] = recipient[1].upper()
    if lineage is not None:
        lineage.update(links)

    def _finish(parent_id: str) -> str:
        with _REM_PARENT_CACHE_LOCK:
            _lru_put(_REM_PARENT_CACHE, cache_key, (parent_id, dict(links)), _REM_PARENT_CACHE_MAX)
        return parent_id

    if links["parent_id"]:
        resolved_parent = _resolve_candidate(links["parent_id"])
        if resolved_parent:
            return _finish(resolved_parent)
        # Only fall back to ORCHESTRATOR immediately if parent_id explicitly came from a structured header;
        # otherwise allow steps 2-6 to recover from prose tokens like LINT-ART-05 or T-CORE-01.
        explicit_hdr = bool(
            (act.get("caused_by") or act.get("parent_id") or act.get("parent_ticket") or act.get("attached_to"))
            or any(r.get("caused_by") for r in runs if isinstance(r, dict))
        )
        if explicit_hdr and "ORCHESTRATOR" in available_stage_ids:
            return _finish("ORCHESTRATOR")
    if links["downstream_owner"]:
        spec_tickets = [t for t in spec_tickets if t["id"] != links["downstream_owner"]]
        spec_ids = [t["id"] for t in spec_tickets]

    up = tid.upper()

    # 2. Direct spec ticket ID embedded in tid (e.g., ARCH-004-FIX, QG-FIX-ARCH-004, REM-ARCH-004)
    for sid in sorted(spec_ids, key=len, reverse=True):
        if re.search(rf"(?<![A-Z0-9]){re.escape(sid.upper())}(?![A-Z0-9])", up):
            return _finish(sid)

    # 3. Group + role hint in tid (e.g., QG-FIX-IMP-G2, REM-TA-G3)
    grp_m = re.search(r"(?:^|[-_])G(\d+)(?:$|[-_])", up)
    if grp_m:
        grp_num = int(grp_m.group(1))
        grp_label_re = re.compile(rf"\bgroup\s*{grp_num}\b", re.I)
        grp_candidates = [
            t
            for t in spec_tickets
            if grp_label_re.search(str((ticket_group_map.get(t["id"]) or {}).get("name") or ""))
            or int((ticket_group_map.get(t["id"]) or {}).get("index") or -1) == grp_num
        ]
        if grp_candidates:
            role_hint = ""
            for tok, rkey in _REM_ROLE_TOKENS.items():
                if re.search(rf"(?<![A-Z0-9]){re.escape(tok)}(?![A-Z0-9])", up):
                    role_hint = rkey
                    break
            if not role_hint:
                raw_role = str(act.get("role") or (runs[-1].get("role") if runs else "") or "").strip().lower()
                role_hint = PIPELINE_ROLE_ALIASES.get(raw_role, raw_role)
            if role_hint:
                role_matches = [
                    t
                    for t in grp_candidates
                    if (
                        t.get("role_key")
                        or PIPELINE_ROLE_ALIASES.get(str(t.get("owner") or "").strip().lower(), "")
                    )
                    == role_hint
                ]
                if role_matches:
                    return _finish(role_matches[0]["id"])
            if len(grp_candidates) == 1:
                return _finish(grp_candidates[0]["id"])

    # 4. Prompt / log / brief text inspection (bounded head reads eliminate multi-MB allocations)
    task_texts: list[str] = [prompt] if prompt else []
    brief_texts: list[str] = []
    if last_run.get("rel_path"):
        lp = orch_dir / str(last_run["rel_path"])
        if lp.is_file():
            head_txt, _ = safe_read_head(lp, max_bytes=8192)
            if head_txt:
                task_texts.append(head_txt)
    if version:
        bpath = orch_dir / version / "briefs" / f"{tid}.md"
        if bpath.is_file():
            brief_txt, _ = safe_read_head(bpath, max_bytes=4096)
            if brief_txt:
                brief_texts.append(brief_txt)

    if spec_ids:
        combined_probe = "\n".join(task_texts + brief_texts)
        if combined_probe:
            kw_m = re.search(
                r"(?:fix(?:es|ing)?|remediat\w*|block(?:er|ed|ing)?|caused\s+by|failed|from\s+ticket|parent|sync\w*)\b[^\n]{0,80}?\b("
                + "|".join(re.escape(sid) for sid in sorted(spec_ids, key=len, reverse=True))
                + r")\b",
                combined_probe,
                re.I,
            )
            if kw_m:
                matched_up = kw_m.group(1).upper()
                for sid in spec_ids:
                    if sid.upper() == matched_up:
                        return _finish(sid)
            for corpus in ("\n".join(task_texts), combined_probe):
                if not corpus:
                    continue
                mentioned: list[str] = []
                for sid in spec_ids:
                    if re.search(rf"(?<![A-Z0-9]){re.escape(sid)}(?![A-Z0-9])", corpus, re.I):
                        mentioned.append(sid)
                if len(mentioned) == 1:
                    return _finish(mentioned[0])

    # 4b. Chained remediation reference (e.g., REM0-TA-SYNC referencing REM0-IMP-LAYOUT)
    if extra_parents and task_texts:
        task_blob = "\n".join(task_texts)
        for other_id in sorted(extra_parents.keys(), key=len, reverse=True):
            if other_id == tid:
                continue
            parent_val = extra_parents[other_id]
            if parent_val in valid_parents and re.search(
                rf"(?<![A-Z0-9]){re.escape(other_id)}(?![A-Z0-9])", task_blob, re.I
            ):
                return _finish(parent_val)

    # 5. Owns path overlap scoring (exact, prefix, or glob; unique strict winner, role tie-break)
    rem_owns = [p.strip().rstrip("/") for p in (act.get("owns") or []) if isinstance(p, str) and p.strip()]
    if rem_owns:
        raw_role = str(act.get("role") or (runs[-1].get("role") if runs else "") or "").strip().lower()
        rem_role = PIPELINE_ROLE_ALIASES.get(raw_role, raw_role)
        scored: list[tuple[int, int, str]] = []
        for t in spec_tickets:
            t_owns = [p.strip().rstrip("/") for p in (t.get("owns") or []) if isinstance(p, str) and p.strip()]
            if not t_owns:
                continue
            overlap_cnt = sum(1 for rp in rem_owns if any(_owns_patterns_overlap(rp, tp) for tp in t_owns))
            if overlap_cnt > 0:
                t_role = t.get("role_key") or PIPELINE_ROLE_ALIASES.get(str(t.get("owner") or "").strip().lower(), "")
                role_match = 1 if (rem_role and t_role == rem_role) else 0
                scored.append((overlap_cnt, role_match, t["id"]))
        if scored:
            scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
            best_cnt, best_role, best_id = scored[0]
            if len(scored) == 1 or scored[1][0] < best_cnt or (scored[1][0] == best_cnt and scored[1][1] < best_role):
                return _finish(best_id)

    # 6. Stage-level remediation prefixes
    if up.startswith(("CR-FIX", "CODE-REVIEW-FIX", "REM-CR")) and "CODE-REVIEW" in available_stage_ids:
        return _finish("CODE-REVIEW")
    if up.startswith(("ART-REM", "ART-FIX", "VISUAL-REM", "VISUAL-FIX", "REM1-", "REM-", "REM_")):
        if "REVIEW-ART" in available_stage_ids:
            return _finish("REVIEW-ART")
        if "REVIEW-DESIGN" in available_stage_ids:
            return _finish("REVIEW-DESIGN")
    if up.startswith(("QG-FIX", "QG-", "GATE-FIX")) and "STAGE1-GATES" in available_stage_ids:
        return _finish("STAGE1-GATES")
    if up.startswith(("REM0-", "REM0_")) and "ORCHESTRATOR" in available_stage_ids:
        return _finish("ORCHESTRATOR")

    return _finish("")


def _run_order(run: dict[str, Any]) -> tuple[float, float]:
    # Copying or appending to an old log must not supersede a newer attempt.
    modified = run["mtime"]
    started = parse_iso_utc(run.get("dispatch_utc"))
    if not started:
        match = re.search(r"-(\d{8}-\d{6})\.log$", run["rel_path"])
        if match:
            try:
                dt = datetime.datetime.strptime(match[1], "%Y%m%d-%H%M%S")
                started = dt.replace(tzinfo=datetime.timezone.utc).timestamp()
            except ValueError:
                pass
    return (started or parse_iso_utc(run.get("completed_utc")) or modified, modified)


def _reverified_merge(directory: Path, receipts: Any, tid: str, run: dict[str, Any], tip: str) -> str:
    """An external recheck is valid only for this exact dispatch and merged side tip."""
    item = receipts.get(tid) if isinstance(receipts, dict) else None
    run_id = str(run.get("run_id") or "") if isinstance(run, dict) else ""
    if not isinstance(item, dict) or not tip or not run_id:
        return ""
    if item.get("tip") != tip or item.get("run_id") != run_id or item.get("result") != "PASS":
        return ""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", tid):
        return ""
    expected_sha256 = str(item.get("sha256") or "")
    if not expected_sha256:
        return ""
    report = directory / "rechecks" / f"{tid}.log"
    try:
        st = report.stat()
        if st.st_size > 2**20 or not is_path_within(report, directory):
            return ""
        resolved_report = str(report.resolve())
    except OSError:
        return ""

    cache_key = (resolved_report, st.st_mtime_ns, st.st_size, expected_sha256, tid, tip, run_id)
    with _REVERIFIED_MERGE_CACHE_LOCK:
        hit, cached_rel = _lru_touch_get(_REVERIFIED_MERGE_CACHE, cache_key)
    if hit:
        return cached_rel

    def _store(val: str) -> str:
        with _REVERIFIED_MERGE_CACHE_LOCK:
            _lru_put(_REVERIFIED_MERGE_CACHE, cache_key, val, _REVERIFIED_MERGE_CACHE_MAX)
        return val

    try:
        raw = report.read_bytes()
    except OSError:
        return ""
    if not raw or hashlib.sha256(raw).hexdigest() != expected_sha256:
        return _store("")
    # Normalize CRLF cleanly for text/line checks AFTER verifying exact raw-byte SHA-256.
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    if not text.startswith(f"Reverified: {tid} {tip} {run_id}\n") or not text.rstrip().endswith("Reverification: PASS"):
        return _store("")
    if re.search(r"(?im)^\s*(?:\[FAIL\]|[-* ]*Decision[^\n]*\b(?:FAIL|BLOCKED)\b|rc=(?!0\s*$))", text):
        return _store("")
    if not all(marker in text for marker in ("Focused checks: PASS", "Shift-left: PASS")):
        return _store("")
    needs_art = ("Render checkpoint:" in text) or ("Art Quality" in text) or ("art-quality" in text.lower())
    if needs_art and "Render checkpoint: PASS" not in text:
        return _store("")
    gates, _ = _extract_gate_results(text)
    req_gates = ("CQ", "RC", "SP", "AQ") if needs_art else ("CQ", "RC", "SP")
    if not all((gates.get(k) or {}).get("decision") == "PASS" for k in req_gates):
        return _store("")
    return _store(Path(directory.name, "rechecks", f"{tid}.log").as_posix())


def _current_review(
    run: dict[str, Any],
    sha: str,
    upstream: list[dict[str, Any]],
    min_start: datetime.datetime | None = None,
) -> bool:
    start = parse_iso_utc(run.get("dispatch_utc"))
    end = parse_iso_utc(run.get("completed_utc"))
    if (not sha or run.get("base_sha") != sha or not start or not end or start > end
            or run.get("output_truncated") or run.get("stopped_by_user")):
        return False
    if min_start and start < min_start:
        return False
    for prior in upstream:
        finished = parse_iso_utc(prior.get("completed_utc"))
        if not finished or start < finished or (start == finished and run["mtime"] < prior["mtime"]):
            return False
    return True


