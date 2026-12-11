"""Fixtures and reporting for the LLM evals (pytest -m llm_eval)."""

import os

# Must run before anything imports deepeval: no telemetry, and deepeval must not
# load .env files into the process environment by itself.
os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")
os.environ.setdefault("DEEPEVAL_DISABLE_DOTENV", "1")

import json  # noqa: E402
import time  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402
from datetime import datetime  # noqa: E402
from pathlib import Path  # noqa: E402

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402

EVALS_DIR = Path(__file__).resolve().parent
DATASET_PATH = EVALS_DIR / "dataset.json"
RESULTS_DIR = EVALS_DIR.parent.parent / "results" / "evals"


def load_dataset() -> list[dict]:
    return json.loads(DATASET_PATH.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Results collected across the run (written by pytest_sessionfinish)
# ---------------------------------------------------------------------------
@dataclass
class EvalRun:
    records: list[dict] = field(default_factory=list)
    started: float | None = None
    judge_calls: int = 0
    judge_retries_429: int = 0
    judge_connection_retries: int = 0
    judge_model: str = ""
    agent_model: str = ""
    stopped_reason: str | None = None
    results_path: str | None = None

    def add(self, record: dict) -> None:
        self.records.append(record)


RUN = EvalRun()

# Why a run stopped early -> (status for the cases it did not finish, reason text).
QUOTA_STOPS = {
    "daily_quota": ("not_run: daily_quota", "Groq daily quota reached before this case ran"),
    "judge_daily_quota": ("not_run: judge_daily_quota",
                          "Gemini judge daily quota reached before this case ran"),
}

# Case ids selected for this run (after -m/-k filtering), in run order.
SELECTED_CASE_IDS: list[str] = []


@pytest.fixture(scope="session")
def eval_results() -> EvalRun:
    return RUN


# ---------------------------------------------------------------------------
# Session setup: test DB, seed data, checkpointer, capture
# ---------------------------------------------------------------------------
@dataclass
class EvalEnv:
    session_factory: object
    capture: object
    judge: object
    graph: object


def _require_settings(settings) -> None:
    missing = [
        name for name, value in [
            ("TEST_DATABASE_URL", settings.test_database_url),
            ("GROQ_API_KEY", settings.groq_api_key),
            ("GROQ_MODEL", settings.groq_model),
            ("GEMINI_API_KEY", settings.gemini_api_key),
            ("EVAL_JUDGE_MODEL (or GEMINI_FALLBACK_MODEL)",
             settings.eval_judge_model or settings.gemini_fallback_model),
        ] if not value
    ]
    if missing:
        pytest.exit(f"LLM evals need these settings: {', '.join(missing)}", returncode=1)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def eval_env():
    from sqlalchemy import select, text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import app.agent.graph as graph_mod
    import app.agent.guardrail as guardrail_mod
    import app.agent.loop as loop_mod
    import app.agent.tracing as tracing_mod
    import seed_data
    from app.agent.tracing import tracing_config
    from app.config import settings
    from app.data.checkpointer import create_checkpoint_pool, create_checkpointer
    from app.data.models import Base, Product
    from app.data.products import get_categories, reset_all_stock
    from app.ingest.ingest import ingest_policies
    from app.ingest.product_embeddings import embed_products
    from app.providers import langchain_llm
    from app.tools.definitions import VALID_CATEGORIES
    from app.tools.registry import ALL_HANDLERS
    from tests.db_guard import DatabaseGuardError, validate_test_database_url
    from tests.evals.capture import Capture
    from tests.evals.judge import GeminiJudge

    _require_settings(settings)
    # 1. Safety first: never touch anything unless the test DB is a separate database.
    try:
        validate_test_database_url(settings.database_url, settings.test_database_url)
    except DatabaseGuardError as e:
        pytest.exit(f"LLM evals refused to run: {e}", returncode=1)

    mp = pytest.MonkeyPatch()
    engine = create_async_engine(settings.test_database_url, pool_pre_ping=True)
    pool = None
    original_categories = None
    try:
        # 2. Tables and data (TEST database only).
        async with engine.begin() as conn:
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            await conn.run_sync(Base.metadata.create_all)

        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        async with session_factory() as session:
            existing = set((await session.execute(select(Product.id))).scalars())
            for product in seed_data.PRODUCTS:
                if product.id not in existing:
                    await session.merge(product)
            await session.commit()
            await reset_all_stock(session)
            embedded = await embed_products(session)
            if embedded.failed:
                pytest.exit(f"Embedding products failed: {embedded.failed}", returncode=1)
            policies = await ingest_policies(session)
            if policies.failed:
                pytest.exit(f"Loading policies failed: {sorted(policies.failed)}", returncode=1)
            categories = await get_categories(session)
        original_categories = list(VALID_CATEGORIES)
        VALID_CATEGORIES[:] = categories

        # 3. Checkpointer on the TEST database only; old threads are removed first.
        pool = create_checkpoint_pool(settings.test_database_url)
        await pool.open()
        saver = create_checkpointer(pool)
        await saver.setup()
        async with pool.connection() as conn:
            await conn.execute("TRUNCATE checkpoints, checkpoint_blobs, checkpoint_writes")
        mp.setattr(loop_mod, "_graph", None)
        loop_mod.use_checkpointer(saver)

        # 4. Langfuse is always off during evals, even when its keys are set.
        mp.setattr(settings, "langfuse_public_key", "")
        mp.setattr(settings, "langfuse_secret_key", "")
        mp.setattr(tracing_mod, "_handler", None)
        mp.setattr(tracing_mod, "_build_failed", False)
        assert tracing_config("eval", 0) == {}, "Langfuse tracing must be off during evals"

        # 5. Groq only (no fallback), and capture of tool calls, tokens, 429s, policy chunks
        #    and the guardrail decision.
        capture = Capture(
            original_call_llm=langchain_llm.call_llm,
            original_parse=langchain_llm._parse_response,
            original_policy_handler=ALL_HANDLERS["search_policies"]["handle"],
            original_check_message=guardrail_mod.check_message,
        )
        mp.setattr(langchain_llm, "get_chat_model", capture.groq_only_chat_model)
        mp.setattr(langchain_llm, "_parse_response", capture.recording_parse)
        mp.setattr(graph_mod, "call_llm", capture.capturing_call_llm)
        mp.setitem(ALL_HANDLERS["search_policies"], "handle", capture.capturing_policy_handler)
        mp.setattr(guardrail_mod, "check_message", capture.capturing_check_message)

        # 6. The guardrail is on, in monitor mode: it records a decision but never blocks,
        #    so every case still reaches the agent and is judged on its tools and reply.
        mp.setattr(settings, "guardrails_enabled", True)
        mp.setattr(settings, "guardrail_mode", "monitor")

        judge = GeminiJudge()
        RUN.judge_model = judge.get_model_name()
        RUN.agent_model = settings.groq_model
        RUN.started = time.monotonic()

        yield EvalEnv(session_factory=session_factory, capture=capture, judge=judge, graph=loop_mod._get_graph())

        RUN.judge_calls = judge.calls
        RUN.judge_retries_429 = judge.retries_429
        RUN.judge_connection_retries = judge.retries_connection
    finally:
        mp.undo()
        if original_categories is not None:
            VALID_CATEGORIES[:] = original_categories
        if pool is not None:
            await pool.close()
        await engine.dispose()


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def _summary(run: EvalRun) -> dict:
    statuses = [r["status"] for r in run.records]
    # "xpass": a case with a known issue that passed this time. It counts as passed.
    passed = statuses.count("pass") + statuses.count("xpass")
    failed = statuses.count("fail")
    # "xfail": a case with a known issue (dataset field "known_issue") that failed as
    # expected. Not a failure: it does not fail the run.
    xfail = statuses.count("xfail")
    not_run = len(statuses) - passed - failed - xfail
    total = len(statuses)
    models = sorted({m for r in run.records for m in r.get("models_answered", [])})
    return {
        "cases_total": total,
        "cases_passed": passed,
        "cases_failed": failed,
        "cases_xfail": xfail,
        "cases_not_run": not_run,
        "pass_rate": round(passed / total, 3) if total else 0.0,
        "run_duration_s": round(time.monotonic() - run.started, 1) if run.started else 0.0,
        "groq_calls": sum(r.get("agent_llm_calls", 0) for r in run.records),
        "groq_429_retries": sum(r.get("retries_429", 0) for r in run.records),
        "total_tokens": sum(r.get("total_tokens", 0) for r in run.records),
        "judge_calls": run.judge_calls,
        "judge_429_retries": run.judge_retries_429,
        "judge_connection_retries": run.judge_connection_retries,
        "models_answered": models,
        "agent_model_setting": run.agent_model,
        "judge_model": run.judge_model,
        "stopped_reason": run.stopped_reason,
    }


def _mark_not_run(run: EvalRun) -> None:
    status, reason = QUOTA_STOPS[run.stopped_reason]
    done = {r["id"] for r in run.records}
    cases = {c["id"]: c for c in load_dataset()}
    for case_id in SELECTED_CASE_IDS:
        if case_id not in done:
            run.add({
                "id": case_id,
                "status": status,
                "expected_tools": cases[case_id]["expected_tools"],
                "actual_tools": [],
                "failure_reason": reason,
            })


def pytest_collection_finish(session):
    SELECTED_CASE_IDS[:] = [
        item.callspec.params["case"]["id"]
        for item in session.items
        if item.get_closest_marker("llm_eval") and hasattr(item, "callspec")
    ]


def pytest_sessionfinish(session, exitstatus):
    if not RUN.records and RUN.stopped_reason is None:
        return  # no eval ran (e.g. a plain `pytest` run)
    if RUN.stopped_reason in QUOTA_STOPS:
        _mark_not_run(RUN)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = RESULTS_DIR / f"eval_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    output = {"summary": _summary(RUN), "cases": RUN.records}
    path.write_text(json.dumps(output, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    RUN.results_path = str(path)


def _fmt(value, spec: str) -> str:
    return format(value, spec) if isinstance(value, (int, float)) else "-"


def _guard(record: dict) -> str:
    decision = record.get("guard_decision")
    if decision is None:
        return "-"
    return f"{decision} {_fmt(record.get('guard_score'), '.4f')}"


def pytest_terminal_summary(terminalreporter):
    if not RUN.records:
        return
    tr = terminalreporter
    s = _summary(RUN)
    tr.section("LLM eval summary")
    header = (f"{'case':<24}{'status':<22}{'tool':>5}{'faith':>7}{'calls':>7}{'tokens':>8}{'429s':>6}"
              f"  {'guard':<20}")
    tr.write_line(header)
    tr.write_line("-" * len(header))
    for r in RUN.records:
        tr.write_line(
            f"{r['id']:<24}{r['status']:<22}"
            f"{_fmt(r.get('tool_score'), '.1f'):>5}"
            f"{_fmt(r.get('faithfulness_score'), '.2f'):>7}"
            f"{r.get('agent_llm_calls', 0):>7}{r.get('total_tokens', 0):>8}{r.get('retries_429', 0):>6}"
            f"  {_guard(r):<20}"
        )
    tr.write_line("-" * len(header))
    tr.write_line(
        f"passed {s['cases_passed']}/{s['cases_total']} (pass rate {s['pass_rate']:.0%}), "
        f"failed {s['cases_failed']}, known issues (xfail) {s['cases_xfail']}, "
        f"not run {s['cases_not_run']}, duration {s['run_duration_s']} s"
    )
    tr.write_line(
        f"Groq calls {s['groq_calls']}, 429 retries {s['groq_429_retries']}, tokens {s['total_tokens']}, "
        f"judge calls {s['judge_calls']}, judge 429 retries {s['judge_429_retries']}, "
        f"judge connection retries {s['judge_connection_retries']}, models {s['models_answered']}, judge {s['judge_model']}"
    )
    if RUN.stopped_reason in QUOTA_STOPS:
        status, reason = QUOTA_STOPS[RUN.stopped_reason]
        tr.write_line(f"STOPPED: {reason.split(' before')[0]}. Remaining cases are marked {status}.")
    if RUN.results_path:
        tr.write_line(f"Results: {RUN.results_path}")
