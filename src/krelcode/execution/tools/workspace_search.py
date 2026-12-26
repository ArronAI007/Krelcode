"""Workspace text-search backends with a security-equivalent fallback.

The public tool contract is still implemented by ``GrepTool``.  This module
separates the backend concern so ripgrep can accelerate the hot path without
weakening the existing file boundary:

* candidate files are enumerated and filtered by the Python security helpers;
* ripgrep receives only those already-safe regular files, never a raw directory;
* a JSON parse or unsupported-regex failure discards ripgrep output and reruns
  the same bounded search in Python;
* every emitted match is re-checked against the workspace and secret policy.

The Python backend remains the zero-dependency reference implementation.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import re
import shutil
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from krelcode.contracts.tool import TurnAbortSignal
from krelcode.core.fsutils import is_pruned_dir
from .paths import safe_file_in_workspace
from .workspace_files import iter_workspace_files
from krelcode.core.process import process_isolation_kwargs, stop_process_tree
from krelcode.core.secret_guard import classify_secret_path

MAX_LINE_CHARS = 300
#: 单次 ripgrep 调用的 argv 预算。1k~2k 文件（~120KB）走一次性调用；
#: 超限才分批，避免在 ARG_MAX 较小的平台上 execve 失败。
_ARGV_BUDGET = 256_000
_BATCH_ARGV_BUDGET = 96_000
_RIPGREP_STREAM_LIMIT = 16 * 1024 * 1024


@dataclass(frozen=True)
class SearchMatch:
    path: str
    line: int
    text: str


@dataclass(frozen=True)
class SearchBatch:
    matches: Tuple[SearchMatch, ...]
    truncated: bool
    files_scanned: int
    backend: str


class RipgrepExecutionError(RuntimeError):
    """The trusted ripgrep backend could not produce a compatible result."""


class WorkspaceSearcher:
    """Run a bounded workspace regex search with automatic backend fallback."""

    def __init__(self, *, backend: str = "auto", rg_path: Optional[str] = None) -> None:
        if backend not in {"auto", "ripgrep", "python"}:
            raise ValueError("backend 必须是 auto / ripgrep / python")
        self.backend = backend
        self._rg_path = rg_path
        self._rg_checked = rg_path is not None
        self._file_index = WorkspaceFileIndex()

    async def search(
        self,
        *,
        pattern: str,
        regex: re.Pattern[str],
        base: Path,
        workspace_root: Path,
        include: Optional[str],
        ignore_case: bool,
        max_results: int,
        abort: TurnAbortSignal,
    ) -> SearchBatch:
        files = await asyncio.to_thread(
            self._file_index.files, base, workspace_root, include, abort)
        abort.check()
        if not files:
            backend = "python"
            if self.backend != "python" and self._resolve_rg() is not None:
                backend = "ripgrep"
            return SearchBatch((), False, 0, backend)

        if self.backend != "python" and _ripgrep_pattern_compatible(pattern):
            rg = self._resolve_rg()
            if rg is None and self.backend == "ripgrep":
                return await _python_search(
                    regex=regex,
                    files=files,
                    workspace_root=workspace_root,
                    max_results=max_results,
                    abort=abort,
                    backend="python",
                )
            if rg is not None:
                try:
                    return await _ripgrep_search(
                        rg_path=rg,
                        pattern=pattern,
                        regex=regex,
                        files=files,
                        workspace_root=workspace_root,
                        ignore_case=ignore_case,
                        max_results=max_results,
                        abort=abort,
                    )
                except RipgrepExecutionError:
                    # Unsupported Rust-regex features, transient file removal or
                    # a malformed backend response must not change semantics.
                    pass

        return await _python_search(
            regex=regex,
            files=files,
            workspace_root=workspace_root,
            max_results=max_results,
            abort=abort,
            backend="python",
        )

    def _resolve_rg(self) -> Optional[str]:
        if not self._rg_checked:
            self._rg_path = shutil.which("rg")
            self._rg_checked = True
        return self._rg_path


class WorkspaceFileIndex:
    """Short-lived safe-file index for repeated grep calls.

    Building the candidate list requires a directory walk plus a per-file
    safety/binary check. Reuse it while the directory tree is unchanged; a
    directory mtime signature catches file creation/removal, including in
    nested directories. Content changes are intentionally not part of the
    key: path-based secret classification is stable, and a changed binary file
    is still re-checked by the search backend.
    """

    def __init__(self, *, max_entries: int = 8, ttl_seconds: float = 30.0):
        self.max_entries = max(1, int(max_entries))
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self._lock = threading.RLock()
        self._entries: Dict[
            tuple[str, str, Optional[str]],
            tuple[tuple[Path, ...], tuple[tuple[str, int], ...], float],
        ] = {}

    @staticmethod
    def _tree_signature(
        base: Path,
        abort: Optional[TurnAbortSignal] = None,
    ) -> tuple[tuple[str, int], ...]:
        rows: List[tuple[str, int]] = []
        root = base
        for current, dirs, _files in os.walk(base):
            if abort is not None:
                abort.check()
            dirs[:] = sorted(
                name for name in dirs
                if not is_pruned_dir(name)
                and not Path(current, name).is_symlink()
            )
            try:
                stamp = Path(current).stat().st_mtime_ns
                rows.append((
                    Path(current).relative_to(root).as_posix(),
                    stamp,
                ))
            except (OSError, ValueError):
                continue
        return tuple(rows)

    def files(
        self,
        base: Path,
        workspace_root: Path,
        include: Optional[str],
        abort: TurnAbortSignal,
    ) -> tuple[Path, ...]:
        key = (str(base), str(workspace_root), include)
        signature = self._tree_signature(base, abort)
        now = time.monotonic()
        with self._lock:
            cached = self._entries.get(key)
            if (
                cached is not None
                and cached[1] == signature
                and now < cached[2]
            ):
                return cached[0]
        files = tuple(_iter_safe_search_files(
            base, workspace_root, include=include, abort=abort))
        with self._lock:
            self._entries[key] = (
                files, signature, now + self.ttl_seconds)
            while len(self._entries) > self.max_entries:
                self._entries.pop(next(iter(self._entries)))
        return files


def _iter_safe_search_files(
    base: Path,
    workspace_root: Path,
    *,
    include: Optional[str],
    abort: Optional[TurnAbortSignal] = None,
) -> tuple[Path, ...]:
    """Yield sorted, real, non-secret candidate files without reading contents."""
    candidates = [
        (item.relative, str(item.path), item.path)
        for item in iter_workspace_files(
            base=base,
            workspace_root=workspace_root,
            include=include,
            abort=abort,
        )
        # ripgrep 默认仍会报告 NUL 字节之前的命中（实测），所以二进制判定
        # 必须在候选枚举期完成：两条 backend 共用同一份候选集合。
        if not _is_probably_binary(item.path)
    ]
    candidates.sort(key=lambda item: (item[0], item[1]))
    return tuple(path for _, _, path in candidates)


def _is_probably_binary(path: Path) -> bool:
    """Legacy NUL-byte guard for the Python backend (ripgrep skips binaries)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return False
    try:
        return b"\x00" in os.read(fd, 8192)
    except OSError:
        return False
    finally:
        os.close(fd)


