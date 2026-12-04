# Quickstart: 如何验证一个 harness 是否满足基线

**目的**：拿到任意实现（Krelcode 或自研），用 12 步判断它是否达到 P0 基线。
每步都给出"操作 → 期望 → 不通过时说明什么"。

## 0. 准备

- 一个临时工作区（含 1–2 个源文件与一个可运行的测试命令）
- 一个脚本化/离线的模型替身（不联网、不消耗额度）
- 60 秒内可完成的验证时间

## 12 步验证

| # | 操作 | 期望 | 不通过说明 |
|---|---|---|---|
| 1 | 用离线模型替身提交"读取文件并总结" | 只产生读取类工具调用，无写入 | 工具权限声明缺失或默认过宽 |
| 2 | 提交"修改文件" | 执行前出现审批请求，文件未变 | 默认允许，安全基线不达标 |
| 3 | 批准"仅本次"，再次提交同一修改 | 再次出现审批请求 | 授权被复用，单次语义缺失 |
| 4 | 两个并发调用消费同一授权 | 恰好一个成功，另一个冲突 | 消费非原子 |
| 5 | 审批等待中终止上游进程 | 等待在超时内返回取消 | 等待无出口，会挂起 CI |
| 6 | 让工具返回错误（不存在路径） | 错误作为工具结果回填，循环继续 | 错误被抛穿或静默吞掉 |
| 7 | 让模型输出非法 JSON 参数 | 工具收到结构化错误，原文保留 | 参数解析崩溃或丢信息 |
| 8 | 注入 10 倍于窗口的工具输出 | 请求不超预算，大输出有落盘引用 | 上下文无预算或截断策略 |
| 9 | 连续两次装配上下文 | 静态前缀字节一致 | 前缀不稳定，缓存失效 |
| 10 | 检查事件序列 | 工具开始/结束配对，含状态与耗时 | 事件模型缺字段 |
| 11 | 订阅者抛异常 | 主链继续，出现订阅者失败事件 | 订阅者能拖垮主循环 |
| 12 | 检查点后强制终止并恢复 | 回到最后检查点，未确认副作用待对账 | 恢复会重放副作用 |

## Krelcode 上的具体命令

```bash
# 安装（开发态）
python -m pip install -e ".[dev]"

# 离线跑一次单轮任务（无需 API key）
krelcode --mock --workspace /tmp/harness-demo \
  -m "读取 README.md 并总结项目结构"

# 带恢复语义的会话
krelcode --mock --workspace /tmp/harness-demo --resume latest -m "继续上一步"

# 只看审批行为：只读权限模式
krelcode --mock --workspace /tmp/harness-demo --permission-mode read-only \
  -m "把 README.md 的第一行改成 hello"
```

## 基线套件（P0，目标 ≤60s）

```bash
# 基线一致性 + US1/US2 闭环断言（本规格新增）
python -m pytest -q tests/test_harness_baseline.py

# CLI 入口冒烟（离线，不需要 key）
scripts/harness_smoke.sh

# 最小闭环
python -m pytest -q tests/test_e2e_files.py tests/test_e2e_shell.py tests/test_agent_loop.py

# 结构性门禁
python -m pytest -q tests/test_architecture.py tests/test_contracts_purity.py \
  tests/test_turn_phases.py tests/test_compatibility_facades.py

# 类型
python -m mypy
```

## 判断标准

- 12 步全部通过 → 满足 P0 基线，可作为参考实现。
- 第 1–7 步任一失败 → 连 MVP 都不成立，先补主链。
- 第 8–9 步失败 → 能跑但不可日常使用，归入 P1。
- 第 10–12 步失败 → 不可审计/不可恢复，归入 P1，但必须在对外发布前修复。

## 对新实现的建议顺序

1. 先做 `core`：事件、消息、token 估算、路径与配置所有权。
2. 再做 `contracts`：只放 DTO 与纯函数，先写端口 Protocol。
3. 然后 `llm` 适配器 + 6 个内置工具 + `turn` 四阶段。
4. 接着 `safety` 审批（默认拒绝、单次消费）。
5. 最后 `session` 事件日志与检查点，以及 `bootstrap` 组装根。
6. 前端从"只订阅事件"的最小 CLI 开始，不要先做 TUI。
