from __future__ import annotations

import argparse
import logging
import sys
from datetime import date
from pathlib import Path

from .config import Config, ConfigError, load_config
from .engine import engine_from_config
from .epic import EpicPlanError, format_report, plan_epic
from .epic_run import format_run, run_epic
from .github import GitHubClient, resolve_token
from .jira import JiraClient
from .local_test import LocalTestError, local_test
from .lock import LockHeld, RunLock
from .metering import metered, tracking
from .metrics import build_report
from .notify import Notifier
from .pipeline import Pipeline
from .repo import RepoManager
from .state import State


def _load(config_path: Path):
    try:
        return load_config(config_path)
    except ConfigError as exc:
        raise SystemExit(f"config error in {config_path}: {exc}") from None


def _github_token(cfg: Config) -> str:
    token = resolve_token(cfg.secrets.github_token)
    if not token:
        raise SystemExit("No GitHub token: set GITHUB_TOKEN or run `gh auth login`.")
    return token


def _repo_manager(cfg: Config, token: str) -> RepoManager:
    return RepoManager(
        cfg.work_dir, token=token, user_name=cfg.git_user_name, user_email=cfg.git_user_email,
        co_author_name=cfg.git_co_author_name, co_author_email=cfg.git_co_author_email,
    )


def plan_epic_command(config_path: Path, key: str, use_engine: bool) -> int:
    """`dev-bot epic KEY --plan`: print the Epic's implementation plan. No Jira writes, no pushes; the review reads the code."""
    cfg = _load(config_path)
    jira = JiraClient(cfg.jira.base_url, cfg.secrets.jira_email, cfg.secrets.jira_api_token)
    repos = _repo_manager(cfg, _github_token(cfg)) if use_engine else None
    state = State(cfg.work_dir / "state.sqlite")  # only to record what the review cost
    engine = metered(engine_from_config(cfg), state) if use_engine else None
    try:
        report = plan_epic(jira, engine, key, cfg, repos)
    except EpicPlanError as exc:
        print(f"{key}: {exc}", file=sys.stderr)
        return 1
    finally:
        state.close()
    print(format_report(report, cfg.jira.base_url))
    return 1 if report.blocking else 0


def _local_test(pipeline: Pipeline, config_path: Path, key: str) -> int:
    try:
        with tracking(key):  # resolving a merge conflict is an engine call
            print(local_test(pipeline, key, config_path.parent / ".env"))
    except LocalTestError as exc:
        print(f"{key}: local test not set up: {exc}", file=sys.stderr)
        return 1
    return 0


def local_command(config_path: Path, key: str) -> int:
    """`dev-bot local KEY`: set up and start the local test branch of an Epic that is already built."""
    pipeline = build_pipeline(config_path, dry_run=False)
    try:
        return _local_test(pipeline, config_path, key)
    finally:
        pipeline.state.close()


def run_epic_command(
    config_path: Path, key: str, dry_run: bool, use_engine: bool, replan: bool, local: bool = True,
    skip_review: bool = False,
) -> int:
    """`dev-bot epic KEY`: build the Epic's stories one after another as a stack of draft PRs."""
    pipeline = build_pipeline(config_path, dry_run, skip_review)
    try:
        with RunLock(pipeline.cfg.work_dir / ".run.lock"):
            try:
                run = run_epic(pipeline, key, use_engine=use_engine, replan=replan)
            except EpicPlanError as exc:
                print(f"{key}: {exc}", file=sys.stderr)
                return 1
    except LockHeld as exc:
        print(f"skipped: {exc}", file=sys.stderr)
        return 0
    finally:
        pipeline.state.close()

    if run.report is None:
        print(f"{key}: {run.halted}; nothing done.", file=sys.stderr)
        return 0
    if run.report.blocking:  # the plan says why the Epic cannot start; nothing was built
        print(format_report(run.report, pipeline.cfg.jira.base_url))
        return 1
    print(format_run(run))
    status = 1 if run.failed else 0
    repo = pipeline.cfg.repo_for(run.report.epic.project)
    has_prs = any(r.status in ("pr_opened", "existing", "restacked", "restack_failed") for r in run.results)
    if local and not dry_run and has_prs and repo and repo.local_checkout:
        status = max(status, _local_test(pipeline, config_path, key))
    return status


