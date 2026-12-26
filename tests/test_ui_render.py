"""ui/render 测试：流式渲染器（注入 write，无真实终端）与 diff 上色。"""

from types import SimpleNamespace

import pytest

from krelcode.core.events import ErrorOccurred, LLMStreamDelta, LLMToolCallArgumentsDelta, LLMToolCallStartedDelta, PermissionDenied, RunFinished, RunStarted, ToolCallCompleted, ToolCallStarted, ToolOutputDelta, ToolProgress
from krelcode.core.context_events import ContextCompressed
from krelcode.core.messages import ImageBlock, ToolCall
from krelcode.interfaces.ui.render import GREEN, RED, RESET, TOOL_PANEL_BG, StreamRenderer, colorize_diff
from krelcode.interfaces.ui.terminal_presenter import TerminalPresenter
from krelcode.interfaces.ui.tui.controller import PanelController
from krelcode.interfaces.ui.tui.mouse import MouseEvent
from krelcode.interfaces.ui.tool_renderers import ToolRenderContext, ToolResultRender


class Buffer:
    def __init__(self):
        self.parts = []

    def write(self, s):
        self.parts.append(s)

    @property
    def text(self):
        return "".join(self.parts)


def make_renderer(color=False):
    buf = Buffer()
    return StreamRenderer(write=buf.write, color=color), buf


# -- 流式渲染 -------------------------------------------------------------------------

def test_streaming_deltas_rendered_incrementally():
    r, buf = make_renderer()
    r(LLMStreamDelta("Hel"))
    assert buf.text == "⏺ Hel"          # 首个 delta 带助手标记，立即输出
    r(LLMStreamDelta("lo"))
    assert buf.text == "⏺ Hello"
    r(RunFinished("Hello"))
    assert buf.text == "⏺ Hello\n"      # 结束补换行，且不重复打印全文


def test_model_trailing_newline_does_not_create_blank_line():
    r, buf = make_renderer()
    r(LLMStreamDelta("回答"))
    r(LLMStreamDelta("\n"))
    r(RunFinished("回答\n"))
    assert buf.text == "⏺ 回答\n"
    assert "\n\n" not in buf.text


def test_unstreamed_final_text_printed_once():
    r, buf = make_renderer()
    r(RunFinished("[krelcode] 判定为循环，已中止本轮。"))
    assert buf.text == "⏺ [krelcode] 判定为循环，已中止本轮。\n"


def test_unstreamed_final_text_with_newline_has_single_terminator():
    r, buf = make_renderer()
    r(RunFinished("已中止\n"))
    assert buf.text == "⏺ 已中止\n"
    assert "\n\n" not in buf.text


def test_tool_activity_interrupts_stream():
    r, buf = make_renderer()
    tc = ToolCall("c1", "grep", {})
    r(LLMStreamDelta("让我想想"))
    r(ToolCallStarted(tc))
    r(ToolCallCompleted(tc, "12:00", False))
    r(LLMStreamDelta("现在是12点"))
    r(RunFinished("让我想现在是12点"))
    lines = buf.text.splitlines()
    assert lines[0] == "⏺ 让我想想"
    assert "⏺ grep" in lines[1]
    # pi 风格：结果先内联前几行，再给一行汇总
    assert any("│ 12:00" in line for line in lines[1:])
    footer = [line for line in lines if "⎿ ✓ grep #1" in line][0]
    assert "内联 1 行" in footer and "/tool-output 1 展开" in footer
    assert lines[-1] == "⏺ 现在是12点"


def test_error_and_denied_and_compressed_lines():
    r, buf = make_renderer()
    tc = ToolCall("c1", "rm", {})
    r(PermissionDenied(tc, "危险命令"))
    r(ContextCompressed(1000, 200))
    r(ErrorOccurred("boom", "pytest"))
    text = buf.text
    assert "⎿ ✗ rm 被拒绝: 危险命令" in text
    assert "⎿ 历史已压缩: 1000 → 200 tokens" in text
    assert "⎿ ✗ pytest: boom" in text


