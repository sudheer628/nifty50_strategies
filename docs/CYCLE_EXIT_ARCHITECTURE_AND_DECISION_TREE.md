# Strategy Cycle Exit Architecture & Decision Tree

> ⚠️ **CRITICAL ARCHITECTURAL LOCK - DO NOT MODIFY WITHOUT EXPLICIT SECOND-ROUND USER APPROVAL**  
> This specification defines the foundational safety, entry idempotency, and exit decision logic for both **Tuesday (5-day)** and **Thursday (3-day)** F&O strategy cycles.  
> **Mandatory Rule for AI Assistants & Operators**: No future plan, prompt, or architectural refactor may alter, bypass, re-introduce pre-authorizations, or restructure the decision tree in this document without explicitly stating the proposed modification and obtaining **second-round confirmation** from the user.

---

## 1. Core Architectural Rules

### Rule 1: 1-Minute Delta-Neutral (`±0.02`) BUY Entry & Zero Duplicate Entry
* **Trigger Principle (Broker-Agnostic)**: Both **Tuesday (5-day)** (`weekly_option_collector.py --delta-entry`) and **Thursday (3-day)** (`thursday_option_collector.py --delta-entry`) tracks evaluate `/home/ubuntu/sqlite/signals_data_<YYYY>_<MM>.db` (`INDEX#NIFTY50`, `option_chain_surface`) every **1 minute** from **09:30 to 10:45 IST** on their cycle start days (`Tue` or holiday-shifted `Wed`; `Thu` or holiday-shifted `Fri`), ignoring stale rows (`> 180s` old).
  - Strikes are fixed **ITM1** (`common.expiry.itm1_strikes`: CE strictly below spot, PE strictly above spot).
  - Paired MARKET BUY executes via `get_broker_for_track()` (Upstox, AngelOne, or Kotak) on the **first 1-minute tick** where:
    $$|\text{CE\_delta} + \text{PE\_delta}| \le 0.02$$
  - **Strict Cutoff**: If `±0.02` is never reached by **10:45 IST**, the cycle is marked `SKIPPED_DELTA_WINDOW` (`status="closed"`) and **no trade or mid-week fallback** occurs that week.
* **5-Layer Duplicate-BUY Idempotency Barrier**: Once a paired BUY order (or rollback/skip) is recorded, subsequent 1-minute or 30-minute cron ticks will **never** place another BUY order:
  1. **OS File Lock (`flock -n`)** per track on 1-minute crons.
  2. **Redis Broker Lock (`broker_execution_lock`)** across processes sharing a broker.
  3. **Active JSON Snapshot Check** (`current_week_buy.json` / `current_thursday_buy.json`) + **Atomic SQLite `PENDING_SUBMIT` Slot Reservation (`BEGIN IMMEDIATE` in `strategy_buy_snapshots`)** before order submission.
  4. **Broker Order Book & Position Check** (`check_duplicate_entry_guard()`: scans `TUE-BUY` / `THU-BUY` orders and net holdings).
  5. **30-Min Cron Isolation**: Default 30-minute collector crons automatically run in `monitor_only` mode when `DELTA_NEUTRAL_ENTRY_ENABLED=true`, handling post-BUY Alpha FSM/telemetry only.
* **No Redis Flag Workarounds**: `LIVE_BUY_TRIGGER_*` stays statically `true` in Redis/.env (never auto-disarmed; `reset_daily_buy_triggers.py` permanently eliminated).

---

### Rule 2: Three-Tier Exit Hierarchy (Opening Volatility Window -> 20% Combined Peak -> Alpha FSM)
* **Tier 0 — Opening Volatility Window (`09:15–09:35 IST` default, `cycle_pl_monitor.py` sole owner)**:
  - Market open (`09:15–09:35 IST`, configurable via Redis `OPENING_WINDOW_END_IST`) experiences sharp two-way premium swings. During this window:
    - `Tuesday-Fno-Exit-Orders-V1.py`, `Thursday-Fno-Exit-Orders-V1.py`, and `common/profit_monitor.py` (`defer_opening_window=True`) **defer** exit execution and 20% target publishing via `common.calendar_utils.is_opening_volatility_window_ist()`.
    - `scripts/cycle_pl_monitor.py --profit-exit --execute` runs every 1 minute (under `flock` + `broker_execution_lock(broker_name)`) with stricter volatility-aware rules:
      - **Both legs active**: Combined cycle P&L must be **strictly greater than** `OPENING_DUAL_LEG_MIN_PCT` (default `30.0%`).
      - **One leg active** (the other already closed earlier/manually): Remaining active leg's own P&L `(ltp - buy_price) / buy_price * 100` must be **>= `OPENING_SINGLE_LEG_MIN_PCT`** (default `50.0%`).
