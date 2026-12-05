# Windows 测试可移植性状态

Windows Runner 上 `AppContainer` 集成是**阻塞门禁**；`full test suite` 目前是
**已登记的非阻塞门禁**，因为它暴露的是仓库既有的 POSIX 测试假设，不是产品
回归。两者在 CI 中分开命名，避免把平台债务误读成功能失败。

## 已阻塞验证（绿）

`Run AppContainer integration (Windows only)`：

```bash
KRELCODE_TEST_APPCONTAINER=1 python -m pytest -q -s \
  tests/test_appcontainer_backend.py -k "capabilities or runs_command"
```

证据见 [`specs/002-phase3-hardening/evidence/appcontainer-windows.md`](../specs/002-phase3-hardening/evidence/appcontainer-windows.md)。

## 非阻塞：Windows full suite 失败分组

来自 CI 分块运行（每 30 个测试文件一块）的 `FAILED` 清单，按根因归类：

| 组 | 代表文件 | 根因 |
|---|---|---|
| POSIX shell 命令 | `test_acceptance.py`、`test_e2e_shell.py`、`test_shell_jobs.py`、`test_hooks.py`、`test_autocommit.py`、`test_durable_tasks.py` | 用例直接使用 `sh`、`printf`、`sleep`、`kill`、`&&`、here-doc |
| Unix 域套接字 / 信号 | `test_daemon_p0_4.py`、`test_session_controller.py` | `AF_UNIX`、`SIGTERM` 语义 |
| 文件模式 / 只读位 | `test_file_security.py`、`test_skill_release.py`、`test_editor.py` | `chmod`、只读文件、原子替换语义 |
| 路径/换行差异 | `test_e2e_files.py`、`test_checkpoint.py`、`test_harness_baseline.py` | 已修：`read_file` 改用与 write/edit 相同的原始读取计算摘要 |
| 代码图并发快照 | `test_code_graph.py`、`test_derived_view_consistency.py` | `FileChangedError: 文件读取期间发生变化`，需单独排查 Windows 文件时间戳/写入时序 |
| 环境/子进程假设 | `test_mcp_supervisor.py`、`test_step117_prompt_release_pipeline.py` | 依赖 `sh` 包装脚本或固定 PATH |
| 时间/调度假设 | `test_gateway_reliability.py`、`test_evaluation_control.py` | 墙钟/事件循环时序在共享 Runner 上不稳定 |

## 处理原则

1. **不要用 `continue-on-error` 掩盖 AppContainer**；它保持阻塞。
2. Windows 全量 suite 的非阻塞只是临时状态；每清掉一组，就在
   `AGENTS.md` 的验证表里收紧。
3. 优先修产品代码可移植性（如摘要一致性、路径处理），再给纯 POSIX 测试加
   `skipif(os.name == "nt")`；两者不要混在一个提交。
4. 新增测试默认必须在 Windows 可收集（`pytest --collect-only` 不因 `pty`/
   `fcntl`/`AF_UNIX` 导入失败）。

## 复现

```bash
# Windows 上分块跑，避免单个挂起用例带走整轮
python -m pytest -q -p no:cacheprovider --timeout=90 tests/test_*.py
```

CI 使用 30 文件一块、每块独立进程，并把 `FAILED` 摘要写成 annotation。
