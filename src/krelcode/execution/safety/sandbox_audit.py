"""Sandbox 的静态审计入口：命令级结论 + 路径审计编排。

本模块只做审计判定（allow/deny 理由），形状归一化在 ``sandbox_audit_tokens``、
路径与敏感文件判定在 ``sandbox_audit_paths``。OS 级隔离仍在 ``safety.sandbox``。
"""

from __future__ import annotations

import ntpath
import os
import re
from pathlib import Path
from typing import Iterable, List, Optional, Sequence

from krelcode.core.commands import REDIRECTS, RISK_ALLOW, SEPARATORS, _tokenize, _tokenize_cmd, classify_command, command_substitutions
from .sandbox_audit_paths import (
    SYSTEM_READ_ROOTS,
    _SAFE_DEVICE_PATHS,
    _WINDOWS_ABSOLUTE_PATH,
    _audit_expanded_globs,
    _contains_sensitive_path,
    _inside,
    _is_hardlinked_file,
    _is_system_executable,
    _is_url,
    _looks_like_path,
    _looks_like_sensitive_path_token,
    _resolve_token,
)
from .sandbox_audit_tokens import (
    _PATH_ASSIGNMENT,
    _embedded_commands,
    _effective_program_index,
    _git_subcommand,
    _has_path_separator,
    _join_tokens,
    _program_name,
    _split_segments,
    _unwrap_env,
)


NETWORK_PROGRAMS = {
    "curl", "wget", "fetch", "nc", "netcat", "telnet", "ssh", "scp", "sftp",
    "ftp", "ping", "dig", "nslookup", "host", "traceroute",
}
NETWORK_GIT_SUBCOMMANDS = {
    "clone", "fetch", "pull", "push", "ls-remote", "submodule",
}
INSTALL_NETWORK_GIT_SUBCOMMANDS = {"clone", "submodule"}
PACKAGE_NETWORK_SUBCOMMANDS = {
    "install", "add", "update", "upgrade", "download", "sync",
}
PACKAGE_MANAGERS = {"pip", "pip3", "uv", "poetry", "npm", "yarn", "pnpm", "gem"}
USER_INSTALL_PROGRAMS = {"install", "pipx", "brew", "npx"}
USER_INSTALL_NAME_MARKERS = {
    "install", "installer", "setup", "bootstrap", "postinstall",
}
DEFAULT_USER_INSTALL_DIRS = (
    ".local/bin",
    ".local/share",
    ".local/lib",
    ".local/state",
)

_PRIVILEGE_PROGRAMS = {"sudo", "su", "doas", "pkexec"}
_DYNAMIC_PATH_VARIABLE = re.compile(
    r"\$(?:\{)?(?:HOME|PWD|OLDPWD)(?:\})?", re.IGNORECASE)
_SHELL_VARIABLE = re.compile(r"\$(?:\{)?[A-Za-z_][A-Za-z0-9_]*")
_CMD_VARIABLE = re.compile(r"%[A-Za-z_][A-Za-z0-9_]*%")
_CMD_DELAYED_VARIABLE = re.compile(r"![A-Za-z_][A-Za-z0-9_]*!")
_WINDOWS_OPTION = re.compile(r"^/[A-Za-z][A-Za-z0-9_-]*$")
_FIND_PATTERN_OPTIONS = frozenset({
    "-path", "-ipath", "-wholename", "-iwholename",
    "-name", "-iname", "-lname", "-ilname", "-regex", "-iregex",
})
_FIND_EXEC_OPTIONS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_GREP_PROGRAMS = frozenset({"grep", "egrep", "fgrep", "rg"})
_GREP_LONG_VALUE_OPTIONS = frozenset({
    "--max-count", "--after-context", "--before-context", "--context",
    "--label", "--include", "--exclude", "--exclude-dir", "--exclude-from",
    "--binary-files", "--devices", "--directories", "--group-separator",
    "--glob", "--iglob", "--type", "--type-not",
})
_SCRIPT_PROGRAMS = frozenset({"sed", "awk", "gawk", "mawk", "nawk"})
_AWK_PROGRAMS = frozenset({"awk", "gawk", "mawk", "nawk"})


