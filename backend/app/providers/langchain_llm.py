import logging

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)

from app.config import settings

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 60
MAX_RETRIES = 2


class LLMTimeoutError(Exception):
    pass


class LLMRateLimitError(Exception):
    pass


class LLMResponseError(Exception):
    pass


def get_chat_model(temperature: float = 0.3):
    from langchain_google_genai import ChatGoogleGenerativeAI
    from langchain_groq import ChatGroq

    primary = ChatGroq(
        api_key=settings.groq_api_key,
        model=settings.groq_model,
        temperature=temperature,
        max_retries=MAX_RETRIES,
        request_timeout=TIMEOUT_SECONDS,
    )
    fallback = ChatGoogleGenerativeAI(
        google_api_key=settings.gemini_api_key,
        model=settings.gemini_fallback_model,
        temperature=temperature,
        max_retries=MAX_RETRIES,
        timeout=TIMEOUT_SECONDS,
    )
    return primary.with_fallbacks([fallback])


def _convert_messages(messages: list[dict]) -> list:
    result = []
    for msg in messages:
        role = msg["role"]
        content = msg.get("content") or ""

        if role == "system":
            result.append(SystemMessage(content=content))

        elif role == "user":
            result.append(HumanMessage(content=content))

        elif role == "assistant":
            tool_calls = []
            if msg.get("tool_calls"):
                for tc in msg["tool_calls"]:
                    args = tc["function"]["arguments"] if "function" in tc else tc.get("arguments", {})
                    if isinstance(args, str):
                        import json
                        try:
                            args = json.loads(args)
                        except (json.JSONDecodeError, KeyError):
                            args = {}
                    tool_calls.append({
                        "name": tc["function"]["name"] if "function" in tc else tc["name"],
                        "args": args,
                        "id": tc["id"],
                        "type": "tool_call",
                    })
            result.append(AIMessage(content=content, tool_calls=tool_calls))

        elif role == "tool":
            result.append(ToolMessage(
                content=content,
                tool_call_id=msg["tool_call_id"],
            ))

    return result


def _parse_response(response: AIMessage) -> dict:
    tool_calls = []
    for tc in response.tool_calls or []:
        tool_calls.append({
            "id": tc["id"],
            "name": tc["name"],
            "arguments": tc.get("args", {}),
        })

    usage = response.usage_metadata or {}
    return {
        "reply_text": response.content or None,
        "tool_calls": tool_calls,
        "prompt_tokens": usage.get("input_tokens", 0),
        "completion_tokens": usage.get("output_tokens", 0),
        "rate_limit_retries": 0,
        "rate_limit_wait_s": 0.0,
    }


async def call_llm(messages: list[dict], tools: list[dict]) -> dict:
    model = get_chat_model()

    if tools:
        model = model.bind_tools(tools)

    lc_messages = _convert_messages(messages)

    try:
        response = await model.ainvoke(lc_messages)
    except Exception as exc:
        _raise_as_custom_error(exc)

    return _parse_response(response)


def _raise_as_custom_error(exc: Exception) -> None:
    import httpx

    exc_type = type(exc).__name__
    exc_str = str(exc).lower()

    if isinstance(exc, (TimeoutError,)):
        raise LLMTimeoutError("LLM request timed out") from exc
    if isinstance(exc, httpx.TimeoutException):
        raise LLMTimeoutError("LLM request timed out") from exc

    if "timeout" in exc_str:
        raise LLMTimeoutError("LLM request timed out") from exc
    if "429" in exc_str or "rate" in exc_str:
        raise LLMRateLimitError("Rate limited by provider") from exc

    logger.error("LLM error (%s): %s", exc_type, exc)
    raise LLMResponseError(f"LLM request failed: {exc}") from exc
