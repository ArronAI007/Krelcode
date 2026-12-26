"""End-to-end Feishu webhook and durable task-event pump."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import urllib.request
from pathlib import Path
from typing import Mapping, Sequence

import pytest

from krelcode.interfaces.channel.bindings import LocalChannelBindingStore
from krelcode.interfaces.channel.feishu import FeishuChannelConnector, FeishuConnectorConfig
from krelcode.interfaces.channel.feishu_gateway import FeishuGatewayConfig, build_feishu_gateway
from krelcode.interfaces.channel.feishu_gateway_state import FeishuGatewayStateStore
from krelcode.interfaces.channel.feishu_task_pump import FeishuTaskEventPump
from krelcode.interfaces.channel.identity import StaticChannelIdentityResolver
from krelcode.interfaces.channel.input import ChannelInputNormalizer
from krelcode.interfaces.channel.render import ChannelEventRenderer
from krelcode.interfaces.channel.service import ChannelService
from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.channel import (
    ChannelBinding,
    ChannelCapabilities,
    ChannelControlAction,
    ChannelIdentity,
    ChannelInputEvent,
    ChannelInputKind,
    ChannelPolicy,
    ChannelThreadRef,
)
from krelcode.contracts.identity import RuntimeIdentity


class FakeTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Mapping[str, object]]] = []

    def post_json(self, url, payload, *, headers, timeout):
        del headers, timeout
        self.calls.append((url, payload))
        if "tenant_access_token" in url:
            return {
                "code": 0,
                "tenant_access_token": "token-1",
                "expire": 3600,
            }
        return {
            "code": 0,
            "data": {"message_id": f"om-sent-{len(self.calls)}"},
        }


class FakeTaskPort:
    def __init__(self) -> None:
        self.submissions: list[tuple[str, ApplicationRequest]] = []
        self.steers: list[tuple[str, str]] = []
        self.controls: list[tuple[str, ChannelControlAction]] = []
        self.approvals: list[tuple[str, str, str]] = []
        self.user_inputs: list[tuple[str, str, str, str]] = []
        self.records: list[Mapping[str, object]] = []
        self.status = "running"

    async def submit(
        self,
        request: ApplicationRequest,
        binding: ChannelBinding,
        event: ChannelInputEvent,
    ) -> tuple[str, str]:
        del binding, event
        self.submissions.append((request.goal, request))
        return "task-1", "feishu:oc-chat-1"

    async def steer(
        self,
        task_id: str,
        text: str,
        *,
        images: Sequence[object] = (),
    ) -> None:
        del images
        self.steers.append((task_id, text))

    async def control(
        self,
        task_id: str,
        action: ChannelControlAction | str,
    ) -> bool:
        self.controls.append((task_id, ChannelControlAction(action)))
        return True

    async def resolve_approval(
        self,
        task_id: str,
        request_id: str,
        decision: str,
    ) -> bool:
        self.approvals.append((task_id, request_id, decision))
        return True

    async def resolve_user_input(
        self,
        task_id: str,
        request_id: str,
        content: str,
        *,
        action: str = "submit",
    ) -> bool:
        self.user_inputs.append((task_id, request_id, content, action))
        return True

    async def events(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1_000,
    ) -> Sequence[Mapping[str, object]]:
        del task_id, limit
        return [
            record for record in self.records
            if int(record.get("sequence") or 0) > after_sequence
        ]

    async def inspect(self, task_id: str) -> Mapping[str, object]:
        del task_id
        return {"status": self.status}


def message_payload(
    *,
    event_id: str = "evt-1",
    user_id: str = "ou-user-1",
    text: str = "hello",
) -> dict[str, object]:
    return {
        "schema": "2.0",
        "header": {
            "event_id": event_id,
            "event_type": "im.message.receive_v1",
            "token": "verify-1",
            "tenant_key": "tenant-1",
        },
        "event": {
            "sender": {
                "sender_id": {"open_id": user_id},
                "sender_type": "user",
            },
            "message": {
                "message_id": "om-1",
                "root_id": "",
                "chat_id": "oc-chat-1",
                "chat_type": "p2p",
                "message_type": "text",
                "content": json.dumps({"text": text}),
            },
        },
    }


def card_payload(kind: str, value: str) -> dict[str, object]:
    return {
        "schema": "2.0",
        "header": {
            "event_id": f"evt-{kind}",
            "event_type": "card.action.trigger",
            "token": "verify-1",
            "tenant_key": "tenant-1",
        },
        "event": {
            "open_message_id": "om-card-1",
            "context": {"open_chat_id": "oc-chat-1"},
            "operator": {"operator_id": {"open_id": "ou-user-1"}},
            "action": {"value": {"krelcode": {
                "kind": kind,
                "request_id": "request-1",
                "decision": value,
                "text": value,
                "action": "submit",
            }}},
        },
    }


def gateway_config(
    tmp_path: Path,
    *,
    encrypt_key: str = "",
    require_signature: bool = False,
    port: int = 0,
) -> FeishuGatewayConfig:
    return FeishuGatewayConfig(
        connector=FeishuConnectorConfig(
            app_id="app-1",
            app_secret="secret-1",
            verification_token="verify-1",
        ),
        workspace=tmp_path,
        host="127.0.0.1",
        port=port,
        encrypt_key=encrypt_key,
        require_signature=require_signature,
        allowed_user_ids=("ou-user-1",),
        retry_delays=(0.05,),
    )


def make_gateway(
    tmp_path: Path,
    tasks: FakeTaskPort,
    transport: FakeTransport,
    *,
    config: FeishuGatewayConfig | None = None,
):
    resolved = config or gateway_config(tmp_path)
    connector = FeishuChannelConnector(
        resolved.connector,
        transport=transport,
    )
    return build_feishu_gateway(
        resolved,
        tasks,  # type: ignore[arg-type]
        connector=connector,
    )


def test_feishu_gateway_webhook_submits_task_and_is_idempotent(
    tmp_path: Path,
) -> None:
    tasks = FakeTaskPort()
    gateway = make_gateway(tmp_path, tasks, FakeTransport())
    body = json.dumps(message_payload()).encode()

    first = asyncio.run(gateway.handle_webhook(body, {}))
    duplicate = asyncio.run(gateway.handle_webhook(body, {}))

    assert first.status == 200
    assert first.payload["code"] == 0
    assert duplicate.status == 200
    assert len(tasks.submissions) == 1
    binding = gateway.bindings.get(ChannelThreadRef("feishu", "oc-chat-1"))
    assert binding is not None
    assert binding.active_task_id == "task-1"


def test_feishu_gateway_access_is_fail_closed(tmp_path: Path) -> None:
    tasks = FakeTaskPort()
    gateway = make_gateway(tmp_path, tasks, FakeTransport())
    body = json.dumps(message_payload(user_id="ou-unknown")).encode()

    response = asyncio.run(gateway.handle_webhook(body, {}))

    assert response.status == 403
    assert tasks.submissions == []


def test_feishu_gateway_encrypted_signature_and_challenge(
    tmp_path: Path,
) -> None:
    tasks = FakeTaskPort()
    config = gateway_config(
        tmp_path,
        encrypt_key="test-encrypt-key",
        require_signature=True,
    )
    gateway = make_gateway(
        tmp_path, tasks, FakeTransport(), config=config)
    body = json.dumps({"encrypt": (
        "AAECAwQFBgcICQoLDA0OD4VnjfGgceE0p5wq/RT6ZZIi+p90+IXMSMZoXONoUmzL"
        "DpXZZ5Gf9zDauokQjHSk8i0s/XulEABZhfUrJlyMleA="
    )}).encode()
    timestamp = str(int(time.time()))
    nonce = "nonce-1"
    signature = hashlib.sha256(
        timestamp.encode()
        + nonce.encode()
        + b"test-encrypt-key"
        + body
    ).hexdigest()

    response = asyncio.run(gateway.handle_webhook(body, {
        "X-Lark-Signature": signature,
        "X-Lark-Request-Timestamp": timestamp,
        "X-Lark-Request-Nonce": nonce,
    }))

    assert response.status == 200
    assert response.payload == {"challenge": "encrypted-challenge"}


def test_feishu_gateway_routes_approval_and_free_text_user_input(
    tmp_path: Path,
) -> None:
    tasks = FakeTaskPort()
    gateway = make_gateway(tmp_path, tasks, FakeTransport())
    initial = json.dumps(message_payload()).encode()
    asyncio.run(gateway.handle_webhook(initial, {}))

    approval = json.dumps(card_payload("approval", "allow")).encode()
    asyncio.run(gateway.handle_webhook(approval, {}))
    gateway.state.add_pending_user_input(
        thread_key="feishu\x1foc-chat-1",
        task_id="task-1",
        request_id="input-1",
        prompt="Choose target",
        options=("staging", "production"),
        allow_free_text=False,
    )
    answer = json.dumps(message_payload(
        event_id="evt-input-1",
        text="production",
    )).encode()
    asyncio.run(gateway.handle_webhook(answer, {}))

    assert tasks.approvals == [("task-1", "request-1", "allow")]
    assert tasks.user_inputs == [
        ("task-1", "input-1", "production", "submit")]


def test_feishu_gateway_http_health_and_webhook(tmp_path: Path) -> None:
    tasks = FakeTaskPort()
    gateway = make_gateway(tmp_path, tasks, FakeTransport())

    async def scenario() -> None:
        try:
            await gateway.start()
        except PermissionError:
            pytest.skip("sandbox 不允许绑定 loopback HTTP 端口")
        try:
            health = await asyncio.to_thread(_read_json, (
                f"http://127.0.0.1:{gateway.bound_port}/healthz"))
            assert health["status"] == "ok"
            response = await asyncio.to_thread(
                _post_json,
                f"http://127.0.0.1:{gateway.bound_port}"
                "/channels/feishu/events",
                message_payload(),
            )
            assert response["code"] == 0
        finally:
            await gateway.stop()

    asyncio.run(scenario())
    assert len(tasks.submissions) == 1


def test_feishu_task_pump_persists_cursor_and_delivers(
    tmp_path: Path,
) -> None:
    tasks = FakeTaskPort()
    tasks.records = [{
        "task_id": "task-1",
        "sequence": 3,
        "event_type": "RunFinished",
        "timestamp": 1.0,
        "payload": {
            "session_id": "session-1",
            "session_event": {"final_text": "finished", "turn_id": "turn-1"},
        },
    }]
    tasks.status = "completed"
    transport = FakeTransport()
    bindings = LocalChannelBindingStore(tmp_path / "bindings.json")
    bindings.save(ChannelBinding(
        thread=ChannelThreadRef("feishu", "oc-chat-1"),
        principal=RuntimeIdentity("ou-user-1", "tenant-1"),
        session_id="feishu:oc-chat-1",
        active_task_id="task-1",
        capabilities=ChannelCapabilities(
            supports_cards=True,
            supports_buttons=True,
        ),
    ))
    state = FeishuGatewayStateStore(tmp_path / "state.json")
    service = ChannelService(
        identity_resolver=StaticChannelIdentityResolver(
            {},
            fallback_template=RuntimeIdentity(
                "ou-user-1", "tenant-1", auth_method="channel"),
        ),
        bindings=bindings,
        tasks=tasks,
        normalizer=ChannelInputNormalizer(),
        renderer=ChannelEventRenderer(),
        policy=ChannelPolicy(),
    )
    pump = FeishuTaskEventPump(
        bindings=bindings,
        tasks=tasks,
        service=service,
        delivery=FeishuChannelConnector(
            FeishuConnectorConfig("app-1", "secret-1", "verify-1"),
            transport=transport,
        ),
        state=state,
        retry_delays=(0.05,),
    )

    async def scenario() -> None:
        await pump.start()
        try:
            for _ in range(50):
                if state.checkpoint("task-1", "feishu\x1foc-chat-1").terminal:
                    break
                await asyncio.sleep(0.02)
        finally:
            await pump.stop()

    asyncio.run(scenario())

    checkpoint = FeishuGatewayStateStore(
        tmp_path / "state.json").checkpoint(
            "task-1", "feishu\x1foc-chat-1")
    assert checkpoint.cursor == 3
    assert checkpoint.terminal
    assert transport.calls
    assert transport.calls[-1][1]["msg_type"] == "text"


def _read_json(url: str) -> Mapping[str, object]:
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def _post_json(
    url: str,
    payload: Mapping[str, object],
) -> Mapping[str, object]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))
