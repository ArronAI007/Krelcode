"""Step 4 工具单元测试：run_command / grep / glob（tmp 工作区，真实子进程）。"""

import asyncio
import os
import time
from pathlib import Path

import pytest

from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.builtin.glob import GlobTool
from krelcode.execution.tools.builtin.grep import GrepTool
from krelcode.execution.tools.builtin.run_command import RunCommandTool, scrub_environment
from krelcode.core.fsutils import truncate_middle


@pytest.fixture
def ws(tmp_path):
    return ToolContext(workspace_root=tmp_path)


def run(coro):
    return asyncio.run(coro)


# -- run_command -------------------------------------------------------------------

def test_run_command_success_merged_output(ws):
    r = run(RunCommandTool().execute({"command": "echo hello && echo err >&2"}, ws))
    assert not r.is_error
    assert r.data["exit_code"] == 0
    termination = r.data["termination"]
    assert termination["termination"] == "success"
    assert termination["root_pid"] > 0
    assert termination["process_group_id"] > 0
    assert termination["duration_ms"] > 0
    assert termination["oom"] is False
    assert termination["output_truncated"] is False
    assert "hello" in r.content and "err" in r.content  # stdout+stderr 合并


def test_run_command_nonzero_exit_is_error(ws):
    r = run(RunCommandTool().execute({"command": "exit 3"}, ws))
    assert r.is_error and r.data["exit_code"] == 3
    assert r.data["termination"]["termination"] == "nonzero_exit"
    assert r.data["termination"]["oom"] is False
    assert r.content.startswith("exit_code: 3")


def test_run_command_cwd_in_workspace(ws, tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "f.txt").write_text("x", encoding="utf-8")
    r = run(RunCommandTool().execute({"command": "pwd && ls", "cwd": "sub"}, ws))
    assert not r.is_error and "f.txt" in r.content
    assert str((tmp_path / "sub").resolve()) in r.content


def test_run_command_cwd_outside_workspace_rejected(ws):
    r = run(RunCommandTool().execute({"command": "ls", "cwd": ".."}, ws))
    assert r.is_error and "越出工作区" in r.content


def test_run_command_timeout_kills(ws):
    start = time.monotonic()
    r = run(RunCommandTool().execute({"command": "sleep 30", "timeout": 1}, ws))
    elapsed = time.monotonic() - start
    assert r.is_error and r.data["timed_out"] and "超时" in r.content
    termination = r.data["termination"]
    assert termination["termination"] == "timeout"
    assert termination["timed_out"] is True
    assert termination["oom"] is False
    assert termination["process_group_id"] > 0
    assert elapsed < 10  # 确实被及时终止


def test_run_command_timeout_kills_whole_group(ws):
    # 子 shell 再派生 sleep：进程组击杀应连带清理（无孤儿阻塞）
    start = time.monotonic()
    r = run(RunCommandTool().execute(
        {"command": "sh -c 'sleep 30 & sleep 30'", "timeout": 1}, ws))
    assert r.is_error and r.data["timed_out"]
    assert time.monotonic() - start < 10


def test_run_command_output_truncated(ws):
    r = run(RunCommandTool().execute(
        {"command": "python3 -c \"print('y'*100000)\""}, ws))
    assert not r.is_error
    assert "中间截断" in r.content and len(r.content) < 40_000
    assert r.data["termination"]["output_truncated"] is True
    assert r.data["termination"]["output_bytes"] > 30_000


@pytest.mark.skipif(os.name == "nt", reason="POSIX signal semantics")
def test_run_command_records_signal_termination(ws):
    r = run(RunCommandTool().execute(
        {"command": "kill -TERM $$"}, ws))

    assert r.is_error
    assert r.data["exit_code"] == -15
    termination = r.data["termination"]
    assert termination["termination"] == "signal"
    assert termination["signal"] == "SIGTERM"
    assert termination["signal_number"] == 15
    assert termination["oom"] is None


def test_run_command_empty_command(ws):
    r = run(RunCommandTool().execute({"command": "  "}, ws))
    assert r.is_error and "非空" in r.content


def test_truncate_middle_helper():
    assert truncate_middle("abc", 10) == "abc"
    t = truncate_middle("a" * 100 + "M" * 100 + "z" * 100, 60)
    assert "中间截断" in t and t.startswith("aaa") and t.endswith("zzz")


# -- grep ----------------------------------------------------------------------------

