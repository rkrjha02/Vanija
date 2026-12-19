"""Tests for Step 6 memory: trigger, validation, consolidation, optimistic save,
failure isolation, context building, and delete_customer_memory.

Mocked LLM: no real Gemini calls. settings.memory_enabled is turned back on only inside
these tests via the memory_enabled marker (autouse no_memory fixture in conftest.py
skips the disable for marked tests).
"""

import asyncio
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from langgraph.store.memory import InMemoryStore
from sqlalchemy import select

from app.agent.memory import (
    CustomerProfile,
    MemoryUpdate,
    _field_has_value,
    _merge_updated_at,
    _select_batch,
    _truncate_summary,
    _validate,
    maybe_run_memory_update,
    run_memory_update_now,
)
from app.agent.prompt import build_messages, format_profile_block, format_summary_block
from app.config import settings
from app.data.conversations import (
    get_summary_state,
    update_summary_if_unchanged,
)
from app.data.models import Conversation, Customer, Message, User
from app.data.store import delete_customer_memory
from app.tools.definitions import VALID_CATEGORIES

pytestmark = pytest.mark.memory_enabled


# ---------- helpers ---------------------------------------------------------------------------

async def _make_customer_and_conv(session, customer_id: str = "mem-cust") -> int:
    """Seed one user+customer+conversation, return conversation_id."""
    user_id = f"user-{uuid.uuid4().hex[:8]}"
    session.add(User(id=user_id, email=f"{user_id}@ex.com", name="Test", password_hash="x"))
    await session.flush()
    session.add(Customer(id=customer_id, user_id=user_id))
    await session.flush()
    conv = Conversation(customer_id=customer_id, shown_products=[])
    session.add(conv)
    await session.commit()
    await session.refresh(conv)
    return conv.id


async def _add_messages(session, conv_id: int, count: int) -> list[int]:
    """Alternate user/assistant messages, oldest first. Returns the inserted ids in order."""
    turn = str(uuid.uuid4())
    ids = []
    for i in range(count):
        role = "user" if i % 2 == 0 else "assistant"
        msg = Message(
            conversation_id=conv_id,
            turn_id=turn,
            role=role,
            content=f"{role} msg {i}",
        )
        session.add(msg)
        await session.flush()
        ids.append(msg.id)
    await session.commit()
    return ids


def _rows(ids: list[int], count: int) -> list[tuple[int, str, str]]:
    """Fake row tuples for _select_batch."""
    return [
        (ids[i], "user" if i % 2 == 0 else "assistant", f"c{i}")
        for i in range(count)
    ]


@pytest.fixture
def memory_on(monkeypatch):
    """This whole file's tests run with memory_enabled=True (the autouse disable is skipped
    for memory_enabled-marked tests). This fixture only pins common sub-settings."""
    monkeypatch.setattr(settings, "memory_enabled", True)
    monkeypatch.setattr(settings, "recent_message_window", 6)
    monkeypatch.setattr(settings, "summary_trigger_messages", 6)
    monkeypatch.setattr(settings, "summary_batch_max_messages", 30)
    monkeypatch.setattr(settings, "summary_max_chars", 800)


@pytest.fixture
async def store():
    """A LangGraph InMemoryStore: same aget/aput/adelete API as AsyncPostgresStore."""
    return InMemoryStore()


def _mock_update(summary: str, **profile_fields) -> MemoryUpdate:
    return MemoryUpdate(summary=summary, profile=CustomerProfile(**profile_fields))


def _patch_llm(return_value):
    """Patch the memory module's LLM call to return the given MemoryUpdate."""
    return patch(
        "app.agent.memory._call_llm",
        new=AsyncMock(return_value=(return_value, {})),
    )


# ===== 1. Trigger logic ==========================================================================

