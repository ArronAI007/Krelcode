"""Stream JSON to Channel input conversion without a package cycle."""

from __future__ import annotations

from typing import Optional

from ..contracts.channel import (
    ChannelAttachment,
    ChannelControlAction,
    ChannelIdentity,
    ChannelInputEvent,
    ChannelInputKind,
    ChannelThreadRef,
)
from krelcode.session.stream_json_parse import StreamControlMessage, StreamUserMessage


def stream_channel_event(
    message: StreamUserMessage | StreamControlMessage,
    *,
    channel_id: str,
    thread_id: str,
    external_user_id: str,
    tenant_id: str = "",
    organization_id: str = "",
) -> Optional[ChannelInputEvent]:
    thread = ChannelThreadRef(channel_id, thread_id)
    sender = ChannelIdentity(
        channel_id,
        external_user_id,
        tenant_id=tenant_id,
        organization_id=organization_id,
    )
    if isinstance(message, StreamUserMessage):
        attachments = tuple(
            ChannelAttachment(
                name=image.source_path or f"image-{index}",
                media_type=image.media_type,
                size=len(image.data_b64),
                content_ref=image.data_b64,
            )
            for index, image in enumerate(message.images)
        )
        return ChannelInputEvent(
            thread=thread,
            sender=sender,
            kind=ChannelInputKind.MESSAGE,
            text=message.content,
            request_id=message.request_id,
            attachments=attachments,
            event_id=f"stream:{message.request_id}" if message.request_id else "",
        )
    if message.subtype == "permission_response":
        return ChannelInputEvent(
            thread=thread,
            sender=sender,
            kind=ChannelInputKind.APPROVAL,
            request_id=message.request_id,
            decision=message.decision,
        )
    if message.subtype == "user_input_response":
        return ChannelInputEvent(
            thread=thread,
            sender=sender,
            kind=ChannelInputKind.USER_INPUT,
            request_id=message.request_id,
            text=message.content,
            metadata={"action": message.action},
        )
    if message.subtype == "interrupt":
        return ChannelInputEvent(
            thread=thread,
            sender=sender,
            kind=ChannelInputKind.CONTROL,
            control=ChannelControlAction.INTERRUPT_ACTION,
        )
    if message.subtype == "end":
        return ChannelInputEvent(
            thread=thread,
            sender=sender,
            kind=ChannelInputKind.CONTROL,
            metadata={"session_end": True},
        )
    return None


__all__ = ["stream_channel_event"]
