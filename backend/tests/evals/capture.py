"""Watch one agent turn from inside the eval test process.

The functions here replace app functions only through pytest's monkeypatch during
`pytest -m llm_eval`. The app itself is unchanged.
"""

import asyncio
import re
from dataclasses import dataclass, field

from app.config import settings
from app.providers import langchain_llm
from app.providers.langchain_llm import LLMRateLimitError

MAX_429_RETRIES = 3
DEFAULT_429_WAIT_S = 60.0
EXTRA_WAIT_S = 1.0

DAILY_LIMIT = re.compile(r"per day|\(TPD\)|\(RPD\)", re.IGNORECASE)
DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")


class DailyQuotaReached(Exception):
    """Groq's tokens-per-day or requests-per-day limit was hit: the run must stop."""


@dataclass
class TurnRecord:
    tool_calls: list[dict] = field(default_factory=list)  # raw: before validation
    llm_calls: int = 0
    tokens: int = 0
    models: list[str] = field(default_factory=list)
    retries_429: int = 0
    policy_chunks: list[str] = field(default_factory=list)
    guard_decision: str | None = None  # None: the guardrail did not run for this turn
    guard_score: float | None = None


class Capture:
    """Shared by the patched functions; holds the record of the current turn."""

    def __init__(self, original_call_llm, original_parse, original_policy_handler, original_check_message):
        self.turn = TurnRecord()
        self.quota_exhausted = False
        self._call_llm = original_call_llm
        self._parse = original_parse
        self._policy_handler = original_policy_handler
        self._check_message = original_check_message

    def start_turn(self) -> TurnRecord:
        self.turn = TurnRecord()
        return self.turn

    # --- replaces app.providers.langchain_llm.get_chat_model --------------------
    @staticmethod
    def groq_only_chat_model(temperature: float = 0.3):
        from langchain_groq import ChatGroq

        # Same settings as get_chat_model, but no Gemini fallback, and no SDK retries:
        # every 429 reaches capturing_call_llm, which applies the eval retry rule.
        return ChatGroq(
            api_key=settings.groq_api_key,
            model=settings.groq_model,
            temperature=temperature,
            max_retries=0,
            request_timeout=langchain_llm.TIMEOUT_SECONDS,
        )

    # --- replaces app.providers.langchain_llm._parse_response -------------------
    def recording_parse(self, response):
        metadata = response.response_metadata or {}
        model = metadata.get("model_name") or metadata.get("model") or "unknown"
        if model not in self.turn.models:
            self.turn.models.append(model)
        self.turn.tokens += (response.usage_metadata or {}).get("total_tokens", 0)
        return self._parse(response)

    # --- replaces app.agent.graph.call_llm ---------------------------------------
    async def capturing_call_llm(self, messages, tools):
        for attempt in range(MAX_429_RETRIES + 1):
            try:
                result = await self._call_llm(messages, tools)
            except LLMRateLimitError as exc:
                cause = exc.__cause__ or exc
                if DAILY_LIMIT.search(str(cause)):
                    self.quota_exhausted = True
                    raise DailyQuotaReached("Groq daily limit reached") from exc
                if attempt == MAX_429_RETRIES:
                    raise
                self.turn.retries_429 += 1
                await asyncio.sleep(wait_seconds(cause))
                continue

            self.turn.llm_calls += 1
            for call in result.get("tool_calls", []):
                self.turn.tool_calls.append({"name": call["name"], "arguments": dict(call["arguments"] or {})})
            return result

    # --- replaces app.agent.guardrail.check_message ------------------------------
    async def capturing_check_message(self, text):
        result = await self._check_message(text)
        self.turn.guard_decision = result.decision
        self.turn.guard_score = result.score
        return result

    # --- replaces TOOL_HANDLERS["search_policies"]["handle"] -------------------
    async def capturing_policy_handler(self, session, args, customer_id=""):
        result = await self._policy_handler(session, args, customer_id)
        self.turn.policy_chunks.extend(r["text"] for r in result.get("results", []))
        return result


def parse_duration(text: str | None) -> float | None:
    """Parse Groq durations such as '7.66s', '1m2.5s', '450ms' into seconds."""
    if not text:
        return None
    parts = DURATION_PART.findall(text.strip())
    if not parts:
        return None
    scale = {"ms": 0.001, "s": 1, "m": 60, "h": 3600}
    return sum(float(number) * scale[unit] for number, unit in parts)


def wait_seconds(error) -> float:
    """retry-after, else x-ratelimit-reset-tokens, else 60 s; plus 1 s."""
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None) or {}
    wait = None
    retry_after = headers.get("retry-after")
    if retry_after:
        try:
            wait = float(retry_after)
        except ValueError:
            wait = parse_duration(retry_after)
    if wait is None:
        wait = parse_duration(headers.get("x-ratelimit-reset-tokens"))
    if wait is None:
        wait = DEFAULT_429_WAIT_S
    return wait + EXTRA_WAIT_S
