"""Per-task current Action id.

Read-only tools run concurrently inside one turn.  A single mutable field on
the loop would be overwritten by whichever tool started last, so the value is
kept in a ``ContextVar``; UI/steering code still falls back to the loop state
when it reads from outside a tool task.
"""

from __future__ import annotations

from contextvars import ContextVar, Token

_CURRENT_ACTION_ID: ContextVar[str] = ContextVar(
    "krelcode_current_action_id", default="")


def current_action_id() -> str:
    return _CURRENT_ACTION_ID.get()


def set_current_action_id(value: str | None) -> Token[str]:
    return _CURRENT_ACTION_ID.set(str(value or ""))


def reset_current_action_id(token: Token[str]) -> None:
    _CURRENT_ACTION_ID.reset(token)


__all__ = [
    "current_action_id",
    "reset_current_action_id",
    "set_current_action_id",
]
