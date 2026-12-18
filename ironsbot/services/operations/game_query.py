# SPDX-License-Identifier: GPL-3.0-or-later
"""Maintenance is a reason for failed game IO, never a gate on live queries."""

from ironsbot.services.operations.headless_errors import (
    ClientNotInitializedError,
    DisconnectedError,
    NotLoggedInError,
)

GAME_UNAVAILABLE = (
    ClientNotInitializedError,
    NotLoggedInError,
    DisconnectedError,
    ConnectionError,
    TimeoutError,
)
MAINTENANCE = "游戏维护中，暂无可用缓存，请稍后再试。"


def maintenance_active(headless: object) -> bool:
    signal = getattr(headless, "maintenance_active", None)
    return callable(signal) and signal() is True
