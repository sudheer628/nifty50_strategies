"""
Broker-agnostic Delta-Neutral ITM1 entry evaluator for Tuesday and Thursday cycles.

Reads live NIFTY50 spot and option-chain Greeks from the read-only SQLite
signals DB (`/home/ubuntu/sqlite/signals_data_<YYYY>_<MM>.db`), computes fixed
ITM1 strikes (`CE < spot < PE`), and checks whether:
    |ce_delta + pe_delta| <= delta_threshold (default 0.02)
within the configured IST entry window (default 09:30-10:45 IST).
"""

from __future__ import annotations

from datetime import datetime, time as dtime
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Callable, Dict, Optional, Tuple

from common.calendar_utils import check_nse_holiday
from common.entry_order_manager import (
    DUPLICATE_BLOCKING_ENTRY_STATUSES,
    TERMINAL_ENTRY_ABORT_STATUSES,
)
from common.expiry import format_expiry_file, itm1_strikes
from config import (
    DELTA_ENTRY_END_IST,
    DELTA_ENTRY_POLL_OFFSET_SEC,
    DELTA_ENTRY_START_IST,
    DELTA_ENTRY_THRESHOLD,
    DELTA_SIGNALS_MAX_AGE_SEC,
    ITM1_STRIKE_STEP,
    SQLITE_DIR,
    get_config_bool,
    get_config_flag,
    get_config_float,
    get_config_int,
    get_redis_client,
    logger,
)


def parse_hhmm(value: str) -> dtime:
    """Parse 'HH:MM' IST string into datetime.time."""
    parts = str(value or "").strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid HH:MM time {value!r}")
    return dtime(hour=int(parts[0]), minute=int(parts[1]))


def is_within_delta_window_ist(
    now_ist: datetime,
    start_ist: str = DELTA_ENTRY_START_IST,
    end_ist: str = DELTA_ENTRY_END_IST,
) -> bool:
    """Return True if now_ist (Mon-Fri) falls inside [start_ist, end_ist] inclusive by minute."""
    if now_ist.weekday() >= 5:
        return False
    hm = dtime(now_ist.hour, now_ist.minute)
    return parse_hhmm(start_ist) <= hm <= parse_hhmm(end_ist)


def is_past_delta_cutoff_ist(
    now_ist: datetime,
    end_ist: str = DELTA_ENTRY_END_IST,
) -> bool:
    """Return True if now_ist on a weekday is strictly past the delta entry window cutoff."""
    if now_ist.weekday() >= 5:
        return False
    hm = dtime(now_ist.hour, now_ist.minute)
    return hm > parse_hhmm(end_ist)


def resolve_signals_db_dir(sqlite_dir: Optional[str] = None) -> str:
    """Return parent sqlite directory containing signals_data_YYYY_MM.db."""
    env_dir = (os.getenv("DELTA_SIGNALS_DB_DIR") or "").strip()
    if env_dir:
        return env_dir
    base = str(sqlite_dir or SQLITE_DIR).rstrip("/\\")
    if os.path.basename(base) == "strategies":
        return os.path.dirname(base)
    return base or "/home/ubuntu/sqlite"


