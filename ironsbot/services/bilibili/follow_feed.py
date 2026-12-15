# SPDX-License-Identifier: MIT
"""One selection per automatic poll. Never use an update count for edit detection."""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Literal

from .http_stats import BiliRequestOutcome, classify_bili_response
from .parser import dynamic_id, item_author_mid, item_pub_ts
from .revisions import FIRST_DELIVERY_RETENTION
from .service import BiliFeedResponse

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ironsbot.core.bilibili import BiliFollowFeedConfig

logger = logging.getLogger(__name__)
FeedPath = Literal["list", "probe", "updated", "safety", "fallback"]


def viewer_fingerprint(cookie: str) -> str | None:
    parts: dict[str, str] = {}
    for part in cookie.split(";"):
        name, _, value = part.strip().partition("=")
        if name in parts and parts[name] != value:
            return None
        parts[name] = value
    viewer = parts.get("DedeUserID", "")
    if not parts.get("SESSDATA") or not viewer.isdecimal() or not viewer.strip("0"):
        return None
    return hashlib.sha256(f"follow-feed:{viewer}".encode()).hexdigest()


class _InvalidPageError(Exception):
    def __init__(self, reason: str, response: BiliFeedResponse | None = None) -> None:
        super().__init__(reason)
        self.response = response


def _data(response: BiliFeedResponse) -> dict[str, Any]:
    outcome = response.detail_outcome or classify_bili_response(
        response.status_code, response.data
    )
    if outcome is not BiliRequestOutcome.SUCCESS:
        raise _InvalidPageError(outcome.value, response)
    if not isinstance(response.data, dict) or not isinstance(
        response.data.get("data"), dict
    ):
        raise _InvalidPageError("invalid_envelope")
    return response.data["data"]


def _items(items: list[dict[str, Any]]) -> BiliFeedResponse:
    return BiliFeedResponse(200, {"code": 0, "data": {"items": items}})


@dataclass(slots=True)
class FeedProbe:
    """A cursor belongs to one viewer and one exact set of monitored authors."""

    config: BiliFollowFeedConfig
    page: Callable[[str, int | None, str], Awaitable[BiliFeedResponse]]
    update: Callable[[str, str], Awaitable[BiliFeedResponse]]
    clock: Callable[[], float] = time.monotonic
    path: FeedPath = "list"
    failure: str | None = None
    baseline: str = ""
    next_safety: float = 0
    _scope: tuple[str, frozenset[int]] | None = None
    _latest: dict[int, int] = field(default_factory=dict)

    async def __call__(
        self, cookie: str, *, uids: set[int], regular: bool
    ) -> BiliFeedResponse:
        viewer = viewer_fingerprint(cookie)
        scope = (viewer or "", frozenset(uids))
        if not viewer or not uids or (self._scope and scope != self._scope):
            self.failure = "unverified_scope"
        if self.failure:
            self.path = "fallback"
            return await self.page(cookie, None, "")
        self._scope = scope
        try:
            return await self._poll(cookie, uids, regular=regular)
        except _InvalidPageError as exc:
            self.failure = str(exc)
            logger.warning("Bilibili feed probe stopped: %s", self.failure)
            # Never turn a failed/partial rotation into a successful empty list.
            # No extra requests after a rejection. Next tick uses the former path.
            if exc.response is not None:
                code = exc.response.status_code
                payload = exc.response.data
                if code != HTTPStatus.OK or (
                    isinstance(payload, dict) and payload.get("code") != 0
                ):
                    return exc.response
            return BiliFeedResponse(0, {})
        except (
            Exception
        ) as exc:  # reset optimization, preserve the caller's error policy
            self.failure = type(exc).__name__
            raise

    async def _poll(
        self, cookie: str, uids: set[int], *, regular: bool
    ) -> BiliFeedResponse:
        now = self.clock()
        items: dict[str, dict[str, Any]] = {}
        if self.baseline and regular and now >= self.next_safety:
            self.path = "safety"
            for uid in sorted(uids):
                await self._read_pages(cookie, uid, items)
            self.next_safety = now + self.config.verify_interval_minutes * 60
        else:
            self.path = "list"
            if self.baseline:
                self.path = "probe"
                count = _data(await self.update(cookie, self.baseline)).get(
                    "update_num"
                )
                if type(count) is not int or count < 0:
                    raise _InvalidPageError("invalid_update_count")
                if not count:
                    return _items([])
                self.path = "updated"
            else:
                self.next_safety = now + self.config.verify_interval_minutes * 60
                for uid in uids:
                    self._latest[uid] = int(time.time()) - FIRST_DELIVERY_RETENTION
            self.baseline = await self._read_pages(cookie, None, items)
        matched = [item for item in items.values() if item_author_mid(item) in uids]
        for item in matched:
            author = item_author_mid(item)
            self._latest[author] = max(self._latest.get(author, 0), item_pub_ts(item))
        return _items(matched)

    def _reached_watermark(
        self,
        post: dict[str, Any],
        uid: int | None,
        key: str,
    ) -> bool:
        if item_pub_ts(post) <= 0 or item_author_mid(post) <= 0:
            raise _InvalidPageError("invalid_publisher")
        if uid is None:
            return key == self.baseline
        if item_author_mid(post) != uid:
            raise _InvalidPageError("wrong_space")
        # Pinned posts appear out of chronological order on author pages.
        pinned = post.get("modules", {}).get("module_tag")
        return not pinned and item_pub_ts(post) < self._latest.get(uid, 0)

    async def _read_pages(
        self, cookie: str, uid: int | None, result: dict[str, dict[str, Any]]
    ) -> str:
        """Stage a full delta before moving its cursor, even across many authors."""
        offset = baseline = ""
        seen = set()
        for _ in range(self.config.max_pages):
            page = _data(await self.page(cookie, uid, offset))
            posts = page.get("items")
            if not isinstance(posts, list) or type(page.get("has_more")) is not bool:
                raise _InvalidPageError("malformed_page")
            if uid is None and not offset:
                baseline = page.get("update_baseline")
                if not isinstance(baseline, str) or not baseline.isdecimal():
                    raise _InvalidPageError("missing_baseline")
            caught_up = False
            for post in posts:
                if not isinstance(post, dict) or not (key := dynamic_id(post)):
                    raise _InvalidPageError("invalid_post")
                caught_up |= self._reached_watermark(post, uid, key)
                result.setdefault(key, post)
            if not page["has_more"] or caught_up or (uid is None and not self.baseline):
                return baseline
            offset = page.get("offset")
            if not isinstance(offset, str) or not offset or offset in seen:
                raise _InvalidPageError("missing_or_repeated_cursor")
            seen.add(offset)
        raise _InvalidPageError("pagination_limit")
