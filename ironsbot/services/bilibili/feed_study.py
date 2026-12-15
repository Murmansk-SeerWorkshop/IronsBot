# SPDX-License-Identifier: MIT
"""Redacted, one-way observations for the independent follow-feed comparison."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from .follow_feed import FeedProbe, viewer_fingerprint
from .http_stats import BiliHttpStats, BiliRequestKind, BiliRequestOutcome
from .parser import dynamic_id, item_author_mid, target_dynamics_from_response

if TYPE_CHECKING:
    from collections.abc import Callable

    from .feed_shadow import FeedShadow
    from .service import BiliFeedResponse

logger = logging.getLogger(__name__)
STUDY_SECONDS = 24 * 60 * 60
OBSERVATION = "bilibili-feed-observation "


def scope_key(viewer: str, uids: set[int], probe: FeedProbe) -> str:
    config = probe.config
    scope = [viewer, sorted(uids), config.max_pages, config.verify_interval_minutes]
    return hashlib.sha256(json.dumps(scope).encode()).hexdigest()


def passed(report: dict[str, Any]) -> bool:
    """Reject missing evidence, including an empty feed with no observable changes."""
    keys = (
        "start",
        "end",
        "covered_authors",
        "target_count",
        "changes",
        "misses",
        "gaps",
        "failed_cycles",
        "original_requests",
        "probe_requests",
        "original_restricted",
        "probe_restricted",
        "safety_checks",
        "hours_observed",
    )
    if any(type(report.get(key)) is not int or report[key] < 0 for key in keys):
        return False
    return (
        report["end"] - report["start"] == STUDY_SECONDS
        and report["hours_observed"] * 3600 == STUDY_SECONDS
        and 0 < report["covered_authors"] == report["target_count"]
        and report["changes"] > 0
        and report["safety_checks"] > 0
        and not (report["misses"] or report["gaps"] or report["failed_cycles"])
        and 0 < report["probe_requests"] < report["original_requests"]
        and report["probe_restricted"] <= report["original_restricted"]
    )


def observation(  # noqa: PLR0913 - one observation per actual scheduled cycle
    response: BiliFeedResponse | None,
    uids: set[int],
    stats: BiliHttpStats,
    prior: dict[BiliRequestOutcome, int],
    *,
    at: float,
    path: str,
) -> dict[str, Any]:
    counts = stats.snapshot()[BiliRequestKind.FEED]
    rows = target_dynamics_from_response(response.data, uids) if response else []
    return {
        "at": at,
        "path": path,
        "requests": counts.total() - sum(prior.values()),
        "restricted": counts[BiliRequestOutcome.RISK_CONTROL]
        - prior.get(BiliRequestOutcome.RISK_CONTROL, 0),
        "valid": (
            response is not None
            and counts[BiliRequestOutcome.SUCCESS]
            > prior.get(BiliRequestOutcome.SUCCESS, 0)
            and response.status_code == HTTPStatus.OK
            and isinstance(response.data, dict)
            and response.data.get("code") == 0
        ),
        "posts": [
            [
                item_author_mid(post),
                published,
                hashlib.sha256(dynamic_id(post).encode()).hexdigest()[:24],
            ]
            for published, post in rows
            if dynamic_id(post)
        ],
    }


@dataclass(slots=True)
class VerifiedFeed:
    """Comparison logs the existing poll only. A validated rollout replaces it."""

    probe: FeedProbe
    stats: BiliHttpStats
    report: dict[str, Any] | None = None
    clock: Callable[[], float] = time.time
    shadow: FeedShadow | None = None

    async def __call__(
        self, cookie: str, *, uids: set[int], regular: bool
    ) -> BiliFeedResponse:
        cfg = self.probe.config
        at = self.clock()
        identity = viewer_fingerprint(cookie)
        key = scope_key(identity, uids, self.probe) if identity else None
        if (
            cfg.enabled
            and key
            and self.report
            and passed(self.report)
            and self.report.get("scope") == key
            and self.report["target_count"] == len(uids)
            and self.report["end"] <= at
        ):
            return await self.probe(cookie, uids=uids, regular=regular)
        if cfg.enabled and self.report is not None:
            logger.warning(
                "Bilibili feed rollout blocked: unverified evidence or scope"
            )
            self.report = None
        if cfg.comparison_start is None or not (
            0 <= at - cfg.comparison_start.timestamp() < STUDY_SECONDS
        ):
            return await self.probe.page(cookie, None, "")
        prior = self.stats.snapshot()[BiliRequestKind.FEED]
        result = None
        try:
            result = await self.probe.page(cookie, None, "")
            return result  # noqa: RET504 - finally records the actual response
        finally:
            sample = observation(
                result, uids, self.stats, prior, at=at, path="original"
            )
            sample.update(
                scope=key, regular=regular, start=int(cfg.comparison_start.timestamp())
            )
            logger.info("%s%s", OBSERVATION, json.dumps(sample, separators=(",", ":")))
            if self.shadow and regular and key and result and sample["valid"]:
                self.shadow.observe(cookie, result, sample, cfg)
