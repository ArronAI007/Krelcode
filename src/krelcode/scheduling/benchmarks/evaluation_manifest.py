"""Immutable condition manifest for cross-version evaluation."""

from __future__ import annotations

import hashlib
import json
import platform
import sys
from typing import Mapping

from krelcode.contracts.evaluation_control import EvaluationRunManifest


def build_evaluation_manifest(
    *,
    krelcode_version: str,
    dataset_hash: str,
    suite_hash: str,
    provider: str,
    model: str,
    generation: Mapping[str, object],
    harness_release_id: str,
    harness_release_hash: str,
    prompt_release_id: str,
    prompt_release_hash: str,
    tool_catalog_hash: str,
    mcp_catalog_hash: str,
    retry_policy: Mapping[str, object],
    permission_mode: str,
    sandbox_backend: str,
    sandbox_image_digest: str,
    network_policy: str,
    resource_limits: Mapping[str, object],
    environment_digest: str,
    environment_template_id: str = "",
    environment_template_version: str = "",
    environment_template_digest: str = "",
    environment_backend_version: str = "",
    environment_pool_policy: Mapping[str, object] | None = None,
    reset_snapshot_id: str = "",
    reset_snapshot_digest: str = "",
    snapshot_size_bytes: int = 0,
    snapshot_object_count: int = 0,
    fork_parent_snapshot_id: str = "",
    dependency_lock_digest: str = "",
    service_versions: Mapping[str, object] | None = None,
    readiness_probe_version: str = "",
    external_state_policy_digest: str = "",
    external_state_resources: tuple[str, ...] = (),
    evaluation_bundle_digest: str = "",
    evaluation_implementation_hash: str = "",
    evaluation_policy_digest: str = "",
    experiment_arm: str = "",
    ablation_dimension: str = "",
    paired_case_id: str = "",
    environment_policy_hash: str = "",
    provider_execution_hash: str = "",
    max_concurrency: int = 1,
    scorer_registry_hash: str,
    budget: Mapping[str, object],
    trials: int,
    seed: int = 0,
    metadata: Mapping[str, object] | None = None,
) -> EvaluationRunManifest:
    # Keep the payload outside the f-string: multi-line f-string expressions
    # are PEP 701 (Python 3.12+), while this package still supports 3.11.
    identity_payload = {
        'dataset_hash': dataset_hash,
        'suite_hash': suite_hash,
        'provider': provider,
        'model': model,
        'harness_release_hash': harness_release_hash,
        'prompt_release_hash': prompt_release_hash,
        'scorer_registry_hash': scorer_registry_hash,
        'environment_digest': environment_digest,
        'environment_template_id': environment_template_id,
        'environment_template_version': environment_template_version,
        'environment_template_digest': environment_template_digest,
        'reset_snapshot_id': reset_snapshot_id,
        'reset_snapshot_digest': reset_snapshot_digest,
        'snapshot_size_bytes': snapshot_size_bytes,
        'snapshot_object_count': snapshot_object_count,
        'external_state_policy_digest': external_state_policy_digest,
        'external_state_resources': list(external_state_resources),
        'evaluation_bundle_digest': evaluation_bundle_digest,
        'evaluation_implementation_hash': evaluation_implementation_hash,
        'evaluation_policy_digest': evaluation_policy_digest,
        'experiment_arm': experiment_arm,
        'ablation_dimension': ablation_dimension,
        'paired_case_id': paired_case_id,
        'environment_policy_hash': environment_policy_hash,
        'provider_execution_hash': provider_execution_hash,
    }
    return EvaluationRunManifest(
        evaluation_id=f"eval-{_digest(identity_payload)[:20]}",
        dataset_hash=dataset_hash,
        suite_hash=suite_hash,
        krelcode_version=krelcode_version,
        python_version=platform.python_version(),
        platform=platform.system().lower() or sys.platform,
        provider=provider,
        model=model,
        generation_hash=_digest(dict(generation)),
        harness_release_id=harness_release_id,
        harness_release_hash=harness_release_hash,
        prompt_release_id=prompt_release_id,
        prompt_release_hash=prompt_release_hash,
        tool_catalog_hash=tool_catalog_hash,
        mcp_catalog_hash=mcp_catalog_hash,
        retry_policy=retry_policy,
        permission_mode=permission_mode,
        sandbox_backend=sandbox_backend,
        sandbox_image_digest=sandbox_image_digest,
        network_policy=network_policy,
        resource_limits=resource_limits,
        environment_digest=environment_digest,
        environment_template_id=environment_template_id,
        environment_template_version=environment_template_version,
        environment_template_digest=environment_template_digest,
        environment_backend_version=environment_backend_version,
        environment_pool_policy=environment_pool_policy or {},
        reset_snapshot_id=reset_snapshot_id,
        reset_snapshot_digest=reset_snapshot_digest,
        snapshot_size_bytes=snapshot_size_bytes,
        snapshot_object_count=snapshot_object_count,
        fork_parent_snapshot_id=fork_parent_snapshot_id,
        dependency_lock_digest=dependency_lock_digest,
        service_versions=service_versions or {},
        readiness_probe_version=readiness_probe_version,
        external_state_policy_digest=external_state_policy_digest,
        external_state_resources=external_state_resources,
        evaluation_bundle_digest=evaluation_bundle_digest,
        evaluation_implementation_hash=evaluation_implementation_hash,
        evaluation_policy_digest=evaluation_policy_digest,
        experiment_arm=experiment_arm,
        ablation_dimension=ablation_dimension,
        paired_case_id=paired_case_id,
        environment_policy_hash=environment_policy_hash,
        provider_execution_hash=provider_execution_hash,
        max_concurrency=max_concurrency,
        scorer_registry_hash=scorer_registry_hash,
        budget=budget,
        trials=trials,
        seed=seed,
        metadata=metadata or {},
    )


def manifest_compatibility_errors(
    left: EvaluationRunManifest,
    right: EvaluationRunManifest,
    *,
    allow_fields: tuple[str, ...] = (),
) -> tuple[str, ...]:
    allowed = set(allow_fields) | {
        "evaluation_id",
        "created_at",
        "metadata",
    }
    left_payload = left.to_dict(include_hash=False)
    right_payload = right.to_dict(include_hash=False)
    errors: list[str] = []
    for key in sorted(set(left_payload) | set(right_payload)):
        if key in allowed:
            continue
        if left_payload.get(key) != right_payload.get(key):
            errors.append(key)
    return tuple(errors)


def manifest_diff(
    left: EvaluationRunManifest,
    right: EvaluationRunManifest,
) -> dict[str, object]:
    left_payload = left.to_dict(include_hash=False)
    right_payload = right.to_dict(include_hash=False)
    changed = {}
    for key in sorted(set(left_payload) | set(right_payload)):
        before = left_payload.get(key)
        after = right_payload.get(key)
        if before != after:
            changed[key] = {"before": before, "after": after}
    return {
        "left": left.manifest_hash,
        "right": right.manifest_hash,
        "changed": changed,
    }


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


__all__ = [
    "build_evaluation_manifest",
    "manifest_compatibility_errors",
    "manifest_diff",
]
