#!/usr/bin/env python3
"""
Kotak Neo NIFTY50 Delta-Neutral SELL / exit manager (intraday track).

Companion to ``kotak_delta_neutral_buy.py``. Once the buyer marks today's row
FILLED in the shared SQLite ledger, this script manages BOTH legs:

  PROTECT    place a stop-loss (SL-limit) at buy price - loser_cut_pts on each leg
  HOLD_BOTH  watch both stops
  CUT        one stop filled -> move the other leg's stop to (its price now - kept_stop_pts)
  HOLD_ONE   keep the winner; once it is trail_arm_pts above the cut price, trail the stop
             trail_giveback_pts below the best price (only ever upwards)
  CLOSING    time exit at time_exit_ist (or kill switch / loss cap): cancel stops, sell at market
  DONE       both legs flat

Safety rules
  * Only touches the order ids it placed itself and the two symbols in today's ledger row.
  * State is saved after every change (table kdn_exit_state), so a restart resumes safely.
  * DRY_RUN=true runs the whole state machine against a PAPER broker priced from the
    signals DB - no broker calls at all.
  * Separate instances are prevented with a file lock; --flatten-only is the watchdog.

Kotak blocks SL-M on NSE options, so stops are SL-limit orders; the limit sits
KOTAK_STOP_LIMIT_BUFFER_PCT (adapter setting, default 2%) below the trigger.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, time as dtime, timedelta, timezone
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import kotak_delta_neutral_buy as kdn  # noqa: E402  (shared ledger, config parser, Discord helper)
from config import NIFTY_LOT_SIZE, get_config_int  # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_CONFIG_PATH = SCRIPTS_DIR / "kotak_delta_neutral_exit_config.yaml"
LOCK_PATH = "/tmp/kotak_delta_neutral_exit.lock"
TICK = 0.05
ADOPT_TRIGGER_TOL = 1.0  # a pre-existing stop is adopted only if its trigger is within this many points of ours

# Order states (normalized by the Kotak adapter)
S_COMPLETE = "complete"
S_OPEN = "open"
S_TRIG = "trigger_pending"
S_CANCELLED = ("cancelled", "rejected")
S_ACTIVE = (S_OPEN, S_TRIG)

# Engine states
PROTECT, HOLD_BOTH, CUT, HOLD_ONE, CLOSING, DONE = (
    "PROTECT", "HOLD_BOTH", "CUT", "HOLD_ONE", "CLOSING", "DONE",
)
LEG_OPEN, LEG_EXITED = "OPEN", "EXITED"


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ExitConfig:
    loser_cut_pts: float = 8.0
    kept_stop_pts: float = 30.0
    trail_arm_pts: float = 60.0
    trail_giveback_pts: float = 40.0
    time_exit_ist: str = "15:15"
    loop_end_ist: str = "15:20"
    start_ist: str = "09:28"
    entry_wait_until_ist: str = "10:50"
    poll_seconds: float = 2.0
    modify_min_step_pts: float = 2.0
    modify_urgent_step_pts: float = 10.0
    modify_min_interval_s: float = 15.0
    unfilled_sl_market_after_s: float = 10.0
    daily_loss_cap_pts: float = 50.0
    max_step_failures: int = 3
    position_check_s: float = 10.0
    manual_cancel_grace_s: float = 60.0
    exit_requote_s: float = 10.0
    product: str = "NRML"
    dry_run: bool = True
    paper_sl_limit_buffer_pct: float = 2.0
    kill_switch_file: str = "STOP"
    signals_db_dir: str = "/home/ubuntu/sqlite"
    state_db_path: str = "/home/ubuntu/sqlite/strategies/kotak_delta_neutral.db"
    log_dir: str = "/home/ubuntu/logs"
    lots: int = 1


def load_exit_config(path: Path | None = None) -> ExitConfig:
    selected = path or DEFAULT_CONFIG_PATH
    raw: dict[str, Any] = {}
    if selected.exists():
        text = selected.read_text(encoding="utf-8")
        try:
            import yaml

            loaded = yaml.safe_load(text) or {}
            raw = loaded if isinstance(loaded, dict) else {}
        except ImportError:
            raw = kdn._fallback_parse_flat_yaml(text)

    d = ExitConfig()
    dry_raw = raw.get("DRY_RUN", raw.get("dry_run", True))
    dry = bool(dry_raw) if isinstance(dry_raw, bool) else str(dry_raw).strip().lower() != "false"
    product = str(raw.get("product", d.product)).strip().upper()
    if product not in ("NRML", "MIS"):
        raise ValueError(f"Unsupported product {product!r}")

    def f(key: str, default: float) -> float:
        return float(raw.get(key, default))

    cfg = ExitConfig(
        loser_cut_pts=f("loser_cut_pts", d.loser_cut_pts),
        kept_stop_pts=f("kept_stop_pts", d.kept_stop_pts),
        trail_arm_pts=f("trail_arm_pts", d.trail_arm_pts),
        trail_giveback_pts=f("trail_giveback_pts", d.trail_giveback_pts),
        time_exit_ist=str(raw.get("time_exit_ist", d.time_exit_ist)),
        loop_end_ist=str(raw.get("loop_end_ist", d.loop_end_ist)),
        start_ist=str(raw.get("start_ist", d.start_ist)),
        entry_wait_until_ist=str(raw.get("entry_wait_until_ist", d.entry_wait_until_ist)),
        poll_seconds=f("poll_seconds", d.poll_seconds),
        modify_min_step_pts=f("modify_min_step_pts", d.modify_min_step_pts),
        modify_urgent_step_pts=f("modify_urgent_step_pts", d.modify_urgent_step_pts),
        modify_min_interval_s=f("modify_min_interval_s", d.modify_min_interval_s),
        unfilled_sl_market_after_s=f("unfilled_sl_market_after_s", d.unfilled_sl_market_after_s),
        daily_loss_cap_pts=f("daily_loss_cap_pts", d.daily_loss_cap_pts),
        max_step_failures=int(raw.get("max_step_failures", d.max_step_failures)),
        position_check_s=f("position_check_s", d.position_check_s),
        manual_cancel_grace_s=f("manual_cancel_grace_s", d.manual_cancel_grace_s),
        exit_requote_s=f("exit_requote_s", d.exit_requote_s),
        product=product,
        dry_run=dry,
        paper_sl_limit_buffer_pct=f("paper_sl_limit_buffer_pct", d.paper_sl_limit_buffer_pct),
        kill_switch_file=str(raw.get("kill_switch_file", d.kill_switch_file)),
        signals_db_dir=str(raw.get("signals_db_dir", d.signals_db_dir)),
        state_db_path=str(raw.get("state_db_path", d.state_db_path)),
        log_dir=str(raw.get("log_dir", d.log_dir)),
        lots=int(raw.get("lots", d.lots)),
    )
    if cfg.loser_cut_pts <= 0 or cfg.kept_stop_pts <= 0:
        raise ValueError("loser_cut_pts and kept_stop_pts must be positive")
    return cfg


def round_tick(price: float, tick: float = TICK) -> float:
    return round(math.floor(float(price) / tick + 0.5) * tick, 2)


def _hm(value: str) -> dtime:
    return kdn._parse_hhmm(value)


def _at(now: datetime, hhmm: str) -> datetime:
    return datetime.combine(now.date(), _hm(hhmm), tzinfo=IST)


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------
@dataclass
class Leg:
    side: str                      # "CE" | "PE"
    symbol: str
    token: str
    strike: int
    qty: int
    entry_price: float = 0.0
    sl_oid: str | None = None
    sl_trigger: float | None = None
    sl_open_since: float | None = None
    state: str = LEG_OPEN
    exit_price: float | None = None
    exit_reason: str = ""
    closing: bool = False
    exit_oid: str | None = None
    fails: int = 0
    unknown_ticks: int = 0
    short_checks: int = 0          # consecutive position reads showing less than we bought
    sl_lost_at: float | None = None  # when a stop was cancelled outside the script (grace before re-placing)
    exit_sent_at: float | None = None  # when the current exit order was sent (re-quote if it sits unfilled)
    modify_fails: int = 0          # consecutive failed stop modifies (2+ -> cancel and re-place instead)
    self_cancel_oid: str | None = None  # a stop WE cancelled to re-place it (no manual-cancel grace)
    pending_trigger: float | None = None  # trigger for that re-placement


@dataclass
class OrderInfo:
    status: str
    filled_qty: int = 0
    avg_price: float = 0.0
    trigger: float = 0.0


@dataclass
class EntryRecord:
    trade_date: str
    status: str
    quantity: int
    legs: dict[str, Leg]


class BrokerError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Brokers
# ---------------------------------------------------------------------------
class ExitBroker:
    """Minimal broker surface the state machine needs."""

    def refresh(self) -> None:
        raise NotImplementedError

    def ltp(self, leg: Leg) -> float | None:
        raise NotImplementedError

    def place_sl(self, leg: Leg, qty: int, trigger: float) -> str:
        raise NotImplementedError

    def modify_sl(self, leg: Leg, order_id: str, qty: int, trigger: float) -> None:
        raise NotImplementedError

    def cancel(self, order_id: str) -> bool:
        raise NotImplementedError

    def order(self, order_id: str) -> OrderInfo | None:
        raise NotImplementedError

    def market_sell(self, leg: Leg, qty: int, tag: str) -> str | None:
        """Sell at market. Returns the order id, or None if the leg was already flat."""
        raise NotImplementedError

    def net_qty(self, leg: Leg) -> int | None:
        raise NotImplementedError

    def avg_buy_price(self, leg: Leg) -> float | None:
        return None

    def pending_foreign_sell_qty(self, leg: Leg, exclude: set[str]) -> int:
        """Unfilled quantity of active non-stop SELL orders on this leg that are not ours (e.g. a scalper-pro
        EXIT MKT, which Kotak turns into a limit order that can sit open). Default: none."""
        return 0

    def find_open_sl(self, leg: Leg, qty: int, trigger: float) -> str | None:
        return None


class PaperBroker(ExitBroker):
    """Simulated broker: SL-limit + market orders against a price function (dry run / tests)."""

    def __init__(self, price_fn: Callable[[Leg], float | None], sl_limit_buffer_pct: float = 2.0):
        self.price_fn = price_fn
        self.buf = sl_limit_buffer_pct
        self.orders: dict[str, dict[str, Any]] = {}
        self.positions: dict[str, int] = {}
        self._seq = 0
        self.log: list[tuple[str, str]] = []
        self.market_fills = True  # False simulates a converted market order whose limit is not reached
        self.foreign_sells: dict[str, int] = {}  # test hook: someone else's open SELL qty per symbol

    # -- setup / persistence
    def open_position(self, leg: Leg, qty: int) -> None:
        self.positions[leg.symbol] = self.positions.get(leg.symbol, 0) + qty

    def to_dict(self) -> dict[str, Any]:
        return {"orders": self.orders, "positions": self.positions, "seq": self._seq}

    def load_dict(self, data: dict[str, Any]) -> None:
        self.orders = data.get("orders", {})
        self.positions = {k: int(v) for k, v in data.get("positions", {}).items()}
        self._seq = int(data.get("seq", 0))

    # -- helpers
    def _next(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}{self._seq}"

    @staticmethod
    def _leg_info(leg: Leg) -> dict[str, Any]:
        return {"side": leg.side, "symbol": leg.symbol, "token": leg.token, "strike": leg.strike}

    @staticmethod
    def _leg_from(info: dict[str, Any]) -> Leg:
        return Leg(side=info["side"], symbol=info["symbol"], token=info["token"], strike=int(info["strike"]), qty=0)

    def _limit(self, trigger: float) -> float:
        raw = trigger * (1.0 - self.buf / 100.0)
        return round(max(0.05, math.floor(raw / TICK + 1e-9) * TICK), 2)

    # -- ExitBroker
    def refresh(self) -> None:
        for oid, o in self.orders.items():
            if o["kind"] == "MKT" and o["status"] == S_OPEN and self.market_fills:
                px = self.price_fn(self._leg_from(o["leg"]))
                if px is not None:
                    self._fill(o, px)
                continue
            if o["kind"] != "SL" or o["status"] not in (S_TRIG, S_OPEN):
                continue
            px = self.price_fn(self._leg_from(o["leg"]))
            if px is None:
                continue
            if o["status"] == S_TRIG and px <= o["trigger"]:
                o["status"] = S_OPEN
                self.log.append((oid, "triggered"))
            if o["status"] == S_OPEN and px >= o["limit"]:
                self._fill(o, px)

    def _fill(self, o: dict[str, Any], px: float) -> None:
        o["status"] = S_COMPLETE
        o["filled_qty"] = o["qty"]
        o["avg"] = px
        sym = o["leg"]["symbol"]
        self.positions[sym] = max(0, self.positions.get(sym, 0) - o["qty"])
        self.log.append((o["id"], f"filled@{px}"))

    def ltp(self, leg: Leg) -> float | None:
        return self.price_fn(leg)

    def place_sl(self, leg: Leg, qty: int, trigger: float) -> str:
        trigger = round_tick(trigger)
        if trigger <= 0:
            raise BrokerError("trigger must be positive")
        oid = self._next("P-SL-")
        self.orders[oid] = {
            "id": oid, "kind": "SL", "leg": self._leg_info(leg), "qty": qty, "trigger": trigger,
            "limit": self._limit(trigger), "status": S_TRIG, "filled_qty": 0, "avg": 0.0,
        }
        return oid

    def modify_sl(self, leg: Leg, order_id: str, qty: int, trigger: float) -> None:
        o = self.orders.get(order_id)
        if not o or o["status"] != S_TRIG:
            raise BrokerError("order not modifiable")
        o["trigger"] = round_tick(trigger)
        o["limit"] = self._limit(o["trigger"])

    def cancel(self, order_id: str) -> bool:
        o = self.orders.get(order_id)
        if o and o["status"] in (S_TRIG, S_OPEN):
            o["status"] = "cancelled"
            return True
        return False

    def order(self, order_id: str) -> OrderInfo | None:
        o = self.orders.get(order_id)
        if not o:
            return None
        return OrderInfo(o["status"], int(o["filled_qty"]), float(o["avg"]), float(o["trigger"]))

    def market_sell(self, leg: Leg, qty: int, tag: str) -> str | None:
        have = self.positions.get(leg.symbol, 0)
        if have <= 0:
            return None
        px = self.price_fn(leg)
        if px is None:
            raise BrokerError("no price for market sell")
        oid = self._next("P-MKT-")
        sell = min(qty, have)
        self.orders[oid] = {
            "id": oid, "kind": "MKT", "leg": self._leg_info(leg), "qty": sell, "trigger": 0.0,
            "limit": 0.0, "status": S_OPEN, "filled_qty": 0, "avg": 0.0,
        }
        if self.market_fills:
            self._fill(self.orders[oid], px)
        return oid

    def net_qty(self, leg: Leg) -> int | None:
        return self.positions.get(leg.symbol, 0)

    def pending_foreign_sell_qty(self, leg: Leg, exclude: set[str]) -> int:
        return int(self.foreign_sells.get(leg.symbol, 0))

    def find_open_sl(self, leg: Leg, qty: int, trigger: float) -> str | None:
        for oid, o in self.orders.items():
            if (
                o["kind"] == "SL"
                and o["leg"]["symbol"] == leg.symbol
                and o["status"] in (S_TRIG, S_OPEN)
                and int(o["qty"]) == int(qty)
                and abs(float(o["trigger"]) - float(trigger)) <= ADOPT_TRIGGER_TOL
            ):
                return oid
        return None


def _is_stop_row(r: dict[str, Any]) -> bool:
    """True for a stop order row.

    The live Kotak order book sends the order type in `prcTp` ("L", "MKT", "SL", "SL-M"), but the shared adapter only
    reads `ordType`/`pt`, so `order_type` comes back empty for real rows (seen in the 10-Dec-2026 order book).
    Accept either spelling; a stop always has a trigger price above zero.
    """
    otype = str(r.get("order_type") or "").upper()
    raw = str(r.get("prcTp") or "").upper()
    try:
        trig = float(r.get("trigger_price") or 0.0)
    except (TypeError, ValueError):
        trig = 0.0
    return otype in ("STOPLOSS_LIMIT", "STOPLOSS_MARKET") or raw in ("SL", "SL-M") or trig > 0


class KotakBroker(ExitBroker):
    """Real Kotak Neo broker (uses the repo adapter; every write is serialized by broker_execution_lock)."""

    def __init__(self, product: str):
        from common.broker_adapters import get_broker_adapter

        self.adapter = get_broker_adapter("kotak")
        self.product = product
        self._token: str | None = None
        self._orders: dict[str, dict[str, Any]] = {}

    def _tok(self, fresh: bool = False) -> str:
        from common.entry_order_manager import get_broker_token

        if fresh or not self._token:
            self._token = get_broker_token("kotak")
        return self._token

    @staticmethod
    def _position_dict(leg: Leg) -> dict[str, Any]:
        return {"tradingsymbol": leg.symbol, "trading_symbol": leg.symbol, "instrument_token": leg.token}

    def refresh(self) -> None:
        try:
            rows = self.adapter.fetch_order_book(self._tok(fresh=True))
        except Exception as exc:
            self._orders = {}
            raise BrokerError(f"order book: {exc}") from exc
        self._orders = {str(r.get("order_id")): r for r in rows if r.get("order_id")}

    def ltp(self, leg: Leg) -> float | None:
        try:
            return self.adapter.fetch_ltp(self._tok(), leg.token, leg.symbol, "NFO")
        except Exception:
            return None

    def _locked(self, fn: Callable[[], dict[str, Any]], what: str) -> dict[str, Any]:
        from common.unified_strategy_store import broker_execution_lock

        with broker_execution_lock("kotak") as locked:
            if not locked:
                raise BrokerError(f"{what}: broker_execution_lock('kotak') busy")
            res = fn()
        if not res.get("success"):
            raise BrokerError(f"{what}: {res.get('error') or res}")
        return res

    def place_sl(self, leg: Leg, qty: int, trigger: float) -> str:
        res = self._locked(
            lambda: self.adapter.place_exit_order_slm(
                self._tok(), self._position_dict(leg), qty, trigger, product=self.product, tag="KDN-SL"
            ),
            "place_sl",
        )
        oid = str(res.get("order_id") or "")
        if not oid:
            raise BrokerError("place_sl: no order id returned")
        return oid

    def modify_sl(self, leg: Leg, order_id: str, qty: int, trigger: float) -> None:
        row = dict(self._orders.get(order_id) or {"order_id": order_id})
        # Kotak's modify `qt` is the TOTAL order quantity and the shared adapter sends filled + target_qty,
        # so pass only the unfilled part: the order total stays at `qty` (65) even after a partial fill.
        try:
            filled = int(float(row.get("filled_quantity") or 0))
        except (TypeError, ValueError):
            filled = 0
        remaining = max(0, int(qty) - filled)
        if remaining <= 0:
            raise BrokerError("modify_sl: stop already fully filled")
        trig = round_tick(trigger)
        limit = round_tick(self.adapter._stop_limit_price(trig))
        payload = {
            # Kotak Neo "Modify Order API": POST /quick/order/vr/modify with ONE form field `jData`
            # (URL-encoded JSON). The shared adapter sends plain form fields, which Kotak rejects as
            # "body invalid" (seen live 11-Dec-2026), so KDN builds the documented body itself.
            "am": "NO", "dq": "0", "es": str(row.get("exchange_segment") or row.get("exchange") or "nse_fo"),
            "mp": "0", "pc": self.product, "pf": "N", "pr": f"{limit:.2f}", "pt": "SL",
            "qt": str(filled + remaining),  # TOTAL order quantity (stays at 65 after a partial fill)
            "rt": "DAY", "tp": f"{trig:.2f}", "ts": leg.symbol, "tk": str(leg.token or row.get("instrument_token") or ""),
            "tt": "S", "no": str(order_id),
        }
        self._locked(
            lambda: self.adapter._post_order_request(
                self.adapter._endpoint("/quick/order/vr/modify", self._tok()), self._tok(), payload, "modify", jdata=True
            ),
            "modify_sl",
        )

    def cancel(self, order_id: str) -> bool:
        try:
            self._locked(lambda: self.adapter.cancel_order(self._tok(), order_id), "cancel")
            return True
        except BrokerError:
            return False

    def order(self, order_id: str) -> OrderInfo | None:
        row = self._orders.get(str(order_id))
        if not row:
            return None
        status = str(row.get("status") or "")
        return OrderInfo(
            status=status,
            filled_qty=int(float(row.get("filled_quantity") or 0)),
            avg_price=float(row.get("average_price") or 0.0) if status == S_COMPLETE else 0.0,
            trigger=float(row.get("trigger_price") or 0.0),
        )

    def _positions(self) -> list[dict[str, Any]]:
        from common.entry_order_manager import fetch_broker_positions

        return fetch_broker_positions("kotak", self._tok())

    def _ours(self, p: dict[str, Any], leg: Leg) -> bool:
        """A position row for this leg in OUR product. Kotak keeps MIS and NRML as separate rows: a sell in the
        other product opens a short in that product instead of closing ours, so only our product's rows count."""
        sym = str(p.get("tradingsymbol") or p.get("trading_symbol") or "").upper()
        prod = str(p.get("product") or p.get("producttype") or self.product).upper()
        return sym == leg.symbol.upper() and prod == self.product.upper()

    def _net_from_positions(self, leg: Leg) -> int:
        return sum(
            int(float(p.get("net_quantity") or p.get("quantity") or 0)) for p in self._positions() if self._ours(p, leg)
        )

    def net_qty(self, leg: Leg) -> int | None:
        try:
            return self._net_from_positions(leg)
        except Exception:
            return None

    def avg_buy_price(self, leg: Leg) -> float | None:
        try:
            for p in self._positions():
                if self._ours(p, leg):
                    val = float(p.get("buy_price") or p.get("average_price") or 0.0)
                    return val if val > 0 else None
        except Exception:
            return None
        return None

    def pending_foreign_sell_qty(self, leg: Leg, exclude: set[str]) -> int:
        total = 0
        for oid, r in self._orders.items():
            if oid in exclude:
                continue
            if (
                str(r.get("trading_symbol") or "").upper() == leg.symbol.upper()
                and str(r.get("transaction_type") or "").upper() == "SELL"
                and str(r.get("status") or "") in S_ACTIVE
                and not _is_stop_row(r)
                and str(r.get("product") or self.product).upper() == self.product.upper()
            ):
                total += max(0, int(float(r.get("quantity") or 0)) - int(float(r.get("filled_quantity") or 0)))
        return total

    def market_sell(self, leg: Leg, qty: int, tag: str) -> str | None:
        from common.unified_strategy_store import broker_execution_lock

        with broker_execution_lock("kotak") as locked:
            if not locked:
                raise BrokerError("market_sell: broker_execution_lock('kotak') busy")
            net = self._net_from_positions(leg)  # re-read under the lock: never sell more than we hold
            sell = min(int(qty), net)
            if sell <= 0:
                return None
            res = self.adapter.place_exit_order_market(
                self._tok(), self._position_dict(leg), sell, product=self.product, tag=tag
            )
        if not res.get("success"):
            raise BrokerError(f"market_sell: {res.get('error') or res}")
        return str(res.get("order_id") or "") or None

    def find_open_sl(self, leg: Leg, qty: int, trigger: float) -> str | None:
        for oid, r in self._orders.items():
            if (
                str(r.get("trading_symbol") or "").upper() == leg.symbol.upper()
                and str(r.get("transaction_type") or "").upper() == "SELL"
                and _is_stop_row(r)
                and str(r.get("status") or "") in S_ACTIVE
                # only adopt OUR stop: same quantity and (almost) the trigger we would have placed.
                # Anything else on this symbol belongs to someone else and is never touched.
                and int(float(r.get("quantity") or 0)) == int(qty)
                and abs(float(r.get("trigger_price") or 0.0) - float(trigger)) <= ADOPT_TRIGGER_TOL
            ):
                return oid
        return None


