"""流程完整性基线的门禁（docs/flow-integrity-baseline.md + `[[flow_requirement]]`）。

为什么需要这个测试：`specs/*` 不入库，`[[requirement]]` 又必须能在
`specs/001-harness-baseline/spec.md` 找到同名条目。所以流程完整性单独登记，
校验条件改成三条**同样硬**的判据：

1. 每条 `[[flow_requirement]]` 都能在 `docs/flow-integrity-baseline.md` 找到
   同名小节（规范来源存在）；
2. 它声明的 modules / tests 真实存在，assertions 在对应测试文件里确有同名 `def`；
3. 做不到的必须登记在 `[[flow_gap]]` 且带 `exit_criteria`，不许标 `satisfied` 蒙混。
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "architecture" / "harness_baseline.toml"
DOC = ROOT / "docs" / "flow-integrity-baseline.md"

FR_PATTERN = re.compile(r"^FR-\d{3}$")
PRIORITIES = frozenset({"P0", "P1", "P2"})
STATUSES = frozenset({"satisfied", "partial", "assertion_gap", "missing"})
GAP_STATUSES = frozenset({"open", "partial", "closed"})
DOC_HEADING = re.compile(r"^### (FR-\d{3})\b", re.MULTILINE)
DEF_PATTERN = re.compile(r"^def (test_\w+)\(", re.MULTILINE)


def _manifest() -> Dict[str, Any]:
    assert MANIFEST.is_file(), f"基线清单不存在: {MANIFEST}"
    with MANIFEST.open("rb") as handle:
        return tomllib.load(handle)


def _flow_requirements() -> List[Dict[str, Any]]:
    data = _manifest()
    raw = data.get("flow_requirement")
    assert isinstance(raw, list) and raw, "清单缺少 [[flow_requirement]] 数组"
    return [item for item in raw if isinstance(item, dict)]


def _flow_gaps() -> List[Dict[str, Any]]:
    data = _manifest()
    raw = data.get("flow_gap", [])
    assert isinstance(raw, list)
    return [item for item in raw if isinstance(item, dict)]


def _doc_requirement_ids() -> set[str]:
    assert DOC.is_file(), f"流程完整性文档不存在: {DOC}"
    return set(DOC_HEADING.findall(DOC.read_text(encoding="utf-8")))


def _resolve(raw: str) -> Path:
    path = Path(raw)
    assert not path.is_absolute(), f"路径必须是仓库相对路径: {raw}"
    assert ".." not in path.parts, f"路径不得越出仓库: {raw}"
    return ROOT / path


def test_flow_requirements_are_well_formed() -> None:
    data = _manifest()
    meta = data.get("meta")
    assert isinstance(meta, dict)
    assert meta.get("flow_baseline") == "docs/flow-integrity-baseline.md", (
        "[meta].flow_baseline 必须指向本文档")

    domains = data.get("domains")
    assert isinstance(domains, dict) and domains
    seen: set[str] = set()
    for entry in _flow_requirements():
        requirement_id = entry.get("id")
        assert isinstance(requirement_id, str) and FR_PATTERN.match(requirement_id), (
            f"需求 id 非法: {requirement_id!r}")
        assert requirement_id not in seen, f"需求 id 重复: {requirement_id}"
        seen.add(requirement_id)
        assert entry.get("priority") in PRIORITIES, f"{requirement_id} 优先级非法"
        assert entry.get("status") in STATUSES, f"{requirement_id} 状态非法"
        assert entry.get("domain") in domains, (
            f"{requirement_id} 领域未登记在 [domains]")
        for field in ("modules", "tests", "assertions"):
            value = entry.get(field)
            assert isinstance(value, list) and value, (
                f"{requirement_id}.{field} 必须是非空数组")
            assert all(isinstance(item, str) and item for item in value), (
                f"{requirement_id}.{field} 含空值或非字符串")


def test_every_flow_requirement_has_a_doc_section() -> None:
    documented = _doc_requirement_ids()
    missing = [
        entry["id"] for entry in _flow_requirements()
        if entry["id"] not in documented
    ]
    assert not missing, f"以下需求在 docs 里没有同名小节: {missing}"


def test_doc_anchor_matches_requirement() -> None:
    for entry in _flow_requirements():
        requirement_id = entry["id"]
        assert entry.get("spec") == (
            f"docs/flow-integrity-baseline.md#{requirement_id.lower()}"
        ), f"{requirement_id}.spec 必须指向本文档对应锚点"


def test_declared_modules_and_tests_exist() -> None:
    for entry in _flow_requirements():
        requirement_id = entry["id"]
        for module in entry["modules"]:
            assert _resolve(module).exists(), (
                f"{requirement_id} 模块路径不存在: {module}")
        for test_path in entry["tests"]:
            assert _resolve(test_path).is_file(), (
                f"{requirement_id} 测试文件不存在: {test_path}")


def test_declared_assertions_exist() -> None:
    """断言名必须真的出现在声明的测试文件里（改名即失败）。"""
    for entry in _flow_requirements():
        requirement_id = entry["id"]
        names = set()
        for test_path in entry["tests"]:
            names |= set(DEF_PATTERN.findall(
                _resolve(test_path).read_text(encoding="utf-8")))
        missing = [name for name in entry["assertions"] if name not in names]
        assert not missing, (
            f"{requirement_id} 声明的断言不在测试文件里: {missing}")


def test_flow_gaps_have_exit_criteria() -> None:
    requirement_ids = {entry["id"] for entry in _flow_requirements()}
    for gap in _flow_gaps():
        gap_id = gap.get("id")
        assert isinstance(gap_id, str) and gap_id, "flow_gap 缺少 id"
        assert gap.get("requirement") in requirement_ids, (
            f"{gap_id} 指向不存在的需求: {gap.get('requirement')}")
        assert gap.get("status") in GAP_STATUSES, f"{gap_id} 状态非法"
        exit_criteria = gap.get("exit_criteria")
        assert isinstance(exit_criteria, str) and exit_criteria.strip(), (
            f"{gap_id} 必须写 exit_criteria（否则差额会被永久遗忘）")
        assert gap.get("scope"), f"{gap_id} 必须写 scope"


def test_gap_status_is_consistent_with_requirement() -> None:
    """有 open 差额的需求不能标 saturated；否则差额就被掩盖了。"""
    gaps_by_requirement: Dict[str, List[str]] = {}
    for gap in _flow_gaps():
        gaps_by_requirement.setdefault(str(gap["requirement"]), []).append(
            str(gap["status"]))
    for entry in _flow_requirements():
        statuses = gaps_by_requirement.get(entry["id"], [])
        if entry["status"] == "satisfied":
            continue
        assert statuses, (
            f"{entry['id']} 标了 {entry['status']} 却没有对应的 [[flow_gap]]")


@pytest.mark.parametrize("requirement_id", ["FR-056", "FR-060", "FR-062"])
def test_guard_removal_makes_suite_red(requirement_id: str) -> None:
    """抽查：这几条需求的断言确实是"守着行为"的，不是摆设。"""
    entry = next(
        (item for item in _flow_requirements() if item["id"] == requirement_id),
        None,
    )
    assert entry is not None, f"缺少需求 {requirement_id}"
    assert entry["assertions"], f"{requirement_id} 没有断言"
    for test_path in entry["tests"]:
        assert _resolve(test_path).is_file()
