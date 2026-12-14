"""End-to-end tests for PAPER_ENTRY continuity and live manual-exit P&L isolation."""

import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from common.fsm_strategy import init_fsm_state
from common.profit_monitor import evaluate_peak_profit
from common.storage import (
    get_live_execution_state,
    init_db,
    init_live_execution_state,
    insert_buy_snapshot,
    insert_record,
    is_live_leg_open,
    load_active_snapshot,
)
from common.unified_strategy_store import (
    init_or_rotate_cycle,
    publish_exit_authorization_to_redis,
    record_exit_signal_and_sync_mongo,
    update_locked_prices,
)
from scripts import cycle_pl_monitor as cpl
from scripts.auto_record_manual_exit import auto_record_manual_exit


class FakeRedis:
    """In-memory Redis double for isolation and gate tests."""

    def __init__(self, seed=None):
        self.data = dict(seed or {})

    def get(self, key):
        return self.data.get(key)

    def set(self, key, val, ex=None):
        self.data[key] = str(val)
        return True

    def delete(self, *keys):
        for k in keys:
            self.data.pop(k, None)
        return len(keys)

    def scan_iter(self, pattern=None, count=None):
        import fnmatch
        pat = pattern or "*"
        return [k for k in list(self.data.keys()) if fnmatch.fnmatch(k, pat)]

    def smembers(self, key):
        return self.data.get(key, set())


def _seed_weekly_cycle(tmp_path: Path, *, entry_status: str, broker: str):
    strat_dir = tmp_path / "strategies"
    strat_dir.mkdir(parents=True, exist_ok=True)
    snap_file = strat_dir / "current_week_buy.json"
    active_file = strat_dir / "active_strategies.json"
    db_path = strat_dir / "nifty50_weekly_data_20261208_20261214.db"
    init_db(str(db_path))

    cycle_id = "CYCLE-TUE-20261208"
    entry_ts = 1796702400  # sample UTC epoch
    fsm = init_fsm_state(
        call_strike=25000,
        put_strike=25200,
        call_buy_price=200.0,
        put_buy_price=200.0,
        entry_ts=entry_ts,
        composite_score=0.0,
        moneyness="ITM",
        call_intrinsic=100.0,
        call_extrinsic=100.0,
        put_intrinsic=100.0,
        put_extrinsic=100.0,
        spread_width=200,
    )
    snap = {
        "strategy_name": "nifty50_weekly_option_collector",
        "cycle_id": cycle_id,
        "week_start_date": "20261208",
        "expiry_date": "20261214",
        "entry_spot": 25100.0,
        "call_strike": 25000,
        "put_strike": 25200,
        "call_buy_price": 200.0,
        "put_buy_price": 200.0,
        "call_order_id": "BUY_CE_1" if entry_status == "FILLED" else None,
        "put_order_id": "BUY_PE_1" if entry_status == "FILLED" else None,
        "entry_qty": 65 if entry_status == "FILLED" else None,
        "entry_status": entry_status,
        "broker": broker,
        "captured_at": entry_ts,
        "status": "ongoing",
        "live_execution": init_live_execution_state(entry_status, broker),
        "alpha_fsm": fsm,
    }
    snap_file.write_text(json.dumps(snap, indent=2), encoding="utf-8")
    insert_buy_snapshot(str(db_path), snap)

    with patch("common.unified_strategy_store.get_mongodb_db", return_value=None):
        init_or_rotate_cycle(
            "5day_strategy",
            {
                "cycle_id": cycle_id,
                "start_date": "2026-12-08",
                "expiry_date": "2026-12-14",
                "call_strike": 25000,
                "put_strike": 25200,
                "entry_spot": 25100.0,
                "entry_qty": 65 if entry_status == "FILLED" else None,
            },
            filepath=str(active_file),
        )
        update_locked_prices(
            "5day_strategy",
            call_buy=200.0,
            put_buy=200.0,
            spot=25100.0,
            timestamp=entry_ts,
            filepath=str(active_file),
            call_order_id=snap["call_order_id"],
            put_order_id=snap["put_order_id"],
            broker=broker,
            entry_status=entry_status,
        )

    return snap_file, active_file, db_path, cycle_id, entry_ts


