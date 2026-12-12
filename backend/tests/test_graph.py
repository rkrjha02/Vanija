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
    FIXED_LLM_ERROR_MSG,
    FIXED_RATE_LIMIT_MSG,
    FIXED_ROUND_LIMIT_MSG,
    FIXED_TIMEOUT_MSG,
    REPEATED_CALL_MSG,
)
from app.agent.errors import TOOL_HINTS
from app.agent.loop import resume_after_button, run_agent_loop
from app.config import settings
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


@pytest.fixture
def facts(monkeypatch):
    """Collects what the loop reports about each finished turn (no Langfuse).

    One dict per turn, empty when the turn had nothing worth reporting.
    """
    recorded = []
    monkeypatch.setattr(loop_mod, "record_turn_facts", recorded.append)
    return recorded


@pytest.fixture
def no_repeat_guard(monkeypatch):
    """Turns the repeated-call guard (5C-1) off.

    The round-limit tests below deliberately script the SAME tool call every round.
    They are about the round limit, so the guard is raised out of the way; the guard
    has its own tests.
    """
    monkeypatch.setattr(settings, "max_identical_tool_calls", 99)


def tool_results(data):
    return [json.loads(m["content"]) for m in data.messages if m["role"] == "tool"]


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


def with_usage(response, input_tokens, output_tokens):
    """The same fake response, with the usage numbers a real provider returns."""
    return {**response, "prompt_tokens": input_tokens, "completion_tokens": output_tokens}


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


async def test_tool_crash_tells_the_llm_the_kind_of_failure_and_rolls_back(monkeypatch, data, session, facts):
    fake_tool(monkeypatch, "view_cart", RuntimeError("db down"))
    script_llm(monkeypatch, use_tools(("view_cart", {})), reply("Sorry."))

    result = await run_agent_loop(session, CUSTOMER, "my cart")

    tool_row = next(m for m in data.messages if m["role"] == "tool")
    assert json.loads(tool_row["content"]) == {
        "status": "error",
        "category": "tool_error",
        "message": TOOL_HINTS["tool_error"],
    }
    assert session.rollbacks == 1
    assert result["cards"] == []
    # The exception never reaches the LLM or the customer, only the trace.
    assert "db down" not in tool_row["content"]
    assert facts[-1]["error_category"] == "tool_error"
    assert facts[-1]["error_detail"] == "RuntimeError: db down"


async def test_private_fields_never_reach_the_llm(monkeypatch, data, session):
    fake_tool(monkeypatch, "place_order", order_confirmation(7))
    sent = script_llm(monkeypatch, use_tools(("place_order", {"address_id": 1})), reply("Tap Confirm."))

    await run_agent_loop(session, CUSTOMER, "place order")

    tool_msg = sent[1][-1]
    assert tool_msg["role"] == "tool"
    assert "_private" not in json.loads(tool_msg["content"])


# ── Round limit ──


async def test_round_limit_sends_fixed_message_and_keeps_cards(monkeypatch, data, session, no_repeat_guard):
    cart_calls = fake_tool(monkeypatch, "view_cart", cart_result())
    sent = script_llm(monkeypatch, *[use_tools(("view_cart", {})) for _ in range(6)])

    result = await run_agent_loop(session, CUSTOMER, "loop forever")

    assert result["reply_text"] == FIXED_ROUND_LIMIT_MSG
    assert [c["type"] for c in result["cards"]] == ["cart"]
    assert len(sent) == 5
    assert len(cart_calls) == 5  # the 5th round's tools still run, as before
    assert data.messages[-1]["content"] == FIXED_ROUND_LIMIT_MSG
    assert data.messages[-1]["cards"] == result["cards"]


async def test_reply_in_the_fifth_round_is_allowed(monkeypatch, data, session, no_repeat_guard):
    fake_tool(monkeypatch, "view_cart", cart_result())
    script_llm(monkeypatch, *[use_tools(("view_cart", {})) for _ in range(4)], reply("Done."))

    result = await run_agent_loop(session, CUSTOMER, "four tools then reply")

    assert result["reply_text"] == "Done."


