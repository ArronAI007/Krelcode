"""krelcode doctor：环境自检（离线、快速、不发起网络请求）。

检查项：
- Python 版本（>=3.11，tomllib/zoneinfo 依赖）
- provider API key（OPENAI/ANTHROPIC/GEMINI，脱敏显示；一个都没有 → warn）
- 默认 provider 可解析（resolve_settings 不报 ConfigError）
- 配置文件（显式 --config 必须存在且可解析；缺省探测报告命中的文件）
- git 可用性 + 工作区是否仓库 + 当前分支
- 工作区可写性（.krelcode 状态目录可创建）
- 运行时 Sandbox 后端（OS 隔离可用性；static 降级明确警告）
- MCP 服务器：stdio → 命令存在性（which/路径）；url → 仅提示（不联网）
- 企业策略：managed 层解析、权限 ceiling、企业 SSO 与独立审计链状态

状态：ok(✓) / warn(⚠ 不阻断) / fail(✗ 影响使用)。exit code：有 fail → 1。
"""
from __future__ import annotations

from .core.layout import WorkspaceLayout

import os
import shutil
import stat
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from krelcode.decision.agent.pricing import match_context_window
from .config import DEFAULT_PATHS, ConfigBundle
from krelcode.decision.llm.registry import API_KEY_ENV, PROVIDERS, resolve_settings
from krelcode.execution.safety.sandbox import ExecutionSandbox, SandboxError
from krelcode.execution.safety.sandbox_degradation import degradation_reason, is_degraded, removed_backend_reason
from .core.process import process_isolation_kwargs

STATUS_OK = "ok"
STATUS_WARN = "warn"
STATUS_FAIL = "fail"
SYMBOLS = {STATUS_OK: "✓", STATUS_WARN: "⚠", STATUS_FAIL: "✗"}


@dataclass(frozen=True)


class CheckResult:
    name: str
    status: str
    detail: str


def mask_key(key: str) -> str:
    if len(key) > 12:
        return key[:6] + "…" + key[-4:]
    return "…"


# -- 各检查项（纯函数，全部可单测） -----------------------------------------------------------


def check_python() -> CheckResult:
    v = sys.version_info
    version_str = f"{v.major}.{v.minor}.{v.micro}"
    if (v.major, v.minor) >= (3, 11):
        return CheckResult("Python 版本", STATUS_OK, version_str)
    return CheckResult("Python 版本", STATUS_FAIL,
                       f"{version_str}（需要 >= 3.11，tomllib/zoneinfo 依赖）")


def _key_env_for(provider: str, config: Dict[str, Any]) -> str:
    """返回 provider 预期读取的 key 环境变量名（优先 config 的 api_key_env）。"""
    section = (config.get("providers") or {}).get(provider) or {}
    return str(section.get("api_key_env") or API_KEY_ENV.get(provider, ""))


def check_provider_keys(config: Optional[Dict[str, Any]] = None) -> CheckResult:
    config = config or {}
    # 默认 provider 经 resolve_settings 解析：尊重 config 的 api_key / api_key_env
    # （例如 [providers.openai] api_key_env = "DEEPSEEK_API_KEY"）。
    try:
        settings = resolve_settings(config=config)
    except Exception:
        settings = None

    if settings is not None and settings.api_key:
        return CheckResult("Provider API key", STATUS_OK,
                           f"{settings.provider}(key={mask_key(settings.api_key)})")

    found, missing = [], []
    default_provider = settings.provider if settings is not None else "openai"
    # 默认 provider 的预期 env（含自定义 api_key_env，避免误报「未设置」）
    env_name = _key_env_for(default_provider, config)
    if env_name:
        key = os.environ.get(env_name)
        if key:
            found.append(f"{default_provider}({env_name}={mask_key(key)})")
        else:
            missing.append(env_name)
    # 其余标准 provider env（任一有 key 也算可用信号）
    for provider, env in API_KEY_ENV.items():
        if not env or provider == default_provider:
            continue
        key = os.environ.get(env)
        if key:
            found.append(f"{provider}({env}={mask_key(key)})")
        else:
            missing.append(env)

    if found:
        return CheckResult("Provider API key", STATUS_OK, "、".join(found))
    missing_uniq = list(dict.fromkeys(m for m in missing if m))
    return CheckResult("Provider API key", STATUS_WARN,
                       f"未设置任何 key（{', '.join(missing_uniq)}）；只能用 --mock")


