# SPDX-License-Identifier: MIT
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from apscheduler.triggers.cron import CronTrigger
from pydantic import ValidationError

from ironsbot.config.models.messaging import MessageAction
from ironsbot.core.platform import ActorRef, ConversationRef, Platform
from ironsbot.core.time import TZ_CN
from ironsbot.services.messaging.schedules import (
    register_message_schedules,
    schedule_override_trigger_kwargs,
    send_schedule,
)
from ironsbot.services.messaging.service import build_schedule_trigger_kwargs
from ironsbot.services.messaging.subscription_options import schedule_label


def action(**fields: object) -> MessageAction:
    return MessageAction.model_validate(
        {"id": "notice", "messages": ["消息"], "time": "08:00", **fields}
    )


@pytest.mark.parametrize(
    ("fields", "expected", "label"),
    [
        ({}, "2026-02-01", "每日"),
        ({"day_of_week": "fri"}, "2026-02-06", "fri"),
        ({"day": 15}, "2026-02-15", "每月15日"),
        ({"day": "last"}, "2026-02-28", "每月最后一天"),
        ({"day": 31}, "2026-03-31", "每月31日"),
        ({"month": 2, "day": 29}, "2028-02-29", "每年2月29日"),
        ({"month": 12, "day": 31}, "2026-12-31", "每年12月31日"),
        ({"date": "2026-12-31"}, "2026-12-31", "单次 2026-12-31"),
    ],
)
def test_calendar_clock_and_td(
    fields: dict[str, object], expected: str, label: str
) -> None:
    task = action(**fields)
    now = datetime.fromisoformat("2026-01-31T16:00:00+00:00").astimezone(TZ_CN)
    for clock, params in (
        ("08:00:00", build_schedule_trigger_kwargs(task)),
        ("09:12:34", schedule_override_trigger_kwargs(task, "09:12:34")),
    ):
        trigger = CronTrigger(timezone=TZ_CN, **params)
        fire = trigger.get_next_fire_time(None, now)
        assert fire == datetime.fromisoformat(f"{expected}T{clock}+08:00")
        assert f"{label} {clock}" in schedule_label(1, task, effective_time=clock)
        if task.date:
            assert trigger.get_next_fire_time(fire, fire) is None
            assert (
                trigger.get_next_fire_time(None, datetime(2027, 1, 1, tzinfo=TZ_CN))
                is None
            )


@pytest.mark.parametrize(
    "fields",
    [
        {"date": "2026-02-29"},
        {"date": "20261231"},
        {"date": "2026-12-31", "day": 31},
        {"day_of_week": "fri", "day": 15},
        {"month": 12},
        {"month": 13, "day": 1},
        {"day": 0},
        {"day": 32},
        {"day": True},
        {"day": 15, "commands": ["test"], "time": ""},
    ],
)
def test_invalid_calendar(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        action(**fields)


@pytest.mark.asyncio
async def test_shared_activity_jobs_ignore_cron_preferences() -> None:
    messaging = MagicMock()
    key = "seer_activity_push"
    messaging._config.scheduled_actions = tuple(
        action(id=name, feature=key, subscription_id=key, day=day)
        for name, day in (("first", 1), ("last", "last"))
    )
    scheduler = MagicMock()
    await register_message_schedules(scheduler, messaging)
    jobs = scheduler.add_job.call_args_list
    assert (
        len(jobs)
        == len({job.kwargs["id"] for job in jobs})
        == len(messaging._config.scheduled_actions)
    )
    assert all(job.kwargs["timezone"] == TZ_CN for job in jobs)
    messaging._store.all_time_preferences.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("feature", ["seer_activity_push", "text"])
async def test_activity_recipient_filter_depends_on_feature_and_key(
    feature: str,
) -> None:
    key = "seer_activity_push"
    task = action(feature=feature, subscription_id=key)
    messaging = MagicMock()
    messaging._schedule_sender.send = AsyncMock()
    actor = ActorRef(Platform.ONEBOT, "123")
    private = ConversationRef(Platform.ONEBOT, "private", actor.id)
    group = ConversationRef(Platform.ONEBOT, "group", "456")
    messaging._features.private_actors_for_feature.return_value = (actor,)
    messaging._features.conversations_for_feature.return_value = (group,)
    messaging._store.all_time_preferences.return_value = (
        MagicMock(conversation=private),
        MagicMock(conversation=group),
    )
    await send_schedule(task, 1, messaging=messaging)
    direct, broadcast = messaging._schedule_sender.send.await_args_list
    assert direct.args[0].private_conversations == (
        (private,) if feature == key else ()
    )
    assert broadcast.args[0].group_conversations == ((group,) if feature == key else ())
