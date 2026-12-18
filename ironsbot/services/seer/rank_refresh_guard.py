# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from ironsbot.services.operations.headless import HeadlessGame, HeadlessService


class RankRefreshPausedError(RuntimeError):
    """Maintenance started while a background request was queued."""


def background_game(headless: HeadlessService) -> Callable[[], HeadlessGame]:
    def acquire() -> HeadlessGame:
        if headless.maintenance_active():
            raise RankRefreshPausedError
        return headless.get_game()

    return acquire
