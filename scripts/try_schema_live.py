"""Live demo: send a text invoice + the Invoice JSON Schema to Gemini, get strict JSON back.

Run:  uv run python scripts/try_schema_live.py

This is a throwaway learning script for step 1. The real, robust LLM client
(retries, timeouts, error types) is built in step 3.
"""

import json
import sys

from google import genai
from google.genai import errors, types

from docflow.config import get_settings
from docflow.schemas import Invoice, llm_json_schema

# Synthetic invoice text. Note: no due date and no PO number, on purpose.
SAMPLE_INVOICE = """
ACME OFFICE SUPPLIES LTD
12 Marina Road, Lagos, Nigeria   TIN: 0123456-0001

INVOICE                     Invoice No: AOS-2026-0417
Date: 03/11/2026
Bill to: Brightpath Logistics, 4 Allen Avenue, Ikeja

Description              Qty   Unit price      Amount
A4 paper (box)            10     ₦8,500.00   ₦85,000.00
Printer toner             2     ₦42,000.00   ₦84,000.00

Subtotal                                    ₦169,000.00
VAT 7.5%                                     ₦12,675.00
TOTAL DUE                                   ₦181,675.00
Terms: Net 30
"""


def main() -> int:
    settings = get_settings()
    client = genai.Client(api_key=settings.gemini_api_key.get_secret_value())

    try:
        response = client.models.generate_content(
            model=settings.gemini_model,
            contents=[
                "Extract the invoice fields from the document below. Use null for anything not present.",
                "<document>\n" + SAMPLE_INVOICE + "\n</document>",
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_json_schema=llm_json_schema(Invoice),
                temperature=0,
            ),
        )
    except errors.APIError as exc:
        print(f"FAIL: Gemini API error {exc.code}: {exc.message}")
        return 1

    invoice = Invoice.model_validate_json(response.text)  # the real check: does it fit our schema?
    print(json.dumps(invoice.model_dump(), indent=2, ensure_ascii=False))
    print("\nParsed into Invoice OK. Tokens:", response.usage_metadata.prompt_token_count, "in /",
          response.usage_metadata.candidates_token_count, "out")
    return 0


if __name__ == "__main__":
    sys.exit(main())