def check_default_provider(config: Dict[str, Any]) -> CheckResult:
    try:
        settings = resolve_settings(config=config)
    except Exception as e:
        return CheckResult("默认 provider", STATUS_FAIL, f"{type(e).__name__}: {e}")
    provider_cls = PROVIDERS.get(settings.provider)
    model = settings.model or getattr(provider_cls, "DEFAULT_MODEL", None)
    detail = f"{settings.provider}"
    if model:
        detail += f" / {model}"
        window = match_context_window(model)
        if window:
            detail += f"（上下文 {window // 1000}k，压缩预算 {int(window * 0.75) // 1000}k）"
    if settings.api_key:
        detail += f"（key {mask_key(settings.api_key)}）"
    return CheckResult("默认 provider", STATUS_OK, detail)


def check_config(explicit_path: Optional[Path]) -> CheckResult:
    if explicit_path is not None:
        if not explicit_path.is_file():
            return CheckResult("配置文件", STATUS_FAIL, f"指定的文件不存在: {explicit_path}")
        try:
            with open(explicit_path, "rb") as f:
                tomllib.load(f)
            return CheckResult("配置文件", STATUS_OK, f"{explicit_path}（解析成功）")
        except (tomllib.TOMLDecodeError, OSError) as e:
            return CheckResult("配置文件", STATUS_FAIL, f"{explicit_path} 解析失败: {e}")
    for candidate in DEFAULT_PATHS:
        if candidate.is_file():
            try:
                with open(candidate, "rb") as f:
                    tomllib.load(f)
                return CheckResult("配置文件", STATUS_OK, f"使用 {candidate}")
            except (tomllib.TOMLDecodeError, OSError) as e:
                return CheckResult("配置文件", STATUS_FAIL, f"{candidate} 解析失败: {e}")
    return CheckResult("配置文件", STATUS_WARN,
                       "未找到 krelcode.toml / ~/.krelcode/config.toml（用默认值；krelcode init 可生成模板）")


def check_config_layers(bundle: ConfigBundle) -> CheckResult:
    """Validate the effective user/project/local/managed layer set."""
    explicit_missing = any(
        layer.scope == "explicit" and not layer.exists
        for layer in bundle.layers
    )
    if explicit_missing:
        path = next(
            layer.path for layer in bundle.layers
            if layer.scope == "explicit" and not layer.exists)
        return CheckResult("配置文件", STATUS_FAIL, f"指定的文件不存在: {path}")
    if bundle.errors:
        detail = "；".join(
            f"{layer.scope} {layer.path}: {layer.error}"
            for layer in bundle.errors)
        return CheckResult("配置文件", STATUS_FAIL, detail)
    sources = bundle.sources
    if not sources:
        return CheckResult(
            "配置文件", STATUS_WARN,
            "未找到 user/project/local/managed 配置（使用默认值）")
    detail = " → ".join(
        f"{layer.scope}:{layer.path}"
        for layer in bundle.layers if layer.exists)
    return CheckResult("配置文件", STATUS_OK, f"解析成功（{detail}）")