def test_permission_denied_finishes_live_tool_line_before_message():
    r, buf = make_renderer()
    tc = ToolCall("c1", "rm", {"path": "important"})
    r(ToolCallStarted(tc))
    r(PermissionDenied(tc, "危险命令"))
    lines = buf.text.splitlines()
    assert lines[0].startswith("  ⏺ rm · important")
    assert any("⎿ ✗ rm 被拒绝: 危险命令" in line for line in lines[1:])



def test_write_file_renderer_shows_path_and_content_preview():
    r, buf = make_renderer()
    tc = ToolCall("c1", "write_file", {
        "path": "chat.md",
        "content": "# 对话记录\n\n用户：你好\n助手：你好！",
    })
    r(ToolCallCompleted(tc, "已创建 chat.md（38 字节，4 行）", False))
    text = buf.text
    assert "write chat.md" in text
    assert "│ # 对话记录" in text
    assert "│ 用户：你好" in text
    assert "│ 助手：你好！" in text
    assert "│ 已创建" not in text

def test_long_tool_content_truncated():
    r, buf = make_renderer()
    tc = ToolCall("c1", "grep", {})
    r(ToolCallCompleted(tc, "y" * 20_000, False))
    # 内联只展示前几行（pi 风格），完整内容仍需展开
    assert all(len(line) < 400 for line in buf.text.splitlines())
    assert "另有" in buf.text and "/tool-output 1 展开" in buf.text
    assert r.expand_tool_output("1")
    assert "工具输出已截断" in buf.text
    assert len(buf.text) < 15_000


def test_multiline_tool_result_preserves_code_layout():
    r, buf = make_renderer()
    tc = ToolCall("c1", "read_file", {"path": "agent.py"})
    content = (
        "     1→def run():\n"
        "     2→    if ready:\n"
        "     3→        return 'ok'"
    )
    r(ToolCallCompleted(tc, content, False))
    assert "内联 3 行" in buf.text
    assert "  │      1→def run():" in buf.text
    assert r.expand_tool_output("#1")
    assert "  │      1→def run():" in buf.text
    assert "  │      2→    if ready:" in buf.text
    assert "  │      3→        return 'ok'" in buf.text


def test_multiline_tool_arguments_stay_on_one_execution_line():
    r, buf = make_renderer()
    tc = ToolCall("c1", "run_command", {
        "command": "set -e\necho ready\npytest -q",
        "timeout": 60,
    })
    r(ToolCallStarted(tc))
    assert buf.text == "  ⏺ run_command · set -e echo ready pytest -q"
    assert "\n" not in buf.text
    assert r.expand_tool_output("1")
    assert "│ Arguments" in buf.text
    assert "│ command:" in buf.text
    assert "│   set -e" in buf.text
    assert "│   echo ready" in buf.text
    assert "│   pytest -q" in buf.text


# -- diff 上色 ---------------------------------------------------------------------------

def test_edit_file_diff_colorized():
    r, buf = make_renderer(color=True)
    tc = ToolCall("c1", "edit_file", {})
    diff = "已编辑 f.py（替换 1 处）\n--- a/f.py\n+++ b/f.py\n@@ -1 +1 @@\n-a = 1\n+a = 2"
    r(ToolCallCompleted(tc, diff, False))
    assert r.expand_tool_output("1")
    assert GREEN in buf.text and RED in buf.text and RESET in buf.text
    assert "edit_file #1" in buf.text and "✓" in buf.text
    assert TOOL_PANEL_BG not in buf.text


def test_edit_file_error_not_treated_as_diff():
    r, buf = make_renderer(color=True)
    tc = ToolCall("c1", "edit_file", {})
    r(ToolCallCompleted(tc, "-未找到 old_string", True))
    assert r.expand_tool_output("1")
    assert GREEN not in buf.text  # 错误信息不走 diff 上色


