"""审批链路文档与实现对齐。

审批链横跨 6 个包，正确性靠"顺着链路读"来维护，所以 `docs/approval-chain.md`
是唯一导航。本测试把它钉在代码上：

* 表格里列的每个模块路径必须存在；
* 每个模块列出的关键入口必须真的定义在该模块里（不是从别处转发来的错觉）；
* 链路顺序表提到的模块也必须被模块表覆盖，避免"文档里两处说法不一"。
"""

from __future__ import annotations

import ast
import pathlib
import re

PROJECT_ROOT = pathlib.Path(__file__).parent.parent
DOC = PROJECT_ROOT / "docs" / "approval-chain.md"

_ROW = re.compile(r"^\|\s*(src/krelcode/[^|\s]+)\s*\|([^|]*)\|([^|]*)\|", re.M)
_SYMBOL = re.compile(r"`([A-Za-z_][A-Za-z0-9_.]*)`")


def _rows() -> list[tuple[str, str, str]]:
    text = DOC.read_text(encoding="utf-8")
    return [(path, duty.strip(), entries.strip()) for path, duty, entries in _ROW.findall(text)]


def _defined_names(path: pathlib.Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(node.name)
            if isinstance(node, ast.ClassDef):
                names.update(
                    f"{node.name}.{child.name}"
                    for child in node.body
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                )
    return names


def test_documented_modules_exist() -> None:
    missing = [row[0] for row in _rows() if not (PROJECT_ROOT / row[0]).is_file()]
    assert not missing, f"approval-chain.md 指向了不存在的模块: {missing}"


def test_every_module_has_a_documented_duty() -> None:
    vague = [path for path, duty, _ in _rows() if len(duty) < 8]
    assert not vague, f"这些模块缺少职责说明: {vague}"


def test_documented_entry_points_are_defined_there() -> None:
    problems: list[str] = []
    for path, _, entries in _rows():
        defined = _defined_names(PROJECT_ROOT / path)
        for symbol in _SYMBOL.findall(entries):
            if symbol not in defined:
                problems.append(f"{path}: {symbol}")
    assert not problems, "文档列出的入口不在该模块里定义: " + ", ".join(problems)


def test_overview_steps_are_ordered() -> None:
    overview = DOC.read_text(encoding="utf-8").split("## 2 模块表")[0]
    steps = [int(n) for n in re.findall(r"[├└]─(\d+)\s", overview)]
    assert steps == list(range(1, len(steps) + 1)), f"链路顺序不连续: {steps}"
    assert len(steps) >= 7, f"链路步骤过少: {steps}"


def test_module_table_covers_every_package_in_the_chain() -> None:
    packages = {path.split("/")[2] for path, _, _ in _rows()}
    expected = {"governance", "safety", "contracts", "storage", "agent", "ui"}
    assert expected <= packages, f"链路缺少包的落点: {sorted(expected - packages)}"


def test_invariants_section_is_present() -> None:
    text = DOC.read_text(encoding="utf-8")
    for invariant in ("fail-closed", "授权绑定", "单次消费"):
        assert invariant in text, f"缺少不变量说明: {invariant}"
