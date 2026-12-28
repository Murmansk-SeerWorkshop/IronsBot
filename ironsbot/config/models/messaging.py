# SPDX-License-Identifier: MIT
from __future__ import annotations

import datetime as dt
import re
from string import Formatter
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictStr,
    field_validator,
    model_validator,
)
from typing_extensions import Self

from ironsbot.config.message_variables import expand_message_variables
from ironsbot.config.qq_references import (  # noqa: TC001 - Pydantic resolves aliases
    QQReferenceList,
)
from ironsbot.core.commands import (  # noqa: TC001 - Pydantic resolves aliases
    NormalizedStringList,
)
from ironsbot.core.features import Feature
from ironsbot.core.messaging import SendpicBehaviorConfig
from ironsbot.core.project_defaults import default_value
from ironsbot.core.time import normalize_daily_time_with_seconds

ENABLED_MENTION_USERS_REQUIRED_ERROR = "已启用的提及回复必须配置 users"
COMMAND_ID_REQUIRED_ERROR = "command message action requires a non-empty id"
COMMAND_MESSAGES_EMPTY_ERROR = "messages 中的消息内容不能为空"
COMMAND_ID_FORMAT_ERROR = (
    "command message action id may only contain letters, numbers, dots, "
    "underscores, and hyphens"
)
TEAM_AUDIT_WELCOME_MESSAGE_REQUIRED_ERROR = (
    "team_audit_welcome.message must not be empty"
)
TEAM_AUDIT_FINAL_FOLLOWUP_AFTER_HOURS_ERROR = (
    "team_audit_welcome.final_followup_after_hours "
    "must be greater than followup_after_hours"
)
OUTBOUND_RATE_LIMIT_MESSAGE_REQUIRED_ERROR = (
    "outbound_rate_limit.cooldown_message must not be empty"
)
PUSH_PARALLEL_TARGETS_ERROR = "max_parallel_targets must be -1 or positive"
OUTBOUND_RATE_LIMIT_WINDOWS_REQUIRED_ERROR = (
    "outbound_rate_limit.windows must not be empty"
)
OUTBOUND_RATE_LIMIT_WINDOWS_DUPLICATE_ERROR = (
    "outbound_rate_limit.windows contains duplicate window_seconds"
)
PUSH_UNSUBSCRIBE_REQUIRED_ERROR = (
    "push_unsubscribe requires non-empty commands and restore_commands"
)
MESSAGE_ID_DUPLICATE_ERROR = "消息 id 必须全局唯一"
MESSAGE_TRIGGER_ERROR = "message requires commands, keywords or time"
MESSAGE_SCHEDULE_FIELDS_ERROR = "schedule-only fields require time"
CALENDAR_ERROR = "date、day_of_week、day 互斥，month 必须搭配数字 day"
DATE_ERROR = "date 必须为 YYYY-MM-DD 格式的有效日期"
MESSAGE_MATCH_MODE_ERROR = "match_mode requires keywords"
MESSAGE_SUBSCRIPTION_ERROR = "subscription_id must be a stable message identifier"
MESSAGE_SUBSCRIPTION_DUPLICATE_ERROR = (
    "scheduled message subscription_id must be unique"
)
RETIRED_ACTIVITY_FEATURE_ERROR = "retired activity feature; use web_activity"
SCHEDULE_TIME_ERROR = "messaging.messages.time must use HH:MM or HH:MM:SS"
_SCHEDULE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
COMMAND_COOLDOWN_MESSAGE_REQUIRED_ERROR = (
    "messaging.command_cooldown.cooldown_message must not be empty"
)
COMMAND_COOLDOWN_MESSAGE_FORMAT_ERROR = (
    "messaging.command_cooldown.cooldown_message only supports {remaining_seconds}"
)
COMMAND_COOLDOWN_IN_PROGRESS_REQUIRED_ERROR = (
    "messaging.command_cooldown.in_progress_message must not be empty"
)
COMMAND_COOLDOWN_DUPLICATE_REQUIRED_ERROR = (
    "messaging.command_cooldown.duplicate_message must not be empty"
)
COMMAND_COOLDOWN_WINDOWS_REQUIRED_ERROR = (
    "messaging.command_cooldown.windows must not be empty"
)
COMMAND_COOLDOWN_WINDOWS_DUPLICATE_ERROR = (
    "messaging.command_cooldown.windows contains duplicate window_seconds"
)
COMMAND_COOLDOWN_EMPTY_ID_ERROR = (
    "messaging.command_cooldown.commands contains an empty command id"
)


