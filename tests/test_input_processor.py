"""统一输入处理：分类、附件展开与来源保留。"""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path

from krelcode.core.messages import ImageRef
from krelcode.state.session.commands import CommandRegistry, CommandSpec
from krelcode.state.session.input import InputEnvelope, InputKind, InputProcessor


def test_empty_prompt_is_normalized(tmp_path):
    processor = InputProcessor(tmp_path)
    action = asyncio.run(processor.process(InputEnvelope("  \n")))
    assert action.kind is InputKind.EMPTY


def test_prompt_attachments_are_expanded_before_queue(tmp_path):
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")

    def fake_expand(text, root):
        return text.replace("@a.txt", "ATTACHED"), ["injected"], [ImageRef("image/png", "AA==")]

    processor = InputProcessor(tmp_path, expander=fake_expand)
    action = asyncio.run(processor.process(
        InputEnvelope("解释 @a.txt", source="ide")))
    assert action.kind is InputKind.PROMPT
    assert action.text == "解释 ATTACHED"
    assert action.notes == ("injected",)
    assert action.has_attachments is True
    assert action.source == "ide"


def test_commands_are_classified_without_attachment_expansion(tmp_path):
    def explode(*_args):
        raise AssertionError("命令不应展开 @ 文件")

    processor = InputProcessor(tmp_path, expander=explode)

    cases = [
        ("/exit", InputKind.CONTROL, "/exit"),
        ("/stop", InputKind.CONTROL, "/stop"),
        ("/version", InputKind.UI_COMMAND, "/version"),
        ("/thinking", InputKind.UI_COMMAND, "/thinking"),
        ("/tool-output 1", InputKind.UI_COMMAND, "/tool-output"),
        ("/resume 2", InputKind.COMMAND, "/resume"),
        ("/skill explain @a.py", InputKind.COMMAND, "/skill"),
    ]
    for text, kind, command in cases:
        action = asyncio.run(processor.process(InputEnvelope(text)))
        assert action.kind is kind
        assert action.command == command


def test_command_arguments_are_preserved(tmp_path):
    processor = InputProcessor(tmp_path)
    action = asyncio.run(processor.process(
        InputEnvelope("/resume repo with spaces.jsonl")))
    assert action.arguments == "repo with spaces.jsonl"

    tool_output = asyncio.run(processor.process(InputEnvelope("/tool-output 1")))
    assert tool_output.kind is InputKind.UI_COMMAND
    assert tool_output.arguments == "1"


def test_hook_context_is_added_only_to_prompts(tmp_path):
    processor = InputProcessor(tmp_path)
    prompt = asyncio.run(processor.process(InputEnvelope("解释代码")))
    updated = asyncio.run(processor.with_hook_context(prompt, ("规则 A",)))
    assert "<hook_context>\n规则 A\n</hook_context>" in updated.text
    assert updated.hook_context == ("规则 A",)

    command = asyncio.run(processor.process(InputEnvelope("/history")))
    unchanged = asyncio.run(processor.with_hook_context(command, ("规则 A",)))
    assert unchanged is command


