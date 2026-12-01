"""Permission-first catalog filtering over state-object manifests."""

from __future__ import annotations

from typing import Sequence

from ..contracts.catalog import CatalogQuery, MetadataVisibility
from ..contracts.state_objects import (
    StateObjectKind,
    StateObjectManifest,
    StateObjectStatus,
)


def query_catalog(
    manifests: Sequence[StateObjectManifest],
    query: CatalogQuery,
) -> tuple[StateObjectManifest, ...]:
    object_ids = set(query.object_ids)
    kinds = set(query.kinds)
    statuses = set(query.statuses)
    sensitivities = set(query.sensitivity)
    source_systems = set(query.source_systems)
    policy_ids = set(query.policy_ids)
    tags = set(query.tags)
    selected: list[StateObjectManifest] = []
    for item in manifests:
        if object_ids and item.object_id not in object_ids:
            continue
        if kinds and str(StateObjectKind(item.object_kind).value) not in kinds:
            continue
        if statuses and str(StateObjectStatus(item.status).value) not in statuses:
            continue
        if not query.include_expired and item.expired:
            continue
        if sensitivities and item.sensitivity not in sensitivities:
            continue
        if source_systems and item.source_system not in source_systems:
            continue
        if policy_ids and not policy_ids.intersection(
            policy.policy_id for policy in item.policy_refs
        ):
            continue
        item_tags = item.metadata.get("tags", ())
        item_tag_set = {
            str(tag) for tag in item_tags
        } if isinstance(item_tags, (list, tuple, set)) else set()
        if tags and not tags.issubset(item_tag_set):
            continue
        for field in (
            "tenant_id",
            "project_id",
            "workspace_id",
        ):
            expected = str(getattr(query, field) or "")
            if expected and str(getattr(item, field) or "") != expected:
                break
        else:
            execution_scope_matches = all(
                not (expected := str(getattr(query, field) or ""))
                or not (actual := str(getattr(item, field) or ""))
                or actual == expected
                for field in ("agent_id", "task_id", "execution_id")
            )
            if not execution_scope_matches:
                continue
            if not _metadata_visible(item, query):
                continue
            selected.append(item)
    selected.sort(
        key=lambda item: (item.updated_at, item.object_id),
        reverse=True,
    )
    return tuple(selected[query.offset:query.offset + query.limit])


def _metadata_visible(
    item: StateObjectManifest,
    query: CatalogQuery,
) -> bool:
    principal = query.principal_id
    if (
        item.access_policy.allowed_principal_ids
        and principal not in item.access_policy.allowed_principal_ids
    ):
        return False
    visibility = item.metadata_visibility
    if visibility is MetadataVisibility.PUBLIC:
        return True
    if visibility is MetadataVisibility.TENANT:
        return bool(query.tenant_id and query.tenant_id == item.tenant_id)
    if visibility is MetadataVisibility.ORGANIZATION:
        return bool(
            query.organization_id
            and query.organization_id == _organization_id(item)
        )
    if visibility is MetadataVisibility.PROJECT:
        return bool(
            query.project_id and query.project_id == item.project_id)
    if visibility is MetadataVisibility.SYSTEM:
        return bool(
            principal
            and principal in {
                item.principal_id,
                item.owner,
                *item.access_policy.allowed_principal_ids,
            }
        )
    return bool(
        principal
        and principal in {
            item.principal_id,
            item.owner,
            *item.access_policy.allowed_principal_ids,
        }
    )


def _organization_id(item: StateObjectManifest) -> str:
    asset = item.resource_ref
    if asset is not None and asset.metadata:
        value = asset.metadata.get("organization_id")
        if value:
            return str(value)
    value = item.metadata.get("organization_id")
    return str(value or "")


__all__ = ["query_catalog"]
