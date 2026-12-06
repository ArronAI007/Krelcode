"""Web control-plane role tokens and SSO injection boundary."""

from krelcode.webui.auth import (
    LocalRoleAuthenticator,
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_VIEWER,
    role_at_least,
)


def test_local_role_tokens_map_to_roles():
    auth = LocalRoleAuthenticator(
        "admin-token",
        {ROLE_OPERATOR: "op-token", ROLE_VIEWER: "view-token"},
    )
    assert auth.role_for("admin-token") == ROLE_ADMIN
    assert auth.role_for("op-token") == ROLE_OPERATOR
    assert auth.role_for("view-token") == ROLE_VIEWER
    assert auth.role_for("wrong") is None


def test_role_hierarchy_guards_control_operations():
    assert role_at_least(ROLE_ADMIN, ROLE_ADMIN)
    assert role_at_least(ROLE_OPERATOR, ROLE_VIEWER)
    assert not role_at_least(ROLE_VIEWER, ROLE_OPERATOR)
    assert not role_at_least(None, ROLE_VIEWER)
