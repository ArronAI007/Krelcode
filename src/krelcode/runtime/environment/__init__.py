"""Environment lifecycle adapters."""

from ...contracts.environment_runtime import (
    EnvironmentPoolMetrics,
    ResetMode,
    SandboxBranch,
)
from .local import (
    EnvironmentCompatibilityError,
    EnvironmentError,
    LocalEnvironmentProvisioner,
)
from .artifacts import EnvironmentArtifactTransfer
from .conformance import EnvironmentContractConformance
from .events import (
    EnvironmentAuditLog,
    EnvironmentBusEventSink,
    EnvironmentEventRecorder,
)
from .reaper import EnvironmentIdleReaper
from .templates import (
    EnvironmentTemplateName,
    build_task_environment_contract,
)
from .lifecycle import EnvironmentLifecycleDriver, EnvironmentLifecycleError
from .api import LocalEnvironmentApi
from .isolation import (
    attest_isolation,
    isolation_manifest_for_capabilities,
    isolation_required_errors,
    validate_capability_grant,
)
from .isolation_conformance import (
    DEFAULT_ISOLATION_CASES,
    IsolationConformanceSuite,
)
from .microvm import RemoteMicroVMEnvironmentProvisioner
from .pool import EnvironmentPool
from .resources import (
    EnvironmentResourceRegistry,
    install_runtime_environment_binders,
)
from .workspace import (
    TaskWorkspaceVerification,
    build_task_workspace_manifest,
    prepare_task_workspace,
    verify_task_workspace,
)
from .workspace_layers import (
    build_workspace_snapshot_manifest,
    clone_tree,
    local_workspace_capabilities,
    verify_snapshot_layers,
    workspace_layer_metadata,
)
from .shared_cache import (
    LocalWorkspaceSharedCache,
    SharedWorkspaceCacheError,
    build_shared_cache_key,
)
from .workspace_storage import (
    LocalWorkspaceMaterializer,
    LocalWorkspaceViewResolver,
    WorkspaceMaterializationError,
)
from .fencing import LocalWorkspaceFenceValidator

__all__ = [
    "EnvironmentCompatibilityError",
    "EnvironmentError",
    "EnvironmentArtifactTransfer",
    "EnvironmentAuditLog",
    "EnvironmentBusEventSink",
    "EnvironmentContractConformance",
    "EnvironmentEventRecorder",
    "EnvironmentLifecycleDriver",
    "EnvironmentLifecycleError",
    "DEFAULT_ISOLATION_CASES",
    "IsolationConformanceSuite",
    "EnvironmentIdleReaper",
    "EnvironmentPool",
    "EnvironmentPoolMetrics",
    "ResetMode",
    "SandboxBranch",
    "EnvironmentResourceRegistry",
    "EnvironmentTemplateName",
    "LocalEnvironmentProvisioner",
    "LocalEnvironmentApi",
    "RemoteMicroVMEnvironmentProvisioner",
    "attest_isolation",
    "isolation_manifest_for_capabilities",
    "isolation_required_errors",
    "validate_capability_grant",
    "TaskWorkspaceVerification",
    "build_task_environment_contract",
    "build_task_workspace_manifest",
    "build_workspace_snapshot_manifest",
    "clone_tree",
    "local_workspace_capabilities",
    "verify_snapshot_layers",
    "workspace_layer_metadata",
    "LocalWorkspaceSharedCache",
    "SharedWorkspaceCacheError",
    "build_shared_cache_key",
    "LocalWorkspaceMaterializer",
    "LocalWorkspaceViewResolver",
    "WorkspaceMaterializationError",
    "LocalWorkspaceFenceValidator",
    "install_runtime_environment_binders",
    "prepare_task_workspace",
    "verify_task_workspace",
]
