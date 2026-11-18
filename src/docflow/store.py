"""Persistence: every document, every human decision, every event, in one SQLite file.

Why SQLite: zero setup (it's a file, data/docflow.db), built into Python, handles
thousands of documents a day for a small business, and the same SQL moves to
PostgreSQL later if a client needs a shared server. Not worth a database server yet.

Three tables:
- documents  one row per processed file: status, key facts (for duplicate lookups
             and the review queue) and the full result as JSON.
- reviews    every human action: who approved/corrected/rejected what, and when.
- audit_log  an append-only diary of events (processed, duplicate, reviewed...).
             Rows are only ever added, never changed: "who changed this invoice and
             when?" must always have an answer.

The Store also implements the duplicate index from step 7 (find_by_sha, ...), so
duplicate checks now survive restarts.

Threads: the web API (step 10) answers requests from several worker threads that share
this one connection. A lock around every public method makes each call finish before the
next one starts, so two requests can never mix their transactions.

Concurrency: two reviewers clicking "approve" at the same moment must not both
win. update_result() only writes if the status is still what the caller saw
(an "optimistic lock"), so the second click fails cleanly instead of silently
overwriting the first.
"""

import json
import functools
import sqlite3
import threading
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from docflow.dedupe import DocumentKeys
from docflow.ingest import IngestedDocument
from docflow.schemas import ProcessingResult, Status

SCHEMA_VERSION = 2

# Documents in these states never count as "already seen" for duplicate checks:
# a rejected or failed document must not block a corrected re-submission.
INACTIVE_STATUSES = (Status.REJECTED.value, Status.DUPLICATE.value, Status.ERROR.value)

