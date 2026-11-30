"""Local web UI for oss-scout, built on the standard library's http.server.

    oss-scout ui                      # http://127.0.0.1:8765 and opens a browser

The UI only talks to this local server. The server only sends GET requests to
GitHub and writes reports into one local folder. Nothing is ever posted to GitHub.

Safety measures for a local server:
- binds to 127.0.0.1 by default;
- rejects requests whose Host header is not this server (DNS-rebinding guard);
- POSTs must be same-origin JSON (blocks cross-site form posts / CSRF);
- report files are plain ``*.md`` names written only inside ``report_dir``.
"""

from __future__ import annotations

import json
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
    draft_note,
    render_markdown,
    review_checklist,
    scan,
    split_csv,
    to_json_summary,
)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
STATIC_DIR = Path(__file__).with_name("static")
MAX_BODY_BYTES = 64 * 1024
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

LIMITS = {
    "days": (1, 365),
    "max_comments": (0, 100),
    "limit": (1, 100),
    "max_per_repo": (0, 50),
}


class ValidationError(ValueError):
    """Bad input from the UI; reported as HTTP 400."""


# --------------------------------------------------------------------------- input


def _as_list(value: object, default: str) -> list[str]:
    if value is None:
        return split_csv(default)
    if isinstance(value, str):
        return split_csv(value)
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return split_csv(",".join(value))
    raise ValidationError("expected a list of strings or a comma-separated string")


def _as_int(data: dict, key: str, default: int) -> int:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValidationError(f"{key} must be a whole number")
    try:
        number = int(value)
    except ValueError:
        raise ValidationError(f"{key} must be a whole number") from None
    low, high = LIMITS[key]
    if not low <= number <= high:
        raise ValidationError(f"{key} must be between {low} and {high}")
    return number


def config_from_payload(data: dict) -> ScanConfig:
    if not isinstance(data, dict):
        raise ValidationError("request body must be a JSON object")
    languages = _as_list(data.get("languages"), DEFAULT_LANGUAGES)
    if not languages:
        raise ValidationError("pick at least one language")
    for term in languages + _as_list(data.get("labels"), DEFAULT_LABELS):
        if len(term) > 60 or '"' in term:
            raise ValidationError(f"invalid language or label: {term[:60]!r}")
    return ScanConfig(
        languages=languages,
        labels=_as_list(data.get("labels"), DEFAULT_LABELS),
        days=_as_int(data, "days", DEFAULT_DAYS),
        max_comments=_as_int(data, "max_comments", DEFAULT_MAX_COMMENTS),
        limit=_as_int(data, "limit", DEFAULT_LIMIT),
        include_prs=bool(data.get("include_prs", False)),
        max_per_repo=_as_int(data, "max_per_repo", DEFAULT_MAX_PER_REPO),
        fetch_repo_stats=bool(data.get("fetch_repo_stats", True)),
    )


def safe_report_path(report_dir: Path, name: object) -> Path | None:
    """Resolve a report filename inside report_dir. Empty means 'don't write'."""
    if name is None or name == "":
        return None
    if not isinstance(name, str):
        raise ValidationError("report file name must be text")
    name = name.strip()
    if (
        len(name) > 100
        or not name.lower().endswith(".md")
        or name.startswith(".")
        or any(ch in name for ch in '/\\:*?"<>|')
        or any(ord(ch) < 32 for ch in name)
    ):
        raise ValidationError("report file must be a plain name ending in .md, e.g. opportunities.md")
    path = (report_dir / name).resolve()
    if path.parent != report_dir.resolve():
        raise ValidationError("report file must stay inside the report folder")
    return path


# --------------------------------------------------------------------------- app


class ScoutApp:
    """The UI's backend. One scan at a time."""

    def __init__(self, report_dir: Path, client_factory=GitHubClient):
        self.report_dir = Path(report_dir).resolve()
        self.client_factory = client_factory
        self._lock = threading.Lock()
        self.last_result: dict | None = None

    def config(self) -> dict:
        client = self.client_factory()
        return {
            "version": __version__,
            "notice": HUMAN_REVIEW_NOTICE,
            "authenticated": client.authenticated,
            "token_warning": None if client.authenticated else client.warnings[0],
            "report_dir": str(self.report_dir),
            "defaults": {
                "languages": split_csv(DEFAULT_LANGUAGES),
                "labels": split_csv(DEFAULT_LABELS),
                "days": DEFAULT_DAYS,
                "max_comments": DEFAULT_MAX_COMMENTS,
                "limit": DEFAULT_LIMIT,
                "include_prs": False,
                "max_per_repo": DEFAULT_MAX_PER_REPO,
                "fetch_repo_stats": True,
                "out": DEFAULT_OUT,
            },
            "limits": {key: {"min": low, "max": high} for key, (low, high) in LIMITS.items()},
        }

    def rate_limit(self) -> dict:
        client = self.client_factory()
        limits = client.get_rate_limit()
        return {
            "authenticated": client.authenticated,
            "resources": {name: rl.to_dict() for name, rl in limits.items()},
        }

    def run_scan(self, data: dict) -> dict:
        config = config_from_payload(data)
        out_path = safe_report_path(self.report_dir, data.get("out", DEFAULT_OUT))
        if not self._lock.acquire(blocking=False):
            raise BusyError("a scan is already running")
        try:
            started = time.monotonic()
            client = self.client_factory()
            result = scan(client, config)
            markdown = render_markdown(result, config)
            if out_path is not None:
                self.report_dir.mkdir(parents=True, exist_ok=True)
                out_path.write_text(markdown, encoding="utf-8")
            payload = json.loads(
                to_json_summary(result, config, str(out_path) if out_path else "", client.rate_limits)
            )
            for item in payload["opportunities"]:
                kind = item["type"]
                item["draft"] = draft_note(kind)
                item["checklist"] = review_checklist(kind)
            payload.update(
                ok=not (result.queries and result.searches_succeeded == 0),
                searches_succeeded=result.searches_succeeded,
                duration_ms=int((time.monotonic() - started) * 1000),
                report_markdown=markdown,
                authenticated=client.authenticated,
            )
            self.last_result = payload
            return payload
        finally:
            self._lock.release()


