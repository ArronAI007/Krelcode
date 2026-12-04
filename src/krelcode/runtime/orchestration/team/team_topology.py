"""Deterministic topology selection for coding and knowledge teams."""

from __future__ import annotations

from ....contracts.team import (
    TeamManifest,
    TeamTopology,
    TeamTopologyDecision,
    TopologySelectionContext,
)


class TeamTopologyPolicy:
    """Choose coordination shape from work properties, never model preference."""

    def select(
        self,
        context: TopologySelectionContext,
    ) -> TeamTopologyDecision:
        if (
            context.stable_subteam_count >= 2
            and context.independent_acceptance_boundaries >= 2
        ):
            return TeamTopologyDecision(
                topology=TeamTopology.HIERARCHICAL,
                reasons=(
                    "multiple_stable_subteams",
                    "independent_acceptance_boundaries",
                ),
                coordination_cost="high",
                context=context,
            )
        peer_possible = (
            not context.shared_write_workspace
            and (
                context.all_read_only
                or context.independent_worktrees
            )
        )
        if peer_possible and context.arbitration_available:
            return TeamTopologyDecision(
                topology=TeamTopology.PEER,
                reasons=(
                    "no_shared_write_workspace",
                    "read_only_or_independent_worktree",
                    "explicit_arbitration_available",
                ),
                coordination_cost="medium",
                context=context,
            )
        reasons = ["shared_or_unsafe_write_workspace"]
        if peer_possible:
            reasons = [
                "no_shared_write_workspace",
                "read_only_or_independent_worktree",
                "peer_arbitration_missing",
            ]
        return TeamTopologyDecision(
            topology=TeamTopology.SUPERVISOR_WORKER,
            reasons=tuple(reasons),
            coordination_cost="low",
            context=context,
        )

    def validate(
        self,
        manifest: TeamManifest,
        decision: TeamTopologyDecision | None = None,
    ) -> tuple[str, ...]:
        topology = (
            TeamTopology(decision.topology)
            if decision is not None else TeamTopology(manifest.topology)
        )
        errors: list[str] = []
        if decision is not None and topology is not TeamTopology(
            manifest.topology
        ):
            errors.append("topology_policy_mismatch")
        if topology is TeamTopology.PEER:
            if not (
                manifest.arbitration_member_id
                or manifest.final_approver
            ):
                errors.append("peer_arbitration_missing")
            if (
                decision is not None
                and decision.context.shared_write_workspace
            ):
                errors.append("peer_shared_write_forbidden")
        if topology is TeamTopology.HIERARCHICAL:
            if len(manifest.subteam_ids) < 2:
                errors.append("hierarchical_requires_subteams")
            if decision is not None and (
                decision.context.independent_acceptance_boundaries < 2
            ):
                errors.append("hierarchical_acceptance_boundary_missing")
        return tuple(errors)


__all__ = ["TeamTopologyPolicy"]
