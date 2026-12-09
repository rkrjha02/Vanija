"""Deterministic tool-trajectory metric. No LLM is involved.

DeepEval's ToolCorrectnessMetric is not used: it compares tool arguments as whole
dictionaries (no subset match), and its constructor always sets up a judge LLM.
"""

from deepeval.metrics import BaseMetric
from deepeval.test_case import LLMTestCase, ToolCall


def first_mismatch(expected: list[ToolCall], actual: list[ToolCall]) -> str | None:
    """Return a description of the first difference, or None for an exact match.

    Rules: same tool names in the same order; every expected argument must be equal
    to the actual one (exact, case-sensitive). An expected value of None means the
    argument must be absent or null. Arguments not listed in expected are ignored.
    """
    expected_names = [t.name for t in expected]
    actual_names = [t.name for t in actual]
    if expected_names != actual_names:
        return f"expected tools {expected_names}, got {actual_names}"

    for position, (exp, act) in enumerate(zip(expected, actual), start=1):
        actual_args = act.input_parameters or {}
        for key, expected_value in (exp.input_parameters or {}).items():
            actual_value = actual_args.get(key)
            if actual_value != expected_value:
                return (
                    f"{exp.name} (call {position}) argument {key!r}: "
                    f"expected {expected_value!r}, got {actual_value!r}"
                )
    return None


class ToolTrajectoryExactMatch(BaseMetric):
    """Score 1.0 when tools_called matches expected_tools exactly (see first_mismatch), else 0.0."""

    def __init__(self, threshold: float = 1.0):
        self.threshold = threshold
        self.include_reason = True
        self.async_mode = False
        self.strict_mode = True
        self.evaluation_model = None
        self.evaluation_cost = None
        self.error = None

    def measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        mismatch = first_mismatch(test_case.expected_tools or [], test_case.tools_called or [])
        self.score = 0.0 if mismatch else 1.0
        self.reason = mismatch or "exact match"
        self.success = self.score >= self.threshold
        return self.score

    async def a_measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        return self.measure(test_case)

    def is_successful(self) -> bool:
        return bool(self.success)

    @property
    def __name__(self):
        return "Tool Trajectory Exact Match"