def test_tool_outputs_are_numbered_collapsed_and_individually_expandable():
    r, buf = make_renderer()
    first = ToolCall("c1", "read_file", {"path": "a.py"})
    second = ToolCall("c2", "grep", {"pattern": "x"})
    r(ToolCallStarted(first))
    r(ToolCallCompleted(first, "a.py content", False))
    r(ToolCallStarted(second))
    r(ToolCallCompleted(second, "a.py:1: x", False))
    assert "#1" in buf.text and "#2" in buf.text
    assert buf.text.count("· 1 行 /") == 2
    # pi 风格：前几行内联可见，完整内容仍需 /tool-output last
    assert "│ a.py content" in buf.text and "│ a.py:1: x" in buf.text
    assert r.expand_tool_output("last")
    assert "a.py:1: x" in buf.text


def test_tool_call_ids_can_repeat_across_runs():
    r, buf = make_renderer()
    for value in ("first", "second"):
        r(RunStarted("q"))
        tc = ToolCall("c1", "grep", {})
        r(ToolCallStarted(tc))
        r(ToolCallCompleted(tc, value, False))
    assert len(r.tool_outputs) == 2
    assert "#1" in buf.text and "#2" in buf.text
    assert buf.text.count("· 1 行 /") == 2


def test_live_tool_line_updates_in_place_and_registers_click_target():
    clicked = []
    buf = Buffer()
    r = StreamRenderer(
        write=buf.write,
        color=False,
        on_tool_line=clicked.append,
        tool_lines_clickable=True,
    )
    tc = ToolCall("c1", "run_command", {"command": "pytest -q"})
    r(ToolCallStarted(tc))
    r(ToolProgress("c1", "run_command", "命令运行中", {"pid": 7}))
    r(ToolOutputDelta("c1", "run_command", "PASSED test_a\nPASSED test_b"))
    r(ToolCallCompleted(tc, "PASSED test_a\nPASSED test_b", False))

    text = buf.text
    assert "命令运行中" in text
    assert "PASSED test_b" in text
    assert "内联 2 行 · 完整内容 点击或 /tool-output 1 展开" in text
    assert clicked == [1]



def test_write_file_argument_stream_shows_progress_tail():
    parts: list[str] = []
    renderer = StreamRenderer(write=parts.append, color=False)
    renderer(RunStarted("写文件"))
    renderer(LLMToolCallStartedDelta(0, "c1", "write_file"))
    renderer(LLMToolCallArgumentsDelta(
        0, '{"path":"docs/survey.md","content":"# Agent Memory\\n'))
    first = "".join(parts).rsplit("\r\x1b[2K", 1)[-1]
    assert "docs/survey.md" in first
    assert "已生成" in first and "字符" in first
    assert "# Agent Memory" in first

    renderer(LLMToolCallArgumentsDelta(0, "第二段正在写入的内容"))
    second = "".join(parts).rsplit("\r\x1b[2K", 1)[-1]
    assert "第二段正在写入的内容" in second
    assert second != first
    assert len(second) < 300

def test_tool_arguments_stream_before_execution_starts():
    parts: list[str] = []
    renderer = StreamRenderer(write=parts.append, color=False)
    renderer(RunStarted("q"))
    renderer(LLMToolCallStartedDelta(0, "c1", "read_file"))
    renderer(LLMToolCallArgumentsDelta(0, '{"path":'))
    renderer(LLMToolCallArgumentsDelta(0, '"README.md"}'))

    record = renderer.tool_outputs[0]
    assert record.argument_stream == '{"path":"README.md"}'
    latest = "".join(parts).rsplit("\r\x1b[2K", 1)[-1]
    assert latest == '  ⏺ read_file · 参数 {"path":"README.md"}'

    call = ToolCall("c1", "read_file", {"path": "README.md"})
    renderer(ToolCallStarted(call))
    renderer(ToolCallCompleted(call, "contents", False))
    assert "read_file #1 · README.md" in "".join(parts)
    assert "✓" in "".join(parts)