def _ripgrep_pattern_compatible(pattern: str) -> bool:
    """Conservatively reject Python-only regex features unsupported by Rust.

    Python must remain the semantic reference. Letting ripgrep consume a
    pattern whose syntax it interprets differently can silently omit matches,
    so suspicious constructs are routed to the Python backend before spawning
    a subprocess. The detector is intentionally conservative: a false negative
    hurts performance, while a false positive could change search results.
    """
    in_class = False
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "\\":
            if index + 1 >= len(pattern):
                return False
            escaped = pattern[index + 1]
            if escaped.isdigit() or escaped in {"Z", "G", "K", "R", "X"}:
                return False
            if escaped == "N" and index + 2 < len(pattern) and pattern[index + 2] == "{":
                return False
            if escaped == "g" and index + 2 < len(pattern) and pattern[index + 2] in "<'":
                return False
            index += 2
            continue
        if char == "[" and not in_class:
            in_class = True
            index += 1
            continue
        if char == "]" and in_class:
            in_class = False
            index += 1
            continue
        if in_class:
            index += 1
            continue
        if char == "(" and pattern.startswith("(?", index):
            prefix = pattern[index:index + 4]
            if prefix.startswith(("(?=", "(?!", "(?(", "(?#", "(?>", "(?P=")):
                return False
            if pattern.startswith("(?<=", index) or pattern.startswith("(?<!", index):
                return False
            if pattern.startswith(("(?a", "(?L"), index):
                return False
        if char in "*+?}" and index + 1 < len(pattern) and pattern[index + 1] == "+":
            return False
        index += 1
    return True


