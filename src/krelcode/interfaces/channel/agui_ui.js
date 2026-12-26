"use strict";

const state = {
  threadId: localStorage.getItem("krelcode.agui.thread") || "web-thread",
  cursor: Number(localStorage.getItem("krelcode.agui.cursor") || 0),
  activeTaskId: localStorage.getItem("krelcode.agui.task") || "",
  recoveryMode: localStorage.getItem("krelcode.agui.recovery") || "auto",
  token: new URLSearchParams(location.search).get("token") || "",
  surfaces: new Map(),
  activeAssistant: null,
};

const $ = (id) => document.getElementById(id);

function make(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function authHeaders() {
  return state.token ? { Authorization: `Bearer ${state.token}` } : {};
}

function setConnection(text, kind = "") {
  const node = $("connection");
  node.textContent = text;
  node.style.color = kind === "error" ? "var(--danger)" :
    kind === "ok" ? "var(--success)" : "var(--muted)";
}

function addEvent(kind, title, payload, className = "") {
  const item = make("article", `event ${className}`.trim());
  const head = make("div", "event-head");
  head.append(make("span", "", title), make("span", "", kind));
  item.append(head);
  if (payload !== undefined && payload !== null && payload !== "") {
    const body = make("pre");
    body.textContent = typeof payload === "string"
      ? payload : JSON.stringify(payload, null, 2);
    item.append(body);
  }
  $("timeline").append(item);
  $("timeline").scrollTop = $("timeline").scrollHeight;
  return item;
}

function assistantText(delta) {
  if (!state.activeAssistant) {
    state.activeAssistant = addEvent("assistant", "Assistant", "", "assistant");
  }
  let body = state.activeAssistant.querySelector("pre");
  if (!body) {
    body = make("pre");
    state.activeAssistant.append(body);
  }
  body.textContent += delta;
  $("timeline").scrollTop = $("timeline").scrollHeight;
}

async function startRun() {
  const prompt = $("prompt").value.trim();
  if (!prompt) return;
  state.threadId = $("thread-id").value.trim() || "web-thread";
  state.recoveryMode = $("recovery-mode").value;
  localStorage.setItem("krelcode.agui.thread", state.threadId);
  localStorage.setItem("krelcode.agui.recovery", state.recoveryMode);
  state.activeAssistant = null;
  const runId = crypto.randomUUID ? crypto.randomUUID() : `run-${Date.now()}`;
  setConnection("running", "ok");
  addEvent("RUN_STARTED", "Run started", { runId, threadId: state.threadId });
  await requestRun({
    threadId: state.threadId,
    runId,
    messages: [{ id: `msg-${Date.now()}`, role: "user", content: prompt }],
    state: {
      afterSequence: state.cursor,
      ...(state.activeTaskId ? { taskId: state.activeTaskId } : {}),
      resumeMode: state.recoveryMode,
    },
    tools: [],
    context: [],
    forwardedProps: {
      userId: localStorage.getItem("krelcode.agui.user") || "web-user",
      tenantId: "local",
      afterSequence: state.cursor,
      ...(state.activeTaskId ? { taskId: state.activeTaskId } : {}),
      resumeMode: state.recoveryMode,
    },
  });
}

async function resumeRun() {
  if (!state.activeTaskId) return;
  const runId = crypto.randomUUID ? crypto.randomUUID() : `run-${Date.now()}`;
  setConnection("resuming", "ok");
  await requestRun({
    threadId: state.threadId,
    runId,
    messages: [],
    state: {
      afterSequence: state.cursor,
      taskId: state.activeTaskId,
      resumeMode: state.recoveryMode,
    },
    tools: [],
    context: [],
    forwardedProps: {
      userId: localStorage.getItem("krelcode.agui.user") || "web-user",
      tenantId: "local",
      afterSequence: state.cursor,
      taskId: state.activeTaskId,
      resumeMode: state.recoveryMode,
    },
  });
}

async function sendControl(action) {
  if (!state.activeTaskId) return;
  const requestId = crypto.randomUUID ?
    `control-${crypto.randomUUID()}` : `control-${Date.now()}`;
  try {
    const response = await fetch("/agui/control", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...authHeaders(),
      },
      body: JSON.stringify({
        threadId: state.threadId,
        taskId: state.activeTaskId,
        action,
        requestId,
        userId: localStorage.getItem("krelcode.agui.user") || "web-user",
      }),
    });
    const body = await response.json().catch(() => ({}));
    addEvent("CONTROL_RECEIPT", action, body);
    if (!response.ok) throw new Error(body.error || `HTTP ${response.status}`);
  } catch (error) {
    addEvent("CONTROL_ERROR", action, String(error), "error");
  }
}

async function requestRun(input) {
  try {
    const response = await fetch("/agui", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...authHeaders(),
      },
      body: JSON.stringify(input),
    });
    if (!response.ok) {
      throw new Error((await response.json().catch(() => ({}))).error ||
        `HTTP ${response.status}`);
    }
    await consumeSSE(response);
  } catch (error) {
    setConnection("error", "error");
    addEvent("CLIENT_ERROR", "Connection failed", String(error), "error");
  }
}

