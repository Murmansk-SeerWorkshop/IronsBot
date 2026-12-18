from __future__ import annotations

import asyncio
import sqlite3
from contextlib import nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import pytest

from ironsbot.config.models.seer import (
    ExternalReferencesConfig,
    PlayerRequestProtectionConfig,
    RankQueryConfig,
    SeerConfig,
)
from ironsbot.core.platform import ActorRef, Platform
from ironsbot.core.time import TZ_CN, now
from ironsbot.integrations.storage.player_bindings import SqlitePlayerBindingStore
from ironsbot.integrations.storage.player_query_limits import (
    SqlitePlayerQueryLimitStore,
)
from ironsbot.integrations.storage.rank_page_cache import SqliteRankPageCache
from ironsbot.integrations.storage.sqlite import SqliteMigrationError
from ironsbot.services.identity_link_store import (
    CrossPlatformIdentityLink,
    OfficialIdentity,
)
from ironsbot.services.identity_principals import IdentityPrincipalService
from ironsbot.services.seer.external_references import SeerInfoReferences
from ironsbot.services.seer.player_query_limits import PlayerQueryQuotaService
from ironsbot.services.seer.player_request_protection import (
    PlayerRequestProtectionService,
)
from ironsbot.services.seer.player_service import (
    PendingPlayerQuery,
    PlayerQueryResult,
    PlayerService,
)
from ironsbot.services.seer.player_service_models import PlayerBaseSnapshot
from ironsbot.services.seer.player_shortcut_contracts import PlayerShortcutCommand
from ironsbot.services.seer.query_result import QueryReply
from ironsbot.services.seer.rank import RankService
from ironsbot.services.seer.rank_exclusions import RankExclusionPolicy
from ironsbot.services.seer.rank_list_models import RankListCommand, RankScoreCommand
from ironsbot.services.seer.rank_models import (
    RankEntry,
    RankLookupCost,
    RankLookupResult,
)
from ironsbot.services.seer.rank_queries import RankQueryPolicy, RankQueryService
from tests.helpers.outbound_text import render_outbound_text

if TYPE_CHECKING:
    from pathlib import Path

USER_ID = 10001
ACTOR = ActorRef(Platform.ONEBOT, str(USER_ID))
DEFAULT_PLAYER_ID = 123456
OTHER_PLAYER_ID = 654321
NOW = datetime(2026, 7, 21, 12, tzinfo=TZ_CN)
_LIVE_QUERY_LIMIT = 2


class _Features:
    def __init__(self, *, superuser: bool = False) -> None:
        self._superuser = superuser

    def is_actor_superuser(self, actor: ActorRef) -> bool:
        _ = actor
        return self._superuser


