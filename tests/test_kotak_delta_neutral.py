"""Tests for the intraday delta-neutral track: BUY changes + SELL (exit) state machine.

Run:  python -m pytest tests/test_kotak_delta_neutral.py -q
No broker, Redis or network is used: the exit engine runs against PaperBroker with scripted prices.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import sqlite3
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
for p in (str(REPO_ROOT), str(REPO_ROOT / "scripts")):
    if p not in sys.path:
        sys.path.insert(0, p)

import kotak_delta_neutral_buy as kdn  # noqa: E402
import kotak_delta_neutral_exit as x  # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30))
DAY = datetime(2026, 12, 11, 9, 46, 0, tzinfo=IST)  # a Friday, non-expiry


@pytest.fixture(autouse=True)
def _no_discord(monkeypatch):
    monkeypatch.setattr(kdn, "send_discord_alert", lambda *a, **k: True)


# ---------------------------------------------------------------------------
# BUY
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "spot, atm, ce, pe",
    [
        (25963.0, 25950, 25950, 26000),   # the worked example
        (25950.0, 25950, 25900, 26000),   # exactly on a strike: strictly below / strictly above
        (25974.9, 25950, 25950, 26000),
        (25980.0, 26000, 25950, 26000),
        (26001.0, 26000, 26000, 26050),
    ],
)
def test_itm1_strikes_ce_below_pe_above(spot, atm, ce, pe):
    got_atm, got_ce, got_pe = kdn.select_itm1_strikes(spot, strike_step=50)
    assert (got_atm, got_ce, got_pe) == (atm, ce, pe)
    assert got_ce < spot < got_pe  # CE is ITM (below), PE is ITM (above)


def _make_signals_db(dir_: Path, now: datetime, age_s: int = 10, spot: float = 25963.0) -> None:
    conn = sqlite3.connect(dir_ / f"signals_data_{now:%Y_%m}.db")
    conn.execute("CREATE TABLE market_data (id INTEGER PRIMARY KEY, pk TEXT, ts INTEGER, price REAL, data TEXT)")
    surface = {
        "25950": {"CALL": {"delta": 0.53, "ltp": 220.0, "ask_price": 221.0, "bid_price": 219.0}},
        "26000": {"PUT": {"delta": -0.52, "ltp": 210.0, "ask_price": 211.0, "bid_price": 209.0}},
    }
    conn.execute(
        "INSERT INTO market_data(pk, ts, price, data) VALUES (?,?,?,?)",
        ("INDEX#NIFTY50", int(now.timestamp()) - age_s, spot, json.dumps({"price": spot, "option_chain_surface": surface})),
    )
    conn.commit()
    conn.close()


def test_snapshot_uses_itm1_pair(tmp_path):
    cfg = kdn.DeltaNeutralConfig(signals_db_dir=str(tmp_path))
    _make_signals_db(tmp_path, DAY)
    snap, status = kdn.read_signals_db_snapshot(now_ist=DAY, cfg=cfg)
    assert status == "ok"
    assert (snap["call_strike"], snap["put_strike"]) == (25950, 26000)
    assert snap["delta_sum"] == pytest.approx(0.01)


class _FakeRedis:
    def __init__(self, data=None):
        self.data = data or {}

    def get(self, key):
        return self.data.get(key)


def test_stale_signals_row_skips_the_minute(tmp_path):
    cfg = kdn.DeltaNeutralConfig(
        signals_db_dir=str(tmp_path), log_dir=str(tmp_path / "logs"), state_db_path=str(tmp_path / "s.db"), dry_run=True
    )
    _make_signals_db(tmp_path, DAY, age_s=600)  # 10 minutes old
    redis = _FakeRedis({"nifty_next_option_expiry_date": "2026-12-15"})
    res = kdn.run_single_iteration(cfg=cfg, now_ist=DAY, force=True, redis_client=redis)
    assert res["status"] == "SKIP_STALE_SIGNALS"
    assert res["entered"] is False


def test_ledger_gets_handoff_columns_on_an_old_database(tmp_path):
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE daily_entries (trade_date TEXT PRIMARY KEY, entered_at_ist TEXT NOT NULL, status TEXT NOT NULL)")
    conn.commit()
    conn.close()
    conn = kdn._connect_state_db(db)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_entries)")}
    conn.close()
    assert {"call_token", "put_token", "call_avg_price", "put_avg_price", "filled_at_ist", "exit_owner"} <= cols


def _patch_mock_broker(monkeypatch, positions_flat=True):
    import common.entry_order_manager as eom
    import common.unified_strategy_store as uss
    from common.broker_adapters import MOCK_TOKEN

    monkeypatch.setattr(eom, "get_broker_token", lambda b, redis_client=None: MOCK_TOKEN)
    monkeypatch.setattr(eom, "preflight_entry", lambda **kw: (True, "", {}))
    monkeypatch.setattr(eom, "fetch_broker_positions", lambda b, t: [])
    if not positions_flat:
        monkeypatch.setattr(eom, "verify_positions_flat", lambda *a, **k: (False, {"call_net": 65, "put_net": 0}))
    monkeypatch.setattr(uss, "get_redis_client", lambda: None)


def _snapshot():
    return {
        "source": "signals_db(age=10.0s)", "spot_ltp": 25963.0, "atm_strike": 25950,
        "call_strike": 25950, "put_strike": 26000, "call_delta": 0.53, "put_delta": -0.52, "delta_sum": 0.01,
        "call_ltp": 220.0, "put_ltp": 210.0, "call_ref_price": 221.0, "put_ref_price": 211.0,
        "call_contract": {"trading_symbol": "NIFTY25950CE", "instrument_token": "11111", "option_type": "CE"},
        "put_contract": {"trading_symbol": "NIFTY26000PE", "instrument_token": "22222", "option_type": "PE"},
    }


def test_live_entry_marks_filled_and_hands_off(monkeypatch, tmp_path):
    _patch_mock_broker(monkeypatch)
    cfg = kdn.DeltaNeutralConfig(dry_run=False, state_db_path=str(tmp_path / "s.db"), log_dir=str(tmp_path))
    res = kdn._execute_paired_kotak_limit_entry(
        snapshot=_snapshot(), cfg=cfg, expiry_date=date(2026, 12, 15), now_ist=DAY,
        state_db_path=tmp_path / "s.db", day_logger=logging.getLogger("t"),
    )
    assert res["status"] == "FILLED"
    row = kdn.get_live_entry_today(tmp_path / "s.db", DAY.date().isoformat())
    assert row["status"] == "FILLED"
    assert (row["call_token"], row["put_token"]) == ("11111", "22222")
    assert row["call_avg_price"] == 221.0 and row["put_avg_price"] == 211.0  # mock: falls back to ref price
    assert row["exit_owner"] == "KDN-EXIT" and row["filled_at_ist"]


def test_buy_refuses_when_position_already_open(monkeypatch, tmp_path):
    _patch_mock_broker(monkeypatch, positions_flat=False)
    cfg = kdn.DeltaNeutralConfig(dry_run=False, state_db_path=str(tmp_path / "s.db"), log_dir=str(tmp_path))
    res = kdn._execute_paired_kotak_limit_entry(
        snapshot=_snapshot(), cfg=cfg, expiry_date=date(2026, 12, 15), now_ist=DAY,
        state_db_path=tmp_path / "s.db", day_logger=logging.getLogger("t"),
    )
    assert res["status"] == "POSITION_ALREADY_OPEN"
    assert kdn.get_live_entry_today(tmp_path / "s.db", DAY.date().isoformat()) is None


class _KeyRedis:
    def __init__(self, keys):
        self.keys = keys

    def scan_iter(self, match=None):
        return iter(self.keys)


def test_buy_refuses_when_tue_thu_cycle_on_kotak_owns_the_same_contract(monkeypatch, tmp_path):
    _patch_mock_broker(monkeypatch)
    monkeypatch.setattr(kdn, "get_redis_client", lambda: _KeyRedis([b"fno:kotak:enabled:tue:2026-12-15:25950:CE"]))
    cfg = kdn.DeltaNeutralConfig(dry_run=False, state_db_path=str(tmp_path / "s.db"), log_dir=str(tmp_path))
    res = kdn._execute_paired_kotak_limit_entry(
        snapshot=_snapshot(), cfg=cfg, expiry_date=date(2026, 12, 15), now_ist=DAY,
        state_db_path=tmp_path / "s.db", day_logger=logging.getLogger("t"),
    )
    assert res["status"] == "SHARED_CONTRACT"
    assert kdn.get_live_entry_today(tmp_path / "s.db", DAY.date().isoformat()) is None


def test_shared_contract_check_ignores_other_brokers_strikes_and_expiries():
    other = [
        b"fno:upstox:enabled:tue:2026-12-15:25950:CE",   # other broker: no collision
        b"fno:kotak:enabled:tue:2026-12-15:25900:CE",    # other strike
        b"fno:kotak:enabled:thu:2026-12-22:25950:CE",    # other expiry
        b"fno:kotak:enabled:tue:2026-12-15:25950:PE",    # same strike, other side
    ]
    orig = kdn.get_redis_client
    kdn.get_redis_client = lambda: _KeyRedis(other)
    try:
        assert kdn._shared_contract_conflict(25950, 26000, "C", "P", date(2026, 12, 15)) is None
        kdn.get_redis_client = lambda: _KeyRedis(other + [b"fno:kotak:enabled:thu:2026-12-15:26000:PE"])
        assert "P" in kdn._shared_contract_conflict(25950, 26000, "C", "P", date(2026, 12, 15))
    finally:
        kdn.get_redis_client = orig


def test_shared_contract_check_fails_open_when_redis_is_down():
    orig = kdn.get_redis_client
    def boom():
        raise ConnectionError("redis down")
    kdn.get_redis_client = boom
    try:
        assert kdn._shared_contract_conflict(25950, 26000, "C", "P", date(2026, 12, 15)) is None
    finally:
        kdn.get_redis_client = orig


# ---------------------------------------------------------------------------
# SELL engine helpers
# ---------------------------------------------------------------------------
class Clock:
    def __init__(self, start: datetime):
        self.t = start

    def __call__(self) -> datetime:
        return self.t

    def advance(self, seconds: float = 2.0) -> None:
        self.t += timedelta(seconds=seconds)


class Rig:
    """Engine + paper broker + scripted prices (CE entered at 220, PE at 210, qty 65)."""

    def __init__(self, tmp_path: Path, start: datetime = DAY, **cfg_over):
        self.tmp = tmp_path
        self.cfg = x.ExitConfig(
            state_db_path=str(tmp_path / "s.db"), log_dir=str(tmp_path / "logs"),
            kill_switch_file=str(tmp_path / "STOP"), signals_db_dir=str(tmp_path), **cfg_over,
        )
        self.prices = {"CE": 220.0, "PE": 210.0}
        self.clock = Clock(start)
        self.store = x.StateStore(tmp_path / "s.db")
        self.alerts: list[str] = []
        self.broker = x.PaperBroker(lambda leg: self.prices[leg.side], self.cfg.paper_sl_limit_buffer_pct)
        self.engine = self._engine(first=True)

    def _entry(self) -> x.EntryRecord:
        legs = {
            "CE": x.Leg("CE", "N25950CE", "1", 25950, 65, 220.0),
            "PE": x.Leg("PE", "N26000PE", "2", 26000, 65, 210.0),
        }
        return x.EntryRecord(self.clock().date().isoformat(), "FILLED", 65, legs)

    def _engine(self, first: bool) -> x.ExitEngine:
        entry = self._entry()
        if first:
            for leg in entry.legs.values():
                self.broker.open_position(leg, leg.qty)
        return x.ExitEngine(
            self.cfg, self.broker, self.store, entry, self.clock,
            notify=lambda t, d, c: self.alerts.append(t), log=logging.getLogger("kdn_test"), paper=True,
        )

    def restart(self) -> None:
        """Simulate a process restart: new broker object and new engine, same SQLite state."""
        self.broker = x.PaperBroker(lambda leg: self.prices[leg.side], self.cfg.paper_sl_limit_buffer_pct)
        self.engine = self._engine(first=False)

    def step(self, ce: float | None = None, pe: float | None = None, n: int = 1) -> str:
        if ce is not None:
            self.prices["CE"] = ce
        if pe is not None:
            self.prices["PE"] = pe
        for _ in range(n):
            self.engine.tick()
            self.clock.advance(2)
        return self.engine.state

    @property
    def ce(self) -> x.Leg:
        return self.engine.legs["CE"]

    @property
    def pe(self) -> x.Leg:
        return self.engine.legs["PE"]


def sold_qty(broker: x.PaperBroker, symbol: str) -> int:
    """Total quantity sold in filled orders: must never exceed what was bought (no accidental short)."""
    return sum(o["filled_qty"] for o in broker.orders.values() if o["leg"]["symbol"] == symbol)


# ---------------------------------------------------------------------------
# SELL engine scenarios
# ---------------------------------------------------------------------------
def test_protect_places_minus_8_stops_on_both_legs(tmp_path):
    r = Rig(tmp_path)
    assert r.step() == x.HOLD_BOTH
    assert (r.ce.sl_trigger, r.pe.sl_trigger) == (212.0, 202.0)
    assert r.broker.order(r.ce.sl_oid).status == "trigger_pending"


def test_example_day_loser_cut_trail_and_exit(tmp_path):
    """The worked example: PE -8, CE trails 232 -> 310 and exits at 270 = +42 points."""
    r = Rig(tmp_path)
    r.step(n=2)
    assert r.step(ce=232.0, pe=202.0) == x.HOLD_ONE          # PE stop fills, CE stop moves to 232-30
    assert r.pe.state == x.LEG_EXITED and r.pe.exit_price == 202.0
    assert r.ce.sl_trigger == 202.0 and r.engine.cut_price == 232.0
    r.step(ce=292.0)                                          # 60 above the cut price: trailing arms
    assert r.engine.trailing and r.ce.sl_trigger == 252.0
    r.step(ce=310.0)
    assert r.ce.sl_trigger == 270.0                           # best 310 - 40
    assert r.step(ce=270.0) == x.DONE                         # stop fills
    assert r.engine.result["reason"] == "TRAIL_SL"
    assert r.engine.result["points"] == pytest.approx(42.0)
    assert r.broker.positions == {"N25950CE": 0, "N26000PE": 0}


def test_kept_leg_stopped_out_without_trailing(tmp_path):
    r = Rig(tmp_path)
    r.step(n=2)
    r.step(ce=232.0, pe=202.0)
    assert r.step(ce=200.0) == x.DONE                         # 232-30 = 202 stop; fills at 200
    assert r.engine.result["reason"] == "KEPT_SL"
    assert r.engine.result["points"] == pytest.approx(-8.0 + (200.0 - 220.0))


def test_both_stops_in_one_tick(tmp_path):
    r = Rig(tmp_path)
    r.step(n=2)
    assert r.step(ce=211.0, pe=201.0) == x.DONE
    assert r.engine.result["reason"] == "BOTH_SL"
    assert r.engine.result["points"] == pytest.approx(-18.0)


def test_trailing_stop_never_moves_down(tmp_path):
    r = Rig(tmp_path)
    r.step(n=2)
    r.step(ce=232.0, pe=202.0)
    r.step(ce=310.0)
    top = r.ce.sl_trigger
    r.step(ce=300.0)
    r.step(ce=290.0)
    assert r.ce.sl_trigger == top


def test_trail_breach_sells_when_stop_lags_behind_price(tmp_path):
    r = Rig(tmp_path)
    r.step(n=2)
    r.step(ce=232.0, pe=202.0)
    r.step(ce=292.0)
    r.step(ce=330.0)                                          # stop 290
    r.step(ce=335.0)                                          # +5 only, rate limited: stop stays 290
    assert r.ce.sl_trigger == 290.0
    r.step(ce=294.0, n=3)                                     # price fell through the 295 level
    assert r.ce.exit_reason == "TRAIL_BREACH" and r.ce.exit_price == 294.0
    assert r.engine.state == x.DONE


def test_triggered_but_unfilled_stop_goes_to_market(tmp_path):
    r = Rig(tmp_path)
    r.step(n=2)
    r.step(ce=200.0, pe=210.0, n=8)                           # gap below the stop-limit: never fills
    assert r.ce.exit_reason == "SL_UNFILLED_MARKET" and r.ce.exit_price == 200.0
    assert r.broker.positions["N25950CE"] == 0
    assert r.engine.state == x.HOLD_ONE                       # PE kept, stop moved to its price - 30
    assert r.pe.sl_trigger == 180.0


def test_stop_already_below_market_at_protect_time(tmp_path):
    r = Rig(tmp_path)
    r.prices["CE"] = 211.0                                    # already through the 212 stop
    r.step(n=4)
    assert r.ce.exit_reason == "STOP_ALREADY_HIT" and r.ce.exit_price == 211.0
    assert r.engine.state == x.HOLD_ONE


def test_time_exit_cancels_stop_then_sells_and_is_flat(tmp_path):
    r = Rig(tmp_path, start=datetime(2026, 12, 11, 15, 14, 55, tzinfo=IST))
    r.step(n=2)
    r.step(ce=232.0, pe=202.0)                                # HOLD_ONE just before 15:15
    sl_oid = r.ce.sl_oid
    assert r.engine.state in (x.HOLD_ONE, x.CLOSING, x.DONE)
    r.step(n=6)
    assert r.engine.state == x.DONE
    assert r.engine.result["reason"] == "TIME_EXIT"
    assert r.broker.order(sl_oid).status == "cancelled"
    assert r.broker.positions == {"N25950CE": 0, "N26000PE": 0}
    assert sold_qty(r.broker, "N25950CE") == 65 and sold_qty(r.broker, "N26000PE") == 65  # sold exactly once


def test_time_exit_with_both_legs_open(tmp_path):
    r = Rig(tmp_path, start=datetime(2026, 12, 11, 15, 14, 56, tzinfo=IST))
    r.step(n=8)
    assert r.engine.state == x.DONE and r.engine.result["reason"] == "TIME_EXIT"
    assert all(v == 0 for v in r.broker.positions.values())
    assert sold_qty(r.broker, "N25950CE") == 65 and sold_qty(r.broker, "N26000PE") == 65


def test_kill_switch_flattens(tmp_path):
    r = Rig(tmp_path)
    r.step(n=2)
    (tmp_path / "STOP").write_text("x")
    r.step(n=6)
    assert r.engine.state == x.DONE and r.engine.result["reason"] == "KILL_SWITCH"
    assert all(v == 0 for v in r.broker.positions.values())


def test_loss_cap_flattens(tmp_path):
    r = Rig(tmp_path, daily_loss_cap_pts=10.0)
    r.step(n=2)
    r.step(ce=214.0, pe=204.0, n=6)                           # -6 and -6: stops not hit, combined -12
    assert r.engine.state == x.DONE and r.engine.result["reason"] == "LOSS_CAP"
    assert r.engine.result["points"] == pytest.approx(-12.0)


def test_restart_resumes_from_saved_state(tmp_path):
    r = Rig(tmp_path)
    r.step(n=2)
    r.step(ce=232.0, pe=202.0)
    r.step(ce=292.0)
    oid, trig = r.ce.sl_oid, r.ce.sl_trigger
    r.restart()                                               # new objects, same database
    assert r.engine.state == x.HOLD_ONE and r.engine.trailing
    assert (r.ce.sl_oid, r.ce.sl_trigger) == (oid, trig)
    r.step(ce=310.0)
    assert r.ce.sl_trigger == 270.0
    assert r.step(ce=270.0) == x.DONE
    assert r.engine.result["points"] == pytest.approx(42.0)


def test_lost_stop_is_replaced_not_forgotten(tmp_path):
    r = Rig(tmp_path)
    r.step(n=2)
    r.broker.cancel(r.ce.sl_oid)                              # someone cancels the stop and does NOT sell
    r.step(n=20)                                              # 40 s: still inside the 60 s grace -> no new stop yet
    assert r.ce.sl_oid is None
    r.step(n=15)                                              # past 60 s -> stop is back
    assert r.ce.sl_oid and r.broker.order(r.ce.sl_oid).status == "trigger_pending"
    assert r.ce.sl_trigger == 212.0


def test_you_cancel_the_stop_and_sell_in_scalper_pro(tmp_path):
    """Your workflow: cancel the KDN stop in the portal, then sell the leg there. The script must stand down."""
    r = Rig(tmp_path)
    r.step(n=2)
    old_stop = r.ce.sl_oid
    r.broker.cancel(old_stop)                                 # 1. you cancel the stop
    r.step(n=5)                                               # 10 s later...
    stops_now = [o for o in r.broker.orders.values() if o["kind"] == "SL" and o["leg"]["symbol"] == "N25950CE"
                 and o["status"] == "trigger_pending"]
    assert stops_now == []                                    # script has NOT re-placed it (your sell is not blocked)
    r.broker.positions["N25950CE"] = 0                        # 2. you sell CE in scalper-pro
    r.step(n=3)
    assert r.ce.state == x.LEG_EXITED and r.ce.exit_reason == "EXTERNAL_EXIT"
    assert sold_qty(r.broker, "N25950CE") == 0                # script never sold CE itself
    assert r.engine.state in (x.CUT, x.HOLD_ONE)              # PE carries on under the normal cut rule
    r.step(n=40)
    assert not [o for o in r.broker.orders.values() if o["kind"] == "SL" and o["leg"]["symbol"] == "N25950CE"
                and o["status"] == "trigger_pending"]         # and no CE stop ever comes back


def test_price_hits_stop_level_during_the_grace_window(tmp_path):
    r = Rig(tmp_path)
    r.step(n=2)
    r.broker.cancel(r.ce.sl_oid)
    r.step(n=3)
    r.step(ce=211.0, n=3)                                     # falls through 212 while unprotected
    assert r.ce.state == x.LEG_EXITED and r.ce.exit_reason == "STOP_LOST_BELOW_MARKET"
    assert sold_qty(r.broker, "N25950CE") == 65


def test_events_are_logged(tmp_path):
    r = Rig(tmp_path)
    r.step(n=2)
    r.step(ce=232.0, pe=202.0)
    conn = sqlite3.connect(tmp_path / "s.db")
    actions = {row[0] for row in conn.execute("SELECT action FROM kdn_exit_events")}
    conn.close()
    assert {"SL_PLACED", "LEG_EXITED", "LOSER_OUT", "CUT_DONE"} <= actions


# ---------------------------------------------------------------------------
# Kotak adapter mapping (fake adapter - no network)
# ---------------------------------------------------------------------------
class _FakeAdapter:
    def __init__(self):
        self.book = []
        self.calls = []

    def fetch_order_book(self, token):
        return self.book

    def fetch_ltp(self, token, tok, sym, ex):
        return 215.5

    def place_exit_order_slm(self, token, position, qty, trigger, product=None, tag=""):
        self.calls.append(("slm", position["tradingsymbol"], qty, trigger, product))
        return {"success": True, "order_id": "K-1"}

    def _stop_limit_price(self, trigger):
        return round(trigger * 0.98 / 0.05) * 0.05

    def _endpoint(self, path, token):
        return "https://kotak.invalid" + path

    def _post_order_request(self, url, token, payload, action, jdata=False):
        self.calls.append(("post", action, url, jdata, dict(payload)))
        return {"success": True, "order_id": payload.get("no")}

    def cancel_order(self, token, oid):
        self.calls.append(("cancel", oid))
        return {"success": True}

    def place_exit_order_market(self, token, position, qty, product=None, tag=""):
        self.calls.append(("mkt", position["tradingsymbol"], qty, tag))
        return {"success": True, "order_id": "K-M"}


@pytest.fixture
def kotak(monkeypatch):
    import common.unified_strategy_store as uss

    monkeypatch.setattr(uss, "get_redis_client", lambda: None)
    b = x.KotakBroker.__new__(x.KotakBroker)
    b.adapter, b.product, b._token, b._orders = _FakeAdapter(), "NRML", "T", {}
    b._tok = lambda fresh=False: "T"
    return b


def _row(oid, status, **kw):
    base = {"order_id": oid, "status": status, "trading_symbol": "N25950CE", "transaction_type": "SELL",
            "order_type": "STOPLOSS_LIMIT", "quantity": 65, "filled_quantity": 0, "average_price": 0.0, "trigger_price": 212.0}
    base.update(kw)
    return base


def test_kotak_order_info_and_find_open_sl(kotak):
    kotak.adapter.book = [_row("A", "trigger_pending"), _row("B", "complete", filled_quantity=65, average_price=211.5)]
    kotak.refresh()
    leg = x.Leg("CE", "N25950CE", "1", 25950, 65, 220.0)
    assert kotak.order("A").status == "trigger_pending"
    done = kotak.order("B")
    assert (done.status, done.filled_qty, done.avg_price) == ("complete", 65, 211.5)
    assert kotak.find_open_sl(leg, 65, 212.0) == "A"
    assert kotak.order("missing") is None


def test_kotak_never_adopts_someone_elses_stop(kotak):
    leg = x.Leg("CE", "N25950CE", "1", 25950, 65, 220.0)
    kotak.adapter.book = [
        _row("BIG", "trigger_pending", quantity=130),                 # another track's lots on the same contract
        _row("FAR", "trigger_pending", trigger_price=150.0),          # same size but a different stop level
        _row("DONE", "complete", quantity=65),                        # not active
        _row("BUY", "trigger_pending", transaction_type="BUY"),       # wrong side
        _row("OTHER", "trigger_pending", trading_symbol="N26000PE"),  # other contract
    ]
    kotak.refresh()
    assert kotak.find_open_sl(leg, 65, 212.0) is None
    kotak.adapter.book.append(_row("MINE", "open", trigger_price=212.05))
    kotak.refresh()
    assert kotak.find_open_sl(leg, 65, 212.0) == "MINE"


def test_kotak_market_sell_never_sells_more_than_held(kotak, monkeypatch):
    leg = x.Leg("CE", "N25950CE", "1", 25950, 65, 220.0)
    monkeypatch.setattr(kotak, "_net_from_positions", lambda l: 0)
    assert kotak.market_sell(leg, 65, "KDN-EXIT") is None     # already flat -> no order
    assert not [c for c in kotak.adapter.calls if c[0] == "mkt"]
    monkeypatch.setattr(kotak, "_net_from_positions", lambda l: 40)
    assert kotak.market_sell(leg, 65, "KDN-EXIT") == "K-M"
    assert ("mkt", "N25950CE", 40, "KDN-EXIT") in kotak.adapter.calls


def test_kotak_place_modify_cancel_pass_through(kotak):
    leg = x.Leg("CE", "N25950CE", "1", 25950, 65, 220.0)
    assert kotak.place_sl(leg, 65, 212.0) == "K-1"
    kotak.modify_sl(leg, "K-1", 65, 202.0)
    assert kotak.cancel("K-1") is True
    kinds = [c[0] for c in kotak.adapter.calls]
    assert kinds == ["slm", "post", "cancel"]


def test_kotak_modify_uses_the_documented_jdata_body(kotak):
    """Kotak docs: Modify Order API body is ONE field `jData`; `no` names the order. Plain form -> "body invalid"."""
    leg = x.Leg("CE", "NIFTY26D1525700CE", "52800", 25700, 65, 175.65)
    kotak.adapter.book = [_row("261211000144694", "trigger_pending", trading_symbol="NIFTY26D1525700CE",
                               trigger_price=156.1, quantity=65)]
    kotak.refresh()
    kotak.modify_sl(leg, "261211000144694", 65, 206.1)
    _, action, url, jdata, body = kotak.adapter.calls[-1]
    assert action == "modify" and url.endswith("/quick/order/vr/modify") and jdata is True
    assert body["no"] == "261211000144694" and body["pt"] == "SL" and body["tt"] == "S"
    assert body["tp"] == "206.10" and float(body["pr"]) < 206.1 and body["qt"] == "65"
    assert body["ts"] == "NIFTY26D1525700CE" and body["tk"] == "52800"
    assert body["pc"] == "NRML" and body["es"] == "nse_fo" and body["rt"] == "DAY"


def test_kotak_refresh_failure_clears_cache_and_raises(kotak):
    kotak._orders = {"A": _row("A", "open")}

    def boom(token):
        raise RuntimeError("HTTP 500")

    kotak.adapter.fetch_order_book = boom
    with pytest.raises(x.BrokerError):
        kotak.refresh()
    assert kotak.order("A") is None                           # never act on stale order data


# ---------------------------------------------------------------------------
# End-to-end paper run through run() using a real signals DB + ledger
# ---------------------------------------------------------------------------
def test_run_paper_day_ends_flat_at_time_exit(tmp_path, monkeypatch):
    now = datetime(2026, 12, 11, 9, 28, 0, tzinfo=IST)
    clock = Clock(now)
    _make_signals_db(tmp_path, now)
    db = tmp_path / "s.db"
    kdn._connect_state_db(db).close()
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO dry_run_events(trade_date, recorded_at_ist, spot_ltp, call_strike, put_strike, call_delta, "
        "put_delta, delta_sum, delta_source, call_limit_price, put_limit_price, notes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (now.date().isoformat(), now.isoformat(), 25963.0, 25950, 26000, 0.53, -0.52, 0.01, "t", 223.0, 213.0, ""),
    )
    conn.commit()
    conn.close()
    cfg = x.ExitConfig(
        dry_run=True, state_db_path=str(db), log_dir=str(tmp_path / "logs"), signals_db_dir=str(tmp_path),
        kill_switch_file=str(tmp_path / "STOP"), poll_seconds=300.0,
    )

    def fake_sleep(sec):
        clock.advance(sec)

    # signals row age is relative to wall clock in the reader; the paper price source only needs the latest row
    rc = x.run(cfg, now_fn=clock, sleep_fn=fake_sleep)
    assert rc == 0
    st = x.StateStore(db).load(now.date().isoformat(), True)
    assert st["state"] == x.DONE
    assert st["result"]["reason"] == "TIME_EXIT"
    assert all(v == 0 for v in st["paper_broker"]["positions"].values())
    # second start the same day exits immediately
    assert x.run(cfg, now_fn=clock, sleep_fn=fake_sleep) == 0


def test_run_quits_quietly_when_no_entry_by_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr(kdn, "get_redis_client", lambda: _FakeRedis())
    now = datetime(2026, 12, 11, 10, 49, 0, tzinfo=IST)
    clock = Clock(now)
    db = tmp_path / "s.db"
    kdn._connect_state_db(db).close()
    cfg = x.ExitConfig(dry_run=False, state_db_path=str(db), log_dir=str(tmp_path / "logs"))
    rc = x.run(cfg, now_fn=clock, sleep_fn=lambda s: clock.advance(s), broker=x.PaperBroker(lambda l: None))
    assert rc == 0


def test_expiry_day_is_skipped_by_the_exit_watcher(tmp_path, monkeypatch):
    monkeypatch.setattr(kdn, "get_redis_client", lambda: _FakeRedis({"is_nifty_expiry_day": "yes"}))
    now = datetime(2026, 12, 15, 9, 29, 0, tzinfo=IST)
    assert x.no_trade_day_reason(now) == "Redis is_nifty_expiry_day=yes"
    monkeypatch.setattr(kdn, "get_redis_client", lambda: _FakeRedis({"is_market_holiday": "yes"}))
    assert x.no_trade_day_reason(now) == "Redis is_market_holiday=yes"
    monkeypatch.setattr(kdn, "get_redis_client", lambda: _FakeRedis({"is_nifty_expiry_day": "no"}))
    assert x.no_trade_day_reason(now) is None


def test_redis_failure_does_not_block_the_watcher(monkeypatch):
    def boom():
        raise ConnectionError("redis down")

    monkeypatch.setattr(kdn, "get_redis_client", boom)
    assert x.no_trade_day_reason(datetime(2026, 12, 11, 9, 29, tzinfo=IST)) is None


def test_paper_watcher_refuses_when_a_live_position_exists(tmp_path, monkeypatch):
    alerts = []
    monkeypatch.setattr(kdn, "send_discord_alert", lambda title, *a, **k: alerts.append(title) or True)
    now = datetime(2026, 12, 11, 9, 40, 0, tzinfo=IST)
    clock = Clock(now)
    db = tmp_path / "s.db"
    kdn._connect_state_db(db).close()
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO daily_entries(trade_date, entered_at_ist, status, call_strike, put_strike, call_symbol, put_symbol, "
        "quantity, dry_run) VALUES (?,?,?,?,?,?,?,?,0)",
        (now.date().isoformat(), now.isoformat(), "FILLED", 25950, 26000, "N25950CE", "N26000PE", 65),
    )
    conn.commit()
    conn.close()
    cfg = x.ExitConfig(dry_run=True, state_db_path=str(db), log_dir=str(tmp_path / "logs"))
    assert x.run(cfg, now_fn=clock, sleep_fn=lambda s: clock.advance(s)) == 3
    assert any("MODE MISMATCH" in a for a in alerts)


def test_live_watcher_loads_the_filled_ledger_row(tmp_path):
    now = datetime(2026, 12, 11, 9, 40, 0, tzinfo=IST)
    db = tmp_path / "s.db"
    kdn._connect_state_db(db).close()
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO daily_entries(trade_date, entered_at_ist, status, call_strike, put_strike, call_symbol, put_symbol, "
        "quantity, dry_run, call_token, put_token, call_avg_price, put_avg_price) VALUES (?,?,?,?,?,?,?,?,0,?,?,?,?)",
        (now.date().isoformat(), now.isoformat(), "FILLED", 25950, 26000, "N25950CE", "N26000PE", 65, "11", "22", 221.4, 210.9),
    )
    conn.commit()
    conn.close()
    cfg = x.ExitConfig(dry_run=False, state_db_path=str(db))
    status, entry = x.load_entry(cfg, now.date().isoformat(), False, db)
    assert status == "FILLED"
    ce, pe = entry.legs["CE"], entry.legs["PE"]
    assert (ce.symbol, ce.token, ce.strike, ce.qty, ce.entry_price) == ("N25950CE", "11", 25950, 65, 221.4)
    assert (pe.symbol, pe.token, pe.strike, pe.qty, pe.entry_price) == ("N26000PE", "22", 26000, 65, 210.9)


# ---------------------------------------------------------------------------
# Isolation: never sell or touch more than this track owns
# ---------------------------------------------------------------------------
def test_paper_never_adopts_a_foreign_stop_and_places_its_own(tmp_path):
    r = Rig(tmp_path)
    foreign = r.broker.place_sl(r.ce.__class__("CE", "N25950CE", "1", 25950, 130, 220.0), 130, 212.0)  # 130 lots-worth
    r.step(n=2)
    assert r.ce.sl_oid and r.ce.sl_oid != foreign
    assert r.broker.orders[r.ce.sl_oid]["qty"] == 65
    assert r.broker.order(foreign).status == "trigger_pending"      # untouched


def test_time_exit_sells_only_our_quantity_when_the_account_holds_more(tmp_path):
    r = Rig(tmp_path, start=datetime(2026, 12, 11, 15, 14, 55, tzinfo=IST))
    r.broker.positions["N25950CE"] = 130                              # another track holds 65 extra on the same contract
    r.step(n=10)
    assert r.engine.state == x.DONE
    assert sold_qty(r.broker, "N25950CE") == 65
    assert r.broker.positions["N25950CE"] == 65                       # the other 65 is still there


def _ledger(tmp_path, now, qty=65):
    db = tmp_path / "s.db"
    kdn._connect_state_db(db).close()
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO daily_entries(trade_date, entered_at_ist, status, call_strike, put_strike, call_symbol, put_symbol, "
        "quantity, dry_run) VALUES (?,?,?,?,?,?,?,?,0)",
        (now.date().isoformat(), now.isoformat(), "FILLED", 25950, 26000, "N25950CE", "N26000PE", qty),
    )
    conn.commit()
    conn.close()
    return db


class _FakeKotak:
    def __init__(self, product):
        self.sold, self.cancelled = [], []
        self._orders = {
            "OURS": {"trading_symbol": "N25950CE", "transaction_type": "SELL", "status": "trigger_pending", "quantity": 65},
            "THEIRS": {"trading_symbol": "N25950CE", "transaction_type": "SELL", "status": "trigger_pending", "quantity": 130},
            "UNRELATED": {"trading_symbol": "N24000CE", "transaction_type": "SELL", "status": "open", "quantity": 65},
        }

    def refresh(self):
        pass

    def cancel(self, oid):
        self.cancelled.append(oid)
        return True

    def _positions(self):
        return [
            {"tradingsymbol": "N25950CE", "net_quantity": 130, "instrument_token": "1"},
            {"tradingsymbol": "N26000PE", "net_quantity": 65, "instrument_token": "2"},
            {"tradingsymbol": "N24000CE", "net_quantity": 65, "instrument_token": "3"},
            {"tradingsymbol": "N26000PE", "net_quantity": 65, "instrument_token": "2", "product": "MIS"},   # other product: not ours
        ]

    def market_sell(self, leg, qty, tag):
        self.sold.append((leg.symbol, qty))
        return "M-" + leg.symbol


def test_watchdog_only_touches_our_contracts_and_our_quantity(tmp_path, monkeypatch):
    now = datetime(2026, 12, 11, 15, 18, 0, tzinfo=IST)
    db = _ledger(tmp_path, now)
    fake = {}
    monkeypatch.setattr(x, "KotakBroker", lambda product: fake.setdefault("b", _FakeKotak(product)))
    monkeypatch.setattr(x.time, "sleep", lambda s: None)
    cfg = x.ExitConfig(dry_run=False, state_db_path=str(db), log_dir=str(tmp_path / "logs"))
    assert x.flatten_only(cfg, now_fn=lambda: now) == 0
    b = fake["b"]
    assert b.cancelled == ["OURS"]                                    # the 130-qty order and other contracts are left alone
    assert sorted(b.sold) == [("N25950CE", 65), ("N26000PE", 65)]     # 130 held -> only 65 sold; unrelated contract untouched


def test_watchdog_refuses_when_ledger_quantity_is_missing(tmp_path, monkeypatch):
    now = datetime(2026, 12, 11, 15, 18, 0, tzinfo=IST)
    db = _ledger(tmp_path, now, qty=0)
    monkeypatch.setattr(x, "KotakBroker", lambda product: pytest.fail("must not touch the broker"))
    cfg = x.ExitConfig(dry_run=False, state_db_path=str(db), log_dir=str(tmp_path / "logs"))
    assert x.flatten_only(cfg, now_fn=lambda: now) == 1


def test_live_exit_refuses_when_buy_and_exit_products_differ(tmp_path, monkeypatch):
    alerts = []
    monkeypatch.setattr(kdn, "send_discord_alert", lambda title, *a, **k: alerts.append(title) or True)
    monkeypatch.setattr(x, "_buy_config_product", lambda: "MIS")
    now = datetime(2026, 12, 11, 9, 40, 0, tzinfo=IST)
    cfg = x.ExitConfig(dry_run=False, product="NRML", state_db_path=str(tmp_path / "s.db"), log_dir=str(tmp_path / "logs"))
    assert x.run(cfg, once=True, now_fn=lambda: now, sleep_fn=lambda s: None) == 3
    assert any("PRODUCT MISMATCH" in a for a in alerts)


def test_shipped_yaml_files_agree_on_product_and_dry_run():
    buy = kdn.load_config()
    ex = x.load_exit_config()
    assert buy.product == ex.product == "NRML"
    assert buy.dry_run == ex.dry_run, "flip DRY_RUN in BOTH yaml files together"


# ---------------------------------------------------------------------------
# Real Kotak order-book rows (10-Dec-2026, account id removed) through the real adapter normalizer
# ---------------------------------------------------------------------------
def _kotak_raw(n_ord, sym, tok, side, prc_tp, prc, avg, st, qty=65, fld=65, trg="0.00"):
    return {
        "nOrdNo": n_ord, "trdSym": sym, "tok": tok, "trnsTp": side, "prcTp": prc_tp, "prc": prc,
        "avgPrc": avg, "ordSt": st, "stat": st, "qty": qty, "fldQty": fld, "trgPrc": trg, "prod": "NRML",
        "exSeg": "nse_fo", "optTp": sym[-2:], "lotSz": "65", "unFldSz": qty - fld,
    }


REAL_ROWS = [
    _kotak_raw("261210000118545", "NIFTY26D1525900CE", "52814", "B", "L", "248.50", "242.50", "complete"),
    _kotak_raw("261210000118550", "NIFTY26D1526000PE", "52819", "B", "L", "159.55", "157.55", "complete"),
    _kotak_raw("261210000505722", "NIFTY26D1526000PE", "52819", "S", "L", "225.90", "230.90", "complete"),
    _kotak_raw("261210000655835", "NIFTY26D1525750CE", "52800", "S", "MKT", "0.00", "170.10", "complete"),
]


class _Resp:
    status_code = 200
    text = ""

    def __init__(self, body):
        self._b = body

    def json(self):
        return self._b


def _normalized(monkeypatch, rows):
    import common.kotak_neo_adapter as kna

    monkeypatch.setattr(kna, "http_get", lambda *a, **k: _Resp({"stat": "Ok", "stCode": 200, "data": rows}))
    monkeypatch.setattr(kna, "_log_broker_response", lambda *a, **k: None)
    ad = kna.KotakNeoAdapter(base_url="https://example.invalid", sid="S", consumer_key="C")
    return ad.fetch_order_book("REALTOKEN")


def test_real_kotak_rows_map_to_the_fields_the_exit_script_reads(monkeypatch):
    book = {r["order_id"]: r for r in _normalized(monkeypatch, REAL_ROWS)}
    buy = book["261210000118545"]
    assert (buy["trading_symbol"], buy["instrument_token"], buy["transaction_type"]) == ("NIFTY26D1525900CE", "52814", "BUY")
    assert (buy["status"], buy["filled_quantity"], buy["quantity"]) == ("complete", 65, 65)
    assert buy["average_price"] == 242.50                      # real fill, not the 248.50 limit
    assert kdn._avg_fill_price(buy, 248.5) == 242.50           # BUY hands the real fill to the exit script
    assert book["261210000505722"]["transaction_type"] == "SELL"
    b = x.KotakBroker.__new__(x.KotakBroker)
    b._orders = book
    info = b.order("261210000118550")
    assert (info.status, info.filled_qty, info.avg_price) == ("complete", 65, 157.55)


def test_real_kotak_stop_row_is_recognised_and_adopted(monkeypatch):
    """A stop as Kotak sends it: prcTp="SL", ordSt="trigger pending". The adapter leaves order_type empty."""
    stop = _kotak_raw("261211000000001", "NIFTY26D1525900CE", "52814", "S", "SL", "207.75", "0", "trigger pending",
                      fld=0, trg="212.00")
    rows = _normalized(monkeypatch, REAL_ROWS + [stop])
    b = x.KotakBroker.__new__(x.KotakBroker)
    b._orders = {r["order_id"]: r for r in rows}
    row = b._orders["261211000000001"]
    assert row["status"] == "trigger_pending" and row["trigger_price"] == 212.0
    leg = x.Leg("CE", "NIFTY26D1525900CE", "52814", 25900, 65, 220.0)
    assert b.find_open_sl(leg, 65, 212.0) == "261211000000001"
    assert b.find_open_sl(leg, 65, 205.0) is None                # someone else's level -> not ours
    assert b.order("261211000000001").status == "trigger_pending"


def test_error_after_first_stop_never_leads_to_a_second_stop(tmp_path):
    r = Rig(tmp_path)
    real_place = r.broker.place_sl

    def flaky(leg, qty, trigger):
        if leg.side == "PE":
            raise RuntimeError("network blip")                    # not a BrokerError: escapes the tick
        return real_place(leg, qty, trigger)

    r.broker.place_sl = flaky
    with pytest.raises(RuntimeError):
        r.engine.tick()
    saved = r.store.load(r.clock().date().isoformat(), True)
    assert saved["legs"]["CE"]["sl_oid"]                          # CE stop saved before the PE error
    r.broker.place_sl = real_place
    r.engine = r._engine(first=False)                             # process restart; broker keeps its orders
    r.step(n=3)
    ce_stops = [o for o in r.broker.orders.values() if o["kind"] == "SL" and o["leg"]["symbol"] == "N25950CE"]
    assert len(ce_stops) == 1 and r.engine.state == x.HOLD_BOTH


# ---------------------------------------------------------------------------
# Leg sold outside the script (scalper-pro / app / broker square-off)
# ---------------------------------------------------------------------------
def test_leg_sold_in_scalper_pro_cancels_its_stop_and_never_sells_again(tmp_path):
    r = Rig(tmp_path)
    r.step(n=2)
    ce_stop = r.ce.sl_oid
    r.broker.positions["N25950CE"] = 0                            # you sold CE yourself
    r.step(n=15)                                                  # ~30 s: two position checks 10 s apart
    assert r.ce.state == x.LEG_EXITED and r.ce.exit_reason == "EXTERNAL_EXIT"
    assert r.broker.order(ce_stop).status == "cancelled"          # cannot fire on a position you no longer have
    assert sold_qty(r.broker, "N25950CE") == 0                    # the script sold nothing itself
    assert r.engine.state in (x.CUT, x.HOLD_ONE)                  # PE follows the normal cut rule
    assert r.pe.sl_oid and r.broker.order(r.pe.sl_oid).status == "trigger_pending"


def test_partial_manual_sell_closes_only_the_rest(tmp_path):
    r = Rig(tmp_path)
    r.step(n=2)
    r.broker.positions["N26000PE"] = 40                           # you sold 25 of 65
    r.step(n=15)
    assert r.pe.exit_reason == "EXTERNAL_EXIT"
    assert sold_qty(r.broker, "N26000PE") == 40 and r.broker.positions["N26000PE"] == 0


def test_one_odd_position_reading_does_nothing(tmp_path):
    r = Rig(tmp_path)
    r.step(n=2)
    r.broker.positions["N25950CE"] = 0                            # positions API lags once...
    r.step(n=5)
    r.broker.positions["N25950CE"] = 65                           # ...then reads correctly
    r.step(n=15)
    assert r.ce.state == x.LEG_OPEN and not r.ce.closing and r.engine.state == x.HOLD_BOTH


# ---------------------------------------------------------------------------
# Kotak specifics found by comparing with scalper-pro and Kotak's API rules
# ---------------------------------------------------------------------------
def test_unfilled_converted_market_exit_is_requoted(tmp_path):
    """Kotak turns API market orders into limits ~2% below LTP. If that limit sits unfilled, cancel and re-send."""
    r = Rig(tmp_path, start=datetime(2026, 12, 11, 15, 14, 55, tzinfo=IST))
    r.step(n=2)
    r.broker.market_fills = False                             # nobody buys at our limit
    r.step(n=4)                                               # 15:15 -> exits sent, stay open
    open_exits = [o for o in r.broker.orders.values() if o["kind"] == "MKT" and o["status"] == "open"]
    assert len(open_exits) == 2 and r.engine.state == x.CLOSING
    r.step(n=6)                                               # > 10 s unfilled -> cancelled, re-sent
    assert any(e for e in r.store._conn().execute("SELECT action FROM kdn_exit_events WHERE action='EXIT_REQUOTE'"))
    r.broker.market_fills = True                              # liquidity returns
    r.step(n=4)
    assert r.engine.state == x.DONE
    assert sold_qty(r.broker, "N25950CE") == 65 and sold_qty(r.broker, "N26000PE") == 65   # never over-sold
    assert r.broker.positions == {"N25950CE": 0, "N26000PE": 0}


def test_trail_switches_to_cancel_and_replace_after_the_first_failed_modify(tmp_path):
    r = Rig(tmp_path)
    r.step(n=2)
    r.step(ce=232.0, pe=202.0)                                # cut: CE stop to 202 (modify works in paper)
    assert r.engine.state == x.HOLD_ONE and r.ce.sl_trigger == 202.0

    def broken_modify(*a, **k):
        raise x.BrokerError("modify_sl: body invalid")

    r.broker.modify_sl = broken_modify
    r.step(ce=292.0)                                          # trailing arms: wants 252, modify fails once
    assert r.engine.modify_broken and r.ce.sl_trigger == 202.0
    r.step(ce=310.0, n=3)                                     # wants 270: cancel + re-place right away
    stops = [o for o in r.broker.orders.values() if o["kind"] == "SL" and o["leg"]["symbol"] == "N25950CE"
             and o["status"] == "trigger_pending"]
    assert len(stops) == 1 and stops[0]["trigger"] == 270.0 and r.ce.sl_trigger == 270.0
    assert r.ce.sl_lost_at is None                            # treated as our own cancel, not a manual one
    assert r.step(ce=270.0) == x.DONE and r.engine.result["reason"] == "TRAIL_SL"


def test_after_a_failed_modify_the_cut_skips_modify_and_survives_restart(tmp_path):
    r = Rig(tmp_path)
    r.step(n=2)
    r.engine.modify_broken = True
    r.engine._save()
    r.engine = r._engine(first=False)                         # restart keeps the day's switch
    assert r.engine.modify_broken
    calls = []
    r.broker.modify_sl = lambda *a, **k: calls.append(a)
    r.step(ce=232.0, pe=202.0, n=3)                           # PE stops out -> cut CE via cancel + re-place
    assert calls == [] and r.engine.state == x.HOLD_ONE and r.ce.sl_trigger == 202.0
    stops = [o for o in r.broker.orders.values() if o["kind"] == "SL" and o["leg"]["symbol"] == "N25950CE"
             and o["status"] == "trigger_pending"]
    assert len(stops) == 1 and stops[0]["trigger"] == 202.0

def test_trail_never_modifies_a_triggered_stop(tmp_path):
    r = Rig(tmp_path)
    r.step(n=2)
    r.step(ce=232.0, pe=202.0)
    r.step(ce=292.0)                                          # trail at 252
    calls = []
    real = r.broker.modify_sl
    r.broker.modify_sl = lambda *a, **k: calls.append(a) or real(*a, **k)
    o = r.broker.orders[r.ce.sl_oid]
    o["status"], o["limit"] = "open", 999.0                   # stop has triggered, its limit is not being filled
    r.clock.advance(20)
    r.step(ce=320.0)                                          # would want 280 (a big, urgent move)
    assert calls == []
    assert r.ce.sl_trigger == 252.0


def test_kotak_modify_keeps_total_quantity_after_a_partial_fill(kotak):
    """The adapter sends filled + target as Kotak's total `qt`; KDN must pass only the unfilled part."""
    leg = x.Leg("CE", "N25950CE", "1", 25950, 65, 220.0)
    kotak.adapter.book = [_row("A", "open", filled_quantity=20)]
    kotak.refresh()
    kotak.modify_sl(leg, "A", 65, 230.0)
    body = kotak.adapter.calls[-1][4]
    assert body["qt"] == "65"                                 # Kotak's total order quantity: 20 filled + 45 open, never 85


