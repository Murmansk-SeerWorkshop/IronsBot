# SPDX-License-Identifier: MIT
from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

import ironsbot.platform_state_migration as migration
from ironsbot.core.platform import ActorRef, ConversationRef, Platform
from ironsbot.integrations.storage import platform_state_platform_copy as platform_copy
from ironsbot.integrations.storage import platform_state_schema as schema
from ironsbot.integrations.storage.identity_links import (
    OfficialIdentity,
    SqliteIdentityLinkStore,
)
from ironsbot.integrations.storage.player_bindings import SqlitePlayerBindingStore
from ironsbot.integrations.storage.sqlite import SqliteMigrationError
from ironsbot.platform_state_migration import (
    PlatformStateMigrationError,
    migrate_platform_state_identities,
)
from ironsbot.services.identity_principals import (
    default_actor_principal,
    default_conversation_principal,
)
from ironsbot.state_migration_cli import main as state_migration_main

_OLD_PLAYER_ID = 90001
_NEW_PLAYER_ID = 90002


@pytest.mark.parametrize("conflict", [False, True])
def test_marked_member_owners_across_groups(tmp_path: Path, *, conflict: bool) -> None:
    migrate_platform_state_identities(data_root=tmp_path, apply=True)
    paths = migration.platform_state_paths(tmp_path)
    old = '["qq_official","app","member","id","group-a"]'
    new = '["app","id"]'
    actor = ActorRef(Platform.QQ_OFFICIAL, "id", "member", "group-b", "app")
    assert default_actor_principal(actor).id == new
    assert actor.scope_id == "group-b"
    with closing(sqlite3.connect(paths.qq_state)) as db, db:
        insert = (
            "INSERT INTO player_bindings "
            "(principal_kind,principal_id,player_id,created_at,updated_at) "
            "VALUES ('official_endpoint',?,?,'a','a')"
        )
        db.execute(insert, (old, _OLD_PLAYER_ID))
        if conflict:
            db.execute(insert, (new, _NEW_PLAYER_ID))
    before = [p.read_bytes() for p in paths.targets]
    if conflict:
        for apply in (False, True):
            with pytest.raises(PlatformStateMigrationError, match="collision"):
                migrate_platform_state_identities(data_root=tmp_path, apply=apply)
        assert [p.read_bytes() for p in paths.targets] == before
        return
    assert not migrate_platform_state_identities(data_root=tmp_path).already_migrated
    assert [p.read_bytes() for p in paths.targets] == before
    applied = migrate_platform_state_identities(data_root=tmp_path, apply=True)
    assert applied.applied and applied.backup_path is not None
    with closing(sqlite3.connect(paths.qq_state)) as db:
        assert db.execute(
            "SELECT principal_id,player_id FROM player_bindings"
        ).fetchall() == [(new, _OLD_PLAYER_ID)]
    assert migrate_platform_state_identities(data_root=tmp_path).already_migrated


def test_memory_only_upgrade_preserves_delivery_scope(tmp_path: Path) -> None:
    migrate_platform_state_identities(data_root=tmp_path, apply=True)
    path = migration.platform_state_paths(tmp_path).ai_memory
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "INSERT INTO messages VALUES (NULL,'official_endpoint',?,'session',"
            "'qq_official','app','group','original','user','test',1)",
            ('["qq_official","app","member","id","original"]',),
        )
    assert not migrate_platform_state_identities(data_root=tmp_path).already_migrated
    assert migrate_platform_state_identities(data_root=tmp_path, apply=True).applied
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(
            "SELECT principal_id,conversation_id,content FROM messages"
        ).fetchall() == [('["app","id"]', "original", "test")]
    assert migrate_platform_state_identities(data_root=tmp_path).already_migrated


class SimulatedInterruptionError(RuntimeError):
    """Raised by the migration test to emulate an interrupted build."""


