"""Have the engine resolve the conflicts of a merge or rebase that git stopped in the middle of.

Used when an Epic's stack is restacked (a PR moved on top of the stack) and when the local test branch
merges the Epic's PRs. Git has already done what it could; the engine only edits the conflicted files, and
the result is checked here rather than taken on the engine's word.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .engine.base import CodeEngine, for_task
from .prompt import render

_MARKER = re.compile(r"^(<{7}|>{7})( |$)", re.MULTILINE)


@dataclass
class Resolution:
    files: list[str]  # the conflicted files the engine was given
    problem: str = ""  # empty when every conflict is resolved and nothing else was touched

    @property
    def ok(self) -> bool:
        return not self.problem


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        stdin=subprocess.DEVNULL,
    ).stdout


def conflicted_files(cwd: Path) -> list[str]:
    return [f for f in _git(cwd, "diff", "--name-only", "--diff-filter=U").splitlines() if f]


def _touched(cwd: Path) -> set[str]:
    """Files changed in the working tree but not staged, plus new untracked files: what an edit leaves behind."""
    changed = _git(cwd, "diff", "--name-only").splitlines()
    new = _git(cwd, "ls-files", "--others", "--exclude-standard").splitlines()
    return {f for f in (*changed, *new) if f}


def resolve(
    engine: CodeEngine, cwd: Path, timeout_s: int, *, operation: str, ours: str, theirs: str, about: str = "",
    rules: str = "",
) -> Resolution:
    """Ask the engine to resolve every conflicted file in `cwd`, check its work and stage the files.

    `operation` says what git was doing ("rebase" or "merge"), `ours`/`theirs` name the two sides, `about`
    is what the change is for (a ticket), `rules` any repo rules the engine must keep to.
    """
    files = conflicted_files(cwd)
    if not files:
        return Resolution([], "git stopped, but no file is marked as conflicted")
    before = _touched(cwd)
    prompt = render(
        "conflicts.md", operation=operation, ours=ours, theirs=theirs, files=files, about=about, rules=rules
    )
    result = for_task(engine, "conflicts").run(cwd, prompt, timeout_s)
    if not result.ok:
        return Resolution(files, f"the coding engine failed: {result.error}")

    stray = sorted(_touched(cwd) - before - set(files))
    if stray:
        return Resolution(files, "the engine changed files that had no conflict: " + ", ".join(stray))
    left = [f for f in files if (cwd / f).is_file() and _MARKER.search((cwd / f).read_text("utf-8", "replace"))]
    if left:
        return Resolution(files, "conflict markers are still in " + ", ".join(left))
    _git(cwd, "add", "-A", "--", *files)  # also records a file the engine deleted
    if conflicted_files(cwd):
        return Resolution(files, "git still reports conflicts in " + ", ".join(conflicted_files(cwd)))
    return Resolution(files)
