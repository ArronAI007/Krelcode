"""Transport-only Feishu/Lark Channel connector using the Open API."""

from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Mapping, Optional, Protocol

from ..contracts.channel import (
    ChannelAttachment,
    ChannelBinding,
    ChannelCapabilities,
    ChannelControlAction,
    ChannelDeliveryPort,
    ChannelDeliveryReceipt,
    ChannelIdentity,
    ChannelInputEvent,
    ChannelInputKind,
    ChannelOutputEvent,
    ChannelOutputKind,
    ChannelThreadRef,
)
from ..contracts.semantic_events import SemanticCategory

FEISHU_CHANNEL_ID = "feishu"


class FeishuConnectorError(RuntimeError):
    pass


class JSONPostTransport(Protocol):
    def post_json(
        self,
        url: str,
        payload: Mapping[str, object],
        *,
        headers: Mapping[str, str],
        timeout: float,
    ) -> Mapping[str, object]: ...


class FeishuInputServicePort(Protocol):
    async def handle_input(
        self,
        event: ChannelInputEvent,
        *,
        capabilities: Optional[ChannelCapabilities] = None,
    ) -> object: ...


class UrllibJSONPostTransport:
    def post_json(
        self,
        url: str,
        payload: Mapping[str, object],
        *,
        headers: Mapping[str, str],
        timeout: float,
    ) -> Mapping[str, object]:
        request = urllib.request.Request(
            url,
            data=json.dumps(
                dict(payload),
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8"),
            headers={
                "Content-Type": "application/json; charset=utf-8",
                **dict(headers),
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            raise FeishuConnectorError(
                f"Feishu HTTP {exc.code}: {detail[:500]}") from exc
        except OSError as exc:
            raise FeishuConnectorError(
                f"Feishu HTTP request failed: {exc}") from exc
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FeishuConnectorError(
                "Feishu 返回了无效 JSON") from exc
        if not isinstance(decoded, Mapping):
            raise FeishuConnectorError("Feishu 返回类型不是 object")
        return decoded


@dataclass(frozen=True)
class FeishuConnectorConfig:
    app_id: str
    app_secret: str
    verification_token: str = ""
    base_url: str = "https://open.feishu.cn"
    receive_id_type: str = "chat_id"
    timeout_seconds: float = 15.0
    allow_group_mentions: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "app_id", "app_secret", "verification_token", "base_url",
            "receive_id_type",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.app_id or not self.app_secret:
            raise ValueError("Feishu Connector 需要 app_id/app_secret")
        object.__setattr__(
            self, "base_url", self.base_url.rstrip("/"))
        object.__setattr__(
            self, "timeout_seconds",
            max(1.0, float(self.timeout_seconds)))

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
    ) -> "FeishuConnectorConfig":
        raw_metadata = raw.get("metadata")
        return cls(
            app_id=str(raw.get("app_id") or ""),
            app_secret=str(raw.get("app_secret") or ""),
            verification_token=str(raw.get("verification_token") or ""),
            base_url=str(
                raw.get("base_url") or "https://open.feishu.cn"),
            receive_id_type=str(raw.get("receive_id_type") or "chat_id"),
            timeout_seconds=_float(raw.get("timeout_seconds"), 15.0),
            allow_group_mentions=bool(
                raw.get("allow_group_mentions", True)),
            metadata=(
                dict(raw_metadata)
                if isinstance(raw_metadata, Mapping) else {}),
        )


@dataclass(frozen=True)
class FeishuCallbackResult:
    challenge: str = ""
    event: Optional[ChannelInputEvent] = None
    response: Mapping[str, object] = field(default_factory=dict)


class FeishuChannelConnector(ChannelDeliveryPort):
    """Feishu callback normalization and outbound message delivery."""

    channel_id = FEISHU_CHANNEL_ID

    def __init__(
        self,
        config: FeishuConnectorConfig,
        *,
        transport: Optional[JSONPostTransport] = None,
    ) -> None:
        self.config = config
        self.transport = transport or UrllibJSONPostTransport()
        self._token = ""
        self._token_expires_at = 0.0

    @property
    def capabilities(self) -> ChannelCapabilities:
        return ChannelCapabilities(
            supports_threads=True,
            supports_cards=True,
            supports_buttons=True,
            supports_markdown=True,
            supports_attachments=True,
            supports_artifacts=True,
            supports_streaming_edit=False,
            max_text_chars=8_000,
            max_attachment_bytes=30 * 1024 * 1024,
        )

    def parse_callback(
        self,
        payload: Mapping[str, object],
    ) -> FeishuCallbackResult:
        challenge = str(payload.get("challenge") or "")
        if challenge:
            self._verify_token(payload.get("token"))
            return FeishuCallbackResult(
                challenge=challenge,
                response={"challenge": challenge},
            )
        header_raw = payload.get("header")
        header = header_raw if isinstance(header_raw, Mapping) else {}
        self._verify_token(header.get("token") or payload.get("token"))
        event_type = str(header.get("event_type") or payload.get("type") or "")
        event_raw = payload.get("event")
        event = event_raw if isinstance(event_raw, Mapping) else {}
        if event_type == "im.message.receive_v1":
            return FeishuCallbackResult(
                event=self._message_event(header, event))
        if event_type in {
            "card.action.trigger",
            "card.action.trigger_v1",
        }:
            return FeishuCallbackResult(
                event=self._card_action_event(header, event))
        return FeishuCallbackResult(response={"code": 0})

    async def receive_callback(
        self,
        payload: Mapping[str, object],
        service: FeishuInputServicePort,
    ) -> FeishuCallbackResult:
        result = self.parse_callback(payload)
        if result.event is not None:
            await service.handle_input(
                result.event,
                capabilities=self.capabilities,
            )
        return result

    async def deliver(
        self,
        binding: ChannelBinding,
        output: ChannelOutputEvent,
    ) -> ChannelDeliveryReceipt:
        if binding.thread.channel_id != self.channel_id:
            return ChannelDeliveryReceipt(
                delivered=False,
                error="binding 不属于 Feishu channel",
            )
        try:
            token = await self._tenant_token()
            message_type, content = self._message_payload(binding, output)
            body: dict[str, object] = {
                "msg_type": message_type,
                "content": json.dumps(content, ensure_ascii=False),
                "uuid": output.event_id[:50],
            }
            if output.reply_to:
                endpoint = (
                    f"{self.config.base_url}/open-apis/im/v1/messages/"
                    f"{output.reply_to}/reply")
            else:
                body["receive_id"] = binding.thread.thread_id
                endpoint = (
                    f"{self.config.base_url}/open-apis/im/v1/messages"
                    f"?receive_id_type={self.config.receive_id_type}")
            response = await asyncio.to_thread(
                self.transport.post_json,
                endpoint,
                body,
                headers={"Authorization": f"Bearer {token}"},
                timeout=self.config.timeout_seconds,
            )
        except Exception as exc:
            return ChannelDeliveryReceipt(
                delivered=False,
                error=f"{type(exc).__name__}: {exc}",
                retryable=True,
            )
        code = _int(response.get("code"))
        if code != 0:
            return ChannelDeliveryReceipt(
                delivered=False,
                error=str(response.get("msg") or f"Feishu error {code}"),
                retryable=code in {99991400, 99991663, 99991668},
                metadata={"feishu_code": code},
            )
        data = response.get("data")
        nested = data if isinstance(data, Mapping) else {}
        return ChannelDeliveryReceipt(
            delivered=True,
            external_message_id=str(nested.get("message_id") or ""),
            metadata={"feishu_code": code},
        )

    async def _tenant_token(self) -> str:
        if self._token and time.time() < self._token_expires_at - 30:
            return self._token
        response = await asyncio.to_thread(
            self.transport.post_json,
            (
                f"{self.config.base_url}/open-apis/auth/v3/"
                "tenant_access_token/internal"
            ),
            {
                "app_id": self.config.app_id,
                "app_secret": self.config.app_secret,
            },
            headers={},
            timeout=self.config.timeout_seconds,
        )
        if _int(response.get("code")) != 0:
            raise FeishuConnectorError(
                f"Feishu token 获取失败: {response.get('msg') or response}")
        self._token = str(response.get("tenant_access_token") or "")
        if not self._token:
            raise FeishuConnectorError("Feishu token 响应缺少 tenant_access_token")
        self._token_expires_at = time.time() + _float(
            response.get("expire"), 3600.0)
        return self._token

    def _message_payload(
        self,
        binding: ChannelBinding,
        output: ChannelOutputEvent,
    ) -> tuple[str, Mapping[str, object]]:
        kind = ChannelOutputKind(output.kind)
        category = SemanticCategory(output.category)
        if (
            kind in {
                ChannelOutputKind.CARD,
                ChannelOutputKind.APPROVAL,
                ChannelOutputKind.ARTIFACT,
            }
            and binding.capabilities.supports_cards
        ):
            return "interactive", {
                "config": {"wide_screen_mode": True},
                "header": {
                    "template": "blue",
                    "title": {
                        "tag": "plain_text",
                        "content": (
                            category.value.title()
                            if category is not SemanticCategory.INTERNAL
                            else kind.value.title()
                        ),
                    },
                },
                "elements": self._card_elements(output),
            }
        return "text", {"text": output.text or category.value}

    def _card_elements(
        self,
        output: ChannelOutputEvent,
    ) -> list[Mapping[str, object]]:
        category = SemanticCategory(output.category)
        elements: list[Mapping[str, object]] = [{
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": output.text or category.value,
            },
        }]
        options = output.payload.get("options")
        request_id = str(output.payload.get("request_id") or "")
        input_kind = str(output.payload.get("kind") or "approval")
        if isinstance(options, (list, tuple)) and request_id:
            actions = []
            for option in options:
                decision = str(option)
                actions.append({
                    "tag": "button",
                    "text": {
                        "tag": "plain_text",
                        "content": decision,
                    },
                    "type": "primary" if decision == "allow" else "default",
                    "value": {
                        "krelcode": {
                            "kind": input_kind,
                            "request_id": request_id,
                            "decision": decision,
                            "text": decision,
                            "action": "submit",
                        },
                    },
                })
            elements.append({"tag": "action", "actions": actions})
        return elements

    def _message_event(
        self,
        header: Mapping[str, object],
        event: Mapping[str, object],
    ) -> ChannelInputEvent:
        sender_raw = event.get("sender")
        sender = sender_raw if isinstance(sender_raw, Mapping) else {}
        sender_id_raw = sender.get("sender_id")
        sender_id = (
            sender_id_raw if isinstance(sender_id_raw, Mapping) else {})
        external_user_id = str(
            sender_id.get("open_id")
            or sender_id.get("union_id")
            or sender_id.get("user_id")
            or "")
        message_raw = event.get("message")
        message = message_raw if isinstance(message_raw, Mapping) else {}
        chat_id = str(message.get("chat_id") or "")
        root_id = str(message.get("root_id") or "")
        message_id = str(message.get("message_id") or "")
        message_type = str(message.get("message_type") or "text")
        content_raw = message.get("content")
        content = self._decode_content(content_raw)
        text = self._extract_text(content)
        attachments: list[ChannelAttachment] = []
        image_key = str(content.get("image_key") or "")
        file_key = str(content.get("file_key") or "")
        if image_key:
            attachments.append(ChannelAttachment(
                name=str(content.get("file_name") or image_key),
                media_type=str(content.get("mime_type") or "image/*"),
                content_ref=image_key,
                metadata={"feishu_image_key": image_key},
            ))
        if file_key:
            attachments.append(ChannelAttachment(
                name=str(content.get("file_name") or file_key),
                media_type=str(
                    content.get("mime_type") or "application/octet-stream"),
                content_ref=file_key,
                metadata={"feishu_file_key": file_key},
            ))
        thread_id = chat_id or root_id or message_id
        if not thread_id:
            raise FeishuConnectorError("Feishu message 缺少 chat/thread id")
        return ChannelInputEvent(
            thread=ChannelThreadRef(
                self.channel_id,
                thread_id,
                parent_thread_id=root_id,
                metadata={"chat_id": chat_id},
            ),
            sender=ChannelIdentity(
                self.channel_id,
                external_user_id,
                tenant_id=str(header.get("tenant_key") or ""),
                metadata={"sender_type": sender.get("sender_type", "")},
            ),
            kind=ChannelInputKind.MESSAGE,
            text=text,
            attachments=tuple(attachments),
            reply_to=message_id,
            event_id=str(header.get("event_id") or message_id),
            metadata={
                "chat_id": chat_id,
                "message_id": message_id,
                "root_id": root_id,
                "parent_id": str(message.get("parent_id") or ""),
                "chat_type": str(message.get("chat_type") or ""),
                "message_type": message_type,
            },
        )

    def _card_action_event(
        self,
        header: Mapping[str, object],
        event: Mapping[str, object],
    ) -> ChannelInputEvent:
        action_raw = event.get("action")
        action = action_raw if isinstance(action_raw, Mapping) else {}
        value_raw = action.get("value")
        value = value_raw if isinstance(value_raw, Mapping) else {}
        nested_raw = value.get("krelcode")
        nested = nested_raw if isinstance(nested_raw, Mapping) else value
        kind_text = str(nested.get("kind") or "")
        open_message_id = str(
            event.get("open_message_id")
            or event.get("message_id")
            or _context_value(event, "open_message_id")
            or header.get("event_id")
            or "")
        operator_raw = event.get("operator")
        operator = operator_raw if isinstance(operator_raw, Mapping) else {}
        operator_id_raw = operator.get("operator_id")
        operator_id = (
            operator_id_raw if isinstance(operator_id_raw, Mapping) else {})
        external_user_id = str(
            operator_id.get("open_id")
            or operator_id.get("union_id")
            or operator_id.get("user_id")
            or event.get("open_id")
            or "")
        chat_id = str(
            event.get("open_chat_id")
            or event.get("chat_id")
            or _context_value(event, "open_chat_id")
            or open_message_id)
        if kind_text == "approval":
            kind = ChannelInputKind.APPROVAL
        elif kind_text == "user_input":
            kind = ChannelInputKind.USER_INPUT
        elif kind_text == "control":
            kind = ChannelInputKind.CONTROL
        else:
            kind = ChannelInputKind.MESSAGE
        control = nested.get("control")
        return ChannelInputEvent(
            thread=ChannelThreadRef(self.channel_id, chat_id),
            sender=ChannelIdentity(
                self.channel_id,
                external_user_id,
                tenant_id=str(header.get("tenant_key") or ""),
            ),
            kind=kind,
            text=str(nested.get("text") or ""),
            request_id=str(nested.get("request_id") or ""),
            decision=str(nested.get("decision") or ""),
            control=(
                ChannelControlAction(str(control))
                if control is not None else None),
            reply_to=open_message_id,
            event_id=str(header.get("event_id") or ""),
            metadata={
                "card_action": dict(nested),
                "action": str(nested.get("action") or "submit"),
            },
        )

    def _verify_token(self, token: object) -> None:
        expected = self.config.verification_token
        if expected and str(token or "") != expected:
            raise PermissionError("Feishu verification token 不匹配")

    @staticmethod
    def _decode_content(value: object) -> Mapping[str, object]:
        if isinstance(value, Mapping):
            return dict(value)
        if not isinstance(value, str) or not value:
            return {}
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return {"text": value}
        return dict(decoded) if isinstance(decoded, Mapping) else {}

    def _extract_text(self, content: Mapping[str, object]) -> str:
        text = str(content.get("text") or "")
        if text:
            return text
        post = content.get("post")
        if isinstance(post, Mapping):
            return _post_text(post)
        return str(content.get("content") or "")


def _post_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        return "\n".join(
            item for item in (_post_text(child) for child in value.values())
            if item)
    if isinstance(value, (list, tuple)):
        return "\n".join(
            item for item in (_post_text(child) for child in value) if item)
    return ""


def _context_value(event: Mapping[str, object], key: str) -> str:
    context_raw = event.get("context")
    context = context_raw if isinstance(context_raw, Mapping) else {}
    return str(context.get(key) or "")


def _int(value: object) -> int:
    try:
        return int(str(value)) if value not in (None, "") else 0
    except (TypeError, ValueError):
        return 0


def _float(value: object, default: float) -> float:
    try:
        return float(str(value)) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


__all__ = [
    "FEISHU_CHANNEL_ID",
    "FeishuCallbackResult",
    "FeishuChannelConnector",
    "FeishuConnectorConfig",
    "FeishuConnectorError",
    "JSONPostTransport",
    "UrllibJSONPostTransport",
]