def _execute(path: Path, statements: tuple[str, ...]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        for statement in statements:
            connection.execute(statement)
        connection.commit()


@pytest.mark.parametrize("apply", [False, True])
def test_offline_conflicts_report_all_tables_before_any_writes(
    tmp_path: Path, *, apply: bool
) -> None:
    path = tmp_path / "state/qq_state.sqlite"
    _execute(
        path,
        (
            "CREATE TABLE player_bindings(actor_platform,actor_account_id,actor_id)",
            "INSERT INTO player_bindings VALUES "
            "('onebot','a','123456'),('onebot','b','123456')",
            "CREATE TABLE group_rank_display_limits(conversation_platform,"
            "conversation_account_id,conversation_kind,conversation_id)",
            "INSERT INTO group_rank_display_limits VALUES "
            "('onebot','a','group','123456'),('onebot','b','group','123456')",
        ),
    )
    before = path.read_bytes()
    with pytest.raises(PlatformStateMigrationError, match="归属冲突") as exc:
        migrate_platform_state_identities(data_root=tmp_path, apply=apply)
    assert "player_bindings: rowid=1,2" in str(exc.value)
    assert "group_rank_display_limits: rowid=1,2" in str(exc.value)
    assert "123456" not in str(exc.value)
    assert path.read_bytes() == before


@pytest.mark.parametrize("platform", ["onebot", "qq_official"])
def test_migration_preserves_existing_delivery_accounts(
    tmp_path: Path, platform: str
) -> None:
    path = tmp_path / "state/qq_state.sqlite"
    _execute(
        path,
        (
            "CREATE TABLE push_unsubscriptions(conversation_platform,"
            "conversation_account_id, conversation_kind, conversation_id,"
            "subscription_key, feature, created_at)",
            "INSERT INTO push_unsubscriptions VALUES "
            f"('{platform}','a','private','1001','daily','news','old'),"
            f"('{platform}','b','private','1002','weekly','news','old')",
        ),
    )
    migrate_platform_state_identities(
        data_root=tmp_path, qq_official_account_id="fallback", apply=True
    )
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT conversation_id, conversation_account_id "
            "FROM push_unsubscriptions ORDER BY conversation_id"
        ).fetchall() == [("1001", "a"), ("1002", "b")]


def test_mention_collision_uses_source_group_not_mentioned_actor(
    tmp_path: Path,
) -> None:
    path = tmp_path / "state.sqlite"
    _execute(
        path,
        (
            "CREATE TABLE team_resource_subscription_mentions("
            "conversation_platform,conversation_account_id,conversation_kind,conversation_id,"
            "team_id,actor_platform,actor_account_id,actor_kind,actor_id,actor_scope_id)",
            "INSERT INTO team_resource_subscription_mentions VALUES "
            "('onebot','a','group','1001',1,'onebot','','user','42',''),"
            "('onebot','b','group','1002',1,'onebot','','user','42','')",
        ),
    )
    migration._reject_principal_collisions(path)
    _execute(
        path, ("UPDATE team_resource_subscription_mentions SET conversation_id='1001'",)
    )
    with pytest.raises(
        PlatformStateMigrationError,
        match="team_resource_subscription_mentions: rowid=1,2",
    ):
        migration._reject_principal_collisions(path)


