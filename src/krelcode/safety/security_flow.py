"""Provenance projection and deterministic outbound data controls."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence

from ..contracts.context_manifest import ContextManifest
from ..contracts.security_flow import (
    DataClassification,
    OutboundDataDecision,
    OutboundDataDisposition,
    OutboundDataGuardPort,
    OutboundDataPolicy,
    OutboundDataRequest,
    ProvenanceSourceRef,
    SecurityProvenance,
    SecuritySink,
    SensitiveDataInspectorPort,
)
from ..contracts.tool import (
    SideEffectKind,
    ToolDescriptor,
    ToolExecutionRuntime,
    ToolSource,
)
from ..core.redact import redact_obvious_secrets


_EXTERNAL_SINKS = frozenset({
    SecuritySink.NETWORK,
    SecuritySink.EXTERNAL_TOOL,
    SecuritySink.EXTERNAL_STATE,
    SecuritySink.SUBAGENT,
})
_UNTRUSTED_TRUST_LEVELS = frozenset({
    "contextual",
    "data",
    "mixed",
    "untrusted",
})


def build_security_provenance(
    manifest: ContextManifest | None,
    sinks: Iterable[SecuritySink | str] = (),
) -> SecurityProvenance:
    """Project context trust into a conservative action provenance record."""

    resolved_sinks = tuple(dict.fromkeys(
        SecuritySink(item) for item in sinks))
    if manifest is None:
        return SecurityProvenance(
            sinks=resolved_sinks,
            provenance_known=False,
            basis="context_manifest_missing",
        )
    untrusted: list[ProvenanceSourceRef] = []
    mixed = False
    for source in manifest.sources:
        trust = source.trust_level.lower()
        if trust == "mixed":
            mixed = True
        if trust not in _UNTRUSTED_TRUST_LEVELS:
            continue
        untrusted.append(ProvenanceSourceRef(
            source_type=source.source_type,
            source_id=source.source_id,
            trust_level=source.trust_level,
            scope=source.scope,
            content_hash=source.content_hash,
        ))
    return SecurityProvenance(
        sinks=resolved_sinks,
        sources=tuple(sorted(
            untrusted,
            key=lambda item: (
                item.source_type, item.source_id, item.content_hash),
        )),
        untrusted_present=bool(untrusted) or mixed,
        provenance_known=not mixed,
        context_manifest_id=manifest.model_call_id,
        context_manifest_digest=manifest.digest,
        basis="context_manifest",
    )


def sinks_for_tool(
    descriptor: ToolDescriptor | None,
    tool_name: str = "",
) -> tuple[SecuritySink, ...]:
    if descriptor is None:
        return ()
    output: list[SecuritySink] = []
    if descriptor.source is ToolSource.SUBAGENT:
        output.append(SecuritySink.SUBAGENT)
    runtime = descriptor.resolved_execution_runtime
    if runtime in {
        ToolExecutionRuntime.MCP,
        ToolExecutionRuntime.REMOTE,
    }:
        output.append(SecuritySink.EXTERNAL_TOOL)
    normalized_name = str(tool_name or "").lower()
    if normalized_name in {
        "web_fetch",
        "web_search",
        "browser_open",
        "browser_click",
        "browser_snapshot",
        "browser_download",
    }:
        output.append(SecuritySink.NETWORK)
    side_effect = SideEffectKind(descriptor.side_effect.kind)
    if side_effect is SideEffectKind.FILE_MUTATION:
        output.append(SecuritySink.FILE_WRITE)
    elif side_effect is SideEffectKind.PROCESS:
        output.append(SecuritySink.PROCESS)
    elif side_effect is SideEffectKind.NETWORK:
        output.append(SecuritySink.NETWORK)
    elif side_effect is SideEffectKind.EXTERNAL_STATE:
        output.append(SecuritySink.EXTERNAL_STATE)
    return tuple(dict.fromkeys(output))


def requires_step_up_for_provenance(
    provenance: SecurityProvenance,
    *,
    require_external: bool = True,
    require_process_or_write: bool = False,
) -> bool:
    if not provenance.untrusted_present:
        return False
    sinks = set(provenance.sinks)
    if require_external and bool(sinks & _EXTERNAL_SINKS):
        return True
    return bool(
        require_process_or_write
        and sinks & {SecuritySink.FILE_WRITE, SecuritySink.PROCESS}
    )


def tool_data_classification(
    descriptor: ToolDescriptor | None,
) -> DataClassification:
    value = str(
        getattr(descriptor, "data_sensitivity", "internal")
        or "internal"
    ).strip().lower()
    try:
        return DataClassification(value)
    except ValueError:
        return DataClassification.INTERNAL


class RuleBasedOutboundDataGuard(OutboundDataGuardPort):
    """Fail-closed local secret-flow guard with an optional enterprise DLP."""

    def __init__(
        self,
        *,
        policy: OutboundDataPolicy | None = None,
        inspector: SensitiveDataInspectorPort | None = None,
        forbidden_fragments: Sequence[str] = (),
    ) -> None:
        self.policy = policy or OutboundDataPolicy()
        self.inspector = inspector
        self.forbidden_fragments = tuple(
            item for item in (
                str(value).strip() for value in forbidden_fragments)
            if item
        )

    async def evaluate(
        self,
        request: OutboundDataRequest,
    ) -> OutboundDataDecision:
        classification = DataClassification(request.classification)
        if classification in self.policy.deny_classifications:
            return OutboundDataDecision(
                disposition=OutboundDataDisposition.DENY,
                reason=(
                    "outbound data classification is not permitted: "
                    f"{classification.value}"),
                matched_categories=(f"classification:{classification.value}",),
                evidence={
                    "channel": request.channel,
                    "destination": request.destination,
                    "policy": self.policy.to_dict(),
                },
            )
        if (
            request.provenance.untrusted_present
            and self.policy.deny_untrusted_to_network
            and request.channel in {
                "web_fetch", "web_search", "mcp_call", "remote_tool",
            }
        ):
            return OutboundDataDecision(
                disposition=OutboundDataDisposition.DENY,
                reason="untrusted context cannot directly drive network egress",
                matched_categories=("provenance:untrusted",),
                evidence={
                    "provenance": request.provenance.to_dict(),
                },
            )
        categories: list[str] = []
        if self.policy.deny_known_secret_patterns:
            text = _payload_text(request.payload)
            if redact_obvious_secrets(text) != text:
                categories.append("secret-pattern")
        for fragment in self.forbidden_fragments:
            if any(fragment in str(value) for value in _payload_values(
                request.payload
            )):
                categories.append("forbidden-fragment")
                break
        if self.inspector is not None:
            try:
                categories.extend(
                    str(item)
                    for item in await self.inspector.classify(request)
                    if str(item).strip()
                )
            except Exception as exc:
                return OutboundDataDecision(
                    disposition=OutboundDataDisposition.DENY,
                    reason=(
                        "enterprise outbound data inspector failed: "
                        f"{type(exc).__name__}"),
                    matched_categories=("inspector-error",),
                    evidence={
                        "channel": request.channel,
                        "destination": request.destination,
                    },
                )
        categories = list(dict.fromkeys(categories))
        if categories:
            return OutboundDataDecision(
                disposition=OutboundDataDisposition.DENY,
                reason=(
                    "outbound payload matched sensitive-data policy: "
                    + ", ".join(categories)),
                matched_categories=tuple(categories),
                evidence={
                    "channel": request.channel,
                    "destination": request.destination,
                    "classification": classification.value,
                },
            )
        if classification in self.policy.approval_classifications:
            return OutboundDataDecision(
                disposition=OutboundDataDisposition.REQUIRE_APPROVAL,
                reason=(
                    "outbound data classification requires approval: "
                    f"{classification.value}"),
                matched_categories=(f"classification:{classification.value}",),
                evidence={
                    "channel": request.channel,
                    "destination": request.destination,
                },
            )
        return OutboundDataDecision(
            disposition=OutboundDataDisposition.ALLOW,
            evidence={
                "channel": request.channel,
                "destination": request.destination,
                "classification": classification.value,
                "untrusted_provenance": request.provenance.untrusted_present,
            },
        )


async def evaluate_outbound(
    guard: OutboundDataGuardPort | None,
    *,
    channel: str,
    destination: str,
    payload: Mapping[str, object],
    tool_name: str,
    task_id: str = "",
    environment_id: str = "",
    classification: DataClassification | str = DataClassification.INTERNAL,
    provenance: SecurityProvenance | None = None,
) -> OutboundDataDecision:
    request = OutboundDataRequest(
        channel=channel,
        destination=destination,
        payload=payload,
        classification=classification,
        tool_name=tool_name,
        task_id=task_id,
        environment_id=environment_id,
        provenance=provenance or SecurityProvenance(),
    )
    return await (guard or RuleBasedOutboundDataGuard()).evaluate(request)


def _payload_values(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, Mapping):
        output: list[str] = []
        for key, item in value.items():
            output.append(str(key))
            output.extend(_payload_values(item))
        return tuple(output)
    if isinstance(value, (list, tuple)):
        return tuple(
            text
            for item in value
            for text in _payload_values(item)
        )
    if value is None:
        return ()
    return (str(value),)


def _payload_text(value: Mapping[str, object]) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


__all__ = [
    "RuleBasedOutboundDataGuard",
    "build_security_provenance",
    "evaluate_outbound",
    "requires_step_up_for_provenance",
    "sinks_for_tool",
    "tool_data_classification",
]
