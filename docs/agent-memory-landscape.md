# 开源 Agent Memory 全景调研：从向量 RAG 到可治理的长期记忆系统

> 数据来源：本次通过 GitHub API 实时查询（截至 2026-12）结合各仓库 README、文档与公开资料整理。star 数为查询时点数值，仅代表社区热度，不代表工程质量或生产成熟度；许多项目同时提供云托管服务，开源 SDK 的能力与云版 benchmark 结果并不等价。

---

## 目录

1. 执行摘要
2. 为什么 Agent Memory 成为独立基础设施
3. 调研口径与方法
4. 生态全景地图
5. 通用 Agent 记忆基础设施详解
6. Coding Agent 本地记忆与 MCP 生态
7. 框架内置记忆与 SDK
8. 研究前沿与评测体系
9. 关键架构维度横向对比
10. 六个核心技术趋势
11. 风险、边界与常见误解
12. 选型与落地路线图
13. 与 Krelcode 自研 Memory 的对照分析
14. 附录：术语表与资源清单
15. 结论

---

## 1. 执行摘要

2025 到 2026 年，Agent Memory 从“给大模型加一个向量库”迅速演化为一个独立的软件层。本次调研覆盖了 GitHub 上数十个相关仓库，可以归纳为四类：

1. **通用记忆中间层 / 独立服务**：以 Mem0、Letta（原 MemGPT）、Zep/Graphiti、Cognee、MemOS、Hindsight、Memori、Supermemory、OpenViking 为代表，提供写入提取、存储、检索、治理的完整 API 或服务。
2. **Coding Agent 本地记忆 / MCP 方案**：以 agentmemory、EverOS、memsearch、Basic Memory、mcp-memory-service、beads 为代表，核心诉求是跨 Claude Code / Codex / Cursor 等工具共享项目记忆，且本地优先、透明可检查。
3. **框架内置记忆模块**：LangGraph Store + LangMem、LlamaIndex Memory、Haystack，以及 CrewAI/AutoGen 等框架的会话记忆与第三方集成。
4. **研究、评测与资源清单**：HippoRAG、SimpleMem、Memorilla 等研究型方案，LoCoMo / LongMemEval / BEAM 等基准，以及 Awesome-AI-Memory 类清单。

从技术趋势上看，社区正在同时向三个方向收敛：

- **结构化**：从扁平向量 chunk 转向实体链接、知识图谱、时序事实、本体与 provenance；
- **透明化**：从黑盒 embedding 库转向 Markdown 文件、虚拟文件系统、可人工读写检查的存储；
- **可治理**：引入置信度、生命周期、冲突检测、去重合并、遗忘/巩固（consolidation）、权限与作用域隔离。

对 Krelcode 而言，当前自研 Memory（三层作用域、JSONL 权威存储、revision 锁、`MEMORY.md` 有界索引、候选审核、AutoDream、lineage 审计、L7 Evidence 注入、A/B 评测）已经覆盖了不少开源方案刚刚补齐的能力；最值得借鉴的是 Mem0 的实体链接与多信号融合、Graphiti 的时序事实模型、OpenViking/Basic Memory 的文件式透明界面、以及 agentmemory 一类跨编码工具的记忆共享协议。

---

## 2. 为什么 Agent Memory 成为独立基础设施

### 2.1 上下文窗口增长并没有消灭长期记忆问题

即使模型上下文窗口从 8K 增长到 1M 甚至 10M token，长期记忆问题依然存在，原因包括：

- **成本**：把全量历史每次塞进请求，token 成本与延迟不可接受；
- **注意力稀释**：超长上下文中模型对早期关键信息的利用率下降；
- **持久性**：会话结束、进程退出、换设备、换工具后，信息需要保留；
- **一致性**：同一事实会随时间变化（“项目用 pytest” vs 半年后改为 “hatch test”），系统需要知道哪个版本现在是正确的；
- **安全与权限**：哪些信息可以写入、谁可以读、是否可信、是否值得进入提示词，需要单独治理。

### 2.2 Agent Memory 的类型学

一个成熟的 Agent 记忆系统通常需要区分以下概念，而不是把所有内容混在一个向量库里：

| 类型 | 含义 | 生命周期 | 典型载体 |
|---|---|---|---|
| Working Context | 当前任务的目标、步骤、临时文件、错误 | 当前 turn/会话 | 会话状态、Working Context store |
| Short-term / Conversation | 对话历史、工具结果 | 当前会话或压缩前 | history、checkpoint、compact summary |
| Semantic Memory | 稳定事实、偏好、项目约束 | 长期跨会话 | entries/facts 存储 |
| Episodic Memory | 发生过的事件、决策、修复过程 | 长期可追溯 | 时间线、事件日志 |
| Procedural Memory | 做事方式、流程、成功套路 | 长期 | 规则/Skill/Playbook |
| Entity / Profile Memory | 用户、组织、项目、实体的画像 | 长期 | 实体表、图节点 |
| Knowledge | 外部文档、代码语义 | 随文档版本变化 | RAG 索引、代码图 |
| Task State | 任务计划、依赖、进度 | 任务期 | 任务图、issue tracker |

大量项目的差异，本质上就是它们选择支持上述哪几类、以及如何统一存储与检索。

### 2.3 一个完整 Memory 系统的参考架构

综合调研对象，可以把一个生产级 Agent Memory 拆成六层：

```text
① 写入层（Ingestion / Extraction）
   - 显式命令 / API 写入
   - 自动捕获：对话、工具轨迹、hooks、任务完成事件
   - 抽取：事实、偏好、事件、决策、实体
   - 去重、脱敏、冲突检测、置信度评估

② 表示与存储层（Representation & Storage）
   - 记录（记录型 JSONL / SQL / 文档）
   - 向量（semantic index）
   - 图（实体、关系、时序边、本体）
   - 文件（Markdown / 虚拟文件系统）

③ 检索层（Retrieval & Ranking）
   - 语义向量 / BM25 / 实体匹配 / 图遍历
   - 时间衰减、稳定性、pinned/importance
   - 权限、作用域、敏感度过滤
   - 多信号融合与重排序

④ 注入层（Injection / Context Assembly）
   - 预算控制：常驻索引 + 按需展开
   - 信任等级：Evidence vs Instruction
   - 缓存边界：稳定前缀与动态块
   - 去重与压缩

⑤ 治理层（Governance / Lifecycle）
   - 生命周期：创建、验证、过期、失效、删除
   - 版本与并发：revision、锁、冲突
   - 审计：lineage、来源、访问记录
   - 离线整理：合并重复、发现冲突、修正过时路径

⑥ 观测与评测层（Observability & Evaluation）
   - 写入/召回/注入指标：延迟、命中率、token
   - A/B 评测：有 memory vs 无 memory 的任务成功率、污染率、成本
   - 基准数据集：LoCoMo、LongMemEval 等
```

