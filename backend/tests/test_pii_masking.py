"""Tests for PII masking of Langfuse traces. No network: spaCy's small model runs locally."""

import copy
import json
import logging

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

import app.agent.pii_masking as pii
import app.agent.tracing as tracing_mod
from app.agent.pii_masking import (
    MASKING_FAILED,
    MASKING_PENDING,
    REDACTED,
    mask_for_langfuse,
    refresh_allow_list,
    set_allow_list,
)
from app.config import settings

CATALOGUE = [
    "Samsung", "Xiaomi", "OnePlus", "JBL", "boAt", "Realme",
    "OnePlus 12R", "Xiaomi Redmi Note 13", "boAt Rockerz 450", "JBL Tune 520BT", "Samsung Galaxy M15",
]


@pytest.fixture(scope="module", autouse=True)
def engines_loaded():
    """Load Presidio once for this module (synchronously, instead of the background thread)."""
    if pii._engines is None:
        pii._preload()
    assert pii._engines is not None


_CACHED = (pii._mask_free_text, pii._mask_regex)  # the real cached functions (some tests replace them)


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    monkeypatch.setattr(pii, "_allow_words", frozenset())
    monkeypatch.setattr(pii, "_allow_list_checked_at", None)
    for cached in _CACHED:
        cached.cache_clear()
    yield
    for cached in _CACHED:
        cached.cache_clear()


def mask(data):
    return mask_for_langfuse(data=data)


def user(text):
    """A customer message as Langfuse's LLM spans send it."""
    return {"role": "user", "content": text}


def said(text):
    """Mask text as a customer message and return the masked text."""
    return mask(user(text))["content"]


# --- layer 1: key names ------------------------------------------------------------------
def test_values_under_personal_keys_are_redacted():
    data = {
        "delivery_name": "Priya Sharma", "delivery_phone": "9876543210", "address_line": "12 MG Road",
        "city": "Bengaluru", "state": "Karnataka", "pincode": "560001", "recipient_name": "Priya",
        "phone": "9876543210", "email": "a@b.com", "password": "hunter22",
        "refresh_token": "eyJ...", "access_token": "eyJ...",
    }
    assert mask(data) == {key: REDACTED for key in data}


def test_key_match_ignores_case_and_redacts_whole_nested_values():
    data = {"Phone": {"number": "9876543210"}, "CITY": ["Pune"], "order_id": 7}
    assert mask(data) == {"Phone": REDACTED, "CITY": REDACTED, "order_id": 7}


def test_personal_keys_are_redacted_inside_messages_too():
    message = {"role": "assistant", "content": "", "tool_calls": [
        {"name": "place_order", "args": {"delivery_phone": "9876543210", "pincode": "560001", "address_id": 3}},
    ]}
    args = mask(message)["tool_calls"][0]["args"]
    assert args == {"delivery_phone": REDACTED, "pincode": REDACTED, "address_id": 3}


# --- layer 2: regular expressions (everywhere) ----------------------------------------------
@pytest.mark.parametrize("phone", [
    "9876543210", "+91 98765 43210", "+91-9876543210", "+919876543210",
    "919876543210", "09876543210", "98765-43210", "6123456789",
])
def test_indian_mobile_numbers_are_masked(phone):
    assert mask(f"call me on {phone} please") == "call me on <PHONE> please"


@pytest.mark.parametrize("text", [
    "5876543210 is not a mobile",       # starts with 5
    "PHN001 costs 125000",             # product ID and price
    "order 98765432101",               # 11 digits
    "ref ORD9876543210X",              # inside a word
    "qty 3, total 249999",             # quantity and price
    "id 3f2a1c9e-9876-5432-10ab-4c5d6e7f8a9b",  # UUID
])
def test_numbers_that_are_not_phones_stay(text):
    assert mask(text) == text


def test_email_is_masked():
    assert mask("mail priya.s+shop@example.co.in now") == "mail <EMAIL> now"


@pytest.mark.parametrize("text, expected", [
    ("pincode 560001", "pincode <PINCODE>"),
    ("PIN: 560001", "PIN: <PINCODE>"),
    ("my pin code is 110001.", "my pin code is <PINCODE>."),
    ("postal code: 400001", "postal code: <PINCODE>"),
])
def test_pincode_with_context_is_masked(text, expected):
    assert mask(text) == expected


