"""Task-aware Skill shortlist ranking.

Kept separate from SkillManager so discovery, selection and prompt-index
caching stay readable and under the repository file-size ratchet.
"""

from __future__ import annotations

import html
import re
from typing import Sequence

from .models import Skill
from .usage import SkillUsageOutcome, SkillUsageRecord


def render_shortlist(
    skills: Sequence[Skill],
    usage_records: Sequence[SkillUsageRecord],
    goal: str,
    *,
    limit: int = 5,
) -> str:
    query = " ".join(str(goal or "").casefold().split())
    if not query:
        return ""
    terms = tuple(dict.fromkeys(
        term for term in re.findall(
            r"[a-z0-9][a-z0-9_.-]{1,}|[\u4e00-\u9fff]{2,}", query)
        if term not in {"skill", "skills", "技能", "使用", "一个"}
    ))
    usage: dict[str, list[int]] = {}
    for record in usage_records:
        stats = usage.get(record.skill_name)
        if stats is None:
            stats = [0, 0, 0]
            usage[record.skill_name] = stats
        stats[0] += 1
        if record.outcome is SkillUsageOutcome.SUCCESS:
            stats[1] += 1
        elif record.outcome is SkillUsageOutcome.FAILURE:
            stats[2] += 1
    ranked: list[tuple[float, str, str]] = []
    for skill in skills:
        name = skill.name.casefold()
        description = skill.description.casefold()
        applicability = skill.applicability.casefold()
        score = 0.0
        if name and name in query:
            score += 20
        if name.replace("_", " ") in query or name.replace("-", " ") in query:
            score += 10
        for term in terms:
            if term in name:
                score += 6
            if term in applicability:
                score += 3
            if term in description:
                score += 2
        stats = usage.get(skill.name)
        warning = ""
        if stats is not None and stats[0] >= 2:
            completed = stats[1] + stats[2]
            if completed and stats[1] / completed < 0.5:
                score -= 3
                warning = "recent failures; verify before use"
            elif completed and stats[1] / completed >= 0.8:
                score += 2
        if score <= 0:
            continue
        summary = skill.description[:180]
        if warning:
            summary += " · warning: " + warning
        ranked.append((score, skill.name, summary))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    if not ranked:
        return ""
    lines = [
        f'<skill_candidates task="{html.escape(str(goal)[:300], quote=True)}">',
        "Task-specific candidates. Prefer these before scanning the full index; "
        "still load the chosen skill with load_skill.",
    ]
    lines.extend(
        f"- {name}: {html.escape(summary, quote=False)}"
        for _score, name, summary in ranked[:max(1, min(limit, 10))]
    )
    lines.append("</skill_candidates>")
    return "\n".join(lines)


__all__ = ["render_shortlist"]
