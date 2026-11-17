"""Storage and review-queue tests, each on a fresh SQLite database in a temp folder."""

import json

import pytest
from test_validate import good_invoice

from docflow.dedupe import DuplicateKind, check_document, check_exact_file, document_keys
from docflow.review import ReviewError, approve, correct, reject
from docflow.schemas import DocType, ProcessingResult, Status
from docflow.store import StaleUpdate, Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "data")
    yield s
    s.close()


def save(store, status=Status.NEEDS_REVIEW, inv=None, sha="sha-1", doc_id=None):
    inv = inv or good_invoice()
    result = ProcessingResult(
        document_id=doc_id or store.new_document_id(), filename="a.pdf", file_sha256=sha,
        doc_type=DocType.INVOICE, status=status, fields=inv.model_dump(), model="test-model",
        review_reasons=["Low confidence in required field(s): total_amount (0.40)."],
        uncertain_fields=["total_amount"],
    )
    store.save_result(result, document_keys(DocType.INVOICE, inv))
    return result.document_id


# --- storage -----------------------------------------------------------------------

def test_saved_result_round_trips(store):
    doc_id = save(store)
    loaded = store.get_result(doc_id)

    assert loaded.document_id == doc_id
    assert loaded.fields["invoice_number"]["value"] == "AOS-2026-0417"
    assert store.get_audit(doc_id)[0]["event"] == "processed"


def test_data_survives_reopening_the_database(tmp_path):
    first = Store(tmp_path / "data")
    doc_id = save(first)
    first.close()

    second = Store(tmp_path / "data")
    assert second.get_result(doc_id) is not None
    assert second.find_by_sha("sha-1") == doc_id  # duplicate checks survive restarts
    second.close()


def test_review_queue_lists_only_documents_waiting_for_review(store):
    waiting = save(store, Status.NEEDS_REVIEW, sha="a")
    save(store, Status.AUTO_APPROVED, sha="b")
    save(store, Status.REJECTED, sha="c")

    assert [r.document_id for r in store.list_by_status(Status.NEEDS_REVIEW)] == [waiting]
    assert store.counts_by_status() == {"needs_review": 1, "auto_approved": 1, "rejected": 1}


def test_store_is_a_working_duplicate_index(store):
    first = save(store)

    assert check_exact_file("sha-1", store).duplicate_of == first
    match = check_document(document_keys(DocType.INVOICE, good_invoice()), store)
    assert match.kind == DuplicateKind.SAME_DOCUMENT and match.duplicate_of == first


def test_rejected_documents_do_not_block_a_corrected_resubmission(store):
    save(store, Status.REJECTED)

    assert check_exact_file("sha-1", store) is None
    assert check_document(document_keys(DocType.INVOICE, good_invoice()), store) is None


def test_original_file_is_stored_once_by_fingerprint(store, tmp_path):
    from docflow.ingest import ingest_file
    from pathlib import Path

    doc = ingest_file(Path(__file__).resolve().parent.parent / "samples" / "inv_001_usd_clean.pdf")
    p1 = store.save_original(doc)
    p2 = store.save_original(doc)

    assert p1 == p2 and p1.read_bytes() == doc.data and p1.name.startswith(doc.sha256)


# --- approve / reject ----------------------------------------------------------------

def test_approve(store):
    doc_id = save(store)
    result = approve(store, doc_id, "ada@brightpath.ng", note="Checked against the PO")

    assert result.status == Status.APPROVED
    assert store.get_result(doc_id).status == Status.APPROVED
    review = store.get_reviews(doc_id)[0]
    assert (review["action"], review["reviewer"], review["note"]) == ("approve", "ada@brightpath.ng", "Checked against the PO")
    assert [a["event"] for a in store.get_audit(doc_id)] == ["processed", "review_approved"]


def test_cannot_approve_twice(store):
    doc_id = save(store)
    approve(store, doc_id, "ada")

    with pytest.raises(ReviewError, match="not waiting for review"):
        approve(store, doc_id, "bola")


