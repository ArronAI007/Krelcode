# 架构维护手册（Architecture maintenance）

本文记录维护 Krelcode 架构闸门时的**可复用操作规则**——都是实际踩过坑之后总结出来的，
不是风格偏好。配合以下文件阅读：

- [`ARCHITECTURE.md`](../ARCHITECTURE.md) — 分层与各层职责（§21 是契约层边界）
- [`docs/compatibility-facades.md`](compatibility-facades.md) — 兼容门面的退休政策
- `architecture/baseline.toml` / `architecture/compatibility_facades.toml` — 机器可读基线
- `tests/test_architecture.py` / `tests/test_contracts_purity.py` / `tests/test_compatibility_facades.py`

---

## 0. 闸门优先：先让闸门变绿，再加新特性

关键门禁步骤顺序（权威定义与按改动范围的子集见 [`AGENTS.md`](../AGENTS.md) §1；
`.github/workflows/ci.yml` 属本机材料、不入库，仅本地参考）：

```bash
python scripts/check_architecture_ratchet.py --base-ref <base>
python scripts/check_compatibility_facades.py
python -m pytest -q tests/test_architecture.py tests/test_compatibility_facades.py
python -m mypy
python -m ruff check src scripts tests
python -m pytest -q                     # 全量
python -m build
```

闸门变红时所有边界投资停止产生收益。**修闸门而不是抬基线**：
`baseline.toml` 的体积上限与复杂度计数（`[complexity]` 的 `modules` /
`packages` / `contract_modules`）都只允许下调或删除，新增/上调会被
`check_architecture_ratchet.py` 直接拒绝（这是设计，不是障碍）。

`[complexity]` 的计数口径：`modules` = `src/krelcode/**/*.py`（不含 `__init__.py`），
`packages` = `src/krelcode` 下含 `__init__.py` 的目录数，`contract_modules` =
`src/krelcode/contracts/**/*.py`（不含 `__init__.py`）。加新能力前先问
"是否需要新模块/新包/新契约文件"；需要时优先合并或删除旧模块腾出额度，
少开新包与新增 contracts 文件本身就是减复杂度。

---

## 1. 拆分模块：只重定向导入，绝不加转发层

**规则**：把一个模块按职责拆成 `A` + `B` 时，把**所有导入方直接指向新模块**，
不要在原模块里 `from .b import X` 再导出。

理由：再导出会形成 `A → B → A` 的环，`test_module_cycles_match_the_frozen_baseline`
必然失败；而"环"恰恰是拆分想消除的东西。

操作步骤：

1. 用 AST 定位要迁移的类/函数（含 `decorator_list` 的行号——`ClassDef.lineno`
   不含装饰器，按它切会丢 `@dataclass`）；
2. 生成新模块：docstring + 精简 import + 迁移体；
3. 把每个 `from <旧模块> import <名字>` 按目标模块分组重写成新的绝对导入；
4. 删除旧模块中的定义，**不要**留下转发；
5. `pytest --collect-only -q`（0 error 才继续）→ `mypy` → 目标测试。

拆分方向的反向验证：拆分完成后跑

```bash
PYTHONPATH=src python -c "import krelcode.<包>"
```

不要只看"能不能导"，还要确认拆分后的模块**没有反向 import 原模块**：

```bash
grep -n "from \.<旧模块> import" <新模块>.py
```

### 1.1 新模块不得反向依赖原模块

拆 `contracts/runtime.py → contracts/runtime_ports.py` 时，新模块若需要原模块的
基础类型，环依然存在。正确做法是把**共享基础类型下沉到第三个模块**
（例如 `runtime_ports.py`、`pool_support.py`、`behavior_trial_support.py`），
让 `原模块 → 新模块` 与 `新模块 → 支持模块` 两条边都单向。

### 1.2 体积上限是硬约束，不是建议

- 单文件 ≤ 800 行（`file_size.max_unlisted_lines`）；
- 已在基线中的文件只能缩小；缩小到 ≤ 800 后应**删除基线条目**；
- 拆分粒度按**职责**切（状态/策略/调度/观测、装配/模型/工具/回填），
  不要按行数机械切。

`tests/test_architecture.py::test_oversized_files_match_the_frozen_baseline`
要求 `current == limit`，所以新增行数要么拆掉，要么在同文件内回收
（合并可单行化的 import、删掉 `_helper` 改内联调用、折叠类体内多余空行）。

---

