import json
import logging

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.types import interrupt

from app.agent.buttons import confirm_cancel, confirm_order
from app.agent.cards import add_card, awaiting_button, build_card
from app.agent.errors import classify_error, masked_detail, message_for, tool_hint
from app.agent.prompt import build_messages
from app.agent.state_block import format_state_block, update_state_block
from app.agent.validation import validate_tool_call
from app.config import settings
from app.data.conversations import update_shown_products
from app.data.messages import get_turn_messages, save_message
from app.providers.langchain_llm import call_llm
from app.tools.definitions import get_tool_definitions
from app.tools.product_tools import build_search_label
from app.tools.registry import ALL_HANDLERS as TOOL_HANDLERS

logger = logging.getLogger(__name__)

FIXED_ROUND_LIMIT_MSG = "Sorry, I couldn't finish that. Please check your cart and try again."

# The failure messages live in app/agent/errors.py, one per kind of failure, so the
# same failure always reads the same way wherever it is caught.
FIXED_TIMEOUT_MSG = message_for("timeout")
FIXED_RATE_LIMIT_MSG = message_for("rate_limit")
FIXED_LLM_ERROR_MSG = message_for("llm_error")
FIXED_ERROR_MSG = message_for("unknown")

# Sent to the LLM in place of running the same tool with the same arguments again.
# It goes back as that tool call's RESULT, not as a system message: the next request
# is rebuilt from the saved turn messages, and a tool call with no result would make
# the provider reject the whole request.
REPEATED_CALL_MSG = (
    "You already called {tool_name} with these arguments and got the same result. "
    "Try a different approach or respond to the customer."
)

AWAIT_BUTTON = "await_button"


class AgentState(MessagesState):
    customer_id: str
    conversation_id: int
    turn_id: str
    user_text: str
    recent: list[dict]
    shown_products: list
    last_search_context: dict | None
    # Long-term memory blocks for the prompt (empty strings when memory is off or empty).
    memory_profile_block: str
    memory_summary_block: str
    cards: list[dict]
    tool_signatures: list[str]
    loop_detected: str | None
    error_category: str | None
    error_detail: str | None
    turn_input_tokens: int
    turn_output_tokens: int
    turn_llm_calls: int
    awaiting: dict | None
    final_reply: str | None
    button_result: dict | None


def _token_count(value) -> int:
    """A usage number as a whole number, or 0 when the model did not report one.

    Token tracking is observability only, so anything unusable is ignored rather
    than allowed to break the turn.
    """
    try:
        count = int(value)
    except (TypeError, ValueError):
        return 0
    return count if count > 0 else 0


def _tool_signature(name: str, args: dict) -> str:
    """One short string standing for "this tool with exactly these arguments"."""
    return name + "|" + json.dumps(args, sort_keys=True, default=str)


def _is_repeated_call(signatures: list[str], signature: str) -> bool:
    """True when this same call already ran the allowed number of times in a row."""
    limit = settings.max_identical_tool_calls
    if limit < 1 or len(signatures) < limit:
        return False
    return all(earlier == signature for earlier in signatures[-limit:])


def _session(config: RunnableConfig):
    # The database session cannot be saved in a checkpoint, so it travels in the config.
    return config["configurable"]["session"]


