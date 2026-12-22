# SPDX-License-Identifier: MIT
"""Shared Bilibili monitor assembly owned by application composition."""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import partial
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING

from ironsbot.integrations.bilibili_image_diff import compare_images
from ironsbot.integrations.configured_targets.bilibili import (
    build_bili_configured_targets,
)
from ironsbot.integrations.http.bilibili import (
    fetch_bili_dynamic_detail,
    fetch_bili_feed,
    fetch_bili_update,
    poll_bili_login_qr,
    request_bili_login_qr,
)
from ironsbot.integrations.http.bilibili_feed import build_feed_probe
from ironsbot.integrations.http.bilibili_live import fetch_live_status
from ironsbot.integrations.http.bilibili_live_ws import stream_live_events
from ironsbot.integrations.image_collage import fetch_collage_image
from ironsbot.integrations.storage.bilibili_cookie import FileBiliCookieStore
from ironsbot.integrations.storage.bilibili_delivery_ledger import (
    SqliteDynamicDeliveryLedger,
)
from ironsbot.integrations.storage.bilibili_feed_report import read_feed_report
from ironsbot.integrations.storage.bilibili_history import (
    SqliteBiliDynamicHistoryStore,
)
from ironsbot.integrations.storage.bilibili_live import SqliteBiliLiveStore
from ironsbot.integrations.storage.bilibili_preferences import (
    SqliteBiliPushPreferenceStore,
)
from ironsbot.integrations.storage.bilibili_revisions import SqliteBiliRevisionStore
from ironsbot.services.bilibili.accounts import BiliAccountNames
from ironsbot.services.bilibili.content import DynamicContentCompactor
from ironsbot.services.bilibili.delivery_recovery import BiliDeliveryRecovery
from ironsbot.services.bilibili.edit_monitor import BiliEditMonitor
from ironsbot.services.bilibili.edit_rendering import BiliEditRenderer
from ironsbot.services.bilibili.feed_shadow import FeedShadow
from ironsbot.services.bilibili.feed_study import VerifiedFeed
from ironsbot.services.bilibili.gif_compression import render_dynamic_gif
from ironsbot.services.bilibili.http_stats import (
    BiliHttpStats,
    BiliRequestKind,
    BiliRequestOutcome,
)
from ironsbot.services.bilibili.image_compression import compress_dynamic
from ironsbot.services.bilibili.live import BiliLiveMonitor
from ironsbot.services.bilibili.live_ws import run_live_sockets
from ironsbot.services.bilibili.login import BilibiliLoginService
from ironsbot.services.bilibili.login_notice import send_bili_login_notice
from ironsbot.services.bilibili.outbound_delivery import BilibiliDynamicOutboundSender
from ironsbot.services.bilibili.private_routes import BiliPrivateRoutes
from ironsbot.services.bilibili.runtime import BilibiliMonitorService
from ironsbot.services.bilibili.service import BilibiliService
from ironsbot.services.bilibili.targets import BiliTargetService
from ironsbot.services.seer.external_references import SeerInfoReferences

if TYPE_CHECKING:
    from ironsbot.app.lifecycle import TaskOwner
    from ironsbot.config.models.settings import Settings
    from ironsbot.core.bilibili import BiliConfig
    from ironsbot.core.feature_policy import FeatureService
    from ironsbot.integrations.http.clients import HttpClients
    from ironsbot.services.ai.service import AiService
    from ironsbot.services.identity_principals import IdentityPrincipalService
    from ironsbot.services.messaging.admin_notice import AdminNoticeService
    from ironsbot.services.messaging.image_collage import ImageCollageService
    from ironsbot.services.messaging.proactive_delivery import ProactiveMessageDelivery
    from ironsbot.services.messaging.subscriptions import PushSubscriptionRepository
    from ironsbot.services.seer.render_coordinator import RenderCoordinator


@dataclass(frozen=True, slots=True)
class BilibiliComponents:
    """Bilibili query, history, target, and login services."""

    service: BilibiliService
    login: BilibiliLoginService
    preferences: SqliteBiliPushPreferenceStore


