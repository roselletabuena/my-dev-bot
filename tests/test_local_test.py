"""The step after an Epic: its open PRs end up on one test branch in your clone, without losing your work."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import FakeGitHub, FakeJira, git, keep_both_sides, make_issue
from test_epic import blocked_by, story

from dev_bot.engine.base import EngineResult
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


# -- two PRs that change the same lines ----------------------------------------------------------------
class Resolver:
    def __init__(self, how="keep"):
        self.how, self.prompts = how, []

    def run(self, workdir, prompt, timeout_s):
        self.prompts.append(prompt)
        if self.how == "keep":
            return keep_both_sides(workdir, prompt)
        return EngineResult(ok=False, error="credits exhausted")


@pytest.fixture
def clash(stack, tmp_path):
    """ELE-1 and ELE-2 each change src/app.txt on top of main, so merging both conflicts."""
    pipeline, clone, env_file = stack
    seed = tmp_path / "seed"
    for s in pipeline.jira.stories:
        branch = Pipeline.branch_for(s)
        git("checkout", "-B", branch, "main", cwd=seed)
        (seed / "src" / "app.txt").write_text(f"hello {s.key}\n")
        git("add", "-A", cwd=seed)
        git(*ID, "commit", "-m", s.key, cwd=seed)
        git("push", "--force", "origin", branch, cwd=seed)
    return pipeline, clone, env_file


def test_the_engine_resolves_a_merge_that_conflicts(clash):
    pipeline, clone, env_file = clash
    pipeline.engine = Resolver()

    summary = local_test(pipeline, "ELE-100", env_file)

    assert current(clone) == NAME
    assert (clone / "src" / "app.txt").read_text() == "hello ELE-1\nhello ELE-2\n"
    assert not git("status", "--porcelain", "--untracked-files=no", cwd=clone).strip()  # the merge is committed
    assert "resolved conflicts in src/app.txt" in summary and "test branch only" in summary
    assert pipeline.engine.prompts[0].startswith("MERGE CONFLICTS")
    local_test(pipeline, "ELE-100", env_file)  # a merge commit is not taken for a fix of yours: it can be rebuilt


def test_without_an_engine_a_conflict_still_stops_it(clash):
    pipeline, clone, env_file = clash
    with pytest.raises(LocalTestError, match="merge"):
        local_test(pipeline, "ELE-100", env_file)
    assert current(clone) == "main" and (clone / "src" / "app.txt").read_text() == "hello\n"


def test_a_failed_resolution_puts_your_clone_back(clash):
    pipeline, clone, env_file = clash
    pipeline.engine = Resolver("fail")

    with pytest.raises(LocalTestError, match="engine could not resolve it: the coding engine failed"):
        local_test(pipeline, "ELE-100", env_file)

    assert current(clone) == "main" and (clone / "src" / "app.txt").read_text() == "hello\n"
    assert not (clone / ".git" / "MERGE_HEAD").exists()