async def call_llm_node(state: AgentState, config: RunnableConfig) -> dict:
    session = _session(config)
    conv_id = state["conversation_id"]
    turn_id = state["turn_id"]

    # Counted before the call, so a call that fails is still counted as one
    # invocation (with no tokens): a turn that timed out five times is visible.
    counters = {
        "turn_llm_calls": (state.get("turn_llm_calls") or 0) + 1,
        "turn_input_tokens": state.get("turn_input_tokens") or 0,
        "turn_output_tokens": state.get("turn_output_tokens") or 0,
    }

    state_text = format_state_block(state["shown_products"], state["last_search_context"])
    turn_messages = await get_turn_messages(session, conv_id, turn_id)
    current_turn = [m for m in turn_messages if m["role"] != "user"]
    user_msg = {"role": "user", "content": state["user_text"]}
    llm_messages = build_messages(
        state_text,
        state["recent"],
        [user_msg] + format_for_llm(current_turn),
        profile_block=state.get("memory_profile_block") or "",
        summary_block=state.get("memory_summary_block") or "",
    )

    try:
        llm_response = await call_llm(llm_messages, get_tool_definitions())
    except Exception as e:
        category = classify_error(e)
        detail = masked_detail(e)
        if category in ("timeout", "rate_limit"):
            logger.warning("LLM %s: %s", category, detail)
        else:
            logger.error("LLM %s: %s", category, detail)
        return {**counters, **await _fixed_reply(session, state, message_for(category), category, detail)}

    counters["turn_input_tokens"] += _token_count(llm_response.get("prompt_tokens"))
    counters["turn_output_tokens"] += _token_count(llm_response.get("completion_tokens"))

    if not llm_response["tool_calls"]:
        reply_text = llm_response["reply_text"] or ""
        await save_message(session, conv_id, turn_id, "assistant", content=reply_text, cards=state["cards"])
        return {**counters, "messages": [AIMessage(content=reply_text)], "final_reply": reply_text}

    tool_calls = [
        {"id": tc["id"], "name": tc["name"], "arguments": tc["arguments"]}
        for tc in llm_response["tool_calls"]
    ]
    await save_message(
        session, conv_id, turn_id, "assistant",
        content=llm_response.get("reply_text"),
        tool_calls=tool_calls,
    )
    return {**counters, "messages": [AIMessage(
        content=llm_response.get("reply_text") or "",
        tool_calls=[{"id": tc["id"], "name": tc["name"], "args": tc["arguments"]} for tc in tool_calls],
    )]}


async def _fixed_reply(
    session,
    state: AgentState,
    message: str,
    category: str | None = None,
    detail: str | None = None,
) -> dict:
    await save_message(
        session, state["conversation_id"], state["turn_id"], "assistant",
        content=message, cards=state["cards"],
    )
    return {
        "messages": [AIMessage(content=message)],
        "final_reply": message,
        "error_category": category,
        "error_detail": detail,
    }


async def execute_tools_node(state: AgentState, config: RunnableConfig) -> dict:
    session = _session(config)
    customer_id = state["customer_id"]
    conv_id = state["conversation_id"]
    turn_id = state["turn_id"]
    cards = list(state["cards"])
    tool_signatures = list(state.get("tool_signatures") or [])
    loop_detected = state.get("loop_detected")
    error_category = state.get("error_category")
    error_detail = state.get("error_detail")
    shown_products = state["shown_products"]
    last_search_context = state["last_search_context"]
    awaiting = state["awaiting"]
    tool_messages = []

    async def save_tool_result(tool_call_id: str, tool_result: dict) -> None:
        content = json.dumps(tool_result)
        await save_message(session, conv_id, turn_id, "tool", content=content, tool_call_id=tool_call_id)
        tool_messages.append(ToolMessage(content=content, tool_call_id=tool_call_id))

    for tc in state["messages"][-1].tool_calls:
        cleaned_args, error = validate_tool_call(tc["name"], tc["args"])

        if error:
            await save_tool_result(tc["id"], {"status": "error", "message": error})
            break

        signature = _tool_signature(tc["name"], cleaned_args)
        if _is_repeated_call(tool_signatures, signature):
            # Safety net inside the round limit: stop the same call going round again
            # and tell the LLM, which then gets one round to do something else.
            logger.warning("Repeated tool call refused: %s", tc["name"])
            loop_detected = loop_detected or tc["name"]
            await save_tool_result(tc["id"], {
                "status": "repeated_call",
                "message": REPEATED_CALL_MSG.format(tool_name=tc["name"]),
            })
            break
        tool_signatures.append(signature)

        try:
            handler = TOOL_HANDLERS[tc["name"]]["handle"]
            if tc["name"] == "search_products":
                tool_result = await handler(session, cleaned_args, customer_id, conversation_id=conv_id)
            else:
                tool_result = await handler(session, cleaned_args, customer_id)
        except Exception as e:
            category = classify_error(e, default="tool_error")
            detail = masked_detail(e)
            logger.error("Tool %s failed (%s): %s", tc["name"], category, detail)
            await session.rollback()
            error_category = error_category or category
            error_detail = error_detail or detail
            # The LLM gets the kind of failure and a route out, never the exception.
            tool_result = {"status": "error", "category": category, "message": tool_hint(category)}

        card = build_card(tc["name"], tool_result)
        if card:
            add_card(cards, card)
            awaiting = awaiting_button(card) or awaiting
        tool_result.pop("_private", None)
        tool_result.pop("_card", None)

        await save_tool_result(tc["id"], tool_result)

        if tc["name"] == "search_products" and tool_result["status"] == "success":
            label = build_search_label(cleaned_args)
            shown_products = update_state_block(shown_products, tool_result["products"], label)
            await update_shown_products(session, conv_id, shown_products)
            last_search_context = {
                "query": cleaned_args["query"].strip(),
                "offset": cleaned_args.get("offset") or 0,
                "total_count": tool_result.get("total_count", 0),
                "filters": {
                    k: v for k, v in {
                        "brand": cleaned_args.get("brand"),
                        "category": cleaned_args.get("category"),
                        "min_price": cleaned_args.get("min_price"),
                        "max_price": cleaned_args.get("max_price"),
                    }.items() if v is not None
                },
            }

    return {
        "messages": tool_messages,
        "cards": cards,
        "tool_signatures": tool_signatures,
        "loop_detected": loop_detected,
        "error_category": error_category,
        "error_detail": error_detail,
        "awaiting": awaiting,
        "shown_products": shown_products,
        "last_search_context": last_search_context,
    }


