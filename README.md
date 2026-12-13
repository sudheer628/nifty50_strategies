# NIFTY50 Weekly Option Data Collection Strategy

## 1. Objective

Build one self-contained option data collection strategy for NIFTY50 without placing any orders.

This strategy:

- Collects NIFTY50 market data via Angel One SmartAPI,
- Selects one PUT strike and one CALL strike from Tuesday's first-trigger LTP,
- Collects option prices for the selected strikes across the full weekly window,
- Stores all data in SQLite for long-term reuse,
- Is isolated from other strategies while sharing a common Angel One SmartAPI data layer.

---

## 2. Scope

### In scope

- Automated weekly option data collection (NIFTY50 spot + option chains)
- Tuesday fixed ITM1 strike selection (CE one strike below spot, PE one strike above; same rule on Thursday)
- Parallel 3-Day Thursday Strategy Track (Thursday–Monday cycle tracking fresh strikes locked on Thursday open, running alongside the Tuesday master cycle)
- Price collection every 30 minutes from 09:31 AM to 15:31 PM IST
- Smart Entry Gate timing (volatility, momentum, and technical filters with counterfactual shadow logging)
- Decoupled FSM Strategy Engine (trailing stop ladders, profit harvest, salvage stops)
- Monday Gamma Sniper (intraday simulated scalping with targets, SL, and time-stops)
- Common data source via Angel One SmartAPI with Redis JWT auth
- Persistent storage in SQLite (per-cycle DBs) and MongoDB Atlas synchronization
- Automated post-market weekly close orchestration and HTML/chart reporting

- **Broker-Segregated Live F&O Trailing Stop-Loss Order Execution**: Dedicated exit managers (`Tuesday-Fno-Exit-Orders-V1.py` on Upstox and `Thursday-Fno-Exit-Orders-V1.py` on the Thursday broker, currently Upstox via `THURSDAY_BROKER`) managing Stop-Loss Market (SL-M) orders, triggered strictly when Alpha FSM exit signals trigger in `sentinel-hermes`
- **1-Minute Broker-Agnostic Delta-Neutral Paired MARKET BUY Entry**: Both `weekly_option_collector.py --delta-entry` (Tuesday) and `thursday_option_collector.py --delta-entry` (Thursday) scan `/home/ubuntu/sqlite/signals_data_<YYYY>_<MM>.db` every 1 minute (`09:30–10:45 IST`) and trigger paired BUY orders across any configured broker (`Upstox`, `AngelOne`, `Kotak Neo`) as soon as ITM1 `|ce_delta + pe_delta| <= 0.02`. Idempotency is strictly enforced via 5-layer locking (`flock`, `broker_execution_lock`, atomic `PENDING_SUBMIT` SQLite slot reservation, `strategy_buy_snapshots`, broker order book `TUE-BUY`/`THU-BUY`, and net positions). Unmatched cycles close as `SKIPPED_DELTA_WINDOW` after `10:45 IST`. Existing 30-min collector crons automatically run in `monitor_only` mode (`DELTA_NEUTRAL_ENTRY_ENABLED=true`).
- **Architecture & Decision Flow Documentation**: See [`docs/CYCLE_EXIT_ARCHITECTURE_AND_DECISION_TREE.md`](docs/CYCLE_EXIT_ARCHITECTURE_AND_DECISION_TREE.md) for the complete decision tree, 20% strangle lock vs Alpha FSM hierarchy, manual operator square-off reconciliation, and critical architectural governance rules.
- **Broker-Segregated Live F&O Trailing Stop-Loss Order Execution**: Dedicated exit managers (`Tuesday-Fno-Exit-Orders-V1.py` on Upstox and `Thursday-Fno-Exit-Orders-V1.py` on Upstox) managing market exits triggered strictly when Alpha FSM or the 20% strangle profit target authorizes them in Redis.
- **Broker Manual-Exit Auto-Reconciliation & Manual Exit Tracking**: Automatically synchronizes trader manual square-offs performed on broker apps into `MANUAL_CLOSED` FSM states via `scripts/auto_record_manual_exit.py` (and CLI `scripts/mark_manual_exit.py`), purges Redis keys, updates unified store/MongoDB, marks cycles closed when all legs terminate, and disarms exit gates (`ORDERS_LIVE_* = 0`). Suppresses false Alpha exit alerts in `sentinel-hermes`.

### Out of scope

- General equity or cash market order execution
- Broker per track is set in `.env` (`TUESDAY_BROKER`, `THURSDAY_BROKER`; both currently `upstox`)
- Stale retry attempts (cycles with insufficient funds are safely skipped rather than retried late)

---

## 3. Project Structure

```
nifty50_strategies/
├── .env.example                         # Template for credentials & config
├── .gitignore
├── requirements.txt                     # Runtime dependencies
├── config.py                            # Central config, Redis factory, constants
├── common/
│   ├── __init__.py
│   ├── angelone_client.py               # SmartAPI auth + market data fetchers
│   ├── broker_adapters.py               # Unified broker positions & order-book adapter, contract matching, status normalization
│   ├── entry_order_manager.py           # Paired MARKET BUY executor, funds preflight & cancel-and-SELL rollback
│   ├── expiry.py                        # Expiry resolution + static strike selector
│   ├── calendar_utils.py                # Holiday detection via Upstox API, cycle extensions (Wed/Fri) & cycle calendar
│   ├── entry_gate.py                    # Smart Entry Gate (deferral & shadow logging)
│   ├── fno_keys.py                      # Canonical Redis key building, multi-format expiry normalization & parsing
│   ├── fsm_strategy.py                  # Decoupled FSM (harvest, trailing stop, salvage)
│   ├── kotak_neo_adapter.py             # Kotak Neo API adapter for authentication, order placement & positions
│   ├── profit_monitor.py                # Peak-profit alert engine & future broker execution seam
│   ├── storage.py                       # SQLite persistence, JSON snapshot & migrations
│   ├── unified_strategy_store.py        # Centralized MongoDB Atlas & Redis store + exit order authorization
│   └── upstox_feed_reader.py            # Upstox market data feed reader for spot & options
├── strategies/
│   ├── __init__.py
│   ├── weekly_option_collector.py       # Master weekly strategy entry point (runs :01 & :31; Tuesday 5-day cycle)
│   ├── thursday_option_collector.py     # Standalone Thursday-to-Monday collector (runs :02 & :32; Thursday 3-day cycle)
│   ├── monday_gamma_sniper.py           # Monday afternoon gamma scalper (runs every 10m)
│   └── peak_profit_monitor.py           # Standalone 15-min peak monitor (runs :16/:46 & :17/:47)
├── scripts/
│   ├── Tuesday-Fno-Exit-Orders-V1.py    # Dedicated Tuesday 5-day cycle Upstox trailing SL manager (tag: TUE-SL)
│   ├── Thursday-Fno-Exit-Orders-V1.py   # Dedicated Thursday 3-day cycle trailing SL manager (broker per THURSDAY_BROKER) (Redis order_id tracking)
│   ├── auto_record_manual_exit.py       # Auto-detects broker app manual square-offs, reconciles FSM to MANUAL_CLOSED, closes finished cycles & disarms exit gates
│   ├── mark_manual_exit.py              # CLI tool to record manual broker square-off (CALL/PUT) with fill price
│   ├── register_manual_entry.py         # CLI tool to register manual paired entries into snapshot and Redis
│   ├── bootstrap_active_strategies.py   # Re-seeds active_strategies.json from active snapshots
│   ├── run_weekly_close.py              # Master weekly close orchestrator (runs Mon 15:37)
│   ├── run_thursday_close.py            # Thursday cycle close orchestrator (runs Mon 15:38)
│   ├── send_weekly_report.py            # Monday HTML email + chart generator (supports --track)
│   ├── compare_ai_vs_static_benchmark.py # Retrospective side-by-side P&L comparison
│   ├── compare_entry_timing_counterfactuals.py # Counterfactual entry timing evaluation
│   └── sync_to_mongodb.py               # MongoDB Atlas derivatives synchronization CLI (supports --track)
├── tests/                               # 520+ automated pytest unit tests across 33 suites
│   ├── test_angelone_resolution.py
│   ├── test_broker_manual_exit_reconciliation.py # Manual exit detection, contract matching & fail-closed order checks
│   ├── test_calendar_utils.py
│   ├── test_daily_buy_triggers_and_idempotency.py # Daily paired BUY trigger flags, auto-disarm & idempotency
│   ├── test_entry_gate.py
│   ├── test_fno_keys.py                 # Expiry normalization, key formatting, parsing & year-boundary tests
│   ├── test_fsm_strategy.py
│   ├── test_gamma_sniper.py
│   ├── test_itm1_strikes.py
│   ├── test_kotak_neo_adapter.py
│   ├── test_kotak_neo_buy_orders.py
│   ├── test_manual_exit.py
│   ├── test_multi_broker_routing.py
│   ├── test_nifty_spot_feed.py
│   ├── test_order_failure_alerting.py
│   ├── test_paired_entry_executor.py
│   ├── test_profit_monitor.py
│   ├── test_redis_first_config.py
│   ├── test_register_manual_entry.py
│   ├── test_shared_contract_isolation.py
│   ├── test_standalone_peak_monitor.py
│   ├── test_storage.py
│   ├── test_thursday_fno_exit.py        # Thursday exit manager unit tests
│   ├── test_thursday_retry_simulation.py
│   ├── test_thursday_strategy.py
│   ├── test_timing_counterfactuals.py
│   ├── test_track_quantity_isolation.py
│   ├── test_tuesday_fno_exit.py         # Tuesday exit manager unit tests
│   ├── test_unified_strategy_store.py   # Strategy store & exit authorization tests
│   ├── test_upstox_feed_reader.py
│   ├── test_upstox_ltp_lookup.py
│   ├── test_weekly_collector.py
│   └── test_weekly_report.py
└── cron/
    └── nifty50_weekly_report.cron       # Legacy reference (orchestrated by run_weekly_close)
```

### Module descriptions

| Module | Purpose |
|---|---|
| `config.py` | Loads `.env`, Redis client factory, constants (strike step=100, lot size=65, NIFTY token, Angel One base URL, storage paths, Thursday strategy constants) |
| `common/angelone_client.py` | JWT auth from Redis `angelone_jwt_feed`, NIFTY spot LTP, daily instrument-master option lookup, and `get_nifty_option_chain()` for CALL+PUT LTPs |
| `common/broker_adapters.py` | Unified broker positions & order-book adapter for Upstox, Angel One, and Kotak Neo; enforces exact contract matching, status normalization, and exposure checks |
| `common/expiry.py` | `get_next_weekly_expiry()`, `is_tuesday()`, `format_expiry_angelone()`, `format_expiry_file()`, `strike_selector()` (static 100-pt grid), `itm1_strikes()` (fixed ITM1 50-pt grid, used by both tracks) |
| `common/calendar_utils.py` | NSE holiday calendar resolution via Upstox API with in-process caching, strategy start/closing day detection (Tuesday master, Thursday 3-day), and Monday-holiday deferred close handling |
| `common/entry_gate.py` | Smart Entry Gate: checks trend, ATR, and momentum filters at cycle open to gate entry; writes counterfactual shadow records on deferral |
| `common/fno_keys.py` | Canonical Redis key builder (`fno:{broker}:enabled:{cycle}:{expiry_iso}:{strike}:{option_type}`), multi-format expiry normalization (ISO, Upstox format, Angel One format, compact format, yearless `4AUG`), and key parser |
| `common/fsm_strategy.py` | Decoupled Finite State Machine trade manager: tracks trailing stop ladders by days-to-expiry (25% buffer for >5 DTE, 18% for 1.5–5 DTE), harvest rules (+50% leg profit), and capital salvage stop rules |
| `common/kotak_neo_adapter.py` | Dedicated Kotak Neo OpenAPI adapter for session authentication, fund verification, paired/exit execution (uses `SL` with configurable limit buffer instead of `SL-M` on NSE options), and `expDt`/epoch-safe position & order-book normalization |
| `common/profit_monitor.py` | Peak-profit alert engine & future broker execution seam; parameterized with `snapshot_filepath` and `track_label` for track-isolated high-water marks |
| `common/storage.py` | SQLite persistence layer: `init_db()`, `build_thursday_db_path()`, auto-migrations for integer timestamps and FSM columns, trade updating, and active/archive JSON snapshot management (`filepath` parameterized) |
| `common/unified_strategy_store.py` | Centralized MongoDB Atlas and Redis store; publishes exit order authorization to Redis (`publish_exit_authorization_to_redis()`) with strict Alpha-only exit gating (`cat == "alpha_fsm"`), 7-day TTL, and fast gate keys (`ORDERS_LIVE_TUE`, `ORDERS_LIVE_THU`) |
| `common/upstox_feed_reader.py` | Upstox market data feed reader for spot indices and option strike pricing |
| `strategies/weekly_option_collector.py` | Cron-invoked master collector (:01 & :31): handles Tuesday cycle initialization, Smart Gate evaluation, option LTP capture, FSM state updates, and counterfactual logging |
| `strategies/thursday_option_collector.py` | Cron-invoked standalone Thursday collector (:02 & :32): manages parallel 3-day strangle (Thu–Mon), evaluates Smart Gate, selects strikes, updates 18% trailing stop FSM, and logs to `current_thursday_buy.json` |
| `strategies/monday_gamma_sniper.py` | Monday afternoon gamma scalper (13:15–15:00 IST): evaluates 5-min VWAP and volume surges ($\ge 1.5\times$) with target (+75%), stop-loss (-35%), and 15:10 IST time-stop |
| `strategies/peak_profit_monitor.py` | Standalone 15-minute peak monitor (runs :16 & :46 for weekly; :17 & :47 for thursday via `--track thursday`): checks floating strangle profits against high-water marks |
| `scripts/Tuesday-Fno-Exit-Orders-V1.py` | Dedicated Tuesday 5-day cycle exit & trailing SL-M order manager (broker per `TUESDAY_BROKER`: Upstox, Angel One, or Kotak Neo); enforces `tag="TUE-SL"`, defers during the opening volatility window (`09:15–09:35 IST` default), and uses `broker_execution_lock` + 15:30:00 IST cutoff and holiday checks |
| `scripts/Thursday-Fno-Exit-Orders-V1.py` | Dedicated Thursday 3-day cycle exit & trailing SL-M order manager (broker per `THURSDAY_BROKER`: Upstox, Angel One, or Kotak Neo); enforces `producttype="CARRYFORWARD"` where required, defers during the opening volatility window (`09:15–09:35 IST` default), and uses `broker_execution_lock`, `LOTS_THURSDAY`, `ORDERS_LIVE_THU`, and holiday/market-hours guards |
| `scripts/auto_record_manual_exit.py` | Auto-detects manual broker app square-offs, reconciles active snapshot FSM legs to `MANUAL_CLOSED`, clears Redis trailing/auth keys, marks cycle closed when all legs end, and resets `ORDERS_LIVE_* = 0` |
| `scripts/cycle_pl_monitor.py` | Per-cycle P&L monitor & combined profit-exit executor (`--tuesday` / `--thursday`, JSON or `--table`). With `--profit-exit --execute`, owns the 1-min opening volatility window (`09:15–09:35 IST` default: `>30%` combined with 2 legs open, `>=50%` on open leg with 1 leg open) and runs every 4 min (`>=20%` combined) from `09:39 IST` onward via `broker_execution_lock` (see section 8 & `docs/CYCLE_EXIT_ARCHITECTURE_AND_DECISION_TREE.md`). Dry-run unless `--execute` |
| `scripts/mark_manual_exit.py` | CLI tool to manually record broker square-offs (CALL or PUT) with fill price into snapshot, Redis, and unified store |
| `scripts/register_manual_entry.py` | CLI tool to register manual entries into snapshot and Redis for live tracking |
| `scripts/run_weekly_close.py` | Unified master weekly orchestrator (Mon 15:37 IST / Tue 09:07 deferred): closes active cycle upfront, runs report email, benchmark scoring, SQLite merge, and skill generation |
| `scripts/run_thursday_close.py` | Dedicated Thursday cycle close orchestrator (Mon 15:38 IST / Tue 09:08 deferred): marks Thursday snapshot closed, sends Thursday report email, and syncs to MongoDB Atlas (skips LLM skill generation) |
| `scripts/compare_ai_vs_static_benchmark.py` | Reconstructs static $\pm 100$ strike LTPs from `signals_data_*.db` `option_chain_surface` to compute side-by-side outperformance delta vs AI strategy |
| `scripts/send_weekly_report.py` | Monday HTML email + chart generator; parameterized with `--track weekly|thursday` (uses fixed 65-share lot size) |
| `scripts/sync_to_mongodb.py` | CLI tool to push weekly strategy dossiers (`derivative_strategies`) and recompute the living KPI rollup (`derivative_master`) in MongoDB Atlas; supports `--track` and auto-detection |