## 2. 批量重写 import 的三条硬规则

一次性改 100+ 个文件的导入是常见操作（拆分、门面退休），必须遵守：

### 2.1 锚定 `from __future__ import annotations` 之后

脚本插入 import 时，"插到第一个 import 之前"会把
`from __future__ import ...` 挤到第二行 → `SyntaxError: from __future__ imports
must occur at the beginning of the file`（一次造成 179 个收集错误）。

正确锚点：模块 docstring 结束处 → `__future__` 行之后 → 第一条 import 之前。

### 2.2 保留原有导入风格（相对 vs 绝对）

原导入是 `from krelcode.decision.agent.turn.runtime_state import X`（绝对）就重写成绝对；
原导入是 `from .runtime_state import X`（相对，且文件确实在该包内）才用相对。
在测试文件里生成相对导入会得到
`ModuleNotFoundError: attempted relative import with no known parent package`
（一次造成 68 个收集错误）。

### 2.3 保留缩进、不要拆坏括号块

函数内/`if TYPE_CHECKING:` 内的导入也在 `ast.walk` 范围内。替换整条语句
（`node.lineno … node.end_lineno`）时必须复用原行的缩进；对多行括号导入
要整块替换，不能只替换首行（否则残留 `)` 与续行，造成 `IndentationError`）。

### 2.4 mypy 不保证语法：先 `compile()` 再 mypy

**这条是踩出来的。** 重写脚本若把一条跨行 import 压成单行却没删掉续行，会留下

```python
from x import a, b, c        # 已替换为单行
    d,                        # ← 孤立续行，SyntaxError
)
```

`mypy` 对这类文件的报告常常只指向别处（或干脆不报），于是一批残骸能活着穿过
mypy 直到底层语法真的被触发。**批量改完 import 后先做语法自检**：

```bash
python - <<'EOF'
import pathlib
bad = []
for p in list(pathlib.Path("src").rglob("*.py")) + list(pathlib.Path("tests").rglob("*.py")):
    try:
        compile(p.read_text(encoding="utf-8"), str(p), "exec")
    except SyntaxError as exc:
        bad.append((str(p), exc.lineno))
print(bad)
EOF
```

**每次批量重写后立刻执行**：

```bash
python -m compileall -q src tests            # 或上面的 compile() 循环
python -m pytest tests/ --collect-only -q   # 必须 0 error
python -m mypy
```

---

## 3. 门面（compatibility facade）退休

政策见 [`docs/compatibility-facades.md`](compatibility-facades.md)。操作要点：

### 3.1 映射必须来自门面的**自身陈述**，不能来自 `new_imports`

反例（真实事故）：`src/krelcode/execution/tools/base.py` 的清单写

```toml
new_imports = ["krelcode.contracts.tool"]
```

但它实际从 `krelcode.execution.safety.tool_context` 再导出 `ToolContext`——那是个
`__post_init__` 会自动挂载 `ExecutionSandbox` 的子类。

按"单目标 → 所有名字都指向该目标"机械重写后，148 个文件的 `ToolContext`
变成裸契约 DTO：`sandbox=None`，`SessionController` 的测试**挂起**（等
`asyncio.Event` 永不触发）而不是报错。

**规则**：解析门面源码里的 `from X import name`，建立权威 `name → 模块` 表；
`new_imports` 只用来做健全性检查。同名符号遮蔽（`contracts.tool.ToolContext`
vs `safety.tool_context.ToolContext`）时必须以后者的**实际来源**为准。

### 3.2 冻结的治理契约会 pin 住**文件路径**

`src/krelcode/scheduling/benchmarks/acceptance_models.py` 把门面文件路径当作 evidence
artifact（`src/krelcode/execution/tools/base.py`、`src/krelcode/decision/agent/prompt_assembler.py` …），
并由 `tests/test_step112_final_acceptance.py` 用 hash 冻结。删除这些门面会让
验收契约失败：

```
AssertionError: ('secret-path-protection', 'src/krelcode/execution/tools/secret_guard.py')
```

退休前先扫一遍：

```bash
grep -rn "src/krelcode/[a-z_/]*\.py" --include='*.py' src/krelcode/scheduling/benchmarks/ | grep -v pycache
```

被 pin 的门面要么保留，要么连同验收契约的 hash 一起做一次**评审过的**变更。

### 3.3 退休批次要分层

先删零引用（无风险）→ 再重定向 + 删除有余量的 → 被治理契约 pin 的留到最后单独处理。

