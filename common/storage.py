"""
Storage layer for the NIFTY50 weekly option strategy.

Handles:
    - SQLite database creation (one file per weekly cycle).
    - Inserting hourly collection records.
    - Saving / loading the active week's buy-price JSON snapshot.
    - Archiving historical buy snapshots to a permanent SQLite table.
"""

import os
import sqlite3
import json
import uuid
from datetime import datetime, timezone
from typing import Optional

from config import (
    logger,
    SQLITE_DIR,
    SNAPSHOT_DIR,
    ACTIVE_SNAPSHOT_FILE,
    STRATEGY_NAME,
)


# ---------------------------------------------------------------------------
# Directory helpers
# ---------------------------------------------------------------------------

def _ensure_dir(path: str) -> None:
    """Create a directory (and parents) if it does not exist."""
    os.makedirs(path, exist_ok=True)


# ---------------------------------------------------------------------------
# SQLite helpers
# ---------------------------------------------------------------------------

def build_db_path(start_date_str: str, expiry_date_str: str) -> str:
    """
    Construct the SQLite database file path for a weekly cycle.

    Args:
        start_date_str:   Week start date as ``"YYYYMMDD"``.
        expiry_date_str:  Expiry date as ``"YYYYMMDD"``.

    Returns:
        Full path e.g.
        ``/home/ubuntu/sqlite/strategies/nifty50_weekly_data_20260804_20260811.db``
    """
    _ensure_dir(SQLITE_DIR)
    return os.path.join(
        SQLITE_DIR,
        f"nifty50_weekly_data_{start_date_str}_{expiry_date_str}.db"
    )


def build_thursday_db_path(start_date_str: str, expiry_date_str: str) -> str:
    """
    Construct the SQLite database file path for a 3-day Thursday strategy cycle.

    Args:
        start_date_str:   Cycle start date as "YYYYMMDD".
        expiry_date_str:  Expiry date as "YYYYMMDD".

    Returns:
        Full path e.g.
        /home/ubuntu/sqlite/strategies/nifty50_thursday_data_20261001_20261006.db
    """
    _ensure_dir(SQLITE_DIR)
    return os.path.join(
        SQLITE_DIR,
        f"nifty50_thursday_data_{start_date_str}_{expiry_date_str}.db"
    )


