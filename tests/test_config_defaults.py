from __future__ import annotations

import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from ironsbot.config import loader
from ironsbot.config.loader import load_settings
from ironsbot.config.models.messaging import MessageAction
from ironsbot.config.models.settings import Settings
from ironsbot.core import project_defaults
from ironsbot.core.project_defaults import default_value, project_settings_defaults

if TYPE_CHECKING:
    from collections.abc import Iterator


def _load(tmp_path: Path, text: str, **env: str) -> Settings:
    path = tmp_path / "ironsbot.toml"
    path.write_text(text, encoding="utf-8")
    settings = load_settings(path, env=env)
    assert path.read_text(encoding="utf-8") == text
    return settings


@pytest.fixture
def packaged(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    document = deepcopy(project_defaults._defaults())
    monkeypatch.setattr(project_defaults, "_defaults", lambda: document)
    loader._validate_project_defaults.cache_clear()
    try:
        yield document
    finally:
        loader._validate_project_defaults.cache_clear()


def test_nonempty_default_messages_become_models(
    tmp_path: Path, packaged: dict[str, Any]
) -> None:
    packaged["messaging"]["messages"] = [
        {"id": "info", "commands": ["info"], "messages": ["Hello"]}
    ]
    inherited = _load(tmp_path, "[messaging]")
    (action,) = inherited.messaging.messages
    assert isinstance(action, MessageAction)
    assert action.model_fields_set == {"id", "commands", "messages"}
    assert "messages" not in inherited.messaging.model_fields_set
    assert action.messages == ["Hello"]
    assert _load(tmp_path, "messaging.messages = []").messaging.messages == []


def test_selected_sources_inherit_fields_not_members(tmp_path: Path) -> None:
    interval = 7
    sync = _load(
        tmp_path,
        f"[operations.data_sync.sources.seerapi]\ninterval_minutes = {interval}",
    ).operations.data_sync
    assert set(sync.sources) == {"seerapi"}
    selected = sync.sources["seerapi"]
    inherited = Settings().operations.data_sync.sources["seerapi"]
    assert selected.interval_minutes == interval
    assert selected.url == inherited.url
    assert selected.local_path == inherited.local_path
    assert selected.fingerprint_url == inherited.fingerprint_url
    assert selected.fingerprint_url
    assert selected.model_fields_set == {"interval_minutes"}
    assert sync.model_dump(exclude_unset=True) == {
        "sources": {"seerapi": {"interval_minutes": interval}}
    }


def test_explicit_source_values_and_empty_selection(tmp_path: Path) -> None:
    sources = _load(
        tmp_path,
        """
[operations.data_sync.sources.seerapi]
fingerprint_url = ""
interval_second = 0
[operations.data_sync.sources.aliases]
""",
    ).operations.data_sync.sources
    assert sources["seerapi"].fingerprint_url == ""
    assert sources["seerapi"].interval_second == 0
    assert sources["seerapi"].model_fields_set == {"fingerprint_url", "interval_second"}
    assert sources["aliases"].model_fields_set == set()
    assert sources["aliases"].fingerprint_url
    assert (
        _load(tmp_path, "[operations.data_sync.sources]").operations.data_sync.sources
        == {}
    )
    with pytest.raises(ValidationError, match="local_path"):
        _load(tmp_path, "[operations.data_sync.sources.other]\ninterval_minutes = 7")
    with pytest.raises(ValidationError, match="interval_minutes"):
        _load(tmp_path, "[operations.data_sync.sources.seerapi]\ninterval_minutes = 0")


def test_nested_tables_and_explicit_false_zero(tmp_path: Path) -> None:
    settings = _load(
        tmp_path,
        """
[seer.player.binding]
change_cooldown_days = 0
allow_unbound_numeric_queries = false
[features]
superuser_bypass = false
[operations.clock_check]
enabled = false
[bilibili.polling]
check_second = 0
windows = []
""",
    )
    binding = settings.seer.player.binding
    assert binding.change_cooldown_days == 0
    assert not binding.allow_unbound_numeric_queries
    assert binding.allow_unbound_alias_queries
    assert binding.model_fields_set == {
        "change_cooldown_days",
        "allow_unbound_numeric_queries",
    }
    assert not settings.features.superuser_bypass
    assert not settings.operations.clock_check.enabled
    polling = settings.bilibili.polling
    assert polling.check_second == 0
    assert polling.windows == []
    assert polling.boost_windows[0].offset_seconds == [5, 20, 60]


def test_uid_map_replaces_defaults_and_is_not_shared(tmp_path: Path) -> None:
    settings = _load(
        tmp_path,
        """
[bilibili.edits]
limit_per_uid = 4
uids = { "123" = { limit = 2 }, "456" = {} }
windows = []
[bilibili.detail_backoff]
enabled = true
""",
    )
    monitored = {123, 456, 1310714247}
    assert settings.bilibili.edits.limits_for(monitored) == {123: 2, 456: 4}
    assert settings.bilibili.edits.windows == []
    assert settings.bilibili.detail_backoff.enabled
    settings.bilibili.detail_backoff.cooldown_seconds.clear()
    default_value("bilibili.edits.uids").clear()
    inherited = _load(tmp_path, "[bilibili.edits]").bilibili
    assert inherited.edits.limits_for(monitored) == {1310714247: 10}
    assert inherited.edits.windows is None
    assert inherited.detail_backoff.cooldown_seconds == [600, 1800]
    assert not inherited.detail_backoff.enabled


def test_empty_tables_and_arrays_clear_members(tmp_path: Path) -> None:
    settings = _load(
        tmp_path,
        """
[bilibili.edits.uids]
[operations.data_sync]
sources = {}
[seer.rank.exclusions]
taomee_internal_user_ids = []
user_ids_by_rank = {}
[messaging.sendpic]
configs = []
""",
    )
    assert settings.bilibili.edits.uids == {}
    assert settings.operations.data_sync.sources == {}
    assert settings.seer.rank.exclusions.taomee_internal_user_ids == ()
    assert settings.seer.rank.exclusions.user_ids_by_rank == {}
    assert settings.messaging.sendpic.configs == []


def test_image_list_selects_only_explicit_commands(tmp_path: Path) -> None:
    settings = _load(
        tmp_path,
        """
[[messaging.sendpic.configs]]
id = "study-table"
enabled = false
aliases = []
""",
    )
    (item,) = settings.messaging.sendpic.configs
    assert item.id == "study-table"
    assert not item.enabled
    assert not item.aliases
    assert item.command == "学习力"
    assert item.model_fields_set == {"id", "enabled", "aliases"}


def test_ai_order_and_named_actions_are_opt_in(tmp_path: Path) -> None:
    provider = """
[ai.providers.example]
base_url = "https://example.invalid"
models = ["model"]
"""
    implicit = _load(tmp_path, provider, AI_KEY_EXAMPLE="test-only").ai
    assert implicit.provider_order == ["example"]
    assert "provider_order" not in implicit.model_fields_set
    assert implicit.enabled
    assert implicit.intent_actions == {}
    explicit = _load(
        tmp_path,
        "ai.provider_order = []\n"
        + provider
        + """
[ai.intent_actions.team_recommend]
messages = ["test"]
""",
        AI_KEY_EXAMPLE="test-only",
    ).ai
    assert not explicit.enabled
    assert explicit.provider_order == []
    assert set(explicit.intent_actions) == {"team_recommend"}
    action = explicit.intent_actions["team_recommend"]
    assert action.keywords == ["战队"]
    assert action.feature == "ai_intent_team_recommend"
    assert action.messages == ["test"]
    assert action.intent.startswith("Judge whether the message means")


def test_container_port_overrides_local_listener(tmp_path: Path) -> None:
    config = "[bot]\nport = 9000\n"
    local, container = 9000, 9090
    assert _load(tmp_path, config).bot.port == local
    assert _load(tmp_path, config, IRONSBOT_PORT=str(container)).bot.port == container


def test_empty_unraid_switches_defer_to_toml(tmp_path: Path) -> None:
    settings = _load(
        tmp_path,
        "[bot.onebot]\nenabled = true\nsend_messages = false\n",
        ONEBOT_ENABLED="",
        ONEBOT_SEND_MESSAGES="  ",
        ONEBOT_IDENTITY_VERIFICATION="",
    )
    assert settings.bot.onebot.enabled
    assert not settings.bot.onebot.send_messages


def test_environment_wins_without_synthesizing_account_policy(tmp_path: Path) -> None:
    settings = _load(
        tmp_path,
        """
[bot.onebot]
send_messages = true
[bot.qq_official.accounts.test]
app_id = "123456"
required = true
""",
        ONEBOT_SEND_MESSAGES="false",
        APP_SECRET_123456="test-only",
    )
    assert settings.bot.onebot.send_messages is False
    official = settings.bot.qq_official
    assert official.group_routes == {}
    assert official.private_routes == {}
    assert official.enabled_accounts["test"].model_fields_set == {
        "app_id",
        "secret",
        "required",
    }


def test_required_official_secret_must_be_present(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="APP_SECRET_123456"):
        _load(
            tmp_path,
            """
[bot.qq_official.accounts.test]
app_id = "123456"
required = true
""",
        )


def test_default_boolean_strings_cannot_enable_accounts() -> None:
    # Defaults declared on the model are evaluated at import. Start before
    # model import without reloading shared classes in the main test process.
    check = """
import sys
sys.path.insert(0, ".")
from ironsbot.core.project_defaults import _defaults
defaults = _defaults()
defaults["templates"]["PlayerAccountConfig"]["public"] = "false"
defaults["templates"]["QQOfficialAccountConfig"]["proactive_messages"] = "false"
from ironsbot.config.loader import _validate_project_defaults
from ironsbot.config.models.settings import Settings
_validate_project_defaults()
settings = Settings.model_validate({
    "seer": {"player_accounts": [{"player_id": 123456, "name": "test"}]},
    "bot": {"qq_official": {"accounts": {"disabled": {"app_id": "123456"}}}},
})
player = settings.seer.player_accounts[0]
account = settings.bot.qq_official.accounts["disabled"]
assert player.public is False and "public" not in player.model_fields_set
assert account.proactive_messages is False
assert account.model_fields_set == {"app_id"}
assert not settings.bot.qq_official.enabled_accounts
"""
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", check],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        timeout=20,
    )


