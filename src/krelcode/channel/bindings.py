"""Durable Channel thread references, never authoritative task state."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Mapping, Optional

from ..contracts.channel import (
    ChannelBinding,
    ChannelBindingStorePort,
    ChannelCapabilities,
    ChannelThreadRef,
)
from krelcode.contracts.identity import RuntimeIdentity

CHANNEL_BINDING_SCHEMA_VERSION = 1


class LocalChannelBindingStore(ChannelBindingStorePort):
    """JSON-backed binding store for channel thread and task references."""

    def __init__(
        self,
        path: Path,
        *,
        processed_event_ttl_seconds: float = 7 * 24 * 3600,
    ) -> None:
        self.path = Path(path)
        self.processed_event_ttl_seconds = max(
            60.0, float(processed_event_ttl_seconds))
        self._lock = threading.RLock()
        self._bindings: dict[str, ChannelBinding] = {}
        self._processed: dict[str, float] = {}
        self._load()

    def get(
        self,
        thread: ChannelThreadRef,
    ) -> Optional[ChannelBinding]:
        with self._lock:
            return self._bindings.get(thread.key)

    def save(self, binding: ChannelBinding) -> ChannelBinding:
        with self._lock:
            existing = self._bindings.get(binding.thread.key)
            if (
                existing is not None
                and existing.principal.principal_id
                != binding.principal.principal_id
            ):
                raise PermissionError(
                    "Channel thread 已绑定到其他平台身份")
            self._bindings[binding.thread.key] = binding
            self._persist()
            return binding

    def ensure(
        self,
        thread: ChannelThreadRef,
        *,
        principal: RuntimeIdentity,
        capabilities: ChannelCapabilities,
        session_id: str = "",
    ) -> ChannelBinding:
        with self._lock:
            existing = self.get(thread)
            if existing is not None:
                if existing.principal.principal_id != principal.principal_id:
                    raise PermissionError(
                        "Channel thread 身份与现有 Binding 不一致")
                if existing.capabilities != capabilities:
                    return self.save(
                        existing.with_capabilities(capabilities))
                return existing
            binding = ChannelBinding(
                thread=thread,
                principal=principal,
                session_id=session_id,
                capabilities=capabilities,
            )
            return self.save(binding)

    def processed(self, event_id: str) -> bool:
        with self._lock:
            self._prune_processed()
            return str(event_id or "") in self._processed

    def mark_processed(self, event_id: str) -> None:
        if not event_id:
            return
        with self._lock:
            self._prune_processed()
            self._processed[str(event_id)] = time.time()
            self._persist()

    def list_for_principal(
        self,
        principal_id: str,
    ) -> tuple[ChannelBinding, ...]:
        with self._lock:
            return tuple(sorted(
                (
                    binding for binding in self._bindings.values()
                    if binding.principal.principal_id == principal_id
                ),
                key=lambda item: item.updated_at,
                reverse=True,
            ))

    def list_all(self) -> tuple[ChannelBinding, ...]:
        with self._lock:
            return tuple(sorted(
                self._bindings.values(),
                key=lambda item: item.updated_at,
                reverse=True,
            ))

    def rebind_thread(
        self,
        source: ChannelThreadRef,
        target: ChannelThreadRef,
        *,
        capabilities: ChannelCapabilities,
    ) -> ChannelBinding:
        """Expose an existing Task through another Channel thread."""
        with self._lock:
            binding = self.get(source)
            if binding is None:
                raise KeyError(f"未知 Channel thread: {source.key}")
            rebound = ChannelBinding(
                thread=target,
                principal=binding.principal,
                session_id=binding.session_id,
                active_task_id=binding.active_task_id,
                event_cursor=binding.event_cursor,
                capabilities=capabilities,
                created_at=time.time(),
                updated_at=time.time(),
                metadata={
                    **dict(binding.metadata),
                    "rebound_from_channel_id": source.channel_id,
                    "rebound_from_thread_id": source.thread_id,
                },
            )
            return self.save(rebound)

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return
        if not isinstance(raw, Mapping):
            return
        bindings = raw.get("bindings")
        if isinstance(bindings, Mapping):
            for value in bindings.values():
                if not isinstance(value, Mapping):
                    continue
                try:
                    binding = ChannelBinding.from_mapping(value)
                except (TypeError, ValueError):
                    continue
                self._bindings[binding.thread.key] = binding
        processed = raw.get("processed_events")
        if isinstance(processed, Mapping):
            self._processed = {
                str(key): float(value)
                for key, value in processed.items()
                if isinstance(value, (int, float))
            }
        self._prune_processed()

    def _persist(self) -> None:
        payload = {
            "schema_version": CHANNEL_BINDING_SCHEMA_VERSION,
            "bindings": {
                key: binding.to_dict()
                for key, binding in self._bindings.items()
            },
            "processed_events": dict(self._processed),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(
            self.path.suffix + f".tmp-{os.getpid()}")
        temporary.write_text(json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ), encoding="utf-8")
        os.replace(temporary, self.path)

    def _prune_processed(self) -> None:
        threshold = time.time() - self.processed_event_ttl_seconds
        self._processed = {
            key: timestamp
            for key, timestamp in self._processed.items()
            if timestamp >= threshold
        }


__all__ = [
    "CHANNEL_BINDING_SCHEMA_VERSION",
    "LocalChannelBindingStore",
]