def init_db(db_path: str) -> None:
    """
    Create the weekly data table and buy-snapshot table if they do not exist.

    ``strategy_hourly_data`` schema matches section 10 of the plan:

        - strategy_name
        - collection_timestamp
        - expiry_date
        - nifty_open
        - nifty_ltp
        - nifty_previous_close
        - put_strike
        - put_ltp
        - call_strike
        - call_ltp
        - call_buy_price
        - put_buy_price
        - source
        - cycle_id

    ``strategy_buy_snapshots`` schema matches section 8.2.
    """
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS strategy_hourly_data (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy_name   TEXT    NOT NULL,
            collection_timestamp INTEGER NOT NULL,
            expiry_date     TEXT    NOT NULL,
            nifty_open      REAL,
            nifty_ltp       REAL,
            nifty_previous_close REAL,
            put_strike      INTEGER,
            put_ltp         REAL,
            call_strike     INTEGER,
            call_ltp        REAL,
            call_buy_price  REAL,
            put_buy_price   REAL,
            gainloss        REAL,
            source          TEXT    DEFAULT 'angelone',
            cycle_id        TEXT    NOT NULL,
            fsm_state       TEXT    DEFAULT 'DUAL_LONG',
            fsm_call_status TEXT    DEFAULT 'ACTIVE',
            fsm_put_status  TEXT    DEFAULT 'ACTIVE',
            fsm_call_exit_price REAL,
            fsm_put_exit_price  REAL,
            fsm_realized_pnl    REAL DEFAULT 0.0,
            fsm_unrealized_pnl  REAL DEFAULT 0.0,
            fsm_total_gainloss  REAL DEFAULT 0.0,
            fsm_roi_pct         REAL DEFAULT 0.0
        )
    """)

    # Migrate weekly databases created before gainloss was introduced.
    cur.execute("PRAGMA table_info(strategy_hourly_data)")
    hourly_columns = {row[1] for row in cur.fetchall()}
    if "gainloss" not in hourly_columns:
        cur.execute("ALTER TABLE strategy_hourly_data ADD COLUMN gainloss REAL")
        logger.info("Added gainloss column to existing database: %s", db_path)

    # Migrate weekly databases for Decoupled Alpha FSM strategy tracking
    fsm_columns = [
        ("fsm_state", "TEXT DEFAULT 'DUAL_LONG'"),
        ("fsm_call_status", "TEXT DEFAULT 'ACTIVE'"),
        ("fsm_put_status", "TEXT DEFAULT 'ACTIVE'"),
        ("fsm_call_exit_price", "REAL"),
        ("fsm_put_exit_price", "REAL"),
        ("fsm_realized_pnl", "REAL DEFAULT 0.0"),
        ("fsm_unrealized_pnl", "REAL DEFAULT 0.0"),
        ("fsm_total_gainloss", "REAL DEFAULT 0.0"),
        ("fsm_roi_pct", "REAL DEFAULT 0.0"),
    ]
    for col_name, col_def in fsm_columns:
        if col_name not in hourly_columns:
            cur.execute(f"ALTER TABLE strategy_hourly_data ADD COLUMN {col_name} {col_def}")
            logger.info("Added %s column to strategy_hourly_data in %s", col_name, db_path)

    cur.execute("""
        UPDATE strategy_hourly_data
        SET gainloss = ROUND(
            (call_ltp - call_buy_price) + (put_ltp - put_buy_price),
            2
        )
        WHERE gainloss IS NULL
          AND call_ltp IS NOT NULL
          AND call_buy_price IS NOT NULL
          AND put_ltp IS NOT NULL
          AND put_buy_price IS NOT NULL
    """)
    if cur.rowcount:
        logger.info("Backfilled gainloss for %d existing rows", cur.rowcount)

    # Migrate collection_timestamp from TEXT (ISO string) to INTEGER (Unix epoch)
    # Uses Python-based conversion because SQLite's strftime('%s', ...) is
    # unavailable before v3.38.0 and can return NULL for some ISO formats,
    # which would violate the NOT NULL constraint on this column.
    text_rows = cur.execute(
        "SELECT id, collection_timestamp FROM strategy_hourly_data "
        "WHERE typeof(collection_timestamp) = 'text'"
    ).fetchall()

    if text_rows:
        migrated = 0
        for row_id, ts_text in text_rows:
            try:
                # Already a Unix epoch stored as text (e.g. '1787027402')
                if ts_text.isdigit():
                    epoch = int(ts_text)
                else:
                    # Handle both 'Z' suffix and explicit '+00:00' offset
                    ts_clean = ts_text.replace("Z", "+00:00")
                    dt = datetime.fromisoformat(ts_clean)
                    epoch = int(dt.timestamp())
                cur.execute(
                    "UPDATE strategy_hourly_data SET collection_timestamp = ? WHERE id = ?",
                    (epoch, row_id),
                )
                migrated += 1
            except (ValueError, TypeError) as exc:
                logger.warning(
                    "Could not convert timestamp '%s' (row %d): %s",
                    ts_text, row_id, exc,
                )
        if migrated:
            logger.info(
                "Migrated %d/%d collection_timestamp values to INTEGER in %s",
                migrated, len(text_rows), db_path,
            )

    cur.execute("""
        CREATE TABLE IF NOT EXISTS strategy_buy_snapshots (
            strategy_name   TEXT    NOT NULL,
            cycle_id        TEXT    NOT NULL,
            week_start_date TEXT    NOT NULL,
            expiry_date     TEXT    NOT NULL,
            call_strike     INTEGER,
            put_strike      INTEGER,
            call_buy_price  REAL,
            put_buy_price   REAL,
            entry_spot      REAL,
            captured_at     INTEGER NOT NULL,
            static_call_strike INTEGER,
            static_put_strike  INTEGER,
            selection_mode  TEXT,
            selection_rationale TEXT,
            moneyness       TEXT    DEFAULT 'OTM',
            spread_width    INTEGER DEFAULT 0,
            call_intrinsic  REAL    DEFAULT 0.0,
            call_extrinsic  REAL    DEFAULT 0.0,
            put_intrinsic   REAL    DEFAULT 0.0,
            put_extrinsic   REAL    DEFAULT 0.0,
            total_intrinsic REAL    DEFAULT 0.0,
            total_extrinsic REAL    DEFAULT 0.0,
            call_order_id   TEXT,
            put_order_id    TEXT,
            call_ref_ltp    REAL,
            put_ref_ltp     REAL,
            entry_status    TEXT    DEFAULT 'COMPLETED',
            broker          TEXT,
            PRIMARY KEY (strategy_name, cycle_id)
        )
    """)

    # Migrate strategy_buy_snapshots for automated paired buy tracking
    cur.execute("PRAGMA table_info(strategy_buy_snapshots)")
    buy_snapshot_columns = {row[1] for row in cur.fetchall()}
    new_snap_cols = [
        ("call_order_id", "TEXT"),
        ("put_order_id", "TEXT"),
        ("call_ref_ltp", "REAL"),
        ("put_ref_ltp", "REAL"),
        ("entry_status", "TEXT DEFAULT 'COMPLETED'"),
        ("broker", "TEXT"),
    ]
    for col_name, col_def in new_snap_cols:
        if col_name not in buy_snapshot_columns:
            cur.execute(f"ALTER TABLE strategy_buy_snapshots ADD COLUMN {col_name} {col_def}")
            logger.info("Added %s column to strategy_buy_snapshots in %s", col_name, db_path)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS gamma_sniper_trades (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_timestamp     INTEGER NOT NULL,
            expiry_date         TEXT    NOT NULL,
            nifty_spot          REAL    NOT NULL,
            option_type         TEXT    NOT NULL,
            strike              INTEGER NOT NULL,
            entry_price         REAL    NOT NULL,
            exit_price          REAL,
            exit_timestamp      INTEGER,
            pnl_points          REAL,
            pnl_pct             REAL,
            pnl_inr             REAL,
            exit_reason         TEXT,
            allocated_risk_inr  REAL,
            status              TEXT    NOT NULL
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS gate_deferred_shadows (
            id                          INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp                   INTEGER NOT NULL,
            trade_date                  TEXT    NOT NULL,
            nifty_spot                  REAL    NOT NULL,
            gate_status                 TEXT    NOT NULL,
            defer_reason                TEXT,
            iv_slope                    REAL,
            vwap_distance               REAL,
            adx_14                      REAL,
            opening_range               REAL,
            hypothetical_call_strike    INTEGER NOT NULL,
            hypothetical_put_strike     INTEGER NOT NULL,
            hypothetical_call_ltp       REAL,
            hypothetical_put_ltp        REAL,
            selection_mode              TEXT,
            composite_direction_score   REAL,
            directional_bias            TEXT,
            target_call_delta           REAL,
            target_put_delta            REAL,
            atm_straddle_ratio          REAL,
            overnight_gap_pct           REAL
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS timing_shadow_entries (
            id                          INTEGER PRIMARY KEY AUTOINCREMENT,
            cycle_id                    TEXT    NOT NULL,
            trade_date                  TEXT    NOT NULL,
            variant                     TEXT    NOT NULL,
            call_strike                 INTEGER NOT NULL,
            put_strike                  INTEGER NOT NULL,
            call_entry_time             TEXT    NOT NULL,
            call_entry_price            REAL    NOT NULL,
            call_entry_ts               INTEGER NOT NULL,
            put_entry_time              TEXT    NOT NULL,
            put_entry_price             REAL    NOT NULL,
            put_entry_ts                INTEGER NOT NULL,
            combined_entry_price        REAL    NOT NULL,
            spot_at_call_entry          REAL,
            spot_at_put_entry           REAL,
            nifty_spot_entry            REAL,
            moneyness                   TEXT    DEFAULT 'ITM',
            created_at                  INTEGER NOT NULL,
            UNIQUE(cycle_id, variant)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS pivot_shadow_events (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            cycle_id            TEXT    NOT NULL,
            track               TEXT    NOT NULL,
            trade_date          TEXT    NOT NULL,
            timestamp           INTEGER NOT NULL,
            leg                 TEXT    NOT NULL,
            zone                TEXT,
            spot                REAL,
            option_peak         REAL    NOT NULL,
            option_ltp          REAL    NOT NULL,
            live_trail_stop     REAL,
            shadow_trail_stop   REAL    NOT NULL,
            delta_points        REAL,
            shadow_exit_price   REAL    NOT NULL,
            shadow_realized_pnl REAL    NOT NULL,
            live_fsm_status     TEXT    NOT NULL,
            exit_reason         TEXT,
            created_at          INTEGER NOT NULL,
            UNIQUE(cycle_id, leg, timestamp)
        )
    """)

    # Migrate gate_deferred_shadows table if columns are missing
    cur.execute("PRAGMA table_info(gate_deferred_shadows)")
    shadow_cols = {row[1] for row in cur.fetchall()}
    for col_name, col_type in [
        ("composite_direction_score", "REAL"),
        ("directional_bias", "TEXT"),
        ("target_call_delta", "REAL"),
        ("target_put_delta", "REAL"),
        ("atm_straddle_ratio", "REAL"),
        ("overnight_gap_pct", "REAL"),
    ]:
        if col_name not in shadow_cols:
            cur.execute(f"ALTER TABLE gate_deferred_shadows ADD COLUMN {col_name} {col_type}")

    # Migrate buy snapshot table if columns are missing
    cur.execute("PRAGMA table_info(strategy_buy_snapshots)")
    snapshot_cols = {row[1] for row in cur.fetchall()}
    for col_name, col_type in [
        ("static_call_strike", "INTEGER"),
        ("static_put_strike", "INTEGER"),
        ("selection_mode", "TEXT"),
        ("selection_rationale", "TEXT"),
        ("composite_direction_score", "REAL"),
        ("directional_bias", "TEXT"),
        ("target_call_delta", "REAL"),
        ("target_put_delta", "REAL"),
        ("entry_spot", "REAL"),
        ("moneyness", "TEXT DEFAULT 'OTM'"),
        ("spread_width", "INTEGER DEFAULT 0"),
        ("call_intrinsic", "REAL DEFAULT 0.0"),
        ("call_extrinsic", "REAL DEFAULT 0.0"),
        ("put_intrinsic", "REAL DEFAULT 0.0"),
        ("put_extrinsic", "REAL DEFAULT 0.0"),
        ("total_intrinsic", "REAL DEFAULT 0.0"),
        ("total_extrinsic", "REAL DEFAULT 0.0"),
    ]:
        if col_name not in snapshot_cols:
            cur.execute(f"ALTER TABLE strategy_buy_snapshots ADD COLUMN {col_name} {col_type}")

    # Backfill moneyness by actual strike geometry for existing rows (idempotent across ITM, ATM, OTM)
    cur.execute("""
        UPDATE strategy_buy_snapshots 
        SET moneyness = CASE 
            WHEN put_strike = call_strike THEN 'ATM'
            WHEN put_strike > call_strike THEN 'ITM'
            ELSE 'OTM'
        END
        WHERE put_strike IS NOT NULL AND call_strike IS NOT NULL
          AND (
            moneyness IS NULL 
            OR moneyness = '' 
            OR moneyness != CASE 
                WHEN put_strike = call_strike THEN 'ATM'
                WHEN put_strike > call_strike THEN 'ITM'
                ELSE 'OTM'
            END
          )
    """)

    conn.commit()
    conn.close()
    logger.info("Database initialised: %s", db_path)


