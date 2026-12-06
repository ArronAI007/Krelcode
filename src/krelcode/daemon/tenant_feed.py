"""Tenant-scoped durable subagent feed fallback."""

from __future__ import annotations

from typing import Any, Dict

from ..subagent.sidechain import SidechainStore, read_sidechain


def durable_feed(
    service: Any,
    agent_id: str,
    *,
    after_sequence: int,
    limit: int,
    tenant_id: str = "",
) -> Dict[str, Any]:
    workspace = (
        service.tenant_workspace_provider(tenant_id)
        if service.tenant_workspace_provider is not None and tenant_id
        else service.workspace_root
    )
    store = SidechainStore(workspace, redactor=service.redactor)
    path = store.resolve(agent_id)
    if path is None:
        raise KeyError(f"未找到子代理 sidechain: {agent_id}")
    records = read_sidechain(path)
    entries = [
        {
            "agent_id": agent_id,
            "sequence": int(item.get("sequence") or 0),
            "kind": str(item.get("kind") or "event"),
            "text": str(item.get("text") or ""),
            "ts": float(item.get("ts") or 0.0),
            "data": dict(item.get("data") or {}),
        }
        for item in records
        if item.get("type") == "feed"
        and int(item.get("sequence") or 0) > max(0, int(after_sequence))
    ]
    entries = entries[:max(1, min(int(limit), 1_000))]
    latest = max(
        [int(item.get("sequence") or 0) for item in records
         if item.get("type") == "feed"] or [0])
    return {
        "agent_id": agent_id,
        "after_sequence": max(0, int(after_sequence)),
        "latest_sequence": latest,
        "next_sequence": entries[-1]["sequence"] if entries else max(0, int(after_sequence)),
        "dropped_through": 0,
        "entries": entries,
    }


__all__ = ["durable_feed"]
