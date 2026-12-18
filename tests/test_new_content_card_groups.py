# SPDX-License-Identifier: GPL-3.0-or-later
from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from ironsbot.config.models.seer import NewContentConfig
from ironsbot.services.seer.autocard import AutocardDataset, AutocardService
from ironsbot.services.seer.new_content import (
    NewContentIndex,
    NewContentIndexItem,
    NewContentSnapshot,
    _snapshot_from_index,
)
from ironsbot.services.seer.new_content_details import NewContentDetailService
from ironsbot.services.seer.new_content_menu import (
    NewContentMenuLayout,
    build_new_content_menu,
)


def _card(key: int, target: int | None = None) -> NewContentIndexItem:
    return NewContentIndexItem(
        "autocard_card",
        key,
        "同名",
        key,
        {
            "id": key,
            "name": "同名",
            "compose": int(target is None),
            "composeTo": target or 0,
        },
        "modified",
    )


def _snapshot(*cards: NewContentIndexItem, group: bool = True) -> NewContentSnapshot:
    index = NewContentIndex(
        "config", "cycle", baseline_established=True, items=cards, category_states=()
    )
    return _snapshot_from_index(index, group=group)


def test_group_before_numbering_and_preview() -> None:
    assert NewContentConfig().group_awakened_cards
    cards = tuple(
        card for i in range(6, 0, -1) for card in (_card(120 - i), _card(i, 120 - i))
    )
    snapshot = _snapshot(*cards)
    root = build_new_content_menu(
        snapshot,
        NewContentMenuLayout(
            ("autocard_card",), expanded_categories=frozenset({"autocard_card"})
        ),
    )
    assert [choice.key for choice in root.choices] == [
        "a",
        "a1",
        "a2",
        "a3",
        "a4",
        "a5",
    ]
    focused = build_new_content_menu(
        snapshot,
        NewContentMenuLayout(("autocard_card",), focused_category="autocard_card"),
    )
    assert len(focused.choices) == len(cards) // 2
    assert root.choices[-1].action == focused.choices[4].action
    fifth = root.choices[-1].action.item
    assert fifth and fifth.awakened
    assert (fifth.entity_id, fifth.awakened.entity_id) == (5, 115)


def test_missing_or_ambiguous_links_do_not_create_pairs() -> None:
    snapshot = _snapshot(_card(7, 91), _card(8, 91), _card(91), _card(92), _card(9, 93))
    assert [item.entity_id for item in snapshot.items] == [7, 8, 9, 91, 92]
    assert not any(item.awakened for item in snapshot.items)


@pytest.mark.asyncio
async def test_ambiguous_card_details_never_pick_the_first_parent() -> None:
    cards = (_card(7, 91), _card(8, 91), _card(9, 91), _card(91))
    repository = Mock()
    repository.load.return_value = AutocardDataset(
        tuple(card.payload for card in cards), (), {}
    )
    service = NewContentDetailService(
        Mock(), Mock(), Mock(), AutocardService(repository), lambda _: nullcontext()
    )
    snapshot = _snapshot(*cards)
    for item in snapshot.items:
        detail = await service.select(snapshot, item)
        assert detail is not None and not isinstance(detail, str)
        assert "普通ID：" not in detail.text and "觉醒ID：" not in detail.text
    partial = _snapshot(cards[0], cards[-1])
    assert len(partial.items) == 1
    detail = await service.select(partial, partial.items[0])
    assert detail is not None and not isinstance(detail, str)
    assert "普通ID：" not in detail.text
    assert "ID：7，" in detail.text and "ID：91，" in detail.text


@pytest.mark.asyncio
@pytest.mark.parametrize("group", [True, False])
async def test_single_awakened_update_and_detail(*, group: bool) -> None:
    base, awakened = _card(7, 91), _card(91)
    repository = Mock()
    repository.load.return_value = AutocardDataset(
        (base.payload, awakened.payload), (), {}
    )
    service = NewContentDetailService(
        Mock(), Mock(), Mock(), AutocardService(repository), lambda _: nullcontext()
    )
    snapshot = _snapshot(awakened, group=group)
    assert [item.entity_id for item in snapshot.items] == [awakened.entity_id]
    detail = await service.select(snapshot, snapshot.items[0])
    assert detail is not None and not isinstance(detail, str)
    assert ("普通ID：7" in detail.text) is group
    both = _snapshot(awakened, base, group=group)
    assert [item.entity_id for item in both.items] == ([7] if group else [7, 91])
