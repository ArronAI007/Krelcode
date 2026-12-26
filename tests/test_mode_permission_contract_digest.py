"""`ModePermissionContract` 摘要覆盖度守护。

`contract_hash` 被写进 Prompt 溯源、诊断与回放记录；`_digest()` 却是手工列举字段的。
手工列举的失败方式是静默的：给契约加一个字段、忘了加进 `_digest()`，哈希不变，语义却
变了——所有下游都会认定"契约没变"。

因此本测试不检查"某几个字段有没有进摘要"，而是机械地要求：**契约（含嵌套快照）的每个
dataclass 字段，被单独扰动后都必须改变 `contract_hash`**。新增字段忘了登记会直接失败。
"""

from __future__ import annotations

import dataclasses
from enum import Enum
from types import SimpleNamespace
from typing import Any, Iterator, Mapping

from krelcode.contracts.runtime_task import PermissionMode, RunMode
from krelcode.contracts.tool import RuntimeSnapshot
from krelcode.contracts.safety import (
    ModePermissionContract,
    ToolExposureSnapshot,
    build_mode_permission_contract,
)

#: 由 `__post_init__` 自算，不参与"字段扰动"检查（另有专门断言）。
DERIVED_FIELDS = frozenset({"contract_hash"})


def _perturb_scalar(value: Any) -> Any:
    # 枚举要先于 str/bool 判断：RunMode/PermissionMode 都是 str 枚举。
    if isinstance(value, Enum):
        candidates = [item for item in type(value) if item is not value]
        assert candidates, f"枚举 {type(value).__name__} 只有一个取值，无法扰动"
        return candidates[0]
    if isinstance(value, bool):
        return not value
    if isinstance(value, int):
        return value + 1
    if isinstance(value, str):
        return value + "-perturbed"
    if isinstance(value, tuple):
        return tuple(value) + ("perturbed",)
    if isinstance(value, Mapping):
        return {**dict(value), "perturbed": ("perturbed",)}
    raise AssertionError(f"无法扰动类型 {type(value)!r}；请在此处补充扰动规则")


def _single_field_variants(value: Any) -> Iterator[tuple[str, Any]]:
    """产出 (字段路径, 变体)：每个变体只与 `value` 相差一个叶子字段。

    嵌套快照递归展开，但变体始终是"外层对象 + 内层被改一个字段"的完整副本，
    这样断言的永远是契约本身的 `contract_hash`。
    """
    for item in dataclasses.fields(value):
        if item.name in DERIVED_FIELDS:
            continue
        current = getattr(value, item.name)
        if dataclasses.is_dataclass(current) and not isinstance(current, type):
            for path, inner_variant in _single_field_variants(current):
                yield f"{item.name}.{path}", dataclasses.replace(
                    value, **{item.name: inner_variant})
            continue
        yield item.name, dataclasses.replace(
            value, **{item.name: _perturb_scalar(current)})


def _rich_contract() -> ModePermissionContract:
    """所有分支都取"非默认"的一份契约，避免字段被归一化后无法观测。"""
    tools = ToolExposureSnapshot(
        total_count=3,
        eligible_names=("read_file",),
        excluded_names=("write_file",),
        excluded_by_category={"permission": ("write_file",)},
        read_only_names=("read_file",),
        mutating_names=("write_file",),
        local_read_only_names=("read_file",),
        loaded_names=("read_file",),
        advertised_names=("read_file",),
        allowlist_active=True,
        mcp_allowlist_active=True,
    )
    return build_mode_permission_contract(
        _snapshot(
            permission_mode=PermissionMode.PLAN,
            run_mode=RunMode.SUBAGENT,
            mcp_allowlist=("docs",),
        ),
        tools,
        sandbox=SimpleNamespace(backend="seatbelt", network=False),
        policy=None,
        subagent_definition="reviewer",
    )


def _snapshot(**overrides: Any) -> RuntimeSnapshot:
    return RuntimeSnapshot(**overrides)


def test_contract_hash_is_the_digest():
    value = _rich_contract()
    assert value.contract_hash
    assert value.contract_hash == value._digest()


def test_every_contract_field_changes_the_hash():
    base = _rich_contract()
    uncovered: list[str] = []
    for path, variant in _single_field_variants(base):
        assert isinstance(variant, ModePermissionContract)
        # 变体继承了原哈希；清空以强制 `__post_init__` 重算摘要。
        candidate = dataclasses.replace(variant, contract_hash="")
        if candidate.contract_hash == base.contract_hash:
            uncovered.append(path)
    assert not uncovered, (
        "这些契约字段没有进入 _digest()，改它们不会改变 contract_hash："
        f"{sorted(uncovered)}。请把它们补进 ModePermissionContract._digest()"
    )


def test_subagent_and_mcp_scope_are_hash_visible():
    base = _rich_contract()
    assert base.subagent is True
    assert base.mcp_scope_restricted is True
    plain = build_mode_permission_contract(
        _snapshot(run_mode=RunMode.REPL), ToolExposureSnapshot())
    assert plain.mcp_scope_restricted is False
    assert plain.subagent is False
    assert base.contract_hash != plain.contract_hash