# ---------------------------------------------------------------------------
# Paper price source (signals DB, read-only)
# ---------------------------------------------------------------------------
class SignalsDbPrices:
    """Latest bid (fallback LTP) of an option strike from the signals DB - conservative sell-side mark."""

    def __init__(self, db_dir: str, now_fn: Callable[[], datetime]):
        self.db_dir = db_dir
        self.now_fn = now_fn

    def __call__(self, leg: Leg) -> float | None:
        now = self.now_fn()
        db_path = Path(self.db_dir) / f"signals_data_{now:%Y_%m}.db"
        if not db_path.exists():
            return None
        conn = None
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
            conn.execute("PRAGMA query_only = ON")
            row = conn.execute(
                "SELECT data FROM market_data WHERE pk = 'INDEX#NIFTY50' ORDER BY ts DESC LIMIT 1"
            ).fetchone()
            if not row or not row[0]:
                return None
            payload = json.loads(row[0])
            node = kdn._lookup_surface_leg(
                payload.get("option_chain_surface") or {}, leg.strike, "CALL" if leg.side == "CE" else "PUT"
            )
            if not node:
                return None
            for key in ("bid_price", "ltp"):
                val = float(node.get(key) or 0.0)
                if val > 0:
                    return val
        except Exception:
            return None
        finally:
            if conn is not None:
                conn.close()
        return None


