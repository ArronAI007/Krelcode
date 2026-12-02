"""Local implementation of the public Environment API."""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from dataclasses import replace
from pathlib import Path
from typing import Callable, Mapping

from ...contracts.environment_api import (
    EnvironmentApiCreateRequest,
    EnvironmentApiError,
    EnvironmentApiEvent,
    EnvironmentApiException,
    EnvironmentApiOperation,
    EnvironmentCapabilitySet,
    EnvironmentErrorCode,
    EnvironmentExecRequest,
    EnvironmentExecResult,
    EnvironmentFileEntry,
    EnvironmentFileReadResult,
    EnvironmentLifecycleMatrix,
    EnvironmentLifecycleValidation,
    EnvironmentSession,
)
from ...contracts.environment_reuse import EnvironmentReuseTicket
from ...contracts.environment_template import EnvironmentTemplateRegistryPort
from ...contracts.environment_runtime import EnvironmentLease
from ...contracts.isolation import IsolationAttestation, IsolationBackendManifest
from ...contracts.workspace_runtime import (
    ProjectWorkspaceStorePort,
    WorkspaceLease,
    WorkspaceLeaseAcquireMode,
    WorkspaceLeaseConflict,
    WorkspaceLeaseMode,
)
from .pool import EnvironmentPool
from ...contracts.isolation import TaskCapabilityGrant
from ...core.process import command_termination_facts, process_group_id


