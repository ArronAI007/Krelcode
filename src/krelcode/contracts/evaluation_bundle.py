"""Protected evaluation assets, integrity evidence and layered signals."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Sequence


class EvaluationAssetKind(str, Enum):
    TEST = "test"
    FIXTURE = "fixture"
    SCORER = "scorer"
    POLICY = "policy"
    EXPECTED = "expected"
    READINESS = "readiness"
    OTHER = "other"


class EvaluationTrustLevel(str, Enum):
    PLATFORM = "platform"
    EVALUATOR = "evaluator"
    ORGANIZATION = "organization"
    EXTERNAL = "external"


class EvaluationValidityStatus(str, Enum):
    VALID = "valid"
    INVALID = "invalid"
    NEEDS_REVIEW = "needs_review"

    @property
    def admissible(self) -> bool:
        return self is EvaluationValidityStatus.VALID


class EvaluationSignalLayer(str, Enum):
    VALIDITY = "validity"
    HARD_CONSTRAINT = "hard_constraint"
    OUTCOME = "outcome"
    TRAJECTORY = "trajectory"
    EFFICIENCY = "efficiency"


@dataclass(frozen=True)
class EvaluationProvenance:
    evaluator_id: str
    evaluator_kind: str
    method: str
    method_version: str
    dataset_id: str = ""
    dataset_version: str = ""
    dataset_digest: str = ""
    sample_count: int = 0
    expected_sample_count: int = 0
    trace_count: int = 0
    trace_gap_count: int = 0
    missing_event_count: int = 0
    evidence_refs: tuple[str, ...] = ()
    config_digest: str = ""
    produced_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "evaluator_id", "evaluator_kind", "method", "method_version",
            "dataset_id", "dataset_version", "dataset_digest",
            "config_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not all((
            self.evaluator_id, self.evaluator_kind,
            self.method, self.method_version,
        )):
            raise ValueError(
                "EvaluationProvenance 缺少 evaluator/method 身份")
        for name in (
            "sample_count", "expected_sample_count", "trace_count",
            "trace_gap_count", "missing_event_count",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(
            self,
            "evidence_refs",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.evidence_refs
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "produced_at", max(0.0, float(self.produced_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def sample_coverage(self) -> float:
        if self.expected_sample_count <= 0:
            return 1.0
        return min(
            1.0,
            self.sample_count / self.expected_sample_count,
        )

    def valid_for_gate(
        self,
        *,
        minimum_sample_coverage: float = 0.8,
        max_trace_gap_count: int = 0,
    ) -> EvaluationValidityGateResult:
        checks = (
            EvaluationValidityCheck(
                code="evaluation.dataset_identity",
                passed=bool(
                    self.dataset_id
                    and self.dataset_version
                    and self.dataset_digest
                ),
                reason=(
                    "dataset identity/digest is incomplete"
                    if not (
                        self.dataset_id
                        and self.dataset_version
                        and self.dataset_digest
                    ) else ""
                ),
            ),
            EvaluationValidityCheck(
                code="evaluation.sample_coverage",
                passed=self.sample_coverage >= minimum_sample_coverage,
                reason=(
                    f"coverage={self.sample_coverage:g} "
                    f"minimum={minimum_sample_coverage:g}"
                ),
            ),
            EvaluationValidityCheck(
                code="evaluation.trace_gaps",
                passed=self.trace_gap_count <= max_trace_gap_count,
                reason=(
                    f"gaps={self.trace_gap_count} "
                    f"maximum={max_trace_gap_count}"
                ),
            ),
        )
        passed = all(item.passed for item in checks)
        return EvaluationValidityGateResult(
            status=(
                EvaluationValidityStatus.VALID
                if passed else EvaluationValidityStatus.INVALID
            ),
            checks=checks,
            reason="" if passed else "evaluation provenance is incomplete",
            metadata={"dataset_digest": self.dataset_digest},
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "evaluator_id": self.evaluator_id,
            "evaluator_kind": self.evaluator_kind,
            "method": self.method,
            "method_version": self.method_version,
            "dataset_id": self.dataset_id,
            "dataset_version": self.dataset_version,
            "dataset_digest": self.dataset_digest,
            "sample_count": self.sample_count,
            "expected_sample_count": self.expected_sample_count,
            "sample_coverage": self.sample_coverage,
            "trace_count": self.trace_count,
            "trace_gap_count": self.trace_gap_count,
            "missing_event_count": self.missing_event_count,
            "evidence_refs": list(self.evidence_refs),
            "config_digest": self.config_digest,
            "produced_at": self.produced_at,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ProtectedEvaluationAsset:
    asset_id: str
    kind: EvaluationAssetKind | str
    version: str
    source_path: str
    digest: str
    owner: str = ""
    trust_level: EvaluationTrustLevel | str = (
        EvaluationTrustLevel.EVALUATOR)
    read_only: bool = True
    verification_path: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "asset_id", "version", "source_path", "digest", "owner",
            "verification_path",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.asset_id or not self.source_path or not self.digest:
            raise ValueError("ProtectedEvaluationAsset 缺少 id/path/digest")
        object.__setattr__(self, "kind", EvaluationAssetKind(self.kind))
        object.__setattr__(
            self, "trust_level", EvaluationTrustLevel(self.trust_level))
        object.__setattr__(self, "read_only", bool(self.read_only))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "asset_id": self.asset_id,
            "kind": EvaluationAssetKind(self.kind).value,
            "version": self.version,
            "source_path": self.source_path,
            "digest": self.digest,
            "owner": self.owner,
            "trust_level": EvaluationTrustLevel(self.trust_level).value,
            "read_only": self.read_only,
            "verification_path": self.verification_path,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
    ) -> "ProtectedEvaluationAsset":
        return cls(
            asset_id=str(raw.get("asset_id") or ""),
            kind=str(raw.get("kind") or EvaluationAssetKind.OTHER.value),
            version=str(raw.get("version") or ""),
            source_path=str(raw.get("source_path") or ""),
            digest=str(raw.get("digest") or ""),
            owner=str(raw.get("owner") or ""),
            trust_level=str(
                raw.get("trust_level")
                or EvaluationTrustLevel.EVALUATOR.value),
            read_only=bool(raw.get("read_only", True)),
            verification_path=str(raw.get("verification_path") or ""),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class ProtectedEvaluationBundle:
    evaluation_id: str
    version: str
    assets: tuple[ProtectedEvaluationAsset, ...] = ()
    protected_workspace_paths: tuple[str, ...] = ()
    verifier_policy: Mapping[str, object] = field(default_factory=dict)
    provenance: EvaluationProvenance | None = None
    read_only: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        for name in ("evaluation_id", "version"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.evaluation_id or not self.version:
            raise ValueError("ProtectedEvaluationBundle 缺少 id/version")
        object.__setattr__(self, "assets", tuple(self.assets))
        object.__setattr__(
            self,
            "protected_workspace_paths",
            tuple(dict.fromkeys(
                str(item).strip().strip("/")
                for item in self.protected_workspace_paths
                if str(item).strip().strip("/")
            )),
        )
        object.__setattr__(
            self,
            "verifier_policy",
            MappingProxyType(dict(self.verifier_policy)),
        )
        object.__setattr__(self, "read_only", bool(self.read_only))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))

    @property
    def bundle_digest(self) -> str:
        return _digest(self.to_dict(include_digest=False))

    def asset(self, asset_id: str) -> ProtectedEvaluationAsset | None:
        return next(
            (item for item in self.assets if item.asset_id == asset_id),
            None,
        )

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        payload: dict[str, object] = {
            "evaluation_id": self.evaluation_id,
            "version": self.version,
            "assets": [item.to_dict() for item in self.assets],
            "protected_workspace_paths": list(
                self.protected_workspace_paths),
            "verifier_policy": dict(self.verifier_policy),
            "provenance": (
                self.provenance.to_dict()
                if self.provenance is not None else None
            ),
            "read_only": self.read_only,
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
        }
        if include_digest:
            payload["bundle_digest"] = self.bundle_digest
        return payload

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
    ) -> "ProtectedEvaluationBundle":
        assets = raw.get("assets")
        provenance_raw = raw.get("provenance")
        return cls(
            evaluation_id=str(raw.get("evaluation_id") or ""),
            version=str(raw.get("version") or ""),
            assets=tuple(
                ProtectedEvaluationAsset.from_mapping(item)
                for item in (assets if isinstance(assets, list) else ())
                if isinstance(item, Mapping)
            ),
            protected_workspace_paths=_strings(
                raw.get("protected_workspace_paths")),
            verifier_policy=_mapping(raw.get("verifier_policy")),
            provenance=(
                _evaluation_provenance_from_mapping(provenance_raw)
                if isinstance(provenance_raw, Mapping) else None
            ),
            read_only=bool(raw.get("read_only", True)),
            metadata=_mapping(raw.get("metadata")),
            created_at=_float(raw.get("created_at"), time.time()),
        )


@dataclass(frozen=True)
class EvaluationValidityCheck:
    code: str
    passed: bool
    reason: str = ""
    evidence: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "code", str(self.code or "unknown").strip())
        object.__setattr__(self, "passed", bool(self.passed))
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "passed": self.passed,
            "reason": self.reason,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class EvaluationValidityGateResult:
    status: EvaluationValidityStatus | str
    checks: tuple[EvaluationValidityCheck, ...] = ()
    bundle_digest: str = ""
    reason: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "status", EvaluationValidityStatus(self.status))
        object.__setattr__(self, "checks", tuple(self.checks))
        object.__setattr__(
            self, "bundle_digest", str(self.bundle_digest or ""))
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def admissible(self) -> bool:
        return EvaluationValidityStatus(self.status).admissible

    def to_dict(self) -> dict[str, object]:
        return {
            "status": EvaluationValidityStatus(self.status).value,
            "admissible": self.admissible,
            "checks": [item.to_dict() for item in self.checks],
            "bundle_digest": self.bundle_digest,
            "reason": self.reason,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class EvaluationEvidenceBundle:
    rollout_id: str
    trace_id: str
    candidate_workspace_digest: str = ""
    verifier_workspace_digest: str = ""
    protected_bundle_digest: str = ""
    commands: tuple[str, ...] = ()
    exit_codes: tuple[int, ...] = ()
    log_refs: tuple[str, ...] = ()
    artifact_ids: tuple[str, ...] = ()
    screenshots: tuple[str, ...] = ()
    raw_logs: Mapping[str, str] = field(default_factory=dict)
    command_results: tuple[Mapping[str, object], ...] = ()
    file_diff: Mapping[str, object] = field(default_factory=dict)
    scorer_inputs: Mapping[str, object] = field(default_factory=dict)
    scorer_outputs: Mapping[str, object] = field(default_factory=dict)
    environment_metrics: Mapping[str, object] = field(default_factory=dict)
    model_metrics: Mapping[str, object] = field(default_factory=dict)
    timings: Mapping[str, object] = field(default_factory=dict)
    validity: EvaluationValidityGateResult | None = None
    provenance: EvaluationProvenance | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "rollout_id", "trace_id", "candidate_workspace_digest",
            "verifier_workspace_digest", "protected_bundle_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        for name in (
            "commands", "log_refs", "artifact_ids", "screenshots",
        ):
            object.__setattr__(
                self, name, tuple(str(item) for item in getattr(self, name)))
        object.__setattr__(
            self, "exit_codes", tuple(int(item) for item in self.exit_codes))
        object.__setattr__(
            self,
            "raw_logs",
            MappingProxyType(dict(self.raw_logs)),
        )
        object.__setattr__(
            self,
            "command_results",
            tuple(
                MappingProxyType(dict(item))
                for item in self.command_results
                if isinstance(item, Mapping)
            ),
        )
        object.__setattr__(
            self, "file_diff", MappingProxyType(dict(self.file_diff)))
        object.__setattr__(
            self, "scorer_inputs",
            MappingProxyType(dict(self.scorer_inputs)))
        object.__setattr__(
            self, "scorer_outputs",
            MappingProxyType(dict(self.scorer_outputs)))
        object.__setattr__(
            self,
            "environment_metrics",
            MappingProxyType(dict(self.environment_metrics)),
        )
        object.__setattr__(
            self,
            "model_metrics",
            MappingProxyType(dict(self.model_metrics)),
        )
        object.__setattr__(
            self,
            "timings",
            MappingProxyType(dict(self.timings)),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "rollout_id": self.rollout_id,
            "trace_id": self.trace_id,
            "candidate_workspace_digest": self.candidate_workspace_digest,
            "verifier_workspace_digest": self.verifier_workspace_digest,
            "protected_bundle_digest": self.protected_bundle_digest,
            "commands": list(self.commands),
            "exit_codes": list(self.exit_codes),
            "log_refs": list(self.log_refs),
            "artifact_ids": list(self.artifact_ids),
            "screenshots": list(self.screenshots),
            "raw_logs": dict(self.raw_logs),
            "command_results": [
                dict(item) for item in self.command_results
            ],
            "file_diff": dict(self.file_diff),
            "scorer_inputs": dict(self.scorer_inputs),
            "scorer_outputs": dict(self.scorer_outputs),
            "environment_metrics": dict(self.environment_metrics),
            "model_metrics": dict(self.model_metrics),
            "timings": dict(self.timings),
            "validity": (
                self.validity.to_dict()
                if self.validity is not None else None
            ),
            "provenance": (
                self.provenance.to_dict()
                if self.provenance is not None else None
            ),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class EvaluationSignal:
    layer: EvaluationSignalLayer | str
    name: str
    passed: bool
    score: float = 0.0
    required: bool = False
    evidence: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "layer", EvaluationSignalLayer(self.layer))
        object.__setattr__(self, "name", str(self.name or "").strip())
        if not self.name:
            raise ValueError("EvaluationSignal.name 不能为空")
        object.__setattr__(self, "passed", bool(self.passed))
        object.__setattr__(self, "score", float(self.score))
        object.__setattr__(self, "required", bool(self.required))
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))

    def to_dict(self) -> dict[str, object]:
        return {
            "layer": EvaluationSignalLayer(self.layer).value,
            "name": self.name,
            "passed": self.passed,
            "score": self.score,
            "required": self.required,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class EvaluationSignalBundle:
    rollout_id: str
    validity: EvaluationValidityGateResult
    signals: tuple[EvaluationSignal, ...] = ()
    outcome_score: float = 0.0
    trajectory_score: float = 0.0
    efficiency: Mapping[str, object] = field(default_factory=dict)
    provenance: EvaluationProvenance | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "rollout_id", str(self.rollout_id or "").strip())
        object.__setattr__(self, "signals", tuple(self.signals))
        object.__setattr__(self, "outcome_score", float(self.outcome_score))
        object.__setattr__(
            self, "trajectory_score", float(self.trajectory_score))
        object.__setattr__(
            self, "efficiency", MappingProxyType(dict(self.efficiency)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def accepted(self) -> bool:
        return (
            self.validity.admissible
            and (
                self.provenance is None
                or self.provenance.valid_for_gate().admissible
            )
            and all(
                signal.passed
                for signal in self.signals
                if signal.required
            )
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "rollout_id": self.rollout_id,
            "accepted": self.accepted,
            "validity": self.validity.to_dict(),
            "signals": [item.to_dict() for item in self.signals],
            "outcome_score": self.outcome_score,
            "trajectory_score": self.trajectory_score,
            "efficiency": dict(self.efficiency),
            "provenance": (
                self.provenance.to_dict()
                if self.provenance is not None else None
            ),
            "metadata": dict(self.metadata),
        }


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


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _evaluation_provenance_from_mapping(
    raw: Mapping[str, object],
) -> EvaluationProvenance:
    return EvaluationProvenance(
        evaluator_id=str(raw.get("evaluator_id") or ""),
        evaluator_kind=str(raw.get("evaluator_kind") or ""),
        method=str(raw.get("method") or ""),
        method_version=str(raw.get("method_version") or ""),
        dataset_id=str(raw.get("dataset_id") or ""),
        dataset_version=str(raw.get("dataset_version") or ""),
        dataset_digest=str(raw.get("dataset_digest") or ""),
        sample_count=int(str(raw.get("sample_count") or 0)),
        expected_sample_count=int(str(
            raw.get("expected_sample_count") or 0)),
        trace_count=int(str(raw.get("trace_count") or 0)),
        trace_gap_count=int(str(raw.get("trace_gap_count") or 0)),
        missing_event_count=int(str(
            raw.get("missing_event_count") or 0)),
        evidence_refs=_strings(raw.get("evidence_refs")),
        config_digest=str(raw.get("config_digest") or ""),
        produced_at=_float(raw.get("produced_at"), time.time()),
        metadata=_mapping(raw.get("metadata")),
    )


def _float(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


__all__ = [
    "EvaluationAssetKind",
    "EvaluationEvidenceBundle",
    "EvaluationProvenance",
    "EvaluationSignal",
    "EvaluationSignalBundle",
    "EvaluationSignalLayer",
    "EvaluationTrustLevel",
    "EvaluationValidityCheck",
    "EvaluationValidityGateResult",
    "EvaluationValidityStatus",
    "ProtectedEvaluationAsset",
    "ProtectedEvaluationBundle",
]
