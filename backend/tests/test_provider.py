"""Tests for the LangChain provider layer: error mapping, response parsing."""

import asyncio
import sys
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import AIMessage

from app.providers.langchain_llm import (
    LLMRateLimitError,
    LLMResponseError,
    LLMTimeoutError,
    call_llm,
)

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

FAKE_MESSAGES = [{"role": "user", "content": "hi"}]
FAKE_TOOLS = []


def _mock_model(response=None, side_effect=None):
    """Return a mock that patches get_chat_model and its ainvoke."""
    model = AsyncMock()
    if side_effect:
        model.ainvoke = AsyncMock(side_effect=side_effect)
    else:
        model.ainvoke = AsyncMock(return_value=response)
    model.bind_tools = lambda tools: model
    return model


# -------------------------------------------------------------------
# Timeout
# -------------------------------------------------------------------
@pytest.mark.asyncio
async def test_timeout_raises_llm_timeout_error():
    model = _mock_model(side_effect=TimeoutError("timed out"))
    with patch("app.providers.langchain_llm.get_chat_model", return_value=model):
        with pytest.raises(LLMTimeoutError):
            await call_llm(FAKE_MESSAGES, FAKE_TOOLS)


@pytest.mark.asyncio
async def test_httpx_timeout_raises_llm_timeout_error():
    import httpx
    model = _mock_model(side_effect=httpx.TimeoutException("timeout"))
    with patch("app.providers.langchain_llm.get_chat_model", return_value=model):
        with pytest.raises(LLMTimeoutError):
            await call_llm(FAKE_MESSAGES, FAKE_TOOLS)


# -------------------------------------------------------------------
# Rate limit
# -------------------------------------------------------------------
@pytest.mark.asyncio
async def test_rate_limit_raises_llm_rate_limit_error():
    model = _mock_model(side_effect=Exception("Error code: 429 rate limit exceeded"))
    with patch("app.providers.langchain_llm.get_chat_model", return_value=model):
        with pytest.raises(LLMRateLimitError):
            await call_llm(FAKE_MESSAGES, FAKE_TOOLS)


# -------------------------------------------------------------------
# Generic errors
# -------------------------------------------------------------------
@pytest.mark.asyncio
async def test_generic_error_raises_response_error():
    model = _mock_model(side_effect=Exception("Internal server error"))
    with patch("app.providers.langchain_llm.get_chat_model", return_value=model):
        with pytest.raises(LLMResponseError):
            await call_llm(FAKE_MESSAGES, FAKE_TOOLS)


# -------------------------------------------------------------------
# Successful response parsing
# -------------------------------------------------------------------
@pytest.mark.asyncio
async def test_successful_text_response():
    response = AIMessage(
        content="Hello!",
        usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    )
    model = _mock_model(response=response)
    with patch("app.providers.langchain_llm.get_chat_model", return_value=model):
        result = await call_llm(FAKE_MESSAGES, FAKE_TOOLS)

    assert result["reply_text"] == "Hello!"
    assert result["tool_calls"] == []
    assert result["prompt_tokens"] == 10
    assert result["completion_tokens"] == 5


@pytest.mark.asyncio
async def test_tool_call_response():
    response = AIMessage(
        content="",
        tool_calls=[{
            "id": "call_1",
            "name": "search_products",
            "args": {"category": "phone"},
            "type": "tool_call",
        }],
    )
    model = _mock_model(response=response)
    with patch("app.providers.langchain_llm.get_chat_model", return_value=model):
        result = await call_llm(FAKE_MESSAGES, FAKE_TOOLS)

    assert result["reply_text"] is None
    assert len(result["tool_calls"]) == 1
    assert result["tool_calls"][0]["name"] == "search_products"
    assert result["tool_calls"][0]["arguments"] == {"category": "phone"}
    assert result["tool_calls"][0]["id"] == "call_1"


@pytest.mark.asyncio
async def test_response_with_no_usage_metadata():
    response = AIMessage(content="Hi")
    model = _mock_model(response=response)
    with patch("app.providers.langchain_llm.get_chat_model", return_value=model):
        result = await call_llm(FAKE_MESSAGES, FAKE_TOOLS)

    assert result["prompt_tokens"] == 0
    assert result["completion_tokens"] == 0
    assert result["rate_limit_retries"] == 0
    assert result["rate_limit_wait_s"] == 0.0
