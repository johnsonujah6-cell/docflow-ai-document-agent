"""Web API: the door n8n (or any other system) uses to send documents and work the review queue.

    GET  /health                          is the service up? (no key needed, reveals nothing)
    POST /documents                       upload a file (multipart field "file"), get the result envelope
    GET  /documents/{id}                  result + human reviews + audit trail
    GET  /documents/{id}/file             the original upload, for a reviewer to look at
    GET  /reviews                         the human review queue (needs_review documents)
    POST /reviews/{id}/approve            {"reviewer": "...", "note": "..."}
    POST /reviews/{id}/reject             {"reviewer": "...", "reason": "..."}
    POST /reviews/{id}/correct            {"reviewer": "...", "corrections": {"total_amount": 106425}, "note": "..."}
    GET  /stats                           document counts by status

Every route except /health needs the header  X-API-Key: <DOCFLOW_API_KEY from .env>.
Interactive docs: http://127.0.0.1:8000/docs while the server runs.

HTTP status codes, chosen so n8n can branch without parsing text:
    200  processed. The business outcome is in the body's "status" field
         (auto_approved / needs_review / duplicate / rejected).
    503  status "error": a temporary failure (Gemini down, rate limit). The body is still the
         full envelope, and the Retry-After header says when to try again. n8n's
         "Retry On Fail" setting retries 5xx answers automatically.
    401  missing or wrong API key.   413  file too large.   404  unknown document.
    409  review not allowed now (already reviewed, someone else acted first).
    422  bad input (unknown doc_type, missing reviewer name, invalid corrected value...).

Idempotency: send an "Idempotency-Key" header (any unique id, e.g. the email's message id)
with an upload. If the same request arrives again (n8n retried after a network blip, a
webhook fired twice), the API returns the ORIGINAL result instead of processing again, with
the header "Idempotent-Replayed: true". The key is forgotten if the first try ended in a
temporary error, so a retry really retries. Without the header a re-sent file is still
caught, but as status "duplicate" (a new record pointing at the first one).

One document is processed at a time (a lock). The free Gemini tier can't run calls in
parallel anyway, and it keeps the duplicate check honest: two copies of one invoice uploaded
at the same instant can't both pass "have we seen this before?".
"""

import hashlib
import logging
import re
import secrets
import threading
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from docflow.config import Settings, get_settings
from docflow.pipeline import Pipeline
from docflow.review import ReviewError, approve, correct, reject
from docflow.schemas import DocType, ProcessingResult, Status
from docflow.store import StaleUpdate, Store

logger = logging.getLogger(__name__)

READ_CHUNK = 1024 * 1024
IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._:@<>+=/-]{1,200}$")
REVIEW_ERROR_CODES = {"not_found": 404, "conflict": 409, "invalid": 422}


# --- request bodies for review actions ---------------------------------------------------

class ApproveBody(BaseModel):
    reviewer: str = Field(min_length=1, max_length=200, description="Name or email, recorded in the audit log")
    note: str | None = Field(default=None, max_length=2000)


class RejectBody(BaseModel):
    reviewer: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=2000)


class CorrectBody(BaseModel):
    reviewer: str = Field(min_length=1, max_length=200)
    corrections: dict[str, Any] = Field(min_length=1, description='e.g. {"total_amount": 106425, "invoice_number": "INV-42"}')
    note: str | None = Field(default=None, max_length=2000)


def _safe_filename(name: str | None) -> str:
    """Keep only the last part of the name: "../../etc/passwd" -> "passwd". Names are for display only."""
    cleaned = Path((name or "").replace("\\", "/")).name.strip()[:200]
    return cleaned or "upload"


