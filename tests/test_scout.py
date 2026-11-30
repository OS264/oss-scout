"""Tests for oss-scout. All network access is mocked via urllib.request.urlopen."""

import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from oss_scout import cli  # noqa: E402
from oss_scout.client import (  # noqa: E402
    GitHubClient,
    GitHubError,
    RateLimitError,
    parse_rate_limit,
)
from oss_scout.scout import (  # noqa: E402
    ISSUE,
    PR,
    Opportunity,
    ScanConfig,
    ScanResult,
    build_issue_query,
    build_pr_query,
    filter_items,
    rank,
    render_markdown,
    repo_full_name,
    scan,
    split_csv,
)

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
RESET = 1_900_000_000


def iso(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_item(number, repo="octo/demo", comments=0, days_ago=1.0, pr=False, labels=("good first issue",), title=None):
    item = {
        "number": number,
        "title": title or f"Item {number}",
        "html_url": f"https://github.com/{repo}/{'pull' if pr else 'issues'}/{number}",
        "repository_url": f"https://api.github.com/repos/{repo}",
        "comments": comments,
        "state": "open",
        "updated_at": iso(days_ago),
        "created_at": iso(days_ago + 5),
        "labels": [{"name": name} for name in labels],
    }
    if pr:
        item["pull_request"] = {"url": f"https://api.github.com/repos/{repo}/pulls/{number}"}
    return item


def rl_headers(remaining=4999, limit=5000, resource="core"):
    return {
        "X-RateLimit-Limit": str(limit),
        "X-RateLimit-Remaining": str(remaining),
        "X-RateLimit-Reset": str(RESET),
        "X-RateLimit-Used": str(limit - remaining),
        "X-RateLimit-Resource": resource,
    }


class FakeResponse:
    def __init__(self, payload, headers=None, status=200):
        self._body = json.dumps(payload).encode("utf-8")
        self.headers = headers or rl_headers()
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeGitHub:
    """Routes mocked urlopen calls to canned search and repo responses."""

    def __init__(self, issues=(), prs=(), stars=None, search_error=None):
        self.issues = list(issues)
        self.prs = list(prs)
        self.stars = stars or {}
        self.search_error = search_error
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        parsed = urllib.parse.urlparse(request.full_url)
        if parsed.path == "/search/issues":
            if self.search_error:
                raise self.search_error
            query = urllib.parse.parse_qs(parsed.query)["q"][0]
            # Like GitHub, the mixed list is returned; the client must filter.
            items = self.issues + self.prs if "is:issue" in query else self.prs + self.issues
            return FakeResponse(
                {"total_count": len(items), "incomplete_results": False, "items": items},
                rl_headers(remaining=29, limit=30, resource="search"),
            )
        if parsed.path.startswith("/repos/"):
            name = parsed.path[len("/repos/"):]
            return FakeResponse({"full_name": name, "stargazers_count": self.stars.get(name, 0)})
        raise AssertionError(f"unexpected URL {request.full_url}")


def http_error(code, message, headers):
    return urllib.error.HTTPError(
        "https://api.github.com/search/issues", code, message, headers,
        io.BytesIO(json.dumps({"message": message}).encode()),
    )


class RateLimitParsingTests(unittest.TestCase):
    def test_parses_all_headers(self):
        rl = parse_rate_limit(rl_headers(remaining=7, limit=30, resource="search"))
        self.assertEqual((rl.limit, rl.remaining, rl.reset, rl.used, rl.resource), (30, 7, RESET, 23, "search"))
        self.assertFalse(rl.exhausted)
        self.assertEqual(rl.reset_in(now=RESET - 42), 42)
        self.assertIn("search: 7/30 remaining", rl.describe(now=RESET - 42))

    def test_header_names_are_case_insensitive(self):
        rl = parse_rate_limit({"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(RESET)})
        self.assertTrue(rl.exhausted)
        self.assertEqual(rl.reset_in(now=RESET + 100), 0)

    def test_missing_or_bad_headers(self):
        rl = parse_rate_limit({"X-RateLimit-Remaining": "lots"})
        self.assertFalse(rl.known)
        self.assertEqual(rl.describe(), "rate limit unknown")
        self.assertIsNone(parse_rate_limit(None).remaining)


class ClientTests(unittest.TestCase):
    def test_sends_required_headers_and_only_get(self):
        fake = FakeGitHub(issues=[make_item(1)])
        with mock.patch("urllib.request.urlopen", side_effect=fake):
            client = GitHubClient(token="t0ken")
            client.search_issues("is:issue")
        request = fake.requests[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Accept"), "application/vnd.github+json")
        self.assertEqual(request.get_header("User-agent"), "OS264-oss-scout")
        self.assertEqual(request.get_header("Authorization"), "Bearer t0ken")
        self.assertIsNone(request.data)
        self.assertEqual(client.rate_limits["search"].remaining, 29)
        self.assertEqual(client.warnings, [])

    def test_reads_token_from_environment(self):
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "from-env"}):
            self.assertEqual(GitHubClient().token, "from-env")

    def test_warns_when_token_missing(self):
        env = {k: v for k, v in os.environ.items() if k != "GITHUB_TOKEN"}
        with mock.patch.dict(os.environ, env, clear=True):
            client = GitHubClient()
        self.assertFalse(client.authenticated)
        self.assertNotIn("Authorization", client.headers())
        self.assertTrue(any("GITHUB_TOKEN is not set" in w for w in client.warnings))

    def test_rate_limited_403_raises_rate_limit_error(self):
        error = http_error(403, "API rate limit exceeded", rl_headers(remaining=0, resource="search"))
        with mock.patch("urllib.request.urlopen", side_effect=error):
            client = GitHubClient(token="")
            with self.assertRaises(RateLimitError) as ctx:
                client.search_issues("is:issue")
        self.assertTrue(ctx.exception.rate_limit.exhausted)
        self.assertIn("Set GITHUB_TOKEN", str(ctx.exception))

    def test_other_http_errors_raise_github_error(self):
        error = http_error(422, "Validation Failed", {})
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(GitHubError) as ctx:
                GitHubClient(token="x").search_issues("bad")
        self.assertNotIsInstance(ctx.exception, RateLimitError)
        self.assertIn("422", str(ctx.exception))

    def test_low_remaining_adds_warning(self):
        response = FakeResponse({"items": []}, rl_headers(remaining=2, limit=30, resource="search"))
        with mock.patch("urllib.request.urlopen", return_value=response):
            client = GitHubClient(token="x")
            client.search_issues("q")
        self.assertTrue(any("nearly used up" in w for w in client.warnings))


class FilteringTests(unittest.TestCase):
    def setUp(self):
        self.items = [
            make_item(1, comments=0),
            make_item(2, comments=3),
            make_item(3, comments=4),
            make_item(4, pr=True, comments=1),
            make_item(5, pr=True, comments=9),
        ]

    def test_issue_filter_drops_pull_requests(self):
        kept = filter_items(self.items, ISSUE, max_comments=10)
        self.assertEqual([i["number"] for i in kept], [1, 2, 3])

    def test_pr_filter_keeps_only_pull_requests(self):
        kept = filter_items(self.items, PR, max_comments=10)
        self.assertEqual([i["number"] for i in kept], [4, 5])

    def test_comment_count_filter_is_inclusive(self):
        self.assertEqual([i["number"] for i in filter_items(self.items, ISSUE, 3)], [1, 2])
        self.assertEqual([i["number"] for i in filter_items(self.items, ISSUE, 0)], [1])
        self.assertEqual([i["number"] for i in filter_items(self.items, PR, 3)], [4])

    def test_closed_items_dropped(self):
        closed = make_item(9)
        closed["state"] = "closed"
        self.assertEqual(filter_items([closed], ISSUE, 3), [])


class QueryAndRankingTests(unittest.TestCase):
    def test_issue_query(self):
        query = build_issue_query(["good first issue", "help wanted"], "python", NOW - timedelta(days=14))
        self.assertIn("is:issue is:open", query)
        self.assertIn('label:"good first issue","help wanted"', query)
        self.assertIn("language:python", query)
        self.assertIn("updated:>=2026-11-16", query)

    def test_pr_query(self):
        query = build_pr_query("go", NOW - timedelta(days=7))
        for part in ("is:pr", "is:open", "review:none", "draft:false", "language:go", "updated:>=2026-11-23"):
            self.assertIn(part, query)

    def test_split_csv(self):
        self.assertEqual(split_csv(" python, Rust ,,python , go"), ["python", "Rust", "go"])
        self.assertEqual(split_csv(""), [])

    def test_repo_full_name(self):
        self.assertEqual(repo_full_name(make_item(1, repo="a/b")), "a/b")
        self.assertEqual(repo_full_name({"html_url": "https://github.com/c/d/issues/1"}), "c/d")

    def test_rank_prefers_fresh_quiet_popular(self):
        config = ScanConfig(days=14, max_comments=3)
        def opp(n, comments, days_ago, stars):
            return Opportunity(ISSUE, f"t{n}", "o/r", f"u{n}", n, comments, NOW - timedelta(days=days_ago), stars=stars)
        ranked = rank([opp(1, 3, 10, 0), opp(2, 0, 1, 0), opp(3, 0, 1, 50000)], NOW, config)
        self.assertEqual([o.number for o in ranked], [3, 2, 1])
        self.assertGreater(ranked[0].score, ranked[1].score)


class ScanTests(unittest.TestCase):
    def test_scan_filters_dedupes_ranks_and_limits(self):
        fake = FakeGitHub(
            issues=[
                make_item(1, repo="big/star", comments=0, days_ago=2),
                make_item(2, repo="small/one", comments=0, days_ago=2),
                make_item(3, repo="small/one", comments=8, days_ago=1),  # too many comments
                make_item(4, repo="old/one", comments=1, days_ago=12),
            ],
            prs=[make_item(10, repo="big/star", pr=True, comments=0, labels=())],
            stars={"big/star": 40000, "small/one": 3, "old/one": 10},
        )
        config = ScanConfig(languages=["python", "rust"], include_prs=False, limit=2)
        with mock.patch("urllib.request.urlopen", side_effect=fake):
            result = scan(GitHubClient(token="x"), config, now=NOW)
        self.assertEqual(len(result.queries), 2)
        self.assertTrue(all("is:issue" in q for q in result.queries))
        self.assertEqual([o.number for o in result.opportunities], [1, 2])
        self.assertTrue(all(o.kind == ISSUE for o in result.opportunities))
        self.assertEqual(result.opportunities[0].stars, 40000)
        self.assertTrue(any("good first issue" in r for r in result.opportunities[0].reasons))
        self.assertTrue(all(r.get_method() == "GET" for r in fake.requests))

    def test_scan_caps_items_per_repository(self):
        fake = FakeGitHub(issues=[make_item(n, repo="busy/repo") for n in range(1, 6)] + [make_item(9, repo="calm/repo", days_ago=10)])
        with mock.patch("urllib.request.urlopen", side_effect=fake):
            capped = scan(GitHubClient(token="x"), ScanConfig(languages=["python"], max_per_repo=2, fetch_repo_stats=False), now=NOW)
            uncapped = scan(GitHubClient(token="x"), ScanConfig(languages=["python"], max_per_repo=0, fetch_repo_stats=False), now=NOW)
        self.assertEqual([o.repo for o in capped.opportunities], ["busy/repo", "busy/repo", "calm/repo"])
        self.assertEqual(len(uncapped.opportunities), 6)
        self.assertEqual(cli.parse_args(["--max-per-repo", "0"]).max_per_repo, 0)
        self.assertEqual(cli.parse_args([]).max_per_repo, 2)

    def test_prs_do_not_crowd_out_issues(self):
        prs = [make_item(100 + n, repo=f"pr/r{n}", pr=True, days_ago=0.01, labels=()) for n in range(6)]
        issues = [make_item(n, repo=f"is/r{n}", days_ago=8) for n in range(6)]
        fake = FakeGitHub(issues=issues, prs=prs)
        config = ScanConfig(languages=["python"], include_prs=True, limit=4, fetch_repo_stats=False)
        with mock.patch("urllib.request.urlopen", side_effect=fake):
            result = scan(GitHubClient(token="x"), config, now=NOW)
        kinds = [o.kind for o in result.opportunities]
        self.assertEqual(kinds.count(ISSUE), 2)
        self.assertEqual(kinds.count(PR), 2)
        self.assertEqual(kinds[:2], [PR, PR])  # rank order kept

    def test_scan_includes_prs_when_requested(self):
        fake = FakeGitHub(issues=[make_item(1)], prs=[make_item(10, pr=True, labels=())])
        config = ScanConfig(languages=["go"], include_prs=True, fetch_repo_stats=False)
        with mock.patch("urllib.request.urlopen", side_effect=fake):
            result = scan(GitHubClient(token="x"), config, now=NOW)
        self.assertEqual(sorted(o.kind for o in result.opportunities), [ISSUE, PR])
        self.assertTrue(any("review:none" in q for q in result.queries))
        self.assertEqual(len(fake.requests), 2)

    def test_rate_limit_during_search_becomes_warning(self):
        error = http_error(403, "API rate limit exceeded", rl_headers(remaining=0, resource="search"))
        fake = FakeGitHub(search_error=error)
        with mock.patch("urllib.request.urlopen", side_effect=fake):
            result = scan(GitHubClient(token="x"), ScanConfig(languages=["python", "go"]), now=NOW)
        self.assertEqual(result.opportunities, [])
        self.assertEqual(result.searches_succeeded, 0)
        self.assertEqual(len(fake.requests), 1)  # stops after the first rate-limit hit
        self.assertTrue(any("rate limit" in w.lower() for w in result.warnings))


class RenderTests(unittest.TestCase):
    def test_markdown_contains_required_fields(self):
        opp = Opportunity(ISSUE, "Fix | pipe", "octo/demo", "https://github.com/octo/demo/issues/7", 7, 2,
                          NOW - timedelta(days=1), labels=["good first issue"], reasons=["Labeled `good first issue`"])
        pr = Opportunity(PR, "Add feature", "octo/demo", "https://github.com/octo/demo/pull/8", 8, 0,
                         NOW, reasons=["no reviews yet"])
        result = ScanResult([opp, pr], ["q"], ["a warning"], 10, NOW)
        text = render_markdown(result, ScanConfig())
        for expected in (
            "Human review required", "never opens issues", "## Warnings", "a warning",
            "Fix \\| pipe", "**Type:** Issue", "**Type:** PR", "`octo/demo` #7",
            "https://github.com/octo/demo/issues/7", "**Comments:** 2", "**Updated:** 2026-11-29",
            "**Why it matches:**", "Labeled `good first issue`", "Draft comment (local only",
            "Draft review note (local only", "- [ ] Read CONTRIBUTING.md",
        ):
            self.assertIn(expected, text)

    def test_markdown_empty_result(self):
        text = render_markdown(ScanResult([], [], [], 0, NOW), ScanConfig())
        self.assertIn("## No matches", text)
        self.assertIn("Human review required", text)


class CliTests(unittest.TestCase):
    def test_defaults_without_command(self):
        args = cli.parse_args([])
        self.assertEqual(args.command, "scan")
        self.assertEqual(args.lang, "python,rust,go,typescript")
        self.assertEqual(args.labels, "good first issue,help wanted")
        self.assertEqual((args.days, args.max_comments, args.limit), (14, 3, 15))
        self.assertEqual(args.out, "opportunities.md")
        self.assertFalse(args.include_prs)
        self.assertFalse(args.json)

    def test_explicit_scan_options(self):
        args = cli.parse_args(["scan", "--lang", "rust, go", "--labels", "bug", "--days", "7",
                               "--max-comments", "0", "--limit", "5", "--out", "x.md",
                               "--include-prs", "--json"])
        config = cli.config_from_args(args)
        self.assertEqual(config.languages, ["rust", "go"])
        self.assertEqual(config.labels, ["bug"])
        self.assertEqual((config.days, config.max_comments, config.limit), (7, 0, 5))
        self.assertTrue(config.include_prs)
        self.assertTrue(args.json)
        self.assertEqual(args.out, "x.md")

    def test_options_without_command_imply_scan(self):
        self.assertEqual(cli.parse_args(["--days", "3"]).days, 3)

    def test_invalid_values_rejected(self):
        for bad in (["--days", "0"], ["--limit", "-1"], ["--max-comments", "abc"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                cli.parse_args(bad)

    def test_help_exits_cleanly(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            cli.parse_args(["scan", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("--include-prs", out.getvalue())

    def test_main_writes_report_and_json(self):
        fake = FakeGitHub(issues=[make_item(1, repo="octo/demo")], stars={"octo/demo": 12})
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "report" / "opps.md"
            stdout, stderr = io.StringIO(), io.StringIO()
            with mock.patch("urllib.request.urlopen", side_effect=fake), \
                 mock.patch.dict(os.environ, {"GITHUB_TOKEN": "x"}), \
                 redirect_stdout(stdout), redirect_stderr(stderr):
                code = cli.main(["scan", "--lang", "python", "--out", str(out_file), "--json"])
            self.assertEqual(code, 0)
            self.assertIn("Item 1", out_file.read_text(encoding="utf-8"))
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["opportunities"][0]["repo"], "octo/demo")
        self.assertEqual(payload["opportunities"][0]["stars"], 12)
        self.assertIn("human", payload["notice"].lower())
        self.assertIn("Wrote 1 opportunities", stderr.getvalue())
        self.assertTrue(all(r.get_method() == "GET" for r in fake.requests))

    def test_main_returns_error_when_every_search_fails(self):
        fake = FakeGitHub(search_error=http_error(403, "API rate limit exceeded", rl_headers(remaining=0)))
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("urllib.request.urlopen", side_effect=fake), \
                 redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = cli.main(["--out", str(Path(tmp) / "o.md"), "--lang", "python"])
            self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
