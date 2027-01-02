"""Sandbox resource ceilings, egress allowlists and container wrapping."""

from __future__ import annotations

from krelcode.core.layout import WorkspaceLayout
import base64
import os
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import (
    Callable, Iterable, List, Mapping, Optional, Sequence, Tuple, cast,
)

from krelcode.contracts.environment import (
    ContainerSessionPolicy,
    ContainerSessionRef,
    ContainerSessionState,
    stale_container_sessions,
)
from krelcode.contracts.governance import SandboxResourceLimits
from krelcode.core.process import (
    ProcessIsolationKwargs,
    ProcessPlatform,
    current_process_platform,
)
from .sandbox_environment import container_network_plan


class SandboxRuntimePolicy:
    """Translate Sandbox policy into process/container launch controls."""

    # 临时存储配额扫描的复用窗口：配额是资源上限而非安全边界，允许最多
    # 滞后这么久（秒）。目录树大（pip/npm/go cache 上万文件）时避免每条命令
    # 都做全量 stat；超限结果永不缓存。
    storage_scan_ttl_seconds: float = 1.0

    def __init__(
        self,
        resource_limits: SandboxResourceLimits,
        *,
        allowed_domains: Iterable[str] = (),
        container_image: str = "python:3.12-slim",
    ) -> None:
        self.resource_limits = resource_limits
        self.allowed_domains = tuple(dict.fromkeys(
            str(item).strip().lower()
            for item in allowed_domains
            if str(item).strip()
        ))
        self.container_image = str(container_image or "python:3.12-slim")
        self._storage_scan: Optional[Tuple[Path, float, int]] = None

    @property
    def file_limit_mb(self) -> Optional[int]:
        """单文件写入上限：max_file_mb 优先，缺省回退 storage_mb。"""
        return (
            self.resource_limits.max_file_mb
            if self.resource_limits.max_file_mb is not None
            else self.resource_limits.storage_mb
        )

    def process_kwargs(
        self,
        platform: ProcessPlatform,
    ) -> ProcessIsolationKwargs:
        kwargs = dict(platform.subprocess_kwargs())
        preexec = self._resource_preexec(platform)
        if preexec is not None:
            kwargs["preexec_fn"] = preexec
        return cast(ProcessIsolationKwargs, kwargs)

    def egress_violation(self, command: str) -> Optional[str]:
        """命令文本级 best-effort 域名检查（不是强制 egress 边界）。

        只在命令行文本里正则提取 http(s) URL 做 allowlist 匹配；变量拼接、
        解释器内发起的网络都绕得过。真实网络边界依赖后端：`network=false`
        时 seatbelt/bubblewrap 断网、container `--network none`。
        """
        if not self.allowed_domains:
            return None
        urls = re.findall(r"https?://[^\s\"'`;|&)]+", command, re.IGNORECASE)
        for raw in urls:
            match = re.match(r"https?://([^/:?#]+)", raw, re.IGNORECASE)
            if match is None:
                continue
            host = match.group(1).lower().rstrip(".")
            if not any(
                host == allowed or host.endswith("." + allowed)
                for allowed in self.allowed_domains
            ):
                return f"网络目标域名不在 allowlist: {host}"
        return None

    def ensure_storage(self, workspace_root: Path) -> None:
        limit_mb = self.resource_limits.storage_mb
        if limit_mb is None:
            return
        limit_bytes = limit_mb * 1024 * 1024
        sandbox_dir = _layout(workspace_root).sandbox
        now = time.monotonic()
        cached = self._storage_scan
        if (
            cached is not None
            and cached[0] == sandbox_dir
            and now - cached[1] < self.storage_scan_ttl_seconds
        ):
            return
        used = _bounded_directory_size(sandbox_dir, limit_bytes=limit_bytes)
        if used > limit_bytes:
            self._storage_scan = None
            raise ValueError(
                f"Sandbox 临时存储已超过配额: {used} > {limit_bytes} bytes")
        self._storage_scan = (sandbox_dir, now, used)

    @staticmethod
    def _container_executable() -> str:
        executable = (
            shutil.which("docker")
            or shutil.which("podman")
            or shutil.which("nerdctl")
        )
        if not executable:
            raise ValueError("container backend 需要 docker、podman 或 nerdctl")
        return executable

    def verify_image_digest(
        self,
        image_reference: str,
        expected_digest: str,
        *,
        runner: Optional[Callable[[List[str], float], object]] = None,
        timeout: float = 30.0,
    ) -> str:
        digest = str(expected_digest or "").strip().lower()
        if not digest:
            return ""
        if not re.match(r"^sha256:[0-9a-f]{64}$", digest):
            raise ValueError("image_digest 必须是 sha256:<64 hex>")
        image = str(image_reference or self.container_image).strip()
        if not image:
            raise ValueError("image_reference 不能为空")
        executable = self._container_executable()
        argv = [executable, "image", "inspect", "--format",
                "{{.Id}} {{json .RepoDigests}}", image]
        run = runner or _run_container_cli
        result = run(argv, max(1.0, float(timeout)))
        exit_code = int(getattr(result, "exit_code", 1))
        stdout = str(getattr(result, "stdout", "") or "").lower()
        stderr = str(getattr(result, "stderr", "") or "")
        if exit_code != 0:
            raise ValueError(f"image inspect 失败: {stderr.strip()[:200]}")
        if digest not in stdout:
            raise ValueError(f"镜像 digest 不匹配: {image} != {digest}")
        return digest

    def container_session_run_argv(
        self,
        policy: ContainerSessionPolicy,
        *,
        platform: ProcessPlatform,
        network_allowed: bool = False,
        labels: Mapping[str, str] | None = None,
        entrypoint: Sequence[str] = ("sleep", "infinity"),
    ) -> List[str]:
        """Build argv that starts one task-scoped persistent container.

        The named workspace volume survives container removal, so a crashed or
        restarted task can recreate the container from policy/ref metadata and
        reattach the same filesystem state. No ``--rm`` is used.
        """
        if not policy.enabled:
            raise ValueError("container session policy 未启用")
        if not policy.container_name or not policy.workspace_volume:
            raise ValueError("container session 缺少 container_name/workspace_volume")
        executable = self._container_executable()
        limits = self.resource_limits
        mount = str(policy.workspace_mount or "/workspace")
        volume_source = (
            policy.workspace_bind_source or policy.workspace_volume)
        out = [
            executable,
            "run",
            "--detach",
            "--init",
            "--name",
            policy.container_name,
            "--label",
            "krelcode.managed=true",
            "--label",
            f"krelcode.session_id={policy.metadata.get('session_id', '')}",
            "--label",
            f"krelcode.task_id={policy.metadata.get('task_id', '')}",
            "--read-only",
            "--tmpfs",
            "/run:rw",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--workdir", mount,
            "--volume", f"{volume_source}:{mount}:rw",
        ]
        network_args, network_env, network_plan = container_network_plan(
            policy, network_allowed=network_allowed,
            default_allowed_domains=self.allowed_domains)
        out += network_args
        for key, value in sorted(network_env.items()):
            out += ["--env", f"{key}={value}"]
        out += ["--label", f"krelcode.network_mode={network_plan.get('mode', '')}"]
        if not platform.windows:
            out += ["--user", f"{os.getuid()}:{os.getgid()}"]
        if limits.memory_mb is not None:
            out += ["--memory", f"{limits.memory_mb}m"]
        if limits.process_limit is not None:
            out += ["--pids-limit", str(limits.process_limit)]
        if limits.cpu_seconds is not None:
            out += ["--ulimit", f"cpu={limits.cpu_seconds}"]
        if limits.storage_mb is not None:
            out += ["--tmpfs", f"/tmp:rw,size={limits.storage_mb}m"]
        file_limit_mb = self.file_limit_mb
        if file_limit_mb is not None:
            out += ["--ulimit", f"fsize={file_limit_mb * 1024 * 1024}"]
        for key, value in sorted((labels or {}).items()):
            out += ["--label", f"{key}={value}"]
        image = policy.image_reference or self.container_image
        if policy.image_digest:
            digest = policy.image_digest.lower()
            if not re.match(r"^sha256:[0-9a-f]{64}$", digest):
                raise ValueError("ContainerSessionPolicy.image_digest 格式非法")
            image = image.split("@", 1)[0] + "@" + digest
        out += [image, *entrypoint]
        return out

    def container_session_exec_argv(
        self,
        container_name: str,
        argv: Sequence[str],
        *,
        cwd: str = "/workspace",
        platform: ProcessPlatform,
        env: Optional[Mapping[str, str]] = None,
    ) -> List[str]:
        executable = self._container_executable()
        name = str(container_name or "").strip()
        if not name:
            raise ValueError("container session container_name 不能为空")
        out = [executable, "exec", "--workdir", str(cwd)]
        if not platform.windows:
            out += ["--user", f"{os.getuid()}:{os.getgid()}"]
        for key, value in sorted((env or {}).items()):
            out += ["--env", f"{key}={value}"]
        out += [name, *argv]
        return out

    def container_session_resume_argv(self, container_name: str) -> List[str]:
        executable = self._container_executable()
        name = str(container_name or "").strip()
        if not name:
            raise ValueError("container session container_name 不能为空")
        return [executable, "start", name]

    def container_session_stop_argv(self, container_name: str) -> List[str]:
        executable = self._container_executable()
        name = str(container_name or "").strip()
        if not name:
            raise ValueError("container session container_name 不能为空")
        return [executable, "stop", name]

    def container_session_cleanup_argv(
        self,
        container_name: str,
        workspace_volume: str = "",
        *,
        remove_volume: bool = False,
    ) -> List[List[str]]:
        executable = self._container_executable()
        name = str(container_name or "").strip()
        if not name:
            raise ValueError("container session container_name 不能为空")
        commands: List[List[str]] = [[executable, "rm", "-f", name]]
        volume = str(workspace_volume or "").strip()
        if remove_volume and volume:
            commands.append([executable, "volume", "rm", volume])
        return commands

    def container_session_inspect_argv(self, container_name: str) -> List[str]:
        executable = self._container_executable()
        name = str(container_name or "").strip()
        if not name:
            raise ValueError("container session container_name 不能为空")
        return [executable, "inspect", name]

    def container_argv(
        self,
        argv: Sequence[str],
        cwd: Path,
        *,
        workspace_root: Path,
        permission_profile: str,
        install_roots: Sequence[Path] = (),
        network_allowed: bool,
        platform: ProcessPlatform,
    ) -> List[str]:
        executable = self._container_executable()
        limits = self.resource_limits
        out = [
            executable,
            "run",
            "--rm",
            "--init",
            "--read-only",
            "--tmpfs",
            "/run:rw",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--network",
            "bridge" if network_allowed else "none",
            "--workdir",
            str(cwd),
            "--volume",
            f"{workspace_root}:{workspace_root}:rw",
        ]
        internal_state = Path(workspace_root) / ".krelcode"
        runtime = _layout(Path(workspace_root)).sandbox
        out += ["--tmpfs", str(internal_state)]
        if runtime.is_dir():
            out += ["--volume", f"{runtime}:{runtime}:rw"]
        if not platform.windows:
            out += ["--user", f"{os.getuid()}:{os.getgid()}"]
        if limits.memory_mb is not None:
            out += ["--memory", f"{limits.memory_mb}m"]
        if limits.process_limit is not None:
            out += ["--pids-limit", str(limits.process_limit)]
        if limits.cpu_seconds is not None:
            out += ["--ulimit", f"cpu={limits.cpu_seconds}"]
        if limits.storage_mb is not None:
            out += ["--tmpfs", f"/tmp:rw,size={limits.storage_mb}m"]
        file_limit_mb = self.file_limit_mb
        if file_limit_mb is not None:
            out += ["--ulimit", f"fsize={file_limit_mb * 1024 * 1024}"]
        if permission_profile == "user-install":
            for root in install_roots:
                out += ["--volume", f"{root}:{root}:rw"]
        out += [self.container_image, *argv]
        return out

    def _limit_specs(self) -> List[Tuple[str, int]]:
        limits = self.resource_limits
        specs: List[Tuple[str, int]] = []
        if limits.cpu_seconds is not None:
            specs.append(("RLIMIT_CPU", limits.cpu_seconds))
        if limits.memory_mb is not None:
            specs.append(("RLIMIT_AS", limits.memory_mb * 1024 * 1024))
        file_limit_mb = self.file_limit_mb
        if file_limit_mb is not None:
            specs.append(("RLIMIT_FSIZE", file_limit_mb * 1024 * 1024))
        if limits.process_limit is not None:
            specs.append(("RLIMIT_NPROC", limits.process_limit))
        return specs

    def _resolve_limits(self) -> Tuple[List[Tuple[str, int]], Tuple[str, ...]]:
        """在父进程按系统硬限裁剪请求上限，返回 (生效值, 裁剪说明)。"""
        specs = self._limit_specs()
        if not specs:
            return [], ()
        try:
            import resource
        except ImportError:  # pragma: no cover - non-POSIX
            return specs, ()
        effective: List[Tuple[str, int]] = []
        warnings: List[str] = []
        for name, requested in specs:
            if not hasattr(resource, name):
                continue
            hard: Optional[int] = None
            getter = getattr(resource, "getrlimit", None)
            if callable(getter):
                try:
                    _soft, hard = getter(getattr(resource, name))
                except (OSError, ValueError):
                    hard = None
            value, clamped = _clamp_to_hard(requested, hard)
            if clamped:
                warnings.append(f"{name} {requested} > 系统硬限 {value}")
            effective.append((name, value))
        return effective, tuple(warnings)

    @property
    def limit_warnings(self) -> Tuple[str, ...]:
        """被系统硬限裁剪的资源上限说明（空表示请求值都生效）。"""
        return self._resolve_limits()[1]

    def _resource_preexec(
        self,
        platform: ProcessPlatform,
    ) -> Optional[Callable[[], None]]:
        # preexec_fn 在 fork 之后、exec 之前执行；Python 文档提示多线程父进程
        # 下不安全，但 asyncio 宿主以单事件循环为主，且没有等价的 stdlib
        # 设置 rlimit 的通道。上限已在父进程按硬限裁剪（_resolve_limits），
        # 子进程只在系统仍拒绝时静默失败（如 macOS RLIMIT_NPROC）。
        if platform.windows:
            return None
        effective, _warnings = self._resolve_limits()
        if not effective:
            return None

        def apply_limits() -> None:
            try:
                import resource
            except ImportError:  # pragma: no cover
                return
            for name, value in effective:
                _set_limit(resource, name, value)

        return apply_limits


