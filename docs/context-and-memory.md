# Context、Memory 与 Compact

本文说明 Krelcode 的请求上下文、分层记忆、Structured Compact、终端可观测性，以及
REPL / headless / stream-json / Python SDK 的共同语义。配置项的权威速查仍以
[`CONFIG.md`](../CONFIG.md) 为准。

## 0. P0 基线子集

本文描述的是完整能力；[`docs/harness-baseline.md`](harness-baseline.md) 的 P0 只要求其中五件事：

| P0 要求 | 本文对应章节 | 可执行断言 |
|---|---|---|
| 片段化 + 稳定度分层 | §1、§2 | `test_fragments_have_source_and_stability` |
| 装配确定性（同输入同输出） | §2 | `test_assembly_is_deterministic` |
| 静态前缀跨轮稳定 | §4 | `test_static_prefix_stable_across_turns` |
| 大输出落盘 + 引用 | §6 | `test_large_output_spilled_with_reference` |
| 单源失败隔离且可观察 | §2 | `test_source_failure_emits_warning`（`ContextWarning` 事件） |

Knowledge、分层 Memory、Structured Compact、Web/Evidence 注入属于 P1/P2，
不计入最小可运行基线，但不得破坏上述五条不变量。

## 1. 设计边界

Krelcode 把“本轮模型实际看到的上下文”拆成五个可独立检查的部分：

1. **Workspace Context**：规则、Git 状态、目录树等启动时快照；可用
   `/context refresh` 重新采集。
2. **Working Context**：当前目标、计划、读写的文件、命令、错误和决策，只属于当前
   会话任务现场，不进入长期记忆。
3. **Knowledge**：来自已同步项目/组织文档的版本化知识，按 scope、ACL、版本和
   freshness 过滤；只作为 Evidence，不进入 Instruction。
4. **Evidence**：Memory、Knowledge、Web、MCP、Tool Result 和 Retrieved Document 等观察材料。
   Memory 经作用域管理、脱敏和审核后仍只作为不可信 Evidence 注入，不升级成
   Instruction。
5. **History / Tool Results**：对话历史与工具结果；超预算时先做 Tool Microcompact，
   仍超限再做 Structured Compact。

最终的 `PromptFragmentRegistry + ContextAttachmentStore + ContextSource -> PromptAssembler
-> PromptPlan -> ProviderMessages` 装配结果会形成一个真实请求快照。稳定 Fragment（base、
项目规则等）与动态 attachment（environment/date/catalog/reminder）分开管理；每个 attachment
有固定 ID 和独立 revision，只替换发生变化的那一块。快照只包含 token 分项、来源 ID、
revision、裁剪项、缓存边界和哈希，不包含 Prompt、工具输出或密钥正文。

请求级 `PromptPlanSnapshot` 进一步记录每个 Fragment 的 `source/scope/layer/stability/
trust/tokens/cache position`、stable/volatile 来源分布、cache boundary、stable/dynamic/
full hash、工具目录 hash、Memory 命中来源、被裁剪项及原因，并与上一次真实请求做无正文
diff。`ContextPlanSnapshot` 持久化该快照，所以 `/context plan|why|cache` 可以直接解释
最近请求，而不需要重新扫描 workspace、Memory 或工具注册表。

`ProviderMessages` 同时携带显式 `SystemPromptBlocks`：连续可缓存的 Fragment 进入
`stable_system_blocks`，其余进入 `dynamic_system_blocks`，并分别计算 `stable_hash` 与
`dynamic_hash`。Anthropic 保留 block 数组，并由自适应 cache breakpoint planner 在
tools、stable system 与 messages 的最终 wire 前缀上选择不超过 Provider 上限的
`cache_control: ephemeral`；OpenAI-compatible 在 wire 阶段按 stable → dynamic 合并为一个
system message，但观测层仍保留原始 block 边界与 hash。该元数据不包含 Prompt 正文。

同一层还显式保留 `instruction_blocks` 与独立 `EvidenceChannel`。Evidence block 带
`evidence_type/scope/origin/requires_validation` 和独立 `evidence_hash`，固定不可缓存，
既不进入 stable prefix，也不进入 dynamic system。`EvidenceChannel` 记录本轮 user-turn
anchor，adapter 在 wire 阶段把它放到该 user message：OpenAI-compatible 使用兼容的 text
content，Anthropic 使用独立 text block，Gemini 使用独立 text part。工具循环的后续 step
继续复用原 anchor，不会把 Evidence 附着到 tool result，也不会创建额外 synthetic turn。
Tool Result 仍留在 `messages` 中使用 provider 原生 tool 语义；`EvidenceChannel` 只承载
Memory/Web/MCP 等待验证材料。Memory/Evidence 变化只改变 `evidence_hash` 与最终请求 digest，
不会改变 instruction 的 `stable_hash/dynamic_hash`。

来源权威分为两组，互不混用：

| 来源角色 | 允许来源 | 行为 |
|----------|----------|------|
| Instruction | Managed / User / Project / Agent Definition | 可定义行为约束；受 scope 与优先级治理 |
| Evidence | Memory / Knowledge / Web / MCP / Tool Result / Retrieved Document | 只能作为待验证材料；不能覆盖 Instruction |

Knowledge 与 Memory 分开治理：

- Knowledge 来自外部既有内容，而不是模型运行中生成的记忆。
- 默认扫描 `<workspace>/.krelcode/knowledge/**/*.md|txt|rst` 和
  `~/.krelcode/knowledge/**`，
- 每个文档可用同名 `*.meta.json` sidecar 声明 `title`、`version`、`tags`、`acl`、
  `expires_at`、`updated_at` 等元数据。
- 检索前执行 scope、ACL、tag 和 freshness 过滤；过期文档默认不注入。
- chunk 保留标题路径、父级上下文、源代码行号、代码块语言和表格标记；未变文档复用
  chunk，parser/chunker/embedding 版本变化会使对应派生索引失效。
- 配置 `[knowledge].embedding_model` 后，可用 OpenAI-compatible `/embeddings`
  端点建立 semantic 向量；BM25 与 semantic 候选通过 RRF 融合。embedding 失败时保留
  lexical 召回并在 `/knowledge` 的索引状态中报告 degraded。
- 最终排序使用确定性 rerank，综合 lexical/semantic/RRF、authority、freshness、
  scope、标题与路径匹配、代码块匹配及提示注入风险；命中保留逐项 feature breakdown。
- 影响分析类请求可按需调用只读 `code_impact`：Python AST 或 JS/TS
  tree-sitter/regex 增量抽取模块、符号、导入、引用和测试关系，配置 LSP 时再为目标
  符号补查引用。结果保留完整关系路径及每条边的文件、行号和 digest。普通知识查询
  不会构建或遍历代码图。
- 代码图可在 `.krelcode/semantics/visibility.json` 配置路径与 principal 可见性；
  过滤发生在目标选择和关系遍历之前。`code_impact` 支持 `status` 和 `rollback`
  查看或切换已持久化的当前/上一代图。
- Ontology Schema 与 AST/tree-sitter/LSP extractor 版本分别持久化。Schema migration
  先校验声明的实体/关系类型，再通过 `schema-migrate` 和 `schema-rollback` 受控切换；
  新 Schema 会在下一次分析时生成新代码图代次。
- 每次代码图分析同时返回覆盖率和失败明细，包括文件索引、内部 import、引用、测试关联、
  孤儿节点、边 Evidence 完整率，以及有界 parse/read/race issue 列表。
- Knowledge `.meta.json` 和 Memory `metadata` 可声明 `code_entities` 锚点；
  chunk/Memory/Evidence 都保留相同稳定实体 ID。支持 `module:path`、
  `symbol:path#qualified_name` 简写和结构化对象，不在本体中复制正文。
- Ontology Rule Contract 使用固定规则 ID、版本、owner 和 source。当前检查影响
  路径 Evidence 完整性、公共符号的测试关联，以及内部 import 解析；规则结果和关系
  路径共享统一 Evidence 输出，并保留 evidence ID、文件、行号、digest 与关系链。
