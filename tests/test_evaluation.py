"""Evaluation harness tests: value comparison, scoring, metrics, calibration and record/replay."""

import json
from pathlib import Path

import pytest
from fakes import make_client
from test_pipeline import classification, extraction_from_truth

from docflow.config import Settings
from docflow.evaluation import (
    CORRECT, CORRECT_EMPTY, HALLUCINATED, MISSED, WRONG, FieldScore, calibration, expected_status,
    field_outcome, load_golden, render_markdown, same_value, score_document, summarize,
)
from docflow.llm import LLMError
from docflow.pipeline import Pipeline
from docflow.replay import RecordingClient, ReplayClient, calls_from_legacy_record
from docflow.schemas import ProcessingResult, Status
from docflow.store import Store

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


def golden(name):
    return next(d for d in load_golden(SAMPLES) if d.name == name)


# --- comparing values ------------------------------------------------------------------------

@pytest.mark.parametrize("got, expected, ok", [
    (6804.0, 6804, True), (6804.004, 6804.0, True), (6804.01, 6804.0, False),
    ("ACME office  Supplies", "Acme Office Supplies", True),
    ("12 Marina Road\nLagos", "12 Marina Road, Lagos", True),
    ("INV-001.", "INV-001", True), ("INV-001", "INV-0011", False),
    (4821, "4821", True), (None, None, True), ("", None, True), (None, "x", False),
])
def test_same_value(got, expected, ok):
    assert same_value(got, expected) is ok


@pytest.mark.parametrize("got, expected, outcome", [
    ("a", "a", CORRECT), (None, None, CORRECT_EMPTY), ("b", "a", WRONG),
    (None, "a", MISSED), ("a", None, HALLUCINATED),
])
def test_field_outcome(got, expected, outcome):
    assert field_outcome(got, expected) == outcome


def test_expected_status_follows_what_each_sample_tests():
    assert expected_status(golden("inv_001_usd_clean").truth) == "auto_approved"
    assert expected_status(golden("inv_005_bad_totals").truth) == "needs_review"
    assert expected_status(golden("inv_008_usd_resent").truth) == "duplicate"
    assert expected_status(golden("doc_002_unknown_menu").truth) == "rejected"
    assert expected_status(golden("doc_001_contract").truth) == "needs_review"  # no extractor yet
    assert expected_status({"doc_type": "invoice", "expected_status": "needs_review"}) == "needs_review"


def test_golden_set_is_complete_and_ordered():
    names = [d.name for d in load_golden(SAMPLES)]
    assert len(names) == 13 and names == sorted(names)
    assert {"stm_001_bank_statement", "shp_001_bill_of_lading"} <= set(names)
    assert names.index("inv_001_usd_clean") < names.index("inv_008_usd_resent")  # original before its copy


# --- scoring documents -----------------------------------------------------------------------

def result_from_truth(name, status="auto_approved", **changes):
    """A ProcessingResult whose fields equal the ground truth, then `changes` applied."""
    truth = golden(name).truth
    fields = {k: ({"value": v, "confidence": 0.95} if k != "line_items" else v) for k, v in truth["fields"].items()}
    for k, v in changes.items():
        fields[k] = {"value": v, "confidence": 0.97}
    return ProcessingResult(document_id="d1", filename=name, file_sha256="x", doc_type=truth["doc_type"],
                            status=status, fields=fields, field_confidence={k: 0.95 for k in fields})


def test_perfect_result_scores_perfectly():
    s = score_document(golden("inv_001_usd_clean"), result_from_truth("inv_001_usd_clean"))
    assert s.fields_ok and not s.unsafe_auto_approval
    assert s.line_items_correct == s.line_items_expected == 3


def test_one_wrong_total_on_an_auto_approved_doc_is_unsafe():
    s = score_document(golden("inv_001_usd_clean"), result_from_truth("inv_001_usd_clean", total_amount=6084.0))
    wrong = [f for f in s.fields if f.outcome != CORRECT and f.outcome != CORRECT_EMPTY]
    assert [(f.name, f.outcome) for f in wrong] == [("total_amount", WRONG)]
    assert s.unsafe_auto_approval  # wrong money, nobody would have looked


def test_same_mistake_sent_to_review_is_not_unsafe():
    s = score_document(golden("inv_001_usd_clean"),
                       result_from_truth("inv_001_usd_clean", status="needs_review", total_amount=6084.0))
    assert not s.unsafe_auto_approval


def test_missing_line_item_makes_doc_not_ok():
    r = result_from_truth("inv_001_usd_clean")
    r.fields["line_items"] = r.fields["line_items"][:2]
    s = score_document(golden("inv_001_usd_clean"), r)
    assert (s.line_items_correct, s.line_items_expected, s.line_items_got) == (2, 3, 2)
    assert not s.fields_ok


def test_error_result_is_not_scored_and_not_counted_as_wrong():
    r = ProcessingResult(document_id="d", filename="f", file_sha256="x", status=Status.ERROR, error="llm_unavailable")
    s = score_document(golden("inv_001_usd_clean"), r)
    summary = summarize([s])
    assert not s.scored and summary["errors"] == ["inv_001_usd_clean"] and summary["field_accuracy"] is None


