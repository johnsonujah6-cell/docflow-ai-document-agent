# DocFlow: AI Document Processing Agent

> Work in progress. This README will grow into the full client-facing version as components are built.

DocFlow takes business documents (invoices, receipts, contracts, bank statements, shipping documents) and turns them into validated, structured JSON. It gives every field a confidence score, catches duplicates, and sends uncertain or invalid results to a human reviewer.

## Setup

```bash
uv sync                     # create .venv and install dependencies
cp .env.example .env        # then paste your Gemini API key into .env
uv run python scripts/smoke_gemini.py   # check the key and model work
uv run pytest               # run the test suite
```

## Usage (command line)

```bash
uv run docflow process samples/inv_001_usd_clean.pdf      # process one or more files
uv run docflow process invoice.pdf --type invoice --json  # skip classification, print the full JSON result
uv run docflow review list                                # documents waiting for a human
uv run docflow review approve <id> --by ada@company.com --note "Checked against PO"
uv run docflow review correct <id> --by ada@company.com --set total_amount=106425 --set invoice_number=INV-42
uv run docflow review reject  <id> --by ada@company.com --reason "Not our supplier"
uv run docflow show <id>                                  # result + reviews + audit trail
uv run docflow stats                                      # counts by status
```

## Usage (web API)

```bash
uv run docflow serve                 # http://127.0.0.1:8000  (interactive docs at /docs)
```

Every route except `/health` needs the header `X-API-Key: <DOCFLOW_API_KEY from .env>`.

| Method + path | What it does |
|---|---|
| `POST /documents` | Upload a file (multipart field `file`, optional `doc_type`). Returns the result envelope. |
| `GET /documents/{id}` | Result + human reviews + audit trail |
| `GET /documents/{id}/file` | The original upload (for reviewers) |
| `GET /reviews?limit=50&offset=0` | Documents waiting for a human |
| `POST /reviews/{id}/approve` | `{"reviewer": "ada@company.com", "note": "..."}` |
| `POST /reviews/{id}/correct` | `{"reviewer": "...", "corrections": {"total_amount": 106425}}` |
| `POST /reviews/{id}/reject` | `{"reviewer": "...", "reason": "Not our supplier"}` |
| `GET /stats` · `GET /health` | Counts by status · liveness check |

```bash
curl -H "X-API-Key: $KEY" -H "Idempotency-Key: email-123" -F "file=@samples/inv_001_usd_clean.pdf" http://127.0.0.1:8000/documents
```

- **HTTP codes:** `200` = processed (business outcome in the body's `status`); `503` + `Retry-After` = temporary failure, safe to retry;
  `401` bad key, `413` file too large, `404` unknown document, `409` review no longer allowed, `422` bad input.
- **Idempotency:** send an `Idempotency-Key` header and a retried request returns the original result (header
  `Idempotent-Replayed: true`) instead of creating a new record. Keys are forgotten after a temporary error so retries really retry.
- One document is processed at a time. On the free Gemini tier a request can take several minutes when models are
  overloaded, so set a generous client timeout (e.g. 10 minutes in n8n's HTTP Request node).

## Evaluation (how accurate is it?)

```bash
uv run python eval/run_eval.py live                    # run the golden set through Gemini, record every answer
uv run python eval/run_eval.py live --resume data/eval_runs/<run>   # continue after rate limits
uv run python eval/run_eval.py replay data/eval_runs/<run>          # re-score recorded answers: 0 API calls
```

The golden set is every sample with a `.expected.json` (the right answers), plus anything added to `eval/golden/`.
Each run uses its own fresh database and writes `report.md` (also copied to `eval/reports/`) with:
field accuracy, precision (are filled values right?), recall (were printed values found?), line-item accuracy,
routing accuracy, issue detection, **unsafe auto-approvals** (wrong data that would skip human review; target 0)
and calibration (does 90% confidence mean right 90% of the time?).

Record once, replay many times: after changing a validation rule or threshold, `replay` shows exactly what the
change did, without new AI calls or AI randomness.

Every processed file ends in one status: `auto_approved`, `needs_review`, `approved` (by a human),
`duplicate`, `rejected` or `error` (temporary, safe to resubmit).

## Status

- [x] Step 0: project setup, config, Gemini smoke test
- [x] Step 1: schemas (common envelope + invoice)
- [x] Step 2: ingestion + sample documents
- [x] Step 3: LLM client (retries, backoff, model fallback, typed errors)
- [x] Step 4: classify + extract (invoice, receipt), versioned prompts, injection defences
- [x] Step 5: validation rules (required, dates, ambiguous dates, currency, line items, totals, grounding)
- [x] Step 6: confidence adjustment + routing (auto_approved / needs_review / rejected), DATE_ORDER setting
- [x] Step 7: duplicate detection (exact file, same document, possible duplicate)
- [x] Step 8: SQLite store, review queue (approve / correct / reject), audit log, correction examples
- [x] Step 9: end-to-end pipeline (never crashes, always saves a result) + `docflow` CLI
- [x] Step 10: FastAPI web API (API-key auth, upload limits, idempotent re-submits, review endpoints)
- [x] Step 11: evaluation harness (golden set, record/replay, accuracy, precision/recall, routing, calibration report)
- [x] Step 12: contract, bank statement and shipping document types (schemas, rules, samples)
- [ ] Steps 13–14: n8n workflow, final docs
