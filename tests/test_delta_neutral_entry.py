"""Unit tests for broker-agnostic 1-minute delta-neutral BUY entry (Tuesday & Thursday)."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from unittest.mock import MagicMock, patch

import pytest

import config
from common import delta_neutral_entry as dne
from common.entry_order_manager import check_duplicate_entry_guard, reserve_cycle_entry_slot
from common.storage import init_db
import strategies.thursday_option_collector as tc
import strategies.weekly_option_collector as wc

IST = timezone(timedelta(hours=5, minutes=30))


@pytest.fixture(autouse=True)
def _offline_fast_env(monkeypatch):
    """Disable remote Redis/Mongo/network calls during offline unit tests."""
    prev_unavail = config._config_redis_state.get("unavailable", False)
    prev_client = config._config_redis_state.get("client")
    config._config_redis_state["unavailable"] = True
    config._config_redis_state["client"] = None
    monkeypatch.setattr(config, "get_redis_client", lambda: None)
    monkeypatch.setattr(dne, "get_redis_client", lambda: None)
    import common.unified_strategy_store as uss
    monkeypatch.setattr(uss, "get_redis_client", lambda: None)
    import common.pivot_calculator as pc
    monkeypatch.setattr(pc, "get_or_calculate_daily_pivots", lambda *a, **kw: {})
    yield
    config._config_redis_state["unavailable"] = prev_unavail
    config._config_redis_state["client"] = prev_client


def _create_signals_db(
    db_dir: Path,
    dt_ist: datetime,
    *,
    row_ts: int,
    spot: float,
    ce_strike: int,
    ce_delta: float,
    pe_strike: int,
    pe_delta: float,
    ce_ltp: float = 210.0,
    pe_ltp: float = 195.0,
) -> Path:
    db_path = db_dir / f"signals_data_{dt_ist:%Y_%m}.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS market_data (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pk TEXT NOT NULL,
            ts INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            price FLOAT,
            data JSON NOT NULL
        )
        """
    )
    payload = {
        "price": spot,
        "ts": row_ts,
        "option_chain_surface": {
            str(ce_strike): {
                "CALL": {"ltp": ce_ltp, "delta": ce_delta, "implied_volatility": 15.2},
                "PUT": {"ltp": 40.0, "delta": -0.20, "implied_volatility": 14.1},
            },
            str(pe_strike): {
                "CALL": {"ltp": 42.0, "delta": 0.21, "implied_volatility": 14.0},
                "PUT": {"ltp": pe_ltp, "delta": pe_delta, "implied_volatility": 13.8},
            },
        },
    }
    conn.execute(
        "INSERT INTO market_data (pk, ts, symbol, price, data) VALUES (?, ?, ?, ?, ?)",
        ("INDEX#NIFTY50", row_ts, "NIFTY50", spot, json.dumps(payload)),
    )
    conn.commit()
    conn.close()
    return db_path


def test_delta_boundary_threshold_and_stale_signals_guard(tmp_path: Path):
    now_ist = datetime(2026, 12, 15, 9, 41, 15, tzinfo=IST)

    # Exact +0.02 boundary triggers
    _create_signals_db(
        tmp_path, now_ist,
        row_ts=int(now_ist.timestamp()) - 135,
        spot=25610.0, ce_strike=25600, ce_delta=0.5800, pe_strike=25650, pe_delta=-0.5600,
    )
    snap, status = dne.read_itm1_delta_snapshot(now_ist=now_ist, signals_db_dir=str(tmp_path), max_age_seconds=180)
    assert status == "ok"
    assert snap["call_strike"] == 25600 and snap["put_strike"] == 25650
    triggered, abs_val = dne.evaluate_delta_neutral_trigger(snap["delta_sum"], threshold=0.02)
    assert triggered is True and abs_val == pytest.approx(0.02)

    # Outside boundary (+0.021) skips
    assert dne.evaluate_delta_neutral_trigger(0.021, threshold=0.02)[0] is False
    assert dne.evaluate_delta_neutral_trigger(-0.021, threshold=0.02)[0] is False

    # Stale signals DB (> 180s) returns SKIP_STALE_SIGNALS reason
    stale_snap, stale_status = dne.read_itm1_delta_snapshot(
        now_ist=now_ist + timedelta(seconds=60),
        signals_db_dir=str(tmp_path),
        max_age_seconds=180,
    )
    assert stale_snap is None
    assert stale_status.startswith("signals_db_stale:")


