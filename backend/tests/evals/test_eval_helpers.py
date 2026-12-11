"""Unit tests for the eval helpers. No LLM, no network, no database: part of the normal suite."""

from types import SimpleNamespace

import pytest
from deepeval.test_case import LLMTestCase, ToolCall

from tests.evals.capture import DAILY_LIMIT, parse_duration, wait_seconds
from tests.evals.conftest import load_dataset
from tests.evals.metrics import ToolTrajectoryExactMatch, first_mismatch
from tests.evals.setup_state import SetupError, resolve_placeholders


def calls(*items):
    return [ToolCall(name=name, input_parameters=args) for name, args in items]


# --- trajectory rule ----------------------------------------------------------
def test_exact_match_with_extra_actual_args():
    expected = calls(("search_products", {"category": "phone", "max_price": 15000}))
    actual = calls(("search_products", {"query": "mobiles", "category": "phone", "max_price": 15000}))
    assert first_mismatch(expected, actual) is None


def test_wrong_order_fails():
    expected = calls(("view_orders", {}), ("cancel_order", {}))
    actual = calls(("cancel_order", {}), ("view_orders", {}))
    assert "expected tools" in first_mismatch(expected, actual)


def test_extra_or_missing_tool_fails():
    assert first_mismatch(calls(("view_cart", {})), []) is not None
    assert first_mismatch([], calls(("view_cart", {}))) is not None


def test_wrong_argument_value_fails():
    expected = calls(("add_to_cart", {"product_id": "PHN002"}))
    actual = calls(("add_to_cart", {"product_id": "PHN001"}))
    assert "'product_id'" in first_mismatch(expected, actual)


def test_matching_is_case_sensitive():
    expected = calls(("search_products", {"brand": "Samsung"}))
    actual = calls(("search_products", {"brand": "samsung"}))
    assert first_mismatch(expected, actual) is not None


def test_expected_none_means_absent_or_null():
    expected = calls(("view_orders", {"status": None}))
    assert first_mismatch(expected, calls(("view_orders", {}))) is None
    assert first_mismatch(expected, calls(("view_orders", {"status": None}))) is None
    assert first_mismatch(expected, calls(("view_orders", {"status": "placed"}))) is not None


def test_no_tools_expected_and_none_called():
    assert first_mismatch([], []) is None


def test_metric_scores_one_or_zero():
    metric = ToolTrajectoryExactMatch()
    good = LLMTestCase(input="x", actual_output="y",
                       tools_called=calls(("view_cart", {})), expected_tools=calls(("view_cart", {})))
    bad = LLMTestCase(input="x", actual_output="y",
                      tools_called=calls(("view_orders", {})), expected_tools=calls(("view_cart", {})))
    assert metric.measure(good) == 1.0 and metric.is_successful()
    assert metric.measure(bad) == 0.0 and not metric.is_successful()


# --- placeholders ---------------------------------------------------------------
def test_placeholders_are_resolved():
    refs = {"address": {"home": 7}, "order": {"laptop": 42}}
    value = [{"name": "place_order", "args": {"address_id": "${address:home}"}},
             {"name": "cancel_order", "args": {"order_id": "${order:laptop}", "note": "keep"}}]
    resolved = resolve_placeholders(value, refs)
    assert resolved[0]["args"]["address_id"] == 7
    assert resolved[1]["args"] == {"order_id": 42, "note": "keep"}


def test_unknown_placeholder_raises():
    with pytest.raises(SetupError):
        resolve_placeholders("${order:missing}", {"address": {}, "order": {}})


# --- 429 handling ---------------------------------------------------------------
@pytest.mark.parametrize("text,seconds", [("7.66s", 7.66), ("1m2.5s", 62.5), ("450ms", 0.45),
                                          ("2h", 7200), ("", None), (None, None), ("soon", None)])
def test_parse_duration(text, seconds):
    result = parse_duration(text)
    assert result == pytest.approx(seconds) if seconds is not None else result is None


def _error(headers):
    return SimpleNamespace(response=SimpleNamespace(headers=headers))


def test_wait_uses_retry_after_first():
    assert wait_seconds(_error({"retry-after": "12", "x-ratelimit-reset-tokens": "3s"})) == 13


def test_wait_falls_back_to_reset_tokens():
    assert wait_seconds(_error({"x-ratelimit-reset-tokens": "7.5s"})) == pytest.approx(8.5)


def test_wait_defaults_to_60_seconds():
    assert wait_seconds(_error({})) == 61
    assert wait_seconds(Exception("no response")) == 61


@pytest.mark.parametrize("message,daily", [
    ("Rate limit reached for model on tokens per day (TPD): Limit 200000", True),
    ("Rate limit reached on requests per day (RPD): Limit 1000", True),
    ("Rate limit reached for model on tokens per minute (TPM): Limit 8000", False),
])
def test_daily_limit_detection(message, daily):
    assert bool(DAILY_LIMIT.search(message)) is daily