* **Tier 1 — Regular Hours Portfolio-Level 20% Combined Strangle Target (`09:36+ IST`)**:
  - Outside the opening window, `scripts/cycle_pl_monitor.py` runs every 4 minutes (`--threshold` / Redis `PROFIT_TARGET_EXIT_PCT`, default `20.0%`) and `common/profit_monitor.py` evaluates combined strangle peak on every collector/monitor tick:
    $$\text{Combined LTP} = \text{CE\_LTP} + \text{PE\_LTP} \ge 1.20 \times (\text{CE\_entry} + \text{PE\_entry})$$
  - **Action**: Cancels any open cycle orders (requiring order-book confirmation), submits sequential MARKET SELL orders (higher-P&L leg first, second leg only after first fills) under `broker_execution_lock`, and records fills with `status_override="PROFIT_TARGET_CLOSED"`.
* **Tier 2 — Alpha FSM Leg-by-Leg Execution (`09:36+ IST`)**:
  - If portfolio profit targets are not triggered (or if one leg has already exited outside the opening window), Alpha FSM + exit managers (`Tuesday/Thursday-Fno-Exit-Orders-V1.py`) govern each active leg independently across Upstox, Angel One, and Kotak Neo:
    - **Harvest (+50% profit or extrinsic risk covered)**: Transitions leg to `HARVESTED_CLOSED` $\rightarrow$ Immediate Market Sell.
    - **Dynamic Trailing Stop**: Ratchets upward with `peak_ltp` (25% Tue/Wed, 18% Thu/Fri, 10% Mon). If LTP falls below trailing stop $\rightarrow$ transitions to `TRAILING_STOP_CLOSED` $\rightarrow$ Immediate Market Sell.
    - **Salvage Stop**: Prevents runaway losses on the losing leg $\rightarrow$ transitions to `SALVAGED_CLOSED` $\rightarrow$ Immediate Market Sell.

---

### Rule 3: Absolute Exit Authorization Gating (Zero Unauthorized SELLs)
* **Zero Pre-Authorizations**: When orders are placed at 09:32 AM or registered manually, **NO** exit authorization keys are created in Redis.
* **Sole Exit Gate**: Exit managers (`Tuesday-Fno-Exit-Orders-V1.py` / `Thursday-Fno-Exit-Orders-V1.py`) require a real-time key in Redis:
  `fno:{broker}:enabled:{cycle}:{expiry}:{strike}:{option_type}` with value `{"quantity": Q, "mode": "immediate", "timestamp": ...}`.
* **Skip Without Authorization**: If this key does not exist for an open contract, the exit manager reports `authorization_skipped` and **places no broker orders**.
* **Authorized Publishers Only**: The ONLY code components permitted to write this key are:
  1. Alpha FSM exit transition (`publish_exit_authorization_to_redis()`).
  2. 20% Strangle Profit Target Monitor (`record_exit_signal_and_sync_mongo()`).
* **No Alternative Bypasses**: The `--exit-immediately` CLI flag and `EXIT_IMMEDIATELY_*` Redis keys are completely removed.

---

### Rule 4: Pivot Signals as Secondary Advisory Acceleration
* **Role**: Parallel advisory system evaluating spot Nifty against daily Pivot Points (R1, R2, S1, S2).
* **Secondary & Optional**: Controlled by `PIVOT_ACCEL_ENABLED` (defaults to `False`).
* **Behavior**:
  - When disabled (`False`): Operates in pure **shadow telemetry mode** (logs counterfactual suggestions to Redis/logs without modifying FSM decisions).
  - When enabled (`True`): Informs Alpha FSM when spot enters resistance/support zones to tighten salvage/harvest thresholds slightly faster.
  - The core state machine and trailing math remain **strictly inside Alpha FSM**.

---

