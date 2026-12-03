"""Small deterministic ontology rule set and unified graph Evidence."""

from __future__ import annotations

import hashlib
from typing import Mapping, Sequence

from ..contracts.ontology import (
    OntologyEvidence,
    OntologyRuleContract,
    OntologyRuleKind,
    OntologyRuleResult,
    OntologyRuleStatus,
)
from krelcode.contracts.state_objects import SemanticEntityType, SemanticRelationType
from krelcode.contracts.state_semantics import ProjectSemanticEntity
from .code_graph import CodeGraphSnapshot, ImpactRecord


def _stable_digest(*values: str) -> str:
    return hashlib.sha256(
        "\0".join(values).encode("utf-8")).hexdigest()


def _rule_digest(rule_id: str, kind: str) -> str:
    return _stable_digest(rule_id, kind, "1")


DEFAULT_ONTOLOGY_RULES = (
    OntologyRuleContract(
        rule_id="impact-path-evidence",
        kind=OntologyRuleKind.IMPACT_PATHS_HAVE_EVIDENCE,
        version="1",
        owner="krelcode",
        source="builtin:code-ontology-v2",
        digest=_rule_digest(
            "impact-path-evidence",
            OntologyRuleKind.IMPACT_PATHS_HAVE_EVIDENCE.value,
        ),
        description="Every reported impact path has file, line and digest evidence.",
    ),
    OntologyRuleContract(
        rule_id="changed-symbol-has-test",
        kind=OntologyRuleKind.CHANGED_SYMBOL_HAS_TEST,
        version="1",
        owner="krelcode",
        source="builtin:code-ontology-v2",
        digest=_rule_digest(
            "changed-symbol-has-test",
            OntologyRuleKind.CHANGED_SYMBOL_HAS_TEST.value,
        ),
        description="Every eligible changed symbol has an incoming VERIFIES test.",
    ),
    OntologyRuleContract(
        rule_id="internal-imports-resolve",
        kind=OntologyRuleKind.INTERNAL_IMPORTS_RESOLVE,
        version="1",
        owner="krelcode",
        source="builtin:code-ontology-v2",
        digest=_rule_digest(
            "internal-imports-resolve",
            OntologyRuleKind.INTERNAL_IMPORTS_RESOLVE.value,
        ),
        description="No relative/internal import remains unresolved.",
    ),
)


def evaluate_ontology_rules(
    snapshot: CodeGraphSnapshot,
    targets: Sequence[ProjectSemanticEntity],
    impacted: Sequence[ImpactRecord],
    *,
    rules: Sequence[OntologyRuleContract] = DEFAULT_ONTOLOGY_RULES,
) -> tuple[OntologyRuleResult, ...]:
    entity_by_id = {
        entity.entity_id: entity for entity in snapshot.entities
    }
    results: list[OntologyRuleResult] = []
    for rule in rules:
        if not rule.enabled:
            continue
        kind = OntologyRuleKind(rule.kind)
        if kind is OntologyRuleKind.IMPACT_PATHS_HAVE_EVIDENCE:
            results.append(_impact_path_rule(rule, impacted))
        elif kind is OntologyRuleKind.CHANGED_SYMBOL_HAS_TEST:
            results.append(_changed_symbol_test_rule(
                rule, snapshot, targets, entity_by_id))
        else:
            results.append(_internal_import_rule(rule, snapshot))
    return tuple(results)


def build_ontology_evidence(
    targets: Sequence[ProjectSemanticEntity],
    impacted: Sequence[ImpactRecord],
    rules: Sequence[OntologyRuleContract],
    results: Sequence[OntologyRuleResult],
) -> tuple[OntologyEvidence, ...]:
    target_names = ", ".join(item.name for item in targets)
    evidence: list[OntologyEvidence] = []
    for record in impacted:
        if not record.path:
            continue
        relation_ids = tuple(item.relation_id for item in record.path)
        path_label = " <- ".join(
            f"{item.relation_type}:{item.source_entity_id}->"
            f"{item.target_entity_id}"
            for item in record.path
        )
        sources = tuple(dict.fromkeys(
            item.evidence_source for item in record.path
            if item.evidence_source
        ))
        lines = tuple(
            item.evidence_line for item in record.path
            if item.evidence_line > 0
        )
        digests = tuple(dict.fromkeys(
            item.evidence_digest for item in record.path
            if item.evidence_digest
        ))
        evidence.append(OntologyEvidence(
            evidence_id="path:" + _stable_digest(
                target_names,
                record.entity.entity_id,
                *relation_ids,
            )[:24],
            kind="relation-path",
            statement=(
                f"Impact from {target_names} reaches "
                f"{record.entity.name}: {path_label}"
            ),
            source=";".join(sources),
            line=lines[0] if lines else 0,
            digest=(
                digests[0] if len(digests) == 1 else
                _stable_digest(*digests) if digests else ""
            ),
            confidence=min(
                (item.confidence for item in record.path),
                default=0.0,
            ),
            relation_ids=relation_ids,
            metadata={
                "target": target_names,
                "affected_entity_id": record.entity.entity_id,
                "depth": record.depth,
            },
        ))
    contract_by_id = {item.rule_id: item for item in rules}
    for result in results:
        contract = contract_by_id.get(result.rule_id)
        evidence.append(OntologyEvidence(
            evidence_id="rule:" + _stable_digest(
                result.rule_id, result.statement)[:24],
            kind="rule-result",
            statement=result.statement,
            source=contract.source if contract is not None else "",
            digest=contract.digest if contract is not None else "",
            confidence=1.0,
            relation_ids=result.evidence_ids,
            rule_id=result.rule_id,
            metadata={
                "status": OntologyRuleStatus(result.status).value,
                "unknown_reason": result.unknown_reason,
            },
        ))
    return tuple(evidence)


