from unittest.mock import AsyncMock, Mock

import pytest

from ironsbot.config.models.seer import ExternalReferencesConfig
from ironsbot.core.command_catalog import CommandCatalog
from ironsbot.core.feature_policy import FeatureService
from ironsbot.core.features import Feature
from ironsbot.core.message_input import MessageInputContext
from ironsbot.core.outbound import OutboundMessage, SendResult
from ironsbot.core.platform import (
    ActorRef,
    ConversationRef,
    IncomingMessageRef,
    Platform,
)
from ironsbot.core.plugin_install import PluginContribution
from ironsbot.integrations.onebot.message_rendering import (
    render_onebot_outbound_message,
)
from ironsbot.integrations.qq_official.message_rendering import (
    QQOfficialImagePayload,
    QQOfficialTextPayload,
    render_qq_official_outbound_message,
)
from ironsbot.services.ai.input_routing import AiInputRoutingService
from ironsbot.services.messaging.addressed_input import AddressedInputHintService
from ironsbot.services.portable_commands import PortableCommandRouter
from ironsbot.services.portable_reply import deliver_portable_reply
from ironsbot.services.portable_seer_commands import build_peak_query_operation
from ironsbot.services.seer.command_contracts import seer_command_contracts
from ironsbot.services.seer.external_references import SeerInfoReferences
from ironsbot.services.seer.peak import PeakQueryResult
from ironsbot.services.seer.peak_modes import PeakType
from ironsbot.services.seer.player_id_resolver import PlayerIdResolver

_URL = "https://seerinfo.yuyuqaq.cn/peak/pvpvote?voteTab="
pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("platform", list(Platform))]


def _route(platform: Platform, text: str, service: Mock, *, enabled: bool):
    actor = ActorRef(platform, "100")
    chat = ConversationRef(platform, "private", actor.id)
    context = MessageInputContext(
        IncomingMessageRef(platform, actor, chat, "1", text), mentions_bot=False
    )
    resolver = PlayerIdResolver(lambda _text, _chat: None, lambda _actor: None)
    all_commands = CommandCatalog()
    all_commands.load(
        (
            PluginContribution(
                id="seer_query", commands=seer_command_contracts(resolver)
            ),
        ),
        known_features={feature.value for feature in Feature},
    )
    command = all_commands.get("seer.peak.query")
    assert command is not None
    catalog = CommandCatalog()
    catalog.load(
        (PluginContribution(id="seer_query", commands=(command,)),),
        known_features={feature.value for feature in Feature},
    )
    allowed = {"seer_pet", "seer_rank"}
    if enabled:
        allowed.add("seer_peak")
    features = FeatureService({}, {actor: frozenset(allowed)}, frozenset())
    operation = build_peak_query_operation(
        service, SeerInfoReferences(ExternalReferencesConfig(peak_vote=True))
    )
    router = PortableCommandRouter(
        catalog,
        {"seer.peak.query": operation},
        features,
        ai=Mock(),
        ai_input_routing=AiInputRoutingService(features, catalog),
        addressed_input_hints=AddressedInputHintService(),
    )
    return router, context


def _check_wire(
    platform: Platform, message: OutboundMessage, text: str, *, image: bool
):
    if platform is Platform.ONEBOT:
        segments = render_onebot_outbound_message(message)
        if not image:
            assert all(segment["type"] == "text" for segment in segments)
            assert "".join(segment["data"]["text"] for segment in segments) == text
            return
        assert len(segments) == 1 + int(image)
        if image:
            assert segments[0]["type"] == "image"
        assert segments[-1] == {"type": "text", "data": {"text": text}}
    else:
        payloads = render_qq_official_outbound_message(message)
        assert len(payloads) == 1 + int(image)
        if image:
            assert isinstance(payloads[0], QQOfficialImagePayload)
        last = payloads[-1]
        assert isinstance(last, QQOfficialTextPayload)
        assert last.content == text


@pytest.mark.parametrize("text", ["投票", "巅峰投票"])
@pytest.mark.parametrize("enabled", [True, False])
async def test_directory_delivery(
    platform: Platform, text: str, *, enabled: bool
) -> None:
    service = Mock(spec_set=[])
    router, context = _route(platform, text, service, enabled=enabled)
    reply = await router.dispatch(context)
    if enabled:
        assert reply is not None
        send = AsyncMock(return_value=SendResult(delivered=True, message_id="1"))
        assert await deliver_portable_reply(reply, send)
        send.assert_awaited_once()
        assert send.await_args is not None
        _check_wire(
            platform,
            send.await_args.args[0],
            f"竞技池票选：{_URL}pvp\n大师模式票选：{_URL}costMode",
            image=False,
        )
    else:
        assert reply is None
    assert not service.mock_calls


@pytest.mark.parametrize(
    ("text", "mode", "tab"),
    [
        ("竞技投票", PeakType.STANDARD, "pvp"),
        ("大师票选", PeakType.MASTER, "costMode"),
    ],
)
@pytest.mark.parametrize("delivered", [True, False])
async def test_vote_receipt(
    platform: Platform, text: str, mode: PeakType, tab: str, *, delivered: bool
) -> None:
    vote = AsyncMock(return_value=PeakQueryResult(image=b"image"))
    router, context = _route(platform, text, Mock(vote=vote), enabled=True)
    reply = await router.dispatch(context)
    assert reply is not None
    receipt = (
        SendResult(delivered=True, message_id="2")
        if delivered
        else SendResult(delivered=False, error_code="failed", error_message="failed")
    )
    send = AsyncMock(return_value=receipt)
    assert await deliver_portable_reply(reply, send) is delivered
    send.assert_awaited_once()
    vote.assert_awaited_once()
    assert vote.await_args is not None
    assert send.await_args is not None
    assert vote.await_args.kwargs["mode"] == mode
    _check_wire(platform, send.await_args.args[0], f"相关查询：{_URL}{tab}", image=True)


@pytest.mark.parametrize(
    ("text", "mode", "tab"),
    [
        ("竞技票选", PeakType.STANDARD, "pvp"),
        ("大师投票", PeakType.MASTER, "costMode"),
    ],
)
async def test_vote_timeout_without_retry(
    platform: Platform, text: str, mode: PeakType, tab: str
) -> None:
    vote = AsyncMock(side_effect=TimeoutError)
    router, context = _route(platform, text, Mock(vote=vote), enabled=True)
    reply = await router.dispatch(context)
    assert reply is not None
    send = AsyncMock(return_value=SendResult(delivered=True, message_id="3"))
    assert await deliver_portable_reply(reply, send)
    vote.assert_awaited_once()
    assert vote.await_args is not None
    assert vote.await_args.kwargs["mode"] == mode
    send.assert_awaited_once()
    assert send.await_args is not None
    message = send.await_args.args[0]
    assert message.request_succeeded is False
    _check_wire(
        platform,
        message,
        f"票选数据查询超时，请稍后再试。\n\n相关查询：{_URL}{tab}",
        image=False,
    )