def insert_gamma_sniper_trade(db_path: str, trade: dict) -> None:
    """Insert a Monday Gamma Sniper trade record into the database."""
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("PRAGMA table_info(gamma_sniper_trades)")
    cols = {row[1] for row in cur.fetchall()}
    ins = {k: v for k, v in trade.items() if k in cols}
    col_names = ", ".join(ins.keys())
    placeholders = ", ".join("?" for _ in ins)
    cur.execute(
        f"INSERT INTO gamma_sniper_trades ({col_names}) VALUES ({placeholders})",
        tuple(ins.values())
    )
    conn.commit()
    conn.close()


def update_gamma_sniper_trade(db_path: str, trade_id: int, update_dict: dict) -> None:
    """Update an existing gamma sniper trade in SQLite."""
    if not os.path.exists(db_path):
        return
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("PRAGMA table_info(gamma_sniper_trades)")
    cols = {row[1] for row in cur.fetchall()}
    valid_updates = {k: v for k, v in update_dict.items() if k in cols}
    if not valid_updates:
        conn.close()
        return
    set_clause = ", ".join(f"{k} = ?" for k in valid_updates)
    vals = list(valid_updates.values()) + [trade_id]
    cur.execute(f"UPDATE gamma_sniper_trades SET {set_clause} WHERE id = ?", vals)
    conn.commit()
    conn.close()