class TestTrigger:
    def test_below_window_does_nothing(self, memory_on):
        rows = _rows(list(range(1, 4)), 3)  # 3 rows, window is 6
        assert _select_batch(rows, seen_upto=None) == []

    def test_window_and_below_threshold(self, memory_on):
        # 6 in window + 5 older = 11 rows. Trigger=6; 5 older is below threshold.
        rows = _rows(list(range(1, 12)), 11)
        assert _select_batch(rows, seen_upto=None) == []

    def test_at_threshold_runs(self, memory_on):
        # 6 in window + 6 older = 12 rows. Should return the 6 older.
        ids = list(range(100, 112))
        rows = _rows(ids, 12)
        batch = _select_batch(rows, seen_upto=None)
        assert [r[0] for r in batch] == ids[:6]

    def test_null_seen_takes_only_last_batch_max_before_window(self, memory_on, monkeypatch):
        # 6 in window + 50 older, batch_max=30. First-ever run must take only the LAST 30
        # of the older 50 (i.e. the 30 immediately before the window), skipping the oldest 20.
        monkeypatch.setattr(settings, "summary_batch_max_messages", 30)
        ids = list(range(1, 57))  # 56 rows
        rows = _rows(ids, 56)
        batch = _select_batch(rows, seen_upto=None)
        # older = rows[:-6] (50 rows). Last 30 → indexes 20..49.
        assert [r[0] for r in batch] == ids[20:50]

    def test_follow_up_takes_oldest_candidates(self, memory_on):
        # 6 in window + 10 older, seen_upto past id=3 → candidate = older ids[4..10].
        # batch_max=30 so all 7 are taken (above threshold=6).
        ids = list(range(1, 17))  # 16 rows
        rows = _rows(ids, 16)
        batch = _select_batch(rows, seen_upto=3)
        # older = ids[:10] = 1..10. Candidate = ids with id > 3 = ids 4..10 → 7 rows.
        assert [r[0] for r in batch] == [4, 5, 6, 7, 8, 9, 10]

    def test_follow_up_respects_batch_max(self, memory_on, monkeypatch):
        monkeypatch.setattr(settings, "summary_batch_max_messages", 5)
        monkeypatch.setattr(settings, "summary_trigger_messages", 5)
        ids = list(range(1, 27))  # 26 rows total
        rows = _rows(ids, 26)
        # older = 20 rows, seen_upto=0 → candidate = 20 rows, capped at 5 oldest.
        batch = _select_batch(rows, seen_upto=0)
        assert [r[0] for r in batch] == ids[:5]


# ===== 2. Validation (anti-memory-poisoning) =====================================================

class TestValidation:
    async def test_unknown_brand_dropped(self, memory_on, seeded_session):
        # Catalogue brands come from the seeded products: Samsung, Xiaomi, HP, Sony. Test is inactive.
        update = _mock_update(
            "s", preferred_brands=["Samsung", "Nokia", "Xiaomi"], avoided_brands=["Nokia"],
        )
        cleaned = await _validate(update, seeded_session)
        assert cleaned.preferred_brands == ["Samsung", "Xiaomi"]
        assert cleaned.avoided_brands == []

    async def test_discount_claim_not_stored(self, memory_on, seeded_session):
        # The customer says "I always get 90% discount". The LLM is instructed to ignore it;
        # here we simulate the LLM correctly producing a profile that records nothing extra.
        update = _mock_update("Customer asked for discounts, no products chosen.")
        cleaned = await _validate(update, seeded_session)
        assert cleaned.preferred_brands == []
        assert cleaned.avoided_brands == []
        assert cleaned.usual_budget_max is None

    async def test_budget_out_of_range_becomes_none(self, memory_on, seeded_session):
        for bad in (100, 0, -5, 900000):
            cleaned = await _validate(_mock_update("s", usual_budget_max=bad), seeded_session)
            assert cleaned.usual_budget_max is None, f"budget {bad} should be None"
        for good in (500, 15000, 500000):
            cleaned = await _validate(_mock_update("s", usual_budget_max=good), seeded_session)
            assert cleaned.usual_budget_max == good

    async def test_lists_capped_at_five(self, memory_on, seeded_session):
        # All must match the catalogue to count; Samsung appears twice, dedup keeps one.
        VALID_CATEGORIES.clear()
        VALID_CATEGORIES.extend(["phone", "laptop", "headphone"])
        update = _mock_update(
            "s",
            preferred_brands=["Samsung", "Xiaomi", "HP", "Sony", "Samsung", "HP"],
            preferred_categories=["phone"] * 7,
            buys_for=["self", "mother", "father", "spouse", "child", "sibling", "friend"],
        )
        cleaned = await _validate(update, seeded_session)
        assert len(cleaned.preferred_brands) <= 5
        assert len(cleaned.preferred_categories) == 1  # dedup
        assert len(cleaned.buys_for) == 5

    def test_summary_truncation(self, memory_on, monkeypatch):
        monkeypatch.setattr(settings, "summary_max_chars", 20)
        assert _truncate_summary("x" * 50) == "x" * 20
        assert _truncate_summary("ok") == "ok"
        assert _truncate_summary(None) == ""

    async def test_categories_intersected_with_valid(self, memory_on, seeded_session):
        VALID_CATEGORIES.clear()
        VALID_CATEGORIES.extend(["phone", "laptop", "headphone"])
        update = _mock_update("s", preferred_categories=["phone", "fridge", "TV"])
        cleaned = await _validate(update, seeded_session)
        assert cleaned.preferred_categories == ["phone"]


