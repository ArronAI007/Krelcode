"""会话 entry 事实流与历史投影（纯数据 + 纯函数）。

为什么在 ``core``：``agent``（组装请求历史）与 ``session``（写入/载入/回退）都要用同一套
投影规则，而两者不能互相 import。``core`` 是唯一都能看见的层，且这里不需要 IO。

两条不变量（见 ``specs/007-session-entry-projection/data-model.md``）：

1. entry 是 append-only 的事实流；压缩、修复、回退都是"再追加一条"。
2. 历史是投影：``raw`` = 全部 message 原文；``model`` = 当前分支祖先链上应用
   compaction / repair / rewind 之后的结果。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable, Mapping, Optional, Sequence, Tuple

from .codec import message_from_dict
from .messages import Message

__all__ = [
    "EntryKind",
    "HistoryProjection",
    "SessionEntry",
    "project_entries",
]


class EntryKind(str, Enum):
    MESSAGE = "message"
    COMPACTION = "compaction"
    REPAIR = "repair"
    REWIND = "rewind"
    BRANCH_SUMMARY = "branch_summary"


@dataclass(frozen=True)
class SessionEntry:
    """事实流的一条记录（不可变）。"""

    entry_id: str
    parent_id: str = ""
    kind: EntryKind | str = EntryKind.MESSAGE
    role: str = ""
    message: Optional[Mapping[str, object]] = None
    payload: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        entry_id = str(self.entry_id or "").strip()
        if not entry_id:
            raise ValueError("SessionEntry.entry_id 不能为空")
        object.__setattr__(self, "entry_id", entry_id)
        object.__setattr__(self, "parent_id", str(self.parent_id or "").strip())
        object.__setattr__(self, "kind", EntryKind(self.kind))
        object.__setattr__(self, "role", str(self.role or ""))
        object.__setattr__(
            self, "payload", dict(self.payload or {}))

    @property
    def is_message(self) -> bool:
        return EntryKind(self.kind) is EntryKind.MESSAGE


@dataclass(frozen=True)
class HistoryProjection:
    """一次投影的结果（纯数据）。"""

    view: str = "model"
    messages: Tuple[Message, ...] = ()
    covered_entry_ids: Tuple[str, ...] = ()
    truncated_at: str = ""
    head_entry_id: str = ""
    #: 链条断裂：``parent_id`` 指向不存在的条目（可见，不静默截断）
    broken_entry_ids: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        view = str(self.view or "model").strip().lower()
        if view not in {"raw", "model"}:
            raise ValueError(f"未知历史视图: {self.view!r}")
        object.__setattr__(self, "view", view)
        object.__setattr__(self, "messages", tuple(self.messages))
        object.__setattr__(
            self, "covered_entry_ids", tuple(
                str(item) for item in self.covered_entry_ids))
        object.__setattr__(
            self, "broken_entry_ids", tuple(
                str(item) for item in self.broken_entry_ids))


def _message_of(entry: SessionEntry) -> Optional[Message]:
    if not entry.is_message or not isinstance(entry.message, Mapping):
        return None
    try:
        return message_from_dict(dict(entry.message))
    except (TypeError, ValueError, KeyError):
        return None


def _chain(
    entries: Sequence[SessionEntry],
    head: str,
) -> Tuple[SessionEntry, ...]:
    """从 ``head`` 沿 parent 走到根，返回正序（根 → head）。"""
    by_id = {entry.entry_id: entry for entry in entries}
    ordered: list[SessionEntry] = []
    seen: set[str] = set()
    current = str(head or "")
    while current and current in by_id and current not in seen:
        seen.add(current)
        ordered.append(by_id[current])
        current = by_id[current].parent_id
    ordered.reverse()
    return tuple(ordered)


def project_entries(
    entries: Iterable[SessionEntry],
    view: str = "model",
) -> HistoryProjection:
    """把事实流投影成历史。

    ``raw``：全部 message 条目原文（压缩/修复/回退都不减少）。
    ``model``：当前分支祖先链上应用 compaction / repair / rewind 的结果。

    纯函数：不写文件、不读时钟；同一输入同一输出。
    """
    items = tuple(entries)
    resolved_view = str(view or "model").strip().lower()
    if resolved_view == "raw":
        messages = [
            message for message in (_message_of(entry) for entry in items)
            if message is not None
        ]
        known_ids = {entry.entry_id for entry in items}
        # raw 也要报断链：审计同样需要知道"这条记录挂不上祖先链"。
        broken_raw = tuple(
            entry.entry_id for entry in items
            if entry.parent_id and entry.parent_id not in known_ids
        )
        return HistoryProjection(
            view="raw",
            messages=tuple(messages),
            head_entry_id=items[-1].entry_id if items else "",
            broken_entry_ids=broken_raw,
        )

    head = items[-1].entry_id if items else ""
    branch = _chain(items, head)
    known = {entry.entry_id for entry in items}
    broken = tuple(
        entry.entry_id for entry in branch
        if entry.parent_id and entry.parent_id not in known
    )
    by_id = {entry.entry_id: entry for entry in items}
    covered: list[str] = []
    truncated_at = ""
    body: list[Message] = []
    for entry in branch:
        kind = EntryKind(entry.kind)
        if kind is EntryKind.MESSAGE:
            message = _message_of(entry)
            # system 由调用方按当前工作区注入（每轮都会变，不能进投影），
            # 否则历史重排时会追加一条"新 system"条目并导致投影与快照不一致。
            if message is not None and message.role != "system":
                body.append(message)
            continue
        if kind is EntryKind.COMPACTION:
            raw_ids = entry.payload.get("covered_entry_ids", ())
            ids = tuple(
                str(item) for item in raw_ids) if isinstance(
                    raw_ids, (list, tuple, set, frozenset)) else ()
            summary = str(entry.payload.get("summary", "") or "")
            if not ids or not summary:
                continue
            covered_set = set(ids)
            removed_ids: list[str] = []
            filtered: list[Message] = []
            insert_at: int | None = None
            for message in body:
                matched = [
                    entry_id for entry_id in covered_set
                    if entry_id not in removed_ids
                    and _entry_message_matches(by_id.get(entry_id), message)
                ]
                if matched:
                    removed_ids.append(matched[0])
                    if insert_at is None:
                        insert_at = len(filtered)
                    continue
                filtered.append(message)
            covered.extend(removed_ids)
            position = insert_at if insert_at is not None else len(filtered)
            filtered.insert(
                position, Message.user(f"[compacted summary]\n{summary}"))
            body = filtered
            continue
        if kind is EntryKind.REPAIR:
            truncated_at = entry.entry_id
            raw_count = entry.payload.get("dropped_count", 0)
            count = int(raw_count) if isinstance(raw_count, (int, float, str)) else 0
            if count > 0 and body:
                body = body[:-min(count, len(body))]
            continue
        if kind is EntryKind.REWIND:
            target = str(entry.payload.get("target_entry_id", "") or "")
            if target and target in by_id:
                body = [
                    message
                    for message in (
                        _message_of(item) for item in _chain(items, target)
                    )
                    if message is not None
                ]
            continue
    return HistoryProjection(
        view="model",
        messages=tuple(body),
        covered_entry_ids=tuple(dict.fromkeys(covered)),
        truncated_at=truncated_at,
        head_entry_id=head,
        broken_entry_ids=broken,
    )


def _entry_message_matches(entry: Optional[SessionEntry], message: Message) -> bool:
    """粗匹配：同一 role 且正文相同（用于把覆盖 id 映射到 model 视图里的消息）。"""
    if entry is None or not entry.is_message:
        return False
    source = entry.message if isinstance(entry.message, Mapping) else {}
    return (
        str(source.get("role", "")) == message.role
        and str(source.get("content", "") or "") == str(message.content or "")
    )