用这个六层框架去看开源项目，会比只比较“有没有向量检索”清楚得多。

---

## 3. 调研口径与方法

在阅读本文的数据时需要注意几点：

1. **star 数不等于质量**：本次查询中部分仓库 star 极高（如 7 万+、甚至 12 万字符 README 的项目），可能受社区传播、榜单、营销影响；star 只能作为关注度指标。
2. **开源版 ≠ 商业版能力**：例如 mem0 README 明确说明其 2026 版 benchmark 数据来自托管平台，包含开源 SDK 中不提供的专有优化，开源用户只能获得“方向性接近”的效果。类似地，Memori、Supermemory、Hindsight、Cognee、MemMachine 等均有云产品与开源版并存的模式。
3. **benchmark 可比性有限**：不同项目的 LoCoMo/LongMemEval 分数往往使用不同模型、不同检索预算、不同数据裁剪口径，不能横向直接比较。关注指标时更应看 tokens、p50/p95 延迟、单次还是多轮 agentic 检索。
4. **License 差异重要**：OpenViking、Honcho、Basic Memory 使用 AGPL-3.0；Memori、memU、Serena 等为 NOASSERTION/自定义许可；商业嵌入前需要逐一核对。
5. **热度高不代表适合你的场景**：聊天陪伴类（用户画像）、企业知识管理、Coding Agent 项目记忆是三组不同需求，选型必须按场景区分。

---

## 4. 生态全景地图

```mermaid
flowchart LR
  subgraph L1["专用记忆中间层 / 独立服务"]
    M0["Mem0<br/>7.1万★"]
    LE["Letta (MemGPT)<br/>2.6万★"]
    ZG["Zep / Graphiti<br/>3.4万★"]
    CG["Cognee<br/>3.4万★"]
    MO["MemOS<br/>1.3万★"]
    HI["Hindsight<br/>7.6万★"]
    ME["Memori<br/>1.9万★"]
    SM["Supermemory<br/>3.2万★"]
    OC["OpenViking<br/>4.4万★"]
    MM["MemMachine / Honcho<br/>MemU / Memobase"]
  end
  subgraph L2["Coding Agent 本地记忆 / MCP"]
    AM["agentmemory<br/>3.1万★"]
    EV["EverOS<br/>1.4万★"]
    MS["memsearch<br/>3.1k★"]
    BM["Basic Memory<br/>5.0k★"]
    MCP["mcp-memory-service<br/>2.2k★"]
    BD["beads<br/>3.0万★"]
  end
  subgraph L3["框架内置记忆"]
    LG["LangGraph Store<br/>+ LangMem"]
    LI["LlamaIndex Memory"]
    HS["Haystack"]
  end
  subgraph L4["研究 / 基准 / 存储底座"]
    RS["HippoRAG / SimpleMem / Memorilla"]
    BK["LoCoMo / LongMemEval / BEAM"]
    DB["向量库 / 图库 / SQLite /<br/>Markdown / Dolt"]
  end
  L1 --> L2
  L3 --> L1
  L4 --> L1
```

四类方案的关系并不是互斥：很多 Coding Agent 方案底层使用 SQLite/向量库/Markdown，上层提供 MCP；框架内置记忆可以通过适配器接入 Mem0 或 Graphiti；研究项目则提供算法思想与评测基准。

---

## 5. 通用 Agent 记忆基础设施详解

### 5.1 Mem0（mem0ai/mem0）

- 热度与许可：约 7.1 万 star，Apache-2.0，Python。
- 定位：最广为人知的“AI Agent 的记忆层”，提供可直接嵌入的 add/search API，也被大量框架与工具集成。
- 关键技术点（来自其 README 的 2026 版说明）：
  - **ADD-only 单次提取**：新版算法改为一次 LLM 调用只做新增，不做 UPDATE/DELETE；记忆不断累积，不再覆盖旧记录。这样可以避免覆盖导致的历史信息丢失，但也把“哪个事实更新”的判断转移到检索排序阶段。
  - **Agent 生成事实一等公民**：Agent 确认的动作与信息被同等权重记录，不再只记录用户输入。
  - **实体链接（Entity Linking）**：抽取实体、向量化并在记忆间建立链接，检索时用于加权。
  - **多信号融合**：语义向量、BM25 关键词、实体匹配并行打分后融合。
  - **时间感知检索**：对“当前状态 / 过去事件 / 未来计划”类查询按时间排序。
- 优势：API 简单、生态广、检索信号丰富、有开源与托管两条路径；缺点：新版算法依赖 LLM 抽取成本，benchmark 数据不等于 OSS 表现，复杂时序推理仍有限。
- 适用：希望低成本为产品增加跨会话记忆的通用应用；不适合要求完全离线透明、可逐行审计的场景（需额外自建）。

### 5.2 Letta（letta-ai/letta，原 MemGPT）

- 热度与许可：约 2.6 万 star，Apache-2.0。
- 定位：有状态 Agent 平台（stateful agents），源自 MemGPT 论文体系。
- 架构思想：
  - **记忆块（memory blocks）**：把 Agent 的记忆分成 core memory（常驻提示词，如人格、用户偏好）、archival memory（长期档案，按需检索）、recall memory（对话历史检索）。
  - **自我编辑（self-editing）**：Agent 通过工具调用主动修改自己的 memory block；记忆管理本身是 Agent 行为的一部分。
  - **持久身份**：Agent 的配置、记忆、身份与对话持久化，可在不同终端/应用间延续。
- 现状：主仓库 README 说明当前活跃源码已迁到 `letta-ai/letta-code`（包含 harness、TUI、App Server、channels 与运行时），原仓库 `archive` 分支保留 V1 API server。
- 优势：把记忆管理建模为 Agent 工具，适合需要长期人格/用户关系的助手；缺点：与 Letta 运行时耦合较深，纯库嵌入不如 Mem0 轻量。

### 5.3 Zep / Graphiti（getzep/graphiti）

