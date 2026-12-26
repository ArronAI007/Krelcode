"""会话 entry 事实流的读写（流式）。

为什么单独成模块：``session_files.py`` 的职责是"取最后一份 history 快照"，
而 entry 读取要求**流式 + 幂等追加**（SC-005：10 万条不能先全量再投影）。

契约见本地设计产物 ``specs/007-session-entry-projection/``（不入库）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Collection, Iterator, Mapping, Optional, Sequence

from krelcode.core.codec import message_to_dict
from krelcode.core.messages import Message
from krelcode.core.session_entries import EntryKind, SessionEntry, project_entries

__all__ = [
    "append_entry",
    "iter_entries",
    "load_history_projection",
    "migrate_history_to_entries",
]


def iter_entries(
    path: Path,
    *,
    stats: Optional[dict[str, int]] = None,
) -> Iterator[SessionEntry]:
    """逐条产出 entry 记录（生成器，不把文件读成 list）。

    尾部不完整/无法解析的行会被跳过并计入 ``stats["skipped"]``（可见，不静默）。
    """
    target = Path(path)
    if stats is not None:
        stats.setdefault("skipped", 0)
        stats.setdefault("read", 0)
    if not target.is_file():
        return
    with target.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except json.JSONDecodeError:
                if stats is not None:
                    stats["skipped"] += 1
                continue
            if not isinstance(record, Mapping) or record.get("type") != "entry":
                continue
            entry = _entry_from_record(record)
            if entry is None:
                if stats is not None:
                    stats["skipped"] += 1
                continue
            if stats is not None:
                stats["read"] += 1
            yield entry


def append_entry(
    path: Path,
    entry: SessionEntry,
    *,
    known_ids: Collection[str] = (),
) -> bool:
    """追加一条 entry；同一 ``entry_id`` 幂等（返回是否真的写入）。"""
    if entry.entry_id in set(known_ids):
        return False
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "type": "entry",
        "entry_id": entry.entry_id,
        "parent_entry_id": entry.parent_id,
        "kind": EntryKind(entry.kind).value,
        "role": entry.role,
        "payload": dict(entry.payload),
        "message": dict(entry.message) if entry.message is not None else None,
    }
    line = json.dumps(record, ensure_ascii=False)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    return True


def _entry_from_record(record: Mapping[str, object]) -> Optional[SessionEntry]:
    try:
        message = record.get("message")
        payload = record.get("payload")
        return SessionEntry(
            entry_id=str(record.get("entry_id", "") or ""),
            parent_id=str(record.get("parent_entry_id", "") or ""),
            kind=str(record.get("kind", "message") or "message"),
            role=str(record.get("role", "") or ""),
            message=message if isinstance(message, Mapping) else None,
            payload=payload if isinstance(payload, Mapping) else {},
        )
    except ValueError:
        return None


def load_history_projection(
    path: Path,
    *,
    view: str = "model",
) -> tuple[tuple[Message, ...], dict[str, int]]:
    """从 entry 事实流读出历史（``view=model|raw``）。

    没有 entry 时返回空 tuple，让调用方回退到旧快照（C-3.2：投影 > 快照，
    但只有快照的旧会话仍然可读）。
    """
    stats: dict[str, int] = {"skipped": 0, "read": 0}
    entries = list(iter_entries(path, stats=stats))
    if not entries:
        return (), stats
    projection = project_entries(entries, view=view)
    stats["entries"] = len(entries)
    stats["covered"] = len(projection.covered_entry_ids)
    stats["broken"] = len(projection.broken_entry_ids)
    return projection.messages, stats


def migrate_history_to_entries(
    path: Path,
    messages: Sequence[Message],
    *,
    session_id: str = "",
) -> int:
    """把只有快照的旧会话**增量**补成 entry 记录（不重写文件）。

    返回追加的条目数；已有 entry 时直接返回 0（幂等）。
    """
    existing = list(iter_entries(path))
    if existing or not messages:
        return 0
    prefix = str(session_id or Path(path).stem)
    parent = ""
    appended = 0
    for index, message in enumerate(messages, start=1):
        entry = SessionEntry(
            entry_id=f"{prefix}:legacy-{index}",
            parent_id=parent,
            kind=EntryKind.MESSAGE,
            role=message.role,
            message=message_to_dict(message),
            payload={"migrated_from_snapshot": True},
        )
        if append_entry(path, entry):
            appended += 1
            parent = entry.entry_id
    return appended
