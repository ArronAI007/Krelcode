"""Deterministic global token policy for context layers."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from types import MappingProxyType
from dataclasses import replace
from typing import Mapping, Sequence, cast

from krelcode.contracts.budget import BudgetDimension
from krelcode.contracts.degradation import (
    DegradationLevel,
    ResourcePressureAction,
    ResourcePressureDecision,
    ResourcePressurePolicy,
    ResourcePressureSnapshot,
    apply_feature_degradation,
)
from krelcode.core.context_events import ResourcePressureDecided
from ...agent.context.context_contracts import (
    CATEGORY_KNOWLEDGE,
    CATEGORY_MEMORY,
    CATEGORY_RUNTIME,
    CATEGORY_SYSTEM,
    CATEGORY_WORKSPACE,
    CATEGORY_ORDER,
    ContextLayer,
)
from krelcode.contracts.context_manifest import ContextPolicyIdentity

@dataclass(frozen=True)
class ContextBudgetDecision:
    layer_id: str
    category: str
    tokens: int
    selected: bool
    reason: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "layer_id": self.layer_id,
            "category": self.category,
            "tokens": self.tokens,
            "selected": self.selected,
            "reason": self.reason,
        }

@dataclass(frozen=True)
class ContextBudgetPolicy:
    max_tokens: int = 16_000
    category_caps: Mapping[str, int] = field(default_factory=lambda: {
        CATEGORY_SYSTEM: 0,
        CATEGORY_WORKSPACE: 3_500,
        CATEGORY_KNOWLEDGE: 1_800,
        CATEGORY_MEMORY: 1_200,
        CATEGORY_RUNTIME: 2_000,
    })
    required_categories: tuple[str, ...] = (
        CATEGORY_SYSTEM,
        CATEGORY_WORKSPACE,
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "max_tokens", max(256, int(self.max_tokens)))
        object.__setattr__(
            self,
            "category_caps",
            MappingProxyType({
                str(key): max(0, int(value))
                for key, value in self.category_caps.items()
            }),
        )
        object.__setattr__(
            self,
            "required_categories",
            tuple(dict.fromkeys(
                str(item) for item in self.required_categories
            )),
        )

    def apply(
        self,
        layers: Sequence[ContextLayer],
    ) -> tuple[tuple[ContextLayer, ...], tuple[ContextBudgetDecision, ...]]:
        selected: list[ContextLayer] = []
        decisions: list[ContextBudgetDecision] = []
        total = 0
        by_category: dict[str, int] = {}
        for layer in layers:
            tokens = layer.tokens
            cap = self.category_caps.get(layer.category, 0)
            category_tokens = by_category.get(layer.category, 0)
            required = layer.category in self.required_categories
            reason = ""
            if (
                not required
                and cap > 0
                and category_tokens + tokens > cap
            ):
                reason = f"category-cap:{layer.category}:{cap}"
            elif not required and total + tokens > self.max_tokens:
                reason = f"total-cap:{self.max_tokens}"
            if reason:
                decisions.append(ContextBudgetDecision(
                    layer_id=layer.id,
                    category=layer.category,
                    tokens=tokens,
                    selected=False,
                    reason=reason,
                ))
                continue
            selected.append(layer)
            total += tokens
            by_category[layer.category] = category_tokens + tokens
            decisions.append(ContextBudgetDecision(
                layer_id=layer.id,
                category=layer.category,
                tokens=tokens,
                selected=True,
            ))
        return tuple(selected), tuple(decisions)

@dataclass(frozen=True)
class ContextPolicy:
    policy_id: str = "krelcode-context"
    version: str = "1"
    category_order: tuple[str, ...] = CATEGORY_ORDER
    retrieval_scopes: tuple[str, ...] = (
        "global", "project", "user",
        "session", "task",
    )
    tool_disclosure: str = "progressive"
    compression_strategy: str = "structured_summary+budgeted_rehydration"
    sensitive_content_policy: str = "instruction-evidence-separation"
    budget_policy: ContextBudgetPolicy = field(
        default_factory=ContextBudgetPolicy)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "policy_id", str(self.policy_id or "").strip())
        object.__setattr__(
            self, "version", str(self.version or "").strip())
        if not self.policy_id or not self.version:
            raise ValueError("ContextPolicy 缺少 policy_id/version")
        object.__setattr__(
            self,
            "category_order",
            tuple(dict.fromkeys(str(item) for item in self.category_order)),
        )
        object.__setattr__(
            self,
            "retrieval_scopes",
            tuple(dict.fromkeys(str(item) for item in self.retrieval_scopes)),
        )
        for name in (
            "tool_disclosure", "compression_strategy",
            "sensitive_content_policy",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())

    def to_dict(self) -> dict[str, object]:
        return {
            "policy_id": self.policy_id,
            "version": self.version,
            "category_order": list(self.category_order),
            "retrieval_scopes": list(self.retrieval_scopes),
            "tool_disclosure": self.tool_disclosure,
            "compression_strategy": self.compression_strategy,
            "sensitive_content_policy": self.sensitive_content_policy,
            "budget_policy": {
                "max_tokens": self.budget_policy.max_tokens,
                "category_caps": dict(self.budget_policy.category_caps),
                "required_categories": list(
                    self.budget_policy.required_categories),
            },
        }

    def identity(self) -> ContextPolicyIdentity:
        payload = self.to_dict()
        digest = hashlib.sha256(json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()
        return ContextPolicyIdentity(
            policy_id=self.policy_id,
            version=self.version,
            digest=digest,
            configuration=payload,
        )

__all__ = [
    "ResourcePressureController",
    "ContextBudgetDecision",
    "ContextBudgetPolicy",
    "ContextPolicy",
]

class ResourcePressureController:
    """Unified resource pressure state machine for context + budget ratios."""

    _LADDER = (
        (ResourcePressureAction.FEATURE_REDUCTION,
         DegradationLevel.FEATURE_REDUCTION),
        (ResourcePressureAction.HUMAN_APPROVAL,
         DegradationLevel.HUMAN_APPROVAL),
        (ResourcePressureAction.STALE_CACHE,
         DegradationLevel.STALE_CACHE),
    )

    def __init__(self, policy: ResourcePressurePolicy | None = None) -> None:
        self.policy = policy or ResourcePressurePolicy()
        self._states: dict[str, dict[str, object]] = {}
        self.last_decision: ResourcePressureDecision | None = None

    def _state(self, turn_id: str) -> dict[str, object]:
        state = self._states.get(turn_id)
        if state is None:
            state = {
                "compaction_rounds": 0,
                "microcompact_tried": False,
                "compaction_exhausted": False,
                "model_fallback": False,
                "ladder_index": 0,
                "original_features": None,
                "original_disabled": None,
                "feature_reduced": False,
                "stale_cache_enabled": False,
                "stale_cache_previous": None,
                "human_asked": False,
                "human_approved": False,
                "human_required": False,
            }
            self._states[turn_id] = state
        return state

    def snapshot(
        self,
        host: object,
        *,
        step: int = 0,
    ) -> ResourcePressureSnapshot:
        policy = self.policy
        ledger = getattr(host, "budget_ledger", None)
        context_ratio = 0.0
        usage_ratio = getattr(host, "_current_context_usage_ratio", None)
        if callable(usage_ratio):
            try:
                context_ratio = max(
                    context_ratio, float(usage_ratio() or 0.0))
            except Exception:
                pass
        last_snapshot = getattr(host, "last_context_snapshot", None)
        budget_tokens = int(
            getattr(last_snapshot, "budget_tokens", 0) or 0)
        estimated = int(
            getattr(last_snapshot, "estimated_input_tokens", 0) or 0)
        if budget_tokens > 0:
            context_ratio = max(
                context_ratio, estimated / float(budget_tokens))
        token_ratio = cost_ratio = elapsed_ratio = 0.0
        step_ratio = tool_ratio = retry_ratio = 0.0
        if ledger is not None:
            try:
                ledger.snapshot()
            except Exception:
                pass
            token_getter = getattr(ledger, "token_budget_ratio", None)
            if callable(token_getter):
                try:
                    token_ratio = max(
                        token_ratio, float(token_getter() or 0.0))
                except Exception:
                    pass
            limits = getattr(ledger, "limits", {}) or {}
            usage = getattr(ledger, "usage", {}) or {}
            def ratio(dimension: BudgetDimension) -> float:
                limit = limits.get(dimension)
                if limit is None or float(limit) <= 0:
                    return 0.0
                return max(0.0, float(usage.get(dimension, 0.0))
                           / float(limit))
            token_ratio = max(token_ratio, ratio(BudgetDimension.TOKENS))
            cost_ratio = ratio(BudgetDimension.COST_USD)
            elapsed_ratio = ratio(BudgetDimension.ELAPSED_SECONDS)
            step_ratio = ratio(BudgetDimension.STEPS)
            tool_ratio = ratio(BudgetDimension.TOOL_CALLS)
            retry_limit = getattr(ledger, "retry_token_limit", None)
            if retry_limit and int(retry_limit) > 0:
                retry_ratio = max(
                    0.0,
                    float(getattr(ledger, "retry_tokens_used", 0) or 0)
                    / float(retry_limit),
                )
        failure_rate = 0.0
        runtime_state = getattr(host, "runtime_state", None)
        turn_state = getattr(runtime_state, "turn", None)
        failure_counts = getattr(turn_state, "failure_counts", None)
        if isinstance(failure_counts, dict) and failure_counts:
            limit = max(
                1, int(getattr(host, "repeat_failure_limit", 3) or 3))
            failure_rate = min(
                2.0, max(float(value) for value in failure_counts.values())
                / float(limit),
            )
        metadata = getattr(
            getattr(host, "application_request", None), "metadata", {})
        metadata = metadata if isinstance(metadata, dict) else {}
        priority = str(
            metadata.get("priority")
            or getattr(turn_state, "current_priority", "normal")
            or "normal").strip().lower()
        scheduling_class = str(
            metadata.get("scheduling_class")
            or getattr(turn_state, "current_scheduling_class", "normal")
            or "normal").strip().lower()
        trigger_ratio = (
            policy.low_priority_trigger_ratio
            if priority == "low" or scheduling_class == "background"
            else policy.trigger_ratio
        )
        ratios = {
            "context": context_ratio,
            "tokens": token_ratio,
            "cost_usd": cost_ratio,
            "elapsed_seconds": elapsed_ratio,
            "steps": step_ratio,
            "tool_calls": tool_ratio,
            "retry_tokens": retry_ratio,
            "failure_rate": failure_rate,
        }
        dominant = max(ratios, key=lambda key: ratios[key])
        pressure_ratio = max(ratios.values()) if ratios else 0.0
        return ResourcePressureSnapshot(
            pressure_ratio=pressure_ratio,
            dominant_dimension=dominant if pressure_ratio > 0 else "",
            context_ratio=context_ratio,
            token_ratio=token_ratio,
            cost_ratio=cost_ratio,
            elapsed_ratio=elapsed_ratio,
            step_ratio=step_ratio,
            tool_ratio=tool_ratio,
            retry_ratio=retry_ratio,
            failure_rate=failure_rate,
            trigger_ratio=trigger_ratio,
            critical_ratio=policy.critical_ratio,
            hard_ratio=policy.hard_ratio,
            exhausted=pressure_ratio >= policy.hard_ratio,
        )

    async def evaluate(
        self,
        host: object,
        *,
        step: int = 0,
    ) -> ResourcePressureDecision:
        turn_id = str(getattr(host, "_current_turn_id", "") or "")
        state = self._state(turn_id)
        before = self.snapshot(host, step=step)
        if before.pressure_ratio < before.trigger_ratio:
            restored = bool(state.get("model_fallback")) or bool(
                state.get("feature_reduced")) or bool(
                    state.get("stale_cache_enabled"))
            if restored:
                await self._restore(host, state)
                decision = ResourcePressureDecision(
                    action=ResourcePressureAction.STABLE,
                    degradation_level=DegradationLevel.NORMAL,
                    reason="resource headroom restored",
                    snapshot=before,
                    headroom_restored=True,
                )
                await self._emit(host, decision)
                self.last_decision = decision
                return decision
            decision = ResourcePressureDecision(
                action=ResourcePressureAction.STABLE,
                degradation_level=DegradationLevel.NORMAL,
                reason="resource pressure within budget",
                snapshot=before,
            )
            self.last_decision = decision
            return decision

        # Phase 1: proactive context compaction while headroom is still available.
        compaction_changed = False
        if (
            before.context_ratio >= before.trigger_ratio
            and int(str(state.get("compaction_rounds") or 0))
            < self.policy.max_compaction_rounds
        ):
            micro = getattr(host, "microcompact_tools", None)
            if callable(micro) and not state.get("microcompact_tried"):
                state["microcompact_tried"] = True
                try:
                    report = await micro(trigger="resource_pressure")
                    compaction_changed = bool(
                        getattr(report, "changed", False))
                except Exception:
                    compaction_changed = False
            after_micro = self.snapshot(host, step=step)
            if compaction_changed and after_micro.pressure_ratio < after_micro.trigger_ratio:
                decision = ResourcePressureDecision(
                    action=ResourcePressureAction.MICROCOMPACT,
                    degradation_level=DegradationLevel.NORMAL,
                    reason="tool microcompact restored context headroom",
                    snapshot=after_micro,
                    compaction_changed=True,
                    headroom_restored=True,
                )
                await self._emit(host, decision)
                self.last_decision = decision
                return decision
            compress = getattr(host, "compress_context", None)
            if callable(compress):
                try:
                    changed = bool(await compress(
                        force=True, focus="resource_pressure"))
                except Exception:
                    changed = False
                compaction_changed = compaction_changed or changed
                state["compaction_rounds"] = int(
                    str(state.get("compaction_rounds") or 0)) + 1
                if changed:
                    after_compact = self.snapshot(host, step=step)
                    if after_compact.pressure_ratio < after_compact.trigger_ratio:
                        decision = ResourcePressureDecision(
                            action=ResourcePressureAction.STRUCTURED_COMPACT,
                            degradation_level=DegradationLevel.NORMAL,
                            reason="structured compact restored context headroom",
                            snapshot=after_compact,
                            compaction_changed=True,
                            headroom_restored=True,
                        )
                        await self._emit(host, decision)
                        self.last_decision = decision
                        return decision
                    decision = ResourcePressureDecision(
                        action=ResourcePressureAction.STRUCTURED_COMPACT,
                        degradation_level=DegradationLevel.NORMAL,
                        reason="structured compact reduced tokens but not enough",
                        snapshot=after_compact,
                        compaction_changed=True,
                    )
                    await self._emit(host, decision)
                    self.last_decision = decision
                    state["compaction_exhausted"] = True
                    before = after_compact
                    # continue into ladder evaluation in the same decision pass
                else:
                    state["compaction_exhausted"] = True
        after_compact = self.snapshot(host, step=step)
        if after_compact.pressure_ratio < after_compact.trigger_ratio:
            await self._restore(host, state)
            decision = ResourcePressureDecision(
                action=ResourcePressureAction.STABLE,
                degradation_level=DegradationLevel.NORMAL,
                reason="resource headroom restored after compaction",
                snapshot=after_compact,
                compaction_changed=compaction_changed,
                headroom_restored=True,
            )
            await self._emit(host, decision)
            self.last_decision = decision
            return decision
        if after_compact.exhausted:
            decision = ResourcePressureDecision(
                action=ResourcePressureAction.FAIL_CLOSED,
                degradation_level=DegradationLevel.FAIL_CLOSED,
                reason="resource hard limit exhausted",
                snapshot=after_compact,
                compaction_changed=compaction_changed,
                requires_user=True,
                stop=True,
            )
            await self._emit(host, decision)
            self.last_decision = decision
            return decision
        # Phase 2: L1 model fallback / ordered degradation ladder.
        if not state.get("model_fallback"):
            state["model_fallback"] = True
            try:
                setattr(host, "_resource_pressure_active", True)
            except Exception:
                pass
            decision = ResourcePressureDecision(
                action=ResourcePressureAction.MODEL_FALLBACK,
                degradation_level=DegradationLevel.MODEL_FALLBACK,
                reason="resource pressure exceeded trigger; enabling model fallback",
                snapshot=after_compact,
                compaction_changed=compaction_changed,
                metadata={"dominant_dimension": after_compact.dominant_dimension},
            )
            await self._emit(host, decision)
            self.last_decision = decision
            return decision
        needs_escalation = (
            after_compact.pressure_ratio >= after_compact.critical_ratio
            or bool(state.get("compaction_exhausted"))
        )
        if not needs_escalation:
            decision = ResourcePressureDecision(
                action=ResourcePressureAction.MODEL_FALLBACK,
                degradation_level=DegradationLevel.MODEL_FALLBACK,
                reason="model fallback active; pressure below critical",
                snapshot=after_compact,
                compaction_changed=compaction_changed,
                metadata={"dominant_dimension": after_compact.dominant_dimension},
            )
            self.last_decision = decision
            return decision
        if not self.policy.dynamic_degradation:
            if after_compact.pressure_ratio < after_compact.hard_ratio:
                decision = ResourcePressureDecision(
                    action=ResourcePressureAction.MODEL_FALLBACK,
                    degradation_level=DegradationLevel.MODEL_FALLBACK,
                    reason="dynamic degradation disabled",
                    snapshot=after_compact,
                    compaction_changed=compaction_changed,
                )
                self.last_decision = decision
                return decision
        ladder_index = int(str(state.get("ladder_index") or 0))
        while ladder_index < len(self._LADDER):
            action, level = self._LADDER[ladder_index]
            ladder_index += 1
            state["ladder_index"] = ladder_index
            if action is ResourcePressureAction.MODEL_FALLBACK:
                state["model_fallback"] = True
                try:
                    setattr(host, "_resource_pressure_active", True)
                except Exception:
                    pass
                decision = ResourcePressureDecision(
                    action=action, degradation_level=level,
                    reason="resource pressure model fallback",
                    snapshot=after_compact,
                    compaction_changed=compaction_changed,
                )
                await self._emit(host, decision)
                self.last_decision = decision
                return decision
            if action is ResourcePressureAction.FEATURE_REDUCTION:
                applied = self._apply_feature_reduction(host, state)
                if applied:
                    decision = ResourcePressureDecision(
                        action=action, degradation_level=level,
                        reason="compaction insufficient; reducing optional features",
                        snapshot=after_compact,
                        compaction_changed=compaction_changed,
                        metadata={"profile": "reduced"},
                    )
                    await self._emit(host, decision)
                    self.last_decision = decision
                    return decision
                continue
            if action is ResourcePressureAction.HUMAN_APPROVAL:
                if not state.get("human_asked"):
                    state["human_asked"] = True
                    answer = await self._ask_human(host)
                    if answer == "partial":
                        decision = ResourcePressureDecision(
                            action=ResourcePressureAction.PARTIAL_DELIVERY,
                            degradation_level=level,
                            reason="user selected partial delivery at resource pressure",
                            snapshot=after_compact,
                            compaction_changed=compaction_changed,
                            requires_user=True, stop=True,
                        )
                        await self._emit(host, decision)
                        self.last_decision = decision
                        return decision
                    if answer == "cancel":
                        decision = ResourcePressureDecision(
                            action=ResourcePressureAction.FAIL_CLOSED,
                            degradation_level=DegradationLevel.FAIL_CLOSED,
                            reason="user cancelled at resource pressure",
                            snapshot=after_compact,
                            compaction_changed=compaction_changed,
                            requires_user=True, stop=True,
                        )
                        await self._emit(host, decision)
                        self.last_decision = decision
                        return decision
                    if answer == "continue":
                        state["human_approved"] = True
                    else:
                        state["human_required"] = True
                decision = ResourcePressureDecision(
                    action=action, degradation_level=level,
                    reason=(
                        "human approved degraded continuation"
                        if state.get("human_approved")
                        else "resource pressure requires human confirmation"
                    ),
                    snapshot=after_compact,
                    compaction_changed=compaction_changed,
                    requires_user=not bool(state.get("human_approved")),
                    metadata={
                        "human_approved": bool(state.get("human_approved")),
                        "headless": not bool(state.get("human_approved")),
                    },
                )
                await self._emit(host, decision)
                self.last_decision = decision
                return decision
            if action is ResourcePressureAction.STALE_CACHE:
                if await self._enable_stale_cache(host, state):
                    decision = ResourcePressureDecision(
                        action=action, degradation_level=level,
                        reason="resource pressure enables stale cache fallback",
                        snapshot=after_compact,
                        compaction_changed=compaction_changed,
                        metadata={"stale_cache": True},
                    )
                    await self._emit(host, decision)
                    self.last_decision = decision
                    return decision
                continue
        if after_compact.pressure_ratio >= after_compact.hard_ratio:
            decision = ResourcePressureDecision(
                action=ResourcePressureAction.FAIL_CLOSED,
                degradation_level=DegradationLevel.FAIL_CLOSED,
                reason="resource hard limit exhausted after degradation ladder",
                snapshot=after_compact,
                compaction_changed=compaction_changed,
                requires_user=True, stop=True,
            )
        else:
            decision = ResourcePressureDecision(
                action=ResourcePressureAction.PARTIAL_DELIVERY,
                degradation_level=DegradationLevel.HUMAN_APPROVAL,
                reason="degradation ladder insufficient; delivering partial result",
                snapshot=after_compact,
                compaction_changed=compaction_changed,
                requires_user=bool(state.get("human_required")),
                stop=True,
            )
        await self._emit(host, decision)
        self.last_decision = decision
        return decision
    async def _emit(
        self,
        host: object,
        decision: ResourcePressureDecision,
    ) -> None:
        emit = getattr(host, "_emit", None)
        if not callable(emit):
            return
        try:
            pending = emit(ResourcePressureDecided(
                action=ResourcePressureAction(decision.action).value,
                degradation_level=DegradationLevel(decision.degradation_level).value,
                reason=decision.reason,
                snapshot=decision.snapshot.to_dict(),
                compaction_changed=decision.compaction_changed,
                headroom_restored=decision.headroom_restored,
                requires_user=decision.requires_user,
                stop=decision.stop,
                metadata=dict(decision.metadata),
            ))
            if hasattr(pending, "__await__"):
                await pending
        except Exception:
            pass
    async def _ask_human(self, host: object) -> str:
        requester = getattr(host, "request_user_input", None)
        if not callable(requester):
            return ""
        try:
            answer = await requester(
                "资源压力已超过临界阈值，请选择继续降级、部分交付或取消。",
                ("continue", "partial", "cancel"),
                allow_free_text=False,
            )
        except Exception:
            return ""
        normalized = str(answer or "").strip().lower()
        return normalized if normalized in {
            "continue", "partial", "cancel"} else ""
    def _apply_feature_reduction(
        self,
        host: object,
        state: dict[str, object],
    ) -> bool:
        context = getattr(host, "_turn_tool_context", None)
        runtime = getattr(context, "runtime", None)
        if context is None or runtime is None:
            return False
        if not state.get("feature_reduced"):
            state["original_features"] = tuple(
                sorted(getattr(runtime, "features", ()) or ()))
            state["original_disabled"] = tuple(
                sorted(getattr(runtime, "disabled_tools", ()) or ()))
        features, disabled = apply_feature_degradation(
            "reduced",
            frozenset(getattr(runtime, "features", ()) or ()),
            frozenset(getattr(runtime, "disabled_tools", ()) or ()),
        )
        try:
            updated_runtime = replace(
                runtime, features=features, disabled_tools=disabled)
            setattr(host, "_turn_tool_context", replace(
                context, runtime=updated_runtime))
        except Exception:
            return False
        state["feature_reduced"] = True
        invalidate = getattr(host, "invalidate_tool_pool", None)
        if callable(invalidate):
            try:
                invalidate()
            except Exception:
                pass
        return True

    async def _enable_stale_cache(
        self,
        host: object,
        state: dict[str, object],
    ) -> bool:
        if not self.policy.allow_stale_cache:
            return False
        llm = getattr(host, "llm", None)
        if llm is None:
            services = getattr(host, "services", None)
            llm = getattr(getattr(services, "core", None), "llm", None)
        setter = getattr(llm, "set_fallback_enabled", None)
        if not callable(setter):
            return False
        try:
            if not state.get("stale_cache_enabled"):
                state["stale_cache_previous"] = getattr(
                    llm, "fallback_enabled", True)
            setter(True)
        except Exception:
            return False
        state["stale_cache_enabled"] = True
        return True

    async def _restore(
        self,
        host: object,
        state: dict[str, object],
    ) -> None:
        context = getattr(host, "_turn_tool_context", None)
        runtime = getattr(context, "runtime", None)
        original_features = state.get("original_features")
        original_disabled = state.get("original_disabled")
        if (
            state.get("feature_reduced")
            and context is not None
            and runtime is not None
            and original_features is not None
            and original_disabled is not None
        ):
            try:
                updated_runtime = replace(
                    runtime,
                    features=frozenset(cast(tuple[str, ...], original_features)),
                    disabled_tools=frozenset(cast(tuple[str, ...], original_disabled)),
                )
                setattr(host, "_turn_tool_context", replace(
                    context, runtime=updated_runtime))
                invalidate = getattr(host, "invalidate_tool_pool", None)
                if callable(invalidate):
                    invalidate()
            except Exception:
                pass
        if state.get("stale_cache_enabled"):
            llm = getattr(host, "llm", None)
            if llm is None:
                services = getattr(host, "services", None)
                llm = getattr(getattr(services, "core", None), "llm", None)
            setter = getattr(llm, "set_fallback_enabled", None)
            if callable(setter):
                try:
                    setter(bool(state.get(
                        "stale_cache_previous", True)))
                except Exception:
                    pass
        try:
            setattr(host, "_resource_pressure_active", False)
        except Exception:
            pass
        for key in (
            "compaction_rounds", "microcompact_tried", "compaction_exhausted",
            "model_fallback", "ladder_index", "feature_reduced",
            "stale_cache_enabled", "human_asked", "human_approved",
            "human_required",
        ):
            state[key] = False if key not in {
                "compaction_rounds", "ladder_index"} else 0
        state["original_features"] = None
        state["original_disabled"] = None
        state["stale_cache_previous"] = None