def _validated_user_install_roots(
    user_home: Path,
    configured: Iterable[Path] = (),
) -> tuple[Path, ...]:
    """Return only user-owned installation roots below the real home."""
    home = Path(user_home).expanduser().resolve()
    candidates = [
        *(home / relative for relative in DEFAULT_USER_INSTALL_DIRS),
        *[
            Path(path).expanduser()
            if Path(path).expanduser().is_absolute()
            else home / Path(path)
            for path in configured
        ],
    ]
    roots: list[Path] = []
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except (OSError, ValueError):
            continue
        if resolved == home or not _inside(resolved, home):
            continue
        if resolved not in roots:
            roots.append(resolved)
    return tuple(roots)


def detect_user_install_command(
    command: str,
    user_home: Path,
    user_install_roots: Sequence[Path],
    *,
    shell_dialect: str = "posix",
) -> bool:
    """Detect commands that intentionally target a supported user install root."""
    if not user_install_roots:
        return False
    windows_paths = shell_dialect == "cmd"
    try:
        tokens = (
            _tokenize_cmd(command)
            if windows_paths
            else _tokenize(command)
        )
    except ValueError:
        lowered = command.lower()
        return any(marker in lowered for marker in USER_INSTALL_NAME_MARKERS)
    return _tokens_request_user_install(
        tokens,
        Path(user_home),
        [Path(root) for root in user_install_roots],
        windows_paths=windows_paths,
    )


def _tokens_request_user_install(
    tokens: Sequence[str],
    user_home: Path,
    user_install_roots: Sequence[Path],
    *,
    windows_paths: bool,
) -> bool:
    for token in tokens:
        if token in SEPARATORS or token in REDIRECTS:
            continue
        expanded = _expand_home_path_token(token, user_home)
        if expanded is not None and any(
            _inside(Path(expanded).resolve(), root)
            for root in user_install_roots
        ):
            return True

    for args in _split_segments(tokens):
        if not args:
            continue
        program = _program_name(args[0])
        program_args = [arg.lower() for arg in args[1:]]
        if program in USER_INSTALL_PROGRAMS:
            return True
        if program in PACKAGE_MANAGERS and any(
                arg in PACKAGE_NETWORK_SUBCOMMANDS for arg in program_args):
            return True
        if program in {"python", "python3"}:
            if _argument_subcommand(
                    program_args, "pip") in PACKAGE_NETWORK_SUBCOMMANDS:
                return True
        if (
            program == "git"
            and _git_subcommand(args[1:]) in INSTALL_NETWORK_GIT_SUBCOMMANDS
        ):
            return True
        if any(
            marker in Path(item).name
            for item in args
            for marker in USER_INSTALL_NAME_MARKERS
        ):
            return True
        for nested in _embedded_commands(args):
            if _tokens_request_user_install(
                    nested, user_home, user_install_roots,
                    windows_paths=windows_paths):
                return True
    return False


def _argument_subcommand(args: Sequence[str], target: str) -> str:
    try:
        index = args.index(target)
    except ValueError:
        return ""
    return args[index + 1] if index + 1 < len(args) else ""


def _is_install_network_command(
    command: str,
    *,
    shell_dialect: str,
) -> bool:
    windows_paths = shell_dialect == "cmd"
    try:
        tokens = _tokenize_cmd(command) if windows_paths else _tokenize(command)
    except ValueError:
        return False
    for args in _split_segments(tokens):
        if not args:
            continue
        program = _program_name(args[0])
        lowered_args = [arg.lower() for arg in args[1:]]
        if any(
            marker in Path(item).name
            for item in args
            for marker in USER_INSTALL_NAME_MARKERS
        ):
            return True
        if program in NETWORK_PROGRAMS or program in USER_INSTALL_PROGRAMS:
            return True
        if program in PACKAGE_MANAGERS and any(
                arg in PACKAGE_NETWORK_SUBCOMMANDS for arg in lowered_args):
            return True
        if program in {"python", "python3"}:
            subcommand = _argument_subcommand(lowered_args, "pip")
            if subcommand in PACKAGE_NETWORK_SUBCOMMANDS:
                return True
        if (
            program == "git"
            and _git_subcommand(args[1:]) in INSTALL_NETWORK_GIT_SUBCOMMANDS
        ):
            return True
        for nested in _embedded_commands(args):
            if _is_install_network_command(
                    _join_tokens(nested, shell_dialect=shell_dialect),
                    shell_dialect=shell_dialect):
                return True
    return False


