"""Web UI 鉴权：开页面不能陷入重定向循环，也不能在浏览器里报 unauthorized。

回归背景：``GET /?token=…`` 以前 303 到 ``/``，而 ``/`` 又因为 cookie 合法
再次 303 → 浏览器 ``ERR_TOO_MANY_REDIRECTS``；若浏览器拒绝 cookie，
第二次请求没有凭据 → ``{"error":"unauthorized"}``（就是用户看到的报错）。
"""

from __future__ import annotations

import argparse
import threading
import urllib.error
import urllib.request

import pytest

from krelcode.webui.server import DashboardHTTPServer
from krelcode.webui.store import DashboardStore

TOKEN = "TEST-TOKEN-123"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


@pytest.fixture()
def server(tmp_path):
    store = DashboardStore(tmp_path)
    instance = DashboardHTTPServer(("127.0.0.1", 0), store, TOKEN)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{instance.server_address[1]}"
    try:
        yield base
    finally:
        instance.shutdown()
        thread.join(timeout=5)


def _get(url: str, headers: dict[str, str] | None = None):
    opener = urllib.request.build_opener(_NoRedirect())
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with opener.open(request, timeout=5) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


def test_token_url_serves_page_without_redirect(server) -> None:
    status, headers, body = _get(f"{server}/?token={TOKEN}")
    assert status == 200, "开页面不能靠 303（会与 cookie 分支互踢成死循环）"
    assert "text/html" in headers.get("Content-Type", "")
    assert b"<!doctype html>" in body.lower()
    assert f"krelcode_observe={TOKEN}" in headers.get("Set-Cookie", "")


def test_cookie_serves_page_without_redirect_loop(server) -> None:
    status, headers, body = _get(
        f"{server}/", {"Cookie": f"krelcode_observe={TOKEN}"})
    assert status == 200
    assert b"<!doctype html>" in body.lower()
    assert headers.get("Set-Cookie") is None, "已带 cookie 时不该再下发/重定向"


def test_missing_credentials_is_unauthorized(server) -> None:
    status, _headers, body = _get(f"{server}/")
    assert status == 401
    assert b"unauthorized" in body


def test_wrong_token_is_unauthorized(server) -> None:
    status, _headers, _body = _get(f"{server}/?token=wrong")
    assert status == 401


def test_api_accepts_query_token_and_bearer(server) -> None:
    status, _headers, body = _get(f"{server}/api/v1/status?token={TOKEN}")
    assert status == 200 and b'"ok":true' in body
    status, _headers, body = _get(
        f"{server}/api/v1/status", {"Authorization": f"Bearer {TOKEN}"})
    assert status == 200 and b'"ok":true' in body


def test_static_asset_accepts_query_token(server) -> None:
    status, headers, body = _get(f"{server}/app.js?token={TOKEN}")
    assert status == 200 and "javascript" in headers.get("Content-Type", "")
    assert b"AUTH_TOKEN" in body, "页面脚本应把 URL token 带给后续请求"


def test_runs_without_events_are_not_reported_as_running(tmp_path) -> None:
    """没有事件的 run 不能永远显示 RUNNING（那正是"指标不对"的来源）。

    刚启动 → starting；超过宽限期（进程早已退出）→ stale；duration 置 0 由前端显示 —。
    """
    import json
    import time as time_module

    from krelcode.webui.store import IDLE_GRACE_SECONDS, DashboardStore

    runs_root = tmp_path / ".krelcode" / "observability" / "runs"
    run_dir = runs_root / "1700000000-aaaaaaaaaaaa"
    run_dir.mkdir(parents=True)
    base = {
        "run_id": run_dir.name,
        "workspace_root": str(tmp_path),
        "code_version": "0.81.0",
        "provider": "openai",
        "model": "deepseek-flash",
        "run_mode": "repl",
        "permission_mode": "default",
        "config_hash": "h",
        "tool_catalog_hash": "h",
    }
    (run_dir / "manifest.json").write_text(
        json.dumps({**base, "started_at": time_module.time()}),
        encoding="utf-8")
    store = DashboardStore(tmp_path)
    fresh = store.metrics(run_dir.name)
    assert fresh["status"] == "starting"
    assert fresh["has_events"] is False
    assert fresh["event_count"] == 0

    (run_dir / "manifest.json").write_text(
        json.dumps({
            **base,
            "started_at": time_module.time() - IDLE_GRACE_SECONDS - 60,
        }),
        encoding="utf-8")
    stale = store.metrics(run_dir.name)
    assert stale["status"] == "stale"
    assert stale["has_events"] is False


