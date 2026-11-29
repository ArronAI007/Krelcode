"""AG-UI SSE gateway carrying A2UI declarative surfaces over Krelcode Tasks."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Coroutine, Mapping, Optional, TypeVar
from urllib.parse import parse_qs, urlsplit

from ..contracts.a2ui import A2UIAction
from ..contracts.agui import (
    AGUI_PROTOCOL_NAME,
    AGUI_PROTOCOL_VERSION,
    AGUI_RUN_ERROR,
    AGUI_RUN_FINISHED,
    AGUI_RUN_STARTED,
    AGUIEvent,
    agui_event,
)
from ..contracts.channel import (
    ChannelBinding,
    ChannelCapabilities,
    ChannelPolicy,
    ChannelTaskEventPort,
    ChannelThreadRef,
)
from ..contracts.runtime import RuntimeIdentity
from ..core.redact import SecretRedactor
from ..core.session_events import SessionEvent
from .a2ui import A2UIEventRenderer, TrustedA2UICatalog
from .agui import (
    AGUI_CHANNEL_ID,
    AGUIEventMapper,
    AGUIRunRequest,
    a2ui_action_event,
)
from .agui_actions import A2UIActionGrantRegistry
from .agui_utils import (
    binding_cursor,
    float_value,
    int_value,
    is_loopback,
)
from .bindings import LocalChannelBindingStore
from .identity import StaticChannelIdentityResolver
from .input import ChannelInputNormalizer
from .render import ChannelEventRenderer
from .service import ChannelService
from .task_events import decode_task_event

T = TypeVar("T")

AGUI_CAPABILITIES = ChannelCapabilities(
    supports_threads=True,
    supports_cards=True,
    supports_buttons=True,
    supports_markdown=True,
    supports_attachments=False,
    supports_artifacts=True,
    supports_streaming_edit=True,
    max_text_chars=200_000,
)

TERMINAL_TASK_STATUSES = {
    "completed",
    "failed",
    "cancelled",
    "timed_out",
    "interrupted",
}


class AGUIGatewayError(RuntimeError):
    pass


@dataclass(frozen=True)
class AGUIGatewayConfig:
    workspace: Path
    host: str = "127.0.0.1"
    port: int = 8788
    path: str = "/agui"
    access_token: str = ""
    max_body_bytes: int = 2 * 1024 * 1024
    poll_interval_seconds: float = 0.25
    batch_size: int = 500
    bindings_path: Optional[Path] = None
    identity_tenant_id: str = "local"
    include_debug: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "workspace", Path(self.workspace).expanduser().resolve())
        for name in ("host", "path", "access_token", "identity_tenant_id"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.host:
            raise ValueError("AG-UI Gateway host 不能为空")
        if not 0 <= int(self.port) <= 65_535:
            raise ValueError("AG-UI Gateway port 必须在 0..65535")
        object.__setattr__(self, "port", int(self.port))
        if not self.path.startswith("/") or self.path == "/":
            raise ValueError("AG-UI Gateway path 必须以 / 开头且不能是 /")
        object.__setattr__(
            self, "path", self.path.rstrip("/"))
        object.__setattr__(
            self, "max_body_bytes", max(1_024, int(self.max_body_bytes)))
        object.__setattr__(
            self, "poll_interval_seconds",
            max(0.05, float(self.poll_interval_seconds)))
        object.__setattr__(
            self, "batch_size", max(1, min(1_000, int(self.batch_size))))
        bindings = (
            Path(self.bindings_path).expanduser()
            if self.bindings_path is not None
            else self.workspace / ".krelcode" / "channel" / "bindings.json"
        )
        if not bindings.is_absolute():
            bindings = self.workspace / bindings
        object.__setattr__(self, "bindings_path", bindings)
        if not is_loopback(self.host) and not self.access_token:
            raise ValueError(
                "AG-UI Gateway 监听非 loopback 地址时必须配置 access_token")

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
        *,
        workspace: Path,
        environ: Optional[Mapping[str, str]] = None,
    ) -> "AGUIGatewayConfig":
        env = os.environ if environ is None else environ
        state_path = raw.get("bindings_path")
        return cls(
            workspace=workspace,
            host=str(raw.get("host") or "127.0.0.1"),
            port=int_value(raw.get("port"), 8788),
            path=str(raw.get("path") or "/agui"),
            access_token=str(
                env.get("KRELCODE_AGUI_TOKEN")
                or raw.get("access_token")
                or ""),
            max_body_bytes=int_value(
                raw.get("max_body_bytes"), 2 * 1024 * 1024),
            poll_interval_seconds=float_value(
                raw.get("poll_interval_seconds"), 0.25),
            batch_size=int_value(raw.get("batch_size"), 500),
            bindings_path=(
                Path(str(state_path)).expanduser()
                if state_path not in (None, "") else None
            ),
            identity_tenant_id=str(raw.get("tenant_id") or "local"),
            include_debug=bool(raw.get("include_debug", False)),
        )


@dataclass(frozen=True)
class AGUIRunHandle:
    thread_id: str
    run_id: str
    task_id: str
    binding: ChannelBinding
    after_sequence: int


@dataclass(frozen=True)
class AGUITaskPage:
    records: tuple[Mapping[str, object], ...]
    status: str
    next_cursor: int

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_TASK_STATUSES


class AGUIGateway:
    def __init__(
        self,
        *,
        config: AGUIGatewayConfig,
        service: ChannelService,
        bindings: LocalChannelBindingStore,
        tasks: ChannelTaskEventPort,
        redactor: Optional[SecretRedactor] = None,
        log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.config = config
        self.service = service
        self.bindings = bindings
        self.tasks = tasks
        self.redactor = redactor or SecretRedactor()
        self.log = log or (lambda _text: None)
        self.a2ui = A2UIEventRenderer(
            catalog=TrustedA2UICatalog(),
            redactor=self.redactor,
        )
        self._action_grants = A2UIActionGrantRegistry()
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._started = False

    @property
    def bound_port(self) -> int:
        if self._server is None:
            return self.config.port
        return int(self._server.server_address[1])

    async def start(self) -> None:
        if self._started:
            return
        self._loop = asyncio.get_running_loop()
        try:
            server = ThreadingHTTPServer(
                (self.config.host, self.config.port),
                _make_handler(self),
            )
        except Exception:
            self._loop = None
            raise
        server.daemon_threads = True
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever,
            name="agui-gateway-http",
            daemon=True,
        )
        self._thread.start()
        self._started = True
        self.log(
            f"[agui:gateway] listening on "
            f"http://{self.config.host}:{self.bound_port}{self.config.path}")

    async def stop(self) -> None:
        if not self._started:
            return
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        self._loop = None
        self._started = False
        if server is not None:
            await asyncio.to_thread(server.shutdown)
            server.server_close()
        if thread is not None and thread.is_alive():
            await asyncio.to_thread(thread.join, 5.0)

    async def run_forever(self) -> None:
        await self.start()
        try:
            await asyncio.Event().wait()
        finally:
            await self.stop()

    async def begin_run(self, request: AGUIRunRequest) -> AGUIRunHandle:
        channel_event = request.to_channel_event()
        current = self.bindings.get(channel_event.thread)
        if (
            not request.input.latest_user_text
            and request.resume_task_id
            and current is not None
            and current.active_task_id == request.resume_task_id
        ):
            return AGUIRunHandle(
                thread_id=request.input.thread_id,
                run_id=request.input.run_id,
                task_id=current.active_task_id,
                binding=current,
                after_sequence=max(
                    binding_cursor(current), request.after_sequence),
            )
        try:
            await self.service.handle_input(
                channel_event,
                capabilities=AGUI_CAPABILITIES,
            )
        except ValueError as exc:
            if "重复 Channel 事件" not in str(exc):
                raise
        binding = self.bindings.get(channel_event.thread)
        if binding is None or not binding.active_task_id:
            raise AGUIGatewayError(
                "AG-UI run 已提交但未找到活动 Task Binding")
        cursor = binding_cursor(binding)
        if request.resume_task_id == binding.active_task_id:
            cursor = max(cursor, request.after_sequence)
        return AGUIRunHandle(
            thread_id=request.input.thread_id,
            run_id=request.input.run_id,
            task_id=binding.active_task_id,
            binding=binding,
            after_sequence=cursor,
        )

    async def handle_action(self, action: A2UIAction) -> Mapping[str, object]:
        if not action.thread_id:
            raise ValueError("A2UI action 缺少 threadId")
        event = a2ui_action_event(action)
        if self.bindings.processed(event.event_id):
            return {"ok": True, "duplicate": True}
        binding = self.bindings.get(ChannelThreadRef(
            AGUI_CHANNEL_ID, action.thread_id))
        if binding is None:
            raise PermissionError("A2UI action Thread 未绑定")
        self._action_grants.require(action, binding)
        try:
            await self.service.handle_input(
                event,
                capabilities=AGUI_CAPABILITIES,
            )
        except ValueError as exc:
            if "重复 Channel 事件" not in str(exc):
                raise
            return {"ok": True, "duplicate": True}
        self._action_grants.consume(action)
        return {"ok": True}

    def register_a2ui_event(
        self,
        handle: AGUIRunHandle,
        event: SessionEvent,
    ) -> None:
        self._action_grants.register(
            thread_id=handle.thread_id,
            task_id=handle.task_id,
            event=event,
        )

    async def reconcile_action_grants(
        self,
        handle: AGUIRunHandle,
    ) -> None:
        """Rebuild pending A2UI action grants after a resumed connection."""
        cursor = 0
        target = max(0, handle.after_sequence)
        while cursor < target:
            records = await self.tasks.events(
                handle.task_id,
                after_sequence=cursor,
                limit=min(self.config.batch_size, target - cursor),
            )
            if not records:
                return
            for record in records:
                event = decode_task_event(record)
                if event is not None:
                    self.register_a2ui_event(handle, event)
                cursor = max(
                    cursor, int_value(record.get("sequence")))

    async def task_page(
        self,
        task_id: str,
        *,
        after_sequence: int,
    ) -> AGUITaskPage:
        records = await self.tasks.events(
            task_id,
            after_sequence=max(0, int(after_sequence)),
            limit=self.config.batch_size,
        )
        status = ""
        try:
            state = await self.tasks.inspect(task_id)
            status = str(state.get("status") or "")
        except Exception as exc:
            self.log(f"[agui:gateway] inspect failed: {exc}")
        next_cursor = max(
            [max(0, int(after_sequence))]
            + [int_value(record.get("sequence")) for record in records]
        )
        return AGUITaskPage(
            records=tuple(records),
            status=status,
            next_cursor=next_cursor,
        )

    def mapper(self, handle: AGUIRunHandle) -> AGUIEventMapper:
        return AGUIEventMapper(
            thread_id=handle.thread_id,
            run_id=handle.run_id,
            a2ui=self.a2ui,
            redactor=self.redactor,
        )

    def record_cursor(
        self,
        handle: AGUIRunHandle,
        sequence: int,
    ) -> None:
        current = self.bindings.get(handle.binding.thread)
        if current is None or current.active_task_id != handle.task_id:
            return
        self.bindings.save(current.with_cursor(
            f"{handle.task_id}:{max(0, int(sequence))}"))

    def release_binding(self, handle: AGUIRunHandle) -> None:
        current = self.bindings.get(handle.binding.thread)
        if current is None or current.active_task_id != handle.task_id:
            return
        self.bindings.save(current.with_task(""))
        self._action_grants.discard_task(handle.task_id)

    def call(
        self,
        coroutine: Coroutine[Any, Any, T],
        *,
        timeout: float = 30.0,
    ) -> T:
        loop = self._loop
        if loop is None or not loop.is_running():
            raise AGUIGatewayError("AG-UI Gateway 尚未启动")
        future = asyncio.run_coroutine_threadsafe(
            coroutine,
            loop,
        )
        try:
            return future.result(timeout=timeout)
        except TimeoutError as exc:
            future.cancel()
            raise AGUIGatewayError("AG-UI Gateway 请求超时") from exc

    def health(self) -> Mapping[str, object]:
        return {
            "status": "ok" if self._started else "stopped",
            "protocol": AGUI_PROTOCOL_NAME,
            "protocol_version": AGUI_PROTOCOL_VERSION,
            "a2ui_catalog": "krelcode.basic.v1",
            "a2ui_version": "v0.9",
            "path": self.config.path,
        }


def build_agui_gateway(
    config: AGUIGatewayConfig,
    tasks: ChannelTaskEventPort,
    *,
    redactor: Optional[SecretRedactor] = None,
    log: Optional[Callable[[str], None]] = None,
) -> AGUIGateway:
    bindings = LocalChannelBindingStore(
        config.bindings_path or (
            config.workspace
            / ".krelcode" / "channel" / "bindings.json"))
    resolver = StaticChannelIdentityResolver(
        {},
        fallback_template=RuntimeIdentity(
            principal_id="agui-user",
            tenant_id=config.identity_tenant_id,
            auth_method="agui",
        ),
    )
    service = ChannelService(
        identity_resolver=resolver,
        bindings=bindings,
        tasks=tasks,
        normalizer=ChannelInputNormalizer(ChannelPolicy(
            max_input_chars=200_000,
            max_output_chars=200_000,
        )),
        renderer=ChannelEventRenderer(redactor=redactor),
        policy=ChannelPolicy(
            max_input_chars=200_000,
            max_output_chars=200_000,
        ),
    )
    return AGUIGateway(
        config=config,
        service=service,
        bindings=bindings,
        tasks=tasks,
        redactor=redactor,
        log=log,
    )


def _make_handler(
    gateway: AGUIGateway,
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "KrelcodeAGUI/1"

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            if parsed.path == f"{gateway.config.path}/healthz":
                self._send_json(HTTPStatus.OK, gateway.health())
                return
            if parsed.path in {"/ui", "/ui/"}:
                self._send_static("agui_ui.html", "text/html; charset=utf-8")
                return
            if parsed.path == "/ui/agui.js":
                self._send_static(
                    "agui_ui.js", "application/javascript; charset=utf-8")
                return
            if parsed.path == "/ui/agui.css":
                self._send_static("agui_ui.css", "text/css; charset=utf-8")
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

        def do_POST(self) -> None:
            parsed = urlsplit(self.path)
            if parsed.path == gateway.config.path:
                self._stream_run(parsed.query)
                return
            if parsed.path == f"{gateway.config.path}/action":
                self._action(parsed.query)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

        def _stream_run(self, query: str) -> None:
            if not self._authorized(query):
                self._send_json(
                    HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return
            try:
                raw = self._read_json()
                request = AGUIRunRequest.from_mapping(raw)
                handle = gateway.call(gateway.begin_run(request))
            except (ValueError, AGUIGatewayError) as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            except Exception as exc:
                gateway.log(
                    f"[agui:gateway] begin run failed: "
                    f"{type(exc).__name__}: {exc}")
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": "internal_error"},
                )
                return
            self._stream(handle)

        def _stream(self, handle: AGUIRunHandle) -> None:
            mapper = gateway.mapper(handle)
            cursor = handle.after_sequence
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            heartbeat = time.monotonic()
            terminal = False
            try:
                if cursor > 0:
                    self._write_event(agui_event(
                        AGUI_RUN_STARTED,
                        threadId=handle.thread_id,
                        runId=handle.run_id,
                        taskId=handle.task_id,
                        continued=True,
                    ))
                    gateway.call(gateway.reconcile_action_grants(handle))
                while True:
                    page = gateway.call(gateway.task_page(
                        handle.task_id,
                        after_sequence=cursor,
                    ))
                    for record in page.records:
                        sequence = int_value(record.get("sequence"))
                        event = decode_task_event(record)
                        if event is not None:
                            gateway.register_a2ui_event(handle, event)
                            for item in mapper.map(handle.binding, event):
                                self._write_event(item)
                        cursor = max(cursor, sequence)
                        gateway.record_cursor(handle, cursor)
                    if page.records:
                        heartbeat = time.monotonic()
                        continue
                    if page.terminal:
                        terminal = True
                        break
                    if time.monotonic() - heartbeat >= 15.0:
                        self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
                        heartbeat = time.monotonic()
                    time.sleep(gateway.config.poll_interval_seconds)
                for item in mapper.finish_stream():
                    self._write_event(item)
                if not mapper.terminal_emitted:
                    if page.status == "failed":
                        self._write_event(agui_event(
                            AGUI_RUN_ERROR,
                            threadId=handle.thread_id,
                            runId=handle.run_id,
                            taskId=handle.task_id,
                            message="Task failed",
                            code="task_failed",
                        ))
                    else:
                        self._write_event(agui_event(
                            AGUI_RUN_FINISHED,
                            threadId=handle.thread_id,
                            runId=handle.run_id,
                            taskId=handle.task_id,
                            outcome=page.status,
                        ))
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            finally:
                if terminal:
                    gateway.release_binding(handle)
                self.close_connection = True

        def _action(self, query: str) -> None:
            if not self._authorized(query):
                self._send_json(
                    HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return
            try:
                raw = self._read_json()
                action = A2UIAction.from_mapping(raw)
                result = gateway.call(gateway.handle_action(action))
            except PermissionError as exc:
                self._send_json(
                    HTTPStatus.FORBIDDEN, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            except Exception as exc:
                gateway.log(
                    f"[agui:gateway] action failed: "
                    f"{type(exc).__name__}: {exc}")
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": "internal_error"},
                )
                return
            self._send_json(HTTPStatus.OK, result)

        def _read_json(self) -> Mapping[str, object]:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError as exc:
                raise ValueError("Content-Length 无效") from exc
            if length <= 0:
                raise ValueError("请求体为空")
            if length > gateway.config.max_body_bytes:
                raise ValueError("请求体超过 AG-UI Gateway 限制")
            body = self.rfile.read(length)
            try:
                raw = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("请求体不是有效 JSON") from exc
            if not isinstance(raw, Mapping):
                raise ValueError("请求体必须是 JSON object")
            return raw

        def _write_event(self, event: AGUIEvent) -> None:
            payload = json.dumps(
                event.to_dict(),
                ensure_ascii=False,
                separators=(",", ":"),
            )
            event_id = event.event_id or event.cursor
            if event_id:
                self.wfile.write(f"id: {event_id}\n".encode("utf-8"))
            self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
            self.wfile.flush()

        def _authorized(self, query: str) -> bool:
            expected = gateway.config.access_token
            if not expected:
                return True
            authorization = self.headers.get("Authorization", "")
            if authorization.startswith("Bearer "):
                if hmac.compare_digest(
                    authorization.removeprefix("Bearer ").strip(),
                    expected,
                ):
                    return True
            values = parse_qs(query, keep_blank_values=True)
            token = str((values.get("token") or [""])[0])
            return bool(token) and hmac.compare_digest(token, expected)

        def _send_static(self, name: str, content_type: str) -> None:
            path = Path(__file__).with_name(name)
            try:
                body = path.read_bytes()
            except OSError:
                self._send_json(
                    HTTPStatus.NOT_FOUND, {"error": "ui_asset_missing"})
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(
            self,
            status: int,
            payload: Mapping[str, object],
        ) -> None:
            body = json.dumps(
                dict(payload),
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *args: object) -> None:
            del args

    return Handler


__all__ = [
    "AGUI_CAPABILITIES",
    "AGUIGateway",
    "AGUIGatewayConfig",
    "AGUIGatewayError",
    "AGUIRunHandle",
    "AGUITaskPage",
    "build_agui_gateway",
]
