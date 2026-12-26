"""Local SQLite 连接的并发约定。

所有本地索引（derived view、data plane、artifact metadata、storage lifecycle、memory
metadata）共用 :func:`connect_sqlite`。这里钉住它的两条关键行为：

1. ``busy_timeout`` 必须生效；
2. 切换 WAL 不能因为"别的连接正持着读事务"就把一次正常的写入变成
   ``database is locked``（``PRAGMA journal_mode`` 不遵守 busy_timeout，这是
   SQLite 的已知行为，也是全量测试里偶发失败的根因）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from krelcode.state.storage.sqlite_support import connect_sqlite


def _database(tmp_path: Path) -> Path:
    path = tmp_path / "index.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE t (x INTEGER)")
    connection.execute("INSERT INTO t VALUES (1)")
    connection.commit()
    connection.close()
    return path


def test_connect_sqlite_applies_busy_timeout(tmp_path: Path) -> None:
    connection = connect_sqlite(_database(tmp_path), timeout=5.0)

    assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    connection.close()


def test_connect_sqlite_switches_to_wal_when_uncontended(tmp_path: Path) -> None:
    connection = connect_sqlite(_database(tmp_path))

    assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    connection.close()


def test_wal_switch_tolerates_a_concurrent_reader(tmp_path: Path) -> None:
    """另一个连接持着读事务时，连接本身必须仍然成功。"""
    path = _database(tmp_path)
    reader = sqlite3.connect(path)
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM t").fetchall()
    try:
        connection = connect_sqlite(path, timeout=1.0)

        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 1000
        assert connection.execute("SELECT count(*) FROM t").fetchone()[0] == 1
        connection.close()
    finally:
        reader.rollback()
        reader.close()


def test_raw_wal_switch_would_have_failed(tmp_path: Path) -> None:
    """回归锚点：说明为什么需要 best-effort（旧写法在这里直接 locked）。"""
    path = _database(tmp_path)
    reader = sqlite3.connect(path)
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM t").fetchall()
    try:
        raw = sqlite3.connect(path, timeout=1.0)
        raw.execute("PRAGMA busy_timeout = 1000")
        try:
            raw.execute("PRAGMA journal_mode = WAL")
        except sqlite3.OperationalError as exc:
            assert "locked" in str(exc)
        else:  # pragma: no cover - SQLite 版本差异下的兜底
            assert raw.execute(
                "PRAGMA journal_mode").fetchone()[0] in {"wal", "delete"}
        finally:
            raw.close()
    finally:
        reader.rollback()
        reader.close()
