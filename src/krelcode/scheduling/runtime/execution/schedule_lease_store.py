"""Durable lease records for schedule occurrences."""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Mapping
from uuid import uuid4
from krelcode.contracts.scheduling import ScheduleFenceConflict, ScheduleLease, ScheduleLeaseConflict

from .schedule_store import (
    ScheduleStoreCorrupt,
)


class LocalScheduleLeaseStore:
    """Host-local scheduler lease with monotonic epochs and fence tokens.

    This coordinates processes that share this file on one host. It is not a
    distributed scheduler lock; multi-host deployments must implement the
    same ``ScheduleLeasePort`` with a database CAS or shared lease service.
    """

    VERSION = 1

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._leases: dict[str, ScheduleLease] = {}
        self._epochs: dict[str, int] = {}
        self._load()

    def acquire_lease(
        self,
        *,
        scope_id: str,
        owner_id: str,
        lease_id: str,
        ttl_seconds: float,
        expected_execution_epoch: int = 0,
        now: float | None = None,
    ) -> ScheduleLease:
        with self._serialized():
            scope_id = str(scope_id or "").strip()
            owner_id = str(owner_id or "").strip()
            lease_id = str(lease_id or "").strip()
            if not scope_id or not owner_id or not lease_id:
                raise ValueError(
                    "Schedule lease 需要 scope/owner/lease ID")
            ttl = float(ttl_seconds)
            if ttl <= 0:
                raise ValueError("Schedule lease ttl_seconds 必须大于 0")
            current_time = time.time() if now is None else float(now)
            existing = self._leases.get(scope_id)
            if (
                expected_execution_epoch > 0
                and (
                    existing is None
                    or existing.execution_epoch
                    != expected_execution_epoch
                )
            ):
                raise ScheduleLeaseConflict(
                    "schedule lease epoch 与 expected_execution_epoch 不一致")
            if (
                existing is not None
                and existing.expires_at > current_time
            ):
                if (
                    existing.owner_id == owner_id
                    and existing.lease_id == lease_id
                ):
                    return existing
                raise ScheduleLeaseConflict(
                    f"schedule scope {scope_id} 仍由 "
                    f"{existing.owner_id} 持有")
            epoch = max(
                self._epochs.get(scope_id, 0),
                existing.execution_epoch if existing is not None else 0,
            ) + 1
            lease = ScheduleLease(
                scope_id=scope_id,
                lease_id=lease_id,
                owner_id=owner_id,
                execution_epoch=epoch,
                fence_token=f"schedule-fence-{uuid4().hex}",
                acquired_at=current_time,
                heartbeat_at=current_time,
                expires_at=current_time + ttl,
            )
            self._leases[scope_id] = lease
            self._epochs[scope_id] = epoch
            self._save()
            return lease

    def heartbeat_lease(
        self,
        *,
        scope_id: str,
        fence_token: str,
        ttl_seconds: float,
        now: float | None = None,
    ) -> ScheduleLease:
        with self._serialized():
            current_time = time.time() if now is None else float(now)
            ttl = float(ttl_seconds)
            if ttl <= 0:
                raise ValueError("Schedule lease ttl_seconds 必须大于 0")
            current = self._leases.get(str(scope_id or "").strip())
            if current is None:
                raise ScheduleLeaseConflict("schedule lease 不存在")
            if current.fence_token != str(fence_token or "").strip():
                raise ScheduleFenceConflict(
                    "schedule lease fence_token 不匹配")
            if current.expires_at <= current_time:
                raise ScheduleLeaseConflict(
                    "schedule lease 已过期，需重新获取 epoch")
            renewed = ScheduleLease(
                scope_id=current.scope_id,
                lease_id=current.lease_id,
                owner_id=current.owner_id,
                execution_epoch=current.execution_epoch,
                fence_token=current.fence_token,
                acquired_at=current.acquired_at,
                heartbeat_at=current_time,
                expires_at=current_time + ttl,
            )
            self._leases[renewed.scope_id] = renewed
            self._save()
            return renewed

    def release_lease(
        self,
        *,
        scope_id: str,
        fence_token: str,
        now: float | None = None,
    ) -> bool:
        del now
        with self._serialized():
            normalized_scope = str(scope_id or "").strip()
            current = self._leases.get(normalized_scope)
            if current is None:
                return False
            if current.fence_token != str(fence_token or "").strip():
                raise ScheduleFenceConflict(
                    "不能用过期 fence 释放 schedule lease")
            self._epochs[normalized_scope] = current.execution_epoch
            del self._leases[normalized_scope]
            self._save()
            return True

    def get_lease(self, scope_id: str) -> ScheduleLease | None:
        with self._serialized():
            return self._leases.get(str(scope_id or "").strip())

    @contextmanager
    def _serialized(self) -> Iterator[None]:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self.path.with_suffix(self.path.suffix + ".lock")
            descriptor = os.open(
                lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                try:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_EX)
                except (ImportError, OSError):
                    pass
                self._load()
                yield
            finally:
                try:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                except (ImportError, OSError):
                    pass
                os.close(descriptor)

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self._leases = {}
            self._epochs = {}
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise ScheduleStoreCorrupt(
                f"读取 Schedule Lease Store 失败: {exc}") from exc
        if not isinstance(raw, Mapping) or raw.get("version") != self.VERSION:
            raise ScheduleStoreCorrupt("Schedule Lease Store 版本不兼容")
        leases = raw.get("leases")
        epochs = raw.get("epochs")
        self._leases = {}
        if isinstance(leases, list):
            for item in leases:
                if not isinstance(item, Mapping):
                    continue
                lease = ScheduleLease.from_mapping(item)
                self._leases[lease.scope_id] = lease
        self._epochs = {
            str(key): max(0, int(str(value)))
            for key, value in (
                epochs.items() if isinstance(epochs, Mapping) else ()
            )
        }
        self._epochs.update({
            scope_id: max(lease.execution_epoch, self._epochs.get(scope_id, 0))
            for scope_id, lease in self._leases.items()
        })

    def _save(self) -> None:
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "version": self.VERSION,
                    "leases": [
                        lease.to_dict()
                        for lease in sorted(
                            self._leases.values(),
                            key=lambda item: item.scope_id,
                        )
                    ],
                    "epochs": dict(sorted(self._epochs.items())),
                    "updated_at": time.time(),
                },
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ) + "\n",
            encoding="utf-8",
        )
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, self.path)
