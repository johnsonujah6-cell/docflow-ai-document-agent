"""Ingestion tests: good files are described correctly, bad files are refused with a clear code."""

import io
from pathlib import Path

import pytest
from PIL import Image

from docflow import ingest
from docflow.config import Settings
from docflow.ingest import IngestError, detect_mime_type, ingest_bytes, ingest_file

SAMPLES = Path(__file__).resolve().parent.parent / "samples"

if not (SAMPLES / "inv_001_usd_clean.pdf").exists():
    pytest.skip("samples missing: run `uv run python scripts/make_samples.py`", allow_module_level=True)


# --- good files -----------------------------------------------------------

def test_digital_pdf_has_text_layer():
    doc = ingest_file(SAMPLES / "inv_001_usd_clean.pdf")

    assert doc.mime_type == "application/pdf"
    assert doc.page_count == 1
    assert doc.has_text_layer
    assert "BL-10482" in doc.text
    assert len(doc.sha256) == 64


def test_naira_symbol_survives_text_extraction():
    doc = ingest_file(SAMPLES / "inv_002_ngn_vat.pdf")

    assert "₦" in doc.text


def test_scanned_pdf_is_detected_as_having_no_text():
    doc = ingest_file(SAMPLES / "inv_003_eur_scanned.pdf")

    assert doc.mime_type == "application/pdf"
    assert not doc.has_text_layer  # -> the vision model must do OCR


def test_sideways_photo_is_rotated_upright_and_reencoded():
    doc = ingest_file(SAMPLES / "inv_004_ngn_photo.jpg")

    assert doc.mime_type == "image/png"  # re-encoded after applying the EXIF rotation
    width, height = Image.open(io.BytesIO(doc.data)).size
    assert height > width  # a portrait A4 page again
    assert not doc.has_text_layer


def test_fingerprint_is_of_original_bytes_and_copies_differ():
    original = ingest_file(SAMPLES / "inv_001_usd_clean.pdf")
    resent = ingest_file(SAMPLES / "inv_008_usd_resent.pdf")
    again = ingest_file(SAMPLES / "inv_001_usd_clean.pdf")

    assert original.sha256 == again.sha256      # same file twice -> exact duplicate
    assert original.sha256 != resent.sha256     # re-sent copy -> different bytes (needs the business-key check, step 7)


def test_tiff_is_converted_to_png():
    buf = io.BytesIO()
    Image.new("RGB", (800, 1100), "white").save(buf, format="TIFF")
    doc = ingest_bytes(buf.getvalue(), "scan.tiff")

    assert doc.mime_type == "image/png"


# --- bad files ------------------------------------------------------------

@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("empty.pdf", "empty_file"),
        ("not_really_a.pdf", "unsupported_type"),
        ("truncated.pdf", "corrupt_file"),
        ("tiny.png", "image_too_small"),
        ("locked.pdf", "encrypted_pdf"),
    ],
)
def test_bad_files_are_rejected_with_a_code(name, code):
    with pytest.raises(IngestError) as exc_info:
        ingest_file(SAMPLES / "edge" / name)
    assert exc_info.value.code == code


def test_missing_file():
    with pytest.raises(IngestError) as exc_info:
        ingest_file(SAMPLES / "does_not_exist.pdf")
    assert exc_info.value.code == "not_found"


def test_extension_is_ignored_content_decides():
    # A real PDF uploaded with a misleading name is still read as a PDF.
    data = (SAMPLES / "inv_001_usd_clean.pdf").read_bytes()
    assert ingest_bytes(data, "photo.jpg").mime_type == "application/pdf"


def test_corrupt_image_bytes():
    png_header_then_junk = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200
    with pytest.raises(IngestError) as exc_info:
        ingest_bytes(png_header_then_junk, "broken.png")
    assert exc_info.value.code == "corrupt_file"


def test_limits_come_from_config(monkeypatch):
    strict = Settings(_env_file=None, max_file_mb=0.01, max_pages=1)
    monkeypatch.setattr(ingest, "get_settings", lambda: strict)

    with pytest.raises(IngestError) as exc_info:
        ingest_file(SAMPLES / "inv_001_usd_clean.pdf")  # ~75 KB > 10 KB limit
    assert exc_info.value.code == "file_too_large"


def test_too_many_pages(monkeypatch):
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=595, height=842)
    buf = io.BytesIO()
    writer.write(buf)
    monkeypatch.setattr(ingest, "get_settings", lambda: Settings(_env_file=None, max_pages=2))

    with pytest.raises(IngestError) as exc_info:
        ingest_bytes(buf.getvalue(), "long.pdf")
    assert exc_info.value.code == "too_many_pages"


def test_magic_bytes_detection():
    assert detect_mime_type(b"%PDF-1.7 ...") == "application/pdf"
    assert detect_mime_type(b"\xff\xd8\xff\xe0....") == "image/jpeg"
    assert detect_mime_type(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert detect_mime_type(b"MZ\x90\x00 windows exe") is None
