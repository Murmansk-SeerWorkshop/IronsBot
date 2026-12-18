# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Literal, Protocol

from ironsbot.core.time import TZ_CN
from ironsbot.services.seer.external_references import SeerInfoReference

if TYPE_CHECKING:
    from collections.abc import Callable

    from ironsbot.core.platform import ActorPrincipal, ActorRef
    from ironsbot.services.seer.external_references import SeerInfoReferences
    from ironsbot.services.seer.player_binding import PlayerBindingStore

PlayerQueryQuotaScope = Literal["bound_default", "bound_other", "unbound", "rank"]


def quota_scopes(
    scope: PlayerQueryQuotaScope,
) -> tuple[PlayerQueryQuotaScope, PlayerQueryQuotaScope]:
    """Keep both historical scopes in one daily player budget."""
    if scope in {"unbound", "bound_default"}:
        return "unbound", "bound_default"
    return scope, scope


class PlayerQueryQuotaExceededError(RuntimeError):
    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class PlayerQueryUsage:
    allowed: bool
    used_count: int
    limit: int


class PlayerQueryLimitStore(Protocol):
    def prune_before(self, local_date: date) -> None: ...

    def principal_for(self, actor: ActorRef) -> ActorPrincipal: ...

    def status(  # noqa: PLR0913
        self,
        *,
        local_date: date,
        actor: ActorRef,
        scope: PlayerQueryQuotaScope,
        player_id: int,
        action_key: str,
        limit: int,
    ) -> PlayerQueryUsage: ...

    def consume(  # noqa: PLR0913
        self,
        *,
        local_date: date,
        actor: ActorRef,
        scope: PlayerQueryQuotaScope,
        player_id: int,
        action_key: str,
        limit: int,
    ) -> PlayerQueryUsage: ...


class SuperuserLookup(Protocol):
    def is_actor_superuser(self, actor: ActorRef) -> bool: ...


class PlayerQueryLimitsConfig(Protocol):
    enabled: bool
    bound_default_daily_limit: int
    bound_other_daily_limit: int
    unbound_daily_limit: int
    superuser_bypass: bool


@dataclass(frozen=True, slots=True)
class PlayerQueryQuotaDecision:
    allowed: bool
    message: str = ""


@dataclass(frozen=True, slots=True, eq=False)
class RankReservation:
    local_date: date
    actor: ActorRef
    limit: int
    allowed: bool
    scope: PlayerQueryQuotaScope
    player_id: int
    action_key: str


