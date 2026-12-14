"""Comprehensive unit & mocked integration tests for the Sahi broker integration."""

import importlib.util
import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from common.broker_adapters import (
    OPEN_ORDER_STATUSES,
    contract_match_status,
    get_broker_adapter,
    parse_positions,
    parse_tradingsymbol,
)
from common.entry_order_manager import (
    MOCK_TOKEN,
    cancel_broker_order,
    check_duplicate_entry_guard,
    execute_paired_market_buy,
    fetch_normalized_orders,
    get_available_funds,
    get_broker_token,
    preflight_entry,
    resolve_live_buy_contracts,
)
from common.sahi_adapter import (
    SAHI_PRODUCT_CARRYFORWARD,
    SahiAdapter,
    _SAHI_CONTRACT_CACHE,
    resolve_sahi_option_contract,
)
from config import SUPPORTED_BROKERS, get_broker_for_track


def _load_script_module(name: str, filename: str):
    path = os.path.join(_REPO_ROOT, "scripts", filename)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class SahiTimeoutException(Exception):
    status = None


class SahiValidationException(Exception):
    status = 422


SAMPLE_INSTRUMENTS = [
    {"id": 1001, "symbol": "", "company_name": "NIFTY 50", "instrument_type": "IDX", "segment": "NSE"},
    {
        "id": 91001,
        "symbol": "NIFTY29DEC26C24500",
        "underlying_symbol": "NIFTY",
        "segment": "NFO",
        "instrument_type": "OPTIDX",
        "option_type": "CE",
        "expiry_date": "29-12-2026",
        "strike_price": "24500.00",
        "lot_size": 65,
        "tick_size": "0.05",
        "freeze_quantity": 1800,
    },
    {
        "id": 91002,
        "symbol": "NIFTY29DEC26P24600",
        "underlying_symbol": "NIFTY",
        "segment": "NFO",
        "instrument_type": "OPTIDX",
        "option_type": "PE",
        "expiry_date": "29-12-2026",
        "strike_price": "24600.00",
        "lot_size": 65,
        "tick_size": "0.05",
        "freeze_quantity": 1800,
    },
]


def _make_fake_sahi_api():
    api = MagicMock()
    by_id = {row["id"]: row for row in SAMPLE_INSTRUMENTS}
    by_sym = {row["symbol"]: [row] for row in SAMPLE_INSTRUMENTS if row.get("symbol")}
    api.get_instruments.return_value = list(SAMPLE_INSTRUMENTS)
    api.get_instrument_by_id.side_effect = lambda iid: by_id.get(iid)
    api.get_instruments_by_symbol.side_effect = lambda sym, seg=None: by_sym.get(sym, [])
    return api


@pytest.fixture(autouse=True)
def _clear_sahi_cache():
    _SAHI_CONTRACT_CACHE.clear()
    yield
    _SAHI_CONTRACT_CACHE.clear()


def test_supported_brokers_includes_sahi():
    assert "sahi" in SUPPORTED_BROKERS
    adapter = get_broker_adapter("sahi")
    assert isinstance(adapter, SahiAdapter)
    assert adapter.name == "sahi"


def test_parse_sahi_option_symbols_and_contract_matching():
    ce = parse_tradingsymbol("NIFTY29DEC26C24500")
    pe = parse_tradingsymbol("NIFTY27OCT26P25000")
    assert ce == {
        "underlying": "NIFTY",
        "expiry": "29DEC26",
        "strike": "24500",
        "option_type": "CE",
        "raw": "NIFTY29DEC26C24500",
    }
    assert pe["option_type"] == "PE"
    assert pe["strike"] == "25000"
    assert contract_match_status("NIFTY29DEC26C24500", 24500, "CE", "2026-12-29") is True
    assert contract_match_status("NIFTY29DEC26C24500", 24500, "PE", "2026-12-29") is False


def test_get_access_token_from_redis_respects_validity_flag():
    mock_redis = MagicMock()
    mock_redis.get.side_effect = lambda k: {
        "is_valid_sahi_token": "yes",
        "sahi_access_token": "ey_sahi_live_tok",
    }.get(k)

    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("TEST_MODE", None)
        os.environ.pop("MOCK_BROKER", None)
        assert SahiAdapter().get_access_token(redis_client=mock_redis) == "ey_sahi_live_tok"
        assert get_broker_token("sahi", redis_client=mock_redis) == "ey_sahi_live_tok"

    bad_redis = MagicMock()
    bad_redis.get.side_effect = lambda k: {
        "is_valid_sahi_token": "no",
        "sahi_access_token": "stale_tok",
    }.get(k)
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("SAHI_ACCESS_TOKEN", None)
        os.environ.pop("sahi_access_token", None)
        with pytest.raises(RuntimeError, match="No access token found for Sahi"):
            SahiAdapter().get_access_token(redis_client=bad_redis)


