# Web 观测台（Local Observatory）

Krelcode 在交互式启动时会顺带托管一个**只读**本地 Web 面板，用于看"这一次运行
到底发生了什么"：实时状态、事件时间线、trace 链路树、失败快照。

设计原则：

- **终端是主界面**：Web UI 起不来、被拒 cookie、端口占用都不影响 CLI；
- **磁盘 journal 是事实**：面板展示的一切都能在 `.krelcode/observability/` 里找到；
- **内存只做投影**：CLI 的实时状态（idle/running、token、事件数）是**读**出来的，
  不写盘、不改变 agent 行为；
- **payload 已脱敏**：进入 journal 前由 `ObservabilitySink` 脱敏并限长，
  Web 端不再二次处理也不额外泄露。

---

## 1. 启动与鉴权

启动横幅第二行会打印一条带 token 的地址：

```text
webui    http://127.0.0.1:8765/?token=ci6zJUt4fZr82JxAsLRyohIPX3wvFWY-90UcTLCZWas
```

| 规则 | 说明 |
|------|------|
| 必须带 `?token=` | 首次访问用 URL 里的 token 换一个 `krelcode_observe` cookie（HttpOnly / SameSite=Strict） |
| 页面直接返回 | `GET /?token=…` 直接 200 返回页面并下发 cookie，**不重定向**（303 会与 cookie 分支互踢成死循环） |
| cookie 被拒也能用 | 页面脚本从 `location.search` 取 token，后续 `fetch`/SSE 都带上 `token=` |
| 也接受 `Authorization` | `Bearer <token>`（脚本/curl 场景） |
| 没有凭据 | `401 {"error":"unauthorized"}` —— 用横幅里的完整地址重开 |

`--no-webui` 关闭；`[webui].enabled = "auto"`（默认）在交互式 TTY 下开启。

---

## 2. 状态：磁盘事实 + CLI 实时投影

面板状态有两个来源，**同一 run 时以内存（CLI）为准**：

| 来源 | 内容 | 何时用 |
|------|------|--------|
| 磁盘 journal | `manifest.json` + `events.jsonl` 聚合出的 status / tokens / tool_calls / 事件数 | 历史 run、已结束的 run |
| CLI 实时投影 | `status`(idle/running)、turn/session/task、provider/model、permission_mode、`total_tokens`、`messages`、`events`、`dropped_events` | 当前进程的 run |

实时投影由 `bootstrap/composition/webui_live.py::build_live_status` 生成：纯读
`AgentLoop` 与 `ObservabilitySink` 的内存字段，零 IO，不订阅事件。
约束：架构门禁禁止对 loop 做 `getattr` 动态探测，因此这里只用显式属性访问。

### 状态取值

| 值 | 含义 |
|----|------|
| `running` | CLI 正在跑一轮（内存投影说 running，或磁盘有事件且未结束） |
| `idle` | 仅内存投影：CLI 空闲在提示符 |
| `starting` | 磁盘：该 run 还没有任何事件，且启动不到 5 分钟 |
| `stale`（徽章显示 `NO EVENTS`） | 磁盘：超过 5 分钟仍无事件 —— 多半是"启动后没发消息"或进程已退出 |
| `completed` / `cancelled` / `failed` | 磁盘：见到 `run_finished` / `run_cancelled` / `error_occurred` |

> 常见困惑：面板显示 `TOKEN 0 / 工具 0 / 事件 0` 且徽章是 `NO EVENTS`，
> 说明**那个 run 真的没跑过 turn**（manifest 只在启动时写一次），不是指标算错。
> 想确认：`ls .krelcode/observability/runs/<run_id>/` 有没有 `events.jsonl`。

---

## 3. 接口

