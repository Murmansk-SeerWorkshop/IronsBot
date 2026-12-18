# SPDX-License-Identifier: MIT
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from ironsbot.services.seer.query_result import QueryChoice, QueryReply, QueryResult
from ironsbot.services.seer.rendering.cache_key import render_request_cache_key
from ironsbot.services.seer.type_calc import (
    MissingTypeRelationError,
    TypeCombinationSnapshot,
    TypeMatchup,
    TypeMatchupDataset,
    custom_type_matchup,
    type_matchup_by_id,
)

if TYPE_CHECKING:
    from ironsbot.services.seer.render_cache import RenderCache, RenderCacheEntry

TypeMatchupRenderer = Callable[[TypeMatchup], Awaitable[bytes]]


class TypeMatchupRepository(Protocol):
    def resolve(self, arg: str) -> tuple[TypeCombinationSnapshot, ...]: ...

    def load_dataset(self) -> TypeMatchupDataset: ...


@dataclass(frozen=True, slots=True)
class TypeRenderSession:
    repository: TypeMatchupRepository
    render: TypeMatchupRenderer
    cache: RenderCache
    version: str = ""


TypeRenderSessionFactory = Callable[[], AbstractContextManager[TypeRenderSession]]
PROMPT_MAX_ITEMS = 20
_ALIAS_LIMIT = 512
NORMAL_TYPE_ID = 8
NORMAL_TYPE_MESSAGE = "普通系不支持属性克制表查询，李在赣神魔"


class TypeQueryService:
    def __init__(self, render_session: TypeRenderSessionFactory) -> None:
        self._render_session = render_session
        self._aliases: OrderedDict[tuple[str, str], int] = OrderedDict()

    async def search(self, arg: str) -> QueryResult[int]:
        return await self._request(None, arg=arg)

    async def select(self, type_id: int) -> QueryResult[int]:
        return await self._request(type_id)

    async def _request(self, type_id: int | None, *, arg: str = "") -> QueryResult[int]:
        with self._render_session() as inputs:
            alias = (inputs.version, arg)
            cached_id = self._aliases.get(alias) if type_id is None else type_id
            entry = _image_entry(inputs, cached_id, arg)
            if image := entry.get():
                return QueryResult(reply=QueryReply(image=image))
            if type_id is None:
                resolved = self._resolve(inputs, arg)
                if isinstance(resolved, QueryResult):
                    return resolved
                type_id = resolved
                if type_id != cached_id:
                    entry = _image_entry(inputs, type_id, arg)
                    if image := entry.get():
                        return QueryResult(reply=QueryReply(image=image))
            try:
                return await self._uncached(inputs, type_id, arg=arg, entry=entry)
            except MissingTypeRelationError as error:
                return QueryResult(reply=QueryReply(text=str(error), complete=False))

    def _resolve(
        self, inputs: TypeRenderSession, arg: str
    ) -> int | QueryResult[int] | None:
        combinations = inputs.repository.resolve(arg)
        if not combinations:
            return None
        if len(combinations) > PROMPT_MAX_ITEMS:
            return QueryResult(
                message=f"重名超过{PROMPT_MAX_ITEMS}个，请重新检索关键词！"
            )
        if len(combinations) != 1:
            return QueryResult(
                choices=tuple(
                    QueryChoice(item.name, str(item.id), item.id)
                    for item in combinations
                )
            )
        target = combinations[0]
        if _contains_normal_type(target):
            return QueryResult(message=NORMAL_TYPE_MESSAGE)
        if inputs.version and inputs.version != "unknown":
            alias = (inputs.version, arg)
            self._aliases[alias] = target.id
            self._aliases.move_to_end(alias)
            if len(self._aliases) > _ALIAS_LIMIT:
                self._aliases.popitem(last=False)
        return target.id

    async def _uncached(
        self,
        inputs: TypeRenderSession,
        type_id: int | None,
        *,
        arg: str,
        entry: RenderCacheEntry,
    ) -> QueryResult[int]:
        missing_message = (
            f"❌未找到属性 {type_id}（这是一个bug，请反馈给开发者）"
            if type_id is not None
            else ""
        )
        dataset = inputs.repository.load_dataset()
        matchup = (
            custom_type_matchup(dataset, arg=arg)
            if type_id is None
            else type_matchup_by_id(dataset, type_id=type_id)
        )
        if matchup is None:
            return QueryResult(message=missing_message)
        if _contains_normal_type(matchup.target):
            return QueryResult(message=NORMAL_TYPE_MESSAGE)
        image = await inputs.render(matchup)
        if image:
            entry.put(image)
        return QueryResult(reply=QueryReply(image=image))


def _image_entry(
    inputs: TypeRenderSession, type_id: int | None, arg: str
) -> RenderCacheEntry:
    # DIY order affects the title, while resolved aliases share the selected ID.
    key = render_request_cache_key(
        "type_matchup", ("query-v2", type_id, arg if type_id is None else "")
    )
    return inputs.cache.entry("type_matchup", key)


def _contains_normal_type(type_combination: TypeCombinationSnapshot) -> bool:
    return NORMAL_TYPE_ID in {
        type_combination.primary_id,
        type_combination.secondary_id,
    }