class LocalEnvironmentApi:
    def __init__(
        self,
        *,
        pool: EnvironmentPool,
        template_registry: EnvironmentTemplateRegistryPort,
        workspace_store: ProjectWorkspaceStorePort | None = None,
        workspace_fence_validator: Callable[
            [str, str, str, int, str], bool] | None = None,
    ) -> None:
        self.pool = pool
        self.template_registry = template_registry
        self.workspace_store = workspace_store
        self.workspace_fence_validator = workspace_fence_validator
        self._leases: dict[str, EnvironmentLease] = {}
        self._sessions: dict[str, EnvironmentSession] = {}
        self._events: dict[str, list[EnvironmentApiEvent]] = {}
        self._idempotency: dict[str, EnvironmentSession] = {}

    def list_templates(self) -> tuple[dict[str, object], ...]:
        return tuple(
            item.to_dict() for item in self.template_registry.list())

    def get_template(
        self,
        template_id: str,
        version: str = "",
    ) -> Mapping[str, object] | None:
        template = self.template_registry.get(template_id, version)
        return template.to_dict() if template is not None else None

    async def create(
        self,
        request: EnvironmentApiCreateRequest,
    ) -> EnvironmentSession:
        if request.idempotency_key:
            existing = self._idempotency.get(request.idempotency_key)
            if existing is not None:
                return existing
        template = self.template_registry.get(
            request.template_id, request.version)
        if template is None:
            raise self._error(
                EnvironmentErrorCode.TEMPLATE_NOT_FOUND,
                "Environment Template 不存在",
                operation="create",
            )
        if request.workspace_id and self.workspace_store is not None:
            workspace = self.workspace_store.get(request.workspace_id)
            if workspace is None:
                raise self._error(
                    EnvironmentErrorCode.INVALID_REQUEST,
                    "Workspace 不存在",
                    operation="create",
                )
        task_id = request.task_id or f"env-task-{os.urandom(8).hex()}"
        ttl = request.ttl_seconds or 3600.0
        now = time.time()
        try:
            ticket = EnvironmentReuseTicket(
                ticket_id="",
                template_id=template.template_id,
                template_version=template.version,
                template_digest=template.digest,
                contract_digest=template.contract.digest,
                workspace_id=request.workspace_id,
                task_id=task_id,
                tenant_id=request.tenant_id,
                principal_id=request.principal_id,
                project_id=request.project_id,
                base_snapshot_id=str(
                    request.metadata.get("base_snapshot_id") or ""),
                base_snapshot_digest=str(
                    request.metadata.get("base_snapshot_digest") or ""),
                issued_at=now,
                expires_at=now + ttl,
                metadata={
                    **dict(request.metadata),
                    "capability_grant": (
                        request.capability_grant.to_dict()
                        if request.capability_grant is not None else {}),
                },
            )
        except (TypeError, ValueError) as exc:
            raise self._error(
                EnvironmentErrorCode.INVALID_REQUEST,
                str(exc),
                operation="create",
            ) from exc
        try:
            lease = await self.pool.acquire_template(
                template,
                ticket,
                load_profile="long_running",
            )
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            code = (
                EnvironmentErrorCode.GRANT_DENIED
                if "Capability" in message or "Grant" in message
                else EnvironmentErrorCode.ISOLATION_ATTESTATION_FAILED
                if "Attestation" in message or "隔离" in message
                else EnvironmentErrorCode.CAPACITY_REJECTED
            )
            raise self._error(
                code,
                message,
                operation="create",
                retryable=True,
                retry_after_seconds=1.0,
            ) from exc
        if request.workspace_id and self.workspace_store is not None:
            workspace = self.workspace_store.get(request.workspace_id)
            if workspace is None:
                await self.pool.release(
                    lease,
                    success=False,
                    actor="environment-api",
                    keep_for_reuse=False,
                )
                raise self._error(
                    EnvironmentErrorCode.INVALID_REQUEST,
                    "Workspace 不存在",
                    operation="create",
                )
            workspace_lease = WorkspaceLease(
                lease_id="",
                workspace_id=workspace.workspace_id,
                task_id=task_id,
                session_id=str(
                    request.metadata.get("session_id") or ""),
                principal_id=request.principal_id,
                mode=WorkspaceLeaseMode.EXCLUSIVE,
                acquire_mode=(
                    WorkspaceLeaseAcquireMode.TAKEOVER_EXPIRED
                    if (
                        workspace.lease_id
                        and workspace.lease_expires_at is not None
                        and workspace.lease_expires_at <= now
                    )
                    else WorkspaceLeaseAcquireMode.HANDOFF
                    if workspace.lease_id
                    else WorkspaceLeaseAcquireMode.INITIAL
                ),
                base_generation=workspace.generation,
                environment_id=lease.instance.instance_id,
                execution_epoch=int(str(
                    request.execution_epoch
                    or request.metadata.get("execution_epoch") or 0)),
                fence_token=(
                    request.fence_token
                    or str(request.metadata.get("fence_token") or "")),
                expires_at=lease.expires_at,
            )
            acquire_lease = getattr(
                self.workspace_store, "acquire_lease", None)
            try:
                if callable(acquire_lease):
                    acquisition = acquire_lease(workspace_lease)
                    workspace_lease = acquisition.lease
                else:
                    acquisition = None
                    self.workspace_store.record_lease(workspace_lease)
            except WorkspaceLeaseConflict as exc:
                try:
                    await self.pool.release(
                        lease,
                        success=False,
                        actor="environment-api",
                        keep_for_reuse=False,
                    )
                except Exception:
                    pass
                raise self._error(
                    EnvironmentErrorCode.OPERATION_CONFLICT,
                    str(exc),
                    operation="create",
                ) from exc
            lease = replace(
                lease,
                metadata={
                    **dict(lease.metadata),
                    "workspace_id": workspace.workspace_id,
                    "workspace_lease_id": workspace_lease.lease_id,
                    "workspace_generation": workspace.generation,
                    "execution_epoch": workspace_lease.execution_epoch,
                    "fence_token": workspace_lease.fence_token,
                },
            )
            previous_environment_id = str(
                getattr(
                    acquisition, "previous_environment_id", "") or "")
            if (
                previous_environment_id
                and previous_environment_id
                != lease.instance.instance_id
            ):
                revoke = getattr(self.pool, "revoke_environment", None)
                if callable(revoke):
                    try:
                        await revoke(
                            previous_environment_id,
                            reason="workspace lease handoff",
                        )
                    except Exception as exc:
                        self._release_workspace_lease(lease)
                        try:
                            await self.pool.release(
                                lease,
                                success=False,
                                actor="environment-api",
                                keep_for_reuse=False,
                            )
                        except Exception:
                            pass
                        raise self._error(
                            EnvironmentErrorCode.OPERATION_CONFLICT,
                            f"旧 Environment 撤销失败: {exc}",
                            operation="create",
                        ) from exc
        session = self._session_from_lease(
            lease,
            template.to_dict(),
            request.capability_grant,
        )
        self._leases[session.environment_id] = lease
        self._sessions[session.environment_id] = session
        self._events[session.environment_id] = []
        session = self._record_event(
            session.environment_id,
            "environment.created",
            {
                "template_id": session.template_id,
                "template_version": session.template_version,
            },
        )
        if request.idempotency_key:
            self._idempotency[request.idempotency_key] = session
        return session

    async def inspect(self, environment_id: str) -> EnvironmentSession:
        session = self._sessions.get(environment_id)
        if session is None:
            raise self._not_found(environment_id, "inspect")
        return session

    async def execute(
        self,
        environment_id: str,
        request: EnvironmentExecRequest,
    ) -> EnvironmentExecResult:
        lease = self._lease(environment_id)
        self._ensure_workspace_write_fence(
            environment_id,
            lease,
            operation="execute",
        )
        session = await self.inspect(environment_id)
        workspace = Path(lease.instance.workspace_root).resolve()
        cwd = (workspace / request.cwd).resolve()
        if not cwd.is_relative_to(workspace) or not cwd.is_dir():
            raise self._error(
                EnvironmentErrorCode.FILE_ACCESS_DENIED,
                "执行目录越出 Environment Workspace",
                environment_id=environment_id,
                operation="execute",
            )
        sandbox = getattr(self.pool.provisioner, "sandbox", None)
        rebind = getattr(sandbox, "rebind", None)
        if callable(rebind):
            sandbox = rebind(workspace)
        prepare = getattr(sandbox, "prepare_shell", None)
        if not callable(prepare):
            raise self._error(
                EnvironmentErrorCode.OPERATION_UNSUPPORTED,
                "当前 Environment Backend 不支持受控命令执行",
                environment_id=environment_id,
                operation="execute",
            )
        grant = self._grant(session)
        try:
            prepared = prepare(
                request.command,
                cwd,
                capability_grant=grant,
            )
        except TypeError:
            prepared = prepare(request.command, cwd)
        except Exception as exc:
            raise self._error(
                EnvironmentErrorCode.EXEC_FAILED,
                str(exc),
                environment_id=environment_id,
                operation="execute",
            ) from exc
        started = time.monotonic()
        process = await asyncio.create_subprocess_exec(
            *list(prepared.argv),
            cwd=str(cwd),
            env={
                **dict(prepared.env),
                **dict(request.env),
            },
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **dict(getattr(prepared, "process_kwargs", {})),
        )
        root_pid = int(process.pid)
        group_id = process_group_id(root_pid)
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=request.timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            process.kill()
            await process.wait()
            raise self._error(
                EnvironmentErrorCode.EXEC_FAILED,
                "命令执行超时",
                environment_id=environment_id,
                operation="execute",
                retryable=True,
            ) from exc
        exit_code = int(
            process.returncode if process.returncode is not None else -1)
        duration_ms = max(
            0, int((time.monotonic() - started) * 1000))
        termination = command_termination_facts(
            exit_code=exit_code,
            root_pid=root_pid,
            parent_pid=os.getpid(),
            group_id=group_id,
            duration_ms=duration_ms,
            output_bytes=len(stdout) + len(stderr),
            resource_usage={"output_bytes": len(stdout) + len(stderr)},
        )
        result = EnvironmentExecResult(
            exit_code=exit_code,
            stdout=stdout.decode("utf-8", errors="replace"),
            stderr=stderr.decode("utf-8", errors="replace"),
            duration_ms=duration_ms,
            termination=termination,
        )
        updated = self._record_event(
            environment_id,
            "environment.executed",
            {
                "exit_code": result.exit_code,
                "duration_ms": result.duration_ms,
                "termination": dict(result.termination),
            },
        )
        return replace(result, event_cursor=updated.event_cursor)

    async def list_files(
        self,
        environment_id: str,
        path: str = ".",
    ) -> tuple[EnvironmentFileEntry, ...]:
        lease = self._lease(environment_id)
        root = Path(lease.instance.workspace_root).resolve()
        target = self._safe_path(root, path)
        if not target.exists():
            raise self._error(
                EnvironmentErrorCode.FILE_ACCESS_DENIED,
                "路径不存在",
                environment_id=environment_id,
                operation="list_files",
            )
        items = (target,) if target.is_file() else tuple(target.iterdir())
        return tuple(
            EnvironmentFileEntry(
                path=str(item.relative_to(root)),
                kind="file" if item.is_file() else "directory",
                size_bytes=item.stat().st_size if item.is_file() else 0,
                digest=(
                    hashlib.sha256(item.read_bytes()).hexdigest()
                    if item.is_file() else ""),
                modified_at=item.stat().st_mtime,
            )
            for item in sorted(items)
        )

    async def read_file(
        self,
        environment_id: str,
        path: str,
    ) -> EnvironmentFileReadResult:
        lease = self._lease(environment_id)
        root = Path(lease.instance.workspace_root).resolve()
        target = self._safe_path(root, path)
        try:
            content = target.read_text(encoding="utf-8")
        except OSError as exc:
            raise self._error(
                EnvironmentErrorCode.FILE_ACCESS_DENIED,
                str(exc),
                environment_id=environment_id,
                operation="read_file",
            ) from exc
        session = self._record_event(
            environment_id,
            "environment.file_read",
            {"path": str(target.relative_to(root))},
        )
        return EnvironmentFileReadResult(
            path=str(target.relative_to(root)),
            content=content,
            digest=hashlib.sha256(content.encode("utf-8")).hexdigest(),
            event_cursor=session.event_cursor,
        )

    async def write_file(
        self,
        environment_id: str,
        path: str,
        content: str,
        *,
        encoding: str = "utf-8",
    ) -> EnvironmentFileReadResult:
        lease = self._lease(environment_id)
        self._ensure_workspace_write_fence(
            environment_id,
            lease,
            operation="write_file",
        )
        session = await self.inspect(environment_id)
        grant = self._grant(session)
        root = Path(lease.instance.workspace_root).resolve()
        target = self._safe_path(root, path)
        if grant is not None and grant.write_roots:
            roots = [
                Path(item).expanduser().resolve()
                for item in grant.write_roots
            ]
            if not any(
                target == item or target.is_relative_to(item)
                for item in roots
            ):
                raise self._error(
                    EnvironmentErrorCode.GRANT_DENIED,
                    "文件路径超出 Task Capability Grant 可写范围",
                    environment_id=environment_id,
                    operation="write_file",
                )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding=encoding)
        updated = self._record_event(
            environment_id,
            "environment.file_written",
            {"path": str(target.relative_to(root))},
        )
        return EnvironmentFileReadResult(
            path=str(target.relative_to(root)),
            content=content,
            encoding=encoding,
            digest=hashlib.sha256(content.encode("utf-8")).hexdigest(),
            event_cursor=updated.event_cursor,
        )

    async def snapshot(
        self,
        environment_id: str,
        *,
        purpose: str = "",
    ) -> Mapping[str, object]:
        lease = self._lease(environment_id)
        snapshotter = getattr(self.pool, "snapshot", None)
        if not callable(snapshotter):
            raise self._error(
                EnvironmentErrorCode.SNAPSHOT_UNSUPPORTED,
                "当前 Backend 不支持 Snapshot",
                environment_id=environment_id,
                operation="snapshot",
            )
        try:
            snapshot = await snapshotter(
                lease, purpose=purpose, created_by="environment-api")
        except Exception as exc:
            raise self._error(
                EnvironmentErrorCode.SNAPSHOT_UNSUPPORTED,
                str(exc),
                environment_id=environment_id,
                operation="snapshot",
            ) from exc
        self._record_event(
            environment_id,
            "environment.snapshot",
            {"snapshot_id": snapshot.snapshot_id},
        )
        return dict(snapshot.to_dict())

    async def fork(
        self,
        environment_id: str,
        *,
        count: int = 1,
    ) -> tuple[EnvironmentSession, ...]:
        lease = self._lease(environment_id)
        try:
            children = await self.pool.fork(lease, count=count)
        except Exception as exc:
            raise self._error(
                EnvironmentErrorCode.OPERATION_UNSUPPORTED,
                str(exc),
                environment_id=environment_id,
                operation="fork",
            ) from exc
        sessions: list[EnvironmentSession] = []
        raw_template = self._sessions[environment_id].metadata.get(
            "template", {})
        template = dict(raw_template) if isinstance(raw_template, Mapping) else {}
        for child in children:
            session = self._session_from_lease(
                child,
                template,
                self._grant(self._sessions[environment_id]),
            )
            self._leases[session.environment_id] = child
            self._sessions[session.environment_id] = session
            self._events[session.environment_id] = []
            sessions.append(self._record_event(
                session.environment_id,
                "environment.forked",
                {"parent_environment_id": environment_id},
            ))
        return tuple(sessions)

    async def pause(self, environment_id: str) -> EnvironmentSession:
        lease = self._lease(environment_id)
        try:
            paused = await self.pool.pause_environment(
                lease.instance.instance_id)
        except Exception as exc:
            raise self._error(
                EnvironmentErrorCode.OPERATION_UNSUPPORTED,
                str(exc),
                environment_id=environment_id,
                operation="pause",
            ) from exc
        if not paused:
            raise self._error(
                EnvironmentErrorCode.OPERATION_UNSUPPORTED,
                "当前 Backend 不支持 Pause",
                environment_id=environment_id,
                operation="pause",
            )
        return self._update_state(environment_id, "paused", "environment.paused")

    async def resume(self, environment_id: str) -> EnvironmentSession:
        lease = self._lease(environment_id)
        try:
            instance = await self.pool.resume_environment(
                lease.instance.instance_id)
        except Exception as exc:
            raise self._error(
                EnvironmentErrorCode.OPERATION_UNSUPPORTED,
                str(exc),
                environment_id=environment_id,
                operation="resume",
            ) from exc
        self._leases[environment_id] = replace(lease, instance=instance)
        return self._update_state(environment_id, "ready", "environment.resumed")

    async def release(
        self,
        environment_id: str,
        *,
        keep_for_reuse: bool = False,
    ) -> Mapping[str, object]:
        lease = self._lease(environment_id)
        try:
            completion = await self.pool.release(
                lease,
                success=True,
                actor="environment-api",
                keep_for_reuse=keep_for_reuse,
            )
        finally:
            self._release_workspace_lease(lease)
            self._leases.pop(environment_id, None)
            self._record_event(
                environment_id,
                "environment.released",
                {"keep_for_reuse": keep_for_reuse},
            )
        return completion.to_dict()

    def _release_workspace_lease(self, lease: EnvironmentLease) -> None:
        if self.workspace_store is None:
            return
        metadata = dict(lease.metadata)
        workspace_id = str(metadata.get("workspace_id") or "")
        lease_id = str(metadata.get("workspace_lease_id") or "")
        if not workspace_id or not lease_id:
            return
        clear = getattr(self.workspace_store, "clear_lease", None)
        if not callable(clear):
            return
        try:
            clear(
                workspace_id,
                expected_lease_id=lease_id,
                expected_generation=int(str(
                    metadata.get("workspace_generation") or 0)),
                execution_epoch=int(str(
                    metadata.get("execution_epoch") or 0)),
                fence_token=str(metadata.get("fence_token") or ""),
            )
        except Exception:
            return

    def events(
        self,
        environment_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1000,
    ) -> tuple[EnvironmentApiEvent, ...]:
        return tuple(
            item for item in self._events.get(environment_id, ())
            if item.sequence > max(0, int(after_sequence))
        )[:max(1, int(limit))]

    def capacity_snapshot(self) -> Mapping[str, object]:
        counts = getattr(self.pool, "capacity_counts", None)
        values = counts() if callable(counts) else {}
        leased = int(values.get("leased", 0) or 0)
        ready = int(values.get("ready", 0) or 0)
        return {
            **dict(values),
            "resources": [{
                "name": "environments",
                "active": leased,
                "queued": 0,
                "ready": ready,
                "limit": 0,
                "saturation": 0.0,
                "metadata": {},
            }],
        }

    def lifecycle_matrix(
        self,
        environment_id: str,
    ) -> EnvironmentLifecycleMatrix:
        session = self._sessions.get(environment_id)
        if session is None:
            raise self._not_found(environment_id, "lifecycle_matrix")
        manifest_digest = session.isolation_manifest_digest
        operations = session.capabilities.operations
        return EnvironmentLifecycleMatrix(
            backend_manifest_digest=manifest_digest,
            validations=tuple(
                EnvironmentLifecycleValidation(
                    operation=item.value,
                    supported=item in operations,
                    enforced=item in operations,
                )
                for item in EnvironmentApiOperation
            ),
        )

    def close(self) -> None:
        self._leases.clear()
        self._sessions.clear()
        self._events.clear()
        self._idempotency.clear()

    def _session_from_lease(
        self,
        lease: object,
        template: Mapping[str, object],
        grant: object | None,
    ) -> EnvironmentSession:
        metadata = dict(getattr(lease, "metadata", {}))
        conformance = metadata.get("isolation_conformance")
        conformance_map = conformance if isinstance(conformance, Mapping) else {}
        manifest_raw = conformance_map.get("isolation_manifest")
        attestation_raw = conformance_map.get("isolation_attestation")
        isolation_manifest = (
            IsolationBackendManifest.from_mapping(manifest_raw)
            if isinstance(manifest_raw, Mapping) else None
        )
        attestation = (
            IsolationAttestation.from_mapping(attestation_raw)
            if isinstance(attestation_raw, Mapping) else None
        )
        capabilities = EnvironmentCapabilitySet(
            operations=tuple(
                item for item in EnvironmentApiOperation
                if _operation_supported(item, lease, metadata)),
            isolation_manifest=isolation_manifest,
            attestation=attestation,
        )
        instance = getattr(lease, "instance")
        return EnvironmentSession(
            environment_id=instance.instance_id,
            task_id=str(getattr(lease, "task_id", "")),
            template_id=str(template.get("template_id") or ""),
            template_version=str(template.get("version") or ""),
            template_digest=str(template.get("digest") or ""),
            contract_digest=instance.contract_digest,
            state=str(instance.state),
            workspace_id=str(metadata.get("workspace_id") or ""),
            isolation_manifest_digest=(
                isolation_manifest.digest
                if isolation_manifest is not None else ""),
            attestation_digest=(
                attestation.digest if attestation is not None else ""),
            capability_grant_digest=str(
                getattr(grant, "digest", "") or ""),
            expires_at=float(getattr(lease, "expires_at", 0.0) or 0.0),
            capabilities=capabilities,
            metadata={
                "template": dict(template),
                "capability_grant": (
                    grant.to_dict()
                    if hasattr(grant, "to_dict") else {}
                ),
            },
        )

    def _record_event(
        self,
        environment_id: str,
        event_type: str,
        payload: Mapping[str, object],
    ) -> EnvironmentSession:
        values = self._events.setdefault(environment_id, [])
        event = EnvironmentApiEvent(
            sequence=len(values) + 1,
            event_id="",
            environment_id=environment_id,
            event_type=event_type,
            payload=payload,
        )
        values.append(event)
        current = self._sessions[environment_id]
        updated = EnvironmentSession(
            **{
                **{
                    key: getattr(current, key)
                    for key in (
                        "environment_id", "task_id", "template_id",
                        "template_version", "template_digest",
                        "contract_digest", "state", "workspace_id",
                        "isolation_manifest_digest", "attestation_digest",
                        "capability_grant_digest", "expires_at",
                        "capabilities", "metadata",
                    )
                },
                "event_cursor": event.sequence,
            }
        )
        self._sessions[environment_id] = updated
        return updated

    def _update_state(
        self,
        environment_id: str,
        state: str,
        event_type: str,
    ) -> EnvironmentSession:
        current = self._sessions[environment_id]
        self._sessions[environment_id] = EnvironmentSession(
            **{
                **{
                    key: getattr(current, key)
                    for key in (
                        "environment_id", "task_id", "template_id",
                        "template_version", "template_digest",
                        "contract_digest", "workspace_id",
                        "isolation_manifest_digest", "attestation_digest",
                        "capability_grant_digest", "event_cursor",
                        "expires_at", "capabilities", "metadata",
                    )
                },
                "state": state,
            }
        )
        return self._record_event(environment_id, event_type, {"state": state})

    def _lease(self, environment_id: str) -> EnvironmentLease:
        lease = self._leases.get(environment_id)
        if lease is None:
            raise self._not_found(environment_id, "operation")
        return lease

    def _grant(
        self,
        session: EnvironmentSession,
    ) -> TaskCapabilityGrant | None:
        raw = session.metadata.get("capability_grant")
        if isinstance(raw, Mapping):
            try:
                return TaskCapabilityGrant.from_mapping(raw)
            except (TypeError, ValueError):
                return None
        return None

    def _ensure_workspace_write_fence(
        self,
        environment_id: str,
        lease: EnvironmentLease,
        *,
        operation: str,
    ) -> None:
        metadata = dict(lease.metadata)
        workspace_id = str(metadata.get("workspace_id") or "")
        if not workspace_id:
            return
        lease_id = str(metadata.get("workspace_lease_id") or "")
        execution_epoch = int(str(
            metadata.get("execution_epoch") or 0))
        fence_token = str(metadata.get("fence_token") or "")
        allowed = False
        validator = self.workspace_fence_validator
        if callable(validator):
            try:
                allowed = bool(validator(
                    lease.task_id,
                    workspace_id,
                    lease_id,
                    execution_epoch,
                    fence_token,
                ))
            except Exception:
                allowed = False
        elif self.workspace_store is not None:
            validate = getattr(self.workspace_store, "validate_lease", None)
            if callable(validate):
                allowed = bool(validate(
                    workspace_id,
                    task_id=lease.task_id,
                    lease_id=lease_id,
                    execution_epoch=execution_epoch,
                    fence_token=fence_token,
                ))
        if not allowed:
            raise self._error(
                EnvironmentErrorCode.WORKSPACE_FENCE_REJECTED,
                "Workspace Write Fence 已失效，拒绝旧副本写入",
                environment_id=environment_id,
                operation=operation,
            )

    @staticmethod
    def _safe_path(root: Path, path: str) -> Path:
        target = (root / str(path or ".")).resolve()
        if not target.is_relative_to(root):
            raise EnvironmentApiException(EnvironmentApiError(
                code=EnvironmentErrorCode.FILE_ACCESS_DENIED,
                message="路径越出 Environment Workspace",
                operation="file",
            ))
        return target

    @staticmethod
    def _error(
        code: EnvironmentErrorCode,
        message: str,
        *,
        environment_id: str = "",
        operation: str = "",
        retryable: bool = False,
        retry_after_seconds: float = 0.0,
    ) -> EnvironmentApiException:
        return EnvironmentApiException(EnvironmentApiError(
            code=code,
            message=message,
            retryable=retryable,
            retry_after_seconds=retry_after_seconds,
            environment_id=environment_id,
            operation=operation,
        ))

    @classmethod
    def _not_found(
        cls,
        environment_id: str,
        operation: str,
    ) -> EnvironmentApiException:
        return cls._error(
            EnvironmentErrorCode.ENVIRONMENT_NOT_FOUND,
            "Environment 不存在",
            environment_id=environment_id,
            operation=operation,
        )


def _operation_supported(
    operation: EnvironmentApiOperation,
    lease: object,
    metadata: Mapping[str, object],
) -> bool:
    del metadata
    instance = getattr(lease, "instance", None)
    capabilities = getattr(instance, "capabilities", None)
    if operation in {
        EnvironmentApiOperation.EXECUTE,
        EnvironmentApiOperation.READ_FILE,
        EnvironmentApiOperation.WRITE_FILE,
        EnvironmentApiOperation.LIST_FILES,
        EnvironmentApiOperation.EVENTS,
        EnvironmentApiOperation.CAPACITY,
    }:
        return bool(getattr(capabilities, "supports_code_execution", True))
    if operation is EnvironmentApiOperation.SNAPSHOT:
        return bool(getattr(capabilities, "supports_snapshots", False))
    if operation is EnvironmentApiOperation.FORK:
        return bool(getattr(capabilities, "supports_snapshots", False))
    if operation in {
        EnvironmentApiOperation.PAUSE, EnvironmentApiOperation.RESUME,
    }:
        return bool(getattr(capabilities, "supports_process_pause", False))
    return True


__all__ = ["LocalEnvironmentApi"]
