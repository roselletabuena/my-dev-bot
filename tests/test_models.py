from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from dev_bot.config import ConfigError, load_config
from dev_bot.engine import ModelChoice, for_task, make_engine
from dev_bot.engine.base import TASKS

ROOT = Path(__file__).resolve().parents[1]


def _config(tmp_path: Path, extra: str):
    path = tmp_path / "config.toml"
    path.write_text(
        'engine = "claude"\n[jira]\nbase_url = "https://x"\njql = "project = VS"\n'
        '[[repos]]\nname = "o/r"\njira_projects = ["VS"]\n' + extra,
        encoding="utf-8",
    )
    return load_config(path)


def test_example_config_covers_every_task_with_each_engines_own_models():
    cfg = load_config(ROOT / "config.example.toml")
    for engine, prefix in (("antigravity", "gemini-"), ("claude", "claude-")):
        table = cfg.models[engine]
        assert set(table) == {"default", *TASKS}
        assert all(choice.model.startswith(prefix) for choice in table.values())


def test_models_follow_the_selected_engine(tmp_path):
    cfg = _config(tmp_path, '[models.claude]\ndefault = "a"\n[models.antigravity]\ndefault = "b"\n')
    assert cfg.engine_models() == {"default": ModelChoice("a")}
    cfg.engine = "antigravity"
    assert cfg.engine_models() == {"default": ModelChoice("b")}


@pytest.mark.parametrize(
    "extra",
    [
        '[models]\ndefault = "a"\n',
        '[models.other]\ndefault = "a"\n',
        '[models.claude]\nimplment = "a"\n',
        '[models.claude]\nplan = { model = "a", efort = "high" }\n',
        '[models.claude]\nplan = { model = "a", effort = "huge" }\n',
        '[models.claude]\nplan = ""\n',
    ],
)
def test_a_mistake_in_models_is_refused(tmp_path, extra):
    with pytest.raises(ConfigError):
        _config(tmp_path, extra)


@pytest.mark.parametrize("name", ["claude", "antigravity"])
def test_task_model_reaches_the_command_line(name, tmp_path, monkeypatch):
    seen: list[list[str]] = []

    def fake_run_cli(cmd, workdir, timeout_s, stdin_text=None):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout='{"result": "ok"}', stderr="")

    monkeypatch.setattr(f"dev_bot.engine.{name}.run_cli", fake_run_cli)
    engine = make_engine(name, {"default": ModelChoice("base"), "repair": ModelChoice("fixer", "high")})

    for task in ("plan", "repair", "repair_escalated"):
        for_task(engine, task).run(tmp_path, "p", 5)
    engine.run(tmp_path, "p", 5)

    models = [cmd[cmd.index("--model") + 1] for cmd in seen]
    assert models == ["base", "fixer", "fixer", "base"]
    assert ["--effort" in cmd for cmd in seen] == [False, True, True, False]


@pytest.mark.parametrize("name", ["claude", "antigravity"])
def test_without_models_the_cli_default_is_left_alone(name, tmp_path, monkeypatch):
    seen: list[list[str]] = []

    def fake_run_cli(cmd, workdir, timeout_s, stdin_text=None):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout='{"result": "ok"}', stderr="")

    monkeypatch.setattr(f"dev_bot.engine.{name}.run_cli", fake_run_cli)
    for_task(make_engine(name), "implement").run(tmp_path, "p", 5)

    assert "--model" not in seen[0] and "--effort" not in seen[0]
