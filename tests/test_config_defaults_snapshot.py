"""Compare all twelve configuration domains with the pre-migration model."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel

from ironsbot.config.loader import load_settings
from ironsbot.config.models.settings import Settings


def _snapshot(value: object) -> object:
    if isinstance(value, BaseModel):
        return {
            key: bool(getattr(value, key))
            if field.exclude
            else _snapshot(getattr(value, key))
            for key, field in type(value).model_fields.items()
        }
    if isinstance(value, dict):
        return {key: _snapshot(item) for key, item in value.items()}
    if isinstance(value, set):
        return sorted(value)
    if isinstance(value, (list, tuple)):
        return [_snapshot(item) for item in value]
    if isinstance(value, Path):
        return value.as_posix()
    return value


def test_empty_user_file_inherits_pre_migration_defaults(tmp_path: Path) -> None:
    fixture = Path(__file__).parent / "fixtures" / "config-defaults-before.json"
    expected = json.loads(fixture.read_text(encoding="utf-8"))
    # Intentional changes to previously shipped defaults and fields.
    docker = expected["operations"]["docker_update"]
    del docker["handoff_timeout_seconds"]
    del docker["fallback_to_current_image_on_handoff_failure"]
    expected["seer"]["render"]["asset_fetch_max_concurrent"] = 8
    expected["seer"]["new_content"]["group_awakened_cards"] = True
    bili = expected["bilibili"]
    bili["polling"]["boost_windows"][0]["offset_seconds"] = [5, 20, 60]
    bili["detail_backoff"] = {
        "enabled": False,
        "cooldown_seconds": [600, 1800],
        "identity_window_seconds": 300,
        "identity_distinct_limit": 3,
        "identity_pause_seconds": 1800,
        "identity_retry_seconds": 3600,
    }
    bili["edits"] = {
        "concurrency": 2,
        "limit_per_uid": 10,
        "uids": {1310714247: {"limit": None}},
        "windows": None,
    }
    bili["follow_feed"] = {
        "enabled": False,
        "verify_interval_minutes": 60,
        "max_pages": 5,
        "comparison_start": None,
        "comparison_minutes": 30,
    }
    bili["image_compression"] = {
        "enabled": True,
        "max_size_mib": 5,
        "jpeg_quality": 95,
        "min_jpeg_quality": 85,
    }
    bili["live_socket"] = {
        "enabled": False,
        "heartbeat_seconds": 30,
        "reconnect_seconds": [5, 15, 30, 60, 120],
    }
    path = tmp_path / "ironsbot.toml"
    path.touch()
    assert _snapshot(Settings()) == expected
    assert _snapshot(load_settings(path, env={})) == expected
    assert path.read_bytes() == b""


def test_credentials_compared_only_by_presence(tmp_path: Path) -> None:
    path = tmp_path / "ironsbot.toml"
    path.touch()
    settings = load_settings(path, env={"ONEBOT_ACCESS_TOKEN": "test-only"})
    snap = _snapshot(settings.bot)
    assert isinstance(snap, dict)
    assert snap["onebot_token"] is True
    assert "test-only" not in json.dumps(snap)
