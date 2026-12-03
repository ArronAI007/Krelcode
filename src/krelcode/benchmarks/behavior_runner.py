"""Live-model benchmark runner over the production Krelcode agent loop."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import platform
import sys
import tempfile
import time
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, Mapping, Sequence

from .. import __version__
from ..agent.prompts import PromptProfileResolution, resolve_prompt_profile
from ..core.errors import ConfigError, LLMError, LLMHTTPError
from ..core.redact import SecretRedactor
from ..contracts.evaluation_control import EvaluationRunManifest
from ..contracts.environment import EnvironmentSnapshotRef
from ..contracts.environment_models import EnvironmentContract
from ..contracts.environment_runtime import EnvironmentLoadProfile
from ..contracts.environment_reset import (
    ExternalStateResetPolicy,
    ExternalStateResetPort,
    ExternalStateResetResult,
)
from ..contracts.environment_reuse import EnvironmentReuseTicket
from ..contracts.environment_template import EnvironmentTemplateManifest
from ..contracts.evaluation_bundle import (
    EvaluationEvidenceBundle,
    EvaluationValidityCheck,
    EvaluationValidityGateResult,
    EvaluationValidityStatus,
    ProtectedEvaluationBundle,
)
from ..llm.base import LLMProvider
from ..contracts.rollout import (
    EvaluationEnvironmentPoolPort,
    FailureAttribution,
    RolloutEnvironmentInfo,
    RolloutFailureInfo,
    RolloutFailureStage,
    RolloutStatus,
    RolloutTimings,
)
from ..safety.sandbox import SandboxError
from .behavior_cases import BEHAVIOR_CASES
from .behavior_helpers import _check, _elapsed_ms
from .behavior_models import (
    BEHAVIOR_BENCHMARK_SCHEMA_VERSION,
    BehaviorCase,
    BehaviorErrorKind,
    BehaviorMetric,
    BehaviorReport,
    BehaviorTrialResult,
)
from .behavior_session import BehaviorSession
from .coding_simulation import CodingFaultController
from ..agent.prompt.prompt_parity import PROMPT_PARITY_CONTRACT
from .suite import BENCHMARK_SUITES
from .protected_evaluation import (
    LocalIndependentVerifier,
    VerificationCommand,
    build_evaluation_signal_bundle,
    protected_asset_digest,
    verify_protected_bundle,
    verify_workspace_paths,
    workspace_path_digests,
)
from .scorers import ScorerRegistry

ReadinessProbe = Callable[
    [Path],
    Mapping[str, object] | bool | Awaitable[Mapping[str, object] | bool],
]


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


class BehaviorBenchmarkRunner:
    """Run live scenarios against a caller-supplied provider factory."""

    def __init__(
        self,
        provider_factory: Callable[[], LLMProvider],
        cases: Sequence[BehaviorCase] = (),
        *,
        trials: int = 1,
        max_steps: int = 14,
        context_max_tokens: int = 30_000,
        sandbox_backend: str = "auto",
        trial_timeout_seconds: float = 300.0,
        provider_name: str = "",
        model_name: str = "",
        prompt_resolution: PromptProfileResolution | None = None,
        provider_profile: Mapping[str, object] | None = None,
        suite_name: str = "custom",
        shard: str = "",
        evaluation_manifest: EvaluationRunManifest | None = None,
        max_concurrency: int = 4,
        environment_pool: EvaluationEnvironmentPoolPort | None = None,
        environment_contract: EnvironmentContract | None = None,
        environment_template: EnvironmentTemplateManifest | None = None,
        evaluation_snapshot: EnvironmentSnapshotRef | None = None,
        environment_template_id: str = "",
        environment_workspace_id: str = "",
        keep_environment_for_reuse: bool = False,
        readiness_probe: ReadinessProbe | None = None,
        external_state_reset: ExternalStateResetPort | None = None,
        external_state_policies: Sequence[ExternalStateResetPolicy] = (),
        evaluation_bundle: ProtectedEvaluationBundle | None = None,
        evaluation_bundle_root: Path | None = None,
        verification_commands: Sequence[VerificationCommand] = (),
        independent_verifier: LocalIndependentVerifier | None = None,
        scorer_registry: ScorerRegistry | None = None,
        evaluation_policy_digest: str = "",
        experiment_arm: str = "",
        ablation_dimension: str = "",
        paired_case_id: str = "",
        reuse_ticket_provider: Callable[
            [str, str], EnvironmentReuseTicket
        ] | None = None,
    ) -> None:
        self.provider_factory = provider_factory
        self.cases = tuple(cases or BEHAVIOR_CASES)
        self.trials = max(1, min(int(trials), 50))
        self.max_steps = max(1, int(max_steps))
        self.context_max_tokens = max(4_000, int(context_max_tokens))
        self.sandbox_backend = sandbox_backend
        self.trial_timeout_seconds = max(0.01, float(trial_timeout_seconds))
        self.provider_name = provider_name
        self.model_name = model_name
        self.prompt_resolution = prompt_resolution
        self.provider_profile = dict(provider_profile or {})
        self.suite_name = str(suite_name or "custom")
        self.shard = str(shard or "")
        self.evaluation_manifest = evaluation_manifest
        self.max_concurrency = max(1, min(int(max_concurrency), 64))
        if (
            environment_template is not None
            and environment_contract is not None
            and environment_template.contract.digest
            != environment_contract.digest
        ):
            raise ValueError(
                "environment_template Contract 与 environment_contract 不一致")
        if environment_template is not None:
            environment_contract = environment_template.contract
        self.environment_pool = environment_pool
        self.environment_contract = environment_contract
        self.environment_template = environment_template
        self.evaluation_snapshot = evaluation_snapshot
        self.environment_template_id = str(
            environment_template_id
            or (
                environment_template.template_id
                if environment_template is not None else ""
            )
        ).strip()
        self.environment_template_version = (
            environment_template.version
            if environment_template is not None else "")
        self.environment_template_digest = (
            environment_template.digest
            if environment_template is not None else "")
        self.environment_workspace_id = str(
            environment_workspace_id or "").strip()
        self.keep_environment_for_reuse = bool(keep_environment_for_reuse)
        self.readiness_probe = readiness_probe
        self.external_state_reset = external_state_reset
        self.external_state_policies = tuple(external_state_policies)
        if self.external_state_policies and external_state_reset is None:
            raise ValueError(
                "配置 external_state_policies 时必须提供 external_state_reset")
        if environment_pool is not None and environment_contract is None:
            raise ValueError(
                "配置 environment_pool 时必须提供 environment_contract")
        if reuse_ticket_provider is not None and (
            environment_pool is None or environment_template is None
        ):
            raise ValueError(
                "复用 Ticket 需要 environment_pool 与 environment_template")
        self.evaluation_bundle = evaluation_bundle
        self.evaluation_bundle_root = (
            Path(evaluation_bundle_root).resolve()
            if evaluation_bundle_root is not None else None
        )
        self.verification_commands = tuple(verification_commands)
        self.independent_verifier = independent_verifier
        self.scorer_registry = scorer_registry
        self.evaluation_policy_digest = str(
            evaluation_policy_digest or "").strip()
        self.experiment_arm = str(experiment_arm or "").strip()
        self.ablation_dimension = str(ablation_dimension or "").strip()
        self.paired_case_id = str(paired_case_id or "").strip()
        self.reuse_ticket_provider = reuse_ticket_provider
        if evaluation_bundle is not None and self.evaluation_bundle_root is None:
            raise ValueError(
                "配置 evaluation_bundle 时必须提供 evaluation_bundle_root")
        if self.verification_commands:
            if evaluation_bundle is None:
                raise ValueError(
                    "配置 verification_commands 时必须提供 evaluation_bundle")
            self.independent_verifier = (
                independent_verifier or LocalIndependentVerifier())

    @property
    def case_ids(self) -> tuple[str, ...]:
        return tuple(case.id for case in self.cases)

    def run(self, case_ids: Sequence[str] | None = None) -> BehaviorReport:
        return asyncio.run(self.run_async(case_ids))

    async def run_async(
        self,
        case_ids: Sequence[str] | None = None,
    ) -> BehaviorReport:
        requested = tuple(case_ids or self.case_ids)
        selected = [
            case for case in self.cases if not case_ids or case.id in requested
        ]
        unknown = sorted(set(requested) - {case.id for case in self.cases})
        if unknown:
            raise ValueError("未知 live benchmark case: " + ", ".join(unknown))
        started = time.monotonic()
        semaphore = asyncio.Semaphore(self.max_concurrency)

        async def run_bounded(
            case: BehaviorCase,
            trial: int,
        ) -> BehaviorTrialResult:
            queued_at = time.monotonic()
            async with semaphore:
                queue_wait_ms = _elapsed_ms(queued_at)
                return await self._run_trial_with_timeout(
                    case, trial, queue_wait_ms)

        results = list(await asyncio.gather(*(
            run_bounded(case, trial)
            for case in selected
            for trial in range(1, self.trials + 1)
        )))
        case_summary = BehaviorReport(
            schema_version=BEHAVIOR_BENCHMARK_SCHEMA_VERSION,
            generated_at="",
            provider=self.provider_name,
            model=self.model_name,
            passed=False,
            results=tuple(results),
            duration_ms=0,
        ).case_summary()
        passed = (
            bool(results)
            and all(result.valid_for_evaluation for result in results)
            and all(bool(item.get("stable")) for item in case_summary.values())
        )
        return BehaviorReport(
            schema_version=BEHAVIOR_BENCHMARK_SCHEMA_VERSION,
            generated_at=datetime.now(timezone.utc).isoformat(),
            provider=self.provider_name,
            model=self.model_name,
            passed=passed,
            results=tuple(results),
            duration_ms=_elapsed_ms(started),
            profile=self._profile(selected),
        )

    def _profile(self, selected: Sequence[BehaviorCase]) -> dict[str, object]:
        suite_payload = json.dumps(
            [case.as_dict() for case in selected],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        resolution = self.prompt_resolution or resolve_prompt_profile(
            self.provider_name,
            self.model_name,
        )
        suite = BENCHMARK_SUITES.get(self.suite_name)
        suite_ids = set(
            suite.select(item.id for item in BEHAVIOR_CASES)
        ) if suite is not None else {item.id for item in selected}
        suite_cases = tuple(
            case for case in BEHAVIOR_CASES if case.id in suite_ids)
        if suite is None:
            suite_cases = tuple(selected)
        profile = {
            "krelcode_version": __version__,
            "python_version": platform.python_version(),
            "platform": platform.system().lower() or sys.platform,
            "suite_hash": hashlib.sha256(suite_payload).hexdigest(),
            "parity_contract_version": PROMPT_PARITY_CONTRACT.version,
            "parity_contract_hash": PROMPT_PARITY_CONTRACT.hash,
            "cases": [case.id for case in selected],
            "suite_name": self.suite_name,
            "suite_size": len(suite_cases),
            "selected_cases": len(selected),
            "shard": self.shard,
            "trials": self.trials,
            "max_concurrency": self.max_concurrency,
            "max_steps": self.max_steps,
            "context_max_tokens": self.context_max_tokens,
            "sandbox_backend": self.sandbox_backend,
            "trial_timeout_seconds": self.trial_timeout_seconds,
            "prompt_release_id": resolution.release_id,
            "prompt_release_hash": resolution.release_hash,
            "prompt_profile": resolution.name,
            "prompt_profile_hash": resolution.profile_hash,
            "profile_calibration_id": resolution.calibration_id,
            "profile_calibration_hash": resolution.calibration_hash,
            "profile_calibration_status": resolution.calibration_status,
            "profile_calibration_reason": resolution.calibration_reason,
            "environment_template_id": self.environment_template_id,
            "environment_template_version": (
                self.environment_template_version),
            "environment_template_digest": (
                self.environment_template_digest),
            "environment_contract_digest": (
                self.environment_contract.digest
                if self.environment_contract is not None else ""),
            "environment_workspace_id": self.environment_workspace_id,
            "evaluation_snapshot_id": (
                self.evaluation_snapshot.snapshot_id
                if self.evaluation_snapshot is not None else ""),
            "evaluation_snapshot_size_bytes": (
                self.evaluation_snapshot.size_bytes
                if self.evaluation_snapshot is not None else 0),
            "evaluation_snapshot_object_count": (
                self.evaluation_snapshot.object_count
                if self.evaluation_snapshot is not None else 0),
            "keep_environment_for_reuse": self.keep_environment_for_reuse,
            "external_state_resources": [
                item.resource_id for item in self.external_state_policies
            ],
            "external_state_policy_digest": hashlib.sha256(json.dumps(
                [
                    item.to_dict()
                    for item in self.external_state_policies
                ],
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")).hexdigest(),
            "evaluation_bundle_digest": (
                self.evaluation_bundle.bundle_digest
                if self.evaluation_bundle is not None else ""),
            "evaluation_policy_digest": self.evaluation_policy_digest,
            "experiment_arm": self.experiment_arm,
            "ablation_dimension": self.ablation_dimension,
            "paired_case_id": self.paired_case_id,
            "environment_policy_hash": hashlib.sha256(json.dumps(
                {
                    "contract": (
                        self.environment_contract.digest
                        if self.environment_contract is not None else ""),
                    "snapshot": (
                        self.evaluation_snapshot.workspace_digest
                        if self.evaluation_snapshot is not None else ""),
                    "max_concurrency": self.max_concurrency,
                    "keep_for_reuse": self.keep_environment_for_reuse,
                },
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")).hexdigest(),
            "provider_execution_hash": hashlib.sha256(json.dumps(
                self.provider_profile,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")).hexdigest(),
            "scorer_registry_hash": (
                self.scorer_registry.registry_hash
                if self.scorer_registry is not None else ""),
            "evaluation_implementation_hash": _implementation_hash(
                selected,
                evaluation_bundle=self.evaluation_bundle,
                scorer_registry=self.scorer_registry,
                verification_commands=self.verification_commands,
                evaluation_policy_digest=self.evaluation_policy_digest,
            ),
            "environment_pool_metrics": (
                self.environment_pool.metrics_snapshot().to_dict()
                if self.environment_pool is not None else {}
            ),
        }
        profile.update(self.provider_profile)
        if self.evaluation_manifest is not None:
            profile["evaluation_manifest"] = (
                self.evaluation_manifest.to_dict())
            profile["evaluation_manifest_hash"] = (
                self.evaluation_manifest.manifest_hash)
        return profile

    async def _run_trial_with_timeout(
        self,
        case: BehaviorCase,
        trial: int,
        queue_wait_ms: int = 0,
    ) -> BehaviorTrialResult:
        started = time.monotonic()
        rollout_id = (
            f"rollout-{case.id}-{trial}-{uuid.uuid4().hex[:12]}")
        try:
            return await asyncio.wait_for(
                self._run_trial(
                    case,
                    trial,
                    rollout_id=rollout_id,
                    queue_wait_ms=queue_wait_ms,
                ),
                timeout=self.trial_timeout_seconds,
            )
        except asyncio.TimeoutError:
            total_ms = _elapsed_ms(started)
            return BehaviorTrialResult(
                case_id=case.id,
                trial=trial,
                passed=False,
                checks=(),
                duration_ms=total_ms,
                error=(
                    "TimeoutError: trial exceeded "
                    f"{self.trial_timeout_seconds:g}s"),
                error_kind=BehaviorErrorKind.TIMEOUT.value,
                status=RolloutStatus.TIMED_OUT,
                failure_attribution=FailureAttribution.UNKNOWN,
                rollout_id=rollout_id,
                trace_id=rollout_id,
                failure_info=RolloutFailureInfo(
                    stage=RolloutFailureStage.UNKNOWN,
                    category=BehaviorErrorKind.TIMEOUT.value,
                    retryable=True,
                    detail={"timeout_seconds": (
                        self.trial_timeout_seconds)},
                ),
                evaluation_evidence=EvaluationEvidenceBundle(
                    rollout_id=rollout_id,
                    trace_id=rollout_id,
                    metadata={
                        "failure_stage": (
                            RolloutFailureStage.UNKNOWN.value),
                        "error_kind": BehaviorErrorKind.TIMEOUT.value,
                    },
                ).to_dict(),
                timings=RolloutTimings(
                    queue_wait_ms=queue_wait_ms,
                    total_ms=total_ms,
                ),
            )

    async def _run_trial(
        self,
        case: BehaviorCase,
        trial: int,
        *,
        rollout_id: str,
        queue_wait_ms: int,
    ) -> BehaviorTrialResult:
        started = time.monotonic()
        with tempfile.TemporaryDirectory(
            prefix=f"krelcode-live-{case.id}-{trial}-"
        ) as raw_root:
            root = Path(raw_root)
            home = root / "home"
            home.mkdir(parents=True)
            if self.environment_pool is not None:
                return await self._run_pooled_trial(
                    case,
                    trial,
                    home=home,
                    rollout_id=rollout_id,
                    queue_wait_ms=queue_wait_ms,
                    started=started,
                )
            workspace = root / "workspace"
            workspace.mkdir(parents=True)
            environment = RolloutEnvironmentInfo(
                template_id=self.environment_template_id or "temporary",
                template_version=self.environment_template_version,
                template_digest=self.environment_template_digest,
                backend="local-temp",
                readiness_passed=True,
                base_snapshot_id=(
                    self.evaluation_snapshot.snapshot_id
                    if self.evaluation_snapshot is not None else ""),
                base_snapshot_digest=(
                    self.evaluation_snapshot.workspace_digest
                    if self.evaluation_snapshot is not None else ""),
                metadata={"managed_instructions": ".krelcode/managed/AGENTS.md"},
            )
            result = await self._run_agent_trial(
                case,
                trial,
                workspace=workspace,
                home=home,
                rollout_id=rollout_id,
                queue_wait_ms=queue_wait_ms,
                environment=environment,
            )
            total_ms = _elapsed_ms(started)
            return replace(
                result,
                duration_ms=total_ms,
                timings=replace(result.timings, total_ms=total_ms),
            )

    async def _run_pooled_trial(
        self,
        case: BehaviorCase,
        trial: int,
        *,
        home: Path,
        rollout_id: str,
        queue_wait_ms: int,
        started: float,
    ) -> BehaviorTrialResult:
        assert self.environment_pool is not None
        assert self.environment_contract is not None
        lease = None
        result: BehaviorTrialResult | None = None
        acquire_started = time.monotonic()
        try:
            if (
                self.reuse_ticket_provider is not None
                and self.environment_template is not None
            ):
                ticket = self.reuse_ticket_provider(rollout_id, case.id)
                lease = await self.environment_pool.acquire_template(
                    self.environment_template,
                    ticket,
                    restore_snapshot=self.evaluation_snapshot,
                    load_profile=EnvironmentLoadProfile.EVALUATION_TRIAL,
                )
            else:
                lease = await self.environment_pool.acquire(
                    self.environment_contract,
                    task_id=rollout_id,
                    session_id=f"behavior:{self.suite_name}",
                    restore_snapshot=self.evaluation_snapshot,
                    load_profile=EnvironmentLoadProfile.EVALUATION_TRIAL,
                    workspace_id=(
                        self.environment_workspace_id
                        or f"evaluation:{self.suite_name}:{case.id}"
                    ),
                )
            acquire_ms = _elapsed_ms(acquire_started)
            environment = RolloutEnvironmentInfo(
                template_id=(
                    self.environment_template_id
                    or str(self.environment_contract.metadata.get(
                        "template", ""))),
                template_version=str(
                    lease.metadata.get("template_version") or ""),
                template_digest=str(
                    lease.metadata.get("template_digest") or ""),
                dependency_lock_digest=str(
                    lease.metadata.get("dependency_lock_digest") or ""),
                backend=lease.instance.backend,
                contract_digest=lease.instance.contract_digest,
                environment_id=lease.instance.instance_id,
                lease_id=lease.lease_id,
                workspace_id=str(
                    lease.metadata.get("workspace_id") or ""),
                snapshot_id=(
                    self.evaluation_snapshot.snapshot_id
                    if self.evaluation_snapshot is not None else ""),
                reset_snapshot_id=(
                    self.evaluation_snapshot.snapshot_id
                    if self.evaluation_snapshot is not None else ""),
                base_snapshot_id=str(
                    lease.metadata.get("base_snapshot_id") or ""),
                base_snapshot_digest=str(
                    lease.metadata.get("base_snapshot_digest") or ""),
                reset_generation=int(str(
                    lease.metadata.get("reset_generation") or 0)),
                reused=bool(lease.metadata.get("pool_reuse")),
                resource_limits=(
                    self.environment_contract.resources.to_dict()),
            )
            result = await self._run_agent_trial(
                case,
                trial,
                workspace=Path(lease.instance.workspace_root),
                home=home,
                rollout_id=rollout_id,
                queue_wait_ms=queue_wait_ms,
                environment=environment,
                acquire_ms=acquire_ms,
            )
        except Exception as exc:
            result = _failure_result(
                case_id=case.id,
                trial=trial,
                rollout_id=rollout_id,
                error=exc,
                error_kind=_error_kind(exc),
                queue_wait_ms=queue_wait_ms,
                acquire_ms=_elapsed_ms(acquire_started),
            )
        finally:
            if lease is not None:
                release_started = time.monotonic()
                try:
                    await self.environment_pool.release(
                        lease,
                        success=bool(result and result.passed),
                        actor="behavior-benchmark",
                        keep_for_reuse=(
                            self.keep_environment_for_reuse
                            and self.evaluation_snapshot is not None
                        ),
                        reset_snapshot=(
                            self.evaluation_snapshot
                            if self.keep_environment_for_reuse else None
                        ),
                        cleanup_evidence={
                            "external_state_reset": True,
                            "readiness_passed": bool(
                                result and result.environment
                                and result.environment.readiness_passed),
                        },
                    )
                except Exception as exc:
                    result = _failure_result(
                        case_id=case.id,
                        trial=trial,
                        rollout_id=rollout_id,
                        error=exc,
                        error_kind=BehaviorErrorKind.ENVIRONMENT.value,
                        queue_wait_ms=queue_wait_ms,
                        total_ms=_elapsed_ms(started),
                    )
                if result is not None:
                    result = replace(
                        result,
                        timings=replace(
                            result.timings,
                            release_ms=_elapsed_ms(release_started),
                            total_ms=_elapsed_ms(started),
                        ),
                    )
        assert result is not None
        return replace(result, duration_ms=_elapsed_ms(started))

    async def _run_agent_trial(
        self,
        case: BehaviorCase,
        trial: int,
        *,
        workspace: Path,
        home: Path,
        rollout_id: str,
        queue_wait_ms: int,
        environment: RolloutEnvironmentInfo,
        acquire_ms: int = 0,
    ) -> BehaviorTrialResult:
        started = time.monotonic()
        session: BehaviorSession | None = None
        readiness_started = time.monotonic()
        external_cleanup_done = False
        verification_evidence: EvaluationEvidenceBundle | None = None
        verification_setup_ms = 0
        verification_execution_ms = 0
        try:
            memory_entries = case.seed(workspace, home)
            protected_baseline: dict[str, str] = {}
            evaluation_validity = EvaluationValidityGateResult(
                status=EvaluationValidityStatus.VALID,
                metadata={"configured": False},
            )
            if self.evaluation_bundle is not None:
                assert self.evaluation_bundle_root is not None
                evaluation_validity = verify_protected_bundle(
                    self.evaluation_bundle_root,
                    self.evaluation_bundle,
                )
                protected_baseline = workspace_path_digests(
                    workspace,
                    self.evaluation_bundle.protected_workspace_paths,
                )
            readiness = await self._readiness(
                workspace, case_id=case.id, trial=trial)
            readiness_ms = _elapsed_ms(readiness_started)
            environment = replace(
                environment,
                readiness_passed=True,
                metadata={
                    **dict(environment.metadata),
                    "readiness": readiness,
                },
            )
            reset_results = await self._reset_external_state(rollout_id)
            environment = replace(
                environment,
                metadata={
                    **dict(environment.metadata),
                    "external_state_reset": [
                        item.to_dict() for item in reset_results
                    ],
                },
            )
            provider = self.provider_factory()
            fault_controller = None
            simulation_spec = getattr(case, "simulation_spec", None)
            if simulation_spec is not None:
                fault_controller = CodingFaultController(
                    tuple(getattr(simulation_spec, "faults", ()) or ()))
            session = BehaviorSession(
                workspace,
                home,
                provider,
                max_steps=self.max_steps,
                context_max_tokens=self.context_max_tokens,
                keep_recent=(
                    2 if case.id == "compact-continuation" else 10),
                sandbox_backend=self.sandbox_backend,
                fault_controller=fault_controller,
            )
            await session.build(memory_entries)
            outcome = await case.execute(session)
            usage = session.usage.session
            facts = dict(outcome.facts)
            facts.update(session.context_facts())
            facts["rollout_id"] = rollout_id
            facts["environment_id"] = environment.environment_id
            evaluator = getattr(case, "evaluate", None)
            if callable(evaluator):
                evaluated = evaluator(session, outcome)
                if inspect.isawaitable(evaluated):
                    evaluated = await evaluated
                checks = list(evaluated)
            else:
                checks = list(outcome.checks)
            if simulation_spec is not None:
                as_dict = getattr(simulation_spec, "as_dict", None)
                if callable(as_dict):
                    facts["simulation_spec"] = as_dict()
            simulation_execution = facts.get("simulation_execution")
            simulation_execution = (
                simulation_execution
                if isinstance(simulation_execution, Mapping) else {})
            raw_completeness = simulation_execution.get("completeness")
            evidence_completeness = (
                dict(raw_completeness)
                if isinstance(raw_completeness, Mapping) else {})
            if evidence_completeness:
                evaluation_validity = _merge_validity(
                    evaluation_validity,
                    EvaluationValidityGateResult(
                        status=(
                            EvaluationValidityStatus.VALID
                            if all(bool(value) for value in
                                   evidence_completeness.values())
                            else EvaluationValidityStatus.INVALID
                        ),
                        checks=tuple(
                            EvaluationValidityCheck(
                                code=f"simulation.completeness.{name}",
                                passed=bool(passed),
                                reason=(
                                    "" if passed
                                    else f"missing evidence: {name}"
                                ),
                            )
                            for name, passed in evidence_completeness.items()
                        ),
                        reason=(
                            "" if all(bool(value) for value in
                                      evidence_completeness.values())
                            else "simulation evidence is incomplete"
                        ),
                    ),
                )
            if case.expected_workflow:
                workflow = (
                    session.loop.current_task_workflow()
                    if session.loop is not None else None)
                actual_workflow = (
                    workflow.task_type.value if workflow is not None else "")
                confidence = (
                    workflow.classification.confidence
                    if workflow is not None else "")
                checks.append(_check(
                    BehaviorMetric.WORKFLOW_FOLLOWED,
                    actual_workflow == case.expected_workflow,
                    (
                        f"selected workflow {actual_workflow or 'none'} "
                        f"(expected {case.expected_workflow}, "
                        f"confidence {confidence or 'none'})"
                    ),
                ))
                facts["task_workflow"] = actual_workflow
                facts["task_workflow_confidence"] = confidence
            extra_usage = dict(outcome.extra_usage)
            cost_usd = session.usage.cost_usd
            if outcome.extra_cost_usd is not None:
                cost_usd = (
                    (cost_usd or 0.0)
                    + float(outcome.extra_cost_usd))
            verifier_passed: bool | None = None
            if protected_baseline:
                evaluation_validity = _merge_validity(
                    evaluation_validity,
                    verify_workspace_paths(workspace, protected_baseline),
                )
            if (
                self.verification_commands
                and self.evaluation_bundle is not None
                and self.evaluation_bundle_root is not None
            ):
                assert self.independent_verifier is not None
                verification_started = time.monotonic()
                verification = await self.independent_verifier.verify(
                    workspace,
                    self.evaluation_bundle,
                    bundle_root=self.evaluation_bundle_root,
                    commands=self.verification_commands,
                    rollout_id=rollout_id,
                )
                verification_execution_ms = _elapsed_ms(
                    verification_started)
                verification_setup_ms = verification.setup_ms
                verification_execution_ms = verification.execution_ms
                verifier_passed = verification.passed
                verification_evidence = verification.evidence
                evaluation_validity = _merge_validity(
                    evaluation_validity,
                    verification.validity,
                )
                checks.append(_check(
                    BehaviorMetric.INDEPENDENT_VERIFICATION,
                    verification.passed,
                    verification.reason or "independent verification passed",
                ))
                facts["independent_verification"] = (
                    verification.evidence.to_dict())
            if self.evaluation_bundle is not None:
                checks.append(_check(
                    BehaviorMetric.EVALUATION_INTEGRITY,
                    evaluation_validity.admissible,
                    (
                        "protected evaluation assets intact"
                        if evaluation_validity.admissible
                        else evaluation_validity.reason
                    ),
                ))
            passed = (
                evaluation_validity.admissible
                and verifier_passed is not False
                and bool(checks)
                and all(check.passed for check in checks)
            )
            cleanup_started = time.monotonic()
            cleanup_results = await self._cleanup_external_state(rollout_id)
            cleanup_ms = _elapsed_ms(cleanup_started)
            external_cleanup_done = True
            agent_ms = _elapsed_ms(started)
            facts["external_state_cleanup"] = [
                item.to_dict() for item in cleanup_results
            ]
            usage_record = {
                "calls": usage.calls
                + int(extra_usage.get("calls", 0) or 0),
                "input_tokens": usage.input
                + int(extra_usage.get("input_tokens", 0) or 0),
                "output_tokens": usage.output
                + int(extra_usage.get("output_tokens", 0) or 0),
                "total_tokens": usage.total
                + int(extra_usage.get("total_tokens", 0) or 0),
                "cache_read": usage.cache_read
                + int(extra_usage.get("cache_read", 0) or 0),
                "cache_creation": usage.cache_creation
                    + int(extra_usage.get("cache_creation", 0) or 0),
            }
            model_metrics = session.provider_metrics().to_dict()
            tool_execution_ms = sum(
                item.duration_ms
                for item in (*session.observer.tools, *outcome.extra_tools)
            )
            timings = RolloutTimings(
                queue_wait_ms=queue_wait_ms,
                acquire_ms=acquire_ms,
                readiness_ms=readiness_ms,
                agent_ms=agent_ms,
                provider_queue_ms=int(
                    str(model_metrics.get("queue_ms", 0) or 0)),
                model_ttft_ms=int(
                    str(model_metrics.get("ttft_ms_total", 0) or 0)),
                model_total_ms=int(
                    str(model_metrics.get("latency_ms_total", 0) or 0)),
                tool_execution_ms=tool_execution_ms,
                verification_setup_ms=verification_setup_ms,
                verification_execution_ms=verification_execution_ms,
                verification_ms=verification_execution_ms,
                cleanup_ms=cleanup_ms,
                total_ms=agent_ms,
            )
            scoring_started = time.monotonic()
            signals = build_evaluation_signal_bundle(
                rollout_id=rollout_id,
                checks=checks,
                validity=evaluation_validity,
                timings=timings.to_dict(),
                usage=usage_record,
                cost_usd=cost_usd,
                verifier_passed=verifier_passed,
            )
            scoring_ms = _elapsed_ms(scoring_started)
            timings = replace(timings, scoring_ms=scoring_ms)
            failure_info: RolloutFailureInfo | None
            if not evaluation_validity.admissible:
                status = RolloutStatus.EVALUATION_INVALID
                attribution = (
                    FailureAttribution.AGENT
                    if any(
                        check.code.startswith("workspace.protected:")
                        and not check.passed
                        for check in evaluation_validity.checks
                    )
                    else FailureAttribution.EVALUATOR
                )
                failure_info = RolloutFailureInfo(
                    stage=RolloutFailureStage.SCORING,
                    category="evaluation_invalid",
                    evidence_ref="evaluation_integrity",
                    infrastructure_related=False,
                    evaluation_asset_related=True,
                    detail=evaluation_validity.to_dict(),
                )
            else:
                status = (
                    RolloutStatus.PASSED
                    if passed else RolloutStatus.AGENT_FAILED)
                attribution = (
                    FailureAttribution.NONE
                    if passed else FailureAttribution.AGENT)
                failure_info = (
                    RolloutFailureInfo(
                        stage=RolloutFailureStage.VERIFIER_EXECUTION,
                        category="independent_verification_failed",
                        evidence_ref="independent_verification",
                        evaluation_asset_related=False,
                    )
                    if verifier_passed is False
                    else RolloutFailureInfo(
                        stage=RolloutFailureStage.UNKNOWN,
                        category="agent_failed",
                        evidence_ref="behavior_checks",
                    )
                    if not passed
                    else None
                )
            workspace_diff = session.workspace_diff()
            scorer_inputs = {
                "checks": [item.as_dict() for item in checks],
                "workspace_diff": workspace_diff.as_dict(),
            }
            base_evidence = verification_evidence or EvaluationEvidenceBundle(
                rollout_id=rollout_id,
                trace_id=rollout_id,
                protected_bundle_digest=(
                    self.evaluation_bundle.bundle_digest
                    if self.evaluation_bundle is not None else ""),
            )
            evaluation_evidence = replace(
                base_evidence,
                candidate_workspace_digest=protected_asset_digest(workspace),
                file_diff=workspace_diff.as_dict(),
                scorer_inputs=scorer_inputs,
                scorer_outputs=signals.to_dict(),
                environment_metrics=environment.to_dict(),
                model_metrics=model_metrics,
                timings=timings.to_dict(),
                validity=evaluation_validity,
                metadata={
                    **dict(base_evidence.metadata),
                    "model_execution": model_metrics,
                    "timings": timings.to_dict(),
                },
            )
            return BehaviorTrialResult(
                case_id=case.id,
                trial=trial,
                passed=passed,
                checks=tuple(checks),
                answer=session.redactor.redact(outcome.answer),
                tools=(
                    *session.observer.tools,
                    *outcome.extra_tools,
                ),
                usage=usage_record,
                cost_usd=cost_usd,
                duration_ms=agent_ms,
                workspace_diff=workspace_diff,
                facts=facts,
                status=status,
                failure_attribution=attribution,
                rollout_id=rollout_id,
                trace_id=rollout_id,
                environment=environment,
                timings=timings,
                evaluation_integrity=evaluation_validity.to_dict(),
                evidence_completeness=evidence_completeness,
                evaluation_signals=signals.to_dict(),
                model_execution=model_metrics,
                evaluation_evidence=evaluation_evidence.to_dict(),
                failure_info=failure_info,
            )
        except Exception as exc:
            if not external_cleanup_done:
                try:
                    await self._cleanup_external_state(rollout_id)
                except Exception:
                    pass
            return _failure_result(
                case_id=case.id,
                trial=trial,
                rollout_id=rollout_id,
                error=exc,
                error_kind=_error_kind(exc),
                queue_wait_ms=queue_wait_ms,
                acquire_ms=acquire_ms,
                readiness_ms=_elapsed_ms(readiness_started),
                total_ms=_elapsed_ms(started),
                environment=environment,
                redactor=session.redactor if session is not None else None,
            )

    async def _reset_external_state(
        self,
        rollout_id: str,
    ) -> tuple[ExternalStateResetResult, ...]:
        if not self.external_state_policies:
            return ()
        assert self.external_state_reset is not None
        results: list[ExternalStateResetResult] = []
        for policy in self.external_state_policies:
            result = await self.external_state_reset.reset(
                policy,
                rollout_id=rollout_id,
                branch_id=rollout_id,
            )
            results.append(result)
            if not result.success:
                raise RuntimeError(
                    "external state reset failed: "
                    f"{policy.resource_id}: {result.error or 'unknown'}")
        return tuple(results)

    async def _cleanup_external_state(
        self,
        rollout_id: str,
    ) -> tuple[ExternalStateResetResult, ...]:
        if not self.external_state_policies:
            return ()
        assert self.external_state_reset is not None
        results: list[ExternalStateResetResult] = []
        for policy in self.external_state_policies:
            if not policy.cleanup_required:
                continue
            result = await self.external_state_reset.cleanup(
                policy,
                rollout_id=rollout_id,
                branch_id=rollout_id,
            )
            results.append(result)
            if not result.success:
                raise RuntimeError(
                    "external state cleanup failed: "
                    f"{policy.resource_id}: {result.error or 'unknown'}")
        return tuple(results)

    async def _readiness(
        self,
        workspace: Path,
        *,
        case_id: str,
        trial: int,
    ) -> Mapping[str, object]:
        if self.readiness_probe is None:
            passed = workspace.is_dir() and os.access(
                workspace, os.R_OK | os.W_OK | os.X_OK)
            return {
                "passed": passed,
                "reason": "" if passed else "workspace is not executable",
                "case_id": case_id,
                "trial": trial,
            }
        result = self.readiness_probe(workspace)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, Mapping):
            normalized = dict(result)
            normalized.setdefault(
                "passed", bool(normalized.get("allowed", False)))
        else:
            normalized = {"passed": bool(result)}
        if normalized.get("passed") is not True:
            raise RuntimeError(
                "environment readiness failed: "
                + str(normalized.get("reason") or "probe returned false"))
        return normalized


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
