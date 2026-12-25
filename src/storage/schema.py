"""Normalized SQLite WAL schema for FocusScan telemetry, fault events, and DTC snapshots."""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_VERSION = 1

_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS sessions (
        session_id TEXT PRIMARY KEY,
        started_at_utc_ms INTEGER NOT NULL,
        started_at_mono_ms INTEGER NOT NULL,
        ended_at_utc_ms INTEGER,
        vehicle_profile TEXT NOT NULL,
        adapter_info TEXT NOT NULL DEFAULT '',
        transport_type TEXT NOT NULL,
        ecu_trans_address TEXT NOT NULL DEFAULT '',
        polling_profile TEXT NOT NULL,
        notes TEXT NOT NULL DEFAULT '',
        schema_version INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS samples (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
        ts_mono_ms INTEGER NOT NULL,
        ts_utc_ms INTEGER NOT NULL,
        rpm REAL,
        vss_kmh REAL,
        tps_pct REAL,
        load_pct REAL,
        gear_cmd INTEGER,
        rpm_vss_ratio REAL,
        tft_c REAL,
        ect_c REAL,
        tss_rpm REAL,
        oss_rpm REAL,
        epc_kpa REAL,
        solenoids_mask INTEGER,
        extra_json TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        event_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
        ts_mono_ms INTEGER NOT NULL,
        ts_utc_ms INTEGER NOT NULL,
        event_type TEXT NOT NULL,
        label TEXT NOT NULL,
        source TEXT NOT NULL,
        notes TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS dtc_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
        event_id TEXT REFERENCES events(event_id) ON DELETE SET NULL,
        ts_mono_ms INTEGER NOT NULL,
        ts_utc_ms INTEGER NOT NULL,
        trigger TEXT NOT NULL,
        ecu_address TEXT NOT NULL,
        service TEXT NOT NULL,
        code TEXT NOT NULL,
        status_byte INTEGER,
        raw_hex TEXT NOT NULL DEFAULT '',
        description TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_samples_session_mono ON samples(session_id, ts_mono_ms)",
    "CREATE INDEX IF NOT EXISTS idx_events_session_mono ON events(session_id, ts_mono_ms)",
    "CREATE INDEX IF NOT EXISTS idx_dtc_session_mono ON dtc_snapshots(session_id, ts_mono_ms)",
    "CREATE INDEX IF NOT EXISTS idx_dtc_event_id ON dtc_snapshots(event_id)",
)


def open_wal_connection(db_path: Path | str) -> sqlite3.Connection:
    """Open SQLite connection configured with WAL mode and crash-safe PRAGMAs."""
    path = Path(db_path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def open_readonly_connection(db_path: Path | str) -> sqlite3.Connection:
    """Open an existing SQLite database in read-only mode without mutating or creating files."""
    path = Path(db_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"Base de datos SQLite no encontrada: {path}")
    uri = f"{path.resolve().as_uri()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA query_only=ON;")
        # Trigger lightweight schema probe to detect read-only directory WAL-shm failure
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1;").fetchone()
        return conn
    except sqlite3.OperationalError:
        # Fallback for read-only mounted media where SQLite cannot create -shm files
        imm_uri = f"{path.resolve().as_uri()}?mode=ro&immutable=1"
        conn = sqlite3.connect(imm_uri, uri=True, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON;")
        return conn


def initialize_database(conn: sqlite3.Connection) -> None:
    """Create normalized FocusScan tables and indexes if they do not exist."""
    conn.execute("BEGIN")
    try:
        for stmt in _DDL_STATEMENTS:
            conn.execute(stmt)
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
