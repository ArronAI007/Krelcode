"""Developer-facing Environment SDK over local or HTTP API transports."""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Mapping, cast

from .contracts.environment_api import (
    EnvironmentApiCreateRequest,
    EnvironmentApiError,
    EnvironmentApiException,
    EnvironmentApiEvent,
    EnvironmentApiOperation,
    EnvironmentApiPort,
    EnvironmentCapabilitySet,
    EnvironmentErrorCode,
    EnvironmentExecRequest,
    EnvironmentExecResult,
    EnvironmentFileEntry,
    EnvironmentFileReadResult,
    EnvironmentLifecycleMatrix,
    EnvironmentSession,
)
from .contracts.isolation import (
    IsolationAttestation,
    IsolationBackendManifest,
)


class EnvironmentClient:
    def __init__(self, api: EnvironmentApiPort) -> None:
        self.api = api

    async def create(self, request: EnvironmentApiCreateRequest) -> EnvironmentSession:
        return await self.api.create(request)

    async def inspect(self, environment_id: str) -> EnvironmentSession:
        return await self.api.inspect(environment_id)

    async def execute(
        self,
        environment_id: str,
        command: str,
        *,
        cwd: str = ".",
        timeout_seconds: float = 30.0,
        env: Mapping[str, str] | None = None,
    ) -> EnvironmentExecResult:
        return await self.api.execute(
            environment_id,
            EnvironmentExecRequest(
                command=command,
                cwd=cwd,
                timeout_seconds=timeout_seconds,
                env=env or {},
            ),
        )

    async def read_file(
        self,
        environment_id: str,
        path: str,
    ) -> EnvironmentFileReadResult:
        return await self.api.read_file(environment_id, path)

    async def write_file(
        self,
        environment_id: str,
        path: str,
        content: str,
    ) -> EnvironmentFileReadResult:
        return await self.api.write_file(environment_id, path, content)

    async def list_files(
        self,
        environment_id: str,
        path: str = ".",
    ) -> tuple[EnvironmentFileEntry, ...]:
        return await self.api.list_files(environment_id, path)

    async def snapshot(
        self,
        environment_id: str,
        *,
        purpose: str = "",
    ) -> Mapping[str, object]:
        return await self.api.snapshot(environment_id, purpose=purpose)

    async def fork(
        self,
        environment_id: str,
        *,
        count: int = 1,
    ) -> tuple[EnvironmentSession, ...]:
        return await self.api.fork(environment_id, count=count)

    async def pause(self, environment_id: str) -> EnvironmentSession:
        return await self.api.pause(environment_id)

    async def resume(self, environment_id: str) -> EnvironmentSession:
        return await self.api.resume(environment_id)

    async def release(
        self,
        environment_id: str,
        *,
        keep_for_reuse: bool = False,
    ) -> Mapping[str, object]:
        return await self.api.release(
            environment_id,
            keep_for_reuse=keep_for_reuse,
        )

    def events(
        self,
        environment_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1000,
    ) -> tuple[EnvironmentApiEvent, ...]:
        return self.api.events(
            environment_id,
            after_sequence=after_sequence,
            limit=limit,
        )

    def lifecycle_matrix(self, environment_id: str) -> EnvironmentLifecycleMatrix:
        return self.api.lifecycle_matrix(environment_id)