def insert_gate_deferred_shadow(db_path: str, shadow_record: dict) -> None:
    """Insert a counterfactual shadow record when Smart Entry Gate defers execution."""
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("PRAGMA table_info(gate_deferred_shadows)")
    cols = {row[1] for row in cur.fetchall()}
    ins = {k: v for k, v in shadow_record.items() if k in cols}
    col_names = ", ".join(ins.keys())
    placeholders = ", ".join("?" for _ in ins)
    cur.execute(
        f"INSERT INTO gate_deferred_shadows ({col_names}) VALUES ({placeholders})",
        tuple(ins.values())
    )
    conn.commit()
    conn.close()
    logger.info("Inserted gate deferred shadow record into %s", db_path)


def insert_timing_shadow_entry(db_path: str, shadow_record: dict) -> None:
    """Insert or update a counterfactual timing shadow record (delayed/staggered entries)."""
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("PRAGMA table_info(timing_shadow_entries)")
    cols = {row[1] for row in cur.fetchall()}
    ins = {k: v for k, v in shadow_record.items() if k in cols}
    col_names = ", ".join(ins.keys())
    placeholders = ", ".join("?" for _ in ins)
    cur.execute(
        f"INSERT OR REPLACE INTO timing_shadow_entries ({col_names}) VALUES ({placeholders})",
        tuple(ins.values())
    )
    conn.commit()
    conn.close()
    logger.info("Recorded timing shadow entry [%s] for cycle %s", shadow_record.get("variant"), shadow_record.get("cycle_id"))


def get_timing_shadow_entries(db_path: str, cycle_id: Optional[str] = None) -> list:
    """Retrieve timing shadow entry records from a weekly database."""
    if not os.path.exists(db_path):
        return []
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    try:
        if cycle_id:
            cur.execute("SELECT * FROM timing_shadow_entries WHERE cycle_id = ? ORDER BY id ASC", (cycle_id,))
        else:
            cur.execute("SELECT * FROM timing_shadow_entries ORDER BY id ASC")
        return [dict(r) for r in cur.fetchall()]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()




def insert_pivot_shadow_event(db_path: str, event_record: dict) -> None:
    """Insert a counterfactual pivot shadow exit event into append-only cycle storage."""
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    init_db(db_path)
    cur.execute("PRAGMA table_info(pivot_shadow_events)")
    cols = {row[1] for row in cur.fetchall()}
    ins = {k: v for k, v in event_record.items() if k in cols}
    if "created_at" not in ins:
        ins["created_at"] = int(datetime.now(timezone.utc).timestamp())
    col_names = ", ".join(ins.keys())
    placeholders = ", ".join("?" for _ in ins)
    cur.execute(
        f"INSERT OR REPLACE INTO pivot_shadow_events ({col_names}) VALUES ({placeholders})",
        tuple(ins.values())
    )
    conn.commit()
    conn.close()
    logger.info(
        "Recorded pivot shadow exit event [%s] for cycle %s (P&L: %s pts)",
        event_record.get("leg"), event_record.get("cycle_id"), event_record.get("shadow_realized_pnl")
    )


def get_pivot_shadow_events(db_path: str, cycle_id: Optional[str] = None) -> list:
    """Retrieve counterfactual pivot shadow exit events from database."""
    if not os.path.exists(db_path):
        return []
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    try:
        if cycle_id:
            cur.execute("SELECT * FROM pivot_shadow_events WHERE cycle_id = ? ORDER BY id ASC", (cycle_id,))
        else:
            cur.execute("SELECT * FROM pivot_shadow_events ORDER BY id ASC")
        return [dict(r) for r in cur.fetchall()]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def get_gamma_sniper_trades(db_path: str) -> list:
    """Retrieve all gamma sniper trade records from a weekly database."""
    if not os.path.exists(db_path):
        return []
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    try:
        cur.execute("SELECT * FROM gamma_sniper_trades ORDER BY trade_timestamp ASC")
        return [dict(r) for r in cur.fetchall()]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()



def insert_record(db_path: str, record: dict) -> None:
    """
    Insert one hourly collection record into the weekly SQLite database.

    Dynamically matches keys in ``record`` to available table columns,
    guaranteeing seamless compatibility for both base and FSM columns.

    Args:
        db_path:  Path to the weekly ``.db`` file.
        record:   Dictionary with keys matching ``strategy_hourly_data`` columns.
                  Unavailable values should be ``None`` (stored as NULL).
    """
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("PRAGMA table_info(strategy_hourly_data)")
    table_cols = [row[1] for row in cur.fetchall()]

    insert_cols = [col for col in table_cols if col in record and col != "id"]
    placeholders = ["?"] * len(insert_cols)
    values = [record[col] for col in insert_cols]

    query = f"INSERT INTO strategy_hourly_data ({', '.join(insert_cols)}) VALUES ({', '.join(placeholders)})"
    cur.execute(query, values)
    conn.commit()
    conn.close()


def insert_buy_snapshot(db_path: str, snapshot: dict) -> None:
    """
    Persist a Tuesday buy-price snapshot to the historical SQLite table.

    Uses ``INSERT OR REPLACE`` so re-running on the same Tuesday is idempotent.
    Dynamically maps available columns to persist all base, moneyness, and Greek attributes.
    """
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("PRAGMA table_info(strategy_buy_snapshots)")
    table_cols = [row[1] for row in cur.fetchall()]

    data = dict(snapshot)
    if "strategy_name" not in data:
        data["strategy_name"] = STRATEGY_NAME
    if "captured_at" not in data:
        data["captured_at"] = int(datetime.now(timezone.utc).timestamp())

    insert_cols = [col for col in table_cols if col in data]
    placeholders = ["?"] * len(insert_cols)
    values = [data[col] for col in insert_cols]

    query = f"INSERT OR REPLACE INTO strategy_buy_snapshots ({', '.join(insert_cols)}) VALUES ({', '.join(placeholders)})"
    cur.execute(query, values)
    conn.commit()
    conn.close()



# ---------------------------------------------------------------------------
# JSON snapshot helpers (active week convenience file)
# ---------------------------------------------------------------------------

