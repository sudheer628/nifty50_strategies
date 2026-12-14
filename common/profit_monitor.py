"""
Peak-Profit Monitoring and Alerting Engine for NIFTY Weekly Option Strangle.

Monitors combined strangle profit across 15/30-minute collector runs after Tuesday
entry order locking. Triggers real-time Discord notifications when new profit peaks
are achieved, filtered by a minimum 20% profit threshold and anti-spam hysteresis.

Includes an explicit on_new_peak(event) execution seam for future live broker
order integration (Angel One / Upstox).
"""

import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, Tuple, Optional
import pytz
import requests

from config import (
    NIFTY_LOT_SIZE,
    PEAK_ALERT_MIN_PROFIT_PCT,
    PROFIT_TARGET_EXIT_PCT,
    PEAK_ALERT_HYSTERESIS_PCT,
    PEAK_ALERT_HYSTERESIS_PTS,
    PEAK_ALERT_ENABLED,
    DISCORD_URL,
    DISCORD_EXIT_3DAY,
    DISCORD_EXIT_5DAY,
    SQLITE_DIR,
    get_config_float,
)
from common.storage import update_active_peak_state, update_snapshot_for_profit_target_exit

logger = logging.getLogger("nifty50_strategies.profit_monitor")
tz_ist = pytz.timezone("Asia/Kolkata")


def _get_peak_dedup_db_path() -> str:
    """Return persistent SQLite database path for peak alert deduplication."""
    custom_path = os.getenv("PEAK_DEDUP_DB_PATH")
    if custom_path:
        return custom_path
    db_dir = SQLITE_DIR or os.getenv("SQLITE_DIR", "/home/ubuntu/sqlite/strategies/")
    os.makedirs(db_dir, exist_ok=True)
    return os.path.join(db_dir, "dispatched_peak_alerts.db")


def has_peak_alert_dispatched(cycle_id: str, track: str) -> bool:
    """Check if a peak profit alert has already been dispatched for this cycle and track in SQLite."""
    if not cycle_id:
        return False
    try:
        db_path = _get_peak_dedup_db_path()
        conn = sqlite3.connect(db_path, timeout=10.0)
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dispatched_peak_alerts (
                    cycle_id TEXT NOT NULL,
                    track TEXT NOT NULL,
                    dispatched_ts INTEGER NOT NULL,
                    pnl_pct REAL,
                    pnl_pts REAL,
                    PRIMARY KEY (cycle_id, track)
                )
                """
            )
            cur = conn.execute(
                "SELECT 1 FROM dispatched_peak_alerts WHERE cycle_id = ? AND track = ?",
                (cycle_id, track),
            )
            return cur.fetchone() is not None
        finally:
            conn.close()
    except Exception as e:
        logger.error("Error checking SQLite peak alert deduplication: %s", e)
        # Fail-closed: assume already dispatched to avoid duplicate alert storms on DB errors
        return True


def claim_peak_alert_dispatch(cycle_id: str, track: str, ts: int, pnl_pct: float, pnl_pts: float) -> bool:
    """
    Atomically claim the peak alert dispatch in SQLite using INSERT.
    Returns True if successfully claimed (first caller).
    Returns False if already claimed or on database error (fail-closed).
    """
    if not cycle_id:
        return False
    try:
        db_path = _get_peak_dedup_db_path()
        conn = sqlite3.connect(db_path, timeout=10.0)
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dispatched_peak_alerts (
                    cycle_id TEXT NOT NULL,
                    track TEXT NOT NULL,
                    dispatched_ts INTEGER NOT NULL,
                    pnl_pct REAL,
                    pnl_pts REAL,
                    PRIMARY KEY (cycle_id, track)
                )
                """
            )
            conn.execute(
                """
                INSERT INTO dispatched_peak_alerts (cycle_id, track, dispatched_ts, pnl_pct, pnl_pts)
                VALUES (?, ?, ?, ?, ?)
                """,
                (cycle_id, track, ts, pnl_pct, pnl_pts),
            )
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            # Already dispatched / claimed
            return False
        finally:
            conn.close()
    except Exception as e:
        logger.error("Error in atomic claim for SQLite peak alert deduplication: %s", e)
        # Fail-closed
        return False


def release_peak_alert_claim(cycle_id: str, track: str) -> None:
    """Release atomic peak alert claim if Discord delivery fails."""
    if not cycle_id:
        return
    try:
        db_path = _get_peak_dedup_db_path()
        conn = sqlite3.connect(db_path, timeout=10.0)
        try:
            conn.execute(
                "DELETE FROM dispatched_peak_alerts WHERE cycle_id = ? AND track = ?",
                (cycle_id, track),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        logger.warning("Error releasing SQLite peak alert claim: %s", e)


def record_peak_alert_dispatched(cycle_id: str, track: str, ts: int, pnl_pct: float, pnl_pts: float) -> bool:
    """Record that a peak profit alert has been dispatched for this cycle and track in SQLite."""
    if not cycle_id:
        return False
    try:
        db_path = _get_peak_dedup_db_path()
        conn = sqlite3.connect(db_path, timeout=10.0)
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dispatched_peak_alerts (
                    cycle_id TEXT NOT NULL,
                    track TEXT NOT NULL,
                    dispatched_ts INTEGER NOT NULL,
                    pnl_pct REAL,
                    pnl_pts REAL,
                    PRIMARY KEY (cycle_id, track)
                )
                """
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO dispatched_peak_alerts (cycle_id, track, dispatched_ts, pnl_pct, pnl_pts)
                VALUES (?, ?, ?, ?, ?)
                """,
                (cycle_id, track, ts, pnl_pct, pnl_pts),
            )
            conn.commit()
            return True
        finally:
            conn.close()
    except Exception as e:
        logger.warning("Error recording SQLite peak alert deduplication: %s", e)
        return False