def test_principal_preflight_preserves_distinct_business_keys(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite"
    _execute(
        path,
        (
            "CREATE TABLE player_query_usage(actor_platform,actor_account_id,actor_id,"
            "local_date,scope,player_id,action_key)",
            "INSERT INTO player_query_usage VALUES "
            "('onebot','a','1','today','bound',1,'a'),"
            "('onebot','b','1','today','bound',1,'b')",
            "CREATE TABLE team_resource_private_subscriptions("
            "actor_platform,actor_account_id,actor_id,team_id)",
            "INSERT INTO team_resource_private_subscriptions VALUES "
            "('onebot','a','1',1),('onebot','b','1',2),"
            "('qq_official','a','1',1),('qq_official','b','1',1)",
        ),
    )
    migration._reject_principal_collisions(path)
    _execute(path, ("UPDATE team_resource_private_subscriptions SET team_id=1",))
    with pytest.raises(
        PlatformStateMigrationError, match="private_subscriptions: rowid=1,2"
    ):
        migration._reject_principal_collisions(path)


def _seed_legacy_platform_state(root: Path) -> None:
    _execute(
        root / "state/qq_state.sqlite",
        (
            """
            CREATE TABLE player_bindings (
                qq_user_id INTEGER PRIMARY KEY, player_id INTEGER, player_nick TEXT,
                choice_completed INTEGER NOT NULL, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL, last_changed_at TEXT
            )
            """,
            """
            INSERT INTO player_bindings VALUES (
                1001, 90001, '示例玩家', 1, '2026-01-01T00:00:00Z',
                '2026-01-02T00:00:00Z', '2026-01-02T00:00:00Z'
            )
            """,
            """
            CREATE TABLE player_query_usage (
                local_date TEXT, qq_user_id INTEGER, scope TEXT, player_id INTEGER,
                action_key TEXT, usage_count INTEGER, updated_at TEXT
            )
            """,
            """
            INSERT INTO player_query_usage VALUES (
                '2026-08-04', 1001, 'bound_default', 0, 'all', 2,
                '2026-08-04T00:00:00Z'
            )
            """,
            """
            CREATE TABLE lucky_skin_watch_preferences (
                qq_user_id INTEGER PRIMARY KEY, skin_ids_json TEXT,
                initialized_at TEXT, updated_at TEXT
            )
            """,
            """
            INSERT INTO lucky_skin_watch_preferences VALUES (
                1001, '[1400538]', '2026-08-04T00:00:00Z', '2026-08-04T00:00:00Z'
            )
            """,
            """
            CREATE TABLE push_unsubscriptions (
                target_type TEXT, target_id INTEGER, subscription_key TEXT,
                feature TEXT, created_at TEXT
            )
            """,
            """
            INSERT INTO push_unsubscriptions VALUES (
                'private', 1001, 'daily', 'feature', '2026-08-04T00:00:00Z'
            )
            """,
            """
            CREATE TABLE push_time_preferences (
                target_type TEXT, target_id INTEGER, subscription_key TEXT,
                preference_type TEXT, value TEXT, updated_at TEXT
            )
            """,
            """
            INSERT INTO push_time_preferences VALUES (
                'group', 2001, 'daily', 'cron_time', '23:00', '2026-08-04T00:00:00Z'
            )
            """,
            """
            CREATE TABLE push_daily_hints (
                target_type TEXT, target_id INTEGER, hint_key TEXT,
                delivered_on TEXT, updated_at TEXT
            )
            """,
            """
            INSERT INTO push_daily_hints VALUES (
                'private', 1001, 'hint', '2026-08-04', '2026-08-04T00:00:00Z'
            )
            """,
            """
            CREATE TABLE bili_push_preferences (
                target_type TEXT, target_id INTEGER, uid INTEGER, mode TEXT,
                updated_at TEXT
            )
            """,
            """
            INSERT INTO bili_push_preferences VALUES (
                'group', 2001, 123, 'full', '2026-08-04T00:00:00Z'
            )
            """,
            """
            CREATE TABLE bili_push_category_preferences (
                target_type TEXT, target_id INTEGER, uid INTEGER,
                category TEXT, muted INTEGER, updated_at TEXT
            )
            """,
            """
            INSERT INTO bili_push_category_preferences VALUES (
                'group', 2001, 123, 'lottery', 1,
                '2026-08-04T00:00:00Z'
            )
            """,
            """
            CREATE TABLE group_rank_display_limits (
                group_id INTEGER PRIMARY KEY, display_limit INTEGER,
                updated_at TEXT, updated_by INTEGER
            )
            """,
            """
            INSERT INTO group_rank_display_limits VALUES (
                2001, 50, '2026-08-04T00:00:00Z', 1001
            )
            """,
            """
            CREATE TABLE team_resource_subscriptions (
                group_id INTEGER, team_id INTEGER, team_name TEXT, threshold INTEGER,
                at_user_ids TEXT, created_by INTEGER, updated_by INTEGER,
                created_at TEXT, updated_at TEXT
            )
            """,
            """
            INSERT INTO team_resource_subscriptions VALUES (
                2001, 3001, '示例战队', 1000, '1001,1002,1001', 1001, 1002,
                '2026-08-04T00:00:00Z', '2026-08-04T00:00:00Z'
            )
            """,
            """
            CREATE TABLE team_resource_private_subscriptions (
                user_id INTEGER, team_id INTEGER, team_name TEXT, threshold INTEGER,
                created_at TEXT, updated_at TEXT
            )
            """,
            """
            INSERT INTO team_resource_private_subscriptions VALUES (
                1001, 3001, '示例战队', 1000,
                '2026-08-04T00:00:00Z', '2026-08-04T00:00:00Z'
            )
            """,
            """
            CREATE TABLE team_resource_subscription_prompts (
                group_id INTEGER, team_id INTEGER, team_name TEXT, prompted_by INTEGER,
                prompted_at TEXT, handled_by INTEGER, handled_at TEXT, accepted INTEGER
            )
            """,
            """
            INSERT INTO team_resource_subscription_prompts VALUES (
                2001, 3001, '示例战队', 1001, '2026-08-04T00:00:00Z', 1002,
                '2026-08-04T00:01:00Z', 1
            )
            """,
        ),
    )
    _execute(
        root / "state/runtime_state.sqlite",
        (
            """
            CREATE TABLE pending_team_audit_reminders (
                group_id INTEGER, user_id INTEGER, joined_at TEXT,
                remind_at TEXT, step INTEGER
            )
            """,
            """
            INSERT INTO pending_team_audit_reminders VALUES (
                2001, 1001, '2026-08-04T00:00:00Z', '2026-08-05T00:00:00Z', 1
            )
            """,
            """
            CREATE TABLE sent_activity_reminders (
                activity_id INTEGER PRIMARY KEY, sent_at TEXT
            )
            """,
            "INSERT INTO sent_activity_reminders VALUES (1, '2026-08-04T00:00:00Z')",
        ),
    )
    _execute(
        root / "ai_chat/memory.sqlite",
        (
            """
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY, user_id INTEGER, session_key TEXT,
                chat_scope TEXT, chat_id INTEGER, role TEXT, content TEXT,
                created_at REAL
            )
            """,
            """
            INSERT INTO messages VALUES (
                1, 1001, 'session', 'private', 1001, 'user', '你好', 1.0
            )
            """,
        ),
    )


def _seed_accountless_qq_official_state(root: Path) -> None:
    marker = """
        CREATE TABLE ironsbot_platform_identity_migration (
            version INTEGER NOT NULL, migrated_at TEXT NOT NULL
        )
    """
    metadata = """
        CREATE TABLE ironsbot_schema_migrations (
            namespace TEXT PRIMARY KEY, version INTEGER NOT NULL,
            updated_at TEXT NOT NULL
        )
    """
    _execute(
        root / "state/qq_state.sqlite",
        (
            marker,
            metadata,
            "INSERT INTO ironsbot_platform_identity_migration VALUES (1, 'old')",
            "INSERT INTO ironsbot_schema_migrations VALUES "
            "('player_bindings', 1, 'old')",
            "INSERT INTO ironsbot_schema_migrations VALUES "
            "('team_resources', 1, 'old')",
            """
            CREATE TABLE player_bindings (
                actor_platform TEXT NOT NULL, actor_kind TEXT NOT NULL,
                actor_id TEXT NOT NULL, actor_scope_id TEXT NOT NULL DEFAULT '',
                player_id INTEGER, player_nick TEXT,
                choice_completed INTEGER NOT NULL DEFAULT 0,
                last_changed_at TEXT, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (actor_platform, actor_kind, actor_id, actor_scope_id)
            )
            """,
            """
            INSERT INTO player_bindings VALUES (
                'qq_official', 'user', 'same-openid', '', 90001, '旧机器人',
                1, NULL, 'old', 'old'
            )
            """,
            """
            CREATE TABLE team_resource_subscriptions (
                conversation_platform TEXT NOT NULL,
                conversation_kind TEXT NOT NULL, conversation_id TEXT NOT NULL,
                team_id INTEGER NOT NULL, team_name TEXT NOT NULL,
                threshold INTEGER NOT NULL, created_by_platform TEXT NOT NULL,
                created_by_kind TEXT NOT NULL, created_by_id TEXT NOT NULL,
                created_by_scope_id TEXT NOT NULL, updated_by_platform TEXT NOT NULL,
                updated_by_kind TEXT NOT NULL, updated_by_id TEXT NOT NULL,
                updated_by_scope_id TEXT NOT NULL, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            INSERT INTO team_resource_subscriptions VALUES (
                'qq_official', 'group', 'same-group-openid', 3001, '示例战队',
                1000, 'qq_official', 'user', 'same-openid', '',
                'qq_official', 'user', 'same-openid', '', 'old', 'old'
            )
            """,
            """
            CREATE TABLE team_resource_subscription_mentions (
                conversation_platform TEXT NOT NULL,
                conversation_kind TEXT NOT NULL, conversation_id TEXT NOT NULL,
                team_id INTEGER NOT NULL, actor_platform TEXT NOT NULL,
                actor_kind TEXT NOT NULL, actor_id TEXT NOT NULL,
                actor_scope_id TEXT NOT NULL, position INTEGER NOT NULL
            )
            """,
            """
            INSERT INTO team_resource_subscription_mentions VALUES (
                'qq_official', 'group', 'same-group-openid', 3001,
                'qq_official', 'user', 'same-openid', '', 0
            )
            """,
        ),
    )
    _execute(
        root / "state/runtime_state.sqlite",
        (
            marker,
            metadata,
            "INSERT INTO ironsbot_platform_identity_migration VALUES (1, 'old')",
            "INSERT INTO ironsbot_schema_migrations VALUES ('team_audit', 1, 'old')",
            """
            CREATE TABLE pending_team_audit_reminders (
                conversation_platform TEXT NOT NULL,
                conversation_kind TEXT NOT NULL, conversation_id TEXT NOT NULL,
                actor_platform TEXT NOT NULL, actor_kind TEXT NOT NULL,
                actor_id TEXT NOT NULL, actor_scope_id TEXT NOT NULL,
                joined_at TEXT NOT NULL, remind_at TEXT NOT NULL,
                step INTEGER NOT NULL
            )
            """,
            """
            INSERT INTO pending_team_audit_reminders VALUES (
                'qq_official', 'group', 'same-group-openid', 'qq_official',
                'member', 'same-openid', 'same-group-openid', 'old', 'old', 1
            )
            """,
        ),
    )
    _execute(
        root / "ai_chat/memory.sqlite",
        (
            marker,
            metadata,
            "INSERT INTO ironsbot_platform_identity_migration VALUES (1, 'old')",
            "INSERT INTO ironsbot_schema_migrations VALUES ('ai_memory', 1, 'old')",
            """
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY, actor_platform TEXT NOT NULL,
                actor_kind TEXT NOT NULL, actor_id TEXT NOT NULL,
                actor_scope_id TEXT NOT NULL, session_key TEXT NOT NULL,
                conversation_platform TEXT NOT NULL,
                conversation_kind TEXT NOT NULL, conversation_id TEXT NOT NULL,
                role TEXT NOT NULL, content TEXT NOT NULL, created_at REAL NOT NULL
            )
            """,
            """
            INSERT INTO messages VALUES (
                1, 'qq_official', 'user', 'same-openid', '', 'session',
                'qq_official', 'private', 'same-openid', 'user', 'hello', 1.0
            )
            """,
        ),
    )


@pytest.mark.parametrize("sidecars", ["none", "wal", "wal-shm"])
def test_preflight_preserves_wal_bundle(tmp_path: Path, sidecars: str) -> None:
    root = tmp_path / "data"
    _seed_legacy_platform_state(root)
    path = root / "state/qq_state.sqlite"
    pending = sidecars != "none"
    bundle: dict[Path, bytes] = {}
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        if pending:
            db.execute("DELETE FROM player_bindings")
            db.commit()
            for suffix in ("", "-wal", "-shm"):
                if suffix == "-shm" and sidecars == "wal":
                    continue
                file = Path(f"{path}{suffix}")
                bundle[file] = file.read_bytes()
    for file, data in bundle.items():
        file.write_bytes(data)

    def snapshot() -> dict[Path, tuple[int, bytes]]:
        return {
            file: (file.stat().st_mtime_ns, file.read_bytes())
            for file in root.rglob("*")
            if file.is_file()
        }

    before = snapshot()
    result = migrate_platform_state_identities(data_root=root)
    assert result.migrated_rows.get("player_bindings", 0) == int(not pending)
    after = snapshot()
    assert after.keys() == before.keys()
    assert after == before


def test_platform_state_migration_dry_run_is_read_only(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    _seed_legacy_platform_state(data_root)

    result = migrate_platform_state_identities(data_root=data_root)

    assert not result.applied
    assert not result.already_migrated
    assert result.migrated_rows["player_bindings"] == 1
    with sqlite3.connect(data_root / "state/qq_state.sqlite") as connection:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(player_bindings)")
        }
    assert "qq_user_id" in columns
    assert "actor_id" not in columns
    assert not list(data_root.glob("platform-identity-migration-backups/*"))


@pytest.mark.parametrize("version", [3, 4])
def test_marked_preferences_upgrade_only_offline(tmp_path: Path, version: int) -> None:
    _seed_legacy_platform_state(tmp_path)
    migrate_platform_state_identities(data_root=tmp_path, apply=True)
    path = tmp_path / "state/qq_state.sqlite"
    with sqlite3.connect(path) as db:
        db.execute(
            "DELETE FROM bili_push_category_preferences WHERE category='winning'"
        )
        db.execute(
            "UPDATE ironsbot_schema_migrations SET version=? "
            "WHERE namespace='bilibili_preferences'",
            (version,),
        )
        db.execute("CREATE TABLE unrelated (value TEXT)")
        db.execute("INSERT INTO unrelated VALUES ('keep')")
    db.close()
    before = path.read_bytes()
    preview = migrate_platform_state_identities(data_root=tmp_path)
    assert not preview.already_migrated and path.read_bytes() == before
    result = migrate_platform_state_identities(data_root=tmp_path, apply=True)
    assert result.applied and result.backup_path
    assert result.migrated_rows == preview.migrated_rows
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT * FROM unrelated").fetchall() == [("keep",)]
        assert db.execute(
            "SELECT category FROM bili_push_category_preferences ORDER BY category"
        ).fetchall() == [("lottery",), ("winning",)]
    assert migrate_platform_state_identities(data_root=tmp_path).already_migrated


def test_platform_state_migration_accepts_an_empty_data_root(tmp_path: Path) -> None:
    result = migrate_platform_state_identities(data_root=tmp_path / "data")

    assert not result.applied
    assert not result.already_migrated
    assert result.migrated_rows == {}


def test_platform_state_migration_rejects_an_unreadable_source(
    tmp_path: Path,
) -> None:
    data_root = tmp_path / "data"
    source = data_root / "state/qq_state.sqlite"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"not a sqlite database")

    with pytest.raises(PlatformStateMigrationError, match="cannot read"):
        migrate_platform_state_identities(data_root=data_root)

    assert not list(data_root.glob("platform-identity-migration-backups/*"))