def _expand_home_path_token(
    token: str,
    user_home: Optional[Path],
) -> Optional[str]:
    """Expand only leading HOME forms; other dynamic variables remain audited."""
    if user_home is None:
        return token
    home = str(Path(user_home).expanduser().resolve())
    normalized = token
    for prefix in ("${HOME}", "$HOME", "%USERPROFILE%"):
        if normalized == prefix:
            return home
        if normalized.lower().startswith(prefix.lower() + "/"):
            return home + normalized[len(prefix):]
        if normalized.lower().startswith(prefix.lower() + "\\"):
            return home + normalized[len(prefix):]
    if normalized == "~":
        return home
    if normalized.startswith("~/"):
        return home + normalized[1:]
    return token


_SUBSTITUTION_OUTPUT_PROGRAMS = frozenset({
    "echo", "printf", "test", "[", "true", "false",
})


def _first_segment_program(tokens: Sequence[str]) -> str:
    for segment in _split_segments(tokens):
        if not segment:
            continue
        index = _effective_program_index(segment)
        return _program_name(segment[index])
    return ""


def audit_command(
    command: str,
    cwd: Path,
    workspace_root: Path,
    *,
    network_allowed: bool = False,
    shell_dialect: str = "posix",
    user_home: Optional[Path] = None,
    extra_write_roots: Sequence[Path] = (),
    os_enforced: bool = False,
) -> Optional[str]:
    """Static command audit; returns a hard-deny reason or ``None``."""
    if "\x00" in command:
        return "命令包含 NUL 字符"
    windows_paths = shell_dialect == "cmd"
    if windows_paths:
        preflight = _audit_cmd_preflight(command)
        if preflight:
            return preflight
    try:
        tokens = _tokenize_cmd(command) if windows_paths else _tokenize(command)
    except ValueError as error:
        return f"命令无法解析: {error}"
    privilege = _privilege_escalation(tokens)
    if privilege:
        return f"禁止提权命令: {privilege}"
    roots = [
        Path(workspace_root).resolve(),
        *[Path(root).resolve() for root in extra_write_roots],
    ]
    violation = audit_argv_paths(
        tokens, cwd, roots, skip_program=False,
        network_allowed=network_allowed, shell_context=True,
        windows_paths=windows_paths, user_home=user_home,
        raw_command=command)
    if violation:
        return violation

    if user_home is None and ("$HOME" in command or "${HOME}" in command):
        return "禁止通过 HOME 展开访问用户主目录"
    substitutions = (
        command_substitutions(command)
        if shell_dialect != "cmd" else []
    )
    if "`" in command or "$(" in command:
        if not os_enforced:
            return "禁止命令替换/反引号（可绕过路径审计；请拆分为明确命令）"
        if substitutions:
            program = _first_segment_program(tokens)
            if program not in _SUBSTITUTION_OUTPUT_PROGRAMS:
                return (
                    "命令替换仅允许用于 echo/printf 等只读输出命令")
            for inner in substitutions:
                inner_risk, inner_reason = classify_command(
                    inner, shell_dialect=shell_dialect)
                if inner_risk != RISK_ALLOW:
                    return (
                        "命令替换包含非只读命令: "
                        + (inner_reason or inner_risk))
                inner_violation = audit_command(
                    inner,
                    cwd,
                    workspace_root,
                    network_allowed=network_allowed,
                    shell_dialect=shell_dialect,
                    user_home=user_home,
                    extra_write_roots=extra_write_roots,
                    os_enforced=os_enforced,
                )
                if inner_violation:
                    return f"命令替换违规: {inner_violation}"

    for nested in _embedded_commands(tokens):
        nested_command = (
            nested[0] if len(nested) == 1
            else _join_tokens(nested, shell_dialect=shell_dialect)
        )
        nested_violation = audit_command(
            nested_command,
            cwd,
            workspace_root,
            network_allowed=network_allowed,
            shell_dialect=shell_dialect,
            user_home=user_home,
            extra_write_roots=extra_write_roots,
            os_enforced=os_enforced,
        )
        if nested_violation:
            return f"嵌套命令违规: {nested_violation}"
    return None


