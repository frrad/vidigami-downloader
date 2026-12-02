from __future__ import annotations

import fcntl
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from vidigami_downloader import cli_impl
from vidigami_downloader.cli import app
from vidigami_downloader.graphql import GraphQLHTTPError
from vidigami_downloader.models import SyncResult
from vidigami_downloader.progress import ProgressEvent
from vidigami_downloader.service import DownloadSummary, SyncSummary

runner = CliRunner()


def _config(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(
        f'''
[vidigami]
organization_id = "org|synthetic"
space_id = "space|synthetic"
page_ids = ["page|synthetic"]

[storage]
database_path = "{tmp_path / "state" / "vidigami.sqlite3"}"
archive_directory = "{tmp_path / "archive"}"
reports_directory = "{tmp_path / "reports"}"
logs_directory = "{tmp_path / "logs"}"
''',
        encoding="utf-8",
    )
    return path


def _summary(downloads: DownloadSummary) -> SyncSummary:
    return SyncSummary(
        result=SyncResult("synthetic-run", downloads.attempted, 0, downloads.attempted, 0, 0),
        selected=(),
        downloads=downloads,
    )


def _fake_sync(monkeypatch: Any, downloads: DownloadSummary) -> None:
    def fake_run_sync(config: Any, *, dry_run: bool = False, progress: Any = None) -> SyncSummary:
        assert not dry_run
        progress(ProgressEvent("Downloading files", downloads.attempted, downloads.attempted))
        return _summary(downloads)

    monkeypatch.setattr(cli_impl, "run_sync", fake_run_sync)


def _log(tmp_path: Path) -> str:
    return (tmp_path / "logs" / "cron-sync.log").read_text(encoding="utf-8")


def test_nothing_new_prints_nothing_but_logs_details(monkeypatch: Any, tmp_path: Path) -> None:
    _fake_sync(monkeypatch, DownloadSummary(10, 10, 10, 0))

    result = runner.invoke(app, ["cron", "--config", str(_config(tmp_path))])

    assert result.exit_code == 0
    assert result.output == ""
    log = _log(tmp_path)
    assert "Vidigami scheduled sync started" in log
    assert "Downloading files 10/10" in log
    assert '"reused": 10' in log
    assert '"row_count": 0' in log
    assert "finished" in log and "exit=0" in log
    assert (tmp_path / "reports" / "media.csv").exists()


def test_new_files_print_short_summary(monkeypatch: Any, tmp_path: Path) -> None:
    _fake_sync(monkeypatch, DownloadSummary(5537, 5537, 5516, 0))

    result = runner.invoke(app, ["cron", "--config", str(_config(tmp_path))])

    assert result.exit_code == 0
    lines = result.output.splitlines()
    assert lines[0] == "Vidigami: 21 new files downloaded"
    assert lines[1].startswith("Archive total: 5537 · failed: 0 · took ")
    assert lines[2] == f"Log: {tmp_path / 'logs' / 'cron-sync.log'}"
    assert "Downloading files" not in result.output


def test_download_failures_are_reported_and_exit_nonzero(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _fake_sync(monkeypatch, DownloadSummary(3, 2, 2, 1))

    result = runner.invoke(app, ["cron", "--config", str(_config(tmp_path))])

    assert result.exit_code == 1
    assert result.output.startswith("Vidigami: 0 new files downloaded, 1 FAILED")
    assert "exit=1" in _log(tmp_path)


def test_sync_error_prints_safe_error_and_log_tail(monkeypatch: Any, tmp_path: Path) -> None:
    def failing_sync(config: Any, *, dry_run: bool = False, progress: Any = None) -> SyncSummary:
        progress(ProgressEvent("Discovering pages", 0, 8))
        raise GraphQLHTTPError("Vidigami returned HTTP 503")

    monkeypatch.setattr(cli_impl, "run_sync", failing_sync)

    result = runner.invoke(app, ["cron", "--config", str(_config(tmp_path))])

    assert result.exit_code == 1
    assert result.output.startswith("Vidigami: scheduled sync FAILED: Vidigami returned HTTP 503")
    assert "Discovering pages 0/8" in result.output
    assert "Vidigami scheduled sync failed" in _log(tmp_path)


def test_unexpected_error_does_not_leak_exception_text(
    monkeypatch: Any, tmp_path: Path
) -> None:
    def failing_sync(config: Any, *, dry_run: bool = False, progress: Any = None) -> SyncSummary:
        raise ValueError("https://signed.example/private-token")

    monkeypatch.setattr(cli_impl, "run_sync", failing_sync)

    result = runner.invoke(app, ["cron", "--config", str(_config(tmp_path))])

    assert result.exit_code == 1
    assert "Sync failed (ValueError)" in result.output
    assert "private-token" not in result.output
    assert "private-token" not in _log(tmp_path)


def test_held_lock_skips_run(monkeypatch: Any, tmp_path: Path) -> None:
    def unexpected_sync(*args: Any, **kwargs: Any) -> SyncSummary:
        raise AssertionError("sync must not run while the lock is held")

    monkeypatch.setattr(cli_impl, "run_sync", unexpected_sync)
    config_path = _config(tmp_path)
    lock_path = tmp_path / "state" / "sync.lock"
    lock_path.parent.mkdir(parents=True)
    with lock_path.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = runner.invoke(app, ["cron", "--config", str(config_path)])

    assert result.exit_code == 0
    assert "skipped because another sync is still running" in result.output
    assert "skipped" in _log(tmp_path)