---

## 4. 契约层（`contracts/`）纯度

规则与预算见 [`ARCHITECTURE.md` §21](../ARCHITECTURE.md)。维护要点：

- 需要字节/路径的契约用 `str` / `bytes` / `Path` **类型注解**表达，转换交给
  `core/paths.py`、`core/trace_ids.py`、`core/abort.py`；
- 时间戳、id、熵由**调用方注入**，不要在 DTO 构造时产生（`time`/`uuid` 有用量预算，
  只允许下降）；
- 纯函数**允许**留在契约层：`contracts/plan_ops.py` 是纯的（只依赖入参与 DTO），
  且被 `agent`/`safety`/`tools`/`session`/`ui` 共用——把它搬到 `agent/turn` 会立刻让
  `tools`/`safety` 反向依赖 `agent`（依赖闸门会挡）。**判据是纯度，不是"像业务逻辑"**。

### 4.1 域归属与体积：`architecture/contracts_domains.toml`

`contracts/` 是事实上的第二内核（188 个模块、约 61k 行）。清单解决三件事：

- **每个模块必须登记一个域**（20 个域），新增模块不登记 → `tests/test_contracts_domains.py`
  失败；拆超限文件时目标域是确定的（拆出来的文件留在原域并补登记）；
- **聚合面（`__init__`/`_aggregateN`）只做再导出**，不许定义类或函数；
- **前缀规则只对新模块生效**：域内成员共享域名前缀，历史例外登记在
  `[prefix_exceptions]`，清单只减不增。

### 4.2 "派生不许住在 DTO 模块"

契约层最贵的错误不是文件太长，而是**造形状的函数住在形状里**：读者以为在看字段定义，
实际在读业务推导。闸门规则（`derivation_violations`）：

> 一个模块若定义了 ≥3 个 dataclass，它的顶层公开函数就不许返回这些 DTO；
> `from_`/`to_`/`as_` 是形状自身职责，放行。

派生逻辑放 `*_derivation.py` / `*_state_objects.py`。命名规则：`<x>_derivation`
与其 DTO 模块 `<x>` 同域（派生模块继承被派生对象的命名，不为它另造域名）。

**迁移一条派生函数的固定动作**（本轮清完 20 条，平均 15 分钟/条）：

1. 把函数连同它**独占**的私有辅助/常量一起搬出（被 DTO 的 `__post_init__` 用到的
   `_strings` 之类必须留下；判断依据是"其余定义是否还引用它"，注意不要漏掉 class
   里的引用——只扫顶层函数会误判）；
2. 新模块从原模块导入它用到的 DTO；
3. 重定向消费者（`from krelcode.contracts.x import f` → `...x_derivation`），
   汇总面 `_aggregateN` 同步；
4. 原模块 `__all__` 删条目（公开面诚实性闸门会检查）；
5. 清单：域名列表加 `<x>_derivation`，删除 `[derivation_exceptions]` 对应条目。

20 条全部清空后 `[derivation_exceptions]` 已从清单删除；闸门现在是"默认没有例外"。

**写闸门时必须反向验证**：先用一处真实违规证明它会失败，再相信"零违反"。
实例：最初版规则只匹配 `ast.Name`，而 `@dataclass(frozen=True)` 是 `ast.Call`，
于是 DTO 检测永远为空、规则形同虚设，"0 违反"是假象。

---

## 5. 单一所有者：布局、配置

### 5.1 磁盘布局

`.krelcode/**` 的路径家族只能由 `core/layout.py` 计算：

- `WorkspaceLayout.for_workspace(root)` → 项目级家族；
- `UserLayout.for_home(home)` / `UserLayout.default()` → 用户级家族；
- 需要**相对**目录的调用方（`jobs/shell.py` 等）用 `WORKSPACE_DIRNAME` +
  `JOBS_SUBDIR` 这类常量，不要自己拼 `.krelcode`。

新的 `Path` 拼接前先看：`grep -n '"\.krelcode"' <file>`。若命中的是
**文件扫描忽略清单**（`{".git", ".krelcode", ...}`）或
`path.parent.name == ".krelcode"` 判定，那属于策略，不是布局，可以保留。

### 5.2 配置

`core/settings.py` 是 schema 所有者：

```python
settings = Settings.from_config(merged_config)
settings.runtime.max_concurrency   # 已应用默认值与下界
settings.issues                    # 被容忍的问题，装配时打印为 "[config] ..."
settings.section("legacy")         # 未迁移消费者的原始视图
```

