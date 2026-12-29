"""Provider hot-switch and model-calibration composition."""

from __future__ import annotations

import argparse
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence, Tuple

from krelcode.decision.agent.context.compression import DEFAULT_MAX_TOKENS as DEFAULT_CONTEXT_BUDGET
from krelcode.decision.agent.pricing import default_budget_for
from krelcode.decision.agent.prompt.fragments import PromptFragmentRegistry, refresh_registry_snapshot, replace_base_fragments
from krelcode.decision.agent.prompt.prompt_parity import load_prompt_baseline
from krelcode.decision.agent.prompts import prompt_calibration_paths_from_config, prompt_profile_from_config, prompt_release_id_from_config, resolve_prompt_profile
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.usage import UsageTracker
from krelcode.contracts.application import RiskLevel
from krelcode.contracts.change_admission import (
    AdmissionGatePort,
    ChangeApproval,
    ChangeCandidate,
    ChangeEvidence,
    ChangeType,
    EvaluationCheck,
    EvaluationReport,
    RollbackManifest,
)
from krelcode.contracts.degradation import DegradationDecision
from krelcode.contracts.tool import Tool
from krelcode.core.errors import ConfigError
from krelcode.core.settings import Settings
from krelcode.core.messages import Message
from krelcode.core.redact import SecretRedactor
from krelcode.decision.local_policy import LocalPolicy
from krelcode.decision.llm.base import LLMProvider
from krelcode.decision.llm.model_catalog import fetch_provider_models
from krelcode.decision.llm.registry import API_KEY_ENV, PROVIDERS, create_provider, resolve_settings
from krelcode.decision.llm.retry import RetryingProvider, RetryPolicy
from .providers import build_scoped_llm_gateway, response_cache_of
from krelcode.decision.governance.change_pipeline import DefaultAdmissionGate
from krelcode.decision.governance.control_plane.helpers import governance_for_change

from krelcode.decision.agent.prompt.prompt_release import ModelProfileCalibration
from krelcode.core.hooks import HookPort


class SubagentManagerPort(Protocol):
    """Mutable provider/prompt surface shared by subagent manager variants."""

    llm: LLMProvider
    prompt_profile: str
    prompt_release_id: str
    prompt_calibrations: Sequence[ModelProfileCalibration]
    get_parent_history: Optional[Callable[[], List[Message]]]
    cache_ledger_provider: Optional[Callable[[], object | None]]
    hook_port: Optional[HookPort]
    sidechains: object
    #: 编排上限（None = 未配置；由 bootstrap 注入）
    orchestration_limiter: object | None
    #: 运行时任务端口（None = 未接编排，回落裸任务路径）
    runtime_task_port: object | None

    def build_tools(self) -> List[Tool]: ...

    async def shutdown(self) -> None: ...


def _apply_context_model_overrides(
    loop: AgentLoop,
    config: Dict[str, Any],
    provider: LLMProvider,
) -> None:
    """Apply per-model reserve/keep values after a hot switch."""
    manager = getattr(loop.services.context, "manager", None)
    if manager is None:
        return
    override = Settings.from_config(config).context.for_model(
        str(getattr(provider, "name", "") or ""),
        str(getattr(provider, "model", "") or ""),
    )
    if override.recent_window_messages:
        manager.keep_recent = max(2, override.recent_window_messages)
    if override.recent_window_tokens:
        manager.keep_recent_tokens = max(0, override.recent_window_tokens)
    if override.max_tokens:
        manager.max_tokens = max(1, override.max_tokens)


class ModelSwitcher:
    """Callable /model switch plus a small configured model catalog."""

    def __init__(
        self,
        switch: Callable[[Optional[str]], str],
        catalog: Callable[..., Tuple[str, ...]],
        remote: Optional[Callable[[], Tuple[str, ...]]] = None,
    ) -> None:
        self._switch = switch
        self._catalog = catalog
        self._remote = remote

    def __call__(self, spec: Optional[str] = None) -> str:
        return self._switch(spec)

    def models(
        self, *, discover: bool = False, configured_only: bool = False,
    ) -> Tuple[str, ...]:
        models = set(self._catalog(configured_only=configured_only))
        if discover and self._remote is not None:
            models.update(self._remote())
        return tuple(sorted(models))


