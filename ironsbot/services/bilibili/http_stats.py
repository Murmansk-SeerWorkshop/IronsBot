# SPDX-License-Identifier: MIT
"""Process-local counters. Never retain request identifiers, headers or payloads."""

from collections import Counter
from collections.abc import Mapping
from enum import Enum
from http import HTTPStatus

from ironsbot.core.time import now
from ironsbot.services.bilibili.auth import AUTH_INVALID_CODES


class BiliRequestKind(Enum):
    FEED = "动态列表"
    DETAIL = "详情"
    LIVE = "直播"
    IMAGE = "图片"


class BiliRequestOutcome(Enum):
    SUCCESS = "success"
    RISK_CONTROL = "risk_control"
    AUTH_EXPIRED = "auth_expired"
    NETWORK_ERROR = "network_error"
    UNAVAILABLE = "unavailable"
    INCOMPLETE = "incomplete"
    OTHER_ERROR = "other_error"


_RISK_CODE = -352
_NOT_FOUND = -404
_EVENTS = {
    "cache_hit": "缓存命中",
    "shared_wait": "共享等待",
    "cooldown": "冷却拦截",
    "ws_event": "直播事件",
}


def classify_bili_response(status_code: int, payload: object) -> BiliRequestOutcome:
    """Classify the HTTP/API envelope; callers also check endpoint-specific data."""
    code = payload.get("code") if isinstance(payload, Mapping) else None
    if status_code == HTTPStatus.TOO_MANY_REQUESTS or (
        type(code) is int and code == _RISK_CODE
    ):
        return BiliRequestOutcome.RISK_CONTROL
    if status_code in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN) or (
        type(code) is int and code in AUTH_INVALID_CODES
    ):
        return BiliRequestOutcome.AUTH_EXPIRED
    if status_code in (HTTPStatus.NOT_FOUND, HTTPStatus.GONE) or code == _NOT_FOUND:
        return BiliRequestOutcome.UNAVAILABLE
    if status_code != HTTPStatus.OK or (type(code) is int and code != 0):
        return BiliRequestOutcome.OTHER_ERROR
    if (
        type(code) is not int
        or not isinstance(payload, Mapping)
        or not isinstance(payload.get("data"), Mapping)
    ):
        return BiliRequestOutcome.INCOMPLETE
    return BiliRequestOutcome.SUCCESS


class BiliHttpStats:
    def __init__(self, *, parent: "BiliHttpStats | None" = None) -> None:
        self.started_at = now()
        self._parent = parent
        self._counts: dict[BiliRequestKind, Counter[BiliRequestOutcome]] = {
            kind: Counter() for kind in BiliRequestKind
        }
        self._events: Counter[str] = Counter()

    def record(self, kind: BiliRequestKind, outcome: BiliRequestOutcome) -> None:
        self._counts[kind][outcome] += 1
        if self._parent is not None:
            self._parent.record(kind, outcome)

    def event(self, name: str) -> None:
        if name in _EVENTS:
            self._events[name] += 1

    def snapshot(self) -> dict[BiliRequestKind, Counter[BiliRequestOutcome]]:
        return {kind: counts.copy() for kind, counts in self._counts.items()}

    def format_status(self) -> str:
        lines = [
            "【B站状态】",
            f"统计起点：{self.started_at:%Y-%m-%d %H:%M:%S}（北京时间）",
        ]
        for kind, counts in self.snapshot().items():
            total = counts.total()
            rate = (
                f"{counts[BiliRequestOutcome.SUCCESS] / total:.1%}"
                if total
                else "暂无样本"
            )
            lines.append(
                f"{kind.value}：请求 {total}｜成功率 {rate}"
                f"｜风控 {counts[BiliRequestOutcome.RISK_CONTROL]}"
            )
        lines.append(
            "｜".join(
                f"{label} {self._events[name]}" for name, label in _EVENTS.items()
            )
        )
        return "\n".join(lines)
