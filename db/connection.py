"""SQLite connection helpers for the MedGuard hybrid medicine database.

Uses only the Python standard library (sqlite3).
"""
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

DB_DIR = Path(__file__).resolve().parent
APP_DIR = DB_DIR.parent
SCHEMA_PATH = DB_DIR / "schema.sql"
DEFAULT_DB_PATH = APP_DIR / "medguard.db"

BUSY_TIMEOUT_MS = 5000
SCHEMA_VERSION = 2

# Columns added after the first schema version. Existing databases get them
# with ALTER TABLE so their data stays in place.
_ADDED_COLUMNS = {
    "products": [
        ("generic_name", "TEXT"),
        ("product_category", "TEXT NOT NULL DEFAULT 'unknown'"),
        ("manufacturer_name", "TEXT"),
        ("country_code", "TEXT"),
    ],
    "external_records": [
        ("source_country", "TEXT"),
        ("record_hash", "TEXT"),
        ("last_verified_at", "TEXT"),
        ("verification_status", "TEXT NOT NULL DEFAULT 'imported_unverified'"),
    ],
}


def utc_now() -> str:
    """Return the current UTC time as an ISO-8601 string with a Z suffix."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(db_path=None) -> sqlite3.Connection:
    """Open a connection with foreign keys, busy timeout and WAL mode.

    A file path is created if missing. ":memory:" is allowed for tests and
    dry runs; WAL mode applies to file databases only.
    """
    path = str(db_path or DEFAULT_DB_PATH)
    is_memory = path == ":memory:"
    if not is_memory:
        Path(path).parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        if not is_memory:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        raise
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def _add_missing_columns(conn: sqlite3.Connection) -> None:
    existing_tables = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    for table, columns in _ADDED_COLUMNS.items():
        if table not in existing_tables:
            continue
        present = _table_columns(conn, table)
        for name, definition in columns:
            if name not in present:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


def migrate_schema(conn: sqlite3.Connection) -> sqlite3.Connection:
    """Apply schema changes to an existing database without deleting data."""
    _add_missing_columns(conn)

    # Phase F1: barcode uniqueness now includes source_id so the same code
    # from different sources keeps its provenance.
    conn.execute("DROP INDEX IF EXISTS uq_barcodes_code_symbology")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_barcodes_code_symbology_source "
        "ON barcodes(code, COALESCE(symbology, ''), source_id)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_products_category ON products(product_category)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_products_country ON products(country_code)")
    return conn


def init_db(conn: sqlite3.Connection) -> sqlite3.Connection:
    """Create the schema when missing, apply migrations and record versions."""
    schema = SCHEMA_PATH.read_text(encoding="utf-8")
    # Older databases need the new columns before the schema script creates
    # indexes that use them.
    _add_missing_columns(conn)
    conn.executescript(schema)
    migrate_schema(conn)
    now = utc_now()
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, applied_at, description) "
        "VALUES (?, ?, ?)",
        (1, now, "Phase B initial hybrid schema"),
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, applied_at, description) "
        "VALUES (?, ?, ?)",
        (2, now, "Phase F1 categories, provenance fields, ingredient synonyms, barcode provenance"),
    )
    conn.commit()
    return conn


def get_schema_version(conn: sqlite3.Connection):
    """Return the highest applied schema version, or None."""
    row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
    return row["v"] if row else None