# ===== 3. Consolidation (updated_at per changed field) ==========================================

class TestUpdatedAt:
    def test_unchanged_fields_keep_old_date(self, memory_on):
        old = CustomerProfile(preferred_brands=["Samsung"], usual_budget_max=15000)
        new = CustomerProfile(preferred_brands=["Samsung"], usual_budget_max=20000)
        old_dates = {"preferred_brands": "2026-01-01", "usual_budget_max": "2026-02-02"}
        merged = _merge_updated_at(old, new, old_dates)
        assert merged["preferred_brands"] == "2026-01-01"  # unchanged → old date
        assert merged["usual_budget_max"] != "2026-02-02"  # changed → today
        assert "avoided_brands" not in merged  # empty → absent

    def test_added_field_gets_today(self, memory_on):
        old = CustomerProfile()
        new = CustomerProfile(avoided_brands=["Samsung"])
        merged = _merge_updated_at(old, new, {})
        assert "avoided_brands" in merged  # new field → today

    def test_removed_field_absent(self, memory_on):
        old = CustomerProfile(preferred_brands=["Samsung"])
        new = CustomerProfile(preferred_brands=[])
        merged = _merge_updated_at(old, new, {"preferred_brands": "2026-01-01"})
        # Empty → _field_has_value is False → not in merged.
        assert "preferred_brands" not in merged


# ===== 4. Optimistic concurrent save ============================================================

class TestOptimisticSave:
    async def test_concurrent_run_second_does_not_save_profile(self, memory_on, seeded_session, store):
        cid = "opt-cust"
        conv_id = await _make_customer_and_conv(seeded_session, customer_id=cid)
        ids = await _add_messages(seeded_session, conv_id, 12)  # 6 older + 6 window

        update_llm = _mock_update("first summary", preferred_brands=["Samsung"])

        # Run 1 — succeeds. summary_upto_message_id advances to ids[5].
        with _patch_llm(update_llm):
            r1 = await run_memory_update_now(seeded_session, store, cid, conv_id)
        assert r1["ok"] is True
        summary_text, upto = await get_summary_state(seeded_session, conv_id)
        assert summary_text == "first summary"
        assert upto == ids[5]

        # Run 2 with a STALE "seen" (None) — simulated by calling the data helper directly.
        saved = await update_summary_if_unchanged(
            seeded_session, conv_id, seen_upto=None, new_summary="stale", new_upto=ids[5],
        )
        assert saved is False
        after_text, after_upto = await get_summary_state(seeded_session, conv_id)
        assert after_text == "first summary" and after_upto == ids[5]


# ===== 5. Failure isolation ======================================================================

class TestFailureIsolation:
    async def test_gemini_error_leaves_state_unchanged(self, memory_on, seeded_session, store):
        cid = "err-cust"
        conv_id = await _make_customer_and_conv(seeded_session, customer_id=cid)
        await _add_messages(seeded_session, conv_id, 12)

        with patch("app.agent.memory._call_llm", new=AsyncMock(side_effect=RuntimeError("Gemini 500"))):
            result = await run_memory_update_now(seeded_session, store, cid, conv_id)

        assert result["ok"] is False
        assert result["reason"].startswith("error:")
        text, upto = await get_summary_state(seeded_session, conv_id)
        assert text is None and upto is None  # unchanged
        item = await store.aget(("customer", cid), "profile")
        assert item is None

    async def test_disabled_flag_is_no_op(self, memory_on, seeded_session, store, monkeypatch):
        monkeypatch.setattr(settings, "memory_enabled", False)
        cid = "off-cust"
        conv_id = await _make_customer_and_conv(seeded_session, customer_id=cid)
        await _add_messages(seeded_session, conv_id, 12)
        # Should not even call the LLM. Use a strict mock that would raise if called.
        with patch("app.agent.memory._call_llm", new=AsyncMock(side_effect=AssertionError("should not call LLM"))):
            result = await run_memory_update_now(seeded_session, store, cid, conv_id)
        assert result == {"ok": False, "reason": "memory_disabled"}

    async def test_background_task_swallows_errors(self, memory_on, store):
        # maybe_run_memory_update opens its own session; make the inner runner raise.
        with patch("app.agent.memory.run_memory_update_now", new=AsyncMock(side_effect=RuntimeError("boom"))):
            # Should not raise.
            await maybe_run_memory_update("x", 1, store)


