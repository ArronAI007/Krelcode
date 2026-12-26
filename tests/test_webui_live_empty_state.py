"""Live Timeline 空态必须区分「没有 run / 会话空闲 / run 无事件 / 请求失败」。

前端无法在 pytest 里跑浏览器，这里沿用 `test_webui_auth.py` 的产物级冒烟断言：
检查 `app.js` / `index.html` / `style.css` 是否实现了四态区分，并确认文案覆盖的
状态词与后端 `DashboardStore.metrics()` 实际会产出的状态一一对应。

背景：`ObservabilitySink` 启动时只写 manifest，事件是 emit 一条写一条，而
Live Timeline 只读磁盘 journal。于是「起了 CLI 停在提示符」「run 启动后没发消息」
「服务读的是另一个 workspace」「token 失效」四种情况在旧实现里都会显示同一句
"等待 Agent 事件…"，看起来像卡死（见 docs/agent-observability.md）。
"""

from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC = ROOT / "src" / "krelcode" / "interfaces" / "webui" / "static"


def _app_js() -> str:
    return (STATIC / "app.js").read_text(encoding="utf-8")


def test_empty_state_helper_exists_and_covers_every_status() -> None:
    app_js = _app_js()
    assert "function timelineEmptyText()" in app_js, "缺少空态判定函数"
    for status in ("idle", "running", "starting", "stale"):
        assert re.search(rf'status === "{status}"', app_js), (
            f"空态没有处理后端状态 {status!r}")


def test_empty_state_messages_name_the_actual_cause() -> None:
    app_js = _app_js()
    assert "会话空闲" in app_js, "空闲会话必须与「没有事件」区分开"
    assert "该工作区还没有 Agent run" in app_js, "无 run 时应指向 workspace"
    assert "等待首个事件落盘" in app_js, "运行中应提示等待首个事件"
    assert "未发送消息" in app_js, "无事件的 run 应给出可能原因"
    assert "有事件，但未能加载到时间线" in app_js, (
        "磁盘有事件但读不回来时，不能谎称「没有事件」")


def test_timeline_uses_the_helper_for_empty_state() -> None:
    app_js = _app_js()
    assert "timelineEmptyText()" in app_js
    # 不再对"无事件"直接写死文案
    assert 'state.events.length ? "当前筛选无事件" : "等待 Agent 事件…"' not in app_js


def test_request_failures_are_kept_in_the_panel_not_only_as_toast() -> None:
    app_js = _app_js()
    assert "state.lastError" in app_js
    assert "state.lastError = `Run 列表加载失败" in app_js
    assert "state.lastError = `Run 加载失败" in app_js
    # 失败后必须重绘时间线与 run 列表，否则错误只留在会自动消失的 toast 里
    assert app_js.count("renderTimeline();") >= 3
    assert "renderRuns();" in app_js


def test_server_workspace_is_visible_for_manual_verification() -> None:
    index_html = (STATIC / "index.html").read_text(encoding="utf-8")
    app_js = _app_js()
    assert 'id="server-workspace"' in index_html, "侧栏应显示服务端 workspace"
    assert "state.workspace = String(status.workspace" in app_js
    assert '"server-workspace"' in app_js
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert "white-space: pre-line" in css, "空态文案含换行，需要 pre-line 才能显示"


def test_trace_tree_is_a_first_class_tab() -> None:
    """Trace 树必须有独立标签页；此前只能从 Semantic Trace 点 span 进入。"""
    index_html = (STATIC / "index.html").read_text(encoding="utf-8")
    app_js = _app_js()
    assert 'data-tab="trace-tree"' in index_html, "标签栏缺少 Trace Tree"
    assert 'id="panel-trace-tree"' in index_html
    # 标签顺序：紧跟 Semantic Trace，便于对照语义树看原始链路
    assert index_html.index('data-tab="trace"') < index_html.index(
        'data-tab="trace-tree"') < index_html.index('data-tab="health"')
    # 仍保留从语义树跳转的能力
    assert 'switchTab("trace-tree")' in app_js
    # 无 run / 请求失败时也要给空态说明，而不是写死"等待 Agent 事件…"
    assert ': "等待 Agent 事件…"' not in app_js


def test_trace_tree_empty_state_reuses_the_shared_hint() -> None:
    app_js = _app_js()
    assert 'traces.length ? "当前 trace 无事件" : timelineEmptyText()' in app_js
    assert "Trace 树加载失败" in app_js


def test_context_source_labels_cannot_overlap_the_bars() -> None:
    """Context Sources 的长来源名（tool_playbook:tool:list_skill_resources）会压到进度条。

    标签列必须允许收缩并省略号截断，进度条列必须有 min-width: 0，否则 grid 的
    auto 最小尺寸会让文字溢出到下一列。
    """
    app_js = _app_js()
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert 'make("span", "source-name", name)' in app_js
    assert "label.title = name" in app_js
    assert ".source-name { min-width: 0; overflow: hidden; text-overflow: ellipsis;" in css
    assert "minmax(0, 168px)" in css
    assert ".source-track { min-width: 0;" in css
    assert ".source-row .value { text-align: right;" in css


def test_tools_panel_uses_a_wrapping_form_not_the_kv_grid() -> None:
    """Tools 控制面曾复用 .kv（1fr auto 两列）：按钮被挤成竖排文字并互相重叠。

    表单必须换成会换行的 flex 布局，按钮保持 nowrap，输入框有合理宽度。
    """
    index_html = (STATIC / "index.html").read_text(encoding="utf-8")
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    tools_panel = index_html[
        index_html.index('id="panel-tools"'):index_html.index('id="panel-experiments"')]
    assert 'class="control-form"' in tools_panel
    assert 'id="tool-policy-form" class="control-form"' in tools_panel
    assert 'class="kv"' not in tools_panel.split("tool-catalog")[0], (
        "Tools 面板的表单不能再套 .kv 两列网格")
    # 文本按钮不能再用固定 28px 的 .icon-button（那正是被挤成竖排的原因）
    for button_id in ("rotate-tenant", "rotate-role", "load-control-audit",
                      "export-control-audit"):
        assert f'id="{button_id}" class="ghost-button"' in tools_panel
    assert ".control-form { display: flex; flex-wrap: wrap;" in css
    assert ".ghost-button {" in css and "white-space: nowrap;" in css
    assert ".control-form .field {" in css and "white-space: nowrap;" in css


def test_status_vocabulary_matches_backend_store() -> None:
    """前端空态依赖的状态词必须与后端实际产出的集合一致。"""
    store = (ROOT / "src" / "krelcode" / "interfaces" / "webui" / "store.py").read_text(
        encoding="utf-8")
    produced: set[str] = set()
    for line in store.splitlines():
        if re.search(r"\bstatus = ", line):
            produced.update(re.findall(r'"([a-z_]+)"', line))
    assert produced == {
        "running", "completed", "cancelled", "failed", "starting", "stale",
    }, produced
    app_js = _app_js()
    # 空态必须为正/终态都有兜底文案（不是 undefined 或空白）
    assert "该 run 没有事件（可能未发送消息，或进程已退出）" in app_js
