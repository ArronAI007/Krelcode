"""Shared import bootstrap for repository scripts.

Convention (also documented in ``scripts/README.md``):

- Every Python script starts with ``#!/usr/bin/env python3`` and is executable.
- Only scripts that import repository code **in-process** call
  ``ensure_repo_paths()``; scripts that merely spawn ``python -m krelcode``
  pass ``PYTHONPATH=src`` explicitly to the child process instead.
- Do not scatter ad-hoc ``sys.path`` mutations across scripts.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"


def ensure_repo_paths() -> None:
    """Make both the repo root and ``src/`` importable, idempotently."""
    for entry in (REPO_ROOT, SRC_DIR):
        text = str(entry)
        if text not in sys.path:
            sys.path.insert(0, text)
