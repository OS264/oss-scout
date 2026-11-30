"""Search, filter, rank and render contribution opportunities.

Everything here is read-only: it calls GitHubClient.get (GET only) and returns
data or Markdown text. Nothing is ever posted back to GitHub.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .client import GitHubClient, GitHubError, RateLimitError

DEFAULT_LANGUAGES = "python,rust,go,typescript"
DEFAULT_LABELS = "good first issue,help wanted"
DEFAULT_DAYS = 14
DEFAULT_MAX_COMMENTS = 3
DEFAULT_LIMIT = 15
DEFAULT_MAX_PER_REPO = 2
DEFAULT_OUT = "opportunities.md"

ISSUE = "Issue"
PR = "PR"

HUMAN_REVIEW_NOTICE = (
    "oss-scout is read-only. It never opens issues, posts comments, submits reviews "
    "or pushes code. Every draft below is a local starting point that a human must "
    "review, rewrite and post manually, after checking the project's contributing guide."
)

# Ranking weights; they sum to 1.0.
WEIGHT_FRESHNESS = 0.45
WEIGHT_COMPETITION = 0.35
WEIGHT_POPULARITY = 0.20
# Stars at which the popularity score reaches 0.5 (saturating curve).
POPULARITY_HALF_POINT = 500


@dataclass
class ScanConfig:
    languages: list[str] = field(default_factory=lambda: split_csv(DEFAULT_LANGUAGES))
    labels: list[str] = field(default_factory=lambda: split_csv(DEFAULT_LABELS))
    days: int = DEFAULT_DAYS
    max_comments: int = DEFAULT_MAX_COMMENTS
    limit: int = DEFAULT_LIMIT
    include_prs: bool = False
    max_per_repo: int = DEFAULT_MAX_PER_REPO  # 0 = no cap
    fetch_repo_stats: bool = True
    per_page: int = 50


@dataclass
class Opportunity:
    kind: str
    title: str
    repo: str
    url: str
    number: int | None
    comments: int
    updated_at: datetime
    created_at: datetime | None = None
    labels: list[str] = field(default_factory=list)
    language: str | None = None
    stars: int | None = None
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "type": self.kind,
            "title": self.title,
            "repo": self.repo,
            "url": self.url,
            "number": self.number,
            "comments": self.comments,
            "updated_at": self.updated_at.isoformat(),
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "labels": self.labels,
            "language": self.language,
            "stars": self.stars,
            "score": round(self.score, 4),
            "reasons": self.reasons,
        }


@dataclass
class ScanResult:
    opportunities: list[Opportunity]
    queries: list[str]
    warnings: list[str]
    candidates_seen: int
    generated_at: datetime
    searches_succeeded: int = 0


# --------------------------------------------------------------------------- helpers


def split_csv(value: str | None) -> list[str]:
    """Split a comma-separated string, trimming blanks and duplicates (order kept)."""
    if not value:
        return []
    seen: list[str] = []
    for part in value.split(","):
        item = part.strip()
        if item and item.lower() not in (s.lower() for s in seen):
            seen.append(item)
    return seen


def parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _quote(term: str) -> str:
    return f'"{term}"' if any(ch.isspace() for ch in term) else term


def build_issue_query(labels: list[str], language: str, since: datetime) -> str:
    """Open issues in one language carrying ANY of the labels (comma = OR)."""
    parts = ["is:issue", "is:open", "archived:false", f"language:{_quote(language)}"]
    if labels:
        parts.append("label:" + ",".join(_quote(label) for label in labels))
    parts.append(f"updated:>={since.date().isoformat()}")
    return " ".join(parts)


def build_pr_query(language: str, since: datetime) -> str:
    """Open, non-draft PRs in one language that have no reviews yet."""
    return " ".join(
        [
            "is:pr",
            "is:open",
            "draft:false",
            "review:none",
            "archived:false",
            f"language:{_quote(language)}",
            f"updated:>={since.date().isoformat()}",
        ]
    )


def repo_full_name(item: dict) -> str:
    """owner/repo from repository_url (https://api.github.com/repos/owner/repo)."""
    url = item.get("repository_url") or ""
    marker = "/repos/"
    if marker in url:
        return url.split(marker, 1)[1].strip("/")
    html = item.get("html_url") or ""
    if "github.com/" in html:
        segments = html.split("github.com/", 1)[1].split("/")
        if len(segments) >= 2:
            return f"{segments[0]}/{segments[1]}"
    return "unknown/unknown"


def is_pull_request(item: dict) -> bool:
    return item.get("pull_request") is not None


def filter_items(items: list[dict], kind: str, max_comments: int) -> list[dict]:
    """Keep items of the requested kind with at most max_comments comments."""
    kept = []
    for item in items:
        if kind == ISSUE and is_pull_request(item):
            continue
        if kind == PR and not is_pull_request(item):
            continue
        if item.get("state", "open") != "open":
            continue
        if int(item.get("comments") or 0) > max_comments:
            continue
        kept.append(item)
    return kept


def item_labels(item: dict) -> list[str]:
    names = []
    for label in item.get("labels") or []:
        name = label.get("name") if isinstance(label, dict) else str(label)
        if name:
            names.append(name)
    return names


def to_opportunity(item: dict, kind: str, language: str | None) -> Opportunity | None:
    updated = parse_timestamp(item.get("updated_at"))
    if updated is None:
        return None
    return Opportunity(
        kind=kind,
        title=" ".join(str(item.get("title") or "(untitled)").split()),
        repo=repo_full_name(item),
        url=item.get("html_url") or "",
        number=item.get("number"),
        comments=int(item.get("comments") or 0),
        updated_at=updated,
        created_at=parse_timestamp(item.get("created_at")),
        labels=item_labels(item),
        language=language,
    )


# --------------------------------------------------------------------------- ranking


def freshness_score(updated_at: datetime, now: datetime, days: int) -> float:
    age_days = max(0.0, (now - updated_at).total_seconds() / 86400)
    return max(0.0, 1.0 - age_days / max(days, 1))


def competition_score(comments: int, max_comments: int) -> float:
    return max(0.0, 1.0 - comments / (max_comments + 1))


def popularity_score(stars: int | None) -> float:
    if not stars or stars < 0:
        return 0.0
    return stars / (stars + POPULARITY_HALF_POINT)


def score_opportunity(opp: Opportunity, now: datetime, config: ScanConfig) -> float:
    return (
        WEIGHT_FRESHNESS * freshness_score(opp.updated_at, now, config.days)
        + WEIGHT_COMPETITION * competition_score(opp.comments, config.max_comments)
        + WEIGHT_POPULARITY * popularity_score(opp.stars)
    )


def diversify(ranked: list[Opportunity], limit: int, max_per_repo: int) -> list[Opportunity]:
    """Take the best `limit` items, at most `max_per_repo` from any one repository."""
    if max_per_repo <= 0:
        return ranked[:limit]
    picked: list[Opportunity] = []
    per_repo: dict[str, int] = {}
    for opp in ranked:
        if per_repo.get(opp.repo, 0) >= max_per_repo:
            continue
        per_repo[opp.repo] = per_repo.get(opp.repo, 0) + 1
        picked.append(opp)
        if len(picked) >= limit:
            break
    return picked


def select_top(ranked: list[Opportunity], config: ScanConfig) -> list[Opportunity]:
    """Final pick: per-repo cap, and when PRs are included, a fair issue/PR split.

    Fresh PRs with no reviews tend to outscore issues, so each kind is guaranteed
    up to half the slots; slots one kind can't fill go to the other. Rank order
    is preserved.
    """
    pool = diversify(ranked, len(ranked), config.max_per_repo)
    if not config.include_prs:
        return pool[: config.limit]
    issues = [o for o in pool if o.kind == ISSUE]
    prs = [o for o in pool if o.kind == PR]
    half = (config.limit + 1) // 2
    take_issues = min(len(issues), max(half, config.limit - len(prs)))
    take_prs = min(len(prs), config.limit - take_issues)
    chosen = {id(o) for o in issues[:take_issues] + prs[:take_prs]}
    return [o for o in pool if id(o) in chosen]


def rank(opportunities: list[Opportunity], now: datetime, config: ScanConfig) -> list[Opportunity]:
    for opp in opportunities:
        opp.score = score_opportunity(opp, now, config)
    return sorted(
        opportunities,
        key=lambda o: (-o.score, o.comments, -o.updated_at.timestamp(), o.url),
    )


def explain(opp: Opportunity, now: datetime, config: ScanConfig) -> list[str]:
    reasons = []
    if opp.kind == ISSUE:
        wanted = {label.lower() for label in config.labels}
        matched = [label for label in opp.labels if label.lower() in wanted]
        if matched:
            reasons.append("Labeled " + ", ".join(f"`{m}`" for m in matched))
    else:
        reasons.append("Open, non-draft PR with no reviews yet: a code-review opportunity")
    if opp.language:
        reasons.append(f"Repository language matches `{opp.language}`")
    if opp.comments == 0:
        reasons.append("No comments yet, so nobody appears to be on it")
    else:
        plural = "s" if opp.comments != 1 else ""
        reasons.append(f"Low competition: {opp.comments} comment{plural} (limit {config.max_comments})")
    age = max(0, (now - opp.updated_at).days)
    reasons.append("Updated today" if age == 0 else f"Updated {age} day{'s' if age != 1 else ''} ago")
    if opp.stars is not None:
        reasons.append(f"Repository has {opp.stars:,} stars")
    return reasons


# --------------------------------------------------------------------------- scanning


def scan(client: GitHubClient, config: ScanConfig, now: datetime | None = None) -> ScanResult:
    """Run the searches, filter, enrich with repo stars and rank. Read-only."""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=config.days)
    warnings: list[str] = []
    queries: list[str] = []
    found: dict[str, Opportunity] = {}
    seen = 0
    succeeded = 0

    plan: list[tuple[str, str, str]] = []
    for language in config.languages:
        plan.append((ISSUE, language, build_issue_query(config.labels, language, since)))
    if config.include_prs:
        for language in config.languages:
            plan.append((PR, language, build_pr_query(language, since)))

    for kind, language, query in plan:
        queries.append(query)
        try:
            data = client.search_issues(query, per_page=config.per_page)
        except RateLimitError as exc:
            warnings.append(f"Stopped searching early: {exc}")
            break
        except GitHubError as exc:
            warnings.append(f"Search failed for `{query}`: {exc}")
            continue
        succeeded += 1
        if isinstance(data, dict) and data.get("incomplete_results"):
            warnings.append(f"GitHub returned incomplete results for `{query}`.")
        items = data.get("items", []) if isinstance(data, dict) else []
        seen += len(items)
        for item in filter_items(items, kind, config.max_comments):
            opp = to_opportunity(item, kind, language)
            if opp and opp.url and opp.url not in found:
                found[opp.url] = opp

    ranked = rank(list(found.values()), now, config)

    if config.fetch_repo_stats and ranked:
        # Only look up repos that could make the cut, to save core API quota.
        shortlist = diversify(ranked, config.limit * 2, config.max_per_repo)
        _attach_stars(client, shortlist, warnings)
        ranked = rank(ranked, now, config)

    top = select_top(ranked, config)
    for opp in top:
        opp.reasons = explain(opp, now, config)

    for message in client.warnings:
        if message not in warnings:
            warnings.insert(0, message)

    return ScanResult(
        opportunities=top,
        queries=queries,
        warnings=warnings,
        candidates_seen=seen,
        searches_succeeded=succeeded,
        generated_at=now,
    )


