"""Mask personal data (PII) in what is sent to Langfuse. Used ONLY as Langfuse's mask hook.

Nothing else is changed: the database, the LLM, tool calls, API replies and logs see the
original data. The masker never edits the object it is given; it builds a masked copy.

Three layers, in this order:
1. By key name, everywhere: the value under a personal-data key (phone, pincode, ...)
   -> "<REDACTED>".
2. Regular expressions, on every text: Indian mobile numbers -> "<PHONE>", email
   addresses -> "<EMAIL>", 6-digit pincodes only when "pin"/"pincode"/"pin code"/"postal"
   comes just before -> "<PINCODE>". Bare numbers (prices, quantities) and product IDs
   stay visible.
3. Presidio with spaCy's small English model: names -> "<PERSON>", places -> "<LOCATION>".
   ONLY on free text written by people: customer messages and assistant replies.
   Not on the system prompt, tool definitions, tool-call arguments or tool results.
   Words from product names and brands (the catalogue allow-list) are never masked.

Presidio loads in a background thread (start_preload). Until it is ready, free text is
sent as "<MASKING_PENDING>"; if it cannot load, as "<MASKING_FAILED>". If masking a
value fails, that value becomes "<MASKING_FAILED>". The raw value is never sent and
never logged.
"""

import json
import logging
import re
import threading
import time
from functools import lru_cache
from typing import Any

logger = logging.getLogger(__name__)

REDACTED = "<REDACTED>"
MASKING_FAILED = "<MASKING_FAILED>"
MASKING_PENDING = "<MASKING_PENDING>"

REDACT_KEYS = frozenset({
    "delivery_name", "delivery_phone", "address_line", "city", "state", "pincode",
    "recipient_name", "phone", "email", "password", "refresh_token", "access_token",
    # Order data: "delivery" is the whole delivery dict (its "name" is the recipient; a bare
    # "name" key is not listed because everywhere else it is a product name), "address" is
    # view_orders' "street, city", and the rest are order-row column names.
    "delivery", "address", "address_short",
    "delivery_address_line", "delivery_city", "delivery_state", "delivery_pincode",
})

# Free text written by people (layer 3 applies):
# - the content of a customer or assistant message. Langfuse's LLM spans use
#   {"role": "user" | "assistant", ...}; graph state holds LangChain messages, which
#   become {"type": "human" | "ai", ...};
# - these graph-state values.
FREE_TEXT_ROLES = frozenset({"user", "assistant", "human", "ai"})
# memory_profile_block and memory_summary_block are the Step 6 memory blocks.
# They are summarised from past customer messages, so a stray name or place could sneak
# in; include them in layer 3 so Presidio masks PERSON / LOCATION entities in traces.
FREE_TEXT_KEYS = frozenset({
    "user_text", "final_reply", "memory_profile_block", "memory_summary_block",
})

# Optional +91 / 91 / 0, then 10 digits starting 6-9, with an optional space or hyphen
# between digits. Not part of a longer word or number, so IDs like PHN001 and
# 11+ digit numbers are left alone.
PHONE_RE = re.compile(r"(?<![\w+])(?:(?:\+91|91|0)[ -]?)?[6-9](?:[ -]?\d){9}(?!\w)")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# The number is masked only when a pin/postal word is at most 20 characters before it.
PINCODE_RE = re.compile(
    r"(?P<context>\b(?:pin\s?code|pin|postal)\b[^\n\d]{0,20}?)(?<!\d)\d{6}(?!\d)",
    re.IGNORECASE,
)
WORD_RE = re.compile(r"[^\W_]+")  # letters and digits; used for allow-list matching

PRESIDIO_ENTITIES = ["PERSON", "LOCATION"]
# spaCy en_core_web_sm labels that are not names or places.
_SPACY_LABELS_IGNORED = (
    "CARDINAL", "DATE", "EVENT", "FAC", "LANGUAGE", "LAW", "MONEY", "NORP", "ORDINAL",
    "ORG", "PERCENT", "PRODUCT", "QUANTITY", "TIME", "WORK_OF_ART",
)
_MAX_DEPTH = 50

ALLOW_LIST_REFRESH_SECONDS = 600

