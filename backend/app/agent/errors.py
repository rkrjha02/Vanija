"""What a failure was, and what the customer is told about it.

Rule 3 of the design says the backend answers a failure itself, with a fixed
message, and that no technical text ever reaches the LLM or the customer. This
module holds that rule in one place: `classify_error` names the kind of failure,
`message_for` gives the customer's sentence, and `tool_hint` gives the short
note the LLM gets when a tool fails, so it can try something else instead of the
customer seeing an error straight away.

The red-team run (Step 5B) showed why: 2 of 18 probes ended with one catch-all
sentence that told the customer nothing about what to do next.
"""

import httpx

from app.agent import pii_masking
from app.providers.langchain_llm import (
    LLMRateLimitError,
    LLMResponseError,
    LLMTimeoutError,
)

TIMEOUT = "timeout"
RATE_LIMIT = "rate_limit"
TOOL_ERROR = "tool_error"
LLM_ERROR = "llm_error"
UNKNOWN = "unknown"

CATEGORIES = (TIMEOUT, RATE_LIMIT, TOOL_ERROR, LLM_ERROR, UNKNOWN)

# What the customer reads. One short sentence, and always something to do next.
USER_MESSAGES = {
    TIMEOUT: "I'm taking longer than usual to respond. Please try again in a moment.",
    RATE_LIMIT: "I'm handling a lot of requests right now. Please wait a moment and try again.",
    TOOL_ERROR: "I had trouble looking that up. Let me try a different approach.",
    LLM_ERROR: "I'm having trouble thinking through your request. Please try again.",
    UNKNOWN: "Something unexpected happened. Please try again.",
}

# What the LLM reads when a tool fails: enough to choose another route, with no
# technical detail. It is given as that tool call's result.
TOOL_HINTS = {
    TIMEOUT: "That lookup took too long. Try once more, or tell the customer to try again shortly.",
    RATE_LIMIT: "The system is busy. Tell the customer to try again in a moment.",
    TOOL_ERROR: "That lookup failed. Try a different approach, or tell the customer you could not look it up.",
    LLM_ERROR: "That lookup failed. Try a different approach.",
    UNKNOWN: "That lookup failed. Try a different approach, or tell the customer you could not look it up.",
}

# Langfuse refuses a propagated metadata value longer than 200 characters.
MAX_DETAIL_CHARS = 180

_RATE_LIMIT_SIGNS = ("rate limit", "ratelimit", "429", "too many requests", "resource_exhausted")
_TIMEOUT_SIGNS = ("timeout", "timed out")


def classify_error(exc: BaseException, default: str = UNKNOWN) -> str:
    """Name the kind of failure this exception is.

    default is what to answer when nothing more precise is found: the tool path
    passes "tool_error", so a plain database failure inside a tool is a tool
    error, while a timeout inside a tool is still a timeout.
    """
    if isinstance(exc, LLMTimeoutError):
        return TIMEOUT
    if isinstance(exc, LLMRateLimitError):
        return RATE_LIMIT
    if isinstance(exc, LLMResponseError):
        return LLM_ERROR
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return TIMEOUT

    text = str(exc).lower()
    if any(sign in text for sign in _TIMEOUT_SIGNS):
        return TIMEOUT
    if any(sign in text for sign in _RATE_LIMIT_SIGNS):
        return RATE_LIMIT
    return default


def message_for(category: str) -> str:
    """The customer's sentence for this category."""
    return USER_MESSAGES.get(category, USER_MESSAGES[UNKNOWN])


def tool_hint(category: str) -> str:
    """The LLM's note for a tool that failed with this category."""
    return TOOL_HINTS.get(category, TOOL_HINTS[TOOL_ERROR])


def masked_detail(exc: BaseException) -> str:
    """The exception as one short line, with personal data masked.

    The text goes to the log and to the Langfuse trace, so it runs through the
    same masking as everything else sent to Langfuse. It is never shown to the
    customer and never sent to the LLM.
    """
    text = f"{type(exc).__name__}: {exc}"
    try:
        masked = pii_masking.mask_for_langfuse(data=text)
    except Exception:
        return f"{type(exc).__name__}: <masking failed>"
    if not isinstance(masked, str):
        masked = str(masked)
    return masked[:MAX_DETAIL_CHARS]
