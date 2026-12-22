"""Structural view of a Task Capability Grant for command preparation.

`jobs` 层不允许 import `contracts`（分层白名单），因此把执行时真正读取的
最小属性面声明为 Protocol；契约层的 ``TaskCapabilityGrant`` 按结构满足它。
"""

from __future__ import annotations

from typing import Protocol, Tuple, runtime_checkable

__all__ = ["CapabilityGrantLike"]


@runtime_checkable
class CapabilityGrantLike(Protocol):
    @property
    def expired(self) -> bool: ...

    @property
    def package_install(self) -> bool: ...

    @property
    def network_domains(self) -> Tuple[str, ...]: ...

    @property
    def write_roots(self) -> Tuple[str, ...]: ...