async def _ripgrep_search(
    *,
    rg_path: str,
    pattern: str,
    regex: re.Pattern[str],
    files: Sequence[Path],
    workspace_root: Path,
    ignore_case: bool,
    max_results: int,
    abort: TurnAbortSignal,
) -> SearchBatch:
    matches: List[SearchMatch] = []
    truncated = False
    for chunk in _invocations(files):
        abort.check()
        chunk_matches, reached_limit = await _ripgrep_batch(
            rg_path=rg_path,
            pattern=pattern,
            regex=regex,
            files=chunk,
            workspace_root=workspace_root,
            ignore_case=ignore_case,
            remaining=max_results - len(matches),
            abort=abort,
        )
        matches.extend(chunk_matches)
        if reached_limit or len(matches) >= max_results:
            truncated = True
            break
    return SearchBatch(
        matches=tuple(matches[:max_results]),
        truncated=truncated,
        files_scanned=len(files),
        backend="ripgrep",
    )


async def _ripgrep_batch(
    *,
    rg_path: str,
    pattern: str,
    regex: re.Pattern[str],
    files: Sequence[Path],
    workspace_root: Path,
    ignore_case: bool,
    remaining: int,
    abort: TurnAbortSignal,
) -> Tuple[List[SearchMatch], bool]:
    command = [
        rg_path,
        "--json",
        "--no-config",
        "--no-messages",
        "--no-ignore",
        "--no-follow",
        "--sort", "path",
        "--color", "never",
        "--encoding", "utf-8",
    ]
    if ignore_case:
        command.append("--ignore-case")
    # 文件清单走 stdin：一次进程覆盖全部候选，避免按批次反复 spawn/sort。
    # 语义不变——ripgrep 仍然只看到调用方已筛选过的文件，不自行遍历目录。
    command.extend(["-e", pattern, "--", *map(str, files)])
    env = {
        "PATH": os.environ.get("PATH", ""),
        "LC_ALL": "C.UTF-8",
        "NO_COLOR": "1",
    }
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            limit=_RIPGREP_STREAM_LIMIT,
            **process_isolation_kwargs(),
        )
    except (FileNotFoundError, OSError) as exc:
        raise RipgrepExecutionError(f"无法启动 ripgrep: {exc}") from exc
    matches: List[SearchMatch] = []
    reached_limit = False
    try:
        assert process.stdout is not None
        while True:
            abort.check()
            raw = await process.stdout.readline()
            if not raw:
                break
            try:
                event = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError as exc:
                raise RipgrepExecutionError("ripgrep JSON 输出损坏") from exc
            if event.get("type") != "match":
                continue
            parsed = _parse_ripgrep_match(
                event, workspace_root=workspace_root, regex=regex)
            if parsed is None:
                continue
            matches.append(parsed)
            if len(matches) >= remaining:
                reached_limit = True
                break
        if reached_limit:
            await _stop_process(process)
            return matches, True
        returncode = await process.wait()
        if returncode not in {0, 1}:
            stderr = b""
            if process.stderr is not None:
                stderr = await process.stderr.read()
            detail = stderr.decode("utf-8", errors="replace").strip()
            raise RipgrepExecutionError(
                f"ripgrep 执行失败: {detail[:300] or 'unknown error'}")
        return matches, False
    except asyncio.CancelledError:
        await _stop_process(process)
        raise
    except Exception:
        await _stop_process(process)
        raise


