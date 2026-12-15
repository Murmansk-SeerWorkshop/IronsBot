from dataclasses import replace
from unittest.mock import patch

from ironsbot.services.seer import rank_queries
from ironsbot.services.seer.peak_modes import PEAK_MODES, PeakType
from ironsbot.services.seer.peak_player_requests import PeakRankRequest
from ironsbot.services.seer.peak_requests import parse_peak_request
from ironsbot.services.seer.player_shortcut_contracts import PlayerShortcutCommand
from ironsbot.services.seer.rank_list_models import (
    GLOBAL_RANKS,
    LOCAL_RANKS,
    RankListCommand,
    RankPlayerCommand,
    RankScoreCommand,
)


def test_global_dispatch_uses_resolved_mode() -> None:
    for command in (
        RankListCommand("global", "竞技段位", 3, 4, 6),
        RankScoreCommand("竞技段位", 1900),
        RankPlayerCommand("竞技段位", 123456),
    ):
        request = PeakRankRequest(command, PeakType.MASTER)
        with patch.object(rank_queries, "parse_peak_request", return_value=request):
            resolved, mode = rank_queries._resolve_global_command(command)
        assert resolved == replace(command, rank_key="大师段位")
        assert mode is PeakType.MASTER
    other = RankPlayerCommand("皮肤图鉴", 123456)
    assert rank_queries._resolve_global_command(other) == (other, None)


def test_peak_rank_modes_preserve_command_parameters() -> None:
    for mode, facts in PEAK_MODES.items():
        key = f"{facts.name}段位"
        for command in (
            RankListCommand("global", key, 3, 4, 6),
            RankScoreCommand(key, 1900),
            RankPlayerCommand(key, 123456),
            *(
                RankListCommand("local", facts.name + suffix)
                for suffix in ("段位", "胜率", "场次")
            ),
        ):
            request = parse_peak_request(command)
            assert request and request.mode is mode and request.command is command


def test_peak_aggregates_and_unrelated_commands() -> None:
    total = parse_peak_request(RankListCommand("local", "巅峰总场次"))
    assert total and total.mode is None
    player = PlayerShortcutCommand("peak", 123456)
    request = parse_peak_request(player)
    assert request and request.command is player
    assert parse_peak_request(PlayerShortcutCommand("collection", 123456)) is None
    assert parse_peak_request(RankListCommand("global", "巅峰总场次")) is None
    assert parse_peak_request(RankListCommand("local", "未知段位")) is None


def test_rank_registry_coverage_excludes_beast_seasons() -> None:
    for key, spec in GLOBAL_RANKS.items():
        for command in (
            RankListCommand("global", key),
            RankScoreCommand(key, 1),
            RankPlayerCommand(key, 1),
        ):
            assert (parse_peak_request(command) is not None) == spec.season_limited, key
    for key, local in LOCAL_RANKS.items():
        parent = GLOBAL_RANKS.get(key)
        expected = local.season_limited and not (parent and parent.beast_metric)
        assert (
            parse_peak_request(RankListCommand("local", key)) is not None
        ) == expected, key