def _attach_stars(client: GitHubClient, opportunities: list[Opportunity], warnings: list[str]) -> None:
    stars: dict[str, int | None] = {}
    for opp in opportunities:
        if opp.repo not in stars:
            try:
                repo = client.get_repo(opp.repo)
                stars[opp.repo] = int(repo.get("stargazers_count") or 0)
            except RateLimitError as exc:
                warnings.append(f"Skipped remaining repository star lookups: {exc}")
                break
            except GitHubError:
                stars[opp.repo] = None
        opp.stars = stars.get(opp.repo)


# --------------------------------------------------------------------------- output


def _md_cell(text: str) -> str:
    return text.replace("|", "\\|")


def draft_note(kind: str) -> str:
    """A local-only draft starting point. Never posted by oss-scout."""
    if kind == PR:
        return (
            "Thanks for this PR! I had a look at <area> and noticed <specific observation>.\n"
            "Could you <concrete, kind suggestion>? Happy to help test <scenario>."
        )
    return (
        "Hi! I'd like to help with this. My understanding is <restate the problem>.\n"
        "I'm planning to <short approach>. Does that sound right before I start?"
    )


def review_checklist(kind: str) -> list[str]:
    """Manual steps a human should take before acting on an item."""
    if kind == PR:
        return [
            "Read CONTRIBUTING.md and the code of conduct",
            "Check whether maintainers welcome reviews from outside contributors",
            "Check out the branch locally and run the tests",
            "Read the full diff and the linked issue, not just the description",
            "Check CI status and existing discussion first",
            "Rewrite the note above in your own words and post it yourself, or not at all",
        ]
    return [
        "Read CONTRIBUTING.md and the code of conduct",
        "Confirm nobody is assigned or already working on it",
        "Reproduce the problem or confirm the request locally",
        "Check for linked or duplicate PRs",
        "Rewrite the comment above in your own words and post it yourself, or not at all",
    ]