# ---------------------------------------------------------------------------
# State store (same SQLite file as the ledger; new tables only)
# ---------------------------------------------------------------------------
class StateStore:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        conn = self._conn()
        conn.execute(
            """CREATE TABLE IF NOT EXISTS kdn_exit_state (
                   trade_date TEXT NOT NULL, paper INTEGER NOT NULL, state TEXT NOT NULL,
                   payload TEXT NOT NULL, updated_at_ist TEXT NOT NULL,
                   PRIMARY KEY (trade_date, paper))"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS kdn_exit_events (
                   id INTEGER PRIMARY KEY AUTOINCREMENT, trade_date TEXT NOT NULL, paper INTEGER NOT NULL,
                   ts_ist TEXT NOT NULL, state TEXT, action TEXT NOT NULL, order_id TEXT, price REAL, detail TEXT)"""
        )
        conn.commit()
        conn.close()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def load(self, trade_date: str, paper: bool) -> dict[str, Any] | None:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT payload FROM kdn_exit_state WHERE trade_date=? AND paper=?", (trade_date, int(paper))
            ).fetchone()
            return json.loads(row[0]) if row else None
        finally:
            conn.close()

    def save(self, trade_date: str, paper: bool, state: str, payload: dict[str, Any], now: datetime) -> None:
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO kdn_exit_state(trade_date, paper, state, payload, updated_at_ist) VALUES (?,?,?,?,?) "
                "ON CONFLICT(trade_date, paper) DO UPDATE SET state=excluded.state, payload=excluded.payload, "
                "updated_at_ist=excluded.updated_at_ist",
                (trade_date, int(paper), state, json.dumps(payload, default=str), now.isoformat()),
            )
            conn.commit()
        finally:
            conn.close()

    def event(
        self, trade_date: str, paper: bool, now: datetime, state: str, action: str,
        order_id: str | None, price: float | None, detail: str,
    ) -> None:
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO kdn_exit_events(trade_date, paper, ts_ist, state, action, order_id, price, detail) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (trade_date, int(paper), now.isoformat(), state, action, order_id, price, detail),
            )
            conn.commit()
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Ledger -> entry record
# ---------------------------------------------------------------------------
def load_entry(cfg: ExitConfig, trade_date: str, paper: bool, db_path: Path) -> tuple[str, EntryRecord | None]:
    """Return (status, entry). status: NONE / PENDING / FILLED / <failed ledger status>."""
    conn = kdn._connect_state_db(db_path)
    try:
        conn.row_factory = sqlite3.Row
        if not paper:
            row = conn.execute(
                "SELECT * FROM daily_entries WHERE trade_date=? AND dry_run=0", (trade_date,)
            ).fetchone()
            if not row:
                return "NONE", None
            status = str(row["status"])
            if status == "PENDING_SUBMIT":
                return "PENDING", None
            if status != "FILLED":
                return status, None
            qty = int(row["quantity"] or 0)
            legs = {
                "CE": Leg("CE", str(row["call_symbol"]), str(row["call_token"] or ""), int(row["call_strike"]), qty,
                          float(row["call_avg_price"] or 0.0)),
                "PE": Leg("PE", str(row["put_symbol"]), str(row["put_token"] or ""), int(row["put_strike"]), qty,
                          float(row["put_avg_price"] or 0.0)),
            }
            return "FILLED", EntryRecord(trade_date, status, qty, legs)

        ev = conn.execute(
            "SELECT * FROM dry_run_events WHERE trade_date=? ORDER BY id ASC LIMIT 1", (trade_date,)
        ).fetchone()
        if not ev:
            return "NONE", None
        lot = get_config_int("NIFTY_LOT_SIZE", NIFTY_LOT_SIZE)
        qty = cfg.lots * lot
        legs = {
            "CE": Leg("CE", f"PAPER-{ev['call_strike']}CE", "", int(ev["call_strike"]), qty,
                      float(ev["call_limit_price"] or 0.0)),
            "PE": Leg("PE", f"PAPER-{ev['put_strike']}PE", "", int(ev["put_strike"]), qty,
                      float(ev["put_limit_price"] or 0.0)),
        }
        return "FILLED", EntryRecord(trade_date, "FILLED", qty, legs)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------
