#!/usr/bin/env python3
"""Tiered parallel test runner for Agent Workflow Monitor (Python 3.10+ stdlib only).

Tiers:
  --static    Tier 0: py_compile (all .py), node --check (frontend JS), bash -n (shell scripts)
  --fast      Tier 0 + Tier 1 unit tests + Tier 2 security + frontend JS tests in parallel
              (sets LOOK_LOCK_BROWSER_E2E=0 for fast execution)
  --security  Tier 2: tests/test_security.py
  --e2e       Tier 3: heavy integration/E2E Python modules in parallel subprocesses
              (with LOOK_LOCK_BROWSER_E2E=1)
  --all       Default: Tier 0 fail-fast, then ALL tests/test_*.py modules (sorted heaviest-first)
              concurrently with `node --test --test-concurrency=4 tests/test_frontend.mjs`
"""

from __future__ import annotations

import argparse
import ast
import concurrent.futures
import os
import py_compile
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = REPO_ROOT / "tests"

STATIC_JS_FILES: tuple[str, ...] = (
    "app.js",
    "persistence-pipeline.js",
    "office3d.js",
    "office3d-nav.js",
)

STATIC_SH_GLOBS: tuple[tuple[str, str], ...] = (
    ("scripts", "*.sh"),
    ("skills/codex-persistent-exec/scripts", "*.sh"),
)

SKIP_PY_DIRS: frozenset[str] = frozenset({
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".venv",
    "venv",
    "node_modules",
    "Saved",
    "vendor",
})

TIER2_SECURITY_MODULES: tuple[str, ...] = ("test_security.py",)

TIER3_E2E_MODULES: tuple[str, ...] = (
    "test_persistence_e2e.py",
    "test_hard_strict_baseline_e2e.py",
    "test_persistence_pipeline.py",
    "test_e2e_pipeline.py",
    "test_server.py",
    "test_codex_worker.py",
    "test_orchestrator.py",
    "test_look_lock_pdf.py",
)

# Heaviest-first static priority weights for LPT bin-packing across parallel workers.
HEAVIEST_FIRST_WEIGHT: dict[str, int] = {
    "tests/test_frontend.mjs": 1000,
    "test_server.py": 950,
    "test_persistence_pipeline.py": 900,
    "test_persistence_e2e.py": 850,
    "test_hard_strict_baseline_e2e.py": 830,
    "test_e2e_pipeline.py": 800,
    "test_orchestrator.py": 750,
    "test_codex_worker.py": 700,
    "test_look_lock_pdf.py": 650,
    "test_security.py": 600,
    "test_runtime_integrity.py": 450,
    "test_reverification.py": 400,
    "test_state_cache.py": 350,
    "test_agent_registry.py": 300,
}

UNITTEST_RAN_RE = re.compile(r"Ran\s+(\d+)\s+tests?\s+in\b")
NODE_TESTS_RE = re.compile(r"(?:^|\n)\s*(?:#|\u2139|i)\s+tests\s+(\d+)\b")


@dataclass
class TaskResult:
    name: str
    tier: str
    status: str  # PASS | FAIL | SKIP
    duration: float
    tests: int = 0
    note: str = ""
    output: str = ""


@dataclass
class SubprocessTask:
    name: str
    tier: str
    cmd: list[str]
    env_overrides: dict[str, str] = field(default_factory=dict)
    weight: int = 100
    kind: str = "unittest"  # unittest | node


def _discover_python_files() -> list[Path]:
    found: list[Path] = []
    for root, dirs, files in os.walk(REPO_ROOT):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_PY_DIRS and not d.startswith(".tmp"))
        for fname in sorted(files):
            if fname.endswith(".py"):
                found.append(Path(root) / fname)
    return found


def _discover_shell_files() -> list[Path]:
    found: list[Path] = []
    for rel_dir, pattern in STATIC_SH_GLOBS:
        base = REPO_ROOT / rel_dir
        if base.is_dir():
            found.extend(sorted(base.glob(pattern)))
    return found


def _discover_test_py_files() -> list[Path]:
    if not TESTS_DIR.is_dir():
        return []
    return sorted(p for p in TESTS_DIR.glob("test_*.py") if p.is_file())


