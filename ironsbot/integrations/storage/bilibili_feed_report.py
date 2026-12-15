# SPDX-License-Identifier: MIT
"""A study verdict is an opt-in local rollout guard, never a subscription list."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from ironsbot.services.bilibili.feed_study import passed

if TYPE_CHECKING:
    from pathlib import Path

_MAX_REPORT_BYTES = 256 * 1024
logger = logging.getLogger(__name__)


def read_feed_report(data_dir: Path) -> dict[str, Any] | None:
    try:
        with (data_dir / "follow_feed_verdict.json").open("rb") as stream:
            raw = stream.read(_MAX_REPORT_BYTES + 1)
        if len(raw) <= _MAX_REPORT_BYTES:
            verdict = json.loads(raw)
            if isinstance(verdict, dict) and passed(verdict):
                return verdict
    except (OSError, ValueError, RecursionError):
        pass
    logger.warning(
        "Bilibili follow-feed evidence unavailable; keeping original polling"
    )
    return None
