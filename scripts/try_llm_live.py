"""Live check of the LLM client: send a sample document, get a validated Invoice back,
and compare a few fields with the known correct answers.

Run:  uv run python scripts/try_llm_live.py [samples/inv_003_eur_scanned.pdf]

The real extraction prompt is built in step 4; this only proves the client
(retries, fallback, schema validation) works against the real API.
"""

import json
import logging
import sys
from pathlib import Path

from docflow.ingest import ingest_file
from docflow.llm import GeminiClient, LLMError, document_part
from docflow.schemas import Invoice

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def main() -> int:
    path = Path(sys.argv[1] if len(sys.argv) > 1 else "samples/inv_003_eur_scanned.pdf")
    doc = ingest_file(path)
    expected = json.loads(path.with_name(path.stem + ".expected.json").read_text(encoding="utf-8"))["fields"]

    try:
        result = GeminiClient().generate_structured(
            [document_part(doc), "Extract the invoice fields from this document. Use null for anything not present."],
            Invoice,
        )
    except LLMError as exc:
        print(f"FAILED ({type(exc).__name__}): {exc}")
        return 1

    print(f"\nmodel={result.model} attempts={result.attempts} latency={result.latency_ms}ms "
          f"tokens_in={result.input_tokens} tokens_out={result.output_tokens}\n")
    inv = result.data
    for name in ("invoice_number", "invoice_date", "vendor_name", "currency", "subtotal", "tax_amount", "total_amount"):
        got = getattr(inv, name)
        ok = "OK " if got.value == expected[name] else "XX "
        print(f"{ok} {name:15} got={got.value!r:30} expected={expected[name]!r:30} conf={got.confidence}")
    print(f"line items: got {len(inv.line_items)}, expected {len(expected['line_items'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
