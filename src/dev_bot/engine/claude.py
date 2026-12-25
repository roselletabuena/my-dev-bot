from __future__ import annotations

import copy
import subprocess
from collections.abc import Mapping
from pathlib import Path

from .base import EngineResult, Limits, ModelChoice, ModelRouting, parse_last_json, run_cli

_COMMAND_TOOLS = "Bash,PowerShell"
# Publishing is the bot's job. These stop an agent doing it by habit; they are not a security boundary.
_DENIED_COMMANDS = "Bash(git push:*),Bash(gh:*),PowerShell(git push:*),PowerShell(gh:*)"
_READ_TOOLS = "Read,Grep,Glob"


class ClaudeEngine(ModelRouting):
    """Engine wrapping `claude -p` (Claude Code headless).

    Verified on this machine (claude 2.1.314): `-p`, `--output-format json`, `--permission-mode acceptEdits`
    edits files non-interactively using the existing login. The final JSON has `result`, `is_error`,
    `duration_ms`, `total_cost_usd`.

    In a ticket worktree the agent may also run commands (`--allowedTools`). The reviews (Epic review and
    readiness check) are `read_only`: only file-reading tools exist for them, and no MCP servers. Calls in
    empty scratch directories get no command access.
    """

    def __init__(
        self,
        executable: str = "claude",
        permission_mode: str = "acceptEdits",
        max_turns: int = 40,
        max_budget_usd: float = 3.0,
        models: Mapping[str, ModelChoice] | None = None,
    ):
        self.executable = executable
        self.permission_mode = permission_mode
        self.max_turns = max_turns
        self.max_budget_usd = max_budget_usd  # hard per-call cost cap
        self.reads_only = False
        self.set_models(models)

    def read_only(self) -> ClaudeEngine:
        engine = copy.copy(self)
        engine.reads_only = True
        return engine

    def with_limits(self, limits: Limits) -> ClaudeEngine:
        engine = copy.copy(self)
        engine.max_turns, engine.max_budget_usd = limits.max_turns, limits.max_budget_usd
        return engine

    def run(self, workdir: Path, prompt: str, timeout_s: int) -> EngineResult:
        cmd = [
            self.executable,
            "-p",  # prompt is read from stdin (see run_cli)
            "--output-format",
            "json",
            "--permission-mode",
            self.permission_mode,
            "--max-turns",
            str(self.max_turns),
            "--max-budget-usd",
            str(self.max_budget_usd),
            *self.model_args(),
        ]
        if self.reads_only:
            cmd += ["--tools", _READ_TOOLS, "--strict-mcp-config"]
        elif (workdir / ".git").exists():
            cmd += ["--allowedTools", _COMMAND_TOOLS, "--disallowedTools", _DENIED_COMMANDS]
        try:
            proc = run_cli(cmd, workdir, timeout_s, stdin_text=prompt)
        except subprocess.TimeoutExpired:
            return EngineResult(ok=False, error=f"claude exceeded {timeout_s}s")
        except FileNotFoundError:
            return EngineResult(ok=False, error=f"{self.executable!r} not found on PATH")

        data = parse_last_json(proc.stdout) or {}
        ok = proc.returncode == 0 and not data.get("is_error", False)
        return EngineResult(
            ok=ok,
            response=str(data.get("result", "")),
            error=None if ok else (str(data.get("result") or proc.stderr.strip()[-500:]) or f"claude exited {proc.returncode}"),
            duration_s=float(data.get("duration_ms", 0)) / 1000,
            raw=data,
        )
