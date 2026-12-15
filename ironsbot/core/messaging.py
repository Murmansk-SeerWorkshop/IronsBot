# SPDX-License-Identifier: MIT
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ModelWrapValidatorHandler,
    ValidationInfo,
    field_validator,
    model_validator,
)
from typing_extensions import Self

from ironsbot.core.commands import (
    NormalizedIntList,
    NormalizedStringList,
    NormalizedStringSet,
)
from ironsbot.core.project_defaults import default_value

DEFAULT_CLASSIFIER_PROMPT = default_value("templates.AiIntentAction.classifier_prompt")


class AiIntentAction(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    id: str = default_value("templates.AiIntentAction.id")
    enabled: bool = default_value("templates.AiIntentAction.enabled")
    feature: str = default_value("templates.AiIntentAction.feature")
    keywords: NormalizedStringList = Field(
        default_factory=lambda: default_value("templates.AiIntentAction.keywords")
    )
    intent: str = default_value("templates.AiIntentAction.intent")
    classifier_prompt: str = default_value("templates.AiIntentAction.classifier_prompt")
    action: Literal[
        "message",
        "promotion",
        "team_recommend",
        "team_resource",
        "ai_reply",
    ] = default_value("templates.AiIntentAction.action")
    message: str = default_value("templates.AiIntentAction.message")
    messages: NormalizedStringList = Field(
        default_factory=lambda: default_value("templates.AiIntentAction.messages")
    )
    promotion: str = default_value("templates.AiIntentAction.promotion")
    reply_prompt: str = default_value("templates.AiIntentAction.reply_prompt")
    team_ids: NormalizedIntList = Field(
        default_factory=lambda: default_value("templates.AiIntentAction.team_ids")
    )
    include_team_resource_notice: bool = default_value(
        "templates.AiIntentAction.include_team_resource_notice"
    )
    exclude_commands: NormalizedStringList = Field(
        default_factory=lambda: default_value(
            "templates.AiIntentAction.exclude_commands"
        )
    )

    @field_validator("feature")
    @classmethod
    def normalize_feature(cls, value: str) -> str:
        return value.strip() or default_value("templates.AiIntentAction.feature")


class PicConfig(BaseModel):
    model_config = ConfigDict(
        extra="forbid", validate_default=True, str_strip_whitespace=True
    )

    id: str
    enabled: bool = default_value("templates.PicConfig.enabled")
    backend: Literal["builtin", "cnb", "local"]
    command: str
    aliases: NormalizedStringSet = Field(
        default_factory=lambda: set(default_value("templates.PicConfig.aliases"))
    )
    mode: Literal["single", "indexed"]
    image_file: str | None = None
    image_dir: str | None = None
    image_filename_template: str | None = None
    message_template: str = default_value("templates.PicConfig.message_template")

    @model_validator(mode="after")
    def validate_image_source(self) -> Self:
        if self.mode == "single" and not self.image_file:
            raise ValueError("single 图片命令必须配置 image_file")  # noqa: TRY003
        if self.mode == "indexed" and (
            not self.image_dir or not self.image_filename_template
        ):
            raise ValueError(  # noqa: TRY003
                "indexed 图片命令必须配置 image_dir 和 image_filename_template"
            )
        return self


def default_sendpic_configs() -> list[PicConfig]:
    return [
        PicConfig.model_validate(item)
        for item in default_value("messaging.sendpic.configs")
    ]


class SendpicBehaviorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    cnb_token: str | None = Field(default=None, exclude=True, repr=False)
    cnb_repo: str | None = None
    local_root: Path = Path(default_value("messaging.sendpic.local_root"))
    configs: list[PicConfig] = Field(default_factory=default_sendpic_configs)

    @model_validator(mode="wrap")
    @classmethod
    def merge_packaged_commands(
        cls,
        value: object,
        handler: ModelWrapValidatorHandler[Self],
        info: ValidationInfo,
    ) -> Self:
        """TOML lists select commands; programmatic overlays can extend defaults."""

        if not isinstance(value, Mapping):
            return handler(value)
        raw_configs = value.get("configs")
        if raw_configs is None or not isinstance(raw_configs, list):
            return handler(value)

        defaults = {
            config.id: config.model_dump(mode="json")
            for config in default_sendpic_configs()
        }
        replace = info.context is not None and info.context.get("source") == "toml"
        configs: dict[str, object] = {} if replace else dict(defaults)
        seen_ids: set[str] = set()
        for raw_config in raw_configs:
            if not isinstance(raw_config, Mapping):
                return handler(value)
            raw_id = str(raw_config.get("id", "")).strip()
            if raw_id in seen_ids:
                raise ValueError("图片命令 ID 重复：" + raw_id)
            seen_ids.add(raw_id)
            configs[raw_id] = {**defaults.get(raw_id, {}), **raw_config}

        result = handler({**value, "configs": list(configs.values())})
        if replace:
            for item, supplied in zip(result.configs, raw_configs, strict=True):
                item.model_fields_set.intersection_update(supplied)
        return result

    @model_validator(mode="after")
    def validate_unique_ids(self) -> Self:
        seen_ids: set[str] = set()
        for config in self.configs:
            if config.id in seen_ids:
                raise ValueError("图片命令 ID 重复：" + config.id)
            seen_ids.add(config.id)
        return self