def test_run_with_events_reports_running_and_counts(tmp_path) -> None:
    import json
    import time as time_module

    from krelcode.webui.store import DashboardStore

    run_dir = tmp_path / ".krelcode" / "observability" / "runs" / "1700000001-bbbbbbbbbbbb"
    run_dir.mkdir(parents=True)
    started = time_module.time()
    (run_dir / "manifest.json").write_text(json.dumps({
        "run_id": run_dir.name, "started_at": started,
        "workspace_root": str(tmp_path), "code_version": "0.81.0",
        "provider": "openai", "model": "deepseek-flash", "run_mode": "repl",
        "permission_mode": "default", "config_hash": "h",
        "tool_catalog_hash": "h",
    }), encoding="utf-8")
    events = [{
        "run_id": run_dir.name, "sequence": 1, "timestamp": started + 1,
        "name": "llm_response_received", "kind": "model",
        "payload": {"usage": {"input_tokens": 120, "output_tokens": 30}},
    }, {
        "run_id": run_dir.name, "sequence": 2, "timestamp": started + 2,
        "name": "tool_call_completed", "kind": "tool",
        "payload": {"is_error": False},
    }]
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(item) for item in events) + "\n",
        encoding="utf-8")
    metrics = DashboardStore(tmp_path).metrics(run_dir.name)
    assert metrics["status"] == "running"
    assert metrics["has_events"] is True
    assert metrics["event_count"] == 2
    assert metrics["tool_calls"] == 1
    assert metrics["total_tokens"] == 150


def _run_dir(tmp_path, run_id: str, *, started: float, events: list[dict] | None = None):
    import json

    run_dir = tmp_path / ".krelcode" / "observability" / "runs" / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(json.dumps({
        "run_id": run_id, "started_at": started,
        "workspace_root": str(tmp_path), "code_version": "0.81.0",
        "provider": "openai", "model": "deepseek-flash", "run_mode": "repl",
        "permission_mode": "default", "config_hash": "h",
        "tool_catalog_hash": "h",
    }), encoding="utf-8")
    if events:
        (run_dir / "events.jsonl").write_text(
            "\n".join(json.dumps(item) for item in events) + "\n",
            encoding="utf-8")
    return run_dir


def test_api_merges_live_cli_state(tmp_path) -> None:
    """Web 端状态必须同步 CLI：同一 run 用内存里的实时状态覆盖磁盘推断。"""
    import json
    import time as time_module
    from http.cookiejar import CookieJar

    from krelcode.webui.server import DashboardHTTPServer
    from krelcode.webui.store import DashboardStore

    started = time_module.time()
    run_dir = _run_dir(tmp_path, "1700000002-cccccccccccc", started=started)
    live = {
        "run_id": run_dir.name, "status": "idle", "phase": "prepare",
        "turn_id": "t1", "session_id": "s1", "provider": "openai",
        "model": "deepseek-flash", "total_tokens": 4096, "messages": 12,
        "events": 34, "dropped_events": 0, "updated_at": started + 5,
    }
    store = DashboardStore(tmp_path)
    server = DashboardHTTPServer(
        ("127.0.0.1", 0), store, TOKEN, live_status=lambda: live)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        import urllib.request
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(CookieJar()))
        with opener.open(f"{base}/?token={TOKEN}", timeout=5):
            pass
        with opener.open(f"{base}/api/v1/runs/{run_dir.name}", timeout=5) as resp:
            payload = json.loads(resp.read())
    finally:
        server.shutdown()
    metrics = payload["metrics"]
    assert payload["live"]["status"] == "idle"
    assert metrics["live"] is True
    assert metrics["status"] == "idle", "不能用磁盘的 starting 覆盖 CLI 实时状态"
    assert metrics["total_tokens"] == 4096
    assert metrics["event_count"] == 34
    assert metrics["live_messages"] == 12


def test_api_without_live_provider_stays_disk_based(tmp_path) -> None:
    import time as time_module

    from krelcode.webui.store import DashboardStore

    started = time_module.time()
    _run_dir(tmp_path, "1700000003-dddddddddddd", started=started)
    metrics = DashboardStore(tmp_path).metrics("1700000003-dddddddddddd")
    assert metrics["status"] == "starting"
    assert metrics["has_events"] is False


