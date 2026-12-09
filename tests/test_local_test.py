"""The step after an Epic: its open PRs end up on one test branch in your clone, without losing your work."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import FakeGitHub, FakeJira, git, make_issue
from test_epic import blocked_by, story

from dev_bot.github import PullRequest
from dev_bot.local_test import LocalTestError, local_test
from dev_bot.notify import Notifier
from dev_bot.pipeline import Pipeline
from dev_bot.repo import RepoManager
from dev_bot.state import State

NAME = "test/ele-100-stack"
ID = ("-c", "user.name=t", "-c", "user.email=t@example.com")


class Jira(FakeJira):
    def __init__(self, stories):
        super().__init__()
        self.stories = stories

    def get_issue(self, key):
        return make_issue("ELE-100", "[Epic] Blog", "ELE", "The whole thing", issue_type="Epic")

    def children(self, key):
        return self.stories


@pytest.fixture
def stack(tmp_path: Path, origin: Path, cfg, repo_cfg):
    """Two stacked PR branches on origin, and your own clone of it."""
    stories = [
        story("ELE-1", "backend", "src/api/a.ts"),
        story("ELE-2", "backend", "src/api/b.ts", blockers=blocked_by("ELE-1")),
    ]
    github = FakeGitHub()
    seed = tmp_path / "seed"
    for n, s in enumerate(stories, 1):
        branch = Pipeline.branch_for(s)
        git("checkout", "-b", branch, cwd=seed)  # on top of the one before it
        (seed / "src" / f"{s.key}.txt").write_text(f"{s.key}\n")
        git("add", "-A", cwd=seed)
        git(*ID, "commit", "-m", s.key, cwd=seed)
        git("push", "origin", branch, cwd=seed)
        github.existing[branch] = PullRequest(n, f"https://github.com/acme/app/pull/{n}")

    clone = tmp_path / "clone"
    git("clone", str(origin), str(clone), cwd=tmp_path)
    git("config", "user.name", "t", cwd=clone)
    git("config", "user.email", "t@example.com", cwd=clone)

    repo_cfg.local_checkout = str(clone)
    repos = RepoManager(cfg.work_dir, remote_url=lambda name: str(origin))
    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    pipeline = Pipeline(cfg, Jira(stories), repos, github, None, State(cfg.work_dir / "s.sqlite"), Notifier(), False)
    return pipeline, clone, tmp_path / ".env"


def current(clone):
    return git("branch", "--show-current", cwd=clone).strip()


def test_every_open_pr_lands_on_the_test_branch_and_is_set_up(stack, repo_cfg):
    pipeline, clone, env_file = stack
    repo_cfg.local_setup_commands = ['python -c "open(\'setup.done\', \'w\').close()"']
    (clone / "notes.md").write_text("mine\n")  # untracked files are left alone

    summary = local_test(pipeline, "ELE-100", env_file)

    assert current(clone) == NAME
    assert (clone / "src" / "ELE-1.txt").exists() and (clone / "src" / "ELE-2.txt").exists()
    assert (clone / "setup.done").exists()
    assert (clone / "notes.md").read_text() == "mine\n"
    assert "2 open PR(s)" in summary
    local_test(pipeline, "ELE-100", env_file)  # and it can be rebuilt


def test_uncommitted_changes_stop_it(stack):
    pipeline, clone, env_file = stack
    (clone / "src" / "app.txt").write_text("half done\n")

    with pytest.raises(LocalTestError, match="uncommitted changes"):
        local_test(pipeline, "ELE-100", env_file)

    assert current(clone) == "main"
    assert (clone / "src" / "app.txt").read_text() == "half done\n"


def test_a_fix_committed_on_the_test_branch_is_not_thrown_away(stack):
    pipeline, clone, env_file = stack
    local_test(pipeline, "ELE-100", env_file)
    (clone / "src" / "app.txt").write_text("fixed while testing\n")
    git("commit", "-am", "my fix", cwd=clone)

    with pytest.raises(LocalTestError, match="my fix"):
        local_test(pipeline, "ELE-100", env_file)

    assert (clone / "src" / "app.txt").read_text() == "fixed while testing\n"


def test_the_bots_env_file_does_not_reach_your_app(stack, repo_cfg, monkeypatch):
    pipeline, clone, env_file = stack
    env_file.write_text("DATABASE_URL=the-bots\n")
    monkeypatch.setenv("DATABASE_URL", "the-bots")  # as load_config leaves it
    repo_cfg.local_setup_commands = [
        'python -c "import os; open(\'seen\', \'w\').write(os.environ.get(\'DATABASE_URL\', \'none\'))"'
    ]

    local_test(pipeline, "ELE-100", env_file)

    assert (clone / "seen").read_text() == "none"


def test_a_failing_setup_command_is_reported(stack, repo_cfg):
    pipeline, _, env_file = stack
    repo_cfg.local_setup_commands = ['python -c "raise SystemExit(3)"']
    repo_cfg.local_run_command = "this must not be started"

    with pytest.raises(LocalTestError, match="exit 3"):
        local_test(pipeline, "ELE-100", env_file)
