# Intraday Delta-Neutral (KDN) – BUY + SELL

> **Day-to-day use:** see `docs/KDN_OPERATOR_GUIDE.md` (behaviour, manual actions, checks). This file keeps the design decisions and risks.

Status: **IMPLEMENTED – ships in paper mode (`DRY_RUN: true` in both YAML files).** Written 10 Dec 2026.
Owner: Sai · Broker: Kotak Neo · Tests: 35 new + 19 updated existing, all passing.

This is a **separate daily track**. The Tuesday 5-day and Thursday 3-day tracks (moved from Upstox to Kotak in Dec-2026), their
exit managers, `cycle_pl_monitor.py` and the locked `CYCLE_EXIT_ARCHITECTURE_AND_DECISION_TREE.md`
are **not touched**.

---

## 1. Decisions

| Topic | Decision |
|---|---|
| Track | New daily intraday track, 1 pair per day |
| Broker | Kotak Neo |
| Strikes | ITM1, nearest weekly expiry: CE = strike just below Nifty, PE = strike just above |
| Days | Every non-expiry trading day (Redis `is_nifty_expiry_day`, `is_market_holiday`) |
| Size | 1 lot each leg (qty from `NIFTY_LOT_SIZE`, today 65) |
| Product | **NRML** (switched from MIS on 10-Dec-2026 to match scalper-pro, so a scalper-pro exit closes a KDN leg – see R1). Must be identical in both YAMLs. |
| SELL style | Broker SL-limit orders + a new watcher script |
| Go-live | Live from day 1 – **after** a paper day (see section 6) |

## 2. The rule (same as the research)

1. **Entry:** first minute 09:30–10:45 when CE delta + PE delta is within **±0.02** → buy both.
2. **Protect both:** stop at **buy price − 8** on each leg.
3. **One stop fills:** the other leg's stop moves to **30 below its price at that moment**.
4. **Trail:** once the kept leg is **60 above that price**, the stop follows **40 below the best price**, only ever up.
5. **Time exit:** at **15:15** cancel stops and sell whatever is open.

Worst normal day ≈ −8 −30 = −38 points (≈ ₹2,470 for 65 qty) plus slippage.

Worked example – CE 25,950 bought at 220, PE 26,000 at 210: stops CE 212 / PE 202. PE stop fills (−8).
CE is 232 → stop moves to 202. CE reaches 292 → trailing starts (stop 252). CE peaks 310 → stop 270.
CE falls to 270 → stop fills (+50). Day = **+42 points**. (This exact day is a test.)

---

## 3. BUY – changes to `scripts/kotak_delta_neutral_buy.py`

| # | Change | Done |
|---|---|---|
| B1 | ITM1 strikes via `common.expiry.itm1_strikes` (it returns `(put, call)`; unpacked explicitly + sanity check CE < spot < PE) | ✔ |
| B2 | Window starts 09:30 (was 09:25) | ✔ |
| B3 | `allowed_weekdays` Mon–Fri; Redis decides expiry/holiday skips | ✔ |
| B4 | Stale signals row (> 90 s) **skips the minute**; the Kotak Black-Scholes fallback is off unless `allow_bs_fallback: true` | ✔ |
| B5 | Ledger gets `call_token, put_token, call_avg_price, put_avg_price, filled_at_ist, exit_owner` (safe `ALTER TABLE`, works on your existing DB) | ✔ |
| B6 | Row marked `FILLED` only when both legs are fully filled, with fill prices + tokens; otherwise the existing rollback runs | ✔ |
| B7 | Refuses to buy (`POSITION_ALREADY_OPEN`, Discord alert) if Kotak already holds either symbol | ✔ |
| B8 | `DRY_RUN: true` shipped; one switch per script | ✔ |

Removed: `itm_offset` setting and `select_itm_strikes` (ATM±100). Everything else (limit-buy with 1% buffer, 15 s fill
timeout, orphan-leg rollback, STOP file, Discord) is unchanged.

---

## 4. SELL – new `scripts/kotak_delta_neutral_exit.py`

### 4.1 States

```
PROTECT   → place −8 stops on both legs
HOLD_BOTH → watch both stops
CUT       → one stop filled → move the other leg's stop to (its price now − 30)
HOLD_ONE  → keep the winner; arm trailing at +60; stop = best − 40, never lower
CLOSING   → 15:15 / STOP file / loss cap / repeated order failures: cancel stops → market sell
DONE      → both legs flat; result saved (points, ₹, reason)
```