def metrics_command(config_path: Path, since: str, use_github: bool) -> int:
    """`dev-bot metrics`: how well the bot is doing. Reads the state database and, for PR status, GitHub."""
    cfg = _load(config_path)
    github = None
    if use_github:
        token = resolve_token(cfg.secrets.github_token)
        if token:
            github = GitHubClient(token)
        else:
            print("No GitHub token, so PR status is what was saved last time.", file=sys.stderr)
    state = State(cfg.work_dir / "state.sqlite")
    try:
        print(build_report(state, github, cfg.git_user_email, since))
    finally:
        state.close()
    return 0


def build_pipeline(config_path: Path, dry_run: bool, skip_review: bool = False) -> Pipeline:
    cfg = _load(config_path)
    token = _github_token(cfg)
    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    state = State(cfg.work_dir / "state.sqlite")
    return Pipeline(
        cfg=cfg,
        jira=JiraClient(cfg.jira.base_url, cfg.secrets.jira_email, cfg.secrets.jira_api_token),
        repos=_repo_manager(cfg, token),
        github=GitHubClient(token),
        engine=metered(engine_from_config(cfg), state),
        state=state,
        notifier=Notifier(cfg.secrets.slack_webhook),
        dry_run=dry_run,
        skip_review=skip_review,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dev-bot", description="Jira tickets -> draft GitHub PRs")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--dry-run", action="store_true", help="do everything except Jira writes, push and PR")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="poll Jira once and process matching tickets")
    one = sub.add_parser("ticket", help="process a single ticket by key")
    one.add_argument("key")
    one.add_argument("--skip-review", action="store_true", help="build it without checking that it is ready")
    epic = sub.add_parser(
        "epic", help="build an Epic's stories one after another as a stack of draft PRs (--plan to only plan it)"
    )
    epic.add_argument("key")
    epic.add_argument("--plan", action="store_true", help="print the plan only (read-only)")
    epic.add_argument("--no-engine", action="store_true", help="skip the engine review; deterministic checks only")
    review = epic.add_mutually_exclusive_group()
    review.add_argument("--replan", action="store_true", help="review the Epic again instead of reusing the saved review")
    review.add_argument(
        "--skip-review", action="store_true",
        help="build without reviewing the Epic or checking each story; a saved review's contracts are still used",
    )
    epic.add_argument("--no-local", action="store_true", help="do not set up the local test branch afterwards")
    again = sub.add_parser("local", help="merge a built Epic's PRs onto a local test branch, set it up and start it")
    again.add_argument("key")
    report = sub.add_parser("metrics", help="show PR rate, merge rate, rework, failures, and cost and time")
    report.add_argument("--since", type=date.fromisoformat, help="only tickets worked on since this date (YYYY-MM-DD)")
    report.add_argument("--no-github", action="store_true", help="do not ask GitHub; use the PR status saved last time")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s %(message)s")
    if args.command == "metrics":
        return metrics_command(args.config, args.since.isoformat() if args.since else "", not args.no_github)
    if args.command == "local":
        return local_command(args.config, args.key)
    if args.command == "epic":
        if args.plan:
            return plan_epic_command(args.config, args.key, use_engine=not (args.no_engine or args.skip_review))
        return run_epic_command(
            args.config, args.key, args.dry_run, use_engine=not args.no_engine, replan=args.replan,
            local=not args.no_local, skip_review=args.skip_review,
        )

    pipeline = build_pipeline(args.config, args.dry_run, getattr(args, "skip_review", False))
    try:
        with RunLock(pipeline.cfg.work_dir / ".run.lock"):
            if args.command == "run":
                outcomes = pipeline.run_once()
            else:
                pipeline.repos.prune_stale()
                outcomes = [pipeline.process(pipeline.jira.get_issue(args.key))]
    except LockHeld as exc:
        print(f"skipped: {exc}", file=sys.stderr)
        return 0
    finally:
        pipeline.state.close()

    for o in outcomes:
        print(f"{o.key}: {o.status}" + (f" [{o.workflow}]" if o.workflow else "") + (f" {o.pr_url}" if o.pr_url else f" - {o.detail}" if o.detail else ""))
    return 1 if any(o.status == "failed" for o in outcomes) else 0


if __name__ == "__main__":
    sys.exit(main())
