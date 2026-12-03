"""Environment-bound query startup, waiting and completion bookkeeping.

The work is grouped by turn phase so each file owns one stage:
prepare (`runtime_environment_start`) → wait (`runtime_environment_wait`)
→ finish (`runtime_environment_finish`). This module keeps the stable
`EnvironmentQueryMixin` import surface used by `AgentRuntime`.
"""

from __future__ import annotations

from .runtime_environment_finish import EnvironmentFinishMixin
from .runtime_environment_start import EnvironmentStartMixin
from .runtime_environment_support import EnvironmentQueryHost
from .runtime_environment_wait import EnvironmentWaitMixin


class EnvironmentQueryMixin(
    EnvironmentStartMixin,
    EnvironmentWaitMixin,
    EnvironmentFinishMixin,
):
    """Phase-grouped environment mixin consumed by `AgentRuntime`."""


__all__ = ["EnvironmentQueryHost", "EnvironmentQueryMixin"]