@pytest.fixture
def repo(ws, tmp_path):
    (tmp_path / "main.py").write_text(
        "def foo():\n    return 42\n\n\ndef bar():\n    return foo()\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# foo docs\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("foo=secret\n", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "lib.js").write_text("foo\n", encoding="utf-8")
    (tmp_path / "data.bin").write_bytes(b"foo\x00bar")
    return ws


def test_grep_basic(repo):
    r = run(GrepTool().execute({"pattern": "foo"}, repo))
    assert not r.is_error
    assert "main.py:1: def foo():" in r.content
    assert "README.md:1: # foo docs" in r.content
    # 剪枝目录不参与搜索
    assert ".git" not in r.content and "node_modules" not in r.content
    assert r.data["count"] >= 2


def test_grep_include_filter_and_ignore_case(repo):
    r = run(GrepTool().execute({"pattern": "FOO", "include": "*.py", "ignore_case": True}, repo))
    assert "main.py" in r.content and "README.md" not in r.content

    r2 = run(GrepTool().execute({"pattern": "FOO", "include": "*.py"}, repo))
    assert "未找到匹配" in r2.content  # 大小写敏感时无匹配


def test_grep_regex_and_subdir(repo, tmp_path):
    r = run(GrepTool().execute({"pattern": r"return \d+"}, repo))
    assert "main.py:2:     return 42" in r.content

    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "x.py").write_text("needle here\n", encoding="utf-8")
    r2 = run(GrepTool().execute({"pattern": "needle", "path": "pkg"}, repo))
    assert "pkg/x.py:1" in r2.content


def test_grep_invalid_regex(repo):
    r = run(GrepTool().execute({"pattern": "([a-z"}, repo))
    assert r.is_error and "非法正则" in r.content


def test_grep_max_results_truncation(repo, tmp_path):
    (tmp_path / "many.py").write_text("\n".join("hit" for _ in range(50)), encoding="utf-8")
    r = run(GrepTool().execute({"pattern": "hit", "max_results": 10}, repo))
    assert r.data["truncated"] and r.data["count"] == 10
    assert "上限" in r.content


def test_grep_binary_skipped(repo):
    r = run(GrepTool().execute({"pattern": "foo", "include": "*.bin"}, repo))
    assert "未找到匹配" in r.content  # NUL 防呆：不报二进制内容


def test_grep_path_outside_workspace(repo):
    r = run(GrepTool().execute({"pattern": "x", "path": ".."}, repo))
    assert r.is_error and "越出工作区" in r.content


def test_grep_skips_sensitive_files(repo, tmp_path):
    # 非隐藏敏感文件里的关键字不应被 grep 命中（防密钥外泄）
    (tmp_path / "credentials.json").write_text("needle-secret\n", encoding="utf-8")
    (tmp_path / "secrets.yaml").write_text("needle-secret\n", encoding="utf-8")
    (tmp_path / "krelcode.toml").write_text("needle-secret\n", encoding="utf-8")
    (tmp_path / "normal.txt").write_text("needle-secret\n", encoding="utf-8")
    r = run(GrepTool().execute({"pattern": "needle-secret"}, repo))
    assert not r.is_error
    assert "normal.txt" in r.content
    for sensitive in ("credentials.json", "secrets.yaml", "krelcode.toml"):
        assert sensitive not in r.content


def test_grep_skips_hardlinked_files_that_can_escape_workspace(repo, tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-grep-outside.txt"
    outside.write_text("hardlink-needle\n", encoding="utf-8")
    try:
        os.link(outside, tmp_path / "ordinary.txt")
        r = run(GrepTool().execute({"pattern": "hardlink-needle"}, repo))
        assert "未找到匹配" in r.content
        assert "ordinary.txt:" not in r.content
    finally:
        outside.unlink(missing_ok=True)


# -- glob ------------------------------------------------------------------------------

def test_glob_recursive_sorted_by_mtime(ws, tmp_path):
    old = tmp_path / "old.py"; old.write_text("1", encoding="utf-8")
    os.utime(old, (1000, 1000))
    new = tmp_path / "new.py"; new.write_text("2", encoding="utf-8")
    os.utime(new, (2000, 2000))
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "deep.py").write_text("3", encoding="utf-8")
    os.utime(tmp_path / "sub" / "deep.py", (1500, 1500))

    r = run(GlobTool().execute({"pattern": "**/*.py"}, ws))
    assert not r.is_error
    assert r.content.splitlines()[:3] == ["new.py", "sub/deep.py", "old.py"]


def test_glob_skips_pruned_and_hidden(ws, tmp_path):
    (tmp_path / "ok.py").write_text("", encoding="utf-8")
    (tmp_path / ".hidden.py").write_text("", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "dep.py").write_text("", encoding="utf-8")
    r = run(GlobTool().execute({"pattern": "**/*.py"}, ws))
    assert r.content.splitlines() == ["ok.py"]


def test_glob_hides_credential_files(ws, tmp_path):
    (tmp_path / "normal.py").write_text("", encoding="utf-8")
    for name in ("credentials.json", "token.json", "service-account-prod.json"):
        (tmp_path / name).write_text("{}", encoding="utf-8")
    r = run(GlobTool().execute({"pattern": "**/*"}, ws))
    assert r.content.splitlines() == ["normal.py"]


