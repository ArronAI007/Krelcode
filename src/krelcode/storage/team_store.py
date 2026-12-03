"""Atomic local storage for durable team state."""

from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Mapping

from ..contracts.team import TeamState
from ..contracts.team_store import TeamStorePort
from ..core.durable_files import atomic_write_text


class TeamStoreError(RuntimeError):
    pass


class LocalTeamStore(TeamStorePort):
    VERSION = 1

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._states: dict[str, TeamState] = {}
        self._load()

    def get(self, team_id: str) -> TeamState | None:
        with self._serialized():
            return self._states.get(str(team_id or ""))

    def list(self) -> tuple[TeamState, ...]:
        with self._serialized():
            return tuple(
                self._states[key] for key in sorted(self._states))

    def put(self, state: TeamState) -> TeamState:
        with self._serialized():
            self._states[state.manifest.team_id] = state
            self._save()
            return state

    def mutate(
        self,
        team_id: str,
        update: Callable[[TeamState], TeamState],
    ) -> TeamState:
        with self._serialized():
            current = self._states.get(str(team_id or ""))
            if current is None:
                raise KeyError(f"未知 Team: {team_id}")
            updated = update(current)
            if updated.manifest.team_id != current.manifest.team_id:
                raise TeamStoreError("Team mutation 改变了 team_id")
            self._states[updated.manifest.team_id] = updated
            self._save()
            return updated

    @contextmanager
    def _serialized(self) -> Iterator[None]:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self.path.with_suffix(self.path.suffix + ".lock")
            descriptor = os.open(
                lock_path,
                os.O_RDWR | os.O_CREAT,
                0o600,
            )
            try:
                try:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_EX)
                except (ImportError, OSError):
                    pass
                self._load()
                yield
            finally:
                try:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                except (ImportError, OSError):
                    pass
                os.close(descriptor)

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self._states = {}
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise TeamStoreError(f"读取 Team store 失败: {exc}") from exc
        if not isinstance(raw, Mapping):
            raise TeamStoreError("Team store 根对象无效")
        if int(str(raw.get("version") or 0)) != self.VERSION:
            raise TeamStoreError("Team store 版本不兼容")
        teams = raw.get("teams")
        self._states = {}
        if not isinstance(teams, list):
            return
        for item in teams:
            if not isinstance(item, Mapping):
                continue
            try:
                state = TeamState.from_dict(item)
            except (TypeError, ValueError):
                continue
            self._states[state.manifest.team_id] = state

    def _save(self) -> None:
        atomic_write_text(self.path, json.dumps({
            "version": self.VERSION,
            "teams": [
                self._states[key].to_dict()
                for key in sorted(self._states)
            ],
        }, ensure_ascii=False, sort_keys=True, default=str) + "\n")


__all__ = ["LocalTeamStore", "TeamStoreError"]
