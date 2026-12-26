"""Session branch tree: fork lineage as an ASCII forest."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Sequence

from .manager import SessionInfo


@dataclass
class SessionNode:
    info: SessionInfo
    children: List["SessionNode"] = field(default_factory=list)

    @property
    def session_id(self) -> str:
        return self.info.session_id or self.info.path.stem


def build_session_tree(infos: Iterable[SessionInfo]) -> List[SessionNode]:
    ordered = sorted(infos, key=lambda info: info.mtime)
    nodes = {info.session_id or info.path.stem: SessionNode(info) for info in ordered}
    roots: List[SessionNode] = []
    for info in ordered:
        node = nodes[info.session_id or info.path.stem]
        parent = nodes.get(info.parent_id)
        if parent is not None and parent is not node:
            parent.children.append(node)
        else:
            roots.append(node)
    return roots


def flatten_tree(roots: Sequence[SessionNode]) -> List[SessionInfo]:
    flat: List[SessionInfo] = []

    def visit(node: SessionNode) -> None:
        flat.append(node.info)
        for child in node.children:
            visit(child)

    for root in roots:
        visit(root)
    return flat


def render_tree(
    roots: Sequence[SessionNode],
    *,
    current_id: str = "",
    limit: int = 40,
) -> List[str]:
    lines: List[str] = []
    counter = 1

    def visit(node: SessionNode, prefix: str, last: bool, depth: int) -> None:
        nonlocal counter
        if len(lines) >= limit:
            return
        connector = "└─ " if last else "├─ "
        current = node.session_id == current_id
        marker = "*" if current else " "
        title = node.info.title or node.info.preview or "(未命名)"
        lines.append(
            f" [{counter}] {prefix}{connector}{marker} {title[:60]}"
            f"  ({node.session_id[:12]}, {node.info.num_messages} msgs)"
        )
        counter += 1
        child_prefix = prefix + ("   " if last else "│  ")
        for index, child in enumerate(node.children):
            visit(child, child_prefix, index == len(node.children) - 1, depth + 1)

    for index, root in enumerate(roots):
        visit(root, "", index == len(roots) - 1, 0)
    if len(lines) >= limit:
        lines.append(f" …（仅显示前 {limit} 个节点）")
    if not lines:
        lines.append("  （没有会话）")
    return lines


__all__ = ["SessionNode", "build_session_tree", "flatten_tree", "render_tree"]
