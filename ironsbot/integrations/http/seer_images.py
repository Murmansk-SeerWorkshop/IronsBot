# SPDX-License-Identifier: MIT
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from functools import partial
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from httpx import (
    AsyncClient,
    ConnectError,
    ConnectTimeout,
    HTTPStatusError,
    NetworkError,
    RemoteProtocolError,
    RequestError,
    TimeoutException,
    codes,
)

from ironsbot.services.seer.asset_diagnostics import (
    asset_stage,
    pet_info_portrait_fetch,
)
from ironsbot.services.seer.images import (
    ImageSourceError,
    ImageSourceStatusError,
    MissingImageRepositoryError,
    PreparedImageRequest,
    RetryableImageSourceError,
    placeholder_image,
    validate_image_data,
)
from ironsbot.services.seer.render_pipeline import render_step

from .asset_race import Route, UnavailableRouteError, race
from .official_seer_assets import official_texture
from .seer_image_attempts import asset_attempt, attempt_outcome

if TYPE_CHECKING:
    from collections.abc import Callable

    from httpx import Response

    from ironsbot.integrations.http.clients import HttpClients
    from ironsbot.services.seer.images import (
        AssetAdmission,
        AssetRepositoryKind,
        ImageKind,
        PublishedRenderAssetSnapshot,
    )

    from .official_seer_assets import OfficialSeerAssets

