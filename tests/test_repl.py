"""Step 22c 测试：REPL 全命令自动化（input_fn 注入，零真实终端）。

此前 REPL 命令只靠人工演示验证；这里把每个 /command 都固化为回归测试。
"""

import asyncio
import json
import time
from pathlib import Path

import pytest

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.usage import UsageTracker
from krelcode.core.messages import Message, ToolCall
from krelcode.core.errors import LLMError
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.policy import AllowAllPolicy, SandboxPolicy
from krelcode.state.session.checkpoint import CheckpointManager
from krelcode.core.codec import history_to_dicts
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.builtin.read_file import ReadFileTool
from krelcode.execution.tools.registry import ToolRegistry
from krelcode.interfaces.ui.approval import ApprovalBroker
from krelcode.interfaces.ui.repl import ReplControl, TerminalSubmission, run_repl


class ScriptedInput:
    """按脚本供行，耗尽后 EOF（等价于用户 Ctrl-D）。

    每行前 sleep 让出事件循环：保证「瞬时 run 任务」在下一行到达前完成，
    消除 reader 预读与状态机的时序竞态（测试确定性）。
    """

    def __init__(self, lines, delay=0.01):
        self.lines = list(lines)
        self.delay = delay

    async def __call__(self, prompt):
        if not self.lines:
            raise EOFError
        await asyncio.sleep(self.delay)
        return self.lines.pop(0)


def make_loop(tmp_path, scripted=None, fallback="[fallback]", **provider_kw):
    llm = MockProvider(scripted=scripted or [], fallback=fallback, **provider_kw)
    return AgentLoop(
        llm=llm, registry=ToolRegistry([ReadFileTool()]),
        tool_context=ToolContext(workspace_root=tmp_path),
        policy=AllowAllPolicy(), system_prompt="SYS",
    )


def drive(loop, lines, **kw):
    return asyncio.run(run_repl(loop, input_fn=ScriptedInput(lines), **kw))


# -- 基础流 ---------------------------------------------------------------------------

def test_exit_command_and_eof(tmp_path):
    loop = make_loop(tmp_path)
    assert drive(loop, ["/exit"]) == 0
    assert drive(loop, []) == 0                     # EOF 同样干净退出


def test_help_and_tools(tmp_path, capsys):
    loop = make_loop(tmp_path)
    drive(loop, ["/help", "/tools", "/exit"])
    out = capsys.readouterr().out
    assert "可用命令" in out and "/export" in out
    assert "read_file:" in out


def test_version_command_is_local_and_does_not_call_model(tmp_path, capsys):
    from krelcode import __version__

    loop = make_loop(tmp_path, scripted=["MODEL SHOULD NOT RUN"])
    drive(loop, ["/version", "/exit"])
    out = capsys.readouterr().out
    assert f"krelcode {__version__}" in out
    assert "MODEL SHOULD NOT RUN" not in out
    assert loop.llm.calls == []


def test_queue_command_shows_empty_queue_when_idle(tmp_path, capsys):
    loop = make_loop(tmp_path)
    drive(loop, ["/queue", "/exit"])
    out = capsys.readouterr().out
    assert "下一条消息队列为空" in out


def test_repl_persists_redacted_input_history(tmp_path):
    from krelcode.interfaces.ui.editor import InputHistory

    class Redactor:
        def redact(self, text):
            return text.replace("secret-token", "***")

    path = tmp_path / "history.jsonl"
    loop = make_loop(tmp_path, scripted=["收到"])
    drive(
        loop,
        ["请检查 secret-token", "/exit"],
        history_path=path,
        persist_history=True,
        redactor=Redactor(),
    )
    assert InputHistory(path=path).entries == ("请检查 ***",)


def test_plain_message_streamed_reply(tmp_path, capsys):
    loop = make_loop(tmp_path, scripted=["你好回复"])
    drive(loop, ["hi", "/exit"])
    out = capsys.readouterr().out
    assert "⏺ 你好回复" in out
    assert loop.history[1] == Message.user("hi")