### Rule 5: User Manual Single-Leg SELL Reconciliation
* **Operator Manual Action Respected**: The operator frequently monitors positions and may manually sell one leg via the broker app (e.g. Upstox mobile/web).
* **Automatic Detection**:
  - The auto-reconciler (`scripts/auto_record_manual_exit.py`) and periodic collector runs check live broker positions.
  - When the broker position for a contract becomes flat (net qty = 0) while Alpha FSM has it as `ACTIVE`:
    1. Verifies exact contract identity match (same strike, expiry, and broker).
    2. Identifies the manual sell trade in the broker order book to extract exact fill price, timestamp, and quantity.
    3. Updates SQLite DB and snapshot state: that leg becomes `MANUAL_CLOSED` with realized P&L.
    4. Purges any Redis authorization keys and trailing state keys for that leg.
* **Remaining Leg Monitoring**:
  - The other leg remains `ACTIVE`.
  - Alpha FSM continues evaluating tick-by-tick market conditions for the surviving leg.
  - The 20% combined strangle target is automatically **suppressed** because one leg is closed (`both_legs_active == False`).

---

### Rule 6: User Manual Both-Legs SELL / Double-Exit Safety
* **Full Manual Square-Off**: If the operator manually sells **both legs** (or if the 20% target closes both legs):
  1. Both legs transition to terminal state (`MANUAL_CLOSED` or `PROFIT_TARGET_CLOSED`).
  2. The cycle is marked `closed` in `strategy_buy_snapshots` and `active_strategies.json`.
  3. All authorization keys and trailing state keys for both legs are purged from Redis.
* **Double-Exit Safety**:
  - Alpha FSM and background monitors continue running for telemetry and logging.
  - Because broker net positions are 0 and legs are terminal, **no real broker orders will ever be placed again**.
  - The 20% profit logic will never attempt to re-exit already closed positions.

---

## 2. Complete Cycle Exit Decision Tree

```mermaid
flowchart TD
    Start(["Start Day 09:30-10:45 IST (1-Min Scan)"]) --> B1{"Check 1: Cycle Idempotency<br/>(Snapshot / PENDING_SUBMIT / Order Book / Net Pos)"}
    
    B1 -->|Already Entered, Closed, or Open Pos| SkipBuy["ABORT BUY: Cycle already entered/closed"]
    B1 -->|Clean & LIVE_BUY_TRIGGER=true| DeltaCheck{"ITM1 |CE_delta + PE_delta| <= 0.02<br/>in signals_data_YYYY_MM.db?"}
    DeltaCheck -->|"No (Skip Minute; Cutoff >10:45 = SKIPPED_DELTA_WINDOW)"| SkipBuy
    DeltaCheck -->|Yes| ExecBuy["Execute Paired BUY via Track Broker<br/>Reserve PENDING_SUBMIT -> Save strategy_buy_snapshots<br/>NO Redis Exit Keys Created"]
    
    SkipBuy --> Loop["Continuous Tick Loop (Collector / Monitor)"]
    ExecBuy --> Loop

    subgraph MonitorLoop["Continuous Monitoring & Exit Flow"]
        Loop --> Recon["Step 1: Check Live Broker Positions<br/>(reconcile_broker_positions_with_snapshot)"]
        
        Recon --> MCheck{"Did Operator Manually<br/>Sell Leg at Broker?"}
        MCheck -->|Yes: Single Leg| LegManual["Mark Sold Leg = MANUAL_CLOSED in DB<br/>Purge Redis Auth Keys for Sold Leg<br/>Leave Other Leg ACTIVE"]
        MCheck -->|Yes: Both Legs| BothManual["Mark Both Legs = MANUAL_CLOSED<br/>Mark Cycle CLOSED in DB<br/>Purge All Redis Keys"]
        MCheck -->|No Manual Sell| StateCheck{"Examine Leg Statuses"}

        LegManual --> StateCheck
        BothManual --> Complete["Trading Complete: Zero Broker Orders Placed"]

        StateCheck --> OpenWin{"Opening Volatility Window?<br/>(09:15-09:35 IST default)"}

        OpenWin -->|"YES (cycle_pl_monitor owns exit)"| OpenLegs{"Active Legs Count?"}
        OpenLegs -->|2 Active| OpenDual{"Combined P&L > 30.0%?"}
        OpenLegs -->|1 Active| OpenSingle{"Open Leg P&L >= 50.0%?"}
        OpenDual -->|YES| ClosePT["LOCK PROFITS: Cancel Open Orders<br/>Sequential MARKET SELL -> PROFIT_TARGET_CLOSED"]
        OpenDual -->|NO| KeepHolding
        OpenSingle -->|YES| ClosePT
        OpenSingle -->|NO| KeepHolding

        OpenWin -->|NO: Regular Hours 09:36+ IST| TwoActive{"Are BOTH Legs<br/>Still ACTIVE?"}

        TwoActive -->|YES| Target20{"Check Combined Strangle Peak:<br/>Combined P&L >= 20.0%?"}
        TwoActive -->|NO: One Leg Closed| AlphaFSM["Evaluate Alpha FSM on Remaining ACTIVE Leg"]

        Target20 -->|YES: +20% Reached| Close20["LOCK PROFITS: Cycle Square-Off / Publish EXIT_BOTH<br/>-> PROFIT_TARGET_CLOSED"]
        Target20 -->|NO| AlphaFSM

        AlphaFSM --> PivotAdv{"Pivot Advisory Active?<br/>(PIVOT_ACCEL_ENABLED=true)"}
        PivotAdv -->|Yes| AdvFSM["Provide R1/S1 Zone Proximity to FSM Thresholds"]
        PivotAdv -->|No| StdFSM["Evaluate Standard Alpha FSM Rules"]

        AdvFSM --> FSMTrigger{"Alpha FSM Exit Triggered?<br/>- Harvest (+50% profit)<br/>- Trailing Stop Hit<br/>- Salvage Stop Hit"}
        StdFSM --> FSMTrigger

        FSMTrigger -->|YES| AuthLeg["Transition Leg to TERMINAL State<br/>(HARVESTED_CLOSED / TRAILING_STOP_CLOSED / SALVAGED_CLOSED)<br/>Publish Redis Auth: mode=immediate<br/>Exit Manager executes Immediate Market SELL"]
        FSMTrigger -->|NO| KeepHolding["Retain Leg as ACTIVE<br/>Update Peak LTP & Trailing SL Math<br/>NO Redis Keys Created (Exit Manager Skips)"]
    end

    ClosePT --> Complete
    Close20 --> Complete
    AuthLeg --> CheckCycleEnd{"Are Both Legs Now Closed?"}
    KeepHolding --> Loop
    CheckCycleEnd -->|YES| Complete
    CheckCycleEnd -->|NO| Loop
```

