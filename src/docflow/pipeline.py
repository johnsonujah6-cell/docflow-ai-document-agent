"""The whole agent in one call: file in, ProcessingResult out.

    ingest -> exact-duplicate check -> classify -> extract -> validate
           -> duplicate check -> route -> save

Contract: process_*() NEVER raises because of a document or an outside service.
Whatever happens (corrupt file, Gemini down, a bug in our own code), the caller
gets a ProcessingResult with a status and a reason, and it is saved with an
audit entry. That's what lets n8n, an email bot or a web form call this blindly
and branch on `status`, without try/except around every call.

    status          meaning for the caller
    auto_approved   post it to accounting
    needs_review    wait for a human (reasons included)
    duplicate       ignore (duplicate_of says which document it repeats)
    rejected        not processable (bad file / not a business document)
    error           temporary failure: safe to submit the same file again later
"""

import hashlib
import logging
import time
from pathlib import Path

from docflow.classify import Classification, classify
from docflow.config import Settings, get_settings
from docflow.confidence import decide
from docflow.dedupe import check_document, check_exact_file, document_keys
from docflow.extract import UnsupportedDocType, extract
from docflow.ingest import IngestError, ingest_bytes
from docflow.llm import GeminiClient, LLMConfigError, LLMError
from docflow.prompts import PROMPT_VERSION
from docflow.schemas import DocType, ProcessingResult, Status
from docflow.store import Store
from docflow.validate import validate

logger = logging.getLogger(__name__)


class Pipeline:
    def __init__(self, store: Store | None = None, client: GeminiClient | None = None,
                 settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.store = store or Store(self.settings.data_dir)
        self._client = client  # created on first use, so review-only commands need no API key

    @property
    def client(self) -> GeminiClient:
        if self._client is None:
            self._client = GeminiClient(self.settings)
        return self._client

    def process_file(self, path: str | Path, doc_type_hint: DocType | None = None) -> ProcessingResult:
        path = Path(path)
        try:
            data = path.read_bytes()
        except OSError as exc:
            # Nothing to fingerprint or store: report without saving.
            return ProcessingResult(document_id="", filename=path.name, file_sha256="", status=Status.REJECTED,
                                    error=f"not_found: cannot read file ({type(exc).__name__})")
        return self.process_bytes(data, path.name, doc_type_hint)

    def process_bytes(self, data: bytes, filename: str, doc_type_hint: DocType | None = None) -> ProcessingResult:
        started = time.monotonic()
        document_id = self.store.new_document_id()
        sha256 = hashlib.sha256(data).hexdigest()
        base = {"document_id": document_id, "filename": filename, "file_sha256": sha256,
                "prompt_version": PROMPT_VERSION}
        try:
            result, keys = self._run(data, filename, base, doc_type_hint)
        except Exception as exc:  # noqa: BLE001 - deliberate safety net at the system boundary, see module doc
            logger.exception("unexpected pipeline failure doc=%s", document_id)
            result, keys = ProcessingResult(**base, status=Status.ERROR,
                                            error=f"internal_error: {type(exc).__name__}"), None
        result.processing_ms = int((time.monotonic() - started) * 1000)
        self.store.save_result(result, keys)
        logger.info("processed doc=%s status=%s type=%s ms=%d", document_id, result.status,
                    result.doc_type, result.processing_ms)
        return result

    def _run(self, data: bytes, filename: str, base: dict, hint: DocType | None):
        # 1. Ingest: cheap safety checks, no AI.
        try:
            doc = ingest_bytes(data, filename)
        except IngestError as exc:
            return ProcessingResult(**base, status=Status.REJECTED, error=f"{exc.code}: {exc.message}"), None

        # 2. Exact duplicate: same file seen before -> stop here, zero tokens spent.
        duplicate = check_exact_file(doc.sha256, self.store)
        if duplicate:
            earlier = self.store.get_result(duplicate.duplicate_of)
            return ProcessingResult(**base, status=Status.DUPLICATE, duplicate_of=duplicate.duplicate_of,
                                    doc_type=earlier.doc_type if earlier else DocType.UNKNOWN,
                                    review_reasons=[duplicate.message]), None

        self.store.save_original(doc)
        usage = {"input": 0, "output": 0, "llm_calls": 0}

        def track(llm_result) -> None:
            usage["input"] += llm_result.input_tokens
            usage["output"] += llm_result.output_tokens
            usage["llm_calls"] += llm_result.attempts

        classification: Classification | None = None  # kept if a later step fails

        def failure(error: str) -> tuple[ProcessingResult, None]:
            known = {} if classification is None else {"doc_type": classification.doc_type,
                                                       "doc_type_confidence": classification.confidence}
            return ProcessingResult(**base, **known, status=Status.ERROR, usage=usage, error=error), None

        try:
            # 3. Classify (skipped when the caller already knows the type).
            if hint is not None:
                classification = Classification(doc_type=hint, confidence=1.0, reason="Type supplied by the caller.")
                model = None
            else:
                cls_result = classify(doc, self.client)
                track(cls_result)
                classification, model = cls_result.data, cls_result.model

            # 4. Extract (only for types we have a schema for).
            data_obj, issues, keys = None, [], None
            try:
                ext = extract(doc, classification.doc_type, self.client)
                track(ext)
                data_obj, model = ext.data, ext.model
            except UnsupportedDocType:
                pass  # unknown -> rejected, contract etc. -> human review; decide() explains which
        except LLMConfigError as exc:
            return failure(f"llm_config: {exc} Fix the configuration, then resubmit.")
        except LLMError as exc:
            return failure(f"llm_unavailable: {exc} Safe to resubmit later.")

        # 5. Validate, 6. check for re-sent copies, 7. decide.
        if data_obj is not None:
            issues = validate(classification.doc_type, data_obj, doc, settings=self.settings)
            keys = document_keys(classification.doc_type, data_obj)
            duplicate = check_document(keys, self.store)
        decision = decide(classification, data_obj, issues, doc, settings=self.settings, duplicate=duplicate)

        result = ProcessingResult(
            **base,
            doc_type=classification.doc_type,
            doc_type_confidence=classification.confidence,
            status=decision.status,
            doc_confidence=decision.doc_confidence,
            fields=data_obj.model_dump() if data_obj is not None else {},
            field_confidence=decision.field_confidence,
            validation=issues,
            missing_fields=decision.missing_fields,
            uncertain_fields=decision.uncertain_fields,
            duplicate_of=decision.duplicate_of,
            review_reasons=decision.review_reasons,
            model=model,
            usage=usage,
        )
        # A confirmed duplicate must not register its keys: the original already owns them.
        return result, (keys if decision.status != Status.DUPLICATE else None)
