# SPDX-License-Identifier: GPL-3.0-or-later
"""Vote presentation must not mix modes, rounds, or counts."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

import pytest

from ironsbot.integrations.seer_data.peak_pool_vote_renderer import (
    render_peak_pool_vote,
)
from ironsbot.integrations.storage.render_cache import FileRenderCache
from ironsbot.services.seer.peak import (
    PeakPetSnapshot,
    PeakVoteItemSnapshot,
    PeakVotePoolInput,
)
from ironsbot.services.seer.peak_modes import PeakType
from ironsbot.services.seer.render_fallbacks import peak_vote_text
from ironsbot.services.seer.rendering.cache_key import render_request_cache_key
from ironsbot.services.seer.rendering.peak_pool_vote import present_peak_pool_vote
from ironsbot.services.seer.rendering.pet_image_assets import PetImageAssets

if TYPE_CHECKING:
    from pathlib import Path

    from ironsbot.services.seer.images import SeerImageSource
    from ironsbot.services.seer.rendering import HtmlTemplateRenderer

_TIME = "2026-12-15 10:00"
_ASSETS = PetImageAssets(pet_heads=(), type_icons=())


def _pool() -> PeakVotePoolInput:
    return PeakVotePoolInput(
        title="分组",
        period="测试时段",
        items=(PeakVoteItemSnapshot(id=1, name="测试", score=12),),
        pets=(),
        round_id=1,
    )


@pytest.mark.parametrize(
    ("mode", "title"),
    [(PeakType.STANDARD, "竞技池票选"), (PeakType.MASTER, "大师模式票选")],
)
def test_vote_template_and_fallback_match(mode: PeakType, title: str) -> None:
    pools = (replace(_pool(), mode=mode),)
    document = present_peak_pool_vote(pools, _TIME, _ASSETS)
    assert document.templates["vote_title"] == title
    score = "热度 12" if mode is PeakType.MASTER else "12"
    assert peak_vote_text(pools, _TIME) == f"{title}\n{_TIME}\n分组：测试 {score}"


@pytest.mark.asyncio
async def test_concurrent_vote_cold_then_hot(tmp_path: Path) -> None:
    cache = FileRenderCache(
        tmp_path,
        1024 * 1024,
        version_getter=lambda: "test",
        category_available=lambda _: True,
    )
    calls = []

    async def receipt(**kwargs: Any) -> bytes:
        data = kwargs["templates"]
        calls.append(data["vote_title"])
        receipt_id = len(calls)
        await asyncio.sleep(0)
        assert data["is_master"] == (data["vote_title"] == "大师模式票选")
        return f"{data['vote_title']}:{receipt_id}".encode()

    async def query(mode: PeakType, round_id: int) -> bytes:
        return await render_peak_pool_vote(
            cache,
            cast("SeerImageSource", object()),
            cast("HtmlTemplateRenderer", receipt),
            (replace(_pool(), mode=mode, round_id=round_id),),
            _TIME,
        )

    cases = ((PeakType.STANDARD, 1), (PeakType.MASTER, 1), (PeakType.MASTER, 2))
    cold = await asyncio.gather(*(query(*case) for case in cases))
    hot = await asyncio.gather(*(query(*case) for case in reversed(cases)))
    assert cold[0].startswith("竞技池票选:".encode())
    assert cold[1] != cold[2]
    assert all(item.startswith("大师模式票选:".encode()) for item in cold[1:])
    assert hot == cold[::-1]
    assert len(calls) == len(cases)


def test_master_groups_follow_type_not_position() -> None:
    pools = tuple(
        replace(_pool(), title=t, mode=PeakType.MASTER) for t in ("下调", "上调")
    )
    document = present_peak_pool_vote(pools, _TIME, _ASSETS)
    assert [pool.title for pool in document.pools] == ["下调", "上调"]
    assert peak_vote_text(pools, _TIME).endswith(
        "下调：测试 热度 12\n上调：测试 热度 12"
    )


def test_vote_cache_separates_round_mode_and_score() -> None:
    pool = _pool()
    pets = (PeakPetSnapshot(1, "甲", 1, 2), PeakPetSnapshot(2, "乙", 2, 3))
    cases = (
        pool,
        replace(pool, mode=PeakType.MASTER),
        replace(pool, round_id=2),
        replace(pool, items=(replace(pool.items[0], score=13),)),
        replace(pool, mode=PeakType.MASTER, pets=pets),
        replace(pool, mode=PeakType.MASTER, pets=pets[::-1]),
    )
    keys = {
        render_request_cache_key("peak_pool_vote", (_TIME, (case,))) for case in cases
    }
    assert len(keys) == len(cases)


def test_vote_text_uses_candidate_name_when_rank_nick_is_empty() -> None:
    pool = replace(
        _pool(),
        mode=PeakType.MASTER,
        title="上调",
        pets=(PeakPetSnapshot(1, "候选精灵", 1, 1),),
        items=(PeakVoteItemSnapshot(1, "", 12),),
    )
    empty = replace(pool, title="下调", items=())
    assert peak_vote_text((pool, empty), _TIME).endswith(
        "上调：候选精灵 热度 12\n下调：暂无数据"
    )


def test_vote_rejects_mixed_modes() -> None:
    pools = (_pool(), replace(_pool(), mode=PeakType.MASTER))
    with pytest.raises(ValueError, match="同一模式"):
        present_peak_pool_vote(pools, _TIME, _ASSETS)
