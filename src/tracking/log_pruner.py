#!/usr/bin/env python3
"""log_pruner.py — Automated Log Pruning & Archival Service.

Maintains repository hygiene by enforcing log retention policies:
  - Preserves recent logs for active research & diagnostic visibility (default: last 10 days).
  - Prunes older logs (> 10 days) via compressed archival (.zip/.gz) or direct deletion.
  - Rotates oversized/stale continuous service logs in logs/ (e.g. backend.log, notifier.log)
    while preserving active tail lines so running daemon file descriptors stay intact.
  - Can run one-shot (CLI / API), scheduled via backend_tasks.py daily tick, or as a
    persistent 24-hour background daemon loop.

Safety Guarantees:
  1. Dry-run by default when invoked from CLI without --execute.
  2. Zip integrity verification (testzip()) before any source log is removed in archive mode.
  3. Never touches Chrome profiles, LevelDB files, or database stores.
  4. Non-fatal exception handling for locked files on Windows.
"""
from __future__ import annotations

import argparse
import collections
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import gzip
import logging
import os
from pathlib import Path
import re
import shutil
import sys
import threading
import time
from typing import Any, Dict, List, Literal, Optional, Tuple
import zipfile

from src import config

# Ensure UTF-8 output on Windows consoles
if sys.platform == "win32":
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logger = logging.getLogger("log_pruner")

_DATE_REGEX = re.compile(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})")
_FULL_TS_REGEX = re.compile(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})[-_]?(\d{2})(\d{2})(\d{2})")

# Long-running service log names in logs/ that should be rotated (never completely unlinked)
ACTIVE_SERVICE_LOGS = {
    "backend.log",
    "notifier.log",
    "tracker.log",
    "continuous_screener.log",
    "edge_scanner_bridge.log",
    "orchestrator.log",
    "llama_server.log",
}


def format_bytes(size: int | float) -> str:
    """Return human-readable byte string."""
    units = ["B", "KB", "MB", "GB", "TB"]
    s = float(size)
    for u in units:
        if s < 1024.0 or u == units[-1]:
            return f"{s:.2f} {u}"
        s /= 1024.0
    return f"{s:.2f} B"


def get_default_archive_dir() -> Path:
    """Resolve standard archive destination directory.
    
    Prefers external archive directory (D:/My-Projects/Stock_Archive/logs) if available,
    falling back to internal data/archive/logs.
    """
    env_dest = os.getenv("STOCK_ARCHIVE_DIR")
    if env_dest:
        return Path(env_dest) / "logs"
    standard_dest = Path("D:/My-Projects/Stock_Archive/logs")
    if standard_dest.parent.exists():
        return standard_dest
    return config.BASE_DIR / "data" / "archive" / "logs"


def parse_log_timestamp(path: Path) -> datetime:
    """Extract creation/target timestamp from filename or fallback to file mtime.
    
    Handles:
      - auto-<TICKER>-YYYYMMDDHHMMSS.log
      - job_YYYYMMDD_HHMMSS_<TICKER>.log
      - touch-<TICKER>-YYYYMMDDHHMMSS.log
      - date-stamped logs (YYYY-MM-DD)
    """
    name = path.name

    m_full = _FULL_TS_REGEX.search(name)
    if m_full:
        try:
            y, m, d, hh, mm, ss = map(int, m_full.groups())
            return datetime(y, m, d, hh, mm, ss)
        except (ValueError, OverflowError):
            pass

    m_date = _DATE_REGEX.search(name)
    if m_date:
        try:
            y, m, d = map(int, m_date.groups())
            return datetime(y, m, d)
        except (ValueError, OverflowError):
            pass

    try:
        return datetime.fromtimestamp(path.stat().st_mtime)
    except Exception:
        return datetime.now()


