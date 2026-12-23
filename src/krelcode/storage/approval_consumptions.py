"""Atomic durable consumption of single-use approval grants."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Iterator, Mapping

from ..contracts.approval_consumption import (
    ApprovalConsumptionConflict,
    ApprovalConsumptionStoreError,
    ApprovalGrantConsumption,
    ApprovalGrantConsumptionStatus,
)


class LocalApprovalGrantConsumptionStore:
    durable = True

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._records: dict[str, ApprovalGrantConsumption] = {}
        self._load()

    def reserve(
        self,
        *,
        grant_id: str,
        case_id: str,
        action_id: str,
        idempotency_key: str,
        metadata: Mapping[str, object] | None = None,
    ) -> ApprovalGrantConsumption:
        with self._serialized():
            existing = self._records.get(str(grant_id or ""))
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
                        self._records[existing.grant_id] = rebound
                        self._save()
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
            consumption_id = "approval-consumption-" + hashlib.sha256(
                f"{grant_id}:{action_id}:{idempotency_key}".encode("utf-8")
            ).hexdigest()[:16]
            record = ApprovalGrantConsumption(
                consumption_id=consumption_id,
                grant_id=grant_id,
                case_id=case_id,
                action_id=action_id,
                idempotency_key=idempotency_key,
                metadata=metadata or {},
            )
            self._records[grant_id] = record
            self._save()
            return record

    def settle(
        self,
        grant_id: str,
        *,
        status: ApprovalGrantConsumptionStatus | str,
        result_digest: str = "",
        side_effect_status: str = "",
    ) -> ApprovalGrantConsumption:
        with self._serialized():
            current = self._records.get(str(grant_id or ""))
            if current is None:
                raise KeyError(f"未知 approval consumption: {grant_id}")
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
            self._records[current.grant_id] = updated
            self._save()
            return updated

    def get(self, grant_id: str) -> ApprovalGrantConsumption | None:
        with self._serialized():
            return self._records.get(str(grant_id or ""))

    def for_action(self, action_id: str) -> ApprovalGrantConsumption | None:
        with self._serialized():
            return next((
                record for record in self._records.values()
                if record.action_id == action_id
            ), None)

    def stats(self) -> Mapping[str, object]:
        """只读指标：状态分布（读取前刷新磁盘权威视图）。"""
        with self._serialized():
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
            }

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise ApprovalConsumptionStoreError(
                f"读取 approval consumptions 失败: {exc}") from exc
        if not isinstance(raw, Mapping):
            raise ApprovalConsumptionStoreError(
                "approval consumptions 根对象无效")
        records = raw.get("consumptions")
        if not isinstance(records, list):
            raise ApprovalConsumptionStoreError(
                "approval consumptions 缺少有效记录列表")
        for item in records if isinstance(records, list) else ():
            if not isinstance(item, Mapping):
                raise ApprovalConsumptionStoreError(
                    "approval consumption 记录无效")
            try:
                record = ApprovalGrantConsumption.from_mapping(item)
            except (TypeError, ValueError) as exc:
                raise ApprovalConsumptionStoreError(
                    f"approval consumption 记录损坏: {exc}") from exc
            self._records[record.grant_id] = record

    @contextmanager
    def _serialized(self) -> Iterator[None]:
        with self._lock:
            lock_path = self.path.with_suffix(self.path.suffix + ".lock")
            lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor = os.open(
                lock_path,
                os.O_RDWR | os.O_CREAT,
                0o600,
            )
            try:
                try:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_EX)
                except (ImportError, OSError):
                    pass
                self._records = {}
                self._load()
                yield
            finally:
                try:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                except (ImportError, OSError):
                    pass
                os.close(descriptor)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "version": 1,
                "consumptions": [
                    item.to_dict()
                    for item in sorted(
                        self._records.values(),
                        key=lambda value: value.reserved_at,
                    )
                ],
            }, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, self.path)


__all__ = ["LocalApprovalGrantConsumptionStore"]