def test_glob_no_match_and_absolute_pattern(ws, tmp_path):
    (tmp_path / "a.txt").write_text("", encoding="utf-8")
    r = run(GlobTool().execute({"pattern": "**/*.rs"}, ws))
    assert "未找到匹配" in r.content
    r2 = run(GlobTool().execute({"pattern": "/etc/passwd"}, ws))
    assert r2.is_error and "相对模式" in r2.content


def test_glob_subdir_base(ws, tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("", encoding="utf-8")
    r = run(GlobTool().execute({"pattern": "test_*.py", "path": "tests"}, ws))
    assert r.content.splitlines() == ["tests/test_x.py"]


def test_run_command_readonly_default_timeout_is_longer():
    from krelcode.execution.tools.builtin.run_command import (
        DEFAULT_TIMEOUT,
        READ_ONLY_DEFAULT_TIMEOUT,
        _clamp_timeout,
    )

    assert READ_ONLY_DEFAULT_TIMEOUT > DEFAULT_TIMEOUT
    assert _clamp_timeout(
        None, command="find . -type f | wc -l") == READ_ONLY_DEFAULT_TIMEOUT
    assert _clamp_timeout(
        None, command="npm install") == DEFAULT_TIMEOUT
    assert _clamp_timeout(
        30, command="find . -type f | wc -l") == 30.0


# -- 敏感环境变量剥离（Step 44） -------------------------------------------------------------

def test_scrub_environment_removes_sensitive_names():
    env = {
        "PATH": "/usr/bin",
        "HOME": "/home",
        "OPENAI_API_KEY": "sk-openai",
        "ANTHROPIC_API_KEY": "sk-anthropic",
        "GEMINI_API_KEY": "sk-gemini",
        "DEEPSEEK_API_KEY": "sk-deepseek",
        "GITHUB_TOKEN": "ghp-xxx",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "AWS_ACCESS_KEY_ID": "AKIA-xxx",
        "DB_PASSWORD": "pw",
        "KEEP": "keep-me",
    }
    out = scrub_environment(env)
    for name in (
        "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY",
        "DEEPSEEK_API_KEY", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY",
        "AWS_ACCESS_KEY_ID", "DB_PASSWORD",
    ):
        assert name not in out
    assert out["PATH"] == "/usr/bin"
    assert out["HOME"] == "/home"
    assert out["KEEP"] == "keep-me"


def test_scrub_environment_extra_names():
    out = scrub_environment(
        {"MY_CUSTOM_VAR": "secret", "KEEP": "keep"},
        extra_names=["MY_CUSTOM_VAR"],
    )
    assert "MY_CUSTOM_VAR" not in out
    assert out["KEEP"] == "keep"


def test_run_command_strips_sensitive_env(ws, monkeypatch):
    monkeypatch.setenv("KRELCODE_TEST_API_KEY", "sk-super-secret-123")
    monkeypatch.setenv("KRELCODE_BENIGN_VAR", "visible")
    r = run(RunCommandTool().execute({"command": "env"}, ws))
    assert not r.is_error
    assert "sk-super-secret-123" not in r.content
    assert "KRELCODE_TEST_API_KEY" not in r.content
    assert "KRELCODE_BENIGN_VAR=visible" in r.content


def test_bounded_text_keeps_head_and_tail_with_real_marker():
    from krelcode.execution.tools.builtin.run_command import MAX_OUTPUT_CHARS, _bounded_text

    head = "a" * MAX_OUTPUT_CHARS
    tail = "z" * MAX_OUTPUT_CHARS
    output, truncated = _bounded_text(head, tail, 10_000_000)

    assert truncated
    assert "中间截断" in output
    assert output.startswith("a")
    assert output.endswith("z")
    assert len(output) < MAX_OUTPUT_CHARS + 100


def test_tool_output_path_sanitizes_provider_call_id():
    from krelcode.decision.agent.turn.tool.tool_support import _safe_call_id

    escaped = _safe_call_id("../../escape", 1)
    assert "/" not in escaped and escaped.endswith("escape")
    assert _safe_call_id("..", 7) == "call7"
    assert _safe_call_id("call/with spaces", 2) == "callwithspaces"


def test_scan_tools_check_abort_before_work(tmp_path):
    from krelcode.contracts.tool import TurnAbortSignal
    from krelcode.execution.tools.builtin.find_refs import FindRefsTool
    from krelcode.execution.tools.builtin.glob import GlobTool

    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    ctx = ToolContext(
        workspace_root=tmp_path,
        sandbox_enabled=False,
        abort=TurnAbortSignal(),
    )
    ctx.abort.cancel("stop")

    with pytest.raises(asyncio.CancelledError):
        run(GlobTool().execute({"pattern": "**/*.py"}, ctx))
    with pytest.raises(asyncio.CancelledError):
        run(FindRefsTool().execute({"symbol": "x"}, ctx))
