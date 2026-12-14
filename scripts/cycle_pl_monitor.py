#!/usr/bin/env python3
"""
Per-cycle P&L monitor & combined profit-target square-off executor (Tuesday OR Thursday).

Usage:
    # Read-only monitoring (default — never mutates DB, Redis, or broker):
    .venv/bin/python scripts/cycle_pl_monitor.py --thursday
    .venv/bin/python scripts/cycle_pl_monitor.py --tuesday --watch 60
    .venv/bin/python scripts/cycle_pl_monitor.py --thursday --json

    # Profit-target square-off (--profit-exit is dry-run unless --execute is passed):
    .venv/bin/python scripts/cycle_pl_monitor.py --tuesday --profit-exit
    .venv/bin/python scripts/cycle_pl_monitor.py --tuesday --profit-exit --execute

Data sources (in order of trust):
  * BUY leg identity and buy price  -> local DB (strategy_buy_snapshots), selected by track tag
  * Open / sold status and quantity -> broker positions and order book (live)
  * Sold price for legs sold today  -> broker order book (SELL orders, filled qty, avg price)
  * Current LTP of open legs        -> broker quote API (live)
  * Sold price for legs sold on an earlier day -> local DB / active snapshot FSM exit price.
    If that is also missing, the script exits with code 2 ("insufficient data").

Exit threshold rules & Redis configurability (Redis -> .env -> code default):
  * Opening volatility window (09:15 through OPENING_WINDOW_END_IST, default 09:35 IST):
      - 2 active legs: combined cycle P&L strictly > OPENING_DUAL_LEG_MIN_PCT (default 30.0%)
      - 1 active leg:  open leg's own P&L >= OPENING_SINGLE_LEG_MIN_PCT (default 50.0%)
  * Regular hours (outside opening window):
      - combined cycle P&L >= --threshold (or PROFIT_TARGET_EXIT_PCT, default 20.0%)

SAFETY: Without `--profit-exit --execute`, this script never writes to the DB or Redis, and
never places, modifies, or cancels orders. Live execution acquires `broker_execution_lock`,
cancels open orders belonging to the cycle, places sequential MARKET SELL orders (higher-P&L
leg first), waits for fill confirmation, and records fills via `auto_record_manual_exit`.
"""

from __future__ import annotations

import argparse
import glob
import json
from datetime import datetime, timedelta, timezone
import logging
import os
import sqlite3
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

SQLITE_DIR = os.environ.get("SQLITE_STRATEGIES_DIR", "/home/ubuntu/sqlite/strategies")
IST = timezone(timedelta(hours=5, minutes=30))


def _get_logger() -> logging.Logger:
    """Return a timestamped logger matching nifty50_strategies stderr format."""
    log = logging.getLogger("nifty50_strategies")
    if not log.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        log.propagate = False
    return log


logger = _get_logger()

TRACKS = {
    "tuesday": {
        "strategy_name": "nifty50_weekly_option_collector",
        "strategy_names": ("nifty50_weekly_option_collector", "nifty50_options_strategy"),
        "buy_tag": "TUE-BUY",
        "db_glob": "nifty50_weekly_data_*_*.db",
    },
    "thursday": {
        "strategy_name": "nifty50_thursday_3day_collector",
        "strategy_names": ("nifty50_thursday_3day_collector",),
        "buy_tag": "THU-BUY",
        "db_glob": "nifty50_thursday_data_*_*.db",
    },
}

LEG_TYPES = (("CALL", "CE", "call"), ("PUT", "PE", "put"))
PRICE_MISMATCH_TOLERANCE = 0.05
SELL_STATUSES = ("complete", "filled", "partially filled", "partially_filled")


class InsufficientData(Exception):
    """Raised when a leg's P&L cannot be computed from broker or local DB data."""


# ---------------------------------------------------------------------------
# Local DB (read-only)
# ---------------------------------------------------------------------------

def _ro_connect(db_path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)


def find_latest_cycle(
    track: str,
    cycle_id: Optional[str] = None,
    include_paper: bool = True,
) -> Tuple[str, Dict[str, Any]]:
    """Return (db_path, buy_snapshot_row) for the newest active/entered cycle of the track."""
    spec = TRACKS[track]
    strategy_names = tuple(spec.get("strategy_names") or (spec["strategy_name"],))
    placeholders = ",".join("?" for _ in strategy_names)
    status_clause = "entry_status IN ('FILLED', 'PAPER_ENTRY')" if include_paper else "entry_status = 'FILLED'"
    best: Optional[Tuple[Tuple[int, str], str, Dict[str, Any]]] = None
    for db_path in glob.glob(os.path.join(SQLITE_DIR, spec["db_glob"])):
        try:
            conn = _ro_connect(db_path)
        except sqlite3.Error:
            continue
        try:
            conn.row_factory = sqlite3.Row
            if cycle_id:
                rows = conn.execute(
                    f"SELECT * FROM strategy_buy_snapshots WHERE strategy_name IN ({placeholders}) AND cycle_id = ?",
                    (*strategy_names, cycle_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT * FROM strategy_buy_snapshots WHERE strategy_name IN ({placeholders}) AND {status_clause}",
                    strategy_names,
                ).fetchall()
        except sqlite3.Error:
            rows = []
        finally:
            conn.close()
        for row in rows:
            row = dict(row)
            key = (int(row.get("captured_at") or 0), str(row.get("week_start_date") or ""))
            if best is None or key > best[0]:
                best = (key, db_path, row)
    if best is None:
        raise InsufficientData(f"No {track} cycle found in {SQLITE_DIR} (cycle_id={cycle_id or 'latest'})")
    return best[1], best[2]


def load_prior_sold_price(db_path: str, cycle_id: str, leg: str) -> Optional[float]:
    """Latest FSM exit price recorded for a leg in the local DB (used only for earlier-day sells)."""
    col = "fsm_call_exit_price" if leg == "CALL" else "fsm_put_exit_price"
    conn = _ro_connect(db_path)
    try:
        row = conn.execute(
            f"SELECT {col} FROM strategy_hourly_data WHERE cycle_id = ? AND {col} IS NOT NULL "
            f"ORDER BY id DESC LIMIT 1",
            (cycle_id,),
        ).fetchone()
    except sqlite3.Error:
        row = None
    finally:
        conn.close()
    if not row or row[0] in (None, 0):
        return None
    return float(row[0])


# ---------------------------------------------------------------------------
# Broker (read-only)
# ---------------------------------------------------------------------------

def _as_list(raw: Any) -> List[Dict[str, Any]]:
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, dict)]
    if isinstance(raw, dict):
        data = raw.get("data")
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
    return []