def check_enterprise_policy(
    config: Dict[str, Any],
    config_bundle: Optional[ConfigBundle] = None,
) -> CheckResult:
    """Validate managed policy without trusting project/user overrides."""
    from krelcode.decision.enterprise.policy import load_enterprise_policy

    try:
        policy = load_enterprise_policy(config, config_bundle=config_bundle)
    except Exception as exc:
        return CheckResult("企业策略", STATUS_FAIL, f"{type(exc).__name__}: {exc}")
    if not policy.enabled:
        return CheckResult("企业策略", STATUS_OK, "未启用（向后兼容）")
    detail = (
        f"organization={policy.organization or '-'} "
        f"policy={policy.policy_version or '-'} "
        f"max_mode={policy.max_permission_mode.value} "
        f"auto_approve={'on' if policy.allow_auto_approve else 'off'} "
        f"no_sandbox={'on' if policy.allow_no_sandbox else 'off'} "
        f"telemetry={'on' if policy.allow_telemetry else 'off'}"
    )
    return CheckResult("企业策略", STATUS_OK, detail)


def _private_mode_warning(path: Path) -> str:
    try:
        if not path.exists():
            return ""
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError as exc:
        return f"{path.name} 权限读取失败: {type(exc).__name__}"
    if mode & 0o077:
        return f"{path.name} 权限过宽({oct(mode)})"
    return ""


def check_telemetry(
    config: Dict[str, Any],
    config_bundle: Optional[ConfigBundle] = None,
) -> CheckResult:
    """Check consent, queue bounds and managed policy without network access."""
    from krelcode.decision.enterprise.policy import load_enterprise_policy
    from krelcode.observability.telemetry import TelemetryConfig, TelemetryConfigError, TelemetryPreferenceStore, TelemetryRuntime, TelemetryStoreError

    section = config.get("telemetry") or {}
    if not isinstance(section, Mapping):
        return CheckResult(
            "匿名遥测", STATUS_FAIL, "[telemetry] 必须是 TOML table")
    try:
        policy = load_enterprise_policy(config, config_bundle=config_bundle)
        telemetry_config = TelemetryConfig.from_mapping(section)
        # from_mapping deliberately fails closed. Doctor performs a second,
        # explicit consent read so malformed/symlinked consent is observable.
        TelemetryPreferenceStore(telemetry_config.preferences_path).load()
        runtime = TelemetryRuntime(
            telemetry_config,
            provider="cli",
            model="doctor",
            run_mode="doctor",
            policy_allowed=policy.allow_telemetry,
        )
        status = runtime.status()
    except (TelemetryConfigError, TelemetryStoreError, OSError, ValueError) as exc:
        return CheckResult("匿名遥测", STATUS_FAIL, str(exc))
    if not policy.allow_telemetry:
        return CheckResult(
            "匿名遥测", STATUS_OK,
            "managed 策略禁止（off；content_collection=never）")
    if status["last_error"]:
        return CheckResult("匿名遥测", STATUS_FAIL, status["last_error"])
    if not status["effective_enabled"]:
        reason = (
            "sample_rate=0" if status["sample_rate"] <= 0
            else "默认关闭，需显式 krelcode telemetry enable"
        )
        return CheckResult(
            "匿名遥测", STATUS_OK,
            f"off（{reason}；content_collection=never）")
    if status["mode"] == "remote" and not status["endpoint_configured"]:
        return CheckResult("匿名遥测", STATUS_FAIL, "remote 模式缺少 HTTPS endpoint")
    queue = status["queue"]
    if not queue["valid"] or queue["error"]:
        return CheckResult(
            "匿名遥测", STATUS_FAIL,
            f"queue 不可用: {queue['error'] or 'invalid'}")
    permission_warnings = [
        warning
        for warning in (
            _private_mode_warning(Path(queue["path"])),
            _private_mode_warning(Path(status["queue"]["path"]).parent),
        )
        if warning
    ]
    if permission_warnings:
        return CheckResult(
            "匿名遥测", STATUS_WARN, "；".join(dict.fromkeys(permission_warnings)))
    return CheckResult(
        "匿名遥测", STATUS_OK,
        f"mode={status['mode']} · queue={queue['events']} events/"
        f"{queue['bytes']} bytes · retention={status['retention_days']}d · "
        "content_collection=never")