- Knowledge、Memory metadata index 和 Code Graph 共同使用
  `DerivedViewWatermark`。读取支持 `authoritative`、`snapshot`、`derived_ok` 和
  `latest_available`；`derived_ok` 会在索引 degraded/stale 时 fail closed。
- 派生构建任务通过持久化 Outbox 记录，支持 claim、重试、worker lease 恢复和成功/
  失败/死信状态。Metrics 汇总传播延迟、索引年龄 P95/P99、outbox 深度和 stale-hit
  rate；Knowledge、Memory 与 Graph Evidence 都携带统一 `freshness_envelope`。
- `knowledge.ab_eval.evaluate_knowledge_ab` 提供 coding-agent A/B：无检索基线对比
  混合召回，报告任务成功率、来源文件召回、改对文件比例、错误修改率、工具调用、
  Token 以及 P95/P99 延迟。
- 命中结果通过 `[Evidence: Knowledge]` envelope 注入，携带 document/chunk ID、
  URI、version、digest、freshness 和来源，不允许升级为 instruction。
- `/knowledge` 查看来源与索引统计，`/knowledge refresh` 重新同步，
  `/knowledge search <query>` 查看有界命中；模型按需调用只读 `knowledge_search`。

Evidence 使用统一 `<evidence_set role="non-instruction" ...>` envelope。每个 item 带
`id/source_type/scope/kind/origin/trust/requires_validation`；正文与属性均转义，不能闭合
envelope 后伪造 system 标签。Memory 位于 `L7_MEMORY_EVIDENCE`、turn stability、动态 block，
不会进入 cacheable stable prefix。`/context why memory:scoped` 和 `/context sources` 显示
来源角色，但不输出正文。

规则不再聚合成一个 `workspace:rules`。主 Agent 与子代理共用同一套规则模型：
`managed:rules` → L0，`user:rules` → L2，`project:rules` 与请求期
`directory:rules` → L3，`agent_definition:<name>` → L4。每个 Fragment 携带
scope、优先级、入口/导入文件、issue 与覆盖关系；`/context rules` 展示生效顺序，
`/context why <rule-id>` 展示最终生效来源与冲突策略。目录规则按当前 turn 的目标路径
选择，命中后与 project rules 一起进入 L3 cacheable prefix；目录规则内容变化会更新
stable hash，但不会把后续 L4-L9 稳定块挤到动态尾部。

子代理也走同一条 `InstructionBundle → PromptFragment[] → PromptAssembler` 路径；
当前 turn 的工具目录映射到 L5，Skill Catalog 独立映射到 L6，筛选后的 inherited
memory 作为独立的 `subagent:inherited-memory` L7 Evidence Fragment 注入。
子代理不复制父级完整历史，并复用与主 Agent 相同的 cache boundary、stable/dynamic hash
和 `/context why` 诊断。

## 2. 配置

配置文件仍是 `./krelcode.toml` 或 `~/.krelcode/config.toml`：

```toml
[context]
engine = "v3"               # v3 / legacy(v2 为兼容别名)
max_tokens = 6000
include_rules = true
include_git = true
include_tree = false
tree_max_depth = 3
tree_max_entries = 150
rules_max_chars = 8000
include_directory_rules = true
rules_imports = true
rules_import_max_depth = 5
rules_import_max_files = 32

[memory]
mode = "suggest"            # off / suggest / auto
suggest_threshold = 0.55
auto_threshold = 0.80
vector_enabled = false      # 启用向量召回；默认用本地字符 n-gram 哈希嵌入
# embedding_model = "text-embedding-3-small"  # 配置后使用 OpenAI-compatible embedding；
# embedding_base_url / embedding_api_key_env / embedding_dimensions 可选
```

- `engine=v3`：默认装配路径；非 system 来源都带 `trust/origin`，Memory、Working Context
  与 Hook runtime context 只作为 `data-not-instructions` 数据注入。`legacy`（别名 `v2`）仅保留
  一个发布周期用于故障回退，未知值会安全回落到 v3。
- `mode=off`：不提取 Auto Memory 候选。
- `mode=suggest`：候选写入本地审核队列，不自动进入长期记忆；这是默认值。
- `mode=auto`：置信度达到 `auto_threshold`、不存在冲突且 feedback/project 的 Why/How 完整时
  才写入结构化长期记忆。
- `suggest_threshold` 控制候选是否值得进入审核队列；`auto_threshold` 只对 `auto`
  模式生效，不能绕过冲突检查和脱敏。

启动参数 `--no-context` 可跳过 workspace 初始快照；`--context-tokens` 和
`--no-compress` 控制请求预算与自动 compact。显式 CLI 值优先于 TOML。

## 3. `/context` 命令

```text
/context
/context detail
/context plan
/context why <fragment-id|source|memory-id|layer-id|token-source|omitted-id>
/context sources
/context attachments
/context cache
/context ledger
/context refresh
```

### `/context` 与 `/context detail`

默认 `/context` 只显示最近一次真实 provider 请求的摘要：输入/预算、模型窗口、
cache stable/volatile、工具/source 数量、Working Context 和 compact 状态。
完整 token/cache/breakpoint/ledger 诊断使用 `/context detail`。

`detail` 展示：

- 输入 token、预算、使用率、模型窗口与输出预留；
- `system/workspace/memory/history/runtime/tools/overhead` 分项；
- stable/volatile token 与 cache boundary；
- stable 与 dynamic system block 数、`cache_control` 边界、断点计划数量与策略；
- stable/dynamic/full hash，以及相对上一请求是否变化；
- 贡献 token 最多的来源；
- 实际注入的记忆条数、作用域和 token；
- 被预算或范围过滤掉的来源；
- 当请求需要压缩时，compact 的高/低水位。

如果没有真实请求快照，命令只报告历史估算值，不会为了展示而触发磁盘扫描。

### `/context plan`

展示最近一次 `PromptAssembler` / `ContextAssembly` 的机器可检查计划：

- 每个 Fragment 的 ID、source、scope、layer、stability、trust、token 和 stable/volatile 位置；
- stable/volatile 的 Fragment 数与 token，以及按 source 的分布；
- cache boundary、stable/dynamic/full hash、工具目录 hash 与工具数；
- 被 trust/scope 过滤、单文件范围过滤、空 attachment 或预算裁剪的项目及原因；
- Memory 命中条目的 ID、source、scope、kind、origin 和 token；
- 与上一真实请求相比新增/删除/变化/裁剪的 Fragment、hash 变化标志和 token 差值。

Fragment、layer、source 和 category 列表都有数量上限；超大 Context 会显示省略数量，并可用
`/context why <id>` 定向检查。所有输出均不含 Fragment、工具 Schema、history 或 Memory 正文。

### `/context why <id>`

接受以下目标：

- Prompt Fragment ID 或 source 名；
- Memory entry ID；
- Context layer ID，例如 `source:prompt`；
- source 名，例如 `prompt`、`tool_directory`；
- token source，例如 `history`；
- omitted item，例如 `workspace:tree`。

输出会解释 scope、layer、stability、trust、stable/volatile 位置、content hash、cache/compact
属性、token attribution、Memory 来源、是否出现在请求计划中以及裁剪原因；不会输出对应内容正文。

### `/context sources` 与 `/context cache`

`sources` 查看 layer 顺序、来源 token、cache 属性、source issue 和 dropped item。
`cache` 查看 stable/dynamic block 数、stable/dynamic/full hash、工具目录 hash、与上一请求
相比的 hash/flag/token 差值、`cache_control` 字符边界、断点策略/选中数与跳过数、显式缓存
段数量，以及各 segment 的 token/字符/稳定性/累计 token/哈希。Anthropic 使用
`adaptive-prefix-v1`：稳定 system/tools 作为锚点，最新消息作为移动 frontier，剩余槽位给
历史中段 checkpoint；候选累计前缀低于模型最小缓存长度时跳过该断点，dynamic system 仍计入
后续消息前缀。OpenAI-compatible 只合并 wire
system message，不会丢失这组边界元数据。`/context cache` 从最近 `PromptPlan` 列出包含
attachment 在内的 stable/volatile Fragment；`/context attachments` 则列出动态附件的 kind、
revision、generation、layer 与 token，均不输出正文。

### `/context ledger`

