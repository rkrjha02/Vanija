import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

from app.agent.loop import use_checkpointer
from app.agent.tracing import start_masking_preload
from app.api.router import router
from app.config import settings
from app.data.checkpointer import create_checkpoint_pool, create_checkpointer
from app.data.database import async_session
from app.data.products import get_categories
from app.data.store import create_store, create_store_pool
from app.tools.definitions import VALID_CATEGORIES

LOCAL_ORIGINS = ["http://localhost:5173", "http://localhost:3000"]


def _build_allowed_origins() -> list[str]:
    extra = [o.strip() for o in settings.allowed_origins.split(",") if o.strip()]
    return LOCAL_ORIGINS + extra


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Langfuse keys set: load the PII masker's models in a background thread (no waiting).
    start_masking_preload()
    async with async_session() as session:
        categories = await get_categories(session)
        VALID_CATEGORIES.clear()
        VALID_CATEGORIES.extend(categories)
    checkpoint_pool = create_checkpoint_pool()
    await checkpoint_pool.open()
    use_checkpointer(create_checkpointer(checkpoint_pool))

    # Long-term memory store (Step 6). Setup is a separate one-off command
    # (`python -m app.data.store`); startup only opens the pool and builds the store.
    store_pool = None
    if settings.memory_enabled:
        store_pool = create_store_pool()
        await store_pool.open()
        app.state.store = create_store(store_pool)
    else:
        app.state.store = None

    try:
        yield
    finally:
        if store_pool is not None:
            await store_pool.close()
        await checkpoint_pool.close()


app = FastAPI(title="Electronics Sales Agent", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_build_allowed_origins(),
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(router)


@app.get("/health")
def health_check():
    return {"status": "ok"}
