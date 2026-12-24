from __future__ import annotations

import sqlite3

import pytest

from conftest import FakeEngine, make_issue
from dev_bot.engine.base import EngineResult, Limits, ModelChoice, for_task, with_limits
from dev_bot.engine.claude import ClaudeEngine
from dev_bot.engine.fallback import FallbackEngine
from dev_bot.main import main
from dev_bot.metering import metered, tracking, usage_of
from dev_bot.metrics import build_report, failure_category, human_commits
from dev_bot.state import State

BOT = "1+my-dev-bot@users.noreply.github.com"
CLAUDE_RAW = {
    "total_cost_usd": 0.5,
    "num_turns": 3,
    "usage": {"input_tokens": 1, "output_tokens": 1},
    "modelUsage": {
        "claude-small": {"inputTokens": 5, "outputTokens": 1, "costUSD": 0.1},
        "claude-big": {"inputTokens": 10, "cacheReadInputTokens": 20, "cacheCreationInputTokens": 30, "outputTokens": 4, "costUSD": 0.4},
    },
}


class Scripted:
    def __init__(self, result: EngineResult):
        self.result = result

    def run(self, workdir, prompt, timeout_s):
        return self.result


def commit(sha: str, email: str, parents: int = 1) -> dict:
    return {"sha": sha, "parents": [{}] * parents, "commit": {"author": {"email": email}}}


class StubGitHub:
    def __init__(self, prs: dict[int, tuple[dict, list[dict]]]):
        self.prs = prs
        self.asked: list[int] = []

    def get_pr(self, repo, number):
        self.asked.append(number)
        return self.prs[number][0]

    def pr_commits(self, repo, number):
        return self.prs[number][1]


def url(number: int) -> str:
    return f"https://github.com/acme/app/pull/{number}"


@pytest.fixture
def state(tmp_path):
    s = State(tmp_path / "s.sqlite")
    yield s
    s.close()


def test_usage_reads_both_engines():
    claude = usage_of(CLAUDE_RAW)
    assert (claude.model, claude.cost_usd, claude.turns) == ("claude-big", 0.5, 3)
    assert (claude.input_tokens, claude.output_tokens) == (65, 5)
    agy = usage_of({"num_turns": 1, "usage": {"input_tokens": 7, "output_tokens": 2}})
    assert (agy.cost_usd, agy.input_tokens, agy.output_tokens) == (None, 7, 2)
    assert usage_of({}).input_tokens is None


def test_metered_call_is_saved_with_task_ticket_and_model(tmp_path, state):
    inner = ClaudeEngine(models={"plan": ModelChoice("opus", "high")})
    inner.run = lambda *a: EngineResult(ok=True, raw=CLAUDE_RAW)  # copies made by for_task keep it
    engine = with_limits(for_task(metered(inner, state), "plan"), Limits(5, 1.0))
    with tracking("ELE-1"):
        engine.run(tmp_path, "PLAN", 10)
    [call] = state.load_calls()
    assert (call["ticket"], call["task"], call["engine"], call["effort"]) == ("ELE-1", "plan", "claude", "high")
    assert (call["model"], call["cost_usd"], call["ok"]) == ("claude-big", 0.5, 1)


def test_fallback_records_each_engine_that_was_tried(tmp_path, state):
    out = Scripted(EngineResult(ok=False, error="Your AI credits balance is too low"))
    ok = Scripted(EngineResult(ok=True))
    engine = metered(FallbackEngine(out, ok), state)
    assert for_task(engine, "triage").run(tmp_path, "p", 1).ok
    assert [(c["engine"], c["ok"], c["cost_usd"]) for c in state.load_calls()] == [("scripted", 0, None)] * 1 + [("scripted", 1, None)]


def test_a_failure_to_record_keeps_the_result(tmp_path, state):
    engine = metered(Scripted(EngineResult(ok=True, response="work")), state)
    state.db.execute("DROP TABLE engine_calls")
    assert engine.run(tmp_path, "p", 1).response == "work"


def test_pipeline_records_the_calls_and_duration_of_a_ticket(build):
    pipeline, _, _, _ = build(FakeEngine())
    pipeline.engine = metered(pipeline.engine, pipeline.state)
    assert pipeline.process(make_issue()).status == "pr_opened"
    [run] = pipeline.state.load_runs()
    assert run["duration_s"] > 0
    calls = pipeline.state.load_calls()
    assert {c["ticket"] for c in calls} == {"ELE-1"}
    assert {"triage", "routing", "implement", "pr_text"} <= {c["task"] for c in calls}


