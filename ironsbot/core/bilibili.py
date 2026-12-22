# SPDX-License-Identifier: MIT
from __future__ import annotations

import re
from datetime import datetime  # noqa: TC003 - resolved by Pydantic at runtime
from pathlib import Path
from typing import Annotated, Literal, cast

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from ironsbot.core.commands import (
    NormalizedStringList,
    json_object,
    string_list,
)
from ironsbot.core.project_defaults import default_value
from ironsbot.core.time import (
    normalize_daily_time,
    normalize_daily_time_with_seconds,
)

INVALID_INTERVAL_TIME_ERROR = "bilibili.polling.windows time must use HH:MM"

BiliPushMode = Literal["full", "link"]
DEFAULT_BILI_PUSH_CONTENT_MAX_CHARS = default_value("bilibili.push.content_max_chars")
DEFAULT_BILI_PUSH_SUMMARY_MAX_CHARS = default_value("bilibili.push.summary_max_chars")
DEFAULT_BILI_LOGIN_NOTICE_COOLDOWN_SECONDS = default_value(
    "bilibili.login_notice_cooldown_seconds"
)
MAX_CLOCK_SECOND = 59
MAX_BOOST_OFFSET = 60


class BiliPushTargetConfigError(ValueError):
    @classmethod
    def empty_onebot_target_reference(cls) -> BiliPushTargetConfigError:
        return cls("bilibili.push targets contain an empty OneBot target ref")


def _normalize_mode(value: object) -> BiliPushMode | None:
    if value is None or value == "":
        return None
    mode = str(value).strip().lower()
    if mode not in {"full", "link"}:
        msg = "bilibili push mode must be full or link"
        raise ValueError(msg)
    return cast("BiliPushMode", mode)


def normalize_account_alias(value: object) -> str:
    """Normalize one configured or user-supplied Bilibili account alias."""

    return str(value).strip().lower()


def _account_alias_list(value: object) -> list[str]:
    return [
        alias
        for raw_alias in string_list(value)
        if (alias := normalize_account_alias(raw_alias))
    ]


def _mode_mapping(value: object) -> dict[str, BiliPushMode]:
    parsed = json_object(value, name="bilibili.push.modes")
    result: dict[str, BiliPushMode] = {}
    for raw_alias, raw_mode in parsed.items():
        alias = normalize_account_alias(raw_alias)
        mode = _normalize_mode(raw_mode)
        if alias and mode is not None:
            result[alias] = mode
    return result


_BiliAccountAliases = Annotated[
    list[str],
    BeforeValidator(_account_alias_list),
]
_OptionalBiliPushMode = Annotated[
    BiliPushMode | None,
    BeforeValidator(_normalize_mode),
]
_RequiredBiliPushMode = Annotated[BiliPushMode, BeforeValidator(_normalize_mode)]
_BiliPushModes = Annotated[
    dict[str, BiliPushMode],
    BeforeValidator(_mode_mapping),
]


class BiliEditWindow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: str
    end: str

    @field_validator("start", "end")
    @classmethod
    def validate_hhmm(cls, value: str) -> str:
        return normalize_daily_time(
            value,
            error_message=INVALID_INTERVAL_TIME_ERROR,
        )


class BiliIntervalWindow(BiliEditWindow):
    minutes: int = Field(gt=0)


class BiliBoostWindow(BaseModel):
    """Extra short polling burst around a recurring wall-clock release slot."""

    model_config = ConfigDict(extra="forbid")

    start: str
    end: str
    interval_minutes: int = Field(gt=0)
    offset_seconds: list[int] = Field(min_length=1)

    @field_validator("start", "end")
    @classmethod
    def validate_hhmmss(cls, value: str) -> str:
        return normalize_daily_time_with_seconds(
            value,
            error_message="bilibili.polling.boost_windows time must use HH:MM:SS",
        )

    @field_validator("offset_seconds")
    @classmethod
    def validate_offset_seconds(cls, value: list[int]) -> list[int]:
        if any(not 0 <= second <= MAX_BOOST_OFFSET for second in value):
            msg = (
                "bilibili.polling.boost_windows offset_seconds must be between 0 and 60"
            )
            raise ValueError(msg)
        if len(set(value)) != len(value):
            msg = (
                "bilibili.polling.boost_windows offset_seconds "
                "must not contain duplicates"
            )
            raise ValueError(msg)
        return sorted(value)


class BiliStorageConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    data_dir: Path = Path(default_value("bilibili.storage.data_dir"))
    history_max_items: int = Field(
        default=default_value("bilibili.storage.history_max_items"), ge=1
    )


class BiliPollingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_minutes: int = Field(
        default=default_value("bilibili.polling.default_minutes"), gt=0
    )
    check_second: int = Field(
        default=default_value("bilibili.polling.check_second"),
        ge=0,
        le=MAX_CLOCK_SECOND,
    )
    windows: list[BiliIntervalWindow] = Field(
        default_factory=lambda: default_value("bilibili.polling.windows"),
        validate_default=True,
    )
    boost_windows: list[BiliBoostWindow] = Field(
        default_factory=lambda: default_value("bilibili.polling.boost_windows"),
        validate_default=True,
    )


class BiliAccountConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uid: int = Field(gt=0)


class BiliPushTargetConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accounts: _BiliAccountAliases = Field(
        default_factory=lambda: default_value("templates.bili_push_target.accounts"),
        validate_default=True,
    )
    mode: _OptionalBiliPushMode = None
    modes: _BiliPushModes = Field(
        default_factory=lambda: default_value("templates.bili_push_target.modes"),
        validate_default=True,
    )


class BiliPushConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: _RequiredBiliPushMode = default_value("bilibili.push.mode")
    accounts: _BiliAccountAliases = Field(
        default_factory=lambda: default_value("bilibili.push.accounts")
    )
    # Per-account modes are opt-in TOML overrides. Targets otherwise inherit mode.
    modes: _BiliPushModes = Field(
        default_factory=lambda: default_value("bilibili.push.modes")
    )
    content_max_chars: int = Field(
        default=DEFAULT_BILI_PUSH_CONTENT_MAX_CHARS,
        ge=1,
    )
    summary_max_chars: int = Field(
        default=DEFAULT_BILI_PUSH_SUMMARY_MAX_CHARS,
        ge=1,
    )
    summary_use_ai: bool = default_value("bilibili.push.summary_use_ai")
    combine_images: bool = default_value("bilibili.push.combine_images")
    groups: dict[str, BiliPushTargetConfig] = Field(
        default_factory=lambda: default_value("bilibili.push.groups"),
        validate_default=True,
    )
    users: dict[str, BiliPushTargetConfig] = Field(
        default_factory=lambda: default_value("bilibili.push.users"),
        validate_default=True,
    )

    @field_validator("groups", "users", mode="before")
    @classmethod
    def normalize_targets(cls, value: object) -> object:
        parsed = json_object(value, name="bilibili.push targets")
        result: dict[str, object] = {}
        for raw_ref, raw_config in parsed.items():
            ref = str(raw_ref).strip()
            if not ref:
                raise BiliPushTargetConfigError.empty_onebot_target_reference()

            if raw_config is None or raw_config == "":
                result[ref] = {}
            else:
                result[ref] = raw_config
        return result


class BiliFilterConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    suppress_push_patterns: NormalizedStringList = Field(
        default_factory=lambda: default_value("bilibili.filters.suppress_push_patterns")
    )


class _CategoryPatterns(BaseModel):
    model_config = ConfigDict(extra="forbid")

    patterns: NormalizedStringList = Field(min_length=1)

    @field_validator("patterns")
    @classmethod
    def validate_patterns(cls, values: list[str]) -> list[str]:
        invalid = next(
            (pattern for pattern in values if not _is_valid_regex(pattern)),
            None,
        )
        if invalid is not None:
            msg = f"bilibili.category_subscriptions has invalid regex {invalid!r}"
            raise ValueError(msg)
        return values


class BiliCategoryWindow(_CategoryPatterns):
    weekdays: list[Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]] = Field(
        min_length=1
    )
    start: str
    end: str

    @field_validator("start", "end")
    @classmethod
    def validate_time(cls, value: str) -> str:
        return normalize_daily_time_with_seconds(
            value, error_message="category window requires HH:MM or HH:MM:SS"
        )

    @model_validator(mode="after")
    def validate_duration(self) -> BiliCategoryWindow:
        if self.start == self.end:
            msg = "category window cannot be empty"
            raise ValueError(msg)
        return self


class BiliDynamicCategoryConfig(_CategoryPatterns):
    """A configurable content category for one monitored Bilibili account."""

    label: str = Field(min_length=1)
    windows: list[BiliCategoryWindow] = Field(default_factory=list)