def _config(**overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "enabled": True,
        "bound_default_daily_limit": 2,
        "bound_other_daily_limit": 1,
        "unbound_daily_limit": 1,
        "superuser_bypass": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _quota(
    tmp_path: Path,
    bindings: SqlitePlayerBindingStore,
    **config_overrides: object,
) -> PlayerQueryQuotaService:
    return PlayerQueryQuotaService(
        cast("Any", _config(**config_overrides)),
        bindings,
        _Features(),
        SqlitePlayerQueryLimitStore(tmp_path / "limits.sqlite"),
        now=lambda: NOW,
    )


@pytest.mark.parametrize(
    "actor", [ACTOR, ActorRef(Platform.QQ_OFFICIAL, "openid", account_id="app")]
)
@pytest.mark.parametrize("collision", [False, True])
def test_other_scope_upgrade_preserves_usage_or_stops_on_collision(
    tmp_path: Path, actor: ActorRef, *, collision: bool
) -> None:
    path = tmp_path / "limits.sqlite"
    store = SqlitePlayerQueryLimitStore(path)
    args: dict[str, Any] = {
        "local_date": NOW.date(),
        "actor": actor,
        "scope": "bound_other",
        "player_id": OTHER_PLAYER_ID,
        "action_key": "profile",
        "limit": 1,
    }
    assert store.consume(**args).allowed
    with sqlite3.connect(path) as db:
        db.execute("UPDATE player_query_usage SET scope='other_target_action'")
        if collision:
            db.execute("""INSERT INTO player_query_usage
                SELECT local_date, principal_kind, principal_id, 'bound_other',
                       player_id, action_key, usage_count, updated_at
                FROM player_query_usage""")
        db.execute(
            "UPDATE ironsbot_schema_migrations SET version=3 "
            "WHERE namespace='player_query_limits'"
        )
    db.close()
    upgraded = SqlitePlayerQueryLimitStore(path)
    if collision:
        with pytest.raises(SqliteMigrationError, match="scope conflict"):
            upgraded.status(**args)
        with sqlite3.connect(path) as db:
            assert sorted(db.execute("SELECT scope FROM player_query_usage")) == [
                ("bound_other",),
                ("other_target_action",),
            ]
        db.close()
    else:
        assert not upgraded.status(**args).allowed
        assert not upgraded.consume(**args).allowed
        assert upgraded.status(**(args | {"action_key": "other"})).allowed


def test_unbound_daily_quota_is_recorded_only_when_consumed(tmp_path: Path) -> None:
    bindings = SqlitePlayerBindingStore(tmp_path / "bindings.sqlite")
    quota = _quota(tmp_path, bindings, bound_default_daily_limit=10)

    initial = quota.check(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        action_key="player",
    )
    assert initial.allowed
    assert initial.message == ""
    assert quota.check(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        action_key="player",
    ).allowed

    assert quota.consume(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        action_key="player",
    ).allowed
    denied = quota.check(
        actor=ACTOR,
        player_id=OTHER_PLAYER_ID,
        action_key="peak",
    )
    assert not denied.allowed
    assert "额度已用完（1 次）" in denied.message
    assert "仍可查看已有缓存" in denied.message
    assert "可从 1 次提升至 10 次" in denied.message
    assert "成功查询时可按提示设为默认米米号" in denied.message


@pytest.mark.parametrize("platform", [Platform.ONEBOT, Platform.QQ_OFFICIAL])
@pytest.mark.parametrize("enabled", [True, False])
def test_quota_reference_on_check_and_consume(
    tmp_path: Path, platform: Platform, *, enabled: bool
) -> None:
    actor = ActorRef(platform, "10001", account_id="test-app")
    quota = PlayerQueryQuotaService(
        cast("Any", _config()),
        SqlitePlayerBindingStore(tmp_path / "bindings.sqlite"),
        _Features(),
        SqlitePlayerQueryLimitStore(tmp_path / "limits.sqlite"),
        now=lambda: NOW,
        external_references=SeerInfoReferences(
            ExternalReferencesConfig(player_query=enabled)
        ),
    )
    assert quota.consume(
        actor=actor, player_id=DEFAULT_PLAYER_ID, action_key="player"
    ).allowed
    for evaluate in (quota.check, quota.consume):
        decision = evaluate(
            actor=actor, player_id=DEFAULT_PLAYER_ID, action_key="player"
        )
        assert not decision.allowed
        assert render_outbound_text(platform, decision.message) == decision.message
        assert (
            "相关查询：https://seerinfo.yuyuqaq.cn/query" in decision.message
        ) is enabled


def test_unbound_quota_omits_upgrade_hint_when_binding_does_not_increase_limit(
    tmp_path: Path,
) -> None:
    bindings = SqlitePlayerBindingStore(tmp_path / "bindings.sqlite")
    quota = _quota(
        tmp_path,
        bindings,
        unbound_daily_limit=_LIVE_QUERY_LIMIT,
        bound_default_daily_limit=2,
    )
    assert quota.consume(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        action_key="player",
    ).allowed
    assert quota.consume(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        action_key="peak",
    ).allowed

    denied = quota.check(
        actor=ACTOR,
        player_id=OTHER_PLAYER_ID,
        action_key="collection",
    )

    assert not denied.allowed
    assert "成功查询时可按提示设为默认米米号" not in denied.message


@pytest.mark.parametrize(
    "actor", [ACTOR, ActorRef(Platform.QQ_OFFICIAL, "openid", account_id="app")]
)
def test_binding_inherits_unbound_usage_without_charging_other_buckets(
    tmp_path: Path, actor: ActorRef
) -> None:
    bindings = SqlitePlayerBindingStore(tmp_path / "bindings.sqlite")
    quota = _quota(tmp_path, bindings)
    assert quota.consume(
        actor=actor, player_id=OTHER_PLAYER_ID, action_key="player"
    ).allowed
    bindings.bind(
        actor=actor,
        player_id=DEFAULT_PLAYER_ID,
        player_nick="tester",
        changed_at=NOW,
    )
    assert quota.consume(
        actor=actor, player_id=DEFAULT_PLAYER_ID, action_key="peak"
    ).allowed
    for evaluate in (quota.check, quota.consume):
        decision = evaluate(
            actor=actor, player_id=DEFAULT_PLAYER_ID, action_key="collection"
        )
        assert not decision.allowed
        assert "默认米米号" in decision.message
    assert quota.consume(
        actor=actor, player_id=OTHER_PLAYER_ID, action_key="player"
    ).allowed
    assert not quota.consume(
        actor=actor, player_id=OTHER_PLAYER_ID, action_key="player"
    ).allowed
    assert quota.consume(
        actor=actor, player_id=OTHER_PLAYER_ID, action_key="peak"
    ).allowed
    rank = quota.reserve_rank(actor)
    assert rank and rank.allowed
    quota.finish_rank(rank, charge=True)


def test_existing_player_scope_rows_are_summed_without_double_counting(
    tmp_path: Path,
) -> None:
    path = tmp_path / "limits.sqlite"
    store = SqlitePlayerQueryLimitStore(path)
    limit = 4
    scopes = ("unbound", "bound_default", "bound_default", "unbound", "unbound")
    for index, scope in enumerate(scopes):
        if index == _LIVE_QUERY_LIMIT:
            store = SqlitePlayerQueryLimitStore(path)
        usage = store.consume(
            local_date=NOW.date(),
            actor=ACTOR,
            scope=scope,
            player_id=0,
            action_key="all",
            limit=limit,
        )
        assert usage.allowed == (index < limit)
        assert usage.used_count == min(index + 1, limit)
    for scope in ("unbound", "bound_default"):
        status = store.status(
            local_date=NOW.date(),
            actor=ACTOR,
            scope=scope,
            player_id=0,
            action_key="all",
            limit=limit,
        )
        assert not status.allowed
        assert status.used_count == limit


@pytest.mark.parametrize("charge_first", [True, False])
def test_player_reservation_survives_binding_and_reverse_settlement(
    tmp_path: Path, *, charge_first: bool
) -> None:
    bindings = SqlitePlayerBindingStore(tmp_path / "bindings.sqlite")
    quota = _quota(tmp_path, bindings)
    first = quota.reserve_player_rank(ACTOR, OTHER_PLAYER_ID, "rank:peak")
    assert first and first.allowed
    bindings.bind(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        player_nick="tester",
        changed_at=NOW,
    )
    second = quota.reserve_player_rank(ACTOR, DEFAULT_PLAYER_ID, "rank:peak")
    assert second and second.allowed
    blocked = quota.reserve_player_rank(ACTOR, DEFAULT_PLAYER_ID, "rank:peak")
    assert blocked and not blocked.allowed
    for evaluate in (quota.check, quota.consume):
        assert not evaluate(
            actor=ACTOR, player_id=DEFAULT_PLAYER_ID, action_key="player"
        ).allowed

    quota.finish_rank(second, charge=True)
    assert not quota.check(
        actor=ACTOR, player_id=DEFAULT_PLAYER_ID, action_key="player"
    ).allowed
    quota.finish_rank(first, charge=charge_first)
    quota.finish_rank(first, charge=True)
    decision = quota.consume(
        actor=ACTOR, player_id=DEFAULT_PLAYER_ID, action_key="player"
    )
    assert decision.allowed is not charge_first
    assert not quota.check(
        actor=ACTOR, player_id=DEFAULT_PLAYER_ID, action_key="peak"
    ).allowed


def test_verified_identity_shares_player_usage_and_pending_after_binding(
    tmp_path: Path,
) -> None:
    identities = IdentityPrincipalService()
    official = ActorRef(Platform.QQ_OFFICIAL, "openid", account_id="app")
    unrelated = ActorRef(Platform.QQ_OFFICIAL, "openid", account_id="other")
    identities.register_identity_link(
        CrossPlatformIdentityLink(
            ACTOR.id, OfficialIdentity("app", "user", "openid"), 1.0
        )
    )
    state = tmp_path / "state.sqlite"
    bindings = SqlitePlayerBindingStore(state, principal_for=identities.actor_principal)
    quota = PlayerQueryQuotaService(
        cast("Any", _config()),
        bindings,
        _Features(),
        SqlitePlayerQueryLimitStore(state, principal_for=identities.actor_principal),
        now=lambda: NOW,
    )
    ticket = quota.reserve_player_rank(official, OTHER_PLAYER_ID, "rank:peak")
    assert ticket and ticket.allowed
    bindings.bind(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        player_nick="tester",
        changed_at=NOW,
    )
    assert quota.consume(
        actor=ACTOR, player_id=DEFAULT_PLAYER_ID, action_key="player"
    ).allowed
    assert not quota.check(
        actor=official, player_id=DEFAULT_PLAYER_ID, action_key="peak"
    ).allowed
    quota.finish_rank(ticket, charge=True)
    assert not quota.consume(
        actor=ACTOR, player_id=DEFAULT_PLAYER_ID, action_key="peak"
    ).allowed
    assert quota.consume(
        actor=unrelated, player_id=DEFAULT_PLAYER_ID, action_key="player"
    ).allowed


def test_bound_default_budget_is_shared_by_player_actions(tmp_path: Path) -> None:
    bindings = SqlitePlayerBindingStore(tmp_path / "bindings.sqlite")
    bindings.bind(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        player_nick="tester",
        changed_at=NOW,
    )
    quota = _quota(tmp_path, bindings)

    assert quota.consume(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        action_key="player",
    ).allowed
    assert quota.consume(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        action_key="peak",
    ).allowed
    assert not quota.check(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        action_key="collection",
    ).allowed


def test_other_player_budget_is_separate_by_player_and_action(tmp_path: Path) -> None:
    bindings = SqlitePlayerBindingStore(tmp_path / "bindings.sqlite")
    bindings.bind(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        player_nick="tester",
        changed_at=NOW,
    )
    quota = _quota(tmp_path, bindings)

    assert quota.consume(
        actor=ACTOR,
        player_id=OTHER_PLAYER_ID,
        action_key="peak",
    ).allowed
    assert not quota.check(
        actor=ACTOR,
        player_id=OTHER_PLAYER_ID,
        action_key="peak",
    ).allowed
    assert quota.check(
        actor=ACTOR,
        player_id=OTHER_PLAYER_ID,
        action_key="collection",
    ).allowed
    assert quota.check(
        actor=ACTOR,
        player_id=OTHER_PLAYER_ID + 1,
        action_key="peak",
    ).allowed


def test_superuser_bypasses_persistent_budget(tmp_path: Path) -> None:
    bindings = SqlitePlayerBindingStore(tmp_path / "bindings.sqlite")
    quota = PlayerQueryQuotaService(
        cast("Any", _config(unbound_daily_limit=0)),
        bindings,
        _Features(superuser=True),
        SqlitePlayerQueryLimitStore(tmp_path / "limits.sqlite"),
        now=lambda: NOW,
    )

    assert quota.consume(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        action_key="player",
    ).allowed


@pytest.mark.parametrize(
    "actor", [ACTOR, ActorRef(Platform.QQ_OFFICIAL, "openid", account_id="example")]
)
@pytest.mark.parametrize("scenario", ["complete", "short", "expired", "stale_allowed"])
@pytest.mark.asyncio
async def test_rank_shared_slot_and_cache_only_after_exhaustion(
    tmp_path: Path, actor: ActorRef, scenario: str
) -> None:
    short_page = scenario == "short"
    ttl = 0 if scenario in ("expired", "stale_allowed") else 300
    entered, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def fetch(_game: Any, *, start: int, end: int, **_: Any) -> list[RankEntry]:
        entered.set()
        try:
            await release.wait()
        finally:
            stopped.set()
        return [
            RankEntry(700000 + i, "玩家", 100 - i)
            for i in range(start, min(end + 1, 5) if short_page else end + 1)
        ]

    transport = AsyncMock(side_effect=fetch)
    rank = RankService(
        RankQueryConfig(
            page_size=10,
            limit=10,
            online_limit=10,
            lookup_limits={},
            allow_stale_cache=scenario == "stale_allowed",
        ),
        SqliteRankPageCache(
            tmp_path / "rank.sqlite", enabled=True, ttl_seconds=ttl, allow_stale=False
        ),
        lambda: None,
        transport,
        exclusions=RankExclusionPolicy(frozenset(), {}),
    )
    quota = _quota(tmp_path, SqlitePlayerBindingStore(tmp_path / "bindings.sqlite"))
    game = SimpleNamespace(
        operations=SimpleNamespace(track=lambda *_a, **_kw: nullcontext())
    )
    headless = SimpleNamespace(get_game=lambda: game, healthy_worker_count=1)
    service = RankQueryService(
        rank,
        cast("Any", None),
        cast("Any", SimpleNamespace(limit_for_conversation=lambda _: 10)),
        cast("Any", headless),
        RankQueryPolicy(
            player_error=lambda _id, error: str(error), player_timeout_seconds=1
        ),
        quotas=quota,
        requests=PlayerRequestProtectionService(
            PlayerRequestProtectionConfig(enabled=True),
            _Features(),
            cast("Any", headless),
            asyncio.create_task,
        ),
    )
    command = RankListCommand("global", "成就点数", 1, 3)
    score = RankScoreCommand("成就点数", 99)
    pending = asyncio.create_task(service.prepare_list(command, actor=actor))
    await asyncio.wait_for(entered.wait(), timeout=3)
    blocked = await service.prepare_score(score, actor=actor, conversation=None)
    assert "暂无完整缓存" in blocked.message
    transport.assert_awaited_once()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert stopped.is_set()
    release.set()
    transport.side_effect = TimeoutError()
    failed = await service.prepare_list(command, actor=actor)
    assert not failed.request_succeeded
    transport.side_effect = fetch
    live = await service.prepare_score(score, actor=actor, conversation=None)
    assert live.request_succeeded and "玩家" in live.message
    transport.reset_mock()
    cached = await service.prepare_list(command, actor=actor)
    cached_score = await service.prepare_score(score, actor=actor, conversation=None)
    for reply in (cached, cached_score):
        if short_page or scenario == "expired":
            assert "暂无完整缓存" in reply.message
        else:
            assert "历史缓存" in reply.message and "玩家" in reply.message
            assert "截至" in reply.message
        assert not reply.request_succeeded
    missing = await service.prepare_list(
        RankListCommand("global", "成就点数", 21, 1), actor=actor
    )
    assert "暂无完整缓存" in missing.message
    transport.assert_not_awaited()
    assert quota.check(actor=actor, player_id=700001, action_key="player").allowed


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_owner", [True, False])
async def test_cancelled_rank_waiter_holds_slot_until_shared_work_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, cancel_owner: bool
) -> None:
    from ironsbot.services.seer.rank_list_models import RankPlayerCommand
    from tests.test_seer_rank_command_services import (
        FakeDisplay,
        FakeLocalRank,
        _query_service,
    )

    quota = _quota(tmp_path, SqlitePlayerBindingStore(tmp_path / "bindings.sqlite"))
    service = _query_service(FakeLocalRank(), FakeDisplay())
    protection = PlayerRequestProtectionService(
        PlayerRequestProtectionConfig(enabled=True),
        _Features(),
        cast("Any", SimpleNamespace(healthy_worker_count=1)),
        asyncio.create_task,
    )
    monkeypatch.setattr(service, "_quotas", quota)
    monkeypatch.setattr(service, "_requests", protection)
    started, release = asyncio.Event(), asyncio.Event()

    async def fetch(*_args: Any, **_kwargs: Any) -> None:
        started.set()
        await release.wait()
        raise TimeoutError

    transport = AsyncMock(side_effect=fetch)
    monkeypatch.setattr(service, "_fetch_player_message", transport)
    command = RankPlayerCommand("成就点数", 123456)
    other = ActorRef(Platform.QQ_OFFICIAL, "other", account_id="app")
    owner, joiner = (ACTOR, other) if cancel_owner else (other, ACTOR)
    first = asyncio.create_task(service.prepare_player(command, actor=owner))
    await asyncio.wait_for(started.wait(), timeout=3)
    second = asyncio.create_task(service.prepare_player(command, actor=joiner))
    await asyncio.sleep(0)
    cancelled, waiting = (first, second) if cancel_owner else (second, first)
    cancelled.cancel()
    await asyncio.sleep(0)
    try:
        assert not quota.check(
            actor=ACTOR, player_id=123456, action_key="player"
        ).allowed
    finally:
        release.set()
        await asyncio.gather(first, second, return_exceptions=True)
    assert cancelled.cancelled()
    assert "超时" in waiting.result().message
    transport.assert_awaited_once()
    assert quota.check(actor=ACTOR, player_id=123456, action_key="player").allowed


