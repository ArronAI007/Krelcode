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


def _jwt(payload, secret="secret", alg="HS256"):
    import base64
    import hashlib
    import hmac
    import json

    def enc(value):
        raw = json.dumps(value, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    head = enc({"alg": alg, "typ": "JWT"})
    body = enc(payload)
    signing = f"{head}.{body}".encode()
    signature = base64.urlsafe_b64encode(
        hmac.new(secret.encode(), signing, hashlib.sha256).digest()
    ).rstrip(b"=").decode()
    return f"{head}.{body}.{signature}"


def test_oidc_hs256_claims_and_roles():
    import time

    from krelcode.webui.auth import OIDCAuthenticator

    auth = OIDCAuthenticator(
        issuer="https://idp.example",
        audience="krelcode",
        secret="secret",
    )
    token = _jwt({
        "iss": "https://idp.example",
        "aud": "krelcode",
        "exp": time.time() + 60,
        "roles": ["operator"],
    })
    assert auth.role_for(token) == ROLE_OPERATOR
    assert auth.role_for(token + "x") is None

    expired = _jwt({
        "iss": "https://idp.example",
        "aud": "krelcode",
        "exp": time.time() - 1,
        "roles": ["admin"],
    })
    assert auth.role_for(expired) is None


def test_saml_adapter_requires_verified_claims():
    from krelcode.webui.auth import SAMLAuthenticator

    auth = SAMLAuthenticator(
        lambda assertion: {"roles": ["admin"]}
        if assertion == "signed" else {})
    assert auth.role_for("signed") == ROLE_ADMIN
    assert auth.role_for("unsigned") == ROLE_VIEWER


def test_role_token_store_round_trip_and_permissions(tmp_path):
    import stat

    from krelcode.webui.auth import RoleTokenStore

    path = tmp_path / "roles.json"
    store = RoleTokenStore(path)
    store.save({ROLE_OPERATOR: "op", ROLE_VIEWER: "view"})
    assert store.load() == {ROLE_OPERATOR: "op", ROLE_VIEWER: "view"}
    if __import__("os").name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_webui_options_load_role_tokens_path(tmp_path):
    import argparse

    from krelcode.webui.service import WebUIOptions

    options = WebUIOptions.from_args_and_config(
        argparse.Namespace(webui=None),
        {"webui": {"enabled": True, "role_tokens_path": str(tmp_path / "roles.json")}},
        interactive=True,
    )
    assert options.role_tokens_path.endswith("roles.json")


def test_oidc_jwks_verifier_rs256_if_cryptography_available():
    import base64
    import json
    import time

    import pytest

    cryptography = pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    from krelcode.webui.auth import OIDCAuthenticator
    from krelcode.webui.oidc import OIDCJWKSVerifier

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = key.public_key().public_numbers()
    def b64(value: int) -> str:
        raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    jwks = {"keys": [{
        "kty": "RSA", "kid": "k1", "alg": "RS256",
        "n": b64(numbers.n), "e": b64(numbers.e),
    }]}
    def enc(value):
        raw = json.dumps(value, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    header = enc({"alg": "RS256", "kid": "k1", "typ": "JWT"})
    payload = enc({
        "iss": "https://idp.example", "aud": "krelcode",
        "exp": time.time() + 60, "roles": ["admin"],
    })
    signing = f"{header}.{payload}".encode()
    signature = base64.urlsafe_b64encode(key.sign(
        signing, padding.PKCS1v15(), hashes.SHA256())).rstrip(b"=").decode()
    token = f"{header}.{payload}.{signature}"

    verifier = OIDCJWKSVerifier(
        issuer="https://idp.example", audience="krelcode", jwks=jwks)
    auth = OIDCAuthenticator(
        issuer="https://idp.example", audience="krelcode", verifier=verifier)
    assert auth.role_for(token) == ROLE_ADMIN
    assert auth.role_for(token + "x") is None


def test_local_role_rotation_persists_new_token(tmp_path):
    from krelcode.webui.auth import LocalRoleAuthenticator, RoleTokenStore

    path = tmp_path / "roles.json"
    auth = LocalRoleAuthenticator(
        "admin", {ROLE_OPERATOR: "old-op"}, role_tokens_path=path)
    new = auth.rotate(ROLE_OPERATOR)
    assert auth.role_for(new) == ROLE_OPERATOR
    assert auth.role_for("old-op") is None
    assert RoleTokenStore(path).load()[ROLE_OPERATOR] == new
