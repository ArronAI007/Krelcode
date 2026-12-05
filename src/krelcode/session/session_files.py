"""Session file discovery and history loading."""


import json
import os
import time
import uuid
from pathlib import Path
from typing import List, Optional
from ..core.messages import Message
from ..core.codec import history_from_dicts


def new_session_path(sessions_dir: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    suffix = uuid.uuid4().hex[:6]
    return sessions_dir / f"{stamp}-{os.getpid()}-{suffix}.jsonl"


def latest_session(sessions_dir: Path) -> Optional[Path]:
    files = sorted(sessions_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    return files[-1] if files else None


def load_history(path: Path) -> List[Message]:
    """从会话文件恢复历史：取最后一条 history 快照。"""
    if Path(path).suffix.lower() == ".json":
        return _load_native_history(Path(path))
    last: Optional[List[Message]] = None
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get("type") == "history":
                last = history_from_dicts(record.get("messages", []))
    return last or []


def load_branch_summaries(path: Path, *, limit: int = 3) -> List[str]:
    """Return the latest persisted branch summaries (oldest first)."""
    target = Path(path)
    if target.suffix.lower() == ".json":
        return []
    summaries: List[str] = []
    try:
        with target.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                record_type = record.get("type")
                if record_type == "branch_summary":
                    text = str(record.get("summary") or "").strip()
                elif (
                    record_type == "entry"
                    and record.get("kind") == "branch_summary"
                ):
                    payload = record.get("payload")
                    text = str(
                        (payload or {}).get("summary")
                        if isinstance(payload, dict) else ""
                    ).strip()
                else:
                    continue
                if text:
                    summaries.append(text)
    except OSError:
        return []
    return summaries[-max(1, int(limit)):]


def load_latest_context_checkpoint_id(path: Path) -> str:
    """Return the latest full-context checkpoint reference from a session."""
    checkpoint_id = ""
    if Path(path).suffix.lower() == ".json":
        return checkpoint_id
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if record.get("type") != "context_checkpoint":
                    continue
                candidate = str(record.get("checkpoint_id", "") or "")
                if candidate:
                    checkpoint_id = candidate
    except OSError:
        return ""
    return checkpoint_id


def _load_native_history(path: Path) -> List[Message]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(raw, dict) or raw.get("format") != "krelcode-session":
        return []
    messages = raw.get("messages")
    if not isinstance(messages, list):
        return []
    return history_from_dicts(messages)


def _now() -> float:
    return time.time()