def check_audit(
    config: Dict[str, Any],
    workspace: Path,
    config_bundle: Optional[ConfigBundle] = None,
) -> CheckResult:
    from krelcode.decision.enterprise.audit import AuditConfig, AuditError, verify_audit_file
    from krelcode.decision.enterprise.policy import load_enterprise_policy

    try:
        policy = load_enterprise_policy(config, config_bundle=config_bundle)
        audit = AuditConfig.from_mapping(policy.audit, workspace=workspace)
    except Exception as exc:
        return CheckResult("企业审计", STATUS_FAIL, f"{type(exc).__name__}: {exc}")
    if not audit.enabled:
        return CheckResult("企业审计", STATUS_OK, "未启用")
    if audit.mode == "hmac":
        if not audit.hmac_key_env or not os.environ.get(audit.hmac_key_env):
            return CheckResult(
                "企业审计", STATUS_FAIL,
                f"HMAC 模式缺少环境变量 {audit.hmac_key_env or '(未配置)'}")
    parent = audit.path.parent
    try:
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        return CheckResult("企业审计", STATUS_FAIL, f"目录不可创建: {parent}: {exc}")
    if not os.access(parent, os.W_OK):
        return CheckResult("企业审计", STATUS_FAIL, f"目录不可写: {parent}")
    if audit.path.is_file():
        key = None
        if audit.mode == "hmac" and audit.hmac_key_env:
            key = os.environ.get(audit.hmac_key_env, "").encode("utf-8") or None
        result = verify_audit_file(audit.path, hmac_key=key)
        if not result.valid:
            return CheckResult(
                "企业审计", STATUS_FAIL,
                f"{audit.path}: {result.first_error}")
        return CheckResult(
            "企业审计", STATUS_OK,
            f"{audit.path}（{audit.mode}，{result.records} records，链完整）")
    state = "required" if audit.required else "optional"
    return CheckResult(
        "企业审计", STATUS_OK if audit.required else STATUS_WARN,
        f"{audit.path}（{audit.mode}，{state}，尚未创建）")


def check_sso(
    config: Dict[str, Any],
    config_bundle: Optional[ConfigBundle] = None,
) -> CheckResult:
    from krelcode.decision.enterprise.auth import AuthError, OIDCClient, load_sso_config
    from krelcode.decision.enterprise.policy import load_enterprise_policy

    try:
        policy = load_enterprise_policy(config, config_bundle=config_bundle)
        sso = load_sso_config(policy)
        if not sso.enabled:
            if policy.require_sso:
                return CheckResult("企业 SSO", STATUS_FAIL, "策略要求 SSO 但未配置")
            return CheckResult("企业 SSO", STATUS_OK, "未启用")
        status = OIDCClient(sso).status()
    except Exception as exc:
        return CheckResult("企业 SSO", STATUS_FAIL, f"{type(exc).__name__}: {exc}")
    if status.authenticated:
        subject = status.principal.subject if status.principal else "-"
        return CheckResult(
            "企业 SSO", STATUS_OK,
            f"已认证 subject={subject} source={status.source}")
    if policy.require_sso:
        return CheckResult("企业 SSO", STATUS_FAIL, status.reason or "未认证")
    return CheckResult("企业 SSO", STATUS_WARN, status.reason or "未认证")


def check_git(workspace: Path) -> CheckResult:
    if shutil.which("git") is None:
        return CheckResult("git", STATUS_WARN, "git 不可用（git 快照与 --auto-commit 将失效）")
    try:
        proc = subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=5,
            **process_isolation_kwargs())
    except (OSError, subprocess.TimeoutExpired) as e:
        return CheckResult("git", STATUS_WARN, f"git 执行失败: {e}")
    if proc.returncode != 0:
        return CheckResult("git", STATUS_WARN, f"{workspace} 不是 git 仓库（上下文注入无 git 信息）")
    branch_proc = subprocess.run(
        ["git", "-C", str(workspace), "symbolic-ref", "--short", "HEAD"],
        capture_output=True, text=True, timeout=5,
        **process_isolation_kwargs())
    branch = branch_proc.stdout.strip() or "(无提交)"
    return CheckResult("git", STATUS_OK, f"仓库就绪，当前分支: {branch}")


