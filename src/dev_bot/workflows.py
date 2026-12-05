"""What each workflow asks of the engine: an ordered list of stages, each with an independent check.

A stage is one engine call. The pipeline runs the guardrails after every stage and then the stage's own
`verify`, so a Spec Kit run cannot reach the next stage (or a PR) with an artifact missing.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .config import SPECKIT, Config, RepoConfig
from .engine.base import Limits
from .jira import Issue
from .orchestrator import AMEND, BUGFIX, SPECKIT_COMMAND, TASK, Route
from .prompt import build_bugfix_prompt, build_speckit_prompt, build_stage_prompt, build_task_prompt
from .skills import Guidance, gather_guidance
from .specs import is_check_task, next_folder, short_name, unfinished_tasks

log = logging.getLogger("dev_bot")

Verify = Callable[[Path, list[str], str], "str | None"]  # (worktree, changed files, engine reply) -> problem
Halts = Callable[[str], "str | None"]  # engine reply -> reason to hand the ticket back to a human

_CLASS_D = re.compile(r"^\s*CLASS:\s*D\b", re.IGNORECASE | re.MULTILINE)
_ESCALATE = re.compile(r"^\s*ESCALATE:\s*amend\b", re.IGNORECASE | re.MULTILINE)
_BLOCKED = re.compile(r"^[\s*`]*BLOCKED:", re.IGNORECASE | re.MULTILINE)
_TRACK = re.compile(r"^[\s*`]*TRACK:\s*([123])\b", re.IGNORECASE | re.MULTILINE)
# What `/speckit` requires of every full-spec (Track 1) feature folder.
_ARTIFACTS = (
    "spec.md", "research.md", "data-model.md", "contracts", "checklists/requirements.md", "plan.md",
    "quickstart.md", "tasks.md",
)


@dataclass
class Stage:
    name: str
    prompt: str
    verify: Verify = lambda worktree, files, reply: None
    halts: Halts = lambda reply: None
    timeout_s: int | None = None  # None = the configured engine_timeout_s
    limits: Limits | None = None  # None = the engine's own caps


@dataclass
class Plan:
    workflow: str
    repo: RepoConfig  # the repo's rules as they apply to this workflow
    stages: list[Stage] = field(default_factory=list)


def build_plan(
    route: Route, issue: Issue, repo: RepoConfig, worktree: Path, cfg: Config, agents_md: str
) -> Plan:
    rules = repo.for_workflow(route.workflow)
    guide = gather_guidance(worktree, repo)  # the repo's own skills; lets the engine build the way the repo does
    log.info(
        "%s: offering %d repo skill(s) to the engine%s",
        issue.key, len(guide.skills), f": {', '.join(s.name for s in guide.skills)}" if guide.skills else "",
    )
    if route.workflow == SPECKIT:
        return Plan(SPECKIT, rules, [_speckit_stage(issue, rules, worktree, cfg, agents_md, guide)])
    if route.workflow == TASK:
        return Plan(TASK, rules, [Stage("implement", build_task_prompt(issue, rules, agents_md, guide))])
    if route.workflow == BUGFIX:
        hint = f"{repo.spec_dir.strip('/')}/{route.spec.folder}" if route.spec else ""
        stage = _bugfix_stage(issue, rules, agents_md, hint, cfg.jira.workflow_labels[AMEND], guide)
        return Plan(BUGFIX, rules, [stage])

    spec_root = repo.spec_dir.strip("/")
    if route.workflow == AMEND:
        assert route.spec is not None  # route_ticket guarantees it
        folder, kind = route.spec.folder, "amend"
    else:
        folder, kind = next_folder(worktree, repo.spec_dir, short_name(issue.summary)), "feature"
    d = f"{spec_root}/{folder}"
    tag = f"[{issue.key}]" if kind == "amend" else ""
    jira_url = f"{cfg.jira.base_url}/browse/{issue.key}"

    def stage(name: str, verify: Verify) -> Stage:
        prompt = build_stage_prompt(f"{kind}.{name}", issue, rules, folder, jira_url, agents_md, guide)
        return Stage(name, prompt, lambda w, files, reply: _own_folder_only(files, spec_root, d) or verify(w, files, reply))

    def touched(*names: str) -> Verify:
        return lambda w, files, reply: next((f"{n} was not written" for n in names if f"{d}/{n}" not in files), None)

    def tasks_written(w: Path, files: list[str], reply: str) -> str | None:
        problem = touched("tasks.md")(w, files, reply)
        if problem:
            return problem
        text = _read(w / d / "tasks.md")
        if tag:  # amend: the tasks for this ticket must be identifiable, or implement cannot be scoped
            return None if tag in text else f"tasks.md has no task tagged {tag}"
        return None if unfinished_tasks(text) else "tasks.md has no task lines"

    def implemented(w: Path, files: list[str], reply: str) -> str | None:
        left = [t for t in unfinished_tasks(_read(w / d / "tasks.md"), tag) if not is_check_task(t)]
        if left:
            return f"{len(left)} task(s) left unfinished, first: {left[0]}"
        if all(f.startswith(f"{spec_root}/") for f in files):
            return "only spec files changed; no code was written"
        return None

    plan_verify = touched("plan.md") if kind == "feature" else (lambda w, files, reply: None)
    spec_verify = touched("spec.md", "research.md") if kind == "feature" else touched("spec.md")
    stages = [
        stage("specify" if kind == "feature" else "spec", spec_verify),
        stage("plan", plan_verify),
        stage("tasks", tasks_written),
        stage("implement", implemented),
    ]
    return Plan(route.workflow, rules, stages)


def _bugfix_stage(
    issue: Issue, repo: RepoConfig, agents_md: str, spec_hint: str, amend_label: str, guide: Guidance
) -> Stage:
    def halts(reply: str) -> str | None:
        # A wide spec change is a spec amendment, not a bugfix a human has not reviewed. Only a repo that
        # runs amendments can be told to continue that way.
        if repo.spec_aware and _ESCALATE.search(reply):
            return f"{reply.strip()}\nTo continue, add the `{amend_label}` label and quote the spec folder in the ticket."
        return reply.strip() if _CLASS_D.search(reply) else None

    def verify(worktree: Path, files: list[str], reply: str) -> str | None:
        if not any("test" in f.lower() for f in files):
            return "No regression test was added or changed."
        return None

    return Stage("bugfix", build_bugfix_prompt(issue, repo, agents_md, spec_hint, guide), verify, halts)


def _speckit_stage(
    issue: Issue, repo: RepoConfig, worktree: Path, cfg: Config, agents_md: str, guide: Guidance
) -> Stage:
    """The repo's whole `/speckit` command as one engine call. It picks the track; the bot checks the result."""
    spec_root = repo.spec_dir.strip("/")
    base = worktree / spec_root
    existing = {p.name for p in base.iterdir() if p.is_dir()} if base.is_dir() else set()
    new_folder = next_folder(worktree, repo.spec_dir, short_name(issue.summary))
    tag = f"[{issue.key}]"
    prompt = build_speckit_prompt(
        issue, repo, SPECKIT_COMMAND, new_folder, f"{cfg.jira.base_url}/browse/{issue.key}", agents_md, guide
    )

    def halts(reply: str) -> str | None:
        return reply.strip() if _BLOCKED.search(reply) or _CLASS_D.search(reply) else None

    def full_spec(w: Path, files: list[str]) -> str | None:
        touched = sorted({f.split("/")[1] for f in files if f.startswith(f"{spec_root}/") and f.count("/") >= 2})
        if len(touched) != 1:
            return f"Track 1 must write exactly one spec folder; it wrote {', '.join(touched) or 'none'}"
        folder = touched[0]
        if folder not in existing and folder != new_folder:
            return f"A new spec must go in {spec_root}/{new_folder}/, not {spec_root}/{folder}/"
        d = w / spec_root / folder
        missing = [a for a in _ARTIFACTS if not (d / a).exists()]
        if missing:
            return f"{spec_root}/{folder}/ is missing: {', '.join(missing)}"
        text = _read(d / "tasks.md")
        scope = tag if folder in existing else ""  # an old spec may carry open tasks that are not this ticket's
        if scope and tag not in text:
            return f"tasks.md has no task tagged {tag}"
        left = [t for t in unfinished_tasks(text, scope) if not is_check_task(t)]
        if left:
            return f"{len(left)} task(s) left unfinished, first: {left[0]}"
        if all(f.startswith(f"{spec_root}/") for f in files):
            return "only spec files changed; no code was written"
        return None

    def verify(w: Path, files: list[str], reply: str) -> str | None:
        tracks = _TRACK.findall(reply)
        if not tracks:
            return "The reply has no `TRACK: 1`, `TRACK: 2` or `TRACK: 3` line."
        if tracks[-1] == "1":
            return full_spec(w, files)
        if tracks[-1] == "3" and not any("test" in f.lower() for f in files):
            return "No regression test was added or changed."
        return None

    limits = Limits(cfg.speckit_max_turns, cfg.speckit_max_budget_usd)
    return Stage("speckit", prompt, verify, halts, cfg.speckit_timeout_s, limits)


def _own_folder_only(files: list[str], spec_root: str, own: str) -> str | None:
    stray = [f for f in files if f.startswith(f"{spec_root}/") and not f.startswith(f"{own}/")]
    return f"Touches another spec folder: {stray[0]} (expected only {own}/)" if stray else None


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
