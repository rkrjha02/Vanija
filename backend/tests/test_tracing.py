"""Tests for Langfuse tracing. No LLM, no network, no Langfuse.

Tracing must never change what the agent does: when it is off the run config is the same
as before, and a tracer that fails on every step still gives the same replies.
"""

import logging

from langchain_core.callbacks import BaseCallbackHandler

import app.agent.loop as loop_mod
import app.agent.tracing as tracing_mod
from app.agent.loop import resume_after_button, run_agent_loop
from app.agent.tracing import record_turn_facts, tracing_config
from app.config import settings
from tests.test_graph import (  # noqa: F401  (data and session are fixtures)
    CUSTOMER,
    data,
    order_confirmation,
    record_button,
    reply,
    script_llm,
    session,
    use_tools,
    fake_tool,
)


class BrokenTracer(BaseCallbackHandler):
    """A tracer that throws on every event, like a Langfuse bug would.

    It records each event first, so a test can prove the tracer was really called.
    """

    def __init__(self):
        self.calls = []

    def _fail(self, event):
        self.calls.append(event)
        raise RuntimeError("tracer broken")

    def on_chain_start(self, *args, **kwargs):
        self._fail("chain_start")

    def on_chain_end(self, *args, **kwargs):
        self._fail("chain_end")

    def on_chain_error(self, *args, **kwargs):
        self._fail("chain_error")


def turn_tracing_on(monkeypatch, build):
    monkeypatch.setattr(settings, "langfuse_public_key", "pk-test")
    monkeypatch.setattr(settings, "langfuse_secret_key", "sk-test")
    monkeypatch.setattr(tracing_mod, "_build_handler", build)


def test_no_keys_means_no_tracing(session):
    assert tracing_config(CUSTOMER, 1) == {}
    config = loop_mod._config(1, session, CUSTOMER)
    assert set(config) == {"configurable", "recursion_limit"}


def test_keys_set_adds_handler_and_ids(monkeypatch, session):
    handler = object()
    turn_tracing_on(monkeypatch, lambda: handler)

    config = loop_mod._config(42, session, CUSTOMER)

    assert config["callbacks"] == [handler]
    assert config["metadata"] == {"langfuse_user_id": CUSTOMER, "langfuse_session_id": "42"}
    # The agent's own settings are unchanged.
    assert config["configurable"]["thread_id"] == "conv-42"
    assert config["configurable"]["session"] is session


def test_handler_is_built_once(monkeypatch):
    builds = []
    turn_tracing_on(monkeypatch, lambda: builds.append(1) or object())

    tracing_config(CUSTOMER, 1)
    tracing_config(CUSTOMER, 2)

    assert len(builds) == 1


def test_failed_start_turns_tracing_off_without_retrying(monkeypatch, caplog):
    builds = []

    def build():
        builds.append(1)
        raise ValueError("bad keys")

    turn_tracing_on(monkeypatch, build)

    with caplog.at_level(logging.WARNING):
        assert tracing_config(CUSTOMER, 1) == {}
        assert tracing_config(CUSTOMER, 1) == {}

    assert len(builds) == 1
    assert "Langfuse tracing is off" in caplog.text


async def test_broken_tracer_does_not_change_the_reply(monkeypatch, data, session):
    tracer = BrokenTracer()
    turn_tracing_on(monkeypatch, lambda: tracer)
    script_llm(monkeypatch, reply("Hello! How can I help?"))

    result = await run_agent_loop(session, CUSTOMER, "Hi")

    assert result == {"reply_text": "Hello! How can I help?", "cards": []}
    assert "chain_start" in tracer.calls  # the tracer really ran, and failed, during the turn


async def test_broken_tracer_does_not_break_the_confirm_button(monkeypatch, data, session):
    tracer = BrokenTracer()
    turn_tracing_on(monkeypatch, lambda: tracer)
    fake_tool(monkeypatch, "place_order", order_confirmation(7))
    script_llm(monkeypatch, use_tools(("place_order", {"address_id": 1})), reply("Tap Confirm."))
    placed = {"status": "placed", "message": "Order #1 is placed.", "cards": [{"type": "order_placed"}]}
    confirm_calls = record_button(monkeypatch, "confirm_order", placed)

    result = await run_agent_loop(session, CUSTOMER, "place my order")
    assert result["cards"][0]["type"] == "order_confirmation"
    calls_before_tap = len(tracer.calls)

    tap = {"kind": "order", "pending_id": 7, "save_address": True}
    assert await resume_after_button(session, CUSTOMER, tap) == placed
    assert confirm_calls == [(CUSTOMER, 7, True)]
    assert len(tracer.calls) > calls_before_tap  # the resume was traced too


# ── Turn facts (5C-1 and 5C-3) ──


def test_turn_facts_with_no_keys_only_logs(caplog):
    """Tracing off: the facts still reach the log, and nothing raises."""
    with caplog.at_level(logging.INFO, logger="app.agent.tracing"):
        record_turn_facts({"turn_total_tokens": 2800, "turn_llm_calls": 2})

    assert "turn_total_tokens" in caplog.text
    assert "2800" in caplog.text


def test_empty_turn_facts_are_not_logged(caplog):
    with caplog.at_level(logging.INFO, logger="app.agent.tracing"):
        record_turn_facts({})

    assert caplog.text == ""


def test_a_broken_langfuse_client_does_not_raise(monkeypatch, caplog):
    """The facts are observability only: a Langfuse failure must stay silent."""
    class FakeHandler:
        last_trace_id = "0123456789abcdef0123456789abcdef"

    monkeypatch.setattr(tracing_mod, "_get_handler", lambda: FakeHandler())

    def broken_get_client(*args, **kwargs):
        raise RuntimeError("langfuse is down")

    import langfuse

    monkeypatch.setattr(langfuse, "get_client", broken_get_client)

    with caplog.at_level(logging.WARNING, logger="app.agent.tracing"):
        record_turn_facts({"loop_detected": "view_cart"})

    assert "not sent to Langfuse" in caplog.text


def test_no_trace_id_yet_is_not_an_error(monkeypatch):
    class FakeHandler:
        last_trace_id = None

    monkeypatch.setattr(tracing_mod, "_get_handler", lambda: FakeHandler())
    record_turn_facts({"loop_detected": "view_cart"})  # must simply do nothing


def test_facts_are_masked_before_they_leave(monkeypatch, caplog):
    """Langfuse's mask hook does not cover trace attributes, so the facts are
    masked here. Numbers must come through untouched."""
    sent = {}

    class FakeObservation:
        def end(self):
            pass

    class FakeClient:
        def start_observation(self, *, trace_context, name, metadata):
            sent.update(metadata)
            return FakeObservation()

    class FakeHandler:
        last_trace_id = "0123456789abcdef0123456789abcdef"

    import langfuse

    monkeypatch.setattr(tracing_mod, "_get_handler", lambda: FakeHandler())
    monkeypatch.setattr(langfuse, "get_client", lambda *a, **k: FakeClient())

    with caplog.at_level(logging.INFO, logger="app.agent.tracing"):
        record_turn_facts({
            "error_detail": "RuntimeError: failed for 9876543210 at buyer@example.com",
            "turn_total_tokens": 2800,
            "turn_llm_calls": 2,
        })

    assert "9876543210" not in sent["error_detail"]
    assert "buyer@example.com" not in sent["error_detail"]
    assert "<PHONE>" in sent["error_detail"] and "<EMAIL>" in sent["error_detail"]
    assert sent["turn_total_tokens"] == 2800 and sent["turn_llm_calls"] == 2
    # The log must not carry it either.
    assert "9876543210" not in caplog.text
