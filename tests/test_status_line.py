from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from krelcode.interfaces.ui.status_line import DEFAULT_TEMPLATE, format_cwd, format_reasoning, git_branch_state, StatusLineOptions, StatusLineRenderer, read_git_branch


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
    with patch("krelcode.interfaces.ui.status_line.subprocess.run") as run:
        run.return_value.returncode = 0
        run.return_value.stdout = "feature/status\n"
        assert read_git_branch(tmp_path) == "feature/status"

def test_default_template_shows_cwd_provider_and_model():
    renderer = StatusLineRenderer()
    line = renderer.render(
        cwd="~/Code/Krelcode(main)",
        provider="deepseek",
        model="deepseek-chat",
        context="ctx 12k/750k",
        permission="权限 default",
    )
    assert line.startswith("~/Code/Krelcode(main) · ctx 12k/750k")
    # 模型属于右侧块（无宽度时退化为追加在末尾）
    assert line.endswith("deepseek/deepseek-chat")


def test_right_block_is_right_aligned_with_width():
    renderer = StatusLineRenderer()
    line = renderer.render(
        cwd="~/Code/Krelcode(main)", provider="deepseek",
        model="deepseek-chat", context="ctx 12k/750k",
        permission="权限 default", thinking="推理", width=100,
    )
    assert len(line) <= 100
    assert line.endswith("deepseek/deepseek-chat ● 推理")
    assert line.startswith("~/Code/Krelcode(main)")
    # 中间是纯空格填充（左块与右块之间）
    left, _, right = line.partition("deepseek/deepseek-chat")
    assert left.rstrip().endswith("权限 default")
    assert right.startswith(" ● 推理")


def test_right_block_drops_empty_thinking_marker():
    renderer = StatusLineRenderer()
    line = renderer.render(cwd="~/x", provider="openai", model="m", width=40)
    assert line.endswith("openai/m")
    assert "●" not in line


def test_branch_is_appended_to_cwd():
    assert format_cwd("/tmp/project", home="/tmp", branch="main") == (
        "~/project(main)")
    assert format_cwd("~/Code/x", home="/Users/arron", branch="feat/x") == (
        "~/Code/x(feat/x)")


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
    assert format_cwd(project, home, "main") == "~/Code/Krelcode(main)"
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

    from krelcode.state.session.state import SessionViewState
    from krelcode.interfaces.ui.status_line import format_cwd
    from krelcode.interfaces.ui.terminal_presenter import TerminalPresenter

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

    assert "~/Code/Krelcode(main)" in line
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


def test_legacy_template_with_provider_model_has_no_right_block():
    """旧配置在左块里写了 provider_model 时，右侧块必须留空（不重复）。"""
    renderer = StatusLineRenderer(StatusLineOptions(
        template="{cwd} · {provider_model}"))
    line = renderer.render(
        cwd="~/x(main)", provider="openai", model="m", width=60)
    assert line.count("openai/m") == 1


def test_right_template_can_be_disabled():
    renderer = StatusLineRenderer(StatusLineOptions(right_template=""))
    line = renderer.render(
        cwd="~/x(main)", provider="openai", model="m", width=60)
    assert line == "~/x(main)"


def test_format_reasoning_reports_the_effort_value():
    assert format_reasoning("high") == "推理 高"
    assert format_reasoning("medium") == "推理 中"
    assert format_reasoning("minimal") == "推理 最低"
    assert format_reasoning("xhigh") == "推理 极高"
    # 未知取值原样显示，便于排查配置写错
    assert format_reasoning("turbo") == "推理 turbo"
    # 只有预算时给出预算值
    assert format_reasoning(budget=8192) == "推理 8.2k tok"
    assert format_reasoning("low", 4096) == "推理 低 · 4.1k tok"
    # 都没有时也不再是光秃秃的"推理"
    assert format_reasoning() == "推理 默认"