def _privilege_escalation(tokens: Sequence[str]) -> str:
    for args in _split_segments(tokens):
        if args and _program_name(args[0]) in _PRIVILEGE_PROGRAMS:
            return _program_name(args[0])
        for nested in _embedded_commands(args):
            privilege = _privilege_escalation(nested)
            if privilege:
                return privilege
    return ""


def _audit_cmd_preflight(command: str) -> Optional[str]:
    if _CMD_VARIABLE.search(command):
        return "禁止使用 cmd 环境变量展开构造路径（可能绕过路径审计）"
    if _CMD_DELAYED_VARIABLE.search(command):
        return "禁止使用 cmd 延迟展开变量（可能绕过路径审计）"
    if _powershell_encoded_command(command):
        return "禁止执行编码后的 PowerShell 命令（无法静态审计）"
    return None


def _powershell_encoded_command(command: str) -> bool:
    lowered = command.lower()
    if "powershell" not in lowered and "pwsh" not in lowered:
        return False
    return bool(re.search(
        r"(?:^|\s)-(?:e|ec|enc|enco|encod|encode|encoded|encodedcommand)"
        r"(?:\s|:|$)",
        lowered,
    ))


def _token_is_quoted(raw_command: str, token: str) -> bool:
    if not raw_command or not token:
        return False
    return (
        f"'{token}'" in raw_command
        or f'"{token}"' in raw_command
    )


def _can_skip_pattern(
    token: str,
    *,
    raw_command: str,
    shell_context: bool,
    require_quoted: bool,
) -> bool:
    if not shell_context:
        return True
    if require_quoted:
        return _token_is_quoted(raw_command, token)
    if any(char in token for char in "*?["):
        return _token_is_quoted(raw_command, token)
    return True


