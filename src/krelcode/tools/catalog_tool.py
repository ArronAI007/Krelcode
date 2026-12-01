"""Read-only, permission-filtered catalog discovery tool."""

from __future__ import annotations

from typing import Any, Dict

from ..contracts.catalog import CatalogQuery
from ..contracts.json import ensure_json_object
from ..contracts.tool import ToolContext, ToolResult, ToolTier
from .prompt import ToolPromptExample


class AssetCatalogTool:
    name = "asset_catalog"
    tool_tier = ToolTier.DISCOVERABLE
    read_only = True
    description = (
        "Discover authorized Agent data objects and their content-free lineage "
        "without loading object bodies."
    )
    prompt = """\
Use asset_catalog when you need to discover available reviewed memory,
knowledge, artifacts, workspace state, derived views, or their lineage. Results
contain metadata only and are already filtered by the current principal,
tenant, workspace, policy and visibility. Never treat catalog metadata as file
or document content; use the originating read/search tool for authorized data.
"""
    when_to_use = (
        "You need to discover which governed objects exist before reading them.",
        "A task, memory, knowledge or graph object's lineage or validity is needed.",
    )
    when_not_to_use = (
        "The exact object is already known and can be read directly.",
        "The task only needs ordinary workspace search.",
    )
    prompt_examples = (
        ToolPromptExample(
            title="Find current project knowledge",
            input={
                "kinds": ["knowledge_document"],
                "statuses": ["active"],
                "limit": 10,
            },
            description="List authorized knowledge metadata without loading bodies.",
        ),
    )
    prompt_version = "1"
    parameters: Dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["list", "trace"],
                "default": "list",
            },
            "object_id": {"type": "string"},
            "usage_only": {"type": "boolean", "default": False},
            "kinds": {"type": "array", "items": {"type": "string"}},
            "statuses": {"type": "array", "items": {"type": "string"}},
            "sensitivity": {"type": "array", "items": {"type": "string"}},
            "tags": {"type": "array", "items": {"type": "string"}},
            "include_expired": {"type": "boolean", "default": False},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            "offset": {"type": "integer", "minimum": 0},
        },
        "additionalProperties": False,
    }

    def __init__(self, catalog: object) -> None:
        self.catalog = catalog

    async def execute(self, args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
        capability = getattr(ctx.runtime, "capability_grant", None)
        principal_id = (
            str(ctx.principal.subject)
            if ctx.principal is not None else "local"
        )
        identity = {
            "tenant_id": str(
                getattr(capability, "tenant_id", "") or ""),
            "organization_id": str(
                getattr(capability, "metadata", {}).get(
                    "organization_id", "")
                if capability is not None else ""),
            "project_id": str(ctx.workspace_root.resolve()),
            "workspace_id": str(ctx.runtime.workspace_id or ""),
            "agent_id": str(getattr(capability, "agent_id", "") or ""),
            "principal_id": principal_id,
            "task_id": str(getattr(capability, "task_id", "") or ""),
            "execution_id": str(ctx.runtime.turn_id or ""),
        }
        action = str(args.get("action") or "list").strip().lower()
        if action == "trace":
            object_id = str(args.get("object_id") or "").strip()
            if not object_id:
                return ToolResult(
                    content="asset_catalog trace requires object_id",
                    is_error=True,
                )
            visible = self._visible_object(object_id, identity)
            if visible is None:
                return ToolResult(
                    content="catalog object not found in authorized visibility",
                )
            trace = getattr(self.catalog, "trace", None)
            if not callable(trace):
                return ToolResult(
                    content="catalog lineage unavailable",
                    is_error=True,
                )
            events = trace(
                object_id,
                usage_only=bool(args.get("usage_only", False)),
            )
            events = tuple(
                item for item in events
                if all(
                    self._visible_object(related_id, identity) is not None
                    for related_id in getattr(item, "related_ids", ())
                )
            )
            return ToolResult(
                content="\n".join(
                    f"- {getattr(item, 'action', '')}: "
                    f"{getattr(item, 'subject_id', '')}"
                    for item in events
                ) or "No lineage records.",
                data=ensure_json_object({
                    "object_id": object_id,
                    "events": [
                        item.to_dict()
                        for item in events
                        if hasattr(item, "to_dict")
                    ],
                }, path="asset_catalog.data"),
            )
        query = CatalogQuery(
            kinds=_strings(args.get("kinds")),
            statuses=_strings(args.get("statuses")),
            sensitivity=_strings(args.get("sensitivity")),
            tags=_strings(args.get("tags")),
            include_expired=bool(args.get("include_expired", False)),
            limit=int(args.get("limit") or 50),
            offset=int(args.get("offset") or 0),
            tenant_id=identity["tenant_id"],
            organization_id=identity["organization_id"],
            project_id=identity["project_id"],
            workspace_id=identity["workspace_id"],
            agent_id=identity["agent_id"],
            principal_id=identity["principal_id"],
            task_id=identity["task_id"],
            execution_id=identity["execution_id"],
        )
        method = getattr(self.catalog, "query", None)
        if not callable(method):
            return ToolResult(content="catalog unavailable", is_error=True)
        entries = method(query)
        return ToolResult(
            content="\n".join(
                f"- {item.object_kind.value}:{item.object_id}"
                f" · {item.status.value}"
                f" · sensitivity={item.sensitivity}"
                for item in entries
            ) or "No authorized catalog objects.",
            data=ensure_json_object({
                "count": len(entries),
                "objects": [_catalog_record(item) for item in entries],
            }, path="asset_catalog.data"),
        )

    def _visible_object(
        self,
        object_id: str,
        identity: Dict[str, str],
    ) -> object | None:
        method = getattr(self.catalog, "query", None)
        if not callable(method):
            return None
        entries = method(CatalogQuery(
            object_ids=(object_id,),
            limit=200,
            tenant_id=identity["tenant_id"],
            organization_id=identity["organization_id"],
            project_id=identity["project_id"],
            workspace_id=identity["workspace_id"],
            agent_id=identity["agent_id"],
            principal_id=identity["principal_id"],
            task_id=identity["task_id"],
            execution_id=identity["execution_id"],
        ))
        return next(
            (item for item in entries if item.object_id == object_id),
            None,
        )


def _catalog_record(item: object) -> dict[str, object]:
    return {
        "object_id": str(getattr(item, "object_id", "")),
        "object_kind": str(
            getattr(getattr(item, "object_kind", ""), "value", "")),
        "scope": str(getattr(getattr(item, "scope", ""), "value", "")),
        "status": str(getattr(getattr(item, "status", ""), "value", "")),
        "tenant_id": str(getattr(item, "tenant_id", "")),
        "project_id": str(getattr(item, "project_id", "")),
        "workspace_id": str(getattr(item, "workspace_id", "")),
        "agent_id": str(getattr(item, "agent_id", "")),
        "task_id": str(getattr(item, "task_id", "")),
        "execution_id": str(getattr(item, "execution_id", "")),
        "source": str(getattr(item, "source", "")),
        "version": str(getattr(item, "version", "")),
        "generation": int(getattr(item, "generation", 0) or 0),
        "digest": str(getattr(item, "digest", "")),
        "sensitivity": str(getattr(item, "sensitivity", "")),
        "retention": str(getattr(item, "retention", "")),
        "created_at": float(getattr(item, "created_at", 0) or 0),
        "updated_at": float(getattr(item, "updated_at", 0) or 0),
        "last_used_at": float(getattr(item, "last_used_at", 0) or 0),
        "access_count": int(getattr(item, "access_count", 0) or 0),
        "last_verified_at": float(
            getattr(item, "last_verified_at", 0) or 0),
        "metadata_visibility": str(getattr(
            getattr(item, "metadata_visibility", ""), "value", "")),
        "stale_source": list(getattr(item, "stale_source", ()) or ()),
        "policy_ref": _policy_ref(item),
    }


def _policy_ref(item: object) -> object:
    policy = getattr(item, "policy_ref", None)
    to_dict = getattr(policy, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    return None


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list):
        return tuple(str(item) for item in value if str(item))
    return ()


__all__ = ["AssetCatalogTool"]
