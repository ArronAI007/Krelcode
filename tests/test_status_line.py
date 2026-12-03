from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from krelcode.ui.status_line import (
    DEFAULT_TEMPLATE,
    format_cwd,
    StatusLineOptions,
    StatusLineRenderer,
    read_git_branch,
)


def test_default_status_line_cleans_empty_status_separator():
    renderer = StatusLineRenderer()
    line = renderer.render(
        permission="权限 default",
        status="",
        context="ctx 12k/750k · mem 3",
    )
    assert line == "ctx 12k/750k · mem 3 · 权限 default"


def test_custom_template_supports_runtime_values_and_truncation():
    renderer = StatusLineRenderer(StatusLineOptions(
        template="{provider}/{model} · {branch} · {context} · {status}",
        max_length=24,
    ))
    line = renderer.render(
        provider="deepseek", model="deepseek-chat", branch="main",
        context="ctx 100/200k", status="thinking",
    )
    assert line.startswith("deepseek/deepseek-chat")
    assert line.endswith("…")
    assert len(line) == 24


def test_template_validation_rejects_unknown_fields():
    with pytest.raises(ValueError, match="未知变量"):
        StatusLineRenderer(StatusLineOptions(template="{shell}"))


def test_control_characters_are_removed():
    renderer = StatusLineRenderer(StatusLineOptions(template="{status}"))
    assert "\x00" not in renderer.render(status="ok\x00\nmessage")
    assert renderer.render(status="ok\x00\nmessage") == "ok message"


def test_from_config_disabled_and_branch_lookup(tmp_path):
    options = StatusLineOptions.from_config({"enabled": False})
    assert not options.enabled
    assert StatusLineRenderer(options).render(status="x") == ""
    assert read_git_branch(tmp_path) == ""
    with patch("krelcode.ui.status_line.subprocess.run") as run:
        run.return_value.returncode = 0
        run.return_value.stdout = "feature/status\n"
        assert read_git_branch(tmp_path) == "feature/status"

def test_default_template_shows_cwd_provider_and_model():
    renderer = StatusLineRenderer()
    line = renderer.render(
        cwd="~/Code/Krelcode (main)",
        provider="deepseek",
        model="deepseek-chat",
        context="ctx 12k/750k",
        permission="权限 default",
    )
    assert "~/Code/Krelcode (main)" in line
    assert "deepseek/deepseek-chat" in line
    assert line.startswith("~/Code/Krelcode (main) · deepseek/deepseek-chat")


def test_provider_model_degrades_when_one_side_is_missing():
    renderer = StatusLineRenderer(StatusLineOptions(template="{provider_model}"))
    assert renderer.render(provider="deepseek", model="deepseek-chat") == (
        "deepseek/deepseek-chat")
    assert renderer.render(model="mock-model") == "mock-model"
    assert renderer.render(provider="deepseek") == "deepseek"
    assert renderer.render() == ""


def test_format_cwd_hides_home_and_appends_branch(tmp_path):
    home = tmp_path / "home"
    project = home / "Code" / "Krelcode"
    project.mkdir(parents=True)

    assert format_cwd(project, home) == "~/Code/Krelcode"
    assert format_cwd(home, home) == "~"
    assert format_cwd(project, home, "main") == "~/Code/Krelcode (main)"
    assert format_cwd(tmp_path / "outside", home) == str(tmp_path / "outside")
    assert format_cwd("", home) == ""
    assert format_cwd("", home, "main") == "main"


def test_format_cwd_uses_real_home_when_not_given(monkeypatch):
    monkeypatch.setenv("HOME", "/home/tester")
    assert format_cwd("/home/tester/projects/app") == "~/projects/app"

def test_format_cwd_collapses_deep_paths_and_caps_branch():
    deep = "/Users/arron/work/company/team/project/sub/deep-package"
    text = format_cwd(deep, "/Users/arron")
    assert len(text) <= 40, text
    assert "~/" in text and "deep-package" in text

    # home 之外的绝对路径保持原样（根路径本身携带语义），由行宽兜底截断
    outside = "/srv/data/really/long/enterprise/service/package"
    assert format_cwd(outside, "/Users/arron") == outside

    long_branch = format_cwd("/Users/arron/Code/app", "/Users/arron",
                             "feature/a-very-long-branch-name-here")
    assert long_branch.endswith("…)")

def _presenter(tmp_path, **overrides):
    """Build a TerminalPresenter with just the collaborators render_status reads."""
    from types import SimpleNamespace

    from krelcode.session.state import SessionViewState
    from krelcode.ui.status_line import format_cwd
    from krelcode.ui.terminal_presenter import TerminalPresenter

    presenter = TerminalPresenter.__new__(TerminalPresenter)
    workspace = tmp_path / "Code" / "Krelcode"
    workspace.mkdir(parents=True, exist_ok=True)
    loop = SimpleNamespace(
        history=[],
        services=SimpleNamespace(
            context=SimpleNamespace(manager=None),
            core=SimpleNamespace(llm=SimpleNamespace(
                name="deepseek", model="deepseek-chat")),
        ),
    )
    values = dict(
        controller=SimpleNamespace(
            permission_manager=SimpleNamespace(
                mode=SimpleNamespace(value="default")),
            plan_manager=SimpleNamespace(pending=False),
        ),
        loop=loop,
        runner=None,
        memory_cache=None,
        memory_pending_candidates=0,
        quick_status="",
        tui_mouse=False,
        review_pager=None,
        session_path=None,
        status_renderer=StatusLineRenderer(),
        workspace_root=workspace,
        status_branch="main",
        # tmp_path 作为伪 home，使目录缩略为 ~/Code/Krelcode
        status_cwd=format_cwd(workspace, tmp_path, "main"),
    )
    values.update(overrides)
    for key, value in values.items():
        setattr(presenter, key, value)
    return presenter, SessionViewState()


def test_presenter_status_line_shows_cwd_provider_and_model(tmp_path):
    presenter, view = _presenter(tmp_path)

    line = presenter.render_status(view)

    assert "~/Code/Krelcode (main)" in line
    assert "deepseek/deepseek-chat" in line
    assert line.index("~/Code") < line.index("deepseek/deepseek-chat")


def test_presenter_status_line_degrades_without_provider(tmp_path):
    from types import SimpleNamespace

    presenter, view = _presenter(tmp_path)
    presenter.loop.services.core.llm = SimpleNamespace(
        name="", model="mock-model")

    line = presenter.render_status(view)

    assert "mock-model" in line
    assert "/mock-model" not in line
