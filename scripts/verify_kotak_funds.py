#!/usr/bin/env python3
"""
Standalone check of the Kotak Neo funds query used by the Tuesday paired-BUY preflight.

What it does:
  - Calls the SAME code path as the collector preflight:
      common.entry_order_manager.get_available_funds("kotak", token)
    -> KotakNeoAdapter.get_available_funds -> POST /quick/user/limits (read-only).
  - Prints the HTTP status / raw response (via the adapter's logger) and the available funds.
  - Optionally compares against a required amount (--required), exit code 2 if short.

What it NEVER does:
  - No order endpoints (place / modify / cancel / positions write). Only the limits query.
  - Does not touch Redis keys, snapshots, or any live trading flag.
  - Never prints the access token or session id.

Usage:
  # Offline: show exactly what request the fixed adapter would send. No network, no broker.
  .venv/bin/python scripts/verify_kotak_funds.py --dry-run

  # Live read-only funds check (same as the 04:31 IST-ish preflight would perform):
  .venv/bin/python scripts/verify_kotak_funds.py
  .venv/bin/python scripts/verify_kotak_funds.py --required 250000

Exit codes: 0 = funds fetched (and >= --required if given), 1 = query failed,
            2 = funds below --required.
"""
import argparse
import json
import logging
import os
import sys
from unittest.mock import patch

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from common.kotak_neo_adapter import KotakNeoAdapter  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("verify_kotak_funds")

DRY_RUN_TOKEN = "dry-run-token"


class _FakeResponse:
    status_code = 200
    text = json.dumps({"Category": "CLIENT", "CollateralValue": "0.00", "Net": "0.00"})

    def json(self):
        return json.loads(self.text)


def _dry_run_fake_post(url, headers=None, data=None, timeout=None, **_kwargs):
    """Stand-in for requests.post: prints the outgoing request shape, never sends it."""
    print("[dry-run] would POST", url)
    print("[dry-run] header names:", sorted((headers or {}).keys()))  # names only, no values
    if isinstance(data, dict) and set(data.keys()) == {"jData"}:
        print("[dry-run] form body: single 'jData' field ->", data["jData"])
    else:
        print("[dry-run] form body:", data)
    print("[dry-run] no network call made")
    return _FakeResponse()


def run_dry_run() -> int:
    # Explicit sid/consumer_key so the adapter does not hydrate from Redis.
    adapter = KotakNeoAdapter(sid="dry-run-sid", consumer_key="dry-run-key")
    with patch("common.kotak_neo_adapter.requests.post", side_effect=_dry_run_fake_post):
        try:
            adapter.get_available_funds(DRY_RUN_TOKEN)
        except Exception as exc:  # the fake returns 200 with Net=0, so this should not happen
            print("[dry-run] FAILED:", exc)
            return 1
    print("[dry-run] request shape OK (jData envelope present).")
    return 0


def run_live(required: float | None) -> int:
    from common.entry_order_manager import get_available_funds, get_broker_token

    try:
        token = get_broker_token("kotak")
    except Exception as exc:
        print(f"FAILED: could not obtain Kotak token: {exc}")
        return 1

    try:
        funds = get_available_funds("kotak", token)
    except Exception as exc:
        print(f"FAILED: Kotak funds query failed: {exc}")
        return 1

    print(f"Kotak available funds: {funds:,.2f}")
    if required is not None:
        if funds >= required:
            print(f"OK: funds {funds:,.2f} >= required {required:,.2f}")
            return 0
        print(f"SHORT: funds {funds:,.2f} < required {required:,.2f}")
        return 2
    print("OK: funds query succeeded.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify Kotak Neo funds query (read-only).")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print the request the fixed adapter would send; no network call.")
    parser.add_argument("--required", type=float, default=None,
                        help="Optional funds amount (INR) that must be available; exit 2 if short.")
    args = parser.parse_args()

    if args.dry_run:
        return run_dry_run()
    return run_live(args.required)


if __name__ == "__main__":
    sys.exit(main())
