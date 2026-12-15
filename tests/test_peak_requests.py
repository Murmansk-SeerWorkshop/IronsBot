import pytest

from ironsbot.services.seer.data_query_commands import PEAK_ENVIRONMENT_CHANGES_COMMANDS
from ironsbot.services.seer.peak_modes import PEAK_TYPE_NAME_MAP, PeakType
from ironsbot.services.seer.peak_requests import (
    PEAK_QUERY_COMMANDS,
    PEAK_RANK_COMMANDS,
    ItemRankRequest,
    PeakEnvironmentChanges,
    PetRankRequest,
    PoolRequest,
    VoteDirectory,
    VoteRequest,
    parse_peak_request,
)


def test_aliases() -> None:
    for text in ("投票", "巅峰投票"):
        assert parse_peak_request(text) == VoteDirectory()
    for text in (
        "巅峰票选",
        "巅峰池票选",
        "竞技池票选",
        "限制池票选",
        "竞技投票",
        "竞技票选",
    ):
        assert parse_peak_request(text) == VoteRequest(PeakType.STANDARD)
    for text in ("大师票选", "大师投票"):
        assert parse_peak_request(text) == VoteRequest(PeakType.MASTER)
    assert parse_peak_request("限制池") == PoolRequest(PeakType.STANDARD)
    assert parse_peak_request("专家禁用池") == PoolRequest(PeakType.EXPERT)
    assert parse_peak_request("本周大师池") == PoolRequest(PeakType.MASTER)
    assert not set(PEAK_QUERY_COMMANDS).intersection(PEAK_RANK_COMMANDS)


@pytest.mark.parametrize("mode", list(PeakType))
def test_rank(mode: PeakType) -> None:
    name = PEAK_TYPE_NAME_MAP[mode]
    assert parse_peak_request(f"{name}套装榜") == ItemRankRequest(mode, "套装")
    assert parse_peak_request(f"{name}称号榜") == ItemRankRequest(mode, "称号")
    assert parse_peak_request(f"{name}精灵月榜") == PetRankRequest(mode, monthly=True)
    assert parse_peak_request(f"{name}精灵总榜") == PetRankRequest(mode, monthly=False)


@pytest.mark.parametrize(
    "text",
    ["专家投票", "狂野池", "投票说明", "巅峰 竞技 投票", "巅峰变化说明", "本周更新"],
)
def test_other_routes(text: str) -> None:
    assert parse_peak_request(text) is None


@pytest.mark.parametrize("text", PEAK_ENVIRONMENT_CHANGES_COMMANDS)
def test_weekly_aggregate_keeps_weekly_owner(text: str) -> None:
    assert parse_peak_request(text) == PeakEnvironmentChanges()
    assert text not in PEAK_QUERY_COMMANDS
    assert text not in PEAK_RANK_COMMANDS
