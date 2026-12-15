# SPDX-License-Identifier: MIT
from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from ironsbot.core.project_defaults import default_value


class PetConfigConfig(BaseModel):
    """Configuration for locally maintained pet build images."""

    model_config = ConfigDict(extra="forbid", validate_default=True)

    enabled: bool = default_value("pet_config.enabled")
    image_dir: Path = Path(default_value("pet_config.image_dir"))
    route_priority: (
        tuple[Literal["image"], Literal["notice"]]
        | tuple[Literal["notice"], Literal["image"]]
    ) = tuple(default_value("pet_config.route_priority"))
    deny_message: str = default_value("pet_config.deny_message")