def test_rank_reservations_follow_verified_principal(tmp_path: Path) -> None:
    identities = IdentityPrincipalService()
    official = ActorRef(Platform.QQ_OFFICIAL, "openid", account_id="app")
    other = ActorRef(Platform.QQ_OFFICIAL, "openid", account_id="other")
    identities.register_identity_link(
        CrossPlatformIdentityLink(
            ACTOR.id, OfficialIdentity("app", "user", "openid"), 1.0
        )
    )
    state = tmp_path / "state.sqlite"
    quota = PlayerQueryQuotaService(
        cast("Any", _config()),
        SqlitePlayerBindingStore(state, principal_for=identities.actor_principal),
        _Features(),
        SqlitePlayerQueryLimitStore(state, principal_for=identities.actor_principal),
        now=lambda: NOW,
    )
    active = quota.reserve_rank(official)
    assert active and active.allowed
    blocked = quota.reserve_rank(ACTOR)
    assert blocked and not blocked.allowed
    quota.finish_rank(active, charge=True)
    blocked = quota.reserve_rank(ACTOR)
    assert blocked and not blocked.allowed
    independent = quota.reserve_rank(other)
    assert independent and independent.allowed
    quota.finish_rank(independent, charge=False)


def test_rank_reservation_binding_change_and_midnight(tmp_path: Path) -> None:
    bindings = SqlitePlayerBindingStore(tmp_path / "bindings.sqlite")
    current = NOW.replace(hour=23, minute=59)
    store = SqlitePlayerQueryLimitStore(tmp_path / "limits.sqlite")
    quota = PlayerQueryQuotaService(
        cast("Any", _config()), bindings, _Features(), store, now=lambda: current
    )
    first = quota.reserve_rank(ACTOR)
    assert first and first.allowed
    quota.finish_rank(first, charge=True)
    bindings.bind(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        player_nick="tester",
        changed_at=current,
    )
    second = quota.reserve_rank(ACTOR)
    assert second and second.allowed
    blocked = quota.reserve_rank(ACTOR)
    assert blocked and not blocked.allowed
    yesterday = current.date()
    current += timedelta(minutes=1)
    quota.finish_rank(second, charge=True)
    for _ in range(_LIVE_QUERY_LIMIT):
        slot = quota.reserve_rank(ACTOR)
        assert slot and slot.allowed
        quota.finish_rank(slot, charge=True)
    assert (
        store.status(
            local_date=yesterday,
            actor=ACTOR,
            scope="rank",
            player_id=0,
            action_key="range_score",
            limit=2,
        ).used_count
        == 0
    )


