"""Step 53 测试：终端 UI（启动横幅、提示符、助手侧标记、无多余换行）。"""

import os
import threading

import pytest

pty = pytest.importorskip("pty")
from types import SimpleNamespace

from krelcode.core.events import (
    LLMStreamDelta, LLMThinkingDelta, RunFinished, RunStarted,
)
from krelcode.core.messages import ImageRef
from krelcode.interfaces.ui import repl_primitives
from krelcode.interfaces.ui import repl
from krelcode.state.session.input import InputAction, InputKind
from krelcode.interfaces.ui.editor import EditBuffer, HistorySearch
from krelcode.interfaces.ui.queue import PromptQueue
from krelcode.interfaces.ui.repl import IDLE_PROMPT, RUNNING_PROMPT, InputHistory, PromptWriter, ReplControl, TerminalLineEditor, TerminalSubmission, manage_prompt_queue, print_banner
from krelcode.interfaces.ui.repl import match_slash_commands
from krelcode.interfaces.ui.render import ASSISTANT_MARK, RESULT_MARK, THINKING_COLLAPSED, THINKING_MARK, StreamRenderer
from krelcode.interfaces.ui.tui.controller import PanelController
from krelcode.interfaces.ui.tui.text import strip_ansi


class Buf:
    def __init__(self):
        self.parts = []

    def write(self, s):
        self.parts.append(s)

    @property
    def text(self):
        return "".join(self.parts)


def make_renderer(color=False):
    buf = Buf()
    return StreamRenderer(write=buf.write, color=color), buf


# -- 提示符 -----------------------------------------------------------------------------------

def test_prompt_writer_show_hide_submitted():
    buf = Buf()
    p = PromptWriter(write=buf.write, enabled=True, color=False)

    p.show(IDLE_PROMPT)
    lines = buf.text.split("\n")
    assert lines[0] and set(lines[0]) == {"─"}
    assert strip_ansi(lines[1]).rstrip() == IDLE_PROMPT.rstrip()
    assert "\x1b[7m \x1b[27m" in lines[1]
    assert lines[2].startswith(lines[0])      # 下边界与上边界等宽
    assert p.CURSOR_UP in buf.text             # 光标被移回中间输入行
    p.show(IDLE_PROMPT)                     # 幂等：不重复打印
    assert buf.text.count(IDLE_PROMPT) == 1

    before = buf.text
    p.submitted(raw=True)                   # 原生编辑器：光标越过下边界
    submitted = buf.text[len(before):]
    assert submitted.startswith("\r" + p.CURSOR_UP)
    assert submitted.endswith(p.CURSOR_DOWN * 3 + p.CLEAR_BELOW)
    assert not p._visible
    before = buf.text
    p.hide()                                # 提交后无需再清行
    assert buf.text == before

    p.show(RUNNING_PROMPT)                  # 可重绘，且可切换提示符
    assert f"\n{RUNNING_PROMPT.rstrip()}" in strip_ansi(buf.text)

    before = buf.text
    p.hide()                                # 未提交时清输入行与下边界，并回到输入行
    assert buf.text.startswith(before)
    assert buf.text.endswith("\r" + p.CURSOR_UP + p.CLEAR_BELOW)


def test_prompt_writer_finish_clears_fresh_prompt_after_earlier_submit():
    buf = Buf()
    p = PromptWriter(write=buf.write, enabled=True, color=False)
    p.show(IDLE_PROMPT)
    p.update(IDLE_PROMPT + "first", [])
    p.submitted(raw=True)                    # previous turn submitted
    p.show(RUNNING_PROMPT)
    p.update(RUNNING_PROMPT + "/exit", [])   # typing a new command
    p.set_status("status")
    before_finish = buf.text
    p.finish()
    tail = buf.text[len(before_finish):]
    assert p.RESTORE_CURSOR not in tail      # not the stale saved cursor
    assert p.CLEAR_BELOW in tail             # visible prompt block removed
    assert p.CLEAR_LINE in tail


def test_prompt_writer_disabled_is_silent():
    buf = Buf()
    p = PromptWriter(write=buf.write, enabled=False)
    p.show(IDLE_PROMPT)
    p.hide()
    p.submitted()
    assert buf.text == ""


