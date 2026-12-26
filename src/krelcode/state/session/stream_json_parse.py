"""Input-line parsing for the stream-json protocol."""

from __future__ import annotations


import json
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional
from krelcode.contracts.agent import AgentContract
from krelcode.contracts.application import ApplicationRequest
from krelcode.core.messages import ImageRef, Message, ToolCall
from .stream_json_contracts import parse_contracts
from .stream_json_schema import StreamJsonSchemaError, validate_input_message


class StreamJsonProtocolError(ValueError):
    """输入消息不符合 stream-json 协议。"""


@dataclass(frozen=True)
class StreamUserMessage:
    content: str
    request_id: str = ""
    images: tuple[ImageRef, ...] = ()
    application: Optional[ApplicationRequest] = field(default=None, compare=False)
    agent_contract: Optional[AgentContract] = field(default=None, compare=False)


@dataclass(frozen=True)
class StreamControlMessage:
    subtype: str
    request_id: str = ""
    decision: str = ""
    action: str = ""
    content: str = ""





def parse_input_line(line: str) -> StreamUserMessage | StreamControlMessage:
    """解析 stdin 的一行；兼容 string 与 content-block 形式的内容。"""
    text = line.strip()
    if not text:
        raise StreamJsonProtocolError("空输入行")
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise StreamJsonProtocolError(f"JSON 解析失败: {exc.msg}") from exc
    if not isinstance(value, dict):
        raise StreamJsonProtocolError("输入必须是 JSON 对象")

    message_type = value.get("type")
    if message_type == "control":
        subtype = str(value.get("subtype", "")).strip()
        if subtype in {"end", "interrupt"}:
            _validate_input_envelope(value)
            return StreamControlMessage(subtype)
        if subtype == "permission_response":
            request_id = _control_request_id(value, subtype)
            decision = str(value.get("decision", "")).strip().lower()
            if decision not in {"allow", "deny", "always"}:
                raise StreamJsonProtocolError(
                    "permission_response.decision 必须为 allow/deny/always")
            _validate_input_envelope(value)
            return StreamControlMessage(
                subtype=subtype,
                request_id=request_id,
                decision=decision,
            )
        if subtype == "user_input_response":
            request_id = _control_request_id(value, subtype)
            action = str(value.get("action", "")).strip().lower()
            if action not in {"accept", "cancel"}:
                raise StreamJsonProtocolError(
                    "user_input_response.action 必须为 accept/cancel")
            content = value.get("content", "")
            if content is None:
                content = ""
            if not isinstance(content, str):
                raise StreamJsonProtocolError(
                    "user_input_response.content 必须是字符串")
            content = content.strip()
            if len(content) > 32_000:
                raise StreamJsonProtocolError(
                    "user_input_response.content 超过 32000 字符限制")
            if action == "accept" and not content:
                raise StreamJsonProtocolError(
                    "user_input_response.accept 需要非空 content")
            if action == "cancel" and content:
                raise StreamJsonProtocolError(
                    "user_input_response.cancel 不能携带 content")
            _validate_input_envelope(value)
            return StreamControlMessage(
                subtype=subtype,
                request_id=request_id,
                action=action,
                content=content,
            )
        else:
            raise StreamJsonProtocolError(f"未知 control.subtype: {subtype!r}")
    if message_type != "user":
        raise StreamJsonProtocolError("type 必须为 user 或 control")

    envelope = value.get("message")
    if envelope is not None:
        if not isinstance(envelope, dict):
            raise StreamJsonProtocolError("message 必须是对象")
        if envelope.get("role", "user") != "user":
            raise StreamJsonProtocolError("message.role 必须为 user")
        raw_content = envelope.get("content")
        request_id = str(
            value.get("request_id", envelope.get("request_id", ""))).strip()
        raw_application = value.get(
            "application", envelope.get("application"))
        raw_contract = value.get(
            "agent_contract", envelope.get("agent_contract"))
    else:
        raw_content = value.get("content")
        request_id = str(value.get("request_id", "")).strip()
        raw_application = value.get("application")
        raw_contract = value.get("agent_contract")

    content, images = _parse_content(raw_content)
    if not content.strip() and not images:
        raise StreamJsonProtocolError("user.content 不能为空")
    try:
        application, agent_contract = parse_contracts(
            raw_application,
            raw_contract,
            content=content,
            request_id=request_id,
        )
    except ValueError as exc:
        raise StreamJsonProtocolError(str(exc)) from exc
    _validate_input_envelope(value)
    return StreamUserMessage(
        content=content,
        request_id=request_id,
        images=tuple(images),
        application=application,
        agent_contract=agent_contract,
    )


def _validate_input_envelope(value: Mapping[str, Any]) -> None:
    try:
        validate_input_message(value)
    except StreamJsonSchemaError as exc:
        raise StreamJsonProtocolError(str(exc)) from exc


def _control_request_id(value: Mapping[str, Any], subtype: str) -> str:
    request_id = str(value.get("request_id", "")).strip()
    if not request_id:
        raise StreamJsonProtocolError(f"{subtype}.request_id 不能为空")
    if len(request_id) > 512:
        raise StreamJsonProtocolError(f"{subtype}.request_id 超过长度限制")
    return request_id


def _parse_content(raw_content: Any) -> tuple[str, list[ImageRef]]:
    if isinstance(raw_content, str):
        return raw_content, []
    if not isinstance(raw_content, list):
        raise StreamJsonProtocolError("user.content 必须是字符串或 content block 数组")

    text_parts: list[str] = []
    images: list[ImageRef] = []
    for block in raw_content:
        if isinstance(block, str):
            text_parts.append(block)
            continue
        if not isinstance(block, dict):
            raise StreamJsonProtocolError("content block 必须是对象")
        block_type = block.get("type")
        if block_type in {"text", "input_text"}:
            text = block.get("text")
            if not isinstance(text, str):
                raise StreamJsonProtocolError("text block 缺少 text 字符串")
            text_parts.append(text)
            continue
        if block_type == "image":
            source = block.get("source")
            if isinstance(source, dict):
                media_type = source.get("media_type")
                data_b64 = source.get("data")
                source_path = source.get("path")
            else:
                media_type = block.get("media_type")
                data_b64 = block.get("data")
                source_path = block.get("source_path")
            if not isinstance(media_type, str) or not isinstance(data_b64, str):
                raise StreamJsonProtocolError("image block 缺少 media_type/data")
            images.append(ImageRef(
                media_type=media_type,
                data_b64=data_b64,
                source_path=str(source_path) if source_path else None,
            ))
            continue
        raise StreamJsonProtocolError(f"不支持的 content block: {block_type!r}")
    return "\n".join(text_parts), images


def _tool_call_payload(tool_call: ToolCall) -> Dict[str, Any]:
    return {
        "id": tool_call.id,
        "name": tool_call.name,
        "arguments": dict(tool_call.arguments),
    }


def _message_payload(message: Message) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "role": message.role,
        "content": message.content,
    }
    if message.tool_calls:
        payload["tool_calls"] = [
            _tool_call_payload(tool_call) for tool_call in message.tool_calls
        ]
    if message.tool_call_id:
        payload["tool_call_id"] = message.tool_call_id
    return payload
