# SPDX-License-Identifier: MIT
"""Shared normalized input preparation, command admission and execution."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from ironsbot.core.inbound_claims import InboundMessageKey
from ironsbot.core.outbound import DeliveryFailureKind, SendResult
from ironsbot.core.platform import Platform, reference_digest
from ironsbot.core.tasks import TaskOwnerClosedError
from ironsbot.services.inbound_claims import MemoryInboundMessageClaims
from ironsbot.services.portable_reply import PortableReply
from ironsbot.services.seer.rank_list_parsing import parse_rank_player_target_command

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ironsbot.core.inbound_claims import InboundMessageClaims
    from ironsbot.core.message_input import MessageInputContext
    from ironsbot.core.outbound import OutboundMessage
    from ironsbot.services.command_delivery import CommandReplyDelivery
    from ironsbot.services.identity_observation import SilentIdentityObservationService
    from ironsbot.services.official_union_identity import OfficialUnionIdentityService
    from ironsbot.services.portable_commands import PortableCommandRouter
    from ironsbot.services.portable_reply import DeliveryStage

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CommandIngress:
    router: PortableCommandRouter
    delivery: CommandReplyDelivery
    identity_observer: SilentIdentityObservationService | None = None
    union_identity: OfficialUnionIdentityService | None = None
    claims: InboundMessageClaims = field(default_factory=MemoryInboundMessageClaims)
    session: Callable[[Platform, str], int | None] | None = None

    async def handle(
        self,
        context: MessageInputContext,
        send: Callable[[OutboundMessage], Awaitable[SendResult]],
        *,
        allows: Callable[[MessageInputContext], bool] | None = None,
        on_sent: Callable[[DeliveryStage, SendResult], None] | None = None,
    ) -> bool:
        """Return whether input was claimed, independently of delivery success."""
        if context.mentions_everyone:
            return False
        session = self.session
        account = context.message.platform, context.request_bot_id
        generation = session(*account) if session else 0
        if generation is None:
            return True

        def current() -> bool:
            return session is None or session(*account) == generation

        async def current_send(message: OutboundMessage) -> SendResult:
            if not current():
                return SendResult(
                    delivered=False,
                    attempted=False,
                    error_code="connection_changed",
                    failure_kind=DeliveryFailureKind.TRANSPORT_UNAVAILABLE,
                )
            return await send(message)

        try:
            return await self._route(context, current_send, allows, on_sent, current)
        except TaskOwnerClosedError:
            logger.info(
                "Command stopped during shutdown: message_ref=%s",
                reference_digest(context.message.message_id),
            )
            return True

    async def _route(
        self,
        context: MessageInputContext,
        send: Callable[[OutboundMessage], Awaitable[SendResult]],
        allows: Callable[[MessageInputContext], bool] | None,
        on_sent: Callable[[DeliveryStage, SendResult], None] | None,
        current: Callable[[], bool],
    ) -> bool:
        recognized = False
        try:
            if self.router.is_blocked(context) or not await self.claims.claim(
                InboundMessageKey.from_context(context)
            ):
                return True
            context = await self._prepare(context)
            if self.router.is_blocked(context):
                return True
            if allows is not None and not allows(context):
                hint = self.router.bare_mention_hint(context)
                if hint is not None:
                    await self.delivery.deliver(
                        context, hint, send, on_sent=on_sent, purpose="route_hint"
                    )
                return hint is not None
            recognized = self.router.recognizes(context)
            logger.info(
                "Command inbound routed: platform=%s account=%s "
                "input_kind=%s recognized=%s message_ref=%s",
                context.message.platform.value,
                context.execution_identity.display_name
                if context.execution_identity is not None
                else "unlabelled",
                context.kind.value,
                recognized,
                reference_digest(context.message.message_id),
            )
            if not recognized:
                return False
            await self._observe_recognized(context)
        except Exception as error:  # noqa: BLE001 - shared input failure boundary
            if not recognized:
                await self.delivery.errors.report(context, error)
                return True
            reply = PortableReply(await self.delivery.errors.reply(context, error))
            await self.delivery.deliver(context, reply, send, on_sent=on_sent)
        else:
            if current():
                await self._execute_recognized(context, send, on_sent=on_sent)
        return True

    async def _execute_recognized(
        self,
        context: MessageInputContext,
        send: Callable[[OutboundMessage], Awaitable[SendResult]],
        *,
        on_sent: Callable[[DeliveryStage, SendResult], None] | None,
    ) -> None:
        try:
            delivered = await self.router.execute(context, send, on_sent=on_sent)
        except asyncio.CancelledError:
            logger.info(
                "Command execution cancelled: message_ref=%s",
                reference_digest(context.message.message_id),
            )
            raise
        if not delivered:
            logger.debug(
                "Command finished without a delivered reply: message_ref=%s",
                reference_digest(context.message.message_id),
            )

    async def _observe_recognized(self, context: MessageInputContext) -> None:
        if (
            self.identity_observer is not None
            and context.message.platform is Platform.QQ_OFFICIAL
            and not context.mentions_bot
        ):
            await self.identity_observer.observe_official_message(
                context.message, explicitly_addressed=False
            )

    async def _prepare(self, context: MessageInputContext) -> MessageInputContext:
        incoming = context.message
        if incoming.platform is not Platform.QQ_OFFICIAL:
            return context
        if self.union_identity is not None:
            await self.union_identity.observe(incoming)
        observer = self.identity_observer
        if (
            observer is None
            or incoming.conversation.kind != "group"
            or not context.mentions_bot
        ):
            return context
        await observer.observe_official_message(incoming, explicitly_addressed=True)
        if (
            not incoming.direct_mentions
            and incoming.reply_to_id is None
            and parse_rank_player_target_command(incoming.text) is not None
        ):
            target = await observer.missing_member_target(incoming)
            if target is not None:
                return replace(context, verified_member_mentions=(target,))
        return context
