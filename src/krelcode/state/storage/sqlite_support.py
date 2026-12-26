"""Shared SQLite connection setup for local durable stores.

Every local index in this codebase used to repeat the same four lines: connect,
set ``row_factory``, set ``busy_timeout``, switch to WAL. The last one is a trap:
``PRAGMA journal_mode = WAL`` needs a moment of exclusive access, and when another
process is mid-transaction SQLite fails it with ``database is locked`` *without*
consulting ``busy_timeout``. A perfectly healthy concurrent write therefore
surfaced as "store 失败: database is locked".

WAL is a persistent property of the database file, so it only has to stick once.
:func:`connect_sqlite` applies it best-effort: first connection (or first after a
crash) switches the file, concurrent connections keep whatever mode the file has.
"""

from __future__ import annotations

import sqlite3
from typing import Optional, Union
from pathlib import Path

__all__ = ["connect_sqlite"]

DEFAULT_TIMEOUT_SECONDS = 30.0


def connect_sqlite(
    path: Union[str, Path],
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    check_same_thread: bool = True,
    wal: bool = True,
) -> sqlite3.Connection:
    """Open ``path`` with the timeout/WAL settings every durable store expects."""
    connection = sqlite3.connect(
        path, timeout=timeout, check_same_thread=check_same_thread)
    connection.row_factory = sqlite3.Row
    connection.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
    if wal:
        _enable_wal(connection)
    connection.execute("PRAGMA synchronous = NORMAL")
    return connection


def _enable_wal(connection: sqlite3.Connection) -> Optional[str]:
    try:
        connection.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        # Another connection is mid-switch; the mode is persistent, so a later
        # connection will complete it. Never fail a write over this.
        return None
    return "wal"
