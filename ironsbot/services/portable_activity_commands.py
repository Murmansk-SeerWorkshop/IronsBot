# SPDX-License-Identifier: MIT
"""Portable command operations for activity queries."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ironsbot.core.outbound import OutboundMessage
from ironsbot.services.activity.repository import ActivityDataUnavailableError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Mapping

    from ironsbot.core.message_input import MessageInputContext
    from ironsbot.services.activity.service import ActivityService
    from ironsbot.services.portable_reply import PortableOperation


def build_portable_activity_operations(
    service: ActivityService,
) -> Mapping[str, PortableOperation]:
    """Bind activity command IDs to the shared domain service."""

    async def reply(query: Awaitable[str | OutboundMessage]) -> OutboundMessage:
        try:
            result = await query
        except ActivityDataUnavailableError:
            return OutboundMessage.from_text(
                "活动数据暂时不可用，请稍后再试。", request_succeeded=False
            )
        return (
            result
            if isinstance(result, OutboundMessage)
            else OutboundMessage.from_text(result)
        )

    async def current(text: str, context: MessageInputContext) -> OutboundMessage:
        del text, context
        return await reply(service.build_current_message())

    async def ending(text: str, context: MessageInputContext) -> OutboundMessage:
        del text, context
        return await reply(service.build_current_message(soon_only=True))

    async def newly_added(text: str, context: MessageInputContext) -> OutboundMessage:
        del text, context
        return await reply(service.build_newly_added_message())

    return {
        "activity.current": current,
        "activity.ending": ending,
        "activity.new": newly_added,
    }
