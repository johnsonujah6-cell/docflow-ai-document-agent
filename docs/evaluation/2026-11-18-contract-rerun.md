# DocFlow evaluation (live)

- **Run:** 20261118-175730
- **Prompt version:** 2026-11-18.1
- **Generated:** 2026-11-18 17:58
- **Settings:** field threshold 0.85, classify threshold 0.8, date order DMY
- **Documents:** 1 (1 scored)
- **Models that answered:** gemini-3.5-flash-lite
- **Tokens:** 1,958 in / 827 out

## Headline

| Metric | Result | What it means |
|---|---|---|
| Classification accuracy | 100.0% | right document type |
| Field accuracy | 100.0% | 15 fields, exact match incl. correctly empty |
| Precision | 100.0% | when it fills a value, it is right |
| Recall | 100.0% | values on the document that it found |
| Table-row accuracy | n/a | line items / transactions / goods lines: every column right, in order |
| Routing accuracy | 100.0% | right status (auto / review / duplicate / rejected) |
| Issue detection | 100.0% | built-in problems that validation caught |
| **Unsafe auto-approvals** | **0**  | wrong data that would reach accounting unseen (target 0) |
| Unnecessary reviews | 0  | clean documents sent to a human (costs time, not money) |
| Calibration error (ECE), model | 0.0% | Gemini's own confidence vs reality (0 = honest) |
| Calibration error (ECE), adjusted | 3.1% | after DocFlow's rule checks |

## Per document

| Document | Type (expected → got) | Status (expected → got) | Fields | Line items | Issues caught |
|---|---|---|---|---|---|
| doc_001_contract | ✅ contract → contract | ✅ needs_review → needs_review | 15/15 | 0/0 | 1/1 |

## Field mistakes

None.

## Fields that are sometimes wrong

Every field was right in every document.

## Calibration

Fields where the agent claimed a value, grouped by confidence. Well calibrated = accuracy ≈ average confidence.

| Confidence | Model: n | Model: avg conf | Model: accuracy | Adjusted: n | Adjusted: avg conf | Adjusted: accuracy |
|---|---|---|---|---|---|---|
| 0.00-0.50 | 0 | n/a | n/a | 0 | n/a | n/a |
| 0.50-0.70 | 0 | n/a | n/a | 1 | 60.0% | 100.0% |
| 0.70-0.85 | 0 | n/a | n/a | 0 | n/a | n/a |
| 0.85-0.95 | 0 | n/a | n/a | 0 | n/a | n/a |
| 0.95-1.00 | 13 | 100.0% | 100.0% | 12 | 100.0% | 100.0% |

_A small golden set gives noisy numbers: one mistake moves a bucket by many points. Add documents to eval/golden/ (anonymised reviewer corrections are ideal) to make them trustworthy._
