# SPDX-License-Identifier: MIT
"""Preparation failures cannot have submitted a chat message."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, TypeVar

from ironsbot.core.outbound import DeliveryFailureKind, SendResult
from ironsbot.services.bilibili.delivery_lifecycle import STAGE_DEADLINE_SECONDS
from ironsbot.services.bilibili.media_preparation import MediaPreparationError
from ironsbot.services.messaging.image_collage import ImageCollageError

_T = TypeVar("_T")


async def bounded_preparation(operation: Awaitable[_T]) -> _T:
    return await asyncio.wait_for(operation, timeout=STAGE_DEADLINE_SECONDS)


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ironsbot.core.outbound import OutboundMessage
    from ironsbot.services.bilibili.delivery_ledger import DynamicDeliveryLedger


def _preparation_detail(chain: list[BaseException]) -> str:
    labels = {
        "original_media_unavailable": "原图不可用",
        "frozen_source_unavailable": "原图缓存不可用",
        "media_preparation_budget_exhausted": "图片准备预算耗尽",
        "media_owner_wait_exhausted": "等待图片准备超时",
        "invalid_dimensions": "图片尺寸无效",
        "source_too_large": "原图体积超限",
        "download_failed": "下载失败",
        "decode_failed": "解码失败",
        "compose_failed": "拼图失败",
        "invalid_content_type": "图片类型无效",
        "empty_response": "图片响应为空",
    }
    details = []
    for cause in chain:
        if isinstance(cause, MediaPreparationError) and str(cause) in labels:
            details.append(labels[str(cause)])
        elif isinstance(cause, ImageCollageError):
            code = cause.diagnostic_code
            details.append(f"{labels.get(code, '图片处理失败')}（{code}）")
        else:
            details.append(type(cause).__name__)
        width = getattr(cause, "width", None)
        height = getattr(cause, "height", None)
        if isinstance(width, int) and isinstance(height, int):
            details.append(f"尺寸：{width}×{height}")
        size = getattr(cause, "size_bytes", None)
        if isinstance(size, int):
            details.append(f"体积：{size:,} 字节")
        limit = getattr(cause, "limit_bytes", None)
        if isinstance(limit, int):
            details.append(f"发送上限：{limit / 1024**2:g} MiB")
    return "；".join(dict.fromkeys(details))


def preparation_failure(error: Exception) -> SendResult:
    chain = []
    current: BaseException = error
    while current not in chain:
        chain.append(current)
        if current.__cause__ is None:
            break
        current = current.__cause__
    retryable = not isinstance(error, MediaPreparationError) and any(
        isinstance(cause, (TimeoutError, ConnectionError))
        or (isinstance(cause, ImageCollageError) and cause.retryable)
        for cause in chain
    )
    return SendResult(
        delivered=False,
        error_code=f"media_prepare:{type(error).__name__}",
        error_message=_preparation_detail(chain),
        failure_kind=DeliveryFailureKind.RETRYABLE
        if retryable
        else DeliveryFailureKind.PERMANENT,
    )


async def prepare_frozen_text(
    ledger: DynamicDeliveryLedger | None,
    dynamic_id: str,
    prepare: Callable[[], Awaitable[OutboundMessage | None]],
) -> OutboundMessage | None:
    if ledger is not None:
        found, message = ledger.load_text(dynamic_id)
        if found:
            return message
    message = await prepare()
    return ledger.freeze_text(dynamic_id, message) if ledger else message
