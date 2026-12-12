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