所有接口都需要鉴权（cookie / `Authorization` / `?token=`）。

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/` | 页面（`?token=` 时下发 cookie） |
| GET | `/app.js` `/style.css` | 静态资源 |
| GET | `/api/v1/status` | 服务存活 + workspace + `schema_version` |
| GET | `/api/v1/runs?limit=N` | run 列表；同名 run 会带 `live: true` 标记，响应里另有 `live` 快照 |
| GET | `/api/v1/runs/<id>` | 单 run：`manifest` / `metrics` / `application` / `agent_contract` / `channel`；当前 run 额外带 `live` |
| GET | `/api/v1/runs/<id>/events` | 事件流（见 §4 过滤），`format=jsonl` 时作为附件下载 |
| GET | `/api/v1/runs/<id>/traces` | 按 trace 扁平聚合：事件数 / 错误数 / 首末时间 / turns / kind 分布 |
| GET | `/api/v1/runs/<id>/trace-tree` | 链路树（见 §5），`format=json` 时附件下载 |
| GET | `/api/v1/runs/<id>/failure-bundle` | 失败快照包（见 §6），附件下载 |
| GET | `/api/v1/runs/<id>/stream` | SSE：`agent-event` 增量推送（页面"自动滚动"用） |
| GET/PUT/POST | `/api/v1/control/*` | tool 目录/策略、tenant、审计导出等控制面（写操作要求同源） |

---

## 4. 事件过滤语义

`/events` 与 `/trace-tree` 共用同一套过滤参数，值可用逗号分隔：

| 参数 | 示例 | 含义 |
|------|------|------|
| `kinds` | `model,error` | 事件大类（run/model/tool/context/permission/error/…） |
| `names` | `run_started,tool_call_completed` | 精确事件名（页面"关键事件"下拉就是这些组合） |
| `trace` | `1797070413-…` | 只看某条链路 |
| `turn` | `20261212-182152-…` | 只看某一轮 |
| `after` / `limit` | `after=120&limit=5000` | 增量读取（`sequence > after`），`limit ≤ 50000` |
| `format` | `jsonl` | 事件导出为 NDJSON，便于 `jq` / 贴日志 |

页面上的三种过滤（kind 按钮 / trace 下拉 / 关键事件下拉 / 搜索框）是**同一语义**的
前端实现；需要脚本化时直接用这些参数。

---

## 5. Trace 树

`GET /api/v1/runs/<id>/trace-tree` 返回 `run → trace → turn → step → span`：

```text
trace 1797070413-e58…            12 事件 · 2 turn · 1 错误
└── turn 20261212-182152-…       8 事件
    └── step 1                   5 事件
        └── run · run_started
            └── model · llm_response_received    llm_response_received · 320ms
                └── tool · tool_call_completed   tool_call_completed · 8ms
```

规则：

1. **span 按 `parent_span_id` 真正嵌套**，兄弟按 `first_at`/`span_id` 排序；
2. 父 span 不在同一 step（跨 step/turn 或事件缺父）→ 作为该 step 的根，**不丢 span**；
3. 父链成环（异常数据）→ 同样降级为根，带环检测守卫，不会死循环；
4. 树里**只放定位信息**（trace/turn/step/span、事件名计数、首末时间），
   payload 留在时间线里展开，避免响应体膨胀。

### 双向联动

| 方向 | 行为 |
|------|------|
| Trace 树 → 时间线 | 点 span：按该 trace 过滤时间线 + 高亮该 span 的事件 + 滚动居中 |
| 时间线 → Trace 树 | 点事件行：在树里高亮同一 span 节点并滚动定位（已打开则用缓存立即渲染） |
| 行内 trace 徽章 | 切到 Trace 树并定位该 span |

高亮状态在切换 kind 过滤 / 换 trace / 换 run 时清空，避免指向不存在的 span。

---

## 5.5 位置可分享（URL hash）

地址栏会同步当前位置，形如：

```text
http://127.0.0.1:8765/?token=…#run=1797070413-e58…&trace=1797070413-e58…&span=sp-3&tab=trace-tree
```

| 键 | 含义 |
|---|---|
| `run` | 当前 run |
| `trace` | trace 过滤 |
| `span` | 高亮的 span |
| `tab` | 当前标签页（`timeline` / `trace-tree` / …） |

- 用 `history.replaceState` 更新 → **不产生历史条目**（浏览器后退仍回到上一个页面，而不是在面板里来回跳）；
- 打开带 hash 的地址会直接落到那条 run / 链路 / span / 标签页；
- 同一页面里改 hash（粘贴新地址到地址栏回车）也会生效（监听 `hashchange`）；
- 分享时**记得去掉 `token=`**，对方用自己的横幅地址 + 拼上 `#…` 部分即可。

## 6. 导出

| 入口 | 接口 | 产物 |
|------|------|------|
| Trace 树「导出 JSON」 | `/trace-tree?format=json[&trace=…]` | 附件 `krelcode-<run>-<trace>-trace.json`，含 `schema_version`/`traces` 嵌套 |
| 时间线「导出事件」 | `/events?format=jsonl` | 附件 `krelcode-<run>-events.jsonl`（一行一事件） |
| Trace 树「失败快照」 | `/failure-bundle` | 附件 `krelcode-<run>-failure-bundle.json` |

文件名只保留字母数字与 `-`/`_`（run/trace id 会进 `Content-Disposition`）。

### 失败快照包（最小复现包）

只打包**含错误**的链路，用于贴 issue：

```json
{
  "kind": "krelcode.failure_bundle",
  "run_id": "…",
  "payload_policy": "payload 已在写入 journal 前由 ObservabilitySink 脱敏并限长；本包只做筛选与截断",
  "counters": {
    "events_total": 5, "events_included": 3,
    "traces_total": 2, "traces_failed": 1, "truncated": false
  },
  "traces": [ … 嵌套链路树 … ],
  "events": [ … 这些链路的事件与 payload … ]
}
```

字段级白名单（默认安全）：payload 会先按字段裁剪再带出 ——

| 类别 | 字段 | 行为 |
|---|---|---|
| 元信息（默认带） | `error` `error_class` `message` `exit_code` `command` `cwd` `tool` `path` `status` `provider` `model` `usage` `duration_ms` `trace_id`/`span_id`/`turn_id` `meta` `context` … | 带出，字符串截到 2000 字符、嵌套深度 ≤3、列表 ≤20 项 |
| 正文（默认丢弃） | `output` `stdout` `stderr` `content` `text` `body` `raw` `diff` `patch` `messages` `prompt` … | 默认不带；需要时加进 `[webui].failure_bundle_keys` |
| 凭据（永远拒绝） | `api_key` `authorization` `token` `secret` `password` `cookie` `private_key` `env` `headers` … | 任何层级都不带出，**写了 extra_keys 也拒绝** |

包里会给出 `payload_whitelist`（`allowed` / `opt_in_content` / `always_denied` /
`dropped_fields` 计数），以及 `counters.payload_fields_dropped`，便于判断"为什么这个字段没出现"。

判定与有界：

- 失败 = `kind=error`，或事件名属于 `error_occurred` / `error_classified` /
  `run_failed` / `run_cancelled` / `protocol_error` / `acceptance_failed`，
  或 payload 含 `error`；
- 健康链路**整条排除**；
- 单 trace ≤ 400 事件、payload 总预算 200KB；截断时 `truncated=true`，
  且**优先保留错误事件本身**。

---

## 7. 排障

| 现象 | 检查 |
|------|------|
| 打开就 `{"error":"unauthorized"}` | 用横幅里**带 `?token=` 的完整地址**；旧书签（无 token）会 401 |
| 浏览器报重定向次数过多 | 已修复（`GET /?token=` 直接返回页面）；仍有的话清掉站点 cookie 再试 |
| 面板全 0、徽章 `NO EVENTS` | 该 run 没有 `events.jsonl`：确认是否在**那个会话**里发过消息，或进程是否已退出 |
| 别人发我的 `#run=…` 打不开 | hash 里的 run 必须在本机存在（同一个 workspace）；去掉 `#…` 用你自己的 token 地址再拼 |
| 徽章一直 `RUNNING`（历史 run） | 进程被杀导致没有 `run_finished`；超过 5 分钟无事件会显示 `NO EVENTS` |
| TOKEN 一直 0 | provider 响应没带 `usage`（DeepSeek 需 `stream_options.include_usage = true`） |
| 失败包里看不到工具输出 | 默认丢弃正文类字段；把 `output`/`stdout` 加进 `[webui].failure_bundle_keys` 再导出 |
| 想看"终端正在干什么" | 徽章 `IDLE`/`RUNNING` 来自 CLI 内存投影；tooltip 有 phase 与事件/丢弃数 |
| 时间线没有事件但 CLI 在跑 | 刷新页面；或 `curl` 带 token 取 `/events?limit=10` 确认 journal 是否在写 |

相关代码：

- `src/krelcode/interfaces/webui/server.py`（路由与鉴权）
- `src/krelcode/interfaces/webui/event_filters.py`（过滤 / trace 聚合 / 链路树）
- `src/krelcode/interfaces/webui/failure_bundle.py`（失败快照包）
- `src/krelcode/scheduling/bootstrap/composition/webui_live.py`（CLI 实时投影）
- `src/krelcode/observability/journal.py`（磁盘 journal：manifest + events.jsonl）