新代码不要再用 `config.get("x") or {}` + `isinstance` 兜底；新增键时在
`core/settings.py` 补字段（容忍 coercion + issue 报告），保持"坏值回退默认、
不阻断启动"的既有语义。

---

## 5.1 扩展点：新增 provider / 工具 / 前端

| 扩展 | 落点 | 必须做 | 不许做 | 验证 |
|---|---|---|---|---|
| provider | `llm/providers/` | 实现 `stream()` 统一事件流；声明 `capabilities`；规范化 `finish_reason`/`usage`；错误转 `StreamFinished` | 在 `agent/` 里判断 wire 格式；在适配器里执行工具 | `test_provider_tool_streaming.py`；`test_new_provider_adapter_without_kernel_change` |
| 工具 | `tools/builtin/` 或 `tools/extension/` | 统一 `ToolSpec` + 显式 `permission`；错误是 `ToolResult`；发开始/结束事件 | 依赖 `session`/`agent` 内部；在工具里判断审批 | `test_tool_schema.py`；`test_extension_tools_share_registry` |
| 前端 | `ui/` `webui/` `channel/` | 只订阅 `EventBus`、只发命令；渲染只依赖事件字段 | 持有 `AgentLoop`；直接调用工具；读会话内部状态 | `test_channel_task_events.py`；`test_events_render_without_loop` |
| 上下文来源 | `agent/context/*_source.py` | 声明 `name`；失败隔离；稳定 `content_hash` | 让单个来源抛穿整轮 | `test_source_failure_emits_warning` |

通用检查清单：

1. 新增文件后跑 `pytest --collect-only -q`，确认 0 error。
2. 新增模块必须在 `architecture/turn_phases.toml`（turn 内）或依赖白名单（新包）登记。
3. 新增 provider/工具不得修改 `agent/turn` 与 `contracts/` 的分层边。
4. 在 `architecture/harness_baseline.toml` 的对应 `FR` 下补 `tests` 与 `assertions`，否则基线门禁不会覆盖它。

## 6. 类型检查（mypy）常见坑

### 6.1 `**dict[str, str]` 会绑到不相关的参数

```python
await self._emit(RunStarted(user_input, turn_id=tid, **correlation))
# error: Argument 3 has incompatible type "**dict[str, str]"; expected "float"
```

`**` 展开后 mypy 认为可能填充**所有**剩余参数，包括继承来的 `float` 时间戳。
用 `TypedDict` 描述确切的键集合即可（`RunCorrelation`）。

### 6.2 协议端口要写全宿主实际提供的成员

`emit_context_manifest(host: ContextManifestHostPort)` 要求 `task_capability_lock`；
`ContextTurnHostPort` 少声明一个成员，coordinator 就无法把自己传进去
（`Argument 1 has incompatible type`）。端口是契约：**缺成员就补，不要 cast**。

### 6.3 类方法的 `cls` 要泛型化

```python
@classmethod
def from_dict(cls, raw: Mapping[str, object]) -> "TraceLink":   # 子类会丢类型
```

改成 `_T = TypeVar("_T", bound="TraceLink")` +
`def from_dict(cls: type[_T], ...) -> _T`，否则 嵌套 DTO 的 `from_dict()`
被当作 `TraceLink`，集合/生成器处必然报错。

### 6.4 mixin 的 mypy 策略

把大类的方法按职责拆到 mixin 时，mixin 依赖宿主属性，mypy 会报
`attr-defined` / `no-any-return`。项目采用**显式 pragma**（在文件顶部）：

```python
# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"
```

只对"宿主由具体类提供的 mixin"使用，并在 docstring 里写明宿主是谁。
跨 mixin 的逻辑依赖（`RuntimeCoordinator._helper` 之类）要建 `*Host` Protocol
或在 mixin 里声明属性，不要用 `Any`。

---

## 7. 前端/宿主健壮性：不要把失败变成挂起

**规则**：输入源、后台读取线程、事件泵的异常必须**终止前台**，不能静默吞掉。

反例（真实事故）：`ui/conversation_host.py` 的 `reader()` 只捕获
`KeyboardInterrupt`/`EOFError`，其余异常逃逸 → reader 任务静默死亡 →
`process_inputs` 永远等在下一条输入 → `run_repl()` 不返回 → **CI 挂住**。