def test_cannot_review_an_auto_approved_document(store):
    doc_id = save(store, Status.AUTO_APPROVED)

    with pytest.raises(ReviewError):
        reject(store, doc_id, "ada", "looks wrong")


def test_reviewer_name_is_required(store):
    doc_id = save(store)

    with pytest.raises(ReviewError, match="reviewer name"):
        approve(store, doc_id, "  ")


def test_reject_needs_a_reason_and_records_it(store):
    doc_id = save(store)
    with pytest.raises(ReviewError, match="reason"):
        reject(store, doc_id, "ada", "")

    result = reject(store, doc_id, "ada", "Vendor not on approved supplier list")
    assert result.status == Status.REJECTED
    assert "approved supplier list" in result.review_reasons[-1]


def test_simultaneous_reviews_cannot_both_win(store):
    """Two reviewers open the same document; the second save must fail, not overwrite."""
    doc_id = save(store)
    stale_copy = store.get_result(doc_id)  # reviewer B loaded it...
    approve(store, doc_id, "ada")          # ...then reviewer A approved first

    stale_copy.status = Status.REJECTED
    with pytest.raises(StaleUpdate):
        store.update_result(stale_copy, Status.NEEDS_REVIEW, actor="bola", event="review_rejected")
    assert store.get_result(doc_id).status == Status.APPROVED


# --- corrections --------------------------------------------------------------------------

def test_correction_updates_value_records_old_and_new_and_approves(store):
    doc_id = save(store)
    result = correct(store, doc_id, "ada", {"payment_terms": "Net 45"})

    assert result.status == Status.APPROVED
    assert result.fields["payment_terms"]["value"] == "Net 45"
    assert result.fields["payment_terms"]["confidence"] == 1.0
    review = store.get_reviews(doc_id)[0]
    assert json.loads(review["corrections"]) == {"payment_terms": {"old": None, "new": "Net 45"}}


def test_correction_is_revalidated_and_remaining_problems_are_recorded(store):
    doc_id = save(store)
    result = correct(store, doc_id, "ada", {"total_amount": 999.0})  # now subtotal + tax != total

    assert result.status == Status.APPROVED  # the human has the final say...
    assert any("despite" in r and "999.00" in r for r in result.review_reasons)  # ...but it's on record


def test_correcting_a_missing_required_field_clears_it(store):
    inv = good_invoice(invoice_number={"value": None, "confidence": 0.0})
    doc_id = save(store, inv=inv)
    result = store.get_result(doc_id)
    result.missing_fields = ["invoice_number"]
    store.update_result(result, Status.NEEDS_REVIEW, actor="system", event="test_setup")

    corrected = correct(store, doc_id, "ada", {"invoice_number": "AOS-2026-0417"})
    assert corrected.missing_fields == []


def test_correction_updates_the_duplicate_key(store):
    doc_id = save(store, inv=good_invoice(invoice_number={"value": "AOS-2026-04I7", "confidence": 0.5}))  # OCR misread
    correct(store, doc_id, "ada", {"invoice_number": "AOS-2026-0417"})

    match = check_document(document_keys(DocType.INVOICE, good_invoice()), store)
    assert match is not None and match.duplicate_of == doc_id


def test_bad_corrections_are_refused(store):
    doc_id = save(store)
    with pytest.raises(ReviewError, match="not a correctable field"):
        correct(store, doc_id, "ada", {"bank_account": "123"})
    with pytest.raises(ReviewError, match="Invalid corrected value"):
        correct(store, doc_id, "ada", {"total_amount": "about two hundred thousand"})
    with pytest.raises(ReviewError, match="No corrections"):
        correct(store, doc_id, "ada", {})
    assert store.get_result(doc_id).status == Status.NEEDS_REVIEW  # nothing changed


def test_corrections_are_saved_as_learning_examples(store):
    doc_id = save(store)
    correct(store, doc_id, "ada", {"due_date": "2026-12-10"})

    example = json.loads((store.data_dir / "corrections" / f"{doc_id}.json").read_text(encoding="utf-8"))
    assert example["changes"]["due_date"] == {"old": "2026-12-03", "new": "2026-12-10"}
    assert example["model"] == "test-model"
