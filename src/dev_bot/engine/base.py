from __future__ import annotations

import copy
import json
import logging
import os
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

log = logging.getLogger("dev_bot")

_SECRET_MARKERS = ("TOKEN", "SECRET", "PASSWORD", "API_KEY", "CREDENTIAL")
_SECRET_PREFIXES = ("JIRA_", "GITHUB_", "GH_", "SLACK_")

# Every kind of engine call the bot makes. `[models.<engine>]` in the config picks a model for each.
TASKS = (
    "epic_review", "triage", "routing", "specify", "plan", "tasks", "implement", "bugfix", "speckit",
    "repair", "repair_escalated", "conflicts", "commits", "pr_text",
)
EFFORTS = ("low", "medium", "high", "xhigh", "max")
_TASK_FALLBACK = {"repair_escalated": "repair"}


@dataclass(frozen=True)
class ModelChoice:
    """What to pass to the engine CLI. An empty field leaves that setting to the CLI's own default."""

    model: str = ""
    effort: str = ""


def scrubbed_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Process env without the bot's own credentials, for anything that runs untrusted-influenced code."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(_SECRET_PREFIXES) and not any(m in k.upper() for m in _SECRET_MARKERS)
    }
    env.update(extra or {})
    return env


@dataclass
class EngineResult:
    ok: bool
    response: str = ""
    error: str | None = None
    duration_s: float = 0.0
    raw: dict = field(default_factory=dict)


class CodeEngine(Protocol):
    def run(self, workdir: Path, prompt: str, timeout_s: int) -> EngineResult: ...


class ModelRouting:
    """Per-task model selection for a CLI engine. Without a configured choice nothing is added to the command."""

    models: Mapping[str, ModelChoice]
    choice: ModelChoice

    def set_models(self, models: Mapping[str, ModelChoice] | None) -> None:
        self.models = dict(models or {})
        self.choice = self.models.get("default", ModelChoice())

    def for_task(self, task: str):
        """This engine with the model configured for `task`, else for its fallback task, else the default."""
        names = (task, _TASK_FALLBACK.get(task, ""), "default")
        choice = next((self.models[n] for n in names if n in self.models), ModelChoice())
        engine = copy.copy(self)
        engine.choice = choice
        if self.models:
            log.info("engine call %s: model %s, effort %s", task, choice.model or "(CLI default)", choice.effort or "(CLI default)")
        return engine

    def model_args(self) -> list[str]:
        args = ["--model", self.choice.model] if self.choice.model else []
        return args + (["--effort", self.choice.effort] if self.choice.effort else [])


def for_task(engine: CodeEngine, task: str) -> CodeEngine:
    """The engine to use for `task`. Engines without model routing are returned unchanged."""
    select = getattr(engine, "for_task", None)
    return select(task) if select else engine


@dataclass(frozen=True)
class Limits:
    """Caps for one engine call that needs more room than the engine's defaults."""

    max_turns: int
    max_budget_usd: float


def with_limits(engine: CodeEngine, limits: Limits | None) -> CodeEngine:
    """`engine` capped at `limits`. Engines without such caps are returned unchanged."""
    apply = getattr(engine, "with_limits", None)
    return apply(limits) if limits and apply else engine


def read_only(engine: CodeEngine) -> CodeEngine:
    """`engine` for a review: it may read the checkout, not edit it or run commands.

    An engine that cannot enforce this is returned unchanged, so give a review a checkout that is thrown away.
    """
    apply = getattr(engine, "read_only", None)
    return apply() if apply else engine


def run_cli(
    cmd: list[str], workdir: Path, timeout_s: int, stdin_text: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Run an engine CLI headlessly: scrubbed env, hard wall-clock timeout.

    Pass untrusted text (ticket content) via `stdin_text`, not argv: on Windows, npm shims like
    `claude.cmd` run through cmd.exe, which would interpret characters such as & and % in argv.
    """
    exe = shutil.which(cmd[0])  # resolves .cmd/.exe via PATHEXT; plain "claude" is not found otherwise
    if exe is None:
        raise FileNotFoundError(cmd[0])
    return subprocess.run(
        [exe, *cmd[1:]],
        cwd=workdir,
        env=scrubbed_env(),
        input=stdin_text if stdin_text is not None else "",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout_s,
    )


def parse_last_json(stdout: str) -> dict | None:
    """The CLIs print a final JSON object; tolerate warnings/noise before it."""
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
    return None