def build_bilibili_components(  # noqa: PLR0913 - explicit composition dependencies
    settings: Settings,
    http_clients: HttpClients,
    features: FeatureService,
    subscriptions: PushSubscriptionRepository,
    task_owner: TaskOwner,
    identity_principals: IdentityPrincipalService,
    image_collage: ImageCollageService,
    private_routes: BiliPrivateRoutes | None = None,
) -> BilibiliComponents:
    """Build Bilibili services and compile configured delivery targets."""
    data_dir = settings.bilibili.storage.data_dir
    cookie_store = FileBiliCookieStore(data_dir / "bili_cookie_cache.txt")
    preferences = SqliteBiliPushPreferenceStore(
        settings.paths.qq_state,
        principal_for=identity_principals.conversation_principal,
    )
    routes = private_routes or _private_routes(settings)
    stats = BiliHttpStats()
    history = SqliteBiliDynamicHistoryStore(
        data_dir / "dynamic_history.sqlite",
        settings.bilibili.storage.history_max_items,
    )

    async def fetch_names(uids: list[int]) -> dict[int, str]:
        observations = await fetch_live_status(http_clients.bilibili, uids, stats=stats)
        return {
            uid: observation.name
            for uid, observation in observations.items()
            if observation.uid == uid
        }

    def observe_image(status: int, complete: bool) -> None:  # noqa: FBT001 - image transport callback
        if status == HTTPStatus.TOO_MANY_REQUESTS:
            outcome = BiliRequestOutcome.RISK_CONTROL
        elif complete:
            outcome = BiliRequestOutcome.SUCCESS
        elif not status:
            outcome = BiliRequestOutcome.NETWORK_ERROR
        else:
            outcome = BiliRequestOutcome.OTHER_ERROR
        stats.record(BiliRequestKind.IMAGE, outcome)

    def allow_supplement(cookie: str, key: str) -> bool:
        return service.details.allow_supplement(cookie, key)

    service = BilibiliService(
        stats=stats,
        config=settings.bilibili,
        targets=BiliTargetService(
            settings.bilibili,
            features,
            build_bili_configured_targets(
                settings.bilibili,
                settings.platform_references,
            ),
            preferences,
            subscriptions,
            BiliAccountNames(
                fetch_names=fetch_names,
                load_name=history.public_account_name,
                save_name=history.save_public_account_name,
            ),
            private_routes=routes,
        ),
        cookie_store=cookie_store,
        history=history,
        fetch_feed=partial(fetch_bili_feed, http_clients.bilibili, stats=stats),
        fetch_detail=partial(
            fetch_bili_dynamic_detail,
            http_clients.bilibili,
            stats=stats,
            allow_supplement=allow_supplement,
        ),
        spawn=task_owner.create,
        image_collage=replace(
            image_collage,
            max_source_bytes=40 * 1024 * 1024
            if settings.bilibili.image_compression.enabled
            else image_collage.max_source_bytes,
            render_animation=partial(
                render_dynamic_gif, settings.bilibili.image_compression
            )
            if settings.bilibili.image_compression.enabled
            else image_collage.render_animation,
            output_filter=partial(compress_dynamic, settings.bilibili.image_compression)
            if settings.bilibili.image_compression.enabled
            else None,
            fetch_image=partial(
                fetch_collage_image, http_clients.bilibili, observe=observe_image
            ),
        ),
        fetch_live=partial(fetch_live_status, http_clients.bilibili, stats=stats),
        external_references=SeerInfoReferences(settings.seer.external_references),
    )
    feed_config = settings.bilibili.follow_feed
    if feed_config.enabled or feed_config.comparison_start is not None:
        monitor_stats = BiliHttpStats(parent=stats)
        service.monitor_feed = VerifiedFeed(
            build_feed_probe(http_clients.bilibili, feed_config, monitor_stats),
            monitor_stats,
            read_feed_report(data_dir) if feed_config.enabled else None,
            shadow=FeedShadow(
                partial(fetch_bili_update, http_clients.bilibili, stats=stats),
                task_owner.create,
            ),
        )
    return BilibiliComponents(
        service=service,
        login=BilibiliLoginService(
            settings.bilibili.login_notice_cooldown_seconds,
            cookie_store,
            request_qr=partial(request_bili_login_qr, http_clients.bilibili),
            poll_qr=partial(poll_bili_login_qr, http_clients.bilibili),
            spawn=task_owner.create,
        ),
        preferences=preferences,
    )


