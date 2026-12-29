"""Immutable task recovery bundles attached to checkpoints."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Mapping

from krelcode.contracts.checkpoint import CheckpointPruneResult, CheckpointRetentionPolicy
from krelcode.contracts.runtime_state import TaskRecoveryBundle
from krelcode.contracts.task_lifecycle import TaskContinuation, TaskEventCursor
from krelcode.contracts.side_effects import SideEffectStatus
from krelcode.contracts.recovery import (
    SagaInstance,
    SagaStatus,
)
from krelcode.core.durable_files import atomic_write_text


class RecoveryBundleStoreError(RuntimeError):
    pass


class LocalTaskRecoveryBundleStore:
    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self._lock = threading.RLock()

    def record(self, bundle: TaskRecoveryBundle) -> TaskRecoveryBundle:
        with self._lock:
            safe = _safe_id(bundle.bundle_id)
            if not safe:
                raise RecoveryBundleStoreError("bundle_id 非法")
            path = self.directory / f"{safe}.json"
            if path.is_file():
                existing = self.load(bundle.bundle_id)
                if existing is not None and existing.digest != bundle.digest:
                    raise RecoveryBundleStoreError(
                        f"Recovery Bundle 不可变冲突: {bundle.bundle_id}")
                if existing is not None:
                    return existing
            atomic_write_text(
                path,
                json.dumps(
                    bundle.to_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ) + "\n",
            )
            self._update_index(bundle)
            return bundle

    def load(self, bundle_id: str) -> TaskRecoveryBundle | None:
        safe = _safe_id(bundle_id)
        if not safe:
            return None
        path = self.directory / f"{safe}.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError) as exc:
            raise RecoveryBundleStoreError(
                f"Recovery Bundle 读取失败: {exc}") from exc
        if not isinstance(raw, Mapping):
            raise RecoveryBundleStoreError("Recovery Bundle 格式非法")
        side_effect_statuses = raw.get("side_effect_statuses")
        state_payload = raw.get("state_payload")
        task_spec_payload = raw.get("task_spec_payload")
        child_tasks = raw.get("child_tasks")
        wait_records = raw.get("wait_records")
        try:
            continuation_raw = raw.get("continuation")
            bundle = TaskRecoveryBundle(
                bundle_id=str(raw.get("bundle_id") or ""),
                task_id=str(raw.get("task_id") or ""),
                checkpoint_id=str(raw.get("checkpoint_id") or ""),
                state_sequence=int(str(
                    raw.get("state_sequence") or 0)),
                event_cursor=TaskEventCursor.from_mapping(
                    raw.get("event_cursor")),
                task_status=str(raw.get("task_status") or "interrupted"),
                continuation=(
                    TaskContinuation.from_mapping(continuation_raw)
                    if isinstance(continuation_raw, Mapping) else None
                ),
                side_effect_statuses=tuple(
                    item for item in (
                        side_effect_statuses
                        if isinstance(side_effect_statuses, list)
                        else ()
                    )
                    if isinstance(item, Mapping)
                ),
                workspace_generation=int(str(
                    raw.get("workspace_generation") or 0)),
                workspace_snapshot_id=str(
                    raw.get("workspace_snapshot_id") or ""),
                environment_digest=str(
                    raw.get("environment_digest") or ""),
                recovery_policy_version=str(
                    raw.get("recovery_policy_version") or "1"),
                state_payload=(
                    dict(state_payload)
                    if isinstance(state_payload, Mapping) else {}
                ),
                task_spec_payload=(
                    dict(task_spec_payload)
                    if isinstance(task_spec_payload, Mapping) else {}
                ),
                child_tasks=tuple(
                    item for item in (
                        child_tasks
                        if isinstance(child_tasks, list) else ()
                    )
                    if isinstance(item, Mapping)
                ),
                wait_records=tuple(
                    item for item in (
                        wait_records
                        if isinstance(wait_records, list) else ()
                    )
                    if isinstance(item, Mapping)
                ),
                event_snapshot_id=str(
                    raw.get("event_snapshot_id") or ""),
                created_at=float(str(raw.get("created_at") or 0.0)),
            )
        except (TypeError, ValueError) as exc:
            raise RecoveryBundleStoreError(
                "Recovery Bundle 内容非法") from exc
        expected = str(raw.get("digest") or "")
        if expected and expected != bundle.digest:
            raise RecoveryBundleStoreError(
                f"Recovery Bundle Digest 不匹配: {bundle_id}")
        return bundle

    def latest_for_checkpoint(
        self,
        task_id: str,
        checkpoint_id: str,
    ) -> TaskRecoveryBundle | None:
        if not self.directory.is_dir():
            return None
        candidates: list[TaskRecoveryBundle] = []
        for path in self.directory.glob("*.json"):
            try:
                bundle = self.load(path.stem)
            except RecoveryBundleStoreError:
                continue
            if bundle is None:
                continue
            if (
                bundle.task_id == str(task_id or "")
                and bundle.checkpoint_id == str(checkpoint_id or "")
            ):
                candidates.append(bundle)
        return max(
            candidates,
            key=lambda item: (item.state_sequence, item.created_at),
        ) if candidates else None

    def list_for_task(
        self,
        task_id: str,
        *,
        limit: int = 10_000,
    ) -> tuple[TaskRecoveryBundle, ...]:
        if not self.directory.is_dir():
            return ()
        index = self._load_index(task_id)
        if index is not None:
            raw_bundle_ids = index.get("bundle_ids")
            bundle_ids = [
                str(item) for item in (
                    raw_bundle_ids
                    if isinstance(raw_bundle_ids, list) else ()
                )
            ]
            indexed_values = [
                bundle for bundle_id in bundle_ids
                if (bundle := self.load(bundle_id)) is not None
            ]
            indexed_values.sort(
                key=lambda item: (item.created_at, item.state_sequence),
                reverse=True,
            )
            return tuple(indexed_values[:max(1, int(limit))])
        values: list[TaskRecoveryBundle] = []
        for path in self.directory.glob("*.json"):
            try:
                bundle = self.load(path.stem)
            except RecoveryBundleStoreError:
                continue
            if bundle is not None and bundle.task_id == str(task_id or ""):
                values.append(bundle)
        values.sort(
            key=lambda item: (item.created_at, item.state_sequence),
            reverse=True,
        )
        return tuple(values[:max(1, int(limit))])

    def latest_for_task(self, task_id: str) -> TaskRecoveryBundle | None:
        index = self._load_index(task_id)
        if index is not None:
            latest_id = str(index.get("latest_bundle_id") or "")
            if latest_id:
                bundle = self.load(latest_id)
                if bundle is not None:
                    return bundle
        values = self.list_for_task(task_id, limit=1)
        return values[0] if values else None

    def delete(self, bundle_id: str) -> bool:
        with self._lock:
            safe = _safe_id(bundle_id)
            if not safe:
                return False
            path = self.directory / f"{safe}.json"
            existing = self.load(bundle_id)
            try:
                path.unlink()
            except FileNotFoundError:
                return False
            except OSError as exc:
                raise RecoveryBundleStoreError(
                    f"Recovery Bundle 删除失败: {exc}") from exc
            if existing is not None:
                self._remove_from_index(existing)
            return True

    def prune(
        self,
        task_id: str,
        policy: CheckpointRetentionPolicy | None = None,
        *,
        protected_ids: tuple[str, ...] = (),
    ) -> CheckpointPruneResult:
        retention = policy or CheckpointRetentionPolicy()
        bundles = self.list_for_task(task_id)
        protected = set(protected_ids)
        protected.update(
            item.bundle_id for item in bundles[:retention.retain_last])
        safe = [
            item for item in bundles if _bundle_safe(item)
        ][:retention.retain_safe_checkpoints]
        protected.update(item.bundle_id for item in safe)
        if retention.retain_unknown_side_effects:
            protected.update(
                item.bundle_id for item in bundles
                if not _bundle_safe(item)
            )
        now = time.time()
        candidate_ids = tuple(
            item.bundle_id for item in bundles
            if item.bundle_id not in protected
            and now - item.created_at > retention.retain_seconds
        )
        deleted: list[str] = []
        errors: list[str] = []
        for bundle_id in candidate_ids:
            try:
                if self.delete(bundle_id):
                    deleted.append(bundle_id)
            except RecoveryBundleStoreError as exc:
                errors.append(str(exc))
        return CheckpointPruneResult(
            task_id=str(task_id or ""),
            candidate_ids=candidate_ids,
            deleted_ids=tuple(deleted),
            protected_ids=tuple(sorted(
                item.bundle_id for item in bundles
                if item.bundle_id in protected
            )),
            errors=tuple(errors),
        )

    def _index_path(self, task_id: str) -> Path:
        safe = _safe_id(task_id)
        return self.directory / "_index" / f"{safe}.json"

    def _load_index(self, task_id: str) -> Mapping[str, object] | None:
        safe = _safe_id(task_id)
        if not safe:
            return None
        path = self.directory / "_index" / f"{safe}.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return None
        return raw if isinstance(raw, Mapping) else None

    def _update_index(self, bundle: TaskRecoveryBundle) -> None:
        current = self._load_index(bundle.task_id) or {}
        raw_bundle_ids = current.get("bundle_ids")
        bundle_ids = [
            str(item) for item in (
                raw_bundle_ids
                if isinstance(raw_bundle_ids, list) else ()
            )
        ]
        bundle_ids = [
            bundle_id for bundle_id in bundle_ids
            if bundle_id != bundle.bundle_id
        ]
        bundle_ids.append(bundle.bundle_id)
        latest_id = str(
            current.get("latest_bundle_id") or bundle.bundle_id)
        latest_bundle = self.load(latest_id)
        if (
            latest_bundle is None
            or (bundle.created_at, bundle.state_sequence)
            >= (latest_bundle.created_at, latest_bundle.state_sequence)
        ):
            latest_id = bundle.bundle_id
        safe_id = (
            bundle.bundle_id
            if _bundle_safe(bundle)
            else str(current.get("latest_safe_bundle_id") or ""))
        unsafe_id = (
            bundle.bundle_id
            if not _bundle_safe(bundle)
            else str(current.get(
                "latest_unknown_side_effect_bundle_id") or ""))
        atomic_write_text(
            self._index_path(bundle.task_id),
            json.dumps({
                "version": 1,
                "task_id": bundle.task_id,
                "latest_bundle_id": latest_id,
                "latest_safe_bundle_id": safe_id,
                "latest_unknown_side_effect_bundle_id": unsafe_id,
                "bundle_ids": bundle_ids,
                "updated_at": time.time(),
            }, ensure_ascii=False, sort_keys=True, default=str) + "\n",
        )

    def _remove_from_index(self, bundle: TaskRecoveryBundle) -> None:
        bundle_id = bundle.bundle_id
        index = self._load_index(bundle.task_id)
        if index is None:
            return
        raw_bundle_ids = index.get("bundle_ids")
        bundle_ids = [
            str(item) for item in (
                raw_bundle_ids
                if isinstance(raw_bundle_ids, list) else ()
            )
            if str(item) != bundle_id
        ]
        remaining = [
            item for item in (
                self.load(item) for item in bundle_ids
            ) if item is not None
        ]
        latest = max(
            remaining,
            key=lambda item: (item.created_at, item.state_sequence),
            default=None,
        )
        safe = max(
            (item for item in remaining if _bundle_safe(item)),
            key=lambda item: (item.created_at, item.state_sequence),
            default=None,
        )
        unsafe = max(
            (item for item in remaining if not _bundle_safe(item)),
            key=lambda item: (item.created_at, item.state_sequence),
            default=None,
        )
        atomic_write_text(
            self._index_path(bundle.task_id),
            json.dumps({
                "version": 1,
                "task_id": bundle.task_id,
                "latest_bundle_id": latest.bundle_id if latest else "",
                "latest_safe_bundle_id": safe.bundle_id if safe else "",
                "latest_unknown_side_effect_bundle_id": (
                    unsafe.bundle_id if unsafe else ""),
                "bundle_ids": bundle_ids,
                "updated_at": time.time(),
            }, ensure_ascii=False, sort_keys=True, default=str) + "\n",
        )


def _bundle_safe(bundle: TaskRecoveryBundle) -> bool:
    uncertain = {
        SideEffectStatus.PENDING.value,
        SideEffectStatus.UNKNOWN.value,
        SideEffectStatus.COMPENSATION_FAILED.value,
    }
    return not any(
        str(item.get("status") or "") in uncertain
        for item in bundle.side_effect_statuses
    )


def _safe_id(value: str) -> str:
    text = str(value or "")
    if not text or any(
        char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        "0123456789-_"
        for char in text
    ):
        return ""
    return text




class SagaStoreError(RuntimeError):
    pass


class InMemorySagaStore:
    def __init__(self) -> None:
        self._states: dict[str, SagaInstance] = {}
        self._lock = threading.RLock()

    def save(self, saga: SagaInstance) -> SagaInstance:
        with self._lock:
            self._states[saga.saga_id] = saga
            return saga

    def load(self, saga_id: str) -> SagaInstance | None:
        with self._lock:
            return self._states.get(str(saga_id or "").strip())

    def list_pending(self) -> tuple[SagaInstance, ...]:
        with self._lock:
            return tuple(
                saga for saga in self._states.values()
                if not saga.terminal
            )


class LocalSagaStore:
    """One atomic JSON file per Saga instance (durable crash recovery)."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self._lock = threading.RLock()

    def _path(self, saga_id: str) -> Path:
        safe = _safe_id(saga_id)
        if not safe:
            raise SagaStoreError(f"Saga id 非法: {saga_id!r}")
        return self.directory / f"{safe}.json"

    def save(self, saga: SagaInstance) -> SagaInstance:
        with self._lock:
            path = self._path(saga.saga_id)
            self.directory.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                path,
                json.dumps(
                    saga.to_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ) + "\n",
            )
            return saga

    def load(self, saga_id: str) -> SagaInstance | None:
        with self._lock:
            path = self._path(saga_id)
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return None
            except (OSError, json.JSONDecodeError) as exc:
                raise SagaStoreError(f"Saga 读取失败: {exc}") from exc
            if not isinstance(raw, Mapping):
                raise SagaStoreError("Saga 格式非法")
            try:
                return SagaInstance.from_mapping(raw)
            except (TypeError, ValueError) as exc:
                raise SagaStoreError(f"Saga 内容非法: {exc}") from exc

    def list_pending(self) -> tuple[SagaInstance, ...]:
        if not self.directory.is_dir():
            return ()
        pending: list[SagaInstance] = []
        for path in sorted(self.directory.glob("*.json")):
            try:
                saga = self.load(path.stem)
            except SagaStoreError:
                continue
            if saga is not None and not saga.terminal:
                pending.append(saga)
        return tuple(pending)


__all__ = [
    "InMemorySagaStore",
    "LocalSagaStore",
    "LocalTaskRecoveryBundleStore",
    "RecoveryBundleStoreError",
    "SagaStoreError",
]