def test_cwd_keeps_the_branch_shape_without_a_repository():
    assert format_cwd(
        "/tmp/project", home="/tmp", branch_placeholder="无仓库") == (
        "~/project(无仓库)")
    # 有分支时占位符不生效
    assert format_cwd(
        "/tmp/project", home="/tmp", branch="main",
        branch_placeholder="无仓库") == "~/project(main)"


def test_git_branch_state_reports_repo_detached_and_plain_dirs(tmp_path):
    import subprocess

    plain = tmp_path / "plain"
    plain.mkdir()
    assert git_branch_state(plain) == ("", "no-git")

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-q", "--allow-empty", "-m", "init"],
        check=True,
    )
    assert git_branch_state(repo) == ("main", "repo")

    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "--detach"], check=True)
    assert git_branch_state(repo) == ("", "detached")


def test_model_block_is_right_aligned_when_width_is_known():
    renderer = StatusLineRenderer()
    line = renderer.render(
        cwd="~/x", context="ctx 1k/2k", permission="权限 default",
        provider="openai", model="deepseek-flash", thinking="推理 高",
        width=80,
    )
    assert line.endswith("openai/deepseek-flash ● 推理 高")
    assert "ctx 1k/2k" in line
    # 中间用空格撑开：模型块贴在右边缘
    assert line.index("openai") > line.index("ctx")
    assert len(line) <= 80


def test_long_left_block_is_truncated_so_the_model_stays_right_aligned():
    renderer = StatusLineRenderer()
    line = renderer.render(
        cwd="~/Desktop/Test(无仓库)",
        context="ctx 2.1k/750.0k · mem 0+2",
        permission="权限 default",
        provider="openai", model="deepseek-flash", thinking="推理 高",
        width=60, two_space_prefix=True,
    )
    assert line.endswith("openai/deepseek-flash ● 推理 高")
    assert "…" in line
    assert len(line) <= 58


def test_narrow_terminal_degrades_right_block_instead_of_dropping_it():
    """窄终端：先丢 thinking，再截断模型名，但整行绝不超过宽度。

    旧实现放不下时把左右块拼成超长行，最后被 dock 截掉 —— 用户看到的是
    "模型名突然消失"，而状态行其实白算了一遍。
    """
    from krelcode.interfaces.ui.status_line import _display_width

    renderer = StatusLineRenderer()
    common = dict(
        status="streaming · 12.3s",
        cwd="~/Desktop/ArronAI007/Krelcode(statline-fix)",
        context="ctx 12.4k/128k · mem 38", permission="权限 default",
        provider="deepseek", model="deepseek-chat-v3", thinking="推理 高",
        two_space_prefix=True,
    )
    for width in (120, 80, 60, 48, 40, 34, 30, 24, 16):
        line = renderer.render(width=width, **common)
        assert _display_width(line) <= width, (width, line)

    # 40 列：thinking 丢弃，模型名保留（降级而不是消失）
    line = renderer.render(width=40, **common)
    assert "deepseek/deepseek-chat-v3" in line
    assert "推理" not in line
    # 34 列：模型名允许被截断，但仍在行内
    line = renderer.render(width=34, **common)
    assert "deepseek" in line
    assert "…" in line


def test_max_length_caps_the_whole_row_even_with_right_block():
    renderer = StatusLineRenderer(StatusLineOptions(max_length=30))
    line = renderer.render(
        status="x" * 10, cwd="~/a", provider="openai", model="gpt-5",
        width=120, two_space_prefix=True)
    assert len(line) <= 30, line
    assert "openai/gpt-5" in line


def test_format_cwd_measures_columns_for_wide_characters():
    """CJK 目录名按 2 列计算，不能只看字符数。"""
    from krelcode.interfaces.ui.status_line import _display_width

    text = format_cwd("/Users/arron/项目/子目录名称很长的项目/另一个很长的目录名",
                      "/Users/arron", max_chars=24)
    assert _display_width(text) <= 24, text
    assert text.startswith("~/")
