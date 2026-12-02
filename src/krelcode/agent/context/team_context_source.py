"""Render the selected TeamContextView as bounded coordination context."""

from __future__ import annotations

import html
from typing import Optional, Protocol, Sequence, cast

from ...contracts.team import TeamContextView
from ...contracts.team import TeamWorkItemStatus, WorkItemBlockerKind
from ...core.tokens import estimate_text_tokens
from .context_contracts import (
    CATEGORY_RUNTIME,
    TRUST_CONTEXTUAL,
    ContextLayer,
    ContextTokenContribution,
)


class _TeamContextRequestPort(Protocol):
    team_context: Optional[TeamContextView]


class TeamContextSource:
    """Expose one member/work-item projection, never full team history."""

    name = "team_context"

    def collect(self, request: object) -> Sequence[ContextLayer]:
        request = cast(_TeamContextRequestPort, request)
        view = request.team_context
        if view is None:
            return ()
        content = render_team_context(view)
        if not content:
            return ()
        return (ContextLayer(
            id=f"team-context:{view.work_item_id}:{view.run_id or 'none'}",
            source=self.name,
            category=CATEGORY_RUNTIME,
            content=content,
            trust=TRUST_CONTEXTUAL,
            origin="team_state_projection",
            source_type="team_context_view",
            source_id=f"team:{view.team_id}:work-item:{view.work_item_id}",
            scope=f"team:{view.team_id}",
            version=view.digest,
            permission_basis=(
                "team-membership,work-item-assignment,current-artifact-binding"),
            selected_reason=(
                "minimal-sufficient-view-for-current-member-and-work-item"),
            transform="bounded-team-state-projection",
            priority=15,
            cacheable=False,
            compactable=False,
            metadata={
                "team_id": view.team_id,
                "member_id": view.member_id,
                "work_item_id": view.work_item_id,
                "run_id": view.run_id,
                "manifest_version": view.team_manifest_version,
                "membership_revision_id": view.membership_revision_id,
                "input_artifact_ids": [
                    item.artifact_id for item in view.input_bindings],
                "output_artifact_ids": [
                    item.artifact_id for item in view.output_bindings],
                "dependency_ids": [
                    item.work_item_id for item in view.dependencies],
                "blocker_ids": [
                    item.blocker_id for item in view.blockers],
                "omitted_sources": [
                    item.to_dict() for item in view.omitted_sources],
            },
            token_contributions=(ContextTokenContribution(
                "team-context",
                CATEGORY_RUNTIME,
                estimate_text_tokens(content),
            ),),
        ),)


