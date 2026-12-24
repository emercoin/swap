-- swap schema (SQLite on start). Timestamps are ISO-8601 UTC text.
-- Idempotency: one order per (service_id, ref); one delivery per order.

PRAGMA foreign_keys = ON;

-- Calling services: authenticated by API key, callbacks signed with their secret.
CREATE TABLE IF NOT EXISTS services (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    api_key         TEXT NOT NULL UNIQUE,
    callback_secret TEXT NOT NULL,           -- HMAC-SHA256 key for this service
    active          INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- Orders: one buy_emc request. Payments land on the single shared deposit
-- address and are matched by `amount_usdt` — a per-order amount tag (the exact
-- figure the buyer must pay). The tag must be unique only among orders that can
-- still receive/await a matching payment, so the partial unique index below
-- (idx_orders_active_amount) enforces uniqueness over ACTIVE statuses only.
-- Terminal orders (notified/expired/underpaid/overpaid) release their tag, so the
-- allocator (orders.buy_emc) reuses the smallest free figure instead of creeping
-- upward forever. Trade-off: a late/duplicate payment to a recycled tag matches
-- whoever currently holds it — acceptable at our scale, and late payments are
-- already "unmatched, not refunded" per the offer.
CREATE TABLE IF NOT EXISTS orders (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    service_id          INTEGER NOT NULL REFERENCES services(id),
    ref                 TEXT NOT NULL,                 -- caller's invoice id
    amount_usdt         REAL NOT NULL,                 -- EXACT amount to pay (tagged)
    emc_amount          REAL NOT NULL,                 -- amount_usdt * rate snapshot
    destination_emc     TEXT NOT NULL,
    callback_url        TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'awaiting_payment',
    emc_txid            TEXT,                          -- set once delivered
    delivery_attempts   INTEGER NOT NULL DEFAULT 0,    -- failed EMC sends (retry cap)
    rail                TEXT NOT NULL DEFAULT 'tron',  -- how it is paid: tron | base | ethereum | ethereum_usdt (amount tag) | x402
    expires_at          TEXT NOT NULL,
    created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (service_id, ref)                           -- idempotency
);

CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
CREATE INDEX IF NOT EXISTS idx_orders_amount ON orders(amount_usdt);
-- At most one ACTIVE order per amount tag (awaiting or mid-settlement). Terminal
-- orders are excluded, so their tags become free for reuse. This is what keeps the
-- matcher unambiguous (one awaiting order per amount) while allowing tag recycling.
-- Only the amount-tagged rails (tron, base, ethereum, ethereum_usdt) use this: an x402 payment is
-- bound to its order by a signed authorization, so x402 orders carry the plain
-- denomination and stay out. Tags are unique PER RAIL (a transfer is seen on one
-- chain only). (Earlier names: idx_orders_active_amount, then
-- idx_orders_active_tron_amount; db.connect drops them.)
CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_active_tagged_amount ON orders(rail, amount_usdt)
    WHERE rail != 'x402'
      AND status IN ('awaiting_payment', 'confirmed', 'deliver_failed', 'aml_hold', 'emc_delivered');

-- Deposits: confirmed TRC20 transfers seen on the shared deposit address.
-- order_id is NULL for an UNMATCHED payment (amount matched no open order) — kept
-- for audit; per the terms, imprecise amounts are not tracked/refunded.
CREATE TABLE IF NOT EXISTS deposits (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id        INTEGER REFERENCES orders(id),     -- NULL = unmatched
    tron_txid       TEXT NOT NULL UNIQUE,              -- dedupe re-seen transfers
    from_address    TEXT NOT NULL,
    amount_usdt     REAL NOT NULL,
    confirmations   INTEGER NOT NULL DEFAULT 0,
    seen_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- AML screening of the sender address.
CREATE TABLE IF NOT EXISTS aml_checks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER NOT NULL REFERENCES orders(id),
    address     TEXT NOT NULL,
    result      TEXT NOT NULL,                         -- clear | hit
    source      TEXT,                                  -- ofac | tether | ...
    checked_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- Sweeps: consolidation of USDT off deposit addresses (needs TRX gas).
CREATE TABLE IF NOT EXISTS sweeps (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER NOT NULL REFERENCES orders(id),
    tron_txid   TEXT,
    amount_usdt REAL NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',       -- pending | sent | confirmed | failed
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- Callbacks: signed notifications + retry bookkeeping.
CREATE TABLE IF NOT EXISTS callbacks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id        INTEGER NOT NULL REFERENCES orders(id),
    url             TEXT NOT NULL,
    payload         TEXT NOT NULL,                     -- exact signed JSON body
    attempts        INTEGER NOT NULL DEFAULT 0,
    delivered       INTEGER NOT NULL DEFAULT 0,
    last_status     INTEGER,                           -- last HTTP status
    next_retry_at   TEXT,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- x402 payments: USDC authorizations settled through a facilitator (EVM, e.g. Base).
-- One row per order; UNIQUE(network, nonce) makes a replayed payment resolve to the
-- order it already paid for instead of a second delivery.
CREATE TABLE IF NOT EXISTS x402_payments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id        INTEGER NOT NULL UNIQUE REFERENCES orders(id),
    network         TEXT NOT NULL,                     -- CAIP-2, e.g. eip155:8453
    nonce           TEXT NOT NULL,                     -- EIP-3009 authorization nonce
    payer           TEXT NOT NULL,
    amount_atomic   TEXT NOT NULL,                     -- token base units (USDC: 6 dp)
    tx_hash         TEXT,                              -- set once settled
    -- 1 from the moment a settle call is made (committed BEFORE the call). If the
    -- order is still awaiting with this set, a settle ran with no recorded result
    -- (lost answer, crash): the USDC may be on-chain, so the order is never
    -- auto-expired and a later "failed" settle is held for the operator.
    settle_started  INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (network, nonce)
);

-- EVM scan cursor: last block fully scanned for USDC transfers to the deposit
-- address, per rail (base, ethereum, ethereum_usdt). Missing row = start from the current head.
CREATE TABLE IF NOT EXISTS chain_cursors (
    chain       TEXT PRIMARY KEY,
    last_block  INTEGER NOT NULL,
    updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