def test_next_beijing_day_has_a_new_budget(tmp_path: Path) -> None:
    bindings = SqlitePlayerBindingStore(tmp_path / "bindings.sqlite")
    current = NOW
    quota = PlayerQueryQuotaService(
        cast("Any", _config()),
        bindings,
        _Features(),
        SqlitePlayerQueryLimitStore(tmp_path / "limits.sqlite"),
        now=lambda: current,
    )

    assert quota.consume(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        action_key="player",
    ).allowed
    assert not quota.check(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        action_key="peak",
    ).allowed

    current += timedelta(days=1)
    assert quota.check(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        action_key="peak",
    ).allowed


def test_player_query_consumes_quota_only_after_its_reply_is_returned(
    tmp_path: Path,
) -> None:
    bindings = SqlitePlayerBindingStore(tmp_path / "bindings.sqlite")
    quota = _quota(tmp_path, bindings)
    config = SeerConfig()
    service = PlayerService(
        cast("Any", config),
        cast("Any", object()),
        bindings,
        cast("Any", object()),
        cast("Any", object()),
        quota,
        now=lambda: NOW,
    )

    async def run() -> None:
        async def fail(*_args: Any, **_kwargs: Any) -> PlayerQueryResult:
            return PlayerQueryResult(message="failed")

        service._query = fail  # type: ignore[method-assign]
        failed = await service.query(
            DEFAULT_PLAYER_ID,
            actor=ACTOR,
            explicit=True,
        )
        assert failed.message == "failed"
        assert quota.check(
            actor=ACTOR,
            player_id=DEFAULT_PLAYER_ID,
            action_key="player",
        ).allowed

        async def succeed(*_args: Any, **_kwargs: Any) -> PlayerQueryResult:
            return PlayerQueryResult(
                pending=PendingPlayerQuery(
                    player_id=DEFAULT_PLAYER_ID,
                    user_info=SimpleNamespace(nick="tester"),
                    more_info=object(),
                    player_message="ok",
                    section_plan=cast("Any", object()),
                )
            )

        service._query = succeed  # type: ignore[method-assign]
        success = await service.query(
            DEFAULT_PLAYER_ID,
            actor=ACTOR,
            explicit=True,
        )
        assert success.pending is not None
        assert quota.check(
            actor=ACTOR,
            player_id=DEFAULT_PLAYER_ID,
            action_key="player",
        ).allowed

        service.record_returned_query(ACTOR, success.pending)
        assert not quota.check(
            actor=ACTOR,
            player_id=DEFAULT_PLAYER_ID,
            action_key="player",
        ).allowed

        service.record_returned_query(ACTOR, success.pending)

    asyncio.run(run())


