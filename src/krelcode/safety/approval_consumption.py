"""In-process single-use approval grant consumption.

A durable :class:`ApprovalGrantConsumptionStorePort` protects single-use grants
across processes and restarts. A host that has no durable store — a library
embedding, a test fixture, an SDK caller that constructs ``AgentLoop`` directly
— still has to enforce *single use*: the grant must not be replayed inside the
process even when persistence is unavailable.

This store provides exactly that guarantee, and nothing more:

* ``reserve`` binds one grant to one action/idempotency pair; a second, different
  reservation of the same grant raises ``ApprovalConsumptionConflict``;
* ``settle`` moves the record to a terminal status and terminal states are
  irreversible;
* ``get`` / ``for_action`` are read-only projections;
* **终态记录永不淘汰**：容量只回收"长期未结算"的预留，回收不了就 fail-closed
  报错（``ApprovalConsumptionStoreError``），绝不把已消费的授权还原成可重放。

Durability, auditability and restart recovery stay the durable store's job, so
composition must inject the durable implementation whenever one exists.
"""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import replace
from typing import Mapping, Optional

from ..contracts.approval_consumption import (
    ApprovalConsumptionConflict,
    ApprovalConsumptionStoreError,
    ApprovalGrantConsumption,
    ApprovalGrantConsumptionStatus,
)

__all__ = ["InMemoryApprovalGrantConsumptionStore"]