def build_model_switcher(
    args: argparse.Namespace,
    config: Dict[str, Any],
    loop: AgentLoop,
    usage: UsageTracker,
    subagents: Optional[SubagentManagerPort] = None,
    redactor: Optional[SecretRedactor] = None,
    local_policy: Optional[LocalPolicy] = None,
    admission_gate: Optional[AdmissionGatePort] = None,
) -> Callable[[Optional[str]], str]:
    """/model 热切换：返回 callable(new_spec|None) -> 结果描述文本。"""

    def current_base() -> str:
        return str(getattr(loop.llm, "name", "?"))

    def switch(new_spec: Optional[str]) -> str:
        if not new_spec:
            model = getattr(loop.llm, "model", "?")
            profile = loop.prompt_profile_name or "unknown"
            return (
                f"当前: {current_base()} / {model} · prompt {profile}"
                "（/model <名称> 或 <provider>/<名称> 切换）"
            )
        if "/" in new_spec:
            provider_name, model_name = new_spec.split("/", 1)
        else:
            provider_name, model_name = current_base(), new_spec
        if provider_name == "mock":
            return "mock 模式请显式指定目标 provider，如: /model openai/gpt-4o-mini"
        try:
            if local_policy is not None:
                local_policy.validate_provider(provider_name)
            settings = resolve_settings(
                provider=provider_name,
                model=model_name,
                base_url=args.base_url,
                config=config,
            )
            inner = create_provider(settings)
            if getattr(inner, "api_key", None) is None:
                return (
                    f"切换失败: {provider_name} 缺少 API key（设置对应环境变量后重试）"
                )
            provider: LLMProvider = inner
            shared_quota = getattr(loop.llm, "quota", None)
            if shared_quota is not None:
                provider = build_scoped_llm_gateway(
                    provider_name,
                    inner,
                    quota=shared_quota,
                    metrics=getattr(loop.llm, "metrics", None),
                    retries=int(args.retries),
                    response_cache=response_cache_of(loop.llm),
                )
            elif args.retries > 0:
                provider = RetryingProvider(
                    inner,
                    RetryPolicy(max_retries=args.retries),
                    on_retry=lambda a, d, e: print(
                        f"[retry] LLM 调用失败（{type(e).__name__}），"
                        f"第 {a} 次重试，{d:g}s 后…"
                    ),
                )
        except Exception as exc:
            return f"切换失败: {type(exc).__name__}: {exc}"

        try:
            calibration_records = load_prompt_calibrations(
                config, loop.tool_context.workspace_root
            )
            profile_resolution = resolve_prompt_profile(
                inner,
                getattr(inner, "model", ""),
                configured=prompt_profile_from_config(config),
                release_id=prompt_release_id_from_config(config),
                calibrations=calibration_records,
            )
        except ConfigError as exc:
            return f"切换失败: {exc}"
        before = {
            "provider": current_base(),
            "model": str(getattr(loop.llm, "model", "") or ""),
            "prompt_profile": loop.prompt_profile_name,
            "prompt_release_id": getattr(
                loop.prompt_profile_resolution, "release_id", ""),
        }
        after = {
            "provider": str(provider.name or ""),
            "model": str(getattr(inner, "model", "") or ""),
            "prompt_profile": profile_resolution.name,
            "prompt_release_id": profile_resolution.release_id,
        }
        risk = (
            RiskLevel.MEDIUM
            if profile_resolution.calibrated else RiskLevel.HIGH
        )
        before_target = f"{before['provider']}/{before['model']}"
        after_target = f"{after['provider']}/{after['model']}"
        degradation = (
            DegradationDecision(
                dimension="model_profile",
                from_artifact=before_target,
                to_artifact=after_target,
                reason=(
                    profile_resolution.calibration_reason
                    or "explicit model/profile switch"
                ),
                capability_diff=tuple(
                    name for name in (
                        "provider", "model", "prompt_profile",
                    )
                    if before.get(name) != after.get(name)
                ),
                quality_risk=risk.value,
                evidence={
                    "calibrated": profile_resolution.calibrated,
                    "calibration_hash": (
                        profile_resolution.calibration_hash),
                    "prompt_release_id": profile_resolution.release_id,
                },
            )
            if before_target != after_target
            or before["prompt_profile"] != after["prompt_profile"]
            else None
        )
        candidate = ChangeCandidate(
            change_type=ChangeType.MODEL_PROFILE_OVERRIDE,
            target=f"{after['provider']}/{after['model']}",
            before=before,
            after=after,
            risk=risk,
            affected_artifacts=(
                {"kind": "model_profile", "role": "provider"},
                {"kind": "prompt_release", "id": profile_resolution.release_id},
            ),
            evidence=(
                ChangeEvidence(
                    kind="benchmark_calibration",
                    source="prompt-release-registry",
                    digest=profile_resolution.calibration_hash,
                    summary=profile_resolution.calibration_reason,
                    passed=True,
                    metadata={"status": profile_resolution.calibration_status},
                ),
            ),
            metadata={
                "entrypoint": "/model",
                "explicit_user_switch": True,
                **(
                    {"degradation": degradation.to_dict()}
                    if degradation is not None else {}
                ),
            },
        )
        evaluation = EvaluationReport.from_checks(
            candidate.candidate_id,
            [
                EvaluationCheck(
                    name="provider_policy",
                    passed=True,
                    reason="local provider policy accepted",
                    score=1.0,
                ),
                EvaluationCheck(
                    name="prompt_profile_resolution",
                    passed=True,
                    reason=profile_resolution.matched_by,
                    score=1.0,
                ),
                EvaluationCheck(
                    name="behavior_calibration",
                    passed=profile_resolution.calibrated,
                    reason=profile_resolution.calibration_reason,
                    required=False,
                    score=1.0 if profile_resolution.calibrated else 0.0,
                ),
            ],
        )
        admission = (admission_gate or DefaultAdmissionGate()).admit(
            candidate,
            evaluation=evaluation,
            approval=ChangeApproval(
                approved=True,
                actor="session-user",
                reason="用户显式执行 /model 热切换",
                scope="model-profile",
                metadata={"target": candidate.target},
            ),
            rollback=RollbackManifest(
                candidate_id=candidate.candidate_id,
                snapshot=before,
                instructions="通过 /model 恢复到 before 中的 provider/model",
            ),
            policy_version=str(getattr(
                local_policy, "policy_version", "") or "local"),
            audit={
                "session_id": loop.tool_context.runtime.session_id or "",
                "entrypoint": "/model",
            },
            governance_decision=governance_for_change(
                candidate, tool_context=loop.tool_context),
        )
        if not admission.admitted:
            return (
                "切换失败: 模型变更未通过运行时准入"
                f"（{admission.status.value}: {admission.reason}）"
            )
        loop.set_llm(provider)
        skill_runtime = getattr(loop.services.extensions, "skills", None)
        if skill_runtime is not None:
            skill_runtime.update_runtime_context(
                model=str(getattr(inner, "model", "") or ""))
        _apply_context_model_overrides(loop, config, provider)
        loop.mark_model_routing_cache_epoch("manual_switch")
        if subagents is not None:
            subagents.llm = provider
            subagents.prompt_profile = prompt_profile_from_config(config)
            subagents.prompt_release_id = prompt_release_id_from_config(config)
            subagents.prompt_calibrations = calibration_records
        loop.prompt_profile = profile_resolution.profile
        loop.prompt_profile_resolution = profile_resolution
        loop.prompt_profile_name = profile_resolution.name
        prompt_note = ""
        registry = loop.prompt_registry
        if isinstance(registry, PromptFragmentRegistry):
            replace_base_fragments(
                registry,
                profile_resolution,
                provider=inner,
                model=getattr(inner, "model", ""),
            )
            refresh_registry_snapshot(loop)
            prompt_note = f"，prompt {profile_resolution.name}"
        budget_note = ""
        if loop.context_manager is not None:
            loop.context_manager.llm = provider
            if args.context_tokens is None:
                new_budget = (
                    default_budget_for(getattr(inner, "model", None))
                    or DEFAULT_CONTEXT_BUDGET
                )
                loop.context_manager.max_tokens = new_budget
                budget_note = f"，压缩预算 {new_budget}"
        usage.model = getattr(inner, "model", None)
        telemetry_runtime = loop.telemetry
        if telemetry_runtime is not None:
            telemetry_runtime.set_identity(
                str(provider.name or ""),
                str(getattr(inner, "model", "") or ""),
            )
        if redactor is not None:
            redactor.add(getattr(inner, "api_key", None))
        return (
            f"已切换: {provider.name} / {getattr(inner, 'model', '?')}"
            f"{budget_note}{prompt_note} · admission {admission.release_id}"
        )

    def catalog(*, configured_only: bool = False) -> Tuple[str, ...]:
        specs = {
            f"{current_base()}/{getattr(loop.llm, 'model', '?')}",
        }
        sections = config.get("providers") or {}
        for provider_name, factory in PROVIDERS.items():
            if provider_name == "mock":
                continue
            section = sections.get(provider_name) or {}
            if not isinstance(section, dict):
                section = {}
            if configured_only and provider_name != current_base():
                key_env = (
                    section.get("api_key_env")
                    or API_KEY_ENV.get(provider_name, ""))
                key = section.get("api_key") or os.environ.get(key_env, "")
                if not key:
                    continue
            model = section.get("model")
            model = model or getattr(factory, "DEFAULT_MODEL", None)
            if model:
                specs.add(f"{provider_name}/{model}")
        return tuple(sorted(specs))

    # Provider model lists are best-effort and can be large/slow. Cache
    # successes for five minutes and transient failures for 30 seconds.
    remote_cache: Dict[str, tuple[float, Tuple[str, ...], float]] = {}
    success_ttl = 300.0
    failure_ttl = 30.0

    def provider_remote(provider_name: str, factory: object) -> Tuple[str, ...]:
        now = time.monotonic()
        cached = remote_cache.get(provider_name)
        if cached is not None and now < cached[0] + cached[2]:
            return cached[1]
        sections = config.get("providers") or {}
        section = sections.get(provider_name) or {}
        if not isinstance(section, dict):
            section = {}
        key_env = (
            section.get("api_key_env")
            or API_KEY_ENV.get(provider_name, ""))
        key = section.get("api_key") or os.environ.get(key_env, "")
        base = section.get("base_url") or getattr(
            factory, "DEFAULT_BASE_URL", "")
        fetched = (
            fetch_provider_models(provider_name, base, key)
            if key and base else ())
        if fetched:
            remote_cache[provider_name] = (now, fetched, success_ttl)
            return fetched
        if cached is not None and cached[1]:
            # Keep stale data on a transient failure; retry after the short TTL.
            remote_cache[provider_name] = (now, cached[1], failure_ttl)
            return cached[1]
        remote_cache[provider_name] = (now, (), failure_ttl)
        return ()

    def remote_catalog() -> Tuple[str, ...]:
        found: set[str] = set()
        for provider_name, factory in PROVIDERS.items():
            if provider_name == "mock":
                continue
            found.update(
                f"{provider_name}/{model}"
                for model in provider_remote(provider_name, factory)
            )
        return tuple(sorted(found))

    return ModelSwitcher(switch, catalog, remote_catalog)


def load_prompt_calibrations(
    config: Dict[str, Any],
    workspace: Path,
) -> Tuple[ModelProfileCalibration, ...]:
    calibrations: List[ModelProfileCalibration] = []
    for raw_path in prompt_calibration_paths_from_config(config):
        source = Path(raw_path).expanduser()
        if not source.is_absolute():
            source = Path(workspace).expanduser().resolve() / source
        try:
            baseline = load_prompt_baseline(source)
        except ValueError as exc:
            raise ConfigError(f"Prompt calibration 加载失败: {source}: {exc}") from exc
        calibrations.append(baseline.calibration)
    return tuple(calibrations)


__all__ = [
    "ModelSwitcher",
    "SubagentManagerPort",
    "build_model_switcher",
    "load_prompt_calibrations",
]