def test_precision_and_recall_count_the_right_things():
    # One invented value (hallucinated) and one missed value on top of a perfect extraction.
    r = result_from_truth("inv_002_ngn_vat", purchase_order_number="PO-999", vendor_tax_id=None)
    truth = golden("inv_002_ngn_vat").truth["fields"]
    assert truth["purchase_order_number"] is None and truth["vendor_tax_id"] is not None  # premise of the test
    m = summarize([score_document(golden("inv_002_ngn_vat"), r)])
    assert m["outcomes"][HALLUCINATED] == 1 and m["outcomes"][MISSED] == 1
    filled = m["outcomes"][CORRECT] + 1          # correct + the hallucinated one
    present = m["outcomes"][CORRECT] + 1         # correct + the missed one
    assert m["precision"] == pytest.approx(m["outcomes"][CORRECT] / filled)
    assert m["recall"] == pytest.approx(m["outcomes"][CORRECT] / present)


def test_issue_detection_reads_validation_and_reasons():
    from docflow.schemas.common import Severity, ValidationIssue
    r = result_from_truth("inv_006_missing_fields", status="needs_review")
    r.missing_fields = ["invoice_number"]
    r.validation = [ValidationIssue(rule="required_field", passed=False, severity=Severity.ERROR,
                                    message="m", field="invoice_date")]
    s = score_document(golden("inv_006_missing_fields"), r)
    assert s.issues_caught == ["missing_required:invoice_number", "missing_required:invoice_date"]

    r7 = result_from_truth("inv_007_injection", status="needs_review")
    r7.review_reasons = ["The document contains text that tries to instruct an AI system. Verify..."]
    assert score_document(golden("inv_007_injection"), r7).issues_caught == ["prompt_injection_text"]


def test_calibration_bins_and_ece():
    fields = [FieldScore("a", CORRECT, 1, 1, 0.9, 0.9)] * 3 + [FieldScore("b", WRONG, 1, 2, 0.9, 0.9)] + \
             [FieldScore("c", CORRECT_EMPTY, None, None, 0.0, 0.0)]  # empty fields claim nothing: excluded
    rows, ece = calibration(fields, "model_confidence")
    bucket = next(r for r in rows if r["n"])
    assert bucket["n"] == 4 and bucket["accuracy"] == 0.75 and bucket["avg_conf"] == pytest.approx(0.9)
    assert ece == pytest.approx(0.15)  # said 90%, was right 75%


def test_report_renders_with_mistakes_and_errors():
    good = score_document(golden("inv_001_usd_clean"), result_from_truth("inv_001_usd_clean", total_amount=1.0))
    err = score_document(golden("inv_002_ngn_vat"), ProcessingResult(
        document_id="d", filename="f", file_sha256="x", status=Status.ERROR, error="llm_unavailable: x"))
    md = render_markdown([good, err], summarize([good, err]), "T", {"Run": "r"})
    assert "Unsafe auto-approvals** | **1**" in md and "| inv_001_usd_clean | total_amount | wrong |" in md
    assert "not classified" in md and "1 not scored" in md


# --- record and replay -----------------------------------------------------------------------

def test_record_then_replay_gives_identical_result_without_api_calls(tmp_path):
    client, fake, _ = make_client([classification(), extraction_from_truth("inv_001_usd_clean")])
    recorder = RecordingClient(client)
    settings = Settings(_env_file=None, data_dir=tmp_path / "a", date_order="MDY")
    live = Pipeline(store=Store(settings.data_dir), client=recorder, settings=settings).process_file(
        SAMPLES / "inv_001_usd_clean.pdf")
    assert [c["schema"] for c in recorder.calls] == ["Classification", "Invoice"]

    calls = json.loads(json.dumps(recorder.calls))  # as if saved to disk and loaded again
    settings_b = Settings(_env_file=None, data_dir=tmp_path / "b", date_order="MDY")
    replayed = Pipeline(store=Store(settings_b.data_dir), client=ReplayClient(calls), settings=settings_b) \
        .process_file(SAMPLES / "inv_001_usd_clean.pdf")
    assert len(fake.calls) == 2  # replay made no further calls
    assert replayed.status == live.status == Status.AUTO_APPROVED
    assert replayed.fields == live.fields and replayed.field_confidence == live.field_confidence


def test_replay_repeats_last_answer_for_unrecorded_retry_and_fails_when_nothing_recorded():
    from docflow.classify import Classification
    call = {"schema": "Classification", "data": {"doc_type": "invoice", "confidence": 0.9, "reason": "r",
                                                 "suspicious_instructions": False, "language": "en"}}
    replay = ReplayClient([call])
    assert replay.generate_structured([], Classification).data.confidence == 0.9
    assert replay.generate_structured([], Classification).data.confidence == 0.9  # the retry
    with pytest.raises(LLMError):
        ReplayClient([]).generate_structured([], Classification)


def test_legacy_live_run_records_convert():
    record = {"classification": {"doc_type": "receipt"}, "classify_model": "m1",
              "extraction": {"x": 1}, "extract_model": "m2"}
    calls = calls_from_legacy_record(record)
    assert [(c["schema"], c["model"]) for c in calls] == [("Classification", "m1"), ("Receipt", "m2")]
    assert calls_from_legacy_record({"classification": {"doc_type": "unknown"}})[0]["schema"] == "Classification"
