"""
Thursday-to-Monday 3-day option data collection strategy for NIFTY50.

Parallel strategy track:
    - Runs only on Thursday, Friday, and Monday during market hours (:02 and :32).
    - Exits cleanly as a no-op on Tuesday and Wednesday (reserved for master weekly track).
    - Thursday, ~9:31 AM IST: A fresh 3-day cycle begins targeting the active weekly expiry
      CALL/PUT strikes are selected from Thursday's first-trigger NIFTY LTP, and buy prices are captured.
      The previous 3-day snapshot is archived; the new one becomes active in current_thursday_buy.json.
    - Friday through Monday: Collection continues for this 3-day cycle using the Thursday buy prices.
    - Explicitly closed cycles remain terminal and cannot trigger another Friday entry.

All strike selection, entry-gate, FSM, and peak-profit logic is reused 1:1 from the tested
master modules (entry_gate, fsm_strategy, profit_monitor) using their
exact published call contracts.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, date, time, timedelta
from typing import Optional, Dict, Any

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

import pytz

from config import (
    logger,
    STRATEGY_NAME_THURSDAY,
    SQLITE_DIR,
    THURSDAY_SNAPSHOT_FILE,
    ACTIVE_SNAPSHOT_FILE,
    STRIKE_MONEYNESS_MODE_THURSDAY,
    ITM1_STRIKE_STEP,
)

from common.expiry import (
    get_next_weekly_expiry,
    format_expiry_angelone,
    format_expiry_file,
    compute_intrinsic_extrinsic,
    itm1_strikes,
)

from common.calendar_utils import (
    check_nse_holiday,
    is_thursday_strategy_start_day,
    is_thursday_strategy_active_day,
    is_strategy_closing_day,
)

from common.entry_gate import evaluate_entry_gate
from common.entry_order_manager import (
    TERMINAL_ENTRY_ABORT_STATUSES,
    dispatch_order_failure_with_retry,
    retry_pending_order_alerts,
)

from common.angelone_client import (
    get_nifty_spot,
    get_nifty_option_chain,
)

from common.storage import (
    build_thursday_db_path,
    init_db,
    insert_record,
    insert_buy_snapshot,
    save_active_snapshot,
    load_active_snapshot,
    update_active_fsm_state,
    init_live_execution_state,
    insert_gate_deferred_shadow,
)

from common.fsm_strategy import (
    init_fsm_state,
    evaluate_fsm_tick,
    estimate_option_delta,
    fetch_option_surface_iv,
)

from common.profit_monitor import calculate_effective_strangle_pnl, evaluate_peak_profit

IST = pytz.timezone("Asia/Kolkata")
UTC = pytz.UTC

PEAK_TRACK_LABEL = "3-Day Thursday Strategy"


def _now_ist() -> datetime:
    """Return the current datetime in IST."""
    return datetime.now(IST)


def _now_utc_ts() -> int:
    """Return the current UTC timestamp as Unix epoch integer (seconds)."""
    return int(datetime.now(UTC).timestamp())


def _today_ist() -> date:
    """Return today's date in IST."""
    return _now_ist().date()


def _is_market_time() -> bool:
    """Return True if the current IST time is between 9:15 AM and 3:35 PM on a weekday."""
    now = _now_ist()
    if now.weekday() >= 5:
        return False
    market_open = time(9, 15)
    market_close = time(15, 35)
    return market_open <= now.time() <= market_close


def _ensure_thursday_db(week_start: date, expiry_date: date) -> str:
    """Create (if needed) and return the DB path for a 3-day Thursday cycle."""
    start_str = format_expiry_file(week_start)
    expiry_str = format_expiry_file(expiry_date)
    db_path = build_thursday_db_path(start_str, expiry_str)
    init_db(db_path)
    return db_path


def _parse_file_date(value: str) -> date:
    """Parse a snapshot date stored in YYYYMMDD or YYYY-MM-DD format."""
    v = str(value or "").strip()
    if "-" in v:
        return datetime.strptime(v, "%Y-%m-%d").date()
    return datetime.strptime(v, "%Y%m%d").date()


def _thursday_cycle_start_for_day(d: date) -> date:
    """Return the Thursday start date for the cycle containing d."""
    if is_thursday_strategy_start_day(d):
        return d
    # If Friday or Monday, walk back to most recent Thursday
    days_since_thu = (d.weekday() - 3) % 7
    thu = d - timedelta(days=days_since_thu)
    if check_nse_holiday(thu):
        fri = thu + timedelta(days=1)
        if fri <= d:
            return fri
    return thu


def _active_cycle(snapshot: dict, today: date, is_start_day: Optional[bool] = None) -> dict:
    """Validate and normalize a snapshot that may be active today for the Thursday track."""
    if not snapshot:
        return {}

    required = (
        "week_start_date",
        "expiry_date",
        "call_strike",
        "put_strike",
        "call_buy_price",
        "put_buy_price",
    )
    if any(snapshot.get(field) is None for field in required):
        logger.warning("[Thursday Track] Active snapshot is missing required cycle fields")
        return {}

    try:
        week_start = _parse_file_date(str(snapshot["week_start_date"]))
        expiry_date = _parse_file_date(str(snapshot["expiry_date"]))
        call_strike = int(snapshot["call_strike"])
        put_strike = int(snapshot["put_strike"])
    except (TypeError, ValueError):
        logger.warning("[Thursday Track] Active snapshot contains invalid dates or strikes")
        return {}

    if snapshot.get("status") == "closed":
        return {}

    # If today is a new Thursday start day, prior cycle is retired
    effective_start = is_thursday_strategy_start_day(today) if is_start_day is None else is_start_day
    if effective_start and week_start != today:
        return {}
    if week_start > today or expiry_date < today:
        return {}

    return {
        **snapshot,
        "week_start": week_start,
        "expiry": expiry_date,
        "call_strike": call_strike,
        "put_strike": put_strike,
    }


