"""
common/sahi_adapter.py - Sahi Trading API Adapter.

Provides a polymorphic broker interface for the Sahi Python SDK (``sahiapi``):
- Reads bearer access tokens from Redis Cloud (key: ``sahi_access_token`` /
  validity key ``is_valid_sahi_token`` populated daily by
  ``generate_trading_keys/sahi_generate_session.py``).
- Resolves NIFTY option contracts directly from Sahi's daily scrip master
  CSV (``symbol`` e.g. ``NIFTY29DEC26C24500``, integer ``id``, ``lot_size``,
  ``tick_size``, ``freeze_quantity``, ``segment='NFO'``).
- Converts all monetary values accurately between Sahi integer paise and INR.
- Normalizes positions, order books, statuses, and exceptions into the shared
  ``BrokerAdapter`` schema used by entry, exit, P&L monitor, and reconciliation flows.
"""

from __future__ import annotations

from datetime import date, datetime
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from common.broker_adapters import (
    BrokerAdapter,
    DERIVATIVE_EXCHANGES,
    MOCK_TOKEN,
    REQUEST_TIMEOUT,
    _to_float,
    order_filled_quantity,
    parse_order_book,
    parse_tradingsymbol,
    round_to_tick,
)

logger = logging.getLogger("sahi_adapter")

DEFAULT_SAHI_REDIS_KEY = "sahi_access_token"
DEFAULT_SAHI_VALIDITY_KEY = "is_valid_sahi_token"
SAHI_PRODUCT_CARRYFORWARD = "M"
SAHI_PRODUCT_INTRADAY = "I"
SAHI_SEGMENT_NFO = "NFO"

_SAHI_CONTRACT_CACHE: Dict[Tuple[str, str, str, int, str], Dict[str, Any]] = {}


def _paise_to_inr(value: Any, default: float = 0.0) -> float:
    """Convert an integer Sahi paise value into INR float."""
    if value is None or value == "":
        return default
    try:
        return round(float(value) / 100.0, 2)
    except (TypeError, ValueError):
        return default


def _inr_to_paise(value: float, tick: float = 0.05) -> int:
    """Round INR price to tick size and convert to integer paise."""
    rounded = round_to_tick(float(value), tick=tick)
    return int(round(rounded * 100))


def _parse_sahi_expiry(expiry_val: Any) -> Optional[date]:
    """Parse DD-MM-YYYY, YYYY-MM-DD, DDMMMYY, or date/datetime into datetime.date."""
    if isinstance(expiry_val, datetime):
        return expiry_val.date()
    if isinstance(expiry_val, date):
        return expiry_val
    if not expiry_val:
        return None
    raw = str(expiry_val).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%Y%m%d", "%d%b%Y", "%d%b%y", "%d-%b-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw.upper(), fmt).date()
        except ValueError:
            pass
    return None


def _is_sahi_mock(token: Optional[str] = None) -> bool:
    return (
        token == MOCK_TOKEN
        or os.getenv("TEST_MODE") == "true"
        or os.getenv("MOCK_BROKER") == "true"
    )


def _create_sahi_client(token: str, timeout: float = REQUEST_TIMEOUT):
    """Instantiate ``sahiapi.SahiAPI`` with an active bearer access token."""
    from sahiapi import SahiAPI

    return SahiAPI(token, timeout=timeout)


def _exception_class_name(exc: Exception) -> str:
    return type(exc).__name__


def _is_timeout_exception(exc: Exception) -> bool:
    return _exception_class_name(exc) == "SahiTimeoutException"


def _normalize_sahi_order_status(raw_status: Any) -> Tuple[str, str]:
    """
    Map Sahi order statuses into canonical lowercase adapter statuses.

    Sahi API defines six exact statuses:
      - Open           -> open          (active/open)
      - OpenPartial    -> openpartial   (active/open, remaining qty open)
      - PartialFilled  -> partial_filled (closed terminal partial fill; NOT cancellable)
      - Completed      -> complete
      - Cancelled      -> cancelled
      - Rejected       -> rejected
    """
    raw = str(raw_status or "").strip()
    low = raw.lower().replace(" ", "").replace("_", "")
    mapping = {
        "open": "open",
        "openpartial": "openpartial",
        "partialfilled": "partial_filled",
        "completed": "complete",
        "complete": "complete",
        "cancelled": "cancelled",
        "canceled": "cancelled",
        "rejected": "rejected",
    }
    return mapping.get(low, raw.lower().replace(" ", "_")), raw


def _normalize_sahi_order_type(raw_order_type: Any) -> str:
    raw = str(raw_order_type or "").strip().upper()
    mapping = {
        "MKT": "MARKET",
        "MARKET": "MARKET",
        "LMT": "LIMIT",
        "LIMIT": "LIMIT",
        "SL-MKT": "STOPLOSS_MARKET",
        "SL-M": "STOPLOSS_MARKET",
        "SL-LMT": "STOPLOSS_LIMIT",
        "SL": "STOPLOSS_LIMIT",
    }
    return mapping.get(raw, raw)


