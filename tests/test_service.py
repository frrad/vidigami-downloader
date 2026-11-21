from __future__ import annotations

import hashlib
import os
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest

from vidigami_downloader import service
from vidigami_downloader.config import AppConfig, StorageConfig, VidigamiConfig
from vidigami_downloader.downloads import (
    DownloadError,
    DownloadResult,
    FileStamp,
    archive_filename,
)
from vidigami_downloader.graphql import DownloadOption
from vidigami_downloader.models import MediaRecord, SelectedMedia
from vidigami_downloader.progress import ProgressEvent
from vidigami_downloader.state import StateStore


def _config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        vidigami=VidigamiConfig(
            organization_id="org|synthetic",
            space_id="space|synthetic",
            page_ids=("page|synthetic",),
        ),
        storage=StorageConfig(
            database_path=tmp_path / "state.sqlite3",
            archive_directory=tmp_path / "archive",
            reports_directory=tmp_path / "reports",
        ),
    )


class FakeDownloadAPI:
    def __init__(self, ids: list[str], missing: set[str] | None = None) -> None:
        self.ids = ids
        self.missing = missing or set()
        self.batches: list[tuple[str, ...]] = []

    def get_media_downloads(
        self, media_ids: list[str]
    ) -> dict[str, tuple[dict[str, str], list[DownloadOption]]]:
        self.batches.append(tuple(media_ids))
        return {
            media_id: (
                {"id": media_id, "originalFileName": f"{media_id}.jpg"},
                [] if media_id in self.missing else [
                    DownloadOption("original", f"https://cdn.invalid/{media_id}")
                ],
            )
            for media_id in media_ids
        }


def test_run_sync_dry_run_does_not_write_state_or_request_downloads(tmp_path: Path) -> None:
    config = _config(tmp_path)

    class DiscoveryOnlyAPI:
        def enumerate_page_media(self, page_id: str) -> list[str]:
            assert page_id == "page|synthetic"
            return ["media|one"]

        def get_media_downloads(self, media_ids: list[str]) -> dict[str, Any]:
            raise AssertionError("dry-run must not request download records")

    store = StateStore()
    summary = service.run_sync(config, dry_run=True, api=DiscoveryOnlyAPI(), store=store)

    assert summary.result.dry_run is True
    assert summary.result.candidate_count == 1
    assert summary.selected == ()
    assert summary.downloads == service.DownloadSummary(0, 0, 0, 0)
    assert store.snapshot().media == ()
    assert store.connection.execute("SELECT COUNT(*) FROM sync_runs").fetchone()[0] == 0
    store.close()


def test_download_selected_batches_ids_and_records_completed_downloads(
    monkeypatch: Any, tmp_path: Path
) -> None:
    config = _config(tmp_path)
    ids = [f"media|{index:02d}" for index in range(51)]
    selected = tuple(
        SelectedMedia(MediaRecord(media_id, filename=f"{media_id}.jpg"), ("page|synthetic",))
        for media_id in ids
    )
    store = StateStore()
    for item in selected:
        store.upsert_media(item.media)
    api = FakeDownloadAPI(ids)
    calls: list[str] = []
    statements: list[str] = []
    store.connection.commit()
    store.connection.set_trace_callback(statements.append)

    def fake_download(
        request: Any, destination: Path, *, timeout: float, before_publish: Any
    ) -> DownloadResult:
        assert timeout == config.network.request_timeout_seconds
        assert not store.connection.in_transaction
        calls.append(request.media_id)
        destination.mkdir(parents=True, exist_ok=True)
        path = destination / f"{request.media_id}.jpg"
        body = request.media_id.encode("utf-8")
        result = DownloadResult(request.media_id, path, len(body), hashlib.sha256(body).hexdigest())
        before_publish(result)
        path.write_bytes(body)
        return result

    monkeypatch.setattr(service, "download_media", fake_download)
    events = []
    summary = service._download_selected(config, api, store, selected, progress=events.append)

    assert [len(batch) for batch in api.batches] == [50, 1]
    assert api.batches[0] == tuple(ids[:50])
    assert api.batches[1] == (ids[50],)
    assert calls == ids
    assert summary == service.DownloadSummary(51, 51, 0, 0)
    assert events[-1] == ProgressEvent("Downloading files", 51, 51)
    rows = store.connection.execute(
        "SELECT media_id, status, byte_count, sha256 FROM downloads ORDER BY media_id"
    ).fetchall()
    assert len(rows) == 51
    assert {row["status"] for row in rows} == {"complete"}
    assert all(row["byte_count"] == len(row["media_id"].encode()) for row in rows)
    # One durable intent per new file, then two batched completion updates.
    assert sum(statement == "COMMIT" for statement in statements) == 53
    store.close()