### 4.2 Behaviour worth knowing

| Situation | What it does |
|---|---|
| Cut | **Modifies** the kept leg's existing stop (it stays protected the whole time). If the modify fails it falls back to cancel + place. *(Changed from the earlier "cancel then place" plan.)* |
| Both stops fill together | Day ends `BOTH_SL` (≈ −16 to −18). |
| Stop triggers but doesn't fill (gap below the limit) | After 10 s: cancel it, sell at market. |
| Stop already below the market when it is time to place it | Sells that leg at market immediately (`STOP_ALREADY_HIT`). |
| Trail stop lags a fast drop (rate-limited modify) | Sells at market (`TRAIL_BREACH`). |
| Someone cancels a stop by hand | Re-placed; if the price is already below it, sells. |
| Time exit | Cancels the stop, **confirms it is cancelled**, then sells exactly what the position still holds – never more (no accidental short). |
| Daily loss cap | Combined −50 points → flatten. |
| Restart mid-day | State is in SQLite (`kdn_exit_state`); it resumes, adopts any live stop it finds, never double-places. |
| Order book / quotes unavailable | Does nothing on stale data; alerts after 3 failed refreshes. |

Stops are **SL-limit** (Kotak blocks SL-M on options). The limit sits `KOTAK_STOP_LIMIT_BUFFER_PCT` below the trigger –
**the adapter default is 2%** (≈ 4 points on a 212 stop), not a fixed 3 points as first drafted.

### 4.3 Safety

- Touches only the two symbols in today's ledger row, and never more than the ledger quantity: sells are capped at `min(ledger qty, held)`; the watchdog cancels only SELL orders of that size or smaller.
- **Manual / scalper-pro sell:** every 10 s the script compares the broker quantity with its own. Two readings in a row below 65 → that leg's stop is cancelled (so it can't sell a position you already sold) and any remainder is sold. The other leg then follows the normal cut rule.
- **Selling one leg yourself (scalper-pro):** Kotak blocks the sell while the KDN stop holds the quantity, so cancel the stop first. The script then waits 60 s (`manual_cancel_grace_s`) instead of re-placing it; once it sees the quantity gone it stands down for that leg (`EXTERNAL_EXIT`) and the other leg follows the cut rule. If you don't sell within 60 s the stop is re-placed; if price reaches the stop level during the wait, the leg is sold at market.
- A pre-existing stop is adopted only if it has the same quantity and a trigger within 1 point of ours; anything else is left alone.
- Every place/modify/cancel/sell runs under `broker_execution_lock("kotak")`; market sells re-read the position under the lock.
- Single instance via file lock; `--flatten-only` (watchdog) is deliberately lock-free.
- **Product mismatch guard:** if the BUY and exit YAMLs disagree on `product` (MIS vs NRML), the live exit script alerts and exits with code 3.
- **Mode mismatch guard:** if the exit script is in `DRY_RUN` but a *live* entry is FILLED, it alerts and exits with code 3 (positions would have no stops).
- STOP file flattens and exits. Every event is written to `kdn_exit_events` and Discord (title prefix `[PAPER]` in dry run).

### 4.4 Paper mode (DRY_RUN: true)

No broker call at all. The BUY script's first dry-run signal of the day becomes a paper entry (bought at its limit price), and
the whole state machine runs against bid prices read from the signals DB, with simulated stops and market orders. This is the
full-day rehearsal for step 1 of go-live.

---

## 5. Files

| File | Change |
|---|---|
| `scripts/kotak_delta_neutral_buy.py` | modified (B1–B8) |
| `scripts/kotak_delta_neutral_config.yaml` | modified (09:30, Mon–Fri, `allow_bs_fallback`, no `itm_offset`) |
| `scripts/kotak_delta_neutral_exit.py` | **new** |
| `scripts/kotak_delta_neutral_exit_config.yaml` | **new** |
| `scripts/kotak_delta_neutral_crontab.txt` | **new** (copy-paste cron lines, UTC) |
| `tests/test_kotak_delta_neutral.py` | **new** (63 tests, incl. Kotak market-order conversion, manual-sell detection, isolation tests and real Kotak order rows) |
| `tests/test_kotak_delta_neutral_buy.py` | updated 8 tests to the new design; added hand-off assertions |

Command line (exit script): *(none)* = run the watcher · `--once` one tick · `--status` today's saved state ·
`--flatten-only` watchdog · `--live` / `--dry-run` override the YAML.

