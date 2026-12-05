"""Session fork lineage rendered as a navigable tree."""

from __future__ import annotations

from pathlib import Path

from krelcode.session.manager import SessionInfo
from krelcode.session.session_tree import (
    build_session_tree,
    flatten_tree,
    render_tree,
)


def _info(
    name: str,
    *,
    parent: str = "",
    mtime: float,
    title: str = "",
) -> SessionInfo:
    return SessionInfo(
        path=Path(f"/tmp/{name}.jsonl"),
        mtime=mtime,
        num_messages=2,
        num_runs=1,
        preview=title or name,
        session_id=name,
        title=title,
        parent_id=parent,
    )


def test_tree_builds_parent_child_and_renders_current_marker() -> None:
    infos = [
        _info("root", mtime=1.0, title="main"),
        _info("child", parent="root", mtime=2.0, title="experiment"),
        _info("sibling", parent="root", mtime=3.0, title="hotfix"),
    ]

    roots = build_session_tree(infos)
    flat = flatten_tree(roots)
    lines = render_tree(roots, current_id="child")

    assert [item.session_id for item in flat] == ["root", "child", "sibling"]
    text = "\n".join(lines)
    assert "[1]" in text and "main" in text
    assert "[2]" in text and "* experiment" in text
    assert "[3]" in text and "hotfix" in text


def test_tree_without_parent_ids_is_a_flat_forest() -> None:
    roots = build_session_tree([
        _info("a", mtime=1.0),
        _info("b", mtime=2.0),
    ])

    assert len(roots) == 2
    assert len(flatten_tree(roots)) == 2