def test_platform_state_migration_converts_all_identity_shapes(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    _seed_legacy_platform_state(data_root)

    result = migrate_platform_state_identities(
        data_root=data_root,
        backup_root=tmp_path / "backups",
        apply=True,
        now=datetime(2026, 8, 4, tzinfo=timezone.utc),
    )

    assert result.applied
    assert result.backup_path is not None
    backup_path = result.backup_path
    assert backup_path == tmp_path / "backups/20260804T000000Z"
    assert (backup_path / "state/qq_state.sqlite").is_file()
    with sqlite3.connect(data_root / "state/qq_state.sqlite") as connection:
        assert connection.execute(
            """
            SELECT principal_kind, principal_id, player_id
            FROM player_bindings
            """
        ).fetchall() == [("qq", "1001", 90001)]
        assert connection.execute(
            """
            SELECT conversation_kind, conversation_id
            FROM push_time_preferences
            """
        ).fetchall() == [("group", "2001")]
        assert connection.execute(
            """
            SELECT principal_kind, principal_id,
                   conversation_platform, conversation_account_id,
                   conversation_kind, conversation_id, uid, category, muted
            FROM bili_push_category_preferences
            ORDER BY category
            """
        ).fetchall() == [
            (
                "qq_group",
                "2001",
                "onebot",
                "",
                "group",
                "2001",
                123,
                "lottery",
                1,
            ),
            ("qq_group", "2001", "onebot", "", "group", "2001", 123, "winning", 1),
        ]
        assert connection.execute(
            """
            SELECT actor_id, position
            FROM team_resource_subscription_mentions
            ORDER BY position
            """
        ).fetchall() == [("1001", 0), ("1002", 1)]
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(player_bindings)")
        }
    assert "qq_user_id" not in columns
    assert "principal_kind" in columns
    with sqlite3.connect(data_root / "state/runtime_state.sqlite") as connection:
        assert connection.execute(
            """
            SELECT conversation_id, actor_kind, actor_id, actor_scope_id
            FROM pending_team_audit_reminders
            """
        ).fetchall() == [("2001", "member", "1001", "2001")]
        assert connection.execute(
            "SELECT sent_at FROM sent_activity_reminders"
        ).fetchall() == [("2026-08-04T00:00:00Z",)]
    with sqlite3.connect(data_root / "ai_chat/memory.sqlite") as connection:
        assert connection.execute(
            """
            SELECT principal_kind, principal_id,
                   conversation_kind, conversation_id, content
            FROM messages
            """
        ).fetchall() == [("qq", "1001", "private", "1001", "你好")]

    repeated = migrate_platform_state_identities(data_root=data_root, apply=True)
    assert repeated.already_migrated
    assert not repeated.applied


