"""Validation rule tests. Each rule: one case that must pass, one that must fail."""

from datetime import date
from pathlib import Path

import pytest

from docflow.ingest import ingest_file
from docflow.schemas import DocType, Invoice, Receipt, Severity
from docflow.validate import failed, validate

TODAY = date(2026, 11, 17)
SAMPLES = Path(__file__).resolve().parent.parent / "samples"


def f(value, evidence=None, confidence=0.95):
    return {"value": value, "evidence": evidence, "confidence": confidence}


def good_invoice(**overrides) -> Invoice:
    """A correct invoice matching samples/inv_002_ngn_vat.pdf exactly."""
    data = {
        "invoice_number": f("AOS-2026-0417", "AOS-2026-0417"),
        "invoice_date": f("2026-11-03", "03/11/2026"),
        "due_date": f("2026-12-03", "03/12/2026"),
        "vendor_name": f("Acme Office Supplies Ltd", "Acme Office Supplies Ltd"),
        "currency": f("NGN", "₦"),
        "subtotal": f(188500.0, "₦188,500.00"),
        "tax_amount": f(14137.5, "₦14,137.50"),
        "total_amount": f(202637.5, "₦202,637.50"),
        "line_items": [
            {"description": "A4 paper (box of 5 reams)", "quantity": 10, "unit_price": 8500, "amount": 85000},
            {"description": "Printer toner cartridge", "quantity": 2, "unit_price": 42000, "amount": 84000},
            {"description": "Stapler, heavy duty", "quantity": 3, "unit_price": 6500, "amount": 19500},
        ],
    }
    data.update(overrides)
    return Invoice.model_validate(data)


def rules_failed(issues, severity=None):
    return {i.rule for i in failed(issues, severity)}


# --- the clean case ------------------------------------------------------------

def test_correct_invoice_has_no_errors():
    issues = validate(DocType.INVOICE, good_invoice(), today=TODAY)

    assert failed(issues, Severity.ERROR) == []
    # Only expected warning: 03/11/2026 and 03/12/2026 can be read two ways.
    assert rules_failed(issues, Severity.WARNING) == {"ambiguous_date"}
    assert any(i.rule == "totals_match" and i.passed for i in issues)


# --- required fields -----------------------------------------------------------

def test_missing_required_fields_are_errors():
    inv = good_invoice(invoice_number=f(None), invoice_date=f(None), due_date=f(None))
    errors = failed(validate(DocType.INVOICE, inv, today=TODAY), Severity.ERROR)

    assert {(i.rule, i.field) for i in errors} == {("required_field", "invoice_number"), ("required_field", "invoice_date")}


def test_blank_string_counts_as_missing():
    issues = validate(DocType.INVOICE, good_invoice(vendor_name=f("   ")), today=TODAY)

    assert ("required_field", "vendor_name") in {(i.rule, i.field) for i in failed(issues)}


# --- totals ---------------------------------------------------------------------

def test_total_not_equal_subtotal_plus_tax_is_an_error():
    issues = validate(DocType.INVOICE, good_invoice(total_amount=f(205000.0, "₦205,000.00")), today=TODAY)
    msg = next(i.message for i in failed(issues) if i.rule == "totals_match")

    assert "202,637.50" in msg and "205,000.00" in msg  # the reviewer sees the actual numbers


def test_rounding_within_two_cents_is_accepted():
    issues = validate(DocType.INVOICE, good_invoice(total_amount=f(202637.51, "₦202,637.51")), today=TODAY)

    assert "totals_match" not in rules_failed(issues)


def test_float_artifacts_do_not_cause_false_alarms():
    inv = good_invoice(
        subtotal=f(0.1 + 0.2, "0.30"), tax_amount=f(0.0, "0.00"), total_amount=f(0.3, "0.30"),
        line_items=[{"description": "x", "quantity": 1, "unit_price": 0.3, "amount": 0.3}],
    )
    assert "totals_match" not in rules_failed(validate(DocType.INVOICE, inv, today=TODAY))


def test_line_items_not_adding_up_to_subtotal():
    items = [{"description": "A", "quantity": 1, "unit_price": 100000, "amount": 100000}]
    issues = validate(DocType.INVOICE, good_invoice(line_items=items), today=TODAY)

    assert "line_items_sum" in rules_failed(issues, Severity.ERROR)


def test_line_math_error_is_a_warning():
    items = [
        {"description": "A4 paper", "quantity": 10, "unit_price": 8500, "amount": 85000},
        {"description": "Toner", "quantity": 2, "unit_price": 40000, "amount": 84000},  # 2 x 40,000 != 84,000
        {"description": "Stapler", "quantity": 3, "unit_price": 6500, "amount": 19500},
    ]
    issues = validate(DocType.INVOICE, good_invoice(line_items=items), today=TODAY)

    assert "line_item_math" in rules_failed(issues, Severity.WARNING)
    assert "line_items_sum" not in rules_failed(issues)  # the printed amounts still add up


def test_receipt_tip_is_included_in_total():
    rcp = Receipt.model_validate({
        "merchant_name": f("Cafe"), "transaction_date": f("2026-11-15", "15 Nov 2026"), "currency": f("NGN"),
        "subtotal": f(10000.0), "tax_amount": f(750.0), "tip_amount": f(1000.0), "total_amount": f(11750.0),
        "line_items": [{"description": "Lunch", "quantity": 1, "unit_price": 10000, "amount": 10000}],
    })
    assert failed(validate(DocType.RECEIPT, rcp, today=TODAY), Severity.ERROR) == []


