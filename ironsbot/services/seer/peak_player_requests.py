"""Resolve existing typed player and ranking commands without parsing menu text."""

from dataclasses import dataclass

from ironsbot.services.seer.peak_modes import PEAK_MODES, PeakType
from ironsbot.services.seer.player_shortcut_contracts import PlayerShortcutCommand
from ironsbot.services.seer.rank_list_models import (
    GLOBAL_RANKS,
    LOCAL_RANKS,
    RankListCommand,
    RankPlayerCommand,
    RankScoreCommand,
)

RankCommand = RankListCommand | RankScoreCommand | RankPlayerCommand
_GLOBAL = {f"{facts.name}段位": mode for mode, facts in PEAK_MODES.items()}
_SAMPLE = {
    f"peak_{facts.slug}{suffix}": mode
    for mode, facts in PEAK_MODES.items()
    for suffix in ("", "_matches", "_win_rate")
}


@dataclass(frozen=True, slots=True)
class PeakPlayerRequest:
    """All modes together, including when opened from a player menu."""

    command: PlayerShortcutCommand


@dataclass(frozen=True, slots=True)
class PeakRankRequest:
    command: RankCommand
    mode: PeakType | None  # Total match count spans all modes.


def parse_typed_peak_request(
    command: PlayerShortcutCommand | RankCommand,
) -> PeakPlayerRequest | PeakRankRequest | None:
    if isinstance(command, PlayerShortcutCommand):
        return PeakPlayerRequest(command) if command.kind == "peak" else None
    if isinstance(command, RankListCommand):
        if command.kind == "local":
            spec = LOCAL_RANKS.get(command.rank_key)
            if not spec or not spec.season_limited:
                return None
            if spec.metric_key == "peak_total_matches_v4":
                return PeakRankRequest(command, None)
            mode = _SAMPLE.get(spec.metric_key)
            return PeakRankRequest(command, mode) if mode is not None else None
        if command.kind != "global":
            return None
    mode = _GLOBAL.get(command.rank_key)
    return (
        PeakRankRequest(command, mode)
        if mode is not None and command.rank_key in GLOBAL_RANKS
        else None
    )
