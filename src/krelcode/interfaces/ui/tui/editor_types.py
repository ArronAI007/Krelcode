"""Editor control types shared by terminal input and key handlers."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from krelcode.core.messages import ImageRef


class ReplControl(str, Enum):
    """终端控制键产生的非文本动作。"""

    INTERRUPT = "interrupt"
    CYCLE_PERMISSION = "cycle-permission"
    APPROVE_DIFF = "approve-diff"
    REJECT_DIFF = "reject-diff"


@dataclass(frozen=True)
class TerminalSubmission:
    """带投递语义的一次文本提交。"""

    text: str
    queue_next: bool = False
    images: tuple[ImageRef, ...] = ()


__all__ = ["ReplControl", "TerminalSubmission"]