def test_input_rule_spans_terminal_without_auto_wrap(monkeypatch):
    import krelcode.interfaces.ui.repl as repl

    monkeypatch.setattr(
        repl.shutil, "get_terminal_size",
        lambda _fallback=None: os.terminal_size((40, 24)),
    )
    buf = Buf()
    p = PromptWriter(write=buf.write, enabled=True, color=False)
    p.show(IDLE_PROMPT)
    rule = buf.text.splitlines()[0]
    assert len(rule) == 39                   # 留 1 列，避免自动换行后多空行


def test_slash_commands_filter_by_prefix():
    all_commands = match_slash_commands("/")
    assert all_commands[0][0] == "/help"
    assert ("/mcp", "查看或重载 MCP") in all_commands or len(all_commands) == 9
    assert match_slash_commands("/mo") == [
        ("/model", "查看或切换模型"),
    ]
    assert match_slash_commands("/thi") == [
        ("/thinking", "展开最近一次思考"),
    ]
    assert match_slash_commands("/model gpt") == []       # 进入参数后关闭菜单
    assert match_slash_commands("/nope") == []


def test_running_suggests_status_thinking_stop():
    """运行中也能看运行时快照（/status），因此它排在前 9 位。"""
    assert match_slash_commands("/", running=True) == [
        ("/status", "查看运行时快照（队列/租约/待对账/投递健康）"),
        ("/thinking", "展开最近一次思考"),
        ("/plan", "查看当前执行计划"),
        ("/tool-output", "查看或展开工具输出"),
        ("/queue", "查看或管理下一条消息队列"),
        ("/agents", "查看和控制子代理"),
        ("/jobs", "查看或控制后台 Shell 任务"),
        ("/permissions", "切换权限模式并管理会话/工作区规则"),
        ("/stop", "中止正在运行的任务"),
    ]


def test_prompt_writer_renders_slash_menu_below_input():
    buf = Buf()
    p = PromptWriter(write=buf.write, enabled=True, color=False)
    p.show(IDLE_PROMPT)
    before = len(buf.parts)
    p.update(IDLE_PROMPT + "/", ["  /help       显示本帮助",
                                  "  /history    查看当前对话历史"])
    update_output = "".join(buf.parts[before:])
    assert update_output.count(f"{IDLE_PROMPT}/") == 1  # 不产生第二行重复提示符
    assert update_output.count(p._rule) == 2            # 上下边界随输入同步重绘
    assert p.CURSOR_UP in update_output                  # 光标移回输入行
    assert "  /help       显示本帮助" in buf.text
    assert "  /history    查看当前对话历史" in buf.text
    assert len(p._suggestions) == 2
    p.update(IDLE_PROMPT + "/mo", ["  /model      查看或切换模型"])
    assert p._suggestions == ("  /model      查看或切换模型",)
    before = len(buf.parts)
    p.update(IDLE_PROMPT, [])                # 撤销 `/`：候选区立即清空
    cancelled_output = "".join(buf.parts[before:])
    assert p._suggestions == ()
    assert "/model" not in cancelled_output and "/help" not in cancelled_output
    assert cancelled_output.count(IDLE_PROMPT) == 1
    p.submitted(raw=True)
    assert p._suggestions == ()


def test_prompt_writer_updates_status_without_redrawing_input_rules():
    buf = Buf()
    p = PromptWriter(write=buf.write, enabled=True, color=False)
    p.show(IDLE_PROMPT)
    p.set_status("等待模型响应 · 0.1s")
    before = len(buf.parts)

    for elapsed in ("0.5s", "1.0s", "1.5s", "2.0s"):
        p.set_status(f"等待模型响应 · {elapsed}")

    status_output = "".join(buf.parts[before:])
    assert p._rule not in status_output
    assert "等待模型响应 · 2.0s" in status_output
    assert status_output.startswith("\r" + p.CURSOR_DOWN * 2)
    assert status_output.endswith(
        "\r" + p.CURSOR_UP * 2 + "\r\x1b[2C")


def test_prompt_writer_finish_leaves_clean_shell_line():
    buf = Buf()
    p = PromptWriter(write=buf.write, enabled=True, color=False)
    p.show(IDLE_PROMPT)
    p.submitted(raw=True)
    before = buf.text
    p.finish()
    # 已提交的输入（如 /exit）在退出时擦除，不在 shell 里留一行命令。
    assert buf.text != before
    assert buf.text.endswith(p.CLEAR_BELOW)

    p.show(IDLE_PROMPT)
    before = buf.text
    p.finish()
    assert buf.text.startswith(before)
    assert buf.text.endswith(p.CLEAR_LINE + "\r\n")


