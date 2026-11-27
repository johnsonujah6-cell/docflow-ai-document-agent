# n8n workflows

Two n8n workflows put DocFlow in front of people as simple web forms. Exported from n8n 2.43.7 on 2026-11-27, after the [end-to-end test](../docs/test-record.md) passed 8/8.

| File | What it does |
|---|---|
| [`docflow-document-intake.json`](docflow-document-intake.json) | **Upload form** → sends the file to the DocFlow API → logs the result in a Data Table → shows the person the outcome (approved, sent to review, duplicate, rejected, or "service unavailable") |
| [`docflow-human-review.json`](docflow-human-review.json) | **Review form** → a reviewer approves, corrects or rejects a document → DocFlow saves the decision → the Data Table row is updated |

```mermaid
flowchart LR
  U[Person uploads a file] --> F1[Upload form]
  F1 --> API[DocFlow API<br/>classify · extract · validate · dedupe]
  API --> T[(Data Table<br/>DocFlow documents)]
  API -->|needs_review| R[Reviewer]
  R --> F2[Review form] --> API
  F2 --> T
```

The files contain **no secrets and no account data**. They were cleaned with [`scripts/clean_workflow_export.py`](../scripts/clean_workflow_export.py), which strips owner and project info and internal IDs, and refuses to write a file if a real email address is left.

## Import and set up (about 10 minutes)

1. **Start the DocFlow API:** `uv run docflow serve` (see the [project README](../README.md)). It listens on `http://127.0.0.1:8000`. If yours runs elsewhere, change the URL in the two HTTP Request nodes.
2. **Create the credential:** in n8n, go to **Credentials → New → Header Auth** and name it `DocFlow API key`.
   **Name** = `X-API-Key`, **Value** = the `DOCFLOW_API_KEY` from DocFlow's `.env`. (That's *not* the Gemini key. Mixing them up is the most common setup mistake.)
3. **Create the Data Table** `DocFlow documents` with these columns:

   | Column | Type | Column | Type |
   |---|---|---|---|
   | documentId | string | reference | string |
   | filename | string | totalAmount | number |
   | submittedBy | string | currency | string |
   | requestedType | string | reviewReasons | string |
   | docType | string | error | string |
   | status | string | processingMs | number |
   | docConfidence | number | reviewedBy | string |
   | party | string | reviewNote | string |
   |  |  | reviewedAt | date |

4. **Import both files:** **Workflows → Import from file**.
5. In each workflow, open every **Data Table** node and pick `DocFlow documents` from the list. The file holds a placeholder (`SELECT_YOUR_DOCFLOW_DOCUMENTS_TABLE`) because table IDs differ on every n8n instance. Then open each **HTTP Request** node and select the `DocFlow API key` credential.
6. **Publish** both workflows. The forms are at `/form/docflow-upload` and `/form/docflow-review`.
7. **Check it:** run `bash scripts/e2e_n8n.sh` from the project folder. It sends made-up documents through the upload form.

## Design notes

- **Timeout 10 minutes** on the API call: on the free Gemini tier one document can take several minutes when Google's models are overloaded.
- **Idempotency key = the n8n execution ID**, so if n8n retries the HTTP call, DocFlow returns the first result instead of creating a second record.
- **Errors are shown, never swallowed:** if the API is unreachable, the run is logged as `api_unreachable` and the person sees "service unavailable". Refusals (bad key, file too large) show DocFlow's own reason.
- **A human decides:** only clean, high-confidence documents are auto-approved. Anything suspicious (prompt injection, failed checks, contracts) waits in the review form.