def _clamp_to_hard(requested: int, hard: Optional[int]) -> Tuple[int, bool]:
    if hard is None or hard < 0:
        return requested, False
    if requested > hard:
        return hard, True
    return requested, False


def _set_limit(resource: object, name: str, value: Optional[int]) -> None:
    if value is None or not hasattr(resource, name):
        return
    try:
        setter = getattr(resource, "setrlimit")
        setter(getattr(resource, name), (value, value))
    except (OSError, ValueError):
        pass


def _bounded_directory_size(root: Path, *, limit_bytes: int) -> int:
    """迭代统计目录内普通文件字节数，超过 limit 立即返回。

    用 ``os.scandir`` 递归而不是 ``Path.rglob`` + ``stat()``：每次调用都落在
    prepare 热路径上，scandir 直接复用 dirent，避免上万次额外 stat。
    不跟随符号链接；不可读子目录跳过。
    """
    if not root.is_dir():
        return 0
    total = 0
    stack: List[str] = [str(root)]
    while stack:
        current = stack.pop()
        try:
            entries = os.scandir(current)
        except OSError:
            continue
        with entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                        continue
                    if entry.is_symlink() or not entry.is_file(
                            follow_symlinks=False):
                        continue
                    total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
                if total > limit_bytes:
                    return total
    return total




