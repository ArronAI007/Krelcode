"""Repeatable isolation conformance suite with machine-readable evidence."""

from __future__ import annotations

import time
import uuid
from typing import Callable, Mapping, Sequence

from ...contracts.isolation import (
    IsolationAttestationCheck,
    IsolationBackendManifest,
    IsolationConformanceResult,
)


DEFAULT_ISOLATION_CASES = (
    "host_filesystem_denied",
    "host_write_denied",
    "cross_workspace_denied",
    "network_policy_enforced",
    "secret_not_persisted",
    "raw_socket_denied",
    "device_access_denied",
    "cleanup_removes_user_state",
)


class IsolationConformanceSuite:
    def __init__(
        self,
        cases: Sequence[str] = DEFAULT_ISOLATION_CASES,
    ) -> None:
        self.cases = tuple(dict.fromkeys(
            str(item).strip() for item in cases if str(item).strip()))

    def run(
        self,
        manifest: IsolationBackendManifest,
        probes: Mapping[
            str,
            Callable[[], bool | Mapping[str, object]],
        ],
        *,
        required_cases: Sequence[str] | None = None,
    ) -> IsolationConformanceResult:
        required = set(
            self.cases if required_cases is None else required_cases)
        checks: list[IsolationAttestationCheck] = []
        for name in self.cases:
            probe = probes.get(name)
            if probe is None:
                checks.append(IsolationAttestationCheck(
                    name=name,
                    passed=name not in required,
                    required=name in required,
                    detail=(
                        "probe not configured"
                        if name in required else "optional case skipped"
                    ),
                ))
                continue
            try:
                result = probe()
                if isinstance(result, Mapping):
                    evidence = result.get("evidence")
                    passed = bool(
                        result.get("passed", result.get("allowed", False)))
                    detail = str(
                        result.get("detail") or result.get("reason") or "")
                    check_evidence = (
                        dict(evidence) if isinstance(evidence, Mapping) else {}
                    )
                else:
                    passed = bool(result)
                    detail = ""
                    check_evidence = {}
            except Exception as exc:
                passed = False
                detail = f"{type(exc).__name__}: {exc}"
                check_evidence = {}
            checks.append(IsolationAttestationCheck(
                name=name,
                passed=passed,
                required=name in required,
                detail=detail,
                evidence=check_evidence,
            ))
        return IsolationConformanceResult(
            suite_id=f"isolation-suite-{uuid.uuid4().hex[:16]}",
            backend_manifest_digest=manifest.digest,
            passed=all(
                item.passed for item in checks if item.required),
            checks=tuple(checks),
            created_at=time.time(),
            metadata={
                "backend": str(getattr(
                    manifest.backend, "value", manifest.backend)),
            },
        )


__all__ = [
    "DEFAULT_ISOLATION_CASES",
    "IsolationConformanceSuite",
]
