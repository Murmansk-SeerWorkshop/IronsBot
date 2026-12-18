from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from ironsbot.core.platform import reference_digest
from ironsbot.services.bilibili.auth import is_bili_auth_invalid
from ironsbot.services.bilibili.content import (
    CompactedDynamicContent,
    DynamicContentCompactor,
)
from ironsbot.services.bilibili.detail_coordinator import (
    FEED_SIGNATURE,
    DetailCoordinator,
    DetailPurpose,
    DetailResult,
    feed_snapshot_matches,
    public_detail,
    snapshot_for_identity,
    snapshot_matches_identity,
)
from ironsbot.services.bilibili.dynamic_history import save_target_dynamics
from ironsbot.services.bilibili.http_stats import BiliHttpStats, BiliRequestOutcome
from ironsbot.services.bilibili.hydration import (
    fill_empty_draw_body,
    preserve_feed_images,
)
from ironsbot.services.bilibili.live_models import (
    LiveObservation,
    LiveStatusUnavailableError,
)
from ironsbot.services.bilibili.menu import (
    DYNAMIC_MENU_DEFAULT_LIMIT,
    DynamicDetailSelection,
    DynamicMenuResult,
    build_dynamic_detail_for_selection,
    build_dynamic_menu_text,
    dynamic_record_ids,
)
from ironsbot.services.bilibili.parser import (
    dynamic_body_hydration_reason,
    dynamic_brief,
    dynamic_content,
    dynamic_id,
    item_author_mid,
    target_dynamics_from_response,
)
from ironsbot.services.bilibili.push import build_dynamic_history_snapshot
from ironsbot.services.bilibili.revisions import complete_revision, visible_signature
from ironsbot.services.bilibili.schedule import AutoCheckState, BoostSlot
from ironsbot.services.seer.external_references import SeerInfoReference

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine

    from ironsbot.core.bilibili import BiliConfig
    from ironsbot.core.platform import ActorRef, ConversationRef
    from ironsbot.services.bilibili.dynamic_history import (
        BiliDynamicHistoryStore,
        DynamicHistoryRecord,
    )
    from ironsbot.services.bilibili.edit_monitor import BiliEditMonitor
    from ironsbot.services.bilibili.hydration import DynamicDetailFetcher
    from ironsbot.services.bilibili.live import BiliLiveMonitor
    from ironsbot.services.bilibili.targets import BiliTargetService
    from ironsbot.services.messaging.image_collage import ImageCollageService
    from ironsbot.services.seer.external_references import SeerInfoReferences

logger = logging.getLogger(__name__)
HTTP_OK = 200


async def _unavailable_dynamic_detail(
    _cookie: str,
    _dynamic_id: str,
) -> BiliFeedResponse:
    return BiliFeedResponse(status_code=0, data={})


class BiliCookieStore(Protocol):
    def load(self) -> str: ...

    def save(self, cookie: str) -> None: ...


async def _unavailable_live_status(_uids: list[int]) -> dict[int, LiveObservation]:
    raise LiveStatusUnavailableError.invalid()


@dataclass(frozen=True, slots=True)
class BiliFeedResponse:
    status_code: int
    data: object
    detail_outcome: BiliRequestOutcome | None = None
    retry_after_seconds: float | None = None


class MonitorFeedFetcher(Protocol):
    def __call__(
        self, cookie: str, *, uids: set[int], regular: bool
    ) -> Awaitable[BiliFeedResponse]: ...


@dataclass(frozen=True, slots=True)
class PreparedDynamicDetail:
    item: dict[str, Any]
    content_override: str | None = None