_PINNED_ASSET_PATHS: dict[ImageKind, tuple[tuple[AssetRepositoryKind, str], ...]] = {
    "abnormal": (
        ("battle_effect", "newseer/assets/art/ui/assets/battleeffect/abnormal/{}.png"),
    ),
    "autocard_chip": (("default", "newseer/assets/game/ui/autocard/s2chip/{}.png"),),
    "autocard_card": (("default", "newseer/assets/art/autocard/texture/cards/{}.png"),),
    "autocard_role": (
        ("default", "newseer/assets/art/autocard/texture/roles/card/{}.png"),
    ),
    "battle_effect": (
        (
            "battle_effect",
            "newseer/assets/art/ui/assets/battleeffect/abnormal/{}.png",
        ),
    ),
    "common": (("default", "newseer/assets/art/ui/common/{}.png"),),
    "element_type": (("element_type", "newseer/assets/art/ui/assets/pettype/{}.png"),),
    "equip": (("equip", "newseer/assets/art/ui/assets/item/cloth/prev/{}.png"),),
    "item": (
        ("item", "newseer/assets/art/ui/assets/item/doodle/icon/{}.png"),
        ("item", "newseer/assets/art/ui/assets/item/petitem/icon/{}.png"),
        ("item", "newseer/assets/art/ui/assets/item/skillstone/icon/{}.png"),
        ("item", "newseer/assets/art/ui/assets/item/throw/icon/{}.png"),
        ("item", "newseer/assets/art/ui/assets/item/userinfo/icon/{}.png"),
    ),
    "mintmark": (("mintmark", "newseer/assets/art/ui/assets/countermark/icon/{}.png"),),
    "mount": (
        ("default", "newseer/assets/art/ui/assets/item/cloth/prev/{}.png"),
        ("default", "newseer/assets/art/ui/assets/item/cloth/icon/{}.png"),
        ("mount", "mount/{}.png"),
    ),
    "pet_body": (("pet_body", "newseer/assets/art/ui/assets/pet/body/{}.png"),),
    "pet_head": (("pet_head", "newseer/assets/art/ui/assets/pet/head/{}.png"),),
    "sign_buff": (
        ("sign_buff", "newseer/assets/art/ui/assets/battleeffect/signbuff/{}.png"),
    ),
    "soulmark_icon": (("default", "newseer/assets/art/ui/assets/effecticon/{}.png"),),
    "suit": (("suit", "newseer/assets/art/ui/assets/item/cloth/suiticon/{}.png"),),
    "title": (("title", "newseer/assets/art/ui/assets/achieve/title/{}.png"),),
}
_PINNED_ASSET_ROOTS = (
    "https://raw.githubusercontent.com/{repository}/{revision}/",
    "https://cdn.jsdelivr.net/gh/{repository}@{revision}/",
)
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_LFS_POINTER = re.compile(
    rb"version https://git-lfs.github.com/spec/v1\r?\n"
    rb"oid sha256:([0-9a-f]{64})\r?\nsize ([0-9]+)\r?\n?"
)
_AUDITED_PRIMARY_REPOSITORY = "Murmansk-SeerWorkshop/seer-unity-assets"
_CNB_SUIT_REPOSITORY = "HurryWang/seer-unity-suit-assets"
_CNB_SUIT_REF = "main"
_CNB_BODY_REPOSITORY = "HurryWang/seer-unity-img-assets"
_CNB_BODY_REF = "master"
_CNB_INVALID_IMAGE_MESSAGE = "CNB 素材不是 PNG 图片"
_CNB_INVALID_LFS_POINTER_MESSAGE = "CNB 立绘 LFS 指针格式无效"
_CNB_MISSING_LFS_URL_MESSAGE = "CNB 立绘 LFS 下载地址缺失"
_CNB_INVALID_LFS_URL_MESSAGE = "CNB 立绘 LFS 下载地址无效"
_CNB_INVALID_LFS_HOST_MESSAGE = "CNB 立绘 LFS 下载域名无效"
_CNB_LFS_CHECKSUM_MESSAGE = "CNB 立绘 LFS 校验失败"
_CNB_BLOB_MISMATCH_MESSAGE = "CNB 素材与当前发布版本不一致"
_PUBLISHED_BLOB_MISMATCH_MESSAGE = "图片与发布 Git blob 不一致"
_CNB_FALLBACK_PATHS: dict[ImageKind, tuple[str, str, str]] = {
    "battle_effect": (
        _CNB_SUIT_REPOSITORY,
        _CNB_SUIT_REF,
        "battleeffect_abnormal/{}.png",
    ),
    "mintmark": (
        _CNB_SUIT_REPOSITORY,
        _CNB_SUIT_REF,
        "countermark_icon/{}.png",
    ),
    "pet_body": (_CNB_BODY_REPOSITORY, _CNB_BODY_REF, "pet_body/{}.png"),
    # CNB pet heads are WebP, not the published PNG blobs. imgs/head is unrelated.
    "sign_buff": (
        _CNB_SUIT_REPOSITORY,
        _CNB_SUIT_REF,
        "battleeffect_signbuff/{}.png",
    ),
    "soulmark_icon": (
        _CNB_SUIT_REPOSITORY,
        _CNB_SUIT_REF,
        "effecticon/{}.png",
    ),
    "suit": (
        _CNB_SUIT_REPOSITORY,
        _CNB_SUIT_REF,
        "defaultpackage_assets_art_ui_assets_item_cloth_suiticon/{}.png",
    ),
}
_LOGGER = logging.getLogger(__name__)
_PET_INFO_SOURCE_TIMEOUT_SECONDS = 10.0
_ICON_REQUEST_TIMEOUT_SECONDS = 10.0
_PET_INFO_BLOB_HEDGE_SECONDS = 0.3
_PET_INFO_BLOB_TIMEOUT_SECONDS = 25.0
_PET_INFO_BLOB_MAX_BYTES = 12 * 1024 * 1024
_PET_INFO_BLOB_MIN_PART_BYTES = 256 * 1024
_PET_INFO_BLOB_MAX_PARTS = 8
_BLOB_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")
_BLOB_RANGE_ERROR = "发布立绘下载区间不一致"
_BLOB_SIZE_ERROR = "发布立绘超过下载大小限制"
_VERIFIED_CDN_ROOT = "https://fastly.jsdelivr.net/gh/"


