"use strict";

const state = {
  runs: [],
  currentRunId: "",
  currentSessionId: "",
  events: [],
  eventSource: null,
  filter: "all",
  traceFilter: "",
  highlightSpan: "",
  eventFilter: "",
  eventSearch: "",
  knobs: [],
  profile: null,
  channel: null,
  semanticTrace: null,
  spanHealth: null,
  businessFlows: null,
  businessFlowScope: "session",
  traceDiff: null,
  timeTravel: null,
  timeTravelReplay: null,
  timeTravelFork: null,
  timeTravelTimer: null,
  timeTravelSequence: null,
  workspaceSnapshotId: "",
  workspacePreview: null,
  failureContext: null,
  decisionChain: null,
  toolChain: null,
  narrative: null,
  derivedSummary: null,
  diagnosis: null,
  sessionDiagnosis: null,
  spanAnalysis: null,
  traceAnalysis: null,
  repairPlan: null,
  repairValidation: null,
  judgeReport: null,
  memoryOperations: null,
  traceTree: null,
  highlightTrace: "",
  health: null,
  visibilitySent: new Set(),
  knownSequences: new Set(),
  refreshTimer: null,
  // 服务端观察的 workspace 与最近一次失败原因：Live Timeline 的空态要靠它们
  // 区分"没有 run"/"会话空闲"/"run 没事件"/"请求失败"四种情况。
  workspace: "",
  runStatus: "",
  runHasEvents: null,
  lastError: "",
};

const $ = (id) => document.getElementById(id);

// 打开 /?token=… 时把它带在请求上：即使浏览器拒绝 cookie 也能用。
const AUTH_TOKEN = new URLSearchParams(window.location.search).get("token") || "";

function withToken(path) {
  if (!AUTH_TOKEN) return path;
  const joiner = path.includes("?") ? "&" : "?";
  return `${path}${joiner}token=${encodeURIComponent(AUTH_TOKEN)}`;
}

