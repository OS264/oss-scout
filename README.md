# oss-scout

A small command-line tool that finds open-source contribution opportunities on GitHub:
recent, low-competition issues labeled `good first issue` or `help wanted`, and
optionally open pull requests that are still waiting for their first review.

It writes what it finds to a local Markdown report, `opportunities.md`, with a draft
note and checklist for each item.

> [!IMPORTANT]
> **oss-scout is read-only and never posts anything.**
> It sends only `GET` requests to the GitHub REST API and writes one local file. It
> never creates issues, comments on issues or pull requests, submits reviews, or pushes
> to any repository. The drafts in the report are starting points. A human must read
> the project's contributing guide, check the item is still open and unclaimed, rewrite
> the draft in their own words, and post it by hand, or not at all.

## Requirements

- Python 3.11 or newer
- No third-party packages; it uses only the standard library

## Install

```bash
git clone https://github.com/OS264/oss-scout.git
cd oss-scout
pip install .          # installs the `oss-scout` command
```

Or run it straight from the source tree without installing:

```bash
PYTHONPATH=src python -m oss_scout.cli --help          # bash
$env:PYTHONPATH="src"; python -m oss_scout.cli --help  # PowerShell
```

## GitHub token (recommended)

oss-scout reads `GITHUB_TOKEN` from the environment. Without it, GitHub allows only
10 search requests per minute and 60 other requests per hour, and oss-scout prints a
warning. With a token the limits are 30 searches per minute and 5,000 requests per hour.
A fine-grained or classic token **with no scopes** is enough, because only public
data is read.

```bash
export GITHUB_TOKEN=ghp_...          # bash
$env:GITHUB_TOKEN="ghp_..."          # PowerShell
```

## Usage

```bash
oss-scout scan                                   # defaults below
oss-scout scan --lang python,go --days 7
oss-scout scan --labels "good first issue" --max-comments 0 --limit 10
oss-scout scan --include-prs --out reports/today.md --json
python -m oss_scout.cli                          # same as `oss-scout scan`
```

### Web UI

```bash
oss-scout ui                       # opens http://127.0.0.1:8765 in your browser
oss-scout ui --port 9000 --report-dir reports --no-browser
```

The UI does everything the CLI does, plus triage:

- **Settings panel:** pick languages and labels as chips (add your own), and set the
  time window, comment limit, result count, per-repo cap, PRs and star ranking.
  Before you run, it shows how many API requests the scan will use against your
  remaining quota. Settings are remembered in your browser.
- **Live rate limits:** search and core quota meters in the header, refreshed with a
  free `GET /rate_limit` call. A badge shows whether `GITHUB_TOKEN` is set.
- **Results:** ranked cards showing the match score, why each item matched, labels,
  comments, last update and stars. You can filter by type, status or text and sort
  by match, recency, comments or stars.
- **Triage:** mark items *Interested*, *Done* or *Skipped*.
- **Draft & checklist:** an editable draft and a pre-engagement checklist for each
  item, with copy and "open on GitHub" buttons. Drafts, checklist ticks and triage
  are stored only in your browser's local storage.
- **Report / JSON tabs:** view, copy or download the Markdown report and the JSON
  summary. The report is also saved to `--report-dir` unless you switch that off.

The UI is just as read-only as the CLI. It has no way to post anything; posting is
always something you do yourself on github.com. The server listens on `127.0.0.1`
only. It rejects requests from other websites (Host and Origin checks, JSON-only
POSTs) and only writes plain `*.md` file names inside the report folder.
`GITHUB_TOKEN` is read from the environment of the `oss-scout ui` process.

### CLI options

| Option | Default | Meaning |
|---|---|---|
| `--lang` | `python,rust,go,typescript` | Comma-separated repository languages. One search per language. |
| `--labels` | `good first issue,help wanted` | Comma-separated issue labels. An issue matches if it has **any** of them. |
| `--days` | `14` | Only items updated in the last N days. |
| `--max-comments` | `3` | Skip items with more comments than this. |
| `--limit` | `15` | Maximum items in the report. |
| `--max-per-repo` | `2` | At most N items from any one repository, so one busy repo can't fill the list. `0` means no cap. |
| `--out` | `opportunities.md` | Report path. Parent folders are created. |
| `--include-prs` | off | Also search open, non-draft PRs with no review yet (`is:pr is:open review:none`), for code review and PR help. |
| `--no-repo-stats` | off | Skip the per-repository star lookups to save API quota. |
| `--json` | off | Also print a JSON summary to stdout. Status messages then go to stderr, so the JSON can be piped. |

Exit codes: `0` success (including "no matches"), `1` every search failed (for example
rate-limited) or GitHub could not be reached, `2` invalid arguments.

## How it works

1. For each language, it runs `GET /search/issues` with
   `is:issue is:open archived:false language:<lang> label:<labels> updated:>=<date>`.
   With `--include-prs` it also runs
   `is:pr is:open draft:false review:none archived:false language:<lang> updated:>=<date>`.
2. Results are filtered client-side: issue searches drop anything with a
   `pull_request` object, PR searches keep only those, and items with more than
   `--max-comments` comments are dropped. Duplicates are merged.
3. Items are ranked by a score that combines freshness (45%), low competition by
   comment count (35%) and repository popularity by stars (20%). Stars come from
   `GET /repos/{owner}/{repo}`, looked up only for the shortlist.
   The final list keeps at most `--max-per-repo` items per repository, and with
   `--include-prs` each type gets up to half the slots so fresh PRs don't crowd out issues.
4. The report lists each item's title, type (Issue or PR), repository, URL, comment
   count, last update, why it matched, and a draft note with a manual checklist.

It reads the `X-RateLimit-Remaining` and `X-RateLimit-Reset` headers on every
response. It warns when the quota is nearly used up, and if GitHub refuses a search
because of the rate limit it stops, says when the limit resets, and still writes a
report with whatever it found so far.

## Development

```bash
python -m unittest discover -s tests -v
```

The tests mock `urllib.request.urlopen`, so they never touch the network.

## Using it responsibly

- Read each project's `CONTRIBUTING.md` and code of conduct before engaging.
- Don't claim several issues at once, and don't post generic or templated comments.
- Unsolicited reviews are welcome in some projects and not in others; check first.
- Treat the drafts as notes to yourself, not text to paste.

## License

MIT