def test_resolve_sahi_option_contract_from_scrip_master():
    fake_api = _make_fake_sahi_api()
    with patch("common.sahi_adapter._create_sahi_client", return_value=fake_api):
        ce = resolve_sahi_option_contract("29DEC2026", 24500, "CE", token="tok_live")
        pe = resolve_sahi_option_contract("29DEC2026", 24600, "PE", token="tok_live")

    assert ce["symbol"] == "NIFTY29DEC26C24500"
    assert ce["instrument_token"] == "91001"
    assert ce["product"] == SAHI_PRODUCT_CARRYFORWARD
    assert ce["exchange"] == "NFO"
    assert ce["lot_size"] == 65
    assert pe["symbol"] == "NIFTY29DEC26P24600"
    assert pe["instrument_token"] == "91002"

    # Missing contract must fail closed
    with patch("common.sahi_adapter._create_sahi_client", return_value=fake_api):
        with pytest.raises(RuntimeError, match="Failed to resolve Sahi NFO contract"):
            resolve_sahi_option_contract("29DEC2026", 29950, "CE", token="tok_live")


def test_paise_conversion_across_funds_ltp_positions_and_orders():
    fake_api = _make_fake_sahi_api()
    fake_api.get_funds.return_value = {
        "available": {
            "stocks_delivery": 9999900,
            "intraday_and_fno_selling": 8888800,
            "options_buying": {"equity_fno": 2505075, "mcx": 0, "ncom": 0},
        }
    }
    fake_api.get_ltp.return_value = {"data": {"91001": {"last_trade_price": 24995}}}
    fake_api.get_positions.return_value = {
        "positions": [
            {
                "exchange_segment": "NFO",
                "symbol": "NIFTY29DEC26C24500",
                "instrument_id": 91001,
                "product": "M",
                "net_qty": 65,
                "net_avg_price": 24015,
                "cf_buy_qty": 65,
                "day_buy_qty": 0,
                "day_sell_qty": 0,
                "day_sell_avg_price": 0,
                "day_sell_amt": 0,
                "realised_pnl": 0,
            },
            {
                "exchange_segment": "NSE",
                "symbol": "RELIANCE",
                "instrument_id": 500,
                "product": "C",
                "net_qty": 10,
                "net_avg_price": 120000,
            },
        ]
    }
    fake_api.get_order_list.return_value = {
        "orders": [
            {
                "order_id": "261214001",
                "exchange_segment": "NFO",
                "symbol": "NIFTY29DEC26C24500",
                "txn_type": "B",
                "order_type": "MKT",
                "product": "M",
                "qty": 65,
                "filled_qty": 65,
                "price": 0,
                "trigger_price": 0,
                "avg_price": 24015,
                "status": "Completed",
            },
            {
                "order_id": "261214002",
                "exchange_segment": "NFO",
                "symbol": "NIFTY29DEC26P24600",
                "txn_type": "S",
                "order_type": "SL-MKT",
                "product": "M",
                "qty": 65,
                "filled_qty": 20,
                "price": 0,
                "trigger_price": 17555,
                "avg_price": 0,
                "status": "OpenPartial",
            },
        ]
    }

    adapter = SahiAdapter()
    with patch("common.sahi_adapter._create_sahi_client", return_value=fake_api):
        assert get_available_funds("sahi", "tok_live") == 25050.75
        assert adapter.fetch_ltp("tok_live", "91001") == 249.95
        # Symbol-based LTP fallback when non-numeric token given
        assert adapter.fetch_ltp("tok_live", "", trading_symbol="NIFTY29DEC26C24500") == 249.95

        pos_raw = adapter.fetch_positions("tok_live")
        long_p, short_p = parse_positions(pos_raw)
        assert len(long_p) == 1 and len(short_p) == 0  # equity NSE filtered out
        assert long_p[0]["average_price"] == 240.15
        assert long_p[0]["quantity"] == 65
        assert long_p[0]["overnight_buy_quantity"] == 65
        assert long_p[0]["expiry"] == "2026-12-29"

        orders = fetch_normalized_orders("sahi", "tok_live")
        assert orders[0]["status"] == "complete"
        assert orders[0]["average_price"] == 240.15
        assert orders[0]["transaction_type"] == "BUY"
        assert orders[1]["status"] == "open"
        assert orders[1]["raw"]["status"] == "openpartial"
        assert "openpartial" in OPEN_ORDER_STATUSES
        assert orders[1]["raw"]["trigger_price"] == 175.55