def test_prompt_writer_keeps_cursor_after_styled_prompt_text():
    buf = Buf()
    prompt = PromptWriter(write=buf.write, enabled=True, color=True)
    prompt.show(IDLE_PROMPT)
    prompt.update(
        "\x1b[36m❯ \x1b[0m你",
        [],
        cursor_row=0,
        cursor_column=4,
    )
    assert "❯ 你" in strip_ansi(buf.text)
    assert prompt._prompt_width == 4


def test_input_history_navigation_restores_draft():
    history = InputHistory()
    history.add("第一个问题")
    history.add("第一个问题")                  # 连续重复不重复记录
    history.add("/help")                      # 斜杠命令不进入问题历史
    history.add("第二个问题")
    assert len(history) == 2

    assert history.previous("未提交草稿") == "第二个问题"
    assert history.previous("") == "第一个问题"
    assert history.previous("") == "第一个问题"   # 到最旧后停住
    assert history.next("") == "第二个问题"
    assert history.next("") == "未提交草稿"       # 越过最新后恢复草稿
    assert history.next("继续编辑") == "继续编辑"  # 已在草稿区时 Down 不跳回历史


def test_line_editor_up_down_keys_navigate_history():
    buf = Buf()
    prompt = PromptWriter(write=buf.write, enabled=True, color=False)
    history = InputHistory()
    history.add("历史问题一")
    history.add("历史问题二")
    editor = TerminalLineEditor(
        prompt, match_slash_commands, color=False, history=history)
    assert editor._history is history             # 空历史也不能被替换成新对象

    buffer = list("当前草稿")
    assert editor._navigate_history(b"[A", buffer) is True
    assert "".join(buffer) == "历史问题二"
    assert editor._navigate_history(b"[A", buffer) is True
    assert "".join(buffer) == "历史问题一"
    assert editor._navigate_history(b"[B", buffer) is True
    assert "".join(buffer) == "历史问题二"
    assert editor._navigate_history(b"[B", buffer) is True
    assert "".join(buffer) == "当前草稿"
    assert editor._navigate_history(b"[C", buffer) is False

    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"[A")
        assert editor._read_escape_sequence(read_fd) == b"[A"
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_line_editor_escape_and_alt_enter_controls():
    buffer = list("下一条")
    assert TerminalLineEditor._apply_escape_sequence(b"", buffer) is ReplControl.INTERRUPT
    queued = TerminalLineEditor._apply_escape_sequence(b"\r", buffer)
    assert queued == TerminalSubmission("下一条", queue_next=True)
    assert TerminalLineEditor._apply_escape_sequence(b"[A", buffer) is None


def test_line_editor_cursor_edit_and_multiline_escape_sequences():
    buffer = EditBuffer("abc def", cursor=0)
    assert TerminalLineEditor._apply_escape_sequence(b"[C", buffer) is None
    assert TerminalLineEditor._apply_escape_sequence(b"[C", buffer) is None
    assert buffer.cursor == 2
    TerminalLineEditor._apply_escape_sequence(b"[D", buffer)
    assert buffer.cursor == 1
    TerminalLineEditor._apply_escape_sequence(b"[3~", buffer)
    assert buffer.text == "ac def"
    TerminalLineEditor._apply_escape_sequence(b"[F", buffer)
    assert buffer.cursor == len(buffer.text)
    TerminalLineEditor._apply_escape_sequence(b"b", buffer)
    assert buffer.cursor == len("ac ")
    TerminalLineEditor._apply_escape_sequence(b"[H", buffer)
    assert buffer.cursor == 0
    TerminalLineEditor._apply_escape_sequence(b"[13;2u", buffer)
    assert buffer.text.startswith("\nac def")


def test_bracketed_paste_reads_once_and_removes_terminal_controls():
    editor = TerminalLineEditor(PromptWriter(enabled=False), match_slash_commands)
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, "第一行\r\n\x1b[31mred\x00".encode() + b"\x1b[201~")
        os.close(write_fd)
        paste = editor._read_bracketed_paste(read_fd)
    finally:
        os.close(read_fd)
    assert paste == "第一行\n[31mred"


def test_line_editor_never_sends_cursor_position_queries():
    parts = []
    mouse_prompt = PromptWriter(
        write=parts.append, enabled=True, color=False)
    TerminalLineEditor(
        mouse_prompt,
        match_slash_commands,
        panels=PanelController(),
        mouse_reporting=True,
    )
    mouse_prompt.show(IDLE_PROMPT)
    mouse_prompt.update(IDLE_PROMPT + "x", [])
    assert mouse_prompt._cursor_probe is False
    assert "\x1b[6n" not in "".join(parts)


