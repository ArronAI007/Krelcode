"""Thin Channel orchestration over Session, Task and semantic events."""

from __future__ import annotations

from dataclasses import replace
from typing import Mapping, Optional

from ..contracts.channel import (
    ChannelAuditPort,
    ChannelBinding,
    ChannelBindingStorePort,
    ChannelCapabilities,
    ChannelControlAction,
    ChannelDeliveryPort,
    ChannelDeliveryReceipt,
    ChannelIdentityResolverPort,
    ChannelIdentity,
    ChannelInputEvent,
    ChannelInputKind,
    ChannelNormalizedInput,
    ChannelOutputKind,
    ChannelPolicy,
    ChannelTaskPort,
    ChannelThreadRef,
)
from ..contracts.semantic_events import EventVisibility, SemanticCategory
from ..core.session_events import SessionEvent
from ..session.semantic_protocol import event_cursor
from .input import ChannelInputNormalizer
from .render import ChannelEventRenderer
from .delivery_policy import EventDeliveryPolicy
from .view_policy import viewer_from_binding


class NullChannelAudit(ChannelAuditPort):
    def record(
        self,
        event_type: str,
        data: Mapping[str, object],
    ) -> None:
        return None


class ChannelService:
    """Own Channel bindings and interaction routing, never Task authority."""

    def __init__(
        self,
        *,
        identity_resolver: ChannelIdentityResolverPort,
        bindings: ChannelBindingStorePort,
        tasks: ChannelTaskPort,
        normalizer: ChannelInputNormalizer,
        renderer: ChannelEventRenderer,
        policy: ChannelPolicy,
        audit: Optional[ChannelAuditPort] = None,
        delivery_policy: Optional[EventDeliveryPolicy] = None,
    ) -> None:
        self.identity_resolver = identity_resolver
        self.bindings = bindings
        self.tasks = tasks
        self.normalizer = normalizer
        self.renderer = renderer
        self.policy = policy
        self.audit = audit or NullChannelAudit()
        self.delivery_policy = delivery_policy or EventDeliveryPolicy()

    def ensure_binding(
        self,
        event: ChannelInputEvent,
        *,
        capabilities: ChannelCapabilities,
    ) -> ChannelBinding:
        principal = self.identity_resolver.resolve(event.sender)
        binding = self.bindings.ensure(
            event.thread,
            principal=principal,
            capabilities=capabilities,
            session_id=(
                f"{event.thread.channel_id}:{event.thread.thread_id}"),
        )
        self.audit.record("channel.binding", {
            "channel_id": binding.thread.channel_id,
            "thread_id": binding.thread.thread_id,
            "principal_id": binding.principal.principal_id,
            "tenant_id": binding.principal.tenant_id,
            "session_id": binding.session_id,
            "task_id": binding.active_task_id,
        })
        return binding

    async def handle_input(
        self,
        event: ChannelInputEvent,
        *,
        capabilities: Optional[ChannelCapabilities] = None,
    ) -> ChannelNormalizedInput:
        if self.bindings.processed(event.event_id):
            raise ValueError(f"重复 Channel 事件: {event.event_id}")
        binding = self.ensure_binding(
            event,
            capabilities=capabilities or ChannelCapabilities(),
        )
        if binding.metadata.get("last_input_event_id") == event.event_id:
            self.bindings.mark_processed(event.event_id)
            return self.normalizer.normalize(binding, event)
        normalized = self.normalizer.normalize(binding, event)
        kind = ChannelInputKind(event.kind)
        self.audit.record("channel.input", {
            "event_id": event.event_id,
            "channel_id": binding.thread.channel_id,
            "thread_id": binding.thread.thread_id,
            "kind": kind.value,
            "principal_id": binding.principal.principal_id,
            "task_id": binding.active_task_id,
            "attachments": len(event.attachments),
        })

        if kind is ChannelInputKind.APPROVAL:
            await self._resolve_approval(binding, event)
        elif kind is ChannelInputKind.USER_INPUT:
            await self._resolve_user_input(binding, event)
        elif kind is ChannelInputKind.CONTROL:
            await self._route_control(binding, event)
        elif kind is ChannelInputKind.TASK_SELECT:
            self._select_task(binding, event)
        elif (
            binding.active_task_id
            and normalized.delivery == "steer"
            and not bool(event.metadata.get("new_task"))
        ):
            await self.tasks.steer(
                binding.active_task_id,
                normalized.text,
            )
        else:
            task_id, session_id = await self.tasks.submit(
                normalized.application,
                binding,
                event,
            )
            self.bindings.save(binding.with_task(
                task_id,
                session_id=session_id,
                source_event_id=event.event_id,
            ))
        if kind not in {
            ChannelInputKind.MESSAGE,
        } or binding.active_task_id:
            current = self.bindings.get(binding.thread)
            if current is not None:
                self.bindings.save(current.with_input_event(event.event_id))
        self.bindings.mark_processed(event.event_id)
        return normalized

    def attach_external_input(
        self,
        event: ChannelInputEvent,
        *,
        task_id: str,
        session_id: str = "",
        capabilities: Optional[ChannelCapabilities] = None,
    ) -> ChannelBinding:
        """Bind a task submitted by an existing Runner.

        This is the compatibility path for REPL and Stream JSON, which already
        own turn lifecycle and only need Channel identity, binding and auditing.
        """
        if self.bindings.processed(event.event_id):
            raise ValueError(f"重复 Channel 事件: {event.event_id}")
        binding = self.ensure_binding(
            event,
            capabilities=capabilities or ChannelCapabilities(),
        )
        self.normalizer.normalize(binding, event)
        updated = self.bindings.save(binding.with_task(
            task_id,
            session_id=session_id,
            source_event_id=event.event_id,
        ))
        self.bindings.mark_processed(event.event_id)
        return updated

    async def deliver_event(
        self,
        binding: ChannelBinding,
        event: SessionEvent,
        delivery: ChannelDeliveryPort,
    ) -> Optional[ChannelDeliveryReceipt]:
        viewer = viewer_from_binding(binding)
        delivery_decision = self.delivery_policy.decide(
            event,
            viewer,
            subscriber_key=(
                f"{binding.principal.principal_id}:{binding.thread.key}"),
        )
        if not delivery_decision.deliver:
            self.audit.record("channel.delivery_suppressed", {
                "channel_id": binding.thread.channel_id,
                "thread_id": binding.thread.thread_id,
                "event_id": (
                    f"{event.task_id or event.turn_id}:{event.sequence}"),
                "event_class": delivery_decision.event_class.value,
                "reason": delivery_decision.reason,
            })
            return ChannelDeliveryReceipt(
                delivered=True,
                metadata={
                    "suppressed": True,
                    "event_class": delivery_decision.event_class.value,
                },
            )
        output = self.renderer.render(binding, event)
        if output is None:
            return None
        limit = min(
            self.policy.max_output_chars,
            binding.capabilities.max_text_chars,
        )
        if len(output.text) > limit:
            output = replace(
                output,
                text=output.text[:max(0, limit - 1)] + "…",
            )
        receipt = await delivery.deliver(binding, output)
        self.audit.record("channel.delivery", {
            "channel_id": binding.thread.channel_id,
            "thread_id": binding.thread.thread_id,
            "event_id": output.event_id,
            "output_kind": ChannelOutputKind(output.kind).value,
            "category": SemanticCategory(output.category).value,
            "visibility": EventVisibility(output.visibility).value,
            "delivered": receipt.delivered,
            "error": receipt.error,
        })
        if receipt.delivered:
            current = self.bindings.get(binding.thread)
            if current is not None and current.active_task_id == event.task_id:
                self.bindings.save(current.with_cursor(event_cursor(
                    task_id=event.task_id,
                    turn_id=event.turn_id,
                    sequence=event.sequence,
                )))
        return receipt

    def resume_in_other_channel(
        self,
        source: ChannelThreadRef,
        target: ChannelThreadRef,
        *,
        capabilities: Optional[ChannelCapabilities] = None,
        target_identity: Optional[ChannelIdentity] = None,
    ) -> ChannelBinding:
        if not self.policy.allow_cross_channel_continuation:
            raise PermissionError("当前 Channel Policy 禁止跨入口续接")
        binding = self.bindings.rebind_thread(
            source,
            target,
            capabilities=capabilities or ChannelCapabilities(),
        )
        if target_identity is not None:
            target_principal = self.identity_resolver.resolve(target_identity)
            if (
                target_principal.principal_id
                != binding.principal.principal_id
                or target_principal.tenant_id != binding.principal.tenant_id
            ):
                raise PermissionError(
                    "目标 Channel 身份无权续接该 Task")
        self.audit.record("channel.continuation", {
            "source_channel_id": source.channel_id,
            "source_thread_id": source.thread_id,
            "target_channel_id": target.channel_id,
            "target_thread_id": target.thread_id,
            "principal_id": binding.principal.principal_id,
            "task_id": binding.active_task_id,
        })
        return binding

    async def _resolve_approval(
        self,
        binding: ChannelBinding,
        event: ChannelInputEvent,
    ) -> None:
        task_id = self._require_task(binding)
        if not event.request_id or not event.decision:
            raise ValueError("审批输入缺少 request_id/decision")
        accepted = await self.tasks.resolve_approval(
            task_id, event.request_id, event.decision)
        if not accepted:
            raise ValueError("审批请求无效或已过期")

    async def _resolve_user_input(
        self,
        binding: ChannelBinding,
        event: ChannelInputEvent,
    ) -> None:
        task_id = self._require_task(binding)
        if not event.request_id:
            raise ValueError("用户输入缺少 request_id")
        accepted = await self.tasks.resolve_user_input(
            task_id,
            event.request_id,
            event.text,
            action=str(event.metadata.get("action") or "submit"),
        )
        if not accepted:
            raise ValueError("用户输入请求无效或已过期")

    async def _route_control(
        self,
        binding: ChannelBinding,
        event: ChannelInputEvent,
    ) -> None:
        if bool(event.metadata.get("session_end")):
            return
        task_id = self._require_task(binding)
        action = ChannelControlAction(event.control or ChannelControlAction.STEER)
        if action is ChannelControlAction.STEER:
            await self.tasks.steer(task_id, event.text)
            return
        accepted = await self.tasks.control(task_id, action)
        if not accepted:
            raise ValueError(f"Task 控制失败: {action.value}")

    def _select_task(
        self,
        binding: ChannelBinding,
        event: ChannelInputEvent,
    ) -> None:
        task_id = str(event.metadata.get("task_id") or event.text).strip()
        if not task_id:
            raise ValueError("TASK_SELECT 缺少 task_id")
        session_id = str(event.metadata.get("session_id") or "")
        self.bindings.save(binding.with_task(
            task_id, session_id=session_id))

    @staticmethod
    def _require_task(binding: ChannelBinding) -> str:
        if not binding.active_task_id:
            raise ValueError("当前 Channel thread 没有活动 Task")
        return binding.active_task_id


__all__ = ["ChannelService", "NullChannelAudit"]
