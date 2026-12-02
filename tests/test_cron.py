from __future__ import annotations

import fcntl
import os
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from vidigami_downloader import cli_impl
from vidigami_downloader.cli import app
from vidigami_downloader.graphql import GraphQLHTTPError
from vidigami_downloader.models import SyncResult
from vidigami_downloader.progress import ProgressEvent
from vidigami_downloader.service import DownloadSummary, SyncSummary

runner = CliRunner()


@pytest.fixture(autouse=True)
def _restore_process_state() -> Iterator[None]:
    """`vidigami cron` changes cwd and umask in-process; undo that per test."""
    cwd = os.getcwd()
    umask = os.umask(0o022)
    os.umask(umask)
    yield
    os.chdir(cwd)
    os.umask(umask)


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


def test_created_files_are_private(monkeypatch: Any, tmp_path: Path) -> None:
    _fake_sync(monkeypatch, DownloadSummary(1, 1, 1, 0))
    previous = os.umask(0o022)
    try:
        result = runner.invoke(app, ["cron", "--config", str(_config(tmp_path))])
    finally:
        os.umask(previous)

    assert result.exit_code == 0
    for path in (
        tmp_path / "logs" / "cron-sync.log",
        tmp_path / "state" / "sync.lock",
        tmp_path / "reports" / "media.json",
    ):
        assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0, path


def test_relative_storage_paths_resolve_against_config(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _fake_sync(monkeypatch, DownloadSummary(1, 1, 1, 0))
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "config.toml").write_text(
        """
[vidigami]
organization_id = "org|synthetic"
space_id = "space|synthetic"

[storage]
database_path = "state/vidigami.sqlite3"
reports_directory = "reports"
logs_directory = "logs"
""",
        encoding="utf-8",
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    result = runner.invoke(app, ["cron", "--config", "../checkout/config.toml"])

    assert result.exit_code == 0
    assert (checkout / "logs" / "cron-sync.log").exists()
    assert not any(elsewhere.iterdir())


def test_failure_in_error_handling_stays_safe(monkeypatch: Any, tmp_path: Path) -> None:
    def failing_sync(config: Any, *, dry_run: bool = False, progress: Any = None) -> SyncSummary:
        raise ValueError("https://signed.example/private-token")

    def broken_tail(path: Path, count: int) -> str:
        raise RuntimeError("secondary failure")

    monkeypatch.setattr(cli_impl, "run_sync", failing_sync)
    monkeypatch.setattr(cli_impl, "_tail", broken_tail)

    result = runner.invoke(app, ["cron", "--config", str(_config(tmp_path))])

    assert result.exit_code == 1
    assert "scheduled sync FAILED: Sync failed (ValueError)" in result.output
    assert "(log unreadable)" in result.output
    assert "private-token" not in result.output
    assert "Traceback" not in result.output


def test_unwritable_log_location_reports_safely(monkeypatch: Any, tmp_path: Path) -> None:
    _fake_sync(monkeypatch, DownloadSummary(1, 1, 1, 0))
    config_path = _config(tmp_path)
    (tmp_path / "logs").write_text("not a directory", encoding="utf-8")

    result = runner.invoke(app, ["cron", "--config", str(config_path)])

    assert result.exit_code == 1
    assert result.output.startswith("Vidigami: scheduled sync FAILED: Could not run scheduled sync")


def test_report_failure_keeps_sync_result(monkeypatch: Any, tmp_path: Path) -> None:
    _fake_sync(monkeypatch, DownloadSummary(5, 5, 3, 0))

    def broken_reports(*args: Any, **kwargs: Any) -> tuple[int, list[str]]:
        raise OSError("disk full")

    monkeypatch.setattr(cli_impl, "_write_reports", broken_reports)

    result = runner.invoke(app, ["cron", "--config", str(_config(tmp_path))])

    assert result.exit_code == 1
    assert "Report writing failed (OSError)" in result.output
    assert "2 new files downloaded, 0 failed" in result.output


def test_missing_config_fails_cleanly(tmp_path: Path) -> None:
    for config in (tmp_path / "missing-dir" / "config.toml", tmp_path / "missing.toml"):
        result = runner.invoke(app, ["cron", "--config", str(config)])

        assert result.exit_code == 1
        assert "config file not found" in result.output
        assert "Traceback" not in result.output
    assert list(tmp_path.iterdir()) == []


def test_symlinked_config_keeps_its_own_folder(monkeypatch: Any, tmp_path: Path) -> None:
    _fake_sync(monkeypatch, DownloadSummary(1, 1, 1, 0))
    real = tmp_path / "dotfiles" / "vidigami.toml"
    real.parent.mkdir()
    real.write_text(
        """
[vidigami]
organization_id = "org|synthetic"
space_id = "space|synthetic"

[storage]
logs_directory = "logs"
database_path = "state/vidigami.sqlite3"
reports_directory = "reports"
""",
        encoding="utf-8",
    )
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "config.toml").symlink_to(real)

    result = runner.invoke(app, ["cron", "--config", str(checkout / "config.toml")])

    assert result.exit_code == 0
    assert (checkout / "logs" / "cron-sync.log").exists()
    assert sorted(path.name for path in real.parent.iterdir()) == ["vidigami.toml"]
