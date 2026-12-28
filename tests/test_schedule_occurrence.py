# SPDX-License-Identifier: MIT
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from ironsbot.core.time import TZ_CN
from ironsbot.integrations.storage.proactive_tasks import SqliteProactiveTasks
from ironsbot.services.messaging.scheduled_delivery import ScheduledMessageDelivery
from ironsbot.services.messaging.scheduled_outbound import (
    ScheduledMessageOutboundSender,
)
from ironsbot.services.messaging.schedules import planned_schedule_time
from tests.test_proactive_delivery import GROUP, PRIVATE, _delivery

if TYPE_CHECKING:
    from pathlib import Path


def test_planned_time_uses_override_except_shared_activity() -> None:
    store = Mock()
    store.get_time_preference.return_value = "09:10:11"
    task = Mock(time="08:30")
    shared = planned_schedule_time(task, "seer_activity_push", (GROUP,), store)
    assert shared.time() == time(8, 30)
    assert planned_schedule_time(task, "daily", None, store) == shared
    store.get_time_preference.assert_not_called()
    custom = planned_schedule_time(task, "daily", (GROUP,), store)
    assert custom.time() == time(9, 10, 11)


@pytest.mark.asyncio
async def test_schedule_receipts_survive_restart_per_occurrence(tmp_path: Path) -> None:
    path = tmp_path / "outbox.sqlite"
    planned = datetime.now(TZ_CN).replace(hour=8, minute=0, second=0, microsecond=0)
    event = ScheduledMessageDelivery(
        ("same", "same"),
        (PRIVATE,),
        (GROUP,),
        (),
        "schedule",
        "seer_activity_push",
        task_id="first",
        scheduled_at=planned,
    )

    async def run(item: ScheduledMessageDelivery) -> int:
        store = SqliteProactiveTasks(path)
        store.recover()
        delivery, messenger, _ = _delivery()
        await ScheduledMessageOutboundSender(replace(delivery, outbox=store)).send(item)
        return len(messenger.calls)

    units = len(event.messages) * 2
    assert await run(event) == units
    assert await run(replace(event, messages=("changed", "text"))) == 0
    assert await run(replace(event, task_id="second")) == units
    assert (
        await run(replace(event, scheduled_at=planned + timedelta(seconds=1))) == units
    )
    assert await run(replace(event, scheduled_at=planned + timedelta(days=1))) == units
    assert await run(replace(event, scheduled_at=planned - timedelta(days=1))) == 0
    with SqliteProactiveTasks(path).db.connect() as db:
        expired = db.execute("SELECT MIN(expires) FROM proactive_tasks").fetchone()
    assert expired[0] == planned.replace(hour=0).timestamp()