class HttpSeerImageSource:
    def __init__(
        self,
        clients: HttpClients,
        *,
        asset_snapshot_getter: Callable[[], PublishedRenderAssetSnapshot | None],
        asset_blob_getter: Callable[
            [ImageKind, str, PublishedRenderAssetSnapshot], str | None
        ]
        | None = None,
        official_assets: OfficialSeerAssets | None = None,
    ) -> None:
        self._clients = clients
        self._health = clients.seer_health
        self._network = clients.seer_asset_slots
        self._official = official_assets
        self._asset_snapshot_getter = asset_snapshot_getter
        self._asset_blob_getter = asset_blob_getter

    async def fetch(
        self,
        kind: ImageKind,
        key: str,
        *,
        fallback: bool = True,
    ) -> bytes:
        request = self.prepare(kind, key, fallback=fallback)
        try:
            return await request.fetch()
        except ImageSourceError:
            if request.fallback is None:
                raise
            return request.fallback()

    def prepare(
        self,
        kind: ImageKind,
        key: str,
        *,
        fallback: bool,
    ) -> PreparedImageRequest:
        if kind == "flash_soulmark_icon":
            return self._clients.flash_manifest.prepare(
                self._clients, key, fallback=fallback
            )
        snapshot = self._asset_snapshot_getter()
        if snapshot is None:
            raise ImageSourceError("当前数据版本缺少已验证的渲染素材清单")
        urls = self._urls_for(kind, key, snapshot)
        cnb_url = self._cnb_url_for(kind, key, snapshot)
        bounded = kind == "pet_body" and pet_info_portrait_fetch.get()
        identity = snapshot.cache_identity
        if kind not in {"pet_body", "pet_head"}:
            identity = f"verified-unity-v1:{identity}:{snapshot.package_version}"
        official = official_texture(kind, key)
        blob = (
            self._asset_blob_getter(kind, key, snapshot)
            if self._asset_blob_getter is not None
            and (kind in {"pet_body", "pet_head"} or official is not None)
            else None
        )
        if blob and kind in {"pet_body", "pet_head"}:
            identity = f"{identity}:blob:{blob}"
        operation = partial(
            self._race_sources,
            kind,
            key,
            snapshot,
            urls,
            cnb_url,
            bounded=bounded,
            blob=blob,
        )
        return PreparedImageRequest(
            identity=identity,
            fetch=operation,
            fallback=partial(placeholder_image, kind) if fallback else None,
            flight_policy="pet-info" if bounded else "",
            scheduled=partial(operation)
            if kind in {"pet_head", "element_type"}
            else None,
        )

    async def _race_sources(  # noqa: PLR0913
        self,
        kind: ImageKind,
        key: str,
        snapshot: PublishedRenderAssetSnapshot,
        urls: tuple[str, ...],
        cnb_url: str | None,
        admit: AssetAdmission | None = None,
        *,
        bounded: bool,
        blob: str | None,
    ) -> bytes:
        # Resolve unpinned texture blobs only on cache misses, off the event loop.
        if not blob and self._asset_blob_getter:
            blob = await asyncio.to_thread(self._asset_blob_getter, kind, key, snapshot)
        # Charts and pools already fetch many small images in parallel batches.
        bulk_icon = kind in {"element_type", "pet_head"}
        timeout = _PET_INFO_SOURCE_TIMEOUT_SECONDS if bounded else None
        read = partial(
            self._read_url,
            request_timeout=_ICON_REQUEST_TIMEOUT_SECONDS if bulk_icon else None,
        )
        routes = [
            Route(
                "github-raw",
                partial(read, "github-raw", urls[0], blob, timeout),
            )
        ]
        if self._official and (snapshot.package_version or official_texture(kind, key)):
            routes.append(
                Route(
                    "official-unity",
                    partial(self._read_official, kind, key, snapshot, blob),
                )
            )
        for url in urls[1:]:
            label = (
                "github-raw"
                if url.startswith(_PINNED_ASSET_ROOTS[0].split("{")[0])
                else "jsdelivr"
            )
            routes.append(Route(label, partial(read, label, url, blob, timeout)))
        if bounded and cnb_url and blob and re.fullmatch(r"[0-9a-f]{40}", blob):
            routes.extend(
                [
                    Route("github-blob", partial(self._fetch_published_blob, blob)),
                    Route(
                        "jsdelivr-fastly",
                        partial(self._fetch_verified_portrait_cdn, key, snapshot, blob),
                    ),
                ]
            )
        if self._asset_blob_getter:
            for alternate in snapshot.fallback_urls.get(kind, {}).get(key, ()):
                label = "cnb" if alternate.startswith("https://cnb.cool/") else "seerh5"
                routes.append(
                    Route(
                        label,
                        partial(
                            self._read_alternate,
                            kind,
                            key,
                            snapshot,
                            alternate,
                            label,
                            timeout,
                        ),
                    )
                )
            if cnb_url:
                routes.append(
                    Route(
                        "cnb",
                        partial(
                            self._read_alternate,
                            kind,
                            key,
                            snapshot,
                            cnb_url,
                            "cnb",
                            timeout,
                        ),
                    )
                )
        if admit is not None:
            # Unity already owns a bounded, shared bundle task. Only serial
            # icon routes use this callback; hedged races keep one outer slot.
            routes = [
                route
                if route.name == "official-unity"
                else Route(route.name, partial(admit, route.fetch))
                for route in routes
            ]
        return await race(
            routes,
            self._health,
            second=_PET_INFO_BLOB_HEDGE_SECONDS,
            hedge=not bulk_icon,
        )

    async def _read_official(
        self,
        kind: ImageKind,
        key: str,
        snapshot: PublishedRenderAssetSnapshot,
        blob: str | None,
    ) -> bytes:
        assert self._official
        match = await asyncio.to_thread(
            self._official.resolve, kind, key, snapshot, blob
        )
        if not match:
            raise UnavailableRouteError("无可靠官方映射")
        with asset_attempt("official-unity"):
            return await self._official.fetch(*match)

    async def _read_alternate(  # noqa: PLR0913
        self,
        kind: ImageKind,
        key: str,
        snapshot: PublishedRenderAssetSnapshot,
        url: str,
        label: str,
        timeout: float | None,
    ) -> bytes:
        assert self._asset_blob_getter
        digest = await asyncio.to_thread(self._asset_blob_getter, kind, key, snapshot)
        if not digest:
            raise UnavailableRouteError("缺少发布素材校验值")
        if label != "cnb":
            return await self._read_url(label, url, digest, timeout)
        try:
            with asset_attempt(label):
                async with asyncio.timeout(timeout):
                    data = await self._fetch_cnb(kind, url, digest)
                validate_image_data(data)
                self._remember_probe(label, url, data)
                return data
        except (HTTPStatusError, RequestError, TimeoutError) as error:
            raise _image_source_error(error) from error

    def _remember_probe(self, label: str, url: str, data: bytes) -> None:
        if len(data) > 64 * 1024 or urlsplit(url).query:
            return
        digest = hashlib.sha256(data).digest()
        clients = self._clients

        async def check() -> bool | None:
            try:
                async with (
                    clients.seer_asset_slots,
                    asyncio.timeout(5),
                    clients.origin.stream("GET", url) as response,
                ):
                    if response.status_code in {404, 410}:
                        return None
                    response.raise_for_status()
                    body = await _read_capped_bytes(response, 64 * 1024)
                    return True if hashlib.sha256(body).digest() == digest else None
            except (HTTPStatusError, RequestError, TimeoutError):
                return False
            except ImageSourceError:
                return None

        self._health.remember(label, check)

    async def _read_url(
        self,
        label: str,
        url: str,
        digest: str | None,
        timeout: float | None,
        *,
        request_timeout: float | None = None,
    ) -> bytes:
        try:
            with asset_attempt(label):
                async with asyncio.timeout(timeout):
                    with render_step("素材请求"):
                        data = await self._get(
                            self._clients.cache, url, request_timeout
                        )
                asset_stage("校验与解码")
                with render_step("素材校验与解码"):
                    validate_image_data(data)
                    _verify_expected_blob(data, digest)
                self._remember_probe(label, url, data)
                return data
        except (HTTPStatusError, RequestError, TimeoutError) as error:
            raise _image_source_error(error) from error

    async def _fetch_verified_portrait_cdn(
        self, key: str, snapshot: PublishedRenderAssetSnapshot, digest: str
    ) -> bytes:
        repository = snapshot.repository_for("pet_body")
        if repository is None or repository.repository != _AUDITED_PRIMARY_REPOSITORY:
            raise ImageSourceError(_PUBLISHED_BLOB_MISMATCH_MESSAGE)
        path = _PINNED_ASSET_PATHS["pet_body"][0][1].format(key)
        pinned_repository = f"{repository.repository}@{repository.revision}"
        url = f"{_VERIFIED_CDN_ROOT}{pinned_repository}/{path}"
        try:
            with asset_attempt("jsdelivr-fastly"):
                async with (
                    asyncio.timeout(_PET_INFO_BLOB_TIMEOUT_SECONDS),
                    self._clients.seer_mirror_slots,
                ):
                    image = await self._read_published_blob(
                        url, accept="image/png", retry_connection=True
                    )
                _verify_published_png(image, digest)
        except (HTTPStatusError, RequestError, TimeoutError) as error:
            raise _image_source_error(error) from None
        return image

    async def _fetch_published_blob(self, digest: str) -> bytes:
        url = f"https://api.github.com/repos/{_AUDITED_PRIMARY_REPOSITORY}/git/blobs/{digest}"
        try:
            with asset_attempt("github-blob"):
                async with (
                    asyncio.timeout(_PET_INFO_BLOB_TIMEOUT_SECONDS),
                    self._clients.seer_blob_slots,
                ):
                    image = await self._read_published_blob(url)
                _verify_published_png(image, digest)
        except (HTTPStatusError, RequestError, TimeoutError) as error:
            raise _image_source_error(error) from None
        return image

    async def _read_published_blob(
        self,
        url: str,
        *,
        accept: str = "application/vnd.github.raw+json",
        retry_connection: bool = False,
    ) -> bytes:
        async def read_part(
            start: int, end: int, *, total: int | None = None
        ) -> tuple[bytes, int]:
            try:
                return await self._read_blob_part(
                    url, start, end, accept=accept, total=total
                )
            except (ConnectError, ConnectTimeout):
                if not retry_connection:
                    raise
                _LOGGER.debug("Verified CDN portrait range: retrying connection")
                return await self._read_blob_part(
                    url, start, end, accept=accept, total=total
                )

        first, total = await read_part(0, 0)
        if total == len(first):
            return first
        remaining = total - len(first)
        count = min(
            _PET_INFO_BLOB_MAX_PARTS,
            (remaining + _PET_INFO_BLOB_MIN_PART_BYTES - 1)
            // _PET_INFO_BLOB_MIN_PART_BYTES,
        )
        pieces = await asyncio.gather(
            *(
                read_part(
                    1 + index * remaining // count,
                    (index + 1) * remaining // count,
                    total=total,
                )
                for index in range(count)
            ),
            return_exceptions=True,
        )
        result = bytearray(first)
        for piece in pieces:
            if isinstance(piece, BaseException):
                raise piece
            result.extend(piece[0])
        return bytes(result)

    async def _read_blob_part(
        self,
        url: str,
        start: int,
        end: int,
        *,
        accept: str,
        total: int | None = None,
    ) -> tuple[bytes, int]:
        # HTTP caches need not understand partial content; the assembled image uses
        # the existing manifest-keyed asset cache after verification instead.
        async with (
            self._network,
            self._clients.origin.stream(
                "GET",
                url,
                headers={
                    "Accept": accept,
                    "Accept-Encoding": "identity",
                    "Range": f"bytes={start}-{end}",
                },
                follow_redirects=False,
            ) as response,
        ):
            response.raise_for_status()
            if response.status_code == codes.OK and total is None:
                cap = _PET_INFO_BLOB_MAX_BYTES
            else:
                match = _BLOB_RANGE.fullmatch(response.headers.get("Content-Range", ""))
                if (
                    response.status_code != codes.PARTIAL_CONTENT
                    or match is None
                    or (int(match[1]), int(match[2])) != (start, end)
                    or (total is not None and int(match[3]) != total)
                    or not end < int(match[3]) <= _PET_INFO_BLOB_MAX_BYTES
                ):
                    raise ImageSourceError(_BLOB_RANGE_ERROR)
                cap = end - start + 1
                total = int(match[3])
            data = await _read_capped_bytes(response, cap)
            if total is not None and len(data) != cap:
                raise ImageSourceError(_BLOB_RANGE_ERROR)
            return data, total if total is not None else len(data)

    def _cnb_url_for(
        self,
        kind: ImageKind,
        key: str,
        snapshot: PublishedRenderAssetSnapshot,
    ) -> str | None:
        source = _CNB_FALLBACK_PATHS.get(kind)
        if source is None:
            return None
        repository_kind = _PINNED_ASSET_PATHS[kind][0][0]
        repository = snapshot.repository_for(repository_kind)
        if repository is None or repository.repository != _AUDITED_PRIMARY_REPOSITORY:
            return None
        cnb_repository, cnb_ref, path = source
        return (
            f"https://cnb.cool/{cnb_repository}/-/git/raw/{cnb_ref}/"
            f"imgs/{path.format(key)}"
        )

    async def _fetch_cnb(
        self,
        kind: ImageKind,
        url: str,
        expected_blob: str,
    ) -> bytes:
        data = await self._get(self._clients.cache, url)
        asset_stage("校验与解码")
        pointer_matches = _git_blob(data) == expected_blob
        if kind == "pet_body" and data.startswith(
            b"version https://git-lfs.github.com"
        ):
            data = await self._fetch_cnb_lfs(data)
        if not pointer_matches and _git_blob(data) != expected_blob:
            raise ImageSourceError(_CNB_BLOB_MISMATCH_MESSAGE)
        if not data.startswith(_PNG_SIGNATURE):
            raise ImageSourceError(_CNB_INVALID_IMAGE_MESSAGE)
        return data

    async def _fetch_cnb_lfs(self, pointer: bytes) -> bytes:
        match = _LFS_POINTER.fullmatch(pointer)
        if match is None:
            raise ImageSourceError(_CNB_INVALID_LFS_POINTER_MESSAGE)
        oid = match.group(1).decode("ascii")
        size = int(match.group(2))
        with asset_attempt("cnb-lfs-batch"):
            download_url = await self._cnb_lfs_download_url(oid, size)
        with asset_attempt("cnb-lfs-download"):
            data = await self._get(self._clients.cache, download_url)
            asset_stage("校验与解码")
            if len(data) != size or hashlib.sha256(data).hexdigest() != oid:
                raise ImageSourceError(_CNB_LFS_CHECKSUM_MESSAGE)
        return data

    async def _cnb_lfs_download_url(self, oid: str, size: int) -> str:
        async with self._network:
            response = await self._clients.cache.post(
                f"https://cnb.cool/{_CNB_BODY_REPOSITORY}.git/info/lfs/objects/batch",
                headers={
                    "Accept": "application/vnd.git-lfs+json",
                    "Content-Type": "application/vnd.git-lfs+json",
                },
                json={
                    "operation": "download",
                    "transfers": ["basic"],
                    "objects": [{"oid": oid, "size": size}],
                },
            )
        response.raise_for_status()
        asset_stage("校验与解码")
        try:
            payload = response.json()
            download_url = payload["objects"][0]["actions"]["download"]["href"]
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as error:
            raise ImageSourceError(_CNB_MISSING_LFS_URL_MESSAGE) from error
        if not isinstance(download_url, str):
            raise ImageSourceError(_CNB_INVALID_LFS_URL_MESSAGE)
        parsed_url = urlsplit(download_url)
        if parsed_url.scheme != "https" or parsed_url.hostname != "lfs.cnb.cool":
            raise ImageSourceError(_CNB_INVALID_LFS_HOST_MESSAGE)
        return download_url

    def _urls_for(
        self,
        kind: ImageKind,
        key: str,
        snapshot: PublishedRenderAssetSnapshot,
    ) -> tuple[str, ...]:
        urls: list[str] = []
        for repository_kind, path in _PINNED_ASSET_PATHS[kind]:
            repository = snapshot.repository_for(repository_kind)
            if repository is None:
                continue
            roots = (
                root.format(
                    repository=repository.repository,
                    revision=repository.revision,
                )
                for root in _PINNED_ASSET_ROOTS
            )
            urls.extend(f"{root}{path.format(key)}" for root in roots)
        if not urls:
            raise MissingImageRepositoryError(kind)
        return tuple(dict.fromkeys(urls))

    async def _get(
        self,
        client: AsyncClient,
        url: str,
        request_timeout: float | None = None,
    ) -> bytes:
        async with self._network, asyncio.timeout(request_timeout):
            response = await client.get(url)
        response.raise_for_status()
        return response.content