- 热度与许可：Graphiti 约 3.4 万 star，Apache-2.0，Python。
- 定位：**时序知识图谱（Temporal Knowledge Graph / Context Graph）**框架，来自 Zep 团队。
- 核心设计：
  - 与静态知识图谱不同，Graphiti 的边带时间维度，记录事实何时成立、何时失效，支持“当前真相 vs 历史真相”的精确查询；
  - 保留事实来源（provenance）与原文链接，支持增量更新，不需要全图重算；
  - 支持预定义本体（ontology）与学习得到的本体；
  - 可连续整合用户交互、结构化/非结构化企业数据与外部信息。
- 优势：处理“事实随时间变化”“来源可追溯”“多实体关系查询”非常合适，是 Knowledge Graph 路线里工程化最成熟的代表之一；缺点：图数据库/LLM 抽取带来部署复杂度与写入成本，检索延迟与运营成本需评估。
- 适用：企业知识、CRM/客服、需要历史状态追踪或关系推理的 Agent。

### 5.4 Cognee（topoteretes/cognee）

- 热度与许可：约 3.4 万 star，Apache-2.0，Python。
- 定位：开源 Agent Memory SDK + 知识图谱，主打“把企业文档、对话、工单、代码汇成 Company Brain”。
- 技术要点：
  - ECL 管线（Extract → Cognify → Load）：从文档/对话抽取实体与关系，构建图与向量索引，供检索；
  - 支持自定义数据模型与本体（ontology）；
  - 可本地运行小模型，强调“无需 API key 也能在 CPU 跑”；
  - 面向跨 run 的 Agent 记忆：保留项目上下文、过去决策、修复方案与学到的规则。
- 优势：知识图谱 + 本体 + 企业场景结合紧密；研究背景较强；缺点：配置项多、接入成本高于轻量 SDK。

### 5.5 MemOS（MemTensor/MemOS）

- 热度与许可：约 1.27 万 star，Apache-2.0，TypeScript 为主。
- 定位：“LLM 与 AI Agent 的记忆操作系统（Memory OS）”，统一 store/retrieve/manage。
- 技术要点（2026 的 MemOS 2.0 “Stardust” README）：
  - 统一 Memory API：add/retrieve/edit/delete，记忆以**图结构**组织，可检查可编辑，而非黑盒 embedding；
  - 多模态记忆：文本、图像、工具轨迹（tool traces）、persona 可在同一系统检索；
  - **MemCube**：把多个知识库/记忆库作为可组合的记忆立方体，实现按用户、项目、Agent 的隔离、受控共享与动态组合；
  - MemScheduler：异步写入管线，面向高并发场景的毫秒级延迟；
  - 混合检索与插件生态（包括 DeepSeek Harness 插件）。
- 优势：面向平台化、多作用域、多模态、可组合记忆库；缺点：概念多、系统重，简单场景可能过度设计。

### 5.6 Hindsight（hindsightai/hindsight）

- 热度与许可：约 7.55 万 star，MIT，Python。
- 定位：强调“让 Agent 学习，而不仅是记住（learn, not just remember）”，README 提供了论文（arXiv 2512.12818）、benchmark 站点、OSS 文档与云服务。
- 特点：从仓库描述与 README 看，它把长期记忆任务中的“学习/推理表现”作为核心卖点，提供 server + 客户端 + 多平台集成；与前代 Vectorize 公司更名延续，保持 MIT 许可。
- 注意：由于 README 信息偏营销与文档跳转，具体存储与检索架构需进一步阅读其 OSS 文档源码确认；选型时建议实测其自托管部署复杂度与成本。

### 5.7 Memori（MemoriLabs/Memori）

- 热度与许可：约 1.88 万 star，License 为 NOASSERTION；Python / TypeScript SDK。
- 定位：“Memory from what agents do, not just what they say”，LLM、数据存储、框架无关的记忆基础设施，可插入现有架构。
- 特点：强调与现有数据库/框架解耦、SDK 接入与云服务；适合希望“不改现有架构加一层记忆”的团队。
- 注意：License 非标准标识，商业使用前需确认条款；核心算法细节需查看文档。

### 5.8 Supermemory（supermemoryai/supermemory）

- 热度与许可：约 3.2 万 star，MIT，TypeScript。
- 定位：Memory & Context Engine + 应用，强调速度快、可扩展、可完全本地运行，提供 Memory API；另有 MCP 版本（supermemory-mcp）。
- 适合：希望既有 API 又有自托管选项、且偏向 TypeScript 生态的团队。

### 5.9 OpenViking（volcengine/OpenViking）

- 热度与许可：约 4.4 万 star，AGPL-3.0，Python。
- 定位：面向 AI Agent 的“上下文数据库（Context Database）”，把 Agent 知道的一切（Knowledge、Memory、Skills）统一进一个**虚拟文件系统** `viking://`。
- 核心特色：
  - Agent 像操作文件一样使用 `ls / tree / read / write / grep` 浏览和检索自己的上下文；
  - 每个目录带生成的摘要，Agent 可以先扫摘要再决定读取内容；
  - 集中解决“memory 是黑盒，无法检查/编辑”的痛点，可人工打开任何目录查看与修改。
- 优势：透明、可调试、知识/记忆/技能统一；缺点：AGPL 许可对商业闭源集成影响大；偏向大厂/平台型团队。
- 与 Krelcode 的关联：Krelcode 把 `MEMORY.md` 作为派生索引、JSONL 作为权威源，OpenViking 的虚拟文件系统思路可以作为对外只读浏览/导出视图的参考。

### 5.10 其他值得关注的项目

- **Honcho（plastic-labs/honcho）**：约 8.6k star，AGPL-3.0。面向有状态 Agent 的记忆库，侧重用户/peer 表示与会话状态，适合聊天机器人与长期用户建模。
- **MemMachine**：约 3.1k star，Apache-2.0。通用 memory layer，强调存储层可扩展与互操作。
- **MemU（NevaMind-AI/memU）**：约 1.47 万 star，NOASSERTION。主打“Personal memory across agents”，标签覆盖 agent-memory、MCP、Claude Skills，面向个人跨 Agent 记忆。
- **Memobase**：约 3.0k star，Apache-2.0。用户画像式长期记忆（User Profile），偏聊天陪伴。
- **Mirix**：约 3.5k star，Apache-2.0。多 Agent 个人助理，可追踪屏幕活动并支持多模态记忆，属于“个人数字分身”方向。
- **memvid**：约 1.7 万 star，Rust，“单文件 serverless memory layer”，思路是用单文件替代复杂 RAG 管线，适合轻量嵌入与离线分发。

