"""Persist message/compaction/branch-summary nodes for the entry tree."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Callable, Iterable, Sequence

from krelcode.core.codec import history_from_dicts, history_to_dicts
from krelcode.core.messages import Message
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
        #: 当前分支上的消息条目（按模型视图顺序）与其 digest
        self.branch_ids: list[str] = []
        self.branch_digests: list[str] = []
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
            raw = record.get("message")
            kind = str(record.get("kind", "") or "")
            if isinstance(raw, dict) and kind in ("", "message"):
                parsed = history_from_dicts([raw])
                if parsed:
                    digest = message_digest(parsed[0])
                    self.branch_ids.append(entry_id)
                    self.branch_digests.append(digest)
            if index >= 0:
                self.links[index] = entry_id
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
        """把新消息追加到事实流：按**当前分支**的 digest 序列判重。

        为什么不用 ``history_index``：历史被压缩/回退后会重排，索引与条目的对应
        关系就失效了（早先的实现因此把 entry 树切成两个根、并重复记录同一消息）。
        这里改为"按 digest 消费计数"：已在当前分支上的消息复用其条目（不重复写），
        超出已记录次数的同文消息仍然追加（用户确实可能连说两次同样的话）。
        """
        reusable: dict[str, list[str]] = {}
        for digest, entry_id in zip(self.branch_digests, self.branch_ids):
            reusable.setdefault(digest, []).append(entry_id)
        parent = self.pending_parent or self.current_id
        branch_ids: list[str] = []
        branch_digests: list[str] = []
        for index, message in enumerate(history):
            digest = message_digest(message)
            pool = reusable.get(digest)
            if pool:
                entry_id = pool.pop(0)
            else:
                entry_id = self._append(
                    kind="message",
                    parent_id=parent,
                    preview=str(message.content or ""),
                    role=message.role,
                    message=history_to_dicts([message])[0],
                    history_index=index,
                    digest=digest,
                )
            branch_ids.append(entry_id)
            branch_digests.append(digest)
            self.links[index] = entry_id
            self.digests[index] = digest
            parent = entry_id
        for index in list(self.links):
            if index >= len(history):
                self.links.pop(index, None)
                self.digests.pop(index, None)
        self.branch_ids = branch_ids
        self.branch_digests = branch_digests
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
