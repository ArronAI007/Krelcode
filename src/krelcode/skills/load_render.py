"""Render the bounded <skill> block returned by load_skill."""

from __future__ import annotations

import html
from typing import Sequence

from .models import Skill, SkillResource
from .selection import SkillSelectionDecision

MAX_LOADED_SKILL_CHARS = 80_000
MAX_ARGUMENTS_CHARS = 20_000


def render_skill_content(
    skill: Skill,
    decision: SkillSelectionDecision,
    body: str,
    arguments: str,
    resources: Sequence[SkillResource],
) -> str:
    if len(arguments) > MAX_ARGUMENTS_CHARS:
        arguments = (
            arguments[:MAX_ARGUMENTS_CHARS] + "\n…[arguments truncated]")
    has_placeholder = "$ARGUMENTS" in body or "${ARGUMENTS}" in body
    variables = {
        "${SKILL_DIR}": str(skill.directory),
        "$SKILL_DIR": str(skill.directory),
        "${ARGUMENTS}": arguments,
        "$ARGUMENTS": arguments,
    }
    for key, value in variables.items():
        body = body.replace(key, value)
    if arguments and not has_placeholder:
        body = body.rstrip() + "\n\n## User arguments\n\n" + arguments
    if len(body) > MAX_LOADED_SKILL_CHARS:
        body = body[:MAX_LOADED_SKILL_CHARS] + "\n\n…[skill body truncated]"
    lines = [
        f'<skill name="{skill.name}" '
        f'source="{html.escape(skill.source, quote=True)}" '
        f'version="{html.escape(skill.version, quote=True)}" '
        f'manifest_hash="{decision.manifest_hash}">',
        f"Location: {html.escape(str(skill.directory), quote=False)}",
    ]
    if skill.allowed_tools:
        lines.append(
            "Allowed tools (enforced for this turn): "
            + ", ".join(skill.allowed_tools))
    if resources:
        lines.append("Resources:")
        lines.extend(f"- {r.kind}: {r.path}" for r in resources)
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
