# Tasks: Harness 第三阶段 — 可证明性与并发正确性

**Input**: [spec.md](./spec.md)

**组织方式**: 按缺口分组；G4（写入冲突）优先，因为它是唯一会静默丢数据的缺口。

## Phase 1: G4 — 外部修改后不盲写（P1）

**Goal**: 会话内读过的文件被外部修改后，写入/编辑必须拒绝并提示重新读取。

**Independent Test**: `python -m pytest -q tests/test_phase3_file_conflicts.py`

- [x] T001 在 `contracts/tool.py` 增加 `FileVersionRegistryPort` 与 `ToolServices.file_versions`（只放 Protocol，无 IO）
- [x] T002 新增 `tools/runtime/file_versions.py::InMemoryFileVersionRegistry`（线程安全、按会话实例化）
- [x] T003 在 `agent/turn/assemble/runtime_services.py` 为每个 `AgentLoop` 注入独立 registry；`session/controller.py` 重建 `ToolServices` 时保留
- [x] T004 `read_file` 记录完整原文摘要；`write_file` / `edit_file` 比对并返回可操作的冲突错误；成功写入后更新记录
- [x] T005 新增 `tests/test_phase3_file_conflicts.py`：外部修改、未变可写、未读可覆盖、TOCTOU、双会话隔离、端到端 step gate
- [x] T006 在 `docs/request-lifecycle.md` §6 增加 fail-closed 条目

**Checkpoint**: 7 条断言通过；未读文件的整文件替换语义不变

---

## Phase 2: G1 — 沙箱降级可见（P1）

- [x] T007 定义 `SandboxDegraded` 事件（`requested_backend` / `effective_backend` / `reason`）
- [x] T008 `auto` 回退 `static` 时发事件；启动横幅与 `doctor` 输出实际后端
- [x] T009 显式请求不可用后端保持 fail-closed，补安装提示断言
- [x] T010 新增 `tests/test_sandbox_degradation.py`

---

## Phase 3: G3 — 事件 span 链（P2）

- [x] T011 turn/model/tool 事件在生成时填 `span_id` / `parent_span_id`，根 span 唯一
- [x] T012 `observability/semantic_trace.py` 改为只投影、不补造
- [x] T013 新增 `tests/test_event_span_chain.py`，断言跨进程消费者可直接组树

---

## Phase 4: G2 — 仓库级评测（P2）

- [x] T014 在 `benchmarks/` 增加 10–20 个固定真实仓库任务（修 bug / 加测试 / 重构）
- [x] T015 实现 `pass@1` / 步数 / 成本报告，支持与基线版本比较
- [x] T016 接入 nightly，回退即红；报告落盘可追溯

---

## Dependencies

- G4 无依赖，最先做
- G1 依赖现有 `safety/sandbox.py` 的 `_detect_backend`
- G3 依赖 `core/events.py` 的 trace 字段，不改变事件类
- G2 依赖现有 `benchmarks/` runner，可独立推进

## 完成标准

- 每个 Phase 有独立测试文件，失败能定位到具体缺口
- 不新增产品表面能力；不抬 001 基线
- G1/G3 完成后回填 `docs/request-lifecycle.md` 与 `docs/agent-observability.md`

---

## Phase 5: 交付补强（follow-up）

- [x] T017 live 模式：`resolve_live_settings` 解析配置/环境，`--mode live` 注入真实 provider，缺 key 退出码 2
- [x] T018 live 与 scripted 分开报告：`mode` 字段 + `--report` 落盘；scripted 基线不受影响
- [x] T019 Windows 明确声明不支持 OS 级隔离（AppContainer/Job Object 未实现），新增 `[sandbox].require_os_isolation` 降级即失败
- [x] T020 CONFIG.md 更新 Windows 声明与 `require_os_isolation`
- [x] T021 CI `harness-baseline` 增加 macOS 矩阵（ubuntu + macos）
- [x] T022 nightly 增加 opt-in live coding eval（workflow_dispatch 输入，产物随 .nightly 上传）


---

## Phase 6: Windows AppContainer（实验，显式 opt-in）

- [x] T023 `safety/appcontainer_win.py` + `appcontainer_launcher`：per-workspace profile、ACL 合并授权、`CreateProcessW` + `SECURITY_CAPABILITIES`，任何 Win32 失败返回 126（fail-closed）
- [x] T024 `AppContainerSandbox`：复用 static 审计与环境清洗，仅替换最终 argv；`rebind` 不丢隔离
- [x] T025 显式后端接入（CLI choices / builder / doctor / CONFIG），`auto` 不启用；Windows CI 步骤设置 `KRELCODE_TEST_APPCONTAINER=1` 跑集成测试
- [x] T026 在真实 Windows 上验证 profile/ACL/管道行为并冻结证据：见 [evidence/appcontainer-windows.md](evidence/appcontainer-windows.md)（**后续决定移除 Windows 支持，证据仅存档**）
