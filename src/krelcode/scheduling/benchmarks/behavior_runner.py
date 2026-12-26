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

from krelcode import __version__
from krelcode.decision.agent.prompts import PromptProfileResolution, resolve_prompt_profile
from krelcode.core.errors import ConfigError, LLMError, LLMHTTPError
from krelcode.core.redact import SecretRedactor
from krelcode.contracts.evaluation_control import EvaluationRunManifest
from krelcode.contracts.environment import EnvironmentSnapshotRef
from krelcode.contracts.environment_models import EnvironmentContract
from krelcode.contracts.environment_runtime import EnvironmentLoadProfile
from krelcode.contracts.environment_reset import ExternalStateResetPolicy, ExternalStateResetPort, ExternalStateResetResult
from krelcode.contracts.environment_reuse import EnvironmentReuseTicket
from krelcode.contracts.environment_template import EnvironmentTemplateManifest
from krelcode.contracts.evaluation_bundle import EvaluationEvidenceBundle, EvaluationValidityCheck, EvaluationValidityGateResult, EvaluationValidityStatus, ProtectedEvaluationBundle
from krelcode.decision.llm.base import LLMProvider
from krelcode.contracts.rollout import EvaluationEnvironmentPoolPort, FailureAttribution, RolloutEnvironmentInfo, RolloutFailureInfo, RolloutFailureStage, RolloutStatus, RolloutTimings
from krelcode.execution.safety.sandbox import SandboxError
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
from krelcode.decision.agent.prompt.prompt_parity import PROMPT_PARITY_CONTRACT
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












from .behavior_agent_trial import BehaviorAgentTrialMixin


class BehaviorBenchmarkRunner(BehaviorAgentTrialMixin):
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






# re-exported from .behavior_trial_support (public surface preserved)
from .error_text import safe_error as _safe_error
from .behavior_trial_support import (
    _callable_digest as _callable_digest,
    _error_kind as _error_kind,
    _failure_info as _failure_info,
    _failure_result as _failure_result,
    _implementation_hash as _implementation_hash,
    _merge_validity as _merge_validity,
    _status_for_error as _status_for_error,
)