# --- Presidio engines: loaded once, in a background thread --------------------------------
_engines = None  # (AnalyzerEngine, AnonymizerEngine) once loaded
_engines_failed = False
_preload_thread: threading.Thread | None = None
_engines_lock = threading.Lock()  # Langfuse may call the mask from several threads

# --- Catalogue allow-list (lower-case words of product names and brands) ------------------
_allow_words: frozenset[str] = frozenset()
_allow_list_checked_at: float | None = None


def _build_engines():
    from presidio_analyzer import AnalyzerEngine, RecognizerRegistry
    from presidio_analyzer.nlp_engine import NlpEngineProvider
    from presidio_analyzer.predefined_recognizers import SpacyRecognizer
    from presidio_anonymizer import AnonymizerEngine

    nlp_engine = NlpEngineProvider(nlp_configuration={
        "nlp_engine_name": "spacy",
        "models": [{"lang_code": "en", "model_name": "en_core_web_sm"}],
        # Map only names and places; ignore spaCy's other labels instead of logging a
        # warning for every number or date it finds.
        "ner_model_configuration": {
            "model_to_presidio_entity_mapping": {
                "PER": "PERSON", "PERSON": "PERSON", "LOC": "LOCATION", "GPE": "LOCATION",
            },
            "labels_to_ignore": list(_SPACY_LABELS_IGNORED),
        },
    }).create_engine()
    # Only the spaCy recognizer, only PERSON and LOCATION. Presidio's other recognizers
    # are not loaded (some of them can download files).
    registry = RecognizerRegistry(supported_languages=["en"])
    registry.add_recognizer(SpacyRecognizer(supported_language="en", supported_entities=PRESIDIO_ENTITIES))
    analyzer = AnalyzerEngine(nlp_engine=nlp_engine, registry=registry, supported_languages=["en"])
    return analyzer, AnonymizerEngine()


def _preload() -> None:
    global _engines, _engines_failed
    started = time.monotonic()
    try:
        engines = _build_engines()
    except Exception as e:
        _engines_failed = True
        logger.warning("PII masking: Presidio could not start (%s); free text is sent as %s",
                       type(e).__name__, MASKING_FAILED)
        return
    _engines = engines
    logger.info("PII masking: Presidio ready in %.1f s", time.monotonic() - started)


def start_preload() -> None:
    """Start loading spaCy and Presidio in a background thread (once). Returns immediately."""
    global _preload_thread
    with _engines_lock:
        if _preload_thread is None and _engines is None and not _engines_failed:
            _preload_thread = threading.Thread(target=_preload, name="pii-masking-preload", daemon=True)
            _preload_thread.start()


def _ready_engines():
    """The engines, or None while they are still loading. Raises if they cannot load."""
    if _engines is not None:
        return _engines
    if _engines_failed:
        raise RuntimeError("Presidio is not available")
    start_preload()  # in case nothing started it (scripts, tests)
    return None


# --- Catalogue allow-list -------------------------------------------------------------------
def catalogue_words(terms: list[str]) -> frozenset[str]:
    return frozenset(word.lower() for term in terms for word in WORD_RE.findall(term or ""))


def set_allow_list(terms: list[str]) -> None:
    global _allow_words
    words = catalogue_words(terms)
    if words != _allow_words:
        _allow_words = words
        _mask_free_text.cache_clear()  # cached results used the old list


async def refresh_allow_list(session) -> None:
    """Load product names and brands at most every ALLOW_LIST_REFRESH_SECONDS.

    On failure the old list is kept (masking then hides more, never less) and the next
    try is after the same interval.
    """
    global _allow_list_checked_at
    now = time.monotonic()
    if _allow_list_checked_at is not None and now - _allow_list_checked_at < ALLOW_LIST_REFRESH_SECONDS:
        return
    _allow_list_checked_at = now
    from app.data.products import get_catalogue_terms

    try:
        set_allow_list(await get_catalogue_terms(session))
    except Exception as e:
        logger.warning("PII masking: could not load the catalogue allow-list (%s)", type(e).__name__)


