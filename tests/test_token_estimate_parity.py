"""估算器等价性：C 层扫描必须与逐字符实现**逐值相等**（性能改动不得改口径）。

保留一份"参考实现"（改动前的逐字符版本）作为测试内的 oracle：
它慢，但定义了口径；新实现与它在随机 Unicode 与真实样本上必须完全一致。
"""

from __future__ import annotations

import random
import time

from krelcode.core.tokens import (
    CHARS_PER_TOKEN,
    estimate_text_tokens,
    is_cjk,
)

CHARS_PER_TOKEN_REF = 4


def _is_cjk_ref(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x4E00 <= cp <= 0x9FFF
        or 0x3400 <= cp <= 0x4DBF
        or 0x3040 <= cp <= 0x30FF
        or 0xAC00 <= cp <= 0xD7AF
        or 0xFF00 <= cp <= 0xFFEF
    )


def _reference(text: str) -> int:
    """改动前的实现（口径 oracle）。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if _is_cjk_ref(ch))
    other = len(text) - cjk
    return cjk + (other + CHARS_PER_TOKEN_REF - 1) // CHARS_PER_TOKEN_REF


def test_estimate_text_tokens_matches_reference_on_samples() -> None:
    samples = [
        "",
        "a",
        "abcd",
        "abcde",
        "def f():\n    return 1\n" * 50,
        "中文 abc 混合",
        "日本語のテキスト",
        "한국어 텍스트",
        "全角符号：，。！？",
        "㐀㐁㐂 扩展 A 边界",
        "😀 emoji 与 é 都不算 CJK",
        "\u4dbf\u4e00\uff00\uffef",  # 区间边界
        "\u4dc0\u3400\ud7b0",        # 区间外/边角
    ]
    for text in samples:
        assert estimate_text_tokens(text) == _reference(text), repr(text)


def test_estimate_text_tokens_matches_reference_on_random_unicode() -> None:
    rng = random.Random(20261208)
    pools = [
        "abcdefg \n\t{}[]\",:0123456789",
        "中文测试这是一个很长的中文句子用来覆盖汉字区间",
        "あいうえおカタカナ",
        "가나다라마바사",
        "，。！？：；（）【】",
        "㐀㐁㐂㐃",
        "😀🚀🎉éñü",
        "\u4dbf\u4e00\u9fff\uffef\uff00\ud7af\ud7b0",
    ]
    for _ in range(300):
        parts = [rng.choice(pools) * rng.randint(0, 6) for _ in range(rng.randint(0, 5))]
        text = "".join(parts)
        assert estimate_text_tokens(text) == _reference(text), repr(text[:80])


def test_is_cjk_matches_reference_on_boundaries() -> None:
    boundaries = [
        0x33FF, 0x3400, 0x4DBF, 0x4DC0,
        0x303F, 0x3040, 0x30FF, 0x3100,
        0x9FFF, 0xA000,
        0xAC00, 0xD7AF, 0xD7B0,
        0xFEFF, 0xFF00, 0xFFEF, 0xFFF0,
    ]
    for cp in boundaries:
        ch = chr(cp)
        assert is_cjk(ch) == _is_cjk_ref(ch), hex(cp)
    for ch in "a中あ가，😀é":
        assert is_cjk(ch) == _is_cjk_ref(ch)


def test_ascii_fast_path_is_exact() -> None:
    """纯 ASCII 走快路径，也必须与参考实现一致（含边界长度）。"""
    for size in range(0, 40):
        text = "x" * size
        assert estimate_text_tokens(text) == _reference(text)
    text = "def f():\n    return 1\n" * 5000
    assert text.isascii()
    assert estimate_text_tokens(text) == _reference(text)


def test_estimator_is_much_faster_than_per_character_loop() -> None:
    """性能回归闸门：ASCII 大文本必须比逐字符快 20 倍以上（宽松下限）。"""
    text = "def f():\n    return 1\n" * 20000  # ~0.44 MB ASCII
    start = time.perf_counter()
    estimate_text_tokens(text)
    fast = time.perf_counter() - start
    start = time.perf_counter()
    _reference(text)
    slow = time.perf_counter() - start
    assert fast * 20 < slow, f"fast={fast*1000:.2f}ms slow={slow*1000:.2f}ms"


def test_cjk_heavy_text_is_still_measured_by_chars() -> None:
    text = "汉" * 1000
    assert estimate_text_tokens(text) == 1000
    assert CHARS_PER_TOKEN == 4