@pytest.mark.parametrize("text", [
    "deliver to area 560001",
    "price 125000",
    "pin it for later, the total is 125000 rupees",  # "pin" more than 20 characters before
    "spinning 560001",                              # "pin" inside another word
])
def test_six_digit_numbers_without_context_stay(text):
    assert mask(text) == text


def test_key_names_and_regex_apply_inside_json_tool_results():
    tool = {"role": "tool", "content": '{"phone": "x", "note": "call 9876543210"}', "tool_call_id": "c1"}
    assert json.loads(mask(tool)["content"]) == {"phone": REDACTED, "note": "call <PHONE>"}


@pytest.mark.parametrize("text", [
    '{"city": "Pune", broken',          # not valid JSON
    "[note] call 9876543210",            # starts with [ but is not JSON
])
def test_text_that_is_not_json_gets_the_regex_layer_only(text):
    tool = {"role": "tool", "content": text, "tool_call_id": "c1"}
    assert mask(tool)["content"] == text.replace("9876543210", "<PHONE>")


def test_json_scalars_are_left_as_text():
    assert mask('"Pune"') == '"Pune"'
    assert mask("125000") == "125000"


# --- order data with a full delivery address -----------------------------------------------------
ADDRESS = {"name": "Priya Sharma", "phone": "9876543210", "address_line": "12 MG Road",
           "city": "Bengaluru", "state": "Karnataka", "pincode": "560001"}
PERSONAL = ("Priya", "Sharma", "9876543210", "MG Road", "Bengaluru", "Karnataka", "560001")


def _view_orders_result() -> dict:
    """Like handle_view_orders: the tool result and its order_list card share the same orders."""
    orders = [{
        "position": 1, "order_id": 4127, "status": "placed", "date": "11 Dec 2026",
        "address": f"{ADDRESS['address_line']}, {ADDRESS['city']}",
        "total": 72998.0,
        "items": [{"name": "OnePlus 12R", "quantity": 1, "price": 42999.0},
                  {"name": "boAt Rockerz 450", "quantity": 2, "price": 14999.5}],
    }]
    return {"status": "success", "orders": orders, "_card": {"type": "order_list", "orders": orders}}


def _assert_order_data_masked(masked_text: str) -> None:
    for raw in PERSONAL:
        assert raw not in masked_text, raw
    for visible in ("OnePlus 12R", "boAt Rockerz 450", "42999", "14999.5", "72998", "4127"):
        assert visible in masked_text, visible


def test_view_orders_tool_result_as_json_text():
    result = _view_orders_result()
    result.pop("_card")  # the graph removes it before saving the tool message
    message = ToolMessage(content=json.dumps(result), tool_call_id="c1")
    out = mask({"messages": [message]})["messages"][0]["content"]
    _assert_order_data_masked(out)
    assert json.loads(out)["orders"][0]["address"] == REDACTED


def test_order_list_card_in_graph_state():
    card = _view_orders_result()["_card"]
    out = mask({"cards": [card], "user_text": "show my orders"})
    _assert_order_data_masked(json.dumps(out))
    assert out["cards"][0]["orders"][0]["address"] == REDACTED
    assert out["cards"][0]["orders"][0]["items"][0]["name"] == "OnePlus 12R"


def test_place_order_summary_and_confirmation_card_mask_the_delivery():
    summary = {"items": [{"name": "OnePlus 12R", "quantity": 1, "unit_price": 42999.0, "line_total": 42999.0}],
               "cart_total": 42999.0, "delivery": dict(ADDRESS), "payment": "Cash on Delivery"}
    result = {"status": "confirmation_required", "summary": summary}
    card = {"type": "order_confirmation", "summary": summary, "pending_id": 88,
            "expires_at": "2026-12-11T12:15:00", "show_save_address": True}
    tool = {"role": "tool", "content": json.dumps(result), "tool_call_id": "c1"}

    for out in (mask(tool)["content"], json.dumps(mask({"cards": [card]}))):
        for raw in PERSONAL:
            assert raw not in out, raw
        assert "OnePlus 12R" in out and "42999" in out and "Cash on Delivery" in out


def test_order_placed_button_card_masks_the_delivery():
    card = {"type": "order_placed", "order_id": 4127, "status": "placed", "total": 42999.0,
            "items": [{"name": "OnePlus 12R", "quantity": 1, "price": 42999.0}], "delivery": dict(ADDRESS)}
    out = mask(card)
    assert out["delivery"] == REDACTED
    assert (out["order_id"], out["items"][0]["name"]) == (4127, "OnePlus 12R")