def _private_routes(settings: Settings) -> BiliPrivateRoutes:
    accounts = settings.bot.qq_official.enabled_accounts
    default = accounts.get(settings.bot.qq_official.resolved_default_account or "")
    return BiliPrivateRoutes(
        onebot_enabled=settings.outbound_platform_selection.onebot_outbound_enabled,
        official_accounts=frozenset(account.app_id for account in accounts.values()),
        default_account=None if default is None else default.app_id,
        preferred_accounts={
            str(settings.identities.users[user].qq): accounts[alias].app_id
            for user, alias in settings.bot.qq_official.private_routes.items()
            if settings.identities.users[user].qq is not None
        },
        use_default_for_unconfigured_targets=settings.bot.use_default_for_unconfigured_targets,
        onebot_preferred_users=frozenset(
            str(
                settings.qq_references.resolve_user(
                    target, location=f"bot.onebot.routing.users.{target}"
                )
            )
            for target in settings.bot.onebot.routing.users
        )
        if settings.bot.onebot.routing.enabled
        else frozenset(),
    )


def build_bilibili_monitor(  # noqa: PLR0913 - composition root
    *,
    http_clients: HttpClients,
    service: BilibiliService,
    login: BilibiliLoginService,
    subscriptions: PushSubscriptionRepository,
    admin_notices: AdminNoticeService,
    proactive_delivery: ProactiveMessageDelivery,
    ai_service: AiService,
    config: BiliConfig,
    render_coordinator: RenderCoordinator | None = None,
) -> BilibiliMonitorService:
    """Assemble monitoring with platform-neutral notice and push delivery."""
    notice_sender = partial(send_bili_login_notice, admin_notices)
    auth_invalid = partial(
        login.notify_required,
        send_notice=notice_sender,
    )
    compactor = DynamicContentCompactor(
        getattr(ai_service, "summarize_bilibili_dynamic", None),
        config.push.content_max_chars,
        config.push.summary_max_chars,
        config.push.summary_use_ai,
    )
    service.content_compactor = compactor
    live = BiliLiveMonitor(
        service,
        SqliteBiliLiveStore(Path(config.storage.data_dir) / "live_state.sqlite"),
        service.fetch_live,
        proactive_delivery,
    )
    service.live = live
    start_sockets = None
    if config.live_socket.enabled:
        start_sockets = partial(
            run_live_sockets,
            live,
            partial(
                stream_live_events,
                http_clients.bilibili,
                stats=service.stats,
                cookie_store=service.cookie_store,
            ),
        )
    push_delivery = BilibiliDynamicOutboundSender(
        spawn=service.spawn,
        delivery=proactive_delivery,
        subscriptions=subscriptions,
        content_compactor=compactor,
        stage_eligible=service.targets.stage_eligible,
        edit_eligible=lambda uid, published: (
            service.edits is not None and service.edits.eligible(uid, published)
        ),
        history=service.history,
        can_query_history=service.targets.can_conversation_query_history,
        admin_notices=admin_notices,
        has_category_subscriptions=(
            lambda uid: service.targets.category_config_for_uid(uid) is not None
        ),
        account_name=service.targets.account_display_name,
        image_collage=service.image_collage,
        combine_images=config.push.combine_images,
        ledger=SqliteDynamicDeliveryLedger(
            Path(config.storage.data_dir) / "delivery_stages.sqlite",
            media_root=Path(config.storage.data_dir) / "delivery_media",
        ),
        category_labels=lambda uid, keys: tuple(
            "直播预告"
            if key == "live_preview"
            else definition.label
            if (category_config := service.targets.category_config_for_uid(uid))
            is not None
            and (definition := category_config.categories.get(key)) is not None
            else key
            for key in keys
        ),
    )
    service.register_delivery = push_delivery.enqueue
    if render_coordinator is not None and service.image_collage is not None:
        assert push_delivery.ledger is not None
        push_delivery = replace(
            push_delivery,
            edit_renderer=BiliEditRenderer(
                render_coordinator,
                push_delivery.ledger,
                service.image_collage,
                compare_images,
                service.spawn,
            ),
        )
        service.register_delivery = push_delivery.enqueue
    service.edits = BiliEditMonitor(
        service,
        SqliteBiliRevisionStore(
            Path(config.storage.data_dir) / "delivery_stages.sqlite"
        ),
        push_delivery.send,
        auth_invalid,
    )
    return BilibiliMonitorService(
        service,
        auth_invalid,
        push_delivery.send,
        run_live_sockets=start_sockets,
        delivery_recovery=BiliDeliveryRecovery(
            push_delivery, service.targets, before_recover=service.edits.flush
        ),
    )
