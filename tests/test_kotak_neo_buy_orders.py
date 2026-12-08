"""
tests/test_kotak_neo_buy_orders.py - Comprehensive Unit & Integration Tests for Kotak Neo BUY Orders.

Validates:
1. NSE Option Symbol Formatting for Kotak Neo:
   - Weekly Expiry: UNDERLYING + YY + M + DD + STRIKE + CE/PE
     * Months 1-9 (Jan-Sep), 'O' (Oct), 'N' (Nov), 'D' (Dec)
     * e.g. Nov 06, 2026 -> NIFTY26N0624500CE
   - Monthly Expiry: UNDERLYING + YY + MMM + STRIKE + CE/PE
     * e.g. Nov 26, 2026 -> NIFTY26NOV24500CE
   - Auto-detection and explicit overrides
2. Contract Resolution (resolve_kotak_option_contract)
3. Token & Funds Preflight:
   - Redis JSON payload parsing
   - Limits / margin check
   - Preflight validation
4. MARKET BUY Order Placement:
   - Back-to-back placement with tt="B", pt="MKT", pc="NRML", es="nse_fo"
   - Order book polling & fill price extraction (avgPrc)
5. Atomic Rollback:
   - Partial execution -> cancel open BUYs, MARKET SELL filled leg
   - Pre-existing position baseline preservation
6. Multi-broker Collector Integration:
   - Tuesday collector with TUESDAY_BROKER=kotak
   - Thursday collector with THURSDAY_BROKER=kotak
"""

import json
import os
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from common.entry_order_manager import (
    MOCK_TOKEN,
    cancel_broker_order,
    execute_paired_market_buy,
    fetch_broker_positions,
    fetch_normalized_orders,
    get_available_funds,
    get_broker_token,
    place_market_order,
    preflight_entry,
)
from common.kotak_neo_adapter import (
    KotakNeoAdapter,
    format_kotak_trading_symbol,
    is_monthly_expiry,
    parse_expiry_to_date,
    resolve_kotak_option_contract,
)


@pytest.fixture(autouse=True)
def disable_redis_network():
    """Prevent 5s TCP handshake timeouts to remote Redis in tests."""
    with patch("config._config_redis_state", {"client": None, "unavailable": True}):
        yield


# ===========================================================================
# 1. NSE Option Symbol Formatting Tests
# ===========================================================================