`ledger` 把一个真实 Provider 请求的分散身份合并成同一条内容无关记录：

- `stable_hash`、`dynamic_hash`、`instruction_hash`、`evidence_hash`；
- `tool_catalog_hash`、attachment generation/revision 和 semantic 指纹；
- compact checkpoint、Working Context sequence、Memory evidence IDs；
- `history_digest`、Provider wire payload digest 与最终 `complete_request_hash`；
- 相对上一真实请求的 `cache_miss` 原因：stable/instruction、tool catalog、environment
  attachment、Memory/Evidence、history、Working Context、compact checkpoint 或 provider/model；
- Resume 后的 `restored_from_checkpoint_id` 与 invalidation 原因；
- 子代理的 parent/policy instruction hash 以及 `match/mismatch/not-applicable`。

该记录只保存 hash、ID、revision、sequence 和布尔归因，不保存 Prompt、消息、工具 Schema、
Memory 或请求体正文。`wire_fidelity=exact` 时 Provider digest 来自实际 wire body；旧 Provider
没有 `prepare_request` 时标记为 `estimated`，仍保留可比较的完整 identity hash。Ledger 随
`ContextPlanSnapshot` 进入 checkpoint，因此 `/rewind`、`/fork`、`/resume` 后仍能解释原请求
现场；下一次真实请求会与恢复记录比较并产生新的 cache-miss diff。

### `/context refresh`

重新读取目录树、Git 状态和规则文件。规则变化才更新稳定 Fragment；Git/tree 变化只替换
`environment_snapshot/environment_delta` attachment，Skill/Agent/MCP catalog 也各自使用独立
attachment。它不会重写持久 history；下一真实模型请求会使用新快照。TUI 刷新本身不会触发该扫描。

## 4. TUI Context 面板

`Ctrl-O` 聚焦面板，切到 `Context`。该面板只读取 `SessionViewState` 与已缓存摘要：

- provider 请求的输入/预算、wire 保真度与模型窗口；
- system/workspace/runtime/history/tools/overhead token；
- stable/volatile token、stable/dynamic block 数、cache 模式和 stable hash 是否变化；
- Context source/fragment/tool schema 数量；
- Memory 总条数、本请求命中条数、注入 token；
- 被裁剪来源的预览；
- Tool Microcompact 次数与节省 token；
- Structured Compact generation、来源、节省 token、checkpoint 与水位。

高频 panel redraw 不得重新扫描 Memory 或工作区文件。Memory 面板使用初始化、Memory 写入
或 `/memory` 命令后的缓存快照；真实请求事件只更新轻量计数。

## 5. `/memory` 命令

```text
/memory
/memory list [user|project|session]
/memory scopes
/memory show <id>
/memory trace <memory-id|candidate-id>
/memory access
/memory metrics
/memory health
/memory integrity [user|project|session] [--quarantine]
/memory add <text> [--scope user|project|session]
             [--type user|feedback|project|reference]
             [--why <原因>] [--how <应用方式>] [--topic <主题>]
             [--sensitivity public|internal|confidential|restricted]
             [--valid-from <ISO|epoch>] [--valid-to <ISO|epoch>]
/memory invalidate <id> [--at <ISO|epoch>] [--reason <说明>]
/memory correct <id> <text> [--why <原因>] [--how <应用方式>] [--reason <说明>]
/memory classify <id> <public|internal|confidential|restricted>
/memory add <user|project|session> <text>       # 旧语法仍兼容
/memory search <query> [--scope <scope>] [--as-of <ISO|epoch>]
/memory pin <id>
/memory unpin <id>
/memory forget <id> [--mode hard_delete|quarantine] [--dry-run] [--reason <说明>]
/memory remove <id>                             # forget 的兼容别名
/memory reap [--dry-run] [--scope <scope>] [--allow-hard-delete --confirm-hard-delete]
/memory revoke <id> [reason]
/memory restore <id>
/memory mode [off|suggest|auto]
/memory review [pending|accepted|rejected|superseded|all]
/memory review accept|reject <id>
/memory migrate [user|project|session]
/memory export [user|project|session] [<path>]
```

`/memory export` 把所选作用域的已确认记忆渲染成一份自包含 Markdown（按
user → project → session 分组，保留 `Why` / `How to apply`，超过 200,000 字符时
截断并说明），默认写到 `.krelcode/exports/memory-<ts>.md`。它面向审阅与跨工具
共享；JSONL（`entries.jsonl`）仍是唯一权威，删改导出文件不会丢数据。
`/memory trace` 读取 `.krelcode/memory/lineage.jsonl` 的内容无关生命周期记录，
串起 candidate、写入、召回注入、固定和后续治理动作。每条记录都是独立的
`record_type="memory_operation"` 结构化记录（不混入普通日志），包含
`operation`（read/write/delete/candidate/governance）、`trace_id/span_id/parent_span_id`、
`turn_id/step`、`session_id/run_id/task_id/agent_id`、`source`、`confidence`、
`ttl_seconds/valid_to/expires_at`、memory/candidate ID、scope、kind、revision、
principal、request hash 和 action，但不包含记忆正文；candidate 事件可通过接受时写入的
bridge 自动关联到最终 memory ID。读操作（上下文注入、`memory_search`、`/memory
list/show/search` 等）也会记录 read 记录；每次 write/delete 都带 Trace 与步骤上下文。
lineage 文件权限目标为 `0600`，边界为最近 20,000 条记录；失败/阻断操作
（tombstone blocked、revision/permission/storage failure）也以 `write_failed/
write_blocked/delete_failed/delete_blocked` 记录 `error_type/status/retryable`，append
使用跨进程锁；user scope 操作同时镜像到 `~/.krelcode/memory/lineage.jsonl`，跨 workspace
归集。

遗忘边界：`/memory forget` 执行硬删除时同时写入 Tombstone，并从当前 scope JSONL、
metadata index、MEMORY.md/topics 移除；若条目带派生 `derived_from`，按删除计划级联。
删除结果会在 `plan.evidence["deletion"]` 中记录 `deletion_id/mode/status/tombstone_ids/
purge/residual_stores`，其中 `purge` 尽力清理 `.krelcode/exports/memory-*.md`、
`candidates.jsonl`、`dream.jsonl` 与 `entries.jsonl.bak-*` 中匹配的正文/摘要；
会话历史、context checkpoint、workspace snapshot 不静默改写，作为 residual stores
显式报告。`--dry-run` 只生成计划不改状态；`--mode quarantine` 只隔离可从
`/memory restore` 恢复；`/memory reap` 手动触发生命周期 decay/archive/quarantine/
delete（hard delete 仍需显式 `--allow-hard-delete --confirm-hard-delete`）。

Memory `AssetEnvelope.sensitivity` 现在参与真实召回过滤。无显式
`MemoryAccessGrant` 时保留本地默认的 scope/identity 规则；存在 capability grant
时，`scopes/memory_types/sensitivities/memory_ids` 都是 fail-closed 允许列表。
Agent Definition 可用 `memory-read`、`memory-scopes`、`memory-types`、
`memory-sensitivities`、`memory-ids` 声明更窄的读取范围。子代理 grant 必须被父级
包含，不能扩大 scope、type、sensitivity 或 ID 集合。

Memory 变更事件携带 `index_latency_ms`：从权威 JSONL 变更开始，到元数据索引与
Markdown 视图完成刷新为止。撤权、删除和隔离使用同一指标作为传播延迟。
`/memory metrics` 从 lineage 汇总 write-index 与 revoke/delete visibility 的
样本数、P50、P95、P99 与 max；召回评测报告同时提供 P50/P95/P99/max 延迟。

### Coding-agent Memory A/B 评测

`session.memory_ab_eval` 提供可注入真实 Agent 执行器的 A/B 评测：

- baseline 不接收任何 Memory；
- treatment 只接收经过 scope、identity、sensitivity 和 capability grant 过滤的
  Memory；
- 同一 `case_id` 分别执行，执行器可返回任务 `success`、工具调用数、token 和延迟；
- 报告给出任务成功率与 uplift points、禁用事实污染率、检索 recall、平均 token、
  平均工具调用和 P95/P99 延迟；