def _normalize_sahi_txn_type(raw_txn: Any) -> str:
    raw = str(raw_txn or "").strip().upper()
    if raw in ("B", "BUY"):
        return "BUY"
    if raw in ("S", "SELL"):
        return "SELL"
    return raw


def _row_option_type(row: Dict[str, Any]) -> str:
    """Extract canonical 'CE' or 'PE' from a Sahi scrip master row."""
    opt = str(row.get("option_type") or "").strip().upper()
    if opt in ("CE", "C", "CALL"):
        return "CE"
    if opt in ("PE", "P", "PUT"):
        return "PE"
    sym = str(row.get("symbol") or "").strip().upper()
    if sym:
        parsed = parse_tradingsymbol(sym)
        if parsed.get("option_type") in ("CE", "PE"):
            return parsed["option_type"]
    return opt


def _lookup_instrument_row_by_symbol(api: Any, symbol: str, segment: str = SAHI_SEGMENT_NFO) -> Optional[Dict[str, Any]]:
    """Safely look up one scrip master row by exact symbol and segment."""
    if not symbol or not hasattr(api, "get_instruments_by_symbol"):
        return None
    try:
        matches = api.get_instruments_by_symbol(symbol, segment)
        if isinstance(matches, list) and matches:
            return matches[0]
        if not matches and segment:
            any_matches = api.get_instruments_by_symbol(symbol)
            if isinstance(any_matches, list) and any_matches:
                return any_matches[0]
    except Exception as exc:
        logger.debug("Sahi symbol lookup failed for %s (%s): %s", symbol, segment, exc)
    return None


def _lookup_instrument_row_by_id(api: Any, instrument_id: int) -> Optional[Dict[str, Any]]:
    """Safely look up one scrip master row by integer instrument id."""
    if instrument_id <= 0 or not hasattr(api, "get_instrument_by_id"):
        return None
    try:
        row = api.get_instrument_by_id(int(instrument_id))
        if isinstance(row, dict):
            return row
    except Exception as exc:
        logger.debug("Sahi id lookup failed for %s: %s", instrument_id, exc)
    return None


def _find_contract_in_scrip_master(
    instruments: List[Dict[str, Any]],
    expiry_date: date,
    strike: int,
    opt_type: str,
    underlying: str = "NIFTY",
) -> Optional[Dict[str, Any]]:
    """Locate exact NFO index option contract inside ``api.get_instruments()`` rows."""
    target_opt = opt_type.upper().strip()
    target_underlying = underlying.upper().strip()
    target_strike = int(round(float(strike)))
    expected_inst_type = "OPTIDX" if target_underlying in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY") else "OPTSTK"

    for row in instruments or []:
        if not isinstance(row, dict):
            continue
        seg = str(row.get("segment") or "").strip().upper()
        if seg and seg != SAHI_SEGMENT_NFO:
            continue
        inst_type = str(row.get("instrument_type") or "").strip().upper()
        if inst_type and inst_type != expected_inst_type:
            continue
        row_underlying = str(row.get("underlying_symbol") or row.get("underlying") or "").strip().upper()
        if row_underlying and row_underlying != target_underlying:
            continue
        if not row_underlying:
            sym_up = str(row.get("symbol") or "").strip().upper()
            if not sym_up.startswith(target_underlying):
                continue

        if _row_option_type(row) != target_opt:
            continue

        row_exp = _parse_sahi_expiry(row.get("expiry_date") or row.get("expiry"))
        if row_exp != expiry_date:
            continue

        try:
            row_strike = int(round(float(row.get("strike_price") or row.get("strike") or 0)))
        except (TypeError, ValueError):
            continue
        if row_strike != target_strike:
            continue

        return row
    return None


