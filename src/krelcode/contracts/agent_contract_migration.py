"""Load-time migration of persisted ``AgentContract`` records.

Durable records embed a frozen ``AgentContract`` that is re-validated when it is
loaded: the hash and id are recomputed and any mismatch is rejected.  That is the
property that makes a frozen contract trustworthy, but it also means *relabelling*
a contract — for example the risk-approval rule injection added in 0.81.0 — turns
every record written by an older build into an unreadable one.

This module draws the line the runtime needs:

* **identity-only** drift (``contract_hash`` / ``contract_id`` /
  ``schema_version`` / ``metadata``) is migrated, because every semantic input
  still parses and the recomputed identity provably covers the same payload;
* **anything else** is not migrated.  A record whose authority, budget,
  deliverables, intent or inputs cannot be parsed — or that was written by a
  *newer* schema than this build understands — stays unreadable and remains the
  runtime's (and ``krelcode doctor``'s) fail-closed path.

The migration never widens permission: the recomputed hash is derived from the
same ``authority``/``intent``/``inputs``/``deliverables`` values, so a downgrade
or escalation cannot be smuggled in through a migration.
"""

from __future__ import annotations

import json
from typing import Mapping

from .agent import AGENT_CONTRACT_SCHEMA_VERSION, AgentContract

__all__ = [
    "AGENT_CONTRACT_IDENTITY_FIELDS",
    "AgentContractMigration",
    "migrate_agent_contract",
]

# Fields a migration may change.  Everything else must survive byte-identically.
AGENT_CONTRACT_IDENTITY_FIELDS = frozenset({
    "contract_hash",
    "contract_id",
})

# Semantic payload compared byte-for-byte (canonical JSON) before and after a
# migration. A difference means the raw record was not a faithful projection of a
# contract — an older build may have written it, or it may be corrupt — so the
# caller must fail closed rather than adopt a guessed semantic.
_SEMANTIC_FIELDS = (
    "intent",
    "principal",
    "harness_release",
    "sandbox",
    "inputs",
    "deliverables",
    "authority",
    "enforce_acceptance",
    "max_verification_attempts",
    "max_recovery_attempts",
)

_IDENTITY_ERRORS = ("contract_hash 不匹配", "contract_id 不匹配")

# Legacy identity aliases from the former shared/workspace edition were removed
# from the personal model.  Legacy local records may still carry local default
# aliases; drop only those unknown local aliases so the recomputed identity can
# be verified.  Any non-local legacy value is refused: silently collapsing it to
# local would change authority semantics.
_PRINCIPAL_FIELDS = frozenset({
    "principal_id", "auth_method", "scopes", "metadata",
})
_LEGACY_LOCAL_IDENTITY_VALUES = frozenset({
    "", "local", "default", "personal", "none",
})


class AgentContractMigration:
    """Outcome of :func:`migrate_agent_contract`."""

    __slots__ = ("mapping", "reasons")

    def __init__(
        self,
        mapping: Mapping[str, object],
        reasons: tuple[str, ...],
    ) -> None:
        self.mapping = mapping
        self.reasons = reasons

    @property
    def migrated(self) -> bool:
        return bool(self.reasons)


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _preserved(source: object, target: object) -> bool:
    """True when ``target`` reproduces every value ``source`` states.

    ``target`` may carry *extra* keys (a newer build emits fields the older
    record predates), but no value the record does state may be coerced, dropped
    or reordered — that is what would let a migration invent semantics.
    """
    if isinstance(source, Mapping):
        if not isinstance(target, Mapping):
            return False
        return all(
            key in target and _preserved(value, target[key])
            for key, value in source.items())
    if isinstance(source, (list, tuple)):
        if not isinstance(target, (list, tuple)) or len(source) != len(target):
            return False
        return all(_preserved(a, b) for a, b in zip(source, target))
    return source == target


def _stored_version(raw: Mapping[str, object]) -> int:
    try:
        return int(str(raw.get("schema_version") or 0))
    except (TypeError, ValueError):
        return 0