def test_transcript_click_expands_the_matching_tool_line():
    class Renderer:
        def __init__(self):
            self.expanded = []

        def expand_tool_output(self, selector):
            self.expanded.append(selector)
            return True

    presenter = object.__new__(TerminalPresenter)
    presenter.panel_controller = PanelController()
    presenter.panel_controller.set_cursor_origin(cursor_row=10, relative_cursor_row=1)
    presenter._output_row_sequence = 5
    presenter._tool_click_anchors = {1: 4}
    presenter.renderer = Renderer()
    presenter.prompt = type("Prompt", (), {
        "resume_or_show": lambda self, _fallback: None,
    })()
    presenter.state = SimpleNamespace(is_running=False)
    presenter.use_color = False

    assert presenter.handle_transcript_mouse(
        MouseEvent(button=0, x=4, y=7, pressed=True))
    assert presenter.renderer.expanded == ["1"]
    assert not presenter.handle_transcript_mouse(
        MouseEvent(button=0, x=4, y=5, pressed=True))


def test_transcript_click_expands_thinking_summary():
    class Renderer:
        def __init__(self):
            self.expanded = 0

        def expand_thinking(self):
            self.expanded += 1
            return True

    presenter = object.__new__(TerminalPresenter)
    presenter.panel_controller = PanelController()
    presenter.panel_controller.set_cursor_origin(
        cursor_row=10, relative_cursor_row=1)
    presenter._output_row_sequence = 5
    presenter._tool_click_anchors = {}
    presenter._thinking_click_anchor = 4
    presenter.renderer = Renderer()
    presenter.prompt = type("Prompt", (), {
        "resume_or_show": lambda self, _fallback: None,
    })()
    presenter.state = SimpleNamespace(is_running=False)
    presenter.use_color = False

    assert presenter.handle_transcript_mouse(
        MouseEvent(button=0, x=4, y=7, pressed=True))
    assert presenter.renderer.expanded == 1
    assert presenter._thinking_click_anchor is None


def test_tool_output_panel_uses_vertical_bar_without_heavy_background():
    r, buf = make_renderer(color=True)
    tc = ToolCall("c1", "run_command", {"command": "pwd"})
    r(ToolCallCompleted(tc, "exit_code: 0\n/tmp", False))
    assert r.expand_tool_output("1")
    assert TOOL_PANEL_BG not in buf.text
    assert "  │ exit_code: 0" in buf.text
    assert "  │ /tmp" in buf.text


def test_colorize_diff_pure_function():
    diff = "--- a\n+++ b\n@@ -1 +1 @@\n-old\n+new\n ctx"
    colored = colorize_diff(diff, enabled=True)
    assert f"{RED}-old{RESET}" in colored
    assert f"{GREEN}+new{RESET}" in colored
    assert colorize_diff(diff, enabled=False) == diff


def test_builtin_bash_renderer_keeps_the_recent_tail() -> None:
    r, buf = make_renderer()
    tc = ToolCall("c1", "run_command", {"command": "pytest -q"})
    content = "\n".join(f"line {index}" for index in range(25))
    r(ToolCallCompleted(tc, content, False))
    assert "$ pytest -q" in buf.text
    assert "line 4" not in buf.text
    assert "line 5" in buf.text
    assert "另有 5 行" in buf.text


def test_read_file_renderer_surfaces_path_before_content() -> None:
    r, buf = make_renderer()
    tc = ToolCall("c1", "read_file", {"path": "src/app.py"})
    r(ToolCallCompleted(tc, "     1→print('ok')", False))
    assert "  read src/app.py" in buf.text
    assert "│      1→print('ok')" in buf.text


