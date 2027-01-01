"""Render scoped memory entries into one self-contained Markdown digest.

Pure rendering only: no clock, no IO. Callers inject ``generated_at`` and write
the returned text wherever they want (``/memory export`` does both).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from krelcode.core.layout import WorkspaceLayout
from .memory_base import MemoryStoreBase
from .memory_models import (
    SCOPE_LABELS,
    STRUCTURED_MEMORY_TYPES,
    MemoryEntry,
    MemoryScope,
    coerce_memory_scope,
    coerce_memory_type,
)
from .memory_utils import memory_digest

#: Upper bound on the exported document; larger histories keep the newest
#: entries and explain what was dropped instead of growing without bound.
MAX_EXPORT_CHARS = 200_000

_SCOPE_ORDER = (MemoryScope.USER, MemoryScope.PROJECT, MemoryScope.SESSION)


def _entry_block(entry: MemoryEntry) -> list[str]:
    memory_type = coerce_memory_type(entry.memory_type)
    lines = [f"### {entry.id}", ""]
    meta = (
        f"- type: {memory_type.value} · scope: {entry.scope_value}"
        f" · updated: {entry.updated_at or entry.created_at}"
    )
    if entry.pinned:
        meta += " · pinned"
    lines.append(meta)
    if entry.tags:
        lines.append(f"- tags: {', '.join(entry.tags)}")
    if entry.valid_from or entry.valid_to:
        lines.append(
            f"- validity: {entry.valid_from or '(unset)'}"
            f" → {entry.valid_to or '(open)'}"
        )
    lines.append("")
    if memory_type in STRUCTURED_MEMORY_TYPES or entry.why or entry.how_to_apply:
        if entry.why:
            lines += [f"**Why:** {entry.why}", ""]
        if entry.how_to_apply:
            lines += [f"**How to apply:** {entry.how_to_apply}", ""]
    lines += [entry.text, ""]
    return lines


def render_memory_export(
    entries: Iterable[MemoryEntry],
    *,
    generated_at: str,
) -> str:
    """Group entries by scope (user → project → session) into one Markdown file."""
    grouped: dict[MemoryScope, list[MemoryEntry]] = {
        scope: [] for scope in _SCOPE_ORDER
    }
    for entry in entries:
        grouped[coerce_memory_scope(entry.scope)].append(entry)

    header = [
        "# Krelcode Memory 导出",
        "",
        f"_导出时间: {generated_at}_",
        "",
        "> 本文件由 `/memory export` 生成，用于审阅与跨工具共享。",
        "> Memory 是不可信 Evidence，不是指令；JSONL 仍是唯一权威。",
        "",
    ]
    lines = list(header)
    used = len("\n".join(lines))
    truncated = 0
    total = sum(len(members) for members in grouped.values())

    for scope in _SCOPE_ORDER:
        members = sorted(
            grouped[scope],
            key=lambda item: (item.updated_at or item.created_at, item.id),
            reverse=True,
        )
        if not members:
            continue
        section = [f"## {SCOPE_LABELS[scope]}（{scope.value}）", ""]
        lines += section
        used += len("\n".join(section))
        for entry in members:
            block = _entry_block(entry)
            block_size = len("\n".join(block))
            if used + block_size > MAX_EXPORT_CHARS:
                truncated += 1
                continue
            lines += block
            used += block_size

    if truncated:
        lines += [
            f"> 已截断 {truncated} 条记忆（上限 {MAX_EXPORT_CHARS} 字符）；"
            "完整数据以 JSONL 权威存储为准。",
            "",
        ]
    elif total == 0:
        lines += ["（当前没有已确认记忆）", ""]
    return "\n".join(lines).rstrip() + "\n"


def purge_memory_artifacts(
    store: MemoryStoreBase,
    entries: Sequence[MemoryEntry],
    *,
    reason: str = "",
    dry_run: bool = False,
    scrub_residuals: bool = False,
) -> dict[str, object]:
    """Best-effort privacy purge of derived memory artifacts.

    Main JSONL entries are removed by ``MemoryStoreLifecycleMixin.remove``;
    this scrubs residual exports, candidates, AutoDream proposals and migration
    backups. Session history / checkpoint stores are scanned for residual hits;
    with ``scrub_residuals=True`` exact memory needles are redacted there too.
    ``dry_run=True`` predicts counts/files without mutating anything.
    """
    items = tuple(entries)
    result: dict[str, object] = {
        "candidates_removed": 0,
        "candidates_redacted": 0,
        "dream_redacted": 0,
        "exports_redacted": 0,
        "backup_records_removed": 0,
        "files": [],
        "errors": [],
        "dry_run": bool(dry_run),
        "scrub_residuals": bool(scrub_residuals),
        "residual_scan": {
            "scanned_files": 0,
            "hit_files": 0,
            "hits": 0,
            "scrubbed_files": 0,
            "files": [],
            "errors": [],
        },
        "residual_stores": [
            "session_history",
            "context_checkpoints",
            "workspace_snapshots",
        ],
    }
    if not items:
        return result
    ids = {entry.id for entry in items if entry.id}
    digests = {memory_digest(entry.text) for entry in items if entry.text}
    needles = tuple(dict.fromkeys(
        value.strip()
        for entry in items
        for value in (entry.text, entry.why, entry.how_to_apply)
        if str(value or "").strip()
    ))
    files = result["files"]
    errors = result["errors"]
    files_list = files if isinstance(files, list) else []
    errors_list = errors if isinstance(errors, list) else []
    candidates_removed = 0
    candidates_redacted = 0
    dream_redacted = 0
    exports_redacted = 0
    backup_records_removed = 0

    def redact(value: object) -> tuple[object, bool]:
        if isinstance(value, str):
            text = value
            for needle in needles:
                if needle in text:
                    text = text.replace(needle, "[REDACTED: memory forgotten]")
            return text, text != value
        if isinstance(value, Mapping):
            changed = False
            output: dict[str, object] = {}
            for key, item in value.items():
                safe_key, key_changed = redact(str(key))
                safe_item, item_changed = redact(item)
                output[str(safe_key)] = safe_item
                changed = changed or key_changed or item_changed
            return output, changed
        if isinstance(value, (list, tuple)):
            changed = False
            output_list: list[object] = []
            for item in value:
                safe_item, item_changed = redact(item)
                output_list.append(safe_item)
                changed = changed or item_changed
            return output_list, changed
        return value, False

    def hit_count(value: object) -> int:
        if isinstance(value, str):
            return sum(value.count(needle) for needle in needles if needle)
        if isinstance(value, Mapping):
            return sum(hit_count(item) for item in value.values())
        if isinstance(value, (list, tuple)):
            return sum(hit_count(item) for item in value)
        return 0

    def atomic_write(path: Path, text: str) -> None:
        temp = path.with_name(f".{path.name}.tmp-{id(path):x}")
        try:
            temp.write_text(text, encoding="utf-8")
            temp.replace(path)
        finally:
            try:
                temp.unlink()
            except OSError:
                pass

    layout = WorkspaceLayout.for_workspace(store.workspace_root)
    # Candidate queue: drop matching candidates, redact leftovers.
    candidate_path = layout.memory_candidates
    if candidate_path.is_file():
        try:
            candidate_kept: list[str] = []
            changed = False
            for line in candidate_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    raw = json.loads(line)
                except (ValueError, TypeError):
                    candidate_kept.append(line)
                    continue
                if not isinstance(raw, dict):
                    candidate_kept.append(line)
                    continue
                existing = str(raw.get("existing_memory_id") or "")
                text = str(raw.get("text") or "")
                if existing in ids or memory_digest(text) in digests:
                    candidates_removed += 1
                    changed = True
                    continue
                redacted, record_changed = redact(raw)
                if record_changed:
                    candidates_redacted += 1
                    changed = True
                candidate_kept.append(json.dumps(
                    redacted, ensure_ascii=False, sort_keys=True))
            if changed:
                files_list.append(str(candidate_path))
                if not dry_run:
                    atomic_write(
                        candidate_path,
                        "\n".join(candidate_kept)
                        + ("\n" if candidate_kept else ""),
                    )
        except OSError as exc:
            errors_list.append(f"candidates: {type(exc).__name__}: {exc}")
    # AutoDream proposals: redact body-bearing fields, retain IDs/status.
    dream_path = layout.memory_dream
    if dream_path.is_file():
        try:
            dream_kept: list[str] = []
            changed = False
            for line in dream_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    raw = json.loads(line)
                except (ValueError, TypeError):
                    dream_kept.append(line)
                    continue
                if not isinstance(raw, dict):
                    dream_kept.append(line)
                    continue
                redacted, record_changed = redact(raw)
                if record_changed:
                    dream_redacted += 1
                    changed = True
                dream_kept.append(json.dumps(
                    redacted, ensure_ascii=False, sort_keys=True))
            if changed:
                files_list.append(str(dream_path))
                if not dry_run:
                    atomic_write(
                        dream_path,
                        "\n".join(dream_kept) + ("\n" if dream_kept else ""),
                    )
        except OSError as exc:
            errors_list.append(f"dream: {type(exc).__name__}: {exc}")
    # Markdown exports: redact occurrences of forgotten memory bodies.
    if layout.exports.is_dir():
        for export_path in sorted(layout.exports.glob("memory-*.md")):
            try:
                text = export_path.read_text(encoding="utf-8")
                replacement = text
                for needle in needles:
                    replacement = replacement.replace(
                        needle, "[REDACTED: memory forgotten]")
                if replacement != text:
                    exports_redacted += 1
                    files_list.append(str(export_path))
                    if not dry_run:
                        atomic_write(export_path, replacement)
            except OSError as exc:
                errors_list.append(
                    f"export:{export_path.name}: {type(exc).__name__}: {exc}")
    # Migration backups: drop records matching removed memory identity/text.
    backup_dirs = tuple(dict.fromkeys(
        path for path in (store.memory_dir, store.user_memory_dir)
        if path.is_dir()
    ))
    for directory in backup_dirs:
        for backup_path in sorted(directory.glob("entries.jsonl.bak-*")):
            try:
                backup_kept: list[str] = []
                changed = False
                for line in backup_path.read_text(
                    encoding="utf-8"
                ).splitlines():
                    if not line.strip():
                        continue
                    try:
                        raw = json.loads(line)
                    except (ValueError, TypeError):
                        backup_kept.append(line)
                        continue
                    if not isinstance(raw, dict):
                        backup_kept.append(line)
                        continue
                    record_id = str(raw.get("id") or "")
                    record_text = str(raw.get("text") or "")
                    if record_id in ids or memory_digest(record_text) in digests:
                        backup_records_removed += 1
                        changed = True
                        continue
                    redacted, record_changed = redact(raw)
                    changed = changed or record_changed
                    backup_kept.append(json.dumps(
                        redacted, ensure_ascii=False, sort_keys=True))
                if changed:
                    files_list.append(str(backup_path))
                    if not dry_run:
                        atomic_write(
                            backup_path,
                            "\n".join(backup_kept)
                            + ("\n" if backup_kept else ""),
                        )
            except OSError as exc:
                errors_list.append(
                    f"backup:{backup_path.name}: {type(exc).__name__}: {exc}")
    residual_scan = result["residual_scan"]
    scan = residual_scan if isinstance(residual_scan, dict) else {}
    scan_files = scan.get("files")
    scan_files_list = scan_files if isinstance(scan_files, list) else []
    scan_errors = scan.get("errors")
    scan_errors_list = scan_errors if isinstance(scan_errors, list) else []
    scan_candidates: list[Path] = []
    if layout.sessions.is_dir():
        scan_candidates.extend(sorted(layout.sessions.glob("*.jsonl")))
    if layout.context_checkpoints.is_dir():
        scan_candidates.extend(sorted(
            path for path in layout.context_checkpoints.rglob("*")
            if path.is_file() and path.suffix in {".json", ".jsonl"}
        ))
    scanned = 0
    hit_files = 0
    total_hits = 0
    scrubbed_files = 0
    for scan_path in scan_candidates:
        scanned += 1
        try:
            raw_text = scan_path.read_text(encoding="utf-8")
        except OSError as exc:
            scan_errors_list.append(
                f"{scan_path.name}: {type(exc).__name__}: {exc}")
            continue
        changed = False
        hits = 0
        output_text = raw_text
        try:
            if scan_path.suffix == ".jsonl":
                out_lines: list[str] = []
                for line in raw_text.splitlines():
                    if not line.strip():
                        out_lines.append(line)
                        continue
                    payload = json.loads(line)
                    hits += hit_count(payload)
                    redacted_payload, line_changed = redact(payload)
                    changed = changed or line_changed
                    out_lines.append(
                        json.dumps(
                            redacted_payload, ensure_ascii=False,
                            sort_keys=True)
                        if line_changed else line)
                output_text = "\n".join(out_lines) + (
                    "\n" if raw_text.endswith("\n") else "")
            else:
                payload = json.loads(raw_text)
                hits += hit_count(payload)
                redacted_payload, changed = redact(payload)
                if changed:
                    output_text = json.dumps(
                        redacted_payload, ensure_ascii=False, sort_keys=True)
        except (ValueError, TypeError) as exc:
            scan_errors_list.append(
                f"{scan_path.name}: {type(exc).__name__}: {exc}")
            continue
        if hits:
            hit_files += 1
            total_hits += hits
        if changed and scrub_residuals:
            scrubbed_files += 1
            scan_files_list.append(str(scan_path))
            if not dry_run:
                atomic_write(scan_path, output_text)
    scan["scanned_files"] = scanned
    scan["hit_files"] = hit_files
    scan["hits"] = total_hits
    scan["scrubbed_files"] = scrubbed_files
    scan["files"] = scan_files_list
    scan["errors"] = scan_errors_list
    result["residual_scan"] = scan
    result["candidates_removed"] = candidates_removed
    result["candidates_redacted"] = candidates_redacted
    result["dream_redacted"] = dream_redacted
    result["exports_redacted"] = exports_redacted
    result["backup_records_removed"] = backup_records_removed
    result["files"] = files_list
    result["errors"] = errors_list
    result["reason_digest"] = memory_digest(reason) if reason else ""
    return result
