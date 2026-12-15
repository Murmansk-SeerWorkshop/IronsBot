# SPDX-License-Identifier: GPL-3.0-or-later
from unittest.mock import AsyncMock, Mock

import pytest

from ironsbot.integrations.headless_seer.command_id import COMMAND_ID
from ironsbot.integrations.headless_seer.game import SeerGame
from ironsbot.integrations.headless_seer.packets.peak import (
    DailyRankInfo,
    DailyRankList,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "count", "key", "end"),
    [(1, 16, 264, 15), (2, 15, 265, 14), (1, 2, 264, 9)],
)
async def test_cost_vote_request(kind: int, count: int, key: int, end: int) -> None:
    game = Mock(spec=SeerGame)
    row = DailyRankInfo(id=3056, nick="", score=321)
    send = AsyncMock(return_value=(None, DailyRankList(count=1, rank_list=[row])))
    game.send_and_wait = send
    result = await SeerGame.get_cost_mode_vote(game, kind, 20261106, count)
    assert send.await_args is not None
    command, params = send.await_args.args
    assert command == COMMAND_ID.GET_DAILY_RANK_INFO
    assert (params.key, params.sub_key, params.start, params.end) == (
        key,
        20261106,
        0,
        end,
    )
    assert [(item.id, item.score) for item in result] == [(3056, 321)]


@pytest.mark.asyncio
async def test_cost_vote_no_fallback() -> None:
    game = Mock(spec=SeerGame)
    send = AsyncMock(return_value=(None, DailyRankList(count=0, rank_list=[])))
    game.send_and_wait = send
    for args in [(3, 1, 1), (1, 0, 1), (2, 1, -1)]:
        with pytest.raises(ValueError):
            await SeerGame.get_cost_mode_vote(game, *args)
    send.assert_not_awaited()
    assert await SeerGame.get_cost_mode_vote(game, 2, 20261106, 15) == []
    send.reset_mock()
    send.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await SeerGame.get_cost_mode_vote(game, 2, 20261106, 15)
    send.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "count", "key", "end"), [(1, 10, 264, 9), (2, 12, 265, 11)]
)
async def test_december_config_parameters_only(
    kind: int, count: int, key: int, end: int
) -> None:
    """Stop at serialization inputs: the frozen round has no live response."""
    game = Mock(spec=SeerGame)
    send = AsyncMock(side_effect=TimeoutError)
    game.send_and_wait = send
    with pytest.raises(TimeoutError):
        await SeerGame.get_cost_mode_vote(game, kind, 20261204, count)
    send.assert_awaited_once()
    assert send.await_args is not None
    command, params = send.await_args.args
    assert command == COMMAND_ID.GET_DAILY_RANK_INFO
    assert (params.key, params.sub_key, params.start, params.end) == (
        key,
        20261204,
        0,
        end,
    )
