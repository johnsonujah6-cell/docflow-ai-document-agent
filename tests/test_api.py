"""Web API tests: real FastAPI app, scripted fake Gemini, temp database. No network, no quota."""

import json
from pathlib import Path

import pytest
from fakes import api_error, make_client, reply
from fastapi.testclient import TestClient
from test_pipeline import classification, extraction_from_truth

from docflow.api import create_app
from docflow.config import Settings
from docflow.pipeline import Pipeline
from docflow.store import Store

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
INV001 = SAMPLES / "inv_001_usd_clean.pdf"
KEY = "test-key-0123456789abcdef"
AUTH = {"X-API-Key": KEY}


@pytest.fixture
def api(tmp_path):
    """build(script, **settings) -> (TestClient, fake). The fake plays back Gemini answers in order."""
    def build(script=(), **overrides):
        client, fake, _ = make_client(list(script), attempts=1)
        values = {"data_dir": tmp_path / "data", "date_order": "MDY", "docflow_api_key": KEY, **overrides}
        settings = Settings(_env_file=None, **values)
        pipeline = Pipeline(store=Store(settings.data_dir), client=client, settings=settings)
        return TestClient(create_app(pipeline=pipeline, settings=settings), raise_server_exceptions=False), fake
    return build


def upload(client, path=INV001, headers=AUTH, name=None, **form):
    with open(path, "rb") as fh:
        return client.post("/documents", headers=headers, data=form,
                           files={"file": (name or path.name, fh, "application/pdf")})


def clean_invoice_script():
    return [classification(), extraction_from_truth("inv_001_usd_clean")]


def needs_review_script():
    """Same invoice, but the model is unsure of the total -> human review."""
    ext = extraction_from_truth("inv_001_usd_clean")
    data = json.loads(ext.text)
    data["total_amount"]["confidence"] = 0.4
    return [classification(), reply(json.dumps(data))]


# --- auth ----------------------------------------------------------------------------------

def test_health_needs_no_key_and_reveals_nothing(api):
    client, _ = api()
    r = client.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "wrong"}, {"X-API-Key": KEY + "x"}])
def test_missing_or_wrong_key_is_401(api, headers):
    client, fake = api()
    assert client.get("/stats", headers=headers).status_code == 401
    assert upload(client, headers=headers).status_code == 401
    assert fake.calls == []  # rejected before any AI call


def test_server_without_configured_key_refuses_everything(api):
    client, _ = api(docflow_api_key=None)
    r = client.get("/stats", headers=AUTH)
    assert r.status_code == 503 and "DOCFLOW_API_KEY" in r.json()["detail"]


# --- upload --------------------------------------------------------------------------------

def test_upload_clean_invoice_returns_envelope(api):
    client, fake = api(clean_invoice_script())
    r = upload(client)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "auto_approved" and body["doc_type"] == "invoice"
    assert body["fields"]["total_amount"]["value"] == 6804.0
    assert len(fake.calls) == 2


def test_doc_type_hint_skips_classification(api):
    client, fake = api([extraction_from_truth("inv_001_usd_clean")])
    r = upload(client, doc_type="invoice")
    assert r.status_code == 200 and r.json()["status"] == "auto_approved"
    assert len(fake.calls) == 1


def test_unknown_doc_type_is_422(api):
    client, fake = api()
    assert upload(client, doc_type="passport").status_code == 422
    assert fake.calls == []


def test_empty_doc_type_means_let_docflow_decide(api):
    client, fake = api(clean_invoice_script())
    r = upload(client, doc_type="")
    assert r.status_code == 200 and r.json()["status"] == "auto_approved"
    assert len(fake.calls) == 2  # classification ran


def test_missing_file_field_is_422(api):
    client, _ = api()
    assert client.post("/documents", headers=AUTH).status_code == 422


def test_file_over_limit_is_413_before_any_ai_call(api):
    client, fake = api(max_file_mb=0.01)  # 10 KB limit; the sample PDF is ~75 KB
    r = upload(client)
    assert r.status_code == 413 and "limit" in r.json()["detail"]
    assert fake.calls == []


def test_path_in_filename_is_stripped(api):
    client, _ = api(clean_invoice_script())
    r = upload(client, name="../../secret/..\\evil.pdf")
    assert r.json()["filename"] == "evil.pdf"


def test_corrupt_file_is_rejected_with_200(api):
    client, fake = api()
    r = upload(client, path=SAMPLES / "edge" / "locked.pdf")
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert fake.calls == []


def test_gemini_down_gives_503_with_retry_after_and_envelope(api):
    client, _ = api([api_error(503)] * 3, api_retry_after_s=42)  # main + 2 fallbacks, 1 attempt each
    r = upload(client)
    assert r.status_code == 503
    assert r.headers["retry-after"] == "42"
    assert r.json()["status"] == "error" and r.json()["error"].startswith("llm_unavailable")


def test_resend_without_key_is_marked_duplicate(api):
    client, fake = api(clean_invoice_script())
    first = upload(client).json()
    second = upload(client).json()
    assert second["status"] == "duplicate" and second["duplicate_of"] == first["document_id"]
    assert len(fake.calls) == 2


# --- idempotency ---------------------------------------------------------------------------

