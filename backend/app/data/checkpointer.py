import asyncio
import sys

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.config import settings

CHECKPOINT_TABLES = frozenset({
    "checkpoints", "checkpoint_blobs", "checkpoint_writes", "checkpoint_migrations",
})

POOL_MIN_SIZE = 1
POOL_MAX_SIZE = 5


def _psycopg_url(url: str) -> str:
    # psycopg itself does not understand SQLAlchemy's "+psycopg" driver part.
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def create_checkpoint_pool(database_url: str | None = None) -> AsyncConnectionPool:
    return AsyncConnectionPool(
        conninfo=_psycopg_url(database_url or settings.database_url),
        min_size=POOL_MIN_SIZE,
        max_size=POOL_MAX_SIZE,
        # The checkpointer requires these three connection options.
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        # Neon suspends idle compute, so test each connection before handing it out.
        check=AsyncConnectionPool.check_connection,
        open=False,
    )


def create_checkpointer(pool: AsyncConnectionPool) -> AsyncPostgresSaver:
    return AsyncPostgresSaver(pool)


async def setup_checkpoint_tables() -> None:
    pool = create_checkpoint_pool()
    await pool.open()
    try:
        await create_checkpointer(pool).setup()
    finally:
        await pool.close()


if __name__ == "__main__":
    kwargs = {}
    if sys.platform == "win32":
        kwargs["loop_factory"] = asyncio.SelectorEventLoop
    asyncio.run(setup_checkpoint_tables(), **kwargs)
    print("Checkpoint tables are ready: " + ", ".join(sorted(CHECKPOINT_TABLES)))