def test_missing_optional_credentials_do_not_enable_accounts(tmp_path: Path) -> None:
    settings = _load(
        tmp_path,
        """
[bot.qq_official.accounts.disabled]
app_id = "123456"
[bot.qq_official.accounts.active]
app_id = "234567"
""",
        APP_SECRET_234567="test-only",
    )
    assert set(settings.bot.qq_official.enabled_accounts) == {"active"}
    assert settings.bot.qq_official.accounts["disabled"].model_fields_set == {"app_id"}
    assert settings.operations.docker_update.registry_username == ""
    assert settings.operations.docker_update.registry_token == ""
    with pytest.raises(ValidationError, match="registry_token"):
        _load(tmp_path, "", DOCKER_REGISTRY_TOKEN=" ")


@pytest.mark.parametrize(
    ("path", "invalid"),
    [
        ("templates.PlayerAccountConfig.public", "not-a-bool"),
        ("templates.QQOfficialAccountConfig.proactive_messages", "not-a-bool"),
        ("templates.RemoteBuildStepConfig.timeout_seconds", 0),
        ("templates.LuckySkinWindowAccountConfig.watched_skin_ids", [-1]),
        ("templates.bili_push_target.modes", {"demo": "unknown-mode"}),
        ("templates.bili_category_subscription.categories", {"demo": {}}),
        ("templates.PlayerAccountConfig.password", "forbidden-secret"),
        ("templates.QQOfficialAccountConfig.secret", "forbidden-secret"),
        ("templates.AiProviderConfig.api_key", "forbidden-secret"),
        ("templates.UnknownConfig", {}),
        ("bot.onebot_token", "forbidden-secret"),
        ("operations.docker_update.registry_token", "forbidden-secret"),
        ("bot.qq_official.accounts", {"test": {"secret": "forbidden-secret"}}),
        ("bot.superusers", [123456]),
        ("bilibili.accounts", {"test": {"uid": 123456}}),
    ],
)
def test_unsafe_or_invalid_templates_fail_before_use(
    tmp_path: Path, packaged: dict[str, Any], path: str, invalid: object
) -> None:
    table = packaged
    *parents, key = path.split(".")
    for name in parents:
        table = table[name]
    table[key] = invalid
    with pytest.raises(ValueError, match=r"defaults\.toml") as error:
        _load(tmp_path, "")
    assert "forbidden-secret" not in str(error.value)