---

## 6. Coding Agent 本地记忆与 MCP 生态

Coding Agent 是 Agent Memory 落地最快的场景之一。与通用聊天记忆不同，它更看重：项目级隔离、跨工具共享、本地优先、可读可 diff、与代码/任务的关系、以及通过 MCP/CLI/hooks 接入。

### 6.1 agentmemory（rohitg00/agentmemory）

- 热度与许可：约 3.1 万 star，Apache-2.0，TypeScript。
- 定位：面向 AI coding agents 的本地优先持久记忆，宣传“Claude Code 里做的决定，Codex 里能召回”。
- 关键能力（README）：
  - 通过 native hooks 捕获 coding session 中的决策、修复与上下文；
  - 跨工具共享一个 memory store，同时保留本机数据默认不出机器的选项；
  - 支持置信度评分、memory lifecycle、知识图谱、混合检索；
  - 提供 REST API，并支持用 Python/Go/Rust 编写 memory workers；
  - 强调检索基准（README 提及 HotpotQA / LoCoMo 的本地检索对比，需注意其自测口径）。
- 适合：同时使用多个 coding agent、希望项目历史在本机共享的开发者/团队。

### 6.2 EverOS（EverMind-AI/EverOS）

- 热度与许可：约 1.41 万 star，Apache-2.0，Python。
- 定位：**local-first Markdown 共享记忆**，README 描述覆盖 Claude Code、Codex、Cursor、OpenClaw 等 30+ Agent。
- 特点：文件即真相（Markdown 可由人或 Agent 直接编辑、git 管理），强调跨 Agent 共享与本地存放。与 Krelcode 的 JSONL 权威 + Markdown 派生恰好是两种不同的设计取舍：EverOS 更透明、可直接手改；Krelcode 更强调结构化字段、并发 revision 与脱敏校验。

### 6.3 memsearch（zilliztech/memsearch）

- 热度与许可：约 3.1k star，MIT，Python。
- 定位：面向所有 AI Agent（Claude Code、Codex、DSH 等）的统一持久记忆层，由 Zilliz（Milvus 团队）维护。
- 特点：README 摘要显示其基于 **Markdown + 向量检索**，结合了“文件可读”与“语义检索”两端；适合需要语义搜索但不想维护复杂数据库的个人/团队。

### 6.4 Basic Memory（basicmachines-co/basic-memory）

- 热度与许可：约 5.0k star，AGPL-3.0，Python。
- 定位：通过 MCP 接入 Claude、Codex、Cursor、ChatGPT 的本地知识库。
- 特点：
  - 笔记以 Markdown 文件保存在本地，人类与 AI 双向读写并同步；
  - wikilink 与 observation 形成知识图谱；
  - 支持语义检索；
  - 强调“本地优先、永远可读”。
- 注意：AGPL 许可；产品化/商业集成需评估合规。

### 6.5 mcp-memory-service（doobidoo/mcp-memory-service）

- 热度与许可：约 2.2k star，Apache-2.0，Python。
- 定位：自托管持久记忆后端，同时提供 **REST API、MCP、OAuth、CLI、Dashboard**。
- 特点：捕获项目上下文、架构决策、代码模式；支持因果知识图谱（causal knowledge graph），声称毫秒级检索；适配 LangGraph、CrewAI、AutoGen、Claude Desktop 等。
- 适合：需要统一自托管服务、并在多个 Agent 框架/工具之间共享记忆的团队。

### 6.6 beads（gastownhall/beads）

- 热度与许可：约 3.0 万 star，MIT，Go。
- 定位：严格来说不是“对话记忆库”，而是**给 AI coding agents 的分布式图状 issue/任务追踪器**，底层使用 Dolt（Git for data），可用 `bd create / ready / update --claim / close / dolt push/pull` 管理工作依赖图。
- 意义：它代表了另一条重要路线——Agent 的长期记忆不应只记“事实”，还应结构化保存**任务、依赖、阻塞关系与进度**，避免长程任务丢失上下文。对 Krelcode 来说，这对应 Task/Plan/Working Context 与长期 Memory 的边界划分，而不是把所有东西都塞进 long-term memory。

### 6.7 边界说明：codebase-memory-mcp 与 Serena

- **codebase-memory-mcp**（约 5 万 star）：本地代码智能（索引代码、文档、基础设施形成持久图），更接近 Krelcode 的 Knowledge + Code Graph，而不是长期对话记忆。
- **Serena**（约 3.2 万 star）：MCP 代码语义检索/编辑工具包，提供 LSP 级语义能力；常被和记忆工具一起使用，但本身不是 memory store。

这说明“记忆”一词在生态中被泛化：选型时必须先明确你需要的是**事实/偏好记忆**、**代码知识**还是**任务状态**。

---

## 7. 框架内置记忆与 SDK

### 7.1 LangGraph + LangMem

- **LangGraph**（约 4.66 万 star，MIT）：提供 checkpointer（短期会话状态、断点恢复）与 **Long-term Store**（跨 thread、按 namespace 组织的长期存储）。
- **LangMem SDK**（langchain-ai/langmem，MIT）：面向 Agent 的长期记忆工具集，区分：
  - semantic memory（事实与知识）
  - episodic memory（过往经历/对话片段）
  - procedural memory（提示词/规则/做事方式）
  - 支持 hot-path（对话中实时提取）与 background（后台整理）两种记忆维护方式。
- 适用：已经使用 LangChain/LangGraph 生态，希望直接用官方抽象而不引入独立服务的项目。

### 7.2 LlamaIndex Memory

- LlamaIndex（约 5.33 万 star，MIT）作为文档处理与 RAG 平台，提供 `ChatMemoryBuffer`、`VectorMemory`、组合式 memory 等模块，并与向量存储和检索管线打通。
- 适合以文档/RAG 为主的 Agent；其长期记忆更偏“检索增强 + 对话缓冲区”，在记忆治理、审核队列、生命周期方面需要自建。

### 7.3 Haystack

- 约 2.73 万 star，Apache-2.0，定位“生产级 context engineering / RAG 编排”。提供 chat memory store 与记忆组件，配套已有向量库、检索器与 pipeline。
- 适合需要自行编排检索与记忆读写流程、并已有 Haystack 基础设施的团队。

### 7.4 CrewAI / AutoGen / AG2 / Semantic Kernel

- 这些 Agent 框架大多内置短期对话记忆（buffer、summary、向量记忆等），长期记忆通常通过集成 Mem0、Graphiti、mcp-memory-service 或自建存储实现。
- 选型建议：如果核心资产是 Agent 编排，记忆层可以外置，避免被单一框架锁定。

