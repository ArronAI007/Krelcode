"""``krelcode benchmark <suite>`` dispatch kept out of the CLI bootstrap module."""

from __future__ import annotations

from typing import Sequence


def dispatch(argv: Sequence[str]) -> int:
    args = list(argv)
    if args and args[0] == "latency":
        from .interaction_latency import main as latency_main

        return latency_main(args[1:])
    if args and args[0] == "replay":
        from .replay_cli import main as replay_main
        return replay_main(args[1:])
    if args and args[0] == "airt":
        from .airt_redteam import main as airt_main
        return airt_main(args[1:])
    if args and args[0] == "agentrx":
        from .agentrx_adapter import main as agentrx_main
        return agentrx_main(args[1:])
    if args and args[0] == "judge":
        from .judge_benchmark import main as judge_main
        return judge_main(args[1:])
    if args and args[0] == "prompt":
        args = args[1:]
    from .prompt import main as prompt_main

    return prompt_main(args)
