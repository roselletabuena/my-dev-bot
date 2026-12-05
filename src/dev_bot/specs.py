"""Read-only view of a repo's Spec Kit folders (`specs/NNN-slug/`)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .repo import slugify

_KEY = re.compile(r"[A-Z][A-Z0-9]+-\d+")
_FOLDER = re.compile(r"^(\d{3,})-")
# A story tag opening a ticket summary: "BE 2.1:", "FE-1.6 -", "[BE]", "[FE 1.3]".
_STORY_TAG = re.compile(
    r"^\s*(?:[\[(]\s*(?:BE|FE)\b[^\])]*[\])](?:\s*\d+(?:\.\d+)+)?|(?:BE|FE)[\s_-]*\d+(?:[.-]\d+)*\b)[\s:|.–—-]*",
    re.IGNORECASE,
)
_DANGLING = frozenset("a an and after as at before by for from in into of on or the to with".split())
_TASK_OPEN = re.compile(r"^\s*[-*]\s*\[ \]", re.MULTILINE)
_TASK_PREFIX = re.compile(r"^\s*[-*]\s*\[ \]\s*(?:T\d+\s*)?(?:\[[^\]]*\]\s*)*")
_CHECK_COMMAND = re.compile(r"npm run|npx|quality gates?", re.IGNORECASE)


@dataclass
class Spec:
    folder: str  # "015-core-voting-engine"
    title: str
    jira_key: str  # the ticket the spec was written for, "" when unrecorded


def _parse(spec_md: Path, folder: str) -> Spec:
    title, key = folder, ""
    for line in spec_md.read_text(encoding="utf-8", errors="replace").splitlines()[:30]:
        if line.startswith("# "):
            title = line[2:].removeprefix("Feature Specification:").strip() or folder
        elif line.lower().startswith("**jira key**") and not key:
            match = _KEY.search(line)  # first key only: the line may also name the parent epic
            key = match.group(0) if match else ""
    return Spec(folder, title, key)


def list_specs(root: Path, spec_dir: str) -> list[Spec]:
    base = root / spec_dir
    if not base.is_dir():
        return []
    return [
        _parse(d / "spec.md", d.name)
        for d in sorted(base.iterdir())
        if d.is_dir() and _FOLDER.match(d.name) and (d / "spec.md").is_file()
    ]


def short_name(summary: str, max_len: int = 40) -> str:
    """The `short-name` of a spec folder: the summary without its story tag, cut at a whole word."""
    full = slugify(_STORY_TAG.sub("", summary, count=1), max_len=len(summary) + len("change"))
    if len(full) <= max_len:
        return full
    words = full[: max_len + 1].split("-")[:-1]  # the last piece is a partial word, or empty
    while len(words) > 1 and words[-1] in _DANGLING:
        words.pop()
    return "-".join(words) or full[:max_len]  # a single word longer than the limit has to be cut


def next_folder(root: Path, spec_dir: str, slug: str) -> str:
    """`NNN-slug` with NNN one past the highest existing number (folders without a spec.md count too)."""
    base = root / spec_dir
    numbers = [int(m.group(1)) for d in base.iterdir() if (m := _FOLDER.match(d.name))] if base.is_dir() else []
    return f"{max(numbers, default=0) + 1:03d}-{slug}"


def find_by_reference(specs: list[Spec], text: str, keys: list[str]) -> Spec | None:
    """The spec a ticket points at: its folder name quoted in `text`, or a spec recorded for one of `keys`."""
    for spec in specs:
        if spec.folder in text:
            return spec
    for key in filter(None, keys):
        matches = [s for s in specs if s.jira_key == key]
        if len(matches) == 1:  # several specs for one key is ambiguous: leave it to the classifier
            return matches[0]
    return None


def unfinished_tasks(tasks_md: str, tag: str = "") -> list[str]:
    """Unticked checklist lines in tasks.md, optionally only those mentioning `tag` (e.g. a ticket key)."""
    open_lines = [line.strip() for line in tasks_md.splitlines() if _TASK_OPEN.match(line)]
    return [line for line in open_lines if tag in line]


def is_check_task(line: str) -> bool:
    """A task that only runs the repo's checks ("Run quality gates (`npm run lint`, ...)").

    The pipeline runs `check_commands` itself after the stage and does not take the engine's word for them,
    so such a task never blocks the implement stage.
    """
    text = _TASK_PREFIX.sub("", line, count=1)
    return text[:4].lower() == "run " and bool(_CHECK_COMMAND.search(text))
