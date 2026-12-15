# SPDX-License-Identifier: MIT
from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from typing_extensions import Self

from ironsbot.core.project_defaults import default_value
from ironsbot.core.time import (
    normalized_daily_time_csv_with_seconds,
    normalized_daily_times_with_seconds,
)

if TYPE_CHECKING:
    from pydantic import ValidatorFunctionWrapHandler

INVALID_RESTART_TIME_ERROR = (
    "operations.restart.times must contain daily HH:MM:SS times, "
    'for example "04:30:00,16:10:05" or ["04:30:00","16:10:05"]'
)
INVALID_RECONNECT_TIME_ERROR = (
    "operations.headless_notice.reconnect_check_times must contain "
    "daily HH:MM:SS times, "
    'for example "00:05:00" or ["00:05:00"]'
)
WorkflowInputValue = str | int | float | bool


class RemoteBuildStepConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    name: str = default_value("templates.RemoteBuildStepConfig.name")
    repository: str = default_value("templates.RemoteBuildStepConfig.repository")
    workflow_id: str = default_value("templates.RemoteBuildStepConfig.workflow_id")
    ref: str = default_value("templates.RemoteBuildStepConfig.ref")
    timeout_seconds: float = Field(
        default=default_value("templates.RemoteBuildStepConfig.timeout_seconds"), gt=0
    )
    poll_interval_seconds: float = Field(
        default=default_value("templates.RemoteBuildStepConfig.poll_interval_seconds"),
        gt=0,
    )
    reuse_existing_run: bool = default_value(
        "templates.RemoteBuildStepConfig.reuse_existing_run"
    )
    reuse_existing_run_max_age_seconds: float = Field(
        default=default_value(
            "templates.RemoteBuildStepConfig.reuse_existing_run_max_age_seconds"
        ),
        gt=0,
    )
    inputs: dict[str, WorkflowInputValue] = Field(
        default_factory=lambda: default_value("templates.RemoteBuildStepConfig.inputs")
    )
    force_inputs: dict[str, WorkflowInputValue] = Field(
        default_factory=lambda: default_value(
            "templates.RemoteBuildStepConfig.force_inputs"
        )
    )

    @property
    def display_name(self) -> str:
        if self.name:
            return self.name
        if self.repository and self.workflow_id:
            return f"{self.repository}/{self.workflow_id}"
        return "unnamed workflow"


class RemoteBuildConfig(RemoteBuildStepConfig):
    enabled: bool = default_value("templates.RemoteBuildConfig.enabled")
    downstream_publication_pending: bool = default_value(
        "templates.RemoteBuildConfig.downstream_publication_pending"
    )
    steps: list[RemoteBuildStepConfig] = Field(
        default_factory=lambda: default_value("templates.RemoteBuildConfig.steps")
    )

    def build_steps(self) -> list[RemoteBuildStepConfig]:
        if self.steps:
            return list(self.steps)
        if not self.repository and not self.workflow_id:
            return []
        return [
            RemoteBuildStepConfig(
                name=self.name,
                repository=self.repository,
                workflow_id=self.workflow_id,
                ref=self.ref,
                timeout_seconds=self.timeout_seconds,
                poll_interval_seconds=self.poll_interval_seconds,
                reuse_existing_run=self.reuse_existing_run,
                reuse_existing_run_max_age_seconds=(
                    self.reuse_existing_run_max_age_seconds
                ),
                inputs=dict(self.inputs),
                force_inputs=dict(self.force_inputs),
            )
        ]


class DataSourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    url: str
    fingerprint_url: str = default_value("templates.DataSourceConfig.fingerprint_url")
    interval_minutes: int = Field(
        default=default_value("templates.DataSourceConfig.interval_minutes"), gt=0
    )
    interval_second: int = Field(
        default=default_value("templates.DataSourceConfig.interval_second"), ge=0, le=59
    )
    local_path: str
    remote_build: RemoteBuildConfig = Field(default_factory=RemoteBuildConfig)


class DataSyncConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    github_token: str = Field(default="", exclude=True, repr=False)
    on_startup: bool = default_value("operations.data_sync.on_startup")
    startup_trigger_remote_build: bool = default_value(
        "operations.data_sync.startup_trigger_remote_build"
    )
    interval_enabled: bool = default_value("operations.data_sync.interval_enabled")
    sources: dict[str, DataSourceConfig] = Field(
        default_factory=lambda: default_value("operations.data_sync.sources")
    )

    @field_validator("sources", mode="wrap")
    @classmethod
    def inherit_selected_sources(
        cls, value: object, handler: ValidatorFunctionWrapHandler
    ) -> dict[str, DataSourceConfig]:
        """Select only supplied sources, inheriting missing fields by source name."""
        if not isinstance(value, Mapping):
            return handler(value)
        defaults = default_value("operations.data_sync.sources")
        selected = {
            name: {**defaults[name], **item}
            if name in defaults and isinstance(item, Mapping)
            else item
            for name, item in value.items()
        }
        sources: dict[str, DataSourceConfig] = handler(selected)
        for name, item in value.items():
            if name in defaults and isinstance(item, Mapping):
                sources[name].model_fields_set.intersection_update(item)
        return sources


class StartupConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    enabled: bool = default_value("operations.startup_notice.enabled")
    message: str = default_value("operations.startup_notice.message")
    delay: float = Field(default=default_value("operations.startup_notice.delay"), ge=0)


class ClockCheckConfig(BaseModel):
    """Read-only startup diagnostic for noticeable host clock drift."""

    model_config = ConfigDict(extra="forbid", validate_default=True)

    enabled: bool = default_value("operations.clock_check.enabled")
    warning_threshold_seconds: float = Field(
        default=default_value("operations.clock_check.warning_threshold_seconds"), ge=0
    )
    timeout_seconds: float = Field(
        default=default_value("operations.clock_check.timeout_seconds"), gt=0
    )


class DockerUpdateConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    check_on_startup: bool = default_value("operations.docker_update.check_on_startup")
    image: str = default_value("operations.docker_update.image")
    container_name: str = default_value("operations.docker_update.container_name")
    docker_socket_path: str = default_value(
        "operations.docker_update.docker_socket_path"
    )
    watchtower_image: str = default_value("operations.docker_update.watchtower_image")
    watchtower_docker_api_version: str = default_value(
        "operations.docker_update.watchtower_docker_api_version"
    )
    timeout_seconds: float = Field(
        default=default_value("operations.docker_update.timeout_seconds"), gt=0
    )
    handoff_timeout_seconds: float = Field(
        default=default_value("operations.docker_update.handoff_timeout_seconds"), gt=0
    )
    fallback_to_current_image_on_handoff_failure: bool = default_value(
        "operations.docker_update.fallback_to_current_image_on_handoff_failure"
    )
    # Absence permits anonymous pulls. Explicit environment overrides must be nonempty.
    registry_username: str = Field(
        default="", validate_default=False, exclude=True, repr=False
    )
    registry_token: str = Field(
        default="", validate_default=False, exclude=True, repr=False
    )

    @field_validator(
        "image",
        "container_name",
        "docker_socket_path",
        "watchtower_image",
        "watchtower_docker_api_version",
        "registry_username",
        "registry_token",
    )
    @classmethod
    def normalize_required_strings(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            msg = "operations.docker_update string fields must not be empty"
            raise ValueError(msg)
        return normalized


class PrivateExtensionsConfig(BaseModel):
    """Optional private extension package installed before the app boots."""

    model_config = ConfigDict(extra="forbid", validate_default=True)

    enabled: bool = default_value("operations.private_extensions.enabled")
    image: str = default_value("operations.private_extensions.image")
    archive_path: str = default_value("operations.private_extensions.archive_path")
    data_path: str = default_value("operations.private_extensions.data_path")
    timeout_seconds: float = Field(
        default=default_value("operations.private_extensions.timeout_seconds"), gt=0
    )
    settings: dict[str, dict[str, Any]] = Field(
        default_factory=lambda: default_value("operations.private_extensions.settings")
    )

    @field_validator("image", "archive_path", "data_path")
    @classmethod
    def normalize_required_strings(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            msg = "operations.private_extensions string fields must not be empty"
            raise ValueError(msg)
        return normalized


class RestartConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    enabled: bool = default_value("operations.restart.enabled")
    times: str = default_value("operations.restart.times")
    grace_seconds: float = Field(
        default=default_value("operations.restart.grace_seconds"), ge=0
    )
    signal_parent: bool = default_value("operations.restart.signal_parent")

    @field_validator("times", mode="before")
    @classmethod
    def normalize_restart_times(cls, value: object) -> str:
        return normalized_daily_time_csv_with_seconds(
            value,
            error_message=INVALID_RESTART_TIME_ERROR,
        )

    @model_validator(mode="after")
    def validate_restart_times(self) -> Self:
        if self.enabled and not self.parsed_restart_times:
            raise ValueError(INVALID_RESTART_TIME_ERROR)
        return self

    @property
    def parsed_restart_times(self) -> list[str]:
        return normalized_daily_times_with_seconds(
            self.times,
            error_message=INVALID_RESTART_TIME_ERROR,
        )


class HeadlessNoticeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    login_notice: bool = default_value("operations.headless_notice.login_notice")
    login_notice_message: str = default_value(
        "operations.headless_notice.login_notice_message"
    )
    state_notice: bool = default_value("operations.headless_notice.state_notice")
    state_offline_message: str = default_value(
        "operations.headless_notice.state_offline_message"
    )
    state_online_message: str = default_value(
        "operations.headless_notice.state_online_message"
    )
    reconnect_check_times: str = default_value(
        "operations.headless_notice.reconnect_check_times"
    )

    @field_validator("reconnect_check_times", mode="before")
    @classmethod
    def normalize_reconnect_times(cls, value: object) -> str:
        return normalized_daily_time_csv_with_seconds(
            value,
            error_message=INVALID_RECONNECT_TIME_ERROR,
        )

    @property
    def parsed_reconnect_check_times(self) -> list[str]:
        return normalized_daily_times_with_seconds(
            self.reconnect_check_times,
            error_message=INVALID_RECONNECT_TIME_ERROR,
        )


class HeadlessConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    accounts: list[str | int] = Field(
        default_factory=lambda: default_value("operations.headless.accounts")
    )
    login_server_addr: str = default_value("operations.headless.login_server_addr")
    heartbeat_interval: float = default_value("operations.headless.heartbeat_interval")
    request_timeout_seconds: float = Field(
        default=default_value("operations.headless.request_timeout_seconds"), gt=0
    )
    reconnect_retries: int = default_value("operations.headless.reconnect_retries")
    reconnect_delay: float = default_value("operations.headless.reconnect_delay")
    reconnect_delay_max: float = default_value(
        "operations.headless.reconnect_delay_max"
    )


class OperationsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    data_sync: DataSyncConfig = Field(default_factory=DataSyncConfig)
    headless: HeadlessConfig = Field(default_factory=HeadlessConfig)
    headless_notice: HeadlessNoticeConfig = Field(default_factory=HeadlessNoticeConfig)
    startup_notice: StartupConfig = Field(default_factory=StartupConfig)
    clock_check: ClockCheckConfig = Field(default_factory=ClockCheckConfig)
    docker_update: DockerUpdateConfig = Field(default_factory=DockerUpdateConfig)
    private_extensions: PrivateExtensionsConfig = Field(
        default_factory=PrivateExtensionsConfig
    )
    restart: RestartConfig = Field(default_factory=RestartConfig)
