from __future__ import annotations

import re
from typing import TYPE_CHECKING

from ironsbot.core.commands import (
    command_text_matches,
    normalize_command_text,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ironsbot.core.feature_policy import FeatureService
    from ironsbot.core.messaging import AiIntentAction
    from ironsbot.core.platform import ActorRef, ConversationRef


class TemplateContext(dict[str, str]):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def contains_any_keyword(text: str, keywords: list[str]) -> bool:
    return command_text_matches(text, keywords)


_MANUAL_REQUEST = re.compile(
    r"(?:请问|麻烦你?|请|能不能|可以|谁能|谁有|有没有|有)?"
    r"(?!我(?:分享|发|提供|给))"
    r"(?:给我|帮我|我)?(?:想要?|需要|要|求|求个|来|找|分享|发|给|提供|看看?)?"
    r"(?:给我|我)?(?:一下|下)?(?:一个|一份|个|份)?"
    r"(?:赛尔号)?(?:火火)?手册(?:的)?(?:下载)?(?:链接|地址|入口|网址)?"
    r"(?:在哪[里儿]?|怎么(?:下载|打开|看)|发(?:给我|一下|下)|给我)?"
    r"(?:可以吗|谢谢|吗|嘛|呀|啊|呢|吧)?[。？！?!]*"
)


def matches_manual_text(text: str, keywords: Sequence[str]) -> bool:
    return command_text_matches("手册", keywords) and (
        _MANUAL_REQUEST.fullmatch(normalize_command_text(text)) is not None
    )


def is_manual_request(action: AiIntentAction, text: str) -> bool:
    return (
        action.action == "promotion"
        and action.promotion == "fire_manual"
        and matches_manual_text(text, action.keywords)
    )


def excluded_by_command(
    text: str,
    action: AiIntentAction,
    team_resource_commands: Sequence[str],
) -> bool:
    exclude_commands = list(action.exclude_commands)
    if action.action == "team_resource":
        exclude_commands.extend(team_resource_commands)

    return bool(exclude_commands) and command_text_matches(text, exclude_commands)


def is_action_allowed(
    features: FeatureService,
    actor: ActorRef,
    conversation: ConversationRef,
    action: AiIntentAction,
) -> bool:
    return features.is_feature_allowed(actor, conversation, action.feature)


def is_ai_intent_allowed(
    features: FeatureService,
    actor: ActorRef,
    conversation: ConversationRef,
) -> bool:
    return features.is_feature_allowed(actor, conversation, "ai_intent")


def format_action_template(action: AiIntentAction, template: str, text: str) -> str:
    return template.format_map(
        TemplateContext(
            action_id=action.id or "unnamed",
            feature=action.feature,
            intent=action.intent,
            keywords=", ".join(action.keywords),
            message=text,
        )
    )


def build_intent_prompt(action: AiIntentAction, text: str) -> str:
    return format_action_template(action, action.classifier_prompt, text)


def classify_reply(reply: str) -> bool | None:
    normalized = reply.strip().lower()
    if not normalized:
        return None
    first_line = re.sub(
        r"^[\s.\u3002:\uff1a,\uff0c\"'`]+|"
        r"[\s.\u3002:\uff1a,\uff0c\"'`]+$",
        "",
        normalized.splitlines()[0],
    )
    if first_line in {
        "yes",
        "y",
        "true",
        "\u662f",
        "\u5bf9",
        "\u7b26\u5408",
    }:
        return True
    if normalized.strip(" .。:：,，\"'`") in {
        "no",
        "n",
        "false",
        "否",
        "不是",
        "不符合",
    }:
        return False
    return None
