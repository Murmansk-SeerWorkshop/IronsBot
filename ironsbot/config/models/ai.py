# SPDX-License-Identifier: MIT
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from typing_extensions import Self

from ironsbot.core.commands import json_object
from ironsbot.core.messaging import AiIntentAction
from ironsbot.core.project_defaults import default_value

KEYWORDS_REQUIRED_ERROR = "enabled AI action must configure keywords"
MESSAGE_REQUIRED_ERROR = "message AI action must configure message"
PROMOTION_REQUIRED_ERROR = "promotion AI action must configure promotion"
TEAM_RECOMMEND_MESSAGES_REQUIRED_ERROR = (
    "team_recommend AI action must configure messages"
)
TEAM_RECOMMEND_LEGACY_MESSAGE_ERROR = (
    "team_recommend AI action uses messages instead of message"
)
AI_REPLY_PROMPT_REQUIRED_ERROR = "ai_reply AI action must configure reply_prompt"
UNKNOWN_AI_ACTION_ERROR = (
    "unknown AI intent action must configure a complete action definition"
)
DEFAULT_AI_PROMPT = default_value("ai.prompt")
DEFAULT_AI_ADMIN_NOTICE_COOLDOWN_SECONDS = default_value(
    "ai.admin_notice_cooldown_seconds"
)
DEFAULT_TEAM_RECOMMEND_INTENT = default_value(
    "templates.ai_actions.team_recommend.intent"
)
DEFAULT_KEYWORD_INFO_PROMPT = default_value(
    "templates.ai_actions.keyword_info.reply_prompt"
)


def builtin_ai_actions() -> dict[str, AiIntentAction]:
    return {
        key: AiIntentAction(id=key, **item)
        for key, item in default_value("templates.ai_actions").items()
    }


def default_ai_actions() -> dict[str, AiIntentAction]:
    return {
        key: AiIntentAction.model_validate(item)
        for key, item in default_value("ai.intent_actions").items()
    }


class AiProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    api_key: str = Field(default="", exclude=True, repr=False)
    base_url: str
    models: list[str]
    thinking: bool = default_value("templates.AiProviderConfig.thinking")

    @field_validator("base_url")
    @classmethod
    def normalize_base_url(cls, value: str) -> str:
        base_url = value.strip().rstrip("/")
        if not base_url:
            raise ValueError("AI provider base_url must not be empty")  # noqa: TRY003
        return base_url

    @field_validator("models")
    @classmethod
    def normalize_models(cls, value: list[str]) -> list[str]:
        models: list[str] = []
        for index, raw_model in enumerate(value):
            model = raw_model.strip()
            if not model:
                raise ValueError(  # noqa: TRY003
                    f"AI provider models[{index}] must not be empty"
                )
            if model not in models:
                models.append(model)
        if not models:
            raise ValueError("AI provider models must not be empty")  # noqa: TRY003
        return models


class AiConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    provider_order: list[str] = Field(
        default_factory=lambda: default_value("ai.provider_order")
    )
    providers: dict[str, AiProviderConfig] = Field(
        default_factory=lambda: default_value("ai.providers")
    )
    prompt: str = default_value("ai.prompt")
    history_turns: int = Field(default=default_value("ai.history_turns"), ge=0, le=20)
    memory: bool = default_value("ai.memory")
    memory_path: Path = Path(default_value("ai.memory_path"))
    memory_turns: int = Field(default=default_value("ai.memory_turns"), ge=0, le=50)
    memory_max_chars: int = Field(default=default_value("ai.memory_max_chars"), gt=0)
    timeout: float = Field(default=default_value("ai.timeout"), gt=0)
    max_tokens: int = Field(default=default_value("ai.max_tokens"), gt=0)
    temperature: float = Field(default=default_value("ai.temperature"), ge=0, le=2)
    max_reply_chars: int = Field(default=default_value("ai.max_reply_chars"), gt=0)
    admin_notice_cooldown_seconds: float = Field(
        default=default_value("ai.admin_notice_cooldown_seconds"),
        ge=0,
    )
    intent_actions_enabled: bool = default_value("ai.intent_actions_enabled")
    intent_actions: dict[str, AiIntentAction] = Field(
        default_factory=default_ai_actions
    )

    @model_validator(mode="after")
    def validate_providers(self) -> Self:
        aliases = list(self.providers)
        for alias in aliases:
            if re.fullmatch(r"[a-z][a-z0-9_]*", alias) is None:
                raise ValueError(  # noqa: TRY003
                    "ai.providers aliases must use lowercase letters, digits, "
                    "and underscores, starting with a letter"
                )

        if not self.provider_order and "provider_order" not in self.model_fields_set:
            self.provider_order.extend(aliases)
        if len(self.provider_order) != len(set(self.provider_order)):
            raise ValueError("ai.provider_order contains duplicates")  # noqa: TRY003
        if self.provider_order and set(self.provider_order) != set(aliases):
            raise ValueError(  # noqa: TRY003
                "ai.provider_order must contain every declared provider exactly once"
            )
        return self

    @property
    def configured_providers(self) -> tuple[tuple[str, AiProviderConfig], ...]:
        return tuple(
            (alias, self.providers[alias])
            for alias in self.provider_order
            if self.providers[alias].api_key.strip()
        )

    @property
    def enabled(self) -> bool:
        return bool(self.configured_providers)

    @field_validator("intent_actions", mode="before")
    @classmethod
    def normalize_actions(cls, value: object) -> object:
        if value is None or value == "":
            return default_ai_actions()

        if isinstance(value, str):
            text = value.strip()
            if not text:
                return default_ai_actions()
            return json_object(text, name="ai.intent_actions")

        return value

    @model_validator(mode="after")
    def merge_default_actions(self) -> Self:
        self.intent_actions = _resolve_action_map(self.intent_actions)
        return self


