"""Value objects shared by structured compact summaries."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

_MAX_ITEM_CHARS = 1_200


class CompactSummaryError(ValueError):
    """A model-produced summary does not satisfy the schema."""


def _bounded(value: object, limit: int) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _required_string(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CompactSummaryError(f"{field} 必须是非空字符串")
    return _bounded(value, _MAX_ITEM_CHARS)


@dataclass(frozen=True)
class CompactFile:
    path: str
    status: str = "touched"
    note: str = ""

    def as_dict(self) -> dict[str, object]:
        return {"path": self.path, "status": self.status, "note": self.note}

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "CompactFile":
        if not isinstance(raw, Mapping):
            raise CompactSummaryError("files[] 必须是 object")
        path = _required_string(raw.get("path"), "files[].path")
        status = _bounded(raw.get("status", "touched"), 80).lower()
        if status not in {"created", "modified", "read", "touched"}:
            raise CompactSummaryError(f"files[].status 非法: {status}")
        return cls(
            path=path,
            status=status,
            note=_bounded(raw.get("note", ""), _MAX_ITEM_CHARS),
        )


@dataclass(frozen=True)
class CompactTestStatus:
    name: str
    status: str = "unknown"
    detail: str = ""

    def as_dict(self) -> dict[str, object]:
        return {"name": self.name, "status": self.status, "detail": self.detail}

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "CompactTestStatus":
        if not isinstance(raw, Mapping):
            raise CompactSummaryError("tests[] 必须是 object")
        name = _required_string(raw.get("name"), "tests[].name")
        status = _bounded(raw.get("status", "unknown"), 80).lower()
        if status not in {"passed", "failed", "skipped", "unknown"}:
            raise CompactSummaryError(f"tests[].status 非法: {status}")
        return cls(
            name=name,
            status=status,
            detail=_bounded(raw.get("detail", ""), _MAX_ITEM_CHARS),
        )


__all__ = [
    "CompactFile",
    "CompactSummaryError",
    "CompactTestStatus",
]
