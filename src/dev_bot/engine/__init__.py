from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from .base import CodeEngine, EngineResult, ModelChoice, for_task

if TYPE_CHECKING:  # config imports this package, so a runtime import would be circular
    from ..config import Config


def make_engine(name: str, models: Mapping[str, ModelChoice] | None = None) -> CodeEngine:
    if name == "antigravity":
        from .antigravity import AntigravityEngine

        return AntigravityEngine(models=models)
    if name == "claude":
        from .claude import ClaudeEngine

        return ClaudeEngine(models=models)
    raise ValueError(f"unknown engine {name!r} (expected 'antigravity' or 'claude')")


def engine_from_config(cfg: Config) -> CodeEngine:
    """The configured engine, backed by `fallback_engine` when one is set."""
    engine = make_engine(cfg.engine, cfg.engine_models())
    if not cfg.fallback_engine:
        return engine
    from .fallback import FallbackEngine

    return FallbackEngine(engine, make_engine(cfg.fallback_engine, cfg.fallback_models()))


__all__ = ["CodeEngine", "EngineResult", "ModelChoice", "engine_from_config", "for_task", "make_engine"]