正确做法：

```python
except BaseException as exc:      # noqa: BLE001
    reader_error = exc            # 记录
    await raw_inbox.put(None)     # 关闭管线
    return
...
if action is None:
    ...
    if reader_error is not None:
        raise reader_error        # teardown 之后把失败暴露出来
```

任何"等待外部输入/事件"的循环都要问一句：**上游死了，这个循环能退出吗？**

---

## 8. 验证协议：如何区分"我弄坏的"和"本来就坏"

### 8.1 基线对照

```bash
# 当前树失败集合
python -m pytest -q 2>&1 | grep '^FAILED' | sed 's/ - .*//' | sort > /tmp/fail_now.txt

# 基线（不污染工作区）
git worktree add -q /tmp/base <基准提交>
cd /tmp/base && PYTHONPATH=/tmp/base/src python -m pytest <失败的用例> -q
cd - && git worktree remove --force /tmp/base

comm -23 /tmp/fail_now.txt /tmp/base_fails.txt   # 新增失败（必须是空）
```

不要用 `git stash` 做对照——如果所有改动都已提交，`stash` 是空的，
你会误以为"基线也失败"。

### 8.2 先跑收集

`pytest --collect-only -q` 是成本最低、信号最强的检查：任何语法/导入错误都会在
几秒内暴露，而不是等到长跑第 40%。

### 8.3 长任务放后台 + 轮询

全量约 8–9 分钟，容易超过单次命令超时：

```bash
nohup bash -c 'python -m pytest -q > /tmp/full.log 2>&1; echo EXIT=$? >> /tmp/full.log' &
sleep 300; tail -3 /tmp/full.log
```

若日志长时间不前进（`%cpu ≈ 0`），说明有测试挂起：用
`python -m pytest tests/ -q -p no:randomly --collect-only` 拿到确定性顺序，
按已完成用例数定位到具体文件，再逐用例二分（本例中定位到
`test_p2_1_diff_review.py::test_repl_write_approval_...`）。

### 8.4 按改动范围选择验证强度

按改动范围选择子集与交付门禁的**唯一权威清单**是 [`AGENTS.md`](../AGENTS.md) §1，
此处不再复制表格以免漂移。架构工作额外注意：

- 触碰 `contracts/`、`agent/turn`、facade 清单或 `architecture/*.toml` 时，
  架构测试 + 契约纯度 + 门面审计 + `check_architecture_ratchet.py` 必须全跑。
- 拿不准影响面时，用 `pytest --collect-only -q -k <关键词>` 先确认选择器覆盖了目标。

### 8.5 交付前的最小门禁

以 [`AGENTS.md`](../AGENTS.md) §1 的「交付 / 发版 / 大重构」命令为准；架构类改动
不要漏掉 `check_architecture_ratchet.py --base-ref HEAD` 与
`check_compatibility_facades.py`。本仓库的 `.github/` 不入库，远端不会自动跑
CI，交付前必须本地把命令跑完。

---

## 9. 本地环境坑（不是代码问题，但会浪费一小时）

| 现象 | 原因 | 处理 |
|---|---|---|
| `python -m build` → `No module named build.__main__; 'build' is a package` | 仓库根目录残留 setuptools 输出目录 `build/`，作为 namespace package 遮蔽了 PyPI 的 `build` 工具 | `rm -rf build/` 或 `cd /tmp && python -m build <repo> --outdir ...` |
| `bash: line N: profile： unbound variable` | 全角标点紧贴变量名（`$profile（…`），bash 把全角字符并入变量名，`set -u` 直接中止 | 变量写成 `${profile}（…`；脚本里避免全角字符紧邻 `$var` |
| `UnicodeDecodeError` 出现在 subprocess 捕获输出处 | 子进程输出含非 UTF-8 字节，`text=True` 严格解码 | `subprocess.run(..., text=True, errors="replace")`，否则真正的错误被解码异常掩盖 |
| `pytest -v` 报 `INTERNALERROR ... get_terminal_size(fallback=...)` | 测试把 `shutil.get_terminal_size` 换成不接受 `fallback` 的 lambda，pytest 进度条调用时炸 | 替身写成 `lambda *_args, **_kwargs: ...` |

---

## 9.1 SQLite 本地索引的并发坑

`PRAGMA journal_mode = WAL` **不遵守 `busy_timeout`**：另一个连接持着读事务时，切换
WAL 会立刻返回 `database is locked`，一次正常写入就变成"store 失败"。

