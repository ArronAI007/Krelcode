"""MCP 客户端：JSON-RPC 2.0 协议层（传输无关）。

传输经 MCPTransport 端口注入：command → StdioTransport；
url → StreamableHTTPTransport（默认，2025-06-18）或 SSETransport（旧规范）。
生命周期：start()（connect + initialize 握手）→ 各 API → close()。
失败安全：传输断开时所有 pending 请求立即以 MCPError 失败，后续调用直接报错。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, List, NoReturn, Optional

from .. import __version__
from ..contracts.prompt_surface import (
    MCP_PROMPT_SURFACE_CONTRACT,
    PromptSurfaceContract,
    PromptSurfaceExecutorPort,
    PromptSurfaceResult,
    observe_surface_result,
)
from ..contracts.gateway_diagnostics import (
    MCPCallObservation,
    MCPCallObserverPort,
    mcp_traffic_class,
)
from ..core.redact import SecretRedactor
from ..contracts.json import (
    JsonObject,
    JsonValue,
    JsonValueError,
    ensure_json_object,
    ensure_json_value,
)
from .background import BackgroundTaskRunner
from .elicitation import (
    ElicitationValidationError,
    Elicitor,
    normalize_elicitation_result,
    parse_elicitation_request,
)
from .oauth import MCPOAuthRequired, OAuthTokenManager
from .server_config import MCPServerConfig, policy_oauth_request
from .transport import MCPAuthRequired, MCPError, MCPTransport
from .security import sanitize_mcp_prompt_result

# url 型服务器的传输选择（config: transport = "..."）
PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
KNOWN_UNVERIFIED_PROTOCOL_VERSIONS = ("2025-11-25", "2026-07-28")
ELICITATION_MIN_PROTOCOL_VERSION = "2025-06-18"
MAX_LIST_PAGES = 100
MAX_ELICITATION_REQUESTS_PER_MINUTE = 10


class MCPClient:
    def __init__(
        self,
        config: MCPServerConfig,
        transport: Optional[MCPTransport] = None,
        sampler: Optional[Any] = None,
        roots: Optional[List[JsonObject]] = None,
        elicitor: Optional[Elicitor] = None,
        on_notification: Optional[
            Callable[[str, JsonObject], Any]
        ] = None,
        oauth_token_path: Optional[Path] = None,
        log: Optional[Callable[[str], None]] = None,
        redactor: Optional[SecretRedactor] = None,
        prompt_surface_registry: Optional[Any] = None,
        prompt_surface_executor: Optional[PromptSurfaceExecutorPort] = None,
        call_observer: Optional[MCPCallObserverPort] = None,
    ) -> None:
        """sampler: async (messages, params) -> {"text": str, "model": str}，
        服务器发起 sampling/createMessage 时回调（通常由共享 LLM 实现）；
        roots: roots/list 应答的工作区根列表 [{"uri","name"}]；
        elicitor: 服务器发起 elicitation/create 时的前台回调；缺省时客户端
        不声明 elicitation，并对违规调用 fail-closed。"""
        self.config = config
        self.name = config.name
        self._transport: MCPTransport = transport or config.create_transport()
        self._sampler = sampler
        self._roots = list(roots or [])
        self._elicitor = elicitor
        self._elicitation_lock = asyncio.Lock()
        self._elicitation_recent: deque[float] = deque()
        self._on_notification = on_notification
        self._log = log or (lambda _message: None)
        self._redactor = redactor
        self._prompt_surface_registry = prompt_surface_registry
        self._prompt_contract: PromptSurfaceContract = (
            MCP_PROMPT_SURFACE_CONTRACT.with_limits(
                timeout_seconds=self.config.timeout))
        self._surface_executor = prompt_surface_executor
        self._call_observer = call_observer
        self._next_id = 0
        # 后台任务（server 请求/通知）必须被观察：裸 create_task 的异常
        # 会被丢弃，server 侧请求于是永远等不到应答（US5）。
        self.server_request_timeout_seconds = float(
            getattr(config, "timeout", 0.0) or 0.0) or 30.0
        self._background = BackgroundTaskRunner(
            owner=self.name,
            log=self._log,
            timeout_seconds=self.server_request_timeout_seconds,
        )
        self._pending: Dict[int, asyncio.Future[JsonValue]] = {}
        self._started = False
        self._closed = False
        self._disconnect_reason = ""
        self.server_info: JsonObject = {}
        self.capabilities: JsonObject = {}
        self.instructions: str = ""
        self.server_protocol_version: Optional[str] = None
        self.requested_protocol_version = PROTOCOL_VERSION
        self.client_capabilities: JsonObject = {}
        self.gateway_execution_required = False
        self._gateway_execution_token = ""
        self.oauth: Optional[OAuthTokenManager] = None
        if self.config.url and self.config.oauth:
            candidate = OAuthTokenManager(
                self.name,
                self.config.url,
                self.config.oauth,
                token_path=oauth_token_path,
                log=self._log,
                request=policy_oauth_request(self.config.http_policy()),
            )
            if candidate.config.configured:
                self.oauth = candidate

    # -- 生命周期 ---------------------------------------------------------------

    async def start(self) -> None:
        await self._apply_auth_headers()
        await self._transport.connect(self._dispatch, self._on_disconnect)
        self._started = True
        client_caps: JsonObject = {}
        if self._sampler is not None:
            client_caps["sampling"] = {}
        if self._roots:
            client_caps["roots"] = {"listChanged": False}
        if self._elicitor is not None:
            client_caps["elicitation"] = {}
        self.client_capabilities = dict(client_caps)
        result = await self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": client_caps,
            "clientInfo": {"name": "krelcode", "version": __version__},
        })
        if isinstance(result, dict):
            raw_info = result.get("serverInfo", {})
            raw_caps = result.get("capabilities", {})
            self.server_info = ensure_json_object(
                raw_info or {}, path="initialize.serverInfo")
            self.capabilities = ensure_json_object(
                raw_caps or {}, path="initialize.capabilities")
            self.instructions = str(result.get("instructions") or "")
            protocol_version = result.get("protocolVersion")
            self.server_protocol_version = (
                protocol_version
                if isinstance(protocol_version, str) else None)
            await self._validate_protocol_version()
            # 后续 HTTP 请求用协商版本填充 MCP-Protocol-Version（streamable）
            setter = getattr(self._transport, "set_protocol_version", None)
            if setter is not None and self.server_protocol_version:
                setter(self.server_protocol_version)
        else:
            await self._reject_protocol(
                "initialize 返回结果不是 JSON object")
        await self._notify("notifications/initialized")

    async def _validate_protocol_version(self) -> None:
        version = self.server_protocol_version or ""
        if version in SUPPORTED_PROTOCOL_VERSIONS:
            return
        if version in KNOWN_UNVERIFIED_PROTOCOL_VERSIONS:
            await self._reject_protocol(
                f"服务端请求已知但未验证的 MCP 协议版本 {version}")
        await self._reject_protocol(
            f"服务端返回不支持或未声明的 MCP 协议版本 "
            f"{version or 'missing'}")

    async def _reject_protocol(self, reason: str) -> NoReturn:
        self._started = False
        await self._transport.close()
        raise MCPError(reason)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._transport.close()
        self._fail_all_pending("MCP 客户端已关闭")

    @property
    def alive(self) -> bool:
        return self._started and not self._closed and self._transport.alive

    def supports(self, capability: str) -> bool:
        """服务器在 initialize 中声明的能力（tools/resources/prompts）。"""
        return capability in self.capabilities

    def require_gateway_execution(self) -> str:
        """Require the MCP gateway lease for tools/call in enterprise mode."""
        if not self._gateway_execution_token:
            self._gateway_execution_token = secrets.token_urlsafe(32)
        self.gateway_execution_required = True
        return self._gateway_execution_token

    def set_roots(self, roots: List[JsonObject]) -> None:
        self._roots = list(roots)
        if not self._started or not self._transport.alive:
            return
        try:
            task = asyncio.get_running_loop().create_task(
                self._notify("notifications/roots/list_changed"))
        except RuntimeError:
            return
        task.add_done_callback(lambda _task: None)

    # -- JSON-RPC 核心 --------------------------------------------------------------

    async def _apply_auth_headers(self, *, force_refresh: bool = False) -> None:
        if self.oauth is None:
            return
        headers = {
            **self.config.headers,
            **(await self.oauth.headers(force_refresh=force_refresh)),
        }
        setter = getattr(self._transport, "set_headers", None)
        if setter is None:
            raise MCPError("当前 MCP 传输不支持 OAuth Header")
        setter(headers)

    async def _request(
        self, method: str, params: Optional[JsonObject] = None,
    ) -> JsonValue:
        started_epoch = time.time()
        started = time.monotonic()
        outcome = "completed"
        error_class = ""
        result: JsonValue = None
        try:
            result = await self._request_inner(method, params)
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as exc:
            outcome = "error"
            error_class = _mcp_error_class(exc)
            raise
        finally:
            self._observe_call(
                method=method,
                started_epoch=started_epoch,
                started=started,
                outcome=outcome,
                error_class=error_class,
                result=result,
            )
        return result

    async def _request_inner(
        self, method: str, params: Optional[JsonObject] = None,
    ) -> JsonValue:
        if self._closed or not self._started:
            raise MCPError(f"MCP 服务器 {self.name!r} 未连接")
        if not self._transport.alive:
            raise MCPError(
                f"MCP 服务器 {self.name!r} 连接已断开（{self._disconnect_reason}）")
        auth_retry = False
        while True:
            self._next_id += 1
            rid = self._next_id
            future: asyncio.Future[JsonValue] = (
                asyncio.get_running_loop().create_future())
            self._pending[rid] = future
            payload: JsonObject = {
                "jsonrpc": "2.0", "id": rid, "method": method,
                "params": params or {},
            }
            try:
                await self._transport.send(payload)
            except MCPAuthRequired as exc:
                self._pending.pop(rid, None)
                if self.oauth is None or auth_retry:
                    raise
                self.oauth.note_challenge(exc.headers)
                try:
                    await self._apply_auth_headers(force_refresh=True)
                except MCPOAuthRequired as auth_exc:
                    raise auth_exc
                except MCPError:
                    raise MCPAuthRequired(
                        f"{exc}；运行 /mcp auth {self.name} 完成授权",
                        status=exc.status,
                        headers=exc.headers,
                    ) from exc
                auth_retry = True
                continue
            except MCPError:
                self._pending.pop(rid, None)
                raise
            try:
                return await asyncio.wait_for(future, timeout=self.config.timeout)
            except asyncio.TimeoutError:
                self._pending.pop(rid, None)
                raise MCPError(
                    f"MCP 服务器 {self.name!r} 响应超时"
                    f"（{self.config.timeout:g}s, method={method}）"
                ) from None

    async def _notify(
        self, method: str, params: Optional[JsonObject] = None,
    ) -> None:
        started_epoch = time.time()
        started = time.monotonic()
        outcome = "completed"
        error_class = ""
        try:
            delivered = await self._notify_inner(method, params)
            if not delivered:
                outcome = "error"
                error_class = "MCPError"
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as exc:
            outcome = "error"
            error_class = _mcp_error_class(exc)
            raise
        finally:
            self._observe_call(
                method=method,
                started_epoch=started_epoch,
                started=started,
                outcome=outcome,
                error_class=error_class,
                result=None,
            )

    async def _notify_inner(
        self, method: str, params: Optional[JsonObject] = None,
    ) -> bool:
        """发送通知并等待写盘完成。

        必须 await（而非 create_task fire-and-forget）：MCP 规范要求
        notifications/initialized 先于一切后续请求到达服务器，
        调度延迟会造成乱序（曾经让 stub 把迟到通知误当反向请求应答）。
        """
        if self._closed or not self._transport.alive:
            return False
        payload: JsonObject = {
            "jsonrpc": "2.0", "method": method, "params": params or {}}
        try:
            await self._transport.send(payload)
            return True
        except MCPError:
            return False  # 通知失败不致命，但仍保留观测事实

    def _observe_call(
        self,
        *,
        method: str,
        started_epoch: float,
        started: float,
        outcome: str,
        error_class: str,
        result: object,
    ) -> None:
        observer = self._call_observer
        if observer is None:
            return
        encoded = json.dumps(
            result,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        try:
            observer.record_mcp_call(MCPCallObservation(
                server=self.name,
                method=method,
                traffic_class=mcp_traffic_class(method),
                transport=str(getattr(self._transport, "kind", "")),
                protocol_version=(
                    self.server_protocol_version
                    or self.requested_protocol_version),
                outcome=outcome,
                error_class=error_class,
                call_id=f"mcp-call-{uuid.uuid4().hex[:16]}",
                started_at=started_epoch,
                finished_at=time.time(),
                duration_ms=max(
                    0.0, (time.monotonic() - started) * 1000.0),
                result_bytes=len(encoded),
                result_digest=hashlib.sha256(encoded).hexdigest(),
            ))
        except Exception:
            return

    def _dispatch(self, msg: JsonObject) -> None:
        method = msg.get("method")
        rid = msg.get("id")
        if method is not None and rid is not None:
            self._observe_inbound(str(method), "server_request")
            # 服务器主动请求（sampling/roots/ping…）：调度异步处理并应答。
            self._spawn_background(
                self._handle_server_request(msg),
                label=f"server_request:{method}",
            )
            return
        if rid is None:
            if method is not None:
                self._observe_inbound(str(method), "server_notification")
                raw_params = msg.get("params")
                params = (
                    raw_params if isinstance(raw_params, dict) else {})
                self._spawn_background(
                    self._handle_notification(str(method), params),
                    label=f"notification:{method}",
                )
            return
        if not isinstance(rid, int) or isinstance(rid, bool):
            return
        future = self._pending.pop(rid, None)
        if future is None or future.done():
            return
        if "error" in msg:
            raw_error = msg["error"]
            err = raw_error if isinstance(raw_error, dict) else {}
            future.set_exception(
                MCPError(f"MCP {self.name!r} 错误 {err.get('code')}: {err.get('message')}"))
        else:
            future.set_result(msg.get("result"))

    def _spawn_background(self, coro: "Any", *, label: str) -> None:
        self._background.spawn(coro, label=label)

    @property
    def background_failures(self) -> list[str]:
        return list(self._background.failures)

    def _observe_inbound(self, method: str, direction: str) -> None:
        observer = self._call_observer
        if observer is None:
            return
        try:
            observer.record_mcp_call(MCPCallObservation(
                server=self.name,
                method=method,
                traffic_class=mcp_traffic_class(method),
                transport=str(getattr(self._transport, "kind", "")),
                protocol_version=(
                    self.server_protocol_version
                    or self.requested_protocol_version),
                direction=direction,
                outcome="received",
                started_at=time.time(),
                finished_at=time.time(),
            ))
        except Exception:
            return

    async def _handle_notification(
        self, method: str, params: JsonObject,
    ) -> None:
        if self._on_notification is None:
            return
        try:
            pending = self._on_notification(method, params)
            if asyncio.iscoroutine(pending):
                await pending
        except Exception as exc:
            self._log(
                f"[mcp] {self.name} 通知处理失败 {method}: "
                f"{type(exc).__name__}: {exc}")

    # -- 服务器 → 客户端 请求处理 -------------------------------------------------

    async def _handle_server_request(self, msg: JsonObject) -> None:
        method = str(msg.get("method"))
        mid = msg.get("id")
        raw_params = msg.get("params")
        params = raw_params if isinstance(raw_params, dict) else {}
        if method == "sampling/createMessage":
            await self._handle_sampling(mid, params)
        elif method == "roots/list":
            await self._send_response(mid, result={"roots": list(self._roots)})
        elif method == "elicitation/create":
            await self._handle_elicitation(mid, params)
        elif method == "ping":
            await self._send_response(mid, result={})
        else:
            await self._send_response(
                mid, error={"code": -32601,
                            "message": f"method not supported by krelcode: {method}"})

    async def _handle_sampling(self, mid: JsonValue, params: JsonObject) -> None:
        if self._sampler is None:
            await self._send_response(
                mid, error={"code": -32601, "message": "sampling not supported"})
            return
        try:
            out = await self._sampler(params.get("messages") or [], params)
            observed = out if isinstance(out, dict) else {}
            text = observed.get("text", "")
            model = observed.get("model", "")
        except Exception as e:
            await self._send_response(
                mid, error={"code": -32603, "message": f"sampling failed: {e}"})
            return
        await self._send_response(mid, result={
            "role": "assistant",
            "content": {"type": "text", "text": text},
            "model": model,
        })

    async def _handle_elicitation(
        self,
        mid: JsonValue,
        params: JsonObject,
    ) -> None:
        version = self.server_protocol_version or ""
        if _protocol_less_than(version, ELICITATION_MIN_PROTOCOL_VERSION):
            await self._send_response(mid, error={
                "code": -32601,
                "message": (
                    "elicitation requires MCP protocol 2025-06-18; "
                    f"negotiated {version or 'unknown'}"),
            })
            return
        if self._elicitor is None:
            # 不声明 capability 的 headless/daemon 路径仍以规范动作拒绝，
            # 而不是挂起等待一个不存在的前台。
            await self._send_response(mid, result={"action": "decline"})
            return
        if not self._take_elicitation_budget():
            self._log(
                f"[mcp] {self.name} elicitation 频率超限，已自动拒绝")
            await self._send_response(mid, result={"action": "decline"})
            return
        try:
            request = parse_elicitation_request(
                params, server=self.name)
        except ElicitationValidationError as exc:
            self._log(
                f"[mcp] {self.name} elicitation Schema 被拒绝: {exc}")
            await self._send_response(mid, error={
                "code": -32602,
                "message": f"invalid elicitation request: {exc}",
            })
            return
        async with self._elicitation_lock:
            try:
                raw_result = await self._elicitor(request)
                result = normalize_elicitation_result(
                    raw_result, request=request)
            except asyncio.CancelledError:
                result = normalize_elicitation_result({"action": "cancel"})
            except ElicitationValidationError as exc:
                self._log(
                    f"[mcp] {self.name} elicitation 应答被拒绝: {exc}")
                result = normalize_elicitation_result({"action": "cancel"})
            except Exception as exc:
                self._log(
                    f"[mcp] {self.name} elicitation 前台失败: "
                    f"{type(exc).__name__}")
                await self._send_response(mid, error={
                    "code": -32603,
                    "message": "elicitation handler failed",
                })
                return
        await self._send_response(mid, result=result.to_wire())

    def _take_elicitation_budget(self) -> bool:
        now = time.monotonic()
        cutoff = now - 60.0
        while self._elicitation_recent and self._elicitation_recent[0] < cutoff:
            self._elicitation_recent.popleft()
        if len(self._elicitation_recent) >= MAX_ELICITATION_REQUESTS_PER_MINUTE:
            return False
        self._elicitation_recent.append(now)
        return True

    async def _send_response(
        self,
        mid: JsonValue,
        result: object = None,
        error: Optional[object] = None,
    ) -> None:
        payload: JsonObject = {"jsonrpc": "2.0", "id": mid}
        if error is not None:
            payload["error"] = ensure_json_value(
                error, path="MCP response.error")
        else:
            payload["result"] = ensure_json_value(
                result if result is not None else {}, path="MCP response.result")
        try:
            await self._transport.send(payload)
        except MCPError:
            pass  # 应答失败不致命（连接已断时 pending 自会失败）

    def _on_disconnect(self, reason: str) -> None:
        self._disconnect_reason = reason
        self._fail_all_pending(f"MCP 服务器 {self.name!r}: {reason}")

    def _fail_all_pending(self, reason: str) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(MCPError(reason))
        self._pending.clear()

    # -- MCP 高层 API --------------------------------------------------------------

    async def _list_paginated(
        self, method: str, key: str,
    ) -> List[JsonObject]:
        items: List[JsonObject] = []
        cursor: Optional[str] = None
        seen: set[str] = set()
        for _ in range(MAX_LIST_PAGES):
            params: JsonObject = {"cursor": cursor} if cursor else {}
            result = await self._request(method, params)
            if result is None:
                payload: JsonObject = {}
            elif isinstance(result, dict):
                payload = result
            else:
                raise MCPError(
                    f"MCP 服务器 {self.name!r} 返回了非法 {method} 结果")
            items.extend(_as_list(
                payload.get(key), self.name, key))
            raw_cursor = payload.get("nextCursor")
            if raw_cursor in (None, ""):
                return items
            next_cursor = str(raw_cursor)
            if next_cursor in seen:
                raise MCPError(
                    f"MCP 服务器 {self.name!r} 的 {method} 分页 cursor 重复")
            seen.add(next_cursor)
            cursor = next_cursor
        raise MCPError(
            f"MCP 服务器 {self.name!r} 的 {method} 超过 {MAX_LIST_PAGES} 页")

    async def list_tools(self) -> List[JsonObject]:
        return await self._list_paginated("tools/list", "tools")

    async def call_tool(
        self,
        name: str,
        arguments: JsonObject,
        *,
        gateway_token: str = "",
    ) -> JsonObject:
        if self.gateway_execution_required and not secrets.compare_digest(
            str(gateway_token or ""),
            self._gateway_execution_token,
        ):
            raise MCPError(
                "企业模式要求 MCP tools/call 经 MCPGateway 执行")
        result = await self._request("tools/call", {"name": name, "arguments": arguments})
        if not isinstance(result, dict):
            raise MCPError(f"MCP 服务器 {self.name!r} 返回了非法 tools/call 结果")
        return ensure_json_object(result, path="tools/call")

    async def list_resources(self) -> List[JsonObject]:
        return await self._list_paginated("resources/list", "resources")

    async def list_resource_templates(self) -> List[JsonObject]:
        return await self._list_paginated(
            "resources/templates/list", "resourceTemplates")

    async def read_resource(self, uri: str) -> JsonObject:
        result = await self._request("resources/read", {"uri": uri})
        if not isinstance(result, dict):
            raise MCPError(f"MCP 服务器 {self.name!r} 返回了非法 resources/read 结果")
        return ensure_json_object(result, path="resources/read")

    async def list_prompts(self) -> List[JsonObject]:
        return await self._list_paginated("prompts/list", "prompts")

    async def get_prompt(
        self, name: str, arguments: Optional[JsonObject] = None,
    ) -> JsonObject:
        if self._surface_executor is None:
            raise MCPError(
                "MCP Prompt Surface executor 未配置；composition root 必须注入 "
                "PromptSurfaceExecutorPort")
        safe_arguments: JsonObject = arguments if isinstance(arguments, dict) else {}

        async def run_surface(safe_input: object) -> object:
            data = safe_input if isinstance(safe_input, dict) else {}
            return await self._request("prompts/get", {
                "name": str(data.get("name", "")),
                "arguments": (
                    data.get("arguments")
                    if isinstance(data.get("arguments"), dict) else {}),
            })

        def observe(
            _surface_id: str,
            result: PromptSurfaceResult,
        ) -> None:
            observe_surface_result(self._prompt_surface_registry, result)

        surface = await self._surface_executor.execute(
            f"mcp-prompt:{self.name}:{name}",
            self._prompt_contract,
            {"server": self.name, "name": name, "arguments": safe_arguments},
            run_surface,
            redactor=self._redactor,
            observer=observe,
        )
        if not surface.ok or not isinstance(surface.value, dict):
            raise MCPError(
                f"MCP 服务器 {self.name!r} 的 Prompt {name!r} "
                f"未通过 Surface Contract（{surface.status}）: {surface.error}")
        # The contract validates and redacts the remote payload.  The final
        # projection additionally removes control/bidi characters, neutralizes
        # instruction-shaped descriptions and bounds every model-visible text
        # field without changing the prompts/get wire shape.
        return ensure_json_object(
            sanitize_mcp_prompt_result(
                surface.value, redactor=self._redactor),
            path=f"prompts/get:{name}",
        )


def _protocol_less_than(version: str, minimum: str) -> bool:
    try:
        current = tuple(int(part) for part in version.split("-"))
        floor = tuple(int(part) for part in minimum.split("-"))
    except (TypeError, ValueError):
        return True
    return current < floor


def _mcp_error_class(exc: Exception) -> str:
    text = f"{type(exc).__name__}: {exc}".lower()
    if "timeout" in text or "超时" in text:
        return "timeout"
    if "auth" in text or "oauth" in text:
        return "authentication"
    if isinstance(exc, MCPError) and exc.status:
        return "http_error"
    if "protocol" in text or "json-rpc" in text:
        return "protocol"
    return type(exc).__name__


def _as_list(value: object, server: str, what: str) -> List[JsonObject]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise MCPError(f"MCP 服务器 {server!r} 返回了非法 {what} 结构")
    output: List[JsonObject] = []
    for index, item in enumerate(value):
        try:
            output.append(ensure_json_object(
                item, path=f"{what}[{index}]"))
        except JsonValueError as exc:
            raise MCPError(
                f"MCP 服务器 {server!r} 返回了非法 {what}[{index}] 条目: {exc}"
            ) from exc
    return output


__all__ = [
    "MCPAuthRequired",
    "MCPClient",
    "MCPError",
    "MCPOAuthRequired",
    "MCPServerConfig",
    "PROTOCOL_VERSION",
    "SUPPORTED_PROTOCOL_VERSIONS",
]
