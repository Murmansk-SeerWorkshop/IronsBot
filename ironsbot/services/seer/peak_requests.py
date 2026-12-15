"""Exact peak command aliases shared by both platform adapters."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, overload

from ironsbot.services.seer.data_query_commands import PEAK_ENVIRONMENT_CHANGES_COMMANDS
from ironsbot.services.seer.peak_modes import PEAK_TYPE_NAME_MAP, PeakType

if TYPE_CHECKING:
    from ironsbot.services.seer.peak_player_requests import (
        PeakPlayerRequest,
        PeakRankRequest,
        RankCommand,
    )
    from ironsbot.services.seer.player_shortcut_contracts import PlayerShortcutCommand


@dataclass(frozen=True, slots=True)
class VoteDirectory:
    """Link-only operation without a game mode."""


@dataclass(frozen=True, slots=True)
class VoteRequest:
    mode: PeakType


@dataclass(frozen=True, slots=True)
class PoolRequest:
    mode: PeakType


@dataclass(frozen=True, slots=True)
class ItemRankRequest:
    mode: PeakType
    kind: Literal["套装", "称号"]


@dataclass(frozen=True, slots=True)
class PetRankRequest:
    mode: PeakType
    monthly: bool


@dataclass(frozen=True, slots=True)
class PeakEnvironmentChanges:
    """Weekly aggregate across pools, owned by the weekly menu."""


PeakRequest = (
    VoteDirectory
    | VoteRequest
    | PoolRequest
    | ItemRankRequest
    | PetRankRequest
    | PeakEnvironmentChanges
)

PEAK_POOL_COMMANDS = ("竞技池", "竞技池变化", "巅峰竞技池", "竞技精灵池", "限制池")
PEAK_EXPERT_POOL_COMMANDS = ("专家池", "专家池变化", "巅峰专家池", "专家禁用池")
PEAK_MASTER_POOL_COMMANDS = (
    "大师池",
    "大师池变化",
    "巅峰大师池",
    "大师精灵池",
    "新增大师池",
    "每周大师池",
    "本周大师池",
    "更新大师池",
)
PEAK_VOTE_DIRECTORY_COMMANDS = ("巅峰投票", "投票")
PEAK_STANDARD_VOTE_COMMANDS = (
    "竞技投票",
    "竞技票选",
    "巅峰票选",
    "巅峰池票选",
    "竞技池票选",
    "限制池票选",
)
PEAK_MASTER_VOTE_COMMANDS = ("大师投票", "大师票选")
PEAK_VOTE_COMMANDS = (
    *PEAK_VOTE_DIRECTORY_COMMANDS,
    *PEAK_STANDARD_VOTE_COMMANDS,
    *PEAK_MASTER_VOTE_COMMANDS,
)

_QUERIES: dict[str, PeakRequest] = {
    **dict.fromkeys(PEAK_POOL_COMMANDS, PoolRequest(PeakType.STANDARD)),
    **dict.fromkeys(PEAK_EXPERT_POOL_COMMANDS, PoolRequest(PeakType.EXPERT)),
    **dict.fromkeys(PEAK_MASTER_POOL_COMMANDS, PoolRequest(PeakType.MASTER)),
    **dict.fromkeys(PEAK_VOTE_DIRECTORY_COMMANDS, VoteDirectory()),
    **dict.fromkeys(PEAK_STANDARD_VOTE_COMMANDS, VoteRequest(PeakType.STANDARD)),
    **dict.fromkeys(PEAK_MASTER_VOTE_COMMANDS, VoteRequest(PeakType.MASTER)),
}
_SUITS = {
    f"{name}套装榜": ItemRankRequest(mode, "套装")
    for mode, name in PEAK_TYPE_NAME_MAP.items()
}
_TITLES = {
    f"{name}称号榜": ItemRankRequest(mode, "称号")
    for mode, name in PEAK_TYPE_NAME_MAP.items()
}
_PETS = {
    f"{name}精灵{period}榜": PetRankRequest(mode, monthly=period == "月")
    for period in ("月", "总")
    for mode, name in PEAK_TYPE_NAME_MAP.items()
}
PEAK_SUIT_RANK_COMMANDS = tuple(_SUITS)
PEAK_TITLE_RANK_COMMANDS = tuple(_TITLES)
PEAK_PET_RANK_COMMANDS = tuple(_PETS)
PEAK_QUERY_COMMANDS = tuple(_QUERIES)
PEAK_RANK_COMMANDS = (*_SUITS, *_TITLES, *_PETS)
_REQUESTS: dict[str, PeakRequest] = {
    **_QUERIES,
    **_SUITS,
    **_TITLES,
    **_PETS,
    **dict.fromkeys(PEAK_ENVIRONMENT_CHANGES_COMMANDS, PeakEnvironmentChanges()),
}


@overload
def parse_peak_request(text: str) -> PeakRequest | None: ...


@overload
def parse_peak_request(text: RankCommand) -> PeakRankRequest | None: ...


@overload
def parse_peak_request(text: PlayerShortcutCommand) -> PeakPlayerRequest | None: ...


def parse_peak_request(
    text: str | RankCommand | PlayerShortcutCommand,
) -> PeakRequest | PeakRankRequest | PeakPlayerRequest | None:
    if isinstance(text, str):
        return _REQUESTS.get(text)

    # Text aliases are imported while the player command contracts are loading.
    from ironsbot.services.seer.peak_player_requests import parse_typed_peak_request

    return parse_typed_peak_request(text)
