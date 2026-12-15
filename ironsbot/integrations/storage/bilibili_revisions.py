# SPDX-License-Identifier: MIT
"""Transactional revision snapshots and outbox, sharing the delivery database."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ironsbot.core.project_defaults import default_value
from ironsbot.integrations.storage.sqlite import SqliteDatabase
from ironsbot.services.bilibili.parser import dynamic_content
from ironsbot.services.bilibili.revisions import (
    FIRST_DELIVERY_RETENTION,
    REVISION_META,
    REVISION_RETENTION,
    clean_revision,
    complete_revision,
    media_changed,
    visible_signature,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path


@dataclass(frozen=True, slots=True)
class SqliteBiliRevisionStore:
    path: Path

    def __post_init__(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with SqliteDatabase(self.path).connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS dynamic_revision_heads (
                    id TEXT PRIMARY KEY, uid INTEGER NOT NULL, pub_ts REAL NOT NULL,
                    sequence INTEGER NOT NULL, signature TEXT NOT NULL,
                    item TEXT NOT NULL, delivery_key TEXT NOT NULL,
                    checked REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS dynamic_revision_events (
                    key TEXT PRIMARY KEY, source_id TEXT NOT NULL,
                    pub_ts REAL NOT NULL, item TEXT NOT NULL,
                    registered INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS dynamic_revision_seeds (
                    id TEXT PRIMARY KEY);
            """)
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='dynamic_revision_scope'"
            ).fetchone():
                # Do not re-open an unregistered event that expired under the old TTL.
                db.execute(
                    "UPDATE dynamic_revision_events SET registered=1 "
                    "WHERE registered=0 AND pub_ts<=?",
                    (time.time() - FIRST_DELIVERY_RETENTION,),
                )
                db.execute(
                    "CREATE TABLE dynamic_revision_scope(uid INTEGER PRIMARY KEY)"
                )
                db.execute(
                    "INSERT INTO dynamic_revision_scope "
                    "SELECT DISTINCT uid FROM dynamic_revision_heads"
                )

    def sync_uids(self, uids: set[int]) -> None:
        """Removal invalidates edits; re-adding must not reuse an old sequence."""
        with SqliteDatabase(self.path).connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = {
                row[0] for row in db.execute("SELECT uid FROM dynamic_revision_scope")
            }
            if uids == previous:
                return
            removed = previous - uids
            db.executemany(
                "DELETE FROM dynamic_revision_scope WHERE uid=?",
                [(uid,) for uid in removed],
            )
            db.executemany(
                "INSERT INTO dynamic_revision_scope VALUES (?)",
                [(uid,) for uid in uids - previous],
            )
            if not removed:
                return
            db.execute(
                "INSERT OR IGNORE INTO dynamic_revision_seeds "
                "SELECT id FROM dynamic_revision_heads "
                "WHERE uid NOT IN (SELECT uid FROM dynamic_revision_scope)"
            )
            db.execute(
                "UPDATE dynamic_revision_events SET registered=1 "
                "WHERE registered=0 AND source_id IN "
                "(SELECT id FROM dynamic_revision_heads "
                "WHERE uid NOT IN (SELECT uid FROM dynamic_revision_scope))"
            )
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='stages'").fetchone():
                # Preserve in-flight receipts; even a late retryable failure must
                # not reopen this edit when the publisher is added back.
                db.execute(
                    "CREATE TABLE IF NOT EXISTS "
                    "dynamic_revoked_edits(id TEXT PRIMARY KEY)"
                )
                db.execute(
                    "INSERT OR IGNORE INTO dynamic_revoked_edits "
                    "SELECT id FROM deliveries WHERE json_extract(payload,"
                    "'$.item._ironsbot_edit.key')=id AND json_extract(payload,'$.uid') "
                    "NOT IN (SELECT uid FROM dynamic_revision_scope)"
                )
                db.execute(
                    "UPDATE stages SET state='skipped' "
                    "WHERE state IN ('pending','waiting','retry') AND dynamic_id IN "
                    "(SELECT id FROM dynamic_revoked_edits)"
                )

    def observe(
        self,
        item: dict[str, Any],
        pub_ts: int,
        uid: int,
        *,
        clock: float | None = None,
        baseline_only: bool = False,
    ) -> str | None:
        now = time.time() if clock is None else clock
        if (
            not 0 <= now - pub_ts < REVISION_RETENTION
            or not complete_revision(item)
            or not (source_id := str(item.get("id_str", "")))
        ):
            return None
        item = clean_revision(item)
        signature = visible_signature(item)
        with SqliteDatabase(self.path).connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT sequence,signature,item,delivery_key,uid,pub_ts "
                "FROM dynamic_revision_heads WHERE id=?",
                (source_id,),
            ).fetchone()
            if previous is not None and baseline_only:
                return None
            if previous is not None and (previous[4] != uid or previous[5] != pub_ts):
                return None
            seeded = (
                db.execute(
                    "DELETE FROM dynamic_revision_seeds WHERE id=?", (source_id,)
                ).rowcount
                > 0
            )
            if baseline_only:
                db.execute(
                    "INSERT INTO dynamic_revision_seeds VALUES (?)", (source_id,)
                )
            if previous is not None and previous[1] == signature:
                # A repeated feed summary is not a fresh detail check. Only due()
                # advances review priority for an otherwise unchanged snapshot.
                return None
            changed = previous is not None and not seeded
            sequence = previous[0] if previous is not None else 0
            key = previous[3] if previous is not None else source_id
            if changed:
                sequence += 1
                key = f"{source_id}:edit:{sequence}"
                before = json.loads(previous[2])
                edited = {
                    **item,
                    REVISION_META: {
                        "key": key,
                        "previous_key": previous[3],
                        "before": before,
                        "text_changed": dynamic_content(before).replace("\r\n", "\n")
                        != dynamic_content(item).replace("\r\n", "\n"),
                        "images_changed": media_changed(before, item),
                        "observed_at": now,
                        "sequence": sequence,
                        "published_at": pub_ts,
                    },
                }
                db.execute(
                    "INSERT INTO dynamic_revision_events VALUES (?,?,?,?,0)",
                    (key, source_id, pub_ts, json.dumps(edited)),
                )
            db.execute(
                "INSERT OR REPLACE INTO dynamic_revision_heads "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    source_id,
                    uid,
                    pub_ts,
                    sequence,
                    signature,
                    json.dumps(item),
                    key,
                    now,
                ),
            )
            return key if changed else None

    def pending(self, *, clock: float | None = None) -> list[dict[str, Any]]:
        now = time.time() if clock is None else clock
        with SqliteDatabase(self.path).connect() as db:
            return [
                json.loads(row[0])
                for row in db.execute(
                    "SELECT item FROM dynamic_revision_events "
                    "WHERE registered=0 AND pub_ts>? ORDER BY rowid",
                    (now - REVISION_RETENTION,),
                )
            ]

    def acknowledge(self, key: str) -> None:
        with SqliteDatabase(self.path).connect() as db:
            db.execute(
                "UPDATE dynamic_revision_events SET registered=1 WHERE key=?", (key,)
            )

    def due(
        self,
        excluded: set[str],
        *,
        clock: float | None = None,
        limits: Mapping[int, int] | None = None,
    ) -> list[tuple[str, int]]:
        now = time.time() if clock is None else clock
        with SqliteDatabase(self.path).connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT id,uid FROM dynamic_revision_heads "
                "WHERE pub_ts>? AND pub_ts<=? "
                "ORDER BY checked,id",
                (now - REVISION_RETENTION, now),
            )
            remaining = dict(limits) if limits is not None else {}
            selected: list[tuple[str, int]] = []
            for source_id, uid in rows:
                if source_id in excluded:
                    continue
                if limits is None and uid not in remaining:
                    remaining[uid] = default_value("bilibili.edits.limit_per_uid")
                if remaining.get(uid, 0) > 0:
                    selected.append((source_id, uid))
                    remaining[uid] -= 1
            db.executemany(
                "UPDATE dynamic_revision_heads SET checked=? WHERE id=?",
                [(now, source_id) for source_id, _uid in selected],
            )
            return selected

    def prune(self, *, clock: float | None = None) -> None:
        now = time.time() if clock is None else clock
        with SqliteDatabase(self.path).connect() as db:
            for table in ("dynamic_revision_heads", "dynamic_revision_events"):
                db.execute(
                    f"DELETE FROM {table} WHERE pub_ts<=?", (now - REVISION_RETENTION,)
                )
            db.execute(
                "DELETE FROM dynamic_revision_seeds "
                "WHERE id NOT IN (SELECT id FROM dynamic_revision_heads)"
            )