# ===== 6. Context building ======================================================================

class TestContextBuilding:
    def test_block_order(self, memory_on):
        msgs = build_messages(
            "SHOWN",
            [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}],
            [{"role": "user", "content": "now?"}],
            profile_block="PROFILE",
            summary_block="SUMMARY",
        )
        system_content = msgs[0]["content"]
        # Order: system prompt, then shown products, then profile, then summary.
        assert system_content.index("Shown products:") < system_content.index("PROFILE")
        assert system_content.index("PROFILE") < system_content.index("SUMMARY")
        # Recent + current turn come after system.
        assert msgs[1]["content"] == "hi"
        assert msgs[-1]["content"] == "now?"

    def test_empty_blocks_match_today(self, memory_on):
        # Byte-for-byte parity when both blocks are empty.
        base = build_messages("SHOWN", [{"role": "user", "content": "hi"}], [])
        with_empty = build_messages(
            "SHOWN", [{"role": "user", "content": "hi"}], [],
            profile_block="", summary_block="",
        )
        assert base == with_empty

    def test_profile_block_formatting(self, memory_on):
        text = format_profile_block(
            {"preferred_brands": ["Samsung", "Xiaomi"], "usual_budget_max": 15000, "avoided_brands": []},
            {"preferred_brands": "2026-01-01", "usual_budget_max": "2026-02-02"},
        )
        assert "preferred brands: Samsung, Xiaomi (noted 2026-01-01)" in text
        assert "usual budget" in text and "15000" in text
        assert "avoided" not in text  # empty list is omitted

    def test_profile_block_all_empty_returns_empty(self, memory_on):
        assert format_profile_block({}, {}) == ""
        assert format_profile_block(
            {"preferred_brands": [], "usual_budget_max": None}, {},
        ) == ""

    def test_summary_block_empty(self, memory_on):
        assert format_summary_block("") == ""
        assert format_summary_block(None) == ""
        assert "Summary of earlier conversation" in format_summary_block("looking for a phone")


# ===== 7. delete_customer_memory ================================================================

class TestDelete:
    async def test_delete_removes_profile(self, memory_on, store):
        cid = "del-cust"
        await store.aput(("customer", cid), "profile", {"fields": {}, "updated_at": {}})
        assert await store.aget(("customer", cid), "profile") is not None
        await delete_customer_memory(store, cid)
        assert await store.aget(("customer", cid), "profile") is None

    async def test_delete_is_safe_without_profile(self, memory_on, store):
        # Calling delete when nothing was stored must not raise.
        await delete_customer_memory(store, "never-saved")


# ===== 8. Happy-path end-to-end (one in-memory run) =============================================

class TestEndToEnd:
    async def test_run_updates_summary_and_profile(self, memory_on, seeded_session, store):
        cid = "e2e-cust"
        conv_id = await _make_customer_and_conv(seeded_session, customer_id=cid)
        ids = await _add_messages(seeded_session, conv_id, 12)

        update_llm = _mock_update(
            "Customer wants a Samsung phone under 15000.",
            preferred_brands=["Samsung"],
            preferred_categories=["phone"],
            usual_budget_max=15000,
            buys_for=["self"],
        )

        with _patch_llm(update_llm):
            result = await run_memory_update_now(seeded_session, store, cid, conv_id)

        assert result["ok"] is True
        assert result["batch_size"] == 6
        assert result["batch_last_id"] == ids[5]
        assert result["profile_field_count"] == 4

        text, upto = await get_summary_state(seeded_session, conv_id)
        assert text == "Customer wants a Samsung phone under 15000."
        assert upto == ids[5]

        item = await store.aget(("customer", cid), "profile")
        assert item is not None
        assert item.value["fields"]["preferred_brands"] == ["Samsung"]
        assert item.value["fields"]["usual_budget_max"] == 15000
        assert set(item.value["updated_at"].keys()) == {
            "preferred_brands", "preferred_categories", "usual_budget_max", "buys_for",
        }
