"""Hand engine calls to a second engine once the first has run out of credits."""

from __future__ import annotations

import copy
import logging
import re
from pathlib import Path

from .base import CodeEngine, EngineResult, Limits, for_task, read_only, with_limits

log = logging.getLogger("dev_bot")

# Wordings that mean "this account cannot take more calls for now". Anything else (a timeout, a failed
# edit, a per-call budget cap) stays with the engine that reported it.
_OUT_OF_CREDITS = re.compile(
    r"credits? balance is too low"
    r"|(out of|insufficient|not enough) (\w+ )?credits"
    r"|credits? (are |is )?(exhausted|depleted)"
    r"|quota (has been )?(exceeded|exhausted|reached)"
    r"|exceeded your (\w+ )?quota"
    r"|resource[_ ](has been )?exhausted"
    r"|usage limit reached"
    r"|(hit|reached) your (\w+ )?(usage )?limit",
    re.IGNORECASE,
)


def is_out_of_credits(error: str | None) -> bool:
    return bool(error and _OUT_OF_CREDITS.search(error))


class FallbackEngine:
    """`primary` until it reports that it is out of credits, then `fallback` for the rest of the run.

    Each engine keeps its own per-task models. The next run of the bot starts with `primary` again.
    """

    def __init__(self, primary: CodeEngine, fallback: CodeEngine):
        self.primary = primary
        self.fallback = fallback
        self._switched = [False]  # a list, so every for_task/with_limits copy sees the switch

    def for_task(self, task: str) -> FallbackEngine:
        engine = copy.copy(self)
        engine.primary, engine.fallback = for_task(self.primary, task), for_task(self.fallback, task)
        return engine

    def with_limits(self, limits: Limits) -> FallbackEngine:
        engine = copy.copy(self)
        engine.primary, engine.fallback = with_limits(self.primary, limits), with_limits(self.fallback, limits)
        return engine

    def read_only(self) -> FallbackEngine:
        engine = copy.copy(self)
        engine.primary, engine.fallback = read_only(self.primary), read_only(self.fallback)
        return engine

    def run(self, workdir: Path, prompt: str, timeout_s: int) -> EngineResult:
        if not self._switched[0]:
            result = self.primary.run(workdir, prompt, timeout_s)
            if result.ok or not is_out_of_credits(result.error):
                return result
            self._switched[0] = True
            log.warning(
                "%s is out of credits (%s); using %s for the rest of this run",
                getattr(self.primary, "label", type(self.primary).__name__),
                result.error,
                getattr(self.fallback, "label", type(self.fallback).__name__),
            )
        # The same worktree: whatever the first engine had already edited is still there.
        return self.fallback.run(workdir, prompt, timeout_s)
