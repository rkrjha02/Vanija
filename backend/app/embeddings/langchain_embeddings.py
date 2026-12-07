import logging

from tenacity import retry, retry_if_not_exception_type, stop_after_attempt, wait_exponential

from app.config import settings
from app.embeddings.errors import EmbeddingError

logger = logging.getLogger(__name__)

MAX_TEXTS_PER_REQUEST = 100

_embeddings = None


def _get_embeddings():
    global _embeddings
    if _embeddings is None:
        from langchain_google_genai import GoogleGenerativeAIEmbeddings

        if not settings.gemini_api_key:
            raise EmbeddingError("GEMINI_API_KEY is not set")

        model_name = settings.embedding_model
        if not model_name.startswith("models/"):
            model_name = f"models/{model_name}"

        _embeddings = GoogleGenerativeAIEmbeddings(
            google_api_key=settings.gemini_api_key,
            model=model_name,
            output_dimensionality=settings.embedding_dimensions,
        )
    return _embeddings


# Retry network or API failures, but never our own EmbeddingError (for example a
# missing API key): retrying cannot fix those.
_RETRY = dict(
    retry=retry_if_not_exception_type(EmbeddingError),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    reraise=True,
)


@retry(**_RETRY)
async def _embed_with_retry(texts: list[str]) -> list[list[float]]:
    emb = _get_embeddings()
    return await emb.aembed_documents(texts)


@retry(**_RETRY)
async def _embed_query_with_retry(text: str) -> list[float]:
    emb = _get_embeddings()
    return await emb.aembed_query(text)


async def embed_documents(items: list[tuple[str, str]]) -> list[list[float]]:
    texts = [f"title: {title} | text: {text}" for title, text in items]
    return await _embed(texts)


async def embed_question(question: str) -> list[float]:
    text = f"task: search result | query: {question}"
    try:
        vector = await _embed_query_with_retry(text)
    except EmbeddingError:
        raise
    except Exception as exc:
        logger.exception("Embedding request failed")
        raise EmbeddingError("Embedding request failed") from exc

    _check_vectors([vector], expected_count=1)
    return vector


async def _embed(texts: list[str]) -> list[list[float]]:
    if not texts:
        return []
    if len(texts) > MAX_TEXTS_PER_REQUEST:
        raise EmbeddingError(f"At most {MAX_TEXTS_PER_REQUEST} texts per request")

    try:
        vectors = await _embed_with_retry(texts)
    except EmbeddingError:
        raise
    except Exception as exc:
        logger.exception("Embedding request failed")
        raise EmbeddingError("Embedding request failed") from exc

    _check_vectors(vectors, expected_count=len(texts))
    return vectors


def _check_vectors(vectors: list[list[float]], expected_count: int) -> None:
    # A wrong size means a wrong model or setting. Fail loudly instead of cutting
    # vectors, because cut vectors would silently give poor search results.
    if len(vectors) != expected_count:
        raise EmbeddingError(f"Expected {expected_count} vectors, got {len(vectors)}")
    for vector in vectors:
        if len(vector) != settings.embedding_dimensions:
            raise EmbeddingError(
                f"Expected {settings.embedding_dimensions} numbers, got {len(vector)}"
            )
