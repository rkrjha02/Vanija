"""Tests for the LangGraph agent loop and the Confirm-button resume.

No LLM calls and no database: the LLM, the tool handlers and the five data functions
the graph uses are replaced by small in-memory fakes. The data layer and the button
logic have their own tests (test_buttons.py and others).
"""

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from langgraph.checkpoint.memory import InMemorySaver

import app.agent.graph as graph_mod
import app.agent.loop as loop_mod
from app.agent.graph import (
    AWAIT_BUTTON,
    FIXED_ERROR_MSG,
    FIXED_RATE_LIMIT_MSG,
    FIXED_ROUND_LIMIT_MSG,
    FIXED_TIMEOUT_MSG,
)
from app.agent.loop import resume_after_button, run_agent_loop
from app.providers.langchain_llm import LLMRateLimitError, LLMResponseError, LLMTimeoutError
from app.tools.registry import ALL_HANDLERS

CUSTOMER = "cust-1"


class FakeSession:
    def __init__(self):
        self.rollbacks = 0

    async def rollback(self):
        self.rollbacks += 1


class FakeData:
    """Stands in for the messages and conversations tables."""

    def __init__(self):
        self.messages: list[dict] = []
        self.shown_products: list = []

    async def save_message(self, session, conversation_id, turn_id, role,
                           content=None, tool_calls=None, tool_call_id=None, cards=None):
        self.messages.append({
            "turn_id": turn_id, "role": role, "content": content,
            "tool_calls": tool_calls, "tool_call_id": tool_call_id, "cards": cards or None,
        })

    async def get_recent_messages(self, session, conversation_id, limit):
        rows = [m for m in self.messages if m["role"] in ("user", "assistant") and m["content"] is not None]
        return [{"role": m["role"], "content": m["content"]} for m in rows[-limit:]]

    async def get_turn_messages(self, session, conversation_id, turn_id):
        out = []
        for m in self.messages:
            if m["turn_id"] != turn_id:
                continue
            msg = {"role": m["role"], "content": m["content"]}
            if m["tool_calls"]:
                msg["tool_calls"] = m["tool_calls"]
            if m["tool_call_id"]:
                msg["tool_call_id"] = m["tool_call_id"]
            out.append(msg)
        return out

    async def get_or_create_conversation(self, session, customer_id):
        return {"id": 1, "customer_id": customer_id,
                "shown_products": self.shown_products, "last_search_context": None}

    async def update_shown_products(self, session, conversation_id, shown_products):
        self.shown_products = shown_products


@pytest.fixture
def data(monkeypatch):
    fake = FakeData()
    monkeypatch.setattr(graph_mod, "save_message", fake.save_message)
    monkeypatch.setattr(graph_mod, "get_turn_messages", fake.get_turn_messages)
    monkeypatch.setattr(graph_mod, "update_shown_products", fake.update_shown_products)
    monkeypatch.setattr(loop_mod, "save_message", fake.save_message)
    monkeypatch.setattr(loop_mod, "get_recent_messages", fake.get_recent_messages)
    monkeypatch.setattr(loop_mod, "get_or_create_conversation", fake.get_or_create_conversation)
    monkeypatch.setattr(loop_mod, "_graph", None)
    loop_mod.use_checkpointer(InMemorySaver())
    return fake


@pytest.fixture
def session():
    return FakeSession()


def script_llm(monkeypatch, *responses):
    """The fake LLM answers with these responses in order and records what it was sent."""
    sent = []

    async def fake_call_llm(messages, tools):
        sent.append(messages)
        response = responses[len(sent) - 1]
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(graph_mod, "call_llm", fake_call_llm)
    return sent


def reply(text):
    return {"reply_text": text, "tool_calls": []}


def use_tools(*calls):
    return {
        "reply_text": None,
        "tool_calls": [{"id": f"call-{uuid.uuid4().hex[:8]}", "name": name, "arguments": args}
                       for name, args in calls],
    }


def fake_tool(monkeypatch, name, result_or_fn):
    """Replace one tool's handler. Returns the list of argument dicts it was called with."""
    calls = []

    async def handler(session, args, customer_id, **kwargs):
        calls.append(args)
        if isinstance(result_or_fn, Exception):
            raise result_or_fn
        return result_or_fn() if callable(result_or_fn) else json.loads(json.dumps(result_or_fn))

    monkeypatch.setitem(ALL_HANDLERS[name], "handle", handler)
    return calls


def cart_result():
    return {"status": "success", "items": [{"product_id": "PHN001", "name": "Phone A", "quantity": 1,
                                             "unit_price": 9999.0, "line_total": 9999.0, "problem": ""}],
            "cart_total": 9999.0, "has_problems": False}


