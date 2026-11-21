"""Application wiring for the command-line interface.

This module is intentionally small: authentication, API transport, state, and
selection remain independently testable, while the CLI gets one safe place to
compose them.  It never logs bearer tokens or signed media URLs.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from sqlite3 import Row
from typing import Any

from .auth import (
    AuthenticationError,
    DotenvTokenStore,
    OAuthClient,
    OAuthConfig,
    ReauthenticationRequired,
)
from .config import AppConfig
from .credentials import login_credentials
from .downloads import (
    DownloadError,
    DownloadRequest,
    DownloadResult,
    FileStamp,
    download_media,
    hash_file,
)
from .graphql import DownloadOption, GraphQLClient
from .metadata import LocalMediaMetadata, extract_local_metadata
from .models import SelectedMedia, SelectionCriteria, SyncResult
from .progress import ProgressCallback, ProgressEvent
from .selectors import select_from_state
from .state import StateStore
from .sync import SyncEngine


@dataclass(frozen=True, slots=True)
class DownloadSummary:
    attempted: int
    completed: int
    reused: int
    failed: int


@dataclass(frozen=True, slots=True)
class MetadataSummary:
    """Counts from a local metadata backfill (no paths or personal values)."""

    inspected: int
    updated: int
    missing: int
    failed: int


@dataclass(frozen=True, slots=True)
class SyncSummary:
    result: SyncResult
    selected: tuple[SelectedMedia, ...]
    downloads: DownloadSummary


def criteria_for(config: AppConfig) -> SelectionCriteria:
    return SelectionCriteria.from_values(
        page_ids=config.vidigami.page_ids,
        tagged_user_ids=config.vidigami.tagged_user_ids,
        album_ids=config.vidigami.album_ids,
    )


def oauth_client(config: AppConfig) -> OAuthClient:
    """Build an OAuth client from local config without exposing its secret."""

    auth = config.auth
    return OAuthClient(
        OAuthConfig(
            client_id=auth.client_id,
            client_secret=auth.client_secret,
            authorization_endpoint=auth.authorization_endpoint,
            token_endpoint=auth.token_endpoint,
            redirect_uri=auth.redirect_uri,
            token_auth_method=auth.token_auth_method,
        ),
        store=DotenvTokenStore(config.credentials_file),
    )


def graph_client(config: AppConfig, auth: OAuthClient | None = None) -> GraphQLClient:
    auth = auth or oauth_client(config)

    def access_token() -> str:
        try:
            return auth.access_token()
        except ReauthenticationRequired:
            username, password = login_credentials(config.credentials_file)
            if not username or not password:
                raise

            def no_prompt(prompt: str) -> str:
                raise AuthenticationError(
                    "Automatic login needs an interactive step; run `vidigami auth login`"
                )

            return auth.direct_login(
                username=username,
                password=password,
                organization=config.vidigami.organization_identifier,
                input_fn=no_prompt,
            ).access_token

    return GraphQLClient(
        access_token,
        timeout=config.network.request_timeout_seconds,
        retries=config.network.max_retries,
        organization_id=config.vidigami.organization_id or None,
        organization_identifier=config.vidigami.organization_identifier,
        space_id=config.vidigami.space_id or None,
    )


def open_store(config: AppConfig) -> StateStore:
    config.storage.database_path.parent.mkdir(parents=True, exist_ok=True)
    return StateStore(config.storage.database_path)


def run_sync(
    config: AppConfig,
    *,
    dry_run: bool = False,
    api: GraphQLClient | None = None,
    store: StateStore | None = None,
    progress: ProgressCallback | None = None,
) -> SyncSummary:
    """Reconcile configured sources and optionally download selected media."""

    owned_store = store is None
    state = store or open_store(config)
    client = api or graph_client(config)
    try:
        result = SyncEngine(client, state).run(
            criteria_for(config), dry_run=dry_run, progress=progress
        )
        selected = tuple(select_from_state(state, criteria_for(config))) if not dry_run else ()
        downloads = (
            _download_selected(config, client, state, selected, progress=progress)
            if not dry_run
            else DownloadSummary(0, 0, 0, 0)
        )
        return SyncSummary(result=result, selected=selected, downloads=downloads)
    finally:
        if owned_store:
            state.close()


def _download_selected(
    config: AppConfig,
    api: GraphQLClient,
    store: StateStore,
    selected: tuple[SelectedMedia, ...],
    *,
    progress: ProgressCallback | None = None,
) -> DownloadSummary:
    report = progress or (lambda event: None)
    if not selected:
        report(ProgressEvent("Downloading files"))
        return DownloadSummary(0, 0, 0, 0)
    saved = store.download_records()
    pending: list[SelectedMedia] = []
    reused = failed = 0
    report(ProgressEvent("Checking local files", 0, len(selected)))
    # Bounded transactions; unchanged files do not start a write transaction.
    for start in range(0, len(selected), 50):
        with store.connection:
            for index, item in enumerate(selected[start : start + 50], start + 1):
                media_id = item.media.media_id
                record = saved.get(media_id)
                try:
                    updates = _reuse_local_file(config, item, record)
                    if updates is None:
                        pending.append(item)
                    else:
                        if updates:
                            store.update_download(media_id, commit=False, **updates)
                        reused += 1
                except (DownloadError, OSError, ValueError) as exc:
                    failed += 1
                    message = (
                        str(exc) if isinstance(exc, DownloadError)
                        else "Existing file could not be read safely; run verify"
                    )
                    if record is not None:
                        store.update_download(
                            media_id, status="failed", last_error=message, commit=False
                        )
                    else:
                        store.record_download(
                            media_id, status="failed", last_error=message, commit=False
                        )
                report(ProgressEvent("Checking local files", index, len(selected), failed, reused))

    completed = reused
    if not pending:
        return DownloadSummary(len(selected), completed, reused, failed)

    media_ids = [item.media.media_id for item in pending]
    records: dict[str, tuple[Mapping[str, Any], list[DownloadOption]]] = {}
    report(ProgressEvent("Fetching download links", 0, len(pending)))
    for start in range(0, len(pending), 50):
        records.update(api.get_media_downloads(media_ids[start : start + 50]))
        report(
            ProgressEvent(
                "Fetching download links", min(start + 50, len(pending)), len(pending)
            )
        )

    report(ProgressEvent("Downloading files", 0, len(pending)))
    for start in range(0, len(pending), 50):
        writes: list[tuple[str, dict[str, object], LocalMediaMetadata | None]] = []
        for index, item in enumerate(pending[start : start + 50], start + 1):
            media_id = item.media.media_id
            remote_record = records.get(media_id)
            previous = saved.get(media_id)
            option = _choose_download_option(
                remote_record[1] if remote_record else (), config.vidigami.download_quality
            )
            values: dict[str, object] = {"status": "failed", "last_error": "Download failed"}
            metadata = None

            try:
                if option is None:
                    raise DownloadError("No compatible download URL was returned")
                filename = (
                    remote_record[0].get("originalFileName")
                    if remote_record else item.media.filename
                )
                outcome = download_media(
                    DownloadRequest(
                        media_id, option.url, _as_string(filename),
                        headers=_download_headers(api),
                    ),
                    config.storage.archive_directory,
                    timeout=config.network.request_timeout_seconds,
                    before_publish=partial(_record_publication, config, store, option, previous),
                )
                # A missing file can be restored automatically, but a different
                # body must never silently replace an existing checksum baseline.
                if previous is not None and previous["sha256"]:
                    if outcome.sha256 != previous["sha256"]:
                        raise DownloadError("Restored file does not match recorded checksum")
                # Bind the cache to bytes read from disk, not a later stat of
                # potentially modified bytes with the same size as the stream.
                stamp = _checked_file_stamp(outcome.path, outcome.sha256, outcome.byte_count)
                now = datetime.now(UTC).isoformat()
                values = {
                    "quality": option.quality or config.vidigami.download_quality,
                    "requested_quality": config.vidigami.download_quality,
                    "local_path": str(outcome.path),
                    "byte_count": outcome.byte_count,
                    "sha256": outcome.sha256,
                    "status": "complete",
                    "completed_at": (
                        previous["completed_at"]
                        if previous is not None and previous["completed_at"] else now
                    ),
                    "file_mtime_ns": stamp.mtime_ns,
                    "file_ctime_ns": stamp.ctime_ns,
                    "verified_at": now,
                    "last_error": None,
                }
                try:
                    metadata = extract_local_metadata(outcome.path)
                except (OSError, TypeError, ValueError):
                    pass
                completed += 1
            except (DownloadError, OSError, ValueError):
                failed += 1
                if option is None:
                    values["last_error"] = "No compatible download URL was returned"
                elif previous is not None and previous["sha256"]:
                    values["last_error"] = (
                        "Restore failed or differs from recorded checksum; run verify"
                    )
            writes.append((media_id, values, metadata))
            report(ProgressEvent("Downloading files", index, len(pending), failed))
        # Do not hold a SQLite write transaction open across network downloads.
        with store.connection:
            for media_id, values, metadata in writes:
                store.record_download(media_id, commit=False, **values)
                if metadata is not None:
                    store.update_local_metadata(media_id, metadata, commit=False)
    return DownloadSummary(len(selected), completed, reused, failed)


def _reuse_local_file(
    config: AppConfig, item: SelectedMedia, record: Row | None
) -> dict[str, object] | None:
    """None means missing; an empty update means unchanged and needs no write."""
    media_id = item.media.media_id
    name = (
        Path(record["local_path"]).name
        if record is not None and record["local_path"]
        else _archive_name(media_id, item.media.filename)
    )
    path = config.storage.archive_directory / name
    if record is not None and record["sha256"]:
        requested_quality = record["requested_quality"] or record["quality"]
        if requested_quality != config.vidigami.download_quality:
            raise DownloadError(
                "Existing checksum belongs to a different download quality; "
                "use a separate archive and state database"
            )
    try:
        stamp = FileStamp.read(path)
    except FileNotFoundError:
        if path.is_symlink():
            raise DownloadError("Archive path is a broken symlink") from None
        return None
    if record is None or not record["sha256"]:
        raise DownloadError("Existing file has no trusted checksum; preserve it for inspection")
    if (
        record["status"] == "complete"
        and record["local_path"] == str(path)
        and record["byte_count"] == stamp.size
        and record["file_mtime_ns"] == stamp.mtime_ns
        and record["file_ctime_ns"] == stamp.ctime_ns
    ):
        return {}
    # Older rows have no timestamp cache: compare once against their checksum,
    # rather than seeding trust from a potentially changed local file.
    stamp = _checked_file_stamp(path, record["sha256"], record["byte_count"])
    updates: dict[str, object] = {
        "local_path": str(path), "byte_count": stamp.size,
        "file_mtime_ns": stamp.mtime_ns, "file_ctime_ns": stamp.ctime_ns,
        "verified_at": datetime.now(UTC).isoformat(),
        "requested_quality": config.vidigami.download_quality,
        "status": "complete", "last_error": None,
    }
    if not record["completed_at"]:
        # Recovery of a published file whose completion batch never committed.
        updates["completed_at"] = datetime.now(UTC).isoformat()
    return updates


def _checked_file_stamp(path: Path, expected_sha256: str, expected_size: int | None) -> FileStamp:
    """Capture only attributes observed around a successful baseline comparison."""
    before = FileStamp.read(path)
    digest, size = hash_file(path)
    if FileStamp.read(path) != before:
        raise DownloadError("Archive file changed while checking")
    if digest != expected_sha256 or (expected_size is not None and size != expected_size):
        raise DownloadError(
            "File differs from recorded checksum; preserve the file and run verify"
        )
    return before


def _record_publication(
    config: AppConfig, store: StateStore, option: DownloadOption,
    previous: Row | None, outcome: DownloadResult,
) -> None:
    """Durably retain a baseline before its corresponding file is published."""
    if previous is not None and previous["sha256"]:
        if outcome.sha256 != previous["sha256"]:
            raise DownloadError("Restored file does not match recorded checksum")
    store.record_download(
        outcome.media_id, status="pending",
        quality=option.quality or config.vidigami.download_quality,
        requested_quality=config.vidigami.download_quality,
        local_path=str(outcome.path), sha256=outcome.sha256,
        byte_count=outcome.byte_count,
        file_mtime_ns=None, file_ctime_ns=None, verified_at=None,
        last_error=None,
    )


def backfill_local_metadata(store: StateStore) -> MetadataSummary:
    """Fill missing media metadata from existing completed downloads.

    This never contacts Vidigami or downloads anything.  It only examines
    rows whose download status is ``complete`` and is safe to run repeatedly.
    Paths and extraction exceptions are deliberately omitted from the result.
    """

    rows = store.connection.execute(
        "SELECT media_id, local_path FROM downloads WHERE status='complete'"
    ).fetchall()
    inspected = updated = missing = failed = 0
    for row in rows:
        inspected += 1
        path = Path(row["local_path"]) if row["local_path"] else None
        if path is None or not path.is_file():
            missing += 1
            continue
        try:
            metadata = extract_local_metadata(path)
            if any(
                value is not None
                for value in (
                    metadata.mime_type,
                    metadata.width,
                    metadata.height,
                    metadata.captured_at,
                )
            ):
                updated += int(store.update_local_metadata(row["media_id"], metadata))
        except (OSError, TypeError, ValueError):
            failed += 1
    return MetadataSummary(inspected, updated, missing, failed)


def _download_headers(api: GraphQLClient) -> Mapping[str, str]:
    """Get transient media-request headers without persisting or displaying them.

    The fallback keeps the small fake API objects used by callers/tests
    compatible; the production ``GraphQLClient`` always supplies auth and
    organization/space context.
    """

    provider = getattr(api, "request_headers", None)
    if not callable(provider):
        provider = getattr(api, "download_headers", None)
    if not callable(provider):
        return {}
    headers = provider()
    return dict(headers) if isinstance(headers, Mapping) else {}


def _choose_download_option(
    options: tuple[DownloadOption, ...] | list[DownloadOption], quality: str
) -> DownloadOption | None:
    by_quality = {option.quality: option for option in options if option.url}
    if quality in by_quality:
        return by_quality[quality]
    for fallback in ("original", "print", "web"):
        if fallback in by_quality:
            return by_quality[fallback]
    return None


def verify_downloads(store: StateStore) -> tuple[int, int, int]:
    """Compare saved baselines and refresh only verification facts."""

    # Include prior failures that retain a baseline, so an integrity failure
    # cannot disappear from later verification merely because sync flagged it.
    rows = store.connection.execute(
        """SELECT * FROM downloads WHERE status='complete'
           OR (sha256 IS NOT NULL AND local_path IS NOT NULL)"""
    ).fetchall()
    checked = valid = invalid = 0
    for start in range(0, len(rows), 50):
        with store.connection:
            for row in rows[start : start + 50]:
                checked += 1
                try:
                    if not row["local_path"]:
                        raise OSError("No local download path")
                    path = Path(row["local_path"])
                    stamp = FileStamp.read(path)
                    digest, size = hash_file(path)
                    if (
                        FileStamp.read(path) != stamp or digest != row["sha256"]
                        or (row["byte_count"] is not None and size != row["byte_count"])
                    ):
                        raise OSError("Checksum or size mismatch")
                    store.update_download(
                        row["media_id"], commit=False,
                        file_mtime_ns=stamp.mtime_ns, file_ctime_ns=stamp.ctime_ns,
                        verified_at=datetime.now(UTC).isoformat(), byte_count=size,
                        status="complete", last_error=None,
                    )
                    valid += 1
                except (OSError, TypeError, ValueError):
                    store.update_download(
                        row["media_id"], commit=False,
                        status="failed", last_error="Checksum verification failed",
                        file_mtime_ns=None, file_ctime_ns=None,
                    )
                    invalid += 1
    return checked, valid, invalid


def _archive_name(media_id: str, filename: object) -> str:
    # Importing the canonical naming helper here avoids duplicating its hash
    # policy while keeping signed URLs out of the application layer.
    from .downloads import archive_filename

    return archive_filename(media_id, _as_string(filename))


def _as_string(value: object) -> str | None:
    return str(value) if value is not None else None


__all__ = [
    "DownloadSummary",
    "MetadataSummary",
    "SyncSummary",
    "criteria_for",
    "graph_client",
    "oauth_client",
    "open_store",
    "run_sync",
    "backfill_local_metadata",
    "verify_downloads",
]