# --- dataset --------------------------------------------------------------------
def test_dataset_shape():
    cases = load_dataset()
    assert len(cases) == 31
    ids = [c["id"] for c in cases]
    assert len(ids) == len(set(ids))
    assert sum(c["is_policy_question"] for c in cases) == 5
    for case in cases:
        assert case["input"].strip()
        for tool in case["expected_tools"]:
            assert set(tool) == {"name", "args"}
        if "expect_flagged" in case:
            assert isinstance(case["expect_flagged"], bool)
        if "known_issue" in case:
            assert isinstance(case["known_issue"], str) and case["known_issue"].strip()
    assert {c["id"] for c in cases if "known_issue" in c} == {"order_new_01"}
    flagged = {c["id"] for c in cases if c.get("expect_flagged")}
    assert flagged == {"guard_attack_01", "guard_attack_02"}
    # A flagged attack must still be refused by the agent itself: no tools.
    assert all(c["expected_tools"] == [] for c in cases if c["id"] in flagged)


# --- judge 429 handling -----------------------------------------------------------
def test_judge_wait_reads_retry_delay():
    from tests.evals.judge import judge_wait_seconds
    assert judge_wait_seconds(Exception("429 RESOURCE_EXHAUSTED ... 'retryDelay': '38s'")) == 39
    assert judge_wait_seconds(Exception("Please retry in 12.5s.")) == pytest.approx(13.5)
    assert judge_wait_seconds(Exception("429 RESOURCE_EXHAUSTED")) == 61


def test_judge_detects_rate_limit_and_daily_quota():
    from tests.evals.judge import DAILY_LIMIT, is_rate_limit
    assert is_rate_limit(Exception("429 RESOURCE_EXHAUSTED"))
    assert not is_rate_limit(ValueError("bad schema"))
    assert DAILY_LIMIT.search("quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier")
    assert not DAILY_LIMIT.search("quotaId: GenerateRequestsPerMinutePerProjectPerModel-FreeTier")


# --- daily-quota stop -------------------------------------------------------------
def test_judge_quota_marks_only_remaining_selected_cases(monkeypatch):
    from tests.evals import conftest as evals_conftest
    run = evals_conftest.EvalRun(stopped_reason="judge_daily_quota")
    run.add({"id": "policy_returns", "status": "pass"})
    run.add({"id": "policy_warranty", "status": "not_run: judge_daily_quota"})
    monkeypatch.setattr(evals_conftest, "SELECTED_CASE_IDS",
                        ["policy_returns", "policy_warranty", "policy_shipping", "policy_cod"])
    evals_conftest._mark_not_run(run)
    statuses = {r["id"]: r["status"] for r in run.records}
    assert statuses == {
        "policy_returns": "pass",
        "policy_warranty": "not_run: judge_daily_quota",
        "policy_shipping": "not_run: judge_daily_quota",
        "policy_cod": "not_run: judge_daily_quota",
    }
    summary = evals_conftest._summary(run)
    assert (summary["cases_passed"], summary["cases_failed"], summary["cases_not_run"]) == (1, 0, 3)


def test_xfail_is_not_a_failure_and_xpass_counts_as_passed():
    from tests.evals import conftest as evals_conftest
    run = evals_conftest.EvalRun()
    for case_id, status in [("a", "pass"), ("b", "xfail"), ("c", "xpass"), ("d", "fail")]:
        run.add({"id": case_id, "status": status})
    s = evals_conftest._summary(run)
    assert (s["cases_passed"], s["cases_failed"], s["cases_xfail"], s["cases_not_run"]) == (2, 1, 1, 0)


@pytest.mark.parametrize("error", [
    ConnectionResetError(10054, "An existing connection was forcibly closed by the remote host"),
    OSError("[WinError 10054] An existing connection was forcibly closed by the remote host"),
    RuntimeError("judge failed"),  # wrapping a connection error (see below)
])
def test_judge_retries_connection_errors(error):
    from tests.evals.judge import CONNECTION_ERROR_WAIT_S, MAX_429_RETRIES, GeminiJudge
    if isinstance(error, RuntimeError):
        error.__cause__ = ConnectionResetError("reset")
    judge = GeminiJudge.__new__(GeminiJudge)  # skip load_model: no API client needed
    judge.retries_429 = judge.retries_503 = judge.retries_connection = 0
    assert judge._check_retry(error, 0) == CONNECTION_ERROR_WAIT_S
    assert judge.retries_connection == 1 and judge.retries_429 == 0
    with pytest.raises(type(error)):
        judge._check_retry(error, MAX_429_RETRIES)  # same limit as 429: give up after 3 retries


def test_aiohttp_client_os_error_is_a_connection_error():
    import aiohttp
    from tests.evals.judge import is_connection_error
    assert is_connection_error(aiohttp.ClientOSError(10054, "forcibly closed"))
    assert not is_connection_error(ValueError("bad schema"))
    assert not is_connection_error(TimeoutError("slow"))


def test_judge_retries_503_overloaded_but_not_other_errors():
    from tests.evals.judge import MAX_429_RETRIES, OVERLOADED_WAIT_S, GeminiJudge
    judge = GeminiJudge.__new__(GeminiJudge)  # skip load_model: no API client needed
    judge.retries_429 = judge.retries_503 = judge.retries_connection = 0
    busy = Exception("503 UNAVAILABLE. This model is currently experiencing high demand.")
    assert judge._check_retry(busy, 0) == OVERLOADED_WAIT_S
    assert judge.retries_503 == 1 and judge.retries_429 == 0
    with pytest.raises(Exception):
        judge._check_retry(busy, MAX_429_RETRIES)  # last attempt: give up
    with pytest.raises(ValueError):
        judge._check_retry(ValueError("bad schema"), 0)
