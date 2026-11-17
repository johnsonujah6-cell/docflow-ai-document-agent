"""Schema tests: the shapes accept real-looking LLM output and survive bad output."""

import json

from docflow.schemas import Invoice, ProcessingResult, Status, llm_json_schema
from docflow.schemas.common import LineItem, MoneyField


def test_invoice_parses_typical_llm_output():
    raw = {
        "invoice_number": {"value": "INV-1042", "confidence": 0.98, "evidence": "Invoice # INV-1042", "page": 1},
        "total_amount": {"value": 1250.5, "confidence": 0.95, "evidence": "Total: $1,250.50", "page": 1},
        "line_items": [{"description": "Consulting", "quantity": 10, "unit_price": 125.05, "amount": 1250.5, "confidence": 0.9}],
    }
    invoice = Invoice.model_validate(raw)

    assert invoice.invoice_number.value == "INV-1042"
    assert invoice.total_amount.value == 1250.5
    assert invoice.line_items[0].amount == 1250.5


def test_fields_missing_from_llm_output_become_null_not_errors():
    invoice = Invoice.model_validate({})

    assert invoice.vendor_name.value is None
    assert invoice.vendor_name.confidence == 0.0
    assert invoice.line_items == []


def test_out_of_range_or_garbage_confidence_is_clamped():
    assert MoneyField.model_validate({"value": 1, "confidence": 1.7}).confidence == 1.0
    assert MoneyField.model_validate({"value": 1, "confidence": -0.2}).confidence == 0.0
    assert MoneyField.model_validate({"value": 1, "confidence": "high"}).confidence == 0.0
    assert LineItem.model_validate({"confidence": 5}).confidence == 1.0


def test_llm_schema_is_self_contained():
    schema = llm_json_schema(Invoice)
    text = json.dumps(schema)

    assert "$ref" not in text and "$defs" not in text
    # ClassVar config must NOT leak into what the LLM sees.
    assert "REQUIRED_FIELDS" not in text
    # Field-level descriptions survive the inlining.
    assert schema["properties"]["due_date"]["description"] == "Payment due date."


def test_result_envelope_serialises_to_plain_json():
    result = ProcessingResult(
        document_id="doc_1", filename="a.pdf", file_sha256="abc", status=Status.NEEDS_REVIEW,
        fields=Invoice().model_dump(), review_reasons=["total_amount missing"],
    )
    data = json.loads(result.model_dump_json())

    assert data["status"] == "needs_review"
    assert data["doc_type"] == "unknown"
    assert data["schema_version"] == "1.0"
    assert "created_at" in data