def test_events_can_be_filtered_by_trace_and_key_events(tmp_path) -> None:
    """页面按 trace / 关键事件过滤：服务端必须支持同样的语义。"""
    import json
    import time as time_module
    from http.cookiejar import CookieJar

    from krelcode.webui.server import DashboardHTTPServer
    from krelcode.webui.store import DashboardStore

    started = time_module.time()
    run_id = "1700000004-eeeeeeeeeeee"
    _run_dir(tmp_path, run_id, started=started, events=[
        {"run_id": run_id, "sequence": 1, "timestamp": started + 1,
         "kind": "run", "name": "run_started", "trace_id": "trace-a",
         "turn_id": "t1", "payload": {}},
        {"run_id": run_id, "sequence": 2, "timestamp": started + 2,
         "kind": "model", "name": "llm_response_received", "trace_id": "trace-a",
         "turn_id": "t1", "payload": {}},
        {"run_id": run_id, "sequence": 3, "timestamp": started + 3,
         "kind": "tool", "name": "tool_call_completed", "trace_id": "trace-b",
         "turn_id": "t2", "payload": {}},
        {"run_id": run_id, "sequence": 4, "timestamp": started + 4,
         "kind": "error", "name": "error_occurred", "trace_id": "trace-b",
         "turn_id": "t2", "payload": {}},
    ])
    server = DashboardHTTPServer(
        ("127.0.0.1", 0), DashboardStore(tmp_path), TOKEN)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(CookieJar()))
    try:
        with opener.open(f"{base}/?token={TOKEN}", timeout=5):
            pass

        def get(path: str):
            with opener.open(f"{base}{path}", timeout=5) as resp:
                return json.loads(resp.read())

        all_events = get(f"/api/v1/runs/{run_id}/events?token={TOKEN}")["events"]
        assert len(all_events) == 4

        traced = get(
            f"/api/v1/runs/{run_id}/events?token={TOKEN}&trace=trace-a")["events"]
        assert [item["name"] for item in traced] == [
            "run_started", "llm_response_received"]

        keyed = get(
            f"/api/v1/runs/{run_id}/events?token={TOKEN}"
            "&names=tool_call_completed,error_occurred")["events"]
        assert [item["name"] for item in keyed] == [
            "tool_call_completed", "error_occurred"]

        traces = get(f"/api/v1/runs/{run_id}/traces?token={TOKEN}")["traces"]
        assert {item["trace_id"] for item in traces} == {"trace-a", "trace-b"}
        trace_b = next(item for item in traces if item["trace_id"] == "trace-b")
        assert trace_b["events"] == 2
        assert trace_b["errors"] == 1
        assert trace_b["turns"] == ["t2"]
    finally:
        server.shutdown()


def test_trace_tree_groups_run_trace_turn_step_span(tmp_path) -> None:
    """Trace 视图：run → trace → turn → step → span 的嵌套结构。"""
    import json
    import time as time_module
    from http.cookiejar import CookieJar

    from krelcode.webui.server import DashboardHTTPServer
    from krelcode.webui.store import DashboardStore

    started = time_module.time()
    run_id = "1700000005-ffffffffffff"
    _run_dir(tmp_path, run_id, started=started, events=[
        {"run_id": run_id, "sequence": 1, "timestamp": started + 1,
         "kind": "run", "name": "run_started", "trace_id": "trace-a",
         "turn_id": "t1", "step": 0, "span_id": "span-root", "payload": {}},
        {"run_id": run_id, "sequence": 2, "timestamp": started + 2,
         "kind": "model", "name": "llm_response_received", "trace_id": "trace-a",
         "turn_id": "t1", "step": 1, "span_id": "span-model",
         "parent_span_id": "span-root", "payload": {}},
        {"run_id": run_id, "sequence": 3, "timestamp": started + 3,
         "kind": "tool", "name": "tool_call_completed", "trace_id": "trace-a",
         "turn_id": "t1", "step": 1, "span_id": "span-tool",
         "parent_span_id": "span-root", "payload": {}},
    ])
    server = DashboardHTTPServer(
        ("127.0.0.1", 0), DashboardStore(tmp_path), TOKEN)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(CookieJar()))
    try:
        with opener.open(f"{base}/?token={TOKEN}", timeout=5):
            pass
        with opener.open(
            f"{base}/api/v1/runs/{run_id}/trace-tree?token={TOKEN}", timeout=5,
        ) as resp:
            payload = json.loads(resp.read())
    finally:
        server.shutdown()
    traces = payload["traces"]
    assert len(traces) == 1
    trace = traces[0]
    assert trace["trace_id"] == "trace-a"
    assert trace["events"] == 3
    assert [turn["turn_id"] for turn in trace["turns"]] == ["t1"]
    steps = trace["turns"][0]["steps"]
    assert [step["step"] for step in steps] == [0, 1]
    step_one = steps[1]
    assert step_one["events"] == 2
    span_ids = {span["span_id"] for span in step_one["spans"]}
    assert span_ids == {"span-model", "span-tool"}
    model_span = next(s for s in step_one["spans"] if s["span_id"] == "span-model")
    assert model_span["parent_span_id"] == "span-root"
    assert model_span["names"] == {"llm_response_received": 1}
    assert model_span["last_at"] >= model_span["first_at"]


