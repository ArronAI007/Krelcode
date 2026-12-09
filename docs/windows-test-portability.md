# Windows 支持已移除

Krelcode 的历史 CI 曾在 `windows-latest` 上跑测试，但仓库的大量行为依赖 POSIX
语义（shell、`fcntl`、`AF_UNIX`、文件模式、进程组信号）。维护两套语义的成本高于收益，
因此决定：

- **受支持平台：macOS、Linux**；
- Windows 不再进入 CI 矩阵；
- `entrypoints` 在 Windows 上直接返回 2，并提示平台不受支持；
- 不新增 Windows-only 修复或兼容层。

## 保留的历史资产

- `safety/appcontainer_win.py`、`appcontainer_launcher.py`、`appcontainer_sandbox.py`
  保留为历史实现，不再验证、不再宣传；CLI 不再提供 `appcontainer` 选项。
- 旧证据在本地 `specs/002-phase3-hardening/evidence/appcontainer-windows.md`（不入库），仅作记录。

## 对贡献者的要求

- 测试不得新增 `pty` / `fcntl` / `AF_UNIX` 的顶层导入而不做平台守卫；
- 文档和 README 不再声明 Windows 支持；
- 如果未来恢复 Windows 支持，必须先重新引入 Windows CI，并一次性清掉 POSIX 假设。