def test_saved_addresses_tool_result_as_json_text():
    result = {"status": "success", "addresses": [{
        "id": 3, "recipient_name": "Priya Sharma", "phone": "9876543210", "address_line": "12 MG Road",
        "city": "Bengaluru", "state": "Karnataka", "pincode": "560001", "is_default": True}]}
    out = mask({"role": "tool", "content": json.dumps(result), "tool_call_id": "c1"})["content"]
    for raw in PERSONAL:
        assert raw not in out, raw
    assert json.loads(out)["addresses"][0]["id"] == 3


@pytest.mark.parametrize("key", ["address_short", "delivery_address_line", "delivery_city",
                                 "delivery_state", "delivery_pincode"])
def test_order_row_keys_are_redacted(key):
    assert mask({key: "x", "order_id": 1}) == {key: REDACTED, "order_id": 1}


# --- layer 3: Presidio, only on free text written by people -----------------------------------
def test_person_and_location_are_masked_in_customer_messages():
    assert said("Rahul Verma lives in Mumbai") == "<PERSON> lives in <LOCATION>"


def test_assistant_replies_are_masked():
    reply = {"role": "assistant", "content": "Your order for Rahul Verma will reach Mumbai."}
    assert mask(reply)["content"] == "Your order for <PERSON> will reach <LOCATION>."


def test_langchain_messages_in_graph_state():
    state = {
        "messages": [
            SystemMessage(content="You help Rahul Verma in Mumbai."),
            HumanMessage(content="I am Rahul Verma from Mumbai"),
            AIMessage(content="Rahul Verma, your order is confirmed."),
            ToolMessage(content="Rahul Verma, Mumbai", tool_call_id="c1"),
        ],
        "user_text": "I am Rahul Verma from Mumbai",
        "final_reply": "Goodbye, Rahul Verma.",
    }
    out = mask(state)
    system, human, ai, tool = out["messages"]
    assert system["content"] == "You help Rahul Verma in Mumbai."   # system prompt: no Presidio
    assert human["content"] == "I am <PERSON> from <LOCATION>"
    assert ai["content"] == "<PERSON>, your order is confirmed."
    assert tool["content"] == "Rahul Verma, Mumbai"                 # tool result: no Presidio
    assert out["user_text"] == "I am <PERSON> from <LOCATION>"
    assert out["final_reply"] == "Goodbye, <PERSON>."


def test_no_presidio_on_system_prompt_tool_definitions_arguments_and_results():
    generation_input = [
        {"role": "system", "content": "You are the shop assistant for Rahul Verma in Mumbai."},
        {"role": "tool", "content": {"name": "search_products", "description": "Find Rahul Verma products"}},
        {"role": "assistant", "content": "", "tool_calls": [
            {"name": "search_products", "args": {"keyword": "gift for Rahul Verma"}}]},
        {"role": "tool", "content": "Results for Rahul Verma in Mumbai", "tool_call_id": "c1"},
    ]
    assert mask(generation_input) == generation_input


def test_bare_strings_get_no_presidio():
    assert mask("Rahul Verma lives in Mumbai") == "Rahul Verma lives in Mumbai"


def test_content_parts_of_a_customer_message_are_masked():
    message = {"role": "user", "content": [{"type": "text", "text": "I am Rahul Verma"}]}
    assert mask(message)["content"][0]["text"] == "I am <PERSON>"


def test_other_entity_types_stay():
    text = "Deliver on Monday at 5 pm, I want 2 units"
    assert said(text) == text


def test_presidio_logs_no_warnings_for_other_labels(caplog):
    with caplog.at_level(logging.WARNING):
        said("Show me the first 3 phones under 20000 from Samsung, delivered by Monday")
    assert not [r for r in caplog.records if r.name.startswith("presidio")]


def test_prices_and_product_ids_stay_visible():
    text = "PHN001 costs ₹125000 and LAP002 costs Rs 45999; quantity 3"
    assert said(text) == text