---

## 8. 研究前沿与评测体系

### 8.1 研究型方案

- **HippoRAG**（OSU-NLP，NeurIPS'24，约 4.2k star）：受海马体启发的长期记忆索引，将知识图谱与 Personalized PageRank 结合，用于多跳推理检索。它证明了“图结构 + 检索算法”在复杂多跳问答上优于纯向量 RAG。
- **SimpleMem**（约 3.9k star，ICML'26 标注）：面向 LLM Agent 的终身记忆，强调高效与多模态（文本 + 多模态）记忆。
- **Memorilla**（Snap-Stanford，约 1.7k star）：Latent Semantic Memory 方向。
- **MemGPT**（Letta 前身）：提出分层记忆与自我编辑记忆块，是后续很多“Agent 自主管理记忆”产品的思想源头。

### 8.2 基准数据集

- **LoCoMo**：长对话记忆问答基准，考察跨多轮对话的事实回忆与推理，被 Mem0、Graphiti 类工作广泛引用。
- **LongMemEval**：长程记忆评估，覆盖信息抽取、多会话推理、时间推理、知识更新、避免幻觉等维度，是当前衡量长期记忆系统的常见基准。
- **BEAM**：Mem0 2026 README 引用的大规模长上下文记忆基准（含 1M / 10M 版本）。
- **MemoryAgentBench** 等：更偏 Agent 记忆能力维度的评测集合。

### 8.3 如何正确看 benchmark

1. 同一指标下的结果高度依赖底层模型、检索 token 预算（如 top_200）、是否允许 agentic 多轮检索、是否使用专有云优化；
2. 需要区分 **retrieval-only**（只看是否召回正确片段）与 **end-to-end QA**（最终答案正确率）；
3. 生产环境更应关注 tokens/query、p50/p95 延迟、写入成本、噪声召回率与权限过滤，而不是单一分数；
4. 对企业知识/编码 Agent，公开 benchmark（偏个人对话记忆）与真实任务分布差异很大，应自建场景评测（Krelcode 的 `memory_ab_eval.py` 提供了可注入真实执行器的 A/B 框架，是更贴近实际的评测方法）。

### 8.4 资源清单

- `IAAR-Shanghai/Awesome-AI-Memory`（约 1.3k star）：AI Memory / LLM Memory 论文与系统清单；
- `TeleAI-UAGI/Awesome-Agent-Memory`（约 0.8k star）：收集 memory systems、benchmarks、papers，覆盖长期上下文、检索与记忆机制。

---

## 9. 关键架构维度横向对比

下表选取代表性项目做定性对比（“—”表示本次调研未从 README 确认，需进一步核对）：

| 项目 | 定位 | 存储/表示 | 检索 | 治理/生命周期 | 透明度 | 典型部署 | License |
|---|---|---|---|---|---|---|---|
| Mem0 | 通用记忆层 | 向量 + 图 + 实体 | 语义 + BM25 + 实体 + 时间 | 版本演进、ADD-only、生命周期 | SDK/API 层 | 库/SDK + 云 | Apache-2.0 |
| Letta | 有状态 Agent 平台 | memory blocks + archival/recall | 分块加载 + 检索工具 | Agent 自编辑 | 运行时可查 | 本地/云/自托管 | Apache-2.0 |
| Zep/Graphiti | 时序知识图谱 | 图（实体+时序边） | 图遍历 + 混合检索 | 时间有效性、provenance、增量更新 | 图可视化/查询 | 自托管/云 | Apache-2.0 |
| Cognee | 知识图谱记忆 SDK | 图 + 向量 + 本体 | 图/向量检索 | ECL 管线、本体 | 数据可检查 | 本地/自托管/云 | Apache-2.0 |
| MemOS | 记忆操作系统 | MemCube + 图 + 多模态 | 混合检索、异步调度 | 图可编辑、多库隔离 | 可编辑图 | 服务化 | Apache-2.0 |
| Hindsight | 学习型记忆 | — | — | 强调长期学习表现 | 文档化 | OSS server + 云 | MIT |
| OpenViking | 上下文数据库 | 虚拟文件系统（记忆/知识/技能） | 文件导航 + 摘要 + 检索 | 可人工检查编辑 | 高 | 自托管/Studio | AGPL-3.0 |
| Basic Memory | MCP 知识库 | Markdown + wikilink 图 | 语义 + 链接 | 人机双向编辑 | 高 | 本地 MCP | AGPL-3.0 |
| EverOS | 本地 Markdown 共享记忆 | Markdown 文件 | — | 多 Agent 共享 | 高 | 本地 | Apache-2.0 |
| agentmemory | Coding Agent 记忆 | 本地存储 + 图 + 混合索引 | 混合检索 | 置信度、lifecycle | 可检查 | 本地 hooks/CLI + REST | Apache-2.0 |
| memsearch | 跨 Agent 记忆层 | Markdown + 向量 | 语义检索 | — | 高 | 本地 | MIT |
| mcp-memory-service | 共享记忆服务 | 因果知识图谱 + 存储 | 图/语义 | — | Dashboard | 自托管 REST/MCP | Apache-2.0 |
| beads | 任务/依赖图 | Dolt 图数据库 | 查询/依赖图 | 状态流转 | CLI/图 | 本地 + 远端同步 | MIT |
| LangGraph+LangMem | 框架记忆 SDK | Store（namespace）+ checkpointer | 检索 + 语义/程序记忆 | 后台整合 | 代码/SDK | 应用内嵌 | MIT |
| LlamaIndex | RAG 框架记忆 | 索引/向量 + memory 模块 | 向量/混合 | — | 代码 | 应用内嵌 | MIT |

对比可以看出：

- **图/时序**能力最完整的是 Graphiti、Cognee、MemOS；
- **透明可读**最强的是 OpenViking、Basic Memory、EverOS、memsearch；
- **Coding Agent 接入**最顺的是 agentmemory、mcp-memory-service、Basic Memory（MCP）、beads（任务）；
- **轻量嵌入式**首选 Mem0、Memori、LangMem；
- **长期人格/有状态 Agent** 首选 Letta、Honcho。

---

## 10. 六个核心技术趋势

### 10.1 从“向量 RAG”走向“结构化 + 时序 + 图谱”

纯向量 RAG 难以表达“这个事实什么时候成立、现在是否还成立”“A 和 B 是什么关系”。因此：