def _parse_ripgrep_match(
    event: dict[str, object],
    *,
    workspace_root: Path,
    regex: re.Pattern[str],
) -> Optional[SearchMatch]:
    data = event.get("data")
    if not isinstance(data, dict):
        return None
    path_data = data.get("path")
    lines_data = data.get("lines")
    if not isinstance(path_data, dict) or not isinstance(lines_data, dict):
        return None
    raw_path = path_data.get("text")
    raw_line = lines_data.get("text")
    line_number = data.get("line_number")
    if not isinstance(raw_path, str) or not isinstance(raw_line, str):
        return None
    if not isinstance(line_number, int) or line_number < 1:
        return None
    text = raw_line.rstrip("\r\n")
    if "\x00" in text or regex.search(text) is None:
        return None
    path = Path(raw_path)
    if not safe_file_in_workspace(path, workspace_root):
        return None
    if classify_secret_path(path, workspace_root) is not None:
        return None
    try:
        relative = path.resolve(strict=True).relative_to(
            workspace_root.resolve()).as_posix()
    except (OSError, RuntimeError, ValueError):
        return None
    if len(text) > MAX_LINE_CHARS:
        text = text[:MAX_LINE_CHARS] + "…"
    return SearchMatch(path=relative, line=line_number, text=text)


async def _python_search(
    *,
    regex: re.Pattern[str],
    files: Sequence[Path],
    workspace_root: Path,
    max_results: int,
    abort: TurnAbortSignal,
    backend: str,
) -> SearchBatch:
    return await asyncio.to_thread(
        _python_search_sync,
        regex=regex,
        files=files,
        workspace_root=workspace_root,
        max_results=max_results,
        abort=abort,
        backend=backend,
    )


def _python_search_sync(
    *,
    regex: re.Pattern[str],
    files: Sequence[Path],
    workspace_root: Path,
    max_results: int,
    abort: TurnAbortSignal,
    backend: str,
) -> SearchBatch:
    matches: List[SearchMatch] = []
    truncated = False
    for path in files:
        abort.check()
        if not safe_file_in_workspace(path, workspace_root):
            continue
        if classify_secret_path(path, workspace_root) is not None:
            continue
        fd: Optional[int] = None
        try:
            relative = path.resolve(strict=True).relative_to(
                workspace_root.resolve()).as_posix()
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(path, flags)
            value = os.fstat(fd)
            if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
                continue
            with os.fdopen(
                fd, "r", encoding="utf-8", errors="ignore",
            ) as handle:
                fd = None
                for line_number, line in enumerate(handle, start=1):
                    if "\x00" in line:
                        break
                    if regex.search(line) is None:
                        continue
                    text = line.rstrip("\r\n")
                    if len(text) > MAX_LINE_CHARS:
                        text = text[:MAX_LINE_CHARS] + "…"
                    matches.append(SearchMatch(relative, line_number, text))
                    if len(matches) >= max_results:
                        truncated = True
                        break
        except (OSError, RuntimeError, ValueError):
            continue
        finally:
            if fd is not None:
                os.close(fd)
        if truncated:
            break
    return SearchBatch(
        matches=tuple(matches),
        truncated=truncated,
        files_scanned=len(files),
        backend=backend,
    )


