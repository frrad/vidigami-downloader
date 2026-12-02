"""Typer command-line implementation for the local Vidigami archive."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer

from . import __version__
from .auth import AuthenticationError, ReauthenticationRequired
from .config import AppConfig, load_config
from .credentials import login_credentials
from .graphql import GraphQLError, GraphQLHTTPError
from .progress import ProgressReporter
from .reporting import rows_from_snapshot, write_csv, write_json
from .service import (
    SyncSummary,
    backfill_local_metadata,
    criteria_for,
    graph_client,
    oauth_client,
    open_store,
    run_sync,
    verify_downloads,
)

app = typer.Typer(help="Privacy-first local Vidigami downloader.", invoke_without_command=True)
auth_app = typer.Typer(help="Manage local authentication.")
app.add_typer(auth_app, name="auth")
ConfigOption = Annotated[Path | None, typer.Option("--config", path_type=Path)]


@app.callback()
def main(
    version: bool = typer.Option(
        False, "--version", help="Show the installed version.", is_eager=True
    ),
) -> None:
    """Run a privacy-first, local Vidigami workflow."""
    if version:
        typer.echo(__version__)
        raise typer.Exit()


@auth_app.command("login")
def auth_login(
    config_path: ConfigOption = None,
    browser: bool = typer.Option(
        False,
        "--browser",
        help="Use the system-browser loopback flow instead of direct HTTP login.",
    ),
) -> None:
    """Read .env/environment credentials or prompt, saving the session in .env."""
    config = _load(config_path)
    try:
        client = oauth_client(config)
        if browser:
            client.login()
        else:
            username, password = login_credentials(config.credentials_file)
            client.direct_login(
                username=username,
                password=password,
                organization=config.vidigami.organization_identifier,
            )
    except (AuthenticationError, OSError) as exc:
        _error(_safe_error(exc, "Authentication failed"))
    typer.echo("Authentication succeeded; the session is stored in .env.")


@auth_app.command("status")
def auth_status(config_path: ConfigOption = None) -> None:
    """Show whether a local OAuth session is present, without printing secrets."""
    config = _load(config_path)
    try:
        tokens = oauth_client(config).status()
    except AuthenticationError as exc:
        _error(_safe_error(exc, "Could not read authentication status"))
    typer.echo(json.dumps({"authenticated": tokens is not None}, sort_keys=True))


@auth_app.command("logout")
def auth_logout(config_path: ConfigOption = None) -> None:
    """Remove the locally stored OAuth session from .env."""
    config = _load(config_path)
    try:
        oauth_client(config).logout()
    except AuthenticationError as exc:
        _error(_safe_error(exc, "Could not remove authentication"))
    typer.echo("Local authentication removed.")


@app.command()
def relationships(config_path: ConfigOption = None) -> None:
    """List accessible relationship IDs, never relationship names or emails."""
    config = _load(config_path)
    try:
        viewer = graph_client(config).get_viewer(config.vidigami.space_id)
    except Exception as exc:
        _error(_safe_error(exc, "Could not enumerate Vidigami relationships"))
    identifiers = sorted(
        identifier
        for value in viewer.relationships
        if (identifier := _relationship_id(value)) is not None
    )
    typer.echo(
        json.dumps({"viewer_id": viewer.id, "relationship_ids": identifiers}, sort_keys=True)
    )


@app.command()
def pages(config_path: ConfigOption = None) -> None:
    """List accessible page IDs and names."""
    config = _load(config_path)
    try:
        page_results = graph_client(config).get_pages(config.vidigami.space_id or None)
    except Exception as exc:
        _error(_safe_error(exc, "Could not enumerate Vidigami pages"))
    typer.echo(
        json.dumps(
            {
                "pages": [
                    {"id": page.id, "name": page.name}
                    for page in page_results
                ]
            },
            sort_keys=True,
        )
    )


@app.command()
def doctor(config_path: ConfigOption = None) -> None:
    """Check local configuration and dependencies without contacting Vidigami."""
    config = _load(config_path)
    problems: list[str] = []
    organization_is_example = (
        not config.vidigami.organization_id
        or config.vidigami.organization_id.startswith("org|example")
    )
    if organization_is_example and not config.vidigami.organization_identifier:
        problems.append(
            "set vidigami.organization_id or organization_identifier in ignored config.toml"
        )
    if not config.vidigami.space_id or config.vidigami.space_id.startswith("space|example"):
        problems.append("set vidigami.space_id in ignored config.toml")
    if not (
        config.vidigami.page_ids
        or config.vidigami.album_ids
        or config.vidigami.tagged_user_ids
    ):
        problems.append(
            "configure at least one page_ids, album_ids, or tagged_user_ids selector"
        )
    if config.auth.token_auth_method == "client_secret_basic" and not config.auth.client_secret:
        problems.append("set auth.client_secret in ignored config.toml")
    try:
        import dotenv  # noqa: F401
    except ImportError:
        problems.append("install project dependencies (python-dotenv is missing)")
    if problems:
        typer.echo(json.dumps({"ok": False, "problems": problems}, sort_keys=True))
        raise typer.Exit(1)
    typer.echo(json.dumps({"ok": True}, sort_keys=True))


@app.command()
def sync(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Enumerate without downloading.")
    ] = False,
    config_path: ConfigOption = None,
) -> None:
    """Reconcile membership IDs and download selected media when not dry-running."""
    config = _load(config_path)
    try:
        with ProgressReporter() as progress:
            summary = run_sync(config, dry_run=dry_run, progress=progress)
    except Exception as exc:
        _error(_safe_error(exc, "Sync failed"))
    payload = _sync_payload(summary)
    typer.echo(json.dumps(payload, sort_keys=True))
    if not dry_run and summary.downloads.failed:
        raise typer.Exit(1)


def _sync_payload(summary: SyncSummary) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "run_id": summary.result.run_id,
        "dry_run": summary.result.dry_run,
        "page_media_count": summary.result.page_media_count,
        "tagged_media_count": summary.result.tagged_media_count,
        "candidate_count": summary.result.candidate_count,
        "hydrated_count": summary.result.hydrated_count,
        "selected_count": summary.result.selected_count,
    }
    if summary.result.album_media_count:
        payload["album_media_count"] = summary.result.album_media_count
    if not summary.result.dry_run:
        payload["downloads"] = {
            "attempted": summary.downloads.attempted,
            "completed": summary.downloads.completed,
            "reused": summary.downloads.reused,
            "failed": summary.downloads.failed,
        }
    return payload


@app.command()
def status(config_path: ConfigOption = None) -> None:
    """Show local sync and download counts without media names or paths."""
    config = _load(config_path)
    store = open_store(config)
    try:
        media = _count(store.connection, "SELECT COUNT(*) FROM media")
        containers = _count(
            store.connection, "SELECT COUNT(*) FROM media_containers WHERE removed_at IS NULL"
        )
        tags = _count(store.connection, "SELECT COUNT(*) FROM media_tags WHERE removed_at IS NULL")
        downloads = _count(
            store.connection, "SELECT COUNT(*) FROM downloads WHERE status='complete'"
        )
        last_run = store.connection.execute(
            "SELECT status FROM sync_runs ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
    finally:
        store.close()
    typer.echo(
        json.dumps(
            {
                "media_count": media,
                "active_container_memberships": containers,
                "active_tag_memberships": tags,
                "completed_downloads": downloads,
                "last_sync_status": last_run[0] if last_run else None,
            },
            sort_keys=True,
        )
    )


@app.command()
def report(
    config_path: ConfigOption = None,
    format: Annotated[str, typer.Option("--format", help="json, csv, or both.")] = "json",
    output: Annotated[Path | None, typer.Option("--output", path_type=Path)] = None,
) -> None:
    """Write a derived report containing canonical page/container/tag IDs."""
    if format not in {"json", "csv", "both"}:
        _error("format must be json, csv, or both")
    config = _load(config_path)
    row_count, written = _write_reports(config, format, output)
    typer.echo(json.dumps({"row_count": row_count, "files": written}, sort_keys=True))


def _write_reports(
    config: AppConfig, format: str, output: Path | None = None
) -> tuple[int, list[str]]:
    store = open_store(config)
    try:
        rows = rows_from_snapshot(store.snapshot(), criteria_for(config))
    finally:
        store.close()
    destination = output or config.storage.reports_directory / (
        f"media.{format if format != 'both' else 'json'}"
    )
    written: list[str] = []
    if format in {"json", "both"}:
        target = destination if format == "json" else destination.with_suffix(".json")
        written.append(str(write_json(target, rows)))
    if format in {"csv", "both"}:
        target = destination if format == "csv" else destination.with_suffix(".csv")
        written.append(str(write_csv(target, rows)))
    return len(rows), written


@app.command()
def cron(config_path: ConfigOption = None) -> None:
    """Run sync and reports unattended, printing only when there is news.

    Everything detailed goes to the log file in storage.logs_directory. Output
    appears (so cron sends mail) only for new files, failures, or a skipped run.
    """
    # Archive, database, reports, and log are private: match the old script's umask.
    os.umask(0o077)
    # Resolve relative [storage] paths against the config, not cron's cwd. Use
    # absolute() rather than resolve() so a symlinked config keeps the same
    # folder (and .env) that the other commands use.
    config_path = (config_path or Path("config.toml")).absolute()
    if not config_path.is_file():
        _error(f"Vidigami cron: config file not found: {config_path}")
    try:
        os.chdir(config_path.parent)
    except OSError:
        _error(f"Vidigami cron: cannot enter config folder: {config_path.parent}")
    config = _load(config_path)
    try:
        message, exit_code = _scheduled_run(config)
    except Exception as exc:
        # Never let a traceback (which may chain private exception text) reach mail.
        error = _safe_error(exc, f"Could not run scheduled sync ({type(exc).__name__})")
        message, exit_code = f"Vidigami: scheduled sync FAILED: {error}", 1
    if message:
        typer.echo(message)
    raise typer.Exit(exit_code)


CRON_LOG_NAME = "cron-sync.log"
CRON_FAILURE_TAIL_LINES = 25


def _scheduled_run(config: AppConfig) -> tuple[str | None, int]:
    log_path = (config.storage.logs_directory / CRON_LOG_NAME).absolute()
    lock_path = (config.storage.database_path.parent / "sync.lock").absolute()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()

    with lock_path.open("a") as lock_file, log_path.open("a", encoding="utf-8") as log:
        log_lock = threading.Lock()

        def write(line: str) -> None:
            with log_lock:
                try:
                    log.write(line + "\n")
                    log.flush()
                except OSError:
                    pass  # A full or broken log must not crash the sync itself.

        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            write(f"Vidigami scheduled sync skipped: {_now()} (another sync holds the lock)")
            return (
                f"Vidigami: scheduled sync skipped because another sync is still running.\n"
                f"Lock: {lock_path}",
                0,
            )

        write(f"Vidigami scheduled sync started: {_now()}")
        summary: SyncSummary | None = None
        try:
            with ProgressReporter(write=write) as progress:
                summary = run_sync(config, dry_run=False, progress=progress)
            write(json.dumps(_sync_payload(summary), sort_keys=True))
            row_count, written = _write_reports(config, "both")
            write(json.dumps({"row_count": row_count, "files": written}, sort_keys=True))
        except Exception as exc:
            stage = "Sync" if summary is None else "Report writing"
            error = _safe_error(exc, f"{stage} failed ({type(exc).__name__})")
            write(f"Vidigami scheduled sync failed: {_now()} {error}")
            message = f"Vidigami: scheduled sync FAILED: {error}"
            if summary is not None:
                new = summary.downloads.completed - summary.downloads.reused
                message += (
                    f"\n(The sync itself finished: {new} new files downloaded, "
                    f"{summary.downloads.failed} failed.)"
                )
            try:
                tail = _tail(log_path, CRON_FAILURE_TAIL_LINES)
            except Exception:
                tail = "(log unreadable)"
            return f"{message}\n\nLast log lines ({log_path}):\n{tail}", 1

        downloads = summary.downloads
        failed = downloads.failed
        exit_code = 1 if failed else 0
        write(f"Vidigami scheduled sync finished: {_now()} exit={exit_code}")

    new = downloads.completed - downloads.reused
    if not new and not failed:
        return None, 0
    elapsed = int(time.monotonic() - started)
    noun = "file" if new == 1 else "files"
    lines = [f"Vidigami: {new} new {noun} downloaded"]
    if failed:
        lines[0] += f", {failed} FAILED"
    lines.append(
        f"Archive total: {downloads.completed} · failed: {failed} · took {elapsed}s"
    )
    lines.append(f"Log: {log_path}")
    return "\n".join(lines), exit_code


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _tail(path: Path, count: int) -> str:
    with path.open(encoding="utf-8", errors="replace") as handle:
        return "".join(deque(handle, maxlen=count)).rstrip("\n")


@app.command()
def verify(config_path: ConfigOption = None) -> None:
    """Verify downloaded files against their recorded SHA-256 checksums."""
    config = _load(config_path)
    store = open_store(config)
    try:
        checked, valid, invalid = verify_downloads(store)
    finally:
        store.close()
    typer.echo(json.dumps({"checked": checked, "valid": valid, "invalid": invalid}, sort_keys=True))
    if invalid:
        raise typer.Exit(1)


@app.command("metadata")
def metadata(config_path: ConfigOption = None) -> None:
    """Backfill technical metadata from completed local originals only."""
    config = _load(config_path)
    store = open_store(config)
    try:
        summary = backfill_local_metadata(store)
    finally:
        store.close()
    typer.echo(
        json.dumps(
            {
                "inspected": summary.inspected,
                "updated": summary.updated,
                "missing": summary.missing,
                "failed": summary.failed,
            },
            sort_keys=True,
        )
    )
    if summary.failed:
        raise typer.Exit(1)


def _load(path: Path | None) -> AppConfig:
    try:
        return load_config(path)
    except (OSError, ValueError, TypeError) as exc:
        _error(_safe_error(exc, "Could not load configuration"))


def _count(connection: sqlite3.Connection, query: str) -> int:
    row = connection.execute(query).fetchone()
    return int(row[0]) if row else 0


def _relationship_id(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    node = value.get("node")
    if isinstance(node, dict) and node.get("id"):
        return str(node["id"])
    return str(value["id"]) if value.get("id") else None


def _safe_error(exc: Exception, fallback: str) -> str:
    if isinstance(
        exc, (AuthenticationError, ReauthenticationRequired, GraphQLHTTPError, GraphQLError)
    ):
        return str(exc)
    return fallback


def _error(message: str) -> NoReturn:
    typer.echo(message, err=True)
    raise typer.Exit(1)


__all__ = ["app"]