---

## 3. Component Responsibility Matrix

| Component | Responsibility | Order Placement Ability |
|---|---|---|
| **`weekly_option_collector.py` / `thursday_option_collector.py`** | Performs 1-min `--delta-entry` paired BUY (`09:30-10:45 IST` when ITM1 `\|ce_delta + pe_delta\| <= 0.02` in `signals_data_*.db`) under 5-layer idempotency; runs 30-min `monitor_only` broker reconciliation & Alpha FSM tick evaluations. | Places **BUY** orders only (via `--delta-entry` when matched). Never places SELL orders directly. |
| **`common/delta_neutral_entry.py`** | Broker-agnostic ITM1 delta-neutral evaluator reading `signals_data_<YYYY>_<MM>.db` (`180s` max age, `09:30-10:45 IST` window, `±0.02` threshold, `SKIPPED_DELTA_WINDOW` cutoff closeout). | None (Entry signal evaluator). |
| **`common/entry_order_manager.py`** | Enforces `check_duplicate_entry_guard()` and atomic `reserve_cycle_entry_slot()` (`BEGIN IMMEDIATE` `PENDING_SUBMIT` lock) across SQLite `strategy_buy_snapshots`, broker order book tags, and broker net positions. | None (Guard only). |
| **`common/fsm_strategy.py`** | Pure decision engine. Evaluates tick prices against dynamic trailing stop, salvage, harvest, and pivot zones. Updates FSM state. | None (Emits state transitions only). |
| **`common/profit_monitor.py`** | Monitors combined strangle profit against +20% threshold. If reached while both legs are active, initiates full strangle closure. | Authorizes exit in Redis; delegates actual order execution to exit manager. |
| **`scripts/auto_record_manual_exit.py`** | Ground truth position reconciler. Detects operator manual broker fills, updates SQLite DB to `MANUAL_CLOSED`, purges Redis authorization and trailing keys. | None (Reconciler only; never places orders). |
| **`Tuesday-Fno-Exit-Orders-V1.py` / `Thursday-Fno-Exit-Orders-V1.py`** | Multi-broker execution executor (Upstox, Angel One, Kotak Neo). Defers during `is_opening_volatility_window_ist()` (`09:15–09:35 IST`); from `09:36 IST` onward inspects live broker positions and Redis authorization keys under `broker_execution_lock`. | Places **MARKET SELL** orders for authorized legs and manages trailing SL-M orders. Cancels orphan orders. |
| **`scripts/cycle_pl_monitor.py`** | Dual-mode per-cycle P&L monitor & profit-target executor. Runs read-only P&L reports by default (`--table`/`--json`); with `--profit-exit --execute`, owns `09:15–09:35 IST` every 1 min (`>30%` 2-leg / `>=50%` 1-leg) and runs every 4 min from `09:39 IST` (`>=20%`). | Read-only by default. With `--profit-exit --execute`: acquires `broker_execution_lock`, cancels open cycle orders, executes sequential MARKET SELLs, and records fills via `auto_record_manual_exit`. |

