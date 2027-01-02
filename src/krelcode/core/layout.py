"""Single owner of the on-disk ``.krelcode`` layout.

Every adapter used to derive its own paths (``workspace_root / ".krelcode" /
...``), which made the data root an implicit, duplicated contract: no single
place answered "where does a checkpoint / audit record / artifact live", and a
layout change touched dozens of modules.

This module is that single place. It is deliberately dependency-free (stdlib
only) because ``core`` is the bottom layer, and it exposes *names* for path
families instead of letting callers concatenate segments.

Two roots exist:

* :class:`WorkspaceLayout` — ``<workspace>/.krelcode`` (per-project state);
* :class:`UserLayout` — ``~/.krelcode`` (cross-workspace state).

Composition (``bootstrap``) builds one instance and injects it. Adapters that
receive a path today keep receiving one; they must not reconstruct the family
from a workspace root.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class WorkspaceLayout:
    """Path families rooted at ``<workspace>/.krelcode``."""

    root: Path

    # -- construction ------------------------------------------------------
    @classmethod
    def for_workspace(cls, workspace_root: Path | str) -> "WorkspaceLayout":
        """Return the layout for one workspace root."""
        return cls(Path(workspace_root).expanduser() / ".krelcode")

    # -- runtime / task state ---------------------------------------------
    @property
    def runtime(self) -> Path:
        return self.root / "runtime"

    @property
    def runtime_tasks(self) -> Path:
        return self.runtime / "tasks.json"

    @property
    def runtime_task_state_dir(self) -> Path:
        return self.runtime / "tasks"

    @property
    def runtime_waits(self) -> Path:
        return self.runtime / "waits.json"

    @property
    def runtime_wake_inbox(self) -> Path:
        return self.runtime / "wake-inbox.json"

    @property
    def runtime_external_events(self) -> Path:
        return self.runtime / "external-events.json"

    @property
    def runtime_daemon_tasks(self) -> Path:
        return self.runtime / "daemon-tasks.json"

    @property
    def offline_batch_jobs(self) -> Path:
        """Durable provider-native offline batch job journal."""
        return self.runtime / "batch-jobs.json"

    @property
    def runtime_sagas(self) -> Path:
        """Durable per-task Saga compensation logs."""
        return self.runtime / "sagas"

    @property
    def execution_fences(self) -> Path:
        return self.runtime / "execution-fences.json"

    @property
    def durable_commits(self) -> Path:
        return self.runtime / "durable-commits.json"

    @property
    def session_commits(self) -> Path:
        return self.runtime / "session-commits.json"

    # -- state objects -----------------------------------------------------
    @property
    def state_objects(self) -> Path:
        return self.root / "state-objects"

    @property
    def state_object_catalog(self) -> Path:
        return self.state_objects / "catalog.json"

    @property
    def state_object_references(self) -> Path:
        return self.state_objects / "references.json"

    @property
    def state_object_derived_indexes(self) -> Path:
        return self.state_objects / "derived-indexes.json"

    @property
    def recovery_bundles(self) -> Path:
        return self.state_objects / "recovery-bundles"

    @property
    def checkpoint_metrics(self) -> Path:
        return self.state_objects / "checkpoint-metrics.jsonl"

    @property
    def durable_execution_metrics(self) -> Path:
        return self.state_objects / "durable-execution-metrics.jsonl"

    @property
    def derived_indexes(self) -> Path:
        return self.root / "derived-index"

    @property
    def derived_index_runtime(self) -> Path:
        return self.derived_indexes / "runtime.sqlite3"

    @property
    def data_plane(self) -> Path:
        return self.root / "data-plane"

    @property
    def data_plane_resources(self) -> Path:
        return self.data_plane / "resources.json"

    @property
    def object_store(self) -> Path:
        return self.root / "object-store"

    # -- sessions, memory and context -------------------------------------
    @property
    def sessions(self) -> Path:
        return self.root / "sessions"

    @property
    def history(self) -> Path:
        return self.root / "history.jsonl"

    @property
    def memory(self) -> Path:
        return self.root / "memory"

    @property
    def memory_entries(self) -> Path:
        return self.memory / "entries.jsonl"

    @property
    def memory_candidates(self) -> Path:
        return self.memory / "candidates.jsonl"

    @property
    def memory_dream(self) -> Path:
        return self.memory / "dream.jsonl"

    @property
    def memory_lifecycle_state(self) -> Path:
        return self.memory / "lifecycle-state.json"

    @property
    def memory_health_state(self) -> Path:
        return self.memory / "health-state.json"

    @property
    def context_checkpoints(self) -> Path:
        return self.root / "context-checkpoints"

    @property
    def time_travel(self) -> Path:
        return self.root / "time-travel"

    @property
    def time_travel_forks(self) -> Path:
        return self.time_travel / "forks"

    @property
    def time_travel_workspaces(self) -> Path:
        return self.time_travel / "workspaces"

    @property
    def workspace_checkpoints(self) -> Path:
        return self.root / "workspace-checkpoints"

    @property
    def subagent_checkpoints(self) -> Path:
        return self.context_checkpoints / "subagents"

    @property
    def prompt_releases(self) -> Path:
        return self.root / "prompt-releases"

    @property
    def output_styles(self) -> Path:
        return self.root / "output-styles"

    @property
    def exports(self) -> Path:
        return self.root / "exports"

    @property
    def workflow_nodes(self) -> Path:
        return self.root / "workflows" / "node-executions.json"

    @property
    def workflow_checkpoint_bindings(self) -> Path:
        return self.root / "workflows" / "checkpoint-bindings.json"

    @property
    def schedule_definitions(self) -> Path:
        return self.root / "schedules" / "definitions.json"

    @property
    def schedule_leases(self) -> Path:
        return self.root / "schedules" / "leases.json"

    # -- approvals and policy ---------------------------------------------
    @property
    def approvals(self) -> Path:
        return self.root / "approvals"

    @property
    def approval_cases(self) -> Path:
        return self.approvals / "cases.json"

    @property
    def approval_consumptions(self) -> Path:
        return self.approvals / "consumptions.json"

    @property
    def allow_rules(self) -> Path:
        return self.root / "allow_rules.json"

    @property
    def sandbox(self) -> Path:
        return self.root / "sandbox"

    @property
    def security(self) -> Path:
        return self.root / "security"

    @property
    def tool_definition_trust(self) -> Path:
        return self.security / "tool-definitions.json"

    @property
    def tool_catalog_policy(self) -> Path:
        return self.security / "tool-catalog-policy.json"

    # -- artifacts, evidence, audit ---------------------------------------
    @property
    def artifacts(self) -> Path:
        return self.root / "artifacts"

    @property
    def evidence(self) -> Path:
        return self.root / "evidence"

    @property
    def audit(self) -> Path:
        return self.root / "audit"

    @property
    def audit_log(self) -> Path:
        return self.audit / "audit.jsonl"

    @property
    def events(self) -> Path:
        return self.root / "events"

    @property
    def event_log(self) -> Path:
        return self.events / "events.jsonl"

    @property
    def outcomes(self) -> Path:
        return self.root / "outcomes"

    @property
    def outcomes_log(self) -> Path:
        return self.outcomes / "outcomes.jsonl"

    @property
    def storage(self) -> Path:
        return self.root / "storage"

    @property
    def storage_metrics(self) -> Path:
        return self.storage / "storage-metrics.jsonl"

    @property
    def storage_lifecycle(self) -> Path:
        return self.storage / "lifecycle.sqlite3"

    @property
    def tool_outputs(self) -> Path:
        return self.root / "tool_outputs"

    # -- cost and budget ---------------------------------------------------
    @property
    def cost_ledger(self) -> Path:
        return self.root / "cost-ledger.jsonl"

    @property
    def task_cost_ledger(self) -> Path:
        return self.root / "task-cost-ledger.jsonl"

    @property
    def releases(self) -> Path:
        return self.root / "releases"

    @property
    def release_control(self) -> Path:
        return self.releases / "control.jsonl"

    # -- environments and workspaces --------------------------------------
    @property
    def environments(self) -> Path:
        return self.root / "environments"

    @property
    def environment_lifecycle(self) -> Path:
        return self.environments / "lifecycle.jsonl"

    @property
    def environment_templates(self) -> Path:
        return self.environments / "templates.json"

    @property
    def environment_dependency_deltas(self) -> Path:
        return self.environments / "dependency-deltas.jsonl"

    @property
    def workspaces(self) -> Path:
        return self.root / "workspaces"

    @property
    def workspace_index(self) -> Path:
        return self.workspaces / "index.json"

    @property
    def workspace_sessions(self) -> Path:
        return self.workspaces / "sessions.json"

    @property
    def workspace_fencing_metrics(self) -> Path:
        return self.workspaces / "fencing-metrics.jsonl"

    @property
    def worktrees(self) -> Path:
        return self.root / "worktrees"

    @property
    def shared_cache(self) -> Path:
        return self.root / "shared-cache"

    @property
    def shared_filesystem(self) -> Path:
        return self.root / "shared-filesystem"

    # -- extensions --------------------------------------------------------
    @property
    def plugins(self) -> Path:
        return self.root / "plugins"

    @property
    def plugin_state(self) -> Path:
        return self.root / "plugin-state.json"

    @property
    def plugin_trust(self) -> Path:
        return self.root / "plugin-trust.json"

    @property
    def plugin_trust_disabled(self) -> Path:
        return self.root / ".plugin-trust-disabled.json"

    @property
    def skills(self) -> Path:
        return self.root / "skills"

    @property
    def skill_releases(self) -> Path:
        return self.skills / "releases.jsonl"

    @property
    def skill_usage(self) -> Path:
        return self.skills / "usage.jsonl"

    @property
    def commands(self) -> Path:
        return self.root / "commands"

    @property
    def agents(self) -> Path:
        return self.root / "agents"

    @property
    def knowledge(self) -> Path:
        return self.root / "knowledge"

    @property
    def semantics(self) -> Path:
        return self.root / "semantics"

    @property
    def project_graph(self) -> Path:
        return self.semantics / "project-graph.json"

    @property
    def code_graph_index(self) -> Path:
        return self.semantics / "code-graph-index.json"

    @property
    def repo_map_index(self) -> Path:
        """repo_map 的符号快照（只存符号元数据，不存源码正文）。"""
        return self.semantics / "repo-map-index.json"

    @property
    def ontology_schema(self) -> Path:
        return self.semantics / "ontology-schema.json"

    @property
    def semantics_visibility(self) -> Path:
        return self.semantics / "visibility.json"

    @property
    def mcp_oauth(self) -> Path:
        return self.root / "mcp-oauth.json"

    @property
    def delegations(self) -> Path:
        return self.root / "delegations"

    @property
    def delegation_grants(self) -> Path:
        return self.delegations / "grants.json"

    # -- channel -----------------------------------------------------------
    @property
    def channel(self) -> Path:
        return self.root / "channel"

    @property
    def channel_bindings(self) -> Path:
        return self.channel / "bindings.json"

    @property
    def channel_feishu_state(self) -> Path:
        return self.channel / "feishu-gateway-state.json"

    # -- observability, telemetry, evaluation ------------------------------
    @property
    def observability(self) -> Path:
        return self.root / "observability"

    @property
    def observability_runs(self) -> Path:
        return self.observability / "runs"

    @property
    def observability_logs(self) -> Path:
        return self.observability / "logs.jsonl"

    @property
    def active_experiment(self) -> Path:
        return self.observability / "active-experiment.json"

    @property
    def slo_history(self) -> Path:
        return self.observability / "slo-history.jsonl"

    @property
    def slo_alert_state(self) -> Path:
        return self.observability / "slo-alert-state.json"

    @property
    def slo_notifications(self) -> Path:
        return self.observability / "slo-notifications.jsonl"

    @property
    def telemetry(self) -> Path:
        return self.root / "telemetry"

    @property
    def evaluation(self) -> Path:
        return self.root / "evaluation"

    @property
    def evaluation_regressions(self) -> Path:
        return self.evaluation / "regressions"

    @property
    def agent_identities(self) -> Path:
        return self.root / "agent-identities.json"

    # -- rules -------------------------------------------------------------
    @property
    def managed(self) -> Path:
        """Managed (administrator-owned) rule directory."""
        return self.root / "managed"

    @property
    def managed_rules(self) -> Path:
        return self.managed / "AGENTS.md"

    @property
    def project_rules(self) -> Path:
        """Project rule file (``AGENTS.md`` or ``KRELCODE.md``)."""
        return self.root.parent

    def ensure(self, path: Path) -> Path:
        """Create the parent directories for ``path`` and return it."""
        path.parent.mkdir(parents=True, exist_ok=True)
        return path


@dataclass(frozen=True)
class UserLayout:
    """Path families rooted at the user-level ``~/.krelcode`` directory."""

    root: Path

    @classmethod
    def default(cls) -> "UserLayout":
        return cls(Path.home() / ".krelcode")

    @classmethod
    def for_home(cls, home: Path | str) -> "UserLayout":
        return cls(Path(home).expanduser() / ".krelcode")

    @property
    def config(self) -> Path:
        return self.root / "config.toml"

    @property
    def history(self) -> Path:
        """旧版全局输入历史（仅显式 KRELCODE_HISTORY_FILE 或迁移时使用）。"""
        return self.root / "history.jsonl"

    def session_history(self, key: str) -> Path:
        """每个会话一份输入历史：↑/↓ 只翻阅**当前对话**。

        旧实现把所有权重写进全局 history.jsonl，于是新会话能翻出别的会话
        （甚至别的项目）的提示词。按会话隔离后，"当前对话"就是唯一来源。
        """
        safe = "".join(
            ch if (ch.isalnum() or ch in "-_.") else "_" for ch in str(key)
        ).strip("._")[:80]
        return self.root / "history" / f"{safe or 'console'}.jsonl"

    @property
    def managed(self) -> Path:
        return self.root / "managed"

    @property
    def managed_rules(self) -> Path:
        return self.managed / "AGENTS.md"

    @property
    def telemetry(self) -> Path:
        return self.root / "telemetry"

    @property
    def telemetry_queue(self) -> Path:
        return self.telemetry / "queue.jsonl"

    @property
    def telemetry_install_id(self) -> Path:
        return self.telemetry / "install_id"

    @property
    def telemetry_consent(self) -> Path:
        return self.telemetry / "consent.json"

    @property
    def output_styles(self) -> Path:
        return self.root / "output-styles"

    @property
    def auth(self) -> Path:
        return self.root / "auth"

    @property
    def approvals(self) -> Path:
        return self.root / "approvals"

    @property
    def plugins(self) -> Path:
        return self.root / "plugins"




# ---------------------------------------------------------------------------
# Relative segments
# ---------------------------------------------------------------------------
# Callers that store a *relative* directory (for example a job manager that
# joins it against a caller-supplied root) must not spell the layout themselves.
# These constants are the relative half of the same contract.
WORKSPACE_DIRNAME = ".krelcode"
RULES_FILENAME = "AGENTS.md"

JOBS_SUBDIR = "jobs"
DAEMON_SUBDIR = "daemon"
SIDECHAINS_SUBDIR = "sidechains"
CHECKPOINTS_SUBDIR = "checkpoints"
# 旧 compact checkpoint 目录：只读兼容（新写入进 context-checkpoints/）
COMPACT_CHECKPOINTS_SUBDIR = "compact-checkpoints"
CONTEXT_CHECKPOINTS_SUBDIR = "context-checkpoints"
MANAGED_SUBDIR = "managed"

__all__ = [
    "CHECKPOINTS_SUBDIR",
    "COMPACT_CHECKPOINTS_SUBDIR",
    "CONTEXT_CHECKPOINTS_SUBDIR",
    "DAEMON_SUBDIR",
    "JOBS_SUBDIR",
    "MANAGED_SUBDIR",
    "RULES_FILENAME",
    "SIDECHAINS_SUBDIR",
    "UserLayout",
    "WORKSPACE_DIRNAME",
    "WorkspaceLayout",
]