def _atomic_write_json(file_path: str, data: dict) -> None:
    """
    Write JSON data to a unique temporary file and atomically replace the target file.

    Guarantees reader processes (collector, inference runner, peak monitor)
    never read half-written JSON files during concurrent updates, and each
    writer process writes to an isolated temp file to prevent collisions.
    """
    tmp_path = f"{file_path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp_path, file_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def save_active_snapshot(snapshot: dict, filepath: Optional[str] = None) -> None:
    """
    Write the active week's buy prices to the JSON snapshot file.

    Also archives the previous snapshot if it exists, naming it
    after the **old** week's start date (so the archive name
    reflects the week it came from, not the new week).
    """
    target_file = filepath or ACTIVE_SNAPSHOT_FILE
    _ensure_dir(os.path.dirname(target_file))

    # Archive the existing snapshot before overwriting, using the
    # OLD snapshot's week_start_date so the name is meaningful.
    if os.path.exists(target_file):
        try:
            old_snapshot = load_active_snapshot(filepath=target_file)
            suffix = old_snapshot.get("week_start_date", "old")
        except (json.JSONDecodeError, OSError):
            suffix = "old"
        archive_name = target_file.replace(".json", f"_{suffix}.json")
        try:
            os.rename(target_file, archive_name)
            logger.info("Archived previous snapshot to %s", archive_name)
        except OSError as exc:
            logger.warning("Failed to archive snapshot: %s", exc)

    if "status" not in snapshot:
        snapshot["status"] = "ongoing"

    _atomic_write_json(target_file, snapshot)
    logger.info("Active buy snapshot saved: %s", target_file)


def load_active_snapshot(filepath: Optional[str] = None) -> dict:
    """
    Load the currently active week's buy-price JSON snapshot.

    Returns:
        Snapshot dict or empty dict if the file does not exist.
    """
    target_file = filepath or ACTIVE_SNAPSHOT_FILE
    if not os.path.exists(target_file):
        logger.info("No active snapshot found at %s", target_file)
        return {}
    with open(target_file, "r", encoding="utf-8") as fh:
        return json.load(fh)


def mark_active_cycle_closed(filepath: Optional[str] = None) -> bool:
    """
    Mark the active cycle in current_week_buy.json (or specified snapshot file) as 'closed'.
    
    Provides an explicit lifecycle flag so downstream inference runners
    and health validators know the weekly strategy has concluded.
    """
    target_file = filepath or ACTIVE_SNAPSHOT_FILE
    snapshot = load_active_snapshot(filepath=target_file)
    if not snapshot:
        return False
    snapshot["status"] = "closed"
    snapshot["closed_at"] = int(datetime.now(timezone.utc).timestamp())
    _atomic_write_json(target_file, snapshot)
    logger.info("Marked active strategy cycle %s as CLOSED in %s", snapshot.get("cycle_id"), target_file)
    return True


def update_active_fsm_state(fsm_dict: dict, filepath: Optional[str] = None) -> bool:
    """
    Update or initialize the alpha_fsm section of current_week_buy.json (or specified snapshot file) in-place.
    
    Guarantees that Decoupled Leg state, trailing stops, and realized gains
    persist across 30-minute cron executions without disturbing base snapshot fields.
    Also syncs alpha_fsm and pivot_shadow to active_strategies.json for downstream unified readers.
    """
    target_file = filepath or ACTIVE_SNAPSHOT_FILE
    snapshot = load_active_snapshot(filepath=target_file)
    if not snapshot:
        return False
    snapshot["alpha_fsm"] = fsm_dict
    if "pivot_shadow" in fsm_dict:
        snapshot["pivot_shadow"] = fsm_dict["pivot_shadow"]
    _atomic_write_json(target_file, snapshot)

    # Sync to active_strategies.json for downstream consumers (Hermes / MongoDB / unified store)
    try:
        from common.unified_strategy_store import (
            load_active_strategies,
            save_active_strategies,
            strategy_lock,
            ACTIVE_STRATEGIES_JSON,
        )
        target_active = ACTIVE_STRATEGIES_JSON
        track_name = "3day_strategy" if (filepath and "thursday" in str(filepath).lower()) else "5day_strategy"
        with strategy_lock(target_active):
            active = load_active_strategies(filepath=target_active)
            if active and track_name in active:
                active[track_name]["alpha_fsm"] = fsm_dict
                if "pivot_shadow" in fsm_dict:
                    active[track_name]["pivot_shadow"] = fsm_dict["pivot_shadow"]
                save_active_strategies(active, filepath=target_active)
    except Exception as e_active_sync:
        logger.debug("Failed to sync fsm/pivot_shadow to active_strategies.json: %s", e_active_sync)

    return True


def update_active_peak_state(peak_data: dict, filepath: Optional[str] = None) -> bool:
    """
    Update the peak_profit section of current_week_buy.json (or specified snapshot file) in-place atomically.

    Guarantees that high-water mark metrics, notification timestamps,
    and daily alert counters persist across 15-minute monitor executions
    without triggering file archive renaming or altering SQLite schema.
    """
    target_file = filepath or ACTIVE_SNAPSHOT_FILE
    snapshot = load_active_snapshot(filepath=target_file)
    if not snapshot:
        return False

    # Prevent stamping an old cycle's peak onto a new cycle if a rollover occurred
    expected_cycle = peak_data.get("cycle_id")
    if expected_cycle and snapshot.get("cycle_id") and snapshot.get("cycle_id") != expected_cycle:
        logger.warning(
            "Cycle ID mismatch in update_active_peak_state: snapshot has %s, peak_data has %s. Skipping update.",
            snapshot.get("cycle_id"), expected_cycle
        )
        return False

    snapshot["peak_profit"] = peak_data
    _atomic_write_json(target_file, snapshot)
    return True


