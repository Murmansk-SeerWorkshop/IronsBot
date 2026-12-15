# SPDX-License-Identifier: MIT
"""Checks specific to the distributable defaults, never to a user's overrides."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from ironsbot.config.models.ai import AiProviderConfig
from ironsbot.config.models.identities import IdentityTarget
from ironsbot.config.models.messaging import MessageAction, MessageMentionReplyAction
from ironsbot.config.models.operations import (
    DataSourceConfig,
    RemoteBuildConfig,
    RemoteBuildStepConfig,
)
from ironsbot.config.models.seer import PlayerAccountConfig
from ironsbot.config.models.seer_lucky import LuckySkinWindowAccountConfig
from ironsbot.config.models.settings import QQOfficialAccountConfig
from ironsbot.core.bilibili import (
    BiliAccountCategorySubscriptionConfig,
    BiliPushTargetConfig,
)
from ironsbot.core.messaging import AiIntentAction, PicConfig
from ironsbot.core.promotions import PromotionConfig

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from pydantic import BaseModel

_TEMPLATES: dict[str, type[BaseModel]] = {
    model.__name__: model
    for model in (
        AiProviderConfig,
        IdentityTarget,
        PromotionConfig,
        MessageAction,
        MessageMentionReplyAction,
        RemoteBuildStepConfig,
        RemoteBuildConfig,
        DataSourceConfig,
        PlayerAccountConfig,
        LuckySkinWindowAccountConfig,
        QQOfficialAccountConfig,
        AiIntentAction,
        PicConfig,
    )
}
_TEMPLATES.update(
    bili_push_target=BiliPushTargetConfig,
    bili_category_subscription=BiliAccountCategorySubscriptionConfig,
)

# A project file cannot grant permissions or provision a deployment.
_DEPLOYMENT_ONLY = (
    "ai.providers",
    "bot.superusers",
    "bot.onebot.api_roots",
    "bot.onebot.ws_urls",
    "bot.onebot.trusted_official_bots",
    "bot.onebot.routing.bot_aliases",
    "bot.onebot.routing.groups",
    "bot.onebot.routing.users",
    "bot.onebot.routing.default_bot",
    "bot.qq_official.accounts",
    "bot.qq_official.default_account",
    "bot.qq_official.group_routes",
    "bot.qq_official.private_routes",
    "identities.groups",
    "identities.users",
    "features.group_policy",
    "features.user_policy",
    "bilibili.accounts",
    "bilibili.push.groups",
    "bilibili.push.users",
    "bilibili.live_socket.uids",
    "bilibili.live_socket.trial_uid",
    "bilibili.live_socket.trial_start",
    "operations.headless.accounts",
    "operations.private_extensions.settings",
    "seer.player_accounts",
    "seer.player_account_aliases",
    "seer.lucky_skin_window.accounts",
    "templates.QQOfficialAccountConfig.app_id",
    "templates.QQOfficialAccountConfig.group_policy",
    "templates.QQOfficialAccountConfig.user_policy",
    "templates.MessageAction.target_groups",
    "templates.MessageAction.at_user_ids",
    "templates.MessageMentionReplyAction.users",
)


def _check_template(name: str, model: type[BaseModel], values: object) -> None:
    # Only the optional fields declared by this class belong in its template.
    # Required user inputs, environment secrets and absent (None) values do not.
    allowed = {
        key
        for key, field in model.model_fields.items()
        if key in model.__annotations__
        and not field.is_required()
        and not field.exclude
        and field.default is not None
        and field.default_factory is not RemoteBuildConfig
    }
    if not isinstance(values, dict) or set(values) != allowed:
        msg = f"Invalid or missing fields in defaults.toml templates.{name}"
        raise ValueError(msg)
    if model is IdentityTarget:
        # A real identity requires an endpoint; a bundled template must not have one.
        if values["official"] != {}:
            msg = "defaults.toml templates.IdentityTarget.official must be empty"
            raise ValueError(msg)
        return
    try:
        model.model_validate(values, extra="forbid")
    except ValidationError as exc:
        # Each record supplies its own required fields. Never forgive a nested
        # error (including a missing field inside a supplied list or mapping).
        for error in exc.errors(include_input=False):
            if error["type"] == "missing" and len(error["loc"]) == 1:
                continue
            field = ".".join(map(str, error["loc"]))
            msg = f"Invalid defaults.toml templates.{name}.{field}: {error['type']}"
            raise ValueError(msg) from None


def check_packaged_defaults(
    document: dict[str, Any],
    templates: dict[str, Any],
    secret_paths: Iterable[Sequence[str]],
) -> None:
    _check_deployment_fields(document, templates, secret_paths)
    if not isinstance(templates, dict) or set(templates) != {*_TEMPLATES, "ai_actions"}:
        msg = "Unknown or missing defaults.toml template"
        raise ValueError(msg)
    for name, model in _TEMPLATES.items():
        _check_template(name, model, templates[name])
    actions = templates["ai_actions"]
    if not isinstance(actions, dict):
        msg = "defaults.toml templates.ai_actions must be a table"
        raise TypeError(msg)
    for name, fields in actions.items():
        if not isinstance(fields, dict) or "id" in fields:
            msg = f"Invalid defaults.toml templates.ai_actions.{name}"
            raise ValueError(msg)
        AiIntentAction.model_validate({"id": name, **fields}, extra="forbid")


def _check_deployment_fields(
    document: dict[str, Any],
    templates: dict[str, Any],
    secret_paths: Iterable[Sequence[str]],
) -> None:
    root = {**document, "templates": templates}
    credentials = {".".join(path) for path in secret_paths}
    for field in (*_DEPLOYMENT_ONLY, *sorted(credentials)):
        value = root
        for part in field.split("."):
            if not isinstance(value, dict) or part not in value:
                break
            value = value[part]
        else:
            if field in credentials or value:
                msg = f"Deployment setting not allowed in defaults.toml: {field}"
                raise ValueError(msg)