def _draft(opp: Opportunity) -> list[str]:
    heading = "Draft review note" if opp.kind == PR else "Draft comment"
    lines = [f"**{heading} (local only; rewrite before posting anything):**", ""]
    lines += [f"> {line}" for line in draft_note(opp.kind).splitlines()]
    lines += ["", "**Manual review checklist:**", ""]
    lines += [f"- [ ] {step}" for step in review_checklist(opp.kind)]
    return lines


def render_markdown(result: ScanResult, config: ScanConfig) -> str:
    lines = [
        "# Open-source contribution opportunities",
        "",
        f"> **Human review required.** {HUMAN_REVIEW_NOTICE}",
        "",
        f"- Generated: {result.generated_at.strftime('%Y-%m-%d %H:%M UTC')}",
        f"- Languages: {', '.join(config.languages) or 'any'}",
        f"- Issue labels: {', '.join(config.labels) or 'any'}",
        f"- Updated within: {config.days} days",
        f"- Max comments: {config.max_comments}",
        f"- Pull requests included: {'yes' if config.include_prs else 'no'}",
        f"- Max per repository: {config.max_per_repo or 'no cap'}",
        f"- Results: {len(result.opportunities)} shown, {result.candidates_seen} search hits scanned",
        "",
    ]

    if result.warnings:
        lines += ["## Warnings", ""]
        lines += [f"- {w}" for w in result.warnings]
        lines.append("")

    if not result.opportunities:
        lines += [
            "## No matches",
            "",
            "Nothing matched these filters. Try a larger `--days`, a higher "
            "`--max-comments`, more `--lang` values or `--include-prs`.",
            "",
        ]
        return "\n".join(lines)

    lines += [
        "## Summary",
        "",
        "| # | Type | Repository | Title | Comments | Updated |",
        "|---|------|------------|-------|----------|---------|",
    ]
    for index, opp in enumerate(result.opportunities, 1):
        lines.append(
            f"| {index} | {opp.kind} | {_md_cell(opp.repo)} | "
            f"[{_md_cell(opp.title)}]({opp.url}) | {opp.comments} | {opp.updated_at.date().isoformat()} |"
        )
    lines.append("")

    for index, opp in enumerate(result.opportunities, 1):
        number = f" #{opp.number}" if opp.number is not None else ""
        lines += [
            f"## {index}. {opp.title}",
            "",
            f"- **Type:** {opp.kind}",
            f"- **Repository:** `{opp.repo}`{number}",
            f"- **URL:** {opp.url}",
            f"- **Comments:** {opp.comments}",
            f"- **Updated:** {opp.updated_at.date().isoformat()}",
        ]
        if opp.labels:
            lines.append("- **Labels:** " + ", ".join(f"`{label}`" for label in opp.labels))
        lines += ["", "**Why it matches:**", ""]
        lines += [f"- {reason}" for reason in opp.reasons]
        lines.append("")
        lines += _draft(opp)
        lines.append("")

    lines += ["---", "", f"_{HUMAN_REVIEW_NOTICE}_", ""]
    return "\n".join(lines)


def to_json_summary(result: ScanResult, config: ScanConfig, out_path: str, rate_limits: dict) -> str:
    payload = {
        "generated_at": result.generated_at.isoformat(),
        "report": out_path,
        "notice": HUMAN_REVIEW_NOTICE,
        "filters": {
            "languages": config.languages,
            "labels": config.labels,
            "days": config.days,
            "max_comments": config.max_comments,
            "limit": config.limit,
            "include_prs": config.include_prs,
            "max_per_repo": config.max_per_repo,
        },
        "candidates_seen": result.candidates_seen,
        "count": len(result.opportunities),
        "queries": result.queries,
        "warnings": result.warnings,
        "rate_limits": {name: rl.to_dict() for name, rl in rate_limits.items()},
        "opportunities": [opp.to_dict() for opp in result.opportunities],
    }
    return json.dumps(payload, indent=2)