async def test_next_turn_works_after_round_limit(monkeypatch, data, session, no_repeat_guard):
    fake_tool(monkeypatch, "view_cart", cart_result())
    script_llm(monkeypatch, *[use_tools(("view_cart", {})) for _ in range(5)], reply("Fresh turn."))

    await run_agent_loop(session, CUSTOMER, "loop forever")
    result = await run_agent_loop(session, CUSTOMER, "hello again")

    assert result == {"reply_text": "Fresh turn.", "cards": []}


# ── Repeated tool calls (5C-1) ──


async def test_third_identical_tool_call_is_refused(monkeypatch, data, session, facts):
    cart_calls = fake_tool(monkeypatch, "view_cart", cart_result())
    sent = script_llm(
        monkeypatch,
        use_tools(("view_cart", {})),
        use_tools(("view_cart", {})),
        use_tools(("view_cart", {})),
        reply("Your cart has one phone."),
    )

    result = await run_agent_loop(session, CUSTOMER, "what is in my cart?")

    # The first two ran; the third never reached the handler.
    assert len(cart_calls) == 2
    assert tool_results(data)[-1] == {
        "status": "repeated_call",
        "message": REPEATED_CALL_MSG.format(tool_name="view_cart"),
    }
    # The LLM was told, got another round, and answered the customer.
    assert "You already called view_cart" in sent[3][-1]["content"]
    assert result["reply_text"] == "Your cart has one phone."
    assert facts[-1]["loop_detected"] == "view_cart"


async def test_two_identical_tool_calls_still_both_run(monkeypatch, data, session, facts):
    cart_calls = fake_tool(monkeypatch, "view_cart", cart_result())
    script_llm(
        monkeypatch,
        use_tools(("view_cart", {})),
        use_tools(("view_cart", {})),
        reply("Still one phone."),
    )

    result = await run_agent_loop(session, CUSTOMER, "check again")

    assert len(cart_calls) == 2
    assert [r["status"] for r in tool_results(data)] == ["success", "success"]
    assert result["reply_text"] == "Still one phone."
    assert "loop_detected" not in facts[-1]


async def test_same_tool_with_different_arguments_is_allowed(monkeypatch, data, session, facts):
    search_result = {"status": "success", "total_count": 1, "products": [
        {"position": 1, "id": "PHN001", "name": "Phone A", "price": 9999.0},
    ]}
    search_calls = fake_tool(monkeypatch, "search_products", search_result)
    script_llm(
        monkeypatch,
        use_tools(("search_products", {"query": "phones", "max_price": 15000})),
        use_tools(("search_products", {"query": "phones", "max_price": 20000})),
        use_tools(("search_products", {"query": "laptops"})),
        reply("Here is what I found."),
    )

    result = await run_agent_loop(session, CUSTOMER, "show me things")

    assert len(search_calls) == 3  # no false positive
    assert all(r["status"] == "success" for r in tool_results(data))
    assert result["reply_text"] == "Here is what I found."
    assert "loop_detected" not in facts[-1]


async def test_different_tools_in_a_row_are_allowed(monkeypatch, data, session, facts):
    cart_calls = fake_tool(monkeypatch, "view_cart", cart_result())
    address_calls = fake_tool(monkeypatch, "view_saved_addresses", {"status": "empty", "addresses": []})
    script_llm(
        monkeypatch,
        use_tools(("view_cart", {})),
        use_tools(("view_saved_addresses", {})),
        use_tools(("view_cart", {})),
        reply("Tell me your address."),
    )

    result = await run_agent_loop(session, CUSTOMER, "order this")

    assert len(cart_calls) == 2 and len(address_calls) == 1
    assert all(r["status"] in ("success", "empty") for r in tool_results(data))
    assert result["reply_text"] == "Tell me your address."
    assert "loop_detected" not in facts[-1]


