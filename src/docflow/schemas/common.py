"""Building blocks shared by every document type, plus the result envelope.

Two kinds of model live here:

1. Extraction field types (TextField, MoneyField, DateField, ...): the shape
   the LLM must fill in. Every field carries its own confidence and the exact
   text it was read from ("evidence"), so later steps can check it.

2. ProcessingResult: the envelope DocFlow returns for EVERY document, whatever
   happened (approved, needs review, duplicate, error). n8n, Sheets or any other
   system only ever has to understand this one shape.

Design rule: the schema checks SHAPE, not business correctness. A badly
formatted date must not make the whole extraction fail to parse; it should come
through and be flagged later by the validation rules (step 5). That is why
dates are strings here, and why confidence is clamped instead of rejected.
"""

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

SCHEMA_VERSION = "1.0"


# ---------------------------------------------------------------------------
# 1. Extraction field types (what the LLM fills in)
# ---------------------------------------------------------------------------

def clamp_confidence(v: Any) -> float:
    """LLMs occasionally return 1.2 or "high". Clamp numbers into 0..1 and
    treat anything unreadable as 0 (= "don't trust this field")."""
    try:
        return min(max(float(v), 0.0), 1.0)
    except (TypeError, ValueError):
        return 0.0


class _BaseField(BaseModel):
    """Common parts of every extracted field."""

    confidence: float = Field(
        default=0.0,
        description="Your confidence from 0.0 to 1.0 that the value is correct. Use 0.0 when value is null.",
    )
    evidence: str | None = Field(
        default=None,
        description="The exact text copied from the document that the value was read from. Null if not found.",
    )
    page: int | None = Field(default=None, description="1-based page number where the evidence appears.")

    _clamp = field_validator("confidence", mode="before")(clamp_confidence)


class TextField(_BaseField):
    value: str | None = Field(default=None, description="The value as text. Null if not present in the document.")


class MoneyField(_BaseField):
    value: float | None = Field(
        default=None,
        description="Amount as a plain number without currency symbols or thousands separators, e.g. 1250.50. Null if not present.",
    )


class NumberField(MoneyField):
    """A plain quantity that isn't money (days, months, packages, kilograms).
    Subclass of MoneyField on purpose: it gets the same number checks (grounding, non-negative)."""

    value: float | None = Field(default=None, description="The number only, without units. Null if not present.")


class DateField(_BaseField):
    value: str | None = Field(
        default=None,
        description="Date in ISO format YYYY-MM-DD. Convert from the document's format. Null if not present.",
    )


class LineItem(BaseModel):
    """One row of a table (invoice line, receipt item). One confidence for the whole row keeps the output small."""

    description: str | None = None
    quantity: float | None = None
    unit_price: float | None = None
    amount: float | None = Field(default=None, description="Line total as printed on the document.")
    confidence: float = Field(default=0.0, description="Confidence 0.0-1.0 that this row was read correctly.")

    _clamp = field_validator("confidence", mode="before")(clamp_confidence)


# ---------------------------------------------------------------------------
# 2. The result envelope (what DocFlow returns)
# ---------------------------------------------------------------------------

class DocType(StrEnum):
    INVOICE = "invoice"
    RECEIPT = "receipt"
    CONTRACT = "contract"
    BANK_STATEMENT = "bank_statement"
    SHIPPING_DOCUMENT = "shipping_document"
    UNKNOWN = "unknown"


class Status(StrEnum):
    AUTO_APPROVED = "auto_approved"  # passed every check, safe to post automatically
    NEEDS_REVIEW = "needs_review"    # a human must look (low confidence or failed rule)
    APPROVED = "approved"            # a human reviewed it (possibly corrected it) and approved it
    REJECTED = "rejected"            # not a supported document, or unusable file
    DUPLICATE = "duplicate"          # already processed before
    ERROR = "error"                  # processing failed (e.g. API down); safe to retry


class Severity(StrEnum):
    ERROR = "error"      # blocks auto-approval
    WARNING = "warning"  # worth showing a reviewer, does not block on its own


class ValidationIssue(BaseModel):
    rule: str                     # machine name, e.g. "totals_match"
    passed: bool
    severity: Severity
    message: str                  # human-readable explanation for the reviewer
    field: str | None = None      # which field the rule is about, if any


class ProcessingResult(BaseModel):
    model_config = ConfigDict(use_enum_values=True)

    schema_version: str = SCHEMA_VERSION
    document_id: str
    filename: str
    file_sha256: str
    doc_type: DocType = DocType.UNKNOWN
    doc_type_confidence: float = 0.0
    status: Status
    doc_confidence: float | None = None  # weakest-link score from routing (step 6)
    fields: dict[str, Any] = Field(default_factory=dict)  # the extraction, e.g. Invoice.model_dump()
    field_confidence: dict[str, float] = Field(default_factory=dict)  # adjusted per-field scores
    validation: list[ValidationIssue] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)    # required but null
    uncertain_fields: list[str] = Field(default_factory=list)  # below the confidence threshold
    duplicate_of: str | None = None
    review_reasons: list[str] = Field(default_factory=list)    # plain-English "why a human must look"
    error: str | None = None          # machine-readable code + message when status is error/rejected
    model: str | None = None
    prompt_version: str | None = None
    usage: dict[str, int] = Field(default_factory=dict)  # tokens: {"input": n, "output": m, "llm_calls": k}
    processing_ms: int | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