def test_an_old_database_gains_the_new_column(tmp_path):
    path = tmp_path / "old.sqlite"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY, ticket TEXT, status TEXT, detail TEXT, pr_url TEXT, at TEXT)")
    db.execute("INSERT INTO runs (ticket, status, at) VALUES ('ELE-1', 'failed', '2026-01-01')")
    db.commit()
    db.close()
    old = State(path)
    assert old.load_runs()[0]["duration_s"] is None
    old.close()
    State(path).close()  # a second start must not add it again


@pytest.mark.parametrize(
    "detail, category",
    [
        ("The coding engine failed during the plan stage: You've hit your 5-hour limit", "Engine usage limit or billing"),
        ("Unexpected error: engine failed during readiness check: agy exited 3", "Engine crashed, timed out or unavailable"),
        ("Guardrails rejected the change:\n- Connection settings", "Guardrails rejected the change"),
        ("The speckit stage is incomplete: missing plan.md", "Spec stage incomplete"),
        ("`npm run test` failed (after 2 repair attempt(s)):\nboom", "Checks or commit hooks failed"),
        ("Unexpected error: git -c failed (1): lint", "Checks or commit hooks failed"),
        ("Unexpected error: git fetch failed (128): x", "Setup, git, network or files"),
        ("Setup `npm ci` failed:\nx", "Setup, git, network or files"),
        ("Unexpected error: unparseable readiness reply: 'x'", "Unusable engine reply"),
        ("something new", "Other"),
    ],
)
def test_failure_category(detail, category):
    assert failure_category(detail) == category


def test_only_commits_by_people_count_as_rework():
    commits = [
        commit("a", BOT),
        commit("b", "old-bot@users.noreply.github.com"),
        commit("c", "49699333+dependabot[bot]@users.noreply.github.com"),
        commit("d", "person@example.com", parents=2),  # "Update branch"
        commit("e", "person@example.com"),
        {"sha": "f", "parents": [{}], "commit": {"author": {"name": "dev-bot", "email": "person@example.com"}}},
    ]
    assert human_commits(commits, BOT) == ["e"]


def test_report(state):
    state.record("ELE-1", "failed", "`npm test` failed:\nx", duration_s=60)
    state.record("ELE-1", "pr_opened", pr_url=url(1), duration_s=120)
    state.record("ELE-2", "pr_opened", pr_url=url(2))  # from before metrics: left out of cost and time
    state.record("ELE-3", "needs_info", "Which page?", duration_s=5)
    state.record("ELE-4", "skipped", "Blocked by ELE-9")
    for ticket in ("ELE-1", "ELE-2"):
        state.record_call(ticket=ticket, task="implement", ok=1, duration_s=30, cost_usd=1.5, input_tokens=10, output_tokens=2)
    github = StubGitHub({
        1: ({"state": "closed", "merged_at": "x"}, [commit("a", BOT), commit("h", "person@example.com")]),
        2: ({"state": "closed", "merged_at": "x"}, [commit("b", BOT)]),
    })
    text = build_report(state, github, BOT)
    assert "Tickets that got a PR    2 of 3 (67%)" in text
    assert "Attempts per ticket      1.3" in text
    assert "Merge rate               2 of 2 (100%)" in text
    assert "Merged PRs people edited 1 of 2 (50%); 1 commit(s) added" in text
    assert "Time                     3m (over 1 ticket(s))" in text
    assert "Cost                     $1.50 (over 1 ticket(s))" in text
    assert "1  Checks or commit hooks failed" in text
    assert "$3.00" in text

    again = StubGitHub({})  # merged PRs are not asked for twice
    assert "2 of 2 (100%)" in build_report(state, again, BOT) and again.asked == []


def test_report_says_when_there_is_nothing_to_go_on(state):
    text = build_report(state, None, BOT)
    assert "no data yet" in text and "None recorded yet." in text


def test_metrics_command_needs_no_jira_or_github(tmp_path, capsys):
    config = tmp_path / "config.toml"
    config.write_text(
        f'work_dir = "{(tmp_path / "work").as_posix()}"\n'
        '[jira]\nbase_url = "https://x.atlassian.net"\njql = "project = ELE"\n'
        '[[repos]]\nname = "acme/app"\njira_projects = ["ELE"]\n',
        encoding="utf-8",
    )
    assert main(["--config", str(config), "metrics", "--no-github", "--since", "2026-01-01"]) == 0
    assert "dev-bot metrics (since 2026-01-01)" in capsys.readouterr().out
