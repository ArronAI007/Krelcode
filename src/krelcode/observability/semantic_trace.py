"""Project Krelcode events into canonical Agent execution spans."""


from typing import Iterable, Mapping, Sequence

from ..contracts.agent_semantics import AgentSemanticKind, AgentSemanticStatus, AgentSemanticTrace
from ..contracts.trace import TraceLink
from .models import EventEnvelope
from .semantic_compaction import consume_compaction_event
from .semantic_state import (
    semantic_event_time as _event_time,
    semantic_status as _status,
    semantic_tool_status as _tool_status,
    tool_semantic_kind as _tool_semantic_kind,
)
from .semantic_subagent import consume_subagent_event
from .tool_diagnostics import infrastructure_boundary




def build_semantic_trace(
    events: Iterable[EventEnvelope],
) -> AgentSemanticTrace:
    ordered = tuple(sorted(events, key=lambda item: item.sequence))
    return _Builder(ordered).build()


from .semantic_trace_draft import _Draft

class _Builder:
    def __init__(self, events: Sequence[EventEnvelope]) -> None:
        self.events = events
        self.session_id = next(
            (item.session_id for item in events if item.session_id), "")
        seed = next((item.trace_id for item in events if item.trace_id), "")
        seed = seed or next((item.run_id for item in events if item.run_id), "")
        self.trace_id = seed
        self.run_id = next(
            (item.run_id for item in events if item.run_id), seed)
        self.drafts: list[_Draft] = []
        self.run: _Draft | None = None
        self.entry: _Draft | None = None
        self.main_agent: _Draft | None = None
        self.workflow: _Draft | None = None
        self.current_step: _Draft | None = None
        self.current_tool: _Draft | None = None
        self.tools: dict[str, _Draft] = {}
        self.actions: dict[str, str] = {}
        self.hitl: dict[str, _Draft] = {}
        self.subagents: dict[str, _Draft] = {}
        self.sub_steps: dict[str, _Draft] = {}
        self.sub_tools: dict[str, _Draft] = {}
        self.latest_llm: dict[str, _Draft] = {}
        self.terminal = ""
        # 语义 span 的 id 必须唯一且不等于父 id，否则 to_dict() 建树时会自环。
        self._used_span_ids: set[str] = set()

    def build(self) -> AgentSemanticTrace:
        if not self.events:
            return AgentSemanticTrace(
                trace_id=self.trace_id or "",
                session_id=self.session_id,
            )
        for event in self.events:
            self._consume(event)
        last = self.events[-1]
        end = _event_time(last)
        status = self._terminal_status()
        self._close_step(end, status if self.terminal else AgentSemanticStatus.UNKNOWN, last.event_id)
        for span in self.hitl.values():
            if not span.ended_at:
                span.close(
                    end,
                    AgentSemanticStatus.WAITING,
                    source_event_id=last.event_id,
                )
        for tool in self.tools.values():
            if not tool.ended_at:
                tool.close(
                    end,
                    AgentSemanticStatus.UNKNOWN,
                    source_event_id=last.event_id,
                )
        for agent in self.subagents.values():
            if not agent.ended_at:
                agent.close(
                    end,
                    AgentSemanticStatus.UNKNOWN,
                    source_event_id=last.event_id,
                )
        if self.main_agent is not None and not self.main_agent.ended_at:
            self.main_agent.close(
                end,
                status if self.terminal else AgentSemanticStatus.UNKNOWN,
                source_event_id=last.event_id,
            )
        if self.entry is not None and not self.entry.ended_at:
            self.entry.close(
                end,
                status if self.terminal else AgentSemanticStatus.UNKNOWN,
                source_event_id=last.event_id,
            )
        if self.run is not None and not self.run.ended_at:
            self.run.close(
                end,
                status if self.terminal else AgentSemanticStatus.UNKNOWN,
                source_event_id=last.event_id,
                output_summary=status.value if self.terminal else AgentSemanticStatus.UNKNOWN.value,
            )
        return AgentSemanticTrace(
            trace_id=self.trace_id,
            session_id=self.session_id,
            spans=tuple(item.freeze() for item in self.drafts),
        )

    def _consume(self, event: EventEnvelope) -> None:
        name = event.name
        at = _event_time(event)
        if name == "run_started":
            self._run_started(event, at)
        elif name == "step_started":
            self._step_started(event, at)
        elif name == "llm_attempt_completed":
            self._llm_attempt(event, at)
        elif name == "tool_call_started":
            self._tool_started(event, at)
        elif name == "action_state_changed":
            self._action_state(event)
        elif name == "tool_call_completed":
            self._tool_completed(event, at)
        elif name in {
            "approval_requested",
            "user_input_requested",
        }:
            self._hitl_started(event, at)
        elif name in {
            "approval_resolved",
            "user_input_resolved",
        }:
            self._hitl_resolved(event, at)
        elif name in {
            "security_decision_recorded",
            "hook_triggered",
            "middleware_evaluated",
            "permission_denied",
            "acceptance_evaluated",
        }:
            self._guardrail(event, at)
        elif name == "knowledge_loaded":
            self._retrieval(event, at)
        elif name.startswith("memory_"):
            self._memory(event, at)
        elif name == "context_compressed":
            consume_compaction_event(self, event, at)
        elif name == "context_microcompacted":
            self._instant(
                event,
                at,
                AgentSemanticKind.COMPACTION,
                event.name.replace("_", "."),
                AgentSemanticStatus.SUCCEEDED,
                extra_attributes=dict(event.payload),
            )
        elif name in {
            "interrupt_requested",
            "interrupt_acknowledged",
            "action_interrupted",
        }:
            self._interrupt(event, at)
        elif consume_subagent_event(self, event, at):
            pass
        elif name in {"run_finished", "run_failed", "run_cancelled"}:
            self._run_ended(event, at)

    def _run_started(self, event: EventEnvelope, at: float) -> None:
        if self.run is None:
            self.run = self._add(
                event.span_id or self._span_id("run", self.run_id), "",
                AgentSemanticKind.RUN, "run", at, event,
                {"run_id": self.run_id, "session_id": self.session_id},
                input_summary=f"run {self.run_id}")
        turn_id = str(event.turn_id or event.payload.get("turn_id") or "")
        suffix = f":{turn_id}" if turn_id else ""
        self.workflow = self.current_step = self.current_tool = None
        self.tools.clear()
        self.entry = self._add(
            self._span_id("entry", f"{self.run_id}{suffix}"),
            self.run.span_id, AgentSemanticKind.ENTRY,
            f"entry {turn_id}" if turn_id else "entry", at, event,
            {"turn_id": turn_id, "run_id": self.run_id,
             "input_chars": event.payload.get("input_chars", 0), "task_id": event.payload.get("task_id", "")},
            links=event.trace_links,
            input_summary=f"{event.payload.get('input_chars', 0)} input chars")
        self.main_agent = self._add(
            self._span_id("agent", f"main{suffix}" if turn_id else "main"),
            self.entry.span_id, AgentSemanticKind.AGENT,
            "invoke_agent main", at, event,
            {"agent_role": "main", "run_id": self.run_id, "turn_id": turn_id},
            links=event.trace_links, input_summary="main agent execution")
        workflow = event.payload.get("workflow")
        if isinstance(workflow, Mapping) and workflow.get("id"):
            workflow_id = str(workflow["id"])
            self.workflow = self._add(
                self._span_id("workflow", f"{turn_id}:{workflow_id}" if turn_id else workflow_id),
                self.main_agent.span_id, AgentSemanticKind.WORKFLOW,
                f"workflow {workflow_id}", at, event,
                {**dict(workflow), "turn_id": turn_id, "run_id": self.run_id},
                input_summary=str(workflow.get("title") or workflow_id))

    def _step_started(self, event: EventEnvelope, at: float) -> None:
        self._close_step(at, AgentSemanticStatus.SUCCEEDED, event.event_id)
        parent = self._agent_parent()
        step = event.payload.get("step", 0)
        self.current_step = self._add(
            event.span_id or self._span_id("step", str(step)),
            parent,
            AgentSemanticKind.STEP,
            f"step {step}",
            at,
            event,
            {"step": step},
            input_summary=f"step {step}",
        )

    def _llm_attempt(self, event: EventEnvelope, at: float) -> None:
        payload = event.payload
        started = float(payload.get("started_at") or at)
        ended = float(payload.get("finished_at") or at)
        status = _status(str(payload.get("outcome") or ""))
        span = self._add(
            event.span_id or self._span_id("llm", event.attempt_id or event.event_id),
            self._active_parent(),
            AgentSemanticKind.LLM,
            f"chat {payload.get('model') or 'model'}",
            started,
            event,
            {
                key: payload[key]
                for key in (
                    "call_id", "attempt_id", "attempt_index", "provider",
                    "model", "requested_model", "logical_model",
                    "model_version", "endpoint_id", "route_decision_id",
                    "usage_source", "settlement_status", "input_tokens",
                    "output_tokens", "cache_read_tokens",
                    "cache_creation_tokens", "actual_cost_usd", "ttft_ms",
                    "total_duration_ms", "first_token_at",
                    "normal_finished_at", "price_version", "error_kind",
                    "provider_request_id", "upstream_http_status",
                    "failure_origin", "recovery_action", "termination",
                    "step_id", "agent_id", "task_id", "task_type",
                )
                if key in payload
            },
            input_summary=(
                f"{payload.get('provider') or 'provider'}/"
                f"{payload.get('requested_model') or payload.get('model') or 'model'}"),
            output_summary=(
                f"{payload.get('output_tokens', 0)} output tokens"
                + (
                    f" · {payload.get('error_kind')}"
                    if payload.get("error_kind") else ""
                )),
        )
        span.close(
            ended,
            status,
            source_event_id=event.event_id,
            error=str(payload.get("error_kind") or ""),
        )
        self.latest_llm[str(payload.get("call_id") or "")] = span

    def _tool_started(self, event: EventEnvelope, at: float) -> None:
        payload = event.payload.get("tool_call")
        tool_call = payload if isinstance(payload, Mapping) else {}
        call_id = str(tool_call.get("id") or event.event_id)
        span = self._add(
            event.span_id or self._span_id("tool", call_id),
            self._active_parent(),
            AgentSemanticKind.TOOL,
            f"execute_tool {tool_call.get('name') or 'tool'}",
            at,
            event,
            {
                "tool_call_id": call_id,
                "tool_name": tool_call.get("name", ""),
                "arguments": tool_call.get("arguments", {}),
                "arguments_captured": tool_call.get(
                    "arguments_captured", True),
                "arguments_present": tool_call.get(
                    "arguments_present",
                    bool(tool_call.get("arguments")),
                ),
                "invocation": "started",
                "requested_at": at,
            },
            input_summary=(
                f"{tool_call.get('name') or 'tool'} · "
                f"{len(tool_call.get('arguments') or {})} "
                + (
                    "argument"
                    if len(tool_call.get("arguments") or {}) == 1
                    else "arguments"
                )
            ),
        )
        self.tools[call_id] = span
        self.current_tool = span

    def _action_state(self, event: EventEnvelope) -> None:
        action_id = str(event.payload.get("action_id") or "")
        status = str(event.payload.get("status") or "")
        if action_id and action_id in self.tools:
            self.actions[action_id] = status
            self.tools[action_id].attributes["action_state"] = status
            self.tools[action_id].source_event_ids.append(event.event_id)

    def _tool_completed(self, event: EventEnvelope, at: float) -> None:
        payload = event.payload.get("tool_call")
        tool_call = payload if isinstance(payload, Mapping) else {}
        call_id = str(tool_call.get("id") or "")
        span = self.tools.get(call_id)
        if span is None:
            self._tool_started(event, at)
            span = self.tools.get(call_id, self.current_tool)
        if span is None:
            return
        execution = event.payload.get("execution")
        execution = execution if isinstance(execution, Mapping) else {}
        diagnostics = event.payload.get("diagnostics")
        diagnostics = (
            diagnostics if isinstance(diagnostics, Mapping) else {})
        started = float(execution.get("started_at") or span.started_at)
        ended = float(execution.get("ended_at") or at)
        if started > 0:
            span.started_at = started
        status = _tool_status(execution, event.payload)
        span.close(
            ended,
            status,
            source_event_id=event.event_id,
            output_summary=(
                f"{event.payload.get('content_chars', 0)} output chars"),
            error=(
                str(execution.get("error_category") or "")
                if bool(event.payload.get("is_error")) else ""
            ),
            attributes={
                "is_error": bool(event.payload.get("is_error")),
                "output_chars": event.payload.get("content_chars", 0),
                "execution": dict(execution),
            },
        )
        semantic_child = _tool_semantic_kind(str(tool_call.get("name") or ""))
        if semantic_child is not None:
            child = self._add(
                self._span_id(
                    semantic_child.value.lower(),
                    f"{call_id}:operation",
                ),
                span.span_id,
                semantic_child,
                (
                    "retrieval.tool"
                    if semantic_child is AgentSemanticKind.RETRIEVAL
                    else "memory.tool"
                ),
                started,
                event,
                {
                    "tool_call_id": call_id,
                    "tool_name": tool_call.get("name", ""),
                    "execution": dict(execution),
                },
            )
            child.close(
                ended,
                status,
                source_event_id=event.event_id,
            )
        environment = execution.get("environment")
        environment = (
            environment if isinstance(environment, Mapping) else {})
        boundary = infrastructure_boundary(
            execution, diagnostics, environment)
        if boundary is not None:
            infrastructure = self._add(
                self._span_id(
                    "infrastructure",
                    f"{call_id}:{boundary.kind}",
                ),
                span.span_id,
                AgentSemanticKind.INFRASTRUCTURE,
                f"{boundary.kind}.call",
                started,
                event,
                {
                    "tool_call_id": call_id,
                    "tool_name": tool_call.get("name", ""),
                    "runtime": boundary.runtime,
                    "boundary_kind": boundary.kind,
                    "mcp_server": boundary.mcp_server,
                    "sandbox_backend": boundary.sandbox_backend,
                    "environment_id": boundary.environment_id,
                },
                input_summary=str(tool_call.get("name") or "tool"),
                output_summary=boundary.kind,
            )
            infrastructure.close(
                ended,
                status,
                source_event_id=event.event_id,
            )
        if self.current_tool is span:
            self.current_tool = None

    def _hitl_started(self, event: EventEnvelope, at: float) -> None:
        payload = event.payload
        request_id = str(
            payload.get("request_id")
            or payload.get("input_id")
            or event.event_id)
        target = self.current_tool.span_id if self.current_tool else ""
        span = self._add(
            self._span_id("hitl", request_id),
            target or self._active_parent(),
            AgentSemanticKind.HITL,
            event.name.replace("_", " "),
            at,
            event,
            {
                "request_id": request_id,
                "target_span_id": target,
                "reason": payload.get("reason") or payload.get("prompt", ""),
            },
            status=AgentSemanticStatus.WAITING,
            input_summary=str(
                payload.get("reason") or payload.get("prompt") or ""),
        )
        self.hitl[request_id] = span

    def _hitl_resolved(self, event: EventEnvelope, at: float) -> None:
        payload = event.payload
        request_id = str(
            payload.get("request_id")
            or payload.get("input_id")
            or "")
        span = self.hitl.get(request_id)
        if span is None:
            return
        decision = str(payload.get("decision") or "").lower()
        status = AgentSemanticStatus.DENIED if "den" in decision else (
            AgentSemanticStatus.CANCELLED if "cancel" in decision
            else AgentSemanticStatus.SUCCEEDED
        )
        span.close(
            at,
            status,
            source_event_id=event.event_id,
            output_summary=decision or "answered",
            error=(
                str(payload.get("reason") or "")
                if status is AgentSemanticStatus.DENIED else ""
            ),
            attributes={"decision": decision},
        )

    def _guardrail(self, event: EventEnvelope, at: float) -> None:
        payload = event.payload
        target = self.current_tool.span_id if self.current_tool else ""
        status = AgentSemanticStatus.SUCCEEDED
        if event.name == "permission_denied":
            status = AgentSemanticStatus.DENIED
        elif event.name == "security_decision_recorded":
            security = payload.get("security")
            decision = str(
                dict(security).get("decision") if isinstance(security, Mapping)
                else "").lower()
            if "deny" in decision:
                status = AgentSemanticStatus.DENIED
            elif "approval" in decision or "require" in decision:
                status = AgentSemanticStatus.WAITING
        elif event.name == "hook_triggered" and payload.get("blocked"):
            status = AgentSemanticStatus.DENIED
        elif event.name == "middleware_evaluated" and (
            str(payload.get("action") or "").lower() == "deny"
        ):
            status = AgentSemanticStatus.DENIED
        elif event.name == "acceptance_evaluated":
            acceptance = payload.get("acceptance")
            if isinstance(acceptance, Mapping):
                acceptance_status = str(
                    acceptance.get("status") or "").strip().lower()
                if (
                    acceptance.get("passed") is False
                    or acceptance_status in {"failed", "needs_review"}
                ):
                    status = AgentSemanticStatus.FAILED
        self._instant(
            event,
            at,
            AgentSemanticKind.GUARDRAIL,
            event.name.replace("_", "."),
            status,
            parent=target or None,
            extra_attributes={"target_span_id": target, **dict(payload)},
        )

    def _retrieval(self, event: EventEnvelope, at: float) -> None:
        payload = event.payload
        duration_ms = max(
            0.0, float(payload.get("retrieval_ms") or 0.0))
        started = max(0.0, at - duration_ms / 1000.0)
        span = self._add(
            self._span_id("retrieval", event.event_id),
            self._active_parent(),
            AgentSemanticKind.RETRIEVAL,
            "retrieval.knowledge",
            started,
            event,
            dict(payload),
            input_summary=(
                f"{payload.get('query_chars', 0)} query chars · "
                f"digest {str(payload.get('query_digest') or '')[:12]}"
            ),
            output_summary=(
                f"{len(payload.get('document_ids') or ())} documents · "
                f"{len(payload.get('chunk_ids') or ())} chunks"
            ),
            error=(
                "" if str(payload.get("status") or "ok") == "ok"
                else str(payload.get("status") or "")
            ),
        )
        span.close(
            at,
            _status(str(payload.get("status") or "ok")),
            source_event_id=event.event_id,
        )

    def _memory(self, event: EventEnvelope, at: float) -> None:
        payload = event.payload
        duration_ms = max(
            0.0, float(payload.get("retrieval_ms") or 0.0))
        started = max(0.0, at - duration_ms / 1000.0)
        ids = payload.get("entry_ids") or payload.get("affected_ids") or ()
        span = self._add(
            self._span_id("memory", event.event_id),
            self._active_parent(),
            AgentSemanticKind.MEMORY,
            event.name.replace("_", "."),
            started,
            event,
            dict(payload),
            input_summary=str(payload.get("source") or "memory"),
            output_summary=f"{len(ids)} memory records",
            error=(
                "" if str(payload.get("status") or "ok") == "ok"
                else str(payload.get("status") or "")
            ),
        )
        span.close(
            at,
            _status(str(payload.get("status") or "ok")),
            source_event_id=event.event_id,
        )

    def _interrupt(self, event: EventEnvelope, at: float) -> None:
        target = self.current_tool.span_id if self.current_tool else ""
        self._instant(
            event,
            at,
            AgentSemanticKind.INTERRUPT,
            event.name.replace("_", "."),
            AgentSemanticStatus.INTERRUPTED,
            parent=target or None,
            extra_attributes={
                "target_span_id": target,
                **dict(event.payload),
            },
        )

    def _run_ended(self, event: EventEnvelope, at: float) -> None:
        status = _status(
            "cancelled" if event.name == "run_cancelled"
            else "failed" if event.name == "run_failed"
            else "completed"
        )
        self.terminal = event.name
        if event.name == "run_cancelled":
            target = self.current_tool.span_id if self.current_tool else (
                self.main_agent.span_id if self.main_agent else "")
            self._instant(
                event,
                at,
                AgentSemanticKind.INTERRUPT,
                "interrupt.run_cancelled",
                AgentSemanticStatus.INTERRUPTED,
                parent=target or None,
                extra_attributes={
                    "target_span_id": target,
                    **dict(event.payload),
                },
            )
        self._close_step(at, status, event.event_id)
        for span in self.hitl.values():
            if not span.ended_at:
                span.close(
                    at,
                    AgentSemanticStatus.WAITING,
                    source_event_id=event.event_id,
                )
        for tool in self.tools.values():
            if not tool.ended_at:
                tool.close(
                    at,
                    status,
                    source_event_id=event.event_id,
                )
        for agent in self.subagents.values():
            if not agent.ended_at:
                agent.close(
                    at,
                    status,
                    source_event_id=event.event_id,
                )
        if self.workflow is not None and not self.workflow.ended_at:
            self.workflow.close(at, status, source_event_id=event.event_id)
        if self.main_agent is not None:
            self.main_agent.close(
                at,
                status,
                source_event_id=event.event_id,
                output_summary=status.value,
                error=(
                    str(event.payload.get("reason") or "")
                    if status is AgentSemanticStatus.FAILED else ""
                ),
            )
        if self.entry is not None:
            self.entry.close(
                at,
                status,
                source_event_id=event.event_id,
                output_summary=status.value,
                error=(
                    str(event.payload.get("reason") or "")
                    if status is AgentSemanticStatus.FAILED else ""
                ),
            )

    def _instant(
        self,
        event: EventEnvelope,
        at: float,
        kind: AgentSemanticKind,
        name: str,
        status: AgentSemanticStatus,
        *,
        parent: str | None = None,
        extra_attributes: Mapping[str, object] | None = None,
    ) -> _Draft:
        attributes = dict(extra_attributes or {})
        span = self._add(
            event.span_id or self._span_id(kind.value.lower(), event.event_id),
            parent or self._active_parent(),
            kind,
            name,
            at,
            event,
            attributes,
            input_summary=str(
                attributes.get("target_span_id")
                or attributes.get("request_id")
                or attributes.get("tool_name")
                or ""
            ),
            output_summary=str(
                attributes.get("reason")
                or attributes.get("decision")
                or attributes.get("action")
                or attributes.get("strategy")
                or ""
            ),
            error=(
                str(attributes.get("reason") or "")
                if status in {
                    AgentSemanticStatus.DENIED,
                    AgentSemanticStatus.FAILED,
                    AgentSemanticStatus.INTERRUPTED,
                } else ""
            ),
        )
        span.close(at, status, source_event_id=event.event_id)
        return span

    def _unique_span_id(
        self,
        span_id: str,
        parent_span_id: str,
        *,
        fallback: str,
    ) -> str:
        """分配唯一的语义 span id。

        事件自带的 ``span_id`` 表示"这条事件发生在哪个 trace span 里"。把它直接
        当成语义 span 的 id，会让同一上下文里的多条事件（例如一次工具调用和它
        期间的安全决策）撞成同一个 id；而安全决策的父节点正是那个工具 span，
        于是出现 parent == self 的自环，``AgentSemanticTrace.to_dict()`` 建树时
        无限递归（Web UI 的 Semantic Trace 直接 500）。
        """
        if span_id and span_id != parent_span_id and span_id not in self._used_span_ids:
            self._used_span_ids.add(span_id)
            return span_id
        base = fallback or span_id or parent_span_id or "span"
        candidate = base
        index = 1
        while candidate in self._used_span_ids or candidate == parent_span_id:
            candidate = f"{base}~{index}"
            index += 1
        self._used_span_ids.add(candidate)
        return candidate

    def _add(
        self,
        span_id: str,
        parent_span_id: str,
        kind: AgentSemanticKind,
        name: str,
        started_at: float,
        event: EventEnvelope,
        attributes: Mapping[str, object],
        *,
        status: AgentSemanticStatus = AgentSemanticStatus.STARTED,
        links: Sequence[TraceLink] = (),
        input_summary: str = "",
        output_summary: str = "",
        error: str = "",
    ) -> _Draft:
        span_id = self._unique_span_id(
            span_id,
            parent_span_id,
            fallback=self._span_id(kind.value.lower(), event.event_id),
        )
        draft = _Draft(
            span_id=span_id,
            parent_span_id=parent_span_id,
            trace_id=self.trace_id,
            kind=kind,
            name=name,
            status=status,
            started_at=started_at,
            input_summary=input_summary,
            output_summary=output_summary,
            error=error,
            attributes=dict(attributes),
            links=list(links),
            source_event_ids=[event.event_id],
        )
        self.drafts.append(draft)
        return draft

    def _agent_parent(self) -> str:
        if self.workflow is not None:
            return self.workflow.span_id
        return self.main_agent.span_id if self.main_agent else self.trace_id

    def _active_parent(self) -> str:
        if self.current_tool is not None:
            return self.current_tool.span_id
        if self.current_step is not None:
            return self.current_step.span_id
        return self._agent_parent()

    def _close_step(
        self,
        at: float,
        status: AgentSemanticStatus,
        source_event_id: str,
    ) -> None:
        if self.current_step is None or self.current_step.ended_at:
            return
        self.current_step.close(
            at, status, source_event_id=source_event_id)
        self.current_step = None

    def _terminal_status(self) -> AgentSemanticStatus:
        if self.terminal == "run_cancelled":
            return AgentSemanticStatus.CANCELLED
        if self.terminal == "run_failed":
            return AgentSemanticStatus.FAILED
        return AgentSemanticStatus.SUCCEEDED

    def _span_id(self, kind: str, value: object) -> str:
        clean = str(value or "unknown")
        return f"{kind}:{self.run_id}:{clean}"


__all__ = ["build_semantic_trace"]
