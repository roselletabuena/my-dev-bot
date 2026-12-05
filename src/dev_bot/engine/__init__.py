from __future__ import annotations

from collections.abc import Mapping

from .base import CodeEngine, EngineResult, ModelChoice, for_task


def make_engine(name: str, models: Mapping[str, ModelChoice] | None = None) -> CodeEngine:
    if name == "antigravity":
        from .antigravity import AntigravityEngine

        return AntigravityEngine(models=models)
    if name == "claude":
        from .claude import ClaudeEngine

        return ClaudeEngine(models=models)
    raise ValueError(f"unknown engine {name!r} (expected 'antigravity' or 'claude')")


__all__ = ["CodeEngine", "EngineResult", "ModelChoice", "for_task", "make_engine"]
