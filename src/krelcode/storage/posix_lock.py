"""Best-effort POSIX advisory lock that stays importable on Windows.

``fcntl`` is POSIX-only; importing it lazily through ``importlib`` keeps the
Windows type-check and runtime paths clean (the lock is simply skipped there).
"""

from __future__ import annotations

import importlib

__all__ = ["lock_fd", "unlock_fd"]


def _call(flag_name: str, descriptor: int) -> None:
    try:
        module = importlib.import_module("fcntl")
    except ImportError:
        return
    flock = getattr(module, "flock", None)
    flag = getattr(module, flag_name, None)
    if callable(flock) and flag is not None:
        try:
            flock(descriptor, flag)
        except OSError:
            return


def lock_fd(descriptor: int) -> None:
    _call("LOCK_EX", descriptor)


def unlock_fd(descriptor: int) -> None:
    _call("LOCK_UN", descriptor)
