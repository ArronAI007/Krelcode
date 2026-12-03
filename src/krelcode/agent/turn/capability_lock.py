"""Project resolved runtime capabilities into one task-scoped lock."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

from ...contracts.capability_lock import (
    CapabilityLockResource,
    TaskCapabilityLock,
)
from ...contracts.runtime_release import RuntimeReleaseManifest


def build_task_capability_lock(
    *,
    task_id: str,
    turn_id: str,
    session_id: str = "",
    runtime_release: RuntimeReleaseManifest | None = None,
    prompt_resolution: object | None = None,
    provider: str = "",
    model: str = "",
    tools: Sequence[object] = (),
    skills: Sequence[object] = (),
) -> TaskCapabilityLock:
    """Capture exact content and endpoint identities before the first model call."""

    resources: list[CapabilityLockResource] = []
    prompt_release_id = ""
    prompt_release_hash = ""
    policy_version = ""
    runtime_release_id = ""
    runtime_release_hash = ""
    if runtime_release is not None:
        runtime_release_id = runtime_release.release_id
        runtime_release_hash = runtime_release.release_hash
        prompt = runtime_release.prompt_release
        prompt_release_id = str(
            prompt.get("release_id")
            or prompt.get("profile_hash")
            or ""
        )
        prompt_release_hash = str(
            prompt.get("release_hash")
            or prompt.get("profile_hash")
            or ""
        )
        policy_version = str(
            runtime_release.policy_version.get("version")
            or runtime_release.policy_version.get("digest")
            or ""
        )
        resources.extend(_runtime_release_resources(runtime_release))
    if prompt_resolution is not None:
        prompt_release_id = prompt_release_id or str(
            getattr(prompt_resolution, "release_id", "") or "")
        prompt_release_hash = prompt_release_hash or str(
            getattr(prompt_resolution, "release_hash", "") or "")
    if prompt_release_id or prompt_release_hash:
        resources.append(CapabilityLockResource(
            kind="prompt",
            capability_id="prompt-release",
            version=prompt_release_id,
            digest=prompt_release_hash,
            source="prompt-registry",
            metadata={
                "profile": str(
                    getattr(prompt_resolution, "name", "") or ""),
            },
        ))
    for entry in tools:
        descriptor = getattr(entry, "descriptor", None)
        prompt_spec = getattr(entry, "prompt_spec", None)
        name = str(getattr(entry, "name", "") or "")
        if descriptor is None or not name:
            continue
        resources.append(CapabilityLockResource(
            kind="tool",
            capability_id=name,
            version=str(getattr(descriptor, "version", "") or ""),
            digest=_tool_digest(descriptor, prompt_spec),
            source=str(
                getattr(getattr(descriptor, "source", ""), "value", "")
                or getattr(descriptor, "source", "")
                or ""
            ),
            lifecycle="active",
            metadata={
                "read_only": bool(
                    getattr(descriptor, "read_only", False)),
                "mcp_server": str(
                    getattr(descriptor, "mcp_server", "") or ""),
                "tier": str(
                    getattr(getattr(descriptor, "tier", ""), "value", "")
                    or getattr(descriptor, "tier", "")
                    or ""
                ),
            },
        ))
    if runtime_release is None:
        for skill in skills:
            package_digest = _skill_digest(skill)
            resources.append(CapabilityLockResource(
                kind="skill",
                capability_id=str(
                    getattr(skill, "name", "") or ""),
                version=str(getattr(skill, "version", "") or ""),
                digest=package_digest,
                source=str(getattr(skill, "source", "") or ""),
                lifecycle=(
                    "deprecated"
                    if bool(getattr(skill, "deprecated", False))
                    else "active"
                ),
                metadata={
                    "owner": str(getattr(skill, "owner", "") or ""),
                },
            ))
    return TaskCapabilityLock(
        task_id=task_id,
        turn_id=turn_id,
        session_id=session_id,
        runtime_release_id=runtime_release_id,
        runtime_release_hash=runtime_release_hash,
        prompt_release_id=prompt_release_id,
        prompt_release_hash=prompt_release_hash,
        provider=provider,
        model=model,
        policy_version=policy_version,
        resources=tuple(resources),
        metadata={
            "tool_catalog_digest": _digest([
                {
                    "name": item.capability_id,
                    "version": item.version,
                    "digest": item.digest,
                }
                for item in resources if item.kind == "tool"
            ]),
        },
    )


def _runtime_release_resources(
    manifest: RuntimeReleaseManifest,
) -> tuple[CapabilityLockResource, ...]:
    output: list[CapabilityLockResource] = []
    agent = manifest.agent_definition
    if agent:
        output.append(CapabilityLockResource(
            kind="agent",
            capability_id=str(agent.get("name") or "main"),
            version=str(
                agent.get("kind") or agent.get("run_mode") or ""),
            digest=_digest(agent),
            source="runtime-release",
            metadata={"run_mode": agent.get("run_mode", "")},
        ))
    skills = manifest.skills.get("records")
    for item in skills if isinstance(skills, list) else ():
        if not isinstance(item, Mapping):
            continue
        package_files = item.get("package_files")
        package_file_count = (
            len(package_files)
            if isinstance(package_files, list) else 0
        )
        output.append(CapabilityLockResource(
            kind="skill",
            capability_id=str(item.get("name") or ""),
            version=str(item.get("version") or ""),
            digest=str(
                item.get("package_digest")
                or item.get("content_hash")
                or ""
            ),
            source=str(item.get("source") or ""),
            lifecycle=(
                "deprecated"
                if bool(item.get("deprecated", False))
                else "active"
            ),
            metadata={
                "owner": str(item.get("owner") or ""),
                "package_file_count": package_file_count,
            },
        ))
    servers = manifest.mcp_servers.get("servers")
    for item in servers if isinstance(servers, list) else ():
        if not isinstance(item, Mapping):
            continue
        raw_endpoint = str(
            item.get("endpoint")
            or item.get("url")
            or ""
        )
        output.append(CapabilityLockResource(
            kind="mcp_server",
            capability_id=str(item.get("name") or ""),
            version=str(
                item.get("declared_version")
                or item.get("version")
                or ""
            ),
            digest=str(
                item.get("definition_digest")
                or item.get("config_revision")
                or _digest(_definition_record(item))
            ),
            source=str(item.get("source") or "mcp"),
            lifecycle=str(item.get("lifecycle") or "active"),
            endpoint=_safe_endpoint(raw_endpoint),
            metadata={
                "transport": str(item.get("transport") or ""),
                "tools": _int(item.get("tools")),
                "prompts": _int(item.get("prompts")),
                "resources": _int(item.get("resources")),
                "endpoint_digest": (
                    _digest(raw_endpoint) if raw_endpoint else ""),
            },
        ))
    policy = manifest.policy_version
    if policy:
        output.append(CapabilityLockResource(
            kind="policy",
            capability_id=str(
                policy.get("policy_id")
                or policy.get("version")
                or "runtime-policy"
            ),
            version=str(policy.get("version") or ""),
            digest=str(policy.get("digest") or _digest(policy)),
            source="runtime-release",
        ))
    for kind, record in (
        ("gateway_policy", manifest.gateway_policy),
        ("context_policy", manifest.context_engine),
        ("memory_schema", manifest.memory_schema),
    ):
        if not record:
            continue
        output.append(CapabilityLockResource(
            kind=kind,
            capability_id=str(
                record.get("policy_id")
                or record.get("engine")
                or record.get("schema")
                or kind
            ),
            version=str(
                record.get("version")
                or record.get("policy_version")
                or ""
            ),
            digest=str(
                record.get("digest")
                or record.get("policy_hash")
                or _digest(record)
            ),
            source="runtime-release",
        ))
    return tuple(output)


def _tool_digest(descriptor: object, prompt_spec: object | None) -> str:
    return _digest({
        "name": str(getattr(prompt_spec, "name", "") or ""),
        "description": str(
            getattr(prompt_spec, "description", "") or ""),
        "parameters": getattr(prompt_spec, "parameters", {}),
        "version": str(getattr(descriptor, "version", "") or ""),
        "implementation_digest": str(
            getattr(descriptor, "implementation_digest", "") or ""),
        "read_only": bool(getattr(descriptor, "read_only", False)),
        "side_effect": str(
            getattr(getattr(descriptor, "side_effect", None), "kind", "")
            or ""
        ),
        "metadata": getattr(descriptor, "metadata", {}),
    })


def _skill_digest(skill: object) -> str:
    asset = getattr(skill, "asset", None)
    return str(
        getattr(asset, "content_digest", "")
        if asset is not None else ""
    )


def _definition_record(item: Mapping[str, object]) -> dict[str, object]:
    return {
        key: item.get(key)
        for key in (
            "name", "server", "declared_version", "transport", "source",
            "tools", "prompts", "resources", "resource_templates",
        )
    }


def _int(value: object) -> int:
    try:
        return max(0, int(str(value or 0)))
    except (TypeError, ValueError):
        return 0


def _safe_endpoint(value: str) -> str:
    if not value:
        return ""
    parsed = urlsplit(value)
    if not parsed.scheme or not parsed.netloc:
        return ""
    hostname = parsed.hostname or ""
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    try:
        port = f":{parsed.port}" if parsed.port is not None else ""
    except ValueError:
        port = ""
    return urlunsplit((
        parsed.scheme,
        f"{hostname}{port}",
        parsed.path,
        "",
        "",
    ))


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


__all__ = ["build_task_capability_lock"]
