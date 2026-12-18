from __future__ import annotations

import logging
from contextlib import nullcontext
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import pytest

from ironsbot.config.models.seer import (
    ExternalReferencesConfig,
    RankPageRefreshConfig,
    RankQueryConfig,
)
from ironsbot.core.platform import ActorRef, Platform
from ironsbot.integrations.headless_seer.rank import fetch_rank_page
from ironsbot.integrations.storage import rank_page_cache as storage
from ironsbot.integrations.storage.sqlite import SqliteDatabase
from ironsbot.services.seer.external_references import SeerInfoReferences
from ironsbot.services.seer.rank import RankService
from ironsbot.services.seer.rank_admin import RankAdminPolicy, RankAdminService
from ironsbot.services.seer.rank_exclusions import RankExclusionPolicy
from ironsbot.services.seer.rank_list_models import (
    GLOBAL_RANKS,
    RankCacheBatchCommand,
    RankListCommand,
)
from ironsbot.services.seer.rank_list_parsing import (
    parse_rank_cache_batch_command,
    parse_rank_list_command,
    parse_rank_player_target_command,
)
from ironsbot.services.seer.rank_models import (
    RankEntry,
    RankPageWrite,
    RankRangeResult,
)
from ironsbot.services.seer.rank_page_cache_messages import (
    build_rank_page_refresh_result_message,
)
from ironsbot.services.seer.rank_page_refresh import RankPageRefreshService
from ironsbot.services.seer.rank_queries import RankQueryPolicy, RankQueryService
from ironsbot.services.seer.rank_ranges import (
    MAX_RANK_INDEX,
    MAX_RANK_POSITION,
    RankRangeError,
    range_completion,
    validate_rank_interval,
)
from ironsbot.services.seer.somua import SOMUA_RANK_KEY
from tests.helpers.outbound_text import render_outbound_text

if TYPE_CHECKING:
    from pathlib import Path

DEEP_START = 10001
LARGE_END = 999999999
DISPLAY_BUDGET = 100
RETAINED_PAGES = 3


@pytest.mark.parametrize("rank_key", list(GLOBAL_RANKS))
@pytest.mark.parametrize("position", [1000, 1001, 10001, 20001, MAX_RANK_POSITION])
@pytest.mark.asyncio
async def test_explicit_positions_ignore_search_budgets(
    tmp_path: Path, rank_key: str, position: int
) -> None:
    spec = GLOBAL_RANKS[rank_key]

    async def fetch(_game: Any, *, start: int, end: int, **_: Any) -> list[RankEntry]:
        return [
            RankEntry(
                index + 1, "玩家甲", index if spec.ascending else MAX_RANK_INDEX - index
            )
            for index in range(start, end + 1)
        ]

    transport = AsyncMock(side_effect=fetch)
    rank = RankService(
        RankQueryConfig(limit=1, online_limit=1),
        storage.SqliteRankPageCache(
            tmp_path / "rank.sqlite", enabled=True, ttl_seconds=300, allow_stale=True
        ),
        lambda: None,
        transport,
        exclusions=RankExclusionPolicy(frozenset(), {}),
    )
    result = await rank.fetch_visible_range_result(
        cast("Any", None),
        rank_key=rank_key,
        key=spec.key,
        sub_key=1,
        start_rank=position,
        count=1,
    )
    assert result.ranks == [position]
    assert len(result.items) == 1
    transport.assert_awaited_once()
    call = transport.await_args
    assert (
        call is not None and call.kwargs["start"] <= position - 1 <= call.kwargs["end"]
    )
    assert call.kwargs["end"] <= MAX_RANK_INDEX
    assert rank._online_search_limit(rank_key) == 1
    assert rank._score_search_limit(rank_key) == 1
    cached = rank.cached_visible_range_result(
        rank_key=rank_key, key=spec.key, sub_key=1, start_rank=position, count=1
    )
    assert cached is not None and cached.ranks == [position]
    assert cached.items == result.items
    raw_cached = await rank.fetch_range_result(
        cast("Any", None),
        key=spec.key,
        sub_key=1,
        start=position - 1,
        count=1,
        use_cache=True,
    )
    assert raw_cached.from_cache and raw_cached.items == result.items
    transport.assert_awaited_once()