def order_confirmation(pending_id):
    def build():
        return {
            "status": "confirmation_required",
            "summary": {"items": [], "cart_total": 9999.0, "delivery": {}, "payment": "Cash on Delivery"},
            "_private": {"pending_id": pending_id,
                         "expires_at": datetime.now(timezone.utc) + timedelta(minutes=15),
                         "is_new_address": True},
        }
    return build


def record_button(monkeypatch, name, *results):
    calls = []

    async def fake(session, customer_id, *args):
        calls.append((customer_id, *args))
        return results[min(len(calls), len(results)) - 1]

    monkeypatch.setattr(graph_mod, name, fake)
    return calls


async def thread_state(session):
    return await loop_mod._get_graph().aget_state(loop_mod._config(1, session, CUSTOMER))


# ── The loop itself ──


async def test_plain_reply_is_returned_and_saved(monkeypatch, data, session):
    sent = script_llm(monkeypatch, reply("Hello! How can I help?"))

    result = await run_agent_loop(session, CUSTOMER, "Hi")

    assert result == {"reply_text": "Hello! How can I help?", "cards": []}
    assert [(m["role"], m["content"]) for m in data.messages] == [
        ("user", "Hi"), ("assistant", "Hello! How can I help?"),
    ]
    # Same LLM input as the old loop: system prompt, recent history (which already
    # holds the new message), then the new message again.
    assert sent[0][0]["role"] == "system"
    assert sent[0][1:] == [{"role": "user", "content": "Hi"}, {"role": "user", "content": "Hi"}]


async def test_search_updates_state_block_for_the_next_round(monkeypatch, data, session):
    search_result = {"status": "success", "total_count": 7, "products": [
        {"position": 1, "id": "PHN001", "name": "Phone A", "price": 9999.0},
        {"position": 2, "id": "PHN002", "name": "Phone B", "price": 14999.0},
    ]}
    fake_tool(monkeypatch, "search_products", search_result)
    sent = script_llm(
        monkeypatch,
        use_tools(("search_products", {"query": "phones", "max_price": 15000})),
        reply("Here are two phones."),
    )

    result = await run_agent_loop(session, CUSTOMER, "phones under 15000")

    assert result["reply_text"] == "Here are two phones."
    assert [c["type"] for c in result["cards"]] == ["products"]
    assert data.shown_products[0]["products"][1] == {"position": 2, "id": "PHN002", "name": "Phone B"}
    second_round_system = sent[1][0]["content"]
    assert "Latest list" in second_round_system
    assert "showed results 1-5 of 7 total" in second_round_system
    # Round 2 sees round 1's tool request and result.
    assert [m["role"] for m in sent[1][-2:]] == ["assistant", "tool"]


async def test_validation_error_stops_the_remaining_tools(monkeypatch, data, session):
    cart_calls = fake_tool(monkeypatch, "view_cart", cart_result())
    script_llm(
        monkeypatch,
        use_tools(("search_products", {"query": "  "}), ("view_cart", {})),
        reply("What are you looking for?"),
    )

    await run_agent_loop(session, CUSTOMER, "show me")

    tool_rows = [m for m in data.messages if m["role"] == "tool"]
    assert len(tool_rows) == 1
    assert json.loads(tool_rows[0]["content"]) == {"status": "error", "message": "query is required"}
    assert cart_calls == []


async def test_tool_crash_gives_generic_error_and_rolls_back(monkeypatch, data, session):
    fake_tool(monkeypatch, "view_cart", RuntimeError("db down"))
    script_llm(monkeypatch, use_tools(("view_cart", {})), reply("Sorry."))

    result = await run_agent_loop(session, CUSTOMER, "my cart")

    tool_row = next(m for m in data.messages if m["role"] == "tool")
    assert json.loads(tool_row["content"]) == {"status": "error", "message": "Something went wrong. Please try again."}
    assert session.rollbacks == 1
    assert result["cards"] == []


async def test_private_fields_never_reach_the_llm(monkeypatch, data, session):
    fake_tool(monkeypatch, "place_order", order_confirmation(7))
    sent = script_llm(monkeypatch, use_tools(("place_order", {"address_id": 1})), reply("Tap Confirm."))

    await run_agent_loop(session, CUSTOMER, "place order")

    tool_msg = sent[1][-1]
    assert tool_msg["role"] == "tool"
    assert "_private" not in json.loads(tool_msg["content"])


# ── Round limit ──


