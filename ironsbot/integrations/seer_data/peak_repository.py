# SPDX-License-Identifier: GPL-3.0-or-later
"""Read detached official peak-pool facts for Seer services and renderers."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Any, Literal, cast

from seerapi_models import (
    PeakExpertPoolORM,
    PeakPoolORM,
    PeakPoolVoteORM,
    PeakSeasonORM,
    PetORM,
)
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import selectinload
from sqlmodel import col, select

from ironsbot.core import time
from ironsbot.services.seer.data import (
    DataUnavailableError,
    PublishedDataIncompleteError,
)
from ironsbot.services.seer.peak import (
    MasterVoteRound,
    MasterVoteStatus,
    PeakPeriodTimes,
)
from ironsbot.services.seer.peak_modes import PeakType

from .master_vote_config import read_master_vote_config
from .published_time import local_published_datetime

if TYPE_CHECKING:
    from datetime import datetime

    from sqlmodel import Session

    from ironsbot.services.seer.data import SeerDataAccess, SeerDataReader
    from ironsbot.services.seer.peak import (
        PeakPetSnapshot,
        PeakPoolSnapshot,
        PeakRepository,
        PeakVoteSnapshot,
    )


class PublishedPeakRepository:
    def __init__(self, data: SeerDataReader) -> None:
        self._data = data

    def pools(self, *, expert: bool) -> tuple[PeakPoolSnapshot, ...]:
        with self._data.query(
            partial(load_peak_pool_snapshots, expert=expert)
        ) as pools:
            return pools

    def master_pools(self) -> tuple[PeakPoolSnapshot, ...]:
        with self._data.query(load_peak_master_pool_snapshots) as pools:
            return pools

    def votes(self) -> tuple[PeakVoteSnapshot, ...]:
        with self._data.query(load_peak_vote_snapshots) as votes:
            return votes

    def master_vote_round(self) -> MasterVoteRound | MasterVoteStatus:
        try:
            with self._data.query(load_peak_master_vote_round) as current:
                return current
        except SQLAlchemyError as error:
            raise DataUnavailableError("peak_master_vote") from error

    def require_current(self) -> None:
        # Render sessions lease a generation; standalone readers have no lease.
        require_current = getattr(self._data, "require_current", None)
        if require_current is not None:
            require_current()

    def period(
        self, *, monthly: bool, mode: PeakType = PeakType.STANDARD
    ) -> PeakPeriodTimes | None:
        with self._data.query(
            partial(load_peak_period_times, monthly=monthly, mode=mode)
        ) as period:
            return period

    def pets(self, pet_ids: set[int]) -> dict[int, PeakPetSnapshot]:
        with self._data.query(
            partial(load_peak_pet_snapshots, pet_ids=pet_ids)
        ) as pets:
            return pets

    def item_names(
        self,
        kind: Literal["suit", "title"],
        item_ids: set[int],
    ) -> dict[int, str]:
        data = cast("SeerDataAccess", self._data)
        getter = data.suit if kind == "suit" else data.title
        with data.get_many(getter, item_ids) as models:
            return {item_id: str(model.name) for item_id, model in models.items()}


def published_master_vote_round(
    repository: PeakRepository,
) -> MasterVoteRound | MasterVoteStatus:
    """Opt in using the rendering session's repository, never the global database."""
    return repository.master_vote_round()


def load_peak_master_vote_round(session: Session) -> MasterVoteRound | MasterVoteStatus:
    # A SAVEPOINT also pins SQLite reads in legacy transaction mode.
    with session.begin_nested():
        rounds = read_master_vote_config(session)
        if rounds is None:
            return MasterVoteStatus.UNPUBLISHED
        now = time.now(tz=time.TZ_CN)
        current = next((r for r in rounds if r.start_time <= now < r.end_time), None)
        if current is None:
            return MasterVoteStatus.INACTIVE
        ids = set(current.increase) | set(current.decrease)
        pets = load_peak_pet_snapshots(session, ids)
        if pets.keys() != ids:
            raise PublishedDataIncompleteError("peak_master_vote.pet")
        return MasterVoteRound(
            current.subkey,
            current.start_time,
            current.end_time,
            tuple(pets[i] for i in current.increase),
            tuple(pets[i] for i in current.decrease),
        )


def load_peak_pool_snapshots(
    session: Session,
    *,
    expert: bool,
) -> tuple[PeakPoolSnapshot, ...]:
    model = PeakExpertPoolORM if expert else PeakPoolORM
    from ironsbot.services.seer.peak import PeakPoolSnapshot

    return tuple(
        PeakPoolSnapshot(
            id=int(pool.id),
            count=int(pool.count),
            start_time=local_published_datetime(pool.start_time),
            end_time=local_published_datetime(pool.end_time),
            pets=tuple(_peak_pet_snapshot(pet) for pet in pool.pet),
        )
        for pool in session.exec(
            select(model).options(selectinload(cast("Any", model.pet)))
        )
    )