def _module_weight(path: Path) -> int:
    if path.name in HEAVIEST_FIRST_WEIGHT:
        return HEAVIEST_FIRST_WEIGHT[path.name]
    try:
        return min(299, max(10, path.stat().st_size // 512))
    except OSError:
        return 100


def _run_py_compile() -> TaskResult:
    t0 = time.perf_counter()
    py_files = _discover_python_files()
    errors: list[str] = []
    for p in py_files:
        try:
            py_compile.compile(str(p), doraise=True)
        except py_compile.PyCompileError as exc:
            errors.append(str(exc))
        except OSError as exc:
            errors.append(f"{p}: {exc}")
    elapsed = time.perf_counter() - t0
    if errors:
        return TaskResult(
            name="static:py_compile",
            tier="T0",
            status="FAIL",
            duration=elapsed,
            tests=len(py_files),
            output="\n".join(errors),
        )
    return TaskResult(
        name="static:py_compile",
        tier="T0",
        status="PASS",
        duration=elapsed,
        tests=len(py_files),
    )


def _run_node_check() -> TaskResult:
    t0 = time.perf_counter()
    node_bin = shutil.which("node")
    if not node_bin:
        return TaskResult(
            name="static:node --check",
            tier="T0",
            status="SKIP",
            duration=time.perf_counter() - t0,
            note="node not found on PATH",
        )
    errors: list[str] = []
    checked = 0
    for rel in STATIC_JS_FILES:
        target = REPO_ROOT / rel
        if not target.is_file():
            errors.append(f"Missing JS file: {rel}")
            continue
        checked += 1
        proc = subprocess.run(
            [node_bin, "--check", rel],
            cwd=str(REPO_ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            msg = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
            errors.append(f"[{rel}] {msg}")
    elapsed = time.perf_counter() - t0
    if errors:
        return TaskResult(
            name="static:node --check",
            tier="T0",
            status="FAIL",
            duration=elapsed,
            tests=checked,
            output="\n".join(errors),
        )
    return TaskResult(
        name="static:node --check",
        tier="T0",
        status="PASS",
        duration=elapsed,
        tests=checked,
    )


def _find_working_bash() -> str | None:
    """Locate a working bash executable (preferring Git Bash over uninitialized WSL stub on Windows)."""
    candidates: list[str] = []
    if os.name == "nt":
        for known in (
            r"C:\Program Files\Git\usr\bin\bash.exe",
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files (x86)\Git\usr\bin\bash.exe",
        ):
            if Path(known).is_file():
                candidates.append(known)
    found = shutil.which("bash")
    if found and found not in candidates:
        candidates.append(found)
    for cand in candidates:
        try:
            probe = subprocess.run(
                [cand, "-n", "-c", "true"],
                cwd=str(REPO_ROOT),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=10,
                check=False,
            )
            if probe.returncode == 0:
                return cand
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def _run_bash_check() -> TaskResult:
    t0 = time.perf_counter()
    sh_files = _discover_shell_files()
    if not sh_files:
        return TaskResult(
            name="static:bash -n",
            tier="T0",
            status="SKIP",
            duration=time.perf_counter() - t0,
            note="no shell scripts found",
        )
    bash_bin = _find_working_bash()
    if not bash_bin:
        return TaskResult(
            name="static:bash -n",
            tier="T0",
            status="SKIP",
            duration=time.perf_counter() - t0,
            note="bash not available",
        )
    errors: list[str] = []
    for p in sh_files:
        rel_posix = p.relative_to(REPO_ROOT).as_posix()
        proc = subprocess.run(
            [bash_bin, "-n", rel_posix],
            cwd=str(REPO_ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            msg = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
            errors.append(f"[{rel_posix}] {msg}")
    elapsed = time.perf_counter() - t0
    if errors:
        return TaskResult(
            name="static:bash -n",
            tier="T0",
            status="FAIL",
            duration=elapsed,
            tests=len(sh_files),
            output="\n".join(errors),
        )
    return TaskResult(
        name="static:bash -n",
        tier="T0",
        status="PASS",
        duration=elapsed,
        tests=len(sh_files),
    )


def run_tier0_static() -> list[TaskResult]:
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        futs = [
            pool.submit(_run_py_compile),
            pool.submit(_run_node_check),
            pool.submit(_run_bash_check),
        ]
        return [f.result() for f in futs]


def _parse_test_count(kind: str, combined: str) -> int:
    if kind == "unittest":
        matches = UNITTEST_RAN_RE.findall(combined)
        return sum(int(m) for m in matches) if matches else 0
    if kind == "node":
        matches = NODE_TESTS_RE.findall(combined)
        return int(matches[-1]) if matches else 0
    return 0


def _run_subprocess_task(task: SubprocessTask) -> TaskResult:
    t0 = time.perf_counter()
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env.update(task.env_overrides)
    try:
        proc = subprocess.run(
            task.cmd,
            cwd=str(REPO_ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError as exc:
        elapsed = time.perf_counter() - t0
        return TaskResult(
            name=task.name,
            tier=task.tier,
            status="FAIL",
            duration=elapsed,
            output=f"Command not found: {exc}",
        )
    elapsed = time.perf_counter() - t0
    combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
    count = _parse_test_count(task.kind, combined)
    status = "PASS" if proc.returncode == 0 else "FAIL"
    return TaskResult(
        name=task.name,
        tier=task.tier,
        status=status,
        duration=elapsed,
        tests=count,
        output=combined if status != "PASS" else "",
    )


SHARDED_MODULES: dict[str, int] = {
    "test_persistence_e2e.py": 2,
}


def _discover_unittest_targets(path: Path) -> list[str]:
    """Use AST to discover TestCase methods in a test module without importing it."""
    mod_name = f"tests.{path.stem}"
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return []
    targets: list[str] = []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        for item in node.body:
            if isinstance(item, ast.FunctionDef) and item.name.startswith("test_"):
                targets.append(f"{mod_name}.{node.name}.{item.name}")
    return targets


def _make_unittest_tasks(
    path: Path,
    tier: str,
    env_overrides: dict[str, str] | None = None,
    *,
    workers: int = 1,
) -> list[SubprocessTask]:
    shards = SHARDED_MODULES.get(path.name, 1) if workers >= 2 else 1
    if shards > 1:
        targets = _discover_unittest_targets(path)
        if len(targets) >= shards * 2:
            buckets: list[list[str]] = [[] for _ in range(shards)]
            for idx, tgt in enumerate(targets):
                buckets[idx % shards].append(tgt)
            base_weight = _module_weight(path)
            return [
                SubprocessTask(
                    name=f"tests/{path.name} [{i + 1}/{shards}]",
                    tier=tier,
                    cmd=[sys.executable, "-m", "unittest", *bucket],
                    env_overrides=dict(env_overrides or {}),
                    weight=max(1, base_weight // shards),
                    kind="unittest",
                )
                for i, bucket in enumerate(buckets)
                if bucket
            ]
    return [_make_unittest_task(path, tier, env_overrides)]


def _make_unittest_task(path: Path, tier: str, env_overrides: dict[str, str] | None = None) -> SubprocessTask:
    mod_name = f"tests.{path.stem}"
    return SubprocessTask(
        name=f"tests/{path.name}",
        tier=tier,
        cmd=[sys.executable, "-m", "unittest", mod_name],
        env_overrides=dict(env_overrides or {}),
        weight=_module_weight(path),
        kind="unittest",
    )


def _make_frontend_task(tier: str = "JS") -> tuple[SubprocessTask | None, TaskResult | None]:
    node_bin = shutil.which("node")
    if not node_bin:
        return None, TaskResult(
            name="tests/test_frontend.mjs",
            tier=tier,
            status="FAIL",
            duration=0.0,
            output="node binary not found on PATH; cannot run tests/test_frontend.mjs",
        )
    return (
        SubprocessTask(
            name="tests/test_frontend.mjs",
            tier=tier,
            cmd=[node_bin, "--test", "--test-concurrency=4", "tests/test_frontend.mjs"],
            weight=HEAVIEST_FIRST_WEIGHT["tests/test_frontend.mjs"],
            kind="node",
        ),
        None,
    )


def _run_parallel_tasks(tasks: list[SubprocessTask], max_workers: int) -> list[TaskResult]:
    if not tasks:
        return []
    ordered = sorted(tasks, key=lambda t: (-t.weight, t.name))
    workers = max(1, min(max_workers, len(ordered)))
    results: list[TaskResult] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        fut_map = {pool.submit(_run_subprocess_task, task): task for task in ordered}
        for fut in concurrent.futures.as_completed(fut_map):
            results.append(fut.result())
    # Sort summary cleanly: tier, then slowest-first for visibility
    tier_rank = {"T0": 0, "T1": 1, "T2": 2, "JS": 3, "T3": 4}
    results.sort(key=lambda r: (tier_rank.get(r.tier, 9), -r.duration, r.name))
    return results


def _print_summary(mode: str, results: list[TaskResult], wall_sec: float) -> bool:
    name_w = max(28, *(len(r.name) for r in results)) if results else 28
    header = f"{'Module / Check':<{name_w}}  {'Tier':<4}  {'Status':<6}  {'Tests':>6}  {'Time':>8}  Notes"
    sep = "-" * len(header)
    print(f"\n=== Agent Workflow Monitor Test Runner ({mode}) ===")
    print(header)
    print(sep)
    total_tests = 0
    sum_duration = 0.0
    passed = 0
    failed = 0
    skipped = 0
    for r in results:
        total_tests += r.tests
        sum_duration += r.duration
        if r.status == "PASS":
            passed += 1
        elif r.status == "SKIP":
            skipped += 1
        else:
            failed += 1
        tests_str = str(r.tests) if r.tests > 0 else "-"
        print(f"{r.name:<{name_w}}  {r.tier:<4}  {r.status:<6}  {tests_str:>6}  {r.duration:>7.2f}s  {r.note}")
    print(sep)
    speedup = (sum_duration / wall_sec) if wall_sec > 0.01 else 1.0
    print(
        f"Summary: {passed} passed, {failed} failed, {skipped} skipped | "
        f"{total_tests} checks/tests | wall {wall_sec:.2f}s vs sum {sum_duration:.2f}s ({speedup:.2f}x)"
    )

    failures = [r for r in results if r.status == "FAIL"]
    if failures:
        print("\n=== Failure Details ===")
        for f in failures:
            print(f"\n--- FAIL: {f.name} ({f.duration:.2f}s) ---")
            print(f.output or "(no output captured)")
        return False
    return True


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Tiered parallel test runner for Agent Workflow Monitor."
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--static", action="store_true", help="Tier 0: static syntax checks (py_compile, node --check, bash -n)")
    group.add_argument("--fast", action="store_true", help="Tier 0 + Tier 1 unit + Tier 2 security + frontend JS tests (LOOK_LOCK_BROWSER_E2E=0)")
    group.add_argument("--security", action="store_true", help="Tier 2: security, isolation & transport tests")
    group.add_argument("--e2e", action="store_true", help="Tier 3: heavy integration/E2E modules in parallel (LOOK_LOCK_BROWSER_E2E=1)")
    group.add_argument("--all", action="store_true", help="All tiers (default): Tier 0 fail-fast, then all Python + JS suites in parallel")
    parser.add_argument(
        "--workers",
        type=int,
        default=min(os.cpu_count() or 4, 8),
        help="Maximum parallel worker subprocesses (default: min(cpu_count, 8))",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    workers = max(1, int(args.workers))
    wall_start = time.perf_counter()

    if args.static:
        mode = "--static"
    elif args.fast:
        mode = "--fast"
    elif args.security:
        mode = "--security"
    elif args.e2e:
        mode = "--e2e"
    else:
        mode = "--all"

    all_results: list[TaskResult] = []
    all_py_tests = _discover_test_py_files()
    by_name = {p.name: p for p in all_py_tests}
    e2e_set = set(TIER3_E2E_MODULES)
    sec_set = set(TIER2_SECURITY_MODULES)

    if mode in ("--static", "--fast", "--all"):
        t0_results = run_tier0_static()
        all_results.extend(t0_results)
        t0_failed = any(r.status == "FAIL" for r in t0_results)
        if mode == "--static" or t0_failed:
            ok = _print_summary(mode, all_results, time.perf_counter() - wall_start)
            return 0 if ok else 1

    tasks: list[SubprocessTask] = []

    if mode == "--security":
        for fname in TIER2_SECURITY_MODULES:
            p = by_name.get(fname)
            if p is None:
                all_results.append(TaskResult(name=f"tests/{fname}", tier="T2", status="FAIL", duration=0.0, output="File missing"))
            else:
                tasks.append(_make_unittest_task(p, "T2"))

    elif mode == "--fast":
        fast_env = {"LOOK_LOCK_BROWSER_E2E": "0"}
        # Tier 1 unit tests (everything not exclusively heavy Tier 3; include test_look_lock_pdf with browser gated off)
        for p in all_py_tests:
            if p.name in sec_set:
                tasks.append(_make_unittest_task(p, "T2", fast_env))
            elif p.name not in e2e_set or p.name == "test_look_lock_pdf.py":
                tasks.append(_make_unittest_task(p, "T1", fast_env))
        js_task, js_err = _make_frontend_task("JS")
        if js_err is not None:
            all_results.append(js_err)
        elif js_task is not None:
            tasks.append(js_task)

    elif mode == "--e2e":
        e2e_env = {"LOOK_LOCK_BROWSER_E2E": "1"}
        for fname in TIER3_E2E_MODULES:
            p = by_name.get(fname)
            if p is None:
                all_results.append(TaskResult(name=f"tests/{fname}", tier="T3", status="FAIL", duration=0.0, output="File missing"))
            else:
                tasks.extend(_make_unittest_tasks(p, "T3", e2e_env, workers=workers))

    elif mode == "--all":
        all_env = {"LOOK_LOCK_BROWSER_E2E": "1"}
        for p in all_py_tests:
            if p.name in sec_set:
                tier = "T2"
            elif p.name in e2e_set:
                tier = "T3"
            else:
                tier = "T1"
            tasks.extend(_make_unittest_tasks(p, tier, all_env, workers=workers))
        js_task, js_err = _make_frontend_task("JS")
        if js_err is not None:
            all_results.append(js_err)
        elif js_task is not None:
            tasks.append(js_task)

    all_results.extend(_run_parallel_tasks(tasks, workers))
    ok = _print_summary(mode, all_results, time.perf_counter() - wall_start)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
