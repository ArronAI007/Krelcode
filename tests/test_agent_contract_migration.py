"""Load-time migration of persisted ``AgentContract`` identity.

These tests pin the two halves of the contract:

* identity-only drift (``contract_hash``/``contract_id`` written by an older
  build) is migrated, so an upgrade no longer bricks existing workspaces;
* anything that would *change* semantics is refused, so "migrate" can never
  become a back door around a frozen contract.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from krelcode.contracts.agent import (
    AGENT_CONTRACT_SCHEMA_VERSION,
    AgentContract,
    AgentContractFactory,
)
from krelcode.contracts.agent_contract_migration import migrate_agent_contract
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.runtime_state import RuntimeTaskState, RuntimeTaskStatus
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.scheduling.runtime.execution.partitioned_task_store import PARTITIONED_TASK_STATE_VERSION
from krelcode.scheduling.runtime.execution.task_state_codec import state_to_mapping, task_to_mapping, task_from_mapping
from krelcode.scheduling.runtime.execution.task_state_maintenance import inspect_task_state, migrate_task_state


LEGACY_TASK_ID = "task-legacy"


def _contract(goal: str = "migrate me") -> AgentContract:
    application = ApplicationRequestFactory.from_input_source("sdk", goal=goal)
    return AgentContractFactory.from_application(application)


def _task(goal: str = "migrate me") -> RuntimeTask:
    contract = _contract(goal)
    return RuntimeTask(
        turn_id="turn-1",
        message=goal,
        application=contract.intent,
        identity=contract.principal,
        harness_release=contract.harness_release,
        sandbox=contract.sandbox,
        agent_contract=contract,
    )


def _stale_mapping(goal: str = "migrate me") -> dict[str, object]:
    """A record as an older build wrote it: same semantics, stale identity."""
    mapping = task_to_mapping(_task(goal))
    mapping["task_id"] = LEGACY_TASK_ID
    contract = dict(mapping["agent_contract"])  # type: ignore[arg-type]
    contract["contract_hash"] = "0" * 64
    mapping["agent_contract"] = contract
    return mapping


def _write_record(workspace: Path, mapping: dict[str, object]) -> Path:
    task_id = str(mapping["task_id"])
    directory = workspace / ".krelcode" / "runtime" / "tasks" / task_id
    directory.mkdir(parents=True, exist_ok=True)
    state = RuntimeTaskState(
        task_id=task_id,
        turn_id="turn-1",
        status=RuntimeTaskStatus.COMPLETED,
        checkpoint=None,
    )
    state_mapping = state_to_mapping(state)
    path = directory / "state.json"
    path.write_text(json.dumps({
        "version": PARTITIONED_TASK_STATE_VERSION,
        "task_id": task_id,
        "task": mapping,
        "state": state_mapping,
    }), encoding="utf-8")
    return path


# -- 迁移本身 ---------------------------------------------------------------------------------


def test_identity_only_drift_is_migrated():
    original = _contract()
    stale = dict(original.to_dict())
    stale["contract_hash"] = "0" * 64
    stale["contract_id"] = "agent-stale"

    migration = migrate_agent_contract(stale)

    assert "recomputed_contract_hash" in migration.reasons
    assert "recomputed_contract_id" in migration.reasons
    rebuilt = AgentContract.from_dict(dict(migration.mapping))
    assert rebuilt.contract_hash == original.contract_hash
    assert rebuilt.contract_id == original.contract_id
    # 语义零变化
    assert rebuilt.goal == original.goal
    assert rebuilt.authority == original.authority
    assert rebuilt.inputs == original.inputs
    assert rebuilt.deliverables == original.deliverables
    assert rebuilt.sandbox == original.sandbox


def test_migration_is_idempotent():
    stale = dict(_contract().to_dict())
    stale["contract_hash"] = "0" * 64
    first = migrate_agent_contract(stale)
    assert first.reasons
    assert migrate_agent_contract(first.mapping).reasons == ()
    assert dict(migrate_agent_contract(first.mapping).mapping) == dict(first.mapping)


def test_valid_contract_is_returned_untouched():
    valid = _contract().to_dict()
    migration = migrate_agent_contract(valid)
    assert migration.reasons == ()
    assert dict(migration.mapping) == valid


@pytest.mark.parametrize("field, value", [
    ("sandbox", "nope"),
    ("deliverables", [42]),
    ("authority", {"allowed_systems": []}),
    ("inputs", "nope"),
])
def test_semantic_tampering_is_refused(field, value):
    stale = dict(_contract().to_dict())
    stale["contract_hash"] = "0" * 64
    stale[field] = value

    with pytest.raises(ValueError):
        migrate_agent_contract(stale)


def test_migration_adopts_only_what_the_record_states():
    """迁移不发明权限：结果里的 authority 就是记录里写的那份。"""
    stale = dict(_contract().to_dict())
    stale["contract_hash"] = "0" * 64
    authority = dict(stale["authority"])
    authority["allowed_systems"] = tuple(authority.get("allowed_systems") or ())

    migrated = AgentContract.from_dict(
        dict(migrate_agent_contract({**stale, "authority": authority}).mapping))

    assert migrated.authority.allowed_systems == tuple(authority["allowed_systems"])
    assert migrated.authority.allowed_tools == stale["authority"]["allowed_tools"]


def test_future_schema_version_fails_closed():
    stale = dict(_contract().to_dict())
    stale["schema_version"] = AGENT_CONTRACT_SCHEMA_VERSION + 1

    with pytest.raises(ValueError, match="schema_version"):
        migrate_agent_contract(stale)


# -- 加载路径 ---------------------------------------------------------------------------------


def test_runtime_task_loads_with_migrated_identity():
    stale = _stale_mapping()

    task = task_from_mapping(stale)

    assert task.agent_contract is not None
    assert task.agent_contract.contract_hash == _task().agent_contract.contract_hash
    # 新身份可自校验（即加载后的契约不会在下次读取时再次失败）
    assert AgentContract.from_dict(task.agent_contract.to_dict()) == task.agent_contract


def test_load_still_rejects_corrupt_task_payload():
    stale = _stale_mapping()
    stale["application"] = "nope"

    with pytest.raises((TypeError, ValueError)):
        task_from_mapping(stale)


# -- doctor / 维护 ----------------------------------------------------------------------------


def test_inspection_classifies_migratable_records(tmp_path):
    _write_record(tmp_path, _stale_mapping())

    inspection = inspect_task_state(
        tmp_path / ".krelcode" / "runtime" / "tasks")

    assert inspection.total == 1
    assert inspection.issues == ()
    assert inspection.migratable == (LEGACY_TASK_ID,)
    assert inspection.readable == 0


def test_migrate_task_state_persists_and_is_idempotent(tmp_path):
    path = _write_record(tmp_path, _stale_mapping())

    migrated = migrate_task_state(tmp_path / ".krelcode" / "runtime" / "tasks")

    assert migrated == (LEGACY_TASK_ID,)
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["migrations"][0]["reasons"]
    assert raw["task"]["agent_contract"]["contract_hash"] != "0" * 64
    # 落盘后不再需要迁移，且第二次运行无事可做
    assert migrate_task_state(tmp_path / ".krelcode" / "runtime" / "tasks") == ()
    inspection = inspect_task_state(
        tmp_path / ".krelcode" / "runtime" / "tasks")
    assert inspection.migratable == ()
    assert inspection.readable == 1


def test_doctor_reports_migratable_state_and_migrates_on_flag(tmp_path, capsys):
    from krelcode.doctor import STATUS_OK, STATUS_WARN, check_task_state
    from krelcode.scheduling.entrypoints.main import main

    _write_record(tmp_path, _stale_mapping())

    result = check_task_state(tmp_path)
    assert result.status == STATUS_WARN
    assert "--migrate-task-state" in result.detail

    rc = main(["doctor", "--workspace", str(tmp_path), "--migrate-task-state"])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "已迁移 1 个任务状态" in out
    assert LEGACY_TASK_ID in out
    assert "任务状态: 1 个可恢复" in out
    assert check_task_state(tmp_path).status == STATUS_OK

    # 幂等：再跑一次没有可迁移项
    main(["doctor", "--workspace", str(tmp_path), "--migrate-task-state"])
    assert "没有需要迁移的任务状态" in capsys.readouterr().out