@pytest.mark.parametrize("broker_name", ["upstox", "angelone", "kotak"])
def test_tuesday_delta_entry_triggers_once_and_blocks_all_duplicate_ticks(tmp_path: Path, monkeypatch, broker_name: str):
    tue_dt = datetime(2026, 12, 15, 9, 42, 15, tzinfo=IST)
    _create_signals_db(
        tmp_path, tue_dt,
        row_ts=int(tue_dt.timestamp()) - 120,
        spot=25610.0, ce_strike=25600, ce_delta=0.5550, pe_strike=25650, pe_delta=-0.5500,
    )
    snap_file = str(tmp_path / "current_week_buy.json")
    db_file = str(tmp_path / "nifty50_weekly_data_20261215_20261222.db")
    monkeypatch.setenv("LIVE_BUY_TRIGGER_TUESDAY", "true")
    monkeypatch.setenv("TUESDAY_BROKER", broker_name)
    monkeypatch.setenv("MOCK_BROKER", "true")
    monkeypatch.setenv("TEST_MODE", "true")

    with ExitStack() as st:
        st.enter_context(patch("config.ACTIVE_SNAPSHOT_FILE", snap_file))
        st.enter_context(patch("common.storage.ACTIVE_SNAPSHOT_FILE", snap_file))
        st.enter_context(patch("common.unified_strategy_store.ACTIVE_STRATEGIES_JSON", str(tmp_path / "active_strategies.json")))
        st.enter_context(patch("common.unified_strategy_store.sync_active_cycles_to_mongodb"))
        st.enter_context(patch("common.unified_strategy_store.append_telemetry_log_to_mongodb"))
        st.enter_context(patch("common.unified_strategy_store.reset_cycle_live_logs_in_mongodb"))
        st.enter_context(patch.object(wc, "_today_ist", return_value=tue_dt.date()))
        st.enter_context(patch.object(wc, "check_nse_holiday", return_value=False))
        st.enter_context(patch.object(wc, "is_strategy_start_day", return_value=True))
        st.enter_context(patch.object(wc, "is_strategy_closing_day", return_value=False))
        st.enter_context(patch.object(wc, "_ensure_db", return_value=db_file))
        st.enter_context(patch.object(wc, "build_db_path", return_value=db_file))
        st.enter_context(patch.object(wc, "get_nifty_spot", return_value={"ltp": 25610.0, "open": 25590.0, "close": 25580.0}))
        st.enter_context(patch.object(wc, "get_nifty_option_chain", return_value={"call": {"ltp": 212.0}, "put": {"ltp": 196.0}}))
        st.enter_context(patch("scripts.auto_record_manual_exit.reconcile_broker_positions_with_snapshot"))
        st.enter_context(patch("common.entry_order_manager.get_broker_token", return_value="LIVE_TOK"))
        st.enter_context(patch("common.entry_order_manager.resolve_upstox_option_key", side_effect=lambda exp, s, o: f"NSE_FO|{s}{o}"))
        st.enter_context(patch("common.kotak_neo_adapter.resolve_kotak_option_contract", side_effect=lambda exp, s, o, **kw: {"trading_symbol": f"NIFTY{s}{o}", "instrument_token": f"KTK_{s}_{o}", "strike": s, "option_type": o}))
        st.enter_context(patch("common.angelone_client.resolve_option_token", side_effect=lambda exp, s, o: {"trading_symbol": f"NIFTY{s}{o}", "token": f"ANG_{s}_{o}", "strike": s, "option_type": o}))
        st.enter_context(patch("common.entry_order_manager.check_duplicate_entry_guard", return_value=(False, "Clean")))
        mock_buy = st.enter_context(patch("common.entry_order_manager.execute_paired_market_buy", return_value={
            "success": True, "status": "FILLED", "broker": broker_name,
            "call_buy_price": 212.5, "put_buy_price": 196.5,
            "call_order_id": f"{broker_name.upper()}-C1", "put_order_id": f"{broker_name.upper()}-P1",
        }))

        # Init DB first so atomic slot reservation runs against real SQLite
        init_db(db_file)

        # 1st tick where delta matches -> enters once
        res1 = wc.run_delta_entry_tick(now_ist=tue_dt, signals_db_dir=str(tmp_path), execute_buy=True)
        assert res1["entered"] is True
        assert res1["status"] == "FILLED"
        assert mock_buy.call_count == 1

        # 2nd, 3rd, 4th 1-min ticks -> must NOT call execute_paired_market_buy again
        for offset in (1, 2, 15):
            res_dup = wc.run_delta_entry_tick(
                now_ist=tue_dt + timedelta(minutes=offset),
                signals_db_dir=str(tmp_path),
                execute_buy=True,
            )
            assert res_dup["status"] == "ALREADY_ENTERED_TODAY"
        assert mock_buy.call_count == 1

        # Also if snapshot JSON were accidentally deleted, SQLite DB alone must block re-entry!
        Path(snap_file).unlink()
        res_sql_block = wc.run_delta_entry_tick(
            now_ist=tue_dt + timedelta(minutes=20),
            signals_db_dir=str(tmp_path),
            execute_buy=True,
        )
        assert res_sql_block["status"] == "ALREADY_ENTERED_TODAY"
        assert mock_buy.call_count == 1