- `coding_agent_memory_ab_suite()` 内置测试命令、包管理器、架构约束、历史故障、
  代码偏好和废弃 API 六类 coding-agent 对照场景。

报告可通过 `MemoryABComparisonReport.write(path)` 原子生成 JSON。评测不能只报告
Memory 命中数量或“记住了更多内容”，必须以任务成功和污染/成本变化作为结论依据。

`add` 默认写入 `project`、语义类型 `reference`，可用 `--valid-from/--valid-to` 声明事实有效期；
`/memory invalidate <id>` 关闭有效期（保留 revision 与审计，不物理删除）。`/memory search --as-of`
与只读工具 `memory_search(as_of=...)` 支持按历史时点召回，默认只返回当前有效事实。
`/memory add` 与 Auto Memory 候选写入前都会沿用 `MemoryAccessGrant`、脱敏和审核规则；
Memory 检索的 RRF/实体链接/本地哈希嵌入与 `scripts/memory_mcp.py` 只读 MCP 桥见
`docs/memory-architecture.md`。ID 可填写完整值或唯一后缀；`show`、`pin`、`unpin`、
`forget` 和 `remove` 都支持唯一后缀。`search` 只检索已审核的 MemoryEntry，不搜索待审核
候选。

`scopes` 显示每层条数、存储路径、Auto Memory 模式、待审核数量和候选队列路径。

## 6. Memory 数据模型与作用域

### 6.0 Memory 架构总览

```mermaid
flowchart TB
  subgraph ENTRY["① 入口层"]
    CMD["/memory 命令<br/>session/commands/handlers/memory_ops.py"]
    AGENT["Agent turn<br/>assemble → model → tool → replay"]
    TOOL["memory_search（只读工具）<br/>session/memory_tool.py"]
  end

  subgraph WRITE["② 写入管线（控制面）"]
    EXTRACT["候选提取<br/>memory_candidate_extractor.py<br/>记住/纠正/测试命令复用/架构确认/任务事实"]
    COORD["协调 + 审核<br/>memory_candidate_coordinator.py"]
    CQ[("candidates.jsonl<br/>project-local 审核队列")]
    DREAM["AutoDream 离线治理<br/>memory_dream.py<br/>重复/冲突/碎片/失效路径"]
    DQ[("dream.jsonl 提案")]
  end

  subgraph STORE["③ MemoryStore 门面与能力（core）"]
    FACADE["memory.py — MemoryStore<br/>单一入口"]
    STORAGE["memory_storage.py<br/>读写 / flock / revision / 原子写"]
    VIEWS["memory_views.py<br/>MEMORY.md + topics/*.md 派生重建"]
    MMIG["memory_migration.py<br/>迁移与备份"]
    MCTX["memory_context.py<br/>Evidence 投影"]
    MLIFE["memory_lifecycle.py + tombstones + revalidation<br/>生命周期 / 墓碑 / 再验证"]
    MLIN["memory_lineage.py<br/>lineage.jsonl（无正文审计）"]
  end

  subgraph DATA["④ 存储：JSONL 为权威，视图为派生"]
    U[("user 作用域<br/>~/.krelcode/memory/entries.jsonl")]
    P[("project 作用域<br/>workspace/.krelcode/memory/entries.jsonl")]
    S[("session 作用域<br/>memory/sessions/session-id.jsonl")]
    LOCK[("*.lock + *.revision")]
    IDX[("MEMORY.md<br/>200 主题 / 24k 字符上限")]
    TOP[("topics/*.md<br/>按需读取正文")]
  end

  subgraph RECALL["⑤ 召回与注入（证据面）"]
    RETR["memory_retrieval.py<br/>可解释打分：lexical/BM25/vector/relation<br/>+ stability/decay/lifecycle/pinned"]
    GUARD["治理过滤<br/>memory_asset_allowed + MemoryAccessGrant<br/>scope/type/sensitivity/id fail-closed"]
    SRC["MemoryContextSource / RetrievedMemoryContextSource<br/>agent/context/context_source.py"]
    FRAG["L7 Evidence Fragment（untrusted, requires_validation）<br/>memory:scoped / subagent:inherited-memory"]
  end

  subgraph OBS["⑥ 观测与评测"]
    EVT["事件：memory_loaded / memory_written / memory_candidate"]
    MET["memory_metadata_index.py<br/>index_latency_ms / metrics"]
    AB["memory_recall_eval.py / memory_ab_eval.py"]
  end

  CMD --> FACADE
  EXTRACT --> COORD
  COORD --> CQ
  COORD --> FACADE
  DREAM --> DQ
  DQ --> CMD
  CQ --> CMD

  FACADE --> STORAGE
  STORAGE --> U
  STORAGE --> P
  STORAGE --> S
  STORAGE --> LOCK
  STORAGE --> MLIN
  STORAGE --> MLIFE
  STORAGE --> VIEWS
  VIEWS --> IDX
  VIEWS --> TOP
  FACADE --> MMIG
  FACADE --> MCTX

  FACADE --> RETR
  RETR --> GUARD
  GUARD --> SRC
  IDX -.->|每轮常驻索引（只有标题/hook）| SRC
  TOP -.->|memory_search(id 或 topic) 按需读正文| TOOL
  SRC --> FRAG
  FRAG --> AGENT
  AGENT --> TOOL
  TOOL --> GUARD
  TOOL --> RETR

  RETR --> EVT
  STORAGE --> EVT
  EVT --> MET
  RETR --> AB
```

**请求期注入位置（一次 turn 内）**

```text
PromptAssembler
 ├─ L0-L4  Instruction（managed/user/project/agent rules）  ← trusted, cacheable
 ├─ L5     memory:lifecycle-contract（写入边界规则）
 ├─ L6     Skill / Tool Playbooks
 ├─ L7     Memory Evidence（动态 block，不缓存）
 │          ├─ MEMORY.md 有界索引（常驻，仅标题/hook）
 │          └─ RetrievedMemory（按 query/scope/pinned 召回）
 │          统一包成 <evidence_set role="non-instruction">，走 EvidenceChannel
 ├─ L8-L11 Working/History/Tool Results
 └─ L12    Reminder / 动态附件
```

**写入链路（两条入口）**

```text
路径 A：显式命令
  /memory add|correct|pin|forget|revoke|restore
        └─> MemoryStore（memory.py）
              ├─ 脱敏 SecretRedactor + 密钥过滤
              ├─ 结构校验（feedback/project 必须有 Why + How）
              ├─ 取 *.lock → 比对 expected_revision
              ├─ 原子重写 entries.jsonl + 推进 *.revision
              └─ 重建 MEMORY.md / topics/*.md，记 metadata index 与 lineage

路径 B：Auto Memory 候选
  turn 结束 / 消息事件
        └─> extractor 提取候选（含触发源、证据摘要、Why/How 补全）
              └─> coordinator 脱敏 + 规范化去重 + 保守冲突检测
                    └─> candidates.jsonl（revision 语义独立）
                          ├─ mode=suggest（默认）：等待 /memory review accept|reject
                          └─ mode=auto：置信度≥阈值、无冲突、结构完整才写入
```

**召回与读取链路**

```text
scope/identity/sensitivity/id 白名单（MemoryAccessGrant，fail-closed）
  └─> score_memory_entry
        lexical 0.35 + bm25 0.20 + vector 0.15 + relation 0.10
        + stability + 0.1*decay + 0.1*lifecycle + origin_bonus
        - review_penalty + pinned(+1.0)
  └─> 命中渲染为 L7 Evidence Fragment
模型按需调用 memory_search(query | id | topic) 才展开 topics/*.md 正文
```

关键硬约束：

| 原则 | 实现位置 |
|---|---|
| Memory 永远只是 Evidence，不是 Instruction | `contracts/` 来源角色 + `core/evidence.py` envelope + L7 动态 block |
| JSONL 是唯一权威，Markdown 只是可重建视图 | `memory_storage.py`（写）+ `memory_views.py`（派生重建） |
| 多写者并发不静默覆盖 | 每 scope 独立 `*.lock` + `*.revision`，`MemoryRevisionConflict` |
| 跨作用域不泄漏 | `user` scope 视图只写 `~/.krelcode/memory/`；AutoDream 只治理 project |
| 敏感内容不落盘 | 写前 `SecretRedactor`，事件与 lineage 只带 ID/token/hash，不带正文 |

