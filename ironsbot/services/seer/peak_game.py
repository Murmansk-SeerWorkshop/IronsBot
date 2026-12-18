# SPDX-License-Identifier: GPL-3.0-or-later
"""Live game interface and connection errors for peak queries."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, cast

from ironsbot.services.operations.game_query import (
    GAME_UNAVAILABLE,
    MAINTENANCE,
    maintenance_active,
)
from ironsbot.services.operations.headless_errors import (
    ClientNotInitializedError,
    NotLoggedInError,
)

if TYPE_CHECKING:
    from ironsbot.services.operations.headless import HeadlessService
    from ironsbot.services.seer.peak_modes import PeakType
    from ironsbot.services.seer.rank_models import RankEntry


@dataclass(slots=True)
class PeakItemData:
    id: int
    count: int
    win: int
    ban_count: int | None = None

    @property
    def win_rate(self) -> float:
        if self.count == 0:
            return 0
        return round(self.win / self.count * 100, 2)


class PeakGame(Protocol):
    async def get_cost_mode_vote(
        self, adjust_type: int, sub_key: int, pet_count: int
    ) -> list[RankEntry]: ...

    async def get_limit_pool_vote(self, sub_key: int) -> list[RankEntry]: ...

    async def get_semi_limit_pool_vote(self, sub_key: int) -> list[RankEntry]: ...

    async def get_peak_suit_rank(
        self,
        sub_key: int,
        peak_type: PeakType,
    ) -> list[PeakItemData]: ...

    async def get_peak_title_rank(
        self,
        sub_key: int,
        peak_type: PeakType,
    ) -> list[PeakItemData]: ...

    async def get_peak_pet_rank(
        self,
        sub_key: int,
        peak_type: PeakType,
    ) -> tuple[list[PeakItemData], list[RankEntry]]: ...


def peak_game(headless: HeadlessService) -> tuple[PeakGame | None, str]:
    try:
        return cast("PeakGame", headless.get_game()), ""
    except GAME_UNAVAILABLE as error:
        if maintenance_active(headless):
            return None, MAINTENANCE
        if isinstance(error, ClientNotInitializedError):
            return None, "❌ 无头客户端尚未初始化，无法使用此命令"
        if isinstance(error, NotLoggedInError):
            return None, "❌ 无头客户端尚未登录，无法使用此命令"
        return None, "❌ 无头客户端连接已断开，正在尝试重连，请稍后再试"
