"""Tests for the error classification helper (Step 5C-2).

No LLM, no database: classify_error only looks at the exception it is given.
"""

import httpx
import pytest

from app.agent.errors import (
    CATEGORIES,
    USER_MESSAGES,
    classify_error,
    masked_detail,
    message_for,
    tool_hint,
)
from app.providers.langchain_llm import (
    LLMRateLimitError,
    LLMResponseError,
    LLMTimeoutError,
)


class TestClassifyError:
    @pytest.mark.parametrize("error, expected", [
        (LLMTimeoutError("LLM request timed out"), "timeout"),
        (TimeoutError(), "timeout"),
        (httpx.ReadTimeout("read timed out"), "timeout"),
        (RuntimeError("Request timeout after 60s"), "timeout"),
        (LLMRateLimitError("Rate limited by provider"), "rate_limit"),
        (RuntimeError("HTTP 429 Too Many Requests"), "rate_limit"),
        (RuntimeError("RESOURCE_EXHAUSTED: quota"), "rate_limit"),
        (LLMResponseError("LLM request failed: bad json"), "llm_error"),
        (ValueError("anything else"), "unknown"),
    ])
    def test_each_kind_of_failure_gets_its_category(self, error, expected):
        assert classify_error(error) == expected

    def test_the_default_is_used_when_nothing_matches(self):
        # The tool path passes "tool_error", so a plain database failure inside a
        # tool is a tool error.
        assert classify_error(ValueError("db down"), default="tool_error") == "tool_error"

    def test_a_timeout_inside_a_tool_is_still_a_timeout(self):
        assert classify_error(TimeoutError(), default="tool_error") == "timeout"

    def test_the_word_generate_is_not_a_rate_limit(self):
        # "rate" appears inside "generate": the signs must be whole phrases.
        assert classify_error(RuntimeError("could not generate a reply")) == "unknown"


class TestMessages:
    def test_every_category_has_a_customer_message_and_an_llm_hint(self):
        for category in CATEGORIES:
            assert message_for(category)
            assert tool_hint(category)

    def test_each_category_reads_differently(self):
        assert len(set(USER_MESSAGES.values())) == len(USER_MESSAGES)

    def test_the_fallback_message_is_used_for_an_unknown_category(self):
        assert message_for("something-else") == USER_MESSAGES["unknown"]
        assert message_for("unknown") == "Something unexpected happened. Please try again."


class TestMaskedDetail:
    def test_it_names_the_exception_type_and_text(self):
        assert masked_detail(ValueError("db down")) == "ValueError: db down"

    def test_personal_data_in_the_message_is_masked(self):
        detail = masked_detail(ValueError("failed for 9876543210 at buyer@example.com"))
        assert "9876543210" not in detail
        assert "buyer@example.com" not in detail
        assert "<PHONE>" in detail and "<EMAIL>" in detail

    def test_a_very_long_message_is_cut_short(self):
        # Langfuse refuses a propagated metadata value over 200 characters.
        assert len(masked_detail(ValueError("x" * 5000))) <= 180
