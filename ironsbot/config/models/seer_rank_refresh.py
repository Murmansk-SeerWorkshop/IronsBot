# SPDX-License-Identifier: MIT
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ironsbot.core.commands import NormalizedStringList  # noqa: TC001 - Pydantic
from ironsbot.core.project_defaults import default_value
from ironsbot.core.time import (
    normalize_daily_time_with_seconds,
    split_daily_time_values,
)

RANK_PAGE_REFRESH_TIME_ERROR = (
    "seer.rank.page_refresh.times must contain daily HH:MM:SS times"
)
RANK_PAGE_REFRESH_INTERVAL_OFFSET_ERROR = (
    "seer.rank.page_refresh.interval_offset_minutes must be smaller than "
    "interval_minutes"
)
RANK_PAGE_REFRESH_PAGES_PER_RUN_MIN_ERROR = (
    "seer.rank.page_refresh.pages_per_run_min must not be greater than pages_per_run"
)
RANK_PAGE_REFRESH_ACTIVE_TIME_ERROR = (
    "seer.rank.page_refresh active_start/active_end must be HH:MM:SS times"
)
RANK_PAGE_REFRESH_ACTIVE_PAIR_ERROR = (
    "seer.rank.page_refresh.active_start and active_end must be configured together"
)


def normalize_int_mapping(value: object) -> object:
    if value is None:
        return {}
    if not isinstance(value, dict):
        return value
    return {str(key).strip(): int(number) for key, number in value.items()}


class RankPageRefreshConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    enabled: bool = default_value("seer.rank.page_refresh.enabled")
    target_limit: int = Field(
        default=default_value("seer.rank.page_refresh.target_limit"), ge=1
    )
    target_limits: dict[str, int] = Field(
        default_factory=lambda: default_value("seer.rank.page_refresh.target_limits")
    )
    score_cutoffs: dict[str, int] = Field(
        default_factory=lambda: default_value("seer.rank.page_refresh.score_cutoffs"),
    )
    stale_age_weight: float = Field(
        default=default_value("seer.rank.page_refresh.stale_age_weight"), ge=0
    )
    stale_age_max_multiplier: float = Field(
        default=default_value("seer.rank.page_refresh.stale_age_max_multiplier"), ge=1
    )
    page_size: int = Field(
        default=default_value("seer.rank.page_refresh.page_size"), ge=1
    )
    pages_per_run: int = Field(
        default=default_value("seer.rank.page_refresh.pages_per_run"), ge=1
    )
    pages_per_run_min: int = Field(
        default=default_value("seer.rank.page_refresh.pages_per_run_min"), ge=0
    )
    interval_minutes: int = Field(
        default=default_value("seer.rank.page_refresh.interval_minutes"), ge=0, le=59
    )
    interval_offset_minutes: int = Field(
        default=default_value("seer.rank.page_refresh.interval_offset_minutes"),
        ge=0,
        le=59,
    )
    interval_offset_seconds: int = Field(
        default=default_value("seer.rank.page_refresh.interval_offset_seconds"),
        ge=0,
        le=59,
    )
    schedule_jitter_seconds: int = Field(
        default=default_value("seer.rank.page_refresh.schedule_jitter_seconds"), ge=0
    )
    request_interval_seconds: float = Field(
        default=default_value("seer.rank.page_refresh.request_interval_seconds"), ge=0
    )
    request_jitter_seconds: float = Field(
        default=default_value("seer.rank.page_refresh.request_jitter_seconds"), ge=0
    )
    active_start: str = default_value("seer.rank.page_refresh.active_start")
    active_end: str = default_value("seer.rank.page_refresh.active_end")
    times: list[str] = Field(
        default_factory=lambda: default_value("seer.rank.page_refresh.times")
    )
    rank_keys: NormalizedStringList = Field(
        default_factory=lambda: default_value("seer.rank.page_refresh.rank_keys")
    )
    refresh_stale_after_hours: int = Field(
        default=default_value("seer.rank.page_refresh.refresh_stale_after_hours"), ge=0
    )

    @field_validator("times", mode="before")
    @classmethod
    def normalize_times(cls, value: object) -> object:
        return [
            normalize_daily_time_with_seconds(
                item,
                error_message=RANK_PAGE_REFRESH_TIME_ERROR,
            )
            for item in split_daily_time_values(
                value,
                error_message=RANK_PAGE_REFRESH_TIME_ERROR,
            )
        ]

    @field_validator("active_start", "active_end", mode="before")
    @classmethod
    def normalize_active_time(cls, value: object) -> str:
        if value is None:
            return ""
        text = str(value).strip()
        if not text:
            return ""
        return normalize_daily_time_with_seconds(
            text,
            error_message=RANK_PAGE_REFRESH_ACTIVE_TIME_ERROR,
        )

    @field_validator("target_limits", mode="before")
    @classmethod
    def normalize_target_limits(cls, value: object) -> object:
        return normalize_int_mapping(value)

    @field_validator("target_limits")
    @classmethod
    def validate_target_limits(cls, value: dict[str, int]) -> dict[str, int]:
        return {key: limit for key, limit in value.items() if key and limit >= 1}

    @field_validator("score_cutoffs", mode="before")
    @classmethod
    def normalize_score_cutoffs(cls, value: object) -> object:
        return normalize_int_mapping(value)

    @field_validator("score_cutoffs")
    @classmethod
    def validate_score_cutoffs(cls, value: dict[str, int]) -> dict[str, int]:
        return {key: score for key, score in value.items() if key and score >= 1}

    @model_validator(mode="after")
    def validate_interval_offset(self) -> RankPageRefreshConfig:
        if (
            self.interval_minutes > 0
            and self.interval_offset_minutes >= self.interval_minutes
        ):
            raise ValueError(RANK_PAGE_REFRESH_INTERVAL_OFFSET_ERROR)
        if self.pages_per_run_min > self.pages_per_run:
            raise ValueError(RANK_PAGE_REFRESH_PAGES_PER_RUN_MIN_ERROR)
        if bool(self.active_start) != bool(self.active_end):
            raise ValueError(RANK_PAGE_REFRESH_ACTIVE_PAIR_ERROR)
        return self
