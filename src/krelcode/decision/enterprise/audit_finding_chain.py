"""Hash-chain helpers for derived audit Finding records."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping

from .audit import canonical_json


def finding_record_digest(
    previous_hash: str,
    payload: Mapping[str, object],
) -> str:
    material = (
        previous_hash.encode("ascii")
        + canonical_json(payload).encode("utf-8")
    )
    return hashlib.sha256(material).hexdigest()


__all__ = ["finding_record_digest"]
