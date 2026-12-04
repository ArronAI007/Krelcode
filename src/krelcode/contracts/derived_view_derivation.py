"""Derivations over ``derived_view`` contracts."""

from __future__ import annotations

from .derived_view import DerivedReadDecision, DerivedViewWatermark, EvidenceAuthorityKind, EvidenceFreshnessEnvelope, ReadConsistencyMode

__all__ = [
    "evaluate_derived_read",
    "evidence_freshness_envelope",
]

def evaluate_derived_read(
    watermark: DerivedViewWatermark,
    *,
    mode: ReadConsistencyMode | str,
    required_generation: int = 0,
    maximum_index_age_ms: int = 0,
) -> DerivedReadDecision:
    selected = ReadConsistencyMode(mode)
    stale = watermark.is_stale(maximum_age_ms=maximum_index_age_ms)
    if selected is ReadConsistencyMode.AUTHORITATIVE:
        return DerivedReadDecision(
            allowed=True,
            mode=selected,
            stale=stale,
            reason="authoritative-source-required",
            watermark=watermark,
        )
    if watermark.generation < max(0, int(required_generation)):
        return DerivedReadDecision(
            allowed=False,
            mode=selected,
            stale=True,
            reason="required-generation-not-ready",
            watermark=watermark,
        )
    if selected is ReadConsistencyMode.DERIVED_OK and stale:
        return DerivedReadDecision(
            allowed=False,
            mode=selected,
            stale=True,
            reason="derived-view-stale",
            watermark=watermark,
        )
    return DerivedReadDecision(
        allowed=True,
        mode=selected,
        stale=stale,
        reason="latest-available" if stale else "fresh",
        watermark=watermark,
    )

def evidence_freshness_envelope(
    *,
    authority_kind: EvidenceAuthorityKind | str,
    source_version: str = "",
    source_digest: str = "",
    decision: DerivedReadDecision | None = None,
    reason: str = "",
) -> EvidenceFreshnessEnvelope:
    if decision is None:
        return EvidenceFreshnessEnvelope(
            authority_kind=authority_kind,
            source_version=source_version,
            source_digest=source_digest,
            reason=reason,
        )
    watermark = decision.watermark
    return EvidenceFreshnessEnvelope(
        authority_kind=authority_kind,
        source_version=source_version,
        source_digest=source_digest or watermark.source_digest,
        source_watermark=watermark.source_watermark,
        view_id=watermark.view_id,
        index_generation=watermark.generation,
        indexed_at=watermark.indexed_at,
        index_age_ms=round(watermark.index_age_ms, 4),
        stale=decision.stale,
        consistency_mode=decision.mode,
        reason=reason or decision.reason,
    )
