"""Feishu callback signature and encrypted payload verification."""

from __future__ import annotations

import hashlib

import pytest

from krelcode.channel.feishu_crypto import (
    decrypt_feishu_payload,
    verify_feishu_signature,
)

ENCRYPTED_PAYLOAD = (
    "AAECAwQFBgcICQoLDA0OD4VnjfGgceE0p5wq/RT6ZZIi+p90+IXMSMZoXONoUmzL"
    "DpXZZ5Gf9zDauokQjHSk8i0s/XulEABZhfUrJlyMleA="
)


def test_feishu_encrypted_payload_decrypts_with_cbc_chaining() -> None:
    payload = decrypt_feishu_payload(
        ENCRYPTED_PAYLOAD,
        encrypt_key="test-encrypt-key",
    )

    assert payload == {
        "challenge": "encrypted-challenge",
        "token": "verify-1",
    }


def test_feishu_signature_matches_documented_algorithm() -> None:
    body = b'{"type":"event"}'
    timestamp = "1700000000"
    nonce = "nonce-1"
    encrypt_key = "encrypt-key"
    signature = hashlib.sha256(
        timestamp.encode()
        + nonce.encode()
        + encrypt_key.encode()
        + body
    ).hexdigest()

    assert verify_feishu_signature(
        timestamp=timestamp,
        nonce=nonce,
        encrypt_key=encrypt_key,
        body=body,
        signature=signature,
    )
    assert not verify_feishu_signature(
        timestamp=timestamp,
        nonce=nonce,
        encrypt_key=encrypt_key,
        body=b"tampered",
        signature=signature,
    )


def test_feishu_encrypted_payload_rejects_invalid_padding() -> None:
    with pytest.raises(ValueError, match="padding"):
        decrypt_feishu_payload(
            "AAECAwQFBgcICQoLDA0ODwAAAAAAAAAAAAAAAAAAAAA=",
            encrypt_key="test-encrypt-key",
        )

