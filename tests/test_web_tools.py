from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.web.http import RawHttpResponse, SafeHttpClient, UnsafeUrlError, WebResponseError
from krelcode.execution.web.tools import BraveSearchBackend, WebFetchTool, WebOptions, WebRuntime, WebSearchService, WebSearchTool


GLOBAL = "93.184.216.34"


def run(coro):
    return asyncio.run(coro)


def client(transport, **kwargs):
    return SafeHttpClient(
        resolver=lambda host, port: [GLOBAL],
        transport=transport,
        **kwargs,
    )


def response(url: str, body: bytes = b"<html><head><title>T</title></head>"
             b"<body><h1>Hello</h1><script>bad()</script><p>World</p></body></html>",
             status: int = 200, headers=None):
    return RawHttpResponse(
        status=status,
        reason="OK" if status < 400 else "Error",
        headers=headers or {"Content-Type": "text/html; charset=utf-8"},
        body=body,
        url=url,
    )


def test_fetch_rejects_private_localhost_and_unsafe_schemes():
    async def go():
        http = SafeHttpClient(resolver=lambda host, port: ["127.0.0.1"])
        for url in (
            "http://example.com", "http://localhost", "file:///etc/passwd",
            "data:text/plain,hello", "http://127.0.0.1/",
            "https://example.com:8443/",
        ):
            with pytest.raises(UnsafeUrlError):
                await http.fetch(url)
    run(go())


def test_fetch_extracts_html_text_and_strips_scripts():
    async def go():
        http = client(lambda *args: response(args[0].url))
        fetched = await http.fetch("https://example.com/page")
        assert "Hello" in fetched.text
        assert "World" in fetched.text
        assert "bad()" in fetched.text
        tool = WebFetchTool(http)
        result = await tool.execute(
            {"url": "https://example.com/page"}, ToolContext(
                Path.cwd(), sandbox_enabled=False))
        assert not result.is_error
        assert "<web_fetch trust=\"untrusted\"" in result.content
        assert "Hello" in result.content
        assert "bad()" not in result.content
    run(go())


def test_redirect_is_revalidated_and_response_size_is_bounded():
    async def go():
        def transport(validated, headers, max_bytes, timeout):
            if validated.hostname == "first.example":
                return RawHttpResponse(
                    302, "Found", {"Location": "https://second.example/final"},
                    b"", validated.url)
            return response(validated.url, b"x" * 20)
        http = client(transport, max_bytes=10)
        with pytest.raises(WebResponseError, match="大小"):
            await http.fetch("https://first.example/start")
    run(go())


def test_cross_origin_redirect_strips_sensitive_request_headers():
    async def go():
        captured = {}

        def transport(validated, headers, max_bytes, timeout):
            captured[validated.hostname] = dict(headers)
            if validated.hostname == "first.example":
                return RawHttpResponse(
                    302, "Found", {"Location": "https://second.example/final"},
                    b"", validated.url)
            return response(
                validated.url, b"ok",
                headers={"Content-Type": "text/plain; charset=utf-8"})

        http = client(transport)
        await http.fetch(
            "https://first.example/start",
            headers={
                "X-Subscription-Token": "very-secret",
                "X-API-Key": "also-secret",
                "Accept": "application/json",
            },
        )

        assert captured["first.example"]["X-Subscription-Token"] == "very-secret"
        assert captured["first.example"]["X-API-Key"] == "also-secret"
        assert captured["second.example"]["Accept"] == "application/json"
        lowered = {key.lower() for key in captured["second.example"]}
        assert "x-subscription-token" not in lowered
        assert "x-api-key" not in lowered
    run(go())


def test_search_backend_sends_key_only_in_header_and_formats_results():
    captured = {}

    def transport(validated, headers, max_bytes, timeout):
        captured.update(headers)
        payload = {"web": {"results": [{
            "title": "DeepSeek", "url": "https://example.com/deepseek",
            "description": "A <b>model</b>",
        }]}}
        return RawHttpResponse(
            200, "OK", {"Content-Type": "application/json"},
            json.dumps(payload).encode(), validated.url)

    async def go():
        http = client(transport)
        backend = BraveSearchBackend(
            http, api_key_env="TEST_SEARCH_KEY",
            environ={"TEST_SEARCH_KEY": "very-secret"},
        )
        results = await backend.search("deepseek", 3)
        assert results[0]["title"] == "DeepSeek"
        assert results[0]["description"] == "A model"
        assert captured["X-Subscription-Token"] == "very-secret"
        assert "Authorization" not in captured

        service = WebSearchService(backend=backend, provider="brave")
        tool = WebSearchTool(service)
        result = await tool.execute(
            {"query": "deepseek", "max_results": 1},
            ToolContext(Path.cwd(), sandbox_enabled=False),
        )
        assert not result.is_error
        assert "https://example.com/deepseek" in result.content
        assert "very-secret" not in result.content
    run(go())


def test_runtime_fails_search_closed_without_configured_backend():
    runtime = WebRuntime.from_options(WebOptions(
        search_provider="unknown", search_enabled=True,
        search_api_key_env="MISSING_TEST_KEY",
    ))
    tool = WebSearchTool(runtime.search)
    result = run(tool.execute(
        {"query": "x"}, ToolContext(Path.cwd(), sandbox_enabled=False)))
    assert result.is_error
    assert "未配置" in result.content