_EXTENSIONS = {"application/pdf": ".pdf", "image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}

_DDL = """
CREATE TABLE IF NOT EXISTS documents (
    id              TEXT PRIMARY KEY,
    filename        TEXT NOT NULL,
    sha256          TEXT NOT NULL,
    doc_type        TEXT NOT NULL,
    status          TEXT NOT NULL,
    doc_confidence  REAL,
    business_key    TEXT,
    party           TEXT,
    reference       TEXT,
    total_cents     INTEGER,
    doc_date        TEXT,
    duplicate_of    TEXT,
    result_json     TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_documents_sha ON documents(sha256);
CREATE INDEX IF NOT EXISTS ix_documents_bkey ON documents(business_key);
CREATE INDEX IF NOT EXISTS ix_documents_party_total ON documents(party, total_cents);
CREATE INDEX IF NOT EXISTS ix_documents_status ON documents(status, created_at);

CREATE TABLE IF NOT EXISTS reviews (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id  TEXT NOT NULL REFERENCES documents(id),
    action       TEXT NOT NULL,          -- approve | correct | reject
    reviewer     TEXT NOT NULL,
    corrections  TEXT,                   -- JSON: {"field": {"old": ..., "new": ...}}
    note         TEXT,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id  TEXT,
    event        TEXT NOT NULL,
    actor        TEXT NOT NULL,          -- "system" or a reviewer's name
    details      TEXT,                   -- JSON, never document contents
    created_at   TEXT NOT NULL
);
"""


# v2 (step 10): remembers which request created which document, so a retried API call
# gets the original answer instead of creating a second document.
_DDL_V2 = """
CREATE TABLE IF NOT EXISTS idempotency_keys (
    key          TEXT PRIMARY KEY,
    sha256       TEXT NOT NULL,          -- the file the key was first used with
    document_id  TEXT NOT NULL REFERENCES documents(id),
    created_at   TEXT NOT NULL
);
"""


def _locked(method):
    """Run the method while holding the store's lock (see module doc: Threads)."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self.lock:
            return method(self, *args, **kwargs)
    return wrapper


class StaleUpdate(Exception):
    """The document changed since it was read (e.g. another reviewer acted first)."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _keys_from_row(row: sqlite3.Row) -> DocumentKeys:
    return DocumentKeys(
        business_key=row["business_key"],
        party=row["party"],
        reference=row["reference"],
        total_cents=row["total_cents"],
        doc_date=date.fromisoformat(row["doc_date"]) if row["doc_date"] else None,
    )


class Store:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.files_dir = self.data_dir / "files"
        self.files_dir.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: the web API (step 10) may use the store from worker threads.
        # Default transaction handling: every write below runs inside "with self.conn:", which
        # commits all of it together or rolls all of it back if anything fails.
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(self.data_dir / "docflow.db", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")   # readers don't block the writer
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=5000")  # wait up to 5 s for a lock instead of failing
        self._migrate()

    def _migrate(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version < 1:
            self.conn.executescript(_DDL)
        if version < 2:
            self.conn.executescript(_DDL_V2)
        if version < SCHEMA_VERSION:
            self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        # Future schema changes go here as "if version < 3: ..." blocks.

    @_locked
    def close(self) -> None:
        self.conn.close()

    # --- documents -----------------------------------------------------------

    @staticmethod
    def new_document_id() -> str:
        return f"doc_{uuid.uuid4().hex[:12]}"

    @_locked
    def save_result(self, result: ProcessingResult, keys: DocumentKeys | None = None) -> None:
        """Insert a newly processed document."""
        keys = keys or DocumentKeys(None, None, None, None, None)
        now = _now()
        with self.conn:  # one transaction: the document row and its audit entry, or neither
            self.conn.execute(
                """INSERT INTO documents (id, filename, sha256, doc_type, status, doc_confidence, business_key,
                       party, reference, total_cents, doc_date, duplicate_of, result_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (result.document_id, result.filename, result.file_sha256, str(result.doc_type), str(result.status),
                 result.doc_confidence, keys.business_key, keys.party, keys.reference, keys.total_cents,
                 keys.doc_date.isoformat() if keys.doc_date else None, result.duplicate_of,
                 result.model_dump_json(), now, now),
            )
            self._audit(result.document_id, "processed", "system",
                        {"status": str(result.status), "doc_type": str(result.doc_type)})

    @_locked
    def update_result(
        self, result: ProcessingResult, expected_status: Status, actor: str, event: str,
        keys: DocumentKeys | None = None, details: dict[str, Any] | None = None,
    ) -> None:
        """Overwrite a document's result, but only if its status is still `expected_status`."""
        sets = "status = ?, doc_confidence = ?, result_json = ?, updated_at = ?"
        params: list[Any] = [str(result.status), result.doc_confidence, result.model_dump_json(), _now()]
        if keys is not None:
            sets += ", business_key = ?, party = ?, reference = ?, total_cents = ?, doc_date = ?"
            params += [keys.business_key, keys.party, keys.reference, keys.total_cents,
                       keys.doc_date.isoformat() if keys.doc_date else None]
        with self.conn:
            cur = self.conn.execute(
                f"UPDATE documents SET {sets} WHERE id = ? AND status = ?",
                (*params, result.document_id, str(expected_status)),
            )
            if cur.rowcount != 1:
                raise StaleUpdate(f"Document {result.document_id} is no longer '{expected_status}'.")
            self._audit(result.document_id, event, actor, {"status": str(result.status), **(details or {})})

    @_locked
    def get_result(self, document_id: str) -> ProcessingResult | None:
        row = self.conn.execute("SELECT result_json FROM documents WHERE id = ?", (document_id,)).fetchone()
        return ProcessingResult.model_validate_json(row["result_json"]) if row else None

    @_locked
    def list_by_status(self, status: Status, limit: int = 50, offset: int = 0) -> list[ProcessingResult]:
        rows = self.conn.execute(
            "SELECT result_json FROM documents WHERE status = ? ORDER BY created_at, id LIMIT ? OFFSET ?",
            (str(status), limit, offset),
        ).fetchall()
        return [ProcessingResult.model_validate_json(r["result_json"]) for r in rows]

    @_locked
    def counts_by_status(self) -> dict[str, int]:
        return {r["status"]: r["n"] for r in
                self.conn.execute("SELECT status, COUNT(*) AS n FROM documents GROUP BY status")}

    @_locked
    def save_original(self, doc: IngestedDocument) -> Path:
        """Keep the original file so reviewers can see what the AI saw. Named by fingerprint,
        so the same file is stored once however many times it is sent."""
        path = self.files_dir / f"{doc.sha256}{_EXTENSIONS.get(doc.mime_type, '.bin')}"
        if not path.exists():
            path.write_bytes(doc.data)
        return path

    @_locked
    def original_path(self, document_id: str) -> Path | None:
        """Where the original upload of a document is kept, if we kept it."""
        row = self.conn.execute("SELECT sha256 FROM documents WHERE id = ?", (document_id,)).fetchone()
        if not row or not row["sha256"]:
            return None
        return next(self.files_dir.glob(f"{row['sha256']}.*"), None)

    # --- idempotency keys (web API) ------------------------------------------------

    @_locked
    def get_idempotency_key(self, key: str) -> tuple[str, str] | None:
        """(sha256, document_id) remembered for this key, or None."""
        row = self.conn.execute("SELECT sha256, document_id FROM idempotency_keys WHERE key = ?", (key,)).fetchone()
        return (row["sha256"], row["document_id"]) if row else None

    @_locked
    def save_idempotency_key(self, key: str, sha256: str, document_id: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO idempotency_keys (key, sha256, document_id, created_at) VALUES (?,?,?,?)",
                (key, sha256, document_id, _now()),
            )

    @_locked
    def delete_idempotency_key(self, key: str) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM idempotency_keys WHERE key = ?", (key,))

    # --- reviews and audit ------------------------------------------------------

    @_locked
    def add_review(self, document_id: str, action: str, reviewer: str,
                   corrections: dict | None = None, note: str | None = None) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO reviews (document_id, action, reviewer, corrections, note, created_at) VALUES (?,?,?,?,?,?)",
                (document_id, action, reviewer, json.dumps(corrections, default=str) if corrections else None,
                 note, _now()),
            )

    @_locked
    def get_reviews(self, document_id: str) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM reviews WHERE document_id = ? ORDER BY id", (document_id,))
        return [dict(r) for r in rows]

    def _audit(self, document_id: str | None, event: str, actor: str, details: dict | None = None) -> None:
        self.conn.execute(
            "INSERT INTO audit_log (document_id, event, actor, details, created_at) VALUES (?,?,?,?,?)",
            (document_id, event, actor, json.dumps(details, default=str) if details else None, _now()),
        )

    @_locked
    def get_audit(self, document_id: str) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM audit_log WHERE document_id = ? ORDER BY id", (document_id,))
        return [dict(r) for r in rows]

    # --- duplicate index (same interface as dedupe.MemoryIndex) --------------------

    @_locked
    def find_by_sha(self, sha256: str) -> str | None:
        row = self.conn.execute(
            f"SELECT id FROM documents WHERE sha256 = ? AND status NOT IN ({','.join('?' * len(INACTIVE_STATUSES))}) "
            "ORDER BY created_at LIMIT 1",
            (sha256, *INACTIVE_STATUSES),
        ).fetchone()
        return row["id"] if row else None

    @_locked
    def find_by_business_key(self, key: str) -> str | None:
        row = self.conn.execute(
            f"SELECT id FROM documents WHERE business_key = ? AND status NOT IN ({','.join('?' * len(INACTIVE_STATUSES))}) "
            "ORDER BY created_at LIMIT 1",
            (key, *INACTIVE_STATUSES),
        ).fetchone()
        return row["id"] if row else None

    @_locked
    def find_by_party_and_total(self, party: str, total_cents: int) -> list[tuple[str, DocumentKeys]]:
        rows = self.conn.execute(
            f"SELECT * FROM documents WHERE party = ? AND total_cents = ? "
            f"AND status NOT IN ({','.join('?' * len(INACTIVE_STATUSES))}) ORDER BY created_at",
            (party, total_cents, *INACTIVE_STATUSES),
        ).fetchall()
        return [(r["id"], _keys_from_row(r)) for r in rows]