async def test_identical_calls_in_one_request_are_refused_after_the_limit(monkeypatch, data, session, facts):
    cart_calls = fake_tool(monkeypatch, "view_cart", cart_result())
    script_llm(
        monkeypatch,
        use_tools(("view_cart", {}), ("view_cart", {}), ("view_cart", {})),
        reply("One phone."),
    )

    await run_agent_loop(session, CUSTOMER, "cart cart cart")

    assert len(cart_calls) == 2
    assert tool_results(data)[-1]["status"] == "repeated_call"
    assert facts[-1]["loop_detected"] == "view_cart"


async def test_a_new_turn_starts_the_repeat_count_again(monkeypatch, data, session, facts):
    cart_calls = fake_tool(monkeypatch, "view_cart", cart_result())
    script_llm(
        monkeypatch,
        use_tools(("view_cart", {})),
        use_tools(("view_cart", {})),
        reply("Two looks."),
        use_tools(("view_cart", {})),
        reply("One more look."),
    )

    await run_agent_loop(session, CUSTOMER, "check my cart")
    result = await run_agent_loop(session, CUSTOMER, "check it again")

    assert len(cart_calls) == 3  # the new turn is not blocked by the old one
    assert result["reply_text"] == "One more look."
    assert all("loop_detected" not in f for f in facts)


# ── LLM failures ──


@pytest.mark.parametrize("error, message, category", [
    (LLMTimeoutError("slow"), FIXED_TIMEOUT_MSG, "timeout"),
    (LLMRateLimitError("429"), FIXED_RATE_LIMIT_MSG, "rate_limit"),
    (LLMResponseError("bad"), FIXED_LLM_ERROR_MSG, "llm_error"),
    (ValueError("anything else"), FIXED_ERROR_MSG, "unknown"),
])
async def test_llm_failure_sends_the_message_for_its_category(
    monkeypatch, data, session, facts, error, message, category
):
    fake_tool(monkeypatch, "view_cart", cart_result())
    script_llm(monkeypatch, use_tools(("view_cart", {})), error)

    result = await run_agent_loop(session, CUSTOMER, "my cart")

    assert result["reply_text"] == message
    assert [c["type"] for c in result["cards"]] == ["cart"]
    assert data.messages[-1]["content"] == message
    assert facts[-1]["error_category"] == category
    assert facts[-1]["error_detail"].startswith(type(error).__name__)


async def test_each_failure_kind_reads_differently(monkeypatch, data, session):
    assert len({FIXED_TIMEOUT_MSG, FIXED_RATE_LIMIT_MSG, FIXED_LLM_ERROR_MSG, FIXED_ERROR_MSG}) == 4


async def test_an_unexpected_crash_still_answers_and_is_saved(monkeypatch, data, session, facts):
    """Design Rule 4: every turn ends with a reply, even one the graph never handled."""
    async def explode(*args, **kwargs):
        raise RuntimeError("checkpointer is gone")

    monkeypatch.setattr(loop_mod._get_graph(), "ainvoke", explode)

    result = await run_agent_loop(session, CUSTOMER, "hello")

    assert result == {"reply_text": FIXED_ERROR_MSG, "cards": []}
    assert session.rollbacks == 1
    assert [(m["role"], m["content"]) for m in data.messages] == [
        ("user", "hello"), ("assistant", FIXED_ERROR_MSG),
    ]
    assert facts[-1] == {
        "error_category": "unknown",
        "error_detail": "RuntimeError: checkpointer is gone",
    }


async def test_a_crash_that_is_a_timeout_says_so(monkeypatch, data, session, facts):
    async def time_out(*args, **kwargs):
        raise TimeoutError()

    monkeypatch.setattr(loop_mod._get_graph(), "ainvoke", time_out)

    result = await run_agent_loop(session, CUSTOMER, "hello")

    assert result["reply_text"] == FIXED_TIMEOUT_MSG
    assert facts[-1]["error_category"] == "timeout"


# ── Per-turn token tracking (5C-3) ──