def _find_contract_in_option_chain(
    api: Any,
    expiry_iso: str,
    strike: int,
    opt_type: str,
    underlying: str = "NIFTY",
) -> Optional[Dict[str, Any]]:
    """Fallback lookup via Sahi option chain + ``get_instrument_by_id``."""
    if not hasattr(api, "get_option_chain") or not hasattr(api, "get_instruments"):
        return None
    target_underlying = underlying.upper().strip()
    nifty_id: Optional[int] = None
    for inst in api.get_instruments():
        if not isinstance(inst, dict):
            continue
        comp = str(inst.get("company_name") or "").strip().upper()
        sym = str(inst.get("symbol") or "").strip().upper()
        itype = str(inst.get("instrument_type") or "").strip().upper()
        if target_underlying == "NIFTY" and (comp in ("NIFTY 50", "NIFTY") or (itype == "IDX" and sym == "NIFTY")):
            nifty_id = int(inst["id"])
            break
    if not nifty_id:
        return None

    chain = api.get_option_chain(nifty_id, expiry_iso)
    side_key = "ce" if opt_type.upper().strip() == "CE" else "pe"
    target_strike_paise = int(round(float(strike) * 100))
    for row in (chain or {}).get("strikes", []):
        if not isinstance(row, dict):
            continue
        row_strike = int(row.get("strike") or 0)
        if row_strike not in (target_strike_paise, int(strike)):
            continue
        leg = row.get(side_key) or {}
        inst_id = leg.get("instrument_id")
        if inst_id:
            master_row = _lookup_instrument_row_by_id(api, int(inst_id))
            if master_row:
                return master_row
            sym = leg.get("symbol")
            if sym:
                return {"id": int(inst_id), "symbol": str(sym), "segment": SAHI_SEGMENT_NFO}
    return None


def resolve_sahi_option_contract(
    expiry_str: str,
    strike: int,
    option_type: str,
    token: Optional[str] = None,
    underlying: str = "NIFTY",
) -> Dict[str, Any]:
    """
    Resolve Sahi option contract details for paired BUY / monitor / exit orders.

    Never fabricates a live order symbol: live mode requires resolving exact
    ``id`` and ``symbol`` from Sahi's daily scrip master CSV (or option chain fallback).
    """
    opt = str(option_type or "").upper().strip()
    if opt not in ("CE", "PE"):
        raise ValueError(f"Invalid option type '{option_type}'. Expected 'CE' or 'PE'.")

    exp_date = _parse_sahi_expiry(expiry_str)
    if not exp_date:
        raise ValueError(f"Unable to parse expiry date '{expiry_str}' for Sahi contract resolution")
    expiry_iso = exp_date.isoformat()
    strike_int = int(round(float(strike)))
    is_mock = _is_sahi_mock(token)

    cache_key = (
        "MOCK" if is_mock else "LIVE",
        underlying.upper().strip(),
        expiry_iso,
        strike_int,
        opt,
    )
    if cache_key in _SAHI_CONTRACT_CACHE:
        return _SAHI_CONTRACT_CACHE[cache_key].copy()

    default_lot_size = int(os.getenv("NIFTY_LOT_SIZE", "65"))
    if is_mock:
        mock_sym = f"{underlying.upper().strip()}{exp_date:%d%b%y}{opt[0]}{strike_int}".upper()
        mock_tok = f"MOCK_SAHI_{strike_int}_{opt}"
        contract = {
            "token": mock_tok,
            "instrument_token": mock_tok,
            "symboltoken": mock_tok,
            "instrument_id": 0,
            "trading_symbol": mock_sym,
            "tradingsymbol": mock_sym,
            "symbol": mock_sym,
            "strike": strike_int,
            "option_type": opt,
            "expiry": expiry_iso,
            "exchange": SAHI_SEGMENT_NFO,
            "segment": SAHI_SEGMENT_NFO,
            "product": SAHI_PRODUCT_CARRYFORWARD,
            "lotsize": default_lot_size,
            "lot_size": default_lot_size,
            "tick_size": 0.05,
            "freeze_quantity": 1800,
        }
        _SAHI_CONTRACT_CACHE[cache_key] = contract
        return contract.copy()

    active_token = token or SahiAdapter().get_access_token()
    api = _create_sahi_client(active_token)

    instruments = api.get_instruments()
    row = _find_contract_in_scrip_master(
        instruments,
        expiry_date=exp_date,
        strike=strike_int,
        opt_type=opt,
        underlying=underlying,
    )
    if row is None:
        row = _find_contract_in_option_chain(
            api,
            expiry_iso=expiry_iso,
            strike=strike_int,
            opt_type=opt,
            underlying=underlying,
        )
    if row is None or not row.get("symbol") or row.get("id") in (None, ""):
        raise RuntimeError(
            f"Failed to resolve Sahi NFO contract in scrip master: "
            f"{underlying} {expiry_iso} {strike_int}{opt}"
        )

    inst_id = int(row["id"])
    sym = str(row["symbol"]).strip().upper()
    lot_size = int(row.get("lot_size") or default_lot_size)
    freeze_qty = int(row.get("freeze_quantity") or 0)
    try:
        tick_size = float(row.get("tick_size") or 0.05)
    except (TypeError, ValueError):
        tick_size = 0.05

    contract = {
        "token": str(inst_id),
        "instrument_token": str(inst_id),
        "symboltoken": str(inst_id),
        "instrument_id": inst_id,
        "trading_symbol": sym,
        "tradingsymbol": sym,
        "symbol": sym,
        "strike": strike_int,
        "option_type": opt,
        "expiry": expiry_iso,
        "exchange": str(row.get("segment") or SAHI_SEGMENT_NFO).upper(),
        "segment": str(row.get("segment") or SAHI_SEGMENT_NFO).upper(),
        "product": SAHI_PRODUCT_CARRYFORWARD,
        "lotsize": lot_size,
        "lot_size": lot_size,
        "tick_size": tick_size,
        "freeze_quantity": freeze_qty,
    }
    _SAHI_CONTRACT_CACHE[cache_key] = contract
    return contract.copy()