def test_trace_tree_can_filter_one_trace(tmp_path) -> None:
    import json
    import time as time_module
    from http.cookiejar import CookieJar

    from krelcode.webui.server import DashboardHTTPServer
    from krelcode.webui.store import DashboardStore

    started = time_module.time()
    run_id = "1700000006-gggggggggggg"
    _run_dir(tmp_path, run_id, started=started, events=[
        {"run_id": run_id, "sequence": 1, "timestamp": started + 1,
         "kind": "run", "name": "run_started", "trace_id": "trace-a",
         "turn_id": "t1", "span_id": "s1", "payload": {}},
        {"run_id": run_id, "sequence": 2, "timestamp": started + 2,
         "kind": "run", "name": "run_started", "trace_id": "trace-b",
         "turn_id": "t2", "span_id": "s2", "payload": {}},
    ])
    server = DashboardHTTPServer(
        ("127.0.0.1", 0), DashboardStore(tmp_path), TOKEN)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(CookieJar()))
    try:
        with opener.open(f"{base}/?token={TOKEN}", timeout=5):
            pass
        with opener.open(
            f"{base}/api/v1/runs/{run_id}/trace-tree?token={TOKEN}&trace=trace-b",
            timeout=5,
        ) as resp:
            payload = json.loads(resp.read())
    finally:
        server.shutdown()
    assert [item["trace_id"] for item in payload["traces"]] == ["trace-b"]


def test_trace_tree_nests_spans_by_parent(tmp_path) -> None:
    """span 按 parent_span_id 真正嵌套，而不是按 step 平铺。"""
    import json
    import time as time_module
    from http.cookiejar import CookieJar

    from krelcode.webui.server import DashboardHTTPServer
    from krelcode.webui.store import DashboardStore

    started = time_module.time()
    run_id = "1700000007-hhhhhhhhhhhh"
    _run_dir(tmp_path, run_id, started=started, events=[
        {"run_id": run_id, "sequence": 1, "timestamp": started + 1,
         "kind": "run", "name": "run_started", "trace_id": "trace-a",
         "turn_id": "t1", "step": 1, "span_id": "root", "payload": {}},
        {"run_id": run_id, "sequence": 2, "timestamp": started + 2,
         "kind": "model", "name": "llm_response_received", "trace_id": "trace-a",
         "turn_id": "t1", "step": 1, "span_id": "child",
         "parent_span_id": "root", "payload": {}},
        {"run_id": run_id, "sequence": 3, "timestamp": started + 3,
         "kind": "tool", "name": "tool_call_completed", "trace_id": "trace-a",
         "turn_id": "t1", "step": 1, "span_id": "grandchild",
         "parent_span_id": "child", "payload": {}},
    ])
    server = DashboardHTTPServer(
        ("127.0.0.1", 0), DashboardStore(tmp_path), TOKEN)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(CookieJar()))
    try:
        with opener.open(f"{base}/?token={TOKEN}", timeout=5):
            pass
        with opener.open(
            f"{base}/api/v1/runs/{run_id}/trace-tree?token={TOKEN}", timeout=5,
        ) as resp:
            payload = json.loads(resp.read())
    finally:
        server.shutdown()
    spans = payload["traces"][0]["turns"][0]["steps"][0]["spans"]
    assert [span["span_id"] for span in spans] == ["root"], "只应有一个根 span"
    root = spans[0]
    assert [child["span_id"] for child in root["children"]] == ["child"]
    assert [item["span_id"] for item in root["children"][0]["children"]] == [
        "grandchild"]


