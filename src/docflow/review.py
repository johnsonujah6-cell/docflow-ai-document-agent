"""Human-in-the-loop: what a reviewer can do with a document in the review queue.

Three actions, all only allowed on documents with status NEEDS_REVIEW:
- approve(): the extraction is right (or the human accepts it as printed).
- correct(): fix wrong/missing values, re-check them, then approve.
- reject():  don't process this document (fake, wrong company, unreadable...).

Every action records WHO did it, WHEN, and (for corrections) the old and new
value, in the reviews table and the audit log.

Corrections are also the most valuable data the system produces: each one is a
real example of the AI getting something wrong. They're saved to
data/corrections/ so they can become evaluation cases (step 11). That's how the
system gets measurably better over time instead of repeating the same mistakes.
"""

import json
import logging
from typing import Any

from pydantic import ValidationError

from docflow.dedupe import document_keys
from docflow.schemas import SCHEMAS, DocType, ProcessingResult, Status
from docflow.store import Store
from docflow.validate import failed, validate

logger = logging.getLogger(__name__)

CORRECTED_EVIDENCE = "[corrected by reviewer]"


class ReviewError(Exception):
    """The requested review action is not allowed.

    `kind` tells callers (the web API) what went wrong without parsing the message:
    "not_found", "conflict" (document is not waiting for review) or "invalid" (bad input).
    """

    def __init__(self, message: str, kind: str = "invalid"):
        super().__init__(message)
        self.kind = kind


def _load_for_review(store: Store, document_id: str, reviewer: str) -> ProcessingResult:
    if not reviewer or not reviewer.strip():
        raise ReviewError("A reviewer name is required for the audit trail.")
    result = store.get_result(document_id)
    if result is None:
        raise ReviewError(f"Document {document_id} not found.", kind="not_found")
    if result.status != Status.NEEDS_REVIEW:
        raise ReviewError(f"Document {document_id} is '{result.status}', not waiting for review.", kind="conflict")
    return result


def approve(store: Store, document_id: str, reviewer: str, note: str | None = None) -> ProcessingResult:
    result = _load_for_review(store, document_id, reviewer)
    result.status = Status.APPROVED
    store.update_result(result, Status.NEEDS_REVIEW, actor=reviewer, event="review_approved")
    store.add_review(document_id, "approve", reviewer, note=note)
    logger.info("review approved doc=%s", document_id)
    return result


def reject(store: Store, document_id: str, reviewer: str, reason: str) -> ProcessingResult:
    if not reason or not reason.strip():
        raise ReviewError("A reason is required to reject a document.")
    result = _load_for_review(store, document_id, reviewer)
    result.status = Status.REJECTED
    result.review_reasons = [*result.review_reasons, f"Rejected by reviewer: {reason}"]
    store.update_result(result, Status.NEEDS_REVIEW, actor=reviewer, event="review_rejected",
                        details={"reason": reason})
    store.add_review(document_id, "reject", reviewer, note=reason)
    logger.info("review rejected doc=%s", document_id)
    return result


def correct(
    store: Store, document_id: str, reviewer: str, corrections: dict[str, Any], note: str | None = None
) -> ProcessingResult:
    """Apply corrected values, re-run validation on them, and approve.

    `corrections` maps field name -> new value, e.g. {"total_amount": 106425.0}.
    Use None to clear a field. Line items cannot be corrected here (yet).
    The reviewer has the final say: remaining validation problems are recorded on
    the result (so they're visible later) but do not block the approval.
    """
    if not corrections:
        raise ReviewError("No corrections given. Use approve() if the extraction is right.")
    result = _load_for_review(store, document_id, reviewer)
    doc_type = DocType(result.doc_type)
    schema = SCHEMAS.get(doc_type)
    if schema is None:
        raise ReviewError(f"Corrections are not supported for '{doc_type}' documents.")

    fields = dict(result.fields)
    changes: dict[str, dict[str, Any]] = {}
    for name, new_value in corrections.items():
        if name == "line_items" or name not in fields or not isinstance(fields[name], dict):
            raise ReviewError(f"'{name}' is not a correctable field of a {doc_type.value}.")
        old_value = fields[name].get("value")
        fields[name] = {**fields[name], "value": new_value, "confidence": 1.0,
                        "evidence": CORRECTED_EVIDENCE if new_value is not None else None}
        changes[name] = {"old": old_value, "new": new_value}

    try:
        data = schema.model_validate(fields)  # type-checks the new values (e.g. a total must be a number)
    except ValidationError as exc:
        raise ReviewError(f"Invalid corrected value: {exc.errors()[0]['msg']}") from exc

    # Re-check the corrected document. No grounding (doc=None): the reviewer IS the evidence.
    issues = validate(doc_type, data)
    remaining = [i.message for i in failed(issues)]

    result.fields = data.model_dump()
    result.validation = issues
    for name in changes:
        result.field_confidence[name] = 1.0
    result.missing_fields = [n for n in result.missing_fields if fields.get(n, {}).get("value") is None]
    result.uncertain_fields = [n for n in result.uncertain_fields if n not in changes]
    result.status = Status.APPROVED
    if remaining:
        result.review_reasons = [*result.review_reasons,
                                 *[f"Approved by reviewer despite: {m}" for m in remaining]]

    keys = document_keys(doc_type, data)  # corrected vendor/number/total -> correct duplicate key
    store.update_result(result, Status.NEEDS_REVIEW, actor=reviewer, event="review_corrected", keys=keys,
                        details={"fields": sorted(changes)})
    store.add_review(document_id, "correct", reviewer, corrections=changes, note=note)
    _save_correction_example(store, result, changes)
    logger.info("review corrected doc=%s fields=%s", document_id, sorted(changes))
    return result


def _save_correction_example(store: Store, result: ProcessingResult, changes: dict) -> None:
    """Keep a record of what the AI got wrong. Stored under data/ (gitignored) because it
    contains real document values; anonymise before adding any to the shared eval set."""
    folder = store.data_dir / "corrections"
    folder.mkdir(exist_ok=True)
    example = {
        "document_id": result.document_id,
        "file_sha256": result.file_sha256,
        "doc_type": result.doc_type,
        "model": result.model,
        "changes": changes,
        "corrected_fields": {k: v.get("value") if isinstance(v, dict) else v for k, v in result.fields.items()},
    }
    (folder / f"{result.document_id}.json").write_text(json.dumps(example, indent=2, default=str), encoding="utf-8")
