#!/usr/bin/env python3
"""
Standalone one-shot NIFTY50 ITM paired BUY script for Upstox.

Intended for targeted one-off crontab schedules (e.g. ``1 4 4 12 *`` for
Dec 4 at 09:31 IST = 04:01 UTC).

Behavior:
  1. Verifies weekday market hours (09:15-15:30 IST) and NSE holiday state
     unless ``--force`` or ``--dry-run`` is supplied.
  2. Reads live NIFTY50 spot LTP via ``common.angelone_client.get_nifty_spot()``
     (Upstox WebSocket feed cache ``/tmp/upstox_live_quotes.json`` first,
     then AngelOne fallback), falling back to Upstox REST if still unavailable.
  3. Selects ITM strikes with +/- 100 range using ``common.expiry.strike_selector``
     (``mode="ITM", strike_step=100`` -> floors spot to 100 anchor, CALL =
     ``anchor - 100``, PUT = ``anchor + 100``) for the next weekly expiry.
  4. Resolves Upstox ``NSE_FO|...`` instrument keys and current option LTPs.
  5. Places paired MARKET BUY orders on Upstox (default: 1 lot = 65 qty per leg,
     ``tag="STANDALONE-BUY"``) via ``execute_paired_market_buy`` (same margin
     preflight, verification, and atomic rollback used by Tuesday/Thursday tracks)
     under ``broker_execution_lock("upstox")``, then exits immediately.

Note: Does not write to Tuesday/Thursday strategy DB snapshots or enable automated
exit managers (``ORDERS_LIVE_*``).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import sys
from typing import Any

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from config import NIFTY_LOT_SIZE, get_config_int, get_redis_client, logger

IST = timezone(timedelta(hours=5, minutes=30))
MARKET_OPEN_IST = (9, 15)
MARKET_CLOSE_IST = (15, 30)
DEFAULT_TAG = "STANDALONE-BUY"
UPSTOX_SPOT_KEY = "NSE_INDEX|Nifty 50"
ACTIVE_ORDER_STATUSES = ("complete", "completed", "filled", "open", "submitted", "trigger pending", "trigger_pending")


def _is_market_hours_ist(now: datetime) -> bool:
    hm = (now.hour, now.minute)
    return now.weekday() < 5 and MARKET_OPEN_IST <= hm <= MARKET_CLOSE_IST


def _holiday_reason(now: datetime) -> str | None:
    """Return reason string if today is a weekend/NSE holiday or flagged in Redis, else None."""
    from common.calendar_utils import check_nse_holiday

    if check_nse_holiday(now.date()):
        return f"NSE holiday or weekend ({now.date().isoformat()})"
    try:
        r = get_redis_client()
        val = r.get("is_market_holiday") if r else None
        if isinstance(val, bytes):
            val = val.decode("utf-8", "replace")
        if val is not None and str(val).strip().lower() == "yes":
            return "Redis is_market_holiday=yes"
    except Exception:
        pass
    return None


def _fetch_live_nifty_spot(upstox_token: str, explicit_spot: float | None = None) -> tuple[float, str]:
    """Return positive (nifty_spot_ltp, source) using websocket feed/AngelOne, then Upstox REST."""
    if explicit_spot is not None:
        if explicit_spot <= 0:
            raise RuntimeError(f"--spot must be positive (got {explicit_spot})")
        return float(explicit_spot), "cli_override"

    from common.angelone_client import get_nifty_spot

    try:
        spot_data = get_nifty_spot() or {}
    except Exception as exc:
        logger.warning("[STANDALONE-BUY] get_nifty_spot() raised %s; trying Upstox quote fallback", exc)
        spot_data = {}

    ltp = float(spot_data.get("ltp") or 0.0)
    if ltp > 0:
        return ltp, str(spot_data.get("source") or "get_nifty_spot")

    from common.broker_adapters import UpstoxAdapter

    rest_ltp = UpstoxAdapter().fetch_ltp(upstox_token, UPSTOX_SPOT_KEY, trading_symbol="Nifty 50", exchange="NSE")
    if rest_ltp is not None and float(rest_ltp) > 0:
        return float(rest_ltp), "upstox_rest"

    raise RuntimeError("Unable to fetch live NIFTY50 spot LTP from Upstox feed, AngelOne, or Upstox REST")


def _resolve_upstox_contracts_and_ltps(
    expiry_angelone: str,
    call_strike: int,
    put_strike: int,
    token: str,
) -> tuple[dict[str, Any], dict[str, Any], float, float]:
    """Resolve Upstox NSE_FO keys and current LTPs for the ITM CALL and PUT contracts."""
    from common.angelone_client import _get_upstox_option_quotes, get_nifty_option_chain
    from common.broker_adapters import MOCK_TOKEN
    from common.entry_order_manager import resolve_upstox_option_key

    call_key = ""
    put_key = ""
    call_ltp = 0.0
    put_ltp = 0.0

    # Single Upstox Option Chain call returns both keys and LTPs when available (skip in mock mode).
    if token != MOCK_TOKEN and os.getenv("TEST_MODE") != "true" and os.getenv("MOCK_BROKER") != "true":
        try:
            upstox_quotes = _get_upstox_option_quotes(expiry_angelone, call_strike, put_strike) or {}
        except Exception as exc:
            logger.warning("[STANDALONE-BUY] Upstox option chain lookup failed (%s); falling back", exc)
            upstox_quotes = {}
        call_q = upstox_quotes.get("call") or {}
        put_q = upstox_quotes.get("put") or {}
        call_key = str(call_q.get("instrument_key") or "")
        put_key = str(put_q.get("instrument_key") or "")
        call_ltp = float(call_q.get("ltp") or 0.0)
        put_ltp = float(put_q.get("ltp") or 0.0)

    if not call_key:
        call_key = resolve_upstox_option_key(expiry_angelone, call_strike, "CE", token=token)
    if not put_key:
        put_key = resolve_upstox_option_key(expiry_angelone, put_strike, "PE", token=token)

    if call_ltp <= 0.0 or put_ltp <= 0.0:
        chain = get_nifty_option_chain(expiry_angelone, call_strike, put_strike) or {}
        if call_ltp <= 0.0:
            call_ltp = float((chain.get("call") or {}).get("ltp") or 0.0)
        if put_ltp <= 0.0:
            put_ltp = float((chain.get("put") or {}).get("ltp") or 0.0)

    if not call_key or not put_key:
        raise RuntimeError(
            f"Failed to resolve Upstox option instrument keys for expiry={expiry_angelone} "
            f"(call={call_strike}CE -> {call_key!r}, put={put_strike}PE -> {put_key!r})"
        )
    if call_ltp <= 0.0 or put_ltp <= 0.0:
        raise RuntimeError(
            f"Invalid option LTPs for expiry={expiry_angelone} "
            f"(call {call_strike}CE={call_ltp}, put {put_strike}PE={put_ltp})"
        )

    call_contract = {
        "instrument_token": call_key,
        "strike": call_strike,
        "option_type": "CE",
        "trading_symbol": f"NIFTY{expiry_angelone}{call_strike}CE",
    }
    put_contract = {
        "instrument_token": put_key,
        "strike": put_strike,
        "option_type": "PE",
        "trading_symbol": f"NIFTY{expiry_angelone}{put_strike}PE",
    }
    return call_contract, put_contract, call_ltp, put_ltp


def _has_existing_standalone_buy(token: str, tag: str) -> str | None:
    """Return description if Upstox today's order book already has an active/filled BUY with ``tag``."""
    from common.broker_adapters import MOCK_TOKEN
    from common.entry_order_manager import fetch_normalized_orders

    if token == MOCK_TOKEN:
        return None
    orders = fetch_normalized_orders("upstox", token)
    for order in orders:
        raw = order.get("raw") or {}
        o_tag = str(raw.get("tag") or order.get("tag") or "").upper()
        o_txn = str(order.get("transaction_type") or "").upper()
        o_status = str(order.get("status") or "").lower()
        if o_txn == "BUY" and o_tag == tag.upper() and o_status in ACTIVE_ORDER_STATUSES:
            oid = order.get("order_id")
            return f"Upstox order book already has BUY {oid} with tag={tag} (status={o_status!r})"
    return None


