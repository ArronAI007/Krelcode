"""Communication contract negotiation."""

from __future__ import annotations

from typing import Mapping
from .communication import CommunicationContract, CommunicationCursorMode, CommunicationDelivery, CommunicationNegotiation, CommunicationOrderScope, CommunicationSemantics

__all__ = [
    "negotiate_communication_contract",
]

def negotiate_communication_contract(
    remote: CommunicationContract | Mapping[str, object] | None,
    requested: CommunicationContract | Mapping[str, object] | None = None,
    *,
    selected_update_mode: str = "",
) -> CommunicationNegotiation:
    remote_contract = (
        remote if isinstance(remote, CommunicationContract)
        else CommunicationContract.from_dict(remote))
    requested_contract = (
        requested if isinstance(requested, CommunicationContract)
        else CommunicationContract.from_dict(requested))
    reasons: list[str] = []
    requested_semantics = CommunicationSemantics(
        requested_contract.semantics)
    remote_semantics = CommunicationSemantics(remote_contract.semantics)
    semantics = (
        requested_semantics
        if requested_semantics.level <= remote_semantics.level
        else remote_semantics)
    if semantics != requested_semantics:
        reasons.append("semantics_downgraded")
    requested_order = CommunicationOrderScope(
        requested_contract.order_scope)
    remote_order = CommunicationOrderScope(remote_contract.order_scope)
    order_scope = (
        requested_order
        if requested_order.level <= remote_order.level
        else remote_order)
    if order_scope != requested_order:
        reasons.append("order_scope_downgraded")
    delivery = CommunicationDelivery.AT_MOST_ONCE if (
        CommunicationDelivery.AT_MOST_ONCE in {
            requested_contract.delivery, remote_contract.delivery}
    ) else CommunicationDelivery.AT_LEAST_ONCE
    if delivery != requested_contract.delivery:
        reasons.append("delivery_downgraded")
    requested_cursor = CommunicationCursorMode(
        requested_contract.cursor_mode)
    remote_cursor = CommunicationCursorMode(remote_contract.cursor_mode)
    cursor_mode = CommunicationCursorMode.NONE
    if requested_cursor is not CommunicationCursorMode.NONE:
        if remote_cursor is CommunicationCursorMode.NONE:
            cursor_mode = remote_cursor
            reasons.append("cursor_unavailable")
        else:
            cursor_mode = remote_cursor
    else:
        cursor_mode = requested_cursor
    supports_snapshot = bool(
        remote_contract.supports_snapshot
        if not requested_contract.supports_snapshot
        else (
            requested_contract.supports_snapshot
            and remote_contract.supports_snapshot))
    if (
        requested_contract.supports_snapshot
        and not supports_snapshot
    ):
        reasons.append("snapshot_unavailable")
    effective = CommunicationContract(
        contract_id=remote_contract.contract_id,
        version=min(
            requested_contract.version, remote_contract.version),
        semantics=semantics,
        order_scope=order_scope,
        delivery=delivery,
        dedup_scope=(
            remote_contract.dedup_scope
            or requested_contract.dedup_scope),
        cursor_mode=cursor_mode,
        task_retention_seconds=_bounded_retention(
            requested_contract.task_retention_seconds,
            remote_contract.task_retention_seconds,
        ),
        event_retention_seconds=_bounded_retention(
            requested_contract.event_retention_seconds,
            remote_contract.event_retention_seconds,
        ),
        callback_ttl_seconds=_bounded_retention(
            requested_contract.callback_ttl_seconds,
            remote_contract.callback_ttl_seconds,
        ),
        supports_snapshot=supports_snapshot,
        backpressure_mode=remote_contract.backpressure_mode,
        max_inflight=_bounded_limit(
            requested_contract.max_inflight,
            remote_contract.max_inflight,
        ),
        metadata={
            **dict(remote_contract.metadata),
            "requested_contract_digest": requested_contract.digest,
            "remote_contract_digest": remote_contract.digest,
        },
    )
    return CommunicationNegotiation(
        requested_contract=requested_contract,
        remote_contract=remote_contract,
        effective_contract=effective,
        compatible=not reasons,
        reasons=tuple(reasons),
        selected_update_mode=selected_update_mode,
    )


def _bounded_retention(requested: float, remote: float) -> float:
    values = [value for value in (requested, remote) if value > 0.0]
    return min(values) if values else 0.0


def _bounded_limit(requested: int, remote: int) -> int:
    values = [value for value in (requested, remote) if value > 0]
    return min(values) if values else 0