def _reasons_for(raw: Mapping[str, object], rebuilt: AgentContract) -> tuple[str, ...]:
    reasons: list[str] = []
    if str(raw.get("contract_hash") or ""):
        reasons.append("recomputed_contract_hash")
    if str(raw.get("contract_id") or ""):
        reasons.append("recomputed_contract_id")
    if _stored_version(raw) != rebuilt.schema_version:
        reasons.append(
            f"schema_version_{_stored_version(raw)}_to_{rebuilt.schema_version}")
    return tuple(reasons)


def migrate_agent_contract(
    raw: Mapping[str, object],
) -> AgentContractMigration:
    """Return a mapping ``AgentContract.from_dict`` accepts, plus its reasons.

    Raises ``ValueError`` when the record cannot be read as an ``AgentContract``
    at all, when it was written by a newer schema, or when a repair would change
    semantics.  Callers must treat those as unreadable (fail closed).
    """
    if _stored_version(raw) > AGENT_CONTRACT_SCHEMA_VERSION:
        raise ValueError(
            "AgentContract.schema_version 高于当前构建: "
            f"{_stored_version(raw)} > {AGENT_CONTRACT_SCHEMA_VERSION}")

    try:
        AgentContract.from_dict(dict(raw))
    except ValueError as exc:
        if not any(marker in str(exc) for marker in _IDENTITY_ERRORS):
            raise
    else:
        return AgentContractMigration(dict(raw), ())

    stripped = {
        key: value for key, value in raw.items()
        if key not in AGENT_CONTRACT_IDENTITY_FIELDS
    }
    try:
        rebuilt = AgentContract.from_dict(stripped)
    except ValueError as exc:  # cannot rebuild → genuinely unreadable
        raise ValueError(
            f"AgentContract 身份无法重算: {exc}") from exc

    preserved_raw, legacy_fields = _without_legacy_principal_fields(raw)
    reasons = list(_reasons_for(raw, rebuilt))
    reasons.extend(
        f"removed_legacy_principal_field:{field}" for field in legacy_fields)
    reasons_tuple = tuple(reasons)
    if not reasons_tuple:  # pragma: no cover - defensive
        raise ValueError("AgentContract 身份不一致但无可迁移字段")

    # The contract payload itself is untouched: only the derived identity is
    # recomputed, so the new hash covers exactly the same semantic inputs.
    migrated = rebuilt.to_dict()

    # The raw record must already be a faithful projection of a contract. If a
    # field had to be coerced (e.g. ``sandbox: "nope"`` becoming the default) the
    # migration would be inventing semantics, so refuse it.  Legacy local
    # legacy identity aliases are normalized away above and are not
    # treated as semantic payload.
    for field in _SEMANTIC_FIELDS:
        if not _preserved(
            preserved_raw.get(field), migrated.get(field)):
            raise ValueError(
                f"AgentContract.迁移无法保真字段: {field}")

    # Round-trip the migrated mapping: the new hash must verify against itself.
    try:
        confirmed = AgentContract.from_dict(migrated)
    except ValueError as exc:
        raise ValueError(
            f"AgentContract 迁移后的身份无法自校验: {exc}") from exc
    for field in _SEMANTIC_FIELDS:
        if getattr(confirmed, field) != getattr(rebuilt, field):
            raise ValueError(
                f"AgentContract 迁移会改变语义字段: {field}")

    return AgentContractMigration(migrated, reasons_tuple)


def _without_legacy_principal_fields(
    raw: Mapping[str, object],
) -> tuple[dict[str, object], tuple[str, ...]]:
    principal = raw.get("principal")
    if not isinstance(principal, Mapping):
        return dict(raw), ()
    normalized = dict(principal)
    removed: list[str] = []
    for field, value in principal.items():
        if field in _PRINCIPAL_FIELDS:
            continue
        text = str(value if value is not None else "").strip().lower()
        if text not in _LEGACY_LOCAL_IDENTITY_VALUES:
            raise ValueError(
                "AgentContract.迁移无法保真字段: "
                f"principal.{field}={value!r}")
        normalized.pop(field, None)
        removed.append(str(field))
    if not removed:
        return dict(raw), ()
    updated = dict(raw)
    updated["principal"] = normalized
    return updated, tuple(removed)
