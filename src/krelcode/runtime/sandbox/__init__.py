"""Canonical production Sandbox runtime facade."""

from krelcode.safety.sandbox import (
    ExecutionSandbox,
    SandboxCapabilities,
    SandboxError,
    SandboxPermissionProfile,
    SandboxedCommand,
)
from krelcode.runtime.environment import (
    EnvironmentCompatibilityError,
    EnvironmentError,
    LocalEnvironmentProvisioner,
)

__all__ = [
    "ExecutionSandbox",
    "EnvironmentCompatibilityError",
    "EnvironmentError",
    "LocalEnvironmentProvisioner",
    "SandboxCapabilities",
    "SandboxError",
    "SandboxPermissionProfile",
    "SandboxedCommand",
]
