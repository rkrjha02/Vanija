"""Tests for the embedding layer. The LangChain embeddings object is faked; no real API calls."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import langchain_google_genai
import pytest
from sqlalchemy import select
from tenacity import wait_none

import app.embeddings.langchain_embeddings as lc_mod
from app.config import settings
from app.data.models import PolicyChunk, PolicyDocument
from app.embeddings import EmbeddingError, embed_documents, embed_question

DIMS = settings.embedding_dimensions


@pytest.fixture
def no_retry_wait(monkeypatch):
    # Keep the 3 attempts, but do not sleep between them.
    for fn in (lc_mod._embed_with_retry, lc_mod._embed_query_with_retry):
        monkeypatch.setattr(fn.retry, "wait", wait_none())


@pytest.fixture
def fake(monkeypatch, no_retry_wait):
    """Replace the LangChain embeddings object. Returns the fake so tests can check its calls."""
    def install(vectors=None, error=None):
        fake_embeddings = SimpleNamespace(
            aembed_documents=AsyncMock(return_value=vectors, side_effect=error),
            aembed_query=AsyncMock(return_value=vectors[0] if vectors else None, side_effect=error),
        )
        monkeypatch.setattr(lc_mod, "_get_embeddings", lambda: fake_embeddings)
        return fake_embeddings
    return install


async def test_documents_get_one_vector_each_with_document_prefix(fake):
    emb = fake([[0.1] * DIMS, [0.2] * DIMS])

    vectors = await embed_documents([("Warranty Policy", "Phones: 12 months"),
                                     ("Returns Policy", "Laptops: 10 days")])

    assert len(vectors) == 2 and len(vectors[0]) == DIMS
    assert emb.aembed_documents.call_args.args[0] == [
        "title: Warranty Policy | text: Phones: 12 months",
        "title: Returns Policy | text: Laptops: 10 days",
    ]


async def test_question_gets_query_prefix(fake):
    emb = fake([[0.3] * DIMS])

    vector = await embed_question("Can I return opened headphones?")

    assert len(vector) == DIMS
    assert emb.aembed_query.call_args.args[0] == (
        "task: search result | query: Can I return opened headphones?"
    )


async def test_wrong_vector_size_raises(fake):
    fake([[0.1] * 10])
    with pytest.raises(EmbeddingError):
        await embed_question("warranty?")


async def test_too_long_vector_raises_instead_of_being_cut(fake):
    fake([[0.1] * (DIMS + 1)])
    with pytest.raises(EmbeddingError):
        await embed_question("warranty?")


async def test_wrong_vector_count_raises(fake):
    fake([[0.1] * DIMS])
    with pytest.raises(EmbeddingError):
        await embed_documents([("A", "one"), ("B", "two")])


async def test_api_failure_becomes_embedding_error_after_3_attempts(fake):
    emb = fake(error=RuntimeError("network down"))
    with pytest.raises(EmbeddingError):
        await embed_question("warranty?")
    assert emb.aembed_query.call_count == 3


async def test_missing_api_key_raises_without_retrying(monkeypatch, no_retry_wait):
    monkeypatch.setattr(lc_mod, "_embeddings", None)
    monkeypatch.setattr(settings, "gemini_api_key", "")
    with pytest.raises(EmbeddingError):
        await embed_question("warranty?")
    assert lc_mod._embed_query_with_retry.statistics["attempt_number"] == 1


def test_client_uses_model_and_dimensions_from_settings(monkeypatch):
    built = {}

    class RecordingEmbeddings:
        def __init__(self, **kwargs):
            built.update(kwargs)

    monkeypatch.setattr(langchain_google_genai, "GoogleGenerativeAIEmbeddings", RecordingEmbeddings)
    monkeypatch.setattr(lc_mod, "_embeddings", None)
    monkeypatch.setattr(settings, "gemini_api_key", "test-key")

    lc_mod._get_embeddings()

    assert built["model"] == f"models/{settings.embedding_model}"
    assert built["output_dimensionality"] == DIMS


async def test_unknown_provider_raises(monkeypatch):
    monkeypatch.setattr(settings, "embedding_provider", "nobody")
    with pytest.raises(EmbeddingError):
        await embed_question("warranty?")


async def test_too_many_texts_raises(fake):
    emb = fake([])
    with pytest.raises(EmbeddingError):
        await embed_documents([("T", "x")] * (lc_mod.MAX_TEXTS_PER_REQUEST + 1))
    emb.aembed_documents.assert_not_called()


async def test_vector_can_be_stored_and_read_back(session):
    document = PolicyDocument(title="Test Policy", source_file="test_store.md", content_hash="abc")
    session.add(document)
    await session.flush()
    session.add(PolicyChunk(document_id=document.id, chunk_index=0, section="Phones",
                            chunk_text="Test Policy > Phones: text", embedding=[0.5] * DIMS))
    await session.flush()

    stored = (await session.execute(
        select(PolicyChunk.embedding).where(PolicyChunk.document_id == document.id)
    )).scalar_one()

    assert len(stored) == DIMS
    assert float(stored[0]) == pytest.approx(0.5)