def _impact_path_rule(
    rule: OntologyRuleContract,
    impacted: Sequence[ImpactRecord],
) -> OntologyRuleResult:
    if not impacted:
        return OntologyRuleResult(
            rule_id=rule.rule_id,
            status=OntologyRuleStatus.UNKNOWN,
            statement="No incoming impact path is available to validate.",
            unknown_reason="no-impact-path",
        )
    incomplete = tuple(
        record for record in impacted
        if (
            not record.path
            or any(
                not step.evidence_source
                or step.evidence_line <= 0
                or not step.evidence_digest
                for step in record.path
            )
        )
    )
    if incomplete:
        return OntologyRuleResult(
            rule_id=rule.rule_id,
            status=OntologyRuleStatus.FAIL,
            statement=(
                f"{len(incomplete)} impact path(s) lack complete evidence."),
            evidence_ids=tuple(
                step.relation_id
                for record in incomplete
                for step in record.path
            ),
        )
    return OntologyRuleResult(
        rule_id=rule.rule_id,
        status=OntologyRuleStatus.PASS,
        statement=(
            f"All {len(impacted)} impact paths contain file, line and digest."),
        evidence_ids=tuple(
            step.relation_id
            for record in impacted
            for step in record.path
        ),
    )


def _changed_symbol_test_rule(
    rule: OntologyRuleContract,
    snapshot: CodeGraphSnapshot,
    targets: Sequence[ProjectSemanticEntity],
    entity_by_id: Mapping[str, ProjectSemanticEntity],
) -> OntologyRuleResult:
    symbol_ids: set[str] = set()
    for target in targets:
        if target.entity_type in {
            SemanticEntityType.SYMBOL,
            SemanticEntityType.API,
        }:
            symbol_ids.add(target.entity_id)
        if target.entity_type is SemanticEntityType.MODULE:
            symbol_ids.update(
                relation.target_entity_id
                for relation in snapshot.relations
                if (
                    relation.source_entity_id == target.entity_id
                    and SemanticRelationType(relation.relation_type)
                    is SemanticRelationType.CONTAINS
                )
            )
    eligible = tuple(
        entity_by_id[entity_id]
        for entity_id in symbol_ids
        if (
            entity_id in entity_by_id
            and entity_by_id[entity_id].entity_type
            is SemanticEntityType.SYMBOL
            and not entity_by_id[entity_id].name.startswith("_")
        )
    )
    if not eligible:
        return OntologyRuleResult(
            rule_id=rule.rule_id,
            status=OntologyRuleStatus.UNKNOWN,
            statement="Target has no public symbols eligible for test linkage.",
            unknown_reason="no-eligible-symbol",
        )
    verify_relations = tuple(
        relation for relation in snapshot.relations
        if (
            SemanticRelationType(relation.relation_type)
            is SemanticRelationType.VERIFIES
            and relation.target_entity_id in {
                item.entity_id for item in eligible
            }
        )
    )
    verified = {
        relation.target_entity_id for relation in verify_relations
    }
    missing = tuple(
        item for item in eligible if item.entity_id not in verified)
    if missing:
        return OntologyRuleResult(
            rule_id=rule.rule_id,
            status=OntologyRuleStatus.FAIL,
            statement=(
                "Public symbols without VERIFIES evidence: "
                + ", ".join(item.name for item in missing)
            ),
            evidence_ids=tuple(item.entity_id for item in missing),
        )
    return OntologyRuleResult(
        rule_id=rule.rule_id,
        status=OntologyRuleStatus.PASS,
        statement=(
            f"All {len(eligible)} eligible target symbols have VERIFIES tests."),
        evidence_ids=tuple(
            relation.relation_id for relation in verify_relations),
    )


def _internal_import_rule(
    rule: OntologyRuleContract,
    snapshot: CodeGraphSnapshot,
) -> OntologyRuleResult:
    unresolved = snapshot.coverage.imports_unresolved
    if unresolved:
        return OntologyRuleResult(
            rule_id=rule.rule_id,
            status=OntologyRuleStatus.FAIL,
            statement=f"{unresolved} internal/relative import(s) are unresolved.",
        )
    return OntologyRuleResult(
        rule_id=rule.rule_id,
        status=OntologyRuleStatus.PASS,
        statement="All internal/relative imports are resolved.",
    )


__all__ = [
    "DEFAULT_ONTOLOGY_RULES",
    "build_ontology_evidence",
    "evaluate_ontology_rules",
]
