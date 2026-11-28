-- Multi-tenant verification API.
-- Additive only: safe to run on the live database (every statement is
-- IF NOT EXISTS). Applied automatically by app.db.init_db().

PRAGMA foreign_keys = ON;

-- One row per business that integrates with the API. They register the exact
-- name the money is credited to plus the last 4 digits of that Telebirr
-- account; nothing else about their phone number is stored.
CREATE TABLE IF NOT EXISTS integrators (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    telebirr_name   TEXT NOT NULL,
    phone_suffix    TEXT NOT NULL,
    active          INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_integrators_lookup
    ON integrators(telebirr_name, phone_suffix);

CREATE TABLE IF NOT EXISTS api_keys (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    integrator_id   INTEGER NOT NULL,
    key_hash        TEXT UNIQUE NOT NULL,
    label           TEXT,
    active          INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL,
    last_used_at    TEXT,
    FOREIGN KEY(integrator_id) REFERENCES integrators(id)
);

CREATE INDEX IF NOT EXISTS idx_api_keys_integrator ON api_keys(integrator_id, active);

-- A claim: "this receipt settles this order for this tenant".
-- Only successful verifications are stored here, so a rejected attempt can
-- never block a later legitimate one. UNIQUE(integrator_id, transaction_id)
-- makes the same receipt reusable across different tenants (each merchant's
-- own receipts are independent) but not twice inside one tenant.
CREATE TABLE IF NOT EXISTS verifications (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    integrator_id       INTEGER NOT NULL,
    transaction_id      TEXT NOT NULL,
    order_ref           TEXT NOT NULL,
    amount_cents        INTEGER NOT NULL,
    receiver_name       TEXT,
    receiver_phone_tail TEXT,
    paid_at             TEXT,
    receipt_hash        TEXT,
    created_at          TEXT NOT NULL,
    UNIQUE (integrator_id, transaction_id),
    FOREIGN KEY(integrator_id) REFERENCES integrators(id)
);

CREATE INDEX IF NOT EXISTS idx_verifications_order
    ON verifications(integrator_id, order_ref);

-- Every call, successful or not, for rate limiting and support.
CREATE TABLE IF NOT EXISTS verify_attempts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    integrator_id   INTEGER,
    api_key_id      INTEGER,
    reference       TEXT,
    outcome         TEXT NOT NULL,
    reason          TEXT,
    ip              TEXT,
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_verify_attempts_tenant
    ON verify_attempts(integrator_id, created_at);

-- Raw receipt HTML is expensive to fetch from Ethiopia; keep it briefly so a
-- client retry does not hit the upstream page again.
CREATE TABLE IF NOT EXISTS receipt_cache (
    reference   TEXT PRIMARY KEY,
    payload_b64 TEXT NOT NULL,
    receipt_hash TEXT NOT NULL,
    fetched_at  TEXT NOT NULL
);