def _build_record(
    cycle_id: str,
    expiry_file: str,
    nifty_open: float,
    nifty_ltp: float,
    nifty_prev_close: float,
    put_strike: int,
    put_ltp,
    call_strike: int,
    call_ltp,
    call_buy_price,
    put_buy_price,
    gainloss,
    fsm_data: Optional[dict] = None,
) -> dict:
    """Build a standard record dictionary for Thursday track."""
    record = {
        "strategy_name": STRATEGY_NAME_THURSDAY,
        "collection_timestamp": _now_utc_ts(),
        "expiry_date": expiry_file,
        "nifty_open": nifty_open,
        "nifty_ltp": nifty_ltp,
        "nifty_previous_close": nifty_prev_close,
        "put_strike": put_strike,
        "put_ltp": put_ltp,
        "call_strike": call_strike,
        "call_ltp": call_ltp,
        "call_buy_price": call_buy_price,
        "put_buy_price": put_buy_price,
        "gainloss": gainloss,
        "source": "angelone",
        "cycle_id": cycle_id,
    }
    if fsm_data and isinstance(fsm_data, dict):
        record.update(fsm_data)
    return record


# Thursday 3-day track strike rule: fixed ITM1 (CALL one strike below spot, PUT one strike above).
# No AI / LLM strike selection: it picked 25150 CE / 25550 PE on 2026-11-12 at spot 25325.
THURSDAY_SELECTION_MODE = "ITM1_FIXED"


def _estimate_thursday_delta(spot: float, strike: int, days_to_expiry: float, is_call: bool, iv: float = 0.14) -> float:
    """Telemetry-only Black-Scholes delta estimate for the logged ITM1 strike (does not drive selection)."""
    return float(estimate_option_delta(spot, strike, days_to_expiry, is_call, iv))