def test_all_layers_on_one_order_message():
    text = ("Deliver to Priya Sharma, phone 9876543210, 12 MG Road, Bengaluru, "
            "Karnataka, pincode 560001, mail priya@example.com")
    out = said(text)
    for raw in ("Priya", "Sharma", "9876543210", "560001", "priya@example.com", "Bengaluru"):
        assert raw not in out
    assert "<PHONE>" in out and "<PINCODE>" in out and "<EMAIL>" in out and "<PERSON>" in out


# --- catalogue allow-list -------------------------------------------------------------------------
@pytest.mark.parametrize("product", ["OnePlus 12R", "Xiaomi Redmi Note 13", "boAt Rockerz 450", "JBL Tune 520BT"])
def test_product_names_stay_visible(product):
    set_allow_list(CATALOGUE)
    assert said(f"Add the {product} to my cart") == f"Add the {product} to my cart"
    assert said(product) == product


def test_allow_list_matches_whole_words_ignoring_case():
    set_allow_list(CATALOGUE)
    assert said("add the ONEPLUS 12r") == "add the ONEPLUS 12r"


def test_personal_data_is_still_masked_with_the_allow_list():
    set_allow_list(CATALOGUE)
    out = said("Deliver to Priya Sharma, MG Road, Bengaluru")
    for raw in ("Priya", "Sharma", "Bengaluru"):
        assert raw not in out
    assert "<PERSON>" in out and "<LOCATION>" in out


def test_mixed_match_keeps_only_the_catalogue_word():
    set_allow_list(CATALOGUE)
    results = [type("R", (), {"entity_type": "PERSON", "start": 0, "end": 13, "score": 0.85})()]
    kept = pii._without_catalogue_words("Rahul Samsung", results)
    assert [(r.start, r.end) for r in kept] == [(0, 5)]


def test_changing_the_allow_list_clears_cached_results():
    text = "Add the boAt Rockerz 450 to my cart"
    assert said(text) != text  # without the list, spaCy calls "Rockerz" a name
    set_allow_list(CATALOGUE)
    assert said(text) == text


async def test_allow_list_is_loaded_lazily_and_refreshed_at_most_every_10_minutes(monkeypatch):
    import app.data.products as products

    loads = []

    async def fake_terms(session):
        loads.append(1)
        return CATALOGUE

    monkeypatch.setattr(products, "get_catalogue_terms", fake_terms)
    clock = [1000.0]
    monkeypatch.setattr(pii.time, "monotonic", lambda: clock[0])

    await refresh_allow_list(session=None)
    await refresh_allow_list(session=None)
    clock[0] += 599
    await refresh_allow_list(session=None)
    assert len(loads) == 1
    assert "rockerz" in pii._allow_words

    clock[0] += 2
    await refresh_allow_list(session=None)
    assert len(loads) == 2


async def test_allow_list_failure_keeps_the_old_list(monkeypatch, caplog):
    import app.data.products as products

    set_allow_list(CATALOGUE)

    async def broken(session):
        raise RuntimeError("db down")

    monkeypatch.setattr(products, "get_catalogue_terms", broken)
    with caplog.at_level(logging.WARNING, logger="app.agent.pii_masking"):
        await refresh_allow_list(session=None)
    assert "rockerz" in pii._allow_words
    assert "could not load the catalogue allow-list" in caplog.text


# --- structure ---------------------------------------------------------------------------------
def test_nested_dicts_and_lists_are_masked_and_numbers_kept():
    data = {
        "messages": [{"role": "user", "content": "I am Rahul Verma, 9876543210"}],
        "tool_calls": [{"name": "add_to_cart", "args": {"product_id": "PHN001", "quantity": 2}}],
        "price": 125000, "ok": True, "missing": None, "ratio": 0.5,
        "pair": ("call 9876543210", 3),
    }
    out = mask(data)
    assert out["messages"][0]["content"] == "I am <PERSON>, <PHONE>"
    assert out["tool_calls"] == [{"name": "add_to_cart", "args": {"product_id": "PHN001", "quantity": 2}}]
    assert (out["price"], out["ok"], out["missing"], out["ratio"]) == (125000, True, None, 0.5)
    assert out["pair"] == ["call <PHONE>", 3]


def test_the_original_data_is_never_changed():
    data = {"messages": [{"role": "user", "content": "Rahul Verma 9876543210"}], "phone": "9876543210"}
    before = copy.deepcopy(data)
    mask(data)
    assert data == before


def test_langchain_message_objects_are_masked():
    out = mask([HumanMessage(content="I am Rahul Verma, call 9876543210")])
    assert out[0]["content"] == "I am <PERSON>, call <PHONE>"
    assert out[0]["type"] == "human"