def test_custom_tool_renderer_call_and_result_hooks() -> None:
    class CustomRenderer:
        def render_call(self, record, context):
            assert isinstance(context, ToolRenderContext)
            return ("  CUSTOM CALL",)

        def render_result(self, record, context):
            return ToolResultRender(
                lines=("  CUSTOM RESULT",), visible_rows=1)

    r, buf = make_renderer()
    r.register_tool_renderer("custom", CustomRenderer())
    tc = ToolCall("c1", "custom", {})
    r(ToolCallCompleted(tc, "raw result", False))
    assert "  CUSTOM CALL" in buf.text
    assert "  CUSTOM RESULT" in buf.text
    assert "内联 1 行" in buf.text


def test_broken_custom_renderer_falls_back_to_generic_output() -> None:
    class BrokenRenderer:
        def render_call(self, record, context):
            raise RuntimeError("boom")

        def render_result(self, record, context):
            raise RuntimeError("boom")

    r, buf = make_renderer()
    r.register_tool_renderer("custom", BrokenRenderer())
    tc = ToolCall("c1", "custom", {})
    r(ToolCallCompleted(tc, "safe fallback", False))
    assert "custom #1" in buf.text
    assert "│ safe fallback" in buf.text


def test_image_block_uses_terminal_image_renderer_fallback() -> None:
    r, buf = make_renderer()
    tc = ToolCall("c1", "mcp_screenshot", {})
    block = ImageBlock("image/png", "aGVsbG8=", "screen.png")
    r(ToolCallCompleted(tc, "[图片 image/png]", False, blocks=(block,)))
    assert "[图片 image/png · screen.png]" in buf.text


def test_stream_roles_use_distinct_symbols_and_colors():
    from krelcode.core.events import LLMThinkingDelta
    from krelcode.interfaces.ui.render import ANSWER_STYLE, ASSISTANT_MARK, THINKING_LIVE, THINKING_MARK, THINKING_STYLE, USER_MARK
    assert len({
        USER_MARK.strip(),
        ASSISTANT_MARK.strip(),
        THINKING_MARK.strip(),
    }) == 3

    r, buf = make_renderer(color=True)
    r(RunStarted("问题"))
    r(LLMThinkingDelta("先想"))
    r(LLMStreamDelta("答案"))
    r(RunFinished("答案"))
    text = buf.text
    assert f"{THINKING_STYLE}{THINKING_MARK}{THINKING_LIVE}{RESET}" in text
    assert f"{ANSWER_STYLE}{ASSISTANT_MARK}{RESET}答案" in text


def test_user_prompt_uses_bold_cyan_marker():
    from krelcode.interfaces.ui.render import RESET, USER_MARK, USER_STYLE
    from krelcode.interfaces.ui.repl_primitives import IDLE_PROMPT
    from krelcode.interfaces.ui.terminal_presenter import TerminalPresenter

    assert IDLE_PROMPT == USER_MARK
    presenter = object.__new__(TerminalPresenter)
    presenter.use_color = True
    assert presenter.styled_prompt(False) == f"{USER_STYLE}{USER_MARK}{RESET}"


def test_stream_roles_use_distinct_background_bands():
    from krelcode.core.events import LLMThinkingDelta
    from krelcode.interfaces.ui.role_style import ROLE_ANSWER, ROLE_STYLES, ROLE_THINKING, RoleLineWriter
    from krelcode.interfaces.ui.tui.graphemes import display_width

    assert len({style[0] for style in ROLE_STYLES.values()}) == 4
    buf = Buffer()
    writer = RoleLineWriter(buf.write, color=True, width=lambda: 24)
    r = StreamRenderer(
        write=writer.write, color=True, on_role=writer.set_role)
    r(RunStarted("q"))
    r(LLMThinkingDelta("先想"))
    r(LLMStreamDelta("答案"))
    r(RunFinished("答案"))

    text = buf.text
    assert ROLE_STYLES[ROLE_THINKING][0] in text
    assert ROLE_STYLES[ROLE_ANSWER][0] in text
    answer_line = [
        line for line in text.splitlines() if "答案" in line
    ][-1]
    assert answer_line.startswith(ROLE_STYLES[ROLE_ANSWER][0])
    assert answer_line.endswith(RESET)
    assert display_width(answer_line) == 24