def load_peak_master_pool_snapshots(
    session: Session,
) -> tuple[PeakPoolSnapshot, ...]:
    """Read the producer-owned master-pool relation without duplicating its model."""

    from ironsbot.services.seer.peak import PeakPetSnapshot, PeakPoolSnapshot

    rows = session.execute(
        text(
            "SELECT pool.id, pool.cost, pool.start_time, pool.end_time, "
            "pet.id AS pet_id, pet.name AS pet_name, "
            "pet.resource_id, pet.type_id "
            "FROM peak_cost_pool AS pool "
            "LEFT JOIN pet ON pet.peak_cost_pool_id = pool.id "
            "ORDER BY pool.cost DESC, pool.id, pet.id"
        )
    ).mappings()
    grouped: dict[int, tuple[int, datetime, datetime, list[PeakPetSnapshot]]] = {}
    for row in rows:
        pool_id = int(row["id"])
        if pool_id not in grouped:
            grouped[pool_id] = (
                int(row["cost"]),
                local_published_datetime(str(row["start_time"])),
                local_published_datetime(str(row["end_time"])),
                [],
            )
        if row["pet_id"] is not None:
            grouped[pool_id][3].append(
                PeakPetSnapshot(
                    id=int(row["pet_id"]),
                    name=str(row["pet_name"]),
                    resource_id=int(row["resource_id"] or row["pet_id"]),
                    type_id=int(row["type_id"] or 0),
                )
            )
    return tuple(
        PeakPoolSnapshot(pool_id, cost, start_time, end_time, tuple(pets))
        for pool_id, (cost, start_time, end_time, pets) in grouped.items()
    )


def load_peak_vote_snapshots(session: Session) -> tuple[PeakVoteSnapshot, ...]:
    from ironsbot.services.seer.peak import PeakVoteSnapshot

    return tuple(
        PeakVoteSnapshot(
            id=int(vote.id),
            count=int(vote.count),
            subkey=int(vote.subkey),
            start_time=local_published_datetime(vote.start_time),
            end_time=local_published_datetime(vote.end_time),
            pets=tuple(_peak_pet_snapshot(pet) for pet in vote.pet),
        )
        for vote in session.exec(
            select(PeakPoolVoteORM).options(
                selectinload(cast("Any", PeakPoolVoteORM.pet))
            )
        )
    )


def load_peak_period_times(
    session: Session,
    *,
    monthly: bool,
    mode: PeakType = PeakType.STANDARD,
) -> PeakPeriodTimes | None:
    if monthly:
        if mode is PeakType.MASTER:
            return load_peak_cost_pool_period_times(session)
        pool = session.exec(select(PeakExpertPoolORM)).first()
        return (
            None
            if pool is None
            else PeakPeriodTimes(
                local_published_datetime(pool.start_time),
                local_published_datetime(pool.end_time),
            )
        )
    season = session.get(PeakSeasonORM, 1)
    if season is None:
        return None
    return PeakPeriodTimes(
        local_published_datetime(season.start_time),
        local_published_datetime(season.end_time),
    )


def load_peak_cost_pool_period_times(session: Session) -> PeakPeriodTimes | None:
    """The cost pool is a rotation period, not a separate peak season."""
    row = session.execute(
        text(
            "SELECT start_time, end_time FROM peak_cost_pool "
            "ORDER BY start_time DESC LIMIT 1"
        )
    ).first()
    if row is None:
        return None
    return PeakPeriodTimes(
        local_published_datetime(str(row[0])),
        local_published_datetime(str(row[1])),
    )


def load_peak_pet_snapshots(
    session: Session, pet_ids: set[int]
) -> dict[int, PeakPetSnapshot]:
    """Read and detach only the pets requested by the online ranking."""
    if not pet_ids:
        return {}
    return {
        int(pet.id): _peak_pet_snapshot(pet)
        for pet in session.exec(select(PetORM).where(col(PetORM.id).in_(pet_ids)))
    }


def _peak_pet_snapshot(pet: PetORM) -> PeakPetSnapshot:
    from ironsbot.services.seer.peak import PeakPetSnapshot

    return PeakPetSnapshot(
        id=int(pet.id),
        name=str(pet.name),
        resource_id=int(pet.resource_id),
        type_id=int(pet.type_id),
    )
