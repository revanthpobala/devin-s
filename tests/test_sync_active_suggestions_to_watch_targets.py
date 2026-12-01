"""Contract tests for sync_active_suggestions_to_watch_targets and backfill_watch_targets_gate_inputs
(plan/refactor-desk-watchlist.md §3.1).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from src import config
from src.tracking.suggestions_ledger import ensure_suggestions_schema
from src.tracking.watch_manager import (
    _db_lock,
    _get_connection,
    backfill_watch_targets_gate_inputs,
    init_watch_db,
    sync_active_suggestions_to_watch_targets,
)


def _today(offset_days: int = 0) -> str:
    return (datetime.now().date() + timedelta(days=offset_days)).strftime("%Y-%m-%d")


def _insert_suggestion(
    ticker: str,
    date_str: str,
    *,
    gate_status: str = "PASS",
    source: str = "judge",
    verdict: str = "STALK",
    side: str | None = "LONG",
    entry_low: float | None = 98.0,
    entry_high: float | None = 100.0,
    stop: float | None = 94.0,
    target_1: float | None = 112.0,
    target_2: float | None = 120.0,
    atr: float | None = 2.5,
) -> None:
    with _db_lock, _get_connection() as conn:
        conn.execute(
            """
            INSERT INTO suggestions (
                ticker, date, source, verdict, gate_status, side,
                entry_low, entry_high, stop, target_1, target_2, atr_at_signal
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ticker, date_str, source, verdict, gate_status, side, entry_low, entry_high, stop, target_1, target_2, atr),
        )
        conn.commit()


def test_sync_filters_gate_source_lookback_dedupes_and_populates_identity(isolated_databases):
    init_watch_db()
    with _db_lock, _get_connection() as conn:
        ensure_suggestions_schema(conn)

    d_recent = _today(-2)
    d_newer = _today(-1)
    d_old = _today(-45)

    _insert_suggestion("AAPL", d_recent, gate_status="PASS", source="judge", verdict="STALK", entry_high=220.0, target_1=240.0)
    _insert_suggestion("AAPL", d_newer, gate_status="PASS", source="contract", verdict="ENTER", entry_high=225.0, target_1=250.0)
    _insert_suggestion("RULEONLY", d_newer, gate_status="PASS", source="rule", verdict="PASS")
    _insert_suggestion("REJECTED", d_newer, gate_status="REJECTED_BY_GATE", source="judge", verdict="STALK")
    _insert_suggestion("STALE", d_old, gate_status="PASS", source="judge", verdict="STALK")
    _insert_suggestion("NULLS", d_newer, gate_status="PASS", source="judge", verdict="WATCH (EVENT RISK)", side="", stop=None, target_1=None)

    synced = sync_active_suggestions_to_watch_targets(lookback_days=21)
    assert synced == 2

    with _db_lock, _get_connection() as conn:
        rows = {r["ticker"]: dict(r) for r in conn.execute("SELECT * FROM watch_targets").fetchall()}

    assert set(rows) == {"AAPL", "NULLS"}
    assert rows["AAPL"]["date"] == d_newer
    assert rows["AAPL"]["entry_zone_high"] == 225.0
    assert rows["AAPL"]["target_1"] == 250.0
    assert rows["AAPL"]["status"] == "IN_ZONE"
    assert rows["AAPL"]["thesis_id"] == f"AAPL_{d_newer}"
    assert rows["AAPL"]["created_date"] == d_newer
    assert rows["AAPL"]["expires_on"] > d_newer

    assert rows["NULLS"]["side"] == "LONG"
    assert rows["NULLS"]["status"] == "WATCH"
    assert rows["NULLS"]["tactical_stop"] is None
    assert rows["NULLS"]["target_1"] is None
    assert rows["NULLS"]["thesis_id"] == f"NULLS_{d_newer}"


def test_sync_rolls_expires_on_forward_so_sweep_never_expires_fresh_suggestion(isolated_databases):
    from src.tracking.watch_manager import sweep_expired_watch_targets

    init_watch_db()
    with _db_lock, _get_connection() as conn:
        ensure_suggestions_schema(conn)
        old_d = _today(-10)
        old_exp = _today(-2)
        conn.execute(
            """
            INSERT INTO watch_targets (ticker, date, verdict, side, entry_zone_low, entry_zone_high,
                                       tactical_stop, target_1, status, updated_at, thesis_id, created_date, expires_on, is_active)
            VALUES ('MSFT', ?, 'STALK', 'LONG', 400.0, 405.0, 390.0, 430.0, 'STALKING', ?, ?, ?, ?, 1)
            """,
            (old_d, old_d, f"MSFT_{old_d}", old_d, old_exp),
        )
        conn.commit()

    fresh_d = _today(0)
    _insert_suggestion("MSFT", fresh_d, gate_status="PASS", source="judge", verdict="STALK", entry_high=415.0, target_1=445.0)
    sync_active_suggestions_to_watch_targets(lookback_days=21)
    sweep_expired_watch_targets(days=5, as_of_date=fresh_d)

    with _db_lock, _get_connection() as conn:
        msft = dict(conn.execute("SELECT * FROM watch_targets WHERE ticker = 'MSFT'").fetchone())
    assert msft["status"] == "STALKING"
    assert msft["date"] == fresh_d
    assert msft["thesis_id"] == f"MSFT_{fresh_d}"
    assert msft["expires_on"] > fresh_d


def test_backfill_watch_targets_gate_inputs_reads_disk_datawindow_and_leaves_missing_unmeasured(
    isolated_databases, tmp_path, monkeypatch
):
    init_watch_db()
    with _db_lock, _get_connection() as conn:
        ensure_suggestions_schema(conn)
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)

    d_str = _today(-1)
    raw_dir = tmp_path / "data" / "raw" / d_str / "CAT"
    raw_dir.mkdir(parents=True)
    (raw_dir / "CAT_datawindow.json").write_text(
        json.dumps(
            {
                "RSI2 ATR14": 4.2,
                "Zone RR Flags Pack": 33,
                "Context Action Pack": 20,
                "Ext Z Self Relative": -2.3,
                "Long RR At Market": 3.4,
                "Long Stop Loss": 370.0,
                "Close": 382.0,
            }
        ),
        encoding="utf-8",
    )

    with _db_lock, _get_connection() as conn:
        conn.execute(
            """
            INSERT INTO watch_targets (ticker, date, verdict, side, entry_zone_low, entry_zone_high,
                                       tactical_stop, target_1, status, last_alert_type, updated_at)
            VALUES
                ('CAT', ?, 'ENTER', 'LONG', 380.0, 384.0, 370.0, 415.0, 'IN_ZONE', 'ENTRY_ACTIONABLE_BUY', ?),
                ('NODW', ?, 'STALK', 'LONG', 50.0, 52.0, 47.0, 60.0, 'STALKING', 'ENTRY_ACTIONABLE_BUY', ?)
            """,
            (d_str, d_str, d_str, d_str),
        )
        conn.commit()

    updated = backfill_watch_targets_gate_inputs()
    assert updated == 2

    with _db_lock, _get_connection() as conn:
        rows = {r["ticker"]: dict(r) for r in conn.execute("SELECT * FROM watch_targets").fetchall()}

    assert rows["CAT"]["atr_at_signal"] == 4.2
    assert rows["CAT"]["zone_rr_flags"] == 33
    assert rows["NODW"]["atr_at_signal"] is None
    assert rows["NODW"]["actionable"] == 0
    assert rows["NODW"]["status"] == "AWAITING_MEASUREMENT"
    assert rows["NODW"]["last_alert_type"] == "ENTRY_TRIGGERED"
