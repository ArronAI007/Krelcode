"""Step 15 测试：打包元数据、--version、跨平台进程终止、/compact 强制压缩。"""

import asyncio
import os
import signal
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent


# -- 打包元数据 -----------------------------------------------------------------------------

def test_pyproject_metadata():
    with open(ROOT / "pyproject.toml", "rb") as f:
        data = tomllib.load(f)
    project = data["project"]
    assert project["name"] == "krelcode"
    assert project["dependencies"] == []           # 零第三方运行时依赖的承诺
    assert project["requires-python"] == ">=3.11"  # tomllib 需要 3.11+
    syntax_extra = project["optional-dependencies"]["syntax"]
    assert any(item.startswith("tree-sitter>=") for item in syntax_extra)
    assert any(item.startswith("tree-sitter-javascript>=") for item in syntax_extra)
    assert any(item.startswith("tree-sitter-typescript>=") for item in syntax_extra)
    # 控制台入口
    assert project["scripts"]["krelcode"] == "krelcode.scheduling.entrypoints.cli:main"
    # 版本单一来源：src/krelcode/__init__.py 是唯一 owner，pyproject 动态读取。
    import krelcode
    assert "version" not in project
    assert "version" in project["dynamic"]
    dynamic_version = data["tool"]["setuptools"]["dynamic"]["version"]
    assert dynamic_version == {"attr": "krelcode.__version__"}
    assert __import__("re").fullmatch(r"\d+\.\d+\.\d+", krelcode.__version__)


def test_entry_point_callable():
    from krelcode.scheduling.entrypoints.cli import main
    assert callable(main)


def test_ctrl_c_exits_cleanly(monkeypatch):
    import krelcode.app as app

    async def interrupted(_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(app, "async_main", interrupted)
    assert app.main([]) == 130


def test_version_flag(capsys):
    from krelcode.scheduling.bootstrap.composition import build_parser
    parser = build_parser()
    with pytest.raises(SystemExit) as ei:
        parser.parse_args(["--version"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    import krelcode
    assert f"krelcode {krelcode.__version__}" in out


# -- 跨平台进程终止 ----------------------------------------------------------------------------

class FakeProc:
    def __init__(self, pid=4242):
        self.pid = pid
        self.killed = False

    def kill(self):
        self.killed = True


def _posix_platform():
    from krelcode.core.process import ProcessPlatform
    return ProcessPlatform(
        family="posix", system="Linux", shell="sh",
        shell_args=("-c",), shell_dialect="posix")


def _windows_platform():
    from krelcode.core.process import ProcessPlatform
    return ProcessPlatform(
        family="windows", system="Windows", shell="cmd.exe",
        shell_args=("/c",), shell_dialect="cmd")


def test_terminate_posix_uses_killpg(monkeypatch):
    import krelcode.core.process as process_module
    from krelcode.execution.tools.builtin.run_command import _terminate_process_tree
    calls = []
    monkeypatch.setattr(
        process_module, "current_process_platform", _posix_platform)
    monkeypatch.setattr(os, "getpgid", lambda pid: 999)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: calls.append((pgid, sig)))
    proc = FakeProc()
    _terminate_process_tree(proc)
    assert calls == [(999, signal.SIGKILL)]
    assert not proc.killed          # 组击杀成功则不再单独 kill


def test_terminate_posix_killpg_failure_falls_back(monkeypatch):
    import krelcode.core.process as process_module
    from krelcode.execution.tools.builtin.run_command import _terminate_process_tree
    monkeypatch.setattr(
        process_module, "current_process_platform", _posix_platform)
    monkeypatch.setattr(os, "getpgid", lambda pid: 999)
    def boom(pgid, sig):
        raise OSError("not permitted")
    monkeypatch.setattr(os, "killpg", boom)
    proc = FakeProc()
    _terminate_process_tree(proc)
    assert proc.killed              # 组击杀失败 → 杀主进程兜底


def test_terminate_windows_fallback(monkeypatch):
    import krelcode.core.process as process_module
    from krelcode.execution.tools.builtin.run_command import _terminate_process_tree
    monkeypatch.setattr(
        process_module, "current_process_platform", _windows_platform)
    monkeypatch.setattr(
        process_module, "_terminate_windows_tree",
        lambda pid, force=True: False)
    proc = FakeProc()
    _terminate_process_tree(proc)
    assert proc.killed


# -- /compact 强制压缩 ---------------------------------------------------------------------------

def test_force_compress_under_budget():
    from krelcode.decision.agent.context.compression import SUMMARY_PREFIX, ContextManager
    from krelcode.core.messages import Message
    from krelcode.decision.llm.providers.mock import MockProvider

    history = [Message.system("SYS")]
    for i in range(10):
        history.append(Message.user(f"问题{i}"))
        history.append(Message.assistant(f"回答{i}"))

    provider = MockProvider(scripted=["手动压缩产生的摘要"])
    cm = ContextManager(provider, max_tokens=10**9, keep_recent=4)  # 预算极高

    # 非 force：低于预算不压缩
    assert asyncio.run(cm.maybe_compress(history)) is False
    # force（/compact 语义）：立即压缩
    assert asyncio.run(cm.maybe_compress(history, force=True)) is True
    assert len(history) == 1 + 1 + 4
    assert history[1].content.startswith(SUMMARY_PREFIX)
    assert "手动压缩产生的摘要" in history[1].content


def test_parser_help_renders():
    """守护：argparse 会对 help 字符串做 %% 插值，
    字面 % 未转义会在渲染 --help 时抛 ValueError（Step 38 抓到的潜在 bug）。"""
    from krelcode.scheduling.bootstrap.composition import build_parser
    text = build_parser().format_help()
    assert "--context-tokens" in text and "75%" in text
    assert "--output-format" in text and "review" in text


def test_windows_shell_argv_wraps_quoted_executable():
    from krelcode.core.process import ProcessPlatform
    windows = ProcessPlatform(
        family="windows", system="Windows", shell="cmd.exe",
        shell_args=("/c",), shell_dialect="cmd")
    command = '"C:\\Program Files\\Python\\python.exe" -c "print(1)"'
    argv = windows.shell_argv(command)
    assert argv[:2] == ["cmd.exe", "/c"]
    assert argv[2] == f'"{command}"'