def _get_ist_date_str(ts: Optional[int] = None) -> str:
    """Return YYYY-MM-DD formatted date in IST."""
    if ts:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(tz_ist)
    else:
        dt = datetime.now(tz_ist)
    return dt.strftime("%Y-%m-%d")


def calculate_strangle_pnl(
    call_buy: float,
    call_ltp: float,
    put_buy: float,
    put_ltp: float,
    lot_size: int = NIFTY_LOT_SIZE,
) -> Dict[str, float]:
    """
    Calculate combined and leg-level strangle P&L metrics.

    Returns dict with:
        call_pnl_pts, put_pnl_pts, combined_pnl_pts,
        combined_pnl_pct, combined_pnl_inr
    """
    call_pnl_pts = round(call_ltp - call_buy, 2)
    put_pnl_pts = round(put_ltp - put_buy, 2)
    combined_pnl_pts = round(call_pnl_pts + put_pnl_pts, 2)

    total_cost = call_buy + put_buy
    if total_cost > 0:
        combined_pnl_pct = round((combined_pnl_pts / total_cost) * 100.0, 2)
    else:
        combined_pnl_pct = 0.0

    combined_pnl_inr = round(combined_pnl_pts * lot_size, 2)

    return {
        "call_pnl_pts": call_pnl_pts,
        "put_pnl_pts": put_pnl_pts,
        "combined_pnl_pts": combined_pnl_pts,
        "combined_pnl_pct": combined_pnl_pct,
        "combined_pnl_inr": combined_pnl_inr,
    }


def calculate_effective_strangle_pnl(
    snapshot: Optional[Dict[str, Any]],
    call_buy: Optional[float],
    call_ltp: float,
    put_buy: Optional[float],
    put_ltp: float,
    lot_size: int = NIFTY_LOT_SIZE,
) -> Dict[str, Any]:
    """
    Calculate strangle P&L honoring realized exit_price for any closed Alpha FSM leg.

    For closed legs (exit_price recorded or CLOSED in status/state), uses exit_price
    instead of live option LTP so portfolio P&L reflects locked-in leg returns.
    """
    alpha_fsm = (snapshot or {}).get("alpha_fsm") or {}
    call_leg_data = alpha_fsm.get("call_leg") or {}
    put_leg_data = alpha_fsm.get("put_leg") or {}

    call_raw_status = f"{call_leg_data.get('status', '')} {call_leg_data.get('state', '')}".upper()
    put_raw_status = f"{put_leg_data.get('status', '')} {put_leg_data.get('state', '')}".upper()

    call_is_closed = bool(call_leg_data.get("exit_price") is not None or "CLOSED" in call_raw_status)
    put_is_closed = bool(put_leg_data.get("exit_price") is not None or "CLOSED" in put_raw_status)
    call_is_active = (call_leg_data.get("status") == "ACTIVE") and (call_leg_data.get("exit_price") is None) and (not call_is_closed)
    put_is_active = (put_leg_data.get("status") == "ACTIVE") and (put_leg_data.get("exit_price") is None) and (not put_is_closed)

    effective_call_ltp = (
        float(call_leg_data["exit_price"])
        if call_is_closed and call_leg_data.get("exit_price") is not None
        else call_ltp
    )
    effective_put_ltp = (
        float(put_leg_data["exit_price"])
        if put_is_closed and put_leg_data.get("exit_price") is not None
        else put_ltp
    )

    eff_call_buy = float(call_buy) if call_buy is not None else float(effective_call_ltp)
    eff_put_buy = float(put_buy) if put_buy is not None else float(effective_put_ltp)
    pnl = calculate_strangle_pnl(eff_call_buy, effective_call_ltp, eff_put_buy, effective_put_ltp, lot_size=lot_size)
    return {
        **pnl,
        "call_is_closed": call_is_closed,
        "put_is_closed": put_is_closed,
        "call_is_active": call_is_active,
        "put_is_active": put_is_active,
        "both_legs_active": call_is_active and put_is_active,
        "effective_call_ltp": effective_call_ltp,
        "effective_put_ltp": effective_put_ltp,
    }