def run_standalone_buy(
    *,
    lots: int = 1,
    step: int = 100,
    tag: str = DEFAULT_TAG,
    dry_run: bool = False,
    force: bool = False,
    explicit_spot: float | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Resolve ITM +/- step contracts from live NIFTY spot and place paired Upstox BUY orders."""
    from common.entry_order_manager import execute_paired_market_buy, get_broker_token, preflight_entry
    from common.expiry import format_expiry_angelone, get_next_weekly_expiry, strike_selector
    from common.unified_strategy_store import broker_execution_lock

    now = now or datetime.now(IST)
    if lots <= 0:
        raise ValueError(f"--lots must be positive (got {lots})")
    if step <= 0:
        raise ValueError(f"--step must be positive (got {step})")

    if not dry_run and not force:
        holiday = _holiday_reason(now)
        if holiday:
            logger.info("[STANDALONE-BUY] Skipped: %s", holiday)
            return {"status": "skipped_holiday", "reason": holiday, "timestamp_ist": now.isoformat()}
        if not _is_market_hours_ist(now):
            reason = f"Outside market hours ({now.strftime('%Y-%m-%d %H:%M:%S IST')})"
            logger.info("[STANDALONE-BUY] Skipped: %s", reason)
            return {"status": "skipped_market_closed", "reason": reason, "timestamp_ist": now.isoformat()}

    token = get_broker_token("upstox")
    lot_size = get_config_int("NIFTY_LOT_SIZE", NIFTY_LOT_SIZE)
    quantity = lots * lot_size

    spot_ltp, spot_source = _fetch_live_nifty_spot(token, explicit_spot=explicit_spot)
    expiry_date = get_next_weekly_expiry(now.date())
    expiry_angelone = format_expiry_angelone(expiry_date)
    put_strike, call_strike = strike_selector(spot_ltp, mode="ITM", strike_step=step)

    call_contract, put_contract, call_ltp, put_ltp = _resolve_upstox_contracts_and_ltps(
        expiry_angelone=expiry_angelone,
        call_strike=call_strike,
        put_strike=put_strike,
        token=token,
    )

    logger.info(
        "[STANDALONE-BUY] spot=%.2f (%s) expiry=%s strikes=(CE %d @ %.2f, PE %d @ %.2f) qty=%d lots=%d mode=%s",
        spot_ltp, spot_source, expiry_date.isoformat(),
        call_strike, call_ltp, put_strike, put_ltp,
        quantity, lots, "dry_run" if dry_run else "execute",
    )

    summary: dict[str, Any] = {
        "broker": "upstox",
        "mode": "dry_run" if dry_run else "execute",
        "timestamp_ist": now.strftime("%Y-%m-%d %H:%M:%S IST"),
        "spot_ltp": spot_ltp,
        "spot_source": spot_source,
        "expiry": expiry_date.isoformat(),
        "expiry_angelone": expiry_angelone,
        "strike_step": step,
        "quantity": quantity,
        "lots": lots,
        "tag": tag,
        "call_contract": call_contract,
        "put_contract": put_contract,
        "call_ltp": call_ltp,
        "put_ltp": put_ltp,
    }

    if dry_run:
        passed, reason, metrics = preflight_entry(
            broker="upstox",
            token=token,
            call_contract=call_contract,
            put_contract=put_contract,
            quantity=quantity,
            call_ltp=call_ltp,
            put_ltp=put_ltp,
        )
        summary.update({
            "status": "dry_run_ready" if passed else "dry_run_preflight_failed",
            "success": bool(passed),
            "reason": reason,
            "metrics": metrics,
        })
        return summary

    dup_reason = _has_existing_standalone_buy(token, tag)
    if dup_reason:
        logger.warning("[STANDALONE-BUY] Aborting duplicate order: %s", dup_reason)
        summary.update({"status": "skipped_duplicate", "success": True, "reason": dup_reason})
        return summary

    with broker_execution_lock("upstox") as lock_acquired:
        if not lock_acquired:
            reason = "Could not acquire broker_execution_lock('upstox'); skipping safely"
            logger.error("[STANDALONE-BUY] %s", reason)
            summary.update({"status": "aborted_broker_lock_held", "success": False, "error": reason})
            return summary

        buy_res = execute_paired_market_buy(
            broker="upstox",
            call_contract=call_contract,
            put_contract=put_contract,
            quantity=quantity,
            call_ltp=call_ltp,
            put_ltp=put_ltp,
            tag=tag,
            token=token,
            snapshot_baseline=True,
        )

    summary["order_result"] = buy_res
    summary["status"] = buy_res.get("status", "UNKNOWN")
    summary["success"] = bool(buy_res.get("success"))
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Standalone one-shot NIFTY50 ITM (+/- 100) Upstox BUY order script.",
    )
    parser.add_argument("--lots", type=int, default=1, help="Lots per leg (default: 1 = 65 qty)")
    parser.add_argument("--step", type=int, default=100, help="Strike step for ITM selection (default: 100)")
    parser.add_argument("--tag", default=DEFAULT_TAG, help=f"Upstox order tag (default: {DEFAULT_TAG})")
    parser.add_argument("--spot", type=float, default=None, help="Explicit NIFTY50 spot override (for dry-run/testing)")
    parser.add_argument("--dry-run", action="store_true", help="Resolve spot/strikes/margin only without placing orders")
    parser.add_argument("--force", action="store_true", help="Bypass market hours and holiday checks")
    args = parser.parse_args(argv)

    try:
        res = run_standalone_buy(
            lots=args.lots,
            step=args.step,
            tag=args.tag,
            dry_run=args.dry_run,
            force=args.force,
            explicit_spot=args.spot,
        )
    except Exception as exc:
        logger.error("[STANDALONE-BUY] Failed: %s: %s", type(exc).__name__, exc)
        print(json.dumps({"status": "error", "success": False, "error": f"{type(exc).__name__}: {exc}"}, indent=2))
        return 1

    print(json.dumps(res, indent=2, default=str))
    status = str(res.get("status", ""))
    if status.startswith("skipped_"):
        return 0
    return 0 if res.get("success") else 1


if __name__ == "__main__":
    sys.exit(main())
