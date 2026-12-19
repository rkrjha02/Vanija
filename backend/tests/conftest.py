import asyncio
import os
import sys

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-do-not-use-in-production")
os.environ.setdefault("ADMIN_USERNAME", "testadmin")
os.environ.setdefault("ADMIN_PASSWORD_HASH", "")  # set below after bcrypt import

from app.config import settings
from app.data.models import Base, Product
from tests.db_guard import DatabaseGuardError, validate_test_database_url

import bcrypt as _bcrypt
if not settings.admin_password_hash:
    settings.admin_password_hash = _bcrypt.hashpw(b"testpass123", _bcrypt.gensalt()).decode()

_TEST_EMBEDDING = [0.1] * settings.embedding_dimensions

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

TEST_PRODUCTS = [
    Product(id="PHN001", name="Phone A", category="phone", brand="Samsung",
            price=9999, stock=10, default_stock=10, description="A budget phone",
            specs={"ram_gb": 4, "battery_mah": 5000, "camera_mp": 50, "storage_gb": 128},
            embedding=_TEST_EMBEDDING),
    Product(id="PHN002", name="Phone B", category="phone", brand="Xiaomi",
            price=14999, stock=5, default_stock=5, description="A mid-range phone",
            specs={"ram_gb": 6, "battery_mah": 5000, "camera_mp": 108, "storage_gb": 128},
            embedding=_TEST_EMBEDDING),
    Product(id="PHN003", name="Phone C", category="phone", brand="Samsung",
            price=19999, stock=0, default_stock=0, description="Out of stock phone",
            specs={"ram_gb": 8, "battery_mah": 4500, "camera_mp": 50, "storage_gb": 256},
            embedding=_TEST_EMBEDDING),
    Product(id="LAP001", name="Laptop A", category="laptop", brand="HP",
            price=45999, stock=8, default_stock=8, description="A work laptop",
            specs={"ram_gb": 16, "storage_gb": 512, "display_inch": 15.6, "processor": "Intel i5"},
            embedding=_TEST_EMBEDDING),
    Product(id="HPH001", name="Headphone A", category="headphone", brand="Sony",
            price=2999, stock=20, default_stock=20, description="Wireless headphones",
            specs={"battery_hours": 30, "noise_cancelling": True, "connectivity": "Bluetooth 5.0"},
            embedding=_TEST_EMBEDDING),
    Product(id="PHN099", name="Inactive Phone", category="phone", brand="Test",
            price=5000, stock=10, default_stock=10, description="This product is inactive",
            is_active=False,
            specs={"ram_gb": 2, "battery_mah": 3000, "camera_mp": 12, "storage_gb": 32}),
]


@pytest.fixture(autouse=True)
def no_langfuse_tracing(monkeypatch):
    """Code tests never send traces, even when .env has real Langfuse keys."""
    import app.agent.tracing as tracing_mod
    monkeypatch.setattr(settings, "langfuse_public_key", "")
    monkeypatch.setattr(settings, "langfuse_secret_key", "")
    monkeypatch.setattr(tracing_mod, "_handler", None)
    monkeypatch.setattr(tracing_mod, "_build_failed", False)


@pytest.fixture(autouse=True)
def no_prompt_guard(request, monkeypatch):
    """Code tests never call Prompt Guard, even when .env has a real GROQ_API_KEY.

    Guardrail tests turn it back on with a mocked detector. The LLM evals keep it on.
    """
    if request.node.get_closest_marker("llm_eval"):
        return
    monkeypatch.setattr(settings, "guardrails_enabled", False)


@pytest.fixture(autouse=True)
def no_memory(request, monkeypatch):
    """Code tests never run the background memory update job (no Gemini calls).

    test_memory.py turns it back on with a mocked LLM. LLM-eval tests (`-m llm_eval`)
    turn it on themselves and use the inline `run_memory_update_now` hook — they never
    schedule the background task.
    """
    if request.node.get_closest_marker("memory_enabled"):
        return
    if request.node.get_closest_marker("llm_eval"):
        return  # evals manage memory themselves
    monkeypatch.setattr(settings, "memory_enabled", False)


@pytest.fixture(scope="session")
def engine():
    if not settings.test_database_url:
        pytest.skip("TEST_DATABASE_URL not set")
    validate_test_database_url(settings.database_url, settings.test_database_url)
    return create_async_engine(settings.test_database_url, pool_pre_ping=True)


@pytest.fixture(scope="session")
async def setup_db(engine):
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest.fixture
async def session(engine, setup_db):
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        yield session
        await session.rollback()


@pytest.fixture
async def seeded_session(session):
    for product in TEST_PRODUCTS:
        merged = await session.merge(product)
    await session.commit()
    yield session


@pytest.fixture
async def order_session(session):
    # Fresh stock and price every test, because placing orders changes them.
    await session.merge(Product(id="ORD001", name="Order Phone", category="phone", brand="X",
                                price=1000, stock=5, default_stock=5, description="", is_active=True, specs={}))
    await session.merge(Product(id="ORD002", name="Order Laptop", category="laptop", brand="Y",
                                price=30000, stock=3, default_stock=3, description="", is_active=True, specs={}))
    await session.commit()
    yield session
