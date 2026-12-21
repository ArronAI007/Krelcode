"""文档入口契约：docs/*.md 必须能从 README 到达，且 Markdown 相对链接不悬空。"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).parent.parent
README = ROOT / "README.md"

_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_EXTERNAL_PREFIXES = ("http://", "https://", "mailto:", "#")


def _relative_links(text: str) -> set[str]:
    targets: set[str] = set()
    for raw in _LINK_RE.findall(text):
        if raw.startswith(_EXTERNAL_PREFIXES):
            continue
        target = raw.split("#", 1)[0]
        if target:
            targets.add(target)
    return targets


def test_every_docs_page_is_linked_from_readme() -> None:
    readme = README.read_text(encoding="utf-8")
    linked = _relative_links(readme)
    missing = [
        path.name for path in sorted((ROOT / "docs").glob("*.md"))
        if f"docs/{path.name}" not in linked
    ]
    assert not missing, (
        f"以下 docs/*.md 未从 README.md 链接（新增文档必须登记到 README 文档列表）: {missing}")


def test_readme_relative_links_resolve() -> None:
    dead = [
        target for target in sorted(_relative_links(README.read_text(encoding="utf-8")))
        if not (ROOT / target).exists()
    ]
    assert not dead, f"README.md 存在悬空相对链接: {dead}"


def test_docs_relative_links_resolve() -> None:
    dead: list[str] = []
    for document in sorted((ROOT / "docs").glob("*.md")):
        for target in sorted(_relative_links(document.read_text(encoding="utf-8"))):
            if not (document.parent / target).exists():
                dead.append(f"{document.name} -> {target}")
    assert not dead, f"docs/ 下存在悬空相对链接: {dead}"
