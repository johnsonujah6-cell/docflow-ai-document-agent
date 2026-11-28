# DocFlow: an AI agent that reads business documents and knows when to ask a human

> Built and tested by Ujah Johnson as part of my [AI automation portfolio](https://github.com/johnsonujah6-cell). Status: ✅ tested end to end through n8n, 8 of 8 cases passed ([test record](docs/test-record.md)).

![How DocFlow works, in plain words](docs/diagram-plain.png)

## The problem

Finance and operations teams retype invoices, receipts, bank statements, contracts and shipping papers into their systems by hand. It's slow, typos slip through, and the same invoice can get paid twice when a supplier sends it again.

Plain "AI reads your documents" tools fix the typing but bring a new risk. When the AI misreads a number, it says so with full confidence, and the wrong figure goes straight into the books. A business needs a system that's fast on clean documents and **careful on doubtful ones**.

## The solution

1. **A person uploads a document** through a simple web form (PDF or photo).
2. **DocFlow recognises what it is:** invoice, receipt, contract, bank statement or shipping document. Anything else is turned away.
3. **The AI pulls out the fields** (supplier, dates, totals, line items) and gives each one a confidence score.
4. **Rule checks verify the AI's work.** Do the line items add up to the total? Is the date real? Does the number actually appear in the document?
5. **Duplicate check:** a document that's already been received is stopped *before* any AI cost, so nothing gets booked twice.
6. **It decides who handles it next.** Clean, high-confidence documents are approved automatically. Anything doubtful goes to a person on a review form, where they can approve, correct or reject it.
7. **Every decision is logged:** who, when, and why.

**A human stays in charge:** contracts, failed checks, suspicious content and low-confidence fields always wait for a person. You can also set a total above which every document needs a human.

## How it works

![Technical architecture](docs/diagram.png)

```mermaid
flowchart LR
  U[Person] --> F1[n8n upload form]
  F1 -->|HTTPS + API key| API[DocFlow API]
  API --> D{Seen before?}
  D -->|yes| DUP[Duplicate: stop]
  D -->|no| AI[Gemini: classify + extract]
  AI --> V[Rule checks + confidence]
  V -->|clean| OK[Auto-approved]
  V -->|doubtful| R[n8n review form: person approves / corrects / rejects]
  OK --> T[(Log table)]
  R --> T
```

- **DocFlow API** (Python): reading, checks, duplicates, review queue, audit log. Code in [`src/docflow/`](src/docflow/).
- **n8n workflows**: the upload and review forms, plus the log table. Files and a 10-minute import guide are in [`workflows/`](workflows/).
- Editable diagrams: [`docs/diagram.excalidraw`](docs/diagram.excalidraw) and [`docs/diagram-plain.excalidraw`](docs/diagram-plain.excalidraw) (open them at excalidraw.com).

## Tech stack

| Part | Tool | Why |
|---|---|---|
| Orchestration and forms | n8n | Business users get simple forms; easy to connect to email, Drive or accounting tools later |
| AI | Google Gemini (structured JSON output) | Reads PDFs and photos directly; strict schemas mean no free-text guessing |
| Backend | Python, FastAPI, Pydantic | Typed data, input validation, a clean web API for n8n |
| Storage | SQLite | One file, zero setup, enough for a small team's volume |
| Quality | pytest (239 tests) plus an evaluation harness | Every rule is tested; accuracy is measured against an answer key, not guessed |

## Key features

- **5 document types:** invoices, receipts, contracts, bank statements, shipping documents (PDF, JPG, PNG, WEBP, TIFF; scanned files and phone photos work).
- **The AI's work is checked, not trusted:** totals, dates, currencies, and whether each value appears in the document's own text.
- **Duplicate protection:** exact resends, the same invoice saved as a new file, and look-alikes with a one-character typo in the invoice number.
- **Prompt-injection defence:** a document with hidden text telling the AI to "approve this" goes to a human, with the reason shown.
- **Honest confidence:** the scores were measured against the answer key, and they track reality (average calibration error of 1.5–4.4%).
- **Safe retries:** if n8n resends a request, you get the first result back instead of a second record. If Google's models are overloaded, DocFlow retries and switches to a backup model.
- **Audit trail:** every upload, decision and correction, with who made it and when. Human corrections are saved as examples for improving the prompts.

## Results (made-up test documents only)

| Test | Result |
|---|---|
| End-to-end through the real n8n forms (27 Nov 2026) | **8 of 8 cases passed:** normal receipt, empty file, wrong API key, live Google outages, prompt injection, duplicate resend, human reject, invalid review ([details](docs/test-record.md)) |
| Accuracy on the answer key: 13 documents, all 5 types (18 Nov 2026) | **All 161 fields correct**, every line-item row correct, every type recognised |
| Wrong data that would have skipped human review | **0** |
| Automated tests | 239 passing |

In the main evaluation run, one contract was wrongly marked as a duplicate. The contract was re-run alone and routed correctly ([full run](docs/evaluation/2026-11-18-full-run.md), [contract re-run](docs/evaluation/2026-11-18-contract-rerun.md)). 13 documents is a small test set, so these numbers show the system works as designed. They don't promise the same accuracy on every business's paperwork.

## Setup

DocFlow runs on any machine that has Python 3.12+ and n8n. Full commands are in the [developer guide](docs/developer-guide.md).

1. Install [uv](https://docs.astral.sh/uv/), then run `uv sync` in this folder.
2. Copy `.env.example` to `.env` and add **your own** Gemini API key plus a long random `DOCFLOW_API_KEY`. Never commit `.env`.
3. Run `uv run pytest` to check that everything passes.
4. Run `uv run docflow serve` to start the API on `http://127.0.0.1:8000` (interactive docs at `/docs`).
5. Install n8n (`npm install -g n8n`, then `n8n start`) and follow [`workflows/README.md`](workflows/README.md) to import the two forms.
6. Test it with `bash scripts/e2e_n8n.sh`, which sends made-up documents through the upload form.

## Credentials and environment variables

| Name | Where it goes | What it's for |
|---|---|---|
| `GEMINI_API_KEY` | DocFlow `.env` | Lets DocFlow talk to Google Gemini |
| `DOCFLOW_API_KEY` | DocFlow `.env` **and** the n8n Header Auth credential `DocFlow API key` (Name `X-API-Key`) | Lets n8n talk to DocFlow. This is *not* the Gemini key |
| `DATE_ORDER` | DocFlow `.env` | `DMY` (Nigeria, UK, EU) or `MDY` (US), so 03/11 is read correctly |
| `AUTO_APPROVE_MAX_TOTAL` | DocFlow `.env` | Documents above this total always need a human |
| Others (thresholds, limits, logging) | DocFlow `.env` | All listed with explanations in [`.env.example`](.env.example) |

## Limitations

- **Built and tested locally:** the API runs on `127.0.0.1` alongside a local n8n. Using it for a business means installing it on a server (or the client's own machine) with HTTPS in front. That setup isn't part of this repo yet.
- **The free Gemini tier is for demos only.** It's rate-limited (one document took 2–4 minutes during outages), and Google may use free-tier inputs to improve its products. Real business documents need a paid Gemini key in the client's own name.
- **One document at a time** by design. There's been no load test with many uploads at once.
- **Small test set:** 13 answer-key documents and 8 end-to-end cases, all made up. A new client's own document layouts should be tested before going live.
- **The "correct" review action** is covered by the Python tests but wasn't run through the n8n form.
- **It doesn't post to accounting software or send emails.** It produces checked, structured data and a log; connecting it to those is the next step.

## Future improvements

- Docker package and a one-command server install with HTTPS.
- Email or Google Drive intake (send the invoice to an address and it's processed).
- Push approved documents into accounting tools (QuickBooks, Xero, Sage) after human approval.
- A review screen that shows the original document next to the extracted fields.
- Use saved human corrections as examples in the prompts, then measure the improvement with the evaluation harness.

## Work with me

Want a system like this for your business's documents? Follow the build and message me:
Instagram [@ujah.johnson_ai](https://instagram.com/ujah.johnson_ai) · X [@Jersey22421769](https://x.com/Jersey22421769) · YouTube [@ujajohnson](https://youtube.com/@ujajohnson) · TikTok [@ujahjohnsonz](https://tiktok.com/@ujahjohnsonz)
