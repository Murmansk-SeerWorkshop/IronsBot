# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from ironsbot.services.seer.somua_models import SomuaCommonSlot


@dataclass(frozen=True, slots=True)
class RankEntry:
    id: int
    nick: str
    score: int


class RankRevisions:
    """Track committed pages by cycle, including writes by parallel lookup tasks."""

    def __init__(self) -> None:
        self._versions: dict[tuple[int, int], int] = {}
        self._writes: ContextVar[dict[tuple[int, int], int] | None] = ContextVar(
            "rank_lookup_writes", default=None
        )

    def current(self, scope: tuple[int, int]) -> int:
        return self._versions.get(scope, 0)

    def committed(self, key: int, sub_key: int) -> None:
        scope = key, sub_key
        self._versions[scope] = self.current(scope) + 1
        writes = self._writes.get()
        if writes is not None:
            writes[scope] = writes.get(scope, 0) + 1

    @contextmanager
    def track(self) -> Iterator[dict[tuple[int, int], int]]:
        writes: dict[tuple[int, int], int] = {}
        token = self._writes.set(writes)
        try:
            yield writes
        finally:
            self._writes.reset(token)


@dataclass(slots=True)
class RankLookupCost:
    """Observed work for one player-rank lookup."""

    anchor_page_start: int | None = None
    page_starts: list[int] = field(default_factory=list)
    anchor_page_hit: bool = False
    expanded: bool = False
    used_score_search: bool = False
    used_full_scan: bool = False
    cache_page_hits: int = 0
    online_page_fetches: int = 0
    restricted_miss: bool = False
    reused_successful_observation: bool = False
    conflict_retries: int = 0

    @property
    def lightweight_confirmed(self) -> bool:
        return self.reused_successful_observation or (
            self.anchor_page_start is not None
            and self.anchor_page_hit
            and self.page_starts == [self.anchor_page_start]
            and not self.used_score_search
            and not self.used_full_scan
        )


@dataclass(slots=True)
class RankLookupResult:
    title: str
    score_name: str
    rank: int | None = None
    score: int | None = None
    observed_score: int | None = None
    excluded: bool = False
    searched_limit: int = 0
    queried: bool = False
    failure: str | None = None
    fallback_cached_at: float | None = None
    fetched_at: float | None = None
    cost: RankLookupCost = field(default_factory=RankLookupCost)
    common_somua: tuple[SomuaCommonSlot, ...] | None = None
    common_fetched_at: float | None = None
    common_failure: str | None = None

    def record_page(self, start: int, page: RankPageResult) -> None:
        """Retain the oldest page evidence and its observed query cost."""
        self.include_observation(page.fetched_at)
        self.queried = True
        self.cost.page_starts.append(start)
        if page.from_cache:
            self.cost.cache_page_hits += 1
        else:
            self.cost.online_page_fetches += 1

    def include_observation(self, fetched_at: float) -> None:
        self.fetched_at = (
            fetched_at if self.fetched_at is None else min(self.fetched_at, fetched_at)
        )


@dataclass(slots=True)
class RankScoreSearchItem:
    id: int
    nick: str
    score: int
    rank_index: int


@dataclass(slots=True)
class RankScoreGap:
    score: int
    start_rank: int
    end_rank: int
    total_count: int
    truncated: bool = False
    items: list[RankScoreSearchItem] = field(default_factory=list)


@dataclass(slots=True)
class RankScoreSearchResult:
    title: str
    score_name: str
    target_score: int
    searched_limit: int = 0
    queried: bool = False
    boundary_score: int | None = None
    start_rank: int | None = None
    end_rank: int | None = None
    total_count: int = 0
    scanned_count: int = 0
    truncated: bool = False
    budget_exhausted: bool = False
    fetched_at: float | None = None
    items: list[RankScoreSearchItem] = field(default_factory=list)
    higher_gap: RankScoreGap | None = None
    lower_gap: RankScoreGap | None = None


@dataclass(slots=True)
class RankScoreMissProof:
    boundary_score: int
    fetched_at: float
    higher_gap: RankScoreGap | None = None
    lower_gap: RankScoreGap | None = None


class RankPageWrite(StrEnum):
    SAVED = "saved"
    DISABLED = "disabled"
    FAILED = "failed"
    SUPERSEDED = "superseded"
    INVALID = "invalid"
    PARTIAL = "partial"
    UNCONFIRMED = "unconfirmed"

    @property
    def reason(self) -> str:
        return {
            RankPageWrite.SAVED: "已写入",
            RankPageWrite.DISABLED: "榜单页缓存已禁用",
            RankPageWrite.FAILED: "榜单页缓存写入失败",
            RankPageWrite.SUPERSEDED: "已有更新观测，本次未写入",
            RankPageWrite.INVALID: "观测时间无效，本次未写入",
            RankPageWrite.PARTIAL: "部分榜单记录未写入",
            RankPageWrite.UNCONFIRMED: "未确认榜单页缓存写入",
        }[self]