class ExitEngine:
    def __init__(
        self,
        cfg: ExitConfig,
        broker: ExitBroker,
        store: StateStore,
        entry: EntryRecord,
        now_fn: Callable[[], datetime],
        notify: Callable[[str, str, int], Any] | None = None,
        log: logging.Logger | None = None,
        paper: bool = False,
    ):
        self.cfg = cfg
        self.broker = broker
        self.store = store
        self.now_fn = now_fn
        self.paper = paper
        self.log = log or logging.getLogger("kdn_exit")
        self._notify = notify or (lambda t, d, c: None)
        self.trade_date = entry.trade_date
        self.state = PROTECT
        self.legs: dict[str, Leg] = entry.legs
        self.cut_side: str | None = None
        self.cut_price: float | None = None
        self.best_price: float | None = None
        self.trailing = False
        self.last_modify_ts = 0.0
        self.modify_broken = False  # set on the first failed modify: cancel + re-place for the rest of the day
        self.closing_reason = ""
        self.result: dict[str, Any] = {}
        self._refresh_errors = 0
        self._px_cache: dict[str, float | None] = {}
        self._last_pos_check = 0.0

        saved = store.load(self.trade_date, paper)
        if saved:
            self._restore(saved)
            self._event("RESTORE", None, None, f"state={self.state}")
        else:
            self._resolve_entry_prices()
            self._save()

    # -- persistence -------------------------------------------------------
    def _payload(self) -> dict[str, Any]:
        data = {
            "state": self.state,
            "legs": {k: asdict(v) for k, v in self.legs.items()},
            "cut_side": self.cut_side, "cut_price": self.cut_price, "best_price": self.best_price,
            "trailing": self.trailing, "last_modify_ts": self.last_modify_ts, "modify_broken": self.modify_broken,
            "closing_reason": self.closing_reason, "result": self.result,
        }
        if isinstance(self.broker, PaperBroker):
            data["paper_broker"] = self.broker.to_dict()
        return data

    def _restore(self, data: dict[str, Any]) -> None:
        self.state = data["state"]
        self.legs = {k: Leg(**v) for k, v in data["legs"].items()}
        self.cut_side = data.get("cut_side")
        self.cut_price = data.get("cut_price")
        self.best_price = data.get("best_price")
        self.trailing = bool(data.get("trailing"))
        self.last_modify_ts = float(data.get("last_modify_ts") or 0.0)
        self.modify_broken = bool(data.get("modify_broken"))
        self.closing_reason = data.get("closing_reason", "")
        self.result = data.get("result", {})
        if isinstance(self.broker, PaperBroker) and data.get("paper_broker"):
            self.broker.load_dict(data["paper_broker"])

    def _save(self) -> None:
        self.store.save(self.trade_date, self.paper, self.state, self._payload(), self.now_fn())

    def _event(self, action: str, oid: str | None, price: float | None, detail: str = "") -> None:
        tag = "[PAPER] " if self.paper else ""
        self.log.info("%s%s | %s | oid=%s price=%s | %s", tag, self.state, action, oid, price, detail)
        self.store.event(self.trade_date, self.paper, self.now_fn(), self.state, action, oid, price, detail)

    def _alert(self, title: str, desc: str, color: int = 0x3498DB) -> None:
        tag = "[PAPER] " if self.paper else ""
        try:
            self._notify(f"{tag}KDN Exit: {title}", desc, color)
        except Exception as exc:  # alerts must never break trading logic
            self.log.warning("notify failed: %s", exc)

    # -- helpers -----------------------------------------------------------
    def _px(self, leg: Leg) -> float | None:
        """LTP with a per-tick cache (one quote call per leg per tick)."""
        if leg.symbol not in self._px_cache:
            self._px_cache[leg.symbol] = self.broker.ltp(leg)
        return self._px_cache[leg.symbol]

    def _open_legs(self) -> list[Leg]:
        return [l for l in self.legs.values() if l.state == LEG_OPEN]

    def _resolve_entry_prices(self) -> None:
        for leg in self.legs.values():
            if leg.entry_price > 0:
                continue
            px = self.broker.avg_buy_price(leg) or self._px(leg)
            if not px:
                raise BrokerError(f"cannot determine entry price for {leg.symbol}")
            leg.entry_price = float(px)
            self.log.warning("entry price for %s unknown in ledger; using %.2f", leg.symbol, leg.entry_price)

    def _finish_leg(self, leg: Leg, price: float | None, reason: str) -> None:
        leg.state = LEG_EXITED
        leg.exit_price = float(price) if price else (leg.sl_trigger or leg.entry_price)
        leg.exit_reason = reason
        leg.closing = False
        self._event("LEG_EXITED", leg.sl_oid or leg.exit_oid, leg.exit_price, f"{leg.side} {reason}")

    def _unknown(self, leg: Leg, oid: str) -> int:
        leg.unknown_ticks += 1
        return leg.unknown_ticks

    def _mark_pnl_pts(self) -> float | None:
        total = 0.0
        for leg in self.legs.values():
            if leg.state == LEG_EXITED:
                total += (leg.exit_price or leg.entry_price) - leg.entry_price
            else:
                px = self._px(leg)
                if px is None:
                    return None
                total += px - leg.entry_price
        return total

    # -- main tick ---------------------------------------------------------
    def tick(self) -> str:
        if self.state == DONE:
            return self.state
        now = self.now_fn()
        self._px_cache = {}
        try:
            self.broker.refresh()
            self._refresh_errors = 0
        except BrokerError as exc:
            self._refresh_errors += 1
            self.log.warning("refresh failed (%d): %s", self._refresh_errors, exc)
            if self._refresh_errors in (3, 10):
                self._alert("Broker data unavailable", str(exc), 0xE67E22)

        if self.state != CLOSING:
            reason = self._close_reason(now)
            if reason:
                self._begin_closing(reason)

        if self.state == CLOSING:
            self._tick_closing()
        elif self._refresh_errors == 0:
            for leg in self._open_legs():
                if leg.closing:
                    self._advance_close(leg)
            if self.state in (HOLD_BOTH, CUT, HOLD_ONE):
                self._check_external_exit()
            if self.state == PROTECT:
                self._tick_protect()
            elif self.state == HOLD_BOTH:
                self._tick_hold_both()
            elif self.state == CUT:
                self._tick_cut()
            elif self.state == HOLD_ONE:
                self._tick_hold_one()
        self._save()
        return self.state

    def _close_reason(self, now: datetime) -> str:
        kill = Path(self.cfg.kill_switch_file)
        if not kill.is_absolute():
            kill = REPO_ROOT / kill
        if kill.exists():
            return "KILL_SWITCH"
        if now >= _at(now, self.cfg.time_exit_ist):
            return "TIME_EXIT"
        if self.state in (HOLD_BOTH, HOLD_ONE, CUT):
            pnl = self._mark_pnl_pts()
            if pnl is not None and pnl <= -self.cfg.daily_loss_cap_pts:
                return "LOSS_CAP"
        return ""

    # -- PROTECT -----------------------------------------------------------
    def _tick_protect(self) -> None:
        for leg in self._open_legs():
            if leg.sl_oid or leg.closing:
                continue
            trigger = round_tick(leg.entry_price - self.cfg.loser_cut_pts)
            adopted = self.broker.find_open_sl(leg, leg.qty, trigger)
            if adopted:
                leg.sl_oid, leg.sl_trigger = adopted, trigger
                self._event("SL_ADOPTED", adopted, trigger, f"{leg.side} existing SL found")
                continue
            px = self._px(leg)
            if px is not None and px <= trigger:
                leg.sl_trigger = trigger
                self._begin_leg_close(leg, "STOP_ALREADY_HIT")
                continue
            try:
                oid = self.broker.place_sl(leg, leg.qty, trigger)
            except BrokerError as exc:
                leg.fails += 1
                self._event("SL_PLACE_FAILED", None, trigger, f"{leg.side} try {leg.fails}: {exc}")
                if leg.fails >= self.cfg.max_step_failures:
                    self._begin_closing("PROTECT_FAILED")
                    return
                continue
            leg.sl_oid, leg.sl_trigger, leg.fails = oid, trigger, 0
            self._save()  # persist at once: a later error in this tick must not lead to a second stop
            self._event("SL_PLACED", oid, trigger, f"{leg.side} entry={leg.entry_price:.2f}")
        if self.state == PROTECT and all(l.sl_oid or l.closing or l.state == LEG_EXITED for l in self.legs.values()):
            self.state = HOLD_BOTH
            self._alert(
                "Protected",
                "  ".join(f"{l.side} {l.symbol} in {l.entry_price:.2f} SL {l.sl_trigger}" for l in self.legs.values()),
                0x2ECC71,
            )

    # -- generic SL watching (used by HOLD_BOTH / HOLD_ONE) --------------------
    def _watch_sl(self, leg: Leg, ltp: float | None) -> None:
        """Update leg state from its SL order: filled, vanished, or triggered-but-unfilled."""
        if leg.state != LEG_OPEN or leg.closing or not leg.sl_oid:
            return
        o = self.broker.order(leg.sl_oid)
        if o is None:
            if self._unknown(leg, leg.sl_oid) >= 15:
                self._event("SL_UNKNOWN", leg.sl_oid, None, f"{leg.side} not in order book 15 ticks; re-placing")
                leg.sl_oid, leg.unknown_ticks = None, 0
            return
        leg.unknown_ticks = 0
        if o.status == S_COMPLETE:
            self._finish_leg(leg, o.avg_price or leg.sl_trigger, "SL")
        elif o.status in S_CANCELLED and leg.self_cancel_oid == leg.sl_oid:
            self._event("SL_SELF_CANCELLED", leg.sl_oid, leg.pending_trigger, f"{leg.side} re-placing at new level")
            leg.sl_oid, leg.self_cancel_oid = None, None
            if leg.pending_trigger is not None:
                leg.sl_trigger, leg.pending_trigger = round_tick(leg.pending_trigger), None
        elif o.status in S_CANCELLED:
            grace = int(self.cfg.manual_cancel_grace_s)
            self._event("SL_LOST", leg.sl_oid, None, f"{leg.side} SL is {o.status}; re-placing in {grace}s unless sold")
            self._alert(
                "SL order cancelled",
                f"{leg.side} {leg.symbol} stop is {o.status}. If you cancelled it to sell manually, sell within "
                f"{grace}s and the script will stand down for this leg. Otherwise the stop is re-placed after {grace}s "
                f"(sooner, at market, if the price falls to the stop level).",
                0xE67E22,
            )
            leg.sl_oid = None
            leg.sl_lost_at = self.now_fn().timestamp()
        elif o.status == S_OPEN and ltp is not None and leg.sl_trigger is not None and ltp <= leg.sl_trigger:
            now_ts = self.now_fn().timestamp()
            if leg.sl_open_since is None:
                leg.sl_open_since = now_ts
            elif now_ts - leg.sl_open_since >= self.cfg.unfilled_sl_market_after_s:
                self._event("SL_UNFILLED", leg.sl_oid, ltp, f"{leg.side} triggered but unfilled; going to market")
                self._begin_leg_close(leg, "SL_UNFILLED_MARKET")
        else:
            leg.sl_open_since = None

    def _replace_missing_sl(self, leg: Leg, trigger: float) -> None:
        if leg.state != LEG_OPEN or leg.closing or leg.sl_oid:
            return
        if leg.sl_lost_at is not None:
            # Stop was cancelled outside the script (e.g. by you, to sell from scalper-pro, where Kotak blocks a
            # sell while a stop holds the quantity). Do not re-place it at once, or your sell is blocked again.
            held = self.broker.net_qty(leg)
            if held is not None and held < leg.qty:
                self._event("EXTERNAL_EXIT", None, self._px(leg), f"{leg.side} sold outside: broker holds {held} of {leg.qty}")
                self._alert("Leg sold outside the script", f"{leg.side} {leg.symbol}: holds {held} of {leg.qty}; standing down.", 0xE67E22)
                leg.sl_lost_at = None
                self._begin_leg_close(leg, "EXTERNAL_EXIT")  # sells only a remainder, if any
                return
            foreign = self._foreign_selling(leg)
            if held is not None and held > 0 and foreign >= held:
                # e.g. scalper-pro cancelled our stop and its EXIT (a converted limit) is still working:
                # do not re-place the stop and do not sell again. The 15:18/15:22 watchdog stays as a backstop.
                px_now = self._px(leg)
                self._event("EXTERNAL_EXIT", None, px_now, f"{leg.side} outside SELL order working for {foreign} of {held}")
                self._alert("Leg being sold outside the script", f"{leg.side} {leg.symbol}: an outside SELL for {foreign} is working; standing down.", 0xE67E22)
                leg.sl_lost_at = None
                self._finish_leg(leg, px_now, "EXTERNAL_EXIT")
                return
            px = self._px(leg)
            if px is not None and px <= trigger:
                leg.sl_lost_at = None
                leg.sl_trigger = round_tick(trigger)
                self._begin_leg_close(leg, "STOP_LOST_BELOW_MARKET")
                return
            if self.now_fn().timestamp() - leg.sl_lost_at < self.cfg.manual_cancel_grace_s:
                return
            leg.sl_lost_at = None
            self._alert("Stop re-placed", f"{leg.side} {leg.symbol}: no manual sell seen; stop back at {round_tick(trigger)}.", 0xE67E22)
        adopted = self.broker.find_open_sl(leg, leg.qty, round_tick(trigger))
        if adopted:
            leg.sl_oid, leg.sl_trigger = adopted, round_tick(trigger)
            return
        px = self._px(leg)
        if px is not None and px <= trigger:
            leg.sl_trigger = round_tick(trigger)
            self._begin_leg_close(leg, "STOP_LOST_BELOW_MARKET")
            return
        try:
            oid = self.broker.place_sl(leg, leg.qty, trigger)
            leg.sl_oid, leg.sl_trigger, leg.fails = oid, round_tick(trigger), 0
            self._save()
            self._event("SL_REPLACED", oid, trigger, leg.side)
        except BrokerError as exc:
            leg.fails += 1
            self._event("SL_PLACE_FAILED", None, trigger, f"{leg.side} try {leg.fails}: {exc}")
            if leg.fails >= self.cfg.max_step_failures:
                self._begin_leg_close(leg, "SL_REPLACE_FAILED")

    def _foreign_selling(self, leg: Leg) -> int:
        ours = {o for o in (leg.sl_oid, leg.exit_oid, leg.self_cancel_oid) if o}
        try:
            return int(self.broker.pending_foreign_sell_qty(leg, ours))
        except Exception:
            return 0

    def _check_external_exit(self) -> None:
        """Detect a leg sold outside this script (scalper-pro / app / broker square-off).

        If the broker holds less than we bought while our stop is still live, that stop could sell a position we no
        longer have (an accidental short). After two readings in a row (about position_check_s apart, so a lagging
        positions API cannot fool it) the leg is closed: stop cancelled first, then any remainder sold.
        """
        now_ts = self.now_fn().timestamp()
        if now_ts - self._last_pos_check < self.cfg.position_check_s:
            return
        self._last_pos_check = now_ts
        for leg in self._open_legs():
            if leg.closing or not leg.sl_oid:
                continue
            held = self.broker.net_qty(leg)
            if held is None or held >= leg.qty:
                leg.short_checks = 0
                continue
            leg.short_checks += 1
            if leg.short_checks < 2:
                continue
            self._event("EXTERNAL_EXIT", leg.sl_oid, self._px(leg), f"{leg.side} broker holds {held} of {leg.qty}")
            self._alert(
                "Leg sold outside the script",
                f"{leg.side} {leg.symbol}: broker holds {held} of {leg.qty}. Cancelling its stop"
                + (" and selling the rest." if held > 0 else "."),
                0xE67E22,
            )
            self._begin_leg_close(leg, "EXTERNAL_EXIT")

    # -- HOLD_BOTH ---------------------------------------------------------
    def _tick_hold_both(self) -> None:
        for leg in self._open_legs():
            self._watch_sl(leg, self._px(leg))
        for leg in self._open_legs():
            self._replace_missing_sl(leg, leg.entry_price - self.cfg.loser_cut_pts)
        exited = [l for l in self.legs.values() if l.state == LEG_EXITED]
        if len(exited) == 2:
            self._finish_all("BOTH_SL")
        elif len(exited) == 1:
            self.cut_side = exited[0].side
            self.state = CUT
            self._event("LOSER_OUT", exited[0].sl_oid or exited[0].exit_oid, exited[0].exit_price,
                        f"{exited[0].side} out ({exited[0].exit_reason}); cutting the other stop")
            self._tick_cut()

    # -- CUT ---------------------------------------------------------------
    def _tick_cut(self) -> None:
        kept = next(l for l in self.legs.values() if l.side != self.cut_side)
        if kept.state == LEG_EXITED:
            self._finish_all("BOTH_SL")
            return
        if kept.closing:
            return
        px = self._px(kept)
        o = self.broker.order(kept.sl_oid) if kept.sl_oid else None

        if o is not None and o.status == S_COMPLETE:
            self._finish_leg(kept, o.avg_price or kept.sl_trigger, "SL")
            self._finish_all("BOTH_SL")
            return
        if o is not None and o.status in S_CANCELLED:
            kept.sl_oid = None
        if kept.sl_oid and o is None:
            if self._unknown(kept, kept.sl_oid) >= 15:
                self._event("SL_UNKNOWN", kept.sl_oid, None, "kept SL not in order book 15 ticks; re-placing")
                kept.sl_oid, kept.unknown_ticks = None, 0
            return
        if px is None:
            return

        trigger = round_tick(px - self.cfg.kept_stop_pts)
        if kept.sl_oid and o is not None and o.status == S_TRIG:
            if self.modify_broken:
                self._event("CUT_REPLACE", kept.sl_oid, trigger, "modify unavailable today; cancel + re-place")
                self.broker.cancel(kept.sl_oid)
                return
            try:  # modify keeps the leg protected the whole time
                self.broker.modify_sl(kept, kept.sl_oid, kept.qty, trigger)
            except BrokerError as exc:
                self._event("CUT_MODIFY_FAILED", kept.sl_oid, trigger, f"{exc}; falling back to cancel")
                self._mark_modify_broken(kept, str(exc))
                self.broker.cancel(kept.sl_oid)
                return
            kept.sl_trigger = trigger
        elif kept.sl_oid and o is not None and o.status == S_OPEN:
            self.broker.cancel(kept.sl_oid)  # already triggered; let the next tick sort it out
            return
        elif kept.sl_oid is None:
            try:
                oid = self.broker.place_sl(kept, kept.qty, trigger)
            except BrokerError as exc:
                kept.fails += 1
                self._event("CUT_PLACE_FAILED", None, trigger, f"try {kept.fails}: {exc}")
                if kept.fails >= self.cfg.max_step_failures:
                    self._begin_leg_close(kept, "KEPT_SL_FAILED")
                return
            kept.sl_oid, kept.sl_trigger, kept.fails = oid, trigger, 0
            self._save()
        else:
            return  # SL status unknown; wait for the next tick

        self.cut_price = px
        self.best_price = px
        self.trailing = False
        self.last_modify_ts = self.now_fn().timestamp()
        self.state = HOLD_ONE
        self._event("CUT_DONE", kept.sl_oid, trigger, f"kept {kept.side} at {px:.2f}, new stop {trigger:.2f}")
        self._alert(
            "Loser cut",
            f"{self.cut_side} out. Kept {kept.side} {kept.symbol} at {px:.2f}; stop {trigger:.2f}.",
            0xF1C40F,
        )

    # -- HOLD_ONE ----------------------------------------------------------
    def _tick_hold_one(self) -> None:
        kept = next(l for l in self.legs.values() if l.side != self.cut_side)
        if kept.state == LEG_EXITED:
            self._finish_all("KEPT_EXIT")
            return
        px = self._px(kept)
        self._watch_sl(kept, px)
        if kept.state == LEG_EXITED:
            self._finish_all("TRAIL_SL" if self.trailing else "KEPT_SL")
            return
        if kept.closing:
            return
        self._replace_missing_sl(kept, kept.sl_trigger or round_tick((self.best_price or kept.entry_price) - self.cfg.kept_stop_pts))
        if px is None or not kept.sl_oid:
            return

        self.best_price = max(self.best_price or px, px)
        if not self.trailing and self.best_price >= (self.cut_price or 0) + self.cfg.trail_arm_pts:
            self.trailing = True
            self._event("TRAIL_ARMED", kept.sl_oid, self.best_price, f"best {self.best_price:.2f}")
        if not self.trailing:
            return

        desired = round_tick(self.best_price - self.cfg.trail_giveback_pts)
        current = kept.sl_trigger or 0.0
        if desired <= current:
            return
        if px <= desired:  # price already fell through the new level: do not wait for the stop to catch up
            self._event("TRAIL_BREACH", kept.sl_oid, px, f"ltp {px:.2f} <= level {desired:.2f}")
            self._begin_leg_close(kept, "TRAIL_BREACH")
            return
        step = desired - current
        elapsed = self.now_fn().timestamp() - self.last_modify_ts
        if step < self.cfg.modify_min_step_pts:
            return
        if step < self.cfg.modify_urgent_step_pts and elapsed < self.cfg.modify_min_interval_s:
            return
        o = self.broker.order(kept.sl_oid)
        if o is None or o.status != S_TRIG:
            return  # only a waiting stop is moved; a triggered/unknown one is handled by _watch_sl
        if kept.self_cancel_oid:
            return  # a cancel-and-replace is already in progress
        if self.modify_broken:
            # modify failed earlier today: cancel and re-place at the new level instead
            kept.self_cancel_oid, kept.pending_trigger = kept.sl_oid, desired
            ok = self.broker.cancel(kept.sl_oid)
            self._event("TRAIL_REPLACE", kept.sl_oid, desired, f"modify unavailable; cancel ok={ok}")
            if not ok:
                kept.self_cancel_oid, kept.pending_trigger = None, None
            self.last_modify_ts = self.now_fn().timestamp()
            return
        try:
            self.broker.modify_sl(kept, kept.sl_oid, kept.qty, desired)
        except BrokerError as exc:
            kept.modify_fails += 1
            self._event("TRAIL_MODIFY_FAILED", kept.sl_oid, desired, f"try {kept.modify_fails}: {exc}")
            self._mark_modify_broken(kept, str(exc))
            return  # next trail step uses cancel + re-place
        kept.modify_fails = 0
        kept.sl_trigger = desired
        self.last_modify_ts = self.now_fn().timestamp()
        self._event("TRAIL_MOVED", kept.sl_oid, desired, f"best {self.best_price:.2f}")

    def _mark_modify_broken(self, leg: Leg, why: str) -> None:
        if not self.modify_broken:
            self.modify_broken = True
            self._alert("Stop modify failed", f"{leg.side} {leg.symbol}: {why[:150]}. Using cancel + re-place for the rest of today.", 0xE67E22)

    # -- CLOSING -----------------------------------------------------------
    def _begin_closing(self, reason: str) -> None:
        self.closing_reason = reason
        self.state = CLOSING
        for leg in self._open_legs():
            leg.closing = True
        self._event("CLOSING", None, None, reason)
        color = 0x2ECC71 if reason == "TIME_EXIT" else 0xE74C3C
        self._alert(f"Closing ({reason})", "Cancelling stops and selling remaining legs at market.", color)

    def _begin_leg_close(self, leg: Leg, reason: str) -> None:
        leg.closing = True
        leg.exit_reason = reason
        self._event("LEG_CLOSING", leg.sl_oid, None, f"{leg.side} {reason}")

    def _tick_closing(self) -> None:
        for leg in self._open_legs():
            self._advance_close(leg)
        if not self._open_legs():
            self._finish_all(self.closing_reason or "CLOSED")

    def _advance_close(self, leg: Leg) -> None:
        """One step of: cancel stop -> confirm cancelled -> market sell -> confirm filled."""
        reason = self.closing_reason or leg.exit_reason or "CLOSE"
        # 1. exit order already placed: wait for confirmation
        if leg.exit_oid:
            o = self.broker.order(leg.exit_oid)
            now_ts = self.now_fn().timestamp()
            if o and o.status == S_COMPLETE:
                self._finish_leg(leg, o.avg_price or self._px(leg), reason)
            elif o and o.status in S_CANCELLED:
                self._event("EXIT_ORDER_FAILED", leg.exit_oid, None, f"{leg.side} {o.status}; retrying")
                leg.exit_oid, leg.exit_sent_at = None, None
            elif (
                o and o.status in S_ACTIVE and leg.exit_sent_at is not None
                and now_ts - leg.exit_sent_at >= self.cfg.exit_requote_s
            ):
                # Kotak turns API market orders into limits ~2% below LTP; in a fast fall that limit can sit unfilled.
                ok = self.broker.cancel(leg.exit_oid)
                self._event("EXIT_REQUOTE", leg.exit_oid, self._px(leg), f"{leg.side} unfilled {self.cfg.exit_requote_s:.0f}s; cancel ok={ok}")
                leg.exit_sent_at = now_ts  # next tick sees it cancelled and re-sends at a fresh price
            return
        # 2. the stop must be gone first, otherwise we could end up short
        if leg.sl_oid:
            o = self.broker.order(leg.sl_oid)
            if o is None:
                if self._unknown(leg, leg.sl_oid) < 3:
                    self.broker.cancel(leg.sl_oid)
                    return
            elif o.status == S_COMPLETE:
                self._finish_leg(leg, o.avg_price or leg.sl_trigger, "SL")
                return
            elif o.status in S_ACTIVE:
                ok = self.broker.cancel(leg.sl_oid)
                self._event("SL_CANCEL", leg.sl_oid, None, f"{leg.side} ok={ok}")
                return
        # 3. market sell whatever is still held
        held = self.broker.net_qty(leg)
        foreign = self._foreign_selling(leg)
        if held is None:
            qty = leg.qty
        else:
            qty = min(leg.qty, held - foreign)  # never more than we bought, nor what an outside SELL is already selling
            if qty <= 0:
                outside = foreign > 0 and held > 0
                if outside:
                    self._event("EXTERNAL_EXIT", None, self._px(leg), f"{leg.side} outside SELL working for {foreign}; not selling")
                self._finish_leg(leg, self._px(leg), "EXTERNAL_EXIT" if outside else (reason if reason != "CLOSE" else "ALREADY_FLAT"))
                return
        try:
            oid = self.broker.market_sell(leg, qty, "KDN-EXIT")
        except BrokerError as exc:
            leg.fails += 1
            self._event("MARKET_SELL_FAILED", None, None, f"{leg.side} try {leg.fails}: {exc}")
            if leg.fails in (3, 10):
                self._alert("Market sell failing", f"{leg.side} {leg.symbol}: {exc}", 0xE74C3C)
            return
        if oid is None:
            self._finish_leg(leg, self._px(leg), reason if reason != "CLOSE" else "ALREADY_FLAT")
            return
        leg.exit_oid, leg.exit_sent_at = oid, self.now_fn().timestamp()
        self._event("MARKET_SELL", oid, None, f"{leg.side} qty={qty} ({reason})")
        o = self.broker.order(oid)
        if o and o.status == S_COMPLETE:
            self._finish_leg(leg, o.avg_price, reason)

    # -- completion --------------------------------------------------------
    def _finish_all(self, reason: str) -> None:
        pts = 0.0
        rupees = 0.0
        for leg in self.legs.values():
            exit_px = leg.exit_price if leg.exit_price is not None else leg.entry_price
            pts += exit_px - leg.entry_price
            rupees += (exit_px - leg.entry_price) * leg.qty
        self.state = DONE
        self.result = {
            "reason": reason, "closing_reason": self.closing_reason, "points": round(pts, 2),
            "rupees": round(rupees, 2),
            "legs": {k: {"entry": v.entry_price, "exit": v.exit_price, "why": v.exit_reason} for k, v in self.legs.items()},
        }
        self._event("DONE", None, None, json.dumps(self.result))
        color = 0x2ECC71 if pts >= 0 else 0xE74C3C
        lines = "  ".join(
            f"{k}: {v.entry_price:.2f}->{(v.exit_price or 0):.2f} ({v.exit_reason})" for k, v in self.legs.items()
        )
        self._alert("Day done", f"{reason}: {pts:+.2f} pts ({rupees:+.0f} Rs, before costs). {lines}", color)


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------
def _setup_logger(cfg: ExitConfig, now: datetime) -> logging.Logger:
    lg = logging.getLogger("kdn_exit")
    lg.setLevel(logging.INFO)
    lg.propagate = False
    log_dir = Path(cfg.log_dir)
    if not log_dir.exists() and cfg.log_dir.startswith("/home/ubuntu"):
        log_dir = REPO_ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / f"kotak_delta_neutral_exit_{now:%Y-%m-%d}.log"
    if not any(isinstance(h, logging.FileHandler) and Path(h.baseFilename) == path for h in lg.handlers):
        for h in list(lg.handlers):
            h.close()
            lg.removeHandler(h)
        fmt = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
        fh = logging.FileHandler(path, encoding="utf-8")
        fh.setFormatter(fmt)
        lg.addHandler(fh)
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        lg.addHandler(sh)
    return lg


