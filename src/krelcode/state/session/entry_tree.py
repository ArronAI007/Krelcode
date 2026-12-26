"""Entry-level session tree derived from append-only entry records."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Sequence

from krelcode.core.codec import history_from_dicts
from krelcode.core.messages import Message


@dataclass
class EntryNode:
    entry_id: str
    parent_id: str
    role: str
    preview: str
    kind: str = "message"
    payload: dict[str, object] = field(default_factory=dict)
    message: Optional[Message] = None
    history_index: int = -1
    children: List["EntryNode"] = field(default_factory=list)


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, (int, float, str)):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default
    return default


def load_entry_records(path: Path) -> List[dict[str, object]]:
    records: List[dict[str, object]] = []
    try:
        with Path(path).open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if record.get("type") == "entry":
                    records.append(record)
    except OSError:
        return []
    return records


def build_entry_tree(records: Sequence[dict[str, object]]) -> List[EntryNode]:
    nodes: dict[str, EntryNode] = {}
    order: list[str] = []
    for record in records:
        entry_id = str(record.get("entry_id") or "")
        if not entry_id or entry_id in nodes:
            continue
        message = None
        raw = record.get("message")
        if isinstance(raw, dict):
            parsed = history_from_dicts([raw])
            message = parsed[0] if parsed else None
        kind = str(record.get("kind") or "message")
        payload = record.get("payload")
        nodes[entry_id] = EntryNode(
            entry_id=entry_id,
            parent_id=str(record.get("parent_entry_id") or ""),
            role=str(record.get("role") or (message.role if message else kind)),
            preview=str(record.get("preview") or ""),
            kind=kind,
            payload=dict(payload) if isinstance(payload, dict) else {},
            message=message,
            history_index=_as_int(record.get("history_index", -1), -1),
        )
        order.append(entry_id)
    roots: List[EntryNode] = []
    for entry_id in order:
        node = nodes[entry_id]
        parent = nodes.get(node.parent_id)
        if parent is not None and parent is not node:
            parent.children.append(node)
        else:
            roots.append(node)
    return roots


def flatten_entry_tree(roots: Sequence[EntryNode]) -> List[EntryNode]:
    flat: List[EntryNode] = []

    def visit(node: EntryNode) -> None:
        flat.append(node)
        for child in node.children:
            visit(child)

    for root in roots:
        visit(root)
    return flat


def entry_history(node: EntryNode, roots: Sequence[EntryNode]) -> List[Message]:
    """Rebuild history from the root path to one entry.

    A compaction node replays the compacted context, not the pre-compaction
    history: keep the system prompt and inject the stored summary.
    """
    by_id: dict[str, EntryNode] = {item.entry_id: item for item in flatten_entry_tree(roots)}
    if node.kind == "compaction":
        summary = str(node.payload.get("summary") or "").strip()
        if summary:
            messages: list[Message] = []
            ancestor = by_id.get(node.parent_id) if node.parent_id else None
            while ancestor is not None:
                if ancestor.message is not None:
                    messages.append(ancestor.message)
                ancestor = (
                    by_id.get(ancestor.parent_id)
                    if ancestor.parent_id else None)
            system = next(
                (message for message in reversed(messages)
                 if message.role == "system"), None)
            return ([system] if system is not None else []) + [
                Message.user(summary)]
    chain: list[EntryNode] = []
    current: Optional[EntryNode] = node
    while current is not None:
        chain.append(current)
        current = by_id.get(current.parent_id) if current.parent_id else None
    messages = [item.message for item in reversed(chain) if item.message is not None]
    return messages


def render_entry_tree(
    roots: Sequence[EntryNode],
    *,
    current_id: str = "",
    limit: int = 40,
) -> List[str]:
    lines: List[str] = []
    counter = 1

    def visit(node: EntryNode, prefix: str, last: bool) -> None:
        nonlocal counter
        if len(lines) >= limit:
            return
        marker = "*" if node.entry_id == current_id else " "
        label = node.preview or node.role or node.entry_id
        if node.kind == "compaction":
            label = (
                f"{node.payload.get('before_tokens', '?')}"
                f"→{node.payload.get('after_tokens', '?')} tokens"
            )
        elif node.kind == "branch_summary":
            label = label[:60]
        kind_label = node.role if node.kind == "message" else node.kind
        lines.append(
            f" [{counter}] {prefix}{'└─ ' if last else '├─ '}{marker} "
            f"{kind_label}: {label[:60]}"
        )
        counter += 1
        child_prefix = prefix + ("   " if last else "│  ")
        for index, child in enumerate(node.children):
            visit(child, child_prefix, index == len(node.children) - 1)

    for index, root in enumerate(roots):
        visit(root, "", index == len(roots) - 1)
    if not lines:
        lines.append("  （没有 entry 记录）")
    return lines


__all__ = [
    "EntryNode",
    "build_entry_tree",
    "entry_history",
    "flatten_entry_tree",
    "load_entry_records",
    "render_entry_tree",
]