@pytest.mark.parametrize(
    "text", ["苏摩榜10001名", "苏摩榜20001-999999999名", "苏摩榜第10001页"]
)
def test_parser_preserves_arbitrary_start_and_original_end(text: str) -> None:
    command = parse_rank_list_command(text)
    assert command is not None
    assert command.start_rank >= DEEP_START
    assert command.limit <= DISPLAY_BUDGET
    assert parse_rank_player_target_command(text) is None
    if "999999999" in text:
        assert command.end_rank == LARGE_END
        assert command.requested_end_rank == LARGE_END
    batch = parse_rank_cache_batch_command("/缓存榜单 苏摩榜 10001-999999999")
    assert (
        batch is not None
        and batch.start_rank == DEEP_START
        and batch.end_rank == LARGE_END
    )


@pytest.mark.parametrize("start,end", [(0, 1), (2, 1), (1, MAX_RANK_POSITION + 1)])
def test_illegal_intervals_are_not_normalized(start: int, end: int) -> None:
    with pytest.raises(RankRangeError):
        validate_rank_interval(start, end)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [240, SOMUA_RANK_KEY])
async def test_rank_page_diagnostics_are_correlated_and_bounded(
    caplog: pytest.LogCaptureFixture, key: int
) -> None:
    max_log_length = 128
    logger = fetch_rank_page.__module__
    caplog.set_level(logging.DEBUG, logger=logger)
    private = "private-packet" * 1000
    row = SimpleNamespace(id=987654321, nick=private, score=123456)
    body = (
        b"\x00\x00\x00\x00"
        if key == SOMUA_RANK_KEY
        else SimpleNamespace(rank_list=[row])
    )
    game = SimpleNamespace(send_and_wait=AsyncMock(return_value=(None, body)))
    await fetch_rank_page(cast("Any", game), key=key, sub_key=1, start=0, end=0)
    error = TimeoutError(private)
    game.send_and_wait.side_effect = error
    with pytest.raises(TimeoutError) as caught:
        await fetch_rank_page(cast("Any", game), key=key, sub_key=1, start=0, end=0)
    assert caught.value is error
    records = [r for r in caplog.records if r.name == logger]
    first, result, retry, failure = records
    ids = [r.message.split("request=")[1].split()[0] for r in records]
    assert ids[0] == ids[1] != ids[2] == ids[3]
    assert "requested=1" in first.message and "requested=1" in retry.message
    assert f"rows={int(key != SOMUA_RANK_KEY)}" in result.message
    assert "error=timeout" in failure.message
    for record in records:
        assert len(record.message) <= max_log_length
        assert record.exc_info is None
        assert "private-packet" not in record.message
        assert "987654321" not in record.message


@pytest.mark.asyncio
async def test_somua_parse_failure_does_not_log_packet(
    caplog: pytest.LogCaptureFixture,
) -> None:
    game = SimpleNamespace(
        send_and_wait=AsyncMock(return_value=(None, b"private-packet"))
    )
    with pytest.raises(ValueError):
        await fetch_rank_page(
            cast("Any", game), key=SOMUA_RANK_KEY, sub_key=1, start=0, end=0
        )
    assert "kind=somua error=failure" in caplog.text
    assert "private-packet" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("start,end", [(-1, 1), (2, 1), (0, MAX_RANK_INDEX + 1)])
async def test_transport_rejects_overflow_before_send(start: int, end: int) -> None:
    game = SimpleNamespace(send_and_wait=AsyncMock())
    with pytest.raises(RankRangeError):
        await fetch_rank_page(
            cast("Any", game), key=240, sub_key=1, start=start, end=end
        )
    game.send_and_wait.assert_not_awaited()


