"""Re-validate and route saved live-run outputs without calling the API.

Run:  uv run python scripts/validate_live_run.py [data/live_runs/<run>]

Shows, for each sample: the routing decision, the reasons, and what the sample
was designed to trigger ("expected_issues" in its .expected.json).
Uses your .env settings (e.g. DATE_ORDER), exactly like the real pipeline will.
"""

import json
import sys
from pathlib import Path

from docflow.classify import Classification
from docflow.confidence import decide
from docflow.ingest import ingest_file
from docflow.schemas import SCHEMAS
from docflow.validate import failed, validate


def main() -> int:
    runs = sorted(Path("data/live_runs").glob("*/"))
    run = Path(sys.argv[1]) if len(sys.argv) > 1 else runs[-1]
    print(f"run: {run}\n")
    for out in sorted(run.glob("*.json")):
        record = json.loads(out.read_text(encoding="utf-8"))
        classification = Classification.model_validate(record["classification"])
        sample = next(p for p in Path("samples").glob(f"{out.stem}.*") if p.suffix != ".json")
        doc = ingest_file(sample)
        expected = json.loads((Path("samples") / f"{out.stem}.expected.json").read_text(encoding="utf-8"))

        data, issues = None, []
        if "extraction" in record:
            data = SCHEMAS[classification.doc_type].model_validate(record["extraction"])
            issues = validate(classification.doc_type, data, doc)
        decision = decide(classification, data, issues, doc)

        print(f"{out.stem:24} -> {decision.status.upper():13} doc_conf={decision.doc_confidence:.2f}  "
              f"(checks {len(issues)}, flagged {len(failed(issues))}; designed: {expected['expected_issues'] or '-'})")
        for reason in decision.review_reasons:
            print(f"      reason: {reason}")
        if decision.uncertain_fields:
            print(f"      uncertain: {', '.join(f'{n}={decision.field_confidence[n]:.2f}' for n in decision.uncertain_fields)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