def test_same_idempotency_key_replays_original_result(api):
    client, fake = api(clean_invoice_script())
    h = {**AUTH, "Idempotency-Key": "msg-123@mail"}
    first = upload(client, headers=h)
    again = upload(client, headers=h)
    assert again.status_code == 200 and again.headers["idempotent-replayed"] == "true"
    assert again.json()["document_id"] == first.json()["document_id"]
    assert again.json()["status"] == "auto_approved"  # the original answer, not "duplicate"
    assert len(fake.calls) == 2
    assert client.get("/stats", headers=AUTH).json()["total"] == 1  # no second record


def test_idempotency_key_reused_for_another_file_is_422(api):
    client, _ = api(clean_invoice_script())
    h = {**AUTH, "Idempotency-Key": "k1"}
    upload(client, headers=h)
    r = upload(client, path=SAMPLES / "inv_005_bad_totals.pdf", headers=h)
    assert r.status_code == 422 and "different file" in r.json()["detail"]


def test_idempotency_key_after_temporary_error_really_retries(api):
    client, fake = api([api_error(503)] * 3 + clean_invoice_script())
    h = {**AUTH, "Idempotency-Key": "k2"}
    assert upload(client, headers=h).status_code == 503
    retry = upload(client, headers=h)
    assert retry.status_code == 200 and retry.json()["status"] == "auto_approved"
    assert "idempotent-replayed" not in retry.headers


def test_malformed_idempotency_key_is_422(api):
    client, fake = api()
    assert upload(client, headers={**AUTH, "Idempotency-Key": "has spaces"}).status_code == 422
    assert fake.calls == []


# --- documents, reviews, stats -------------------------------------------------------------

def test_get_document_with_audit_and_original_file(api):
    client, _ = api(clean_invoice_script())
    doc_id = upload(client).json()["document_id"]
    r = client.get(f"/documents/{doc_id}", headers=AUTH)
    assert r.status_code == 200
    assert r.json()["result"]["document_id"] == doc_id
    assert r.json()["audit"][0]["event"] == "processed"
    f = client.get(f"/documents/{doc_id}/file", headers=AUTH)
    assert f.status_code == 200 and f.content == INV001.read_bytes()


def test_unknown_document_is_404(api):
    client, _ = api()
    assert client.get("/documents/doc_nope", headers=AUTH).status_code == 404
    assert client.get("/documents/doc_nope/file", headers=AUTH).status_code == 404


def test_review_queue_and_approve_then_second_approve_is_409(api):
    client, _ = api(needs_review_script())
    doc = upload(client).json()
    assert doc["status"] == "needs_review"
    queue = client.get("/reviews", headers=AUTH).json()
    assert queue["count"] == 1 and queue["items"][0]["document_id"] == doc["document_id"]

    url = f"/reviews/{doc['document_id']}/approve"
    ok = client.post(url, headers=AUTH, json={"reviewer": "ada@company.com", "note": "checked"})
    assert ok.status_code == 200 and ok.json()["status"] == "approved"
    again = client.post(url, headers=AUTH, json={"reviewer": "bob@company.com"})
    assert again.status_code == 409
    assert client.get("/reviews", headers=AUTH).json()["count"] == 0


def test_correct_with_invalid_value_is_422_then_valid_value_approves(api):
    client, _ = api(needs_review_script())
    doc_id = upload(client).json()["document_id"]
    url = f"/reviews/{doc_id}/correct"
    bad = client.post(url, headers=AUTH, json={"reviewer": "ada", "corrections": {"total_amount": "lots"}})
    assert bad.status_code == 422
    unknown = client.post(url, headers=AUTH, json={"reviewer": "ada", "corrections": {"password": "x"}})
    assert unknown.status_code == 422
    good = client.post(url, headers=AUTH, json={"reviewer": "ada", "corrections": {"total_amount": 6804}})
    assert good.status_code == 200 and good.json()["status"] == "approved"
    reviews = client.get(f"/documents/{doc_id}", headers=AUTH).json()["reviews"]
    assert [r["action"] for r in reviews] == ["correct"]


def test_review_input_validation(api):
    client, _ = api(needs_review_script())
    doc_id = upload(client).json()["document_id"]
    assert client.post(f"/reviews/{doc_id}/reject", headers=AUTH, json={"reviewer": "ada"}).status_code == 422
    assert client.post(f"/reviews/{doc_id}/approve", headers=AUTH, json={"reviewer": ""}).status_code == 422
    assert client.post(f"/reviews/{doc_id}/correct", headers=AUTH,
                       json={"reviewer": "ada", "corrections": {}}).status_code == 422
    assert client.post("/reviews/doc_nope/approve", headers=AUTH, json={"reviewer": "ada"}).status_code == 404
    rej = client.post(f"/reviews/{doc_id}/reject", headers=AUTH, json={"reviewer": "ada", "reason": "not ours"})
    assert rej.status_code == 200 and rej.json()["status"] == "rejected"


def test_queue_paging_limits(api):
    client, _ = api()
    assert client.get("/reviews?limit=0", headers=AUTH).status_code == 422
    assert client.get("/reviews?limit=500", headers=AUTH).status_code == 422


def test_stats(api):
    client, _ = api(clean_invoice_script())
    upload(client)
    upload(client)
    assert client.get("/stats", headers=AUTH).json() == {"total": 2, "by_status": {"auto_approved": 1, "duplicate": 1}}
