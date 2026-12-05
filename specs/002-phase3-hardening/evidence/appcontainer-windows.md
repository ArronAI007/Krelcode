# AppContainer Windows CI 验证证据（历史）

> **状态：Windows 支持已于后续提交移除。** 本文仅记录当时的验证结果，
> 不再代表当前支持范围；当前平台为 macOS / Linux。见
> [`docs/windows-test-portability.md`](../../../docs/windows-test-portability.md)。

**结论**：opt-in 的 Windows AppContainer 后端已在真实 `windows-latest` Runner 上通过
集成测试；`auto` 仍保持 static，不改变默认安全姿态。

## 最新全绿运行

| 项目 | 值 |
|---|---|
| Commit | `ed42f4a` |
| Run | [47473953525](https://github.com/ArronAI007/Krelcode/actions/runs/47473953525)（overall **success**） |
| Python 3.11 / windows-latest | [job 145528862256](https://github.com/ArronAI007/Krelcode/actions/runs/47473953525/job/145528862256)：AppContainer 步骤 success |
| Python 3.12 / windows-latest | [job 145528862127](https://github.com/ArronAI007/Krelcode/actions/runs/47473953525/job/145528862127)：AppContainer 步骤 success |

Windows full suite 现为 **tracked non-blocking**（POSIX 测试债务见
`docs/windows-test-portability.md`）；AppContainer 步骤是阻塞门禁。

## 首次通过证据

| 项目 | 值 |
|---|---|
| Workflow | CI |
| Commit | `729de63` |
| Run | [47465281980](https://github.com/ArronAI007/Krelcode/actions/runs/47465281980) |
| 步骤 | `Run AppContainer integration (Windows only)`（step 9） |
| 环境变量 | `KRELCODE_TEST_APPCONTAINER=1` |

| Job | Python | 步骤结论 |
|---|---|---|
| [145500418561](https://github.com/ArronAI007/Krelcode/actions/runs/47465281980/job/145500418561) | 3.11 / windows-latest | **success** |
| [145500418459](https://github.com/ArronAI007/Krelcode/actions/runs/47465281980/job/145500418459) | 3.12 / windows-latest | **success** |

同一次运行中两个 Windows job 的 `Run full test suite` 失败，原因是仓库既有的
Windows 测试可移植性问题（POSIX 命令/路径假设），与本步骤无关；AppContainer
步骤本身是绿的。

## 通过的具体用例

命令：

```bash
python -m pytest -q -s tests/test_appcontainer_backend.py \
  -k "capabilities or runs_command"
```

- `test_appcontainer_capabilities_claim_os_isolation`
  - backend=`appcontainer`，`filesystem_isolation=True`，`network_isolation=True`
- `test_appcontainer_runs_command_in_workspace`
  - 在 AppContainer 内执行 `echo ... > inside.txt`，退出码 0，文件内容正确

这覆盖了 profile 创建、SID/DACL 合并授权、`CreateProcessW` +
`SECURITY_CAPABILITIES`、stdout/stderr 继承与退出码转发。

## 边界与已知限制

1. 后端仍是 **显式 opt-in**：`--sandbox-backend appcontainer`；`auto` 在 Windows
   继续回退 static，并发出 `SandboxDegraded`。
2. 本证据只证明 AppContainer 步骤通过；Windows full suite 仍有独立的平台兼容
   债务（不在本阶段范围）。
3. 失败时 launcher 返回 126（fail-closed），不会退回无隔离执行。

## 复验

1. 在 Windows 10+、Python 3.11/3.12 上安装 dev 依赖；
2. 设置 `KRELCODE_TEST_APPCONTAINER=1`；
3. 运行上面的 pytest 命令；
4. 预期 2 passed。

CI 已把该命令固定在 `windows-latest` 的 `Run AppContainer integration (Windows only)`
步骤中。