@pytest.mark.asyncio
async def test_platform_migration_preserves_explicit_identity_links(
    tmp_path: Path,
) -> None:
    data_root = tmp_path / "data"
    _seed_legacy_platform_state(data_root)
    store = SqliteIdentityLinkStore(
        data_root / "state/qq_state.sqlite", spawn=asyncio.create_task
    )
    official = OfficialIdentity("app-a", "member", "member-a", "group-a")
    await store.issue(
        token_hash="token-hash",
        onebot_qq_id="1001",
        official_app_id="app-a",
        created_at=1.0,
        expires_at=10.0,
    )
    await store.consume(token_hash="token-hash", official=official, now=2.0)

    result = migrate_platform_state_identities(data_root=data_root, apply=True)

    assert result.applied
    migrated = SqliteIdentityLinkStore(
        data_root / "state/qq_state.sqlite", spawn=asyncio.create_task
    )
    links = await migrated.for_onebot("1001")
    assert len(links) == 1
    assert links[0].official == OfficialIdentity("app-a", "member", "member-a")


def test_platform_state_migration_rejects_invalid_target_type(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    _seed_legacy_platform_state(data_root)
    _execute(
        data_root / "state/qq_state.sqlite",
        ("UPDATE push_unsubscriptions SET target_type = 'unsupported'",),
    )

    with pytest.raises(PlatformStateMigrationError, match="invalid target type"):
        migrate_platform_state_identities(data_root=data_root)

    assert not list(data_root.glob("platform-identity-migration-backups/*"))


def test_accountless_qq_official_state_requires_owning_app_id(
    tmp_path: Path,
) -> None:
    data_root = tmp_path / "data"
    _seed_accountless_qq_official_state(data_root)

    with pytest.raises(
        PlatformStateMigrationError,
        match="requires its owning AppID",
    ):
        migrate_platform_state_identities(data_root=data_root)


def test_existing_principal_rows_are_not_reinterpreted() -> None:
    with (
        closing(sqlite3.connect(":memory:")) as source,
        closing(sqlite3.connect(":memory:")) as target,
    ):
        source.row_factory = sqlite3.Row
        for table, size, copy_rows in (
            ("player_query_usage", 8, platform_copy.copy_platform_player_query_usage),
            (
                "lucky_skin_watch_preferences",
                5,
                platform_copy.copy_platform_lucky_skin_preferences,
            ),
            ("messages", 11, schema._copy_platform_ai_memory),
        ):
            fields = ", ".join(f"field{i}" for i in range(size - 2))
            for db in (source, target):
                db.execute(
                    f"CREATE TABLE {table}(principal_kind, principal_id, {fields})"
                )
            row = ("qq", "12345", *range(size - 2))
            params = ",".join("?" * size)
            source.execute(f"INSERT INTO {table} VALUES ({params})", row)
            copy_rows(source, target, qq_official_account_id=None)
            assert target.execute(f"SELECT * FROM {table}").fetchall() == [row]


def test_explicit_actor_account_overrides_migration_default(tmp_path: Path) -> None:
    _seed_accountless_qq_official_state(tmp_path)
    path = tmp_path / "state/qq_state.sqlite"
    _execute(
        path, ("ALTER TABLE player_bindings ADD actor_account_id DEFAULT 'app-b'",)
    )
    migrate_platform_state_identities(
        data_root=tmp_path, qq_official_account_id="app-a", apply=True
    )
    expected = default_actor_principal(
        ActorRef(Platform.QQ_OFFICIAL, "same-openid", account_id="app-b")
    )
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT principal_kind, principal_id FROM player_bindings"
        ).fetchone() == (expected.kind, expected.id)