class SahiAdapter(BrokerAdapter):
    """Unified BrokerAdapter implementation backed by ``sahiapi.SahiAPI``."""

    name = "sahi"

    def get_access_token(self, redis_client: Optional[Any] = None) -> str:
        """
        Retrieve Sahi bearer access token from Redis (or environment fallback).

        Respects ``is_valid_sahi_token`` when explicitly flagged false/no/0.
        """
        if _is_sahi_mock():
            return MOCK_TOKEN

        redis_key = os.getenv("SAHI_REDIS_KEY", DEFAULT_SAHI_REDIS_KEY)
        validity_key = os.getenv("SAHI_VALIDITY_KEY", DEFAULT_SAHI_VALIDITY_KEY)

        r = redis_client
        if r is None:
            try:
                from config import get_redis_client
                r = get_redis_client()
            except Exception:
                r = None

        if r is not None:
            try:
                validity_raw = r.get(validity_key)
                if isinstance(validity_raw, bytes):
                    validity_raw = validity_raw.decode("utf-8", "replace")
                validity_str = str(validity_raw).strip().lower() if validity_raw is not None else None
                if validity_str in ("no", "false", "0"):
                    logger.warning(
                        "Sahi Redis validity flag %s=%r indicates token is invalid/expired.",
                        validity_key,
                        validity_raw,
                    )
                else:
                    raw_tok = r.get(redis_key)
                    if isinstance(raw_tok, bytes):
                        raw_tok = raw_tok.decode("utf-8", "replace")
                    if raw_tok and str(raw_tok).strip():
                        return str(raw_tok).strip()
            except Exception as exc:
                logger.debug("Failed to read Sahi token from Redis: %s", exc)

        for env_key in ("SAHI_ACCESS_TOKEN", "sahi_access_token"):
            val = os.getenv(env_key)
            if val and val.strip():
                return val.strip()

        raise RuntimeError(
            f"No access token found for Sahi. Checked Redis ({redis_key}, {validity_key}) "
            "and env (SAHI_ACCESS_TOKEN)."
        )

    def _client(self, token: str):
        return _create_sahi_client(token, timeout=REQUEST_TIMEOUT)

    def get_available_funds(self, token: str) -> float:
        """
        Return spendable INR cash for NFO option buying (``available.options_buying.equity_fno``).

        Converts Sahi integer paise response into INR floats.
        """
        if token == MOCK_TOKEN:
            mock_funds = os.getenv("MOCK_AVAILABLE_FUNDS")
            return float(mock_funds) if mock_funds is not None else 500000.0

        api = self._client(token)
        funds = api.get_funds()
        if not isinstance(funds, dict):
            raise RuntimeError(f"Unexpected Sahi get_funds() payload: {funds!r}")

        available = funds.get("available")
        if not isinstance(available, dict):
            raise RuntimeError(f"Sahi funds response missing 'available' object: {funds}")
        options_buying = available.get("options_buying")
        if not isinstance(options_buying, dict) or options_buying.get("equity_fno") is None:
            raise RuntimeError(f"Sahi funds response missing 'available.options_buying.equity_fno': {funds}")

        return round(float(options_buying["equity_fno"]) / 100.0, 2)

    def fetch_positions(self, token: str) -> Dict[str, Any]:
        """Fetch and normalize Sahi positions (values converted from paise to INR)."""
        if token == MOCK_TOKEN:
            return {"status": "success", "data": []}

        api = self._client(token)
        resp = api.get_positions()
        if not isinstance(resp, dict) or not isinstance(resp.get("positions"), list):
            raise RuntimeError(f"Unexpected Sahi get_positions() response: {resp!r}")

        normalized: List[Dict[str, Any]] = []
        for p in resp["positions"]:
            if not isinstance(p, dict):
                continue
            seg = str(p.get("exchange_segment") or "").strip().upper()
            if seg and seg not in DERIVATIVE_EXCHANGES:
                continue

            norm_p = dict(p)
            inst_id = p.get("instrument_id")
            tok = str(inst_id) if inst_id not in (None, "") else ""
            sym = str(p.get("symbol") or "").strip().upper()
            prod = str(p.get("product") or SAHI_PRODUCT_CARRYFORWARD).strip().upper()

            net_qty = int(_to_float(p.get("net_qty"), 0.0))
            cf_buy = int(_to_float(p.get("cf_buy_qty"), 0.0))
            cf_sell = int(_to_float(p.get("cf_sell_qty"), 0.0))
            day_buy = int(_to_float(p.get("day_buy_qty"), 0.0))
            day_sell = int(_to_float(p.get("day_sell_qty"), 0.0))

            avg_inr = 0.0
            for price_key in (
                "net_avg_price",
                "open_buy_avg_price",
                "total_buy_avg_price",
                "day_buy_avg_price",
                "cf_buy_avg_price",
            ):
                candidate = _paise_to_inr(p.get(price_key))
                if candidate > 0:
                    avg_inr = candidate
                    break

            day_sell_price_inr = _paise_to_inr(p.get("day_sell_avg_price"))
            day_sell_val_inr = _paise_to_inr(p.get("day_sell_amt"))
            realised_pnl_inr = _paise_to_inr(p.get("realised_pnl"))

            norm_p["instrument_token"] = tok
            norm_p["symboltoken"] = tok
            norm_p["instrument_id"] = int(inst_id) if str(inst_id or "").isdigit() else inst_id
            norm_p["tradingsymbol"] = sym
            norm_p["trading_symbol"] = sym
            norm_p["symbol"] = sym
            norm_p["exchange"] = seg or SAHI_SEGMENT_NFO
            norm_p["product"] = prod
            norm_p["producttype"] = prod
            norm_p["quantity"] = net_qty
            norm_p["net_quantity"] = net_qty
            norm_p["netqty"] = net_qty
            norm_p["overnight_buy_quantity"] = cf_buy
            norm_p["overnight_sell_quantity"] = cf_sell
            norm_p["day_buy_quantity"] = day_buy
            norm_p["day_sell_quantity"] = day_sell
            norm_p["buy_price"] = avg_inr
            norm_p["average_price"] = avg_inr
            norm_p["sell_price"] = day_sell_price_inr
            norm_p["day_sell_price"] = day_sell_price_inr
            norm_p["day_sell_value"] = day_sell_val_inr
            norm_p["realised_pnl"] = realised_pnl_inr

            # Attach exact contract attributes from scrip master or symbol parsing
            master_row = None
            if str(inst_id or "").isdigit():
                master_row = _lookup_instrument_row_by_id(api, int(inst_id))
            if master_row is None and sym:
                master_row = _lookup_instrument_row_by_symbol(api, sym, seg or SAHI_SEGMENT_NFO)

            if master_row:
                exp_d = _parse_sahi_expiry(master_row.get("expiry_date") or master_row.get("expiry"))
                if exp_d is not None:
                    norm_p["expiry"] = exp_d.isoformat()
                if master_row.get("strike_price") not in (None, ""):
                    try:
                        norm_p["strike"] = int(round(float(master_row["strike_price"])))
                    except (TypeError, ValueError):
                        pass
                opt = _row_option_type(master_row)
                if opt in ("CE", "PE"):
                    norm_p["option_type"] = opt
                if master_row.get("underlying_symbol"):
                    norm_p["underlying"] = str(master_row["underlying_symbol"]).strip().upper()
            elif sym:
                det = parse_tradingsymbol(sym)
                if det.get("strike") and det["strike"] != "0":
                    norm_p.setdefault("strike", int(det["strike"]))
                if det.get("option_type") in ("CE", "PE"):
                    norm_p.setdefault("option_type", det["option_type"])
                if det.get("underlying"):
                    norm_p.setdefault("underlying", det["underlying"])
                exp_d = _parse_sahi_expiry(det.get("expiry"))
                if exp_d is not None:
                    norm_p.setdefault("expiry", exp_d.isoformat())

            normalized.append(norm_p)

        return {"status": "success", "data": normalized}

    def fetch_order_book(self, token: str) -> List[Dict[str, Any]]:
        """Fetch today's Sahi order book and normalize into standard schema (INR prices)."""
        if token == MOCK_TOKEN:
            return []

        api = self._client(token)
        resp = api.get_order_list()
        if not isinstance(resp, dict) or not isinstance(resp.get("orders"), list):
            raise RuntimeError(f"Unexpected Sahi get_order_list() response: {resp!r}")

        normalized_orders: List[Dict[str, Any]] = []
        for o in resp["orders"]:
            if not isinstance(o, dict):
                continue
            norm_o = dict(o)
            oid = str(o.get("order_id") or "").strip()
            sym = str(o.get("symbol") or "").strip().upper()
            seg = str(o.get("exchange_segment") or SAHI_SEGMENT_NFO).strip().upper()

            status, raw_status = _normalize_sahi_order_status(o.get("status"))
            ttype = _normalize_sahi_txn_type(o.get("txn_type"))
            otype = _normalize_sahi_order_type(o.get("order_type"))
            prod = str(o.get("product") or SAHI_PRODUCT_CARRYFORWARD).strip().upper()

            qty = int(_to_float(o.get("qty"), 0.0))
            filled = int(_to_float(o.get("filled_qty"), 0.0))
            pending = max(0, qty - filled) if status in ("open", "openpartial") else 0

            price_inr = _paise_to_inr(o.get("price"))
            trig_inr = _paise_to_inr(o.get("trigger_price"))
            avg_inr = _paise_to_inr(o.get("avg_price"))

            tok = ""
            if sym:
                row = _lookup_instrument_row_by_symbol(api, sym, seg)
                if row and row.get("id") not in (None, ""):
                    tok = str(row["id"])

            norm_o["order_id"] = oid
            norm_o["orderid"] = oid
            norm_o["instrument_token"] = tok
            norm_o["symboltoken"] = tok
            norm_o["trading_symbol"] = sym
            norm_o["tradingsymbol"] = sym
            norm_o["symbol"] = sym
            norm_o["exchange"] = seg
            norm_o["status"] = status
            norm_o["orderstatus"] = status
            norm_o["raw_status"] = raw_status
            norm_o["transaction_type"] = ttype
            norm_o["transactiontype"] = ttype
            norm_o["order_type"] = otype
            norm_o["ordertype"] = otype
            norm_o["product"] = prod
            norm_o["producttype"] = prod
            norm_o["quantity"] = qty
            norm_o["filled_quantity"] = filled
            norm_o["pending_quantity"] = pending
            norm_o["price"] = price_inr
            norm_o["trigger_price"] = trig_inr
            norm_o["triggerprice"] = trig_inr
            norm_o["average_price"] = avg_inr if avg_inr > 0 else price_inr
            norm_o["tag"] = ""

            normalized_orders.append(norm_o)

        return parse_order_book(normalized_orders)

    def fetch_ltp(
        self,
        token: str,
        instrument_token: str,
        trading_symbol: str = "",
        exchange: str = "NFO",
    ) -> Optional[float]:
        """Fetch LTP from Sahi market data API (converted from paise to INR)."""
        if token == MOCK_TOKEN:
            return None

        api = self._client(token)
        inst_id: Optional[int] = None
        tok_str = str(instrument_token or "").strip()
        if tok_str.isdigit():
            inst_id = int(tok_str)
        else:
            sym = str(trading_symbol or "").strip().upper()
            if not sym and tok_str and not tok_str.startswith("MOCK"):
                sym = tok_str.upper()
            if sym:
                row = _lookup_instrument_row_by_symbol(api, sym, str(exchange or SAHI_SEGMENT_NFO).upper())
                if row and str(row.get("id") or "").isdigit():
                    inst_id = int(row["id"])

        if not inst_id or inst_id <= 0:
            logger.debug("Sahi fetch_ltp: could not resolve numeric instrument_id for token=%r symbol=%r", instrument_token, trading_symbol)
            return None

        try:
            resp = api.get_ltp(inst_id)
            data = (resp or {}).get("data") if isinstance(resp, dict) else None
            entry = (data or {}).get(str(inst_id)) if isinstance(data, dict) else None
            if isinstance(entry, dict) and entry.get("last_trade_price") is not None:
                ltp_inr = _paise_to_inr(entry.get("last_trade_price"))
                if ltp_inr > 0:
                    return ltp_inr
        except Exception as exc:
            logger.debug("Sahi fetch_ltp failed for instrument_id=%s: %s", inst_id, exc)
        return None

    def _resolve_order_symbol_and_product(
        self,
        api: Any,
        position_or_contract: Dict[str, Any],
        product: Optional[str] = None,
    ) -> Tuple[str, str, str]:
        """Extract ``(symbol, exchange_segment, product)`` resolving symbol via scrip master if needed."""
        sym = str(
            position_or_contract.get("symbol")
            or position_or_contract.get("trading_symbol")
            or position_or_contract.get("tradingsymbol")
            or ""
        ).strip().upper()
        seg = str(
            position_or_contract.get("segment")
            or position_or_contract.get("exchange_segment")
            or position_or_contract.get("exchange")
            or SAHI_SEGMENT_NFO
        ).strip().upper()
        if seg == "NSE_FO":
            seg = SAHI_SEGMENT_NFO
        elif seg == "BSE_FO":
            seg = "BFO"

        if not sym:
            raw_tok = str(
                position_or_contract.get("instrument_id")
                or position_or_contract.get("instrument_token")
                or position_or_contract.get("symboltoken")
                or position_or_contract.get("token")
                or ""
            ).strip()
            if raw_tok.isdigit():
                row = _lookup_instrument_row_by_id(api, int(raw_tok))
                if row and row.get("symbol"):
                    sym = str(row["symbol"]).strip().upper()
                    seg = str(row.get("segment") or seg).strip().upper()

        prod = product or self.get_exit_product(position_or_contract) or SAHI_PRODUCT_CARRYFORWARD
        return sym, seg, prod

    def _submit_order(
        self,
        action: str,
        api: Any,
        *,
        exchange_segment: str,
        symbol: str,
        txn_type: str,
        qty: int,
        order_type: str,
        product: str,
        price_paise: int = 0,
        trigger_paise: Optional[int] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "exchange_segment": exchange_segment,
            "symbol": symbol,
            "txn_type": txn_type,
            "qty": int(qty),
            "order_type": order_type,
            "product": product,
            "validity": "DAY",
            "price": int(price_paise),
        }
        if trigger_paise is not None:
            payload["trigger_price"] = int(trigger_paise)

        try:
            resp = api.place_order(**payload)
        except Exception as exc:
            err_msg = str(exc)
            logger.error("Sahi %s failed (%s): %s", action, _exception_class_name(exc), err_msg)
            return {
                "action": action,
                "request": payload,
                "success": False,
                "order_id": None,
                "unknown_state": _is_timeout_exception(exc),
                "http_status": getattr(exc, "status", None),
                "error": err_msg,
            }

        order_ids = (resp or {}).get("order_ids") if isinstance(resp, dict) else None
        oid = str(order_ids[0]) if isinstance(order_ids, list) and order_ids else None
        if not oid:
            return {
                "action": action,
                "request": payload,
                "success": False,
                "order_id": None,
                "error": f"Sahi place_order returned no order_ids: {resp!r}",
                "response": resp,
            }
        return {
            "action": action,
            "request": payload,
            "success": True,
            "order_id": oid,
            "response": resp,
        }

    def place_market_order(
        self,
        token: str,
        contract: Dict[str, Any],
        quantity: int,
        transaction_type: str = "BUY",
        tag: str = "AUTO-BUY",
    ) -> Dict[str, Any]:
        """Place a MARKET (``MKT`` with Sahi auto market protection) BUY or SELL order."""
        ttype = "B" if str(transaction_type).upper() in ("B", "BUY") else "S"
        action_name = "place_market_buy" if ttype == "B" else "place_market_sell"
        qty_int = int(quantity)
        freeze_qty = int(contract.get("freeze_quantity") or 0)
        if freeze_qty > 0 and qty_int > freeze_qty:
            return {
                "action": action_name,
                "success": False,
                "order_id": None,
                "error": f"Sahi order blocked: qty={qty_int} exceeds freeze_quantity={freeze_qty}",
            }

        if token == MOCK_TOKEN:
            mock_oid = f"mock_sahi_{int(time.time() * 1000)}"
            return {
                "action": action_name,
                "success": True,
                "order_id": mock_oid,
                "status": "submitted",
                "response": {"order_ids": [mock_oid]},
            }

        api = self._client(token)
        sym, seg, prod = self._resolve_order_symbol_and_product(api, contract, product=contract.get("product"))
        if not sym:
            return {
                "action": action_name,
                "success": False,
                "order_id": None,
                "error": f"Sahi order blocked: missing scrip-master symbol in contract={contract!r}",
            }
        return self._submit_order(
            action_name,
            api,
            exchange_segment=seg,
            symbol=sym,
            txn_type=ttype,
            qty=qty_int,
            order_type="MKT",
            product=prod,
            price_paise=0,
        )

    def place_exit_order_market(
        self,
        token: str,
        position: Dict[str, Any],
        target_qty: int,
        product: Optional[str] = None,
        tag: str = "AUTO-EXIT",
    ) -> Dict[str, Any]:
        """Place an immediate MARKET (``MKT``) SELL order via Sahi."""
        if token == MOCK_TOKEN:
            mock_oid = f"mock_sahi_{int(time.time() * 1000)}"
            return {
                "action": "place_market",
                "success": True,
                "order_id": mock_oid,
                "response": {"order_ids": [mock_oid]},
            }

        api = self._client(token)
        sym, seg, prod = self._resolve_order_symbol_and_product(api, position, product=product)
        if not sym:
            return {
                "action": "place_market",
                "success": False,
                "order_id": None,
                "error": f"Sahi market exit blocked: missing symbol on position={position!r}",
            }
        return self._submit_order(
            "place_market",
            api,
            exchange_segment=seg,
            symbol=sym,
            txn_type="S",
            qty=int(target_qty),
            order_type="MKT",
            product=prod,
            price_paise=0,
        )

    def place_exit_order_slm(
        self,
        token: str,
        position: Dict[str, Any],
        target_qty: int,
        trigger_price: float,
        product: Optional[str] = None,
        tag: str = "AUTO-EXIT",
    ) -> Dict[str, Any]:
        """Place a Stop-Loss Market (``SL-MKT``) SELL order via Sahi (trigger in integer paise)."""
        trigger_paise = _inr_to_paise(trigger_price)
        if trigger_paise <= 0:
            return {
                "action": "place",
                "success": False,
                "order_id": None,
                "error": f"Sahi SL-MKT blocked: trigger_price must be positive ({trigger_price})",
            }

        if token == MOCK_TOKEN:
            mock_oid = f"mock_sahi_{int(time.time() * 1000)}"
            return {
                "action": "place",
                "success": True,
                "order_id": mock_oid,
                "response": {"order_ids": [mock_oid]},
            }

        api = self._client(token)
        sym, seg, prod = self._resolve_order_symbol_and_product(api, position, product=product)
        if not sym:
            return {
                "action": "place",
                "success": False,
                "order_id": None,
                "error": f"Sahi SL-MKT blocked: missing symbol on position={position!r}",
            }
        return self._submit_order(
            "place",
            api,
            exchange_segment=seg,
            symbol=sym,
            txn_type="S",
            qty=int(target_qty),
            order_type="SL-MKT",
            product=prod,
            price_paise=0,
            trigger_paise=trigger_paise,
        )

    def modify_exit_order_slm(
        self,
        token: str,
        order: Dict[str, Any],
        target_qty: int,
        trigger_price: float,
        tag: str = "AUTO-EXIT",
    ) -> Dict[str, Any]:
        """Modify an existing Sahi ``Open``/``OpenPartial`` SL-MKT order."""
        trigger_paise = _inr_to_paise(trigger_price)
        if trigger_paise <= 0:
            return {
                "action": "modify",
                "success": False,
                "order_id": None,
                "error": f"Sahi modify blocked: trigger_price must be positive ({trigger_price})",
            }
        total_qty = order_filled_quantity(order) + int(target_qty)
        oid = str(order.get("order_id") or order.get("orderid") or "").strip()

        if token == MOCK_TOKEN:
            return {
                "action": "modify",
                "success": True,
                "order_id": oid,
                "response": {"order_id": oid},
            }

        api = self._client(token)
        payload = {
            "qty": int(total_qty),
            "order_type": "SL-MKT",
            "price": 0,
            "trigger_price": int(trigger_paise),
        }
        try:
            resp = api.modify_order(oid, **payload)
            return {
                "action": "modify",
                "request": payload,
                "success": True,
                "order_id": str((resp or {}).get("order_id") or oid),
                "response": resp,
            }
        except Exception as exc:
            err_msg = str(exc)
            logger.error("Sahi modify_order(%s) failed (%s): %s", oid, _exception_class_name(exc), err_msg)
            return {
                "action": "modify",
                "request": payload,
                "success": False,
                "order_id": None,
                "unknown_state": _is_timeout_exception(exc),
                "http_status": getattr(exc, "status", None),
                "error": err_msg,
            }

    def cancel_order(
        self,
        token: str,
        order_id: str,
        variety: str = "STOPLOSS",
    ) -> Dict[str, Any]:
        """Cancel a Sahi ``Open``/``OpenPartial`` order via ``DELETE /v1/orders/{order_id}``."""
        oid = str(order_id)
        if token == MOCK_TOKEN:
            return {
                "action": "cancel",
                "order_id": oid,
                "success": True,
                "http_status": 204,
            }

        api = self._client(token)
        try:
            api.cancel_order(oid)
            return {
                "action": "cancel",
                "order_id": oid,
                "success": True,
                "http_status": 204,
            }
        except Exception as exc:
            err_msg = str(exc)
            logger.error("Sahi cancel_order(%s) failed (%s): %s", oid, _exception_class_name(exc), err_msg)
            return {
                "action": "cancel",
                "order_id": oid,
                "success": False,
                "unknown_state": _is_timeout_exception(exc),
                "http_status": getattr(exc, "status", None),
                "error": err_msg,
            }

    def get_exit_product(
        self,
        position: Dict[str, Any],
        cli_product: Optional[str] = None,
    ) -> Optional[str]:
        """Resolve valid Sahi NFO product code (``'M'`` carry-forward or ``'I'`` intraday)."""
        raw = str(position.get("product") or position.get("producttype") or "").upper().strip()
        if raw in ("M", "CARRYFORWARD", "NRML", "CNC", "D"):
            return SAHI_PRODUCT_CARRYFORWARD
        if raw in ("I", "INTRADAY", "MIS"):
            return SAHI_PRODUCT_INTRADAY
        if cli_product:
            cli = str(cli_product).upper().strip()
            if cli in ("M", "I"):
                return cli
            if cli in ("CARRYFORWARD", "NRML", "D", "CNC"):
                return SAHI_PRODUCT_CARRYFORWARD
            if cli in ("INTRADAY", "MIS"):
                return SAHI_PRODUCT_INTRADAY
        return SAHI_PRODUCT_CARRYFORWARD
