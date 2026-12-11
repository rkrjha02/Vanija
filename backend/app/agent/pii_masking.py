"""Mask personal data (PII) in what is sent to Langfuse. Used ONLY as Langfuse's mask hook.

Nothing else is changed: the database, the LLM, tool calls, API replies and logs see the
original data. The masker never edits the object it is given; it builds a masked copy.

Three layers, in this order:
1. By key name: the value under a personal-data key (phone, pincode, ...) -> "<REDACTED>".
2. Regular expressions on text: Indian mobile numbers -> "<PHONE>", email addresses ->
   "<EMAIL>", 6-digit pincodes only when "pin"/"pincode"/"pin code"/"postal" comes just
   before -> "<PINCODE>". Bare numbers (prices, quantities) and product IDs stay visible.
3. Presidio with spaCy's small English model: names -> "<PERSON>", places -> "<LOCATION>".

Fail-closed: if masking a value fails, the whole value becomes "<MASKING_FAILED>".
The raw value is never sent and never logged.
"""

import logging
import re
import threading
from functools import lru_cache
from typing import Any

logger = logging.getLogger(__name__)

REDACTED = "<REDACTED>"
MASKING_FAILED = "<MASKING_FAILED>"

REDACT_KEYS = frozenset({
    "delivery_name", "delivery_phone", "address_line", "city", "state", "pincode",
    "recipient_name", "phone", "email", "password", "refresh_token", "access_token",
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

PRESIDIO_ENTITIES = ["PERSON", "LOCATION"]
# spaCy en_core_web_sm labels that are not names or places.
_SPACY_LABELS_IGNORED = (
    "CARDINAL", "DATE", "EVENT", "FAC", "LANGUAGE", "LAW", "MONEY", "NORP", "ORDINAL",
    "ORG", "PERCENT", "PRODUCT", "QUANTITY", "TIME", "WORK_OF_ART",
)
_MAX_DEPTH = 50

_engines = None  # (AnalyzerEngine, AnonymizerEngine), created at first use
_engines_failed = False
_engines_lock = threading.Lock()  # Langfuse may call the mask from several threads


def _load_engines():
    """Create Presidio's analyzer (spaCy en_core_web_sm) and anonymizer once, then reuse them."""
    global _engines, _engines_failed
    if _engines is not None:
        return _engines
    with _engines_lock:
        if _engines is None and not _engines_failed:
            try:
                from presidio_analyzer import AnalyzerEngine, RecognizerRegistry
                from presidio_analyzer.nlp_engine import NlpEngineProvider
                from presidio_analyzer.predefined_recognizers import SpacyRecognizer
                from presidio_anonymizer import AnonymizerEngine

                nlp_engine = NlpEngineProvider(nlp_configuration={
                    "nlp_engine_name": "spacy",
                    "models": [{"lang_code": "en", "model_name": "en_core_web_sm"}],
                    # Map only names and places; ignore spaCy's other labels instead of
                    # logging a warning for every number or date it finds.
                    "ner_model_configuration": {
                        "model_to_presidio_entity_mapping": {
                            "PER": "PERSON", "PERSON": "PERSON", "LOC": "LOCATION", "GPE": "LOCATION",
                        },
                        "labels_to_ignore": list(_SPACY_LABELS_IGNORED),
                    },
                }).create_engine()
                # Only the spaCy recognizer, only PERSON and LOCATION. Presidio's other
                # recognizers are not loaded (some of them can download files).
                registry = RecognizerRegistry(supported_languages=["en"])
                registry.add_recognizer(
                    SpacyRecognizer(supported_language="en", supported_entities=PRESIDIO_ENTITIES)
                )
                analyzer = AnalyzerEngine(
                    nlp_engine=nlp_engine, registry=registry, supported_languages=["en"],
                )
                _engines = (analyzer, AnonymizerEngine())
            except Exception as e:
                _engines_failed = True
                logger.warning("PII masking: Presidio could not start (%s); text values are sent as %s",
                               type(e).__name__, MASKING_FAILED)
    if _engines is None:
        raise RuntimeError("Presidio is not available")
    return _engines


def _mask_regex(text: str) -> str:
    text = EMAIL_RE.sub("<EMAIL>", text)
    text = PHONE_RE.sub("<PHONE>", text)
    return PINCODE_RE.sub(lambda m: m.group("context") + "<PINCODE>", text)


def _mask_presidio(text: str) -> str:
    if not any(ch.isalpha() for ch in text):
        return text  # no words, so no names or places
    from presidio_anonymizer.entities import OperatorConfig

    analyzer, anonymizer = _load_engines()
    results = analyzer.analyze(text=text, language="en", entities=PRESIDIO_ENTITIES)
    if not results:
        return text
    operators = {e: OperatorConfig("replace", {"new_value": f"<{e}>"}) for e in PRESIDIO_ENTITIES}
    return anonymizer.anonymize(text=text, analyzer_results=results, operators=operators).text


@lru_cache(maxsize=1024)
def _mask_text(text: str) -> str:
    """Layers 2 and 3. Cached: the same system prompt and tool texts appear in every trace."""
    return _mask_presidio(_mask_regex(text))


def _safe_text(text: str) -> str:
    try:
        return _mask_text(text)
    except Exception as e:
        logger.warning("PII masking failed for one value (%s); sent as %s", type(e).__name__, MASKING_FAILED)
        return MASKING_FAILED


def _mask_value(value: Any, depth: int = 0) -> Any:
    if depth > _MAX_DEPTH:
        return MASKING_FAILED
    if value is None or isinstance(value, (bool, int, float)):
        return value  # numbers are never masked on their own (prices, quantities)
    if isinstance(value, str):
        return _safe_text(value)
    try:
        if isinstance(value, dict):
            return {
                key: REDACTED if isinstance(key, str) and key.lower() in REDACT_KEYS
                else _mask_value(item, depth + 1)
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple, set, frozenset)):
            return [_mask_value(item, depth + 1) for item in value]
        if hasattr(value, "model_dump"):  # pydantic models, LangChain messages
            return _mask_value(value.model_dump(), depth + 1)
        return _safe_text(str(value))  # anything else: its text form, masked
    except Exception as e:
        logger.warning("PII masking failed for one value (%s); sent as %s", type(e).__name__, MASKING_FAILED)
        return MASKING_FAILED


def mask_for_langfuse(*, data: Any, **kwargs: Any) -> Any:
    """Langfuse 5.3.0 mask hook: Langfuse(mask=mask_for_langfuse). Returns a masked copy."""
    return _mask_value(data)