- Graphiti 用带时间维度的边保存事实演化；
- Cognee 用本体/图模型把文档组织成可推理网络；
- MemOS 把记忆组织为可检查的图；
- Mem0 增加实体链接与时间感知检索；
- HippoRAG 用图 + PPR 做多跳检索。

可以预期，未来的 memory 系统会同时包含“记录型存储 + 向量索引 + 实体图”三种形态。

### 10.2 写入从“覆盖更新”转向“追加 + 检索侧判断”

Mem0 新版明确改为 ADD-only：不做 UPDATE/DELETE，避免 LLM 抽取时误删误改历史；但这也带来新问题——检索时必须判断哪条事实更新、更可信、更相关。Krelcode 目前采用候选审核 + `correct/forget/revoke` 显式治理 + revision 控制，本质上更谨慎；两种路线可以互补：写入侧保留审计与显式修正，检索侧融合时间/置信度信号。

### 10.3 “透明可读”成为差异化卖点

OpenViking 的 `viking://` 虚拟文件系统、Basic Memory/EverOS/memsearch 的 Markdown 源、agentmemory 的可检查本地存储，都在回应同一个痛点：开发者不信任黑盒 embedding 记忆，无法确认模型“到底记住了什么、为什么这么回答”。透明度直接带来可调试性、可编辑性与合规性。

### 10.4 后台异步整理与“巩固”能力

MemOS 的 MemScheduler、LangMem 的 background memory manager、agentmemory 的 lifecycle、Hindsight 的“learning”定位，都指向同一能力：在对话之外异步做提取、去重、合并、冲突消解、过期清理。Krelcode 的 AutoDream 已经具备类似雏形（重复合并、冲突提案、碎片整理、路径失效检查），这类能力正从“高级特性”变成标配。

### 10.5 MCP / CLI / hooks 成为跨工具标准接入方式

Coding Agent 生态里，记忆服务普遍提供 MCP server（Basic Memory、mcp-memory-service、mem0/OpenMemory、EverOS 等）或 CLI/hooks（agentmemory、beads、memsearch）。原因很直接：用户同时用 Claude Code、Codex、Cursor、IDE 插件，没有一个统一协议就无法共享记忆。MCP 正在事实上成为“记忆工具接入层”。

### 10.6 评测从“记得多”转向“任务成功与污染成本”

早期宣传喜欢强调“存了多少条、召回率多少”。现在越来越多项目开始报告：

- LoCoMo/LongMemEval 分数与每查询 token 数；
- p50/p95 延迟；
- 错误记忆（污染）导致的错误答案；
- 任务成功率 A/B（有 memory vs 无 memory）。

这与 Krelcode `memory_ab_eval.py` 强调“任务成功、污染率、token、延迟”，而不是“记住更多”，方向一致。

---

## 11. 风险、边界与常见误解

### 11.1 Memory ≠ RAG Knowledge ≠ Task State

- **RAG/Knowledge**：回答“文档里写了什么”，随文档版本变化，需要引用来源；
- **Memory**：回答“过去交互/任务中学到了什么、用户偏好、稳定约束”，需要生命周期与审核；
- **Task/Working State**：回答“当前任务进行到哪一步、有哪些文件改动/审批/待办”，任务结束后通常不需要长期保留；
- **Procedural Memory**：回答“应该按什么流程做事”，更接近 Skill/规则/Playbook。

把这些混在一个向量库里会导致污染、过期信息和安全边界模糊。Krelcode 明确区分 Working Context / Knowledge / Memory / Compact，并规定 Memory 只能是 Evidence，这是比较完整的分层。

### 11.2 记忆投毒与提示词注入

长期记忆天然是攻击面：一次恶意网页内容或工具输出被写入记忆后，未来每次会话都可能被注入。风险包括：

- Memory 被当作 Instruction 提升权限；
- 敏感凭据被写入记忆并跨会话泄漏；
- 多作用域/多作用域隔离失效导致跨用户数据泄漏。

缓解手段：写入前脱敏、Evidence 与 Instruction 分权、envelope 转义、作用域/ACL/敏感度 fail-closed 过滤、人工审核队列、lineage 审计（只记 ID/hash 不记正文）。

### 11.3 成本与延迟

LLM 抽取、冲突检测、后台整理都需要额外模型调用。很多开源库默认在每次写入时调用 LLM，在高并发场景下成本可能超过推理本身。需要关注：

- 写入是否异步/批处理（MemOS MemScheduler、Mem0 single-pass、LangMem background）；
- 检索是否单次（single-pass）还是多轮 agentic（延迟与 token 差数倍）；
- 常驻索引 vs 按需展开（Krelcode `MEMORY.md` + `memory_search` 就是典型 token 控制设计）。

### 11.4 Benchmark 误导

如前文所述，要警惕把云版 benchmark 当成 OSS 表现、把 retrieval-only 指标当端到端能力、把聊天记忆基准套到编码任务上。选型时最好用自己真实任务做小规模 A/B。

### 11.5 License 与治理

AGPL-3.0（OpenViking、Honcho、Basic Memory）对闭源商业集成有传染性要求；部分项目为 NOASSERTION（Memori、memU、Serena 等），需与法务确认；同时云托管服务通常有独立商业条款。企业选型必须把许可证、数据驻留、自托管能力列入硬性评估项。

---

## 12. 选型与落地路线图

### 12.1 按场景选型速查

| 场景 | 推荐方向 | 代表项目 |
|---|---|---|
| 产品内嵌通用长期记忆 API | 轻量 SDK / 服务 | Mem0、Memori、LangMem、Supermemory |
| 需要时序事实/知识图谱/关系推理 | 图记忆 | Graphiti/Zep、Cognee、MemOS |
| 长期有状态助手、用户画像、自编辑记忆 | Agent 平台/用户建模 | Letta、Honcho |
| 企业知识 + 权限 + 多数据源 | 图 + 本体 + 托管 | Cognee、Graphiti、MemMachine |
| Coding Agent 跨工具共享项目记忆 | 本地优先 + MCP/hooks | agentmemory、EverOS、memsearch、Basic Memory、mcp-memory-service |
| 长任务计划/依赖管理 | 任务图 | beads（或复用宿主任务系统） |
| 完全透明、文件即真相 | Markdown/虚拟 FS | Basic Memory、EverOS、OpenViking、memsearch |
| 已在 LangChain/LlamaIndex/Haystack 生态 | 框架内建 | LangGraph Store + LangMem、LlamaIndex Memory、Haystack |
| 研究/评测 | 基准 + 研究算法 | LoCoMo、LongMemEval、BEAM、HippoRAG、SimpleMem |

