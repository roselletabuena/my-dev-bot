"""`dev-bot metrics`: is the bot finishing tickets, is the work good, and what does it cost?

Delivery and failures come from the run history in the state database. Merge status and the commits
people added come from GitHub. Cost and time come from what `metering.py` saved, so they cover only work
done since it was added.
"""

from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .engine.fallback import is_out_of_credits
from .github import GitHubClient
from .state import State

log = logging.getLogger("dev_bot")

_PR_URL = re.compile(r"github\.com/([^/]+/[^/]+)/pull/(\d+)")
_BOT_EMAIL = re.compile(r"(-bot|\[bot\])@users\.noreply\.github\.com$")  # also earlier names of this bot

_LIMIT = re.compile(r"hit your [\w-]+ limit|payment is past due|credits? balance|budget|max.turns", re.IGNORECASE)
# First match wins, so the order matters: a guardrail or stage message can quote any of the later words.
_CATEGORIES = (
    ("Guardrails rejected the change", re.compile(r"^Guardrails rejected")),
    ("Spec stage incomplete", re.compile(r"stage is incomplete")),
    ("Unusable engine reply", re.compile(r"unparseable")),
    ("Setup, git, network or files", re.compile(r"^Setup `")),
    ("Checks or commit hooks failed", re.compile(r"^`|git (-c|commit) failed")),
    ("Engine crashed, timed out or unavailable", re.compile(r"coding engine failed|engine failed during")),
    ("Setup, git, network or files", re.compile(r"git \S+ failed|WinError|Connection|Client Error|Server Error")),
)


def failure_category(detail: str) -> str:
    """Which kind of problem a failed attempt's recorded reason describes."""
    for name, pattern in _CATEGORIES:
        if pattern.search(detail):
            if name.startswith("Engine") and (is_out_of_credits(detail) or _LIMIT.search(detail)):
                return "Engine usage limit or billing"
            return name
    return "Other"


def _by_bot(author: dict, bot_email: str) -> bool:
    email = author["email"]
    # The name too: some early bot commits were made with their owner's email.
    return email == bot_email or bool(_BOT_EMAIL.search(email)) or author.get("name", "").endswith("-bot")


def human_commits(commits: list[dict], bot_email: str) -> list[str]:
    """The shas of the commits a person wrote. Merge commits (e.g. "Update branch") are not rework."""
    return [
        c["sha"] for c in commits
        if len(c.get("parents") or []) < 2 and not _by_bot(c["commit"]["author"], bot_email)
    ]


@dataclass
class PullStatus:
    state: str  # merged | closed | open
    human_commits: list[str] = field(default_factory=list)


def pull_statuses(
    urls: list[str], state: State, github: GitHubClient | None, bot_email: str
) -> dict[str, PullStatus]:
    """Each PR's status. A merged PR never changes, so it is read from GitHub once and then from `state`."""
    saved = {url: PullStatus(*row) for url, row in state.load_pulls().items()}
    statuses: dict[str, PullStatus] = {}
    for url in urls:
        known = saved.get(url)
        match = _PR_URL.search(url)
        if (known and known.state == "merged") or github is None or match is None:
            if known:
                statuses[url] = known
            continue
        repo, number = match.group(1), int(match.group(2))
        try:
            pr = github.get_pr(repo, number)
            status = "merged" if pr.get("merged_at") else pr["state"]
            statuses[url] = PullStatus(status, human_commits(github.pr_commits(repo, number), bot_email))
        except Exception as exc:  # one PR that cannot be read must not lose the report
            log.warning("could not read %s: %s", url, exc)
            if known:
                statuses[url] = known
            continue
        state.save_pull(url, statuses[url].state, statuses[url].human_commits)
    return statuses


def _share(part: int, whole: int) -> str:
    return f"{part} of {whole} ({part / whole:.0%})" if whole else "no data yet"


def _duration(seconds: float) -> str:
    minutes = seconds / 60
    if minutes < 1:
        return f"{seconds:.0f}s"
    return f"{minutes:.0f}m" if minutes < 60 else f"{int(minutes // 60)}h {int(minutes % 60):02d}m"