@pytest.mark.asyncio
async def test_public_query_rejects_invalid_window_before_game_access() -> None:
    headless = SimpleNamespace(get_game=AsyncMock())
    service = RankQueryService(
        cast("Any", None),
        cast("Any", None),
        cast("Any", None),
        cast("Any", headless),
        RankQueryPolicy(
            player_error=lambda _id, error: str(error), player_timeout_seconds=1
        ),
    )
    command = parse_rank_list_command("苏摩榜20-1")
    assert command is not None
    reply = await service.prepare_list(command)
    assert not reply.request_succeeded and "范围无效" in reply.message
    headless.get_game.assert_not_called()


@pytest.mark.asyncio
async def test_local_samples_do_not_inherit_network_integer_boundary() -> None:
    headless = SimpleNamespace(get_game=AsyncMock())
    service = RankQueryService(
        cast("Any", None),
        cast("Any", SimpleNamespace(entries=lambda *_args, **_kwargs: ([], 0))),
        cast("Any", None),
        cast("Any", headless),
        RankQueryPolicy(
            player_error=lambda _id, error: str(error), player_timeout_seconds=1
        ),
    )
    reply = await service.prepare_list(
        RankListCommand("local", "精灵数量", MAX_RANK_POSITION + 1, 1)
    )
    assert "范围无效" not in reply.message
    headless.get_game.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("has_cache", [False, True])
async def test_offline_range_uses_cache_without_game_session(
    *, has_cache: bool
) -> None:
    from ironsbot.services.operations.headless_errors import NotLoggedInError

    cached = SimpleNamespace(
        items=[RankEntry(700001, "玩家甲", 10)], fetched_at=1_700_000_000, ranks=[1]
    )
    rank = SimpleNamespace(
        config=RankQueryConfig(allow_stale_cache=True),
        get_spec=lambda _key: GLOBAL_RANKS["苏摩"],
        spec_needs_sub_key=lambda _spec: False,
        cached_visible_range_result=lambda **_kwargs: cached if has_cache else None,
    )

    def offline() -> None:
        raise NotLoggedInError

    service = RankQueryService(
        cast("Any", rank),
        cast("Any", None),
        cast("Any", None),
        cast("Any", SimpleNamespace(get_game=offline)),
        RankQueryPolicy(
            player_error=lambda _id, error: str(error), player_timeout_seconds=1
        ),
    )
    reply = await service.prepare_list(RankListCommand("global", "苏摩", 1, 1))
    assert not reply.request_succeeded
    assert ("历史缓存" if has_cache else "没有可用的榜单缓存") in reply.message


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", [Platform.ONEBOT, Platform.QQ_OFFICIAL])
@pytest.mark.parametrize(
    ("rank_key", "enabled", "mode"),
    [
        ("苏摩", True, None),
        ("竞技段位", True, "sports"),
        ("狂野段位", True, "wild"),
        ("专家段位", True, "expert"),
        ("大师段位", True, "master"),
        ("专家段位", False, None),
    ],
)
async def test_public_query_reports_original_and_budgeted_window(
    platform: Platform, rank_key: str, mode: str | None, *, enabled: bool
) -> None:
    rows = [RankEntry(700001, "玩家甲", 10)]
    rank = SimpleNamespace(
        get_spec=lambda key: GLOBAL_RANKS[key],
        spec_needs_sub_key=lambda _spec: False,
        fetch_visible_range_result=AsyncMock(
            return_value=SimpleNamespace(
                items=rows,
                ranks=[20001],
                fetched_at=1,
                incomplete_reason="服务端返回短页。",
            )
        ),
    )
    game = SimpleNamespace(
        operations=SimpleNamespace(track=lambda *_a, **_kw: nullcontext())
    )
    service = RankQueryService(
        cast("Any", rank),
        cast("Any", None),
        cast("Any", None),
        cast("Any", SimpleNamespace(get_game=lambda: game)),
        RankQueryPolicy(
            player_error=lambda _id, error: str(error), player_timeout_seconds=1
        ),
        external_references=SeerInfoReferences(
            ExternalReferencesConfig(peak_player_rank=enabled)
        ),
    )
    reply = await service.prepare_list(
        RankListCommand("global", rank_key, 20001, 100, 30000),
        actor=ActorRef(platform, "700002", account_id="test-app"),
    )
    assert "请求区间：第 20001-30000 名" in reply.message
    assert "执行区间：第 20001-20100 名" in reply.message
    assert "数量预算" in reply.message and "短页" in reply.message
    assert render_outbound_text(platform, reply.message) == reply.message
    if mode is None:
        assert "seerinfo" not in reply.message
    else:
        assert (
            f"https://seerinfo.yuyuqaq.cn/peak/pvprank/{mode}/player" in reply.message
        )
    call = rank.fetch_visible_range_result.await_args
    assert call is not None and call.kwargs["count"] == DISPLAY_BUDGET