class BiliAccountCategorySubscriptionConfig(BaseModel):
    """Category controls for a configured account, without account-specific code."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1)
    categories: dict[str, BiliDynamicCategoryConfig] = Field(
        default_factory=lambda: default_value(
            "templates.bili_category_subscription.categories"
        ),
        validate_default=True,
    )
    default_muted_categories: NormalizedStringList = Field(
        default_factory=lambda: default_value(
            "templates.bili_category_subscription.default_muted_categories"
        ),
        validate_default=True,
    )

    @model_validator(mode="after")
    def validate_muted_categories(self) -> BiliAccountCategorySubscriptionConfig:
        unknown = sorted(set(self.default_muted_categories) - set(self.categories))
        if unknown:
            msg = (
                "bilibili.category_subscriptions has unknown muted categories: "
                + ", ".join(unknown)
            )
            raise ValueError(msg)
        return self


class BiliCategorySubscriptionsConfig(BaseModel):
    """Optional, reusable category subscription rules keyed by account alias."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = default_value("bilibili.category_subscriptions.enabled")
    accounts: dict[str, BiliAccountCategorySubscriptionConfig] = Field(
        default_factory=lambda: default_value(
            "bilibili.category_subscriptions.accounts"
        ),
        validate_default=True,
    )

    @field_validator("accounts", mode="before")
    @classmethod
    def normalize_accounts(cls, value: object) -> object:
        parsed = json_object(value, name="bilibili.category_subscriptions.accounts")
        return {
            alias: account
            for raw_alias, account in parsed.items()
            if (alias := normalize_account_alias(raw_alias))
        }


_Positive = Annotated[int, Field(strict=True, gt=0)]


class BiliDetailBackoffConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    enabled: bool = default_value("bilibili.detail_backoff.enabled")
    cooldown_seconds: list[_Positive] = Field(
        default_factory=lambda: default_value(
            "bilibili.detail_backoff.cooldown_seconds"
        ),
        min_length=2,
        max_length=2,
    )
    identity_window_seconds: _Positive = default_value(
        "bilibili.detail_backoff.identity_window_seconds"
    )
    identity_distinct_limit: _Positive = default_value(
        "bilibili.detail_backoff.identity_distinct_limit"
    )
    identity_pause_seconds: _Positive = default_value(
        "bilibili.detail_backoff.identity_pause_seconds"
    )
    identity_retry_seconds: _Positive = default_value(
        "bilibili.detail_backoff.identity_retry_seconds"
    )


