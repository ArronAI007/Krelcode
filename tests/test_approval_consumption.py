"""单次授权的不可重放（US3，见 contracts/approval-consumption 与 AGENTS §2.7）。

守护的是"长会话里授权不会因为容量回收而复活"：终态记录永不淘汰，
退不回容量时 fail-closed 报错，而不是静默放行。
"""

from __future__ import annotations

import time

import pytest

from krelcode.contracts.approval_consumption import (
    ApprovalConsumptionConflict,
    ApprovalConsumptionStoreError,
    ApprovalGrantConsumptionStatus,
)
from krelcode.agent.turn.tool.approval_runtime import (
    InMemoryApprovalGrantConsumptionStore,
)


def _reserve(store: InMemoryApprovalGrantConsumptionStore, grant: str) -> None:
    store.reserve(
        grant_id=grant,
        case_id=f"case-{grant}",
        action_id=f"action-{grant}",
        idempotency_key=f"idem-{grant}",
    )


def test_second_reserve_of_recorded_grant_is_rejected() -> None:
    store = InMemoryApprovalGrantConsumptionStore()
    _reserve(store, "g1")
    store.settle(
        "g1", status=ApprovalGrantConsumptionStatus.CONSUMED)
    with pytest.raises(ApprovalConsumptionConflict):
        store.reserve(
            grant_id="g1",
            case_id="case-g1",
            action_id="other-action",
            idempotency_key="other-idem",
        )


def test_terminal_records_survive_capacity_pressure() -> None:
    store = InMemoryApprovalGrantConsumptionStore(
        max_records=2, stale_reservation_seconds=0.0)
    _reserve(store, "g1")
    store.settle("g1", status=ApprovalGrantConsumptionStatus.CONSUMED)
    _reserve(store, "g2")
    store.settle("g2", status=ApprovalGrantConsumptionStatus.CONSUMED)

    # 终态占满容量 → 新预留必须被拒绝（fail-closed），且旧记录仍在。
    with pytest.raises(ApprovalConsumptionStoreError, match="fail-closed"):
        _reserve(store, "g3")

    assert store.capacity_failures == 1
    assert store.get("g1") is not None
    assert store.get("g2") is not None
    assert store.get("g3") is None
    with pytest.raises(ApprovalConsumptionConflict):
        store.reserve(
            grant_id="g1",
            case_id="case-g1",
            action_id="replay",
            idempotency_key="replay",
        )


def test_stale_reservation_can_be_reclaimed() -> None:
    store = InMemoryApprovalGrantConsumptionStore(
        max_records=1, stale_reservation_seconds=0.0)
    _reserve(store, "stale")
    # 超龄未结算的预留可以回收（它不是"已用掉"的证据）。
    _reserve(store, "fresh")

    assert store.evicted_reservations == 1
    assert store.get("stale") is None
    assert store.get("fresh") is not None


def test_fresh_reservation_is_not_reclaimed() -> None:
    store = InMemoryApprovalGrantConsumptionStore(
        max_records=1, stale_reservation_seconds=3_600.0)
    _reserve(store, "inflight")
    with pytest.raises(ApprovalConsumptionStoreError):
        _reserve(store, "second")
    assert store.get("inflight") is not None, "在飞预留不能被抢走"


def test_unknown_hold_is_terminal_and_kept() -> None:
    store = InMemoryApprovalGrantConsumptionStore(
        max_records=1, stale_reservation_seconds=0.0)
    _reserve(store, "g1")
    store.settle("g1", status=ApprovalGrantConsumptionStatus.UNKNOWN_HOLD)
    with pytest.raises(ApprovalConsumptionStoreError):
        _reserve(store, "g2")
    record = store.get("g1")
    assert record is not None
    assert ApprovalGrantConsumptionStatus(record.status) is (
        ApprovalGrantConsumptionStatus.UNKNOWN_HOLD)


def test_records_age_uses_reserved_at() -> None:
    now = time.time()
    store = InMemoryApprovalGrantConsumptionStore(
        max_records=1, stale_reservation_seconds=60.0)
    _reserve(store, "old")
    record = store.get("old")
    assert record is not None
    assert now - record.reserved_at < 5, "reserved_at 必须是注入的墙钟时间"


def test_consumption_store_stats_and_durability_flags(tmp_path) -> None:
    from krelcode.storage.approval_consumptions import (
        LocalApprovalGrantConsumptionStore,
    )

    memory = InMemoryApprovalGrantConsumptionStore()
    assert memory.durable is False
    _reserve(memory, "g1")
    memory.settle("g1", status=ApprovalGrantConsumptionStatus.CONSUMED)
    _reserve(memory, "g2")
    stats = memory.stats()
    assert stats["durable"] is False
    assert stats["records"] == 2
    assert stats["consumed"] == 1
    assert stats["reserved"] == 1

    local = LocalApprovalGrantConsumptionStore(tmp_path / "consumptions.json")
    assert local.durable is True
    local.reserve(
        grant_id="g3",
        case_id="case-g3",
        action_id="action-g3",
        idempotency_key="idem-g3",
    )
    local_stats = local.stats()
    assert local_stats["durable"] is True
    assert local_stats["records"] == 1
    assert local_stats["reserved"] == 1
