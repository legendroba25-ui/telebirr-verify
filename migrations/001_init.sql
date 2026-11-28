-- Baseline schema, reconciled with the live marketplace.db on 2026-11-28.
-- The previous version of this file was missing orders.owner_id / method /
-- external_ref, payments.method and the whole user_state table, so a fresh
-- install produced a database the code could not run against.

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS orders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    public_ref      TEXT UNIQUE NOT NULL,
    base_amount     REAL NOT NULL,
    unique_amount   REAL NOT NULL,
    currency        TEXT NOT NULL DEFAULT 'ETB',
    payer_phone     TEXT,
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending','paid','expired','review','cancelled')),
    created_at      TEXT NOT NULL,
    expires_at      TEXT NOT NULL,
    paid_at         TEXT,
    owner_id        INTEGER,
    method          TEXT DEFAULT 'telebirr',
    external_ref    TEXT
);

CREATE INDEX IF NOT EXISTS idx_orders_status_expires ON orders(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_orders_amount_status  ON orders(unique_amount, status);
CREATE INDEX IF NOT EXISTS idx_orders_owner          ON orders(owner_id, status);
CREATE INDEX IF NOT EXISTS idx_orders_external       ON orders(external_ref);

CREATE TABLE IF NOT EXISTS payments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    transaction_id  TEXT UNIQUE NOT NULL,
    reference       TEXT NOT NULL,
    amount          REAL NOT NULL,
    receiver_name   TEXT,
    payer_phone     TEXT,
    paid_at_receipt TEXT,
    raw_receipt_hash TEXT NOT NULL,
    raw_receipt     TEXT NOT NULL,
    order_id        INTEGER,
    status          TEXT NOT NULL
                    CHECK (status IN ('verified','unmatched','rejected')),
    reject_reason   TEXT,
    received_at     TEXT NOT NULL,
    method          TEXT DEFAULT 'telebirr',
    FOREIGN KEY(order_id) REFERENCES orders(id)
);

CREATE INDEX IF NOT EXISTS idx_payments_status ON payments(status, received_at);

CREATE TABLE IF NOT EXISTS ref_attempts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    reference   TEXT NOT NULL,
    ip          TEXT,
    user_agent  TEXT,
    outcome     TEXT NOT NULL,
    reason      TEXT,
    attempted_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ref_attempts_ip ON ref_attempts(ip, attempted_at);

CREATE TABLE IF NOT EXISTS user_state (
    user_id     INTEGER PRIMARY KEY,
    state       TEXT,
    payload     TEXT,
    updated_at  TEXT
);
