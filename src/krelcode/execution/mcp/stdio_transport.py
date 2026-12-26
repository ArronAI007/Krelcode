"""StdioTransport：子进程 stdin/stdout，换行分隔 JSON-RPC（原 MCPClient 内置逻辑）。"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from krelcode.contracts.json import JsonObject, JsonValueError, ensure_json_object
from krelcode.execution.safety.environment import scrub_environment
from krelcode.core.process import process_isolation_kwargs, stop_process_tree
from .transport import MCPError


def build_stdio_environment(overlay: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """从宿主环境剥离秘密，再合并用户在 MCP 配置中显式声明的环境变量。"""
    env = scrub_environment(os.environ)
    env.update(dict(overlay or {}))
    return env


class StdioTransport:
    kind = "stdio"

    def __init__(self, command: str, args: Optional[List[str]] = None,
                 env: Optional[Dict[str, str]] = None,
                 *,
                 cwd: Optional[Path] = None,
                 sandbox: Optional[Any] = None,
                 extra_read_roots: Iterable[Path] = ()) -> None:
        self.command = command
        self.args = list(args or [])
        self.env_overlay = dict(env or {})
        self.cwd = Path(cwd).resolve() if cwd is not None else None
        self.sandbox = sandbox
        self.extra_read_roots = tuple(
            Path(path).resolve() for path in extra_read_roots)
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._reader_task: Optional[asyncio.Task[None]] = None
        self._closed = False
        self._disconnected = False

    async def connect(
        self,
        on_message: Callable[[JsonObject], None],
        on_disconnect: Callable[[str], None],
    ) -> None:
        argv = [self.command, *self.args]
        process_kwargs = process_isolation_kwargs()
        cwd = self.cwd
        if self.sandbox is not None:
            if cwd is None:
                raise MCPError("Sandboxed MCP stdio 需要 workspace cwd")
            violation = self.sandbox.audit_exec(
                argv,
                cwd,
                allowed_read_roots=self.extra_read_roots,
            )
            if violation:
                raise MCPError(f"Sandbox 拒绝 MCP Server: {violation}")
            try:
                prepared = self.sandbox.prepare_exec(
                    argv,
                    cwd,
                    extra_read_roots=self.extra_read_roots,
                )
            except Exception as exc:
                raise MCPError(
                    f"MCP Server Sandbox 准备失败: {exc}") from exc
            argv = list(prepared.argv)
            env = dict(prepared.env)
            env.update(self.env_overlay)
            process_kwargs = prepared.process_kwargs
        else:
            env = build_stdio_environment(self.env_overlay)
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                cwd=str(cwd) if cwd is not None else None,
                env=env,
                **process_kwargs,
            )
        except (OSError, FileNotFoundError) as e:
            raise MCPError(f"无法启动 MCP 服务器进程: {e}") from e
        self._reader_task = asyncio.create_task(
            self._read_loop(on_message, on_disconnect))

    async def _read_loop(
        self,
        on_message: Callable[[JsonObject], None],
        on_disconnect: Callable[[str], None],
    ) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                line = await self._proc.stdout.readline()
                if not line:
                    break  # EOF：服务器退出
                line = line.strip()
                if not line:
                    continue
                try:
                    decoded = json.loads(line.decode("utf-8", "replace"))
                    if isinstance(decoded, list):
                        messages = [
                            ensure_json_object(
                                item, path=f"stdio.message[{index}]")
                            for index, item in enumerate(decoded)
                        ]
                    else:
                        messages = [ensure_json_object(
                            decoded, path="stdio.message")]
                except (json.JSONDecodeError, JsonValueError):
                    continue  # 忽略非 JSON 噪音
                for msg in messages:
                    on_message(msg)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._disconnected = True
            on_disconnect(f"stdio 读取异常: {e}")
            return
        self._disconnected = True
        if not self._closed:
            on_disconnect("MCP 服务器进程已退出（EOF）")

    async def send(self, payload: JsonObject) -> None:
        if self._closed or self._proc is None or self._proc.stdin is None:
            raise MCPError("stdio 传输未连接")
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            self._proc.stdin.write(data)
            await self._proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as e:
            raise MCPError(f"stdio 管道已断开: {e}") from e

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._reader_task is not None:
            self._reader_task.cancel()
        proc = self._proc
        if proc is not None and proc.returncode is None:
            if proc.stdin and not proc.stdin.is_closing():
                proc.stdin.close()
            stopped = await stop_process_tree(proc, force=False, timeout=3)
            if not stopped:
                await stop_process_tree(proc, force=True, timeout=2)

    @property
    def alive(self) -> bool:
        return (not self._closed and not self._disconnected
                and self._proc is not None and self._proc.returncode is None)
