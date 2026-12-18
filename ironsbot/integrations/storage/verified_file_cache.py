# SPDX-License-Identifier: GPL-3.0-or-later
"""Atomic, integrity-checked byte cache for disposable files."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import uuid
from contextlib import contextmanager, suppress
from threading import RLock
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_SHA256_HEX_LENGTH = 64
_FILENAME_DIGEST_LENGTH = 16
_ENTRY_KEY_LENGTH = 32
_SWEEP_INTERVAL = 128
_EVICTION_RESERVE_PERCENT = 5
_SHA256_CHARACTERS = frozenset("0123456789abcdef")


class CacheWriterBusyError(BlockingIOError):
    """Another process or cache instance owns the current write transaction."""


class VerifiedFileCache:
    """Store byte values behind atomically replaced, checksum-backed entries."""

    def __init__(self, directory: Path, max_size_bytes: int) -> None:
        self._directory = directory
        self._max_size_bytes = max_size_bytes
        self._lock = RLock()
        self._owner = uuid.uuid4().bytes
        self._size: int | None = None
        self._writes = 0

    @contextmanager
    def _writer(self) -> Iterator[None]:
        """Invalidate local accounting whenever another writer took the directory."""
        lock = self._directory / ".writer.lock"
        if lock.is_symlink():
            message = "Unsafe cache lock"
            raise OSError(message)
        fd = os.open(
            lock,
            os.O_CREAT
            | os.O_RDWR
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0),
            0o600,
        )
        try:
            try:
                if os.name == "posix":
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    import msvcrt

                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except (BlockingIOError, PermissionError) as exc:
                message = "Cache directory already has an active writer"
                raise CacheWriterBusyError(message) from exc
            self._claim(fd)
            yield
        except BaseException:
            self._size = None
            raise
        finally:
            os.close(fd)

    def _claim(self, fd: int) -> None:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            message = "Unsafe cache lock"
            raise OSError(message)
        if os.read(fd, len(self._owner)) != self._owner:
            self._size = None
            os.lseek(fd, 0, os.SEEK_SET)
            if os.write(fd, self._owner) != len(self._owner):
                message = "Incomplete cache lock write"
                raise OSError(message)

    def get(self, key: str) -> bytes | None:
        with self._lock:
            entry_key = _entry_key(key)
            index_path = self._index_path(entry_key)
            try:
                metadata = json.loads(index_path.read_text(encoding="utf-8"))
                digest = str(metadata["sha256"])
                if not _is_sha256(digest):
                    return None
                asset_path = self._asset_path(entry_key, digest)
                asset = asset_path.read_bytes()
            except (FileNotFoundError, OSError, TypeError, ValueError, KeyError):
                return None
            if hashlib.sha256(asset).hexdigest() != digest:
                with suppress(OSError, ValueError), self._writer():
                    if (
                        json.loads(index_path.read_text(encoding="utf-8")) == metadata
                        and asset_path.read_bytes() == asset
                    ):
                        self._remove_entry(index_path, asset_path)
                        self._size = None
                return None
            try:
                os.utime(asset_path, None)
            except OSError:
                return None
            return asset

    def put(self, key: str, asset: bytes) -> None:
        with self._lock:
            entry_key = _entry_key(key)
            digest = hashlib.sha256(asset).hexdigest()
            asset_path = self._asset_path(entry_key, digest)
            index_path = self._index_path(entry_key)
            self._directory.mkdir(parents=True, exist_ok=True)
            with self._writer():
                replaced = index_path.exists()
                self._atomic_write_bytes(asset_path, asset)
                self._atomic_write_text(
                    index_path,
                    json.dumps({"sha256": digest}, separators=(",", ":")),
                )
                self._writes += 1
                if self._size is not None:
                    self._size += len(asset)
                if (
                    self._size is None
                    or replaced
                    or self._size > self._max_size_bytes
                    or self._writes >= _SWEEP_INTERVAL
                ):
                    self._cleanup()

    def cleanup(self) -> None:
        with self._lock:
            if self._directory.exists():
                with self._writer():
                    self._cleanup()

    def _cleanup(self) -> None:
        if not self._directory.exists():
            return
        indexed_assets = self._indexed_assets()
        assets = []
        total_size = 0
        for path in self._directory.glob("*.bin"):
            if path.name not in indexed_assets:
                path.unlink(missing_ok=True)
                continue
            info = path.stat()
            total_size += info.st_size
            assets.append((info.st_atime_ns, path, info.st_size))
        target = self._max_size_bytes
        if total_size > target:
            assets.sort()
            # Make room for a batch, without sacrificing a large hot entry.
            if len(assets) >= _SWEEP_INTERVAL:
                reserve = target * _EVICTION_RESERVE_PERCENT // 100
                target -= reserve
        for _, asset_path, size in assets:
            if total_size <= target or (
                total_size <= self._max_size_bytes and total_size - size < target
            ):
                break
            total_size -= size
            asset_path.unlink(missing_ok=True)
            if (index_path := indexed_assets.get(asset_path.name)) is not None:
                index_path.unlink(missing_ok=True)

        self._size = total_size
        self._writes = 0

    def _indexed_assets(self) -> dict[str, Path]:
        indexed: dict[str, Path] = {}
        for index_path in self._directory.glob("*.json"):
            try:
                metadata = json.loads(index_path.read_text(encoding="utf-8"))
                digest = str(metadata["sha256"])
            except (OSError, TypeError, ValueError, KeyError):
                index_path.unlink(missing_ok=True)
                continue
            if not _is_sha256(digest):
                index_path.unlink(missing_ok=True)
                continue
            asset_path = self._asset_path(index_path.stem, digest)
            if asset_path.exists():
                indexed[asset_path.name] = index_path
            else:
                index_path.unlink(missing_ok=True)
        return indexed

    def _index_path(self, entry_key: str) -> Path:
        return self._directory / f"{entry_key}.json"

    def _asset_path(self, entry_key: str, digest: str) -> Path:
        return self._directory / f"{entry_key}-{digest[:_FILENAME_DIGEST_LENGTH]}.bin"

    @staticmethod
    def _atomic_write_bytes(path: Path, data: bytes) -> None:
        temporary = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_bytes(data)
            temporary.replace(path)
        except BaseException:
            # Preserve the original failure even if the directory is unavailable.
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
            raise

    @staticmethod
    def _atomic_write_text(path: Path, value: str) -> None:
        VerifiedFileCache._atomic_write_bytes(path, value.encode("utf-8"))

    @staticmethod
    def _remove_entry(index_path: Path, asset_path: Path) -> None:
        index_path.unlink(missing_ok=True)
        asset_path.unlink(missing_ok=True)


def _entry_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:_ENTRY_KEY_LENGTH]


def _is_sha256(value: str) -> bool:
    return len(value) == _SHA256_HEX_LENGTH and all(
        character in _SHA256_CHARACTERS for character in value
    )
