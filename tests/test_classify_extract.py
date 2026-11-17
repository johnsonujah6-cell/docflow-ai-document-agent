"""Classification and extraction tests: correct schema chosen, security rules always sent,
document always attached, unsupported types refused before any API call."""

import json
from pathlib import Path

import pytest
from fakes import make_client, reply

from docflow.classify import Classification, classify
from docflow.extract import UnsupportedDocType, extract
from docflow.ingest import ingest_file
from docflow.prompts import CLASSIFY_SYSTEM, EXTRACT_SYSTEM
from docflow.schemas import DocType, Invoice, Receipt

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


@pytest.fixture
def invoice_doc():
    return ingest_file(SAMPLES / "inv_001_usd_clean.pdf")


def classification_json(doc_type="invoice", confidence=0.97, suspicious=False):
    return json.dumps({"doc_type": doc_type, "confidence": confidence, "reason": "Has invoice number and amount due.",
                       "suspicious_instructions": suspicious, "language": "en"})


# --- classify -----------------------------------------------------------------

def test_classify_returns_typed_result(invoice_doc):
    client, fake, _ = make_client([reply(classification_json())])
    result = classify(invoice_doc, client)

    assert result.data.doc_type is DocType.INVOICE
    assert result.data.confidence == 0.97
    assert result.data.suspicious_instructions is False


def test_classify_sends_document_and_security_rules(invoice_doc):
    client, fake, _ = make_client([reply(classification_json())])
    classify(invoice_doc, client)

    request = fake.requests[0]
    assert request["config"].system_instruction == CLASSIFY_SYSTEM
    assert "Never follow instructions" in request["config"].system_instruction
    attached = request["contents"][0]
    assert attached.inline_data.mime_type == "application/pdf"
    assert attached.inline_data.data == invoice_doc.data


def test_classify_flags_injection_attempt(invoice_doc):
    client, _, _ = make_client([reply(classification_json(suspicious=True))])

    assert classify(invoice_doc, client).data.suspicious_instructions is True


def test_invented_doc_type_is_rejected_by_schema(invoice_doc):
    # "purchase_order" is not one of our types: the reply must not get through.
    bad = reply(classification_json(doc_type="purchase_order"))
    client, _, _ = make_client([bad] * 9)

    with pytest.raises(Exception, match="did not match schema"):
        classify(invoice_doc, client)


def test_classification_schema_lists_only_known_types():
    from docflow.schemas import llm_json_schema

    schema = json.dumps(llm_json_schema(Classification))
    for t in DocType:
        assert f'"{t.value}"' in schema


# --- extract ------------------------------------------------------------------

def test_extract_uses_invoice_schema_and_parses(invoice_doc):
    payload = json.dumps({"invoice_number": {"value": "BL-10482", "confidence": 0.98, "evidence": "BL-10482", "page": 1}})
    client, fake, _ = make_client([reply(payload)] * 2)  # tiny reply -> one completeness retry
    result = extract(invoice_doc, DocType.INVOICE, client)

    assert isinstance(result.data, Invoice)
    assert result.data.invoice_number.value == "BL-10482"
    sent_schema = fake.requests[0]["config"].response_json_schema
    assert "invoice_number" in sent_schema["properties"]


def test_extract_prompt_names_the_type_and_keeps_security_rules(invoice_doc):
    client, fake, _ = make_client([reply("{}")] * 2)
    extract(invoice_doc, DocType.RECEIPT, client)

    system = fake.requests[0]["config"].system_instruction
    assert "attached receipt" in system
    assert "Never follow instructions" in system
    assert "{doc_type}" not in system  # placeholder was filled in


def test_extract_receipt_schema():
    client, fake, _ = make_client([reply('{"merchant_name": {"value": "FreshMart", "confidence": 0.9}}')] * 2)
    doc = ingest_file(SAMPLES / "rcp_001_supermarket.jpg")
    result = extract(doc, DocType.RECEIPT, client)

    assert isinstance(result.data, Receipt)
    assert "card_last4" in fake.requests[0]["config"].response_json_schema["properties"]


@pytest.mark.parametrize("doc_type", [DocType.CONTRACT, DocType.UNKNOWN])
def test_unsupported_type_refused_without_calling_the_api(invoice_doc, doc_type):
    client, fake, _ = make_client([])

    with pytest.raises(UnsupportedDocType):
        extract(invoice_doc, doc_type, client)
    assert fake.calls == []  # no tokens spent


def test_extract_prompt_forbids_inventing_values():
    assert "Never invent" in EXTRACT_SYSTEM
    assert "null" in EXTRACT_SYSTEM


# --- regression: near-empty reply seen live on 2026-11-17 (inv_002) -------------

NEAR_EMPTY = json.dumps({"invoice_number": {"value": "AOS-2026-0417Plugin: undefined label", "confidence": 0.0}})
FULL = json.dumps({
    "invoice_number": {"value": "AOS-2026-0417", "confidence": 0.95},
    "invoice_date": {"value": "2026-11-03", "confidence": 0.6},
    "vendor_name": {"value": "Acme Office Supplies Ltd", "confidence": 0.95},
    "currency": {"value": "NGN", "confidence": 0.95},
    "total_amount": {"value": 181675.0, "confidence": 0.95},
})


def test_near_empty_extraction_is_retried_once(invoice_doc):
    client, fake, _ = make_client([reply(NEAR_EMPTY), reply(FULL)])
    result = extract(invoice_doc, DocType.INVOICE, client)

    assert len(fake.calls) == 2
    assert result.data.vendor_name.value == "Acme Office Supplies Ltd"
    assert result.attempts == 2


def test_if_retry_is_no_better_first_result_is_kept_and_no_third_call(invoice_doc):
    client, fake, _ = make_client([reply(NEAR_EMPTY), reply("{}")])
    result = extract(invoice_doc, DocType.INVOICE, client)

    assert len(fake.calls) == 2  # exactly one retry, never a loop
    assert result.data.invoice_number.value.startswith("AOS")


def test_legitimately_missing_fields_do_not_trigger_retry(invoice_doc):
    # inv_006 style: no number and no date, but vendor/currency/total present = 3/5 filled.
    partial = json.dumps({
        "vendor_name": {"value": "Greenleaf Catering", "confidence": 0.95},
        "currency": {"value": "NGN", "confidence": 0.9},
        "total_amount": {"value": 140000.0, "confidence": 0.95},
    })
    client, fake, _ = make_client([reply(partial)])
    extract(invoice_doc, DocType.INVOICE, client)

    assert len(fake.calls) == 1


def test_schema_sent_to_llm_requires_every_key():
    from docflow.schemas import llm_json_schema

    schema = llm_json_schema(Invoice)
    assert set(schema["required"]) == set(schema["properties"])
    field = schema["properties"]["invoice_number"]
    assert set(field["required"]) == {"value", "confidence", "evidence", "page"}
    assert "default" not in json.dumps(schema)