def test_runtime_hides_web_search_without_api_key():
    from krelcode.execution.web.tools import WebRuntime

    missing = WebRuntime.from_options(WebOptions(
        search_provider="brave", search_enabled=True,
        search_api_key_env="MISSING_TEST_KEY",
    ), environ={})
    assert missing.search_configured is False
    assert [tool.name for tool in missing.build_tools()] == ["web_fetch"]

    configured = WebRuntime.from_options(WebOptions(
        search_provider="brave", search_enabled=True,
        search_api_key_env="TEST_SEARCH_KEY",
    ), environ={"TEST_SEARCH_KEY": "token"})
    assert configured.search_configured is True
    assert {tool.name for tool in configured.build_tools()} == {
        "web_fetch", "web_search"}


class _FakeJsonHttp:
    timeout = 15.0

    def __init__(self, payload: dict[str, object]) -> None:
        self.payload = payload
        self.calls: list[tuple[str, dict[str, object], str, float | None]] = []

    async def post_json(self, url, payload, *, bearer_token="", timeout=None):
        from krelcode.execution.web.http import HttpResponse
        self.calls.append((url, dict(payload), bearer_token, timeout))
        return HttpResponse(
            status=200, reason="OK",
            headers={"content-type": "application/json"},
            body=json.dumps(self.payload).encode("utf-8"),
            url=url,
        )


def test_deepseek_search_backend_posts_json_and_parses_results():
    from krelcode.execution.web.tools import DeepSeekSearchBackend

    http = _FakeJsonHttp({"results": [{
        "title": "DeepSeek V4",
        "url": "https://example.com/v4",
        "snippet": "short snippet",
        "summary": "longer summary",
    }]})
    options = WebOptions.from_config({}, {"provider": "deepseek"})
    assert options.search_api_key_env == "DEEPSEEK_API_KEY"
    assert options.search_endpoint == "https://api.deepseek.com/v1/tools/search"
    backend = DeepSeekSearchBackend(
        http,
        endpoint=options.search_endpoint,
        api_key_env=options.search_api_key_env,
        environ={"DEEPSEEK_API_KEY": "secret-token"},
    )
    results = run(backend.search("agent memory", 3))
    assert results == [{
        "title": "DeepSeek V4",
        "url": "https://example.com/v4",
        "description": "short snippet",
    }]
    url_value, payload, token, _timeout = http.calls[0]
    assert url_value == "https://api.deepseek.com/v1/tools/search"
    assert payload == {"query": "agent memory", "count": 3}
    assert token == "secret-token"


def test_deepseek_search_requires_key_and_runtime_exposes_tool():
    from krelcode.execution.web.tools import DeepSeekSearchBackend, WebRuntime
    from krelcode.execution.web.http import WebResponseError

    options = WebOptions.from_config({}, {
        "provider": "deepseek",
        "api_key_env": "DEEPSEEK_SEARCH_KEY",
    })
    with pytest.raises(WebResponseError, match="DEEPSEEK_SEARCH_KEY"):
        run(DeepSeekSearchBackend(
            _FakeJsonHttp({}), endpoint=options.search_endpoint,
            api_key_env=options.search_api_key_env, environ={},
        ).search("x", 1))

    missing = WebRuntime.from_options(options, environ={})
    assert missing.search_configured is False
    assert [tool.name for tool in missing.build_tools()] == ["web_fetch"]

    configured = WebRuntime.from_options(
        options, environ={"DEEPSEEK_SEARCH_KEY": "k"})
    assert configured.search_configured is True
    assert {tool.name for tool in configured.build_tools()} == {
        "web_fetch", "web_search"}


def test_safe_http_post_json_sends_bearer_and_body():
    from krelcode.execution.web.http import SafeHttpClient
    from krelcode.execution.web.http import RawHttpResponse

    captured: dict[str, object] = {}

    def transport(validated, headers, body, max_bytes, timeout):
        captured["url"] = validated.url
        captured["headers"] = dict(headers)
        captured["body"] = body
        return RawHttpResponse(
            200, "OK", {"Content-Type": "application/json"},
            b'{"results":[]}', validated.url)

    client = SafeHttpClient(
        resolver=lambda host, port: ["93.184.216.34"],
        json_transport=transport,
    )
    response = run(client.post_json(
        "https://api.deepseek.com/v1/tools/search",
        {"query": "x", "count": 5},
        bearer_token="secret-key",
    ))
    assert response.text == '{"results":[]}'
    headers = captured["headers"]
    assert isinstance(headers, dict)
    assert headers["Authorization"] == "Bearer secret-key"
    assert headers["Content-Type"] == "application/json"
    body = captured["body"]
    assert isinstance(body, bytes)
    assert json.loads(body.decode()) == {"query": "x", "count": 5}


def test_deepseek_search_reuses_provider_api_key_fallback(monkeypatch):
    from krelcode.scheduling.bootstrap.composition.foundation import _deepseek_search_environ

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    options = WebOptions.from_config({}, {"provider": "deepseek"})
    env = _deepseek_search_environ({
        "providers": {
            "openai": {
                "base_url": "https://api.deepseek.com/v1",
                "model": "deepseek-flash",
                "api_key": "sk-from-provider",
            },
        },
    }, options)
    assert env is not None
    assert env["DEEPSEEK_API_KEY"] == "sk-from-provider"

    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-from-env")
    assert _deepseek_search_environ({"providers": {}}, options) is None


def test_safe_http_post_json_rejects_redirects():
    from krelcode.execution.web.http import RawHttpResponse, SafeHttpClient, WebResponseError

    def redirect_transport(validated, headers, body, max_bytes, timeout):
        return RawHttpResponse(
            302, "Found", {"Location": "https://elsewhere.example/"},
            b"", validated.url)

    client = SafeHttpClient(
        resolver=lambda host, port: ["93.184.216.34"],
        json_transport=redirect_transport,
    )
    with pytest.raises(WebResponseError, match="POST 请求不允许重定向"):
        run(client.post_json(
            "https://api.deepseek.com/v1/tools/search", {"query": "x"}))
