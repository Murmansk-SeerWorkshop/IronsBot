from collections.abc import Awaitable, Callable

import pytest

from ironsbot.config.models.ai import AiConfig
from ironsbot.config.models.features import FeatureConfig
from ironsbot.core.messaging import AiIntentAction
from ironsbot.core.platform import ActorRef, ConversationRef, Platform
from ironsbot.services.ai import intent
from ironsbot.services.ai.history import HistoryMessage
from ironsbot.services.ai.responses import AiResponseResult
from ironsbot.services.ai.service import AiService
from ironsbot.services.identity_principals import IdentityPrincipalService
from tests.helpers.ai import FakeAiCompletionClient, configured_ai_config
from tests.helpers.runtime import build_test_runtime

CompletionRequester = Callable[
    [AiConfig, list[HistoryMessage]],
    Awaitable[AiResponseResult],
]


def _actor(user_id: int) -> ActorRef:
    return ActorRef(Platform.ONEBOT, str(user_id))


def _group(group_id: int) -> ConversationRef:
    return ConversationRef(Platform.ONEBOT, "group", str(group_id))


def test_intent_reply_yes_parser_accepts_short_yes_forms() -> None:
    assert intent.classify_reply(" yes.")
    assert intent.classify_reply("是")
    assert intent.classify_reply("符合\nreason")
    assert intent.classify_reply("no") is False


def test_intent_template_preserves_unknown_fields() -> None:
    action = AiIntentAction(
        id="unit",
        keywords=["战队"],
        action="message",
        message="ok",
        intent="join",
    )

    assert (
        intent.format_action_template(
            action,
            "{action_id}:{feature}:{intent}:{keywords}:{message}:{missing}",
            "我要加战队",
        )
        == "unit:ai_intent:join:战队:我要加战队:{missing}"
    )


def test_intent_keyword_match_normalizes_text() -> None:
    assert intent.contains_any_keyword("加 战队", ["加战队"])
    assert not intent.contains_any_keyword("我要 加 战队", ["加战队"])


def _manual_action() -> AiIntentAction:
    return AiIntentAction(
        id="fire_manual",
        feature="ai_intent_fire_manual",
        keywords=["手册"],
        action="message",
        message="ok",
        intent="manual",
    )


def _runtime(
    action: AiIntentAction,
    *allowed_features: str,
    superuser_bypass: bool = False,
    superuser_ids: tuple[int, ...] = (),
):
    enabled = allowed_features or ("ai_intent", action.feature)
    return build_test_runtime(
        feature_config=FeatureConfig(
            group_policy={"4": list(dict.fromkeys(enabled))},
            superuser_bypass=superuser_bypass,
        ),
        superuser_ids=superuser_ids,
    )


async def _yes_completion(
    _config: AiConfig,
    _messages: list[HistoryMessage],
) -> AiResponseResult:
    return AiResponseResult(status_code=200, reply="yes")


def _service(
    action: AiIntentAction,
    *allowed_features: str,
    request_completion: CompletionRequester = _yes_completion,
    second: AiIntentAction | None = None,
) -> AiService:
    actions = {action.id: action}
    if second:
        actions[second.id] = second
    config = configured_ai_config(
        api_key="key",
        memory=False,
        intent_actions=actions,
    )
    runtime = _runtime(action, *allowed_features)
    return AiService(
        config,
        runtime.features,
        runtime.admin_notices,
        ("战队",),
        IdentityPrincipalService(),
        FakeAiCompletionClient(config, request_completion),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["不确定", " ", "no, maybe", "no\nyes", "否。", "NO"])
async def test_only_explicit_no_advances_to_next_action(reply: str) -> None:
    calls = []
    first = _manual_action()
    second = first.model_copy(update={"id": "next"})

    async def classify(
        _config: AiConfig, _messages: list[HistoryMessage]
    ) -> AiResponseResult:
        calls.append(reply if not calls else "yes")
        return AiResponseResult(status_code=200, reply=calls[-1])

    service = _service(first, second=second, request_completion=classify)
    result = await service.classify_intent(
        "手册", actor=_actor(2), conversation=_group(4)
    )
    advance = reply in {"否。", "NO"}
    assert calls == ([reply, "yes"] if advance else [reply])
    assert result == (second if advance else None)