def get_delta_entry_settings(redis_client=None) -> Dict[str, Any]:
    """Resolve delta-neutral entry configuration (Redis -> .env -> config default)."""
    return {
        "enabled": get_config_bool(
            "DELTA_NEUTRAL_ENTRY_ENABLED",
            DELTA_NEUTRAL_ENTRY_ENABLED_DEFAULT(),
            redis_client=redis_client,
        ),
        "start_ist": str(
            get_config_flag("DELTA_ENTRY_START_IST", DELTA_ENTRY_START_IST, redis_client=redis_client)
            or DELTA_ENTRY_START_IST
        ),
        "end_ist": str(
            get_config_flag("DELTA_ENTRY_END_IST", DELTA_ENTRY_END_IST, redis_client=redis_client)
            or DELTA_ENTRY_END_IST
        ),
        "threshold": get_config_float(
            "DELTA_ENTRY_THRESHOLD",
            DELTA_ENTRY_THRESHOLD,
            redis_client=redis_client,
            min_value=0.0,
        ),
        "max_age_seconds": get_config_int(
            "DELTA_SIGNALS_MAX_AGE_SEC",
            DELTA_SIGNALS_MAX_AGE_SEC,
            redis_client=redis_client,
            min_value=1,
        ),
        "poll_offset_seconds": get_config_int(
            "DELTA_ENTRY_POLL_OFFSET_SEC",
            DELTA_ENTRY_POLL_OFFSET_SEC,
            redis_client=redis_client,
            min_value=0,
        ),
        "strike_step": int(ITM1_STRIKE_STEP),
        "signals_db_dir": resolve_signals_db_dir(),
    }


def DELTA_NEUTRAL_ENTRY_ENABLED_DEFAULT() -> bool:
    from config import DELTA_NEUTRAL_ENTRY_ENABLED
    return bool(DELTA_NEUTRAL_ENTRY_ENABLED)


def _lookup_surface_leg(surface: Dict[str, Any], strike: int, right: str) -> Optional[Dict[str, Any]]:
    for key in (str(int(strike)), f"{float(strike):.1f}", f"{float(strike)}"):
        node = surface.get(key)
        if isinstance(node, dict):
            leg = node.get(right.upper())
            if isinstance(leg, dict):
                return leg
    return None


