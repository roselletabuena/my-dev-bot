"""Move a story's open PR on top of an Epic's stack, so the stories that need it can be built on it.

A PR ends up beside the stack when the stories under it were retried after it was built. Its branch is
rebased onto the top of the stack: git replays its commits, and when one conflicts the engine resolves it
(`conflicts.py`). The result must then pass the guardrails, the setup and the checks (with the usual repair
rounds) before the branch is force-pushed and its PR is opened against the new base. Nothing is pushed
when any of that fails, so the PR is left exactly as it was.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from . import guardrails
from .conflicts import resolve
from .config import RepoConfig
from .github import PullRequest
from .jira import Issue
from .pipeline import Pipeline

log = logging.getLogger("dev_bot")

MAX_STOPS = 50  # conflicts in one rebase; more than that is not a stack the bot should untangle alone


@dataclass
class Restacked:
    ok: bool
    detail: str = ""
    resolved: list[str] = field(default_factory=list)  # files whose conflicts the engine resolved


def restack(
    pipeline: Pipeline, repo: RepoConfig, story: Issue, branch: str, pr: PullRequest, onto: str, upstream: str
) -> Restacked:
    """Rebase `branch`'s commits after `upstream` (a ref) onto origin's `onto`, check, push and retarget its PR."""
    repos, engine, cfg = pipeline.repos, pipeline.engine, pipeline.cfg
    rules = repo.for_workflow("feature") if repo.spec_aware else repo  # a story may carry its spec folder
    worktree = repos.create_worktree(repo, branch, branch)
    try:
        base = repos.sha(repo, f"origin/{onto}")
        resolved: list[str] = []
        done, stops = repos.rebase(worktree, f"origin/{onto}", upstream), 0
        while not done:
            stops += 1
            if stops > MAX_STOPS:
                repos.rebase_abort(worktree)
                return Restacked(False, f"more than {MAX_STOPS} conflicting commits")
            fixed = resolve(
                engine, worktree, cfg.engine_timeout_s, operation="rebase",
                ours=f"{onto} (the stories under this one in the stack)",
                theirs=f"{branch}, the commits of {story.key}", about=f"{story.key}: {story.summary}",
                rules=f"Only these paths may change: {', '.join(rules.allowed_paths) or 'any not denied'}; "
                f"never: {', '.join(rules.denied_paths) or 'none'}.",
            )
            if not fixed.ok:
                repos.rebase_abort(worktree)
                return Restacked(False, f"the engine could not resolve a conflict: {fixed.problem}", resolved)
            resolved += [f for f in fixed.files if f not in resolved]
            log.info("%s: engine resolved conflicts in %s", story.key, ", ".join(fixed.files))
            done = repos.rebase_continue(worktree)

        changes = repos.collect_changes(worktree, base)
        problems = guardrails.check_changes(changes, rules)
        if problems:
            return Restacked(False, "guardrails rejected the moved change: " + "; ".join(problems), resolved)

        command_env = repo.command_env(cfg.work_dir)
        failed = next((r for r in guardrails.run_commands(repo.setup_commands, worktree, extra_env=command_env) if not r.ok), None)
        if failed:
            return Restacked(False, f"setup `{failed.command}` failed:\n{failed.output_tail}", resolved)
        _, repairs, problem = pipeline.check_and_repair(story, rules, worktree, base)
        if problem:
            return Restacked(False, problem, resolved)
        if repairs:  # a commit of their own, so the reviewer sees them apart from the story; HEAD alone is pushed
            repos.commit_on_top(worktree, f"{story.key}: fix checks after moving onto {onto}")

        note = _note(onto, resolved, repairs)
        if pipeline.dry_run:
            return Restacked(True, f"dry run: {note}; not pushed", resolved)
        repos.push(worktree, branch)
    finally:
        repos.remove_worktree(repo, worktree)

    # The branch is pushed, so the stack can grow on it whatever happens to the PR below.
    github = pipeline.github
    try:
        github.set_base(repo.name, pr.number, onto)
    except Exception:
        log.exception("%s: moved onto %s but the PR's base could not be changed", story.key, onto)
        note += f"; change the PR's base to {onto} by hand, GitHub refused"
    try:
        github.comment(repo.name, pr.number, _comment(onto, resolved, repairs))
    except Exception:
        log.exception("%s: moved onto %s but the PR comment could not be posted", story.key, onto)
    return Restacked(True, note, resolved)


def _note(onto: str, resolved: list[str], repairs: int) -> str:
    text = f"moved onto {onto}"
    if resolved:
        text += f"; the engine resolved conflicts in {', '.join(resolved)}"
    if repairs:
        text += f"; {repairs} repair round(s) to pass the checks"
    return text


def _comment(onto: str, resolved: list[str], repairs: int) -> str:
    lines = [f"dev-bot moved this PR on top of `{onto}` so the stories that need it can be built on it."]
    if resolved:
        lines.append("Git found conflicts, and the coding engine resolved them in these files. Please review them closely:")
        lines += [f"- `{f}`" for f in resolved]
    else:
        lines.append("Git replayed the commits without conflicts.")
    if repairs:
        lines.append(f"The checks failed after the move; the last commit has the engine's fix ({repairs} repair round(s)).")
    return "\n".join(lines)