def no_trade_day_reason(now: datetime) -> str | None:
    if now.weekday() >= 5:
        return "weekend"
    try:
        r = kdn.get_redis_client()
    except Exception:
        return None  # Redis down: do not guess, just wait for the entry deadline
    if (kdn._read_redis_str(r, "is_market_holiday") or "").lower() == "yes":
        return "Redis is_market_holiday=yes"
    if (kdn._read_redis_str(r, "is_nifty_expiry_day") or "").lower() == "yes":
        return "Redis is_nifty_expiry_day=yes"
    return None


def build_broker(cfg: ExitConfig, now_fn: Callable[[], datetime]) -> ExitBroker:
    if cfg.dry_run:
        return PaperBroker(SignalsDbPrices(cfg.signals_db_dir, now_fn), cfg.paper_sl_limit_buffer_pct)
    return KotakBroker(cfg.product)


def _buy_config_product() -> str | None:
    """The product (MIS/NRML) the buyer is configured with, or None if it cannot be read."""
    try:
        return str(kdn.load_config().product).upper()
    except Exception:
        return None


def run(
    cfg: ExitConfig,
    *,
    once: bool = False,
    now_fn: Callable[[], datetime] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    broker: ExitBroker | None = None,
) -> int:
    now_fn = now_fn or (lambda: datetime.now(IST))
    now = now_fn()
    log = _setup_logger(cfg, now)
    paper = cfg.dry_run
    trade_date = now.date().isoformat()
    db_path = kdn._resolve_state_db_path(cfg.state_db_path)
    store = StateStore(db_path)

    if not paper:
        buy_product = _buy_config_product()
        if buy_product and buy_product != cfg.product:
            msg = (
                f"Product mismatch: BUY config uses {buy_product} but the exit config uses {cfg.product}. "
                "Stops and exits would go to the wrong product. Make both YAML files identical."
            )
            log.error(msg)
            kdn.send_discord_alert("KDN Exit: PRODUCT MISMATCH", msg, 0xE74C3C)
            return 3

    saved = store.load(trade_date, paper)
    if saved and saved.get("state") == DONE:
        log.info("Already DONE for %s (%s)", trade_date, saved.get("result", {}).get("reason"))
        return 0

    start = _at(now, cfg.start_ist)
    if now < start and not once:
        wait = (start - now).total_seconds()
        log.info("Waiting %.0fs until %s IST", wait, cfg.start_ist)
        sleep_fn(wait)

    # 1. wait for the buyer to fill
    entry: EntryRecord | None = None
    while True:
        now = now_fn()
        if paper:
            live_status, _ = load_entry(cfg, trade_date, False, db_path)
            if live_status == "FILLED":  # misconfiguration: real position, but this watcher is only paper trading
                msg = "A LIVE entry is FILLED but the exit script is in DRY_RUN: positions have NO stops. Set DRY_RUN: false or act manually."
                log.error(msg)
                kdn.send_discord_alert("KDN Exit: MODE MISMATCH", msg, 0xE74C3C)
                return 3
        status, entry = load_entry(cfg, trade_date, paper, db_path)
        if status == "FILLED":
            break
        if status in ("ROLLED_BACK", "CANCELLED_UNFILLED"):
            log.info("Ledger says %s - no position to manage.", status)
            return 0
        if status == "UNWIND_FAILED":
            kdn.send_discord_alert("KDN Exit: UNWIND_FAILED", "Buy rollback failed; running flatten-only now.", 0xE74C3C)
            return flatten_only(cfg, now_fn=now_fn)
        if status == "NONE":
            reason = no_trade_day_reason(now)
            if reason:
                log.info("No trade today (%s).", reason)
                return 0
        if now >= _at(now, cfg.entry_wait_until_ist):
            log.info("No entry today (waited until %s IST).", cfg.entry_wait_until_ist)
            return 0
        if once:
            log.info("No FILLED entry yet (%s).", status)
            return 0
        sleep_fn(5.0)

    assert entry is not None
    broker = broker or build_broker(cfg, now_fn)
    if paper and isinstance(broker, PaperBroker) and not saved:
        for leg in entry.legs.values():
            broker.open_position(leg, leg.qty)
    notify = kdn.send_discord_alert
    engine = ExitEngine(cfg, broker, store, entry, now_fn, notify=notify, log=log, paper=paper)
    log.info("Managing %s (%s) paper=%s state=%s", trade_date, ", ".join(l.symbol for l in entry.legs.values()), paper, engine.state)

    end = _at(now, cfg.loop_end_ist)
    while True:
        try:
            engine.tick()
        except Exception as exc:  # never die silently with positions open
            log.exception("tick failed: %s", exc)
            engine._alert("Tick error", f"{type(exc).__name__}: {exc}", 0xE74C3C)
        if engine.state == DONE or once:
            break
        if now_fn() >= end:
            engine._alert(
                "NOT FLAT AT LOOP END",
                f"State {engine.state}. Check Kotak positions NOW: "
                + ", ".join(f"{l.symbol}={l.state}" for l in engine.legs.values()),
                0xE74C3C,
            )
            return 2
        sleep_fn(cfg.poll_seconds)
    return 0


