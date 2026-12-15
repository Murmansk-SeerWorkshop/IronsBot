# SPDX-License-Identifier: GPL-3.0-or-later
"""Stable configuration names and defaults for official-rank exclusions."""

from ironsbot.core.project_defaults import default_value

RANK_EXCLUSION_SUPPORTED_KEYS = (
    "图鉴积分",
    "成就点数",
    "精灵图鉴",
    "皮肤图鉴",
    "套装图鉴",
    "部件图鉴",
    "座驾图鉴",
    "刻印图鉴",
    "群星牌",
    "竞技",
    "狂野",
    "专家",
    "大师",
)

# Query routing keeps longer internal keys for these three peak boards. TOML
# uses the player-facing names in RANK_EXCLUSION_SUPPORTED_KEYS.
RANK_EXCLUSION_CONFIG_KEY_BY_RANK = {
    "竞技段位": "竞技",
    "狂野段位": "狂野",
    "专家段位": "专家",
    "大师段位": "大师",
}

# Accounts created for internal Taomee testing share the same registration time.
# They are excluded from every public rank and the local sample.
DEFAULT_TAOMEE_INTERNAL_USER_IDS = tuple(
    default_value("seer.rank.exclusions.taomee_internal_user_ids")
)

# These are normal players whose pet collection totals are invalid. They remain
# eligible for all other official ranks and local samples.
DEFAULT_RANK_EXCLUSION_USER_IDS_BY_RANK = {
    key: tuple(ids)
    for key, ids in default_value("seer.rank.exclusions.user_ids_by_rank").items()
}
