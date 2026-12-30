"""Task executors owned by the Agent gateway."""

from __future__ import annotations

from typing import Callable, Optional
from krelcode.contracts.gateway_decision import GatewayLayer
from krelcode.contracts.gateway_ports import GatewayQuotaPort
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort


def build_quota_executor(
    executor: RuntimeTaskExecutorPort,
    quota: Optional[GatewayQuotaPort],
    *,
    reservation_id: str = "",
    on_settled: Optional[
        Callable[[RuntimeTask, Optional[str], Optional[BaseException]], None]
    ] = None,
    bypass_wrapper: bool = False,
) -> RuntimeTaskExecutorPort:
    """Wrap with quota settlement unless the local fast path owns no wrapper."""
    if bypass_wrapper and quota is None:
        return executor
    return _QuotaReleasingExecutor(
        executor, quota,
        reservation_id=reservation_id, on_settled=on_settled)


def release_quota_wrapper(executor: RuntimeTaskExecutorPort) -> None:
    if isinstance(executor, _QuotaReleasingExecutor):
        executor.release()


class _QuotaReleasingExecutor(RuntimeTaskExecutorPort):
    def __init__(
        self,
        executor: RuntimeTaskExecutorPort,
        quota: Optional[GatewayQuotaPort],
        reservation_id: str = "",
        on_settled: Optional[
            Callable[[RuntimeTask, Optional[str], Optional[BaseException]], None]
        ] = None,
    ) -> None:
        self.executor = executor
        self.quota = quota
        self.reservation_id = reservation_id
        self.on_settled = on_settled
        self._released = False

    async def execute(self, task: RuntimeTask) -> str:
        try:
            result = await self.executor.execute(task)
        except BaseException as exc:
            if self.on_settled is not None:
                self.on_settled(task, None, exc)
            raise
        else:
            if self.on_settled is not None:
                self.on_settled(task, result, None)
            return result
        finally:
            self.release()

    def release(self) -> None:
        if self.quota is None or self._released:
            return
        self._released = True
        settle = getattr(self.quota, "settle", None)
        if self.reservation_id and callable(settle):
            try:
                settle(
                    self.reservation_id,
                    tokens=0,
                    cost_usd=0.0,
                    usage_known=True,
                )
                return
            except KeyError:
                pass
        release = getattr(self.quota, "release", None)
        if not callable(release):
            return
        release(layer=GatewayLayer.AGENT)
