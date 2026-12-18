from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ironsbot.core.aliases import AliasIndex
from ironsbot.core.bilibili import normalize_account_alias

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from ironsbot.core.bilibili import BiliConfig

logger = logging.getLogger(__name__)
NAME_RETRY_SECONDS = 300
NAME_BATCH_SIZE = 20


def verified_public_name(uid: int, name: object) -> str | None:
    if not isinstance(name, str):
        return None
    name = name.strip()
    if not name or name in {f"UID {uid}", f"UID:{uid}", str(uid), "该账号"}:
        return None
    return name


def configured_account_alias_lookup(
    config: BiliConfig,
    aliases: Iterable[str],
) -> AliasIndex[int]:
    """Build the configured Bilibili alias lookup for one delivery target."""

    return AliasIndex.from_pairs(
        (
            (alias, config.accounts[alias].uid)
            for alias in aliases
            if alias in config.accounts
        ),
        normalizer=normalize_account_alias,
    )


@dataclass(slots=True)
class BiliAccountNames:
    fetch_name: Callable[[int], Awaitable[str | None]] | None = None
    names: dict[int, str] = field(default_factory=dict)
    request_interval_seconds: float = 0.5
    fetch_names: Callable[[list[int]], Awaitable[dict[int, str]]] | None = None
    load_name: Callable[[int], tuple[str, float] | None] | None = None
    save_name: Callable[[int, str, float], bool] | None = None
    clock: Callable[[], float] = time.time
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _observed_at: dict[int, float] = field(default_factory=dict, init=False)
    _loaded: set[int] = field(default_factory=set, init=False)
    _unsaved: set[int] = field(default_factory=set, init=False)
    _retry_after: dict[int, float] = field(default_factory=dict, init=False)

    def observe(self, uid: int, name: object, observed_at: float | None = None) -> None:
        normalized = verified_public_name(uid, name)
        if uid <= 0 or normalized is None:
            return
        stamp = self.clock() if observed_at is None else observed_at
        self.name_for_uid(uid)
        previous = self._observed_at.get(uid, float("-inf"))
        if stamp < previous or (
            stamp == previous
            and (uid not in self._unsaved or self.names.get(uid) != normalized)
        ):
            return
        self.names[uid] = normalized
        self._observed_at[uid] = stamp
        if self.save_name is not None:
            self._unsaved.add(uid)
            if self.save_name(uid, normalized, stamp):
                self._unsaved.discard(uid)

    async def refresh(self, uids: Iterable[int]) -> bool:
        requested = tuple(dict.fromkeys(int(uid) for uid in uids if int(uid) > 0))
        if all(self.name_for_uid(uid) for uid in requested):
            return True
        if self.fetch_name is None and self.fetch_names is None:
            return False

        async with self._lock:
            now = self.clock()
            missing = [
                uid
                for uid in requested
                if not self.name_for_uid(uid) and now >= self._retry_after.get(uid, 0)
            ]
            for uid in missing:
                self._retry_after[uid] = now + NAME_RETRY_SECONDS
            if self.fetch_names is not None:
                await self._refresh_batches(missing, now, self.fetch_names)
            elif self.fetch_name is not None:
                await self._refresh_individually(missing, now, self.fetch_name)
        return all(self.name_for_uid(uid) for uid in requested)

    async def _refresh_batches(
        self,
        missing: list[int],
        now: float,
        fetch: Callable[[list[int]], Awaitable[dict[int, str]]],
    ) -> None:
        for index in range(0, len(missing), NAME_BATCH_SIZE):
            batch = missing[index : index + NAME_BATCH_SIZE]
            try:
                names = await fetch(batch)
            except Exception as error:  # noqa: BLE001 - preserve cached names
                logger.warning(
                    "Bilibili account name lookup failed: kind=%s accounts=%d",
                    type(error).__name__,
                    len(batch),
                )
                continue
            for uid in batch:
                self.observe(uid, names.get(uid), now)

    async def _refresh_individually(
        self,
        missing: list[int],
        now: float,
        fetch: Callable[[int], Awaitable[str | None]],
    ) -> None:
        for index, uid in enumerate(missing):
            try:
                name = await fetch(uid)
            except Exception:
                logger.exception("failed to fetch Bilibili account name: uid=%s", uid)
            else:
                self.observe(uid, name, now)
            if self.request_interval_seconds > 0 and index < len(missing) - 1:
                await asyncio.sleep(self.request_interval_seconds)

    def name_for_uid(self, uid: int) -> str | None:
        uid = int(uid)
        if self.load_name is not None and uid not in self._loaded:
            self._loaded.add(uid)
            if uid not in self.names and (stored := self.load_name(uid)) is not None:
                name, stamp = stored
                if normalized := verified_public_name(uid, name):
                    self.names[uid] = normalized
                    self._observed_at[uid] = stamp
        return verified_public_name(uid, self.names.get(uid))

    def public_name_alias_lookup(self, uids: Iterable[int]) -> AliasIndex[int]:
        """Return the public-name/UID aliases that are available to one target."""

        allowed_uids = tuple(dict.fromkeys(int(uid) for uid in uids if int(uid) > 0))
        pairs: list[tuple[str, int]] = [(str(uid), uid) for uid in allowed_uids]
        pairs.extend(
            (name, uid)
            for uid in allowed_uids
            if (name := self.name_for_uid(uid)) is not None
        )
        return AliasIndex.from_pairs(pairs, normalizer=normalize_account_alias)
