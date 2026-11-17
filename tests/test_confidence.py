"""Routing tests: each auto-approval condition, when broken, sends the document to a human."""

from datetime import date
from pathlib import Path

import pytest
from test_validate import TODAY, f, good_invoice

from docflow.classify import Classification
from docflow.confidence import ERROR_CAP, WARNING_CAP, decide
from docflow.config import Settings
from docflow.ingest import ingest_file
from docflow.schemas import DocType, Status
from docflow.validate import validate

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
DMY = Settings(_env_file=None, date_order="DMY")


def cls(doc_type=DocType.INVOICE, confidence=0.98, suspicious=False):
    return Classification(doc_type=doc_type, confidence=confidence, reason="test", suspicious_instructions=suspicious)


def route(inv=None, classification=None, doc=None, settings=DMY, today: date = TODAY):
    inv = inv if inv is not None else good_invoice()
    issues = validate(DocType.INVOICE, inv, doc=doc, today=today, settings=settings)
    return decide(classification or cls(), inv, issues, doc=doc, settings=settings)


# --- the happy path -------------------------------------------------------------

def test_clean_invoice_is_auto_approved():
    d = route()

    assert d.status == Status.AUTO_APPROVED
    assert d.review_reasons == [] and d.missing_fields == [] and d.uncertain_fields == []
    assert d.doc_confidence == 0.95


# --- each condition, broken one at a time -----------------------------------------

def test_injection_flag_always_forces_review_even_if_everything_else_is_perfect():
    d = route(classification=cls(suspicious=True))

    assert d.status == Status.NEEDS_REVIEW
    assert "instruct an AI" in d.review_reasons[0]


def test_unsure_document_type_goes_to_review():
    d = route(classification=cls(confidence=0.62))

    assert d.status == Status.NEEDS_REVIEW
    assert "62%" in d.review_reasons[0]


def test_validation_error_goes_to_review_with_the_rule_message():
    d = route(good_invoice(total_amount=f(205000.0, "₦205,000.00")))

    assert d.status == Status.NEEDS_REVIEW
    assert any("205,000.00" in r for r in d.review_reasons)
    assert d.field_confidence["total_amount"] == ERROR_CAP


def test_missing_required_field_goes_to_review():
    d = route(good_invoice(invoice_number=f(None)))

    assert d.status == Status.NEEDS_REVIEW
    assert d.missing_fields == ["invoice_number"]
    assert d.doc_confidence == 0.0


def test_low_model_confidence_on_required_field_goes_to_review():
    d = route(good_invoice(vendor_name=f("Acme Office Supplies Ltd", "Acme Office Supplies Ltd", confidence=0.55)))

    assert d.status == Status.NEEDS_REVIEW
    assert "vendor_name" in d.uncertain_fields
    assert any("vendor_name (0.55)" in r for r in d.review_reasons)


def test_over_the_limit_goes_to_review():
    limited = Settings(_env_file=None, date_order="DMY", auto_approve_max_total=100000)
    d = route(settings=limited)

    assert d.status == Status.NEEDS_REVIEW
    assert any("auto-approval limit" in r for r in d.review_reasons)


# --- warnings and optional fields ---------------------------------------------------

def test_ambiguous_date_without_company_convention_goes_to_review():
    strict = Settings(_env_file=None, date_order="")
    d = route(settings=strict)

    assert d.status == Status.NEEDS_REVIEW
    assert d.field_confidence["invoice_date"] == WARNING_CAP
    assert "invoice_date" in d.uncertain_fields


def test_uncertain_optional_field_is_listed_but_does_not_block():
    inv = good_invoice(payment_terms=f("Net 30", "Net 30", confidence=0.4))
    d = route(inv)

    assert d.status == Status.AUTO_APPROVED
    assert d.uncertain_fields == ["payment_terms"]


def test_scans_are_trusted_slightly_less():
    scan = ingest_file(SAMPLES / "inv_003_eur_scanned.pdf")
    d = route(doc=scan)

    assert d.field_confidence["invoice_number"] == pytest.approx(0.95 * 0.95, abs=0.001)


def test_scan_with_borderline_confidence_tips_into_review():
    scan = ingest_file(SAMPLES / "inv_003_eur_scanned.pdf")
    inv = good_invoice(total_amount=f(202637.5, "₦202,637.50", confidence=0.88))  # 0.88 * 0.95 = 0.836 < 0.85

    assert route(inv, doc=scan).status == Status.NEEDS_REVIEW
    assert route(inv).status == Status.AUTO_APPROVED  # same values, digital PDF: approved


# --- document types without extraction ----------------------------------------------

def test_unknown_document_is_rejected():
    d = decide(cls(DocType.UNKNOWN, 0.95), None, [], settings=DMY)

    assert d.status == Status.REJECTED


def test_contract_goes_to_review_because_no_schema_yet():
    d = decide(cls(DocType.CONTRACT, 0.98), None, [], settings=DMY)

    assert d.status == Status.NEEDS_REVIEW
    assert "not set up for this type" in d.review_reasons[0]


def test_reasons_are_not_duplicated():
    d = route(good_invoice(invoice_number=f(None), invoice_date=f(None), due_date=f(None)))

    assert len(d.review_reasons) == len(set(d.review_reasons))


def test_low_confidence_is_not_repeated_for_fields_already_explained_by_an_error():
    d = route(good_invoice(total_amount=f(205000.0, "₦205,000.00")))

    assert not any("Low confidence" in r for r in d.review_reasons)
    assert "total_amount" in d.uncertain_fields  # still marked uncertain for the reviewer's UI


# --- duplicates -------------------------------------------------------------------------

def test_confirmed_duplicate_is_never_approved_even_if_perfect():
    from docflow.dedupe import DuplicateKind, DuplicateMatch

    dup = DuplicateMatch(DuplicateKind.SAME_DOCUMENT, "doc_1", "Same vendor, document number and total as doc_1.")
    inv = good_invoice()
    d = decide(cls(), inv, validate(DocType.INVOICE, inv, today=TODAY, settings=DMY), settings=DMY, duplicate=dup)

    assert d.status == Status.DUPLICATE
    assert d.duplicate_of == "doc_1"


def test_possible_duplicate_goes_to_review_naming_the_earlier_document():
    from docflow.dedupe import DuplicateKind, DuplicateMatch

    dup = DuplicateMatch(DuplicateKind.POSSIBLE, "doc_1", "Possible duplicate of doc_1: same vendor and total.")
    inv = good_invoice()
    d = decide(cls(), inv, validate(DocType.INVOICE, inv, today=TODAY, settings=DMY), settings=DMY, duplicate=dup)

    assert d.status == Status.NEEDS_REVIEW
    assert d.duplicate_of == "doc_1"
    assert "doc_1" in d.review_reasons[0]
