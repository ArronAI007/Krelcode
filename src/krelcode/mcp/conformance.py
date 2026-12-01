"""可执行的 MCP conformance matrix。

报告只读取握手结果、本地 capability 和已加载目录计数，不主动执行
tools/call、resources/read、OAuth 或 elicitation。这样 ``/mcp conformance``
可安全用于生产连接，并诚实区分：
- supported：客户端已实现且当前运行时已启用；
- partial：实现存在但当前前端/传输或防护只覆盖一部分；
- unsupported：客户端未实现；
- not_applicable：当前服务器未声明该能力，或协议版本不适用。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from ..contracts.mcp_context import (
    MCPDiscoverySnapshot,
    MCPProtocolGeneration,
)
from .security import safe_label


SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
KNOWN_UNVERIFIED_PROTOCOL_VERSIONS = ("2025-11-25", "2026-07-28")
KNOWN_PROTOCOL_VERSIONS = (
    *SUPPORTED_PROTOCOL_VERSIONS,
    *KNOWN_UNVERIFIED_PROTOCOL_VERSIONS,
)
ELICITATION_PROTOCOL_VERSION = "2025-06-18"

STATUS_SUPPORTED = "supported"
STATUS_PARTIAL = "partial"
STATUS_UNSUPPORTED = "unsupported"
STATUS_UNVERIFIED = "unverified"
STATUS_NOT_APPLICABLE = "not_applicable"
STATUS_ORDER = (
    STATUS_SUPPORTED,
    STATUS_PARTIAL,
    STATUS_UNSUPPORTED,
    STATUS_UNVERIFIED,
    STATUS_NOT_APPLICABLE,
)


@dataclass(frozen=True)
class ConformanceCheck:
    id: str
    category: str
    status: str
    detail: str


@dataclass(frozen=True)
class MCPFeatureMatrixEntry:
    id: str
    group: str
    status: str
    protocol_versions: Tuple[str, ...]
    transports: Tuple[str, ...]
    detail: str


@dataclass(frozen=True)
class MCPConformanceReport:
    server: str
    transport: str
    requested_protocol_version: str
    negotiated_protocol_version: str
    server_info: str
    client_capabilities: Tuple[str, ...]
    server_capabilities: Tuple[str, ...]
    loaded: Tuple[Tuple[str, int], ...]
    checks: Tuple[ConformanceCheck, ...]
    matrix: Tuple[MCPFeatureMatrixEntry, ...]
    discovery_snapshot: MCPDiscoverySnapshot

    def counts(self) -> Dict[str, int]:
        result = {status: 0 for status in STATUS_ORDER}
        for check in self.checks:
            result[check.status] = result.get(check.status, 0) + 1
        return result

    def check(self, check_id: str) -> Optional[ConformanceCheck]:
        return next((item for item in self.checks if item.id == check_id), None)

    def matrix_entry(self, entry_id: str) -> Optional[MCPFeatureMatrixEntry]:
        return next((item for item in self.matrix if item.id == entry_id), None)


def build_conformance_report(
    client: Any,
    *,
    loaded_tools: Optional[int] = None,
    loaded_prompts: Optional[int] = None,
    loaded_resources: Optional[int] = None,
    loaded_resource_templates: Optional[int] = None,
    redactor: Optional[Any] = None,
    discovery_ttl_seconds: float = 300.0,
) -> MCPConformanceReport:
    """Build one content-light report from a connected MCPClient."""
    server_name = safe_label(
        getattr(client, "name", "?") or "?",
        max_chars=160, fallback="?", redactor=redactor)
    server_caps = client.capabilities or {}
    client_caps = getattr(client, "client_capabilities", {}) or {}
    version = str(getattr(client, "server_protocol_version", "") or "")
    requested = str(
        getattr(client, "requested_protocol_version", "") or "")
    safe_version = safe_label(
        version, max_chars=80, fallback="", redactor=redactor)
    transport = safe_label(
        getattr(getattr(client, "_transport", None), "kind", "?") or "?",
        max_chars=80, fallback="?", redactor=redactor)
    caps = tuple(sorted(
        safe_label(name, max_chars=80, fallback="?", redactor=redactor)
        for name in server_caps))
    local_caps = tuple(sorted(
        safe_label(name, max_chars=80, fallback="?", redactor=redactor)
        for name in client_caps))
    loaded = tuple(
        (key, int(value))
        for key, value in (
            ("tools", loaded_tools or 0),
            ("prompts", loaded_prompts or 0),
            ("resources", loaded_resources or 0),
            ("resource_templates", loaded_resource_templates or 0),
        )
    )
    checks: list[ConformanceCheck] = []

    def add(
        check_id: str,
        category: str,
        status: str,
        detail: str,
    ) -> None:
        checks.append(ConformanceCheck(
            id=check_id, category=category, status=status, detail=detail))

    if not version:
        add("protocol:negotiated", "protocol", STATUS_PARTIAL,
            "initialize 未返回可识别的 protocolVersion")
    elif version in SUPPORTED_PROTOCOL_VERSIONS:
        add("protocol:negotiated", "protocol", STATUS_SUPPORTED,
            f"协商版本 {safe_version}")
    else:
        add("protocol:negotiated", "protocol", STATUS_UNSUPPORTED,
            f"未声明兼容的协议版本 {safe_version}")

    for candidate in SUPPORTED_PROTOCOL_VERSIONS:
        add(
            f"protocol:{candidate}",
            "protocol",
            STATUS_SUPPORTED,
            "客户端支持协商",
        )

    transport_status = (
        STATUS_SUPPORTED if transport in {"stdio", "streamable-http"}
        else STATUS_PARTIAL if transport == "sse"
        else STATUS_UNSUPPORTED
    )
    transport_detail = {
        "stdio": "换行分隔 JSON-RPC 子进程传输",
        "streamable-http": "单端点 POST/SSE、session、resume 与 DELETE",
        "sse": "旧版 HTTP+SSE 兼容传输",
    }.get(transport, "未知传输")
    add("transport:current", "transport", transport_status, transport_detail)

    add("lifecycle:initialize", "lifecycle", STATUS_SUPPORTED,
        "initialize 请求与 capability 协商")
    add("lifecycle:initialized", "lifecycle", STATUS_SUPPORTED,
        "notifications/initialized 已等待写盘后继续")
    add("lifecycle:ping", "lifecycle", STATUS_SUPPORTED,
        "服务器 ping 自动应答")
    add("lifecycle:close", "lifecycle", STATUS_SUPPORTED,
        "幂等关闭并使 pending 请求 fail-closed")

    if transport == "streamable-http":
        add("transport:session", "transport", STATUS_SUPPORTED,
            "Mcp-Session-Id 自动捕获")
        add("transport:resume", "transport", STATUS_SUPPORTED,
            "GET 监听流退避重连与 Last-Event-ID")
        add("transport:delete", "transport", STATUS_SUPPORTED,
            "关闭时尽力 DELETE 终止会话")
    else:
        add("transport:session", "transport", STATUS_NOT_APPLICABLE,
            "仅 Streamable HTTP 使用会话")
        add("transport:resume", "transport", STATUS_NOT_APPLICABLE,
            "仅 Streamable HTTP GET 监听流可恢复")
        add("transport:delete", "transport", STATUS_NOT_APPLICABLE,
            "仅 Streamable HTTP 使用会话 DELETE")

    capability_checks = (
        ("tools", "tools"),
        ("resources", "resources"),
        ("prompts", "prompts"),
    )
    for capability, check_id in capability_checks:
        if capability in server_caps:
            add(f"capability:{check_id}", "server_capability", STATUS_SUPPORTED,
                f"服务器已声明且客户端已实现 {capability}")
        else:
            add(f"capability:{check_id}", "server_capability",
                STATUS_NOT_APPLICABLE, f"服务器未声明 {capability}")
    if "resources" in server_caps:
        add("capability:resource_templates", "server_capability",
            STATUS_SUPPORTED, "resources capability 下支持 templates/list")
    else:
        add("capability:resource_templates", "server_capability",
            STATUS_NOT_APPLICABLE, "服务器未声明 resources")

    add("reverse:sampling", "reverse_request",
        STATUS_SUPPORTED if "sampling" in client_caps else STATUS_NOT_APPLICABLE,
        "sampling/createMessage 桥接共享 Provider"
        if "sampling" in client_caps else "未配置 sampler")
    add("reverse:roots", "reverse_request",
        STATUS_SUPPORTED if "roots" in client_caps else STATUS_NOT_APPLICABLE,
        "roots/list 返回工作区根"
        if "roots" in client_caps else "未配置 roots")
    elicitation_version_ok = _version_at_least(
        version, ELICITATION_PROTOCOL_VERSION)
    if not elicitation_version_ok:
        elicitation_status = STATUS_NOT_APPLICABLE
        elicitation_detail = (
            f"当前协商版本 {safe_version or 'unknown'} 早于 "
            f"{ELICITATION_PROTOCOL_VERSION}")
    elif "elicitation" in client_caps:
        elicitation_status = STATUS_SUPPORTED
        elicitation_detail = (
            "elicitation/create 经前台 broker 应答；Schema 与敏感字段 fail-closed")
    else:
        elicitation_status = STATUS_PARTIAL
        elicitation_detail = (
            "协议实现存在，但当前 headless/daemon 无前台，将自动 decline")
    add("reverse:elicitation", "reverse_request",
        elicitation_status, elicitation_detail)

    add("robustness:pagination", "robustness", STATUS_SUPPORTED,
        "四类列表均跟随 nextCursor，重复 cursor 与页数超限 fail-closed")
    add("robustness:list_changed", "robustness", STATUS_SUPPORTED,
        "tools/resources/prompts list_changed 串行刷新")
    add("robustness:unknown_method", "robustness", STATUS_SUPPORTED,
        "未知服务器请求返回 -32601")
    add("robustness:malformed_result", "robustness", STATUS_PARTIAL,
        "列表、调用与 Prompt 有严格校验；并非所有规范对象都做完整 Schema 验证")
    add("robustness:oversized_payload", "robustness", STATUS_PARTIAL,
        "MCP Schema/Prompt 有边界；JSON-RPC 与 Resource 尚无统一字节上限")

    add("spec:completion", "spec_feature", STATUS_UNSUPPORTED,
        "completion/complete 未实现")
    add("spec:logging", "spec_feature", STATUS_UNSUPPORTED,
        "logging/setLevel 未实现")
    add("spec:progress", "spec_feature", STATUS_UNSUPPORTED,
        "progressToken 与 notifications/progress 未接入")
    add("spec:resources_subscribe", "spec_feature", STATUS_UNSUPPORTED,
        "resources/subscribe 未实现")
    matrix = _feature_matrix(
        client_capabilities=local_caps,
        version=safe_version,
    )
    discovery_snapshot = MCPDiscoverySnapshot(
        server=server_name,
        source=(
            "server/discover"
            if version in KNOWN_UNVERIFIED_PROTOCOL_VERSIONS
            else "initialize"
        ),
        generation=(
            MCPProtocolGeneration.MODERN
            if version in KNOWN_UNVERIFIED_PROTOCOL_VERSIONS
            else MCPProtocolGeneration.LEGACY
        ),
        protocol_version=version,
        announced_versions=((version,) if version else ()),
        capabilities=caps,
        observed_at=time.time(),
        ttl_seconds=discovery_ttl_seconds,
    )

    info = safe_label(
        (getattr(client, "server_info", {}) or {}).get("name", ""),
        max_chars=160, fallback="", redactor=redactor)
    return MCPConformanceReport(
        server=server_name,
        transport=transport,
        requested_protocol_version=safe_label(
            requested, max_chars=80, fallback="", redactor=redactor),
        negotiated_protocol_version=safe_version,
        server_info=info,
        client_capabilities=local_caps,
        server_capabilities=caps,
        loaded=loaded,
        checks=tuple(checks),
        matrix=matrix,
        discovery_snapshot=discovery_snapshot,
    )


def format_conformance_report(report: MCPConformanceReport) -> List[str]:
    counts = report.counts()
    loaded = " · ".join(
        f"{name}={value}" for name, value in report.loaded if value)
    lines = [
        f"  [mcp:conformance] {report.server}"
        f"（{report.server_info or 'unknown'}，{report.transport}）",
        f"  protocol: requested={report.requested_protocol_version or '?'}"
        f" · negotiated={report.negotiated_protocol_version or '?'}",
        "  client caps: "
        + (", ".join(report.client_capabilities) or "(none)")
        + " · server caps: "
        + (", ".join(report.server_capabilities) or "(none)"),
        "  loaded: " + (loaded or "(none)"),
        "  status: "
        + " · ".join(
            f"{status}={counts.get(status, 0)}"
            for status in STATUS_ORDER),
    ]
    for check in report.checks:
        lines.append(
            f"  [{check.status}] {check.id} · {check.detail}")
    lines.append("  protocol feature matrix:")
    for item in report.matrix:
        versions = ",".join(item.protocol_versions) or "all"
        transports = ",".join(item.transports) or "all"
        lines.append(
            f"  [{item.status}] {item.id} · versions={versions}"
            f" · transports={transports} · {item.detail}")
    snapshot = report.discovery_snapshot
    lines.append(
        f"  discovery: source={snapshot.source}"
        f" · digest={snapshot.digest[:16]}"
        f" · ttl={snapshot.ttl_seconds:g}s"
        f" · fresh={snapshot.is_fresh()}"
    )
    lines.append(
        "  content-light=true · 未执行 tools/call、resources/read、"
        "OAuth 或 elicitation")
    return lines


def _feature_matrix(
    *,
    client_capabilities: Tuple[str, ...],
    version: str,
) -> Tuple[MCPFeatureMatrixEntry, ...]:
    all_transports = ("stdio", "streamable-http", "sse")
    modern_transports = ("streamable-http",)

    def entry(
        entry_id: str,
        group: str,
        status: str,
        versions: Tuple[str, ...],
        transports: Tuple[str, ...],
        detail: str,
    ) -> MCPFeatureMatrixEntry:
        return MCPFeatureMatrixEntry(
            id=entry_id,
            group=group,
            status=status,
            protocol_versions=versions,
            transports=transports,
            detail=detail,
        )

    sampling = (
        STATUS_SUPPORTED if "sampling" in client_capabilities
        else STATUS_NOT_APPLICABLE)
    roots = (
        STATUS_SUPPORTED if "roots" in client_capabilities
        else STATUS_NOT_APPLICABLE)
    elicitation = (
        STATUS_SUPPORTED
        if "elicitation" in client_capabilities
        and _version_at_least(version, ELICITATION_PROTOCOL_VERSION)
        else STATUS_NOT_APPLICABLE
    )
    return (
        entry(
            "lifecycle:initialize",
            "lifecycle",
            STATUS_SUPPORTED,
            SUPPORTED_PROTOCOL_VERSIONS,
            all_transports,
            "Legacy initialize + notifications/initialized",
        ),
        entry(
            "transport:stdio",
            "transport",
            STATUS_SUPPORTED,
            SUPPORTED_PROTOCOL_VERSIONS,
            ("stdio",),
            "子进程换行分隔 JSON-RPC",
        ),
        entry(
            "transport:legacy-sse",
            "transport",
            STATUS_PARTIAL,
            ("2024-11-05",),
            ("sse",),
            "旧版 GET SSE + POST 兼容路径",
        ),
        entry(
            "transport:streamable-http",
            "transport",
            STATUS_SUPPORTED,
            ("2025-03-26", "2025-06-18"),
            modern_transports,
            "单端点 POST/SSE、session、resume 与 DELETE",
        ),
        entry(
            "discovery:initialize-capabilities",
            "discovery",
            STATUS_SUPPORTED,
            SUPPORTED_PROTOCOL_VERSIONS,
            all_transports,
            "发现来自 initialize capability 与分页 list 接口",
        ),
        entry(
            "discovery:server-discover",
            "discovery",
            STATUS_UNVERIFIED,
            ("2026-07-28",),
            modern_transports,
            "server/discover 尚未实现，只登记已知规范能力",
        ),
        entry(
            "lifecycle:per-request-metadata",
            "lifecycle",
            STATUS_UNVERIFIED,
            ("2026-07-28",),
            modern_transports,
            "逐请求元数据尚未实现",
        ),
        entry(
            "extension:tasks",
            "extension",
            STATUS_UNVERIFIED,
            ("2025-11-25", "2026-07-28"),
            modern_transports,
            "Tasks 尚未实现；不得因 tools/call 成功而声明支持",
        ),
        entry(
            "extension:progress",
            "extension",
            STATUS_UNSUPPORTED,
            SUPPORTED_PROTOCOL_VERSIONS,
            all_transports,
            "progressToken 与 notifications/progress 未接入",
        ),
        entry(
            "subscription:resources",
            "subscription",
            STATUS_UNSUPPORTED,
            SUPPORTED_PROTOCOL_VERSIONS,
            all_transports,
            "resources/subscribe 与取消订阅未实现",
        ),
        entry(
            "reverse:sampling",
            "reverse_request",
            sampling,
            SUPPORTED_PROTOCOL_VERSIONS,
            all_transports,
            "sampling/createMessage 反向请求",
        ),
        entry(
            "reverse:roots",
            "reverse_request",
            roots,
            SUPPORTED_PROTOCOL_VERSIONS,
            all_transports,
            "roots/list 反向请求",
        ),
        entry(
            "reverse:elicitation",
            "reverse_request",
            elicitation,
            ("2025-06-18",),
            all_transports,
            "elicitation/create 反向请求",
        ),
        entry(
            "bridge:modern-to-legacy",
            "bridge",
            STATUS_UNSUPPORTED,
            KNOWN_PROTOCOL_VERSIONS,
            ("streamable-http", "sse", "stdio"),
            "双端点适配不等于跨协议 bridge",
        ),
    )


def _version_at_least(version: str, minimum: str) -> bool:
    try:
        current = tuple(int(part) for part in version.split("-"))
        floor = tuple(int(part) for part in minimum.split("-"))
    except (TypeError, ValueError):
        return False
    return current >= floor


__all__ = [
    "ConformanceCheck",
    "ELICITATION_PROTOCOL_VERSION",
    "KNOWN_PROTOCOL_VERSIONS",
    "KNOWN_UNVERIFIED_PROTOCOL_VERSIONS",
    "MCPFeatureMatrixEntry",
    "MCPConformanceReport",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "STATUS_NOT_APPLICABLE",
    "STATUS_PARTIAL",
    "STATUS_SUPPORTED",
    "STATUS_UNSUPPORTED",
    "STATUS_UNVERIFIED",
    "build_conformance_report",
    "format_conformance_report",
]
