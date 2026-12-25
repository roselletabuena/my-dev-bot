from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from . import guardrails, metering, triage
from .atomic_commit import plan_atomic_commits
from .config import Config, RepoConfig
from .engine.base import CodeEngine, for_task, with_limits
from .github import GitHubClient
from .jira import Issue, JiraClient
from .notify import Notifier
from .orchestrator import RoutingError, route_ticket
from .pr_description import build_description
from .prompt import build_epic_decisions_prompt, build_repair_prompt, build_stage_followup_prompt
from .repo import RepoManager, slugify
from .skills import reported_skills
from .state import State
from .workflows import Plan, build_plan

log = logging.getLogger("dev_bot")

ESCALATE_AFTER_REPAIRS = 2  # repair rounds beyond this use the "repair_escalated" model
_STAGE_TASK = {"spec": "specify"}  # an amendment's "spec" stage is the same kind of work as "specify"
_DECISIONS = re.compile(r"^[ \t#*`]*DECISIONS:[ \t*`]*$", re.IGNORECASE | re.MULTILINE)
_BULLET = re.compile(r"(?:[-*]|\d+\.)\s+(.*\S)")


def reported_decisions(reply: str) -> list[str]:
    """The list under the engine's `DECISIONS:` line; empty when there is none."""
    found = _DECISIONS.search(reply)
    items: list[str] = []
    for line in reply[found.end():].splitlines() if found else []:
        bullet = _BULLET.match(line.strip())
        if bullet:
            items.append(bullet.group(1))
        elif line.strip() and line.strip() != "```" or items:
            break
    return [i for i in items if i.strip(" .`*").lower() != "none"]


@dataclass
class Outcome:
    key: str
    status: str  # pr_opened | dry_run_ok | needs_info | failed | skipped
    detail: str = ""
    pr_url: str | None = None
    workflow: str = ""  # bugfix | feature | amend | task | speckit, once the ticket has been routed


@dataclass
class StackSlot:
    """Where one story sits in an Epic's stack. A ticket outside an Epic has no slot."""

    base_branch: str  # the branch to build on and open the PR against (the repo default for the first story)
    satisfied: frozenset[str] = frozenset()  # in-Epic blockers whose work is already in base_branch
    context: str = ""  # what the engine is told about the rest of the Epic; appended to its code-writing prompts
    pr_note: str = ""  # appended to the PR description


