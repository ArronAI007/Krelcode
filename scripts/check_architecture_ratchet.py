#!/usr/bin/env python3
"""Reject architecture budget increases against a base revision.

The architecture tests enforce current file budgets.  This script adds the
missing temporal guarantee: an already recorded budget may shrink or disappear,
but it may never be raised.  New oversized files likewise need an explicit
review through the architecture policy rather than silently entering a baseline.

A pure file move must not look like a new oversized file, so the baseline may
declare reviewed renames in ``[file_size.renames]`` (``"new/path" = "old/path"``).
Renaming is deliberate: guessing renames from similar content would silently
transfer an exemption to a different file.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import tomllib
from typing import Any, Mapping


BASELINE_PATH = "architecture/baseline.toml"


class RatchetError(ValueError):
    """Architecture limits would regress."""


def load_baseline_bytes(data: bytes, source: str) -> dict[str, Any]:
    try:
        value = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise RatchetError(f"无法解析 {source}: {exc}") from exc
    if not isinstance(value, dict):
        raise RatchetError(f"{source} 必须是 TOML table")
    return value


def _file_budget(
    value: Mapping[str, Any],
) -> tuple[int, dict[str, int], dict[str, str]]:
    file_size = value.get("file_size", {})
    if not isinstance(file_size, dict):
        raise RatchetError("file_size 必须是 TOML table")
    default = int(file_size.get("max_unlisted_lines", 800))
    raw_limits = file_size.get("limits", {})
    if not isinstance(raw_limits, dict):
        raise RatchetError("file_size.limits 必须是 TOML table")
    limits: dict[str, int] = {}
    for path, limit in raw_limits.items():
        if not isinstance(path, str):
            raise RatchetError("file_size.limits 的 key 必须是字符串")
        limits[path] = int(limit)
    raw_renames = file_size.get("renames", {})
    if not isinstance(raw_renames, dict):
        raise RatchetError("file_size.renames 必须是 TOML table")
    renames = {str(key): str(value) for key, value in raw_renames.items()}
    return default, limits, renames


def _complexity_budget(value: Mapping[str, Any]) -> dict[str, int]:
    complexity = value.get("complexity", {})
    if not isinstance(complexity, dict):
        raise RatchetError("complexity 必须是 TOML table")
    budget: dict[str, int] = {}
    for key in ("modules", "packages", "contract_modules"):
        if key in complexity:
            budget[key] = int(complexity[key])
    return budget


def complexity_violations(
    previous: Mapping[str, Any],
    current: Mapping[str, Any],
) -> list[str]:
    """Module/package/contract module counts may only shrink."""
    prev = _complexity_budget(previous)
    curr = _complexity_budget(current)
    violations: list[str] = []
    for key, value in curr.items():
        old = prev.get(key)
        if old is not None and value > old:
            violations.append(f"complexity.{key} 从 {old} 提高到 {value}")
    return violations


def _pillar_edges_budget(value: Mapping[str, Any]) -> dict[str, int]:
    section = value.get("pillar_edges", {})
    if not isinstance(section, dict):
        raise RatchetError("pillar_edges 必须是 TOML table")
    return {
        str(key): int(limit) for key, limit in section.items()
        if isinstance(limit, (int, float))
    }


def pillar_edge_violations(
    previous: Mapping[str, Any],
    current: Mapping[str, Any],
) -> list[str]:
    """agent 核心到 tools/safety 的 legacy import 计数只允许下降。"""
    prev = _pillar_edges_budget(previous)
    curr = _pillar_edges_budget(current)
    violations: list[str] = []
    for key, value in curr.items():
        old = prev.get(key)
        if old is not None and value > old:
            violations.append(f"pillar_edges.{key} 从 {old} 提高到 {value}")
    return violations


def ratchet_violations(
    previous: Mapping[str, Any],
    current: Mapping[str, Any],
) -> list[str]:
    """Return human-readable limit increases with no override mechanism."""
    previous_default, previous_limits, _ = _file_budget(previous)
    current_default, current_limits, renames = _file_budget(current)
    violations: list[str] = []
    if current_default > previous_default:
        violations.append(
            "file_size.max_unlisted_lines 从 "
            f"{previous_default} 提高到 {current_default}")
    for path, limit in current_limits.items():
        old_limit = previous_limits.get(renames.get(path, path))
        if old_limit is None:
            # 重命名已经落到基线里（rename 条目残留），回退到同名比较
            old_limit = previous_limits.get(path)
        if old_limit is not None and limit > old_limit:
            violations.append(
                f"{path} 上限从 {old_limit} 提高到 {limit}")
        elif old_limit is None and limit > current_default:
            violations.append(
                f"新基线文件 {path} 的上限 {limit} 超过默认值 {current_default}")
    violations.extend(complexity_violations(previous, current))
    violations.extend(pillar_edge_violations(previous, current))
    return violations


def _git_output(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], stderr=subprocess.PIPE)


def load_git_baseline(ref: str) -> dict[str, Any]:
    try:
        data = _git_output("show", f"{ref}:{BASELINE_PATH}")
    except subprocess.CalledProcessError as exc:
        message = exc.stderr.decode("utf-8", errors="replace").strip()
        raise RatchetError(f"无法读取基线 {ref}:{BASELINE_PATH}: {message}") from exc
    return load_baseline_bytes(data, f"{ref}:{BASELINE_PATH}")


def check_repository(base_ref: str, root: Path | None = None) -> None:
    project_root = root or Path(__file__).resolve().parent.parent
    current_path = project_root / BASELINE_PATH
    current = load_baseline_bytes(current_path.read_bytes(), str(current_path))
    previous = load_git_baseline(base_ref)
    violations = ratchet_violations(previous, current)
    if violations:
        raise RatchetError("\n".join(violations))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--base-ref",
        default="HEAD^",
        help="Git revision containing the previously accepted baseline",
    )
    args = parser.parse_args(argv)
    try:
        check_repository(args.base_ref)
    except (RatchetError, subprocess.CalledProcessError) as exc:
        print(f"[architecture-ratchet] {exc}")
        return 1
    print("[architecture-ratchet] no architecture budget increase")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