所有本地索引统一走 `storage/sqlite_support.connect_sqlite()`：设置 `busy_timeout` +
`row_factory` + `synchronous=NORMAL`，WAL 切换是 **best-effort**（WAL 是文件持久属性，
首次成功即可，并发时静默跳过）。回归锚点见 `tests/test_sqlite_support.py`。

判定口诀：**并发场景下，"设置类的 PRAGMA" 一律当 best-effort 处理，只有数据读写的
PRAGMA/语句才允许让调用失败。**

---

## 9.3 观测旁路的三条"不许"

观测（journal / SSE / 指标）是旁路：它坏了不能让 turn 失败——但**也不能让证据消失**。

1. **标识符不许混用**：`correlation_id`（如 `"turn-1:call-1"`，审计 join key）≠
   `trace_id`（W3C，32 hex）。混用会撞上 `TraceContext` 校验，导致整条事件被丢弃。
   关联信息进 `evidence["correlation_id"]`，`trace_id` 只放真正的 trace id。
2. **单个字段畸形不许丢整条事件**：投影层先 `is_trace_id()` 校验再采纳，不合法就沿用
   本轮 run 的 trace。审计证据的价值远高于它携带的某个标识符。
3. **丢弃原因必须人类可读**：`on_drop` 不能把裸 reason（`projection_error`）打到终端，
   要给出"什么没写进去 + 去哪儿看详情"（`.krelcode/observability/runs/<run>/manifest.json`）。

排查手法：`grep -rn "<reason>" src` 找到 `_note_drop` 的调用点，读同函数里的
`self.last_error`（它保存 `projection: <ExcType>: <msg>`），再用一个
`EventProjector` 探针 monkeypatch `project` 打印失败事件类型——比读日志快得多。

---

## 9.2 大目录重组（`agent/turn` → 五个阶段子包）

80 个模块搬进子包，影响 204 个包外文件、342 条 import 语句。固定动作：

1. **先出影响面**：`grep -rl "agent\.turn\." src tests | wc -l`、按路径断言的测试
   （`ROOT / "agent" / "turn" / ...`）、`baseline.toml` 条目、门面记录里的 `new_imports`；
2. `git mv` 到 `<phase>/`，每个子包补 `__init__.py`；
3. **包内相对导入**：同阶段保持 `.module`，跨阶段改 `..<phase>.<module>`，指向包外的
   （`...contracts.x`）层级 +1。**不要**把相对导入改写成绝对导入——风格混用后读者更
   难判断"这是同包还是跨包"；
4. **包外导入**：`krelcode.decision.agent.turn.<m>` → `...turn.<phase>.<m>`，也包含
   `from ..agent.turn.<m>` 这种相对形式（要重算点号）；
5. 更新 `turn_phases.toml` 路径语义、`baseline.toml` 路径、
   `compatibility_facades.toml` 的 `new_imports`、文档里的路径表；
6. **棘轮要能识别纯移动**：`baseline.toml` 的 `[file_size.renames]` 显式登记
   `"新路径" = "旧路径"`，否则移动会被当成"新增超限文件"。只登记评审过的重命名，
   不做内容相似度猜测。

两个真实陷阱：

- **`if TYPE_CHECKING:` 块里的导入同样要重写**，但它们有缩进；脚本必须保留
  `node.col_offset`，否则会把块内导入压到 0 列（`IndentationError` 或更糟：看起来
  合法、实际把类体一起拉平）。
- **"修复错位缩进"的脚本会吃掉块后的模块级导入**：它允许跨空行继续扫描，于是把
  `if TYPE_CHECKING:` 之后的模块级 `from ... import (` 也缩进进块里，运行期直接
  `NameError`（测试才暴露）。修复这类文件最稳的办法是 `git show HEAD:<old path>`
  取回原文，只重跑**针对该文件**的重写。

---

## 9.4 验证 TUI 输出：用 `scripts/capture_tui.py`，别手搓 pty

手工抓 TUI 输出有两个必踩的坑，都会让"看起来坏了"其实是抓包环境坏了：

1. **窗口尺寸自相矛盾**。`shutil.get_terminal_size()` 优先读 `COLUMNS`/`LINES`，
   而终端按 pty 的 `winsize` 换行。只设一个 → 产品按 env 渲染、终端按 winsize 折行，
   捕获结果像"输出错乱"。必须两边都设（env + `fcntl.ioctl(TIOCSWINSZ)`）。
