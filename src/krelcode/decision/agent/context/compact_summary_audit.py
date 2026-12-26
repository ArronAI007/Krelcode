"""Coverage metadata attached to a structured compact summary."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping, Sequence


@dataclass(frozen=True)
class CompactionCoverage:
    start: int = 0
    end: int = 0
    digest: str = ""
    source_refs: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        object.__setattr__(self, "start", max(0, int(self.start)))
        object.__setattr__(self, "end", max(0, int(self.end)))
        object.__setattr__(self, "digest", str(self.digest or "").strip())
        object.__setattr__(
            self,
            "source_refs",
            tuple(dict.fromkeys(
                text for item in self.source_refs
                if (text := str(item).strip())
            )),
        )

    def merged(self, other: "CompactionCoverage") -> "CompactionCoverage":
        starts = [
            item.start
            for item in (self, other)
            if item.end > 0 or item.start > 0
        ]
        return CompactionCoverage(
            start=min(starts) if starts else 0,
            end=max(self.end, other.end),
            digest=other.digest or self.digest,
            source_refs=tuple(dict.fromkeys(
                (*self.source_refs, *other.source_refs))),
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "coverage_start": self.start,
            "coverage_end": self.end,
            "coverage_digest": self.digest,
            "source_refs": list(self.source_refs),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "CompactionCoverage":
        refs = raw.get("source_refs", raw.get("sr", ()))
        return cls(
            start=_int(raw.get("coverage_start", raw.get("cs", 0))),
            end=_int(raw.get("coverage_end", raw.get("ce", 0))),
            digest=str(
                raw.get("coverage_digest", raw.get("cd", "")) or ""),
            source_refs=(
                tuple(str(item) for item in refs)
                if isinstance(refs, Sequence)
                and not isinstance(refs, (str, bytes, bytearray))
                else ()
            ),
        )


def _int(value: object) -> int:
    try:
        return max(0, int(str(value)))
    except (TypeError, ValueError):
        return 0


__all__ = ["CompactionCoverage"]
