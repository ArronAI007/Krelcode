"""Composition root for the AG-UI/A2UI gateway process."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from krelcode.interfaces.channel.agui_gateway import AGUIGatewayConfig, build_agui_channel_server
from krelcode.config import load_config_layers
from krelcode.scheduling.daemon.channel_adapter import DaemonChannelTaskPort
from krelcode.scheduling.daemon.client import DaemonClient, DaemonTaskClient


def run_agui_channel(args: argparse.Namespace) -> int:
    workspace = Path(args.workspace).expanduser().resolve()
    config_path = Path(args.config).expanduser() if args.config else None
    bundle = load_config_layers(
        workspace=workspace,
        explicit_path=config_path,
    )
    channel = bundle.data.get("channel")
    channel_table = channel if isinstance(channel, dict) else {}
    raw = channel_table.get("agui")
    values = dict(raw) if isinstance(raw, dict) else {}
    overrides = {
        "host": args.agui_host,
        "port": args.agui_port,
        "path": args.agui_path,
        "access_token": args.agui_token,
        "bindings_path": args.agui_bindings_path,
    }
    values.update({
        key: value for key, value in overrides.items()
        if value is not None
    })
    config = AGUIGatewayConfig.from_mapping(
        values, workspace=workspace)
    daemon = DaemonClient(
        workspace,
        config_path=config_path,
        sandbox_backend=args.sandbox_backend,
        sandbox_network=args.sandbox_network,
        no_sandbox=args.no_sandbox,
        auto_approve=args.auto_approve,
        permission_mode=args.permission_mode,
    )
    tasks = DaemonChannelTaskPort(
        DaemonTaskClient(workspace, client=daemon))
    gateway = build_agui_channel_server(config, tasks)
    token = (
        f"?token={config.access_token}" if config.access_token else "")
    print(
        "AG-UI Gateway 启动："
        f"http://{config.host}:{config.port}{config.path}\n"
        f"受信 A2UI 客户端：http://127.0.0.1:{config.port}/ui{token}",
        flush=True,
    )
    asyncio.run(gateway.run_forever())
    return 0


__all__ = ["run_agui_channel"]