def evaluate_peak_profit(
    snapshot: Dict[str, Any],
    nifty_ltp: float,
    call_strike: int,
    call_ltp: float,
    call_buy: Optional[float],
    put_strike: int,
    put_ltp: float,
    put_buy: Optional[float],
    is_first_tick: bool = False,
    dry_run: bool = False,
    current_ts: Optional[int] = None,
    fsm_state: Optional[str] = None,
    fsm_total_gainloss: Optional[float] = None,
    snapshot_filepath: Optional[str] = None,
    track_label: str = "5-Day Tuesday Strategy",
    track: Optional[str] = None,
    redis_client: Optional[Any] = None,
    active_strategies_filepath: Optional[str] = None,
    defer_opening_window: bool = False,
) -> Tuple[Dict[str, Any], bool, str]:
    """
    Evaluate current strangle profit against the cycle's high-water mark.

    Rules:
    1. Tracking only starts once Tuesday buy prices are locked (call_buy and put_buy not None).
    2. Closed cycles are skipped.
    3. First tick establishes baseline; zero alerts sent.
    4. Profit must reach >= PEAK_ALERT_MIN_PROFIT_PCT (default 20.0%) to qualify for Discord alert.
    5. Anti-spam hysteresis: Subsequent peak alerts require at least +PEAK_ALERT_HYSTERESIS_PCT (+5%)
       or +PEAK_ALERT_HYSTERESIS_PTS (+10 pts) expansion over previous notified peak.
    6. Rollback on dispatch failure: If Discord delivery fails, last_notified_* is rolled back
       so the peak can be retried on the subsequent tick.

    Returns:
        (peak_state, alert_triggered, reason_message)
    """
    if current_ts is None:
        current_ts = int(datetime.now(timezone.utc).timestamp())

    today_ist = _get_ist_date_str(current_ts)

    peak_state = snapshot.get("peak_profit") or {}
    cycle_id = snapshot.get("cycle_id")
    track_slug = track or ("thursday" if ("3" in str(track_label).lower() or "thu" in str(track_label).lower()) else "weekly")
    if not cycle_id:
        ws = snapshot.get("week_start_date") or today_ist.replace("-", "")
        cycle_id = f"CYCLE-{'THU' if track_slug == 'thursday' else 'TUE'}-{ws}"

    # Self-healing migration: Seed SQLite from JSON snapshot immediately before any early returns.
    # Even if cycle is closed or profit pulled back, ensure existing dispatched alert is seeded!
    last_notified_pts = peak_state.get("last_notified_pts")
    last_notified_pct = peak_state.get("last_notified_pct")
    json_already_dispatched = (
        last_notified_pts is not None
        or bool(peak_state.get("alert_dispatched"))
    )
    if json_already_dispatched and not dry_run and not has_peak_alert_dispatched(cycle_id, track_slug):
        record_peak_alert_dispatched(
            cycle_id=cycle_id,
            track=track_slug,
            ts=peak_state.get("last_notified_timestamp") or current_ts,
            pnl_pct=peak_state.get("last_notified_pct") or 0.0,
            pnl_pts=peak_state.get("last_notified_pts") or 0.0,
        )

    if snapshot.get("status") == "closed":
        return peak_state, False, "Cycle is closed; peak profit evaluation skipped"

    if call_buy is None or put_buy is None:
        return peak_state, False, "Buy prices not locked yet"

    eff = calculate_effective_strangle_pnl(
        snapshot=snapshot,
        call_buy=call_buy,
        call_ltp=call_ltp,
        put_buy=put_buy,
        put_ltp=put_ltp,
    )
    call_is_closed = eff["call_is_closed"]
    put_is_closed = eff["put_is_closed"]
    call_is_active = eff["call_is_active"]
    put_is_active = eff["put_is_active"]
    both_legs_active = eff["both_legs_active"]
    effective_call_ltp = eff["effective_call_ltp"]
    effective_put_ltp = eff["effective_put_ltp"]
    pnl = eff
    combined_pnl_pts = eff["combined_pnl_pts"]
    combined_pnl_pct = eff["combined_pnl_pct"]
    combined_pnl_inr = eff["combined_pnl_inr"]

    peak_state = snapshot.get("peak_profit")
    cycle_id = snapshot.get("cycle_id")
    track_slug = track or ("thursday" if ("3" in str(track_label).lower() or "thu" in str(track_label).lower()) else "weekly")
    if not cycle_id:
        ws = snapshot.get("week_start_date") or today_ist.replace("-", "")
        cycle_id = f"CYCLE-{'THU' if track_slug == 'thursday' else 'TUE'}-{ws}"

    def _persist_peak(state_to_save: dict) -> None:
        update_active_peak_state(state_to_save, filepath=snapshot_filepath)

    already_dispatched = has_peak_alert_dispatched(cycle_id, track_slug)

    # Baseline initialization on first run or when peak_profit not yet recorded
    if not peak_state:
        peak_state = {
            "cycle_id": cycle_id,
            "peak_pnl_pts": combined_pnl_pts,
            "peak_pnl_pct": combined_pnl_pct,
            "peak_pnl_inr": combined_pnl_inr,
            "peak_timestamp": current_ts,
            "last_notified_pts": combined_pnl_pts if already_dispatched else None,
            "last_notified_pct": combined_pnl_pct if already_dispatched else None,
            "last_notified_timestamp": current_ts if already_dispatched else None,
            "alerts_sent_today": 1 if already_dispatched else 0,
            "last_alert_date": today_ist,
            "alert_dispatched": already_dispatched,
        }
        _persist_peak(peak_state)
        if already_dispatched:
            return peak_state, False, f"Peak profit alert already dispatched for cycle '{cycle_id}'. Suppressed on baseline init."
        return peak_state, False, "Baseline established at cycle order lock"

    if "cycle_id" not in peak_state or not peak_state.get("cycle_id"):
        peak_state["cycle_id"] = cycle_id

    # Reset daily alert counter if day rolled over in IST
    if peak_state.get("last_alert_date") != today_ist:
        peak_state["alerts_sent_today"] = 0
        peak_state["last_alert_date"] = today_ist
        _persist_peak(peak_state)

    # Single-alert policy: only one peak profit alert (>=20%) is sent per cycle.
    # Check BOTH in-memory/JSON snapshot AND persistent SQLite deduplication database.
    # Self-healing migration: Seed SQLite from JSON snapshot immediately BEFORE any early returns
    # so that cycles where profit pulls back from peak (e.g. 248 pts < 257 peak) are seeded reliably!
    last_notified_pts = peak_state.get("last_notified_pts")
    last_notified_pct = peak_state.get("last_notified_pct")
    json_already_dispatched = (
        last_notified_pts is not None
        or bool(peak_state.get("alert_dispatched"))
    )
    db_already_dispatched = has_peak_alert_dispatched(cycle_id, track_slug)

    if json_already_dispatched and not db_already_dispatched and not dry_run:
        record_peak_alert_dispatched(
            cycle_id=cycle_id,
            track=track_slug,
            ts=peak_state.get("last_notified_timestamp") or current_ts,
            pnl_pct=peak_state.get("last_notified_pct") or combined_pnl_pct,
            pnl_pts=peak_state.get("last_notified_pts") or combined_pnl_pts,
        )
        db_already_dispatched = True

    if json_already_dispatched or db_already_dispatched:
        previous_peak_pts = peak_state.get("peak_pnl_pts", -999999.0)
        if combined_pnl_pts > previous_peak_pts:
            peak_state["peak_pnl_pts"] = combined_pnl_pts
            peak_state["peak_pnl_pct"] = combined_pnl_pct
            peak_state["peak_pnl_inr"] = combined_pnl_inr
            peak_state["peak_timestamp"] = current_ts
        peak_state["alert_dispatched"] = True
        peak_state["cycle_id"] = cycle_id
        _persist_peak(peak_state)
        return (
            peak_state,
            False,
            f"Peak profit alert already dispatched for cycle '{cycle_id}' (+{last_notified_pct or 0.0:.1f}% / +{last_notified_pts or 0.0:.1f} pts). Single-alert policy suppresses expansion alerts.",
        )

    if is_first_tick:
        # First tick of cycle lock establishes initial baseline
        peak_state["peak_pnl_pts"] = combined_pnl_pts
        peak_state["peak_pnl_pct"] = combined_pnl_pct
        peak_state["peak_pnl_inr"] = combined_pnl_inr
        peak_state["peak_timestamp"] = current_ts
        _persist_peak(peak_state)
        return peak_state, False, "Baseline updated at initial cycle tick"

    # Check if a new profit peak has been reached or an unnotified qualifying peak is being retried
    previous_peak_pts = peak_state.get("peak_pnl_pts", -999999.0)
    last_notified_pts = peak_state.get("last_notified_pts")
    last_notified_pct = peak_state.get("last_notified_pct")

    is_higher_peak = combined_pnl_pts > previous_peak_pts
    is_unnotified_peak = (last_notified_pts is None) or (combined_pnl_pts > last_notified_pts)
    moneyness = str(snapshot.get("moneyness") or ("ITM" if put_strike > call_strike else "OTM")).upper()
    total_extrinsic = float(snapshot.get("total_extrinsic") or 0.0)
    extrinsic_pnl_pct = round((combined_pnl_pts / total_extrinsic) * 100.0, 2) if total_extrinsic > 0 else 0.0
    profit_target_pct = get_config_float("PROFIT_TARGET_EXIT_PCT", PROFIT_TARGET_EXIT_PCT)
    # Option-A: Strict Total Premium basis (no extrinsic shortcut qualifying early)
    profit_meets_min = combined_pnl_pct >= profit_target_pct

    is_retry_at_peak = (
        combined_pnl_pts >= previous_peak_pts
        and is_unnotified_peak
        and profit_meets_min
    )

    if is_higher_peak:
        peak_state["peak_pnl_pts"] = combined_pnl_pts
        peak_state["peak_pnl_pct"] = combined_pnl_pct
        peak_state["peak_pnl_inr"] = combined_pnl_inr
        peak_state["peak_timestamp"] = current_ts
        if total_extrinsic > 0:
            peak_state["peak_extrinsic_pnl_pct"] = extrinsic_pnl_pct

    # Determine alert eligibility
    if not is_higher_peak and not is_retry_at_peak:
        return peak_state, False, f"Current profit ({combined_pnl_pts:.2f} pts) did not exceed peak ({previous_peak_pts:.2f} pts)"

    # Feature flag check
    if not PEAK_ALERT_ENABLED:
        _persist_peak(peak_state)
        return peak_state, False, "Peak profit alert disabled in configuration"

    # Validation: Profit must be >= 20.0% (total premium basis, or extrinsic risk basis for ITM)
    if not profit_meets_min:
        _persist_peak(peak_state)
        ext_note = f" (Extrinsic: +{extrinsic_pnl_pct:.1f}%)" if moneyness == "ITM" and total_extrinsic > 0 else ""
        return (
            peak_state,
            False,
            f"New peak (+{combined_pnl_pct:.1f}%{ext_note} / +{combined_pnl_pts:.1f} pts) is below minimum {profit_target_pct:.1f}% threshold",
        )

    # Opening volatility window deferral (09:15 through OPENING_WINDOW_END_IST, default 09:35 IST): cycle_pl_monitor owns exits
    if defer_opening_window:
        from common.calendar_utils import is_opening_volatility_window_ist
        tick_dt = datetime.fromtimestamp(current_ts, tz=timezone.utc)
        if is_opening_volatility_window_ist(tick_dt):
            _persist_peak(peak_state)
            return (
                peak_state,
                False,
                f"Profit exit deferred during opening volatility window 09:15-09:35 IST (+{combined_pnl_pct:.1f}% / +{combined_pnl_pts:.1f} pts); cycle_pl_monitor owns exits",
            )

    # 20% Profit Target Exit Rule:
    # Requires BOTH legs to be currently ACTIVE.
    # If one or both legs have already exited via Alpha FSM or manual square-off,
    # the 20% profit exit cannot be applied; only Alpha FSM manages the remaining open leg.
    if not both_legs_active:
        _persist_peak(peak_state)
        return (
            peak_state,
            False,
            f"Profit target exit skipped (+{combined_pnl_pct:.1f}% / +{combined_pnl_pts:.1f} pts): one or both legs already exited (Call active={call_is_active}, Put active={put_is_active}). Only Alpha FSM manages remaining leg.",
        )

    alerts_today = peak_state.get("alerts_sent_today", 0)

    # Atomic claim in SQLite to eliminate concurrency race condition between parallel runs
    if not dry_run:
        claimed = claim_peak_alert_dispatch(cycle_id, track_slug, current_ts, combined_pnl_pct, combined_pnl_pts)
        if not claimed:
            peak_state["alert_dispatched"] = True
            peak_state["cycle_id"] = cycle_id
            _persist_peak(peak_state)
            return (
                peak_state,
                False,
                f"Peak profit alert already claimed or dispatched for cycle '{cycle_id}'. Atomic claim prevented duplicate dispatch.",
            )

    # All criteria satisfied: Qualifies for alert!
    prev_notified_pts = peak_state.get("last_notified_pts")
    prev_notified_pct = peak_state.get("last_notified_pct")
    prev_notified_ts = peak_state.get("last_notified_timestamp")
    prev_alerts_today = peak_state.get("alerts_sent_today", 0)

    peak_state["last_notified_pts"] = combined_pnl_pts
    peak_state["last_notified_pct"] = combined_pnl_pct
    peak_state["last_notified_timestamp"] = current_ts
    peak_state["alerts_sent_today"] = alerts_today + 1
    peak_state["last_alert_date"] = today_ist
    peak_state["cycle_id"] = cycle_id

    _persist_peak(peak_state)

    event = {
        "cycle_id": cycle_id,
        "week_start_date": snapshot.get("week_start_date", ""),
        "expiry_date": snapshot.get("expiry_date", ""),
        "timestamp": current_ts,
        "nifty_ltp": nifty_ltp,
        "call_strike": call_strike,
        "call_buy": call_buy,
        "call_ltp": effective_call_ltp,
        "call_pnl_pts": pnl["call_pnl_pts"],
        "call_is_closed": call_is_closed,
        "call_is_active": call_is_active,
        "put_strike": put_strike,
        "put_buy": put_buy,
        "put_ltp": effective_put_ltp,
        "put_pnl_pts": pnl["put_pnl_pts"],
        "put_is_closed": put_is_closed,
        "put_is_active": put_is_active,
        "both_legs_active": both_legs_active,
        "snapshot_filepath": snapshot_filepath,
        "redis_client": redis_client,
        "active_strategies_filepath": active_strategies_filepath,
        "combined_pnl_pts": combined_pnl_pts,
        "combined_pnl_pct": combined_pnl_pct,
        "combined_pnl_inr": combined_pnl_inr,
        "moneyness": moneyness,
        "extrinsic_pnl_pct": extrinsic_pnl_pct if total_extrinsic > 0 else None,
        "lot_size": NIFTY_LOT_SIZE,
        "alerts_sent_today": peak_state["alerts_sent_today"],
        "fsm_state": fsm_state,
        "fsm_total_gainloss": fsm_total_gainloss,
        "dry_run": dry_run,
        "track_label": track_label,
        "track": track_slug,
    }

    dispatch_ok = on_new_peak(event)

    if not dispatch_ok and not dry_run:
        # Release atomic claim so this peak or next higher peak can be retried on next tick
        release_peak_alert_claim(cycle_id, track_slug)
        peak_state["last_notified_pts"] = prev_notified_pts
        peak_state["last_notified_pct"] = prev_notified_pct
        peak_state["last_notified_timestamp"] = prev_notified_ts
        peak_state["alerts_sent_today"] = prev_alerts_today
        peak_state["alert_dispatched"] = False
        _persist_peak(peak_state)
        return (
            peak_state,
            False,
            f"Peak qualified (+{combined_pnl_pct:.1f}% / +{combined_pnl_pts:.1f} pts) but alert delivery failed; state rolled back to retry next tick",
        )

    peak_state["alert_dispatched"] = True
    peak_state["cycle_id"] = cycle_id
    _persist_peak(peak_state)
    return peak_state, True, f"Qualifying peak alert triggered (+{combined_pnl_pct:.1f}% / +{combined_pnl_pts:.1f} pts)"