def test_player_query_prefers_live_until_quota_then_uses_cache(
    tmp_path: Path,
) -> None:
    def offline() -> None:
        raise ConnectionError

    bindings = SqlitePlayerBindingStore(tmp_path / "bindings.sqlite")
    quota = _quota(
        tmp_path,
        bindings,
        unbound_daily_limit=2,
        bound_default_daily_limit=10,
    )
    config = SeerConfig()
    service = PlayerService(
        cast("Any", config),
        cast("Any", SimpleNamespace(get_game=offline, maintenance_active=lambda: True)),
        bindings,
        cast("Any", object()),
        cast("Any", object()),
        quota,
        now=lambda: NOW,
    )
    live_calls = 0

    async def run() -> None:
        async def succeed(*_args: Any, **_kwargs: Any) -> PlayerQueryResult:
            nonlocal live_calls
            live_calls += 1
            return PlayerQueryResult(
                pending=PendingPlayerQuery(
                    player_id=DEFAULT_PLAYER_ID,
                    user_info=SimpleNamespace(nick="tester"),
                    more_info=object(),
                    player_message=f"live-{live_calls}",
                    section_plan=cast("Any", object()),
                    base_snapshot=PlayerBaseSnapshot(
                        DEFAULT_PLAYER_ID,
                        SimpleNamespace(nick="tester"),
                        object(),
                        None,
                        "",
                        now().timestamp(),
                    ),
                )
            )

        offline_query = service._query
        missing = await service.query(DEFAULT_PLAYER_ID, actor=ACTOR, explicit=True)
        assert missing.message and "维护中" in missing.message
        service._query = succeed  # type: ignore[method-assign]
        first = await service.query(
            DEFAULT_PLAYER_ID,
            actor=ACTOR,
            explicit=True,
        )
        assert first.pending is not None
        service.record_returned_query(ACTOR, first.pending)

        service._query = offline_query  # type: ignore[method-assign]
        fallback = await service.query(DEFAULT_PLAYER_ID, actor=ACTOR, explicit=True)
        assert fallback.pending and fallback.pending.player_message == "live-1"
        assert fallback.pending.quota_recorded
        service.record_returned_query(ACTOR, fallback.pending)
        service._query = succeed  # type: ignore[method-assign]

        second = await service.query(
            DEFAULT_PLAYER_ID,
            actor=ACTOR,
            explicit=True,
        )
        assert second.pending is not None
        assert second.pending.player_message == "live-2"
        service.record_returned_query(ACTOR, second.pending)

        cached = await service.query(
            DEFAULT_PLAYER_ID,
            actor=ACTOR,
            explicit=True,
        )
        assert cached.pending is not None
        assert cached.pending.player_message == "live-2"
        assert cached.pending.quota_recorded

    asyncio.run(run())
    assert live_calls == _LIVE_QUERY_LIMIT


