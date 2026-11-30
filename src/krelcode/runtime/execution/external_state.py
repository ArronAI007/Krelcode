"""Authoritative external-object query adapters."""

from __future__ import annotations

import hashlib
import inspect
import time
from pathlib import Path
from typing import Awaitable, Callable, Mapping

from ...contracts.external_state import (
    AuthoritativeObjectQueryPort,
    ExternalObjectObservation,
    ExternalObjectRef,
    ExternalObjectState,
)

AuthoritativeQueryResolver = Callable[
    [ExternalObjectRef],
    ExternalObjectObservation | Awaitable[ExternalObjectObservation],
]


class LocalAuthoritativeQueryRegistry(AuthoritativeObjectQueryPort):
    """Route external object references to registered authoritative adapters."""

    def __init__(self) -> None:
        self._resolvers: dict[str, AuthoritativeQueryResolver] = {}

    def register(
        self,
        system: str,
        resolver: AuthoritativeQueryResolver,
    ) -> None:
        key = str(system or "").strip()
        if not key:
            raise ValueError("authoritative query system 不能为空")
        self._resolvers[key] = resolver

    async def query(
        self,
        ref: ExternalObjectRef,
    ) -> ExternalObjectObservation:
        resolver = self._resolvers.get(ref.system)
        if resolver is None:
            return ExternalObjectObservation(
                ref=ref,
                state=ExternalObjectState.UNKNOWN,
                query_error=(
                    "no authoritative query adapter registered for "
                    f"{ref.system or '<unspecified>'}"
                ),
            )
        try:
            result = resolver(ref)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:
            return ExternalObjectObservation(
                ref=ref,
                state=ExternalObjectState.UNKNOWN,
                query_error=f"{type(exc).__name__}: {exc}",
            )
        return result


class WorkspaceAuthoritativeQuery:
    """Filesystem-backed authority for workspace object mutations."""

    def __init__(self, workspace_root: Path) -> None:
        self.workspace_root = Path(workspace_root).resolve()

    async def __call__(
        self,
        ref: ExternalObjectRef,
    ) -> ExternalObjectObservation:
        raw_path = ref.uri or ref.object_id
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = self.workspace_root / candidate
        resolved = candidate.expanduser().resolve()
        try:
            resolved.relative_to(self.workspace_root)
        except ValueError:
            return ExternalObjectObservation(
                ref=ref,
                state=ExternalObjectState.UNKNOWN,
                query_error="workspace object 超出授权根目录",
            )
        try:
            payload = resolved.read_bytes()
            stat = resolved.stat()
        except FileNotFoundError:
            return ExternalObjectObservation(
                ref=ref,
                state=ExternalObjectState.NOT_APPLIED,
                authoritative=True,
                observed_at=time.time(),
                evidence={"path": str(resolved), "exists": False},
            )
        except OSError as exc:
            return ExternalObjectObservation(
                ref=ref,
                state=ExternalObjectState.UNKNOWN,
                query_error=f"{type(exc).__name__}: {exc}",
                evidence={"path": str(resolved)},
            )
        digest = hashlib.sha256(payload).hexdigest()
        expected = str(
            ref.query_arguments.get("expected_digest")
            or ref.metadata.get("expected_digest")
            or ""
        )
        applied = not expected or expected == digest
        return ExternalObjectObservation(
            ref=ref,
            state=(
                ExternalObjectState.APPLIED
                if applied else ExternalObjectState.NOT_APPLIED
            ),
            authoritative=True,
            observed_at=time.time(),
            version=str(stat.st_mtime_ns),
            digest=digest,
            evidence={
                "path": str(resolved),
                "exists": True,
                "size": stat.st_size,
                "expected_digest": expected,
            },
        )


def observation_to_mapping(
    observation: ExternalObjectObservation,
) -> Mapping[str, object]:
    return observation.to_dict()


__all__ = [
    "AuthoritativeQueryResolver",
    "LocalAuthoritativeQueryRegistry",
    "WorkspaceAuthoritativeQuery",
    "observation_to_mapping",
]
