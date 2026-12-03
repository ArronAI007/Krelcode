"""High-assurance adapters for externally collected OS side-effect evidence."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Mapping, Optional

from ..contracts.audit import (
    RuntimeSideEffectEvidence,
    RuntimeSideEffectEvidenceSink,
)
from .audit import AuditError, ComplianceAuditor


def runtime_evidence_adapter(
    auditor: ComplianceAuditor,
    *,
    high_assurance: bool = False,
    raw_path: Optional[Path] = None,
) -> "RuntimeSideEffectEvidenceAdapter":
    """Build an opt-in OS evidence sink for fail-closed enterprise use.

    The factory lives here, not on ``ComplianceAuditor``, so the audit chain
    module never imports this adapter back (that edge formed a module cycle).
    """
    return RuntimeSideEffectEvidenceAdapter(
        auditor,
        high_assurance=high_assurance,
        raw_path=raw_path,
    )


class RuntimeSideEffectEvidenceAdapter(RuntimeSideEffectEvidenceSink):
    """Join an OS collector to the enterprise audit chain.

    Krelcode does not install or run an eBPF collector itself. A trusted,
    enterprise-selected collector can submit process, file and network facts
    through this adapter. High-assurance mode requires a fail-closed audit log.
    """

    def __init__(
        self,
        auditor: ComplianceAuditor,
        *,
        high_assurance: bool,
        raw_path: Optional[Path] = None,
    ) -> None:
        if not high_assurance:
            raise AuditError(
                "OS 副作用证据只允许在企业高保障模式显式启用")
        if not auditor.enabled or not auditor.required:
            raise AuditError(
                "OS 副作用证据要求启用并 fail-closed 的合规审计")
        self.auditor = auditor
        self.raw_path = Path(raw_path) if raw_path is not None else None
        self._lock = threading.Lock()

    def record(self, evidence: RuntimeSideEffectEvidence) -> None:
        payload = evidence.to_dict()
        correlation = {
            key: value
            for key, value in (
                ("task_id", evidence.task_id),
                ("run_id", evidence.run_id),
                ("agent_id", evidence.agent_id),
                ("tool_call_id", evidence.tool_call_id),
                ("environment_id", evidence.environment_id),
            )
            if value
        }
        with self._lock:
            if self.raw_path is not None:
                self._append_raw(payload)
            self.auditor.record(
                "runtime_side_effect",
                payload,
                correlation=correlation,
                source_timestamp=evidence.occurred_at,
                observed_at=evidence.observed_at,
            )

    def ingest(self, records: list[Mapping[str, object]]) -> int:
        accepted = 0
        for raw in records:
            self.record(RuntimeSideEffectEvidence.from_dict(raw))
            accepted += 1
        return accepted

    def _append_raw(self, payload: Mapping[str, object]) -> None:
        assert self.raw_path is not None
        self.raw_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(
            self.raw_path,
            os.O_WRONLY | os.O_CREAT | os.O_APPEND,
            0o600,
        )
        try:
            os.chmod(self.raw_path, 0o600)
        except OSError:
            pass
        with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())


__all__ = ["RuntimeSideEffectEvidenceAdapter", "runtime_evidence_adapter"]
