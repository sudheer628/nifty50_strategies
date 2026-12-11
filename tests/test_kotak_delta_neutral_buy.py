"""Unit tests for scripts/kotak_delta_neutral_buy.py."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from unittest.mock import MagicMock, patch

import pytest

from scripts import kotak_delta_neutral_buy as kdn

IST = timezone(timedelta(hours=5, minutes=30))


class FakeRedis:
    def __init__(self, values: dict[str, str] | None = None):
        self.values = dict(values or {})

    def get(self, key: str):
        return self.values.get(key)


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
                "CALL": {"ltp": ce_ltp, "ask_price": ce_ltp + 0.25, "delta": ce_delta, "implied_volatility": 15.2},
                "PUT": {"ltp": 40.0, "ask_price": 40.2, "delta": -0.20, "implied_volatility": 14.1},
            },
            str(pe_strike): {
                "CALL": {"ltp": 42.0, "ask_price": 42.2, "delta": 0.21, "implied_volatility": 14.0},
                "PUT": {"ltp": pe_ltp, "ask_price": pe_ltp + 0.30, "delta": pe_delta, "implied_volatility": 13.8},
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


def _base_cfg(tmp_path: Path, **overrides) -> kdn.DeltaNeutralConfig:
    defaults = dict(
        signals_db_dir=str(tmp_path),
        state_db_path=str(tmp_path / "kdn_state.db"),
        log_dir=str(tmp_path / "logs"),
        kill_switch_file=str(tmp_path / "STOP"),
        dry_run=True,
        skip_expiry_day=True,
    )
    defaults.update(overrides)
    return kdn.DeltaNeutralConfig(**defaults)


def test_select_itm1_strikes_ce_just_below_and_pe_just_above_spot():
    # (atm, ce, pe): CE = strike strictly below spot, PE = strike strictly above spot
    assert kdn.select_itm1_strikes(25602.35) == (25600, 25600, 25650)
    assert kdn.select_itm1_strikes(25624.9) == (25600, 25600, 25650)
    assert kdn.select_itm1_strikes(25625.0) == (25650, 25600, 25650)
    assert kdn.select_itm1_strikes(25649.0) == (25650, 25600, 25650)
    assert kdn.select_itm1_strikes(25600.0) == (25600, 25550, 25650)  # on a strike: both legs still strictly ITM


def test_black_scholes_r0_iv_and_delta_recovery():
    now_ist = datetime(2026, 12, 10, 9, 40, tzinfo=IST)
    expiry = date(2026, 12, 15)
    t_years = (datetime(2026, 12, 15, 15, 30, tzinfo=IST) - now_ist).total_seconds() / (365.0 * 24.0 * 3600.0)

    ce_price = kdn.bs_option_price_r0(25600.0, 25500.0, t_years, 0.16, "CE")
    pe_price = kdn.bs_option_price_r0(25600.0, 25700.0, t_years, 0.16, "PE")

    ce_delta, ce_sigma = kdn.compute_delta_from_price(ce_price, 25600.0, 25500.0, expiry, now_ist, "CE")
    pe_delta, pe_sigma = kdn.compute_delta_from_price(pe_price, 25600.0, 25700.0, expiry, now_ist, "PE")

    assert ce_sigma == pytest.approx(0.16, abs=1e-3)
    assert pe_sigma == pytest.approx(0.16, abs=1e-3)
    assert 0.5 < ce_delta < 0.8
    assert -0.8 < pe_delta < -0.5

    # Fails closed if price is below intrinsic value
    bad_delta, bad_sigma = kdn.compute_delta_from_price(50.0, 25600.0, 25500.0, expiry, now_ist, "CE")
    assert bad_delta is None and bad_sigma is None


def test_holiday_expiry_and_stop_file_guards(tmp_path: Path):
    now_ist = datetime(2026, 12, 10, 9, 30, tzinfo=IST)
    cfg = _base_cfg(tmp_path)

    with patch("common.calendar_utils.check_nse_holiday", return_value=False):
        assert kdn.resolve_skip_reason(now_ist, cfg, FakeRedis({"is_market_holiday": "yes"})) == "Redis is_market_holiday=yes"
        assert kdn.resolve_skip_reason(now_ist, cfg, FakeRedis({"is_market_holiday": "no", "is_nifty_expiry_day": "yes"})) == "Redis is_nifty_expiry_day=yes"

        cfg_no_exp = _base_cfg(tmp_path, skip_expiry_day=False)
        assert kdn.resolve_skip_reason(now_ist, cfg_no_exp, FakeRedis({"is_market_holiday": "no", "is_nifty_expiry_day": "yes"})) is None

    Path(cfg.kill_switch_file).write_text("halt", encoding="utf-8")
    assert "Kill switch" in (kdn.resolve_skip_reason(now_ist, cfg, FakeRedis()) or "")


def test_signals_db_fresh_row_triggers_dry_run_without_locking_live(tmp_path: Path, monkeypatch):
    now_ist = datetime(2026, 12, 10, 9, 35, 15, tzinfo=IST)
    _create_signals_db(
        tmp_path, now_ist,
        row_ts=int(now_ist.timestamp()) - 15,
        spot=25605.0,
        ce_strike=25600, ce_delta=0.6120, ce_ltp=215.0,
        pe_strike=25650, pe_delta=-0.6010, pe_ltp=205.0,
    )
    cfg = _base_cfg(tmp_path, dry_run=True, lots=1, limit_price_buffer_pct=1.0)
    monkeypatch.setenv("TEST_MODE", "true")
    monkeypatch.setenv("NIFTY_LOT_SIZE", "65")
    redis = FakeRedis({"is_market_holiday": "no", "is_nifty_expiry_day": "no", "nifty_next_option_expiry_date": "2026-12-15"})

    with patch("common.calendar_utils.check_nse_holiday", return_value=False), \
         patch("config.get_redis_client", return_value=redis), \
         patch("common.kotak_neo_adapter.KotakNeoAdapter._post_order_request") as mock_post_order:
        res = kdn.run_single_iteration(cfg=cfg, now_ist=now_ist, redis_client=redis)

    assert res["status"] == "DRY_RUN_TRIGGERED"
    assert res["decision"] == "TRIGGER_ENTRY"
    assert res["delta_sum"] == pytest.approx(0.0110, abs=1e-6)
    assert res["source"].startswith("signals_db(")
    assert (res["call_strike"], res["put_strike"]) == (25600, 25650)  # ITM1 pair
    assert not mock_post_order.called
    assert kdn.get_live_entry_today(Path(cfg.state_db_path), "2026-12-10") is None


def test_delta_out_of_threshold_skips_entry(tmp_path: Path, monkeypatch):
    now_ist = datetime(2026, 12, 10, 9, 35, 15, tzinfo=IST)
    _create_signals_db(
        tmp_path, now_ist,
        row_ts=int(now_ist.timestamp()) - 10,
        spot=25602.35,
        ce_strike=25600, ce_delta=0.6120,
        pe_strike=25650, pe_delta=-0.5568,
    )
    cfg = _base_cfg(tmp_path, dry_run=False)
    redis = FakeRedis({"is_market_holiday": "no", "is_nifty_expiry_day": "no", "nifty_next_option_expiry_date": "2026-12-15"})

    with patch("common.calendar_utils.check_nse_holiday", return_value=False):
        res = kdn.run_single_iteration(cfg=cfg, now_ist=now_ist, redis_client=redis)

    assert res["status"] == "SKIP_DELTA_OUT_OF_RANGE"
    assert res["delta_sum"] == pytest.approx(0.0552, abs=1e-6)
    assert res["entered"] is False


def test_stale_signals_db_skips_the_minute_by_default(tmp_path: Path):
    now_ist = datetime(2026, 12, 10, 9, 40, 15, tzinfo=IST)
    _create_signals_db(
        tmp_path, now_ist,
        row_ts=int(now_ist.timestamp()) - 300,  # 300s old > 180s limit
        spot=25600.0,
        ce_strike=25550, ce_delta=0.90,
        pe_strike=25650, pe_delta=-0.10,
    )
    cfg = _base_cfg(tmp_path, dry_run=True)
    assert cfg.allow_bs_fallback is False
    redis = FakeRedis({"is_market_holiday": "no", "is_nifty_expiry_day": "no", "nifty_next_option_expiry_date": "2026-12-15"})

    with patch("common.calendar_utils.check_nse_holiday", return_value=False), \
         patch.object(kdn, "fetch_kotak_bs_snapshot") as mock_fallback:
        res = kdn.run_single_iteration(cfg=cfg, now_ist=now_ist, redis_client=redis)

    assert res["status"] == "SKIP_STALE_SIGNALS"
    assert res["entered"] is False
    assert res["reason"].startswith("signals_db_stale:")
    assert not mock_fallback.called


def test_stale_signals_db_falls_back_to_kotak_black_scholes_when_enabled(tmp_path: Path, monkeypatch):
    now_ist = datetime(2026, 12, 10, 9, 40, 15, tzinfo=IST)
    t_years = (datetime(2026, 12, 15, 15, 30, tzinfo=IST) - now_ist).total_seconds() / (365.0 * 24.0 * 3600.0)

    # Create a stale row (120s old > 90s limit)
    _create_signals_db(
        tmp_path, now_ist,
        row_ts=int(now_ist.timestamp()) - 300,
        spot=25500.0,
        ce_strike=25400, ce_delta=0.90,
        pe_strike=25600, pe_delta=-0.10,
    )

    spot = 25600.0
    # Spot exactly on a strike: ITM1 CE = 25550 (below), PE = 25650 (above)
    ce_ltp = kdn.bs_option_price_r0(spot, 25550.0, t_years, 0.16, "CE")
    pe_ltp = kdn.bs_option_price_r0(spot, 25650.0, t_years, 0.16, "PE")

    cfg = _base_cfg(tmp_path, dry_run=True, allow_bs_fallback=True)
    redis = FakeRedis({"is_market_holiday": "no", "is_nifty_expiry_day": "no", "nifty_next_option_expiry_date": "2026-12-15"})

    fake_adapter = MagicMock()
    fake_adapter._endpoint.side_effect = lambda path, _tok: f"https://gw.kotak.test{path}"
    fake_adapter._headers.return_value = {"Auth": "t"}

    def fake_quote(_adapter, _tok, neosym):
        if "Nifty 50" in neosym:
            return spot, spot
        if "CE" in neosym or "111" in neosym:
            return ce_ltp, ce_ltp + 0.2
        return pe_ltp, pe_ltp + 0.2

    with patch("common.calendar_utils.check_nse_holiday", return_value=False), \
         patch("common.entry_order_manager.get_broker_token", return_value="LIVE_TOK"), \
         patch("common.broker_adapters.get_broker_adapter", return_value=fake_adapter), \
         patch("common.kotak_neo_adapter.resolve_kotak_option_contract", side_effect=[
             {"instrument_token": "111", "trading_symbol": "NIFTY26D1525550CE", "option_type": "CE"},
             {"instrument_token": "222", "trading_symbol": "NIFTY26D1525650PE", "option_type": "PE"},
         ]), \
         patch.object(kdn, "_fetch_kotak_quote", side_effect=fake_quote):
        res = kdn.run_single_iteration(cfg=cfg, now_ist=now_ist, redis_client=redis)

    assert res["source"].startswith("kotak_bs_fallback(signals_db_stale:")
    assert res["atm_strike"] == 25600
    assert res["call_strike"] == 25550
    assert res["put_strike"] == 25650


def test_live_entry_places_paired_limit_buys_and_enforces_daily_guard(tmp_path: Path, monkeypatch):
    now_ist = datetime(2026, 12, 10, 9, 45, 15, tzinfo=IST)
    _create_signals_db(
        tmp_path, now_ist,
        row_ts=int(now_ist.timestamp()) - 10,
        spot=25600.0,
        ce_strike=25550, ce_delta=0.6050, ce_ltp=210.0,
        pe_strike=25650, pe_delta=-0.6000, pe_ltp=200.0,
    )
    cfg = _base_cfg(tmp_path, dry_run=False, fill_timeout_seconds=1.0, fill_poll_interval_seconds=0.1)
    redis = FakeRedis({
        "is_market_holiday": "no",
        "is_nifty_expiry_day": "no",
        "nifty_next_option_expiry_date": "2026-12-15",
        "NIFTY_LOT_SIZE": "65",
    })

    fake_adapter = MagicMock()
    fake_adapter.sid = "sid1"
    fake_adapter.base_url = "https://gw.kotak.test"
    fake_adapter._endpoint.side_effect = lambda path, _tok: f"https://gw.kotak.test{path}"
    fake_adapter._headers.return_value = {"Auth": "t"}
    fake_adapter._post_order_request.side_effect = [
        {"success": True, "order_id": "KDN-CE-1", "response": {"stat": "Ok"}},
        {"success": True, "order_id": "KDN-PE-1", "response": {"stat": "Ok"}},
    ]
    fake_adapter.fetch_order_book.return_value = [
        {"order_id": "KDN-CE-1", "status": "complete", "filled_quantity": 65},
        {"order_id": "KDN-PE-1", "status": "complete", "filled_quantity": 65},
    ]

    class NoopLock:
        def __enter__(self):
            return True
        def __exit__(self, *args):
            return False

    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("DISCORD_URL", raising=False)

    with patch("common.calendar_utils.check_nse_holiday", return_value=False), \
         patch("config.get_redis_client", return_value=redis), \
         patch("common.entry_order_manager.get_broker_token", return_value="LIVE_TOK"), \
         patch("common.entry_order_manager.preflight_entry", return_value=(True, "ok", {})), \
         patch("common.entry_order_manager.fetch_broker_positions", return_value={"data": []}), \
         patch("common.broker_adapters.get_broker_adapter", return_value=fake_adapter), \
         patch("common.kotak_neo_adapter.resolve_kotak_option_contract", side_effect=[
             {"instrument_token": "111", "trading_symbol": "NIFTY26D1525550CE", "option_type": "CE", "strike": 25550},
             {"instrument_token": "222", "trading_symbol": "NIFTY26D1525650PE", "option_type": "PE", "strike": 25650},
         ]), \
         patch("common.unified_strategy_store.broker_execution_lock", return_value=NoopLock()):
        res1 = kdn.run_single_iteration(cfg=cfg, now_ist=now_ist, redis_client=redis)
        # Second call on the same day must be blocked by SQLite daily guard (even after simulated restart)
        res2 = kdn.run_single_iteration(cfg=cfg, now_ist=now_ist + timedelta(minutes=1), redis_client=redis)

    assert res1["status"] == "FILLED"
    assert res1["entered"] is True
    assert fake_adapter._post_order_request.call_count == 2
    ce_payload = fake_adapter._post_order_request.call_args_list[0].args[2]
    assert ce_payload["pt"] == "L"
    assert ce_payload["qt"] == "65"
    assert ce_payload["tt"] == "B"

    assert res2["status"] == "ALREADY_ENTERED_TODAY"
    saved = kdn.get_live_entry_today(Path(cfg.state_db_path), "2026-12-10")
    assert saved is not None
    assert saved["call_order_id"] == "KDN-CE-1"
    assert saved["put_order_id"] == "KDN-PE-1"
    # hand-off to kotak_delta_neutral_exit.py
    assert saved["status"] == "FILLED"
    assert (saved["call_token"], saved["put_token"]) == ("111", "222")
    assert saved["exit_owner"] == "KDN-EXIT" and saved["filled_at_ist"]
    assert (saved["call_strike"], saved["put_strike"]) == (25550, 25650)


def test_partial_fill_timeout_unwinds_filled_leg(tmp_path: Path):
    now_ist = datetime(2026, 12, 10, 9, 50, 15, tzinfo=IST)
    _create_signals_db(
        tmp_path, now_ist,
        row_ts=int(now_ist.timestamp()) - 10,
        spot=25600.0,
        ce_strike=25550, ce_delta=0.6000, ce_ltp=210.0,
        pe_strike=25650, pe_delta=-0.6000, pe_ltp=200.0,
    )
    cfg = _base_cfg(tmp_path, dry_run=False, fill_timeout_seconds=0.05, fill_poll_interval_seconds=0.02)
    redis = FakeRedis({"is_market_holiday": "no", "is_nifty_expiry_day": "no", "nifty_next_option_expiry_date": "2026-12-15", "NIFTY_LOT_SIZE": "65"})

    fake_adapter = MagicMock()
    fake_adapter._endpoint.side_effect = lambda path, _tok: f"https://gw.kotak.test{path}"
    fake_adapter._headers.return_value = {"Auth": "t"}
    fake_adapter._post_order_request.side_effect = [
        {"success": True, "order_id": "KDN-CE-1", "response": {"stat": "Ok"}},
        {"success": True, "order_id": "KDN-PE-1", "response": {"stat": "Ok"}},
    ]
    fake_adapter.fetch_order_book.return_value = [
        {"order_id": "KDN-CE-1", "status": "complete", "filled_quantity": 65},
        {"order_id": "KDN-PE-1", "status": "open", "filled_quantity": 0},
    ]
    fake_adapter.cancel_order.return_value = {"success": True}
    fake_adapter.place_exit_order_market.return_value = {"success": True, "order_id": "UNWIND-1"}

    class NoopLock:
        def __enter__(self):
            return True
        def __exit__(self, *args):
            return False

    with patch("common.calendar_utils.check_nse_holiday", return_value=False), \
         patch("config.get_redis_client", return_value=redis), \
         patch("common.entry_order_manager.get_broker_token", return_value="LIVE_TOK"), \
         patch("common.entry_order_manager.preflight_entry", return_value=(True, "ok", {})), \
         patch("common.entry_order_manager.fetch_broker_positions", return_value={"data": []}), \
         patch("common.broker_adapters.get_broker_adapter", return_value=fake_adapter), \
         patch("common.kotak_neo_adapter.resolve_kotak_option_contract", side_effect=[
             {"instrument_token": "111", "trading_symbol": "NIFTY26D1525550CE", "option_type": "CE", "strike": 25550},
             {"instrument_token": "222", "trading_symbol": "NIFTY26D1525650PE", "option_type": "PE", "strike": 25650},
         ]), \
         patch("common.unified_strategy_store.broker_execution_lock", return_value=NoopLock()):
        res = kdn.run_single_iteration(cfg=cfg, now_ist=now_ist, redis_client=redis)

    assert res["status"] == "ROLLED_BACK"
    fake_adapter.cancel_order.assert_called_once_with("LIVE_TOK", "KDN-PE-1")
    fake_adapter.place_exit_order_market.assert_called_once()


def test_load_config_yaml_and_fallback_parser(tmp_path: Path):
    cfg_file = tmp_path / "custom.yaml"
    cfg_file.write_text(
        'window_start_ist: "09:25"\n'
        'window_end_ist: "10:45"\n'
        "allowed_weekdays: [4] # Friday only\n"
        "strike_step: 50 # inline comment\n"
        "delta_threshold: 0.02\n"
        "DRY_RUN: true\n"
        "skip_expiry_day: false\n"
        "allow_bs_fallback: true\n",
        encoding="utf-8",
    )
    loaded = kdn.load_config(cfg_file)
    assert loaded.window_start_ist == "09:25"
    assert loaded.allowed_weekdays == (4,)
    assert loaded.strike_step == 50
    assert loaded.allow_bs_fallback is True
    assert loaded.delta_threshold == pytest.approx(0.02)
    assert loaded.dry_run is True
    assert loaded.skip_expiry_day is False

    flat = kdn._fallback_parse_flat_yaml(cfg_file.read_text(encoding="utf-8"))
    assert flat["allowed_weekdays"] == [4]
    assert flat["DRY_RUN"] is True
    assert flat["strike_step"] == 50
    assert flat["skip_expiry_day"] is False
    assert flat["allow_bs_fallback"] is True


def test_allowed_weekdays_guard_and_default_config(tmp_path: Path):
    thursday_ist = datetime(2026, 12, 10, 9, 35, tzinfo=IST)  # weekday() == 3 (Thursday)
    friday_ist = datetime(2026, 12, 11, 9, 35, tzinfo=IST)    # weekday() == 4 (Friday)
    cfg = _base_cfg(tmp_path, allowed_weekdays=(4,))
    redis = FakeRedis({"is_market_holiday": "no", "is_nifty_expiry_day": "no"})

    with patch("common.calendar_utils.check_nse_holiday", return_value=False):
        assert "allowed_weekdays" in (kdn.resolve_skip_reason(thursday_ist, cfg, redis) or "")
        assert kdn.resolve_skip_reason(friday_ist, cfg, redis) is None

    # Shipped default config: Mon-Fri (Redis skips expiry/holidays), 09:30 start, no BS fallback.
    # DRY_RUN is a deployment switch (true = paper, false = live), so it is not pinned here; the test
    # test_shipped_yaml_files_agree_on_product_and_dry_run checks both YAML files agree on it.
    default_cfg = kdn.load_config()
    # allowed_weekdays is a deployment choice (e.g. [4] = Friday only); only check it is a valid Mon-Fri subset
    assert default_cfg.allowed_weekdays and set(default_cfg.allowed_weekdays) <= {0, 1, 2, 3, 4}
    assert default_cfg.window_start_ist == "09:30"
    assert default_cfg.allow_bs_fallback is False
    assert default_cfg.product == "NRML"


def test_row_as_old_as_the_live_feed_is_accepted(tmp_path: Path):
    """11-Dec-2026: signals rows were always 135 s old at the :15 tick; that must not skip the minute."""
    now_ist = datetime(2026, 12, 11, 9, 30, 15, tzinfo=IST)
    _create_signals_db(
        tmp_path, now_ist,
        row_ts=int(now_ist.timestamp()) - 135,
        spot=25600.0,
        ce_strike=25550, ce_delta=0.90,
        pe_strike=25650, pe_delta=-0.10,
    )
    shipped = kdn.load_config().signals_max_age_seconds          # the value in the YAML you deploy
    cfg = _base_cfg(tmp_path, dry_run=True, signals_max_age_seconds=shipped)
    redis = FakeRedis({"is_market_holiday": "no", "is_nifty_expiry_day": "no", "nifty_next_option_expiry_date": "2026-12-15"})
    with patch("common.calendar_utils.check_nse_holiday", return_value=False):
        res = kdn.run_single_iteration(cfg=cfg, now_ist=now_ist, redis_client=redis)
    assert res["status"] != "SKIP_STALE_SIGNALS"
