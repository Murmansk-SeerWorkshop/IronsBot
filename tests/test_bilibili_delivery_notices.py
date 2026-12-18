# SPDX-License-Identifier: MIT
from __future__ import annotations

from unittest.mock import Mock

import pytest

from ironsbot.core.outbound import SendResult
from ironsbot.core.platform import ConversationRef, Platform
from ironsbot.services.bilibili.delivery_notices import delivery_failure_text
from ironsbot.services.bilibili.delivery_preparation import preparation_failure
from ironsbot.services.bilibili.media_preparation import (
    MediaPreparationError,
    prepare_shared_media,
)
from ironsbot.services.error_diagnostics import DiagnosticFormatter
from ironsbot.services.messaging.image_collage import (
    ImageCollageError,
    ImageCollageService,
)
from tests.test_bilibili_media_preparation import item, render


def test_shared_preparation_failure_reports_cause_and_resolved_scope() -> None:
    group = ConversationRef(Platform.QQ_OFFICIAL, "group", "opaque-group")
    private = ConversationRef(Platform.QQ_OFFICIAL, "private", "opaque-user")
    principals = Mock()
    principals.conversation_principal.side_effect = lambda target: (
        Mock(kind="qq_group", id="1234") if target == group else None
    )
    error = RuntimeError("opaque-group")
    error.__cause__ = TimeoutError("https://example.org/signed")
    failure = preparation_failure(error)
    text = delivery_failure_text(
        "作者",
        42,
        "12",
        {
            (group, "image:1"): failure,
            (group, "image:2"): failure,
            (private, "image:1"): failure,
            (group, "text"): SendResult(delivered=False, error_code="ConnectError"),
        },
        diagnostics=DiagnosticFormatter(principals, {"1234": "测试群"}),
    )
    assert text.count("TimeoutError") == 1
    assert "3 项，2 个目标" in text
    assert "测试群" in text and "未解析（摘要：" in text
    assert text.count("失败目标：") == len((group, private, group))
    assert "｜账号：" not in text and "阶段" not in text
    assert "连接失败" in text
    assert "opaque-" not in text and "signed" not in text


def test_nested_image_diagnostic_retains_measurements() -> None:
    class InvalidImageError(ImageCollageError):
        width = 8192
        height = 4096
        size_bytes = 1234567

    error = RuntimeError("opaque-user")
    error.__cause__ = InvalidImageError.invalid_dimensions()
    error.__cause__.__cause__ = ValueError("private input")
    result = preparation_failure(error)
    target = ConversationRef(Platform.QQ_OFFICIAL, "private", "opaque-user")
    text = delivery_failure_text("作者", 42, "12", {(target, "image"): result})
    assert "invalid_dimensions" in text
    assert "8192×4096" in text and "1,234,567" in text
    assert "private input" not in text and "opaque-user" not in text


@pytest.mark.asyncio
async def test_shared_source_check_keeps_byte_count() -> None:
    async def fetch(_url: str, _limit: int) -> bytes:
        return b"x" * 1024

    service = ImageCollageService(fetch, render, max_source_bytes=512)
    with pytest.raises(MediaPreparationError) as caught:
        await prepare_shared_media(item(), "1", service, None, combine=True)
    detail = preparation_failure(caught.value).error_message
    assert detail and "source_too_large" in detail and "1,024" in detail
    assert "hidden" not in detail