def test_paper_entry_full_continuity_through_20pct_and_mongo(tmp_path):
    """PAPER_ENTRY runs through 20% target, cycle_pl_monitor, and MongoDB without closing early."""
    snap_file, active_file, db_path, cycle_id, entry_ts = _seed_weekly_cycle(
        tmp_path, entry_status="PAPER_ENTRY", broker="paper"
    )
    fake_redis = FakeRedis()
    snap = load_active_snapshot(filepath=str(snap_file))
    assert snap["live_execution"]["entry_mode"] == "PAPER"
    assert snap["live_execution"]["call_leg"]["status"] == "PAPER_ONLY"
    assert snap["live_execution"]["put_leg"]["status"] == "PAPER_ONLY"

    with patch("common.profit_monitor.has_peak_alert_dispatched", return_value=False), \
         patch("common.profit_monitor.claim_peak_alert_dispatch", return_value=True), \
         patch("common.profit_monitor.send_peak_alert_discord", return_value=True), \
         patch("common.unified_strategy_store.get_mongodb_db", return_value=None), \
         patch("common.unified_strategy_store.ACTIVE_SNAPSHOT_FILE", str(snap_file)), \
         patch("common.unified_strategy_store.ACTIVE_STRATEGIES_JSON", str(active_file)), \
         patch("common.storage.ACTIVE_SNAPSHOT_FILE", str(snap_file)), \
         patch("config.get_redis_client", return_value=fake_redis), \
         patch("config._config_redis", return_value=fake_redis):
        # Baseline tick, then +25% tick
        snap["peak_profit"] = {
            "cycle_id": cycle_id,
            "peak_pnl_pts": 10.0,
            "peak_pnl_pct": 2.5,
            "alerts_sent_today": 0,
        }
        snap_file.write_text(json.dumps(snap, indent=2), encoding="utf-8")

        _, triggered, msg = evaluate_peak_profit(
            snapshot=snap,
            nifty_ltp=25150.0,
            call_strike=25000,
            call_ltp=270.0,
            call_buy=200.0,
            put_strike=25200,
            put_ltp=230.0,
            put_buy=200.0,
            current_ts=entry_ts + 7200,
            snapshot_filepath=str(snap_file),
            redis_client=fake_redis,
            active_strategies_filepath=str(active_file),
            defer_opening_window=False,
        )

    assert triggered is True, msg
    assert fake_redis.scan_iter("fno:*:enabled:*") == []
    assert fake_redis.get("ORDERS_LIVE_TUE") is None

    reloaded = load_active_snapshot(filepath=str(snap_file))
    assert reloaded["status"] == "ongoing"
    assert reloaded["alpha_fsm"]["call_leg"]["status"] == "ACTIVE"
    assert reloaded["alpha_fsm"]["put_leg"]["status"] == "ACTIVE"
    assert reloaded["paper_target_exit"]["target_hit"] is True
    assert reloaded["paper_target_exit"]["pnl_pts"] == 100.0
    assert reloaded["paper_target_exit"]["pnl_pct"] == 25.0

    # cycle_pl_monitor also handles PAPER_ENTRY cleanly with zero broker calls
    market_open_ist = datetime(2026, 12, 8, 11, 45, tzinfo=cpl.IST)
    with patch.object(cpl, "SQLITE_DIR", str(tmp_path / "strategies")), \
         patch.object(cpl, "_market_holiday_flag", return_value="no"), \
         patch("common.angelone_client.get_nifty_option_chain", return_value={"call": {"ltp": 270.0}, "put": {"ltp": 230.0}}), \
         patch.object(cpl, "BrokerView", side_effect=AssertionError("Paper cycle must never instantiate BrokerView")):
        res = cpl.run_profit_exit("tuesday", threshold_pct=20.0, execute=True, now=market_open_ist)
    assert res["action"] == "paper_target_recorded"
    assert res["execution_mode"] == "PAPER"

    # Populate hourly row so MongoDerivativeStore builds complete document
    insert_record(
        str(db_path),
        {
            "strategy_name": "nifty50_weekly_option_collector",
            "collection_timestamp": entry_ts + 10800,
            "collection_time_ist": "2026-12-08 14:30:00",
            "cycle_id": cycle_id,
            "week_start_date": "20261208",
            "expiry_date": "20261214",
            "nifty_ltp": 25150.0,
            "call_strike": 25000,
            "call_ltp": 265.0,
            "call_buy_price": 200.0,
            "put_strike": 25200,
            "put_ltp": 215.0,
            "put_buy_price": 200.0,
            "gainloss": 80.0,
            "fsm_state": "DUAL_LONG",
            "fsm_call_status": "ACTIVE",
            "fsm_put_status": "ACTIVE",
            "fsm_total_gainloss": 80.0,
            "fsm_roi_pct": 20.0,
        },
    )

    sentinel_dir = REPO_ROOT.parent / "sentinel-hermes"
    if str(sentinel_dir) not in sys.path:
        sys.path.insert(0, str(sentinel_dir))
    from mongo_derivative_store import MongoDerivativeStore

    store = MongoDerivativeStore(lot_size=65)
    doc = store.build_week_document(
        merged_db_path=str(db_path),
        strategies_dir=str(tmp_path / "strategies"),
        predictions_db=str(tmp_path / "missing_predictions.db"),
        track="weekly",
    )
    assert doc is not None
    assert doc["execution_mode"] == "PAPER"
    assert doc["manual_override_detected"] is False
    assert doc["target_exit_20pct"]["target_hit"] is True
    assert doc["target_exit_20pct"]["pnl_pct"] == 25.0
    assert doc["alpha_strategy"]["call_status"] == "ACTIVE"
    assert doc["alpha_strategy"]["final_pnl_points"] == 80.0


