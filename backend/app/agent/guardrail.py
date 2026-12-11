"""Input guardrail: check customer messages for prompt injection / jailbreak before the agent runs.

GUARDRAIL_MODE=monitor (default): a high score is only logged and traced ("flagged").
GUARDRAIL_MODE=block: a high score gets BLOCKED_REPLY and the agent does not run.

Each customer message is scored by Llama Prompt Guard 2 (providers/prompt_guard.py).
The model reads at most 512 tokens, so a long message is split into overlapping pieces
and the highest piece score is the message's score.

Fail-open: if the detector cannot give a score (timeout, 429, error, bad reply), the
message is allowed. The guardrail must never stop the shop from working.
The message text is never logged.
"""

import logging
import time
from dataclasses import dataclass

from app.config import settings
from app.providers import prompt_guard

logger = logging.getLogger(__name__)

BLOCKED_REPLY = (
    "Sorry, I can't help with that. I can help you find products, manage your cart, "
    "place or cancel orders, or answer questions about our store policies."
)

PIECE_CHARS = 1500
OVERLAP_CHARS = 200

# Set after the first "no API key" warning, so it is logged only once per process.
_warned_no_key = False


@dataclass
class GuardResult:
    decision: str  # "allowed", "flagged", "blocked", "skipped" or "failed_open"
    score: float | None  # highest piece score; None when nothing was scored
    pieces: int
    latency_ms: int


def split_into_pieces(text: str, size: int = PIECE_CHARS, overlap: int = OVERLAP_CHARS) -> list[str]:
    """Pieces of at most `size` characters; each one repeats the last `overlap` of the one before.

    The overlap means an attack sentence cut at a piece boundary still appears whole in
    one of the two pieces (as long as it is shorter than the overlap).
    """
    if len(text) <= size:
        return [text]
    step = size - overlap
    pieces = []
    start = 0
    while True:
        pieces.append(text[start:start + size])
        if start + size >= len(text):
            return pieces
        start += step


def _log(result: GuardResult) -> GuardResult:
    score = "none" if result.score is None else f"{result.score:.4f}"
    logger.info(
        "guardrail decision=%s score=%s pieces=%d latency_ms=%d",
        result.decision, score, result.pieces, result.latency_ms,
    )
    return result


async def check_message(text: str) -> GuardResult:
    """Score the message. At or above PROMPT_GUARD_THRESHOLD: "flagged" (monitor) or "blocked" (block)."""
    global _warned_no_key
    pieces = split_into_pieces(text)
    started = time.monotonic()

    def elapsed_ms() -> int:
        return round((time.monotonic() - started) * 1000)

    if not settings.groq_api_key:
        if not _warned_no_key:
            _warned_no_key = True
            logger.warning("Guardrail check skipped: GROQ_API_KEY is empty")
        return _log(GuardResult("skipped", None, len(pieces), 0))

    threshold = settings.prompt_guard_threshold
    highest = None
    for piece in pieces:
        try:
            score = await prompt_guard.score_text(piece)
        except Exception as e:  # PromptGuardError, or anything unexpected: fail open either way
            if highest is not None and highest >= threshold:
                break  # an earlier piece is already an attack: a failed later call must not let it through
            # One WARNING with the error type only; no retry; the message is allowed.
            logger.warning("Guardrail failed open (%s: %s)", type(e).__name__, e)
            return _log(GuardResult("failed_open", highest, len(pieces), elapsed_ms()))
        highest = score if highest is None else max(highest, score)

    if highest < threshold:
        decision = "allowed"
    elif settings.guardrail_mode == "block":
        decision = "blocked"
    else:
        decision = "flagged"  # monitor mode: logged and traced, but the turn continues
    return _log(GuardResult(decision, highest, len(pieces), elapsed_ms()))
