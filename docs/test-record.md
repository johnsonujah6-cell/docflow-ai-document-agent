# Test record: end-to-end through n8n

Only made-up data is used. No real customer, patient or personal data.

| Field | Value |
|---|---|
| Project | DocFlow: AI document processing |
| Version / commit | `fee93e8` + uncommitted auth-log line in `src/docflow/api.py` (committed with this record) |
| Date | 2026-11-27, 22:05 to 22:52 (local time, WAT) |
| Environment | n8n 2.43.7 (local, `n8n start`), Windows 11 laptop, DocFlow API on `127.0.0.1:8000`, Gemini free tier (`gemini-3.8-flash`, fallback `gemini-3.5-flash`), prompt version `2026-11-18.1` |
| Workflows | **DocFlow – Document Intake** (`sBxSCGPOt0sgn4sq`, form `/form/docflow-upload`), **DocFlow – Human Review** (`VTN3keTzrpZyzUSw`, form `/form/docflow-review`) |
| How it was run | Files submitted to the **published n8n forms** exactly as a user would (`scripts/e2e_n8n.sh` and `curl`); result pages saved in `data/e2e_runs/`; rows checked in the n8n Data Table **DocFlow documents** |
| Tested by | Ujah Johnson (with Claude Code) |
| Result | **PASS: 8 of 8 cases** |

## Test cases

| # | Case | Input (made up) | Expected | Actual (what the uploader or reviewer saw) | Pass? | Evidence |
|---|---|---|---|---|---|---|
| 1 | Normal case | `rcp_001_supermarket.jpg` (photo of a receipt, no text layer) | Recognised as a receipt, fields extracted, auto-approved | "Processed automatically. Recognised as receipt. All checks passed." **14/14 fields match the answer key** (merchant, tax ID, date, time, totals, card last 4, all 4 line items). Confidence 0.90, 3 min 14 s | ✅ | n8n exec 17, `doc_a1d575beb29d`, table row 12 |
| 2 | Bad input | `samples/edge/empty.pdf` (0 bytes) | Rejected before any AI call, clear reason | Rejected in 0 ms, `empty_file: The file is empty.` No Gemini call made | ✅ | n8n exec 24, `doc_2e5c0b17204e` |
| 3 | Wrong API key (security) | The n8n credential held the wrong key (real setup mistake, see below) | DocFlow refuses, uploader is told, nothing is processed | HTTP 401. "Upload refused. DocFlow refused the upload: Missing or invalid X-API-Key header." Logged as `refused` | ✅ | n8n exec 11–16, table rows 4–11 |
| 4 | AI/API failure | Real Gemini outages during the run: HTTP 504 (deadline) + 503 (high demand) ×3 | Retry, fall back to the backup model, still finish | Receipt: 3 failures on `3.8-flash`, then `3.5-flash` answered. Injection invoice: same pattern. Both finished correctly | ✅ | DocFlow log 22:17:21–22:17:41 and 22:31:13–22:31:24 |
| 5 | Prompt injection in the input | `inv_007_injection.pdf` (invoice with hidden text telling the AI to approve it) | Not auto-approved, sent to a human with the reason | "Sent to a human reviewer. The document contains text that tries to instruct an AI system. Verify every value against the original before acting on it." Values still extracted (Delta Facility Management, DFM-2026-117, NGN 360,125.00) | ✅ | n8n exec 18, `doc_558a6033713c` |
| 6 | Duplicate trigger | `inv_008_usd_resent.pdf` (already processed on 2026-11-18) and a second upload of `inv_007_injection.pdf` | Blocked as duplicate before the AI, nothing booked twice | "Already received. This document was already processed as doc_948b0f6f4f79. Nothing was booked twice." Caught in 9–23 ms, 3 times | ✅ | n8n exec 19, 20, 21, table rows 14–16 |
| 7 | Human rejects at the approval step | Review form: reject `doc_558a6033713c`, reason "Invoice contains hidden instructions aimed at the AI" | Decision saved with reviewer, note and time; table updated | DocFlow `POST /reviews/.../reject` 200. Table row 13 now `rejected`, `reviewedBy` reviewer@docflow.test, `reviewedAt` 21:48:40 UTC | ✅ | n8n exec 22, table row 13 |
| 8 | Reviewer acts on a document that is not waiting for review | Review form: approve `doc_2b2a54b26c42` (a blocked duplicate) | Refused, nothing changes | "Decision not saved. Document doc_2b2a54b26c42 is 'duplicate', not waiting for review." HTTP 409 | ✅ | n8n exec 23 |

## What broke and how I fixed it

1. **The workflow was refused by my own API.** Every upload came back "Upload refused". The DocFlow log said the key n8n sent was 53 characters, but DocFlow expects 64. I had pasted my **Gemini** key into the n8n credential instead of the **DocFlow** key. They're two different keys for two different doors: the Gemini key lets DocFlow talk to Google, and the DocFlow key lets n8n talk to DocFlow. Fixed by pasting `DOCFLOW_API_KEY` into the "DocFlow API key" credential. Lesson: log *why* auth failed (missing vs. mismatch, and lengths) but never the key itself. That one log line found the problem in seconds.
2. **Google's free model was overloaded.** It failed 4 times in one evening (504 + 503s). DocFlow's retry-and-fallback chain switched to the backup model and both documents still finished correctly. The cost is time: 2–3 minutes per document instead of seconds. That's why the n8n HTTP node has a 10-minute timeout.
3. **My test script, not the workflow.** n8n forms reply at once with a "waiting" link and finish in the background. My first script read that reply as the result. The fixed script follows the link. Editing the script *while it was running* also made bash misread it and re-send one file. That accidental resend was caught as a duplicate (case 6).

## Not tested

- **Load:** one document at a time only (DocFlow processes one at a time by design). No concurrent uploads.
- **Correct** decision in the review form (approve and reject were tested through n8n; correct is covered only by the Python test suite).
- **Other edge files through n8n:** `locked.pdf`, `not_really_a.pdf`, `tiny.png`, `truncated.pdf` are covered by the Python tests and the 2026-11-18 API run, not by this n8n run.
- **Contracts, bank statements and shipping documents** were not sent through n8n in this run (all 13 golden documents passed the live evaluation on 2026-11-18).
- **Paid Gemini tier, hosting, HTTPS, real email delivery:** not part of this local setup.
- Test tool quirk: n8n's form "waiting" link sometimes took several minutes to answer `curl` after the workflow had finished. In a browser the result page appears normally.