@dataclass(slots=True)
class RankPageResult:
    items: list[Any]
    fetched_at: float
    from_cache: bool = False
    write: RankPageWrite = RankPageWrite.UNCONFIRMED


@dataclass(slots=True)
class RankRangeResult:
    """A composed window; no page read means no observation timestamp."""

    items: list[Any]
    fetched_at: float | None
    from_cache: bool = False
    ranks: list[int] | None = None
    incomplete_reason: str | None = None
    page_writes: dict[tuple[int, int], RankPageWrite] = field(default_factory=dict)

    @property
    def write_failure(self) -> RankPageWrite | None:
        if not self.page_writes:
            return RankPageWrite.UNCONFIRMED
        return next(
            (
                write
                for write in self.page_writes.values()
                if write is not RankPageWrite.SAVED
            ),
            None,
        )


@dataclass(slots=True)
class RankSummaryProgress:
    current_title: str = ""
    completed: dict[str, RankLookupResult] = field(default_factory=dict)


@dataclass(slots=True)
class BookBreakdownSummary:
    pet_kind_count: int | None = 0
    pet_kind: RankLookupResult | None = None
    skin: RankLookupResult | None = None
    countermark: RankLookupResult | None = None
    outfit_suit: RankLookupResult | None = None
    outfit_part: RankLookupResult | None = None
    mount: RankLookupResult | None = None

    @classmethod
    def empty(cls) -> "BookBreakdownSummary":
        return cls(
            pet_kind=RankLookupResult(title="精灵图鉴", score_name="精灵"),
            skin=RankLookupResult(title="皮肤图鉴", score_name="皮肤"),
            countermark=RankLookupResult(title="刻印图鉴", score_name="刻印"),
            outfit_suit=RankLookupResult(title="套装图鉴", score_name="套装"),
            outfit_part=RankLookupResult(title="部件图鉴", score_name="部件"),
            mount=RankLookupResult(title="座驾图鉴", score_name="座驾"),
        )

    @property
    def outfit_count(self) -> int | None:
        suit_score = None if self.outfit_suit is None else self.outfit_suit.score
        part_score = None if self.outfit_part is None else self.outfit_part.score
        if suit_score is None or part_score is None:
            return None
        return int(suit_score) + int(part_score)

    @property
    def unlocked_count(self) -> int | None:
        scores: tuple[int | None, ...] = (
            self.pet_kind_count,
            None if self.skin is None else self.skin.score,
            None if self.countermark is None else self.countermark.score,
            self.outfit_count,
            None if self.mount is None else self.mount.score,
        )
        present_scores = [score for score in scores if score is not None]
        if len(present_scores) != len(scores):
            return None
        return sum(present_scores)


@dataclass(slots=True)
class PlayerRankSummary:
    book: RankLookupResult
    achieve: RankLookupResult
    breakdown: BookBreakdownSummary
    errors: tuple[str, ...] = ()

    @classmethod
    def empty(cls) -> "PlayerRankSummary":
        return cls.from_results({})

    @classmethod
    def from_results(
        cls,
        results: Mapping[str, RankLookupResult],
        *,
        pet_kind_count: int | None = 0,
        errors: tuple[str, ...] = (),
        failure: str | None = None,
    ) -> "PlayerRankSummary":
        def item(key: str, title: str, score_name: str) -> RankLookupResult:
            return results.get(key) or RankLookupResult(
                title=title,
                score_name=score_name,
                failure=failure,
            )

        return cls(
            book=item("book", "图鉴积分", "图鉴积分"),
            achieve=item("achieve", "成就点数", "成就点数"),
            breakdown=BookBreakdownSummary(
                pet_kind_count=pet_kind_count,
                pet_kind=item("pet_kind", "精灵图鉴", "精灵"),
                skin=item("skin", "皮肤图鉴", "皮肤"),
                countermark=item("countermark", "刻印图鉴", "刻印"),
                outfit_suit=item("outfit_suit", "套装图鉴", "套装"),
                outfit_part=item("outfit_part", "部件图鉴", "部件"),
                mount=item("mount", "座驾图鉴", "座驾"),
            ),
            errors=errors,
        )


@dataclass(slots=True)
class PeakSeasonRankSummary:
    standard: RankLookupResult
    wild: RankLookupResult
    expert: RankLookupResult
    master: RankLookupResult

    @classmethod
    def empty(cls) -> "PeakSeasonRankSummary":
        return cls.from_results({})

    @classmethod
    def from_results(
        cls,
        results: Mapping[str, RankLookupResult],
        *,
        failure: str | None = None,
    ) -> "PeakSeasonRankSummary":
        def item(key: str, title: str, score_name: str) -> RankLookupResult:
            return results.get(key) or RankLookupResult(
                title=title,
                score_name=score_name,
                failure=failure,
            )

        return cls(
            standard=item("standard_peak", "竞技赛季榜", "段位分"),
            wild=item("wild_peak", "狂野赛季榜", "段位分"),
            expert=item("expert_peak", "专家赛季榜", "专家积分"),
            master=item("master_peak", "大师赛季榜", "段位分"),
        )
