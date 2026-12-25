"""A repo set to `workflows = ["speckit"]` skips the orchestrator: every ticket runs its `/speckit` command."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import GIT_ID, FakeEngine, git, make_issue

from dev_bot.config import ConfigError, load_config
from dev_bot.engine.base import Limits, with_limits
from dev_bot.engine.claude import ClaudeEngine

NEW = "specs/002-fix-greeting"
OLD = "specs/001-greeting"
ARTIFACTS = ("spec.md", "research.md", "data-model.md", "contracts/c.ts", "checklists/requirements.md", "plan.md", "quickstart.md")
CODE = {"src/app.txt": "hello electa\n"}


def full_spec(folder: str = NEW, tasks: str = "- [x] T001 [ELE-1] greet\n") -> dict[str, str]:
    return {**{f"{folder}/{a}": "x\n" for a in ARTIFACTS}, f"{folder}/tasks.md": tasks, **CODE}


@pytest.fixture
def speckit(origin: Path, repo_cfg, tmp_path: Path):
    """The repo runs only /speckit, and main carries the command."""
    repo_cfg.workflows = ["speckit"]
    repo_cfg.allowed_paths.append("tests/")
    seed = tmp_path / "seed"
    (seed / ".agents" / "workflows").mkdir(parents=True)
    (seed / ".agents" / "workflows" / "speckit.md").write_text("# Workflow: speckit\n")
    git("add", "-A", cwd=seed)
    git(*GIT_ID, "commit", "-m", "add speckit", cwd=seed)
    git("push", "origin", "main", cwd=seed)


def run(build, files: dict[str, str], reply: str, **issue):
    engine = FakeEngine(stages={"SPECKIT COMMAND": files}, stage_replies={"SPECKIT COMMAND": reply})
    pipeline, jira, gh, _ = build(engine)
    return pipeline.process(make_issue(**issue)), engine, gh


@pytest.mark.parametrize("issue", [{}, {"issue_type": "Bug"}, {"labels": ["bot-amend"]}])
def test_every_ticket_runs_the_speckit_command_without_routing(speckit, build, issue):
    outcome, engine, gh = run(build, full_spec(), "TRACK: 1", **issue)

    assert (outcome.status, outcome.workflow) == ("pr_opened", "speckit"), outcome.detail
    assert not any(p.startswith(("ROUTING", "BUGFIX")) for p in engine.prompts)
    prompt = next(p for p in engine.prompts if p.startswith("SPECKIT COMMAND"))
    assert "`.agents/workflows/speckit.md`" in prompt
    assert NEW not in prompt and "do not choose the name yourself" in prompt  # /speckit names the folder


def test_a_speckit_skill_is_the_command_when_there_is_no_workflow_file(origin: Path, repo_cfg, build, tmp_path: Path):
    repo_cfg.workflows = ["speckit"]
    repo_cfg.allowed_paths.append("tests/")
    seed = tmp_path / "seed"
    (seed / ".agents" / "skills" / "speckit").mkdir(parents=True)
    (seed / ".agents" / "skills" / "speckit" / "SKILL.md").write_text("---\nname: speckit\n---\n")
    git("add", "-A", cwd=seed)
    git(*GIT_ID, "commit", "-m", "add speckit skill", cwd=seed)
    git("push", "origin", "main", cwd=seed)

    outcome, engine, _ = run(build, full_spec(), "TRACK: 1")

    assert outcome.status == "pr_opened", outcome.detail
    prompt = next(p for p in engine.prompts if p.startswith("SPECKIT COMMAND"))
    assert "`.agents/skills/speckit/SKILL.md`" in prompt


def test_a_repo_without_the_command_hands_the_ticket_back(repo_cfg, build):
    repo_cfg.workflows = ["speckit"]
    outcome, engine, gh = run(build, CODE, "TRACK: 2")
    assert outcome.status == "needs_info" and "speckit.md" in outcome.detail
    assert not any(p.startswith("SPECKIT") for p in engine.prompts)


@pytest.mark.parametrize(
    "files,reply,problem",
    [
        (CODE, "done", "no `TRACK: 1`"),
        (CODE, "TRACK: 1", "wrote none"),
        ({f"{NEW}/spec.md": "x\n", **CODE}, "TRACK: 1", "is missing: research.md"),
        (full_spec(tasks="- [ ] T001 [ELE-1] greet\n"), "TRACK: 1", "left unfinished"),
        ({**full_spec(), **full_spec("specs/009-other")}, "TRACK: 1", "exactly one spec folder"),
        (full_spec(OLD, "- [ ] T001 old\n"), "TRACK: 1", "no task tagged [ELE-1]"),
        (CODE, "TRACK: 3\nCLASS: A", "regression test"),
    ],
)
def test_an_incomplete_run_opens_no_pr(speckit, build, files, reply, problem):
    outcome, _, gh = run(build, files, reply)
    assert outcome.status == "failed" and problem in outcome.detail, outcome.detail
    assert not gh.opened


@pytest.mark.parametrize(
    "files,reply",
    [
        (CODE, "TRACK: 2"),
        ({**CODE, "tests/app.test.txt": "t\n"}, "TRACK: 3\nCLASS: A"),
        (full_spec(OLD, "- [ ] T001 old\n- [x] T002 [ELE-1] new\n"), "TRACK: 1"),
        (full_spec("specs/009-name-speckit-picked"), "TRACK: 1"),  # any name its specify step gives a new folder
    ],
)
def test_each_track_can_open_a_pr(speckit, build, files, reply):
    outcome, _, gh = run(build, files, reply)
    assert outcome.status == "pr_opened", outcome.detail


@pytest.mark.parametrize("reply", ["BLOCKED: which tally wins?", "TRACK: 3\nCLASS: D"])
def test_a_decision_for_a_person_hands_the_ticket_back(speckit, build, reply):
    outcome, _, gh = run(build, {}, reply)
    assert outcome.status == "needs_info" and not gh.opened


def test_the_claude_engine_takes_the_larger_limits_without_changing_the_shared_engine():
    engine = ClaudeEngine()
    bigger = with_limits(engine, Limits(300, 25.0))
    assert (bigger.max_turns, bigger.max_budget_usd) == (300, 25.0)
    assert (engine.max_turns, engine.max_budget_usd) == (40, 3.0)


def test_speckit_cannot_be_mixed_with_routed_workflows(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text(
        '[jira]\nbase_url = "https://x"\njql = "project = A"\n'
        '[[repos]]\nname = "a/b"\nworkflows = ["speckit", "bugfix"]\n'
    )
    with pytest.raises(ConfigError, match="only workflow"):
        load_config(path, env_file=tmp_path / "none.env")


def test_a_missing_artifact_is_asked_for_in_the_same_worktree_before_the_stage_fails(speckit, build):
    engine = FakeEngine(
        stages={"SPECKIT COMMAND": {f"{NEW}/spec.md": "x\n", f"{NEW}/tasks.md": "- [x] T001 [ELE-1] g\n", **CODE}},
        stage_replies={"SPECKIT COMMAND": "TRACK: 1"},
        followup_edits={f"{NEW}/{a}": "x\n" for a in ARTIFACTS if a != "spec.md"},
    )
    pipeline, _, gh, _ = build(engine)
    outcome = pipeline.process(make_issue())

    assert outcome.status == "pr_opened", outcome.detail
    followups = [p for p in engine.prompts if p.startswith("STAGE FOLLOW-UP")]
    assert len(followups) == 1 and "is missing: research.md" in followups[0]


def test_a_stage_that_is_still_incomplete_after_the_follow_up_opens_no_pr(speckit, build):
    outcome, engine, gh = run(build, {f"{NEW}/spec.md": "x\n", **CODE}, "TRACK: 1")
    assert outcome.status == "failed" and "is missing: research.md" in outcome.detail
    assert sum(p.startswith("STAGE FOLLOW-UP") for p in engine.prompts) == 1 and not gh.opened