def test_download_selected_records_generic_failures_without_signed_urls(
    monkeypatch: Any, tmp_path: Path
) -> None:
    config = _config(tmp_path)
    selected = tuple(
        SelectedMedia(MediaRecord(media_id, filename="photo.jpg"), ("page|synthetic",))
        for media_id in ("media|missing", "media|failed")
    )
    store = StateStore()
    for item in selected:
        store.upsert_media(item.media)
    api = FakeDownloadAPI([item.media.media_id for item in selected], missing={"media|missing"})

    def fake_download(*args: Any, **kwargs: Any) -> DownloadResult:
        raise DownloadError("signed URL must not leak")

    monkeypatch.setattr(service, "download_media", fake_download)
    summary = service._download_selected(config, api, store, selected)

    assert summary == service.DownloadSummary(2, 0, 0, 2)
    rows = store.connection.execute(
        "SELECT media_id, status, last_error FROM downloads ORDER BY media_id"
    ).fetchall()
    assert [(row["media_id"], row["status"], row["last_error"]) for row in rows] == [
        ("media|failed", "failed", "Download failed"),
        ("media|missing", "failed", "No compatible download URL was returned"),
    ]
    assert "signed URL" not in " ".join(str(row["last_error"]) for row in rows)
    store.close()


def test_verify_downloads_distinguishes_valid_and_invalid_files(tmp_path: Path) -> None:
    store = StateStore()
    valid_path = tmp_path / "valid.bin"
    valid_path.write_bytes(b"valid")
    store.upsert_media(MediaRecord("media|valid"))
    store.upsert_media(MediaRecord("media|missing"))
    store.record_download(
        "media|valid",
        status="complete",
        local_path=str(valid_path),
        sha256=hashlib.sha256(b"valid").hexdigest(),
    )
    store.record_download(
        "media|missing",
        status="complete",
        local_path=str(tmp_path / "not-there.bin"),
        sha256=hashlib.sha256(b"missing").hexdigest(),
    )

    assert service.verify_downloads(store) == (2, 1, 1)
    store.close()


def _seed_download(
    config: AppConfig, store: StateStore, media_id: str = "media|one",
    *, cached: bool = True, body: bytes = b"original",
) -> tuple[SelectedMedia, Path]:
    item = SelectedMedia(MediaRecord(media_id, filename="photo.jpg"), ("page|synthetic",))
    store.upsert_media(item.media)
    path = config.storage.archive_directory / archive_filename(media_id, "photo.jpg")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    stamp = FileStamp.read(path)
    store.record_download(
        media_id, status="complete", quality="original",
        local_path=str(path), sha256=hashlib.sha256(body).hexdigest(),
        byte_count=len(body), completed_at="2026-01-01T00:00:00+00:00",
        file_mtime_ns=stamp.mtime_ns if cached else None,
        file_ctime_ns=stamp.ctime_ns if cached else None,
    )
    return item, path


