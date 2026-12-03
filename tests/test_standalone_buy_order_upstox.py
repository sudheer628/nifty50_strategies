"""Unit tests for scripts/standalone_buy_order_upstox.py."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import os
import pathlib
import sys
from unittest.mock import MagicMock

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from scripts import standalone_buy_order_upstox as s

IST = timezone(timedelta(hours=5, minutes=30))
MARKET_NOW = datetime(2026, 12, 4, 9, 31, 5, tzinfo=IST)  # Friday 09:31:05 IST


def test_script_uses_lf_line_endings():
    raw = pathlib.Path(s.__file__).read_bytes()
    assert b"\r\n" not in raw


def test_live_spot_uses_get_nifty_spot_first_and_falls_back_to_upstox_rest(monkeypatch):
    monkeypatch.setattr("common.angelone_client.get_nifty_spot", lambda: {"ltp": 26180.25, "source": "upstox_feed"})
    ltp, src = s._fetch_live_nifty_spot("live_tok")
    assert ltp == 26180.25
    assert src == "upstox_feed"

    monkeypatch.setattr("common.angelone_client.get_nifty_spot", lambda: {})
    monkeypatch.setattr("common.broker_adapters.UpstoxAdapter.fetch_ltp", lambda self, tok, key, **kw: 26195.5)
    ltp2, src2 = s._fetch_live_nifty_spot("live_tok")
    assert ltp2 == 26195.5
    assert src2 == "upstox_rest"


def test_standalone_buy_selects_floor_100_itm_strikes_and_places_1_lot_on_upstox(monkeypatch):
    monkeypatch.setattr(s, "_holiday_reason", lambda now: None)
    monkeypatch.setattr("common.entry_order_manager.get_broker_token", lambda broker: "upstox_tok_123")
    monkeypatch.setattr("common.angelone_client.get_nifty_spot", lambda: {"ltp": 26180.40, "source": "upstox_feed"})
    monkeypatch.setattr("common.expiry.get_next_weekly_expiry", lambda d: date(2026, 12, 8))
    monkeypatch.setattr(s, "_has_existing_standalone_buy", lambda tok, tag: None)
    monkeypatch.setattr(
        "common.angelone_client._get_upstox_option_quotes",
        lambda exp, call_k, put_k: {
            "call": {"instrument_key": "NSE_FO|CE26000", "ltp": 290.0},
            "put": {"instrument_key": "NSE_FO|PE26200", "ltp": 140.0},
        },
    )

    captured = {}

    def fake_execute(**kwargs):
        captured.update(kwargs)
        return {"success": True, "status": "FILLED", "call_order_id": "UP_CE_1", "put_order_id": "UP_PE_1"}

    monkeypatch.setattr("common.entry_order_manager.execute_paired_market_buy", fake_execute)

    res = s.run_standalone_buy(now=MARKET_NOW)

    assert res["success"] is True
    assert res["status"] == "FILLED"
    assert res["mode"] == "execute"
    assert captured["broker"] == "upstox"
    assert captured["quantity"] == 65
    assert captured["tag"] == "STANDALONE-BUY"
    assert captured["snapshot_baseline"] is True
    # floor(26180.40 / 100) * 100 = 26100 -> ITM +/- 100 gives 26000 CE and 26200 PE
    assert captured["call_contract"]["strike"] == 26000
    assert captured["put_contract"]["strike"] == 26200
    assert captured["call_contract"]["instrument_token"] == "NSE_FO|CE26000"
    assert captured["put_contract"]["instrument_token"] == "NSE_FO|PE26200"


def test_dry_run_checks_preflight_without_placing_orders(monkeypatch):
    monkeypatch.setattr("common.entry_order_manager.get_broker_token", lambda broker: "upstox_tok_123")
    monkeypatch.setattr("common.expiry.get_next_weekly_expiry", lambda d: date(2026, 12, 8))
    monkeypatch.setattr(
        "common.angelone_client._get_upstox_option_quotes",
        lambda exp, call_k, put_k: {
            "call": {"instrument_key": "NSE_FO|CE26000", "ltp": 280.0},
            "put": {"instrument_key": "NSE_FO|PE26200", "ltp": 130.0},
        },
    )
    monkeypatch.setattr(
        "common.entry_order_manager.preflight_entry",
        lambda **kw: (True, "Preflight checks passed", {"available_funds": 500000.0}),
    )
    boom = MagicMock(side_effect=AssertionError("execute_paired_market_buy must not run in dry_run"))
    monkeypatch.setattr("common.entry_order_manager.execute_paired_market_buy", boom)

    res = s.run_standalone_buy(dry_run=True, explicit_spot=26140.0, now=MARKET_NOW)
    assert res["mode"] == "dry_run"
    assert res["status"] == "dry_run_ready"
    assert res["success"] is True
    assert res["call_contract"]["strike"] == 26000
    assert res["put_contract"]["strike"] == 26200
    boom.assert_not_called()


def test_duplicate_guard_only_blocks_same_standalone_tag(monkeypatch):
    monkeypatch.setattr(s, "_holiday_reason", lambda now: None)
    monkeypatch.setattr("common.entry_order_manager.get_broker_token", lambda broker: "upstox_tok_123")
    monkeypatch.setattr("common.angelone_client.get_nifty_spot", lambda: {"ltp": 26140.0, "source": "upstox_feed"})
    monkeypatch.setattr("common.expiry.get_next_weekly_expiry", lambda d: date(2026, 12, 8))
    monkeypatch.setattr(
        "common.angelone_client._get_upstox_option_quotes",
        lambda exp, call_k, put_k: {
            "call": {"instrument_key": "NSE_FO|CE26000", "ltp": 280.0},
            "put": {"instrument_key": "NSE_FO|PE26200", "ltp": 130.0},
        },
    )
    # Existing TUE-BUY must NOT block STANDALONE-BUY, while existing STANDALONE-BUY DOES block it.
    monkeypatch.setattr(
        "common.entry_order_manager.fetch_normalized_orders",
        lambda broker, tok: [{"order_id": "1", "transaction_type": "BUY", "status": "complete", "tag": "TUE-BUY"}],
    )
    assert s._has_existing_standalone_buy("upstox_tok_123", "STANDALONE-BUY") is None

    monkeypatch.setattr(
        "common.entry_order_manager.fetch_normalized_orders",
        lambda broker, tok: [{"order_id": "2", "transaction_type": "BUY", "status": "complete", "tag": "STANDALONE-BUY"}],
    )
    res = s.run_standalone_buy(now=MARKET_NOW)
    assert res["status"] == "skipped_duplicate"
    assert res["success"] is True


def test_skips_outside_market_hours_and_holiday_unless_forced(monkeypatch, capsys):
    after_hours = datetime(2026, 12, 4, 15, 35, tzinfo=IST)
    monkeypatch.setattr(s, "_holiday_reason", lambda now: None)
    res = s.run_standalone_buy(now=after_hours)
    assert res["status"] == "skipped_market_closed"

    monkeypatch.setattr(s, "_holiday_reason", lambda now: "NSE holiday")
    res_hol = s.run_standalone_buy(now=MARKET_NOW)
    assert res_hol["status"] == "skipped_holiday"


def test_main_dry_run_outputs_json_and_exits_zero(monkeypatch, capsys):
    monkeypatch.setattr(
        s,
        "run_standalone_buy",
        lambda **kw: {"status": "dry_run_ready", "success": True, "mode": "dry_run"},
    )
    rc = s.main(["--dry-run", "--spot", "26150"])
    assert rc == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["status"] == "dry_run_ready"
