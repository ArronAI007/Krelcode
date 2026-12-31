"""SandboxPolicy 测试：分级放行/拒绝、审批流、规则持久化、事件、fail-closed。"""

import asyncio
import json
from pathlib import Path

import pytest

from krelcode.core.events import ApprovalRequested, EventBus
from krelcode.core.messages import ToolCall
from krelcode.contracts.approvals import ALLOW
from krelcode.execution.safety.policy import AllowAllPolicy, SandboxPolicy
from krelcode.execution.safety.rules import AllowRules, RuleDecision, command_program
from krelcode.contracts.tool import PermissionMode, RunMode, RuntimeSnapshot, ToolDescriptor, ToolSource
from krelcode.execution.safety.tool_context import ToolContext


@pytest.fixture
def ctx(tmp_path):
    return ToolContext(workspace_root=tmp_path)


def tc(name="run_command", command="pytest -q", call_id="c1"):
    return ToolCall(call_id, name, {"command": command})


def run(coro):
    return asyncio.run(coro)


class ScriptedApprover:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    async def __call__(self, tool_call, reason):
        self.calls.append((tool_call, reason))
        return self.answers.pop(0) if self.answers else "no"


# -- 工具分级 --------------------------------------------------------------------

@pytest.mark.parametrize("name", [
    "read_file", "grep", "glob", "find_refs", "repo_map",
    "check_syntax",
])
def test_readonly_tools_always_allowed(ctx, name):
    policy = SandboxPolicy(approver=ScriptedApprover())
    d = run(policy.check(ToolCall("c", name, {}), ctx))
    assert d.allowed


@pytest.mark.parametrize("name", ["write_file", "edit_file"])
def test_workspace_write_tools_allowed(ctx, name):
    # 路径约束由 tools/paths.py 兜底，策略层放行
    policy = SandboxPolicy(approver=None)
    d = run(policy.check(ToolCall("c", name, {"path": "a.txt"}), ctx))
    assert d.allowed


def test_explicit_rule_match_is_retained_after_fail_closed_approval(
    tmp_path: Path,
) -> None:
    policy = SandboxPolicy(approver=None)
    rule, _added = policy.rules.add_rule(
        RuleDecision.ASK, "workspace", "tool", "write_file")
    decision = run(policy.check(
        ToolCall("rule-call", "write_file", {
            "path": "safe.txt",
            "content": "x",
        }),
        ToolContext(workspace_root=tmp_path),
    ))

    assert decision.allowed is False
    assert decision.matched_rule_ids == (rule.id,)


@pytest.mark.parametrize("path", [
    ".env", "token.json", "service-account-prod.json", ".aws/credentials",
    "infra/prod.tfstate",
])
def test_credential_paths_require_approval_even_when_pattern_is_not_legacy_protected(
    ctx, path,
):
    policy = SandboxPolicy(approver=None)
    decision = run(policy.check(
        ToolCall("w", "write_file", {"path": path, "content": "x"}), ctx))
    assert not decision.allowed
    assert "受保护路径" in decision.reason


def test_unknown_tool_is_asked_and_fail_closed(ctx):
    policy = SandboxPolicy(approver=None)  # 非交互
    d = run(policy.check(ToolCall("c", "mystery_tool", {}), ctx))
    assert not d.allowed and "非交互" in d.reason


# -- run_command 分级 ---------------------------------------------------------------

def test_safe_command_allowed_without_approver(ctx):
    approver = ScriptedApprover()
    policy = SandboxPolicy(approver=approver)
    d = run(policy.check(tc(command="ls -la"), ctx))
    assert d.allowed and approver.calls == []


def test_dangerous_command_denied_without_approver(ctx):
    approver = ScriptedApprover("yes")
    policy = SandboxPolicy(approver=approver)
    d = run(policy.check(tc(command="sudo rm -rf /"), ctx))
    assert not d.allowed and approver.calls == []  # DENY 不走审批，直接拒