@dataclass(frozen=True)
class ContainerRunResult:
    """Captured output of one container CLI/exec invocation."""

    exit_code: int
    stdout: str = ""
    stderr: str = ""


class ContainerSessionError(RuntimeError):
    """A persistent container session command failed."""


def _run_container_cli(
    argv: List[str],
    timeout: float,
) -> ContainerRunResult:
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ContainerSessionError(
            f"container command timed out after {timeout:g}s: {argv[:2]}")
    except OSError as exc:
        raise ContainerSessionError(f"container command failed: {exc}")
    return ContainerRunResult(
        exit_code=int(completed.returncode or 0),
        stdout=str(completed.stdout or ""),
        stderr=str(completed.stderr or ""),
    )


class ContainerSessionManager:
    """Start, exec, inspect and clean up one task-scoped container session.

    Uses the same argv policy as ``ExecutionSandbox``. The CLI runner is
    injectable so container lifecycle can be tested without Docker. The named
    workspace volume is retained by default when a session is stopped so a
    crashed task can recreate the container and reattach the same filesystem.
    """

    def __init__(
        self,
        runtime_policy: SandboxRuntimePolicy,
        *,
        platform: ProcessPlatform | None = None,
        runner: CompatibilityRunner | None = None,
        timeout: float = 30.0,
        event_sink: Optional[Callable[[Mapping[str, object]], None]] = None,
    ) -> None:
        self.runtime_policy = runtime_policy
        self.platform = platform or current_process_platform()
        self._runner = runner or _run_container_cli
        self.timeout = max(0.1, float(timeout))
        self.event_sink = event_sink
        self.last_event_error = ""

    def _emit(self, event_type: str, ref: ContainerSessionRef | None,
              **fields: object) -> None:
        if self.event_sink is None:
            return
        record: dict[str, object] = {
            "event_type": event_type, "timestamp": time.time(),
            **({"container_name": ref.container_name,
                "session_id": ref.session_id,
                "environment_id": ref.environment_id,
                "container_id": ref.metadata.get("container_id", ""),
                "image_digest": ref.image_digest} if ref is not None else {}),
            **fields,
        }
        try:
            self.event_sink(record)
            self.last_event_error = ""
        except Exception as exc:
            self.last_event_error = f"{type(exc).__name__}: {exc}"

    def start(
        self,
        policy: ContainerSessionPolicy,
        *,
        network_allowed: bool = False,
        labels: Mapping[str, str] | None = None,
        environment_id: str = "",
        session_id: str = "",
    ) -> ContainerSessionRef:
        if policy.image_digest:
            self.runtime_policy.verify_image_digest(policy.image_reference or self.runtime_policy.container_image, policy.image_digest, runner=self._runner, timeout=self.timeout)
        argv = self.runtime_policy.container_session_run_argv(
            policy,
            platform=self.platform,
            network_allowed=network_allowed,
            labels=labels,
        )
        result = self._runner(argv, self.timeout)
        if result.exit_code != 0:
            raise ContainerSessionError(
                "container session start failed: "
                f"exit={result.exit_code} {result.stderr.strip()[:500]}")
        container_id = result.stdout.strip()
        resolved_session_id = (
            str(session_id or policy.metadata.get("session_id") or "")
            or policy.container_name)
        ref = ContainerSessionRef(
            session_id=resolved_session_id,
            environment_id=str(environment_id or ""),
            container_name=policy.container_name,
            workspace_volume=policy.workspace_volume,
            workspace_bind_source=policy.workspace_bind_source,
            workspace_mount=policy.workspace_mount or "/workspace",
            image_reference=policy.image_reference,
            image_digest=policy.image_digest,
            state=ContainerSessionState.RUNNING,
            task_id=str(policy.metadata.get("task_id") or ""),
            metadata={
                "container_id": container_id,
                "labels": dict(labels or {}),
            },
        )
        self._emit("container.started", ref,
                   container_id=container_id,
                   image_reference=policy.image_reference,
                   network_allowed=bool(network_allowed))
        return ref

    def resume(self, ref: ContainerSessionRef) -> ContainerSessionRef:
        result = self._runner(
            self.runtime_policy.container_session_resume_argv(
                ref.container_name),
            self.timeout,
        )
        if result.exit_code != 0:
            raise ContainerSessionError(
                "container session resume failed: "
                f"exit={result.exit_code} {result.stderr.strip()[:500]}")
        resumed = replace(
            ref,
            state=ContainerSessionState.RUNNING,
            last_seen_at=time.time(),
            metadata={
                **dict(ref.metadata),
                "last_transition": "resumed",
            },
        )
        self._emit("container.resumed", resumed)
        return resumed

    def ensure(
        self,
        policy: ContainerSessionPolicy,
        existing: ContainerSessionRef | None = None,
        *,
        network_allowed: bool = False,
        labels: Mapping[str, str] | None = None,
        environment_id: str = "",
        session_id: str = "",
    ) -> ContainerSessionRef:
        """Reattach/resume an existing session, or recreate from policy."""
        if existing is not None:
            inspected = self.inspect(existing)
            if inspected.exit_code == 0:
                return self.resume(existing)
        return self.start(
            policy,
            network_allowed=network_allowed,
            labels=labels,
            environment_id=environment_id,
            session_id=session_id,
        )

    def sweep_orphans(
        self,
        refs: Sequence[ContainerSessionRef],
        *,
        active_session_ids: Sequence[str] = (),
        now: float | None = None,
        default_retention_days: int = 7,
        remove_volumes: bool = False,
    ) -> tuple[str, ...]:
        """Clean up expired retained/failed sessions and return session ids."""
        stale = stale_container_sessions(
            refs,
            active_session_ids=active_session_ids,
            now=time.time() if now is None else float(now),
            default_retention_days=default_retention_days,
        )
        cleaned: list[str] = []
        for ref in stale:
            self.cleanup(
                ref,
                remove_volume=remove_volumes and not ref.workspace_bind_source,
            )
            cleaned.append(ref.session_id)
        return tuple(cleaned)

    def exec(
        self,
        ref: ContainerSessionRef,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        timeout: float | None = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> ContainerRunResult:
        command = self.runtime_policy.container_session_exec_argv(
            ref.container_name,
            argv,
            cwd=str(cwd or ref.workspace_mount or "/workspace"),
            platform=self.platform,
            env=env,
        )
        started = time.monotonic()
        result = self._runner(command, self.timeout if timeout is None else max(0.1, float(timeout)))
        self._emit("container.exec", ref, argv=list(argv),
                   exit_code=result.exit_code,
                   duration_ms=round((time.monotonic() - started) * 1000.0, 3))
        return result
    def read_file(self, ref: ContainerSessionRef, path: str,
                  *, timeout: float | None = None) -> str:
        if not str(path or "").strip():
            raise ValueError("container read_file path 不能为空")
        result = self.exec(ref, ["cat", "--", str(path)], timeout=timeout)
        if result.exit_code != 0:
            raise ContainerSessionError(
                f"container read_file 失败: {result.stderr.strip()[:200]}")
        return result.stdout
    def write_file(self, ref: ContainerSessionRef, path: str, content: str,
                   *, timeout: float | None = None) -> ContainerRunResult:
        target = str(path or "").strip()
        if not target:
            raise ValueError("container write_file path 不能为空")
        encoded = base64.b64encode(str(content).encode("utf-8")).decode("ascii")
        command = (
            f"mkdir -p \"$(dirname {shlex.quote(target)})\" && "
            f"printf %s {encoded} | base64 -d > {shlex.quote(target)}")
        result = self.exec(ref, ["sh", "-lc", command], timeout=timeout)
        if result.exit_code != 0:
            raise ContainerSessionError(
                f"container write_file 失败: {result.stderr.strip()[:200]}")
        return result
    def export_artifact(self, ref: ContainerSessionRef, container_path: str,
                        host_path: Path, *, timeout: float | None = None) -> Path:
        if not str(container_path or "").strip():
            raise ValueError("container export_artifact path 不能为空")
        destination = Path(host_path).expanduser().resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        executable = self.runtime_policy._container_executable()
        argv = [executable, "cp", f"{ref.container_name}:{container_path}",
                str(destination)]
        result = self._runner(
            argv, self.timeout if timeout is None else max(0.1, float(timeout)))
        self._emit("container.artifact_exported", ref,
                   container_path=str(container_path),
                   host_path=str(destination), exit_code=result.exit_code)
        if result.exit_code != 0:
            raise ContainerSessionError(
                f"container export_artifact 失败: {result.stderr.strip()[:200]}")
        return destination

    def inspect(self, ref: ContainerSessionRef) -> ContainerRunResult:
        return self._runner(
            self.runtime_policy.container_session_inspect_argv(
                ref.container_name),
            self.timeout,
        )

    def stop(self, ref: ContainerSessionRef) -> ContainerRunResult:
        result = self._runner(
            self.runtime_policy.container_session_stop_argv(
                ref.container_name),
            self.timeout,
        )
        if result.exit_code != 0:
            raise ContainerSessionError(
                "container session stop failed: "
                f"exit={result.exit_code} {result.stderr.strip()[:500]}")
        self._emit("container.stopped", ref, exit_code=result.exit_code)
        return result

    def cleanup(
        self,
        ref: ContainerSessionRef,
        *,
        remove_volume: bool = False,
    ) -> tuple[ContainerRunResult, ...]:
        commands = self.runtime_policy.container_session_cleanup_argv(
            ref.container_name,
            "" if ref.workspace_bind_source else ref.workspace_volume,
            remove_volume=remove_volume and not ref.workspace_bind_source,
        )
        results: list[ContainerRunResult] = []
        for command in commands:
            result = self._runner(command, self.timeout)
            results.append(result)
            if result.exit_code != 0:
                raise ContainerSessionError(
                    "container session cleanup failed: "
                    f"exit={result.exit_code} {result.stderr.strip()[:500]}")
        self._emit("container.cleaned_up", ref, remove_volume=bool(remove_volume))
        return tuple(results)


CompatibilityRunner = Callable[[List[str], float], ContainerRunResult]



__all__ = [
    "ContainerRunResult",
    "ContainerSessionError",
    "ContainerSessionManager",
    "SandboxRuntimePolicy",
]


def _layout(root: Path) -> WorkspaceLayout:
    return WorkspaceLayout.for_workspace(root)