def check_workspace_writable(workspace: Path) -> CheckResult:
    try:
        workspace.mkdir(parents=True, exist_ok=True)
        state_dir = WorkspaceLayout.for_workspace(workspace).root
        state_dir.mkdir(parents=True, exist_ok=True)
        probe = state_dir / ".doctor-probe"
        probe.write_text("x", encoding="utf-8")
        probe.unlink()
        return CheckResult("工作区可写", STATUS_OK, str(workspace))
    except OSError as e:
        return CheckResult("工作区可写", STATUS_FAIL, f"{workspace}: {e}")


def check_task_state(workspace: Path) -> CheckResult:
    """Report whether persisted task state can be resumed by this build."""
    from krelcode.scheduling.runtime.execution.task_state_maintenance import inspect_task_state

    directory = WorkspaceLayout.for_workspace(workspace).runtime_task_state_dir
    inspection = inspect_task_state(directory)
    if not inspection.total:
        return CheckResult("任务状态", STATUS_OK, "无持久化任务状态")
    if inspection.ok and not inspection.migratable:
        return CheckResult(
            "任务状态", STATUS_OK,
            f"{inspection.readable} 个可恢复")
    if inspection.ok:
        return CheckResult(
            "任务状态", STATUS_WARN,
            f"{len(inspection.migratable)}/{inspection.total} 个由旧版本写入，"
            "加载时会重算契约身份（不影响恢复）；"
            "运行 `krelcode doctor --migrate-task-state` 将迁移落盘")
    return CheckResult(
        "任务状态", STATUS_FAIL,
        f"{len(inspection.issues)}/{inspection.total} 个无法读取"
        f"（{inspection.reason_summary()}）；"
        "运行 `krelcode doctor --quarantine-stale-state` 隔离旧状态")


def migrate_task_state(workspace: Path) -> tuple[str, ...]:
    """Persist identity-only migrations for records written by older builds."""
    from krelcode.scheduling.runtime.execution.task_state_maintenance import migrate_task_state as _run

    directory = WorkspaceLayout.for_workspace(workspace).runtime_task_state_dir
    return _run(directory)


def quarantine_stale_task_state(workspace: Path) -> tuple[str, ...]:
    """Move task records this build cannot read into a timestamped backup."""
    from krelcode.scheduling.runtime.execution.task_state_maintenance import quarantine_task_state

    directory = WorkspaceLayout.for_workspace(workspace).runtime_task_state_dir
    return quarantine_task_state(directory)


def check_sandbox(config: Optional[Dict[str, Any]] = None) -> CheckResult:
    config = config or {}
    section = config.get("sandbox") or {}
    if not isinstance(section, dict):
        return CheckResult("运行时 Sandbox", STATUS_FAIL, "[sandbox] 必须是 TOML table")
    backend = str(section.get("backend", "auto"))
    network = bool(section.get("network", False))
    install_paths = section.get("user_install_paths") or section.get("install_paths") or ()
    if isinstance(install_paths, str):
        install_paths = [install_paths]
    removed = removed_backend_reason(backend)
    if removed:
        return CheckResult("运行时 Sandbox", STATUS_FAIL, removed)
    try:
        sandbox = ExecutionSandbox(
            Path.cwd(),
            backend=backend,
            network=network,
            allow_user_install=bool(section.get("user_install", True)),
            install_network=bool(section.get("install_network", True)),
            user_install_roots=tuple(Path(path) for path in install_paths),
        )
    except SandboxError as e:
        return CheckResult("运行时 Sandbox", STATUS_FAIL, str(e))
    capabilities = sandbox.capabilities
    state = (
        f"network={'on' if sandbox.network else 'off'} "
        f"user-install={'on' if sandbox.allow_user_install else 'off'} "
        f"install-network={'on' if sandbox.install_network else 'off'}"
    )
    backend = (
        f"{sandbox.backend}（requested={sandbox.requested_backend}，已降级）"
        if is_degraded(sandbox)
        else sandbox.backend
    )
    platform = (
        f"platform={capabilities.platform} "
        f"shell={capabilities.shell_dialect} backend={backend} {state}"
    )
    if sandbox.backend == "static":
        return CheckResult(
            "运行时 Sandbox", STATUS_WARN,
            f"{platform}（仅静态护栏；无 OS 文件/网络隔离；进程树统一终止）"
            + (f"；{degradation_reason(sandbox)}" if is_degraded(sandbox) else ""))
    isolation = (
        "OS 文件/网络隔离"
        if capabilities.filesystem_isolation and capabilities.network_isolation
        else "OS 文件隔离；网络已显式允许"
    )
    return CheckResult(
        "运行时 Sandbox", STATUS_OK,
        f"{platform}（{isolation}；进程树统一终止）")