def _sync_fields_to_active_strategies(fields: dict, filepath: Optional[str] = None) -> None:
    """Best-effort sync of snapshot tracking fields into active_strategies.json."""
    try:
        from common.unified_strategy_store import (
            load_active_strategies,
            save_active_strategies,
            strategy_lock,
            ACTIVE_STRATEGIES_JSON,
        )
        target_active = ACTIVE_STRATEGIES_JSON
        track_name = "3day_strategy" if (filepath and "thursday" in str(filepath).lower()) else "5day_strategy"
        with strategy_lock(target_active):
            active = load_active_strategies(filepath=target_active)
            if active and track_name in active:
                active[track_name].update(fields)
                save_active_strategies(active, filepath=target_active)
    except Exception as exc:
        logger.debug("Failed to sync %s to active_strategies.json: %s", list(fields.keys()), exc)


def _normalize_live_leg_key(leg: str) -> str:
    """Normalize leg identifier to 'call_leg' or 'put_leg'."""
    val = str(leg or "").strip().lower()
    if val in ("call", "ce", "call_leg"):
        return "call_leg"
    if val in ("put", "pe", "put_leg"):
        return "put_leg"
    raise ValueError(f"Invalid option leg '{leg}'; expected CE/CALL or PE/PUT.")


def init_live_execution_state(entry_status: str, broker: Optional[str] = None) -> dict:
    """Initialize separated live broker execution ledger alongside alpha_fsm.

    For ``PAPER_ENTRY`` or paper/simulation brokers, both legs initialize with
    ``status='PAPER_ONLY'`` so live order placement/reconciliation is structurally
    impossible while paper strategy evaluation runs continuously.
    """
    status_norm = str(entry_status or "").upper().strip()
    broker_norm = str(broker or "").lower().strip()
    is_paper = status_norm == "PAPER_ENTRY" or broker_norm in ("paper", "simulation", "none", "")
    entry_mode = "PAPER" if is_paper else "LIVE"
    leg_status = "PAPER_ONLY" if is_paper else "OPEN"
    now_ts = int(datetime.now(timezone.utc).timestamp())

    def _empty_leg() -> dict:
        return {
            "status": leg_status,
            "exit_price": None,
            "exit_ts": None,
            "exit_qty": None,
            "exit_order_id": None,
            "exit_reason": "",
            "source": "",
        }

    return {
        "entry_mode": entry_mode,
        "broker": broker_norm or ("paper" if is_paper else ""),
        "call_leg": _empty_leg(),
        "put_leg": _empty_leg(),
        "updated_ts": now_ts,
    }


def get_live_execution_state(snapshot: Optional[dict], fallback: Optional[dict] = None) -> dict:
    """Return normalized live_execution ledger with backward-compatible fallback.

    Reads ``snapshot['live_execution']`` when present, else checks
    ``fallback['live_execution']``, and otherwise lazily synthesizes a view
    from ``entry_status``, ``broker``, ``manual_exits``, and legacy
    ``MANUAL_CLOSED`` entries in ``alpha_fsm``.
    """
    snap = snapshot if isinstance(snapshot, dict) else {}
    fb = fallback if isinstance(fallback, dict) else {}
    existing = snap.get("live_execution")
    if not isinstance(existing, dict) and isinstance(fb.get("live_execution"), dict):
        existing = fb.get("live_execution")

    merged_meta = fb if not snap else snap
    entry_status = str(
        merged_meta.get("entry_status") or fb.get("entry_status") or ""
    ).upper().strip()
    broker = str(
        merged_meta.get("broker") or fb.get("broker") or ""
    ).lower().strip()

    if isinstance(existing, dict) and ("call_leg" in existing or "put_leg" in existing):
        base = init_live_execution_state(
            entry_status="PAPER_ENTRY" if existing.get("entry_mode") == "PAPER" else (entry_status or "FILLED"),
            broker=existing.get("broker") or broker or None,
        )
        base["entry_mode"] = existing.get("entry_mode") or base["entry_mode"]
        if existing.get("broker"):
            base["broker"] = str(existing["broker"]).lower().strip()
        for leg_key in ("call_leg", "put_leg"):
            if isinstance(existing.get(leg_key), dict):
                base[leg_key].update(existing[leg_key])
        if existing.get("updated_ts"):
            base["updated_ts"] = existing["updated_ts"]
        return base

    # Backward-compatible lazy synthesis for pre-migration cycles/records.
    is_paper = entry_status == "PAPER_ENTRY" or broker in ("paper", "simulation")
    if not entry_status and not broker:
        is_paper = True
    synth = init_live_execution_state(
        entry_status="PAPER_ENTRY" if is_paper else "FILLED",
        broker=broker or ("paper" if is_paper else ""),
    )
    if is_paper:
        return synth

    alpha_fsm = snap.get("alpha_fsm") or fb.get("alpha_fsm") or {}
    manual_exits = fb.get("manual_exits") or snap.get("manual_exits") or {}
    for opt_code, leg_key in (("CE", "call_leg"), ("PE", "put_leg")):
        fsm_leg = alpha_fsm.get(leg_key) if isinstance(alpha_fsm, dict) else {}
        fsm_status = str((fsm_leg or {}).get("status") or "").upper().strip()
        manual_info = manual_exits.get(opt_code) if isinstance(manual_exits, dict) else None
        if fsm_status == "MANUAL_CLOSED" or isinstance(manual_info, dict):
            src_info = manual_info if isinstance(manual_info, dict) else fsm_leg
            synth[leg_key].update({
                "status": "MANUAL_CLOSED",
                "exit_price": src_info.get("exit_price"),
                "exit_ts": src_info.get("exit_ts") or src_info.get("recorded_ts"),
                "exit_qty": src_info.get("exit_qty"),
                "exit_reason": src_info.get("exit_reason") or "Legacy MANUAL_CLOSED",
                "source": "legacy_migration",
            })
        elif fsm_status == "PROFIT_TARGET_CLOSED":
            synth[leg_key].update({
                "status": "BOT_CLOSED",
                "exit_price": (fsm_leg or {}).get("exit_price"),
                "exit_ts": (fsm_leg or {}).get("exit_ts"),
                "exit_reason": (fsm_leg or {}).get("exit_reason") or "PROFIT_TARGET_CLOSED",
                "source": "legacy_migration",
            })
    return synth