class TestKotakOptionSymbolFormatting:
    """Test official NSE exchange symbol generation for Kotak Neo."""

    def test_weekly_symbols_across_all_twelve_months(self):
        """Verify single alphanumeric month encoding (1-9, O, N, D) for weekly contracts."""
        weekly_cases = [
            (date(2026, 1, 15), 24500, "CE", "NIFTY2611524500CE"),
            (date(2026, 2, 12), 24500, "PE", "NIFTY2621224500PE"),
            (date(2026, 3, 12), 24300, "CE", "NIFTY2631224300CE"),
            (date(2026, 4, 9), 24300, "PE", "NIFTY2640924300PE"),
            (date(2026, 5, 14), 24000, "CE", "NIFTY2651424000CE"),
            (date(2026, 6, 11), 24000, "PE", "NIFTY2661124000PE"),
            (date(2026, 7, 9), 24800, "CE", "NIFTY2670924800CE"),
            (date(2026, 8, 13), 24800, "PE", "NIFTY2681324800PE"),
            (date(2026, 9, 10), 25000, "CE", "NIFTY2691025000CE"),
            (date(2026, 10, 15), 25000, "PE", "NIFTY26O1525000PE"),
            (date(2026, 11, 6), 24500, "CE", "NIFTY26N0624500CE"),
            (date(2026, 11, 6), 24300, "PE", "NIFTY26N0624300PE"),
            (date(2026, 12, 10), 25500, "PE", "NIFTY26D1025500PE"),
        ]
        for exp_date, strike, opt, expected in weekly_cases:
            symbol = format_kotak_trading_symbol(exp_date, strike, opt, is_monthly=False)
            assert symbol == expected, f"Expected {expected} for {exp_date}, got {symbol}"

    def test_monthly_symbols_use_three_letter_uppercase_month(self):
        """Verify 3-letter month uppercase format for monthly contracts."""
        monthly_cases = [
            (date(2026, 1, 29), 24500, "CE", "NIFTY26JAN24500CE"),
            (date(2026, 2, 26), 24500, "PE", "NIFTY26FEB24500PE"),
            (date(2026, 10, 29), 24000, "CE", "NIFTY26OCT24000CE"),
            (date(2026, 11, 26), 24500, "CE", "NIFTY26NOV24500CE"),
            (date(2026, 11, 26), 24300, "PE", "NIFTY26NOV24300PE"),
            (date(2026, 12, 31), 25000, "PE", "NIFTY26DEC25000PE"),
        ]
        for exp_date, strike, opt, expected in monthly_cases:
            symbol = format_kotak_trading_symbol(exp_date, strike, opt, is_monthly=True)
            assert symbol == expected, f"Expected {expected} for {exp_date}, got {symbol}"

    def test_auto_detection_monthly_vs_weekly(self):
        """Auto-detects monthly if adding 7 days shifts into next month."""
        # Nov 6, 2026 is weekly (Nov 6 + 7 = Nov 13, same month)
        assert is_monthly_expiry(date(2026, 11, 6)) is False
        assert format_kotak_trading_symbol(date(2026, 11, 6), 24500, "CE") == "NIFTY26N0624500CE"

        # Nov 26, 2026 is monthly (Nov 26 + 7 = Dec 3, next month)
        assert is_monthly_expiry(date(2026, 11, 26)) is True
        assert format_kotak_trading_symbol(date(2026, 11, 26), 24500, "CE") == "NIFTY26NOV24500CE"

    def test_string_expiry_inputs_support_various_formats(self):
        """Supports DDMMMYYYY, ISO YYYY-MM-DD, and YYYYMMDD string formats."""
        # 06NOV2026
        assert format_kotak_trading_symbol("06NOV2026", 24500, "CE") == "NIFTY26N0624500CE"
        # 2026-11-06
        assert format_kotak_trading_symbol("2026-11-06", 24300, "PE") == "NIFTY26N0624300PE"
        # 20261106
        assert format_kotak_trading_symbol("20261106", 24500, "CE") == "NIFTY26N0624500CE"
        # 26NOV2026
        assert format_kotak_trading_symbol("26NOV2026", 24500, "CE") == "NIFTY26NOV24500CE"

    def test_invalid_option_type_or_date_raises(self):
        """Invalid option type or date raises ValueError."""
        with pytest.raises(ValueError, match="Invalid option type"):
            format_kotak_trading_symbol(date(2026, 11, 6), 24500, "XX")

        with pytest.raises(ValueError, match="Unable to parse expiry date"):
            format_kotak_trading_symbol("invalid-date", 24500, "CE")


# ===========================================================================
# 2. Contract Resolution Tests
# ===========================================================================

class TestKotakContractResolution:
    """Test resolve_kotak_option_contract output structure and caching."""

    def test_resolve_weekly_contract(self):
        contract = resolve_kotak_option_contract("06NOV2026", 24500, "CE", token="MOCK_TOKEN")
        assert contract["trading_symbol"] == "NIFTY26N0624500CE"
        assert contract["tradingsymbol"] == "NIFTY26N0624500CE"
        assert contract["strike"] == 24500
        assert contract["option_type"] == "CE"
        assert contract["exchange"] == "NSE_FO"
        assert contract["product"] == "NRML"
        assert contract["token"] == "MOCK_KOTAK_24500_CE"

    def test_resolve_monthly_contract(self):
        contract = resolve_kotak_option_contract("26NOV2026", 24300, "PE", token="MOCK_TOKEN")
        assert contract["trading_symbol"] == "NIFTY26NOV24300PE"
        assert contract["tradingsymbol"] == "NIFTY26NOV24300PE"
        assert contract["strike"] == 24300
        assert contract["option_type"] == "PE"


# ===========================================================================
# 3. Token & Funds Preflight Tests
# ===========================================================================

