"""
common/kotak_neo_adapter.py - Kotak Neo Trade API v2 Adapter.

Provides a polymorphic broker interface for Kotak Neo Trade API v2:
- Reads credentials & session tokens from Redis Cloud (key: 'kotak_access_token')
  populated daily by generate_trading_keys/kotak_generate_session.py.
- Normalizes positions and order books into the standard strategy schema.
- Fetches live LTP quotes via Kotak's neosymbol quotes API.
- Places, modifies, and cancels SL-M and MARKET exit orders with form-urlencoded
  payloads complying with Kotak Neo Trade API v2 specifications.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import math
import os
import re
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import urlsplit

import requests

from common.http_client import http_get, http_post
from common.broker_adapters import (
    BrokerAdapter,
    MOCK_TOKEN,
    REQUEST_TIMEOUT,
    _to_float,
    order_filled_quantity,
    parse_order_book,
    round_to_tick,
)

logger = logging.getLogger("kotak_neo_adapter")

DEFAULT_KOTAK_BASE_URL = "https://gw-napi.kotaksecurities.com"
DEFAULT_KOTAK_REDIS_KEY = "kotak_access_token"
NEO_FIN_KEY = "neotradeapi"
DEFAULT_KOTAK_STOP_LIMIT_BUFFER_PCT = 2.0
_IST = timezone(timedelta(hours=5, minutes=30))
FNO_MASTER_CACHE_VERSION = 3
RAW_RESPONSE_LOG_LIMIT = 2000


def _log_broker_response(
    operation: str,
    method: str,
    url: str,
    resp: Any,
    request_data: Optional[Dict[str, Any]] = None,
) -> None:
    """Log the raw HTTP response of a Kotak API call without exposing auth headers."""
    path = urlsplit(url).path
    try:
        status = resp.status_code
    except Exception:
        status = "?"
    try:
        body = str(resp.text)
    except Exception:
        body = "<unreadable body>"
    request_part = ""
    if request_data is not None:
        request_part = f" request={json.dumps(request_data, default=str)[:RAW_RESPONSE_LOG_LIMIT]}"
    logger.info(
        "Kotak %s: %s %s HTTP %s%s response=%s",
        operation,
        method,
        path,
        status,
        request_part,
        body[:RAW_RESPONSE_LOG_LIMIT],
    )


def _first_positive_float(row: Dict[str, Any], keys: Tuple[str, ...]) -> float:
    """Return the first positive float value among candidate keys, else 0.0."""
    for key in keys:
        val = _to_float(row.get(key))
        if val > 0:
            return val
    return 0.0

# NSE Weekly Option Month Code Mapping: Jan-Sep -> 1-9, Oct -> O, Nov -> N, Dec -> D
MONTH_CODE_MAP: Dict[int, str] = {
    1: "1",
    2: "2",
    3: "3",
    4: "4",
    5: "5",
    6: "6",
    7: "7",
    8: "8",
    9: "9",
    10: "O",
    11: "N",
    12: "D",
}

_KOTAK_CONTRACT_CACHE: Dict[Tuple[str, int, str], Dict[str, Any]] = {}


def parse_expiry_to_date(expiry_val: Any) -> Optional[date]:
    """Parse various expiry date representations into a datetime.date object."""
    if isinstance(expiry_val, datetime):
        return expiry_val.date()
    if isinstance(expiry_val, date):
        return expiry_val
    if not expiry_val:
        return None
    raw = str(expiry_val).strip()
    # ISO YYYY-MM-DD
    if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
        try:
            return datetime.strptime(raw, "%Y-%m-%d").date()
        except ValueError:
            pass
    # Compact YYYYMMDD
    if re.match(r"^\d{8}$", raw):
        try:
            return datetime.strptime(raw, "%Y%m%d").date()
        except ValueError:
            pass
    # DDMMMYYYY (e.g. 06NOV2026)
    if re.match(r"^\d{1,2}[A-Za-z]{3}\d{4}$", raw):
        try:
            return datetime.strptime(raw, "%d%b%Y").date()
        except ValueError:
            pass
    # DD-Mon-YYYY or Kotak expDt ("08 Dec, 2026") and other common formats
    for fmt in ("%d-%b-%Y", "%d %b %Y", "%d %b, %Y", "%d/%m/%Y", "%d-%m-%Y", "%d%b%y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            pass
    # Kotak epoch fields (`exp`, `expDtSsb`, `lExpiryDate`) are seconds or ms (int or float) in IST
    if re.match(r"^\d{10,13}(\.\d+)?$", raw):
        epoch = float(raw)
        if epoch > 1e11:
            epoch /= 1000
        return datetime.fromtimestamp(epoch, _IST).date()
    return None


def is_monthly_expiry(expiry_date: date) -> bool:
    """
    Check if expiry date is the monthly expiry for that month.
    Accounts for Monday-holiday shifts (preponed from Tuesday) as well as
    adding 7 days rolling into the subsequent month.
    """
    scheduled = expiry_date + timedelta(days=1) if expiry_date.weekday() == 0 else expiry_date
    return (scheduled + timedelta(days=7)).month != scheduled.month


def format_kotak_trading_symbol(
    expiry: Union[date, datetime, str],
    strike: int,
    option_type: str,
    is_monthly: Optional[bool] = None,
    underlying: str = "NIFTY",
) -> str:
    """
    Format NSE option trading symbol for Kotak Neo API.

    Rules per NSE / Kotak Neo specifications:
      - Weekly Expiry: UNDERLYING + YY + M + DD + STRIKE + CE/PE
        * YY: 2-digit year (e.g., '26')
        * M: 1-9 (Jan-Sep), 'O' (Oct), 'N' (Nov), 'D' (Dec)
        * DD: 2-digit date (e.g., '06')
        * Example: NIFTY26N0624500CE
      - Monthly Expiry: UNDERLYING + YY + MMM + STRIKE + CE/PE
        * YY: 2-digit year (e.g., '26')
        * MMM: 3-letter month uppercase (e.g., 'NOV')
        * Example: NIFTY26NOV24500CE
    """
    d = parse_expiry_to_date(expiry)
    if not d:
        raise ValueError(f"Unable to parse expiry date '{expiry}' for Kotak Neo symbol")

    yy = d.strftime("%y")
    strike_int = int(round(float(strike)))
    opt = option_type.upper().strip()
    if opt not in ("CE", "PE"):
        raise ValueError(f"Invalid option type '{option_type}'. Expected 'CE' or 'PE'.")

    monthly = is_monthly if is_monthly is not None else is_monthly_expiry(d)
    if monthly:
        mmm = d.strftime("%b").upper()
        return f"{underlying}{yy}{mmm}{strike_int}{opt}"
    else:
        m_code = MONTH_CODE_MAP.get(d.month)
        if not m_code:
            raise ValueError(f"Invalid month {d.month} in expiry date {d}")
        dd = d.strftime("%d")
        return f"{underlying}{yy}{m_code}{dd}{strike_int}{opt}"


def resolve_kotak_option_contract(
    expiry_str: str,
    strike: int,
    option_type: str,
    token: Optional[str] = None,
    is_monthly: Optional[bool] = None,
    underlying: str = "NIFTY",
) -> Dict[str, Any]:
    """
    Resolve Kotak Neo option contract details for paired MARKET BUY orders.
    Returns normalized contract dictionary compatible with entry_order_manager.
    """
    is_mock = (
        token == MOCK_TOKEN
        or os.getenv("TEST_MODE") == "true"
        or os.getenv("MOCK_BROKER") == "true"
    )
    cache_key = (
        "MOCK" if is_mock else "LIVE",
        underlying.upper(),
        str(expiry_str).upper(),
        int(strike),
        option_type.upper(),
    )
    if cache_key in _KOTAK_CONTRACT_CACHE:
        return _KOTAK_CONTRACT_CACHE[cache_key].copy()

    trading_symbol = format_kotak_trading_symbol(
        expiry=expiry_str,
        strike=strike,
        option_type=option_type,
        is_monthly=is_monthly,
        underlying=underlying,
    )
    if is_mock:
        tok = f"MOCK_KOTAK_{strike}_{option_type.upper()}"
    else:
        # Live: the order payload / resolution needs the numeric instrument key from the daily F&O master.
        # Fail closed: an unresolved contract must never reach order placement.
        if not token:
            token = KotakNeoAdapter().get_access_token()
        tok = lookup_kotak_fno_token(trading_symbol, token)

    contract = {
        "token": tok,
        "instrument_token": tok,
        "symboltoken": tok,
        "trading_symbol": trading_symbol,
        "tradingsymbol": trading_symbol,
        "strike": int(strike),
        "option_type": option_type.upper(),
        "exchange": "NSE_FO",
        "product": "NRML",
        "lotsize": int(os.getenv("NIFTY_LOT_SIZE", "65")),
    }
    _KOTAK_CONTRACT_CACHE[cache_key] = contract
    return contract.copy()


KOTAK_MASTER_PATH = "/script-details/1.0/masterscrip/file-paths"
_KOTAK_TOKEN_COLUMNS = ("pSymbol", "tok", "token", "instrument_token", "symboltoken")
_KOTAK_SYMBOL_COLUMNS = ("pTrdSymbol", "trdSym", "tradingsymbol", "trading_symbol")
_KOTAK_MASTER_MEM: Dict[str, str] = {}
_KOTAK_MASTER_MEM_DATE: Optional[date] = None


def _find_fno_csv_url(payload: Any) -> Optional[str]:
    """Locate the NSE F&O scrip-master CSV URL inside the masterscrip/file-paths response."""
    candidates: List[Tuple[str, str]] = []

    def _collect(value: Any, hint: str = "") -> None:
        if isinstance(value, str):
            candidates.append((value.strip(), hint))
        elif isinstance(value, dict):
            labels = [
                str(nested).lower()
                for key, nested in value.items()
                if key.lower() in ("name", "filename", "file_name", "exchange", "segment")
                and isinstance(nested, str)
            ]
            obj_hint = f"{hint} {' '.join(labels)}"
            for key, nested in value.items():
                _collect(nested, f"{obj_hint} {str(key).lower()}")
        elif isinstance(value, list):
            for nested in value:
                _collect(nested, hint)

    if isinstance(payload, dict) and isinstance(payload.get("data"), dict) and "filesPaths" in payload["data"]:
        _collect(payload["data"]["filesPaths"])
    if not candidates:
        _collect(payload)

    for candidate, hint in candidates:
        low = candidate.lower()
        has_fno = ("nse_fo" in low) or ("fno" in low) or ("nse_fo" in hint) or ("fno" in hint)
        is_path = low.startswith(("http://", "https://", "/")) or ".csv" in low
        if has_fno and is_path:
            return candidate
    return None


def _parse_master_csv(text: str) -> Dict[str, str]:
    """Map trading symbol -> instrument key from the F&O master CSV. Raises if columns are missing."""
    reader = csv.DictReader(io.StringIO(text))
    fields = [field.strip().rstrip(";") for field in (reader.fieldnames or [])]
    reader.fieldnames = fields
    tok_col = next((c for c in _KOTAK_TOKEN_COLUMNS if c in fields), None)
    sym_col = next((c for c in _KOTAK_SYMBOL_COLUMNS if c in fields), None)
    if not tok_col or not sym_col:
        raise RuntimeError(f"Kotak F&O master: expected token/symbol columns, found {fields[:12]}")
    mapping: Dict[str, str] = {}
    for row in reader:
        sym = str(row.get(sym_col) or "").strip().upper()
        tok = str(row.get(tok_col) or "").strip()
        if sym and tok:
            mapping[sym] = tok
    return mapping


def lookup_kotak_fno_token(trading_symbol: str, token: str) -> str:
    """
    Resolve the Kotak instrument key (tk) for an F&O trading symbol.
    Source: masterscrip/file-paths -> fno CSV, versioned per IST day in CACHE_DIR/temp.
    """
    global _KOTAK_MASTER_MEM_DATE
    today_ist = datetime.now(_IST).date()
    if _KOTAK_MASTER_MEM_DATE is not None and _KOTAK_MASTER_MEM_DATE != today_ist:
        _KOTAK_MASTER_MEM.clear()
        _KOTAK_CONTRACT_CACHE.clear()

    sym = str(trading_symbol or "").strip().upper()
    if sym in _KOTAK_MASTER_MEM:
        return _KOTAK_MASTER_MEM[sym]

    adapter = KotakNeoAdapter()
    cache_dir = os.environ.get("CACHE_DIR") or tempfile.gettempdir()
    cache_path = os.path.join(cache_dir, f"nifty50_kotak_fno_master_{today_ist:%Y%m%d}.json")

    mapping: Optional[Dict[str, str]] = None
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                cached = json.load(f)
                if (
                    isinstance(cached, dict)
                    and cached.get("cache_version") == FNO_MASTER_CACHE_VERSION
                    and isinstance(cached.get("mapping"), dict)
                ):
                    mapping = cached["mapping"]
                else:
                    logger.info("Ignoring outdated Kotak F&O master cache %s", cache_path)
        except Exception as exc:
            logger.warning("Ignoring unreadable Kotak master cache %s: %s", cache_path, exc)

    if not mapping or sym not in mapping:
        mapping = adapter.fetch_fno_master(token)
        try:
            tmp_path = cache_path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "cache_version": FNO_MASTER_CACHE_VERSION,
                        "mapping": mapping,
                        "cached_at": today_ist.isoformat(),
                    },
                    f,
                )
            os.replace(tmp_path, cache_path)
        except Exception as exc:
            logger.warning("Could not cache Kotak F&O master: %s", exc)

    if sym not in mapping:
        raise RuntimeError(f"Kotak F&O master has no instrument key for {sym}")
    _KOTAK_MASTER_MEM_DATE = today_ist
    _KOTAK_MASTER_MEM.update(mapping)
    return mapping[sym]


def build_jdata_payload(
    *,
    transaction_type: str,
    instrument_key: str = "",
    trading_symbol: str,
    quantity: int,
    product: str,
    price_type: str = "MKT",
    price: float = 0.0,
    trigger_price: float = 0.0,
) -> Dict[str, str]:
    """
    Build the F&O order jData object matching Kotak Neo Trade API v2 (and scalper-pro).
    Sent form-encoded as a single 'jData' field to /quick/order/rule/ms/place.
    """
    ttype = "B" if str(transaction_type).upper() in ("B", "BUY") else "S"
    req_pt = str(price_type or "MKT").upper().strip()
    if req_pt in ("SL", "SL-LIMIT", "STOP_LIMIT", "STOPLOSS_LIMIT"):
        ptype = "SL"
    elif req_pt in ("SL-M", "SLM", "STOP_MARKET", "STOPLOSS_MARKET"):
        ptype = "SL-M"
    elif req_pt in ("L", "LMT", "LIMIT"):
        ptype = "L"
    else:
        ptype = "MKT"

    pr = f"{float(price):.2f}" if ptype in ("L", "SL") and float(price) > 0 else "0"
    tp = f"{float(trigger_price):.2f}" if ptype in ("SL", "SL-M") and float(trigger_price) > 0 else "0"
    return {
        "am": "NO",
        "dq": "0",
        "es": "nse_fo",
        "mp": "0",
        "pc": str(product or "NRML"),
        "pf": "N",
        "pr": pr,
        "pt": ptype,
        "qt": str(int(quantity)),
        "rt": "DAY",
        "tp": tp,
        "ts": str(trading_symbol),
        "tt": ttype,
    }


class KotakNeoAdapter(BrokerAdapter):
    name = "kotak"

    def __init__(
        self,
        base_url: Optional[str] = None,
        sid: Optional[str] = None,
        consumer_key: Optional[str] = None,
    ):
        self.base_url = (
            base_url or os.getenv("KOTAK_BASE_URL", DEFAULT_KOTAK_BASE_URL)
        ).rstrip("/")
        self.sid = sid or os.getenv("KOTAK_SID", "")
        self.consumer_key = consumer_key or os.getenv(
            "KOTAK_CONSUMER_KEY", os.getenv("KOTAK_API_KEY", "")
        )

    def _headers(
        self,
        token: str,
        content_type: str = "application/x-www-form-urlencoded",
    ) -> Dict[str, str]:
        if token == MOCK_TOKEN:
            return {
                "Authorization": f"Bearer {MOCK_TOKEN}",
                "Auth": MOCK_TOKEN,
                "neo-fin-key": NEO_FIN_KEY,
                "accept": "application/json",
                "Content-Type": content_type,
            }

        if not self.sid:
            self._hydrate_session_context()

        headers: Dict[str, str] = {
            "Auth": token,
            "neo-fin-key": NEO_FIN_KEY,
            "accept": "application/json",
            "Content-Type": content_type,
        }
        if self.sid:
            headers["Sid"] = self.sid

        # Pass consumer key if available, else standard Bearer token
        if self.consumer_key:
            headers["Authorization"] = self.consumer_key
        elif token.startswith("Bearer "):
            headers["Authorization"] = token
        else:
            headers["Authorization"] = f"Bearer {token}"

        return headers

    def _endpoint(self, path: str, token: str) -> str:
        """Ensure base_url and sid are hydrated before constructing an API URL."""
        if token != MOCK_TOKEN and not self.sid:
            self._hydrate_session_context()
        return f"{self.base_url}{path}"

    def _apply_session_payload(self, raw_str: str) -> Optional[str]:
        """Parse Kotak session JSON or raw token string and update self.sid / self.base_url."""
        raw_str = str(raw_str or "").strip()
        if not raw_str:
            return None
        if raw_str.startswith("{") and raw_str.endswith("}"):
            try:
                data = json.loads(raw_str)
            except Exception as parse_exc:
                logger.warning("Failed parsing Kotak JSON session: %s", parse_exc)
                return None
            if isinstance(data, dict):
                tok = data.get("token") or data.get("access_token") or data.get("Auth") or ""
                if data.get("sid") or data.get("Sid"):
                    self.sid = str(data.get("sid") or data.get("Sid")).strip()
                if data.get("base_url") or data.get("baseUrl"):
                    self.base_url = str(data.get("base_url") or data.get("baseUrl")).rstrip("/")
                return str(tok).strip() if tok else None
            return None
        return raw_str

    def _hydrate_session_context(self, redis_client: Optional[Any] = None) -> Optional[str]:
        """Populate self.sid and self.base_url from Redis/env session JSON if not yet set."""
        redis_key = os.getenv("KOTAK_REDIS_KEY", DEFAULT_KOTAK_REDIS_KEY)
        r = redis_client
        if r is None:
            try:
                from config import get_redis_client
                r = get_redis_client()
            except Exception as exc:
                logger.debug("Failed acquiring Redis client for Kotak Neo: %s", exc)

        if r is not None:
            try:
                raw = r.get(redis_key)
                if raw:
                    raw_str = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
                    tok = self._apply_session_payload(raw_str)
                    if tok:
                        return tok
            except Exception as exc:
                logger.debug("Failed reading Kotak session from Redis (%s): %s", redis_key, exc)

        for env_var in ("KOTAK_ACCESS_TOKEN", "KOTAK_TOKEN"):
            val = os.getenv(env_var)
            if val:
                tok = self._apply_session_payload(val)
                if tok:
                    return tok
        return None

    def _post_order_request(self, url: str, token: str, payload: Dict[str, Any], action: str, jdata: bool = False) -> Dict[str, Any]:
        """
        POST an order-affecting request. A network failure after submission leaves the order
        state unknown, so it is flagged with unknown_state=True for the caller to reconcile.
        """
        try:
            body = {"jData": json.dumps(payload)} if jdata else payload
            resp = http_post(url, headers=self._headers(token), data=body, timeout=REQUEST_TIMEOUT)
            _log_broker_response(action, "POST", url, resp, request_data=payload)
        except requests.exceptions.RequestException as exc:
            logger.error("Kotak %s network error; order state UNKNOWN: %s", action, exc)
            return {
                "action": action,
                "request": payload,
                "success": False,
                "order_id": None,
                "unknown_state": True,
                "error": f"network error (order state unknown): {exc}",
            }
        return self._order_response(action, resp, payload)

    def get_access_token(self, redis_client: Optional[Any] = None) -> str:
        """
        Acquire authentication/access token from Redis or environment.

        Kotak session generator stores a JSON payload in Redis key 'kotak_access_token':
        {"token": "<trade_token>", "sid": "<edit_sid>", "base_url": "<base_url>"}
        """
        tok = self._hydrate_session_context(redis_client=redis_client)
        if tok:
            return tok

        redis_key = os.getenv("KOTAK_REDIS_KEY", DEFAULT_KOTAK_REDIS_KEY)
        candidates = [
            f"{redis_key} (Redis)",
            "KOTAK_ACCESS_TOKEN (.env)",
            "KOTAK_TOKEN (.env)",
        ]
        raise RuntimeError(f"No access token found for broker '{self.name}'. Checked {candidates}")

    def fetch_positions(self, token: str) -> Dict[str, Any]:
        """Fetch and normalize raw positions payload from Kotak Neo API."""
        if token == MOCK_TOKEN:
            return {"stat": "Ok", "stCode": 200, "data": []}

        url = self._endpoint("/quick/user/positions", token)
        headers = self._headers(token, content_type="application/json")
        try:
            resp = http_get(url, headers=headers, timeout=REQUEST_TIMEOUT)
            _log_broker_response("positions", "GET", url, resp)
            # If 404, fallback to alternative endpoint path
            if resp.status_code == 404:
                alt_url = self._endpoint("/Orders/2.0/quick/user/positions", token)
                resp = http_get(alt_url, headers=headers, timeout=REQUEST_TIMEOUT)
                _log_broker_response("positions (fallback)", "GET", alt_url, resp)
        except requests.exceptions.RequestException as e:
            raise RuntimeError(f"Kotak positions network error: {e}")

        if resp.status_code != 200:
            raise RuntimeError(f"Kotak positions HTTP {resp.status_code}: {resp.text[:300]}")

        try:
            body = resp.json()
        except Exception as e:
            raise RuntimeError(f"Failed to parse Kotak positions JSON: {e}")

        # Kotak returns stCode 5203 / No Data when empty
        if body.get("stCode") in (5203, "5203") or (body.get("errMsg") or "").strip().lower() == "no data":
            return {"stat": "Ok", "stCode": 200, "data": []}

        if (
            body.get("stat")
            and body.get("stat") not in ("Ok", "OK", "success", "SUCCESS")
            and body.get("stCode") not in (200, "200", None)
        ):
            raise RuntimeError(f"Kotak positions API error: {body}")

        positions = body.get("data", body.get("positions", []))
        if not isinstance(positions, list):
            positions = []

        normalized_positions = []
        for pos in positions:
            if not isinstance(pos, dict):
                continue
            norm_p = dict(pos)
            tok = str(pos.get("tok") or pos.get("instrument_token") or pos.get("symboltoken") or "").strip()
            sym = str(pos.get("trdSym") or pos.get("tradingsymbol") or pos.get("trading_symbol") or "").strip().upper()
            if not tok and sym and sym in _KOTAK_MASTER_MEM:
                tok = _KOTAK_MASTER_MEM[sym]
            prod = str(pos.get("prod") or pos.get("pc") or pos.get("product") or "NRML").strip().upper()

            # Derive net quantity: carry-forward (cf*) + day-flow (fl*) buy/sell quantities.
            # Carried-forward NRML positions have zero day flow, so day flow alone reads them as flat.
            cf_buy = _to_float(pos.get("cfBuyQty") or 0)
            cf_sell = _to_float(pos.get("cfSellQty") or 0)
            fl_buy = _to_float(pos.get("flBuyQty") or pos.get("buyqty") or pos.get("buyQty") or 0)
            fl_sell = _to_float(pos.get("flSellQty") or pos.get("sellqty") or pos.get("sellQty") or 0)
            has_flow_fields = any(k in pos for k in ("cfBuyQty", "cfSellQty", "flBuyQty", "flSellQty"))
            if has_flow_fields:
                qty = (cf_buy + fl_buy) - (cf_sell + fl_sell)
            else:
                qty = _to_float(pos.get("qty") or pos.get("quantity") or pos.get("net_quantity") or 0)

            buy_avg = _first_positive_float(
                pos,
                ("buyAvgPrc", "buyavgprice", "cfbuyavgprice", "avgPrc", "avgPrice", "buy_price", "average_price"),
            )
            ex_seg = str(pos.get("exSeg") or pos.get("exchange") or "nse_fo").strip().upper()

            norm_p["instrument_token"] = tok
            norm_p["symboltoken"] = tok
            norm_p["tradingsymbol"] = sym
            norm_p["trading_symbol"] = sym
            norm_p["product"] = prod
            norm_p["producttype"] = prod
            norm_p["quantity"] = qty
            norm_p["net_quantity"] = qty
            norm_p["netqty"] = qty
            norm_p["overnight_buy_quantity"] = cf_buy
            norm_p["overnight_sell_quantity"] = cf_sell
            norm_p["day_buy_quantity"] = fl_buy
            norm_p["day_sell_quantity"] = fl_sell
            norm_p["buy_price"] = buy_avg
            norm_p["average_price"] = buy_avg
            norm_p["exchange"] = "NSE_FO" if ex_seg in ("NSE_FO", "NFO") else ex_seg
            if not norm_p.get("expiry"):
                exp_val = pos.get("expDt") or pos.get("expiry") or pos.get("expiryDate") or pos.get("exp")
                exp_date = parse_expiry_to_date(exp_val)
                if exp_date is not None:
                    norm_p["expiry"] = exp_date.isoformat()
            if not norm_p.get("option_type") and (pos.get("optTp") or pos.get("optnTp")):
                norm_p["option_type"] = str(pos.get("optTp") or pos.get("optnTp")).strip().upper()
            if not norm_p.get("strike") and pos.get("stkPrc") not in (None, ""):
                norm_p["strike"] = _to_float(pos.get("stkPrc"))

            normalized_positions.append(norm_p)

        return {"stat": "Ok", "stCode": 200, "data": normalized_positions}

    def fetch_order_book(self, token: str) -> List[Dict[str, Any]]:
        """Fetch and normalize order book from Kotak Neo API."""
        if token == MOCK_TOKEN:
            return []

        url = self._endpoint("/quick/user/orders", token)
        headers = self._headers(token, content_type="application/json")
        try:
            resp = http_get(url, headers=headers, timeout=REQUEST_TIMEOUT)
            _log_broker_response("orders", "GET", url, resp)
        except requests.exceptions.RequestException as e:
            raise RuntimeError(f"Kotak order book network error: {e}")

        if resp.status_code != 200:
            raise RuntimeError(f"Kotak order book HTTP {resp.status_code}: {resp.text[:300]}")

        try:
            body = resp.json()
        except Exception as e:
            raise RuntimeError(f"Failed to parse Kotak order book JSON: {e}")

        if body.get("stCode") in (5203, "5203") or (body.get("errMsg") or "").strip().lower() == "no data":
            return []

        if (
            body.get("stat")
            and body.get("stat") not in ("Ok", "OK", "success", "SUCCESS")
            and body.get("stCode") not in (200, "200", None)
        ):
            raise RuntimeError(f"Kotak order book API error: {body}")

        raw_orders = body.get("data", body.get("orders", []))
        if not isinstance(raw_orders, list):
            raw_orders = []

        normalized_orders = []
        for o in raw_orders:
            if not isinstance(o, dict):
                continue
            norm_o = dict(o)
            oid = str(
                o.get("nOrdNo")
                or o.get("orderNo")
                or o.get("order_id")
                or o.get("orderid")
                or ""
            ).strip()
            tok = str(
                o.get("tok")
                or o.get("instrument_token")
                or o.get("symboltoken")
                or ""
            ).strip()
            sym = str(
                o.get("trdSym")
                or o.get("trading_symbol")
                or o.get("tradingsymbol")
                or ""
            ).strip().upper()

            # Status normalization
            raw_st = str(o.get("ordSt") or o.get("status") or o.get("orderstatus") or "").strip().lower()
            if raw_st in ("trig_pending", "trigger pending", "trigger_pending"):
                status = "trigger_pending"
            elif raw_st in ("open", "pending", "open_pending"):
                status = "open"
            elif raw_st in ("complete", "completed", "filled"):
                status = "complete"
            elif raw_st in ("can", "cancelled", "canceled"):
                status = "cancelled"
            elif raw_st in ("rej", "rejected"):
                status = "rejected"
            else:
                status = raw_st.replace(" ", "_")

            # Transaction type normalization
            raw_tt = str(o.get("trnsTp") or o.get("transaction_type") or "").strip().upper()
            ttype = "SELL" if raw_tt in ("S", "SELL") else ("BUY" if raw_tt in ("B", "BUY") else raw_tt)

            # Order type normalization
            raw_ot = str(o.get("ordType") or o.get("pt") or o.get("order_type") or "").strip().upper()
            if raw_ot in ("SL-M", "SL-MKT", "STOPLOSS_MARKET"):
                otype = "STOPLOSS_MARKET"
            elif raw_ot in ("SL", "SL-L", "SL-LIMIT", "STOP_LIMIT", "STOPLOSS_LIMIT"):
                otype = "STOPLOSS_LIMIT"
            elif raw_ot in ("MKT", "MARKET"):
                otype = "MARKET"
            elif raw_ot in ("L", "LMT", "LIMIT"):
                otype = "LIMIT"
            else:
                otype = raw_ot

            prod = str(o.get("prod") or o.get("pc") or o.get("product") or "NRML").strip().upper()
            qty = _to_float(o.get("qty") or o.get("quantity") or 0)
            fld = _to_float(o.get("fldQty") or o.get("filled_quantity") or 0)
            unfld = _to_float(o.get("unfldQty") or o.get("pending_quantity") or max(0, qty - fld))
            trig = _to_float(o.get("trgPrc") or o.get("tp") or o.get("trigger_price") or 0.0)
            tag = str(o.get("ig") or o.get("tag") or "").strip()
            avg_p = _first_positive_float(
                o,
                ("avgPrc", "avgPrice", "flPrc", "average_price", "prc", "price"),
            )

            norm_o["order_id"] = oid
            norm_o["orderid"] = oid
            norm_o["instrument_token"] = tok
            norm_o["symboltoken"] = tok
            norm_o["trading_symbol"] = sym
            norm_o["tradingsymbol"] = sym
            norm_o["symbol"] = sym
            norm_o["status"] = status
            norm_o["orderstatus"] = status
            norm_o["transaction_type"] = ttype
            norm_o["transactiontype"] = ttype
            norm_o["order_type"] = otype
            norm_o["ordertype"] = otype
            norm_o["product"] = prod
            norm_o["producttype"] = prod
            norm_o["quantity"] = qty
            norm_o["filled_quantity"] = fld
            norm_o["pending_quantity"] = unfld
            norm_o["average_price"] = avg_p
            norm_o["trigger_price"] = trig
            norm_o["triggerprice"] = trig
            norm_o["tag"] = tag

            normalized_orders.append(norm_o)

        return parse_order_book(normalized_orders)

    def get_available_funds(self, token: str) -> float:
        """
        Query available cash / trading margin for option BUY orders via Kotak Neo API.
        Endpoint: POST /quick/user/limits
        """
        if token == MOCK_TOKEN:
            mock_funds = os.getenv("MOCK_AVAILABLE_FUNDS")
            return float(mock_funds) if mock_funds is not None else 500000.0

        url = self._endpoint("/quick/user/limits", token)
        payload = {"seg": "ALL", "exch": "ALL", "prod": "ALL"}
        headers = self._headers(token, content_type="application/x-www-form-urlencoded")
        try:
            # Kotak Neo POSTs are form-encoded with a single 'jData' field, like orders and cancel.
            resp = http_post(
                url, headers=headers, data={"jData": json.dumps(payload)}, timeout=REQUEST_TIMEOUT
            )
            _log_broker_response("limits", "POST", url, resp, request_data=payload)
            if resp.status_code != 200:
                raise RuntimeError(f"Kotak limits HTTP {resp.status_code}: {resp.text[:300]}")
            body = resp.json()
            if (
                body.get("stat")
                and body.get("stat") not in ("Ok", "OK", "success", "SUCCESS")
                and body.get("stCode") not in (200, "200", None)
            ):
                raise RuntimeError(f"Kotak limits API error: {body}")

            data = body.get("data") or body.get("result") or body
            if isinstance(data, list) and data:
                data = data[0]

            # CollateralValue is the sole source of available funds (verified against the live
            # account). Fail closed if it is missing or not numeric rather than guessing.
            raw_collateral = data.get("CollateralValue")
            try:
                return float(raw_collateral)
            except (TypeError, ValueError):
                raise RuntimeError(
                    f"Kotak limits response has no numeric CollateralValue: {str(body)[:300]}"
                )
        except Exception as exc:
            logger.error("Kotak get_available_funds failed: %s", exc)
            raise

    def fetch_fno_master(self, token: str) -> Dict[str, str]:
        """Download the daily F&O instrument master and return {trading_symbol: instrument_key}."""
        url = self._endpoint(KOTAK_MASTER_PATH, token)
        try:
            resp = http_get(url, headers=self._headers(token, content_type="application/json"), timeout=REQUEST_TIMEOUT)
        except requests.exceptions.RequestException as exc:
            raise RuntimeError(f"Kotak master file-paths network error: {exc}")
        if resp.status_code != 200:
            raise RuntimeError(f"Kotak master file-paths HTTP {resp.status_code}: {resp.text[:200]}")
        csv_url = _find_fno_csv_url(resp.json())
        if not csv_url:
            raise RuntimeError("Kotak master file-paths: no F&O CSV URL in response")
        try:
            csv_resp = requests.get(csv_url, timeout=max(REQUEST_TIMEOUT, 30))
        except requests.exceptions.RequestException as exc:
            raise RuntimeError(f"Kotak F&O master download error: {exc}")
        if csv_resp.status_code != 200:
            raise RuntimeError(f"Kotak F&O master download HTTP {csv_resp.status_code}")
        mapping = _parse_master_csv(csv_resp.text)
        if not mapping:
            raise RuntimeError("Kotak F&O master parsed to zero instruments")
        return mapping

    def place_market_order(
        self,
        token: str,
        contract: Dict[str, Any],
        quantity: int,
        transaction_type: str = "BUY",
        tag: str = "AUTO-BUY",
    ) -> Dict[str, Any]:
        """Place an immediate MARKET order (BUY or SELL) via Kotak Neo API."""
        sym = (
            contract.get("trading_symbol")
            or contract.get("tradingsymbol")
            or contract.get("trdSym")
        )
        prod = contract.get("product") or contract.get("producttype") or "NRML"
        ttype = "B" if transaction_type.upper() in ("B", "BUY") else "S"
        action_name = "place_market_buy" if ttype == "B" else "place_market_sell"

        instrument_key = str(contract.get("instrument_token") or contract.get("token") or contract.get("symboltoken") or "")
        if token != MOCK_TOKEN and not instrument_key:
            return {"action": action_name, "success": False, "order_id": None,
                    "error": f"Kotak order blocked: no instrument key for {sym}"}
        payload = build_jdata_payload(
            transaction_type=ttype, instrument_key=instrument_key, trading_symbol=str(sym),
            quantity=quantity, product=prod, price_type="MKT",
        )
        if token == MOCK_TOKEN:
            mock_oid = f"mock_kotak_{int(time.time() * 1000)}"
            return {
                "action": action_name,
                "request": payload,
                "success": True,
                "order_id": mock_oid,
                "response": {"stat": "Ok", "stCode": 200, "result": {"nOrdNo": mock_oid}},
            }

        url = self._endpoint("/quick/order/rule/ms/place", token)
        return self._post_order_request(url, token, payload, action_name, jdata=True)

    def fetch_ltp(
        self,
        token: str,
        instrument_token: str,
        trading_symbol: str = "",
        exchange: str = "NFO",
    ) -> Optional[float]:
        """Fetch latest traded price (LTP) from Kotak Neo quotes API."""
        if token == MOCK_TOKEN or not instrument_token:
            return None

        # Map exchange to Kotak Neo segment code
        ex_upper = str(exchange or "").upper()
        segment = "nse_fo" if ex_upper in ("NFO", "NSE_FO", "FO") else "nse_cm"
        quote_id = str(instrument_token)
        if quote_id.upper().startswith("NIFTY") and trading_symbol:
            quote_id = str(trading_symbol)

        url = self._endpoint(f"/script-details/1.0/quotes/neosymbol/{segment}|{quote_id}/all", token)
        headers = self._headers(token, content_type="application/json")
        try:
            resp = http_get(url, headers=headers, timeout=REQUEST_TIMEOUT)
            if resp.status_code != 200 or not resp.text.strip():
                logger.debug("Kotak Quote HTTP %d: %s", resp.status_code, resp.text[:300])
                return None
            body = resp.json()
            ltp_val = None
            if isinstance(body, dict):
                ltp_val = body.get("ltp") or body.get("last_traded_price")
                if ltp_val is None and isinstance(body.get("data"), dict):
                    ltp_val = body["data"].get("ltp") or body["data"].get("last_traded_price")
                elif ltp_val is None and isinstance(body.get("data"), list) and body["data"]:
                    ltp_val = body["data"][0].get("ltp") or body["data"][0].get("last_traded_price")
            elif isinstance(body, list) and body:
                ltp_val = body[0].get("ltp") or body[0].get("last_traded_price")

            if ltp_val is not None:
                val = _to_float(ltp_val)
                if val > 0:
                    return val
        except Exception as exc:
            logger.debug("Kotak fetch_ltp exception for token %s: %s", instrument_token, exc)

        return None

    def _stop_limit_price(self, trigger_price: float) -> float:
        """Compute marketable SL limit price below trigger, rounded down to 0.05 tick."""
        from config import get_config_float

        buf_pct = min(
            get_config_float("KOTAK_STOP_LIMIT_BUFFER_PCT", DEFAULT_KOTAK_STOP_LIMIT_BUFFER_PCT, min_value=0.0),
            50.0,
        )
        raw = float(trigger_price) * (1.0 - buf_pct / 100.0)
        limit = math.floor(raw / 0.05 + 1e-9) * 0.05
        return round(max(0.05, min(limit, float(trigger_price))), 2)

    @staticmethod
    def _resolve_exit_target(position: Dict[str, Any]) -> Tuple[str, str]:
        """Extract (trading_symbol, instrument_key) for exit order placement, using master cache fallback."""
        sym = str(
            position.get("tradingsymbol")
            or position.get("trading_symbol")
            or position.get("trdSym")
            or position.get("symbol")
            or ""
        ).strip()
        instrument_key = str(
            position.get("instrument_token")
            or position.get("symboltoken")
            or position.get("tok")
            or ""
        ).strip()
        if not instrument_key and sym and sym.upper() in _KOTAK_MASTER_MEM:
            instrument_key = _KOTAK_MASTER_MEM[sym.upper()]
        return sym, instrument_key

    def place_exit_order_slm(
        self,
        token: str,
        position: Dict[str, Any],
        target_qty: int,
        trigger_price: float,
        product: Optional[str] = None,
        tag: str = "AUTO-EXIT",
    ) -> Dict[str, Any]:
        """
        Place a protective stop-loss SELL order via Kotak Neo API.

        Kotak Neo RMS blocks SL-M on NSE options, so protective stops are submitted
        as Stop-Loss Limit (`pt="SL"`) with a configurable buffer below trigger.
        """
        trigger_price = round_to_tick(trigger_price)
        if trigger_price <= 0:
            return {"action": "place", "success": False, "order_id": None,
                    "error": f"Kotak SL blocked: trigger_price must be positive ({trigger_price})"}
        limit_price = self._stop_limit_price(trigger_price)
        sym, instrument_key = self._resolve_exit_target(position)
        prod = product or self.get_exit_product(position) or "NRML"

        if token != MOCK_TOKEN and (not sym or not instrument_key):
            return {"action": "place", "success": False, "order_id": None,
                    "error": f"Kotak SL blocked: missing symbol/instrument key (sym={sym!r}, key={instrument_key!r})"}
        payload = build_jdata_payload(
            transaction_type="S", instrument_key=instrument_key, trading_symbol=sym,
            quantity=target_qty, product=prod, price_type="SL",
            price=limit_price, trigger_price=trigger_price,
        )

        if token == MOCK_TOKEN:
            mock_oid = f"mock_kotak_{int(time.time() * 1000)}"
            return {
                "action": "place",
                "request": payload,
                "success": True,
                "order_id": mock_oid,
                "response": {"stat": "Ok", "stCode": 200, "result": {"nOrdNo": mock_oid}},
            }

        url = self._endpoint("/quick/order/rule/ms/place", token)
        return self._post_order_request(url, token, payload, "place", jdata=True)

    def place_exit_order_market(
        self,
        token: str,
        position: Dict[str, Any],
        target_qty: int,
        product: Optional[str] = None,
        tag: str = "AUTO-EXIT",
    ) -> Dict[str, Any]:
        """Place an immediate MARKET sell order via Kotak Neo API."""
        sym, instrument_key = self._resolve_exit_target(position)
        prod = product or self.get_exit_product(position) or "NRML"

        if token != MOCK_TOKEN and (not sym or not instrument_key):
            return {"action": "place_market", "success": False, "order_id": None,
                    "error": f"Kotak market exit blocked: missing symbol/instrument key (sym={sym!r}, key={instrument_key!r})"}
        payload = build_jdata_payload(
            transaction_type="S", instrument_key=instrument_key, trading_symbol=sym,
            quantity=target_qty, product=prod, price_type="MKT",
        )

        if token == MOCK_TOKEN:
            mock_oid = f"mock_kotak_{int(time.time() * 1000)}"
            return {
                "action": "place_market",
                "request": payload,
                "success": True,
                "order_id": mock_oid,
                "response": {"stat": "Ok", "stCode": 200, "result": {"nOrdNo": mock_oid}},
            }

        url = self._endpoint("/quick/order/rule/ms/place", token)
        return self._post_order_request(url, token, payload, "place_market", jdata=True)

    def modify_exit_order_slm(
        self,
        token: str,
        order: Dict[str, Any],
        target_qty: int,
        trigger_price: float,
        tag: str = "AUTO-EXIT",
    ) -> Dict[str, Any]:
        """Modify an existing protective Kotak SL stop order trigger, limit, and quantity."""
        trigger_price = round_to_tick(trigger_price)
        if trigger_price <= 0:
            return {"action": "modify", "success": False, "order_id": None,
                    "error": f"Kotak SL modify blocked: trigger_price must be positive ({trigger_price})"}
        limit_price = self._stop_limit_price(trigger_price)
        total_qty = order_filled_quantity(order) + target_qty
        oid = str(
            order.get("order_id")
            or order.get("orderid")
            or order.get("nOrdNo")
            or order.get("no")
            or ""
        )

        payload = {
            "no": oid,
            "pr": f"{limit_price:.2f}",
            "pt": "SL",
            "qt": str(int(total_qty)),
            "tp": f"{trigger_price:.2f}",
            "vd": "DAY",
            "am": "NO",
            "mp": "0",
            "dq": "0",
            "os": NEO_FIN_KEY,
        }

        if token == MOCK_TOKEN:
            return {
                "action": "modify",
                "request": payload,
                "success": True,
                "order_id": oid,
                "response": {"stat": "Ok", "stCode": 200, "result": {"nOrdNo": oid}},
            }

        url = self._endpoint("/quick/order/vr/modify", token)
        return self._post_order_request(url, token, payload, "modify")

    def cancel_order(
        self,
        token: str,
        order_id: str,
        variety: str = "STOPLOSS",
    ) -> Dict[str, Any]:
        """Cancel an open order."""
        payload = {
            "on": str(order_id),
            "am": "NO",
        }

        if token == MOCK_TOKEN:
            return {
                "action": "cancel",
                "order_id": str(order_id),
                "success": True,
                "http_status": 200,
                "response": {"stat": "Ok", "stCode": 200},
            }

        url = self._endpoint("/quick/order/cancel", token)
        result: Dict[str, Any] = {"action": "cancel", "order_id": str(order_id)}
        try:
            resp = http_post(
                url,
                headers=self._headers(token),
                data={"jData": json.dumps(payload)},
                timeout=REQUEST_TIMEOUT,
            )
            _log_broker_response("cancel", "POST", url, resp, request_data=payload)
        except requests.exceptions.RequestException as exc:
            logger.error("Kotak cancel network error for %s; state UNKNOWN: %s", order_id, exc)
            result.update({"success": False, "order_id": str(order_id), "unknown_state": True,
                           "error": f"network error (cancel state unknown): {exc}"})
            return result
        try:
            body = resp.json()
            result["response"] = body
            result["http_status"] = resp.status_code
            success = (
                resp.status_code in (200, 201)
                and isinstance(body, dict)
                and (
                    body.get("stat") in ("Ok", "OK", "success", "SUCCESS")
                    or body.get("stCode") in (200, "200")
                )
            )
            result["success"] = success
            if not success:
                result["error"] = body.get("errMsg") or body.get("message") or f"HTTP {resp.status_code}"
        except Exception as exc:
            result["success"] = False
            result["http_status"] = getattr(resp, "status_code", None)
            result["error"] = f"Failed to parse cancel response: {exc}"
            result["response"] = {"raw": getattr(resp, "text", "")[:300]}
        return result

    def get_exit_product(
        self,
        position: Dict[str, Any],
        cli_product: Optional[str] = None,
    ) -> Optional[str]:
        """Resolve valid product code for Kotak Neo ('NRML' or 'MIS')."""
        raw = str(position.get("product") or position.get("producttype") or position.get("prod") or "").upper().strip()
        if raw in ("CARRYFORWARD", "NRML", "CNC", "D"):
            return "NRML"
        if raw in ("INTRADAY", "MIS", "I"):
            return "MIS"
        if cli_product:
            cli = str(cli_product).upper().strip()
            if cli in ("NRML", "MIS"):
                return cli
            if cli in ("CARRYFORWARD", "D", "CNC"):
                return "NRML"
            if cli in ("INTRADAY", "I"):
                return "MIS"
        return "NRML"

    def _order_response(self, action: str, resp, payload: Dict[str, Any]) -> Dict[str, Any]:
        result: Dict[str, Any] = {"action": action, "request": payload}
        try:
            data = resp.json()
            result["response"] = data
            result["http_status"] = resp.status_code
            is_stat_ok = data.get("stat") in ("Ok", "OK", "success", "SUCCESS")
            is_st_code_ok = data.get("stCode") in (200, "200")
            if resp.status_code in (200, 201) and (is_stat_ok or is_st_code_ok):
                result["success"] = True
                order_id = (
                    (data.get("result") or {}).get("nOrdNo")
                    or (data.get("result") or {}).get("orderId")
                    or (data.get("data") or {}).get("nOrdNo")
                    or data.get("nOrdNo")
                    or (data.get("data") or {}).get("order_id")
                )
                result["order_id"] = str(order_id) if order_id else None
            else:
                result["success"] = False
                result["error"] = data.get("errMsg") or data.get("message") or f"HTTP {resp.status_code}"
        except Exception as exc:
            result["success"] = False
            result["http_status"] = getattr(resp, "status_code", None)
            result["error"] = f"Failed to parse broker response: {exc}"
            result["response"] = {"raw": getattr(resp, "text", "")[:300]}
        return result