def test_player_detail_uses_valid_cache_without_quota_or_live_request(
    tmp_path: Path,
) -> None:
    bindings = SqlitePlayerBindingStore(tmp_path / "bindings.sqlite")
    quota = _quota(
        tmp_path,
        bindings,
        unbound_daily_limit=_LIVE_QUERY_LIMIT,
        bound_default_daily_limit=10,
    )
    latest = QueryReply(text="old-cache")

    class _Details:
        async def cached_or_inflight_reply(self, *_args: object) -> QueryReply:
            return latest

    service = PlayerService(
        SeerConfig(),
        cast("Any", object()),
        bindings,
        cast("Any", object()),
        cast("Any", _Details()),
        quota,
        now=lambda: NOW,
    )
    live_calls = 0

    async def run() -> None:
        nonlocal latest, live_calls

        async def fetch_live(
            _command: PlayerShortcutCommand,
            _player_id: int,
            *,
            conversation: object | None,
            anchor_only: bool,
        ) -> QueryReply:
            assert conversation is None
            assert not anchor_only
            nonlocal latest, live_calls
            live_calls += 1
            latest = QueryReply(text=f"live-{live_calls}")
            return latest

        service._shortcut_live = fetch_live  # type: ignore[method-assign]
        command = PlayerShortcutCommand(
            kind="collection",
            player_id=DEFAULT_PLAYER_ID,
        )
        assert (await service.shortcut(command, ACTOR)).text == "old-cache"
        assert (await service.shortcut(command, ACTOR)).text == "old-cache"
        assert (await service.shortcut(command, ACTOR)).text == "old-cache"

    asyncio.run(run())
    assert live_calls == 0
    assert quota.check(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        action_key="collection",
    ).allowed