class InMemoryApprovalGrantConsumptionStore:
    """Bounded, thread-safe, non-durable consumption registry."""

    durable = False

    def __init__(
        self,
        *,
        max_records: int = 4_096,
        stale_reservation_seconds: float = 3_600.0,
    ) -> None:
        self.max_records = max(1, int(max_records))
        self.stale_reservation_seconds = max(0.0, stale_reservation_seconds)
        self._lock = threading.RLock()
        self._records: dict[str, ApprovalGrantConsumption] = {}
        self._order: list[str] = []
        self.capacity_failures = 0
        self.evicted_reservations = 0

    # -- port --------------------------------------------------------------
    def reserve(
        self,
        *,
        grant_id: str,
        case_id: str,
        action_id: str,
        idempotency_key: str,
        metadata: Optional[Mapping[str, object]] = None,
    ) -> ApprovalGrantConsumption:
        key = str(grant_id or "")
        with self._lock:
            existing = self._records.get(key)
            if existing is not None:
                if (
                    existing.action_id == action_id
                    and existing.idempotency_key == idempotency_key
                ):
                    status = ApprovalGrantConsumptionStatus(existing.status)
                    if status is ApprovalGrantConsumptionStatus.RELEASED:
                        rebound = replace(
                            existing,
                            status=ApprovalGrantConsumptionStatus.RESERVED,
                            settled_at=None,
                            result_digest="",
                            side_effect_status="",
                        )
                        self._records[key] = rebound
                        return rebound
                    if status is ApprovalGrantConsumptionStatus.RESERVED:
                        raise ApprovalConsumptionConflict(
                            "approval grant 已被另一个执行占用")
                    if status in {
                        ApprovalGrantConsumptionStatus.CONSUMED,
                        ApprovalGrantConsumptionStatus.UNKNOWN_HOLD,
                    }:
                        raise ApprovalConsumptionConflict(
                            "approval grant 已完成或处于 unknown_hold")
                    return existing
                raise ApprovalConsumptionConflict(
                    "approval grant 已绑定其他 action/idempotency")
            record = ApprovalGrantConsumption(
                consumption_id="approval-consumption-" + hashlib.sha256(
                    f"{key}:{action_id}:{idempotency_key}".encode("utf-8")
                ).hexdigest()[:16],
                grant_id=key,
                case_id=case_id,
                action_id=action_id,
                idempotency_key=idempotency_key,
                metadata=dict(metadata or {}),
            )
            self._store(key, record)
            return record

    def settle(
        self,
        grant_id: str,
        *,
        status: ApprovalGrantConsumptionStatus | str,
        result_digest: str = "",
        side_effect_status: str = "",
    ) -> ApprovalGrantConsumption:
        key = str(grant_id or "")
        with self._lock:
            current = self._records.get(key)
            if current is None:
                raise KeyError(f"未知 approval consumption: {key}")
            selected = ApprovalGrantConsumptionStatus(status)
            if selected is ApprovalGrantConsumptionStatus.RESERVED:
                raise ApprovalConsumptionConflict(
                    "settle 不能把 approval consumption 重置为 reserved")
            current_status = ApprovalGrantConsumptionStatus(current.status)
            if current_status is not ApprovalGrantConsumptionStatus.RESERVED:
                if selected is current_status:
                    return current
                raise ApprovalConsumptionConflict(
                    "approval consumption 终态不可逆: "
                    f"{current_status.value} -> {selected.value}")
            updated = replace(
                current,
                status=selected,
                settled_at=time.time(),
                result_digest=result_digest or current.result_digest,
                side_effect_status=(
                    side_effect_status or current.side_effect_status),
            )
            self._records[key] = updated
            return updated

    def get(self, grant_id: str) -> ApprovalGrantConsumption | None:
        with self._lock:
            return self._records.get(str(grant_id or ""))

    def for_action(self, action_id: str) -> ApprovalGrantConsumption | None:
        target = str(action_id or "")
        if not target:
            return None
        with self._lock:
            for record in self._records.values():
                if record.action_id == target:
                    return record
        return None

    def stats(self) -> Mapping[str, object]:
        """只读指标：状态分布与容量压力（供 `/permissions` 等观测面使用）。"""
        with self._lock:
            counts: dict[str, int] = {}
            for record in self._records.values():
                key = ApprovalGrantConsumptionStatus(record.status).value
                counts[key] = counts.get(key, 0) + 1
            return {
                "durable": self.durable,
                "records": len(self._records),
                "reserved": counts.get("reserved", 0),
                "consumed": counts.get("consumed", 0),
                "released": counts.get("released", 0),
                "unknown_hold": counts.get("unknown_hold", 0),
                "capacity_failures": self.capacity_failures,
                "evicted_reservations": self.evicted_reservations,
            }

    # -- internals ---------------------------------------------------------
    def _store(self, key: str, record: ApprovalGrantConsumption) -> None:
        self._records[key] = record
        self._order.append(key)
        while len(self._records) > self.max_records:
            if not self._evict_one(protected=key):
                self.capacity_failures += 1
                # 退不回容量就只能拒绝新预留：静默放行等于把"只批准一次"
                # 变成"批准无数次"（AGENTS §2.7）。
                del self._records[key]
                self._order.remove(key)
                raise ApprovalConsumptionStoreError(
                    "approval consumption registry 已满且没有可回收的预留；"
                    f"max_records={self.max_records}，"
                    "已拒绝新的授权消费（fail-closed）")

    def _evict_one(self, *, protected: str = "") -> bool:
        """淘汰一条**可安全淘汰**的记录：只有超龄且未结算的预留。

        终态（CONSUMED / RELEASED / UNKNOWN_HOLD）是"这张授权已经被用掉"的
        证据，淘汰它会让同一张授权可以被再次消费。正在写入的这条记录
        （``protected``）永远不参与淘汰——否则刚预留就被自己回收了。
        """
        now = time.time()
        for index, candidate in enumerate(self._order):
            if candidate == protected:
                continue
            record = self._records.get(candidate)
            if record is None:
                continue
            status = ApprovalGrantConsumptionStatus(record.status)
            if status is not ApprovalGrantConsumptionStatus.RESERVED:
                continue
            age = now - float(record.reserved_at or 0.0)
            if age < self.stale_reservation_seconds:
                continue
            del self._order[index]
            self._records.pop(candidate, None)
            self.evicted_reservations += 1
            return True
        return False
