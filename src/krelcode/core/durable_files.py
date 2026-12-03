"""Crash-safe local file replacement helpers."""

from __future__ import annotations

import os
import uuid
from pathlib import Path


def fsync_directory(path: Path) -> None:
    """Persist a directory entry when the platform supports directory fsync."""
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        try:
            os.fsync(descriptor)
        except OSError:
            pass
    finally:
        os.close(descriptor)


def atomic_write_text(
    path: Path,
    text: str,
    *,
    mode: int = 0o600,
    temporary_suffix: str = ".tmp",
) -> None:
    """Write, fsync, replace and fsync the parent directory.

    The temporary name is unique per writer: a fixed ``*.tmp`` name makes two
    processes writing the same target race on ``os.replace`` (one of them then
    observes ``FileNotFoundError`` for the temp file it no longer owns).
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = target.with_suffix(
        target.suffix + temporary_suffix + "." + uuid.uuid4().hex[:12])
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temporary, mode)
        except OSError:
            pass
        os.replace(temporary, target)
        fsync_directory(target.parent)
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


__all__ = ["atomic_write_text", "fsync_directory"]
