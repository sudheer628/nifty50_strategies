#!/usr/bin/env python3
"""
Kotak Neo NIFTY50 Delta-Neutral ITM Paired BUY Script.

Runs every minute during the 09:30-10:45 IST Monday-Friday window
(expiry days and holidays are skipped via Redis):
  1. Checks STOP kill switch, holiday/expiry Redis flags, and daily SQLite guard.
  2. Reads NIFTY50 spot LTP and ITM1 CE/PE option chain deltas from the signals
     SQLite DB (read-only, max age 90s). If the row is stale/absent the minute is
     SKIPPED (same data as the research); the Kotak Black-Scholes fallback is
     used only when allow_bs_fallback is true.
  3. Computes fresh ITM1 strikes every minute (common.expiry.itm1_strikes):
       CE = strike just BELOW spot, PE = strike just ABOVE spot
     for the nearest weekly expiry.
  4. When -delta_threshold <= (ce_delta + pe_delta) <= +delta_threshold, submits
     paired LIMIT BUY orders (marketable buffer above ask/LTP) for CE and PE
     on Kotak Neo under broker_execution_lock("kotak"), polls until fill timeout,
     and atomically rolls back any orphaned leg.
  5. Persists at most one live entry per day in SQLite and stops for the day.
     On a full fill the row is marked FILLED with fill prices + instrument tokens;
     the separate exit script (kotak_delta_neutral_exit.py) takes over from there.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from config import NIFTY_LOT_SIZE, get_config_int, get_redis_client, logger

IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_CONFIG_PATH = REPO_ROOT / "scripts" / "kotak_delta_neutral_config.yaml"
TICK_SIZE = 0.05
ACTIVE_ORDER_STATUSES = (
    "complete", "completed", "filled", "open", "submitted",
    "trigger pending", "trigger_pending", "pending",
)
FILLED_STATUSES = ("complete", "completed", "filled")
REJECTED_OR_CANCELLED_STATUSES = ("cancelled", "canceled", "rejected", "expired")
# Hand-off columns read by kotak_delta_neutral_exit.py (added with safe ALTER TABLE).
EXTRA_ENTRY_COLUMNS = (
    ("call_token", "TEXT"),
    ("put_token", "TEXT"),
    ("call_avg_price", "REAL"),
    ("put_avg_price", "REAL"),
    ("filled_at_ist", "TEXT"),
    ("exit_owner", "TEXT"),
)
LIVE_LOCK_STATUSES = ("PENDING_SUBMIT", "FILLED", "ROLLED_BACK", "UNWIND_FAILED", "CANCELLED_UNFILLED")


@dataclass(frozen=True)
class DeltaNeutralConfig:
    """Validated runtime settings loaded from YAML config."""

    window_start_ist: str = "09:30"
    window_end_ist: str = "10:45"
    poll_offset_seconds: int = 15
    allowed_weekdays: tuple[int, ...] = (0, 1, 2, 3, 4)
    strike_step: int = 50
    delta_threshold: float = 0.02
    lots: int = 1
    product: str = "NRML"
    limit_price_buffer_pct: float = 1.0
    fill_timeout_seconds: float = 15.0
    fill_poll_interval_seconds: float = 1.5
    order_tag: str = "KDN-BUY"
    dry_run: bool = True
    skip_expiry_day: bool = True
    allow_bs_fallback: bool = False
    kill_switch_file: str = "STOP"
    signals_db_dir: str = "/home/ubuntu/sqlite"
    signals_max_age_seconds: int = 180
    state_db_path: str = "/home/ubuntu/sqlite/strategies/kotak_delta_neutral.db"
    log_dir: str = "/home/ubuntu/logs"


def _parse_scalar(raw_val: str) -> Any:
    val = raw_val.strip()
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(item) for item in inner.split(",")]
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        return val[1:-1]
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "none", "~"):
        return None
    try:
        return int(val)
    except ValueError:
        pass
    try:
        return float(val)
    except ValueError:
        return val


def _fallback_parse_flat_yaml(text: str) -> dict[str, Any]:
    """Parse flat key: value YAML documents when PyYAML is not installed."""
    parsed: dict[str, Any] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        in_quote = False
        quote_char = ""
        comment_idx = -1
        for idx, ch in enumerate(stripped):
            if ch in ('"', "'") and (idx == 0 or stripped[idx - 1] != "\\"):
                if not in_quote:
                    in_quote = True
                    quote_char = ch
                elif quote_char == ch:
                    in_quote = False
            elif ch == "#" and not in_quote and (idx == 0 or stripped[idx - 1].isspace()):
                comment_idx = idx
                break
        if comment_idx != -1:
            stripped = stripped[:comment_idx].strip()
        if ":" not in stripped:
            continue
        key, raw_val = stripped.split(":", 1)
        parsed[key.strip()] = _parse_scalar(raw_val)
    return parsed


def load_config(config_path: Path | None = None) -> DeltaNeutralConfig:
    """Load YAML configuration, falling back to REPO_ROOT/config.yaml then script config."""
    candidates: list[Path] = []
    if config_path is not None:
        candidates.append(config_path)
    else:
        root_cfg = REPO_ROOT / "config.yaml"
        if root_cfg.exists():
            candidates.append(root_cfg)
        candidates.append(DEFAULT_CONFIG_PATH)

    selected = next((p for p in candidates if p.exists()), None)
    raw: dict[str, Any] = {}
    if selected is not None:
        text = selected.read_text(encoding="utf-8")
        try:
            import yaml
            loaded = yaml.safe_load(text) or {}
            if isinstance(loaded, dict):
                raw = loaded
        except ImportError:
            raw = _fallback_parse_flat_yaml(text)

    dry_raw = raw.get("DRY_RUN", raw.get("dry_run", True))
    dry_run = bool(dry_raw) if isinstance(dry_raw, bool) else str(dry_raw).strip().lower() != "false"
    product = str(raw.get("product", "NRML")).strip().upper()
    if product not in ("NRML", "MIS"):
        raise ValueError(f"Unsupported Kotak product {product!r}; expected 'NRML' or 'MIS'")
    raw_days = raw.get("allowed_weekdays", [0, 1, 2, 3, 4])
    if isinstance(raw_days, (list, tuple)):
        allowed_weekdays = tuple(int(d) for d in raw_days)
    elif isinstance(raw_days, int):
        allowed_weekdays = (int(raw_days),)
    else:
        allowed_weekdays = tuple(int(x.strip()) for x in str(raw_days).split(",") if x.strip())

    return DeltaNeutralConfig(
        window_start_ist=str(raw.get("window_start_ist", "09:30")),
        window_end_ist=str(raw.get("window_end_ist", "10:45")),
        poll_offset_seconds=int(raw.get("poll_offset_seconds", 15)),
        allowed_weekdays=allowed_weekdays,
        strike_step=int(raw.get("strike_step", 50)),
        delta_threshold=float(raw.get("delta_threshold", 0.02)),
        lots=int(raw.get("lots", 1)),
        product=product,
        limit_price_buffer_pct=float(raw.get("limit_price_buffer_pct", 1.0)),
        fill_timeout_seconds=float(raw.get("fill_timeout_seconds", 15.0)),
        fill_poll_interval_seconds=float(raw.get("fill_poll_interval_seconds", 1.5)),
        order_tag=str(raw.get("order_tag", "KDN-BUY")),
        dry_run=dry_run,
        skip_expiry_day=bool(raw.get("skip_expiry_day", True)),
        allow_bs_fallback=bool(raw.get("allow_bs_fallback", False)),
        kill_switch_file=str(raw.get("kill_switch_file", "STOP")),
        signals_db_dir=str(raw.get("signals_db_dir", "/home/ubuntu/sqlite")),
        signals_max_age_seconds=int(raw.get("signals_max_age_seconds", 180)),
        state_db_path=str(raw.get("state_db_path", "/home/ubuntu/sqlite/strategies/kotak_delta_neutral.db")),
        log_dir=str(raw.get("log_dir", "/home/ubuntu/logs")),
    )


def _setup_daily_file_logger(log_dir_str: str, now_ist: datetime) -> logging.Logger:
    """Attach a daily rotating log file handler (falling back to REPO_ROOT/logs locally)."""
    day_logger = logging.getLogger("kotak_delta_neutral")
    day_logger.setLevel(logging.INFO)
    day_logger.propagate = False

    candidate_dir = Path(log_dir_str)
    if not candidate_dir.exists() and log_dir_str.startswith("/home/ubuntu"):
        candidate_dir = REPO_ROOT / "logs"
    candidate_dir.mkdir(parents=True, exist_ok=True)
    log_path = candidate_dir / f"kotak_delta_neutral_{now_ist:%Y-%m-%d}.log"

    if not any(isinstance(h, logging.FileHandler) and Path(h.baseFilename) == log_path for h in day_logger.handlers):
        for h in list(day_logger.handlers):
            if isinstance(h, logging.FileHandler):
                h.close()
                day_logger.removeHandler(h)
        fmt = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setFormatter(fmt)
        day_logger.addHandler(fh)
        if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in day_logger.handlers):
            sh = logging.StreamHandler()
            sh.setFormatter(fmt)
            day_logger.addHandler(sh)
    return day_logger


def _parse_hhmm(value: str) -> dtime:
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid HH:MM time {value!r}")
    return dtime(hour=int(parts[0]), minute=int(parts[1]))


def is_within_window_ist(now_ist: datetime, cfg: DeltaNeutralConfig) -> bool:
    """Return True on Mon-Fri inside [window_start_ist, window_end_ist] (minute-inclusive)."""
    if now_ist.weekday() >= 5:
        return False
    hm = dtime(now_ist.hour, now_ist.minute)
    return _parse_hhmm(cfg.window_start_ist) <= hm <= _parse_hhmm(cfg.window_end_ist)


def select_itm1_strikes(spot_ltp: float, *, strike_step: int = 50) -> tuple[int, int, int]:
    """Return (atm_strike, ce_strike, pe_strike) for the ITM1 pair.

    CE = nearest strike strictly BELOW spot, PE = nearest strike strictly ABOVE spot.
    Example (spot 25963, step 50): ATM 25950, CE 25950, PE 26000.

    NOTE: common.expiry.itm1_strikes returns (put, call) - unpacked explicitly here
    so the two can never be swapped by a caller.
    """
    from common.expiry import itm1_strikes

    if spot_ltp <= 0 or strike_step <= 0:
        raise ValueError(f"Invalid inputs: spot={spot_ltp}, step={strike_step}")
    put_strike, call_strike = itm1_strikes(spot_ltp, step=strike_step)
    if not (call_strike < spot_ltp < put_strike):
        raise ValueError(f"ITM1 sanity check failed: CE={call_strike} spot={spot_ltp} PE={put_strike}")
    units = (Decimal(str(spot_ltp)) / Decimal(strike_step)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    atm = int(units) * strike_step
    return atm, int(call_strike), int(put_strike)


def round_up_to_tick(price: float, tick: float = TICK_SIZE) -> float:
    """Round buy limit price upward to the nearest valid NSE tick (0.05)."""
    if price <= 0:
        return tick
    raw = Decimal(str(price))
    step = Decimal(str(tick))
    ticks = (raw / step).to_integral_value(rounding="ROUND_CEILING")
    return float(max(step, ticks * step))


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_option_price_r0(spot: float, strike: float, t_years: float, sigma: float, option_type: str) -> float:
    """Black-Scholes European option price with risk-free rate r = 0."""
    opt = option_type.upper()
    if t_years <= 0 or sigma <= 0 or spot <= 0 or strike <= 0:
        return max(0.0, spot - strike) if opt == "CE" else max(0.0, strike - spot)
    sqrt_t = math.sqrt(t_years)
    d1 = (math.log(spot / strike) + 0.5 * sigma * sigma * t_years) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    if opt == "CE":
        return max(0.0, spot * _norm_cdf(d1) - strike * _norm_cdf(d2))
    return max(0.0, strike * _norm_cdf(-d2) - spot * _norm_cdf(-d1))


def bs_delta_r0(spot: float, strike: float, t_years: float, sigma: float, option_type: str) -> float:
    """Black-Scholes option delta with r = 0 (CE in [0, 1], PE in [-1, 0])."""
    if t_years <= 0 or sigma <= 0 or spot <= 0 or strike <= 0:
        raise ValueError("Positive spot, strike, time-to-expiry, and sigma required for Black-Scholes delta")
    sqrt_t = math.sqrt(t_years)
    d1 = (math.log(spot / strike) + 0.5 * sigma * sigma * t_years) / (sigma * sqrt_t)
    cdf_d1 = _norm_cdf(d1)
    if option_type.upper() == "CE":
        return round(cdf_d1, 6)
    return round(cdf_d1 - 1.0, 6)


def implied_volatility_r0(
    option_price: float,
    spot: float,
    strike: float,
    t_years: float,
    option_type: str,
    *,
    max_iterations: int = 50,
    tolerance: float = 1e-4,
) -> float | None:
    """Solve annualized IV decimal sigma from option price at r = 0 via bounded bisection."""
    if option_price <= 0 or spot <= 0 or strike <= 0 or t_years <= 0:
        return None
    opt = option_type.upper()
    intrinsic = max(0.0, spot - strike) if opt == "CE" else max(0.0, strike - spot)
    if option_price < intrinsic:
        return None

    low, high = 0.001, 4.0
    if option_price <= bs_option_price_r0(spot, strike, t_years, low, opt):
        return low
    if option_price >= bs_option_price_r0(spot, strike, t_years, high, opt):
        return high

    for _ in range(max_iterations):
        mid = 0.5 * (low + high)
        price_mid = bs_option_price_r0(spot, strike, t_years, mid, opt)
        diff = price_mid - option_price
        if abs(diff) <= tolerance:
            return mid
        if diff > 0:
            high = mid
        else:
            low = mid
    return 0.5 * (low + high)


def compute_delta_from_price(
    option_price: float,
    spot: float,
    strike: float,
    expiry_date: date,
    now_ist: datetime,
    option_type: str,
) -> tuple[float | None, float | None]:
    """Solve IV (r=0) and Black-Scholes delta from market option price."""
    expiry_close = datetime.combine(expiry_date, dtime(15, 30), tzinfo=IST)
    t_years = max((expiry_close - now_ist).total_seconds(), 60.0) / (365.0 * 24.0 * 3600.0)
    sigma = implied_volatility_r0(option_price, spot, strike, t_years, option_type)
    if sigma is None:
        return None, None
    return bs_delta_r0(spot, strike, t_years, sigma, option_type), sigma


def _read_redis_str(redis_client: Any, key: str) -> str | None:
    if redis_client is None:
        return None
    try:
        val = redis_client.get(key)
        if isinstance(val, bytes):
            val = val.decode("utf-8", "replace")
        return str(val).strip() if val is not None else None
    except Exception:
        return None


def resolve_skip_reason(now_ist: datetime, cfg: DeltaNeutralConfig, redis_client: Any = None) -> str | None:
    """Return skip reason for kill switch, weekend, market holiday, or expiry day."""
    kill_path = Path(cfg.kill_switch_file)
    if not kill_path.is_absolute():
        kill_path = REPO_ROOT / kill_path
    if kill_path.exists():
        return f"Kill switch file exists: {kill_path}"

    from common.calendar_utils import check_nse_holiday

    if now_ist.weekday() >= 5 or check_nse_holiday(now_ist.date()):
        return f"NSE holiday or weekend ({now_ist.date().isoformat()})"
    if cfg.allowed_weekdays and now_ist.weekday() not in cfg.allowed_weekdays:
        return f"Weekday {now_ist:%A} excluded by allowed_weekdays={list(cfg.allowed_weekdays)}"

    r = redis_client if redis_client is not None else get_redis_client()
    holiday_flag = (_read_redis_str(r, "is_market_holiday") or "").lower()
    if holiday_flag == "yes":
        return "Redis is_market_holiday=yes"

    if cfg.skip_expiry_day:
        expiry_flag = (_read_redis_str(r, "is_nifty_expiry_day") or "").lower()
        if expiry_flag == "yes":
            return "Redis is_nifty_expiry_day=yes"
        if not expiry_flag:
            next_opt_exp = _read_redis_str(r, "nifty_next_option_expiry_date")
            if next_opt_exp == now_ist.date().isoformat():
                return f"NIFTY option expiry date ({next_opt_exp})"

    return None


def resolve_nearest_weekly_expiry(today_ist: date, redis_client: Any = None) -> date:
    """Use Redis nifty_next_option_expiry_date (>= today) when present, else calendar calculation."""
    from common.calendar_utils import check_nse_holiday
    from common.expiry import get_next_weekly_expiry

    r = redis_client if redis_client is not None else get_redis_client()
    raw = _read_redis_str(r, "nifty_next_option_expiry_date")
    if raw:
        try:
            parsed = date.fromisoformat(raw[:10])
            if parsed >= today_ist:
                return parsed
        except ValueError:
            pass

    # If today is a Tuesday (or preponed expiry day) and not rolling next week:
    days_until_tuesday = (1 - today_ist.weekday()) % 7
    candidate = today_ist + timedelta(days=days_until_tuesday)
    while check_nse_holiday(candidate):
        candidate -= timedelta(days=1)
    if candidate >= today_ist:
        return candidate
    return get_next_weekly_expiry(today_ist)


def _lookup_surface_leg(surface: dict[str, Any], strike: int, right: str) -> dict[str, Any] | None:
    for key in (str(int(strike)), f"{float(strike):.1f}", f"{float(strike)}"):
        node = surface.get(key)
        if isinstance(node, dict):
            leg = node.get(right.upper())
            if isinstance(leg, dict):
                return leg
    return None


def read_signals_db_snapshot(
    *,
    now_ist: datetime,
    cfg: DeltaNeutralConfig,
    explicit_spot: float | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Read latest NIFTY50 signal row read-only if under max_age_seconds."""
    db_path = Path(cfg.signals_db_dir) / f"signals_data_{now_ist:%Y_%m}.db"
    if not db_path.exists():
        return None, f"signals_db_missing:{db_path.name}"

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        conn.execute("PRAGMA query_only = ON")
        row = conn.execute(
            "SELECT ts, price, data FROM market_data WHERE pk = 'INDEX#NIFTY50' ORDER BY ts DESC LIMIT 1"
        ).fetchone()
    except Exception as exc:
        return None, f"signals_db_error:{type(exc).__name__}"
    finally:
        if conn is not None:
            conn.close()

    if not row:
        return None, "signals_db_empty"

    row_ts = int(row[0] or 0)
    age_sec = now_ist.timestamp() - row_ts
    if age_sec > cfg.signals_max_age_seconds:
        return None, f"signals_db_stale:{age_sec:.1f}s>{cfg.signals_max_age_seconds}s"
    if age_sec < -60:
        return None, f"signals_db_future_ts:{age_sec:.1f}s"

    try:
        payload = json.loads(row[2]) if row[2] else {}
    except Exception as exc:
        return None, f"signals_db_bad_json:{exc}"

    spot = float(explicit_spot) if explicit_spot is not None else float(payload.get("price") or row[1] or 0.0)
    if spot <= 0:
        return None, "signals_db_invalid_spot"

    atm, call_strike, put_strike = select_itm1_strikes(spot, strike_step=cfg.strike_step)
    surface = payload.get("option_chain_surface") or {}
    if not isinstance(surface, dict):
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
        ce_ask = float(ce_leg.get("ask_price") or ce_ltp or 0.0)
        pe_ask = float(pe_leg.get("ask_price") or pe_ltp or 0.0)
    except (TypeError, ValueError):
        return None, "signals_db_invalid_leg_numbers"

    if ce_delta is None or pe_delta is None or ce_ltp <= 0 or pe_ltp <= 0:
        return None, "signals_db_incomplete_greeks_or_ltp"

    return {
        "source": f"signals_db(age={age_sec:.1f}s)",
        "spot_ltp": spot,
        "atm_strike": atm,
        "call_strike": call_strike,
        "put_strike": put_strike,
        "call_delta": ce_delta,
        "put_delta": pe_delta,
        "delta_sum": round(ce_delta + pe_delta, 6),
        "call_ltp": ce_ltp,
        "put_ltp": pe_ltp,
        "call_ref_price": ce_ask,
        "put_ref_price": pe_ask,
        "call_iv": ce_leg.get("implied_volatility"),
        "put_iv": pe_leg.get("implied_volatility"),
        "row_ts": row_ts,
    }, "ok"