def check_mcp_servers(config: Dict[str, Any]) -> List[CheckResult]:
    results: List[CheckResult] = []
    servers: Dict[str, Any] = config.get("mcp_servers") or {}
    for name, spec in servers.items():
        if not isinstance(spec, dict):
            results.append(CheckResult(f"MCP {name}", STATUS_FAIL, "配置不是表（table）"))
            continue
        command = spec.get("command")
        url = spec.get("url")
        if command:
            cmd_str = str(command)
            exists = (Path(cmd_str).is_file() if os.sep in cmd_str
                      else shutil.which(cmd_str) is not None)
            if exists:
                results.append(CheckResult(f"MCP {name}", STATUS_OK, f"命令存在: {cmd_str}"))
            else:
                results.append(CheckResult(f"MCP {name}", STATUS_FAIL, f"命令不存在: {cmd_str}"))
        elif url:
            results.append(CheckResult(f"MCP {name}", STATUS_WARN,
                                       f"{url}（doctor 不联网，启动时实际连接）"))
        else:
            results.append(CheckResult(f"MCP {name}", STATUS_FAIL, "缺少 command 或 url"))
    return results


# -- 汇总 -------------------------------------------------------------------------------------------


def run_all_checks(
    workspace: Path,
    config: Dict[str, Any],
    config_path: Optional[Path] = None,
    *,
    config_bundle: Optional[ConfigBundle] = None,
) -> List[CheckResult]:
    results = [
        check_python(),
        check_provider_keys(config),
        check_default_provider(config),
        (check_config_layers(config_bundle)
         if config_bundle is not None else check_config(config_path)),
        check_git(workspace),
        check_workspace_writable(workspace),
        check_task_state(workspace),
        check_sandbox(config),
        check_enterprise_policy(config, config_bundle),
        check_telemetry(config, config_bundle),
        check_audit(config, workspace, config_bundle),
        check_sso(config, config_bundle),
    ]
    results.extend(check_mcp_servers(config))
    return results


def format_report(results: List[CheckResult]) -> str:
    lines = ["Krelcode 环境诊断", "=" * 40]
    for r in results:
        lines.append(f" {SYMBOLS[r.status]} {r.name}: {r.detail}")
    counts = {s: sum(1 for r in results if r.status == s) for s in (STATUS_OK, STATUS_WARN, STATUS_FAIL)}
    lines.append("=" * 40)
    lines.append(f"共 {len(results)} 项：{counts[STATUS_OK]} 通过 / "
                 f"{counts[STATUS_WARN]} 警告 / {counts[STATUS_FAIL]} 失败")
    return "\n".join(lines)


def exit_code(results: List[CheckResult]) -> int:
    return 1 if any(r.status == STATUS_FAIL for r in results) else 0


