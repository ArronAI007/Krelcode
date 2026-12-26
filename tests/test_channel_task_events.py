"""Durable task journal records decode into semantic Channel events."""

from __future__ import annotations

from krelcode.interfaces.channel.task_events import decode_task_event
from krelcode.core.events import RunFinished, ToolCallStarted, UserInputRequested


def record(
    event_type: str,
    event: dict[str, object],
    *,
    sequence: int = 1,
) -> dict[str, object]:
    return {
        "task_id": "task-1",
        "parent_task_id": "",
        "sequence": sequence,
        "event_type": event_type,
        "timestamp": 1.5,
        "payload": {
            "session_id": "session-1",
            "call_id": "call-1",
            "session_event": event,
        },
    }


def test_decode_task_event_run_and_tool_events() -> None:
    finished = decode_task_event(record(
        "RunFinished",
        {"final_text": "done", "turn_id": "turn-1"},
    ))
    tool = decode_task_event(record(
        "ToolCallStarted",
        {"tool_call": {
            "id": "tool-1",
            "name": "read_file",
            "arguments": {"path": "README.md"},
        }},
        sequence=2,
    ))

    assert finished is not None
    assert finished.task_id == "task-1"
    assert finished.session_id == "session-1"
    assert isinstance(finished.event, RunFinished)
    assert finished.event.final_text == "done"
    assert tool is not None
    assert isinstance(tool.event, ToolCallStarted)
    assert tool.event.tool_call.name == "read_file"
    assert tool.sequence == 2


def test_decode_task_event_user_input() -> None:
    decoded = decode_task_event(record(
        "UserInputRequested",
        {
            "request_id": "input-1",
            "prompt": "Choose target",
            "options": ["staging", "production"],
            "allow_free_text": False,
        },
    ))

    assert decoded is not None
    assert isinstance(decoded.event, UserInputRequested)
    assert decoded.event.request_id == "input-1"
    assert decoded.event.options == ("staging", "production")


def test_unknown_task_event_is_ignored() -> None:
    assert decode_task_event(record(
        "FutureEvent",
        {"value": 1},
    )) is None

