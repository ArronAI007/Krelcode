"""Daemon-backed client for connection-independent runtime tasks."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, cast

from krelcode.contracts.application import ApplicationRequest
from .client_transport import DaemonClient
from .protocol import DEFAULT_RPC_TIMEOUT


class DaemonTaskClient:
    def __init__(
        self,
        workspace_root: Path,
        *,
        client: Optional[DaemonClient] = None,
        idle_timeout: Optional[float] = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.client = client or DaemonClient(self.workspace_root)
        self.idle_timeout = idle_timeout

    async def submit(
        self,
        message: str,
        *,
        application: Optional[ApplicationRequest] = None,
        task_id: str = "",
        parent_task_id: str = "",
        idempotency_key: str = "",
    ) -> Dict[str, Any]:
        return cast(Dict[str, Any], await self._request("task.submit", {
            "message": message,
            "application": (
                application.to_dict() if application is not None else None),
            "task_id": task_id,
            "parent_task_id": parent_task_id,
            "idempotency_key": idempotency_key,
        }))

    async def attach(self, task_id: str) -> Dict[str, Any]:
        return cast(
            Dict[str, Any],
            await self._request("task.attach", {"task_id": task_id}),
        )

    async def inspect(self, task_id: str) -> Dict[str, Any]:
        return cast(
            Dict[str, Any],
            await self._request("task.inspect", {"task_id": task_id}),
        )

    async def steer(self, task_id: str, message: str) -> bool:
        data = await self._request("task.steer", {
            "task_id": task_id,
            "message": message,
        })
        return bool(data.get("steered"))

    async def resolve_approval(
        self,
        task_id: str,
        request_id: str,
        decision: str,
    ) -> bool:
        data = await self._request("task.approval", {
            "task_id": task_id,
            "request_id": request_id,
            "decision": decision,
        })
        return bool(data.get("resolved"))

    async def resolve_user_input(
        self,
        task_id: str,
        request_id: str,
        content: str,
        *,
        action: str = "submit",
    ) -> bool:
        data = await self._request("task.user_input", {
            "task_id": task_id,
            "request_id": request_id,
            "content": content,
            "action": action,
        })
        return bool(data.get("resolved"))

    async def events(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1_000,
    ) -> List[Dict[str, Any]]:
        data = await self._request("task.events", {
            "task_id": task_id,
            "after_sequence": max(0, int(after_sequence)),
            "limit": max(1, int(limit)),
        })
        rows = data.get("events")
        return [dict(item) for item in rows] if isinstance(rows, list) else []

    async def list(self) -> List[Dict[str, Any]]:
        data = await self._request("task.list", {})
        return [dict(item) for item in data] if isinstance(data, list) else []

    async def capacity_snapshot(self) -> Dict[str, Any]:
        return cast(
            Dict[str, Any],
            await self._request("capacity.snapshot", {}),
        )

    async def drain(self, timeout_seconds: float = 30.0) -> List[str]:
        data = await self._request("runtime.drain", {
            "timeout_seconds": max(0.0, float(timeout_seconds)),
        })
        rows = data.get("interrupted")
        return [str(item) for item in rows] if isinstance(rows, list) else []

    async def cancel(self, task_id: str) -> bool:
        data = await self._request("task.cancel", {"task_id": task_id})
        return bool(data.get("cancelled"))

    async def interrupt_action(
        self,
        task_id: str,
        reason: str = "",
    ) -> bool:
        data = await self._request("task.interrupt_action", {
            "task_id": task_id,
            "reason": reason,
        })
        return bool(data.get("interrupted"))

    async def pause(self, task_id: str) -> bool:
        data = await self._request("task.pause", {"task_id": task_id})
        return bool(data.get("paused"))

    async def resume(self, task_id: str) -> bool:
        data = await self._request("task.resume", {"task_id": task_id})
        return bool(data.get("resumed"))

    async def wake(
        self,
        task_id: str,
        *,
        source: str = "external_message",
        wait_id: str = "",
        resume_token: str = "",
        event_type: str = "",
        payload: Optional[Dict[str, Any]] = None,
    ) -> bool:
        data = await self._request("task.wake", {
            "task_id": task_id,
            "source": source,
            "wait_id": wait_id,
            "resume_token": resume_token,
            "event_type": event_type,
            "payload": payload or {},
        })
        return bool(data.get("accepted"))

    async def recover(self, task_id: str) -> Dict[str, Any]:
        return cast(
            Dict[str, Any],
            await self._request(
                "task.recover", {"task_id": task_id}, timeout=60.0),
        )

    async def compensate(
        self,
        task_id: str,
        effect_id: str,
        *,
        succeeded: bool = True,
        compensation: str = "",
        evidence: Optional[Dict[str, Any]] = None,
    ) -> bool:
        data = await self._request("task.compensate", {
            "task_id": task_id,
            "effect_id": effect_id,
            "succeeded": succeeded,
            "compensation": compensation,
            "evidence": evidence or {},
        })
        return bool(data.get("updated"))

    async def _request(
        self,
        operation: str,
        params: Dict[str, Any],
        *,
        timeout: float = DEFAULT_RPC_TIMEOUT,
    ) -> Any:
        await self.client.ensure_started(idle_timeout=self.idle_timeout)
        return await self.client.request(operation, params, timeout=timeout)


__all__ = ["DaemonTaskClient"]
