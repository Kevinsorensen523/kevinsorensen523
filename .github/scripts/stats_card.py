#!/usr/bin/env python3
"""Generate GitHub stats + top-languages SVG cards that include private work.

Runs in GitHub Actions with a personal token (STATS_PAT). Only aggregated
numbers and language percentages are rendered: no private repository names.

Usage:
  STATS_PAT=... python .github/scripts/stats_card.py --out assets --update-readme
  python .github/scripts/stats_card.py --fixture sample.json --out /tmp/cards   # offline render
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone
from html import escape
from pathlib import Path

API = "https://api.github.com/graphql"

# ----------------------------------------------------------------- config (env)

TITLE = os.environ.get("CARD_TITLE", "Kevin's GitHub Stats")
LANG_TITLE = os.environ.get("LANG_TITLE", "Top Languages")
LANGS_COUNT = int(os.environ.get("LANGS_COUNT", "10"))
SIZE_WEIGHT = float(os.environ.get("SIZE_WEIGHT", "1"))
COUNT_WEIGHT = float(os.environ.get("COUNT_WEIGHT", "0"))
HIDE_LANGS = {s.strip().lower() for s in os.environ.get("HIDE_LANGS", "").split(",") if s.strip()}
EXCLUDE_REPOS = {s.strip().lower() for s in os.environ.get("EXCLUDE_REPOS", "").split(",") if s.strip()}
# OWNER only by default (like github-readme-stats); add e.g. "ORGANIZATION_MEMBER,COLLABORATOR"
AFFILIATIONS = ["OWNER"] + [s.strip() for s in os.environ.get("EXTRA_AFFILIATIONS", "").split(",") if s.strip()]

STATS_THEME = {"bg": "#1a1b27", "title": "#22a4b3", "text": "#38bdae", "icon": "#bf91f3", "ring": "#22a4b3"}
LANG_THEME = {"bg": "#000000", "title": "#22a4b3", "text": "#ffffff"}

# ----------------------------------------------------------------- GitHub API


def graphql(token: str, query: str, variables: dict | None = None) -> dict:
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(API, data=body, headers={
        "Authorization": f"bearer {token}",
        "Content-Type": "application/json",
        "User-Agent": "profile-stats-card",
    })
    with urllib.request.urlopen(req, timeout=60) as resp:
        payload = json.load(resp)
    if payload.get("errors"):
        raise RuntimeError(json.dumps(payload["errors"])[:500])
    return payload["data"]


Q_USER = """
query {
  viewer {
    login name createdAt
    followers { totalCount }
    pullRequests { totalCount }
    mergedPRs: pullRequests(states: MERGED) { totalCount }
    issues { totalCount }
    contributionsCollection {
      totalCommitContributions restrictedContributionsCount
      totalPullRequestReviewContributions totalRepositoriesWithContributedCommits
    }
    repositoriesContributedTo(first: 1, contributionTypes: [COMMIT, PULL_REQUEST, ISSUE, PULL_REQUEST_REVIEW]) { totalCount }
  }
}"""

Q_YEAR = """
query($from: DateTime!, $to: DateTime!) {
  viewer { contributionsCollection(from: $from, to: $to) { totalCommitContributions restrictedContributionsCount } }
}"""

Q_REPOS = """
query($after: String, $aff: [RepositoryAffiliation]) {
  viewer {
    repositories(first: 100, after: $after, ownerAffiliations: $aff, isFork: false) {
      pageInfo { hasNextPage endCursor }
      nodes {
        name stargazerCount
        languages(first: 20, orderBy: {field: SIZE, direction: DESC}) { edges { size node { name color } } }
      }
    }
  }
}"""


def fetch(token: str) -> dict:
    user = graphql(token, Q_USER)["viewer"]
    cc = user["contributionsCollection"]

    all_commits = 0
    start = datetime.fromisoformat(user["createdAt"].replace("Z", "+00:00")).year
    now = datetime.now(timezone.utc)
    for year in range(start, now.year + 1):
        yc = graphql(token, Q_YEAR, {"from": f"{year}-01-01T00:00:00Z", "to": f"{year}-12-31T23:59:59Z"})
        c = yc["viewer"]["contributionsCollection"]
        all_commits += c["totalCommitContributions"] + c["restrictedContributionsCount"]

    stars, langs, after = 0, {}, None
    while True:
        page = graphql(token, Q_REPOS, {"after": after, "aff": AFFILIATIONS})["viewer"]["repositories"]
        for repo in page["nodes"]:
            if repo["name"].lower() in EXCLUDE_REPOS:
                continue
            stars += repo["stargazerCount"]
            for edge in repo["languages"]["edges"]:
                name = edge["node"]["name"]
                entry = langs.setdefault(name, {"color": edge["node"]["color"] or "#858585", "size": 0, "count": 0})
                entry["size"] += edge["size"]
                entry["count"] += 1
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]

    return {
        "name": user["name"] or user["login"],
        "commits_year": cc["totalCommitContributions"] + cc["restrictedContributionsCount"],
        "commits_all": all_commits,
        "prs": user["pullRequests"]["totalCount"],
        "merged_prs": user["mergedPRs"]["totalCount"],
        "issues": user["issues"]["totalCount"],
        "reviews": cc["totalPullRequestReviewContributions"],
        "contributed_to": user["repositoriesContributedTo"]["totalCount"],
        "stars": stars,
        "followers": user["followers"]["totalCount"],
        "languages": langs,
    }

# ----------------------------------------------------------------- rank (same formula as github-readme-stats)


def _exp_cdf(x: float) -> float:
    return 1 - 2 ** -x


def _log_normal_cdf(x: float) -> float:
    return x / (1 + x)


def calculate_rank(d: dict) -> tuple[str, float]:
    weights = {"commits": 2, "prs": 3, "issues": 1, "reviews": 1, "stars": 4, "followers": 1}
    score = (
        weights["commits"] * _exp_cdf(d["commits_all"] / 1000)
        + weights["prs"] * _exp_cdf(d["prs"] / 50)
        + weights["issues"] * _exp_cdf(d["issues"] / 25)
        + weights["reviews"] * _exp_cdf(d["reviews"] / 2)
        + weights["stars"] * _log_normal_cdf(d["stars"] / 50)
        + weights["followers"] * _log_normal_cdf(d["followers"] / 10)
    ) / sum(weights.values())
    rank = 1 - score
    thresholds = [1, 12.5, 25, 37.5, 50, 62.5, 75, 87.5, 100]
    levels = ["S", "A+", "A", "A-", "B+", "B", "B-", "C+", "C"]
    level = levels[next(i for i, t in enumerate(thresholds) if rank * 100 <= t)]
    return level, rank * 100

# ----------------------------------------------------------------- rendering

ICONS = {
    "star": "M8 .25a.75.75 0 01.673.418l1.882 3.815 4.21.612a.75.75 0 01.416 1.279l-3.046 2.97.719 4.192a.75.75 0 01-1.088.791L8 12.347l-3.766 1.98a.75.75 0 01-1.088-.79l.72-4.194L.818 6.374a.75.75 0 01.416-1.28l4.21-.611L7.327.668A.75.75 0 018 .25z",
    "commit": "M1.643 3.143L.427 1.927A.25.25 0 000 2.104V5.75c0 .138.112.25.25.25h3.646a.25.25 0 00.177-.427L2.715 4.215a6.5 6.5 0 11-1.18 4.458.75.75 0 10-1.493.154 8.001 8.001 0 101.6-5.684zM7.75 4a.75.75 0 01.75.75v2.992l2.028.812a.75.75 0 01-.557 1.392l-2.5-1A.75.75 0 017 8.25v-3.5A.75.75 0 017.75 4z",
    "pr": "M7.177 3.073L9.573.677A.25.25 0 0110 .854v4.792a.25.25 0 01-.427.177L7.177 3.427a.25.25 0 010-.354zM3.75 2.5a.75.75 0 100 1.5.75.75 0 000-1.5zm-2.25.75a2.25 2.25 0 113 2.122v5.256a2.251 2.251 0 11-1.5 0V5.372A2.25 2.25 0 011.5 3.25zM11 2.5h-1V4h1a1 1 0 011 1v5.628a2.251 2.251 0 101.5 0V5A2.5 2.5 0 0011 2.5zm1 10.25a.75.75 0 111.5 0 .75.75 0 01-1.5 0zM3.75 12a.75.75 0 100 1.5.75.75 0 000-1.5z",
    "merged": "M5.45 5.154A4.25 4.25 0 009.25 7.5h1.378a2.251 2.251 0 110 1.5H9.25A5.734 5.734 0 015 7.123v3.505a2.25 2.25 0 11-1.5 0V5.372a2.25 2.25 0 111.95-.218zM4.25 13.5a.75.75 0 100-1.5.75.75 0 000 1.5zm8.5-4.5a.75.75 0 100-1.5.75.75 0 000 1.5zM5 3.25a.75.75 0 100 .005V3.25z",
    "issue": "M8 9.5a1.5 1.5 0 100-3 1.5 1.5 0 000 3zM8 0a8 8 0 100 16A8 8 0 008 0zM1.5 8a6.5 6.5 0 1113 0 6.5 6.5 0 01-13 0z",
    "review": "M1.5 2.75a.25.25 0 01.25-.25h12.5a.25.25 0 01.25.25v8.5a.25.25 0 01-.25.25h-6.5a.75.75 0 00-.53.22L4.5 14.44v-2.19a.75.75 0 00-.75-.75h-2a.25.25 0 01-.25-.25v-8.5zM1.75 1A1.75 1.75 0 000 2.75v8.5C0 12.216.784 13 1.75 13H3v1.543a1.457 1.457 0 002.487 1.03L8.061 13h6.189A1.75 1.75 0 0016 11.25v-8.5A1.75 1.75 0 0014.25 1H1.75zm5.03 3.47a.75.75 0 010 1.06L5.31 7l1.47 1.47a.75.75 0 01-1.06 1.06l-2-2a.75.75 0 010-1.06l2-2a.75.75 0 011.06 0zm2.44 0a.75.75 0 000 1.06L10.69 7 9.22 8.47a.75.75 0 001.06 1.06l2-2a.75.75 0 000-1.06l-2-2a.75.75 0 00-1.06 0z",
    "repo": "M2 2.5A2.5 2.5 0 014.5 0h8.75a.75.75 0 01.75.75v12.5a.75.75 0 01-.75.75h-2.5a.75.75 0 110-1.5h1.75v-2h-8a1 1 0 00-.714 1.7.75.75 0 01-1.072 1.05A2.495 2.495 0 012 11.5v-9zm10.5-1V9h-8c-.356 0-.694.074-1 .208V2.5a1 1 0 011-1h8zM5 12.25v3.25a.25.25 0 00.4.2l1.45-1.087a.25.25 0 01.3 0L8.6 15.7a.25.25 0 00.4-.2v-3.25a.25.25 0 00-.25-.25h-3.5a.25.25 0 00-.25.25z",
}

FONT = "'Segoe UI', Ubuntu, 'Helvetica Neue', Sans-Serif"


def k_format(n: int) -> str:
    if abs(n) < 1000:
        return str(n)
    value = n / 1000
    return (f"{value:.1f}".rstrip("0").rstrip(".")) + "k"


def render_stats(d: dict) -> str:
    level, percentile = calculate_rank(d)
    t = STATS_THEME
    rows = [tuple(r) for r in d["rows"]] if d.get("rows") else [
        ("star", "Total Stars Earned", d["stars"]),
        ("commit", "Total Commits", d["commits_all"]),
        ("commit", "Commits (last year)", d["commits_year"]),
        ("pr", "Total PRs", d["prs"]),
        ("merged", "Merged PRs", d["merged_prs"]),
        ("review", "Code Reviews (last year)", d["reviews"]),
        ("issue", "Total Issues", d["issues"]),
        ("repo", "Contributed to (last year)", d["contributed_to"]),
    ]
    row_h, top = 25, 55
    height = max(top + len(rows) * row_h + 10, 195)
    width = 495

    items = []
    for i, (icon, label, value) in enumerate(rows):
        y = top + i * row_h
        items.append(
            f'<g transform="translate(25,{y})" class="row" style="animation-delay:{150 + i * 120}ms">'
            f'<svg x="0" y="-13" width="16" height="16" viewBox="0 0 16 16"><path fill="{t["icon"]}" fill-rule="evenodd" d="{ICONS[icon]}"/></svg>'
            f'<text x="25" y="0" class="label">{escape(label)}:</text>'
            f'<text x="235" y="0" class="value">{k_format(value)}</text></g>'
        )

    radius = 40
    circumference = 2 * math.pi * radius
    progress = max(0.0, min(100.0, 100 - percentile))
    offset = circumference * (1 - progress / 100)
    cx, cy = width - 90, top + (len(rows) * row_h) / 2 - 12

    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-labelledby="t">
<title id="t">{escape(TITLE)}, Rank: {level}</title>
<style>
.title {{ font: 600 18px {FONT}; fill: {t["title"]}; }}
.label {{ font: 600 14px {FONT}; fill: {t["text"]}; }}
.value {{ font: 700 14px {FONT}; fill: {t["text"]}; }}
.rank {{ font: 800 24px {FONT}; fill: {t["text"]}; }}
.row {{ animation: fade .3s ease-in-out backwards; }}
.ring {{ stroke: {t["ring"]}; stroke-dasharray: {circumference:.2f}; stroke-dashoffset: {offset:.2f}; animation: ring 1s ease-in-out; }}
@keyframes fade {{ from {{ opacity: 0; }} }}
@keyframes ring {{ from {{ stroke-dashoffset: {circumference:.2f}; }} }}
@media (prefers-reduced-motion: reduce) {{ .row, .ring {{ animation: none; }} }}
</style>
<rect x="0.5" y="0.5" rx="4.5" width="{width - 1}" height="{height - 1}" fill="{t["bg"]}"/>
<text x="25" y="35" class="title">{escape(TITLE)}</text>
{''.join(items)}
<g transform="translate({cx},{cy})">
  <circle r="{radius}" fill="none" stroke="{t["ring"]}" stroke-opacity="0.2" stroke-width="6"/>
  <circle r="{radius}" fill="none" stroke-width="6" stroke-linecap="round" class="ring" transform="rotate(-90)"/>
  <text class="rank" text-anchor="middle" dominant-baseline="central">{level}</text>
</g>
</svg>
"""


