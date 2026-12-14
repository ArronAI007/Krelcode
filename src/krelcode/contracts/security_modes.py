"""权限模式策略表：``PermissionMode`` 判定的唯一事实来源。

"某个权限模式意味着什么"这份知识过去分散在五处，任何一处漏改都会让界面、工具池
与审批层互相矛盾（真实存在的不一致：``safety.contract.narrow_permission_mode``
认为 PLAN 比 READ_ONLY 严，而 ``enterprise.policy._PERMISSION_RANK`` 认为反过来）：

1. ``safety/runtime.py``：循环顺序、标签、CLI 别名；
2. ``safety/contract.py``：``restricts_to_local_read_only``、模式严格度表、
   契约里的 ``side_effect_policy`` / ``plan_behavior`` 文案；
3. ``safety/policy.py``：副作用闸门与 AUTO_APPROVE 自动批准；
4. ``enterprise/policy.py``：上限排序与别名；
5. 各入口自行 ``PermissionMode(raw)``（绕过了别名，``read_only`` 直接抛异常）。

本模块把它收敛成一张**可注册的表**：

- :class:`ModeDescriptor` 描述一个模式的全部语义（标签、严格度排名、循环顺序、
  别名、工具闸门、是否自动批准 ASK，以及契约文案）；
- :class:`PermissionModeTable` 是不可变表：``register()`` 返回**新表**而不修改原表，
  因此"新增或替换一个模式的判定"不再需要改动 safety 中任何分支代码；
- 组装根（``bootstrap``）决定注入哪张表，默认 :data:`DEFAULT_PERMISSION_MODES`。

契约层只放 DTO 与纯函数：这里没有 IO、时钟、全局可变状态。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Protocol

from .runtime_task import PermissionMode

__all__ = [
    "DEFAULT_PERMISSION_MODES",
    "ModeDescriptor",
    "ModeToolFacts",
    "ModeToolGate",
    "OPEN_MODE_GATE",
    "PermissionModeTable",
    "READ_ONLY_MODE_GATE",
    "narrow_permission_mode",
    "parse_permission_mode",
    "permission_mode_cycle",
    "permission_mode_label",
    "permission_mode_labels",
    "permission_mode_rank",
]


@dataclass(frozen=True)
class ModeToolFacts:
    """模式判定所需的工具事实（由策略层构造，模式表只读不推断）。"""

    tool_name: str
    mode: PermissionMode
    read_only: bool
    network: bool = False


class ModeToolGate(Protocol):
    """单个模式对工具调用的闸门。

    ``restricts_side_effects=True`` 表示该模式只允许本地只读工具，工具池暴露与
    审批拒绝必须同时遵守它，避免"界面已隐藏、策略仍放行"。
    """

    restricts_side_effects: bool

    def deny_reason(self, facts: ModeToolFacts) -> Optional[str]: ...


class OpenModeGate:
    """不做模式级拦截：副作用交给后续规则与审批链。"""

    restricts_side_effects = False

    def deny_reason(self, facts: ModeToolFacts) -> Optional[str]:
        return None


class ReadOnlyModeGate:
    """只允许本地只读工具；网络工具一律拒绝（只读提示不是证据）。"""

    restricts_side_effects = True

    def deny_reason(self, facts: ModeToolFacts) -> Optional[str]:
        if facts.network or not facts.read_only:
            return (
                "当前权限模式禁止有副作用的工具（含网络）: "
                f"{facts.tool_name}")
        return None


OPEN_MODE_GATE = OpenModeGate()
READ_ONLY_MODE_GATE = ReadOnlyModeGate()


@dataclass(frozen=True)
class ModeDescriptor:
    """一个权限模式的完整语义。新增模式 = 新增一条 descriptor。"""

    mode: PermissionMode
    label: str
    #: 0 = 最严。企业上限、子代理收窄、评审顺序共用这一个排名。
    rank: int
    #: Shift-Tab 循环顺序（升序）。
    order: int
    aliases: tuple[str, ...] = ()
    gate: ModeToolGate = OPEN_MODE_GATE
    #: ASK 请求是否可被该模式自动批准（显式 ASK 规则与 DENY 仍然优先）。
    auto_approves_ask: bool = False
    #: ``ModePermissionContract.side_effect_policy`` 的文案。
    side_effect_policy: str = ""
    #: ``ModePermissionContract.plan_behavior`` 的文案。
    plan_behavior: str = ""
    #: 从该模式回退时的目标（None 表示回退到进入该模式前的模式）。
    restore_target: Optional[PermissionMode] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", PermissionMode(self.mode))


@dataclass(frozen=True)
class PermissionModeTable:
    """不可变权限模式表。

    ``entries`` 必须覆盖 :class:`PermissionMode` 的全部取值：半张表会让某个模式在
    运行时才暴露"没有判定逻辑"，那是最糟糕的失败方式。
    """

    entries: tuple[ModeDescriptor, ...]
    _by_mode: dict[PermissionMode, ModeDescriptor] = field(
        default_factory=dict, init=False, compare=False, repr=False)

    def __post_init__(self) -> None:
        index: dict[PermissionMode, ModeDescriptor] = {}
        for entry in self.entries:
            if entry.mode in index:
                raise ValueError(f"权限模式重复注册: {entry.mode.value}")
            index[entry.mode] = entry
        missing = sorted(
            mode.value for mode in PermissionMode if mode not in index)
        if missing:
            raise ValueError(f"权限模式表缺少条目: {missing}")
        object.__setattr__(self, "_by_mode", index)

    # -- 查询 ---------------------------------------------------------------
    def descriptor(self, mode: PermissionMode | str) -> ModeDescriptor:
        target = PermissionMode(mode)
        return self._by_mode[target]

    def register(
        self,
        *descriptors: ModeDescriptor,
        replace: bool = False,
    ) -> "PermissionModeTable":
        """返回注册后的新表；``replace=False`` 时拒绝覆盖已有模式。"""
        index = dict(self._by_mode)
        for descriptor in descriptors:
            mode = PermissionMode(descriptor.mode)
            if mode in index and not replace:
                raise ValueError(
                    f"权限模式已存在，需显式 replace=True: {mode.value}")
            index[mode] = descriptor
        return PermissionModeTable(
            entries=tuple(sorted(index.values(), key=lambda e: e.order)))

    @property
    def cycle(self) -> tuple[PermissionMode, ...]:
        return tuple(
            entry.mode for entry in
            sorted(self.entries, key=lambda e: e.order))

    @property
    def labels(self) -> dict[PermissionMode, str]:
        return {entry.mode: entry.label for entry in self.entries}

    def rank(self, mode: PermissionMode | str) -> int:
        return self.descriptor(mode).rank

    def restricts_side_effects(self, mode: PermissionMode | str) -> bool:
        return self.descriptor(mode).gate.restricts_side_effects

    def auto_approves_ask(self, mode: PermissionMode | str) -> bool:
        return self.descriptor(mode).auto_approves_ask

    def restrict_reason(
        self,
        mode: PermissionMode | str,
        facts: ModeToolFacts,
    ) -> Optional[str]:
        return self.descriptor(mode).gate.deny_reason(facts)

    def parse(self, raw: object) -> PermissionMode:
        """接受 ``read-only`` / ``read_only`` / ``readonly`` / ``auto`` 等拼写。"""
        normalized = str(raw or "").strip().lower().replace("_", "-")
        for entry in self.entries:
            if normalized == entry.mode.value or normalized in entry.aliases:
                return entry.mode
        accepted = sorted(
            {entry.mode.value for entry in self.entries}
            | {alias for entry in self.entries for alias in entry.aliases})
        raise ValueError(
            f"未知权限模式: {raw!r}；可用: {', '.join(accepted)}")

    def narrow(
        self,
        parent: PermissionMode | str,
        requested: PermissionMode | str,
    ) -> PermissionMode:
        """返回父边界允许的模式：严格度不得低于父边界。"""
        parent_mode = PermissionMode(parent)
        requested_mode = PermissionMode(requested)
        return (
            parent_mode
            if self.rank(parent_mode) <= self.rank(requested_mode)
            else requested_mode
        )


DEFAULT_PERMISSION_MODES = PermissionModeTable(entries=(
    ModeDescriptor(
        mode=PermissionMode.DEFAULT,
        label="默认（按规则审批）",
        rank=2,
        order=0,
        side_effect_policy=(
            "read-only calls may run in parallel; mutating calls run one at a "
            "time and remain subject to approval rules"
        ),
        plan_behavior="no pending plan approval gate",
    ),
    ModeDescriptor(
        mode=PermissionMode.PLAN,
        label="Plan（只读调查并生成计划）",
        rank=0,
        order=1,
        aliases=("plan",),
        gate=READ_ONLY_MODE_GATE,
        side_effect_policy=(
            "side effects denied; only local read-only tools may execute"),
        plan_behavior=(
            "investigation only; submit a plan and wait for explicit approval "
            "before execution"
        ),
        # 退出 Plan 回到按规则审批的默认模式，而不是停在只读。
        restore_target=PermissionMode.DEFAULT,
    ),
    ModeDescriptor(
        mode=PermissionMode.READ_ONLY,
        label="只读",
        rank=1,
        order=2,
        aliases=("readonly",),
        gate=READ_ONLY_MODE_GATE,
        side_effect_policy=(
            "side effects denied; only local read-only tools may execute"),
        plan_behavior="no pending plan approval gate",
    ),
    ModeDescriptor(
        mode=PermissionMode.AUTO_APPROVE,
        label="全自动批准",
        rank=3,
        order=3,
        aliases=("auto", "autoapprove"),
        auto_approves_ask=True,
        side_effect_policy=(
            "read-only calls may run in parallel; mutating calls run one at a "
            "time; routine ASK requests are auto-approved, DENY and explicit "
            "ASK rules remain authoritative"
        ),
        plan_behavior="no pending plan approval gate",
    ),
))


def parse_permission_mode(
    raw: object,
    table: PermissionModeTable = DEFAULT_PERMISSION_MODES,
) -> PermissionMode:
    return table.parse(raw)


def permission_mode_cycle(
    table: PermissionModeTable = DEFAULT_PERMISSION_MODES,
) -> tuple[PermissionMode, ...]:
    return table.cycle


def permission_mode_labels(
    table: PermissionModeTable = DEFAULT_PERMISSION_MODES,
) -> dict[PermissionMode, str]:
    return table.labels


def permission_mode_label(
    mode: PermissionMode | str,
    table: PermissionModeTable = DEFAULT_PERMISSION_MODES,
) -> str:
    return table.descriptor(mode).label


def permission_mode_rank(
    mode: PermissionMode | str,
    table: PermissionModeTable = DEFAULT_PERMISSION_MODES,
) -> int:
    return table.rank(mode)


def narrow_permission_mode(
    parent: PermissionMode | str,
    requested: PermissionMode | str,
    table: PermissionModeTable = DEFAULT_PERMISSION_MODES,
) -> PermissionMode:
    return table.narrow(parent, requested)
