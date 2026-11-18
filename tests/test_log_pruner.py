import gzip
import os
from datetime import datetime, timedelta
from pathlib import Path
import zipfile
import pytest

from src.tracking.log_pruner import (
    LogPruner,
    format_bytes,
    parse_log_timestamp,
    prune_all_logs,
    start_pruner_daemon,
    stop_pruner_daemon,
)


def test_parse_log_timestamp_formats(tmp_path):
    # 1. auto-<ticker>-YYYYMMDDHHMMSS.log
    f1 = tmp_path / "auto-AAPL-20261026150234.log"
    f1.write_text("log content")
    dt1 = parse_log_timestamp(f1)
    assert dt1.year == 2026 and dt1.month == 10 and dt1.day == 26
    assert dt1.hour == 15 and dt1.minute == 2 and dt1.second == 34

    # 2. job_YYYYMMDD_HHMMSS_<ticker>.log
    f2 = tmp_path / "job_20261025_161845_AEE.log"
    f2.write_text("job log")
    dt2 = parse_log_timestamp(f2)
    assert dt2.year == 2026 and dt2.month == 10 and dt2.day == 25

    # 3. touch-<ticker>-YYYYMMDDHHMMSS.log
    f3 = tmp_path / "touch-QQQ-20261102120000.log"
    f3.write_text("touch log")
    dt3 = parse_log_timestamp(f3)
    assert dt3.year == 2026 and dt3.month == 11 and dt3.day == 2

    # 4. Fallback to mtime for non-timestamped file
    f4 = tmp_path / "plain_service.log"
    f4.write_text("plain log")
    dt4 = parse_log_timestamp(f4)
    assert isinstance(dt4, datetime)


def test_scan_partitions_by_retention_days(tmp_path):
    data_logs = tmp_path / "data" / "logs"
    root_logs = tmp_path / "logs"
    dest_dir = tmp_path / "archive"
    data_logs.mkdir(parents=True)
    root_logs.mkdir(parents=True)

    now = datetime.now()
    # 5 days ago (should be KEPT)
    d_recent = (now - timedelta(days=5)).strftime("%Y%m%d%H%M%S")
    f_recent = data_logs / f"auto-AAPL-{d_recent}.log"
    f_recent.write_text("recent log")

    # 15 days ago (should be PRUNED)
    d_old = (now - timedelta(days=15)).strftime("%Y%m%d%H%M%S")
    f_old = data_logs / f"auto-MSFT-{d_old}.log"
    f_old.write_text("old log")

    # Large active root log (should be flagged for ROTATION)
    f_backend = root_logs / "backend.log"
    # write 2 MB
    f_backend.write_bytes(b"A" * (2 * 1024 * 1024))

    pruner = LogPruner(
        data_logs_dir=data_logs,
        root_logs_dir=root_logs,
        dest_dir=dest_dir,
        retention_days=10,
        action="archive",
        max_root_log_mb=1.0,  # 1 MB threshold so 2MB triggers rotation
        dry_run=True,
    )

    manifest = pruner.scan()
    keep_names = [p.name for p, _, _ in manifest.data_logs_keep]
    prune_names = [p.name for p, _, _ in manifest.data_logs_prune]
    rotate_names = [p.name for p, _ in manifest.root_logs_rotate]

    assert f_recent.name in keep_names
    assert f_old.name in prune_names
    assert f_backend.name in rotate_names


def test_dry_run_leaves_files_untouched(tmp_path):
    data_logs = tmp_path / "data" / "logs"
    data_logs.mkdir(parents=True)
    dest_dir = tmp_path / "archive"

    d_old = (datetime.now() - timedelta(days=20)).strftime("%Y%m%d%H%M%S")
    f_old = data_logs / f"auto-OLD-{d_old}.log"
    f_old.write_text("old content")

    pruner = LogPruner(
        data_logs_dir=data_logs,
        dest_dir=dest_dir,
        retention_days=10,
        action="archive",
        dry_run=True,
    )

    res = pruner.execute()
    assert res["status"] == "dry_run"
    assert f_old.exists(), "Dry-run must not delete source files"
    assert not dest_dir.exists(), "Dry-run must not create archive directory"