def test_line_editor_mouse_reporting_is_opt_in(monkeypatch):
    controller = PanelController()
    calls = []

    def record_mouse(fd, enabled):
        calls.append(enabled)

    monkeypatch.setattr(
        TerminalLineEditor,
        "_set_mouse_reporting",
        staticmethod(record_mouse),
    )

    def submit_once(editor):
        master_fd, slave_fd = pty.openpty()
        stream = os.fdopen(slave_fd, "r", encoding="utf-8", buffering=1)
        monkeypatch.setattr(repl.sys, "stdin", stream)
        monkeypatch.setattr(
            TerminalLineEditor, "available", property(lambda _self: True))

        def drain():
            try:
                while os.read(master_fd, 4096):
                    pass
            except OSError:
                pass

        threading.Thread(target=drain, daemon=True).start()
        writer = threading.Timer(0.05, os.write, args=(master_fd, b"\r"))
        writer.start()
        try:
            assert editor.readline(lambda: IDLE_PROMPT) == TerminalSubmission("")
        finally:
            writer.cancel()
            stream.close()
            os.close(master_fd)

    submit_once(TerminalLineEditor(
        PromptWriter(enabled=False),
        match_slash_commands,
        panels=controller,
    ))
    assert calls == [False, False]

    calls.clear()
    submit_once(TerminalLineEditor(
        PromptWriter(enabled=False),
        match_slash_commands,
        panels=controller,
        mouse_reporting=True,
    ))
    assert calls == [False, True, False]


def test_line_editor_readline_handles_keys_and_bracketed_paste(monkeypatch):
    master_fd, slave_fd = pty.openpty()
    stream = os.fdopen(slave_fd, "r", encoding="utf-8", buffering=1)
    monkeypatch.setattr(repl.sys, "stdin", stream)
    monkeypatch.setattr(
        TerminalLineEditor, "available", property(lambda _self: True))

    def drain_terminal_output():
        try:
            while os.read(master_fd, 4096):
                pass
        except OSError:
            pass

    drainer = threading.Thread(target=drain_terminal_output, daemon=True)
    drainer.start()
    writer = threading.Timer(
        0.05,
        os.write,
        args=(master_fd, b"ab\x1b[DZ\x1b[200~x\r\ny\x1b[201~\x1b[DX\r"),
    )
    writer.start()
    try:
        prompt = PromptWriter(enabled=False)
        editor = TerminalLineEditor(prompt, match_slash_commands, color=False)
        assert editor.readline(lambda: IDLE_PROMPT) == TerminalSubmission("aZx\nXyb")
    finally:
        writer.cancel()
        stream.close()
        os.close(master_fd)


def test_line_editor_ctrl_v_attaches_clipboard_image(monkeypatch):
    master_fd, slave_fd = pty.openpty()
    stream = os.fdopen(slave_fd, "r", encoding="utf-8", buffering=1)
    monkeypatch.setattr(repl.sys, "stdin", stream)
    monkeypatch.setattr(
        TerminalLineEditor, "available", property(lambda _self: True))
    image = ImageRef(
        media_type="image/png",
        data_b64="iVBORw0KGgo=",
    )
    monkeypatch.setattr(
        repl_primitives, "read_clipboard_image", lambda: image)

    def drain_terminal_output():
        try:
            while os.read(master_fd, 4096):
                pass
        except OSError:
            pass

    threading.Thread(target=drain_terminal_output, daemon=True).start()
    writer = threading.Timer(
        0.05, os.write, args=(master_fd, b"\x16hello\r"))
    writer.start()
    try:
        editor = TerminalLineEditor(
            PromptWriter(enabled=False),
            match_slash_commands,
            color=False,
        )
        submission = editor.readline(lambda: IDLE_PROMPT)
    finally:
        writer.cancel()
        stream.close()
        os.close(master_fd)

    assert submission == TerminalSubmission(
        "[图片 1]hello",
        images=(image,),
    )