class DuplicateMessageIdError(ValueError):
    @classmethod
    def from_ids(cls, message_ids: set[str]) -> DuplicateMessageIdError:
        duplicate_text = ", ".join(sorted(message_ids))
        return cls(f"{MESSAGE_ID_DUPLICATE_ERROR}: {duplicate_text}")


class CommandCooldownWindowConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    window_seconds: float = Field(gt=0)
    max_requests: int = Field(ge=1)


def _normalize_command_cooldown_windows(
    windows: list[CommandCooldownWindowConfig],
    *,
    required: bool,
) -> list[CommandCooldownWindowConfig]:
    if not windows:
        if required:
            raise ValueError(COMMAND_COOLDOWN_WINDOWS_REQUIRED_ERROR)
        return []
    seen: set[float] = set()
    for window in windows:
        if window.window_seconds in seen:
            raise ValueError(COMMAND_COOLDOWN_WINDOWS_DUPLICATE_ERROR)
        seen.add(window.window_seconds)
    return sorted(windows, key=lambda item: item.window_seconds)


class DuplicateWindowConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    taomee: float = Field(
        default=default_value(
            "messaging.command_cooldown.duplicate_window_seconds.taomee"
        ),
        ge=0,
        allow_inf_nan=False,
        strict=True,
    )
    local: float = Field(
        default=default_value(
            "messaging.command_cooldown.duplicate_window_seconds.local"
        ),
        ge=0,
        allow_inf_nan=False,
        strict=True,
    )
    other_network: float = Field(
        default=default_value(
            "messaging.command_cooldown.duplicate_window_seconds.other_network"
        ),
        ge=0,
        allow_inf_nan=False,
        strict=True,
    )


class CommandCooldownConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    enabled: bool = default_value("messaging.command_cooldown.enabled")
    windows: list[CommandCooldownWindowConfig] = Field(
        default_factory=lambda: [
            CommandCooldownWindowConfig.model_validate(item)
            for item in default_value("messaging.command_cooldown.windows")
        ]
    )
    cooldown_message: str = default_value("messaging.command_cooldown.cooldown_message")
    in_progress_message: str = default_value(
        "messaging.command_cooldown.in_progress_message"
    )
    duplicate_window_seconds: DuplicateWindowConfig = Field(
        default_factory=DuplicateWindowConfig
    )
    duplicate_message: str = default_value(
        "messaging.command_cooldown.duplicate_message"
    )
    commands: dict[str, list[CommandCooldownWindowConfig]] = Field(
        default_factory=lambda: default_value("messaging.command_cooldown.commands")
    )

    @field_validator("duplicate_window_seconds", mode="before")
    @classmethod
    def migrate_duplicate_window(cls, value: object) -> object:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return {"taomee": value, "other_network": value}
        return value

    @field_validator("cooldown_message")
    @classmethod
    def validate_cooldown_message(cls, value: str) -> str:
        message = value.strip()
        if not message:
            raise ValueError(COMMAND_COOLDOWN_MESSAGE_REQUIRED_ERROR)
        try:
            fields = {
                field_name
                for _literal, field_name, _format_spec, _conversion in (
                    Formatter().parse(message)
                )
                if field_name is not None
            }
        except ValueError as exc:
            raise ValueError(COMMAND_COOLDOWN_MESSAGE_FORMAT_ERROR) from exc
        if fields - {"remaining_seconds"}:
            raise ValueError(COMMAND_COOLDOWN_MESSAGE_FORMAT_ERROR)
        try:
            message.format(remaining_seconds=1)
        except (KeyError, ValueError, AttributeError, IndexError) as exc:
            raise ValueError(COMMAND_COOLDOWN_MESSAGE_FORMAT_ERROR) from exc
        return message

    @field_validator("in_progress_message")
    @classmethod
    def validate_in_progress_message(cls, value: str) -> str:
        message = value.strip()
        if not message:
            raise ValueError(COMMAND_COOLDOWN_IN_PROGRESS_REQUIRED_ERROR)
        return message

    @field_validator("duplicate_message")
    @classmethod
    def validate_duplicate_message(cls, value: str) -> str:
        message = value.strip()
        if not message:
            raise ValueError(COMMAND_COOLDOWN_DUPLICATE_REQUIRED_ERROR)
        return message

    @field_validator("windows")
    @classmethod
    def validate_windows(
        cls,
        value: list[CommandCooldownWindowConfig],
    ) -> list[CommandCooldownWindowConfig]:
        return _normalize_command_cooldown_windows(value, required=True)

    @field_validator("commands")
    @classmethod
    def normalize_commands(
        cls,
        value: dict[str, list[CommandCooldownWindowConfig]],
    ) -> dict[str, list[CommandCooldownWindowConfig]]:
        normalized: dict[str, list[CommandCooldownWindowConfig]] = {}
        for raw_key, windows in value.items():
            key = raw_key.strip()
            if not key:
                raise ValueError(COMMAND_COOLDOWN_EMPTY_ID_ERROR)
            normalized[key] = _normalize_command_cooldown_windows(
                windows,
                required=False,
            )
        return normalized

    def windows_for(
        self,
        command_id: str,
    ) -> tuple[CommandCooldownWindowConfig, ...]:
        return tuple(self.commands.get(command_id, self.windows))


