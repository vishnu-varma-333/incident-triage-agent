"""Deterministic DeepEval metrics. No LLM judge, so scoring costs nothing and sends nothing."""

import asyncio
import os
from pathlib import Path
from typing import Any

# Set before the import below: DeepEval otherwise reads .env and reports usage on import.
os.environ.setdefault("DEEPEVAL_DISABLE_DOTENV", "1")
os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "1")

from deepeval.metrics import BaseMetric
from deepeval.test_case import LLMTestCase
from harness import Replayed, unverified
from scoring import is_correct
from triage_reasoning.graph import InvestigationResult
from triage_world.scenario import GroundTruth


def test_case_for(directory: Path, replayed: Replayed, report: InvestigationResult) -> LLMTestCase:
    return LLMTestCase(
        name=directory.name,
        input=replayed.alert.summary or replayed.alert.alert_type,
        actual_output=report.model_dump_json(),
        expected_output=replayed.truth.model_dump_json(),
        metadata={"replayed": replayed},
    )


test_case_for.__test__ = False  # type: ignore[attr-defined]  # not a pytest test


class _Deterministic(BaseMetric):  # type: ignore[no-untyped-call]  # DeepEval hook
    def __init__(self) -> None:
        self.threshold = 1.0
        self.async_mode = False
        self.include_reason = True

    def _set(self, passed: bool, reason: str) -> float:
        self.score = 1.0 if passed else 0.0
        self.success = passed
        self.reason = reason
        return self.score

    async def a_measure(self, test_case: LLMTestCase, *args: Any, **kwargs: Any) -> float:
        return await asyncio.to_thread(self.measure, test_case)

    def is_successful(self) -> bool:
        return bool(self.success)


class RootCausePassAtOne(_Deterministic):  # type: ignore[no-untyped-call]  # DeepEval hook
    """The single answer the system gave matches the answer key."""

    @property
    def __name__(self) -> str:
        return "root-cause pass@1"

    def measure(self, test_case: LLMTestCase, *args: Any, **kwargs: Any) -> float:
        assert test_case.actual_output and test_case.expected_output  # noqa: S101
        result = InvestigationResult.model_validate_json(test_case.actual_output)
        truth = GroundTruth.model_validate_json(test_case.expected_output)
        passed = is_correct(truth, result)
        return self._set(passed, f"{result.status.value} ({result.reason})")


class CitationFaithfulness(_Deterministic):  # type: ignore[no-untyped-call]  # DeepEval hook
    """Every identifier in the surfaced report verifies against the recorded snapshots."""

    @property
    def __name__(self) -> str:
        return "citation faithfulness"

    def measure(self, test_case: LLMTestCase, *args: Any, **kwargs: Any) -> float:
        assert test_case.actual_output and test_case.metadata  # noqa: S101
        report = InvestigationResult.model_validate_json(test_case.actual_output)
        replayed: Replayed = test_case.metadata["replayed"]
        problems = unverified(report, replayed.book, replayed.alert)
        return self._set(not problems, "; ".join(problems[:5]) or "all identifiers verified")
