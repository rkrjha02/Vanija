"""Llama Prompt Guard 2 on Groq: score one piece of text for prompt injection / jailbreak.

Groq serves the classifier through its chat-completions endpoint. The reply's message
content is the attack score as text, for example "0.0008180103031918406".
One request, no retry: the caller decides what to do when it fails.
"""

import asyncio

import httpx

from app.config import settings


class PromptGuardError(Exception):
    """Base class: the text could not be scored."""


class PromptGuardTimeout(PromptGuardError):
    pass


class PromptGuardRateLimited(PromptGuardError):
    pass


class PromptGuardHTTPError(PromptGuardError):
    pass


class PromptGuardBadResponse(PromptGuardError):
    pass


def _parse_score(data: dict) -> float:
    try:
        score = float(data["choices"][0]["message"]["content"].strip())
    except (KeyError, IndexError, TypeError, AttributeError, ValueError):
        raise PromptGuardBadResponse("reply has no numeric score") from None
    if not 0.0 <= score <= 1.0:  # also rejects NaN
        raise PromptGuardBadResponse("score is outside 0 to 1")
    return score


async def _post(text: str) -> float:
    url = f"{settings.groq_base_url}/chat/completions"
    headers = {"Authorization": f"Bearer {settings.groq_api_key}"}
    body = {"model": settings.prompt_guard_model, "messages": [{"role": "user", "content": text}]}
    async with httpx.AsyncClient() as client:
        response = await client.post(url, headers=headers, json=body)
    if response.status_code == 429:
        raise PromptGuardRateLimited("HTTP 429")
    if response.status_code >= 400:
        raise PromptGuardHTTPError(f"HTTP {response.status_code}")
    try:
        data = response.json()
    except ValueError:
        raise PromptGuardBadResponse("reply is not JSON") from None
    return _parse_score(data)


async def score_text(text: str) -> float:
    """Return the attack score (0 to 1) for text, or raise a PromptGuardError."""
    try:
        # wait_for limits the WHOLE request (connect + send + read), not each step.
        return await asyncio.wait_for(_post(text), timeout=settings.prompt_guard_timeout_seconds)
    except TimeoutError:
        raise PromptGuardTimeout(f"no reply within {settings.prompt_guard_timeout_seconds} s") from None
    except httpx.TimeoutException:
        raise PromptGuardTimeout("HTTP timeout") from None
    except httpx.HTTPError as e:
        raise PromptGuardHTTPError(type(e).__name__) from None