@pytest.mark.parametrize(
    "text",
    [
        "bot.port = 0",
        "bilibili.edits.limit_per_uid = 0",
        "bilibili.edits.uids = {abc={}}",
        "bilibili.detail_backoff.cooldown_seconds = []",
        "bilibili.live_socket.heartbeat_seconds = 0",
    ],
)
def test_bad_overrides_are_not_replaced(tmp_path: Path, text: str) -> None:
    with pytest.raises(ValidationError):
        _load(tmp_path, text)


def test_retired_live_socket_keys_warn_without_enabling_monitoring(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _load(
        tmp_path,
        """[bilibili.live_socket]
enabled = false
uids = []
healthy_poll_seconds = 300
trial_uid = 123456
trial_start = 2026-01-01T10:00:00+08:00
""",
    )
    assert not settings.bilibili.live_socket.enabled
    for key in ("uids", "healthy_poll_seconds", "trial_uid", "trial_start"):
        assert f"bilibili.live_socket.{key}" in caplog.text


def test_packaged_defaults_are_standalone_and_contain_no_deployment_targets() -> None:
    document = project_settings_defaults()
    Settings.model_validate(document, extra="forbid")
    assert document["bot"]["qq_official"]["accounts"] == {}
    assert document["identities"] == {"groups": {}, "users": {}}
    assert document["seer"]["player_accounts"] == []
    assert document["bilibili"]["accounts"] == {}
    for path in (
        "bot.onebot_token",
        "bot.onebot.http_secret",
        "templates.AiProviderConfig.api_key",
        "templates.QQOfficialAccountConfig.secret",
        "templates.PlayerAccountConfig.password",
        "messaging.sendpic.cnb_token",
        "operations.data_sync.github_token",
        "operations.docker_update.registry_username",
        "operations.docker_update.registry_token",
    ):
        with pytest.raises(RuntimeError, match="Missing project default"):
            default_value(path)


@pytest.mark.parametrize("content", [None, "broken = ["])
def test_missing_or_corrupt_project_defaults(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content: str | None,
) -> None:
    if content is not None:
        (tmp_path / "defaults.toml").write_text(content, encoding="utf-8")
    monkeypatch.setattr(project_defaults, "files", lambda _package: tmp_path)
    project_defaults._defaults.cache_clear()
    try:
        with pytest.raises(RuntimeError, match=r"defaults\.toml"):
            default_value("bot.port")
    finally:
        project_defaults._defaults.cache_clear()