async function consumeSSE(response) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let boundary = buffer.indexOf("\n\n");
    while (boundary >= 0) {
      const block = buffer.slice(0, boundary);
      buffer = buffer.slice(boundary + 2);
      handleSSEBlock(block);
      boundary = buffer.indexOf("\n\n");
    }
  }
}

function handleSSEBlock(block) {
  const data = block.split("\n")
    .filter((line) => line.startsWith("data:"))
    .map((line) => line.slice(5).trim())
    .join("\n");
  if (!data) return;
  let event;
  try {
    event = JSON.parse(data);
  } catch {
    return;
  }
  if (event.cursor) {
    const sequence = Number(String(event.cursor).split(":").pop());
    if (Number.isFinite(sequence) && sequence > state.cursor) {
      state.cursor = sequence;
      localStorage.setItem("krelcode.agui.cursor", String(state.cursor));
    }
  }
  handleAGUIEvent(event);
}

function handleAGUIEvent(event) {
  acknowledgeEvent(event);
  switch (event.type) {
    case "RUN_STARTED":
      if (event.taskId) {
        state.activeTaskId = event.taskId;
        localStorage.setItem("krelcode.agui.task", event.taskId);
      }
      updateControls();
      setConnection("running", "ok");
      break;
    case "TEXT_MESSAGE_START":
      state.activeAssistant = null;
      break;
    case "TEXT_MESSAGE_CONTENT":
      assistantText(String(event.delta || ""));
      break;
    case "TOOL_CALL_START":
      addEvent("TOOL_CALL_START", event.toolCallName || "tool",
        { toolCallId: event.toolCallId }, "tool");
      break;
    case "TOOL_CALL_ARGS":
      addEvent("TOOL_CALL_ARGS", "Arguments", event.delta, "tool");
      break;
    case "STATE_SNAPSHOT":
      addEvent("STATE_SNAPSHOT", "State", event.snapshot);
      break;
    case "CUSTOM":
      handleCustomEvent(event);
      break;
    case "RUN_FINISHED":
      clearActiveTask();
      setConnection(event.outcome || "finished", "ok");
      addEvent("RUN_FINISHED", "Run finished", event);
      break;
    case "RUN_ERROR":
      clearActiveTask();
      setConnection("error", "error");
      addEvent("RUN_ERROR", "Run failed", event.message || event, "error");
      break;
    default:
      addEvent(event.type || "EVENT", "Event", event);
  }
}

let ackTimer = null;
let pendingAck = null;

function acknowledgeEvent(event) {
  const taskId = event.taskId || state.activeTaskId;
  const cursor = Number(String(event.cursor || "").split(":").pop());
  if (!taskId || !Number.isFinite(cursor) || cursor <= 0) return;
  pendingAck = {
    threadId: state.threadId,
    taskId,
    cursor,
    eventId: event.eventId || "",
    userId: localStorage.getItem("krelcode.agui.user") || "web-user",
  };
  if (ackTimer) return;
  ackTimer = setTimeout(flushAck, 80);
}

async function flushAck() {
  ackTimer = null;
  const payload = pendingAck;
  pendingAck = null;
  if (!payload) return;
  try {
    await fetch("/agui/ack", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...authHeaders(),
      },
      body: JSON.stringify(payload),
    });
  } catch {
    // Server replay remains safe because events carry stable eventId values.
  }
}

function clearActiveTask() {
  state.activeTaskId = "";
  localStorage.removeItem("krelcode.agui.task");
  updateControls();
}

function updateControls() {
  const active = Boolean(state.activeTaskId);
  $("resume").disabled = !active;
  $("interrupt").disabled = !active;
  $("cancel").disabled = !active;
}

function handleCustomEvent(event) {
  if (event.name === "krelcode.a2ui") {
    applyA2UIMessages(event.value?.messages || []);
    return;
  }
  addEvent(event.name || "CUSTOM", "Custom", event.value);
}

function applyA2UIMessages(messages) {
  for (const message of messages) {
    if (message.createSurface) {
      const surfaceId = message.createSurface.surfaceId;
      state.surfaces.set(surfaceId, {
        surfaceId,
        catalogId: message.createSurface.catalogId,
        components: new Map(),
        data: {},
      });
    } else if (message.updateComponents) {
      const update = message.updateComponents;
      const surface = state.surfaces.get(update.surfaceId);
      if (!surface) continue;
      for (const component of update.components || []) {
        surface.components.set(component.id, component);
      }
      renderSurface(surface);
    } else if (message.updateDataModel) {
      const update = message.updateDataModel;
      const surface = state.surfaces.get(update.surfaceId);
      if (!surface) continue;
      surface.data = { ...surface.data, ...(update.value || {}) };
      renderSurface(surface);
    }
  }
}