def test_trace_tree_breaks_cycles_and_cross_step_parents(tmp_path) -> None:
    """父链成环或父 span 不在同一 step 时，降级为根（不进入死循环）。"""
    from krelcode.webui.event_filters import trace_tree

    events = [
        {"run_id": "r", "sequence": 1, "timestamp": 1.0, "kind": "model",
         "name": "a", "trace_id": "t", "turn_id": "u", "step": 1,
         "span_id": "x", "parent_span_id": "y"},
        {"run_id": "r", "sequence": 2, "timestamp": 2.0, "kind": "model",
         "name": "b", "trace_id": "t", "turn_id": "u", "step": 1,
         "span_id": "y", "parent_span_id": "x"},
        {"run_id": "r", "sequence": 3, "timestamp": 3.0, "kind": "model",
         "name": "c", "trace_id": "t", "turn_id": "u", "step": 2,
         "span_id": "z", "parent_span_id": "x"},
    ]
    spans_step_1 = trace_tree(events)[0]["turns"][0]["steps"][0]["spans"]
    assert {span["span_id"] for span in spans_step_1} == {"x", "y"}
    spans_step_2 = trace_tree(events)[0]["turns"][0]["steps"][1]["spans"]
    assert [span["span_id"] for span in spans_step_2] == ["z"], (
        "父 span 在别的 step：作为该 step 的根，而不是悬挂丢失")


def _fetch(url: str, opener) -> tuple[int, dict, bytes]:
    try:
        with opener.open(url, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def test_trace_export_is_a_downloadable_attachment(tmp_path) -> None:
    """按 trace 导出：Content-Disposition 附件 + 结构化 JSON（可贴进 issue）。"""
    import json
    import time as time_module
    from http.cookiejar import CookieJar

    from krelcode.webui.server import DashboardHTTPServer
    from krelcode.webui.store import DashboardStore

    started = time_module.time()
    run_id = "1700000008-iiiiiiiiiiii"
    _run_dir(tmp_path, run_id, started=started, events=[
        {"run_id": run_id, "sequence": 1, "timestamp": started + 1,
         "kind": "run", "name": "run_started", "trace_id": "trace-a",
         "turn_id": "t1", "step": 1, "span_id": "root", "payload": {"k": "v"}},
    ])
    server = DashboardHTTPServer(
        ("127.0.0.1", 0), DashboardStore(tmp_path), TOKEN)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(CookieJar()))
    try:
        _fetch(f"{base}/?token={TOKEN}", opener)
        status, headers, body = _fetch(
            f"{base}/api/v1/runs/{run_id}/trace-tree"
            f"?token={TOKEN}&trace=trace-a&format=json", opener)
        events_status, events_headers, events_body = _fetch(
            f"{base}/api/v1/runs/{run_id}/events"
            f"?token={TOKEN}&format=jsonl", opener)
    finally:
        server.shutdown()
    assert status == 200
    assert "attachment" in headers.get("Content-Disposition", "")
    assert "krelcode-" in headers.get("Content-Disposition", "")
    payload = json.loads(body)
    assert payload["run_id"] == run_id
    assert payload["trace"] == "trace-a"
    assert payload["schema_version"] >= 1
    assert payload["traces"][0]["trace_id"] == "trace-a"
    assert payload["traces"][0]["turns"][0]["steps"][0]["spans"][0][
        "span_id"] == "root"
    assert events_status == 200
    assert "attachment" in events_headers.get("Content-Disposition", "")
    lines = [line for line in events_body.decode().splitlines() if line]
    assert len(lines) == 1 and json.loads(lines[0])["name"] == "run_started"


def test_export_filename_is_sanitized(tmp_path) -> None:
    from krelcode.webui.server import _export_name

    name = _export_name("../../etc/passwd", "trace/../x", "trace")
    assert "/" not in name and ".." not in name
    assert name.endswith(".json")


