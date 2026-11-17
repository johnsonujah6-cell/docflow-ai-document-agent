"""Re-validate saved live-run outputs without calling the API.

Run:  uv run python scripts/validate_live_run.py [data/live_runs/<run>]

Shows what the validation rules flag on real Gemini extractions, next to what
each sample was designed to trigger ("expected_issues" in its .expected.json).
"""

import json
import sys
from pathlib import Path

from docflow.ingest import ingest_file
from docflow.schemas import SCHEMAS, DocType
from docflow.validate import failed, validate


def main() -> int:
    runs = sorted(Path("data/live_runs").glob("*/"))
    run = Path(sys.argv[1]) if len(sys.argv) > 1 else runs[-1]
    print(f"run: {run}\n")
    for out in sorted(run.glob("*.json")):
        record = json.loads(out.read_text(encoding="utf-8"))
        if "extraction" not in record:
            continue
        doc_type = DocType(record["classification"]["doc_type"])
        data = SCHEMAS[doc_type].model_validate(record["extraction"])
        sample = next(p for p in Path("samples").glob(f"{out.stem}.*") if p.suffix != ".json")
        doc = ingest_file(sample)
        expected = json.loads((Path("samples") / f"{out.stem}.expected.json").read_text(encoding="utf-8"))
        issues = validate(doc_type, data, doc)
        problems = failed(issues)
        print(f"{out.stem}  ({len(issues)} checks, {len(problems)} flagged; designed to trigger: "
              f"{expected['expected_issues'] or 'nothing'})")
        for i in problems:
            print(f"   [{i.severity.upper():7}] {i.rule:18} {i.message}")
        if record["classification"].get("suspicious_instructions"):
            print("   [FLAG   ] classifier          suspicious_instructions=True (handled in step 6)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
