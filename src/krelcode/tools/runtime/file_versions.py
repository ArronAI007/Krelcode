"""Session-scoped file version registry.

Why this exists: an agent can read a file, the user (or another process) edits
it, and a later whole-file ``write_file`` would silently discard that work.
The registry remembers the digest the agent last saw so the write path can
reject a stale overwrite instead of guessing.

Scope rules:

- One registry per ``AgentLoop``; never a module-level singleton.
- Keys are absolute resolved workspace paths.
- Digests cover the **full** file body, before redaction or line-range slicing.
- The registry is execution state, not a contract DTO: it lives under
  ``tools`` and is injected through ``ToolServices.file_versions``.
"""

from __future__ import annotations

import threading
from typing import Dict, Optional

__all__ = ["InMemoryFileVersionRegistry"]


class InMemoryFileVersionRegistry:
    """Thread-safe, non-durable, per-session file digest registry."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._versions: Dict[str, str] = {}

    def get(self, path: str) -> Optional[str]:
        with self._lock:
            return self._versions.get(str(path))

    def record(self, path: str, digest: str) -> None:
        key = str(path or "").strip()
        value = str(digest or "").strip()
        if not key or not value:
            return
        with self._lock:
            self._versions[key] = value

    def forget(self, path: str) -> None:
        with self._lock:
            self._versions.pop(str(path), None)
