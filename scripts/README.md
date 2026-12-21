# scripts/

仓库内的一次性/门禁脚本。验证命令的权威清单仍是
[`AGENTS.md`](../AGENTS.md) §1；这里只登记每个脚本的用途与脚本自身约定。

## 约定

- Python 脚本以 `#!/usr/bin/env python3` 开头且带可执行位；shell 脚本以
  `#!/usr/bin/env bash` 开头且带可执行位。
- 需要在本进程 import 仓库代码的脚本，统一 `from _bootstrap import ensure_repo_paths`
  后调用 `ensure_repo_paths()`（同时把仓库根与 `src/` 放进 `sys.path`），不要在脚本里
  各写一份 `sys.path.insert`。
- 只对子进程传 `PYTHONPATH=src` 的脚本（例如 `capture_tui.py`）不需要引导，但必须在
  子进程环境里显式设置 `PYTHONPATH`。
- 脚本同样受 `python -m ruff check`（致命规则）约束；有测试的脚本在 `tests/test_scripts.py`。

## 脚本清单

| 脚本 | 用途 | 需要外部依赖 |
|------|------|--------------|
| `check_architecture_ratchet.py` | 对比基线提交，拒绝体积/环等架构预算上涨（交付门禁） | 无 |
| `check_compatibility_facades.py` | 校验兼容门面退休政策与事实清单（交付门禁） | 无 |
| `harness_smoke.sh` | 最小离线闭环冒烟：`--mock` 跑完一次 tool-call 循环 | 无（不联网、不需要 API key） |
| `capture_tui.py` | 用真实 pty 抓取 TUI 渲染帧，支持前后 diff（见 docs/architecture-maintenance.md §9.4） | 无（POSIX pty） |
| `real_acceptance.py` | 真模型端到端验收，7 个阶段各自 PASS/FAIL（见 BUILD.md §5） | 需要 Provider API key |
| `check_frontends.sh` | 可选门禁：TypeScript SDK 与 editors（VS Code/shared）的 npm ci + test + typecheck + build（见 BUILD.md §6） | Node >= 22.6 / npm / 安装依赖网络 |
| `memory_mcp.py` | 只读 MCP stdio server：暴露 MEMORY.md 索引/主题/`memory_search` 资源与工具；`memory_propose` 仅写候选队列（`--read-only` 禁用） | 无 |

`_bootstrap.py` 不是入口脚本，仅提供共享的 `ensure_repo_paths()`。