def test_hook_accepts_extra_keyword_arguments():
    assert mask_for_langfuse(data="call 9876543210", field="input") == "call <PHONE>"


# --- background preload and pending -----------------------------------------------------------------
def test_free_text_is_pending_until_presidio_is_ready(monkeypatch):
    monkeypatch.setattr(pii, "_engines", None)
    monkeypatch.setattr(pii, "_preload_thread", object())  # a load is "in progress"
    data = {"messages": [user("I am Rahul Verma, call 9876543210")],
            "system": "call 9876543210", "phone": "9876543210"}

    out = mask(data)

    assert out["messages"][0]["content"] == MASKING_PENDING  # never the raw free text
    assert out["system"] == "call <PHONE>"                   # layers 1 and 2 still apply
    assert out["phone"] == REDACTED


def test_masker_starts_the_preload_if_nothing_did(monkeypatch):
    monkeypatch.setattr(pii, "_engines", None)
    monkeypatch.setattr(pii, "_preload_thread", None)
    started = []
    monkeypatch.setattr(pii, "_preload", lambda: started.append(1))

    assert said("Rahul Verma") == MASKING_PENDING
    pii._preload_thread.join(timeout=5)
    assert started == [1]


def test_preload_runs_in_a_background_thread(monkeypatch):
    import threading

    monkeypatch.setattr(pii, "_engines", None)
    monkeypatch.setattr(pii, "_preload_thread", None)
    release = threading.Event()
    monkeypatch.setattr(pii, "_preload", lambda: release.wait(5))

    pii.start_preload()  # returns at once even though loading "takes" up to 5 s
    assert pii._preload_thread.is_alive()
    release.set()
    pii._preload_thread.join(timeout=5)


def test_startup_preload_only_with_langfuse_keys(monkeypatch):
    calls = []
    monkeypatch.setattr(pii, "start_preload", lambda: calls.append(1))

    monkeypatch.setattr(settings, "langfuse_public_key", "")
    tracing_mod.start_masking_preload()
    assert calls == []

    monkeypatch.setattr(settings, "langfuse_public_key", "pk-test")
    monkeypatch.setattr(settings, "langfuse_secret_key", "sk-test")
    tracing_mod.start_masking_preload()
    assert calls == [1]


# --- fail-closed ---------------------------------------------------------------------------------
def test_failure_on_a_value_sends_masking_failed_and_logs_no_value(monkeypatch, caplog):
    def broken(text):
        raise RuntimeError("boom")

    monkeypatch.setattr(pii, "_mask_free_text", broken)
    with caplog.at_level(logging.WARNING, logger="app.agent.pii_masking"):
        out = mask({"messages": [user("Rahul Verma 9876543210")], "price": 125000})

    assert out == {"messages": [{"role": "user", "content": MASKING_FAILED}], "price": 125000}
    assert "Rahul" not in caplog.text and "9876543210" not in caplog.text
    assert "PII masking failed" in caplog.text


def test_presidio_that_cannot_start_fails_closed(monkeypatch):
    monkeypatch.setattr(pii, "_engines", None)
    monkeypatch.setattr(pii, "_engines_failed", True)
    assert mask({"messages": [user("Rahul Verma lives here")], "n": 3}) == {
        "messages": [{"role": "user", "content": MASKING_FAILED}], "n": 3,
    }


def test_object_that_cannot_be_converted_fails_closed():
    class Weird:
        def model_dump(self):
            raise ValueError("cannot dump")

    assert mask({"x": Weird(), "y": "ok"}) == {"x": MASKING_FAILED, "y": "ok"}


# --- wiring --------------------------------------------------------------------------------------
def test_langfuse_client_is_built_with_the_mask(monkeypatch):
    import langfuse
    import langfuse.langchain

    built = {}
    monkeypatch.setattr(langfuse, "Langfuse", lambda **kwargs: built.update(kwargs))
    monkeypatch.setattr(langfuse.langchain, "CallbackHandler", lambda **kwargs: "handler")
    monkeypatch.setattr(settings, "langfuse_public_key", "pk-test")
    monkeypatch.setattr(settings, "langfuse_secret_key", "sk-test")

    assert tracing_mod._build_handler() == "handler"
    assert built["mask"] is mask_for_langfuse