def on_new_peak(event: Dict[str, Any]) -> bool:
    """
    Dispatch hook triggered whenever a qualifying profit peak passes all validation filters.

    1. Live F&O Exit Authorization: Authorizes full strangle square-off (both CALL + PUT legs)
       in Redis and syncs to MongoDB & active_strategies.json if both legs are currently ACTIVE.
    1. Records pure strategy exit signal & authorizes ONLY open live legs in Redis.
    2. Records paper_target_exit on snapshot (preserving alpha_fsm & ongoing cycle continuity).
    3. Discord Webhook Notification: Dispatches real-time styled Discord webhook notification.

    Returns:
        bool: True if alert dispatch succeeded (or in dry_run), False on failure.
    """
    fsm_info = f" | FSM: {event.get('fsm_state')} ({event.get('fsm_total_gainloss', 0.0):+.2f} pts)" if event.get("fsm_state") else ""
    logger.info(
        "🚀 [PROFIT TARGET TRIGGER] Qualifying Profit Target: +%.2f%% (+%.2f pts / ₹%.2f) on cycle %s (Alert #%d today%s)",
        event["combined_pnl_pct"],
        event["combined_pnl_pts"],
        event["combined_pnl_inr"],
        event["cycle_id"],
        event.get("alerts_sent_today", 1),
        fsm_info,
    )

    both_legs_active = bool(event.get("both_legs_active", True))
    track_slug = event.get("track") or "weekly"
    strategy_track = "3day_strategy" if track_slug == "thursday" else "5day_strategy"

    # 1. Authorize Live F&O Exit Orders in Redis & sync to unified strategy store
    # Strictly decoupled from Discord: order authorization happens first so Discord failures never block exits.
    if both_legs_active:
        try:
            from common.unified_strategy_store import record_exit_signal_and_sync_mongo
            ts = event.get("timestamp") or int(time.time())
            exit_recorded = record_exit_signal_and_sync_mongo(
                track=strategy_track,
                exit_category="peak_20pct",
                signal_data={
                    "symbol": "20% PROFIT TARGET ACHIEVED",
                    "simple_action": "EXIT_BOTH",
                    "action_raw": "EXIT_BOTH",
                    "leg": "BOTH",
                    "peak_pnl_pct": event.get("combined_pnl_pct"),
                    "peak_pnl_pts": event.get("combined_pnl_pts"),
                    "peak_pnl_inr": event.get("combined_pnl_inr"),
                    "timestamp": ts,
                    "time_ist": _get_ist_date_str(ts),
                    "details": f"20% Profit Target Achieved: Strangle reached +{event.get('combined_pnl_pct', 0.0):.2f}% (+{event.get('combined_pnl_pts', 0.0):.2f} pts / ₹{event.get('combined_pnl_inr', 0.0):.2f}). Both legs active; full exit authorized.",
                },
                filepath=event.get("active_strategies_filepath"),
                redis_client=event.get("redis_client"),
            )
            if exit_recorded:
                logger.info("✅ Successfully authorized live 20%% profit target exit in Redis and unified strategy store for %s", strategy_track)
            else:
                logger.info("ℹ️ Live exit authorization skipped or already recorded for %s", strategy_track)
        except Exception as e_auth:
            logger.error("❌ Failed to authorize live exit in unified strategy store: %s", e_auth)

        # 2. Update snapshot alpha_fsm to PROFIT_TARGET_CLOSED and mark cycle closed
        try:
            snap_file = event.get("snapshot_filepath")
            if not snap_file:
                from config import ACTIVE_SNAPSHOT_FILE, THURSDAY_SNAPSHOT_FILE
                snap_file = THURSDAY_SNAPSHOT_FILE if track_slug == "thursday" else ACTIVE_SNAPSHOT_FILE
            update_snapshot_for_profit_target_exit(
                filepath=snap_file,
                call_exit_price=event.get("call_ltp"),
                put_exit_price=event.get("put_ltp"),
                cycle_id=event.get("cycle_id"),
            )
        except Exception as e_snap:
            logger.error("❌ Failed to update snapshot for profit target exit: %s", e_snap)
    else:
        logger.info(
            "⚠️ [PROFIT TARGET SKIP] Strangle reached +%.2f%%, but one or both legs have already exited (call_closed=%s, put_closed=%s). 20%% profit exit is invalid and suppressed.",
            event.get("combined_pnl_pct", 0.0), event.get("call_is_closed"), event.get("put_is_closed")
        )

    # 3. Dispatch Discord Alert
    dispatch_success = True
    if not event.get("dry_run"):
        dispatch_success = send_peak_alert_discord(event)
    else:
        logger.info("  [DRY-RUN] Peak alert Discord dispatch skipped.")

    return dispatch_success


