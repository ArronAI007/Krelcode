"""Sandbox 的路径与敏感文件判定。

只回答"这个 token 是不是路径""它落在允许范围内吗""它是不是敏感文件"，
不决定审计结论；调用方是 ``sandbox_audit``。
"""

from __future__ import annotations

import glob as globlib
import re
import stat
from pathlib import Path
from typing import List, Optional, Sequence

from krelcode.core.secret_guard import classify_secret_path


SYSTEM_READ_ROOTS = (
    "/bin", "/sbin", "/usr", "/System", "/Library", "/opt",
    "/private/etc", "/dev", "/proc", "/lib", "/lib64", "/etc", "/sys",
)

_SAFE_DEVICE_PATHS = {"/dev/null", "/dev/stdin", "/dev/stdout", "/dev/stderr"}

_WINDOWS_ABSOLUTE_PATH = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")

def _resolve_token(
    token: str,
    cwd: Path,
    *,
    windows_paths: bool = False,
) -> Optional[Path]:
    if "\x00" in token:
        return None
    if token.startswith("~"):
        return Path(token).expanduser().resolve()
    if windows_paths and not _WINDOWS_ABSOLUTE_PATH.match(token):
        token = token.replace("\\", "/")
    path = Path(token)
    if not path.is_absolute():
        path = cwd / path
    try:
        return path.resolve()
    except (OSError, ValueError):
        return None

def _looks_like_path(
    token: str,
    cwd: Path,
    *,
    windows_paths: bool = False,
) -> bool:
    if token in {".", ".."} or token.startswith(
            ("/", "~", "./", "../", ".\\", "..\\")):
        return True
    if windows_paths and _WINDOWS_ABSOLUTE_PATH.match(token):
        return True
    if "/" not in token and "\\" not in token:
        try:
            return (cwd / token).exists()
        except OSError:
            return False
    resolved = _resolve_token(token, cwd, windows_paths=windows_paths)
    if resolved is None:
        return False
    return resolved.exists() or not _inside(resolved, cwd)

def _looks_like_sensitive_path_token(
    token: str,
    cwd: Path,
    allowed_roots: Sequence[Path],
    *,
    windows_paths: bool = False,
) -> bool:
    resolved = _resolve_token(token, cwd, windows_paths=windows_paths)
    return resolved is not None and _contains_sensitive_path(
        resolved, allowed_roots)

def _contains_sensitive_path(
    path: Path,
    allowed_roots: Sequence[Path],
) -> bool:
    return any(
        classify_secret_path(path, root) is not None
        for root in allowed_roots
    )

def _is_hardlinked_file(path: Path) -> bool:
    try:
        value = path.stat()
        return stat.S_ISREG(value.st_mode) and value.st_nlink != 1
    except OSError:
        return False

def _audit_expanded_globs(
    token: str,
    cwd: Path,
    allowed_roots: Sequence[Path],
    *,
    windows_paths: bool = False,
) -> Optional[str]:
    if not any(char in token for char in "*?["):
        return None
    if windows_paths and not _WINDOWS_ABSOLUTE_PATH.match(token):
        token = token.replace("\\", "/")
    pattern = Path(token).expanduser()
    if not pattern.is_absolute():
        pattern = cwd / pattern
    try:
        matches = globlib.glob(str(pattern), recursive=True, include_hidden=True)
    except (OSError, ValueError, re.error):
        return f"无法安全展开 glob: {token}"
    for raw_match in matches:
        try:
            resolved = Path(raw_match).resolve(strict=True)
        except (OSError, ValueError):
            continue
        if _contains_sensitive_path(resolved, allowed_roots):
            return f"glob 命中敏感路径: {resolved}"
        if not any(_inside(resolved, root) for root in allowed_roots):
            return f"glob 展开越出 Sandbox 允许范围: {resolved}"
        if _is_hardlinked_file(resolved):
            return f"glob 命中硬链接文件: {resolved}"
    return None

def _is_system_executable(path: Path) -> bool:
    return any(
        _inside(path, Path(root).resolve())
        for root in SYSTEM_READ_ROOTS
        if Path(root).exists()
    )

def _is_url(token: str) -> bool:
    return bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", token))

def _inside(path: Path, root: Path) -> bool:
    try:
        path = path.resolve()
        root = root.resolve()
    except OSError:
        return False
    return path == root or root in path.parents
