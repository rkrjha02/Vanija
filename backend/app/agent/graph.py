import json
import logging

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.types import interrupt

from app.agent.buttons import confirm_cancel, confirm_order
from app.agent.cards import add_card, awaiting_button, build_card
from app.agent.prompt import build_messages
from app.agent.state_block import format_state_block, update_state_block
from app.agent.validation import validate_tool_call
from app.data.conversations import update_shown_products
from app.data.messages import get_turn_messages, save_message
from app.providers.langchain_llm import (
    LLMRateLimitError,
    LLMResponseError,
    LLMTimeoutError,
    call_llm,
)
from app.tools.definitions import get_tool_definitions
from app.tools.product_tools import build_search_label
from app.tools.registry import ALL_HANDLERS as TOOL_HANDLERS

logger = logging.getLogger(__name__)

FIXED_ROUND_LIMIT_MSG = "Sorry, I couldn't finish that. Please check your cart and try again."
FIXED_TIMEOUT_MSG = "Sorry, I'm having trouble right now. Please try again."
FIXED_RATE_LIMIT_MSG = "We're a bit busy right now. Please try again in a minute."
FIXED_ERROR_MSG = "Sorry, something went wrong. Please try again."

AWAIT_BUTTON = "await_button"


class AgentState(MessagesState):
    customer_id: str
    conversation_id: int
    turn_id: str
    user_text: str
    recent: list[dict]
    shown_products: list
    last_search_context: dict | None
    cards: list[dict]
    awaiting: dict | None
    final_reply: str | None
    button_result: dict | None


def _session(config: RunnableConfig):
    # The database session cannot be saved in a checkpoint, so it travels in the config.
    return config["configurable"]["session"]


async def call_llm_node(state: AgentState, config: RunnableConfig) -> dict:
    session = _session(config)
    conv_id = state["conversation_id"]
    turn_id = state["turn_id"]

    state_text = format_state_block(state["shown_products"], state["last_search_context"])
    turn_messages = await get_turn_messages(session, conv_id, turn_id)
    current_turn = [m for m in turn_messages if m["role"] != "user"]
    user_msg = {"role": "user", "content": state["user_text"]}
    llm_messages = build_messages(state_text, state["recent"], [user_msg] + format_for_llm(current_turn))

    try:
        llm_response = await call_llm(llm_messages, get_tool_definitions())
    except LLMTimeoutError:
        return await _fixed_reply(session, state, FIXED_TIMEOUT_MSG)
    except LLMRateLimitError:
        return await _fixed_reply(session, state, FIXED_RATE_LIMIT_MSG)
    except (LLMResponseError, Exception) as e:
        logger.error("LLM error: %s", e)
        return await _fixed_reply(session, state, FIXED_ERROR_MSG)

    if not llm_response["tool_calls"]:
        reply_text = llm_response["reply_text"] or ""
        await save_message(session, conv_id, turn_id, "assistant", content=reply_text, cards=state["cards"])
        return {"messages": [AIMessage(content=reply_text)], "final_reply": reply_text}

    tool_calls = [
        {"id": tc["id"], "name": tc["name"], "arguments": tc["arguments"]}
        for tc in llm_response["tool_calls"]
    ]
    await save_message(
        session, conv_id, turn_id, "assistant",
        content=llm_response.get("reply_text"),
        tool_calls=tool_calls,
    )
    return {"messages": [AIMessage(
        content=llm_response.get("reply_text") or "",
        tool_calls=[{"id": tc["id"], "name": tc["name"], "args": tc["arguments"]} for tc in tool_calls],
    )]}


async def _fixed_reply(session, state: AgentState, message: str) -> dict:
    await save_message(
        session, state["conversation_id"], state["turn_id"], "assistant",
        content=message, cards=state["cards"],
    )
    return {"messages": [AIMessage(content=message)], "final_reply": message}


async def execute_tools_node(state: AgentState, config: RunnableConfig) -> dict:
    session = _session(config)
    customer_id = state["customer_id"]
    conv_id = state["conversation_id"]
    turn_id = state["turn_id"]
    cards = list(state["cards"])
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

        try:
            handler = TOOL_HANDLERS[tc["name"]]["handle"]
            if tc["name"] == "search_products":
                tool_result = await handler(session, cleaned_args, customer_id, conversation_id=conv_id)
            else:
                tool_result = await handler(session, cleaned_args, customer_id)
        except Exception as e:
            logger.error("Tool error in %s: %s", tc["name"], e)
            await session.rollback()
            tool_result = {"status": "error", "message": "Something went wrong. Please try again."}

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