def _without_catalogue_words(text: str, results: list) -> list:
    """Shrink each name/place match so words of product names and brands stay visible.

    "boAt Rockerz" (all catalogue words) is dropped; "Rahul Samsung" keeps only "Rahul".
    """
    if not _allow_words:
        return results
    from presidio_analyzer import RecognizerResult

    kept = []
    for r in results:
        run = None
        found_word = False
        for m in WORD_RE.finditer(text, r.start, r.end):
            found_word = True
            if m.group().lower() in _allow_words:
                if run:
                    kept.append(RecognizerResult(r.entity_type, run[0], run[1], r.score))
                    run = None
            else:
                run = (run[0] if run else m.start(), m.end())
        if run:
            kept.append(RecognizerResult(r.entity_type, run[0], run[1], r.score))
        if not found_word:
            kept.append(r)
    return kept


# --- Text masking ---------------------------------------------------------------------------
@lru_cache(maxsize=2048)
def _mask_regex(text: str) -> str:
    """Layer 2. Cached: the same system prompt and tool texts appear in every trace."""
    text = EMAIL_RE.sub("<EMAIL>", text)
    text = PHONE_RE.sub("<PHONE>", text)
    return PINCODE_RE.sub(lambda m: m.group("context") + "<PINCODE>", text)


@lru_cache(maxsize=1024)
def _mask_free_text(text: str) -> str:
    """Layers 2 and 3 for free text. Only called once the engines are ready."""
    text = _mask_regex(text)
    if not any(ch.isalpha() for ch in text):
        return text  # no words, so no names or places
    from presidio_anonymizer.entities import OperatorConfig

    analyzer, anonymizer = _engines
    results = _without_catalogue_words(text, analyzer.analyze(text=text, language="en", entities=PRESIDIO_ENTITIES))
    if not results:
        return text
    operators = {e: OperatorConfig("replace", {"new_value": f"<{e}>"}) for e in PRESIDIO_ENTITIES}
    return anonymizer.anonymize(text=text, analyzer_results=results, operators=operators).text


def _failed(error: Exception) -> str:
    logger.warning("PII masking failed for one value (%s); sent as %s", type(error).__name__, MASKING_FAILED)
    return MASKING_FAILED


def _parse_json_text(text: str) -> dict | list | None:
    """The object or array in text if it is JSON (tool results are sent as JSON text), else None."""
    stripped = text.lstrip()
    if not stripped.startswith(("{", "[")):
        return None
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return None
    return parsed if isinstance(parsed, (dict, list)) else None


def _mask_string(text: str, free: bool, depth: int = 0) -> str:
    try:
        if not free:
            parsed = _parse_json_text(text)
            if parsed is not None:
                # Layers 1 and 2 on the parsed structure, so key names inside JSON text count.
                return json.dumps(_mask_value(parsed, False, depth + 1), ensure_ascii=False)
            return _mask_regex(text)
        if _ready_engines() is None:
            return MASKING_PENDING  # never send free text before names can be masked
        return _mask_free_text(text)
    except Exception as e:
        return _failed(e)


def _is_free_text_message(value: dict) -> bool:
    role = value.get("role", value.get("type"))
    return isinstance(role, str) and role.lower() in FREE_TEXT_ROLES


def _mask_value(value: Any, free: bool = False, depth: int = 0) -> Any:
    """Masked copy of value. free: value is (inside) text written by people."""
    if depth > _MAX_DEPTH:
        return MASKING_FAILED
    if value is None or isinstance(value, (bool, int, float)):
        return value  # numbers are never masked on their own (prices, quantities)
    if isinstance(value, str):
        return _mask_string(value, free, depth)
    try:
        if isinstance(value, dict):
            message = not free and _is_free_text_message(value)
            masked = {}
            for key, item in value.items():
                if isinstance(key, str) and key.lower() in REDACT_KEYS:
                    masked[key] = REDACTED
                    continue
                item_free = free or (message and key == "content") or key in FREE_TEXT_KEYS
                masked[key] = _mask_value(item, item_free, depth + 1)
            return masked
        if isinstance(value, (list, tuple, set, frozenset)):
            return [_mask_value(item, free, depth + 1) for item in value]
        if hasattr(value, "model_dump"):  # pydantic models, LangChain messages
            return _mask_value(value.model_dump(), free, depth + 1)
        return _mask_string(str(value), free)  # anything else: its text form, masked
    except Exception as e:
        return _failed(e)


def mask_for_langfuse(*, data: Any, **kwargs: Any) -> Any:
    """Langfuse 5.3.0 mask hook: Langfuse(mask=mask_for_langfuse). Returns a masked copy."""
    return _mask_value(data)
