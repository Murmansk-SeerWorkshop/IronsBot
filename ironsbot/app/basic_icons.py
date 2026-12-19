# SPDX-License-Identifier: MIT
"""Warm only the basic icons of the active, verified publication."""

from __future__ import annotations

import asyncio
import logging
from functools import partial
from typing import TYPE_CHECKING

from ironsbot.services.seer.images import ImageSourceError

if TYPE_CHECKING:
    from ironsbot.app.lifecycle import TaskOwner
    from ironsbot.core.plugin_install import NamedLifecycleHook
    from ironsbot.integrations.seer_data.database import SeerDatabase
    from ironsbot.services.seer.images import SeerImageSource

logger = logging.getLogger(__name__)


def icon_warmup_hook(
    db: SeerDatabase, images: SeerImageSource, owner: TaskOwner
) -> NamedLifecycleHook:
    return "basic_icons", partial(start_icon_warmup, db, images, owner)


async def start_icon_warmup(
    db: SeerDatabase, images: SeerImageSource, owner: TaskOwner
) -> None:
    loop = asyncio.get_running_loop()
    changed = asyncio.Event()

    def notify() -> None:
        if not loop.is_closed():
            loop.call_soon_threadsafe(changed.set)

    async def run() -> None:
        while True:
            await changed.wait()
            changed.clear()
            try:
                snapshot = db.render_asset_snapshot()
                if snapshot is None:
                    continue
                keys = await asyncio.to_thread(db.basic_icon_keys)
                ready = 0
                for kind, key in keys:
                    await asyncio.sleep(0.1)
                    if changed.is_set() or db.render_asset_snapshot() is not snapshot:
                        break
                    try:
                        await images.fetch(kind, key, fallback=False)
                    except ImageSourceError:
                        continue
                    ready += 1
                else:
                    logger.info(
                        "Basic icon warmup: ready=%d total=%d", ready, len(keys)
                    )
            except Exception as exc:  # noqa: BLE001 - optional warmup must survive refresh
                logger.warning("Basic icon warmup interrupted: %s", type(exc).__name__)

    db.on_publication_loaded(notify)
    changed.set()
    owner.create(run(), name="seer-basic-icons")
