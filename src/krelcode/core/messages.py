"""规范化对话消息（wire-free）。

core 只定义与任何 provider 无关的规范格式；
与 OpenAI / Anthropic 等 wire format 的互转一律放在 llm/providers/ 各适配器内。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, Union

ROLE_SYSTEM = "system"
ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"
ROLE_TOOL = "tool"

# 参数非法 JSON 时，适配器把原文塞进这个 key，工具执行层转成 is_error 结果回填，
# 让 LLM 自我修正（错误恢复原则）。这是所有 provider 适配器共同遵守的约定。
INVALID_ARGUMENTS_KEY = "__invalid_arguments__"


@dataclass(frozen=True)
class ImageRef:
    """用户消息附带的图片（多模态输入）。

    data_b64 在内存中携带；会话持久化只存 source_path（防 JSONL 膨胀），
    恢复时按路径重载，源文件已删则丢弃该图。wire 转换在各 provider
    adapter 内完成（OpenAI image_url / Anthropic source / Gemini inline_data）。
    """

    media_type: str            # image/png | image/jpeg | image/webp | image/gif
    data_b64: str
    source_path: Optional[str] = None


@dataclass(frozen=True)
class TextBlock:
    text: str


@dataclass(frozen=True)
class ImageBlock:
    media_type: str
    data_b64: str
    alt: str = ""


@dataclass(frozen=True)
class ResourceBlock:
    uri: str
    name: Optional[str] = None
    mime_type: Optional[str] = None
    text: Optional[str] = None
    blob: Optional[str] = None


@dataclass(frozen=True)
class StructuredBlock:
    data: Dict[str, Any]


ToolResultBlock = Union[TextBlock, ImageBlock, ResourceBlock, StructuredBlock]


@dataclass(frozen=True)
class SteeringInput:
    """运行中插话；可同时携带多模态附件。"""

    text: str
    images: tuple[ImageRef, ...] = ()
    directive: Optional[object] = None


@dataclass(frozen=True)
class ToolCall:
    """assistant 消息里的一次工具调用请求。arguments 已解析为 dict。"""

    id: str
    name: str
    arguments: Dict[str, Any] = field(default_factory=dict)

    @property
    def has_invalid_arguments(self) -> bool:
        return INVALID_ARGUMENTS_KEY in self.arguments


@dataclass
class Message:
    """一条对话消息。四种 role：system / user / assistant / tool。

    provider_meta：不透明的 provider/请求装配状态，例如 Anthropic thinking
    签名、显式 system/evidence block 通道。约定：只有产生它的 adapter 或
    PromptAssembler 可以读写；core/tools 仅负责携带与持久化。
    """

    role: str
    content: Optional[str] = None
    tool_calls: Optional[List[ToolCall]] = None  # 仅 assistant
    tool_call_id: Optional[str] = None           # 仅 tool（结果回填）
    provider_meta: Optional[Dict[str, Any]] = None
    images: Optional[List[ImageRef]] = None      # 仅 user（多模态输入）
    tool_blocks: Optional[List[ToolResultBlock]] = None  # 仅 tool（富结果）
    # Session-only structured facts about a tool result.  These are never
    # serialized to provider wire requests; they let working-context and
    # microcompaction logic preserve names/paths/exit codes after resume.
    tool_name: Optional[str] = None
    tool_is_error: Optional[bool] = None
    tool_meta: Optional[Dict[str, Any]] = None

    # -- 便捷构造 -------------------------------------------------------------

    @classmethod
    def system(
        cls,
        content: str,
        provider_meta: Optional[Dict[str, Any]] = None,
    ) -> "Message":
        return cls(
            role=ROLE_SYSTEM, content=content, provider_meta=provider_meta)

    @classmethod
    def user(cls, content: str,
             images: Optional[List[ImageRef]] = None) -> "Message":
        return cls(role=ROLE_USER, content=content, images=images)

    @classmethod
    def assistant(
        cls,
        content: Optional[str] = None,
        tool_calls: Optional[List[ToolCall]] = None,
    ) -> "Message":
        return cls(role=ROLE_ASSISTANT, content=content, tool_calls=tool_calls)

    @classmethod
    def tool_result(
        cls,
        tool_call_id: str,
        content: str,
        blocks: Optional[List[ToolResultBlock]] = None,
        *,
        tool_name: Optional[str] = None,
        is_error: Optional[bool] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> "Message":
        return cls(
            role=ROLE_TOOL,
            content=content,
            tool_call_id=tool_call_id,
            tool_blocks=blocks,
            tool_name=tool_name,
            tool_is_error=is_error,
            tool_meta=dict(metadata) if metadata else None,
        )


@dataclass(frozen=True)
class HistoryRepairReport:
    """一次历史修复的结果（纯数据，不含时钟与 IO）。

    不变量：``repaired`` 为真时调用方必须把 ``detail`` 暴露给用户——
    静默修复等于隐瞒"上一轮被打断、部分结果被丢弃"。
    """

    dropped_tool_calls: int = 0
    dropped_tool_results: int = 0
    dropped_records: int = 0
    repaired: bool = False
    detail: Tuple[str, ...] = ()

    def as_dict(self) -> Dict[str, object]:
        return {
            "dropped_tool_calls": self.dropped_tool_calls,
            "dropped_tool_results": self.dropped_tool_results,
            "dropped_records": self.dropped_records,
            "repaired": self.repaired,
            "detail": list(self.detail),
        }


def unpaired_tool_calls(history: List[Message]) -> int:
    """返回缺少配对结果的 tool call 数（全量扫描，不只看尾部）。"""
    pending: Dict[str, bool] = {}
    missing = 0
    for message in history:
        if message.role == ROLE_ASSISTANT and message.tool_calls:
            for call in message.tool_calls:
                pending[str(getattr(call, "id", "") or "")] = False
        elif message.role == ROLE_TOOL:
            key = str(message.tool_call_id or "")
            if key in pending:
                pending[key] = True
    for resolved in pending.values():
        if not resolved:
            missing += 1
    return missing


def repair_history(history: List[Message]) -> HistoryRepairReport:
    """打断/取消/崩溃后的历史修复（原地），并报告丢弃了什么。

    取消可能发生在任意点，历史尾部可能残留：

    - ``assistant(tool_calls)`` 而对应 tool 结果缺失 → provider 会拒绝请求
    - 部分 tool 结果 → 与 assistant.tool_calls 不配对

    规则：从尾部级联弹出 tool 消息与带 tool_calls 的 assistant 消息，
    直到最后一条是「纯文本 assistant」或「user」为止。只动尾部，
    不改写中间消息正文。
    """
    dropped_results = 0
    dropped_calls = 0
    while history:
        last = history[-1]
        if last.role == ROLE_TOOL:
            history.pop()
            dropped_results += 1
        elif last.role == ROLE_ASSISTANT and last.tool_calls:
            dropped_calls += 1
            history.pop()
        else:
            break
    detail: List[str] = []
    if dropped_calls:
        detail.append(f"丢弃 {dropped_calls} 条未完成的工具调用")
    if dropped_results:
        detail.append(f"丢弃 {dropped_results} 条工具结果")
    return HistoryRepairReport(
        dropped_tool_calls=dropped_calls,
        dropped_tool_results=dropped_results,
        repaired=bool(dropped_calls or dropped_results),
        detail=tuple(detail),
    )


def sanitize_history(history: List[Message]) -> None:
    """向后兼容包装：只消毒不报告（新代码请用 :func:`repair_history`）。"""
    repair_history(history)