def _summarize(action: str, names: tuple[str, ...], *, none: str) -> str:
    if not names:
        return none
    preview = ", ".join(names[:5]) + (" …" if len(names) > 5 else "")
    return f"{action} {len(names)} 个任务状态：{preview}"


def maybe_maintain_task_state(
    workspace: Path,
    args: Any,
) -> tuple[str, ...]:
    """Run the requested task-state maintenance and return printable lines.

    Migration runs first so an identity-only record is never quarantined.
    """
    migrate = bool(getattr(args, "migrate_task_state", False))
    quarantine = bool(getattr(args, "quarantine_stale_state", False))
    lines: list[str] = []
    if migrate:
        lines.append(_summarize(
            "已迁移", migrate_task_state(workspace),
            none="没有需要迁移的任务状态。"))
    if quarantine:
        lines.append(_summarize(
            "已隔离", quarantine_stale_task_state(workspace),
            none="没有需要隔离的任务状态。"))
    return tuple(lines)


def check_session_history(path: Path) -> CheckResult:
    """报告一个会话文件的协议合法性与修复需求（只读，不改文件）。

    对应 ``docs/request-lifecycle.md`` §7 的"载入即修复"：
    用户需要知道"能不能直接 resume"，而不是在首个请求里收到 provider 的 400。
    """
    from .core.messages import repair_history, unpaired_tool_calls
    from krelcode.state.session.session_files import load_history_report

    target = Path(path).expanduser()
    if not target.is_file():
        return CheckResult("会话历史", STATUS_FAIL, f"文件不存在: {target}")
    try:
        messages, report = load_history_report(target, repair=False)
    except (OSError, ValueError) as exc:
        return CheckResult("会话历史", STATUS_FAIL, f"无法读取 {target}: {exc}")
    unpaired = unpaired_tool_calls(messages)
    if unpaired:
        return CheckResult(
            "会话历史", STATUS_FAIL,
            f"{target.name}: {unpaired} 个 tool call 缺少配对结果（resume 会被 "
            f"provider 拒绝）；运行 `krelcode doctor --repair-session {target} "
            "--apply` 修复")
    if report.dropped_records:
        return CheckResult(
            "会话历史", STATUS_WARN,
            f"{target.name}: 已跳过 {report.dropped_records} 条损坏记录；"
            "载入时会提示，可继续使用")
    return CheckResult("会话历史", STATUS_OK, f"{target.name}: 协议合法")


def repair_session_file(path: Path, *, apply: bool) -> tuple[str, ...]:
    """按尾部截断修复会话历史；默认 dry-run，``apply`` 才写回并留备份。"""
    import json
    import time as _time

    from .core.codec import history_to_dicts
    from .core.messages import repair_history
    from krelcode.state.session.session_files import load_history_report

    target = Path(path).expanduser()
    if not target.is_file():
        return (f"会话文件不存在: {target}",)
    if target.suffix.lower() == ".json":
        return ("原生 .json 会话不支持就地修复；请用 --resume 载入后再落盘",)
    messages, report = load_history_report(target)
    if not report.repaired:
        return ("会话历史已合法，无需修复。",)
    plan = "、".join(report.detail) or "无"
    if not apply:
        return (
            f"[dry-run] {target}: 将{plan}",
            "  加 --apply 才会写回（写回前自动备份 .bak-<时间戳>）",
        )

    raw_lines = target.read_text(encoding="utf-8").splitlines()
    last_history = -1
    damaged = 0
    for index, line in enumerate(raw_lines):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except json.JSONDecodeError:
            damaged += 1
            continue
        if record.get("type") == "history":
            last_history = index
    if last_history < 0:
        return (f"{target}: 没有可修复的 history 快照",)

    record = json.loads(raw_lines[last_history].strip())
    record["messages"] = history_to_dicts(messages)
    raw_lines[last_history] = json.dumps(record, ensure_ascii=False)
    # 快照之后的残行（多半是被中断写坏的尾巴）不可达，一并丢掉；
    # 快照之前的残行保持原样（那是别人的证据，不允许静默改写）。
    tail_dropped = 0
    keep = raw_lines[:last_history + 1]
    for line in raw_lines[last_history + 1:]:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            json.loads(stripped)
        except json.JSONDecodeError:
            tail_dropped += 1
            continue
        keep.append(line)
    if tail_dropped:
        damaged = max(0, damaged - tail_dropped)
    raw_lines = keep

    backup = target.with_suffix(
        target.suffix + f".bak-{_time.strftime('%Y%m%d-%H%M%S')}")
    backup.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")
    target.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")
    lines = [f"已修复 {target}: {plan}", f"  备份: {backup.name}"]
    if tail_dropped:
        lines.append(f"  丢弃 {tail_dropped} 条快照之后的残行")
    if damaged:
        lines.append(f"  仍跳过 {damaged} 条无法解析的记录（未改写）")
    return tuple(lines)