def resolve_discord_peak_url(track: Optional[str] = None, track_label: Optional[str] = None) -> str:
    """
    Resolve track-specific Discord Webhook URL for peak profit alerts.
    Priority:
      3-Day Strategy: DISCORD_EXIT_3DAY -> DISCORD_URL_3DAY -> candidate .env -> DISCORD_URL
      5-Day Strategy: DISCORD_EXIT_5DAY -> DISCORD_URL_5DAY -> candidate .env -> DISCORD_URL
    """
    is_3day = False
    t = str(track or "").strip().lower()
    tl = str(track_label or "").strip().lower()
    if "thu" in t or "3" in t:
        is_3day = True
    elif "3" in tl or "thu" in tl:
        is_3day = True

    track_keys = ["DISCORD_EXIT_3DAY", "DISCORD_URL_3DAY"] if is_3day else ["DISCORD_EXIT_5DAY", "DISCORD_URL_5DAY"]

    # 1. Check if track keys are present in os.environ (highest precedence)
    for k in track_keys:
        if k in os.environ:
            val = os.environ[k].strip()
            if val:
                return val

    # 2. Check candidate .env files only if track keys are NOT defined in os.environ
    track_keys_in_env = any(k in os.environ for k in track_keys)
    if not track_keys_in_env:
        home = os.path.expanduser("~")
        base_dir = Path(__file__).resolve().parents[1]
        candidate_paths = [
            base_dir / ".env",
            Path(home) / ".env",
            Path(home) / "nifty50_strategies" / ".env",
            Path(home) / "sentinel-hermes" / ".env",
            Path(home) / "market_signal_agent" / ".env",
            Path(home) / "news-analyzer-for-market-sentiment" / ".env",
            Path(home) / "mcx_signal_features" / ".env",
            Path(home) / "nifty_signal_features" / ".env",
        ]
        for k in track_keys:
            for p in candidate_paths:
                if p.exists():
                    try:
                        with p.open("r", encoding="utf-8") as f:
                            for line in f:
                                line = line.strip()
                                if line.startswith(f"{k}="):
                                    val = line.split("=", 1)[1].strip().strip('"').strip("'")
                                    if val:
                                        return val
                    except Exception:
                        pass

    # 3. Fall back to general DISCORD_URL in os.environ
    if "DISCORD_URL" in os.environ:
        return os.environ["DISCORD_URL"].strip()

    # 4. Fall back to DISCORD_URL in candidate .env files
    if not track_keys_in_env:
        for p in candidate_paths:
            if p.exists():
                try:
                    with p.open("r", encoding="utf-8") as f:
                        for line in f:
                            line = line.strip()
                            if line.startswith("DISCORD_URL="):
                                val = line.split("=", 1)[1].strip().strip('"').strip("'")
                                if val:
                                    return val
                except Exception:
                    pass

    return os.getenv("DISCORD_URL", "").strip() or DISCORD_URL


