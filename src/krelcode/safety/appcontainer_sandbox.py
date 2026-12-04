"""AppContainer-backed ExecutionSandbox (Windows, opt-in).

``safety/sandbox.py`` is frozen by the architecture ratchet, so the AppContainer
integration lives in this subclass instead of growing the original file.

It reuses the parent's static audit, environment scrubbing and permission
profiles, then replaces the final argv with the launcher process described in
``appcontainer_win``. The actual token/attribute work happens in the launcher
because CPython's subprocess API cannot pass ``SECURITY_CAPABILITIES``.

Selection is explicit (``--sandbox-backend appcontainer``); ``auto`` keeps the
declared static fallback so an unvalidated Windows environment never silently
claims kernel-level isolation.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Iterable, Mapping, Optional, Sequence

from ..core.process import ProcessPlatform
from ..contracts.governance import SandboxResourceLimits
from .appcontainer_win import available, launcher_argv
from .sandbox import (
    ExecutionSandbox,
    SandboxCapabilities,
    SandboxError,
    SandboxIsolationLevel,
    SandboxPermissionProfile,
    SandboxedCommand,
)

__all__ = ["AppContainerSandbox"]


class AppContainerSandbox(ExecutionSandbox):
    """Windows AppContainer isolation via a fail-closed launcher process."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        backend: Optional[str] = None,
        network: bool = False,
        process_platform: Optional[ProcessPlatform] = None,
        user_home: Optional[Path] = None,
        allow_user_install: bool = True,
        install_network: bool = True,
        user_install_roots: Iterable[Path] = (),
        resource_limits: Optional[SandboxResourceLimits] = None,
        allowed_domains: Iterable[str] = (),
        container_image: str = "python:3.12-slim",
    ) -> None:
        if not available():
            raise SandboxError(
                "AppContainer 不可用：需要 Windows 10+、userenv.dll 与 "
                "ProcThreadAttribute 支持；当前平台请使用 seatbelt/bubblewrap/static"
            )
        super().__init__(
            workspace_root,
            backend="static",
            network=network,
            process_platform=process_platform,
            user_home=user_home,
            allow_user_install=allow_user_install,
            install_network=install_network,
            user_install_roots=user_install_roots,
            resource_limits=resource_limits,
            allowed_domains=allowed_domains,
            container_image=container_image,
        )
        # Report the requested backend honestly; ``degraded`` stays false.
        self.requested_backend = "appcontainer"
        self.backend = "appcontainer"

    @property
    def capabilities(self) -> SandboxCapabilities:
        return replace(
            super().capabilities,
            backend="appcontainer",
            filesystem_isolation=True,
            network_isolation=not self.network,
            isolation_level=SandboxIsolationLevel.OS,
        )

    def _prepare(
        self,
        argv: list[str],
        cwd: Path,
        *,
        extra_read_roots: Sequence[Path],
        permission_profile: SandboxPermissionProfile,
        install_roots: Sequence[Path],
        network_allowed: bool,
        extra_env: Optional[Mapping[str, str]],
    ) -> SandboxedCommand:
        prepared = super()._prepare(
            argv,
            cwd,
            extra_read_roots=extra_read_roots,
            permission_profile=permission_profile,
            install_roots=install_roots,
            network_allowed=network_allowed,
            extra_env=extra_env,
        )
        return replace(
            prepared,
            argv=launcher_argv(
                prepared.argv,
                workspace=self.workspace_root,
                cwd=cwd,
            ),
            backend="appcontainer",
            process_kwargs=self.process_platform.subprocess_kwargs(),
        )

    def rebind(self, workspace_root: Path) -> "AppContainerSandbox":
        """Subagent worktrees keep the same isolation instead of dropping it."""
        return AppContainerSandbox(
            workspace_root,
            network=self.network,
            process_platform=self.process_platform,
            user_home=self.user_home,
            allow_user_install=self.allow_user_install,
            install_network=self.install_network,
            user_install_roots=self.user_install_roots,
            resource_limits=self.resource_limits,
            allowed_domains=self.allowed_domains,
            container_image=self.container_image,
        )