async def await_button_node(state: AgentState, config: RunnableConfig) -> dict:
    # Nothing may change data before interrupt(): on resume this node runs again from the top.
    tap = interrupt(state["awaiting"])
    result = await press_button(_session(config), state["customer_id"], tap)
    awaiting = None
    if result["status"] == "needs_reconfirm":
        awaiting = awaiting_button(result["cards"][0])
    return {"button_result": result, "awaiting": awaiting}


async def press_button(session, customer_id: str, tap: dict) -> dict:
    if tap["kind"] == "order":
        return await confirm_order(session, customer_id, tap["pending_id"], tap["save_address"])
    return await confirm_cancel(session, customer_id, tap["order_id"])


def route_after_llm(state: AgentState) -> str:
    last = state["messages"][-1]
    if isinstance(last, AIMessage) and last.tool_calls:
        return "execute_tools"
    if state["awaiting"]:
        return AWAIT_BUTTON
    return END


def route_after_button(state: AgentState) -> str:
    return AWAIT_BUTTON if state["awaiting"] else END


def build_graph(checkpointer: BaseCheckpointSaver):
    graph = StateGraph(AgentState)
    graph.add_node("call_llm", call_llm_node)
    graph.add_node("execute_tools", execute_tools_node)
    graph.add_node(AWAIT_BUTTON, await_button_node)
    graph.add_edge(START, "call_llm")
    graph.add_conditional_edges("call_llm", route_after_llm, ["execute_tools", AWAIT_BUTTON, END])
    graph.add_edge("execute_tools", "call_llm")
    graph.add_conditional_edges(AWAIT_BUTTON, route_after_button, [AWAIT_BUTTON, END])
    return graph.compile(checkpointer=checkpointer)


def format_for_llm(turn_messages: list[dict]) -> list[dict]:
    formatted = []
    for msg in turn_messages:
        if msg["role"] == "assistant":
            entry = {"role": "assistant", "content": msg.get("content") or ""}
            if msg.get("tool_calls"):
                entry["tool_calls"] = [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": json.dumps(tc["arguments"]),
                        },
                    }
                    for tc in msg["tool_calls"]
                ]
            formatted.append(entry)
        elif msg["role"] == "tool":
            formatted.append({
                "role": "tool",
                "content": msg["content"],
                "tool_call_id": msg["tool_call_id"],
            })
    return formatted