def top_languages(d: dict) -> list[tuple[str, str, float]]:
    if d.get("languages_pct"):  # precomputed snapshot
        return [tuple(x) for x in d["languages_pct"]][:LANGS_COUNT]
    scored = []
    for name, info in d["languages"].items():
        if name.lower() in HIDE_LANGS:
            continue
        score = (info["size"] ** SIZE_WEIGHT) * (info["count"] ** COUNT_WEIGHT)
        scored.append((name, info["color"], score))
    scored.sort(key=lambda x: x[2], reverse=True)
    scored = scored[:LANGS_COUNT]
    total = sum(s for _, _, s in scored) or 1
    return [(name, color, score / total * 100) for name, color, score in scored]


def render_langs(d: dict) -> str:
    t = LANG_THEME
    langs = top_languages(d)
    width = 350
    bar_w = width - 50
    rows = math.ceil(len(langs) / 2)
    height = 90 + rows * 25

    bar, x = [], 0.0
    for name, color, pct in langs:
        w = bar_w * pct / 100
        bar.append(f'<rect x="{x:.2f}" y="0" width="{w:.2f}" height="8" fill="{color}"/>')
        x += w

    items = []
    for i, (name, color, pct) in enumerate(langs):
        col, row = i % 2, i // 2
        items.append(
            f'<g transform="translate({col * 160},{row * 25})" class="row" style="animation-delay:{450 + i * 100}ms">'
            f'<circle cx="5" cy="6" r="5" fill="{color}"/>'
            f'<text x="15" y="10" class="lang">{escape(name)} {pct:.1f}%</text></g>'
        )

    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-labelledby="t">