def test_ask_yes_no_flow(ctx):
    approver = ScriptedApprover("yes", "no")
    policy = SandboxPolicy(approver=approver)
    assert run(policy.check(tc(command="npm install", call_id="a"), ctx)).allowed
    d = run(policy.check(tc(command="npm install", call_id="b"), ctx))
    assert not d.allowed and "用户拒绝" in d.reason
    assert len(approver.calls) == 2


def test_ask_non_interactive_fail_closed(ctx):
    policy = SandboxPolicy(approver=None)
    d = run(policy.check(tc(command="npm install"), ctx))
    assert not d.allowed and "非交互" in d.reason


def test_routine_development_commands_do_not_require_approval(ctx):
    approver = ScriptedApprover()
    policy = SandboxPolicy(approver=approver)
    for command in (
        "pytest -q",
        "python3 -m pytest tests/",
        "npm test",
        "npm run build",
        "cargo test",
        "go test ./...",
        "make test",
    ):
        assert run(policy.check(tc(command=command), ctx)).allowed
    assert approver.calls == []


def test_auto_approve_bypasses_ask_but_not_deny(ctx):
    approver = ScriptedApprover()
    policy = SandboxPolicy(approver=approver, auto_approve=True)
    d = run(policy.check(tc(command="npm install"), ctx))
    assert d.allowed and "auto-approve" in d.reason and approver.calls == []
    d2 = run(policy.check(tc(command="dd if=/dev/zero of=x"), ctx))
    assert not d2.allowed  # DENY 级不可被 auto-approve 越过


# -- 规则持久化 ---------------------------------------------------------------------

def test_always_persists_rule_and_reloads(ctx, tmp_path):
    rules_path = tmp_path / ".krelcode" / "allow_rules.json"
    approver = ScriptedApprover("always")
    policy = SandboxPolicy(approver=approver, rules_path=rules_path)

    d = run(policy.check(tc(command="npm install"), ctx))
    assert d.allowed and "always" in d.reason
    assert json.loads(rules_path.read_text()) == {
        "allow_programs": [],
        "allow_commands": ["npm install"],
    }

    # 新会话只自动放行完全相同的规范化命令；不同参数仍需审批。
    policy2 = SandboxPolicy(approver=None, rules_path=rules_path)
    d2 = run(policy2.check(tc(command="npm   install"), ctx))
    assert d2.allowed and "allow 规则" in d2.reason
    d3 = run(policy2.check(tc(command="npm install express"), ctx))
    assert not d3.allowed and "非交互" in d3.reason


def test_program_rule_does_not_authorize_compound_or_wrapped_commands():
    rules = AllowRules()
    assert rules.add_program("pytest")
    assert rules.matches("pytest -q tests/")
    assert not rules.matches("pytest && python3 unsafe.py")
    assert not rules.matches("env pytest -q")
    assert not rules.matches("pytest -q > report.txt")


def test_always_records_exact_command_instead_of_first_program(tmp_path):
    rules = AllowRules(tmp_path / "allow_rules.json")
    assert rules.add("pytest tests/")
    assert rules.matches("pytest   tests/")
    assert not rules.matches("pytest other/")


@pytest.mark.parametrize("command", [
    "curl -H 'Authorization: Bearer secret-value' https://example.com",
    "tool --api-key=secret-value",
    "tool password:secret-value",
])
def test_probable_secret_commands_are_not_persisted(tmp_path, command):
    rules = AllowRules(tmp_path / "allow_rules.json")
    assert rules.add(command) is False
    assert not rules.commands


def test_corrupt_rules_file_fail_closed(tmp_path, ctx):
    p = tmp_path / "rules.json"
    p.write_text("{broken json", encoding="utf-8")
    rules = AllowRules(p)
    assert rules.programs == set()


def test_command_program_extraction():
    assert command_program("pytest -q tests/") == "pytest"
    assert command_program("/usr/local/bin/node x.js") == "node"
    assert command_program("") is None


# -- 事件 ----------------------------------------------------------------------------

