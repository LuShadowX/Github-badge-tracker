#!/usr/bin/env python3
"""ghbadge - show how close a GitHub user is to each profile achievement.

Talks to the GitHub REST and GraphQL APIs. No third-party dependencies.

    ghbadge                 # the authenticated user
    ghbadge octocat         # someone else
    ghbadge --json          # machine-readable

Auth: set GH_TOKEN or GITHUB_TOKEN, or install the gh CLI and log in.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

__version__ = "0.1.0"

API = "https://api.github.com"
GRAPHQL = "https://api.github.com/graphql"
UA = f"ghbadge/{__version__}"

# name -> tier thresholds, in the order GitHub awards them
TIERS = {
    "Pull Shark": (2, 16, 128, 1024),
    "Pair Extraordinaire": (1, 10, 24, 48),
    "Galaxy Brain": (2, 8, 16, 32),
    "Starstruck": (16, 128, 512, 4096),
}
TIER_NAMES = ("default", "bronze", "silver", "gold")

CO_AUTHOR = re.compile(r"^co-authored-by:\s*(.+?)\s*<(.+?)>\s*$", re.I | re.M)


class GitHubError(RuntimeError):
    pass


# --- plumbing ---------------------------------------------------------------


def find_token() -> str:
    for var in ("GH_TOKEN", "GITHUB_TOKEN"):
        token = os.environ.get(var)
        if token:
            return token
    try:
        out = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        out = None
    if out and out.returncode == 0 and out.stdout.strip():
        return out.stdout.strip()
    raise GitHubError(
        "No GitHub token found. Set GH_TOKEN, or run `gh auth login`."
    )


def request(url: str, token: str, *, data: dict | None = None) -> dict | list:
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": UA,
            **({"Content-Type": "application/json"} if body else {}),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        if exc.code in (403, 429) and "rate limit" in detail.lower():
            raise GitHubError("GitHub API rate limit hit. Wait a minute.") from exc
        if exc.code == 404:
            raise GitHubError(f"Not found: {url}") from exc
        raise GitHubError(f"GitHub API {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise GitHubError(f"Network error: {exc.reason}") from exc


def rest(path: str, token: str, **params) -> dict | list:
    url = f"{API}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return request(url, token)


def graphql(query: str, token: str, **variables) -> dict:
    payload = request(GRAPHQL, token, data={"query": query, "variables": variables})
    if payload.get("errors"):
        raise GitHubError(payload["errors"][0].get("message", "GraphQL error"))
    return payload["data"]


def search_count(query: str, token: str) -> int:
    return rest("/search/issues", token, q=query, per_page=1)["total_count"]


# --- metrics ----------------------------------------------------------------


def merged_prs(login: str, token: str) -> list[tuple[str, int]]:
    """Every merged PR authored by login, as (owner/repo, number)."""
    prs: list[tuple[str, int]] = []
    page = 1
    while True:
        result = rest(
            "/search/issues",
            token,
            q=f"is:pr author:{login} is:merged",
            per_page=100,
            page=page,
        )
        for item in result["items"]:
            repo = "/".join(item["repository_url"].split("/")[-2:])
            prs.append((repo, item["number"]))
        if len(prs) >= result["total_count"] or not result["items"]:
            break
        page += 1
        if page > 10:  # search API caps out at 1000 results
            break
    return prs


def coauthored_count(prs: list[tuple[str, int]], login: str, token: str) -> int:
    """Merged PRs whose commits carry a Co-authored-by trailer."""
    total = 0
    for repo, number in prs:
        try:
            commits = rest(f"/repos/{repo}/pulls/{number}/commits", token, per_page=100)
        except GitHubError:
            continue  # repo may have been deleted or gone private
        if any(CO_AUTHOR.search(c["commit"]["message"] or "") for c in commits):
            total += 1
    return total


def top_repo(login: str, token: str) -> tuple[str, int]:
    """The user's own most-starred repo, as (name, stars)."""
    best = ("", 0)
    page = 1
    while True:
        repos = rest(
            f"/users/{login}/repos", token, per_page=100, page=page, type="owner"
        )
        if not repos:
            break
        for repo in repos:
            if repo["stargazers_count"] > best[1]:
                best = (repo["name"], repo["stargazers_count"])
        if len(repos) < 100:
            break
        page += 1
    return best


