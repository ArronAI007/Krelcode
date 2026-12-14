# Windows 支持已移除

Krelcode 的历史 CI 曾在 `windows-latest` 上跑测试，但仓库的大量行为依赖 POSIX
语义（shell、`fcntl`、`AF_UNIX`、文件模式、进程组信号）。维护两套语义的成本高于收益，
因此决定：

- **受支持平台：macOS、Linux**；
- Windows 不再进入 CI 矩阵；
- `entrypoints` 在 Windows 上直接返回 2，并提示平台不受支持；
- 不新增 Windows-only 修复或兼容层。

## 已删除的历史资产

- `safety/appcontainer_win.py`、`appcontainer_launcher.py`、`appcontainer_sandbox.py`
  **已删除**。它们只在 `sys.platform == "win32"` 下可达，而 Windows 不受支持，
  保留的代价是 600+ 行永不执行的代码，以及"以为开了 OS 隔离、其实只做了静态审计"
  的误导风险。
- 显式配置 `--sandbox-backend appcontainer` / `[sandbox].backend = "appcontainer"`
  现在直接失败，报错给出可用后端（`safety/sandbox_degradation.py` 的
  `removed_backend_reason`）；不会静默回退到 `static`。
- 旧证据仅存档于 `specs/002-phase3-hardening/evidence/appcontainer-windows.md`。

## 对贡献者的要求

- 测试不得新增 `pty` / `fcntl` / `AF_UNIX` 的顶层导入而不做平台守卫；
- 文档和 README 不再声明 Windows 支持；
- 如果未来恢复 Windows 支持，必须先重新引入 Windows CI，并一次性清掉 POSIX 假设。
