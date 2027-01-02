"""Apply risk-selected external verification levels to acceptance."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Mapping, Optional, Sequence

from krelcode.contracts.acceptance import AcceptanceResult, AcceptanceStatus
from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.loop import Observation, ObservationSource, ObservationStatus
from krelcode.contracts.verification import VerificationLevel, VerificationPolicy, VerificationRequest, VerificationResult, VerifierPort
from .verification import (
    FactGroundingEngine,
    FactGroundingReport,
    _DEFAULT_GROUNDING_TTL_SECONDS,
)


async def apply_verification_policy(
    *,
    result: AcceptanceResult,
    request: ApplicationRequest,
    turn_id: str,
    final_response: str,
    ports: Optional[
        Mapping[VerificationLevel | str, VerifierPort]
    ] = None,
) -> AcceptanceResult:
    policy = VerificationPolicy.for_request(request)
    resolved_ports = {
        VerificationLevel(key): value
        for key, value in (ports or {}).items()
    }
    checks = list(result.checks)
    evidence = list(result.evidence)
    reasons: list[str] = []
    verifier_results: list[dict[str, object]] = []
    status = result.status
    external_levels = (
        VerificationLevel.INDEPENDENT_MODEL,
        VerificationLevel.HUMAN,
    )
    for level in external_levels:
        if level not in policy.required_levels:
            continue
        verifier = resolved_ports.get(level)
        if verifier is None:
            status = (
                AcceptanceStatus.NEEDS_REVIEW
                if status is AcceptanceStatus.PASSED else status
            )
            reasons.append(f"{level.value} verifier is not configured")
            continue
        verification = await verifier.verify(VerificationRequest(
            turn_id=turn_id,
            level=level,
            goal=request.goal,
            final_response=final_response,
            checks=result.checks,
            evidence=result.evidence,
            policy=policy,
            metadata={
                "contract_goal": request.goal,
                "acceptance_status": result.status.value,
            },
        ))
        checks.extend(verification.checks)
        evidence.extend(verification.evidence)
        verifier_results.append({
            "level": VerificationLevel(verification.level).value,
            "verifier_id": verification.verifier_id,
            "status": AcceptanceStatus(verification.status).value,
            "reason": verification.reason,
        })
        if verification.status is AcceptanceStatus.FAILED:
            status = AcceptanceStatus.FAILED
        elif (
            verification.status is AcceptanceStatus.NEEDS_REVIEW
            and status is AcceptanceStatus.PASSED
        ):
            status = AcceptanceStatus.NEEDS_REVIEW
        if verification.reason:
            reasons.append(verification.reason)
    metadata = {
        **dict(result.metadata),
        "verification_policy": policy.to_dict(),
        "verifier_chain": [
            item.value for item in policy.required_levels
        ],
        "configured_verifiers": [
            item.value for item in resolved_ports
        ],
        "verifier_results": verifier_results,
    }
    return replace(
        result,
        status=status,
        checks=tuple(checks),
        evidence=tuple(evidence),
        reason=(
            result.reason
            if result.status is not AcceptanceStatus.PASSED
            else "; ".join(reasons)
        ),
        metadata=metadata,
    )

async def run_step_fact_grounding(
    host: object,
    *,
    step: int,
    turn_id: str,
    assistant_text: str,
) -> FactGroundingReport:
    """Check assistant claims and record one content-light observation."""
    tool_context = getattr(host, "tool_context", None)
    workspace_root = getattr(tool_context, "workspace_root", None)
    if workspace_root is None:
        workspace_root = getattr(
            getattr(getattr(host, "_turn_tool_context", None), "workspace_root", None),
            "workspace_root", None)
    memory = getattr(host, "memory_store", None)
    if memory is None:
        memory = getattr(
            getattr(getattr(host, "services", None), "session", None),
            "memory", None)
    memory_entries: tuple[object, ...] = ()
    if memory is not None and callable(getattr(memory, "list", None)):
        try:
            memory_entries = tuple(memory.list(limit=0))
        except Exception:
            memory_entries = ()
    history = tuple(getattr(host, "history", ()) or ())
    engine = FactGroundingEngine(
        workspace_root,
        ttl_seconds=float(getattr(memory, "ttl_seconds", _DEFAULT_GROUNDING_TTL_SECONDS))
        if memory is not None else _DEFAULT_GROUNDING_TTL_SECONDS,
    )
    report = engine.check(
        assistant_text or "",
        history=history,
        memory_entries=memory_entries,
        step=step,
        turn_id=turn_id,
    )
    try:
        setattr(host, "_last_fact_grounding", report)
    except Exception:
        pass
    recorder = getattr(host, "_record_observation", None)
    if callable(recorder) and report.verifications:
        observation = Observation(
            observation_id=f"obs-fact-{turn_id}-{step}",
            turn_id=turn_id,
            source=ObservationSource.SYSTEM,
            kind="fact.grounding",
            status=(
                ObservationStatus.ERROR
                if report.needs_review else ObservationStatus.OK),
            summary=(
                f"fact grounding: supported={report.supported_count} "
                f"opposed={report.opposed_count} missing={report.missing_count}"
            ),
            data=report.to_dict(),
            trust="trusted",
            requires_validation=False,
            evidence_ids=tuple(
                evidence_id
                for item in report.verifications
                for evidence_id in item.evidence.evidence_ids
            )[:32],
        )
        try:
            await recorder(observation)
        except Exception:
            pass
    return report


L2_MAX_VERIFICATIONS_PER_TURN = 2
L2_LONG_CHAIN_STEP_INTERVAL = 8
L2_TRIGGERS = frozenset({
    "high_risk",
    "conflict",
    "low_confidence",
    "long_chain_checkpoint",
})


def _tool_irreversible(host: object, tool_call: object | None) -> bool:
    if tool_call is None:
        return False
    name = str(getattr(tool_call, "name", "") or "")
    getter = getattr(host, "_current_tool_pool", None)
    if not callable(getter):
        return False
    try:
        pool = getter()
        descriptor = pool.descriptor(name) if hasattr(pool, "descriptor") else None
    except Exception:
        return True
    if descriptor is None:
        return False
    contract = getattr(descriptor, "side_effect", None)
    if contract is None:
        return not bool(getattr(descriptor, "read_only", False))
    metadata = getattr(contract, "metadata", {})
    meta = metadata if isinstance(metadata, Mapping) else {}
    if meta.get("irreversible") is True:
        return True
    declared = str(meta.get("reversibility") or "").strip().lower()
    if declared == "irreversible":
        return True
    if declared in {"reversible", "compensable"}:
        return False
    kind = str(getattr(contract, "kind", "none") or "none").lower()
    if kind == "none":
        return False
    if bool(getattr(contract, "replay_safe", False)) and bool(
            getattr(contract, "idempotent", False)):
        return False
    if kind == "file_mutation" and str(
            getattr(contract, "compensation", "") or "").strip():
        return False
    return True


def select_l2_triggers(
    *,
    step: int,
    fact_report: object,
    confidence_low: bool = False,
    irreversible: bool = False,
    long_chain_interval: int = L2_LONG_CHAIN_STEP_INTERVAL,
) -> tuple[str, ...]:
    triggers: list[str] = []
    if int(getattr(fact_report, "high_risk_missing_count", 0) or 0) > 0 or irreversible:
        triggers.append("high_risk")
    if int(getattr(fact_report, "opposed_count", 0) or 0) > 0:
        triggers.append("conflict")
    if confidence_low:
        triggers.append("low_confidence")
    if (
        long_chain_interval > 0
        and int(step) > 0
        and int(step) % int(long_chain_interval) == 0
    ):
        triggers.append("long_chain_checkpoint")
    return tuple(triggers)


def _resolve_verifier(
    host: object,
) -> object | None:
    ports = getattr(host, "verification_ports", {})
    if not isinstance(ports, Mapping):
        return None
    for key in (
        VerificationLevel.INDEPENDENT_MODEL,
        VerificationLevel.INDEPENDENT_MODEL.value,
        "independent_model",
    ):
        raw_verifier = ports.get(key)
        if raw_verifier is not None and callable(
                getattr(raw_verifier, "verify", None)):
            found: object = raw_verifier
            return found
    return None


async def _record_l2(
    host: object,
    *,
    turn_id: str,
    step: int,
    triggers: Sequence[str],
    status: str,
    summary: str,
    data: Mapping[str, object],
) -> None:
    recorder = getattr(host, "_record_observation", None)
    if not callable(recorder):
        return
    observation = Observation(
        observation_id=f"obs-l2-{turn_id}-{step}-{','.join(triggers)}",
        turn_id=turn_id,
        source=ObservationSource.SYSTEM,
        kind="verification.l2",
        status=(
            ObservationStatus.OK
            if status in {
                "ok", "passed", "verifier_not_configured", "budget_exhausted",
            } else ObservationStatus.ERROR),
        summary=summary,
        data={
            "advisory_only": True,
            "authoritative": False,
            "blocking": False,
            "step": step,
            "triggers": list(triggers),
            "status": status,
            **dict(data),
        },
        trust="derived",
        requires_validation=True,
    )
    try:
        await recorder(observation)
    except Exception:
        pass


async def maybe_run_l2_verification(
    host: object,
    runner: object,
    *,
    step: int,
    turn_id: str,
    assistant: object,
    fact_report: object,
) -> VerificationResult | None:
    """Risk-triggered, budgeted, non-authoritative independent verification."""
    tool_calls = tuple(getattr(assistant, "tool_calls", ()) or ())
    irreversible = any(
        _tool_irreversible(host, tool_call) for tool_call in tool_calls)
    confidence_low = bool(
        int(getattr(runner, "_confidence_fallback_count", 0) or 0) > 0
        or int(getattr(runner, "_confidence_gate_counter", 0) or 0) > 0
        or getattr(runner, "_confidence_fallback_pending", False))
    triggers = select_l2_triggers(
        step=step,
        fact_report=fact_report,
        confidence_low=confidence_low,
        irreversible=irreversible,
    )
    if not triggers:
        return None
    used = int(getattr(runner, "_l2_verification_count", 0) or 0)
    budget = int(getattr(
        host, "l2_verification_budget", L2_MAX_VERIFICATIONS_PER_TURN) or 0)
    budget = max(0, min(budget, L2_MAX_VERIFICATIONS_PER_TURN))
    if used >= budget:
        await _record_l2(
            host, turn_id=turn_id, step=step, triggers=triggers,
            status="budget_exhausted",
            summary="L2 verification budget exhausted; skipped",
            data={"budget": budget, "used": used},
        )
        return None
    verifier = _resolve_verifier(host)
    verify_fn = getattr(verifier, "verify", None) if verifier is not None else None
    if not callable(verify_fn):
        return None
    setattr(runner, "_l2_verification_count", used + 1)
    goal = str(getattr(
        getattr(host, "application_request", None), "goal", "") or "")
    request = VerificationRequest(
        turn_id=turn_id,
        level=VerificationLevel.INDEPENDENT_MODEL,
        goal=goal,
        final_response=str(getattr(assistant, "content", "") or ""),
        metadata={
            "authoritative": False,
            "blocking": False,
            "advisory_only": True,
            "l2_triggers": list(triggers),
            "l2_budget": budget,
            "l2_used": used + 1,
            "step": step,
        },
    )
    try:
        result = await verify_fn(request)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        await _record_l2(
            host, turn_id=turn_id, step=step, triggers=triggers,
            status="error",
            summary=f"L2 verifier failed: {type(exc).__name__}",
            data={"verifier_id": type(verifier).__name__,
                  "error_type": type(exc).__name__},
        )
        return None
    if not isinstance(result, VerificationResult):
        await _record_l2(
            host, turn_id=turn_id, step=step, triggers=triggers,
            status="error", summary="L2 verifier returned invalid result",
            data={"error_type": type(result).__name__},
        )
        return None
    await _record_l2(
        host, turn_id=turn_id, step=step, triggers=triggers,
        status=str(getattr(result, "status", "ok")).split(".")[-1].lower(),
        summary="L2 independent verification advisory result",
        data={
            "verifier_id": str(getattr(result, "verifier_id", "")),
            "result_status": str(getattr(result, "status", "")),
            "reason": str(getattr(result, "reason", ""))[:240],
            "result_metadata": dict(getattr(result, "metadata", {}) or {}),
        },
    )
    return result


__all__ = [
    "L2_LONG_CHAIN_STEP_INTERVAL",
    "L2_MAX_VERIFICATIONS_PER_TURN",
    "L2_TRIGGERS",
    "apply_verification_policy",
    "maybe_run_l2_verification",
    "run_step_fact_grounding",
    "select_l2_triggers",
]
