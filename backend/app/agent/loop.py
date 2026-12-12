import logging
import uuid

from langchain_core.messages import HumanMessage, RemoveMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import GraphRecursionError
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.types import Command
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import guardrail, pii_masking
from app.agent.errors import classify_error, masked_detail, message_for
from app.agent.graph import AWAIT_BUTTON, FIXED_ROUND_LIMIT_MSG, build_graph, press_button
from app.agent.tracing import record_turn_facts, tracing_config
from app.config import settings
from app.data.conversations import get_or_create_conversation
from app.data.messages import get_recent_messages, save_message

logger = logging.getLogger(__name__)

_graph = None


def use_checkpointer(checkpointer: BaseCheckpointSaver) -> None:
    global _graph
    _graph = build_graph(checkpointer)


def _get_graph():
    # The app sets a Postgres checkpointer at startup; scripts that run the loop
    # without the app (the LLM test set) get one that lives in memory.
    if _graph is None:
        use_checkpointer(InMemorySaver())
    return _graph


def _config(
    conversation_id: int,
    session: AsyncSession,
    customer_id: str,
    guard: guardrail.GuardResult | None = None,
) -> dict:
    return {
        "configurable": {"thread_id": f"conv-{conversation_id}", "session": session},
        # One round = one call_llm step + one execute_tools step.
        "recursion_limit": 2 * settings.max_rounds,
        # Langfuse callbacks, user/session IDs and the guardrail result; empty when tracing is off.
        **tracing_config(customer_id, conversation_id, guard),
    }


async def run_agent_loop(
    session: AsyncSession,
    customer_id: str,
    message_text: str,
) -> dict:
    conversation = await get_or_create_conversation(session, customer_id)
    conv_id = conversation["id"]
    turn_id = str(uuid.uuid4())

    await save_message(session, conv_id, turn_id, "user", content=message_text)

    # Input guardrail. Monitor mode only records the result (log + trace metadata);
    # block mode answers a high-score message with a fixed reply, with no LLM call and
    # no graph run. Button taps (resume_after_button) are not checked.
    guard = None
    if settings.guardrails_enabled:
        guard = await guardrail.check_message(message_text)
        if guard.decision == "blocked":
            await save_message(session, conv_id, turn_id, "assistant", content=guardrail.BLOCKED_REPLY)
            return {"reply_text": guardrail.BLOCKED_REPLY, "cards": []}

    recent = await get_recent_messages(session, conv_id, settings.recent_messages_count)

    graph = _get_graph()
    config = _config(conv_id, session, customer_id, guard)
    if "callbacks" in config:
        # Tracing is on: keep the masker's product-name allow-list fresh (one small
        # read at most every 10 minutes).
        await pii_masking.refresh_allow_list(session)
    turn_start = {
        "messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), HumanMessage(content=message_text)],
        "customer_id": customer_id,
        "conversation_id": conv_id,
        "turn_id": turn_id,
        "user_text": message_text,
        "recent": recent,
        "shown_products": conversation["shown_products"],
        "last_search_context": conversation["last_search_context"],
        "cards": [],
        "tool_signatures": [],
        "loop_detected": None,
        "error_category": None,
        "error_detail": None,
        "turn_input_tokens": 0,
        "turn_output_tokens": 0,
        "turn_llm_calls": 0,
        "awaiting": None,
        "final_reply": None,
        "button_result": None,
    }

    try:
        final = await graph.ainvoke(turn_start, config)
    except GraphRecursionError:
        values = (await graph.aget_state(config)).values
        cards = values["cards"]
        await save_message(session, conv_id, turn_id, "assistant", content=FIXED_ROUND_LIMIT_MSG, cards=cards)
        record_turn_facts(turn_facts(values, round_limit_reached=True))
        return {"reply_text": FIXED_ROUND_LIMIT_MSG, "cards": cards}
    except Exception as e:
        # Anything the graph did not handle itself. The customer still gets an
        # answer that says what to do next, and it is saved like any reply.
        category = classify_error(e)
        detail = masked_detail(e)
        logger.error("Turn failed (%s): %s", category, detail)
        message = message_for(category)
        await session.rollback()
        await save_message(session, conv_id, turn_id, "assistant", content=message)
        record_turn_facts({"error_category": category, "error_detail": detail})
        return {"reply_text": message, "cards": []}

    record_turn_facts(turn_facts(final))
    return {"reply_text": final["final_reply"], "cards": final["cards"]}


def turn_facts(values: dict, round_limit_reached: bool = False) -> dict:
    """What is worth knowing about the finished turn, for the log and for Langfuse."""
    facts: dict = {}
    if values.get("loop_detected"):
        facts["loop_detected"] = values["loop_detected"]
    if values.get("error_category"):
        facts["error_category"] = values["error_category"]
    if values.get("error_detail"):
        facts["error_detail"] = values["error_detail"]
    if round_limit_reached:
        facts["round_limit_reached"] = True

    # Token use of the whole turn, for spotting expensive turns in Langfuse later.
    # Observability only: nothing is cut off, and a model that reports no usage
    # simply leaves the token keys out.
    calls = values.get("turn_llm_calls") or 0
    if calls:
        facts["turn_llm_calls"] = calls
        input_tokens = values.get("turn_input_tokens") or 0
        output_tokens = values.get("turn_output_tokens") or 0
        if input_tokens or output_tokens:
            facts["turn_input_tokens"] = input_tokens
            facts["turn_output_tokens"] = output_tokens
            facts["turn_total_tokens"] = input_tokens + output_tokens
    return facts


async def resume_after_button(session: AsyncSession, customer_id: str, tap: dict) -> dict:
    """Handle a Confirm or "Yes, cancel order" tap.

    tap is {"kind": "order", "pending_id", "save_address"} or {"kind": "cancel", "order_id"}.
    """
    conversation = await get_or_create_conversation(session, customer_id)
    graph = _get_graph()
    config = _config(conversation["id"], session, customer_id)

    snapshot = await graph.aget_state(config)
    if _is_waiting_for(snapshot, customer_id, tap):
        final = await graph.ainvoke(Command(resume=tap), config)
        return final["button_result"]

    # An older card, a second tap, or a card shown before a newer message: the graph
    # is not paused for this tap, so press the button directly. The result is the same.
    return await press_button(session, customer_id, tap)


def _is_waiting_for(snapshot, customer_id: str, tap: dict) -> bool:
    if snapshot.next != (AWAIT_BUTTON,) or not snapshot.interrupts:
        return False
    if snapshot.values.get("customer_id") != customer_id:
        return False
    waiting = snapshot.interrupts[0].value
    return all(tap.get(key) == value for key, value in waiting.items())