def test_multiline_refresh_tracks_cursor_row_and_cjk_column():
    buf = Buf()
    p = PromptWriter(write=buf.write, enabled=True, color=False)
    p.show(IDLE_PROMPT)
    editor = TerminalLineEditor(p, match_slash_commands, color=False)
    buffer = EditBuffer("first\n中文x", cursor=len("first\n中"))
    editor._refresh(IDLE_PROMPT, buffer)
    assert "❯ first\n  中文x" in strip_ansi(buf.text)
    assert "  中\x1b[7m文\x1b[27mx" in buf.text
    assert p._last[-2:] == (1, 4)
    assert p._suggestions == ()


def test_history_search_updates_buffer_and_renders_status():
    buf = Buf()
    p = PromptWriter(write=buf.write, enabled=True, color=False)
    p.show(IDLE_PROMPT)
    history = InputHistory()
    history.add("fix parser bug")
    history.add("fix cursor bug")
    editor = TerminalLineEditor(
        p, match_slash_commands, color=False, history=history)
    buffer = EditBuffer("draft", cursor=5)
    search = HistorySearch.begin(buffer)
    search.query = "fix"
    assert editor._run_history_search(search, buffer) is True
    assert buffer.text == "fix cursor bug"
    editor._refresh(IDLE_PROMPT, buffer, search=search)
    assert "(reverse-i-search) `fix`: fix cursor bug" in buf.text


def test_prompt_queue_command_views_deletes_moves_and_clears():
    queue = PromptQueue[InputAction]()
    for text in ("one", "two", "three"):
        queue.append(InputAction(kind=InputKind.PROMPT, text=text, raw_text=text))
    output = []
    manage_prompt_queue("", queue, write=output.append)
    assert output == [
        "下一条消息队列（3）:",
        "  #1 one",
        "  #2 two",
        "  #3 three",
    ]
    manage_prompt_queue("delete 2", queue, write=output.append)
    manage_prompt_queue("move 2 1", queue, write=output.append)
    assert [entry.text for entry in queue.entries] == ["three", "one"]
    manage_prompt_queue("clear", queue, write=output.append)
    assert not queue


def test_line_editor_filters_menu_and_tab_completes():
    buf = Buf()
    p = PromptWriter(write=buf.write, enabled=True, color=False)
    p.show(IDLE_PROMPT)
    editor = TerminalLineEditor(p, match_slash_commands, color=False)
    editor._refresh(IDLE_PROMPT, list("/m"))
    assert len(p._suggestions) == 3
    assert any("/mcp" in line for line in p._suggestions)
    assert any("/model" in line for line in p._suggestions)
    assert any("/memory" in line for line in p._suggestions)

    chars = list("/mod")
    editor._complete(chars)
    assert "".join(chars) == "/model "


def test_line_editor_moves_slash_selection_and_tab_accepts_it():
    buf = Buf()
    prompt = PromptWriter(write=buf.write, enabled=False, color=False)
    editor = TerminalLineEditor(prompt, match_slash_commands, color=False)
    chars = list("/e")
    editor._refresh(IDLE_PROMPT, chars)
    first = editor._suggestions.selected()
    assert first is not None
    assert first[0] == "/extensions"

    assert editor._suggestions.move(1) is True
    selected = editor._suggestions.selected()
    assert selected is not None
    assert selected[0] == "/export"
    editor._complete(chars)
    assert "".join(chars) == "/export "


def test_slash_menu_uses_prompt_width_as_shared_left_gutter():
    buf = Buf()
    p = PromptWriter(write=buf.write, enabled=True, color=False)
    prompt = IDLE_PROMPT
    p.show(prompt)
    editor = TerminalLineEditor(p, match_slash_commands, color=False)
    editor._refresh(prompt, list("/"))

    gutter = " " * repl._display_width(prompt)
    assert len(gutter) == 2       # ❯ 占 1 列 + 1 个空格
    assert len(p._suggestions) > 1
    plain = [strip_ansi(line) for line in p._suggestions]
    assert all(line.startswith(gutter + "/") for line in plain)
    assert all(line.index("/") == len(gutter) for line in plain)


def test_prompt_submission_resets_output_column_to_zero():
    buf = Buf()
    p = PromptWriter(write=buf.write, enabled=True, color=False)
    p.show(IDLE_PROMPT)
    p.update(IDLE_PROMPT + "/tools", [])
    before = len(buf.parts)
    p.submitted(raw=True)
    submitted_output = "".join(buf.parts[before:])
    assert submitted_output.startswith("\r" + p.CURSOR_UP)
    assert submitted_output.endswith(p.CURSOR_DOWN * 3 + p.CLEAR_BELOW)


