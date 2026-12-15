# SPDX-License-Identifier: GPL-3.0-or-later
"""Read cost-mode heat from its own round, never from competitive vote pools."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ironsbot.core import time
from ironsbot.services.operations.headless_errors import (
    ClientNotInitializedError,
    DisconnectedError,
    NotLoggedInError,
    SocketRecvError,
)
from ironsbot.services.seer.data import (
    DataPublicationChangedError,
    DataUnavailableError,
    PublishedDataIncompleteError,
)
from ironsbot.services.seer.peak import (
    MasterVoteStatus,
    PeakQueryResult,
    PeakVoteItemSnapshot,
    PeakVotePoolInput,
    normalize_peak_vote_time,
    render_vote_result,
)
from ironsbot.services.seer.peak_modes import PeakType

if TYPE_CHECKING:
    from collections.abc import Callable

    from ironsbot.services.seer.peak import (
        MasterVoteRound,
        MasterVoteSource,
        PeakGame,
        PeakRenderSession,
        PeakRepository,
        ProgressReporter,
    )

logger = logging.getLogger(__name__)
_CLOSED = PeakQueryResult(message="当前没有进行中的大师模式票选。")
_INVALID = PeakQueryResult(message="大师模式票选配置异常，请稍后再试。", failed=True)
_FAILED = PeakQueryResult(message="大师模式票选热度查询失败，请稍后再试。", failed=True)


def _active(current: MasterVoteRound) -> bool:
    start = normalize_peak_vote_time(current.start_time)
    end = normalize_peak_vote_time(current.end_time)
    return start <= time.now(tz=time.TZ_CN) < end


async def fetch_master_vote(
    current: MasterVoteRound,
    get_game: Callable[[], tuple[PeakGame | None, str]],
    require_current: Callable[[], None],
) -> PeakQueryResult | tuple[PeakVotePoolInput, ...]:
    groups = ((1, "上调", current.increase), (2, "下调", current.decrease))
    start = normalize_peak_vote_time(current.start_time)
    end = normalize_peak_vote_time(current.end_time)
    if (
        current.subkey <= 0
        or start >= end
        or any(
            not pets or len({pet.id for pet in pets if pet.id > 0}) != len(pets)
            for _, _, pets in groups
        )
    ):
        return _INVALID
    require_current()
    if not _active(current):
        return _CLOSED
    game, error = get_game()
    if game is None:
        return PeakQueryResult(message=error, failed=True)
    period = f"{start:%Y-%m-%d %H:%M} - {end:%Y-%m-%d %H:%M}"
    pools: list[PeakVotePoolInput] = []
    for kind, title, pets in groups:
        by_id = {pet.id: pet for pet in pets}
        rank = await game.get_cost_mode_vote(kind, current.subkey, len(pets))
        require_current()
        if not _active(current):
            return _CLOSED
        if len({row.id for row in rank}) != len(rank) or any(
            row.id not in by_id or row.score < 0 for row in rank
        ):
            return _FAILED
        pools.append(
            PeakVotePoolInput(
                title=title,
                period=period,
                items=tuple(
                    PeakVoteItemSnapshot(row.id, by_id[row.id].name, row.score)
                    for row in rank
                ),
                pets=pets,
                mode=PeakType.MASTER,
                round_id=current.subkey,
            )
        )
    return tuple(pools)


def _resolve_master_vote(
    source: MasterVoteSource, repository: PeakRepository
) -> MasterVoteRound | PeakQueryResult:
    try:
        current = source(repository)
    except PublishedDataIncompleteError:
        logger.warning("invalid published master vote configuration", exc_info=True)
        return _INVALID
    except DataUnavailableError:
        return PeakQueryResult(message="大师模式票选配置读取失败。", failed=True)
    if current is None or current is MasterVoteStatus.UNPUBLISHED:
        return PeakQueryResult(message="大师模式票选配置尚未发布。", failed=True)
    if current is MasterVoteStatus.INACTIVE:
        return _CLOSED
    return current


async def query_master_vote(
    rendering: PeakRenderSession,
    source: MasterVoteSource,
    get_game: Callable[[], tuple[PeakGame | None, str]],
    progress: ProgressReporter,
) -> PeakQueryResult:
    repository = rendering.repository
    try:
        current = _resolve_master_vote(source, repository)
        if isinstance(current, PeakQueryResult):
            return current
        pools = await fetch_master_vote(current, get_game, repository.require_current)
        if isinstance(pools, PeakQueryResult):
            return pools
        await progress("正在生成图片...")
        repository.require_current()
        if not _active(current):
            return _CLOSED
        result = await render_vote_result(
            rendering.vote, pools, time.now(tz=time.TZ_CN).strftime("%Y-%m-%d %H:%M")
        )
        repository.require_current()
        return result if _active(current) else _CLOSED
    except DataPublicationChangedError:
        return PeakQueryResult(
            message="大师模式票选配置已更新，请重新查询。", failed=True
        )
    except (
        ClientNotInitializedError,
        DisconnectedError,
        NotLoggedInError,
        ConnectionError,
        SocketRecvError,
    ):
        return _FAILED