def read_itm1_delta_snapshot(
    *,
    now_ist: datetime,
    signals_db_dir: Optional[str] = None,
    max_age_seconds: int = DELTA_SIGNALS_MAX_AGE_SEC,
    strike_step: int = ITM1_STRIKE_STEP,
    explicit_spot: Optional[float] = None,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """
    Read latest NIFTY50 signal row read-only from `signals_data_<YYYY>_<MM>.db`
    if fresh (`age <= max_age_seconds`), compute ITM1 strikes, and extract CE/PE deltas.

    Returns:
        (snapshot_dict_or_None, status_reason)
    """
    base_dir = resolve_signals_db_dir(signals_db_dir) if signals_db_dir else resolve_signals_db_dir()
    db_path = Path(base_dir) / f"signals_data_{now_ist:%Y_%m}.db"
    if not db_path.exists():
        return None, f"signals_db_missing:{db_path.name}"

    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        conn.execute("PRAGMA query_only = ON")
        row = conn.execute(
            "SELECT ts, price, data FROM market_data WHERE pk = 'INDEX#NIFTY50' ORDER BY ts DESC LIMIT 1"
        ).fetchone()
    except Exception as exc:
        logger.warning("[DELTA-ENTRY] Signals DB read error (%s): %s", db_path, exc)
        return None, f"signals_db_error:{type(exc).__name__}"
    finally:
        if conn is not None:
            conn.close()

    if not row:
        return None, "signals_db_empty"

    row_ts = int(row[0] or 0)
    age_sec = now_ist.timestamp() - row_ts
    if age_sec > max_age_seconds:
        return None, f"signals_db_stale:{age_sec:.1f}s>{max_age_seconds}s"
    if age_sec < -60:
        return None, f"signals_db_future_ts:{age_sec:.1f}s"

    try:
        payload = json.loads(row[2]) if row[2] else {}
    except Exception as exc:
        return None, f"signals_db_bad_json:{exc}"

    spot = float(explicit_spot) if explicit_spot is not None else float(payload.get("price") or row[1] or 0.0)
    if spot <= 0:
        return None, "signals_db_invalid_spot"

    put_strike, call_strike = itm1_strikes(spot, step=strike_step)
    if not (call_strike < spot < put_strike):
        return None, f"itm1_sanity_failed:{call_strike}<{spot}<{put_strike}"

    surface = payload.get("option_chain_surface") or {}
    if isinstance(surface, str):
        try:
            surface = json.loads(surface)
        except Exception:
            surface = {}
    if not isinstance(surface, dict) or not surface:
        return None, "signals_db_no_surface"

    ce_leg = _lookup_surface_leg(surface, call_strike, "CALL")
    pe_leg = _lookup_surface_leg(surface, put_strike, "PUT")
    if not ce_leg or not pe_leg:
        return None, f"signals_db_missing_strike:{call_strike}CE/{put_strike}PE"

    try:
        ce_delta = float(ce_leg["delta"]) if ce_leg.get("delta") is not None else None
        pe_delta = float(pe_leg["delta"]) if pe_leg.get("delta") is not None else None
        ce_ltp = float(ce_leg.get("ltp") or 0.0)
        pe_ltp = float(pe_leg.get("ltp") or 0.0)
    except (TypeError, ValueError):
        return None, "signals_db_invalid_leg_numbers"

    if ce_delta is None or pe_delta is None or ce_ltp <= 0 or pe_ltp <= 0:
        return None, "signals_db_incomplete_greeks_or_ltp"

    delta_sum = round(ce_delta + pe_delta, 6)
    return {
        "source": f"signals_db(age={age_sec:.1f}s)",
        "spot_ltp": spot,
        "spot_open": float(payload.get("open") or payload.get("nifty_open") or spot),
        "spot_prev_close": float(payload.get("prev_close") or payload.get("nifty_previous_close") or spot),
        "call_strike": int(call_strike),
        "put_strike": int(put_strike),
        "call_delta": ce_delta,
        "put_delta": pe_delta,
        "delta_sum": delta_sum,
        "call_ltp": ce_ltp,
        "put_ltp": pe_ltp,
        "call_iv": ce_leg.get("implied_volatility"),
        "put_iv": pe_leg.get("implied_volatility"),
        "row_ts": row_ts,
        "age_seconds": round(age_sec, 1),
    }, "ok"


def evaluate_delta_neutral_trigger(
    delta_sum: float,
    threshold: float = DELTA_ENTRY_THRESHOLD,
) -> Tuple[bool, float]:
    """Return (triggered, abs_delta_sum) using <= threshold (+ 1e-12 float tolerance)."""
    abs_val = abs(float(delta_sum))
    return abs_val <= float(threshold) + 1e-12, abs_val


def _is_redis_holiday(redis_client=None) -> bool:
    r = redis_client
    if r is None:
        try:
            r = get_redis_client()
        except Exception:
            r = None
    if r is None:
        return False
    try:
        val = r.get("is_market_holiday")
        if isinstance(val, bytes):
            val = val.decode("utf-8", "replace")
        return str(val or "").strip().lower() == "yes"
    except Exception:
        return False


def _sqlite_existing_entry_status(db_path: str, strategy_name: str, week_start_str: str) -> Optional[str]:
    if not db_path or db_path == ":memory:" or not os.path.exists(db_path):
        return None
    try:
        conn = sqlite3.connect(db_path, timeout=5.0)
        try:
            row = conn.execute(
                "SELECT entry_status FROM strategy_buy_snapshots "
                "WHERE strategy_name = ? AND week_start_date = ? LIMIT 1",
                (strategy_name, week_start_str),
            ).fetchone()
            return str(row[0]) if row and row[0] is not None else None
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("[DELTA-ENTRY] SQLite quick check failed (%s): %s", db_path, exc)
        return None


def run_cycle_delta_entry(
    *,
    track_label: str,
    strategy_name: str,
    cycle_id: str,
    now_ist: datetime,
    is_start_day_fn: Callable[[Any], bool],
    resolve_expiry_fn: Callable[[Any], Any],
    build_db_path_fn: Callable[[str, str], str],
    collect_once_fn: Callable[..., bool],
    load_snapshot_fn: Callable[[], dict],
    save_snapshot_fn: Callable[[dict], None],
    init_db_fn: Callable[[str], None],
    insert_buy_snapshot_fn: Callable[[str, dict], None],
    check_holiday_fn: Callable[[Any], bool] = check_nse_holiday,
    dry_run_no_alerts: bool = False,
    simulate_only: bool = False,
    execute_buy: Optional[bool] = None,
    force: bool = False,
    explicit_spot: Optional[float] = None,
    redis_client=None,
    respect_poll_offset: bool = False,
    signals_db_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Shared 1-minute delta-neutral cycle entry evaluator for Tuesday and Thursday tracks.

    Executes up to one entry per cycle during the configured IST window (default 09:30-10:45 IST)
    when ITM1 |ce_delta + pe_delta| <= threshold (default 0.02). If never matched by cutoff, closes
    the cycle for the week as SKIPPED_DELTA_WINDOW so mid-week fallback cannot fire.
    """
    today = now_ist.date()
    today_str = format_expiry_file(today)

    if check_holiday_fn(today) or _is_redis_holiday(redis_client=redis_client):
        logger.info("[%s][DELTA-ENTRY] Market holiday or weekend (%s); skipping.", track_label, today)
        return {"status": "SKIPPED_HOLIDAY", "entered": False, "date": today_str}

    if not force and not is_start_day_fn(today):
        return {"status": "NOT_START_DAY", "entered": False, "date": today_str}

    # Fast local duplicate-entry barrier (zero broker or signals DB queries once entered/closed)
    active = load_snapshot_fn() or {}
    if active and active.get("week_start_date") == today_str:
        if active.get("status") == "closed":
            return {
                "status": "ALREADY_CLOSED_TODAY",
                "entered": active.get("entry_status") in ("FILLED", "PAPER_ENTRY", "COMPLETED"),
                "entry_status": active.get("entry_status"),
            }
        entry_st = str(active.get("entry_status") or "").upper()
        if entry_st in ("FILLED", "PAPER_ENTRY", "COMPLETED"):
            return {"status": "ALREADY_ENTERED_TODAY", "entered": True, "entry_status": entry_st}
        if entry_st != "PREFLIGHT_FAILED" and (
            entry_st in TERMINAL_ENTRY_ABORT_STATUSES or (entry_st and entry_st not in ("FILLED", "PAPER_ENTRY"))
        ):
            return {"status": "ALREADY_ABORTED_TODAY", "entered": False, "entry_status": entry_st}

    expiry_date = resolve_expiry_fn(today)
    expiry_file = format_expiry_file(expiry_date)
    expected_db_path = build_db_path_fn(today_str, expiry_file)
    db_entry_st = _sqlite_existing_entry_status(expected_db_path, strategy_name, today_str)
    if db_entry_st:
        db_up = db_entry_st.upper()
        if db_up in ("FILLED", "PAPER_ENTRY", "COMPLETED"):
            return {"status": "ALREADY_ENTERED_TODAY", "entered": True, "entry_status": db_up}
        if db_up != "PREFLIGHT_FAILED" and db_up in DUPLICATE_BLOCKING_ENTRY_STATUSES:
            return {"status": "ALREADY_ABORTED_TODAY", "entered": False, "entry_status": db_up}

    settings = get_delta_entry_settings(redis_client=redis_client)
    start_ist = settings["start_ist"]
    end_ist = settings["end_ist"]
    threshold = float(settings["threshold"])
    max_age_sec = int(settings["max_age_seconds"])
    poll_offset_sec = int(settings["poll_offset_seconds"])
    eff_signals_dir = signals_db_dir or settings["signals_db_dir"]

    if not force:
        hm = dtime(now_ist.hour, now_ist.minute)
        if hm < parse_hhmm(start_ist):
            return {"status": "BEFORE_WINDOW", "entered": False, "window": f"{start_ist}-{end_ist}"}

        if is_past_delta_cutoff_ist(now_ist, end_ist):
            if not simulate_only:
                init_db_fn(expected_db_path)
                closed_snapshot = {
                    "strategy_name": strategy_name,
                    "cycle_id": cycle_id,
                    "week_start_date": today_str,
                    "expiry_date": expiry_file,
                    "entry_spot": None,
                    "call_strike": None,
                    "put_strike": None,
                    "call_buy_price": None,
                    "put_buy_price": None,
                    "entry_status": "SKIPPED_DELTA_WINDOW",
                    "status": "closed",
                    "captured_at": int(now_ist.timestamp()),
                    "selection_mode": "ITM1_DELTA_NEUTRAL",
                    "selection_rationale": (
                        f"Delta-neutral condition |ce+pe| <= {threshold:.2f} did not trigger "
                        f"within {start_ist}-{end_ist} IST; cycle skipped."
                    ),
                    "alpha_fsm": None,
                }
                save_snapshot_fn(closed_snapshot)
                insert_buy_snapshot_fn(expected_db_path, closed_snapshot)
            logger.info(
                "[%s][DELTA-ENTRY] Window %s-%s IST ended without delta match; marked SKIPPED_DELTA_WINDOW.",
                track_label, start_ist, end_ist,
            )
            return {"status": "SKIPPED_DELTA_WINDOW", "entered": False, "cycle_id": cycle_id}

    if respect_poll_offset and poll_offset_sec > 0 and explicit_spot is None and not force:
        if now_ist.second < poll_offset_sec:
            time.sleep(poll_offset_sec - now_ist.second)
            now_ist = datetime.now(now_ist.tzinfo)

    delta_snap, db_status = read_itm1_delta_snapshot(
        now_ist=now_ist,
        signals_db_dir=eff_signals_dir,
        max_age_seconds=max_age_sec,
        strike_step=int(settings["strike_step"]),
        explicit_spot=explicit_spot,
    )
    if delta_snap is None:
        logger.info("[%s][DELTA-ENTRY] tick=%s | SKIP_STALE_SIGNALS | %s", track_label, now_ist.strftime("%H:%M:%S"), db_status)
        return {"status": "SKIP_STALE_SIGNALS", "entered": False, "reason": db_status}

    delta_sum = float(delta_snap["delta_sum"])
    triggered, abs_delta = evaluate_delta_neutral_trigger(delta_sum, threshold=threshold)
    decision = "TRIGGER_ENTRY" if triggered else "SKIP_DELTA_OUT_OF_RANGE"

    logger.info(
        "[%s][DELTA-ENTRY] tick=%s | %s | spot=%.2f | CE=%d(d=%+.4f) | PE=%d(d=%+.4f) | sum=%+.4f (|sum|=%.4f <= %.4f) | %s",
        track_label,
        now_ist.strftime("%H:%M:%S"),
        delta_snap["source"],
        delta_snap["spot_ltp"],
        delta_snap["call_strike"],
        delta_snap["call_delta"],
        delta_snap["put_strike"],
        delta_snap["put_delta"],
        delta_sum,
        abs_delta,
        threshold,
        decision,
    )

    result: Dict[str, Any] = {
        "timestamp_ist": now_ist.isoformat(),
        "track": track_label,
        "decision": decision,
        "threshold": threshold,
        **delta_snap,
    }

    if not triggered:
        result["status"] = "SKIP_DELTA_OUT_OF_RANGE"
        result["entered"] = False
        return result

    if simulate_only:
        result["status"] = "DRY_RUN_TRIGGERED"
        result["entered"] = False
        return result

    ok = collect_once_fn(
        force_entry=True,
        dry_run=dry_run_no_alerts,
        execute_buy=execute_buy,
        delta_snapshot=delta_snap,
    )
    post_snap = load_snapshot_fn() or {}
    final_entry_status = str(post_snap.get("entry_status") or ("FILLED" if ok else "FAILED"))
    result["status"] = final_entry_status
    result["entered"] = bool(ok and final_entry_status in ("FILLED", "PAPER_ENTRY", "COMPLETED"))
    return result
