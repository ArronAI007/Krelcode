"""Task-workspace persistence helpers for Skill script execution."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from krelcode.contracts.tool import ToolContext
from krelcode.core.fsutils import FileChangedError, UnsafeFileError
from krelcode.execution.tools.paths import PathOutsideWorkspaceError, atomic_write_text, resolve_in_workspace
from .selection import SkillSelectionDecision


def persist_skill_run(
    ctx: ToolContext,
    *,
    skill_name: str,
    script: str,
    script_path: Path,
    output: str,
    exit_code: int,
    duration_ms: int,
    environment_id: str,
    version: str,
    decision: SkillSelectionDecision,
) -> tuple[str, str]:
    safe_name = "".join(
        char if char.isalnum() or char in {"-", "_"} else "_"
        for char in f"{skill_name}-{Path(script).stem}"
    )[:160]
    try:
        log_path = resolve_in_workspace(
            ctx, f"logs/skills/{safe_name}.log")
        evidence_path = resolve_in_workspace(
            ctx, f"evidence/skills/{safe_name}.json")
    except (PathOutsideWorkspaceError, ValueError):
        return "", ""
    digest = hashlib.sha256(script_path.read_bytes()).hexdigest()
    log_text = "\n".join((
        f"skill={skill_name}",
        f"version={version}",
        f"script={script}",
        f"environment_id={environment_id}",
        f"exit_code={exit_code}",
        f"duration_ms={duration_ms}",
        "",
        output,
    ))
    evidence = {
        "type": "skill_script_execution",
        "skill": skill_name,
        "skill_version": version,
        "script": script,
        "script_digest": digest,
        "environment_id": environment_id,
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "selection": decision.as_dict(),
    }
    try:
        atomic_write_text(log_path, log_text)
        atomic_write_text(evidence_path, json.dumps(
            evidence,
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
        ) + "\n")
    except (OSError, UnsafeFileError, FileChangedError):
        return "", ""
    return (
        log_path.relative_to(ctx.workspace_root).as_posix(),
        evidence_path.relative_to(ctx.workspace_root).as_posix(),
    )


__all__ = ["persist_skill_run"]
