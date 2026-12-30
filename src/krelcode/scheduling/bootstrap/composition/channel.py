"""Composition root for external Channel gateway processes."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from krelcode.interfaces.channel.feishu_gateway import FeishuGatewayConfig, build_feishu_channel_server
from krelcode.config import load_config_layers
from krelcode.scheduling.daemon.channel_adapter import DaemonChannelTaskPort
from krelcode.scheduling.daemon.client import DaemonClient, DaemonTaskClient


def run_feishu_channel(args: argparse.Namespace) -> int:
    action = (args.action or "").strip().lower()
    if action != "feishu":
        print("用法: krelcode channel feishu serve")
        return 2
    workspace = Path(args.workspace).expanduser().resolve()
    config_path = Path(args.config).expanduser() if args.config else None
    bundle = load_config_layers(
        workspace=workspace,
        explicit_path=config_path,
    )
    channel = bundle.data.get("channel")
    channel_table = channel if isinstance(channel, dict) else {}
    raw = channel_table.get("feishu")
    values = dict(raw) if isinstance(raw, dict) else {}
    overrides = {
        "host": args.channel_host,
        "port": args.channel_port,
        "path": args.channel_path,
        "state_path": args.channel_state_path,
        "app_id": args.feishu_app_id,
        "app_secret": args.feishu_app_secret,
        "verification_token": args.feishu_verification_token,
        "encrypt_key": args.feishu_encrypt_key,
    }
    values.update({
        key: value for key, value in overrides.items()
        if value is not None
    })
    if args.feishu_allowed_user is not None:
        values["allowed_user_ids"] = list(args.feishu_allowed_user)
    if args.feishu_allowed_chat is not None:
        values["allowed_chat_ids"] = list(args.feishu_allowed_chat)
    config = FeishuGatewayConfig.from_mapping(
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
    gateway = build_feishu_channel_server(config, tasks)
    print(
        "Feishu Gateway 启动："
        f"http://{config.host}:{config.port}{config.path}\n"
        "飞书开发者后台请填写可公网访问的 HTTPS 地址，"
        "本地调试可使用反向代理或内网穿透。",
        flush=True,
    )
    asyncio.run(gateway.run_forever())
    return 0


__all__ = ["run_feishu_channel"]