def render_team_context(view: TeamContextView) -> str:
    lines = [
        '<team_context role="coordination-state" '
        'trust="contextual" data-not-instructions="true"',
        f'  team_id="{_esc(view.team_id)}"',
        f'  member_id="{_esc(view.member_id)}"',
        f'  work_item_id="{_esc(view.work_item_id)}"',
        f'  run_id="{_esc(view.run_id)}"',
        f'  manifest_version="{view.team_manifest_version}"',
        f'  membership_revision_id="{_esc(view.membership_revision_id)}">',
        f"  <team-objective>{_esc(view.team_objective)}</team-objective>",
        f"  <work-objective>{_esc(view.work_objective)}</work-objective>",
        f"  <role>{_esc(view.role)}</role>",
    ]
    _append_values(lines, "constraint", view.constraints)
    _append_values(lines, "acceptance", view.acceptance_criteria)
    _append_values(lines, "required-evidence", view.required_evidence)
    _append_values(lines, "allowed-tool", view.allowed_tools)
    if (
        view.plan_revision_id
        or view.requirement_revision_id
        or view.requirement_digest
    ):
        lines.append(
            "  <revisions"
            f' plan="{_esc(view.plan_revision_id)}"'
            f' requirement="{_esc(view.requirement_revision_id)}"'
            f' requirement_digest="{_esc(view.requirement_digest)}"/>'
        )
    if view.input_bindings:
        lines.append("  <input-artifacts>")
        for input_binding in view.input_bindings:
            lines.append(
                f'    <artifact name="{_esc(input_binding.name)}"'
                f' artifact_id="{_esc(input_binding.artifact_id)}"'
                f' digest="{_esc(input_binding.digest)}"'
                f' version_group="{_esc(input_binding.version_group_id)}"'
                f' required="{str(input_binding.required).lower()}"/>'
            )
        lines.append("  </input-artifacts>")
    if view.output_bindings:
        lines.append("  <current-output-artifacts>")
        for output_binding in view.output_bindings:
            lines.append(
                f'    <artifact role="{_esc(output_binding.role)}"'
                f' artifact_id="{_esc(output_binding.artifact_id)}"'
                f' digest="{_esc(output_binding.digest)}"'
                f' version_group="{_esc(output_binding.version_group_id)}"'
                f' run_id="{_esc(output_binding.run_id)}"/>'
            )
        lines.append("  </current-output-artifacts>")
    if view.dependencies:
        lines.append("  <dependency-results>")
        for dependency in view.dependencies:
            lines.append(
                f'    <dependency work_item_id="'
                f'{_esc(dependency.work_item_id)}"'
                f' status="{_esc(TeamWorkItemStatus(dependency.status).value)}"'
                f' result_ref="{_esc(dependency.result_ref)}">'
            )
            for binding in dependency.output_bindings:
                lines.append(
                    f'      <artifact role="{_esc(binding.role)}"'
                    f' artifact_id="{_esc(binding.artifact_id)}"'
                    f' digest="{_esc(binding.digest)}"/>'
                )
            lines.append("    </dependency>")
        lines.append("  </dependency-results>")
    if view.blockers:
        lines.append("  <open-blockers>")
        for blocker in view.blockers:
            lines.append(
                f'    <blocker blocker_id="{_esc(blocker.blocker_id)}"'
                f' kind="{_esc(WorkItemBlockerKind(blocker.kind).value)}"'
                f' condition="{_esc(blocker.required_condition)}"'
                f' wait_kind="{_esc(blocker.wait_kind)}"'
                f' resume_token="{_esc(blocker.resume_token)}">'
                f"{_esc(blocker.reason)}</blocker>"
            )
        lines.append("  </open-blockers>")
    if view.handoff is not None:
        handoff = view.handoff
        lines.append(
            f'  <handoff handoff_id="{_esc(handoff.handoff_id)}"'
            f' from="{_esc(handoff.from_member_id)}"'
            f' to="{_esc(handoff.to_member_id)}"'
            f' source_run_id="{_esc(handoff.source_run_id)}"'
            f' checkpoint_id="{_esc(handoff.recovery_checkpoint_id)}">'
        )
        _append_values(
            lines, "known-fact", handoff.known_context.facts, indent=4)
        _append_values(
            lines, "assumption", handoff.known_context.assumptions, indent=4)
        _append_values(
            lines, "decision", handoff.known_context.decisions, indent=4)
        _append_values(
            lines, "completed-work",
            handoff.known_context.completed_work, indent=4)
        _append_values(
            lines, "handoff-blocker",
            handoff.known_context.blockers, indent=4)
        _append_values(
            lines, "attempted", handoff.known_context.attempted, indent=4)
        for handoff_binding in handoff.output_bindings:
            lines.append(
                f'    <artifact role="{_esc(handoff_binding.role)}"'
                f' artifact_id="{_esc(handoff_binding.artifact_id)}"'
                f' digest="{_esc(handoff_binding.digest)}"/>'
            )
        for artifact_id in handoff.artifact_refs:
            lines.append(
                f'    <artifact-ref artifact_id="{_esc(artifact_id)}"/>')
        lines.append("  </handoff>")
    if view.omitted_sources:
        lines.append("  <omitted-sources>")
        for omission in view.omitted_sources:
            lines.append(
                f'    <omitted source="{_esc(omission.source)}"'
                f' reason="{_esc(omission.reason)}"/>'
            )
        lines.append("  </omitted-sources>")
    lines.append("</team_context>")
    return "\n".join(lines)


def _append_values(
    lines: list[str],
    tag: str,
    values: Sequence[str],
    *,
    indent: int = 2,
) -> None:
    prefix = " " * indent
    for value in values:
        lines.append(f"{prefix}<{tag}>{_esc(value)}</{tag}>")


def _esc(value: object) -> str:
    return html.escape(str(value or ""), quote=True)


__all__ = ["TeamContextSource", "render_team_context"]
