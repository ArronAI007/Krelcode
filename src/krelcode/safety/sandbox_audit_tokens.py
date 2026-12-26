"""Shell 词法归一化：把命令拆成"程序 + 参数"的可判定形状。

只做形状转换，不做任何放行/拒绝判断——审计结论全部在 ``sandbox_audit``。
抽出来的原因是 ``sandbox_audit`` 曾接近 900 行（架构上限 800），而"解包
env/xargs/运行时包装器"与"敏感路径判定"是两件可以独立演进的事。
"""

from __future__ import annotations

import ntpath
import re
import shlex
import subprocess
from typing import List, Optional, Sequence

from ..core.commands import (
    FIND_ACTION_OPTIONS,
    REDIRECTS,
    SEPARATORS,
    _tokenize,
    _tokenize_cmd,
)


_SHELL_COMMAND_FLAGS = {"-c", "/c", "--command", "-lc", "-ec", "-xc"}

_PATH_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=(.*)$")

def _join_tokens(tokens: Sequence[str], *, shell_dialect: str) -> str:
    if shell_dialect == "cmd":
        return subprocess.list2cmdline(list(tokens))
    return shlex.join(tokens)

def _effective_program_index(args: Sequence[str]) -> int:
    """Skip env/command wrappers and environment assignments."""
    index = 0
    while index < len(args):
        program = _program_name(args[index])
        if program not in {"env", "command", "exec"}:
            return index
        index += 1
        while index < len(args):
            token = args[index]
            if (
                _PATH_ASSIGNMENT.match(token)
                or (token.startswith("-") and token != "-")
            ):
                index += 1
                continue
            break
    return max(0, len(args) - 1)

def _git_subcommand(args: Sequence[str]) -> str:
    """Skip git global options and return the actual subcommand."""
    options_with_value = {
        "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path",
        "--config-env", "--super-prefix",
    }
    index = 0
    while index < len(args):
        token = args[index]
        if token in options_with_value:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        return token.lower()
    return ""

def _is_shell_command_flag(token: str) -> bool:
    if token in _SHELL_COMMAND_FLAGS:
        return True
    return (
        token.startswith("-")
        and not token.startswith("--")
        and "c" in token[1:]
    )

def _split_segments(tokens: Sequence[str]) -> List[List[str]]:
    segments: List[List[str]] = []
    current: List[str] = []
    for token in tokens:
        if token in SEPARATORS or token in REDIRECTS:
            if current:
                segments.append(current)
                current = []
            continue
        current.append(token)
    if current:
        segments.append(current)
    return segments

def _unwrap_env(args: Sequence[str]) -> Optional[List[str]]:
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            index += 1
            break
        if arg in {"-S", "--split-string"}:
            if index + 1 >= len(args):
                return None
            try:
                return _tokenize(args[index + 1])
            except ValueError:
                return [args[index + 1]]
        if arg.startswith("--split-string="):
            try:
                return _tokenize(arg.split("=", 1)[1])
            except ValueError:
                return [arg.split("=", 1)[1]]
        if arg in {"-u", "--unset", "-C", "--chdir"}:
            index += 2
            continue
        if arg.startswith(("--unset=", "--chdir=")):
            index += 1
            continue
        if arg.startswith("-") and arg != "-":
            index += 1
            continue
        break
    while index < len(args) and _PATH_ASSIGNMENT.match(args[index]):
        index += 1
    return list(args[index:]) if index < len(args) else None

def _unwrap_runtime_wrapper(
    program: str,
    args: Sequence[str],
) -> Optional[List[str]]:
    index = 0
    if program == "command":
        while index < len(args) and args[index] in {"-p", "--"}:
            index += 1
        return list(args[index:]) if index < len(args) else None
    if program == "exec":
        while index < len(args) and args[index] == "--":
            index += 1
        return list(args[index:]) if index < len(args) else None
    if program == "nohup":
        while index < len(args) and args[index] == "--":
            index += 1
        return list(args[index:]) if index < len(args) else None
    if program == "nice":
        while index < len(args):
            arg = args[index]
            if arg in {"-n", "--adjustment"}:
                index += 2
                continue
            if arg.startswith(("--adjustment=", "-")) and arg != "-":
                index += 1
                continue
            break
        return list(args[index:]) if index < len(args) else None
    if program == "time":
        while index < len(args) and args[index] in {
                "-p", "-v", "--verbose", "--"}:
            index += 1
        return list(args[index:]) if index < len(args) else None
    if program == "timeout":
        while index < len(args) and args[index].startswith("-"):
            if args[index] in {"-s", "--signal", "-k", "--kill-after"}:
                index += 2
            else:
                index += 1
        if index >= len(args):
            return None
        index += 1
        return list(args[index:]) if index < len(args) else None
    if program == "stdbuf":
        while index < len(args) and args[index].startswith("-"):
            if args[index] in {"-i", "-o", "-e"}:
                index += 2
            else:
                index += 1
        return list(args[index:]) if index < len(args) else None
    return list(args)

