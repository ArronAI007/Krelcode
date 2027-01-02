"""Typed, validated view over the layered TOML configuration.

Configuration used to travel the composition chain as ``Dict[str, Any]``: every
consumer re-read its own section with ``config.get("x") or {}``, re-implemented
defaults and ``isinstance`` fallbacks, and nothing owned the schema. ``CONFIG.md``
documented keys that no type enforced.
This module is the schema owner. It is deliberately *tolerant*: a malformed
value falls back to the documented default and is recorded in
``Settings.issues`` instead of raising, because a bad optional knob must not
make the agent unusable. Values that are structurally required (mapping vs
scalar) are coerced the same way the previous scattered code did.
Layering, precedence, managed policy and raw pass-through stay in
``krelcode.config``; this module only interprets the merged result.
``core`` keeps zero upward dependencies: only stdlib is imported.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence, Tuple

from .confidence import ALLOWED_CONFIDENCE_NODES, DEFAULT_CONFIDENCE_THRESHOLDS, DEFAULT_IRREVERSIBLE_THRESHOLD

__all__ = [
    "CommandsSettings",
    "ConfidenceGateSettings",
    "ContextSettings",
    "EnvironmentSettings",
    "EventDeliverySettings",
    "FeaturesSettings",
    "GatewaySettings",
    "JudgeSettings",
    "KnowledgeSettings",
    "McpEgressSettings",
    "MemorySettings",
    "PermissionsSettings",
    "PluginsSettings",
    "PromptSettings",
    "RuntimeSettings",
    "SandboxSettings",
    "Settings",
    "SettingsIssue",
    "SkillsSettings",
    "TelemetrySettings",
    "ToolingSettings",
    "UiSettings",
    "WorkspaceStorageSettings",
]

# ---------------------------------------------------------------------------
# coercion helpers
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# sections
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ContextModelOverride:
    """Per-model compaction budget; zero means "inherit global"."""

    recent_window_messages: int = 0
    recent_window_tokens: int = 0
    max_tokens: int = 0
@dataclass(frozen=True)
class ContextSettings:
    recent_window_messages: int = 0
    recent_window_tokens: int = 0
    background_compact: bool = True
    background_compact_ratio: float = 0.72
    pressure_trigger_ratio: float = 0.70
    #: 压缩摘要专用模型（空 = 用主模型）。只换 model，provider 沿用主 provider。
    compact_summary_model: str = ""
    model_overrides: Mapping[str, ContextModelOverride] = field(
        default_factory=dict)

    @classmethod
    def from_config(
        cls, data: object, issues: list[SettingsIssue]
    ) -> "ContextSettings":
        r = _Reader("context", data, issues)
        overrides: dict[str, ContextModelOverride] = {}
        raw = data.get("model_overrides") if isinstance(data, Mapping) else None
        if isinstance(raw, Mapping):
            for key, value in raw.items():
                if not isinstance(value, Mapping):
                    continue
                try:
                    overrides[str(key)] = ContextModelOverride(
                        recent_window_messages=max(
                            0, int(value.get("recent_window_messages", 0) or 0)),
                        recent_window_tokens=max(
                            0, int(value.get("recent_window_tokens", 0) or 0)),
                        max_tokens=max(
                            0, int(value.get("max_tokens", 0) or 0)),
                    )
                except (TypeError, ValueError):
                    continue
        return cls(
            recent_window_messages=r.number("recent_window_messages", 0),
            recent_window_tokens=r.number("recent_window_tokens", 0),
            background_compact=r.flag("background_compact", True),
            background_compact_ratio=r.real("background_compact_ratio", 0.72),
            pressure_trigger_ratio=r.real("pressure_trigger_ratio", 0.70),
            compact_summary_model=str(
                r.raw("compact_summary_model") or "").strip(),
            model_overrides=overrides,
        )

    def for_model(self, provider: str, model: str) -> ContextModelOverride:
        """Resolve exact provider/model, then model, provider/*, then *."""
        candidates = (
            f"{provider}/{model}", str(model), f"{provider}/*", "*")
        selected = ContextModelOverride()
        values: dict[str, int] = {}
        for key in candidates:
            override = self.model_overrides.get(key)
            if override is None:
                continue
            for name in ("recent_window_messages", "recent_window_tokens",
                         "max_tokens"):
                value = getattr(override, name)
                if value and name not in values:
                    values[name] = value
        if values:
            selected = ContextModelOverride(**values)
        return selected

from .settings_reader import (  # noqa: F401 - 对外保持原有导入路径
    GatewayQuotaSettings,
    SettingsIssue,
    _Reader,
    _bool,
    _float,
    _int,
    _mapping,
    _tables,
    _text,
    _texts,
)
@dataclass(frozen=True)
class MemorySettings:
    mode: str = "off"
    bm25_enabled: bool = True
    vector_enabled: bool = False
    relation_enabled: bool = False
    embedding_model: str = ""
    embedding_base_url: str = ""
    embedding_api_key_env: str = ""
    embedding_dimensions: int = 0
    auto_threshold: int = 0
    suggest_threshold: int = 0
    dream_mode: str = "off"
    dream_idle_seconds: float = 0.0
    revalidate_on_search: bool = True
    lifecycle_reap_enabled: bool = True
    scrub_residuals_on_delete: bool = False
    ttl_days: float = 30.0
    ttl_downweight_factor: float = 0.25
    health_audit_enabled: bool = True
    health_audit_interval_seconds: float = 60.0

    @classmethod
    def from_config(
        cls, data: object, issues: list[SettingsIssue]
    ) -> "MemorySettings":
        r = _Reader("memory", data, issues)
        return cls(
            mode=r.text("mode", "off"),
            bm25_enabled=r.flag("bm25_enabled", True),
            vector_enabled=r.flag("vector_enabled", False),
            relation_enabled=r.flag("relation_enabled", False),
            embedding_model=r.text("embedding_model"),
            embedding_base_url=r.text("embedding_base_url"),
            embedding_api_key_env=r.text("embedding_api_key_env"),
            embedding_dimensions=r.number("embedding_dimensions", 0),
            auto_threshold=r.number("auto_threshold", 0),
            suggest_threshold=r.number("suggest_threshold", 0),
            dream_mode=r.text("dream_mode", "off"),
            dream_idle_seconds=r.real("dream_idle_seconds", 0.0),
            revalidate_on_search=r.flag("revalidate_on_search", True),
            lifecycle_reap_enabled=r.flag("lifecycle_reap_enabled", True),
            scrub_residuals_on_delete=r.flag("scrub_residuals_on_delete", False),
            ttl_days=max(0.0, r.real("ttl_days", 30.0)),
            ttl_downweight_factor=max(0.0, min(1.0, r.real("ttl_downweight_factor", 0.25))),
            health_audit_enabled=r.flag("health_audit_enabled", True),
            health_audit_interval_seconds=max(1.0, r.real("health_audit_interval_seconds", 60.0)),
        )
def _orchestration_limit(r: "_Reader") -> Optional[int]:
    """编排总上限：缺失 = None（推导）；0 = 显式不设上限；负值 = 配置问题（按推导）。"""
    if not r.has("max_orchestration_concurrency"):
        return None
    value = r.number("max_orchestration_concurrency", 0)
    if value < 0:
        r.issues.append(SettingsIssue(
            section=r.section_name,
            key="max_orchestration_concurrency",
            expected=">= 0（0 表示不设上限）",
            actual_type=str(value),
        ))
        return None
    return value
@dataclass(frozen=True)
class RuntimeSettings:
    max_concurrency: int = 2
    # strict：每次状态转换都落盘；balanced：同序列转换合并；ephemeral：不落盘
    # （仅内存，进程崩溃丢任务——交互会话可用，生产 daemon 不要用）。
    durability_profile: str = "balanced"
    # 全局编排并发上限（任务 + 子代理）；0 表示不限制（与历史行为一致）
    #: None = 未配置（按 max_concurrency+2 推导）；0 = 显式不设上限；<0 = 配置问题
    max_orchestration_concurrency: Optional[int] = None
    #: 子代理并发槽（按类准入用；与 max_concurrency 分列但合计受总上限约束）
    max_subagents: int = 8
    max_queue_size: int = 100
    max_instances: int = 0
    default_timeout_seconds: float = 0.0
    idle_ttl_seconds: float = 0.0
    retry_attempts: int = 1
    retry_backoff_seconds: float = 0.0
    retry_on_failure: bool = False
    retry_on_timeout: bool = False
    progress_window: int = 8
    progress_repeated_error_threshold: int = 3
    progress_no_fact_threshold: int = 4
    progress_stagnant_plan_threshold: int = 4
    progress_max_replans: Optional[int] = None
    degradation_profile: str = "normal"
    dynamic_degradation: bool = True
    resource_pressure_ratio: float = 0.70
    resource_pressure_critical_ratio: float = 0.90
    stale_cache_fallback: bool = False
    lifecycle: str = ""
    workspace_access: str = ""
    allowed_read_roots: Tuple[str, ...] = ()
    environment: str = ""
    environment_template: str = ""
    health_probe_tool: str = ""
    required_features: Tuple[str, ...] = ()

    @classmethod
    def from_config(
        cls, data: object, issues: list[SettingsIssue]
    ) -> "RuntimeSettings":
        r = _Reader("runtime", data, issues)
        raw_profile = str(
            r.text("durability_profile", "balanced") or "balanced").strip().lower()
        if raw_profile not in {"strict", "balanced", "ephemeral"}:
            issues.append(SettingsIssue(
                section="runtime",
                key="durability_profile",
                expected="strict | balanced | ephemeral",
                actual_type=raw_profile or "<empty>",
            ))
            raw_profile = "balanced"
        return cls(
            max_concurrency=max(1, r.number("max_concurrency", 2)),
            durability_profile=raw_profile,
            max_orchestration_concurrency=_orchestration_limit(r),
            max_subagents=max(0, r.number("max_subagents", 8)),
            max_queue_size=max(0, r.number("max_queue_size", 100)),
            max_instances=max(0, r.number("max_instances", 0)),
            default_timeout_seconds=r.real("default_timeout_seconds", 0.0),
            idle_ttl_seconds=r.real("idle_ttl_seconds", 0.0),
            retry_attempts=max(1, r.number("retry_attempts", 1)),
            retry_backoff_seconds=r.real("retry_backoff_seconds", 0.0),
            retry_on_failure=r.flag("retry_on_failure", False),
            retry_on_timeout=r.flag("retry_on_timeout", False),
            progress_window=max(2, r.number("progress_window", 8)), progress_repeated_error_threshold=max(2, r.number("progress_repeated_error_threshold", 3)),
            progress_no_fact_threshold=max(2, r.number("progress_no_fact_threshold", 4)), progress_stagnant_plan_threshold=max(2, r.number("progress_stagnant_plan_threshold", 4)),
            progress_max_replans=(max(0, r.number("progress_max_replans", 1)) if r.has("progress_max_replans") else None),
            degradation_profile=str(
                r.text("degradation_profile", "normal") or "normal").strip().lower(),
            dynamic_degradation=r.flag("dynamic_degradation", True),
            resource_pressure_ratio=r.real("resource_pressure_ratio", 0.70),
            resource_pressure_critical_ratio=r.real(
                "resource_pressure_critical_ratio", 0.90),
            stale_cache_fallback=r.flag("stale_cache_fallback", False),
            lifecycle=r.text("lifecycle"),
            workspace_access=r.text("workspace_access"),
            allowed_read_roots=r.texts("allowed_read_roots"),
            environment=r.text("environment"),
            environment_template=r.text("environment_template"),
            health_probe_tool=r.text("health_probe_tool"),
            required_features=r.texts("required_features"),
        )


@dataclass(frozen=True)
class SandboxSettings:
    backend: str = "auto"
    network: bool = False
    api_key_env: Tuple[str, ...] = ()
    install_network: bool = False
    user_install: bool = False
    install_paths: Tuple[str, ...] = ()
    user_install_paths: Tuple[str, ...] = ()

    @classmethod
    def from_config(cls, data: object, issues: list[SettingsIssue]) -> "SandboxSettings":
        r = _Reader("sandbox", data, issues)
        return cls(backend=r.text("backend", "auto"), network=r.flag("network", False),
                   api_key_env=r.texts("api_key_env"), install_network=r.flag("install_network", False),
                   user_install=r.flag("user_install", False), install_paths=r.texts("install_paths"),
                   user_install_paths=r.texts("user_install_paths"))


@dataclass(frozen=True)
class PermissionsSettings:
    mode: str = "default"
    disabled: bool = False
    network: bool = False
    backend: str = ""
    container_image: str = ""
    allowed_domains: Tuple[str, ...] = ()
    install_network: bool = False
    user_install: bool = False
    install_paths: Tuple[str, ...] = ()
    user_install_paths: Tuple[str, ...] = ()
    resources: Mapping[str, object] = field(default_factory=dict)

    @classmethod
    def from_config(cls, data: object, issues: list[SettingsIssue]) -> "PermissionsSettings":
        r = _Reader("permissions", data, issues)
        return cls(mode=r.text("mode", "default"), disabled=r.flag("disabled", False),
                   network=r.flag("network", False), backend=r.text("backend"),
                   container_image=r.text("container_image"), allowed_domains=r.texts("allowed_domains"),
                   install_network=r.flag("install_network", False), user_install=r.flag("user_install", False),
                   install_paths=r.texts("install_paths"), user_install_paths=r.texts("user_install_paths"),
                   resources=_mapping(r.raw("resources")))


@dataclass(frozen=True)
class GatewaySettings:
    mode: str = "auto"
    budget: Mapping[str, object] = field(default_factory=dict)
    mcp_servers: Mapping[str, object] = field(default_factory=dict)
    mcp_routing_mode: str = ""
    dependency_policy: str = ""
    model_aliases: Mapping[str, object] = field(default_factory=dict)
    routes: Mapping[str, object] = field(default_factory=dict)
    adaptive_endpoint_selection: Mapping[str, object] = field(
        default_factory=dict)
    model_routing: Mapping[str, object] = field(default_factory=dict)
    caller_auth: Mapping[str, object] = field(default_factory=dict)
    bridge: Mapping[str, object] = field(default_factory=dict)
    budget_section: Mapping[str, object] = field(default_factory=dict)
    quota: GatewayQuotaSettings = field(default_factory=GatewayQuotaSettings)

    @classmethod
    def from_config(
        cls, data: object, issues: list[SettingsIssue]
    ) -> "GatewaySettings":
        root = _mapping(data)
        r = _Reader("gateway", root, issues)
        mode = r.text("mode", "auto").strip().lower()
        if mode not in {"auto", "local", "service", "distributed"}:
            issues.append(SettingsIssue("gateway", "mode", "auto|local|service|distributed", type(root.get("mode")).__name__))
            mode = "auto"
        return cls(
            mode=mode,
            budget=_mapping(r.raw("budget")),
            mcp_servers=_mapping(r.raw("mcp_servers")),
            mcp_routing_mode=r.text("mcp_routing_mode"),
            dependency_policy=r.text("dependency_policy"),
            model_aliases=_mapping(r.raw("model_aliases")),
            routes=_mapping(r.raw("routes")),
            adaptive_endpoint_selection=_mapping(
                r.raw("adaptive_endpoint_selection")),
            model_routing=_mapping(r.raw("model_routing")),
            caller_auth=_mapping(r.raw("caller_auth")),
            bridge=_mapping(r.raw("bridge")),
            budget_section=_mapping(r.raw("gateway_budget")),
            quota=GatewayQuotaSettings.from_config(r.raw("quota"), issues),
        )


@dataclass(frozen=True)
class McpEgressSettings:
    proxy_url: str = ""
    allowed_domains: Tuple[str, ...] = ()

    @classmethod
    def from_config(cls, data: object, issues: list[SettingsIssue]) -> "McpEgressSettings":
        r = _Reader("mcp_egress", data, issues)
        return cls(proxy_url=r.text("proxy_url"), allowed_domains=r.texts("allowed_domains"))


@dataclass(frozen=True)
class EnvironmentSettings:
    backend: str = "local"
    template: str = ""
    sandbox_backend: str = ""
    strict_contract: bool = True
    prewarm_pools: Tuple[Mapping[str, object], ...] = ()
    prewarm_enabled: bool = False
    pool_max_idle_per_contract: int = 2
    pool_idle_ttl_seconds: float = 300.0
    reaper_interval_seconds: float = 0.0
    keep_latest_snapshots: int = 0
    snapshot_max_age_seconds: float = 0.0
    egress_proxy_url: str = ""
    egress_enforcement: Mapping[str, object] = field(default_factory=dict)
    http_gateway_enabled: bool = False
    http_gateway_host: str = ""
    http_gateway_port: int = 0
    http_gateway_token: str = ""
    mcp_server: str = ""
    wait_policy: str = ""
    reuse_allow_medium: bool = True
    reuse_allow_high: bool = False
    reuse_allow_network: bool = False
    reuse_allow_secrets: bool = False
    reuse_allow_sensitive_data: bool = False
    reuse_require_cleanup_evidence_for_medium: bool = False

    @classmethod
    def from_config(
        cls, data: object, issues: list[SettingsIssue]
    ) -> "EnvironmentSettings":
        r = _Reader("environment", data, issues)
        return cls(
            backend=r.text("backend", "local"),
            template=r.text("template"),
            sandbox_backend=r.text("sandbox_backend"),
            strict_contract=r.flag("strict_contract", True),
            prewarm_pools=_tables(r.raw("prewarm_pools")),
            prewarm_enabled=bool(r.raw("prewarm_pools")),
            pool_max_idle_per_contract=max(
                0, r.number("pool_max_idle_per_contract", 2)),
            pool_idle_ttl_seconds=max(
                1.0, r.real("pool_idle_ttl_seconds", 300.0)),
            reaper_interval_seconds=r.real("reaper_interval_seconds", 0.0),
            keep_latest_snapshots=max(
                0, r.number("keep_latest_snapshots", 0)),
            snapshot_max_age_seconds=r.real("snapshot_max_age_seconds", 0.0),
            egress_proxy_url=r.text("egress_proxy_url"),
            egress_enforcement=_mapping(r.raw("egress_enforcement")),
            http_gateway_enabled=r.flag("http_gateway_enabled", False),
            http_gateway_host=r.text("http_gateway_host"),
            http_gateway_port=r.number("http_gateway_port", 0),
            http_gateway_token=r.text("http_gateway_token"),
            mcp_server=r.text("mcp_server"),
            wait_policy=r.text("wait_policy"),
            reuse_allow_medium=r.flag("reuse_allow_medium", True),
            reuse_allow_high=r.flag("reuse_allow_high", False),
            reuse_allow_network=r.flag("reuse_allow_network", False),
            reuse_allow_secrets=r.flag("reuse_allow_secrets", False),
            reuse_allow_sensitive_data=r.flag(
                "reuse_allow_sensitive_data", False),
            reuse_require_cleanup_evidence_for_medium=r.flag(
                "reuse_require_cleanup_evidence_for_medium", False),
        )


@dataclass(frozen=True)
class WorkspaceStorageSettings:
    remote_object_storage_enabled: bool = False
    shared_filesystem_enabled: bool = False
    shared_filesystem_root: str = ""

    @classmethod
    def from_config(
        cls, data: object, issues: list[SettingsIssue]
    ) -> "WorkspaceStorageSettings":
        r = _Reader("workspace_storage", data, issues)
        return cls(
            remote_object_storage_enabled=r.flag(
                "remote_object_storage_enabled", False),
            shared_filesystem_enabled=r.flag(
                "shared_filesystem_enabled", False),
            shared_filesystem_root=r.text("shared_filesystem_root"),
        )


@dataclass(frozen=True)
class ToolingSettings:
    """Discoverable tool tiers: browser / notebook / database / lsp / web."""

    browser_enabled: bool = False
    notebook_enabled: bool = False
    database_enabled: bool = False
    lsp_enabled: bool = False
    web_search_enabled: bool = False
    profile: str = "standard"
    packs: Tuple[str, ...] = ()
    include: Tuple[str, ...] = ()
    exclude: Tuple[str, ...] = ()
    allowlist: Tuple[str, ...] = ()
    denylist: Tuple[str, ...] = ()
    raw: Mapping[str, Mapping[str, object]] = field(default_factory=dict)

    @classmethod
    def from_config(
        cls, data: object, issues: list[SettingsIssue]
    ) -> "ToolingSettings":
        root = _mapping(data)
        readers = {
            name: _Reader(name, root.get(name), issues)
            for name in ("browser", "notebook", "database", "lsp", "web_search")
        }
        tools = _Reader("tools", root.get("tools"), issues)
        return cls(
            browser_enabled=readers["browser"].flag("enabled", False),
            notebook_enabled=readers["notebook"].flag("enabled", False),
            database_enabled=readers["database"].flag("enabled", False),
            lsp_enabled=readers["lsp"].flag("enabled", False),
            web_search_enabled=readers["web_search"].flag("enabled", False),
            profile=tools.text("profile", "standard") or "standard",
            packs=tools.texts("packs"),
            include=tools.texts("include"),
            exclude=tools.texts("exclude"),
            allowlist=tools.texts("allowlist"),
            denylist=tools.texts("denylist"),
            raw={name: dict(reader.data) for name, reader in readers.items()},
        )


@dataclass(frozen=True)
class SkillsSettings:
    enabled: bool = True
    paths: Tuple[str, ...] = ()

    @classmethod
    def from_config(
        cls, data: object, issues: list[SettingsIssue]
    ) -> "SkillsSettings":
        r = _Reader("skills", data, issues)
        return cls(
            enabled=r.flag("enabled", True),
            paths=r.texts("paths"),
        )

@dataclass(frozen=True)
class CommandsSettings:
    enabled: bool = True
    paths: Tuple[str, ...] = ()
    trust: str = ""
    trust_store: str = ""

    @classmethod
    def from_config(
        cls, data: object, issues: list[SettingsIssue]
    ) -> "CommandsSettings":
        r = _Reader("commands", data, issues)
        return cls(
            enabled=r.flag("enabled", True),
            paths=r.texts("paths"),
            trust=r.text("trust"),
            trust_store=r.text("trust_store"),
        )

@dataclass(frozen=True)
class PluginsSettings:
    trust_mode: str = ""
    require_signature_for_install: bool = False
    enforce_dependencies: bool = True
    allow_local_unsigned: bool = False

    @classmethod
    def from_config(
        cls, data: object, issues: list[SettingsIssue]
    ) -> "PluginsSettings":
        r = _Reader("plugins", data, issues)
        return cls(
            trust_mode=r.text("trust_mode"),
            require_signature_for_install=r.flag(
                "require_signature_for_install", False),
            enforce_dependencies=r.flag("enforce_dependencies", True),
            allow_local_unsigned=r.flag("allow_local_unsigned", False),
        )

@dataclass(frozen=True)
class PromptSettings:
    profile: str = ""
    release: str = ""
    authoring: bool = False
    calibration_baseline: str = ""
    calibration_baselines: Mapping[str, object] = field(default_factory=dict)

    @classmethod
    def from_config(cls, data: object, issues: list[SettingsIssue]) -> "PromptSettings":
        r = _Reader("prompt", data, issues)
        return cls(profile=r.text("profile"), release=r.text("release"), authoring=r.flag("authoring", False),
                   calibration_baseline=r.text("calibration_baseline"), calibration_baselines=_mapping(r.raw("calibration_baselines")))

@dataclass(frozen=True)
class KnowledgeSettings:
    embedding_model: str = ""
    embedding_base_url: str = ""
    embedding_api_key_env: str = ""
    embedding_dimensions: int = 0
    embedding_batch_size: int = 0
    embedding_timeout: float = 0.0
    rrf_rank_constant: float = 60.0

    @classmethod
    def from_config(cls, data: object, issues: list[SettingsIssue]) -> "KnowledgeSettings":
        r = _Reader("knowledge", data, issues)
        return cls(embedding_model=r.text("embedding_model"), embedding_base_url=r.text("embedding_base_url"),
                   embedding_api_key_env=r.text("embedding_api_key_env"), embedding_dimensions=r.number("embedding_dimensions", 0),
                   embedding_batch_size=r.number("embedding_batch_size", 0), embedding_timeout=r.real("embedding_timeout", 0.0),
                   rrf_rank_constant=r.real("rrf_rank_constant", 60.0))

@dataclass(frozen=True)
class TelemetrySettings:
    endpoint: str = ""
    sample_rate: float = 0.0
    mode: str = ""

    @classmethod
    def from_config(cls, data: object, issues: list[SettingsIssue]) -> "TelemetrySettings":
        r = _Reader("telemetry", data, issues)
        return cls(endpoint=r.text("endpoint"), sample_rate=r.real("sample_rate", 0.0), mode=r.text("mode"))

@dataclass(frozen=True)
class UiSettings:
    mode: str = ""
    mouse: bool = False
    diff_review: bool = False
    output_styles: Tuple[str, ...] = ()
    #: 全屏滚动条：auto（内容超出才显示）| always | hidden
    fullscreen_scrollbar: str = ""
    #: 退出输出：transcript（回填会话）| resume-hint（只留一行恢复提示）
    fullscreen_exit_output: str = ""
    #: 默认只保留一行 Thinking 摘要；用户可显式展开最近一次推理
    show_thinking: bool = False

    @classmethod
    def from_config(cls, data: object, issues: list[SettingsIssue]) -> "UiSettings":
        r = _Reader("ui", data, issues)
        return cls(mode=r.text("mode"), mouse=r.flag("mouse", False), diff_review=r.flag("diff_review", False),
                   output_styles=r.texts("output_styles"), fullscreen_scrollbar=r.text("fullscreen_scrollbar"),
                   fullscreen_exit_output=r.text("fullscreen_exit_output"), show_thinking=r.flag("show_thinking", False))

@dataclass(frozen=True)
class JudgeSettings:
    """Opt-in advisory Judge configuration; never a turn-loop dependency."""

    enabled: bool = False
    provider: str = "rubric"
    prompt_version: str = "judge-v1"
    max_calls_per_run: int = 5
    cache_ttl_seconds: int = 3600
    timeout_seconds: float = 5.0

    @classmethod
    def from_config(cls, data: object, issues: list[SettingsIssue]) -> "JudgeSettings":
        r = _Reader("judge", data, issues)
        return cls(enabled=r.flag("enabled", False), provider=r.text("provider") or "rubric",
                   prompt_version=r.text("prompt_version") or "judge-v1",
                   max_calls_per_run=max(1, min(r.number("max_calls_per_run", 5), 100)),
                   cache_ttl_seconds=max(0, r.number("cache_ttl_seconds", 3600)),
                   timeout_seconds=max(0.1, r.real("timeout_seconds", 5.0)))


@dataclass(frozen=True)
class ConfidenceGateSettings:
    enabled: bool = True
    require_calibrated: bool = False
    fail_closed_unknown: bool = True
    max_fallbacks: int = 1
    irreversible_threshold: float = DEFAULT_IRREVERSIBLE_THRESHOLD
    thresholds: Mapping[str, float] = field(default_factory=lambda: dict(DEFAULT_CONFIDENCE_THRESHOLDS))

    @classmethod
    def from_config(cls, data: object, issues: list[SettingsIssue]) -> "ConfidenceGateSettings":
        r = _Reader("confidence_gate", data, issues); thresholds = dict(DEFAULT_CONFIDENCE_THRESHOLDS)
        for raw_key, raw_value in _mapping(r.raw("thresholds")).items():
            node = str(raw_key or "").strip()
            if node not in ALLOWED_CONFIDENCE_NODES:
                issues.append(SettingsIssue("confidence_gate", f"thresholds.{node}", "semantic confidence node", "control_or_unknown_node")); continue
            try:
                numeric = float(str(raw_value))
            except (TypeError, ValueError):
                issues.append(SettingsIssue("confidence_gate", f"thresholds.{node}", "0..1 float", type(raw_value).__name__)); continue
            if not 0.0 <= numeric <= 1.0:
                issues.append(SettingsIssue("confidence_gate", f"thresholds.{node}", "0..1 float", str(raw_value))); continue
            thresholds[node] = round(numeric, 4)
        return cls(enabled=r.flag("enabled", True), require_calibrated=r.flag("require_calibrated", False), fail_closed_unknown=r.flag("fail_closed_unknown", True),
                   max_fallbacks=max(0, min(r.number("max_fallbacks", 1), 5)),
                   irreversible_threshold=max(0.0, min(r.real("irreversible_threshold", DEFAULT_IRREVERSIBLE_THRESHOLD), 1.0)),
                   thresholds=thresholds)


@dataclass(frozen=True)
class FeaturesSettings:
    enabled: Tuple[str, ...] = ()
    experiment_profile: str = ""

    @classmethod
    def from_config(cls, data: object, issues: list[SettingsIssue]) -> "FeaturesSettings":
        r = _Reader("features", data, issues)
        return cls(enabled=r.texts("enabled"), experiment_profile=r.text("experiment_profile"))

# ---------------------------------------------------------------------------
# root
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class EventDeliverySettings:
    """事件投递与收尾的时间预算（唯一所有者：本类）。

    为什么需要：``EventBus`` 过去按订阅顺序无上界 ``await``，一个挂死的订阅者
    会冻结整个 turn；取消收尾同样没有上界。这些阈值必须来自同一处配置，
    不允许在调用点各写魔法数。
    """

    subscriber_timeout_seconds: float = 5.0
    stream_degrade_after_seconds: float = 2.0
    event_queue_size: int = 256
    journal_flush_timeout_seconds: float = 5.0
    cancel_finish_budget_seconds: float = 10.0

    @classmethod
    def from_config(cls, data: object, issues: list[SettingsIssue]) -> "EventDeliverySettings":
        r = _Reader("event_delivery", data, issues)
        return cls(subscriber_timeout_seconds=max(0.0, r.real("subscriber_timeout_seconds", 5.0)),
                   stream_degrade_after_seconds=max(0.0, r.real("stream_degrade_after_seconds", 2.0)),
                   event_queue_size=max(1, r.number("event_queue_size", 256)),
                   journal_flush_timeout_seconds=max(0.0, r.real("journal_flush_timeout_seconds", 5.0)),
                   cancel_finish_budget_seconds=max(0.0, r.real("cancel_finish_budget_seconds", 10.0)))

@dataclass(frozen=True)
class Settings:
    """Typed view over the merged configuration.
    ``raw`` keeps the untouched mapping so a consumer that has not migrated yet
    still works; new code must use the typed sections instead.
    """
    raw: Mapping[str, object] = field(default_factory=dict)
    context: ContextSettings = field(default_factory=ContextSettings)
    memory: MemorySettings = field(default_factory=MemorySettings)
    runtime: RuntimeSettings = field(default_factory=RuntimeSettings)
    sandbox: SandboxSettings = field(default_factory=SandboxSettings)
    permissions: PermissionsSettings = field(
        default_factory=PermissionsSettings)
    gateway: GatewaySettings = field(default_factory=GatewaySettings)
    mcp_egress: McpEgressSettings = field(default_factory=McpEgressSettings)
    environment: EnvironmentSettings = field(
        default_factory=EnvironmentSettings)
    workspace_storage: WorkspaceStorageSettings = field(
        default_factory=WorkspaceStorageSettings)
    tooling: ToolingSettings = field(default_factory=ToolingSettings)
    skills: SkillsSettings = field(default_factory=SkillsSettings)
    commands: CommandsSettings = field(default_factory=CommandsSettings)
    plugins: PluginsSettings = field(default_factory=PluginsSettings)
    prompt: PromptSettings = field(default_factory=PromptSettings)
    judge: JudgeSettings = field(default_factory=JudgeSettings)
    confidence_gate: ConfidenceGateSettings = field(default_factory=ConfidenceGateSettings)
    knowledge: KnowledgeSettings = field(default_factory=KnowledgeSettings)
    telemetry: TelemetrySettings = field(default_factory=TelemetrySettings)
    ui: UiSettings = field(default_factory=UiSettings)
    features: FeaturesSettings = field(default_factory=FeaturesSettings)
    event_delivery: EventDeliverySettings = field(
        default_factory=EventDeliverySettings)
    issues: Tuple[SettingsIssue, ...] = ()
    # -- construction ------------------------------------------------------
    @classmethod
    def from_config(cls, config: Mapping[str, object] | None) -> "Settings":
        root = _mapping(config)
        issues: list[SettingsIssue] = []
        settings = cls(
            raw=root,
            context=ContextSettings.from_config(root.get("context"), issues),
            memory=MemorySettings.from_config(root.get("memory"), issues),
            runtime=RuntimeSettings.from_config(root.get("runtime"), issues),
            sandbox=SandboxSettings.from_config(root.get("sandbox"), issues),
            permissions=PermissionsSettings.from_config(
                root.get("permissions"), issues),
            gateway=GatewaySettings.from_config(root.get("gateway"), issues),
            mcp_egress=McpEgressSettings.from_config(
                root.get("mcp_egress"), issues),
            environment=EnvironmentSettings.from_config(
                root.get("environment"), issues),
            workspace_storage=WorkspaceStorageSettings.from_config(
                root.get("workspace_storage"), issues),
            tooling=ToolingSettings.from_config(root, issues),
            skills=SkillsSettings.from_config(root.get("skills"), issues),
            commands=CommandsSettings.from_config(root.get("commands"), issues),
            plugins=PluginsSettings.from_config(root.get("plugins"), issues),
            prompt=PromptSettings.from_config(root.get("prompt"), issues),
            judge=JudgeSettings.from_config(root.get("judge"), issues),
            confidence_gate=ConfidenceGateSettings.from_config(
                root.get("confidence_gate"), issues),
            knowledge=KnowledgeSettings.from_config(
                root.get("knowledge"), issues),
            telemetry=TelemetrySettings.from_config(
                root.get("telemetry"), issues),
            ui=UiSettings.from_config(root.get("ui"), issues),
            features=FeaturesSettings.from_config(root.get("features"), issues),
            event_delivery=EventDeliverySettings.from_config(
                root.get("event_delivery"), issues),
            issues=tuple(issues),
        )
        return settings
    # -- helpers -----------------------------------------------------------
    @property
    def clean(self) -> bool:
        return not self.issues
    def issue_texts(self) -> Tuple[str, ...]:
        return tuple(issue.as_text() for issue in self.issues)
    def section(self, name: str) -> Mapping[str, object]:
        """Raw section lookup for a consumer that has not migrated yet."""
        return _mapping(self.raw.get(name))