每条记忆结构固定为：

```json
{
  "id": "mem-...",
  "text": "项目测试命令是 pytest -q",
  "scope": "project",
  "kind": "knowledge",
  "memory_type": "project",
  "topic": "tests",
  "why": "项目要求所有变更使用统一测试入口。",
  "how_to_apply": "验证 Python 变更时优先运行该命令。",
  "source": "manual",
  "tags": ["tests"],
  "created_at": "2026-11-16T12:00:00+08:00",
  "updated_at": "2026-11-16T12:00:00+08:00",
  "metadata": {},
  "pinned": false
}
```

`kind` 是兼容旧 JSONL 的存储分类，支持 `note`、`preference`、`fact`、`workflow`、
`knowledge`。面向用户和 Prompt 的语义类型是 `memory_type`：

| Type | 用途 |
|------|------|
| `user` | 稳定角色、目标、偏好或背景 |
| `feedback` | 用户纠正或经过确认的非显然工作方式 |
| `project` | 不能仅从代码/Git 推导的项目意图、约束、原因或时间 |
| `reference` | 外部系统入口，例如监控面板、Issue、Runbook |

`feedback` / `project` 必须同时包含 `Why` 与 `How to apply`。写入层会拒绝缺少任一字段的
新记录；旧记录缺失时只按 `reference` 降级读取，不会伪装成结构化长期知识。

Memory 在 provider 请求中固定映射为 `EvidenceSource.MEMORY`，原始记录 ID、scope、kind、
origin、pinned 状态保留为机器可读元数据。模型生成内容仍是 `untrusted` 且
`requires_validation=true`；配置或写入模式不能把 Memory 提升为 Instruction。

作用域从宽到窄：

| Scope | 路径 | 生命周期 |
|-------|------|----------|
| `user` | `~/.krelcode/memory/entries.jsonl` | 跨工作区、跟随本机用户 |
| `project` | `<workspace>/.krelcode/memory/entries.jsonl` | 当前项目 |
| `session` | `<workspace>/.krelcode/memory/sessions/<session-id>.jsonl` | 当前会话；fork 可复制独立副本 |

每层独立执行 2,000 字符/条、200 条和 tag/metadata 限制。检索优先 pinned，再按查询相关度
和更新时间排序。请求只始终加载严格限长的 `MEMORY.md` 索引：最多 200 个主题、每行 150
字符、总计 24,000 字符。索引只含标题、主题链接、scope/type 和一句 hook，不包含正文；
`memory_search(query=...)` 搜索相关主题，`memory_search(id=...|topic=...)` 才按需读取正文。

`MEMORY.md` 与 `topics/*.md` 是可重建视图，JSONL 始终是权威数据源。project/session 的视图
位于工作区，user 作用域的视图只写入 `~/.krelcode/memory/`，不会把跨工作区私密正文复制到
项目目录。

### 并发与 revision

每个磁盘作用域都有独立 revision sidecar（`*.revision`）。写入时先取得跨进程
`*.lock`，比较 `expected_revision`，再追加或原子替换 JSONL，最后推进 revision。
旧 revision 的写者会收到 `MemoryRevisionConflict`，不会静默覆盖其他 CLI、daemon、
子代理或 Web UI 的更新。单条记录同时保存自己的 `revision` 和 `writer_id`，便于审计。
候选队列使用同一套 revision 语义，但使用独立的冲突错误。

### 后台 compact

交互运行在 `RunFinished` 后检查历史 token 水位。达到
`background_compact_ratio × high_watermark`（默认 0.72）时，后台对深拷贝的历史快照执行
Structured Compact。提交前比较 history digest；如果用户已经开启下一轮或历史发生变化，
结果丢弃；后台摘要失败会发出可见 `ContextWarning(source="background_compact")`。active
turn 则在每次模型请求前通过 `ResourcePressureController` 按 `pressure_trigger_ratio`（默认
0.70）主动执行 microcompact → structured compact → 重新评估，不等 100% 或 provider overflow。

### Auto Memory 候选

候选保存在 `<workspace>/.krelcode/memory/candidates.jsonl`，不跨项目共享。候选触发来源
包括：

- 用户明确说“记住”；
- 用户纠正；
- 同一测试命令成功复用；
- 稳定架构模式被重复确认；
- 任务完成后提取的高价值事实。

候选写入前会脱敏、按规范化文本摘要去重、与现有记忆做保守冲突检测并记录证据摘要。
候选会按触发来源归类为 `feedback` 或 `project`，并自动补充可审核的 Why/How；显式
`user:` / `reference:` 前缀则保留对应类型。`feedback/project` 候选缺少结构时保持 pending，
不能进入 `auto` 写入或人工 accept。`/memory review accept <id>` 按候选类型写入；`reject`
标记拒绝且不会自动写入。`off` 不生成新候选，但已有候选仍可审核。

### AutoDream 离线治理

`[memory].dream_mode="suggest"` 时，完成 turn 后会等待
`dream_idle_seconds`；若期间没有新 turn，AutoDream 对 **project scope** 生成以下治理提案：

- 规范化文本完全重复的 Memory 合并；
- 潜在冲突事实；
- 同一 Topic 下碎片过多，建议整理；
- 文本中记录的项目绝对路径已不存在，建议重新验证。

提案保存在 `.krelcode/memory/dream.jsonl`，不会直接改写长期记忆。使用
`/memory dream run|review|accept <id>|reject <id>` 审核。当前只有重复 Memory 合并可以在
接受后自动执行；冲突、Topic 整理和路径重新验证只标记审核结果，后续修改仍需显式操作。
后台调度复用 `LocalDerivedViewRuntimeStore` 的持久化 outbox：空闲后把项目记忆状态摘要
作为幂等键入队 `memory:auto-dream` 任务，带 lease、attempts、重试退避与 dead-letter；
失败不会阻塞前台 turn，同一记忆状态不会重复生成任务，事件仍只回传内容轻量元数据。
AutoDream 不扫描 `user` scope，避免一个项目治理跨项目私有记忆。

专用 L5 `memory:lifecycle-contract` Prompt 明确区分四种状态：Task 保存当前步骤与阻塞，
Plan 保存实施方案与审批状态，Memory 只保存未来仍有用且无法从工作区推导的长期事实，
Compact 只保存当前会话交接。它还包含明确的 **What NOT to save** 清单：代码模式、路径、
Git 历史、一次性调试过程、已有指令、临时任务状态和秘密均不得写入长期记忆。

## 7. `/compact`

```text
/compact preview
/compact preview --auto
/compact
/compact <focus>
```

- `preview`：展示 head/compact/keep 边界、高/低水位、预计节省、工具微压缩、待摘要消息
  和来源节省量，不修改 history。
- `preview --auto`：只有当前请求已超预算时才给出一致预览。
- `/compact`：立即执行 Tool Microcompact + Structured Compact v2。
- `/compact <focus>`：将自然语言重点写入摘要 prompt，例如
  `/compact 保留 API 设计、失败测试和下一步`。

自动 compact 只在安全 turn 边界切割，并保护当前 turn、最近工具、错误、写入/编辑确认、
plan 与 ask_user 结果。compact 摘要使用机器可校验的八字段契约：

```json
{
  "goal": "",
  "completed": [],
  "decisions": [],
  "files": [],
  "tests": [],
  "open_issues": [],
  "next_steps": [],
  "critical_constraints": []
}
```

模型不得增加其他字段；source/generation/checkpoint 等审计信息只保存在内部，不会混入
下一轮摘要请求。连续 compact 会按稳定 key 合并旧摘要，摘要失败时从 Working Context
与保留历史生成降级摘要。compact checkpoint 同时保存精确 Working Context 和任务文件
SHA-256；`/rewind` 恢复后若文件已变化或缺失，会移除陈旧文件事实并记录 open issue。