class MessageAction(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    @property
    def schedule_feature(self) -> str:
        if "feature" not in self.model_fields_set:
            return Feature.TEXT_PUSH.value
        return self.feature

    @property
    def uses_activity_subscription(self) -> bool:
        return self.feature == self.subscription_id == "seer_activity_push"

    id: str = default_value("templates.MessageAction.id")
    name: str = default_value("templates.MessageAction.name")
    enabled: bool = default_value("templates.MessageAction.enabled")
    feature: str = default_value("templates.MessageAction.feature")
    messages: list[str] = Field(min_length=1)
    commands: NormalizedStringList = Field(
        default_factory=lambda: default_value("templates.MessageAction.commands")
    )
    keywords: NormalizedStringList = Field(
        default_factory=lambda: default_value("templates.MessageAction.keywords")
    )
    match_mode: Literal["exact", "contains"] = default_value(
        "templates.MessageAction.match_mode"
    )
    at_user_ids: QQReferenceList = Field(
        default_factory=lambda: default_value("templates.MessageAction.at_user_ids")
    )
    target_groups: QQReferenceList = Field(
        default_factory=lambda: default_value("templates.MessageAction.target_groups")
    )
    time: str = default_value("templates.MessageAction.time")
    day_of_week: str | None = None
    date: str | None = None
    day: Annotated[int, Field(strict=True, ge=1, le=31)] | Literal["last"] | None = None
    month: int | None = Field(default=None, strict=True, ge=1, le=12)
    subscription_id: str = default_value("templates.MessageAction.subscription_id")
    renderer: str = default_value("templates.MessageAction.renderer")
    renderer_parameters: dict[str, str] = Field(
        default_factory=lambda: default_value(
            "templates.MessageAction.renderer_parameters"
        )
    )
    unresolved_mentions: Literal["skip", "text"] = default_value(
        "templates.MessageAction.unresolved_mentions"
    )
    mention_fallback_name: str = default_value(
        "templates.MessageAction.mention_fallback_name"
    )

    @field_validator("date")
    @classmethod
    def validate_date(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise ValueError(DATE_ERROR)
        if value is not None:
            dt.date.fromisoformat(value)
        return value

    @model_validator(mode="after")
    def validate_calendar(self) -> Self:
        selectors = (self.date, self.day_of_week, self.day)
        if sum(item is not None for item in selectors) > 1:
            raise ValueError(CALENDAR_ERROR)
        if self.month is not None and not isinstance(self.day, int):
            raise ValueError(CALENDAR_ERROR)
        return self

    @property
    def calendar_label(self) -> str | None:
        if self.date:
            return f"单次 {self.date}"
        if self.month:
            return f"每年{self.month}月{self.day}日"
        if self.day == "last":
            return "每月最后一天"
        return f"每月{self.day}日" if self.day else None

    @field_validator("time")
    @classmethod
    def normalize_time(cls, value: str) -> str:
        if not value:
            return value
        return normalize_daily_time_with_seconds(
            value, error_message=SCHEDULE_TIME_ERROR
        )

    @model_validator(mode="after")
    def default_schedule_feature(self) -> Self:
        if (
            self.time
            and not (self.commands or self.keywords)
            and "feature" not in self.model_fields_set
        ):
            self.feature = Feature.TEXT_PUSH.value
        return self

    @model_validator(mode="after")
    def validate_triggers(self) -> Self:
        if "time" in self.model_fields_set and not self.time:
            raise ValueError(SCHEDULE_TIME_ERROR)
        if not self.id:
            raise ValueError(COMMAND_ID_REQUIRED_ERROR)
        if not _SCHEDULE_ID_PATTERN.fullmatch(self.id):
            raise ValueError(COMMAND_ID_FORMAT_ERROR)
        if not (self.commands or self.keywords or self.time):
            raise ValueError(MESSAGE_TRIGGER_ERROR)
        schedule_fields = {
            "target_groups",
            "day_of_week",
            "date",
            "month",
            "day",
            "subscription_id",
            "renderer",
            "renderer_parameters",
            "unresolved_mentions",
            "mention_fallback_name",
        }
        if not self.time and schedule_fields & self.model_fields_set:
            raise ValueError(MESSAGE_SCHEDULE_FIELDS_ERROR)
        if "match_mode" in self.model_fields_set and not self.keywords:
            raise ValueError(MESSAGE_MATCH_MODE_ERROR)
        if self.subscription_id:
            self.subscription_id = self.subscription_id.strip()
            if not _SCHEDULE_ID_PATTERN.fullmatch(self.subscription_id):
                raise ValueError(MESSAGE_SUBSCRIPTION_ERROR)
        if self.feature in {"web_activity_link", "web_activity_push"}:
            raise ValueError(RETIRED_ACTIVITY_FEATURE_ERROR)
        return self

    @field_validator("id", "name")
    @classmethod
    def normalize_optional_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("feature")
    @classmethod
    def normalize_feature(cls, value: str) -> str:
        feature = value.strip()
        return feature or default_value("templates.MessageAction.feature")

    @field_validator("messages")
    @classmethod
    def validate_messages(cls, value: list[str]) -> list[str]:
        messages = [message.strip() for message in value]
        if any(not message for message in messages):
            raise ValueError(COMMAND_MESSAGES_EMPTY_ERROR)
        return messages


class MessageMentionReplyAction(BaseModel):
    """Reply sequence triggered when one configured user mentions the bot."""

    model_config = ConfigDict(extra="forbid", validate_default=True)

    id: str
    name: str = default_value("templates.MessageMentionReplyAction.name")
    enabled: bool = default_value("templates.MessageMentionReplyAction.enabled")
    users: NormalizedStringList = Field(
        default_factory=lambda: default_value(
            "templates.MessageMentionReplyAction.users"
        )
    )
    messages: list[str] = Field(min_length=1)

    @field_validator("id", "name")
    @classmethod
    def normalize_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("messages")
    @classmethod
    def validate_messages(cls, value: list[str]) -> list[str]:
        messages = [message.strip() for message in value]
        if any(not message for message in messages):
            raise ValueError(COMMAND_MESSAGES_EMPTY_ERROR)
        return messages

    @model_validator(mode="after")
    def validate_action(self) -> Self:
        if not self.id:
            raise ValueError(COMMAND_ID_REQUIRED_ERROR)
        if not _SCHEDULE_ID_PATTERN.fullmatch(self.id):
            raise ValueError(COMMAND_ID_FORMAT_ERROR)
        if self.enabled and not self.users:
            raise ValueError(ENABLED_MENTION_USERS_REQUIRED_ERROR)
        return self


class OutboundRateLimitWindowConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    window_seconds: float = Field(gt=0)
    max_messages: int = Field(ge=1)


class OutboundRateLimitConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    enabled: bool = default_value("messaging.outbound_rate_limit.enabled")
    windows: list[OutboundRateLimitWindowConfig] = Field(
        default_factory=lambda: [
            OutboundRateLimitWindowConfig.model_validate(item)
            for item in default_value("messaging.outbound_rate_limit.windows")
        ]
    )
    cooldown_message: str = default_value(
        "messaging.outbound_rate_limit.cooldown_message"
    )

    @field_validator("cooldown_message")
    @classmethod
    def validate_cooldown_message(cls, value: str) -> str:
        message = value.strip()
        if not message:
            raise ValueError(OUTBOUND_RATE_LIMIT_MESSAGE_REQUIRED_ERROR)
        return message

    @field_validator("windows")
    @classmethod
    def validate_windows(
        cls,
        value: list[OutboundRateLimitWindowConfig],
    ) -> list[OutboundRateLimitWindowConfig]:
        if not value:
            raise ValueError(OUTBOUND_RATE_LIMIT_WINDOWS_REQUIRED_ERROR)
        seen: set[float] = set()
        for window in value:
            if window.window_seconds in seen:
                raise ValueError(OUTBOUND_RATE_LIMIT_WINDOWS_DUPLICATE_ERROR)
            seen.add(window.window_seconds)
        return sorted(value, key=lambda item: item.window_seconds)


class PushUnsubscribeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    commands: NormalizedStringList = Field(
        default_factory=lambda: default_value("messaging.push_unsubscribe.commands")
    )
    restore_commands: NormalizedStringList = Field(
        default_factory=lambda: default_value(
            "messaging.push_unsubscribe.restore_commands"
        )
    )
    hint: str = default_value("messaging.push_unsubscribe.hint")
    group_hint: str = default_value("messaging.push_unsubscribe.group_hint")

    @field_validator("hint", "group_hint")
    @classmethod
    def validate_required_text(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError(PUSH_UNSUBSCRIBE_REQUIRED_ERROR)
        return text

    @model_validator(mode="after")
    def validate_commands(self) -> Self:
        if not self.commands or not self.restore_commands:
            raise ValueError(PUSH_UNSUBSCRIBE_REQUIRED_ERROR)
        return self


class ProactiveDeliveryConfig(BaseModel):
    """Bounded retry policy shared by all proactive message producers."""

    model_config = ConfigDict(extra="forbid", validate_default=True)

    max_attempts: int = Field(
        default=default_value("messaging.proactive_delivery.max_attempts"), ge=1
    )
    max_parallel_targets: int = default_value(
        "messaging.proactive_delivery.max_parallel_targets"
    )
    retry_batch_divisor: int = Field(
        default=default_value("messaging.proactive_delivery.retry_batch_divisor"), ge=1
    )
    retry_delay_seconds: float = Field(
        default=default_value("messaging.proactive_delivery.retry_delay_seconds"), ge=0
    )
    transport_failure_cooldown_seconds: float = Field(
        default=default_value(
            "messaging.proactive_delivery.transport_failure_cooldown_seconds"
        ),
        ge=0,
    )

    @field_validator("max_parallel_targets")
    @classmethod
    def validate_max_parallel_targets(cls, value: int) -> int:
        if value != -1 and value < 1:
            raise ValueError(PUSH_PARALLEL_TARGETS_ERROR)
        return value


class RedPacketNoticeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    enabled: bool = default_value("messaging.red_packet_notice.enabled")
    cooldown_seconds: float = Field(
        default=default_value("messaging.red_packet_notice.cooldown_seconds"), ge=0
    )


class MeetingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    number: str = default_value("messaging.meeting.number")
    template: str = default_value("messaging.meeting.template")
    commands: NormalizedStringList = Field(
        default_factory=lambda: default_value("messaging.meeting.commands")
    )


class TeamAuditWelcomeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    enabled: bool = default_value("messaging.team_audit_welcome.enabled")
    message: str = default_value("messaging.team_audit_welcome.message")
    followup_enabled: bool = default_value(
        "messaging.team_audit_welcome.followup_enabled"
    )
    followup_after_hours: float = Field(
        default=default_value("messaging.team_audit_welcome.followup_after_hours"), gt=0
    )
    followup_message: str = default_value(
        "messaging.team_audit_welcome.followup_message"
    )
    final_followup_enabled: bool = default_value(
        "messaging.team_audit_welcome.final_followup_enabled"
    )
    final_followup_after_hours: float = Field(
        default=default_value(
            "messaging.team_audit_welcome.final_followup_after_hours"
        ),
        gt=0,
    )
    final_followup_message: str = default_value(
        "messaging.team_audit_welcome.final_followup_message"
    )

    @field_validator(
        "message",
        "followup_message",
        "final_followup_message",
    )
    @classmethod
    def validate_message(cls, value: str) -> str:
        message = value.strip()
        if not message:
            raise ValueError(TEAM_AUDIT_WELCOME_MESSAGE_REQUIRED_ERROR)
        return message

    @model_validator(mode="after")
    def validate_final_followup_time(self) -> Self:
        if (
            self.followup_enabled
            and self.final_followup_enabled
            and self.final_followup_after_hours <= self.followup_after_hours
        ):
            raise ValueError(TEAM_AUDIT_FINAL_FOLLOWUP_AFTER_HOURS_ERROR)
        return self


class MessageConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    command_cooldown: CommandCooldownConfig = Field(
        default_factory=CommandCooldownConfig
    )
    outbound_rate_limit: OutboundRateLimitConfig = Field(
        default_factory=OutboundRateLimitConfig
    )
    push_unsubscribe: PushUnsubscribeConfig = Field(
        default_factory=PushUnsubscribeConfig
    )
    proactive_delivery: ProactiveDeliveryConfig = Field(
        default_factory=ProactiveDeliveryConfig
    )
    red_packet_notice: RedPacketNoticeConfig = Field(
        default_factory=RedPacketNoticeConfig
    )
    variables: dict[str, StrictStr] = Field(
        default_factory=lambda: default_value("messaging.variables")
    )
    messages: list[MessageAction] = Field(
        default_factory=lambda: default_value("messaging.messages")
    )
    mention_replies: list[MessageMentionReplyAction] = Field(
        default_factory=lambda: default_value("messaging.mention_replies")
    )
    meeting: MeetingConfig = Field(default_factory=MeetingConfig)
    team_audit_welcome: TeamAuditWelcomeConfig = Field(
        default_factory=TeamAuditWelcomeConfig
    )
    sendpic: SendpicBehaviorConfig = Field(default_factory=SendpicBehaviorConfig)

    @property
    def command_feature_keys(self) -> frozenset[str]:
        return frozenset(
            action.feature
            for action in self.messages
            if action.commands or action.keywords
        )

    @property
    def schedule_feature_keys(self) -> frozenset[str]:
        # Reusing an activity subscription must not grant it via text_push.
        return frozenset(
            action.schedule_feature
            for action in self.scheduled_actions
            if not action.uses_activity_subscription
        )

    @property
    def command_actions(self) -> tuple[MessageAction, ...]:
        return tuple(action for action in self.messages if action.commands)

    @property
    def keyword_actions(self) -> tuple[MessageAction, ...]:
        return tuple(action for action in self.messages if action.keywords)

    @property
    def scheduled_actions(self) -> tuple[MessageAction, ...]:
        return tuple(action for action in self.messages if action.time)

    @model_validator(mode="after")
    def validate_messages(self) -> Self:
        seen: set[str] = set()
        duplicates: set[str] = set()
        for task in self.messages:
            if task.id in seen:
                duplicates.add(task.id)
            seen.add(task.id)
        if duplicates:
            raise DuplicateMessageIdError.from_ids(duplicates)
        subscriptions = (
            {"seer_activity_push"}
            if any(task.uses_activity_subscription for task in self.scheduled_actions)
            else set()
        )
        for task in self.scheduled_actions:
            if task.uses_activity_subscription:
                continue
            key = task.subscription_id or task.id
            if key in subscriptions:
                raise ValueError(MESSAGE_SUBSCRIPTION_DUPLICATE_ERROR)
            subscriptions.add(key)

        self.variables, expanded = expand_message_variables(
            self.variables, [action.messages for action in self.messages]
        )
        for action, messages in zip(self.messages, expanded, strict=True):
            action.messages = messages
        return self
