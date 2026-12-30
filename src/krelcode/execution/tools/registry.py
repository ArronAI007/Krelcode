"""工具注册表：管理执行实例、运行时描述符与统一 ToolPromptSpec。"""

from __future__ import annotations

import hashlib
import json
from typing import Dict, List, Optional, Tuple

from krelcode.contracts.tool import SideEffectKind, Tool, ToolDescriptor
from krelcode.contracts.tool_execution import ExecutionRuntimePort
from krelcode.core.tool_prompt import ToolPromptSpec


class ToolRegistry:
    def __init__(self, tools: Optional[List[Tool]] = None) -> None:
        self._tools: Dict[str, Tool] = {}
        self._descriptors: Dict[str, ToolDescriptor] = {}
        self._prompt_specs: Dict[str, ToolPromptSpec] = {}
        for tool in tools or []:
            self.register(tool)

    def register(
        self,
        tool: Tool,
        descriptor: Optional[ToolDescriptor] = None,
        prompt_spec: Optional[ToolPromptSpec] = None,
    ) -> None:
        if tool.name in self._tools:
            raise ValueError(f"工具重复注册: {tool.name}")
        resolved_descriptor = descriptor or ToolDescriptor.from_tool(tool)
        resolved_prompt = prompt_spec or ToolPromptSpec.from_tool(
            tool,
            source=resolved_descriptor.source.value,
            # Registry-compatible tools historically allowed an empty
            # description. Keep those tools registrable while ensuring the
            # canonical provider spec still has a deterministic model-facing
            # description.
            fallback_description=f"Tool {tool.name}",
        )
        if resolved_prompt.name != tool.name:
            raise ValueError(
                f"ToolPromptSpec {resolved_prompt.name!r} 与 Tool.name {tool.name!r} 不一致")
        self._validate_compensation(tool.name, resolved_descriptor)
        self._tools[tool.name] = tool
        self._descriptors[tool.name] = resolved_descriptor
        self._prompt_specs[tool.name] = resolved_prompt

    def _validate_compensation(
        self,
        tool_name: str,
        descriptor: ToolDescriptor,
    ) -> None:
        contract = descriptor.side_effect
        if SideEffectKind(contract.kind) is SideEffectKind.NONE:
            return
        if not contract.compensation_tool:
            raise ValueError(
                f"工具 {tool_name} 有副作用 ({SideEffectKind(contract.kind).value})，"
                "注册时必须定义 compensation_tool")
        if not contract.compensation_idempotent:
            raise ValueError(
                f"工具 {tool_name} 的补偿函数 {contract.compensation_tool!r} "
                "必须在注册时声明为幂等（compensation_idempotent=True）")
        if contract.compensation_tool in {
            "restore_file", "request_human_compensation",
        }:
            return
        existing = self._descriptors.get(contract.compensation_tool)
        if existing is not None and not existing.side_effect.idempotent:
            raise ValueError(
                f"工具 {tool_name} 的补偿工具 "
                f"{contract.compensation_tool!r} 不是幂等工具")

    def entries(self) -> List[Tuple[Tool, ToolDescriptor]]:
        """返回按名称稳定排序的工具/描述符快照，供单轮工具池构建。"""
        return [
            (tool, self._descriptors[name])
            for name, tool in sorted(self._tools.items())
        ]

    def descriptor(self, name: str) -> Optional[ToolDescriptor]:
        return self._descriptors.get(name)

    def prompt_spec(self, name: str) -> Optional[ToolPromptSpec]:
        return self._prompt_specs.get(name)

    def prompt_entries(self) -> List[Tuple[Tool, ToolDescriptor, ToolPromptSpec]]:
        """Return sorted execution/runtime/model-facing contracts together."""
        return [
            (tool, self._descriptors[name], self._prompt_specs[name])
            for name, tool in sorted(self._tools.items())
        ]

    def get(self, name: str) -> Optional[Tool]:
        return self._tools.get(name)

    def unregister(self, name: str) -> bool:
        """移除一个工具；返回是否存在过。"""
        self._descriptors.pop(name, None)
        self._prompt_specs.pop(name, None)
        return self._tools.pop(name, None) is not None

    def unregister_prefix(self, prefix: str) -> int:
        """移除所有以 prefix 开头的工具（MCP 服务器下线/热重启用）；返回移除数。"""
        names = [n for n in self._tools if n.startswith(prefix)]
        for n in names:
            del self._tools[n]
            self._descriptors.pop(n, None)
            self._prompt_specs.pop(n, None)
        return len(names)

    def names(self) -> List[str]:
        return sorted(self._tools)

    def fingerprints(self) -> Dict[str, str]:
        """Content-light semantic identity for recovery compatibility."""
        return {
            name: self._fingerprint(name)
            for name in sorted(self._tools)
        }

    def catalog_digest(self) -> str:
        return hashlib.sha256(json.dumps(
            self.fingerprints(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")).hexdigest()

    def _fingerprint(self, name: str) -> str:
        descriptor = self._descriptors[name]
        prompt = self._prompt_specs[name]
        side_effect = descriptor.side_effect
        payload = {
            "name": name,
            "descriptor_version": descriptor.version,
            "prompt_version": prompt.version,
            "source": descriptor.source.value,
            "mcp_server": descriptor.mcp_server,
            "plugin_name": descriptor.plugin_name,
            "required_feature": descriptor.required_feature,
            "execution_runtime": (
                descriptor.resolved_execution_runtime.value),
            "read_only": descriptor.read_only,
            "input_schema": dict(prompt.parameters),
            "output_schema": dict(descriptor.output_schema),
            "side_effect": {
                "kind": SideEffectKind(side_effect.kind).value,
                "replay_safe": side_effect.replay_safe,
                "idempotent": side_effect.idempotent,
                "preflight_check": side_effect.preflight_check,
                "compensation": side_effect.compensation,
                "compensation_tool": side_effect.compensation_tool,
                "compensation_idempotent": side_effect.compensation_idempotent,
                "auto_compensate": side_effect.auto_compensate,
                "idempotency_capability": (
                    side_effect.idempotency_capability),
                "idempotency_scope": side_effect.idempotency_scope,
                "authoritative_system": side_effect.authoritative_system,
                "authoritative_object_type": (
                    side_effect.authoritative_object_type),
                "authoritative_query": dict(
                    side_effect.authoritative_query),
                "operation_id_argument": side_effect.operation_id_argument,
                "operation_id_result_field": (
                    side_effect.operation_id_result_field),
                "metadata": dict(side_effect.metadata),
            },
            "descriptor_metadata": dict(descriptor.metadata),
            "implementation_digest": descriptor.implementation_digest,
        }
        return hashlib.sha256(json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()


    def execution_runtime(self) -> ExecutionRuntimePort:
        """Build the default execution router for this registry."""
        from .runtime.router import build_execution_runtime_router

        return build_execution_runtime_router(self)

    def tool_specs(self) -> List[dict[str, object]]:
        """生成统一 ToolSpec（{"name","description","parameters"}）。

        各 provider adapter 负责把它转成自己的 wire 格式
        （OpenAI: function.parameters / Anthropic: input_schema）。
        """
        return [
            self._prompt_specs[name].as_tool_spec()
            for name in sorted(self._tools)
        ]
