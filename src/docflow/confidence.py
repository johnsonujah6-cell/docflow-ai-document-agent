"""Pipeline step 5: combine everything we know into one decision per document.

Inputs:  the classifier's verdict, the extracted fields (each with the model's own
         confidence), the validation issues, and facts about the file.
Output:  AUTO_APPROVED, NEEDS_REVIEW or REJECTED, plus plain-English reasons.

Why not just trust the model's confidence? In our live runs Gemini said 0.99-1.0
on almost everything, including an ambiguous date. LLM self-reported confidence
is a useful signal but poorly calibrated: it tends to be high whether the answer
is right or not. So we ADJUST it with evidence the model cannot fake:

  - a field that failed a validation ERROR rule      -> capped at 0.30
  - a field with a validation WARNING                -> capped at 0.60
  - scans/photos (no text layer, so no grounding)    -> multiplied by 0.95

A document is auto-approved only if EVERY one of these holds:
  1. we are sure what kind of document it is,
  2. nothing in it looks like an attempt to instruct an AI,
  3. no validation ERRORs,
  4. every required field's adjusted confidence is above the threshold,
  5. the total is within the auto-approval limit (if the company set one).
Anything else goes to a human, with reasons. "When in doubt, ask a human" is the
whole point: a reviewer's minute is cheap; paying a wrong invoice is not.
"""

from dataclasses import dataclass, field

from pydantic import BaseModel

from docflow.classify import Classification
from docflow.config import Settings, get_settings
from docflow.dedupe import DuplicateKind, DuplicateMatch
from docflow.ingest import IngestedDocument
from docflow.schemas import SCHEMAS, DocType, Severity, Status, ValidationIssue
from docflow.schemas.common import DateField, MoneyField, TextField

ERROR_CAP = 0.30
WARNING_CAP = 0.60


@dataclass
class Decision:
    status: Status
    doc_confidence: float                      # weakest link: the least certain required piece
    field_confidence: dict[str, float] = field(default_factory=dict)  # adjusted, per field
    missing_fields: list[str] = field(default_factory=list)
    uncertain_fields: list[str] = field(default_factory=list)
    review_reasons: list[str] = field(default_factory=list)
    duplicate_of: str | None = None


def adjust_field_confidence(
    data: BaseModel, issues: list[ValidationIssue], doc: IngestedDocument | None, settings: Settings
) -> dict[str, float]:
    worst: dict[str, Severity] = {}
    for issue in issues:
        if not issue.passed and issue.field:
            if issue.severity == Severity.ERROR or issue.field not in worst:
                worst[issue.field] = issue.severity

    unverifiable = doc is not None and not doc.has_text_layer
    adjusted: dict[str, float] = {}
    for name, f in data:
        if not isinstance(f, (TextField, MoneyField, DateField)):
            continue
        conf = f.confidence if f.value is not None else 0.0
        if unverifiable:
            conf *= settings.scan_confidence_factor
        if worst.get(name) == Severity.ERROR:
            conf = min(conf, ERROR_CAP)
        elif worst.get(name) == Severity.WARNING:
            conf = min(conf, WARNING_CAP)
        adjusted[name] = round(conf, 3)
    return adjusted


def decide(
    classification: Classification,
    data: BaseModel | None,
    issues: list[ValidationIssue],
    doc: IngestedDocument | None = None,
    settings: Settings | None = None,
    duplicate: DuplicateMatch | None = None,
) -> Decision:
    settings = settings or get_settings()
    c = classification
    pct = f"{c.confidence:.0%}"

    # A confirmed duplicate is never processed again, however good the extraction is.
    if duplicate is not None and duplicate.kind in (DuplicateKind.EXACT_FILE, DuplicateKind.SAME_DOCUMENT):
        return Decision(Status.DUPLICATE, c.confidence, review_reasons=[duplicate.message],
                        duplicate_of=duplicate.duplicate_of)

    # Not a business document at all -> reject (nothing for a human to process).
    if c.doc_type == DocType.UNKNOWN:
        return Decision(Status.REJECTED, c.confidence,
                        review_reasons=[f"Not a supported business document ({c.reason})"])

    # A real document type we can't extract yet (e.g. contract) -> a human handles it.
    if c.doc_type not in SCHEMAS or data is None:
        return Decision(Status.NEEDS_REVIEW, c.confidence,
                        review_reasons=[f"Recognised as {c.doc_type.value.replace('_', ' ')} ({pct}), "
                                        "but automatic extraction is not set up for this type yet."])

    reasons: list[str] = []
    always_review = getattr(type(data), "ALWAYS_REVIEW", None)
    if always_review:  # a business rule for the whole document type (e.g. contracts)
        reasons.append(always_review)
    if duplicate is not None:  # POSSIBLE duplicate: a human decides
        reasons.append(duplicate.message)
    if c.suspicious_instructions:
        reasons.append("The document contains text that tries to instruct an AI system. "
                       "Verify every value against the original before acting on it.")
    if c.confidence < settings.classify_confidence_threshold:
        reasons.append(f"Unsure of the document type ({c.doc_type.value}, {pct} confident).")

    for issue in issues:
        if not issue.passed and issue.severity == Severity.ERROR:
            reasons.append(issue.message)

    adjusted = adjust_field_confidence(data, issues, doc, settings)
    required = list(getattr(type(data), "REQUIRED_FIELDS", ()))
    missing = [n for n in required if getattr(data, n).value in (None, "")]
    uncertain = [
        n for n, conf in adjusted.items()
        if getattr(data, n).value not in (None, "") and conf < settings.field_confidence_threshold
    ]
    # Fields whose low score comes from a validation error are already explained by that
    # error's message; repeating "low confidence" for them is noise for the reviewer.
    explained = {i.field for i in issues if not i.passed and i.severity == Severity.ERROR}
    low_required = [n for n in uncertain if n in required and n not in explained]
    if low_required:
        reasons.append("Low confidence in required field(s): "
                       + ", ".join(f"{n} ({adjusted[n]:.2f})" for n in low_required) + ".")

    total = getattr(data, "total_amount", None)
    limit = settings.auto_approve_max_total
    if limit is not None and total is not None and total.value is not None and total.value > limit:
        reasons.append(f"Total {total.value:,.2f} is above the auto-approval limit of {limit:,.2f}.")

    present_required = [adjusted[n] for n in required if n not in missing]
    doc_conf = min([c.confidence, *present_required]) if not missing else 0.0

    # Deduplicate while keeping order (a missing field can produce more than one message).
    reasons = list(dict.fromkeys(reasons))
    status = Status.NEEDS_REVIEW if reasons else Status.AUTO_APPROVED
    return Decision(
        status=status,
        doc_confidence=round(doc_conf, 3),
        field_confidence=adjusted,
        missing_fields=missing,
        uncertain_fields=uncertain,
        review_reasons=reasons,
        duplicate_of=duplicate.duplicate_of if duplicate is not None else None,
    )
