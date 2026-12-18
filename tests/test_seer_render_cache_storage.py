import multiprocessing
import os
from multiprocessing.synchronize import Event
from pathlib import Path

import pytest

from ironsbot.integrations.storage.render_cache import (
    UNKNOWN_RENDER_CACHE_VERSION,
    FileRenderCache,
)
from ironsbot.integrations.storage.verified_file_cache import (
    CacheWriterBusyError,
    VerifiedFileCache,
)


def _test_cache(
    cache_dir: Path,
    *,
    max_size_bytes: int = 1024,
    version: str = "2026-06-12T00:00:00",
) -> FileRenderCache:
    return FileRenderCache(
        cache_dir,
        max_size_bytes,
        version_getter=lambda: version,
    )


def test_render_cache_get_and_put_are_scoped_by_db_version(tmp_path: Path) -> None:
    cache = _test_cache(tmp_path)

    cache.entry("pet_info", "25").put(b"png-data")

    assert cache.entry("pet_info", "25").get() == b"png-data"
    assert cache.entry("pet_info", "26").get() is None
    assert len(list(tmp_path.glob("*.bin"))) == 1
    assert len(list(tmp_path.glob("*.json"))) == 1


def test_render_cache_is_scoped_by_project_metadata(tmp_path: Path) -> None:
    first = FileRenderCache(
        tmp_path,
        1024,
        version_getter=lambda: "release",
        scope="https://example.test/first",
    )
    second = FileRenderCache(
        tmp_path,
        1024,
        version_getter=lambda: "release",
        scope="https://example.test/second",
    )

    first.entry("pet_info", "25").put(b"first")

    assert first.entry("pet_info", "25").get() == b"first"
    assert second.entry("pet_info", "25").get() is None


def test_bound_render_cache_keeps_late_writes_in_original_release(
    tmp_path: Path,
) -> None:
    cache = _test_cache(tmp_path, version="old")
    cache.entry("pet_info", "1").put(b"unbound-render")
    old = cache.bind("old", lambda _: True).entry("pet_info", "1")
    fresh = cache.bind("new", lambda _: True).entry("pet_info", "1")
    assert old.get() is None
    fresh.put(b"new-render")
    old.put(b"late-old-render")
    assert fresh.get() == b"new-render"
    assert old.get() == b"late-old-render"
    assert (
        cache.bind("old", lambda _: True).entry("pet_info", "1").get()
        == b"late-old-render"
    )
    unavailable = cache.bind("old", lambda _: False).entry("pet_info", "1")
    unavailable.put(b"unavailable")
    assert unavailable.get() is None
    unknown = cache.bind("unknown", lambda _: True).entry("pet_info", "1")
    unknown.put(b"unknown")
    assert unknown.get() is None


def test_render_cache_skips_unknown_db_version(tmp_path: Path) -> None:
    cache_dir = tmp_path / "render-cache"
    cache = _test_cache(cache_dir, version=UNKNOWN_RENDER_CACHE_VERSION)

    cache.entry("pet_info", "25").put(b"png-data")

    assert cache.entry("pet_info", "25").get() is None
    assert not cache_dir.exists()


def test_render_cache_skips_categories_without_complete_manifest_scope(
    tmp_path: Path,
) -> None:
    cache = FileRenderCache(
        tmp_path,
        1024,
        version_getter=lambda: "release",
        category_available=lambda category: category == "pet_info",
    )

    cache.entry("new_content", "request").put(b"png-data")

    assert cache.entry("new_content", "request").get() is None
    assert list(tmp_path.glob("*.bin")) == []


def _hold_writer(directory: Path, ready: Event, release: Event) -> None:
    with VerifiedFileCache(directory, 1024)._writer():
        ready.set()
        if not release.wait(30):
            raise TimeoutError