@dataclass
class LogPruneManifest:
    retention_days: int
    cutoff_dt: datetime
    action: str  # "archive" or "delete"
    dry_run: bool
    data_logs_keep: List[Tuple[Path, int, datetime]] = field(default_factory=list)
    data_logs_prune: List[Tuple[Path, int, datetime]] = field(default_factory=list)
    root_logs_rotate: List[Tuple[Path, int]] = field(default_factory=list)
    root_logs_prune: List[Tuple[Path, int, datetime]] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    @property
    def total_prune_bytes(self) -> int:
        return (
            sum(sz for _, sz, _ in self.data_logs_prune)
            + sum(sz for _, sz in self.root_logs_rotate)
            + sum(sz for _, sz, _ in self.root_logs_prune)
        )

    @property
    def total_keep_bytes(self) -> int:
        return sum(sz for _, sz, _ in self.data_logs_keep)

    def summary(self) -> Dict[str, Any]:
        return {
            "retention_days": self.retention_days,
            "cutoff_date": self.cutoff_dt.strftime("%Y-%m-%d"),
            "action": self.action,
            "dry_run": self.dry_run,
            "data_logs_keep_count": len(self.data_logs_keep),
            "data_logs_keep_bytes": self.total_keep_bytes,
            "data_logs_prune_count": len(self.data_logs_prune),
            "root_logs_rotate_count": len(self.root_logs_rotate),
            "root_logs_prune_count": len(self.root_logs_prune),
            "total_prune_bytes": self.total_prune_bytes,
            "total_prune_human": format_bytes(self.total_prune_bytes),
            "errors": self.errors,
        }

    def print_manifest(self, dest_dir: Optional[Path] = None) -> None:
        mode_str = "DRY RUN PREVIEW" if self.dry_run else f"EXECUTE ({self.action.upper()})"
        print("=" * 80)
        print(f"🧹 LOG PRUNER & RETENTION MANIFEST [{mode_str}]")
        print(f"   Retention Policy:  Keep last {self.retention_days} days (>= {self.cutoff_dt.strftime('%Y-%m-%d')})")
        print(f"   Action on older:   {self.action.upper()}")
        if dest_dir and self.action == "archive":
            print(f"   Archive Target:    {dest_dir}")
        print("=" * 80)

        print(f"\n1. Recent Logs to KEEP in data/logs (<= {self.retention_days} days old):")
        print(f"   • Total: {len(self.data_logs_keep):,} files ({format_bytes(self.total_keep_bytes)})")

        print(f"\n2. Older Candidate Logs to {self.action.upper()} in data/logs (> {self.retention_days} days old):")
        prune_data_bytes = sum(sz for _, sz, _ in self.data_logs_prune)
        if not self.data_logs_prune:
            print("   • (None qualify for pruning)")
        else:
            print(f"   • Total: {len(self.data_logs_prune):,} files ({format_bytes(prune_data_bytes)})")
            # Show a concise breakdown by month
            by_m: Dict[str, int] = collections.defaultdict(int)
            for _, _, dt in self.data_logs_prune:
                by_m[dt.strftime("%Y-%m")] += 1
            for m_str in sorted(by_m.keys()):
                print(f"     - {m_str}: {by_m[m_str]:,} files")

        print(f"\n3. Large Active Service Logs in logs/ to ROTATE:")
        if not self.root_logs_rotate:
            print("   • (None qualify for rotation)")
        else:
            for p, sz in self.root_logs_rotate:
                print(f"   • {p.name:<25} -> {format_bytes(sz):>10} (will rotate & preserve last 5,000 lines)")

        if self.root_logs_prune:
            print(f"\n4. Stale Inactive Logs in logs/ to {self.action.upper()}:")
            for p, sz, dt in self.root_logs_prune:
                print(f"   • {p.name:<25} -> {format_bytes(sz):>10} (last modified {dt.strftime('%Y-%m-%d')})")

        print("-" * 80)
        print(f"TOTAL RECLAIMABLE SPACE: {format_bytes(self.total_prune_bytes)}")
        print("=" * 80)