def test_prompt_submission_clears_slash_menu_without_blank_rows():
    buf = Buf()
    p = PromptWriter(write=buf.write, enabled=True, color=False)
    p.show(IDLE_PROMPT)
    p.set_status("权限 default")
    p.update(
        IDLE_PROMPT + "/exit",
        ["  /exit      退出 Krelcode"],
    )
    before = len(buf.parts)

    p.submitted(raw=True)

    submitted_output = "".join(buf.parts[before:])
    assert submitted_output.endswith(
        p.CURSOR_DOWN * 4 + p.CLEAR_BELOW)
    assert p.CURSOR_DOWN * 9 not in submitted_output


# -- 启动横幅 ---------------------------------------------------------------------------------

def test_banner_contains_key_info(tmp_path):
    loop = SimpleNamespace(
        llm=SimpleNamespace(name="openai", model="deepseek-flash"),
        tool_context=SimpleNamespace(workspace_root=tmp_path),
    )
    lines = []
    print_banner(loop, ["grep", "run_command"],
                 session_path="/tmp/demo-session.jsonl",
                 webui_url="http://127.0.0.1:8765/?token=demo",
                 write=lines.append, color=False)
    text = "\n".join(lines)
    assert "─" in text
    assert "██╗" in text and "v0." in text
    # model / workspace 已移出横幅（状态行常驻显示），横幅只留一次性信息
    assert "provider" in text and "openai" in text and "deepseek-flash" in text
    assert "tools" not in text
    assert "webui" in text and "http://127.0.0.1:8765/" in text
    assert "session" in text and "demo-session" in text
    assert "sandbox" not in text
    assert "/help" in text and "/exit" in text


def test_banner_uses_compact_title_on_narrow_terminal(tmp_path, monkeypatch):
    from krelcode.interfaces.ui import repl_surface

    monkeypatch.setattr(
        repl_surface.shutil,
        "get_terminal_size",
        lambda _fallback=None: os.terminal_size((60, 24)),
    )
    loop = SimpleNamespace(
        llm=SimpleNamespace(name="mock", model="mock-model"),
        tool_context=SimpleNamespace(workspace_root=tmp_path),
    )
    lines = []
    print_banner(
        loop,
        ["grep"],
        session_path="/tmp/demo-session.jsonl",
        write=lines.append,
        color=False,
    )
    text = "\n".join(lines)
    assert "✻ Krelcode v0." in text
    assert "██" not in text


def test_banner_uses_hermes_logo_gradient_for_wordmark_only(
    tmp_path,
    monkeypatch,
):
    from krelcode.interfaces.ui import repl_surface

    monkeypatch.setenv("COLORTERM", "truecolor")
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    loop = SimpleNamespace(
        llm=SimpleNamespace(name="mock", model="mock-model"),
        tool_context=SimpleNamespace(workspace_root=tmp_path),
    )
    lines = []
    print_banner(
        loop,
        ["grep"],
        session_path="/tmp/demo-session.jsonl",
        write=lines.append,
        color=True,
    )
    text = "\n".join(lines)
    assert repl_surface.HERMES_GOLD in text
    assert repl_surface.HERMES_AMBER in text
    assert repl_surface.HERMES_BRONZE in text
    assert "\x1b[38;2;0;0;242m" not in text
    assert "\x1b[36m██" not in text


def test_banner_uses_ansi256_gradient_on_limited_color_terminals(
    tmp_path,
    monkeypatch,
):
    from krelcode.interfaces.ui import repl_surface

    monkeypatch.setenv("COLORTERM", "truecolor")
    monkeypatch.setenv("TERM_PROGRAM", "Apple_Terminal")
    loop = SimpleNamespace(
        llm=SimpleNamespace(name="mock", model="mock-model"),
        tool_context=SimpleNamespace(workspace_root=tmp_path),
    )
    lines = []
    print_banner(
        loop,
        ["grep"],
        session_path="/tmp/demo-session.jsonl",
        write=lines.append,
        color=True,
    )
    text = "\n".join(lines)
    assert repl_surface.HERMES_GOLD_256 in text
    assert repl_surface.HERMES_AMBER_256 in text
    assert repl_surface.HERMES_BRONZE_256 in text
    assert "\x1b[38;2;" not in text


# -- 助手侧标记 -------------------------------------------------------------------------------

