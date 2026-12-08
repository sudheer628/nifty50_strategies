"""
Regression: a Tuesday cycle whose entry was PREFLIGHT_FAILED (rejected before any order was sent)
must be retried on a later collector tick. Entries that already placed or rolled back orders stay blocked.
"""
from contextlib import ExitStack
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

import strategies.weekly_option_collector as wc

TODAY = date(2026, 12, 8)


def _snapshot(entry_status: str) -> dict:
    return {
        "strategy_name": "nifty50_weekly_option_collector",
        "cycle_id": "CYCLE-TUE-20261208",
        "week_start_date": "20261208",
        "expiry_date": "20261215",
        "call_strike": 25900,
        "put_strike": 26000,
        "call_buy_price": None,
        "put_buy_price": None,
        "call_ref_ltp": 252.3,
        "put_ref_ltp": 200.7,
        "entry_status": entry_status,
        "broker": "kotak",
        "status": "ongoing",
        "alpha_fsm": None,
    }


@pytest.mark.parametrize(
    "entry_status, should_attempt_entry",
    [
        ("PREFLIGHT_FAILED", True),
        ("FILLED", False),
        ("FAILED_ROLLED_BACK", False),
    ],
)
def test_tuesday_collector_entry_retry_gate(tmp_path, entry_status, should_attempt_entry):
    gate = MagicMock(should_enter=True, deferred=False, status="ENTER", defer_reason="None",
                     iv_slope=None, vwap_distance=None, adx_14=None, opening_range=None)
    gate.to_dict.return_value = {"status": "ENTER"}
    contract = {"trading_symbol": "NIFTY15DEC2625900CE", "instrument_token": "52814", "product": "NRML"}

    with ExitStack() as st:
        st.enter_context(patch.object(wc, "_today_ist", return_value=TODAY))
        st.enter_context(patch.object(wc, "check_nse_holiday", return_value=False))
        st.enter_context(patch.object(wc, "is_strategy_closing_day", return_value=False))
        st.enter_context(patch.object(wc, "is_strategy_start_day", return_value=True))
        st.enter_context(patch.object(wc, "retry_pending_order_alerts"))
        st.enter_context(patch.object(wc, "update_active_fsm_state"))
        st.enter_context(patch.object(wc, "load_active_snapshot", return_value=_snapshot(entry_status)))
        st.enter_context(patch.object(wc, "save_active_snapshot"))
        st.enter_context(patch.object(wc, "insert_buy_snapshot"))
        st.enter_context(patch.object(wc, "_ensure_db", return_value=str(tmp_path / "weekly.db")))
        st.enter_context(patch.object(wc, "get_nifty_spot", return_value={"ltp": 25936.55, "open": 25885.15, "close": 25936.55}))
        st.enter_context(patch.object(wc, "get_nifty_option_chain", return_value={"call": {"ltp": 252.3}, "put": {"ltp": 200.7}}))
        st.enter_context(patch.object(wc, "evaluate_entry_gate", return_value=gate))
        st.enter_context(patch.object(wc, "dispatch_order_failure_with_retry", return_value=True))
        st.enter_context(patch("scripts.auto_record_manual_exit.reconcile_broker_positions_with_snapshot"))
        st.enter_context(patch("common.unified_strategy_store.ACTIVE_STRATEGIES_JSON", str(tmp_path / "active.json")))
        st.enter_context(patch("common.unified_strategy_store.sync_active_cycles_to_mongodb"))
        st.enter_context(patch("common.unified_strategy_store.reset_cycle_live_logs_in_mongodb"))
        st.enter_context(patch("config.get_broker_for_track", return_value="kotak"))
        st.enter_context(patch("config.get_config_bool", return_value=True))
        st.enter_context(patch("config.get_entry_qty_for_track", return_value=65))
        st.enter_context(patch("common.entry_order_manager.get_broker_token", return_value="kotak_live_tok"))
        st.enter_context(patch("common.kotak_neo_adapter.resolve_kotak_option_contract", return_value=contract))
        st.enter_context(patch("common.entry_order_manager.check_duplicate_entry_guard", return_value=(False, "Clean")))
        mock_exec = st.enter_context(patch("common.entry_order_manager.execute_paired_market_buy", return_value={
            "success": True, "status": "FILLED", "broker": "kotak",
            "call_buy_price": 250.0, "put_buy_price": 260.0,
            "call_order_id": "KTK1", "put_order_id": "KTK2",
        }))

        wc.collect_once(force_static=False, force_entry=False, dry_run=False, execute_buy=True)

    assert mock_exec.called is should_attempt_entry