class BiliEditQuota(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: _Positive | None = None


class BiliEditsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    concurrency: _Positive = default_value("bilibili.edits.concurrency")
    limit_per_uid: _Positive = default_value("bilibili.edits.limit_per_uid")
    uids: dict[Annotated[int, Field(gt=0)], BiliEditQuota] = Field(
        default_factory=lambda: default_value("bilibili.edits.uids")
    )
    # Omitted = follow polling.windows; an explicit [] disables scheduled review.
    windows: list[BiliEditWindow] | None = None

    @field_validator("uids", mode="before")
    @classmethod
    def validate_uid_keys(cls, raw: object) -> object:
        if isinstance(raw, dict) and any(
            re.fullmatch(r"[1-9][0-9]*", str(key)) is None for key in raw
        ):
            msg = "bilibili.edits.uids expects canonical positive numeric UID keys"
            raise ValueError(msg)
        return raw

    def limits_for(self, monitored: set[int]) -> dict[int, int]:
        return {
            uid: quota.limit or self.limit_per_uid
            for uid, quota in self.uids.items()
            if uid in monitored
        }


class BiliFollowFeedConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    enabled: bool = default_value("bilibili.follow_feed.enabled")
    verify_interval_minutes: _Positive = default_value(
        "bilibili.follow_feed.verify_interval_minutes"
    )
    max_pages: _Positive = default_value("bilibili.follow_feed.max_pages")
    comparison_start: datetime | None = None
    comparison_minutes: _Positive = default_value(
        "bilibili.follow_feed.comparison_minutes"
    )

    @model_validator(mode="after")
    def check_comparison(self) -> BiliFollowFeedConfig:
        if self.comparison_start is not None and (
            self.enabled or self.comparison_start.utcoffset() is None
        ):
            msg = "A feed comparison requires a timezone and the original polling path"
            raise ValueError(msg)
        return self


class BiliLiveSocketConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    enabled: bool = default_value("bilibili.live_socket.enabled")
    heartbeat_seconds: _Positive = default_value(
        "bilibili.live_socket.heartbeat_seconds"
    )
    reconnect_seconds: list[_Positive] = Field(
        default_factory=lambda: default_value("bilibili.live_socket.reconnect_seconds"),
        min_length=1,
    )


class BiliImageCompression(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)
    enabled: bool = Field(
        default_factory=lambda: default_value("bilibili.image_compression.enabled")
    )
    max_size_mib: int = Field(
        default_factory=lambda: default_value(
            "bilibili.image_compression.max_size_mib"
        ),
        ge=1,
        le=32,
    )
    jpeg_quality: int = Field(
        default_factory=lambda: default_value(
            "bilibili.image_compression.jpeg_quality"
        ),
        ge=1,
        le=100,
    )
    min_jpeg_quality: int = Field(
        default_factory=lambda: default_value(
            "bilibili.image_compression.min_jpeg_quality"
        ),
        ge=1,
        le=100,
    )

    @model_validator(mode="after")
    def check_quality(self) -> BiliImageCompression:
        if self.min_jpeg_quality > self.jpeg_quality:
            msg = "min_jpeg_quality exceeds jpeg_quality"
            raise ValueError(msg)
        return self


class BiliConfig(BaseModel):
    image_compression: BiliImageCompression = Field(
        default_factory=BiliImageCompression
    )
    model_config = ConfigDict(extra="forbid")

    accounts: dict[str, BiliAccountConfig] = Field(
        default_factory=lambda: default_value("bilibili.accounts"),
        validate_default=True,
    )
    detail_backoff: BiliDetailBackoffConfig = Field(
        default_factory=BiliDetailBackoffConfig
    )
    edits: BiliEditsConfig = Field(default_factory=BiliEditsConfig)
    follow_feed: BiliFollowFeedConfig = Field(default_factory=BiliFollowFeedConfig)
    live_socket: BiliLiveSocketConfig = Field(default_factory=BiliLiveSocketConfig)
    storage: BiliStorageConfig = Field(default_factory=BiliStorageConfig)
    polling: BiliPollingConfig = Field(default_factory=BiliPollingConfig)
    push: BiliPushConfig = Field(default_factory=BiliPushConfig)
    filters: BiliFilterConfig = Field(default_factory=BiliFilterConfig)
    category_subscriptions: BiliCategorySubscriptionsConfig = Field(
        default_factory=BiliCategorySubscriptionsConfig
    )
    login_notice_cooldown_seconds: float = Field(
        default=DEFAULT_BILI_LOGIN_NOTICE_COOLDOWN_SECONDS,
        ge=0,
    )

    @field_validator("accounts", mode="before")
    @classmethod
    def normalize_accounts(cls, value: object) -> object:
        parsed = json_object(value, name="bilibili.accounts")
        result: dict[str, object] = {}
        for raw_alias, raw_config in parsed.items():
            alias = normalize_account_alias(raw_alias)
            if alias:
                result[alias] = raw_config
        return result

    @model_validator(mode="after")
    def validate_account_references(self) -> BiliConfig:
        accounts = set(self.accounts)
        for index, alias in enumerate(self.push.accounts):
            _validate_account_ref(
                f"bilibili.push.accounts[{index}]",
                alias,
                accounts,
            )
        for alias in self.push.modes:
            _validate_account_ref(
                f"bilibili.push.modes.{alias}",
                alias,
                accounts,
            )
        _validate_target_account_refs(
            "bilibili.push.groups",
            self.push.groups,
            accounts,
        )
        _validate_target_account_refs(
            "bilibili.push.users",
            self.push.users,
            accounts,
        )
        for alias in self.category_subscriptions.accounts:
            _validate_account_ref(
                f"bilibili.category_subscriptions.accounts.{alias}",
                alias,
                accounts,
            )
        return self


def _validate_account_ref(
    location: str,
    alias: str,
    accounts: set[str],
) -> None:
    if alias not in accounts:
        raise ValueError(  # noqa: TRY003
            f"unknown Bilibili account alias at {location}: {alias}"
        )


def _is_valid_regex(pattern: str) -> bool:
    try:
        re.compile(pattern)
    except re.error:
        return False
    return True


def _validate_target_account_refs(
    location: str,
    targets: dict[str, BiliPushTargetConfig],
    accounts: set[str],
) -> None:
    for ref, target in targets.items():
        for index, alias in enumerate(target.accounts):
            _validate_account_ref(
                f"{location}.{ref}.accounts[{index}]",
                alias,
                accounts,
            )
        for alias in target.modes:
            _validate_account_ref(
                f"{location}.{ref}.modes.{alias}",
                alias,
                accounts,
            )