def collect_once(
    force_static: bool = False,
    force_entry: bool = False,
    dry_run: bool = False,
    execute_buy: Optional[bool] = None,
    monitor_only: bool = False,
    delta_snapshot: Optional[Dict[str, Any]] = None,
) -> bool:
    """
    Perform one data collection cycle for the 3-day Thursday track.

    Active only on Thursday, Friday, and Monday (or deferred Tuesday close).
    Clean no-op on Tuesday/Wednesday.
    """
    if not dry_run:
        try:
            retry_pending_order_alerts(track="3day_strategy")
        except Exception as alert_retry_exc:
            logger.warning("[Thursday Track] Failed to retry pending order alerts: %s", alert_retry_exc)

    try:
        from scripts.auto_record_manual_exit import reconcile_broker_positions_with_snapshot
        reconcile_broker_positions_with_snapshot(track="3day_strategy")
    except Exception as recon_exc:
        logger.warning("[3day_strategy] Position reconciliation failed: %s", recon_exc)

    today = _today_ist()

    # Gate 1: Check market holiday or weekend
    if check_nse_holiday(today):
        logger.info("[Thursday Track] Today (%s) is an NSE market holiday or weekend. Skipping.", today)
        return True

    # Gate 2: Check active operating days for Thursday track (Thu, Fri, Mon, or deferred Tue close)
    if not is_thursday_strategy_active_day(today):
        logger.info("[Thursday Track] Today (%s, %s) is not an active day for the 3-day Thursday track (Thu-Mon only). Skipping.",
                    today, today.strftime("%A"))
        return True

    is_first_run_of_week = is_thursday_strategy_start_day(today)
    today_str = format_expiry_file(today)

    active = load_active_snapshot(filepath=THURSDAY_SNAPSHOT_FILE)

    if active and active.get("status") == "closed":
        if not is_first_run_of_week or active.get("week_start_date") == today_str:
            logger.info(
                "[Thursday Track] Active cycle %s is closed; skipping mid-cycle processing and preventing duplicate entry.",
                active.get("cycle_id", "unknown")
            )
            return True

    if active and active.get("week_start_date") == today_str:
        entry_st = active.get("entry_status")
        if entry_st in TERMINAL_ENTRY_ABORT_STATUSES or (entry_st and entry_st not in ("FILLED", "PAPER_ENTRY")):
            logger.info(
                "[Thursday Track] Cycle for today (%s) has entry_status='%s'. Skipping collection and preventing duplicate entry.",
                today_str, entry_st
            )
            return True
    active_cycle = _active_cycle(active, today, is_start_day=is_first_run_of_week)

    if monitor_only and not active_cycle:
        logger.info(
            "[Thursday Track] No active cycle yet and monitor_only=True "
            "(awaiting --delta-entry trigger); skipping fresh entry and midweek fallback."
        )
        return True

    # ------------------------------------------------------------------
    # Determine expiry, strikes, and spot data
    # ------------------------------------------------------------------
    if active_cycle:
        expiry_date = active_cycle["expiry"]
        week_start = active_cycle["week_start"]
    else:
        # Check master snapshot for expiry alignment if available
        master_snap = load_active_snapshot(filepath=ACTIVE_SNAPSHOT_FILE)
        expiry_date = get_next_weekly_expiry(today)
        if master_snap and master_snap.get("expiry_date"):
            try:
                master_expiry = _parse_file_date(str(master_snap["expiry_date"]))
                if master_expiry >= today:
                    expiry_date = master_expiry
            except (TypeError, ValueError):
                pass
        week_start = _thursday_cycle_start_for_day(today)

    expiry_angelone = format_expiry_angelone(expiry_date)
    expiry_file = format_expiry_file(expiry_date)
    start_str = format_expiry_file(week_start)

    logger.info("[Thursday Track] Fetching NIFTY50 spot data...")
    spot = get_nifty_spot()
    if not spot:
        logger.error("[Thursday Track] Failed to fetch NIFTY spot data; aborting.")
        return False

    nifty_ltp = float(spot.get("ltp", 0))
    nifty_open = float(spot.get("open", 0))
    nifty_prev_close = float(spot.get("close", 0))

    if nifty_ltp <= 0 or nifty_open <= 0:
        logger.error("[Thursday Track] Invalid NIFTY spot data: LTP=%.2f, Open=%.2f; aborting.",
                     nifty_ltp, nifty_open)
        return False

    logger.info("[Thursday Track] NIFTY LTP=%.2f  Open=%.2f  PrevClose=%.2f",
                nifty_ltp, nifty_open, nifty_prev_close)

    if active_cycle:
        put_strike = active_cycle["put_strike"]
        call_strike = active_cycle["call_strike"]
        selection_mode = active_cycle.get("selection_mode", "REUSED")
        logger.info(
            "[Thursday Track] Reusing cycle strikes from %s: PUT=%d  CALL=%d (Mode: %s)",
            active_cycle["week_start_date"], put_strike, call_strike, selection_mode
        )
    else:
        # Safety: never start a brand-new 3-day cycle on the closing day (Monday, or
        # the deferred Tuesday when Monday was a holiday). A 1-DTE strangle entry has
        # no runway; the cycle is over and run_thursday_close.py owns the wrap-up.
        if is_strategy_closing_day(today):
            logger.warning(
                "[Thursday Track] No active 3-day snapshot on closing day (%s); skipping fresh entry. "
                "Cycle will be closed by run_thursday_close.py.", today
            )
            return True

        d_to_exp = max(0.1, float((expiry_date - today).days))

        gate_dict = None
        gate_decision = None
        if delta_snapshot is not None:
            gate_dict = {
                "status": "DELTA_NEUTRAL_TRIGGERED",
                "should_enter": True,
                "defer_reason": "None",
                "delta_sum": delta_snapshot.get("delta_sum"),
                "call_delta": delta_snapshot.get("call_delta"),
                "put_delta": delta_snapshot.get("put_delta"),
                "signals_source": delta_snapshot.get("source"),
            }
            put_strike = int(delta_snapshot["put_strike"])
            call_strike = int(delta_snapshot["call_strike"])
            static_put_strike, static_call_strike = put_strike, call_strike
            selection_mode = "ITM1_DELTA_NEUTRAL"
            selection_rationale = (
                f"Delta-neutral ITM1 trigger ({delta_snapshot.get('source')}): "
                f"CE={delta_snapshot.get('call_delta'):+.4f} + PE={delta_snapshot.get('put_delta'):+.4f} "
                f"= {delta_snapshot.get('delta_sum'):+.4f}"
            )
            composite_score = 0.0
            directional_bias = "N/A"
            target_call_delta = float(delta_snapshot["call_delta"])
            target_put_delta = float(delta_snapshot["put_delta"])
            logger.info(
                "[Thursday Track] Delta-neutral strikes from %s (spot=%.2f): PUT=%d (Delta=%+.4f) CALL=%d (Delta=%+.4f) Sum=%+.4f",
                delta_snapshot.get("source"),
                float(delta_snapshot.get("spot_ltp") or nifty_ltp),
                put_strike, target_put_delta, call_strike, target_call_delta, float(delta_snapshot.get("delta_sum", 0.0)),
            )
        else:
            # --- Smart Entry Gate on fresh cycle entry (start day only) ---
            if is_first_run_of_week and not force_entry:
                gate_decision = evaluate_entry_gate(
                    reference_ltp=nifty_ltp,
                    sqlite_dir=SQLITE_DIR,
                    nifty_open=nifty_open,
                    nifty_prev_close=nifty_prev_close,
                )
                gate_dict = gate_decision.to_dict()
                logger.info("[Thursday Track] Smart Entry Gate: %s (reason: %s)",
                            gate_decision.status, gate_decision.defer_reason)
                logger.info(
                    "  Metrics: IV Slope=%s | VWAP Dist=%s%% | ADX=%s | Range=%s pts",
                    f"{gate_decision.iv_slope:+.2f}" if gate_decision.iv_slope is not None else "N/A",
                    f"{gate_decision.vwap_distance:+.3f}" if gate_decision.vwap_distance is not None else "N/A",
                    f"{gate_decision.adx_14:.1f}" if gate_decision.adx_14 is not None else "N/A",
                    f"{gate_decision.opening_range:.1f}" if gate_decision.opening_range is not None else "N/A",
                )

                if not gate_decision.should_enter:
                    logger.warning(
                        "[Thursday Track] Smart Entry Gate DEFERRED trade entry: %s. "
                        "Writing shadow record and retrying next interval.",
                        gate_decision.defer_reason
                    )
                    # Counterfactual Shadow Entry: record hypothetical ITM1 strikes + LTPs
                    # (mirrors the master track's gate_deferred_shadows logic).
                    try:
                        hyp_put, hyp_call = itm1_strikes(nifty_ltp, step=ITM1_STRIKE_STEP)
                        hyp_mode = THURSDAY_SELECTION_MODE
                        hyp_comp_score = 0.0
                        hyp_dir_bias = "N/A"
                        hyp_c_delta = _estimate_thursday_delta(nifty_ltp, hyp_call, d_to_exp, is_call=True)
                        hyp_p_delta = _estimate_thursday_delta(nifty_ltp, hyp_put, d_to_exp, is_call=False)
                        hyp_chain = get_nifty_option_chain(expiry_angelone, hyp_call, hyp_put)
                        hyp_call_ltp = (hyp_chain.get("call") or {}).get("ltp")
                        hyp_put_ltp = (hyp_chain.get("put") or {}).get("ltp")

                        shadow_record = {
                            "timestamp": _now_utc_ts(),
                            "trade_date": today_str,
                            "nifty_spot": nifty_ltp,
                            "gate_status": gate_decision.status,
                            "defer_reason": gate_decision.defer_reason,
                            "iv_slope": gate_decision.iv_slope,
                            "vwap_distance": gate_decision.vwap_distance,
                            "adx_14": gate_decision.adx_14,
                            "opening_range": gate_decision.opening_range,
                            "hypothetical_call_strike": hyp_call,
                            "hypothetical_put_strike": hyp_put,
                            "hypothetical_call_ltp": hyp_call_ltp,
                            "hypothetical_put_ltp": hyp_put_ltp,
                            "selection_mode": hyp_mode,
                            "composite_direction_score": hyp_comp_score,
                            "directional_bias": hyp_dir_bias,
                            "target_call_delta": hyp_c_delta,
                            "target_put_delta": hyp_p_delta,
                            "atm_straddle_ratio": gate_decision.atm_straddle_ratio,
                            "overnight_gap_pct": gate_decision.overnight_gap_pct,
                        }
                        insert_gate_deferred_shadow(
                            _ensure_thursday_db(week_start, expiry_date),
                            shadow_record,
                        )
                        logger.info(
                            "  [COUNTERFACTUAL SHADOW LOGGED] Hyp CALL %d @ ₹%s | PUT %d @ ₹%s",
                            hyp_call, f"{hyp_call_ltp:.2f}" if hyp_call_ltp else "N/A",
                            hyp_put, f"{hyp_put_ltp:.2f}" if hyp_put_ltp else "N/A",
                        )
                    except Exception as shadow_err:
                        logger.warning(
                            "[Thursday Track] Failed to record counterfactual gate shadow: %s", shadow_err
                        )
                    return True

            # --- Fixed ITM1 strike selection (deterministic; no AI / delta-scan) ---
            put_strike, call_strike = itm1_strikes(nifty_ltp, step=ITM1_STRIKE_STEP)
            static_put_strike, static_call_strike = put_strike, call_strike
            selection_mode = THURSDAY_SELECTION_MODE
            selection_rationale = (
                f"Fixed ITM1 ({ITM1_STRIKE_STEP}-pt grid): CALL = nearest strike below spot, "
                "PUT = nearest strike above spot. No AI inference."
            )
            composite_score = 0.0
            directional_bias = "N/A"
            target_call_delta = _estimate_thursday_delta(nifty_ltp, call_strike, d_to_exp, is_call=True)
            target_put_delta = _estimate_thursday_delta(nifty_ltp, put_strike, d_to_exp, is_call=False)
            logger.info(
                "[Thursday Track] Selected strikes from LTP %.2f [%s]: PUT=%d (Est.Delta=%.2f)  CALL=%d (Est.Delta=%.2f)",
                nifty_ltp, selection_mode, put_strike, target_put_delta, call_strike, target_call_delta,
            )

    # ------------------------------------------------------------------
    # Fetch option LTPs for locked strikes (single batched quote call)
    # ------------------------------------------------------------------
    logger.info("[Thursday Track] Fetching option LTPs for CALL %d and PUT %d (expiry %s)...",
                call_strike, put_strike, expiry_angelone)
    option_data = get_nifty_option_chain(expiry_angelone, call_strike, put_strike)
    call_ltp = (option_data.get("call") or {}).get("ltp")
    put_ltp = (option_data.get("put") or {}).get("ltp")

    if call_ltp is None or put_ltp is None or call_ltp <= 0 or put_ltp <= 0:
        logger.error("[Thursday Track] Failed to fetch valid option LTPs: CALL %d=%s, PUT %d=%s; aborting.",
                     call_strike, call_ltp, put_strike, put_ltp)
        return False

    logger.info("[Thursday Track] PUT %d LTP=%.2f  CALL %d LTP=%.2f",
                put_strike, put_ltp, call_strike, call_ltp)

    # ------------------------------------------------------------------
    # Cycle identity: reuse active cycle or lock a fresh one
    # ------------------------------------------------------------------
    db_path = _ensure_thursday_db(week_start, expiry_date)

    if active_cycle:
        cycle_id = active_cycle.get("cycle_id", f"CYCLE-THU-{start_str}")
        call_buy_price = active_cycle.get("call_buy_price")
        put_buy_price = active_cycle.get("put_buy_price")
        insert_buy_snapshot(db_path, active_cycle)
    else:
        if active and active.get("week_start_date") == today_str:
            if active.get("status") == "closed":
                logger.info(
                    "[Thursday Track] Cycle for today (%s) is already closed. Aborting duplicate entry.",
                    today_str
                )
                return True
            entry_st = active.get("entry_status")
            if entry_st in ("FILLED", "PAPER_ENTRY"):
                logger.info(
                    "[Thursday Track] Cycle for today (%s) already entered with entry_status='%s'. Aborting duplicate entry.",
                    today_str, entry_st
                )
                return True
            if entry_st in TERMINAL_ENTRY_ABORT_STATUSES or (entry_st and entry_st not in ("FILLED", "PAPER_ENTRY")):
                logger.info(
                    "[Thursday Track] Cycle already aborted/skipped for today (%s) with entry_status='%s'. Aborting duplicate entry.",
                    today_str, entry_st
                )
                return True

        cycle_id = f"CYCLE-THU-{start_str}"

        # Check if live MARKET BUY entry is enabled (Thursday flag)
        buy_trigger_key = "LIVE_BUY_TRIGGER_THURSDAY"
        from config import get_config_bool
        env_live_buy = get_config_bool(buy_trigger_key, default=False)
        is_live_buy = env_live_buy if execute_buy is None else bool(execute_buy)

        call_ref_ltp = call_ltp
        put_ref_ltp = put_ltp
        call_order_id = None
        put_order_id = None
        entry_status = "PAPER_ENTRY"
        broker_name = "paper"

        if is_live_buy:
            from config import get_broker_for_track, get_entry_qty_for_track
            track_broker = get_broker_for_track("3day_strategy")
            from common.entry_order_manager import (
                check_duplicate_entry_guard,
                execute_paired_market_buy,
                reserve_cycle_entry_slot,
                resolve_live_buy_contracts,
            )
            from common.unified_strategy_store import broker_execution_lock
            qty = 0
            with broker_execution_lock(track_broker) as lock_acquired:
                if not lock_acquired:
                    logger.warning("[Thursday Track] Broker execution lock '%s' busy; skipping entry.", track_broker)
                    return True
                fresh_active = load_active_snapshot(filepath=THURSDAY_SNAPSHOT_FILE)
                if fresh_active and fresh_active.get("week_start_date") == today_str:
                    fresh_st = fresh_active.get("entry_status")
                    if fresh_active.get("status") == "closed" or (fresh_st and fresh_st != "PREFLIGHT_FAILED"):
                        logger.info(
                            "[Thursday Track] Snapshot already updated for today (%s, status=%s, entry_status=%s) inside lock. Aborting duplicate BUY.",
                            today_str, fresh_active.get("status"), fresh_st,
                        )
                        return True
                try:
                    qty = get_entry_qty_for_track("3day_strategy")
                    b_token, call_contract, put_contract = resolve_live_buy_contracts(
                        broker=track_broker,
                        expiry_angelone=expiry_angelone,
                        call_strike=call_strike,
                        put_strike=put_strike,
                    )
                    is_dup, dup_reason = check_duplicate_entry_guard(
                        broker=track_broker,
                        token=b_token,
                        tag="THU-BUY",
                        start_date_str=start_str,
                        call_contract=call_contract,
                        put_contract=put_contract,
                        db_path=db_path,
                    )
                    if is_dup:
                        logger.info("[Thursday Track] %s. Aborting duplicate BUY entry.", dup_reason)
                        return True

                    slot_ok, slot_reason = reserve_cycle_entry_slot(
                        db_path=db_path,
                        strategy_name=STRATEGY_NAME_THURSDAY,
                        cycle_id=cycle_id,
                        week_start_date=start_str,
                        expiry_date=expiry_file,
                    )
                    if not slot_ok:
                        logger.info("[Thursday Track] %s. Aborting duplicate BUY entry.", slot_reason)
                        return True

                    buy_res = execute_paired_market_buy(
                        broker=track_broker,
                        call_contract=call_contract,
                        put_contract=put_contract,
                        quantity=qty,
                        call_ltp=call_ltp,
                        put_ltp=put_ltp,
                        tag="THU-BUY",
                        snapshot_baseline=True,
                    )
                except Exception as setup_exc:
                    err_text = str(setup_exc)
                    status_code = "AUTH_FAILED" if "access token" in err_text.lower() else "PREFLIGHT_FAILED"
                    buy_res = {
                        "success": False,
                        "status": status_code,
                        "broker": track_broker,
                        "quantity": qty,
                        "error": f"{type(setup_exc).__name__}: {err_text}",
                        "message": f"Pre-entry setup failed: {err_text}",
                    }

            if not buy_res.get("success"):
                entry_status = buy_res.get("status", "FAILED")
                logger.critical("[Thursday Track] Paired market entry unsuccessful: %s. State: %s",
                                buy_res.get("error"), entry_status)
                if entry_status != "UNWIND_FAILED":
                    try:
                        dispatch_order_failure_with_retry(
                            notification_id=f"paired-buy:{cycle_id}",
                            broker=track_broker,
                            action="PAIRED_BUY",
                            track="3day_strategy",
                            symbol=f"CALL {call_strike}CE / PUT {put_strike}PE",
                            quantity=qty,
                            error_reason=f"[{entry_status}] {buy_res.get('error') or buy_res.get('message')}",
                            details={"call_ref_ltp": call_ref_ltp, "put_ref_ltp": put_ref_ltp, "metrics": buy_res.get("metrics")},
                        )
                    except Exception as notify_exc:
                        logger.error("[Thursday Track] Failed to dispatch Discord BUY failure alert: %s", notify_exc)
                else:
                    logger.info("[Thursday Track] Suppressing generic BUY failure alert; critical UNWIND_FAILED alert was already dispatched.")
                abort_snapshot = {
                    "strategy_name": STRATEGY_NAME_THURSDAY,
                    "cycle_id": cycle_id,
                    "week_start_date": start_str,
                    "expiry_date": expiry_file,
                    "entry_spot": nifty_ltp,
                    "call_strike": call_strike,
                    "put_strike": put_strike,
                    "call_buy_price": None,
                    "put_buy_price": None,
                    "call_ref_ltp": call_ref_ltp,
                    "put_ref_ltp": put_ref_ltp,
                    "call_order_id": buy_res.get("call_order_id"),
                    "put_order_id": buy_res.get("put_order_id"),
                    "entry_status": entry_status,
                    "broker": track_broker,
                    "captured_at": _now_utc_ts(),
                    "alpha_fsm": None,
                }
                save_active_snapshot(abort_snapshot, filepath=THURSDAY_SNAPSHOT_FILE)
                insert_buy_snapshot(db_path, abort_snapshot)
                try:
                    from common.unified_strategy_store import init_or_rotate_cycle, update_locked_prices
                    init_or_rotate_cycle("3day_strategy", {
                        "cycle_id": cycle_id,
                        "start_date": week_start.strftime("%Y-%m-%d"),
                        "expiry_date": expiry_date.strftime("%Y-%m-%d"),
                        "call_strike": call_strike,
                        "put_strike": put_strike,
                        "moneyness": STRIKE_MONEYNESS_MODE_THURSDAY,
                        "entry_spot": nifty_ltp,
                    })
                    update_locked_prices(
                        "3day_strategy",
                        call_buy=0.0,
                        put_buy=0.0,
                        spot=nifty_ltp,
                        timestamp=_now_utc_ts(),
                        call_order_id=buy_res.get("call_order_id"),
                        put_order_id=buy_res.get("put_order_id"),
                        call_ref_ltp=call_ref_ltp,
                        put_ref_ltp=put_ref_ltp,
                        broker=track_broker,
                        entry_status=entry_status,
                    )
                except Exception as exc:
                    logger.warning("Failed to sync unified 3day_strategy store on entry failure: %s", exc)
                return entry_status == "SKIPPED_INSUFFICIENT_FUNDS"

            call_buy_price = buy_res["call_buy_price"]
            put_buy_price = buy_res["put_buy_price"]
            call_order_id = buy_res.get("call_order_id")
            put_order_id = buy_res.get("put_order_id")
            entry_status = "FILLED"
            broker_name = track_broker
            logger.info(
                "[Thursday Track] LIVE BUY FILLED on %s: CALL %d CE @ %.2f (order_id=%s) | PUT %d PE @ %.2f (order_id=%s) | qty=%s",
                track_broker, call_strike, call_buy_price, call_order_id,
                put_strike, put_buy_price, put_order_id, qty,
            )
        else:
            call_buy_price = call_ltp
            put_buy_price = put_ltp

        ie = compute_intrinsic_extrinsic(nifty_ltp, call_strike, put_strike, call_buy_price, put_buy_price)

        snapshot = {
            "strategy_name": STRATEGY_NAME_THURSDAY,
            "cycle_id": cycle_id,
            "week_start_date": start_str,
            "expiry_date": expiry_file,
            "entry_spot": nifty_ltp,
            "call_strike": call_strike,
            "put_strike": put_strike,
            "call_buy_price": call_buy_price,
            "put_buy_price": put_buy_price,
            "call_ref_ltp": call_ref_ltp,
            "put_ref_ltp": put_ref_ltp,
            "call_order_id": call_order_id,
            "put_order_id": put_order_id,
            "entry_qty": qty if entry_status == "FILLED" else None,
            "entry_status": entry_status,
            "broker": broker_name,
            "captured_at": _now_utc_ts(),
            "static_call_strike": static_call_strike,
            "static_put_strike": static_put_strike,
            "selection_mode": selection_mode,
            "selection_rationale": selection_rationale,
            "composite_direction_score": composite_score,
            "directional_bias": directional_bias,
            "target_call_delta": target_call_delta,
            "target_put_delta": target_put_delta,
            "moneyness": STRIKE_MONEYNESS_MODE_THURSDAY,
            "spread_width": ie["spread_width"],
            "call_intrinsic": ie["call_intrinsic"],
            "call_extrinsic": ie["call_extrinsic"],
            "put_intrinsic": ie["put_intrinsic"],
            "put_extrinsic": ie["put_extrinsic"],
            "total_intrinsic": ie["total_intrinsic"],
            "total_extrinsic": ie["total_extrinsic"],
            "smart_gate": (
                gate_dict
                if "gate_dict" in locals() and gate_dict is not None
                else (
                    gate_decision.to_dict()
                    if gate_decision is not None
                    else {"status": "MIDWEEK_FALLBACK", "should_enter": True}
                )
            ),
            "live_execution": init_live_execution_state(entry_status, broker_name),
            "alpha_fsm": init_fsm_state(
                call_strike=call_strike,
                put_strike=put_strike,
                call_buy_price=call_buy_price,
                put_buy_price=put_buy_price,
                entry_ts=_now_utc_ts(),
                composite_score=composite_score,
                moneyness=STRIKE_MONEYNESS_MODE_THURSDAY,
                call_intrinsic=ie["call_intrinsic"],
                call_extrinsic=ie["call_extrinsic"],
                put_intrinsic=ie["put_intrinsic"],
                put_extrinsic=ie["put_extrinsic"],
                spread_width=ie["spread_width"],
            ),
        }

        # Archives the previous Thursday snapshot (if any) before overwriting
        save_active_snapshot(snapshot, filepath=THURSDAY_SNAPSHOT_FILE)
        insert_buy_snapshot(db_path, snapshot)

        # Sync to unified active_strategies.json (3day_strategy) & MongoDB
        try:
            from common.unified_strategy_store import init_or_rotate_cycle, update_locked_prices
            init_or_rotate_cycle("3day_strategy", {
                "cycle_id": cycle_id,
                "start_date": week_start.strftime("%Y-%m-%d"),
                "expiry_date": expiry_date.strftime("%Y-%m-%d"),
                "call_strike": call_strike,
                "put_strike": put_strike,
                "moneyness": "ATM",
                "entry_spot": nifty_ltp,
                "entry_qty": qty if entry_status == "FILLED" else None,
            })
            update_locked_prices(
                "3day_strategy",
                call_buy=call_buy_price,
                put_buy=put_buy_price,
                spot=nifty_ltp,
                timestamp=_now_utc_ts(),
                call_order_id=call_order_id,
                put_order_id=put_order_id,
                call_ref_ltp=call_ref_ltp,
                put_ref_ltp=put_ref_ltp,
                broker=broker_name,
                entry_status=entry_status,
            )
        except Exception as exc:
            logger.warning("Failed to sync unified 3day_strategy store: %s", exc)
        logger.info(
            "[Thursday Track] Cycle %s locked with buy prices: CALL=%d (₹%.2f)  PUT=%d (₹%.2f)",
            cycle_id, call_strike, call_buy_price, put_strike, put_buy_price
        )

    # Fallback: if buy prices are still None, use current LTP
    if call_buy_price is None:
        call_buy_price = call_ltp
    if put_buy_price is None:
        put_buy_price = put_ltp

    prices = (call_ltp, call_buy_price, put_ltp, put_buy_price)
    if all(price is not None for price in prices):
        gainloss = round(
            (float(call_ltp) - float(call_buy_price))
            + (float(put_ltp) - float(put_buy_price)),
            2,
        )
    else:
        gainloss = None

    # ------------------------------------------------------------------
    # Evaluate Decoupled FSM Strategy (Alpha) — mirrors master flow
    # ------------------------------------------------------------------
    curr_active = load_active_snapshot(filepath=THURSDAY_SNAPSHOT_FILE) or {}
    fsm_state = curr_active.get("alpha_fsm")
    if not fsm_state:
        entry_spot_fb = curr_active.get("entry_spot") or curr_active.get("nifty_open") or nifty_ltp
        ie_fb = compute_intrinsic_extrinsic(entry_spot_fb, call_strike, put_strike, call_buy_price, put_buy_price)
        fsm_state = init_fsm_state(
            call_strike=call_strike,
            put_strike=put_strike,
            call_buy_price=call_buy_price,
            put_buy_price=put_buy_price,
            entry_ts=_now_utc_ts(),
            moneyness=curr_active.get("moneyness") or ("ITM" if put_strike > call_strike else "OTM"),
            call_intrinsic=curr_active.get("call_intrinsic", ie_fb["call_intrinsic"]),
            call_extrinsic=curr_active.get("call_extrinsic", ie_fb["call_extrinsic"]),
            put_intrinsic=curr_active.get("put_intrinsic", ie_fb["put_intrinsic"]),
            put_extrinsic=curr_active.get("put_extrinsic", ie_fb["put_extrinsic"]),
            spread_width=curr_active.get("spread_width", ie_fb["spread_width"]),
        )

    days_to_expiry = max(0.1, (expiry_date - today).days)
    call_delta = estimate_option_delta(nifty_ltp, call_strike, days_to_expiry, is_call=True)
    put_delta = estimate_option_delta(nifty_ltp, put_strike, days_to_expiry, is_call=False)
    call_iv, put_iv = fetch_option_surface_iv(call_strike, put_strike, sqlite_dir=SQLITE_DIR)

    # Pivot-aware acceleration and counterfactual shadow tracking
    from common.pivot_calculator import get_or_calculate_daily_pivots
    from config import get_config_bool
    pivot_accel_enabled = get_config_bool("PIVOT_ACCEL_ENABLED", default=False)
    pivot_shadow_mode = get_config_bool("PIVOT_SHADOW_LOGGING", default=True)
    daily_pivots = None
    try:
        daily_pivots = get_or_calculate_daily_pivots()
    except Exception as piv_err:
        logger.warning("[Thursday Track] Could not calculate daily pivots: %s", piv_err)

    updated_fsm, fsm_events = evaluate_fsm_tick(
        fsm_state=fsm_state,
        current_call_ltp=call_ltp,
        current_put_ltp=put_ltp,
        current_ts=_now_utc_ts(),
        days_to_expiry=days_to_expiry,
        call_delta=call_delta,
        put_delta=put_delta,
        put_iv=put_iv,
        call_iv=call_iv,
        nifty_spot=nifty_ltp,
        daily_pivots=daily_pivots,
        pivot_accel_enabled=pivot_accel_enabled,
        pivot_shadow_mode=pivot_shadow_mode,
    )

    if fsm_events:
        for ev in fsm_events:
            logger.info("[Thursday Track] 🔔 FSM Event: %s", ev)
    if updated_fsm.get("pivot_shadow", {}).get("active"):
        ps = updated_fsm["pivot_shadow"]
        logger.info(
            "[Thursday Track] 🧭 [PIVOT SHADOW] Zone: %s | Leg: %s | Spot: %s | LiveStop: ₹%s | ShadowStop: ₹%s (Δ %s pts) | WouldExit: %s",
            ps.get("zone"),
            ps.get("leg"),
            ps.get("spot"),
            ps.get("live_trail_stop"),
            ps.get("shadow_trail_stop"),
            ps.get("delta_points"),
            ps.get("would_have_exited"),
        )
    update_active_fsm_state(updated_fsm, filepath=THURSDAY_SNAPSHOT_FILE)

    # Persist append-only counterfactual shadow exit events to SQLite
    if updated_fsm.get("pivot_shadow", {}).get("events"):
        try:
            from common.storage import insert_pivot_shadow_event
            for ev in updated_fsm["pivot_shadow"]["events"]:
                insert_pivot_shadow_event(db_path, {
                    "cycle_id": cycle_id,
                    "track": "3day_strategy",
                    "trade_date": today_str,
                    "timestamp": ev.get("exit_ts") or _now_utc_ts(),
                    "leg": ev.get("leg"),
                    "zone": ev.get("zone"),
                    "spot": ev.get("spot"),
                    "option_peak": ev.get("peak_ltp", 0.0),
                    "option_ltp": ev.get("exit_price", 0.0),
                    "live_trail_stop": ev.get("live_trailing_stop"),
                    "shadow_trail_stop": ev.get("trailing_stop"),
                    "delta_points": round((ev.get("trailing_stop") or 0.0) - (ev.get("live_trailing_stop") or 0.0), 2),
                    "shadow_exit_price": ev.get("exit_price", 0.0),
                    "shadow_realized_pnl": ev.get("realized_pnl", 0.0),
                    "live_fsm_status": ev.get("live_fsm_status", "ACTIVE"),
                    "exit_reason": ev.get("exit_reason"),
                })
        except Exception as e_sh_db:
            logger.debug("[Thursday Track] Failed to record pivot shadow event to SQLite: %s", e_sh_db)

    fsm_data = {
        "fsm_state": updated_fsm.get("state", "DUAL_LONG"),
        "fsm_call_status": updated_fsm.get("call_leg", {}).get("status", "ACTIVE"),
        "fsm_put_status": updated_fsm.get("put_leg", {}).get("status", "ACTIVE"),
        "fsm_call_exit_price": updated_fsm.get("call_leg", {}).get("exit_price"),
        "fsm_put_exit_price": updated_fsm.get("put_leg", {}).get("exit_price"),
        "fsm_realized_pnl": updated_fsm.get("realized_pnl_pts", 0.0),
        "fsm_unrealized_pnl": updated_fsm.get("unrealized_pnl_pts", 0.0),
        "fsm_total_gainloss": updated_fsm.get("total_gainloss", 0.0),
        "fsm_roi_pct": updated_fsm.get("roi_pct", 0.0),
    }

    # ------------------------------------------------------------------
    # Persist hourly record into Thursday SQLite DB
    # ------------------------------------------------------------------
    record = _build_record(
        cycle_id=cycle_id,
        expiry_file=expiry_file,
        nifty_open=nifty_open,
        nifty_ltp=nifty_ltp,
        nifty_prev_close=nifty_prev_close,
        put_strike=put_strike,
        put_ltp=put_ltp,
        call_strike=call_strike,
        call_ltp=call_ltp,
        call_buy_price=call_buy_price,
        put_buy_price=put_buy_price,
        gainloss=gainloss,
        fsm_data=fsm_data,
    )
    insert_record(db_path, record)

    # Sync latest LTP to unified active_strategies.json & MongoDB
    try:
        from common.unified_strategy_store import update_latest_ltp
        update_latest_ltp("3day_strategy", spot=nifty_ltp, call_ltp=call_ltp, put_ltp=put_ltp)
    except Exception as e_ltp:
        logger.debug("Failed to sync latest LTP to unified store: %s", e_ltp)

    # ------------------------------------------------------------------
    # Evaluate Peak-Profit High-Water Mark & Alert Trigger (labeled)
    # ------------------------------------------------------------------
    try:
        latest_snapshot = load_active_snapshot(filepath=THURSDAY_SNAPSHOT_FILE)
        is_first_entry_tick = is_first_run_of_week and (
            active_cycle is None or active_cycle.get("week_start_date") != today_str
        )
        peak_state, alert_sent, peak_msg = evaluate_peak_profit(
            snapshot=latest_snapshot,
            nifty_ltp=nifty_ltp,
            call_strike=call_strike,
            call_ltp=call_ltp,
            call_buy=call_buy_price,
            put_strike=put_strike,
            put_ltp=put_ltp,
            put_buy=put_buy_price,
            is_first_tick=is_first_entry_tick,
            dry_run=dry_run,
            fsm_state=updated_fsm.get("state"),
            fsm_total_gainloss=updated_fsm.get("total_gainloss"),
            snapshot_filepath=THURSDAY_SNAPSHOT_FILE,
            track_label=PEAK_TRACK_LABEL,
            defer_opening_window=True,
        )
        curr_pnl = calculate_effective_strangle_pnl(
            latest_snapshot, call_buy_price, call_ltp, put_buy_price, put_ltp
        )
        logger.info(
            "[Thursday Track PEAK MONITOR] %s (Current: %+0.2f%% / %+0.2f pts | Peak: %+0.2f%% / %+0.2f pts | Alerts Today: %d)",
            peak_msg,
            curr_pnl["combined_pnl_pct"],
            curr_pnl["combined_pnl_pts"],
            peak_state.get("peak_pnl_pct", 0.0),
            peak_state.get("peak_pnl_pts", 0.0),
            peak_state.get("alerts_sent_today", 0),
        )
    except Exception as peak_err:
        logger.warning("[Thursday Track] Failed to evaluate peak profit: %s", peak_err)

    # ------------------------------------------------------------------
    # Summary
    # ------------------------------------------------------------------
    logger.info("=" * 50)
    logger.info("[Thursday Track] Collection complete  %s", _now_ist().strftime("%Y-%m-%d %H:%M IST"))
    logger.info("  NIFTY LTP: %.2f  |  Open: %.2f", nifty_ltp, nifty_open)
    logger.info("  CALL %d  LTP=%s  BuyPrice=%s", call_strike, call_ltp, call_buy_price)
    logger.info("  PUT  %d  LTP=%s  BuyPrice=%s", put_strike, put_ltp, put_buy_price)
    logger.info("  [BASE STRATEGY] Strangle Gain/Loss: %s pts", gainloss)
    logger.info("  [ALPHA STRATEGY] State: %s | P&L: %.2f pts (ROI: %.2f%%)",
                updated_fsm.get("state"),
                updated_fsm.get("total_gainloss", 0.0),
                updated_fsm.get("roi_pct", 0.0))
    logger.info("=" * 50)
    return True


