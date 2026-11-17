"""Duplicate detection tests: exact files, re-sent copies written differently, and look-alikes."""

import pytest
from test_validate import f, good_invoice

from docflow.dedupe import (
    DuplicateKind,
    MemoryIndex,
    check_document,
    check_exact_file,
    document_keys,
    normalize_party,
    normalize_reference,
)
from docflow.schemas import DocType, Receipt


def keys_for(inv):
    return document_keys(DocType.INVOICE, inv)


def index_with(doc_id, inv, sha="sha-original"):
    index = MemoryIndex()
    index.add(doc_id, sha, keys_for(inv))
    return index


# --- normalisation ----------------------------------------------------------------

@pytest.mark.parametrize("variant", [
    "Acme Office Supplies Ltd", "ACME OFFICE SUPPLIES LTD", "Acme Office Supplies Ltd.",
    "Acme Office Supplies Limited", "acme office supplies", "Acme  Office   Supplies, Ltd",
])
def test_vendor_name_variants_normalise_to_the_same_value(variant):
    assert normalize_party(variant) == "acme office supplies"


def test_only_trailing_legal_words_are_removed():
    assert normalize_party("Co-operative Bank Ltd") == "co operative bank"
    assert normalize_party("Société Générale SA") == "societe generale"
    assert normalize_party("Smith & Sons Ltd") == "smith and sons"


@pytest.mark.parametrize("variant", ["INV-0042", "INV 0042", "inv0042", "INV-42", "INV/00042"])
def test_reference_variants_normalise_to_the_same_value(variant):
    assert normalize_reference(variant) == "INV42"


def test_different_references_stay_different():
    assert normalize_reference("INV-0042") != normalize_reference("INV-0043")
    assert normalize_reference("2026-0417") == "2026417"  # leading zeros dropped per number


# --- level 1: exact file ---------------------------------------------------------------

def test_same_file_is_caught_before_any_ai_call():
    index = MemoryIndex()
    index.add("doc_1", "abc123")

    match = check_exact_file("abc123", index)
    assert match.kind == DuplicateKind.EXACT_FILE and match.duplicate_of == "doc_1"
    assert check_exact_file("different", index) is None


# --- level 2: same document, different file ------------------------------------------------

def test_resent_copy_with_different_formatting_is_the_same_document():
    index = index_with("doc_1", good_invoice())
    resent = good_invoice(
        invoice_number=f("AOS 2026 417"),
        vendor_name=f("ACME OFFICE SUPPLIES LIMITED"),
    )
    match = check_document(keys_for(resent), index)

    assert match.kind == DuplicateKind.SAME_DOCUMENT
    assert match.duplicate_of == "doc_1"


def test_same_number_but_different_total_is_not_the_same_document():
    index = index_with("doc_1", good_invoice())
    other = good_invoice(total_amount=f(99999.0))

    match = check_document(keys_for(other), index)
    assert match is None or match.kind != DuplicateKind.SAME_DOCUMENT


def test_same_number_from_a_different_vendor_is_not_a_duplicate():
    index = index_with("doc_1", good_invoice())
    other_vendor = good_invoice(vendor_name=f("Mainland Print Hub"))

    assert check_document(keys_for(other_vendor), index) is None


# --- level 3: possible duplicate -------------------------------------------------------------

def test_same_vendor_and_total_with_new_number_a_week_later_is_possible_duplicate():
    index = index_with("doc_1", good_invoice())
    resubmitted = good_invoice(invoice_number=f("AOS-2026-0533"), invoice_date=f("2026-11-10"))
    match = check_document(keys_for(resubmitted), index)

    assert match.kind == DuplicateKind.POSSIBLE
    assert "doc_1" in match.message


def test_number_with_swapped_digits_is_possible_duplicate_even_months_apart():
    index = index_with("doc_1", good_invoice())
    typo = good_invoice(invoice_number=f("AOS-2026-0471"), invoice_date=f("2027-02-03"))

    match = check_document(keys_for(typo), index)
    assert match.kind == DuplicateKind.POSSIBLE
    assert "similar document number" in match.message


def test_same_vendor_same_total_months_apart_different_number_is_fine():
    # A monthly retainer: same supplier, same amount, every month. Not a duplicate.
    index = index_with("doc_1", good_invoice())
    next_month = good_invoice(invoice_number=f("AOS-2026-0612"), invoice_date=f("2026-12-28"))

    assert check_document(keys_for(next_month), index) is None


# --- keys --------------------------------------------------------------------------------------

def test_no_key_without_vendor_or_total():
    assert keys_for(good_invoice(vendor_name=f(None))).business_key is None
    assert keys_for(good_invoice(total_amount=f(None))).business_key is None


def test_receipt_without_number_uses_the_date():
    rcp = Receipt.model_validate({
        "merchant_name": f("FreshMart Supermarket"), "transaction_date": f("2026-11-15"),
        "total_amount": f(17415.0), "currency": f("NGN"),
    })
    keys = document_keys(DocType.RECEIPT, rcp)

    assert keys.business_key is not None and keys.reference is None


def test_business_key_does_not_reveal_values():
    key = keys_for(good_invoice()).business_key

    assert len(key) == 64 and "acme" not in key.lower()


@pytest.mark.parametrize(("a", "b", "typo"), [
    ("AOS2026417", "AOS2026471", True),    # neighbouring digits swapped
    ("AOS2026417", "AOS20264177", True),   # one extra character
    ("AOS2026417", "AOS202617", True),     # one character dropped
    ("AOS2026417", "AOS2026418", False),   # next invoice number, not a typo
    ("AOS2026417", "AOS2026612", False),   # different invoice
    ("AOS2026417", "AOS2026417", False),   # identical is handled by the business key
    ("AOS2026417", "AOS2026174", False),   # two swaps = too different
])
def test_typo_detection(a, b, typo):
    from docflow.dedupe import is_likely_typo

    assert is_likely_typo(a, b) is typo


def test_next_invoice_number_with_same_amount_months_later_is_not_flagged():
    index = index_with("doc_1", good_invoice())
    next_one = good_invoice(invoice_number=f("AOS-2026-0418"), invoice_date=f("2027-01-03"))

    assert check_document(keys_for(next_one), index) is None
