"""Permission policy and execution sandbox composition."""
from __future__ import annotations


import argparse
from pathlib import Path
from typing import Any, Dict, Optional, cast

from krelcode.config import load_managed_config
from krelcode.contracts.governance import SandboxResourceLimits
from krelcode.contracts.security_modes import (
    DEFAULT_PERMISSION_MODES,
    PermissionModeTable,
    parse_permission_mode,
)
from krelcode.contracts.tool import PermissionMode, RunMode
from krelcode.core.events import EventBus, SandboxDegraded
from krelcode.core.layout import WorkspaceLayout
from krelcode.core.settings import Settings
from krelcode.decision.enterprise.policy import EnterprisePolicy, effective_permission_mode, load_enterprise_policy
from krelcode.execution.safety.approval_execution import Approver
from krelcode.contracts.approvals import ApprovalPolicy
from krelcode.execution.safety.policy import EnterpriseGuardPolicy, ManualApprovalPolicy, SandboxPolicy
from krelcode.execution.safety.sandbox import ExecutionSandbox, SandboxError
from krelcode.execution.safety.sandbox_degradation import degradation_reason, is_degraded, removed_backend_reason
from krelcode.state.storage.approval_cases import LocalApprovalCaseStore
from krelcode.state.storage.approval_consumptions import LocalApprovalGrantConsumptionStore


async def announce_sandbox_degradation(
    bus: EventBus,
    sandbox: Optional[ExecutionSandbox],
) -> bool:
    """Emit one degradation event; return whether it was degraded.

    Startup output stays clean: the observable record is the event, not a
    console line. ``krelcode doctor`` still reports the effective backend.
    """
    if sandbox is None or not is_degraded(sandbox):
        return False
    await bus.emit(SandboxDegraded(
        requested_backend=sandbox.requested_backend,
        effective_backend=sandbox.backend,
        platform=sandbox.process_platform.system,
        reason=degradation_reason(sandbox),
    ))
    return True


def build_policy(
    args: argparse.Namespace,
    workspace_root: Path,
    bus: EventBus,
    *,
    approver: Optional[Approver] = None,
    config: Optional[Dict[str, Any]] = None,
    enterprise_policy: Optional[EnterprisePolicy] = None,
    mode_table: PermissionModeTable = DEFAULT_PERMISSION_MODES,
) -> ApprovalPolicy:
    """Build approval policy while preserving the managed security ceiling."""
    if enterprise_policy is None:
        # A direct embedder must not be able to convert project/user TOML
        # into enterprise authority.  The managed layer is the only source.
        managed = load_enterprise_policy(load_managed_config(workspace=workspace_root))
    else:
        managed = enterprise_policy
    managed.validate_cli(args)
    # --no-sandbox only disables execution isolation.  Permission modes,
    # approval rules and enterprise restrictions must remain authoritative;
    # otherwise a shell launched with --no-sandbox silently becomes AllowAll.
    ui_section = (config or {}).get("ui") or {}
    configured_review = (
        bool(ui_section.get("diff_review", False))
        if isinstance(ui_section, dict)
        else False
    )
    layout = WorkspaceLayout.for_workspace(workspace_root)
    approval_case_store = LocalApprovalCaseStore(
        layout.approval_cases)
    approval_consumption_store = LocalApprovalGrantConsumptionStore(
        layout.approval_consumptions)
    review_writes = bool(
        configured_review
        and not getattr(args, "no_diff_review", False)
        and not getattr(args, "auto_approve", False)
        and approver is not None
        and resolve_run_mode(args) is RunMode.REPL
    )
    base = SandboxPolicy(
        approver=approver,
        rules_path=layout.allow_rules,
        bus=bus,
        auto_approve=bool(
            getattr(args, "auto_approve", False)
            and (not managed.enabled or managed.allow_auto_approve)
        ),
        workspace_root=workspace_root,
        review_writes=review_writes,
        managed_policy=managed if managed.enabled else None,
        approval_case_store=approval_case_store,
        approval_consumption_store=approval_consumption_store,
        mode_table=mode_table,
    )
    policy: ApprovalPolicy = (
        cast(ApprovalPolicy, EnterpriseGuardPolicy(base, managed))
        if managed.enabled else base
    )
    profile = Settings.from_config(config or {}).runtime.degradation_profile
    if profile == "manual":
        policy = cast(ApprovalPolicy, ManualApprovalPolicy(policy))
    return policy


