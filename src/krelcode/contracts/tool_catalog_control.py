"""Transport-neutral local tool-catalogue control plane port."""

from __future__ import annotations

from typing import List, Mapping, Optional, Protocol, Tuple

from ..core.tool_prompt import ToolPromptSpec
from .tool import Tool, ToolDescriptor
from .tool_execution import ExecutionRuntimePort


class ToolCatalogControlPort(Protocol):
    """Operations exposed by the local control plane to adapters/UI."""

    def snapshot_dict(self) -> Mapping[str, object]: ...

    def policy_dict(self) -> Mapping[str, object]: ...

    def update_policy(self, values: Mapping[str, object]) -> Mapping[str, object]: ...

    def trust(self, name: str, *, approved_by: str = "webui") -> bool: ...

    def revoke(self, name: str) -> bool: ...




class ToolRegistryPort(Protocol):
    """Port describing the tool registry surface consumed by the agent loop."""

    def register(
        self,
        tool: Tool,
        descriptor: Optional[ToolDescriptor] = None,
        prompt_spec: Optional[ToolPromptSpec] = None,
    ) -> None: ...

    def entries(self) -> List[Tuple[Tool, ToolDescriptor]]: ...

    def descriptor(self, name: str) -> Optional[ToolDescriptor]: ...

    def prompt_spec(self, name: str) -> Optional[ToolPromptSpec]: ...

    def prompt_entries(
        self,
    ) -> List[Tuple[Tool, ToolDescriptor, ToolPromptSpec]]: ...

    def get(self, name: str) -> Optional[Tool]: ...

    def unregister(self, name: str) -> bool: ...

    def unregister_prefix(self, prefix: str) -> int: ...

    def names(self) -> List[str]: ...

    def fingerprints(self) -> dict[str, str]: ...

    def catalog_digest(self) -> str: ...

    def tool_specs(self) -> List[dict[str, object]]: ...

    def execution_runtime(self) -> ExecutionRuntimePort: ...


__all__ = ["ToolCatalogControlPort", "ToolRegistryPort"]
