"""Tests for PII masking of Langfuse traces. No network: spaCy's small model runs locally."""

import copy
import logging

import pytest
from langchain_core.messages import HumanMessage

import app.agent.pii_masking as pii
import app.agent.tracing as tracing_mod
from app.agent.pii_masking import MASKING_FAILED, REDACTED, mask_for_langfuse
from app.config import settings


_CACHED_MASK_TEXT = pii._mask_text  # the real, cached function (some tests replace it)


@pytest.fixture(autouse=True)
def fresh_cache():
    _CACHED_MASK_TEXT.cache_clear()
    yield
    _CACHED_MASK_TEXT.cache_clear()


def mask(data):
    return mask_for_langfuse(data=data)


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


# --- layer 2: regular expressions -------------------------------------------------------------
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


# --- layer 3: Presidio (PERSON and LOCATION only) ----------------------------------------------
def test_person_and_location_are_masked():
    assert mask("Rahul Verma lives in Mumbai") == "<PERSON> lives in <LOCATION>"


def test_other_entity_types_stay():
    text = "Deliver on Monday at 5 pm, I want 2 units"
    assert mask(text) == text


def test_presidio_logs_no_warnings_for_other_labels(caplog):
    with caplog.at_level(logging.WARNING):
        mask("Show me the first 3 phones under 20000 from Samsung, delivered by Monday")
    assert not [r for r in caplog.records if r.name.startswith("presidio")]


def test_prices_and_product_ids_stay_visible():
    text = "PHN001 costs ₹125000 and LAP002 costs Rs 45999; quantity 3"
    assert mask(text) == text


def test_all_layers_on_one_order_message():
    text = ("Deliver to Priya Sharma, phone 9876543210, 12 MG Road, Bengaluru, "
            "Karnataka, pincode 560001, mail priya@example.com")
    out = mask(text)
    for raw in ("Priya", "Sharma", "9876543210", "560001", "priya@example.com", "Bengaluru"):
        assert raw not in out
    assert "<PHONE>" in out and "<PINCODE>" in out and "<EMAIL>" in out and "<PERSON>" in out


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
    data = {"messages": [{"content": "phone 9876543210"}], "phone": "9876543210"}
    before = copy.deepcopy(data)
    mask(data)
    assert data == before


def test_langchain_message_objects_are_masked():
    out = mask([HumanMessage(content="I am Rahul Verma, call 9876543210")])
    assert out[0]["content"] == "I am <PERSON>, call <PHONE>"
    assert out[0]["type"] == "human"


def test_hook_accepts_extra_keyword_arguments():
    assert mask_for_langfuse(data="call 9876543210", field="input") == "call <PHONE>"


# --- fail-closed ---------------------------------------------------------------------------------
def test_failure_on_a_value_sends_masking_failed_and_logs_no_value(monkeypatch, caplog):
    def broken(text):
        raise RuntimeError("boom")

    monkeypatch.setattr(pii, "_mask_text", broken)
    with caplog.at_level(logging.WARNING, logger="app.agent.pii_masking"):
        out = mask({"content": "Rahul Verma 9876543210", "price": 125000})

    assert out == {"content": MASKING_FAILED, "price": 125000}
    assert "Rahul" not in caplog.text and "9876543210" not in caplog.text
    assert "PII masking failed" in caplog.text


def test_presidio_that_cannot_start_fails_closed(monkeypatch):
    def cannot_load():
        raise RuntimeError("Presidio is not available")

    monkeypatch.setattr(pii, "_load_engines", cannot_load)
    assert mask({"content": "Rahul Verma lives here", "n": 3}) == {"content": MASKING_FAILED, "n": 3}


def test_object_that_cannot_be_converted_fails_closed():
    class Weird:
        def model_dump(self):
            raise ValueError("cannot dump")

    assert mask({"x": Weird(), "y": "ok"}) == {"x": MASKING_FAILED, "y": "ok"}


def test_engines_are_loaded_once():
    first = pii._load_engines()
    _CACHED_MASK_TEXT.cache_clear()
    mask("Rahul Verma lives in Mumbai")
    assert pii._load_engines() is first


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