2. **回车是 `
` 不是 `
`**。编辑器保留 CR 作为 Enter、LF 是 Ctrl-J（见
   `repl_primitives` 里清 `ICRNL` 的注释）。发 `
` 只会把换行插进输入框——
   表现成"回答了但界面上什么都没有"。

```bash
python scripts/capture_tui.py                      # 100×40，默认问题
python scripts/capture_tui.py --width 80 --height 24
python scripts/capture_tui.py --json | jq .        # 逐行 diff 前后差异
```

脚本还会在 `\x1b[?1049l`（退出 alt screen）处截断：退出后写入的字节会粘在旧屏幕上，
那是抓包产物，不是 UI 缺陷。

**顺带的鲁棒性修复**：CRLF 结尾的粘贴（或重新打开 `ICRNL` 的终端）会在提交后留下一个
LF，下一次输入就多出一个空行。`TerminalLineEditor._swallow_crlf_tail()` 只吞紧跟 CR 的
单个 LF，且必须立即可读（不阻塞、不误吞普通字符）。

同类教训（等待 vs 失败）：跨进程文件锁原默认 5s、固定 50ms 轮询，全量测试跑满机器时
4 个写者会撞出 `FileLockTimeout`。现在默认 30s（与 SQLite `busy_timeout` 对齐）+ 指数
退避 + 抖动——**"等一会儿"永远优于把负载直接变成用户可见的错误**，陈旧锁由
`stale_after` 兜底。

---

## 9.5 缓存粒度：按"真正参与计算的输入"键控

`PromptConflictAnalyzer.analyze` 每次装配都跑一次（每步一次、压缩回退时同一步可能 3 次）。

**踩过的坑（值得记住）**：

1. 第一版按"fragment 列表 + 内容摘要"缓存 → 每步都不命中：对话 fragment 每步都新增/变化，
   而其中真正参与分析的（`_instruction_fragment` 认可的指令层）常常只有 1–3 条。
2. 第二版按"`_compare` 两两结果"缓存 → A/B 实测**变慢**（换集合 140 → 193 ms）：
   键构造 + 查询开销超过了收益，因为候选对集合每步都变（索引会整体位移）。
3. 正确的粒度是**被分析的指令集合**（`(fragment.id, layer, source, scope, authority,
   sentence, polarity, conditional)` 的摘要）：冲突结果只依赖它。

A/B（同一台机器，worktree 对照 HEAD，7 次中位数）：

| 场景 | HEAD | 现在 |
|---|---|---|
| 同集合（压缩回退重算） | 232 ms | **7 ms** |
| 换集合（真正每步） | 248 ms | 220 ms（未解决） |

**仍未解决**：`runtime:working-context` 每步贡献 1–3 条指令（用户原话），它让指令集合
每步都变 → 整份重算。下一步应是"按 fragment 增量"：静态子集命中缓存，只对易变 fragment
的指令做 `新 × 全部` 比对再合并（需要保持 `max_comparisons` 截断的语义等价，务必先写
等价性测试）。

**通用判据**：缓存键要覆盖"函数真正读到的输入"，而不是"调用方手里的对象"。键太宽会
永远不命中，键太窄会返回过期结果；两者都要用 A/B 实测验证，不要凭直觉。

---

## 9.6 事件日志：read 不要重解析整个文件

`LocalTaskEventJournal.read()` 曾经无条件 `_read_file()`（整文件 JSON 解析）。一次 turn 里
`read_events` 会被调用多次（continuation 抓取、状态投影、UI 轮询），而文件同时在增长 →
**O(n²)**。实测（mock、4 条消息的会话）：

```
read_events          5 次调用  4354 ms  →  21 ms
capture_current      1 次      1073 ms  →  124 ms
ContextCheckpointCreated 事件  1315 ms  →  408 ms
RunFinished 分发      1 次      1562 ms  →  775 ms
```

修法：把解析结果按"已消费字节偏移"缓存起来，`read()` 直接用缓存；本进程 append 把新记录
并入缓存并更新 `_observed_size`；只有文件变短（截断/重写）才整体重解析。`LocalEventLog`
（会话/观测日志）同理，只是它按字节偏移而不是整文件。

**判据**：任何"read 时解析全量持久化文件"的实现，只要调用频率随 turn 内事件增长，就一定是
O(n²)。用"偏移 + 尾部解析"替换全量解析，语义完全不变。