---

## 4. Codebase Alignment Verification

The current codebase has been verified against all 6 rules:

1. **Rule 1 (Delta-Neutral BUY & Idempotency)**: Verified in `common/delta_neutral_entry.py`, `common/entry_order_manager.py` (`check_duplicate_entry_guard()` & `reserve_cycle_entry_slot()`), `strategies/weekly_option_collector.py`, and `strategies/thursday_option_collector.py`. Verified by unit tests in `tests/test_delta_neutral_entry.py` and `tests/test_daily_buy_triggers_and_idempotency.py`.
2. **Rule 2 (Three-Tier Exit Hierarchy)**: Verified in `scripts/cycle_pl_monitor.py` (Tier 0 opening volatility rules + Tier 1 combined square-off), `common/profit_monitor.py` (20% strangle lock with `defer_opening_window`), `common/calendar_utils.py:is_opening_volatility_window_ist()`, and `common/fsm_strategy.py` (Tier 2 Alpha FSM leg exits). Verified by unit tests in `tests/test_cycle_pl_monitor.py`, `tests/test_profit_target_exit.py`, and `tests/test_calendar_utils.py`.
3. **Rule 3 (Absolute Exit Authorization Gating)**: Verified in `scripts/Tuesday-Fno-Exit-Orders-V1.py` and `scripts/Thursday-Fno-Exit-Orders-V1.py` (including opening-window deferral guard). Unauthorized legs receive `authorization_skipped`. Pre-authorizations in `register_manual_entry.py` are removed.
4. **Rule 4 (Pivot Advisory)**: Verified in `common/fsm_strategy.py:258` (`pivot_accel_enabled: bool = False`) and `config.py`. Shadow telemetry active; live acceleration only if explicitly enabled. Verified by unit tests in `tests/test_fsm_pivot_acceleration.py`.
5. **Rule 5 (Single Leg Manual Exit)**: Verified in `scripts/auto_record_manual_exit.py:180-310`. Exact contract identity match (`strike`, `expiry`, `broker`) prevents false cross-track misattributions. The active surviving leg remains under Alpha FSM. Verified by unit tests in `tests/test_broker_manual_exit_reconciliation.py`.
6. **Rule 6 (Both Legs Manual Exit)**: Verified in `scripts/auto_record_manual_exit.py:360-375` (`both_legs_closed` marks cycle `closed` in DB). Exit managers and 20% profit monitor detect zero net position / closed cycle and suppress duplicate broker orders.

---

## 5. Operator Quick Reference

### Checking Cycle State on the VM
```bash
# 1. Inspect Alpha FSM state in local DB
jq '.alpha_fsm' /home/ubuntu/sqlite/strategies/current_week_buy.json

# 2. View Real-Time Read-Only P&L Monitor
cd /home/ubuntu/nifty50_strategies
.venv/bin/python scripts/cycle_pl_monitor.py --tuesday --table

# 3. Check for any active exit authorization keys in Redis (Should be EMPTY while trades are running normally)
redis-cli --scan --pattern "fno:*:enabled:*"

# 4. Trigger Instant Manual Reconciliation (if you manually sold on Upstox app and want immediate DB sync)
.venv/bin/python -c "from scripts.auto_record_manual_exit import reconcile_broker_positions_with_snapshot; reconcile_broker_positions_with_snapshot('5day_strategy')"
```
