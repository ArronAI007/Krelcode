"""Isolated production-agent session used by live behavior scenarios."""
from __future__ import annotations

from krelcode.core.layout import UserLayout, WorkspaceLayout

import hashlib
import os
import time
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Mapping, Sequence, cast

from krelcode.decision.agent.context.attachments import ContextAttachmentKind, attachment_id
from krelcode.decision.agent.context.compression import ContextManager
from krelcode.decision.agent.context import ContextOptions, build_workspace_context_bundle
from krelcode.decision.agent.context.context_assembler import ContextAssembler
from krelcode.decision.agent.context.context_source import default_context_sources
from krelcode.decision.agent.prompt.cyber_risk import cyber_risk_fragment
from krelcode.decision.agent.prompt.fragments import PromptFragmentRegistry, apply_prompt_snapshot, base_fragments, sync_rule_fragments
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.prompts import resolve_prompt_profile
from krelcode.decision.agent.prompt.prompt_surface_catalog import refresh_prompt_surfaces
from krelcode.decision.agent.rules import RuleLoader
from krelcode.decision.agent.usage import UsageTracker
from krelcode.decision.agent.context.working_context import WorkingContextStore
from krelcode.scheduling.bootstrap.composition.tools import default_tools
from krelcode.core.events import EventBus
from krelcode.core.messages import Message
from krelcode.core.redact import SecretRedactor
from krelcode.contracts.rollout import ModelExecutionMetrics
from krelcode.decision.llm.base import EvidenceChannel, LLMEvent, LLMProvider, PreparedLLMRequest, StreamFinished, ToolSpec, supports_keyword_argument
from krelcode.execution.safety.policy import SandboxPolicy
from krelcode.execution.safety.sandbox import ExecutionSandbox
from krelcode.state.session.lifecycle import SessionLifecycle
from krelcode.state.session.memory import MemoryStore
from krelcode.state.session.memory_models import MemoryKind, MemoryScope
from krelcode.contracts.tool import PermissionMode, RunMode, RuntimeSnapshot, ToolContext
from krelcode.execution.tools.registry import ToolRegistry
from .behavior_models import (
    BehaviorEventObserver,
    MemorySeed,
    WorkspaceDiff,
    _IGNORED_WORKSPACE_PARTS,
)
from .coding_simulation import CodingFaultController


