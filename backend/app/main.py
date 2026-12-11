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
    try:
        yield
    finally:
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