def test_approval_requested_event_emitted(ctx):
    bus = EventBus()
    events = []
    bus.subscribe(events.append)
    policy = SandboxPolicy(approver=ScriptedApprover("yes"), bus=bus)
    run(policy.check(tc(command="npm install"), ctx))
    requested = [e for e in events if isinstance(e, ApprovalRequested)]
    assert len(requested) == 1 and requested[0].tool_call.name == "run_command"


def test_allow_all_policy_still_available(ctx):
    d = run(AllowAllPolicy().check(tc(command="rm -rf /"), ctx))
    assert d.allowed  # --no-sandbox 的语义：全放行（用户自担风险）


def test_remote_readonly_hint_does_not_bypass_approval(tmp_path):
    ctx = ToolContext(
        workspace_root=tmp_path,
        tool_descriptor=ToolDescriptor(
            source=ToolSource.MCP,
            mcp_server="catalog",
            read_only=True,
        ),
    )
    policy = SandboxPolicy(approver=None)

    decision = run(policy.check(
        ToolCall("c", "catalog__search", {}), ctx))

    # readOnlyHint 只用于调度/展示，不能作为远端服务器的免审批凭证。
    assert not decision.allowed
    assert "非交互" in decision.reason


def test_read_only_and_plan_modes_deny_side_effects_at_policy_layer(tmp_path):
    for mode in (PermissionMode.READ_ONLY, PermissionMode.PLAN):
        approver = ScriptedApprover("yes")
        ctx = ToolContext(
            workspace_root=tmp_path,
            runtime=RuntimeSnapshot(permission_mode=mode),
            tool_descriptor=ToolDescriptor(read_only=False),
        )
        decision = run(SandboxPolicy(approver=approver).check(
            ToolCall("w", "write_file", {"path": "safe.txt", "content": "x"}), ctx))
        assert not decision.allowed
        assert "禁止有副作用" in decision.reason
        assert approver.calls == []          # 权限模式不能靠审批越权


def test_review_run_mode_denies_mutating_tool_at_policy_layer(tmp_path):
    ctx = ToolContext(
        workspace_root=tmp_path,
        runtime=RuntimeSnapshot(run_mode=RunMode.REVIEW),
        tool_descriptor=ToolDescriptor(read_only=False),
    )
    decision = run(SandboxPolicy().check(
        ToolCall("e", "edit_file", {"path": "a.py", "old_string": "a", "new_string": "b"}),
        ctx,
    ))
    assert not decision.allowed and "review" in decision.reason


def test_local_readonly_descriptor_allows_new_readonly_tool_in_restricted_mode(tmp_path):
    ctx = ToolContext(
        workspace_root=tmp_path,
        runtime=RuntimeSnapshot(permission_mode=PermissionMode.READ_ONLY),
        tool_descriptor=ToolDescriptor(read_only=True),
    )
    decision = run(SandboxPolicy().check(
        ToolCall("c", "future_readonly_tool", {}), ctx))
    assert decision.allowed


def test_runtime_auto_approve_handles_ask_but_still_respects_deny(tmp_path):
    ctx = ToolContext(
        workspace_root=tmp_path,
        runtime=RuntimeSnapshot(permission_mode=PermissionMode.AUTO_APPROVE),
        tool_descriptor=ToolDescriptor(
            source=ToolSource.MCP, mcp_server="catalog", read_only=True),
    )
    policy = SandboxPolicy(approver=None)
    assert run(policy.check(ToolCall("m", "catalog__search", {}), ctx)).allowed

    denied = run(policy.check(
        ToolCall("d", "run_command", {"command": "dd if=/dev/zero of=x"}), ctx))
    assert not denied.allowed


def test_program_allow_does_not_bypass_command_risk_for_interpreters(tmp_path):
    policy = SandboxPolicy(approver=ScriptedApprover("no"))
    policy.rules.add_program("python")
    ctx = ToolContext(
        workspace_root=tmp_path,
        tool_descriptor=ToolDescriptor(read_only=False),
    )
    decision = run(policy.check(
        ToolCall("p", "run_command", {"command": "python script.py"}), ctx))
    assert decision.allowed is False
    assert policy.approver.calls