def test_fire_manual_action_requires_group_feature() -> None:
    action = _manual_action()
    runtime = _runtime(action, "ai_intent")

    assert not intent.is_action_allowed(runtime.features, _actor(2), _group(4), action)


def test_fire_manual_action_allows_superuser_bypass() -> None:
    action = _manual_action()
    runtime = _runtime(
        action,
        "ai_intent",
        superuser_bypass=True,
        superuser_ids=(2,),
    )

    assert intent.is_action_allowed(runtime.features, _actor(2), _group(4), action)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "我想要手册链接",
        "我想要手册",
        "求手册",
        "火火手册在哪？",
        "手册",
        "请发给我手册链接",
    ],
)
async def test_manual_promotion_direct_request(text: str) -> None:
    action = _manual_action().model_copy(
        update={"action": "promotion", "promotion": "fire_manual"}
    )

    async def unexpected(
        _config: AiConfig, _messages: list[HistoryMessage]
    ) -> AiResponseResult:
        pytest.fail("manual request should not call AI")

    for allowed in [("ai_intent", action.feature), ("ai_intent",)]:
        service = _service(action, *allowed, request_completion=unexpected)
        matched = await service.classify_intent(
            text, actor=_actor(2), conversation=_group(4)
        )
        assert matched == (action if action.feature in allowed else None)


@pytest.mark.parametrize(
    "text",
    [
        "手册更新了吗",
        "手册里写错了",
        "我不要手册",
        "我分享手册链接",
        "我发手册链接",
        "我提供手册地址",
        "请问我发手册链接可以吗",
        "可以我分享手册链接吗",
    ],
)
def test_manual_discussion_is_not_a_request(text: str) -> None:
    action = _manual_action().model_copy(
        update={"action": "promotion", "promotion": "fire_manual"}
    )
    assert not intent.is_manual_request(action, text)


@pytest.mark.asyncio
async def test_keyword_in_a_sentence_does_not_call_ai() -> None:
    called = False

    async def request_completion(
        _config: AiConfig,
        _messages: list[HistoryMessage],
    ) -> AiResponseResult:
        nonlocal called
        called = True
        return AiResponseResult(status_code=200, reply="yes")

    matched = await _service(
        _manual_action(),
        request_completion=request_completion,
    ).classify_intent(
        "我是抄火火手册里面说的。",
        actor=_actor(2),
        conversation=_group(4),
    )

    assert matched is None
    assert not called


@pytest.mark.asyncio
async def test_ai_intent_feature_gate_blocks_action_specific_feature() -> None:
    called = False
    action = AiIntentAction(
        id="team_recommend",
        feature="ai_intent_team_recommend",
        keywords=["战队"],
        action="team_recommend",
        messages=["审核群链接", "审核群号"],
        intent="team",
    )

    async def request_completion(
        _config: AiConfig,
        _messages: list[HistoryMessage],
    ) -> AiResponseResult:
        nonlocal called
        called = True
        return AiResponseResult(status_code=200, reply="yes")

    matched = await _service(
        action,
        action.feature,
        request_completion=request_completion,
    ).classify_intent(
        "战队",
        actor=_actor(2),
        conversation=_group(4),
    )

    assert matched is None
    assert not called


@pytest.mark.asyncio
async def test_fire_manual_keyword_action_calls_ai_and_matches() -> None:
    prompts: list[str] = []

    async def request_completion(
        _config: AiConfig,
        messages: list[HistoryMessage],
    ) -> AiResponseResult:
        prompts.append(messages[-1]["content"])
        return AiResponseResult(status_code=200, reply="yes")

    action = _manual_action()
    matched = await _service(
        action,
        request_completion=request_completion,
    ).classify_intent(
        "手 册",
        actor=_actor(2),
        conversation=_group(4),
    )

    assert matched == action
    assert prompts


@pytest.mark.asyncio
async def test_fire_manual_strong_intent_respects_ai_no() -> None:
    async def request_completion(
        _config: AiConfig,
        _messages: list[HistoryMessage],
    ) -> AiResponseResult:
        return AiResponseResult(status_code=200, reply="no")

    matched = await _service(
        _manual_action(),
        request_completion=request_completion,
    ).classify_intent(
        "手册",
        actor=_actor(2),
        conversation=_group(4),
    )

    assert matched is None