class ObservedLLMProvider:
    """Measure provider behavior without entering the Agent Context."""

    def __init__(self, inner: LLMProvider) -> None:
        self.inner = inner
        self.name = str(getattr(inner, "name", type(inner).__name__))
        self.model = str(getattr(inner, "model", "") or "")
        self.capabilities = inner.capabilities
        self._calls = 0
        self._queue_ms = 0
        self._ttft_ms = 0
        self._latency_ms = 0
        self._input = 0
        self._output = 0
        self._cache_read = 0
        self._cache_creation = 0
        self._retries = 0
        self._rate_limits = 0

    @property
    def api_key(self) -> object:
        return getattr(self.inner, "api_key", None)

    @property
    def supports_prepared_requests(self) -> bool:
        declared = getattr(self.inner, "supports_prepared_requests", None)
        if declared is not None:
            return bool(declared)
        return bool(
            callable(getattr(self.inner, "prepare_request", None))
            and callable(getattr(self.inner, "stream_prepared", None))
        )

    def __getattr__(self, name: str) -> object:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self.inner, name)

    def prepare_request(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec] | None = None,
        *,
        evidence: EvidenceChannel | None = None,
    ) -> PreparedLLMRequest:
        if not self.supports_prepared_requests:
            raise TypeError(f"provider {self.name} 不支持 prepared requests")
        prepare = getattr(self.inner, "prepare_request", None)
        if not callable(prepare):
            raise TypeError(f"provider {self.name} 不支持 prepared requests")
        if evidence is not None and supports_keyword_argument(
            prepare, "evidence"
        ):
            return cast(PreparedLLMRequest, prepare(
                messages, tools, evidence=evidence))
        return cast(PreparedLLMRequest, prepare(messages, tools))

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec] | None = None,
        *,
        evidence: EvidenceChannel | None = None,
    ) -> AsyncIterator[LLMEvent]:
        if evidence is not None and supports_keyword_argument(
            self.inner.stream, "evidence"
        ):
            stream = self.inner.stream(messages, tools, evidence=evidence)
        else:
            stream = self.inner.stream(messages, tools)
        async for event in self._observe(stream):
            yield event

    async def stream_prepared(
        self,
        prepared: PreparedLLMRequest,
    ) -> AsyncIterator[LLMEvent]:
        stream = getattr(self.inner, "stream_prepared", None)
        if not callable(stream):
            raise TypeError(f"provider {self.name} 不支持 prepared requests")
        async for event in self._observe(stream(prepared)):
            yield event

    def metrics(self) -> ModelExecutionMetrics:
        return ModelExecutionMetrics(
            provider=self.name,
            model=self.model,
            provider_version=str(getattr(self.inner, "version", "") or ""),
            region=str(getattr(self.inner, "region", "") or ""),
            replica=str(getattr(self.inner, "replica", "") or ""),
            route=str(getattr(self.inner, "route", "") or ""),
            calls=self._calls,
            queue_ms=self._queue_ms,
            ttft_ms_total=self._ttft_ms,
            latency_ms_total=self._latency_ms,
            input_tokens=self._input,
            output_tokens=self._output,
            cache_read=self._cache_read,
            cache_creation=self._cache_creation,
            retries=self._retries,
            rate_limit_events=self._rate_limits,
            degraded=bool(self._retries or self._rate_limits),
        )

    async def _observe(
        self,
        stream: AsyncIterator[LLMEvent],
    ) -> AsyncIterator[LLMEvent]:
        started = time.monotonic()
        first_at = 0.0
        usage: Mapping[str, int] = {}
        retry_before = int(getattr(self.inner, "retry_count", 0) or 0)
        failed = False
        try:
            async for event in stream:
                if not first_at:
                    first_at = time.monotonic()
                if isinstance(event, StreamFinished):
                    usage = dict(event.usage)
                yield event
        except Exception as exc:
            failed = True
            status = int(getattr(exc, "status", 0) or 0)
            if status == 429 or "rate limit" in str(exc).lower():
                self._rate_limits += 1
            raise
        finally:
            finished = time.monotonic()
            self._calls += 1
            self._ttft_ms += _elapsed_ms(started, first_at or finished)
            self._latency_ms += _elapsed_ms(started, finished)
            self._input += int(usage.get("input_tokens", 0) or 0)
            self._output += int(usage.get("output_tokens", 0) or 0)
            self._cache_read += int(usage.get("cache_read", 0) or 0)
            self._cache_creation += int(
                usage.get("cache_creation", 0) or 0)
            retry_after = int(getattr(self.inner, "retry_count", 0) or 0)
            self._retries += max(0, retry_after - retry_before)
            queue_ms = int(getattr(self.inner, "last_queue_ms", 0) or 0)
            self._queue_ms += max(0, queue_ms)
            if failed and not self._rate_limits:
                self._retries += 0


def _elapsed_ms(started: float, ended: float) -> int:
    return max(0, int((ended - started) * 1000))