def _unwrap_xargs(args: Sequence[str]) -> Optional[List[str]]:
    value_options = {
        "-I", "-n", "-P", "-L", "-s", "-E", "-d", "--delimiter",
        "--max-args", "--max-procs", "--max-lines", "--max-chars",
        "--eof", "--replace", "--arg-file",
    }
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            index += 1
            break
        if arg in value_options:
            index += 2
            continue
        if arg.startswith("-"):
            index += 1
            continue
        break
    return list(args[index:]) if index < len(args) else None

def _option_value(args: Sequence[str], option: str) -> Optional[str]:
    for index, arg in enumerate(args):
        if arg == option and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith(f"{option}="):
            return arg.split("=", 1)[1]
    return None

def _embedded_commands(tokens: Sequence[str]) -> List[List[str]]:
    embedded: List[List[str]] = []
    for args in _split_segments(tokens):
        if not args:
            continue
        program = _program_name(args[0])
        program_args = args[1:]
        if program in {"sh", "bash", "zsh", "dash", "ksh"}:
            for index, arg in enumerate(program_args):
                if _is_shell_command_flag(arg) and index + 1 < len(program_args):
                    embedded.append([program_args[index + 1]])
                    break
        elif program == "cmd":
            for index, arg in enumerate(program_args):
                if arg.lower() in {"/c", "/k"} and index + 1 < len(program_args):
                    try:
                        embedded.append(_tokenize_cmd(program_args[index + 1]))
                    except ValueError:
                        embedded.append([program_args[index + 1]])
                    break
        elif program in {"powershell", "pwsh"}:
            for index, arg in enumerate(program_args):
                nested = _powershell_command_argument(program_args, index)
                if nested is None:
                    continue
                try:
                    embedded.append(_tokenize_cmd(
                        nested, semicolon_as_separator=True))
                except ValueError:
                    embedded.append([nested])
                break
        elif program == "eval" and program_args:
            embedded.append([program_args[0]])
        elif program == "env":
            nested_env_tokens = _unwrap_env(program_args)
            if nested_env_tokens:
                embedded.append(nested_env_tokens)
        elif program in {
                "command", "exec", "nohup", "nice", "time", "timeout", "stdbuf"}:
            wrapped_tokens = _unwrap_runtime_wrapper(program, program_args)
            if wrapped_tokens:
                embedded.append(wrapped_tokens)
        elif program == "find":
            for index, arg in enumerate(program_args):
                if arg in FIND_ACTION_OPTIONS and arg not in {
                        "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"}:
                    if program_args[index + 1:]:
                        embedded.append(program_args[index + 1:])
                    break
        elif program == "xargs":
            xargs_tokens = _unwrap_xargs(program_args)
            if xargs_tokens:
                embedded.append(xargs_tokens)
        elif program == "sort":
            value = _option_value(program_args, "--compress-program")
            if value:
                try:
                    embedded.append(_tokenize(value))
                except ValueError:
                    embedded.append([value])
        elif program == "rg":
            value = _option_value(program_args, "--pre")
            if value:
                try:
                    embedded.append(_tokenize(value))
                except ValueError:
                    embedded.append([value])
    return embedded

def _has_path_separator(token: str) -> bool:
    return "/" in token or "\\" in token or token.startswith("~")

def _program_name(token: str) -> str:
    """Normalize POSIX/Windows executable names and strip a Windows suffix."""
    base = ntpath.basename(str(token).replace("/", "\\")).lower()
    for suffix in (".exe", ".com", ".cmd", ".bat"):
        if base.endswith(suffix):
            return base[:-len(suffix)]
    return base

def _powershell_command_argument(
    args: Sequence[str],
    index: int,
) -> Optional[str]:
    raw = args[index]
    lowered = raw.lower().strip('"')
    for prefix in ("-command", "-c"):
        if lowered.startswith(prefix + ":"):
            return raw.split(":", 1)[1].strip('"') or None
        exact = lowered == prefix
        abbreviated = (
            prefix == "-command"
            and len(lowered) >= 3
            and prefix.startswith(lowered)
        )
        if (exact or abbreviated) and index + 1 < len(args):
            return args[index + 1]
    return None