<title id="t">{escape(LANG_TITLE)}</title>
<style>
.title {{ font: 600 18px {FONT}; fill: {t["title"]}; }}
.lang {{ font: 400 11px {FONT}; fill: {t["text"]}; }}
.row {{ animation: fade .3s ease-in-out backwards; }}
@keyframes fade {{ from {{ opacity: 0; }} }}
@media (prefers-reduced-motion: reduce) {{ .row {{ animation: none; }} }}
</style>
<rect x="0.5" y="0.5" rx="4.5" width="{width - 1}" height="{height - 1}" fill="{t["bg"]}"/>
<text x="25" y="35" class="title">{escape(LANG_TITLE)}</text>
<svg x="25" y="55" width="{bar_w}" height="8"><mask id="m"><rect width="{bar_w}" height="8" rx="5" fill="#fff"/></mask><g mask="url(#m)">{''.join(bar)}</g></svg>
<g transform="translate(25,80)">{''.join(items)}</g>
</svg>
"""

# ----------------------------------------------------------------- README


def update_readme(readme: Path, out_dir: str) -> bool:
    text = readme.read_text(encoding="utf-8")
    new = re.sub(r'src="https://github-readme-stats[^"]*/api/top-langs/[^"]*"', f'src="./{out_dir}/top-langs.svg"', text)
    new = re.sub(r'src="https://github-readme-stats[^"]*/api\?[^"]*"', f'src="./{out_dir}/stats.svg"', new)
    if new != text:
        readme.write_text(new, encoding="utf-8")
        return True
    return False


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--out", default="assets")
    p.add_argument("--fixture", help="render from a JSON file instead of the API")
    p.add_argument("--update-readme", action="store_true", help="point README cards to the generated SVGs")
    args = p.parse_args()

    if args.fixture:
        data = json.loads(Path(args.fixture).read_text())
    else:
        token = os.environ.get("STATS_PAT")
        if not token:
            print("::warning::STATS_PAT secret is not set; skipping card generation.")
            return
        data = fetch(token)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "stats.svg").write_text(render_stats(data), encoding="utf-8")
    (out / "top-langs.svg").write_text(render_langs(data), encoding="utf-8")
    level, pct = calculate_rank(data)
    summary = {k: v for k, v in data.items() if k != "languages"}
    print(f"rank={level} (top {pct:.1f}%) {summary}")
    print("languages:", ", ".join(f"{n} {p:.1f}%" for n, _, p in top_languages(data)))

    if args.update_readme and update_readme(Path("README.md"), args.out):
        print("README updated to use generated cards")


if __name__ == "__main__":
    sys.exit(main())
