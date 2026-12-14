"""Minimal RS256/JWK signature verification shared by auth boundaries."""

from __future__ import annotations

import base64
import hashlib
import secrets
from collections.abc import Mapping


_SHA256_DIGEST_INFO = bytes.fromhex(
    "3031300d060960864801650304020105000420"
)


def _b64url_decode(value: str) -> bytes:
    raw = str(value or "")
    padding = "=" * ((4 - len(raw) % 4) % 4)
    return base64.urlsafe_b64decode(raw + padding)


def verify_rs256(
    signature: bytes,
    message: bytes,
    jwk: Mapping[str, str],
) -> bool:
    """Verify a PKCS#1 v1.5 SHA-256 signature against an RSA JWK."""
    try:
        modulus_bytes = _b64url_decode(jwk["n"])
        exponent_bytes = _b64url_decode(jwk["e"])
        modulus = int.from_bytes(modulus_bytes, "big")
        exponent = int.from_bytes(exponent_bytes, "big")
    except (KeyError, TypeError, ValueError):
        return False
    if modulus <= 0 or exponent <= 0:
        return False
    key_size = (modulus.bit_length() + 7) // 8
    if key_size <= 0 or len(signature) != key_size:
        return False
    decoded = pow(int.from_bytes(signature, "big"), exponent, modulus)
    encoded = decoded.to_bytes(key_size, "big")
    expected_tail = _SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    padding_len = key_size - len(expected_tail) - 3
    if padding_len < 8:
        return False
    expected = b"\x00\x01" + (b"\xff" * padding_len) + b"\x00" + expected_tail
    return secrets.compare_digest(encoded, expected)


__all__ = ["verify_rs256"]