def test_plugin_read_only_hint_does_not_pass_local_read_only_mode(tmp_path):
    ctx = ToolContext(
        workspace_root=tmp_path,
        runtime=RuntimeSnapshot(permission_mode=PermissionMode.READ_ONLY),
        tool_descriptor=ToolDescriptor(
            source=ToolSource.PLUGIN, plugin_name="demo", read_only=True),
    )
    decision = run(SandboxPolicy().check(
        ToolCall("p", "plugin__demo__echo", {}), ctx))
    assert decision.allowed is False
    assert "禁止有副作用" in decision.reason


def test_read_only_mode_denies_network_tools(tmp_path):
    ctx = ToolContext(
        workspace_root=tmp_path,
        runtime=RuntimeSnapshot(permission_mode=PermissionMode.READ_ONLY),
        tool_descriptor=ToolDescriptor(read_only=True),
    )
    decision = run(SandboxPolicy().check(
        ToolCall("w", "web_fetch", {"url": "https://example.test"}), ctx))
    assert decision.allowed is False
    assert "含网络" in decision.reason


def test_no_sandbox_still_enforces_read_only_policy(tmp_path):
    from krelcode.scheduling.bootstrap.composition import build_parser, build_policy
    from krelcode.core.events import EventBus

    args = build_parser().parse_args([
        "--mock", "--workspace", str(tmp_path), "--no-sandbox",
    ])
    policy = build_policy(
        args, tmp_path, EventBus(), approver=ScriptedApprover("yes"))
    ctx = ToolContext(
        workspace_root=tmp_path,
        runtime=RuntimeSnapshot(permission_mode=PermissionMode.READ_ONLY),
        tool_descriptor=ToolDescriptor(read_only=False),
    )
    decision = run(policy.check(
        ToolCall("w", "write_file", {"path": "x.txt", "content": "x"}), ctx))
    assert decision.allowed is False
    assert "禁止有副作用" in decision.reason


def test_console_approver_redacts_command_secrets(tmp_path, monkeypatch, capsys):
    from krelcode.interfaces.ui.approval import make_console_approver

    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    approver = make_console_approver()
    answer = run(approver(
        ToolCall("c", "run_command", {"command": "curl -H 'x: sk-abcdefgh12345678'"}),
        "token=supersecret",
    ))
    output = capsys.readouterr().out
    assert answer == "no"
    assert "sk-abcdefgh12345678" not in output
    assert "supersecret" not in output


def test_allow_rules_are_saved_private(tmp_path):
    path = tmp_path / ".krelcode" / "allow_rules.json"
    rules = AllowRules(path, workspace_root=tmp_path)
    assert rules.add_program("pytest")
    assert path.is_file()
    assert path.stat().st_mode & 0o777 == 0o600


def test_readonly_shell_loop_allowed_without_approval(ctx):
    approver = ScriptedApprover()
    policy = SandboxPolicy(approver=approver)
    command = (
        "echo counts; for d in a b; do printf '%s: ' \"$d\"; "
        "find \"$d\" -type f | wc -l; done")
    decision = run(policy.check(tc(command=command), ctx))
    assert decision.allowed and approver.calls == []


def test_sandbox_denial_is_rejected_before_approval(tmp_path):
    from krelcode.execution.safety.sandbox import ExecutionSandbox

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".krelcode").mkdir()
    sandbox = ExecutionSandbox(
        workspace, backend="static", network=False)
    context = ToolContext(workspace_root=workspace, sandbox=sandbox)
    approver = ScriptedApprover("yes")
    policy = SandboxPolicy(approver=approver)
    decision = run(policy.check(tc(
        command="python3 script.py .krelcode/state"), context))
    assert not decision.allowed
    assert "无需审批" in decision.reason
    assert "敏感路径" in decision.reason
    assert approver.calls == []