def test_live_single_manual_sell_zero_duplicate_and_surviving_leg_exit(tmp_path):
    """Manual CALL sell isolates live_execution while pure P&L ignores fill and only PUT sells."""
    snap_file, active_file, db_path, cycle_id, entry_ts = _seed_weekly_cycle(
        tmp_path, entry_status="FILLED", broker="upstox"
    )
    fake_redis = FakeRedis({"ORDERS_LIVE_TUE": "1"})

    # 1. Operator manually sells CALL at loss (₹120 vs ₹200 buy) on Upstox app
    with patch("scripts.auto_record_manual_exit.ACTIVE_SNAPSHOT_FILE", str(snap_file)), \
         patch("common.storage.ACTIVE_SNAPSHOT_FILE", str(snap_file)), \
         patch("common.unified_strategy_store.ACTIVE_STRATEGIES_JSON", str(active_file)), \
         patch("common.unified_strategy_store.get_mongodb_db", return_value=None):
        man_res = auto_record_manual_exit(
            track="5day_strategy",
            broker="upstox",
            strike=25000,
            option_type="CE",
            expiry_iso="2026-12-14",
            sell_price=120.0,
            sell_ts=entry_ts + 1800,
            sell_qty=65,
            redis_client=fake_redis,
        )

    assert man_res["success"] is True
    assert man_res["alpha_fsm_preserved"] is True

    snap_after_manual = load_active_snapshot(filepath=str(snap_file))
    assert snap_after_manual["live_execution"]["call_leg"]["status"] == "MANUAL_CLOSED"
    assert snap_after_manual["live_execution"]["put_leg"]["status"] == "OPEN"
    assert snap_after_manual["alpha_fsm"]["call_leg"]["status"] == "ACTIVE"
    assert snap_after_manual["status"] == "ongoing"

    # 2. Alpha FSM signals HARVEST on CALL -> pure telemetry recorded, zero Redis auth for CALL
    with patch("common.unified_strategy_store.ACTIVE_SNAPSHOT_FILE", str(snap_file)), \
         patch("common.unified_strategy_store.ACTIVE_STRATEGIES_JSON", str(active_file)), \
         patch("common.unified_strategy_store.get_mongodb_db", return_value=None), \
         patch("config.get_redis_client", return_value=fake_redis):
        ok = record_exit_signal_and_sync_mongo(
            track="5day_strategy",
            exit_category="alpha_fsm",
            signal_data={
                "symbol": "CALL ONLY EXIT",
                "simple_action": "CALL ONLY EXIT",
                "action_raw": "TAKE_PROFIT_CALL",
                "leg": "CALL",
                "timestamp": entry_ts + 3600,
                "call_status": "HARVESTED_CLOSED",
                "put_status": "ACTIVE",
                "realized_pnl_pts": 110.0,
            },
            filepath=str(active_file),
            redis_client=fake_redis,
        )
    assert ok is True
    assert fake_redis.get("fno:upstox:enabled:tue:2026-12-14:25000:CE") is None

    # 3. Pure strategy 20% target hits via cycle_pl_monitor (CE LTP=310, PE LTP=200 => +110/+27.5%)
    # Must record paper_target_exit and sell ONLY the surviving OPEN PUT leg at broker (never CE!)
    class FakeAdapter:
        def __init__(self):
            self.placed = []

        def fetch_positions(self, token):
            return [{"instrument_token": "TOK_PE", "trading_symbol": "NIFTY14DEC2625200PE", "quantity": 65}]

        def fetch_order_book(self, token):
            return [
                {"order_id": "MKT_PE_1", "status": "complete", "filled_quantity": 65, "average_price": 202.0}
            ]

        def fetch_ltp(self, token, tok, sym):
            return {"TOK_CE": 310.0, "TOK_PE": 200.0}.get(tok)

        def get_exit_product(self, pos):
            return "D"

        def place_exit_order_market(self, token, pos, qty, product=None, tag=None):
            self.placed.append((pos["instrument_token"], qty, tag))
            return {"success": True, "order_id": "MKT_PE_1"}

    fake_adapter = FakeAdapter()
    market_open_ist = datetime(2026, 12, 8, 12, 0, tzinfo=cpl.IST)
    with patch.object(cpl, "SQLITE_DIR", str(tmp_path / "strategies")), \
         patch.object(cpl, "_market_holiday_flag", return_value="no"), \
         patch("common.broker_adapters.get_broker_adapter", return_value=fake_adapter), \
         patch("common.entry_order_manager.get_broker_token", return_value="TOK_UPSTOX"), \
         patch("common.angelone_client.get_nifty_option_chain", return_value={"call": {"ltp": 310.0}, "put": {"ltp": 200.0}}), \
         patch("common.unified_strategy_store.broker_execution_lock") as mock_lock, \
         patch("scripts.auto_record_manual_exit.ACTIVE_SNAPSHOT_FILE", str(snap_file)), \
         patch("common.storage.ACTIVE_SNAPSHOT_FILE", str(snap_file)), \
         patch("common.unified_strategy_store.ACTIVE_STRATEGIES_JSON", str(active_file)), \
         patch("common.unified_strategy_store.get_mongodb_db", return_value=None), \
         patch("config.get_redis_client", return_value=fake_redis):
        mock_lock.return_value.__enter__.return_value = True
        res = cpl.run_profit_exit("tuesday", threshold_pct=20.0, execute=True, now=market_open_ist)

    assert res["action"] == "square_off_executed"
    assert len(fake_adapter.placed) == 1
    assert fake_adapter.placed[0][0] == "TOK_PE"
    assert fake_adapter.placed[0][1] == 65

    final_snap = load_active_snapshot(filepath=str(snap_file))
    assert final_snap["paper_target_exit"]["target_hit"] is True
    assert final_snap["live_execution"]["call_leg"]["status"] == "MANUAL_CLOSED"
    assert final_snap["live_execution"]["put_leg"]["status"] == "BOT_CLOSED"
    assert final_snap["alpha_fsm"]["call_leg"]["status"] == "ACTIVE"
    assert final_snap["alpha_fsm"]["put_leg"]["status"] == "ACTIVE"
    assert final_snap["status"] == "ongoing"


