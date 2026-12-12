"""Langfuse tracing for agent runs.

Tracing only watches the agent; it never changes what the agent does. When the keys are
not set, or anything about Langfuse fails, tracing_config() returns {} and the run config
is exactly what it would be without tracing.
"""

import json
import logging

from app.config import settings

logger = logging.getLogger(__name__)

# One handler for the whole app. It must be shared: Langfuse links a graph that pauses at
# interrupt() and the later button resume into one trace only inside the same handler.
_handler = None
_build_failed = False


def _build_handler():
    # Imported here so a broken or missing langfuse install cannot stop the app from starting.
    from langfuse import Langfuse
    from langfuse.langchain import CallbackHandler

    from app.agent import pii_masking

    # Our settings are read from .env but not put into environment variables,
    # so Langfuse cannot find the keys by itself: the client is created explicitly.
    # mask: personal data is masked in everything sent to Langfuse (and only there).
    Langfuse(
        public_key=settings.langfuse_public_key,
        secret_key=settings.langfuse_secret_key,
        base_url=settings.langfuse_base_url,
        mask=pii_masking.mask_for_langfuse,
    )
    return CallbackHandler(public_key=settings.langfuse_public_key)


def start_masking_preload() -> None:
    """At app startup: if tracing is configured, start loading the PII masker's models in
    the background. Returns at once; startup never waits for it."""
    if not (settings.langfuse_public_key and settings.langfuse_secret_key):
        return
    try:
        from app.agent import pii_masking

        pii_masking.start_preload()
    except Exception as e:
        logger.warning("PII masking preload not started (%s)", e)


def _get_handler():
    global _handler, _build_failed
    if not (settings.langfuse_public_key and settings.langfuse_secret_key):
        return None
    if _handler is None and not _build_failed:
        try:
            _handler = _build_handler()
        except Exception as e:
            # Remember the failure so we do not try again on every message.
            _build_failed = True
            logger.warning("Langfuse tracing is off: could not start it (%s)", e)
    return _handler


def tracing_config(customer_id: str, conversation_id: int, guard=None) -> dict:
    """Extra run-config keys that send this run to Langfuse, or {} when tracing is off.

    guard: this turn's guardrail result (app.agent.guardrail.GuardResult), or None.
    Only its decision and score go into the trace, never the message text.
    """
    try:
        handler = _get_handler()
        if handler is None:
            return {}
        metadata = {
            "langfuse_user_id": customer_id,
            "langfuse_session_id": str(conversation_id),
        }
        if guard is not None:
            metadata["guardrail_decision"] = guard.decision
            if guard.score is not None:  # Langfuse drops None values with a warning
                metadata["guardrail_score"] = round(guard.score, 4)
        return {"callbacks": [handler], "metadata": metadata}
    except Exception as e:
        logger.warning("Langfuse tracing skipped for this run (%s)", e)
        return {}


def record_turn_facts(facts: dict) -> None:
    """Record what happened during one customer turn: always in the log, and in the
    Langfuse trace when tracing is on.

    Langfuse 5.3.0 cannot add metadata to a trace that has already started: the
    trace's metadata is written once, when the LangChain handler creates the root
    span. Our facts (a blocked tool loop, an error category, the turn's token
    totals) are only known afterwards. So they are attached as one extra tiny
    observation inside the SAME trace, created from the trace id, and wrapped in
    propagate_attributes so the keys land as trace metadata as well as
    observation metadata. The way the root span is created is not touched.

    Everything in facts is masked here first. Langfuse's own mask hook covers the
    observation's metadata but NOT trace attributes written through
    propagate_attributes, so without this a raw value would reach the trace.

    Limitation: the Langfuse handler is shared by the whole app and only remembers
    the trace it started last, so if two customers' turns overlap inside one
    process, this observation can be attached to the other turn's trace. The facts
    are numbers, a tool name and a masked error string, never customer text.

    Tracing must never change what the agent does, so every failure here is
    swallowed.
    """
    if not facts:
        return

    facts = _masked_facts(facts)
    logger.info("turn facts: %s", json.dumps(facts, default=str, ensure_ascii=False))

    try:
        handler = _get_handler()
        if handler is None:
            return
        trace_id = getattr(handler, "last_trace_id", None)
        if not trace_id:
            return

        from langfuse import get_client, propagate_attributes

        client = get_client(public_key=settings.langfuse_public_key)
        with propagate_attributes(metadata=facts):
            client.start_observation(
                trace_context={"trace_id": trace_id},
                name="turn-facts",
                metadata=facts,
            ).end()
    except Exception as e:
        logger.warning("Turn facts not sent to Langfuse (%s)", e)


def _masked_facts(facts: dict) -> dict:
    """The facts with personal data masked, so neither the log nor the trace can
    carry a phone number or an email that slipped into an error message."""
    try:
        from app.agent import pii_masking

        masked = pii_masking.mask_for_langfuse(data=facts)
        return masked if isinstance(masked, dict) else facts
    except Exception as e:
        logger.warning("Turn facts could not be masked (%s)", e)
        return {"masking": "failed"}
