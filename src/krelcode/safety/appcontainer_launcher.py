"""Entry point for the AppContainer launcher subprocess.

Run as ``python -m krelcode.safety.appcontainer_launcher -- <command...>``.
The real implementation lives in :mod:`krelcode.safety.appcontainer_win`; this
module exists so the process can be started without importing the parent CLI.
"""

from __future__ import annotations

from .appcontainer_win import _main

if __name__ == "__main__":
    raise SystemExit(_main())