def test_partial_result_distinguishes_quantity_from_short_page() -> None:
    budget = range_completion(10001, 1000, 100, 100)
    assert "数量预算" in budget and "短页" not in budget
    short = range_completion(10001, 100, 100, 3)
    assert "短页" in short and "数量预算" not in short


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError(), ValueError("invalid wire count")])
async def test_public_query_reports_failure_without_claiming_empty_page(
    error: Exception,
) -> None:
    rank = SimpleNamespace(
        config=RankQueryConfig(allow_stale_cache=False),
        get_spec=lambda _key: GLOBAL_RANKS["苏摩"],
        spec_needs_sub_key=lambda _spec: False,
        fetch_visible_range_result=AsyncMock(side_effect=error),
        cached_visible_range_result=lambda **_kwargs: None,
    )
    game = SimpleNamespace(
        operations=SimpleNamespace(track=lambda *_a, **_kw: nullcontext())
    )
    service = RankQueryService(
        cast("Any", rank),
        cast("Any", None),
        cast("Any", None),
        cast("Any", SimpleNamespace(get_game=lambda: game)),
        RankQueryPolicy(
            player_error=lambda _id, failure: str(failure), player_timeout_seconds=1
        ),
    )
    reply = await service.prepare_list(RankListCommand("global", "苏摩", 20001, 1))
    assert not reply.request_succeeded
    assert "第 20001-20001 名" in reply.message and "未全部完成" in reply.message
    assert "空页" not in reply.message


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 2, DISPLAY_BUDGET])
async def test_batch_budget_keeps_high_start_and_reports_partial(count: int) -> None:
    from ironsbot.core.platform import ActorRef, Platform

    rank = SimpleNamespace(
        get_spec=lambda _key: GLOBAL_RANKS["苏摩"],
        spec_needs_sub_key=lambda _spec: False,
        fetch_visible_range_result=AsyncMock(
            return_value=RankRangeResult(
                items=[object()] * count,
                fetched_at=1.0,
                page_writes={(10000, 10099): RankPageWrite.SAVED},
            )
        ),
    )
    game = SimpleNamespace(
        operations=SimpleNamespace(track=lambda *_a, **_kw: nullcontext())
    )

    async def run(operation: Any, **_: Any) -> Any:
        return await operation()

    service = RankAdminService(
        RankAdminPolicy(1, DISPLAY_BUDGET, 1, 24, 300, lambda _conversation: 10),
        cast("Any", rank),
        cast("Any", None),
        cast("Any", None),
        cast("Any", SimpleNamespace(get_game=lambda: game)),
        cast("Any", SimpleNamespace(run=run)),
    )
    result = await service.prepare_cache_batch(
        RankCacheBatchCommand("苏摩", 10001, 20000),
        actor=ActorRef(Platform.ONEBOT, "synthetic-actor"),
        progress=AsyncMock(),
    )
    assert not result.request_succeeded
    assert "请求区间：第 10001-20000 名" in result.message
    assert "执行区间：第 10001-10100 名" in result.message
    assert "未全部完成" in result.message and "数量预算" in result.message
    call = rank.fetch_visible_range_result.await_args
    assert call is not None and call.kwargs["start_rank"] == DEEP_START
    assert call.kwargs["count"] == DISPLAY_BUDGET
    assert ("短页" in result.message) == (count < DISPLAY_BUDGET)