def is_live_leg_open(snapshot: Optional[dict], leg: str, fallback: Optional[dict] = None) -> bool:
    """Return True strictly when entry is LIVE and the given leg is still OPEN."""
    leg_key = _normalize_live_leg_key(leg)
    live_exec = get_live_execution_state(snapshot, fallback=fallback)
    return (
        str(live_exec.get("entry_mode") or "").upper() == "LIVE"
        and str((live_exec.get(leg_key) or {}).get("status") or "").upper() == "OPEN"
    )


def update_live_execution_state(
    filepath: Optional[str],
    leg: str,
    status: str,
    exit_price: Optional[float] = None,
    exit_ts: Optional[int] = None,
    exit_qty: Optional[int] = None,
    exit_order_id: Optional[str] = None,
    exit_reason: str = "",
    source: str = "",
    cycle_id: Optional[str] = None,
    broker: Optional[str] = None,
) -> Optional[dict]:
    """Update a single leg in snapshot['live_execution'] and sync to active_strategies.json."""
    target_file = filepath or ACTIVE_SNAPSHOT_FILE
    snapshot = load_active_snapshot(filepath=target_file)
    if not snapshot:
        return None
    if cycle_id and snapshot.get("cycle_id") and snapshot.get("cycle_id") != cycle_id:
        logger.warning(
            "Cycle ID mismatch in update_live_execution_state: snapshot has %s, expected %s. Skipping.",
            snapshot.get("cycle_id"),
            cycle_id,
        )
        return None

    leg_key = _normalize_live_leg_key(leg)
    live_exec = get_live_execution_state(
        snapshot,
        fallback={"broker": broker} if broker else None,
    )
    if broker and not live_exec.get("broker"):
        live_exec["broker"] = str(broker).lower().strip()
    now_ts = int(datetime.now(timezone.utc).timestamp())
    leg_entry = live_exec.setdefault(leg_key, {})
    leg_entry["status"] = str(status).upper().strip()
    if exit_price is not None:
        leg_entry["exit_price"] = round(float(exit_price), 2)
    if exit_ts is not None:
        leg_entry["exit_ts"] = int(exit_ts)
    if exit_qty is not None:
        leg_entry["exit_qty"] = int(exit_qty)
    if exit_order_id is not None:
        leg_entry["exit_order_id"] = str(exit_order_id)
    if exit_reason:
        leg_entry["exit_reason"] = str(exit_reason)
    if source:
        leg_entry["source"] = str(source)
    live_exec["updated_ts"] = now_ts

    snapshot["live_execution"] = live_exec
    _atomic_write_json(target_file, snapshot)
    _sync_fields_to_active_strategies({"live_execution": live_exec}, filepath=target_file)
    return live_exec


def record_paper_target_exit(
    filepath: Optional[str] = None,
    *,
    target_hit: bool = True,
    hit_ts: Optional[int] = None,
    time_ist: Optional[str] = None,
    call_price: Optional[float] = None,
    put_price: Optional[float] = None,
    pnl_pts: Optional[float] = None,
    pnl_pct: Optional[float] = None,
    pnl_inr: Optional[float] = None,
    trigger_rule: Optional[str] = None,
    cycle_id: Optional[str] = None,
    preserve_first_hit: bool = True,
) -> bool:
    """Record pure strategy 20% / opening-window profit target exit on the snapshot.

    Keeps ``snapshot['status']`` untouched (ongoing through Monday expiry) and leaves
    ``alpha_fsm`` strictly intact so Alpha FSM and collectors continue recording
    full-week paper P&L metrics.
    """
    target_file = filepath or ACTIVE_SNAPSHOT_FILE
    snapshot = load_active_snapshot(filepath=target_file)
    if not snapshot:
        return False

    if cycle_id and snapshot.get("cycle_id") and snapshot.get("cycle_id") != cycle_id:
        logger.warning(
            "Cycle ID mismatch in record_paper_target_exit: snapshot has %s, expected %s. Skipping.",
            snapshot.get("cycle_id"),
            cycle_id,
        )
        return False

    existing = snapshot.get("paper_target_exit")
    if preserve_first_hit and isinstance(existing, dict) and existing.get("target_hit"):
        return True

    ts_val = int(hit_ts or datetime.now(timezone.utc).timestamp())
    if not time_ist:
        from zoneinfo import ZoneInfo
        time_ist = datetime.fromtimestamp(ts_val, tz=timezone.utc).astimezone(
            ZoneInfo("Asia/Kolkata")
        ).strftime("%Y-%m-%d %H:%M:%S IST")

    payload = {
        "target_hit": bool(target_hit),
        "hit_ts": ts_val,
        "time_ist": str(time_ist),
        "call_price": round(float(call_price), 2) if call_price is not None else None,
        "put_price": round(float(put_price), 2) if put_price is not None else None,
        "pnl_pts": round(float(pnl_pts), 2) if pnl_pts is not None else None,
        "pnl_pct": round(float(pnl_pct), 2) if pnl_pct is not None else None,
        "pnl_inr": round(float(pnl_inr), 2) if pnl_inr is not None else None,
        "trigger_rule": str(trigger_rule or "PROFIT_TARGET_20PCT"),
    }
    snapshot["paper_target_exit"] = payload
    _atomic_write_json(target_file, snapshot)
    _sync_fields_to_active_strategies({"paper_target_exit": payload}, filepath=target_file)
    return True