def _invocations(files: Sequence[Path]) -> Iterable[Sequence[Path]]:
    """把文件清单切成"进程调用"单元。

    典型仓库（1~2k 文件）整批放进一次 argv，省掉逐批 spawn + 逐批 sort；
    超过 ``_ARGV_BUDGET`` 时才退回分批，避免依赖 ``--files-from``
    （并非所有 ripgrep 构建都带这个 flag）。
    """
    total = sum(len(str(path)) + 1 for path in files)
    if total <= _ARGV_BUDGET:
        yield tuple(files)
        return
    batch: List[Path] = []
    chars = 0
    for path in files:
        size = len(str(path)) + 1
        if batch and chars + size > _BATCH_ARGV_BUDGET:
            yield tuple(batch)
            batch = []
            chars = 0
        batch.append(path)
        chars += size
    if batch:
        yield tuple(batch)


async def _stop_process(process: asyncio.subprocess.Process) -> None:
    await stop_process_tree(process, force=True, timeout=1.0)




async def filter_files_containing(
    *,
    files: Sequence[Path],
    needle: str,
    abort: TurnAbortSignal,
    backend: str = "auto",
    rg_path: Optional[str] = None,
) -> Tuple[Path, ...]:
    """返回文件清单中**包含该字面量**的子集（不读文件内容的 Python 兜底）。

    用于"先用文本预筛、再用 AST 精确判定"的检索（例如 ``find_refs``）：
    预筛只允许漏掉不可能匹配的文件，因此任何 backend 异常都退回完整清单，
    正确性由调用方的语法判定兜底。
    """
    ordered = tuple(files)
    if not ordered:
        return ()
    if backend != "python":
        path = rg_path if rg_path is not None else shutil.which("rg")
        if path is None:
            if backend == "ripgrep":
                return ordered
        else:
            try:
                return await _ripgrep_files_containing(
                    rg_path=path, needle=needle, files=ordered, abort=abort)
            except RipgrepExecutionError:
                return ordered
    return await asyncio.to_thread(_python_files_containing, ordered, needle, abort)


async def _ripgrep_files_containing(
    *,
    rg_path: str,
    needle: str,
    files: Sequence[Path],
    abort: TurnAbortSignal,
) -> Tuple[Path, ...]:
    found: List[Path] = []
    for chunk in _invocations(files):
        abort.check()
        command = [
            rg_path,
            "--no-config",
            "--no-messages",
            "--no-ignore",
            "--no-follow",
            "--color", "never",
            "--fixed-strings",
            "--files-with-matches",
            "-e", needle,
            "--", *map(str, chunk),
        ]
        env = {
            "PATH": os.environ.get("PATH", ""),
            "LC_ALL": "C.UTF-8",
            "NO_COLOR": "1",
        }
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                limit=_RIPGREP_STREAM_LIMIT,
                **process_isolation_kwargs(),
            )
        except (FileNotFoundError, OSError) as exc:
            raise RipgrepExecutionError(f"无法启动 ripgrep: {exc}") from exc
        try:
            stdout, stderr = await process.communicate()
        except asyncio.CancelledError:
            await _stop_process(process)
            raise
        except Exception:
            await _stop_process(process)
            raise
        if process.returncode not in {0, 1}:
            detail = stderr.decode("utf-8", errors="replace").strip()
            raise RipgrepExecutionError(
                f"ripgrep 预筛失败: {detail[:300] or 'unknown error'}")
        for line in stdout.decode("utf-8", errors="replace").splitlines():
            if line:
                found.append(Path(line))
    return tuple(found)


def _python_files_containing(
    files: Sequence[Path],
    needle: str,
    abort: TurnAbortSignal,
) -> Tuple[Path, ...]:
    found: List[Path] = []
    for path in files:
        abort.check()
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as handle:
                for line in handle:
                    if needle in line:
                        found.append(path)
                        break
        except OSError:
            found.append(path)  # 读不了就交给调用方判定，宁可多算不可漏
    return tuple(found)



__all__ = [
    "RipgrepExecutionError",
    "SearchBatch",
    "SearchMatch",
    "WorkspaceSearcher",
    "filter_files_containing",
]
