"""排队输入的意图与去向。

位置说明：这些 DTO 被 ``core`` 的收件箱与 ``session``/``agent`` 同时使用，而
``core`` 不允许 import ``contracts``（零上行依赖），因此规范home是 ``core``。

两种意图、没有第三种（见 ``contracts/input-intents.md``）：

* ``steering``：本轮内、当前 assistant 之后生效（下一个安全点合并，不打断工具批次）；
* ``follow_up``：本轮结束之后，作为下一轮首条用户输入。

去向（``DeliveryOutcome``）是**一条输入恰好一个终态**；``PENDING_CONFIRMATION`` 是唯一
中间态：上一轮 ``failed`` / ``cancelled`` 时把输入留在队列里等用户确认，而不是自动
重放用户意图（也不能丢弃）。

纯数据 + 纯函数：没有 IO/时钟；``enqueued_at`` 由调用方注入。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Mapping, Sequence, Tuple

__all__ = [
    "DeliveryOutcome",
    "InputIntent",
    "QueuedInput",
    "TERMINAL_OUTCOMES",
]


class InputIntent(str, Enum):
    STEERING = "steering"
    FOLLOW_UP = "follow_up"


class DeliveryOutcome(str, Enum):
    MERGED_IN_TURN = "merged_in_turn"
    SCHEDULED_NEXT_TURN = "scheduled_next_turn"
    PENDING_CONFIRMATION = "pending_confirmation"
    RETURNED_TO_USER = "returned_to_user"
    FAILED_VISIBLE = "failed_visible"


#: 写一次即不可改的终态；其余（``PENDING_CONFIRMATION``）是中间态。
TERMINAL_OUTCOMES: Tuple[DeliveryOutcome, ...] = (
    DeliveryOutcome.MERGED_IN_TURN,
    DeliveryOutcome.SCHEDULED_NEXT_TURN,
    DeliveryOutcome.RETURNED_TO_USER,
    DeliveryOutcome.FAILED_VISIBLE,
)


@dataclass(frozen=True)
class QueuedInput:
    """一条排队输入及其意图（不可变；状态记录在 outcome 上）。"""

    input_id: str
    intent: InputIntent
    text: str = ""
    images: Tuple[object, ...] = ()
    directive: object | None = None
    enqueued_at: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "input_id", str(self.input_id or "").strip())
        if not self.input_id:
            raise ValueError("QueuedInput.input_id 不能为空")
        object.__setattr__(self, "intent", InputIntent(self.intent))
        object.__setattr__(self, "text", str(self.text or ""))
        object.__setattr__(self, "images", tuple(self.images or ()))

    @property
    def summary(self) -> str:
        text = self.text.strip() or "[image attachment]"
        return text if len(text) <= 60 else text[:60] + "…"

    def as_dict(self) -> Mapping[str, object]:
        return {
            "input_id": self.input_id,
            "intent": InputIntent(self.intent).value,
            "text": self.text,
            "images": len(self.images),
            "has_directive": self.directive is not None,
            "enqueued_at": float(self.enqueued_at),
        }