def test_render_cache_rejects_cross_process_writes_until_release(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cache = _test_cache(tmp_path)
    entries = [
        cache.entry("pet_info", "25"),
        cache.bind("release", lambda _: True).entry("pet_info", "25"),
    ]
    for entry in entries:
        entry.put(b"original")
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    owner = ctx.Process(target=_hold_writer, args=(tmp_path, ready, release))
    owner.start()
    try:
        assert ready.wait(20)
        before = {
            p.name: p.read_bytes() for p in tmp_path.glob("*.*") if p.suffix != ".lock"
        }
        with pytest.raises(CacheWriterBusyError):
            cache.cleanup()
        for entry in entries:
            entry.put(b"blocked")
        assert caplog.text.count("Render cache writer busy") == len(entries)
        assert before == {
            p.name: p.read_bytes() for p in tmp_path.glob("*.*") if p.suffix != ".lock"
        }
    finally:
        release.set()
        owner.join(10)
    assert owner.exitcode == 0
    for entry in entries:
        assert entry.get() == b"original"
        entry.put(b"next")
        assert entry.get() == b"next"


def test_competing_cache_writers_fail_before_modifying_entries(tmp_path: Path) -> None:
    first = VerifiedFileCache(tmp_path, 5)
    second = VerifiedFileCache(tmp_path, 5)
    first.put("old", b"old")
    with first._writer():
        with pytest.raises(BlockingIOError):
            second.put("old", b"new")
        with pytest.raises(BlockingIOError):
            second.cleanup()
    assert first.get("old") == b"old"
    second.put("next", b"x")
    os.utime(
        next(p for p in tmp_path.glob("*.bin") if p.stat().st_size == len(b"old")),
        (1, 1),
    )
    first.put("new", b"xx")
    assert first.get("old") is None
    assert first.get("next") == b"x"
    assert first.get("new") == b"xx"


def test_cache_sweeps_in_batches_and_reclaims_orphans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "ironsbot.integrations.storage.verified_file_cache._SWEEP_INTERVAL", 3
    )
    cache = VerifiedFileCache(tmp_path, 1024)
    cache.put("first", b"a")
    orphan = tmp_path / "orphan.bin"
    orphan.write_bytes(b"unused")
    cache.put("second", b"b")
    cache.put("third", b"c")
    assert orphan.exists()
    cache.put("fourth", b"d")
    assert not orphan.exists()
    assert cache.get("first") == b"a"


def test_full_cache_keeps_bounded_headroom_for_new_entries(tmp_path: Path) -> None:
    capacity = 140
    cache = VerifiedFileCache(tmp_path, capacity)
    for index in range(capacity + 1):
        cache.put(str(index), b"x")
    count = len(list(tmp_path.glob("*.bin")))
    assert capacity * 95 // 100 <= count < capacity
    cache.put("extra", b"x")
    assert len(list(tmp_path.glob("*.bin"))) == count + 1


def test_render_cache_cleanup_removes_least_recently_used_entry(tmp_path: Path) -> None:
    cache = _test_cache(tmp_path, max_size_bytes=5)

    cache.entry("pet_info", "old").put(b"old")
    old_asset = next(tmp_path.glob("*.bin"))
    os.utime(old_asset, (1, 1))
    cache.entry("pet_info", "new").put(b"new")

    assert cache.entry("pet_info", "old").get() is None
    assert cache.entry("pet_info", "new").get() == b"new"


def test_render_cache_discards_corrupt_entry(tmp_path: Path) -> None:
    cache = _test_cache(tmp_path)
    cache.entry("pet_info", "25").put(b"png-data")
    next(tmp_path.glob("*.bin")).write_bytes(b"corrupt")

    assert cache.entry("pet_info", "25").get() is None


@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("suffix", [".bin", ".json"])
def test_render_cache_failed_replace_preserves_previous_image(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    bound: bool,
    suffix: str,
) -> None:
    cache = _test_cache(tmp_path)
    target = cache.bind("release", lambda _: True) if bound else cache
    entry = target.entry("pet_info", "private-request-key")
    entry.put(b"previous-image")
    original_replace = Path.replace

    def fail_replace(path: Path, destination: Path) -> Path:
        if path.suffix == ".tmp" and destination.suffix == suffix:
            msg = "private filesystem detail"
            raise PermissionError(msg)
        return original_replace(path, destination)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_replace)
        entry.put(b"replacement-image")

    assert entry.get() == b"previous-image"
    assert not list(tmp_path.glob("*.tmp"))
    assert "Render cache write failed" in caplog.text
    assert "error_type=PermissionError" in caplog.text
    assert "elapsed_ms=" in caplog.text
    assert "private-request-key" not in caplog.text
    assert "private filesystem detail" not in caplog.text
    assert "replacement-image" not in caplog.text

    cache.cleanup()
    assert entry.get() == b"previous-image"
    assert len(list(tmp_path.glob("*.bin"))) == 1
    entry.put(b"replacement-image")
    assert entry.get() == b"replacement-image"
    assert len(list(tmp_path.glob("*.bin"))) == 1


