import datetime
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import server


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _read_branch_sha(repo: Path, branch: str) -> str:
    ref_file = repo / ".git" / "refs" / "heads" / branch
    if ref_file.is_file():
        sha = ref_file.read_text(encoding="utf-8").strip()
        if sha:
            return sha
    return _git(repo, "rev-parse", branch)


def _init_git_repo(repo: Path) -> str:
    _git(repo, "init", "-q", "-b", "main")
    with (repo / ".git" / "config").open("a", encoding="utf-8", newline="\n") as fh:
        fh.write("[user]\n\temail = e2e@example.com\n\tname = E2E Pipeline\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial commit")
    return _read_branch_sha(repo, "main")


def _merge_ticket(repo: Path, ver: Path, tid: str, stamp: str, run_id: str) -> str:
    """Integrate a real branch and log its dispatch from the pre-merge SHA."""
    impl = ver.name + "-impl"
    branch = f"{impl}-{tid}"
    base = _read_branch_sha(repo, impl)
    _git(repo, "checkout", "-qB", branch, base)
    (repo / tid).write_text(run_id)
    _git(repo, "add", tid)
    _git(repo, "commit", "-qm", f"{tid}: {run_id}")
    _git(repo, "checkout", "-q", impl)
    _git(repo, "merge", "-q", "--no-ff", branch, "-m", f"Merge {branch}")
    _write_run(ver, tid, stamp, base, "Done", run_id=run_id, branch=branch)
    return _read_branch_sha(repo, impl)


def _write_run(ver: Path, tid: str, stamp: str, sha: str, body: str, *, run_id: str = "", branch: str = "", rc: int = 0) -> Path:
    dt = datetime.datetime.strptime(stamp, "%Y%m%d-%H%M%S")
    path = ver / f"{tid}-{stamp}.log"
    path.write_text(
        f"Ticket ID: {tid}\nRun ID: {run_id or path.stem}\nBranch: {branch or ver.name + '-impl'}\n"
        f"Base SHA: {sha}\nDispatch UTC: {dt.isoformat()}Z\n===================================\n{body}\n"
        f"=== ORCHESTRATOR CHILD EXIT code={rc} utc={(dt + datetime.timedelta(seconds=1)).isoformat()}Z ===\n"
    )
    return path