class HttpEnvironmentClient(EnvironmentApiPort):
    """Dependency-free HTTP transport for the Environment Gateway."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str = "",
        timeout_seconds: float = 60.0,
    ) -> None:
        self.base_url = str(base_url or "").rstrip("/")
        if not self.base_url:
            raise ValueError("Environment Gateway base_url 不能为空")
        self.token = token
        self.timeout_seconds = max(0.1, float(timeout_seconds))

    def list_templates(self) -> tuple[Mapping[str, object], ...]:
        return tuple(self._request("GET", "/v1/templates").get("items", ()))

    def get_template(
        self,
        template_id: str,
        version: str = "",
    ) -> Mapping[str, object] | None:
        query = f"?version={urllib.parse.quote(version)}" if version else ""
        data = self._request(
            "GET",
            f"/v1/templates/{urllib.parse.quote(template_id)}{query}",
            allow_not_found=True,
        )
        return data or None

    async def create(self, request: EnvironmentApiCreateRequest) -> EnvironmentSession:
        payload = {
            "template_id": request.template_id,
            "version": request.version,
            "workspace_id": request.workspace_id,
            "task_id": request.task_id,
            "tenant_id": request.tenant_id,
            "principal_id": request.principal_id,
            "project_id": request.project_id,
            "idempotency_key": request.idempotency_key,
            "ttl_seconds": request.ttl_seconds,
            "capability_grant": (
                request.capability_grant.to_dict()
                if request.capability_grant is not None else None),
            "metadata": dict(request.metadata),
        }
        return _session(
            await self._request_async(
                "POST", "/v1/environments", payload=payload))

    async def inspect(self, environment_id: str) -> EnvironmentSession:
        return _session(await self._request_async(
            "GET", f"/v1/environments/{urllib.parse.quote(environment_id)}"))

    async def execute(
        self,
        environment_id: str,
        request: EnvironmentExecRequest | str,
        *,
        cwd: str = ".",
        timeout_seconds: float = 30.0,
        env: Mapping[str, str] | None = None,
    ) -> EnvironmentExecResult:
        if isinstance(request, str):
            request = EnvironmentExecRequest(
                command=request,
                cwd=cwd,
                timeout_seconds=timeout_seconds,
                env=env or {},
            )
        data = await self._request_async(
            "POST",
            f"/v1/environments/{urllib.parse.quote(environment_id)}/exec",
            payload={
                "command": request.command,
                "cwd": request.cwd,
                "timeout_seconds": request.timeout_seconds,
                "env": dict(request.env),
            },
        )
        termination = data.get("termination")
        return EnvironmentExecResult(
            exit_code=int(data.get("exit_code", 1)),
            stdout=str(data.get("stdout") or ""),
            stderr=str(data.get("stderr") or ""),
            duration_ms=int(data.get("duration_ms", 0)),
            termination=(
                dict(termination)
                if isinstance(termination, Mapping)
                else {}
            ),
            event_cursor=int(data.get("event_cursor", 0)),
            metadata=dict(data.get("metadata") or {}),
        )

    async def list_files(
        self,
        environment_id: str,
        path: str = ".",
    ) -> tuple[EnvironmentFileEntry, ...]:
        data = await self._request_async(
            "GET",
            f"/v1/environments/{urllib.parse.quote(environment_id)}/files"
            f"?path={urllib.parse.quote(path)}",
        )
        return tuple(EnvironmentFileEntry(
            path=str(item.get("path") or ""),
            kind=str(item.get("kind") or ""),
            size_bytes=int(item.get("size_bytes", 0)),
            digest=str(item.get("digest") or ""),
            modified_at=float(item.get("modified_at", 0.0)),
        ) for item in data.get("items", ()))

    async def read_file(
        self,
        environment_id: str,
        path: str,
    ) -> EnvironmentFileReadResult:
        data = await self._request_async(
            "GET",
            f"/v1/environments/{urllib.parse.quote(environment_id)}/file"
            f"?path={urllib.parse.quote(path)}",
        )
        return _file_result(data)

    async def write_file(
        self,
        environment_id: str,
        path: str,
        content: str,
        *,
        encoding: str = "utf-8",
    ) -> EnvironmentFileReadResult:
        data = await self._request_async(
            "PUT",
            f"/v1/environments/{urllib.parse.quote(environment_id)}/file",
            payload={"path": path, "content": content, "encoding": encoding},
        )
        return _file_result(data)

    async def snapshot(
        self,
        environment_id: str,
        *,
        purpose: str = "",
    ) -> Mapping[str, object]:
        return await self._request_async(
            "POST",
            f"/v1/environments/{urllib.parse.quote(environment_id)}/snapshot",
            payload={"purpose": purpose},
        )

    async def fork(
        self,
        environment_id: str,
        *,
        count: int = 1,
    ) -> tuple[EnvironmentSession, ...]:
        data = await self._request_async(
            "POST",
            f"/v1/environments/{urllib.parse.quote(environment_id)}/fork",
            payload={"count": count},
        )
        return tuple(_session(item) for item in data.get("items", ()))

    async def pause(self, environment_id: str) -> EnvironmentSession:
        return _session(await self._request_async(
            "POST",
            f"/v1/environments/{urllib.parse.quote(environment_id)}/pause",
        ))

    async def resume(self, environment_id: str) -> EnvironmentSession:
        return _session(await self._request_async(
            "POST",
            f"/v1/environments/{urllib.parse.quote(environment_id)}/resume",
        ))

    async def release(
        self,
        environment_id: str,
        *,
        keep_for_reuse: bool = False,
    ) -> Mapping[str, object]:
        return await self._request_async(
            "DELETE",
            f"/v1/environments/{urllib.parse.quote(environment_id)}"
            f"?keep_for_reuse={'true' if keep_for_reuse else 'false'}",
        )

    def events(
        self,
        environment_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1000,
    ) -> tuple[EnvironmentApiEvent, ...]:
        data = self._request(
            "GET",
            f"/v1/environments/{urllib.parse.quote(environment_id)}/events"
            f"?after={max(0, int(after_sequence))}&limit={max(1, int(limit))}",
        )
        return tuple(EnvironmentApiEvent(
            sequence=int(item.get("sequence", 0)),
            event_id=str(item.get("event_id") or ""),
            environment_id=str(item.get("environment_id") or ""),
            event_type=str(item.get("event_type") or ""),
            payload=dict(item.get("payload") or {}),
            created_at=float(item.get("created_at", 0.0)),
        ) for item in data.get("items", ()))

    def capacity_snapshot(self) -> Mapping[str, object]:
        return self._request("GET", "/v1/capacity")

    def lifecycle_matrix(self, environment_id: str) -> EnvironmentLifecycleMatrix:
        data = self._request(
            "GET",
            f"/v1/environments/{urllib.parse.quote(environment_id)}/matrix",
        )
        from .contracts.environment_api import EnvironmentLifecycleValidation
        return EnvironmentLifecycleMatrix(
            backend_manifest_digest=str(
                data.get("backend_manifest_digest") or ""),
            validations=tuple(
                EnvironmentLifecycleValidation(
                    operation=str(item.get("operation") or ""),
                    supported=bool(item.get("supported", False)),
                    enforced=bool(item.get("enforced", False)),
                    evidence=str(item.get("evidence") or ""),
                    metadata=dict(item.get("metadata") or {}),
                )
                for item in data.get("validations", ())
            ),
        )

    def close(self) -> None:
        return None

    def _request(
        self,
        method: str,
        path: str,
        *,
        payload: Mapping[str, object] | None = None,
        allow_not_found: bool = False,
    ) -> dict[str, Any]:
        request = urllib.request.Request(
            self.base_url + path,
            method=method,
            data=(
                json.dumps(dict(payload)).encode("utf-8")
                if payload is not None else None
            ),
            headers={
                "content-type": "application/json",
                **(
                    {"authorization": f"Bearer {self.token}"}
                    if self.token else {}
                ),
            },
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self.timeout_seconds) as response:
                body = response.read().decode("utf-8")
                value = json.loads(body) if body else {}
                return cast(
                    dict[str, Any],
                    value if isinstance(value, Mapping) else {},
                )
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if allow_not_found and exc.code == 404:
                return {}
            try:
                raw = json.loads(body)
            except json.JSONDecodeError:
                raw = {}
            error = (
                raw.get("error")
                if isinstance(raw, Mapping) else {}
            )
            raise EnvironmentApiException(EnvironmentApiError(
                code=str(
                    error.get("code")
                    if isinstance(error, Mapping) else "internal_error"),
                message=str(
                    error.get("message")
                    if isinstance(error, Mapping) else body),
                retryable=bool(
                    error.get("retryable")
                    if isinstance(error, Mapping) else False),
                retry_after_seconds=float(
                    error.get("retry_after_seconds", 0.0)
                    if isinstance(error, Mapping) else 0.0),
                details=dict(
                    error.get("details", {})
                    if isinstance(error, Mapping) else {}),
            )) from exc

    async def _request_async(
        self,
        method: str,
        path: str,
        *,
        payload: Mapping[str, object] | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._request, method, path, payload=payload)


def _session(data: Mapping[str, object]) -> EnvironmentSession:
    capabilities = _mapping(data.get("capabilities"))
    manifest_raw = capabilities.get("isolation_manifest")
    attestation_raw = capabilities.get("attestation")
    operations_raw = capabilities.get("operations")
    operations = tuple(
        EnvironmentApiOperation(item)
        for item in (
            operations_raw
            if isinstance(operations_raw, (list, tuple)) else ()
        )
        if str(item) in {value.value for value in EnvironmentApiOperation}
    )
    return EnvironmentSession(
        environment_id=str(data.get("environment_id") or ""),
        task_id=str(data.get("task_id") or ""),
        template_id=str(data.get("template_id") or ""),
        template_version=str(data.get("template_version") or ""),
        template_digest=str(data.get("template_digest") or ""),
        contract_digest=str(data.get("contract_digest") or ""),
        state=str(data.get("state") or ""),
        workspace_id=str(data.get("workspace_id") or ""),
        isolation_manifest_digest=str(
            data.get("isolation_manifest_digest") or ""),
        attestation_digest=str(data.get("attestation_digest") or ""),
        capability_grant_digest=str(
            data.get("capability_grant_digest") or ""),
        event_cursor=_int(data.get("event_cursor"), 0),
        expires_at=_float(data.get("expires_at"), 0.0),
        capabilities=EnvironmentCapabilitySet(
            operations=operations,
            isolation_manifest=(
                IsolationBackendManifest.from_mapping(manifest_raw)
                if isinstance(manifest_raw, Mapping) else None
            ),
            attestation=(
                IsolationAttestation.from_mapping(attestation_raw)
                if isinstance(attestation_raw, Mapping) else None
            ),
            metadata=_mapping(capabilities.get("metadata")),
        ),
        metadata=_mapping(data.get("metadata")),
    )


def _file_result(data: Mapping[str, object]) -> EnvironmentFileReadResult:
    return EnvironmentFileReadResult(
        path=str(data.get("path") or ""),
        content=str(data.get("content") or ""),
        encoding=str(data.get("encoding") or "utf-8"),
        digest=str(data.get("digest") or ""),
        event_cursor=_int(data.get("event_cursor"), 0),
    )


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _int(value: object, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _float(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


__all__ = ["EnvironmentClient", "HttpEnvironmentClient"]