def send_peak_alert_discord(event: Dict[str, Any]) -> bool:
    """
    Send formatted peak-profit alert to Discord channel via Webhook.

    Webhook URL is fetched from DISCORD_URL environment variable or config.
    Wrapped with robust error isolation so collection/monitor runs never crash on webhook issues.
    """
    webhook_url = resolve_discord_peak_url(track=event.get("track"), track_label=event.get("track_label"))
    if not webhook_url:
        logger.warning(
            "Peak profit alert Discord notification skipped: DISCORD_URL not set in environment or config."
        )
        return False

    time_ist = (
        datetime.fromtimestamp(event["timestamp"], tz=timezone.utc)
        .astimezone(tz_ist)
        .strftime("%Y-%m-%d %H:%M:%S IST")
    )

    call_pnl_sign = "+" if event.get("call_pnl_pts", 0.0) >= 0 else ""
    put_pnl_sign = "+" if event.get("put_pnl_pts", 0.0) >= 0 else ""
    comb_pnl_sign = "+" if event.get("combined_pnl_pts", 0.0) >= 0 else ""

    lot_size = event.get("lot_size", NIFTY_LOT_SIZE)
    call_strike = event.get("call_strike", "N/A")
    call_buy = event.get("call_buy")
    call_ltp = event.get("call_ltp")
    call_buy_str = f"₹{call_buy:.2f}" if call_buy is not None else "N/A"
    call_ltp_str = f"₹{call_ltp:.2f}" if call_ltp is not None else "N/A"

    put_strike = event.get("put_strike", "N/A")
    put_buy = event.get("put_buy")
    put_ltp = event.get("put_ltp")
    put_buy_str = f"₹{put_buy:.2f}" if put_buy is not None else "N/A"
    put_ltp_str = f"₹{put_ltp:.2f}" if put_ltp is not None else "N/A"

    total_invested_inr = round(((call_buy or 0.0) + (put_buy or 0.0)) * lot_size, 2)
    call_gain_inr = round(float(event.get("call_pnl_pts", 0.0)) * lot_size, 2)
    put_gain_inr = round(float(event.get("put_pnl_pts", 0.0)) * lot_size, 2)
    call_gain_sign = "+" if call_gain_inr >= 0 else ""
    put_gain_sign = "+" if put_gain_inr >= 0 else ""

    track_label = event.get("track_label", "5-Day Tuesday Strategy")
    is_thursday = "3" in str(track_label).lower() or "thu" in str(track_label).lower() or event.get("track") == "thursday"
    track_name = "Thursday Strategy" if is_thursday else "Tuesday Strategy"

    headline = (
        f"🎯 **20% PEAK {track_name}** | Invested: ₹{total_invested_inr:,.0f} ({lot_size} Qty) | "
        f"Return: **{comb_pnl_sign}₹{event['combined_pnl_inr']:,.0f} ({comb_pnl_sign}{event['combined_pnl_pct']:.1f}% | {comb_pnl_sign}{event['combined_pnl_pts']:.2f} pts)**"
    )

    call_is_closed = event.get("call_is_closed", False)
    put_is_closed = event.get("put_is_closed", False)
    fsm_state_str = str(event.get("fsm_state") or "").upper()
    if call_is_closed and put_is_closed:
        leg_status = "🏁 Both Legs Closed — Cycle Complete"
    elif fsm_state_str in ("SOLO_CALL", "CALL_ONLY") or "PUT_CLOSED" in fsm_state_str or put_is_closed:
        leg_status = "⚠️ Closed: PUT | Pending to close: CALL (Monitoring)"
    elif fsm_state_str in ("SOLO_PUT", "PUT_ONLY") or "CALL_CLOSED" in fsm_state_str or call_is_closed:
        leg_status = "⚠️ Closed: CALL | Pending to close: PUT (Monitoring)"
    else:
        leg_status = "Both legs open (Monitoring)"

    embed = {
        "title": f"🎯 20% PEAK {track_name} ({comb_pnl_sign}{event['combined_pnl_pct']:.2f}%)",
        "description": f"Portfolio 20% profit milestone reached for cycle `{event.get('cycle_id', 'UNKNOWN')}`",
        "color": 0x10B981,  # Emerald green
        "fields": [
            {
                "name": "💰 Investment & Return",
                "value": (
                    f"• Total Invested: **₹{total_invested_inr:,.2f}** ({lot_size} Qty)\n"
                    f"• Total Return:   **{comb_pnl_sign}₹{event['combined_pnl_inr']:,.2f}** "
                    f"({comb_pnl_sign}{event['combined_pnl_pct']:.2f}% | {comb_pnl_sign}{event['combined_pnl_pts']:.2f} pts)"
                ),
                "inline": False,
            },
            {
                "name": f"🟢 CALL {call_strike}",
                "value": (
                    f"Buy: {call_buy_str} | {'Exit' if call_is_closed else 'LTP'}: {call_ltp_str}\n"
                    f"Return: **{call_pnl_sign}{event.get('call_pnl_pts', 0.0):.2f} pts** ({call_gain_sign}₹{call_gain_inr:,.2f})\n"
                    f"Status: `{'Closed' if call_is_closed else 'Monitoring'}`"
                ),
                "inline": True,
            },
            {
                "name": f"🔴 PUT {put_strike}",
                "value": (
                    f"Buy: {put_buy_str} | {'Exit' if put_is_closed else 'LTP'}: {put_ltp_str}\n"
                    f"Return: **{put_pnl_sign}{event.get('put_pnl_pts', 0.0):.2f} pts** ({put_gain_sign}₹{put_gain_inr:,.2f})\n"
                    f"Status: `{'Closed' if put_is_closed else 'Monitoring'}`"
                ),
                "inline": True,
            },
            {
                "name": "📌 Leg Status",
                "value": leg_status,
                "inline": False,
            },
            {
                "name": "📍 Market Context",
                "value": (
                    f"NIFTY Spot: **{event['nifty_ltp']:.2f}** | "
                    f"Expiry: `{event.get('expiry_date', 'N/A')}` | "
                    f"Cycle: `{event.get('cycle_id', 'UNKNOWN')}`"
                ),
                "inline": False,
            },
        ],
        "footer": {
            "text": f"NIFTY 50 • {track_name} • Time: {time_ist}"
        },
        "timestamp": datetime.fromtimestamp(event["timestamp"], tz=timezone.utc).isoformat(),
    }

    payload = {
        "content": headline,
        "embeds": [embed],
    }

    try:
        response = requests.post(
            webhook_url,
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=10,
        )
        if 200 <= response.status_code < 300:
            logger.info(
                "✅ Peak-profit alert Discord notification successfully dispatched (HTTP %d)",
                response.status_code,
            )
            return True
        else:
            logger.error(
                "❌ Failed to send Discord peak-profit alert: HTTP %d - %s",
                response.status_code,
                response.text[:200] if response.text else "",
            )
            return False
    except Exception as exc:
        logger.error("❌ Failed to send peak-profit alert Discord notification: %s", exc)
        return False