def test_stream_blocks_are_separated_by_blank_lines():
    from krelcode.core.events import LLMThinkingDelta
    from krelcode.interfaces.ui.role_style import RoleLineWriter
    from krelcode.interfaces.ui.tui.graphemes import strip_ansi

    buf = Buffer()
    writer = RoleLineWriter(buf.write, color=True, width=lambda: 24)
    r = StreamRenderer(
        write=writer.write, color=True, on_role=writer.set_role)
    buf.write("❯ 问题\n")          # simulate the already-rendered prompt line
    r(RunStarted("问题"))
    r(LLMThinkingDelta("先想"))
    r(LLMStreamDelta("答案"))
    r(RunFinished("答案"))

    lines = strip_ansi(buf.text).splitlines()
    assert lines[0] == "❯ 问题"
    assert "" in lines
    answer_index = next(
        index for index, line in enumerate(lines) if line.startswith("⏺ 答案"))
    assert lines[answer_index - 1] == ""
    assert lines.count("") == 2



def test_ask_user_prompt_does_not_emit_tool_result_footer():
    from krelcode.core.events import UserInputRequested

    parts: list[str] = []
    r = StreamRenderer(write=parts.append, color=False)
    r(RunStarted("q"))
    tc = ToolCall("c1", "ask_user", {"question": "要保存哪段？"})
    r(ToolCallStarted(tc))
    r(UserInputRequested("req-1", "要保存哪段？", ("对话记录", "自定义"), True))
    text = "".join(parts)
    assert "要保存哪段？" in text
    assert "无输出" not in text
    assert "\r\x1b[2K" in text

def test_parallel_tool_stream_preview_and_start_use_single_live_line():
    parts: list[str] = []
    renderer = StreamRenderer(write=parts.append, color=False)
    renderer(RunStarted("q"))
    renderer(LLMToolCallStartedDelta(0, "c1", "web_search"))
    renderer(LLMToolCallArgumentsDelta(0, '{"query":"a"}'))
    renderer(LLMToolCallStartedDelta(1, "c2", "web_search"))
    renderer(LLMToolCallArgumentsDelta(1, '{"query":"b"}'))
    latest = "".join(parts).rsplit("\r\x1b[2K", 1)[-1]
    assert 'web_search · 参数 {"query":"b"}' in latest
    assert "参数生成中" not in latest

    first = ToolCall("c1", "web_search", {"query": "a"})
    second = ToolCall("c2", "web_search", {"query": "b"})
    renderer(ToolCallStarted(first))
    renderer(ToolCallStarted(second))
    before_completion = "".join(parts)
    # Starting a parallel tool must not print a fake completed footer for #1.
    assert "web_search #1" not in before_completion
    assert "✓" not in before_completion

    renderer(ToolCallCompleted(second, "second output", False))
    renderer(ToolCallCompleted(first, "first output", False))
    text = "".join(parts)
    assert text.count("⏺ web_search #2 · b") == 1
    assert text.count("⏺ web_search #1 · a") == 1
    assert "first output" in text and "second output" in text


def test_tool_inline_output_is_compact_by_default():
    from krelcode.interfaces.ui.render import TOOL_INLINE_LINES

    assert TOOL_INLINE_LINES == 3
    parts: list[str] = []
    renderer = StreamRenderer(write=parts.append, color=False)
    tc = ToolCall("c1", "web_search", {"query": "x"})
    content = "\n".join(f"line-{index}" for index in range(10))
    renderer(ToolCallCompleted(tc, content, False))
    text = "".join(parts)
    assert "line-2" in text and "line-3" not in text
    assert "另有 7 行" in text
    assert "内联 3 行" in text