def _f(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _order_sell_fills(order: Dict[str, Any]) -> Tuple[int, float]:
    """(filled_qty, avg_price) for a SELL order; (0, 0.0) if nothing filled."""
    filled = int(_f(order.get("filled_quantity")))
    avg = _f(order.get("average_price"))
    if filled <= 0 or avg <= 0:
        return 0, 0.0
    return filled, avg


def _contract_matches(item: Dict[str, Any], strike: int, opt_type: str, expiry_yyyymmdd: str) -> bool:
    """Exact contract identity using the repo matcher; ambiguous (None) counts as no match."""
    from common.broker_adapters import contract_match_status

    return contract_match_status(
        item,
        target_strike=strike,
        target_opt_type=opt_type,
        target_expiry=expiry_yyyymmdd,
        target_underlying="NIFTY",
    ) is True


class BrokerView:
    """Snapshot of broker state for one run. Only read calls are made."""

    def __init__(self, broker: str):
        from common.broker_adapters import get_broker_adapter
        from common.entry_order_manager import get_broker_token

        self.broker = broker
        self.adapter = get_broker_adapter(broker)
        self.token = get_broker_token(broker)
        self.positions = _as_list(self.adapter.fetch_positions(self.token))
        self.orders = self.adapter.fetch_order_book(self.token)

    def order_by_id(self, order_id: str) -> Optional[Dict[str, Any]]:
        for o in self.orders:
            if str(o.get("order_id") or "") == str(order_id):
                return o
        return None

    def position_for(self, instrument_token: str = "", strike: int = 0, opt_type: str = "", expiry: str = "") -> Optional[Dict[str, Any]]:
        for p in self.positions:
            if instrument_token and str(p.get("instrument_token") or "") == instrument_token:
                return p
        if strike and opt_type and expiry:
            for p in self.positions:
                if _contract_matches(p, strike, opt_type, expiry):
                    return p
        return None

    def sells_today(self, instrument_token: str, symbol: str) -> List[Tuple[int, float, str]]:
        """Filled SELL orders for this contract today: [(qty, avg_price, order_id)]."""
        out = []
        for o in self.orders:
            if str(o.get("transaction_type") or "").upper() != "SELL":
                continue
            same = (instrument_token and str(o.get("instrument_token") or "") == instrument_token) or (
                symbol and str(o.get("trading_symbol") or "").upper() == symbol.upper()
            )
            if not same:
                continue
            qty, avg = _order_sell_fills(o)
            if qty > 0:
                out.append((qty, avg, str(o.get("order_id"))))
        return out

    def ltp(self, instrument_token: str, symbol: str) -> Optional[float]:
        return self.adapter.fetch_ltp(self.token, instrument_token, symbol)


# ---------------------------------------------------------------------------
# P&L math (pure; unit-tested)
# ---------------------------------------------------------------------------

def value_leg(
    buy_qty: int,
    buy_price: float,
    open_qty: int,
    ltp: Optional[float],
    sells_today: List[Tuple[int, float, str]],
    prior_sold_price: Optional[float],
) -> Dict[str, Any]:
    """
    P&L for one leg, measured from the BUY price.

      realised   = sum over sells of (sell_price - buy_price) * qty
                   (sells today from broker; any quantity sold on an earlier day at the DB price)
      unrealised = open_qty * (ltp - buy_price)
    """
    if buy_qty <= 0:
        raise InsufficientData("BUY quantity is unknown or zero")
    sold_today_qty = sum(q for q, _, _ in sells_today)
    prior_qty = buy_qty - open_qty - sold_today_qty
    if open_qty < 0 or prior_qty < 0:
        raise InsufficientData(
            f"Quantity mismatch: buy={buy_qty} open={open_qty} sold_today={sold_today_qty}"
        )

    realised = 0.0
    for q, avg, _ in sells_today:
        realised += (avg - buy_price) * q

    if prior_qty > 0:
        if prior_sold_price is None:
            raise InsufficientData(
                f"{prior_qty} qty SOLD on an earlier day: sell price not known from broker or local DB"
            )
        realised += (prior_sold_price - buy_price) * prior_qty

    unrealised = 0.0
    if open_qty > 0:
        if ltp is None or ltp <= 0:
            raise InsufficientData("Open leg has no live LTP from broker")
        unrealised = (ltp - buy_price) * open_qty

    open_pl_pct = (
        round((ltp - buy_price) / buy_price * 100.0, 2)
        if (open_qty > 0 and buy_price > 0 and ltp is not None)
        else None
    )

    return {
        "buy_qty": buy_qty,
        "buy_price": buy_price,
        "open_qty": open_qty,
        "ltp": ltp,
        "open_pl_pct": open_pl_pct,
        "sold_today_qty": sold_today_qty,
        "sold_today_avg": (sum(q * a for q, a, _ in sells_today) / sold_today_qty) if sold_today_qty else None,
        "prior_sold_qty": prior_qty,
        "prior_sold_price": prior_sold_price,
        "realised": round(realised, 2),
        "unrealised": round(unrealised, 2),
        "leg_pl": round(realised + unrealised, 2),
        "cost": round(buy_price * buy_qty, 2),
    }


# ---------------------------------------------------------------------------
# Cycle evaluation
# ---------------------------------------------------------------------------

def _resolve_leg(broker: BrokerView, leg_name: str, opt_type: str, db_row: Dict[str, Any], expiry: str,
                 buy_tag: str, warnings: List[str], snapshot_entry_qty: Optional[int]) -> Dict[str, Any]:
    prefix = "call" if leg_name == "CALL" else "put"
    order_id = str(db_row.get(f"{prefix}_order_id") or "")
    strike = int(db_row.get(f"{prefix}_strike") or 0)
    db_buy_price = _f(db_row.get(f"{prefix}_buy_price"))
    if not order_id or strike <= 0 or db_buy_price <= 0:
        raise InsufficientData(f"{leg_name}: incomplete BUY record in DB (order_id/strike/buy_price)")

    buy_order = broker.order_by_id(order_id)
    instrument_token = ""
    symbol = ""
    buy_qty = 0
    if buy_order is not None:
        instrument_token = str(buy_order.get("instrument_token") or "")
        symbol = str(buy_order.get("trading_symbol") or "")
        buy_qty = int(_f(buy_order.get("filled_quantity")))
        if str(buy_order.get("status") or "").lower() not in ("complete", "completed", "filled"):
            warnings.append(f"{leg_name}: BUY order {order_id} status is {buy_order.get('status')!r}")
        if buy_tag and buy_order.get("tag") and str(buy_order.get("tag") or "") != buy_tag:
            warnings.append(f"{leg_name}: BUY order {order_id} tag {buy_order.get('tag')!r} != {buy_tag!r}")
        broker_avg = _f(buy_order.get("average_price"))
        if broker_avg > 0 and abs(broker_avg - db_buy_price) > PRICE_MISMATCH_TOLERANCE:
            warnings.append(
                f"{leg_name}: DB buy price {db_buy_price} differs from broker avg {broker_avg} (DB used)"
            )
    else:
        warnings.append(f"{leg_name}: BUY order {order_id} not in today's order book (earlier-day entry)")

    pos = broker.position_for(instrument_token=instrument_token, strike=strike, opt_type=opt_type, expiry=expiry)
    if pos is not None:
        instrument_token = instrument_token or str(pos.get("instrument_token") or "")
        symbol = symbol or str(pos.get("trading_symbol") or pos.get("tradingsymbol") or "")
    open_qty = int(_f(pos.get("quantity"))) if pos is not None else 0

    qty_source = "broker order book" if buy_order is not None else None
    if buy_qty <= 0 and pos is not None:
        buy_qty = int(_f(pos.get("overnight_buy_quantity")) + _f(pos.get("day_buy_quantity")))
        qty_source = "broker positions"
    if buy_qty <= 0 and snapshot_entry_qty:
        # Broker has no record of an earlier-day BUY (order book is today-only); use the
        # cycle's local snapshot entry_qty. This is labelled in the output as a fallback.
        buy_qty = int(snapshot_entry_qty)
        qty_source = "local snapshot entry_qty (fallback)"
        warnings.append(f"{leg_name}: BUY quantity taken from local snapshot ({buy_qty}); broker has no record of BUY {order_id}")

    return {
        "leg": leg_name,
        "strike": strike,
        "opt_type": opt_type,
        "order_id": order_id,
        "instrument_token": instrument_token,
        "symbol": symbol,
        "buy_price": db_buy_price,
        "open_qty": open_qty,
        "buy_qty": buy_qty,
        "qty_source": qty_source,
    }


def _load_active_snapshot(track: str, cycle_id: str) -> Optional[Dict[str, Any]]:
    """Load the active local snapshot JSON if it matches cycle_id."""
    fname = "current_week_buy.json" if track == "tuesday" else "current_thursday_buy.json"
    try:
        with open(os.path.join(SQLITE_DIR, fname), encoding="utf-8") as fh:
            snap = json.load(fh)
    except (OSError, ValueError):
        return None
    if str(snap.get("cycle_id") or "") != cycle_id:
        return None
    return snap


def _snapshot_entry_qty(track: str, cycle_id: str) -> Optional[int]:
    """entry_qty of the active local snapshot if it is the same cycle (fallback only)."""
    snap = _load_active_snapshot(track, cycle_id)
    if not snap:
        return None
    qty = int(_f(snap.get("entry_qty")))
    return qty if qty > 0 else None


def _snapshot_prior_sold_price(track: str, cycle_id: str, leg: str) -> Optional[float]:
    """Exit price recorded in active snapshot alpha_fsm for an earlier-day closed leg (fallback)."""
    snap = _load_active_snapshot(track, cycle_id)
    if not snap:
        return None
    fsm = snap.get("alpha_fsm")
    if not isinstance(fsm, dict):
        return None
    leg_key = "call_leg" if leg == "CALL" else "put_leg"
    leg_data = fsm.get(leg_key)
    if not isinstance(leg_data, dict):
        return None
    px = _f(leg_data.get("exit_price"))
    return px if px > 0 else None


def _leg_status(open_qty: int, sold_qty: int) -> str:
    if open_qty > 0 and sold_qty > 0:
        return "PARTIAL"
    if open_qty > 0:
        return "OPEN"
    return "SOLD"


def evaluate_cycle(track: str, broker_name: Optional[str] = None, cycle_id: Optional[str] = None,
                   broker_view: Optional["BrokerView"] = None) -> Dict[str, Any]:
    if track not in TRACKS:
        raise InsufficientData(f"Unknown track {track!r}")
    spec = TRACKS[track]
    db_path, row = find_latest_cycle(track, cycle_id)
    if str(row.get("entry_status") or "").upper().strip() == "PAPER_ENTRY":
        return evaluate_strategy_pl(track, db_path, row, broker_view=broker_view)
    broker_name = (broker_name or row.get("broker") or "upstox").lower()
    expiry = str(row["expiry_date"])
    cycle = str(row["cycle_id"])
    warnings: List[str] = []

    broker = broker_view or BrokerView(broker_name)
    legs_out: Dict[str, Any] = {}
    total_pl = 0.0
    total_cost = 0.0

    snapshot_qty = _snapshot_entry_qty(track, cycle)
    for leg_name, opt_type, _ in LEG_TYPES:
        spec_leg = _resolve_leg(broker, leg_name, opt_type, row, expiry, spec["buy_tag"], warnings, snapshot_qty)
        sells = broker.sells_today(spec_leg["instrument_token"], spec_leg["symbol"])
        ltp = None
        if spec_leg["open_qty"] > 0:
            ltp = broker.ltp(spec_leg["instrument_token"], spec_leg["symbol"])
        prior_price = None
        prior_source = None
        sold_today = sum(q for q, _, _ in sells)
        if spec_leg["buy_qty"] - spec_leg["open_qty"] - sold_today > 0:
            prior_price = load_prior_sold_price(db_path, cycle, leg_name)
            if prior_price is not None:
                prior_source = "local DB"
            else:
                prior_price = _snapshot_prior_sold_price(track, cycle, leg_name)
                if prior_price is not None:
                    prior_source = "local snapshot"
        val = value_leg(spec_leg["buy_qty"], spec_leg["buy_price"], spec_leg["open_qty"], ltp, sells, prior_price)
        val.update({
            "leg": leg_name,
            "strike": spec_leg["strike"],
            "opt_type": opt_type,
            "symbol": spec_leg["symbol"],
            "order_id": spec_leg["order_id"],
            "instrument_token": spec_leg["instrument_token"],
            "qty_source": spec_leg["qty_source"],
            "status": _leg_status(spec_leg["open_qty"], sold_today + val["prior_sold_qty"]),
            "sold_source": (
                "broker order book" if sold_today else (prior_source if val["prior_sold_qty"] > 0 else None)
            ),
        })
        legs_out[leg_name] = val
        total_pl += val["leg_pl"]
        total_cost += val["cost"]

    return {
        "track": track,
        "cycle_id": cycle,
        "expiry": expiry,
        "broker": broker_name,
        "db_path": db_path,
        "timestamp_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        "legs": legs_out,
        "total_pl": round(total_pl, 2),
        "total_cost": round(total_cost, 2),
        "total_pl_pct": round(total_pl / total_cost * 100, 2) if total_cost else 0.0,
        "currency_note": "All P&L values are INR = (price - BUY price) x quantity",
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def render(result: Dict[str, Any]) -> str:
    lines = [
        f"{result['timestamp_ist']}  track={result['track']}  cycle={result['cycle_id']}  "
        f"expiry={result['expiry']}  broker={result['broker']}",
        f"{'LEG':<6}{'CONTRACT':<22}{'QTY':>5}{'BUY':>10}{'OPEN':>6}{'LTP':>10}{'SOLD(qty@px)':>20}"
        f"{'REALISED':>12}{'UNREAL':>12}{'LEG P&L':>12}  STATUS",
    ]
    for name in ("CALL", "PUT"):
        l = result["legs"][name]
        sold = "-"
        if l["sold_today_qty"]:
            sold = f"{l['sold_today_qty']}@{l['sold_today_avg']:.2f}"
        if l["prior_sold_qty"] > 0:
            sold += f" +{l['prior_sold_qty']}@{l['prior_sold_price']:.2f}(DB)"
        ltp = f"{l['ltp']:.2f}" if l["ltp"] is not None else "-"
        contract = l["symbol"] or f"{l['strike']} {l['opt_type']}"
        lines.append(
            f"{name:<6}{contract[:21]:<22}{l['buy_qty']:>5}{l['buy_price']:>10.2f}"
            f"{l['open_qty']:>6}{ltp:>10}{sold:>20}{l['realised']:>12.2f}{l['unrealised']:>12.2f}"
            f"{l['leg_pl']:>12.2f}  {l['status']}"
        )
    lines.append(
        f"TOTAL P&L: INR {result['total_pl']:+,.2f}   "
        f"P&L %: {result['total_pl_pct']:+.2f}% of BUY cost INR {result['total_cost']:,.2f}"
    )
    for w in result["warnings"]:
        lines.append(f"WARNING: {w}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Combined profit-exit (ACTS ON THE BROKER ONLY WITH --execute)
# ---------------------------------------------------------------------------

PROFIT_EXIT_TAG = "PT20-SQ"
PROFIT_EXIT_REASON = "PROFIT_TARGET_20PCT_SQUAREOFF"
PROFIT_EXIT_REASON_OPENING = "OPENING_VOLATILITY_PROFIT_SQUAREOFF"
MARKET_OPEN_IST = (9, 15)
DEFAULT_PROFIT_THRESHOLD_PCT = 20.0
OPENING_DUAL_LEG_MIN_PCT = 30.0
OPENING_SINGLE_LEG_MIN_PCT = 50.0
MARKET_CLOSE_IST = (15, 45)
FILL_POLL_SECONDS = 2.0
FILL_POLL_ATTEMPTS = 15
TRACK_AUTO_STRATEGY = {"tuesday": "5day_strategy", "thursday": "3day_strategy"}


def _opening_window_config() -> tuple[tuple[int, int], float, float]:
    """Resolve (end_hm, dual_leg_min_pct, single_leg_min_pct) from Redis -> .env -> defaults."""
    from config import get_config_float, get_opening_window_end_ist

    end_hm = get_opening_window_end_ist()
    dual_pct = get_config_float("OPENING_DUAL_LEG_MIN_PCT", OPENING_DUAL_LEG_MIN_PCT, min_value=0.0)
    single_pct = get_config_float("OPENING_SINGLE_LEG_MIN_PCT", OPENING_SINGLE_LEG_MIN_PCT, min_value=0.0)
    return end_hm, dual_pct, single_pct


def _regular_profit_threshold_pct() -> float:
    """Resolve regular-hours combined P&L target % from Redis -> .env -> default (20.0)."""
    from config import PROFIT_TARGET_EXIT_PCT, get_config_float

    return get_config_float("PROFIT_TARGET_EXIT_PCT", PROFIT_TARGET_EXIT_PCT, min_value=0.0)


def _is_market_open_ist(now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(IST)
    hm = (now.hour, now.minute)
    return now.weekday() < 5 and MARKET_OPEN_IST <= hm <= MARKET_CLOSE_IST


def _is_opening_window_ist(now: Optional[datetime] = None) -> bool:
    """Return True only when explicit `now` falls inside the configured opening window (default 09:15-09:35 IST)."""
    if now is None:
        return False
    from common.calendar_utils import is_opening_volatility_window_ist
    return is_opening_volatility_window_ist(now)


def _open_leg_profit_pct(leg: Dict[str, Any], fallback: float = 0.0) -> float:
    """Return open leg's own percentage return: (ltp - buy_price) / buy_price * 100."""
    if leg.get("open_pl_pct") is not None:
        return float(leg["open_pl_pct"])
    buy_px = _f(leg.get("buy_price"))
    ltp = leg.get("ltp")
    if buy_px > 0 and ltp is not None:
        return round((_f(ltp) - buy_px) / buy_px * 100.0, 2)
    return float(fallback)


def open_cycle_orders(broker: "BrokerView", leg_tokens: set, leg_symbols: set) -> List[Dict[str, Any]]:
    """Open broker orders that belong to this cycle's legs. Other orders are ignored."""
    from common.broker_adapters import OPEN_ORDER_STATUSES, normalize_order_status

    found = []
    for o in broker.orders:
        if normalize_order_status(o.get("status")) not in OPEN_ORDER_STATUSES:
            continue
        tok = str(o.get("instrument_token") or "")
        sym = str(o.get("trading_symbol") or "").upper()
        if (tok and tok in leg_tokens) or (sym and sym in leg_symbols):
            found.append({k: o.get(k) for k in ("order_id", "status", "transaction_type", "trading_symbol", "quantity", "tag")})
    return found


def plan_profit_exit(result: Dict[str, Any], threshold_pct: float, now: Optional[datetime] = None) -> Dict[str, Any]:
    """
    Decide what to sell.

    - Regular hours (or `now is None`): combined cycle P&L >= threshold_pct (default 20%).
    - Opening window (09:15 through OPENING_WINDOW_END_IST, default 09:35 IST):
        * Both legs active: combined cycle P&L strictly > OPENING_DUAL_LEG_MIN_PCT (default 30.0%).
        * One leg active: active leg's own P&L >= OPENING_SINGLE_LEG_MIN_PCT (default 50.0%).
    """
    legs = result["legs"]
    active = [l for l in legs.values() if l["open_qty"] > 0]
    combined_pct = result["total_pl_pct"]
    if not active:
        return {"action": "none", "reason": "no active leg at broker"}

    if _is_opening_window_ist(now):
        end_hm, dual_min_pct, single_min_pct = _opening_window_config()
        window = f"opening_0915_{end_hm[0]:02d}{end_hm[1]:02d}"
        if len(active) >= 2:
            req_pct = dual_min_pct
            metric_pct = combined_pct
            if metric_pct <= req_pct:
                return {
                    "action": "none",
                    "window": window,
                    "open_legs": len(active),
                    "threshold_pct": req_pct,
                    "metric_pct": metric_pct,
                    "reason": (
                        f"opening window (both legs active): combined P&L {metric_pct:+.2f}% "
                        f"must exceed {req_pct:.2f}%"
                    ),
                }
        else:
            req_pct = single_min_pct
            metric_pct = _open_leg_profit_pct(active[0], fallback=combined_pct)
            if metric_pct < req_pct:
                return {
                    "action": "none",
                    "window": window,
                    "open_legs": 1,
                    "threshold_pct": req_pct,
                    "metric_pct": metric_pct,
                    "reason": (
                        f"opening window (1 leg active: {active[0]['leg']}): open leg P&L "
                        f"{metric_pct:+.2f}% below threshold {req_pct:.2f}%"
                    ),
                }
    else:
        window = "regular"
        req_pct = threshold_pct
        metric_pct = combined_pct
        if metric_pct < req_pct:
            return {
                "action": "none",
                "window": window,
                "open_legs": len(active),
                "threshold_pct": req_pct,
                "metric_pct": metric_pct,
                "reason": f"combined P&L {metric_pct:+.2f}% below threshold {req_pct:.2f}%",
            }

    # Higher leg P&L first; a single active leg is sold regardless of its own sign.
    ordered = sorted(active, key=lambda l: l["leg_pl"], reverse=True)
    return {
        "action": "square_off",
        "window": window,
        "open_legs": len(active),
        "threshold_pct": req_pct,
        "metric_pct": metric_pct,
        "combined_pl_pct": combined_pct,
        "sequence": [
            {"leg": l["leg"], "symbol": l["symbol"], "strike": l["strike"], "opt_type": l["opt_type"],
             "qty": l["open_qty"], "ltp": l["ltp"], "leg_pl": l["leg_pl"], "instrument_token": l["instrument_token"]}
            for l in ordered
        ],
    }


def _place_market_sell(broker: "BrokerView", leg: Dict[str, Any], qty: int) -> Dict[str, Any]:
    """The only place that submits an order. Called only from run_profit_exit when execute=True."""
    pos = broker.position_for(instrument_token=leg["instrument_token"]) or {}
    position = {"instrument_token": leg["instrument_token"], "tradingsymbol": leg["symbol"]}
    product = broker.adapter.get_exit_product(pos)
    return broker.adapter.place_exit_order_market(
        broker.token, position, qty, product=product, tag=PROFIT_EXIT_TAG,
    )


def _wait_for_fill(broker: "BrokerView", order_id: str) -> Dict[str, Any]:
    from common.broker_adapters import TERMINAL_CANCELLED_STATUSES, TERMINAL_FILLED_STATUSES, normalize_order_status

    for _ in range(FILL_POLL_ATTEMPTS):
        broker.orders = broker.adapter.fetch_order_book(broker.token)
        o = broker.order_by_id(order_id)
        if o is not None:
            st = normalize_order_status(o.get("status"))
            if st in TERMINAL_FILLED_STATUSES:
                return {"state": "filled", "filled_qty": int(_f(o.get("filled_quantity"))),
                        "avg_price": _f(o.get("average_price"))}
            if st in TERMINAL_CANCELLED_STATUSES:
                return {"state": st, "filled_qty": int(_f(o.get("filled_quantity"))),
                        "avg_price": _f(o.get("average_price"))}
        time.sleep(FILL_POLL_SECONDS)
    return {"state": "timeout", "filled_qty": 0, "avg_price": 0.0}


def _fresh_open_qty(broker: "BrokerView", instrument_token: str) -> int:
    """Re-read the broker position right before selling: the leg must still be open."""
    broker.positions = _as_list(broker.adapter.fetch_positions(broker.token))
    pos = broker.position_for(instrument_token=instrument_token)
    return int(_f(pos.get("quantity"))) if pos is not None else 0


def _expiry_iso(yyyymmdd: str) -> str:
    return f"{yyyymmdd[0:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]}"


def _market_holiday_flag() -> Optional[str]:
    """Redis is_market_holiday flag ('yes'/'no'). None if Redis is unreadable."""
    from config import get_redis_client

    try:
        r = get_redis_client()
        val = r.get("is_market_holiday") if r else None
    except Exception:
        return None
    if isinstance(val, bytes):
        val = val.decode("utf-8", "replace")
    return str(val).strip().lower() if val is not None else None


def _notify_profit_exit_failure(
    *,
    broker: str,
    action: str,
    track: str,
    symbol: str,
    quantity: int,
    error_reason: str,
    details: Optional[Dict[str, Any]] = None,
) -> None:
    """Dispatch Discord order-failure alert for profit-target square-off failures."""
    redis_client = None
    try:
        from config import get_redis_client
        redis_client = get_redis_client()
    except Exception:
        redis_client = None

    try:
        from common.entry_order_manager import dispatch_order_failure_discord
        dispatch_order_failure_discord(
            broker=broker,
            action=action,
            track=TRACK_AUTO_STRATEGY.get(track, track),
            symbol=symbol,
            quantity=quantity,
            error_reason=error_reason,
            details=details,
            redis_client=redis_client,
            cooldown_seconds=600,
        )
    except Exception as notify_exc:
        logger.warning("[CYCLE-PL][%s] Failed to dispatch Discord alert: %s", track.upper(), notify_exc)


def _cancel_and_confirm(view: "BrokerView", orders: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Cancel the cycle's open orders and wait until each one is confirmed cancelled."""
    from common.broker_adapters import OPEN_ORDER_STATUSES, TERMINAL_CANCELLED_STATUSES, normalize_order_status

    requests_out = []
    for o in orders:
        oid = str(o["order_id"])
        resp = view.adapter.cancel_order(view.token, oid)
        requests_out.append({"order_id": oid, "request_success": bool(resp.get("success"))})

    pending = {str(o["order_id"]) for o in orders}
    final: Dict[str, str] = {}
    for _ in range(FILL_POLL_ATTEMPTS):
        view.orders = view.adapter.fetch_order_book(view.token)
        for oid in list(pending):
            found = view.order_by_id(oid)
            st = normalize_order_status((found or {}).get("status"))
            if st in TERMINAL_CANCELLED_STATUSES:
                final[oid] = "cancelled"
                pending.discard(oid)
            elif st and st not in OPEN_ORDER_STATUSES:
                final[oid] = st  # e.g. filled meanwhile: must NOT be sold again
                pending.discard(oid)
        if not pending:
            break
        time.sleep(FILL_POLL_SECONDS)
    for oid in pending:
        final[oid] = "unconfirmed"
    return {"requests": requests_out, "final": final,
            "confirmed": all(v == "cancelled" for v in final.values())}


def _market_ltps_for_strategy(
    expiry: str,
    call_strike: int,
    put_strike: int,
    broker_view: Optional["BrokerView"] = None,
    row: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[float], Optional[float], str, str, str, str]:
    """Fetch pure market LTPs for CALL and PUT without mixing broker manual sell fills."""
    call_tok = ""
    call_sym = ""
    put_tok = ""
    put_sym = ""
    call_ltp = None
    put_ltp = None

    if broker_view is not None and row is not None:
        for opt, strike, setter in (("CE", call_strike, "call"), ("PE", put_strike, "put")):
            oid = str(row.get(f"{setter}_order_id") or "")
            ord_obj = broker_view.order_by_id(oid) if oid else None
            pos_obj = broker_view.position_for(
                instrument_token=str((ord_obj or {}).get("instrument_token") or ""),
                strike=strike,
                opt_type=opt,
                expiry=expiry,
            )
            tok = str((ord_obj or {}).get("instrument_token") or (pos_obj or {}).get("instrument_token") or "")
            sym = str((ord_obj or {}).get("trading_symbol") or (pos_obj or {}).get("trading_symbol") or (pos_obj or {}).get("tradingsymbol") or "")
            ltp_val = broker_view.ltp(tok, sym) if (tok or sym) else None
            if setter == "call":
                call_tok, call_sym, call_ltp = tok, sym, ltp_val
            else:
                put_tok, put_sym, put_ltp = tok, sym, ltp_val

    if call_ltp is None or put_ltp is None or call_ltp <= 0 or put_ltp <= 0:
        try:
            from common.angelone_client import get_nifty_option_chain
            from common.expiry import format_expiry_angelone

            exp_dt = datetime.strptime(str(expiry), "%Y%m%d").date() if "-" not in str(expiry) else datetime.strptime(str(expiry)[:10], "%Y-%m-%d").date()
            chain = get_nifty_option_chain(format_expiry_angelone(exp_dt), int(call_strike), int(put_strike)) or {}
            c_node = chain.get("call") or {}
            p_node = chain.get("put") or {}
            if call_ltp is None or call_ltp <= 0:
                call_ltp = float(c_node.get("ltp") or 0) or None
            if put_ltp is None or put_ltp <= 0:
                put_ltp = float(p_node.get("ltp") or 0) or None
            call_sym = call_sym or str(c_node.get("symbol") or f"NIFTY{call_strike}CE")
            put_sym = put_sym or str(p_node.get("symbol") or f"NIFTY{put_strike}PE")
        except Exception as exc:
            logger.debug("[CYCLE-PL] Market option chain quote lookup failed: %s", exc)

    return call_ltp, put_ltp, call_tok, call_sym, put_tok, put_sym


def evaluate_strategy_pl(
    track: str,
    db_path: str,
    row: Dict[str, Any],
    snapshot: Optional[Dict[str, Any]] = None,
    broker_view: Optional["BrokerView"] = None,
) -> Dict[str, Any]:
    """Compute pure strategy P&L ignoring any manual live broker exits.

    Uses only strategy entry buy prices, Alpha FSM leg state, and live market LTPs.
    """
    cycle = str(row["cycle_id"])
    expiry = str(row["expiry_date"])
    snap = snapshot if snapshot is not None else (_load_active_snapshot(track, cycle) or {})
    fsm = (snap.get("alpha_fsm") or {}) if isinstance(snap, dict) else {}

    call_strike = int(row.get("call_strike") or snap.get("call_strike") or 0)
    put_strike = int(row.get("put_strike") or snap.get("put_strike") or 0)
    call_buy = _f(row.get("call_buy_price") or snap.get("call_buy_price"))
    put_buy = _f(row.get("put_buy_price") or snap.get("put_buy_price"))
    if call_strike <= 0 or put_strike <= 0 or call_buy <= 0 or put_buy <= 0:
        raise InsufficientData(f"{cycle}: incomplete strategy strike/buy price in DB or snapshot")

    lot_size = int(_f(row.get("lot_size") or snap.get("lot_size") or 65))
    default_lots = 2 if track == "tuesday" else 1
    qty = int(_f(row.get("entry_qty") or snap.get("entry_qty") or (default_lots * lot_size)))
    if qty <= 0:
        qty = default_lots * lot_size

    c_ltp, p_ltp, c_tok, c_sym, p_tok, p_sym = _market_ltps_for_strategy(
        expiry, call_strike, put_strike, broker_view=broker_view, row=row
    )

    legs_out: Dict[str, Any] = {}
    total_pl = 0.0
    total_cost = 0.0
    for leg_name, opt_type, key_prefix, strike, buy_px, ltp_val, tok, sym in (
        ("CALL", "CE", "call", call_strike, call_buy, c_ltp, c_tok, c_sym),
        ("PUT", "PE", "put", put_strike, put_buy, p_ltp, p_tok, p_sym),
    ):
        fsm_leg = fsm.get(f"{key_prefix}_leg") if isinstance(fsm, dict) else {}
        fsm_status = str((fsm_leg or {}).get("status") or "ACTIVE").upper().strip()
        is_fsm_closed = fsm_status in ("HARVESTED_CLOSED", "TRAILING_STOP_CLOSED", "SALVAGED_CLOSED", "PROFIT_TARGET_CLOSED", "CLOSED")
        if is_fsm_closed and _f((fsm_leg or {}).get("exit_price")) > 0:
            val = value_leg(qty, buy_px, 0, None, [], _f(fsm_leg.get("exit_price")))
            leg_status = "SOLD"
        else:
            val = value_leg(qty, buy_px, qty, ltp_val, [], None)
            leg_status = "OPEN"
        val.update({
            "leg": leg_name,
            "strike": strike,
            "opt_type": opt_type,
            "symbol": sym or f"NIFTY{strike}{opt_type}",
            "order_id": str(row.get(f"{key_prefix}_order_id") or ""),
            "instrument_token": tok,
            "qty_source": "strategy_snapshot",
            "status": leg_status,
            "sold_source": "alpha_fsm" if is_fsm_closed else None,
        })
        legs_out[leg_name] = val
        total_pl += val["leg_pl"]
        total_cost += val["cost"]

    return {
        "track": track,
        "cycle_id": cycle,
        "expiry": expiry,
        "broker": str(row.get("broker") or snap.get("broker") or "paper").lower(),
        "entry_status": str(row.get("entry_status") or snap.get("entry_status") or "").upper(),
        "db_path": db_path,
        "timestamp_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        "legs": legs_out,
        "total_pl": round(total_pl, 2),
        "total_cost": round(total_cost, 2),
        "total_pl_pct": round(total_pl / total_cost * 100, 2) if total_cost else 0.0,
        "currency_note": "Pure strategy P&L ignoring any manual broker exits",
        "warnings": [],
    }


def _snapshot_path_for_track(track: str) -> str:
    fname = "current_week_buy.json" if track == "tuesday" else "current_thursday_buy.json"
    return os.path.join(SQLITE_DIR, fname)


def run_profit_exit(track: str, threshold_pct: Optional[float] = None, execute: bool = False,
                    broker_name: Optional[str] = None, cycle_id: Optional[str] = None,
                    now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or datetime.now(IST)
    if threshold_pct is None:
        threshold_pct = _regular_profit_threshold_pct()

    # 0. Exchange holiday: stop before any broker call for the day.
    if _market_holiday_flag() == "yes":
        logger.info("[CYCLE-PL][%s] Skipped: Redis is_market_holiday=yes", track)
        return {"action": "skipped_market_holiday", "track": track,
                "note": "Redis is_market_holiday=yes; no broker calls made"}

    db_path, row = find_latest_cycle(track, cycle_id, include_paper=True)
    entry_status = str(row.get("entry_status") or "").upper().strip()
    broker_name = (broker_name or row.get("broker") or "paper").lower().strip()
    snap = _load_active_snapshot(track, str(row["cycle_id"])) or {}
    snap_path = _snapshot_path_for_track(track)

    from common.storage import get_live_execution_state, is_live_leg_open, record_paper_target_exit

    live_exec = get_live_execution_state(snap, fallback=row)
    is_paper_cycle = (
        entry_status == "PAPER_ENTRY"
        or broker_name in ("paper", "simulation", "")
        or str(live_exec.get("entry_mode") or "").upper() == "PAPER"
    )
    has_manual_or_bot_override = any(
        str((live_exec.get(k) or {}).get("status") or "").upper() in ("MANUAL_CLOSED", "BOT_CLOSED")
        for k in ("call_leg", "put_leg")
    )

    view: Optional[BrokerView] = None
    open_orders: List[Dict[str, Any]] = []
    if is_paper_cycle:
        result = evaluate_strategy_pl(track, db_path, row, snapshot=snap, broker_view=None)
    elif has_manual_or_bot_override:
        view = BrokerView(broker_name)
        result = evaluate_strategy_pl(track, db_path, row, snapshot=snap, broker_view=view)
        open_live_opts = {
            opt for opt in ("CE", "PE")
            if is_live_leg_open(snap, opt, fallback=row)
        }
        tokens = {l["instrument_token"] for l in result["legs"].values() if l["instrument_token"] and l["opt_type"] in open_live_opts}
        symbols = {str(l["symbol"]).upper() for l in result["legs"].values() if l["symbol"] and l["opt_type"] in open_live_opts}
        if tokens or symbols:
            open_orders = open_cycle_orders(view, tokens, symbols)
    else:
        view = BrokerView(broker_name)
        result = evaluate_cycle(track, broker_name=broker_name, cycle_id=cycle_id, broker_view=view)
        tokens = {l["instrument_token"] for l in result["legs"].values() if l["instrument_token"]}
        symbols = {str(l["symbol"]).upper() for l in result["legs"].values() if l["symbol"]}
        open_orders = open_cycle_orders(view, tokens, symbols)

    # 2. Evaluate exit threshold (09:15-09:35 IST opening rule vs regular hours).
    plan = plan_profit_exit(result, threshold_pct, now=now)
    eff_threshold = plan.get("threshold_pct", threshold_pct)
    window_label = plan.get("window", "regular")
    open_legs_cnt = plan.get("open_legs", 0)
    evaluated_pct = plan.get("metric_pct", result["total_pl_pct"])

    out: Dict[str, Any] = {
        "cycle_id": result["cycle_id"],
        "track": track,
        "execution_mode": "PAPER" if is_paper_cycle else "LIVE",
        "window": window_label,
        "open_legs": open_legs_cnt,
        "threshold_pct": eff_threshold,
        "evaluated_pl_pct": evaluated_pct,
        "combined_pl_pct": result["total_pl_pct"],
        "plan": plan,
        "open_cycle_orders": open_orders,
        "mode": "execute" if (execute and not is_paper_cycle) else ("paper" if is_paper_cycle else "dry_run"),
    }
    logger.info(
        "[CYCLE-PL][%s] cycle=%s broker=%s mode=%s window=%s open_legs=%d eval_pl=%.2f%% combined_pl=%.2f%% threshold=%.2f%% action=%s reason=%s",
        track.upper(), result["cycle_id"], broker_name, out["execution_mode"], window_label, open_legs_cnt,
        evaluated_pct, result["total_pl_pct"], eff_threshold, plan["action"],
        plan.get("reason", "square_off"),
    )
    if plan["action"] != "square_off":
        return out  # below threshold: open orders are reported only, never touched

    trigger_rule = PROFIT_EXIT_REASON_OPENING if window_label.startswith("opening_") else PROFIT_EXIT_REASON
    if execute and snap and os.path.exists(snap_path):
        c_leg_res = (result.get("legs") or {}).get("CALL") or {}
        p_leg_res = (result.get("legs") or {}).get("PUT") or {}
        record_paper_target_exit(
            filepath=snap_path,
            target_hit=True,
            hit_ts=int(now.timestamp()),
            call_price=c_leg_res.get("ltp") or c_leg_res.get("prior_sold_price"),
            put_price=p_leg_res.get("ltp") or p_leg_res.get("prior_sold_price"),
            pnl_pts=round(float(result.get("total_pl") or 0.0) / max(1, int(c_leg_res.get("buy_qty") or 65)), 2),
            pnl_pct=evaluated_pct,
            pnl_inr=result.get("total_pl"),
            trigger_rule=trigger_rule,
            cycle_id=result["cycle_id"],
        )

    if is_paper_cycle:
        out["action"] = "paper_target_recorded"
        out["note"] = "PAPER_ENTRY cycle: pure strategy profit exit recorded; zero broker calls made."
        return out

    live_sequence = [
        step for step in plan["sequence"]
        if is_live_leg_open(snap, step["opt_type"], fallback=row)
    ]
    if not live_sequence:
        out["action"] = "skipped_all_legs_already_closed"
        out["note"] = "Strategy target hit & recorded in paper P&L; all live legs already MANUAL_CLOSED/BOT_CLOSED."
        return out

    if not execute:
        out["note"] = "dry-run: nothing sent. Re-run with --execute to cancel open orders and square off."
        if open_orders:
            out["would_cancel"] = [o["order_id"] for o in open_orders]
        return out
    if not _is_market_open_ist(now):
        logger.warning("[CYCLE-PL][%s] Refused execution outside market hours (%s IST).", track.upper(), now.strftime("%H:%M:%S"))
        out["action"] = "refused_market_closed"
        return out

    from common.unified_strategy_store import broker_execution_lock

    with broker_execution_lock(broker_name) as lock_acquired:
        if not lock_acquired:
            logger.warning("[CYCLE-PL][%s] Broker execution lock '%s' busy; skipping tick safely.", track.upper(), broker_name)
            out["action"] = "aborted_broker_lock_held"
            return out

        # 3. Threshold met: cancel open orders belonging to live OPEN legs and confirm before any SELL.
        if open_orders:
            logger.info("[CYCLE-PL][%s] Cancelling %d open cycle order(s) before square-off.", track.upper(), len(open_orders))
            cancel = _cancel_and_confirm(view, open_orders)
            out["cancel"] = cancel
            if not cancel["confirmed"]:
                logger.warning("[CYCLE-PL][%s] Open order cancellation not confirmed; aborting SELL.", track.upper())
                cancel_act = (
                    "SELL_SLM_CANCEL_FAILED"
                    if any(v == "unconfirmed" for v in cancel["final"].values())
                    else "IMMEDIATE_EXIT_BLOCKED"
                )
                _notify_profit_exit_failure(
                    broker=broker_name,
                    action=cancel_act,
                    track=track,
                    symbol=", ".join(sorted(symbols)) or result["cycle_id"],
                    quantity=sum(int(_f(o.get("quantity"))) for o in open_orders),
                    error_reason=f"Profit exit aborted before SELL: open order cancellation not confirmed ({cancel['final']})",
                    details=cancel,
                )
                out["action"] = "aborted_open_orders_not_cancelled"
                return out

        # 4. Sequential square-off: strictly for live OPEN legs!
        expiry_iso = _expiry_iso(result["expiry"])
        exit_reason = trigger_rule
        fills = []
        for step in live_sequence:
            if not is_live_leg_open(snap, step["opt_type"], fallback=row):
                logger.info("[CYCLE-PL][%s] Leg %s already closed in live_execution; skipping.", track.upper(), step["leg"])
                fills.append({"leg": step["leg"], "skipped": "already closed in live_execution"})
                continue
            qty_now = _fresh_open_qty(view, step["instrument_token"])
            if qty_now <= 0:
                logger.info("[CYCLE-PL][%s] Leg %s already flat at broker; skipping.", track.upper(), step["leg"])
                fills.append({"leg": step["leg"], "skipped": "not active at broker"})
                continue
            logger.info("[CYCLE-PL][%s] Submitting MKT SELL for %s (%s) qty=%d.", track.upper(), step["leg"], step["symbol"], qty_now)
            try:
                resp = _place_market_sell(view, step, qty_now)
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                logger.error("[CYCLE-PL][%s] MKT SELL raised exception for %s: %s", track.upper(), step["leg"], err_msg)
                fills.append({"leg": step["leg"], "error": err_msg})
                _notify_profit_exit_failure(
                    broker=broker_name,
                    action="SELL_MARKET",
                    track=track,
                    symbol=step["symbol"],
                    quantity=qty_now,
                    error_reason=err_msg,
                )
                break
            if not resp.get("success"):
                logger.error("[CYCLE-PL][%s] MKT SELL rejected for %s: %s", track.upper(), step["leg"], resp)
                fills.append({"leg": step["leg"], "error": "order rejected", "response": resp})
                _notify_profit_exit_failure(
                    broker=broker_name,
                    action="SELL_MARKET",
                    track=track,
                    symbol=step["symbol"],
                    quantity=qty_now,
                    error_reason=str(resp.get("error") or resp.get("message") or resp),
                    details=resp,
                )
                break
            fill = _wait_for_fill(view, resp.get("order_id"))
            fill.update({"leg": step["leg"], "order_id": resp.get("order_id"), "qty_requested": qty_now})
            fills.append(fill)
            if fill["state"] != "filled" or fill["filled_qty"] != qty_now:
                logger.warning("[CYCLE-PL][%s] MKT SELL for %s not confirmed filled: %s", track.upper(), step["leg"], fill)
                fill_act = (
                    "SELL_MARKET_TERMINAL_REJECTED"
                    if fill["state"] in ("rejected", "cancelled", "canceled", "expired")
                    else "SELL_MARKET"
                )
                fill_details = {"broker_status": fill["state"], **fill} if fill_act == "SELL_MARKET_TERMINAL_REJECTED" else fill
                _notify_profit_exit_failure(
                    broker=broker_name,
                    action=fill_act,
                    track=track,
                    symbol=step["symbol"],
                    quantity=qty_now,
                    error_reason=f"Profit exit SELL not filled: state={fill['state']}, filled={fill['filled_qty']}/{qty_now}",
                    details=fill_details,
                )
                break  # do not start the second leg until the first is confirmed
            logger.info("[CYCLE-PL][%s] Filled %s qty=%d @ %.2f (order_id=%s).", track.upper(), step["leg"], fill["filled_qty"], fill["avg_price"], resp.get("order_id"))

            # 5. Record the fill so the FSM stops issuing exits for this leg.
            from scripts.auto_record_manual_exit import auto_record_manual_exit

            try:
                fill["db_record"] = auto_record_manual_exit(
                    track=TRACK_AUTO_STRATEGY[track], broker=broker_name, strike=int(step["strike"]),
                    option_type=step["opt_type"], expiry_iso=expiry_iso, sell_price=fill["avg_price"],
                    sell_ts=int(now.timestamp()), sell_qty=fill["filled_qty"], dry_run=False,
                    exit_reason_override=exit_reason, status_override="PROFIT_TARGET_CLOSED",
                )
            except Exception as exc:  # the SELL already filled: report it, do not hide it
                logger.error("[CYCLE-PL][%s] Failed recording fill for %s: %s", track.upper(), step["leg"], exc)
                fill["db_record_error"] = f"{type(exc).__name__}: {exc}"
                break
        out["action"] = "square_off_executed"
        out["fills"] = fills
        return out


def _run_once(args) -> int:
    track = "tuesday" if args.tuesday else "thursday"
    as_json = not args.table
    try:
        result = evaluate_cycle(track, broker_name=args.broker, cycle_id=args.cycle_id)
    except InsufficientData as exc:
        logger.warning("[CYCLE-PL][%s] Insufficient data: %s", track.upper(), exc)
        if as_json:
            print(json.dumps({"status": "insufficient_data", "track": track, "message": str(exc)}, indent=2))
        else:
            print(f"INSUFFICIENT DATA ({track}): {exc}")
        return 2
    except Exception as exc:  # broker/network/config errors
        logger.error("[CYCLE-PL][%s] Error: %s: %s", track.upper(), type(exc).__name__, exc)
        if as_json:
            print(json.dumps({"status": "error", "track": track, "message": str(exc)}, indent=2))
        else:
            print(f"ERROR ({track}): {type(exc).__name__}: {exc}")
        return 1
    logger.info(
        "[CYCLE-PL][%s] Evaluated cycle=%s broker=%s total_pl=%.2f INR (%.2f%%)",
        track.upper(), result["cycle_id"], result["broker"], result["total_pl"], result["total_pl_pct"],
    )
    if as_json:
        print(json.dumps(result, indent=2, default=str))
    else:
        print(render(result))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only P&L monitor for one Tuesday or Thursday cycle.")
    grp = parser.add_mutually_exclusive_group(required=True)
    grp.add_argument("--tuesday", action="store_true", help="Monitor the Tuesday (TUE-BUY) cycle")
    grp.add_argument("--thursday", action="store_true", help="Monitor the Thursday (THU-BUY) cycle")
    parser.add_argument("--broker", default=None, help="Override broker (default: broker recorded in DB)")
    parser.add_argument("--cycle-id", default=None, help="Specific cycle_id (default: latest FILLED cycle)")
    parser.add_argument("--watch", type=int, default=0, metavar="SECONDS",
                        help="Repeat every N seconds until interrupted (e.g. 60)")
    parser.add_argument("--table", action="store_true", help="Print a human-readable table instead of JSON")
    parser.add_argument("--profit-exit", action="store_true",
                        help="Check the profit threshold (opening window or regular hours) and square off. Dry-run unless --execute.")
    parser.add_argument("--threshold", type=float, default=None,
                        help="Regular-hours combined P&L %% threshold (default: Redis/env PROFIT_TARGET_EXIT_PCT or 20)")
    parser.add_argument("--execute", action="store_true",
                        help="With --profit-exit: actually send MARKET SELL orders and record fills.")
    args = parser.parse_args(argv)

    if args.profit_exit:
        track = "tuesday" if args.tuesday else "thursday"
        try:
            res = run_profit_exit(track, threshold_pct=args.threshold, execute=args.execute,
                                  broker_name=args.broker, cycle_id=args.cycle_id)
        except InsufficientData as exc:
            logger.warning("[CYCLE-PL][%s] Insufficient data: %s", track.upper(), exc)
            print(json.dumps({"status": "insufficient_data", "track": track, "message": str(exc)}, indent=2))
            return 2
        except Exception as exc:
            logger.error("[CYCLE-PL][%s] Unhandled error: %s: %s", track.upper(), type(exc).__name__, exc)
            print(json.dumps({"status": "error", "track": track, "message": f"{type(exc).__name__}: {exc}"}, indent=2))
            return 1
        print(json.dumps(res, indent=2, default=str))
        # 3 = a square-off was attempted but a leg was not confirmed filled (needs review)
        failed = [f for f in res.get("fills", []) if "skipped" not in f and (f.get("state") != "filled" or "error" in f or "db_record_error" in f)]
        return 3 if failed or str(res.get("action", "")).startswith("aborted") else 0

    if args.watch <= 0:
        return _run_once(args)
    try:
        while True:
            _run_once(args)
            print("-" * 60, flush=True)
            time.sleep(args.watch)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