def flatten_only(cfg: ExitConfig, now_fn: Callable[[], datetime] | None = None) -> int:
    """Watchdog: cancel every open SELL order on today's two symbols, then market-sell any open quantity."""
    now_fn = now_fn or (lambda: datetime.now(IST))
    now = now_fn()
    log = _setup_logger(cfg, now)
    if cfg.dry_run:
        log.info("flatten-only: DRY_RUN (paper) - nothing to do.")
        return 0
    trade_date = now.date().isoformat()
    db_path = kdn._resolve_state_db_path(cfg.state_db_path)
    conn = kdn._connect_state_db(db_path)
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM daily_entries WHERE trade_date=? AND dry_run=0", (trade_date,)).fetchone()
    finally:
        conn.close()
    if not row:
        log.info("flatten-only: no live entry today.")
        return 0
    symbols = {str(row["call_symbol"]).upper(), str(row["put_symbol"]).upper()}
    ledger_qty = int(row["quantity"] or 0)
    if ledger_qty <= 0:
        log.error("flatten-only: ledger quantity missing/zero; refusing to act blindly.")
        kdn.send_discord_alert("KDN watchdog skipped", "ledger quantity missing; check manually", 0xE74C3C)
        return 1
    broker = KotakBroker(cfg.product)
    try:
        broker.refresh()
        for oid, r in broker._orders.items():
            if (
                str(r.get("trading_symbol") or "").upper() in symbols
                and str(r.get("transaction_type") or "").upper() == "SELL"
                and str(r.get("status") or "") in S_ACTIVE
                and 0 < int(float(r.get("quantity") or 0)) <= ledger_qty  # ours: never cancel a bigger (other track's) order
            ):
                log.info("flatten-only: cancelling %s", oid)
                broker.cancel(oid)
        time.sleep(3.0)
        failed = []
        held: dict[str, int] = {}
        tokens: dict[str, str] = {}
        for p in broker._positions():
            sym = str(p.get("tradingsymbol") or p.get("trading_symbol") or "").upper()
            prod = str(p.get("product") or p.get("producttype") or cfg.product).upper()
            if sym in symbols and prod == cfg.product.upper():  # only rows in our product
                held[sym] = held.get(sym, 0) + int(float(p.get("net_quantity") or 0))
                tokens.setdefault(sym, str(p.get("instrument_token") or ""))
        for sym, net in sorted(held.items()):
            if net > 0:
                sell_qty = min(net, ledger_qty)  # at most what this track bought, once per symbol
                leg = Leg("CE" if sym.endswith("CE") else "PE", sym, tokens[sym], 0, sell_qty)
                try:
                    oid = broker.market_sell(leg, sell_qty, "KDN-WATCHDOG")
                    log.warning("flatten-only: sold %s qty=%d (%s)", sym, sell_qty, oid)
                    kdn.send_discord_alert("KDN watchdog sold open position", f"{sym} qty={sell_qty} order={oid}", 0xE67E22)
                except BrokerError as exc:
                    failed.append(f"{sym}: {exc}")
        if failed:
            kdn.send_discord_alert("KDN watchdog FAILED", "; ".join(failed), 0xE74C3C)
            return 1
    except Exception as exc:
        log.exception("flatten-only error: %s", exc)
        kdn.send_discord_alert("KDN watchdog ERROR", f"{type(exc).__name__}: {exc}", 0xE74C3C)
        return 1
    return 0