自动压缩在单个 active turn 超过保留预算时，会切到该 turn 的 assistant 边界，
把前缀纳入摘要而不是把整个 active turn 留到下一次请求。摘要请求本身有总 token 预算，
按从旧到新的顺序丢弃已渲染消息；provider 返回 context-length/overflow 时，
harness 会强制 microcompact + structured compact 并重试一次。摘要 request 的
transient error/timeout 会退避重试，最终失败仍走结构化降级摘要。`pre_compact`
Hook 可通过 `compact_proposal` 提供合法的 JSON 摘要，未通过 schema/解析时回退到
内部权威摘要。

## 8. 存储、迁移与备份

工作区相关文件：

```text
.krelcode/
├── memory/
│   ├── entries.jsonl
│   ├── candidates.jsonl
│   ├── MEMORY.md
│   ├── topics/<scope>-<type>-<topic>.md
│   └── sessions/<session-id>.jsonl
└── context-checkpoints/   context 与 compact（kind=context|compact）统一存储
    （旧 compact-checkpoints/ 只读兼容）
```

Memory 使用逐行 JSON，采用临时文件加原子替换；读取时以文件路径决定作用域。Markdown
索引和主题文件在每次变更后从 JSONL 原子重建，删除或改 pin 状态会同步移除陈旧主题视图。旧 project
记录可以缺少 `scope/kind/source/tags/updated_at/metadata/pinned` 字段，读取时按
`project/note/manual/reference` 兼容。

### `/memory migrate [scope]`

默认迁移 project 文件，也可指定 `user` 或 `session`。迁移过程：

1. 逐行解析 JSON，跳过损坏或非对象行；日常请用 `/memory integrity` 查看损坏行号/错误类型，重写前会自动保留 0600 隔离副本；
2. 补全当前 schema 并重新脱敏；
3. 按规范化文本摘要去重；
4. 合并重复项的 tag/metadata，并保留 pinned 状态；
5. 仅在规范化内容确实变化时创建
   `entries.jsonl.bak-YYYYMMDD-HHMMSS[-N]`；
6. 原子重写并输出 `scanned/kept/migrated/duplicates/skipped/path/backup`。

迁移是幂等的：第二次执行应报告“无需更新”，且不会生成新备份。恢复备份时先退出会写该
作用域的 Krelcode 进程，再用备份原子替换对应 `entries.jsonl`。

Compact checkpoint 保存 compact 前完整、脱敏的 history 与 Structured Compact 摘要，
供 `/rewind` 恢复；`context-checkpoint` 则保存 resume/fork/rewind 所需的任务现场引用。

## 9. 脱敏与安全

Context v3 把来源和信任级别分开记录：system prompt 与项目规则为 trusted；Memory、
Working Context 和 Hook runtime context 为 untrusted knowledge，只能进入
`role="data-not-instructions"` envelope。XML-like 内容在封装前转义，不能提前闭合标签或
伪装成更高优先级指令。`ContextPlan` 持久化 trust 汇总；`/context why` 还会显示
每条 layer 的 source/origin。观测事件只保留来源、ID、token 与 hash，不携带正文。

以下边界统一应用 `SecretRedactor` 和 Memory 自身的明显密钥过滤器：

- Memory 文本、tag、metadata、候选与 evidence 落盘前；
- 工具输出、会话 recorder、TUI、stream-json 和 SDK 读取前；
- compact 摘要与 checkpoint 落盘前；
- stream-json 事件序列化前。

常见 `api_key/token/password/cookie/authorization/private_key`、Bearer、JWT、云厂商 key
与私钥块都会替换为 `***`。事件只携带 ID、scope、token、hash、数量和 digest，不携带记忆
正文。模型生成的 Memory 一律作为不可信 contextual knowledge 注入，不能覆盖 system
prompt、权限、Sandbox 或工具规则。写入、候选接受和召回前复用 prompt-injection
扫描器：命中风险阈值的条目自动进入 `needs_review` 并退出当前自动注入/搜索；
`needs_review`、lifecycle `STALE` 与高注入风险条目默认不会进入当前时间召回。

`[memory]` 还提供 TTL 降权策略：`ttl_days`（默认 30）与 `ttl_downweight_factor`
（默认 0.25）；超过时间未验证/更新的记忆在检索与 reranker 中降权并退出自动主注入，
显式搜索仍可返回，重新验证或成功使用会刷新 `last_verified_at`。`/memory health` 与
`/memory metrics` 持续展示 freshness（最后验证年龄）、retrieval_quality（命中片段与
查询意图的语义相关性代理指标）、consistency（活跃记忆间矛盾）以及 integrity 指标，
均只输出内容无关元数据。

`[memory].health_audit_enabled`（默认 true）与 `health_audit_interval_seconds`
（默认 60）控制后台持续审计：启动、空闲和定时触发全量 freshness/retrieval_quality/
consistency 计算与 integrity 扫描（发现损坏行时保留 0600 quarantine 副本并修复重写），
最新快照原子写入 `.krelcode/memory/health-state.json`（0600），并导出
`krelcode.memory.health.freshness_age / retrieval_relevance / consistency_conflicts /
audit_snapshots` 指标与 `health_audit` 治理事件。

## 10. Stream JSON 事件协议

新事件同时保留旧式 `type/subtype`，并增加稳定的 `event` 名称，便于 SDK 消费者精确路由：

| `event` | `type/subtype` | 关键字段 |
|---------|----------------|----------|
| `context_assembled` | `context/assembled` | `snapshot`, `ledger` |
| `context_dropped` | `context/dropped` | `items`, `reason` |
| `memory_loaded` | `memory/loaded` | `entry_ids`, `scope_counts`, `tokens`, `source` |
| `knowledge_loaded` | `knowledge/loaded` | `document_ids`, `chunk_ids`, `sources`, `scope_counts`, `tokens` |
| `memory_candidate` | `memory/candidate` | `candidate_id`, `status`, `trigger`, `confidence`, `conflict_count`, `digest` |
| `memory_written` | `memory/written` | `memory_id`, `action`, `scope`, `kind`, `tokens`, `source` |
| `compact_checkpoint` | `compact/checkpoint` | `checkpoint_id`, `generation`, `before_tokens`, `after_tokens`, `summary_digest`, `strategy`, `trigger`, `source_savings` |

示例：

```json
{"type":"memory","subtype":"loaded","event":"memory_loaded","entry_ids":["mem-1"],"scope_counts":{"project":1},"tokens":18,"source":"scoped_memory","turn_id":"turn-2","sequence":7,"session_id":"..."}
```

`memory_written` 的 `action` 可为 `added/removed/pinned/unpinned/accepted/migrated`。
`memory_candidate` 的 `status` 可为 `pending/accepted/rejected/superseded`。
`compact_checkpoint.strategy` 通常为 `structured_summary`，失败降级信息通过
`ContextCompressed.summary_source` 表达。

JSONL 会话审计记录使用同名扁平类型：

```text
context_assembled context_dropped memory_loaded knowledge_loaded memory_candidate memory_written
compact_checkpoint context_compressed context_microcompacted
```

这些记录同样不包含正文或密钥。

## 11. REPL、headless、stream-json 与 SDK 一致性

- **REPL**：command registry 直接处理 slash command；自然语言进入完整 AgentLoop。
- **headless text/json**：初始 prompt 是 slash command 时由 `SessionController` 直接执行，
  不创建模型请求；命令要求继续 prompt 时才进入 AgentLoop。
- **stream-json**：user 消息为 slash command 时直接执行并发出 `command/result`，随后仍为
  该请求发出恰好一个 `result`；`run_prompt` 命令会继续普通查询。
- **Python SDK**：通过 stream-json 子进程复用同一命令与事件语义，不维护另一套 Memory、
  Context 或 Compact 实现。

直接命令示例：

```json
{"type":"command","subtype":"result","command":"/memory","handled":true,"output":["[memory] ..."],"run_prompt":false,"turn_id":"command-1","sequence":1,"session_id":"..."}
{"type":"result","subtype":"success","is_error":false,"result":"[memory] ...","turn_id":"command-1","sequence":2,"session_id":"..."}
```

## 12. Resume、Fork、Rewind 与子代理

- `resume` 恢复 history 和最近 `context_checkpoint`，校验文件 hash、刷新 Git/目录/rules，
  重建 Working Context，并重新检索相关 Memory；不沿用旧 Git 状态。持久化 Cache Ledger 的
  request identity 保留，`resume_invalidations` 明确记录 workspace、文件、Memory 或 Working
  Context 中哪些现场需要刷新。
