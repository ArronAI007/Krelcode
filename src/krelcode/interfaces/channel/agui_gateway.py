"""AG-UI SSE gateway carrying A2UI declarative surfaces over Krelcode Tasks."""

from __future__ import annotations

from krelcode.core.layout import WorkspaceLayout
import asyncio
import threading
import uuid
from dataclasses import dataclass
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Coroutine, Mapping, Optional, TypeVar

from krelcode.contracts.a2ui import A2UIAction
from krelcode.contracts.agui import AGUI_PROTOCOL_NAME, AGUI_PROTOCOL_VERSION
from krelcode.contracts.channel import ChannelBinding, ChannelCapabilities, ChannelControlAction, ChannelIdentity, ChannelInputEvent, ChannelInputKind, ChannelPolicy, ChannelTaskEventPort, ChannelThreadRef, ControlReceipt, ControlReceiptStatus
from krelcode.contracts.identity import RuntimeIdentity
from krelcode.contracts.viewer import ViewerRole
from krelcode.core.redact import SecretRedactor
from krelcode.core.session_events import SessionEvent
from .a2ui import A2UIEventRenderer, TrustedA2UICatalog
from .agui import (
    AGUI_CHANNEL_ID,
    AGUIEventMapper,
    AGUIRunRequest,
    a2ui_action_event,
)
from .agui_actions import A2UIActionGrantRegistry
from .agui_config import AGUIGatewayConfig
from .agui_http import make_handler
from .agui_recovery import AGUIRecoverySnapshot, build_recovery_snapshot
from .agui_utils import (
    binding_cursor,
    int_value,
)
from .bindings import LocalChannelBindingStore
from .delivery_policy import EventDeliveryPolicy
from .identity import StaticChannelIdentityResolver
from .input import ChannelInputNormalizer
from .render import ChannelEventRenderer
from .service import ChannelService
from .task_events import decode_task_event
from .view_policy import viewer_from_binding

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
class AGUIRunHandle:
    thread_id: str
    run_id: str
    task_id: str
    binding: ChannelBinding
    after_sequence: int
    snapshot_required: bool = False


@dataclass(frozen=True)
class AGUITaskPage:
    records: tuple[Mapping[str, object], ...]
    status: str
    next_cursor: int

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_TASK_STATUSES


