"""Record Gemini's answers once, replay them for free.

Why: an evaluation must be repeatable. Calling Gemini again gives slightly different
answers, costs quota and (on the free tier) can take minutes per document. So the
evaluation records every answer during a live run, and can later push the SAME answers
through the pipeline again, with zero API calls. Change a validation rule or a confidence
threshold, replay, and you see exactly what that change did, and nothing else.

Both classes look like GeminiClient to the pipeline (same generate_structured method),
so the pipeline doesn't know or care whether it's talking to Gemini or a recording.
"""

from typing import Any

from pydantic import BaseModel

from docflow.llm import LLMError, LLMResult
from docflow.schemas import SCHEMAS, DocType


class RecordingClient:
    """Wraps a real client and keeps a copy of every successful answer."""

    def __init__(self, inner):
        self.inner = inner
        self.calls: list[dict[str, Any]] = []

    def generate_structured(self, contents, schema: type[BaseModel], system_instruction=None) -> LLMResult:
        result = self.inner.generate_structured(contents, schema, system_instruction=system_instruction)
        self.calls.append({
            "schema": schema.__name__, "model": result.model, "attempts": result.attempts,
            "latency_ms": result.latency_ms, "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens, "data": result.data.model_dump(mode="json"),
        })
        return result


class ReplayClient:
    """Answers each request with the next recorded answer for the same schema."""

    def __init__(self, calls: list[dict[str, Any]]):
        self.remaining = list(calls)
        self.last: dict[str, dict[str, Any]] = {}  # last answer given per schema

    def generate_structured(self, contents, schema: type[BaseModel], system_instruction=None) -> LLMResult:
        for i, call in enumerate(self.remaining):
            if call["schema"] == schema.__name__:
                self.remaining.pop(i)
                self.last[schema.__name__] = call
                return self._result(schema, call)
        # A retry that wasn't recorded (e.g. extract's near-empty retry, when only the final
        # answer was saved) gets the same answer again: the honest assumption at temperature 0.
        if schema.__name__ in self.last:
            return self._result(schema, self.last[schema.__name__])
        # Nothing recorded at all (the live call failed): behave like an unavailable service.
        raise LLMError(f"No recorded answer for {schema.__name__}.")

    @staticmethod
    def _result(schema: type[BaseModel], call: dict[str, Any]) -> LLMResult:
        return LLMResult(
            data=schema.model_validate(call["data"]), model=call.get("model", "replay"),
            attempts=call.get("attempts", 1), latency_ms=call.get("latency_ms", 0),
            input_tokens=call.get("input_tokens", 0), output_tokens=call.get("output_tokens", 0),
        )


def calls_from_legacy_record(record: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert a scripts/run_samples_live.py output ({classification, extraction}) to call records."""
    calls = []
    if "classification" in record:
        calls.append({"schema": "Classification", "model": record.get("classify_model", "unknown"),
                      "data": record["classification"]})
        doc_type = DocType(record["classification"]["doc_type"])
        if "extraction" in record and doc_type in SCHEMAS:
            calls.append({"schema": SCHEMAS[doc_type].__name__, "model": record.get("extract_model", "unknown"),
                          "data": record["extraction"]})
    return calls