def _mark_pattern_segment(
    segment: Sequence[tuple[int, str]],
    skipped: set[int],
    *,
    raw_command: str,
    shell_context: bool,
) -> None:
    if not segment:
        return
    raw_tokens = [token for _index, token in segment]
    program_index = _effective_program_index(raw_tokens)
    program = _program_name(raw_tokens[program_index])
    args = list(segment[program_index + 1:])

    def mark(index: int, token: str, *, require_quoted: bool = False) -> None:
        if _can_skip_pattern(
            token,
            raw_command=raw_command,
            shell_context=shell_context,
            require_quoted=require_quoted,
        ):
            skipped.add(index)

    if program == "find":
        index = 0
        while index < len(args):
            arg_index, token = args[index]
            if token in _FIND_PATTERN_OPTIONS:
                if index + 1 < len(args):
                    value_index, value = args[index + 1]
                    mark(value_index, value, require_quoted=True)
                index += 2
                continue
            if token in _FIND_EXEC_OPTIONS:
                _mark_pattern_segment(
                    args[index + 1:],
                    skipped,
                    raw_command=raw_command,
                    shell_context=shell_context,
                )
                break
            index += 1
        return

    if program in _GREP_PROGRAMS:
        pattern_seen = False
        index = 0
        while index < len(args):
            arg_index, token = args[index]
            if token == "--":
                if not pattern_seen and index + 1 < len(args):
                    mark(args[index + 1][0], args[index + 1][1])
                    pattern_seen = True
                    index += 2
                else:
                    index += 1
                continue
            if token in {"-e", "--regexp"}:
                if index + 1 < len(args):
                    mark(args[index + 1][0], args[index + 1][1])
                pattern_seen = True
                index += 2
                continue
            if token.startswith("--regexp="):
                pattern_seen = True
                index += 1
                continue
            if token in {"-f", "--file"}:
                pattern_seen = True
                index += 2
                continue
            if token.startswith("--"):
                if token in _GREP_LONG_VALUE_OPTIONS and index + 1 < len(args):
                    index += 2
                    continue
                index += 1
                continue
            if token.startswith("-") and token != "-":
                flags = token[1:]
                consumed_next = False
                position = 0
                while position < len(flags):
                    flag = flags[position]
                    rest = flags[position + 1:]
                    if flag == "e":
                        pattern_seen = True
                        if rest:
                            mark(arg_index, token)
                        elif index + 1 < len(args):
                            mark(args[index + 1][0], args[index + 1][1])
                            consumed_next = True
                        break
                    if flag == "f":
                        pattern_seen = True
                        if not rest:
                            consumed_next = True
                        break
                    if flag in {"m", "A", "B", "C"} and not rest:
                        consumed_next = True
                        break
                    position += 1
                index += 2 if consumed_next else 1
                continue
            if not pattern_seen:
                mark(arg_index, token)
                pattern_seen = True
            index += 1
        return

    if program in _SCRIPT_PROGRAMS:
        is_awk = program in _AWK_PROGRAMS
        pattern_options = {"-e", "--source"} if is_awk else {
            "-e", "--expression"}
        pattern_seen = False
        index = 0
        while index < len(args):
            arg_index, token = args[index]
            if token in pattern_options:
                if index + 1 < len(args):
                    mark(args[index + 1][0], args[index + 1][1])
                pattern_seen = True
                index += 2
                continue
            if token in {"-f", "--file"}:
                pattern_seen = True
                index += 2
                continue
            if is_awk and token in {"-F", "-v"}:
                index += 2
                continue
            if token.startswith("-") and token != "-":
                if is_awk and (
                    token.startswith("-F") or token.startswith("-v")
                ):
                    mark(arg_index, token)
                elif token in {"-l", "--line-length"}:
                    index += 2
                    continue
                index += 1
                continue
            if not pattern_seen:
                mark(arg_index, token)
                pattern_seen = True
            index += 1


def _pattern_skip_indices(
    tokens: Sequence[str],
    raw_command: str,
    *,
    shell_context: bool,
) -> set[int]:
    skipped: set[int] = set()
    segment: list[tuple[int, str]] = []
    for index, token in enumerate(tokens):
        if token in SEPARATORS or token in REDIRECTS:
            _mark_pattern_segment(
                segment,
                skipped,
                raw_command=raw_command,
                shell_context=shell_context,
            )
            segment = []
            continue
        segment.append((index, token))
    _mark_pattern_segment(
        segment,
        skipped,
        raw_command=raw_command,
        shell_context=shell_context,
    )
    return skipped