def _extract_kotak_quote_fields(body: Any) -> tuple[float, float]:
    """Extract (ltp, ask_or_ltp) from Kotak Neo quote response dict or list."""
    item = body
    if isinstance(item, dict):
        nested = item.get("data") or item.get("result")
        if isinstance(nested, list) and nested:
            item = nested[0]
        elif isinstance(nested, dict):
            item = nested
    elif isinstance(item, list) and item:
        item = item[0]
    if not isinstance(item, dict):
        return 0.0, 0.0

    def _f(v: Any) -> float:
        try:
            return float(v) if v not in (None, "") else 0.0
        except (TypeError, ValueError):
            return 0.0

    ltp = _f(item.get("ltp") or item.get("last_traded_price"))
    ask = _f(item.get("sp1") or item.get("ask") or item.get("sellPrice1") or item.get("ask_price"))
    if ask <= 0 and isinstance(item.get("depth"), dict):
        sells = item["depth"].get("sell")
        if isinstance(sells, list) and sells and isinstance(sells[0], dict):
            ask = _f(sells[0].get("price"))
    return ltp, (ask if ask > 0 else ltp)


def _fetch_kotak_quote(adapter: Any, token: str, neosymbol: str) -> tuple[float, float]:
    """Fetch (ltp, ask_or_ltp) via Kotak Neo quotes endpoint using persistent session pool."""
    from common.http_client import http_get
    from common.kotak_neo_adapter import REQUEST_TIMEOUT

    url = adapter._endpoint(f"/script-details/1.0/quotes/neosymbol/{neosymbol}/all", token)
    resp = http_get(url, headers=adapter._headers(token, content_type="application/json"), timeout=REQUEST_TIMEOUT)
    if getattr(resp, "status_code", 0) != 200:
        raise RuntimeError(f"Kotak quote HTTP {getattr(resp, 'status_code', None)} for {neosymbol}")
    return _extract_kotak_quote_fields(resp.json())