DISCUSSION_QUERY = """
query($owner:String!, $name:String!, $cursor:String) {
  repository(owner:$owner, name:$name) {
    hasDiscussionsEnabled
    discussions(first:100, answered:true, after:$cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { number title answer { author { login } } }
    }
  }
}
"""


def accepted_answers(repos: list[str], login: str, token: str) -> tuple[int, list[str]]:
    """Count discussions in `repos` whose accepted answer is authored by login."""
    hits: list[str] = []
    for full_name in repos:
        owner, _, name = full_name.partition("/")
        cursor = None
        while True:
            try:
                data = graphql(DISCUSSION_QUERY, token, owner=owner, name=name, cursor=cursor)
            except GitHubError:
                break
            repo = data.get("repository")
            if not repo or not repo["hasDiscussionsEnabled"]:
                break
            block = repo["discussions"]
            for node in block["nodes"]:
                answer = node.get("answer") or {}
                author = (answer.get("author") or {}).get("login")
                if author and author.lower() == login.lower():
                    hits.append(f"{full_name}#{node['number']} {node['title']}")
            if not block["pageInfo"]["hasNextPage"]:
                break
            cursor = block["pageInfo"]["endCursor"]
    return len(hits), hits


def watchlist(paths: list[str]) -> list[str]:
    """Extra repos to scan for accepted answers, one owner/name per line."""
    repos: list[str] = []
    for path in paths:
        try:
            with open(os.path.expanduser(path), encoding="utf-8") as handle:
                for line in handle:
                    line = line.split("#", 1)[0].strip()
                    if "/" in line:
                        repos.append(line)
        except OSError:
            continue
    return repos


def earned_from_profile(login: str) -> set[str]:
    """Achievements already showing on the public profile.

    Read from the profile page because the API does not expose achievements.
    Best effort: a failure here just means we cannot show the earned marks.
    """
    url = f"https://github.com/{login}?tab=achievements"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            html = resp.read().decode("utf-8", "replace")
    except (urllib.error.URLError, urllib.error.HTTPError):
        return set()
    return {name for name in re.findall(r'alt="Achievement: ([^"]+)"', html)}


# --- rendering --------------------------------------------------------------


