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
- [ ] Steps 10–14: API, evaluation, more document types, n8n workflow, final docs
