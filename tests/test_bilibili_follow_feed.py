# SPDX-License-Identifier: MIT
"""The read-only experiment cannot silently promote itself into production."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import pytest
from httpx import AsyncClient, MockTransport, Request, Response
from pydantic import ValidationError

from ironsbot.core.bilibili import BiliConfig, BiliFollowFeedConfig
from ironsbot.core.time import TZ_CN
from ironsbot.integrations.http.bilibili_feed import build_feed_probe
from ironsbot.integrations.storage.bilibili_feed_report import read_feed_report
from ironsbot.services.bilibili.feed_study import (
    OBSERVATION,
    STUDY_SECONDS,
    VerifiedFeed,
    passed,
    scope_key,
)
from ironsbot.services.bilibili.follow_feed import FeedProbe, viewer_fingerprint
from ironsbot.services.bilibili.http_stats import BiliHttpStats, BiliRequestKind
from ironsbot.services.bilibili.parser import dynamic_items_from_response

if TYPE_CHECKING:
    from pathlib import Path

COOKIE = "DedeUserID=786; SESSDATA=test-only"
UIDS = {12, 18}
NOW = 1_800_000_000


def _post(key: int, uid: int = 12) -> dict[str, Any]:
    return {
        "id_str": str(key),
        "modules": {
            "module_author": {"mid": uid, "pub_ts": NOW - 100 + key},
            "module_dynamic": {"desc": {"text": "private body"}},
        },
    }


def _page(*posts: dict[str, Any], cursor: str = "") -> Response:
    return Response(
        HTTPStatus.OK,
        json={
            "code": 0,
            "data": {
                "items": list(posts),
                "has_more": bool(cursor),
                "offset": cursor,
                "update_baseline": posts[0]["id_str"] if posts else "",
            },
        },
    )


def _report(probe: FeedProbe) -> dict[str, Any]:
    fingerprint = viewer_fingerprint(COOKIE)
    assert fingerprint is not None
    return {
        "scope": scope_key(fingerprint, UIDS, probe),
        "start": NOW - STUDY_SECONDS,
        "end": NOW,
        "covered_authors": len(UIDS),
        "target_count": len(UIDS),
        "hours_observed": 24,
        "safety_checks": 23,
        "misses": 0,
        "changes": 1,
        "failed_cycles": 0,
        "gaps": 0,
        "probe_requests": 200,
        "original_requests": 220,
        "original_restricted": 0,
        "probe_restricted": 0,
    }


@pytest.mark.asyncio
async def test_probe_pages_all_authors_and_one_safety_rotation() -> None:
    calls = []
    replies = iter(
        [
            _page(_post(1), _post(2, 18)),
            Response(HTTPStatus.OK, json={"code": 0, "data": {"update_num": 0}}),
            Response(HTTPStatus.OK, json={"code": 0, "data": {"update_num": 3}}),
            _page(_post(6), _post(5, 99), cursor="next"),
            _page(_post(6), _post(4, 18), _post(1), cursor="unused"),
            _page(_post(7)),
            _page(_post(4, 18)),
            Response(HTTPStatus.OK, json={"code": 0, "data": {"update_num": 0}}),
        ]
    )

    def handle(request: Request) -> Response:
        calls.append((request.url.path.rsplit("/", 1)[-1], dict(request.url.params)))
        return next(replies)

    stats = BiliHttpStats()
    config = BiliFollowFeedConfig(enabled=True)
    async with AsyncClient(transport=MockTransport(handle)) as client:
        probe = build_feed_probe(client, config, stats)
        clock = [NOW]
        probe.clock = lambda: clock[0]
        run = VerifiedFeed(probe, stats, _report(probe), lambda: clock[0])
        await run(COOKIE, uids=UIDS, regular=True)
        empty = await run(COOKIE, uids=UIDS, regular=False)
        assert not dynamic_items_from_response(empty.data)
        clock[0] += 3600
        fresh = await run(COOKIE, uids=UIDS, regular=False)
        assert [p["id_str"] for p in dynamic_items_from_response(fresh.data)] == [
            "6",
            "4",
            "1",
        ]
        await run(COOKIE, uids=UIDS, regular=True)
        await run(COOKIE, uids=UIDS, regular=True)
    assert [name for name, _ in calls] == [
        "all",
        "update",
        "update",
        "all",
        "all",
        "space",
        "space",
        "update",
    ]
    assert calls[1][1]["update_baseline"] == "1"
    assert calls[4][1]["offset"] == "next"
    assert [calls[i][1]["host_mid"] for i in (5, 6)] == ["12", "18"]
    assert calls[-1][1]["update_baseline"] == "6"
    assert stats.snapshot()[BiliRequestKind.FEED].total() == len(calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["loop", "bad_count", "auth", "network", "restricted"]
)
async def test_failed_probe_never_commits_a_partial_cursor(failure: str) -> None:
    calls = []

    def handle(request: Request) -> Response:
        calls.append(request.url.path)
        if len(calls) == 1 or probe.failure:
            return _page(_post(1))
        if failure == "network":
            raise TimeoutError
        if failure in ("auth", "restricted"):
            return Response(
                HTTPStatus.OK, json={"code": -101 if failure == "auth" else -352}
            )
        if request.url.path.endswith("/update"):
            count = "0" if failure == "bad_count" else 1
            return Response(
                HTTPStatus.OK, json={"code": 0, "data": {"update_num": count}}
            )
        return _page(_post(4), cursor="same")

    async with AsyncClient(transport=MockTransport(handle)) as client:
        probe = build_feed_probe(client, BiliFollowFeedConfig(), BiliHttpStats())
        await probe(COOKIE, uids=UIDS, regular=True)
        if failure == "network":
            with pytest.raises(TimeoutError):
                await probe(COOKIE, uids=UIDS, regular=True)
        else:
            result = await probe(COOKIE, uids=UIDS, regular=True)
            assert not dynamic_items_from_response(result.data)
        assert probe.baseline == "1"
        assert probe.failure
        assert len(calls) == (4 if failure == "loop" else 2)
        await probe(COOKIE, uids=UIDS, regular=True)
        assert probe.path == "fallback"
        assert calls[-1].endswith("/feed/all")


@pytest.mark.asyncio
async def test_only_completed_study_for_this_login_and_scope_may_replace_original(
    tmp_path: Path,
) -> None:
    stats = BiliHttpStats()
    calls = []

    def handle(request: Request) -> Response:
        calls.append(request.url.path)
        return _page(_post(1))

    async with AsyncClient(transport=MockTransport(handle)) as client:
        probe = build_feed_probe(client, BiliFollowFeedConfig(enabled=True), stats)
        report = _report(probe)
        assert passed(report)
        for value in (
            {"end": NOW - 1},
            {"hours_observed": 23},
            {"misses": 1},
            {"covered_authors": 1},
            {"changes": 0},
            {"failed_cycles": 1},
            {"gaps": 1},
            {"probe_requests": report["original_requests"]},
        ):
            assert not passed(report | value)
        path = tmp_path / "follow_feed_verdict.json"
        for raw in ("invalid", "[]", "{}", json.dumps(report | {"gaps": 1})):
            path.write_text(raw, encoding="utf-8")
            assert read_feed_report(tmp_path) is None
        path.write_text(json.dumps(report), encoding="utf-8")
        active = VerifiedFeed(probe, stats, read_feed_report(tmp_path), lambda: NOW)
        for credentials, uids in ((COOKIE, UIDS), (COOKIE + "0", {99}), ("", UIDS)):
            await active(credentials, uids=uids, regular=True)
        assert all(path.endswith("/feed/all") for path in calls)
        assert active.report is None


@pytest.mark.asyncio
async def test_comparison_uses_one_existing_request_and_redacts_evidence(
    caplog: pytest.LogCaptureFixture,
) -> None:
    overall = BiliHttpStats()
    stats = BiliHttpStats(parent=overall)
    cfg = BiliFollowFeedConfig(comparison_start=datetime.fromtimestamp(NOW, TZ_CN))
    clock = [NOW]
    calls = []

    def handle(request: Request) -> Response:
        assert request.url.path.endswith("/feed/all")
        calls.append(clock[0])
        return _page(_post(90001), _post(2, 1234))

    async with AsyncClient(transport=MockTransport(handle)) as client:
        probe = build_feed_probe(client, cfg, stats)
        router = VerifiedFeed(probe, stats, clock=lambda: clock[0])
        with caplog.at_level(logging.INFO):
            await router(COOKIE, uids=UIDS, regular=True)
            clock[0] += STUDY_SECONDS
            await router(COOKIE, uids=UIDS, regular=False)
    assert calls == [NOW, NOW + STUDY_SECONDS]
    assert overall.snapshot()[BiliRequestKind.FEED].total() == len(calls)
    assert caplog.text.count(OBSERVATION) == 1
    sample = json.loads(
        next(msg for msg in caplog.messages if OBSERVATION in msg).split(OBSERVATION)[1]
    )
    assert sample["requests"] == len(sample["posts"]) == 1
    assert sample["valid"] and sample["regular"]
    assert all(
        secret not in caplog.text
        for secret in ("test-only", "DedeUserID", "private body")
    )
    assert sample["posts"][0][2] != "90001"


def test_bili_options_validate_defaults_overrides_and_trial_boundary() -> None:
    defaults = BiliConfig()
    assert defaults.edits.limits_for({1310714247, 42}) == {1310714247: 10}
    assert not defaults.live_socket.enabled
    assert not defaults.detail_backoff.enabled
    assert not defaults.follow_feed.enabled
    assert not BiliConfig.model_validate({"edits": {"uids": {}}}).edits.uids
    options = BiliConfig.model_validate(
        {
            "edits": {
                "limit_per_uid": 4,
                "uids": {"42": {}, "43": {"limit": 1}},
                "windows": [],
            }
        }
    )
    assert options.edits.limits_for({42, 43, 1310714247}) == {42: 4, 43: 1}
    assert options.edits.windows == []
    assert BiliConfig().edits.uids == defaults.edits.uids
    for bad in (
        {"edits": {"uids": {"012": {}}}},
        {"edits": {"uids": {"42": {"limit": 0}}}},
        {"detail_backoff": {"cooldown_seconds": [60]}},
        {"detail_backoff": {"identity_distinct_limit": False}},
        {"live_socket": {"enabled": True}},
        {"live_socket": {"trial_uid": 12, "trial_start": "2026-12-11T10:00:00"}},
        {
            "live_socket": {
                "uids": [12],
                "trial_uid": 12,
                "trial_start": "2026-12-11T10:00:00Z",
            }
        },
        {"follow_feed": {"comparison_start": "2026-12-11T10:00:00Z", "enabled": True}},
    ):
        with pytest.raises(ValidationError):
            BiliConfig.model_validate(bad)
