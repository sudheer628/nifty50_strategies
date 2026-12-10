# KDN – Kotak Intraday Delta-Neutral: Operator's Guide

Plain-language guide to **what the KDN scripts do, what they will never do, and what to do by hand**.
Written 10-Dec-2026, at go-live (first live day: Fri 11-Dec-2026).
Design notes and risk list: `docs/INTRADAY_DELTA_NEUTRAL_PLAN.md`. Companion note in the scalper-pro repo: `KDN_AUTOMATION_NOTES.md`.

---

## 1. One-minute summary

- Every non-expiry trading day, the **BUY script** buys one NIFTY ITM1 pair on Kotak Neo: 1 lot CE (strike just below spot) and 1 lot PE (strike just above spot). It buys at the first minute between **09:30 and 10:45 IST** when CE delta + PE delta is within **±0.02**.
- The **SELL script** then manages the pair until it is flat:
  - It places a **−8 stop** on both legs.
  - When one leg's stop fills, the other leg's stop moves to **30 below its price at that moment**.
  - Once that leg is **+60** above that price, the stop **trails 40 below the best price**. The trail only moves up.
  - Anything still open is sold at **15:15**.
- Product is **MIS**. Kotak's own MIS square-off (~15:25) is only a backstop.
- Both scripts run from cron on the Ubuntu VM. All state lives in `/home/ubuntu/sqlite/strategies/kotak_delta_neutral.db`.

---

## 2. Files

