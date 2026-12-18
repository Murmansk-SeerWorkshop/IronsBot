# SPDX-License-Identifier: MIT
# ruff: noqa: T201
"""Bundle reviewed first-use dates; refactors and local Git objects are irrelevant."""

from __future__ import annotations

import json
import sys
from argparse import ArgumentParser
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

ROOT = Path(__file__).resolve().parent.parent
INTRODUCTIONS_PATH = ROOT / "docs" / "command-first-use.json"
MANIFEST_PATH = ROOT / "ironsbot" / "_generated" / "poke_command_introductions.json"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _command_ids() -> tuple[str, ...]:
    """Build public command metadata without application startup or state stores."""
    from ironsbot.config.loader import load_settings
    from ironsbot.services.about import about_command_contracts
    from ironsbot.services.activity.command_contracts import activity_command_contracts
    from ironsbot.services.ai.command_contracts import (
        ai_chat_command_contracts,
        ai_intent_command_contracts,
    )
    from ironsbot.services.bilibili.command_contracts import bilibili_command_contracts
    from ironsbot.services.help_commands import help_command_contracts
    from ironsbot.services.messaging.command_contracts import (
        messaging_command_contracts,
    )
    from ironsbot.services.messaging.meeting import meeting_command_contracts
    from ironsbot.services.messaging.sendpic import (
        SendpicCommands,
        sendpic_command_contracts,
    )
    from ironsbot.services.messaging.topic_commands import topic_command_contracts
    from ironsbot.services.official_identity_info import (
        official_identity_info_command_contracts,
    )
    from ironsbot.services.operations.data_sync_commands import (
        data_sync_command_contracts,
    )
    from ironsbot.services.operations.docker_commands import docker_command_contracts
    from ironsbot.services.operations.server_status_commands import (
        server_status_command_contracts,
    )
    from ironsbot.services.pet_config_commands import pet_config_command_contracts
    from ironsbot.services.seer.command_contracts import seer_command_contracts
    from ironsbot.services.seer.lucky_skin_commands import (
        lucky_skin_window_command_contracts,
    )
    from ironsbot.services.seer.player_id_resolver import PlayerIdResolver
    from ironsbot.services.seer.rank_command_contracts import (
        rank_help_command_contracts,
    )
    from ironsbot.services.team.resource_commands import team_resource_command_contracts

    settings = load_settings(ROOT / "config.example.toml", env={})
    pictures = SendpicCommands(
        settings.messaging.sendpic, command_starts=tuple(settings.bot.command_start)
    )
    # Matchers are never executed while collecting contract IDs.
    resolver = PlayerIdResolver(lambda *_: None, lambda _: None)
    team = settings.seer.team_resource
    contracts = (
        *about_command_contracts(),
        *official_identity_info_command_contracts(),
        *help_command_contracts(),
        *activity_command_contracts(),
        *ai_chat_command_contracts(enabled=settings.ai.enabled),
        *ai_intent_command_contracts(settings),
        *bilibili_command_contracts(),
        *messaging_command_contracts(settings.messaging),
        *topic_command_contracts(),
        *meeting_command_contracts(tuple(settings.messaging.meeting.commands)),
        *sendpic_command_contracts(pictures),
        *data_sync_command_contracts(),
        *docker_command_contracts(),
        *server_status_command_contracts(),
        *pet_config_command_contracts(
            enabled=settings.pet_config.enabled,
            image_commands=pictures.exact_command_texts,
        ),
        *seer_command_contracts(resolver, image_commands=pictures.exact_command_texts),
        *lucky_skin_window_command_contracts(resolver.has_reference_choices),
        *rank_help_command_contracts(resolver),
        *team_resource_command_contracts(
            enabled=team.enabled, query_commands=tuple(team.commands)
        ),
    )
    return tuple(sorted(contract.id for contract in contracts))


def _reviewed_introductions(path: Path) -> dict[str, str]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(payload, dict)
        or set(payload) != {"schema_version", "date_policy", "commands"}
        or type(payload.get("schema_version")) is not int
        or payload["schema_version"] != 1
        or payload.get("date_policy") != "first_usable"
        or not isinstance(payload.get("commands"), dict)
    ):
        message = "Invalid reviewed command first-use metadata"
        raise ValueError(message)
    commands: dict[str, str] = {}
    for command_id, value in payload["commands"].items():
        if (
            not isinstance(command_id, str)
            or not command_id
            or not isinstance(value, str)
        ):
            message = "Invalid command first-use entry"
            raise ValueError(message)
        if datetime.fromisoformat(value).tzinfo is None:
            message = "Command first-use timestamps require a timezone"
            raise ValueError(message)
        commands[command_id] = value
    return commands


def build_manifest(command_ids: Iterable[str]) -> dict[str, object]:
    from ironsbot.services.messaging.command_recommendations import (
        BASELINE_COMMIT,
        MANIFEST_VERSION,
    )

    wanted = set(command_ids)
    commands = {
        command_id: introduced
        for command_id, introduced in _reviewed_introductions(
            INTRODUCTIONS_PATH
        ).items()
        if command_id in wanted
    }
    return {
        "schema_version": MANIFEST_VERSION,
        "baseline_commit": BASELINE_COMMIT,
        "commands": commands,
    }


def main(*, output_path: Path = MANIFEST_PATH) -> None:
    if output_path.resolve() == INTRODUCTIONS_PATH.resolve():
        message = "Generated output must not overwrite reviewed first-use data"
        raise ValueError(message)
    manifest = build_manifest(_command_ids())
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    try:
        display_path = output_path.relative_to(ROOT)
    except ValueError:
        display_path = output_path
    commands = manifest["commands"]
    assert isinstance(commands, dict)
    print(f"Generated {display_path}: {len(commands)} promoted commands")


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--output", type=Path, default=MANIFEST_PATH)
    args = parser.parse_args()
    main(output_path=args.output)