def test_runtime_refuses_accountless_platform_identity_schema(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    _seed_accountless_qq_official_state(data_root)
    store = SqlitePlayerBindingStore(data_root / "state/qq_state.sqlite")
    actor = ActorRef(Platform.QQ_OFFICIAL, "same-openid", account_id="app-a")

    with pytest.raises(SqliteMigrationError, match="requires offline"):
        store.get(actor)


def test_accountless_qq_official_state_is_scoped_and_allows_same_openid(
    tmp_path: Path,
) -> None:
    data_root = tmp_path / "data"
    _seed_accountless_qq_official_state(data_root)

    result = migrate_platform_state_identities(
        data_root=data_root,
        qq_official_account_id="app-a",
        apply=True,
    )

    assert result.applied
    expected_group = default_conversation_principal(
        ConversationRef(
            Platform.QQ_OFFICIAL,
            "group",
            "same-group-openid",
            account_id="app-a",
        )
    )
    with sqlite3.connect(data_root / "state/qq_state.sqlite") as connection:
        assert connection.execute(
            """
            SELECT conversation_account_id, created_by_account_id,
                   updated_by_account_id
            FROM team_resource_subscriptions
            """
        ).fetchone() == ("app-a", "app-a", "app-a")
        assert connection.execute(
            """
            SELECT principal_kind, principal_id, actor_account_id
            FROM team_resource_subscription_mentions
            """
        ).fetchone() == (expected_group.kind, expected_group.id, "app-a")
    with sqlite3.connect(data_root / "state/runtime_state.sqlite") as connection:
        assert connection.execute(
            """
            SELECT conversation_account_id, actor_account_id
            FROM pending_team_audit_reminders
            """
        ).fetchone() == ("app-a", "app-a")
    with sqlite3.connect(data_root / "ai_chat/memory.sqlite") as connection:
        expected = default_actor_principal(
            ActorRef(Platform.QQ_OFFICIAL, "same-openid", account_id="app-a")
        )
        assert connection.execute(
            """
            SELECT principal_kind, principal_id, conversation_account_id
            FROM messages
            """
        ).fetchone() == (expected.kind, expected.id, "app-a")
    store = SqlitePlayerBindingStore(data_root / "state/qq_state.sqlite")
    actor_a = ActorRef(
        Platform.QQ_OFFICIAL,
        "same-openid",
        account_id="app-a",
    )
    actor_b = ActorRef(
        Platform.QQ_OFFICIAL,
        "same-openid",
        account_id="app-b",
    )
    assert store.get(actor_a).player_id == _OLD_PLAYER_ID
    assert store.get(actor_b).player_id is None

    store.bind(actor=actor_b, player_id=_NEW_PLAYER_ID, player_nick="新机器人")

    assert store.get(actor_a).player_id == _OLD_PLAYER_ID
    assert store.get(actor_b).player_id == _NEW_PLAYER_ID


def test_platform_state_migration_preserves_sources_when_build_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_root = tmp_path / "data"
    _seed_legacy_platform_state(data_root)
    source = data_root / "state/qq_state.sqlite"
    original = source.read_bytes()

    def fail(*_args: object, **_kwargs: object) -> None:
        raise SimulatedInterruptionError

    monkeypatch.setattr(migration, "_build_targets", fail)

    with pytest.raises(SimulatedInterruptionError):
        migrate_platform_state_identities(data_root=data_root, apply=True)

    assert source.read_bytes() == original
    assert not migration.table_exists(source, "ironsbot_platform_identity_migration")


def test_platform_state_migration_rejects_duplicate_target_keys(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    path = data_root / "state/qq_state.sqlite"
    _execute(
        path,
        (
            """
            CREATE TABLE player_bindings (
                qq_user_id INTEGER, player_id INTEGER, player_nick TEXT,
                choice_completed INTEGER, created_at TEXT, updated_at TEXT,
                last_changed_at TEXT
            )
            """,
            """
            INSERT INTO player_bindings VALUES
            (1001, 1, '甲', 1, 'a', 'a', 'a'),
            (1001, 2, '乙', 1, 'b', 'b', 'b')
            """,
        ),
    )

    with pytest.raises(PlatformStateMigrationError, match="UNIQUE constraint failed"):
        migrate_platform_state_identities(data_root=data_root)


def test_platform_install_failure_restores_each_database_and_allows_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_root = tmp_path / "data"
    _seed_legacy_platform_state(data_root)
    originals = {path: path.read_bytes() for path in data_root.rglob("*.sqlite")}
    original_replace = Path.replace
    target_runtime = data_root / "state/runtime_state.sqlite"

    def fail_runtime_install(path: Path, target: Path) -> Path:
        if target == target_runtime and ".platform-migrating-" in path.name:
            raise PermissionError
        return original_replace(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_runtime_install)
        with pytest.raises(PermissionError):
            migrate_platform_state_identities(data_root=data_root, apply=True)

    for path, original in originals.items():
        assert path.read_bytes() == original
        assert not migration.table_exists(path, "ironsbot_platform_identity_migration")
    assert not list(data_root.rglob("*.platform-migrating-*"))
    assert list(data_root.glob("platform-identity-migration-backups/*/manifest.json"))
    assert migrate_platform_state_identities(data_root=data_root, apply=True).applied


def test_state_migration_cli_exposes_platform_identity_mode(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data_root = tmp_path / "data"
    _seed_legacy_platform_state(data_root)

    exit_code = state_migration_main(
        (
            "--data-root",
            str(data_root),
            "--platform-identities",
        )
    )

    assert exit_code == 0
    assert "Dry run only; no files were changed." in capsys.readouterr().out


def test_state_migration_cli_accepts_qq_official_account_id(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data_root = tmp_path / "data"
    _seed_accountless_qq_official_state(data_root)

    exit_code = state_migration_main(
        (
            "--data-root",
            str(data_root),
            "--platform-identities",
            "--qq-official-account-id",
            "app-a",
        )
    )

    assert exit_code == 0
    assert "Dry run only; no files were changed." in capsys.readouterr().out


def test_state_migration_cli_reports_corrupt_identity_input_without_writes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_root = tmp_path / "data"
    _seed_legacy_platform_state(data_root)
    path = data_root / "state/qq_state.sqlite"
    _execute(path, ("UPDATE push_unsubscriptions SET target_type = 'invalid'",))
    original = path.read_bytes()
    assert (
        state_migration_main(
            ("--data-root", str(data_root), "--platform-identities", "--apply")
        )
        == 1
    )
    assert "Platform identity migration failed" in capsys.readouterr().err
    assert path.read_bytes() == original
    assert not list(data_root.glob("platform-identity-migration-backups/*"))