def _merge_action(
    base_action: AiIntentAction,
    action: AiIntentAction,
) -> dict[str, Any]:
    merged_data = base_action.model_dump()
    action_data = action.model_dump(exclude_unset=True)
    merged_data.update(action_data)
    return merged_data


def _validate_resolved_action(action: AiIntentAction) -> None:
    if not action.enabled:
        return

    if not action.keywords:
        raise ValueError(  # noqa: TRY003
            f"ai.intent_actions.{action.id}: {KEYWORDS_REQUIRED_ERROR}"
        )

    if action.action == "message" and not action.message.strip():
        raise ValueError(  # noqa: TRY003
            f"ai.intent_actions.{action.id}: {MESSAGE_REQUIRED_ERROR}"
        )

    if action.action == "promotion" and not action.promotion.strip():
        raise ValueError(  # noqa: TRY003
            f"ai.intent_actions.{action.id}: {PROMOTION_REQUIRED_ERROR}"
        )

    if action.action == "team_recommend" and not action.messages:
        raise ValueError(  # noqa: TRY003
            f"ai.intent_actions.{action.id}: {TEAM_RECOMMEND_MESSAGES_REQUIRED_ERROR}"
        )

    if action.action == "ai_reply" and not action.reply_prompt.strip():
        raise ValueError(  # noqa: TRY003
            f"ai.intent_actions.{action.id}: {AI_REPLY_PROMPT_REQUIRED_ERROR}"
        )


def _validate_custom_action(action_id: str, action: AiIntentAction) -> None:
    if not action.enabled:
        return

    fields_set = action.model_fields_set
    if "keywords" not in fields_set or "action" not in fields_set:
        raise ValueError(  # noqa: TRY003
            f"ai.intent_actions.{action_id}: {UNKNOWN_AI_ACTION_ERROR}"
        )


def _validate_no_legacy_team_recommend_message(
    action_id: str,
    action: AiIntentAction,
) -> None:
    fields_set = action.model_fields_set
    is_team_recommend = (
        action_id == "team_recommend" and "action" not in fields_set
    ) or ("action" in fields_set and action.action == "team_recommend")
    if not is_team_recommend or "message" not in fields_set:
        return

    raise ValueError(  # noqa: TRY003
        f"ai.intent_actions.{action_id}: {TEAM_RECOMMEND_LEGACY_MESSAGE_ERROR}"
    )


def _resolve_action_map(
    configured_actions: dict[str, AiIntentAction],
) -> dict[str, AiIntentAction]:
    builtins = builtin_ai_actions()
    resolved: dict[str, AiIntentAction] = {}

    for raw_action_id, action in configured_actions.items():
        action_id = raw_action_id.strip()
        if not action_id:
            continue

        _validate_no_legacy_team_recommend_message(action_id, action)

        builtin_action = builtins.get(action_id)
        if builtin_action is None:
            _validate_custom_action(action_id, action)
            resolved_action = action.model_copy(update={"id": action_id})
        else:
            resolved_action = AiIntentAction.model_validate(
                _merge_action(builtin_action, action)
            )
            resolved_action.id = action_id

        _validate_resolved_action(resolved_action)
        resolved[action_id] = resolved_action

    return resolved