def update_snapshot_for_profit_target_exit(
    filepath: Optional[str] = None,
    call_exit_price: Optional[float] = None,
    put_exit_price: Optional[float] = None,
    cycle_id: Optional[str] = None,
    *,
    mark_cycle_closed: bool = False,
    update_alpha_fsm: bool = False,
    update_live_execution: bool = False,
    trigger_rule: str = "PROFIT_TARGET_20PCT",
) -> bool:
    """
    Record automated 20% strangle profit target exit on the active snapshot.

    Always records ``paper_target_exit`` for pure strategy P&L continuity.
    By default preserves ``snapshot['status']`` (ongoing through Monday expiry) and
    preserves ``alpha_fsm`` unless explicitly requested, ensuring paper trading and
    collectors do not terminate mid-week.
    """
    target_file = filepath or ACTIVE_SNAPSHOT_FILE
    snapshot = load_active_snapshot(filepath=target_file)
    if not snapshot:
        return False

    expected_cycle = cycle_id or snapshot.get("cycle_id")
    if cycle_id and snapshot.get("cycle_id") and snapshot.get("cycle_id") != cycle_id:
        logger.warning(
            "Cycle ID mismatch in update_snapshot_for_profit_target_exit: snapshot has %s, expected %s. Skipping.",
            snapshot.get("cycle_id"), cycle_id
        )
        return False

    call_buy = (snapshot.get("alpha_fsm") or {}).get("call_leg", {}).get("buy_price") or snapshot.get("call_buy_price")
    put_buy = (snapshot.get("alpha_fsm") or {}).get("put_leg", {}).get("buy_price") or snapshot.get("put_buy_price")

    c_pnl = round(float(call_exit_price) - float(call_buy), 2) if (call_exit_price is not None and call_buy is not None) else 0.0
    p_pnl = round(float(put_exit_price) - float(put_buy), 2) if (put_exit_price is not None and put_buy is not None) else 0.0
    total_pnl = round(c_pnl + p_pnl, 2)
    cost = float(call_buy or 0.0) + float(put_buy or 0.0)
    roi_pct = round((total_pnl / cost) * 100.0, 2) if cost > 0 else 0.0

    record_paper_target_exit(
        filepath=target_file,
        target_hit=True,
        call_price=call_exit_price,
        put_price=put_exit_price,
        pnl_pts=total_pnl,
        pnl_pct=roi_pct,
        trigger_rule=trigger_rule,
        cycle_id=cycle_id,
    )
    snapshot = load_active_snapshot(filepath=target_file)

    if update_alpha_fsm:
        alpha_fsm = snapshot.setdefault("alpha_fsm", {})
        call_leg = alpha_fsm.setdefault("call_leg", {})
        put_leg = alpha_fsm.setdefault("put_leg", {})
        call_leg["status"] = "PROFIT_TARGET_CLOSED"
        if call_exit_price is not None:
            call_leg["exit_price"] = round(float(call_exit_price), 2)
            if call_buy is not None:
                call_leg["realized_pnl"] = c_pnl
        put_leg["status"] = "PROFIT_TARGET_CLOSED"
        if put_exit_price is not None:
            put_leg["exit_price"] = round(float(put_exit_price), 2)
            if put_buy is not None:
                put_leg["realized_pnl"] = p_pnl
        alpha_fsm["state"] = "FLAT"
        alpha_fsm["realized_pnl_pts"] = total_pnl
        alpha_fsm["unrealized_pnl_pts"] = 0.0
        alpha_fsm["total_gainloss"] = total_pnl
        if cost > 0:
            alpha_fsm["roi_pct"] = roi_pct

    if update_live_execution:
        live_exec = get_live_execution_state(snapshot)
        now_ts = int(datetime.now(timezone.utc).timestamp())
        if str(live_exec.get("entry_mode") or "").upper() == "LIVE":
            for leg_key, price in (("call_leg", call_exit_price), ("put_leg", put_exit_price)):
                if str((live_exec.get(leg_key) or {}).get("status") or "").upper() == "OPEN":
                    live_exec[leg_key]["status"] = "BOT_CLOSED"
                    if price is not None:
                        live_exec[leg_key]["exit_price"] = round(float(price), 2)
                    live_exec[leg_key]["exit_ts"] = now_ts
                    live_exec[leg_key]["exit_reason"] = trigger_rule
                    live_exec[leg_key]["source"] = "profit_target_exit"
            live_exec["updated_ts"] = now_ts
            snapshot["live_execution"] = live_exec
            _sync_fields_to_active_strategies({"live_execution": live_exec}, filepath=target_file)

    if mark_cycle_closed:
        snapshot["status"] = "closed"
        snapshot["closed_at"] = int(datetime.now(timezone.utc).timestamp())
        snapshot["close_reason"] = trigger_rule

    _atomic_write_json(target_file, snapshot)
    logger.info(
        "Updated snapshot %s for cycle %s: paper_target_exit recorded (call_exit=%s, put_exit=%s, closed=%s)",
        target_file, expected_cycle, call_exit_price, put_exit_price, mark_cycle_closed,
    )
    return True


# ---------------------------------------------------------------------------
# Cycle ID generator
# ---------------------------------------------------------------------------

def generate_cycle_id(start_date_str: str) -> str:
    """
    Generate a unique cycle identifier for the weekly/Tuesday strategy.

    Mirrors the Thursday track format (e.g. CYCLE-THU-YYYYMMDD) for consistency:
    ``"CYCLE-TUE-YYYYMMDD"``.

    Args:
        start_date_str:  Week start date as ``"YYYYMMDD"``.

    Returns:
        String like ``"CYCLE-TUE-20261027"``.
    """
    return f"CYCLE-TUE-{start_date_str}"
