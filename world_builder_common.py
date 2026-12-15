"""Shared World Builder contracts. Git probes fail closed; paths are never shell syntax."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Sequence

if os.name == 'posix':
    import fcntl

APP_DIR = Path(__file__).resolve().parent
DISPATCHER_SCRIPT = APP_DIR / 'world_builder_dispatch.py'
MIN_DURATION_SEC = 900
MAX_DURATION_SEC = DEFAULT_DURATION_SEC = 3600
MIN_WORKERS_CAP = 1
MAX_WORKERS_CAP = DEFAULT_WORKERS_CAP = 8
DEFAULT_BLENDER_SEMAPHORE = 4
DEFAULT_LEAD_PROVIDER = 'openai-codex'
DEFAULT_LEAD_MODEL = 'gpt-6.3-astra'
DEFAULT_LEAD_THINKING = 'high'
DEV_BRANCH_RE = re.compile(r'^v\d+\.\d+\.\d+(?:[-.][0-9A-Za-z]+)*-(?:spec|impl)\b')
TAG_RE = re.compile(r'v\d+\.\d+\.\d+-worldbuild(?:\.\d+)?')
PREVIEW_EXTS = {'.png', '.jpg', '.jpeg', '.webp', '.gif'}
TWOM_ALLOW_PATHS = ['ArtSource/', 'Staging/', 'Content/Environment/', 'Content/Data/', 'tools/dcc/',
                    'tools/city/', 'tools/art/', 'tools/terrain/', 'tools/ue_import/', 'Saved/Previews/', 'VERSION']
TWOM_DENY_PATHS = ['Source/', 'Config/', 'quality-gates/', 'docs/specs/', 'docs/decisions.md',
                   'tests/playtest/baselines/', 'tools/orchestrator/', 'TheWindsOfMurim.uproject', '.github/']
GENERIC_ALLOW_PATHS = ['ArtSource/', 'Staging/', 'Assets/', 'Content/', 'assets/', 'content/',
                       'world/', 'levels/', 'maps/', 'Saved/Previews/', 'VERSION']
GENERIC_DENY_PATHS = [*TWOM_DENY_PATHS, 'src/', 'config/']


def utc_now_iso() -> str:
    return iso_time(time.time())


def iso_time(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def parse_iso(value: str | None) -> float | None:
    try:
        value = value.strip()
        return dt.datetime.fromisoformat(value.removesuffix('Z') + ('+00:00' if value.endswith('Z') else '')).timestamp()
    except (ValueError, AttributeError, OverflowError, OSError):
        return None


def atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False, encoding='utf-8') as tmp:
        try:
            json.dump(payload, tmp, indent=2)
            tmp.write('\n')
            tmp.close()
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def read_json_safe(path: Path, default=None):
    try:
        if path.is_file() and not path.is_symlink():
            return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        pass
    return default


def append_event(run_dir: Path, event_type: str, message: str = '', **details) -> dict:
    record = {'ts': utc_now_iso(), 'type': event_type, 'message': message}
    if details:
        record['details'] = details
    with (run_dir / 'events.jsonl').open('a', encoding='utf-8') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.write(json.dumps(record) + '\n')
    return record


def tail(path: Path, size: int) -> str:
    if path.is_symlink() or not path.is_file():
        return ''
    with path.open('rb') as stream:
        stream.seek(max(0, os.fstat(stream.fileno()).st_size - size))
        return stream.read(size).decode('utf-8', errors='replace')


def read_events(run_dir: Path, limit: int = 200) -> list[dict]:
    records = []
    for line in tail(run_dir / 'events.jsonl', 512_000).splitlines()[-limit:]:
        try:
            records.append(json.loads(line))
        except ValueError:
            continue  # first/last record may be partial
    return records


def compute_two_stage_timings(duration_sec: int) -> tuple[int, int, int]:
    hard = max(MIN_DURATION_SEC, min(MAX_DURATION_SEC, duration_sec))
    return hard, hard - 600, 600


def normalize_rel_path(raw: str) -> str | None:
    if not isinstance(raw, str) or not raw or re.search(r'[\x00-\x1f\x7f:*?\[\]]', raw):
        return None
    raw = raw.replace('\\', '/')
    while raw.startswith('./'):
        raw = raw[2:]
    raw = raw.removesuffix('/')
    if any(not part or part != part.strip() or part.endswith('.') or part.casefold() == '.git'
           for part in raw.split('/')):
        return None
    return raw


def path_matches_rule(path: str, rule: str) -> bool:
    root = rule.rstrip('/')
    return path == root or path.startswith(root + '/')


def check_scope_paths(changed_paths: Sequence[str], allow_paths: Sequence[str], deny_paths: Sequence[str]) -> dict:
    allowed, violations = [], []
    for raw in dict.fromkeys(changed_paths):
        path = normalize_rel_path(raw)
        denied = next((r for r in deny_paths if path and path_matches_rule(path.casefold(), r.casefold())), None)
        if not path or path != raw:
            reason = 'unsafe_or_non_relative_path'
        elif denied:
            reason = f'denied_by:{denied}'
        elif path.lower().endswith(('.uproject', '.cpp', '.hpp', '.cs', '.h', '.cxx', '.ini')):
            reason = 'system_or_configuration_file'
        elif not any(path_matches_rule(path, r) for r in allow_paths):
            reason = 'outside_allowlist'
        else:
            allowed.append(path)
            continue
        violations.append({'path': str(raw), 'reason': reason})
    return {'ok': not violations, 'allowed': allowed, 'violations': violations}


def _run_git(cwd: Path, args: Sequence[str], timeout: float = 30) -> tuple[int, str, str]:
    env = {**os.environ, 'GIT_OPTIONAL_LOCKS': '0', 'GIT_TERMINAL_PROMPT': '0'}
    for name in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR'):
        env.pop(name, None)
    try:
        result = subprocess.run(['git', *args], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=timeout, env=env)
        # Byte mode preserves embedded CR/LF on -z path lists. Invalid filenames are never ignored.
        return result.returncode, result.stdout.decode('utf-8'), result.stderr.decode('utf-8', 'replace')
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        return 1, '', str(exc)


def git(cwd: Path, *args: str, timeout=30) -> str:
    rc, out, err = _run_git(cwd, args, timeout)
    if rc:
        raise RuntimeError(f'git {args[0]} failed ({rc}): {(err or out).strip()[:500]}')
    return out


def head(cwd: Path, ref='HEAD') -> str:
    sha = git(cwd, 'rev-parse', '--verify', ref + '^{commit}').strip()
    if not re.fullmatch(r'[0-9a-f]{40,64}', sha):
        raise RuntimeError('Invalid commit ID')
    return sha


def git_common_dir(project: Path) -> Path:
    entry = project / '.git'
    if entry.is_file():
        try:
            prefix, path = entry.read_text().strip().split(': ', 1)
            if prefix == 'gitdir':
                git_dir = project / path
                return (git_dir / (git_dir / 'commondir').read_text().strip()).resolve()
        except (OSError, ValueError):
            pass
    return entry.resolve()


def zpaths(output: str) -> list[str]:
    if output and not output.endswith('\0'):
        raise RuntimeError('Incomplete Git path list')
    return output[:-1].split('\0') if output else []


def dirty_paths(wt: Path) -> list[str]:
    rows = zpaths(git(wt, 'status', '--porcelain=v1', '--no-renames', '--untracked-files=all', '-z'))
    if any(len(row) < 4 or row[2] != ' ' for row in rows):
        raise RuntimeError('Invalid Git status record')
    return [row[3:] for row in rows]


def nonregular_paths(wt: Path, *revs: str) -> list[str]:
    """Reject symlinks and gitlinks before integration, including staged entries."""
    output = git(wt, 'diff', '--raw', '--no-renames', '-z', *revs, '--')
    fields = zpaths(output)
    if len(fields) % 2:
        raise RuntimeError('Invalid Git mode records')
    return [p for info, p in zip(fields[::2], fields[1::2])
            if info.split()[1] not in ('100644', '100755', '000000')]


def _clean_pi_env(extra=None) -> dict[str, str]:
    env = os.environ.copy()
    for var in list(env):
        if var.startswith(('WORKFLOW_WB_', 'PI_SESSION_')) or var in (
                'PI_PROVIDER', 'PI_MODEL', 'PI_REASONING_LEVEL', 'PI_CODING_AGENT', 'AI_AGENT',
                'PI_SUB_AGENT_DEPTH'):
            env.pop(var)
    if '.pi-profile-switch/instances/' in env.get('PI_CODING_AGENT_DIR', ''):
        env.pop('PI_CODING_AGENT_DIR', None)
    if 'PATH' in env:
        env['PATH'] = os.pathsep.join(p for p in env['PATH'].split(os.pathsep) if '.pi-profile-switch/instances/' not in p)
    env.update({k: str(v) for k, v in (extra or {}).items() if v is not None})
    return env


def profile_file(project: Path, role: str) -> Path:
    switch = Path(os.environ.get('PI_PROFILE_SWITCH_DIR') or Path.home() / '.pi-profile-switch')
    for root in (project / '.pi', switch):
        path = root / 'profiles' / f'{role}.json'
        if isinstance(read_json_safe(path), dict):
            return path
    raise ValueError(f'Missing or invalid {role} profile. Install the companion zunsxl/agents profiles.')


def _python_bin_for_repo(project_dir: Path) -> str:
    venv = project_dir / '.venv/bin/python'
    return str(venv) if venv.is_file() else sys.executable


def _validate_command(cmd, name):
    if not isinstance(cmd, list) or not cmd or not all(isinstance(arg, str) and arg and '\0' not in arg for arg in cmd):
        raise ValueError(f'{name} must be a nonempty argv array')


def load_world_builder_config(project_dir: Path) -> dict:
    """Only trusted project checkouts should be launched. Commands are argv arrays, never a shell string."""
    twom = (project_dir / 'TheWindsOfMurim.uproject').is_file() or (project_dir / 'tools/city/build_layout.py').is_file()
    python = _python_bin_for_repo(project_dir)
    cfg = dict(preset='the-winds-of-murim' if twom else 'generic', base_branch='main',
               max_workers_cap=MAX_WORKERS_CAP, blender_max_concurrent=DEFAULT_BLENDER_SEMAPHORE,
               provider=DEFAULT_LEAD_PROVIDER, model=DEFAULT_LEAD_MODEL, thinking=DEFAULT_LEAD_THINKING,
               allow_paths=list(TWOM_ALLOW_PATHS if twom else GENERIC_ALLOW_PATHS),
               deny_paths=list(TWOM_DENY_PATHS if twom else GENERIC_DENY_PATHS),
               ue_import_cmd=None, validators=[], package_cmd=None, perf_profile_cmd=None,
               preview_dirs=['Saved/Previews'], config_source='auto-detected')
    if twom:
        # build_layout --check actually invokes validate_layout_files; shuangjin_v3_validate is a library.
        for name, script, args in (
            ('city-layout', 'tools/city/build_layout.py', ['--check']),
            ('lint-art', 'tools/art/lint_art.py', ['--spec', 'docs/specs/{base_version}-technical-spec.md']),
            ('quality-gates', 'quality-gates/run_gates.py', ['art-inventory', 'art-quality', 'security-privacy',
                'code-quality', 'correctness-maintainability', '--spec', 'docs/specs/{base_version}-technical-spec.md',
                '--product-spec', 'docs/specs/{base_version}.md', '--base', '{base_sha}', '--head', 'HEAD']),
        ):
            if (project_dir / script).is_file():
                cfg['validators'].append({'name': name, 'cmd': [python, script, *args]})
        if (project_dir / 'tools/ue_import/run_ue_steps.py').is_file():
            ue_steps = [
                p for p in (
                    'tools/ue_import/import_shuangjin_assets.py',
                    'tools/ue_import/build_shuangjin_materials_vfx.py',
                    'tools/ue_import/assemble_shuangjin.py',
                )
                if (project_dir / p).is_file()
            ]
            if ue_steps:
                cfg['ue_import_cmd'] = [
                    python, 'tools/ue_import/run_ue_steps.py',
                    '--steps', ','.join(ue_steps),
                    '--diff-base', '{base_sha}',
                ]
        if (project_dir / 'tools/perf/run_perf_profile.py').is_file():
            cfg['perf_profile_cmd'] = [python, 'tools/perf/run_perf_profile.py', '--run-playtest',
                                       '--spec', 'docs/specs/{base_version}-technical-spec.md', '--base', '{base_sha}']

    config_file = project_dir / '.pi/world-builder.json'
    if config_file.exists() or config_file.is_symlink():
        overrides = read_json_safe(config_file)
        if not isinstance(overrides, dict):
            raise ValueError('Invalid .pi/world-builder.json; expected a JSON object')
        unknown = set(overrides) - (set(cfg) - {'preset', 'config_source'})
        if unknown:
            raise ValueError('Unknown World Builder options: ' + ', '.join(sorted(unknown)))
        cfg.update(overrides)
        cfg['config_source'] = '.pi/world-builder.json'

    for name, limit in [('max_workers_cap', MAX_WORKERS_CAP), ('blender_max_concurrent', DEFAULT_BLENDER_SEMAPHORE)]:
        if type(cfg[name]) is not int or cfg[name] < 1:
            raise ValueError(f'Invalid {name}')
        cfg[name] = min(limit, cfg[name])
    for key in ('allow_paths', 'deny_paths', 'preview_dirs'):
        rules = cfg[key]
        if (not isinstance(rules, list) or (key == 'allow_paths' and not rules)
                or any(not isinstance(p, str) or normalize_rel_path(p) != p.removesuffix('/') for p in rules)):
            raise ValueError(f'Invalid {key}: supply literal relative paths')
    if twom and not check_scope_paths([p.rstrip('/') for p in cfg['allow_paths']], TWOM_ALLOW_PATHS, TWOM_DENY_PATHS)['ok']:
        raise ValueError('Project configuration cannot expand the Shuangjin scope')
    required_denials = TWOM_DENY_PATHS if twom else GENERIC_DENY_PATHS
    cfg['deny_paths'] = list(dict.fromkeys([*required_denials, '.pi/', '.agents/', *cfg['deny_paths']]))
    if 'VERSION' not in cfg['allow_paths']:
        cfg['allow_paths'].append('VERSION')  # monitor only; dispatcher explicitly rejects this lease
    if not check_scope_paths(['VERSION'], cfg['allow_paths'], cfg['deny_paths'])['ok']:
        raise ValueError('VERSION must be writable by the monitor')
    if any(not path_matches_rule(p, 'Saved/Previews') for p in cfg['preview_dirs']):
        raise ValueError('Preview directories must be inside Saved/Previews')
    if not isinstance(cfg['base_branch'], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]*', cfg['base_branch']):
        raise ValueError('Invalid base branch')
    if (cfg['provider'], cfg['model'], cfg['thinking']) != (DEFAULT_LEAD_PROVIDER, DEFAULT_LEAD_MODEL, DEFAULT_LEAD_THINKING):
        raise ValueError('Unsupported Lead route; use openai-codex/gpt-6.3-astra with high thinking effort')
    for key in ('ue_import_cmd', 'package_cmd', 'perf_profile_cmd'):
        if cfg[key] is not None:
            _validate_command(cfg[key], key)
    if not isinstance(cfg['validators'], list):
        raise ValueError('validators must be a list')
    names = set()
    for check in cfg['validators']:
        name = check.get('name') if isinstance(check, dict) else None
        if not isinstance(name, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}', name) or name in names:
            raise ValueError('Validators must have distinct, safe names')
        names.add(name)
        _validate_command(check.get('cmd'), name)
    return cfg