---

## 4. Weekly Data Collection Logic (Final)

### 4.1 Simplified cycle model

The original plan (section 4.4) proposed a "double collection" model where the old and new cycles ran in parallel on the second Tuesday. That proved too complex. The simplified model is:

- **Data collection ends on Monday.** The previous weekly cycle is complete.
- **Fresh collection starts every Tuesday** for the next weekly expiry.
- **No parallel (double) collection** on Tuesday — a clean break between cycles.

### 4.2 Collection schedule

- Every Tuesday at 09:31 AM IST, a fresh weekly cycle begins targeting the **next** weekly expiry.
- Data is collected every 30 minutes from 09:31 AM to 15:31 PM IST, Tuesday through Monday.
- The cycle ends on Monday; the next Tuesday starts a new cycle.

### 4.3 Example: Aug 4 through Aug 11

| Date     | Day     | Active cycle                 | Snapshot                                                                                   |
| -------- | ------- | ---------------------------- | ------------------------------------------------------------------------------------------ |
| 4 Aug    | Tue     | New: expiry Aug 11           | `current_week_buy.json` (4th Aug prices)                                                   |
| 5-10 Aug | Wed-Mon | Same cycle continues         | Unchanged                                                                                  |
| 11 Aug   | Tue     | Old ends; new: expiry Aug 18 | Snapshot archived as `current_week_buy_20260804.json`; new `current_week_buy.json` written |

### 4.4 Mid-Tuesday start (Scenario 1)

If the script is started mid-Tuesday (missing the 9:31 AM trigger) with **no** pre-existing `current_week_buy.json`:

- The code creates the snapshot automatically using the current option LTPs as buy prices.
- No manual intervention is required — the script handles it gracefully.
- The `week_start_date` in the snapshot reflects the actual Tuesday date.

### 4.5 Manual snapshot (Scenario 2)

If `current_week_buy.json` is manually created with correct Tuesday 9:31 AM
prices before the script runs:

- The code detects that the snapshot covers the currently active Tuesday-Monday cycle.
- It reuses that snapshot's expiry, CALL/PUT strikes, and buy prices instead of
  recalculating them from later daily opens.
- This is useful when the first few triggers are missed and accurate 9:31 AM prices are known.

For a mid-cycle start on Monday 10 Aug 2026, with the cycle that began Tuesday
4 Aug and expires Tuesday 11 Aug, the manual snapshot is:

```json
{
  "strategy_name": "nifty50_weekly_option_collector",
  "cycle_id": "20260804-manual",
  "week_start_date": "20260804",
  "expiry_date": "20260811",
  "call_strike": 24700,
  "put_strike": 24500,
  "call_buy_price": 92.0,
  "put_buy_price": 82.0,
  "captured_at": 1785854400
}
```

### 4.6 Fixed ITM1 Strike Selection (since 2026-11-12)

Both tracks select strikes deterministically with `common/expiry.py:itm1_strikes()`:
1. **Spot anchor**: the NIFTY LTP at the cycle's first trigger.
2. **CALL**: nearest 50-point strike strictly below spot (one step In-The-Money).
3. **PUT**: nearest 50-point strike strictly above spot (one step In-The-Money).
4. **Grid step**: `ITM1_STRIKE_STEP` in `.env` (default 50).

Example: spot 25325.15 gives CE 25300 / PE 25350.

No AI / LLM inference is used for strike selection. The previous AI selector (`common/ai_strike_selector.py`) was removed on 2026-11-12 after it chose CE 25150 / PE 25550 (about 175/225 points ITM) and the BUY was rejected for insufficient funds.

Snapshots record `selection_mode: "ITM1_FIXED"`. The estimated deltas logged alongside the strikes are Black-Scholes telemetry only and do not drive selection.

### 4.7 Weekly Closed-Loop Lifecycle & Holiday Adaptation

```
                    WEEKLY LIFECYCLE WITH HOLIDAY RESOLUTION
                    
  Strategy Start Day     nifty50_strategies evaluates Smart Gate & selects ITM1 strikes
  (Tue 09:31 IST,        • Captures buy prices into current_week_buy.json (status: ongoing)
  or Wed if Tue Hol):    • Evaluated 3 mins later at 09:34 IST by sentinel-hermes
                                          │
                                          ▼
  Market Trading Days    • Collector (:01 & :31) saves option LTPs & updates FSM states
  (Every 30 mins):       • Inference runner (:04 & :34) evaluates P&L, stops & Greeks
                         • Skips automatically on exchange holidays
                                          │
                                          ▼
  Strategy Closing Day   nifty50_strategies scripts/run_weekly_close.py orchestrates:
  • Normal Monday:       1. Marks active cycle status: "closed" upfront
    15:37 IST (10:07 UTC)2. send_weekly_report.py (HTML email & chart report)
  • Monday Holiday:      3. compare_ai_vs_static_benchmark.py (AI vs Static scoring)
    Deferred to Tuesday  4. sentinel-hermes/run_weekly_merge.sh (builds merged SQLite)
    09:07 IST (03:37 UTC)5. sentinel-hermes/skill_generator.py (synthesizes skill & Mongo sync)
                                          │
                                          ▼
  Dynamic Injection:     inference_runner.py automatically reads the newly synthesized
                         skill on cycle start, continuously compounding learned rules!
```

#### 4.7.1 Exchange Holiday Expiry Preponement Rule (`common/expiry.py`)