def test_exhausted_shortcut_returns_valid_detail_cache_without_live_lookup(
    tmp_path: Path,
) -> None:
    bindings = SqlitePlayerBindingStore(tmp_path / "bindings.sqlite")
    quota = _quota(tmp_path, bindings, unbound_daily_limit=1)
    assert quota.consume(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        action_key="player",
    ).allowed

    latest = QueryReply(text="cached reply")

    class _Details:
        async def cached_or_inflight_reply(self, *_args: object) -> QueryReply:
            return latest

    service = PlayerService(
        SeerConfig(),
        cast("Any", object()),
        bindings,
        cast("Any", object()),
        cast("Any", _Details()),
        quota,
        now=lambda: NOW,
    )
    live_calls = 0

    async def run() -> None:
        async def fetch_live(
            _command: PlayerShortcutCommand,
            _player_id: int,
            *,
            conversation: object | None,
            _anchor_only: bool,
        ) -> QueryReply:
            assert conversation is None
            nonlocal live_calls
            live_calls += 1
            return QueryReply(
                text="fresh lightweight reply",
                rank_lookups=(
                    RankLookupResult(
                        title="图鉴积分",
                        score_name="点",
                        rank=150,
                        score=5000,
                        cost=RankLookupCost(
                            anchor_page_start=100,
                            page_starts=[100],
                            anchor_page_hit=True,
                        ),
                    ),
                ),
            )

        service._shortcut_live = fetch_live  # type: ignore[method-assign]
        reply = await service.shortcut(
            PlayerShortcutCommand(kind="collection", player_id=DEFAULT_PLAYER_ID),
            ACTOR,
        )
        assert reply.text == "cached reply"

    asyncio.run(run())
    assert live_calls == 0
    assert not quota.check(
        actor=ACTOR,
        player_id=DEFAULT_PLAYER_ID,
        action_key="collection",
    ).allowed