## 6. Go-live checklist (in this order)

1. **Paper day.** Install the cron lines from `kotak_delta_neutral_crontab.txt` with both YAMLs at `DRY_RUN: true`.
   After 15:20 IST run `python scripts/kotak_delta_neutral_exit.py --status` and read
   `/home/ubuntu/logs/kotak_delta_neutral_exit_<date>.log`. Check: entry minute, −8 stops, cut/trail steps, 15:15 exit.
2. **Check Kotak details once** with your real account (cannot be tested offline): a stop order appears as
   `trigger_pending`; modify works on it; the order-book field names match (`average_price`, `trigger_price`).
3. **Switch both** YAMLs to `DRY_RUN: false` on the same morning – the mismatch guard stops you using only one.
4. Product is **NRML** in both YAMLs. Keep `DRY_RUN` and `product` identical in both files whenever you edit them.
5. Watch day 1 live with 1 lot; keep the `STOP` file command ready (`touch /home/ubuntu/nifty50_strategies/STOP`).
6. Judge after a month, not a week (research: +1,438 points over 52 days; Aug and Dec were slightly negative).

## 7. Risks

| # | Risk | Mitigation |
|---|---|---|
| R1 | **NRML has no broker auto square-off.** If the script, VM or Kotak token fails after 15:15, the pair is carried overnight, and Kotak stops expire at day end. (MIS would add Kotak's ~15:25 square-off, but scalper-pro sells in NRML, and an NRML sell of an MIS leg opens a short instead of closing it.) | 15:15 exit + watchdog at 15:18 and 15:22 + Discord alerts. Check Discord for "Day done" every day. |
| R2 | Live from day 1 is also the first test of real Kotak order behaviour. | Paper day first; step 2 above; 1 lot; STOP file. |
| R3 | Live ≠ backtest: research used minute bars and bid prices; live stops trigger on ticks and fills slip. | Every fill and trigger is logged; review after 2 weeks. |
| R4 | Same Kotak account used by other tracks (`TUESDAY_BROKER` / `THURSDAY_BROKER` set to `kotak`). The Tue/Thu exit manager, alpha FSM, 20% peak exit and `cycle_pl_monitor.py` act only on contracts of **their own cycle** (Redis `fno:kotak:enabled:*` keys / cycle DB) and sell the whole broker quantity of those contracts. Tue/Thu now run on Kotak (Dec-2026), so this applies. | **Do not register KDN legs in the cycle DB or Redis** (that would make them sell KDN lots). BUY refuses if Kotak already holds either contract (B7) **or** a Tue/Thu `fno:kotak:enabled:*` key exists for the same strike/type/expiry (`SHARED_CONTRACT`). SELL sells at most its own quantity. **One BUY system per day:** `LIVE_BUY_TRIGGER_TUESDAY/THURSDAY` = `false` on KDN days, KDN days limited by `allowed_weekdays`. Remaining gap only if a cycle BUY flag is left `true` on a KDN day: a cycle buying the same contract after KDN would also sell KDN's lots (cannot be closed without editing the locked scripts). |
| R5 | Kotak session token expires mid-day. | Token re-read each cycle; alert after 3 failed refreshes; watchdog uses its own session. |
| R6 | Only partly verified against the live Kotak API. The real 10-Dec-2026 order book confirmed `nOrdNo`, `trdSym`, `tok`, `trnsTp`, `ordSt`, `fldQty`, `avgPrc`, `qty`, `trgPrc` map correctly (a test now runs those rows through the adapter). It also showed the order type arrives in `prcTp`, which the shared adapter does not read (`order_type` is empty); the exit script now recognises stops by `prcTp`/trigger instead. Not yet seen live: a stop's `trigger pending` status, and modify. | Step 2 of the checklist: place one small stop by hand, fetch the order book, confirm `ordSt` reads `trigger pending` and `prcTp` reads `SL`. |
| R7 | Kotak converts API market orders into limits a band below LTP (SEBI: no market orders for retail algos); a fast fall can leave a KDN exit unfilled. Modify: the first live attempt (11-Dec-2026) was rejected with `body invalid`: the shared adapter sends plain form fields, while Kotak's docs require a single `jData` field. | Unfilled exit order cancelled and re-sent after 10 s (`exit_requote_s`). KDN sends modify in the documented `jData` format; after the first failed modify it uses cancel + re-place for the rest of the day (cut and trail; persisted across restarts). Modify keeps the order total at 65 after a partial fill and only touches a waiting stop. |
