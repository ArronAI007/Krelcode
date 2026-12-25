"""运行时快照的只读契约（DTO + 端口）。

为什么在 ``contracts``：``session`` / ``daemon`` / ``entrypoints`` 的依赖白名单里都
**没有** ``runtime``（见 ``tests/test_architecture.py``），而三个入口都需要同一份
"现在运行时在憋什么"的视图。把 DTO 与端口放在这里，实现留在 ``runtime``，
由 ``bootstrap`` 注入——既满足分层，又让字段只有一个生产者。

约束（``tests/test_contracts_purity.py`` 守护）：

* 纯数据 + 纯函数；不 import IO / 线程 / asyncio / 时钟。
* ``generated_at`` 由调用方注入，``now_ms`` 之类的派生由调用方计算。
* 只读：本模块不提供任何修改运行时状态的能力。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Mapping, Protocol, Sequence, Tuple

__all__ = [
    "REQUIRED_SECTIONS",
    "SCHEMA_VERSION",
    "CapacitySection",
    "DeliverySection",
    "FairnessSection",
    "LeaseSection",
    "OrchestrationSection",
    "PendingReconcile",
    "PlanNodeSection",
    "PlanSection",
    "ReconcileSection",
    "RuntimeSnapshot",
    "ScheduleSection",
    "RuntimeSnapshotPort",
    "SnapshotSchemaMismatch",
    "SnapshotSource",
    "StreamSection",
    "SubagentSection",
    "SubscriberHealth",
    "TaskSection",
    "TenantQueue",
    "ensure_compatible",
]

SCHEMA_VERSION = 6

#: 必需段：三入口都必须具备；新增段要同步这里，否则门禁会红。
REQUIRED_SECTIONS: Tuple[str, ...] = (
    "schema_version",
    "source",
    "generated_at",
    "durable",
    "tasks",
    "leases",
    "fairness",
    "subagents",
    "delivery",
    "stream",
    "capacity",
    "reconcile",
    "orchestration",
    "schedules",
    "plan",
)


class SnapshotSource(str, Enum):
    """数据来源：有运行时 / 只读持久化 / 无法获取。"""

    LIVE = "live"
    PERSISTED = "persisted"
    UNAVAILABLE = "unavailable"


class SnapshotSchemaMismatch(RuntimeError):
    """两端快照结构版本不一致：宁可报错，也不静默解析出错误的数。"""


def ensure_compatible(schema_version: int, *, expected: int = SCHEMA_VERSION) -> None:
    if int(schema_version) != int(expected):
        raise SnapshotSchemaMismatch(
            f"运行时快照结构版本不匹配: 读到 {schema_version}，期望 {expected}；"
            "请让 daemon / CLI / doctor 使用同一版本")


@dataclass(frozen=True)
class TenantQueue:
    tenant_id: str = ""
    queued: int = 0
    active: int = 0
    last_served_age_ms: int | None = None


@dataclass(frozen=True)
class TaskSection:
    active: int = 0
    queued: int = 0
    oldest_queue_wait_ms: int | None = None
    by_status: Mapping[str, int] = field(default_factory=dict)
    #: 未回收的子代理（派生值：按 parent_task_id 聚合未终态子任务）
    children_pending: int = 0
    children_pending_ids: Sequence[str] = ()
    #: 已发生过的重试次数（attempts - 1 之和）
    retries: int = 0
    #: 待对账的副作用计数（PENDING / UNKNOWN）
    side_effects_pending: int = 0
    side_effects_unknown: int = 0


@dataclass(frozen=True)
class LeaseSection:
    active: int = 0
    oldest_lease_age_ms: int | None = None
    fencing_tokens: int = 0


@dataclass(frozen=True)
class FairnessSection:
    tenants: Sequence[TenantQueue] = ()
    priority_aging_seconds: float = 0.0
    background_reserved_slots: int = 0


@dataclass(frozen=True)
class OrchestrationSection:
    """编排上限与占用（任务 + 子代理共享上限）的只读投影。"""

    total: int | None = None
    active_tasks: int = 0
    active_subagents: int = 0
    queued: int = 0
    waiting: int = 0
    saturated: bool = False
    source: str = ""
    default_basis: str = ""
    effective_total: int | None = None
    observation_error: str = ""


@dataclass(frozen=True)
class SubagentSection:
    active: int = 0
    #: ``None`` = 拿不到；``0`` = 未设上限（两者含义不同，不能合并）。
    slots_total: int | None = None
    source: str = "unavailable"


@dataclass(frozen=True)
class PlanNodeSection:
    id: str = ""
    status: str = "pending"
    owner: str = ""
    parallel_group: str = ""
    runtime_task_id: str = ""
    depends_on: Tuple[str, ...] = ()


@dataclass(frozen=True)
class PlanSection:
    """PlanControl DAG 的只读投影（不含 objective 正文，保持内容轻量）。"""

    mode: str = "todo"
    revision_id: str = ""
    approval: str = "none"
    nodes: Sequence[PlanNodeSection] = ()
    source: str = "live"


@dataclass(frozen=True)
class ScheduleSection:
    """周期/定时调度器的只读投影（无定义时为 available=false 语义）。"""

    definitions: int = 0
    enabled: int = 0
    pending_occurrences: int = 0
    running: bool = False
    source: str = "live"


@dataclass(frozen=True)
class SubscriberHealth:
    name: str = ""
    failure_count: int = 0
    last_failure_kind: str = ""
    last_failure_age_ms: int | None = None


@dataclass(frozen=True)
class DeliverySection:
    subscribers: Sequence[SubscriberHealth] = ()
    total_failures: int = 0


@dataclass(frozen=True)
class StreamSection:
    mode: str = "unavailable"
    dropped_count: int = 0
    cursor: int = 0


@dataclass(frozen=True)
class CapacitySection:
    storage_pressure: float = 0.0
    draining: bool = False
    admission_limit: int = 0
    #: 运行时的容量/环境池指标（如 warm_hit_rate、reuse_hits、reuse_attempts）
    metrics: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class PendingReconcile:
    task_id: str = ""
    residual_state: str = ""
    since_ms: int | None = None


@dataclass(frozen=True)
class ReconcileSection:
    pending: Sequence[PendingReconcile] = ()
    pending_count: int = 0
    #: 本进程内权威副作用对账的累计计数
    queries: int = 0
    failures: int = 0
    recovered: int = 0


@dataclass(frozen=True)
class RuntimeSnapshot:
    """某一时刻运行时状态的只读投影。

    不变量（本地设计产物 ``specs/004-runtime-visibility-input-queues/``，不入库）：

    1. ``source != live`` 时内存段为 ``None``（**不是** 0）；
    2. 时长字段统一毫秒、以 ``_ms`` 结尾；计数为整数；
    3. 生成快照不改变运行时状态。
    """

    schema_version: int = SCHEMA_VERSION
    source: SnapshotSource = SnapshotSource.UNAVAILABLE
    generated_at: float = 0.0
    durable: bool = True
    tasks: TaskSection | None = None
    leases: LeaseSection | None = None
    fairness: FairnessSection | None = None
    subagents: SubagentSection | None = None
    delivery: DeliverySection | None = None
    stream: StreamSection | None = None
    capacity: CapacitySection | None = None
    reconcile: ReconcileSection | None = None
    orchestration: OrchestrationSection | None = None
    schedules: ScheduleSection | None = None
    plan: PlanSection | None = None
    unavailable_reason: str = ""

    def section_names(self) -> Tuple[str, ...]:
        """当前实际可用的段（``None`` 的段不算）。"""
        names = ["schema_version", "source", "generated_at", "durable"]
        for name in (
            "tasks", "leases", "fairness", "subagents",
            "delivery", "stream", "capacity", "reconcile", "orchestration",
            "schedules", "plan",
        ):
            if getattr(self, name) is not None:
                names.append(name)
        return tuple(names)

    def as_dict(self) -> dict[str, object]:
        """纯函数序列化；三入口必须共用它，禁止各自手写映射。"""
        payload: dict[str, object] = {
            "schema_version": int(self.schema_version),
            "source": SnapshotSource(self.source).value,
            "generated_at": float(self.generated_at),
            "durable": bool(self.durable),
            "unavailable_reason": str(self.unavailable_reason),
        }
        payload["tasks"] = _tasks_dict(self.tasks)
        payload["leases"] = _leases_dict(self.leases)
        payload["fairness"] = _fairness_dict(self.fairness)
        payload["subagents"] = _subagents_dict(self.subagents)
        payload["delivery"] = _delivery_dict(self.delivery)
        payload["stream"] = _stream_dict(self.stream)
        payload["capacity"] = _capacity_dict(self.capacity)
        payload["reconcile"] = _reconcile_dict(self.reconcile)
        payload["orchestration"] = _orchestration_dict(self.orchestration)
        payload["schedules"] = _schedules_dict(self.schedules)
        payload["plan"] = _plan_dict(self.plan)
        return payload


class RuntimeSnapshotPort(Protocol):
    """只读快照端口；实现由 ``runtime`` 提供，消费方只认识这个协议。"""

    def snapshot(self) -> RuntimeSnapshot: ...


def _tasks_dict(section: TaskSection | None) -> dict[str, object] | None:
    if section is None:
        return None
    return {
        "active": int(section.active),
        "queued": int(section.queued),
        "oldest_queue_wait_ms": _opt_int(section.oldest_queue_wait_ms),
        "by_status": {
            str(key): int(value) for key, value in section.by_status.items()},
        "children_pending": int(section.children_pending),
        "children_pending_ids": [str(item) for item in section.children_pending_ids],
        "retries": int(section.retries),
        "side_effects_pending": int(section.side_effects_pending),
        "side_effects_unknown": int(section.side_effects_unknown),
    }


def _leases_dict(section: LeaseSection | None) -> dict[str, object] | None:
    if section is None:
        return None
    return {
        "active": int(section.active),
        "oldest_lease_age_ms": _opt_int(section.oldest_lease_age_ms),
        "fencing_tokens": int(section.fencing_tokens),
    }


def _fairness_dict(section: FairnessSection | None) -> dict[str, object] | None:
    if section is None:
        return None
    return {
        "tenants": [
            {
                "tenant_id": str(item.tenant_id),
                "queued": int(item.queued),
                "active": int(item.active),
                "last_served_age_ms": _opt_int(item.last_served_age_ms),
            }
            for item in section.tenants
        ],
        "priority_aging_seconds": float(section.priority_aging_seconds),
        "background_reserved_slots": int(section.background_reserved_slots),
    }


def _subagents_dict(section: SubagentSection | None) -> dict[str, object] | None:
    if section is None:
        return None
    return {
        "active": int(section.active),
        "slots_total": _opt_int(section.slots_total),
        "source": str(section.source),
    }


def _delivery_dict(section: DeliverySection | None) -> dict[str, object] | None:
    if section is None:
        return None
    return {
        "subscribers": [
            {
                "name": str(item.name),
                "failure_count": int(item.failure_count),
                "last_failure_kind": str(item.last_failure_kind),
                "last_failure_age_ms": _opt_int(item.last_failure_age_ms),
            }
            for item in section.subscribers
        ],
        "total_failures": int(section.total_failures),
    }


def _stream_dict(section: StreamSection | None) -> dict[str, object] | None:
    if section is None:
        return None
    return {
        "mode": str(section.mode),
        "dropped_count": int(section.dropped_count),
        "cursor": int(section.cursor),
    }


def _capacity_dict(section: CapacitySection | None) -> dict[str, object] | None:
    if section is None:
        return None
    return {
        "storage_pressure": float(section.storage_pressure),
        "draining": bool(section.draining),
        "admission_limit": int(section.admission_limit),
        "metrics": {
            str(key): float(value)
            for key, value in sorted(section.metrics.items())
        },
    }


def _reconcile_dict(section: ReconcileSection | None) -> dict[str, object] | None:
    if section is None:
        return None
    return {
        "pending": [
            {
                "task_id": str(item.task_id),
                "residual_state": str(item.residual_state),
                "since_ms": _opt_int(item.since_ms),
            }
            for item in section.pending
        ],
        "pending_count": int(section.pending_count),
        "queries": int(section.queries),
        "failures": int(section.failures),
        "recovered": int(section.recovered),
    }


def _orchestration_dict(
    section: OrchestrationSection | None,
) -> dict[str, object] | None:
    if section is None:
        return None
    return {
        "total": _opt_int(section.total),
        "active_tasks": int(section.active_tasks),
        "active_subagents": int(section.active_subagents),
        "queued": int(section.queued),
        "waiting": int(section.waiting),
        "saturated": bool(section.saturated),
        "source": str(section.source),
        "default_basis": str(section.default_basis),
        "effective_total": _opt_int(section.effective_total),
        "observation_error": str(section.observation_error),
    }


def _plan_dict(section: PlanSection | None) -> dict[str, object] | None:
    if section is None:
        return None
    return {
        "mode": str(section.mode),
        "revision_id": str(section.revision_id),
        "approval": str(section.approval),
        "nodes": [
            {
                "id": str(node.id),
                "status": str(node.status),
                "owner": str(node.owner),
                "parallel_group": str(node.parallel_group),
                "runtime_task_id": str(node.runtime_task_id),
                "depends_on": [str(dep) for dep in node.depends_on],
            }
            for node in section.nodes
        ],
        "source": str(section.source),
    }


def _schedules_dict(section: ScheduleSection | None) -> dict[str, object] | None:
    if section is None:
        return None
    return {
        "definitions": int(section.definitions),
        "enabled": int(section.enabled),
        "pending_occurrences": int(section.pending_occurrences),
        "running": bool(section.running),
        "source": str(section.source),
    }


def _opt_int(value: int | None) -> int | None:
    return None if value is None else int(value)
