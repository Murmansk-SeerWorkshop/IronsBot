# SPDX-License-Identifier: MIT
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    field_validator,
    model_validator,
)

from ironsbot.config.qq_references import (  # noqa: TC001 - Pydantic resolves aliases
    QQReferenceList,
)
from ironsbot.core.commands import NormalizedStringList, string_list
from ironsbot.core.project_defaults import default_value
from ironsbot.core.rank_exclusions import (
    RANK_EXCLUSION_SUPPORTED_KEYS,
)
from ironsbot.core.seer_ids import PLAYER_ID_MAX, PLAYER_ID_MIN
from ironsbot.core.time import (
    normalize_daily_time_with_seconds,
    split_daily_time_values,
)

from . import seer_lucky
from .seer_rank_refresh import RankPageRefreshConfig, normalize_int_mapping

if TYPE_CHECKING:
    from collections.abc import Iterable

PLAYER_SECTION_KEYS: tuple[str, ...] = (
    "basic",
    "appearance",
    "social",
    "collection",
    "rank",
    "autocard",
    "somua",
    "local_rank",
    "achievement",
    "peak",
    "titles",
    "pets",
    "stages",
    "battle",
    "raw",
)
TEAM_SECTION_KEYS: tuple[str, ...] = (
    "basic",
    "resource",
    "facilities",
    "status",
    "logo",
    "text",
)
LOCAL_RANK_REFRESH_TIME_ERROR = "seer.local_rank.time must use HH:MM:SS"
PLAYER_RANK_LOOKUP_TIMEOUT_ERROR = "player lookup total timeout must cover one page"
TEAM_RESOURCE_TIME_ERROR = "seer.team_resource.times must contain daily HH:MM:SS times"
PLAYER_ACCOUNT_NAME_ERROR = "seer.player_accounts name must not be empty"
PLAYER_ACCOUNT_ALIASES_ERROR = (
    "seer.player_accounts aliases must not contain empty values"
)
DEFAULT_RANK_PAGE_REFRESH_TIMES = tuple(default_value("seer.rank.page_refresh.times"))
DEFAULT_RANK_PAGE_REFRESH_KEYS = tuple(
    default_value("seer.rank.page_refresh.rank_keys")
)
MAX_RANK_DISPLAY_LIMIT = 100
RANK_EXCLUSION_USER_ID_ERROR = "seer.rank.exclusions user IDs must be positive"
RANK_EXCLUSION_RANK_KEY_ERROR = (
    "seer.rank.exclusions.user_ids_by_rank contains an unsupported rank key"
)
RANK_LOOKUP_LIMIT_RANK_KEY_ERROR = (
    "seer.rank.lookup_limits contains an unsupported global rank key"
)
NEW_CONTENT_CATEGORY_KEYS = (
    "achievement",
    "pet",
    "peak_pool",
    "peak_expert_pool",
    "peak_master_pool",
    "pet_skin",
    "skill",
    "mintmark",
    "suit",
    "equip",
    "mount",
    "autocard_card",
    "autocard_role",
    "autocard_chip",
    "autocard_sanctuary_effect",
)
NEW_CONTENT_CATEGORY_ERROR = (
    "seer.new_content.expanded_categories contains an unsupported category"
)
NewContentCategoryKey = Literal[
    "achievement",
    "pet",
    "peak_pool",
    "peak_expert_pool",
    "peak_master_pool",
    "pet_skin",
    "skill",
    "mintmark",
    "suit",
    "equip",
    "mount",
    "autocard_card",
    "autocard_role",
    "autocard_chip",
    "autocard_sanctuary_effect",
]


class RankExclusionRankKeyError(ValueError):
    def __init__(self, unknown: set[str]) -> None:
        super().__init__(
            f"{RANK_EXCLUSION_RANK_KEY_ERROR}: {', '.join(sorted(unknown))}"
        )


class RankLookupLimitRankKeyError(ValueError):
    def __init__(self, unknown: set[str]) -> None:
        super().__init__(
            f"{RANK_LOOKUP_LIMIT_RANK_KEY_ERROR}: {', '.join(sorted(unknown))}"
        )


class RankLookupLimitValueError(ValueError):
    def __init__(self) -> None:
        super().__init__("seer.rank.lookup_limits values must be non-negative")