def fetch_kotak_bs_snapshot(
    *,
    now_ist: datetime,
    cfg: DeltaNeutralConfig,
    expiry_date: date,
    token: str,
    explicit_spot: float | None = None,
    stale_reason: str = "",
) -> dict[str, Any]:
    """Fallback: fetch spot & ITM option prices from Kotak Neo API and compute Black-Scholes delta (r=0)."""
    from common.broker_adapters import get_broker_adapter
    from common.expiry import format_expiry_angelone
    from common.kotak_neo_adapter import is_monthly_expiry, resolve_kotak_option_contract

    adapter = get_broker_adapter("kotak")
    if explicit_spot is not None:
        spot = float(explicit_spot)
    else:
        spot, _ = _fetch_kotak_quote(adapter, token, "nse_cm|Nifty 50")
    if spot <= 0:
        raise RuntimeError("Kotak fallback failed to obtain valid NIFTY50 spot LTP")

    atm, call_strike, put_strike = select_itm1_strikes(spot, strike_step=cfg.strike_step)
    expiry_str = format_expiry_angelone(expiry_date)
    monthly = is_monthly_expiry(expiry_date)

    call_contract = resolve_kotak_option_contract(expiry_str, call_strike, "CE", token=token, is_monthly=monthly)
    put_contract = resolve_kotak_option_contract(expiry_str, put_strike, "PE", token=token, is_monthly=monthly)

    call_ltp, call_ask = _fetch_kotak_quote(adapter, token, f"nse_fo|{call_contract['instrument_token']}")
    put_ltp, put_ask = _fetch_kotak_quote(adapter, token, f"nse_fo|{put_contract['instrument_token']}")
    if call_ltp <= 0 or put_ltp <= 0:
        raise RuntimeError(f"Kotak option quotes invalid: CE={call_ltp}, PE={put_ltp}")

    ce_delta, ce_sigma = compute_delta_from_price(call_ltp, spot, call_strike, expiry_date, now_ist, "CE")
    pe_delta, pe_sigma = compute_delta_from_price(put_ltp, spot, put_strike, expiry_date, now_ist, "PE")
    if ce_delta is None or pe_delta is None:
        raise RuntimeError(
            f"Black-Scholes IV/delta failed (ltp below intrinsic? CE={call_ltp}, PE={put_ltp}, spot={spot})"
        )

    suffix = f"({stale_reason})" if stale_reason else ""
    return {
        "source": f"kotak_bs_fallback{suffix}",
        "spot_ltp": spot,
        "atm_strike": atm,
        "call_strike": call_strike,
        "put_strike": put_strike,
        "call_delta": ce_delta,
        "put_delta": pe_delta,
        "delta_sum": round(ce_delta + pe_delta, 6),
        "call_ltp": call_ltp,
        "put_ltp": put_ltp,
        "call_ref_price": call_ask,
        "put_ref_price": put_ask,
        "call_iv": round((ce_sigma or 0.0) * 100.0, 2),
        "put_iv": round((pe_sigma or 0.0) * 100.0, 2),
        "call_contract": call_contract,
        "put_contract": put_contract,
    }


