"""Step 12: contract, bank statement and shipping document - schemas, rules, dedupe, end to end."""

import json
from datetime import date
from pathlib import Path

import pytest
from fakes import make_client, reply
from test_pipeline import classification

from docflow.config import Settings
from docflow.dedupe import document_keys
from docflow.evaluation import load_golden, score_document
from docflow.ingest import ingest_file
from docflow.pipeline import Pipeline
from docflow.schemas import SCHEMAS, BankStatement, Contract, DocType, Severity, ShippingDocument, Status, llm_json_schema
from docflow.store import Store
from docflow.validate import failed, validate

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
TODAY = date(2026, 11, 18)
DMY = Settings(_env_file=None, date_order="DMY")

# How each sample prints its dates (the extraction quotes them as evidence).
PRINTED_DATES = {
    "2026-10-01": "1 October 2026", "2026-10-31": "31 Oct 2026",
    "2026-11-10": "10 Nov 2026", "2026-11-14": "14 Nov 2026",
}
OVERRIDES = {  # evidence where the printed text differs from the value
    ("doc_001_contract", "agreement_date"): "made on 1 October 2026",
    ("doc_001_contract", "effective_date"): "12 months from 1 October 2026",
    ("doc_001_contract", "fee_frequency"): "per month",
    ("doc_001_contract", "is_signed"): "Signed for the Client: ____________________",
    ("doc_001_contract", "term_months"): "12 months",
    ("doc_001_contract", "payment_due_days"): "within 30 days",
    ("doc_001_contract", "termination_notice_days"): "60 days",
    ("doc_001_contract", "fee_amount"): "NGN 250,000",
    ("stm_001_bank_statement", "account_number_last4"): "0123457310",
    ("stm_001_bank_statement", "statement_period_start"): "01 Oct 2026",
    ("shp_001_bill_of_lading", "document_kind"): "BILL OF LADING",
}


def truth(name):
    return json.loads((SAMPLES / f"{name}.expected.json").read_text(encoding="utf-8"))


def perfect_extraction(name, **changes):
    """The sample's ground truth as a model answer, with evidence that really is on the page."""
    fields = {**truth(name)["fields"], **changes}
    out = {}
    for key, value in fields.items():
        if isinstance(value, list):
            out[key] = [{**row, "confidence": 0.95} for row in value]
            continue
        if (name, key) in OVERRIDES:
            evidence = OVERRIDES[(name, key)]
        elif value is None:
            evidence = None
        elif isinstance(value, str) and value in PRINTED_DATES:
            evidence = PRINTED_DATES[value]
        elif isinstance(value, float) and not value.is_integer() or isinstance(value, float) and value >= 1000:
            evidence = f"{value:,.2f}"
        else:
            evidence = str(value)
        out[key] = {"value": value, "confidence": 0.95 if value is not None else 0.0, "evidence": evidence, "page": 1}
    return out


def model(name, **changes):
    doc_type = DocType(truth(name)["doc_type"])
    return SCHEMAS[doc_type].model_validate(perfect_extraction(name, **changes))


def rules_failed(issues, severity=None):
    return {i.rule for i in failed(issues, severity)}


# --- schemas -----------------------------------------------------------------------------

@pytest.mark.parametrize("schema", [Contract, BankStatement, ShippingDocument])
def test_new_schemas_are_registered_and_llm_ready(schema):
    assert schema in SCHEMAS.values()
    s = llm_json_schema(schema)
    assert "$defs" not in json.dumps(s) and set(s["required"]) == set(s["properties"])
    assert set(schema.REQUIRED_FIELDS) <= set(s["properties"])


# --- bank statement rules ----------------------------------------------------------------

def stm(**changes):
    return validate(DocType.BANK_STATEMENT, model("stm_001_bank_statement", **changes),
                    ingest_file(SAMPLES / "stm_001_bank_statement.pdf"), today=TODAY, settings=DMY)


def test_sample_statement_passes_every_check():
    issues = stm()
    assert failed(issues) == [], [i.message for i in failed(issues)]
    assert "statement_balance" in {i.rule for i in issues}


def test_missing_transaction_breaks_the_balance():
    rows = truth("stm_001_bank_statement")["fields"]["transactions"]
    issues = stm(transactions=rows[:2] + rows[3:])  # the 600,000 salary line is lost
    assert "statement_balance" in rules_failed(issues, Severity.ERROR)
    assert "statement_totals" in rules_failed(issues, Severity.ERROR)
    assert "running_balance" in rules_failed(issues, Severity.WARNING)