async def test_round_limit_sends_fixed_message_and_keeps_cards(monkeypatch, data, session):
    cart_calls = fake_tool(monkeypatch, "view_cart", cart_result())
    sent = script_llm(monkeypatch, *[use_tools(("view_cart", {})) for _ in range(6)])

    result = await run_agent_loop(session, CUSTOMER, "loop forever")

    assert result["reply_text"] == FIXED_ROUND_LIMIT_MSG
    assert [c["type"] for c in result["cards"]] == ["cart"]
    assert len(sent) == 5
    assert len(cart_calls) == 5  # the 5th round's tools still run, as before
    assert data.messages[-1]["content"] == FIXED_ROUND_LIMIT_MSG
    assert data.messages[-1]["cards"] == result["cards"]


async def test_reply_in_the_fifth_round_is_allowed(monkeypatch, data, session):
    fake_tool(monkeypatch, "view_cart", cart_result())
    script_llm(monkeypatch, *[use_tools(("view_cart", {})) for _ in range(4)], reply("Done."))

    result = await run_agent_loop(session, CUSTOMER, "four tools then reply")

    assert result["reply_text"] == "Done."


async def test_next_turn_works_after_round_limit(monkeypatch, data, session):
    fake_tool(monkeypatch, "view_cart", cart_result())
    script_llm(monkeypatch, *[use_tools(("view_cart", {})) for _ in range(5)], reply("Fresh turn."))

    await run_agent_loop(session, CUSTOMER, "loop forever")
    result = await run_agent_loop(session, CUSTOMER, "hello again")

    assert result == {"reply_text": "Fresh turn.", "cards": []}


# ── LLM failures ──


@pytest.mark.parametrize("error, message", [
    (LLMTimeoutError("slow"), FIXED_TIMEOUT_MSG),
    (LLMRateLimitError("429"), FIXED_RATE_LIMIT_MSG),
    (LLMResponseError("bad"), FIXED_ERROR_MSG),
    (ValueError("anything else"), FIXED_ERROR_MSG),
])
async def test_llm_failure_sends_fixed_message(monkeypatch, data, session, error, message):
    fake_tool(monkeypatch, "view_cart", cart_result())
    script_llm(monkeypatch, use_tools(("view_cart", {})), error)

    result = await run_agent_loop(session, CUSTOMER, "my cart")

    assert result["reply_text"] == message
    assert [c["type"] for c in result["cards"]] == ["cart"]
    assert data.messages[-1]["content"] == message


# ── Confirm buttons ──


async def test_order_confirmation_pauses_and_tap_resumes(monkeypatch, data, session):
    fake_tool(monkeypatch, "place_order", order_confirmation(7))
    script_llm(monkeypatch, use_tools(("place_order", {"address_id": 1})), reply("Tap Confirm."))
    placed = {"status": "placed", "message": "Order #1 is placed.", "cards": [{"type": "order_placed"}]}
    confirm_calls = record_button(monkeypatch, "confirm_order", placed)

    result = await run_agent_loop(session, CUSTOMER, "place my order")

    assert result["reply_text"] == "Tap Confirm."
    assert result["cards"][0]["type"] == "order_confirmation"
    assert result["cards"][0]["pending_id"] == 7
    state = await thread_state(session)
    assert state.next == (AWAIT_BUTTON,)
    assert state.interrupts[0].value == {"kind": "order", "pending_id": 7}

    tap = {"kind": "order", "pending_id": 7, "save_address": True}
    assert await resume_after_button(session, CUSTOMER, tap) == placed
    assert confirm_calls == [(CUSTOMER, 7, True)]
    assert (await thread_state(session)).next == ()


async def test_double_tap_goes_straight_to_the_button_logic(monkeypatch, data, session):
    fake_tool(monkeypatch, "place_order", order_confirmation(7))
    script_llm(monkeypatch, use_tools(("place_order", {"address_id": 1})), reply("Tap Confirm."))
    placed = {"status": "placed", "message": "placed", "cards": []}
    already = {"status": "already_placed", "message": "already", "cards": []}
    confirm_calls = record_button(monkeypatch, "confirm_order", placed, already)
    await run_agent_loop(session, CUSTOMER, "place my order")

    tap = {"kind": "order", "pending_id": 7, "save_address": False}
    first = await resume_after_button(session, CUSTOMER, tap)
    second = await resume_after_button(session, CUSTOMER, tap)

    assert (first["status"], second["status"]) == ("placed", "already_placed")
    assert len(confirm_calls) == 2


async def test_tap_on_an_older_card_does_not_resume_the_newer_one(monkeypatch, data, session):
    fake_tool(monkeypatch, "place_order", order_confirmation(7))
    script_llm(monkeypatch, use_tools(("place_order", {"address_id": 1})), reply("Tap Confirm."))
    expired = {"status": "needs_reconfirm", "message": "expired", "cards": []}
    confirm_calls = record_button(monkeypatch, "confirm_order", expired)
    await run_agent_loop(session, CUSTOMER, "place my order")

    await resume_after_button(session, CUSTOMER, {"kind": "order", "pending_id": 3, "save_address": False})

    assert confirm_calls == [(CUSTOMER, 3, False)]
    assert (await thread_state(session)).interrupts[0].value == {"kind": "order", "pending_id": 7}