def test_tool_output_command_lists_and_expands_numbered_result(tmp_path, capsys):
    provider = MockProvider(scripted=[
        Message.assistant(tool_calls=[ToolCall("c1", "echo", {"m": "x"})]),
        "完成",
    ])
    loop = make_loop_with(tmp_path, provider)
    lines = ["执行", "/tool-output", "/tool-output 1", "/exit"]

    async def input_fn(prompt):
        line = lines.pop(0)
        if line == "/tool-output":
            for _ in range(200):
                if (
                    loop.history
                    and loop.history[-1].role == "assistant"
                    and loop.history[-1].content == "完成"
                ):
                    break
                await asyncio.sleep(0.01)
            else:
                raise AssertionError("首轮工具执行未在 /tool-output 前完成")
        return line

    asyncio.run(run_repl(loop, input_fn=input_fn))
    out = capsys.readouterr().out
    assert "内联 1 行 · 完整内容 /tool-output 1 展开" in out
    assert "工具输出列表（默认折叠）" in out
    assert "#1 echo" in out
    assert "Tool output #1" in out
    assert "echo: x" in out


def test_exception_path_prints_error(tmp_path, capsys):
    class BoomProvider(MockProvider):
        async def stream(self, messages, tools=None):
            raise LLMError("服务不可用")
            yield  # pragma: no cover

    loop = AgentLoop(
        llm=BoomProvider(), registry=ToolRegistry(),
        tool_context=ToolContext(workspace_root=tmp_path),
        policy=AllowAllPolicy(), system_prompt="SYS",
    )
    rc = drive(loop, ["x", "/exit"])
    assert rc == 0                                   # REPL 不因单轮失败退出
    assert "错误：LLMError" in capsys.readouterr().out


# -- @文件引用 ---------------------------------------------------------------------------

def test_at_file_expansion_end_to_end(tmp_path, capsys):
    (tmp_path / "a.txt").write_text("文件内容A", encoding="utf-8")
    loop = make_loop(tmp_path, scripted=["ok"])
    drive(loop, ["解释 @a.txt", "/exit"])
    out = capsys.readouterr().out
    assert "[@] @a.txt: 已注入 a.txt" in out
    user_msg = loop.history[1].content
    assert '<attached_file path="a.txt">' in user_msg and "文件内容A" in user_msg


# -- 历史 / 重置 / 用量 ---------------------------------------------------------------------

def test_history_reset_compact_cost(tmp_path, capsys):
    loop = make_loop(tmp_path, scripted=["r1"],
                     usage={"input_tokens": 2, "output_tokens": 3, "total_tokens": 5})
    usage = UsageTracker()
    usage.attach(loop.bus)
    drive(loop, ["hi", "/history", "/cost", "/compact", "/reset", "/exit"], usage=usage)
    out = capsys.readouterr().out
    assert "[user] hi" in out                        # /history
    assert "[cost]" in out and "1 次" in out          # /cost
    assert "上下文压缩未启用" in out                     # /compact（无 manager）
    assert "（历史已清空）" in out                       # /reset
    assert len(loop.history) == 1


# -- 未启用组件的提示 -------------------------------------------------------------------------

def test_disabled_components_messages(tmp_path, capsys):
    loop = make_loop(tmp_path)
    drive(loop, ["/session", "/agents", "/mcp", "/undo", "/exit"])
    out = capsys.readouterr().out
    assert "未启用" in out            # /session /undo
    assert "子代理未启用" in out       # /agents
    assert "MCP 未启用" in out        # /mcp


# -- 会话列表 / 切换 / 导出 ---------------------------------------------------------------------