**同类坑**：`capture_current` 还会再算一次 `workspace_fingerprint`（`_capture` 刚算过），
每个 turn 多一次 git 子进程（~100 ms）。属于待办，不是必须。

---

## 9.7 退出全屏后回填什么

`AltScreenSurface.stop(print_final=True)` 会把 transcript 回填到主屏幕——这样 `/exit` 之后
用户还能回看对话。但它一开始把**整个** transcript（含启动横幅）打回去，于是退出后终端上
又出现一遍 logo。

现在分两类内容：

- **header**（`write_transcript(..., header=True)`）：启动装饰，只渲染进视口，回填时跳过；
  `presenter.show_banner()` 走 `_emit(..., header=True)`；
- **普通内容**：照常回填，并且最多 `FINAL_DUMP_MAX_LINES`（200）行，更早的部分折叠成
  `…（更早的内容已省略）`，避免长会话把 shell 刷满。

判断标准很简单：**用户退出后还需要读到的东西才回填**。logo、快捷键提示属于"入场一次"，
不属于"结果"。

---

## 9.8 存量超限文件拆分待办

`architecture/baseline.toml` 的 `[file_size.limits]` 是机器可读上限；积压的**优先
拆分顺序只维护在本节**，`baseline.toml` 头部只保留指针，不再复制第二份清单
（之前的注释把已拆到 762 行的 `bootstrap/application_stages/core.py` 还列在
第 2 位，已经过期）。

拆分规则（只降不升）：每拆完一个文件，在同一次提交里把 `baseline.toml` 对应条目
改成新行数或删除，并同步更新下表；超过 800 行的新文件直接会被架构门禁拒绝。

| 顺序 | 文件（相对 `src/krelcode/`） | 当前上限 | 状态 / 拆分方向 |
|---|---|---|---|
| 1 | `src/krelcode/decision/agent/turn/entry/runtime.py` | 664 | 已完成拆分（≤800，基线条目已移除）：会话/任务状态与事件投影 → `runtime_session_validation.py`，工作区/发布/容量 → `model/runtime_capacity.py`，等待控制 → `tool/runtime_wait_control.py` |
| 2 | `src/krelcode/scheduling/runtime/execution/task_runtime.py` | 688 | 已完成拆分（≤800，基线条目已移除）：恢复/提交/事件投影 → `task_runtime_recovery.py` / `task_runtime_persistence.py`，提交与生命周期 → `task_runtime_support.py` / `task_runtime_leases.py` |
| 3 | `[file_size.limits]` 其余条目 | 见基线 | 按基线声明顺序逐个拆分（`gateway/llm.py`、`session/memory_storage.py` 等） |

`tests/test_architecture_ratchet.py` 会检查待办文档与基线指针存在，避免待办再退化回
只有注释的状态。

---

## 10. 一页速查

```text
turn 阶段归属  → 目录即阶段（assemble/model/tool/replay/entry）；清单与目录必须一致
拆模块        → 重定向导入；不加转发层；共享类型下沉第三模块
体积上限      → ≤800；基线只降不升；按职责切而非按行切
批量改 import → 锚定 __future__；保留相对/绝对风格与原缩进；先 compile() 再 mypy
门面退休      → 映射看门面自身 import；治理契约 pin 的路径最后处理
契约层        → DTO + 纯函数；IO/时钟/熵下沉 core；域归属与派生分离都有闸门
SQLite        → busy_timeout + WAL 切换必须 best-effort（WAL 不遵守超时）
TUI 验证      → scripts/capture_tui.py（env+winsize 一致、Enter 是 \r）
等待 vs 失败  → 锁/DB 超时给足并退避抖动，别把机器负载变成用户错误
缓存键        → 覆盖"真正读到的输入"，不覆盖"调用方手里的对象"；A/B 实测
日志 read     → 按字节偏移增量解析；全量重解析 = O(n²)
退出回填      → 只回填"结果类"内容；启动装饰（横幅）标记 header 后跳过
布局/配置     → core/layout.py / core/settings.py 是唯一所有者
mypy          → **TypedDict；协议补成员；classmethod 泛型化
宿主循环      → 上游异常必须终止前台，禁止静默吞掉（否则 CI 挂起）
验证          → worktree 对照基线；先 collect-only；长任务后台 + 轮询
交付          → 架构测试 + mypy + ratchet + facades + 全量 + build
```
