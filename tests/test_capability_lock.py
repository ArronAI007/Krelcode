"""Task-scoped capability lock identity and replay."""

from __future__ import annotations

from types import SimpleNamespace

from krelcode.decision.agent.turn.assemble.capability_lock import build_task_capability_lock
from krelcode.decision.agent.turn.tool.tool_pool import TurnToolPool
from krelcode.contracts.capability_lock import TaskCapabilityLock
from krelcode.contracts.runtime_release import RuntimeReleaseManifest
from krelcode.contracts.tool import ToolResult
from krelcode.execution.tools.registry import ToolRegistry


class EchoTool:
    name = "echo"
    description = "Echo input"
    parameters = {
        "type": "object",
        "properties": {"message": {"type": "string"}},
    }

    async def execute(self, args, ctx):
        return ToolResult(content=str(args.get("message") or ""))


def test_task_lock_binds_prompt_skill_mcp_tool_and_round_trips() -> None:
    release = RuntimeReleaseManifest(
        agent_definition={
            "name": "krelcode",
            "kind": "main",
            "run_mode": "repl",
        },
        prompt_release={
            "release_id": "prompt-1",
            "release_hash": "prompt-hash",
        },
        skills={
            "records": [{
                "name": "review",
                "version": "2.0.0",
                "source": "project",
                "content_hash": "package-digest",
                "package_digest": "package-digest",
                "package_files": [
                    {"path": "SKILL.md", "digest": "a", "size": 1},
                ],
                "deprecated": False,
            }],
        },
        mcp_servers={
            "servers": [{
                "name": "docs",
                "declared_version": "1.4.0",
                "definition_digest": "mcp-digest",
                "source": "project",
                "endpoint": (
                    "https://user:secret@docs.example.test/mcp"
                    "?token=hidden#fragment"),
                "transport": "streamable-http",
                "tools": 3,
            }],
        },
        policy_version={
            "version": "policy-7",
            "digest": "policy-digest",
        },
    )
    pool = TurnToolPool(ToolRegistry([EchoTool()]))

    lock = build_task_capability_lock(
        task_id="task-1",
        turn_id="turn-1",
        session_id="session-1",
        runtime_release=release,
        prompt_resolution=SimpleNamespace(
            release_id="prompt-1",
            release_hash="prompt-hash",
            name="default",
        ),
        provider="mock",
        model="mock-model",
        tools=pool.catalog_entries(),
    )

    resources = {
        (item.kind, item.capability_id): item
        for item in lock.resources
    }
    assert resources[("prompt", "prompt-release")].digest == "prompt-hash"
    assert resources[("skill", "review")].digest == "package-digest"
    endpoint = resources[("mcp_server", "docs")].endpoint
    assert endpoint == "https://docs.example.test/mcp"
    assert "secret" not in endpoint and "hidden" not in endpoint
    assert resources[("tool", "echo")].digest
    assert lock.runtime_release_id == release.release_id

    restored = TaskCapabilityLock.from_dict(lock.to_dict())
    assert restored.to_dict() == lock.to_dict()