def test_implausible_tax_rate_warns():
    inv = good_invoice(tax_amount=f(94250.0, "₦94,250.00"), total_amount=f(282750.0, "₦282,750.00"))
    assert "tax_rate_plausible" in rules_failed(validate(DocType.INVOICE, inv, today=TODAY), Severity.WARNING)


def test_negative_amount_is_an_error():
    inv = good_invoice(total_amount=f(-5.0, "-5.00"))
    assert "amount_non_negative" in rules_failed(validate(DocType.INVOICE, inv, today=TODAY), Severity.ERROR)


# --- dates ----------------------------------------------------------------------

def test_invalid_date_format():
    inv = good_invoice(invoice_date=f("2026-13-45", "45/13/2026"))
    assert "date_format" in rules_failed(validate(DocType.INVOICE, inv, today=TODAY), Severity.ERROR)


def test_future_invoice_date_is_an_error():
    inv = good_invoice(invoice_date=f("2027-06-01", "1 June 2027"), due_date=f(None))
    assert "date_not_future" in rules_failed(validate(DocType.INVOICE, inv, today=TODAY), Severity.ERROR)


def test_very_old_invoice_warns():
    inv = good_invoice(invoice_date=f("2023-01-10", "10 January 2023"), due_date=f(None))
    assert "date_not_stale" in rules_failed(validate(DocType.INVOICE, inv, today=TODAY), Severity.WARNING)


def test_due_date_before_invoice_date():
    inv = good_invoice(due_date=f("2026-10-01", "1 October 2026"))
    assert "due_after_issue" in rules_failed(validate(DocType.INVOICE, inv, today=TODAY), Severity.ERROR)


@pytest.mark.parametrize(("evidence", "ambiguous"), [
    ("03/11/2026", True),          # 3 Nov or 11 Mar
    ("13/11/2026", False),         # 13 can only be a day
    ("11/11/2026", False),         # same either way
    ("14 November 2026", False),   # month written out
    ("2026-11-03", False),         # ISO is unambiguous
])
def test_ambiguous_date_detection(evidence, ambiguous):
    inv = good_invoice(invoice_date=f("2026-11-03", evidence), due_date=f(None))
    assert ("ambiguous_date" in rules_failed(validate(DocType.INVOICE, inv, today=TODAY))) is ambiguous


# --- currency -------------------------------------------------------------------

@pytest.mark.parametrize(("code", "outcome"), [("NGN", None), ("ngn", None), ("Naira", "error"), ("ISK", "warning")])
def test_currency_codes(code, outcome):
    issues = [i for i in validate(DocType.INVOICE, good_invoice(currency=f(code)), today=TODAY)
              if i.rule == "currency_code" and not i.passed]
    if outcome is None:
        assert issues == []
    else:
        assert issues[0].severity == outcome


# --- grounding (needs the real PDF text) -------------------------------------------

@pytest.fixture
def inv002_pdf():
    return ingest_file(SAMPLES / "inv_002_ngn_vat.pdf")


def test_correct_values_are_grounded_in_pdf_text(inv002_pdf):
    issues = validate(DocType.INVOICE, good_invoice(), doc=inv002_pdf, today=TODAY)

    assert [i for i in issues if i.rule == "grounded" and not i.passed] == []
    assert any(i.rule == "grounded" and i.passed for i in issues)


def test_hallucinated_invoice_number_is_a_grounding_error(inv002_pdf):
    inv = good_invoice(invoice_number=f("AOS-2026-9999", "AOS-2026-9999"))
    errors = [i for i in failed(validate(DocType.INVOICE, inv, doc=inv002_pdf, today=TODAY), Severity.ERROR)
              if i.rule == "grounded"]

    assert errors and errors[0].field == "invoice_number"


def test_value_that_contradicts_its_own_evidence(inv002_pdf):
    # Evidence quote is real, but the number the model returned is not what it says.
    inv = good_invoice(tax_amount=f(14317.5, "₦14,137.50"), total_amount=f(202817.5, "₦202,637.50"))
    grounding = {i.field for i in failed(validate(DocType.INVOICE, inv, doc=inv002_pdf, today=TODAY)) if i.rule == "grounded"}

    assert {"tax_amount", "total_amount"} <= grounding


def test_grounding_skipped_for_scans():
    scan = ingest_file(SAMPLES / "inv_003_eur_scanned.pdf")
    inv = good_invoice(invoice_number=f("ANYTHING", "ANYTHING"))

    assert not any(i.rule == "grounded" for i in validate(DocType.INVOICE, inv, doc=scan, today=TODAY))


def test_unknown_doc_type_has_no_rules():
    assert validate(DocType.CONTRACT, good_invoice(), today=TODAY) == []


# --- company date convention (DATE_ORDER) ----------------------------------------

def test_dmy_company_accepts_day_first_reading(settings_env):
    settings_env(DATE_ORDER="DMY")
    issues = validate(DocType.INVOICE, good_invoice(), today=TODAY)  # 03/11/2026 read as 3 Nov

    assert failed(issues) == []
    assert any(i.rule == "ambiguous_date" and i.passed for i in issues)


def test_dmy_company_rejects_month_first_reading(settings_env):
    settings_env(DATE_ORDER="DMY")
    inv = good_invoice(invoice_date=f("2026-03-11", "03/11/2026"), due_date=f(None))  # model read it US-style

    errors = failed(validate(DocType.INVOICE, inv, today=TODAY), Severity.ERROR)
    assert any(i.rule == "ambiguous_date" and "contradicts" in i.message for i in errors)


def test_mdy_company_flags_day_first_reading(settings_env):
    settings_env(DATE_ORDER="MDY")

    assert "ambiguous_date" in rules_failed(validate(DocType.INVOICE, good_invoice(), today=TODAY), Severity.ERROR)
