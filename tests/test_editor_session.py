from __future__ import annotations

from krelcode.interfaces.ui.tui.editor_session import EditSession


def test_undo_redo_round_trips_text_and_cursor() -> None:
    session = EditSession()
    session.insert("abc")
    assert (session.buffer.text, session.buffer.cursor) == ("abc", 3)

    assert session.undo() is True
    assert session.buffer.text == ""
    assert session.undo() is False
    assert session.redo() is True
    assert session.buffer.text == "abc"


def test_kill_and_yank_share_the_kill_ring() -> None:
    session = EditSession()
    session.buffer.set_text("hello world", 5)
    assert session.kill_to_end() is True
    assert session.buffer.text == "hello"
    assert session.kill_ring.peek() == " world"

    assert session.yank() is True
    assert session.buffer.text == "hello world"
    assert session.buffer.cursor == len("hello world")


def test_kill_to_start_does_not_delete_previous_lines() -> None:
    session = EditSession()
    session.buffer.set_text("first\nsecond", len("first\nsec"))
    assert session.kill_to_start() is True
    assert session.buffer.text == "first\nond"


def test_large_paste_uses_pi_marker_and_expands() -> None:
    session = EditSession()
    pasted = "\n".join(f"line {index}" for index in range(11))
    session.paste(pasted)
    assert session.buffer.text == "[paste #1 +11 lines]"
    assert session.expanded_text() == pasted

    assert session.backspace() is True
    assert session.buffer.text == ""


def test_small_multiline_paste_stays_editable() -> None:
    session = EditSession()
    session.paste("one\ntwo")
    assert session.buffer.text == "one\ntwo"
    assert session.expanded_text() == "one\ntwo"


def test_visual_click_moves_cursor_to_wrapped_cell() -> None:
    session = EditSession()
    session.buffer.set_text("abcdefghij")
    assert session.set_cursor_visual(1, 2, width=4) is True
    assert session.buffer.cursor == 6


def test_visual_click_accounts_for_hanging_prompt_indent() -> None:
    session = EditSession()
    session._input_indent = 2
    session.buffer.set_text("hello world again")
    assert session.set_cursor_visual(1, 5, width=11) is True
    assert session.buffer.cursor == 9


def test_visual_up_down_moves_within_wrapped_input() -> None:
    session = EditSession()
    session._input_indent = 2
    session.buffer.set_text("hello world again")
    assert session.move_visual(-1, width=11) is True
    assert session.buffer.cursor == len("hello world")
    assert session.move_visual(1, width=11) is True
    assert session.buffer.cursor == len("hello world again")


def test_click_input_cursor_uses_prompt_hit_test() -> None:
    from krelcode.interfaces.ui.tui.editor_session import click_input_cursor
    from krelcode.interfaces.ui.tui.mouse import MouseEvent

    class Prompt:
        def input_click(self, event):
            return 0, 3

    session = EditSession()
    session.buffer.set_text("abcdef")
    event = MouseEvent(0, 4, 10, pressed=True)
    assert click_input_cursor(session, Prompt(), event, columns=80) is True
    assert session.buffer.cursor == 3


def test_jump_to_character_forward_and_backward() -> None:
    session = EditSession()
    session.buffer.set_text("abcXdefXghi", 2)
    assert session.jump_to("X", "forward") is True
    assert session.buffer.cursor == 3

    session.buffer.set_text("abcXdefXghi", 8)
    assert session.jump_to("X", "backward") is True
    assert session.buffer.cursor == 7


def test_page_scroll_moves_by_visible_page() -> None:
    session = EditSession()
    session.buffer.set_text("\n".join(f"line {index}" for index in range(30)))
    session.buffer.cursor = 0
    assert session.page_scroll(1, 80, 24) is True
    assert session.buffer.cursor > 0


def test_typing_undo_coalesces_per_word() -> None:
    session = EditSession()
    for char in "abc def":
        session.insert(char)
    assert session.undo() is True
    assert session.buffer.text == "abc"
    assert session.undo() is True
    assert session.buffer.text == ""