class NewContentCategoryConfigError(ValueError):
    def __init__(self, unknown: list[str]) -> None:
        super().__init__(f"{NEW_CONTENT_CATEGORY_ERROR}: {', '.join(unknown)}")


def _coerce_sections(value: object) -> object:
    if value is None or value == "":
        return ["all"]

    return string_list(value)


def _normalize_sections(
    value: Iterable[str],
    allowed: tuple[str, ...],
    *,
    path: str,
) -> list[str]:
    normalized: list[str] = []
    unknown: list[str] = []

    for raw in value:
        section = str(raw).strip().lower()
        if not section:
            continue
        if section in {"*", "all"}:
            return list(allowed)
        if section not in allowed:
            unknown.append(section)
            continue
        if section not in normalized:
            normalized.append(section)

    if unknown:
        raise ValueError(  # noqa: TRY003
            f"{path} contains unknown section(s): {', '.join(unknown)}"
        )

    return normalized


def _validate_sqlite_path(value: Path) -> Path:
    if value.suffix.lower() not in {".sqlite", ".sqlite3", ".db"}:
        raise ValueError("cache path must use .sqlite, .sqlite3, or .db")  # noqa: TRY003

    return value


SQLitePath = Annotated[Path, AfterValidator(_validate_sqlite_path)]


class PlayerBindingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    change_cooldown_days: int = Field(
        default=default_value("seer.player.binding.change_cooldown_days"), ge=0
    )
    allow_unbound_numeric_queries: StrictBool = default_value(
        "seer.player.binding.allow_unbound_numeric_queries"
    )
    allow_unbound_alias_queries: StrictBool = default_value(
        "seer.player.binding.allow_unbound_alias_queries"
    )
    allow_unbound_member_queries: StrictBool = default_value(
        "seer.player.binding.allow_unbound_member_queries"
    )
    allow_others_superuser_bound_shortcuts: StrictBool = default_value(
        "seer.player.binding.allow_others_superuser_bound_shortcuts"
    )


class PlayerQueryLimitsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    enabled: bool = default_value("seer.player.query_limits.enabled")
    bound_default_daily_limit: int = Field(
        default=default_value("seer.player.query_limits.bound_default_daily_limit"),
        ge=0,
    )
    bound_other_daily_limit: int = Field(
        default=default_value("seer.player.query_limits.bound_other_daily_limit"), ge=0
    )
    unbound_daily_limit: int = Field(
        default=default_value("seer.player.query_limits.unbound_daily_limit"), ge=0
    )
    superuser_bypass: bool = default_value("seer.player.query_limits.superuser_bypass")


class PlayerRequestProtectionConfig(BaseModel):
    """Serialize live player lookups and pause briefly after disconnects."""

    model_config = ConfigDict(extra="forbid", validate_default=True)

    enabled: bool = default_value("seer.player.request_protection.enabled")
    max_queued_queries: int = Field(
        default=default_value("seer.player.request_protection.max_queued_queries"), ge=0
    )
    base_request_interval_seconds: float = Field(
        default=default_value(
            "seer.player.request_protection.base_request_interval_seconds"
        ),
        ge=0,
    )
    disconnect_pause_seconds: float = Field(
        default=default_value(
            "seer.player.request_protection.disconnect_pause_seconds"
        ),
        ge=0,
    )
    repeat_disconnect_window_seconds: float = Field(
        default=default_value(
            "seer.player.request_protection.repeat_disconnect_window_seconds"
        ),
        ge=0,
    )
    repeat_disconnect_pause_seconds: float = Field(
        default=default_value(
            "seer.player.request_protection.repeat_disconnect_pause_seconds"
        ),
        ge=0,
    )
    superuser_priority: bool = default_value(
        "seer.player.request_protection.superuser_priority"
    )
    superuser_bypass_pause: bool = default_value(
        "seer.player.request_protection.superuser_bypass_pause"
    )


class PlayerBackgroundRefreshConfig(BaseModel):
    """Optional prefetch after a successful player lookup."""

    model_config = ConfigDict(extra="forbid", validate_default=True)

    enabled: bool = default_value("seer.player.background_refresh.enabled")
    cache_ttl_seconds: float = Field(
        default=default_value("seer.player.background_refresh.cache_ttl_seconds"), gt=0
    )


class PlayerQueryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    timeout_seconds: float = Field(
        default=default_value("seer.player.timeout_seconds"), gt=0
    )
    detail_timeout_seconds: float = Field(
        default=default_value("seer.player.detail_timeout_seconds"), gt=0
    )
    sections: list[str] = Field(
        default_factory=lambda: default_value("seer.player.sections")
    )
    binding: PlayerBindingConfig = Field(default_factory=PlayerBindingConfig)
    query_limits: PlayerQueryLimitsConfig = Field(
        default_factory=PlayerQueryLimitsConfig
    )
    request_protection: PlayerRequestProtectionConfig = Field(
        default_factory=PlayerRequestProtectionConfig
    )
    background_refresh: PlayerBackgroundRefreshConfig = Field(
        default_factory=PlayerBackgroundRefreshConfig
    )

    @field_validator("sections", mode="before")
    @classmethod
    def coerce_sections(cls, value: object) -> object:
        return _coerce_sections(value)

    @field_validator("sections")
    @classmethod
    def normalize_sections(cls, value: list[str]) -> list[str]:
        return _normalize_sections(
            value,
            PLAYER_SECTION_KEYS,
            path="seer.player.sections",
        )


class TeamQueryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    timeout_seconds: float = Field(
        default=default_value("seer.team.timeout_seconds"), gt=0
    )
    sections: list[str] = Field(
        default_factory=lambda: default_value("seer.team.sections")
    )

    @field_validator("sections", mode="before")
    @classmethod
    def coerce_sections(cls, value: object) -> object:
        return _coerce_sections(value)

    @field_validator("sections")
    @classmethod
    def normalize_sections(cls, value: list[str]) -> list[str]:
        return _normalize_sections(
            value,
            TEAM_SECTION_KEYS,
            path="seer.team.sections",
        )


class MintmarkQueryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    merge_connected: bool = default_value("seer.mintmark.merge_connected")


class PlayerRankLookupConfig(BaseModel):
    """Bounded parallel scheduling for rank sections in player detail replies."""

    model_config = ConfigDict(extra="forbid", validate_default=True)

    page_timeout_seconds: float = Field(
        default=default_value("seer.rank.player_lookup.page_timeout_seconds"), gt=0
    )
    recent_cache_max_age_seconds: float = Field(
        default=default_value("seer.rank.player_lookup.recent_cache_max_age_seconds"),
        ge=0,
        allow_inf_nan=False,
    )
    recent_cache_anchor_timeout_seconds: float = Field(
        default=default_value(
            "seer.rank.player_lookup.recent_cache_anchor_timeout_seconds"
        ),
        gt=0,
        allow_inf_nan=False,
    )
    total_timeout_seconds: float = Field(
        default=default_value("seer.rank.player_lookup.total_timeout_seconds"), gt=0
    )
    page_retry_count: int = Field(
        default=default_value("seer.rank.player_lookup.page_retry_count"), ge=0, le=3
    )

    @model_validator(mode="after")
    def validate_budget(self) -> "PlayerRankLookupConfig":
        if self.total_timeout_seconds < self.page_timeout_seconds:
            raise ValueError(PLAYER_RANK_LOOKUP_TIMEOUT_ERROR)
        return self


class RankExclusionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    taomee_internal_user_ids: tuple[int, ...] = tuple(
        default_value("seer.rank.exclusions.taomee_internal_user_ids")
    )
    user_ids_by_rank: dict[str, tuple[int, ...]] = Field(
        default_factory=lambda: {
            key: tuple(ids)
            for key, ids in default_value(
                "seer.rank.exclusions.user_ids_by_rank"
            ).items()
        }
    )

    @field_validator("taomee_internal_user_ids", mode="after")
    @classmethod
    def normalize_taomee_ids(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        return _normalize_rank_exclusion_ids(value)

    @field_validator("user_ids_by_rank", mode="after")
    @classmethod
    def normalize_rank_ids(
        cls,
        value: dict[str, tuple[int, ...]],
    ) -> dict[str, tuple[int, ...]]:
        unknown = set(value).difference(RANK_EXCLUSION_SUPPORTED_KEYS)
        if unknown:
            raise RankExclusionRankKeyError(unknown)
        return {
            rank_key: _normalize_rank_exclusion_ids(user_ids)
            for rank_key, user_ids in value.items()
        }


def _normalize_rank_exclusion_ids(value: tuple[int, ...]) -> tuple[int, ...]:
    normalized = tuple(dict.fromkeys(int(user_id) for user_id in value))
    if any(user_id <= 0 for user_id in normalized):
        raise ValueError(RANK_EXCLUSION_USER_ID_ERROR)
    return normalized


class RankQueryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    limit: int = Field(default=default_value("seer.rank.limit"), ge=0)
    online_limit: int = Field(default=default_value("seer.rank.online_limit"), ge=0)
    lookup_limits: dict[str, int] = Field(
        default_factory=lambda: default_value("seer.rank.lookup_limits")
    )
    page_size: int = Field(default=default_value("seer.rank.page_size"), ge=1)
    display_limit: int = Field(
        default=default_value("seer.rank.display_limit"),
        ge=1,
        le=MAX_RANK_DISPLAY_LIMIT,
    )
    max_display_limit: int = Field(
        default=default_value("seer.rank.max_display_limit"),
        ge=1,
        le=MAX_RANK_DISPLAY_LIMIT,
    )
    display_limits: dict[str, int] = Field(
        default_factory=lambda: default_value("seer.rank.display_limits")
    )
    page_cache: bool = default_value("seer.rank.page_cache")
    page_cache_ttl_seconds: int = Field(
        default=default_value("seer.rank.page_cache_ttl_seconds"), ge=0
    )
    allow_stale_cache: bool = default_value("seer.rank.allow_stale_cache")
    score_search_probe_limit: int = Field(
        default=default_value("seer.rank.score_search_probe_limit"), ge=1
    )
    score_search_tie_page_limit: int = Field(
        default=default_value("seer.rank.score_search_tie_page_limit"), ge=1
    )
    page_cache_path: SQLitePath = Path(default_value("seer.rank.page_cache_path"))
    peak_subkey: int | None = Field(default=None, ge=0)
    exclusions: RankExclusionConfig = Field(default_factory=RankExclusionConfig)
    player_lookup: PlayerRankLookupConfig = Field(
        default_factory=PlayerRankLookupConfig
    )
    page_refresh: RankPageRefreshConfig = Field(default_factory=RankPageRefreshConfig)

    @field_validator("peak_subkey", mode="before")
    @classmethod
    def empty_peak_subkey_as_none(cls, value: object) -> object:
        if value == "":
            return None
        return value

    @field_validator("display_limits", mode="before")
    @classmethod
    def normalize_display_limits(cls, value: object) -> object:
        return normalize_int_mapping(value)

    @field_validator("display_limits")
    @classmethod
    def validate_display_limits(cls, value: dict[str, int]) -> dict[str, int]:
        return {
            key: limit
            for key, limit in value.items()
            if key and 1 <= limit <= MAX_RANK_DISPLAY_LIMIT
        }

    @field_validator("lookup_limits", mode="before")
    @classmethod
    def normalize_lookup_limits(cls, value: object) -> object:
        return normalize_int_mapping(value)

    @field_validator("lookup_limits")
    @classmethod
    def validate_lookup_limits(cls, value: dict[str, int]) -> dict[str, int]:
        unknown = set(value).difference(DEFAULT_RANK_PAGE_REFRESH_KEYS)
        if unknown:
            raise RankLookupLimitRankKeyError(unknown)
        if any(limit < 0 for limit in value.values()):
            raise RankLookupLimitValueError
        return {key: limit for key, limit in value.items() if key}

    @model_validator(mode="after")
    def validate_display_limit_bounds(self) -> "RankQueryConfig":
        self.display_limit = min(self.display_limit, self.max_display_limit)
        self.display_limits = {
            key: min(limit, self.max_display_limit)
            for key, limit in self.display_limits.items()
        }
        return self


class LocalRankConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    enabled: bool = default_value("seer.local_rank.enabled")
    max_players: int = Field(default=default_value("seer.local_rank.max_players"), ge=1)
    batch_limit: int = Field(default=default_value("seer.local_rank.batch_limit"), ge=1)
    auto_refresh: bool = default_value("seer.local_rank.auto_refresh")
    time: str = default_value("seer.local_rank.time")
    refresh_limit: int = Field(
        default=default_value("seer.local_rank.refresh_limit"), ge=1
    )
    refresh_max_age_hours: int = Field(
        default=default_value("seer.local_rank.refresh_max_age_hours"), ge=0
    )
    refresh_interval_seconds: float = Field(
        default=default_value("seer.local_rank.refresh_interval_seconds"), ge=0
    )
    path: SQLitePath = Path(default_value("seer.local_rank.path"))

    @field_validator("time")
    @classmethod
    def normalize_time(cls, value: str) -> str:
        return normalize_daily_time_with_seconds(
            value,
            error_message=LOCAL_RANK_REFRESH_TIME_ERROR,
        )


class TeamResourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    enabled: bool = default_value("seer.team_resource.enabled")
    times: list[str] = Field(
        default_factory=lambda: default_value("seer.team_resource.times")
    )
    commands: NormalizedStringList = Field(
        default_factory=lambda: default_value("seer.team_resource.commands")
    )
    default_threshold: int = Field(
        default=default_value("seer.team_resource.default_threshold"), ge=0
    )
    default_at_users: QQReferenceList = Field(
        default_factory=lambda: default_value("seer.team_resource.default_at_users")
    )
    query_timeout_seconds: int = Field(
        default=default_value("seer.team_resource.query_timeout_seconds"), gt=0
    )
    resource_line: str = default_value("seer.team_resource.resource_line")
    resource_message: str = default_value("seer.team_resource.resource_message")

    @field_validator("times", mode="before")
    @classmethod
    def normalize_times(cls, value: object) -> object:
        return [
            normalize_daily_time_with_seconds(
                item,
                error_message=TEAM_RESOURCE_TIME_ERROR,
            )
            for item in split_daily_time_values(
                value,
                error_message=TEAM_RESOURCE_TIME_ERROR,
            )
        ]


class RenderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    final_cache_max_size_mb: int = Field(
        default=default_value("seer.render.final_cache_max_size_mb"), gt=0
    )
    native_timeout_seconds: float = Field(
        default=default_value("seer.render.native_timeout_seconds"), gt=0
    )
    asset_memory_max_size_mb: int = Field(
        default=default_value("seer.render.asset_memory_max_size_mb"), gt=0
    )
    asset_cache_max_size_mb: int = Field(
        default=default_value("seer.render.asset_cache_max_size_mb"), gt=0
    )
    asset_fetch_max_concurrent: int = Field(
        default=default_value("seer.render.asset_fetch_max_concurrent"), ge=1, le=16
    )
    asset_negative_ttl_seconds: float = Field(
        default=default_value("seer.render.asset_negative_ttl_seconds"), ge=0
    )


class SeasonCountdownConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    autocard_name: str = default_value("seer.season.autocard_name")
    autocard_start_time: object | None = None
    autocard_end_time: object | None = None

    @field_validator("autocard_start_time", "autocard_end_time", mode="before")
    @classmethod
    def empty_time_as_none(cls, value: object) -> object:
        if value is None or value == "":
            return None
        from datetime import datetime

        if isinstance(value, datetime):
            return value
        if isinstance(value, str):
            return datetime.fromisoformat(value)
        raise ValueError("season time must be an ISO datetime")  # noqa: TRY003


class PlayerAccountConfig(BaseModel):
    """Named Seer account available to headless services and scoped aliases."""

    model_config = ConfigDict(extra="forbid", validate_default=True)

    player_id: int = Field(ge=PLAYER_ID_MIN, le=PLAYER_ID_MAX)
    name: str
    aliases: list[str] = Field(
        default_factory=lambda: default_value("templates.PlayerAccountConfig.aliases")
    )
    public: bool = default_value("templates.PlayerAccountConfig.public")
    password: str | None = Field(default=None, exclude=True, repr=False)

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError(PLAYER_ACCOUNT_NAME_ERROR)
        return normalized

    @field_validator("aliases")
    @classmethod
    def normalize_aliases(cls, value: list[str]) -> list[str]:
        return _normalize_player_account_aliases(
            value,
            error=PLAYER_ACCOUNT_ALIASES_ERROR,
        )


def _normalize_player_account_aliases(
    value: list[str],
    *,
    error: str,
) -> list[str]:
    normalized = [str(alias).strip() for alias in value]
    if any(not alias for alias in normalized):
        raise ValueError(error)
    return list(dict.fromkeys(normalized))


class ExternalReferencesConfig(BaseModel):
    """Optional SeerInfo companion links for matching query replies."""

    model_config = ConfigDict(extra="forbid", validate_default=True)

    player_query: StrictBool = default_value("seer.external_references.player_query")
    team_query: StrictBool = default_value("seer.external_references.team_query")
    server_status: StrictBool = default_value("seer.external_references.server_status")
    weekly_preview: StrictBool = default_value(
        "seer.external_references.weekly_preview"
    )
    bilibili_history: StrictBool = default_value(
        "seer.external_references.bilibili_history"
    )
    peak_pool: StrictBool = default_value("seer.external_references.peak_pool")
    peak_vote: StrictBool = default_value("seer.external_references.peak_vote")
    peak_player_rank: StrictBool = default_value(
        "seer.external_references.peak_player_rank"
    )
    peak_suit_rank: StrictBool = default_value(
        "seer.external_references.peak_suit_rank"
    )
    peak_title_rank: StrictBool = default_value(
        "seer.external_references.peak_title_rank"
    )
    peak_pet_rank: StrictBool = default_value("seer.external_references.peak_pet_rank")


class NewContentConfig(BaseModel):
    """Control which weekly-content categories expand on the root menu."""

    model_config = ConfigDict(extra="forbid", validate_default=True)

    expanded_categories: list[NewContentCategoryKey] = Field(
        default_factory=lambda: default_value("seer.new_content.expanded_categories")
    )
    auto_expand_max_items: int = Field(
        default=default_value("seer.new_content.auto_expand_max_items"), ge=0
    )
    group_awakened_cards: bool = default_value("seer.new_content.group_awakened_cards")

    @field_validator("expanded_categories", mode="before")
    @classmethod
    def validate_expanded_categories(cls, value: object) -> object:
        if not isinstance(value, list):
            return value
        unknown = [
            str(category)
            for category in value
            if category not in NEW_CONTENT_CATEGORY_KEYS
        ]
        if unknown:
            raise NewContentCategoryConfigError(unknown)
        return value

    @field_validator("expanded_categories")
    @classmethod
    def deduplicate_expanded_categories(
        cls,
        value: list[NewContentCategoryKey],
    ) -> list[NewContentCategoryKey]:
        return list(dict.fromkeys(value))


class SeerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    player_accounts: list[PlayerAccountConfig] = Field(
        default_factory=lambda: default_value("seer.player_accounts")
    )
    player_account_aliases: dict[str, list[str]] = Field(
        default_factory=lambda: default_value("seer.player_account_aliases")
    )
    player: PlayerQueryConfig = Field(default_factory=PlayerQueryConfig)
    team: TeamQueryConfig = Field(default_factory=TeamQueryConfig)
    mintmark: MintmarkQueryConfig = Field(default_factory=MintmarkQueryConfig)
    rank: RankQueryConfig = Field(default_factory=RankQueryConfig)
    local_rank: LocalRankConfig = Field(default_factory=LocalRankConfig)
    team_resource: TeamResourceConfig = Field(default_factory=TeamResourceConfig)
    render: RenderConfig = Field(default_factory=RenderConfig)
    season: SeasonCountdownConfig = Field(default_factory=SeasonCountdownConfig)
    new_content: NewContentConfig = Field(default_factory=NewContentConfig)
    external_references: ExternalReferencesConfig = Field(
        default_factory=ExternalReferencesConfig
    )
    lucky_skin_window: seer_lucky.LuckySkinWindowConfig = Field(
        default_factory=seer_lucky.LuckySkinWindowConfig
    )

    @model_validator(mode="before")
    @classmethod
    def reject_unknown_external_references(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        references = value.get("external_references")
        if not isinstance(references, dict):
            return value
        unknown = set(references).difference(ExternalReferencesConfig.model_fields)
        if unknown:
            message = ", ".join(sorted(str(key) for key in unknown))
            raise ValueError(
                "seer.external_references contains unknown key(s): " + message
            )
        return value