def session_maintenance(args: Any) -> tuple[tuple[str, ...], tuple[CheckResult, ...]]:
    """处理 ``--check-session`` / ``--repair-session``，返回待打印行与检查结果。

    放在这里而不是 CLI：``entrypoints/main.py`` 已到 800 行上限，且"会话协议
    检查"本来就是 doctor 的职责。
    """
    lines: list[str] = []
    results: list[CheckResult] = []
    check_path = getattr(args, "check_session", None)
    repair_path = getattr(args, "repair_session", None)
    if check_path:
        results.append(check_session_history(Path(check_path)))
    if repair_path:
        lines.extend(repair_session_file(
            Path(repair_path), apply=bool(getattr(args, "apply", False))))
        results.append(check_session_history(Path(repair_path)))
    return tuple(lines), tuple(results)


def check_runtime(workspace: Path) -> CheckResult:
    """只读持久化视图的运行时快照（``source=persisted``）。

    doctor 是独立进程，没有 live runtime：能报持久化任务分布与待对账清单，
    内存段（租约/公平性/投递健康/降级/子代理）显式报"不可用"而不是 0。
    """
    from .core.layout import WorkspaceLayout as _Layout
    from .contracts.runtime_snapshot import SnapshotSource
    from krelcode.scheduling.runtime.execution.runtime_snapshot import persisted_snapshot

    directory = _Layout.for_workspace(workspace).runtime_task_state_dir
    snapshot = persisted_snapshot(directory)
    tasks = snapshot.tasks
    reconcile = snapshot.reconcile
    assert snapshot.source is SnapshotSource.PERSISTED
    by_status = dict(tasks.by_status) if tasks is not None else {}
    pending = reconcile.pending_count if reconcile is not None else 0
    if not by_status and not pending:
        return CheckResult("运行时快照", STATUS_OK, "无持久化任务状态（source=persisted）")
    broken = by_status.get("failed", 0) + by_status.get("cancelling", 0)
    detail = (
        f"source=persisted · 任务 {sum(by_status.values())} 个"
        f"（{', '.join(f'{k}={v}' for k, v in sorted(by_status.items()))}）"
        f" · 待对账 {pending} 个"
    )
    if pending:
        ids = ", ".join(item.task_id for item in (reconcile.pending if reconcile else ())[:5])
        detail += f"（{ids}；运行中的 daemon 启动时会收口，或用 /status 看 live 视图）"
    return CheckResult(
        "运行时快照", STATUS_WARN if (broken or pending) else STATUS_OK, detail)


def runtime_maintenance(args: Any) -> tuple[tuple[str, ...], tuple[CheckResult, ...]]:
    """处理 ``doctor --runtime``（把分派留在 doctor，CLI 维持 ≤800 行）。"""
    if not bool(getattr(args, "runtime", False)):
        return (), ()
    workspace = Path(getattr(args, "workspace", ".")).expanduser().resolve()
    # 只回结果：报告由 format_report 统一输出，避免同一行打印两次。
    return (), (check_runtime(workspace),)
