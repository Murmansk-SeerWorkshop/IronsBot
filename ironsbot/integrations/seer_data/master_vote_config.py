# SPDX-License-Identifier: GPL-3.0-or-later
"""Validate the optional master vote projection against its ConfigPackage rows."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from itertools import pairwise
from typing import TYPE_CHECKING, Any

from sqlalchemy import text

from ironsbot.services.seer.data import PublishedDataIncompleteError

from .published_time import local_published_datetime

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sqlalchemy.engine import RowMapping
    from sqlmodel import Session

_SOURCE = "peak_master_vote_source"
_UINT_MAX = (1 << 32) - 1


@dataclass(frozen=True, slots=True)
class MasterVoteConfig:
    subkey: int
    start_time: datetime
    end_time: datetime
    increase: tuple[int, ...]
    decrease: tuple[int, ...]


def _invalid() -> PublishedDataIncompleteError:
    return PublishedDataIncompleteError("peak_master_vote")


def _source_rows(
    metadata: Mapping[str, str],
) -> dict[tuple[int, int], dict[str, Any]]:
    marker = json.loads(metadata[_SOURCE])
    if (
        not isinstance(marker, dict)
        or type(marker.get("schema_version")) is not int
        or marker["schema_version"] != 1
        or not metadata.get("config_package_version")
        or not metadata.get("config_bundle_url")
        or marker.get("config_version") != metadata["config_package_version"]
        or marker.get("source") != metadata["config_bundle_url"]
        or not isinstance(marker.get("rows"), list)
    ):
        raise _invalid()
    rows = marker["rows"]
    raw = json.dumps(
        rows, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )
    if sha256(raw.encode()).hexdigest() != marker.get("sha256"):
        raise _invalid()
    indexed = {}
    fields = ("id", "subkey", "type", "time1", "time2", "votenumber")
    for row in rows:
        if not isinstance(row, dict) or any(
            type(row.get(k)) is not int for k in fields
        ):
            raise _invalid()
        key = row["subkey"], row["type"]
        if key in indexed:
            raise _invalid()
        indexed[key] = row
    return indexed


def _utc_text(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S.%f"
    )


def _candidates(row: RowMapping, source: Mapping[str, Any]) -> tuple[int, ...]:
    ids = json.loads(row["candidate_ids_json"])
    if (
        not isinstance(ids, list)
        or not ids
        or any(type(i) is not int or not 0 < i <= _UINT_MAX for i in ids)
        or len(ids) != len(set(ids))
        or ";".join(map(str, ids)) != source.get("votepet")
    ):
        raise _invalid()
    if (
        any(type(row[k]) is not int for k in ("id", "type", "subkey", "vote_number"))
        or row["id"] != source["id"]
        or row["id"] <= 0
        or not 0 < row["subkey"] <= _UINT_MAX
        or row["type"] not in (1, 2)
        or row["vote_number"] != source["votenumber"]
        or row["vote_number"] < 0
        or not 0 < source["time1"] < source["time2"]
        or row["start_time"] != _utc_text(source["time1"])
        or row["end_time"] != _utc_text(source["time2"])
    ):
        raise _invalid()
    return tuple(ids)


def _rounds(
    session: Session, metadata: Mapping[str, str]
) -> tuple[MasterVoteConfig, ...]:
    sources = _source_rows(metadata)
    groups: dict[int, dict[int, tuple[int, ...]]] = {}
    windows: dict[int, tuple[str, str]] = {}
    rows = session.execute(
        text(
            "SELECT id, subkey, type, start_time, end_time, candidate_ids_json, "
            "vote_number FROM peak_master_vote"
        )
    ).mappings()
    for row in rows:
        key, kind = row["subkey"], row["type"]
        window = row["start_time"], row["end_time"]
        source = sources.pop((key, kind), None)
        if source is None or windows.setdefault(key, window) != window:
            raise _invalid()
        groups.setdefault(key, {})[kind] = _candidates(row, source)
    if sources or any(set(pair) != {1, 2} for pair in groups.values()):
        raise _invalid()
    rounds = tuple(
        MasterVoteConfig(
            key,
            local_published_datetime(start),
            local_published_datetime(end),
            groups[key][1],
            groups[key][2],
        )
        for key, (start, end) in sorted(windows.items(), key=lambda item: item[1])
    )
    if any(left.end_time > right.start_time for left, right in pairwise(rounds)):
        raise _invalid()
    return rounds


def read_master_vote_config(session: Session) -> tuple[MasterVoteConfig, ...] | None:
    """None means unpublished; only a verified empty projection returns ()."""
    tables = session.execute(
        text(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('peak_master_vote', 'seerapi_metadata')"
        )
    ).scalars()
    if set(tables) != {"peak_master_vote", "seerapi_metadata"}:
        return None
    metadata = dict(
        session.execute(
            text(
                "SELECT key, value FROM seerapi_metadata WHERE key IN "
                "('peak_master_vote_source', 'config_package_version', "
                "'config_bundle_url')"
            )
        )
        .tuples()
        .all()
    )
    if _SOURCE not in metadata:
        return None
    try:
        return _rounds(session, metadata)
    except (TypeError, ValueError, OverflowError, OSError, RecursionError) as error:
        raise _invalid() from error
