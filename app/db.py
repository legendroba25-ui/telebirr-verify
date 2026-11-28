import sqlite3
from contextlib import contextmanager
from pathlib import Path

from app.config import settings

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"

@contextmanager
def db():
    conn = sqlite3.connect(settings.db_path, isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        yield conn
    finally:
        conn.close()

def init_db():
    """Apply every migrations/*.sql in filename order. All of them are written
    to be safe to re-run, so this doubles as the upgrade path."""
    files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    if not files:
        raise RuntimeError(f"no migrations found in {MIGRATIONS_DIR}")
    with db() as conn:
        for path in files:
            conn.executescript(path.read_text())
