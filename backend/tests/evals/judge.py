"""The Gemini judge for FaithfulnessMetric. Uses GEMINI_API_KEY; never DeepEval's default judge."""

import asyncio
import re
import time

from deepeval.models import DeepEvalBaseLLM

from app.config import settings

JUDGE_TIMEOUT_S = 60
MAX_429_RETRIES = 3
DEFAULT_429_WAIT_S = 60.0
EXTRA_WAIT_S = 1.0
OVERLOADED_WAIT_S = 30.0  # a 503 gives no retry delay

# Gemini's 429 text names the wait, e.g. "'retryDelay': '38s'" or "Please retry in 38.2s".
RETRY_DELAY = re.compile(r"retryDelay'?\"?\s*:\s*'?\"?(\d+(?:\.\d+)?)s|retry in (\d+(?:\.\d+)?)\s*s", re.IGNORECASE)
DAILY_LIMIT = re.compile(r"PerDay", re.IGNORECASE)


class JudgeDailyQuotaReached(Exception):
    """Gemini's per-day quota is used up: waiting will not help."""


def judge_model_name() -> str:
    # EVAL_JUDGE_MODEL is optional: empty means the same model as GEMINI_FALLBACK_MODEL.
    return settings.eval_judge_model or settings.gemini_fallback_model


def is_rate_limit(error: Exception) -> bool:
    text = str(error)
    return "RateLimit" in type(error).__name__ or "429" in text or "RESOURCE_EXHAUSTED" in text


def is_overloaded(error: Exception) -> bool:
    """Google's temporary 503 ("model is experiencing high demand"): worth waiting and retrying."""
    text = str(error)
    return "503" in text or "UNAVAILABLE" in text


CONNECTION_ERROR_WAIT_S = 10.0  # a dropped connection gives no retry delay
CONNECTION_ERROR_NAMES = re.compile(
    r"ConnectionReset|ConnectionAborted|ServerDisconnected|RemoteProtocolError|ConnectError|ReadError",
)


def is_connection_error(error: BaseException | None) -> bool:
    """A dropped or refused network connection (e.g. "[WinError 10054] ... forcibly closed").

    Looks through the whole cause chain, because the SDK may wrap the original error.
    Covers OSError/ConnectionError (aiohttp's ClientOSError is one) and httpx's transport errors.
    """
    import httpx

    seen = 0
    while error is not None and seen < 10:
        if isinstance(error, (ConnectionError, OSError, httpx.TransportError)) and not isinstance(error, TimeoutError):
            return True
        if CONNECTION_ERROR_NAMES.search(type(error).__name__):
            return True
        error = error.__cause__ or error.__context__
        seen += 1
    return False


def judge_wait_seconds(error: Exception) -> float:
    """The delay Gemini gives in its error, else 60 s; plus 1 s."""
    match = RETRY_DELAY.search(str(error))
    wait = float(match.group(1) or match.group(2)) if match else DEFAULT_429_WAIT_S
    return wait + EXTRA_WAIT_S


class GeminiJudge(DeepEvalBaseLLM):
    def __init__(self):
        self.calls = 0
        self.retries_429 = 0
        self.retries_503 = 0
        self.retries_connection = 0
        super().__init__(judge_model_name())

    def load_model(self):
        from langchain_google_genai import ChatGoogleGenerativeAI

        # No SDK retries: every 429 goes through the wait-and-retry rule below.
        return ChatGoogleGenerativeAI(
            google_api_key=settings.gemini_api_key,
            model=self.name,
            temperature=0,
            max_retries=0,
            timeout=JUDGE_TIMEOUT_S,
        )

    def _runnable(self, schema):
        return self.model.with_structured_output(schema) if schema is not None else self.model

    @staticmethod
    def _output(result, schema):
        return result if schema is not None else str(result.text)

    def _check_retry(self, error: Exception, attempt: int) -> float:
        """Return how long to wait before retrying, or raise if retrying will not help."""
        if attempt == MAX_429_RETRIES:
            raise error
        if is_connection_error(error) and not is_rate_limit(error):
            self.retries_connection += 1
            return CONNECTION_ERROR_WAIT_S
        if is_overloaded(error) and not is_rate_limit(error):
            self.retries_503 += 1
            return OVERLOADED_WAIT_S
        if not is_rate_limit(error):
            raise error
        if DAILY_LIMIT.search(str(error)):
            raise JudgeDailyQuotaReached("Gemini judge daily quota reached") from error
        self.retries_429 += 1
        return judge_wait_seconds(error)

    def generate(self, prompt: str, schema=None, **kwargs):
        for attempt in range(MAX_429_RETRIES + 1):
            self.calls += 1
            try:
                return self._output(self._runnable(schema).invoke(prompt), schema)
            except Exception as e:
                time.sleep(self._check_retry(e, attempt))

    async def a_generate(self, prompt: str, schema=None, **kwargs):
        for attempt in range(MAX_429_RETRIES + 1):
            self.calls += 1
            try:
                return self._output(await self._runnable(schema).ainvoke(prompt), schema)
            except Exception as e:
                await asyncio.sleep(self._check_retry(e, attempt))

    def get_model_name(self) -> str:
        return self.name