def _http_get_json(base: str, path: str) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(f"{base}{path}", timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _http_post_json(base: str, path: str, payload: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"{base}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-CSRF-Token": server.CSRF_TOKEN},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _reset_server_globals() -> None:
    with server._CACHE_LOCK:
        server._CACHE.clear()
    with server._PR_CACHE_LOCK:
        server._PR_CACHE.clear()
    with server._LOG_META_CACHE_LOCK:
        server._LOG_META_CACHE.clear()
    with server._LOG_TAIL_CACHE_LOCK:
        server._LOG_TAIL_CACHE.clear()
    with server._SPEC_PARSE_CACHE_LOCK:
        server._SPEC_PARSE_CACHE.clear()
    with server._AUTO_START_LOCK:
        server._AUTO_START_STATE["enabled"] = False
        server._AUTO_START_STATE["armed_utc"] = None
        server._AUTO_START_STATE["seen_keys"] = set()
        server._AUTO_START_STATE["handoff_seen_keys"] = set()
        server._AUTO_START_STATE["reset_suppressed"] = {}
        server._AUTO_START_STATE["last_event"] = None
        server._AUTO_START_STATE["stages"] = {sid: False for sid in server.PRIMARY_AUTO_START_STAGES}


def _wait_until(pred, timeout: float = 12.0, interval: float = 0.02) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return bool(pred())


class TestE2EFullPipelineAutonomy(unittest.TestCase):
    """In-depth E2E tests covering every handoff, auto-start toggle, failure point, stall, recovery, and restart."""

    def setUp(self) -> None:
        _reset_server_globals()

    def tearDown(self) -> None:
        _reset_server_globals()

    def _setup_repo_scaffold(self, repo: Path, version: str, with_tech_spec: bool = True) -> None:
        orch = repo / "Saved" / "Logs" / "orchestrator"
        (orch / version).mkdir(parents=True, exist_ok=True)
        (orch / "active").mkdir(parents=True, exist_ok=True)
        (repo / "tools" / "orchestrator").mkdir(parents=True, exist_ok=True)
        (repo / "quality-gates").mkdir(parents=True, exist_ok=True)
        (repo / "quality-gates" / "run_gates.py").write_text("# quality gates\n", encoding="utf-8")
        (repo / "agents").mkdir(parents=True, exist_ok=True)
        for ag in ("product-manager.md", "software-architect.md", "orchestrator.md", "designer.md", "art-reviewer.md", "code-reviewer.md"):
            (repo / "agents" / ag).write_text(f"# {ag}\n", encoding="utf-8")
        (repo / "docs" / "specs").mkdir(parents=True, exist_ok=True)
        (repo / "docs" / "specs" / f"{version}.md").write_text(f"# Product Spec {version}\n", encoding="utf-8")
        if with_tech_spec:
            (repo / "docs" / "specs" / f"{version}-technical-spec.md").write_text(
                "\n".join(
                    [
                        f"# Technical Spec {version}",
                        "",
                        "## Implementation Tickets",
                        "| ID | Title | Owner | Scope | Depends On | ACs | Checks |",
                        "|---|---|---|---|---|---|---|",
                        "| ARCH-001 | Core Module | Implementer | Build core | None | AC-1 | T-CORE-01 |",
                        "| ARCH-002 | Visual Polish | Technical Artist | Polish art | ARCH-001 | AC-2 | LINT-ART-01 |",
                        "",
                        "### Execution Plan",
                        "| Group | Tickets | Parallel | Notes |",
                        "|---|---|---|---|",
                        "| 1 | ARCH-001 | No | Base |",
                        "| 2 | ARCH-002 | No | Dependent |",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

    def _write_autonomous_pipeline_stub(self, repo: Path, invocations_file: Path, hold_dir: Path | None = None) -> Path:
        """Write a realistic pipeline.py subprocess runner that simulates all stages, real git commits/merges/tags, and logs."""
        pipeline_py = repo / "tools" / "orchestrator" / "pipeline.py"
        hold_dir_str = str(hold_dir) if hold_dir else ""
        pipeline_py.write_text(
            "import datetime, json, os, subprocess, sys, time\n"
            "from pathlib import Path\n"
            f"INV = Path({str(invocations_file)!r})\n"
            f"HOLD_DIR = Path({hold_dir_str!r}) if {bool(hold_dir)!r} else None\n"
            "argv = sys.argv[1:]\n"
            "cmd = argv[0] if argv else ''\n"
            "def opt(name, default=''):\n"
            "    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else default\n"
            "def utc():\n"
            "    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')\n"
            "def git(repo, *args):\n"
            "    return subprocess.run(['git', '-C', str(repo), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True).stdout.strip()\n"
            "repo = Path(opt('--repo-root', os.getcwd()))\n"
            "ver = opt('--version', 'v0.2.0')\n"
            "stage = opt('--stage', '')\n"
            "branch = opt('--branch', f'{ver}-spec')\n"
            "mode = opt('--mode', 'start')\n"
            "orch = repo / 'Saved' / 'Logs' / 'orchestrator'\n"
            "ver_dir = orch / ver\n"
            "active_dir = orch / 'active'\n"
            "ver_dir.mkdir(parents=True, exist_ok=True)\n"
            "active_dir.mkdir(parents=True, exist_ok=True)\n"
            "with INV.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'cmd': cmd, 'stage': stage, 'ver': ver, 'branch': branch, 'mode': mode, 'argv': argv, 'pid': os.getpid()}) + '\\n')\n"
            "def wait_hold(name):\n"
            "    if HOLD_DIR:\n"
            "        hf = HOLD_DIR / f'{name}.hold'\n"
            "        while hf.exists():\n"
            "            time.sleep(0.02)\n"
            "def read_state():\n"
            "    sp = ver_dir / 'pipeline-state.json'\n"
            "    if sp.is_file():\n"
            "        return json.loads(sp.read_text(encoding='utf-8'))\n"
            "    return {'version': ver, 'branch': branch, 'status': 'running', 'phase': '', 'runner_pid': os.getpid(), 'stages': {}}\n"
            "def write_state(st):\n"
            "    st['updated_utc'] = utc()\n"
            "    sp = ver_dir / 'pipeline-state.json'\n"
            "    tmp = sp.with_suffix('.json.tmp')\n"
            "    tmp.write_text(json.dumps(st, indent=2), encoding='utf-8')\n"
            "    os.replace(tmp, sp)\n"
            "def write_log(tid, body, rc=0, br='', base_sha='', dispatched=None):\n"
            "    if not base_sha and stage in ('STAGE1-GATES', 'REVIEW-DESIGN', 'REVIEW-ART', 'CODE-REVIEW', 'RELEASE-LOCK'):\n"
            "        base_sha = git(repo, 'rev-parse', f'{ver}-impl')\n"
            "    ts = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d-%H%M%S')\n"
            "    rid = f'{tid}-{ts}-{os.getpid()}'\n"
            "    lp = ver_dir / f'{tid}-{ts}.log'\n"
            "    text = (\n"
            "        f'=== ORCHESTRATOR CHILD DISPATCH ===\\n'\n"
            "        f'Ticket ID:    {tid}\\n'\n"
            "        f'Run ID:       {rid}\\n'\n"
            "        f'Branch:       {br}\\n'\n"
            "        f'Base SHA:     {base_sha}\\n'\n"
            "        f'Dispatch UTC: {dispatched or utc()}\\n'\n"
            "        f'===================================\\n'\n"
            "        f'{body}\\n'\n"
            "        f'=== ORCHESTRATOR CHILD EXIT code={rc} utc={utc()} ===\\n'\n"
            "    )\n"
            "    lp.write_text(text, encoding='utf-8')\n"
            "    return rid, str(lp)\n"
            "if cmd in ('stop', 'stage-stop'):\n"
            "    print(json.dumps({'stopped': True, 'version': ver, 'stage': stage}))\n"
            "    sys.exit(0)\n"
            "if cmd == 'stage-reset':\n"
            "    print(json.dumps({'reset': True, 'version': ver, 'stage': stage}))\n"
            "    sys.exit(0)\n"
            "if cmd == 'run':\n"
            "    # Runs Stage 0 (PRODUCT-MANAGER) and exits with awaiting-architect so server.py handoff takes over\n"
            "    st = read_state()\n"
            "    st['status'] = 'running'\n"
            "    st['phase'] = 'product-manager'\n"
            "    st['runner_pid'] = os.getpid()\n"
            "    st['branch'] = branch\n"
            "    st['stages']['PRODUCT-MANAGER'] = {'status': 'running', 'pid': os.getpid()}\n"
            "    write_state(st)\n"
            "    wait_hold('PRODUCT-MANAGER')\n"
            "    rid, lp = write_log('PRODUCT-MANAGER', '[PM-STEP] COLD-REVIEW: pass=1 status=PASS findings=0\\n[PM-STEP] GATES: PS=PASS AI=PASS\\n[PM-STEP] PUSHED: pushed=yes', 0, branch)\n"
            "    st['stages']['PRODUCT-MANAGER'] = {'status': 'completed', 'pid': None, 'run_id': rid, 'log_file': lp, 'exit_code': 0}\n"
            "    st['stages'].setdefault('SOFTWARE-ARCHITECT', {'status': 'pending'})\n"
            "    st['stages'].setdefault('ORCHESTRATOR', {'status': 'pending'})\n"
            "    st['status'] = 'completed'\n"
            "    st['phase'] = 'awaiting-architect'\n"
            "    st['runner_pid'] = None\n"
            "    write_state(st)\n"
            "    sys.exit(0)\n"
            "if cmd == 'stage-start':\n"
            "    if stage == 'SOFTWARE-ARCHITECT':\n"
            "        st = read_state()\n"
            "        st['status'] = 'running'\n"
            "        st['phase'] = 'architect'\n"
            "        st['runner_pid'] = os.getpid()\n"
            "        st['stages']['SOFTWARE-ARCHITECT'] = {'status': 'running', 'pid': os.getpid()}\n"
            "        write_state(st)\n"
            "        wait_hold('SOFTWARE-ARCHITECT')\n"
            "        spec_f = repo / 'docs' / 'specs' / f'{ver}-technical-spec.md'\n"
            "        if not spec_f.is_file():\n"
            "            spec_f.parent.mkdir(parents=True, exist_ok=True)\n"
            "            spec_f.write_text(\n"
            "                f'# Technical Spec {ver}\\n\\n## Implementation Tickets\\n'\n"
            "                '| ID | Title | Owner | Scope | Depends On | ACs | Checks |\\n'\n"
            "                '|---|---|---|---|---|---|---|\\n'\n"
            "                '| ARCH-001 | Core | Implementer | Build core | None | AC-1 | T-1 |\\n'\n"
            "                '| ARCH-002 | Art | Technical Artist | Polish art | ARCH-001 | AC-2 | T-2 |\\n',\n"
            "                encoding='utf-8',\n"
            "            )\n"
            "        rid, lp = write_log('SOFTWARE-ARCHITECT', '[ARCHITECT-STEP] GATES: RA=PASS SP=PASS\\n[ARCHITECT-STEP] COLD-REVIEW: pass=1 status=PASS findings=0\\n[ARCHITECT-STEP] APPROVED: pushed=yes', 0, branch)\n"
            "        st['stages']['SOFTWARE-ARCHITECT'] = {'status': 'completed', 'pid': None, 'run_id': rid, 'log_file': lp, 'exit_code': 0}\n"
            "        st['stages'].setdefault('ORCHESTRATOR', {'status': 'pending'})\n"
            "        st['status'] = 'completed'\n"
            "        st['phase'] = 'awaiting-orchestrator'\n"
            "        st['runner_pid'] = None\n"
            "        write_state(st)\n"
            "        sys.exit(0)\n"
            "    if stage == 'ORCHESTRATOR':\n"
            "        st = read_state()\n"
            "        st['status'] = 'running'\n"
            "        st['phase'] = 'orchestrator'\n"
            "        st['runner_pid'] = os.getpid()\n"
            "        st['stages']['ORCHESTRATOR'] = {'status': 'running', 'pid': os.getpid()}\n"
            "        write_state(st)\n"
            "        wait_hold('ORCHESTRATOR')\n"
            "        # Create vX.Y.Z-impl branch and merge ARCH-001 + ARCH-002 cleanly\n"
            "        git(repo, 'checkout', '-q', '-B', f'{ver}-impl')\n"
            "        base = git(repo, 'rev-parse', 'HEAD')\n"
            "        for tid, fname in (('ARCH-001', 'core.txt'), ('ARCH-002', 'art.txt')):\n"
            "            dispatch = utc()\n"
            "            tbr = f'{ver}-impl-{tid}'\n"
            "            git(repo, 'checkout', '-q', '-B', tbr, f'{ver}-impl')\n"
            "            (repo / fname).write_text(f'{tid} done\\n', encoding='utf-8')\n"
            "            git(repo, 'add', fname)\n"
            "            git(repo, 'commit', '-q', '-m', f'{tid}: implement {fname}')\n"
            "            git(repo, 'checkout', '-q', f'{ver}-impl')\n"
            "            git(repo, 'merge', '-q', '--no-ff', tbr, '-m', f'Merge {tbr} into {ver}-impl')\n"
            "            write_log(tid, '## Completion Report\\nPASS', 0, tbr, base, dispatch)\n"
            "        rid, lp = write_log('ORCHESTRATOR', 'All DAG tickets merged.', 0, f'{ver}-impl', base)\n"
            "        st['stages']['ORCHESTRATOR'] = {'status': 'completed', 'pid': None, 'run_id': rid, 'log_file': lp, 'exit_code': 0}\n"
            "        st['status'] = 'completed'\n"
            "        st['phase'] = 'orchestrator'\n"
            "        st['runner_pid'] = None\n"
            "        write_state(st)\n"
            "        sys.exit(0)\n"
            "    if stage == 'STAGE1-GATES':\n"
            "        wait_hold('STAGE1-GATES')\n"
            "        write_log(f'QUALITY-GATES-{ver}', '## Gate: Code Quality\\n**Decision:** **PASS**\\n## Gate: Security & Privacy\\n**Decision:** **PASS**', 0, f'{ver}-impl')\n"
            "        sys.exit(0)\n"
            "    if stage == 'REVIEW-DESIGN':\n"
            "        wait_hold('REVIEW-DESIGN')\n"
            "        pt = repo / 'tests' / 'playtest'\n"
            "        pt.mkdir(parents=True, exist_ok=True)\n"
            "        (pt / f'{ver}-visual-review.md').write_text('| PT-01 | ART-1 | View | PASS | Crisp |\\nOverall: PASS\\n', encoding='utf-8')\n"
            "        write_log(f'DESIGN-REVIEW-{ver}', 'Overall: PASS', 0, f'{ver}-impl')\n"
            "        sys.exit(0)\n"
            "    if stage == 'REVIEW-ART':\n"
            "        wait_hold('REVIEW-ART')\n"
            "        pt = repo / 'tests' / 'playtest'\n"
            "        pt.mkdir(parents=True, exist_ok=True)\n"
            "        (pt / f'{ver}-art-review-v1.md').write_text('Overall: PASS\\n| PT-01 | ART-1 | View | PASS | Accurate |\\n', encoding='utf-8')\n"
            "        write_log(f'ART-REVIEW-{ver}', 'Overall: PASS', 0, f'{ver}-impl')\n"
            "        sys.exit(0)\n"
            "    if stage == 'CODE-REVIEW':\n"
            "        wait_hold('CODE-REVIEW')\n"
            "        write_log(f'CODE-REVIEW-{ver}', '## Gate: Code Quality\\n**Decision:** **PASS**\\nVerdict: APPROVED\\nRemaining Findings: 0', 0, f'{ver}-impl-code-review')\n"
            "        sys.exit(0)\n"
            "    if stage == 'RELEASE-LOCK':\n"
            "        wait_hold('RELEASE-LOCK')\n"
            "        if branch in ('main', 'master'):\n"
            "            write_log(f'RELEASE-LOCK-{ver}', 'ERROR: received invalid branch main', 2, branch)\n"
            "            sys.exit(2)\n"
            "        git(repo, 'tag', '-f', ver)\n"
            "        write_log(f'RELEASE-LOCK-{ver}', f'Released {ver} cleanly from {branch}', 0, branch)\n"
            "        sys.exit(0)\n"
            "    # Execution ticket start/resume\n"
            "    wait_hold(stage)\n"
            "    active_f = active_dir / f'{stage}.json'\n"
            "    active_f.write_text(json.dumps({'ticket_id': stage, 'version': ver, 'branch': branch, 'pid': os.getpid()}), encoding='utf-8')\n"
            "    wait_hold(f'{stage}-active')\n"
            "    write_log(stage, f'mode={mode} completed', 0, branch)\n"
            "    active_f.unlink(missing_ok=True)\n"
            "    sys.exit(0)\n",
            encoding="utf-8",
        )
        return pipeline_py

    def test_e2e_autonomous_end_to_end_pr_to_release_via_watcher_loop(self) -> None:
        """Full hands-free E2E flow: New PR -> PM -> SA -> Orchestrator -> Tickets -> Stage 1 (parallel) -> Code Review -> Release Gate via real _automation_watcher_loop."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "auto-e2e"
            self._setup_repo_scaffold(repo, "v0.2.0", with_tech_spec=False)
            _init_git_repo(repo)
            inv_file = root / "invocations.jsonl"
            self._write_autonomous_pipeline_stub(repo, inv_file)

            auto_file = root / "auto-start.json"
            cfg = server.MonitorConfig([repo], [])
            prev_cfg = server.WorkflowHandler.config
            prev_auto_env = os.environ.get("WORKFLOW_AUTO_START_FILE")
            os.environ["WORKFLOW_AUTO_START_FILE"] = str(auto_file)
            server.WorkflowHandler.config = cfg

            # Controlled simulated GitHub PR feed: initially only old PR #10 (v0.1.0); later PR #20 (v0.2.0-spec) opens
            prs_feed: dict[str, object] = {
                "checked_utc": "2026-12-14T00:00:00Z",
                "repo": "zunsxl/auto-e2e",
                "prs": [
                    {
                        "number": 10,
                        "title": "v0.1.0: Old PR",
                        "version": "v0.1.0",
                        "branch": "v0.1.0-spec",
                        "head_sha": "oldsha1",
                        "url": "https://github.com/zunsxl/auto-e2e/pull/10",
                        "has_product_spec": True,
                        "spec_overrides": {},
                        "pipeline_status": "idle",
                        "is_new": True,
                    }
                ],
                "github_versions": ["v0.1.0"],
                "version_meta": {"v0.1.0": {"state": "OPEN", "pr_number": 10, "branch": "v0.1.0-spec", "url": ""}},
                "error": "",
            }

            def fake_fetch_prs(project_dir, orch_dir, force_refresh=False, github_slug=None):
                return server._annotate_prs_with_pipeline_state(prs_feed, orch_dir)

            httpd = server.MonitorHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            port = httpd.server_address[1]
            http_thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            http_thread.start()
            base = f"http://127.0.0.1:{port}"
            stop_watcher = threading.Event()

            try:
                with (
                    mock.patch.object(server, "_parse_github_slug", return_value="zunsxl/auto-e2e"),
                    mock.patch.object(server, "fetch_github_spec_prs", side_effect=fake_fetch_prs),
                    mock.patch.object(server, "HANDOFF_POLL_SEC", 0.05),
                    mock.patch.object(server, "AUTO_START_POLL_SEC", 0.05),
                ):
                    # Arm ALL 8 stages via real HTTP POST /api/automation
                    code, snap = _http_post_json(
                        base,
                        "/api/automation",
                        {"stages": {sid: True for sid in server.PRIMARY_AUTO_START_STAGES}},
                    )
                    self.assertEqual(code, 200)
                    self.assertTrue(snap["enabled"])
                    for sid in server.PRIMARY_AUTO_START_STAGES:
                        self.assertTrue(snap["stages"][sid], f"{sid} should be armed")

                    # Start the REAL background watcher thread
                    watcher = threading.Thread(
                        target=server._automation_watcher_loop,
                        args=(cfg, stop_watcher),
                        daemon=True,
                    )
                    watcher.start()

                    # Old PR #10 was already open before arming -> must NOT launch
                    time.sleep(0.15)
                    self.assertFalse(inv_file.exists(), "Pre-existing PR #10 must NOT auto-start")

                    # Now open BRAND-NEW PR #20 (v0.2.0-spec) -> entire pipeline must flow end-to-end hands-free!
                    prs_feed["prs"] = list(prs_feed["prs"]) + [
                        {
                            "number": 20,
                            "title": "v0.2.0: Autonomous E2E Milestone",
                            "version": "v0.2.0",
                            "branch": "v0.2.0-spec",
                            "head_sha": "newsha20",
                            "url": "https://github.com/zunsxl/auto-e2e/pull/20",
                            "has_product_spec": True,
                            "spec_overrides": {},
                            "pipeline_status": "idle",
                            "is_new": True,
                        }
                    ]
                    prs_feed["github_versions"] = ["v0.2.0", "v0.1.0"]
                    prs_feed["version_meta"] = {
                        "v0.1.0": {"state": "OPEN", "pr_number": 10, "branch": "v0.1.0-spec", "url": ""},
                        "v0.2.0": {"state": "OPEN", "pr_number": 20, "branch": "v0.2.0-spec", "url": ""},
                    }

                    def release_completed() -> bool:
                        with server._CACHE_LOCK:
                            server._CACHE.clear()
                        st_code, st = _http_get_json(base, "/api/state?project=auto-e2e&version=v0.2.0")
                        if st_code != 200:
                            return False
                        by_id = {n["id"]: n for n in st.get("nodes") or []}
                        return (by_id.get("RELEASE-LOCK") or {}).get("status") == "completed"

                    ok = _wait_until(release_completed, timeout=18.0, interval=0.02)
                    stop_watcher.set()
                    watcher.join(timeout=2.0)

                    self.assertTrue(ok, f"Expected full autonomous pipeline to reach RELEASE-LOCK=completed. Invocations: {inv_file.read_text() if inv_file.exists() else 'none'}")

                    with server._CACHE_LOCK:
                        server._CACHE.clear()
                    code, final_state = _http_get_json(base, "/api/state?project=auto-e2e&version=v0.2.0")
                    self.assertEqual(code, 200)
                    by_id = {n["id"]: n for n in final_state["nodes"]}
                    for expected_done in (
                        "PRODUCT-MANAGER",
                        "SOFTWARE-ARCHITECT",
                        "ORCHESTRATOR",
                        "ARCH-001",
                        "ARCH-002",
                        "STAGE1-GATES",
                        "REVIEW-DESIGN",
                        "REVIEW-ART",
                        "CODE-REVIEW",
                        "RELEASE-LOCK",
                    ):
                        self.assertIn(by_id[expected_done]["status"], ("completed", "merged"), f"{expected_done} was {by_id[expected_done]['status']}")

                    self.assertEqual(by_id["ARCH-001"]["status"], "merged")
                    self.assertEqual(by_id["ARCH-002"]["status"], "merged")
                    self.assertEqual(by_id["RELEASE-LOCK"]["stage_details"]["metrics"][0]["value"], "v0.2.0")

                    # Verify exact invocation order & zero duplicate launches & RELEASE-LOCK received v0.2.0-spec (NEVER main!)
                    invocations = [json.loads(line) for line in inv_file.read_text(encoding="utf-8").splitlines() if line.strip()]
                    stage_seq = [
                        ("PR_RUN" if x["cmd"] == "run" else x["stage"])
                        for x in invocations
                    ]
                    self.assertEqual(stage_seq[0], "PR_RUN")
                    self.assertEqual(stage_seq[1], "SOFTWARE-ARCHITECT")
                    self.assertEqual(stage_seq[2], "ORCHESTRATOR")
                    self.assertEqual(set(stage_seq[3:6]), {"STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART"})
                    self.assertEqual(stage_seq[6], "CODE-REVIEW")
                    self.assertEqual(stage_seq[7], "RELEASE-LOCK")
                    self.assertEqual(len(stage_seq), 8, f"Expected exactly 8 stage invocations with 0 duplicates: {stage_seq}")
                    rel_inv = invocations[-1]
                    self.assertEqual(rel_inv["branch"], "v0.2.0-spec", "RELEASE-LOCK must NOT receive branch='main'")
                    # Verify PR #10 was NEVER invoked
                    self.assertTrue(all(x["ver"] == "v0.2.0" for x in invocations))
            finally:
                stop_watcher.set()
                server._terminate_launched_procs(repo / "Saved" / "Logs" / "orchestrator")
                httpd.shutdown()
                httpd.server_close()
                server.WorkflowHandler.config = prev_cfg
                if prev_auto_env is None:
                    os.environ.pop("WORKFLOW_AUTO_START_FILE", None)
                else:
                    os.environ["WORKFLOW_AUTO_START_FILE"] = prev_auto_env

    def test_e2e_auto_start_toggle_gating_pause_resume_and_boot_persistence(self) -> None:
        """Verify each Auto-Start toggle gates its exact handoff boundary, rejects invalid stages with 400, and persists cleanly across boot."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "gate-toggle-repo"
            self._setup_repo_scaffold(repo, "v0.3.0", with_tech_spec=False)
            _init_git_repo(repo)
            inv_file = root / "inv.jsonl"
            self._write_autonomous_pipeline_stub(repo, inv_file)

            auto_file = root / "auto-start.json"
            cfg = server.MonitorConfig([repo], [])
            prev_cfg = server.WorkflowHandler.config
            prev_auto_env = os.environ.get("WORKFLOW_AUTO_START_FILE")
            os.environ["WORKFLOW_AUTO_START_FILE"] = str(auto_file)
            server.WorkflowHandler.config = cfg

            httpd = server.MonitorHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            t.start()

            try:
                # Invalid stage name returns 400
                bad_code, bad_resp = _http_post_json(base, "/api/automation", {"stage": "NOT-A-STAGE", "enabled": True})
                self.assertEqual(bad_code, 400)
                self.assertIn("Unsupported", bad_resp["error"])

                # Start PM manually (all toggles OFF)
                code, res = _http_post_json(
                    base,
                    "/api/pipeline/start",
                    {"project": "gate-toggle-repo", "version": "v0.3.0", "branch": "v0.3.0-spec"},
                )
                self.assertEqual(code, 200)
                self.assertTrue(_wait_until(lambda: (
                    (server.safe_read_json(repo / "Saved/Logs/orchestrator/v0.3.0/pipeline-state.json") or {}).get("phase") == "awaiting-architect"
                )))

                # All toggles OFF -> check_and_auto_start_handoffs MUST NOT launch SA
                self.assertEqual(server.check_and_auto_start_handoffs(cfg), [])

                # Arm ONLY SOFTWARE-ARCHITECT -> SA runs & completes, ORCHESTRATOR stays paused!
                code, snap = _http_post_json(base, "/api/automation", {"stage": "SOFTWARE-ARCHITECT", "enabled": True})
                self.assertEqual(code, 200)
                self.assertTrue(snap["stages"]["SOFTWARE-ARCHITECT"])
                self.assertFalse(snap["stages"]["ORCHESTRATOR"])
                self.assertTrue(_wait_until(lambda: (
                    (server.safe_read_json(repo / "Saved/Logs/orchestrator/v0.3.0/pipeline-state.json") or {}).get("phase") == "awaiting-orchestrator"
                )))
                self.assertEqual(server.check_and_auto_start_handoffs(cfg), [])

                # Arm ORCHESTRATOR -> executes & merges ARCH-001 + ARCH-002; Stage 1 toggles are OFF so Stage 1 stays paused!
                code, _ = _http_post_json(base, "/api/automation", {"stage": "ORCHESTRATOR", "enabled": True})
                self.assertEqual(code, 200)
                self.assertTrue(_wait_until(lambda: (
                    ((server.safe_read_json(repo / "Saved/Logs/orchestrator/v0.3.0/pipeline-state.json") or {}).get("stages") or {}).get("ORCHESTRATOR", {}).get("status") == "completed"
                )))
                self.assertEqual(server.check_and_auto_start_handoffs(cfg), [])

                # Verify Stage 1 nodes are ready and NOT launched yet
                with server._CACHE_LOCK:
                    server._CACHE.clear()
                _, st = _http_get_json(base, "/api/state?project=gate-toggle-repo&version=v0.3.0")
                by_id = {n["id"]: n for n in st["nodes"]}
                for sid in ("STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART"):
                    self.assertEqual(by_id[sid]["status"], "ready")
                    self.assertEqual(by_id[sid]["runs"], [])

                # Arm Stage 1 (all 3) -> completes; CODE-REVIEW stays paused (toggle OFF)
                code, _ = _http_post_json(
                    base,
                    "/api/automation",
                    {"stages": {"STAGE1-GATES": True, "REVIEW-DESIGN": True, "REVIEW-ART": True}},
                )
                self.assertEqual(code, 200)
                self.assertTrue(_wait_until(lambda: (
                    len(list((repo / "Saved/Logs/orchestrator/v0.3.0").glob("ART-REVIEW-*.log"))) == 1
                    and len(list((repo / "Saved/Logs/orchestrator/v0.3.0").glob("DESIGN-REVIEW-*.log"))) == 1
                    and len(list((repo / "Saved/Logs/orchestrator/v0.3.0").glob("QUALITY-GATES-*.log"))) == 1
                )))
                self.assertEqual(server.check_and_auto_start_handoffs(cfg), [])

                # Arm CODE-REVIEW -> completes; RELEASE-LOCK stays paused (toggle OFF)
                code, _ = _http_post_json(base, "/api/automation", {"stage": "CODE-REVIEW", "enabled": True})
                self.assertEqual(code, 200)
                self.assertTrue(_wait_until(lambda: len(list((repo / "Saved/Logs/orchestrator/v0.3.0").glob("CODE-REVIEW-*.log"))) == 1))
                self.assertEqual(server.check_and_auto_start_handoffs(cfg), [])

                # Arm RELEASE-LOCK -> completes and tags v0.3.0
                code, _ = _http_post_json(base, "/api/automation", {"stage": "RELEASE-LOCK", "enabled": True})
                self.assertEqual(code, 200)
                self.assertTrue(_wait_until(lambda: len(list((repo / "Saved/Logs/orchestrator/v0.3.0").glob("RELEASE-LOCK-*.log"))) == 1))
                self.assertEqual(_git(repo, "tag", "-l", "v0.3.0"), "v0.3.0")

                # Arm PRODUCT-MANAGER too, then verify boot-time reload keeps PRODUCT-MANAGER False & restores the other 7!
                _http_post_json(base, "/api/automation", {"stage": "PRODUCT-MANAGER", "enabled": True})
                reloaded = server._load_persisted_auto_start_stages()
                self.assertFalse(reloaded["PRODUCT-MANAGER"], "PRODUCT-MANAGER must default OFF on fresh server boot")
                for sid in server.PRIMARY_AUTO_START_STAGES:
                    if sid != "PRODUCT-MANAGER":
                        self.assertTrue(reloaded[sid], f"{sid} must persist across restart")
            finally:
                server._terminate_launched_procs(repo / "Saved" / "Logs" / "orchestrator")
                httpd.shutdown()
                httpd.server_close()
                server.WorkflowHandler.config = prev_cfg
                if prev_auto_env is None:
                    os.environ.pop("WORKFLOW_AUTO_START_FILE", None)
                else:
                    os.environ["WORKFLOW_AUTO_START_FILE"] = prev_auto_env

    def test_e2e_all_failure_points_block_handoffs_and_remediation_unblocks(self) -> None:
        """Every failure point (PM/SA truncation, 0-commit, WIP tip, failed remediation, FAIL/BLOCKED review verdicts) must block auto-handoff until remediated."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "fail-repo"
            self._setup_repo_scaffold(repo, "v0.4.0", with_tech_spec=True)
            _init_git_repo(repo)
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver = orch / "v0.4.0"
            inv_file = root / "inv.jsonl"
            self._write_autonomous_pipeline_stub(repo, inv_file)

            auto_file = root / "auto-start.json"
            cfg = server.MonitorConfig([repo], [])
            prev_auto_env = os.environ.get("WORKFLOW_AUTO_START_FILE")
            os.environ["WORKFLOW_AUTO_START_FILE"] = str(auto_file)
            launched: list[str] = []

            def fake_launch(**kwargs):
                launched.append(str(kwargs["stage_id"]))
                return 200, {"ok": True, "pid": 5555}

            try:
                for sid in server.PRIMARY_AUTO_START_STAGES:
                    if sid != "PRODUCT-MANAGER":
                        with mock.patch.object(server, "run_stage_action", side_effect=fake_launch):
                            server.set_stage_auto_start(cfg, sid, True)
                launched.clear()

                # F1: PRODUCT-MANAGER fails with output_token_limit -> exposes truncation on pipeline node & blocks SA
                (ver / "PRODUCT-MANAGER-20261214-010000.log").write_text(
                    "=== ORCHESTRATOR CHILD DISPATCH ===\nTicket ID: PRODUCT-MANAGER\nRun ID: pm-fail\n===================================\n"
                    "Response was truncated: model reached its output token limit\n"
                    "=== ORCHESTRATOR CHILD EXIT code=1 utc=2026-12-14T01:02:00Z ===\n",
                    encoding="utf-8",
                )
                (ver / "pipeline-state.json").write_text(
                    json.dumps({
                        "version": "v0.4.0",
                        "branch": "v0.4.0-spec",
                        "status": "failed",
                        "stages": {
                            "PRODUCT-MANAGER": {"status": "failed", "exit_code": 1},
                            "SOFTWARE-ARCHITECT": {"status": "pending"},
                            "ORCHESTRATOR": {"status": "pending"},
                        },
                    }),
                    encoding="utf-8",
                )
                with server._CACHE_LOCK:
                    server._CACHE.clear()
                st = server.collect_state(repo, "fail-repo", [], requested_version="v0.4.0")
                by_id = {n["id"]: n for n in st["nodes"]}
                self.assertEqual(by_id["PRODUCT-MANAGER"]["status"], "failed")
                self.assertTrue(by_id["PRODUCT-MANAGER"]["output_truncated"])
                self.assertEqual(by_id["PRODUCT-MANAGER"]["exit_reason"], "output_token_limit")
                self.assertEqual(by_id["SOFTWARE-ARCHITECT"]["status"], "blocked")
                with mock.patch.object(server, "run_stage_action", side_effect=fake_launch):
                    self.assertEqual(server.check_and_auto_start_handoffs(cfg), [])

                # F2: PM completes (tech-debt style skipped_tech_debt), SA fails with stopReason=length -> blocks ORCH
                (ver / "SOFTWARE-ARCHITECT-20261214-010500.log").write_text(
                    "=== ORCHESTRATOR CHILD DISPATCH ===\nTicket ID: SOFTWARE-ARCHITECT\nRun ID: sa-fail\n===================================\n"
                    "error: stopReason=length\n"
                    "=== ORCHESTRATOR CHILD EXIT code=1 utc=2026-12-14T01:08:00Z ===\n",
                    encoding="utf-8",
                )
                (ver / "pipeline-state.json").write_text(
                    json.dumps({
                        "version": "v0.4.0",
                        "branch": "v0.4.0-spec",
                        "status": "failed",
                        "stages": {
                            "PRODUCT-MANAGER": {"status": "completed", "skipped_tech_debt": True},
                            "SOFTWARE-ARCHITECT": {"status": "failed", "exit_code": 1},
                            "ORCHESTRATOR": {"status": "pending"},
                        },
                    }),
                    encoding="utf-8",
                )
                with server._CACHE_LOCK:
                    server._CACHE.clear()
                st = server.collect_state(repo, "fail-repo", [], requested_version="v0.4.0")
                by_id = {n["id"]: n for n in st["nodes"]}
                self.assertEqual(by_id["SOFTWARE-ARCHITECT"]["status"], "failed")
                self.assertTrue(by_id["SOFTWARE-ARCHITECT"]["output_truncated"])
                self.assertEqual(by_id["ORCHESTRATOR"]["status"], "blocked")
                with mock.patch.object(server, "run_stage_action", side_effect=fake_launch):
                    self.assertEqual(server.check_and_auto_start_handoffs(cfg), [])

                # Mark SA & ORCH completed so we can test execution-layer failure points
                (ver / "pipeline-state.json").write_text(
                    json.dumps({
                        "version": "v0.4.0",
                        "branch": "v0.4.0-spec",
                        "status": "completed",
                        "stages": {
                            "PRODUCT-MANAGER": {"status": "completed"},
                            "SOFTWARE-ARCHITECT": {"status": "completed"},
                            "ORCHESTRATOR": {"status": "completed"},
                        },
                    }),
                    encoding="utf-8",
                )

                # F3: 0-commit branch exit 0 is NOT falsely merged; WIP-tip commit exit 0 is FAILED and blocks Stage 1!
                _git(repo, "checkout", "-q", "-b", "v0.4.0-impl")
                impl_base = _git(repo, "rev-parse", "HEAD")
                _git(repo, "checkout", "-q", "-b", "v0.4.0-impl-ARCH-001")
                _git(repo, "checkout", "-q", "v0.4.0-impl")
                (ver / "ARCH-001-20261214-011000.log").write_text(
                    f"=== ORCHESTRATOR CHILD DISPATCH ===\nTicket ID: ARCH-001\nRun ID: a1\nDispatch UTC: 2026-12-14T01:10:00Z\nBranch: v0.4.0-impl-ARCH-001\nBase SHA: {impl_base}\n"
                    "===================================\n=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-14T01:11:00Z ===\n",
                    encoding="utf-8",
                )
                _git(repo, "checkout", "-q", "-b", "v0.4.0-impl-ARCH-002")
                (repo / "wip.txt").write_text("half done\n", encoding="utf-8")
                _git(repo, "add", "wip.txt")
                _git(repo, "commit", "-q", "-m", "WIP: ARCH-002 checkpoint before resume")
                _git(repo, "checkout", "-q", "v0.4.0-impl")
                (ver / "ARCH-002-20261214-011200.log").write_text(
                    f"=== ORCHESTRATOR CHILD DISPATCH ===\nTicket ID: ARCH-002\nRun ID: a2\nDispatch UTC: 2026-12-14T01:12:00Z\nBranch: v0.4.0-impl-ARCH-002\nBase SHA: {impl_base}\n"
                    "===================================\n=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-14T01:13:00Z ===\n",
                    encoding="utf-8",
                )
                with server._CACHE_LOCK:
                    server._CACHE.clear()
                st = server.collect_state(repo, "fail-repo", [], requested_version="v0.4.0")
                by_id = {n["id"]: n for n in st["nodes"]}
                self.assertNotEqual(by_id["ARCH-001"]["status"], "merged", "0-commit branch must NOT be marked merged")
                self.assertEqual(by_id["ARCH-002"]["status"], "failed", "WIP tip commit must stay failed")
                self.assertEqual(by_id["STAGE1-GATES"]["status"], "blocked")
                with mock.patch.object(server, "run_stage_action", side_effect=fake_launch):
                    self.assertEqual(server.check_and_auto_start_handoffs(cfg), [])

                # Now finish & merge ARCH-001 & ARCH-002 properly, BUT add a failed remediation ARCH-001-FIX -> Stage 1 still blocked!
                for tid, fname in (("ARCH-001", "c1.txt"), ("ARCH-002", "c2.txt")):
                    _git(repo, "checkout", "-q", f"v0.4.0-impl-{tid}")
                    (repo / fname).write_text("done\n", encoding="utf-8")
                    _git(repo, "add", fname)
                    _git(repo, "commit", "-q", "-m", f"{tid}: final commit")
                    _git(repo, "checkout", "-q", "v0.4.0-impl")
                    _git(repo, "merge", "-q", "--no-ff", f"v0.4.0-impl-{tid}", "-m", f"Merge v0.4.0-impl-{tid}")
                (ver / "ARCH-001-FIX-20261214-011500.log").write_text(
                    "=== ORCHESTRATOR CHILD DISPATCH ===\nTicket ID: ARCH-001-FIX\nRun ID: fix1\nRole Profile: implementer\n"
                    "===================================\n=== ORCHESTRATOR CHILD EXIT code=1 utc=2026-12-14T01:16:00Z ===\n",
                    encoding="utf-8",
                )
                with server._CACHE_LOCK:
                    server._CACHE.clear()
                st = server.collect_state(repo, "fail-repo", [], requested_version="v0.4.0")
                by_id = {n["id"]: n for n in st["nodes"]}
                self.assertEqual(by_id["ARCH-001"]["status"], "merged")
                self.assertEqual(by_id["ARCH-002"]["status"], "merged")
                self.assertEqual(by_id["ARCH-001-FIX"]["attached_to"], "ARCH-001")
                self.assertEqual(by_id["ARCH-001-FIX"]["status"], "failed")
                self.assertEqual(by_id["STAGE1-GATES"]["status"], "blocked", "Failed impl remediation must block Stage 1")

                # Fix ARCH-001-FIX -> Stage 1 unlocks!
                sha = _merge_ticket(repo, ver, "ARCH-001-FIX", "20261214-011700", "fix2")
                with server._CACHE_LOCK:
                    server._CACHE.clear()
                with mock.patch.object(server, "run_stage_action", side_effect=fake_launch):
                    server.check_and_auto_start_handoffs(cfg)
                self.assertEqual(sorted(launched), ["REVIEW-ART", "REVIEW-DESIGN", "STAGE1-GATES"])
                launched.clear()

                # F5: Stage 1 stages exit 0 BUT report FAIL verdicts -> MUST be marked failed & MUST NOT unlock CODE-REVIEW!
                pt = repo / "tests" / "playtest"
                pt.mkdir(parents=True, exist_ok=True)
                (pt / "v0.4.0-visual-review.md").write_text(
                    "| PT-01 | ART-1 | View | FAIL | Lighting broken |\nOverall: FAIL\n",
                    encoding="utf-8",
                )
                (pt / "v0.4.0-art-review-v1.md").write_text(
                    "Overall: FAIL\n| PT-01 | ART-1 | View | FAIL | Wrong framing |\n",
                    encoding="utf-8",
                )
                _write_run(ver, "QUALITY-GATES-v0.4.0", "20261214-012000", sha, "## Gate: Code Quality\n**Decision:** **FAIL**")
                for tid in ("DESIGN-REVIEW-v0.4.0", "ART-REVIEW-v0.4.0"):
                    _write_run(ver, tid, "20261214-012000", sha, "Overall: PASS")  # documents still fail
                with server._CACHE_LOCK:
                    server._CACHE.clear()
                st = server.collect_state(repo, "fail-repo", [], requested_version="v0.4.0")
                by_id = {n["id"]: n for n in st["nodes"]}
                self.assertEqual(by_id["STAGE1-GATES"]["status"], "failed")
                self.assertEqual(by_id["REVIEW-DESIGN"]["status"], "failed")
                self.assertEqual(by_id["REVIEW-ART"]["status"], "failed")
                self.assertEqual(by_id["CODE-REVIEW"]["status"], "blocked")
                with mock.patch.object(server, "run_stage_action", side_effect=fake_launch):
                    self.assertEqual(server.check_and_auto_start_handoffs(cfg), [])

                # Remediate Stage 1: gates re-run PASS + visual/art post-remediation addendum PASS,
                # BUT REM1-TA remediation ticket is still failed -> CODE-REVIEW MUST STAY BLOCKED!
                _write_run(ver, "QUALITY-GATES-v0.4.0", "20261214-012500", sha, "## Gate: Code Quality\n**Decision:** **PASS**")
                (pt / "v0.4.0-visual-review.md").write_text(
                    "| PT-01 | ART-1 | View | FAIL | Initial |\n\n## Post-Remediation Addendum\nOverall: PASS\n",
                    encoding="utf-8",
                )
                (pt / "v0.4.0-art-review-v1.md").write_text(
                    "Overall: FAIL\n| PT-01 | ART-1 | View | FAIL | Initial |\n\n## Post-Remediation Addendum\nOverall: PASS\n",
                    encoding="utf-8",
                )
                (ver / "REM1-TA-20261214-012300.log").write_text(
                    "=== ORCHESTRATOR CHILD DISPATCH ===\nTicket ID: REM1-TA\nRun ID: rem1\nRole Profile: technical-artist\n"
                    "===================================\n=== ORCHESTRATOR CHILD EXIT code=1 utc=2026-12-14T01:24:00Z ===\n",
                    encoding="utf-8",
                )
                with server._CACHE_LOCK:
                    server._CACHE.clear()
                st = server.collect_state(repo, "fail-repo", [], requested_version="v0.4.0")
                by_id = {n["id"]: n for n in st["nodes"]}
                self.assertEqual(by_id["REM1-TA"]["attached_to"], "REVIEW-ART")
                self.assertEqual(by_id["CODE-REVIEW"]["status"], "blocked", "Failed REM1-TA must block CODE-REVIEW")

                # The fix changes the implementation: every parallel review must run again.
                sha = _merge_ticket(repo, ver, "REM1-TA", "20261214-012700", "rem2")
                st = server.collect_state(repo, "fail-repo", [], requested_version=ver.name, fresh=True)
                self.assertEqual(next(n for n in st["nodes"] if n["id"] == "CODE-REVIEW")["status"], "blocked")
                for tid in ("QUALITY-GATES-v0.4.0", "DESIGN-REVIEW-v0.4.0", "ART-REVIEW-v0.4.0"):
                    _write_run(ver, tid, "20261214-012900", sha, "Overall: PASS")
                with server._CACHE_LOCK:
                    server._CACHE.clear()
                with mock.patch.object(server, "run_stage_action", side_effect=fake_launch):
                    server.check_and_auto_start_handoffs(cfg)
                self.assertEqual(launched, ["CODE-REVIEW"])
                launched.clear()

                # F6: CODE-REVIEW exits 0 with Verdict: BLOCKED -> MUST NOT unlock RELEASE-LOCK!
                _write_run(ver, "CODE-REVIEW-v0.4.0", "20261214-013000", sha, "Verdict: BLOCKED\nRemaining Findings: 2")
                with server._CACHE_LOCK:
                    server._CACHE.clear()
                st = server.collect_state(repo, "fail-repo", [], requested_version="v0.4.0")
                by_id = {n["id"]: n for n in st["nodes"]}
                self.assertEqual(by_id["CODE-REVIEW"]["status"], "failed")
                self.assertEqual(by_id["RELEASE-LOCK"]["status"], "blocked")
                with mock.patch.object(server, "run_stage_action", side_effect=fake_launch):
                    self.assertEqual(server.check_and_auto_start_handoffs(cfg), [])

                # Re-run CODE-REVIEW with Verdict: APPROVED -> RELEASE-LOCK unlocks and auto-starts!
                _write_run(ver, "CODE-REVIEW-v0.4.0", "20261214-013500", sha,
                           "## Gate: Code Quality\n**Decision:** **PASS**\nVerdict: APPROVED\nRemaining Findings: 0")
                with server._CACHE_LOCK:
                    server._CACHE.clear()
                with mock.patch.object(server, "run_stage_action", side_effect=fake_launch):
                    server.check_and_auto_start_handoffs(cfg)
                self.assertEqual(launched, ["RELEASE-LOCK"])
            finally:
                if prev_auto_env is None:
                    os.environ.pop("WORKFLOW_AUTO_START_FILE", None)
                else:
                    os.environ["WORKFLOW_AUTO_START_FILE"] = prev_auto_env

    def test_worker_exit_is_not_integration_and_noop_approval_is_scoped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "integration"
            ver = repo / "Saved/Logs/orchestrator/v0.4.0"
            self._setup_repo_scaffold(repo, ver.name)
            self._write_autonomous_pipeline_stub(repo, Path(td) / "invocations")
            sha = _init_git_repo(repo)
            impl = ver.name + "-impl"
            _git(repo, "checkout", "-qb", impl)
            approvals = {}
            for tid in ("ARCH-001", "ARCH-002"):
                branch = f"{impl}-{tid}"
                _git(repo, "branch", branch)
                _write_run(ver, tid, "20261214-010000", sha, "approved no-op", run_id=tid, branch=branch)
                approvals[tid] = {"approved": True, "integration_sha": sha, "run_id": tid}

            def stage1():
                state = server.collect_state(repo, repo.name, [], requested_version=ver.name, fresh=True)
                return next(n["status"] for n in state["nodes"] if n["id"] == "STAGE1-GATES")

            self.assertEqual(stage1(), "blocked")
            self.assertEqual(server.run_stage_action(repo, ver.parent, ver.name, "QUALITY-GATES", "start")[0], 409)
            (ver / "approved-noops.json").write_text(json.dumps(approvals))
            self.assertEqual(stage1(), "ready")
            _write_run(ver, "ARCH-002", "20261214-010500", sha, "PASS", branch=impl + "-ARCH-002")
            self.assertEqual(stage1(), "blocked", "approval cannot carry across retries")
            for tid in approvals:
                _git(repo, "checkout", "-q", f"{impl}-{tid}")
                (repo / tid).write_text("local work")
                _git(repo, "add", tid)
                _git(repo, "commit", "-qm", tid)
            _git(repo, "checkout", "-q", impl)
            self.assertEqual(stage1(), "blocked", "branch-local commits cannot satisfy Stage 1")

    def test_current_review_chain_manual_recheck_and_reset_fence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "reviews"
            ver = repo / "Saved/Logs/orchestrator/v0.4.0"
            inv = Path(td) / "invocations"
            self._setup_repo_scaffold(repo, ver.name)
            self._write_autonomous_pipeline_stub(repo, inv)
            _init_git_repo(repo)
            _git(repo, "checkout", "-qb", ver.name + "-impl")
            _merge_ticket(repo, ver, "ARCH-001", "20261214-010000", "one")
            sha = _merge_ticket(repo, ver, "ARCH-002", "20261214-010200", "two")

            def nodes(fresh=True):
                state = server.collect_state(repo, repo.name, [], requested_version=ver.name, fresh=fresh)
                return {n["id"]: n["status"] for n in state["nodes"]}

            def denied(sid, action="start"):
                code, resp = server.run_stage_action(repo, ver.parent, ver.name, sid, action)
                self.assertEqual(code, 409, resp)
                self.assertFalse(inv.exists(), "must reject before spawning")

            for tid in ("REVIEW-ART", "REVIEW-DESIGN", "STAGE1-GATES"):
                _write_run(ver, tid, "20261214-011000", sha, "Overall: PASS")
            _write_run(ver, "CODE-REVIEW", "20261214-012000", sha, "Verdict: APPROVED")
            self.assertEqual(nodes(False)["RELEASE-LOCK"], "ready")
            # A branch supplied by a caller must not override the verified target.
            self.assertEqual(server.run_stage_action(repo, ver.parent, ver.name, "RELEASE-LOCK", "start", branch="main")[0], 409)
            # Stage 1 retry at the same SHA invalidates the earlier code review.
            _write_run(ver, "QUALITY-GATES-v0.4.0", "20261214-012100", sha, "PASS")
            denied("RELEASE-GATE", "resume")
            self.assertEqual(nodes()["RELEASE-LOCK"], "blocked")
            _write_run(ver, "CODE-REVIEW", "20261214-012150", "", "Verdict: APPROVED")
            self.assertEqual(nodes()["RELEASE-LOCK"], "blocked", "missing integration SHA is not success")
            _write_run(ver, "CODE-REVIEW", "20261214-012200", sha, "")
            self.assertEqual(nodes()["CODE-REVIEW"], "failed", "missing verdict is not success")
            _write_run(ver, "CODE-REVIEW", "20261214-012300", sha, "Verdict: APPROVED")
            self.assertEqual(nodes()["RELEASE-LOCK"], "ready")
            _git(repo, "commit", "--allow-empty", "-qm", "new candidate")
            denied("RELEASE-LOCK")
            denied("CODE-REVIEW")
            sha = _git(repo, "rev-parse", "HEAD")
            for tid in ("REVIEW-ART", "REVIEW-DESIGN", "STAGE1-GATES"):
                _write_run(ver, tid, "20261214-012400", sha, "Overall: PASS")
            _write_run(ver, "CODE-REVIEW", "20261214-012500", sha, "Verdict: APPROVED")
            self.assertEqual(nodes()["RELEASE-LOCK"], "ready")
            _write_run(ver, "CODE-REVIEW-FIX", "20261214-012600", sha, "failed", rc=1,
                       branch=ver.name + "-impl-CODE-REVIEW-FIX")
            for stage in server.POST_EXEC_AUTO_START_STAGES:
                denied(stage, "resume")
                server._AUTO_START_STATE["stages"][stage] = True
            with mock.patch.object(server, "run_stage_action") as launch:
                server.check_and_auto_start_handoffs(server.MonitorConfig([repo], []))
                launch.assert_not_called()
            self.assertEqual(server.run_stage_action(repo, ver.parent, ver.name, "CODE-REVIEW-FIX", "reset")[0], 200)
            self.assertFalse(list(ver.glob("CODE-REVIEW-FIX-*.log")))
            self.assertEqual(nodes()["RELEASE-LOCK"], "blocked", "reset does not clear an unresolved fix")

    def test_live_supervisor_orchestrator_does_not_block_or_invalidate_stage1_reviews(self) -> None:
        """A live end-to-end supervisor ORCHESTRATOR must not force Stage 1 to blocked or invalidate reviews after exit."""
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "supervisor"
            ver = repo / "Saved/Logs/orchestrator/v0.4.1"
            self._setup_repo_scaffold(repo, ver.name)
            _init_git_repo(repo)
            _git(repo, "checkout", "-qb", ver.name + "-impl")

            # Supervisor ORCHESTRATOR starts BEFORE tickets & Stage 1 and stays alive.
            orch_log = ver / "ORCHESTRATOR-20261214-005000.log"
            orch_log.parent.mkdir(parents=True, exist_ok=True)
            orch_log.write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID:    ORCHESTRATOR\n"
                "Run ID:       ORCHESTRATOR-20261214-005000-aaaa\n"
                "Attempt:      1\n"
                f"Branch:       {ver.name}-impl\n"
                "Dispatch UTC: 2026-12-14T00:50:00Z\n"
                "===================================\n",
                encoding="utf-8",
            )
            active_dir = ver.parent / "active"
            active_dir.mkdir(parents=True, exist_ok=True)
            orch_active = active_dir / "ORCHESTRATOR.json"
            orch_active.write_text(
                json.dumps({
                    "ticket_id": "ORCHESTRATOR",
                    "run_id": "ORCHESTRATOR-20261214-005000-aaaa",
                    "version": ver.name,
                    "branch": f"{ver.name}-impl",
                    "pid": os.getpid(),
                }),
                encoding="utf-8",
            )
            (ver / "pipeline-state.json").write_text(
                json.dumps({
                    "version": ver.name,
                    "branch": f"{ver.name}-impl",
                    "status": "running",
                    "phase": "orchestrator",
                    "runner_pid": os.getpid(),
                    "stages": {
                        "PRODUCT-MANAGER": {"status": "completed", "exit_code": 0},
                        "SOFTWARE-ARCHITECT": {"status": "completed", "exit_code": 0},
                        "ORCHESTRATOR": {"status": "running", "pid": os.getpid(), "run_id": "ORCHESTRATOR-20261214-005000-aaaa"},
                    },
                }),
                encoding="utf-8",
            )

            _merge_ticket(repo, ver, "ARCH-001", "20261214-010000", "one")
            sha = _merge_ticket(repo, ver, "ARCH-002", "20261214-010200", "two")

            # A failed remediation ticket that was superseded by a merged replacement must not block Stage 1.
            (ver / "REM1-IMP-OLD-20261214-010300.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\n"
                "Ticket ID:    REM1-IMP-OLD\n"
                "Run ID:       REM1-IMP-OLD-20261214-010300-bbbb\n"
                "Attempt:      1\n"
                "Role:         implementer\n"
                f"Branch:       {ver.name}-impl-REM1-IMP-OLD\n"
                f"Base SHA:     {sha}\n"
                "Caused By:    REVIEW-DESIGN\n"
                "Dispatch UTC: 2026-12-14T01:03:00Z\n"
                "===================================\n"
                "failed\n"
                "=== ORCHESTRATOR CHILD EXIT code=1 utc=2026-12-14T01:04:00Z ===\n",
                encoding="utf-8",
            )
            sha = _merge_ticket(repo, ver, "REM1-IMP-NEW", "20261214-010500", "replacement")
            new_log = ver / "REM1-IMP-NEW-20261214-010500.log"
            new_log.write_text(
                new_log.read_text(encoding="utf-8").replace(
                    "Ticket ID: REM1-IMP-NEW\n",
                    "Ticket ID: REM1-IMP-NEW\nSupersedes: REM1-IMP-OLD\n",
                ),
                encoding="utf-8",
            )

            def by_id():
                state = server.collect_state(repo, repo.name, [], requested_version=ver.name, fresh=True)
                return {n["id"]: n for n in state["nodes"]}

            # 1. With all tickets merged and ORCHESTRATOR still running, Stage 1 is ready (not blocked).
            snap = by_id()
            self.assertEqual(snap["ORCHESTRATOR"]["status"], "running")
            for sid in ("STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART"):
                self.assertTrue(snap[sid]["prereqs_met"], f"{sid} prereqs should be met while ORCHESTRATOR is running")
                self.assertEqual(snap[sid]["status"], "ready")

            # 2. Post-exec auto-start must NOT double-dispatch while ORCHESTRATOR is running.
            for stage in server.POST_EXEC_AUTO_START_STAGES:
                server._AUTO_START_STATE["stages"][stage] = True
            with mock.patch.object(server, "run_stage_action") as launch:
                server.check_and_auto_start_handoffs(server.MonitorConfig([repo], []))
                launch.assert_not_called()

            # 3. Stage 1 reviews pass while ORCHESTRATOR is still running -> completed, CODE-REVIEW ready.
            for tid in ("STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART"):
                _write_run(ver, tid, "20261214-011000", sha, "Overall: PASS")
            snap = by_id()
            for sid in ("STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART"):
                self.assertEqual(snap[sid]["status"], "completed")
            self.assertEqual(snap["CODE-REVIEW"]["status"], "ready")
            self.assertTrue(snap["CODE-REVIEW"]["prereqs_met"])

            # 4. CODE-REVIEW passes, then ORCHESTRATOR exits AFTER all reviews -> reviews stay completed.
            _write_run(ver, "CODE-REVIEW", "20261214-012000", sha, "Verdict: APPROVED")
            orch_active.unlink()
            orch_log.write_text(
                orch_log.read_text(encoding="utf-8")
                + "\n=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-14T01:30:00Z ===\n",
                encoding="utf-8",
            )
            (ver / "pipeline-state.json").write_text(
                json.dumps({
                    "version": ver.name,
                    "branch": f"{ver.name}-impl",
                    "status": "completed",
                    "phase": "completed",
                    "stages": {
                        "PRODUCT-MANAGER": {"status": "completed", "exit_code": 0},
                        "SOFTWARE-ARCHITECT": {"status": "completed", "exit_code": 0},
                        "ORCHESTRATOR": {"status": "completed", "exit_code": 0, "run_id": "ORCHESTRATOR-20261214-005000-aaaa"},
                    },
                }),
                encoding="utf-8",
            )
            snap = by_id()
            for sid in ("STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART", "CODE-REVIEW"):
                self.assertEqual(snap[sid]["status"], "completed", f"{sid} must stay completed after ORCHESTRATOR exits")
            self.assertEqual(snap["RELEASE-LOCK"]["status"], "ready")

            # 5. A restarted ORCHESTRATOR run started later supersedes earlier reviews even at the same SHA.
            _write_run(ver, "ORCHESTRATOR", "20261214-020000", sha, "restarted", branch=f"{ver.name}-impl")
            snap = by_id()
            for sid in ("STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART"):
                self.assertEqual(snap[sid]["status"], "ready", f"{sid} should be superseded by restarted ORCHESTRATOR")
            self.assertEqual(snap["CODE-REVIEW"]["status"], "blocked")

    def test_e2e_stall_watchdog_health_cross_version_isolation_and_dead_runner(self) -> None:
        """Verify watchdog healthy/stale/dead-PID states, stall teardown exit markers, dead runner_pid reconciliation, and cross-version isolation."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "stall-repo"
            self._setup_repo_scaffold(repo, "v0.5.0", with_tech_spec=True)
            self._setup_repo_scaffold(repo, "v0.5.1", with_tech_spec=True)
            _init_git_repo(repo)
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver0 = orch / "v0.5.0"
            ver1 = orch / "v0.5.1"
            active_dir = orch / "active"

            # 1. Healthy Watchdog + live stall/alert telemetry on v0.5.1 ARCH-001
            now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            (orch / "watchdog.pid").write_text(f"{os.getpid()} 12345\n", encoding="utf-8")
            (orch / "health.log").write_text(
                f"[{now_iso}] TICK seq=1 active=1 win=1 crash=0 tick_ms=42 win_probe_ok=True\n"
                f"[{now_iso}] TICK seq=2 active=1 win=0 crash=1 tick_ms=118 win_probe_ok=False\n",
                encoding="utf-8",
            )
            (orch / "alerts.log").write_text(
                f"[{now_iso}] WARN_ZERO_FS_PROGRESS ticket=ARCH-001 fs_idle=2400s\n"
                f"[{now_iso}] CRASH_DIALOG_DETECTED pid=4444 name=WerFault.exe\n",
                encoding="utf-8",
            )
            (active_dir / "ARCH-001.json").write_text(
                json.dumps({
                    "ticket_id": "ARCH-001",
                    "version": "v0.5.1",
                    "branch": "v0.5.1-impl-ARCH-001",
                    "pid": os.getpid(),
                    "stall_sec": 600,
                    "max_wall_sec": 3600,
                }),
                encoding="utf-8",
            )
            (orch / "status.json").write_text(
                json.dumps({
                    "state": "RUNNING",
                    "version": "5.1.0",
                    "watchdog_pid": os.getpid(),
                    "interval_sec": 30,
                    "updated_utc": now_iso,
                    "win_probe_ok": False,
                    "crash_dialogs": ["WerFault.exe"],
                    "tickets": {
                        "ARCH-001": {
                            "pid": os.getpid(),
                            "elapsed_sec": 900,
                            "idle_sec": 480,
                            "fs_idle_sec": 480,
                            "bridge_rescues": 2,
                            "pattern_alerts": ["QUOTA_429"],
                        }
                    },
                }),
                encoding="utf-8",
            )
            # v0.5.0 ARCH-001 is already completed -> MUST NOT be bled into by v0.5.1's live ARCH-001!
            (ver0 / "ARCH-001-20261214-001000.log").write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\nTicket ID: ARCH-001\nRun ID: v50-a1\nBranch: v0.5.0-impl-ARCH-001\n"
                "===================================\n=== ORCHESTRATOR CHILD EXIT code=0 utc=2026-12-14T00:15:00Z ===\n",
                encoding="utf-8",
            )
            with server._CACHE_LOCK:
                server._CACHE.clear()
            st_v1 = server.collect_state(repo, "stall-repo", [], requested_version="v0.5.1")
            self.assertTrue(st_v1["watchdog_health"]["healthy"])
            self.assertFalse(st_v1["watchdog_health"]["stale"])
            self.assertFalse(st_v1["watchdog_health"]["win_probe_ok"])
            self.assertEqual(st_v1["watchdog_health"]["crash_dialogs"], ["WerFault.exe"])
            self.assertEqual(len(st_v1["ticks"]), 2)
            self.assertFalse(st_v1["ticks"][1]["win_probe_ok"])
            self.assertEqual(len(st_v1["alerts"]), 2)
            by_v1 = {n["id"]: n for n in st_v1["nodes"]}
            self.assertEqual(by_v1["ARCH-001"]["status"], "running")
            self.assertEqual(by_v1["ARCH-001"]["live"]["idle_sec"], 480)
            self.assertEqual(by_v1["ARCH-001"]["live"]["bridge_rescues"], 2)
            self.assertEqual(by_v1["ARCH-001"]["live"]["pattern_alerts"], ["QUOTA_429"])

            # Cross-version isolation: viewing v0.5.0 must keep ARCH-001 completed (NOT running!)
            with server._CACHE_LOCK:
                server._CACHE.clear()
            st_v0 = server.collect_state(repo, "stall-repo", [], requested_version="v0.5.0")
            by_v0 = {n["id"]: n for n in st_v0["nodes"]}
            self.assertEqual(by_v0["ARCH-001"]["status"], "completed")
            self.assertIsNone(by_v0["ARCH-001"]["live"])

            # 2. Stale Watchdog heartbeat (> 2*interval + 5 = 65s)
            old_iso = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
            (orch / "status.json").write_text(
                json.dumps({
                    "state": "RUNNING",
                    "version": "5.1.0",
                    "watchdog_pid": os.getpid(),
                    "interval_sec": 30,
                    "updated_utc": old_iso,
                    "tickets": {},
                }),
                encoding="utf-8",
            )
            with server._CACHE_LOCK:
                server._CACHE.clear()
            st_stale = server.collect_state(repo, "stall-repo", [], requested_version="v0.5.1")
            self.assertFalse(st_stale["watchdog_health"]["healthy"])
            self.assertTrue(st_stale["watchdog_health"]["stale"])
            self.assertIn("heartbeat stale", st_stale["watchdog_health"]["reason"])

            # 3. Dead Watchdog PID + Watchdog stall kill exit marker (no log footer!)
            (orch / "watchdog.pid").write_text("999998 1\n", encoding="utf-8")
            (active_dir / "ARCH-001.json").unlink(missing_ok=True)
            log_p = ver1 / "ARCH-001-20261214-020000.log"
            log_p.write_text(
                "=== ORCHESTRATOR CHILD DISPATCH ===\nTicket ID: ARCH-001\nRun ID: stall-run-1\nBranch: v0.5.1-impl-ARCH-001\n"
                "===================================\nWorking silently...\n",
                encoding="utf-8",
            )
            (active_dir / "ARCH-001.exit.json").write_text(
                json.dumps({
                    "run_id": "stall-run-1",
                    "exit_code": -15,
                    "completed_utc": now_iso,
                    "log_file": str(log_p),
                    "termination_reason": "stall_timeout",
                }),
                encoding="utf-8",
            )
            (orch / "status.json").write_text(
                json.dumps({
                    "state": "RUNNING",
                    "version": "5.1.0",
                    "watchdog_pid": 999998,
                    "interval_sec": 30,
                    "updated_utc": now_iso,
                    "tickets": {"ARCH-001": {"pid": os.getpid(), "elapsed_sec": 999}},
                }),
                encoding="utf-8",
            )
            # Dead runner_pid in pipeline-state.json must reconcile running -> stopped
            (ver1 / "pipeline-state.json").write_text(
                json.dumps({
                    "version": "v0.5.1",
                    "branch": "v0.5.1-spec",
                    "status": "running",
                    "runner_pid": 999997,
                    "stages": {"ORCHESTRATOR": {"status": "running", "pid": 999996}},
                }),
                encoding="utf-8",
            )
            with server._CACHE_LOCK:
                server._CACHE.clear()
            st_dead = server.collect_state(repo, "stall-repo", [], requested_version="v0.5.1")
            self.assertFalse(st_dead["watchdog_health"]["healthy"])
            self.assertIn("not alive", st_dead["watchdog_health"]["reason"])
            self.assertEqual(st_dead["pipeline_state"]["status"], "stopped")
            by_dead = {n["id"]: n for n in st_dead["nodes"]}
            self.assertEqual(by_dead["ARCH-001"]["status"], "failed", "Dead watchdog status.json must NOT override exited ticket")
            self.assertEqual(by_dead["ARCH-001"]["exit_reason"], "stall_timeout")
            self.assertEqual(by_dead["ARCH-001"]["runs"][-1]["exit_code"], -15)

    def test_e2e_stop_resume_reset_suppression_and_server_restart(self) -> None:
        """Verify live HTTP pipeline/stop, stage start->stop->override->resume, reset suppressing immediate auto-rehijack, and server restart recovery."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "ctrl-repo"
            self._setup_repo_scaffold(repo, "v0.6.0", with_tech_spec=True)
            _init_git_repo(repo)
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver = orch / "v0.6.0"
            hold_dir = root / "holds"
            hold_dir.mkdir()
            inv_file = root / "inv.jsonl"
            self._write_autonomous_pipeline_stub(repo, inv_file, hold_dir=hold_dir)

            auto_file = root / "auto-start.json"
            cfg = server.MonitorConfig([repo], [])
            prev_cfg = server.WorkflowHandler.config
            prev_auto_env = os.environ.get("WORKFLOW_AUTO_START_FILE")
            os.environ["WORKFLOW_AUTO_START_FILE"] = str(auto_file)
            server.WorkflowHandler.config = cfg

            httpd = server.MonitorHTTPServer(("127.0.0.1", 0), server.WorkflowHandler)
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            t.start()

            try:
                # 1. Start pipeline -> hold PRODUCT-MANAGER -> real HTTP POST /api/pipeline/stop terminates real OS process
                (hold_dir / "PRODUCT-MANAGER.hold").write_text("1", encoding="utf-8")
                code, start_r = _http_post_json(
                    base,
                    "/api/pipeline/start",
                    {"project": "ctrl-repo", "version": "v0.6.0", "branch": "v0.6.0-spec"},
                )
                self.assertEqual(code, 200)
                pm_pid = start_r["pid"]
                self.assertTrue(_wait_until(lambda: (ver / "pipeline-state.json").is_file()))
                # Duplicate start must return 409
                dup_code, _ = _http_post_json(
                    base,
                    "/api/pipeline/start",
                    {"project": "ctrl-repo", "version": "v0.6.0", "branch": "v0.6.0-spec"},
                )
                self.assertEqual(dup_code, 409)

                stop_code, stop_r = _http_post_json(
                    base,
                    "/api/pipeline/stop",
                    {"project": "ctrl-repo", "version": "v0.6.0"},
                )
                self.assertEqual(stop_code, 200)
                self.assertTrue(stop_r.get("stopped"))
                self.assertTrue(_wait_until(lambda: not server.pid_alive(pm_pid), timeout=5.0))
                (hold_dir / "PRODUCT-MANAGER.hold").unlink(missing_ok=True)

                # 2. Stage start -> stop -> switch model override -> resume -> verify --mode resume + new model + completes cleanly
                (hold_dir / "ARCH-001-active.hold").write_text("1", encoding="utf-8")
                code, a_start = _http_post_json(
                    base,
                    "/api/stage/action",
                    {"project": "ctrl-repo", "version": "v0.6.0", "stage_id": "ARCH-001", "action": "start", "role": "implementer"},
                )
                self.assertEqual(code, 200)
                self.assertTrue(_wait_until(lambda: (orch / "active" / "ARCH-001.json").is_file()))

                # Simulate SERVER RESTART while ARCH-001 is still live!
                # Clear in-memory launch registry + cache, keep OS child + active/ARCH-001.json alive
                with server._LAUNCH_LOCK:
                    server._ACTIVE_LAUNCHES.clear()
                with server._CACHE_LOCK:
                    server._CACHE.clear()

                # After restart, duplicate start MUST STILL return 409 via active/ARCH-001.json!
                dup_after_restart, _ = _http_post_json(
                    base,
                    "/api/stage/action",
                    {"project": "ctrl-repo", "version": "v0.6.0", "stage_id": "ARCH-001", "action": "start", "role": "implementer"},
                )
                self.assertEqual(dup_after_restart, 409)

                # Stop after restart MUST terminate the pre-restart process & write stopped_by_user=True!
                s_code, s_resp = _http_post_json(
                    base,
                    "/api/stage/action",
                    {"project": "ctrl-repo", "version": "v0.6.0", "stage_id": "ARCH-001", "action": "stop"},
                )
                self.assertEqual(s_code, 200)
                self.assertTrue(s_resp.get("stopped"))
                self.assertTrue(_wait_until(lambda: not (orch / "active" / "ARCH-001.json").exists()))
                exit_m = server.safe_read_json(orch / "active" / "ARCH-001.exit.json") or {}
                self.assertTrue(exit_m.get("stopped_by_user"))
                (hold_dir / "ARCH-001-active.hold").unlink(missing_ok=True)

                # Switch model via /api/pipeline/overrides then Resume ARCH-001
                ov_code, _ = _http_post_json(
                    base,
                    "/api/pipeline/overrides",
                    {
                        "project": "ctrl-repo",
                        "version": "v0.6.0",
                        "role": "implementer",
                        "provider": "openai-codex",
                        "model": "gpt-6.3-astra",
                        "thinking": "medium",
                    },
                )
                self.assertEqual(ov_code, 200)
                res_code, res_r = _http_post_json(
                    base,
                    "/api/stage/action",
                    {
                        "project": "ctrl-repo",
                        "version": "v0.6.0",
                        "stage_id": "ARCH-001",
                        "action": "resume",
                        "role": "implementer",
                        "provider": "openai-codex",
                        "model": "gpt-6.3-astra",
                        "thinking": "medium",
                    },
                )
                self.assertEqual(res_code, 200)
                self.assertTrue(_wait_until(lambda: len(list(ver.glob("ARCH-001-*.log"))) >= 1))
                inv_entries = [json.loads(l) for l in inv_file.read_text(encoding="utf-8").splitlines() if l.strip()]
                resume_inv = [x for x in inv_entries if x["cmd"] == "stage-start" and x["stage"] == "ARCH-001" and x["mode"] == "resume"]
                self.assertEqual(len(resume_inv), 1)
                self.assertIn("gpt-6.3-astra", resume_inv[0]["argv"])

                # 3. Reset suppression: PM=completed, SA=completed, SA Auto-Start=ON -> Reset SA -> MUST NOT auto-rehijack!
                (ver / "pipeline-state.json").write_text(
                    json.dumps({
                        "version": "v0.6.0",
                        "branch": "v0.6.0-spec",
                        "status": "completed",
                        "stages": {
                            "PRODUCT-MANAGER": {"status": "completed", "run_id": "pm-run-1"},
                            "SOFTWARE-ARCHITECT": {"status": "completed", "run_id": "sa-run-1"},
                            "ORCHESTRATOR": {"status": "pending"},
                        },
                    }),
                    encoding="utf-8",
                )
                _http_post_json(base, "/api/automation", {"stage": "SOFTWARE-ARCHITECT", "enabled": True})
                rst_code, rst_r = _http_post_json(
                    base,
                    "/api/stage/action",
                    {"project": "ctrl-repo", "version": "v0.6.0", "stage_id": "SOFTWARE-ARCHITECT", "action": "reset", "role": "software-architect"},
                )
                self.assertEqual(rst_code, 200)
                self.assertTrue(rst_r["reset"])

                # Immediate handoff poll MUST respect explicit Reset and NOT hijack SOFTWARE-ARCHITECT!
                self.assertEqual(server.check_and_auto_start_handoffs(cfg), [])

                # Once upstream PM re-runs with a NEW run_id ("pm-run-2"), SOFTWARE-ARCHITECT MUST auto-start automatically!
                ps = server.safe_read_json(ver / "pipeline-state.json")
                ps["stages"]["PRODUCT-MANAGER"]["run_id"] = "pm-run-2"
                (ver / "pipeline-state.json").write_text(json.dumps(ps), encoding="utf-8")
                with server._CACHE_LOCK:
                    server._CACHE.clear()
                evs = server.check_and_auto_start_handoffs(cfg)
                self.assertEqual(len(evs), 1)
                self.assertEqual(evs[0]["stage"], "SOFTWARE-ARCHITECT")
                self.assertTrue(evs[0]["started"])
            finally:
                for hf in hold_dir.glob("*.hold"):
                    hf.unlink(missing_ok=True)
                server._terminate_launched_procs(orch, version="v0.6.0")
                httpd.shutdown()
                httpd.server_close()
                server.WorkflowHandler.config = prev_cfg
                if prev_auto_env is None:
                    os.environ.pop("WORKFLOW_AUTO_START_FILE", None)
                else:
                    os.environ["WORKFLOW_AUTO_START_FILE"] = prev_auto_env

    def test_e2e_github_outage_resilience_conflict_and_deleted_branch_merged(self) -> None:
        """Verify transient gh CLI failure preserves cached PRs/handoffs, 409 PR start doesn't pollute last_event, and deleted-branch truncated merge unlocks Stage 1."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "gh-resil"
            self._setup_repo_scaffold(repo, "v0.7.0", with_tech_spec=True)
            _init_git_repo(repo)
            _git(repo, "remote", "add", "origin", "https://github.com/zunsxl/gh-resil.git")
            orch = repo / "Saved" / "Logs" / "orchestrator"
            ver = orch / "v0.7.0"
            (repo / "tools" / "orchestrator" / "pipeline.py").write_text("# stub\n", encoding="utf-8")

            # 1. Populate valid GitHub PR cache, then simulate gh pr list timeout (empty stdout)
            good_pr_json = json.dumps([
                {
                    "number": 77,
                    "title": "v0.7.0: Resilient",
                    "headRefName": "v0.7.0-spec",
                    "headRefOid": "sha77",
                    "url": "https://github.com/zunsxl/gh-resil/pull/77",
                    "updatedAt": "2026-12-14T00:00:00Z",
                    "author": {"login": "zunsxl"},
                    "isDraft": False,
                    "state": "OPEN",
                }
            ])
            with (
                mock.patch.object(server.shutil, "which", return_value="/usr/bin/gh"),
                mock.patch.object(server, "run_cmd", return_value=good_pr_json),
                mock.patch.object(server, "_fetch_pr_product_spec_text", return_value="# Spec\n"),
            ):
                snap_ok = server.fetch_github_spec_prs(repo, orch, force_refresh=True, github_slug="zunsxl/gh-resil")
            self.assertEqual(snap_ok["github_versions"], ["v0.7.0"])
            self.assertEqual(snap_ok["error"], "")

            # Now gh times out -> returns empty string -> MUST preserve v0.7.0 AND report error!
            with (
                mock.patch.object(server.shutil, "which", return_value="/usr/bin/gh"),
                mock.patch.object(server, "run_cmd", return_value=""),
            ):
                snap_err = server.fetch_github_spec_prs(repo, orch, force_refresh=True, github_slug="zunsxl/gh-resil")
            self.assertEqual(snap_err["github_versions"], ["v0.7.0"])
            self.assertTrue(bool(snap_err["error"]))

            # 2. 409 Conflict during check_and_auto_start_new_prs must NOT pollute last_event with an error
            auto_file = root / "auto-start.json"
            cfg = server.MonitorConfig([repo], [])
            prev_auto_env = os.environ.get("WORKFLOW_AUTO_START_FILE")
            os.environ["WORKFLOW_AUTO_START_FILE"] = str(auto_file)
            try:
                with mock.patch.object(server, "fetch_github_spec_prs", return_value={"prs": [], "github_versions": [], "error": ""}):
                    server.set_automation_enabled(cfg, True)
                with (
                    mock.patch.object(server, "fetch_github_spec_prs", return_value=snap_ok),
                    mock.patch.object(server, "start_pipeline_run", return_value=(409, {"error": "Already running"})),
                ):
                    evs = server.check_and_auto_start_new_prs(cfg, force_refresh=True)
                self.assertEqual(evs, [])
                self.assertIsNone(server.get_automation_snapshot()["last_event"])

                # 3. Deleted-branch truncated merge unlocks Stage 1!
                _git(repo, "checkout", "-q", "-b", "v0.7.0-impl")
                impl_base = _git(repo, "rev-parse", "HEAD")
                now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                for tid, fname in (("ARCH-001", "d1.txt"), ("ARCH-002", "d2.txt")):
                    tbr = f"v0.7.0-impl-{tid}"
                    _git(repo, "checkout", "-q", "-b", tbr)
                    (repo / fname).write_text("ok\n", encoding="utf-8")
                    _git(repo, "add", fname)
                    _git(repo, "commit", "-q", "-m", f"{tid}: work")
                    _git(repo, "checkout", "-q", "v0.7.0-impl")
                    _git(repo, "merge", "-q", "--no-ff", tbr, "-m", f"Merge branch '{tbr}' into v0.7.0-impl")
                    # Delete ticket branch after merge!
                    _git(repo, "branch", "-D", tbr)
                (ver / "ARCH-001-20261214-030000.log").write_text(
                    f"=== ORCHESTRATOR CHILD DISPATCH ===\nTicket ID: ARCH-001\nRun ID: del-1\nBranch: v0.7.0-impl-ARCH-001\n"
                    f"Base SHA: {impl_base}\nDispatch UTC: {now_iso}\n===================================\n"
                    "Response was truncated: model reached its output token limit\n"
                    f"=== ORCHESTRATOR CHILD EXIT code=1 utc={now_iso} ===\n",
                    encoding="utf-8",
                )
                (ver / "ARCH-002-20261214-030100.log").write_text(
                    f"=== ORCHESTRATOR CHILD DISPATCH ===\nTicket ID: ARCH-002\nRun ID: del-2\nBranch: v0.7.0-impl-ARCH-002\n"
                    f"Base SHA: {impl_base}\nDispatch UTC: {now_iso}\n===================================\n"
                    f"=== ORCHESTRATOR CHILD EXIT code=0 utc={now_iso} ===\n",
                    encoding="utf-8",
                )
                with server._CACHE_LOCK:
                    server._CACHE.clear()
                with mock.patch.object(server, "fetch_github_spec_prs", return_value=snap_ok):
                    st = server.collect_state(repo, "gh-resil", [], requested_version="v0.7.0")
                by_id = {n["id"]: n for n in st["nodes"]}
                self.assertEqual(by_id["ARCH-001"]["status"], "merged")
                self.assertTrue(by_id["ARCH-001"]["merged_with_warning"])
                self.assertTrue(by_id["ARCH-001"]["output_truncated"])
                self.assertEqual(by_id["ARCH-002"]["status"], "merged")
                self.assertEqual(by_id["STAGE1-GATES"]["status"], "ready")

                # Handoff MUST still trigger even during a transient GitHub outage (snap_err preserves v0.7.0)!
                launched = []
                with (
                    mock.patch.object(server, "fetch_github_spec_prs", return_value=snap_err),
                    mock.patch.object(server, "run_stage_action", side_effect=lambda **kw: (launched.append(kw["stage_id"]), (200, {"ok": True, "pid": 9001}))[1]),
                ):
                    server.set_stage_auto_start(cfg, "STAGE1-GATES", True)
                self.assertEqual(launched, ["STAGE1-GATES"])

                # An earlier named merge is not evidence for a new attempt
                # dispatched from the post-merge base after branch deletion.
                sha = _git(repo, "rev-parse", "HEAD")
                _write_run(ver, "ARCH-001", "20301214-030000", sha, "no work", branch="v0.7.0-impl-ARCH-001")
                with mock.patch.object(server, "fetch_github_spec_prs", return_value=snap_ok):
                    st = server.collect_state(repo, "gh-resil", [], requested_version=ver.name, fresh=True)
                self.assertEqual(next(n for n in st["nodes"] if n["id"] == "STAGE1-GATES")["status"], "blocked")
            finally:
                if prev_auto_env is None:
                    os.environ.pop("WORKFLOW_AUTO_START_FILE", None)
                else:
                    os.environ["WORKFLOW_AUTO_START_FILE"] = prev_auto_env


if __name__ == "__main__":
    unittest.main()
