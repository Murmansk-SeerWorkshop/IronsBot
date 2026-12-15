# SPDX-License-Identifier: MIT
"""Compare one diagnostic follow-feed probe to each real, opt-in baseline poll."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, TypeGuard

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ironsbot.core.bilibili import BiliFollowFeedConfig, BiliPollingConfig
from ironsbot.core.time import TZ_CN
from ironsbot.integrations.http.bilibili_feed import build_feed_probe
from ironsbot.services.bilibili.feed_study import (
    OBSERVATION,
    STUDY_SECONDS,
    observation,
    passed,
    scope_key,
)
from ironsbot.services.bilibili.follow_feed import FeedProbe, viewer_fingerprint
from ironsbot.services.bilibili.http_stats import BiliHttpStats, BiliRequestKind
from ironsbot.services.bilibili.monitor import SEER_OFFICIAL_UID
from ironsbot.services.bilibili.schedule import (
    boost_schedule_entries,
    boost_slots_at,
    current_interval_minutes,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import BinaryIO

COOKIE = ROOT / "data/diagnostics/bilibili_cookie.txt"
JOURNAL = "follow_feed_observations.jsonl"
VERDICT = "follow_feed_verdict.json"
HOUR = 3600
MAX_AGE = 12
MIN_INTERVAL = 5
REGULAR_TOLERANCE = 65
POST_FIELDS = 3
MAX_LINE = 1024 * 1024
HASH = re.compile("[0-9a-f]{24}")
Sample = dict[str, Any]
Pair = tuple[Sample, Sample]


class TrialError(Exception):
    """All messages are fixed reason codes, never upstream text or arguments."""


def _check(condition: object, reason: str) -> None:
    if not condition:
        raise TrialError(reason)


def _start(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    _check(parsed.utcoffset() is not None and parsed.microsecond == 0, "invalid_start")
    return parsed


def _diagnostic_cookie() -> str:
    # A fixed path only: no user-selected login path, environment or runtime config.
    _check(
        COOKIE.resolve() == COOKIE and COOKIE.is_file() and COOKIE.stat().st_nlink == 1,
        "diagnostic_login_required",
    )
    return COOKIE.read_text(encoding="utf-8").strip()


def _number(value: object) -> TypeGuard[float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _clean_post(row: object, uids: set[int]) -> list[Any]:
    if not isinstance(row, list) or len(row) != POST_FIELDS:
        raise TrialError("invalid_post")
    uid, published, digest = row
    _check(type(uid) is int and uid in uids, "wrong_author")
    _check(type(published) is int and published > 0, "invalid_time")
    _check(
        isinstance(digest, str) and HASH.fullmatch(digest) is not None, "invalid_hash"
    )
    return [uid, published, digest]


@dataclass(frozen=True)
class Window:
    start: int
    scope: str
    uids: set[int]

    @property
    def end(self) -> int:
        return self.start + STUDY_SECONDS

    def sample(self, raw: Sample, *, original: bool) -> Sample:
        _check(isinstance(raw, dict), "invalid_sample")
        at = raw.get("at")
        _check(_number(at) and self.start <= at < self.end, "outside_window")
        path = raw.get("path")
        requests, restricted = raw.get("requests"), raw.get("restricted")
        _check(
            type(requests) is int
            and type(restricted) is int
            and 0 <= restricted <= requests
            and type(raw.get("valid")) is bool
            and isinstance(raw.get("posts"), list),
            "invalid_measurements",
        )
        clean = {
            "at": at,
            "path": path,
            "requests": requests,
            "restricted": restricted,
            "valid": raw["valid"],
            "posts": [_clean_post(post, self.uids) for post in raw["posts"]],
        }
        _check(all(post[1] <= at for post in clean["posts"]), "future_publication")
        if original:
            _check(
                path == "original" and type(raw.get("regular")) is bool,
                "invalid_original",
            )
            _check(
                raw.get("scope") == self.scope and raw.get("start") == self.start,
                "scope_mismatch",
            )
            clean["regular"] = raw["regular"]
        else:
            _check(
                path in ("list", "updated", "probe", "safety", "fallback"),
                "invalid_path",
            )
        return clean


@dataclass
class Side:
    first: dict[tuple[int, str], float] = field(default_factory=dict)
    authors: set[int] = field(default_factory=set)
    safety_first: int = 0
    repeats: int = 0
    lag: list[float] = field(default_factory=list)

    def add(self, sample: Sample, start: int, hourly: Sample, label: str) -> None:
        if not sample["valid"]:
            return
        for uid, published, digest in sample["posts"]:
            if sample["path"] in ("list", "updated"):
                self.authors.add(uid)
            if published < start:
                continue
            key = uid, digest
            if key in self.first:
                self.repeats += 1
                hourly[f"{label}_duplicates"] += 1
                continue
            self.first[key] = sample["at"]
            self.lag.append(sample["at"] - published)
            hourly[f"{label}_delay_seconds"].append(self.lag[-1])
            if sample["path"] == "safety":
                self.safety_first += 1
                hourly["safety_recoveries"] += 1


def _latency(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    return {"mean": round(sum(values) / len(values), 3), "max": round(max(values), 3)}


def _usable(row: Sample) -> bool:
    return (
        row["valid"]
        and row["requests"] > 0
        and not row["restricted"]
        and row["path"] != "fallback"
    )


def summarize(
    window: Window, pairs: list[Pair], now: float, reason: str = ""
) -> Sample:
    end = min(window.end, max(window.start, int(now)))
    hours: list[Sample] = [
        {
            "start": at,
            "original_requests": 0,
            "probe_requests": 0,
            "original_restricted": 0,
            "probe_restricted": 0,
            "pairs": 0,
            "safety_recoveries": 0,
            "misses": 0,
            "original_duplicates": 0,
            "probe_duplicates": 0,
            "original_delay_seconds": [],
            "probe_delay_seconds": [],
        }
        for at in range(window.start, window.end, HOUR)
    ]
    original, probe = Side(), Side()
    failures = safety = 0
    for base, candidate in pairs:
        if not (_usable(base) and _usable(candidate)):
            failures += 1
        else:
            hours[int(base["at"] - window.start) // HOUR]["pairs"] += 1
            safety += int(candidate["path"] == "safety")
        for label, sample, side in (
            ("original", base, original),
            ("probe", candidate, probe),
        ):
            hour = hours[int(sample["at"] - window.start) // HOUR]
            for metric in ("requests", "restricted"):
                hour[f"{label}_{metric}"] += sample[metric]
            side.add(sample, window.start, hour, label)
    for key in original.first.keys() - probe.first.keys():
        hours[int(original.first[key] - window.start) // HOUR]["misses"] += 1
    for hour in hours:
        for field_name in ("original_delay_seconds", "probe_delay_seconds"):
            hour[field_name] = _latency(hour[field_name])
    complete = [hour for hour in hours if hour["start"] + HOUR <= end]
    observed = sum(hour["pairs"] > 0 for hour in complete)
    matched = probe.first.keys() & original.first.keys()
    report: Sample = {
        "start": window.start,
        "end": end,
        "scope": window.scope,
        "covered_authors": len(probe.authors),
        "target_count": len(window.uids),
        "changes": len(original.first),
        "misses": len(original.first.keys() - probe.first.keys()),
        "gaps": len(complete) - observed + int(bool(reason)),
        "failed_cycles": max(failures, int(bool(reason))),
        "safety_checks": safety,
        "hours_observed": observed,
        "hourly": hours,
        "stopped": reason,
        "safety_recoveries": probe.safety_first,
        "original_duplicates": original.repeats,
        "probe_duplicates": probe.repeats,
        "original_delay_seconds": _latency(original.lag),
        "probe_delay_seconds": _latency(probe.lag),
        "relative_delay_seconds": _latency(
            [probe.first[key] - original.first[key] for key in matched]
        ),
    }
    for name in (
        "original_requests",
        "probe_requests",
        "original_restricted",
        "probe_restricted",
    ):
        report[name] = sum(hour[name] for hour in hours)
    report["passed"] = passed(report)
    return report


def _check_log(log: BinaryIO, previous_size: int) -> int:
    source = os.fstat(log.fileno())
    _check(os.path.samestat(source, Path(log.name).stat()), "replaced_log")
    _check(source.st_size >= max(previous_size, log.tell()), "truncated_log")
    return source.st_size


def _read_baseline(log: BinaryIO, window: Window) -> Sample | None:
    marker = OBSERVATION.encode()
    while True:
        offset = log.tell()
        raw = log.readline(MAX_LINE)
        _check(len(raw) < MAX_LINE, "oversize_line")
        if not raw.endswith(b"\n"):
            log.seek(offset)
            return None
        if marker in raw:
            return window.sample(json.loads(raw.split(marker, 1)[1]), original=True)


@dataclass
class Cadence:
    """Check defaults against observed ticks; never generate a poll from a clock."""

    window: Window
    polling: BiliPollingConfig = field(default_factory=BiliPollingConfig)
    regular: float | None = None
    boosts: list[float] = field(init=False)
    previous: float = 0
    seen_official: set[str] = field(default_factory=set)
    completed: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        first = datetime.fromtimestamp(self.window.start, TZ_CN)
        self.boosts = sorted(
            at
            for day in (first, first + timedelta(days=1))
            for entry in boost_schedule_entries(self.polling)
            if self.window.start
            <= (
                at := day.replace(
                    hour=entry.hour,
                    minute=entry.minute,
                    second=entry.second,
                ).timestamp()
            )
            < self.window.end
        )

    def _slots(self, tick: float) -> set[str]:
        return {
            slot.key
            for slot in boost_slots_at(
                self.polling, datetime.fromtimestamp(tick, TZ_CN)
            )
            if slot.starts_at.timestamp() >= self.window.start
        }

    def check(self, at: float) -> None:
        interval = current_interval_minutes(
            self.polling, datetime.fromtimestamp(at - REGULAR_TOLERANCE, TZ_CN)
        )
        # The minute scheduler may see a changed interval only on the next tick.
        _check(
            at - (self.regular or self.window.start)
            <= interval * 60 + REGULAR_TOLERANCE,
            "missing_regular",
        )
        while self.boosts and at > self.boosts[0] + MAX_AGE:
            _check(self._slots(self.boosts[0]) <= self.completed, "missing_boost")
            self.boosts.pop(0)

    def accept(self, base: Sample, at: float) -> None:
        self.check(base["at"])
        _check(0 <= at - base["at"] <= MAX_AGE, "stale_or_future")
        _check(base["at"] - self.previous >= MIN_INTERVAL, "duplicate_or_dense")
        official = {
            digest for uid, _, digest in base["posts"] if uid == SEER_OFFICIAL_UID
        }
        if self.boosts and 0 <= base["at"] - self.boosts[0] <= MAX_AGE:
            slots = self._slots(self.boosts.pop(0))
            if official - self.seen_official:
                self.completed.update(slots)
        elif not base["regular"]:
            raise TrialError("unexpected_boost")
        self.seen_official.update(official)
        if base["regular"]:
            interval = current_interval_minutes(
                self.polling, datetime.fromtimestamp(base["at"], TZ_CN)
            )
            _check(
                self.regular is None
                or base["at"] - self.regular >= interval * 60 - MAX_AGE,
                "dense_regular",
            )
            self.regular = base["at"]
        self.previous = base["at"]


def _append(file: BinaryIO, data: Sample) -> None:
    file.write(
        json.dumps(data, separators=(",", ":"), allow_nan=False).encode() + b"\n"
    )
    file.flush()
    os.fsync(file.fileno())


@dataclass
class Trial:
    window: Window
    stats: BiliHttpStats
    probe: FeedProbe
    pairs: list[Pair] = field(default_factory=list)
    cadence: Cadence = field(init=False)
    clock: Callable[[], float] = time.time

    def __post_init__(self) -> None:
        self.cadence = Cadence(self.window)

    def restore(self, log: BinaryIO, journal: BinaryIO) -> None:
        header = {"scope": self.window.scope, "start": self.window.start}
        journal.seek(0)
        first = journal.readline()
        if not first:
            _append(journal, header)
            return
        _check(json.loads(first) == header, "different_trial")
        for line in journal:
            saved = json.loads(line)
            _check("original" in saved, "previous_failure")
            base = _read_baseline(log, self.window)
            if base is None or base != saved["original"]:
                raise TrialError("baseline_changed")
            # A prepared cycle with no result may already have reached the network.
            following = journal.readline()
            _check(following.endswith(b"\n"), "interrupted_request")
            candidate = self.window.sample(
                json.loads(following)["probe"], original=False
            )
            self.cadence.accept(base, candidate["at"])
            self.pairs.append((base, candidate))
            _check(_usable(base) and _usable(candidate), "failed_cycle")

    async def compare(self, cookie: str, base: Sample, journal: BinaryIO) -> None:
        at = self.clock()
        _check(at < self.window.end, "late_cycle")
        self.cadence.accept(base, at)
        if self.pairs:
            _check(at - self.pairs[-1][1]["at"] >= MIN_INTERVAL, "dense_probe")
        _append(journal, {"original": base})
        prior = self.stats.snapshot()[BiliRequestKind.FEED]
        response = None
        try:
            if _usable(base):
                response = await self.probe(
                    cookie, uids=set(self.window.uids), regular=base["regular"]
                )
        except Exception as exc:  # no exception text in evidence
            raise TrialError("probe_exception") from exc
        finally:
            candidate = observation(
                response,
                self.window.uids,
                self.stats,
                prior,
                at=at,
                path=self.probe.path,
            )
            if self.probe.failure or not _usable(base):
                candidate["valid"] = False
            candidate = self.window.sample(candidate, original=False)
            _append(journal, {"probe": candidate})
            self.pairs.append((base, candidate))
        _check(_usable(base) and _usable(candidate), "failed_cycle")

    def write(self, folder: Path, reason: str = "") -> Sample:
        report = summarize(self.window, self.pairs, self.clock(), reason)
        temp = folder / (VERDICT + ".tmp")
        temp.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temp.replace(folder / VERDICT)
        return report

    async def watch(
        self, cookie: str, log: BinaryIO, journal: BinaryIO, folder: Path
    ) -> Sample:
        try:
            self.restore(log, journal)
            # Re-reading a finished trial is safe. A live cursor and monotonic
            # safety deadline cannot be reconstructed from redacted posts.
            _check(
                not self.pairs or self.clock() >= self.window.end, "interrupted_trial"
            )
            previous_size = 0
            while True:
                now = self.clock()
                previous_size = _check_log(log, previous_size)
                if (base := _read_baseline(log, self.window)) is not None:
                    await self.compare(cookie, base, journal)
                    if self.clock() < self.window.end:
                        self.write(folder)
                    continue
                self.cadence.check(min(now, self.window.end))
                if now >= self.window.end + MAX_AGE:
                    _check(
                        not self.cadence.boosts
                        and log.tell() == os.fstat(log.fileno()).st_size,
                        "unfinished_log",
                    )
                    return self.write(folder)
                await asyncio.sleep(1)
        except (
            TrialError,
            ValueError,
            KeyError,
            TypeError,
            OverflowError,
            FileNotFoundError,
        ) as exc:
            if isinstance(exc, TrialError) and str(exc) == "different_trial":
                raise
            reason = str(exc) if isinstance(exc, TrialError) else "malformed_evidence"
            _append(journal, {"stop": reason})
            return self.write(folder, reason)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse normally echoes unknown options and their values.
        del message
        self.exit(2, "Invalid trial arguments; see --help.\n")


def _args(argv: list[str] | None) -> argparse.Namespace:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--uid", action="append", required=True, type=int)
    parser.add_argument("--start", required=True, type=_start)
    parser.add_argument("--baseline-log", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--max-pages", type=int)
    parser.add_argument("--verify-interval-minutes", type=int)
    return parser.parse_args(argv)


def _paths(args: argparse.Namespace) -> tuple[Path, Path]:
    log: Path = args.baseline_log.absolute()
    folder: Path = args.output_dir.absolute()
    _check(
        log.suffix in (".log", ".jsonl")
        and log.resolve() == log
        and log.is_file()
        and log.stat().st_nlink == 1,
        "invalid_log",
    )
    _check(folder.resolve() == folder and folder != log.parent, "invalid_folder")
    folder.mkdir(parents=True, exist_ok=True)
    for file in folder.iterdir():
        _check(
            file.name in (JOURNAL, VERDICT, VERDICT + ".tmp")
            and file.is_file()
            and not file.is_symlink()
            and file.stat().st_nlink == 1,
            "directory_not_dedicated",
        )
    return log, folder


def _lock(journal: BinaryIO) -> None:
    # Closing the descriptor also releases the advisory lock after a crash.
    journal.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(journal.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(journal, fcntl.LOCK_EX | fcntl.LOCK_NB)


async def run(args: argparse.Namespace) -> Sample:
    uids = set(args.uid)
    _check(all(uid > 0 for uid in uids) and len(uids) == len(args.uid), "invalid_uids")
    cfg = BiliFollowFeedConfig.model_validate(
        {
            "comparison_start": args.start,
            **{
                k: v
                for k, v in vars(args).items()
                if k in ("max_pages", "verify_interval_minutes") and v is not None
            },
        }
    )
    log, folder = _paths(args)
    cookie = _diagnostic_cookie()
    viewer = viewer_fingerprint(cookie)
    if not viewer:
        raise TrialError("invalid_diagnostic_login")
    stats = BiliHttpStats()
    async with httpx.AsyncClient(trust_env=False) as client:
        probe = build_feed_probe(client, cfg, stats)
        window = Window(
            int(args.start.timestamp()), scope_key(viewer, uids, probe), uids
        )
        with log.open("rb") as source, (folder / JOURNAL).open("a+b") as journal:
            _lock(journal)
            return await Trial(window, stats, probe).watch(
                cookie, source, journal, folder
            )


def main() -> int:
    try:
        report = asyncio.run(run(_args(None)))
    except TrialError as exc:
        sys.stderr.write(f"Trial stopped: {exc}\n")
        return 2
    except (OSError, ValueError, OverflowError):
        sys.stderr.write("Invalid trial arguments or inaccessible evidence.\n")
        return 2
    sys.stdout.write(f"Trial passed: {report['passed']}\n")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