class PlayerQueryQuotaService:
    """Apply persistent daily budgets only after a live lookup succeeds."""

    def __init__(  # noqa: PLR0913 - explicit quota dependencies
        self,
        config: PlayerQueryLimitsConfig,
        bindings: PlayerBindingStore,
        features: SuperuserLookup,
        store: PlayerQueryLimitStore,
        *,
        now: Callable[[], datetime] | None = None,
        external_references: SeerInfoReferences | None = None,
    ) -> None:
        self._config = config
        self._bindings = bindings
        self._features = features
        self._store = store
        self._now = now or _now_cn
        self._external_references = external_references
        self._pending_ranks: set[RankReservation] = set()

    def _today(self) -> date:
        today = self._now().astimezone(TZ_CN).date()
        self._store.prune_before(today)
        return today

    def reserve_rank(self, actor: ActorRef) -> RankReservation | None:
        """Check and reserve without yielding on the shared bot event loop."""
        if not self._config.enabled or (
            self._config.superuser_bypass and self._features.is_actor_superuser(actor)
        ):
            return None
        limit = (
            self._config.unbound_daily_limit
            if self._bindings.get(actor).player_id is None
            else self._config.bound_default_daily_limit
        )
        return self._reserve(actor, ("rank", 0, "range_score", limit))

    def reserve_player_rank(
        self, actor: ActorRef, player_id: int, action_key: str
    ) -> RankReservation | None:
        if not self._config.enabled or (
            self._config.superuser_bypass and self._features.is_actor_superuser(actor)
        ):
            return None
        return self._reserve(
            actor,
            self._quota_key(actor=actor, player_id=player_id, action_key=action_key),
        )

    def _pending_count(
        self, actor: ActorRef, today: date, key: tuple[PlayerQueryQuotaScope, int, str]
    ) -> int:
        if not self._pending_ranks:
            return 0
        principal = self._store.principal_for(actor)
        scope, player_id, action_key = key
        scopes = quota_scopes(scope)
        return sum(
            item.local_date == today
            and item.scope in scopes
            and item.player_id == player_id
            and item.action_key == action_key
            and self._store.principal_for(item.actor) == principal
            for item in self._pending_ranks
        )

    def _reserve(
        self, actor: ActorRef, key: tuple[PlayerQueryQuotaScope, int, str, int]
    ) -> RankReservation:
        scope, player_id, action_key, limit = key
        today = self._today()
        pending = self._pending_count(actor, today, (scope, player_id, action_key))
        usage = self._store.status(
            local_date=today,
            actor=actor,
            scope=scope,
            player_id=player_id,
            action_key=action_key,
            limit=limit,
        )
        ticket = RankReservation(
            today,
            actor,
            limit,
            usage.used_count + pending < limit,
            scope,
            player_id,
            action_key,
        )
        if ticket.allowed:
            self._pending_ranks.add(ticket)
        return ticket

    def finish_rank(self, ticket: RankReservation, *, charge: bool) -> None:
        if ticket not in self._pending_ranks:
            return
        self._pending_ranks.remove(ticket)
        # Yesterday's liability expires with its bucket; never recreate old rows.
        if charge and ticket.local_date == self._today():
            limit = ticket.limit
            if ticket.scope in {"unbound", "bound_default"}:
                # A higher-limit admission can finish before an earlier ticket.
                # Only settlement uses this ceiling; admission uses the current limit.
                limit = max(
                    limit,
                    self._config.unbound_daily_limit,
                    self._config.bound_default_daily_limit,
                )
            usage = self._store.consume(
                local_date=ticket.local_date,
                actor=ticket.actor,
                scope=ticket.scope,
                player_id=ticket.player_id,
                action_key=ticket.action_key,
                limit=limit,
            )
            if not usage.allowed:
                raise PlayerQueryQuotaExceededError("额度结算冲突，请检查当日用量。")

    def check(
        self,
        *,
        actor: ActorRef,
        player_id: int,
        action_key: str,
        include_pending: bool = True,
    ) -> PlayerQueryQuotaDecision:
        if not self._config.enabled:
            return PlayerQueryQuotaDecision(allowed=True)
        if self._config.superuser_bypass and self._features.is_actor_superuser(actor):
            return PlayerQueryQuotaDecision(allowed=True)

        scope, storage_player_id, storage_action_key, limit = self._quota_key(
            actor=actor,
            player_id=player_id,
            action_key=action_key,
        )
        today = self._today()
        usage = self._store.status(
            local_date=today,
            actor=actor,
            scope=scope,
            player_id=storage_player_id,
            action_key=storage_action_key,
            limit=limit,
        )
        pending = (
            self._pending_count(
                actor, today, (scope, storage_player_id, storage_action_key)
            )
            if include_pending
            else 0
        )
        if usage.allowed and usage.used_count + pending < limit:
            return PlayerQueryQuotaDecision(allowed=True)
        return PlayerQueryQuotaDecision(
            allowed=False,
            message=self._exhausted_message(
                scope=scope,
                player_id=player_id,
                limit=usage.limit,
            ),
        )

    def consume(
        self,
        *,
        actor: ActorRef,
        player_id: int,
        action_key: str,
    ) -> PlayerQueryQuotaDecision:
        if not self._config.enabled:
            return PlayerQueryQuotaDecision(allowed=True)
        if self._config.superuser_bypass and self._features.is_actor_superuser(actor):
            return PlayerQueryQuotaDecision(allowed=True)

        scope, storage_player_id, storage_action_key, limit = self._quota_key(
            actor=actor,
            player_id=player_id,
            action_key=action_key,
        )
        today = self._today()
        pending = self._pending_count(
            actor, today, (scope, storage_player_id, storage_action_key)
        )
        usage = self._store.consume(
            local_date=today,
            actor=actor,
            scope=scope,
            player_id=storage_player_id,
            action_key=storage_action_key,
            limit=max(0, limit - pending),
        )
        if usage.allowed:
            return PlayerQueryQuotaDecision(allowed=True)
        return PlayerQueryQuotaDecision(
            allowed=False,
            message=self._exhausted_message(
                scope=scope,
                player_id=player_id,
                limit=limit,
            ),
        )

    def _exhausted_message(
        self, *, scope: PlayerQueryQuotaScope, player_id: int, limit: int
    ) -> str:
        message = _quota_exhausted_message(
            scope=scope,
            player_id=player_id,
            limit=limit,
            bound_default_daily_limit=self._config.bound_default_daily_limit,
        )
        if self._external_references is None:
            return message
        return self._external_references.append(message, SeerInfoReference.PLAYER_QUERY)

    def _quota_key(
        self,
        *,
        actor: ActorRef,
        player_id: int,
        action_key: str,
    ) -> tuple[PlayerQueryQuotaScope, int, str, int]:
        binding = self._bindings.get(actor)
        if binding.player_id is None:
            return (
                "unbound",
                0,
                "all",
                self._config.unbound_daily_limit,
            )
        if binding.player_id == player_id:
            return (
                "bound_default",
                0,
                "all",
                self._config.bound_default_daily_limit,
            )
        return (
            "bound_other",
            player_id,
            action_key,
            self._config.bound_other_daily_limit,
        )


def _now_cn() -> datetime:
    return datetime.now(TZ_CN)


def _quota_exhausted_message(
    *,
    scope: PlayerQueryQuotaScope,
    player_id: int,
    limit: int,
    bound_default_daily_limit: int,
) -> str:
    if scope == "bound_default":
        return (
            f"今日默认米米号实时数据查询额度已用完（{limit} 次）。"
            "仍可查看已有缓存；没有缓存的数据请明天再试。"
        )
    if scope == "bound_other":
        return (
            f"今日已实时查询过米米号 {player_id} 的这项数据。"
            "仍可查看已有缓存；没有缓存的数据请明天再试。"
        )
    message = (
        f"今日未绑定米米号的实时数据查询额度已用完（{limit} 次）。"
        "仍可查看已有缓存；没有缓存的数据请明天再试。"
    )
    if bound_default_daily_limit <= limit:
        return message
    return (
        f"{message}\n"
        "绑定默认米米号后，查询该米米号实时数据的每日额度可从 "
        f"{limit} 次提升至 {bound_default_daily_limit} 次。\n"
        "成功查询时可按提示设为默认米米号。"
    )