def test_real_text_and_image_attachments_are_expanded_by_pipeline(tmp_path):
    (tmp_path / "notes.txt").write_text("正文", encoding="utf-8")
    (tmp_path / "screen.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    processor = InputProcessor(tmp_path)

    action = asyncio.run(processor.process(
        InputEnvelope("总结 @notes.txt 和 @screen.png", source="api")))

    assert action.kind is InputKind.PROMPT
    assert "<attached_file" in action.text
    assert "正文" in action.text
    assert "[图片 screen.png 已附件]" in action.text
    assert action.source == "api"
    assert action.images[0].media_type == "image/png"
    assert base64.b64decode(action.images[0].data_b64).startswith(b"\x89PNG")


def test_absolute_image_path_is_attachment_not_unknown_command(tmp_path):
    image_path = tmp_path.parent / "微信图片_测试 截图.jpg"
    image_path.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")
    processor = InputProcessor(tmp_path)

    action = asyncio.run(processor.process(
        InputEnvelope(str(image_path), source="terminal")))

    assert action.kind is InputKind.PROMPT
    assert action.command == ""
    assert action.has_attachments is True
    assert action.images[0].media_type == "image/jpeg"
    assert action.images[0].source_path == str(image_path.resolve())
    assert "已附件" in action.text


def test_image_path_with_trailing_question_keeps_prompt_text(tmp_path):
    image_path = tmp_path.parent / "微信图片_测试 截图.jpg"
    image_path.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")
    processor = InputProcessor(tmp_path)

    action = asyncio.run(processor.process(
        InputEnvelope(f"{image_path} 图片内容是什么？", source="terminal")))

    assert action.kind is InputKind.PROMPT
    assert action.command == ""
    assert action.has_attachments is True
    assert action.images[0].source_path == str(image_path.resolve())
    assert action.text == (
        f"[图片 {image_path.name} 已附件]\n\n图片内容是什么？")


def test_image_path_immediately_followed_by_question_keeps_prompt_text(
    tmp_path,
):
    image_path = tmp_path.parent / "微信图片_测试截图.jpg"
    image_path.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")
    processor = InputProcessor(tmp_path)

    action = asyncio.run(processor.process(
        InputEnvelope(f"{image_path}图中的内容是什么？", source="terminal")))

    assert action.kind is InputKind.PROMPT
    assert action.command == ""
    assert action.images[0].source_path == str(image_path.resolve())
    assert action.text == (
        f"[图片 {image_path.name} 已附件]\n\n图中的内容是什么？")


def test_quoted_image_path_with_trailing_question(tmp_path):
    image_path = tmp_path.parent / "quoted screenshot image.png"
    image_path.write_bytes(b"\x89PNG\r\n\x1a\n")
    processor = InputProcessor(tmp_path)

    action = asyncio.run(processor.process(
        InputEnvelope(f'"{image_path}" 描述这张图', source="terminal")))

    assert action.kind is InputKind.PROMPT
    assert action.images[0].source_path == str(image_path.resolve())
    assert action.text.endswith("\n\n描述这张图")


def test_escaped_image_path_with_trailing_question(tmp_path):
    image_path = tmp_path.parent / "escaped screenshot image.png"
    image_path.write_bytes(b"\x89PNG\r\n\x1a\n")
    escaped_path = str(image_path).replace(" ", r"\ ")
    processor = InputProcessor(tmp_path)

    action = asyncio.run(processor.process(
        InputEnvelope(f"{escaped_path} 描述这张图", source="terminal")))

    assert action.kind is InputKind.PROMPT
    assert action.images[0].source_path == str(image_path.resolve())
    assert action.text.endswith("\n\n描述这张图")


def test_missing_absolute_image_path_does_not_become_slash_command(tmp_path):
    processor = InputProcessor(tmp_path)
    missing = tmp_path / "missing.png"

    action = asyncio.run(processor.process(InputEnvelope(str(missing))))

    assert action.kind is InputKind.PROMPT
    assert action.command == ""
    assert action.has_attachments is False
    assert any("图片不可读" in note for note in action.notes)


def test_missing_image_path_with_trailing_question_is_not_a_command(tmp_path):
    processor = InputProcessor(tmp_path)
    missing = tmp_path / "missing.png"

    action = asyncio.run(processor.process(
        InputEnvelope(f"{missing} 图片内容是什么？")))

    assert action.kind is InputKind.PROMPT
    assert action.command == ""
    assert action.has_attachments is False
    assert any("图片不可读" in note for note in action.notes)


def test_clipboard_image_envelope_attaches_without_text(tmp_path):
    image = ImageRef(
        media_type="image/png",
        data_b64="iVBORw0KGgo=",
    )
    processor = InputProcessor(tmp_path)

    action = asyncio.run(processor.process(
        InputEnvelope("", images=(image,), source="terminal")))

    assert action.kind is InputKind.PROMPT
    assert action.has_attachments is True
    assert action.images == (image,)
    assert "图片已粘贴" in action.text
    assert any("剪贴板图片" in note for note in action.notes)


def test_clipboard_and_at_images_share_single_message_limit(tmp_path):
    (tmp_path / "screen.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    image = ImageRef(
        media_type="image/png",
        data_b64="iVBORw0KGgo=",
    )
    processor = InputProcessor(tmp_path)

    action = asyncio.run(processor.process(InputEnvelope(
        "@screen.png",
        images=(image, image, image, image),
        source="terminal",
    )))

    assert len(action.images) == 4
    assert any("最多附加 4 张" in note for note in action.notes)


def test_hook_provider_failure_preserves_prompt(tmp_path):
    async def broken_hook(_prompt):
        raise RuntimeError("hook crashed")

    processor = InputProcessor(tmp_path, hook_context_provider=broken_hook)
    action = asyncio.run(processor.process(InputEnvelope("继续实现")))

    assert action.kind is InputKind.PROMPT
    assert action.text == "继续实现"
    assert action.hook_context == ()


def test_hook_provider_does_not_run_for_commands(tmp_path):
    calls = []

    async def hook(prompt):
        calls.append(prompt)
        return ("context",)

    processor = InputProcessor(tmp_path, hook_context_provider=hook)
    action = asyncio.run(processor.process(InputEnvelope("/history")))

    assert action.kind is InputKind.COMMAND
    assert calls == []


def test_registry_alias_is_canonicalized_before_dispatch(tmp_path):
    registry = CommandRegistry([
        CommandSpec("help", "帮助", aliases=("h",)),
    ])
    processor = InputProcessor(tmp_path, command_registry=registry)

    action = asyncio.run(processor.process(InputEnvelope("/h topic")))

    assert action.kind is InputKind.COMMAND
    assert action.command == "/help"
    assert action.text == "/help topic"
    assert action.arguments == "topic"
    assert action.raw_text == "/h topic"
