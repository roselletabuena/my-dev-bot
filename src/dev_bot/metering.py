"""Record what every engine call cost, for `dev-bot metrics`.

`metered` wraps the configured engine, so each call is saved with the task it did and the ticket it was
made for. The ticket comes from `tracking`, which whatever works on a ticket holds open around that work.
"""

from __future__ import annotations

import copy
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from .engine.base import CodeEngine, EngineResult, Limits, for_task, read_only, with_limits
from .engine.fallback import FallbackEngine
from .state import State

log = logging.getLogger("dev_bot")

_current: ContextVar[tuple[str, float] | None] = ContextVar("dev_bot_ticket", default=None)  # (key, started)


@contextmanager
def tracking(ticket: str) -> Iterator[None]:
    """Attribute the engine calls made inside this block to `ticket`, and time the work on it."""
    previous = _current.set((ticket, time.monotonic()))
    try:
        yield
    finally:
        _current.reset(previous)


def elapsed() -> float | None:
    """Seconds since the surrounding `tracking` block started, or None outside one."""
    current = _current.get()
    return time.monotonic() - current[1] if current else None


@dataclass
class Usage:
    """What an engine reported for one call. None means it did not say, which is not the same as zero."""

    model: str = ""
    cost_usd: float | None = None
    turns: int | None = None
    input_tokens: int | None = None  # includes cached input
    output_tokens: int | None = None


def usage_of(raw: dict) -> Usage:
    """Read the final JSON of either CLI. Only `claude` reports a cost."""
    per_model = raw.get("modelUsage") or {}
    if per_model:  # claude: covers subagents too, which the top-level `usage` leaves out
        model = max(per_model, key=lambda name: per_model[name].get("costUSD") or 0)
        fields = ("inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")
        input_tokens = sum(m.get(f) or 0 for m in per_model.values() for f in fields)
        output_tokens = sum(m.get("outputTokens") or 0 for m in per_model.values())
    else:
        model = ""
        usage = raw.get("usage") or {}
        input_tokens, output_tokens = usage.get("input_tokens"), usage.get("output_tokens")
    return Usage(model, raw.get("total_cost_usd"), raw.get("num_turns"), input_tokens, output_tokens)


class MeteredEngine:
    """An engine whose every call is saved to `state`."""

    def __init__(self, engine: CodeEngine, state: State):
        self.engine = engine
        self.state = state
        self.task = ""
        self.label = type(engine).__name__

    def for_task(self, task: str) -> MeteredEngine:
        metered_engine = copy.copy(self)
        metered_engine.engine, metered_engine.task = for_task(self.engine, task), task
        return metered_engine

    def with_limits(self, limits: Limits) -> MeteredEngine:
        metered_engine = copy.copy(self)
        metered_engine.engine = with_limits(self.engine, limits)
        return metered_engine

    def read_only(self) -> MeteredEngine:
        metered_engine = copy.copy(self)
        metered_engine.engine = read_only(self.engine)
        return metered_engine

    def run(self, workdir: Path, prompt: str, timeout_s: int) -> EngineResult:
        started = time.monotonic()
        result = self.engine.run(workdir, prompt, timeout_s)
        try:
            self._record(result, time.monotonic() - started)
        except Exception:  # losing a metric must never lose the work the call did
            log.warning("could not record the metrics of an engine call", exc_info=True)
        return result

    def _record(self, result: EngineResult, wall_s: float) -> None:
        usage, choice, current = usage_of(result.raw), getattr(self.engine, "choice", None), _current.get()
        self.state.record_call(
            ticket=current[0] if current else "",
            task=self.task,
            engine=self.label.removesuffix("Engine").lower(),
            model=usage.model or (choice.model if choice else ""),
            effort=choice.effort if choice else "",
            ok=result.ok,
            error=(result.error or "")[:500],
            duration_s=wall_s,  # measured here: a call that timed out reports nothing itself
            cost_usd=usage.cost_usd,
            turns=usage.turns,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
        )


def metered(engine: CodeEngine, state: State) -> CodeEngine:
    """`engine` with its calls recorded. With a fallback, each of the two engines is recorded as itself."""
    if isinstance(engine, FallbackEngine):
        return FallbackEngine(MeteredEngine(engine.primary, state), MeteredEngine(engine.fallback, state))
    return MeteredEngine(engine, state)