def test_kotak_counts_only_rows_in_its_own_product(kotak, monkeypatch):
    """Kotak keeps MIS and NRML apart: a sell in the other product opens a short there instead of closing ours."""
    kotak.product = "MIS"
    leg = x.Leg("CE", "N25950CE", "1", 25950, 65, 220.0)
    rows = [
        {"tradingsymbol": "N25950CE", "product": "NRML", "net_quantity": -65},   # NRML short opened by an NRML sell
        {"tradingsymbol": "N25950CE", "product": "MIS", "net_quantity": 65, "buy_price": 221.0},
    ]
    monkeypatch.setattr(kotak, "_positions", lambda: rows)
    assert kotak.net_qty(leg) == 65                            # the MIS long is still open
    assert kotak.avg_buy_price(leg) == 221.0
    assert kotak.market_sell(leg, 65, "KDN-EXIT") == "K-M"
    assert ("mkt", "N25950CE", 65, "KDN-EXIT") in kotak.adapter.calls


# ---------------------------------------------------------------------------
# scalper-pro EXIT on a KDN leg: it cancels our stop, then its converted-limit SELL may sit open a while
# ---------------------------------------------------------------------------
def test_scalper_pro_exit_in_progress_is_never_doubled(tmp_path):
    r = Rig(tmp_path)
    r.step(n=2)
    r.broker.cancel(r.ce.sl_oid)                              # scalper-pro cancels the KDN stop...
    r.broker.foreign_sells["N25950CE"] = 65                   # ...and its EXIT (limit ~2% below LTP) is working
    r.step(n=3)
    assert r.ce.state == x.LEG_EXITED and r.ce.exit_reason == "EXTERNAL_EXIT"
    r.step(n=40)                                              # well past the 60 s grace
    assert sold_qty(r.broker, "N25950CE") == 0                # KDN never sold CE
    assert not [o for o in r.broker.orders.values() if o["kind"] == "SL" and o["leg"]["symbol"] == "N25950CE"
                and o["status"] == "trigger_pending"]         # and never put the stop back
    assert r.engine.state in (x.CUT, x.HOLD_ONE)              # PE carries on


