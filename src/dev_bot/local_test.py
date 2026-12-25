"""After an Epic is built: put its open PRs on one local branch in your own clone, set it up and start the app.

This is the one part of the bot that touches a clone you work in, so it runs only for a repo that sets
`local_checkout`, and it stops instead of overwriting anything of yours.
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

from .conflicts import Resolution, conflicted_files, resolve
from .engine.base import CodeEngine, scrubbed_env
from .epic import plan_epic
from .pipeline import Pipeline

log = logging.getLogger("dev_bot")


class LocalTestError(RuntimeError):
    """The local test branch could not be built or set up."""


def _git(checkout: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=checkout, capture_output=True, text=True, encoding="utf-8", errors="replace",
        stdin=subprocess.DEVNULL,
    )
    if proc.returncode:
        raise LocalTestError(f"git {' '.join(args)} failed: {(proc.stderr.strip() or proc.stdout.strip())}")
    return proc.stdout.strip()


def build_branch(
    checkout: Path, default_branch: str, name: str, branches: list[str],
    engine: CodeEngine | None = None, timeout_s: int = 1800,
) -> list[str]:
    """Create (or rebuild) `name` from the default branch with every branch in `branches` merged into it.

    A merge that conflicts is handed to `engine` to resolve; without an engine, or when its resolution does
    not hold up, the merge is undone and the clone is put back on the branch it was on. Returns one line per
    merge the engine resolved, naming its files, so you know which code on the test branch nobody reviewed.
    """
    if _git(checkout, "status", "--porcelain", "--untracked-files=no"):
        raise LocalTestError(f"{checkout} has uncommitted changes; commit or stash them first")
    _git(checkout, "fetch", "origin")
    base, refs = f"origin/{default_branch}", [f"origin/{b}" for b in branches]
    if _git(checkout, "branch", "--list", name):  # rebuilding it must not lose a fix made while testing
        own = _git(checkout, "log", "--no-merges", "--format=%h %s", name, "--not", base, *refs, "--")
        if own:
            raise LocalTestError(f"{name} has commits that are in no open PR; move or delete the branch first:\n{own}")

    start = _git(checkout, "branch", "--show-current") or _git(checkout, "rev-parse", "HEAD")
    _git(checkout, "checkout", "--no-track", "-B", name, base)
    resolved: list[str] = []
    for ref in refs:
        try:
            _git(checkout, "merge", "--no-edit", ref)
        except LocalTestError as exc:
            fixed = _resolve_merge(checkout, name, ref, engine, timeout_s) if engine else None
            if fixed is None or not fixed.ok:
                subprocess.run(["git", "merge", "--abort"], cwd=checkout, capture_output=True)
                _git(checkout, "checkout", start)
                if fixed is not None:
                    raise LocalTestError(f"merging {ref} conflicted and the engine could not resolve it: {fixed.problem}") from exc
                raise
            resolved.append(f"{ref}: the engine resolved conflicts in {', '.join(fixed.files)}")
    return resolved


def _resolve_merge(checkout: Path, name: str, ref: str, engine: CodeEngine, timeout_s: int) -> Resolution | None:
    """Resolve and commit a conflicted merge. None when git stopped for a reason other than conflicts."""
    if not conflicted_files(checkout):
        return None
    log.info("local test: merging %s conflicted; asking the engine to resolve it", ref)
    fixed = resolve(engine, checkout, timeout_s, operation="merge", ours=f"{name} (the PRs merged so far)", theirs=ref)
    if fixed.ok:
        _git(checkout, "commit", "--no-edit")
    return fixed


def _env(env_file: Path) -> dict[str, str]:
    """The environment without the bot's secrets or anything from its .env: your clone's own .env files decide."""
    env = scrubbed_env()
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            key = line.partition("=")[0].strip()
            env.pop(key, None)
            env.pop(key.upper(), None)  # Windows upper-cases variable names
    return env


def _start(command: str, checkout: Path, env: dict[str, str], log_file: Path) -> str:
    """Start the app so that it outlives the bot. Returns where it went."""
    if os.name == "nt":  # its own window: the output is visible there, and closing it stops the app
        subprocess.Popen(["cmd", "/k", command], cwd=checkout, env=env, creationflags=subprocess.CREATE_NEW_CONSOLE)
        return "in a new window (close it to stop the app)"
    with log_file.open("w", encoding="utf-8") as out:
        proc = subprocess.Popen(
            command, cwd=checkout, env=env, shell=True, stdin=subprocess.DEVNULL, stdout=out,
            stderr=subprocess.STDOUT, start_new_session=True,
        )
    return f"in the background (pid {proc.pid}, output in {log_file})"


def local_test(pipeline: Pipeline, key: str, env_file: Path) -> str:
    """Build the Epic's local test branch, run the repo's setup commands and start the app. Returns a summary."""
    report = plan_epic(pipeline.jira, None, key, pipeline.cfg)
    repo = pipeline.cfg.repo_for(report.epic.project)
    if repo is None or not repo.local_checkout:
        raise LocalTestError(f"no `local_checkout` is configured for Jira project {report.epic.project}")
    checkout = Path(repo.local_checkout).expanduser()
    if not (checkout / ".git").exists():
        raise LocalTestError(f"{checkout} is not a git clone")

    stories = {s.key: s for s in report.stories}
    branches = [
        branch
        for branch in (pipeline.branch_for(stories[k]) for k in report.order.order)
        if pipeline.github.find_open_pr(repo.name, branch)
    ]
    if not branches:
        raise LocalTestError(f"{key} has no open PRs to test")

    name = f"test/{key.lower()}-stack"
    resolved = build_branch(
        checkout, repo.default_branch, name, branches, pipeline.engine, pipeline.cfg.engine_timeout_s
    )
    env = _env(env_file)
    for command in repo.local_setup_commands:
        log.info("local test: %s", command)
        try:
            code = subprocess.run(
                command, cwd=checkout, env=env, shell=True, stdin=subprocess.DEVNULL, timeout=1200
            ).returncode
        except subprocess.TimeoutExpired:
            raise LocalTestError(f"`{command}` timed out; {name} is checked out in {checkout}") from None
        if code:
            raise LocalTestError(f"`{command}` failed (exit {code}); {name} is checked out in {checkout}")

    summary = f"Local test: {name} in {checkout} holds {len(branches)} open PR(s)."
    if resolved:  # merge commits on the test branch only; the PRs themselves are unchanged
        summary += "\nConflicts resolved on the test branch only (check them):\n" + "\n".join(f"- {r}" for r in resolved)
    if repo.local_run_command:
        where = _start(repo.local_run_command, checkout, env, pipeline.cfg.work_dir / "local-app.log")
        summary += f"\nStarted `{repo.local_run_command}` {where}."
    return summary