def test_overdrawn_account_is_not_an_error():
    rows = [{"date": "2026-10-02", "description": "Rent", "credit": None, "debit": 1_500_000.0, "balance": -250_000.0}]
    data = model("stm_001_bank_statement", transactions=rows, closing_balance=-250_000.0,
                 total_credits=None, total_debits=None)
    issues = validate(DocType.BANK_STATEMENT, data, today=TODAY, settings=DMY)
    assert failed(issues, Severity.ERROR) == []


# --- shipping rules ----------------------------------------------------------------------

def shp(**changes):
    return validate(DocType.SHIPPING_DOCUMENT, model("shp_001_bill_of_lading", **changes),
                    ingest_file(SAMPLES / "shp_001_bill_of_lading.pdf"), today=TODAY, settings=DMY)


def test_bill_of_lading_package_mismatch_is_an_error():
    issues = shp()
    assert rules_failed(issues, Severity.ERROR) == {"packages_match"}
    msg = next(i.message for i in failed(issues))
    assert "18 packages" in msg and "19" in msg


def test_matching_packages_pass_and_weight_drift_is_a_warning():
    data = model("shp_001_bill_of_lading", total_packages=18, gross_weight_kg=400.0)
    issues = validate(DocType.SHIPPING_DOCUMENT, data, today=TODAY, settings=DMY)
    assert "packages_match" not in rules_failed(issues)
    assert "weight_match" in rules_failed(issues, Severity.WARNING)


def test_delivery_before_shipment_is_flagged():
    issues = shp(delivery_date="2026-11-01")
    assert "date_sequence" in rules_failed(issues, Severity.ERROR)


def test_decimal_weight_is_grounded():
    issues = shp()
    grounded = {i.field: i.passed for i in issues if i.rule == "grounded"}
    assert grounded["gross_weight_kg"] is True  # 352.5 found as "352.50 kg"


# --- contract rules ----------------------------------------------------------------------

def test_unsigned_contract_warns_signed_contract_passes():
    doc = ingest_file(SAMPLES / "doc_001_contract.pdf")
    unsigned = validate(DocType.CONTRACT, model("doc_001_contract"), doc, today=TODAY, settings=DMY)
    assert rules_failed(unsigned) == {"contract_signed"}
    signed = validate(DocType.CONTRACT, model("doc_001_contract", is_signed="yes"), today=TODAY, settings=DMY)
    assert "contract_signed" not in rules_failed(signed)


def test_contract_end_before_start_is_flagged():
    issues = validate(DocType.CONTRACT, model("doc_001_contract", end_date="2026-09-30"), today=TODAY, settings=DMY)
    assert "date_sequence" in rules_failed(issues, Severity.ERROR)


# --- duplicate keys ----------------------------------------------------------------------

def test_shipping_document_gets_a_key_without_any_amount():
    keys = document_keys(DocType.SHIPPING_DOCUMENT, model("shp_001_bill_of_lading"))
    assert keys.business_key and keys.total_cents is None


def test_same_account_next_month_is_not_a_duplicate():
    october = document_keys(DocType.BANK_STATEMENT, model("stm_001_bank_statement"))
    november = document_keys(DocType.BANK_STATEMENT, model("stm_001_bank_statement", statement_period_end="2026-11-30"))
    assert october.business_key and october.business_key != november.business_key


# --- end to end: each new sample through the real pipeline (fake Gemini) -------------------

@pytest.mark.parametrize("name, expected", [
    ("stm_001_bank_statement", Status.AUTO_APPROVED),
    ("shp_001_bill_of_lading", Status.NEEDS_REVIEW),
    ("doc_001_contract", Status.NEEDS_REVIEW),
])
def test_new_samples_end_to_end(tmp_path, name, expected):
    doc_type = truth(name)["doc_type"]
    client, fake, _ = make_client([classification(doc_type), reply(json.dumps(perfect_extraction(name)))])
    settings = Settings(_env_file=None, data_dir=tmp_path / "d", date_order="DMY")
    pipeline = Pipeline(store=Store(settings.data_dir), client=client, settings=settings)
    result = pipeline.process_file(SAMPLES / f"{name}.pdf")

    assert result.status == expected, result.review_reasons
    golden = next(g for g in load_golden(SAMPLES) if g.name == name)
    score = score_document(golden, result)
    assert score.fields_ok and score.issues_caught == score.issues_expected
    assert score.got_status == score.expected_status
    if name == "doc_001_contract":
        assert result.review_reasons[0].startswith("Contracts always need a human sign-off")