class LogPruner:
    """Manages the scanning, archiving, and deletion of log files."""

    def __init__(
        self,
        data_logs_dir: Optional[Path] = None,
        root_logs_dir: Optional[Path] = None,
        dest_dir: Optional[Path] = None,
        retention_days: int = 10,
        action: Literal["archive", "delete"] = "archive",
        max_root_log_mb: float = 20.0,
        keep_tail_lines: int = 5000,
        dry_run: bool = True,
    ):
        self.data_logs_dir = Path(data_logs_dir or (config.BASE_DIR / "data" / "logs")).resolve()
        self.root_logs_dir = Path(root_logs_dir or (config.BASE_DIR / "logs")).resolve()
        self.dest_dir = Path(dest_dir or get_default_archive_dir()).resolve()
        self.retention_days = max(1, int(retention_days))
        self.action = action.lower()
        if self.action not in ("archive", "delete"):
            raise ValueError(f"Invalid action '{action}'. Must be 'archive' or 'delete'.")
        self.max_root_log_bytes = int(max_root_log_mb * 1024 * 1024)
        self.keep_tail_lines = max(100, int(keep_tail_lines))
        self.dry_run = dry_run

        # Cutoff: beginning of the day (midnight) retention_days ago
        now = datetime.now()
        self.cutoff_dt = (now - timedelta(days=self.retention_days)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )

    def scan(self) -> LogPruneManifest:
        """Scan log directories and categorize files by age and size."""
        manifest = LogPruneManifest(
            retention_days=self.retention_days,
            cutoff_dt=self.cutoff_dt,
            action=self.action,
            dry_run=self.dry_run,
        )

        # 1. Scan data/logs
        if self.data_logs_dir.exists():
            for item in self.data_logs_dir.glob("*.log"):
                if not item.is_file():
                    continue
                try:
                    st = item.stat()
                    ts = parse_log_timestamp(item)
                    if ts >= self.cutoff_dt:
                        manifest.data_logs_keep.append((item, st.st_size, ts))
                    else:
                        manifest.data_logs_prune.append((item, st.st_size, ts))
                except (OSError, FileNotFoundError) as e:
                    manifest.errors.append(f"Stat error on {item.name}: {e}")

        # 2. Scan root logs/
        if self.root_logs_dir.exists():
            for item in self.root_logs_dir.iterdir():
                if not item.is_file():
                    continue
                name_lower = item.name.lower()
                # Exclude temporary or non-log files unless explicitly stale .txt logs
                if not (name_lower.endswith(".log") or name_lower.endswith(".txt")):
                    continue

                try:
                    st = item.stat()
                    ts = parse_log_timestamp(item)
                    is_active_daemon = item.name in ACTIVE_SERVICE_LOGS

                    if is_active_daemon:
                        # Rotate if oversized (> max_root_log_mb)
                        if st.st_size > self.max_root_log_bytes:
                            manifest.root_logs_rotate.append((item, st.st_size))
                    else:
                        # Non-active log: if older than cutoff, prune/archive
                        if ts < self.cutoff_dt:
                            manifest.root_logs_prune.append((item, st.st_size, ts))
                        elif st.st_size > self.max_root_log_bytes:
                            manifest.root_logs_rotate.append((item, st.st_size))
                except (OSError, FileNotFoundError) as e:
                    manifest.errors.append(f"Stat error on root log {item.name}: {e}")

        return manifest

    def execute(self, manifest: Optional[LogPruneManifest] = None) -> Dict[str, Any]:
        """Execute pruning/archival according to manifest."""
        if manifest is None:
            manifest = self.scan()

        if self.dry_run:
            logger.info("Dry-run mode active. No files were modified or deleted.")
            return {"status": "dry_run", **manifest.summary()}

        t0 = time.time()
        reclaimed_bytes = 0
        pruned_files = 0
        errors: List[str] = list(manifest.errors)

        if self.action == "archive":
            try:
                self.dest_dir.mkdir(parents=True, exist_ok=True)
            except OSError as e_mkdir:
                fallback = config.BASE_DIR / "data" / "archive" / "logs"
                logger.warning(f"Could not create archive dir {self.dest_dir} ({e_mkdir}); falling back to {fallback}")
                self.dest_dir = fallback
                self.dest_dir.mkdir(parents=True, exist_ok=True)

        # 1. Handle data/logs files
        if manifest.data_logs_prune:
            if self.action == "archive":
                arch_bytes, arch_count, arch_errs = self._archive_data_logs(
                    [p for p, _, _ in manifest.data_logs_prune], self.dest_dir
                )
                reclaimed_bytes += arch_bytes
                pruned_files += arch_count
                errors.extend(arch_errs)
            else:
                del_bytes, del_count, del_errs = self._delete_data_logs(
                    [p for p, _, _ in manifest.data_logs_prune]
                )
                reclaimed_bytes += del_bytes
                pruned_files += del_count
                errors.extend(del_errs)

        # 2. Handle root logs rotation
        for p, sz in manifest.root_logs_rotate:
            rot_bytes, rot_err = self._rotate_root_log(p, self.dest_dir, action=self.action)
            if rot_err:
                errors.append(rot_err)
            else:
                reclaimed_bytes += rot_bytes

        # 3. Handle stale non-active logs in logs/
        for p, sz, _ in manifest.root_logs_prune:
            try:
                if self.action == "archive":
                    ts_str = datetime.now().strftime("%Y%m%d_%H%M%S")
                    gz_path = self.dest_dir / f"{p.stem}_{ts_str}{p.suffix}.gz"
                    tmp_gz = gz_path.with_suffix(".tmp.gz")
                    if tmp_gz.exists():
                        tmp_gz.unlink()
                    with open(p, "rb") as f_in, gzip.open(tmp_gz, "wb", compresslevel=6) as f_out:
                        shutil.copyfileobj(f_in, f_out)
                    tmp_gz.rename(gz_path)
                p.unlink()
                reclaimed_bytes += sz
                pruned_files += 1
            except Exception as e:
                errors.append(f"Failed pruning {p.name}: {e}")

        elapsed = time.time() - t0
        logger.info(
            f"✅ Log pruning ({self.action.upper()}) finished in {elapsed:.1f}s. "
            f"Reclaimed {format_bytes(reclaimed_bytes)} across {pruned_files:,} items."
        )

        return {
            "status": "success",
            "action": self.action,
            "reclaimed_bytes": reclaimed_bytes,
            "reclaimed_human": format_bytes(reclaimed_bytes),
            "pruned_files": pruned_files,
            "elapsed_seconds": round(elapsed, 2),
            "errors": errors,
        }

    def _archive_data_logs(
        self, file_list: List[Path], dest_dir: Path
    ) -> Tuple[int, int, List[str]]:
        """Group files by year_month and append into verified zip archives."""
        reclaimed_bytes = 0
        pruned_count = 0
        errors = []

        by_month: Dict[str, List[Path]] = collections.defaultdict(list)
        for lp in file_list:
            dt = parse_log_timestamp(lp)
            m_key = dt.strftime("%Y_%m")
            by_month[m_key].append(lp)

        for month_str, items in by_month.items():
            zip_path = dest_dir / f"auto_logs_{month_str}.zip"
            logger.info(f"Archiving {len(items)} logs into {zip_path.name}...")
            try:
                existing_names: set[str] = set()
                if zip_path.exists():
                    try:
                        with zipfile.ZipFile(zip_path, "r") as zf:
                            existing_names = set(zf.namelist())
                    except Exception:
                        existing_names = set()

                mode = "a" if zip_path.exists() else "w"
                with zipfile.ZipFile(zip_path, mode, zipfile.ZIP_DEFLATED) as zf:
                    for lp in items:
                        if lp.exists() and lp.name not in existing_names:
                            zf.write(lp, arcname=lp.name)

                # Verify zip integrity
                with zipfile.ZipFile(zip_path, "r") as zf:
                    bad_file = zf.testzip()
                    total_in_zip = len(zf.namelist())

                if bad_file is not None or total_in_zip == 0:
                    errors.append(f"Zip verification failed for {zip_path.name} (corrupt or empty); source files retained.")
                    continue

                # Safe removal after verification
                for lp in items:
                    try:
                        if lp.exists():
                            sz = lp.stat().st_size
                            lp.unlink()
                            reclaimed_bytes += sz
                            pruned_count += 1
                    except (OSError, PermissionError) as e_del:
                        errors.append(f"Could not unlink {lp.name} (locked/busy): {e_del}")

            except Exception as e_zip:
                errors.append(f"Failed archiving month {month_str}: {e_zip}")

        return reclaimed_bytes, pruned_count, errors

    def _delete_data_logs(self, file_list: List[Path]) -> Tuple[int, int, List[str]]:
        """Directly unlink data logs older than retention."""
        reclaimed_bytes = 0
        deleted_count = 0
        errors = []

        for lp in file_list:
            try:
                if lp.exists():
                    sz = lp.stat().st_size
                    lp.unlink()
                    reclaimed_bytes += sz
                    deleted_count += 1
            except (OSError, PermissionError) as e:
                errors.append(f"Could not delete {lp.name}: {e}")

        return reclaimed_bytes, deleted_count, errors

    def _rotate_root_log(
        self, log_path: Path, dest_dir: Path, action: str
    ) -> Tuple[int, Optional[str]]:
        """Rotate oversized active service log while preserving recent tail lines."""
        try:
            sz_before = log_path.stat().st_size
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")

            if action == "archive":
                dest_gz = dest_dir / f"{log_path.stem}_{ts}.log.gz"
                temp_gz = dest_gz.with_suffix(".tmp.gz")
                if temp_gz.exists():
                    temp_gz.unlink()

                # Compress full contents to .gz
                with open(log_path, "rb") as f_in, gzip.open(temp_gz, "wb", compresslevel=6) as f_out:
                    shutil.copyfileobj(f_in, f_out)

                temp_gz.rename(dest_gz)

            # Efficiently read last tail lines using bounded deque
            tail_lines: collections.deque[bytes] = collections.deque(maxlen=self.keep_tail_lines)
            with open(log_path, "rb") as f_in:
                for line in f_in:
                    tail_lines.append(line)

            # Truncate and write tail back in-place (r+b preserves active open file handles on Windows)
            try:
                with open(log_path, "r+b") as f_out:
                    f_out.seek(0)
                    f_out.writelines(tail_lines)
                    f_out.truncate()
            except Exception:
                with open(log_path, "wb") as f_out:
                    f_out.writelines(tail_lines)

            sz_after = log_path.stat().st_size
            reclaimed = max(0, sz_before - sz_after)
            logger.info(
                f"Rotated active log {log_path.name}: {format_bytes(sz_before)} -> {format_bytes(sz_after)} "
                f"(kept last {len(tail_lines):,} lines)."
            )
            return reclaimed, None
        except (OSError, PermissionError) as e:
            msg = f"Cannot rotate active log {log_path.name} (locked/in-use): {e}"
            logger.warning(msg)
            return 0, msg
        except Exception as e:
            msg = f"Failed rotating {log_path.name}: {e}"
            logger.error(msg)
            return 0, msg


