# SPDX-License-Identifier: MIT
"""Download only audited official bundles and extract release-equivalent art."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import struct
import warnings
from collections import OrderedDict
from dataclasses import dataclass
from io import BytesIO
from threading import Lock
from typing import TYPE_CHECKING

from httpx import HTTPError, HTTPStatusError

from ironsbot.services.seer.asset_diagnostics import asset_stage
from ironsbot.services.seer.images import (
    ImageSourceError,
    OfficialAssetError,
    RetryableImageSourceError,
)

from .official_index import parse_index

if TYPE_CHECKING:
    from collections.abc import Callable

    from httpx import AsyncClient

    from ironsbot.core.tasks import TaskSpawner
    from ironsbot.services.seer.images import ImageKind, PublishedRenderAssetSnapshot

_ROOT = "https://newseer.61.com/Assets/StandaloneWindows64/DefaultPackage/"
_LOGGER = logging.getLogger(__name__)
_UNITY_IMPORT_LOCK = Lock()
_MAX_READY_BUNDLES = 4
_ROW_FIELDS = 6
_MAX_BYTES = 128 * 1024 * 1024
_SERVER_ERROR = 500
_CACHE_LIMIT = 2


@dataclass(frozen=True)
class Bundle:
    name: str
    size: int
    sha256: str
    version: str = ""


@dataclass(frozen=True)
class Texture:
    path: str
    blob: str
    size: tuple[int, int]
    rgba: str
    package_only: bool = False


# DefaultPackage 20261120150210. No mutable manifest or CDN data can add a row.
_CATALOG = {
    Bundle(
        "b6c9b6671cf0cc436908ba2d913624b7",
        36521632,
        "570fb1b7698ec6ddc7dd2e1247c3b2fd04b6eb4e4af4568aaaaa2244c6511151",
    ): (
        Texture(
            "pet/body/1400224",
            "485818959c394a100ad1221154e70ea8ffa3f3e8",
            (936, 724),
            "d11b1e280049d616f2b00abec9c8ed3bac6ccb0a2f02be7e0a4539c748288e15",
        ),
        Texture(
            "pet/body/1400207",
            "2f8f5db284af722e694915d43cc744d0cd9208fd",
            (1412, 928),
            "956e10276683323f0436012c8a8548c5ba932816730658c74c46bc312dae6742",
        ),
    ),
    Bundle(
        "c680ae28821f27e77a0b68a724eeb9aa",
        34553764,
        "28c059202f661c684770b809705f156b39b9a25e03633a9e48681adc682c7d48",
    ): (
        Texture(
            "pet/body/1400280",
            "485818959c394a100ad1221154e70ea8ffa3f3e8",
            (936, 724),
            "d11b1e280049d616f2b00abec9c8ed3bac6ccb0a2f02be7e0a4539c748288e15",
        ),
        Texture(
            "pet/body/1400284",
            "12d0ed550cd82c9af777037610352606f3180e82",
            (1376, 780),
            "c1a72d64bde25be21a76c5e4019a0973dc6114e1473b3afa6c8d5380b4c75858",
        ),
    ),
    Bundle(
        "5b301c15cbfe2704b729622fa39d80f1",
        10060917,
        "e4208db844dc91b5155dc8d313233c49ed0389f8e5e7de536a64e4b8c1934591",
    ): (
        Texture(
            "pet/body/4800",
            "6db865117d3ee57cc10b2cb156b1d02a7e133e56",
            (1548, 1284),
            "4307e76377bb976f852eb17931ccebc7858f42069c6887bec27b85ad57da76b6",
        ),
    ),
    Bundle(
        "4e75aaed29d946d4dac971ec0f31f37c",
        23903190,
        "987ce6e604ebdd85ecec2f230de0fb57ae969ac323551f2075b425a0347560e0",
    ): (
        Texture(
            "pet/body/4444",
            "43e579e876d844bdb77e602b9124d15f6b9e118b",
            (1444, 1356),
            "468e56eeaa46ef2f3410da505862dc55388c3f7156d146693150d0cd5cc51d80",
        ),
    ),
    Bundle(
        "6f395d2e24ff059c9923ff3f156195e7",
        5186626,
        "0d9d28f8c5fdbf89c6bfc08663bc92601a527fb15ab5ce271f385969818d502e",
    ): (
        Texture(
            "pet/head/4444",
            "6167a5571d2d6dd1e2fd402232a152ee5bb8afa6",
            (200, 200),
            "7c43d0e7a15771bfb52b70a7299fdc5986fe953ea98933e297acdfe1ed92cc00",
        ),
    ),
    Bundle(
        "2e95c6719a85c6efb87151d678ebc756",
        4705039,
        "0fe51f83a763d9dddc5607958e5d376f3dace5c39c017c29728afd3768a9c84d",
    ): (
        Texture(
            "pet/head/4800",
            "c4cb81d3677bf4fd29d867ef9909da92341a2502",
            (200, 200),
            "1fbea9a6d00a927b830e4dc94fac8c95c7512da5528042efe27cfd08ec02fe27",
        ),
    ),
    Bundle(
        "bf29a70b827cc4a5035039393de80d64",
        4639069,
        "b18cefed12ba3ea8142e8eba4ea9802c5acd6d4beb002318356906aa81c54375",
    ): (
        Texture(
            "countermark/icon/10001",
            "543979b15b05c63a2bbb448ad633f2800cffaa46",
            (128, 128),
            "66e882271a8c3915cd6ccd66d6e1ab6a8a3bd82aa6bbfa40f1d3acc55bf2431f",
        ),
    ),
}
_BY_PATH = {
    item.path: (bundle, item) for bundle, items in _CATALOG.items() for item in items
}
_PREFIX = {
    "pet_head": "pet/head",
    "pet_body": "pet/body",
    "mintmark": "countermark/icon",
}


def official_texture(kind: str, key: str) -> tuple[Bundle, Texture] | None:
    return _BY_PATH.get(f"{_PREFIX.get(kind)}/{key}")


def _decode(data: bytearray, textures: tuple[Texture, ...]) -> dict[str, bytes]:
    # UnityPy 1.24.2 imports an old stdlib resource helper on Python 3.11.
    with _UNITY_IMPORT_LOCK, warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message=r"open_binary is deprecated\.",
            category=DeprecationWarning,
            module=r"UnityPy\.helpers\.Tpk",
        )
        import UnityPy
        from UnityPy.classes import Sprite, Texture2D

    wanted = {
        (
            item.path
            if item.path.startswith("assets/")
            else f"assets/art/ui/assets/{item.path}.png"
        ): item
        for item in textures
    }
    seen: set[str] = set()
    result: dict[str, bytes] = {}
    for path, obj in UnityPy.load(bytes(data)).container.items():
        if (item := wanted.get(path.lower())) is None:
            continue
        # effecticon publishes Texture2D, not the same-path Sprite subasset.
        if obj.type.name not in {"Texture2D", "Sprite"} or (
            path.lower().startswith("assets/art/ui/assets/effecticon/")
            and obj.type.name != "Texture2D"
        ):
            continue
        texture = obj.deref_parse_as_object()
        if not isinstance(texture, (Texture2D, Sprite)):
            continue
        if item.path in seen:
            result.pop(item.path, None)
            continue
        seen.add(item.path)
        # Sprite.image extracts just the selected region of a packed atlas.
        image = texture.image.convert("RGBA")
        if not item.rgba or (
            image.size == item.size
            and hashlib.sha256(image.tobytes()).hexdigest() == item.rgba
        ):
            output = BytesIO()
            image.save(output, format="PNG")
            png = output.getvalue()
            header = b"blob %d\0" % len(png)
            if (
                item.package_only
                or item.rgba
                or hashlib.sha1(header + png, usedforsecurity=False).hexdigest()
                == item.blob
            ):
                result[item.path] = png
            else:
                _LOGGER.warning("Official texture blob mismatch key=%s", item.blob[:12])
        else:
            _LOGGER.warning("Official pixel or size mismatch key=%s", item.blob[:12])
    for missing in wanted.values():
        if missing.path not in seen:
            _LOGGER.warning("Official texture missing key=%s", missing.blob[:12])
    return result


class OfficialSeerAssets:
    def __init__(
        self,
        client: AsyncClient,
        *,
        spawn: TaskSpawner,
        source_getter: Callable[
            [ImageKind, str, PublishedRenderAssetSnapshot], str | None
        ]
        | None = None,
    ) -> None:
        self._source = source_getter
        self._indices: OrderedDict[str, asyncio.Task[dict[str, tuple[str, int]]]] = (
            OrderedDict()
        )
        self._groups: OrderedDict[Bundle, dict[str, Texture]] = OrderedDict()
        self._raw: OrderedDict[Bundle, bytearray] = OrderedDict()
        self._client = client
        self._spawn = spawn
        self._workers = asyncio.Semaphore(2)
        self._pending: dict[Bundle, asyncio.Task[dict[str, bytes]]] = {}
        self._ready: OrderedDict[Bundle, dict[str, bytes]] = OrderedDict()

    def resolve(
        self,
        kind: ImageKind,
        key: str,
        snapshot: PublishedRenderAssetSnapshot,
        blob: str | None,
    ) -> tuple[Bundle, Texture] | None:
        # Older releases have no Git blob for Unity soulmarks. Resolve only the
        # exact ID in the versioned official index; _load verifies size and hash.
        if (
            kind == "soulmark_icon"
            and blob is None
            and re.fullmatch("[1-9][0-9]*", key)
            and re.fullmatch("[0-9]{14}", snapshot.package_version)
        ):
            path = f"assets/art/ui/assets/effecticon/{key}.png"
            return Bundle("", 0, "", snapshot.package_version), Texture(
                path, "", (0, 0), "", package_only=True
            )
        if not blob or not re.fullmatch("[0-9a-f]{40}", blob):
            return None
        version = snapshot.package_version
        pinned = official_texture(kind, key)
        if (
            pinned
            and pinned[1].blob == blob
            and version in ("", "20261120150210")
            and not snapshot.official_assets.get("rows")
        ):
            return pinned
        if not self._source or not re.fullmatch("[0-9]{14}", version):
            return None
        source = self._source(kind, key, snapshot)
        path = (source or "").partition(":")[2].partition("#")[0]
        if (
            not source
            or not source.endswith("#blob:" + blob)
            or not path.startswith("newseer/assets/")
            or not path.endswith(".png")
        ):
            return None
        path = path.removeprefix("newseer/").lower()
        return self._resolve_source(snapshot, source, path, blob)

    @staticmethod
    def _resolve_source(
        snapshot: PublishedRenderAssetSnapshot, source: str, path: str, blob: str
    ) -> tuple[Bundle, Texture] | None:
        version = snapshot.package_version
        art = snapshot.official_assets
        rows = art.get("rows")
        if art.get("version") == version and isinstance(rows, dict) and source in rows:
            row = rows[source]
            if not isinstance(row, list) or len(row) != _ROW_FIELDS:
                return None
            name, size, sha, w, h, rgba = row
            if (
                not all(type(i) is int and i > 0 for i in (size, w, h))
                or size > _MAX_BYTES
                or not all(isinstance(i, str) for i in (name, sha, rgba))
                or not re.fullmatch("[a-f0-9]{32}", name)
                or not re.fullmatch("[a-f0-9]{64}", sha)
                or not re.fullmatch("[a-f0-9]{64}", rgba)
            ):
                return None
            return Bundle(name, size, sha, version), Texture(path, blob, (w, h), rgba)
        bundle = Bundle("", 0, "", version)
        locations = art.get("locations")
        if art.get("version") == version and isinstance(locations, dict):
            match locations.get(path):
                case [str(name), int(size)] if (
                    re.fullmatch("[a-f0-9]{32}", name) and 0 < size <= _MAX_BYTES
                ):
                    bundle = Bundle(name, size, "", version)
        references = art.get("references")
        if art.get("version") == version and isinstance(references, dict):
            match references.get(source):
                case [int(width), int(height), str(digest)] if (
                    width > 0 and height > 0 and re.fullmatch("[a-f0-9]{64}", digest)
                ):
                    return bundle, Texture(path, blob, (width, height), digest)
        known = _BY_PATH.get(
            path.removeprefix("assets/art/ui/assets/").removesuffix(".png")
        )
        if version == "20261120150210" and known and known[1].blob == blob:
            return known
        return bundle, Texture(path, blob, (0, 0), "")

    async def _index(self, version: str) -> dict[str, tuple[str, int]]:
        try:
            async with self._workers:
                data = await self._download(
                    f"PackageManifest_DefaultPackage_{version}.bytes", 16777216
                )
            return await asyncio.to_thread(parse_index, bytes(data), version)
        except (ValueError, struct.error) as exc:
            raise OfficialAssetError("官方索引解析失败") from exc

    async def _download(self, name: str, limit: int) -> bytearray:
        data = bytearray()
        try:
            async with (
                asyncio.timeout(12),
                self._client.stream(
                    "GET", _ROOT + name, follow_redirects=False
                ) as response,
            ):
                response.raise_for_status()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > limit:
                        raise OfficialAssetError("官方资源超出大小限制")
                    data.extend(chunk)
        except HTTPStatusError as exc:
            status = exc.response.status_code
            if status >= _SERVER_ERROR or status in (408, 429):
                raise RetryableImageSourceError(str(status)) from exc
            raise ImageSourceError(str(status)) from exc
        except (HTTPError, TimeoutError, OSError) as exc:
            raise RetryableImageSourceError("Official_asset_unavailable") from exc
        return data

    async def fetch(self, bundle: Bundle, texture: Texture) -> bytes:
        if not bundle.name:
            version = bundle.version
            task = self._indices.get(version)
            if task is None or (task.done() and (task.cancelled() or task.exception())):
                task = self._spawn(self._index(version), name="seer-official-index")
                self._indices[version] = task
                if len(self._indices) > _CACHE_LIMIT:
                    self._indices.popitem(last=False)
            entry = (await asyncio.shield(task)).get(texture.path)
            if not entry:
                raise OfficialAssetError("官方索引缺少路径")
            bundle = Bundle(*entry, "", version)
        return await self._fetch(bundle, texture)

    async def _fetch(self, bundle: Bundle, texture: Texture) -> bytes:
        asset_stage("等待官方资源包校验与解码")
        key = repr(texture) if bundle.version else texture.path
        if key in self._ready.get(bundle, {}):
            self._ready.move_to_end(bundle)
            result = self._ready[bundle]
        else:
            if bundle.version:
                self._groups.setdefault(bundle, {})[texture.path] = texture
            task = self._pending.get(bundle)
            if task is None:
                task = self._spawn(self._load(bundle), name="seer-official-bundle")
                self._pending[bundle] = task
            result = await asyncio.shield(task)
        if data := result.get(key):
            return data
        raise OfficialAssetError("官方纹理未通过验证或缺失")

    async def _decode_bundle(self, bundle: Bundle, data: bytearray) -> dict[str, bytes]:
        if not bundle.version:
            result = await asyncio.to_thread(_decode, data, _CATALOG[bundle])
        else:
            result = self._ready.get(bundle, {}).copy()
            attempted: set[Texture] = set()
            while wanted := tuple(
                t
                for t in self._groups.get(bundle, {}).values()
                if t not in attempted and repr(t) not in result
            ):
                decoded = await asyncio.to_thread(_decode, data, wanted)
                attempted.update(wanted)
                result.update(
                    {repr(t): decoded[t.path] for t in wanted if t.path in decoded}
                )
            if result:
                self._raw[bundle] = data
                if len(self._raw) > _CACHE_LIMIT:
                    self._raw.popitem(last=False)
        return result

    async def _load(self, bundle: Bundle) -> dict[str, bytes]:
        try:
            async with self._workers:
                data = self._raw.get(bundle)
                if data is None:
                    data = await self._download(bundle.name, bundle.size)
                digest = (
                    hashlib.sha256(data).hexdigest()
                    if bundle.sha256
                    else hashlib.md5(data, usedforsecurity=False).hexdigest()
                )
                if len(data) != bundle.size:
                    raise OfficialAssetError("官方资源包大小不符")
                if digest != (bundle.sha256 or bundle.name):
                    raise OfficialAssetError("官方资源包哈希不符")
                try:
                    result = await self._decode_bundle(bundle, data)
                except Exception as error:
                    _LOGGER.warning(
                        "Official bundle decode failed: %s", type(error).__name__
                    )
                    raise OfficialAssetError("官方资源包解码失败") from error
        except (HTTPError, TimeoutError, OSError) as error:
            raise RetryableImageSourceError("Official_asset_unavailable") from error
        else:
            if result:
                self._ready[bundle] = result
                if len(self._ready) > _MAX_READY_BUNDLES:
                    self._ready.popitem(last=False)
            return result
        finally:
            self._groups.pop(bundle, None)
            self._pending.pop(bundle, None)