function make(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function shortId(value, length = 12) {
  const text = String(value || "");
  return text.length > length ? `${text.slice(0, length)}…` : text;
}

function formatTime(timestamp) {
  if (!timestamp) return "—";
  return new Date(timestamp * 1000).toLocaleTimeString([], {
    hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
}

function formatDate(timestamp) {
  if (!timestamp) return "—";
  return new Date(timestamp * 1000).toLocaleString([], {
    month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit",
  });
}

function formatNumber(value) {
  const number = Number(value || 0);
  return Number.isFinite(number) ? number.toLocaleString() : "0";
}

function formatDuration(ms) {
  const value = Number(ms || 0);
  if (value < 1000) return `${Math.round(value)}ms`;
  if (value < 60000) return `${(value / 1000).toFixed(1)}s`;
  return `${(value / 60000).toFixed(1)}m`;
}

function showError(message) {
  const banner = $("error-banner");
  if (!message) {
    banner.classList.add("hidden");
    banner.textContent = "";
    return;
  }
  banner.textContent = message;
  banner.classList.remove("hidden");
}

async function fetchJSON(path, options = {}) {
  const response = await fetch(withToken(path), {
    credentials: "same-origin",
    cache: "no-store",
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(body.error || `HTTP ${response.status}`);
  }
  return body;
}

async function checkServer() {
  try {
    const status = await fetchJSON("/api/v1/status");
    state.workspace = String(status.workspace || "");
    $("server-status").textContent = `local · v${status.schema_version}`;
    const workspaceNode = $("server-workspace");
    if (workspaceNode) {
      workspaceNode.textContent = formatCwd(state.workspace);
      workspaceNode.title = state.workspace;
    }
    $("server-dot").classList.add("online");
  } catch (error) {
    $("server-status").textContent = "disconnected";
    $("server-dot").classList.remove("online");
    showError(`Web Gateway 连接失败：${error.message}`);
  }
}

function populateTraceDiffRuns() {
  const success = $("diff-success-run");
  const failed = $("diff-failed-run");
  if (!success || !failed) return;
  const fill = (select, preferred) => {
    const previous = select.value || preferred;
    select.replaceChildren();
    for (const run of state.runs) {
      const option = make("option", "",
        `${providerModelLabel(run.provider, run.model)} · ${shortId(run.run_id, 16)} · ${formatDate(run.started_at)}`);
      option.value = run.run_id;
      select.append(option);
    }
    if (previous && state.runs.some((run) => run.run_id === previous)) {
      select.value = previous;
    } else if (state.runs.length) {
      select.value = state.runs[0].run_id;
    }
  };
  const successPreferred = success.value || state.currentRunId || state.runs[0]?.run_id;
  const failedPreferred = failed.value || state.runs.find((run) => run.run_id !== successPreferred)?.run_id || state.currentRunId;
  fill(success, successPreferred);
  fill(failed, failedPreferred);
  if (success.value && success.value === failed.value && state.runs.length > 1) {
    const other = state.runs.find((run) => run.run_id !== success.value);
    if (other) failed.value = other.run_id;
  }
}

async function loadTraceDiff() {
  populateTraceDiffRuns();
  const successId = $("diff-success-run")?.value || "";
  const failedId = $("diff-failed-run")?.value || "";
  const summary = $("trace-diff-summary");
  const result = $("trace-diff-result");
  if (!summary || !result) return;
  if (!successId || !failedId) {
    state.traceDiff = null;
    summary.className = "kv empty";
    summary.textContent = "请选择成功与失败 Run";
    result.className = "trace-diff empty";
    result.replaceChildren();
    return;
  }
  if (successId === failedId) {
    state.traceDiff = null;
    summary.className = "kv empty";
    summary.textContent = "成功 Run 和失败 Run 需要选择两个不同的条目";
    result.className = "trace-diff empty";
    result.replaceChildren();
    return;
  }
  summary.className = "kv empty";
  summary.textContent = "正在对比两条 Trace…";
  result.className = "trace-diff empty";
  result.replaceChildren();
  try {
    const payload = await fetchJSON(
      `/api/v1/trace-diff?success_run_id=${encodeURIComponent(successId)}&failed_run_id=${encodeURIComponent(failedId)}`);
    state.traceDiff = payload;
    renderTraceDiff(payload);
  } catch (error) {
    state.lastError = `Trace Diff 加载失败：${error.message}`;
    showError(state.lastError);
    summary.className = "kv empty";
    summary.textContent = state.lastError;
  }
}

function renderTraceDiffStage(label, stage) {
  const box = make("div", "trace-diff-stage");
  box.append(make("div", "trace-diff-side-label", label));
  if (!stage) {
    box.append(make("div", "empty", "该侧无对应阶段"));
    return box;
  }
  const row = make("div", "semantic-row");
  row.append(
    make("span", `semantic-kind kind-${String(stage.kind || "").toLowerCase()}`, stage.kind || "—"),
    make("span", "semantic-name", stage.name || "—"),
    make("span", `semantic-status status-${String(stage.status || "unknown").toLowerCase()}`, stage.status || "unknown"),
  );
  if (stage.duration_ms !== null && stage.duration_ms !== undefined) {
    row.append(make("span", "semantic-duration", formatDuration(stage.duration_ms)));
  }
  box.append(row);
  const detail = [stage.error || stage.output_summary || stage.input_summary, stage.subtype]
    .filter(Boolean).join(" · ");
  if (detail) box.append(make("div", "muted", detail));
  if (stage.span_id) {
    box.append(make("div", "trace-diff-evidence", `span ${shortId(stage.span_id, 30)}`));
  }
  return box;
}

function renderTraceDiff(payload) {
  const summary = $("trace-diff-summary");
  const root = $("trace-diff-result");
  summary.replaceChildren();
  root.replaceChildren();
  if (!payload) {
    summary.className = "kv empty";
    summary.textContent = "暂无 Trace Diff 数据";
    root.className = "trace-diff empty";
    return;
  }
  const comp = payload.comparability || {};
  summary.className = "kv";
  const entries = [
    ["Comparable", comp.comparable ? "yes" : "no"],
    ["Same session", comp.same_session ? "yes" : "no"],
    ["Same workflow", comp.same_workflow ? "yes" : "no"],
    ["Same input", comp.same_input ? "yes" : "no"],
    ["Success runtime", comp.success_status || "unknown"],
    ["Failed runtime", comp.failed_status || "unknown"],
    ["Success business", comp.success_business_status || "—"],
    ["Failed business", comp.failed_business_status || "—"],
    ["Warnings", (comp.warnings || []).join(" · ") || "none"],
    ["Config differences", (comp.config_differences || []).join(" · ") || "none"],
    ["Alignment", `${formatNumber((payload.alignments || []).length)} stages · ${formatNumber((payload.shared_prefix || []).length)} shared prefix`],
  ];
  for (const [label, value] of entries) {
    summary.append(make("span", "key", label), make("span", "value", String(value)));
  }
  root.className = "trace-diff";
  const actions = make("div", "trace-diff-actions");
  for (const [label, runId] of [
    ["查看成功 Run", payload.success_run_id],
    ["查看失败 Run", payload.failed_run_id],
  ]) {
    if (!runId) continue;
    const button = make("button", "ghost", label);
    button.type = "button";
    button.addEventListener("click", () => {
      if (runId === state.currentRunId) switchTab("trace");
      else selectRun(runId);
    });
    actions.append(button);
  }
  root.append(actions);

  const divergence = payload.divergence;
  if (divergence) {
    const box = make("div", "trace-diff-divergence");
    box.append(make("div", "card-title",
      `分叉点 #${divergence.index} · ${divergence.type || "stage_diff"} · ${divergence.causal ? "causal" : "structural"} · confidence ${Number(divergence.confidence || 0).toFixed(2)}`));
    if (divergence.reason) box.append(make("div", "trace-diff-reason", divergence.reason));
    const sides = make("div", "trace-diff-sides");
    sides.append(
      renderTraceDiffStage("成功侧", divergence.success),
      renderTraceDiffStage("失败侧", divergence.failed),
    );
    box.append(sides);
    root.append(box);
  } else {
    root.append(make("div", "empty", "两条 Trace 没有可识别的分叉点"));
  }

  const propagation = payload.failure_propagation || [];
  if (propagation.length) {
    const box = make("div", "trace-diff-propagation");
    box.append(make("div", "card-title", "Failure Propagation"));
    box.append(make("div", "trace-diff-chain", propagation.map((stage) =>
      `${stage.kind}${stage.subtype ? `:${stage.subtype}` : ""} ${stage.name} [${stage.status}]`).join(" → ")));
    root.append(box);
  }

  const timeline = make("div", "trace-diff-alignments");
  timeline.append(make("div", "card-title", "Aligned Stages"));
  for (const pair of payload.alignments || []) {
    const row = make("div", `trace-diff-row relation-${pair.relation}`);
    if (divergence && pair.index === divergence.index) row.classList.add("divergent");
    const marker = make("span", "trace-diff-marker",
      divergence && pair.index === divergence.index ? "◆" : pair.relation);
    const left = pair.success
      ? `${pair.success.kind}${pair.success.subtype ? `:${pair.success.subtype}` : ""} · ${pair.success.name} [${pair.success.status}]`
      : "—";
    const right = pair.failed
      ? `${pair.failed.kind}${pair.failed.subtype ? `:${pair.failed.subtype}` : ""} · ${pair.failed.name} [${pair.failed.status}]`
      : "—";
    row.append(marker, make("span", "trace-diff-left", left), make("span", "trace-diff-right", right));
    if ((pair.reasons || []).length) {
      row.title = pair.reasons.join("; ");
    }
    timeline.append(row);
  }
  root.append(timeline);
}

async function loadBusinessFlows() {
  const root = $("business-flows");
  if (!root) return;
  const scopeSelect = $("business-flow-scope-filter");
  const scope = scopeSelect ? scopeSelect.value : state.businessFlowScope;
  state.businessFlowScope = scope;
  const params = new URLSearchParams();
  if (scope === "session" && state.currentSessionId) {
    params.set("session_id", state.currentSessionId);
  } else if (scope !== "all" && state.currentRunId) {
    params.set("run_id", state.currentRunId);
  } else if (scope === "session" && state.currentRunId) {
    params.set("run_id", state.currentRunId);
  }
  if (!params.toString()) {
    state.businessFlows = null;
    renderBusinessFlows(null);
    return;
  }
  root.className = "business-flows empty";
  root.textContent = "正在加载业务流…";
  try {
    const payload = await fetchJSON(`/api/v1/business-flows?${params.toString()}`);
    state.businessFlows = payload;
    renderBusinessFlows(payload);
  } catch (error) {
    state.lastError = `业务流加载失败：${error.message}`;
    showError(state.lastError);
    renderBusinessFlows(null);
  }
}

function renderBusinessFlows(payload) {
  const root = $("business-flows");
  if (!root) return;
  root.replaceChildren();
  const flows = payload && Array.isArray(payload.flows) ? payload.flows : [];
  if (!flows.length) {
    root.className = "business-flows empty";
    root.textContent = payload && payload.session_id
      ? `Session ${shortId(payload.session_id, 18)} 暂无业务流程`
      : "暂无业务流程";
    return;
  }
  root.className = "business-flows";
  for (const flow of flows) {
    const card = make("div", "business-flow");
    const head = make("div", "business-flow-head");
    head.append(
      make("span", "business-flow-name", flow.name || flow.flow_id || "business flow"),
      make("span", `semantic-status status-${String(flow.status || "unknown").toLowerCase()}`, flow.status || "unknown"),
    );
    if (flow.duration_ms !== null && flow.duration_ms !== undefined) {
      head.append(make("span", "semantic-duration", formatDuration(flow.duration_ms)));
    }
    card.append(head);
    card.append(make("div", "business-flow-meta muted", [
      flow.workflow_id ? `workflow ${flow.workflow_id}` : "",
      flow.task_type ? `type ${flow.task_type}` : "",
      flow.turn_id ? `turn ${flow.turn_id}` : "",
      flow.run_id ? `run ${shortId(flow.run_id, 16)}` : "",
      flow.session_id ? `session ${shortId(flow.session_id, 14)}` : "",
      flow.stage_count !== undefined ? `${flow.stage_count} stages` : "",
    ].filter(Boolean).join(" · ")));
    const stages = make("div", "business-flow-stages");
    for (const stage of flow.stages || []) {
      const row = make("div", "business-stage-row");
      row.append(
        make("span", `semantic-kind kind-${String(stage.kind || "").toLowerCase()}`, stage.kind || "—"),
        make("span", "business-stage-name", stage.name || "—"),
        make("span", `semantic-status status-${String(stage.status || "unknown").toLowerCase()}`, stage.status || "unknown"),
      );
      if (stage.duration_ms !== null && stage.duration_ms !== undefined) {
        row.append(make("span", "semantic-duration", formatDuration(stage.duration_ms)));
      }
      const detail = [stage.error || stage.output_summary || stage.input_summary, stage.subtype]
        .filter(Boolean).join(" · ");
      if (detail) row.append(make("span", "semantic-detail", String(detail)));
      stages.append(row);
    }
    if (!(flow.stages || []).length) {
      stages.append(make("div", "empty", "该流程暂无可观测业务阶段"));
    }
    card.append(stages);
    if (flow.run_id) {
      const actions = make("div", "business-flow-actions");
      const open = make("button", "ghost", "查看该 Run");
      open.type = "button";
      open.addEventListener("click", () => {
        if (flow.run_id === state.currentRunId) switchTab("trace");
        else selectRun(flow.run_id);
      });
      actions.append(open);
      card.append(actions);
    }
    root.append(card);
  }
}

async function loadTraceTree() {
  const runId = state.currentRunId;
  const root = $("trace-tree");
  if (!runId) {
    // 作为独立标签页打开时还没有选中 run：给出与 Live Timeline 一致的说明。
    state.traceTree = null;
    renderTraceTree(null);
    return;
  }
  if (root) {
    root.replaceChildren(make(
      "div", "empty", `正在加载 ${shortId(runId, 18)} 的 Trace 链路…`));
  }
  try {
    const payload = await fetchJSON(
      `/api/v1/runs/${encodeURIComponent(runId)}/trace-tree`);
    if (state.currentRunId !== runId) return;
    state.traceTree = payload;
    renderTraceTree(payload);
  } catch (error) {
    if (state.currentRunId !== runId) return;
    state.lastError = `Trace 树加载失败：${error.message}`;
    showError(state.lastError);
    renderTraceTree(null);
  }
}

function renderTraceTreeFromCache() {
  if (state.traceTree) renderTraceTree(state.traceTree);
}

async function loadRuns() {
  try {
    const payload = await fetchJSON("/api/v1/runs");
    state.runs = payload.runs || [];
    state.lastError = "";
    renderRuns();
    if (!state.currentRunId && state.runs.length) {
      await selectRun(state.runs[0].run_id);
    } else if (!state.currentRunId) {
      // 没有 run 可选中：空态文案要说明"这个 workspace 一条都没有"。
      renderTimeline();
    }
  } catch (error) {
    state.lastError = `Run 列表加载失败：${error.message}`;
    showError(state.lastError);
    renderRuns();
    renderTimeline();
  }
}

async function loadControlAudit() {
  const root = $("control-audit");
  try {
    const payload = await fetchJSON("/api/v1/control/audit?limit=100");
    root.replaceChildren();
    root.className = "mini-events";
    for (const item of payload.audit || []) {
      root.append(make("div", "",
        `${item.action} · ${item.actor || "-"}`));
    }
    if (!(payload.audit || []).length) {
      root.textContent = "暂无控制面审计";
      root.className = "mini-events empty";
    }
  } catch (error) {
    root.textContent = `审计不可用: ${error.message}`;
    root.className = "mini-events empty";
  }
}

async function rotateRole() {
  const role = $("role-select").value;
  try {
    const payload = await fetchJSON(`/api/v1/control/roles/${encodeURIComponent(role)}/rotate`, {
      method: "POST",
      body: JSON.stringify({role}),
    });
    $("control-status").textContent = `${role} token 已轮换；请立即保存一次性 token`;
    window.prompt("一次性角色 token（仅显示一次）", payload.token);
  } catch (error) {
    $("control-status").textContent = `角色轮换失败: ${error.message}`;
  }
}

async function exportControlAudit() {
  try {
    const response = await fetch(withToken("/api/v1/control/audit/export"), {
      credentials: "same-origin",
      cache: "no-store",
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = "krelcode-control-audit.jsonl";
    link.click();
    URL.revokeObjectURL(url);
  } catch (error) {
    showError(`审计导出失败: ${error.message}`);
  }
}

function splitList(value) {
  return String(value || "").split(",").map((item) => item.trim()).filter(Boolean);
}

async function loadToolPolicy() {
  const payload = await fetchJSON("/api/v1/control/tools/policy");
  $("tool-profile").value = payload.profile || "team";
  $("tool-packs").value = (payload.packs || []).join(",");
  $("tool-allowlist").value = (payload.allowlist || []).join(",");
  $("tool-denylist").value = (payload.denylist || []).join(",");
}

async function saveToolPolicy() {
  const status = $("tool-policy-status");
  try {
    const payload = await fetchJSON("/api/v1/control/tools/policy", {
      method: "PUT",
      body: JSON.stringify({
        profile: $("tool-profile").value.trim() || "team",
        packs: splitList($("tool-packs").value),
        allowlist: splitList($("tool-allowlist").value),
        denylist: splitList($("tool-denylist").value),
      }),
    });
    status.textContent = `已保存 · ${payload.profile} · 下次 Registry 构建生效`;
    await loadToolCatalog();
  } catch (error) {
    status.textContent = `保存失败: ${error.message}`;
  }
}

async function trustTool(name, action) {
  try {
    await fetchJSON(`/api/v1/control/tools/${encodeURIComponent(name)}/${action}`, {
      method: "POST",
    });
    await loadToolCatalog();
  } catch (error) {
    showError(`${action} ${name} 失败: ${error.message}`);
  }
}

async function loadToolCatalog() {
  const root = $("tool-catalog");
  try {
    const payload = await fetchJSON("/api/v1/control/tools");
    root.replaceChildren();
    root.className = "kv";
    root.append(
      make("span", "key", "profile"),
      make("strong", "value", payload.profile || "—"),
      make("span", "key", "catalog"),
      make("strong", "value", payload.catalog_version || "—"),
      make("span", "key", "tools"),
      make("strong", "value", formatNumber(payload.tools?.length || 0)),
    );
    const tools = make("div", "mini-events");
    for (const tool of (payload.tools || []).slice(0, 80)) {
      const row = make(
        "div", "",
        `${tool.name} · ${tool.tier} · ${tool.trust_status} · ${tool.source}`,
      );
      const action = tool.trusted ? "revoke" : "trust";
      const button = make("button", "icon-button", action);
      button.addEventListener("click", () => trustTool(tool.name, action));
      row.append(" ", button);
      tools.append(row);
    }
    root.append(tools);
  } catch (error) {
    root.textContent = `Tool catalogue unavailable: ${error.message}`;
    root.className = "kv empty";
  }
}

async function loadSLO() {
  try {
    const payload = await fetchJSON("/api/v1/slo");
    const metrics = payload.metrics || {};
    const summary = $("slo-summary");
    summary.replaceChildren();
    summary.className = "kv";
    for (const [label, value, format] of [
      ["Samples", payload.total, formatNumber],
      ["Success", metrics.success_rate, (v) => `${(Number(v || 0) * 100).toFixed(1)}%`],
      ["User acceptance", metrics.user_acceptance_rate, (v) => `${(Number(v || 0) * 100).toFixed(1)}%`],
      ["Rework", metrics.rework_rate, (v) => `${(Number(v || 0) * 100).toFixed(1)}%`],
      ["Errors", metrics.error_rate, (v) => `${(Number(v || 0) * 100).toFixed(1)}%`],
      ["P95 latency", metrics.p95_latency_ms, formatDuration],
      ["Average cost", metrics.average_cost_usd, (v) => `$${Number(v || 0).toFixed(3)}`],
    ]) {
      summary.append(
        make("span", "key", label),
        make("strong", "value", format(value)),
      );
    }
    const budgets = payload.error_budgets || [];
    if (budgets.length) {
      const budget = budgets[0];
      summary.append(
        make("span", "key", "Error budget"),
        make("strong", "value", `${(Number(budget.remaining_fraction || 0) * 100).toFixed(1)}% · burn ${Number(budget.burn_rate || 0).toFixed(1)}x`),
      );
    }
    const alerts = $("slo-alerts");
    alerts.replaceChildren();
    alerts.className = "mini-events";
    const allAlerts = [...(payload.alerts || [])];
    for (const rule of payload.rules || []) {
      for (const alert of rule.alerts || []) {
        allAlerts.push({...alert, rule_id: rule.rule_id});
      }
    }
    for (const alert of allAlerts) {
      const scope = alert.rule_id ? `[${alert.rule_id}] ` : "";
      alerts.append(make("div", "mini-event", `${alert.severity}: ${scope}${alert.message}`));
    }
    if (!allAlerts.length) {
      alerts.className = "mini-events empty";
      alerts.textContent = "暂无告警";
    }
    const cohorts = $("slo-cohorts");
    cohorts.replaceChildren();
    cohorts.className = "mini-events";
    for (const cohort of metrics.cohorts || []) {
      cohorts.append(make(
        "div",
        "mini-event",
        `${cohort.key} · success ${(cohort.success_rate * 100).toFixed(1)}% · p95 ${formatDuration(cohort.p95_latency_ms)}`,
      ));
    }
    if (!(metrics.cohorts || []).length) {
      cohorts.className = "mini-events empty";
      cohorts.textContent = "暂无 cohort";
    }
  } catch (error) {
    showError(`SLO 加载失败：${error.message}`);
  }
}

async function loadLLMLatency() {
  const root = $("llm-latency-summary");
  const routesRoot = $("llm-latency-routes");
  if (!root || !routesRoot) return;
  const fmt = (value) => value === null || value === undefined
    ? "—" : formatDuration(value);
  try {
    const payload = await fetchJSON("/api/v1/llm-latency");
    const latency = payload.latency || {};
    const ttft = payload.ttft || {};
    root.replaceChildren();
    root.className = "kv";
    for (const [label, value] of [
      ["Attempts", formatNumber(payload.total_attempts)],
      ["Latency P50", fmt(latency.p50_ms)],
      ["Latency P95", fmt(latency.p95_ms)],
      ["Latency P99", fmt(latency.p99_ms)],
      ["TTFT P50", fmt(ttft.p50_ms)],
      ["TTFT P95", fmt(ttft.p95_ms)],
      ["TTFT P99", fmt(ttft.p99_ms)],
    ]) {
      root.append(
        make("span", "key", label),
        make("strong", "value", value),
      );
    }
    routesRoot.replaceChildren();
    routesRoot.className = "mini-events";
    const routes = payload.routes || [];
    for (const route of routes) {
      const routeLatency = route.latency || {};
      const routeTtft = route.ttft || {};
      routesRoot.append(make(
        "div",
        "mini-event",
        `${route.provider}/${route.model} · n=${formatNumber(route.total_attempts)} · ` +
        `latency P50 ${fmt(routeLatency.p50_ms)} · P95 ${fmt(routeLatency.p95_ms)} · P99 ${fmt(routeLatency.p99_ms)} · ` +
        `TTFT P50 ${fmt(routeTtft.p50_ms)} · P95 ${fmt(routeTtft.p95_ms)} · P99 ${fmt(routeTtft.p99_ms)}`,
      ));
    }
    if (!routes.length) {
      routesRoot.className = "mini-events empty";
      routesRoot.textContent = "暂无 route 延迟数据";
    }
  } catch (error) {
    root.className = "kv empty";
    root.textContent = "LLM 延迟加载失败";
    routesRoot.className = "mini-events empty";
    routesRoot.textContent = error.message;
  }
}

async function loadReliability() {
  const summaryRoot = $("reliability-summary");
  const alertsRoot = $("reliability-alerts");
  const breakdownsRoot = $("reliability-breakdowns");
  if (!summaryRoot || !alertsRoot || !breakdownsRoot) return;
  const formatPct = (value) => `${(Number(value || 0) * 100).toFixed(1)}%`;
  const formatMaybeDuration = (value) => value === null || value === undefined
    ? "—" : formatDuration(value);
  try {
    const payload = await fetchJSON("/api/v1/reliability");
    summaryRoot.replaceChildren();
    summaryRoot.className = "kv";
    const score = payload.overall_score === null
      || payload.overall_score === undefined
      ? "insufficient"
      : Number(payload.overall_score).toFixed(1);
    for (const [label, value] of [
      ["Reliability score", score],
      ["Grade", payload.grade || "insufficient"],
      ["Healthy", payload.healthy ? "yes" : "no"],
      ["Samples", formatNumber(payload.sample_size)],
      ["Min samples", formatNumber(payload.min_samples)],
      ["Sufficient", payload.sufficient ? "yes" : "no"],
    ]) {
      summaryRoot.append(
        make("span", "key", label),
        make("strong", "value", value),
      );
    }
    alertsRoot.replaceChildren();
    const alerts = payload.alerts || [];
    alertsRoot.className = alerts.length ? "mini-events" : "mini-events empty";
    for (const alert of alerts) {
      alertsRoot.append(make("div", "mini-event", alert));
    }
    if (!alerts.length) alertsRoot.textContent = "暂无可靠性告警";

    breakdownsRoot.replaceChildren();
    const breakdowns = payload.breakdowns || {};
    const dimensions = [
      ["task_family", "任务类型 · task_family"],
      ["agent_id", "Agent ID"],
      ["agent_role", "Agent 角色 · agent_role"],
      ["provider", "LLM 提供商 · provider"],
      ["model", "LLM 模型 · model"],
    ];
    let rows = 0;
    for (const [dimension, label] of dimensions) {
      const entries = breakdowns[dimension] || [];
      if (!entries.length) continue;
      breakdownsRoot.append(make("div", "card-title", label));
      for (const entry of entries) {
        rows += 1;
        breakdownsRoot.append(make(
          "div",
          "mini-event",
          `${entry.value} · n=${formatNumber(entry.total)} · ` +
          `success ${formatPct(entry.success_rate)} · ` +
          `acceptance ${formatPct(entry.user_acceptance_rate)} · ` +
          `error ${formatPct(entry.error_rate)} · ` +
          `p95 ${formatMaybeDuration(entry.p95_latency_ms)} · ` +
          `cost $${Number(entry.average_cost_usd || 0).toFixed(3)}` +
          (entry.sufficient ? "" : " · insufficient"),
        ));
      }
    }
    breakdownsRoot.className = rows ? "mini-events" : "mini-events empty";
    if (!rows) breakdownsRoot.textContent = "暂无维度统计";
  } catch (error) {
    summaryRoot.className = "kv empty";
    summaryRoot.textContent = "可靠性评分加载失败";
    alertsRoot.className = "mini-events empty";
    alertsRoot.textContent = error.message;
    breakdownsRoot.className = "mini-events empty";
    breakdownsRoot.textContent = "—";
  }
}

function prettyJsonValue(value) {
  try {
    return JSON.stringify(value, null, 2);
  } catch (error) {
    return String(value ?? "");
  }
}

function logChip(text, extraClass = "") {
  return make("span", `log-chip ${extraClass}`.trim(), text);
}

function logPre(text) {
  const pre = document.createElement("pre");
  pre.textContent = String(text ?? "");
  return pre;
}

function logSection(title, badge = "") {
  const section = make("section", "log-section");
  const head = make("div", "log-section-title");
  head.append(make("span", "", title));
  if (badge) head.append(make("span", "log-section-badge", badge));
  section.append(head);
  return section;
}

function appendLogSessionContext(root, item) {
  const meta = make("div", "log-meta");
  for (const [label, value] of [
    ["run", item.run_id], ["task", item.task_id], ["agent", item.agent_id],
    ["trace", item.trace_id], ["span", item.span_id],
  ]) {
    if (value) meta.append(logChip(`${label}=${label === "trace" || label === "span" ? shortId(value, 10) : value}`));
  }
  if (meta.childNodes.length) root.append(meta);
}

function renderLlmInteractionBody(item) {
  const attrs = item.attributes || {};
  const wrap = make("div", "log-sections");
  const messages = attrs.prompt_messages || [];
  const promptSection = logSection(
    "Prompt",
    `${formatNumber(messages.length)} messages · ${formatNumber(attrs.prompt_chars)} chars`,
  );
  for (const message of messages) {
    const block = make("div", "log-message-block");
    const head = make("div", "log-message-head");
    head.append(make(
      "span",
      `log-role role-${String(message.role || "unknown").toLowerCase()}`,
      message.role || "unknown",
    ));
    if (message.tool_name) head.append(make("span", "log-meta-text", `tool=${message.tool_name}`));
    if (message.tool_call_id) head.append(make("span", "log-meta-text", `call=${message.tool_call_id}`));
    if (message.tool_calls && message.tool_calls.length) {
      head.append(make("span", "log-meta-text", `${message.tool_calls.length} tool call(s)`));
    }
    block.append(head);
    if (message.content !== null && message.content !== undefined) {
      block.append(logPre(message.content));
    }
    if (message.tool_calls && message.tool_calls.length) {
      const callsSection = logSection("Tool calls");
      callsSection.append(logPre(prettyJsonValue(message.tool_calls)));
      block.append(callsSection);
    }
    if (message.tool_blocks && message.tool_blocks.length) {
      const blocksSection = logSection("Tool result blocks");
      blocksSection.append(logPre(prettyJsonValue(message.tool_blocks)));
      block.append(blocksSection);
    }
    promptSection.append(block);
  }
  if (!messages.length) promptSection.append(make("div", "muted", "无 prompt messages"));
  wrap.append(promptSection);

  const tools = attrs.prompt_tools || [];
  if (tools.length) {
    const toolsSection = logSection("Prompt tools", `${tools.length} schema(s)`);
    toolsSection.append(logPre(prettyJsonValue(tools)));
    wrap.append(toolsSection);
  }

  const completionSection = logSection("Completion", "assistant output");
  completionSection.append(make("div", "log-subtitle", "completion_text"));
  completionSection.append(logPre(attrs.completion_text || ""));
  if (attrs.completion_message) {
    completionSection.append(make("div", "log-subtitle", "completion_message"));
    completionSection.append(logPre(prettyJsonValue(attrs.completion_message)));
  }
  if (attrs.usage && Object.keys(attrs.usage).length) {
    const usageMeta = make("div", "log-meta");
    for (const [key, value] of Object.entries(attrs.usage)) {
      usageMeta.append(logChip(`${key}=${value}`));
    }
    completionSection.append(usageMeta);
  }
  wrap.append(completionSection);
  return wrap;
}

function renderToolExecutionBody(item) {
  const attrs = item.attributes || {};
  const wrap = make("div", "log-sections");
  const inputSection = logSection(
    "Input", `${formatNumber(attrs.input_chars)} chars`,
  );
  inputSection.append(logPre(prettyJsonValue(attrs.input || attrs.arguments || {})));
  wrap.append(inputSection);

  const outputSection = logSection(
    "Output", `${formatNumber(attrs.output_chars)} chars`,
  );
  outputSection.append(logPre(attrs.output || ""));
  if (attrs.output_blocks && attrs.output_blocks.length) {
    outputSection.append(make("div", "log-subtitle", "output_blocks"));
    outputSection.append(logPre(prettyJsonValue(attrs.output_blocks)));
  }
  wrap.append(outputSection);

  const sideEffects = attrs.side_effects || {};
  const changes = sideEffects.data || attrs.data || {};
  const sideSection = logSection(
    "Side effects / state changes",
    `observed=${String(attrs.side_effect_observed ?? false)}`,
  );
  const sideSummary = make("div", "log-meta");
  if (sideEffects.environment) sideSummary.append(logChip("environment"));
  if (sideEffects.artifact_refs && sideEffects.artifact_refs.length) {
    sideSummary.append(logChip(`${sideEffects.artifact_refs.length} artifact(s)`));
  }
  if (sideEffects.raw_result_ref) sideSummary.append(logChip(`raw=${sideEffects.raw_result_ref}`));
  if (sideEffects.logs_ref) sideSummary.append(logChip(`logs=${sideEffects.logs_ref}`));
  if (sideEffects.evidence_digest) sideSummary.append(logChip(`evidence=${shortId(sideEffects.evidence_digest, 12)}`));
  if (sideSummary.childNodes.length) sideSection.append(sideSummary);
  sideSection.append(make("div", "log-subtitle", "state_change_data"));
  sideSection.append(logPre(prettyJsonValue(changes)));
  if (sideEffects.environment) {
    sideSection.append(make("div", "log-subtitle", "environment"));
    sideSection.append(logPre(prettyJsonValue(sideEffects.environment)));
  }
  if (sideEffects.artifact_refs && sideEffects.artifact_refs.length) {
    sideSection.append(make("div", "log-subtitle", "artifact_refs"));
    sideSection.append(logPre(prettyJsonValue(sideEffects.artifact_refs)));
  }
  sideSection.append(make("div", "log-subtitle", "evidence_keys"));
  sideSection.append(logPre(prettyJsonValue(sideEffects.evidence_keys || [])));
  wrap.append(sideSection);

  const executionSection = logSection("Execution & diagnostics", attrs.status || "");
  executionSection.append(make("div", "log-subtitle", "execution"));
  executionSection.append(logPre(prettyJsonValue(attrs.execution || {})));
  executionSection.append(make("div", "log-subtitle", "diagnostics"));
  executionSection.append(logPre(prettyJsonValue(attrs.diagnostics || {})));
  wrap.append(executionSection);
  return wrap;
}

async function loadMemoryOperations() {
  const root = $("memory-operations");
  if (!root) return;
  const scope = $("memory-op-scope-filter")?.value || "session";
  const params = new URLSearchParams();
  if (scope === "session" && state.currentSessionId) {
    params.set("session_id", state.currentSessionId);
  } else if (scope === "run" && state.currentRunId) {
    params.set("run_id", state.currentRunId);
  } else if (scope === "session" && state.currentRunId) {
    const run = state.runs.find((item) => item.run_id === state.currentRunId);
    if (run?.session_id) params.set("session_id", String(run.session_id));
  } else if (scope === "all-user") {
    params.set("include_user", "1");
  }
  const operation = $("memory-op-operation-filter")?.value || "";
  const memoryId = $("memory-op-memory-filter")?.value?.trim() || "";
  const traceId = $("memory-op-trace-filter")?.value?.trim() || "";
  const order = $("memory-op-order-filter")?.value || "desc";
  if (operation) params.set("operation", operation);
  if (memoryId) params.set("memory_id", memoryId);
  if (traceId) params.set("trace_id", traceId);
  params.set("order", order);
  root.className = "memory-ops empty";
  root.textContent = "正在加载 Memory 操作…";
  try {
    const payload = await fetchJSON(`/api/v1/memory-operations?${params.toString()}`);
    state.memoryOperations = payload;
    renderMemoryOperations(payload);
  } catch (error) {
    state.lastError = `Memory 操作加载失败：${error.message}`;
    showError(state.lastError);
    root.className = "memory-ops empty";
    root.textContent = state.lastError;
  }
}

function renderMemoryOperations(payload) {
  const root = $("memory-operations");
  const summary = $("memory-operations-summary");
  if (!root || !summary) return;
  const operations = payload && Array.isArray(payload.operations) ? payload.operations : [];
  summary.className = "kv";
  const stats = payload?.summary || {};
  const ops = stats.by_operation || {};
  summary.replaceChildren(
    make("span", "key", "Count"),
    make("span", "value", `${formatNumber(payload?.count || 0)} / ${formatNumber(payload?.total || 0)}`),
    make("span", "key", "Read / Write / Delete"),
    make("span", "value", `${formatNumber(ops.read || 0)} / ${formatNumber(ops.write || 0)} / ${formatNumber(ops.delete || 0)}`),
    make("span", "key", "Failures / Lifecycle (errors)"),
    make("span", "value", `${formatNumber(stats.failures || 0)} / ${formatNumber(stats.lifecycle_events || 0)} (${formatNumber(stats.lifecycle_failures || 0)})`),
    make("span", "key", "Trace / Step linked"),
    make("span", "value", `${formatNumber(stats.trace_linked || 0)} / ${formatNumber(stats.step_linked || 0)}`),
    make("span", "key", "Last lifecycle"),
    make("span", "value", stats.last_lifecycle_at || "—"),
    make("span", "key", "Last reap"),
    make("span", "value", (() => {
      const reaper = payload?.reaper || {};
      if (!reaper.completed_at) return "—";
      const counts = reaper.counts || {};
      return `${new Date(Number(reaper.completed_at) * 1000).toLocaleString()} · `
        + `processed ${formatNumber(reaper.processed || 0)} · `
        + `archived ${formatNumber(counts.archived || 0)} · `
        + `quarantined ${formatNumber(counts.quarantined || 0)} · `
        + `deleted ${formatNumber(counts.deleted || 0)} · `
        + `errors ${formatNumber(counts.errors || 0)}`;
    })()),
  );
  const reaper = payload?.reaper || {};
  const reaperRoot = $("memory-op-reaper");
  if (reaperRoot) {
    reaperRoot.replaceChildren();
    if (reaper.completed_at) {
      const counts = reaper.counts || {};
      reaperRoot.classList.remove("hidden");
      reaperRoot.append(make("div", "card-title", "Last Lifecycle Reap"));
      reaperRoot.append(make("div", "muted", [
        `processed ${formatNumber(reaper.processed || 0)}`,
        `decayed ${formatNumber(counts.decayed || 0)}`,
        `archived ${formatNumber(counts.archived || 0)}`,
        `quarantined ${formatNumber(counts.quarantined || 0)}`,
        `deleted ${formatNumber(counts.deleted || 0)}`,
        `errors ${formatNumber(counts.errors || 0)}`,
        reaper.dry_run ? "dry-run" : "applied",
      ].join(" · ")));
      for (const key of ["archived", "quarantined", "deleted", "errors"]) {
        const values = Array.isArray(reaper[key]) ? reaper[key] : [];
        if (!values.length) continue;
        reaperRoot.append(make("div", "memory-op-reaper-list",
          `${key}: ${values.slice(0, 8).map((item) => String(item)).join(", ")}` +
          (values.length > 8 ? ` … +${values.length - 8}` : "")));
      }
    } else {
      reaperRoot.classList.add("hidden");
    }
  }
  if (!operations.length) {
    root.className = "memory-ops empty";
    root.textContent = "当前过滤条件下没有 Memory 操作";
    return;
  }
  root.className = "memory-ops";
  root.replaceChildren();
  for (const op of operations) {
    const row = make("div", "memory-op-row");
    const head = make("div", "memory-op-head");
    const status = String(op.status || "ok");
    head.append(
      make("span", "memory-op-time", String(op.at || "—")),
      make("span", `semantic-status status-${status.toLowerCase()}`, status),
      make("span", "memory-op-op", `${op.operation || "—"} · ${op.action || "—"}`),
    );
    row.append(head);
    const ids = [
      op.memory_id ? `memory ${shortId(op.memory_id, 24)}` : "",
      op.candidate_id ? `candidate ${shortId(op.candidate_id, 24)}` : "",
    ].filter(Boolean);
    const meta = [
      op.source ? `source ${op.source}` : "",
      op.scope ? `scope ${op.scope}` : "",
      op.confidence !== null && op.confidence !== undefined ? `confidence ${Number(op.confidence).toFixed(2)}` : "",
      op.ttl_seconds !== null && op.ttl_seconds !== undefined ? `ttl ${formatDuration(Number(op.ttl_seconds) * 1000)}` : "",
      op.read_kind ? `read ${op.read_kind}` : "",
      op.result_count ? `result ${op.result_count}` : "",
      op.trace_id ? `trace ${shortId(op.trace_id, 16)}` : "",
      op.turn_id ? `turn ${shortId(op.turn_id, 18)}` : "",
      op.step ? `step ${op.step}` : "",
      op.session_id ? `session ${shortId(op.session_id, 14)}` : "",
    ].filter(Boolean);
    if (meta.length) row.append(make("div", "muted", meta.join(" · ")));
    if (ids.length) row.append(make("div", "memory-op-ids", ids.join(" · ")));
    const manifest = op.metadata?.deletion_manifest;
    if (manifest && typeof manifest === "object") {
      row.append(make("div", "memory-op-manifest",
        `deletion ${manifest.deletion_id || "—"} · mode ${manifest.mode || "—"} · status ${manifest.status || "—"} · residual ${(manifest.residual_stores || []).join(", ") || "none"}`));
    }
    root.append(row);
  }
}

async function loadLogs() {
  const summaryRoot = $("logs-summary");
  const listRoot = $("logs-list");
  if (!summaryRoot || !listRoot) return;
  const params = new URLSearchParams({limit: "500"});
  const severity = $("log-severity-filter")?.value || "";
  const source = $("log-source-filter")?.value || "";
  const manualRunId = $("log-run-filter")?.value.trim() || "";
  const scope = $("log-scope-filter")?.value || "run";
  const order = $("log-order-filter")?.value || "asc";
  let runId = "";
  let sessionId = "";
  if (scope === "run") {
    runId = manualRunId || state.currentRunId || "";
    if (!runId) sessionId = state.currentSessionId || "";
  } else if (scope === "session") {
    sessionId = state.currentSessionId || "";
    if (!sessionId) runId = manualRunId || state.currentRunId || "";
  }
  const search = $("log-search")?.value.trim() || "";
  if (severity) params.set("severity", severity);
  if (source) params.set("source", source);
  if (runId) params.set("run_id", runId);
  if (sessionId) params.set("session_id", sessionId);
  if (order) params.set("order", order);
  if (search) params.set("q", search);
  try {
    const payload = await fetchJSON(`/api/v1/logs?${params.toString()}`);
    const logs = payload.logs || [];
    const counts = {};
    for (const item of logs) {
      const key = item.severity || "info";
      counts[key] = (counts[key] || 0) + 1;
    }
    summaryRoot.replaceChildren();
    summaryRoot.className = "log-summary-grid";
    for (const [label, value, tone] of [
      ["Logs", formatNumber(logs.length), ""],
      ["Critical", formatNumber(counts.critical || 0), "critical"],
      ["Error", formatNumber(counts.error || 0), "error"],
      ["Warning", formatNumber(counts.warning || 0), "warning"],
      ["Info", formatNumber(counts.info || 0), "info"],
    ]) {
      const card = make("div", `log-summary-item ${tone}`.trim());
      card.append(make("span", "log-summary-label", label));
      card.append(make("strong", "log-summary-value", value));
      summaryRoot.append(card);
    }
    listRoot.replaceChildren();
    listRoot.className = logs.length ? "log-list" : "log-list empty";
    for (const item of logs) {
      const itemAttrs = item.attributes || {};
      const isLlm = item.source === "llm_interaction";
      const isTool = item.source === "tool_execution";
      const entry = make("article", `log-entry severity-${item.severity || "info"} source-${item.source || "log"}`);
      const head = make("div", "log-entry-head");
      head.append(make("span", "log-time", formatTime(item.timestamp)));
      const severityNode = make("span", `log-severity severity-${item.severity || "info"}`, String(item.severity || "info").toUpperCase());
      head.append(severityNode);
      const main = make("div", "log-entry-main");
      const titleLine = make("div", "log-entry-title");
      titleLine.append(make("span", "log-source-badge", item.source || "log"));
      if (item.logger) titleLine.append(make("span", "log-logger", item.logger));
      titleLine.append(make("span", "log-message", item.message || ""));
      main.append(titleLine);
      appendLogSessionContext(main, item);
      if (!isLlm && !isTool) {
        const entries = Object.entries(itemAttrs)
          .filter(([key]) => !["event_name", "event_kind"].includes(key));
        if (entries.length) {
          const attrMeta = make("div", "log-meta");
          for (const [key, value] of entries) {
            attrMeta.append(logChip(`${key}=${typeof value === "object" ? prettyJsonValue(value) : value}`));
          }
          main.append(attrMeta);
        }
      }
      head.append(main);
      entry.append(head);
      if (isLlm || isTool) {
        const details = document.createElement("details");
        details.className = "log-expand";
        details.append(make(
          "summary",
          "",
          isLlm ? "展开完整 Prompt 与完成文本" : "展开完整工具输入输出与副作用",
        ));
        details.append(isLlm ? renderLlmInteractionBody(item) : renderToolExecutionBody(item));
        entry.append(details);
      }
      listRoot.append(entry);
    }
    if (!logs.length) listRoot.textContent = "暂无日志";
  } catch (error) {
    summaryRoot.className = "log-summary-grid empty";
    summaryRoot.textContent = "日志加载失败";
    listRoot.className = "log-list empty";
    listRoot.textContent = error.message;
  }
}

async function loadLoopDepth() {
  const summaryRoot = $("loop-depth-summary");
  const phasesRoot = $("loop-depth-phases");
  if (!summaryRoot || !phasesRoot) return;
  const fmt = (value) => value === null || value === undefined
    ? "—" : Number(value).toFixed(2);
  try {
    const payload = await fetchJSON("/api/v1/loop-depth");
    summaryRoot.replaceChildren();
    summaryRoot.className = "kv";
    for (const [label, value] of [
      ["Runs", formatNumber(payload.runs)],
      ["Total steps", formatNumber(payload.total_steps)],
      ["Average depth", fmt(payload.average_depth)],
      ["Max depth", formatNumber(payload.max_depth)],
      ["P50 depth", fmt(payload.p50_depth)],
      ["P95 depth", fmt(payload.p95_depth)],
      ["P99 depth", fmt(payload.p99_depth)],
      ["Phase transitions", formatNumber(payload.phase_transitions)],
      ["Max-steps hits", formatNumber(payload.max_steps_hits)],
    ]) {
      summaryRoot.append(
        make("span", "key", label),
        make("strong", "value", value),
      );
    }
    const phases = Object.entries(payload.phase_counts || {});
    phasesRoot.replaceChildren();
    phasesRoot.className = phases.length
      ? "mini-events" : "mini-events empty";
    for (const [phase, count] of phases) {
      phasesRoot.append(make("div", "mini-event", `${phase} · ${formatNumber(count)}`));
    }
    if (!phases.length) phasesRoot.textContent = "暂无阶段转场";
  } catch (error) {
    summaryRoot.className = "kv empty";
    summaryRoot.textContent = "循环深度加载失败";
    phasesRoot.className = "mini-events empty";
    phasesRoot.textContent = error.message;
  }
}

async function loadCircuitBreakers() {
  const root = $("circuit-breaker-summary");
  if (!root) return;
  try {
    const payload = await fetchJSON("/api/v1/circuit-breakers");
    const items = payload.circuit_breakers || [];
    root.replaceChildren();
    root.className = items.length ? "mini-events" : "mini-events empty";
    for (const item of items) {
      const retry = Number(item.retry_after_seconds || 0);
      root.append(make(
        "div",
        "mini-event",
        `[${item.scope || "breaker"}] ${item.key || "-"} · ${item.state || "unknown"} · ` +
        `failures ${formatNumber(item.consecutive_failures)}/${formatNumber(item.attempts)}` +
        ` · success ${formatNumber(item.successes)}` +
        (retry > 0 ? ` · retry_after ${retry.toFixed(1)}s` : "") +
        (item.error ? ` · ${item.error}` : ""),
      ));
    }
    if (!items.length) {
      root.textContent = payload.live
        ? "当前无已观测熔断器"
        : "暂无实时熔断状态（仅 Web UI 只读模式）";
    }
  } catch (error) {
    root.className = "mini-events empty";
    root.textContent = error.message;
  }
}

async function loadRetryRates() {
  const summaryRoot = $("retry-rate-summary");
  const scopesRoot = $("retry-rate-scopes");
  if (!summaryRoot || !scopesRoot) return;
  const formatPct = (value) => `${(Number(value || 0) * 100).toFixed(1)}%`;
  try {
    const payload = await fetchJSON("/api/v1/retry-rates");
    summaryRoot.replaceChildren();
    summaryRoot.className = "kv";
    for (const [label, value] of [
      ["Retry rate", formatPct(payload.retry_rate)],
      ["Retry success rate", formatPct(payload.retry_success_rate)],
      ["LLM retry rate", formatPct(payload.llm_retry_rate)],
      ["LLM retry success", formatPct(payload.llm_retry_success_rate)],
      ["LLM attempts / calls", `${formatNumber(payload.llm_attempts)} / ${formatNumber(payload.llm_calls)}`],
      ["LLM retry attempts", formatNumber(payload.llm_retry_attempts)],
      ["Tool retry rate", formatPct(payload.tool_retry_rate)],
      ["Tool retry success", formatPct(payload.tool_retry_success_rate)],
      ["Tool calls / retried", `${formatNumber(payload.tool_calls)} / ${formatNumber(payload.tool_retried_calls)}`],
      ["Recovery decisions", `${formatNumber(payload.retry_decisions)} retry / ${formatNumber(payload.recovery_decisions)} total`],
    ]) {
      summaryRoot.append(
        make("span", "key", label),
        make("strong", "value", value),
      );
    }
    const llm = payload.llm || {};
    const tool = payload.tool || {};
    scopesRoot.replaceChildren();
    scopesRoot.className = "mini-events";
    for (const [label, item, unit] of [
      ["LLM", llm, "calls"],
      ["Tool", tool, "calls"],
    ]) {
      const retried = Number(item.retried_calls || 0);
      const total = Number(item.calls || 0);
      const successes = Number(item.retry_successes || 0);
      scopesRoot.append(make(
        "div",
        "mini-event",
        `${label} · retried ${formatNumber(retried)}/${formatNumber(total)} ${unit}` +
        ` (${formatPct(item.retry_rate)}) · ` +
        `retry success ${formatNumber(successes)}/${formatNumber(retried)}` +
        ` (${formatPct(item.retry_success_rate)})` +
        (item.retry_attempts !== undefined
          ? ` · retry attempts ${formatNumber(item.retry_attempts)}`
          : ""),
      ));
    }
  } catch (error) {
    summaryRoot.className = "kv empty";
    summaryRoot.textContent = "重试数据加载失败";
    scopesRoot.className = "mini-events empty";
    scopesRoot.textContent = error.message;
  }
}

async function loadErrorRates() {
  const summaryRoot = $("error-rate-summary");
  const categoriesRoot = $("error-rate-categories");
  if (!summaryRoot || !categoriesRoot) return;
  const formatPct = (value) => `${(Number(value || 0) * 100).toFixed(1)}%`;
  try {
    const payload = await fetchJSON("/api/v1/error-rates");
    summaryRoot.replaceChildren();
    summaryRoot.className = "kv";
    for (const [label, value] of [
      ["LLM attempts", formatNumber(payload.llm_attempts)],
      ["LLM failures", formatNumber(payload.llm_failures)],
      ["Tool calls", formatNumber(payload.tool_calls)],
      ["Tool failures", formatNumber(payload.tool_failures)],
      ["Acceptance checks", formatNumber(payload.acceptance_checks)],
      ["Acceptance failures", formatNumber(payload.acceptance_failures)],
    ]) {
      summaryRoot.append(
        make("span", "key", label),
        make("strong", "value", value),
      );
    }
    const categories = payload.categories || [];
    categoriesRoot.replaceChildren();
    categoriesRoot.className = categories.length
      ? "mini-events" : "mini-events empty";
    for (const item of categories) {
      const sources = Object.entries(item.sources || {})
        .map(([key, value]) => `${key}=${value}`)
        .join(" · ");
      categoriesRoot.append(make(
        "div",
        "mini-event",
        `${item.label} · ${item.count}/${item.denominator} = ${formatPct(item.rate)}` +
        ` (${item.denominator_label || "denominator"})` +
        (sources ? ` · ${sources}` : ""),
      ));
    }
    if (!categories.length) categoriesRoot.textContent = "暂无错误分类";
  } catch (error) {
    summaryRoot.className = "kv empty";
    summaryRoot.textContent = "错误率加载失败";
    categoriesRoot.className = "mini-events empty";
    categoriesRoot.textContent = error.message;
  }
}

async function loadTokenBudget() {
  const summaryRoot = $("token-budget-summary");
  const alertsRoot = $("token-budget-alerts");
  const windowsRoot = $("token-budget-windows");
  const tasksRoot = $("token-budget-tasks");
  const agentsRoot = $("token-budget-agents");
  if (!summaryRoot || !alertsRoot || !windowsRoot || !tasksRoot || !agentsRoot) return;
  const formatPct = (value) => value === null || value === undefined
    ? "—" : `${(Number(value || 0) * 100).toFixed(1)}%`;
  const renderBuckets = (root, items, label) => {
    root.replaceChildren();
    root.className = items.length ? "mini-events" : "mini-events empty";
    if (!items.length) {
      root.textContent = `暂无${label}消耗`;
      return;
    }
    for (const item of items) {
      const budget = item.budget_tokens > 0
        ? ` · budget ${formatNumber(item.budget_tokens)} (${formatPct(item.utilization)})`
        : "";
      root.append(make(
        "div",
        "mini-event",
        `${item.key} · ${formatNumber(item.total_tokens)} tok · ` +
        `in ${formatNumber(item.input_tokens)} / out ${formatNumber(item.output_tokens)} · ` +
        `$${Number(item.cost_usd || 0).toFixed(4)}${budget}`,
      ));
    }
  };
  try {
    const payload = await fetchJSON("/api/v1/token-budget");
    summaryRoot.replaceChildren();
    summaryRoot.className = "kv";
    for (const [label, value] of [
      ["Total tokens", formatNumber(payload.total_tokens)],
      ["Input tokens", formatNumber(payload.input_tokens)],
      ["Output tokens", formatNumber(payload.output_tokens)],
      ["Cache read / write", `${formatNumber(payload.cache_read_tokens)} / ${formatNumber(payload.cache_creation_tokens)}`],
      ["Cost", `$${Number(payload.cost_usd || 0).toFixed(4)}`],
      ["Attempts", formatNumber(payload.attempts)],
      ["Healthy", payload.healthy ? "yes" : "no"],
    ]) {
      summaryRoot.append(
        make("span", "key", label),
        make("strong", "value", value),
      );
    }
    const alerts = payload.alerts || [];
    alertsRoot.replaceChildren();
    alertsRoot.className = alerts.length ? "mini-events" : "mini-events empty";
    for (const alert of alerts) {
      alertsRoot.append(make(
        "div",
        "mini-event",
        `${alert.severity}: [${alert.scope}/${alert.key}] ${alert.message}`,
      ));
    }
    if (!alerts.length) alertsRoot.textContent = "暂无预算告警";

    const windows = payload.windows || [];
    windowsRoot.replaceChildren();
    windowsRoot.className = windows.length ? "mini-events" : "mini-events empty";
    for (const window of windows) {
      const budget = window.budget_tokens > 0
        ? ` / ${formatNumber(window.budget_tokens)} (${formatPct(window.utilization)})`
        : " / untracked";
      windowsRoot.append(make(
        "div",
        "mini-event",
        `${window.name} (${formatNumber(window.seconds)}s) · ` +
        `${formatNumber(window.total_tokens)} tok${budget} · ` +
        `in ${formatNumber(window.input_tokens)} / out ${formatNumber(window.output_tokens)} · ` +
        `${window.status}`,
      ));
    }
    if (!windows.length) windowsRoot.textContent = "暂无窗口统计";

    renderBuckets(tasksRoot, payload.tasks || [], "任务");
    renderBuckets(agentsRoot, payload.agents || [], " Agent ");
  } catch (error) {
    summaryRoot.className = "kv empty";
    summaryRoot.textContent = "Token 预算加载失败";
    alertsRoot.className = "mini-events empty";
    alertsRoot.textContent = error.message;
    windowsRoot.className = "mini-events empty";
    windowsRoot.textContent = "—";
    tasksRoot.className = "mini-events empty";
    tasksRoot.textContent = "—";
    agentsRoot.className = "mini-events empty";
    agentsRoot.textContent = "—";
  }
}

// provider 与 model 任一缺失都不应渲染成 "/model" 或空串。
function providerModelLabel(provider, model) {
  const name = [provider, model].filter(Boolean).join("/");
  return name || "—";
}

// 控制台头部只留最后两段路径，完整路径放 title 提示，避免挤掉 provider/model。
function formatCwd(cwd, keep = 2) {
  const text = String(cwd || "").replace(/[\\/]+$/, "");
  if (!text) return "";
  const parts = text.split(/[\\/]/).filter(Boolean);
  if (parts.length <= keep) return text;
  return `…/${parts.slice(-keep).join("/")}`;
}

//: URL hash 定位：#run=<id>&trace=<id>&span=<id>&tab=<name>
//: 用 replaceState 更新（不产生历史条目），便于把"这个位置"直接发给别人。
function readLocationState() {
  const params = new URLSearchParams(location.hash.replace(/^#/, ""));
  return {
    run: params.get("run") || "",
    trace: params.get("trace") || "",
    span: params.get("span") || "",
    tab: params.get("tab") || "",
  };
}

function writeLocationState() {
  const params = new URLSearchParams();
  if (state.currentRunId) params.set("run", state.currentRunId);
  if (state.traceFilter) params.set("trace", state.traceFilter);
  if (state.highlightSpan) params.set("span", state.highlightSpan);
  const activeTab = document.querySelector(".tab.active");
  if (activeTab) params.set("tab", activeTab.dataset.tab);
  const hash = params.toString();
  const target = hash ? `#${hash}` : location.pathname + location.search;
  if (location.hash === (hash ? `#${hash}` : "")) return;
  history.replaceState(null, "", target);
}

function applyLocationState(initial = false) {
  const wanted = readLocationState();
  if (wanted.tab && document.querySelector(`.tab[data-tab="${wanted.tab}"]`)) {
    switchTab(wanted.tab);
  }
  if (wanted.run && wanted.run !== state.currentRunId) {
    return selectRun(wanted.run, wanted).catch((error) => showError(error.message));
  }
  if (wanted.trace !== state.traceFilter || wanted.span !== state.highlightSpan) {
    state.traceFilter = wanted.trace;
    state.highlightSpan = wanted.span;
    const select = $("trace-filter");
    if (select) select.value = wanted.trace;
    if (!initial) renderTimeline();
  }
  return undefined;
}

function renderRuns() {
  const root = $("run-list");
  root.replaceChildren();
  if (!state.runs.length) {
    const hint = state.lastError
      ? state.lastError
      : (state.workspace
        ? `暂无 Agent run\n${formatCwd(state.workspace)}`
        : "暂无 Agent run\n启动 krelcode 后刷新");
    root.append(make("div", "empty", hint));
    return;
  }
  for (const run of state.runs) {
    const button = make("button", "run-item");
    if (run.run_id === state.currentRunId) button.classList.add("active");
    button.type = "button";
    button.title = [
      run.run_id,
      run.workspace_root || "",
      run.permission_mode ? `permission ${run.permission_mode}` : "",
    ].filter(Boolean).join("\n");
    button.append(
      make("span", "run-model", providerModelLabel(run.provider, run.model)),
    );
    const meta = make("span", "run-meta");
    meta.append(
      make("span", "run-mode", String(run.run_mode || "run").toUpperCase()),
      make("span", "", formatDate(run.started_at)),
    );
    button.append(meta);
    button.addEventListener("click", () => selectRun(run.run_id));
    root.append(button);
  }
}

async function selectRun(runId, target = {}) {
  if (!runId) return;
  state.currentRunId = runId;
  const selected = state.runs.find((item) => item.run_id === runId);
  state.currentSessionId = String(selected?.session_id || "");
  const logRunInput = $("log-run-filter");
  if (logRunInput) {
    logRunInput.placeholder = `run_id（默认: ${shortId(runId, 18)}）`;
  }
  state.traceTree = null;
  state.timeTravel = null;
  state.timeTravelReplay = null;
  state.timeTravelFork = null;
  stopTimeTravelPlayback();
  state.lastError = "";
  state.runStatus = "";
  state.runHasEvents = null;
  state.events = [];
  state.knownSequences.clear();
  state.visibilitySent.clear();
  state.filter = "all";
  state.traceFilter = target.trace || "";
  state.highlightSpan = target.span || "";
  state.highlightTrace = target.trace || "";
  state.eventFilter = "";
  state.eventSearch = "";
  const traceSelect = $("trace-filter");
  if (traceSelect) traceSelect.value = state.traceFilter;
  writeLocationState();
  document.querySelectorAll(".filter").forEach((button) => {
    button.classList.toggle("active", button.dataset.kind === "all");
  });
  renderRuns();
  $("timeline").replaceChildren(make("div", "empty", "Loading events…"));
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
  try {
    const [runPayload, eventPayload, tracePayload, healthPayload, spanHealthPayload] = await Promise.all([
      fetchJSON(`/api/v1/runs/${encodeURIComponent(runId)}`),
      fetchJSON(`/api/v1/runs/${encodeURIComponent(runId)}/events?after=0&limit=50000`),
      fetchJSON(`/api/v1/runs/${encodeURIComponent(runId)}/trace`),
      fetchJSON(`/api/v1/runs/${encodeURIComponent(runId)}/health`),
      fetchJSON(`/api/v1/runs/${encodeURIComponent(runId)}/span-health`),
    ]);
    renderRunHeader(runPayload);
    state.currentSessionId = String(
      runPayload.manifest?.session_id || state.currentSessionId || "");
    if (document.getElementById("panel-trace-tree").classList.contains("active")) {
      await loadTraceTree();
    }
    if (document.getElementById("panel-logs")?.classList.contains("active")) {
      loadLogs();
    }
    if (document.getElementById("panel-business-flows")?.classList.contains("active")) {
      loadBusinessFlows();
    }
    if (document.getElementById("panel-memory-operations")?.classList.contains("active")) {
      loadMemoryOperations();
    }
    if (document.getElementById("panel-time-travel")?.classList.contains("active")) {
      await loadTimeTravel();
    }
    if (document.getElementById("panel-failure-context")?.classList.contains("active")) {
      loadFailureContext();
    }
    state.spanHealth = spanHealthPayload;
    state.semanticTrace = tracePayload;
    renderSemanticTrace(tracePayload);
    state.health = healthPayload;
    renderHealth(healthPayload, spanHealthPayload);
    for (const event of eventPayload.events || []) appendEvent(event, false);
    renderTimeline();
    renderContext();
    connectStream(runId);
  } catch (error) {
    state.lastError = `Run 加载失败：${error.message}`;
    showError(state.lastError);
    renderTimeline();
  }
}

function renderRunHeader(payload) {
  const manifest = payload.manifest || {};
  const metrics = payload.metrics || {};
  const title = $("run-title");
  title.textContent = providerModelLabel(manifest.provider, manifest.model);
  title.title = [manifest.provider, manifest.model].filter(Boolean).join(" / ");
  const subtitle = $("run-subtitle");
  subtitle.textContent = [
    formatCwd(manifest.workspace_root),
    manifest.permission_mode ? `权限 ${manifest.permission_mode}` : "",
    `run ${shortId(manifest.run_id, 18)}`,
    manifest.session_id ? `session ${shortId(manifest.session_id, 14)}` : "",
    manifest.experiment_name ? `experiment ${manifest.experiment_name}` : "",
  ].filter(Boolean).join(" · ");
  subtitle.title = manifest.workspace_root || "";
  const badge = $("run-badge");
  const live = payload.live || {};
  const isLive = Boolean(metrics.live) && live.run_id === manifest.run_id;
  const status = String(
    (isLive ? live.status : "") || metrics.status || "running");
  const statusLabel = {
    idle: "IDLE",
    starting: "STARTING",
    stale: "NO EVENTS",
    running: "RUNNING",
    completed: "COMPLETED",
    cancelled: "CANCELLED",
    failed: "FAILED",
  }[status] || status.toUpperCase();
  badge.textContent = statusLabel;
  badge.className = `run-badge ${status}`;
  badge.title = isLive
    ? `CLI 实时状态 · ${live.phase || live.status || ""}`
    : metrics.has_events === false
      ? "该 Run 还没有任何事件：可能尚未发送消息，或进程已退出"
      : "";
  $("m-status").textContent = statusLabel.toLowerCase();
  $("m-tokens").textContent = formatNumber(metrics.total_tokens);
  $("m-tools").textContent = formatNumber(metrics.tool_calls);
  if (isLive) {
    $("m-status").title = `CLI 正在运行 · ${live.messages || 0} 条消息 · `
      + `${live.events || 0} 事件 · 丢弃 ${live.dropped_events || 0}`;
  }
  state.runStatus = status;
  state.runHasEvents = metrics.has_events !== false;
  $("m-duration").textContent = metrics.has_events === false
    ? "—"
    : formatDuration(metrics.duration_ms);
  $("m-events").textContent = formatNumber(metrics.event_count);
  $("m-health").textContent = `${formatNumber(metrics.sequence_gaps)} / ${formatNumber(metrics.errors)}`;
  renderChannel(payload.channel || {});
}

function renderChannel(channel) {
  state.channel = channel || {};
  const summary = $("channel-summary");
  const capabilities = $("channel-capabilities");
  summary.replaceChildren();
  capabilities.replaceChildren();
  if (!channel || !Object.keys(channel).length) {
    summary.className = "kv empty";
    summary.textContent = "当前 Run 未绑定 Channel";
    capabilities.className = "kv empty";
    capabilities.textContent = "暂无 Channel 能力信息";
    return;
  }
  summary.className = "kv";
  const entries = [
    ["Channel", channel.channel_id || "—"],
    ["Thread", channel.thread_id || "—"],
    ["Principal", channel.principal_id || channel.external_user_id || "—"],
    ["Session", shortId(channel.session_id || "—", 18)],
    ["Task", shortId(channel.active_task_id || "—", 18)],
    ["Event cursor", channel.event_cursor || "—"],
    ["Input", channel.input_kind || channel.trigger || "—"],
    ["Connected", channel.connected ? "yes" : "metadata only"],
  ];
  for (const [key, value] of entries) {
    summary.append(make("span", "key", key), make("span", "value", value));
  }
  const caps = channel.capabilities || {};
  const capEntries = Object.entries(caps).filter(([key]) => key !== "metadata");
  if (!capEntries.length) {
    capabilities.className = "kv empty";
    capabilities.textContent = "暂无 Channel 能力信息";
    return;
  }
  capabilities.className = "kv";
  for (const [key, value] of capEntries) {
    capabilities.append(
      make("span", "key", key.replaceAll("_", " ")),
      make("span", "value", typeof value === "boolean" ? (value ? "yes" : "no") : String(value)),
    );
  }
}

function renderSemanticTrace(trace) {
  const root = $("semantic-trace");
  root.replaceChildren();
  const tree = trace && Array.isArray(trace.tree) ? trace.tree : [];
  if (!tree.length) {
    root.className = "semantic-trace empty";
    root.textContent = "暂无语义 Trace";
    return;
  }
  root.className = "semantic-trace";
  const scores = state.spanHealth?.by_span_id || {};
  for (const node of tree) root.append(renderSemanticNode(node, 0, scores));
}

function renderHealth(health, spanHealth = state.spanHealth) {
  const result = health.result || {};
  const failure = result.first_failure || {};
  const resultRoot = $("health-result");
  resultRoot.className = "kv";
  resultRoot.replaceChildren();
  for (const [label, value] of [
    ["Runtime", result.runtime_status || "unknown"],
    ["Business", result.business_status || "unknown"],
    ["Accepted", result.business_accepted === null || result.business_accepted === undefined ? "unknown" : (result.business_accepted ? "yes" : "no")],
    ["First failure", failure.kind ? `${failure.kind} · ${failure.name}` : "none"],
    ["Error", failure.error_kind || "—"],
    ["Origin", failure.failure_origin || "unknown"],
    ["Timeout", failure.is_timeout === undefined ? "unknown" : (failure.is_timeout ? "yes" : "no")],
    ["Continued", failure.continued_after_failure === undefined ? "unknown" : (failure.continued_after_failure ? "yes" : "no")],
    ["Propagation", (failure.propagation || []).map((item) => item.kind).join(" → ") || "—"],
  ]) {
    resultRoot.append(make("span", "key", label), make("span", "value", String(value)));
  }

  const latency = health.latency || {};
  const model = health.model_performance || {};
  const latencyRoot = $("health-latency");
  latencyRoot.className = "kv";
  latencyRoot.replaceChildren();
  for (const [label, value] of [
    ["Request", latency.request_ms],
    ["First visible progress", latency.first_visible_progress_ms],
    ["First substantive output", latency.first_substantive_output_ms],
    ["Model TTFT", latency.model_ttft_ms],
    ["Visibility lag", latency.visible_after_model_ttft_ms],
    ["Visibility basis", latency.visibility_basis || "unknown"],
    ["TPOT P50", model.tpot_p50_ms],
    ["Output tok/s P50", model.output_tokens_per_second_p50],
  ]) {
    const formatted = value === null || value === undefined
      ? "unknown"
      : label.includes("tok/s") ? Number(value).toFixed(2)
        : label.toLowerCase().includes("basis") ? String(value)
          : formatDuration(value);
    latencyRoot.append(make("span", "key", label), make("span", "value", formatted));
  }

  const usage = health.usage || {};
  const sessionUsage = health.session_usage || {};
  const usageRoot = $("health-usage");
  usageRoot.className = "kv";
  usageRoot.replaceChildren();
  for (const [label, value] of [
    ["Run input", formatNumber(usage.input_tokens)],
    ["Run output", formatNumber(usage.output_tokens)],
    ["Run cache read", formatNumber(usage.cache_read_tokens)],
    ["Run cost", `$${Number(usage.actual_cost_usd || 0).toFixed(4)}`],
    ["Run coverage", usage.complete ? "complete" : `${formatNumber(usage.usage_known_attempts)}/${formatNumber(usage.attempt_count)} known`],
    ["Session tokens", formatNumber(sessionUsage.total_tokens)],
    ["Session cost", `$${Number(sessionUsage.actual_cost_usd || 0).toFixed(4)}`],
    ["Agents", formatNumber((health.agent_usage || []).length)],
  ]) {
    usageRoot.append(make("span", "key", label), make("span", "value", String(value)));
  }

  const efficiency = health.efficiency || {};
  const efficiencyRoot = $("health-efficiency");
  efficiencyRoot.className = "kv";
  efficiencyRoot.replaceChildren();
  for (const [label, value] of [
    ["Steps", efficiency.step_count],
    ["LLM attempts", efficiency.llm_attempt_count],
    ["Tools", efficiency.tool_call_count],
    ["Retries / fallbacks", `${formatNumber(efficiency.llm_retry_count)} / ${formatNumber(efficiency.llm_fallback_count)}`],
    ["Duplicate tool calls", efficiency.duplicate_tool_call_count],
    ["Repeated failures", efficiency.repeated_failure_count],
    ["Compactions", efficiency.compaction_count],
    ["Guardrail denials", efficiency.guardrail_denial_count],
    ["Approval wait", formatDuration(efficiency.approval_wait_ms)],
  ]) {
    const formatted = label === "Retries / fallbacks"
      ? String(value)
      : formatNumber(value);
    efficiencyRoot.append(
      make("span", "key", label),
      make("span", "value", formatted),
    );
  }

  const kindsRoot = $("health-kinds");
  const kinds = health.kind_health || [];
  kindsRoot.replaceChildren();
  if (!kinds.length) {
    kindsRoot.className = "mini-events empty";
    kindsRoot.textContent = "暂无语义 Span";
  } else {
    kindsRoot.className = "mini-events";
    for (const item of kinds) {
      kindsRoot.append(make(
        "div",
        "mini-event",
        `${item.kind}${item.role ? ` (${item.role})` : ""} · ${item.span_count} spans · failed ${item.failed_count} · denied ${item.denied_count} · timeout ${item.timeout_count} · p50 ${formatDuration(item.duration_p50_ms)} · p95 ${formatDuration(item.duration_p95_ms)} · p99 ${formatDuration(item.duration_p99_ms)}`,
      ));
    }
  }
  const worstRoot = $("health-worst-spans");
  if (!worstRoot) return;
  const worst = spanHealth?.worst_spans || [];
  worstRoot.replaceChildren();
  if (!worst.length) {
    worstRoot.className = "mini-events empty";
    worstRoot.textContent = "暂无 Span 健康分数";
    return;
  }
  worstRoot.className = "mini-events";
  for (const item of worst) {
    const row = make("div", "mini-event");
    row.append(
      make("span", `semantic-health health-${item.grade || "healthy"}`, `${Number(item.score).toFixed(1)} · ${item.grade || "unknown"}`),
      make("span", "semantic-name", ` ${item.kind} · ${item.name || item.span_id}`),
    );
    const reasons = (item.penalties || []).map((p) => p.code).concat(item.flags || []);
    if (reasons.length) row.title = reasons.join(", ");
    worstRoot.append(row);
  }
}

function renderSemanticNode(node, depth, scores = state.spanHealth?.by_span_id || {}) {
  const box = make("div", "semantic-node");
  box.style.setProperty("--depth", String(depth));
  const row = make("div", "semantic-row");
  row.append(make("span", `semantic-kind kind-${String(node.kind || "").toLowerCase()}`, node.kind || "—"));
  row.append(make("span", "semantic-name", node.name || "—"));
  row.append(make("span", `semantic-status status-${String(node.status || "unknown").toLowerCase()}`, node.status || "unknown"));
  const score = scores[node.span_id];
  if (score) {
    const badge = make(
      "span",
      `semantic-health health-${score.grade || "healthy"}`,
      `${Number(score.score).toFixed(1)} ${score.grade || ""}`.trim(),
    );
    const explain = (score.penalties || []).map((item) => `${item.code} (-${item.deduction})`).concat(score.flags || []);
    badge.title = explain.length ? explain.join(" · ") : `coverage: ${score.coverage || "full"}`;
    row.append(badge);
  }
  if (node.duration_ms !== null && node.duration_ms !== undefined) {
    row.append(make("span", "semantic-duration", formatDuration(node.duration_ms)));
  }
  const attrs = node.attributes || {};
  const detail = node.error || node.output_summary || node.input_summary
    || node.subtype || attrs.model || attrs.tool_name || attrs.agent_role || attrs.strategy || attrs.request_id;
  if (detail) row.append(make("span", "semantic-detail", String(detail)));
  box.append(row);
  for (const child of node.children || []) {
    box.append(renderSemanticNode(child, depth + 1, scores));
  }
  return box;
}

function connectStream(runId) {
  const after = state.events.length
    ? Math.max(...state.events.map((event) => Number(event.sequence || 0)))
    : 0;
  const source = new EventSource(
    withToken(`/api/v1/runs/${encodeURIComponent(runId)}/stream?after=${after}`),
  );
  state.eventSource = source;
  source.addEventListener("agent-event", (message) => {
    try {
      const event = JSON.parse(message.data);
      if (event.run_id !== state.currentRunId) return;
      appendEvent(event, true);
    } catch (error) {
      console.warn("bad SSE event", error);
    }
  });
  source.addEventListener("error", () => {
    if (state.eventSource === source) {
      $("server-status").textContent = "reconnecting…";
      $("server-dot").classList.remove("online");
    }
  });
  source.addEventListener("open", () => {
    $("server-status").textContent = "live · SSE";
    $("server-dot").classList.add("online");
  });
}

function appendEvent(event, live) {
  const sequence = Number(event.sequence || 0);
  if (state.knownSequences.has(sequence)) return;
  state.knownSequences.add(sequence);
  state.events.push(event);
  state.events.sort((left, right) => left.sequence - right.sequence);
  if (live) {
    renderTimeline();
    renderContext();
    reportVisibleOutput(event);
    scheduleMetricsRefresh();
  }
}

function reportVisibleOutput(event) {
  if (!state.currentRunId || event.name === "run_started") return;
  const kinds = [];
  if (!state.visibilitySent.has("progress")) kinds.push("progress");
  const substantive = (
    (event.name === "llm_stream_delta" && event.payload && event.payload.text)
    || (event.name === "tool_output_delta" && event.payload && event.payload.text)
    || (event.name === "run_finished" && event.payload && event.payload.text)
  );
  if (substantive && !state.visibilitySent.has("substantive")) {
    kinds.push("substantive");
  }
  for (const kind of kinds) {
    state.visibilitySent.add(kind);
    fetchJSON(
      `/api/v1/runs/${encodeURIComponent(state.currentRunId)}/visible-output`,
      {
        method: "PUT",
        body: JSON.stringify({
          kind,
          event_id: event.event_id,
          sequence: Number(event.sequence || 0),
          observed_at: Date.now() / 1000,
          source: "webui",
        }),
      },
    ).catch((error) => {
      console.warn("visibility acknowledgement failed", error);
      state.visibilitySent.delete(kind);
    });
  }
}

function scheduleMetricsRefresh() {
  if (state.refreshTimer) return;
  state.refreshTimer = window.setTimeout(async () => {
    state.refreshTimer = null;
    if (!state.currentRunId) return;
    try {
      const [payload, trace, health] = await Promise.all([
        fetchJSON(`/api/v1/runs/${encodeURIComponent(state.currentRunId)}`),
        fetchJSON(`/api/v1/runs/${encodeURIComponent(state.currentRunId)}/trace`),
        fetchJSON(`/api/v1/runs/${encodeURIComponent(state.currentRunId)}/health`),
      ]);
      renderRunHeader(payload);
      state.semanticTrace = trace;
      renderSemanticTrace(trace);
      state.health = health;
      if (!state.events.length) renderTimeline();
      renderHealth(health);
    } catch (error) {
      console.warn(error);
    }
  }, 900);
}

function eventSummary(event) {
  const payload = event.payload || {};
  if (typeof payload.input === "string") return payload.input;
  if (typeof payload.text === "string" && payload.text) return payload.text;
  if (typeof payload.message === "string") return payload.message;
  if (typeof payload.reason === "string" && payload.reason) return payload.reason;
  if (payload.tool_call && payload.tool_call.name) {
    return `${payload.tool_call.name} ${JSON.stringify(payload.tool_call.arguments || {})}`;
  }
  if (payload.message && payload.message.content) return payload.message.content;
  if (payload.snapshot) {
    return `${formatNumber(payload.snapshot.estimated_input_tokens)} tokens · ${payload.snapshot.context_engine || "context"}`;
  }
  if (payload.error) return payload.error;
  const compact = JSON.stringify(payload);
  return compact === "{}" ? "" : compact;
}

//: 关键事件分组（页面顶部"按关键事件过滤"）
const KEY_EVENT_GROUPS = {
  run: ["run_started", "run_finished", "run_cancelled", "run_failed",
        "task_state_changed", "step_started"],
  model: ["llm_request_prepared", "llm_response_received", "llm_attempt_completed",
          "model_phase", "usage_updated", "progress_updated"],
  tool: ["tool_call_started", "tool_call_completed", "tool_output", "tool_progress",
         "action_state_changed"],
  context: ["context_assembled", "context_compressed", "context_microcompacted",
            "context_dropped", "context_warning", "compact_checkpoint_created",
            "compaction_rehydrated", "compaction_validated"],
  permission: ["approval_requested", "approval_resolved", "permission_denied",
               "security_decision_recorded", "sandbox_degraded"],
  error: ["error_occurred", "error_classified", "interrupt_requested",
          "interrupt_acknowledged"],
  subagent: ["subagent_spawned", "subagent_finished", "subagent_state_changed"],
};

function eventMatchesFilters(event) {
  if (state.filter !== "all" && event.kind !== state.filter) return false;
  if (state.traceFilter && (event.trace_id || "") !== state.traceFilter) return false;
  if (state.eventFilter) {
    if (state.eventFilter.startsWith("key:")) {
      const group = KEY_EVENT_GROUPS[state.eventFilter.slice(4)] || [];
      if (!group.includes(event.name)) return false;
    } else if (event.name !== state.eventFilter) {
      return false;
    }
  }
  if (state.eventSearch) {
    const needle = state.eventSearch.toLowerCase();
    const haystack = `${event.name} ${event.kind} ${event.turn_id || ""} ` +
      `${event.trace_id || ""} ${eventSummary(event)}`.toLowerCase();
    if (!haystack.includes(needle)) return false;
  }
  return true;
}

function refreshTraceOptions() {
  const select = $("trace-filter");
  if (!select) return;
  const counts = new Map();
  for (const event of state.events) {
    const trace = event.trace_id || "";
    if (!trace) continue;
    counts.set(trace, (counts.get(trace) || 0) + 1);
  }
  const current = state.traceFilter;
  select.replaceChildren();
  const all = document.createElement("option");
  all.value = "";
  all.textContent = `全部 trace (${counts.size})`;
  select.append(all);
  for (const [trace, count] of [...counts.entries()].sort((a, b) => b[1] - a[1])) {
    const option = document.createElement("option");
    option.value = trace;
    option.textContent = `${shortId(trace, 10)} (${count})`;
    select.append(option);
  }
  select.value = counts.has(current) ? current : "";
  if (select.value !== current) state.traceFilter = select.value;
}

function treeRow(
  label, meta, { caret = "", error = false, onClick = null, highlight = false } = {},
) {
  const row = make(
    "div", `tree-row${onClick ? " clickable" : ""}${highlight ? " tree-highlight" : ""}`);
  row.append(make("span", "tree-caret", caret));
  row.append(make("span", `tree-label${error ? " tree-error" : ""}`, label));
  if (meta) row.append(make("span", "tree-meta", meta));
  if (onClick) row.addEventListener("click", onClick);
  return row;
}

function treeChildren(rows) {
  const box = make("div", "tree-node");
  for (const row of rows) box.append(row);
  return box;
}

//: 可折叠节点：点击 caret/标题切换子树，默认展开
function collapsibleNode(
  label, meta, children, { error = false, onClick = null, highlight = false } = {},
) {
  const row = treeRow(label, meta, {
    caret: "▾",
    error,
    highlight,
    onClick: () => {
      if (onClick) onClick();
      toggle();
    },
  });
  const box = treeChildren(children);
  function toggle() {
    const hidden = box.classList.toggle("collapsed");
    const caret = row.querySelector(".tree-caret");
    if (caret) caret.textContent = hidden ? "▸" : "▾";
  }
  row.classList.add("clickable");
  return [row, box];
}

//: span 递归渲染：children 由 parent_span_id 组成（后端已嵌套）
function spanNodes(spans, onJump) {
  const out = [];
  for (const span of spans || []) {
    const names = Object.entries(span.names || {})
      .map(([name, count]) => (count > 1 ? `${name}×${count}` : name))
      .join(" · ");
    const meta = [names, formatSpanMs(span)].filter(Boolean).join(" · ");
    const label = `${span.kind || "span"} · ${span.name || span.span_id}`;
    const children = spanNodes(span.children, onJump);
    const jump = () => onJump && onJump(span);
    const highlight = Boolean(
      state.highlightSpan && span.span_id === state.highlightSpan);
    if (!children.length) {
      out.push(treeRow(label, meta, {
        caret: "·", error: span.kind === "error", onClick: jump, highlight,
      }));
      continue;
    }
    out.push(...collapsibleNode(label, meta, children, {
      error: span.kind === "error",
      onClick: jump,
      highlight,
    }));
  }
  return out;
}

function formatSpanMs(span) {
  const ms = Math.max(0, (Number(span.last_at || 0) - Number(span.first_at || 0)) * 1000);
  return ms >= 1 ? `${ms.toFixed(0)}ms` : "";
}

function renderTraceTree(payload) {
  const root = $("trace-tree");
  root.replaceChildren();
  const traces = (payload && payload.traces) || [];
  const filterSelect = $("tree-trace-filter");
  const wanted = filterSelect ? filterSelect.value : "";
  if (filterSelect) {
    const current = wanted;
    filterSelect.replaceChildren();
    const all = document.createElement("option");
    all.value = "";
    all.textContent = `全部 trace (${traces.length})`;
    filterSelect.append(all);
    for (const trace of traces) {
      const option = document.createElement("option");
      option.value = trace.trace_id || "";
      option.textContent = `${shortId(trace.trace_id || "(no-trace)", 10)} (${trace.events})`;
      filterSelect.append(option);
    }
    filterSelect.value = traces.some((item) => (item.trace_id || "") === current)
      ? current : "";
  }
  const visible = traces.filter(
    (trace) => !filterSelect || !filterSelect.value
      || (trace.trace_id || "") === filterSelect.value);
  if (!visible.length) {
    root.append(make(
      "div", "empty", traces.length ? "当前 trace 无事件" : timelineEmptyText()));
    return;
  }
  for (const trace of visible) {
    const traceMeta = `${trace.events} 事件 · ${trace.turns.length} turn`
      + (trace.errors ? ` · ${trace.errors} 错误` : "");
    const turnRows = [];
    for (const turn of trace.turns) {
      const stepRows = [];
      for (const step of turn.steps) {
        stepRows.push(...collapsibleNode(
          `step ${step.step}`, `${step.events} 事件`,
          spanNodes(step.spans, (span) => {
            state.traceFilter = trace.trace_id || "";
            state.highlightTrace = trace.trace_id || "";
            state.highlightSpan = span ? span.span_id : "";
            $("trace-filter").value = state.traceFilter;
            switchTab("timeline");
            writeLocationState();
            renderTimeline();
          }),
        ));
      }
      turnRows.push(...collapsibleNode(
        `turn ${turn.turn_id || "(none)"}`, `${turn.events} 事件`, stepRows));
    }
    root.append(...collapsibleNode(
      `trace ${shortId(trace.trace_id || "(no-trace)", 12)}`, traceMeta, turnRows,
      { error: Boolean(trace.errors) },
    ));
  }
  if (state.highlightSpan) {
    const hit = root.querySelector(".tree-highlight");
    if (hit) hit.scrollIntoView({ block: "center" });
  }
}

/**
 * Live Timeline 空态文案的时间线数据只来自磁盘 journal（run 的 events.jsonl），
 * 所以"没有 run"、"会话空闲"、"run 一条事件都没有"、"请求失败"看起来都像卡住。
 * 这里按已知状态给出可操作的说明，而不是一律"等待 Agent 事件…"。
 */
function timelineEmptyText() {
  if (state.lastError) return state.lastError;
  if (!state.currentRunId) {
    if (!state.runs.length) {
      return state.workspace
        ? `该工作区还没有 Agent run：\n${state.workspace}\n`
          + "（用 --no-observability 启动、或页面连着别的 workspace 都会是空的）"
        : "该工作区还没有 Agent run（等待 Web Gateway 返回 workspace 信息）";
    }
    return "请在左侧选择一个 Run";
  }
  const status = state.runStatus;
  if (status === "idle") {
    return "会话空闲：事件只在下一轮开始时才会出现";
  }
  if (status === "running" || status === "starting") {
    return "会话正在运行，等待首个事件落盘…";
  }
  if (status === "stale") {
    return "该 run 没有事件，且已超过空闲宽限期（可能启动后未发送消息）";
  }
  if (state.runHasEvents === true) {
    // 磁盘上有事件却没读回来：接口/权限/上限问题，不能谎称"没有事件"。
    return "该 run 有事件，但未能加载到时间线（检查 events.jsonl 权限或 Web Gateway 日志）";
  }
  return "该 run 没有事件（可能未发送消息，或进程已退出）";
}

function renderTimeline() {
  const root = $("timeline");
  root.replaceChildren();
  refreshTraceOptions();
  const filtered = state.events.filter(eventMatchesFilters);
  if (!filtered.length) {
    root.append(make(
      "div", "empty", state.events.length ? "当前筛选无事件" : timelineEmptyText()));
    return;
  }
  let highlightRow = null;
  for (const event of filtered) {
    const row = make("div", "event-row");
    if (state.highlightSpan && event.span_id === state.highlightSpan) {
      row.classList.add("highlight");
      if (!highlightRow) highlightRow = row;
    }
    row.append(make("div", "event-time", formatTime(event.timestamp)));
    row.append(make("div", `kind-pill ${event.kind}`, event.kind));
    const main = make("div", "event-main");
    main.append(make("div", "event-name", String(event.name || "event").replaceAll("_", " ")));
    const summary = eventSummary(event);
    if (summary) main.append(make("div", "event-summary", summary));
    const details = document.createElement("details");
    const toggle = document.createElement("summary");
    toggle.textContent = "查看脱敏 payload";
    const pre = document.createElement("pre");
    pre.textContent = JSON.stringify(event, null, 2);
    details.append(toggle, pre);
    main.append(details);
    row.append(main);
    row.title = "点击在 Trace 树中定位该 span";
    row.addEventListener("click", (browserEvent) => {
      // 点 payload 详情/链接/徽章时不触发定位，避免和展开、过滤冲突
      if (browserEvent.target.closest("details, pre, summary, .trace-badge")) return;
      state.highlightSpan = event.span_id || "";
      state.highlightTrace = event.trace_id || "";
      if (document.getElementById("panel-trace-tree").classList.contains("active")) {
        renderTraceTreeFromCache();
      } else if (event.trace_id) {
        document.getElementById("tree-trace-filter").value = event.trace_id;
      }
      writeLocationState();
      renderTimeline();
    });
    const span = make("div", "span-id", event.span_id || "");
    if (event.trace_id) {
      const badge = make("span", "trace-badge", shortId(event.trace_id, 8));
      badge.title = `trace ${event.trace_id}（点击只看这条链路）`;
      badge.addEventListener("click", () => {
        state.traceFilter = event.trace_id;
        state.highlightSpan = event.span_id || "";
        const select = $("trace-filter");
        if (select) select.value = event.trace_id;
        const treeSelect = $("tree-trace-filter");
        if (treeSelect) treeSelect.value = event.trace_id;
        switchTab("trace-tree");
        writeLocationState();
        renderTimeline();
      });
      span.append(badge);
    }
    row.append(span);
    root.append(row);
  }
  if (highlightRow) {
    // 从 Trace 树点进来的定位：优先滚到该 span 的首个事件，而不是滚到底部
    highlightRow.scrollIntoView({ block: "center" });
  } else if ($("auto-scroll").checked) {
    root.scrollTop = root.scrollHeight;
  }
}

function renderContext() {
  const contextEvents = state.events.filter(
    (event) => event.name === "context_assembled",
  );
  const latest = contextEvents[contextEvents.length - 1];
  if (!latest || !latest.payload || !latest.payload.snapshot) {
    return;
  }
  const snapshot = latest.payload.snapshot;
  const summary = $("context-summary");
  summary.className = "kv";
  summary.replaceChildren();
  const entries = [
    ["Engine", snapshot.context_engine || "—"],
    ["Estimated input", `${formatNumber(snapshot.estimated_input_tokens)} tok`],
    ["Budget", snapshot.budget_tokens ? `${formatNumber(snapshot.budget_tokens)} tok` : "unbounded"],
    ["Stable / Dynamic", `${formatNumber(snapshot.stable_tokens)} / ${formatNumber(snapshot.volatile_tokens)}`],
    ["Tool schemas", `${formatNumber(snapshot.tool_schema_tokens)} tok`],
    ["Memory", `${formatNumber(snapshot.memory_tokens)} tok`],
    ["Fragments / sources", `${formatNumber(snapshot.fragment_count)} / ${formatNumber(snapshot.source_count)}`],
    ["Dropped", formatNumber((snapshot.dropped_items || []).length)],
  ];
  for (const [key, value] of entries) {
    summary.append(make("span", "key", key), make("span", "value", value));
  }

  const cache = $("cache-summary");
  cache.className = "kv";
  cache.replaceChildren();
  const cacheEntries = [
    ["Cache mode", snapshot.cache_mode || "estimated"],
    ["Stable hash", shortId(snapshot.stable_hash || "—", 18)],
    ["Dynamic hash", shortId(snapshot.dynamic_hash || "—", 18)],
    ["Full hash", shortId(snapshot.full_hash || "—", 18)],
    ["Breakpoints", `${formatNumber(snapshot.cache_breakpoint_count)} / max ${formatNumber(snapshot.cache_max_breakpoints)}`],
    ["Fallback", snapshot.cache_fallback ? "yes" : "no"],
    ["Stable blocks", formatNumber(snapshot.stable_system_block_count)],
    ["Evidence blocks", formatNumber(snapshot.evidence_block_count)],
  ];
  for (const [key, value] of cacheEntries) {
    cache.append(make("span", "key", key), make("span", "value", value));
  }

  const sources = snapshot.source_tokens || {};
  renderSourceBars(sources);
  renderContextEvents();
}

function renderSourceBars(sources) {
  const root = $("context-sources");
  root.replaceChildren();
  const entries = Object.entries(sources)
    .sort((left, right) => Number(right[1]) - Number(left[1]));
  if (!entries.length) {
    root.className = "source-bars empty";
    root.textContent = "暂无来源分布";
    return;
  }
  root.className = "source-bars";
  const max = Math.max(...entries.map(([, value]) => Number(value || 0)), 1);
  for (const [name, value] of entries) {
    const row = make("div", "source-row");
    // 来源名可能很长（如 tool_playbook:tool:list_skill_resources）：省略号截断，
    // 全文放 title，避免文字溢出压到进度条上。
    const label = make("span", "source-name", name);
    label.title = name;
    const track = make("div", "source-track");
    const fill = make("div", "source-fill");
    fill.style.width = `${Math.max(1, (Number(value) / max) * 100)}%`;
    track.append(fill);
    row.append(label, track, make("span", "value", `${formatNumber(value)}`));
    root.append(row);
  }
}

function renderContextEvents() {
  const root = $("context-events");
  root.replaceChildren();
  const relevant = state.events.filter((event) => [
    "context_compressed", "context_microcompacted", "memory_loaded",
    "memory_candidate_observed", "memory_written", "compact_checkpoint_created",
  ].includes(event.name)).slice(-12);
  if (!relevant.length) {
    root.className = "mini-events empty";
    root.textContent = "暂无 Context / Memory 事件";
    return;
  }
  root.className = "mini-events";
  for (const event of relevant) {
    const row = make("div", "mini-event");
    row.append(
      make("span", "", String(event.name).replaceAll("_", " ")),
      make("span", "muted", eventSummary(event)),
    );
    root.append(row);
  }
}

async function loadExperiments() {
  try {
    const [knobsPayload, profilePayload] = await Promise.all([
      fetchJSON("/api/v1/experiments/knobs"),
      fetchJSON("/api/v1/experiments/active"),
    ]);
    state.knobs = knobsPayload.knobs || [];
    state.profile = profilePayload.profile;
    renderExperiments();
    $("profile-meta").textContent = `文件：${profilePayload.path} · profile ${shortId(profilePayload.profile.profile_hash, 16)} · 只影响下一轮`;
    renderWarnings(profilePayload.warnings || []);
  } catch (error) {
    showError(`实验配置加载失败：${error.message}`);
  }
}

function renderExperiments() {
  const root = $("knobs");
  root.replaceChildren();
  const knobs = state.profile.knobs || {};
  for (const knob of state.knobs) {
    const card = make("article", "knob");
    const head = make("div", "knob-head");
    head.append(make("label", "", knob.label));
    const value = knobs[knob.id] ?? knob.default;
    let control;
    if (knob.kind === "boolean") {
      control = document.createElement("input");
      control.type = "checkbox";
      control.checked = Boolean(value);
      control.dataset.knobId = knob.id;
      control.dataset.kind = knob.kind;
      head.append(control);
    }
    card.append(head);
    card.append(make("p", "", knob.description));
    if (knob.kind === "select") {
      control = document.createElement("select");
      control.dataset.knobId = knob.id;
      control.dataset.kind = knob.kind;
      for (const option of knob.options || []) {
        const item = document.createElement("option");
        item.value = option;
        item.textContent = option;
        item.selected = option === value;
        control.append(item);
      }
      card.append(control);
    } else if (knob.kind === "multi_select") {
      if ((knob.options || []).length) {
        const options = make("div", "multi-options");
        for (const option of knob.options) {
          const label = document.createElement("label");
          const input = document.createElement("input");
          input.type = "checkbox";
          input.value = option;
          input.checked = Array.isArray(value) && value.includes(option);
          input.dataset.knobId = knob.id;
          input.dataset.kind = knob.kind;
          label.append(input, document.createTextNode(option));
          options.append(label);
        }
        card.append(options);
      } else {
        control = document.createElement("input");
        control.type = "text";
        control.dataset.knobId = knob.id;
        control.dataset.kind = knob.kind;
        control.value = Array.isArray(value) ? value.join(", ") : "";
        control.placeholder = "逗号分隔，例如 skill_catalog_v2";
        card.append(control);
      }
    }
    root.append(card);
  }
}

function collectKnobs() {
  const values = {};
  for (const knob of state.knobs) {
    if (knob.kind === "boolean") {
      const input = document.querySelector(`input[data-knob-id="${CSS.escape(knob.id)}"][data-kind="boolean"]`);
      values[knob.id] = Boolean(input && input.checked);
    } else if (knob.kind === "select") {
      const input = document.querySelector(`select[data-knob-id="${CSS.escape(knob.id)}"]`);
      values[knob.id] = input ? input.value : knob.default;
    } else if (knob.kind === "multi_select") {
      if ((knob.options || []).length) {
        values[knob.id] = [...document.querySelectorAll(`input[data-kind="multi_select"][data-knob-id="${CSS.escape(knob.id)}"]:checked`)]
          .map((input) => input.value);
      } else {
        const input = document.querySelector(`input[data-kind="multi_select"][data-knob-id="${CSS.escape(knob.id)}"]`);
        values[knob.id] = input
          ? input.value.split(",").map((item) => item.trim()).filter(Boolean)
          : [];
      }
    }
  }
  return values;
}

async function saveProfile() {
  const button = $("save-profile");
  button.disabled = true;
  button.textContent = "保存中…";
  showError("");
  try {
    const payload = await fetchJSON("/api/v1/experiments/active", {
      method: "PUT",
      body: JSON.stringify({
        schema_version: 1,
        id: state.profile.id,
        name: state.profile.name || "Web experiment",
        description: "Edited from Krelcode Web Observatory",
        knobs: collectKnobs(),
      }),
    });
    state.profile = payload.profile;
    $("profile-meta").textContent = `文件已保存 · profile ${shortId(payload.profile.profile_hash, 16)} · 下一轮生效`;
    renderWarnings(payload.warnings || []);
  } catch (error) {
    showError(`Profile 保存失败：${error.message}`);
  } finally {
    button.disabled = false;
    button.textContent = "保存下一轮 Profile";
  }
}

function renderWarnings(warnings) {
  const root = $("profile-warnings");
  root.replaceChildren();
  if (!warnings.length) {
    root.classList.add("hidden");
    return;
  }
  root.classList.remove("hidden");
  for (const warning of warnings) {
    root.append(make("div", "", `⚠ ${warning}`));
  }
}

function switchTab(name) {
  document.querySelectorAll(".tab").forEach((item) => item.classList.remove("active"));
  document.querySelectorAll(".panel").forEach((item) => item.classList.remove("active"));
  const button = document.querySelector(`.tab[data-tab="${name}"]`);
  const panel = $(`panel-${name}`);
  if (button) button.classList.add("active");
  if (panel) panel.classList.add("active");
  if (name === "tools") {
    loadToolPolicy().catch((error) => showError(error.message));
    loadToolCatalog();
  }
  if (name === "trace-tree") {
    if (state.traceTree) {
      renderTraceTreeFromCache();
    } else if (!state.currentRunId) {
      renderTraceTree(null);
    }
    loadTraceTree();
  }
  if (name === "slo") {
    loadSLO();
    loadLLMLatency();
    loadReliability();
    loadTokenBudget();
    loadErrorRates();
    loadRetryRates();
    loadLoopDepth();
    loadCircuitBreakers();
  }
  if (name === "logs") {
    loadLogs();
  }
  if (name === "business-flows") {
    loadBusinessFlows();
  }
  if (name === "memory-operations") {
    loadMemoryOperations();
  }
  if (name === "trace-diff") {
    loadTraceDiff();
  }
  if (name === "time-travel") {
    loadTimeTravel();
  }
  if (name === "failure-context") {
    loadFailureContext();
  }
  if (name === "timeline" && state.highlightSpan) {
    renderTimeline();
  }
  writeLocationState();
}

function bindUI() {
  $("refresh-runs").addEventListener("click", loadRuns);
  $("refresh-logs")?.addEventListener("click", loadLogs);
  $("log-scope-filter")?.addEventListener("change", () => {
    const order = $("log-order-filter");
    if (order) {
      order.value = $("log-scope-filter").value === "all" ? "desc" : "asc";
    }
    loadLogs();
  });
  $("log-order-filter")?.addEventListener("change", loadLogs);
  $("log-severity-filter")?.addEventListener("change", loadLogs);
  $("log-source-filter")?.addEventListener("change", loadLogs);
  $("log-run-filter")?.addEventListener("change", loadLogs);
  $("log-search")?.addEventListener("input", loadLogs);
  $("refresh-business-flows")?.addEventListener("click", loadBusinessFlows);
  $("business-flow-scope-filter")?.addEventListener("change", loadBusinessFlows);
  $("refresh-memory-ops")?.addEventListener("click", loadMemoryOperations);
  $("memory-op-scope-filter")?.addEventListener("change", loadMemoryOperations);
  $("memory-op-operation-filter")?.addEventListener("change", loadMemoryOperations);
  $("memory-op-order-filter")?.addEventListener("change", loadMemoryOperations);
  $("memory-op-memory-filter")?.addEventListener("change", loadMemoryOperations);
  $("memory-op-trace-filter")?.addEventListener("change", loadMemoryOperations);
  $("compare-traces")?.addEventListener("click", loadTraceDiff);
  $("tt-refresh")?.addEventListener("click", () => loadTimeTravel(state.timeTravelSequence));
  $("tt-play")?.addEventListener("click", toggleTimeTravelPlayback);
  $("tt-replay")?.addEventListener("click", replayTimeTravel);
  $("tt-fork")?.addEventListener("click", forkTimeTravel);
  $("fc-refresh")?.addEventListener("click", loadFailureContext);
  $("fc-summary-generate")?.addEventListener("click", generateDerivedSummary);
  $("fc-export-regression")?.addEventListener("click", exportRegressionCase);
  $("fc-plan-repair")?.addEventListener("click", planRepair);
  $("fc-validate-repair")?.addEventListener("click", validateRepair);
  $("fc-run-judge")?.addEventListener("click", runJudge);
  $("fc-run-parallel-judge")?.addEventListener("click", runParallelJudge);
  $("tt-ws-preview")?.addEventListener("click", previewWorkspaceRestore);
  $("tt-ws-restore")?.addEventListener("click", restoreWorkspaceSnapshot);
  $("tt-slider")?.addEventListener("input", (event) => {
    const timeline = state.timeTravel?.timeline || [];
    const index = Number(event.target.value || 0);
    updateTimeTravelPosition(index);
    const entry = timeline[index];
    if (entry) scheduleTimeTravelLoad(entry.sequence);
  });
  $("tt-timeline")?.addEventListener("click", (event) => {
    const target = event.target.closest("[data-tt-sequence]");
    if (!target) return;
    stopTimeTravelPlayback();
    loadTimeTravel(Number(target.dataset.ttSequence));
  });
  $("diff-success-run")?.addEventListener("change", loadTraceDiff);
  $("diff-failed-run")?.addEventListener("change", loadTraceDiff);
  $("save-profile").addEventListener("click", saveProfile);
  $("save-tool-policy").addEventListener("click", saveToolPolicy);
  $("rotate-role").addEventListener("click", rotateRole);
  $("load-control-audit").addEventListener("click", loadControlAudit);
  $("export-control-audit").addEventListener("click", exportControlAudit);
  document.querySelectorAll(".tab").forEach((button) => {
    button.addEventListener("click", () => switchTab(button.dataset.tab));
  });
  document.querySelectorAll(".filter").forEach((button) => {
    button.addEventListener("click", () => {
      document.querySelectorAll(".filter").forEach((item) => item.classList.remove("active"));
      button.classList.add("active");
      state.filter = button.dataset.kind;
      state.highlightSpan = "";
      renderTimeline();
    });
  });
  $("export-trace").addEventListener("click", () => {
    const runId = state.currentRunId;
    if (!runId) return;
    const trace = $("tree-trace-filter").value;
    const query = trace ? `&trace=${encodeURIComponent(trace)}` : "";
    window.location.href = withToken(
      `/api/v1/runs/${encodeURIComponent(runId)}/trace-tree?format=json${query}`);
  });
  $("export-failure").addEventListener("click", () => {
    const runId = state.currentRunId;
    if (!runId) return;
    window.location.href = withToken(
      `/api/v1/runs/${encodeURIComponent(runId)}/failure-bundle`);
  });
  $("export-events").addEventListener("click", () => {
    const runId = state.currentRunId;
    if (!runId) return;
    window.location.href = withToken(
      `/api/v1/runs/${encodeURIComponent(runId)}/events?format=jsonl`);
  });
  $("tree-trace-filter").addEventListener("change", () => {
    loadTraceTree().catch((error) => showError(error.message));
  });
  $("trace-filter").addEventListener("change", (event) => {
    state.traceFilter = event.target.value;
    state.highlightSpan = "";
    writeLocationState();
    renderTimeline();
  });
  $("event-filter").addEventListener("change", (event) => {
    state.eventFilter = event.target.value;
    renderTimeline();
  });
  $("event-search").addEventListener("input", (event) => {
    state.eventSearch = event.target.value.trim();
    renderTimeline();
  });
}

let timeTravelLoadTimer = null;

function stopTimeTravelPlayback() {
  if (state.timeTravelTimer) {
    clearInterval(state.timeTravelTimer);
    state.timeTravelTimer = null;
  }
  const button = $("tt-play");
  if (button) button.textContent = "▶ 播放";
}

function updateTimeTravelPosition(index) {
  const timeline = state.timeTravel?.timeline || [];
  const entry = timeline[index];
  const pos = $("tt-position");
  if (pos) {
    pos.textContent = entry
      ? `${index + 1}/${timeline.length} · ${formatTime(entry.timestamp)} · ${entry.label}`
      : "—";
  }
}

function scheduleTimeTravelLoad(sequence) {
  if (timeTravelLoadTimer) clearTimeout(timeTravelLoadTimer);
  timeTravelLoadTimer = setTimeout(() => loadTimeTravel(sequence), 120);
}

async function loadTimeTravel(sequence = null, quiet = false) {
  if (!state.currentRunId) return;
  try {
    const suffix = sequence !== null && sequence !== undefined
      ? `?sequence=${encodeURIComponent(sequence)}` : "";
    const payload = await fetchJSON(
      `/api/v1/runs/${encodeURIComponent(state.currentRunId)}/time-travel${suffix}`,
    );
    state.timeTravel = payload;
    state.timeTravelSequence = payload.selected?.sequence ?? null;
    renderTimeTravel(payload);
  } catch (error) {
    if (!quiet) showError(`Time Travel 加载失败：${error.message}`);
  }
}

function renderTimeTravel(payload) {
  const timeline = payload.timeline || [];
  const meta = $("tt-meta");
  if (meta) {
    meta.textContent = `session ${shortId(payload.session_id || "—", 14)} · ${payload.source || "no source"} · ${timeline.length} checkpoints · ${payload.replay?.deterministic ? "deterministic ✓" : "partial replay"}`;
  }
  const root = $("tt-timeline");
  const slider = $("tt-slider");
  if (!root) return;
  root.replaceChildren();
  if (!timeline.length) {
    root.className = "tt-timeline empty";
    root.textContent = "暂无可用的时间旅行记录（需要新版会话 recorder 或历史事件）";
    if (slider) { slider.max = "0"; slider.value = "0"; }
    $("tt-state").replaceChildren();
    $("tt-history").replaceChildren();
    return;
  }
  root.className = "tt-timeline";
  const selectedSequence = payload.selected?.sequence;
  let selectedIndex = 0;
  timeline.forEach((entry, index) => {
    if (entry.sequence === selectedSequence) selectedIndex = index;
    const chip = make(
      "button",
      `tt-chip kind-${entry.kind || "lifecycle"}${entry.sequence === selectedSequence ? " active" : ""}`,
    );
    chip.type = "button";
    chip.dataset.ttSequence = String(entry.sequence);
    chip.append(
      make("span", "tt-chip-seq", `#${entry.index}`),
      make("span", "tt-chip-kind", entry.kind || "event"),
      make("span", "tt-chip-label", entry.label || entry.type || "event"),
    );
    root.append(chip);
  });
  if (slider) {
    slider.min = "0";
    slider.max = String(Math.max(0, timeline.length - 1));
    slider.value = String(selectedIndex);
  }
  updateTimeTravelPosition(selectedIndex);
  const stateView = payload.state || {};
  const stateRoot = $("tt-state");
  stateRoot.className = "kv";
  stateRoot.replaceChildren();
  const checkpoints = stateView.checkpoints || {};
  for (const [label, value] of [
    ["Run status", stateView.run_status || "idle"],
    ["Turn", stateView.turn_id || "—"],
    ["Step", stateView.step],
    ["History", `${stateView.history_size ?? 0} messages · ${shortId(stateView.history_digest, 12)}`],
    ["Active tools", Object.keys(stateView.active_tools || {}).length],
    ["Completed tools", (stateView.completed_tools || []).length],
    ["Pending approvals", Object.keys(stateView.pending_approvals || {}).length],
    ["Decisions", (stateView.decisions || []).length],
    ["Memory ops", (stateView.memory_ops || []).length],
    ["Compactions", (stateView.compactions || []).length],
    ["Files touched", (stateView.files_touched || []).join(", ") || "—"],
    ["Checkpoints", `files ${(checkpoints.file_groups || []).length} · context ${(checkpoints.context_checkpoints || []).length} · bundles ${(checkpoints.state_bundles || []).length}`],
    ["State digest", shortId(stateView.state_digest, 16)],
  ]) {
    stateRoot.append(make("span", "key", label), make("span", "value", String(value ?? "—")));
  }
  const historyRoot = $("tt-history");
  historyRoot.className = "mini-events";
  historyRoot.replaceChildren();
  for (const item of stateView.history_tail || []) {
    historyRoot.append(make(
      "div", "mini-event",
      `[${item.role}] ${item.preview || ""}${item.tool_calls?.length ? ` · tools ${item.tool_calls.join(", ")}` : ""}`,
    ));
  }
  renderTimeTravelWorkspace(checkpoints.workspace || payload.workspace || {});
  renderTimeTravelReplay(state.timeTravelReplay);
  renderTimeTravelFork(state.timeTravelFork);
}

function renderTimeTravelWorkspace(workspace) {
  const root = $("tt-workspace");
  if (!root) return;
  root.className = "kv";
  root.replaceChildren();
  state.workspaceSnapshotId = String(workspace.snapshot_id || "");
  if (!workspace.snapshot_id) {
    root.className = "kv empty";
    root.textContent = "该检查点没有 workspace 文件快照";
    return;
  }
  for (const [label, value] of [
    ["Snapshot", workspace.snapshot_id],
    ["Event / phase", `${workspace.event || "—"} / ${workspace.phase || "—"}`],
    ["Files", `${workspace.file_count ?? 0} tracked · ${workspace.changed_count ?? 0} changed`],
    ["Changed", (workspace.changed_files || []).join(", ") || "—"],
    ["Coverage", workspace.coverage || "full"],
    ["Skipped", workspace.skipped_count ?? 0],
  ]) {
    root.append(make("span", "key", label), make("span", "value", String(value ?? "—")));
  }
}

async function previewWorkspaceRestore() {
  if (!state.currentRunId || !state.workspaceSnapshotId) return;
  try {
    const preview = await fetchJSON(
      `/api/v1/runs/${encodeURIComponent(state.currentRunId)}/time-travel?workspace_snapshot=${encodeURIComponent(state.workspaceSnapshotId)}&preview=1`,
    );
    state.workspacePreview = preview;
    const box = $("tt-ws-diff");
    const status = $("tt-ws-status");
    if (status) {
      status.textContent = `restore ${(preview.restore_files || []).length} · conflicts ${(preview.conflicts || []).length} · extras ${(preview.extras || []).length}`;
    }
    if (!box) return;
    const parts = [];
    for (const [path, diff] of Object.entries(preview.diffs || {})) {
      parts.push(`--- ${path} (${diff.status || (diff.binary ? "binary" : "diff")})`);
      if (diff.preview) parts.push(diff.preview);
      if (diff.error) parts.push(diff.error);
    }
    box.textContent = parts.join("\n") || "工作区与该检查点一致";
    box.classList.remove("hidden");
  } catch (error) {
    showError(`Workspace preview 失败：${error.message}`);
  }
}

async function restoreWorkspaceSnapshot() {
  if (!state.currentRunId || !state.workspaceSnapshotId) return;
  const mode = $("tt-restore-mode")?.value || "abort";
  const force = Boolean($("tt-restore-force")?.checked);
  try {
    const result = await fetchJSON(
      `/api/v1/runs/${encodeURIComponent(state.currentRunId)}/time-travel/workspace-restore`,
      { method: "POST", body: JSON.stringify({ snapshot_id: state.workspaceSnapshotId, mode, force }) },
    );
    const status = $("tt-ws-status");
    if (status) {
      status.textContent = `${result.status} · restored ${(result.restored || []).length} · skipped ${(result.skipped_conflicts || []).length}`;
    }
    if (result.status === "conflict_requires_force" || result.status === "aborted") {
      showError("存在冲突：先 Preview diff，再选择 keep_current / merge / apply + force");
    }
    await loadTimeTravel(state.timeTravelSequence);
  } catch (error) {
    showError(`Workspace restore 失败：${error.message}`);
  }
}

function renderTimeTravelReplay(result) {
  const root = $("tt-replay-result");
  if (!root || !result) return;
  root.className = "kv";
  root.replaceChildren();
  for (const [label, value] of [
    ["Deterministic", result.deterministic ? "yes ✓" : "no"],
    ["Verified steps", `${result.verified_steps ?? 0}/${result.checked_steps ?? 0}`],
    ["Mismatches", (result.mismatches || []).length],
    ["Mode", result.replay_policy?.mode || "recorded_facts_only"],
    ["Side effects", (result.side_effects || []).map((item) => `${item.tool_name || "tool"}:${item.action}`).join(", ") || "none"],
  ]) {
    root.append(make("span", "key", label), make("span", "value", String(value)));
  }
}

function renderTimeTravelFork(plan) {
  const root = $("tt-fork-plan");
  const status = $("tt-fork-status");
  if (!root || !plan) return;
  root.className = "mini-events";
  root.replaceChildren();
  const safety = plan.safety || {};
  if (status) {
    status.textContent = safety.safe_to_autorun
      ? `计划 ${plan.fork_id} · 可安全重跑`
      : `计划 ${plan.fork_id} · 需对账/确认（CLI 可 --force）`;
  }
  root.append(make("div", "mini-event",
    `mutation: ${plan.mutation?.type || "none"} · target ${plan.target?.label || "—"}`));
  for (const step of plan.replay_plan || []) {
    root.append(make(
      "div", "mini-event",
      `${step.kind} seq=${step.sequence} · ${step.action} · ${step.tool_name || step.model || step.type || ""}${step.reason ? ` (${step.reason})` : ""}`,
    ));
  }
  if (plan.artifact_path) {
    root.append(make("div", "mini-event", `artifact: ${shortId(plan.artifact_path, 48)}`));
  }
  const isolated = plan.isolated_workspace || {};
  if (isolated.target) {
    root.append(make("div", "mini-event", `isolated workspace: ${isolated.target} (${isolated.file_count || 0} files)`));
  }
  root.append(make("div", "mini-event",
    "执行：在交互终端运行 /timeline fork 或在 CLI 粘贴同样的 --edit 参数即可切换分叉并重跑。"));
}

async function replayTimeTravel() {
  if (!state.currentRunId) return;
  try {
    const result = await fetchJSON(
      `/api/v1/runs/${encodeURIComponent(state.currentRunId)}/time-travel/replay`,
      { method: "POST", body: JSON.stringify({ sequence: state.timeTravelSequence }) },
    );
    state.timeTravelReplay = result;
    renderTimeTravelReplay(result);
  } catch (error) {
    showError(`Time Travel replay 失败：${error.message}`);
  }
}

async function forkTimeTravel() {
  if (!state.currentRunId) return;
  const edit = $("tt-edit")?.value || "";
  const instruction = $("tt-instruction")?.value || "";
  if (!edit.trim() && !instruction.trim()) {
    showError("Fork 需要填写修改输入或新指令");
    return;
  }
  try {
    const result = await fetchJSON(
      `/api/v1/runs/${encodeURIComponent(state.currentRunId)}/time-travel/fork`,
      {
        method: "POST",
        body: JSON.stringify({
          sequence: state.timeTravelSequence,
          edit,
          instruction,
        }),
      },
    );
    state.timeTravelFork = result;
    renderTimeTravelFork(result);
  } catch (error) {
    showError(`Time Travel fork 失败：${error.message}`);
  }
}

function toggleTimeTravelPlayback() {
  if (state.timeTravelTimer) {
    stopTimeTravelPlayback();
    return;
  }
  const timeline = state.timeTravel?.timeline || [];
  if (!timeline.length) return;
  let index = timeline.findIndex((item) => item.sequence === state.timeTravelSequence);
  if (index < 0) index = 0;
  const button = $("tt-play");
  if (button) button.textContent = "⏸ 暂停";
  const slider = $("tt-slider");
  state.timeTravelTimer = setInterval(() => {
    index += 1;
    if (index >= timeline.length) {
      stopTimeTravelPlayback();
      return;
    }
    if (slider) slider.value = String(index);
    updateTimeTravelPosition(index);
    loadTimeTravel(timeline[index].sequence, true);
  }, 900);
}

function renderDiagnosis(report) {
  const root = $("fc-diagnosis");
  const detail = $("fc-diagnosis-detail");
  if (!root || !detail) return;
  root.className = "kv";
  root.replaceChildren();
  detail.className = "mini-events";
  detail.replaceChildren();
  const critical = report.critical || {};
  for (const [label, value] of [
    ["Critical", critical.mode ? `${critical.mode} · seq ${critical.sequence}` : "none"],
    ["Failure class", critical.failure_class || "—"],
    ["Method", critical.method || "—"],
    ["Confidence", critical.confidence ?? "—"],
    ["Constraints", `${(report.constraint_checks || []).length} checks · ${(report.constraint_checks || []).filter((c) => c.verdict !== "passed").length} issues`],
    ["Root candidates", (report.root_cause_candidates || []).length],
    ["Rerun mode", report.rerun_plan?.default_mode || "plan_only"],
    ["Approval", report.rerun_plan?.approval_required ? "required" : "no"],
    ["View", report.view?.schema_version || "diagnosis-v1"],
  ]) {
    root.append(make("span", "key", label), make("span", "value", String(value ?? "—")));
  }
  for (const check of report.constraint_checks || []) {
    if (check.verdict === "passed") continue;
    detail.append(make("div", "mini-event",
      `constraint ${check.constraint_id} · ${check.verdict} · seq ${check.sequence} · ${check.detail || ""}`));
  }
  for (const candidate of report.root_cause_candidates || []) {
    detail.append(make("div", "mini-event",
      `candidate seq ${candidate.sequence} · ${candidate.mode} · ${candidate.failure_class} · ${candidate.suggestion || ""}`));
  }
  const rerun = report.rerun_plan || {};
  if (rerun.target_sequence != null) {
    detail.append(make("div", "mini-event",
      `rerun: mode ${rerun.default_mode} · target seq ${rerun.target_sequence} · isolated=${rerun.requires_isolated_workspace ? "yes" : "no"} · side-effect review=${rerun.side_effect_review_required ? "yes" : "no"}`));
  }
  const select = $("fc-candidate-run");
  if (select) {
    const previous = select.value;
    select.replaceChildren();
    select.append(make("option", "", "选择候选 Run"));
    for (const run of state.runs || []) {
      if (!run.run_id || run.run_id === state.currentRunId) continue;
      const option = make("option", "", shortId(run.run_id, 20));
      option.value = run.run_id;
      select.append(option);
    }
    if (previous) select.value = previous;
  }
  renderRepairValidation(state.repairPlan, state.repairValidation);
}

function renderRepairValidation(plan, validation) {
  const root = $("fc-validation");
  if (!root) return;
  root.className = "mini-events";
  root.replaceChildren();
  if (plan) {
    root.append(make("div", "mini-event",
      `repair plan ${plan.fix_id} · target seq ${plan.target?.sequence ?? "?"} · mode ${plan.default_mode} · approval=${plan.approval_required ? "required" : "no"} · side-effect review=${plan.side_effect_review_required ? "yes" : "no"}`));
  }
  if (validation) {
    root.append(make("div", "mini-event",
      `validation ${validation.validation_status} · fix_validated=${validation.fix_validated} · ${validation.reason || ""}`));
    for (const [key, value] of Object.entries(validation.deltas || {})) {
      root.append(make("div", "mini-event", `delta ${key}: ${value}`));
    }
    for (const error of validation.errors || []) {
      root.append(make("div", "mini-event fc-failure", `validation error: ${error}`));
    }
  }
}

async function runJudge() {
  if (!state.currentRunId) return;
  const root = $("fc-judge");
  if (root) {
    root.className = "mini-events";
    root.textContent = "Run Judge 中…";
  }
  try {
    const result = await fetchJSON(
      `/api/v1/runs/${encodeURIComponent(state.currentRunId)}/failure-diagnosis`,
      { method: "POST", body: JSON.stringify({ action: "judge", force: false }) },
    );
    state.judgeReport = result;
    renderJudge(result);
  } catch (error) {
    if (root) {
      root.className = "mini-events";
      root.textContent = `Judge 不可用：${error.message}`;
    }
  }
}

async function runParallelJudge() {
  if (!state.currentRunId) return;
  const root = $("fc-judge-consensus");
  if (root) {
    root.className = "mini-events";
    root.textContent = "并行多 Judge 聚合中…";
  }
  try {
    const result = await fetchJSON(
      `/api/v1/runs/${encodeURIComponent(state.currentRunId)}/failure-diagnosis`,
      { method: "POST", body: JSON.stringify({ action: "parallel_judge", timeout_seconds: 5 }) },
    );
    renderJudgeConsensus(result);
  } catch (error) {
    if (root) {
      root.className = "mini-events";
      root.textContent = `多 Judge 聚合不可用：${error.message}`;
    }
  }
}

function renderJudgeConsensus(report) {
  const root = $("fc-judge-consensus");
  if (!root || !report) return;
  root.className = "mini-events";
  root.replaceChildren();
  const parallel = report.parallel || {};
  root.append(make("div", "mini-event",
    `Multi-Judge ${report.schema || ""} · providers ${parallel.provider_count ?? report.provider_count ?? 0} · succeeded ${parallel.succeeded ?? 0} · failed ${parallel.failed ?? 0} · timed_out ${parallel.timed_out ?? 0} · degraded=${report.degraded ? "yes" : "no"} · unanimous=${report.unanimous ? "yes" : "no"} · authoritative=false`));
  for (const row of parallel.results || []) {
    root.append(make("div", row.succeeded ? "mini-event" : "mini-event fc-failure",
      `provider ${row.provider} · ok=${row.succeeded} · timed_out=${row.timed_out} · ${row.elapsed_ms ?? 0}ms${row.error ? ` · ${row.error}` : ""}`));
  }
  for (const item of report.consensus_findings || []) {
    root.append(make("div", "mini-event",
      `consensus seq ${item.sequence} · ${item.mode} · agreement ${item.agreement} · avg conf ${item.avg_confidence} · ${(item.providers || []).join(", ")}`));
  }
  for (const item of report.disputed_findings || []) {
    root.append(make("div", "mini-event",
      `disputed seq ${item.sequence} · ${item.mode} · agreement ${item.agreement} · ${(item.providers || []).join(", ")}`));
  }
  for (const item of report.ranked_root_causes || []) {
    root.append(make("div", "mini-event",
      `ranked seq ${item.sequence} · ${item.mode} · agreement ${item.agreement ?? 0} · ${item.reason || ""}`));
  }
}

function renderJudge(report) {
  const root = $("fc-judge");
  if (!root || !report) return;
  root.className = "mini-events";
  root.replaceChildren();
  root.append(make("div", "mini-event",
    `Judge ${report.provider || "rubric"} · cached=${report.cached ? "yes" : "no"} · authoritative=false · budget ${report.budget?.used ?? 0}/${report.budget?.max ?? 0}`));
  for (const finding of report.findings || []) {
    root.append(make("div", "mini-event",
      `finding seq ${finding.sequence} · ${finding.mode} · conf ${finding.confidence} · ${finding.rationale || ""}`));
  }
  for (const ranked of report.ranked_root_causes || []) {
    root.append(make("div", "mini-event",
      `ranked root cause seq ${ranked.sequence} · ${ranked.mode} · ${ranked.reason || ""}`));
  }
  for (const rejected of report.rejected_findings || []) {
    root.append(make("div", "mini-event fc-failure",
      `rejected judge finding: ${rejected.mode || "?"} · ${rejected.reason || "invalid"}`));
  }
  const rows = document.querySelectorAll("#fc-diagnosis-detail .mini-event");
  rows.forEach((row) => row.classList.remove("judge-finding"));
  for (const finding of report.findings || []) {
    const needle = finding.sequence != null ? `seq ${finding.sequence}` : "";
    if (!needle) continue;
    rows.forEach((row) => {
      if (row.textContent.includes(needle)) row.classList.add("judge-finding");
    });
  }
}

async function planRepair() {
  if (!state.currentRunId) return;
  try {
    const result = await fetchJSON(
      `/api/v1/runs/${encodeURIComponent(state.currentRunId)}/failure-diagnosis`,
      { method: "POST", body: JSON.stringify({ action: "plan_repair" }) },
    );
    state.repairPlan = result;
    const status = $("fc-validation-status");
    if (status) status.textContent = `计划 ${result.fix_id || ""} 已生成（plan_only）`;
    renderRepairValidation(result, state.repairValidation);
  } catch (error) {
    showError(`修复计划生成失败：${error.message}`);
  }
}

async function validateRepair() {
  if (!state.currentRunId) return;
  const select = $("fc-candidate-run");
  const candidateRunId = select?.value || "";
  if (!candidateRunId) {
    showError("请选择候选修复 Run");
    return;
  }
  const status = $("fc-validation-status");
  try {
    const result = await fetchJSON(
      `/api/v1/runs/${encodeURIComponent(state.currentRunId)}/failure-diagnosis`,
      {
        method: "POST",
        body: JSON.stringify({
          action: "validate_repair",
          candidate_run_id: candidateRunId,
        }),
      },
    );
    state.repairValidation = result;
    if (status) {
      status.textContent = `${result.validation_status} · fix_validated=${result.fix_validated}`;
    }
    renderRepairValidation(state.repairPlan, result);
  } catch (error) {
    showError(`修复验证失败：${error.message}`);
  }
}

async function exportRegressionCase() {
  if (!state.currentRunId) return;
  const status = $("fc-regression-status");
  try {
    const result = await fetchJSON(
      `/api/v1/runs/${encodeURIComponent(state.currentRunId)}/failure-diagnosis`,
      { method: "POST", body: JSON.stringify({}) },
    );
    if (status) status.textContent = `已导出 ${result.case_id || "case"}`;
  } catch (error) {
    if (status) status.textContent = "导出失败";
    showError(`回归包导出失败：${error.message}`);
  }
}

function renderTraceAnalysis(report) {
  const root = $("fc-trace-analysis");
  const detail = $("fc-trace-detail");
  if (!root || !detail) return;
  root.className = "kv";
  root.replaceChildren();
  detail.className = "mini-events";
  detail.replaceChildren();
  if (!report || !report.checks) {
    root.className = "kv empty";
    root.textContent = report?.error || "暂无 Trace 级分析";
    return;
  }
  for (const [label, value] of [
    ["Verdict", `${report.verdict || "unknown"} / ${report.coverage || "—"}`],
    ["Actual path", (report.actual_path || []).join(" → ") || "—"],
    ["Expected path", (report.expected_path || []).join(" → ") || "not set"],
    ["Events", report.event_count ?? 0],
    ["Schema", report.view?.schema_version || "trace-analysis-v1"],
  ]) {
    root.append(make("span", "key", label), make("span", "value", String(value ?? "—")));
  }
  for (const [name, check] of Object.entries(report.checks || {})) {
    detail.append(make("div", `mini-event${check.verdict === "fail" ? " fc-failure" : ""}`,
      `${name}: ${check.verdict}/${check.coverage}${check.detail ? ` · ${check.detail}` : ""}`));
  }
}

function renderSpanAnalysis(report) {
  const root = $("fc-span-analysis");
  const detail = $("fc-span-detail");
  if (!root || !detail) return;
  root.className = "kv";
  root.replaceChildren();
  detail.className = "mini-events";
  detail.replaceChildren();
  if (!report || !report.summary) {
    root.className = "kv empty";
    root.textContent = report?.error || "暂无 Span 级分析";
    return;
  }
  for (const kind of ["LLM", "TOOL", "RETRIEVAL"]) {
    const s = report.summary[kind] || {};
    root.append(
      make("span", "key", kind),
      make("span", "value", `total ${s.total ?? 0} · pass ${s.pass ?? 0} · warn ${s.warn ?? 0} · fail ${s.fail ?? 0} · unknown ${s.unknown ?? 0}`),
    );
  }
  const spans = report.spans || [];
  if (!spans.length) {
    detail.textContent = "暂无 LLM / Tool / Retrieval Span";
    return;
  }
  for (const span of spans.slice(0, 40)) {
    const checks = Object.entries(span.checks || {})
      .map(([name, data]) => `${name}=${data.verdict}(${data.coverage})`)
      .join(" · ");
    detail.append(make("div", `mini-event${span.verdict === "fail" ? " fc-failure" : ""}`,
      `${span.kind} · ${span.name || span.span_id} · ${span.verdict}/${span.coverage} · ${checks}`));
  }
}

function renderSessionDiagnosis(report) {
  const root = $("fc-session-diagnosis");
  const detail = $("fc-session-detail");
  if (!root || !detail || !report) return;
  root.className = "kv";
  root.replaceChildren();
  detail.className = "mini-events";
  detail.replaceChildren();
  const crit = report.session_critical || {};
  for (const [label, value] of [
    ["Session", report.session_id || "—"],
    ["Runs", `${report.run_count ?? 0} · failed ${report.failed_run_count ?? 0} · succeeded ${report.succeeded_run_count ?? 0}`],
    ["Session critical", crit.mode ? `${crit.run_id || "?"} · seq ${crit.sequence} · ${crit.mode}` : "none"],
    ["Trace-level runs", (report.runs || []).length],
    ["Recurring patterns", (report.recurring_patterns || []).filter((p) => p.recurring).length],
    ["Schema", report.view?.schema_version || "session-diagnosis-v1"],
  ]) {
    root.append(make("span", "key", label), make("span", "value", String(value ?? "—")));
  }
  for (const run of report.runs || []) {
    const m = run.metrics || {};
    const c = run.critical || {};
    detail.append(make("div", "mini-event",
      `run ${shortId(run.run_id, 16)} · succeeded=${m.run_succeeded} · acceptance=${m.acceptance_passed} · issues=${(m.constraint_violations ?? 0) + (m.error_events ?? 0)} · critical=${c.mode || "none"}${c.sequence != null ? ` @${c.sequence}` : ""}`));
  }
  for (const [name, check] of Object.entries(report.checks || {})) {
    detail.append(make("div", `mini-event${check.verdict === "fail" ? " fc-failure" : ""}`,
      `${name}: ${check.verdict}/${check.coverage}${check.detail ? ` · ${check.detail}` : ""}`));
  }
  for (const pattern of report.recurring_patterns || []) {
    detail.append(make("div", `mini-event${pattern.recurring ? " fc-failure" : ""}`,
      `pattern ${pattern.mode} · count ${pattern.count} · ${pattern.failure_class}${pattern.recurring ? " · recurring" : ""}`));
  }
}

function renderNarrative(narrative) {
  const root = $("fc-narrative");
  if (!root) return;
  root.className = "mini-events";
  root.replaceChildren();
  const inc = narrative.incremental || {};
  root.append(make("div", "mini-event",
    `cursor ${inc.cursor ?? 0} · returned ${inc.returned ?? 0}/${inc.total_available ?? 0} · has_more ${inc.has_more ? "yes" : "no"} · view ${narrative.view?.schema_version || "narrative-v1"}`));
  for (const node of narrative.nodes || []) {
    root.append(make("div", "mini-event",
      `seq ${node.sequence} · ${node.phase} · ${node.kind} · ${node.title || node.name} · ${node.status}`));
  }
}

async function generateDerivedSummary() {
  if (!state.currentRunId) return;
  const button = $("fc-summary-generate");
  const meta = $("fc-summary-meta");
  const box = $("fc-summary-output");
  if (button) button.disabled = true;
  try {
    const result = await fetchJSON(
      `/api/v1/runs/${encodeURIComponent(state.currentRunId)}/summary`,
      { method: "POST", body: JSON.stringify({ force: false }) },
    );
    state.derivedSummary = result;
    if (box) {
      box.textContent = result.summary || "";
      box.classList.remove("hidden");
    }
    if (meta) {
      meta.textContent = `${result.provider || "provider"} · ${result.cached ? "cached" : "generated"} · non-authoritative · budget ${result.budget?.used ?? 0}/${result.budget?.max ?? 0}`;
    }
  } catch (error) {
    if (box) {
      box.textContent = `摘要不可用：${error.message}`;
      box.classList.remove("hidden");
    }
    if (meta) meta.textContent = "summary unavailable";
  } finally {
    if (button) button.disabled = false;
  }
}

async function loadFailureContext() {
  if (!state.currentRunId) return;
  try {
    const run = encodeURIComponent(state.currentRunId);
    const [failure, decisions, tools, narrative, diagnosis, sessionDiagnosis, spanAnalysis, traceAnalysis] = await Promise.all([
      fetchJSON(`/api/v1/runs/${run}/failure-context?before=40&after=20`),
      fetchJSON(`/api/v1/runs/${run}/decision-chain`),
      fetchJSON(`/api/v1/runs/${run}/tool-chain`),
      fetchJSON(`/api/v1/runs/${run}/narrative?after_sequence=0&limit=120`),
      fetchJSON(`/api/v1/runs/${run}/failure-diagnosis`),
      fetchJSON(`/api/v1/runs/${run}/failure-diagnosis?scope=session`),
      fetchJSON(`/api/v1/runs/${run}/span-analysis`),
      fetchJSON(`/api/v1/runs/${run}/trace-analysis`),
    ]);
    state.failureContext = failure;
    state.decisionChain = decisions;
    state.toolChain = tools;
    state.narrative = narrative;
    state.diagnosis = diagnosis;
    state.sessionDiagnosis = sessionDiagnosis;
    state.spanAnalysis = spanAnalysis;
    state.traceAnalysis = traceAnalysis;
    renderFailureContext(failure, decisions, tools);
    renderNarrative(narrative);
    renderDiagnosis(diagnosis);
    renderSessionDiagnosis(sessionDiagnosis);
    renderSpanAnalysis(spanAnalysis);
    renderTraceAnalysis(traceAnalysis);
  } catch (error) {
    showError(`Failure Context 加载失败：${error.message}`);
  }
}

function renderFailureContext(failure, decisions, tools) {
  const meta = $("fc-meta");
  if (meta) {
    meta.textContent = `failure ${failure.found ? "found" : "none"} · window ${failure.window?.event_count || 0}/${failure.window?.total_events || 0} · view ${failure.view?.view_kind || "lossy"}`;
  }
  const summary = $("fc-summary");
  summary.className = "kv";
  summary.replaceChildren();
  const fail = failure.failure || {};
  for (const [label, value] of [
    ["Found", failure.found ? "yes" : "no"],
    ["First failure", fail.name ? `${fail.name} · seq ${fail.sequence} · ${fail.kind}` : "—"],
    ["Failure count", fail.failure_count ?? 0],
    ["Causal spans", (failure.causal_chain || []).length],
    ["Window", `${failure.window?.start_sequence ?? 0} → ${failure.window?.end_sequence ?? 0} (truncated ${failure.window?.truncated ? "yes" : "no"})`],
    ["Decisions", decisions.count ?? 0],
    ["Tools", tools.count ?? 0],
    ["Schema", failure.view?.schema_version || "—"],
  ]) {
    summary.append(make("span", "key", label), make("span", "value", String(value ?? "—")));
  }
  const chain = $("fc-chain");
  chain.className = "mini-events";
  chain.replaceChildren();
  for (const item of failure.causal_chain || []) {
    chain.append(make("div", "mini-event",
      `${shortId(item.span_id, 16)} · ${(item.names || []).join(" / ")} · seq ${item.first_sequence}-${item.last_sequence} · ${item.event_count} events`));
  }
  if (!(failure.causal_chain || []).length) chain.append(make("div", "mini-event", "无失败传播链"));

  const events = $("fc-events");
  events.className = "mini-events";
  events.replaceChildren();
  for (const event of (failure.events || []).slice(-60)) {
    const payload = event.payload || {};
    const detail = Object.entries(payload).slice(0, 4)
      .map(([key, value]) => `${key}=${typeof value === "object" ? JSON.stringify(value) : value}`).join(" · ");
    events.append(make("div", `mini-event${event.is_failure ? " fc-failure" : ""}`,
      `seq ${event.sequence} · ${event.kind}/${event.name}${detail ? ` · ${detail}` : ""}`));
  }

  const decRoot = $("fc-decisions");
  decRoot.className = "mini-events";
  decRoot.replaceChildren();
  for (const item of decisions.decisions || []) {
    decRoot.append(make("div", "mini-event",
      `seq ${item.sequence} · ${item.kind}: ${item.chosen || "—"}${item.reason ? ` · ${item.reason}` : ""}${item.candidates?.length ? ` · candidates ${item.candidates.join(",")}` : ""}`));
  }
  if (!(decisions.decisions || []).length) decRoot.append(make("div", "mini-event", "暂无决策事件"));

  const toolRoot = $("fc-tools");
  toolRoot.className = "mini-events";
  toolRoot.replaceChildren();
  for (const tool of tools.tools || []) {
    toolRoot.append(make("div", "mini-event",
      `${tool.tool_name || tool.tool_call_id} · ${tool.status} · seq ${tool.started_sequence}${tool.completed_sequence ? `→${tool.completed_sequence}` : ""} · latency ${tool.latency_ms == null ? "?" : formatDuration(tool.latency_ms)}${tool.side_effect_observed ? " · side-effect" : ""}`));
  }
  if (!(tools.tools || []).length) toolRoot.append(make("div", "mini-event", "暂无工具调用"));
}

async function init() {
  bindUI();
  await checkServer();
  await Promise.all([loadRuns(), loadExperiments()]);
  applyLocationState(true);
  window.addEventListener("hashchange", () => { applyLocationState(); });
  window.setInterval(loadRuns, 5000);
  window.setInterval(checkServer, 15000);
  window.setInterval(() => {
    if ($("panel-slo")?.classList.contains("active")) {
      loadSLO();
      loadLLMLatency();
      loadReliability();
      loadTokenBudget();
      loadErrorRates();
      loadRetryRates();
      loadLoopDepth();
      loadCircuitBreakers();
    }
    if ($("panel-logs")?.classList.contains("active")) loadLogs();
    if ($("panel-memory-operations")?.classList.contains("active")) loadMemoryOperations();
    if ($("panel-business-flows")?.classList.contains("active")) loadBusinessFlows();
    if ($("panel-time-travel")?.classList.contains("active")) loadTimeTravel(state.timeTravelSequence, true);
  }, 15000);
}

init().catch((error) => showError(error.message));
