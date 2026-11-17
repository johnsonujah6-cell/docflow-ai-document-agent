"""Step 1 of the pipeline: accept a file, check it is safe and usable, and describe it.

What this module guarantees to the rest of the pipeline:
- The file is a real PDF, PNG, JPEG, WEBP or TIFF, judged by its CONTENT
  (magic bytes), not by its file extension, which anyone can fake.
- It is within the size and page limits.
- It is not empty, corrupt, or password-locked.
- It has a SHA-256 fingerprint (used for exact-duplicate detection).
- If it is a digital PDF, we have its text layer (used for grounding checks,
  and to tell digital PDFs from scanned ones).

Anything that fails raises IngestError with a short machine-readable `code`,
so the pipeline can return a clean "rejected" result instead of crashing.
No AI is involved here: cheap checks first, expensive AI calls only on files
that passed.
"""

import hashlib
import io
import logging
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from docflow.config import get_settings

logger = logging.getLogger(__name__)
# pypdf logs its own warnings about damaged files; we report those as IngestError instead.
logging.getLogger("pypdf").setLevel(logging.ERROR)

# Refuse images that would decompress into a huge bitmap ("decompression bomb").
# 100 megapixels is far above any real scan (A4 at 600 dpi is about 35 MP).
Image.MAX_IMAGE_PIXELS = 100_000_000

MIN_IMAGE_SIDE_PX = 300          # smaller than this is unreadable as a document
MIN_TEXT_CHARS_PER_PAGE = 30     # less text than this per page = treat the PDF as scanned


class IngestError(Exception):
    """A file we cannot or should not process. `code` is stable for automations to branch on."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class IngestedDocument:
    filename: str
    mime_type: str                  # what we send to Gemini, e.g. "application/pdf", "image/png"
    data: bytes                     # the bytes we send to Gemini (may be converted, e.g. TIFF -> PNG)
    sha256: str                     # fingerprint of the ORIGINAL uploaded bytes
    size_bytes: int
    page_count: int
    page_texts: list[str] = field(default_factory=list)  # text layer per page ("" for images/scans)

    @property
    def text(self) -> str:
        return "\n\n".join(self.page_texts)

    @property
    def has_text_layer(self) -> bool:
        """True for digital PDFs; False for images and scanned PDFs (those need OCR by the vision model)."""
        if not self.page_texts:
            return False
        chars = sum(len("".join(t.split())) for t in self.page_texts)
        return chars / len(self.page_texts) >= MIN_TEXT_CHARS_PER_PAGE


def detect_mime_type(data: bytes) -> str | None:
    """Identify the file type from its first bytes (its "magic number")."""
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return "image/tiff"
    return None


def ingest_file(path: str | Path) -> IngestedDocument:
    path = Path(path)
    if not path.is_file():
        raise IngestError("not_found", f"File not found: {path.name}")
    return ingest_bytes(path.read_bytes(), path.name)


def ingest_bytes(data: bytes, filename: str) -> IngestedDocument:
    settings = get_settings()

    if not data:
        raise IngestError("empty_file", "The file is empty.")

    max_bytes = int(settings.max_file_mb * 1024 * 1024)
    if len(data) > max_bytes:
        raise IngestError(
            "file_too_large", f"File is {len(data) / 1_048_576:.1f} MB; the limit is {settings.max_file_mb:g} MB."
        )

    mime_type = detect_mime_type(data)
    if mime_type is None:
        raise IngestError("unsupported_type", "Unsupported file type. Send a PDF, PNG, JPEG, WEBP or TIFF.")

    sha256 = hashlib.sha256(data).hexdigest()

    if mime_type == "application/pdf":
        doc = _ingest_pdf(data, filename, sha256, settings.max_pages)
    else:
        doc = _ingest_image(data, filename, sha256, mime_type)

    # Log facts about the file, never its contents or full name (names can contain personal data).
    logger.info(
        "ingested file sha=%s type=%s size=%d pages=%d text_layer=%s",
        sha256[:12], doc.mime_type, doc.size_bytes, doc.page_count, doc.has_text_layer,
    )
    return doc


def _ingest_pdf(data: bytes, filename: str, sha256: str, max_pages: int) -> IngestedDocument:
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            # Many PDFs are "encrypted" only to stop editing and open with an empty password.
            # If that fails, a real password is needed and we cannot read it.
            try:
                if not reader.decrypt(""):
                    raise IngestError("encrypted_pdf", "The PDF is password-protected.")
            except NotImplementedError as exc:  # unsupported encryption algorithm
                raise IngestError("encrypted_pdf", "The PDF uses unsupported encryption.") from exc
        page_count = len(reader.pages)
        if page_count == 0:
            raise IngestError("empty_file", "The PDF has no pages.")
        if page_count > max_pages:
            raise IngestError("too_many_pages", f"The PDF has {page_count} pages; the limit is {max_pages}.")
        page_texts = [_safe_page_text(page) for page in reader.pages]
    except IngestError:
        raise
    except (PdfReadError, ValueError, KeyError, TypeError) as exc:
        # pypdf raises a range of errors on damaged files; all mean the same thing to us.
        raise IngestError("corrupt_file", "The PDF is damaged or not a valid PDF.") from exc

    return IngestedDocument(
        filename=filename, mime_type="application/pdf", data=data, sha256=sha256,
        size_bytes=len(data), page_count=page_count, page_texts=page_texts,
    )


def _safe_page_text(page) -> str:
    """Extract one page's text; a single bad page should not sink the whole document."""
    try:
        return page.extract_text() or ""
    except Exception as exc:  # noqa: BLE001 - pypdf can raise many types on odd pages; text is optional
        logger.warning("could not extract text from a PDF page: %s", type(exc).__name__)
        return ""


def _ingest_image(data: bytes, filename: str, sha256: str, mime_type: str) -> IngestedDocument:
    original_size = len(data)
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.load()  # force a full decode, so truncated/corrupt files fail here
            width, height = img.size
            if min(width, height) < MIN_IMAGE_SIDE_PX:
                raise IngestError(
                    "image_too_small", f"Image is {width}x{height}px; at least {MIN_IMAGE_SIDE_PX}px per side is needed."
                )

            # Phone photos often store rotation as metadata instead of rotating pixels.
            # TIFF is not accepted by Gemini. In both cases we re-encode to PNG.
            needs_rotation = img.getexif().get(0x0112, 1) != 1  # 0x0112 = EXIF "Orientation" tag
            if needs_rotation or mime_type == "image/tiff":
                fixed = ImageOps.exif_transpose(img)
                if fixed.mode not in ("RGB", "L"):
                    fixed = fixed.convert("RGB")
                buf = io.BytesIO()
                fixed.save(buf, format="PNG")
                data, mime_type = buf.getvalue(), "image/png"
    except IngestError:
        raise
    except Image.DecompressionBombError as exc:
        raise IngestError("image_too_large", "Image resolution is too large to process safely.") from exc
    except (UnidentifiedImageError, OSError, SyntaxError) as exc:
        raise IngestError("corrupt_file", "The image is damaged or not a valid image.") from exc

    return IngestedDocument(
        filename=filename, mime_type=mime_type, data=data, sha256=sha256,
        size_bytes=original_size, page_count=1, page_texts=[],
    )