def _image_source_error(
    error: HTTPStatusError | RequestError | TimeoutError,
) -> ImageSourceError:
    if isinstance(error, HTTPStatusError):
        return ImageSourceStatusError(
            error.response.status_code,
            f"HTTP {error.response.status_code}",
        )
    if isinstance(
        error, (NetworkError, RemoteProtocolError, TimeoutException, TimeoutError)
    ):
        return RetryableImageSourceError(attempt_outcome(error))
    return ImageSourceError(attempt_outcome(error))


def _git_blob(data: bytes) -> str:
    return hashlib.sha1(
        f"blob {len(data)}\0".encode() + data, usedforsecurity=False
    ).hexdigest()


def _verify_expected_blob(data: bytes, expected_blob: str | None) -> None:
    if expected_blob is not None and _git_blob(data) != expected_blob:
        raise ImageSourceError(_PUBLISHED_BLOB_MISMATCH_MESSAGE)


async def _read_capped_bytes(response: Response, cap: int) -> bytes:
    data = bytearray()
    async for chunk in response.aiter_bytes():
        if len(data) + len(chunk) > cap:
            raise ImageSourceError(_BLOB_SIZE_ERROR)
        data.extend(chunk)
    return bytes(data)


def _verify_published_png(image: bytes, digest: str) -> None:
    if not image.startswith(_PNG_SIGNATURE) or _git_blob(image) != digest:
        raise ImageSourceError(_PUBLISHED_BLOB_MISMATCH_MESSAGE)
    validate_image_data(image)