def write_session_file(directory: Path, name: str, first_input: str, history):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    lines = [
        json.dumps({"type": "user_input", "ts": time.time(), "content": first_input},
                   ensure_ascii=False),
        json.dumps({"type": "run_finished", "ts": time.time()}),
        json.dumps({"type": "history", "ts": time.time(),
                    "messages": history_to_dicts(history)}, ensure_ascii=False),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_sessions_list_and_resume(tmp_path, capsys):
    sessions = tmp_path / ".krelcode" / "sessions"
    write_session_file(sessions, "s1.jsonl", "旧问题",
                       [Message.user("旧问题"), Message.assistant("旧回复")])
    loop = make_loop(tmp_path)
    drive(loop, ["/sessions", "/resume 1", "/history", "/resume 99", "/exit"],
          sessions_dir=sessions)
    out = capsys.readouterr().out
    assert "[1]" in out and "旧问题" in out             # /sessions 列表
    assert "已恢复会话" in out                           # /resume 1
    assert "[user] 旧问题" in out                        # 切换后的历史
    assert "找不到会话: 99" in out                       # 非法序号
    assert loop.history[1].content == "旧问题"


def test_export_command(tmp_path, capsys):
    loop = make_loop(tmp_path, scripted=["r1"])
    drive(loop, ["hi", "/export", "/exit"])
    out = capsys.readouterr().out
    assert "[export] 已导出" in out
    exports = list((tmp_path / ".krelcode" / "exports").glob("session-*.md"))
    assert len(exports) == 1
    content = exports[0].read_text(encoding="utf-8")
    assert "## 👤 User" in content and "hi" in content


def test_export_explicit_path(tmp_path, capsys):
    loop = make_loop(tmp_path, scripted=["r1"])
    target = tmp_path / "my_export.md"
    drive(loop, ["hi", f"/export {target}", "/exit"])
    assert target.is_file() and "# Krelcode 会话" in target.read_text(encoding="utf-8")


# -- /undo 与检查点集成 ----------------------------------------------------------------------------

def test_undo_command_restores_file(tmp_path, capsys):
    (tmp_path / "a.txt").write_text("原始", encoding="utf-8")
    mgr = CheckpointManager(tmp_path)
    mgr.begin_group("上一轮")
    mgr.snapshot("a.txt")
    (tmp_path / "a.txt").write_text("改坏", encoding="utf-8")
    mgr.close_group()

    loop = make_loop(tmp_path)
    drive(loop, ["/undo", "/undo list", "/exit"], checkpoints=mgr)
    out = capsys.readouterr().out
    assert "[undo] 已回滚上一轮" in out and "a.txt" in out
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "原始"
    assert "无可回滚的检查点" in out      # /undo list 此时已空


# -- /context 统计与刷新（Step 25）-------------------------------------------------------------------

def test_context_stats_and_refresh(tmp_path, capsys):
    from types import SimpleNamespace
    from krelcode.decision.agent.context.attachments import ContextAttachmentKind, attachment_id

    (tmp_path / "proj.py").write_text("x = 1", encoding="utf-8")
    loop = make_loop(tmp_path, scripted=["r1"])
    loop.workspace_context = SimpleNamespace(
        summary_lines=lambda: ["预算 12/512 tokens · 来源 1 个", "tree: 12 tokens"])
    drive(loop, ["/context", "/context refresh", "/exit"])
    out = capsys.readouterr().out
    assert "[context] 历史" in out and "tokens" in out          # 统计
    assert "来源 1 个" in out                                    # bundle 摘要
    assert "已刷新" in out                                        # refresh
    system_msg = loop.history[0]
    assert system_msg.role == "system"
    environment = loop.context_attachments.get(attachment_id(
        ContextAttachmentKind.ENVIRONMENT_SNAPSHOT))
    assert environment is not None
    assert "proj.py" in environment.content


# -- 运行中 steering / stop（Step 26）----------------------------------------------------------------

class TimedInput:
    """每行带独立延迟（秒），精确控制"运行中输入"的时机。"""

    def __init__(self, items):
        self.items = list(items)   # [(text, delay_before)]

    async def __call__(self, prompt):
        if not self.items:
            raise EOFError
        text, delay = self.items.pop(0)
        if delay:
            await asyncio.sleep(delay)
        return text


class SlowToolProvider:
    """第一次调用睡 delay 秒后返回 echo tool_call；之后回 final。无状态判定。"""
    name = "slow-tool"
    model = "m"

    def __init__(self, delay=0.25, final="已完成"):
        self.delay = delay
        self.final = final
        self.calls = 0

    async def stream(self, messages, tools=None):
        from krelcode.decision.llm.base import StreamFinished
        self.calls += 1
        n_assistant = sum(1 for m in messages if m.role == "assistant")
        if n_assistant == 0:
            await asyncio.sleep(self.delay)
            msg = Message.assistant(
                tool_calls=[ToolCall("c1", "echo", {"m": "x"})])
        else:
            msg = Message.assistant(self.final)
        yield StreamFinished(message=msg, finish_reason="stop", usage={})


class EchoTool:
    name = "echo"
    description = "echo"
    parameters = {"type": "object", "properties": {"m": {"type": "string"}}}

    async def execute(self, args, ctx):
        from krelcode.contracts.tool import ToolResult
        return ToolResult(content=f"echo: {args.get('m')}")


def make_loop_with(tmp_path, provider, tools=None):
    return AgentLoop(
        llm=provider,
        registry=ToolRegistry(tools if tools is not None else [EchoTool(), ReadFileTool()]),
        tool_context=ToolContext(workspace_root=tmp_path),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )


def test_steering_injected_while_running(tmp_path, capsys):
    loop = make_loop_with(tmp_path, SlowToolProvider(delay=0.25))
    inp = TimedInput([
        ("跑个任务", 0),
        ("顺便注意拼写", 0.05),   # 运行中输入 → steering
        ("/exit", 0.6),           # 等任务完成后退出
    ])
    rc = asyncio.run(run_repl(loop, input_fn=inp))
    out = capsys.readouterr().out
    assert rc == 0
    assert "插话已排队" in out
    assert "⎿ 插话已注入: 顺便注意拼写" in out     # 渲染器确认注入
    assert "⏺ 已完成" in out
    # 注入点在 tool 结果之后（合法交替位），带前缀
    steer = [m for m in loop.history
             if m.role == "user" and "[用户插话]" in (m.content or "")]
    assert len(steer) == 1 and steer[0].content == "[用户插话] 顺便注意拼写"


def test_stop_cancels_running_task(tmp_path, capsys):
    loop = make_loop_with(tmp_path, SlowToolProvider(delay=5))   # 长任务
    inp = TimedInput([("慢任务", 0), ("/stop", 0.1), ("/exit", 0.05)])
    rc = asyncio.run(run_repl(loop, input_fn=inp))
    out = capsys.readouterr().out
    assert rc == 0
    assert "⎿ 已中止" in out
    # 历史被修复：未答完的 user 消息后补了中止说明
    assert loop.history[-1].role == "assistant"
    assert loop.history[-1].content == "[已被用户中止]"


def test_thinking_can_expand_while_run_in_progress(tmp_path, capsys):
    class SlowThinkingProvider:
        name = "slow-thinking"
        model = "m"

        async def stream(self, messages, tools=None):
            from krelcode.decision.llm.base import StreamFinished, TextDelta, ThinkingDelta
            yield ThinkingDelta("# 分析\n\n- 先检查缓存")
            await asyncio.sleep(0.2)
            yield TextDelta("最终回答")
            yield StreamFinished(
                message=Message.assistant("最终回答"),
                finish_reason="stop", usage={})

    loop = make_loop_with(tmp_path, SlowThinkingProvider())
    inp = TimedInput([
        ("任务", 0),
        ("/thinking", 0.05),      # thinking 已生成，任务仍在运行
        ("/exit", 0.3),
    ])
    rc = asyncio.run(run_repl(loop, input_fn=inp))
    out = capsys.readouterr().out
    assert rc == 0
    assert "✻ Thinking" in out
    assert "▌ 分析" in out
    assert "• 先检查缓存" in out
    assert "任务运行中" not in out


def test_tool_output_can_expand_while_run_in_progress(tmp_path, capsys):
    class ToolThenWaitProvider:
        name = "tool-wait"
        model = "m"

        def __init__(self):
            self.calls = 0

        async def stream(self, messages, tools=None):
            from krelcode.decision.llm.base import StreamFinished
            self.calls += 1
            if self.calls == 1:
                msg = Message.assistant(tool_calls=[ToolCall("c1", "echo", {"m": "x"})])
            else:
                await asyncio.sleep(0.3)
                msg = Message.assistant("最终回答")
            yield StreamFinished(message=msg, finish_reason="stop", usage={})

    loop = make_loop_with(tmp_path, ToolThenWaitProvider())
    state = {"task_sent": False, "expanded": False}

    async def input_fn(prompt):
        if not state["task_sent"]:
            state["task_sent"] = True
            return "任务"
        if not state["expanded"]:
            for _ in range(300):
                if any(
                    message.role == "tool"
                    and message.tool_call_id == "c1"
                    for message in loop.history
                ):
                    break
                await asyncio.sleep(0.01)
            else:
                raise AssertionError("工具结果未在最终回答前写入历史")
            state["expanded"] = True
            return "/tool-output 1"
        await asyncio.sleep(0.35)
        return "/exit"

    rc = asyncio.run(run_repl(loop, input_fn=input_fn))
    out = capsys.readouterr().out
    assert rc == 0
    assert "Tool output #1" in out
    assert "│ echo: x" in out


def test_slash_command_while_running_shows_hint(tmp_path, capsys):
    loop = make_loop_with(tmp_path, SlowToolProvider(delay=0.3))
    inp = TimedInput([("任务", 0), ("/help", 0.05), ("/stop", 0.1), ("/exit", 0.05)])
    rc = asyncio.run(run_repl(loop, input_fn=inp))
    out = capsys.readouterr().out
    assert rc == 0
    assert "任务运行中" in out


def test_stop_when_idle(tmp_path, capsys):
    loop = make_loop_with(tmp_path, SlowToolProvider())
    drive(loop, ["/stop", "/exit"])
    assert "当前没有运行中的任务" in capsys.readouterr().out


def test_ctrl_c_interrupts_running_turn_without_exiting(tmp_path, capsys):
    loop = make_loop_with(tmp_path, SlowToolProvider(delay=5))
    inp = TimedInput([
        ("慢任务", 0),
        (ReplControl.INTERRUPT, 0.1),
        ("/exit", 0.05),
    ])
    rc = asyncio.run(run_repl(loop, input_fn=inp))
    out = capsys.readouterr().out
    assert rc == 0
    assert "⎿ 已中止" in out
    assert loop.history[-1].role == "assistant"
    assert loop.history[-1].content == "[已被用户中止]"


def test_ctrl_c_when_idle_clears_input_and_continues(tmp_path, capsys):
    loop = make_loop_with(tmp_path, MockProvider(scripted=["不会出现"]))
    rc = drive(loop, [ReplControl.INTERRUPT, "/exit"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "错误" not in out
    assert loop.history == [Message.system("SYS")]


def test_alt_enter_queues_next_prompt_and_runs_after_current_turn(tmp_path, capsys):
    class TwoTurnProvider:
        name = "two-turn"
        model = "m"

        def __init__(self):
            self.calls = 0

        async def stream(self, messages, tools=None):
            from krelcode.decision.llm.base import StreamFinished
            self.calls += 1
            if self.calls == 1:
                await asyncio.sleep(0.12)
                text = "第一轮完成"
            else:
                text = "第二轮完成"
            yield StreamFinished(
                message=Message.assistant(text), finish_reason="stop", usage={})

    loop = make_loop_with(tmp_path, TwoTurnProvider(), tools=[])
    inp = TimedInput([
        ("第一轮任务", 0),
        (TerminalSubmission("第二条独立消息", queue_next=True), 0.02),
        ("/exit", 0.3),
    ])
    rc = asyncio.run(run_repl(loop, input_fn=inp))
    out = capsys.readouterr().out
    assert rc == 0
    assert "下一条已排队" in out
    assert "⏺ 第一轮完成" in out
    assert "⏺ 第二轮完成" in out
    assert Message.user("第二条独立消息") in loop.history


def test_alt_enter_when_idle_keeps_queue_feedback_and_starts_prompt(
    tmp_path, capsys,
):
    loop = make_loop_with(tmp_path, MockProvider(scripted=["空闲排队完成"]), tools=[])
    inp = TimedInput([
        (TerminalSubmission("立即发送的排队消息", queue_next=True), 0),
        ("/exit", 0.2),
    ])

    rc = asyncio.run(run_repl(loop, input_fn=inp))
    out = capsys.readouterr().out
    assert rc == 0
    assert "下一条已排队" in out
    assert "当前任务已结束，立即发送" in out
    assert "⏺ 空闲排队完成" in out
    assert Message.user("立即发送的排队消息") in loop.history


class ApprovalRequiredTool:
    name = "approval_required"
    description = "测试审批桥"
    parameters = {"type": "object", "properties": {}}

    async def execute(self, args, ctx):
        from krelcode.contracts.tool import ToolResult
        return ToolResult(content="approved-tool-ran")


def test_repl_approval_uses_broker_not_stdin(tmp_path, capsys):
    broker = ApprovalBroker()
    provider = MockProvider(scripted=[
        Message.assistant(tool_calls=[
            ToolCall("c1", "approval_required", {}),
        ]),
        "审批后完成",
    ])
    loop = AgentLoop(
        llm=provider,
        registry=ToolRegistry([ApprovalRequiredTool()]),
        tool_context=ToolContext(workspace_root=tmp_path),
        policy=SandboxPolicy(approver=broker.request),
        system_prompt="SYS",
    )
    class ApprovalAwareInput:
        def __init__(self):
            self.step = 0

        async def __call__(self, prompt):
            self.step += 1
            if self.step == 1:
                return "执行受控工具"
            if self.step == 2:
                for _ in range(100):
                    if broker.pending is not None:
                        return "y"
                    await asyncio.sleep(0.01)
                raise AssertionError("审批请求未进入 REPL")
            if self.step == 3:
                await asyncio.sleep(0.1)
                return "/exit"
            raise EOFError

    rc = asyncio.run(run_repl(
        loop, input_fn=ApprovalAwareInput(), approval_broker=broker))
    out = capsys.readouterr().out
    assert rc == 0
    assert "[审批] approval_required" in out
    assert "审批结果: 已允许" in out
    assert "⏺ 审批后完成" in out
    # y 是审批应答，不应污染用户问题历史。
    assert Message.user("y") not in loop.history


def test_repl_handles_background_approval_while_idle(tmp_path, capsys):
    broker = ApprovalBroker()
    loop = make_loop_with(tmp_path, MockProvider())

    async def scenario():
        request = asyncio.create_task(
            broker.request(ToolCall("bg", "unknown_tool", {}), "后台任务"))

        class Input:
            def __init__(self):
                self.step = 0

            async def __call__(self, prompt):
                self.step += 1
                if self.step == 1:
                    for _ in range(100):
                        if broker.pending is not None:
                            await asyncio.sleep(0.02)
                            return "y"
                        await asyncio.sleep(0.01)
                    raise AssertionError("后台审批未进入 REPL")
                if self.step == 2:
                    await asyncio.sleep(0.05)
                    return "/exit"
                raise EOFError

        inp = Input()
        rc = await run_repl(loop, input_fn=inp, approval_broker=broker)
        return rc, await request

    rc, answer = asyncio.run(scenario())
    out = capsys.readouterr().out
    assert rc == 0
    assert answer == "yes", out
    assert "[审批] unknown_tool" in out
    assert "审批结果: 已允许" in out


def test_prompt_history_is_scoped_to_current_session(tmp_path) -> None:
    """↑/↓ 只翻阅当前对话：不同会话不得共享输入历史。"""
    from krelcode.core.layout import UserLayout
    from krelcode.interfaces.ui.history_paths import prompt_history_path

    layout = UserLayout(tmp_path / ".krelcode")
    first = prompt_history_path("sessions/20261209-aaa.jsonl", layout=layout)
    second = prompt_history_path("sessions/20261209-bbb.jsonl", layout=layout)
    assert first != second
    assert first.name == "20261209-aaa.jsonl"
    assert first.parent == layout.root / "history"

    from krelcode.interfaces.ui.editor import InputHistory

    a = InputHistory(path=first)
    a.add("只在 A 会话里的提示")
    b = InputHistory(path=second)
    b.add("只在 B 会话里的提示")
    assert "只在 A 会话里的提示" not in InputHistory(path=second).entries
    assert "只在 B 会话里的提示" not in InputHistory(path=first).entries
    assert InputHistory(path=first).entries == ("只在 A 会话里的提示",)


def test_prompt_history_env_override_still_shares_one_file(
    tmp_path, monkeypatch
) -> None:
    from krelcode.core.layout import UserLayout
    from krelcode.interfaces.ui.history_paths import prompt_history_path

    shared = tmp_path / "shared-history.jsonl"
    monkeypatch.setenv("KRELCODE_HISTORY_FILE", str(shared))
    layout = UserLayout(tmp_path / ".krelcode")
    assert prompt_history_path("sessions/a.jsonl", layout=layout) == shared
    assert prompt_history_path(None, layout=layout) == shared


def test_prompt_history_path_sanitizes_session_key(tmp_path) -> None:
    from krelcode.core.layout import UserLayout
    from krelcode.interfaces.ui.history_paths import prompt_history_path

    layout = UserLayout(tmp_path / ".krelcode")
    path = prompt_history_path("../../etc/passwd", layout=layout)
    assert path.parent == layout.root / "history"
    assert "/" not in path.name and ".." not in path.name


def test_prompt_start_failure_is_visible_and_keeps_repl_alive(
    tmp_path, monkeypatch, capsys,
):
    from krelcode.state.session.controller import SessionController

    async def fail_start(self, *args, **kwargs):
        raise RuntimeError("workspace lease conflict")

    monkeypatch.setattr(
        SessionController, "start_query_async", fail_start)
    loop = make_loop(tmp_path)
    rc = drive(loop, ["hello", "/exit"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "无法启动任务" in out
    assert "workspace lease conflict" in out
