from __future__ import annotations

from krelcode.ui.tui.interactive import (
    ApprovalOverlay,
    ChoiceOverlay,
    HelpOverlay,
    SessionTreeOverlay,
    TreeRow,
)


def test_model_choice_keys_select_and_cancel() -> None:
    picker = ChoiceOverlay("model", "Models", ("a", "b"))
    assert picker.handle_key("down") == ""
    assert picker.current == "b"
    assert picker.handle_key("enter") == "select:1"
    assert picker.handle_key("escape") == "close"
    assert picker.active is False


def test_approval_keys_have_deny_first_focus() -> None:
    approval = ApprovalOverlay()
    assert approval.selected == 0
    assert approval.handle_key("a") == "always"
    assert approval.handle_key("y") == "approve"
    assert approval.handle_key("n") == "reject"
    assert approval.handle_key("enter") == "reject"
    assert approval.handle_key("q") == "reject"
    assert "审批" in "\n".join(approval.render(80, 10))


def test_help_overlay_search_and_scroll() -> None:
    help_overlay = HelpOverlay(lines=("alpha", "beta", "alphabet"))
    help_overlay.handle_key("/")
    for char in "alph":
        help_overlay.handle_key(char)
    assert help_overlay.query == "alph"
    assert help_overlay.render(80, 5) == ["alpha", "alphabet", " 搜索: alph"]


def test_session_tree_folds_and_filters() -> None:
    tree = SessionTreeOverlay(rows=(
        TreeRow("root", "root"),
        TreeRow("child", "child", 1, "root"),
    ))
    assert "root" in tree.render(80, 10)[0]
    tree.handle_key("left")
    rendered = "\\n".join(tree.render(80, 10))
    assert "child" not in rendered
    tree.handle_key("right")
    assert "child" in "\\n".join(tree.render(80, 10))
    tree.handle_key("tab")
    assert tree.show_all


def test_tree_overlay_select_schedules_tree_switch() -> None:
    import asyncio
    from krelcode.ui.tui.overlay_actions import tree_overlay

    class Controller:
        calls = []

        async def execute_command(self, command):
            self.calls.append(command)
            class Result:
                output = ("switched",)
            return Result()

    async def scenario():
        controller = Controller()
        emitted = []
        overlay = tree_overlay(
            (TreeRow("s1", "session one"),), controller, emitted.append)
        overlay.handle_key("enter")
        await asyncio.sleep(0)
        assert controller.calls == ["/tree 1"]
        assert emitted == ["switched\n"]

    asyncio.run(scenario())
