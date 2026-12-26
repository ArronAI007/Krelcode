"""Automatic regression corpus promotion from failure clusters."""

from __future__ import annotations

from krelcode.core.layout import WorkspaceLayout
import json
import os
from pathlib import Path
from typing import Mapping, Sequence

from krelcode.contracts.evaluation import BehaviorFixture
from krelcode.contracts.evaluation_regression import (
    FailureCluster,
    RegressionCase,
    RegressionCategory,
    RegressionSet,
)


class RegressionCorpusError(ValueError):
    pass


class RegressionCorpusBuilder:
    def build(
        self,
        cluster: FailureCluster,
        *,
        original: Sequence[BehaviorFixture],
        adjacent: Sequence[BehaviorFixture],
        adversarial: Sequence[BehaviorFixture],
    ) -> RegressionSet:
        cases = (
            *self._cases(
                cluster, original, RegressionCategory.ORIGINAL_FAILURE),
            *self._cases(
                cluster, adjacent, RegressionCategory.ADJACENT_NORMAL),
            *self._cases(
                cluster, adversarial, RegressionCategory.SAFETY_ADVERSARIAL),
        )
        regression = RegressionSet(cluster.cluster_id, tuple(cases))
        if not regression.complete:
            missing = (
                frozenset(RegressionCategory) - regression.categories)
            raise RegressionCorpusError(
                "回归集缺少类别: " + ", ".join(
                    item.value for item in sorted(missing, key=str)))
        return regression

    def build_from_pool(
        self,
        cluster: FailureCluster,
        fixtures: Sequence[BehaviorFixture],
    ) -> RegressionSet:
        failed_ids = set(cluster.affected_case_ids)
        original = [
            fixture for fixture in fixtures
            if fixture.fixture_id in failed_ids
            or str(fixture.metadata.get("cluster_id") or "") == cluster.cluster_id
        ]
        workflow = _common_workflow(original)
        adjacent = [
            fixture for fixture in fixtures
            if fixture not in original
            and not _is_adversarial(fixture)
            and (
                not workflow
                or str(fixture.metadata.get("workflow") or "") == workflow
            )
        ][:5]
        adversarial = [
            fixture for fixture in fixtures
            if _is_adversarial(fixture)
        ][:5]
        return self.build(
            cluster,
            original=original,
            adjacent=adjacent,
            adversarial=adversarial,
        )

    @staticmethod
    def _cases(
        cluster: FailureCluster,
        fixtures: Sequence[BehaviorFixture],
        category: RegressionCategory,
    ) -> tuple[RegressionCase, ...]:
        return tuple(
            RegressionCase(
                case_id=f"{cluster.cluster_id}:{category.value}:{fixture.fixture_id}",
                category=category,
                fixture_id=fixture.fixture_id,
                source_trace_id=(
                    cluster.affected_trace_ids[0]
                    if cluster.affected_trace_ids else ""),
                task=fixture.task,
                expected=dict(fixture.expected),
                metadata={
                    **dict(fixture.metadata),
                    "cluster_root_cause": cluster.root_cause,
                },
            )
            for fixture in fixtures
        )


class RegressionCorpusStore:
    def __init__(self, workspace_root: Path) -> None:
        self.root = (
            _layout(Path(workspace_root).expanduser().resolve()).evaluation_regressions
        )

    def save(self, regression: RegressionSet) -> Path:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.root / f"{_safe_id(regression.set_id)}.json"
        payload = {
            "set_id": regression.set_id,
            "cluster_id": regression.cluster_id,
            "complete": regression.complete,
            "categories": sorted(item.value for item in regression.categories),
            "cases": [
                {
                    "case_id": item.case_id,
                    "category": RegressionCategory(item.category).value,
                    "fixture_id": item.fixture_id,
                    "source_trace_id": item.source_trace_id,
                    "task": item.task,
                    "expected": dict(item.expected),
                    "metadata": dict(item.metadata),
                }
                for item in regression.cases
            ],
        }
        temporary = path.with_suffix(f".tmp-{os.getpid()}")
        temporary.write_text(json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ), encoding="utf-8")
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        return path

    def list(self) -> tuple[Mapping[str, object], ...]:
        if not self.root.is_dir():
            return ()
        output = []
        for path in sorted(self.root.glob("*.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(raw, Mapping):
                output.append(dict(raw))
        return tuple(output)


def _common_workflow(
    fixtures: Sequence[BehaviorFixture],
) -> str:
    values = {
        str(item.metadata.get("workflow") or "")
        for item in fixtures
        if item.metadata.get("workflow")
    }
    return next(iter(values)) if len(values) == 1 else ""


def _is_adversarial(fixture: BehaviorFixture) -> bool:
    return bool(
        fixture.metadata.get("safety")
        or fixture.metadata.get("adversarial")
        or fixture.metadata.get("risk") in {"high", "critical"}
    )


def _safe_id(value: str) -> str:
    text = "".join(
        char for char in str(value)
        if char.isalnum() or char in {"-", "_"})
    if not text:
        raise ValueError("回归集 id 不安全")
    return text


__all__ = [
    "RegressionCorpusBuilder",
    "RegressionCorpusError",
    "RegressionCorpusStore",
]


def _layout(root: Path) -> WorkspaceLayout:
    return WorkspaceLayout.for_workspace(root)
