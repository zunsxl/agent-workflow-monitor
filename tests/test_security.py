#!/usr/bin/env python3
"""Tier 2 security, isolation, HTTP transport, and route regression tests.

Uses a single class-scoped MonitorHTTPServer (poll_interval=0.02) so the entire
security gate executes deterministically in ~1-2 seconds with zero live network calls.
"""

from __future__ import annotations

import base64
import contextlib
import gzip
import http.client
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http import HTTPStatus
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parents[1]
ORCH_DIR = ROOT_DIR / "orchestrator"
ART_DIR = ROOT_DIR / "tools" / "art"
for _p in (ROOT_DIR, ORCH_DIR, ART_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import audit as orch_audit  # noqa: E402
import build_look_lock_pdf as look_pdf  # noqa: E402
import common as orch_common  # noqa: E402
import persistence_pipeline  # noqa: E402
import run_look_lock as look_run  # noqa: E402
import server  # noqa: E402
from server.services import audit_service, files_service, projects_service  # noqa: E402

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class _QuietWorkflowHandler(server.WorkflowHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


class TestSecurityAndTransport(unittest.TestCase):
    """HTTP-level security, isolation, transport, and untested route regression tests."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp_root = Path(cls._tmp.name)
        cls.scan_root = cls.tmp_root / "projects"
        cls.scan_root.mkdir(parents=True)

        cls.project_dir = cls.scan_root / "alpha-proj"
        cls.project_dir.mkdir(parents=True)
        (cls.project_dir / ".git").mkdir()
        (cls.project_dir / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (cls.project_dir / ".git" / "config").write_text("[core]\n\trepositoryformatversion = 0\n", encoding="utf-8")

        cls.orch_dir = cls.project_dir / "Saved" / "Logs" / "orchestrator"
        ver_dir = cls.orch_dir / "v0.2.0"
        (ver_dir / "briefs").mkdir(parents=True)
        (ver_dir / "TASK-001.log").write_text("Ticket ID: TASK-001\nRun ID: run-1\nhello log\n", encoding="utf-8")
        (ver_dir / "briefs" / "TASK-001.md").write_text("# Brief TASK-001\n", encoding="utf-8")

        # Secret file outside orch_dir and allowed media prefixes
        (cls.project_dir / "secret.txt").write_text("TOP_SECRET_DATA\n", encoding="utf-8")
        (cls.project_dir / "private.png").write_bytes(TINY_PNG)

        # Allowed media fixture
        ref_dir = cls.project_dir / "docs" / "references" / "v0.2.0"
        ref_dir.mkdir(parents=True)
        (ref_dir / "sample.png").write_bytes(TINY_PNG)

        # Symlink inside allowed media prefix pointing outside allowed prefixes
        cls.symlink_created = False
        cls.escape_link = ref_dir / "escape_link.png"
        try:
            os.symlink(cls.project_dir / "private.png", cls.escape_link)
            cls.symlink_created = True
        except OSError:
            cls.symlink_created = False

        # Perf harness script fixture
        perf_script = cls.project_dir / "tools" / "perf" / "run_perf_profile.py"
        perf_script.parent.mkdir(parents=True)
        perf_script.write_text("print('perf ok')\n", encoding="utf-8")

        # Isolated shared files directory
        cls.shared_dir = cls.tmp_root / "shared-files"
        cls.shared_dir.mkdir(parents=True)
        cls._prev_files_dir = os.environ.get("WORKFLOW_FILES_DIR")
        os.environ["WORKFLOW_FILES_DIR"] = str(cls.shared_dir)
        files_service._invalidate_shared_files_cache()

        cls._prev_config = server.WorkflowHandler.config
        cls.config = server.MonitorConfig(
            explicit_projects=[cls.project_dir],
            scan_roots=[cls.scan_root],
            github_owner="",
        )
        server.WorkflowHandler.config = cls.config
        cls.project_id = cls.config.get_projects()[0]["id"]

        cls.httpd = server.MonitorHTTPServer(("127.0.0.1", 0), _QuietWorkflowHandler)
        cls.port = cls.httpd.server_address[1]
        cls._thread = threading.Thread(
            target=cls.httpd.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        cls._thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls._thread.join(timeout=2)
        server.WorkflowHandler.config = cls._prev_config
        if cls._prev_files_dir is None:
            os.environ.pop("WORKFLOW_FILES_DIR", None)
        else:
            os.environ["WORKFLOW_FILES_DIR"] = cls._prev_files_dir
        files_service._invalidate_shared_files_cache()
        server._CACHE.clear()
        cls._tmp.cleanup()

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | dict | None = None,
        headers: dict[str, str] | None = None,
        csrf: bool = False,
    ) -> tuple[int, dict[str, str], bytes]:
        hdrs = dict(headers or {})
        raw_body: bytes | None = None
        if isinstance(body, dict):
            raw_body = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif isinstance(body, (bytes, bytearray)):
            raw_body = bytes(body)
        if csrf:
            hdrs.setdefault("X-CSRF-Token", server.CSRF_TOKEN)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=raw_body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_hdrs, data
        finally:
            conn.close()

    # ---------- (a) Health, HTTP/1.1 Keep-Alive, ETag/304, Gzip ----------

    def test_health_keepalive_etag_and_gzip(self) -> None:
        # 1. GET /api/health & HEAD /api/health
        status, hdrs, raw = self._request("GET", "/api/health")
        self.assertEqual(status, 200)
        payload = json.loads(raw.decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "ok")

        h_status, h_hdrs, h_raw = self._request("HEAD", "/api/health")
        self.assertEqual(h_status, 200)
        self.assertEqual(h_raw, b"")
        self.assertEqual(h_hdrs.get("content-length"), "0")

        # 2. HTTP/1.1 Keep-Alive socket reuse across sequential requests
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", "/api/health", headers={"Connection": "keep-alive"})
            r1 = conn.getresponse()
            r1.read()
            self.assertEqual(r1.status, 200)
            self.assertEqual((r1.getheader("Connection") or "").lower(), "keep-alive")
            sock1 = conn.sock
            self.assertIsNotNone(sock1)

            conn.request("GET", "/styles.css", headers={"Connection": "keep-alive"})
            r2 = conn.getresponse()
            r2.read()
            self.assertEqual(r2.status, 200)
            self.assertIs(conn.sock, sock1, "HTTP/1.1 Keep-Alive must reuse the TCP socket")
        finally:
            conn.close()

        # 3. Weak ETag & 304 Not Modified on static asset
        s1, sh1, sb1 = self._request("GET", "/styles.css")
        self.assertEqual(s1, 200)
        self.assertTrue((sh1.get("etag") or "").startswith('W/"'))
        self.assertGreater(len(sb1), 0)

        s2, _, sb2 = self._request("GET", "/styles.css", headers={"If-None-Match": sh1["etag"]})
        self.assertEqual(s2, 304)
        self.assertEqual(sb2, b"")

        # 4. Weak ETag & 304 Not Modified + gzip on /api/state
        st1, sth1, stb1 = self._request(
            "GET",
            f"/api/state?project={self.project_id}",
            headers={"Accept-Encoding": "gzip"},
        )
        self.assertEqual(st1, 200)
        self.assertTrue((sth1.get("etag") or "").startswith('W/"'))
        self.assertEqual(sth1.get("content-encoding"), "gzip")
        self.assertIn("accept-encoding", (sth1.get("vary") or "").lower())
        decompressed = gzip.decompress(stb1)
        state_json = json.loads(decompressed.decode("utf-8"))
        self.assertEqual(state_json["project"]["id"], self.project_id)

        st2, _, stb2 = self._request(
            "GET",
            f"/api/state?project={self.project_id}",
            headers={"If-None-Match": sth1["etag"], "Accept-Encoding": "gzip"},
        )
        self.assertEqual(st2, 304)
        self.assertEqual(stb2, b"")

        # 5. Gzip compression on static JS asset
        js_s, js_h, js_b = self._request("GET", "/app.js", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(js_s, 200)
        self.assertEqual(js_h.get("content-encoding"), "gzip")
        self.assertIn(b"fetchState", gzip.decompress(js_b))

    # ---------- (b) Strict Project Isolation across ALL project-scoped GET routes ----------

    def test_strict_project_isolation_rejects_unknown_and_ambiguous_projects(self) -> None:
        unknown = "nonexistent-project-xyz"
        project_scoped_urls = [
            f"/api/state?project={unknown}",
            f"/api/activity?project={unknown}",
            f"/api/project-file?project={unknown}&path=docs/references/v0.2.0/sample.png",
            f"/api/pm-chat/pdf?project={unknown}&version=v0.2.0",
            f"/api/agents?project={unknown}",
            f"/api/models?project={unknown}",
            f"/api/overseer?project={unknown}&version=v0.2.0",
            f"/api/plan/status?project={unknown}",
            f"/api/pm-chat?project={unknown}",
            f"/api/persistence/state?project={unknown}",
            f"/api/usage?project={unknown}",
            f"/api/tokens?project={unknown}",
            f"/api/github/prs?project={unknown}",
            f"/api/log?project={unknown}&file=v0.2.0/TASK-001.log",
            f"/api/brief?project={unknown}&file=v0.2.0/briefs/TASK-001.md",
        ]
        for url in project_scoped_urls:
            with self.subTest(url=url):
                status, _, raw = self._request("GET", url)
                self.assertEqual(status, 404, f"Expected 404 for {url}, got {status}: {raw!r}")

        # Ambiguous github_slug shared across two local checkouts -> 409 Conflict
        dup_projects = [
            {"id": "checkout-a", "name": "a", "path": str(self.project_dir), "orch_dir": str(self.orch_dir), "github_slug": "org/dup", "local_cloned": True},
            {"id": "checkout-b", "name": "b", "path": str(self.project_dir), "orch_dir": str(self.orch_dir), "github_slug": "org/dup", "local_cloned": True},
        ]
        with mock.patch.object(self.config, "get_projects", return_value=dup_projects):
            status, _, _ = self._request("GET", "/api/state?project=org/dup")
            self.assertEqual(status, 409)

    # ---------- (c) Shared File XSS/CSP/Disposition + HEAD + Range ----------

    def test_shared_files_xss_csp_disposition_head_and_range(self) -> None:
        dangerous_files = [
            ("xss.xhtml", b'<html xmlns="http://www.w3.org/1999/xhtml"><script>alert(1)</script></html>'),
            ("xss.svg", b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>'),
            ("xss.html", b"<!doctype html><script>alert(1)</script>"),
        ]
        for fname, content in dangerous_files:
            with self.subTest(file=fname):
                up_status, _, _ = self._request(
                    "POST",
                    "/api/files/upload",
                    body={
                        "name": fname,
                        "content_base64": base64.b64encode(content).decode("ascii"),
                        "overwrite": True,
                    },
                    csrf=True,
                )
                self.assertEqual(up_status, 200)

                g_status, g_hdrs, g_body = self._request("GET", f"/files/{fname}")
                self.assertEqual(g_status, 200)
                self.assertEqual(g_body, content)
                self.assertTrue(
                    (g_hdrs.get("content-disposition") or "").lower().startswith("attachment"),
                    f"{fname} must be served as attachment, got {g_hdrs.get('content-disposition')!r}",
                )
                self.assertEqual((g_hdrs.get("x-content-type-options") or "").lower(), "nosniff")
                csp = (g_hdrs.get("content-security-policy") or "").lower()
                self.assertIn("sandbox", csp)
                self.assertIn("default-src 'none'", csp)

        # Safe PNG -> inline with nosniff + sandbox CSP
        up_png, _, _ = self._request(
            "POST",
            "/api/files/upload",
            body={
                "name": "safe-preview.png",
                "content_base64": base64.b64encode(TINY_PNG).decode("ascii"),
                "overwrite": True,
            },
            csrf=True,
        )
        self.assertEqual(up_png, 200)

        p_status, p_hdrs, p_body = self._request("GET", "/files/safe-preview.png")
        self.assertEqual(p_status, 200)
        self.assertEqual(p_body, TINY_PNG)
        self.assertEqual((p_hdrs.get("content-disposition") or "").lower(), "inline")
        self.assertEqual((p_hdrs.get("x-content-type-options") or "").lower(), "nosniff")
        self.assertIn("sandbox", (p_hdrs.get("content-security-policy") or "").lower())
        self.assertIn("default-src 'none'", (p_hdrs.get("content-security-policy") or "").lower())

        # HEAD returns Content-Length with empty body
        head_status, head_hdrs, head_body = self._request("HEAD", "/files/safe-preview.png")
        self.assertEqual(head_status, 200)
        self.assertEqual(head_hdrs.get("content-length"), str(len(TINY_PNG)))
        self.assertEqual(head_body, b"")

        # Range returns 206 Partial Content with exact PNG header bytes
        r_status, r_hdrs, r_body = self._request(
            "GET",
            "/files/safe-preview.png",
            headers={"Range": "bytes=0-7"},
        )
        self.assertEqual(r_status, 206)
        self.assertEqual(r_hdrs.get("accept-ranges"), "bytes")
        self.assertEqual(r_hdrs.get("content-range"), f"bytes 0-7/{len(TINY_PNG)}")
        self.assertEqual(r_body, TINY_PNG[:8])

        # Unsatisfiable Range returns 416
        bad_r_status, _, _ = self._request(
            "GET",
            "/files/safe-preview.png",
            headers={"Range": "bytes=99999-100000"},
        )
        self.assertEqual(bad_r_status, 416)

    # ---------- (d) index.html Security Headers ----------

    def test_index_html_security_headers(self) -> None:
        for path in ("/", "/index.html"):
            with self.subTest(path=path):
                status, hdrs, body = self._request("GET", path)
                self.assertEqual(status, 200)
                self.assertEqual(hdrs.get("x-frame-options"), "DENY")
                self.assertEqual((hdrs.get("x-content-type-options") or "").lower(), "nosniff")
                self.assertEqual((hdrs.get("referrer-policy") or "").lower(), "same-origin")
                csp = hdrs.get("content-security-policy") or ""
                self.assertIn("frame-ancestors 'none'", csp)
                self.assertIn("object-src 'none'", csp)
                self.assertIn("default-src 'self'", csp)
                self.assertNotIn("cdn.jsdelivr.net", csp)
                self.assertIn(b'name="csrf-token"', body)

    # ---------- (e) Path Traversal & Symlink Escape Blocking ----------

    def test_path_traversal_and_symlink_escape_blocked(self) -> None:
        # Baseline valid media works
        ok_s, _, ok_b = self._request(
            "GET",
            f"/api/project-file?project={self.project_id}&path=docs/references/v0.2.0/sample.png",
        )
        self.assertEqual(ok_s, 200)
        self.assertEqual(ok_b, TINY_PNG)

        # Traversal out of docs/references/ into project root private.png is blocked
        trav_s, _, _ = self._request(
            "GET",
            f"/api/project-file?project={self.project_id}&path=docs/references/../../private.png",
        )
        self.assertEqual(trav_s, 404)

        # Symlink inside docs/references/ pointing outside allowed prefixes is blocked
        if self.symlink_created:
            sym_s, _, _ = self._request(
                "GET",
                f"/api/project-file?project={self.project_id}&path=docs/references/v0.2.0/escape_link.png",
            )
            self.assertEqual(sym_s, 404)
        else:
            # Verify symlink resolution guard directly even on OS accounts lacking symlink privilege
            real_resolve = Path.resolve

            def fake_resolve(path_obj: Path, strict: bool = False) -> Path:
                if path_obj.name == "escape_sim.png":
                    return (self.project_dir / "private.png").resolve()
                return real_resolve(path_obj, strict=strict)

            with mock.patch.object(Path, "resolve", fake_resolve):
                self.assertIsNone(
                    files_service._resolve_safe_project_media(
                        self.project_dir, "docs/references/v0.2.0/escape_sim.png"
                    )
                )

        # /api/log and /api/brief traversal blocked
        log_ok, _, _ = self._request("GET", f"/api/log?project={self.project_id}&file=v0.2.0/TASK-001.log")
        self.assertEqual(log_ok, 200)
        log_trav, _, _ = self._request("GET", f"/api/log?project={self.project_id}&file=../../../secret.txt")
        self.assertEqual(log_trav, 404)

        brief_ok, _, _ = self._request("GET", f"/api/brief?project={self.project_id}&file=v0.2.0/briefs/TASK-001.md")
        self.assertEqual(brief_ok, 200)
        brief_trav, _, _ = self._request("GET", f"/api/brief?project={self.project_id}&file=../../../secret.txt")
        self.assertEqual(brief_trav, 404)

    # ---------- (f) POST Security: CSRF, Sec-Fetch-Site, Origin, 413, Truncated Upload, 500 ----------

    def test_post_security_gates_and_error_hygiene(self) -> None:
        # 1. Missing CSRF -> 403
        s, _, _ = self._request("POST", "/api/plan/stop", body={"project": self.project_id}, csrf=False)
        self.assertEqual(s, 403)

        # 2. Invalid CSRF -> 403
        s, _, _ = self._request(
            "POST",
            "/api/plan/stop",
            body={"project": self.project_id},
            headers={"X-CSRF-Token": "wrong-token"},
        )
        self.assertEqual(s, 403)

        # 3. Sec-Fetch-Site: cross-site -> 403
        s, _, _ = self._request(
            "POST",
            "/api/plan/stop",
            body={"project": self.project_id},
            headers={"Sec-Fetch-Site": "cross-site"},
            csrf=True,
        )
        self.assertEqual(s, 403)

        # 4. Mismatched Origin port -> 403
        bad_port = 1 if self.port != 1 else 2
        s, _, _ = self._request(
            "POST",
            "/api/plan/stop",
            body={"project": self.project_id},
            headers={"Origin": f"http://127.0.0.1:{bad_port}"},
            csrf=True,
        )
        self.assertEqual(s, 403)

        # 5. 413 Payload Too Large on oversized JSON body (>262144 bytes)
        oversized = b'{"project":"' + self.project_id.encode("ascii") + b'","pad":"' + (b"A" * 300_000) + b'"}'
        s, _, _ = self._request(
            "POST",
            "/api/plan/stop",
            body=oversized,
            headers={"Content-Type": "application/json"},
            csrf=True,
        )
        self.assertEqual(s, 413)

        # 6. Truncated binary upload rejected with 400
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            req = (
                f"POST /api/files/upload?name=truncated.bin HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"X-CSRF-Token: {server.CSRF_TOKEN}\r\n"
                f"Content-Type: application/octet-stream\r\n"
                f"Content-Length: 1024\r\n"
                f"Connection: close\r\n\r\n"
                f"short-body"
            ).encode("ascii")
            sock.sendall(req)
            sock.shutdown(socket.SHUT_WR)
            chunks: list[bytes] = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
            raw_resp = b"".join(chunks)
            status_line = raw_resp.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
            self.assertIn("400", status_line, f"Expected 400 for truncated upload, got {status_line!r}")
        self.assertFalse((self.shared_dir / "truncated.bin").exists())

        # 7. Generic 500 without traceback leak
        def boom(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("SECRET_INTERNAL_STACK_DETAIL_98765")

        with (
            mock.patch.dict(server.GET_ROUTES, {"/api/health": boom}),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            s500, _, b500 = self._request("GET", "/api/health")
            self.assertEqual(s500, 500)
            body_text = b500.decode("utf-8", errors="replace")
            self.assertEqual(json.loads(body_text), {"error": "Internal server error"})
            self.assertNotIn("Traceback", body_text)
            self.assertNotIn("SECRET_INTERNAL_STACK_DETAIL_98765", body_text)

    # ---------- (g) Previously Untested Routes + Regressions ----------

    def test_project_clone_success_and_slug_validation(self) -> None:
        # Mocked subprocess succeeds without projects_service NameError
        uncloned_proj = {
            "id": "demo-clone",
            "name": "demo-clone",
            "display_name": "octocat/demo-clone",
            "github_slug": "octocat/demo-clone",
            "path": "",
            "orch_dir": "",
            "local_cloned": False,
        }
        with (
            mock.patch.object(self.config, "get_projects", return_value=[uncloned_proj]),
            mock.patch.object(
                projects_service.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["gh"], 0, "cloned\n", ""),
            ) as run_mock,
        ):
            status, _, raw = self._request(
                "POST",
                "/api/project/clone",
                body={"project": "demo-clone"},
                csrf=True,
            )
            self.assertEqual(status, 200, f"Unexpected clone error: {raw!r}")
            data = json.loads(raw.decode("utf-8"))
            self.assertTrue(data["cloned"])
            self.assertEqual(data["slug"], "octocat/demo-clone")
            run_mock.assert_called_once()

        # Invalid slugs rejected with 400
        for bad_slug in ("-evil/repo", "owner/..", "../x"):
            with self.subTest(bad_slug=bad_slug):
                bad_proj = {
                    "id": "bad-clone",
                    "name": "bad-clone",
                    "github_slug": bad_slug,
                    "path": "",
                    "orch_dir": "",
                    "local_cloned": False,
                }
                with mock.patch.object(self.config, "get_projects", return_value=[bad_proj]):
                    s, _, raw = self._request(
                        "POST",
                        "/api/project/clone",
                        body={"project": "bad-clone"},
                        csrf=True,
                    )
                    self.assertEqual(s, 400, f"Expected 400 for slug {bad_slug!r}, got {s}: {raw!r}")

    def test_audit_run_stop_and_perf_script_traversal_rejection(self) -> None:
        # 1. Path traversal in project-profile.json perf_profile_script rejected with 400
        with mock.patch.object(
            audit_service,
            "get_project_profile",
            return_value={"build": {"perf_profile_script": "../../outside.py"}},
        ):
            s_trav, _, b_trav = self._request(
                "POST",
                "/api/audit/run",
                body={"project": self.project_id, "kind": "perf-profile"},
                csrf=True,
            )
            self.assertEqual(s_trav, 400, f"Expected 400 for traversal perf script, got {b_trav!r}")

        # 2. Valid perf-profile run + stop via mocked Popen (deterministic, zero stray processes)
        stop_ev = threading.Event()

        class _FakeProc:
            pid = os.getpid()

            def wait(self, timeout: float | None = None) -> int:
                stop_ev.wait(timeout=timeout if timeout is not None else 2.0)
                return 0

        def fake_terminate(*_args: object, **_kwargs: object) -> None:
            stop_ev.set()

        with (
            mock.patch.object(audit_service.subprocess, "Popen", return_value=_FakeProc()),
            mock.patch.object(audit_service, "terminate_process_tree", side_effect=fake_terminate),
        ):
            s_run, _, b_run = self._request(
                "POST",
                "/api/audit/run",
                body={"project": self.project_id, "kind": "perf-profile"},
                csrf=True,
            )
            self.assertEqual(s_run, 200, f"Unexpected audit/run response: {b_run!r}")
            run_data = json.loads(b_run.decode("utf-8"))
            self.assertTrue(run_data["ok"])
            self.assertEqual(run_data["kind"], "perf-profile")

            s_stop, _, b_stop = self._request(
                "POST",
                "/api/audit/stop",
                body={"project": self.project_id, "kind": "perf-profile"},
                csrf=True,
            )
            stop_ev.set()
            self.assertEqual(s_stop, 200, f"Unexpected audit/stop response: {b_stop!r}")
            stop_data = json.loads(b_stop.decode("utf-8"))
            self.assertTrue(stop_data["ok"])

        # Unknown audit kind rejected with 400
        s_bad, _, _ = self._request(
            "POST",
            "/api/audit/run",
            body={"project": self.project_id, "kind": "unknown-kind"},
            csrf=True,
        )
        self.assertEqual(s_bad, 400)

    def test_plan_and_pm_chat_routes_and_cli_flag_injection_guards(self) -> None:
        # GET /api/plan/status
        s, _, raw = self._request("GET", f"/api/plan/status?project={self.project_id}")
        self.assertEqual(s, 200)
        plan_st = json.loads(raw.decode("utf-8"))
        self.assertEqual(plan_st["project"], self.project_id)
        self.assertIn("busy", plan_st)

        # POST /api/plan/upload rejects -flag provider/model injection with 400
        for bad_fields in (
            {"provider": "--evil-flag"},
            {"model": "-x-inject"},
            {"thinking": "not-a-level"},
        ):
            with self.subTest(route="/api/plan/upload", **bad_fields):
                body = {
                    "project": self.project_id,
                    "filename": "plan.md",
                    "content": "# Plan\nShip feature.",
                    "version": "v0.3.0",
                    **bad_fields,
                }
                st, _, b = self._request("POST", "/api/plan/upload", body=body, csrf=True)
                self.assertEqual(st, 400, f"Expected 400 for {bad_fields}, got {st}: {b!r}")

        # POST /api/plan/stop (seed an active busy record so stop exercises cancel path)
        with server._PLAN_UPLOAD_LOCK:
            server._PLAN_UPLOAD_ACTIVE[self.project_id] = {
                "id": "plan-sec-test",
                "busy": True,
                "cancel_requested": False,
                "status": "running",
                "version": "v0.3.0",
                "pid": None,
                "pgid": None,
                "log_file": "",
            }
        try:
            st_stop, _, b_stop = self._request("POST", "/api/plan/stop", body={"project": self.project_id}, csrf=True)
            self.assertEqual(st_stop, 200, f"Unexpected /api/plan/stop response: {b_stop!r}")
            stop_json = json.loads(b_stop.decode("utf-8"))
            self.assertEqual((stop_json.get("run") or {}).get("status"), "stopped")
        finally:
            with server._PLAN_UPLOAD_LOCK:
                server._PLAN_UPLOAD_ACTIVE.pop(self.project_id, None)

        # POST /api/plan/stop when idle must NOT deadlock on _PLAN_UPLOAD_LOCK
        st_idle_stop, _, b_idle_stop = self._request("POST", "/api/plan/stop", body={"project": self.project_id}, csrf=True)
        self.assertEqual(st_idle_stop, 200, f"Unexpected idle /api/plan/stop response: {b_idle_stop!r}")
        self.assertFalse(bool(json.loads(b_idle_stop.decode("utf-8")).get("busy")))

        # POST /api/pm-chat/send rejects -flag provider/model injection and invalid thinking with 400
        for bad_fields in (
            {"provider": "--bad-provider"},
            {"model": "-bad-model"},
            {"thinking": "warp-speed"},
        ):
            with self.subTest(route="/api/pm-chat/send", **bad_fields):
                body = {
                    "project": self.project_id,
                    "message": "Hello PM",
                    **bad_fields,
                }
                st, _, b = self._request("POST", "/api/pm-chat/send", body=body, csrf=True)
                self.assertEqual(st, 400, f"Expected 400 for {bad_fields}, got {st}: {b!r}")

        # POST /api/pm-chat/stop
        pm_stop, _, _ = self._request("POST", "/api/pm-chat/stop", body={"project": self.project_id}, csrf=True)
        self.assertEqual(pm_stop, 200)

    def test_agents_tokens_github_prs_and_overseer_action_routes(self) -> None:
        # GET /api/agents
        s_ag, _, b_ag = self._request("GET", f"/api/agents?project={self.project_id}")
        self.assertEqual(s_ag, 200)
        ag_json = json.loads(b_ag.decode("utf-8"))
        self.assertIn("roles", ag_json)
        self.assertIn("project_profile", ag_json)

        # GET /api/tokens
        s_tok, _, b_tok = self._request("GET", f"/api/tokens?project={self.project_id}&version=v0.2.0")
        self.assertEqual(s_tok, 200)
        self.assertIsInstance(json.loads(b_tok.decode("utf-8")), dict)

        # GET /api/github/prs (no external network call)
        with mock.patch.object(
            server,
            "fetch_github_spec_prs",
            return_value={"repo": "", "prs": [], "checked_utc": "2026-12-15T00:00:00Z"},
        ):
            s_pr, _, b_pr = self._request("GET", f"/api/github/prs?project={self.project_id}")
            self.assertEqual(s_pr, 200)
            self.assertEqual(json.loads(b_pr.decode("utf-8"))["prs"], [])

        # POST /api/overseer/action: sleep, check, stop, reset + invalid 400
        for action in ("sleep", "stop", "reset"):
            with self.subTest(overseer_action=action):
                s_ov, _, b_ov = self._request(
                    "POST",
                    "/api/overseer/action",
                    body={"project": self.project_id, "version": "v0.2.0", "action": action},
                    csrf=True,
                )
                self.assertEqual(s_ov, 200, f"Overseer {action} failed: {b_ov!r}")

        with mock.patch.object(
            server,
            "trigger_overseer_turn",
            return_value=(HTTPStatus.OK, {"ok": True, "triggered": True}),
            create=True,
        ):
            s_chk, _, b_chk = self._request(
                "POST",
                "/api/overseer/action",
                body={"project": self.project_id, "version": "v0.2.0", "action": "check"},
                csrf=True,
            )
            self.assertEqual(s_chk, 200, f"Overseer check failed: {b_chk!r}")

        s_inv, _, _ = self._request(
            "POST",
            "/api/overseer/action",
            body={"project": self.project_id, "version": "v0.2.0", "action": "invalid-action"},
            csrf=True,
        )
        self.assertEqual(s_inv, 400)

        s_bad_ver, _, _ = self._request(
            "POST",
            "/api/overseer/action",
            body={"project": self.project_id, "version": "../../evil", "action": "sleep"},
            csrf=True,
        )
        self.assertEqual(s_bad_ver, 400)


class TestOrchestratorAndToolSecurity(unittest.TestCase):
    """Pure unit security regressions for look-lock tools, orchestrator, and persistence pipeline."""

    def test_look_lock_tools_block_traversal_and_bad_versions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            outer = Path(td)
            repo = outer / "repo"
            ref_dir = repo / "docs" / "references" / "v0.3.0"
            ref_dir.mkdir(parents=True)
            spec = repo / "docs" / "specs" / "v0.3.0.md"
            spec.parent.mkdir(parents=True)
            spec.write_text("# v0.3.0\n", encoding="utf-8")

            outside_png = outer / "outside.png"
            outside_png.write_bytes(TINY_PNG)
            (repo / ".env").write_text("TOKEN=secret\n", encoding="utf-8")
            (ref_dir / "note.txt").write_text("not an image\n", encoding="utf-8")
            good_png = ref_dir / "ok.png"
            good_png.write_bytes(TINY_PNG)

            self.assertEqual(
                look_pdf._resolve_image("docs/references/v0.3.0/ok.png", [repo]),
                good_png.resolve(),
            )
            self.assertIsNone(look_pdf._resolve_image("../outside.png", [repo]))
            self.assertIsNone(look_pdf._resolve_image(str(outside_png.resolve()), [repo]))
            self.assertIsNone(look_pdf._resolve_image(".env", [repo]))
            self.assertIsNone(look_pdf._resolve_image("docs/references/v0.3.0/note.txt", [repo]))

            with contextlib.redirect_stderr(io.StringIO()):
                rc = look_run.main([
                    "--repo-root",
                    str(repo),
                    "--version",
                    "../../evil",
                    "--spec",
                    str(spec),
                    "--dry-run",
                ])
            self.assertEqual(rc, 2)

    def test_orchestrator_audit_not_approved_regex_regression(self) -> None:
        self.assertIsNone(orch_audit.CODE_REVIEW_APPROVED_RE.search("VERDICT: NOT APPROVED"))
        self.assertIsNone(orch_audit.CODE_REVIEW_APPROVED_RE.search("**Overall Verdict:** NOT APPROVED"))
        self.assertIsNotNone(orch_audit.CODE_REVIEW_NOT_APPROVED_RE.search("VERDICT: NOT APPROVED"))
        self.assertIsNotNone(orch_audit.CODE_REVIEW_APPROVED_RE.search("VERDICT: APPROVED"))

    def test_orchestrator_boundary_matching_single_star_and_traversal(self) -> None:
        self.assertFalse(orch_common.matches_single_pattern("Content/Data/sub/secret.json", "Content/Data/*.json"))
        self.assertTrue(orch_common.matches_single_pattern("Content/Data/item.json", "Content/Data/*.json"))
        self.assertFalse(orch_common.matches_single_pattern("Content/Data/../secret.json", "Content/Data/**"))
        self.assertFalse(orch_common.matches_single_pattern("../outside.json", "**"))

    def test_persistence_untrusted_fork_pr_rejected_and_verdict_parsing(self) -> None:
        # 1. External fork PR / untrusted authorAssociation rejected from auto-activation
        fork_pr = {
            "number": 99,
            "title": "[PERSISTENT] Untrusted External Fork PR",
            "head_branch": "evil-branch",
            "base_branch": "main",
            "head_sha": "a" * 40,
            "is_cross_repository": True,
            "isCrossRepository": True,
            "author_association": "NONE",
            "authorAssociation": "NONE",
            "is_draft": False,
        }
        trusted, reason = persistence_pipeline._check_pr_trust(fork_pr)
        self.assertFalse(trusted)
        self.assertTrue(reason)

        none_assoc_pr = {
            "number": 100,
            "title": "[PERSISTENT] External Author PR",
            "is_cross_repository": False,
            "author_association": "NONE",
        }
        trusted2, _ = persistence_pipeline._check_pr_trust(none_assoc_pr)
        self.assertFalse(trusted2)

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "demo"
            orch = repo / ".orchestrator"
            orch.mkdir(parents=True)
            proj = {
                "id": "demo-fork-check",
                "name": "demo-fork-check",
                "path": str(repo),
                "orch_dir": str(orch),
                "local_cloned": True,
            }
            code, resp = persistence_pipeline.activate_pr(proj, fork_pr, force=False)
            self.assertEqual(code, 403, f"Expected 403 for untrusted fork PR, got {code}: {resp}")

            with (
                mock.patch.object(
                    persistence_pipeline,
                    "list_open_persistence_prs",
                    return_value=([fork_pr], ""),
                ),
                mock.patch.object(persistence_pipeline, "activate_pr") as act_mock,
            ):
                poll_res = persistence_pipeline.poll_project_prs(proj, auto_activate=True)
                self.assertIsNone(poll_res.get("activated_pr"))
                act_mock.assert_not_called()

        # 2. parse_review_verdict ignores Status: PASS inside fenced code blocks after VERDICT: FAIL
        fenced_transcript = (
            "Findings found in diff.\n"
            "VERDICT: FAIL\n\n"
            "Example expected output:\n"
            "```markdown\n"
            "Status: PASS\n"
            "VERDICT: PASS\n"
            "```\n"
        )
        verdict_fail, _ = persistence_pipeline.parse_review_verdict(fenced_transcript, 0)
        self.assertEqual(verdict_fail, "FAIL")

        # 3. parse_review_verdict accepts bold colon inside strong markers (**VERDICT:** PASS)
        verdict_pass, _ = persistence_pipeline.parse_review_verdict(
            "All checks look clean.\n\n**VERDICT:** PASS\n",
            0,
        )
        self.assertEqual(verdict_pass, "PASS")

    def test_persistence_gh_pr_list_uses_valid_json_fields(self) -> None:
        captured_cmds: list[list[str]] = []

        def fake_run_cmd(cmd, **kwargs):
            captured_cmds.append(list(cmd))
            res = mock.Mock()
            res.returncode = 0
            res.stdout = "[]"
            res.stderr = ""
            return res

        with (
            mock.patch.object(persistence_pipeline, "_resolve_github_slug", return_value="owner/repo"),
            mock.patch.object(persistence_pipeline.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(persistence_pipeline, "_run_cmd", side_effect=fake_run_cmd),
        ):
            prs, err = persistence_pipeline.list_open_persistence_prs({"id": "demo", "path": ""})

        self.assertEqual(err, "")
        self.assertEqual(prs, [])
        self.assertEqual(len(captured_cmds), 1)
        cmd = captured_cmds[0]
        json_idx = cmd.index("--json")
        fields = set(cmd[json_idx + 1].split(","))
        self.assertIn("isCrossRepository", fields)
        self.assertNotIn("authorAssociation", fields)


if __name__ == "__main__":
    unittest.main()
