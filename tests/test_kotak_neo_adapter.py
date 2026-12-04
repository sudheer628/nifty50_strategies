"""
tests/test_kotak_neo_adapter.py - Unit & Integration Tests for KotakNeoAdapter.

Validates:
1. Token retrieval from Redis JSON session, raw token string, and .env fallback.
2. HTTP headers construction (consumer key vs Bearer token, sid, neo-fin-key).
3. Position retrieval, normalization, and parsing via parse_positions (handling 5203 No Data).
4. Order book retrieval, status mapping, and normalization via parse_order_book.
5. LTP quote fetching from neosymbol endpoint.
6. SL-M order placement with form-urlencoded payloads.
7. Immediate MARKET order placement.
8. SL-M order modification (using 'no' parameter).
9. Order cancellation (using 'on' parameter).
10. Product mapping (NRML vs MIS).
11. Mock token offline operations.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict
from unittest.mock import MagicMock, patch

import pytest

# Ensure repo root is on sys.path
repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from common.broker_adapters import (
    MOCK_TOKEN,
    get_broker_adapter,
    parse_order_book,
    parse_positions,
)
from common.kotak_neo_adapter import (
    DEFAULT_KOTAK_BASE_URL,
    DEFAULT_KOTAK_REDIS_KEY,
    NEO_FIN_KEY,
    KotakNeoAdapter,
)


@pytest.fixture
def adapter():
    return KotakNeoAdapter(
        base_url="https://test-napi.kotaksecurities.com",
        sid="test_sid_123",
        consumer_key="test_consumer_key_xyz",
    )


class TestKotakNeoTokenRetrieval:
    """Test session token acquisition from Redis Cloud and .env fallback."""

    def test_token_from_redis_json_session(self, adapter):
        redis_mock = MagicMock()
        session_data = {
            "token": "trade_token_abc_123",
            "sid": "dynamic_sid_456",
            "base_url": "https://gateway-datacenter.kotak.com",
        }
        redis_mock.get.return_value = json.dumps(session_data)

        token = adapter.get_access_token(redis_client=redis_mock)
        assert token == "trade_token_abc_123"
        assert adapter.sid == "dynamic_sid_456"
        assert adapter.base_url == "https://gateway-datacenter.kotak.com"

    def test_token_from_redis_plain_string(self, adapter):
        redis_mock = MagicMock()
        redis_mock.get.return_value = "plain_token_string_999"

        token = adapter.get_access_token(redis_client=redis_mock)
        assert token == "plain_token_string_999"

    def test_token_from_env_fallback(self):
        adapter = KotakNeoAdapter()
        redis_mock = MagicMock()
        redis_mock.get.return_value = None

        with patch.dict(os.environ, {"KOTAK_ACCESS_TOKEN": "env_trade_token_555"}, clear=False):
            token = adapter.get_access_token(redis_client=redis_mock)
            assert token == "env_trade_token_555"

    def test_token_missing_raises_runtime_error(self):
        adapter = KotakNeoAdapter()
        redis_mock = MagicMock()
        redis_mock.get.return_value = None

        with patch.dict(os.environ, {}, clear=True):
            with pytest.raises(RuntimeError) as exc_info:
                adapter.get_access_token(redis_client=redis_mock)
            assert "No access token found for broker 'kotak'" in str(exc_info.value)


class TestKotakNeoHeaders:
    """Test header generation for authenticated API requests."""

    def test_headers_with_consumer_key(self, adapter):
        headers = adapter._headers("my_token")
        assert headers["Auth"] == "my_token"
        assert headers["Sid"] == "test_sid_123"
        assert headers["Authorization"] == "test_consumer_key_xyz"
        assert headers["neo-fin-key"] == NEO_FIN_KEY
        assert headers["Content-Type"] == "application/x-www-form-urlencoded"

    def test_headers_fallback_bearer(self, monkeypatch):
        monkeypatch.delenv("KOTAK_CONSUMER_KEY", raising=False)
        adapter = KotakNeoAdapter(consumer_key="")
        headers = adapter._headers("my_token")
        assert headers["Authorization"] == "Bearer my_token"

    def test_mock_headers(self, adapter):
        headers = adapter._headers(MOCK_TOKEN)
        assert headers["Auth"] == MOCK_TOKEN
        assert headers["Authorization"] == f"Bearer {MOCK_TOKEN}"


class TestKotakNeoPositions:
    """Test fetching and normalizing Kotak positions."""

    @patch("requests.get")
    def test_fetch_positions_empty_5203_no_data(self, mock_get, adapter):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "stat": "Ok",
            "stCode": 5203,
            "errMsg": "No Data",
        }
        mock_get.return_value = mock_resp

        result = adapter.fetch_positions("valid_token")
        assert result.get("stCode") == 200
        assert result.get("data") == []

        long_pos, short_pos = parse_positions(result)
        assert long_pos == []
        assert short_pos == []

    @patch("requests.get")
    def test_fetch_positions_active_fno_positions(self, mock_get, adapter):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "stat": "Ok",
            "stCode": 200,
            "data": [
                {
                    "tok": "53750",
                    "trdSym": "NIFTY26N0624500CE",
                    "prod": "NRML",
                    "flBuyQty": "65",
                    "flSellQty": "0",
                    "buyAvgPrc": "150.50",
                    "exSeg": "nse_fo",
                },
                {
                    "tok": "53751",
                    "trdSym": "NIFTY26N0624500PE",
                    "prod": "NRML",
                    "flBuyQty": "65",
                    "flSellQty": "65",
                    "buyAvgPrc": "120.00",
                    "exSeg": "nse_fo",
                },
                {
                    "tok": "11536",
                    "trdSym": "TCS-EQ",
                    "prod": "CNC",
                    "flBuyQty": "10",
                    "flSellQty": "0",
                    "buyAvgPrc": "3800.00",
                    "exSeg": "nse_cm",
                },
            ],
        }
        mock_get.return_value = mock_resp

        result = adapter.fetch_positions("valid_token")
        long_pos, short_pos = parse_positions(result)

        assert len(long_pos) == 1
        pos = long_pos[0]
        assert pos["instrument_token"] == "53750"
        assert pos["tradingsymbol"] == "NIFTY26N0624500CE"
        assert pos["quantity"] == 65.0
        assert pos["buy_price"] == 150.50
        assert pos["product"] == "NRML"
        assert len(short_pos) == 0


class TestKotakNeoOrderBook:
    """Test fetching and normalizing Kotak order book."""

    @patch("requests.get")
    def test_fetch_order_book_normalization(self, mock_get, adapter):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "stat": "Ok",
            "stCode": 200,
            "data": [
                {
                    "nOrdNo": "24110600012345",
                    "tok": "53750",
                    "trdSym": "NIFTY26N0624500CE",
                    "ordSt": "trig_pending",
                    "trnsTp": "S",
                    "ordType": "SL-M",
                    "prod": "NRML",
                    "qty": 65,
                    "fldQty": 0,
                    "unfldQty": 65,
                    "trgPrc": 125.50,
                    "ig": "TUE-SL",
                },
                {
                    "nOrdNo": "24110600012346",
                    "tok": "53751",
                    "trdSym": "NIFTY26N0624500PE",
                    "ordSt": "complete",
                    "trnsTp": "S",
                    "ordType": "MKT",
                    "prod": "NRML",
                    "qty": 65,
                    "fldQty": 65,
                    "unfldQty": 0,
                    "trgPrc": 0.0,
                    "ig": "TUE-SL",
                },
            ],
        }
        mock_get.return_value = mock_resp

        orders = adapter.fetch_order_book("valid_token")
        assert len(orders) == 2

        open_order = orders[0]
        assert open_order["order_id"] == "24110600012345"
        assert open_order["instrument_token"] == "53750"
        assert open_order["trading_symbol"] == "NIFTY26N0624500CE"
        assert open_order["status"] == "trigger_pending"
        assert open_order["transaction_type"] == "SELL"
        assert open_order["order_type"] == "STOPLOSS_MARKET"
        assert open_order["quantity"] == 65.0
        assert open_order["pending_quantity"] == 65.0
        assert open_order["trigger_price"] == 125.50
        assert open_order["tag"] == "TUE-SL"

        filled_order = orders[1]
        assert filled_order["status"] == "complete"
        assert filled_order["order_type"] == "MARKET"
        assert filled_order["filled_quantity"] == 65.0


class TestKotakNeoLTP:
    """Test LTP quote retrieval."""

    @patch("requests.get")
    def test_fetch_ltp_direct_value(self, mock_get, adapter):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = json.dumps({"stat": "Ok", "ltp": 165.75})
        mock_resp.json.return_value = {"stat": "Ok", "ltp": 165.75}
        mock_get.return_value = mock_resp

        ltp = adapter.fetch_ltp("token", instrument_token="53750", exchange="NFO")
        assert ltp == 165.75
        mock_get.assert_called_once()
        called_url = mock_get.call_args[0][0]
        assert "nse_fo|53750" in called_url

    @patch("requests.get")
    def test_fetch_ltp_nested_data(self, mock_get, adapter):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "ok"
        mock_resp.json.return_value = {
            "stat": "Ok",
            "data": [{"ltp": "188.40"}],
        }
        mock_get.return_value = mock_resp

        ltp = adapter.fetch_ltp("token", instrument_token="53750", exchange="NFO")
        assert ltp == 188.40

    def test_fetch_ltp_mock_token(self, adapter):
        assert adapter.fetch_ltp(MOCK_TOKEN, instrument_token="53750") is None


class TestKotakNeoOrderMutations:
    """Test place, modify, and cancel order execution."""

    @patch("requests.post")
    def test_place_exit_order_slm(self, mock_post, adapter):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "stat": "Ok",
            "stCode": 200,
            "result": {"nOrdNo": "241106999901"},
        }
        mock_post.return_value = mock_resp

        position = {
            "tradingsymbol": "NIFTY26N0624500CE",
            "instrument_token": "53750",
            "product": "NRML",
        }
        result = adapter.place_exit_order_slm(
            token="valid_token",
            position=position,
            target_qty=65,
            trigger_price=120.03,  # Will round to nearest 0.05 tick (120.05)
            tag="TUE-SL",
        )

        assert result["success"] is True
        assert result["order_id"] == "241106999901"
        assert result["request"]["tp"] == "120.05"
        assert result["request"]["pr"] == "117.60"  # 2% SL limit buffer below 120.05 trigger, rounded down to 0.05
        assert result["request"]["pt"] == "SL"
        assert result["request"]["tt"] == "S"
        assert result["request"]["es"] == "nse_fo"
        assert result["request"]["dq"] == "0"
        assert result["request"]["ts"] == "NIFTY26N0624500CE"
        assert result["request"]["qt"] == "65"

    @patch("requests.post")
    def test_place_exit_order_market(self, mock_post, adapter):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "stat": "Ok",
            "stCode": 200,
            "result": {"nOrdNo": "241106999902"},
        }
        mock_post.return_value = mock_resp

        position = {
            "tradingsymbol": "NIFTY26N0624500CE",
            "instrument_token": "53750",
            "product": "NRML",
        }
        result = adapter.place_exit_order_market(
            token="valid_token",
            position=position,
            target_qty=65,
            tag="TUE-SL",
        )

        assert result["success"] is True
        assert result["order_id"] == "241106999902"
        assert result["request"]["pt"] == "MKT"
        assert result["request"]["pr"] == "0"
        assert result["request"]["tp"] == "0"
        assert result["request"]["tt"] == "S"
        assert result["request"]["es"] == "nse_fo"
        assert result["request"]["dq"] == "0"

    @patch("requests.post")
    def test_modify_exit_order_slm(self, mock_post, adapter):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "stat": "Ok",
            "stCode": 200,
            "result": {"nOrdNo": "241106999901"},
        }
        mock_post.return_value = mock_resp

        order = {
            "order_id": "241106999901",
            "quantity": 65,
            "filled_quantity": 0,
            "pending_quantity": 65,
        }
        result = adapter.modify_exit_order_slm(
            token="valid_token",
            order=order,
            target_qty=65,
            trigger_price=135.52,  # Rounds to 135.50
            tag="TUE-SL",
        )

        assert result["success"] is True
        assert result["order_id"] == "241106999901"
        assert result["request"]["no"] == "241106999901"
        assert result["request"]["tp"] == "135.50"
        assert result["request"]["pr"] == "132.75"  # 2% SL limit buffer below 135.50 trigger, rounded down to 0.05
        assert result["request"]["pt"] == "SL"
        assert result["request"]["qt"] == "65"

    @patch("requests.post")
    def test_cancel_order(self, mock_post, adapter):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "stat": "Ok",
            "stCode": 200,
            "result": "Order Cancelled",
        }
        mock_post.return_value = mock_resp

        result = adapter.cancel_order("valid_token", "241106999901")
        assert result["success"] is True
        assert result["order_id"] == "241106999901"
        jdata = json.loads(mock_post.call_args[1]["data"]["jData"])
        assert jdata["on"] == "241106999901"
        assert jdata["am"] == "NO"


class TestKotakNeoProductAndFactory:
    """Test product mapping and get_broker_adapter factory."""

    def test_product_resolution(self, adapter):
        assert adapter.get_exit_product({"product": "NRML"}) == "NRML"
        assert adapter.get_exit_product({"product": "CARRYFORWARD"}) == "NRML"
        assert adapter.get_exit_product({"product": "CNC"}) == "NRML"
        assert adapter.get_exit_product({"product": "D"}) == "NRML"
        assert adapter.get_exit_product({"product": "MIS"}) == "MIS"
        assert adapter.get_exit_product({"product": "INTRADAY"}) == "MIS"
        assert adapter.get_exit_product({}, cli_product="MIS") == "MIS"
        assert adapter.get_exit_product({}) == "NRML"

    def test_factory_returns_kotak_neo_adapter(self):
        for name in ("kotak", "kotakneo", "kotak_neo", "neo"):
            ad = get_broker_adapter(name)
            assert isinstance(ad, KotakNeoAdapter)
            assert ad.name == "kotak"

    def test_mock_token_operations(self, adapter):
        pos = {"tradingsymbol": "NIFTY26NOVCE", "product": "NRML"}
        res = adapter.place_exit_order_slm(MOCK_TOKEN, pos, 65, 100.0)
        assert res["success"] is True
        assert res["order_id"].startswith("mock_kotak_")

        res_mkt = adapter.place_exit_order_market(MOCK_TOKEN, pos, 65)
        assert res_mkt["success"] is True

        res_mod = adapter.modify_exit_order_slm(MOCK_TOKEN, {"order_id": "123"}, 65, 110.0)
        assert res_mod["success"] is True

        res_cnc = adapter.cancel_order(MOCK_TOKEN, "123")
        assert res_cnc["success"] is True


class TestKotakNeoReliability:
    """Carry-forward quantity and fail-safe handling of network errors on order requests."""

    @patch("requests.get")
    def test_carry_forward_position_is_not_read_as_flat(self, mock_get, adapter):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "stat": "Ok", "stCode": 200,
            "data": [{
                "tok": "53751", "trdSym": "NIFTY26N0924500PE", "prod": "NRML",
                "cfBuyQty": "65", "cfSellQty": "0", "flBuyQty": "0", "flSellQty": "0",
                "buyAvgPrc": "218.00", "exSeg": "nse_fo",
            }],
        }
        mock_get.return_value = mock_resp
        long_pos, _ = parse_positions(adapter.fetch_positions("valid_token"))
        assert len(long_pos) == 1
        assert long_pos[0]["quantity"] == 65.0
        assert long_pos[0]["overnight_buy_quantity"] == 65.0
        assert long_pos[0]["day_buy_quantity"] == 0.0

    @patch("requests.post")
    def test_order_network_error_is_flagged_unknown_state(self, mock_post, adapter):
        import requests as _requests
        mock_post.side_effect = _requests.exceptions.ConnectionError("timeout")
        res = adapter.place_exit_order_slm("valid_token", {"tradingsymbol": "NIFTY26N0924500PE", "instrument_token": "40004"}, 65, 174.4)
        assert res["success"] is False
        assert res["unknown_state"] is True
        assert res["order_id"] is None

    @patch("requests.post")
    def test_cancel_network_error_is_flagged_unknown_state(self, mock_post, adapter):
        import requests as _requests
        mock_post.side_effect = _requests.exceptions.Timeout("timeout")
        res = adapter.cancel_order("valid_token", "123")
        assert res["success"] is False
        assert res["unknown_state"] is True


class TestKotakNeoInstrumentMasterAndPayload:
    """Instrument key resolution (fail-closed) and the documented jData order format."""

    def test_master_csv_maps_symbol_to_token(self):
        from common.kotak_neo_adapter import _parse_master_csv
        csv_text = "pSymbol,pTrdSymbol,pExchSeg\n40004,NIFTY26N0924500PE,nse_fo\n40003,NIFTY26N0924500CE,nse_fo\n"
        assert _parse_master_csv(csv_text) == {"NIFTY26N0924500PE": "40004", "NIFTY26N0924500CE": "40003"}

    def test_master_csv_missing_columns_fails_closed(self):
        from common.kotak_neo_adapter import _parse_master_csv
        with pytest.raises(RuntimeError):
            _parse_master_csv("foo,bar\n1,2\n")

    def test_find_fno_csv_url_in_nested_response(self):
        from common.kotak_neo_adapter import _find_fno_csv_url
        payload = {"data": {"fno": "https://x.example/fno_master.csv", "cash": "https://x.example/cash.csv"}}
        assert _find_fno_csv_url(payload) == "https://x.example/fno_master.csv"

    def test_live_resolve_without_master_entry_raises(self, monkeypatch):
        from common import kotak_neo_adapter as mod
        monkeypatch.delenv("TEST_MODE", raising=False)
        monkeypatch.delenv("MOCK_BROKER", raising=False)
        monkeypatch.setattr(mod, "_KOTAK_MASTER_MEM", {})
        with patch.object(mod.KotakNeoAdapter, "fetch_fno_master", return_value={"OTHER": "1"}):
            with patch.object(mod.os.path, "exists", return_value=False):
                with pytest.raises(RuntimeError):
                    mod.lookup_kotak_fno_token("NIFTY26N0924500PE", "live_token")

    def test_jdata_payload_matches_documented_keys(self):
        from common.kotak_neo_adapter import build_jdata_payload
        p = build_jdata_payload(transaction_type="BUY", instrument_key="54231", trading_symbol="NIFTY26NOV26000CE",
                                quantity=15, product="NRML", price_type="MKT")
        assert p["tt"] == "B" and p["ts"] == "NIFTY26NOV26000CE"
        assert p["es"] == "nse_fo" and p["pc"] == "NRML" and p["qt"] == "15" and p["pt"] == "MKT"
        assert p["dq"] == "0" and p["pr"] == "0" and p["tp"] == "0"
        assert set(p) == {"am", "dq", "es", "mp", "pc", "pf", "pr", "pt", "qt", "rt", "tp", "ts", "tt"}

    @patch("requests.post")
    def test_exit_blocked_without_instrument_key(self, mock_post, adapter):
        res = adapter.place_exit_order_slm("valid_token", {"tradingsymbol": "NIFTY26N0924500PE"}, 65, 174.4)
        assert res["success"] is False
        mock_post.assert_not_called()

    @patch("requests.post")
    def test_order_sent_as_single_jdata_field(self, mock_post, adapter):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"stat": "Ok", "stCode": 200, "result": {"nOrdNo": "1"}}
        mock_post.return_value = mock_resp
        adapter.place_exit_order_market("valid_token", {"tradingsymbol": "NIFTY26N0924500PE", "instrument_token": "40004"}, 65)
        data = mock_post.call_args.kwargs["data"]
        assert list(data.keys()) == ["jData"]
        jdata = json.loads(data["jData"])
        assert jdata["ts"] == "NIFTY26N0924500PE"
        assert jdata["tt"] == "S"
        assert jdata["es"] == "nse_fo"

    def test_headers_auto_hydrate_sid_and_base_url_from_redis(self):
        mock_redis = MagicMock()
        mock_redis.get.return_value = json.dumps({
            "token": "live_tok",
            "sid": "hydrated_sid_789",
            "base_url": "https://mis-dc.kotaksecurities.com/",
        })
        fresh_adapter = KotakNeoAdapter(consumer_key="ckey")
        with patch("config.get_redis_client", return_value=mock_redis):
            hdrs = fresh_adapter._headers("live_tok")
        assert hdrs["Sid"] == "hydrated_sid_789"
        assert hdrs["Authorization"] == "ckey"
        assert fresh_adapter.base_url == "https://mis-dc.kotaksecurities.com"

    @patch("requests.get")
    def test_fetch_order_book_normalizes_stoploss_limit(self, mock_get, adapter):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "stat": "Ok",
            "data": [{
                "nOrdNo": "261201001", "tok": "40004", "trdSym": "NIFTY26N0924500PE",
                "ordSt": "trigger_pending", "trnsTp": "S", "ordType": "SL",
                "qty": "65", "fldQty": "0", "trgPrc": "174.40", "prc": "170.90", "prod": "NRML",
            }],
        }
        mock_get.return_value = mock_resp
        orders = adapter.fetch_order_book("valid_token")
        assert len(orders) == 1
        assert orders[0]["order_type"] == "STOPLOSS_LIMIT"
        assert orders[0]["status"] == "trigger_pending"
        assert orders[0]["trigger_price"] == 174.40

    def test_find_fno_csv_url_matches_nse_fo_files_paths(self):
        from common.kotak_neo_adapter import _find_fno_csv_url
        payload = {"data": {"filesPaths": ["https://gw.example/nse_cm.csv", "https://gw.example/nse_fo.csv"]}}
        assert _find_fno_csv_url(payload) == "https://gw.example/nse_fo.csv"

    def test_monthly_expiry_monday_holiday_shift(self):
        from datetime import date
        from common.kotak_neo_adapter import format_kotak_trading_symbol, is_monthly_expiry
        # 2026-03-30 is Monday (shifted from Tuesday 2026-03-31) -> still March monthly expiry
        assert is_monthly_expiry(date(2026, 3, 30)) is True
        assert format_kotak_trading_symbol(date(2026, 3, 30), 25000, "CE") == "NIFTY26MAR25000CE"

    @patch("requests.get")
    def test_endpoint_hydrates_base_url_before_first_request(self, mock_get):
        mock_redis = MagicMock()
        mock_redis.get.return_value = json.dumps({
            "token": "live_tok",
            "sid": "hydrated_sid_999",
            "base_url": "https://cis-dc.kotaksecurities.com/",
        })
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"stat": "Ok", "data": []}
        mock_get.return_value = mock_resp

        fresh_adapter = KotakNeoAdapter(consumer_key="ckey")
        with patch("config.get_redis_client", return_value=mock_redis):
            fresh_adapter.fetch_positions("live_tok")

        called_url = mock_get.call_args.args[0]
        assert called_url == "https://cis-dc.kotaksecurities.com/quick/user/positions"
        assert mock_get.call_args.kwargs["headers"]["Sid"] == "hydrated_sid_999"

    def test_contract_cache_isolates_mock_and_live(self):
        from common.kotak_neo_adapter import _KOTAK_CONTRACT_CACHE, resolve_kotak_option_contract

        _KOTAK_CONTRACT_CACHE.clear()
        try:
            mock_contract = resolve_kotak_option_contract("2026-12-08", 26100, "CE", token=MOCK_TOKEN)
            assert mock_contract["instrument_token"] == "MOCK_KOTAK_26100_CE"

            with patch("common.kotak_neo_adapter.lookup_kotak_fno_token", return_value="48123") as mock_lookup:
                live_contract = resolve_kotak_option_contract("2026-12-08", 26100, "CE", token="live_tok")

            mock_lookup.assert_called_once()
            assert live_contract["instrument_token"] == "48123"
        finally:
            _KOTAK_CONTRACT_CACHE.clear()

    @patch("requests.get")
    def test_fetch_order_book_skips_zero_string_avg_price(self, mock_get, adapter):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "stat": "Ok",
            "data": [{
                "nOrdNo": "261201009", "tok": "40004", "trdSym": "NIFTY26D0826000PE",
                "ordSt": "complete", "trnsTp": "S", "ordType": "MKT",
                "qty": "65", "fldQty": "65", "avgPrc": "0.00", "flPrc": "142.50", "prod": "NRML",
            }],
        }
        mock_get.return_value = mock_resp
        orders = adapter.fetch_order_book("valid_token")
        assert len(orders) == 1
        assert orders[0]["average_price"] == 142.50


class TestKotakLiveExitHardening:
    """Regression tests aligned with scalper-pro live Kotak fixes."""

    def test_expiry_parses_kotak_comma_and_epoch_formats(self):
        from datetime import date
        from common.fno_keys import normalize_expiry
        from common.kotak_neo_adapter import parse_expiry_to_date

        for raw in ("08 Dec, 2026", "08 Dec 2026", "1796688000", "1796688000.0", "1796688000000"):
            assert parse_expiry_to_date(raw) == date(2026, 12, 8)
            assert normalize_expiry(raw) == "2026-12-08"

    def test_lookup_fno_token_ignores_stale_v2_cache_and_writes_v3(self, monkeypatch, tmp_path):
        from datetime import datetime
        from common import kotak_neo_adapter as mod

        monkeypatch.setenv("CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(mod, "_KOTAK_MASTER_MEM", {})
        monkeypatch.setattr(mod, "_KOTAK_MASTER_MEM_DATE", None)

        today_ist = datetime.now(mod._IST).date()
        cache_file = tmp_path / f"nifty50_kotak_fno_master_{today_ist:%Y%m%d}.json"
        cache_file.write_text(
            json.dumps({"cache_version": 2, "mapping": {"NIFTY26D0825700PE": "OLD_TOK"}}),
            encoding="utf-8",
        )

        with patch.object(
            mod.KotakNeoAdapter,
            "fetch_fno_master",
            return_value={"NIFTY26D0825700PE": "42751"},
        ) as mock_fetch:
            tok = mod.lookup_kotak_fno_token("NIFTY26D0825700PE", "live_token")

        assert tok == "42751"
        mock_fetch.assert_called_once()
        written = json.loads(cache_file.read_text(encoding="utf-8"))
        assert written["cache_version"] == 3
        assert written["mapping"]["NIFTY26D0825700PE"] == "42751"

    @patch("requests.get")
    def test_fetch_positions_normalizes_live_kotak_expdt_row(self, mock_get, adapter):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "stat": "ok",
            "stCode": 200,
            "data": [{
                "exSeg": "nse_fo", "prod": "NRML", "tok": "42751",
                "trdSym": "NIFTY26D0825700PE", "optTp": "PE", "stkPrc": "25700.00",
                "cfBuyQty": "0", "cfSellQty": "0", "flBuyQty": "65", "flSellQty": "0",
                "buyAmt": "14153.75", "expDt": "08 Dec, 2026", "exp": "1796688000",
            }],
        }
        mock_get.return_value = mock_resp

        long_pos, short_pos = parse_positions(adapter.fetch_positions("valid_token"))
        assert len(long_pos) == 1
        assert short_pos == []
        p = long_pos[0]
        assert p["instrument_token"] == "42751"
        assert p["tradingsymbol"] == "NIFTY26D0825700PE"
        assert p["quantity"] == 65.0
        assert p["expiry"] == "2026-12-08"
        assert p["option_type"] == "PE"
        assert p["strike"] == 25700.0

    @patch("requests.post")
    def test_exit_uses_master_cache_fallback_and_blocks_missing_symbol(self, mock_post, adapter):
        from common import kotak_neo_adapter as mod

        res_no_sym = adapter.place_exit_order_market("valid_token", {"instrument_token": "42751"}, 65)
        assert res_no_sym["success"] is False
        mock_post.assert_not_called()

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"stat": "Ok", "stCode": 200, "result": {"nOrdNo": "555"}}
        mock_post.return_value = mock_resp

        saved = dict(mod._KOTAK_MASTER_MEM)
        mod._KOTAK_MASTER_MEM["NIFTY26D0825700PE"] = "42751"
        try:
            res_ok = adapter.place_exit_order_market("valid_token", {"symbol": "NIFTY26D0825700PE"}, 65)
            assert res_ok["success"] is True
            assert res_ok["order_id"] == "555"
        finally:
            mod._KOTAK_MASTER_MEM.clear()
            mod._KOTAK_MASTER_MEM.update(saved)

    @patch("requests.post")
    def test_sl_buffer_override_from_redis_and_invalid_trigger_rejected(self, mock_post, adapter, monkeypatch):
        import config
        from tests.test_shared_contract_isolation import FakeRedis

        res_zero = adapter.place_exit_order_slm(
            "valid_token", {"tradingsymbol": "NIFTY26D0825700PE", "instrument_token": "42751"}, 65, 0.0
        )
        assert res_zero["success"] is False
        mock_post.assert_not_called()

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"stat": "Ok", "stCode": 200, "result": {"nOrdNo": "777"}}
        mock_post.return_value = mock_resp

        saved = dict(config._config_redis_state)
        saved["failed_clients"] = set(config._config_redis_state["failed_clients"])
        config._config_redis_state.update({
            "client": FakeRedis({"KOTAK_STOP_LIMIT_BUFFER_PCT": "5.0"}),
            "unavailable": False,
            "failed_clients": set(),
        })
        try:
            res = adapter.place_exit_order_slm(
                "valid_token", {"tradingsymbol": "NIFTY26D0825700PE", "instrument_token": "42751"}, 65, 200.0
            )
            assert res["success"] is True
            assert res["request"]["pt"] == "SL"
            assert res["request"]["tp"] == "200.00"
            assert res["request"]["pr"] == "190.00"  # 200 * (1 - 5%) = 190.00
        finally:
            config._config_redis_state.clear()
            config._config_redis_state.update(saved)