def _resolve_state_db_path(raw_path: str) -> Path:
    p = Path(raw_path)
    if not p.parent.exists() and raw_path.startswith("/home/ubuntu"):
        p = REPO_ROOT / "data" / p.name
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _connect_state_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS daily_entries (
            trade_date TEXT PRIMARY KEY,
            entered_at_ist TEXT NOT NULL,
            status TEXT NOT NULL,
            spot_ltp REAL,
            ltp_source TEXT,
            expiry_date TEXT,
            call_strike INTEGER,
            put_strike INTEGER,
            call_symbol TEXT,
            put_symbol TEXT,
            call_delta REAL,
            put_delta REAL,
            delta_sum REAL,
            delta_source TEXT,
            lot_size INTEGER,
            lots INTEGER,
            quantity INTEGER,
            call_ref_price REAL,
            put_ref_price REAL,
            call_limit_price REAL,
            put_limit_price REAL,
            call_order_id TEXT,
            put_order_id TEXT,
            call_fill_status TEXT,
            put_fill_status TEXT,
            fill_status TEXT,
            dry_run INTEGER NOT NULL DEFAULT 0,
            notes TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS dry_run_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_date TEXT NOT NULL,
            recorded_at_ist TEXT NOT NULL,
            spot_ltp REAL,
            call_strike INTEGER,
            put_strike INTEGER,
            call_delta REAL,
            put_delta REAL,
            delta_sum REAL,
            delta_source TEXT,
            call_limit_price REAL,
            put_limit_price REAL,
            notes TEXT
        )
        """
    )
    existing = {r[1] for r in conn.execute("PRAGMA table_info(daily_entries)").fetchall()}
    for col, decl in EXTRA_ENTRY_COLUMNS:
        if col not in existing:
            conn.execute(f"ALTER TABLE daily_entries ADD COLUMN {col} {decl}")
    conn.commit()
    return conn


def get_live_entry_today(db_path: Path, trade_date: str) -> dict[str, Any] | None:
    """Return existing live entry lock row for trade_date, or None if clear to trade."""
    conn = _connect_state_db(db_path)
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM daily_entries WHERE trade_date = ? AND dry_run = 0",
            (trade_date,),
        ).fetchone()
        if row and row["status"] in LIVE_LOCK_STATUSES:
            return dict(row)
        return None
    finally:
        conn.close()


def _reserve_live_entry(db_path: Path, trade_date: str, row_data: dict[str, Any]) -> bool:
    """Atomically claim today's live entry slot; returns False if already claimed."""
    conn = _connect_state_db(db_path)
    try:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO daily_entries (
                trade_date, entered_at_ist, status, spot_ltp, ltp_source, expiry_date,
                call_strike, put_strike, call_symbol, put_symbol,
                call_delta, put_delta, delta_sum, delta_source,
                lot_size, lots, quantity, call_ref_price, put_ref_price,
                call_limit_price, put_limit_price, fill_status, dry_run, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                trade_date,
                row_data["entered_at_ist"],
                "PENDING_SUBMIT",
                row_data["spot_ltp"],
                row_data["ltp_source"],
                row_data["expiry_date"],
                row_data["call_strike"],
                row_data["put_strike"],
                row_data["call_symbol"],
                row_data["put_symbol"],
                row_data["call_delta"],
                row_data["put_delta"],
                row_data["delta_sum"],
                row_data["delta_source"],
                row_data["lot_size"],
                row_data["lots"],
                row_data["quantity"],
                row_data["call_ref_price"],
                row_data["put_ref_price"],
                row_data["call_limit_price"],
                row_data["put_limit_price"],
                "SUBMITTING",
                row_data.get("notes", ""),
            ),
        )
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


def _finalize_live_entry(
    db_path: Path,
    trade_date: str,
    *,
    status: str,
    call_order_id: str | None,
    put_order_id: str | None,
    call_fill_status: str,
    put_fill_status: str,
    fill_status: str,
    notes: str,
    extra: dict[str, Any] | None = None,
) -> None:
    conn = _connect_state_db(db_path)
    try:
        allowed = {c for c, _ in EXTRA_ENTRY_COLUMNS}
        extra = {k: v for k, v in (extra or {}).items() if k in allowed}
        if extra:
            sets = ", ".join(f"{k} = ?" for k in extra)
            conn.execute(
                f"UPDATE daily_entries SET {sets} WHERE trade_date = ? AND dry_run = 0",
                (*extra.values(), trade_date),
            )
        conn.execute(
            """
            UPDATE daily_entries
               SET status = ?,
                   call_order_id = ?,
                   put_order_id = ?,
                   call_fill_status = ?,
                   put_fill_status = ?,
                   fill_status = ?,
                   notes = ?
             WHERE trade_date = ? AND dry_run = 0
            """,
            (status, call_order_id, put_order_id, call_fill_status, put_fill_status, fill_status, notes, trade_date),
        )
        conn.commit()
    finally:
        conn.close()