def create_app(pipeline: Pipeline | None = None, settings: Settings | None = None) -> FastAPI:
    """Build the app. Tests pass their own pipeline (fake Gemini, temp database)."""
    settings = settings or get_settings()
    pipeline = pipeline or Pipeline(store=Store(settings.data_dir), settings=settings)
    store = pipeline.store
    process_lock = threading.Lock()
    max_bytes = int(settings.max_file_mb * 1024 * 1024)

    app = FastAPI(title="DocFlow", version="0.1.0",
                  description="AI document processing: extract, validate, dedupe and route business documents.")

    if settings.docflow_api_key is None:
        logger.warning("DOCFLOW_API_KEY is not set: every protected request will be refused (503)")

    def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
        expected = settings.docflow_api_key.get_secret_value() if settings.docflow_api_key else ""
        if not expected:
            raise HTTPException(503, "Server has no API key configured (set DOCFLOW_API_KEY).")
        # compare_digest takes the same time whether the first or the last character is wrong,
        # so an attacker can't guess the key one character at a time by measuring response times.
        if not x_api_key or not secrets.compare_digest(x_api_key.encode(), expected.encode()):
            # Never log the key itself; only whether it was there (helps fix client setups).
            logger.warning("auth failed: X-API-Key %s (received length %d, expected %d)",
                           "missing" if not x_api_key else "mismatch", len(x_api_key or ""), len(expected))
            raise HTTPException(401, "Missing or invalid X-API-Key header.")

    auth = [Depends(require_api_key)]

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception):
        # Never send a stack trace to the caller: it can reveal file paths and internals.
        logger.exception("unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500, content={"detail": "Internal server error."})

    def envelope_response(result: ProcessingResult, replayed: bool = False) -> JSONResponse:
        headers = {"Idempotent-Replayed": "true"} if replayed else {}
        code = 200
        if result.status == Status.ERROR:
            code = 503
            headers["Retry-After"] = str(settings.api_retry_after_s)
        return JSONResponse(status_code=code, content=result.model_dump(mode="json"), headers=headers)

    # --- routes ----------------------------------------------------------------------------

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    @app.post("/documents", dependencies=auth)
    def upload_document(  # plain def: FastAPI runs it in a worker thread, so a slow Gemini call doesn't freeze the server
        request: Request,
        file: UploadFile = File(..., description="PDF, PNG, JPEG, WEBP or TIFF"),
        doc_type: str | None = Form(default=None, description=(
            "Skip classification when you already know the type. Empty = let DocFlow decide.")),
        idempotency_key: str | None = Header(default=None),
    ):
        # Cheap size check first: refuse a 2 GB upload before reading it. (+64 KB for the
        # multipart wrapper around the file.) The chunked read below catches liars.
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > max_bytes + 65536:
            raise HTTPException(413, f"File too large; the limit is {settings.max_file_mb:g} MB.")
        # Forms send an empty field for "let DocFlow decide"; anything else must be a real type.
        hint: DocType | None = None
        if doc_type and doc_type.strip():
            try:
                hint = DocType(doc_type.strip())
            except ValueError:
                allowed = ", ".join(t.value for t in DocType if t != DocType.UNKNOWN)
                raise HTTPException(422, f"Unknown doc_type {doc_type!r}. Use one of: {allowed}, or leave it empty.")
        if idempotency_key is not None and not IDEMPOTENCY_KEY.match(idempotency_key):
            raise HTTPException(422, "Idempotency-Key must be 1-200 characters: letters, digits, . _ : @ < > + = / -")

        data = bytearray()
        while chunk := file.file.read(READ_CHUNK):
            data += chunk
            if len(data) > max_bytes:
                raise HTTPException(413, f"File too large; the limit is {settings.max_file_mb:g} MB.")
        data = bytes(data)
        filename = _safe_filename(file.filename)

        with process_lock:
            if idempotency_key:
                seen = store.get_idempotency_key(idempotency_key)
                if seen is not None:
                    seen_sha, seen_doc = seen
                    if seen_sha != hashlib.sha256(data).hexdigest():
                        raise HTTPException(422, "This Idempotency-Key was already used with a different file.")
                    earlier = store.get_result(seen_doc)
                    if earlier is not None and earlier.status != Status.ERROR:
                        logger.info("idempotent replay doc=%s", seen_doc)
                        return envelope_response(earlier, replayed=True)
                    store.delete_idempotency_key(idempotency_key)  # last try failed temporarily: really retry

            result = pipeline.process_bytes(data, filename, doc_type_hint=hint)

            # Remember the answer for retries, except temporary errors (those must be retried for real)
            # and results that were never saved (no document id).
            if idempotency_key and result.document_id and result.status != Status.ERROR:
                store.save_idempotency_key(idempotency_key, result.file_sha256, result.document_id)
        return envelope_response(result)

    @app.get("/documents/{document_id}", dependencies=auth)
    def get_document(document_id: str) -> dict:
        result = store.get_result(document_id)
        if result is None:
            raise HTTPException(404, f"Document {document_id} not found.")
        return {"result": result.model_dump(mode="json"), "reviews": store.get_reviews(document_id),
                "audit": store.get_audit(document_id)}

    @app.get("/documents/{document_id}/file", dependencies=auth)
    def get_original(document_id: str) -> FileResponse:
        path = store.original_path(document_id)
        if path is None:
            raise HTTPException(404, "No stored file for this document (rejected before it was kept, or unknown id).")
        return FileResponse(path)

    @app.get("/reviews", dependencies=auth)
    def review_queue(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)) -> dict:
        items = store.list_by_status(Status.NEEDS_REVIEW, limit=limit, offset=offset)
        return {"count": len(items), "limit": limit, "offset": offset,
                "items": [r.model_dump(mode="json") for r in items]}

    def run_review(action) -> dict:
        try:
            return action().model_dump(mode="json")
        except ReviewError as exc:
            raise HTTPException(REVIEW_ERROR_CODES.get(exc.kind, 422), str(exc)) from exc
        except StaleUpdate as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/reviews/{document_id}/approve", dependencies=auth)
    def review_approve(document_id: str, body: ApproveBody) -> dict:
        return run_review(lambda: approve(store, document_id, body.reviewer, note=body.note))

    @app.post("/reviews/{document_id}/reject", dependencies=auth)
    def review_reject(document_id: str, body: RejectBody) -> dict:
        return run_review(lambda: reject(store, document_id, body.reviewer, reason=body.reason))

    @app.post("/reviews/{document_id}/correct", dependencies=auth)
    def review_correct(document_id: str, body: CorrectBody) -> dict:
        return run_review(lambda: correct(store, document_id, body.reviewer, body.corrections, note=body.note))

    @app.get("/stats", dependencies=auth)
    def stats() -> dict:
        counts = store.counts_by_status()
        return {"total": sum(counts.values()), "by_status": counts}

    return app