def _cache_rank(tmp_path: Path, mode: str, *, count: int = 2) -> RankService:
    path = tmp_path / "rank.sqlite"
    if mode == "failed":
        path.mkdir()
    cache = storage.SqliteRankPageCache(
        path,
        enabled=mode != "disabled",
        ttl_seconds=3600,
        allow_stale=True,
    )
    rows = [RankEntry(i + 1, f"玩家{i}", 100 - i) for i in range(count)]
    if mode == "partial":
        rows[-1] = RankEntry(0, "invalid", 99)

    async def fetch(
        _game: Any, *, start: int, end: int, **_kwargs: Any
    ) -> list[RankEntry]:
        return rows[start : end + 1]

    return RankService(
        RankQueryConfig(page_size=2),
        cache,
        lambda: None,
        fetch,
        exclusions=RankExclusionPolicy(frozenset(), {}),
    )


def _cache_game() -> Any:
    return SimpleNamespace(
        user_id=10001,
        operations=SimpleNamespace(track=lambda *_a, **_kw: nullcontext()),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected", "notice"),
    [
        ("saved", RankPageWrite.SAVED, "写入榜单页缓存：2 条"),
        ("disabled", RankPageWrite.DISABLED, "榜单页缓存已禁用"),
        ("failed", RankPageWrite.FAILED, "榜单页缓存写入失败"),
        ("partial", RankPageWrite.PARTIAL, "部分榜单记录未写入"),
    ],
)
async def test_batch_requires_commit_but_public_results_survive(
    tmp_path: Path, mode: str, expected: RankPageWrite, notice: str
) -> None:
    rank = _cache_rank(tmp_path, mode)
    game = _cache_game()
    spec = rank.get_spec("图鉴积分")

    async def run(operation: Any, **_kwargs: Any) -> Any:
        return await operation()

    service = RankAdminService(
        RankAdminPolicy(100, 100, 1, 24, 300, lambda _conversation: 10),
        rank,
        cast("Any", None),
        cast("Any", None),
        cast("Any", SimpleNamespace(get_game=lambda: game)),
        cast("Any", SimpleNamespace(run=run)),
    )
    reply = await service.prepare_cache_batch(
        RankCacheBatchCommand("图鉴积分", 1, 2),
        actor=ActorRef(Platform.ONEBOT, "synthetic-actor"),
        progress=AsyncMock(),
    )
    assert reply.request_succeeded is (expected is RankPageWrite.SAVED)
    assert notice in reply.message
    assert "实际返回：2/2 条" in reply.message
    if expected is not RankPageWrite.SAVED:
        assert "写入榜单页缓存：2 条" not in reply.message
        assert "未全部完成" in reply.message

    result = await rank.fetch_visible_range_result(
        game,
        rank_key="图鉴积分",
        key=spec.key,
        sub_key=spec.sub_key,
        start_rank=1,
        count=2,
    )
    assert [item.id for item in result.items] == (
        [1, 0] if mode == "partial" else [1, 2]
    )
    assert result.page_writes == {(0, 1): expected}
    summaries = rank.cache.summary(key=spec.key, sub_key=spec.sub_key)
    assert bool(summaries) is (expected in {RankPageWrite.SAVED, RankPageWrite.PARTIAL})