def audit_argv_paths(
    tokens: Sequence[str],
    cwd: Path,
    allowed_roots: Sequence[Path],
    *,
    skip_program: bool,
    network_allowed: bool = False,
    shell_context: bool = False,
    windows_paths: bool = False,
    user_home: Optional[Path] = None,
    raw_command: str = "",
) -> Optional[str]:
    roots = [Path(root).resolve() for root in allowed_roots]
    cwd = Path(cwd).resolve()
    skipped_patterns = _pattern_skip_indices(
        tokens, raw_command, shell_context=shell_context)
    if not network_allowed:
        network = _network_violation(tokens)
        if network:
            return network
    for index, raw in enumerate(tokens):
        if not raw or raw in SEPARATORS or raw in REDIRECTS:
            continue
        if skip_program and index == 0:
            continue
        if index in skipped_patterns:
            continue
        candidates = [raw]
        assigned = _PATH_ASSIGNMENT.match(raw)
        if assigned:
            candidates = [assigned.group(1)]
        for token in candidates:
            if shell_context:
                expanded_token = _expand_home_path_token(token, user_home)
                if expanded_token is not None:
                    token = expanded_token
                if _DYNAMIC_PATH_VARIABLE.search(token):
                    return "禁止使用 HOME/PWD/OLDPWD 变量构造访问路径"
                if windows_paths and re.search(
                        r"%USERPROFILE%", token, re.IGNORECASE):
                    return "禁止使用 USERPROFILE 变量构造访问路径"
            if _is_url(token) or token in _SAFE_DEVICE_PATHS:
                continue
            if windows_paths and _WINDOWS_OPTION.match(token):
                continue
            if token.startswith("-") and "/" not in token and "=" not in token:
                continue
            if token.startswith("-") and "=" in token:
                token = token.split("=", 1)[1]
            if shell_context:
                if _SHELL_VARIABLE.search(token) and "/" in token:
                    return "禁止在路径参数中使用 shell 变量展开（可能绕过路径审计）"
                if (
                    windows_paths
                    and _CMD_VARIABLE.search(token)
                    and user_home is None
                ):
                    return "禁止使用 cmd 环境变量展开构造路径（可能绕过路径审计）"
                if windows_paths and _CMD_DELAYED_VARIABLE.search(token):
                    return "禁止使用 cmd 延迟展开变量（可能绕过路径审计）"
            if (
                windows_paths
                and _WINDOWS_ABSOLUTE_PATH.match(token)
                and os.name != "nt"
            ):
                return f"路径越出 Sandbox 允许范围: {token}"
            glob_violation = _audit_expanded_globs(
                token, cwd, roots, windows_paths=windows_paths)
            if glob_violation:
                return glob_violation
            sensitive_token = _looks_like_sensitive_path_token(
                token, cwd, roots, windows_paths=windows_paths)
            if not sensitive_token and not _looks_like_path(
                    token, cwd, windows_paths=windows_paths):
                continue
            resolved = _resolve_token(
                token, cwd, windows_paths=windows_paths)
            if resolved is None:
                continue
            if _contains_sensitive_path(resolved, roots):
                return f"禁止访问敏感路径: {resolved}"
            if any(_inside(resolved, root) for root in roots):
                if _is_hardlinked_file(resolved):
                    return f"禁止通过硬链接访问工作区文件: {resolved}"
                continue
            if index == 0 and (
                _is_system_executable(resolved)
                or not _has_path_separator(token)
            ):
                continue
            return f"路径越出 Sandbox 允许范围: {resolved}"
    return None


def _network_violation(tokens: Sequence[str]) -> Optional[str]:
    segment: List[str] = []
    segments: List[List[str]] = []
    for token in tokens:
        if token in SEPARATORS or token in REDIRECTS:
            if segment:
                segments.append(segment)
                segment = []
        else:
            segment.append(token)
    if segment:
        segments.append(segment)
    for args in segments:
        if not args:
            continue
        original_program = _program_name(args[0])
        if original_program == "env":
            nested_env = _unwrap_env(args[1:])
            if nested_env:
                nested_violation = _network_violation(nested_env)
                if nested_violation:
                    return nested_violation
        program_index = _effective_program_index(args)
        program = _program_name(args[program_index])
        program_args = args[program_index + 1:]
        subcommand = program_args[0].lower() if program_args else ""
        if program in NETWORK_PROGRAMS:
            return f"网络已禁用，拒绝执行 {program}"
        if program == "openssl" and subcommand == "s_client":
            return "网络已禁用，拒绝执行 openssl s_client"
        if program == "git":
            git_subcommand = _git_subcommand(program_args)
            if git_subcommand in NETWORK_GIT_SUBCOMMANDS:
                return f"网络已禁用，拒绝执行 git {git_subcommand}"
        if program in PACKAGE_MANAGERS and any(
                arg.lower() in PACKAGE_NETWORK_SUBCOMMANDS
                for arg in program_args):
            return f"网络已禁用，拒绝执行 {program} 网络操作"
        for nested_tokens in _embedded_commands(args):
            violation = _network_violation(nested_tokens)
            if violation:
                return violation
    return None


__all__ = [
    "DEFAULT_USER_INSTALL_DIRS",
    "SYSTEM_READ_ROOTS",
    "audit_argv_paths",
    "audit_command",
    "detect_user_install_command",
]
