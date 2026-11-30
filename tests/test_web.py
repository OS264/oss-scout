"""Tests for the local web UI server. GitHub is mocked via urllib.request.urlopen;
the test client uses http.client so it is unaffected by that mock."""

import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from oss_scout import cli  # noqa: E402
from oss_scout.client import GitHubClient  # noqa: E402
from oss_scout.web import ValidationError, config_from_payload, create_server, safe_report_path  # noqa: E402
from test_scout import FakeGitHub, FakeResponse, http_error, make_item, rl_headers  # noqa: E402


class ServerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.report_dir = Path(self.tmp.name)
        self.fake = FakeGitHub(
            issues=[make_item(1, repo="octo/demo"), make_item(2, repo="octo/demo", comments=9)],
            prs=[make_item(10, repo="octo/demo", pr=True, labels=())],
            stars={"octo/demo": 1234},
        )
        self.patcher = mock.patch("urllib.request.urlopen", side_effect=self.fake)
        self.patcher.start()
        self.server = create_server("127.0.0.1", 0, self.report_dir, client_factory=lambda: GitHubClient(token="x"))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.patcher.stop()
        self.tmp.cleanup()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        final = {"Host": f"127.0.0.1:{self.port}"}
        final.update(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            final.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload, headers=final)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response, raw

    def json_request(self, method, path, body=None, headers=None):
        response, raw = self.request(method, path, body, headers)
        return response.status, json.loads(raw or b"null")


class PageAndConfigTests(ServerTestCase):
    def test_index_served_with_security_headers(self):
        response, raw = self.request("GET", "/")
        self.assertEqual(response.status, 200)
        self.assertIn(b"<title>oss-scout</title>", raw)
        self.assertIn("frame-ancestors 'none'", response.getheader("Content-Security-Policy"))
        self.assertEqual(response.getheader("X-Frame-Options"), "DENY")

    def test_config(self):
        status, data = self.json_request("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertTrue(data["authenticated"])
        self.assertEqual(data["defaults"]["languages"], ["python", "rust", "go", "typescript"])
        self.assertEqual(data["defaults"]["days"], 14)
        self.assertIn("never", data["notice"])

    def test_rate_limit_endpoint(self):
        body = {"resources": {"core": {"limit": 5000, "remaining": 4990, "reset": 1, "used": 10},
                              "search": {"limit": 30, "remaining": 30, "reset": 1, "used": 0}}}
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(body)):
            status, data = self.json_request("GET", "/api/rate-limit")
        self.assertEqual(status, 200)
        self.assertEqual(data["resources"]["search"]["remaining"], 30)
        self.assertEqual(data["resources"]["core"]["limit"], 5000)

    def test_unknown_route(self):
        status, _ = self.json_request("GET", "/nope")
        self.assertEqual(status, 404)

    def test_last_is_empty_before_scan(self):
        self.assertEqual(self.json_request("GET", "/api/last"), (200, {}))


class ScanEndpointTests(ServerTestCase):
    def test_scan_returns_results_and_writes_report(self):
        status, data = self.json_request("POST", "/api/scan", {
            "languages": ["python"], "labels": ["good first issue"], "days": 14,
            "max_comments": 3, "limit": 10, "include_prs": True, "out": "ui-report.md",
        })
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        self.assertEqual(sorted(o["number"] for o in data["opportunities"]), [1, 10])
        first = data["opportunities"][0]
        self.assertIn("draft", first)
        self.assertTrue(first["checklist"])
        self.assertEqual(first["stars"], 1234)
        report = self.report_dir / "ui-report.md"
        self.assertTrue(report.exists())
        self.assertEqual(report.read_text(encoding="utf-8"), data["report_markdown"])
        self.assertTrue(all(r.get_method() == "GET" for r in self.fake.requests))
        self.assertEqual(self.json_request("GET", "/api/last")[1]["count"], 2)

    def test_scan_without_saving(self):
        status, data = self.json_request("POST", "/api/scan", {"languages": "go", "out": ""})
        self.assertEqual(status, 200)
        self.assertEqual(data["report"], "")
        self.assertEqual(list(self.report_dir.iterdir()), [])

    def test_all_searches_failing_reports_not_ok(self):
        self.fake.search_error = http_error(403, "API rate limit exceeded", rl_headers(remaining=0))
        status, data = self.json_request("POST", "/api/scan", {"languages": ["python"], "out": ""})
        self.assertEqual(status, 200)
        self.assertFalse(data["ok"])
        self.assertTrue(data["warnings"])

    def test_validation_errors(self):
        for body in (
            {"languages": []},
            {"languages": ["python"], "days": 0},
            {"languages": ["python"], "limit": "lots"},
            {"languages": ["python"], "out": "../escape.md"},
            {"languages": ["python"], "out": "C:\\temp\\x.md"},
            {"languages": ["python"], "out": "notes.txt"},
            {"languages": ['py"thon']},
        ):
            status, data = self.json_request("POST", "/api/scan", body)
            self.assertEqual(status, 400, body)
            self.assertIn("error", data)
        self.assertEqual(self.fake.requests, [])


class SecurityTests(ServerTestCase):
    def test_rejects_foreign_host_header(self):
        status, _ = self.json_request("GET", "/api/config", headers={"Host": "evil.example:80"})
        self.assertEqual(status, 403)

    def test_rejects_cross_origin_post(self):
        status, _ = self.json_request("POST", "/api/scan", {"languages": ["python"]},
                                      headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(self.fake.requests, [])

    def test_accepts_same_origin_post(self):
        status, _ = self.json_request("POST", "/api/scan", {"languages": ["python"], "out": ""},
                                      headers={"Origin": f"http://localhost:{self.port}",
                                               "Host": f"localhost:{self.port}"})
        self.assertEqual(status, 200)

    def test_rejects_form_posts(self):
        response, _ = self.request("POST", "/api/scan", body={"languages": ["python"]},
                                   headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(response.status, 415)
        self.assertEqual(self.fake.requests, [])


class HelperTests(unittest.TestCase):
    def test_safe_report_path(self):
        base = Path(tempfile.gettempdir())
        self.assertEqual(safe_report_path(base, "a.md"), (base / "a.md").resolve())
        self.assertIsNone(safe_report_path(base, ""))
        for bad in ("../a.md", "sub/a.md", ".hidden.md", "a.txt", "x" * 120 + ".md", 5):
            with self.assertRaises(ValidationError):
                safe_report_path(base, bad)

    def test_config_from_payload_defaults_and_csv(self):
        config = config_from_payload({"languages": "rust, go", "labels": ["bug"]})
        self.assertEqual(config.languages, ["rust", "go"])
        self.assertEqual(config.labels, ["bug"])
        self.assertEqual((config.days, config.max_comments, config.limit), (14, 3, 15))
        with self.assertRaises(ValidationError):
            config_from_payload({"languages": ["python"], "days": True})

    def test_cli_ui_arguments(self):
        args = cli.parse_args(["ui", "--port", "9000", "--no-browser", "--report-dir", "out"])
        self.assertEqual((args.command, args.port, args.no_browser, args.report_dir), ("ui", 9000, True, "out"))
        self.assertEqual(cli.parse_args(["ui"]).host, "127.0.0.1")


if __name__ == "__main__":
    unittest.main()
