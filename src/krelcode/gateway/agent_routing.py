"""Deterministic agent route qualification and candidate ordering."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Callable, Mapping, Optional, Sequence

from krelcode.contracts.gateway_request import AgentGatewayRequest
from krelcode.contracts.identity import HarnessReleaseIdentity
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort


class AgentRouteHealth(str, Enum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class AgentRoute:
    name: str
    executor: RuntimeTaskExecutorPort
    agent_definition: str = ""
    capability_tags: tuple[str, ...] = ()
    version: str = "1"
    environment_requirements: tuple[str, ...] = ()
    workspace_ids: tuple[str, ...] = ()
    health: AgentRouteHealth | str = AgentRouteHealth.HEALTHY
    fallback_routes: tuple[str, ...] = ()
    priority: int = 0
    release_batch_id: str = ""
    runtime_release_id: str = ""
    runtime_release_hash: str = ""
    release_stage: str = ""
    harness_release: Optional[HarnessReleaseIdentity] = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "name", str(self.name or "").strip())
        if not self.name:
            raise ValueError("AgentRoute.name 不能为空")
        object.__setattr__(
            self,
            "agent_definition",
            str(self.agent_definition or self.name).strip(),
        )
        for name in (
            "capability_tags",
            "environment_requirements",
        ):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item).strip().casefold()
                    for item in getattr(self, name)
                    if str(item).strip()
                )),
            )
        object.__setattr__(
            self, "version", str(self.version or "1").strip())
        object.__setattr__(
            self,
            "workspace_ids",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.workspace_ids
                if str(item).strip()
            )),
        )
        object.__setattr__(self, "health", AgentRouteHealth(self.health))
        object.__setattr__(
            self,
            "fallback_routes",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.fallback_routes
                if str(item).strip()
            )),
        )
        object.__setattr__(self, "priority", int(self.priority))
        for name in (
            "release_batch_id", "runtime_release_id",
            "runtime_release_hash", "release_stage",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if self.release_batch_id and (
            not self.runtime_release_id or not self.runtime_release_hash
        ):
            raise ValueError(
                "带 Release batch 的 AgentRoute 必须提供完整 "
                "runtime_release_id/hash")
        if self.release_batch_id and self.harness_release is None:
            raise ValueError(
                "带 Release batch 的 AgentRoute 必须提供完整 "
                "HarnessReleaseIdentity")
        if self.harness_release is not None:
            if (
                self.harness_release.release_id != self.runtime_release_id
                or self.harness_release.release_hash
                != self.runtime_release_hash
                or self.harness_release.release_batch_id
                != self.release_batch_id
                or self.harness_release.release_stage != self.release_stage
            ):
                raise ValueError(
                    "AgentRoute Release 字段与 HarnessReleaseIdentity 不一致")
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


def select_agent_route(
    routes: Mapping[str, AgentRoute],
    default_executor: Optional[RuntimeTaskExecutorPort],
    request: AgentGatewayRequest,
    *,
    policy_reason: Callable[[AgentRoute], str],
    affinity_store: object = None,
) -> tuple[Optional[AgentRoute], dict[str, object]]:
    candidates, candidate_reason = _initial_candidates(
        routes, default_executor, request)
    rejected: dict[str, list[str]] = {
        name: [candidate_reason] if candidate_reason else []
        for name in candidates
    }
    workspace_id, affinity_reason = _workspace_affinity(
        request, affinity_store)
    if affinity_reason:
        for reasons in rejected.values():
            reasons.append(affinity_reason)
        return None, {
            "selected": "",
            "reason": affinity_reason,
            "workspace_id": workspace_id,
            "candidates": _candidate_rows(candidates, rejected),
            "fallback_used": False,
        }
    eligible: list[AgentRoute] = []
    required_release_batch_id = str(
        request.context.metadata.get("required_release_batch_id") or "")
    required_runtime_release_id = str(
        request.context.metadata.get("required_runtime_release_id") or "")
    required_runtime_release_hash = str(
        request.context.metadata.get(
            "required_runtime_release_hash") or "")
    for route in candidates.values():
        reasons = rejected[route.name]
        health = AgentRouteHealth(route.health)
        if health not in {
            AgentRouteHealth.HEALTHY,
            AgentRouteHealth.DEGRADED,
        }:
            reasons.append(f"健康状态不可路由: {health.value}")
        missing_capabilities = (
            set(request.required_capabilities)
            - set(route.capability_tags)
        )
        if missing_capabilities:
            reasons.append(
                "缺少能力标签: "
                + ", ".join(sorted(missing_capabilities)))
        missing_environment = (
            set(request.environment_requirements)
            - set(route.environment_requirements)
        )
        if missing_environment:
            reasons.append(
                "缺少环境要求: "
                + ", ".join(sorted(missing_environment)))
        denied = policy_reason(route)
        if denied:
            reasons.append(denied)
        if route.workspace_ids:
            if not workspace_id:
                reasons.append(
                    "目标要求 Workspace affinity，但请求未解析到 Workspace")
            elif workspace_id not in route.workspace_ids:
                reasons.append(
                    f"Workspace affinity 不匹配: {workspace_id}")
        if not _version_matches(
            route.version, request.required_version_range):
            reasons.append(
                f"版本不兼容: route={route.version}, "
                f"required={request.required_version_range}")
        if (
            required_release_batch_id
            and route.release_batch_id != required_release_batch_id
        ):
            reasons.append(
                "Release batch 不匹配: "
                f"route={route.release_batch_id or '(none)'}, "
                f"required={required_release_batch_id}")
        if (
            required_runtime_release_id
            and route.runtime_release_id != required_runtime_release_id
        ):
            reasons.append(
                "Runtime release 不匹配: "
                f"route={route.runtime_release_id or '(none)'}, "
                f"required={required_runtime_release_id}")
        if (
            required_runtime_release_hash
            and route.runtime_release_hash != required_runtime_release_hash
        ):
            reasons.append(
                "Runtime release hash 不匹配: "
                f"route={route.runtime_release_hash or '(none)'}, "
                f"required={required_runtime_release_hash}")
        if not reasons:
            eligible.append(route)
    if not eligible:
        requested = request.route_key or request.agent_definition or "*"
        details = "; ".join(
            f"{name}: {', '.join(items)}"
            for name, items in sorted(rejected.items())
            if items
        )
        reason = (
            candidate_reason
            if candidate_reason else
            f"没有兼容的 agent route（requested={requested}）"
            + (f": {details}" if details else "")
        )
        return None, {
            "selected": "",
            "reason": reason,
            "workspace_id": workspace_id,
            "candidates": _candidate_rows(candidates, rejected),
            "fallback_used": False,
        }
    eligible.sort(key=lambda item: (
        0 if request.route_key and item.name == request.route_key else 1,
        0 if (
            request.agent_definition
            and request.agent_definition in {
                item.name, item.agent_definition,
            }
        ) else 1,
        0 if AgentRouteHealth(item.health) is AgentRouteHealth.HEALTHY else 1,
        -item.priority,
        _descending_version_key(item.version),
        item.name,
    ))
    selected = eligible[0]
    primary = request.route_key or request.agent_definition
    return selected, {
        "selected": selected.name,
        "reason": "compatible route selected",
        "workspace_id": workspace_id,
        "candidates": _candidate_rows(candidates, rejected),
        "fallback_used": bool(primary and selected.name != primary),
        "selected_version": selected.version,
        "selected_health": AgentRouteHealth(selected.health).value,
    }


def _initial_candidates(
    routes: Mapping[str, AgentRoute],
    default_executor: Optional[RuntimeTaskExecutorPort],
    request: AgentGatewayRequest,
) -> tuple[dict[str, AgentRoute], str]:
    candidates: dict[str, AgentRoute] = {}
    if request.route_key:
        primary = routes.get(request.route_key)
        if primary is None:
            return {}, f"指定的 route 不存在: {request.route_key}"
        _add_candidates(primary, routes, candidates)
    elif request.agent_definition:
        matches = [
            route for route in routes.values()
            if request.agent_definition in {
                route.name, route.agent_definition,
            }
        ]
        wildcard = routes.get("*")
        if wildcard is not None:
            matches.append(wildcard)
        for route in matches:
            _add_candidates(route, routes, candidates)
    else:
        for route in routes.values():
            _add_candidates(route, routes, candidates)
    if not candidates and default_executor is not None:
        name = request.route_key or request.agent_definition or "default"
        candidates[name] = AgentRoute(
            name=name,
            executor=default_executor,
            agent_definition=(
                request.agent_definition
                or request.route_key
                or "default"
            ),
        )
    return candidates, ""


def _add_candidates(
    route: AgentRoute,
    routes: Mapping[str, AgentRoute],
    candidates: dict[str, AgentRoute],
    seen: Optional[set[str]] = None,
) -> None:
    visited = set() if seen is None else seen
    if route.name in visited:
        return
    visited.add(route.name)
    candidates.setdefault(route.name, route)
    for fallback_name in route.fallback_routes:
        fallback = routes.get(fallback_name)
        if fallback is not None:
            _add_candidates(fallback, routes, candidates, visited)


def _workspace_affinity(
    request: AgentGatewayRequest,
    affinity_store: object,
) -> tuple[str, str]:
    explicit_workspace = (
        request.workspace_id
        or request.context.workspace_id
    )
    getter = getattr(affinity_store, "get", None)
    affinity_workspace = ""
    if callable(getter) and request.session_id:
        affinity = getter(request.session_id)
        affinity_workspace = str(
            getattr(affinity, "workspace_id", "") or "")
    if (
        explicit_workspace
        and affinity_workspace
        and explicit_workspace != affinity_workspace
    ):
        return explicit_workspace, (
            "Workspace affinity 冲突: "
            f"request={explicit_workspace}, "
            f"session={affinity_workspace}")
    return explicit_workspace or affinity_workspace, ""


def _candidate_rows(
    candidates: Mapping[str, AgentRoute],
    rejected: Mapping[str, Sequence[str]],
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for name, route in sorted(candidates.items()):
        reasons = list(rejected.get(name, ()))
        rows.append({
            "name": name,
            "agent_definition": route.agent_definition,
            "version": route.version,
            "health": AgentRouteHealth(route.health).value,
            "release_batch_id": route.release_batch_id,
            "runtime_release_id": route.runtime_release_id,
            "eligible": not reasons,
            "reasons": reasons,
        })
    return rows


_VERSION_NUMBER = re.compile(r"\d+")


def _version_parts(value: str) -> tuple[int, int, int, int]:
    numbers = [
        int(item) for item in _VERSION_NUMBER.findall(str(value or ""))
    ][:4]
    numbers.extend([0] * (4 - len(numbers)))
    return numbers[0], numbers[1], numbers[2], numbers[3]


def _descending_version_key(value: str) -> tuple[int, int, int, int]:
    parts = _version_parts(value)
    return -parts[0], -parts[1], -parts[2], -parts[3]


def _version_matches(version: str, requirement: str) -> bool:
    spec = str(requirement or "").strip()
    if not spec or spec == "*":
        return True
    actual = _version_parts(version)
    for raw_clause in spec.split(","):
        clause = raw_clause.strip()
        if not clause:
            continue
        match = re.fullmatch(
            r"(>=|<=|==|!=|>|<)?\s*([0-9][0-9A-Za-z._+-]*)",
            clause,
        )
        if match is None:
            return False
        operator = match.group(1) or "=="
        expected = _version_parts(match.group(2))
        if operator == ">=" and not actual >= expected:
            return False
        if operator == "<=" and not actual <= expected:
            return False
        if operator == ">" and not actual > expected:
            return False
        if operator == "<" and not actual < expected:
            return False
        if operator == "==" and actual != expected:
            return False
        if operator == "!=" and actual == expected:
            return False
    return True


__all__ = [
    "AgentRoute",
    "AgentRouteHealth",
    "select_agent_route",
]