def test_execute_archive_mode(tmp_path):
    data_logs = tmp_path / "data" / "logs"
    root_logs = tmp_path / "logs"
    dest_dir = tmp_path / "archive"
    data_logs.mkdir(parents=True)
    root_logs.mkdir(parents=True)

    now = datetime.now()
    # Recent log (keep)
    d_recent = (now - timedelta(days=2)).strftime("%Y%m%d%H%M%S")
    f_recent = data_logs / f"auto-AAPL-{d_recent}.log"
    f_recent.write_text("recent data")

    # Old log 1 (archive)
    d_old1 = (now - timedelta(days=12)).strftime("%Y%m%d%H%M%S")
    f_old1 = data_logs / f"auto-NVDA-{d_old1}.log"
    f_old1.write_text("old data 1")

    # Old log 2 (archive)
    d_old2 = (now - timedelta(days=15)).strftime("%Y%m%d%H%M%S")
    f_old2 = data_logs / f"auto-AMD-{d_old2}.log"
    f_old2.write_text("old data 2")

    # Active root log to rotate
    f_backend = root_logs / "backend.log"
    f_backend.write_text("\n".join(f"line {i}" for i in range(10000)))

    pruner = LogPruner(
        data_logs_dir=data_logs,
        root_logs_dir=root_logs,
        dest_dir=dest_dir,
        retention_days=10,
        action="archive",
        max_root_log_mb=0.05,  # small threshold to trigger rotation
        keep_tail_lines=200,
        dry_run=False,
    )

    res = pruner.execute()
    assert res["status"] == "success"
    assert res["pruned_files"] == 2

    # Verify recent file is kept
    assert f_recent.exists()
    assert f_recent.read_text() == "recent data"

    # Verify old files are removed from source
    assert not f_old1.exists()
    assert not f_old2.exists()

    # Verify zip archives were created and contain the archived files
    zip_files = list(dest_dir.glob("*.zip"))
    assert len(zip_files) >= 1
    all_archived_names = set()
    for z_path in zip_files:
        with zipfile.ZipFile(z_path, "r") as zf:
            all_archived_names.update(zf.namelist())
            assert zf.testzip() is None
    assert f_old1.name in all_archived_names
    assert f_old2.name in all_archived_names

    # Verify root log was rotated and tail preserved
    assert f_backend.exists()
    lines = f_backend.read_text().splitlines()
    assert len(lines) == 200
    assert lines[-1] == "line 9999"

    # Verify root log .gz was saved
    gz_files = list(dest_dir.glob("*.log.gz"))
    assert len(gz_files) == 1
    with gzip.open(gz_files[0], "rt") as f_gz:
        gz_content = f_gz.read()
        assert "line 0" in gz_content


def test_execute_delete_mode(tmp_path):
    data_logs = tmp_path / "data" / "logs"
    dest_dir = tmp_path / "archive"
    data_logs.mkdir(parents=True)

    now = datetime.now()
    d_recent = (now - timedelta(days=3)).strftime("%Y%m%d%H%M%S")
    f_recent = data_logs / f"auto-RECENT-{d_recent}.log"
    f_recent.write_text("keep me")

    d_old = (now - timedelta(days=25)).strftime("%Y%m%d%H%M%S")
    f_old = data_logs / f"auto-OLD-{d_old}.log"
    f_old.write_text("delete me")

    pruner = LogPruner(
        data_logs_dir=data_logs,
        dest_dir=dest_dir,
        retention_days=10,
        action="delete",
        dry_run=False,
    )

    res = pruner.execute()
    assert res["status"] == "success"
    assert f_recent.exists(), "Recent file must be kept"
    assert not f_old.exists(), "Old file must be deleted"
    # No archive zip should be created in delete mode
    assert not dest_dir.exists() or len(list(dest_dir.glob("*.zip"))) == 0


def test_daemon_lifecycle():
    thread = start_pruner_daemon(interval_hours=24, retention_days=10, action="archive", initial_delay_secs=10.0)
    assert thread.is_alive()
    # Calling start again returns same thread
    t2 = start_pruner_daemon()
    assert t2 is thread
    stop_pruner_daemon()
    assert not thread.is_alive()


def test_retention_and_tail_clamping(tmp_path):
    pruner = LogPruner(
        data_logs_dir=tmp_path,
        retention_days=-5,
        keep_tail_lines=10,
    )
    assert pruner.retention_days == 1
    assert pruner.keep_tail_lines == 100


def test_locked_file_handling(tmp_path, monkeypatch):
    data_logs = tmp_path / "data" / "logs"
    dest_dir = tmp_path / "archive"
    data_logs.mkdir(parents=True)

    d_old = (datetime.now() - timedelta(days=20)).strftime("%Y%m%d%H%M%S")
    f_old = data_logs / f"auto-LOCKED-{d_old}.log"
    f_old.write_text("locked content")

    # Simulate unlink raising PermissionError
    orig_unlink = Path.unlink

    def mock_unlink(self, *args, **kwargs):
        if self.name == f_old.name:
            raise PermissionError("[WinError 32] The process cannot access the file because it is being used")
        return orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", mock_unlink)

    pruner = LogPruner(
        data_logs_dir=data_logs,
        dest_dir=dest_dir,
        retention_days=10,
        action="delete",
        dry_run=False,
    )

    res = pruner.execute()
    assert res["status"] == "success"
    assert len(res["errors"]) == 1
    assert "Could not delete" in res["errors"][0]
    assert f_old.exists()  # Source file still exists safely