async def test_tokens_are_added_up_across_the_whole_turn(monkeypatch, data, session, facts):
    fake_tool(monkeypatch, "view_cart", cart_result())
    script_llm(
        monkeypatch,
        with_usage(use_tools(("view_cart", {})), 1200, 40),
        with_usage(reply("One phone, 9,999 rupees."), 1500, 60),
    )

    result = await run_agent_loop(session, CUSTOMER, "what is in my cart?")

    assert result["reply_text"] == "One phone, 9,999 rupees."
    assert facts[-1]["turn_llm_calls"] == 2
    assert facts[-1]["turn_input_tokens"] == 2700
    assert facts[-1]["turn_output_tokens"] == 100
    assert facts[-1]["turn_total_tokens"] == 2800
    assert all(facts[-1][key] > 0 for key in
               ("turn_llm_calls", "turn_input_tokens", "turn_output_tokens", "turn_total_tokens"))


async def test_a_turn_without_usage_data_still_works(monkeypatch, data, session, facts):
    """Some models report no usage. The turn must not error, and no token keys appear."""
    script_llm(monkeypatch, reply("Hello!"))

    result = await run_agent_loop(session, CUSTOMER, "Hi")

    assert result == {"reply_text": "Hello!", "cards": []}
    assert facts[-1] == {"turn_llm_calls": 1}


async def test_unusable_usage_values_are_ignored(monkeypatch, data, session, facts):
    script_llm(monkeypatch, with_usage(reply("Hello!"), None, "not a number"))

    result = await run_agent_loop(session, CUSTOMER, "Hi")

    assert result["reply_text"] == "Hello!"
    assert facts[-1] == {"turn_llm_calls": 1}


async def test_only_one_side_of_the_usage_is_reported(monkeypatch, data, session, facts):
    script_llm(monkeypatch, with_usage(reply("Hello!"), 900, 0))

    await run_agent_loop(session, CUSTOMER, "Hi")

    assert facts[-1]["turn_input_tokens"] == 900
    assert facts[-1]["turn_output_tokens"] == 0
    assert facts[-1]["turn_total_tokens"] == 900


async def test_a_failed_call_is_counted_but_adds_no_tokens(monkeypatch, data, session, facts):
    fake_tool(monkeypatch, "view_cart", cart_result())
    script_llm(
        monkeypatch,
        with_usage(use_tools(("view_cart", {})), 1000, 30),
        LLMTimeoutError("slow"),
    )

    result = await run_agent_loop(session, CUSTOMER, "my cart")

    assert result["reply_text"] == FIXED_TIMEOUT_MSG
    assert facts[-1]["turn_llm_calls"] == 2  # the failed call counts as an invocation
    assert facts[-1]["turn_total_tokens"] == 1030
    assert facts[-1]["error_category"] == "timeout"


async def test_tokens_are_reported_when_the_round_limit_is_hit(
    monkeypatch, data, session, facts, no_repeat_guard
):
    fake_tool(monkeypatch, "view_cart", cart_result())
    script_llm(monkeypatch, *[with_usage(use_tools(("view_cart", {})), 1000, 20) for _ in range(6)])

    result = await run_agent_loop(session, CUSTOMER, "loop forever")

    assert result["reply_text"] == FIXED_ROUND_LIMIT_MSG
    assert facts[-1]["round_limit_reached"] is True
    assert facts[-1]["turn_llm_calls"] == 5
    assert facts[-1]["turn_total_tokens"] == 5100


async def test_each_turn_counts_its_own_tokens(monkeypatch, data, session, facts):
    script_llm(
        monkeypatch,
        with_usage(reply("First."), 100, 10),
        with_usage(reply("Second."), 200, 20),
    )

    await run_agent_loop(session, CUSTOMER, "one")
    await run_agent_loop(session, CUSTOMER, "two")

    assert facts[0]["turn_total_tokens"] == 110
    assert facts[1]["turn_total_tokens"] == 220  # not 330: the count starts again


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