def _forbidden(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("Unchanged local files must not trigger expensive work")


def test_unchanged_archive_has_no_hash_metadata_url_requests_or_download_writes(
    monkeypatch: Any, tmp_path: Path
) -> None:
    config = _config(tmp_path)
    store = StateStore()
    selected = tuple(_seed_download(config, store, f"media|{i}")[0] for i in range(101))
    before = store.connection.total_changes
    original_rows = [tuple(row) for row in store.download_records().values()]
    api = FakeDownloadAPI([])
    monkeypatch.setattr(service, "hash_file", _forbidden)
    monkeypatch.setattr(service, "extract_local_metadata", _forbidden)
    monkeypatch.setattr(service, "download_media", _forbidden)
    events = []

    result = service._download_selected(config, api, store, selected, progress=events.append)

    assert result == service.DownloadSummary(101, 101, 101, 0)
    assert api.batches == []
    assert store.connection.total_changes == before
    assert [tuple(row) for row in store.download_records().values()] == original_rows
    assert events[-1] == ProgressEvent("Checking local files", 101, 101, reused=101)
    assert not any(event.stage == "Downloading files" for event in events)
    store.close()


def test_legacy_download_is_compared_once_then_cached(monkeypatch: Any, tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = StateStore()
    item, path = _seed_download(config, store, cached=False)
    original = store.download_records()[item.media.media_id]
    api = FakeDownloadAPI([])
    hashes = []
    real_hash = service.hash_file

    def count_hash(candidate: Path) -> tuple[str, int]:
        hashes.append(candidate)
        return real_hash(candidate)

    monkeypatch.setattr(service, "hash_file", count_hash)
    monkeypatch.setattr(service, "extract_local_metadata", _forbidden)
    for _ in range(2):
        assert service._download_selected(config, api, store, (item,)).reused == 1
    updated = store.download_records()[item.media.media_id]
    assert hashes == [path]
    assert api.batches == []
    assert updated["sha256"] == original["sha256"]
    assert updated["completed_at"] == original["completed_at"]
    assert updated["requested_at"] == original["requested_at"]
    assert updated["verified_at"]
    store.close()


@pytest.mark.parametrize("cached", [False, True])
def test_corruption_preserves_baseline_and_file_even_when_size_and_mtime_match(
    monkeypatch: Any, tmp_path: Path, cached: bool
) -> None:
    config = _config(tmp_path)
    store = StateStore()
    item, path = _seed_download(config, store, cached=cached)
    before = store.download_records()[item.media.media_id]
    original_stat = path.stat()
    path.write_bytes(b"tampered")  # Same byte count as "original".
    os.utime(path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    # Filesystems can coalesce rapid writes into one timestamp tick. Model
    # the later change-time deterministically while keeping mtime unchanged.
    real_stamp = FileStamp.read

    def changed_stamp(candidate: Path) -> FileStamp:
        current = real_stamp(candidate)
        return FileStamp(current.size, current.mtime_ns, original_stat.st_ctime_ns + 1)

    monkeypatch.setattr(FileStamp, "read", changed_stamp)
    api = FakeDownloadAPI([])
    monkeypatch.setattr(service, "download_media", _forbidden)

    result = service._download_selected(config, api, store, (item,))

    assert result == service.DownloadSummary(1, 0, 0, 1)
    after = store.download_records()[item.media.media_id]
    assert after["sha256"] == before["sha256"]
    assert after["byte_count"] == before["byte_count"]
    assert after["completed_at"] == before["completed_at"]
    assert path.read_bytes() == b"tampered"
    assert api.batches == []
    assert service.verify_downloads(store) == (1, 0, 1)
    assert service.verify_downloads(store) == (1, 0, 1)
    assert store.download_records()[item.media.media_id]["sha256"] == before["sha256"]
    store.close()


def test_timestamp_only_change_is_verified_then_reused_without_metadata(
    monkeypatch: Any, tmp_path: Path
) -> None:
    config = _config(tmp_path)
    store = StateStore()
    item, path = _seed_download(config, store)
    stamp = path.stat()
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000))
    monkeypatch.setattr(service, "extract_local_metadata", _forbidden)
    real_hash = service.hash_file
    calls = []

    def count_hash(candidate: Path) -> tuple[str, int]:
        calls.append(candidate)
        return real_hash(candidate)

    monkeypatch.setattr(service, "hash_file", count_hash)
    for _ in range(2):
        assert service._download_selected(config, FakeDownloadAPI([]), store, (item,)).reused == 1
    assert calls == [path]
    store.close()


def test_only_missing_file_requests_a_download_and_next_run_is_fast(
    monkeypatch: Any, tmp_path: Path
) -> None:
    config = _config(tmp_path)
    store = StateStore()
    existing, _ = _seed_download(config, store, "media|existing")
    missing, path = _seed_download(config, store, "media|missing")
    path.unlink()
    api = FakeDownloadAPI(["media|missing"])
    downloads = []

    def restore(
        request: Any, destination: Path, *, timeout: float, before_publish: Any
    ) -> DownloadResult:
        downloads.append(request.media_id)
        assert not store.connection.in_transaction
        result = DownloadResult(request.media_id, path, 8, hashlib.sha256(b"original").hexdigest())
        before_publish(result)
        path.write_bytes(b"original")
        return result

    monkeypatch.setattr(service, "download_media", restore)
    result = service._download_selected(config, api, store, (existing, missing))
    assert result == service.DownloadSummary(2, 2, 1, 0)
    assert downloads == ["media|missing"]
    assert api.batches == [("media|missing",)]
    assert store.download_records()["media|missing"]["completed_at"] == "2026-01-01T00:00:00+00:00"
    monkeypatch.setattr(service, "hash_file", _forbidden)
    monkeypatch.setattr(service, "extract_local_metadata", _forbidden)
    monkeypatch.setattr(service, "download_media", _forbidden)
    second = service._download_selected(config, FakeDownloadAPI([]), store, (existing, missing))
    assert second.reused == 2
    store.close()


def test_restored_different_bytes_do_not_replace_expected_checksum(
    monkeypatch: Any, tmp_path: Path
) -> None:
    config = _config(tmp_path)
    store = StateStore()
    item, path = _seed_download(config, store)
    before = store.download_records()[item.media.media_id]
    path.unlink()

    def wrong_restore(
        request: Any, destination: Path, *, timeout: float, before_publish: Any
    ) -> DownloadResult:
        path.write_bytes(b"different")
        return DownloadResult(
            request.media_id, path, 9, hashlib.sha256(b"different").hexdigest()
        )

    monkeypatch.setattr(service, "download_media", wrong_restore)
    api = FakeDownloadAPI([item.media.media_id])
    result = service._download_selected(config, api, store, (item,))
    assert result.failed == 1
    after = store.download_records()[item.media.media_id]
    assert after["sha256"] == before["sha256"]
    assert after["byte_count"] == before["byte_count"]
    assert after["completed_at"] == before["completed_at"]
    assert path.read_bytes() == b"different"
    assert service.verify_downloads(store) == (1, 0, 1)
    store.close()


def test_orphan_existing_file_is_preserved_without_establishing_a_baseline(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = StateStore()
    item, path = _seed_download(config, store)
    store.connection.execute("DELETE FROM downloads")
    store.connection.commit()
    api = FakeDownloadAPI([])
    assert service._download_selected(config, api, store, (item,)).failed == 1
    assert path.read_bytes() == b"original"
    assert store.download_records()[item.media.media_id]["sha256"] is None
    assert api.batches == []
    store.close()


def test_verify_primes_fast_path_without_replacing_baseline_or_download_time(
    monkeypatch: Any, tmp_path: Path
) -> None:
    config = _config(tmp_path)
    store = StateStore()
    item, _ = _seed_download(config, store, cached=False)
    before = store.download_records()[item.media.media_id]
    assert service.verify_downloads(store) == (1, 1, 0)
    monkeypatch.setattr(service, "hash_file", _forbidden)
    assert service._download_selected(config, FakeDownloadAPI([]), store, (item,)).reused == 1
    after = store.download_records()[item.media.media_id]
    assert after["sha256"] == before["sha256"]
    assert after["completed_at"] == before["completed_at"]
    store.close()


def test_quality_change_cannot_silently_reuse_or_overwrite_existing_file(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = StateStore()
    item, path = _seed_download(config, store)
    store.update_download(item.media.media_id, quality="thumbnail")
    api = FakeDownloadAPI([])
    assert service._download_selected(config, api, store, (item,)).failed == 1
    assert api.batches == []
    assert path.read_bytes() == b"original"
    store.close()


def test_fallback_download_remembers_requested_quality(monkeypatch: Any, tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = StateStore()
    item = SelectedMedia(MediaRecord("media|fallback", filename="photo.jpg"), ())
    store.upsert_media(item.media)
    store.connection.commit()

    class FallbackAPI(FakeDownloadAPI):
        def get_media_downloads(
            self, media_ids: list[str]
        ) -> dict[str, tuple[dict[str, str], list[DownloadOption]]]:
            result = super().get_media_downloads(media_ids)
            for _, options in result.values():
                options[:] = [DownloadOption("print", "https://cdn.invalid/fallback")]
            return result

    def download(
        request: Any, destination: Path, *, timeout: float, before_publish: Any
    ) -> DownloadResult:
        path = destination / archive_filename(request.media_id, request.original_filename)
        path.parent.mkdir(parents=True, exist_ok=True)
        result = DownloadResult(request.media_id, path, 8, hashlib.sha256(b"fallback").hexdigest())
        before_publish(result)
        path.write_bytes(b"fallback")
        return result

    monkeypatch.setattr(service, "download_media", download)
    api = FallbackAPI(["media|fallback"])
    assert service._download_selected(config, api, store, (item,)).failed == 0
    row = store.download_records()["media|fallback"]
    assert row["quality"] == "print"
    assert row["requested_quality"] == "original"
    monkeypatch.setattr(service, "hash_file", _forbidden)
    assert service._download_selected(config, FakeDownloadAPI([]), store, (item,)).reused == 1
    store.close()


def test_archive_move_rechecks_bytes_then_remaps_path(
    monkeypatch: Any, tmp_path: Path
) -> None:
    from dataclasses import replace

    config = _config(tmp_path)
    store = StateStore()
    item, path = _seed_download(config, store)
    relocated = tmp_path / "relocated"
    relocated.mkdir()
    path.rename(relocated / path.name)
    moved_config = replace(
        config, storage=replace(config.storage, archive_directory=relocated)
    )
    original_hash = store.download_records()[item.media.media_id]["sha256"]
    result = service._download_selected(moved_config, FakeDownloadAPI([]), store, (item,))
    assert result.reused == 1
    row = store.download_records()[item.media.media_id]
    assert row["sha256"] == original_hash
    assert row["local_path"] == str(relocated / path.name)
    monkeypatch.setattr(service, "hash_file", _forbidden)
    assert service._download_selected(moved_config, FakeDownloadAPI([]), store, (item,)).reused == 1
    store.close()


class _DownloadResponse(BytesIO):
    headers = {"Content-Length": str(len(b"original"))}


@pytest.mark.parametrize("interrupt_at", ["before_publish", "after_publish", "progress"])
def test_interrupted_new_download_recovers_after_reopening_database(
    monkeypatch: Any, tmp_path: Path, interrupt_at: str
) -> None:
    from vidigami_downloader import downloads

    config = _config(tmp_path)
    store = StateStore(config.storage.database_path)
    item = SelectedMedia(MediaRecord("media|interrupted", filename="photo.jpg"), ())
    store.upsert_media(item.media)
    store.connection.commit()
    monkeypatch.setattr(downloads, "_open_url", lambda *_: _DownloadResponse(b"original"))
    real_link = downloads.os.link

    def interrupted_link(source: Path, destination: Path) -> None:
        if interrupt_at == "after_publish":
            real_link(source, destination)
        raise KeyboardInterrupt

    def progress(event: ProgressEvent) -> None:
        if event.stage == "Downloading files" and event.completed == 1:
            raise KeyboardInterrupt

    if interrupt_at != "progress":
        monkeypatch.setattr(downloads.os, "link", interrupted_link)
    with pytest.raises(KeyboardInterrupt):
        service._download_selected(
            config, FakeDownloadAPI([item.media.media_id]), store, (item,),
            progress=progress if interrupt_at == "progress" else None,
        )
    store.close()

    # Simulate process restart: recovery must rely on committed state, not RAM.
    store = StateStore(config.storage.database_path)
    pending = store.download_records()[item.media.media_id]
    assert pending["status"] == "pending"
    assert pending["sha256"] == hashlib.sha256(b"original").hexdigest()
    assert pending["file_mtime_ns"] is None
    assert Path(pending["local_path"]).exists() == (interrupt_at != "before_publish")
    monkeypatch.setattr(downloads.os, "link", real_link)
    api = FakeDownloadAPI([item.media.media_id])
    result = service._download_selected(config, api, store, (item,))
    assert result == service.DownloadSummary(1, 1, int(interrupt_at != "before_publish"), 0)
    assert bool(api.batches) == (interrupt_at == "before_publish")
    restored = store.download_records()[item.media.media_id]
    assert restored["status"] == "complete"
    assert restored["completed_at"]
    assert restored["sha256"] == pending["sha256"]
    assert service.verify_downloads(store) == (1, 1, 0)
    store.close()


def test_same_size_edit_before_download_returns_cannot_prime_cache(
    monkeypatch: Any, tmp_path: Path
) -> None:
    from vidigami_downloader import downloads

    config = _config(tmp_path)
    store = StateStore()
    item = SelectedMedia(MediaRecord("media|mutated", filename="photo.jpg"), ())
    store.upsert_media(item.media)
    store.connection.commit()
    monkeypatch.setattr(downloads, "_open_url", lambda *_: _DownloadResponse(b"original"))
    real_download = service.download_media

    def modified_download(*args: Any, **kwargs: Any) -> DownloadResult:
        result = real_download(*args, **kwargs)
        result.path.write_bytes(b"tampered")
        return result

    monkeypatch.setattr(service, "download_media", modified_download)
    result = service._download_selected(
        config, FakeDownloadAPI([item.media.media_id]), store, (item,)
    )
    assert result.failed == 1
    record = store.download_records()[item.media.media_id]
    assert record["sha256"] == hashlib.sha256(b"original").hexdigest()
    assert record["file_mtime_ns"] is None
    assert record["file_ctime_ns"] is None
    assert Path(record["local_path"]).read_bytes() == b"tampered"
    assert service.verify_downloads(store) == (1, 0, 1)
    api = FakeDownloadAPI([])
    assert service._download_selected(config, api, store, (item,)).failed == 1
    assert api.batches == []
    store.close()