def test_renderer_uses_assistant_side_markers():
    r, buf = make_renderer()
    r(RunStarted("问题"))
    r(LLMThinkingDelta("先想一下"))
    r(LLMStreamDelta("答案"))
    r(RunFinished("答案"))
    text = buf.text
    assert "Thinking..." in text                    # pi 风格实时指示
    assert f"{THINKING_MARK}Thinking" in text
    assert "先想一下" not in text                    # 默认不展开长思考
    assert "/thinking 展开" in text
    assert "正文已折叠" not in text
    assert f"{ASSISTANT_MARK}答案" in text
    # 不再出现旧式用户侧标签
    assert "[thinking]" not in text and "agent>" not in text


def test_tool_lines_use_tree_markers():
    from krelcode.core.events import ToolCallCompleted, ToolCallStarted
    from krelcode.core.messages import ToolCall

    r, buf = make_renderer()
    tc = ToolCall("c1", "run_command", {"command": "pwd"})
    r(ToolCallStarted(tc))
    r(ToolCallCompleted(tc, "exit_code: 0\n/tmp", False))
    text = buf.text
    assert "  $ pwd" in text                       # pi 风格：shell 头
    assert f"  {RESULT_MARK}✓ run_command #1" in text
    assert "内联 2 行" in text
    assert "│ exit_code: 0" in text                # 前几行内联可见
    assert r.expand_tool_output("1")
    assert "│ exit_code: 0\n" in buf.text and "│ /tmp" in buf.text


# -- 回答结束不产生多余空行 ---------------------------------------------------------------------

def test_run_finished_no_blank_line():
    r, buf = make_renderer()
    r(LLMStreamDelta("回答"))
    r(RunFinished("回答"))
    assert buf.text == "⏺ 回答\n"
    assert "\n\n" not in buf.text


def test_answer_returns_directly_to_bounded_input_prompt():
    buf = Buf()
    r = StreamRenderer(write=buf.write, color=False)
    p = PromptWriter(write=buf.write, enabled=True, color=False)
    r(LLMStreamDelta("回答\n"))
    r(RunFinished("回答\n"))
    p.show(IDLE_PROMPT)
    lines = buf.text.split("\n")
    assert lines[0] == "⏺ 回答"
    assert lines[1] and set(lines[1]) == {"─"}
    assert strip_ansi(lines[2]).rstrip() == IDLE_PROMPT.rstrip()
    assert lines[3].startswith(lines[1])     # 下边界


def test_line_editor_undo_redo_and_kill_yank(monkeypatch):
    master_fd, slave_fd = pty.openpty()
    stream = os.fdopen(slave_fd, "r", encoding="utf-8", buffering=1)
    monkeypatch.setattr(repl.sys, "stdin", stream)
    monkeypatch.setattr(
        TerminalLineEditor, "available", property(lambda _self: True))

    def drain_terminal_output():
        try:
            while os.read(master_fd, 4096):
                pass
        except OSError:
            pass

    drainer = threading.Thread(target=drain_terminal_output, daemon=True)
    drainer.start()
    writer = threading.Timer(
        0.05,
        os.write,
        args=(master_fd, b"abc\x1f\x1bz\r"),
    )
    writer.start()
    try:
        editor = TerminalLineEditor(PromptWriter(enabled=False), match_slash_commands)
        assert editor.readline(lambda: IDLE_PROMPT) == TerminalSubmission("abc")
    finally:
        writer.cancel()
        stream.close()
        os.close(master_fd)


def test_line_editor_uses_nonflushing_cbreak(monkeypatch):
    master_fd, slave_fd = pty.openpty()
    stream = os.fdopen(slave_fd, "r", encoding="utf-8", buffering=1)
    monkeypatch.setattr(repl.sys, "stdin", stream)
    monkeypatch.setattr(
        TerminalLineEditor, "available", property(lambda _self: True))

    editor = TerminalLineEditor(
        PromptWriter(enabled=False), match_slash_commands)
    calls = []
    original_tcsetattr = repl_primitives.termios.tcsetattr

    class StopRead(Exception):
        pass

    def record_tcsetattr(fd, when, attrs):
        calls.append(when)
        if len(calls) == 1:
            raise StopRead
        return original_tcsetattr(fd, when, attrs)

    monkeypatch.setattr(
        repl_primitives.termios, "tcsetattr", record_tcsetattr)
    try:
        with pytest.raises(StopRead):
            editor.readline(lambda: IDLE_PROMPT)
        assert calls[0] == repl_primitives.termios.TCSANOW
        assert repl_primitives.termios.TCSAFLUSH not in calls
    finally:
        stream.close()
        os.close(master_fd)