def test_trace_tree_links_to_timeline_highlight() -> None:
    """Trace 树点 span 后：时间线按 trace 过滤 + 高亮该 span 并滚动定位。

    前端行为无法在 pytest 里跑浏览器，这里对产物做冒烟断言（字符串级），
    防止联动代码被后续重构悄悄删掉。
    """
    import pathlib

    root = pathlib.Path(__file__).parent.parent / "src" / "krelcode" / "webui"
    app_js = (root / "static" / "app.js").read_text(encoding="utf-8")
    css = (root / "static" / "style.css").read_text(encoding="utf-8")

    assert "highlightSpan" in app_js, "缺少 span 高亮状态"
    assert "event.span_id === state.highlightSpan" in app_js
    assert 'row.classList.add("highlight")' in app_js
    assert "scrollIntoView({ block: \"center\" })" in app_js, "需要滚动定位到 span"
    # 点击 span 时同时设置 trace 过滤并切到时间线
    assert "state.highlightSpan = span ? span.span_id : \"\"" in app_js
    assert 'switchTab("timeline")' in app_js
    # 切换筛选/run 时高亮必须被清掉，避免指向不存在的 span
    # 三处清理：trace 下拉、kind 过滤；换 run 时改为从 hash 目标重置
    assert app_js.count("state.highlightSpan = \"\"") >= 2
    assert "state.highlightSpan = target.span" in app_js
    assert ".event-row.highlight" in css


def test_timeline_row_links_back_to_trace_tree() -> None:
    """反向联动：时间线行点击要在 Trace 树里定位同一个 span（冒烟断言）。"""
    import pathlib

    root = pathlib.Path(__file__).parent.parent / "src" / "krelcode" / "webui"
    app_js = (root / "static" / "app.js").read_text(encoding="utf-8")
    css = (root / "static" / "style.css").read_text(encoding="utf-8")

    # 行点击设置 highlightSpan/highlightTrace，并用缓存的树重绘定位
    assert "点击在 Trace 树中定位该 span" in app_js
    assert "renderTraceTreeFromCache()" in app_js
    assert 'browserEvent.target.closest("details, pre, summary, .trace-badge")' in app_js
    # 树节点高亮 + 自动滚动
    assert 'span.span_id === state.highlightSpan' in app_js
    assert "tree-highlight" in app_js and ".tree-row.tree-highlight" in css
    assert 'root.querySelector(".tree-highlight")' in app_js
    # trace 徽章点击改为跳转 Trace 树
    assert 'switchTab("trace-tree")' in app_js


def test_webui_keeps_swiss_tokens_and_accessible_tree_controls() -> None:
    """视觉方向与非图标化折叠交互不能被后续改版悄悄破坏。"""
    import pathlib

    root = pathlib.Path(__file__).parent.parent / "src" / "krelcode" / "webui"
    app_js = (root / "static" / "app.js").read_text(encoding="utf-8")
    css = (root / "static" / "style.css").read_text(encoding="utf-8")
    page = (root / "static" / "index.html").read_text(encoding="utf-8")

    assert "--paper: #f7f7f8" in css
    assert "--accent: #e4002b" in css
    assert "linear-gradient(" not in css
    assert all(glyph not in page + app_js for glyph in "↻▾▸⚠")
    assert "row.tabIndex = 0" in app_js
    assert 'row.setAttribute("aria-expanded", "true")' in app_js
    assert ".tree-row.clickable .tree-caret::before" in css


def _bundle_events(run_id: str) -> list[dict]:
    import time as time_module

    started = time_module.time()
    return [
        {"run_id": run_id, "sequence": 1, "timestamp": started + 1,
         "kind": "run", "name": "run_started", "trace_id": "ok-trace",
         "turn_id": "t1", "step": 1, "span_id": "s1", "payload": {"a": "1"}},
        {"run_id": run_id, "sequence": 2, "timestamp": started + 2,
         "kind": "model", "name": "llm_response_received", "trace_id": "ok-trace",
         "turn_id": "t1", "step": 1, "span_id": "s1", "payload": {"usage": {"input_tokens": 10}}},
        {"run_id": run_id, "sequence": 3, "timestamp": started + 3,
         "kind": "run", "name": "run_started", "trace_id": "bad-trace",
         "turn_id": "t2", "step": 1, "span_id": "s2", "payload": {"goal": "排查"}},
        {"run_id": run_id, "sequence": 4, "timestamp": started + 4,
         "kind": "tool", "name": "tool_call_started", "trace_id": "bad-trace",
         "turn_id": "t2", "step": 1, "span_id": "s2", "payload": {"tool": "run_command"}},
        {"run_id": run_id, "sequence": 5, "timestamp": started + 5,
         "kind": "error", "name": "error_occurred", "trace_id": "bad-trace",
         "turn_id": "t2", "step": 1, "span_id": "s2",
         "payload": {"error": "pytest 失败", "context": "verify"}},
    ]