class AGUIChannelServer:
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
                make_handler(self, AGUIGatewayError),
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
                after_sequence=_resume_cursor(
                    current,
                    current.active_task_id,
                    request.after_sequence,
                ),
                snapshot_required=await self._snapshot_required(
                    current,
                    current.active_task_id,
                    _resume_cursor(
                        current,
                        current.active_task_id,
                        request.after_sequence,
                    ),
                    request.input.recovery_mode,
                ),
            )
        try:
            await self.service.handle_input(
                channel_event,
                capabilities=self._viewer_capabilities(request),
            )
        except ValueError as exc:
            if "重复 Channel 事件" not in str(exc):
                raise
        binding = self.bindings.get(channel_event.thread)
        if binding is None or not binding.active_task_id:
            raise AGUIGatewayError(
                "AG-UI run 已提交但未找到活动 Task Binding")
        cursor = _resume_cursor(
            binding,
            binding.active_task_id,
            (
                request.after_sequence
                if request.resume_task_id == binding.active_task_id
                else 0
            ),
        )
        return AGUIRunHandle(
            thread_id=request.input.thread_id,
            run_id=request.input.run_id,
            task_id=binding.active_task_id,
            binding=binding,
            after_sequence=cursor,
            snapshot_required=await self._snapshot_required(
                binding,
                binding.active_task_id,
                cursor,
                request.input.recovery_mode,
            ),
        )

    async def recovery_snapshot(
        self,
        handle: AGUIRunHandle,
    ) -> AGUIRecoverySnapshot:
        inspect = await self.tasks.inspect(handle.task_id)
        events: list[SessionEvent] = []
        cursor = 0
        while True:
            records = await self.tasks.events(
                handle.task_id,
                after_sequence=cursor,
                limit=self.config.batch_size,
            )
            if not records:
                break
            for record in records:
                event = decode_task_event(record)
                if event is not None:
                    events.append(event)
                cursor = max(cursor, int_value(record.get("sequence")))
            if len(records) < self.config.batch_size:
                break
        return build_recovery_snapshot(
            task_id=handle.task_id,
            inspect=inspect,
            events=events,
            viewer=viewer_from_binding(handle.binding),
        )

    async def _snapshot_required(
        self,
        binding: ChannelBinding,
        task_id: str,
        cursor: int,
        mode: str,
    ) -> bool:
        del binding
        if mode == "snapshot":
            return True
        if mode == "events":
            return False
        try:
            state = await self.tasks.inspect(task_id)
        except Exception:
            return False
        latest = 0
        raw = state.get("event_cursor")
        if isinstance(raw, Mapping):
            latest = int_value(raw.get("sequence"))
        return latest - cursor >= self.config.snapshot_threshold_events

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
                capabilities=binding.capabilities,
            )
        except ValueError as exc:
            if "重复 Channel 事件" not in str(exc):
                raise
            return {"ok": True, "duplicate": True}
        self._action_grants.consume(action)
        return {"ok": True}

    async def handle_control(
        self,
        *,
        thread_id: str,
        task_id: str,
        action: str,
        request_id: str = "",
        reason: str = "",
        user_id: str = "",
    ) -> ControlReceipt:
        thread_id = str(thread_id or "").strip()
        task_id = str(task_id or "").strip()
        if not thread_id or not task_id:
            raise ValueError("Control 需要 threadId/taskId")
        binding = self.bindings.get(ChannelThreadRef(
            AGUI_CHANNEL_ID, thread_id))
        if binding is None or binding.active_task_id != task_id:
            raise PermissionError("Control 与活动 Task Binding 不匹配")
        if user_id and binding.principal.principal_id != user_id:
            raise PermissionError("Control 用户身份与 Thread 不匹配")
        resolved = ChannelControlAction(action)
        resolved_request_id = request_id or f"control-{uuid.uuid4().hex[:16]}"
        event = ChannelInputEvent(
            thread=binding.thread,
            sender=ChannelIdentity(
                AGUI_CHANNEL_ID,
                user_id or binding.principal.principal_id,
            ),
            kind=ChannelInputKind.CONTROL,
            control=resolved,
            event_id=f"agui-control:{resolved_request_id}",
            idempotency_key=f"agui-control:{resolved_request_id}",
            metadata={
                "control_request_id": resolved_request_id,
                "reason": reason,
            },
        )
        try:
            await self.service.handle_input(
                event,
                capabilities=binding.capabilities,
            )
        except ValueError as exc:
            if "重复 Channel 事件" in str(exc):
                return ControlReceipt(
                    request_id=resolved_request_id,
                    task_id=task_id,
                    action=resolved,
                    status=ControlReceiptStatus.ACCEPTED,
                    accepted=True,
                    detail="duplicate request",
                )
            return ControlReceipt(
                request_id=resolved_request_id,
                task_id=task_id,
                action=resolved,
                status=ControlReceiptStatus.REJECTED,
                accepted=False,
                detail=str(exc),
            )
        status = (
            ControlReceiptStatus.INTERRUPTING
            if resolved is ChannelControlAction.INTERRUPT_ACTION
            else ControlReceiptStatus.ACCEPTED
        )
        return ControlReceipt(
            request_id=resolved_request_id,
            task_id=task_id,
            action=resolved,
            status=status,
            accepted=True,
            detail=reason or "control request accepted",
        )

    def acknowledge_cursor(
        self,
        *,
        thread_id: str,
        task_id: str,
        cursor: int,
        event_id: str = "",
        user_id: str = "",
    ) -> Mapping[str, object]:
        thread_id = str(thread_id or "").strip()
        task_id = str(task_id or "").strip()
        if not thread_id or not task_id:
            raise ValueError("ACK 需要 threadId/taskId")
        binding = self.bindings.get(ChannelThreadRef(
            AGUI_CHANNEL_ID, thread_id))
        if binding is None:
            raise PermissionError("ACK Thread 未绑定")
        known_task = (
            binding.active_task_id == task_id
            or str(binding.metadata.get("last_task_id") or "") == task_id
            or str(binding.metadata.get("acknowledged_task_id") or "") == task_id
        )
        if not known_task:
            raise PermissionError("ACK Task 与 Thread 不匹配")
        if user_id and binding.principal.principal_id != user_id:
            raise PermissionError("ACK 用户身份与 Thread 不匹配")
        acknowledged = max(0, int(cursor))
        previous = binding.acknowledged_cursor(task_id)
        if binding.has_acknowledged_cursor(task_id):
            acknowledged = max(previous, acknowledged)
        delivered = binding_cursor(binding)
        if delivered and acknowledged > delivered:
            raise ValueError("ACK cursor 超过已发送位置")
        updated = self.bindings.save(binding.with_acknowledged_cursor(
            task_id=task_id,
            cursor=acknowledged,
            event_id=event_id,
        ))
        return {
            "ok": True,
            "taskId": task_id,
            "acknowledgedCursor": updated.acknowledged_cursor(task_id),
        }

    def register_a2ui_event(
        self,
        handle: AGUIRunHandle,
        event: SessionEvent,
    ) -> None:
        viewer = viewer_from_binding(handle.binding)
        if not (
            viewer.has_role(ViewerRole.OWNER)
            or viewer.is_approver
        ):
            return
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
            delivery_policy=EventDeliveryPolicy(
                text_interval_seconds=self.config.text_interval_seconds,
                progress_interval_seconds=(
                    self.config.progress_interval_seconds),
                tool_interval_seconds=self.config.tool_interval_seconds,
                usage_interval_seconds=self.config.usage_interval_seconds,
            ),
        )

    def _viewer_capabilities(
        self,
        request: AGUIRunRequest,
    ) -> ChannelCapabilities:
        forwarded = dict(request.input.forwarded_props)
        user_id = str(
            forwarded.get("userId")
            or forwarded.get("principalId")
            or "anonymous")
        roles = (
            tuple(request.input.viewer_roles)
            if self.config.allow_client_requested_roles
            else self.config.viewer_role_map.get(
                user_id, self.config.default_viewer_roles)
        )
        detail = (
            request.input.detail_level
            if self.config.allow_client_requested_roles
            else self.config.viewer_detail_map.get(
                user_id, self.config.default_detail_level)
        )
        return ChannelCapabilities(
            supports_threads=True,
            supports_cards=True,
            supports_buttons=True,
            supports_markdown=True,
            supports_attachments=False,
            supports_artifacts=True,
            supports_streaming_edit=True,
            max_text_chars=200_000,
            metadata={
                "viewer_roles": list(roles),
                "detail_level": detail,
            },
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


def build_agui_channel_server(
    config: AGUIGatewayConfig,
    tasks: ChannelTaskEventPort,
    *,
    redactor: Optional[SecretRedactor] = None,
    log: Optional[Callable[[str], None]] = None,
) -> AGUIChannelServer:
    bindings = LocalChannelBindingStore(
        config.bindings_path
        or _layout(config.workspace).channel_bindings)
    resolver = StaticChannelIdentityResolver(
        {},
        fallback_template=RuntimeIdentity(
            principal_id="agui-user",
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
    return AGUIChannelServer(
        config=config,
        service=service,
        bindings=bindings,
        tasks=tasks,
        redactor=redactor,
        log=log,
    )


def _resume_cursor(
    binding: ChannelBinding,
    task_id: str,
    requested: int,
) -> int:
    if binding.has_acknowledged_cursor(task_id):
        return binding.acknowledged_cursor(task_id)
    return max(binding_cursor(binding), max(0, int(requested)))


# Compatibility aliases (legacy naming): edge servers are not core gateways.
AGUIGateway = AGUIChannelServer
build_agui_gateway = build_agui_channel_server


__all__ = [
    "AGUI_CAPABILITIES",
    "AGUIChannelServer",
    "AGUIGateway",
    "AGUIGatewayConfig",
    "AGUIGatewayError",
    "AGUIRunHandle",
    "AGUITaskPage",
    "build_agui_channel_server",
    "build_agui_gateway",
]


def _layout(root: Path) -> WorkspaceLayout:
    return WorkspaceLayout.for_workspace(root)