class Style:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def __call__(self, text: str, code: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.enabled else text

    def dim(self, text: str) -> str:
        return self(text, "2")

    def bold(self, text: str) -> str:
        return self(text, "1")

    def green(self, text: str) -> str:
        return self(text, "32")

    def yellow(self, text: str) -> str:
        return self(text, "33")


def next_tier(name: str, count: int) -> tuple[int, str] | None:
    """The next threshold the user has not reached yet."""
    for threshold, label in zip(TIERS[name], TIER_NAMES):
        if count < threshold:
            return threshold, label
    return None


def bar(count: int, target: int, width: int = 20) -> str:
    filled = width if count >= target else int(width * count / target)
    return "█" * filled + "░" * (width - filled)


def pluralize(unit: str, count: int) -> str:
    if count != 1:
        return unit
    for plural, singular in (("PRs", "PR"), ("answers", "answer"), ("stars", "star")):
        if unit.startswith(plural) or f" {plural}" in unit or unit == plural:
            return unit.replace(plural, singular, 1)
    return unit


def render(report: dict, style: Style) -> str:
    login = report["login"]
    lines = [style.bold(f"GitHub badge progress — {login}"), ""]

    for name in ("Pull Shark", "Pair Extraordinaire", "Galaxy Brain", "Starstruck"):
        entry = report["achievements"][name]
        count = entry["count"]
        upcoming = next_tier(name, count)
        if upcoming is None:
            lines.append(
                f"  {name:<22}{count:>5}      "
                f"{style.green('█' * 20)}  {style.green('all tiers done')}"
            )
            continue
        target, label = upcoming
        suffix = "" if label == "default" else f" ({label})"
        needed = target - count
        goal = f"x{target}{suffix}" if label != "default" else "earn it"
        lines.append(
            f"  {name:<22}{count:>5} /{target:>5}  {bar(count, target)}  "
            f"{goal} — {style.yellow(str(needed))} more "
            f"{pluralize(entry['unit'], needed)}"
        )

    lines.append("")
    for name in ("Quickdraw", "YOLO", "Public Sponsor"):
        if name in report["earned"]:
            lines.append(f"  {name:<22}{style.green('earned ✓')}")
        else:
            lines.append(
                f"  {name:<22}{style.dim('not earned')}  {style.dim(ONE_OFF[name])}"
            )

    if report["answers"]:
        lines += ["", style.dim("Accepted answers found:")]
        lines += [style.dim(f"  {hit}") for hit in report["answers"]]

    if report["notes"]:
        lines += [""] + [style.dim(f"note: {note}") for note in report["notes"]]
    return "\n".join(lines)


ONE_OFF = {
    "Quickdraw": "close an issue or PR within 5 minutes of opening it",
    "YOLO": "merge a pull request without a review",
    "Public Sponsor": "sponsor any developer via GitHub Sponsors",
}


# --- entry point ------------------------------------------------------------


def build_report(login: str, token: str, *, scan_repos: list[str], fast: bool) -> dict:
    notes: list[str] = []

    prs = merged_prs(login, token)
    if fast:
        coauthored = 0
        notes.append("--fast skipped the co-author scan, so Pair Extraordinaire reads 0")
    else:
        coauthored = coauthored_count(prs, login, token)

    repo_name, stars = top_repo(login, token)

    owned = [f"{login}/{repo_name}"] if repo_name else []
    candidates = list(dict.fromkeys(owned + [repo for repo, _ in prs] + scan_repos))
    answers_count, answers = accepted_answers(candidates, login, token)
    notes.append(
        f"Galaxy Brain scanned {len(candidates)} repos you have touched. "
        "Add more with --repo or a watchlist file."
    )

    return {
        "login": login,
        "achievements": {
            "Pull Shark": {"count": len(prs), "unit": "merged PRs"},
            "Pair Extraordinaire": {"count": coauthored, "unit": "co-authored PRs"},
            "Galaxy Brain": {"count": answers_count, "unit": "accepted answers"},
            "Starstruck": {
                "count": stars,
                "unit": f"stars on {repo_name}" if repo_name else "stars",
            },
        },
        "earned": sorted(earned_from_profile(login)),
        "answers": answers,
        "notes": notes,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ghbadge",
        description="Show progress toward each GitHub profile achievement.",
    )
    parser.add_argument("login", nargs="?", help="user to inspect (default: you)")
    parser.add_argument(
        "--repo",
        action="append",
        default=[],
        metavar="OWNER/NAME",
        help="also scan this repo for your accepted discussion answers",
    )
    parser.add_argument(
        "--watchlist",
        action="append",
        default=[],
        metavar="PATH",
        help="file of owner/name lines to scan for accepted answers",
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help="skip the per-PR commit scan (much faster, no Pair Extraordinaire count)",
    )
    parser.add_argument("--json", action="store_true", help="print raw JSON")
    parser.add_argument("--version", action="version", version=f"ghbadge {__version__}")
    args = parser.parse_args(argv)

    try:
        token = find_token()
        if args.login:
            try:
                login = rest(f"/users/{args.login}", token)["login"]
            except GitHubError:
                print(f"ghbadge: no such GitHub user: {args.login}", file=sys.stderr)
                return 1
        else:
            login = rest("/user", token)["login"]
        report = build_report(
            login,
            token,
            scan_repos=args.repo + watchlist(args.watchlist),
            fast=args.fast,
        )
    except GitHubError as exc:
        print(f"ghbadge: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
        print(render(report, Style(color)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
