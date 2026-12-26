# Tool Catalog Control Plane

团队控制面通过 `krelcode.execution.tools.catalog_control.ToolCatalogControlPlane` 管理工具目录，
它不是模型工具，不会出现在 provider tools list 中。

```python
from krelcode.execution.tools.catalog_control import ToolCatalogControlPlane

control = ToolCatalogControlPlane(
    loop.registry,
    trust_store=loop.dependencies.tool_definition_trust,
    profile="standard",
    loaded_tools=loop.tool_profile or (),
    policy_path=".krelcode/tool-policy.json",
)
snapshot = control.snapshot()
control.trust("read_file", approved_by="local-review")
control.revoke("plugin__demo__exec")
```

快照包含：

- profile / packs / loaded tools
- catalog version 和 digest
- 每个工具的 source/version/fingerprint/read_only/tier
- trust status

团队硬策略来自 `[tools] allowlist` / `denylist`，支持 glob，并在构建 registry 时移除
不在允许列表中的工具；profile 只决定初始加载面，不删除完整目录。

控制面策略是可选的原子 JSON 持久化文件（`policy_path`）：profile、packs、allowlist、
denylist 在 `set_*` 后立即落盘，下一次构造控制面时恢复。它不写入模型上下文，也不注册
为模型工具。
