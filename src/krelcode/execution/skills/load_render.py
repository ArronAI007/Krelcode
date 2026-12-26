"""Render the bounded <skill> block returned by load_skill."""

from __future__ import annotations

import html
from typing import Sequence

from krelcode.core.tokens import estimate_text_tokens
from .models import Skill, SkillResource
from .selection import SkillSelectionDecision

MAX_LOADED_SKILL_TOKENS = 20_000
MAX_ARGUMENTS_TOKENS = 5_000


def _bounded_tokens(text: str, maximum: int, marker: str) -> str:
    if estimate_text_tokens(text) <= maximum:
        return text
    limit = len(text)
    while limit > 0:
        candidate = text[:limit]
        if estimate_text_tokens(candidate) <= maximum:
            return candidate + marker
        limit = int(limit * 0.85)
    return marker


def render_skill_content(
    skill: Skill,
    decision: SkillSelectionDecision,
    body: str,
    arguments: str,
    resources: Sequence[SkillResource],
    *,
    append_arguments: bool = True,
    resource_count: int = 0,
) -> str:
    arguments = _bounded_tokens(
        arguments, MAX_ARGUMENTS_TOKENS, "\n…[arguments truncated]")
    has_placeholder = "$ARGUMENTS" in body or "${ARGUMENTS}" in body
    variables = {
        "${SKILL_DIR}": str(skill.directory),
        "$SKILL_DIR": str(skill.directory),
        "${ARGUMENTS}": arguments,
        "$ARGUMENTS": arguments,
    }
    for key, value in variables.items():
        body = body.replace(key, value)
    if arguments and not has_placeholder and append_arguments:
        body = body.rstrip() + "\n\n## User arguments\n\n" + arguments
    body = _bounded_tokens(
        body, MAX_LOADED_SKILL_TOKENS, "\n\n…[skill body truncated]")
    lines = [
        f'<skill name="{skill.name}" '
        f'source="{html.escape(skill.source, quote=True)}" '
        f'version="{html.escape(skill.version, quote=True)}" '
        f'manifest_hash="{decision.manifest_hash}">',
        f"Location: {html.escape(str(skill.directory), quote=False)}",
    ]
    if skill.allowed_tools:
        lines.append(
            "Allowed tools (enforced; discovery tools remain available): "
            + ", ".join(skill.allowed_tools))
    if resources:
        lines.append("Resources:")
        lines.extend(f"- {r.kind}: {r.path}" for r in resources)
    elif resource_count > 0:
        lines.append(
            f"Resources: {resource_count} files available; "
            'call skill(action="resources") when needed.')
    lines.extend([body.rstrip(), "</skill>"])
    return "\n".join(lines)


def already_loaded_marker(
    skill: Skill,
    decision: SkillSelectionDecision,
) -> str:
    return (
        f'<skill name="{skill.name}" '
        f'manifest_hash="{decision.manifest_hash}" already_loaded="true">\n'
        "This Skill and arguments were loaded earlier in this turn; "
        "follow the previous <skill> block.\n</skill>"
    )


__all__ = ["already_loaded_marker", "render_skill_content"]