def build_report(state: State, github: GitHubClient | None, bot_email: str, since: str = "") -> str:
    """The metrics as text. `since` (YYYY-MM-DD, UTC) keeps only tickets worked on from that day."""
    runs = state.load_runs()
    calls = state.load_calls()
    recent = [r for r in runs if r["at"] >= since]
    tickets = {r["ticket"] for r in recent if r["status"] != "skipped"}  # skipped = blocked, never attempted
    attempts = [r for r in recent if r["ticket"] in tickets and r["status"] != "skipped"]
    urls = list(dict.fromkeys(r["pr_url"] for r in recent if r["pr_url"]))
    statuses = pull_statuses(urls, state, github, bot_email)

    lines = [f"dev-bot metrics ({f'since {since}' if since else 'all time'})", "", "Delivery"]
    with_pr = {r["ticket"] for r in recent if r["pr_url"]}
    lines.append(f"  Tickets that got a PR    {_share(len(with_pr & tickets), len(tickets))}")
    lines.append(f"  Attempts per ticket      {len(attempts) / len(tickets):.1f}" if tickets else "  Attempts per ticket      no data yet")

    merged = [url for url, s in statuses.items() if s.state == "merged"]
    closed = sum(1 for s in statuses.values() if s.state == "closed")
    reworked = [url for url in merged if statuses[url].human_commits]
    extra = len({sha for url in merged for sha in statuses[url].human_commits})  # stacked PRs share commits
    lines += ["", "Quality"]
    lines.append(f"  Merge rate               {_share(len(merged), len(merged) + closed)} of finished PRs")
    lines.append(f"  Still open               {len(statuses) - len(merged) - closed}")
    lines.append(f"  Merged PRs people edited {_share(len(reworked), len(merged))}; {extra} commit(s) added")
    if len(statuses) < len(urls):
        lines.append(f"  ({len(urls) - len(statuses)} PR(s) could not be read from GitHub and are left out)")

    lines += ["", "Cost and time per merged PR"] + _per_merged_pr(recent, runs, calls, set(merged))

    failed = [r for r in attempts if r["status"] == "failed"]
    lines += ["", f"Why attempts failed ({len(failed)} of {len(attempts)})"]
    for name, count in Counter(failure_category(r["detail"] or "") for r in failed).most_common():
        lines.append(f"  {count:>4}  {name}")
    asked = sum(1 for r in attempts if r["status"] == "needs_info")
    lines.append(f"  A further {asked} attempt(s) stopped to ask for more information.")

    lines += ["", "Engine calls by task"] + _by_task([c for c in calls if c["at"] >= since])
    return "\n".join(lines)


def _per_merged_pr(recent: list[dict], runs: list[dict], calls: list[dict], merged: set[str]) -> list[str]:
    """Averages over merged tickets whose every attempt was measured; a part-measured one would look cheap."""
    merged_tickets = {r["ticket"] for r in recent if r["pr_url"] in merged}
    by_ticket: dict[str, list[dict]] = defaultdict(list)
    for call in calls:
        by_ticket[call["ticket"]].append(call)
    attempts: dict[str, list[dict]] = defaultdict(list)
    for run in runs:
        attempts[run["ticket"]].append(run)

    measured = [
        t for t in merged_tickets
        if by_ticket[t] and all(r["duration_s"] is not None for r in attempts[t])
    ]
    if not measured:
        return ["  No data yet: none of these merged tickets was worked on with metrics being recorded."]
    seconds = sum(r["duration_s"] for t in measured for r in attempts[t]) / len(measured)
    priced = [t for t in measured if all(c["cost_usd"] is not None for c in by_ticket[t])]
    cost = (
        f"${sum(c['cost_usd'] for t in priced for c in by_ticket[t]) / len(priced):.2f} (over {len(priced)} ticket(s))"
        if priced else "unknown: every ticket had a call that reported no cost"
    )
    return [f"  Time                     {_duration(seconds)} (over {len(measured)} ticket(s))", f"  Cost                     {cost}"]


def _by_task(calls: list[dict]) -> list[str]:
    if not calls:
        return ["  None recorded yet."]
    groups: dict[str, list[dict]] = defaultdict(list)
    for call in calls:
        groups[call["task"] or "(other)"].append(call)

    def total(rows: list[dict], key: str) -> float:
        return sum(r[key] or 0 for r in rows)

    lines = [f"  {'task':<18}{'calls':>6}{'failed':>8}{'time':>10}{'cost':>10}{'tokens in/out':>18}"]
    ordered = sorted(groups.items(), key=lambda g: (-total(g[1], "cost_usd"), -total(g[1], "duration_s")))
    for task, rows in [*ordered, ("total", calls)]:
        priced = [r for r in rows if r["cost_usd"] is not None]
        cost = f"${total(priced, 'cost_usd'):.2f}" if priced else "-"
        tokens = f"{total(rows, 'input_tokens') / 1e6:.2f}M/{total(rows, 'output_tokens') / 1e6:.2f}M"
        lines.append(
            f"  {task:<18}{len(rows):>6}{sum(1 for r in rows if not r['ok']):>8}"
            f"{_duration(total(rows, 'duration_s')):>10}{cost:>10}{tokens:>18}"
        )
    unpriced = sum(1 for c in calls if c["cost_usd"] is None)
    if unpriced:
        lines.append(f"  {unpriced} call(s) reported no cost, so the dollar figures are a lower bound.")
    lines.append("  Costs are list prices as the engine reports them; on a subscription they are not your bill.")
    return lines