def test_thursday_delta_entry_triggers_once_and_blocks_duplicates(tmp_path: Path, monkeypatch):
    thu_dt = datetime(2026, 12, 17, 10, 5, 15, tzinfo=IST)
    _create_signals_db(
        tmp_path, thu_dt,
        row_ts=int(thu_dt.timestamp()) - 100,
        spot=25710.0, ce_strike=25700, ce_delta=0.5300, pe_strike=25750, pe_delta=-0.5250,
    )
    snap_file = str(tmp_path / "current_thursday_buy.json")
    db_file = str(tmp_path / "nifty50_thursday_data_20261217_20261222.db")
    monkeypatch.setenv("LIVE_BUY_TRIGGER_THURSDAY", "true")
    monkeypatch.setenv("THURSDAY_BROKER", "kotak")
    monkeypatch.setenv("MOCK_BROKER", "true")
    monkeypatch.setenv("TEST_MODE", "true")

    with ExitStack() as st:
        st.enter_context(patch.object(tc, "THURSDAY_SNAPSHOT_FILE", snap_file))
        st.enter_context(patch("config.ACTIVE_SNAPSHOT_FILE", str(tmp_path / "current_week_buy.json")))
        st.enter_context(patch("common.unified_strategy_store.ACTIVE_STRATEGIES_JSON", str(tmp_path / "active_strategies.json")))
        st.enter_context(patch("common.unified_strategy_store.sync_active_cycles_to_mongodb"))
        st.enter_context(patch("common.unified_strategy_store.append_telemetry_log_to_mongodb"))
        st.enter_context(patch("common.unified_strategy_store.reset_cycle_live_logs_in_mongodb"))
        st.enter_context(patch.object(tc, "_today_ist", return_value=thu_dt.date()))
        st.enter_context(patch.object(tc, "check_nse_holiday", return_value=False))
        st.enter_context(patch.object(tc, "is_thursday_strategy_active_day", return_value=True))
        st.enter_context(patch.object(tc, "is_thursday_strategy_start_day", return_value=True))
        st.enter_context(patch.object(tc, "is_strategy_closing_day", return_value=False))
        st.enter_context(patch.object(tc, "_ensure_thursday_db", return_value=db_file))
        st.enter_context(patch.object(tc, "build_thursday_db_path", return_value=db_file))
        st.enter_context(patch.object(tc, "get_nifty_spot", return_value={"ltp": 25710.0, "open": 25700.0, "close": 25690.0}))
        st.enter_context(patch.object(tc, "get_nifty_option_chain", return_value={"call": {"ltp": 180.0}, "put": {"ltp": 175.0}}))
        st.enter_context(patch("scripts.auto_record_manual_exit.reconcile_broker_positions_with_snapshot"))
        st.enter_context(patch("common.entry_order_manager.get_broker_token", return_value="LIVE_TOK"))
        st.enter_context(patch("common.kotak_neo_adapter.resolve_kotak_option_contract", side_effect=lambda exp, s, o, **kw: {"trading_symbol": f"NIFTY{s}{o}", "instrument_token": f"KTK_{s}_{o}", "strike": s, "option_type": o}))
        st.enter_context(patch("common.entry_order_manager.check_duplicate_entry_guard", return_value=(False, "Clean")))
        mock_buy = st.enter_context(patch("common.entry_order_manager.execute_paired_market_buy", return_value={
            "success": True, "status": "FILLED", "broker": "kotak",
            "call_buy_price": 180.5, "put_buy_price": 175.5,
            "call_order_id": "THU-K1", "put_order_id": "THU-K2",
        }))

        init_db(db_file)

        res1 = tc.run_delta_entry_tick(now_ist=thu_dt, signals_db_dir=str(tmp_path), execute_buy=True)
        assert res1["entered"] is True
        assert res1["status"] == "FILLED"
        assert mock_buy.call_count == 1

        res2 = tc.run_delta_entry_tick(now_ist=thu_dt + timedelta(minutes=1), signals_db_dir=str(tmp_path), execute_buy=True)
        assert res2["status"] == "ALREADY_ENTERED_TODAY"
        assert mock_buy.call_count == 1