async def test_new_message_while_paused_drops_the_pause(monkeypatch, data, session):
    fake_tool(monkeypatch, "place_order", order_confirmation(7))
    script_llm(monkeypatch, use_tools(("place_order", {"address_id": 1})), reply("Tap Confirm."), reply("Sure."))
    placed = {"status": "placed", "message": "placed", "cards": []}
    confirm_calls = record_button(monkeypatch, "confirm_order", placed)
    await run_agent_loop(session, CUSTOMER, "place my order")

    result = await run_agent_loop(session, CUSTOMER, "wait, one question")

    assert result == {"reply_text": "Sure.", "cards": []}
    assert (await thread_state(session)).next == ()
    # The card from before still works, through the direct path.
    tap = {"kind": "order", "pending_id": 7, "save_address": False}
    assert (await resume_after_button(session, CUSTOMER, tap))["status"] == "placed"
    assert confirm_calls == [(CUSTOMER, 7, False)]


async def test_needs_reconfirm_waits_for_the_fresh_card(monkeypatch, data, session):
    fake_tool(monkeypatch, "place_order", order_confirmation(7))
    script_llm(monkeypatch, use_tools(("place_order", {"address_id": 1})), reply("Tap Confirm."))
    fresh_card = {"type": "order_confirmation", "pending_id": 8, "summary": {}, "expires_at": "x",
                  "show_save_address": False}
    reconfirm = {"status": "needs_reconfirm", "message": "changed", "cards": [fresh_card]}
    placed = {"status": "placed", "message": "placed", "cards": []}
    confirm_calls = record_button(monkeypatch, "confirm_order", reconfirm, placed)
    await run_agent_loop(session, CUSTOMER, "place my order")

    first = await resume_after_button(session, CUSTOMER, {"kind": "order", "pending_id": 7, "save_address": False})
    state = await thread_state(session)

    assert first == reconfirm
    assert state.interrupts[0].value == {"kind": "order", "pending_id": 8}
    await resume_after_button(session, CUSTOMER, {"kind": "order", "pending_id": 8, "save_address": False})
    assert confirm_calls == [(CUSTOMER, 7, False), (CUSTOMER, 8, False)]
    assert (await thread_state(session)).next == ()


async def test_cancel_confirmation_pauses_and_tap_resumes(monkeypatch, data, session):
    fake_tool(monkeypatch, "cancel_order", {"status": "confirmation_required", "order_id": 12,
                                            "items": [{"name": "Phone A", "quantity": 1}], "total": 9999.0})
    script_llm(monkeypatch, use_tools(("cancel_order", {"order_id": 12})), reply("Tap Yes, cancel order."))
    cancelled = {"status": "cancelled", "message": "Order #12 is cancelled.", "cards": []}
    cancel_calls = record_button(monkeypatch, "confirm_cancel", cancelled)

    result = await run_agent_loop(session, CUSTOMER, "cancel order 12")

    assert result["cards"][0]["type"] == "cancel_confirmation"
    assert await resume_after_button(session, CUSTOMER, {"kind": "cancel", "order_id": 12}) == cancelled
    assert cancel_calls == [(CUSTOMER, 12)]


async def test_confirmation_in_the_last_round_still_pauses(monkeypatch, data, session):
    fake_tool(monkeypatch, "view_cart", cart_result())
    fake_tool(monkeypatch, "place_order", order_confirmation(7))
    script_llm(
        monkeypatch,
        *[use_tools(("view_cart", {})) for _ in range(3)],
        use_tools(("place_order", {"address_id": 1})),
        reply("Tap Confirm."),
    )

    result = await run_agent_loop(session, CUSTOMER, "place it")

    assert result["reply_text"] == "Tap Confirm."
    assert (await thread_state(session)).next == (AWAIT_BUTTON,)


async def test_another_customer_cannot_resume_the_pause(monkeypatch, data, session):
    fake_tool(monkeypatch, "place_order", order_confirmation(7))
    script_llm(monkeypatch, use_tools(("place_order", {"address_id": 1})), reply("Tap Confirm."))
    not_found = {"status": "not_found", "message": "not found", "cards": []}
    confirm_calls = record_button(monkeypatch, "confirm_order", not_found)
    await run_agent_loop(session, CUSTOMER, "place my order")

    tap = {"kind": "order", "pending_id": 7, "save_address": False}
    await resume_after_button(session, "someone-else", tap)

    assert confirm_calls == [("someone-else", 7, False)]
    assert (await thread_state(session)).next == (AWAIT_BUTTON,)
