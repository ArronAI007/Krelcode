"""Memory sensitivity classification and capability-scoped read tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from krelcode.contracts.isolation import TaskCapabilityGrant
from krelcode.contracts.memory_governance import (
    MemoryAccessGrant,
    narrow_memory_access_grant,
)
from krelcode.state.session.memory import MemoryStore
from krelcode.scheduling.subagent.definition import AgentDefinitionManager


def test_memory_access_grant_can_only_narrow_parent_scope() -> None:
    parent = MemoryAccessGrant(
        scopes=("project", "session"),
        memory_types=("project", "feedback"),
        sensitivities=("internal", "confidential"),
    )
    child = MemoryAccessGrant(
        scopes=("project",),
        memory_types=("project",),
        sensitivities=("internal",),
    )

    assert narrow_memory_access_grant(parent, child) == child
    with pytest.raises(ValueError, match="超出父级范围"):
        narrow_memory_access_grant(
            parent,
            MemoryAccessGrant(
                scopes=("user",),
                sensitivities=("internal",),
            ),
        )


def test_sensitivity_and_scope_grant_filter_search_and_index(
    tmp_path: Path,
) -> None:
    store = MemoryStore(
        tmp_path,
        user_path=tmp_path / "user-memory.jsonl",
    )
    internal = store.add(
        "alpha release verification internal",
        scope="project",
        memory_type="project",
        why="release gate",
        how_to_apply="run before publishing",
        metadata={"sensitivity": "internal"},
    )
    restricted = store.add(
        "alpha restricted incident details",
        scope="project",
        memory_type="reference",
        metadata={"sensitivity": "restricted"},
    )
    assert internal.sensitivity_value == "internal"
    assert restricted.sensitivity_value == "restricted"

    grant = MemoryAccessGrant(
        scopes=("project",),
        sensitivities=("internal",),
        memory_types=("project",),
    )
    hits = store.search("alpha", memory_access=grant)
    assert [entry.id for entry in hits] == [internal.id]
    content, selected, _topics = store.index_view(memory_access=grant)
    assert internal.id in {entry.id for entry in selected}
    assert restricted.id not in {entry.id for entry in selected}
    assert "restricted incident" not in content


def test_capability_grant_roundtrip_and_agent_definition(
    tmp_path: Path,
) -> None:
    access = MemoryAccessGrant(
        agent_id="reviewer",
        scopes=("project",),
        memory_types=("project", "feedback"),
        sensitivities=("internal",),
    )
    capability = TaskCapabilityGrant(
        grant_id="grant-1",
        task_id="task-1",
        memory_access=access,
    )
    restored = TaskCapabilityGrant.from_mapping(capability.to_dict())
    assert restored.memory_access == access

    root = tmp_path / ".agents" / "agents"
    root.mkdir(parents=True)
    (root / "reviewer.md").write_text(
        "\n".join((
            "---",
            "name: reviewer",
            "description: restricted reviewer",
            "memory-scopes: [project]",
            "memory-types: [project, feedback]",
            "memory-sensitivities: [internal]",
            "---",
            "Review the code.",
        )),
        encoding="utf-8",
    )

    definition = AgentDefinitionManager(tmp_path).get("reviewer")
    assert definition.memory_access is not None
    assert definition.memory_access.scopes == ("project",)
    assert definition.memory_access.sensitivities == ("internal",)
