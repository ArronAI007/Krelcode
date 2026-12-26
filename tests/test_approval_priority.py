from __future__ import annotations

import asyncio

from krelcode.contracts.approvals import ActionApprovalRequest, ActionPreview
from krelcode.core.messages import ToolCall
from krelcode.interfaces.ui.approval import ApprovalBroker


def _action_request(risk: str) -> ActionApprovalRequest:
    return ActionApprovalRequest(
        request_id=f"a-{risk}",
        action_id=f"action-{risk}",
        tool_name="deploy",
        purpose="deploy",
        preview=ActionPreview(
            preview_id=f"p-{risk}",
            action_id=f"action-{risk}",
            summary="deploy",
            risk=risk,
        ),
        risk=risk,
    )


def test_broker_serves_higher_risk_first() -> None:
    async def scenario() -> None:
        broker = ApprovalBroker()
        low = asyncio.create_task(
            broker.request(ToolCall("low", "run_command", {}), "low"))
        high = asyncio.create_task(
            broker.request_action(
                ToolCall("high", "deploy", {}),
                "high",
                _action_request("high"),
            ))
        await asyncio.sleep(0)
        first = await broker.next_request()
        assert first is not None and first.tool_call.id == "high"
        assert first.priority == 3
        assert broker.queued == 1
        assert broker.queued_requests[0].tool_call.id == "low"
        broker.resolve("n")
        second = await broker.next_request()
        assert second is not None and second.tool_call.id == "low"
        broker.resolve("n")
        assert await low == "no"
        assert await high == "no"

    asyncio.run(scenario())


def test_cancelled_queued_request_is_removed_from_queue() -> None:
    async def scenario() -> None:
        broker = ApprovalBroker()
        task = asyncio.create_task(
            broker.request(ToolCall("queued", "run_command", {}), "queued"))
        await asyncio.sleep(0)
        assert broker.queued == 1
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert broker.queued == 0
        assert broker.queued_requests == ()

        next_task = asyncio.create_task(
            broker.request(ToolCall("after-cancel", "run_command", {}), "next"))
        await asyncio.sleep(0)
        next_request = await broker.next_request()
        assert next_request is not None
        assert next_request.tool_call.id == "after-cancel"
        broker.resolve("n")
        assert await next_task == "no"

    asyncio.run(scenario())