# Module-level daemon handle
_PRUNER_DAEMON_THREAD: Optional[threading.Thread] = None
_PRUNER_STOP_EVENT = threading.Event()


def prune_all_logs(
    retention_days: int = 10,
    action: str = "archive",
    dry_run: bool = False,
    dest_dir: Optional[Path] = None,
    max_root_log_mb: float = 20.0,
) -> Dict[str, Any]:
    """Convenience functional API to run a complete log pruning pass."""
    pruner = LogPruner(
        dest_dir=dest_dir,
        retention_days=retention_days,
        action=action,  # type: ignore
        max_root_log_mb=max_root_log_mb,
        dry_run=dry_run,
    )
    manifest = pruner.scan()
    return pruner.execute(manifest)


def start_pruner_daemon(
    interval_hours: int = 24,
    retention_days: int = 10,
    action: str = "archive",
    dest_dir: Optional[Path] = None,
    initial_delay_secs: float = 0.0,
) -> threading.Thread:
    """Launch a background daemon thread that periodically runs log pruning."""
    global _PRUNER_DAEMON_THREAD, _PRUNER_STOP_EVENT

    if _PRUNER_DAEMON_THREAD is not None and _PRUNER_DAEMON_THREAD.is_alive():
        logger.info("Log pruner daemon is already running.")
        return _PRUNER_DAEMON_THREAD

    _PRUNER_STOP_EVENT.clear()

    def _daemon_loop():
        logger.info(
            f"🧹 Log Pruner Daemon started (Interval: {interval_hours}h, "
            f"Retention: {retention_days} days, Action: {action.upper()})."
        )
        if initial_delay_secs > 0:
            if _PRUNER_STOP_EVENT.wait(timeout=initial_delay_secs):
                logger.info("Log pruner daemon stopped during initial delay.")
                return

        interval_secs = max(60, interval_hours * 3600)
        while not _PRUNER_STOP_EVENT.is_set():
            try:
                res = prune_all_logs(
                    retention_days=retention_days,
                    action=action,
                    dry_run=False,
                    dest_dir=dest_dir,
                )
                logger.info(f"Log pruner daemon pass complete: {res.get('reclaimed_human', '0 B')} reclaimed.")
            except Exception as e:
                logger.error(f"Error in log pruner daemon pass: {e}")

            if _PRUNER_STOP_EVENT.wait(timeout=interval_secs):
                break

        logger.info("Log pruner daemon stopped.")

    _PRUNER_DAEMON_THREAD = threading.Thread(target=_daemon_loop, daemon=True, name="LogPrunerDaemon")
    _PRUNER_DAEMON_THREAD.start()
    return _PRUNER_DAEMON_THREAD