def test_failure_bundle_keeps_only_failing_traces() -> None:
    """最小复现包：只含 errors>0 的链路，带 payload，并说明截断情况。"""
    from krelcode.webui.failure_bundle import build_failure_bundle

    run_id = "1700000009-jjjjjjjjjjjj"
    bundle = build_failure_bundle(
        run_id=run_id, events=_bundle_events(run_id),
        manifest={"model": "deepseek-flash"}, metrics={"errors": 1})
    assert bundle["kind"] == "krelcode.failure_bundle"
    assert bundle["run_id"] == run_id
    assert [trace["trace_id"] for trace in bundle["traces"]] == ["bad-trace"]
    names = [event["name"] for event in bundle["events"]]
    assert names == ["run_started", "tool_call_started", "error_occurred"], (
        "只带出链路事件，健康链路整条排除")
    error_event = next(e for e in bundle["events"] if e["kind"] == "error")
    assert error_event["payload"]["error"] == "pytest 失败", "必须带 payload 才能复现"
    counters = bundle["counters"]
    assert counters["events_total"] == 5
    assert counters["events_included"] == 3
    assert counters["traces_failed"] == 1
    assert counters["truncated"] is False
    assert "脱敏" in bundle["payload_policy"]


def test_failure_bundle_truncates_and_flags_it() -> None:
    from krelcode.webui.failure_bundle import build_failure_bundle

    run_id = "1700000010-kkkkkkkkkkkk"
    events = _bundle_events(run_id) + [
        {"run_id": run_id, "sequence": 6 + index, "timestamp": 100 + index,
         "kind": "tool", "name": "tool_call_completed", "trace_id": "bad-trace",
         "turn_id": "t2", "step": 1, "span_id": "s3",
         "payload": {"output": "x" * 500}}
        for index in range(50)
    ]
    bundle = build_failure_bundle(
        run_id=run_id, events=events, max_payload_chars=200,
        extra_keys=("output",))
    assert bundle["counters"]["truncated"] is True
    assert any(event["kind"] == "error" for event in bundle["events"]), (
        "截断时也必须保留错误事件本身")


def test_failure_bundle_downloads_as_attachment(tmp_path) -> None:
    import json
    import time as time_module
    from http.cookiejar import CookieJar

    from krelcode.webui.server import DashboardHTTPServer
    from krelcode.webui.store import DashboardStore

    started = time_module.time()
    run_id = "1700000011-llllllllllll"
    _run_dir(tmp_path, run_id, started=started, events=_bundle_events(run_id))
    server = DashboardHTTPServer(
        ("127.0.0.1", 0), DashboardStore(tmp_path), TOKEN)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(CookieJar()))
    try:
        _fetch(f"{base}/?token={TOKEN}", opener)
        status, headers, body = _fetch(
            f"{base}/api/v1/runs/{run_id}/failure-bundle?token={TOKEN}", opener)
    finally:
        server.shutdown()
    assert status == 200
    assert "failure-bundle" in headers.get("Content-Disposition", "")
    payload = json.loads(body)
    assert payload["counters"]["traces_failed"] == 1


def test_webui_docs_track_the_shipped_api() -> None:
    """文档与行为同步：面板接口/过滤/导出变了，文档必须跟上（AGENTS.md §5）。"""
    import pathlib

    root = pathlib.Path(__file__).parent.parent
    doc = (root / "docs" / "webui-observability.md").read_text(encoding="utf-8")
    readme = (root / "README.md").read_text(encoding="utf-8")

    assert "docs/webui-observability.md" in readme, "README 必须能点进这份文档"
    for endpoint in (
        "/api/v1/status",
        "/api/v1/runs/<id>/events",
        "/api/v1/runs/<id>/trace-tree",
        "/api/v1/runs/<id>/failure-bundle",
        "/api/v1/runs/<id>/stream",
    ):
        assert endpoint in doc, f"文档缺少接口: {endpoint}"
    # 过滤参数与导出格式
    for token in ("kinds", "names", "trace", "turn", "format=jsonl"):
        assert token in doc
    # 状态语义（用户最容易误解的部分）
    for token in ("starting", "stale", "NO EVENTS", "idle", "running"):
        assert token in doc, f"文档缺少状态说明: {token}"
    # 失败快照的判定与有界策略
    for token in ("400 事件", "200KB", "truncated", "脱敏"):
        assert token in doc
    # 失败快照的字段级白名单
    for token in ("[webui].failure_bundle_keys", "always_denied", "opt_in_content",
                  "payload_fields_dropped", "2000 字符"):
        assert token in doc, f"文档缺少 payload 白名单说明: {token}"
    # 位置可分享（URL hash）
    for token in ("#run=", "&trace=", "&span=", "replaceState", "hashchange"):
        assert token in doc, f"文档缺少 hash 定位说明: {token}"