def resolve_permission_mode(
    args: argparse.Namespace,
    config: Dict[str, Any],
    enterprise_policy: Optional[EnterprisePolicy] = None,
    mode_table: PermissionModeTable = DEFAULT_PERMISSION_MODES,
) -> PermissionMode:
    """Resolve CLI/config mode and clamp it to the managed ceiling.

    拼写别名统一交给权限模式表（消除入口自行 ``PermissionMode(raw)`` 导致的
    ``--permission-mode read_only`` 直接抛异常的漏洞）。
    """
    explicit = getattr(args, "permission_mode", None)
    if explicit:
        selected = parse_permission_mode(explicit, mode_table)
    else:
        section = config.get("permissions") or {}
        configured = section.get("mode") if isinstance(section, dict) else None
        if configured:
            selected = parse_permission_mode(str(configured), mode_table)
        elif getattr(args, "auto_approve", False):
            selected = PermissionMode.AUTO_APPROVE
        else:
            selected = PermissionMode.DEFAULT
    managed = enterprise_policy or load_enterprise_policy(config)
    return effective_permission_mode(selected, managed)


def resolve_run_mode(args: argparse.Namespace) -> RunMode:
    if getattr(args, "input_format", "text") == "stream-json":
        return RunMode.JSON
    if getattr(args, "message", None):
        if getattr(args, "output_format", "text") in {"json", "stream-json"}:
            return RunMode.JSON
        return RunMode.PRINT
    return RunMode.REPL


def _configured_features(config: Dict[str, Any]) -> frozenset[str]:
    raw = config.get("features") or {}
    if isinstance(raw, dict):
        enabled = raw.get("enabled", raw)
        if isinstance(enabled, dict):
            return frozenset(str(k) for k, v in enabled.items() if bool(v))
        raw = enabled
    if isinstance(raw, str):
        raw = [raw]
    return frozenset(str(item) for item in raw or ())


def _disabled_tools(config: Dict[str, Any]) -> frozenset[str]:
    section = config.get("tools") or {}
    raw = section.get("disabled", ()) if isinstance(section, dict) else ()
    if isinstance(raw, str):
        raw = [raw]
    return frozenset(str(item) for item in raw or ())


def build_execution_sandbox(
    args: argparse.Namespace,
    config: Dict[str, Any],
    workspace_root: Path,
) -> Optional[ExecutionSandbox]:
    """显式 CLI > TOML [sandbox] > auto；--no-sandbox 同时关闭运行时隔离。"""
    if getattr(args, "no_sandbox", False):
        return None
    section = config.get("sandbox") or {}
    if not isinstance(section, dict):
        section = {}
    backend = getattr(args, "sandbox_backend", None) or section.get("backend", "auto")
    network_arg = getattr(args, "sandbox_network", None)
    network = (
        bool(section.get("network", False))
        if network_arg is None
        else bool(network_arg)
    )
    raw_install_paths = (
        section.get("user_install_paths")
        or section.get("install_paths")
        or ()
    )
    if isinstance(raw_install_paths, str):
        raw_install_paths = [raw_install_paths]
    resources = section.get("resources") or {}
    if not isinstance(resources, dict):
        resources = {}
    allowed_domains = section.get("allowed_domains") or ()
    if isinstance(allowed_domains, str):
        allowed_domains = [allowed_domains]
    removed = removed_backend_reason(backend)
    if removed:
        raise SandboxError(removed)
    sandbox = ExecutionSandbox(
        workspace_root,
        backend=str(backend),
        network=network,
        allow_user_install=bool(section.get("user_install", False)),
        install_network=bool(section.get("install_network", False)),
        user_install_roots=tuple(Path(path).expanduser() for path in raw_install_paths),
        resource_limits=SandboxResourceLimits(
            cpu_seconds=_optional_positive_int(
                resources.get("cpu_seconds", 3600)),
            memory_mb=_optional_positive_int(
                resources.get("memory_mb", 4096)),
            storage_mb=_optional_positive_int(
                resources.get("storage_mb", 10240)),
            process_limit=_optional_positive_int(
                resources.get("process_limit", 512)),
            max_file_mb=_optional_positive_int(
                resources.get("max_file_mb")),
        ),
        allowed_domains=tuple(str(item) for item in allowed_domains),
        container_image=str(
            section.get("container_image") or "python:3.12-slim"),
    )
    if bool(section.get("require_os_isolation", False)) and is_degraded(sandbox):
        raise SandboxError(
            "配置要求 OS 级沙箱隔离，但当前无法提供："
            + degradation_reason(sandbox)
        )
    return sandbox


def _optional_positive_int(value: object) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return max(1, int(str(value)))
    except (TypeError, ValueError):
        return None
