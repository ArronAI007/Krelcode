"""Web UI 鉴权：开页面不能陷入重定向循环，也不能在浏览器里报 unauthorized。

回归背景：``GET /?token=…`` 以前 303 到 ``/``，而 ``/`` 又因为 cookie 合法
再次 303 → 浏览器 ``ERR_TOO_MANY_REDIRECTS``；若浏览器拒绝 cookie，
第二次请求没有凭据 → ``{"error":"unauthorized"}``（就是用户看到的报错）。
"""

from __future__ import annotations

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