### 12.2 自建 vs 引入的决策树

```text
是否需要完全掌控数据/合规自托管？
  ├─ 是 → 是否接受图数据库/LLM 抽取的复杂度？
  │        ├─ 是 → Graphiti / Cognee / MemOS / 自建图+向量
  │        └─ 否 → Markdown/SQLite 本地方案（EverOS、Basic Memory、自建）
  └─ 否 → 是否要求极低接入成本？
           ├─ 是 → Mem0 / Memori / 云托管
           └─ 否 → 按功能选（时序→Graphiti，状态 Agent→Letta）
```

### 12.3 分阶段落地路线图（适用于自研团队）

- **Phase 0：最小可运行闭环**
  - 有界索引（类似 `MEMORY.md`）常驻 + 按需检索工具（`memory_search`）
  - 明确作用域（user/project/session）与脱敏
  - 显式写入命令与修订/删除能力
- **Phase 1：写入治理**
  - 候选队列 + 审核（suggest/auto）
  - 去重、冲突检测、Why/How 结构校验
  - 生命周期、墓碑、lineage 审计
- **Phase 2：检索与注入工程化**
  - 混合检索（BM25 + 向量 + 实体）与可解释打分
  - 注入侧预算、稳定/动态缓存边界、Evidence 信任等级
  - 观测指标（命中、token、注入耗时）
- **Phase 3：结构化与时序**
  - 实体链接、时间有效性、provenance
  - 离线整理（合并重复、过期清理、冲突提审）
- **Phase 4：开放与跨工具**
  - MCP server / CLI / hooks 接入其他 Agent 工具
  - 导出/导入格式、只读虚拟文件系统视图
  - 回归评测：A/B 任务成功率、污染率、P95 延迟

---

## 13. 与 Krelcode 自研 Memory 的对照分析

### 13.1 Krelcode 当前能力定位

Krelcode（当前代码库 `src/krelcode/state/session/memory*.py` 等）的 Memory 设计具有以下特点：

- **三作用域**：user（`~/.krelcode/memory/entries.jsonl`）、project（`.krelcode/memory/entries.jsonl`）、session（`sessions/<id>.jsonl`）；
- **权威与视图分离**：JSONL 是权威数据源，`MEMORY.md` 与 `topics/*.md` 是可重建视图；索引严格限长（≤200 主题、每行 150 字符、总 24k 字符），正文按需通过只读 `memory_search` 展开；
- **并发与一致性**：每 scope 独立 `*.revision` sidecar + 跨进程 `*.lock`，过期写抛 `MemoryRevisionConflict`；单条记录保存 revision 与 writer_id；
- **写入治理**：`feedback/project` 必须带 Why/How；候选提取（“记住”、纠正、测试命令复用等）→ candidates.jsonl → 人工 accept/reject 或 auto 模式阈值晋级；写入前脱敏、规范化去重、冲突检测；
- **生命周期与审计**：AutoDream 离线治理（重复合并、冲突、Topic 碎片、绝对路径失效），lineage.jsonl 内容无关审计（只含 ID/scope/revision/hash/action）；
- **安全边界**：Memory 固定为 L7 Evidence（untrusted、requires_validation、不可缓存），不进入 Instruction；`MemoryAccessGrant` 对 scope/type/sensitivity/id 做 fail-closed 白名单；
- **观测与评测**：`memory_loaded / memory_written / memory_candidate` 事件（无正文）；`memory_recall_eval.py` 与 `memory_ab_eval.py` 提供召回评测与注入真实执行器的 A/B 评测。

从开源横向对比看，Krelcode 在**治理、审计、证据边界、候选审核、token 控制、A/B 评测**方面已经达到甚至超过多数开源方案；相对欠缺的是**图/实体关系、显式时间有效性、混合检索适配器（BM25/向量）、跨工具 MCP/CLI 共享、文件式透明浏览**。

### 13.2 可借鉴清单（按优先级）

| 优先级 | 借鉴点 | 来源参考 | 对 Krelcode 的具体落点 |
|---|---|---|---|
| P0 | 实体链接 + 多信号检索融合 | Mem0 | `score_memory_entry` 已是可解释加权；可在召回前抽取查询实体并做 entity boosting；接 BM25/向量 adapter |
| P0 | 只读虚拟文件系统 / 导出视图 | OpenViking、Basic Memory、EverOS | 基于现有 JSONL + MEMORY.md/topics 派生只读 `memory://` 树或导出目录，保持 JSONL 权威不变 |
| P1 | 时间有效性建模 | Graphiti / Zep | 现有 revalidation/tombstone 基础上引入 `valid_from / invalidated_at / superseded_by`，支持“当前状态 vs 历史”查询 |
| P1 | 跨工具 MCP 接口 | agentmemory、memsearch、mcp-memory-service、Basic Memory | 复用现有 `MemorySearchTool` 与作用域/授权层，暴露 MCP server 给其他 coding agent；注意 MCP 侧只读/写入权限分离 |
| P1 | 混合索引 adapter 化 | Mem0、memsearch | 已有 `MemoryBm25Port` 等 Protocol，可补本地向量索引（sqlite-vec/本地 embedding）并保留降级路径 |
| P2 | 实体/话题图与 Knowledge 联动 | Cognee、MemOS | 利用现有 `code_entities` 锚点与 Knowledge 实体 ID，构造 Memory–Knowledge–Code Graph 关联视图 |
| P2 | 异步巩固/调度 | MemOS MemScheduler、LangMem background | 扩展现有 AutoDream 为可调度、可重试、有 outbox 的后台整理，避免阻塞前台 turn |
| P2 | 编码任务专用评测 | 自建 + LoCoMo/LongMemEval 方法学 | 扩充 `memory_ab_eval.py` 场景：测试命令变更、架构决策、过时 API、错误修复复用、跨分支上下文等 |

### 13.3 不建议照搬的部分

- **纯黑盒 embedding 存储**：与 Krelcode 的可审计/可人工审核/脱敏设计冲突；
- **用长期 Memory 替代 Task State / Working Context**：beads 的价值在于任务图独立性，Krelcode 已有明确分层，应保持；
- **直接套用聊天记忆 benchmark 判断 coding agent 记忆质量**：任务分布差异大，应以真实编码任务 A/B 为准；
- **无审核的自动覆盖/自动删除**：Mem0 的 ADD-only 是一种取舍，但 Krelcode 当前保留人工审核与显式修正更符合 Evidence-only 安全模型。