def test_webui_hash_keeps_location_shareable() -> None:
    """URL hash 定位：run/trace/span/tab 写进地址栏，可直接把位置发给别人。"""
    import pathlib

    app = (
        pathlib.Path(__file__).parent.parent
        / "src" / "krelcode" / "webui" / "static" / "app.js"
    ).read_text(encoding="utf-8")

    # 读：四个键都从 hash 解析
    assert 'params.get("run")' in app
    assert 'params.get("trace")' in app
    assert 'params.get("span")' in app
    assert 'params.get("tab")' in app
    # 写：replaceState（不产生历史条目），且空状态回到无 hash
    assert "history.replaceState" in app
    assert "if (location.hash === (hash ? `#${hash}` : \"\")) return;" in app
    # 载入时应用 hash，同一页面内 hashchange 也生效
    assert "applyLocationState(true);" in app
    assert 'window.addEventListener("hashchange"' in app
    # 导航点都要写回（切 tab / trace 过滤 / 树点 span / 时间线点行 / 徽章 / 选 run）
    assert app.count("writeLocationState();") >= 6
    # hash 里的位置要带进 selectRun，否则刷新后 trace/span 丢失
    assert "selectRun(wanted.run, wanted)" in app
    assert "state.traceFilter = target.trace" in app
    assert "state.highlightSpan = target.span" in app


def test_failure_bundle_payload_whitelist() -> None:
    """字段级白名单：诊断元信息带出，凭据与整段正文一律不带。"""
    from krelcode.webui.failure_bundle import build_failure_bundle

    run_id = "1700000012-mmmmmmmmmmmm"
    events = [{
        "run_id": run_id, "sequence": 1, "timestamp": 1.0,
        "kind": "error", "name": "error_occurred", "trace_id": "t", "step": 1,
        "span_id": "s", "payload": {
            "error": "command failed",
            "exit_code": 2,
            "command": "pytest -q",
            "cwd": "/repo",
            "api_key": "sk-live-should-never-leak",
            "Authorization": "Bearer abc123",
            "cookies": {"sid": "x"},
            "stdout": "用户正文" * 600,
            "content": "整段 prompt",
            "meta": {
                "provider": "deepseek",
                "headers": {"Authorization": "Bearer nested"},
                "note": "随便一个未登记字段",
            },
            "unknown_field": "也不带",
        },
    }]
    bundle = build_failure_bundle(run_id=run_id, events=events)
    payload = bundle["events"][0]["payload"]
    assert payload["error"] == "command failed"
    assert payload["exit_code"] == 2 and payload["command"] == "pytest -q"
    for leaked in ("api_key", "Authorization", "cookies", "stdout", "content",
                   "unknown_field"):
        assert leaked not in payload, f"白名单必须挡住 {leaked}"
    assert payload["meta"] == {"provider": "deepseek"}, "嵌套层同样过滤"
    assert bundle["payload_whitelist"]["dropped_fields"]["stdout"] == 1
    assert "api_key" in bundle["payload_whitelist"]["always_denied"]
    assert "stdout" in bundle["payload_whitelist"]["opt_in_content"]
    assert bundle["counters"]["payload_fields_dropped"] >= 6
    # 即使显式放行，凭据类字段也拒绝
    forced = build_failure_bundle(
        run_id=run_id, events=events, extra_keys=("api_key", "stdout"))
    payload = forced["events"][0]["payload"]
    assert "api_key" not in payload, "always_denied 不可被 extra_keys 覆盖"
    assert payload["stdout"].endswith("…"), "放行后仍按长度截断"
    # 未放行时不带正文
    assert "stdout" not in payload_unforced(bundle)


def payload_unforced(bundle: dict) -> dict:
    return dict(bundle["events"][0]["payload"])


def test_failure_bundle_extra_keys_from_config() -> None:
    """``[webui].failure_bundle_keys`` 追加放行字段，凭据仍被拒。"""
    from krelcode.webui.service import WebUIOptions

    options = WebUIOptions.from_args_and_config(
        argparse.Namespace(webui=True),
        {"webui": {"failure_bundle_keys": ["output", "api_key", "output", " "]}},
        interactive=True,
    )
    assert options.failure_bundle_keys == ("output", "api_key")
