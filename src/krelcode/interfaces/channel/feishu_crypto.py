"""Minimal AES-256-CBC decryption for Feishu encrypted callbacks."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Mapping

_SBOX = (
    0x63,0x7c,0x77,0x7b,0xf2,0x6b,0x6f,0xc5,0x30,0x01,0x67,0x2b,0xfe,0xd7,0xab,0x76,
    0xca,0x82,0xc9,0x7d,0xfa,0x59,0x47,0xf0,0xad,0xd4,0xa2,0xaf,0x9c,0xa4,0x72,0xc0,
    0xb7,0xfd,0x93,0x26,0x36,0x3f,0xf7,0xcc,0x34,0xa5,0xe5,0xf1,0x71,0xd8,0x31,0x15,
    0x04,0xc7,0x23,0xc3,0x18,0x96,0x05,0x9a,0x07,0x12,0x80,0xe2,0xeb,0x27,0xb2,0x75,
    0x09,0x83,0x2c,0x1a,0x1b,0x6e,0x5a,0xa0,0x52,0x3b,0xd6,0xb3,0x29,0xe3,0x2f,0x84,
    0x53,0xd1,0x00,0xed,0x20,0xfc,0xb1,0x5b,0x6a,0xcb,0xbe,0x39,0x4a,0x4c,0x58,0xcf,
    0xd0,0xef,0xaa,0xfb,0x43,0x4d,0x33,0x85,0x45,0xf9,0x02,0x7f,0x50,0x3c,0x9f,0xa8,
    0x51,0xa3,0x40,0x8f,0x92,0x9d,0x38,0xf5,0xbc,0xb6,0xda,0x21,0x10,0xff,0xf3,0xd2,
    0xcd,0x0c,0x13,0xec,0x5f,0x97,0x44,0x17,0xc4,0xa7,0x7e,0x3d,0x64,0x5d,0x19,0x73,
    0x60,0x81,0x4f,0xdc,0x22,0x2a,0x90,0x88,0x46,0xee,0xb8,0x14,0xde,0x5e,0x0b,0xdb,
    0xe0,0x32,0x3a,0x0a,0x49,0x06,0x24,0x5c,0xc2,0xd3,0xac,0x62,0x91,0x95,0xe4,0x79,
    0xe7,0xc8,0x37,0x6d,0x8d,0xd5,0x4e,0xa9,0x6c,0x56,0xf4,0xea,0x65,0x7a,0xae,0x08,
    0xba,0x78,0x25,0x2e,0x1c,0xa6,0xb4,0xc6,0xe8,0xdd,0x74,0x1f,0x4b,0xbd,0x8b,0x8a,
    0x70,0x3e,0xb5,0x66,0x48,0x03,0xf6,0x0e,0x61,0x35,0x57,0xb9,0x86,0xc1,0x1d,0x9e,
    0xe1,0xf8,0x98,0x11,0x69,0xd9,0x8e,0x94,0x9b,0x1e,0x87,0xe9,0xce,0x55,0x28,0xdf,
    0x8c,0xa1,0x89,0x0d,0xbf,0xe6,0x42,0x68,0x41,0x99,0x2d,0x0f,0xb0,0x54,0xbb,0x16,
)
_INV_SBOX = tuple(_SBOX.index(value) for value in range(256))
_RCON = (0, 1, 2, 4, 8, 16, 32, 64, 128, 27, 54)


def verify_feishu_signature(
    *,
    timestamp: str,
    nonce: str,
    encrypt_key: str,
    body: bytes,
    signature: str,
) -> bool:
    expected = hashlib.sha256(
        timestamp.encode() + nonce.encode() + encrypt_key.encode() + body
    ).hexdigest()
    return bool(signature) and hmac.compare_digest(expected, signature)


def decrypt_feishu_payload(
    encrypted: str,
    *,
    encrypt_key: str,
) -> Mapping[str, object]:
    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    raw = base64.b64decode(encrypted)
    if len(raw) < 32 or len(raw) % 16:
        raise ValueError("Feishu encrypted payload 长度无效")
    iv, ciphertext = raw[:16], raw[16:]
    round_keys = _expand_key(key)
    plaintext = b"".join(
        _decrypt_block(ciphertext[index:index + 16], round_keys)
        for index in range(0, len(ciphertext), 16)
    )
    previous = iv
    output = bytearray()
    for index in range(0, len(plaintext), 16):
        block = plaintext[index:index + 16]
        output.extend(a ^ b for a, b in zip(block, previous))
        previous = ciphertext[index:index + 16]
    padding = output[-1]
    if padding < 1 or padding > 16 or output[-padding:] != bytes([padding]) * padding:
        raise ValueError("Feishu encrypted payload padding 无效")
    decoded = json.loads(bytes(output[:-padding]).decode("utf-8"))
    if not isinstance(decoded, Mapping):
        raise ValueError("Feishu encrypted payload 不是 object")
    return decoded


def _expand_key(key: bytes) -> list[bytes]:
    if len(key) != 32:
        raise ValueError("AES-256 key 必须是 32 bytes")
    words = [list(key[index:index + 4]) for index in range(0, 32, 4)]
    for index in range(8, 60):
        temp = list(words[index - 1])
        if index % 8 == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[item] for item in temp]
            temp[0] ^= _RCON[index // 8]
        elif index % 8 == 4:
            temp = [_SBOX[item] for item in temp]
        words.append([left ^ right for left, right in zip(words[index - 8], temp)])
    return [bytes(sum(words[index:index + 4], [])) for index in range(0, 60, 4)]


def _decrypt_block(block: bytes, round_keys: list[bytes]) -> bytes:
    state = _add_key(list(block), round_keys[14])
    state = _inv_shift_rows(state)
    state = [_INV_SBOX[item] for item in state]
    for round_index in range(13, 0, -1):
        state = _add_key(state, round_keys[round_index])
        state = _inv_mix_columns(state)
        state = _inv_shift_rows(state)
        state = [_INV_SBOX[item] for item in state]
    return bytes(_add_key(state, round_keys[0]))


def _add_key(state: list[int], key: bytes) -> list[int]:
    return [item ^ key[index] for index, item in enumerate(state)]


def _inv_shift_rows(state: list[int]) -> list[int]:
    output = list(state)
    for row in range(1, 4):
        for column in range(4):
            output[row + 4 * column] = state[
                row + 4 * ((column - row) % 4)]
    return output


def _inv_mix_columns(state: list[int]) -> list[int]:
    output = list(state)
    for column in range(4):
        index = column * 4
        a, b, c, d = state[index:index + 4]
        output[index] = _mul(a, 14) ^ _mul(b, 11) ^ _mul(c, 13) ^ _mul(d, 9)
        output[index + 1] = _mul(a, 9) ^ _mul(b, 14) ^ _mul(c, 11) ^ _mul(d, 13)
        output[index + 2] = _mul(a, 13) ^ _mul(b, 9) ^ _mul(c, 14) ^ _mul(d, 11)
        output[index + 3] = _mul(a, 11) ^ _mul(b, 13) ^ _mul(c, 9) ^ _mul(d, 14)
    return output


def _mul(value: int, factor: int) -> int:
    result = 0
    for _ in range(8):
        if factor & 1:
            result ^= value
        high = value & 0x80
        value = (value << 1) & 0xff
        if high:
            value ^= 0x1b
        factor >>= 1
    return result


__all__ = [
    "decrypt_feishu_payload",
    "verify_feishu_signature",
]