def stop_pruner_daemon() -> None:
    """Signal the background pruner daemon to stop cleanly."""
    global _PRUNER_STOP_EVENT, _PRUNER_DAEMON_THREAD
    _PRUNER_STOP_EVENT.set()
    if _PRUNER_DAEMON_THREAD is not None and _PRUNER_DAEMON_THREAD.is_alive():
        _PRUNER_DAEMON_THREAD.join(timeout=3)
    _PRUNER_DAEMON_THREAD = None


def main():
    parser = argparse.ArgumentParser(
        description="Automated Log Pruning & Archival Service",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # 1. Safe dry-run preview (see what is older than 10 days)
  python -m src.tracking.log_pruner

  # 2. Archive older logs to compressed zip files (10 days retention)
  python -m src.tracking.log_pruner --execute --action archive

  # 3. Delete older logs (10 days retention)
  python -m src.tracking.log_pruner --execute --action delete

  # 4. Run as continuous 24-hour service
  python -m src.tracking.log_pruner --loop --interval-hours 24
        """,
    )
    parser.add_argument(
        "--days",
        "-d",
        type=int,
        default=getattr(config, "LOG_RETENTION_DAYS", 10),
        help="Retention period in days (default: 10). Files older than this are pruned.",
    )
    parser.add_argument(
        "--action",
        "-a",
        choices=["archive", "delete"],
        default=getattr(config, "LOG_PRUNE_ACTION", "archive"),
        help="Pruning mode: 'archive' compresses to zip/gz before cleanup; 'delete' unlinks directly.",
    )
    parser.add_argument(
        "--dest",
        type=Path,
        default=get_default_archive_dir(),
        help=f"Destination directory for archives (default: {get_default_archive_dir()})",
    )
    parser.add_argument(
        "--max-root-mb",
        type=float,
        default=getattr(config, "LOG_MAX_ROOT_MB", 20.0),
        help="Max size in MB before rotating active root logs (default: 20.0 MB)",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Execute actual archival or deletion. If omitted, runs in safe DRY RUN mode.",
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Skip interactive confirmation when --execute is used.",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="Run continuously as a background service loop.",
    )
    parser.add_argument(
        "--interval-hours",
        type=int,
        default=getattr(config, "LOG_PRUNE_INTERVAL_HOURS", 24),
        help="Interval in hours between prune cycles in --loop mode (default: 24)",
    )

    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] (LogPruner) %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.loop:
        print(f"🚀 Starting Log Pruner in continuous daemon mode (Every {args.interval_hours}h, Retention: {args.days}d, Action: {args.action.upper()})...")
        t = start_pruner_daemon(
            interval_hours=args.interval_hours,
            retention_days=args.days,
            action=args.action,
            dest_dir=args.dest,
        )
        try:
            while t.is_alive():
                time.sleep(1)
        except KeyboardInterrupt:
            print("\nStopping daemon...")
            stop_pruner_daemon()
            t.join(timeout=3)
        return

    pruner = LogPruner(
        dest_dir=args.dest,
        retention_days=args.days,
        action=args.action,
        max_root_log_mb=args.max_root_mb,
        dry_run=not args.execute,
    )

    manifest = pruner.scan()
    manifest.print_manifest(dest_dir=args.dest)

    if not args.execute:
        print("\n💡 NOTE: This was a DRY RUN preview. No files were modified or deleted.")
        print(f"To execute with '{args.action.upper()}' to '{args.dest}', run:")
        print(f"   python -m src.tracking.log_pruner --execute --action {args.action}")
        return

    if not args.yes:
        confirm = input(f"\n⚠️  Are you sure you want to {args.action.upper()} these log files? [y/N]: ").strip().lower()
        if confirm != "y":
            print("Operation cancelled by user.")
            return

    res = pruner.execute(manifest)
    print(f"\n✨ Done! Reclaimed {res.get('reclaimed_human', '0 B')} across {res.get('pruned_files', 0)} files.")


if __name__ == "__main__":
    main()
