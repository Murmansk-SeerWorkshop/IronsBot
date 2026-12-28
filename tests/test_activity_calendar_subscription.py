# SPDX-License-Identifier: MIT
from pathlib import Path

import tomllib

from ironsbot.config.models.messaging import MessageConfig
from tests.test_messaging_runtime_setup import _group, _messaging_resources, _private


def test_schedule_defaults_do_not_change_manual_permissions() -> None:
    config = MessageConfig.model_validate(
        {
            "messages": [
                {"id": "daily", "time": "12:00", "messages": ["a"]},
                {
                    "id": "mixed",
                    "commands": ["test"],
                    "time": "13:00",
                    "messages": ["b"],
                },
                {
                    "id": "custom",
                    "time": "14:00",
                    "feature": "custom_push",
                    "messages": ["c"],
                },
            ]
        }
    )
    assert [t.schedule_feature for t in config.scheduled_actions] == [
        "text_push",
        "text_push",
        "custom_push",
    ]
    assert config.command_actions[0].feature == "text"


def test_activity_calendar_shares_one_subscription(tmp_path: Path) -> None:
    example = (Path(__file__).parents[1] / "config.example.toml").read_text("utf-8")
    section = example.split("# EN: Both annual jobs", 1)[1].split("\n", 1)[1]
    toml = section.split("[messaging.proactive_delivery]", 1)[0].replace("# ", "")
    config = MessageConfig.model_validate(tomllib.loads(toml)["messaging"])
    tasks = config.scheduled_actions
    assert not config.schedule_feature_keys
    assert all((task.month, task.day) == (12, 31) for task in tasks)
    assert [task.time for task in tasks] == ["12:00:00", "22:00:00"]
    key = "seer_activity_push"
    service = _messaging_resources(
        tmp_path / "preferences.sqlite",
        schedules=list(tasks),
        group_policy={"1001": [key]},
        user_policy={"1002": [key]},
    )
    for conversation in (_group(1001), _private(1002)):
        assert [o.key for o in service.subscription_options(conversation)].count(
            key
        ) == 1
        assert [o.key for o in service.push_time_options(conversation)].count(key) == 1
        service._store.unsubscribe(conversation, key, key)
        assert all(
            task.subscription_id in service._store.unsubscribed_keys(conversation)
            for task in tasks
        )
