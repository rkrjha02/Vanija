"""LangGraph AsyncPostgresStore for long-term, customer-scoped memory.

The store holds one customer profile per customer under namespace
("customer", customer_id), key "profile". Document shape:
    {"fields": {...CustomerProfile fields...}, "updated_at": {"<field>": "YYYY-MM-DD"}}

Setup (creating the store's tables) is a SEPARATE one-off command:
    python -m app.data.store
App startup only opens the pool and builds the store object; it never calls setup().

Reuses the same connection kwargs as the checkpointer (see app/data/checkpointer.py)
so pool_pre_ping-like behaviour (check_connection) handles Neon idle suspend.
"""
import asyncio
import sys
from urllib.parse import urlparse

from langgraph.store.postgres.aio import AsyncPostgresStore
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.config import settings
from app.data.checkpointer import _psycopg_url

POOL_MIN_SIZE = 1
POOL_MAX_SIZE = 2


def create_store_pool(database_url: str | None = None) -> AsyncConnectionPool:
    return AsyncConnectionPool(
        conninfo=_psycopg_url(database_url or settings.database_url),
        min_size=POOL_MIN_SIZE,
        max_size=POOL_MAX_SIZE,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        check=AsyncConnectionPool.check_connection,
        open=False,
    )


def create_store(pool: AsyncConnectionPool) -> AsyncPostgresStore:
    # index=None: no vector index. The profile is fetched by exact key, never searched.
    return AsyncPostgresStore(pool, index=None)


async def setup_store_tables() -> None:
    pool = create_store_pool()
    await pool.open()
    try:
        await create_store(pool).setup()
    finally:
        await pool.close()


async def delete_customer_memory(store: AsyncPostgresStore, customer_id: str) -> None:
    """Remove a customer's stored profile (if any). Safe to call for a customer with no profile."""
    await store.adelete(("customer", customer_id), "profile")


if __name__ == "__main__":
    # One-off: creates the store's tables. Prints only the target host (no credentials).
    host = urlparse(settings.database_url).hostname or "?"
    print(f"Creating LangGraph Store tables on host: {host}")
    kwargs = {}
    if sys.platform == "win32":
        kwargs["loop_factory"] = asyncio.SelectorEventLoop
    asyncio.run(setup_store_tables(), **kwargs)
    print("LangGraph Store tables are ready.")