def test_place_modify_cancel_and_timeout_unknown_state():
    fake_api = _make_fake_sahi_api()
    fake_api.place_order.return_value = {"order_ids": ["sahi_ord_101"]}
    fake_api.modify_order.return_value = {"order_id": "sahi_ord_101"}
    fake_api.cancel_order.return_value = None

    adapter = SahiAdapter()
    pos = {"instrument_token": "91001", "symbol": "NIFTY29DEC26C24500", "product": "M", "exchange": "NFO"}

    with patch("common.sahi_adapter._create_sahi_client", return_value=fake_api):
        res_sl = adapter.place_exit_order_slm("tok_live", pos, target_qty=65, trigger_price=194.12)
        assert res_sl["success"] is True
        assert res_sl["order_id"] == "sahi_ord_101"
        fake_api.place_order.assert_called_with(
            exchange_segment="NFO",
            symbol="NIFTY29DEC26C24500",
            txn_type="S",
            qty=65,
            order_type="SL-MKT",
            product="M",
            validity="DAY",
            price=0,
            trigger_price=19410,  # rounded to ₹194.10 -> 19410 paise
        )

        res_mod = adapter.modify_exit_order_slm(
            "tok_live",
            {"order_id": "sahi_ord_101", "filled_quantity": 0},
            target_qty=65,
            trigger_price=202.04,
        )
        assert res_mod["success"] is True
        fake_api.modify_order.assert_called_with(
            "sahi_ord_101",
            qty=65,
            order_type="SL-MKT",
            price=0,
            trigger_price=20205,  # rounded to ₹202.05 -> 20205 paise
        )

        res_can = adapter.cancel_order("tok_live", "sahi_ord_101")
        assert res_can["success"] is True

        # Timeout marks unknown_state=True instead of false rejection
        fake_api.place_order.side_effect = SahiTimeoutException("request timed out")
        res_to = adapter.place_exit_order_market("tok_live", pos, target_qty=65)
        assert res_to["success"] is False
        assert res_to["unknown_state"] is True


def test_paired_market_buy_and_duplicate_guard_on_sahi():
    fake_api = _make_fake_sahi_api()
    fake_api.get_funds.return_value = {"available": {"options_buying": {"equity_fno": 50000000}}}
    fake_api.get_positions.return_value = {"positions": []}
    fake_api.place_order.side_effect = [
        {"order_ids": ["sahi_buy_ce_1"]},
        {"order_ids": ["sahi_buy_pe_2"]},
    ]
    fake_api.get_order_list.return_value = {
        "orders": [
            {
                "order_id": "sahi_buy_ce_1",
                "exchange_segment": "NFO",
                "symbol": "NIFTY29DEC26C24500",
                "txn_type": "B",
                "order_type": "MKT",
                "product": "M",
                "qty": 65,
                "filled_qty": 65,
                "price": 0,
                "trigger_price": 0,
                "avg_price": 21050,
                "status": "Completed",
            },
            {
                "order_id": "sahi_buy_pe_2",
                "exchange_segment": "NFO",
                "symbol": "NIFTY29DEC26P24600",
                "txn_type": "B",
                "order_type": "MKT",
                "product": "M",
                "qty": 65,
                "filled_qty": 65,
                "price": 0,
                "trigger_price": 0,
                "avg_price": 22575,
                "status": "Completed",
            },
        ]
    }

    with patch("common.sahi_adapter._create_sahi_client", return_value=fake_api):
        with patch("common.entry_order_manager.get_broker_token", return_value="tok_live"):
            tok, ce, pe = resolve_live_buy_contracts("sahi", "29DEC2026", 24500, 24600)
            assert tok == "tok_live"

            passed, reason, _ = preflight_entry("sahi", tok, ce, pe, 65, 210.50, 225.75)
            assert passed, reason

            res = execute_paired_market_buy(
                broker="sahi",
                call_contract=ce,
                put_contract=pe,
                quantity=65,
                call_ltp=210.50,
                put_ltp=225.75,
                tag="TUE-BUY",
                token=tok,
                timeout_sec=2.0,
            )
            assert res["success"] is True
            assert res["call_buy_price"] == 210.50
            assert res["put_buy_price"] == 225.75
            assert res["call_order_id"] == "sahi_buy_ce_1"
            assert res["put_order_id"] == "sahi_buy_pe_2"

            # Duplicate guard catches untagged completed Sahi BUY orders in order book
            is_dup, dup_reason = check_duplicate_entry_guard("sahi", tok, "TUE-BUY", "2026-12-22", ce, pe)
            assert is_dup is True
            assert "sahi_buy_ce_1" in dup_reason


