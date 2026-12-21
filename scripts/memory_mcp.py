#!/usr/bin/env python3
"""Read-only MCP stdio server for Krelcode repository memory.

Exposes the bounded MEMORY.md index, topic bodies and ``memory_search`` as MCP
resources/tools. ``memory_propose`` only enqueues a reviewable candidate into
``candidates.jsonl``; it never writes authoritative memory directly.

Usage:
    python scripts/memory_mcp.py --workspace /path/to/repo
    python scripts/memory_mcp.py --workspace . --read-only
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Mapping, Optional

from _bootstrap import ensure_repo_paths

ensure_repo_paths()

from krelcode.contracts.tool import ToolContext  # noqa: E402
from krelcode.session.memory import MemoryStore  # noqa: E402
from krelcode.session.memory_candidate_models import (  # noqa: E402
    MemoryCandidateDraft,
    MemoryCandidateTrigger,
    MemoryEvidence,
)
from krelcode.session.memory_candidate_queue import (  # noqa: E402
    MemoryCandidateQueue,
)
from krelcode.session.memory_tool import MemorySearchTool  # noqa: E402

PROTOCOL_VERSION = "2025-06-18"
MAX_PROPOSAL_CHARS = 1_000
MAX_PROPOSAL_WHY_CHARS = 600
PROPOSAL_RATE_LIMIT = 30
PROPOSAL_RATE_WINDOW_SECONDS = 60.0


class MemoryMCPServer:
    def __init__(self, workspace: Path, *, read_only: bool = False) -> None:
        self.workspace = workspace.resolve()
        self.read_only = read_only
        self.store = MemoryStore(self.workspace)
        self.search_tool = MemorySearchTool(self.store)
        self.context = ToolContext(workspace_root=self.workspace)
        self._proposal_times: list[float] = []

    # -- JSON-RPC dispatch -------------------------------------------------
    def handle(self, request: Mapping[str, Any]) -> Optional[dict[str, Any]]:
        method = str(request.get("method") or "")
        request_id = request.get("id")
        params = request.get("params")
        params_map = params if isinstance(params, Mapping) else {}
        if method == "notifications/initialized":
            return None
        try:
            result = self._dispatch(method, params_map)
        except ValueError as exc:
            return _error(request_id, -32602, str(exc))
        except Exception as exc:  # pragma: no cover - defensive server guard
            return _error(request_id, -32603, f"{type(exc).__name__}: {exc}")
        if request_id is None:
            return None
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _dispatch(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            return {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "krelcode-memory", "version": "1"},
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": self._tools()}
        if method == "tools/call":
            return self._call_tool(params)
        if method == "resources/list":
            return {"resources": self._resources()}
        if method == "resources/read":
            return self._read_resource(params)
        raise ValueError(f"未知方法: {method}")

    def _tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = [{
            "name": "memory_search",
            "description": "Search reviewed Krelcode memory; returns untrusted Evidence.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "id": {"type": "string"},
                    "topic": {"type": "string"},
                    "scope": {"type": "string", "enum": ["user", "project", "session", "all"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                    "as_of": {"type": "string"},
                },
            },
        }]
        if not self.read_only:
            tools.append({
                "name": "memory_propose",
                "description": (
                    "Enqueue a reviewable memory candidate; never writes authoritative memory."),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "topic": {"type": "string"},
                        "memory_type": {
                            "type": "string",
                            "enum": ["user", "feedback", "project", "reference"],
                        },
                        "why": {"type": "string"},
                        "how_to_apply": {"type": "string"},
                    },
                    "required": ["text"],
                },
            })
        return tools

    def _call_tool(self, params: Mapping[str, Any]) -> dict[str, Any]:
        name = str(params.get("name") or "")
        args = params.get("arguments")
        args_map = args if isinstance(args, Mapping) else {}
        if name == "memory_search":
            import asyncio

            result = asyncio.run(self.search_tool.execute(dict(args_map), self.context))
            payload = {
                "content": [{"type": "text", "text": result.content}],
                "isError": bool(result.is_error),
            }
            if result.data:
                payload["structuredContent"] = dict(result.data)
            return payload
        if name == "memory_propose":
            if self.read_only:
                raise ValueError("当前 MCP server 以 --read-only 运行，禁止写入候选")
            return self._propose(args_map)
        raise ValueError(f"未知工具: {name}")

    def _propose(self, args: Mapping[str, Any]) -> dict[str, Any]:
        text = str(args.get("text") or "").strip()
        if not text:
            raise ValueError("memory_propose 需要非空 text")
        why = str(args.get("why") or "").strip()
        how = str(args.get("how_to_apply") or "").strip()
        if len(text) > MAX_PROPOSAL_CHARS:
            raise ValueError(f"text 超过 {MAX_PROPOSAL_CHARS} 字符上限")
        if len(why) > MAX_PROPOSAL_WHY_CHARS or len(how) > MAX_PROPOSAL_WHY_CHARS:
            raise ValueError(f"why/how_to_apply 超过 {MAX_PROPOSAL_WHY_CHARS} 字符上限")
        now = time.time()
        self._proposal_times = [
            stamp for stamp in self._proposal_times
            if now - stamp < PROPOSAL_RATE_WINDOW_SECONDS
        ]
        if len(self._proposal_times) >= PROPOSAL_RATE_LIMIT:
            raise ValueError("memory_propose 频率超过限制，请稍后重试")
        self._proposal_times.append(now)
        queue = MemoryCandidateQueue(self.workspace)
        draft = MemoryCandidateDraft(
            text=text,
            trigger=MemoryCandidateTrigger.EXTERNAL_PROPOSAL,
            confidence=0.6,
            topic=str(args.get("topic") or "general"),
            memory_type=str(args.get("memory_type") or "reference"),
            why=why,
            how_to_apply=how,
            source_event_id="mcp:memory_propose",
            evidence=(MemoryEvidence(
                kind="external_mcp",
                tool_name="memory_propose",
                excerpt=text[:200],
            ),),
        )
        candidate, created = queue.merge(draft)
        if candidate is None:
            return {
                "content": [{"type": "text", "text": "候选未入队：文本无效或已被过滤"}],
                "isError": True,
            }
        return {
            "content": [{
                "type": "text",
                "text": (
                    f"已入队候选 {candidate.id} (status={candidate.status.value}, "
                    f"created={created})；需 /memory review 审核后才写入长期记忆。"
                ),
            }],
            "structuredContent": {
                "candidate_id": candidate.id,
                "status": candidate.status.value,
                "created": created,
            },
            "isError": False,
        }

    def _resources(self) -> list[dict[str, Any]]:
        return [
            {
                "uri": "memory://index",
                "name": "MEMORY.md bounded index",
                "mimeType": "text/markdown",
            },
            {
                "uri": "memory://topics",
                "name": "Memory topic list",
                "mimeType": "application/json",
            },
        ]

    def _read_resource(self, params: Mapping[str, Any]) -> dict[str, Any]:
        uri = str(params.get("uri") or "")
        if uri == "memory://index":
            snapshot = self.store.index_snapshot()
            text = snapshot.text
        elif uri == "memory://topics":
            topics = [
                {
                    "filename": topic.filename,
                    "title": topic.title,
                    "scope": topic.scope_value,
                    "memory_type": topic.memory_type_value,
                    "count": len(topic.entries),
                }
                for topic in self.store.memory_topics()
            ]
            text = json.dumps(topics, ensure_ascii=False)
        elif uri.startswith("memory://topic/"):
            selector = uri[len("memory://topic/"):]
            topic = self.store.topic(selector)
            if topic is None:
                raise ValueError(f"未知主题: {selector}")
            text = "\n\n".join(
                f"- [{entry.memory_type_value}/{entry.scope_value}] {entry.text}"
                for entry in topic.entries
            )
        else:
            raise ValueError(f"未知资源: {uri}")
        return {"contents": [{"uri": uri, "mimeType": "text/plain", "text": text}]}


def _error(request_id: object, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Krelcode read-only Memory MCP stdio server")
    parser.add_argument("--workspace", default=".", help="仓库/工作区根目录")
    parser.add_argument(
        "--read-only", action="store_true", help="禁用 memory_propose 候选写入桥")
    args = parser.parse_args(argv)
    server = MemoryMCPServer(Path(args.workspace), read_only=args.read_only)
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            request = json.loads(line)
        except ValueError as exc:
            response = _error(None, -32700, f"JSON 解析失败: {exc}")
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        if not isinstance(request, Mapping):
            response = _error(None, -32600, "请求必须是 JSON object")
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        response = server.handle(request)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