def test_line_editor_ctrl_g_opens_external_editor(monkeypatch):
    master_fd, slave_fd = pty.openpty()
    stream = os.fdopen(slave_fd, "r", encoding="utf-8", buffering=1)
    monkeypatch.setattr(repl.sys, "stdin", stream)
    monkeypatch.setattr(
        TerminalLineEditor, "available", property(lambda _self: True))

    def drain_terminal_output():
        try:
            while os.read(master_fd, 4096):
                pass
        except OSError:
            pass

    drainer = threading.Thread(target=drain_terminal_output, daemon=True)
    drainer.start()
    writer = threading.Timer(0.05, os.write, args=(master_fd, b"abc\x07\r"))
    writer.start()
    try:
        editor = TerminalLineEditor(
            PromptWriter(enabled=False),
            match_slash_commands,
            on_external_editor=lambda text: text + "!",
        )
        assert editor.readline(lambda: IDLE_PROMPT) == TerminalSubmission("abc!")
    finally:
        writer.cancel()
        stream.close()
        os.close(master_fd)


def test_line_editor_kill_and_yank_keys(monkeypatch):
    master_fd, slave_fd = pty.openpty()
    stream = os.fdopen(slave_fd, "r", encoding="utf-8", buffering=1)
    monkeypatch.setattr(repl.sys, "stdin", stream)
    monkeypatch.setattr(
        TerminalLineEditor, "available", property(lambda _self: True))

    def drain_terminal_output():
        try:
            while os.read(master_fd, 4096):
                pass
        except OSError:
            pass

    drainer = threading.Thread(target=drain_terminal_output, daemon=True)
    drainer.start()
    writer = threading.Timer(0.05, os.write, args=(master_fd, b"abc\x15\x19\r"))
    writer.start()
    try:
        editor = TerminalLineEditor(PromptWriter(enabled=False), match_slash_commands)
        assert editor.readline(lambda: IDLE_PROMPT) == TerminalSubmission("abc")
    finally:
        writer.cancel()
        stream.close()
        os.close(master_fd)


def test_slash_menu_selection_uses_bold_without_background():
    from krelcode.interfaces.ui.tui.suggestion_menu import SuggestionMenu

    menu = SuggestionMenu()
    matches = [("/extensions", "查看统一扩展目录与来源"),
               ("/export", "导出当前会话")]
    menu.sync(matches)
    lines = menu.render(
        matches,
        indent="  ",
        columns=80,
        color=True,
        cyan="\x1b[36m",
        reset="\x1b[0m",
        truncate=lambda text, width: text,
    )
    selected, other = lines
    assert "\x1b[1m" in selected and "\x1b[22m" in selected
    assert "\x1b[7m" not in selected and "\x1b[27m" not in selected
    assert "\x1b[48;" not in "".join(lines)
    assert "\x1b[1m" not in other

    plain = menu.render(
        matches,
        indent="  ",
        columns=80,
        color=False,
        cyan="\x1b[36m",
        reset="\x1b[0m",
        truncate=lambda text, width: text,
    )
    assert all("\x1b[" not in line for line in plain)


def test_input_box_has_no_background_but_submitted_line_does():
    from krelcode.interfaces.ui.input_view import build_bottom_lines
    from krelcode.interfaces.ui.role_style import ROLE_STYLES, ROLE_USER

    backgrounds = [style[0] for style in ROLE_STYLES.values()]
    lines, _ = build_bottom_lines(
        text="❯ /e",
        cursor_row=0,
        panels=[],
        status="",
        suggestions=["  /exit  退出"],
        columns=40,
        rows=20,
        color=True,
        visible=True,
        cursor_column=4,
    )
    input_line = lines[1]
    menu_line = lines[-1]
    assert all(bg not in input_line for bg in backgrounds)
    assert all(bg not in menu_line for bg in backgrounds)

    # native 模式：编辑中的输入框无底色，提交后进入输出区才带用户底色。
    buf = Buf()
    prompt = PromptWriter(write=buf.write, enabled=True, color=True)
    prompt.show(IDLE_PROMPT)
    prompt.update(
        IDLE_PROMPT + "你好", [], cursor_row=0, cursor_column=3)
    assert all(bg not in buf.text for bg in backgrounds)
    before = len(buf.parts)
    prompt.submitted(raw=True)
    submitted = "".join(buf.parts[before:])
    assert ROLE_STYLES[ROLE_USER][0] in submitted