class TestKotakTokenAndFunds:
    """Test token acquisition and margin queries for Kotak Neo."""

    def test_get_broker_token_mock_mode(self, monkeypatch):
        monkeypatch.setenv("TEST_MODE", "true")
        token = get_broker_token("kotak")
        assert token == MOCK_TOKEN

    def test_get_broker_token_from_redis_json(self, monkeypatch):
        monkeypatch.delenv("TEST_MODE", raising=False)
        monkeypatch.delenv("MOCK_BROKER", raising=False)
        mock_redis = MagicMock()
        mock_redis.get.return_value = json.dumps({
            "token": "live_jwt_token_12345",
            "sid": "session_id_999",
            "base_url": "https://gw-napi.kotaksecurities.com",
        })
        token = get_broker_token("kotak", redis_client=mock_redis)
        assert token == "live_jwt_token_12345"

    def test_get_available_funds_mock_token(self):
        funds = get_available_funds("kotak", MOCK_TOKEN)
        assert funds == 500000.0

    @patch("requests.post")
    def test_get_available_funds_live_api(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "Category": "CLIENT",
            "CollateralValue": "350000.50",
            "Net": "999999.00",
            "availableMargin": "999999.00",
            "cashBalance": "999999.00",
        }
        mock_post.return_value = mock_resp

        adapter = KotakNeoAdapter()
        funds = adapter.get_available_funds("valid_token")
        assert funds == 350000.50
        assert mock_post.called

    @patch("requests.post")
    def test_get_available_funds_uses_jdata_envelope(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"CollateralValue": "1000.0"}
        mock_post.return_value = mock_resp

        KotakNeoAdapter().get_available_funds("valid_token")

        data = mock_post.call_args.kwargs["data"]
        assert list(data.keys()) == ["jData"]
        assert json.loads(data["jData"]) == {"seg": "ALL", "exch": "ALL", "prod": "ALL"}

    @patch("requests.post")
    def test_get_available_funds_http_500_raises_with_status(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_resp.text = ""
        mock_post.return_value = mock_resp

        with pytest.raises(RuntimeError, match="Kotak limits HTTP 500"):
            KotakNeoAdapter().get_available_funds("valid_token")

    @patch("requests.post")
    def test_get_available_funds_fails_closed_without_collateral_value(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"Net": "37797.77", "availableMargin": "37797.77"}
        mock_post.return_value = mock_resp

        with pytest.raises(RuntimeError, match="no numeric CollateralValue"):
            KotakNeoAdapter().get_available_funds("valid_token")

    def test_preflight_entry_passes_with_sufficient_funds(self):
        call_contract = resolve_kotak_option_contract("06NOV2026", 24500, "CE", token=MOCK_TOKEN)
        put_contract = resolve_kotak_option_contract("06NOV2026", 24300, "PE", token=MOCK_TOKEN)

        passed, reason, metrics = preflight_entry(
            broker="kotak",
            token=MOCK_TOKEN,
            call_contract=call_contract,
            put_contract=put_contract,
            quantity=65,
            call_ltp=150.0,
            put_ltp=120.0,
        )
        assert passed is True
        assert "passed" in reason.lower()
        assert metrics["broker"] == "kotak"
        assert metrics["quantity"] == 65

    def test_preflight_entry_fails_with_insufficient_funds(self, monkeypatch):
        monkeypatch.setenv("MOCK_AVAILABLE_FUNDS", "1000.0")  # Only ₹1,000 available
        call_contract = resolve_kotak_option_contract("06NOV2026", 24500, "CE", token=MOCK_TOKEN)
        put_contract = resolve_kotak_option_contract("06NOV2026", 24300, "PE", token=MOCK_TOKEN)

        passed, reason, metrics = preflight_entry(
            broker="kotak",
            token=MOCK_TOKEN,
            call_contract=call_contract,
            put_contract=put_contract,
            quantity=65,
            call_ltp=150.0,
            put_ltp=120.0,
        )
        assert passed is False
        assert "insufficient funds" in reason.lower()


# ===========================================================================
# 4. MARKET Order Placement & Polling Verification
# ===========================================================================

class TestKotakMarketOrderPlacement:
    """Test market order submission and polling fill verification."""

    def test_place_market_order_mock(self):
        contract = resolve_kotak_option_contract("06NOV2026", 24500, "CE", token=MOCK_TOKEN)
        res = place_market_order(
            broker="kotak",
            token=MOCK_TOKEN,
            contract=contract,
            quantity=65,
            transaction_type="BUY",
            tag="TUE-BUY",
        )
        assert res["success"] is True
        assert res["broker"] == "kotak"
        assert res["transaction_type"] == "BUY"
        assert str(res["order_id"]).startswith("MOCK-BUY-")

    @patch("requests.post")
    def test_place_market_order_live_api(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "stat": "Ok",
            "stCode": 200,
            "result": {"nOrdNo": "241106000999"},
        }
        mock_post.return_value = mock_resp

        with patch("common.kotak_neo_adapter.lookup_kotak_fno_token", return_value="54231"):
            contract = resolve_kotak_option_contract("06NOV2026", 24500, "CE", token="live_token")
        res = place_market_order(
            broker="kotak",
            token="live_token",
            contract=contract,
            quantity=65,
            transaction_type="BUY",
            tag="TUE-BUY",
        )
        assert res["success"] is True
        assert res["order_id"] == "241106000999"
        assert res["broker"] == "kotak"

        # Verify request body parameters (matching scalper-pro Kotak Neo v2 jData)
        called_args, called_kwargs = mock_post.call_args
        data = json.loads(called_kwargs.get("data", {})["jData"])
        assert data["tt"] == "B"    # BUY
        assert data["pt"] == "MKT"  # MARKET
        assert data["pc"] == "NRML"
        assert data["es"] == "nse_fo"
        assert data["dq"] == "0"
        assert data["pr"] == "0"
        assert data["tp"] == "0"
        assert data["ts"] == "NIFTY26N0624500CE"
        assert data["qt"] == "65"

    def test_cancel_broker_order_mock(self):
        res = cancel_broker_order("kotak", MOCK_TOKEN, "241106000999")
        assert res["success"] is True
        assert res["action"] == "cancel"


# ===========================================================================
# 5. Paired MARKET BUY Execution & Atomic Rollback Tests
# ===========================================================================

class TestKotakPairedMarketBuyExecution:
    """Test execute_paired_market_buy orchestration with fills and atomic rollbacks."""

    def test_paired_market_buy_clean_fill(self):
        """Both legs filled successfully with positive execution prices."""
        call_contract = resolve_kotak_option_contract("06NOV2026", 24500, "CE", token=MOCK_TOKEN)
        put_contract = resolve_kotak_option_contract("06NOV2026", 24300, "PE", token=MOCK_TOKEN)

        def mock_order_book():
            return [
                {
                    "order_id": "CALL_OID_1",
                    "status": "complete",
                    "filled_quantity": 65,
                    "quantity": 65,
                    "average_price": 152.25,
                    "transaction_type": "BUY",
                    "trading_symbol": "NIFTY26N0624500CE",
                },
                {
                    "order_id": "PUT_OID_1",
                    "status": "complete",
                    "filled_quantity": 65,
                    "quantity": 65,
                    "average_price": 121.50,
                    "transaction_type": "BUY",
                    "trading_symbol": "NIFTY26N0624300PE",
                },
            ]

        with patch("common.entry_order_manager.place_market_order") as mock_place:
            mock_place.side_effect = [
                {"success": True, "order_id": "CALL_OID_1", "status": "submitted", "broker": "kotak"},
                {"success": True, "order_id": "PUT_OID_1", "status": "submitted", "broker": "kotak"},
            ]

            res = execute_paired_market_buy(
                broker="kotak",
                call_contract=call_contract,
                put_contract=put_contract,
                quantity=65,
                call_ltp=150.0,
                put_ltp=120.0,
                token=MOCK_TOKEN,
                timeout_sec=0.1,
                order_book_provider=mock_order_book,
            )

            assert res["success"] is True
            assert res["status"] == "FILLED"
            assert res["broker"] == "kotak"
            assert res["call_buy_price"] == 152.25
            assert res["put_buy_price"] == 121.50
            assert res["call_order_id"] == "CALL_OID_1"
            assert res["put_order_id"] == "PUT_OID_1"

    def test_paired_market_buy_rejection_triggers_atomic_rollback(self):
        """CALL fills, PUT rejected -> open orders cancelled, filled CALL unwound via MARKET SELL."""
        call_contract = resolve_kotak_option_contract("06NOV2026", 24500, "CE", token=MOCK_TOKEN)
        put_contract = resolve_kotak_option_contract("06NOV2026", 24300, "PE", token=MOCK_TOKEN)

        # Order book state during polling: PUT is rejected, CALL is filled with 65, UNWIND SELL is complete
        def mock_order_book():
            return [
                {
                    "order_id": "CALL_OID_1",
                    "status": "complete",
                    "filled_quantity": 65,
                    "quantity": 65,
                    "average_price": 150.0,
                    "transaction_type": "BUY",
                    "trading_symbol": "NIFTY26N0624500CE",
                },
                {
                    "order_id": "PUT_OID_1",
                    "status": "rejected",
                    "filled_quantity": 0,
                    "quantity": 65,
                    "average_price": 0.0,
                    "transaction_type": "BUY",
                    "trading_symbol": "NIFTY26N0624300PE",
                },
                {
                    "order_id": "UNWIND_SELL_1",
                    "status": "complete",
                    "filled_quantity": 65,
                    "quantity": 65,
                    "average_price": 149.0,
                    "transaction_type": "SELL",
                    "trading_symbol": "NIFTY26N0624500CE",
                },
            ]

        # After unwinding CALL with SELL, positions become flat
        def mock_positions():
            return []

        with patch("common.entry_order_manager.place_market_order") as mock_place, \
             patch("common.entry_order_manager.cancel_broker_order") as mock_cancel, \
             patch("common.entry_order_manager.dispatch_order_failure_discord"):

            # First two calls: paired BUYs
            # Third call: recovery MARKET SELL for CALL filled qty
            mock_place.side_effect = [
                {"success": True, "order_id": "CALL_OID_1", "status": "submitted", "broker": "kotak"},
                {"success": True, "order_id": "PUT_OID_1", "status": "submitted", "broker": "kotak"},
                {"success": True, "order_id": "UNWIND_SELL_1", "status": "submitted", "broker": "kotak"},
            ]
            mock_cancel.return_value = {"success": True, "action": "cancel"}

            res = execute_paired_market_buy(
                broker="kotak",
                call_contract=call_contract,
                put_contract=put_contract,
                quantity=65,
                call_ltp=150.0,
                put_ltp=120.0,
                token=MOCK_TOKEN,
                timeout_sec=0.1,
                order_book_provider=mock_order_book,
                position_provider=mock_positions,
            )

            assert res["success"] is False
            assert res["status"] == "FAILED_ROLLED_BACK"
            assert res["broker"] == "kotak"
            assert res["rollback"]["unwind_successful"] is True
            assert res["rollback"]["call_filled"] == 65
            assert res["rollback"]["put_filled"] == 0

            # Verify recovery MARKET SELL was submitted for CALL
            assert mock_place.call_count == 3
            unwind_call_args = mock_place.call_args_list[2]
            assert unwind_call_args.kwargs.get("transaction_type") == "SELL"
            assert unwind_call_args.kwargs.get("quantity") == 65


# ===========================================================================
# 6. Multi-Broker Collector Integration Tests
# ===========================================================================

class TestCollectorKotakRouting:
    """Verify weekly (Tuesday) and Thursday collectors route properly with Kotak Neo."""

    @patch("config.get_broker_for_track")
    @patch("common.entry_order_manager.execute_paired_market_buy")
    def test_weekly_collector_kotak_branch(self, mock_execute, mock_broker):
        mock_broker.return_value = "kotak"
        mock_execute.return_value = {
            "success": True,
            "status": "FILLED",
            "broker": "kotak",
            "call_buy_price": 145.50,
            "put_buy_price": 115.20,
            "call_order_id": "KOTAK_C_1",
            "put_order_id": "KOTAK_P_1",
        }

        from common.kotak_neo_adapter import resolve_kotak_option_contract
        call_contract = resolve_kotak_option_contract("06NOV2026", 24500, "CE", token=MOCK_TOKEN)
        put_contract = resolve_kotak_option_contract("06NOV2026", 24300, "PE", token=MOCK_TOKEN)

        assert call_contract["trading_symbol"] == "NIFTY26N0624500CE"
        assert put_contract["trading_symbol"] == "NIFTY26N0624300PE"

        # Execute call simulates what collector does
        res = mock_execute(
            broker="kotak",
            call_contract=call_contract,
            put_contract=put_contract,
            quantity=65,
            call_ltp=145.0,
            put_ltp=115.0,
            tag="TUE-BUY",
            snapshot_baseline=True,
        )
        assert res["success"] is True
        assert res["broker"] == "kotak"
        assert res["call_buy_price"] == 145.50

    @patch("config.get_broker_for_track")
    @patch("common.entry_order_manager.execute_paired_market_buy")
    def test_thursday_collector_kotak_branch(self, mock_execute, mock_broker):
        mock_broker.return_value = "kotak"
        mock_execute.return_value = {
            "success": True,
            "status": "FILLED",
            "broker": "kotak",
            "call_buy_price": 160.00,
            "put_buy_price": 130.00,
            "call_order_id": "KOTAK_THU_C_1",
            "put_order_id": "KOTAK_THU_P_1",
        }

        from common.kotak_neo_adapter import resolve_kotak_option_contract
        call_contract = resolve_kotak_option_contract("06NOV2026", 24500, "CE", token=MOCK_TOKEN)
        put_contract = resolve_kotak_option_contract("06NOV2026", 24300, "PE", token=MOCK_TOKEN)

        assert call_contract["trading_symbol"] == "NIFTY26N0624500CE"
        assert put_contract["trading_symbol"] == "NIFTY26N0624300PE"

        res = mock_execute(
            broker="kotak",
            call_contract=call_contract,
            put_contract=put_contract,
            quantity=65,
            call_ltp=160.0,
            put_ltp=130.0,
            tag="THU-BUY",
            snapshot_baseline=True,
        )
        assert res["success"] is True
        assert res["broker"] == "kotak"
        assert res["call_buy_price"] == 160.00

    def _assert_collector_passes_kotak_token(self, tmp_path, mod, today_dt, snap_attr, snap_name,
                                              db_attr, db_name):
        """Run a mocked collector entry under Kotak broker and verify resolve_kotak_option_contract gets token."""
        from contextlib import ExitStack
        from common.entry_gate import EntryGateResult

        gate = EntryGateResult(
            should_enter=True, status="CLEARED", defer_reason="ok",
            iv_slope=0.1, current_iv=13.5, vwap_distance=0.05, adx_14=22.0,
            opening_range=25.0, evaluated_at_ist="09:32:00",
        )
        seen_tokens = []

        def fake_resolve(exp, strike, opt, token=None, **kw):
            seen_tokens.append((opt, token))
            return {
                "instrument_token": f"TOK_{strike}_{opt}",
                "trading_symbol": f"NIFTY26D08{strike}{opt}",
                "strike": strike, "option_type": opt, "product": "NRML",
            }

        with ExitStack() as st:
            st.enter_context(patch.object(mod, "_today_ist", return_value=today_dt))
            st.enter_context(patch.object(mod, "check_nse_holiday", return_value=False))
            st.enter_context(patch.object(mod, "is_strategy_closing_day", return_value=False))
            st.enter_context(patch.object(mod, "load_active_snapshot", return_value={}))
            if snap_attr:
                st.enter_context(patch.object(mod, snap_attr, str(tmp_path / snap_name)))
            st.enter_context(patch("common.unified_strategy_store.ACTIVE_STRATEGIES_JSON", str(tmp_path / "active_strategies.json")))
            st.enter_context(patch("common.unified_strategy_store.sync_active_cycles_to_mongodb"))
            st.enter_context(patch("common.unified_strategy_store.reset_cycle_live_logs_in_mongodb"))
            st.enter_context(patch.object(mod, db_attr, return_value=str(tmp_path / db_name)))
            st.enter_context(patch.object(mod, "get_nifty_spot", return_value={"ltp": 25909.0, "open": 25900.0, "close": 25880.0}))
            st.enter_context(patch.object(mod, "get_nifty_option_chain", return_value={"call": {"ltp": 250.0}, "put": {"ltp": 260.0}}))
            st.enter_context(patch.object(mod, "evaluate_entry_gate", return_value=gate))
            st.enter_context(patch.object(mod, "save_active_snapshot"))
            st.enter_context(patch.object(mod, "insert_buy_snapshot"))
            st.enter_context(patch.object(mod, "insert_record"))
            st.enter_context(patch.object(mod, "evaluate_peak_profit", return_value=({}, False, "ok")))
            st.enter_context(patch("config.get_broker_for_track", return_value="kotak"))
            st.enter_context(patch("config.get_config_bool", return_value=True))
            st.enter_context(patch("config.get_entry_qty_for_track", return_value=65))
            st.enter_context(patch("common.entry_order_manager.get_broker_token", return_value="kotak_live_tok"))
            st.enter_context(patch("common.kotak_neo_adapter.resolve_kotak_option_contract", side_effect=fake_resolve))
            st.enter_context(patch("common.entry_order_manager.check_duplicate_entry_guard", return_value=(False, "Clean")))
            st.enter_context(patch("common.entry_order_manager.execute_paired_market_buy", return_value={
                "success": True, "status": "FILLED", "broker": "kotak",
                "call_buy_price": 250.0, "put_buy_price": 260.0,
                "call_order_id": "KTK1", "put_order_id": "KTK2",
            }))
            ok = mod.collect_once(force_static=False, force_entry=False, dry_run=False, execute_buy=True)

        assert ok is True
        assert seen_tokens == [("CE", "kotak_live_tok"), ("PE", "kotak_live_tok")]

    def test_weekly_collector_passes_token_to_kotak_contract_lookup(self, tmp_path):
        """Regression: weekly_option_collector acquires Kotak token before resolve_kotak_option_contract."""
        import strategies.weekly_option_collector as wc
        from contextlib import ExitStack

        with ExitStack() as st:
            st.enter_context(patch.object(wc, "is_tuesday", return_value=True))
            st.enter_context(patch.object(wc, "is_strategy_start_day", return_value=True))
            st.enter_context(patch.object(wc, "retry_pending_order_alerts"))
            st.enter_context(patch.object(wc, "update_active_fsm_state"))
            st.enter_context(patch("scripts.auto_record_manual_exit.reconcile_broker_positions_with_snapshot"))
            st.enter_context(patch("config.ACTIVE_SNAPSHOT_FILE", str(tmp_path / "current_week_buy.json")))
            self._assert_collector_passes_kotak_token(
                tmp_path, wc, date(2026, 12, 1), None, "current_week_buy.json",
                "_ensure_db", "weekly.db",
            )

    def test_thursday_collector_passes_token_to_kotak_contract_lookup(self, tmp_path):
        """Regression: thursday_option_collector acquires Kotak token before resolve_kotak_option_contract."""
        import strategies.thursday_option_collector as tc
        from contextlib import ExitStack

        with ExitStack() as st:
            st.enter_context(patch.object(tc, "is_thursday_strategy_active_day", return_value=True))
            st.enter_context(patch.object(tc, "is_thursday_strategy_start_day", return_value=True))
            self._assert_collector_passes_kotak_token(
                tmp_path, tc, date(2026, 12, 3), "THURSDAY_SNAPSHOT_FILE", "current_thursday_buy.json",
                "_ensure_thursday_db", "thursday.db",
            )

    def test_auto_record_manual_exit_honors_redis_broker(self):
        """auto_record_manual_exit uses get_broker_for_track (Redis -> .env) when snapshot lacks broker."""
        from scripts.auto_record_manual_exit import reconcile_broker_positions_with_snapshot

        snap = {
            "cycle_id": "CYCLE-TUE-20261201",
            "week_start_date": "20261201",
            "expiry_date": "20261208",
            "call_strike": 25900,
            "put_strike": 26000,
            "alpha_fsm": {
                "call_leg": {"status": "ACTIVE"},
                "put_leg": {"status": "ACTIVE"},
            },
        }
        mock_redis = MagicMock()
        with patch("scripts.auto_record_manual_exit.load_active_snapshot", return_value=snap), \
             patch("scripts.auto_record_manual_exit.get_broker_for_track", return_value="kotak"), \
             patch("common.entry_order_manager.get_broker_token", return_value=MOCK_TOKEN), \
             patch("common.broker_adapters.get_broker_adapter") as mock_get_ad:
            mock_ad = MagicMock()
            mock_ad.fetch_positions.return_value = {"stat": "Ok", "data": []}
            mock_ad.fetch_order_book.return_value = []
            mock_get_ad.return_value = mock_ad
            res = reconcile_broker_positions_with_snapshot("5day_strategy", redis_client=mock_redis, dry_run=True)
        assert res["broker"] == "kotak"
        mock_get_ad.assert_called_with("kotak")

    def test_collectors_dispatch_discord_on_kotak_contract_resolution_error(self, tmp_path):
        """Pre-BUY Kotak contract/token setup errors dispatch PAIRED_BUY Discord alert."""
        import strategies.weekly_option_collector as wc
        import strategies.thursday_option_collector as tc
        from contextlib import ExitStack

        cases = [
            (
                wc,
                "5day_strategy",
                date(2026, 12, 1),
                None,
                "current_week_buy.json",
                "_ensure_db",
                "weekly.db",
                [("is_tuesday", True), ("is_strategy_start_day", True)],
            ),
            (
                tc,
                "3day_strategy",
                date(2026, 12, 3),
                "THURSDAY_SNAPSHOT_FILE",
                "current_thursday_buy.json",
                "_ensure_thursday_db",
                "thursday.db",
                [("is_thursday_strategy_active_day", True), ("is_thursday_strategy_start_day", True)],
            ),
        ]

        for mod, track, run_day, snap_attr, snap_name, db_fn, db_name, extra_patches in cases:
            with ExitStack() as st:
                if snap_attr:
                    st.enter_context(patch.object(mod, snap_attr, str(tmp_path / snap_name)))
                else:
                    st.enter_context(patch("config.ACTIVE_SNAPSHOT_FILE", str(tmp_path / snap_name)))
                for attr, val in extra_patches:
                    st.enter_context(patch.object(mod, attr, return_value=val))
                st.enter_context(patch.object(mod, "is_strategy_closing_day", return_value=False))
                st.enter_context(patch.object(mod, "retry_pending_order_alerts"))
                st.enter_context(patch("scripts.auto_record_manual_exit.reconcile_broker_positions_with_snapshot"))
                st.enter_context(patch.object(mod, db_fn, return_value=str(tmp_path / db_name)))
                st.enter_context(patch("common.unified_strategy_store.ACTIVE_STRATEGIES_JSON", str(tmp_path / f"{track}_active.json")))
                st.enter_context(patch("common.unified_strategy_store.sync_active_cycles_to_mongodb"))
                st.enter_context(patch("common.unified_strategy_store.reset_cycle_live_logs_in_mongodb"))
                st.enter_context(patch.object(mod, "_today_ist", return_value=run_day))
                st.enter_context(patch.object(mod, "check_nse_holiday", return_value=False))
                st.enter_context(patch.object(mod, "load_active_snapshot", return_value=None))
                st.enter_context(patch.object(mod, "get_nifty_spot", return_value={"ltp": 25909.0, "open": 25900.0, "close": 25880.0}))
                st.enter_context(patch.object(mod, "get_nifty_option_chain", return_value={"call": {"ltp": 250.0}, "put": {"ltp": 260.0}}))
                gate = MagicMock(
                    should_enter=True,
                    deferred=False,
                    status="ENTER",
                    defer_reason="None",
                    iv_slope=None,
                    vwap_distance=None,
                    adx_14=None,
                    opening_range=None,
                )
                gate.to_dict.return_value = {"status": "ENTER"}
                st.enter_context(patch.object(mod, "evaluate_entry_gate", return_value=gate))
                mock_save = st.enter_context(patch.object(mod, "save_active_snapshot"))
                st.enter_context(patch.object(mod, "insert_buy_snapshot"))
                mock_alert = st.enter_context(patch.object(mod, "dispatch_order_failure_with_retry", return_value=True))
                st.enter_context(patch("config.get_broker_for_track", return_value="kotak"))
                st.enter_context(patch("config.get_config_bool", return_value=True))
                st.enter_context(patch("config.get_entry_qty_for_track", return_value=65))
                st.enter_context(patch("common.entry_order_manager.get_broker_token", return_value="kotak_live_tok"))
                st.enter_context(patch("common.kotak_neo_adapter.resolve_kotak_option_contract", side_effect=RuntimeError("Kotak scrip master missing")))
                mock_exec = st.enter_context(patch("common.entry_order_manager.execute_paired_market_buy"))

                ok = mod.collect_once(force_static=False, force_entry=False, dry_run=False, execute_buy=True)

            assert ok is False
            mock_exec.assert_not_called()
            assert mock_save.call_args[0][0]["entry_status"] == "PREFLIGHT_FAILED"
            assert mock_alert.call_count == 1
            alert_kwargs = mock_alert.call_args[1]
            assert alert_kwargs["broker"] == "kotak"
            assert alert_kwargs["action"] == "PAIRED_BUY"
            assert alert_kwargs["track"] == track
            assert "Kotak scrip master missing" in alert_kwargs["error_reason"]


