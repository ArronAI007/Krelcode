# Feature Specification: Harness 第三阶段 — 可证明性与并发正确性

**Feature Branch**: `002-phase3-hardening`

**Created**: 2026-12-04

**Status**: Draft

**Input**: 用户描述："Krelcode 功能面已到第二阶段，下一步应补可证明性：写入冲突、沙箱降级可见、仓库级评测、span 关联。"

## 背景

`specs/001-harness-baseline` 定义了"能跑通"的 P0 基线与日常可用的 P1 能力，Krelcode 已全部满足。
但对照"可运营"标准仍有四类缺口：它们不是功能缺失，而是**无法证明系统在异常/并发/退化场景下仍然正确**。

本阶段只做四件事，每件都必须有可执行断言；不新增产品表面能力。

## User Scenarios & Testing *(mandatory)*

### User Story 1 - 外部修改后不盲写 (Priority: P1)

开发者在 agent 读取文件后手动改了同一个文件；agent 继续按旧内容整文件覆盖。
系统必须拒绝这次写入，并提示重新读取，而不是静默丢弃用户改动。

**Why this priority**: 静默丢改动是 coding agent 最不可接受的失败模式，且当前 `write_file` 没有任何检测。

**Independent Test**: 直接调用 `read_file` → 外部改文件 → `write_file`，断言返回错误、文件内容仍是外部版本。

**Acceptance Scenarios**:

1. **Given** 会话内读过某文件，**When** 文件被外部修改后再 `write_file`，**Then** 写入被拒绝，错误含"重新读取"，磁盘内容不变。
2. **Given** 会话内读过某文件且文件未变，**When** `write_file`，**Then** 写入成功，并更新会话内版本记录。
3. **Given** 会话内读过某文件，**When** 外部改文件后 `edit_file`，**Then** 编辑被拒绝，磁盘内容不变。
4. **Given** 文件从未被读取，**When** `write_file` 覆盖，**Then** 保持现状（整文件替换是显式语义），不误报冲突。

---

### User Story 2 - 沙箱降级必须可见 (Priority: P1)

用户在 Windows 或缺少 bwrap 的机器上以 `--sandbox-backend auto` 启动。
系统回退到静态审计时必须明确告知，而不是让用户以为有 OS 级隔离。

**Independent Test**: 构造 `auto` 无法解析到 OS 后端的场景，断言产生降级事件/提示且退出码或横幅可见。

**Acceptance Scenarios**:

1. **Given** `auto` 且平台无可用后端，**When** 启动，**Then** 产生 `SandboxDegraded` 事件并提示实际后端。
2. **Given** 显式指定 `seatbelt`/`bubblewrap` 但不可用，**When** 启动，**Then** 启动失败并给出安装提示（保持 fail-closed）。

---

### User Story 3 - 仓库级评测可回归 (Priority: P2)

维护者想回答"这版比上版强吗"。系统需要一组固定真实仓库任务，输出 pass@1、步数、成本，
并能在 nightly/发版前比较基线。

**Independent Test**: 跑固定 10 个任务，断言报告含 pass@1 并与基线比较；任一任务回退即失败。

### User Story 4 - span 关联可直接消费 (Priority: P2)

跨进程/跨语言消费者拿到事件即可按 `span_id/parent_span_id` 组树，不需要复刻 Krelcode 的投影算法。

**Independent Test**: 跑一次带工具调用的任务，断言 turn/model/tool 事件的 span 链闭合，根 span 唯一。

### Edge Cases

- 读取被截断（offset/limit）后写入：版本记录必须基于完整文件，而不是返回片段。
- 读取时发生敏感信息脱敏：版本记录基于原文，避免脱敏后哈希误判。
- 文件在 `write_file` 内部读取与 rename 之间被修改：TOCTOU 仍必须拒绝。
- 两个会话读同一文件：版本记录必须会话隔离，不能互相污染。
- 沙箱降级后用户显式要求 `read-only`：降级提示不能替代权限限制。

## Requirements *(mandatory)*

### Functional Requirements

- **FR-101**: `read_file` 成功读取后必须记录该文件的完整内容摘要（会话级，不进入模型上下文）。
- **FR-102**: `write_file` 在目标已存在且会话内有版本记录时，必须先比对当前摘要；不一致返回 `conflict` 错误并保留磁盘内容。
- **FR-103**: `edit_file` 在会话内有版本记录时必须做同样比对；已有 TOCTOU 快照校验不得移除。
- **FR-104**: 写入/编辑成功后必须更新版本记录；失败不得更新。
- **FR-105**: 版本记录必须按会话隔离，不得跨 `AgentLoop` 实例共享。
- **FR-106**: 冲突错误必须可操作：说明"文件已被外部修改"并提示重新读取，不暴露文件正文。
- **FR-107**: `auto` 无法解析到 OS 级后端时，必须产生 `SandboxDegraded` 事件并暴露实际后端。
- **FR-108**: 显式请求不可用的后端必须 fail-closed，给出安装/平台提示。
- **FR-109**: 必须提供固定仓库任务集与 `pass@1` 报告；报告可按版本比较并失败于回退。
- **FR-110**: turn/model/tool 事件必须直接携带可组树的 `span_id` 与 `parent_span_id`，根 span 唯一。

### Key Entities

- **FileVersion**: `path` + `digest` + `recorded_at`；会话级、内容不入上下文。
- **SandboxDegradation**: `requested_backend` + `effective_backend` + `reason`；进入事件流。
- **EvalTask**: `id` + `repo_fixture` + `instruction` + `verify`；固定、可复现。
- **EvalReport**: `suite_version` + `pass_at_1` + `steps` + `cost`；与基线可比。

## Success Criteria *(mandatory)*

- **SC-101**: 外部修改后 `write_file`/`edit_file` 误覆盖次数为 0；未读文件正常写入不受影响。
- **SC-102**: 所有沙箱降级路径 100% 产生可见事件；显式不可用后端 100% fail-closed。
- **SC-103**: 固定任务集 nightly 可跑完，报告 pass@1 并与基线比较，回退即红。
- **SC-104**: 事件 span 链闭合率 100%，根 span 唯一；跨进程消费者无需投影算法。

## Assumptions

- 第三阶段不新增前端、不新增模型供应商、不扩展 MCP 生态。
- 评测任务集规模先做 10–20 个，放在 `benchmarks/`，不引入外部数据集依赖。
- 沙箱后端在 Linux/macOS 为 seatbelt / bubblewrap / container / static；
  Windows 提供**显式 opt-in** 的 AppContainer（已在 Windows CI 验证，见
  `evidence/appcontainer-windows.md`；fail-closed），`auto` 仍保持 static 并发出降级事件。