- `fork` 复制对应 checkpoint 引用，而不是共享可变 Memory/session 状态；后续写入互不影响。
- `rewind` 联合恢复 history、compact 前现场、文件 checkpoint、plan/审批/权限状态，并让
  `ContextPlan` 与恢复后的 history 保持一致。
- 每次 continuation 会生成 `StateCheckpointBundle`，统一引用 context/compact checkpoint、
  Working Context sequence、history digest、plan、todo 和 RuntimeTaskState；实际存储位于
  `.krelcode/state/checkpoints/`，可用 `/state` 查看最近 bundle。
- 模型请求只在上下文与路由固定后记录 `request_prepared`，完整响应保存为
  `response_committed`，失败保存为 `failed`；不保存逐 token 增量、thinking delta 或半截
  流式缓冲。恢复边界是完整模型响应和 Tool call，而不是一次尚未完成的推理。
- 含 Tool call 的模型响应同时保存完整响应、每个调用的参数/工具语义 digest/重放策略，
  以及父阶段对这些 invocation 的等待关系。恢复时复用已提交结果；只读调用可以重跑，
  有副作用调用只有在原策略和当前策略都 replay-safe 时才重试，否则保持 UNKNOWN。
- 同一 `request_prepared` 阶段的重启次数有上限，达到后终止任务，避免进程反复启动时
  无限重复同一个模型请求。
- 可丢失的 UI/Tool progress 可以按 `task/type/key` 合并后再写入；关键 Task 事件和
  Session Commit 会先 flush 这些进度。Progress 不推进语义 state sequence，不能用于承载
  输入受理、状态转换、副作用结果或最终答案。
- **时间旅行调试（Time Travel Debugger v1）**：`state/session/session_files.py`
  `TimeTravelRecorder` 旁路订阅 EventBus，把每个 step 的模型响应、工具调用/结果、
  审批/安全决策、记忆操作、压缩事件与 **history 增量（`history_added`/`history_reset`）**
  写入 `.krelcode/time-travel/<session_id>.jsonl`（LocalEventLog hash chain，
  raw 内容经 redactor 脱敏）。`state/session/restore.py` 提供只读报告、确定性事实回放与
  分叉计划：`build_time_travel_report` 重建任意检查点状态（history digest、active tools、
  pending approvals、memory ops、files touched、file/context/state checkpoints）；
  `replay_time_travel` 只重放录制事实并校验 history digest/hash chain，不调用模型、
  不执行工具副作用；`create_time_travel_fork_plan` 支持替换某步输入（或工具 JSON 参数），
  为后续 LLM 标记 `rerun_model`、只读工具 `replay_recorded`、已提交副作用按
  idempotency key / evidence 进入 `reconcile`、unknown 进入 `manual_review`，并写出
  `.krelcode/time-travel/forks/<fork_id>.json`。
- **CLI**：`/timeline [list|inspect <n>|replay [n]|fork <n> --edit <文本> [--instruction <提示>] [--force]]`；
  分叉命令在安全条件满足时切换新会话并通过 `run_prompt` 一键重跑，存在需对账/手工副作用时
  默认拒绝，确认后加 `--force`。
- **Web UI**：`GET /api/v1/runs/{id}/time-travel`、`POST .../time-travel/replay`、
  `POST .../time-travel/fork`；**Time Travel** 页签提供可播放/拖动的时间线播放器、
  检查点完整状态查看、确定性回放校验与分叉计划生成（含副作用对账矩阵）。
- **Workspace Checkpoint 与代码文件时间旅行**：`WorkspaceCheckpointRecorder` 捕获 step /
  工具前后（含 `run_command` 等非 write 工具）的工作区内容寻址快照；`preview_restore`
  给出 unified diff 与 missing/conflicts/extras，`restore` 支持 `abort / keep_current /
  apply / merge`，冲突应用需显式 `--force`，恢复前自动生成 safety snapshot；CLI
  `/timeline workspace list|preview|restore` 与 Web UI Workspace Checkpoint 区块使用同一
  恢复接口。
- **隔离工作区与 git 记忆**：fork plan 物化 `.krelcode/time-travel/workspaces/<fork_id>/`
  并在 `isolated_workspace` 暴露；`ShadowGitStore` 使用独立
  `.krelcode/time-travel/shadow.git` + `refs/krelcode/*` 保存带 trailer 的 commit，
  `/timeline git sync|log` 提供只读 git memory index；不触碰用户 git 分支/HEAD。
- 业务计划、测试批次、审查 findings 等多 Task 状态使用有类型的
  `BusinessDocument`，以 baseline + field patch 保存；checkpoint 只引用其 schema version、
  generation 和 digest，不把完整业务文档重复塞回上下文。
- 子代理继承基础/用户/项目指令与父任务筛选出的 Memory，拥有自己的 Working Context；不继承
  父代理完整 history，sidechain 也不会自动回灌主上下文。

## 13. Skill Release

Skill 不再只有热重载，而是可记录版本化能力资产：

```text
/skills release <name>              # 发布完整 Skill package
/skills releases [name]             # 查看 release 历史
/skills rollback <name> [release]   # 回滚到指定或上一版本
```

Release manifest 记录完整包的逐文件摘要、aggregate digest、previous release 和
内容寻址快照。版本、评测和运行记录都绑定 aggregate digest；脚本、模板或参考资料变化
会产生新包摘要，不能沿用旧版本。状态写入 `.krelcode/skills/releases.jsonl`，包快照位于
`.krelcode/skills/packages/<digest>/`。回滚会恢复整个目录，并删除目标版本中不存在的
新增文件；旧版仅含 `SKILL.md` 的 release 仍可兼容回滚。

Skill 发现阶段只记录 package 的 stat 签名，完整 package digest 延迟到 load、resource、
script 或 release 时计算，并按签名缓存；同一 turn 内重复读取不会重复哈希全部资产。
`prompt_index` 按运行时 revision 缓存。每个用户 turn 还会根据任务目标生成最多 5 个
`<skill_candidates>`，按名称/描述/applicability 的词法匹配和 usage 成功率排序；低成功率
Skill 会带 warning，但不会自动加载正文。主 loop 的 Skill catalog 只有一个所有者：
`SKILL_CATALOG_DELTA` attachment；`PromptFragmentRegistry` 不再保存第二份索引。

一次 `load_skill` 先复用 selection 已计算出的 package signature/digest，再读取正文；
同一 turn 内重复加载同名、同参数、同 digest 的 Skill 只返回 `already_loaded="true"`
标记，不重复注入正文。正文、资源和 package manifest 都按 revision + 文件签名缓存；
加载后的正文与资源会再次按 manifest 逐文件 digest 校验，检测校验与读取之间的文件变化。
模型侧 `load_skill` 不再枚举资源目录，只提示 `skill(action="resources")`；用户侧
`/skill` 也按需查看资源。正文和 arguments 使用 token 预算而不是纯字符预算。
正文缓存会先读取内容并按 manifest digest/内容 digest 校验，因此同 mtime/size
的内容变化也不会复用旧正文。资源缓存会校验递归目录 mtime 和已缓存文件的 stat。
脚本执行前只读取一次原始字节：校验 manifest 后直接写入 `.krelcode-run` 下保留相对
路径的快照，再从快照启动并清理。usage ledger 的 fsync 按批次合并；runtime 构建时
异步预热，手工/嵌入路径的 shortlist 使用非阻塞读取，首次可能暂时没有 usage 加权。
selection 阶段异常也会写入 usage failure。Skill 的 `allowed-tools` 在模型加载成功后
通过 ToolPool 即时收窄当前 turn；`tool_search`、`load_skill`、`skill` 作为元工具保留，
避免加载结果提示资源但模型无法发现。如果当前环境没有可收窄的工具池，加载 fail-closed。
package signature 继续逐文件 stat；没有默认启用 TTL/watcher，因为这会降低文件变化
检测的确定性。

## 14. Task Capability Lock

每个 Agent turn 在第一轮模型调用前生成一个 `TaskCapabilityLock`，并原样复用于该 turn
的所有模型调用。Lock 记录：

