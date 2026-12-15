# SPDX-License-Identifier: GPL-3.0-or-later
"""SQLite -> master vote service, offline. Never replay live heat for a real round."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, Mock, call

import pytest
from sqlalchemy import text
from sqlmodel import Session, SQLModel, create_engine

from ironsbot.config.models.seer import ExternalReferencesConfig
from ironsbot.core import time
from ironsbot.core.outbound import BinaryImagePart, TextPart
from ironsbot.integrations.seer_data.master_vote_config import read_master_vote_config
from ironsbot.integrations.seer_data.peak_repository import (
    PublishedPeakRepository,
    published_master_vote_round,
)
from ironsbot.services.portable_reply import PortableReply
from ironsbot.services.portable_seer_commands import build_peak_query_operation
from ironsbot.services.seer.data import DataPublicationChangedError
from ironsbot.services.seer.external_references import SeerInfoReferences
from ironsbot.services.seer.images import ImageSourceError
from ironsbot.services.seer.peak import PeakQueryService, PeakRenderSession
from ironsbot.services.seer.peak_modes import PeakType
from ironsbot.services.seer.rank_models import RankEntry

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.engine import Engine

    from ironsbot.services.operations.headless import HeadlessService
    from ironsbot.services.seer.data import DataQuery, SeerDataReader
    from ironsbot.services.seer.peak import PeakQueryResult

_CANDIDATE = os.environ.get("IRONSBOT_MASTER_VOTE_CANDIDATE")
_DIGEST = "042c892006195f5f3acdb755e9a9b652f1d82420f16320d38a2a4d7f62d35932"


class _Snapshot:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.queries = 0
        self.open = False
        self.current = True

    @contextmanager
    def query(self, operation: DataQuery[Any]) -> Iterator[Any]:
        self.queries += 1
        self.open = True
        try:
            with Session(self.engine) as session:
                yield operation(session)
        finally:
            self.open = False

    def require_current(self) -> None:
        if not self.current:
            raise DataPublicationChangedError


class _Query:
    def __init__(self, engine: Engine) -> None:
        self.data = _Snapshot(engine)
        self.repository = PublishedPeakRepository(cast("SeerDataReader", self.data))
        self.vote = AsyncMock()
        self.progress = AsyncMock()
        self.headless = Mock()
        self.request = AsyncMock()
        self.headless.get_game.return_value.get_cost_mode_vote = self.request
        self.service = PeakQueryService(
            Mock(spec_set=[]),
            cast("HeadlessService", self.headless),
            self.render_session,
            master_vote_round=published_master_vote_round,
        )

    @contextmanager
    def render_session(self) -> Iterator[PeakRenderSession]:
        yield PeakRenderSession(
            self.repository, AsyncMock(), self.vote, AsyncMock(), Mock(spec_set=[])
        )

    async def run(self) -> PeakQueryResult:
        return await self.service.vote(self.progress, mode=PeakType.MASTER)

    def assert_offline(self) -> None:
        self.headless.get_game.assert_not_called()
        self.request.assert_not_awaited()
        self.vote.assert_not_awaited()
        self.progress.assert_not_awaited()


def _clock(monkeypatch: pytest.MonkeyPatch, when: datetime) -> None:
    monkeypatch.setattr(time, "now", lambda *, tz: when.astimezone(tz))


@pytest.mark.asyncio
@pytest.mark.skipif(not _CANDIDATE, reason="requires the 20261211145553 offline DB")
async def test_official_closed_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _CANDIDATE
    path = Path(_CANDIDATE)
    assert sha256(await asyncio.to_thread(path.read_bytes)).hexdigest() == _DIGEST
    uri = f"{path.as_uri()}?mode=ro&immutable=1"
    engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(uri, uri=True))
    try:
        with Session(engine) as session:
            rounds = read_master_vote_config(session)
        assert rounds is not None
        (current,) = rounds
        assert str(current.subkey) == "20261204"
        assert current.start_time.isoformat() == "2026-12-04T10:00:00+08:00"
        assert current.end_time.isoformat() == "2026-12-10T00:00:00+08:00"
        assert ";".join(map(str, current.increase)) == (
            "4933;4911;4394;4386;4287;3986;3797;3791;3788;3432"
        )
        assert ";".join(map(str, current.decrease)) == (
            "4912;4866;4816;4620;4599;4444;4421;4354;3886;3739;3407;3237"
        )
        _clock(monkeypatch, datetime(2026, 12, 15, tzinfo=time.TZ_CN))
        query = _Query(engine)
        result = await query.run()
        assert result.message == "当前没有进行中的大师模式票选。"
        assert not result.failed and query.data.queries == 1
        query.assert_offline()
    finally:
        engine.dispose()
    assert sha256(await asyncio.to_thread(path.read_bytes)).hexdigest() == _DIGEST


# The remaining cases use fictional rounds and pet IDs, never an official leaderboard.
_START = 1_700_000_000
_END = _START + 60
_UP = (990003, 990001)
_DOWN = (990002,)
_KEY = 23


def _at(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, timezone.utc)


def _rows(key: int = _KEY, start: int = _START) -> list[dict[str, Any]]:
    return [
        {
            "id": kind,
            "subkey": key,
            "type": kind,
            "time1": start,
            "time2": start + 60,
            "votenumber": 1,
            "votepet": ";".join(map(str, ids)),
        }
        for kind, ids in ((2, _DOWN), (1, _UP))
    ]


def _publish(engine: Engine, rows: list[dict[str, Any]]) -> None:
    digest = sha256(
        json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    marker = json.dumps(
        {
            "schema_version": 1,
            "config_version": "fixture",
            "source": "fixture-package",
            "rows": rows,
            "sha256": digest,
        }
    )
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM peak_master_vote"))
        connection.execute(
            text("REPLACE INTO seerapi_metadata VALUES ('peak_master_vote_source',:m)"),
            {"m": marker},
        )
        for row in rows:
            connection.execute(
                text(
                    "INSERT INTO peak_master_vote VALUES "
                    "(:id,:subkey,:type,:start,:end,:ids,:votenumber)"
                ),
                {
                    **row,
                    "start": _at(row["time1"]).strftime("%Y-%m-%d %H:%M:%S.%f"),
                    "end": _at(row["time2"]).strftime("%Y-%m-%d %H:%M:%S.%f"),
                    "ids": json.dumps([int(v) for v in row["votepet"].split(";")]),
                },
            )


@pytest.fixture
def query(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Query]:
    _clock(monkeypatch, _at(_START))
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "CREATE TABLE peak_master_vote (id INTEGER, subkey INTEGER, "
                    "type INTEGER, start_time TEXT, end_time TEXT, "
                    "candidate_ids_json TEXT, vote_number INTEGER, "
                    "PRIMARY KEY (subkey, type))"
                )
            )
            connection.execute(
                text("CREATE TABLE seerapi_metadata (key TEXT PRIMARY KEY, value TEXT)")
            )
            connection.execute(
                text(
                    "INSERT INTO seerapi_metadata VALUES "
                    "('config_package_version','fixture'), "
                    "('config_bundle_url','fixture-package')"
                )
            )
            pet = SQLModel.metadata.tables["pet"]
            pet.create(connection)
            connection.execute(
                pet.insert(),
                [
                    {
                        "id": i,
                        "name": f"test-{i}",
                        "yielding_exp": 0,
                        "catch_rate": 0,
                        "releaseable": False,
                        "fusion_master": False,
                        "fusion_sub": False,
                        "has_resistance": False,
                        "resource_id": i + 1000,
                        "type_id": 4,
                        "gender_id": 0,
                        "base_stats_id": 0,
                        "yielding_ev_id": 0,
                    }
                    for i in (*_UP, *_DOWN)
                ],
            )
        _publish(engine, _rows())
        yield _Query(engine)
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sql", "message"),
    [
        ("DROP TABLE peak_master_vote", "尚未发布"),
        ("DROP TABLE seerapi_metadata", "尚未发布"),
        (
            "DELETE FROM seerapi_metadata WHERE key='peak_master_vote_source'",
            "尚未发布",
        ),
        ("DELETE FROM peak_master_vote", "配置异常"),
        ("UPDATE peak_master_vote SET start_time='invalid'", "配置异常"),
        ("UPDATE peak_master_vote SET subkey=99 WHERE type=2", "配置异常"),
        ("UPDATE peak_master_vote SET vote_number=99", "配置异常"),
        ("UPDATE peak_master_vote SET candidate_ids_json='[true]'", "配置异常"),
        (
            "UPDATE peak_master_vote SET candidate_ids_json='[990001,990003]'",
            "配置异常",
        ),
        (
            "UPDATE seerapi_metadata SET value='x' WHERE key='config_bundle_url'",
            "配置异常",
        ),
        (
            "UPDATE seerapi_metadata SET value='x' WHERE key='config_package_version'",
            "配置异常",
        ),
        (
            "UPDATE seerapi_metadata SET value='{' WHERE key='peak_master_vote_source'",
            "配置异常",
        ),
        ("DELETE FROM pet WHERE id=990001", "配置异常"),
        ("DROP TABLE pet", "读取失败"),
    ],
)
async def test_missing_and_invalid_publication(
    query: _Query, sql: str, message: str
) -> None:
    with query.data.engine.begin() as connection:
        connection.execute(text(sql))
    result = await query.run()
    assert result.failed and message in result.message
    query.assert_offline()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["truncated", "mixed", "overlap", "window", "duplicate", "zero", "digest"],
)
async def test_invalid_evidence_never_uses_another_round(
    query: _Query, case: str
) -> None:
    rows = _rows()
    if case == "truncated":
        rows.pop()
    elif case == "mixed":
        rows[1]["subkey"] += 1
    elif case == "overlap":
        rows.extend(_rows(_KEY + 1, _END - 1))
    elif case == "window":
        rows[1]["time1"] -= 1
    elif case == "duplicate":
        rows[1]["votepet"] = "990001;990001"
    elif case == "zero":
        rows[0]["subkey"] = rows[1]["subkey"] = 0
    _publish(query.data.engine, rows)
    if case == "digest":
        with query.data.engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE seerapi_metadata SET value=json_set(value,'$.sha256','x') "
                    "WHERE key='peak_master_vote_source'"
                )
            )
    result = await query.run()
    assert result.failed and "配置异常" in result.message
    query.assert_offline()


@pytest.mark.asyncio
@pytest.mark.parametrize("when", [None, _START - 1, _END, _END + 1])
async def test_inactive_snapshot(
    query: _Query, monkeypatch: pytest.MonkeyPatch, when: int | None
) -> None:
    if when is None:
        _publish(query.data.engine, [])
    else:
        _clock(monkeypatch, _at(when))
    result = await query.run()
    assert not result.failed and "没有进行中" in result.message
    query.assert_offline()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("when", "key"),
    [(_START, _KEY), (_END - 1, _KEY), (_END, _KEY + 1)],
)
async def test_verified_empty_ranking(
    query: _Query, monkeypatch: pytest.MonkeyPatch, when: int, key: int
) -> None:
    _publish(query.data.engine, _rows(_KEY + 1, _END) + _rows())
    _clock(monkeypatch, _at(when))

    async def empty(*_args: int) -> list[RankEntry]:
        assert not query.data.open
        return []

    query.request.side_effect = empty
    query.vote.return_value = b"render-receipt"
    result = await query.run()
    assert not result.failed and result.image is query.vote.return_value
    assert query.data.queries == 1
    assert query.request.await_args_list == [call(1, key, 2), call(2, key, 1)]
    query.vote.assert_awaited_once()
    assert query.vote.await_args is not None
    up, down = query.vote.await_args.args[0]
    assert (up.title, down.title) == ("上调", "下调")
    assert up.items == down.items == ()
    assert up.round_id == down.round_id == key
    assert tuple(pet.id for pet in up.pets) == _UP
    assert tuple(pet.id for pet in down.pets) == _DOWN


@pytest.mark.asyncio
async def test_fallback_uses_exact_group_ids_not_order_or_nick(query: _Query) -> None:
    query.request.side_effect = [
        [RankEntry(_UP[1], "untrusted", 1), RankEntry(_UP[0], "", 0)],
        [],
    ]
    query.vote.side_effect = ImageSourceError("test")
    result = await query.run()
    assert result.failed and result.image is None
    assert "上调：test-990001 热度 1、test-990003 热度 0" in result.message
    assert "下调：暂无数据" in result.message and "untrusted" not in result.message
    assert query.request.await_args_list == [call(1, _KEY, 2), call(2, _KEY, 1)]
    assert query.data.queries == 1
    query.vote.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        [RankEntry(_DOWN[0], "", 0)],
        [RankEntry(_UP[0], "", 0)] * 2,
        [RankEntry(_UP[0], "", -1)],
        ConnectionError(),
    ],
)
async def test_bad_response_never_renders(query: _Query, bad: object) -> None:
    query.request.side_effect = [bad]
    result = await query.run()
    assert result.failed and "热度查询失败" in result.message
    query.request.assert_awaited_once_with(1, _KEY, 2)
    query.vote.assert_not_awaited()


@pytest.mark.asyncio
async def test_second_group_timeout_does_not_publish_partial_data(
    query: _Query,
) -> None:
    query.request.side_effect = [[], TimeoutError()]
    with pytest.raises(TimeoutError):
        await query.run()
    assert query.request.await_args_list == [call(1, _KEY, 2), call(2, _KEY, 1)]
    query.vote.assert_not_awaited()
    query.progress.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["increase", "decrease", "progress", "render"])
@pytest.mark.parametrize("change", ["expired", "reloaded"])
async def test_inflight_round_change_discards_result(
    query: _Query, monkeypatch: pytest.MonkeyPatch, stage: str, change: str
) -> None:
    def advance(*_args: object) -> None:
        if change == "expired":
            _clock(monkeypatch, _at(_END))
        else:
            query.data.current = False

    async def request(kind: int, *_args: int) -> list[RankEntry]:
        if (stage, kind) in (("increase", 1), ("decrease", 2)):
            advance()
        return []

    query.request.side_effect = request
    if stage == "progress":
        query.progress.side_effect = advance
    elif stage == "render":
        query.vote.side_effect = advance
    result = await query.run()
    assert result.image is None
    assert result.failed is (change == "reloaded")
    assert ("已更新" if change == "reloaded" else "没有进行中") in result.message
    assert query.request.await_count == (1 if stage == "increase" else 2)
    assert query.vote.await_count == int(stage == "render")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("old", "配置尚未发布"),
        ("inactive", "没有进行中"),
        ("timeout", "查询超时"),
        ("failed", "热度查询失败"),
        ("fallback", "上调：暂无数据\n下调：暂无数据"),
        ("empty", ""),
    ],
)
async def test_master_command_from_database_to_outbound(
    query: _Query, case: str, expected: str
) -> None:
    query.request.side_effect = [[], []]
    query.vote.return_value = b"render-receipt"
    if case == "old":
        with query.data.engine.begin() as connection:
            connection.execute(text("DROP TABLE peak_master_vote"))
    elif case == "inactive":
        _publish(query.data.engine, [])
    elif case == "timeout":
        query.request.side_effect = [[], TimeoutError()]
    elif case == "failed":
        query.request.side_effect = [[], ConnectionError()]
    elif case == "fallback":
        query.vote.side_effect = ImageSourceError("test")
    operation = build_peak_query_operation(
        query.service, SeerInfoReferences(ExternalReferencesConfig(peak_vote=True))
    )
    url = "https://seerinfo.yuyuqaq.cn/peak/pvpvote?voteTab="
    for directory in ("投票", "巅峰投票"):
        reply = await operation(directory, Mock(spec_set=[]))
        assert isinstance(reply, PortableReply)
        assert reply.message.parts == (
            TextPart(f"竞技池票选：{url}pvp\n大师模式票选：{url}costMode"),
        )
    query.assert_offline()
    assert query.data.queries == 0
    reply = await operation("大师票选", Mock(spec_set=[]))
    assert isinstance(reply, PortableReply)
    first, last = reply.message.parts
    link = f"相关查询：{url}costMode"
    if case == "empty":
        assert isinstance(first, BinaryImagePart)
        assert last == TextPart(link)
    else:
        assert isinstance(first, TextPart) and expected in first.text
        assert last == TextPart("\n\n" + link)
    assert reply.message.request_succeeded is (case in {"empty", "inactive"})
    assert query.data.queries == 1
    if case in {"old", "inactive"}:
        query.assert_offline()
    else:
        assert query.request.await_args_list == [call(1, _KEY, 2), call(2, _KEY, 1)]
        assert query.vote.await_count == int(case in {"empty", "fallback"})