class BusyError(RuntimeError):
    """A scan is already in progress; reported as HTTP 409."""


# --------------------------------------------------------------------------- http


class Handler(BaseHTTPRequestHandler):
    server_version = f"oss-scout/{__version__}"
    server: "ScoutServer"

    # -- plumbing
    def log_message(self, format: str, *args) -> None:  # noqa: A002 (stdlib name)
        if self.server.verbose:
            super().log_message(format, *args)

    def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: object) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8")

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"error": message})

    def _host_ok(self) -> bool:
        return (self.headers.get("Host") or "").lower() in self.server.allowed_hosts

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return True  # non-browser client (curl, tests); Host is still checked
        return origin.lower() in {f"http://{host}" for host in self.server.allowed_hosts}

    # -- routes
    def do_GET(self) -> None:
        if not self._host_ok():
            return self._error(HTTPStatus.FORBIDDEN, "unexpected Host header")
        path = self.path.split("?", 1)[0]
        app = self.server.app
        if path in ("/", "/index.html"):
            body = (STATIC_DIR / "index.html").read_bytes()
            return self._send(
                HTTPStatus.OK,
                body,
                "text/html; charset=utf-8",
                {
                    "Content-Security-Policy": (
                        "default-src 'none'; script-src 'self' 'unsafe-inline'; "
                        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                        "connect-src 'self'; base-uri 'none'; form-action 'none'; "
                        "frame-ancestors 'none'"
                    ),
                    "X-Frame-Options": "DENY",
                },
            )
        if path == "/api/config":
            return self._json(HTTPStatus.OK, app.config())
        if path == "/api/rate-limit":
            try:
                return self._json(HTTPStatus.OK, app.rate_limit())
            except GitHubError as exc:
                return self._error(HTTPStatus.BAD_GATEWAY, str(exc))
        if path == "/api/last":
            return self._json(HTTPStatus.OK, app.last_result or {})
        return self._error(HTTPStatus.NOT_FOUND, "not found")

    do_HEAD = do_GET

    def do_POST(self) -> None:
        if not self._host_ok():
            return self._error(HTTPStatus.FORBIDDEN, "unexpected Host header")
        if not self._origin_ok():
            return self._error(HTTPStatus.FORBIDDEN, "cross-origin requests are not allowed")
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            return self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "send application/json")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request body too large")
        path = self.path.split("?", 1)[0]
        if path != "/api/scan":
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._error(HTTPStatus.BAD_REQUEST, "invalid JSON")
        try:
            return self._json(HTTPStatus.OK, self.server.app.run_scan(data))
        except ValidationError as exc:
            return self._error(HTTPStatus.BAD_REQUEST, str(exc))
        except BusyError as exc:
            return self._error(HTTPStatus.CONFLICT, str(exc))
        except GitHubError as exc:
            return self._error(HTTPStatus.BAD_GATEWAY, str(exc))


class ScoutServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], app: ScoutApp, verbose: bool = False):
        super().__init__(address, Handler)
        self.app = app
        self.verbose = verbose
        host, port = address[0], self.server_address[1]
        names = LOOPBACK_HOSTS | {host}
        self.allowed_hosts = {f"{name}:{port}" for name in names} | {f"[::1]:{port}"}

    @property
    def url(self) -> str:
        host = self.server_address[0]
        shown = "127.0.0.1" if host in ("0.0.0.0", "") else host
        return f"http://{shown}:{self.server_address[1]}/"


def create_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    report_dir: Path | str = ".",
    client_factory=GitHubClient,
    verbose: bool = False,
) -> ScoutServer:
    return ScoutServer((host, port), ScoutApp(Path(report_dir), client_factory), verbose=verbose)


def serve(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    report_dir: Path | str = ".",
    open_browser: bool = True,
    verbose: bool = False,
) -> int:
    try:
        server = create_server(host, port, report_dir, verbose=verbose)
    except OSError as exc:
        print(f"error: could not start the UI on {host}:{port} ({exc}). Try --port.")
        return 1
    print(f"oss-scout UI running at {server.url}")
    print(f"Reports are written to {server.app.report_dir}")
    if host not in LOOPBACK_HOSTS:
        print("warning: listening on a non-loopback address; other machines may reach this UI.")
    print(f"NOTE: {HUMAN_REVIEW_NOTICE}")
    print("Press Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.5, webbrowser.open, args=(server.url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        server.server_close()
    return 0
