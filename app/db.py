import sqlite3
from contextlib import contextmanager
from app.config import settings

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
    with open("migrations/001_init.sql") as f:
        sql = f.read()
    with db() as conn:
        conn.executescript(sql)
