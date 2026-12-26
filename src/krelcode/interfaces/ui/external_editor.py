"""External-editor handoff for the terminal prompt."""

from __future__ import annotations

import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
from typing import Callable, Optional


def open_external_editor(
    text: str,
    *,
    prompt: object,
    emit: Callable[[str], None],
) -> Optional[str]:
    """Run $VISUAL/$EDITOR on a draft and return the edited text."""
    command = (
        os.environ.get("VISUAL")
        or os.environ.get("EDITOR")
        or ("notepad" if sys.platform == "win32" else "nano")
    )
    path = ""
    suspend = getattr(prompt, "suspend", None)
    resume = getattr(prompt, "resume_or_show", None)
    if callable(suspend):
        suspend()
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".md", encoding="utf-8", delete=False
        ) as handle:
            handle.write(text)
            path = handle.name
        result = subprocess.run(
            [*shlex.split(command), path],
            text=True,
            errors="replace",
        )
        if result.returncode != 0:
            emit("  external editor exited with an error; draft unchanged\n")
            return None
        return pathlib.Path(path).read_text(
            encoding="utf-8", errors="replace").removesuffix("\n")
    except (OSError, ValueError) as exc:
        emit(f"  external editor failed: {exc}\n")
        return None
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass
        if callable(resume):
            resume("")


__all__ = ["open_external_editor"]