class Pipeline:
    def __init__(
        self,
        cfg: Config,
        jira: JiraClient,
        repos: RepoManager,
        github: GitHubClient,
        engine: CodeEngine,
        state: State,
        notifier: Notifier,
        dry_run: bool = False,
        skip_review: bool = False,
    ):
        self.cfg = cfg
        self.jira = jira
        self.repos = repos
        self.github = github
        self.engine = engine
        self.state = state
        self.notifier = notifier
        self.dry_run = dry_run
        self.skip_review = skip_review  # build without the readiness check (and, for an Epic, without its review)

    # -- batch ---------------------------------------------------------------------------------
    def run_once(self) -> list[Outcome]:
        if self.cfg.paused_file.exists():
            self.notifier.send(f"dev-bot paused ({self.cfg.paused_file} exists); nothing done.")
            return []
        budget = min(self.cfg.max_tickets_per_run, self.cfg.daily_cap - self.state.count_today())
        if budget <= 0:
            self.notifier.send("dev-bot: daily ticket cap reached; nothing done.")
            return []

        self.repos.prune_stale()
        issues = self.jira.search(self.cfg.search_jql(), max_results=budget)
        log.info("poll: %d ticket(s) matched (budget %d)", len(issues), budget)
        outcomes = [self.process(issue) for issue in issues[:budget]]
        if outcomes:
            self.notifier.send(self.summary(outcomes))
        return outcomes

    @staticmethod
    def summary(outcomes: list[Outcome]) -> str:
        lines = [f"dev-bot run: {len(outcomes)} ticket(s)"]
        for o in outcomes:
            tail = f" {o.pr_url}" if o.pr_url else f" ({o.detail})" if o.detail else ""
            lines.append(f"- {o.key}: {o.status}" + (f" [{o.workflow}]" if o.workflow else "") + tail)
        return "\n".join(lines)

    # -- one ticket ----------------------------------------------------------------------------
    @staticmethod
    def branch_for(issue: Issue) -> str:
        return f"bot/{issue.key}-{slugify(issue.summary)}"

    def process(self, issue: Issue, slot: StackSlot | None = None) -> Outcome:
        repo = self.cfg.repo_for(issue.project)
        if repo is None:
            return Outcome(issue.key, "skipped", f"no repo configured for Jira project {issue.project}")
        with metering.tracking(issue.key):
            try:
                return self._process(issue, repo, slot)
            except Exception as exc:  # one bad ticket must never stop the batch
                log.exception("unexpected failure on %s", issue.key)
                return self._fail(issue, f"Unexpected error: {exc}")

    def _process(self, issue: Issue, repo: RepoConfig, slot: StackSlot | None) -> Outcome:
        satisfied = slot.satisfied if slot else frozenset()
        blockers = [b for b in issue.open_blockers if b.key not in satisfied]
        if blockers:
            return self._blocked(issue, blockers)

        self._claim(issue)

        if self.skip_review:
            log.info("%s: readiness check skipped (--skip-review)", issue.key)
        else:
            # The check reads the code the ticket will be built on; for a story of an Epic, that is the stack so far.
            with self.repos.review_checkout(repo, slot.base_branch if slot else None) as checkout:
                readiness = triage.check_readiness(
                    for_task(self.engine, "triage"), issue, checkout, self.cfg.engine_timeout_s,
                    slot.context if slot else "",
                )
            if not readiness.ready:
                return self._bounce(issue, "The bot needs more detail before it can implement this", readiness.questions)

        branch = self.branch_for(issue)
        worktree = self.repos.create_worktree(repo, branch, slot.base_branch if slot else None)
        try:
            base = self.repos.head_sha(worktree)
            agents_md = self._read(worktree / "AGENTS.md")
            try:
                route = route_ticket(issue, worktree, repo, self.cfg, for_task(self.engine, "routing"))
            except RoutingError as exc:
                return self._bounce(issue, "The bot could not tell which workflow this ticket needs", exc.questions)
            log.info("%s: workflow %s (%s)", issue.key, route.workflow, route.reason)
            self._say(issue, f"Workflow: {route.workflow} ({route.reason}).")
            plan = build_plan(route, issue, repo, worktree, self.cfg, agents_md)
            if slot and slot.context:  # the Epic's shared contracts go to every stage that writes code
                for stage in plan.stages:
                    stage.prompt = f"{stage.prompt.rstrip()}\n\n{slot.context.rstrip()}\n\n{build_epic_decisions_prompt()}"
            return self._implement(issue, repo, plan, branch, worktree, base, slot)
        finally:
            self.repos.remove_worktree(repo, worktree)

    def _implement(
        self, issue: Issue, repo: RepoConfig, plan: Plan, branch: str, worktree: Path, base: str,
        slot: StackSlot | None = None,
    ) -> Outcome:
        # Setup runs BEFORE the engine so the repo's own tooling (node_modules, lint hooks, a skills
        # sync) is in place while the agent edits. Setup output is re-checked by the final diff guard.
        command_env = repo.command_env(self.cfg.work_dir)
        failed = self._first_failure(guardrails.run_commands(repo.setup_commands, worktree, extra_env=command_env))
        if failed:
            return self._fail(issue, f"Setup `{failed.command}` failed:\n{failed.output_tail}", plan.workflow)

        rules = plan.repo  # spec workflows may also write the spec folder, with a larger diff cap
        decisions: list[str] = []  # what the engine says it chose where a story of an Epic left a detail open
        for stage in plan.stages:
            during = f" during the {stage.name} stage" if len(plan.stages) > 1 else ""
            engine = with_limits(for_task(self.engine, _STAGE_TASK.get(stage.name, stage.name)), stage.limits)
            result = engine.run(worktree, stage.prompt, stage.timeout_s or self.cfg.engine_timeout_s)
            if not result.ok:
                return self._fail(issue, f"The coding engine failed{during}: {result.error}", plan.workflow)
            if "SKILLS READ:" in stage.prompt:  # repo skills were offered: record what the engine says it used
                used = reported_skills(result.response) or "(not reported)"
                log.info("%s: %s stage, skills the engine reports reading: %s", issue.key, stage.name, used)
            decisions += reported_decisions(result.response)
            handback = stage.halts(result.response)
            if handback:  # e.g. a bugfix the agent judged to need a product decision: no code, a human answers
                return self._bounce(issue, "The bot stopped without changing code", [handback], plan.workflow)
            changes = self.repos.collect_changes(worktree, base)
            problems = guardrails.check_changes(changes, rules)
            if problems:
                bullets = "\n".join(f"- {p}" for p in problems)
                return self._fail(issue, f"Guardrails rejected the change{during}:\n{bullets}", plan.workflow)
            problem = stage.verify(worktree, changes.files, result.response)
            if problem:
                # The worktree still holds what the engine wrote: ask it once to finish what is missing
                # instead of throwing the whole stage away.
                log.warning("%s: %s stage incomplete (%s); asking the engine to finish it", issue.key, stage.name, problem)
                followup = engine.run(
                    worktree, build_stage_followup_prompt(issue, rules, stage.name, problem),
                    stage.timeout_s or self.cfg.engine_timeout_s,
                )
                if not followup.ok:
                    return self._fail(issue, f"The coding engine failed finishing the {stage.name} stage: {followup.error}", plan.workflow)
                changes = self.repos.collect_changes(worktree, base)
                problems = guardrails.check_changes(changes, rules)
                if problems:
                    bullets = "\n".join(f"- {p}" for p in problems)
                    return self._fail(issue, f"Guardrails rejected the change{during}:\n{bullets}", plan.workflow)
                decisions += reported_decisions(followup.response)
                reply = f"{result.response}\n{followup.response}"  # the closing lines may be in either
                problem = stage.verify(worktree, changes.files, reply)
                if problem:
                    log.warning("%s: %s stage still incomplete; engine reply:\n%s", issue.key, stage.name, followup.response.strip())
                    return self._fail(issue, f"The {stage.name} stage is incomplete: {problem}", plan.workflow)

        check_results, repairs, problem = self.check_and_repair(issue, rules, worktree, base)
        if problem:
            return self._fail(issue, problem, plan.workflow)

        # Setup/checks can modify files (lockfiles, formatters), so re-verify the final diff.
        changes = self.repos.collect_changes(worktree, base)
        problems = guardrails.check_changes(changes, rules)
        if problems:
            bullets = "\n".join(f"- {p}" for p in problems)
            return self._fail(issue, f"Guardrails rejected the final change:\n{bullets}", plan.workflow)

        if self.dry_run:
            detail = f"{len(changes.files)} file(s), {changes.lines} line(s)"
            return Outcome(issue.key, "dry_run_ok", detail, workflow=plan.workflow)

        diff = self.repos.diff_text(worktree, base)
        groups = plan_atomic_commits(for_task(self.engine, "commits"), issue, changes.files, diff, self.cfg.engine_timeout_s)
        if groups:
            self.repos.commit_atomic(worktree, [(g.message, g.files) for g in groups], base)
        else:
            self.repos.commit(worktree, f"{issue.key}: {issue.summary}", base)
        self.repos.push(worktree, branch)
        template = self._read(worktree / ".github" / "pull_request_template.md")
        body = build_description(
            for_task(self.engine, "pr_text"),
            issue,
            self.cfg.jira.base_url,
            template,
            diff,
            check_results,
            repairs,
            self.cfg.engine_timeout_s,
        )
        if slot and decisions:
            listed = "\n".join(f"- {d}" for d in dict.fromkeys(decisions))
            body = f"{body.rstrip()}\n\n## Decisions the bot made (please check)\n{listed}"
        if slot and slot.pr_note:
            body = f"{body.rstrip()}\n\n{slot.pr_note}"
        pr = self.github.open_draft_pr(
            repo.name, branch, slot.base_branch if slot else repo.default_branch,
            f"{issue.key}: {issue.summary}", body, labels=["bot"],
        )
        try:
            self._say(issue, f"Draft PR opened: {pr.url}")
            self._move(issue, "in_review")
        except Exception:  # the PR exists: a Jira hiccup must not turn the story into a failure
            log.exception("%s: PR opened (%s) but Jira could not be updated", issue.key, pr.url)
        return self._finish(Outcome(issue.key, "pr_opened", pr_url=pr.url, workflow=plan.workflow))

    def check_and_repair(
        self, issue: Issue, rules: RepoConfig, worktree: Path, base: str
    ) -> tuple[list[guardrails.CheckResult], int, str]:
        """Run the repo's checks, feeding failures back to the engine for up to `repair_rounds` rounds.

        Checks may fail on code the engine just wrote (lint, types, tests); each round re-verifies the diff
        against `base` before checking again. Returns the last check results, the number of repair rounds,
        and why it gave up ("" when the checks pass).
        """
        command_env = rules.command_env(self.cfg.work_dir)
        repairs = 0
        while True:
            check_results = guardrails.run_commands(rules.check_commands, worktree, extra_env=command_env)
            failed = self._first_failure(check_results)
            if failed is None:
                return check_results, repairs, ""
            if repairs >= self.cfg.repair_rounds:
                suffix = f" (after {repairs} repair attempt(s))" if repairs else ""
                return check_results, repairs, f"`{failed.command}` failed{suffix}:\n{failed.output_tail}"
            repairs += 1
            log.info("%s: `%s` failed; repair round %d/%d", issue.key, failed.command, repairs, self.cfg.repair_rounds)
            task = "repair" if repairs <= ESCALATE_AFTER_REPAIRS else "repair_escalated"
            fix = for_task(self.engine, task).run(
                worktree, build_repair_prompt(issue, rules, failed.command, failed.output_tail), self.cfg.engine_timeout_s
            )
            if not fix.ok:
                return check_results, repairs, f"The coding engine failed during repair: {fix.error}"
            problems = guardrails.check_changes(self.repos.collect_changes(worktree, base), rules)
            if problems:
                bullets = "\n".join(f"- {p}" for p in problems)
                return check_results, repairs, f"Guardrails rejected the repaired change:\n{bullets}"

    # -- helpers -------------------------------------------------------------------------------
    @staticmethod
    def _first_failure(results: list[guardrails.CheckResult]) -> guardrails.CheckResult | None:
        return next((r for r in results if not r.ok), None)

    @staticmethod
    def _read(path: Path) -> str:
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""

    def _write(self, fn, *args) -> None:
        """Run a Jira write unless this is a dry run."""
        if self.dry_run:
            log.info("[dry-run] skip %s%s", fn.__name__, args)
            return
        fn(*args)

    def _claim(self, issue: Issue) -> None:
        self._write(self.jira.add_label, issue.key, self.cfg.jira.claimed_label)
        self._move(issue, "in_progress")
        self._say(issue, "Bot picked this up.")

    def _say(self, issue: Issue, text: str) -> None:
        self._write(self.jira.comment, issue.key, text)

    def _move(self, issue: Issue, which: str) -> None:
        name = self.cfg.transition(issue.project, which)
        if self.dry_run:
            log.info("[dry-run] skip transition %s -> %s", issue.key, name)
        elif not self.jira.transition(issue.key, name):
            log.warning("%s: no transition named %r available", issue.key, name)

    def _blocked(self, issue: Issue, blockers: list) -> Outcome:
        """Still blocked by an unresolved ticket: leave the claim/status alone so the next poll re-checks it."""
        names = ", ".join(f"{b.key} ({b.status})" for b in blockers)
        detail = f"Blocked by {names}"
        self._say(issue, f"{detail}. The bot will pick this up once it's unblocked.")
        self.notifier.send(f"dev-bot: {issue.key} is blocked by {names}; skipping.")
        return self._finish(Outcome(issue.key, "skipped", detail))

    def _bounce(self, issue: Issue, intro: str, questions: list[str], workflow: str = "") -> Outcome:
        """Hand the ticket back with questions and release the claim so it can be picked up again."""
        text = "\n".join(f"- {q}" for q in questions)
        self._write(self.jira.remove_label, issue.key, self.cfg.jira.claimed_label)
        self._say(issue, f"{intro}:\n{text}")
        self._move(issue, "needs_info")
        return self._finish(Outcome(issue.key, "needs_info", text, workflow=workflow))

    def _fail(self, issue: Issue, reason: str, workflow: str = "") -> Outcome:
        # The claimed label stays so the ticket is not re-picked; a human decides what happens next.
        try:
            self._say(issue, f"The bot could not complete this ticket.\n{reason}")
            self._move(issue, "needs_info")
        except Exception:  # reporting must not mask the original failure
            log.exception("could not report failure on %s", issue.key)
        self.notifier.send(f"dev-bot: {issue.key} failed: {reason[:300]}")
        return self._finish(Outcome(issue.key, "failed", reason, workflow=workflow))

    def _finish(self, outcome: Outcome) -> Outcome:
        if not self.dry_run:
            self.state.record(outcome.key, outcome.status, outcome.detail, outcome.pr_url, metering.elapsed())
        return outcome
