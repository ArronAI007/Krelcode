"""Durable subagent feed reading for the single-workspace daemon."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from krelcode.core.redact import SecretRedactor
from krelcode.scheduling.subagent.sidechain import SidechainStore, read_sidechain


def durable_feed(
    workspace_root: Path,
    agent_id: str,
    *,
    after_sequence: int,
    limit: int,
    redactor: Optional[SecretRedactor] = None,
) -> Dict[str, Any]:
    store = SidechainStore(workspace_root, redactor=redactor)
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
    ][:max(1, min(int(limit), 1_000))]
    latest = max(
        [int(item.get("sequence") or 0) for item in records
         if item.get("type") == "feed"] or [0])
    return {
        "agent_id": agent_id,
        "after_sequence": max(0, int(after_sequence)),
        "latest_sequence": latest,
        "next_sequence": (
            entries[-1]["sequence"] if entries else max(0, int(after_sequence))),
        "dropped_through": 0,
        "entries": entries,
    }


__all__ = ["durable_feed"]
