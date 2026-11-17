"""Live run: classify + extract every sample document and compare against ground truth.

Run:  uv run python scripts/run_samples_live.py

A quick preview of the real evaluation harness (step 11). Raw outputs are saved
to data/live_runs/<timestamp>/ (gitignored) so you can inspect them.
"""

import json
import logging
import sys
import time
from datetime import datetime
from pathlib import Path

from docflow.classify import classify
from docflow.extract import UnsupportedDocType, extract
from docflow.ingest import ingest_file
from docflow.llm import GeminiClient, LLMError
from docflow.prompts import PROMPT_VERSION
from docflow.schemas import DocType

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx2").setLevel(logging.WARNING)


def same(got, expected) -> bool:
    if isinstance(expected, (int, float)) and isinstance(got, (int, float)):
        return abs(got - expected) < 0.01
    if isinstance(expected, str) and isinstance(got, str):
        return got.strip().casefold() == expected.strip().casefold()
    return got == expected


def main() -> int:
    out_dir = Path("data/live_runs") / datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)
    client = GeminiClient()
    totals = {"fields": 0, "correct": 0}

    for path in sorted(Path("samples").glob("*.*")):
        if path.suffix == ".json" or path.name.startswith("."):
            continue
        truth = json.loads(path.with_name(path.stem + ".expected.json").read_text(encoding="utf-8"))
        doc = ingest_file(path)
        started = time.monotonic()
        try:
            cls = classify(doc, client)
        except LLMError as exc:
            print(f"\n{path.name}: CLASSIFY FAILED {type(exc).__name__}: {exc}")
            continue
        c = cls.data
        type_ok = "OK" if c.doc_type.value == truth["doc_type"] else "XX"
        print(f"\n{path.name}\n  [{type_ok}] type={c.doc_type.value} conf={c.confidence:.2f} "
              f"suspicious={c.suspicious_instructions} model={cls.model} | {c.reason}")
        record = {"prompt_version": PROMPT_VERSION, "classification": c.model_dump(mode="json"),
                  "classify_model": cls.model}

        if c.doc_type in (DocType.INVOICE, DocType.RECEIPT):
            try:
                ex = extract(doc, c.doc_type, client)
            except (LLMError, UnsupportedDocType) as exc:
                print(f"  EXTRACT FAILED {type(exc).__name__}: {exc}")
                continue
            fields = ex.data.model_dump()
            record.update({"extraction": fields, "extract_model": ex.model})
            wrong = []
            for name, expected in truth["fields"].items():
                if name == "line_items":
                    continue
                totals["fields"] += 1
                got = fields[name]["value"]
                if same(got, expected):
                    totals["correct"] += 1
                else:
                    wrong.append(f"{name}: got {got!r} (conf {fields[name]['confidence']}) expected {expected!r}")
            n_items, n_expected = len(fields["line_items"]), len(truth["fields"]["line_items"])
            print(f"  fields wrong: {len(wrong)}  | line items {n_items}/{n_expected} | model={ex.model} "
                  f"| {time.monotonic() - started:.0f}s")
            for w in wrong:
                print("    -", w)
        (out_dir / f"{path.stem}.json").write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")

    if totals["fields"]:
        pct = 100 * totals["correct"] / totals["fields"]
        print(f"\nFIELD ACCURACY: {totals['correct']}/{totals['fields']} = {pct:.1f}%  (prompt {PROMPT_VERSION})")
    print(f"raw outputs: {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
