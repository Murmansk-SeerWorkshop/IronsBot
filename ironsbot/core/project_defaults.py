# SPDX-License-Identifier: MIT
"""Shared defaults for omitted model fields, without populating model_fields_set."""

from copy import deepcopy
from functools import cache
from importlib.resources import files
from typing import Any

import tomllib


@cache
def _defaults() -> dict[str, Any]:
    resource = files("ironsbot.core").joinpath("defaults.toml")
    try:
        with resource.open("rb") as stream:
            return tomllib.load(stream)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        msg = f"Cannot load packaged IronsBot defaults.toml: {exc}"
        raise RuntimeError(msg) from exc


def project_settings_defaults() -> dict[str, Any]:
    """Return the standalone configuration, excluding repeated-entry templates."""
    return {k: deepcopy(v) for k, v in _defaults().items() if k != "templates"}


def default_value(path: str) -> Any:
    """Read one required dotted key. Mutable defaults never escape the cache."""
    value: Any = _defaults()
    for key in path.split("."):
        if not isinstance(value, dict) or key not in value:
            msg = f"Missing project default in defaults.toml: {path}"
            raise RuntimeError(msg)
        value = value[key]
    return deepcopy(value)