def test_tuesday_thursday_exit_scripts_and_pl_monitor_recognize_sahi():
    tue = _load_script_module("tue_exit_sahi_test", "Tuesday-Fno-Exit-Orders-V1.py")
    thu = _load_script_module("thu_exit_sahi_test", "Thursday-Fno-Exit-Orders-V1.py")
    assert tue.PRODUCT_MAP["sahi"] == "M"
    assert thu.PRODUCT_MAP["sahi"] == "M"
    assert "openpartial" in tue.OPEN_ORDER_STATUSES
    assert "openpartial" in thu.OPEN_ORDER_STATUSES
    assert tue.parse_tradingsymbol("NIFTY29DEC26C24500")["option_type"] == "CE"
    assert thu.parse_tradingsymbol("NIFTY29DEC26P24600")["option_type"] == "PE"
    assert tue.get_exit_product({"product": "M"}, broker="sahi") == "M"
    assert thu.get_exit_product({"product": "NRML"}, broker="sahi") == "M"


def test_cycle_pl_monitor_evaluates_sahi_cycle():
    cpl = _load_script_module("cycle_pl_sahi_test", "cycle_pl_monitor.py")
    fake_api = _make_fake_sahi_api()
    fake_api.get_positions.return_value = {
        "positions": [
            {
                "exchange_segment": "NFO",
                "symbol": "NIFTY29DEC26C24500",
                "instrument_id": 91001,
                "product": "M",
                "net_qty": 65,
                "net_avg_price": 20000,
                "cf_buy_qty": 65,
                "day_buy_qty": 0,
                "day_sell_qty": 0,
            },
            {
                "exchange_segment": "NFO",
                "symbol": "NIFTY29DEC26P24600",
                "instrument_id": 91002,
                "product": "M",
                "net_qty": 65,
                "net_avg_price": 21000,
                "cf_buy_qty": 65,
                "day_buy_qty": 0,
                "day_sell_qty": 0,
            },
        ]
    }
    fake_api.get_order_list.return_value = {"orders": []}
    fake_api.get_ltp.side_effect = lambda iid: {
        "data": {str(iid): {"last_trade_price": 25000 if iid == 91001 else 26000}}
    }
    fake_row = {
        "cycle_id": "tue_20261222_20261229",
        "broker": "sahi",
        "expiry_date": "20261229",
        "call_order_id": "sahi_buy_ce_1",
        "put_order_id": "sahi_buy_pe_2",
        "call_strike": 24500,
        "put_strike": 24600,
        "call_buy_price": 200.0,
        "put_buy_price": 210.0,
    }

    with patch("common.sahi_adapter._create_sahi_client", return_value=fake_api), \
         patch("common.entry_order_manager.get_broker_token", return_value="tok_live"), \
         patch.object(cpl, "find_latest_cycle", return_value=("mock.db", fake_row)):
        res = cpl.evaluate_cycle("tuesday", broker_name="sahi", cycle_id=fake_row["cycle_id"])
        assert res["broker"] == "sahi"
        assert res["legs"]["CALL"]["status"] == "OPEN"
        assert res["legs"]["CALL"]["ltp"] == 250.0
        assert res["legs"]["PUT"]["ltp"] == 260.0
        assert res["total_pl"] == round((50.0 + 50.0) * 65, 2)


def test_real_sahi_sdk_constants_when_installed():
    sahiapi = pytest.importorskip("sahiapi")
    SahiAPI = sahiapi.SahiAPI
    assert SahiAPI.PRODUCT_NORMAL == SAHI_PRODUCT_CARRYFORWARD
    assert SahiAPI.EXCHANGE_SEGMENT_NFO == "NFO"
    assert SahiAPI.ORDER_TYPE_MARKET == "MKT"
    assert SahiAPI.ORDER_TYPE_SL_MARKET == "SL-MKT"
    assert SahiAPI.TXN_TYPE_BUY == "B"
    assert SahiAPI.TXN_TYPE_SELL == "S"
    assert SahiAPI.VALIDITY_DAY == "DAY"
    assert SahiAPI.ORDER_STATUS_OPEN_PARTIAL.lower() in OPEN_ORDER_STATUSES

