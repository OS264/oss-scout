"""A minimal, read-only GitHub REST API client.

Only HTTP GET is ever issued. There is deliberately no method for POST, PATCH,
PUT or DELETE, so this client cannot create issues, comments, reviews or pushes.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

API_URL = "https://api.github.com"
USER_AGENT = "OS264-oss-scout"
ACCEPT = "application/vnd.github+json"
API_VERSION = "2022-11-28"

# GitHub's documented per-minute limits for the search API.
UNAUTHENTICATED_SEARCH_LIMIT = 10
AUTHENTICATED_SEARCH_LIMIT = 30

# Warn when this few requests remain in the current window.
LOW_REMAINING_THRESHOLD = 3

NO_TOKEN_WARNING = (
    "GITHUB_TOKEN is not set: using unauthenticated requests. GitHub allows only "
    f"{UNAUTHENTICATED_SEARCH_LIMIT} search requests/minute and 60 core requests/hour "
    f"without a token (vs {AUTHENTICATED_SEARCH_LIMIT} search/minute and 5000 core/hour "
    "with one). A token with no scopes is enough for public data."
)


class GitHubError(Exception):
    """Any failure talking to the GitHub API."""


class RateLimitError(GitHubError):
    """The API refused the request because a rate limit was hit."""

    def __init__(self, message: str, rate_limit: "RateLimit | None" = None):
        super().__init__(message)
        self.rate_limit = rate_limit


def _header(headers: object, name: str) -> str | None:
    """Read a header case-insensitively from a Message, HTTPMessage or dict."""
    if headers is None:
        return None
    value = headers.get(name)
    if value is None and isinstance(headers, dict):
        lowered = name.lower()
        for key, candidate in headers.items():
            if str(key).lower() == lowered:
                return candidate
    return value


def _int_or_none(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(str(value).strip())
    except ValueError:
        return None


@dataclass(frozen=True)
class RateLimit:
    """Rate-limit state from the X-RateLimit-* response headers."""

    limit: int | None = None
    remaining: int | None = None
    reset: int | None = None  # epoch seconds
    used: int | None = None
    resource: str | None = None

    @property
    def known(self) -> bool:
        return self.remaining is not None

    @property
    def exhausted(self) -> bool:
        return self.remaining is not None and self.remaining <= 0

    def reset_in(self, now: float | None = None) -> int | None:
        """Seconds until the window resets (never negative), if known."""
        if self.reset is None:
            return None
        current = time.time() if now is None else now
        return max(0, int(self.reset - current))

    def describe(self, now: float | None = None) -> str:
        if not self.known:
            return "rate limit unknown"
        resource = self.resource or "core"
        text = f"{resource}: {self.remaining}/{self.limit if self.limit is not None else '?'} remaining"
        seconds = self.reset_in(now)
        if seconds is not None:
            text += f", resets in {seconds}s"
        return text

    def to_dict(self) -> dict[str, object]:
        return {
            "resource": self.resource,
            "limit": self.limit,
            "remaining": self.remaining,
            "used": self.used,
            "reset": self.reset,
        }


def parse_rate_limit(headers: object) -> RateLimit:
    """Build a RateLimit from response headers. Missing headers become None."""
    return RateLimit(
        limit=_int_or_none(_header(headers, "X-RateLimit-Limit")),
        remaining=_int_or_none(_header(headers, "X-RateLimit-Remaining")),
        reset=_int_or_none(_header(headers, "X-RateLimit-Reset")),
        used=_int_or_none(_header(headers, "X-RateLimit-Used")),
        resource=_header(headers, "X-RateLimit-Resource"),
    )


@dataclass
class GitHubClient:
    """Read-only GitHub REST client. Every request is a GET."""

    token: str | None = None
    base_url: str = API_URL
    timeout: float = 30.0
    rate_limits: dict[str, RateLimit] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.token is None:
            self.token = os.environ.get("GITHUB_TOKEN") or None
        if not self.token:
            self.warn(NO_TOKEN_WARNING)

    @property
    def authenticated(self) -> bool:
        return bool(self.token)

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def headers(self) -> dict[str, str]:
        headers = {
            "Accept": ACCEPT,
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": API_VERSION,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def build_url(self, path: str, params: dict[str, object] | None = None) -> str:
        url = self.base_url.rstrip("/") + "/" + path.lstrip("/")
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        return url

    def get(self, path: str, params: dict[str, object] | None = None) -> object:
        """GET a JSON resource. Raises RateLimitError or GitHubError on failure."""
        url = self.build_url(path, params)
        request = urllib.request.Request(url, headers=self.headers(), method="GET")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                rate_limit = parse_rate_limit(response.headers)
                body = response.read()
        except urllib.error.HTTPError as exc:
            rate_limit = parse_rate_limit(exc.headers)
            self._record(rate_limit)
            message = self._error_message(exc)
            if exc.code == 429 or (
                exc.code == 403 and (rate_limit.exhausted or "rate limit" in message.lower())
            ):
                raise RateLimitError(self._rate_limit_message(rate_limit, message), rate_limit) from exc
            if exc.code == 401:
                raise GitHubError(
                    "GitHub rejected the credentials (401). Check that GITHUB_TOKEN is valid."
                ) from exc
            raise GitHubError(f"GitHub API returned HTTP {exc.code} for {path}: {message}") from exc
        except urllib.error.URLError as exc:
            raise GitHubError(f"Could not reach GitHub ({exc.reason}).") from exc

        self._record(rate_limit)
        if rate_limit.known and not rate_limit.exhausted and rate_limit.remaining <= LOW_REMAINING_THRESHOLD:
            self.warn(f"GitHub rate limit is nearly used up ({rate_limit.describe()}).")
        try:
            return json.loads(body.decode("utf-8") if isinstance(body, bytes) else body)
        except (ValueError, UnicodeDecodeError) as exc:
            raise GitHubError(f"GitHub returned invalid JSON for {path}.") from exc

    def search_issues(self, query: str, per_page: int = 50, page: int = 1) -> dict[str, object]:
        """GET /search/issues (covers both issues and pull requests)."""
        return self.get(
            "/search/issues",
            {"q": query, "sort": "updated", "order": "desc", "per_page": per_page, "page": page},
        )

    def get_repo(self, full_name: str) -> dict[str, object]:
        """GET /repos/{owner}/{repo}."""
        owner, _, repo = full_name.partition("/")
        return self.get(f"/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}")

    def get_rate_limit(self) -> dict[str, RateLimit]:
        """GET /rate_limit. This call does not count against the quota."""
        data = self.get("/rate_limit")
        resources = data.get("resources", {}) if isinstance(data, dict) else {}
        limits = {}
        for name in ("core", "search"):
            info = resources.get(name)
            if isinstance(info, dict):
                limits[name] = RateLimit(
                    limit=info.get("limit"),
                    remaining=info.get("remaining"),
                    reset=info.get("reset"),
                    used=info.get("used"),
                    resource=name,
                )
        return limits

    def _record(self, rate_limit: RateLimit) -> None:
        if rate_limit.known:
            self.rate_limits[rate_limit.resource or "core"] = rate_limit

    @staticmethod
    def _error_message(exc: urllib.error.HTTPError) -> str:
        try:
            raw = exc.read()
            data = json.loads(raw.decode("utf-8")) if raw else {}
            return str(data.get("message") or exc.reason)
        except Exception:  # body may be missing or not JSON
            return str(exc.reason)

    def _rate_limit_message(self, rate_limit: RateLimit, detail: str) -> str:
        parts = [f"GitHub rate limit exceeded ({detail})."]
        seconds = rate_limit.reset_in()
        if seconds is not None:
            parts.append(f"Try again in about {seconds} seconds.")
        if not self.authenticated:
            parts.append(
                "Set GITHUB_TOKEN to raise the search limit from "
                f"{UNAUTHENTICATED_SEARCH_LIMIT} to {AUTHENTICATED_SEARCH_LIMIT} requests/minute."
            )
        return " ".join(parts)
