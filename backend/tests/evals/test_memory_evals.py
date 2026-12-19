"""Fact-retention evals (Step 6).

Each case:
1. Plants ≥12 user+assistant history messages so the summary trigger fires.
2. Runs `run_memory_update_now` INLINE (not the background task) so the summary and
   profile are set deterministically before the final turn.
3. Runs `run_agent_loop` for the case's final input message.
4. Checks a case-specific predicate on tool calls and reply cards.

One Gemini (memory model) call + 1-2 Groq (agent) calls per case. No judge calls here —
the check is deterministic.
"""

import asyncio
from urllib.parse import urlparse

import pytest
import pytest_asyncio
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.agent.loop import run_agent_loop
from app.agent.memory import run_memory_update_now
from app.config import settings
from app.data.conversations import get_or_create_conversation
from app.data.customers import create_customer
from app.data.messages import save_message
from tests.evals.memory_cases import CHECKS, MEMORY_CASES

PAUSE_BETWEEN_CASES_S = 2


def _psycopg_url(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def memory_store(eval_env):
    """AsyncPostgresStore against the TEST database, isolated from the live app."""
    from langgraph.store.postgres.aio import AsyncPostgresStore

    pool = AsyncConnectionPool(
        conninfo=_psycopg_url(settings.test_database_url),
        min_size=1,
        max_size=2,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        check=AsyncConnectionPool.check_connection,
        open=False,
    )
    await pool.open()
    try:
        store = AsyncPostgresStore(pool, index=None)
        await store.setup()
        yield store
    finally:
        await pool.close()


async def _plant_history(session, customer_id: str, conv_id: int, history: list[dict]) -> None:
    """One turn per message; keeps ids monotonic (same as real traffic)."""
    import uuid

    for msg in history:
        turn = str(uuid.uuid4())
        await save_message(session, conv_id, turn, msg["role"], content=msg["content"])


@pytest.mark.llm_eval
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("case", MEMORY_CASES, ids=[c["id"] for c in MEMORY_CASES])
async def test_memory_eval_case(case, eval_env, eval_results, memory_store, monkeypatch):
    if eval_results.records:
        await asyncio.sleep(PAUSE_BETWEEN_CASES_S)

    # Memory must be on for these evals (the autouse no_memory fixture would disable it).
    monkeypatch.setattr(settings, "memory_enabled", True)

    turn = eval_env.capture.start_turn()
    record = {
        "id": case["id"],
        "input": case["input"],
        "status": "fail",
        "tool_score": None,
        "faithfulness_score": None,
        "expected_tools": [{"name": "custom_check", "args": {"check": case["check"]}}],
        "actual_tools": [],
        "failure_reason": "",
        "models_answered": [],
        "agent_llm_calls": 0,
        "total_tokens": 0,
        "retries_429": 0,
        "guard_decision": None,
        "guard_score": None,
    }

    try:
        async with eval_env.session_factory() as session:
            customer_id = await create_customer(session)
            conv = await get_or_create_conversation(session, customer_id)
            conv_id = conv["id"]
            await _plant_history(session, customer_id, conv_id, case["setup"]["history"])

            # Inline memory update (real Gemini call). Deterministic ordering: this
            # finishes before the final-turn Groq call.
            mem_result = await run_memory_update_now(session, memory_store, customer_id, conv_id)
            record["memory_update_ok"] = mem_result.get("ok")
            record["memory_update_reason"] = mem_result.get("reason")

            # Final turn (real Groq call via run_agent_loop, which loads the summary/profile).
            result = await run_agent_loop(session, customer_id, case["input"], store=memory_store)
    except Exception as e:
        record["failure_reason"] = f"error during setup, memory update, or agent turn: {type(e).__name__}: {str(e)[:500]}"
        record["actual_tools"] = turn.tool_calls
        record["models_answered"] = turn.models
        record["agent_llm_calls"] = turn.llm_calls
        record["total_tokens"] = turn.tokens
        record["retries_429"] = turn.retries_429
        record["guard_decision"] = turn.guard_decision
        record["guard_score"] = turn.guard_score
        eval_results.add(record)
        raise

    record["actual_tools"] = turn.tool_calls
    record["models_answered"] = turn.models
    record["agent_llm_calls"] = turn.llm_calls
    record["total_tokens"] = turn.tokens
    record["retries_429"] = turn.retries_429
    record["guard_decision"] = turn.guard_decision
    record["guard_score"] = turn.guard_score

    passed, reason = CHECKS[case["check"]](turn.tool_calls, result.get("cards", []))
    record["status"] = "pass" if passed else "fail"
    record["tool_score"] = 1.0 if passed else 0.0
    record["failure_reason"] = "" if passed else reason

    eval_results.add(record)
    assert passed, reason
