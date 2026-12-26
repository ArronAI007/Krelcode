"""Local tool catalogue control plane and hard allow/deny policy."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from krelcode.core.settings import Settings
from krelcode.execution.safety.tool_definition_trust import ToolDefinitionTrustStore
from krelcode.execution.tools.builtin.database_migration import MigrationOptions
from krelcode.execution.tools.builtin.notebook import NotebookOptions
from krelcode.execution.tools.catalog_control import ToolCatalogControlPlane
from krelcode.execution.tools.catalog_profiles import apply_catalog_policy
from krelcode.execution.tools.registry import ToolRegistry


def _registry() -> ToolRegistry:
    from krelcode.scheduling.bootstrap.composition.tools import default_tools
    from krelcode.execution.browser.runtime import BrowserOptions, BrowserRuntime

    return ToolRegistry(default_tools(
        browser_runtime=BrowserRuntime.from_options(BrowserOptions()),
        notebook_options=NotebookOptions(),
        migration_options=MigrationOptions(),
    ))


def test_catalog_snapshot_exposes_version_fingerprints_and_trust(tmp_path: Path):
    registry = _registry()
    trust = ToolDefinitionTrustStore(tmp_path / "tool-trust.json")
    control = ToolCatalogControlPlane(
        registry,
        trust_store=trust,
        profile="standard",
        packs=("code-intelligence",),
        allowlist=(),
        denylist=(),
        loaded_tools=("read_file", "grep"),
    )

    snapshot = control.snapshot()
    assert snapshot.profile == "standard"
    assert snapshot.catalog_version
    assert snapshot.catalog_digest == registry.catalog_digest()
    assert any(item.name == "read_file" for item in snapshot.tools)
    assert all(item.fingerprint for item in snapshot.tools)
    assert all(item.trust_status == "new" for item in snapshot.tools)
    assert snapshot.loaded_tools == ("read_file", "grep")

    assert control.trust("read_file")
    trusted = {item.name: item for item in control.snapshot().tools}
    assert trusted["read_file"].trusted is True
    assert trusted["read_file"].trust_status == "trusted"

    assert control.revoke("read_file")
    revoked = {item.name: item for item in control.snapshot().tools}
    assert revoked["read_file"].trusted is False
    assert revoked["read_file"].trust_status == "revoked"


def test_local_allowlist_is_a_hard_catalog_policy():
    registry = _registry()
    settings = SimpleNamespace(
        allowlist=("read_file", "grep", "glob"),
        denylist=("glob",),
    )
    apply_catalog_policy(registry, settings)

    assert set(registry.names()) == {"read_file", "grep"}


def test_tools_settings_parse_local_allow_and_deny_lists():
    settings = Settings.from_config({
        "tools": {
            "allowlist": ["read_*", "grep"],
            "denylist": ["write_*"],
        }
    })
    assert settings.tooling.allowlist == ("read_*", "grep")
    assert settings.tooling.denylist == ("write_*",)


def test_catalog_policy_persists_across_control_plane_instances(tmp_path: Path):
    registry = _registry()
    path = tmp_path / "tool-policy.json"
    control = ToolCatalogControlPlane(
        registry,
        policy_path=path,
        profile="standard",
    )
    control.set_profile("delegation", packs=("web-browser",))
    control.set_allowlist(("read_*", "grep", "spawn_agent"))
    control.set_denylist(("grep",))

    restored = ToolCatalogControlPlane(registry, policy_path=path)
    assert restored.profile == "delegation"
    assert restored.packs == ("web-browser",)
    assert restored.allowlist == ("read_*", "grep", "spawn_agent")
    assert restored.denylist == ("grep",)
    snapshot = restored.snapshot()
    assert snapshot.profile == "delegation"
    assert snapshot.packs == ("web-browser",)