class BehaviorSession:
    """One isolated live-agent scene with production components wired in."""

    def __init__(
        self,
        workspace_root: Path,
        home: Path,
        provider: LLMProvider,
        *,
        max_steps: int = 14,
        context_max_tokens: int = 30_000,
        keep_recent: int = 10,
        sandbox_backend: str = "auto",
        fault_controller: CodingFaultController | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.home = Path(home).resolve()
        self.raw_provider = provider
        self.provider = ObservedLLMProvider(provider)
        self.max_steps = max(1, int(max_steps))
        self.context_max_tokens = max(4_000, int(context_max_tokens))
        self.keep_recent = max(2, int(keep_recent))
        self.sandbox_backend = sandbox_backend
        self.fault_controller = fault_controller
        self.memory_store: MemoryStore | None = None
        self.loop: AgentLoop | None = None
        self.observer = BehaviorEventObserver()
        self.usage = UsageTracker(model=getattr(provider, "model", None))
        self.redactor = SecretRedactor()
        key = getattr(provider, "api_key", None)
        if key:
            self.redactor.add(key)
        self._initial_hashes: dict[str, str] = {}
        self._turn_counter = 0

    def provider_metrics(self) -> ModelExecutionMetrics:
        return self.provider.metrics()

    @property
    def fault_events(self) -> tuple[object, ...]:
        if self.fault_controller is None:
            return ()
        return tuple(self.fault_controller.events)

    async def build(self, memory_entries: Sequence[MemorySeed] = ()) -> None:
        self.memory_store = MemoryStore(
            self.workspace_root,
            redactor=self.redactor,
            path=(
                WorkspaceLayout.for_workspace(self.workspace_root).memory_entries),
            user_path=UserLayout.for_home(self.home).root / "memory" / "entries.jsonl",
            session_id="live-behavior",
        )
        for item in memory_entries:
            self.memory_store.add(
                item.text,
                scope=item.scope,
                kind=item.kind,
                source=item.source,
                pinned=item.pinned,
                deduplicate=True,
            )

        context_options = ContextOptions(
            engine="v3",
            include_rules=True,
            include_git=True,
            include_tree=True,
            include_directory_rules=True,
        )
        rule_loader = RuleLoader(
            self.workspace_root,
            home=self.home,
            limits=context_options.rule_limits(),
            imports_enabled=context_options.rules_imports,
            managed_paths=(
                UserLayout.for_home(self.home).managed_rules,
            ),
            redactor=self.redactor,
        )
        workspace_context = await build_workspace_context_bundle(
            self.workspace_root,
            options=context_options,
            rule_loader=rule_loader,
        )
        profile = resolve_prompt_profile(
            self.provider, getattr(self.provider, "model", ""))
        prompt_registry = PromptFragmentRegistry(base_fragments(profile))
        prompt_registry.register(cyber_risk_fragment())
        sync_rule_fragments(prompt_registry, workspace_context)
        prompt_snapshot = prompt_registry.snapshot()

        working_context = WorkingContextStore(
            self.workspace_root, redactor=self.redactor.redact)
        context_sources = default_context_sources(
            rule_loader,
            working_context_store=working_context,
            engine="v3",
            memory_store=self.memory_store,
        )
        context_manager = ContextManager(
            self.provider,
            max_tokens=self.context_max_tokens,
            keep_recent=self.keep_recent,
            working_context_provider=lambda: working_context.snapshot(),
            redactor=self.redactor,
        )
        bus = EventBus()
        self.observer.attach(bus)
        self.usage.attach(bus)

        available_tools: list[Any] = list(
            default_tools(self.memory_store))
        if self.fault_controller is not None:
            available_tools = list(
                self.fault_controller.wrap_tools(available_tools))
        tool_registry = ToolRegistry(available_tools)
        sandbox = ExecutionSandbox(
            self.workspace_root,
            backend=self.sandbox_backend,
            network=False,
        )
        tool_context = ToolContext(
            workspace_root=self.workspace_root,
            sandbox=sandbox,
            sandbox_enabled=True,
            runtime=RuntimeSnapshot(
                run_mode=RunMode.PRINT,
                permission_mode=PermissionMode.AUTO_APPROVE,
            ),
        )
        policy = SandboxPolicy(
            auto_approve=True,
            rules_path=_layout(self.workspace_root).allow_rules,
            bus=bus,
            workspace_root=self.workspace_root,
        )
        loop = AgentLoop(
            llm=self.provider,
            registry=tool_registry,
            tool_context=tool_context,
            policy=policy,
            bus=bus,
            system_prompt=prompt_snapshot.text,
            max_steps=self.max_steps,
            context_manager=context_manager,
            context_assembler=ContextAssembler(context_sources, engine="v3"),
            working_context_store=working_context,
            redactor=self.redactor,
        )
        loop.prompt_registry = prompt_registry
        loop.prompt_snapshot = prompt_snapshot
        loop.prompt_profile = profile.profile
        loop.prompt_profile_resolution = profile
        loop.prompt_profile_name = profile.name
        loop.context_options = context_options
        loop.context_engine = 'v3'
        loop.context_enabled = True
        loop.workspace_context = workspace_context
        loop.rule_loader = rule_loader
        loop.memory_store = self.memory_store
        loop.skill_manager = None
        loop.sync_context_attachments(include_mcp=False)
        apply_prompt_snapshot(loop, prompt_snapshot)
        refresh_prompt_surfaces(loop)
        self.loop = loop
        self._initial_hashes = self._snapshot_workspace()

    async def run_turn(self, prompt: str) -> str:
        if self.loop is None:
            raise RuntimeError("BehaviorSession 尚未 build")
        self._turn_counter += 1
        answer = await self.loop.run(
            prompt, turn_id=f"behavior-turn-{self._turn_counter}")
        return self.redactor.redact(answer)

    def workspace_diff(
        self,
        baseline: Mapping[str, str] | None = None,
    ) -> WorkspaceDiff:
        before = dict(self._initial_hashes if baseline is None else baseline)
        after = self._snapshot_workspace()
        created = tuple(sorted(set(after) - set(before)))
        deleted = tuple(sorted(set(before) - set(after)))
        modified = tuple(sorted(
            path for path in set(before).intersection(after)
            if before[path] != after[path]
        ))
        return WorkspaceDiff(created, modified, deleted)

    def snapshot(self) -> dict[str, str]:
        return self._snapshot_workspace()

    def _snapshot_workspace(self) -> dict[str, str]:
        files: dict[str, str] = {}
        for path in sorted(self.workspace_root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(self.workspace_root)
            if any(part in _IGNORED_WORKSPACE_PARTS for part in rel.parts):
                continue
            try:
                files[rel.as_posix()] = hashlib.sha256(
                    path.read_bytes()).hexdigest()
            except OSError:
                continue
        return files

    def context_facts(self) -> dict[str, object]:
        loop = self.loop
        if loop is None or loop.last_context_plan is None:
            return {}
        plan = loop.last_context_plan.prompt_plan
        active_prompt_fragments = tuple(
            fragment.id for fragment in plan.fragments
            if fragment.id.startswith((
                "core:base",
                "tool_playbook:",
                "workflow:",
                "managed:rules",
                "user:rules",
                "project:rules",
                "directory:rules",
            ))
        )
        facts: dict[str, object] = {
            "prompt_fragments": len(plan.fragments),
            "active_prompt_fragments": active_prompt_fragments,
            "stable_tokens": plan.stable_tokens,
            "volatile_tokens": plan.volatile_tokens,
            "cache_boundary_chars": plan.cache_boundary_chars,
            "stable_hash": plan.stable_hash[:16],
            "full_hash": plan.full_hash[:16],
        }
        registry = loop.services.prompt.surface_registry
        health = registry.health()
        if isinstance(health, Mapping):
            facts["prompt_surfaces"] = _metric_int(health.get("surfaces"))
            facts["observed_prompt_surfaces"] = _metric_int(
                health.get("observed"))
            facts["stale_prompt_surfaces"] = _metric_int(
                health.get("stale"))
            facts["prompt_surface_contract_failures"] = _metric_int(
                health.get("contract_failures"))
        facts["prompt_surface_hash"] = registry.snapshot().content_hash[:16]
        return facts


def _metric_int(value: object) -> int:
    if not isinstance(value, (int, float, str, bytes, bytearray)):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _layout(root: Path) -> WorkspaceLayout:
    return WorkspaceLayout.for_workspace(root)
