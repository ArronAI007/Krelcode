"""Read-only MCP bridge and candidate proposal bridge for memory."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
SCRIPT = ROOT / "scripts" / "memory_mcp.py"


def _run_mcp(tmp_path: Path, requests: list[dict], *extra: str) -> list[dict]:
    env = dict(os.environ, HOME=str(tmp_path))
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "--workspace", str(tmp_path), *extra],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(ROOT),
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None
    payload = "".join(json.dumps(item) + "\n" for item in requests)
    out, err = proc.communicate(payload, timeout=60)
    assert proc.returncode == 0, err
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def test_mcp_exposes_read_only_memory_tools_and_resources(tmp_path: Path) -> None:
    from krelcode.state.session.memory import MemoryStore

    store = MemoryStore(tmp_path, user_path=tmp_path / "user-memory.jsonl")
    entry = store.add(
        "project release verification uses pytest -q",
        topic="tests",
        memory_type="project",
        why="release gate",
        how_to_apply="run before release",
    )
    responses = _run_mcp(tmp_path, [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {
                "name": "memory_search",
                "arguments": {"query": "pytest release", "limit": 5},
            },
        },
        {"jsonrpc": "2.0", "id": 4, "method": "resources/list"},
        {
            "jsonrpc": "2.0", "id": 5, "method": "resources/read",
            "params": {"uri": "memory://index"},
        },
    ])
    by_id = {item["id"]: item for item in responses if "id" in item}
    assert by_id[1]["result"]["serverInfo"]["name"] == "krelcode-memory"
    tool_names = {tool["name"] for tool in by_id[2]["result"]["tools"]}
    assert tool_names == {"memory_search", "memory_propose"}
    search = by_id[3]["result"]
    assert not search["isError"]
    assert "requires_validation: true" in search["content"][0]["text"]
    resource_uris = {item["uri"] for item in by_id[4]["result"]["resources"]}
    assert "memory://index" in resource_uris
    index_text = by_id[5]["result"]["contents"][0]["text"]
    assert "MEMORY.md" in index_text
    assert entry.id in {hit.id for hit in store.list()}


def test_mcp_propose_enqueues_candidate_without_writing_memory(tmp_path: Path) -> None:
    from krelcode.state.session.memory import MemoryStore

    store = MemoryStore(tmp_path, user_path=tmp_path / "user-memory.jsonl")
    responses = _run_mcp(tmp_path, [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {
                "name": "memory_propose",
                "arguments": {
                    "text": "project uses pytest -q for release checks",
                    "topic": "tests",
                    "why": "stable verification gate",
                    "how_to_apply": "run before release",
                },
            },
        },
    ])
    result = next(item for item in responses if item.get("id") == 2)["result"]
    assert not result["isError"]
    structured = result["structuredContent"]
    assert structured["status"] == "pending"
    candidates = (tmp_path / ".krelcode" / "memory" / "candidates.jsonl").read_text()
    assert structured["candidate_id"] in candidates
    assert store.list() == ()


def test_mcp_read_only_rejects_proposals(tmp_path: Path) -> None:
    responses = _run_mcp(tmp_path, [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "memory_propose", "arguments": {"text": "x" * 20}},
        },
    ], "--read-only")
    by_id = {item["id"]: item for item in responses if "id" in item}
    assert {tool["name"] for tool in by_id[2]["result"]["tools"]} == {"memory_search"}
    assert "error" in by_id[3]


def test_repo_mcp_client_can_use_memory_server(tmp_path: Path) -> None:
    import asyncio

    from krelcode.execution.mcp.client import MCPClient
    from krelcode.execution.mcp.server_config import MCPServerConfig
    from krelcode.state.session.memory import MemoryStore

    store = MemoryStore(tmp_path, user_path=tmp_path / "user-memory.jsonl")
    store.add(
        "project release verification uses pytest -q",
        topic="tests", memory_type="project",
        why="release gate", how_to_apply="run before release",
    )

    async def scenario() -> None:
        config = MCPServerConfig(
            name="krelcode-memory",
            command=sys.executable,
            args=[str(SCRIPT), "--workspace", str(tmp_path)],
            env={"HOME": str(tmp_path)},
            timeout=20.0,
        )
        client = MCPClient(config)
        await client.start()
        try:
            assert client.server_info.get("name") == "krelcode-memory"
            tools = await client.list_tools()
            assert {str(tool.get("name")) for tool in tools} >= {
                "memory_search", "memory_propose"}
            resources = await client.list_resources()
            assert {str(item.get("uri")) for item in resources} >= {
                "memory://index", "memory://topics"}
            index = await client.read_resource("memory://index")
            contents = index.get("contents")
            assert isinstance(contents, list) and contents
            assert "MEMORY.md" in str(contents[0].get("text"))
            result = await client.call_tool(
                "memory_search", {"query": "pytest release", "limit": 5})
            assert not result.get("isError")
            assert "requires_validation: true" in str(result)
            proposed = await client.call_tool(
                "memory_propose",
                {"text": "project uses pytest -q for release checks",
                 "why": "stable gate", "how_to_apply": "run before release"},
            )
            assert not proposed.get("isError")
            assert (tmp_path / ".krelcode" / "memory" / "candidates.jsonl").is_file()
        finally:
            await client.close()

    asyncio.run(scenario())