@pytest.mark.asyncio
@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize(
    ("mode", "count", "reason"),
    [
        ("saved", 2, ""),
        ("saved", 1, "页面不完整"),
        ("saved", 0, "页面不完整"),
        ("disabled", 2, "榜单页缓存已禁用"),
        ("failed", 2, "榜单页缓存写入失败"),
        ("failed", 1, "页面不完整"),
        ("partial", 2, "部分榜单记录未写入"),
    ],
)
async def test_refresh_only_counts_complete_committed_pages(
    tmp_path: Path,
    mode: str,
    count: int,
    reason: str,
    *,
    background: bool,
) -> None:
    rank = _cache_rank(tmp_path, mode, count=count)
    config = RankPageRefreshConfig(
        rank_keys=["图鉴积分"],
        target_limit=2,
        target_limits={},
        score_cutoffs={},
        page_size=2,
        pages_per_run=1,
        pages_per_run_min=1,
        refresh_stale_after_hours=24,
    )
    service = RankPageRefreshService(config, rank)
    result = await service.refresh(_cache_game(), background=background)
    assert result.total == 1
    assert result.success == int(not reason)
    assert result.failed == int(bool(reason))
    assert service.backoff_remaining() == 0
    message = build_rank_page_refresh_result_message(result)
    if reason:
        assert reason in result.failures[0].reason
        assert reason in message
        assert "未全部完成" in message
        assert result.worker_page_counts == {}
        assert len(service.preview()) == 1
        if mode == "failed":
            assert "写入失败" in message
    else:
        assert "成功刷新：1 页" in message
        assert service.preview() == []
        assert sum(result.worker_page_counts.values()) == 1


@pytest.mark.asyncio
async def test_refresh_rejects_different_persisted_page_bounds(
    tmp_path: Path,
) -> None:
    rank = _cache_rank(tmp_path, "saved")
    service = RankPageRefreshService(
        RankPageRefreshConfig(
            rank_keys=["图鉴积分"],
            target_limit=1,
            target_limits={},
            score_cutoffs={},
            page_size=1,
            pages_per_run=1,
            pages_per_run_min=1,
        ),
        rank,
    )
    result = await service.refresh(_cache_game())
    assert result.success == 0
    assert result.failed == 1
    assert "写入区间" in result.failures[0].reason
    assert service.backoff_remaining() == 0
    assert len(service.preview()) == 1


def test_targeted_somua_migration_preserves_valid_facts_and_other_boards(
    tmp_path: Path,
) -> None:
    path = tmp_path / "old.sqlite"
    old = SqliteDatabase(path, migrations=storage._MIGRATIONS[:4])
    with old.connect() as connection:
        for key, sub, start, end in [
            (45965, 1, 900, 999),
            (45965, 1, 900, 1099),
            (45965, 1, 1000, 1099),
            (240, 1, 1000, 1099),
            (45965, 2, 1000, 1099),
        ]:
            connection.execute(
                "INSERT INTO rank_pages VALUES (?, ?, ?, ?, 100, 1, 0, 0)",
                (key, sub, start, end),
            )
        connection.execute(
            "INSERT INTO player_rank_misses VALUES (45965, 1, 700001, 1000, 1)"
        )
        connection.execute(
            "INSERT INTO player_rank_misses VALUES (45965, 1, 700002, 2000, 1)"
        )
        connection.execute(
            "INSERT INTO player_rank_misses VALUES (240, 1, 700001, 1000, 1)"
        )
        connection.execute(
            "INSERT INTO player_rank_facts VALUES "
            "(45965, 1, 700001, 999, 1, '', 1, 900, 999)"
        )
        connection.execute(
            "INSERT INTO player_rank_last_seen VALUES (45965, 1, 700001, 999, 1, '', 1)"
        )
    for _ in range(2):
        database = SqliteDatabase(path, migrations=storage._MIGRATIONS)
        with database.connect() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM rank_pages").fetchone()[0]
                == RETAINED_PAGES
            )
            assert connection.execute(
                "SELECT key, searched_limit FROM player_rank_misses ORDER BY key"
            ).fetchall() == [(240, 1000), (45965, 1000)]
            assert connection.execute(
                "SELECT fetched_at FROM player_rank_facts"
            ).fetchall() == [(1.0,)]
            assert connection.execute(
                "SELECT fetched_at FROM player_rank_last_seen"
            ).fetchall() == [(1.0,)]