def test_time_exit_skips_quantity_an_outside_sell_is_already_selling(tmp_path):
    r = Rig(tmp_path, start=datetime(2026, 12, 11, 15, 14, 55, tzinfo=IST))
    r.step(n=2)
    r.broker.foreign_sells["N25950CE"] = 65                   # you already sent an exit for CE from scalper-pro
    r.step(n=6)
    assert r.engine.state == x.DONE
    assert sold_qty(r.broker, "N25950CE") == 0 and r.ce.exit_reason == "EXTERNAL_EXIT"
    assert sold_qty(r.broker, "N26000PE") == 65


def test_kotak_counts_only_outside_working_sells(kotak):
    kotak.product = "NRML"
    leg = x.Leg("CE", "N25950CE", "1", 25950, 65, 220.0)
    kotak.adapter.book = [
        _row("SP_EXIT", "open", order_type="LIMIT", trigger_price=0.0, product="NRML"),          # scalper-pro exit -> counts
        _row("KDN_SL", "trigger_pending", product="NRML"),                                      # a stop -> not a working sell
        _row("OURS", "open", order_type="LIMIT", trigger_price=0.0, product="NRML"),             # our own exit -> excluded
        _row("MIS_EXIT", "open", order_type="LIMIT", trigger_price=0.0, product="MIS"),          # other product
        _row("DONE", "complete", order_type="LIMIT", trigger_price=0.0, product="NRML"),         # finished
        _row("PART", "open", order_type="LIMIT", trigger_price=0.0, product="NRML", filled_quantity=40),  # 25 left
    ]
    kotak.refresh()
    assert kotak.pending_foreign_sell_qty(leg, {"OURS"}) == 65 + 25