def test_delta_window_cutoff_closes_cycle_and_blocks_midweek_fallback(tmp_path: Path):
    tue_after = datetime(2026, 12, 15, 10, 46, 0, tzinfo=IST)
    snap_file = str(tmp_path / "current_week_buy.json")
    db_file = str(tmp_path / "nifty50_weekly_data_20261215_20261222.db")

    with ExitStack() as st:
        st.enter_context(patch("config.ACTIVE_SNAPSHOT_FILE", snap_file))
        st.enter_context(patch("common.storage.ACTIVE_SNAPSHOT_FILE", snap_file))
        st.enter_context(patch.object(wc, "_today_ist", return_value=tue_after.date()))
        st.enter_context(patch.object(wc, "check_nse_holiday", return_value=False))
        st.enter_context(patch.object(wc, "is_strategy_start_day", return_value=True))
        st.enter_context(patch.object(wc, "build_db_path", return_value=db_file))
        st.enter_context(patch.object(wc, "get_next_weekly_expiry", return_value=date(2026, 12, 22)))

        res = wc.run_delta_entry_tick(now_ist=tue_after, signals_db_dir=str(tmp_path), execute_buy=True)
        assert res["status"] == "SKIPPED_DELTA_WINDOW"
        assert res["entered"] is False

        snap = json.loads(Path(snap_file).read_text(encoding="utf-8"))
        assert snap["status"] == "closed"
        assert snap["entry_status"] == "SKIPPED_DELTA_WINDOW"

        # Wednesday run in monitor_only=True or standard mode sees closed status -> no midweek fallback!
        wed_date = date(2026, 12, 16)
        st.enter_context(patch.object(wc, "_today_ist", return_value=wed_date))
        st.enter_context(patch.object(wc, "is_strategy_start_day", return_value=False))
        mock_spot = st.enter_context(patch.object(wc, "get_nifty_spot"))
        st.enter_context(patch("scripts.auto_record_manual_exit.reconcile_broker_positions_with_snapshot"))
        assert wc.collect_once(monitor_only=True, execute_buy=True) is True
        mock_spot.assert_not_called()


def test_atomic_sqlite_slot_reservation_prevents_concurrent_buy(tmp_path: Path):
    db_file = str(tmp_path / "slot_test.db")
    init_db(db_file)

    ok1, _ = reserve_cycle_entry_slot(db_file, "nifty50_weekly_option_collector", "CYCLE-TUE-20261215", "20261215", "20261222")
    ok2, reason2 = reserve_cycle_entry_slot(db_file, "nifty50_weekly_option_collector", "CYCLE-TUE-20261215", "20261215", "20261222")
    assert ok1 is True
    assert ok2 is False
    assert "PENDING_SUBMIT" in reason2

    # check_duplicate_entry_guard also blocks PENDING_SUBMIT
    is_dup, _ = check_duplicate_entry_guard("upstox", "MOCK_TOKEN", "TUE-BUY", "20261215", {}, {}, db_path=db_file)
    assert is_dup is True


def test_monitor_only_skips_unentered_cycle_without_placing_buy(tmp_path: Path):
    with patch.object(wc, "_today_ist", return_value=date(2026, 12, 15)), \
         patch.object(wc, "check_nse_holiday", return_value=False), \
         patch.object(wc, "is_strategy_start_day", return_value=True), \
         patch.object(wc, "load_active_snapshot", return_value={}), \
         patch("scripts.auto_record_manual_exit.reconcile_broker_positions_with_snapshot"), \
         patch.object(wc, "get_nifty_spot") as mock_spot:
        assert wc.collect_once(monitor_only=True, execute_buy=True) is True
        mock_spot.assert_not_called()


def test_weekly_cli_main_enforces_monitor_only_by_default(monkeypatch):
    monkeypatch.setattr("sys.argv", ["weekly_option_collector.py", "--force"])
    monkeypatch.setenv("DELTA_NEUTRAL_ENTRY_ENABLED", "true")
    with patch.object(wc, "collect_once", return_value=True) as mock_collect:
        wc.main()
    mock_collect.assert_called_once()
    assert mock_collect.call_args.kwargs["monitor_only"] is True
