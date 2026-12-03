"""Small helpers shared by the behavior trial runner and its mixin."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
from typing import Sequence
from ..core.errors import ConfigError, LLMError, LLMHTTPError
from ..core.redact import SecretRedactor
from ..contracts.evaluation_bundle import EvaluationEvidenceBundle, EvaluationValidityGateResult, EvaluationValidityStatus, ProtectedEvaluationBundle
from ..contracts.rollout import FailureAttribution, RolloutEnvironmentInfo, RolloutFailureInfo, RolloutFailureStage, RolloutStatus, RolloutTimings
from ..safety.sandbox import SandboxError
from .behavior_models import BehaviorCase, BehaviorErrorKind, BehaviorTrialResult
from .protected_evaluation import VerificationCommand
from .scorers import ScorerRegistry


def _implementation_hash(
    cases: Sequence[BehaviorCase],
    *,
    evaluation_bundle: ProtectedEvaluationBundle | None,
    scorer_registry: ScorerRegistry | None,
    verification_commands: Sequence[VerificationCommand],
    evaluation_policy_digest: str,
) -> str:
    payload = {
        "cases": [
            {
                "case": case.as_dict(),
                "seed": _callable_digest(case.seed),
                "execute": _callable_digest(case.execute),
                "evaluate": _callable_digest(case.evaluate),
            }
            for case in cases
        ],
        "evaluation_bundle_digest": (
            evaluation_bundle.bundle_digest
            if evaluation_bundle is not None else ""),
        "scorer_registry_hash": (
            scorer_registry.registry_hash
            if scorer_registry is not None else ""),
        "verification_commands": [
            item.rendered for item in verification_commands
        ],
        "evaluation_policy_digest": evaluation_policy_digest,
    }
    return hashlib.sha256(json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


def _callable_digest(value: object) -> str:
    try:
        source = inspect.getsource(value) if callable(value) else ""
    except (OSError, TypeError):
        source = ""
    if not source:
        return hashlib.sha256(
            f"{type(value).__module__}.{type(value).__qualname__}".encode(
                "utf-8")
        ).hexdigest()
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def _merge_validity(
    left: EvaluationValidityGateResult,
    right: EvaluationValidityGateResult,
) -> EvaluationValidityGateResult:
    checks = (*left.checks, *right.checks)
    passed = all(item.passed for item in checks)
    return EvaluationValidityGateResult(
        status=(
            EvaluationValidityStatus.VALID
            if passed else EvaluationValidityStatus.INVALID
        ),
        checks=checks,
        bundle_digest=left.bundle_digest or right.bundle_digest,
        reason=(
            "" if passed
            else right.reason or left.reason or "evaluation invalid"
        ),
        metadata={
            **dict(left.metadata),
            **dict(right.metadata),
        },
    )


def _safe_error(
    error: BaseException,
    redactor: SecretRedactor | None = None,
) -> str:
    """Keep diagnostics useful without copying provider response bodies."""
    if isinstance(error, LLMHTTPError):
        provider = f"[{error.provider}] " if error.provider else ""
        return f"LLMHTTPError: {provider}HTTP {error.status}"
    message = " ".join(str(error).split())
    message = (redactor or SecretRedactor()).redact(message)
    limit = 500 if isinstance(error, ConfigError) else 240
    return f"{type(error).__name__}: {message[:limit]}"


def _error_kind(error: BaseException) -> str:
    error_name = type(error).__name__.lower()
    if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
        return BehaviorErrorKind.TIMEOUT.value
    if isinstance(error, LLMError):
        return BehaviorErrorKind.PROVIDER.value
    if "environment" in error_name:
        return BehaviorErrorKind.ENVIRONMENT.value
    if isinstance(error, SandboxError):
        return BehaviorErrorKind.ENVIRONMENT.value
    if isinstance(error, ConfigError):
        return BehaviorErrorKind.CONFIGURATION.value
    if isinstance(error, RuntimeError) and "readiness" in str(error).lower():
        return BehaviorErrorKind.READINESS.value
    if isinstance(error, RuntimeError) and "external state" in str(
        error).lower():
        return BehaviorErrorKind.ENVIRONMENT.value
    return BehaviorErrorKind.INTERNAL.value


def _failure_result(
    *,
    case_id: str,
    trial: int,
    rollout_id: str,
    error: BaseException,
    error_kind: str,
    queue_wait_ms: int = 0,
    acquire_ms: int = 0,
    readiness_ms: int = 0,
    total_ms: int = 0,
    environment: RolloutEnvironmentInfo | None = None,
    redactor: SecretRedactor | None = None,
) -> BehaviorTrialResult:
    status, attribution = _status_for_error(error_kind)
    failure_info = _failure_info(error_kind, error)
    evidence = EvaluationEvidenceBundle(
        rollout_id=rollout_id,
        trace_id=rollout_id,
        metadata={
            "failure_info": failure_info.to_dict(),
            "error_kind": error_kind,
        },
    )
    return BehaviorTrialResult(
        case_id=case_id,
        trial=trial,
        passed=False,
        checks=(),
        duration_ms=total_ms,
        error=_safe_error(error, redactor),
        error_kind=error_kind,
        status=status,
        failure_attribution=attribution,
        rollout_id=rollout_id,
        trace_id=rollout_id,
        environment=environment,
        failure_info=failure_info,
        evaluation_evidence=evidence.to_dict(),
        timings=RolloutTimings(
            queue_wait_ms=queue_wait_ms,
            acquire_ms=acquire_ms,
            readiness_ms=readiness_ms,
            total_ms=total_ms,
        ),
    )


def _failure_info(
    error_kind: str,
    error: BaseException,
) -> RolloutFailureInfo:
    stage = (
        RolloutFailureStage.PROVIDER
        if error_kind == BehaviorErrorKind.PROVIDER.value
        else RolloutFailureStage.READINESS
        if error_kind == BehaviorErrorKind.READINESS.value
        else RolloutFailureStage.ENVIRONMENT_ACQUIRE
        if error_kind in {
            BehaviorErrorKind.ENVIRONMENT.value,
            BehaviorErrorKind.SANDBOX.value,
        }
        else RolloutFailureStage.VERIFIER_EXECUTION
        if error_kind == BehaviorErrorKind.EVALUATOR.value
        else RolloutFailureStage.UNKNOWN
    )
    return RolloutFailureInfo(
        stage=stage,
        category=error_kind,
        evidence_ref=f"error:{type(error).__name__}",
        retryable=error_kind in {
            BehaviorErrorKind.PROVIDER.value,
            BehaviorErrorKind.TIMEOUT.value,
        },
        infrastructure_related=stage in {
            RolloutFailureStage.ENVIRONMENT_ACQUIRE,
            RolloutFailureStage.SNAPSHOT_RESTORE,
            RolloutFailureStage.READINESS,
            RolloutFailureStage.PROVIDER,
        },
        evaluation_asset_related=stage in {
            RolloutFailureStage.VERIFIER_SETUP,
            RolloutFailureStage.VERIFIER_EXECUTION,
            RolloutFailureStage.SCORING,
        },
        detail={"message": _safe_error(error)},
    )


def _status_for_error(
    error_kind: str,
) -> tuple[RolloutStatus, FailureAttribution]:
    if error_kind == BehaviorErrorKind.PROVIDER.value:
        return RolloutStatus.PROVIDER_FAILED, FailureAttribution.PROVIDER
    if error_kind in {
        BehaviorErrorKind.ENVIRONMENT.value,
        BehaviorErrorKind.READINESS.value,
        BehaviorErrorKind.SANDBOX.value,
    }:
        return (
            RolloutStatus.ENVIRONMENT_FAILED,
            FailureAttribution.ENVIRONMENT,
        )
    if error_kind in {
        BehaviorErrorKind.CONFIGURATION.value,
        BehaviorErrorKind.EVALUATOR.value,
    }:
        return (
            RolloutStatus.EVALUATOR_FAILED,
            FailureAttribution.EVALUATOR,
        )
    if error_kind == BehaviorErrorKind.TIMEOUT.value:
        return RolloutStatus.TIMED_OUT, FailureAttribution.UNKNOWN
    return RolloutStatus.AGENT_FAILED, FailureAttribution.AGENT