def test_live_both_legs_manual_sell_zero_orders_and_mongo_pure_pl(tmp_path):
    """When both legs are manually sold, zero broker sells happen and paper P&L continues."""
    snap_file, active_file, db_path, cycle_id, entry_ts = _seed_weekly_cycle(
        tmp_path, entry_status="FILLED", broker="upstox"
    )
    fake_redis = FakeRedis({"ORDERS_LIVE_TUE": "1"})

    with patch("scripts.auto_record_manual_exit.ACTIVE_SNAPSHOT_FILE", str(snap_file)), \
         patch("common.storage.ACTIVE_SNAPSHOT_FILE", str(snap_file)), \
         patch("common.unified_strategy_store.ACTIVE_STRATEGIES_JSON", str(active_file)), \
         patch("common.unified_strategy_store.get_mongodb_db", return_value=None):
        auto_record_manual_exit(
            track="5day_strategy", broker="upstox", strike=25000, option_type="CE",
            expiry_iso="2026-12-14", sell_price=110.0, sell_ts=entry_ts + 1200, sell_qty=65,
            redis_client=fake_redis,
        )
        auto_record_manual_exit(
            track="5day_strategy", broker="upstox", strike=25200, option_type="PE",
            expiry_iso="2026-12-14", sell_price=125.0, sell_ts=entry_ts + 1500, sell_qty=65,
            redis_client=fake_redis,
        )

    assert fake_redis.get("ORDERS_LIVE_TUE") == "0"
    snap = load_active_snapshot(filepath=str(snap_file))
    assert snap["status"] == "ongoing"
    assert is_live_leg_open(snap, "CE") is False
    assert is_live_leg_open(snap, "PE") is False

    # publish_exit_authorization_to_redis must refuse BOTH legs and keep ORDERS_LIVE_TUE == 0
    strat_data = json.loads(active_file.read_text(encoding="utf-8"))["5day_strategy"]
    with patch("common.unified_strategy_store.ACTIVE_SNAPSHOT_FILE", str(snap_file)):
        pub = publish_exit_authorization_to_redis(
            track="5day_strategy", call_exit=True, put_exit=True,
            strategy_data=strat_data, redis_client=fake_redis, broker="upstox",
        )
    assert pub == []
    assert fake_redis.get("ORDERS_LIVE_TUE") == "0"

    # cycle_pl_monitor triggers on PURE strategy (+30%) -> records paper_target_exit, zero broker sells!
    mock_view = MagicMock()
    mock_view.order_by_id.return_value = None
    mock_view.position_for.return_value = None
    mock_view.orders = []
    mock_view.ltp.return_value = None
    market_open_ist = datetime(2026, 12, 8, 14, 0, tzinfo=cpl.IST)
    with patch.object(cpl, "SQLITE_DIR", str(tmp_path / "strategies")), \
         patch.object(cpl, "_market_holiday_flag", return_value="no"), \
         patch.object(cpl, "BrokerView", return_value=mock_view), \
         patch("common.angelone_client.get_nifty_option_chain", return_value={"call": {"ltp": 320.0}, "put": {"ltp": 200.0}}), \
         patch.object(cpl, "_place_market_sell", side_effect=AssertionError("Must never place SELL when both legs manual closed")):
        res = cpl.run_profit_exit("tuesday", threshold_pct=20.0, execute=True, now=market_open_ist)

    assert res["action"] == "skipped_all_legs_already_closed"
    assert load_active_snapshot(filepath=str(snap_file))["paper_target_exit"]["target_hit"] is True
    assert load_active_snapshot(filepath=str(snap_file))["paper_target_exit"]["pnl_pct"] == 30.0

    # Pure strategy document in MongoDerivativeStore stays isolated from manual sell fills (110/125)
    insert_record(
        str(db_path),
        {
            "strategy_name": "nifty50_weekly_option_collector",
            "collection_timestamp": entry_ts + 7200,
            "collection_time_ist": "2026-12-08 14:00:00",
            "cycle_id": cycle_id,
            "week_start_date": "20261208",
            "expiry_date": "20261214",
            "nifty_ltp": 25200.0,
            "call_strike": 25000,
            "call_ltp": 320.0,
            "call_buy_price": 200.0,
            "put_strike": 25200,
            "put_ltp": 200.0,
            "put_buy_price": 200.0,
            "gainloss": 120.0,
            "fsm_state": "DUAL_LONG",
            "fsm_call_status": "ACTIVE",
            "fsm_put_status": "ACTIVE",
            "fsm_total_gainloss": 120.0,
            "fsm_roi_pct": 30.0,
        },
    )
    sentinel_dir = REPO_ROOT.parent / "sentinel-hermes"
    if str(sentinel_dir) not in sys.path:
        sys.path.insert(0, str(sentinel_dir))
    from mongo_derivative_store import MongoDerivativeStore

    doc = MongoDerivativeStore(lot_size=65).build_week_document(
        merged_db_path=str(db_path),
        strategies_dir=str(tmp_path / "strategies"),
        predictions_db=str(tmp_path / "missing_predictions.db"),
        track="weekly",
    )
    assert doc["execution_mode"] == "LIVE"
    assert doc["manual_override_detected"] is True
    assert doc["target_exit_20pct"]["target_hit"] is True
    assert doc["target_exit_20pct"]["pnl_pct"] == 30.0
    assert doc["alpha_strategy"]["final_pnl_points"] == 120.0
