"""Command-line interface for oss-scout.

    oss-scout scan [options]
    python -m oss_scout.cli [options]      # same as "scan"

Read-only: it searches GitHub with GET requests and writes a local Markdown file.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from .client import GitHubClient, GitHubError
from .scout import (
    DEFAULT_DAYS,
    DEFAULT_LABELS,
    DEFAULT_LANGUAGES,
    DEFAULT_LIMIT,
    DEFAULT_MAX_COMMENTS,
    DEFAULT_MAX_PER_REPO,
    DEFAULT_OUT,
    HUMAN_REVIEW_NOTICE,
    ScanConfig,
    render_markdown,
    scan,
    split_csv,
    to_json_summary,
)

COMMANDS = {"scan", "ui"}


def _non_negative_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a whole number, got {value!r}")
    if number < 0:
        raise argparse.ArgumentTypeError("must be 0 or greater")
    return number


def _positive_int(value: str) -> int:
    number = _non_negative_int(value)
    if number == 0:
        raise argparse.ArgumentTypeError("must be 1 or greater")
    return number


def _add_scan_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--lang", default=DEFAULT_LANGUAGES,
                        help=f"comma-separated languages (default: {DEFAULT_LANGUAGES})")
    parser.add_argument("--labels", default=DEFAULT_LABELS,
                        help=f"comma-separated issue labels, any may match (default: {DEFAULT_LABELS})")
    parser.add_argument("--days", type=_positive_int, default=DEFAULT_DAYS,
                        help=f"only items updated in the last N days (default: {DEFAULT_DAYS})")
    parser.add_argument("--max-comments", type=_non_negative_int, default=DEFAULT_MAX_COMMENTS,
                        help=f"skip items with more comments than this (default: {DEFAULT_MAX_COMMENTS})")
    parser.add_argument("--limit", type=_positive_int, default=DEFAULT_LIMIT,
                        help=f"maximum opportunities in the report (default: {DEFAULT_LIMIT})")
    parser.add_argument("--max-per-repo", type=_non_negative_int, default=DEFAULT_MAX_PER_REPO,
                        help=f"at most N items from one repository, 0 = no cap (default: {DEFAULT_MAX_PER_REPO})")
    parser.add_argument("--out", default=DEFAULT_OUT,
                        help=f"Markdown report path (default: {DEFAULT_OUT})")
    parser.add_argument("--include-prs", action="store_true",
                        help="also list open PRs that have no review yet")
    parser.add_argument("--no-repo-stats", action="store_true",
                        help="skip per-repository star lookups (saves API quota)")
    parser.add_argument("--json", action="store_true",
                        help="also print a JSON summary to stdout (other messages go to stderr)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="oss-scout",
        description=(
            "Find open-source contribution opportunities on GitHub. Read-only: it never "
            "posts, comments or pushes. All drafts need human review."
        ),
        epilog=(
            "Run 'oss-scout scan --help' for scan options, or 'oss-scout ui' for the local web UI. "
            "Running with no command means 'scan'."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    scan_parser = sub.add_parser(
        "scan",
        help="search GitHub and write a Markdown report",
        description="Search GitHub (GET only) and write a local Markdown report.",
    )
    _add_scan_arguments(scan_parser)

    ui_parser = sub.add_parser(
        "ui",
        help="open the local web UI to run scans and review results",
        description=(
            "Start a local web UI (default http://127.0.0.1:8765). The UI runs read-only "
            "scans and writes reports into --report-dir. It never posts to GitHub."
        ),
    )
    ui_parser.add_argument("--host", default="127.0.0.1",
                           help="address to listen on (default: 127.0.0.1, this machine only)")
    ui_parser.add_argument("--port", type=_non_negative_int, default=8765,
                           help="port to listen on (default: 8765; 0 picks a free port)")
    ui_parser.add_argument("--report-dir", default=".",
                           help="folder where the UI saves Markdown reports (default: current folder)")
    ui_parser.add_argument("--no-browser", action="store_true",
                           help="don't open a browser window automatically")
    ui_parser.add_argument("--verbose", action="store_true", help="log every HTTP request")
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse arguments, treating a missing command as 'scan'."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or (args[0] not in COMMANDS and args[0] not in ("-h", "--help", "--version")):
        args = ["scan", *args]
    return build_parser().parse_args(args)


def config_from_args(args: argparse.Namespace) -> ScanConfig:
    return ScanConfig(
        languages=split_csv(args.lang),
        labels=split_csv(args.labels),
        days=args.days,
        max_comments=args.max_comments,
        limit=args.limit,
        include_prs=args.include_prs,
        max_per_repo=args.max_per_repo,
        fetch_repo_stats=not args.no_repo_stats,
    )


def run_scan(args: argparse.Namespace, client: GitHubClient | None = None) -> int:
    config = config_from_args(args)
    if not config.languages:
        print("error: --lang needs at least one language", file=sys.stderr)
        return 2
    info = sys.stderr if args.json else sys.stdout

    client = client or GitHubClient()
    try:
        result = scan(client, config)
    except GitHubError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    for warning in result.warnings:
        print(f"warning: {warning}", file=sys.stderr)

    out_path = Path(args.out)
    if out_path.parent and not out_path.parent.exists():
        out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_markdown(result, config), encoding="utf-8")

    print(f"Wrote {len(result.opportunities)} opportunities to {out_path}", file=info)
    for rate_limit in client.rate_limits.values():
        print(f"Rate limit: {rate_limit.describe()}", file=info)
    print(f"NOTE: {HUMAN_REVIEW_NOTICE}", file=info)

    if args.json:
        print(to_json_summary(result, config, str(out_path), client.rate_limits))

    if result.queries and result.searches_succeeded == 0:
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.command == "scan":
        return run_scan(args)
    if args.command == "ui":
        from .web import serve

        return serve(
            host=args.host,
            port=args.port,
            report_dir=args.report_dir,
            open_browser=not args.no_browser,
            verbose=args.verbose,
        )
    build_parser().print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
