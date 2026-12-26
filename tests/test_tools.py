"""tools 层测试：注册表 schema 生成（不碰 LLM）。"""

from krelcode.execution.tools.builtin.read_file import ReadFileTool
from krelcode.execution.tools.registry import ToolRegistry


def test_registry_unified_tool_spec():
    reg = ToolRegistry([ReadFileTool()])
    # 统一 ToolSpec：不带任何 provider 专属包装，转换是 adapter 的职责
    assert reg.tool_specs() == [{
        "name": "read_file",
        "description": ReadFileTool.description,
        "parameters": ReadFileTool.parameters,
    }]
    assert reg.names() == ["read_file"]
    assert reg.get("read_file") is not None
    assert reg.get("nope") is None


def test_registry_rejects_duplicate():
    reg = ToolRegistry()
    reg.register(ReadFileTool())
    try:
        reg.register(ReadFileTool())
        assert False, "应抛出重复注册错误"
    except ValueError:
        pass


def test_registry_tolerates_legacy_empty_description():
    class LegacyTool:
        name = "legacy"
        description = ""
        parameters = {}

    registry = ToolRegistry([LegacyTool()])

    assert registry.tool_specs() == [{
        "name": "legacy",
        "description": "Tool legacy",
        "parameters": {},
    }]