def _acquire_lock() -> Any:
    try:
        import fcntl
    except ImportError:  # non-Linux dev machine
        return object()
    fh = open(LOCK_PATH, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None
    return fh


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Kotak Neo delta-neutral exit manager")
    ap.add_argument("--config", type=Path, default=None)
    ap.add_argument("--live", action="store_true", help="Force DRY_RUN=false")
    ap.add_argument("--dry-run", action="store_true", help="Force DRY_RUN=true (paper broker)")
    ap.add_argument("--once", action="store_true", help="Run a single tick and exit")
    ap.add_argument("--flatten-only", action="store_true", help="Watchdog: sell any open KDN position now")
    ap.add_argument("--status", action="store_true", help="Print today's saved state and exit")
    args = ap.parse_args(argv)
    if args.live and args.dry_run:
        raise ValueError("Cannot pass both --live and --dry-run")

    cfg = load_exit_config(args.config)
    if args.dry_run:
        cfg = ExitConfig(**{**cfg.__dict__, "dry_run": True})
    elif args.live:
        cfg = ExitConfig(**{**cfg.__dict__, "dry_run": False})

    if args.status:
        today = datetime.now(IST).date().isoformat()
        store = StateStore(kdn._resolve_state_db_path(cfg.state_db_path))
        print(json.dumps(store.load(today, cfg.dry_run), indent=2, default=str))
        return 0
    if args.flatten_only:
        return flatten_only(cfg)

    lock = _acquire_lock()
    if lock is None:
        print("Another kotak_delta_neutral_exit instance is running; exiting.")
        return 0
    return run(cfg, once=args.once)


if __name__ == "__main__":
    sys.exit(main())
