"""Feishu callback normalization and outbound delivery."""

from __future__ import annotations

import asyncio
import json
from typing import Mapping

import pytest

from krelcode.channel.feishu import (
    FeishuChannelConnector,
    FeishuConnectorConfig,
)
from krelcode.contracts.channel import (
    ChannelBinding,
    ChannelCapabilities,
    ChannelIdentity,
    ChannelInputKind,
    ChannelOutputEvent,
    ChannelOutputKind,
    ChannelThreadRef,
)
from krelcode.contracts.identity import RuntimeIdentity


class FakeTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Mapping[str, object], Mapping[str, str]]] = []

    def post_json(self, url, payload, *, headers, timeout):
        self.calls.append((url, payload, headers))
        if "tenant_access_token" in url:
            return {
                "code": 0,
                "tenant_access_token": "token-1",
                "expire": 3600,
            }
        return {
            "code": 0,
            "msg": "ok",
            "data": {"message_id": "om_sent"},
        }


def connector(transport: FakeTransport) -> FeishuChannelConnector:
    return FeishuChannelConnector(
        FeishuConnectorConfig(
            app_id="app-1",
            app_secret="secret-1",
            verification_token="verify-1",
        ),
        transport=transport,
    )


def message_payload() -> dict[str, object]:
    return {
        "schema": "2.0",
        "header": {
            "event_id": "evt-1",
            "event_type": "im.message.receive_v1",
            "token": "verify-1",
            "tenant_key": "tenant-1",
        },
        "event": {
            "sender": {
                "sender_id": {"open_id": "ou-user-1"},
                "sender_type": "user",
            },
            "message": {
                "message_id": "om-1",
                "root_id": "om-root",
                "chat_id": "oc-chat-1",
                "chat_type": "p2p",
                "message_type": "text",
                "content": json.dumps({"text": "hello"}),
            },
        },
    }


def test_feishu_challenge_and_message_event() -> None:
    transport = FakeTransport()
    channel = connector(transport)

    challenge = channel.parse_callback({
        "type": "url_verification",
        "token": "verify-1",
        "challenge": "challenge-1",
    })
    event = channel.parse_callback(message_payload()).event

    assert challenge.response == {"challenge": "challenge-1"}
    assert event is not None
    assert event.thread.channel_id == "feishu"
    assert event.thread.thread_id == "oc-chat-1"
    assert event.thread.parent_thread_id == "om-root"
    assert event.sender.external_user_id == "ou-user-1"
    assert event.sender.tenant_id == "tenant-1"
    assert event.kind is ChannelInputKind.MESSAGE
    assert event.text == "hello"
    assert event.reply_to == "om-1"
    assert event.event_id == "evt-1"


def test_feishu_rejects_invalid_verification_token() -> None:
    channel = connector(FakeTransport())
    payload = message_payload()
    payload["header"]["token"] = "wrong"

    with pytest.raises(PermissionError):
        channel.parse_callback(payload)


def test_feishu_card_action_maps_to_approval() -> None:
    channel = connector(FakeTransport())
    event = channel.parse_callback({
        "schema": "2.0",
        "header": {
            "event_id": "evt-card-1",
            "event_type": "card.action.trigger",
            "token": "verify-1",
            "tenant_key": "tenant-1",
        },
        "event": {
            "open_message_id": "om-1",
            "open_chat_id": "oc-chat-1",
            "operator": {"operator_id": {"open_id": "ou-user-1"}},
            "action": {"value": {"krelcode": {
                "kind": "approval",
                "request_id": "approval-1",
                "decision": "allow",
            }}},
        },
    }).event

    assert event is not None
    assert event.kind is ChannelInputKind.APPROVAL
    assert event.request_id == "approval-1"
    assert event.decision == "allow"
    assert event.thread.thread_id == "oc-chat-1"
    assert event.event_id == "evt-card-1"


def test_feishu_deliver_card_and_cache_token() -> None:
    transport = FakeTransport()
    channel = connector(transport)
    binding = ChannelBinding(
        thread=ChannelThreadRef("feishu", "oc-chat-1"),
        principal=RuntimeIdentity("alice", "tenant-1"),
        capabilities=ChannelCapabilities(
            supports_cards=True,
            supports_buttons=True,
        ),
    )
    output = ChannelOutputEvent(
        thread=binding.thread,
        kind=ChannelOutputKind.APPROVAL,
        text="需要审批 run_command",
        event_id="event-output-1",
        reply_to="om-1",
        payload={
            "request_id": "approval-1",
            "options": ["allow", "deny"],
        },
    )

    receipt = asyncio.run(channel.deliver(binding, output))

    assert receipt.delivered
    assert receipt.external_message_id == "om_sent"
    assert len(transport.calls) == 2
    assert "tenant_access_token" in transport.calls[0][0]
    assert transport.calls[1][0].endswith("/om-1/reply")
    body = transport.calls[1][1]
    assert body["msg_type"] == "interactive"
    card = json.loads(str(body["content"]))
    assert card["header"]["title"]["content"] == "Approval"
    button_values = card["elements"][1]["actions"][0]["value"]
    assert button_values["krelcode"]["decision"] == "allow"