- Runtime Release ID/hash、Prompt Release ID/hash、Provider、Model 和 Policy Version；
- 本轮过滤后的 Tool Catalog 及每个 Tool 的 Schema/实现 digest；
- Skill package digest、MCP Server 定义 digest 与实际 Endpoint；
- Agent Definition 和策略身份。

Lock 以 content-light 形式进入每次 `ContextManifest.capability_lock`。因此同一任务内资源
变化不会静默替换已装配能力；变化会在下一次 turn 或其他明确任务阶段边界形成新的 Lock。

`CapabilityRegistry.search()` 在相关性排序和分页前先执行治理过滤：

- 按 project、user、session、task scope 过滤；
- 默认排除 reviewing、offline、revoked、unavailable、disabled 和 deprecated；
- 可用 `CapabilitySearchContext.visible_capability_ids` 接收上层 Policy Engine 的可见集合；
- `snapshot()` 仍保留管理侧完整目录，过滤只作用于面向选择的搜索。

## 15. 估算口径与偏差校准

上下文管理依赖启发式估算（不引入 provider tokenizer）。口径必须**保守**：低估会让压缩
触发偏晚，provider 直接返回 `context_length_exceeded`，而用户看到的使用率还是错的。

| 输入 | 计价 | 说明 |
|------|------|------|
| 正文 | 4 字符/token，CJK 1 字/token | `core/tokens.py::estimate_text_tokens` |
| `tool_calls` | 按 JSON 文本 | 同上 |
| `images` | `max(pixels/750, 1000)`，未知格式 1600（上界） | `core/image_tokens.py`，只解析已持有字节（PNG/JPEG/GIF/WebP 头） |
| `tool_blocks` | 文本按文本、图片按图片 | 有 `tool_blocks` 时它**替代** `content`（与 wire 转换一致，不双计） |

### 摘要覆盖

`render_messages(max_total_tokens=...)` 的历史行为是"从尾部挑到预算即停、头部标已省略"，
会把被压缩区间里最老的消息（常是任务起因与初始约束）丢在摘要之外。现在改为
`agent/context/summary_chunking.py`：

- 装得下 → 原样直通（零额外模型调用）；
- 装不下 → 按预算切连续块（每块至少 1 条，覆盖 100%、省略恒为 0），逐块摘要后按序合并；
- 块数上限 8，超限二级合并（不丢消息）；
- 某块摘要失败 → 该块降级为原始渲染文本并标 `degraded`（可见，不消失）；
- 覆盖事实（`omitted / truncated / chunks / degraded`）随 `ContextCompacted` 事件暴露。

### 偏差可观测

每次模型响应带回 usage 后，`ContextTurnCoordinator.record_usage` 记录
`EstimateDeviation{estimated, actual, ratio, state}`（`/context` 面板可读）：

- 单次 ratio < 0.75 或连续 3 次 < 0.9 → 发 `ContextWarning(source="token_estimate")`，
  并把校准下限从 0.5 提到 0.75（更不容易再次低估）；
- 分块摘要的每次调用都记入 `budget_ledger.record_llm_usage`（不绕过预算门）。

### 摘要用哪个模型

压缩摘要是**一次性、结构化、短输出**的调用，用最强（最贵）模型做它是纯浪费。
`[context] compact_summary_model` 可以单独指定一个更便宜的模型：

```toml
[context]
compact_summary_model = "gpt-4o-mini"        # 只换 model，provider 沿用主 provider
# compact_summary_model = "openai/gpt-4o-mini"  # 跨 provider 写法
```

系统**不会**自动猜哪个模型更便宜——必须显式配置。跨 provider 使用时需要用户自己在
`[providers.*]` 段提供对应的 `base_url`/`api_key`。

三种失败语义（都必须可见，不允许静默换模型）：

| 失败 | 行为 | 可见性 |
|------|------|--------|
| 配置写错（provider/model 不存在） | 不启用便宜模型，继续用主模型 | `source="configured_failed"` + 原因码；启动时 `ContextWarning(source="compact_summary_model")` |
| 调用失败（鉴权/不存在/超时/空输出） | 回退主模型**一次**（同一次压缩内后续块直接用主模型，不再反复试） | `source="fallback"` + `reason`（`auth` / `not_found` / `timeout` / `empty`） |
| 返回内容不是合法 JSON | 回退主模型**一次**再解析；仍失败才降级为结构化现场 | `reason="parse"` |

`summary_tokens` / `/context` 里的"已用 tokens"是**本次压缩的增量**（`begin_scope` 在压缩
入口打点），不是进程累计；只驱逐的压缩报 `0`。

摘要输入预算按**实际使用的模型**窗口收紧：`min(24_000, window/4)`（下限 1000）。
否则便宜模型只有 8k 窗口时，008 的分块会按 24k 切块，单块请求直接超限——分块从"救火"
变成"点火"。

## 16. 重复工具结果合并

同一轮里连续两次 `read_file` 同一文件、或重复执行同一只读命令，会产生内容**完全相同**的
多条 tool 结果。它们全部留在窗口内并逐条进入请求，既浪费 token 也让模型收到冗余证据。

`ToolMicrocompactor` 现在先做一趟**无损合并**，再做有损驱逐：

| 规则 | 说明 |
|------|------|
| 身份 | `(tool_name, sha256(content))`；不同工具或不同版本（内容不同）绝不合并 |
| 保留 | 内容相同的多条里保留**最新**一条原文，其余替换为一行标记 |
| 不删消息 | 只换内容，assistant/tool 配对不变（003 起的硬约束） |
| 最新一条永不合并 | 模型必须看到刚拿到的结果 |
| 顺序 | 合并（无损）→ 驱逐（有损）；合并标记会被驱逐逻辑视为"已紧凑" |
| 幂等 | 已是标记的结果不再参与计数 |
| 可见 | 报告 `deduped_count` / `deduped_saved_tokens` + `duplicates[]`（含 digest，不含正文），`/context` 与事件都能读到 |

标记文本比原文还长时不做合并（合并反而更贵）。

## 17. 排障

| 现象 | 检查 |
|------|------|
| Context 面板没有数据 | 先发起一次模型请求；没有真实请求时只显示历史估算 |
| cache hash 每次变化 | `/context ledger` 看 machine-readable miss 原因；`/context cache` 查看 stable segment |
| dynamic hash 每次变化但 stable hash 不变 | 属于正常动态尾部变化；检查 `/context cache` 的 block 数与边界，确认规则没有进入 dynamic block |
| Anthropic 没有缓存命中 | `/context cache` 检查 `adaptive-prefix-v1` 的 selected/skipped、最小 token 阈值与断点位置；短于 Sonnet/Opus 1024 或 Haiku 2048 tokens 时不会生成显式断点 |
| token 异常高 | `/context` 看分项，`/context sources` 看 layer，`/context why <id>` 看 attribution |
| Memory 未注入 | `/memory list` 确认作用域，`/memory search` 检查检索，`/context` 看命中数；注入还受条数/字符预算限制 |
| Auto Memory 不写入 | `auto` 模式仍要求达到阈值且无冲突；用 `/memory review` 检查 pending 原因 |
| compact 后信息丢失 | `/rewind <n>` 恢复 compact 前现场；检查 `/compact preview` 的 pending message 边界 |
| 使用率明显低于实际 | 看 `/context` 的"估算 / provider 实测"行；图片与 tool_blocks 现已计价，若仍偏低看 `token_estimate` 告警 |
| 配了 `compact_summary_model` 但没省到钱 | 看 `/context` 的"compact 摘要模型"行：`source=main` 表示没生效（检查配置路径）；`configured_failed` 表示配置写错（看原因码）；`fallback` 表示便宜模型调用失败已回退 |
| 重复工具结果没有被合并 | 只有"同工具 + 内容逐字节相同"才合并；不同版本（内容变了）必须都保留 |
| 压缩报告显示有省略 | 分块后省略应恒为 0；非 0 说明单条消息超预算且未被降级，报 bug |
| TUI 卡顿 | panel redraw 不应触发磁盘扫描；用 `/context` 手动刷新诊断视图 |
