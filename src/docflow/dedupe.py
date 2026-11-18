"""Duplicate detection: never process (or pay) the same document twice.

Three levels, cheapest first:

1. EXACT FILE (before any AI call). Same SHA-256 fingerprint = the very same file
   sent again: a webhook retry, a forwarded email, someone uploading twice.
   Caught in microseconds and costs zero tokens.

2. SAME DOCUMENT (after extraction). A different file but the same business
   document: the vendor re-sends invoice BL-10482 as a new PDF marked "COPY".
   The bytes differ, so the fingerprint misses it. We build a "business key" from
   normalised values: vendor + document number + total.
   Normalising is the hard part, because the same invoice is written many ways:
       "Acme Office Supplies Ltd" / "ACME OFFICE SUPPLIES LIMITED" / "Acme Office Supplies Ltd."
       "INV-0042" / "INV 0042" / "inv0042" / "INV-42"
       181675.0 / 181675.00

3. POSSIBLE DUPLICATE (after extraction). Same vendor and same total, but a
   different number: either a coincidence or a re-submission with a new number
   (a classic error and a classic fraud pattern). We don't block it; we send it to
   a human with the earlier document named.

This module only decides. Remembering past documents is the job of an "index":
MemoryIndex below for tests, the SQLite store (step 8) in production. Both offer
the same three lookups.
"""

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel

from docflow.schemas import DocType

POSSIBLE_DUP_MAX_DAYS = 14      # same vendor + same total within two weeks -> worth a look

# Legal-form words that vendors include or drop at random. Removed before comparing names.
LEGAL_SUFFIXES = {
    "ltd", "limited", "plc", "inc", "incorporated", "llc", "llp", "corp", "corporation", "co", "company",
    "gmbh", "ag", "sa", "sarl", "bv", "nv", "pty", "nig", "enterprises", "ventures",
}


class DuplicateKind(StrEnum):
    EXACT_FILE = "exact_file"
    SAME_DOCUMENT = "same_document"
    POSSIBLE = "possible"


@dataclass
class DuplicateMatch:
    kind: DuplicateKind
    duplicate_of: str  # document_id of the earlier document
    message: str


@dataclass
class DocumentKeys:
    """Everything the index needs to store so future documents can be compared with this one."""

    business_key: str | None
    party: str | None          # normalised vendor/merchant name
    reference: str | None      # normalised document number
    total_cents: int | None
    doc_date: date | None


class DuplicateIndex(Protocol):
    def find_by_sha(self, sha256: str) -> str | None: ...
    def find_by_business_key(self, key: str) -> str | None: ...
    def find_by_party_and_total(self, party: str, total_cents: int) -> list[tuple[str, DocumentKeys]]: ...


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------

def normalize_party(name: str | None) -> str | None:
    if not name:
        return None
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()  # "Société" -> "Societe"
    text = text.casefold().replace("&", " and ")
    words = re.findall(r"[a-z0-9]+", text)
    while words and words[-1] in LEGAL_SUFFIXES:  # only trailing: "Co-operative Bank" keeps its "co"
        words.pop()
    return " ".join(words) or None


def normalize_reference(ref: str | None) -> str | None:
    """'INV-0042', 'inv 0042', 'INV-42' -> 'INV42'. Keeps letters and digits, drops
    separators, and drops leading zeros inside each number."""
    if not ref:
        return None
    parts = re.findall(r"[A-Za-z]+|\d+", ref.upper())
    normalized = "".join(p.lstrip("0") or "0" if p.isdigit() else p for p in parts)
    return normalized or None


def to_cents(amount: float | None) -> int | None:
    return None if amount is None else round(amount * 100)


