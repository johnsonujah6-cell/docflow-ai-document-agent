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
- [ ] Steps 9–14: see `docs/` (coming)
