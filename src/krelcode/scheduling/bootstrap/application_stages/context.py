"""Application build context and shared layered-config composition."""

from __future__ import annotations

from krelcode.core.settings import Settings
import argparse
import copy
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Dict, Optional, cast

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.config import load_config_layers, load_managed_config
from krelcode.contracts.service_ports import PrincipalPort
from krelcode.contracts.tool import RunMode
from krelcode.core.errors import ConfigError
from krelcode.decision.enterprise.auth import AuthError, OIDCClient, load_sso_config
from krelcode.decision.enterprise.policy import EnterprisePolicy, EnterprisePolicyError, PolicyViolation, load_enterprise_policy
from krelcode.hooks import HookSpec
from krelcode.observability.experiments import AppliedExperiment, ExperimentError, load_and_apply_profile
from krelcode.execution.plugins import PluginManager
from ..composition import (
    compose_hook_specs,
    compose_mcp_config,
    resolve_run_mode,
)


class BuildStageError(RuntimeError):
    """A user-facing bootstrap failure that should terminate with status 2."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class ApplicationBuildContext:
    """Immutable process inputs; hot-reloaded config lives in the composer."""

    args: argparse.Namespace
    note: Callable[[str], None]
    config_path: Optional[Path]
    config: Dict[str, Any]
    enterprise_policy: EnterprisePolicy
    principal: Optional[PrincipalPort]
    sso_client: Optional[OIDCClient]
    run_mode: RunMode
    settings: Settings
    experiment: Optional[AppliedExperiment] = None

    @property
    def input_format(self) -> str:
        return str(getattr(self.args, "input_format", "text"))


@dataclass
class RuntimeConfigComposer:
    """Compose plugin and layered config without owning either source."""

    loop: AgentLoop
    current_config: Dict[str, Any]

    def update(self, config: Dict[str, Any]) -> None:
        self.current_config = config

    def merged_mcp_config(
        self,
        source: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        active = self.current_config if source is None else source
        plugins = cast(PluginManager, self.loop.plugin_manager)
        return compose_mcp_config(active, dict(plugins.mcp_servers))

    def merged_hook_specs(
        self,
        source: Optional[Dict[str, Any]] = None,
    ) -> list[HookSpec]:
        active = self.current_config if source is None else source
        plugins = cast(PluginManager, self.loop.plugin_manager)
        return compose_hook_specs(active, plugins.hook_definitions)


def _validate_stream_json_args(args: argparse.Namespace) -> None:
    input_format = getattr(args, "input_format", "text")
    if input_format == "stream-json":
        if args.message is not None:
            raise BuildStageError(
                "--input-format stream-json 不能与 -m/--message 同时使用")
        if args.output_format != "stream-json":
            raise BuildStageError(
                "--input-format stream-json 需要 --output-format stream-json")
    if (
        args.output_format == "stream-json"
        and args.message is None
        and input_format != "stream-json"
    ):
        raise BuildStageError(
            "--output-format stream-json 需要 -m 或 --input-format stream-json")


def _build_note(args: argparse.Namespace) -> Callable[[str], None]:
    quiet = (
        args.message is not None
        and args.output_format in {"json", "stream-json"}
    ) or getattr(args, "input_format", "text") == "stream-json"
    return lambda msg: print(msg, file=sys.stderr) if quiet else print(msg)


async def build_application_context(
    args: argparse.Namespace,
) -> ApplicationBuildContext:
    """Validate CLI input, load layered policy, and resolve SSO identity."""
    _validate_stream_json_args(args)
    # Experiment overlays are build-local: a Web UI edit affects the next
    # process, never a running turn, and managed security policy is loaded
    # from the unmodified layered configuration below.
    args = argparse.Namespace(**vars(args))
    note = _build_note(args)
    config_path = Path(args.config).expanduser() if args.config else None
    try:
        config_bundle = load_config_layers(
            workspace=Path(args.workspace),
            explicit_path=config_path,
        )
    except ConfigError as exc:
        raise BuildStageError(f"配置错误: {exc}") from exc
    if config_path is not None and not config_bundle.sources:
        raise BuildStageError(f"配置错误: 指定的配置文件不存在: {config_path}")

    config = copy.deepcopy(config_bundle.data)
    try:
        # ``--config`` is an exclusive user configuration, never an
        # enterprise-policy bypass. Managed policy is therefore loaded
        # independently in that case.
        if config_path is not None:
            managed_config = load_managed_config(
                workspace=Path(args.workspace))
            enterprise_policy = load_enterprise_policy(managed_config)
        else:
            enterprise_policy = load_enterprise_policy(
                config, config_bundle=config_bundle)
        enterprise_policy.validate_cli(args)
        sso_client: Optional[OIDCClient] = None
        principal: Optional[PrincipalPort] = None
        sso_config = load_sso_config(enterprise_policy)
        if sso_config.enabled:
            sso_client = OIDCClient(sso_config)
            status = sso_client.status()
            if enterprise_policy.require_sso:
                principal = await sso_client.require_authenticated()
            elif status.authenticated:
                principal = status.principal
    except (ConfigError, EnterprisePolicyError, PolicyViolation, AuthError) as exc:
        raise BuildStageError(f"企业策略/SSO 错误: {exc}") from exc

    try:
        experiment = load_and_apply_profile(
            args, config, workspace=Path(args.workspace))
    except ExperimentError as exc:
        raise BuildStageError(f"实验 profile 错误: {exc}") from exc

    settings = Settings.from_config(config)
    run_mode = resolve_run_mode(args)
    settings = _apply_runtime_durability(args, config, settings, run_mode)
    for issue in settings.issue_texts():
        note(f"[config] {issue}")
    if getattr(args, "tui_mouse", None) is None:
        args.tui_mouse = settings.ui.mouse
    if getattr(args, "ui_mode", None) is None:
        # 默认全屏：输入框固定在底部、可差量重绘、可拖选复制（pi 的默认）
        args.ui_mode = settings.ui.mode or "fullscreen"
    if args.ui_mode not in {"native", "fullscreen"}:
        raise BuildStageError(
            f"未知 [ui].mode: {args.ui_mode!r}；可用: native, fullscreen")
    if getattr(args, "ui_scrollbar", None) is None:
        args.ui_scrollbar = settings.ui.fullscreen_scrollbar or "auto"
    if args.ui_scrollbar not in {"auto", "always", "hidden"}:
        raise BuildStageError(
            f"未知 [ui].fullscreen_scrollbar: {args.ui_scrollbar!r}；"
            "可用: auto, always, hidden")
    if getattr(args, "show_thinking", None) is None:
        args.show_thinking = settings.ui.show_thinking
    if getattr(args, "ui_exit_output", None) is None:
        args.ui_exit_output = settings.ui.fullscreen_exit_output or "transcript"
    if args.ui_exit_output not in {"transcript", "resume-hint"}:
        raise BuildStageError(
            f"未知 [ui].fullscreen_exit_output: {args.ui_exit_output!r}；"
            "可用: transcript, resume-hint")

    return ApplicationBuildContext(
        args=args,
        note=note,
        config_path=config_path,
        config=config,
        enterprise_policy=enterprise_policy,
        principal=principal,
        sso_client=sso_client,
        run_mode=run_mode,
        settings=settings,
        experiment=experiment,
    )


def _apply_runtime_durability(
    args: argparse.Namespace,
    config: Dict[str, Any],
    settings: Settings,
    run_mode: RunMode,
) -> Settings:
    """一次性运行默认不落盘任务状态（ephemeral）；显式配置/CLI 优先。

    交互式 REPL 保留 balanced；配置里显式写 `[runtime].durability_profile`
    或 CLI `--runtime-durability` 时以显式值为准。
    """
    runtime_section = config.get("runtime")
    explicit_config = (
        isinstance(runtime_section, dict)
        and "durability_profile" in runtime_section
    )
    cli_value = getattr(args, "runtime_durability", None)
    if cli_value:
        profile = str(cli_value)
    elif explicit_config:
        profile = settings.runtime.durability_profile
    elif run_mode is RunMode.REPL:
        profile = "balanced"
    else:
        profile = "ephemeral"
    if profile == settings.runtime.durability_profile:
        return settings
    return replace(
        settings,
        runtime=replace(
            settings.runtime, durability_profile=profile),
    )


__all__ = [
    "ApplicationBuildContext",
    "BuildStageError",
    "RuntimeConfigComposer",
    "build_application_context",
]