Under Indian exchange rules (NSE/NFO), when a scheduled weekly contract expiry falls on an exchange trading holiday, the contract expiry is **preponed to the preceding active trading day**:
- **Automatic Stepping**: When resolving [`get_next_weekly_expiry(from_date)`](file:///c:/Users/sai-s/Documents/GitHub/nifty50_strategies/common/expiry.py), the system checks the target Tuesday against [`check_nse_holiday()`](file:///c:/Users/sai-s/Documents/GitHub/nifty50_strategies/common/calendar_utils.py). If the Tuesday is an NSE trading holiday (e.g. `2026-10-20` Dussehra), the algorithm automatically steps backward day-by-day (skipping weekends and preceding holidays) to locate the actual open trading day (Monday, `2026-10-19`).
- **Angel One Scrip Master Alignment**: Guarantees that the formatted Angel One expiry string (e.g., `"19OCT2026"`) matches listed exchange contracts (`NIFTY19OCT26...`), preventing scrip lookup errors.
- **Expiry-Day Rollover**: If `from_date` is on or after the preponed expiry day itself (e.g. calling on Monday, `2026-10-19`), the resolver automatically rolls forward to the following week (`2026-10-27`).

### 4.8 Parallel 3-Day Thursday Strategy Track (September 2026+)

Running concurrently with the 5-day Tuesday-to-Monday master cycle, the project includes a standalone **Parallel 3-Day Thursday Strategy Track** (`strategies/thursday_option_collector.py`):

#### 1. Strategic Thesis & Rationale
- **Targeting Shorter Expiry Horizon**: Initiating long strangles on Thursday morning (~5.0 Days to Expiry, DTE) targets accelerated theta decay and explosive gamma convexity heading into Monday afternoon.
- **Fresh Strike Calibration**: Striking decisions on Thursday morning use the updated Thursday spot LTP rather than holding strikes locked on Tuesday morning. This prevents the position from becoming deeply out-of-the-money if the market made a large trending move on Tuesday or Wednesday.
- **Zero Disturbance to Master Track**: The Thursday strategy runs completely independently from the master Tuesday strategy with segregated databases, dedicated JSON snapshots, isolated FSM state, and dedicated report dispatchers.

#### 2. Thursday Closed-Loop Lifecycle

```
                    PARALLEL 3-DAY THURSDAY LIFECYCLE
                    
  Thursday 09:31 IST     thursday_option_collector.py evaluates Smart Gate & selects Strikes
  (or Fri if Thu Hol):   • Captures buy prices into current_thursday_buy.json (status: ongoing)
                         • Evaluated 3 mins later at 09:35 IST by sentinel-hermes (--track thursday)
                                           │
                                           ▼
  Active Trading Days    • Collector (:02 & :32) saves option LTPs & updates 18% FSM states
  (Thu, Fri, Mon):       • Standalone peak monitor (:17 & :47) checks high-water mark profits
                         • Inference runner (:05 & :35) evaluates P&L, stops & Greeks
                         • Skips automatically on exchange holidays
                                           │
                                           ▼
  Cycle Closing Day      nifty50_strategies scripts/run_thursday_close.py orchestrates:
  • Normal Monday:       1. Marks active cycle status: "closed" in current_thursday_buy.json
    15:38 IST (10:08 UTC)2. send_weekly_report.py --track thursday (HTML email & chart report)
  • Monday Holiday:      3. sync_to_mongodb.py --track thursday (MongoDB Atlas sync)
    Deferred to Tuesday  4. Intentionally skips LLM skill generation (per design specification)
    09:08 IST (03:38 UTC)
```

#### 3. Core Isolation Guarantees

| Component | Master Weekly Track (Tuesday Start) | Parallel 3-Day Track (Thursday Start) |
|---|---|---|
| **Strategy Identifier** | `nifty50_weekly_option_collector` | `nifty50_thursday_3day_collector` |
| **Active Cycle Snapshot** | `current_week_buy.json` | `current_thursday_buy.json` |
| **Archived Snapshot** | `current_week_buy_{YYYYMMDD}.json` | `current_thursday_buy_{YYYYMMDD}.json` |
| **SQLite Database** | `nifty50_weekly_data_{start}_{expiry}.db` | `nifty50_thursday_data_{start}_{expiry}.db` |
| **Collection Collector** | `strategies/weekly_option_collector.py` (:01, :31) | `strategies/thursday_option_collector.py` (:02, :32) |
| **Peak-Profit Monitor** | `strategies/peak_profit_monitor.py` (:16, :46) | `strategies/peak_profit_monitor.py --track thursday` (:17, :47) |
| **Cycle Close Script** | `scripts/run_weekly_close.py` (Mon 15:37 IST) | `scripts/run_thursday_close.py` (Mon 15:38 IST) |
| **Email Report Dispatch** | `scripts/send_weekly_report.py` | `scripts/send_weekly_report.py --track thursday` |
| **MongoDB Atlas Document**| `_id: NIFTY50_{start}_{expiry}` | `_id: NIFTY50_THU_{start}_{expiry}` |
| **MongoDB Master Rollup** | Updates `derivative_master` living KPIs | **Excluded** from updating `derivative_master` |
| **LLM Skill Generation** | Generates `skills/skill_*.md` via Claude Sonnet | **Skipped** (bypasses skill generation) |

#### 4. Decoupled FSM Trailing Stop Adaptation
Because the Thursday strangle begins at $\approx 5.0$ DTE, [`common/fsm_strategy.py`](file:///c:/Users/sai-s/Documents/GitHub/nifty50_strategies/common/fsm_strategy.py) automatically places entry directly into the **18% trailing buffer bracket** (covering 1.5–5.0 DTE). This tighter buffer is economically optimized for shorter-duration options experiencing rapid theta decay, compared to the looser 25% buffer applied to Tuesday entries (>5 DTE).

### 4.9 Decoupled Leg Finite State Machine (Alpha FSM Engine)

While the baseline strategy holds both option legs blindly until the final Monday close, the **Alpha FSM Engine** ([`common/fsm_strategy.py`](file:///c:/Users/sai-s/Documents/GitHub/nifty50_strategies/common/fsm_strategy.py)) provides active, decoupled leg risk management.

#### 1. Machine States
- `DUAL_LONG`: Both CALL and PUT legs are actively open in the market.
- `SOLO_CALL`: PUT leg has been closed (harvested or salvaged); CALL leg continues active or trailing.
- `SOLO_PUT`: CALL leg has been closed (harvested or salvaged); PUT leg continues active or trailing.
- `FLAT`: Both legs closed. Capital is fully protected; cycle stops market participation.

#### 2. Decoupled Leg Exit Rules
1. **House Money Harvest**:
   - In ITM mode (Long Gut): When a winning leg's gain covers the initial total extrinsic time-value risk of the entire strategy (or leg gain $\ge +50\%$), that winning leg is closed to lock in profits. The remaining leg is marked `free_roll_active: true`, riding intrinsic value risk-free.
   - In OTM mode: Triggers when single-leg gain $\ge$ initial total strangle cost.
2. **Dynamic Trailing Stop Ladder**:
   - Armed once a leg is in profit ($\ge +30\%$ gain or exceeding extrinsic risk buffer).
   - Trailing stop buffer tightens dynamically as Days to Expiry (DTE) decreases:
     - **25% buffer**: Tuesday/Wednesday ($>5.0$ DTE).
     - **18% buffer**: Thursday/Friday ($1.5 - 5.0$ DTE).
     - **10% buffer**: Expiry Eve / Monday morning ($<1.5$ DTE).
     - **5% tight trail**: Monday afternoon 14:00+ IST (Theta Cliff safeguard).
   - If the price retraces from peak and breaches the trailing stop, that leg closes (`TRAILING_STOP_CLOSED`).
3. **Losing Leg Salvage Stop**:
   - In ITM mode: Cuts a decaying leg if price drops $\ge 50\%$ from entry and $|\Delta|$ falls below $0.35$ (loss of ITM moneyness advantage).
   - In OTM mode: Cuts decaying leg at $\le -55\%$ when $|\Delta| < 0.10$ and premium $\ge ₹5.0$.

#### 3. Risk Management & Loss Mitigation Clarification
> [!IMPORTANT]
> **FSM is an active risk manager, not a zero-loss guarantee.**
> - The explicit purpose of the Salvage Stop is **loss mitigation**: selling a collapsing leg at $-50\%$ recovers $\sim 50\%$ of the leg's premium rather than letting it decay passively to ₹0 ($-100\%$ total wipeout).
> - In range-bound, sideways markets where neither leg breaks out, theta decay burns extrinsic value on both sides. Legs can trigger Salvage Stops or exit below entry price, resulting in a **controlled net negative P&L**.

### 4.10 Dedicated F&O Trailing Stop-Loss Order Managers (Broker-Segregated Live Execution)

To execute live broker exit orders while maintaining strict separation of concerns, the repository provides two dedicated, isolated trailing stop-loss managers:
- **Tuesday 5-Day Strategy Exit Manager**: [`scripts/Tuesday-Fno-Exit-Orders-V1.py`](file:///c:/Users/sai-s/Documents/GitHub/nifty50_strategies/scripts/Tuesday-Fno-Exit-Orders-V1.py)
- **Thursday 3-Day Strategy Exit Manager**: [`scripts/Thursday-Fno-Exit-Orders-V1.py`](file:///c:/Users/sai-s/Documents/GitHub/nifty50_strategies/scripts/Thursday-Fno-Exit-Orders-V1.py)

#### 1. Core Architecture & Signal Decoupling

The execution engine decouples signal generation from high-frequency order trailing:
1. **Signal Generation (Low Frequency)**: `sentinel-hermes` inference runner and `nifty50_strategies` collectors evaluate market conditions every 30 minutes (or on live ticks). When the Alpha FSM triggers a leg exit (e.g. `CALL_HARVEST`, `PUT_STOP_LOSS`, `SALVAGE_STOP`), [`common/unified_strategy_store.py`](file:///c:/Users/sai-s/Documents/GitHub/nifty50_strategies/common/unified_strategy_store.py) publishes an authorization record to Redis Cloud with a 7-day TTL and trips the fast gate (`ORDERS_LIVE_TUE=1` or `ORDERS_LIVE_THU=1`).
2. **Order Trailing & Management (High Frequency, 1-Min Cron)**: The standalone exit managers run every minute during market hours via cron. They verify gate status in <1ms, scan open broker positions, match against active strategy strikes and expiries, dynamically trail Stop-Loss Market (SL-M) orders as option LTP expands, and modify trigger prices strictly upwards (never loosening risk downward).
3. **Broker Safety**: The exit managers **NEVER place BUY orders**. They operate strictly as long-exit order managers (selling to close existing long contracts). If broker net quantity is zero or negative, no order is placed.

#### 2. Complete Operational Track Isolation

The Tuesday and Thursday strategies operate under complete isolation to ensure zero cross-contamination:

| Dimension | Tuesday 5-Day Strategy Track | Thursday 3-Day Strategy Track |
|---|---|---|
| **Script Path** | `scripts/Tuesday-Fno-Exit-Orders-V1.py` | `scripts/Thursday-Fno-Exit-Orders-V1.py` |
| **Broker Adapter** | `Upstox` (`TUESDAY_BROKER`) | Per `THURSDAY_BROKER` (currently `upstox`) |
| **Order Identification** | Broker order tag `tag="TUE-SL"` | Authoritative Redis `order_id` (`fno:{broker}:trail:thu:*:order_id`) |
| **Execution Lock (Option A)** | `fno:lock:exit_order_manager:tuesday` | `fno:lock:exit_order_manager:thursday` |
| **Redis Gate Key** | `ORDERS_LIVE_TUE` | `ORDERS_LIVE_THU` |
| **Active Cycle Snapshot** | `current_week_buy.json` | `current_thursday_buy.json` |
| **Environment Flag** | `LIVE_EXIT_TRIGGER_TUESDAY=true` | `LIVE_EXIT_TRIGGER_THURSDAY=true` |
| **Configured Lot Size** | `LOTS_TUESDAY=2` (130 qty) | `LOTS_THURSDAY=1` (65 qty) |
| **Authentication** | `UPSTOX_ACCESS_TOKEN` / Redis token | `angelone_jwt_feed` (Redis) / `ANGELONE_JWT_TOKEN` |
| **Order Product Type** | `D` (Delivery / NRML) | `CARRYFORWARD` |
| **Trailing Stop Trait** | Trailing stop buffer adapts across 5 DTE | Starts directly in tighter 18% DTE bracket |

> [!NOTE]
> **Order Identification (AngelOne-specific note) (Redis `order_id` Authority)**:
> AngelOne SmartAPI order placement payloads do not accept or forward custom user tag fields (relevant only when `THURSDAY_BROKER=angelone`), so no `THU-SL` tag is sent to AngelOne. Stop-loss orders placed on AngelOne will **not** display a `THU-SL` tag in AngelOne's web terminal, app, or order book API. Instead, the Thursday manager relies strictly on the broker-assigned `orderid` persisted in Redis (`fno:{broker}:trail:thu:*:order_id`) as the authoritative live identifier for tracking, ratcheting, and orphan management on subsequent 1-minute iterations. (The code retains an auxiliary `tag="THU-SL"` check as a compatibility fallback across all execution modes for offline `--mock` data and synthetic test harnesses, while Redis `order_id` is the live production authority). Any unrecognized open SELL order for the contract is treated as manual and left untouched (`manual_sell_conflict`).

#### 3. Canonical Expiry-Aware Redis Authorization Contract

To prevent key collision across concurrent weekly expiries or rollover weeks, all authorization keys strictly include the normalized contract expiry date ([`common/fno_keys.py`](file:///c:/Users/sai-s/Documents/GitHub/nifty50_strategies/common/fno_keys.py)):

```text
fno:{broker}:enabled:{cycle}:{expiry_iso}:{strike}:{option_type}
```
*Examples*:
- Tuesday (Upstox): `fno:upstox:enabled:tue:2026-11-03:24200:PE`
- Thursday (broker per `THURSDAY_BROKER`, currently Upstox): `fno:upstox:enabled:thu:2026-11-03:24200:PE`

- **Multi-Format Normalization**: `normalize_expiry()` converts ISO (`2026-11-03`), Upstox format (`03NOV26`), Angel One format (`03NOV2026`), compact (`20261103`), and yearless symbols (`4AUG` resolved against the active cycle's year, including calendar-year crossovers).
- **Alpha-Only Gating**: Authorization keys are published **exclusively** when Alpha FSM exit signals trigger (`cat == "alpha_fsm"`). Milestone peak-profit alerts ($\ge 20\%$) do **not** enable live order placement.
- **7-Day TTL (`604800s`)**: Authorizations remain valid through the full lifecycle of the weekly option contract and automatically expire after 7 days, eliminating stale key pollution.
- **Expiry-Filtered Cleanup**: When a leg closes, reconciliation retires only the specific expiry's trailing state keys (`fno:{broker}:trail:{cycle}:{contract}:max`, `:sl`, `:avg`, `:qty`, `:order_id`), ensuring adjacent expiries holding identical strikes are never purged.

#### 4. Cycle-Isolated Distributed Locks (Option A) with Heartbeat Daemon

To eliminate lock contention and guarantee complete account separation between brokers:
- **Tuesday Execution Lock**: `fno:lock:exit_order_manager:tuesday` (Upstox account)
- **Thursday Execution Lock**: `fno:lock:exit_order_manager:thursday` (Thursday broker account)
- **Independent Mutex**: Neither script blocks the other on API latency, order execution, or retries.
- **Fail-Closed Acquisition**: If the cycle lock cannot be acquired within 10 seconds, the manager skips the cycle safely with zero broker API calls.
- **Auto-Renewal Heartbeat Daemon**: A background daemon thread sends heartbeat renewals every `timeout / 3` seconds (20s on a 60s lease).
- **Thread Abort Signal**: If the heartbeat thread loses lock ownership or encounters a fatal Redis error, it flags `abort_event.set()`.
- **Pre-Mutation Guards**: Both `abort_event` and `is_market_hours_ist()` are re-checked **immediately before** every order placement (`place_exit_order_slm`), modification (`modify_exit_order_slm`), and cancellation (`cancel_order`), preventing delayed network responses from placing orders without valid lock ownership.

#### 5. Strict Market Hours & Exchange Holiday Enforcement

The execution managers enforce strict fail-safe market boundary guards:
- **NSE Trading Holidays**: Integrates with [`calendar_utils.check_nse_holiday()`](file:///c:/Users/sai-s/Documents/GitHub/nifty50_strategies/common/calendar_utils.py) via Upstox API. On NSE holidays (e.g., Diwali, Dussehra), the script aborts immediately with zero broker calls.
- **Exact-Second 15:30:00 IST Cutoff**: Market hours are defined strictly as `09:15:00` to `15:29:59` IST. At `15:30:00` or later, the market is treated as closed.
- **Re-Check Before Mutations**: The market hours check is re-evaluated immediately before any broker network call to eliminate race conditions if quote-fetching experiences network latency near the closing bell.

#### 6. Order Execution & Protection Invariants

- **Stop-Loss Market (SL-M)**: Orders are placed with `order_type="SL-M"` to ensure immediate market fill once the trigger price is breached.
- **Asynchronous Cancel Lifecycle Confirmation**: When an orphan order is detected (due to underlying position close), cancellation is requested from the broker API and recorded in the execution summary (`action_taken="cancel_requested"`, `is_terminal=False`). The order ID remains tracked in the Redis trailing state key until subsequent 1-minute order-book queries confirm terminal broker status (`cancelled`, `rejected`, or `filled`), at which point the Redis trailing state key is purged.
- **Exchange Freeze Slicing**: Orders exceeding the exchange freeze limit (1,800 contracts for NIFTY) are automatically sliced into compliant batch sizes.
- **Short-Position Safeguard**: If net broker quantity <= 0, the script refuses to place exit orders, preventing inadvertent naked short positions.

#### 7. Immediate Square-Off Mode (`--exit-immediately`) & Anti-Short Invariants

In addition to standard 20% trailing SL-M orders, both managers support immediate market square-off when `--exit-immediately` or `EXIT_IMMEDIATELY_*=true` is supplied:

- **Bypass Trailing SL Calculations**: When immediate mode is active, the manager bypasses `fetch_ltp` network calls, initial stop math, and ratchet logic, submitting a broker-segregated **MARKET** sell order for only the Alpha-authorized leg.
- **Pre-Existing SL-M Cancellation Verification**:
  - If a managed SL-M order is already open, the manager requests cancellation first via `cancel_order()`.
  - Re-checks the broker order book 0.5s later. Proceeding with a market order requires the order ID to be **explicitly confirmed terminal** (`cancelled`, `canceled`, `rejected`, or `expired`).
  - If the order ID is missing from the follow-up order book (broker latency/omission) or returns an unrecognized status, the manager retains Redis state, reports `status: "cancel_slm_missing"` or `"cancel_slm_unknown_status"`, and defers market order placement until the order ID reappears with confirmed terminal status.
  - Cross-run checks enforce the same verification if a stored SL-M ID exists in Redis but is absent from the current open-order list.
- **Partial-Fill & Position Snapshot Reconciliation**:
  - The manager tracks cumulative fills across all managed market SELL orders for the contract: `total_market_filled = sum(filled)`.
  - It computes the remaining authorized exit target: `remaining_authorized = max(0, leg_target_qty - total_market_filled)`.
  - If `remaining_authorized <= 0` (the entire authorized quantity has filled), it flags `market_order_already_filled`, places **0 orders**, and awaits position settlement.
  - If a prior market order was partially filled (e.g., 40 filled, 25 cancelled out of 65 authorized):
    - When the broker position snapshot is **updated** (shows 25): it submits a retry order for `min(25, 25) = 25`.
    - When the broker position snapshot is **stale** (still shows 65): it submits a retry order for `min(65, 25) = 25`.
    - Both paths guarantee exactly 25 contracts are retried, completely preventing over-selling into an accidental naked short.
- **Single Execution & Idle Zero-Broker-Call Cycles**:
  - Immediate mode state is persisted in Redis (`{base}:mode = "immediate"` and `{base}:market_order_id = <order_id>`).
  - Once all authorized legs for the cycle reach 0 quantity and orders are terminal, `reconcile_cycle_legs()` purges the leg keys and `_check_and_reset_orders_live` resets `ORDERS_LIVE_TUE = 0` / `ORDERS_LIVE_THU = 0`.
  - On all subsequent 1-minute cron iterations, Step 2 reads `ORDERS_LIVE_* == 0` and terminates in **<1ms with ZERO broker API calls**.

---

## 5. Data Collected

For each 30-minute interval, the strategy collects:

- NIFTY50 day open (stored independently from the strike-selection LTP)
- NIFTY50 current LTP
- NIFTY50 previous close (if available)
- PUT strike (selected from Tuesday's first-trigger LTP)
- CALL strike (selected from Tuesday's first-trigger LTP)
- Option LTPs for the selected strikes
- Tuesday buy prices for CALL and PUT
- Combined option gain/loss: `(CALL LTP - CALL buy) + (PUT LTP - PUT buy)`

---

## 6. Strike Selection Rule

### 6.1 Strike grid

- **ITM1 Strike Selection**: Both tracks use the standard **50-point NIFTY strike grid**: CE = nearest strike below spot, PE = nearest strike above spot. No AI / LLM inference is used for strike selection (removed 2026-11-12).
- **Static Benchmark / Fallback Mode**: Uses **100-point strike increments** (`STRIKE_STEP = 100` in `config.py` and `expiry.py`) for the deterministic $\pm 100$ anchor comparison.

### 6.2 Static Algorithm (Benchmark & Fallback)

```python
anchor = floor(first_trigger_ltp / 100) * 100
put_strike  = anchor - 100  # one step below
call_strike = anchor + 100  # one step above
```

### 6.3 Example

First-trigger LTP = 25000:
- Static benchmark: PUT = 24900, CALL = 25100.
- AI selection (e.g. bullish tilt with high put IV skew): PUT = 24850, CALL = 25150.

---

## 7. Collection Frequency

### 7.1 Master Weekly Track (Tuesday to Monday)
- **Start time**: 09:31 AM IST (04:01 UTC) on Tuesday
- **Interval**: Every 30 minutes (:01 and :31 past every hour)
- **Duration**: Tuesday through Monday during market hours (09:31 AM - 15:31 PM IST)

```bash
# Master Weekly Collector (:01 and :31 past every hour from 09:31 to 15:31 IST)
1 4-10 * * 1-5 cd ~/nifty50_strategies && .venv/bin/python strategies/weekly_option_collector.py >> /home/ubuntu/logs/options_strategy_$(date +\%F).log 2>&1
31 4-9 * * 1-5 cd ~/nifty50_strategies && .venv/bin/python strategies/weekly_option_collector.py >> /home/ubuntu/logs/options_strategy_$(date +\%F).log 2>&1
```

(Fires at 04:01, 04:31, 05:01, ..., 09:31, 10:01 UTC = every 30 min from 09:31 to 15:31 IST, followed 3 minutes later by `sentinel-hermes` inference runner.)

### 7.2 Parallel 3-Day Track (Thursday to Monday)
- **Start time**: 09:32 AM IST (04:02 UTC) on Thursday
- **Interval**: Every 30 minutes (:02 and :32 past every hour)
- **Duration**: Thursday, Friday, and Monday during market hours (09:32 AM - 15:32 PM IST)
- **Stagger**: Runs +1 minute after the master weekly collector (:01/:31) to eliminate resource/network contention.

```bash
# Thursday 3-Day Collector (:02 and :32 past every hour from 09:32 to 15:32 IST on Mon, Thu, Fri)
2,32 4-10 * * 1,4,5 cd ~/nifty50_strategies && .venv/bin/python strategies/thursday_option_collector.py >> /home/ubuntu/logs/thursday_strategy_$(date +\%F).log 2>&1
```

**Timestamp format:** All timestamps in SQLite are stored as Unix integers (seconds since epoch, UTC) matching the format used in `market_signal_agent` for cross-project joins and consistent querying. The storage layer (`storage.init_db()`) automatically migrates any legacy TEXT (ISO 8601) timestamps to integers on startup.

---

## 8. Authentication (Angel One SmartAPI)

Follows the same pattern as the existing `news-analyzer-for-market-sentiment` project:

- **Static**: `ANGELONE_API_KEY` from `.env`
- **Dynamic**: JWT from Redis key `angelone_jwt_feed` (populated externally by `generate_trading_keys`)
- Base URL: `https://apiconnect.angelone.in`

---

## 9. Data Model

### 9.1 Collection record (`strategy_hourly_data` table)

| Column                 | Type    | Description                                           |
| ---------------------- | ------- | ----------------------------------------------------- |
| `strategy_name`        | TEXT    | Strategy identifier                                   |
| `collection_timestamp` | INTEGER | Unix timestamp (seconds since epoch, UTC)             |
| `expiry_date`          | TEXT    | Expiry in `YYYYMMDD`                                  |
| `nifty_open`           | REAL    | NIFTY50 day open                                      |
| `nifty_ltp`            | REAL    | NIFTY50 current LTP                                   |
| `nifty_previous_close` | REAL    | NIFTY50 previous close                                |
| `put_strike`           | INTEGER | PUT strike price                                      |
| `put_ltp`              | REAL    | PUT option LTP                                        |
| `call_strike`          | INTEGER | CALL strike price                                     |
| `call_ltp`             | REAL    | CALL option LTP                                       |
| `call_buy_price`       | REAL    | Tuesday CALL buy price (carried through week)         |
| `put_buy_price`        | REAL    | Tuesday PUT buy price (carried through week)          |
| `gainloss`             | REAL    | Combined benchmark P&L: `(CALL - buy) + (PUT - buy)`  |
| `fsm_state`            | TEXT    | FSM state: `ACTIVE`, `CALL_HARVESTED`, `CLOSED`, etc.  |
| `fsm_call_status`      | TEXT    | CALL leg state: `ACTIVE`, `HARVESTED`, `STOPPED`      |
| `fsm_put_status`       | TEXT    | PUT leg state: `ACTIVE`, `HARVESTED`, `STOPPED`       |
| `fsm_call_exit_price`  | REAL    | Locked exit LTP for CALL leg (NULL if active)         |
| `fsm_put_exit_price`   | REAL    | Locked exit LTP for PUT leg (NULL if active)          |
| `fsm_realized_pnl`     | REAL    | Realized profit points locked from closed legs        |
| `fsm_unrealized_pnl`   | REAL    | Floating mark-to-market profit points on active legs  |
| `fsm_total_gainloss`   | REAL    | Net strategy P&L points: realized + unrealized        |
| `source`               | TEXT    | Always `"angelone"`                                   |
| `cycle_id`             | TEXT    | Unique cycle identifier                               |

### 9.2 Buy snapshot table (`strategy_buy_snapshots`)

| Column                      | Type    | Description                                       |
| --------------------------- | ------- | ------------------------------------------------- |
| `strategy_name`             | TEXT    | Strategy identifier                               |
| `cycle_id`                  | TEXT    | Unique cycle identifier                           |
| `week_start_date`           | TEXT    | Tuesday date in `YYYYMMDD`                        |
| `expiry_date`               | TEXT    | Expiry date in `YYYYMMDD`                         |
| `call_strike`               | INTEGER | CALL strike                                       |
| `put_strike`                | INTEGER | PUT strike                                        |
| `call_buy_price`            | REAL    | CALL buy price at capture                         |
| `put_buy_price`             | REAL    | PUT buy price at capture                          |
| `captured_at`               | INTEGER | Unix timestamp (seconds since epoch, UTC)         |
| `composite_direction_score` | REAL    | Directional score from technical/macro indicators |
| `directional_bias`          | TEXT    | Directional classification: BULLISH, BEARISH, etc.|
| `target_call_delta`         | REAL    | Target Call Delta calibrated at entry (~0.35)     |
| `target_put_delta`          | REAL    | Target Put Delta calibrated at entry (~-0.35)    |

### 9.3 Monday Gamma Sniper trades (`gamma_sniper_trades` table)

| Column               | Type    | Description                                             |
| -------------------- | ------- | ------------------------------------------------------- |
| `id`                 | INTEGER | Primary key                                             |
| `trade_timestamp`    | INTEGER | Entry Unix timestamp (seconds since epoch, UTC)         |
| `expiry_date`        | TEXT    | Expiry date in `YYYYMMDD`                               |
| `nifty_spot`         | REAL    | NIFTY spot LTP at execution                             |
| `option_type`        | TEXT    | `CE` or `PE`                                            |
| `strike`             | INTEGER | Scalp strike price                                      |
| `entry_price`        | REAL    | Entry option premium LTP                                |
| `exit_price`         | REAL    | Exit option premium LTP (NULL if open)                  |
| `exit_timestamp`     | INTEGER | Exit Unix timestamp (NULL if open)                      |
| `pnl_points`         | REAL    | P&L points per share: `exit_price - entry_price`        |
| `pnl_pct`            | REAL    | P&L percentage gain/loss                                |
| `pnl_inr`            | REAL    | Net INR gain/loss: `pnl_points * lot_size`              |
| `exit_reason`        | TEXT    | Reason: `TARGET_HIT (+75%)`, `STOP_LOSS_HIT (-35%)`, etc|
| `allocated_risk_inr` | REAL    | House money allocated for trade risk                    |
| `status`             | TEXT    | Trade status: `OPEN` or `CLOSED`                        |

### 9.4 Smart Gate deferred counterfactuals (`gate_deferred_shadows` table)

| Column                      | Type    | Description                                             |
| --------------------------- | ------- | ------------------------------------------------------- |
| `id`                        | INTEGER | Primary key                                             |
| `collection_timestamp`      | INTEGER | Trigger Unix timestamp (seconds since epoch, UTC)       |
| `expiry_date`               | TEXT    | Expiry date in `YYYYMMDD`                               |
| `nifty_ltp`                 | REAL    | NIFTY spot LTP at evaluation                            |
| `hypothetical_call_strike`  | INTEGER | ITM1 CALL strike (one step below spot) had entry proceeded |
| `hypothetical_put_strike`   | INTEGER | ITM1 PUT strike (one step above spot) had entry proceeded  |
| `call_ltp`                  | REAL    | Live market CALL LTP at evaluation                      |
| `put_ltp`                   | REAL    | Live market PUT LTP at evaluation                       |
| `gate_score`                | REAL    | Smart Gate composite evaluation score                   |
| `gate_reason`               | TEXT    | Deferral rationale (e.g. high ATR expansion)            |
| `composite_direction_score` | REAL    | Directional score                                       |
| `directional_bias`          | TEXT    | Bias classification                                     |
| `target_call_delta`         | REAL    | Target Call Delta                                       |
| `target_put_delta`          | REAL    | Target Put Delta                                        |


---

## 10. Storage Plan

### 10.1 SQLite databases

- **Master Weekly Cycle (Tuesday Start)**:
  - Path: `/home/ubuntu/sqlite/strategies/nifty50_weekly_data_{YYYYMMDD}_{expiry}.db`
  - Example: `nifty50_weekly_data_20260901_20260908.db`
- **Parallel 3-Day Cycle (Thursday Start)**:
  - Path: `/home/ubuntu/sqlite/strategies/nifty50_thursday_data_{YYYYMMDD}_{expiry}.db`
  - Example: `nifty50_thursday_data_20260903_20260908.db`

### 10.2 JSON snapshots

- **Master Weekly Cycle**:
  - Active: `/home/ubuntu/sqlite/strategies/current_week_buy.json`
  - Archived: `/home/ubuntu/sqlite/strategies/current_week_buy_{YYYYMMDD}.json` (one per past week)
- **Parallel 3-Day Thursday Cycle**:
  - Active: `/home/ubuntu/sqlite/strategies/current_thursday_buy.json`
  - Archived: `/home/ubuntu/sqlite/strategies/current_thursday_buy_{YYYYMMDD}.json` (one per past week)

The active snapshot persists the current cycle's entry buy prices, FSM state (`alpha_fsm`), and the peak profit high-water mark state (`peak_profit`):
```json
"peak_profit": {
  "peak_pnl_pts": 45.2,
  "peak_pnl_pct": 28.5,
  "peak_pnl_inr": 2938.0,
  "peak_timestamp": 1788256800,
  "last_notified_pts": 45.2,
  "last_notified_pct": 28.5,
  "last_notified_timestamp": 1788256800,
  "alerts_sent_today": 1,
  "last_alert_date": "2026-09-22"
}
```

### 10.3 Storage rules

- One row per collection interval
- One database file per strategy cycle
- Complete physical isolation between Tuesday master and Thursday 3-day databases
- SQLite is the authoritative store; the JSON snapshot is a convenience file for the active cycle
- Zero SQLite schema modifications for peak monitoring: high-water marks persist in-place inside `current_week_buy.json` (weekly) or `current_thursday_buy.json` (thursday)

---

## 11. Implementation Status

### Phase 1: Common foundation (COMPLETE)

- [x] Shared SmartAPI wrapper (`common/angelone_client.py`)
- [x] Expiry resolution helper (`common/expiry.py`)
- [x] SQLite storage handler (`common/storage.py`)
- [x] JSON snapshot handler (`common/storage.py`)
- [x] Central configuration (`config.py`)

### Phase 2: Strategy collector (COMPLETE)

- [x] Weekly cycle logic
- [x] Strike selection logic (100-point grid)
- [x] 30-minute interval collection
- [x] Tuesday buy price capture
- [x] SQLite + JSON persistence
- [x] Automated snapshot archival on Tuesday rollover
- [x] Scenario 1 support (auto-create snapshot mid-Tuesday)
- [x] Scenario 2 support (respect manually-created snapshot)

### Phase 3: Validation and monitoring (COMPLETE)

- [x] Verify collection runs on Tuesday
- [x] Verify correct expiry selected
- [x] Verify PUT/CALL strikes logged correctly
- [x] Verify hourly data from 9:30 AM onward
- [x] Verify JSON snapshot stability through the week

### Phase 4: Timestamp alignment (COMPLETE)

- [x] Migrated `collection_timestamp` from ISO 8601 TEXT to Unix INTEGER
- [x] Migrated `captured_at` from ISO 8601 TEXT to Unix INTEGER
- [x] Automatic migration in `storage.init_db()` for existing databases
- [x] Aligned with `market_signal_agent` (`ts` column) and `nifty_signal_features` (`ts` column)
- [x] `send_daily_report.py` (in `market_signal_agent`) queries using integer range comparison
- [x] `send_weekly_report.py` handles both integer and legacy TEXT timestamps via `_parse_timestamp()`


### Phase 5: Dynamic AI Strike Selection, Parallel 3-Day Track & Real-Time Alerts (COMPLETE)

- [x] ~~Dynamic AI Strike Selection via OpenRouter LLMs~~ (removed 2026-11-12; replaced by fixed ITM1 selection)
- [x] Asymmetric technical fallback rule and retrospective benchmark comparison (`scripts/compare_ai_vs_static_benchmark.py`)
- [x] Parallel 3-Day Thursday Strategy Track (`strategies/thursday_option_collector.py`)
- [x] Smart Entry Gate with counterfactual shadow logging (`common/entry_gate.py`)
- [x] Decoupled Finite State Machine risk engine (`common/fsm_strategy.py`)
- [x] Standalone 15-minute Peak Profit Monitor (`strategies/peak_profit_monitor.py`) with anti-spam deduplication
- [x] Monday Gamma Sniper scalper (`strategies/monday_gamma_sniper.py`)
- [x] MongoDB Atlas strategy synchronization (`scripts/sync_to_mongodb.py`)

### Phase 6: Dedicated Upstox Live F&O Trailing Stop-Loss Order Managers (COMPLETE)

- [x] Expiry-aware canonical Redis authorization keys (`common/fno_keys.py`)
- [x] Decoupled Alpha-only exit authorization publisher (`common/unified_strategy_store.py`)
- [x] Dedicated Tuesday 5-Day Exit Manager (`scripts/Tuesday-Fno-Exit-Orders-V1.py`, `tag="TUE-SL"`)
- [x] Dedicated Thursday 3-Day Exit Manager (`scripts/Thursday-Fno-Exit-Orders-V1.py`, broker per `THURSDAY_BROKER` + Redis `order_id` tracking)
- [x] Distributed cross-process mutex with auto-renewing heartbeat daemon (`fno_execution_lock()`)
- [x] Strict 15:30:00 IST cutoff and NSE exchange holiday gating
- [x] Pre-broker-mutation atomic lock and market-hours rechecks
- [x] Order slicing, cross-cycle quantity reservation, and asynchronous cancel lifecycle confirmation
- [x] Full unit test coverage: Dedicated exit manager test suites passing

### Phase 7: Automated Paired MARKET BUY Strategy Entry (COMPLETE)

- [x] Dedicated collector paired MARKET BUY entry (`weekly_option_collector.py` & `thursday_option_collector.py`)
- [x] Funds preflight margin verification scaling with lot size (`LOTS_TUESDAY` / `LOTS_THURSDAY` x `NIFTY_LOT_SIZE`)
- [x] Back-to-back MARKET submission and atomic cancel-and-SELL rollback
- [x] Zero-exposure flatness verification upon entry failure
- [x] Collector idempotency guards in snapshot stores with zero Redis dependency

### Phase 8: Intra-Day Duplicate BUY Elimination, Daily Buy Triggers & Broker Manual-Exit Sync (COMPLETE)

- [x] Day-specific live buy trigger flags (`LIVE_BUY_TRIGGER_TUESDAY`, `LIVE_BUY_TRIGGER_THURSDAY`)
- [x] Ground-truth BUY idempotency guard (`check_duplicate_entry_guard`) verifying SQLite `strategy_buy_snapshots`, broker order book (`TUE-BUY` / `THU-BUY`), and broker net positions
- [x] Completely eliminated auto-disarm loop and deprecated `scripts/reset_daily_buy_triggers.py` cron in favor of static ground-truth checks
- [x] Strict entry gate separation (entry requires `LIVE_BUY_TRIGGER_*`; `ORDERS_LIVE_*` is exit-only)
- [x] Always-on broker position auto-reconciliation (`auto_record_manual_exit.py`)
- [x] Alpha FSM manual close state (`MANUAL_CLOSED`) with full terminal cycle close & exit gate disarm
- [x] CLI manual exit recording (`scripts/mark_manual_exit.py`)
- [x] Full test suite: 540+ automated pytest unit tests across 33 test suites passing 100%
---

## 12. Setup & Running

### Prerequisites

- Python 3.9+
- Redis Cloud with `angelone_jwt_feed` key populated
- Angel One trading account with API access

### Installation

```bash
pip install -r requirements.txt
cp .env.example .env
# Edit .env with real ANGELONE_API_KEY, REDIS_HOST, REDIS_PASSWORD
```

### Running

#### 1. Master Weekly Option Collector (`strategies/weekly_option_collector.py`)

```bash
# Manual single collection
python strategies/weekly_option_collector.py

# Dry run (no API calls)
python strategies/weekly_option_collector.py --dry-run

# Force run outside market hours
python strategies/weekly_option_collector.py --force

# Force static +/-100 benchmark strikes (no effect on strike selection since 2026-11-12; ITM1 always applies)
python strategies/weekly_option_collector.py --force-static

# Force immediate strangle entry (bypasses Smart Entry Gate deferral)
python strategies/weekly_option_collector.py --force-entry
```

#### 2. Parallel 3-Day Thursday Option Collector (`strategies/thursday_option_collector.py`)

```bash
# Manual single collection (Thursday to Monday cycle)
python strategies/thursday_option_collector.py

# Dry run (simulates collection with mock quotes)
python strategies/thursday_option_collector.py --dry-run

# Force run outside Thursday-Monday market hours
python strategies/thursday_option_collector.py --force

# Force static +/-100 benchmark strikes
python strategies/thursday_option_collector.py --force-static

# Force immediate strangle entry (bypasses Smart Entry Gate deferral)
python strategies/thursday_option_collector.py --force-entry
```

#### 3. Monday Gamma Sniper (`strategies/monday_gamma_sniper.py`)

```bash
# Check status and eligibility without trading
python strategies/monday_gamma_sniper.py --check

# Dry-run evaluation (simulated prices)
python strategies/monday_gamma_sniper.py --dry-run

# Force execution (bypasses time window and zero-house-money guard)
python strategies/monday_gamma_sniper.py --force
```

#### 4. Master Weekly Close Orchestrator (`scripts/run_weekly_close.py`)

```bash
# Execute weekly close orchestrator (closes active cycle upfront, then steps 1-4)
python scripts/run_weekly_close.py

# Dry-run orchestrator (validates steps without closing cycle or modifying DBs)
python scripts/run_weekly_close.py --dry-run

# Force close outside scheduled closing window
python scripts/run_weekly_close.py --force

# Target specific cycle by start date
python scripts/run_weekly_close.py --date 20260908
```

> [!NOTE]
> `run_weekly_close.py` steps 3 & 4 invoke `sentinel-hermes/run_weekly_merge.sh` and `sentinel-hermes/skill_generator.py`. This requires `sentinel-hermes` to exist as a sibling checkout at `~/sentinel-hermes` or the `SENTINEL_HERMES_DIR` environment variable to be configured.

#### 5. Thursday Strategy Close Orchestrator (`scripts/run_thursday_close.py`)

```bash
# Execute Thursday close orchestrator (closes snapshot, sends email, syncs to MongoDB Atlas)
python scripts/run_thursday_close.py

# Dry-run orchestrator (validates steps without closing cycle or sending email)
python scripts/run_thursday_close.py --dry-run

# Force close outside Monday 15:30-16:30 IST window
python scripts/run_thursday_close.py --force

# Tuesday morning deferred holiday check (runs Tuesday 09:08 IST if Monday was holiday)
python scripts/run_thursday_close.py --morning-holiday-check
```

#### 6. Tuesday F&O Exit Order Manager (`scripts/Tuesday-Fno-Exit-Orders-V1.py`)

Manages live Upstox Stop-Loss Market (SL-M) trailing exit orders for active Tuesday 5-day cycle legs once authorized by Alpha FSM exits:

```bash
# Dry-run check (inspects positions and Redis authorization without calling broker order endpoints)
python scripts/Tuesday-Fno-Exit-Orders-V1.py --dry-run

# Mock mode (simulates Upstox positions, orders, and quotes offline without broker credentials)
python scripts/Tuesday-Fno-Exit-Orders-V1.py --mock

# Live execution mode (requires UPSTOX_ACCESS_TOKEN and LIVE_EXIT_TRIGGER_TUESDAY=true)
python scripts/Tuesday-Fno-Exit-Orders-V1.py --execute

# Immediate square-off mode (submits MARKET sell order; cancels open SL-M first; persists in Redis)
python scripts/Tuesday-Fno-Exit-Orders-V1.py --execute --exit-immediately

# Override configured lot allocation (default: 2 lots = 130 qty)
python scripts/Tuesday-Fno-Exit-Orders-V1.py --execute --lots 2

# Force execution outside market hours / holidays (testing/verification only)
python scripts/Tuesday-Fno-Exit-Orders-V1.py --mock --force
```

#### 7. Thursday F&O Exit Order Manager (`scripts/Thursday-Fno-Exit-Orders-V1.py`)

Manages live Stop-Loss Market (SL-M) trailing exit orders on the Thursday broker (currently Upstox) for active Thursday 3-day cycle legs once authorized by Alpha FSM exits:

```bash
# Dry-run check (inspects Thursday positions and Redis authorization)
python scripts/Thursday-Fno-Exit-Orders-V1.py --dry-run

# Mock mode (simulates Thursday-broker positions, orders, and quotes offline)
python scripts/Thursday-Fno-Exit-Orders-V1.py --mock

# Live execution mode (requires the Thursday broker's credentials and LIVE_EXIT_TRIGGER_THURSDAY=true)
python scripts/Thursday-Fno-Exit-Orders-V1.py --execute

# Immediate square-off mode (submits MARKET sell order; cancels open SL-M first; persists in Redis)
python scripts/Thursday-Fno-Exit-Orders-V1.py --execute --exit-immediately

# Override configured lot allocation (default: 1 lot = 65 qty)
python scripts/Thursday-Fno-Exit-Orders-V1.py --execute --lots 1

# Force execution outside market hours / holidays (testing/verification only)
python scripts/Thursday-Fno-Exit-Orders-V1.py --mock --force
```

#### 8. Cycle P&L Monitor & Profit-Target Exit (`scripts/cycle_pl_monitor.py`)

One cycle at a time (`--tuesday` or `--thursday`). Read-only by default; only writes or places orders when invoked with `--profit-exit --execute`. All logs emit timestamped stderr records under logger `nifty50_strategies`.

**Read-only usage (default)**
```bash
.venv/bin/python scripts/cycle_pl_monitor.py --thursday              # JSON P&L for the latest FILLED cycle
.venv/bin/python scripts/cycle_pl_monitor.py --thursday --table      # human-readable table
.venv/bin/python scripts/cycle_pl_monitor.py --thursday --watch 60   # repeat every 60 s
```
- BUY legs (order IDs, strikes, buy prices, expiry, broker) come from the local DB (`strategy_buy_snapshots`).
- Open/sold status, quantities, sold prices and LTP come from the broker (positions, order book, quote API across Upstox, Angel One, or Kotak Neo).
- Legs sold on an earlier day use the local DB / active snapshot FSM exit price. If that is also missing, the script exits with code 2 (insufficient data).
- Exit codes: 0 ok, 1 error, 2 insufficient data, 3 a square-off leg was not confirmed filled or was aborted (review needed).

**Profit-exit mode (`--profit-exit`)**
1. **Holiday stop:** if Redis `is_market_holiday` is `yes`, it returns `skipped_market_holiday` before any broker call.
2. **Threshold rules (Redis-configurable via `config.py::REDIS_CONFIG_KEYS`):**
   - **Opening volatility window (`09:15`–`OPENING_WINDOW_END_IST`, default `09:35 IST`):**
     - **Both legs active:** combined cycle P&L must be **strictly greater than** `OPENING_DUAL_LEG_MIN_PCT` (default `30.0%`).
     - **One leg active:** active open leg's own P&L `(ltp - buy_price) / buy_price * 100` must be **>= `OPENING_SINGLE_LEG_MIN_PCT`** (default `50.0%`).
   - **Regular hours (`09:36+ IST`, or `--threshold` CLI override):** combined cycle P&L `>= PROFIT_TARGET_EXIT_PCT` (default `20.0%`).
   - During the opening window, `Tuesday-Fno-Exit-Orders-V1.py`, `Thursday-Fno-Exit-Orders-V1.py`, and `common/profit_monitor.py` (`defer_opening_window=True`) defer execution so `cycle_pl_monitor.py` owns `09:15–09:35 IST` alone without cross-script races.
3. **Broker lock & order cancellation (only when threshold is met and `--execute` is set):** acquires distributed `broker_execution_lock(broker_name)`, cancels every open order on this cycle's legs, and confirms cancellation through the order book. If one fails to cancel or fills in the meantime, it aborts without sending a SELL.
4. **Sequential sell:** the higher-P&L leg is sold first at MARKET (`tag="PT20-SQ"`). Position qty is re-read immediately before each sell, and the second leg is only submitted after the first is confirmed filled.
5. **Record:** each fill is recorded via `auto_record_manual_exit(..., status_override="PROFIT_TARGET_CLOSED")`, closing the FSM leg and clearing its Redis exit state (`exit_reason_override="OPENING_VOLATILITY_PROFIT_SQUAREOFF"` in the opening window, `"PROFIT_TARGET_20PCT_SQUAREOFF"` during regular hours).
6. **Market hours:** `--execute` is refused outside 09:15–15:30 IST on weekdays.

**Relationship to `common/profit_monitor.py`.** `common/profit_monitor.py` defers `on_new_peak` during the opening window (`defer_opening_window=True`) and resumes authorizing 20% `EXIT_BOTH` signals from `09:36 IST` onward. Outside the opening window, both paths protect against double exits via `broker_execution_lock` and live broker position re-checks.

**Cron (VM is UTC; `flock` prevents overlapping 1-minute ticks):**
```cron
# Opening volatility window (09:15–09:35 IST = 03:45–04:05 UTC): 1-minute cadence
45-59 3 * * 1-5   cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/cycle_pl_tuesday.lock .venv/bin/python scripts/cycle_pl_monitor.py --tuesday --profit-exit --execute >> /home/ubuntu/logs/cycle_pl_tuesday_$(date +\%F).log 2>&1
0-5 4 * * 1-5     cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/cycle_pl_tuesday.lock .venv/bin/python scripts/cycle_pl_monitor.py --tuesday --profit-exit --execute >> /home/ubuntu/logs/cycle_pl_tuesday_$(date +\%F).log 2>&1
45-59 3 * * 1,4,5 cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/cycle_pl_thursday.lock .venv/bin/python scripts/cycle_pl_monitor.py --thursday --profit-exit --execute >> /home/ubuntu/logs/cycle_pl_thursday_$(date +\%F).log 2>&1
0-5 4 * * 1,4,5   cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/cycle_pl_thursday.lock .venv/bin/python scripts/cycle_pl_monitor.py --thursday --profit-exit --execute >> /home/ubuntu/logs/cycle_pl_thursday_$(date +\%F).log 2>&1

# Regular hours (09:39–15:29 IST = 04:09–09:59 UTC): 4-minute cadence (>= 20% combined P&L)
9-59/4 4 * * 1-5   cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/cycle_pl_tuesday.lock .venv/bin/python scripts/cycle_pl_monitor.py --tuesday --profit-exit --execute >> /home/ubuntu/logs/cycle_pl_tuesday_$(date +\%F).log 2>&1
3-59/4 5-9 * * 1-5 cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/cycle_pl_tuesday.lock .venv/bin/python scripts/cycle_pl_monitor.py --tuesday --profit-exit --execute >> /home/ubuntu/logs/cycle_pl_tuesday_$(date +\%F).log 2>&1
9-59/4 4 * * 1,4,5   cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/cycle_pl_thursday.lock .venv/bin/python scripts/cycle_pl_monitor.py --thursday --profit-exit --execute >> /home/ubuntu/logs/cycle_pl_thursday_$(date +\%F).log 2>&1
3-59/4 5-9 * * 1,4,5 cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/cycle_pl_thursday.lock .venv/bin/python scripts/cycle_pl_monitor.py --thursday --profit-exit --execute >> /home/ubuntu/logs/cycle_pl_thursday_$(date +\%F).log 2>&1
```

**Status and limits**
- Covered by mocked-broker unit tests in `tests/test_cycle_pl_monitor.py` and boundary tests in `tests/test_calendar_utils.py`.
- The holiday check applies only to `--profit-exit`. The read-only modes do not read the flag.
- The cancel step covers any open order on the cycle's legs, including a manual pending SELL, not only exit-manager SL-M orders.
- The market-hours guard checks weekdays and clock time; Redis `is_market_holiday=yes` and `check_nse_holiday` govern exchange holidays.

### Runtime Configuration (Controlled Exclusively via Redis Cloud)

All runtime execution gates, sizing, and order mode switches are controlled **exclusively via Redis Cloud** as the single source of truth. The `.env` file is strictly reserved for static infrastructure credentials (API keys, Redis/MongoDB connection strings, Discord webhooks) and contains zero dynamic execution switches.

| Redis Key | Used by | Description | Default |
|---|---|---|---|
| `LIVE_BUY_TRIGGER_TUESDAY` | Tuesday Collector | Live paired MARKET BUY entry for Tuesday master cycle (`true`) vs paper simulation (`false`). Auto-disarmed to `false` upon fill. | `false` |
| `LIVE_BUY_TRIGGER_THURSDAY` | Thursday Collector | Live paired MARKET BUY entry for Thursday 3-day cycle (`true`) vs paper simulation (`false`). Auto-disarmed to `false` upon fill. | `false` |
| `LIVE_EXIT_TRIGGER_TUESDAY` / `LIVE_EXIT_TRIGGER_THURSDAY` | Exit managers | Live exit order placement on broker (`true`) vs forced dry-run / manual mode (`false`) | `false` |
| `EXIT_IMMEDIATELY_TUESDAY` / `EXIT_IMMEDIATELY_THURSDAY` | Exit managers | Instant MARKET square-off mode (`true`) vs trailing SL-M orders (`false`); CLI `--exit-immediately` also forces immediate mode | `false` |
| `ORDERS_LIVE_TUE` / `ORDERS_LIVE_THU` | Exit managers | Fast 1-millisecond Redis gate: `1` (or `true`) allows exit loop to inspect positions; `0` sleeps in 1ms | `0` (tripped to `1` on entry) |
| `TUESDAY_BROKER` / `THURSDAY_BROKER` | Collectors & Exit managers | Broker routing per cycle (`upstox`, `angelone`, or `kotak`) | `upstox` |
| `LOTS_TUESDAY` / `LOTS_THURSDAY` | Collectors | Sizing for fresh cycle entries (number of lots) | Tue `2`, Thu `1` |
| `NIFTY_LOT_SIZE` | All scripts | Lot size multiplier | `65` |
| `PROFIT_TARGET_EXIT_PCT` | `profit_monitor.py` & `cycle_pl_monitor.py` | Regular-hours combined strangle profit target `%` (`09:36+ IST`) | `20.0` |
| `OPENING_DUAL_LEG_MIN_PCT` | `cycle_pl_monitor.py` | Opening-window (`09:15–09:35 IST` default) strict `>` combined `%` target when 2 legs are active | `30.0` |
| `OPENING_SINGLE_LEG_MIN_PCT` | `cycle_pl_monitor.py` | Opening-window (`09:15–09:35 IST` default) `>=` active-leg `%` target when 1 leg is active | `50.0` |
| `OPENING_WINDOW_END_IST` | `calendar_utils.py` & `cycle_pl_monitor.py` | Inclusive IST end minute (`HH:MM`) for opening volatility rules & exit-manager deferral | `09:35` |
| `KOTAK_STOP_LIMIT_BUFFER_PCT` | `kotak_neo_adapter.py` | Buffer `%` below trigger (`limit = trigger * (1 - pct/100)`) when placing/modifying Kotak `SL` option stops | `2.0` |

#### Operational Quick Reference (redis-cli):

```bash
# --- 1. Tuesday Master Track Controls ---
redis-cli SET LIVE_BUY_TRIGGER_TUESDAY true      # Arm Tuesday paired BUY entry (stays statically true; 1-min delta check 09:30-10:45 IST)
redis-cli SET LIVE_EXIT_TRIGGER_TUESDAY true     # Enable live automated EXIT manager
redis-cli SET ORDERS_LIVE_TUE 1                  # Exit gate (set automatically on FSM/20% exit trigger)

# --- 2. Thursday 3-Day Track Controls ---
redis-cli SET LIVE_BUY_TRIGGER_THURSDAY true     # Arm Thursday paired BUY entry (stays statically true; 1-min delta check 09:30-10:45 IST)
redis-cli SET LIVE_EXIT_TRIGGER_THURSDAY true    # Enable live automated Thursday EXIT manager
redis-cli SET ORDERS_LIVE_THU 1                  # Exit gate (set automatically on FSM/20% exit trigger)

# --- 3. Inspect Runtime Status Across Cycles ---
redis-cli MGET LIVE_BUY_TRIGGER_TUESDAY LIVE_BUY_TRIGGER_THURSDAY LIVE_EXIT_TRIGGER_TUESDAY LIVE_EXIT_TRIGGER_THURSDAY ORDERS_LIVE_TUE ORDERS_LIVE_THU
```

- **Clean Decoupling**: Deleting these dynamic execution keys from `.env` guarantees that runtime behavior is managed dynamically from Redis without modifying files on disk or restarting cron jobs.
- **Sizing Rule**: Sizing changes (`LOTS_*`) apply to **new cycle entries only**: an open cycle always exits the quantity it actually bought (`entry_qty` recorded at entry).
- **Gate Auto-Reset**: When all open legs of a cycle exit and reach 0 quantity in the broker, the exit manager automatically resets `ORDERS_LIVE_TUE = 0` / `ORDERS_LIVE_THU = 0`.

### Production Crontab Entries

All production crontab schedules execute in **UTC** on AWS EC2:

```cron
# ============================================================================
# PROJECT D: Nifty50 Strategy runner
# ============================================================================
# Tuesday 5-Day 1-Min Delta-Neutral BUY Scanner (09:30-10:46 IST on Tue & holiday-shifted Wed)
* 4 * * 2,3 cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/tue_delta_buy.lock .venv/bin/python strategies/weekly_option_collector.py --delta-entry >> /home/ubuntu/logs/nifty50_strategies_tue_delta_buy_$(date +\%F).log 2>&1
0-16 5 * * 2,3 cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/tue_delta_buy.lock .venv/bin/python strategies/weekly_option_collector.py --delta-entry >> /home/ubuntu/logs/nifty50_strategies_tue_delta_buy_$(date +\%F).log 2>&1

# Runs every 30 mins during market hours at :01 and :31 (monitor-only under DELTA_NEUTRAL_ENTRY_ENABLED=true)
1 4-10 * * 1-5 cd ~/nifty50_strategies && .venv/bin/python strategies/weekly_option_collector.py >> /home/ubuntu/logs/nifty50_strategies_options_strategy_$(date +\%F).log 2>&1
31 4-9 * * 1-5 cd ~/nifty50_strategies && .venv/bin/python strategies/weekly_option_collector.py >> /home/ubuntu/logs/nifty50_strategies_options_strategy_$(date +\%F).log 2>&1

# Post-Market Strategy Weekly Close (Runs Mondays at 10:07 UTC = 15:37 IST; skips if already closed in morning)
7 10 * * 1 cd ~/nifty50_strategies && .venv/bin/python scripts/run_weekly_close.py >> /home/ubuntu/logs/nifty50_strategies_weekly_close_$(date +\%F).log 2>&1

# Tuesday Deferred Close (Fallback for Monday exchange holidays; runs at 03:37 UTC = 09:07 IST)
37 3 * * 2 cd ~/nifty50_strategies && .venv/bin/python scripts/run_weekly_close.py >> /home/ubuntu/logs/nifty50_strategies_weekly_close_$(date +\%F).log 2>&1

# Monday Afternoon Gamma Sniper (Expiry Afternoon Scalp: runs every 10 min, 12:30–15:20 IST = 07:00–09:50 UTC)
*/10 7-9 * * 1 cd ~/nifty50_strategies && .venv/bin/python strategies/monday_gamma_sniper.py >> /home/ubuntu/logs/nifty50_strategies_gamma_sniper_$(date +\%F).log 2>&1

# Standalone Peak-Profit Monitor (Runs at :16 and :46 for 15-min cadence)
# 09:16 to 15:16 IST = 03:46 to 09:46 UTC
46 3 * * 1-5 cd ~/nifty50_strategies && .venv/bin/python strategies/peak_profit_monitor.py >> /home/ubuntu/logs/nifty50_strategies_peak_monitor_$(date +\%F).log 2>&1
16,46 4-9 * * 1-5 cd ~/nifty50_strategies && .venv/bin/python strategies/peak_profit_monitor.py >> /home/ubuntu/logs/nifty50_strategies_peak_monitor_$(date +\%F).log 2>&1



# ==============================================================================
# 3-DAY THURSDAY PARALLEL STRATEGY (Thursday -> Monday Expiry)
# ==============================================================================
# Thursday 3-Day 1-Min Delta-Neutral BUY Scanner (09:30-10:46 IST on Thu & holiday-shifted Fri)
* 4 * * 4,5 cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/thu_delta_buy.lock .venv/bin/python strategies/thursday_option_collector.py --delta-entry >> /home/ubuntu/logs/nifty50_strategies_thu_delta_buy_$(date +\%F).log 2>&1
0-16 5 * * 4,5 cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/thu_delta_buy.lock .venv/bin/python strategies/thursday_option_collector.py --delta-entry >> /home/ubuntu/logs/nifty50_strategies_thu_delta_buy_$(date +\%F).log 2>&1

# 1. Thu, Fri, Mon 09:32-15:32 IST (04:02-10:02 UTC) - 30-min Collector (:02 & :32 IST, monitor-only)
2 4-10 * * 1,4,5 cd /home/ubuntu/nifty50_strategies && .venv/bin/python strategies/thursday_option_collector.py >> /home/ubuntu/logs/nifty50_strategies_thursday_collector_$(date +\%F).log 2>&1
32 4-9 * * 1,4,5 cd /home/ubuntu/nifty50_strategies && .venv/bin/python strategies/thursday_option_collector.py >> /home/ubuntu/logs/nifty50_strategies_thursday_collector_$(date +\%F).log 2>&1

# 2. Thu, Fri, Mon 09:47-15:17 IST (04:17-09:47 UTC) - 15-min Peak Monitor (:17 & :47 IST)
17,47 4-9 * * 1,4,5 cd /home/ubuntu/nifty50_strategies && .venv/bin/python strategies/peak_profit_monitor.py --track thursday >> /home/ubuntu/logs/nifty50_strategies_thursday_peak_monitor_$(date +\%F).log 2>&1

# 4. Monday 15:38 IST (10:08 UTC) - Thursday Strategy Close & MongoDB Atlas Sync
8 10 * * 1 cd /home/ubuntu/nifty50_strategies && .venv/bin/python scripts/run_thursday_close.py >> /home/ubuntu/logs/nifty50_strategies_thursday_close_$(date +\%F).log 2>&1

# 5. Tuesday 09:08 IST (03:38 UTC) - Deferred Close Guard (Only runs if Monday was an NSE Holiday)
38 3 * * 2 cd /home/ubuntu/nifty50_strategies && .venv/bin/python scripts/run_thursday_close.py --morning-holiday-check >> /home/ubuntu/logs/nifty50_strategies_thursday_close_$(date +\%F).log 2>&1

# ==============================================================================
# POST-MARKET DAILY BUY TRIGGER RE-ARM (DEPRECATED - REMOVED)
# Entry idempotency is now guaranteed deterministically by checking ground truth
# (SQLite strategy_buy_snapshots + broker order book). No reset cron job needed.
# ==============================================================================
# (Deprecated cron entry removed)


# ============================================================================
# BROKER-SEGREGATED LIVE F&O TRAILING STOP-LOSS EXIT MANAGERS (Every 1 Minute, UTC)
# Trading Window: 09:36 to 15:29 IST = 04:06 to 09:59 UTC
# (09:15-09:35 IST is owned by cycle_pl_monitor.py; exit managers also defer in-code during OPENING_WINDOW_END_IST)
# Pre-creation: 'mkdir -p logs' ensures shell redirection never fails on fresh VMs.
# ============================================================================
# Tuesday 5-Day Exit Manager (Tag: TUE-SL, broker per TUESDAY_BROKER)
6-59 4 * * 1-5 cd /home/ubuntu/nifty50_strategies && .venv/bin/python scripts/Tuesday-Fno-Exit-Orders-V1.py --execute >> /home/ubuntu/logs/tuesday_fno_exit_$(date +\%F).log 2>&1
* 5-9 * * 1-5  cd /home/ubuntu/nifty50_strategies && .venv/bin/python scripts/Tuesday-Fno-Exit-Orders-V1.py --execute >> /home/ubuntu/logs/tuesday_fno_exit_$(date +\%F).log 2>&1

# Thursday 3-Day Exit Manager (Tag: THU-SL, broker per THURSDAY_BROKER)
6-59 4 * * 1-5 cd /home/ubuntu/nifty50_strategies && .venv/bin/python scripts/Thursday-Fno-Exit-Orders-V1.py --execute >> /home/ubuntu/logs/thursday_fno_exit_$(date +\%F).log 2>&1
* 5-9 * * 1-5  cd /home/ubuntu/nifty50_strategies && .venv/bin/python scripts/Thursday-Fno-Exit-Orders-V1.py --execute >> /home/ubuntu/logs/thursday_fno_exit_$(date +\%F).log 2>&1

# Cycle P&L Monitor — opening-window 1m cadence (09:15–09:35 IST = 03:45–04:05 UTC: >30% 2-leg / >=50% 1-leg)
# followed by regular 4m cadence (09:39–15:29 IST = 04:09–09:59 UTC: >=20% combined P&L).
45-59 3 * * 1-5    cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/cycle_pl_tuesday.lock .venv/bin/python scripts/cycle_pl_monitor.py --tuesday --profit-exit --execute >> /home/ubuntu/logs/cycle_pl_tuesday_$(date +\%F).log 2>&1
0-5 4 * * 1-5      cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/cycle_pl_tuesday.lock .venv/bin/python scripts/cycle_pl_monitor.py --tuesday --profit-exit --execute >> /home/ubuntu/logs/cycle_pl_tuesday_$(date +\%F).log 2>&1
9-59/4 4 * * 1-5   cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/cycle_pl_tuesday.lock .venv/bin/python scripts/cycle_pl_monitor.py --tuesday --profit-exit --execute >> /home/ubuntu/logs/cycle_pl_tuesday_$(date +\%F).log 2>&1
3-59/4 5-9 * * 1-5 cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/cycle_pl_tuesday.lock .venv/bin/python scripts/cycle_pl_monitor.py --tuesday --profit-exit --execute >> /home/ubuntu/logs/cycle_pl_tuesday_$(date +\%F).log 2>&1

45-59 3 * * 1,4,5    cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/cycle_pl_thursday.lock .venv/bin/python scripts/cycle_pl_monitor.py --thursday --profit-exit --execute >> /home/ubuntu/logs/cycle_pl_thursday_$(date +\%F).log 2>&1
0-5 4 * * 1,4,5      cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/cycle_pl_thursday.lock .venv/bin/python scripts/cycle_pl_monitor.py --thursday --profit-exit --execute >> /home/ubuntu/logs/cycle_pl_thursday_$(date +\%F).log 2>&1
9-59/4 4 * * 1,4,5   cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/cycle_pl_thursday.lock .venv/bin/python scripts/cycle_pl_monitor.py --thursday --profit-exit --execute >> /home/ubuntu/logs/cycle_pl_thursday_$(date +\%F).log 2>&1
3-59/4 5-9 * * 1,4,5 cd /home/ubuntu/nifty50_strategies && /usr/bin/flock -n /tmp/cycle_pl_thursday.lock .venv/bin/python scripts/cycle_pl_monitor.py --thursday --profit-exit --execute >> /home/ubuntu/logs/cycle_pl_thursday_$(date +\%F).log 2>&1
```

### Weekly Monday email report

The report reads the active Tuesday-Monday SQLite database and sends a styled
HTML email containing summary metrics, the complete hourly gain/loss table,
and an embedded chart of NIFTY LTP and combined option gain/loss.

It uses the same Gmail SMTP environment variables as the legacy market signal
reporter:

```env
EMAIL_SENDER=your_email@gmail.com
EMAIL_APP_PASSWORD=your_gmail_app_password
EMAIL_RECIPIENT=recipient@example.com
EMAIL_SMTP_SERVER=smtp.gmail.com
EMAIL_SMTP_PORT=465
```

Generate a preview without sending email:

```bash
# Master weekly preview (reads latest nifty50_weekly_data_*.db)
python scripts/send_weekly_report.py --dry-run

# Thursday 3-day preview (reads latest nifty50_thursday_data_*.db)
python scripts/send_weekly_report.py --track thursday --dry-run
```

Send immediately:

```bash
# Send master weekly report
python scripts/send_weekly_report.py

# Send Thursday 3-day report
python scripts/send_weekly_report.py --track thursday
```

The preview HTML and PNG chart are archived under
`/home/ubuntu/sqlite/strategies/reports/` by default (`nifty50_report_*` for weekly, `nifty50_thursday_report_*` for Thursday).

### Real-Time Peak-Profit Discord Alerts & Future Broker Execution Seam

The strategy monitors floating strangle profit against the historical high-water mark achieved since entry order locking via [`common/profit_monitor.py`](file:///c:/Users/sai-s/Documents/GitHub/nifty50_strategies/common/profit_monitor.py):

- **Dual-Track & Dual-Runner 15-Minute Cadence**: 
  - **Master Weekly**: `weekly_option_collector.py` evaluates peaks at `:01` and `:31`; `peak_profit_monitor.py` evaluates at `:16` and `:46` using `current_week_buy.json`.
  - **Thursday 3-Day Track**: `thursday_option_collector.py` evaluates peaks at `:02` and `:32`; `peak_profit_monitor.py --track thursday` evaluates at `:17` and `:47` using `current_thursday_buy.json`.
- **$\ge 20.0\%$ Profit Validation**: Alerts strictly trigger only when combined profit is $\ge 20.0\%$ (`combined_pnl_pct >= 20.0`). Any minor fluctuations below 20% update the snapshot high-water mark but send **zero alerts**.
- **Single-Alert-Per-Scenario Policy (Anti-Spam)**: Exactly **one peak profit alert ($\ge 20\%$) is sent per weekly cycle**. Once dispatched (`alert_dispatched: true`), all subsequent profit expansion alerts (+5% or +10 pts) are completely suppressed to eliminate Discord noise while the collector continues tracking the high-water mark.
- **Rollback Safety**: If the Discord webhook dispatch fails, notification state is rolled back so the alert can be retried cleanly on the next collection tick.
- **Zero SQLite Changes & Atomic Writes**: Peak state is stored in-place directly in `current_week_buy.json` (weekly) or `current_thursday_buy.json` (thursday) under `"peak_profit"` via atomic temporary file replacement (`os.replace`). SQLite schema remains 100% untouched.
- **Future Live Broker Hook**: Qualifying new peaks trigger `common.profit_monitor.on_new_peak(event)`. Currently, this dispatches a high-priority styled Discord alert via Webhook; in future phases, live broker order execution (Angel One / Upstox) can be connected directly into this seam.

#### Architectural Comparison: Peak Profit Alerts vs Alpha FSM Exit Alerts

| Dimension | Peak Profit Alert ($\ge 20\%$) | Alpha FSM Exit Alert |
| :--- | :--- | :--- |
| **Origin Engine** | `nifty50_strategies` ([`common/profit_monitor.py`](file:///c:/Users/sai-s/Documents/GitHub/nifty50_strategies/common/profit_monitor.py)) | `sentinel-hermes` ([`fast_exit_check.py`](file:///c:/Users/sai-s/Documents/GitHub/sentinel-hermes/fast_exit_check.py) & [`inference_runner.py`](file:///c:/Users/sai-s/Documents/GitHub/sentinel-hermes/inference_runner.py)) |
| **Discord Title** | `🎯 [PORTFOLIO MILESTONE — NO EXIT] NIFTY [<Track>] +20% Target Achieved` | • `🚨 [ALERT 1 of 2] [<Track>] <LEG> Leg Exited: <ACTION>`<br>• `🏁 [ALERT 2 of 2 — FINAL EXIT] [<Track>] <LEG> Leg Exited: <ACTION>`<br>• `🚨 [DUAL EXIT — BOTH LEGS] [<Track>] Both Legs Exited: <ACTION>` |
| **Trigger Nature** | **Milestone Notification** (combined strangle gain $\ge 20\%$) | **Actionable Trade Exit Execution** (leg harvest, stop hit, salvage) |
| **Position Impact** | **None** — position remains 100% active in the market | **Leg State Transition** — triggers close order, moves to `SOLO_*` or `FLAT` |
| **History Context** | N/A (single 1-time announcement per cycle) | On Alert 2: displays `⏮️ Cycle History (Previous Exits)` with prior leg's exit action, time, and P&L % |
| **Conclusion Field** | Explains single-alert policy: data logging continues until expiry; FSM signals operate independently | Declares remaining active legs (on Alert 1) or `ALL LEGS EXITED (2 of 2) — no further signals` (on Alert 2) |
| **Deduplication Scope** | Dispatches **exactly once per cycle** | Dispatches **exactly once per leg** (CALL, PUT, or BOTH) via `dispatched_exit_alerts` table |
| **Coexistence** | **Independent**: If $\ge 20\%$ peak profit has already fired, Alpha FSM **continues to monitor and alert** when individual legs reach their exits |

```env
PEAK_ALERT_ENABLED=true
PEAK_ALERT_MIN_PROFIT_PCT=20.0
PEAK_ALERT_HYSTERESIS_PCT=5.0
PEAK_ALERT_HYSTERESIS_PTS=10.0
DISCORD_URL=https://discord.com/api/webhooks/YOUR_WEBHOOK_URL_HERE
```

#### Standalone Peak Monitor Crontab

```bash
# Master Weekly Peak Monitor (Runs at :16 and :46; 09:16 to 15:16 IST = 03:46 to 09:46 UTC on Mon-Fri)
46 3 * * 1-5 cd ~/nifty50_strategies && .venv/bin/python strategies/peak_profit_monitor.py >> /home/ubuntu/logs/nifty50_strategies_peak_monitor_$(date +\%F).log 2>&1
16,46 4-9 * * 1-5 cd ~/nifty50_strategies && .venv/bin/python strategies/peak_profit_monitor.py >> /home/ubuntu/logs/nifty50_strategies_peak_monitor_$(date +\%F).log 2>&1

# Thursday 3-Day Peak Monitor (Runs at :17 and :47; 09:47 to 15:17 IST = 04:17 to 09:47 UTC on Mon, Thu, Fri)
17,47 4-9 * * 1,4,5 cd /home/ubuntu/nifty50_strategies && .venv/bin/python strategies/peak_profit_monitor.py --track thursday >> /home/ubuntu/logs/nifty50_strategies_thursday_peak_monitor_$(date +\%F).log 2>&1
```

Smoke check peak monitor state:
```bash
# Check master weekly snapshot peak state
python strategies/peak_profit_monitor.py --check

# Check Thursday snapshot peak state
python strategies/peak_profit_monitor.py --track thursday --check
```

---

## 13. Expected Output

- Clean dataset containing NIFTY50 spot and option information,
- Weekly time-series records for analysis,
- Stored Tuesday buy prices for CALL and PUT,
- Base foundation for future strategy development.

---

## 14. Design Decisions (from implementation)

| Decision                      | Rationale                                                                        |
| ----------------------------- | -------------------------------------------------------------------------------- |
| No `smartapi-python` SDK      | Reuses existing direct HTTP + Redis JWT pattern from `check_active_positions.py` |
| Synchronous code              | 30-minute cron-triggered; no need for async                                      |
| Simplified single-cycle model | Eliminates double-collection complexity on rollover Tuesday                      |
| Two-scenario Tuesday handling | Supports both fresh auto-start and manual snapshot injection                     |
| SQLite per weekly cycle       | Clear separation, sortable filenames, append-only per cycle                      |
| Unix integer timestamps       | Aligns with `market_signal_agent` and `nifty_signal_features` for cross-project joins |
| Auto-migration in `init_db()` | Converts legacy TEXT timestamps on startup; no manual scripts needed             |

---

## 15. MongoDB Atlas Derivatives Synchronization

Strategy results and weekly prices can be persisted directly to MongoDB Atlas (`stock_recommendations` database) in the collections:
- `derivative_strategies`: Full strategy cycle performance dossier
- `derivative_master`: Living rollup KPI for NIFTY50 options (maintained exclusively by the master 5-day cycle)

### Track Isolation & Schema Contract

| Field | Master Weekly Track | Parallel 3-Day Track |
|---|---|---|
| **Document ID (`_id`)** | `NIFTY50_{start_date}_{expiry_date}` | `NIFTY50_THU_{start_date}_{expiry_date}` |
| **Cycle ID (`cycle_id`)** | `CYCLE-NIFTY50-{start_date}-{expiry_date}` | `CYCLE-THU-{start_date}` |
| **Strategy Name** | `nifty50_weekly_option_collector` | `nifty50_thursday_3day_collector` |
| **Active Snapshot Source** | `current_week_buy.json` | `current_thursday_buy.json` |
| **`derivative_master` Rollup** | Recomputed with cycle stats | **Preserved intact** (Thursday cycles are excluded from master KPI rollups) |

### CLI Usage

```bash
# Check collection status and document counts
python scripts/sync_to_mongodb.py --status

# Sync latest master weekly strategy DB
python scripts/sync_to_mongodb.py

# Sync latest Thursday strategy DB (or pass DB path directly)
python scripts/sync_to_mongodb.py --track thursday
python scripts/sync_to_mongodb.py --db-path /home/ubuntu/sqlite/strategies/nifty50_thursday_data_20260903_20260908.db

# Auto-detection: sync_to_mongodb.py automatically infers track from DB filename prefix:
# nifty50_thursday_data_*.db -> track='thursday'
# nifty50_weekly_data_*.db   -> track='weekly'
```

---

## 16. External API Services Utilized

This project interacts with external brokerage, AI, database, and email services:

| Service | Category | Purpose / Where Used | Auth / Environment Variables | Quota / Billing Notes |
| :--- | :--- | :--- | :--- | :--- |
| **Angel One SmartAPI** | Brokerage & Market Data | • `common/angelone_client.py` (NIFTY spot LTP, daily option scrip master, CALL/PUT quotes) | `ANGELONE_API_KEY`<br>*(Prioritizes Redis key `angelone_jwt_feed`)* | Free API access. Rate-limited. Managed at [smartapi.angelbroking.com](https://smartapi.angelbroking.com/) |
| **Upstox API** | Market Calendar & Tuesday F&O Exit Execution | • `common/calendar_utils.py` (NSE holiday calendar)<br>• `scripts/Tuesday-Fno-Exit-Orders-V1.py` (Live F&O trailing stop-loss execution) | `UPSTOX_ACCESS_TOKEN`<br>*(Prioritizes Redis keys `fno:upstox:access_token:*`)* | API trading access. Tuesday manager places SL-M trailing stops strictly on Upstox when Alpha FSM exit signals trigger. |
| **AngelOne SmartAPI** | Market Feed & Thursday F&O Exit Execution (only when `THURSDAY_BROKER=angelone`) | • `common/angelone_client.py` (SmartAPI feed)<br>• `scripts/Thursday-Fno-Exit-Orders-V1.py` (Live F&O trailing stop-loss execution) | `ANGELONE_JWT_TOKEN` / `angelone_jwt_feed` (Redis) | SmartAPI trading access. Thursday manager places CARRYFORWARD SL-M trailing stops strictly on AngelOne. |
| **MongoDB Atlas** | Cloud NoSQL DB | • `scripts/sync_to_mongodb.py` (Persists weekly dossiers in `derivative_strategies` & `derivative_master`) | `MONGODB_URI` | Free M0 cluster (512MB storage). Managed at [cloud.mongodb.com](https://cloud.mongodb.com/) |
| **Gmail SMTP** | Email Notifications | • `scripts/send_weekly_report.py` (Dispatches Monday weekly performance reports & charts) | `EMAIL_SENDER`, `EMAIL_APP_PASSWORD`<br>`EMAIL_SMTP_SERVER`, `EMAIL_SMTP_PORT` | Daily sending limit (500/day). |




---

## 17. Automated Paired MARKET BUY Strategy Entry

Automated paired MARKET BUY execution runs at the fresh strategy entry point managed by the collector scripts:
- **Tuesday 5-Day Strategy**: Strictly routed to **Upstox** (`weekly_option_collector.py`).
- **Thursday 3-Day Strategy**: Routed by `THURSDAY_BROKER` (currently **Upstox**, set in `.env`) (`thursday_option_collector.py`).
- **Separation of Concerns**: Entry BUY order placement belongs strictly to collector scripts, while exit managers (`Tuesday-Fno-Exit-Orders-V1.py` and `Thursday-Fno-Exit-Orders-V1.py`) manage trailing / immediate exits only after Alpha FSM signals trigger.

### 17.1. Activation Flags & Broker Routing

Live BUY execution requires explicit activation via Redis Cloud or CLI flag:
- **Tuesday Master Cycle**: `LIVE_BUY_TRIGGER_TUESDAY=true` in Redis Cloud (via `redis-cli SET LIVE_BUY_TRIGGER_TUESDAY true`) OR `--execute-buy` CLI flag. Broker per `TUESDAY_BROKER` (currently **Upstox**).
- **Thursday 3-Day Cycle**: `LIVE_BUY_TRIGGER_THURSDAY=true` in Redis Cloud (via `redis-cli SET LIVE_BUY_TRIGGER_THURSDAY true`) OR `--execute-buy` CLI flag. Broker per `THURSDAY_BROKER` (currently **Upstox**).
- **Deterministic Ground Truth Idempotency**: Rather than auto-disarming Redis flags and relying on reset cron jobs, same-day duplicate entries (e.g. 10:02 AM) are strictly prevented by `check_duplicate_entry_guard()` verifying local SQLite DB (`strategy_buy_snapshots`), broker order books (`TUE-BUY` / `THU-BUY`), and broker net positions.
- **Static Operational Gates**: `LIVE_BUY_TRIGGER_TUESDAY` and `LIVE_BUY_TRIGGER_THURSDAY` remain statically `"true"` in Redis/.env and are never mutated on fill.
- **CLI Precedence**:
  - `--execute-buy`: Explicitly forces live broker BUY placement regardless of Redis state.
  - `--no-execute-buy`: Explicitly forces paper mode regardless of Redis state.
  - Flag omitted: Automatically defers to `LIVE_BUY_TRIGGER_<DAY>` in Redis Cloud (default: `false`).
- **Alert Decoupling**: Passing `--no-alert` (Tuesday) or `--dry-run` (Thursday) suppresses external Discord milestone notifications only; it does **not** suppress live broker order placement.

```bash
# Tuesday Live Paired Entry
python strategies/weekly_option_collector.py --execute-buy

# Thursday Live Paired Entry
python strategies/thursday_option_collector.py --execute-buy

# View Real-Time P&L Monitor
python scripts/cycle_pl_monitor.py --tuesday --table
python scripts/cycle_pl_monitor.py --thursday --table
```

### 17.2. Preflight Margin Verification

Before submitting either order, preflight_entry verifies:
1. Both option contracts, quantities, and reference LTPs (> 0).
2. Order quantity must be a positive integer multiple of NIFTY lot size (quantity % NIFTY_LOT_SIZE == 0). Non-lot multiples (e.g. 50 or 100) are rejected upfront.
3. Upstox instrument keys must genuinely resolve to active broker keys starting with NSE_FO|; placeholder keys (NIFTY_...) are rejected upfront.
4. Available broker funds via live RMS / funds API (/v2/user/get-funds-and-margin on Upstox; /rest/secure/angelbroking/user/v1/getRMS on AngelOne).
5. Required funds scaled with lot quantity:
   - Configurable premium buffer: 5% default (BUY_BUFFER_PCT=0.05).
   - Default estimated charges: ₹40.0 per lot (BUY_ESTIMATED_CHARGES=40.0).
6. **Insufficient Funds Rule**: If available funds are below required funds, **neither order is placed**, and the cycle is marked SKIPPED_INSUFFICIENT_FUNDS in local JSON, SQLite, unified active_strategies.json, and MongoDB Atlas.

### 17.3. Back-to-Back Submission & Atomic Rollback Safeguard

- **Back-to-Back Submission**: CALL and PUT are submitted as separate MARKET BUY requests without waiting for the first leg to fill.
- **Strict Average Fill Price Verification**: Confirmed fills must report actual average_price > 0. If average_price is missing or <= 0, the executor strictly refuses to fabricate an execution price via LTP fallback, initiating immediate rollback.
- **Atomic Rollback Guarantee**: The pair is successful only when **both legs are fully filled**. If either leg is rejected, incomplete, or partially filled after timeout:
  1. The collector immediately requests cancellation of open BUY orders and **polls until BUY orders reach terminal broker status** (cancelled, 
ejected, or complete), ensuring in-flight fills are never missed.
  2. For any quantity already filled on either leg, the collector submits an immediate **MARKET SELL** for the exact filled quantity to unwind the incomplete pair.
  3. **Fill Confirmation via Order Book Polling**: The collector polls the order book to confirm that all recovery MARKET SELL orders reach terminal status complete with 100% of the unwound quantity filled.
  4. **Broker Position Flatness Verification**: Queries the broker position API (/v2/portfolio/short-term-positions on Upstox; /rest/secure/angelbroking/order/v1/getPosition on AngelOne) to verify that net positions for both CALL and PUT are strictly zero (zero net exposure: no residual long > 0 and no accidental short < 0).
  5. **Emergency Unwind Failure Alerting**: If BUY cancellation times out, recovery SELLs fail or do not fill completely, or residual broker positions remain non-zero (long or short), the cycle is marked **UNWIND_FAILED**, and a critical high-priority Discord alert is immediately dispatched notifying that manual square-off is required.
  6. If unwinding completes cleanly and positions are verified flat, the cycle is marked **FAILED_ROLLED_BACK**.
  7. Alpha FSM is **not** initialized for trading on an unwound or aborted cycle.
  8. The failed attempt is synced to SQLite, active_strategies.json, and MongoDB Atlas.

### 17.4. Fill Price vs Reference LTP Persistence

- Market LTPs at entry are preserved as reference anchors: call_ref_ltp and put_ref_ltp.
- Actual broker fill prices are saved as call_buy_price and put_buy_price.
- On aborted or skipped entries, day1_locked_price is set to None (preventing misleading ₹0.0 baseline locks), strategy status is set to skipped or aborted, and discrete telemetry is emitted as ENTRY_<entry_status> (e.g. ENTRY_SKIPPED_INSUFFICIENT_FUNDS, ENTRY_FAILED_ROLLED_BACK, ENTRY_UNWIND_FAILED).
- Recorded to:
  - Local JSON snapshot (current_week_buy.json / current_thursday_buy.json).
  - SQLite strategy_buy_snapshots table with dynamic columns call_order_id, put_order_id, call_ref_ltp, put_ref_ltp, entry_status, broker.
  - Unified state active_strategies.json and MongoDB Atlas.

### 17.5. Collector Idempotency (Zero Redis Dependency)

Entry state and idempotency guards reside strictly in cycle stores (current_week_buy.json / current_thursday_buy.json, SQLite, and active_strategies.json) without any Redis dependency:
- Subsequent collector runs on the same start day check week_start_date == today and entry_status.
- If already in any terminal state (FILLED, SKIPPED_INSUFFICIENT_FUNDS, FAILED_ROLLED_BACK, UNWIND_FAILED, PREFLIGHT_FAILED, AUTH_FAILED, or ABORTED), the collector skips collection cleanly and guarantees **zero duplicate broker order attempts** throughout the day.

---

## 18. Broker Manual-Exit Auto-Reconciliation & Cycle Extensions

### 18.1. Automatic Broker Manual-Exit Reconciliation (`scripts/auto_record_manual_exit.py`)

When traders manually square off one or both strategy legs directly on their broker terminal or mobile app:
- **Automatic Execution**: Both `strategies/weekly_option_collector.py` and `strategies/thursday_option_collector.py` invoke `reconcile_broker_positions_with_snapshot()` at the beginning of every 30-minute run, regardless of whether `ORDERS_LIVE_*` is armed.
- **Position Flatness Detection**: Matches snapshot contracts against live broker derivative positions (`common/broker_adapters.py`). A manual exit is detected when net `quantity == 0` while the leg is still marked `ACTIVE` in Alpha FSM and broker records show zero open position with no pending managed orders.
- **Fill Price Discovery**: Locates the manual sell fill price from broker closed positions or the executed order book. If fill price is unavailable, records `fill unavailable` without blocking reconciliation.
- **State Updates**:
  1. Sets Alpha FSM leg status to `MANUAL_CLOSED` and recalculates realized P&L.
  2. Purges Redis authorization keys (`fno:{broker}:enabled:{cycle}:*`) and trailing stop state keys.
  3. Records manual exit details in `active_strategies.json` and syncs MongoDB Atlas.
  4. **Automatic Cycle Close**: When all legs reach terminal status (`HARVESTED_CLOSED`, `TRAILING_STOP_CLOSED`, `SALVAGED_CLOSED`, or `MANUAL_CLOSED`), marks the active snapshot as `closed`, marks `active_strategies.json` as `closed`, and resets exit gates (`ORDERS_LIVE_TUE = 0` / `fno:orders_live:tuesday = 0` or `ORDERS_LIVE_THU = 0` / `fno:orders_live:thursday = 0`).
  5. **Alert Suppression**: Sibling inference runners in `sentinel-hermes` detect `MANUAL_CLOSED` legs and strictly suppress exit alerts.

### 18.2. Manual Square-Off CLI Script (`scripts/mark_manual_exit.py`)

For immediate, offline recording of manual square-offs without invoking broker APIs:
```bash
# Record manual PUT exit for Tuesday cycle with fill price
.venv/bin/python scripts/mark_manual_exit.py --track tuesday --leg PUT --price 152.40

# Record manual CALL exit for Thursday cycle
.venv/bin/python scripts/mark_manual_exit.py --track thursday --leg CALL --price 88.00
```
