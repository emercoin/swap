"""SQLite connection + schema init.

A single shared aiosqlite connection (SQLite serialises writes anyway). The
repository layer is the only place that touches SQL, so moving to Postgres/
asyncpg later means reimplementing `repository.py` and this module — nothing
above them changes.
"""
from __future__ import annotations

from pathlib import Path

import aiosqlite

from .config import settings

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

_conn: aiosqlite.Connection | None = None


async def connect() -> aiosqlite.Connection:
    """Open (once) the shared connection and apply the schema."""
    global _conn
    if _conn is not None:
        return _conn
    conn = await aiosqlite.connect(settings.db_path)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA foreign_keys = ON")
    await _migrate(conn)
    await conn.executescript(SCHEMA_PATH.read_text())
    await conn.commit()
    _conn = conn
    return conn


async def _migrate(conn: aiosqlite.Connection) -> None:
    """In-place upgrades for databases created by an older schema.sql. Runs before
    the schema script (whose CREATE ... IF NOT EXISTS can't alter existing tables);
    each step checks first, so it is a no-op on a fresh or already-migrated db."""
    cur = await conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='orders'")
    if await cur.fetchone() is None:
        return                                     # fresh db: schema.sql builds it all
    cur = await conn.execute("PRAGMA table_info(orders)")
    if "rail" not in {r["name"] for r in await cur.fetchall()}:
        # x402 rail: existing orders were all paid by TRON amount tag.
        await conn.execute("ALTER TABLE orders ADD COLUMN rail TEXT NOT NULL DEFAULT 'tron'")
    # The amount-tag index is now per rail (tron/base/ethereum) under a new name.
    await conn.execute("DROP INDEX IF EXISTS idx_orders_active_amount")
    await conn.execute("DROP INDEX IF EXISTS idx_orders_active_tron_amount")
    await conn.commit()


async def get_conn() -> aiosqlite.Connection:
    if _conn is None:
        return await connect()
    return _conn


async def close() -> None:
    global _conn
    if _conn is not None:
        await _conn.close()
        _conn = None
