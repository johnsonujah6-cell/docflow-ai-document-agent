"""Schema registry: which extraction schema belongs to which document type.

Adding a new document type later = write its schema file, add one line to SCHEMAS.
"""

import copy
from typing import Any

from pydantic import BaseModel

from docflow.schemas.common import (
    SCHEMA_VERSION,
    DocType,
    ProcessingResult,
    Severity,
    Status,
    ValidationIssue,
)
from docflow.schemas.bank_statement import BankStatement
from docflow.schemas.contract import Contract
from docflow.schemas.invoice import Invoice
from docflow.schemas.receipt import Receipt
from docflow.schemas.shipping import ShippingDocument

SCHEMAS: dict[DocType, type[BaseModel]] = {
    DocType.INVOICE: Invoice,
    DocType.RECEIPT: Receipt,
    DocType.CONTRACT: Contract,
    DocType.BANK_STATEMENT: BankStatement,
    DocType.SHIPPING_DOCUMENT: ShippingDocument,
}


def llm_json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Return a self-contained JSON Schema for `model`, ready to send to the LLM.

    Pydantic puts shared sub-models in a "$defs" section and points at them with
    "$ref". Not every LLM API resolves those references reliably, so we inline
    them: every "$ref" is replaced by a copy of the definition it points to.
    """
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def inline(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                name = node["$ref"].split("/")[-1]
                resolved = inline(copy.deepcopy(defs[name]))
                # Keep a field-level description (e.g. "Payment due date.") over the generic one.
                extra = {k: v for k, v in node.items() if k != "$ref"}
                return {**resolved, **extra}
            out = {k: inline(v) for k, v in node.items()}
            # Every key must appear in the reply. Values may still be null, but the model can no
            # longer silently skip fields (seen live: a near-empty reply that still "validated").
            if isinstance(out.get("properties"), dict):
                out["required"] = list(out["properties"])
                out.pop("default", None)
                for prop in out["properties"].values():
                    if isinstance(prop, dict):
                        prop.pop("default", None)
            return out
        if isinstance(node, list):
            return [inline(item) for item in node]
        return node

    return inline(schema)


__all__ = [
    "SCHEMAS",
    "BankStatement",
    "Contract",
    "ShippingDocument",
    "SCHEMA_VERSION",
    "DocType",
    "Invoice",
    "ProcessingResult",
    "Receipt",
    "Severity",
    "Status",
    "ValidationIssue",
    "llm_json_schema",
]