@pytest.mark.parametrize("bound", [False, True])
def test_render_cache_partial_write_removes_temporary_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    bound: bool,
) -> None:
    cache = _test_cache(tmp_path)
    target = cache.bind("release", lambda _: True) if bound else cache
    entry = target.entry("pet_info", "25")
    original_write = Path.write_bytes

    def fail_write(path: Path, data: bytes) -> int:
        if path.suffix == ".tmp":
            original_write(path, data[:1])
            msg = "disk full"
            raise OSError(msg)
        return original_write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_bytes", fail_write)
        entry.put(b"completed-image")

    assert entry.get() is None
    assert not list(tmp_path.glob("*.tmp"))
    assert not list(tmp_path.glob("*.bin"))
    assert not list(tmp_path.glob("*.json"))
    entry.put(b"completed-image")
    assert entry.get() == b"completed-image"


def test_render_cache_cleanup_failure_keeps_committed_image(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cache = _test_cache(tmp_path)
    entry = cache.entry("pet_info", "25")

    def fail_cleanup(_cache: VerifiedFileCache) -> None:
        msg = "cleanup unavailable"
        raise OSError(msg)

    with monkeypatch.context() as patch:
        patch.setattr(VerifiedFileCache, "_cleanup", fail_cleanup)
        entry.put(b"completed-image")

    assert entry.get() == b"completed-image"
    assert "Render cache write failed" in caplog.text
    assert not list(tmp_path.glob("*.tmp"))
    cache.cleanup()
    assert entry.get() == b"completed-image"


def test_verified_cache_cleanup_does_not_mask_original_write_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = VerifiedFileCache(tmp_path, 1024)
    original_unlink = Path.unlink

    def fail_replace(_path: Path, _destination: Path) -> Path:
        msg = "original write failure"
        raise PermissionError(msg)

    def fail_unlink(path: Path, *, missing_ok: bool = False) -> None:
        if path.suffix == ".tmp":
            msg = "secondary cleanup failure"
            raise OSError(msg)
        original_unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_replace)
        patch.setattr(Path, "unlink", fail_unlink)
        with pytest.raises(PermissionError, match="original write failure"):
            cache.put("asset", b"asset-data")

    assert cache.get("asset") is None
    assert not list(tmp_path.glob("*.json"))


@pytest.mark.parametrize("bound", [False, True])
def test_render_cache_does_not_hide_programming_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    bound: bool,
) -> None:
    cache = _test_cache(tmp_path)
    target = cache.bind("release", lambda _: True) if bound else cache
    entry = target.entry("pet_info", "25")

    def fail_put(_cache: VerifiedFileCache, _key: str, _data: bytes) -> None:
        msg = "invalid cache implementation"
        raise RuntimeError(msg)

    monkeypatch.setattr(VerifiedFileCache, "put", fail_put)
    with pytest.raises(RuntimeError, match="invalid cache implementation"):
        entry.put(b"completed-image")


def test_render_entry_does_not_publish_across_version_changes(tmp_path: Path) -> None:
    version = "old"
    cache = FileRenderCache(tmp_path, 1024, version_getter=lambda: version)
    old = cache.entry("pet_info", "25")
    assert old.get() is None
    version = "new"
    old.put(b"mixed-version-render")
    assert old.get() is None
    fresh = cache.entry("pet_info", "25")
    assert fresh.get() is None
    fresh.put(b"new-render")
    assert fresh.get() == b"new-render"
    old.put(b"late-old-render")
    assert fresh.get() == b"new-render"
    version = "old"
    assert cache.entry("pet_info", "25").get() is None


def test_render_entry_cannot_gain_scope_after_preparation(tmp_path: Path) -> None:
    available = False
    cache = FileRenderCache(
        tmp_path,
        1024,
        version_getter=lambda: "release",
        category_available=lambda _category: available,
    )
    unavailable = cache.entry("pet_info", "25")
    available = True
    unavailable.put(b"unproven-render")
    assert cache.entry("pet_info", "25").get() is None
    fresh = cache.entry("pet_info", "25")
    available = False
    fresh.put(b"revoked-scope-render")
    assert fresh.get() is None
    assert not list(tmp_path.glob("*.bin"))
