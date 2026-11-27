"""Turn a raw `n8n export:workflow` file into a clean, shareable workflow JSON.

Usage:
    python scripts/clean_workflow_export.py RAW_EXPORT.json workflows/OUT.json

What it removes (private to one n8n instance, or useless elsewhere):
  - owner / sharing info (contains the account's email), project IDs
  - internal IDs: workflow id, version ids, credential id, data table id, webhook ids
  - pinned test data, static data, timestamps, counters
What it keeps: name, description, nodes, connections, settings.
Credentials are never exported by n8n with their values; we keep only a NAME
so the importer knows which credential to create ("DocFlow API key").
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

KEEP_TOP_LEVEL = ("name", "description", "nodes", "connections", "settings")
CREDENTIAL_NAME = "DocFlow API key"          # what the importer should call their credential
DATA_TABLE_PLACEHOLDER = "SELECT_YOUR_DOCFLOW_DOCUMENTS_TABLE"
# Anything that looks like an email and is not an obvious example address must not leak.
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
ALLOWED_EMAIL_DOMAINS = ("company.com", "example.com", "docflow.test")


def clean(raw: dict) -> dict:
    wf = {key: raw[key] for key in KEEP_TOP_LEVEL if key in raw}
    wf["settings"] = {k: v for k, v in wf.get("settings", {}).items() if k != "availableInMCP"}

    for node in wf["nodes"]:
        node.pop("webhookId", None)          # n8n creates a fresh one on import
        for cred in node.get("credentials", {}).values():
            cred.pop("id", None)
            cred["name"] = CREDENTIAL_NAME
        table = node.get("parameters", {}).get("dataTableId")
        if isinstance(table, dict):          # resource locator pointing at OUR table id
            table["value"] = DATA_TABLE_PLACEHOLDER
            table.pop("cachedResultUrl", None)
    return wf


def check_no_private_data(text: str) -> list[str]:
    problems = []
    for email in set(EMAIL.findall(text)):
        if not email.endswith(ALLOWED_EMAIL_DOMAINS):
            problems.append(f"email address: {email}")
    if re.search(r'"projectId"|"shared"|"ownedBy"', text):
        problems.append("project / owner information")
    return problems


def main() -> None:
    raw_path, out_path = Path(sys.argv[1]), Path(sys.argv[2])
    raw = json.loads(raw_path.read_text(encoding="utf-8"))
    raw = raw[0] if isinstance(raw, list) else raw   # the CLI exports a list
    text = json.dumps(clean(raw), indent=2, ensure_ascii=False) + "\n"
    problems = check_no_private_data(text)
    if problems:
        sys.exit("NOT written, private data left: " + "; ".join(problems))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text, encoding="utf-8")
    print(f"wrote {out_path} ({len(text)} bytes)")


if __name__ == "__main__":
    main()
