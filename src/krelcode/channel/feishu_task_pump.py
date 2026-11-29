"""Eventually-consistent Daemon task journal to Feishu delivery pump."""

from __future__ import annotations

import asyncio
import time
from typing import Callable, Mapping, Optional, Protocol, Sequence

from ..contracts.channel import (
    ChannelBinding,
    ChannelDeliveryPort,
    ChannelDeliveryReceipt,
    ChannelTaskPort,
)
from ..core.events import (
    RunCancelled,
    RunFailed,
    RunFinished,
    UserInputRequested,
    UserInputResolved,
)
from ..core.session_events import SessionEvent
from .feishu_gateway_state import FeishuGatewayStateStore
from .service import ChannelService
from .task_events import decode_task_event

TERMINAL_TASK_STATUSES = {
    "completed",
    "failed",
    "cancelled",
    "timed_out",
    "interrupted",
}


class FeishuTaskEventPort(ChannelTaskPort, Protocol):
    async def events(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1_000,
    ) -> Sequence[Mapping[str, object]]: ...

    async def inspect(self, task_id: str) -> Mapping[str, object]: ...


class FeishuTaskEventPump:
    """Poll durable task events and project them through Channel rendering."""

    def __init__(
        self,
        *,
        bindings: object,
        tasks: FeishuTaskEventPort,
        service: ChannelService,
        delivery: ChannelDeliveryPort,
        state: FeishuGatewayStateStore,
        channel_id: str = "feishu",
        poll_interval_seconds: float = 0.5,
        batch_size: int = 500,
        retry_delays: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0),
        log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.bindings = bindings
        self.tasks = tasks
        self.service = service
        self.delivery = delivery
        self.state = state
        self.channel_id = channel_id
        self.poll_interval_seconds = max(0.05, float(poll_interval_seconds))
        self.batch_size = max(1, min(1_000, int(batch_size)))
        self.retry_delays = tuple(
            max(0.05, float(value))
            for value in (retry_delays or (1.0, 2.0, 5.0, 10.0, 30.0))
        )
        self.log = log or (lambda _text: None)
        self._pumps: dict[str, asyncio.Task[None]] = {}
        self._scanner: Optional[asyncio.Task[None]] = None
        self._wakeup = asyncio.Event()
        self._closed = False

    async def start(self) -> None:
        if self._scanner is not None:
            return
        self._closed = False
        self._scanner = asyncio.create_task(
            self._scan_loop(), name="feishu-gateway-scanner")

    async def stop(self) -> None:
        self._closed = True
        self._wakeup.set()
        scanner = self._scanner
        self._scanner = None
        tasks = tuple(self._pumps.values())
        self._pumps.clear()
        for task in tasks:
            task.cancel()
        if scanner is not None:
            scanner.cancel()
        pending = [item for item in (*tasks, scanner) if item is not None]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def wake(self) -> None:
        self._wakeup.set()

    @property
    def active_count(self) -> int:
        return sum(
            1 for task in self._pumps.values()
            if not task.done())

    async def scan_once(self) -> None:
        list_bindings = getattr(self.bindings, "list_all", None)
        if not callable(list_bindings):
            return
        bindings = list_bindings()
        for binding in bindings:
            if not isinstance(binding, ChannelBinding):
                continue
            if binding.thread.channel_id != self.channel_id:
                continue
            if not binding.active_task_id:
                continue
            self.ensure_binding(binding)

    def ensure_binding(self, binding: ChannelBinding) -> None:
        task_id = binding.active_task_id
        if not task_id or self._closed:
            return
        stream_key = f"{task_id}\x1f{binding.thread.key}"
        existing = self._pumps.get(stream_key)
        if existing is not None and not existing.done():
            return
        checkpoint = self.state.checkpoint(task_id, binding.thread.key)
        if checkpoint.terminal:
            return
        task = asyncio.create_task(
            self._run_task(binding),
            name=f"feishu-pump:{task_id}",
        )
        self._pumps[stream_key] = task

        def on_done(finished: asyncio.Task[None]) -> None:
            self._pump_done(stream_key, finished)

        task.add_done_callback(on_done)

    async def _scan_loop(self) -> None:
        while not self._closed:
            try:
                await self.scan_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log(f"[feishu:gateway] binding scan failed: {exc}")
            self._wakeup.clear()
            try:
                await asyncio.wait_for(
                    self._wakeup.wait(),
                    timeout=self.poll_interval_seconds,
                )
            except asyncio.TimeoutError:
                pass

    async def _run_task(self, binding: ChannelBinding) -> None:
        task_id = binding.active_task_id
        binding_key = binding.thread.key
        cursor = self.state.checkpoint(task_id, binding_key).cursor
        if cursor <= 0:
            cursor = _cursor_from_binding(binding.event_cursor)
        retry_index = 0
        terminal = False
        while not self._closed:
            try:
                records = await self.tasks.events(
                    task_id,
                    after_sequence=cursor,
                    limit=self.batch_size,
                )
                retry_index = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.state.record_cursor(
                    task_id,
                    binding_key,
                    cursor,
                    last_error=f"{type(exc).__name__}: {exc}",
                )
                self.log(
                    f"[feishu:gateway] task {task_id} event read failed: {exc}")
                await self._sleep_retry(retry_index)
                retry_index += 1
                continue

            if records:
                progressed = False
                for record in records:
                    sequence = _int(record.get("sequence"))
                    if sequence <= cursor:
                        continue
                    progressed = True
                    event = decode_task_event(record)
                    if event is not None:
                        self._observe_input_event(binding, event)
                        await self._deliver_with_retry(
                            binding, event)
                    cursor = max(cursor, sequence)
                    self.state.record_cursor(
                        task_id, binding_key, cursor)
                if progressed:
                    continue

            status = await self._task_status(task_id)
            if status in TERMINAL_TASK_STATUSES:
                terminal = True
                break
            await asyncio.sleep(self.poll_interval_seconds)

        if terminal:
            self.state.record_cursor(
                task_id, binding_key, cursor, terminal=True)
            self.state.clear_pending_user_inputs(binding_key)
            self._release_terminal_binding(binding)

    async def _deliver_with_retry(
        self,
        binding: ChannelBinding,
        event: SessionEvent,
    ) -> None:
        retry_index = 0
        while not self._closed:
            try:
                receipt = await self.service.deliver_event(
                    binding, event, self.delivery)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                receipt = ChannelDeliveryReceipt(
                    delivered=False,
                    error=f"{type(exc).__name__}: {exc}",
                    retryable=True,
                )
            if receipt is None or receipt.delivered:
                return
            self.log(
                f"[feishu:gateway] delivery failed task={event.task_id} "
                f"seq={event.sequence}: {receipt.error}")
            await self._sleep_retry(retry_index)
            retry_index += 1

    def _observe_input_event(
        self,
        binding: ChannelBinding,
        event: SessionEvent,
    ) -> None:
        item = event.event
        if isinstance(item, UserInputRequested):
            self.state.add_pending_user_input(
                thread_key=binding.thread.key,
                task_id=event.task_id,
                request_id=item.request_id,
                prompt=item.prompt,
                options=tuple(item.options),
                allow_free_text=item.allow_free_text,
            )
        elif isinstance(item, UserInputResolved):
            self.state.remove_pending_user_input(
                binding.thread.key, item.request_id)
        elif isinstance(item, (RunFinished, RunFailed, RunCancelled)):
            self.state.clear_pending_user_inputs(binding.thread.key)

    async def _task_status(self, task_id: str) -> str:
        try:
            state = await self.tasks.inspect(task_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.log(
                f"[feishu:gateway] task {task_id} inspect failed: {exc}")
            return ""
        return str(state.get("status") or "")

    def _release_terminal_binding(self, binding: ChannelBinding) -> None:
        get_binding = getattr(self.bindings, "get", None)
        save_binding = getattr(self.bindings, "save", None)
        if not callable(get_binding) or not callable(save_binding):
            return
        current = get_binding(binding.thread)
        if current is None or current.active_task_id != binding.active_task_id:
            return
        try:
            save_binding(current.with_task(""))
        except Exception as exc:
            self.log(
                f"[feishu:gateway] release task binding failed: {exc}")

    async def _sleep_retry(self, attempt: int) -> None:
        delay = self.retry_delays[min(
            max(0, attempt), len(self.retry_delays) - 1)]
        await asyncio.sleep(delay)

    def _pump_done(
        self,
        stream_key: str,
        finished: asyncio.Task[None],
    ) -> None:
        if self._pumps.get(stream_key) is finished:
            self._pumps.pop(stream_key, None)
        if finished.cancelled():
            return
        error = finished.exception()
        if error is not None:
            self.log(
                f"[feishu:gateway] task stream {stream_key} pump failed: {error}")
            self.wake()


def _cursor_from_binding(value: str) -> int:
    text = str(value or "").strip()
    if not text:
        return 0
    try:
        return max(0, int(text.rsplit(":", 1)[-1]))
    except ValueError:
        return 0


def _int(value: object) -> int:
    try:
        return int(str(value)) if value not in (None, "") else 0
    except (TypeError, ValueError):
        return 0


__all__ = [
    "FeishuTaskEventPort",
    "FeishuTaskEventPump",
    "TERMINAL_TASK_STATUSES",
]
