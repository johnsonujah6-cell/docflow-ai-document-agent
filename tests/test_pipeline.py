"""End-to-end pipeline and CLI tests with a scripted fake Gemini and a temp database."""

import json
from pathlib import Path

import pytest
from fakes import api_error, make_client, reply

from docflow.cli import main
from docflow.config import Settings
from docflow.pipeline import Pipeline
from docflow.schemas import DocType, Status
from docflow.store import Store

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
INV001 = SAMPLES / "inv_001_usd_clean.pdf"


def classification(doc_type="invoice", suspicious=False):
    return reply(json.dumps({"doc_type": doc_type, "confidence": 0.98, "reason": "test",
                             "suspicious_instructions": suspicious, "language": "en"}))


def extraction_from_truth(sample: str):
    """A perfect extraction built from the sample's ground truth, with evidence that exists in the PDF."""
    truth = json.loads((SAMPLES / f"{sample}.expected.json").read_text(encoding="utf-8"))["fields"]
    out = {}
    for name, value in truth.items():
        if name == "line_items":
            out[name] = [{**item, "confidence": 0.95} for item in value]
        else:
            evidence = None
            if value is not None:
                evidence = f"{value:,.2f}" if isinstance(value, float) else str(value)
            out[name] = {"value": value, "confidence": 0.95 if value is not None else 0.0,
                         "evidence": evidence, "page": 1}
    # Dates are printed differently from ISO; quote them as printed so grounding passes.
    out["invoice_date"]["evidence"], out["due_date"]["evidence"] = "Nov 3, 2026", "Dec 3, 2026"
    out["currency"]["evidence"] = "$"
    return reply(json.dumps(out))


@pytest.fixture
def pipeline(tmp_path):
    def build(script):
        client, fake, _ = make_client(script)
        settings = Settings(_env_file=None, data_dir=tmp_path / "data", date_order="MDY")
        p = Pipeline(store=Store(settings.data_dir), client=client, settings=settings)
        return p, fake
    return build


def test_clean_invoice_end_to_end_is_auto_approved_and_saved(pipeline):
    p, fake = pipeline([classification(), extraction_from_truth("inv_001_usd_clean")])
    result = p.process_file(INV001)

    assert result.status == Status.AUTO_APPROVED, result.review_reasons
    assert result.doc_type == DocType.INVOICE
    assert result.fields["total_amount"]["value"] == 6804.0  # (4800 + 6x150 + 600) x 1.08
    assert result.usage == {"input": 200, "output": 40, "llm_calls": 2}
    assert result.prompt_version and result.processing_ms is not None
    assert p.store.get_result(result.document_id).status == Status.AUTO_APPROVED
    assert len(list((p.store.data_dir / "files").iterdir())) == 1  # original kept for reviewers


def test_same_file_twice_second_is_duplicate_with_zero_api_calls(pipeline):
    p, fake = pipeline([classification(), extraction_from_truth("inv_001_usd_clean")])
    first = p.process_file(INV001)
    second = p.process_file(INV001)

    assert second.status == Status.DUPLICATE and second.duplicate_of == first.document_id
    assert len(fake.calls) == 2  # only the first file's classify + extract
    assert second.usage == {}


def test_bad_file_is_rejected_and_recorded(pipeline):
    p, fake = pipeline([])
    result = p.process_file(SAMPLES / "edge" / "locked.pdf")

    assert result.status == Status.REJECTED and result.error.startswith("encrypted_pdf")
    assert p.store.get_result(result.document_id) is not None
    assert fake.calls == []


def test_missing_file_is_rejected_without_crashing(pipeline):
    p, _ = pipeline([])

    assert p.process_file(SAMPLES / "nope.pdf").status == Status.REJECTED


def test_gemini_down_gives_error_and_resubmission_later_works(pipeline):
    p, fake = pipeline([api_error(503)] * 9 + [classification(), extraction_from_truth("inv_001_usd_clean")])
    failed = p.process_file(INV001)

    assert failed.status == Status.ERROR and "Safe to resubmit" in failed.error
    retried = p.process_file(INV001)  # the error'd attempt must not count as "seen before"
    assert retried.status == Status.AUTO_APPROVED


def test_bad_api_key_is_reported_as_config_error(pipeline):
    p, _ = pipeline([api_error(403)])

    assert p.process_file(INV001).error.startswith("llm_config")


def test_unknown_document_rejected_without_extraction_call(pipeline):
    p, fake = pipeline([classification("unknown")])
    result = p.process_file(SAMPLES / "doc_002_unknown_menu.pdf")

    assert result.status == Status.REJECTED
    assert len(fake.calls) == 1


def test_type_hint_skips_classification(pipeline):
    p, fake = pipeline([extraction_from_truth("inv_001_usd_clean")])
    result = p.process_file(INV001, doc_type_hint=DocType.INVOICE)

    assert result.status == Status.AUTO_APPROVED
    assert len(fake.calls) == 1


def test_injection_flag_routes_to_review(pipeline):
    p, _ = pipeline([classification(suspicious=True), extraction_from_truth("inv_001_usd_clean")])

    assert p.process_file(INV001).status == Status.NEEDS_REVIEW


def test_a_bug_inside_the_pipeline_still_returns_a_saved_error_result(pipeline, monkeypatch):
    import docflow.pipeline as pl

    def broken(*args, **kwargs):
        raise ZeroDivisionError("simulated bug")

    monkeypatch.setattr(pl, "validate", broken)
    p, _ = pipeline([classification(), extraction_from_truth("inv_001_usd_clean")])
    result = p.process_file(INV001)

    assert result.status == Status.ERROR and result.error == "internal_error: ZeroDivisionError"
    assert p.store.get_result(result.document_id).status == Status.ERROR


# --- CLI ---------------------------------------------------------------------------------

def test_cli_review_flow(tmp_path, settings_env, capsys):
    settings_env(DATA_DIR=str(tmp_path / "data"))
    store = Store(tmp_path / "data")
    from test_store_review import save
    doc_id = save(store)
    store.close()

    assert main(["review", "list"]) == 0
    assert doc_id in capsys.readouterr().out

    assert main(["review", "correct", doc_id, "--by", "ada", "--set", "total_amount=202637.50",
                 "--set", "payment_terms=Net 30"]) == 0
    assert "approved" in capsys.readouterr().out

    assert main(["review", "approve", doc_id, "--by", "bola"]) == 1  # already approved
    assert "not waiting for review" in capsys.readouterr().err

    assert main(["show", doc_id]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert [a["event"] for a in shown["audit"]] == ["processed", "review_corrected"]

    assert main(["stats"]) == 0
    assert "approved" in capsys.readouterr().out


def test_cli_show_unknown_document(tmp_path, settings_env, capsys):
    settings_env(DATA_DIR=str(tmp_path / "data"))

    assert main(["show", "doc_missing"]) == 1


def test_error_after_classification_keeps_the_document_type(pipeline):
    p, _ = pipeline([classification()] + [api_error(429, "Quota exceeded for metric: requests per day")] * 9)
    result = p.process_file(INV001)

    assert result.status == Status.ERROR
    assert result.doc_type == DocType.INVOICE  # what we learned before the failure is kept
    assert "per day" in result.error            # Google's reason reaches the operator
