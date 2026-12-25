from __future__ import annotations

import pytest

from dev_bot.engine import ModelChoice, engine_from_config, for_task
from dev_bot.engine.base import EngineResult, Limits, with_limits
from dev_bot.engine.fallback import FallbackEngine, is_out_of_credits


class _Engine:
    def __init__(self, *results: EngineResult):
        self.results = list(results)
        self.calls = 0

    def run(self, workdir, prompt, timeout_s):
        self.calls += 1
        return self.results.pop(0)


OK = EngineResult(ok=True, response="done")
BROKE = EngineResult(ok=False, error="Your AI credits balance is too low to continue.")


@pytest.mark.parametrize(
    "error",
    [BROKE.error, "credits exhausted", "RESOURCE_EXHAUSTED: quota exceeded", "Claude AI usage limit reached|1765300000"],
)
def test_recognises_out_of_credits(error):
    assert is_out_of_credits(error)


@pytest.mark.parametrize("error", [None, "agy exceeded 900s", "stream was interrupted", "Reached maximum budget ($3)"])
def test_other_failures_are_not_out_of_credits(error):
    assert not is_out_of_credits(error)


def test_switches_when_out_of_credits_and_stays_switched(tmp_path):
    primary, fallback = _Engine(BROKE), _Engine(OK, OK)
    engine = FallbackEngine(primary, fallback)

    assert for_task(engine, "triage").run(tmp_path, "p", 5).ok
    assert for_task(engine, "implement").run(tmp_path, "p", 5).ok
    assert (primary.calls, fallback.calls) == (1, 2)


def test_other_failures_stay_with_the_primary(tmp_path):
    primary, fallback = _Engine(EngineResult(ok=False, error="agy exceeded 5s")), _Engine()

    assert FallbackEngine(primary, fallback).run(tmp_path, "p", 5).error == "agy exceeded 5s"
    assert fallback.calls == 0


def test_each_engine_keeps_its_own_models_and_limits(tmp_path):
    from dev_bot.config import Config

    cfg = Config(
        jira=None,
        repos=[],
        fallback_engine="claude",
        models={"antigravity": {"default": ModelChoice("gem")}, "claude": {"default": ModelChoice("sonnet")}},
    )
    engine = with_limits(for_task(engine_from_config(cfg), "speckit"), Limits(300, 25.0))

    assert (engine.primary.choice.model, engine.fallback.choice.model) == ("gem", "sonnet")
    assert (engine.fallback.max_turns, engine.fallback.max_budget_usd) == (300, 25.0)