def test_initial_binding_choice_inherits_usage_and_charges_once(
    tmp_path: Path,
) -> None:
    bindings = SqlitePlayerBindingStore(tmp_path / "bindings.sqlite")
    quota = _quota(tmp_path, bindings)
    assert quota.consume(
        actor=ACTOR,
        player_id=OTHER_PLAYER_ID,
        action_key="player",
    ).allowed
    config = SeerConfig()
    service = PlayerService(
        cast("Any", config),
        cast("Any", object()),
        bindings,
        cast("Any", object()),
        cast("Any", object()),
        quota,
        now=lambda: NOW,
    )

    async def run() -> None:
        pending = PendingPlayerQuery(
            player_id=DEFAULT_PLAYER_ID,
            user_info=SimpleNamespace(nick="tester"),
            more_info=object(),
            player_message="ok",
            section_plan=cast("Any", object()),
        )
        service.save_binding_choice(ACTOR, pending, accepted=True)

        assert bindings.get(ACTOR).player_id == DEFAULT_PLAYER_ID
        assert quota.check(
            actor=ACTOR,
            player_id=DEFAULT_PLAYER_ID,
            action_key="player",
        ).allowed

        service.record_returned_query(ACTOR, pending)
        assert not quota.consume(
            actor=ACTOR,
            player_id=DEFAULT_PLAYER_ID,
            action_key="peak",
        ).allowed
        assert not quota.check(
            actor=ACTOR,
            player_id=DEFAULT_PLAYER_ID,
            action_key="collection",
        ).allowed

    asyncio.run(run())


def test_player_query_rechecks_budget_when_it_leaves_the_queue(
    tmp_path: Path,
) -> None:
    bindings = SqlitePlayerBindingStore(tmp_path / "bindings.sqlite")
    quota = _quota(tmp_path, bindings)
    config = SeerConfig()
    queried = False

    class _Queue:
        async def run(self, operation: Any, **_kwargs: Any) -> PlayerQueryResult:
            quota.consume(
                actor=ACTOR,
                player_id=DEFAULT_PLAYER_ID,
                action_key="player",
            )
            return await operation()

    service = PlayerService(
        cast("Any", config),
        cast("Any", object()),
        bindings,
        cast("Any", object()),
        cast("Any", object()),
        quota,
        cast("Any", _Queue()),
        now=lambda: NOW,
    )

    async def run() -> None:
        async def succeed(*_args: Any, **_kwargs: Any) -> PlayerQueryResult:
            nonlocal queried
            queried = True
            return PlayerQueryResult(
                pending=PendingPlayerQuery(
                    player_id=DEFAULT_PLAYER_ID,
                    user_info=SimpleNamespace(nick="tester"),
                    more_info=object(),
                    player_message="ok",
                    section_plan=cast("Any", object()),
                )
            )

        service._query = succeed  # type: ignore[method-assign]
        result = await service.query(
            DEFAULT_PLAYER_ID,
            actor=ACTOR,
            explicit=True,
        )

        assert "额度已用完" in result.message
        assert not queried

    asyncio.run(run())