---

## 14. 附录：术语表与资源清单

### 14.1 术语表

- **Working Memory / Working Context**：当前任务现场，随 turn/会话变化。
- **Semantic Memory**：稳定事实、偏好、项目约束等。
- **Episodic Memory**：具体事件、决策与经历，带时间线。
- **Procedural Memory**：做事流程、规则、技能。
- **Entity Linking**：把文本中提到的人、项目、工具、文件等链接到统一实体。
- **Temporal Knowledge Graph**：边带时间有效性的知识图谱，可回答“何时为真”。
- **Consolidation**：离线整合/巩固，去重、合并、总结、失效清理。
- **Evidence vs Instruction**：信息材料与行为指令分权，Memory 通常只能作为 Evidence。
- **MCP（Model Context Protocol）**：模型/Agent 连接外部工具与资源的开放协议，当前被大量记忆服务用作接入层。

### 14.2 参考项目清单

| 仓库 | Stars（2026-12） | License | 一句话说明 |
|---|---:|---|---|
| `mem0ai/mem0` | ~70.8k | Apache-2.0 | 通用 Agent 记忆层，多信号检索 + 实体链接 + 时间感知 |
| `letta-ai/letta` | ~25.8k | Apache-2.0 | 原 MemGPT，有状态 Agent / memory blocks / 自编辑记忆 |
| `getzep/graphiti` | ~33.7k | Apache-2.0 | 时序知识图谱记忆框架 |
| `topoteretes/cognee` | ~34.1k | Apache-2.0 | 知识图谱记忆 SDK，ECL 管线 + 本体 |
| `MemTensor/MemOS` | ~12.7k | Apache-2.0 | 记忆操作系统，MemCube + 图记忆 + 异步调度 |
| `hindsightai/hindsight` | ~75.5k | MIT | 学习型 Agent Memory，OSS + 云 + paper |
| `MemoriLabs/Memori` | ~18.8k | NOASSERTION | 面向 Agent 行为的通用记忆基础设施 |
| `supermemoryai/supermemory` | ~32.3k | MIT | Memory & Context Engine，可本地运行 |
| `volcengine/OpenViking` | ~43.9k | AGPL-3.0 | `viking://` 虚拟文件系统上下文数据库 |
| `plastic-labs/honcho` | ~8.6k | AGPL-3.0 | 有状态 Agent 记忆库 / 用户建模 |
| `NevaMind-AI/memU` | ~14.7k | NOASSERTION | 跨 Agent 个人记忆 |
| `MemMachine/MemMachine` | ~3.1k | Apache-2.0 | 通用记忆层 |
| `memodb-io/memobase` | ~3.0k | Apache-2.0 | 用户画像式长期记忆 |
| `Mirix-AI/MIRIX` | ~3.5k | Apache-2.0 | 多 Agent 个人助理记忆（多模态/屏幕活动） |
| `rohitg00/agentmemory` | ~31.0k | Apache-2.0 | Coding Agent 本地优先记忆，hooks + REST |
| `EverMind-AI/EverOS` | ~14.1k | Apache-2.0 | 本地 Markdown 共享记忆（30+ Agent） |
| `zilliztech/memsearch` | ~3.1k | MIT | Markdown + 向量检索的统一记忆层 |
| `basicmachines-co/basic-memory` | ~5.0k | AGPL-3.0 | Markdown + wikilink 知识图谱 MCP 知识库 |
| `doobidoo/mcp-memory-service` | ~2.2k | Apache-2.0 | 自托管 REST/MCP 记忆服务 + 因果知识图谱 |
| `gastownhall/beads` | ~29.8k | MIT | Coding Agent 任务/依赖图（Dolt），非对话记忆库 |
| `langchain-ai/langgraph` | ~46.6k | MIT | Agent 编排 + checkpointer + long-term Store |
| `langchain-ai/langmem` | ~1.8k | MIT | LangChain 官方长期记忆 SDK |
| `run-llama/llama_index` | ~53.3k | MIT | 文档处理/RAG 平台 + Memory 模块 |
| `deepset-ai/haystack` | ~27.3k | Apache-2.0 | 生产级 context engineering / RAG 编排 |
| `OSU-NLP-Group/HippoRAG` | ~4.2k | — | 海马体启发的图检索长期记忆（NeurIPS'24） |
| `aiming-lab/SimpleMem` | ~3.9k | — | 高效终身记忆（文本+多模态） |
| `IAAR-Shanghai/Awesome-AI-Memory` | ~1.3k | Apache-2.0 | AI Memory 论文/系统清单 |
| `TeleAI-UAGI/Awesome-Agent-Memory` | ~0.8k | — | Agent Memory 系统/基准/论文清单 |

### 14.3 常用基准

- LoCoMo
- LongMemEval
- BEAM（1M / 10M）
- MemoryAgentBench

---

## 15. 结论

Agent Memory 已经从“附加的向量检索”发展成一个独立、快速分化且高度活跃的基础设施赛道。本次调研可以概括为五点结论：

1. **没有单一最优方案**：图/时序（Graphiti、Cognee、MemOS）、透明文件化（OpenViking、Basic Memory、EverOS、memsearch）、轻量嵌入（Mem0、Memori、LangMem）、有状态 Agent（Letta、Honcho）分别解决不同问题。
2. **治理与安全正成为核心竞争力**：生命周期、审核、冲突、权限、provenance、审计与评测，比单纯“召回率”更能决定生产可用性。
3. **本地优先 + MCP 正在改变 Coding Agent 生态**：跨 Claude Code/Codex/Cursor 的记忆共享会越来越标准化，文件可读与可审计是重要卖点。
4. **Benchmark 需要谨慎解读**：开源与云版差异、检索口径差异、任务分布差异都很大，真实任务 A/B 才是最终依据。
5. **对 Krelcode 而言，现有自研 Memory 的分层与治理思路已经相当领先**，下一步最值得做的是在保持 JSONL 权威、Evidence-only 边界与 revision 并发安全的前提下，补上实体链接/混合检索、时序有效性、只读透明视图与 MCP 跨工具接入，并用更贴近编码任务的评测持续验证收益。

---

*本文基于 2026-12 GitHub API 查询结果与各仓库 README 摘要整理；项目热度与功能演进较快，落地前请以各项目最新文档与许可证为准。*