| File | What it is |
|---|---|
| `scripts/kotak_delta_neutral_buy.py` | BUY (entry) script |
| `scripts/kotak_delta_neutral_config.yaml` | BUY settings |
| `scripts/kotak_delta_neutral_exit.py` | SELL (exit) script + watchdog (`--status` prints today's saved state; `null` = nothing saved yet) |
| `scripts/kotak_delta_neutral_exit_config.yaml` | SELL settings |
| `scripts/kotak_delta_neutral_crontab.txt` | The 6 cron lines (UTC) |
| `tests/test_kotak_delta_neutral.py`, `tests/test_kotak_delta_neutral_buy.py`, `tests/test_itm1_strikes.py` | 72 tests, no broker/network needed |
| `/home/ubuntu/sqlite/strategies/kotak_delta_neutral.db` | Ledger (`daily_entries`), SELL state (`kdn_exit_state`) and event log (`kdn_exit_events`) |
| `/home/ubuntu/logs/kdn_*_<date>.log`, `kotak_delta_neutral_exit_<date>.log` | Daily logs |

**Two settings must always match in both YAML files:**
- `DRY_RUN`: `true` = paper, `false` = live.
- `product`: `MIS`.

A test fails if `DRY_RUN` differs between the two files. The live SELL script refuses to start (Discord alert) if `product` differs.

---

## 3. A normal day (IST)

| Time | What happens |
|---|---|
| 09:28 | SELL script starts and waits for a filled entry |
| 09:29 | BUY script starts and checks once a minute from 09:30:15 |
| 09:30–10:45 | First minute with CE delta + PE delta within ±0.02: BUY places 2 limit orders (ask/LTP + 1%) and waits up to 15 s for both to fill |
| right after the fill | SELL places a −8 **SL-limit** stop on each leg ("trigger pending" in Kotak) and posts a "Protected" alert on Discord |
| during the day | Stops, cut, trail – see section 5 |
| 15:15 | Time exit: cancel stops, then sell what is left at market |
| 15:18, 15:22 | Watchdog: if anything KDN-owned is still open, cancel its stops and sell it (with an alert) |
| ~15:25 | Kotak's MIS auto square-off (backstop only; Kotak charges about ₹49 + GST per order) |

Cron also restarts both scripts every 5 minutes, as insurance. A restart is harmless:
- **BUY:** the flock lock skips the new start if the BUY script is already running. If today's entry is already done, the restarted script exits at once.
- **SELL:** the script has its own lock. A restart resumes from the state saved in SQLite, or exits if today is DONE.

**No entry today?** Common reasons, each shown in the BUY log:
- Expiry day or holiday (Redis `is_nifty_expiry_day` / `is_market_holiday`).
- Delta never came within ±0.02 by 10:45.
- Stale signals DB (`SKIP_STALE_SIGNALS`).
- Kill switch on.
- One of the refusals in section 6.

---

## 4. BUY behaviour

- **Strikes:** ITM1 on the nearest weekly expiry. Example: spot 25,963 → CE 25950, PE 26000.
- **Data:** delta comes from the signals DB, the same data the research used. If that row is older than 90 s, the minute is skipped. No Black-Scholes fallback (`allow_bs_fallback: false`).
- **One pair per day:**
  - A live entry is reserved in the ledger before any order is sent.
  - If a second run starts, it sees `ALREADY_ENTERED_TODAY`.
  - If a minute fails before ordering, the script tries again the next minute.
- **Both legs or none:** if only one leg fills (or part of one) within 15 s:
  - the unfilled order is cancelled;
  - any filled quantity is sold at market (`KDN-UNWIND`);
  - the day is marked `ROLLED_BACK`;
  - no second attempt is made that day.
- **Hand-off to SELL:** the ledger row stores the real average fill prices (not the limit prices), the instrument tokens and `exit_owner = KDN-EXIT`. The SELL script works from those prices.

---

## 5. SELL behaviour (state by state)

| State | What it does |
|---|---|
| **PROTECT** | Places a stop on each leg at fill price − 8. If a leg is already at or below that level, it is sold at market (`STOP_ALREADY_HIT`). |
| **HOLD_BOTH** | Watches both stops. |
| **CUT** | One stop has filled. The other leg's stop is **modified** to its current price − 30, so it stays protected throughout. If the modify fails, the stop is cancelled and placed again. |
| **HOLD_ONE** | Watches the kept leg. When it is +60 above the cut price, trailing starts: stop = best price − 40, moved only up. Small moves (< 2 pts) are ignored, and moves under 10 pts are sent at most once per 15 s. |
| **CLOSING** | Any exit reason: cancel the stop, **confirm it is cancelled**, then sell at market and confirm the fill. |
| **DONE** | Result posted on Discord (points and ₹, before costs). |

**Exit reasons**

| Reason | Meaning |
|---|---|
| `TIME_EXIT` | 15:15 reached |
| `KILL_SWITCH` | The `STOP` file exists |
| `LOSS_CAP` | Open + closed loss reached −50 points |
| `BOTH_SL` | Both legs stopped out |
| `KEPT_SL` | Kept leg stopped out before trailing started |
| `TRAIL_SL` | Kept leg stopped out after trailing started |
| `TRAIL_BREACH` | Price fell below the new trail level before the stop could be moved, so the leg was sold at market |
| `SL_UNFILLED_MARKET` | Stop triggered but did not fill in 10 s (limit skipped over), so the leg was sold at market |
| `EXTERNAL_EXIT` | You (or Kotak) sold the leg outside the script; see section 7 |
| `STOP_LOST_BELOW_MARKET` | Stop was missing and price was already at or below its level, so the leg was sold at market |

**About the stops:** Kotak rejects SL-M orders on options, so stops are **SL-limit**. The limit is 2% below the trigger (`KOTAK_STOP_LIMIT_BUFFER_PCT`); for example, a 212 trigger gets a limit of about 207.75. In a very fast fall the limit can be skipped over. The 10-second "triggered but unfilled" rule covers that case.

---

## 6. Safety rules built in

**The SELL script never sells more than KDN bought**
- Every sell is `min(65, quantity Kotak shows)`, re-read under the broker lock just before the order. It can't create a short.
- The watchdog sells at most the ledger quantity and only cancels SELL orders of that size or smaller.

**It never touches someone else's orders**
- It only works on today's two KDN symbols.
- An existing stop is adopted (for example after a restart) only if it has **the same quantity and a trigger within 1 point** of the stop KDN would place.
- Kotak's order book sends the order type in `prcTp`, which the shared adapter does not read. KDN recognises stops by `prcTp` / trigger price instead. This was checked against the real 10-Dec-2026 order book.

**No duplicate stops after a crash**
- Each new stop is saved to SQLite the moment it is placed.
- A restart resumes with the same stop IDs.

**BUY refuses to enter (Discord alert) when:**
- Kotak already holds either contract (`POSITION_ALREADY_OPEN`).
- A Tue/Thu cycle on Kotak is authorised for the same strike/side/expiry, via Redis `fno:kotak:enabled:*` (`SHARED_CONTRACT`).

**SELL refuses to run (Discord alert, exit code 3) when:**
- It is in paper mode but a live entry is FILLED (`MODE MISMATCH`). The positions would have no stops.
- BUY and SELL YAMLs disagree on `product` (`PRODUCT MISMATCH`).

**Other safety behaviour**
- Every place, modify, cancel and sell runs under `broker_execution_lock("kotak")`, shared with the other Kotak tools in this repo.
- Repeated order failures (3) on a step: that leg is sold at market, with an alert.
- Lost broker data: alerts after 3 and 10 failed refreshes. Stop, cut and trail steps pause while the order book is unavailable. An exit already in progress, the 15:15 time exit and the STOP file still go ahead.

---

## 7. Things you do by hand

**Stop everything now**
```bash
touch /home/ubuntu/nifty50_strategies/STOP
```
- The SELL script cancels both stops and sells both legs, then exits.
- The BUY script will not enter while the file exists.
- **Delete the file afterwards** (`rm /home/ubuntu/nifty50_strategies/STOP`), or tomorrow will be skipped too.

**Sell one leg yourself (scalper-pro / Kotak app)**
0. *(scalper-pro only)* KDN legs are not in scalper-pro's ledger, so first **import the leg** from scalper-pro's broker preview. It is adopted as `BROKER_SYNC` with Auto EOD off, so scalper-pro's 15:00 square-off still ignores it. Don't arm a scalper-pro stop or target on it.
1. Kotak blocks the sell while the KDN stop holds the quantity, so **cancel that leg's KDN stop first**.
2. The SELL script sees the cancel and **waits 60 s** instead of putting the stop back (`manual_cancel_grace_s`). Discord shows "SL order cancelled".
3. **Sell the leg within 60 s.** The script sees the quantity is gone, logs `EXTERNAL_EXIT` and stops managing that leg. It never sells it itself.
4. The other leg continues under the normal rule (stop to price − 30, then trail).

| If… | Then… |
|---|---|
| you don't sell within 60 s | the stop is put back at the same level (Discord: "Stop re-placed") |
| price falls to the stop level during the 60 s | the script sells that leg at market |
| you sell only part (e.g. 25 of 65) | the script sells the remainder after cancelling the stop |
| you sell without cancelling the stop (if Kotak ever allows it) | within ~20 s (two readings 10 s apart) the script sees the lower quantity, cancels the stop and stands down |

Limit: avoid cancelling a stop in the ~2 seconds right after the first leg exits, while the script is moving the other stop (state CUT).

**Sell both legs yourself:** use the `STOP` file instead. It's one step and leaves nothing behind.

**Move a stop yourself:** don't. Edit the YAML for the next day instead. If you modify a KDN stop by hand, the script keeps using its own trigger level the next time it moves that stop.

**Switch paper ↔ live:** change `DRY_RUN` in **both** YAML files before 09:28.

---

## 8. Other tools on the same account – no conflict

**scalper-pro** (portal) only manages positions in its own ledger. Its 15:00 IST auto square-off, 15:10 cron fallback, Square-off ALL, protective stops and VM target/trail never touch KDN legs unless you import a leg and arm something on it yourself (don't). See `scalper-pro/KDN_AUTOMATION_NOTES.md`. The two programs share no lock; they stay safe by keeping out of each other's positions.

### Other scripts in this repo

The Tue/Thu exit managers, alpha FSM, 20% peak exit and `cycle_pl_monitor.py` only act on contracts **of their own cycle**: Redis `fno:{broker}:enabled:*` keys and cycle-DB legs. With Tue/Thu on **Upstox** (the default), they never see KDN's Kotak positions.

- **Never register KDN legs in the cycle DB or in Redis enabled keys.** That would make those scripts manage and sell KDN lots, which is exactly the duplicate SELL to avoid.
- **Keep `TUESDAY_BROKER` / `THURSDAY_BROKER` on Upstox.** If Tue/Thu ever move to Kotak and buy the same contract *after* KDN, their locked scripts would also sell it. BUY's `SHARED_CONTRACT` check only covers the case where they hold it first.

---

## 9. Checking on a day

```bash
cd ~/nifty50_strategies
.venv/bin/python scripts/kotak_delta_neutral_exit.py --status          # saved SELL state (null = nothing yet)
tail -f /home/ubuntu/logs/kotak_delta_neutral_exit_$(date +%F).log
sqlite3 /home/ubuntu/sqlite/strategies/kotak_delta_neutral.db \
  "SELECT ts_ist, state, action, order_id, price, detail FROM kdn_exit_events WHERE trade_date=date('now','+330 minutes') AND paper=0 ORDER BY id;"
sqlite3 /home/ubuntu/sqlite/strategies/kotak_delta_neutral.db \
  "SELECT trade_date, status, call_symbol, call_avg_price, put_symbol, put_avg_price FROM daily_entries ORDER BY trade_date DESC LIMIT 5;"
```

Other commands for the SELL script:
- `--once`: one tick.
- `--flatten-only`: run the watchdog now.
- `--live` / `--dry-run`: override the YAML for one run.

**What a good first live day looks like**
- In Kotak, two SL SELL orders, 65 qty each, trigger = fill − 8, status "trigger pending".
- Discord shows "Entry Filled", then "Protected", then the cut/trail events and finally "Day done".

---

## 10. Settings you may want to change later (SELL YAML)

| Key | Default | Meaning |
|---|---|---|
| `loser_cut_pts` | 8 | First stop distance |
| `kept_stop_pts` | 30 | Stop distance on the kept leg after the cut |
| `trail_arm_pts` / `trail_giveback_pts` | 60 / 40 | When trailing starts / how far behind the best price |
| `time_exit_ist` | 15:15 | Final exit |
| `daily_loss_cap_pts` | 50 | Flatten at −50 points combined |
| `unfilled_sl_market_after_s` | 10 | Triggered-but-unfilled stop goes to market after this |
| `position_check_s` | 10 | How often broker quantity is compared with KDN's |
| `manual_cancel_grace_s` | 60 | Wait before re-placing a stop you cancelled |

Change values in both the YAML and, if behaviour changes, the tests. Judge the strategy over a month, not a week: the research made +1,438 points over 52 days, and August and December were slightly negative.

---

## 11. Known limits

- First live use of Kotak stop **placement and modify** from this repo is 11-Dec-2026. Order-book parsing was checked on real data; stop status ("trigger pending") and modify were not.
- Research used minute bars and bid prices. Live stops trigger on ticks and fills can slip.
- Paper mode prices come from the signals DB (bid, falling back to LTP), not live quotes.