def _resolve_thursday_expiry(today: date) -> date:
    master_snap = load_active_snapshot(filepath=ACTIVE_SNAPSHOT_FILE)
    expiry_date = get_next_weekly_expiry(today)
    if master_snap and master_snap.get("expiry_date"):
        try:
            master_expiry = _parse_file_date(str(master_snap["expiry_date"]))
            if master_expiry >= today:
                return master_expiry
        except (TypeError, ValueError):
            pass
    return expiry_date


def run_delta_entry_tick(
    dry_run: bool = False,
    simulate_only: bool = False,
    execute_buy: Optional[bool] = None,
    force: bool = False,
    now_ist: Optional[datetime] = None,
    explicit_spot: Optional[float] = None,
    redis_client: Any = None,
    respect_poll_offset: bool = False,
    signals_db_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Run one 1-minute delta-neutral entry evaluation for Thursday 3-day track."""
    from common.delta_neutral_entry import run_cycle_delta_entry

    eff_now = (now_ist or _now_ist()).astimezone(IST)
    today_str = format_expiry_file(eff_now.date())
    return run_cycle_delta_entry(
        track_label="Thursday Track",
        strategy_name=STRATEGY_NAME_THURSDAY,
        cycle_id=f"CYCLE-THU-{today_str}",
        now_ist=eff_now,
        is_start_day_fn=is_thursday_strategy_start_day,
        resolve_expiry_fn=_resolve_thursday_expiry,
        build_db_path_fn=build_thursday_db_path,
        collect_once_fn=collect_once,
        load_snapshot_fn=lambda: load_active_snapshot(filepath=THURSDAY_SNAPSHOT_FILE),
        save_snapshot_fn=lambda snap: save_active_snapshot(snap, filepath=THURSDAY_SNAPSHOT_FILE),
        init_db_fn=init_db,
        insert_buy_snapshot_fn=insert_buy_snapshot,
        check_holiday_fn=check_nse_holiday,
        dry_run_no_alerts=dry_run,
        simulate_only=simulate_only,
        execute_buy=execute_buy,
        force=force,
        explicit_spot=explicit_spot,
        redis_client=redis_client,
        respect_poll_offset=respect_poll_offset,
        signals_db_dir=signals_db_dir,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect NIFTY50 options data for Thursday 3-day track")
    parser.add_argument("--force-static", action="store_true", help="Bypass AI strike selection; use static rule")
    parser.add_argument("--force-entry", action="store_true", help="Bypass Smart Entry Gate deferral")
    parser.add_argument("--dry-run", action="store_true", help="Do not dispatch external alerts")
    parser.add_argument("--force", action="store_true", help="Run delta-entry outside window/start-day")
    parser.add_argument(
        "--execute-buy",
        "--live-buy",
        dest="execute_buy",
        action="store_true",
        default=None,
        help="Execute live paired MARKET BUY orders for fresh Thursday cycle",
    )
    parser.add_argument(
        "--no-execute-buy",
        dest="execute_buy",
        action="store_false",
        help="Disable live paired MARKET BUY orders even if LIVE_BUY_TRIGGER_THURSDAY=true",
    )
    parser.add_argument(
        "--delta-entry",
        action="store_true",
        help="Run 1-minute delta-neutral ITM1 entry check from signals_data_<YYYY>_<MM>.db",
    )
    parser.add_argument(
        "--simulate",
        action="store_true",
        help="With --delta-entry: evaluate delta condition only without writing DB or placing orders",
    )
    parser.add_argument(
        "--monitor-only",
        action="store_true",
        help="Monitor/collect existing active cycle only; skip fresh entry and midweek fallback",
    )
    args = parser.parse_args()

    if args.delta_entry:
        import json as _json
        res = run_delta_entry_tick(
            dry_run=args.dry_run,
            simulate_only=args.simulate,
            execute_buy=args.execute_buy,
            force=args.force,
            respect_poll_offset=True,
        )
        print(_json.dumps(res, indent=2, default=str))
        return 0

    from config import DELTA_NEUTRAL_ENTRY_ENABLED, get_config_bool
    delta_mode = get_config_bool("DELTA_NEUTRAL_ENTRY_ENABLED", DELTA_NEUTRAL_ENTRY_ENABLED)
    monitor_only = bool(args.monitor_only or (delta_mode and not args.force_entry))

    ok = collect_once(
        force_static=args.force_static,
        force_entry=args.force_entry,
        dry_run=args.dry_run,
        execute_buy=args.execute_buy,
        monitor_only=monitor_only,
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