function renderSurface(surface) {
  let host = document.getElementById(`surface-${surface.surfaceId}`);
  if (!host) {
    host = make("section", "surface");
    host.id = `surface-${surface.surfaceId}`;
    $("surfaces").prepend(host);
  }
  host.replaceChildren();
  const root = surface.components.get("root");
  if (!root) {
    host.append(make("div", "unsupported", "A2UI root 缺失"));
    return;
  }
  host.append(renderComponent(surface, root.id, new Set()));
}

function renderComponent(surface, componentId, visiting) {
  const component = surface.components.get(componentId);
  if (!component) return make("div", "unsupported", `未知组件 ${componentId}`);
  if (visiting.has(componentId)) {
    return make("div", "unsupported", `A2UI 循环引用 ${componentId}`);
  }
  const next = new Set(visiting);
  next.add(componentId);
  const childIds = component.children ||
    (component.child ? [component.child] : []);
  const children = () => childIds.map((id) =>
    renderComponent(surface, id, next));
  switch (component.component) {
    case "Text": {
      const node = make("div", "surface-text");
      node.textContent = String(component.text || "");
      node.dataset.variant = component.variant || "body";
      return node;
    }
    case "Card": {
      const node = make("article", `surface-card ${component.tone || ""}`.trim());
      if (component.title) node.append(make("h3", "", component.title));
      if (component.description) node.append(make("p", "", component.description));
      children().forEach((child) => node.append(child));
      return node;
    }
    case "Column": {
      const node = make("div", "surface-column");
      children().forEach((child) => node.append(child));
      return node;
    }
    case "Row": {
      const node = make("div", "surface-row");
      children().forEach((child) => node.append(child));
      return node;
    }
    case "List": {
      const node = make(component.ordered ? "ol" : "ul", "surface-list");
      children().forEach((child) => {
        const item = make("li");
        item.append(child);
        node.append(item);
      });
      return node;
    }
    case "Button": {
      const node = make("button", component.variant === "danger" ? "danger" :
        component.variant === "primary" ? "" : "secondary", component.text || "Action");
      node.type = "button";
      node.disabled = Boolean(component.disabled);
      node.addEventListener("click", () => submitA2UIAction(
        surface, componentId, component.action || {}));
      return node;
    }
    case "TextField": {
      const label = make("label", "field");
      label.append(make("span", "", component.label || component.name || "Input"));
      const input = component.multiline
        ? make("textarea") : make("input");
      if (input.tagName === "INPUT") input.type = component.secret ? "password" : "text";
      input.name = component.name || "";
      input.placeholder = component.placeholder || "";
      input.required = Boolean(component.required);
      input.value = component.value || "";
      input.addEventListener("input", () => {
        surface.data[input.name] = input.value;
      });
      label.append(input);
      return label;
    }
    case "ChoicePicker": {
      const label = make("label", "field");
      label.append(make("span", "", component.label || component.name || "Choose"));
      const select = make("select");
      select.name = component.name || "";
      select.required = Boolean(component.required);
      for (const option of component.options || []) {
        const item = make("option", "", String(option));
        item.value = String(option);
        select.append(item);
      }
      select.value = component.value || "";
      select.addEventListener("change", () => {
        surface.data[select.name] = select.value;
      });
      label.append(select);
      return label;
    }
    case "Divider":
      return make("hr", "surface-divider");
    case "Badge":
      return make("span", "surface-text badge", component.text || "");
    default:
      return make("div", "unsupported",
        `未受信组件 ${component.component || "unknown"}`);
  }
}

async function submitA2UIAction(surface, sourceComponentId, action) {
  const context = { ...(action.context || {}), ...surface.data };
  context.value = context.value || context.text || context.choice ||
    context.decision || "";
  try {
    const response = await fetch("/agui/action", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...authHeaders(),
      },
      body: JSON.stringify({
        version: "v0.9",
        threadId: state.threadId,
        userId: localStorage.getItem("krelcode.agui.user") || "web-user",
        tenantId: "local",
        action: {
          name: action.name || "submit",
          surfaceId: surface.surfaceId,
          sourceComponentId,
          timestamp: Date.now() / 1000,
          context,
        },
      }),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(body.error || `HTTP ${response.status}`);
    addEvent("A2UI_ACTION", "Action submitted", body);
  } catch (error) {
    addEvent("A2UI_ACTION_ERROR", "Action failed", String(error), "error");
  }
}

$("thread-id").value = state.threadId;
$("recovery-mode").value = state.recoveryMode;
$("send").addEventListener("click", startRun);
$("resume").addEventListener("click", resumeRun);
$("interrupt").addEventListener("click", () => sendControl("interrupt_action"));
$("cancel").addEventListener("click", () => sendControl("cancel"));
updateControls();
$("prompt").addEventListener("keydown", (event) => {
  if ((event.metaKey || event.ctrlKey) && event.key === "Enter") startRun();
});
$("clear").addEventListener("click", () => {
  $("timeline").replaceChildren();
  $("surfaces").replaceChildren();
  state.surfaces.clear();
  state.activeAssistant = null;
});
setConnection("idle");
