"""Durable delegation grant and revocation store."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Mapping

from krelcode.contracts.delegation_verification import DelegationGrant


class DelegationGrantStoreError(RuntimeError):
    pass


class LocalDelegationGrantStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._grants: dict[str, DelegationGrant] = {}
        self._load()

    def put(self, grant: DelegationGrant) -> DelegationGrant:
        current = self._grants.get(grant.grant_id)
        if current is not None and current.revoked_at is not None:
            return current
        self._grants[grant.grant_id] = grant
        self._save()
        return grant

    def get(self, grant_id: str) -> DelegationGrant | None:
        return self._grants.get(str(grant_id or ""))

    def for_contract(self, delegation_id: str) -> DelegationGrant | None:
        matches = sorted(
            (
                grant for grant in self._grants.values()
                if grant.delegation_id == delegation_id
            ),
            key=lambda item: item.issued_at,
            reverse=True,
        )
        return matches[0] if matches else None

    def revoke(
        self,
        grant_id: str,
        *,
        revoked_at: float,
    ) -> bool:
        current = self._grants.get(str(grant_id or ""))
        if current is None:
            return False
        self._grants[current.grant_id] = replace(
            current,
            revoked_at=max(0.0, float(revoked_at)),
        )
        self._save()
        return True

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise DelegationGrantStoreError(
                f"读取 delegation grants 失败: {exc}") from exc
        records = raw.get("grants") if isinstance(raw, Mapping) else ()
        for item in records if isinstance(records, list) else ():
            if not isinstance(item, Mapping):
                continue
            try:
                grant = DelegationGrant.from_mapping(item)
            except (TypeError, ValueError):
                continue
            self._grants[grant.grant_id] = grant

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps({
                "version": 1,
                "grants": [
                    item.to_dict()
                    for item in sorted(
                        self._grants.values(),
                        key=lambda value: (value.issued_at, value.grant_id),
                    )
                ],
            }, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, self.path)


__all__ = [
    "DelegationGrantStoreError",
    "LocalDelegationGrantStore",
]
