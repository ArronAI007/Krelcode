"""用户输入统一化：规范化、命令分类、附件展开和可选 Hook 上下文。

输出结构化的 ``InputAction``，由 REPL/API 前台消费。本模块不执行命令，
也不启动 Agent；这样输入语义可以脱离终端独立测试和复用。
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Awaitable, Callable, Optional

from krelcode.core.messages import ImageRef
from .attachments import (
    IMAGE_EXTS,
    MAX_IMAGES,
    expand_at_files,
    load_image_ref,
)
from .commands import CommandKind, CommandRegistry, builtin_command_registry

_IMAGE_SUFFIX_END = re.compile(
    r"\.(?:png|jpe?g|webp|gif)(?![A-Za-z0-9._-])",
    re.IGNORECASE,
)
_ESCAPED_PATH_CHAR = re.compile(r"\\([\\ ()'\"])")


class InputKind(str, Enum):
    EMPTY = "empty"
    PROMPT = "prompt"
    COMMAND = "command"
    UI_COMMAND = "ui_command"
    CONTROL = "control"
    SHELL = "shell"
    MEMORY = "memory"


class InputDelivery(str, Enum):
    """运行中提示词的投递语义。

    STEER：注入当前 turn，模型在下一 step 看到；
    QUEUE：保留为下一条独立用户消息，当前 turn 完成后自动启动。
    """

    STEER = "steer"
    QUEUE = "queue"


_INPUT_KIND_BY_COMMAND = {
    CommandKind.COMMAND: InputKind.COMMAND,
    CommandKind.UI_COMMAND: InputKind.UI_COMMAND,
    CommandKind.CONTROL: InputKind.CONTROL,
    CommandKind.PROMPT: InputKind.COMMAND,
}


@dataclass(frozen=True)
class InputEnvelope:
    """尚未解释的原始输入；source 为 terminal/api/ide 等来源。"""

    raw_text: str
    source: str = "terminal"
    images: tuple[ImageRef, ...] = ()


@dataclass(frozen=True)
class InputAction:
    """完成分类和附件展开后的标准输入动作。"""

    kind: InputKind
    text: str = ""
    raw_text: str = ""
    command: str = ""
    arguments: str = ""
    images: tuple[ImageRef, ...] = ()
    notes: tuple[str, ...] = ()
    source: str = "terminal"
    hook_context: tuple[str, ...] = ()
    delivery: InputDelivery = InputDelivery.STEER

    @property
    def has_attachments(self) -> bool:
        return bool(self.images)


class InputProcessor:
    """把原始输入转换为可入队的 InputAction。"""

    def __init__(
        self,
        workspace_root: Path,
        *,
        expander: Optional[
            Callable[[str, Path], tuple[str, list[str], list[ImageRef]]]
        ] = None,
        hook_context_provider: Optional[
            Callable[[str], Awaitable[tuple[str, ...]]]
        ] = None,
        command_registry: Optional[CommandRegistry] = None,
    ) -> None:
        self.workspace_root = Path(workspace_root)
        self._expander = expander or expand_at_files
        self._hook_context_provider = hook_context_provider
        self.command_registry = command_registry or builtin_command_registry()

    async def process(self, envelope: InputEnvelope) -> InputAction:
        text = envelope.raw_text.strip()
        if not text and not envelope.images:
            return InputAction(
                kind=InputKind.EMPTY,
                raw_text=envelope.raw_text,
                source=envelope.source,
            )
        if not text:
            text = "[图片已粘贴]"

        # Terminal-native shortcuts are classified here but executed by the
        # session/UI layer. They deliberately bypass @file expansion.
        if text.startswith("!"):
            command_text = text[1:].strip()
            return InputAction(
                kind=InputKind.SHELL,
                text=command_text,
                raw_text=envelope.raw_text,
                command=command_text,
                arguments=command_text,
                source=envelope.source,
            )

        if text.startswith("#"):
            memory_text = text[1:].strip()
            return InputAction(
                kind=InputKind.MEMORY,
                text=memory_text,
                raw_text=envelope.raw_text,
                command=memory_text,
                arguments=memory_text,
                source=envelope.source,
            )

        direct_image = await asyncio.to_thread(
            _direct_image_path, text, self.workspace_root)
        if direct_image is not None:
            try:
                image = await asyncio.to_thread(load_image_ref, direct_image.path)
            except (OSError, ValueError) as exc:
                return InputAction(
                    kind=InputKind.PROMPT,
                    text=text,
                    raw_text=envelope.raw_text,
                    notes=(f"{direct_image.path}: 图片不可读（{exc}）",),
                    source=envelope.source,
                )
            attachment = f"[图片 {direct_image.path.name} 已附件]"
            prompt_text = (
                f"{attachment}\n\n{direct_image.remaining}"
                if direct_image.remaining else attachment
            )
            action = InputAction(
                kind=InputKind.PROMPT,
                text=prompt_text,
                raw_text=envelope.raw_text,
                images=(image,),
                notes=(
                    f"{direct_image.path}: 已附加图片"
                    f"（{len(image.data_b64)} 字符 base64）",
                ),
                source=envelope.source,
            )
            if self._hook_context_provider is not None:
                try:
                    context = await self._hook_context_provider(text)
                except Exception:
                    context = ()
                action = await self.with_hook_context(action, tuple(context))
            return action

        if text.startswith("/"):
            command, separator, arguments = text.partition(" ")
            argument_text = arguments.strip() if separator else ""
            spec = self.command_registry.resolve(command)
            kind = (_INPUT_KIND_BY_COMMAND[spec.kind]
                    if spec is not None else InputKind.COMMAND)
            canonical = spec.invocation if spec is not None else command
            normalized_text = (f"{canonical} {argument_text}".strip())
            return InputAction(
                kind=kind,
                text=normalized_text,
                raw_text=envelope.raw_text,
                command=canonical,
                arguments=argument_text,
                source=envelope.source,
            )

        # 文件读取/图片编码是阻塞 IO，不占用事件循环。
        expanded, notes, images = await asyncio.to_thread(
            self._expander, text, self.workspace_root)
        notes = list(notes)
        combined_images = [*envelope.images, *images]
        if envelope.images:
            notes.append(
                f"剪贴板图片已附加（{len(envelope.images)} 张）")
        if len(combined_images) > MAX_IMAGES:
            notes.append(
                f"单条消息最多附加 {MAX_IMAGES} 张图片，"
                f"已忽略后 {len(combined_images) - MAX_IMAGES} 张")
            combined_images = combined_images[:MAX_IMAGES]
        action = InputAction(
            kind=InputKind.PROMPT,
            text=expanded,
            raw_text=envelope.raw_text,
            images=tuple(combined_images),
            notes=tuple(notes),
            source=envelope.source,
        )
        if self._hook_context_provider is not None:
            try:
                context = await self._hook_context_provider(text)
            except Exception:
                # 输入 Hook 是增强项，失败不能吞掉用户输入。
                context = ()
            action = await self.with_hook_context(action, tuple(context))
        return action

    async def with_hook_context(
        self,
        action: InputAction,
        context: tuple[str, ...],
    ) -> InputAction:
        """附加输入 Hook 提供的上下文；保持动作类型和附件不变。"""
        if action.kind is not InputKind.PROMPT or not context:
            return action
        blocks = tuple(f"<hook_context>\n{entry}\n</hook_context>" for entry in context)
        text = "\n\n".join((action.text, *blocks)) if action.text else "\n\n".join(blocks)
        return replace(action, text=text, hook_context=context)


@dataclass(frozen=True)
class _DirectImage:
    path: Path
    remaining: str


def _direct_image_path(
    text: str,
    workspace_root: Path,
) -> Optional[_DirectImage]:
    """Parse a leading image path while preserving any trailing user prompt."""
    source = str(text or "").strip()
    if not source:
        return None

    candidate = ""
    remaining = ""
    if source[0] in "\"'":
        quote = source[0]
        escaped = False
        for index in range(1, len(source)):
            char = source[index]
            if char == quote and not escaped:
                candidate = source[1:index]
                remaining = source[index + 1:].strip()
                break
            escaped = char == "\\" and not escaped
            if char != "\\":
                escaped = False
        if not candidate:
            return None
    else:
        matches = list(_IMAGE_SUFFIX_END.finditer(source))
        if not matches:
            return None
        candidate = source[:matches[-1].end()]
        remaining = source[matches[-1].end():].strip()

    candidate = _ESCAPED_PATH_CHAR.sub(r"\1", candidate.strip())
    if candidate.lower().startswith("file://"):
        candidate = candidate[7:]
    path = Path(candidate).expanduser()
    suffix = path.suffix.lower()
    if suffix not in IMAGE_EXTS:
        return None
    if not path.is_absolute():
        path = Path(workspace_root) / path
    path = path.resolve(strict=False)
    if path.is_file():
        return _DirectImage(path=path, remaining=remaining)
    # A clearly path-shaped absolute/relative image should produce an attachment
    # error instead of being routed to an unknown slash command.
    if (
        source.startswith(("/", "~", "file://"))
        or "/" in candidate
        or "\\" in candidate
    ):
        return _DirectImage(path=path, remaining=remaining)
    return None