@dataclass(slots=True)
class BilibiliService:
    config: BiliConfig
    targets: BiliTargetService
    cookie_store: BiliCookieStore
    history: BiliDynamicHistoryStore
    fetch_feed: Callable[[str], Awaitable[BiliFeedResponse]]
    fetch_detail: DynamicDetailFetcher
    spawn: Callable[..., asyncio.Task[Any]]
    content_compactor: DynamicContentCompactor | None = None
    image_collage: ImageCollageService | None = None
    live: BiliLiveMonitor | None = None
    edits: BiliEditMonitor | None = None
    fetch_live: Callable[[list[int]], Awaitable[dict[int, LiveObservation]]] = (
        _unavailable_live_status
    )
    check_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    auto_check_state: AutoCheckState = field(default_factory=AutoCheckState)
    pending_check: bool = field(default=False, init=False)
    pending_regular_check: bool = field(default=False, init=False)
    pending_boost_slots: dict[str, BoostSlot] = field(default_factory=dict, init=False)
    register_delivery: Callable[..., None] | None = None
    external_references: SeerInfoReferences | None = None
    stats: BiliHttpStats = field(default_factory=BiliHttpStats)
    monitor_feed: MonitorFeedFetcher | None = None
    details: DetailCoordinator = field(
        default_factory=DetailCoordinator, init=False, repr=False
    )
    _delivery_tasks: dict[str, asyncio.Task[None]] = field(
        default_factory=dict,
        init=False,
        repr=False,
    )
    _history_backfill_attempted: bool = field(default=False, init=False, repr=False)

    def observe_live_preview(self, item: dict[str, Any]) -> None:
        if self.live is not None:
            try:
                self.live.ingest(item)
            except Exception:
                logger.exception("Bilibili live preview persistence failed")

    def observe_edit(self, item: dict[str, Any], pub_ts: int, uid: int) -> None:
        if self.edits is not None:
            self.edits.observe(item, pub_ts, uid)

    async def request_dynamic_detail(
        self,
        dynamic_id: str,
        *,
        author_uid: int,
        cookie: str | None = None,
        purpose: DetailPurpose = DetailPurpose.EDIT_REVIEW,
    ) -> DetailResult:
        return await self.details.request(
            self,
            dynamic_id,
            author_uid=author_uid,
            cookie=self.cookie_store.load() if cookie is None else cookie,
            purpose=purpose,
        )

    async def resolve_dynamic_item(
        self,
        item: dict[str, Any],
        *,
        cookie: str | None = None,
        purpose: DetailPurpose = DetailPurpose.FEED,
    ) -> dict[str, Any]:
        token = self.cookie_store.load() if cookie is None else cookie
        key = dynamic_id(item)
        uid = item_author_mid(item)
        if not key or not uid:
            return {"id_str": key} if purpose is DetailPurpose.HISTORY else dict(item)
        record = self.history.get(key)
        if purpose is DetailPurpose.HISTORY:
            if record is None or record.uid != uid:
                return {"id_str": key}
            return await self._verified_history(record, token) or {"id_str": key}
        signature = visible_signature(item)
        prior = record.item if record is not None else None
        if purpose is DetailPurpose.FEED:
            self.details.note_preview(
                token, item, limit=self.config.storage.history_max_items
            )
            if match := self._matching_detail(token, key, uid, signature, prior):
                return match
            # A changed list is not proof of a new complete revision, even if
            # Bilibili omitted has_more. Only a first standalone list can suffice.
            if (
                self.details.snapshot(token, key) is None
                and (prior is None or not complete_revision(prior))
                and dynamic_body_hydration_reason(item) is None
                and complete_revision(item)
            ):
                return snapshot_for_identity({**item, FEED_SIGNATURE: signature}, token)
        return await self._resolve_preview(item, token, purpose, prior)

    async def _resolve_preview(
        self,
        item: dict[str, Any],
        token: str,
        purpose: DetailPurpose,
        prior: dict[str, Any] | None,
    ) -> dict[str, Any]:
        key = dynamic_id(item)
        result = await self.request_dynamic_detail(
            key, author_uid=item_author_mid(item), cookie=token, purpose=purpose
        )
        if result.item is None:
            if (
                prior is not None and complete_revision(prior)
            ) or self.details.snapshot(token, key):
                return {"id_str": key}
            if result.body_only and purpose is DetailPurpose.FEED:
                enriched = fill_empty_draw_body(item, result.body_only[1])
                if enriched is not item:
                    return enriched
            if result.display_item is not None:
                if purpose is DetailPurpose.FEED:
                    return preserve_feed_images(item, result.display_item)
                return result.display_item
            return dict(item)
        hydrated = {**result.item, FEED_SIGNATURE: visible_signature(item)}
        self.details.remember(
            token, hydrated, limit=self.config.storage.history_max_items
        )
        return hydrated

    def _matching_detail(
        self,
        token: str,
        key: str,
        uid: int,
        signature: str,
        prior: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        for candidate in (prior, self.details.snapshot(token, key)):
            if (
                candidate is not None
                and dynamic_id(candidate) == key
                and item_author_mid(candidate) == uid
                and feed_snapshot_matches(candidate, signature, token)
            ):
                self.stats.event("cache_hit")
                return dict(candidate)
        return None

    async def _verified_history(
        self, record: DynamicHistoryRecord, token: str, *, display: bool = False
    ) -> dict[str, Any] | None:
        key = record.dynamic_id
        signature = self.details.preview_signature(token, key)
        if not signature and snapshot_matches_identity(record.item, token):
            signature = record.item.get(FEED_SIGNATURE) or visible_signature(
                record.item
            )
        if signature and (
            match := self._matching_detail(
                token, key, record.uid, signature, record.item
            )
        ):
            return match
        result = await self.request_dynamic_detail(
            key, author_uid=record.uid, cookie=token, purpose=DetailPurpose.HISTORY
        )
        if result.item is None:
            if not display or result.display_item is None:
                return None
            return {**result.display_item, FEED_SIGNATURE: signature}
        return {
            **result.item,
            FEED_SIGNATURE: signature or visible_signature(result.item),
        }

    def delivery_in_progress(self, item_id: str) -> bool:
        task = self._delivery_tasks.get(item_id)
        return task is not None and not task.done()

    def spawn_delivery(
        self,
        item_id: str,
        coroutine: Coroutine[Any, Any, None],
    ) -> asyncio.Task[None]:
        task = self.spawn(coroutine, name=f"bilibili-delivery-{item_id}")
        self._delivery_tasks[item_id] = task
        task.add_done_callback(
            lambda finished: self._remove_delivery_task(item_id, finished)
        )
        return task

    def _remove_delivery_task(self, item_id: str, task: asyncio.Task[None]) -> None:
        if self._delivery_tasks.get(item_id) is task:
            self._delivery_tasks.pop(item_id, None)

    async def backfill_recent_empty_bodies(
        self,
        *,
        days: int = 7,
        limit: int = 20,
    ) -> int:
        if self._history_backfill_attempted:
            return 0
        cookie = self.cookie_store.load()
        if not cookie:
            return 0
        self._history_backfill_attempted = True
        cutoff = int(time.time()) - max(days, 0) * 24 * 60 * 60
        updated = 0
        for record in self.history.list(limit=self.config.storage.history_max_items):
            if (
                record.pub_ts < cutoff
                or dynamic_body_hydration_reason(record.item) is None
            ):
                continue
            if updated >= max(limit, 0):
                break
            resolved = await self._verified_history(record, cookie)
            if resolved is None or dynamic_body_hydration_reason(resolved) is not None:
                continue
            if self._save_verified(record, resolved):
                updated += 1
        return updated

    def _save_verified(
        self, record: DynamicHistoryRecord, item: dict[str, Any]
    ) -> bool:
        # The monitor may have committed a newer revision during the HTTP call.
        cookie = self.cookie_store.load()
        current = self.history.get(record.dynamic_id)
        if (
            not snapshot_matches_identity(item, cookie)
            or current is None
            or current.uid != record.uid
            or current.pub_ts != record.pub_ts
            or self.details.preview_signature(cookie, record.dynamic_id)
            not in (None, item.get(FEED_SIGNATURE) or visible_signature(item))
        ):
            return False
        if current != record:
            return current.item == item
        if item != record.item:
            if record.pushed and snapshot_matches_identity(record.item, cookie):
                self.observe_edit(item, record.pub_ts, record.uid)
            self.history.clear_summary(record.dynamic_id)
            self.history.save_snapshot(
                build_dynamic_history_snapshot(
                    item,
                    pub_ts=record.pub_ts,
                    author_mid=record.uid,
                    suppression_reason=record.suppression_reason,
                )
            )
        return True

    def _record_previews(
        self, cookie: str, posts: list[tuple[int, dict[str, Any]]]
    ) -> dict[str, str]:
        previews: dict[str, str] = {}
        new_posts = []
        for ts, item in posts:
            key = dynamic_id(item)
            prior = self.history.get(key)
            if not key or (prior and prior.uid != item_author_mid(item)):
                continue
            previews[key] = dynamic_brief(item)
            self.details.note_preview(
                cookie, item, limit=self.config.storage.history_max_items
            )
            # A menu refresh must not overwrite an edit baseline, summary or claim.
            if prior is None:
                preview = snapshot_for_identity(
                    {**item, FEED_SIGNATURE: visible_signature(item)}, cookie
                )
                new_posts.append((ts, preview))
        save_target_dynamics(
            self.history,
            new_posts,
            suppress_patterns=self.config.filters.suppress_push_patterns,
        )
        return previews

    async def query_dynamic_menu(
        self,
        *,
        actor: ActorRef,
        conversation: ConversationRef,
    ) -> DynamicMenuResult:
        query_uids = self.targets.query_uids(actor, conversation)
        logger.info(
            "Bilibili dynamic menu query: platform=%s actor_kind=%s actor_ref=%s "
            "conversation_kind=%s conversation_ref=%s uids=%s",
            actor.platform.value,
            actor.kind,
            reference_digest(actor.id),
            conversation.kind,
            reference_digest(conversation.id),
            query_uids,
        )
        if not query_uids:
            return DynamicMenuResult(status="no_accounts")

        auth_invalid = False
        target_dynamics = []
        cookie = self.cookie_store.load()
        try:
            feed = await self.fetch_feed(cookie)
        except Exception as error:  # noqa: BLE001 - keep persisted history available
            logger.warning(
                "Bilibili history refresh failed; reading local cache: %s",
                type(error).__name__,
            )
        else:
            auth_invalid = is_bili_auth_invalid(feed.status_code, feed.data)
            if feed.status_code == HTTP_OK and not auth_invalid:
                target_dynamics = target_dynamics_from_response(
                    feed.data,
                    query_uids,
                    newest_first=True,
                )
        current_cookie = self.cookie_store.load()
        previews = (
            self._record_previews(cookie, target_dynamics)
            if cookie == current_cookie
            else {}
        )

        records = self.history.list(
            limit=DYNAMIC_MENU_DEFAULT_LIMIT,
            uids=query_uids,
        )
        if not records:
            return DynamicMenuResult(
                status="auth_invalid" if auth_invalid else "no_history",
                auth_invalid=auth_invalid,
            )

        prompt = build_dynamic_menu_text(
            [
                record._replace(
                    brief=previews.get(
                        record.dynamic_id,
                        record.brief
                        if snapshot_matches_identity(record.item, current_cookie)
                        else "详情待核验",
                    )
                )
                for record in records
            ]
        )
        if self.external_references is not None:
            prompt = self.external_references.append(
                prompt, SeerInfoReference.BILIBILI_HISTORY
            )
        return DynamicMenuResult(
            status="ok",
            dynamic_ids=tuple(dynamic_record_ids(records)),
            prompt=prompt,
            auth_invalid=auth_invalid,
        )

    def select_dynamic(
        self,
        cached_ids: list[object],
        raw_text: str,
    ) -> DynamicDetailSelection:
        return build_dynamic_detail_for_selection(
            self.history,
            cached_ids,
            raw_text,
        )

    async def prepare_dynamic_detail(
        self,
        record: DynamicHistoryRecord,
    ) -> PreparedDynamicDetail:
        """Hydrate and compact one history item through shared services."""
        record = self.history.get(record.dynamic_id) or record
        verified = await self._verified_history(
            record, self.cookie_store.load(), display=True
        )
        if verified is not None and not complete_revision(verified):
            return await self._display_only(record, verified)
        if verified is None or not self._save_verified(record, verified):
            return PreparedDynamicDetail(
                {"id_str": record.dynamic_id}, "正文暂未获取完整，请打开动态链接查看。"
            )
        item = public_detail(verified)
        if record.summary and record.item == verified:
            persisted = CompactedDynamicContent(
                text=record.summary,
                generated_by_ai=record.summary_generated_by_ai,
            )
            return PreparedDynamicDetail(item, persisted.display_text)
        if self.content_compactor is None:
            return PreparedDynamicDetail(item)
        compacted = await self.content_compactor.compact(dynamic_content(item))
        current = self.history.get(record.dynamic_id)
        if (
            current is None
            or current.item != verified
            or not snapshot_matches_identity(verified, self.cookie_store.load())
        ):
            return PreparedDynamicDetail(
                {"id_str": record.dynamic_id}, "请刷新后重试。"
            )
        if compacted is not None:
            self.history.save_summary(
                record.dynamic_id,
                compacted.text,
                generated_by_ai=compacted.generated_by_ai,
            )
        return PreparedDynamicDetail(
            item, compacted.display_text if compacted else None
        )

    async def _display_only(
        self, record: DynamicHistoryRecord, detail: dict[str, Any]
    ) -> PreparedDynamicDetail:
        # A complete body can be read without committing a partial edit baseline.
        def current() -> bool:
            cookie = self.cookie_store.load()
            return (
                snapshot_matches_identity(detail, cookie)
                and self.history.get(record.dynamic_id) == record
                and self.details.preview_signature(cookie, record.dynamic_id)
                in (None, detail.get(FEED_SIGNATURE))
            )

        retry = PreparedDynamicDetail({"id_str": record.dynamic_id}, "请刷新后重试。")
        if not current():
            return retry
        item = public_detail(detail)
        if self.content_compactor is None:
            return PreparedDynamicDetail(item)
        compacted = await self.content_compactor.compact(dynamic_content(item))
        if not current():
            return retry
        return PreparedDynamicDetail(
            item, compacted.display_text if compacted else None
        )
