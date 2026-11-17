"""Pipeline step 3: pull the fields out of a document whose type we know.

The schema registry (docflow.schemas.SCHEMAS) decides which fields to ask for.
Adding a new document type therefore needs no change here.
"""

import logging

from pydantic import BaseModel

from docflow.ingest import IngestedDocument
from docflow.llm import GeminiClient, LLMResult, document_part
from docflow.prompts import EXTRACT_SYSTEM, EXTRACT_USER
from docflow.schemas import SCHEMAS, DocType

logger = logging.getLogger(__name__)


class UnsupportedDocType(Exception):
    """We recognised the document but have no extraction schema for it (yet)."""


# A reply that fills fewer than this share of the REQUIRED fields is treated as a failed
# extraction and retried once. Real documents can miss one or two required fields
# (that is the validator's job to flag); a reply missing nearly all of them is the model failing.
MIN_REQUIRED_FILLED = 0.5


def required_fill_ratio(data: BaseModel) -> float:
    required = getattr(type(data), "REQUIRED_FIELDS", ())
    if not required:
        return 1.0
    filled = sum(1 for name in required if getattr(data, name).value not in (None, ""))
    return filled / len(required)


def extract(doc: IngestedDocument, doc_type: DocType, client: GeminiClient) -> LLMResult[BaseModel]:
    schema = SCHEMAS.get(doc_type)
    if schema is None:
        raise UnsupportedDocType(f"No extraction schema for document type '{doc_type}'.")

    readable_type = doc_type.value.replace("_", " ")

    def call() -> LLMResult[BaseModel]:
        return client.generate_structured(
            [document_part(doc), EXTRACT_USER],
            schema,
            system_instruction=EXTRACT_SYSTEM.format(doc_type=readable_type),
        )

    result = call()
    ratio = required_fill_ratio(result.data)
    if ratio < MIN_REQUIRED_FILLED:
        logger.warning(
            "near-empty extraction sha=%s type=%s model=%s filled=%.0f%%, retrying once",
            doc.sha256[:12], doc_type, result.model, ratio * 100,
        )
        retry = call()
        # Keep whichever attempt filled more required fields. If both are poor, validation
        # will flag the missing fields and the document goes to human review.
        if required_fill_ratio(retry.data) > ratio:
            retry.attempts += result.attempts
            result = retry
    logger.info("extracted sha=%s type=%s model=%s", doc.sha256[:12], doc_type, result.model)
    return result
