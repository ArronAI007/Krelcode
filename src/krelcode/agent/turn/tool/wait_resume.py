"""Resume probes for suspended tasks and environments."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Awaitable, Callable, Mapping, Sequence

from ....contracts.environment_runtime import EnvironmentLease
from ....contracts.waiting import (
    WaitRecord,
    WaitExecutionStrategy,
    WaitResumeCheck,
    WaitResumeProbeResult,
)
from krelcode.contracts.workspace_lifecycle import WorkspaceContinuation
from ....contracts.workspace import WorkspaceManifest

ResumeProbe = Callable[
    [WaitRecord, EnvironmentLease, WorkspaceContinuation | None],
    bool | Mapping[str, object] | Awaitable[bool | Mapping[str, object]],
]


class WaitResumeVerifier:
    def __init__(
        self,
        *,
        probes: Mapping[str, ResumeProbe] | None = None,
        required_probes: Sequence[str] = (),
    ) -> None:
        self.probes = dict(probes or {})
        self.required_probes = tuple(dict.fromkeys(
            str(item).strip()
            for item in required_probes
            if str(item).strip()
        ))

    async def verify(
        self,
        record: WaitRecord,
        lease: EnvironmentLease,
        continuation: WorkspaceContinuation | None = None,
    ) -> WaitResumeProbeResult:
        checks: list[WaitResumeCheck] = []
        checks.append(WaitResumeCheck(
            name="environment.ready",
            passed=str(lease.instance.state) in {"ready", "running"},
            detail=f"state={lease.instance.state}",
        ))
        checks.append(WaitResumeCheck(
            name="workspace.readable",
            passed=Path(lease.instance.workspace_root).is_dir(),
            detail=lease.instance.workspace_root,
        ))
        if lease.contract.workspace.enabled:
            manifest_path = (
                Path(lease.instance.workspace_root)
                / lease.contract.workspace.manifest_filename
            )
            manifest_ok = True
            detail = str(manifest_path)
            if lease.contract.workspace.require_manifest:
                try:
                    raw = json.loads(manifest_path.read_text(
                        encoding="utf-8"))
                    manifest = WorkspaceManifest.from_dict(raw)
                    manifest_ok = (
                        (not manifest.task_id
                         or manifest.task_id == record.task_id)
                        and (
                            not manifest.session_id
                            or manifest.session_id == record.session_id
                        )
                    )
                except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
                    manifest_ok = False
                    detail = f"{type(exc).__name__}: {exc}"
            checks.append(WaitResumeCheck(
                name="workspace.manifest",
                passed=manifest_ok,
                detail=detail,
            ))
        if record.environment_snapshot_id:
            snapshot_path = str(
                record.environment_evidence.get("snapshot_path") or "")
            checks.append(WaitResumeCheck(
                name="snapshot.readable",
                passed=(
                    not snapshot_path
                    or Path(snapshot_path).is_dir()
                ),
                detail=snapshot_path or "snapshot restored by backend",
                metadata={
                    "snapshot_id": record.environment_snapshot_id,
                    "snapshot_digest": (
                        record.environment_snapshot_digest),
                },
            ))
        unknown_effects = _strings(
            record.metadata.get("unconfirmed_side_effects"))
        checks.append(WaitResumeCheck(
            name="side_effects.confirmed",
            passed=not unknown_effects,
            detail=", ".join(unknown_effects),
        ))
        required = set(self.required_probes)
        required.update(_strings(record.metadata.get("required_resume_probes")))
        if continuation is not None:
            if continuation.dependency_layer_id:
                required.add("dependency_layer")
            if continuation.service_refs:
                required.add("service_resume")
        if _strings(record.metadata.get("required_ports")):
            required.add("port_resume")
        if bool(record.metadata.get("external_connections_required")):
            required.add("external_connection")
        if bool(
            lease.metadata.get("requires_credential_rebind")
            or record.metadata.get("requires_credential_rebind")
        ):
            required.add("credential_rebind")
        for name in sorted(required):
            probe = self.probes.get(name)
            if probe is None:
                checks.append(WaitResumeCheck(
                    name=name,
                    passed=False,
                    detail="required resume probe is not configured",
                ))
                continue
            try:
                result = probe(record, lease, continuation)
                if inspect.isawaitable(result):
                    result = await result
                passed, detail, evidence = _probe_result(result)
            except Exception as exc:
                checks.append(WaitResumeCheck(
                    name=name,
                    passed=False,
                    detail=f"{type(exc).__name__}: {exc}",
                ))
                continue
            checks.append(WaitResumeCheck(
                name=name,
                passed=passed,
                detail=detail,
                metadata=evidence,
            ))
        allowed = all(
            item.passed for item in checks if item.required)
        return WaitResumeProbeResult(
            allowed=allowed,
            checks=tuple(checks),
            metadata={
                "task_id": record.task_id,
                "strategy": WaitExecutionStrategy(record.strategy).value,
            },
        )


def _probe_result(
    value: bool | Mapping[str, object],
) -> tuple[bool, str, dict[str, object]]:
    if isinstance(value, Mapping):
        evidence = value.get("evidence")
        return (
            bool(value.get("passed", value.get("allowed", False))),
            str(value.get("detail") or value.get("reason") or ""),
            dict(evidence) if isinstance(evidence, Mapping) else {},
        )
    return bool(value), "", {}


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, Sequence) and not isinstance(
        value, (bytes, bytearray)
    ):
        values = value
    else:
        values = ()
    return tuple(dict.fromkeys(
        text for item in values if (text := str(item).strip())))


__all__ = ["ResumeProbe", "WaitResumeVerifier"]
