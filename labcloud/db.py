import sqlite3
from pathlib import Path

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    migrate(conn)


def migrate(conn: sqlite3.Connection) -> None:
    """Add columns missing from a database created by an older schema.

    The tables added for the console feature are created by schema.sql, which
    runs before this function; ALTER TABLE is the only step SQLite cannot make
    idempotent on its own.
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(machines)")}
    if "image" not in cols:
        conn.execute(
            "ALTER TABLE machines ADD COLUMN image TEXT NOT NULL DEFAULT 'base'"
        )
    if "vnc_port" not in cols:
        conn.execute("ALTER TABLE machines ADD COLUMN vnc_port INTEGER")
    if "vnc_password" not in cols:
        conn.execute("ALTER TABLE machines ADD COLUMN vnc_password TEXT")
    if "authorized_keys" not in cols:
        conn.execute("ALTER TABLE machines ADD COLUMN authorized_keys TEXT")
    if "checked_at" not in cols:
        conn.execute("ALTER TABLE machines ADD COLUMN checked_at INTEGER")
    if "disk_pct" not in cols:
        conn.execute("ALTER TABLE machines ADD COLUMN disk_pct INTEGER")
    if "restart_requested" not in cols:
        conn.execute(
            "ALTER TABLE machines ADD COLUMN restart_requested INTEGER NOT NULL DEFAULT 0"
        )
    ucols = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
    if "must_change_password" not in ucols:
        conn.execute(
            "ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0"
        )
    if "session_epoch" not in ucols:
        conn.execute(
            "ALTER TABLE users ADD COLUMN session_epoch INTEGER NOT NULL DEFAULT 0"
        )
    if "disabled" not in ucols:
        conn.execute(
            "ALTER TABLE users ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0"
        )
