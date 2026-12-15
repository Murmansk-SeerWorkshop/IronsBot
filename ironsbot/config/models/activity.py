# SPDX-License-Identifier: MIT
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ironsbot.core.commands import positive_int_list
from ironsbot.core.project_defaults import default_value

DEFAULT_ACTIVITY_MESSAGE = default_value("activity.message")
DEFAULT_ACTIVITY_NOTICE_TIMEOUT_SECONDS = default_value(
    "activity.notice_timeout_seconds"
)


class ActivityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    enabled: bool = default_value("activity.enabled")
    lead_hours: list[int] = Field(
        default_factory=lambda: default_value("activity.lead_hours")
    )
    grace_minutes: int = Field(default=default_value("activity.grace_minutes"), ge=1)
    only_shown: bool = default_value("activity.only_shown")
    message: str = default_value("activity.message")
    notice_timeout_seconds: float = Field(
        default=default_value("activity.notice_timeout_seconds"),
        gt=0,
    )

    @field_validator("lead_hours", mode="before")
    @classmethod
    def coerce_int_list(cls, value: object) -> object:
        return positive_int_list(value)
