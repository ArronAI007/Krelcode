from __future__ import annotations

from krelcode.interfaces.ui.tui.interactive import ApprovalOverlay, ChoiceOverlay, HelpOverlay, SessionTreeOverlay, TreeRow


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
    approval.detail = "\n".join(f"line {index}" for index in range(20))
    rendered = "\n".join(approval.render(80, 10))
    assert "审批" in rendered
    assert "拒绝" in rendered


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
    assert tree.show_all is False


def test_tree_overlay_select_schedules_tree_switch() -> None:
    import asyncio
    from krelcode.interfaces.ui.tui.overlay_actions import tree_overlay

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


def test_model_picker_search_filters_and_selects_global_index() -> None:
    picker = ChoiceOverlay(
        "model", "Models", ("openai/gpt-4o", "anthropic/claude"), searchable=True)
    picker.handle_key("/")
    for char in "claude":
        picker.handle_key(char)
    assert picker.filtered == ("anthropic/claude",)
    assert picker.handle_key("enter") == "select:1"


def test_session_tree_search_filters_rows() -> None:
    tree = SessionTreeOverlay(rows=(
        TreeRow("a", "alpha"),
        TreeRow("b", "beta"),
    ))
    tree.handle_key("/")
    for char in "alp":
        tree.handle_key(char)
    rendered = "\n".join(tree.render(80, 10))
    assert "alpha" in rendered
    assert "beta" not in rendered


def test_tree_switch_reports_error_and_refreshes() -> None:
    import asyncio
    from krelcode.interfaces.ui.tui.overlay_actions import schedule_tree_switch

    class Controller:
        async def execute_command(self, command):
            raise RuntimeError("boom")

    async def scenario():
        emitted = []
        refreshed = []
        assert schedule_tree_switch(
            Controller(), 2, emit=emitted.append,
            refresh=lambda: refreshed.append(True)) is True
        await asyncio.sleep(0)
        assert "切换失败" in emitted[0]
        assert refreshed == [True]

    asyncio.run(scenario())


def test_choice_overlay_clamps_selected_after_filter_change() -> None:
    picker = ChoiceOverlay(
        "model", "Models", ("alpha", "beta", "gamma"), selected=2,
        searchable=True)
    picker.handle_key("/")
    picker.handle_key("a")
    picker.clamp_selected()
    assert picker.current in picker.filtered
    assert picker.selected < len(picker.filtered)


def test_session_tree_selects_current_branch_and_enter_search() -> None:
    tree = SessionTreeOverlay(
        rows=(TreeRow("a", "alpha"), TreeRow("b", "beta")),
        current="b",
    )
    assert tree.selected == 1
    tree.handle_key("/")
    for char in "alp":
        tree.handle_key(char)
    assert tree.handle_key("enter") == "select:a"


def test_approval_queue_has_independent_scroll() -> None:
    approval = ApprovalOverlay(
        detail="detail",
        queue=tuple(f"item {index}" for index in range(6)),
    )
    first = "\n".join(approval.render(80, 14))
    assert "item 0" in first
    assert "item 5" not in first
    approval.handle_key("]")
    second = "\n".join(approval.render(80, 14))
    assert "item 1" in second
    assert "item 0" not in second


def test_model_discovery_preserves_current_selection() -> None:
    import asyncio
    from krelcode.interfaces.ui.tui.command_overlays import schedule_model_discovery

    class Catalog:
        def __call__(self, **kwargs):
            return ("a", "b", "c", "d")

    async def scenario():
        overlay = ChoiceOverlay(
            "model", "Models", ("a", "b", "c"), selected=2, searchable=True)
        schedule_model_discovery(
            Catalog(), overlay, "a", lambda: None)
        await asyncio.sleep(0.05)
        assert overlay.current == "c"
        assert overlay.selected == 2

    asyncio.run(scenario())


def test_model_discovery_waits_for_existing_task() -> None:
    import asyncio
    from krelcode.interfaces.ui.tui.command_overlays import schedule_model_discovery

    class Catalog:
        def __call__(self, **_kwargs):
            return ("a", "b")

    class Slot:
        model_discovery_task = None

    async def scenario():
        slot = Slot()
        slot.model_discovery_task = asyncio.create_task(asyncio.sleep(0.01))
        overlay = ChoiceOverlay("model", "Models", ("a",), searchable=True)
        schedule_model_discovery(
            Catalog(), overlay, "a", lambda: None, task_slot=slot)
        await asyncio.sleep(0.05)
        assert overlay.options == ("a", "b")

    asyncio.run(scenario())
