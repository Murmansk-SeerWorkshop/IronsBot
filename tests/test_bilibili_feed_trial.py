# SPDX-License-Identifier: MIT
"""Synthetic public IDs, fake login and HTTPX mock transport only."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from typing import TYPE_CHECKING

import httpx
import pytest

from ironsbot.core.bilibili import BiliFollowFeedConfig
from ironsbot.integrations.http.bilibili_feed import build_feed_probe
from ironsbot.services.bilibili.feed_study import (
    OBSERVATION,
    STUDY_SECONDS,
    VerifiedFeed,
    passed,
    scope_key,
)
from ironsbot.services.bilibili.follow_feed import viewer_fingerprint
from ironsbot.services.bilibili.http_stats import BiliHttpStats
from scripts import bilibili_feed_trial as trial

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any

START = int(datetime.fromisoformat("2026-12-15T00:00:00+08:00").timestamp())
LOGIN = "DedeUserID=42; SESSDATA=synthetic-only"
FIRST_UID = 11
UIDS = {FIRST_UID, 22}
HOUR = 3600
TOTAL_HOURS = 24


def _post(uid: int, key: str, published: int = START) -> dict[str, object]:
    return {
        "id_str": key,
        "modules": {"module_author": {"mid": uid, "pub_ts": published}},
    }


def _page(*items: dict[str, object]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "code": 0,
            "data": {"items": items, "has_more": False, "update_baseline": "456"},
        },
    )


def _build(client: httpx.AsyncClient, clock: list[float]) -> trial.Trial:
    stats = BiliHttpStats()
    probe = build_feed_probe(client, BiliFollowFeedConfig(), stats)
    probe.clock = lambda: clock[0]
    viewer = viewer_fingerprint(LOGIN)
    assert viewer
    scope = scope_key(viewer, UIDS, probe)
    return trial.Trial(
        trial.Window(START, scope, UIDS), stats, probe, clock=lambda: clock[0]
    )


def _sample(at: float, path: str = "original") -> dict[str, Any]:
    return {
        "at": at,
        "path": path,
        "valid": True,
        "requests": 1,
        "restricted": 0,
        "posts": [],
    }


def _base(t: trial.Trial, at: float, **overrides: object) -> dict[str, Any]:
    base = _sample(at)
    base.update(start=START, scope=t.window.scope, regular=True)
    base.update(overrides)
    return base


def _line(row: dict[str, Any]) -> bytes:
    return ("INFO " + OBSERVATION + json.dumps(row) + "\n").encode()


@pytest.mark.asyncio
async def test_real_probe_counts_update_list_and_space_but_only_feed_proves_coverage(
    tmp_path: Path,
) -> None:
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path.rsplit("/", 1)[-1])
        if paths[-1] == "update":
            return httpx.Response(200, json={"code": 0, "data": {"update_num": 1}})
        if paths[-1] == "space":
            uid = int(request.url.params["host_mid"])
            assert uid in UIDS
            return _page(_post(uid, "private-id" if uid == FIRST_UID else "space-only"))
        return _page(_post(11, "private-id"))

    clock: list[float] = [START + 5]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        t = _build(client, clock)
        with (
            (tmp_path / trial.JOURNAL).open("a+b") as journal,
            (tmp_path / "input.log").open("w+b") as log,
        ):
            t.restore(log, journal)
            for offset in (5, 1805, 3605):
                clock[0] = START + offset
                base = t.window.sample(
                    _base(t, clock[0], ignore="redacted"), original=True
                )
                await t.compare(LOGIN, base, journal)
        report = t.write(tmp_path)
    assert paths == ["all", "update", "all", "space", "space"]
    assert report["covered_authors"] == 1
    assert report["safety_recoveries"] == 1
    assert report["probe_duplicates"] == len(UIDS)
    assert report["probe_requests"] == len(paths)
    assert report["hourly"][1]["probe_requests"] == len(UIDS)
    assert not passed(report)
    for output in (trial.JOURNAL, trial.VERDICT):
        text = (tmp_path / output).read_text(encoding="utf-8")
        assert not any(
            secret in text
            for secret in (
                "private-id",
                "redacted",
                "synthetic-only",
                "space-only",
                "SESSDATA",
            )
        )


@pytest.mark.parametrize(
    "fault",
    [
        "scope",
        "uid",
        "stale",
        "future",
        "invalid",
        "restricted",
        "malformed",
        "missing",
    ],
)
@pytest.mark.asyncio
async def test_invalid_baseline_stops_before_network(
    tmp_path: Path, fault: str
) -> None:
    def forbidden(_request: httpx.Request) -> httpx.Response:
        pytest.fail("invalid baseline sent a request")

    clock: list[float] = [START + 5]
    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as client:
        t = _build(client, clock)
        base = _base(t, START + 5)
        if fault == "scope":
            base["scope"] = "another"
        elif fault == "uid":
            base["posts"] = [[999, START, "0" * 24]]
        elif fault == "stale":
            clock[0] += trial.MAX_AGE + 1
        elif fault == "future":
            base["at"] += 1
        elif fault == "invalid":
            base["valid"] = False
        elif fault == "restricted":
            base["restricted"] = 1
        elif fault == "missing":
            clock[0] += HOUR
            base["at"] = clock[0]
        with (
            (tmp_path / trial.JOURNAL).open("a+b") as journal,
            (tmp_path / "input.log").open("w+b") as log,
        ):
            log.write(
                _line(base)
                if fault != "malformed"
                else OBSERVATION.encode() + b"{broken\n"
            )
            log.seek(0)
            report = await t.watch(LOGIN, log, journal, tmp_path)
    assert report["stopped"] and report["failed_cycles"]
    assert not passed(report)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["risk", "network", "missing_cursor"])
async def test_failed_probe_stops_and_records_attempt_once(
    tmp_path: Path, failure: str
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        if failure == "network":
            message = "secret unavailable"
            raise httpx.ReadTimeout(message)
        if failure == "risk":
            return httpx.Response(200, json={"code": -352})
        return httpx.Response(
            200, json={"code": 0, "data": {"items": [], "has_more": False}}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        t = _build(client, [START + 5])
        with (
            (tmp_path / trial.JOURNAL).open("a+b") as journal,
            (tmp_path / "input.log").open("w+b") as log,
        ):
            log.write(_line(_base(t, START + 5)) + _line(_base(t, START + 1805)))
            log.seek(0)
            report = await t.watch(LOGIN, log, journal, tmp_path)
    assert report["probe_requests"] == 1
    assert report["probe_restricted"] == int(failure == "risk")
    assert report["failed_cycles"] and not passed(report)
    assert "secret unavailable" not in (tmp_path / trial.JOURNAL).read_text()


@pytest.mark.asyncio
async def test_resume_checks_source_prefix_and_never_replays_completed_requests(
    tmp_path: Path,
) -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return _page()

    clock: list[float] = [START + 5]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = _build(client, clock)
        with (
            (tmp_path / trial.JOURNAL).open("a+b") as journal,
            (tmp_path / "input.log").open("w+b") as log,
        ):
            first.restore(log, journal)
            base = _base(first, clock[0])
            log.write(_line(base))
            await first.compare(
                LOGIN, first.window.sample(base, original=True), journal
            )
            again = _build(client, clock)
            log.seek(0)
            again.restore(log, journal)
            assert again.pairs == first.pairs
            with pytest.raises(trial.TrialError, match="duplicate_or_dense"):
                await again.compare(LOGIN, base, journal)
            clock[0] += 1800
            await again.compare(LOGIN, _base(again, clock[0]), journal)
            assert again.write(tmp_path)["probe_requests"] == len(calls)
            log.seek(0)
            with pytest.raises(trial.TrialError, match="baseline_changed"):
                _build(client, clock).restore(log, journal)
    assert len(calls) == len(UIDS)


def test_verdict_needs_full_window_real_feed_coverage_savings_and_no_misses() -> None:
    window = trial.Window(START, "synthetic", UIDS)
    pairs: list[trial.Pair] = []
    for i in range(TOTAL_HOURS):
        at = START + i * HOUR + 5
        original = _sample(at)
        # Hypothetical baseline with one redirect; no claim about live savings.
        original["requests"] = 2
        candidate = _sample(at + 1, "list" if not i else "safety")
        if not i:
            original["posts"] = [
                [uid, START, hashlib.sha256(str(uid).encode()).hexdigest()[:24]]
                for uid in UIDS
            ]
            candidate["posts"] = original["posts"].copy()
        pairs.append((original, candidate))
    assert not passed(trial.summarize(window, pairs, START + STUDY_SECONDS - 1))
    result = trial.summarize(window, pairs, window.end)
    assert result["passed"] and passed(result)
    assert result["relative_delay_seconds"] == {"mean": 1, "max": 1}
    assert not passed(trial.summarize(window, pairs[1:], window.end))
    for base, _ in pairs:
        base["requests"] = 1
    assert not passed(trial.summarize(window, pairs, window.end))
    pairs[0][1]["posts"].pop()
    missed = trial.summarize(window, pairs, window.end)
    assert missed["misses"] == 1
    assert not passed(missed)


def test_start_requires_timezone_and_does_not_allow_inline_login() -> None:
    assert int(trial._start("2026-12-15T00:00:00+08:00").timestamp()) == START
    with pytest.raises(trial.TrialError):
        trial._start("2026-12-15T00:00:00")
    with pytest.raises(SystemExit):
        trial._args(
            [
                "--uid",
                "11",
                "--start",
                "2026-12-15T00:00:00Z",
                "--output-dir",
                "x",
                "--baseline-log",
                "x.log",
                "--cookie-path",
                "test",
            ]
        )


@pytest.mark.asyncio
async def test_full_default_day_resume_counts_all_http_and_rejects_more_traffic(
    tmp_path: Path,
) -> None:
    # Synthetic 00:00 Beijing start. At 23:00 the regular interval changes to 30 min.
    regular = {
        *range(5, 7 * HOUR, 1800),
        *range(7 * HOUR + 5, 23 * HOUR, 300),
        23 * HOUR + 1505,
        23 * HOUR + 3305,
    }
    boosts = {
        boundary + delay
        for boundary in range(10 * HOUR, 20 * HOUR + 1800, 1800)
        for delay in (5, 20, 60)
    }
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/update"):
            return httpx.Response(200, json={"code": 0, "data": {"update_num": 0}})
        if request.url.path.endswith("/space"):
            uid = int(request.url.params["host_mid"])
            return _page(_post(uid, str(uid)))
        return _page(*(_post(uid, str(uid)) for uid in UIDS))

    clock: list[float] = [START]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        t = _build(client, clock)
        with (
            (tmp_path / trial.JOURNAL).open("a+b") as journal,
            (tmp_path / "input.log").open("w+b") as log,
        ):
            trial._lock(journal)
            t.restore(log, journal)
            posts = [
                [uid, START, hashlib.sha256(str(uid).encode()).hexdigest()[:24]]
                for uid in UIDS
            ]
            for offset in sorted(regular | boosts):
                clock[0] = START + offset
                row = _base(t, clock[0], regular=offset in regular, posts=posts)
                log.write(_line(row))
                await t.compare(LOGIN, t.window.sample(row, original=True), journal)
            log.seek(0)
            clock[0] = t.window.end + trial.MAX_AGE
            recovered = _build(client, clock)
            summary = await recovered.watch(LOGIN, log, journal, tmp_path)
    assert summary["stopped"] == ""
    assert summary["gaps"] == summary["failed_cycles"] == summary["misses"] == 0
    assert summary["hours_observed"] == TOTAL_HOURS
    assert summary["original_requests"] == len(regular | boosts)
    assert (
        summary["probe_requests"]
        == len(calls)
        == len(regular | boosts) + summary["safety_checks"]
    )
    assert summary["covered_authors"] == summary["changes"] == len(UIDS)
    assert summary["safety_checks"] > 0
    assert summary["probe_requests"] > summary["original_requests"]
    assert not summary["passed"]
    assert json.loads((tmp_path / trial.VERDICT).read_text(encoding="utf-8")) == summary


@pytest.mark.asyncio
async def test_interrupted_attempt_never_reissued(tmp_path: Path) -> None:
    def forbidden(_request: httpx.Request) -> httpx.Response:
        pytest.fail("must not replay an uncertain attempt")

    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as client:
        t = _build(client, [START + 5])
        with (
            (tmp_path / trial.JOURNAL).open("a+b") as journal,
            (tmp_path / "input.log").open("w+b") as log,
        ):
            t.restore(log, journal)
            row = _base(t, START + 5)
            log.write(_line(row))
            log.seek(0)
            trial._append(journal, {"original": t.window.sample(row, original=True)})
            result = await t.watch(LOGIN, log, journal, tmp_path)
    assert result["stopped"] == "interrupted_request"
    assert result["probe_requests"] == 0
    assert not result["passed"]


def test_boost_gap_and_partial_marker_do_not_schedule_catchup(tmp_path: Path) -> None:
    window = trial.Window(START + 10 * HOUR, "scope", UIDS)
    cadence = trial.Cadence(window)
    with pytest.raises(trial.TrialError, match="missing_boost"):
        cadence.check(window.start + 20)
    with (tmp_path / "input.log").open("w+b") as log:
        log.write(OBSERVATION.encode() + b'{"unfinished":')
        log.seek(0)
        assert trial._read_baseline(log, window) is None
        assert log.tell() == 0
        size = trial._check_log(log, 0)
        log.truncate(0)
        with pytest.raises(trial.TrialError, match="truncated_log"):
            trial._check_log(log, size)


@pytest.mark.asyncio
async def test_verified_feed_emits_matching_baseline_for_independent_probe(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return _page(_post(11, "synthetic-first"), _post(33, "unmonitored"))

    clock: list[float] = [START + 5]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        original_stats = BiliHttpStats()
        config = BiliFollowFeedConfig(
            comparison_start=trial._start("2026-12-15T00:00:00+08:00")
        )
        baseline = VerifiedFeed(
            build_feed_probe(client, config, original_stats),
            original_stats,
            clock=lambda: clock[0],
        )
        with caplog.at_level(logging.INFO, logger=VerifiedFeed.__module__):
            await baseline(LOGIN, uids=set(UIDS), regular=True)
        (row,) = [
            message for message in caplog.messages if message.startswith(OBSERVATION)
        ]
        assert "synthetic-" not in row and "unmonitored" not in row
        t = _build(client, clock)
        with (
            (tmp_path / trial.JOURNAL).open("a+b") as journal,
            (tmp_path / "input.log").open("w+b") as log,
        ):
            t.restore(log, journal)
            log.write(b"other log line\nINFO " + row.encode() + b"\n")
            log.seek(0)
            sample = trial._read_baseline(log, t.window)
            assert sample is not None and sample["regular"]
            clock[0] += 1
            await t.compare(LOGIN, sample, journal)
            assert trial._read_baseline(log, t.window) is None
        report = t.write(tmp_path)
    assert paths == ["/x/polymer/web-dynamic/v1/feed/all"] * 2
    assert report["probe_requests"] == report["original_requests"] == 1
    assert report["covered_authors"] == report["changes"] == 1
    assert report["misses"] == 0 and not report["passed"]


def test_only_dedicated_directory_allowed(tmp_path: Path) -> None:
    log = tmp_path / "baseline.log"
    log.touch()
    output = tmp_path / "trial"
    args = trial._args(
        [
            "--uid",
            "11",
            "--uid",
            "22",
            "--start",
            "2026-12-15T00:00:00+08:00",
            "--output-dir",
            str(output),
            "--baseline-log",
            str(log),
        ]
    )
    assert trial._paths(args) == (log, output)
    existing = output / "unrelated"
    existing.touch()
    with pytest.raises(trial.TrialError, match="directory_not_dedicated"):
        trial._paths(args)
    assert existing.exists()
    args.output_dir = tmp_path
    with pytest.raises(trial.TrialError, match="invalid_folder"):
        trial._paths(args)


@pytest.mark.asyncio
async def test_partial_final_record_cannot_pass_after_grace(tmp_path: Path) -> None:
    def forbidden(_request: httpx.Request) -> httpx.Response:
        pytest.fail("must not catch up after the trial window")

    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as client:
        t = _build(client, [START + STUDY_SECONDS + trial.MAX_AGE])
        with (
            (tmp_path / trial.JOURNAL).open("a+b") as journal,
            (tmp_path / "input.log").open("w+b") as log,
        ):
            log.write(OBSERVATION.encode() + b'{"unfinished":')
            log.seek(0)
            report = await t.watch(LOGIN, log, journal, tmp_path)
    assert report["failed_cycles"] and not report["passed"]
    assert report["probe_requests"] == 0