def _record_dry_run_event(db_path: Path, trade_date: str, now_ist: datetime, data: dict[str, Any], notes: str) -> None:
    conn = _connect_state_db(db_path)
    try:
        conn.execute(
            """
            INSERT INTO dry_run_events (
                trade_date, recorded_at_ist, spot_ltp, call_strike, put_strike,
                call_delta, put_delta, delta_sum, delta_source,
                call_limit_price, put_limit_price, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trade_date,
                now_ist.isoformat(),
                data["spot_ltp"],
                data["call_strike"],
                data["put_strike"],
                data["call_delta"],
                data["put_delta"],
                data["delta_sum"],
                data["source"],
                data.get("call_limit_price"),
                data.get("put_limit_price"),
                notes,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def send_discord_alert(title: str, description: str, color: int = 0x2ECC71) -> bool:
    """Optionally notify Discord webhook configured via DISCORD_WEBHOOK_URL (or DISCORD_URL)."""
    webhook_url = (os.getenv("DISCORD_WEBHOOK_URL") or os.getenv("DISCORD_URL") or "").strip()
    if not webhook_url:
        return False
    from common.http_client import http_post

    payload = {
        "embeds": [{
            "title": title,
            "description": description[:3800],
            "color": color,
            "footer": {"text": f"kotak_delta_neutral_buy • {datetime.now(IST):%Y-%m-%d %H:%M:%S IST}"},
        }]
    }
    try:
        resp = http_post(webhook_url, json=payload, headers={"Content-Type": "application/json"}, timeout=10)
        return 200 <= getattr(resp, "status_code", 0) < 300
    except Exception:
        return False


def _place_kotak_limit_buy(
    adapter: Any,
    token: str,
    contract: dict[str, Any],
    quantity: int,
    limit_price: float,
    product: str,
) -> dict[str, Any]:
    """Place a single BUY LIMIT order on Kotak Neo using build_jdata_payload."""
    from common.broker_adapters import MOCK_TOKEN
    from common.kotak_neo_adapter import build_jdata_payload

    sym = str(contract["trading_symbol"])
    ikey = str(contract["instrument_token"])
    if token != MOCK_TOKEN and not ikey:
        return {"success": False, "order_id": None, "error": f"Missing Kotak instrument_token for {sym}"}

    payload = build_jdata_payload(
        transaction_type="B",
        instrument_key=ikey,
        trading_symbol=sym,
        quantity=quantity,
        product=product,
        price_type="L",
        price=limit_price,
    )
    if token == MOCK_TOKEN:
        mock_oid = f"mock_kdn_{int(time.time() * 1000)}_{contract['option_type']}"
        return {
            "success": True,
            "order_id": mock_oid,
            "request": payload,
            "response": {"stat": "Ok", "stCode": 200, "result": {"nOrdNo": mock_oid}},
        }

    url = adapter._endpoint("/quick/order/rule/ms/place", token)
    return adapter._post_order_request(url, token, payload, "place_limit_buy", jdata=True)


def _find_order_in_book(orders: list[dict[str, Any]], order_id: str | None) -> dict[str, Any] | None:
    if not order_id:
        return None
    target = str(order_id).strip()
    for row in orders:
        oid = str(row.get("order_id") or row.get("orderid") or row.get("nOrdNo") or "").strip()
        if oid == target:
            return row
    return None


def _is_order_filled(order: dict[str, Any] | None, target_qty: int) -> bool:
    if not order:
        return False
    status = str(order.get("status") or "").strip().lower()
    filled = int(order.get("filled_quantity") or 0)
    return (status in FILLED_STATUSES and filled >= target_qty) or filled >= target_qty


def _is_order_failed(order: dict[str, Any] | None) -> bool:
    if not order:
        return False
    return str(order.get("status") or "").strip().lower() in REJECTED_OR_CANCELLED_STATUSES


def _poll_paired_fills(
    adapter: Any,
    token: str,
    call_oid: str | None,
    put_oid: str | None,
    quantity: int,
    timeout_sec: float,
    poll_interval_sec: float,
) -> tuple[str, str, dict[str, Any] | None, dict[str, Any] | None]:
    """Poll Kotak order book until both BUY limit orders fill, fail, or time out."""
    deadline = time.monotonic() + max(0.0, timeout_sec)
    call_row: dict[str, Any] | None = None
    put_row: dict[str, Any] | None = None

    while True:
        try:
            orders = adapter.fetch_order_book(token)
            call_row = _find_order_in_book(orders, call_oid)
            put_row = _find_order_in_book(orders, put_oid)
        except Exception:
            call_row = call_row
            put_row = put_row

        ce_ok = _is_order_filled(call_row, quantity)
        pe_ok = _is_order_filled(put_row, quantity)
        if ce_ok and pe_ok:
            return "FILLED", "FILLED", call_row, put_row
        if _is_order_failed(call_row) or _is_order_failed(put_row):
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(max(0.2, poll_interval_sec))

    ce_st = "FILLED" if _is_order_filled(call_row, quantity) else str((call_row or {}).get("status") or "TIMEOUT").upper()
    pe_st = "FILLED" if _is_order_filled(put_row, quantity) else str((put_row or {}).get("status") or "TIMEOUT").upper()
    return ce_st, pe_st, call_row, put_row


def _avg_fill_price(row: dict[str, Any] | None, fallback: float | None) -> float | None:
    """Average fill price from a normalized Kotak order-book row (None when unknown)."""
    try:
        val = float((row or {}).get("average_price") or 0.0)
    except (TypeError, ValueError):
        val = 0.0
    if val > 0:
        return val
    return fallback


def _handoff_extra(
    now_ist: datetime,
    call_contract: dict[str, Any],
    put_contract: dict[str, Any],
    call_row: dict[str, Any] | None,
    put_row: dict[str, Any] | None,
    call_fallback: float | None,
    put_fallback: float | None,
) -> dict[str, Any]:
    return {
        "call_token": str(call_contract.get("instrument_token") or ""),
        "put_token": str(put_contract.get("instrument_token") or ""),
        "call_avg_price": _avg_fill_price(call_row, call_fallback),
        "put_avg_price": _avg_fill_price(put_row, put_fallback),
        "filled_at_ist": now_ist.isoformat(),
        "exit_owner": "KDN-EXIT",
    }


def _execute_paired_kotak_limit_entry(
    *,
    snapshot: dict[str, Any],
    cfg: DeltaNeutralConfig,
    expiry_date: date,
    now_ist: datetime,
    state_db_path: Path,
    day_logger: logging.Logger,
    notify_preflight: bool = True,
) -> dict[str, Any]:
    """Run duplicate/margin checks and place atomic paired Kotak BUY limit orders."""
    from common.broker_adapters import MOCK_TOKEN, get_broker_adapter
    from common.entry_order_manager import (
        fetch_broker_positions,
        get_broker_token,
        preflight_entry,
        verify_positions_flat,
    )
    from common.expiry import format_expiry_angelone
    from common.kotak_neo_adapter import (
        format_kotak_trading_symbol,
        is_monthly_expiry,
        resolve_kotak_option_contract,
    )
    from common.unified_strategy_store import broker_execution_lock

    trade_date = now_ist.date().isoformat()
    lot_size = get_config_int("NIFTY_LOT_SIZE", NIFTY_LOT_SIZE)
    quantity = cfg.lots * lot_size

    call_limit = round_up_to_tick(snapshot["call_ref_price"] * (1.0 + cfg.limit_price_buffer_pct / 100.0))
    put_limit = round_up_to_tick(snapshot["put_ref_price"] * (1.0 + cfg.limit_price_buffer_pct / 100.0))

    expiry_str = format_expiry_angelone(expiry_date)
    monthly = is_monthly_expiry(expiry_date)

    if cfg.dry_run:
        call_contract = snapshot.get("call_contract")
        put_contract = snapshot.get("put_contract")
        if call_contract is None or put_contract is None:
            try:
                token = get_broker_token("kotak")
                call_contract = call_contract or resolve_kotak_option_contract(
                    expiry_str, snapshot["call_strike"], "CE", token=token, is_monthly=monthly
                )
                put_contract = put_contract or resolve_kotak_option_contract(
                    expiry_str, snapshot["put_strike"], "PE", token=token, is_monthly=monthly
                )
            except Exception as exc:
                day_logger.warning("[DRY_RUN] Kotak live contract lookup skipped (%s); formatting symbols locally", exc)
                ce_sym = format_kotak_trading_symbol(expiry_str, snapshot["call_strike"], "CE", is_monthly=monthly)
                pe_sym = format_kotak_trading_symbol(expiry_str, snapshot["put_strike"], "PE", is_monthly=monthly)
                call_contract = {"trading_symbol": ce_sym, "instrument_token": "", "option_type": "CE"}
                put_contract = {"trading_symbol": pe_sym, "instrument_token": "", "option_type": "PE"}
        note = (
            f"DRY_RUN would BUY LIMIT {quantity} qty each: "
            f"{call_contract['trading_symbol']} @ {call_limit:.2f}, "
            f"{put_contract['trading_symbol']} @ {put_limit:.2f}"
        )
        day_logger.info("[ENTRY][DRY_RUN] %s", note)
        snapshot["call_limit_price"] = call_limit
        snapshot["put_limit_price"] = put_limit
        snapshot["lot_size"] = lot_size
        snapshot["quantity"] = quantity
        _record_dry_run_event(state_db_path, trade_date, now_ist, snapshot, note)
        return {"status": "DRY_RUN_TRIGGERED", "entered": False, "note": note}

    token = get_broker_token("kotak")
    adapter = get_broker_adapter("kotak")

    call_contract = snapshot.get("call_contract") or resolve_kotak_option_contract(
        expiry_str, snapshot["call_strike"], "CE", token=token, is_monthly=monthly
    )
    put_contract = snapshot.get("put_contract") or resolve_kotak_option_contract(
        expiry_str, snapshot["put_strike"], "PE", token=token, is_monthly=monthly
    )
    call_contract["product"] = cfg.product
    put_contract["product"] = cfg.product

    snapshot["call_limit_price"] = call_limit
    snapshot["put_limit_price"] = put_limit
    snapshot["lot_size"] = lot_size
    snapshot["quantity"] = quantity

    # Check broker-side safety preflight before taking the daily SQLite lock
    passed, reason, metrics = preflight_entry(
        broker="kotak",
        token=token,
        call_contract=call_contract,
        put_contract=put_contract,
        quantity=quantity,
        call_ltp=call_limit,
        put_ltp=put_limit,
        buffer_pct=0.0,
    )
    if not passed:
        msg = f"Preflight rejected: {reason}"
        day_logger.warning("[ENTRY] %s", msg)
        if notify_preflight:
            send_discord_alert("Kotak Delta-Neutral Preflight Failed", msg, color=0xE67E22)
        return {"status": "PREFLIGHT_FAILED", "entered": False, "error": reason, "metrics": metrics}

    with broker_execution_lock("kotak") as locked:
        if not locked:
            return {"status": "LOCK_BUSY", "entered": False, "error": "broker_execution_lock('kotak') busy"}

        if get_live_entry_today(state_db_path, trade_date):
            return {"status": "ALREADY_ENTERED_TODAY", "entered": True}

        baseline_call_qty, baseline_put_qty = 0, 0
        try:
            positions = fetch_broker_positions("kotak", token)
            _, pos_details = verify_positions_flat("kotak", positions, call_contract, put_contract)
            baseline_call_qty = int(pos_details.get("call_net", 0))
            baseline_put_qty = int(pos_details.get("put_net", 0))
        except Exception:
            pass

        if baseline_call_qty != 0 or baseline_put_qty != 0:
            msg = (
                f"Kotak already holds {call_contract['trading_symbol']} net={baseline_call_qty} / "
                f"{put_contract['trading_symbol']} net={baseline_put_qty}; refusing to buy so the "
                f"exit script cannot mix with another position."
            )
            day_logger.error("[ENTRY][POSITION_ALREADY_OPEN] %s", msg)
            send_discord_alert("Kotak Delta-Neutral Entry Refused", msg, color=0xE67E22)
            return {"status": "POSITION_ALREADY_OPEN", "entered": False, "error": msg}

        shared = _shared_contract_conflict(
            int(snapshot["call_strike"]), int(snapshot["put_strike"]),
            call_contract["trading_symbol"], put_contract["trading_symbol"], expiry_date,
        )
        if shared:
            msg = f"{shared}; refusing to buy so the Tue/Thu exit logic cannot sell our lots."
            day_logger.error("[ENTRY][SHARED_CONTRACT] %s", msg)
            send_discord_alert("Kotak Delta-Neutral Entry Refused", msg, color=0xE67E22)
            return {"status": "SHARED_CONTRACT", "entered": False, "error": msg}

        reserved = _reserve_live_entry(
            state_db_path,
            trade_date,
            {
                "entered_at_ist": now_ist.isoformat(),
                "spot_ltp": snapshot["spot_ltp"],
                "ltp_source": snapshot["source"],
                "expiry_date": expiry_date.isoformat(),
                "call_strike": snapshot["call_strike"],
                "put_strike": snapshot["put_strike"],
                "call_symbol": call_contract["trading_symbol"],
                "put_symbol": put_contract["trading_symbol"],
                "call_delta": snapshot["call_delta"],
                "put_delta": snapshot["put_delta"],
                "delta_sum": snapshot["delta_sum"],
                "delta_source": snapshot["source"],
                "lot_size": lot_size,
                "lots": cfg.lots,
                "quantity": quantity,
                "call_ref_price": snapshot["call_ref_price"],
                "put_ref_price": snapshot["put_ref_price"],
                "call_limit_price": call_limit,
                "put_limit_price": put_limit,
            },
        )
        if not reserved:
            return {"status": "ALREADY_ENTERED_TODAY", "entered": True}

        call_sub = _place_kotak_limit_buy(adapter, token, call_contract, quantity, call_limit, cfg.product)
        put_sub = _place_kotak_limit_buy(adapter, token, put_contract, quantity, put_limit, cfg.product)
        call_oid = call_sub.get("order_id")
        put_oid = put_sub.get("order_id")

        if token == MOCK_TOKEN and call_sub.get("success") and put_sub.get("success"):
            _finalize_live_entry(
                state_db_path,
                trade_date,
                status="FILLED",
                call_order_id=call_oid,
                put_order_id=put_oid,
                call_fill_status="FILLED",
                put_fill_status="FILLED",
                fill_status="FILLED",
                notes="Mock live execution",
                extra=_handoff_extra(
                    now_ist, call_contract, put_contract, None, None,
                    snapshot["call_ref_price"], snapshot["put_ref_price"],
                ),
            )
            return {"status": "FILLED", "entered": True, "call_order_id": call_oid, "put_order_id": put_oid}

        if not (call_sub.get("success") and put_sub.get("success") and call_oid and put_oid):
            ce_st, pe_st, call_row, put_row = "SUBMIT_FAILED", "SUBMIT_FAILED", None, None
        else:
            ce_st, pe_st, call_row, put_row = _poll_paired_fills(
                adapter, token, call_oid, put_oid, quantity, cfg.fill_timeout_seconds, cfg.fill_poll_interval_seconds
            )

        if ce_st == "FILLED" and pe_st == "FILLED":
            note = (
                f"Entered {call_contract['trading_symbol']} ({call_oid}) @ <= {call_limit:.2f} & "
                f"{put_contract['trading_symbol']} ({put_oid}) @ <= {put_limit:.2f}, sum={snapshot['delta_sum']:+.4f}"
            )
            _finalize_live_entry(
                state_db_path,
                trade_date,
                status="FILLED",
                call_order_id=call_oid,
                put_order_id=put_oid,
                call_fill_status="FILLED",
                put_fill_status="FILLED",
                fill_status="FILLED",
                notes=note,
                extra=_handoff_extra(
                    now_ist, call_contract, put_contract, call_row, put_row,
                    None, None,
                ),
            )
            day_logger.info("[ENTRY][FILLED] %s", note)
            send_discord_alert("Kotak Delta-Neutral Entry Filled", note, color=0x2ECC71)
            return {"status": "FILLED", "entered": True, "call_order_id": call_oid, "put_order_id": put_oid}

        # Rollback / cancel unfilled orders and square off any partial single-leg fill
        cancelled_any = False
        for oid, st in ((call_oid, ce_st), (put_oid, pe_st)):
            if oid and st not in ("FILLED", "SUBMIT_FAILED"):
                try:
                    adapter.cancel_order(token, oid)
                    cancelled_any = True
                except Exception as exc:
                    day_logger.warning("Cancel error for %s: %s", oid, exc)

        if cancelled_any:
            time.sleep(min(0.5, max(0.05, cfg.fill_poll_interval_seconds)))
            try:
                refreshed = adapter.fetch_order_book(token)
                call_row = _find_order_in_book(refreshed, call_oid) or call_row
                put_row = _find_order_in_book(refreshed, put_oid) or put_row
            except Exception:
                pass

        ce_filled = int((call_row or {}).get("filled_quantity") or 0)
        pe_filled = int((put_row or {}).get("filled_quantity") or 0)
        try:
            post_pos = fetch_broker_positions("kotak", token)
            _, post_details = verify_positions_flat("kotak", post_pos, call_contract, put_contract)
            ce_filled = max(ce_filled, int(post_details.get("call_net", 0)) - baseline_call_qty)
            pe_filled = max(pe_filled, int(post_details.get("put_net", 0)) - baseline_put_qty)
        except Exception:
            pass

        unwind_ok = True
        unwind_notes: list[str] = []
        for contract, filled_qty, label in ((call_contract, ce_filled, "CE"), (put_contract, pe_filled, "PE")):
            if filled_qty > 0:
                res = adapter.place_exit_order_market(token, contract, filled_qty, product=cfg.product, tag="KDN-UNWIND")
                if res.get("success"):
                    unwind_notes.append(f"{label} unwound qty={filled_qty} ({res.get('order_id')})")
                else:
                    unwind_ok = False
                    unwind_notes.append(f"{label} UNWIND FAILED qty={filled_qty}: {res.get('error')}")

        final_status = "CANCELLED_UNFILLED" if (ce_filled == 0 and pe_filled == 0 and unwind_ok) else (
            "ROLLED_BACK" if unwind_ok else "UNWIND_FAILED"
        )
        note = (
            f"Paired entry incomplete (CE={ce_st}, PE={pe_st}); "
            f"call_sub={call_sub.get('error')}, put_sub={put_sub.get('error')}; "
            + "; ".join(unwind_notes)
        )
        _finalize_live_entry(
            state_db_path,
            trade_date,
            status=final_status,
            call_order_id=call_oid,
            put_order_id=put_oid,
            call_fill_status=ce_st,
            put_fill_status=pe_st,
            fill_status=final_status,
            notes=note,
        )
        day_logger.error("[ENTRY][%s] %s", final_status, note)
        send_discord_alert(f"Kotak Delta-Neutral Entry {final_status}", note, color=0xE74C3C)
        return {"status": final_status, "entered": True, "error": note}


def _shared_contract_conflict(
    call_strike: int, put_strike: int, call_symbol: str, put_symbol: str, expiry_date: date
) -> str | None:
    """Return a message if a Tuesday/Thursday cycle on Kotak is already authorised for one of our two contracts.

    Those cycles (alpha FSM, 20% peak exit, cycle_pl_monitor) act on the whole broker position of any contract they
    are authorised for (Redis key fno:kotak:enabled:{cycle}:{expiry}:{strike}:{type}). If we bought the same
    contract they would sell our lots too, so we stay out. Fails open if Redis is unreachable (the open-position
    check above still protects against contracts that are already held).
    """
    try:
        from common.fno_keys import parse_enabled_key

        redis = get_redis_client()
        if redis is None:
            return None
        ours = {(int(call_strike), "CE"): call_symbol, (int(put_strike), "PE"): put_symbol}
        for raw in redis.scan_iter(match="fno:kotak:enabled:*"):
            key = raw.decode() if isinstance(raw, bytes) else str(raw)
            info = parse_enabled_key(key, broker="kotak")
            if not info:
                continue
            hit = ours.get((int(info.get("strike") or 0), str(info.get("option_type") or "").upper()))
            exp = info.get("expiry")
            if hit and (not exp or str(exp) == expiry_date.isoformat()):
                return f"{hit} is already authorised for the {info.get('cycle')} cycle on Kotak ({key})"
    except Exception as exc:  # never block the day because of a Redis hiccup
        logger.warning("shared-contract check skipped: %s", exc)
    return None


def run_single_iteration(
    *,
    cfg: DeltaNeutralConfig,
    now_ist: datetime | None = None,
    explicit_spot: float | None = None,
    force: bool = False,
    redis_client: Any = None,
    notify_preflight: bool = True,
) -> dict[str, Any]:
    """Execute one minute evaluation of the Kotak delta-neutral buyer."""
    now_ist = (now_ist or datetime.now(IST)).astimezone(IST)
    day_logger = _setup_daily_file_logger(cfg.log_dir, now_ist)
    state_db_path = _resolve_state_db_path(cfg.state_db_path)
    trade_date = now_ist.date().isoformat()

    if not cfg.dry_run and get_live_entry_today(state_db_path, trade_date):
        day_logger.info("Already entered/locked for %s; skipping.", trade_date)
        return {"status": "ALREADY_ENTERED_TODAY", "entered": True}

    if not force:
        skip_reason = resolve_skip_reason(now_ist, cfg, redis_client=redis_client)
        if skip_reason:
            day_logger.info("Skipped: %s", skip_reason)
            return {"status": "SKIPPED_DAY_GUARD", "entered": False, "reason": skip_reason}
        if not is_within_window_ist(now_ist, cfg):
            reason = f"Outside trading window {cfg.window_start_ist}-{cfg.window_end_ist} IST ({now_ist:%H:%M:%S})"
            day_logger.info("Skipped: %s", reason)
            return {"status": "OUTSIDE_WINDOW", "entered": False, "reason": reason}
    else:
        kill_path = Path(cfg.kill_switch_file)
        if not kill_path.is_absolute():
            kill_path = REPO_ROOT / kill_path
        if kill_path.exists():
            return {"status": "KILL_SWITCH_ACTIVE", "entered": False, "reason": f"Kill switch exists: {kill_path}"}

    expiry_date = resolve_nearest_weekly_expiry(now_ist.date(), redis_client=redis_client)
    snapshot, db_status = read_signals_db_snapshot(now_ist=now_ist, cfg=cfg, explicit_spot=explicit_spot)

    if snapshot is None and not cfg.allow_bs_fallback:
        day_logger.info("tick=%s | SKIP_STALE_SIGNALS | %s", now_ist.strftime("%H:%M:%S"), db_status)
        return {
            "status": "SKIP_STALE_SIGNALS",
            "entered": False,
            "reason": db_status,
            "timestamp_ist": now_ist.isoformat(),
            "dry_run": cfg.dry_run,
        }

    if snapshot is None:
        from common.entry_order_manager import get_broker_token

        token = get_broker_token("kotak")
        snapshot = fetch_kotak_bs_snapshot(
            now_ist=now_ist,
            cfg=cfg,
            expiry_date=expiry_date,
            token=token,
            explicit_spot=explicit_spot,
            stale_reason=db_status,
        )

    delta_sum = float(snapshot["delta_sum"])
    in_band = abs(delta_sum) <= cfg.delta_threshold + 1e-12
    decision = "TRIGGER_ENTRY" if in_band else "SKIP_DELTA_OUT_OF_RANGE"

    day_logger.info(
        "tick=%s | source=%s | spot=%.2f | ATM=%d | CE=%d(d=%+.4f, ltp=%.2f) | PE=%d(d=%+.4f, ltp=%.2f) | sum=%+.4f | decision=%s",
        now_ist.strftime("%H:%M:%S"),
        snapshot["source"],
        snapshot["spot_ltp"],
        snapshot["atm_strike"],
        snapshot["call_strike"],
        snapshot["call_delta"],
        snapshot["call_ltp"],
        snapshot["put_strike"],
        snapshot["put_delta"],
        snapshot["put_ltp"],
        delta_sum,
        decision,
    )

    result: dict[str, Any] = {
        "timestamp_ist": now_ist.isoformat(),
        "source": snapshot["source"],
        "spot_ltp": snapshot["spot_ltp"],
        "expiry_date": expiry_date.isoformat(),
        "atm_strike": snapshot["atm_strike"],
        "call_strike": snapshot["call_strike"],
        "put_strike": snapshot["put_strike"],
        "call_delta": snapshot["call_delta"],
        "put_delta": snapshot["put_delta"],
        "delta_sum": delta_sum,
        "decision": decision,
        "dry_run": cfg.dry_run,
    }

    if not in_band:
        result["status"] = "SKIP_DELTA_OUT_OF_RANGE"
        result["entered"] = False
        return result

    exec_res = _execute_paired_kotak_limit_entry(
        snapshot=snapshot,
        cfg=cfg,
        expiry_date=expiry_date,
        now_ist=now_ist,
        state_db_path=state_db_path,
        day_logger=day_logger,
        notify_preflight=notify_preflight,
    )
    result.update(exec_res)
    return result


def run_window_loop(cfg: DeltaNeutralConfig, *, explicit_spot: float | None = None) -> int:
    """Sleep until window start (09:30 IST) if started early, then check once per minute until 10:45 IST."""
    now_ist = datetime.now(IST)
    day_logger = _setup_daily_file_logger(cfg.log_dir, now_ist)

    skip_reason = resolve_skip_reason(now_ist, cfg)
    if skip_reason:
        day_logger.info("Exiting loop before start: %s", skip_reason)
        return 0

    start_hm = _parse_hhmm(cfg.window_start_ist)
    end_hm = _parse_hhmm(cfg.window_end_ist)
    window_start_dt = datetime.combine(now_ist.date(), start_hm, tzinfo=IST) + timedelta(seconds=cfg.poll_offset_seconds)
    window_end_dt = datetime.combine(now_ist.date(), end_hm, tzinfo=IST) + timedelta(seconds=cfg.poll_offset_seconds)

    if now_ist < window_start_dt:
        sleep_sec = (window_start_dt - now_ist).total_seconds()
        day_logger.info("Waiting %.1fs until window start %s IST", sleep_sec, window_start_dt.strftime("%H:%M:%S"))
        time.sleep(sleep_sec)

    last_preflight_reason: str | None = None
    while True:
        now_ist = datetime.now(IST)
        if now_ist > window_end_dt:
            day_logger.info("no entry today (window ended at %s IST)", cfg.window_end_ist)
            return 0

        try:
            res = run_single_iteration(
                cfg=cfg,
                now_ist=now_ist,
                explicit_spot=explicit_spot,
                force=False,
                notify_preflight=(last_preflight_reason is None),
            )
            if res.get("status") == "PREFLIGHT_FAILED":
                last_preflight_reason = str(res.get("error") or "PREFLIGHT_FAILED")
            if res.get("status") in ("SKIPPED_DAY_GUARD", "KILL_SWITCH_ACTIVE", "POSITION_ALREADY_OPEN", "SHARED_CONTRACT"):
                return 0
            if res.get("entered"):
                return 0
        except Exception as exc:
            day_logger.error("Iteration failed at %s IST: %s", now_ist.strftime("%H:%M:%S"), exc)
            if not cfg.dry_run:
                send_discord_alert("Kotak Delta-Neutral Tick Error", f"{type(exc).__name__}: {exc}", color=0xE74C3C)

        # Sleep until the next minute's poll offset
        after = datetime.now(IST)
        next_minute = (after.replace(second=0, microsecond=0) + timedelta(minutes=1))
        next_wake = next_minute + timedelta(seconds=cfg.poll_offset_seconds)
        if next_wake > window_end_dt:
            day_logger.info("no entry today (window ended at %s IST)", cfg.window_end_ist)
            return 0
        time.sleep(max(1.0, (next_wake - after).total_seconds()))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Kotak Neo NIFTY50 Delta-Neutral ITM Paired Buyer")
    parser.add_argument("--config", type=Path, default=None, help="Path to YAML configuration file")
    parser.add_argument("--loop", action="store_true", help="Loop once per minute across window_start_ist..window_end_ist")
    parser.add_argument("--dry-run", action="store_true", help="Force DRY_RUN=true")
    parser.add_argument("--live", action="store_true", help="Force DRY_RUN=false")
    parser.add_argument("--spot", type=float, default=None, help="Explicit NIFTY50 spot override")
    parser.add_argument("--force", action="store_true", help="Bypass holiday/expiry/window check in single-shot mode")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    if args.dry_run and args.live:
        raise ValueError("Cannot pass both --dry-run and --live")
    if args.dry_run:
        cfg = DeltaNeutralConfig(**{**cfg.__dict__, "dry_run": True})
    elif args.live:
        cfg = DeltaNeutralConfig(**{**cfg.__dict__, "dry_run": False})

    if args.loop:
        return run_window_loop(cfg, explicit_spot=args.spot)

    res = run_single_iteration(cfg=cfg, explicit_spot=args.spot, force=args.force)
    print(json.dumps(res, indent=2, default=str))
    return 0 if res.get("status") != "UNWIND_FAILED" else 1


if __name__ == "__main__":
    sys.exit(main())
