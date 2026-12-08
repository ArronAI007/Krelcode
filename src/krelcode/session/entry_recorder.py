"""Persist message/compaction/branch-summary nodes for the entry tree."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Callable, Iterable, Sequence

from ..core.codec import history_from_dicts, history_to_dicts
from ..core.messages import Message
from .entry_tree import load_entry_records

WriteRecord = Callable[[dict[str, object]], None]


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, (int, float, str)):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default
    return default


def message_digest(message: Message) -> str:
    payload = json.dumps(
        history_to_dicts([message])[0],
        ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class EntryRecorder:
    def __init__(
        self,
        path: Path,
        write: WriteRecord,
        session_id: Callable[[], str],
    ) -> None:
        self.path = Path(path)
        self._write = write
        self._session_id = session_id
        self.links: dict[int, str] = {}
        self.digests: dict[int, str] = {}
        self.seq = 0
        self.current_id = ""
        self.pending_parent = ""
        self.inherited_count = 0
        self._load()

    @property
    def current_entry_id(self) -> str:
        return self.current_id

    def _load(self) -> None:
        for record in load_entry_records(self.path):
            if record.get("type") == "entry_inherit":
                self.inherited_count = _as_int(
                    record.get("history_count", 0), 0)
                inherited = str(record.get("parent_entry_id") or "")
                if inherited:
                    self.current_id = inherited
                    self.pending_parent = inherited
                continue
            entry_id = str(record.get("entry_id") or "")
            if not entry_id:
                continue
            index = _as_int(record.get("history_index", -1), -1)
            seq = _as_int(record.get("entry_seq", 0), 0)
            self.seq = max(self.seq, seq)
            if seq >= self.seq:
                self.current_id = entry_id
            if index >= 0:
                self.links[index] = entry_id
                raw = record.get("message")
                if isinstance(raw, dict):
                    parsed = history_from_dicts([raw])
                    if parsed:
                        self.digests[index] = message_digest(parsed[0])

    def _append(
        self,
        *,
        kind: str,
        parent_id: str,
        preview: str,
        payload: dict[str, object] | None = None,
        role: str = "",
        message: object = None,
        history_index: int = -1,
        digest: str = "",
    ) -> str:
        self.seq += 1
        entry_id = f"{self._session_id()}:{self.seq}"
        self._write({
            "type": "entry",
            "entry_id": entry_id,
            "entry_seq": self.seq,
            "parent_entry_id": parent_id,
            "history_index": history_index,
            "entry_digest": digest,
            "kind": kind,
            "role": role or kind,
            "preview": preview[:200],
            "payload": dict(payload or {}),
            "message": message,
        })
        self.current_id = entry_id
        return entry_id

    def set_inherited_parent(
        self,
        entry_id: str,
        history_count: int,
    ) -> None:
        self.pending_parent = str(entry_id or "")
        self.inherited_count = max(0, int(history_count))
        if entry_id:
            self._write({
                "type": "entry_inherit",
                "history_count": self.inherited_count,
                "parent_entry_id": str(entry_id),
            })

    def record_new(self, history: Sequence[Message]) -> None:
        start = min(self.inherited_count, len(history))
        for index in range(start, len(history)):
            if (
                self.links.get(index) is None
                or self.digests.get(index) != message_digest(history[index])
            ):
                break
            start = index + 1
        for index in list(self.links):
            if index >= start:
                self.links.pop(index, None)
                self.digests.pop(index, None)
        # start 回退到 0 说明"历史被重排"（压缩/回退把旧消息挪了位置）。
        # 此时按 digest 全局去重，避免同一消息被重复记录（T022 的根因）。
        recorded = set(self.digests.values()) if start == 0 else set()
        # 历史被压缩后 start 可能回退到 0：此时必须续接当前链头，
        # 否则新条目会从根重开（压缩把 entry 树切成两个根的真实 bug）。
        parent = (
            self.pending_parent
            or (self.links.get(start - 1, "") if start > 0 else "")
            or self.current_id
        )
        for index in range(start, len(history)):
            digest = message_digest(history[index])
            if digest in recorded:
                self.links[index] = self.links.get(index, self.current_id)
                self.digests[index] = digest
                continue
            entry_id = self._append(
                kind="message",
                parent_id=parent,
                preview=str(history[index].content or ""),
                role=history[index].role,
                message=history_to_dicts([history[index]])[0],
                history_index=index,
                digest=digest,
            )
            self.links[index] = entry_id
            self.digests[index] = digest
            parent = entry_id
        self.pending_parent = ""

    def record_rewind_entry(
        self,
        *,
        keep_count: int,
        target_turn_id: str = "",
        reason: str = "",
    ) -> str:
        """追加一条 ``rewind`` 条目：后续消息挂在回退点之下（原条目保留）。"""
        keep = max(0, int(keep_count))
        target = self.links.get(keep - 1, "") if keep > 0 else ""
        entry_id = self._append(
            kind="rewind",
            parent_id=self.current_id,
            preview="rewind",
            payload={
                "target_entry_id": target or self.current_id,
                "keep_count": keep,
                "target_turn_id": str(target_turn_id or ""),
                "reason": str(reason or ""),
            },
        )
        self.pending_parent = entry_id
        return entry_id

    def record_repair(
        self,
        *,
        dropped_count: int,
        reason: str = "",
        at_entry_id: str = "",
    ) -> str:
        """追加一条 ``repair`` 条目：修复只截断**模型视图**，原文仍留在 raw 里。"""
        entry_id = self._append(
            kind="repair",
            parent_id=self.current_id,
            preview="repair",
            payload={
                "dropped_count": max(0, int(dropped_count)),
                "reason": str(reason or ""),
                "at_entry_id": str(at_entry_id or self.current_id),
            },
        )
        self.pending_parent = entry_id
        return entry_id

    def record_compaction(self, event: object, history: Sequence[Message]) -> None:
        """追加一条压缩条目；``covered_entry_ids`` 精确列出被摘要替代的条目。

        覆盖范围用**稳定 entry id** 表达，不用 ``history_index``：历史一旦被重新投影，
        索引就失去意义（这正是压缩后 entry 树从根重开的根因）。
        """
        covered = self._covered_entry_ids(history)
        payload = {
            "before_tokens": getattr(event, "before_tokens", 0),
            "after_tokens": getattr(event, "after_tokens", 0),
            "strategy": getattr(event, "strategy", ""),
            "generation": getattr(event, "generation", 0),
            "checkpoint_id": getattr(event, "checkpoint_id", ""),
            "summary": getattr(event, "summary", ""),
            "covered_entry_ids": list(covered),
        }
        if not payload["summary"]:
            # 压缩失败/无摘要：宁可不落条目，也不落半条（C-1.5）。
            return
        entry_id = self._append(
            kind="compaction",
            parent_id=self.current_id,
            preview="context compacted",
            payload=payload,
        )
        self.pending_parent = entry_id

    def _covered_entry_ids(
        self, history: Sequence[Message],
    ) -> tuple[str, ...]:
        """当前链上、已不在（压缩后）历史里的消息条目 id。"""
        surviving = {message_digest(item) for item in history}
        covered: list[str] = []
        for index, entry_id in sorted(self.links.items()):
            digest = self.digests.get(index, "")
            if digest and digest not in surviving:
                covered.append(entry_id)
        return tuple(covered)

    def record_branch_summary(
        self,
        summary: str,
        *,
        from_turn: str = "",
        to_turn: str = "",
    ) -> None:
        text = str(summary or "").strip()
        if not text:
            return
        entry_id = self._append(
            kind="branch_summary",
            parent_id=self.current_id,
            preview=text,
            payload={
                "summary": text,
                "from_turn": str(from_turn or ""),
                "to_turn": str(to_turn or ""),
            },
        )
        self.pending_parent = entry_id


__all__ = ["EntryRecorder", "message_digest"]