def _parse_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def document_keys(doc_type: DocType, data: BaseModel) -> DocumentKeys:
    schema = type(data)
    party_field = getattr(schema, "PARTY_FIELD", None)
    if party_field is None:
        return DocumentKeys(None, None, None, None, None)

    party = normalize_party(getattr(data, party_field).value)
    reference = normalize_reference(getattr(data, schema.REFERENCE_FIELD).value)
    doc_date = _parse_date(getattr(data, schema.DATE_FIELD).value)
    # The amount that identifies the document: total for invoices/receipts, closing balance for
    # statements, fee for contracts. Shipping documents have none (AMOUNT_FIELD = None).
    amount_field = getattr(schema, "AMOUNT_FIELD", "total_amount")
    total = to_cents(getattr(data, amount_field).value) if amount_field else None
    amount_ok = total is not None or amount_field is None

    key = None
    if party and amount_ok and (reference or doc_date):
        # With a document number: vendor + number + total. Without one (common on receipts):
        # vendor + date + total. Hashed so the key is short and reveals nothing when logged.
        # Some types also need the date (a bank account's number is the same every month).
        anchor = f"ref:{reference}" if reference else f"date:{doc_date.isoformat()}"
        if reference and getattr(schema, "KEY_INCLUDES_DATE", False):
            anchor += f"|date:{doc_date.isoformat() if doc_date else '-'}"
        raw = f"{doc_type.value}|{party}|{anchor}|{total if total is not None else '-'}"
        key = hashlib.sha256(raw.encode()).hexdigest()
    return DocumentKeys(key, party, reference, total, doc_date)


def is_likely_typo(a: str, b: str) -> bool:
    """True if b looks like a mistyped a: two neighbouring characters swapped
    ("0417" vs "0471") or one character added/dropped ("0417" vs "04177").

    Deliberately NOT a single changed character: "0417" vs "0418" is usually the
    vendor's NEXT invoice, not a typo. A generic similarity score can't tell those
    apart (sequential numbers share a long prefix), and flagging every monthly
    invoice would train reviewers to ignore the warning.
    """
    if a == b:
        return False
    if len(a) == len(b):
        diffs = [i for i in range(len(a)) if a[i] != b[i]]
        return len(diffs) == 2 and diffs[1] == diffs[0] + 1 and a[diffs[0]] == b[diffs[1]] and a[diffs[1]] == b[diffs[0]]
    if abs(len(a) - len(b)) == 1:
        longer, shorter = (a, b) if len(a) > len(b) else (b, a)
        return any(longer[:i] + longer[i + 1:] == shorter for i in range(len(longer)))
    return False


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

def check_exact_file(sha256: str, index: DuplicateIndex) -> DuplicateMatch | None:
    earlier = index.find_by_sha(sha256)
    if earlier:
        return DuplicateMatch(DuplicateKind.EXACT_FILE, earlier, f"This exact file was already processed as {earlier}.")
    return None


def check_document(keys: DocumentKeys, index: DuplicateIndex) -> DuplicateMatch | None:
    if keys.business_key:
        earlier = index.find_by_business_key(keys.business_key)
        if earlier:
            return DuplicateMatch(
                DuplicateKind.SAME_DOCUMENT, earlier,
                f"Same vendor, document number and total as {earlier} (a re-sent copy).",
            )

    if keys.party and keys.total_cents is not None:
        for earlier, other in index.find_by_party_and_total(keys.party, keys.total_cents):
            close_in_time = (
                keys.doc_date and other.doc_date and abs((keys.doc_date - other.doc_date).days) <= POSSIBLE_DUP_MAX_DAYS
            )
            similar_ref = keys.reference and other.reference and is_likely_typo(keys.reference, other.reference)
            if close_in_time or similar_ref:
                why = "a similar document number" if similar_ref else f"dates within {POSSIBLE_DUP_MAX_DAYS} days"
                return DuplicateMatch(
                    DuplicateKind.POSSIBLE, earlier,
                    f"Possible duplicate of {earlier}: same vendor and total, {why}.",
                )
    return None


# ---------------------------------------------------------------------------
# In-memory index (tests and demos; step 8 provides the persistent SQLite one)
# ---------------------------------------------------------------------------

class MemoryIndex:
    def __init__(self) -> None:
        self._by_sha: dict[str, str] = {}
        self._docs: dict[str, DocumentKeys] = {}

    def add(self, document_id: str, sha256: str, keys: DocumentKeys | None = None) -> None:
        self._by_sha.setdefault(sha256, document_id)
        if keys is not None:
            self._docs[document_id] = keys

    def find_by_sha(self, sha256: str) -> str | None:
        return self._by_sha.get(sha256)

    def find_by_business_key(self, key: str) -> str | None:
        return next((d for d, k in self._docs.items() if k.business_key == key), None)

    def find_by_party_and_total(self, party: str, total_cents: int) -> list[tuple[str, DocumentKeys]]:
        return [(d, k) for d, k in self._docs.items() if k.party == party and k.total_cents == total_cents]
