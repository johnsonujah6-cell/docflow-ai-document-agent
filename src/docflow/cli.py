"""Command-line interface.

    docflow process FILE [FILE ...] [--type invoice] [--json]
    docflow show DOC_ID
    docflow review list
    docflow review approve DOC_ID --by NAME [--note TEXT]
    docflow review reject  DOC_ID --by NAME --reason TEXT
    docflow review correct DOC_ID --by NAME --set field=value [--set ...] [--note TEXT]
    docflow stats
    docflow serve [--host 127.0.0.1] [--port 8000]   start the web API (see api.py)

Exit codes: 0 = done, 1 = something failed (bad input, review not allowed),
2 = wrong command usage. Scripts and schedulers branch on these.
"""

import argparse
import json
import sys
from pathlib import Path

from docflow.config import get_settings
from docflow.logging_setup import configure_logging
from docflow.pipeline import Pipeline
from docflow.review import ReviewError, approve, correct, reject
from docflow.schemas import DocType, ProcessingResult, Status
from docflow.store import StaleUpdate, Store

ICONS = {"auto_approved": "OK  ", "approved": "OK  ", "needs_review": "REVIEW", "duplicate": "DUP ",
         "rejected": "REJECT", "error": "ERROR"}


def _summary(r: ProcessingResult) -> str:
    lines = [f"[{ICONS.get(r.status, r.status)}] {r.filename}  ->  {r.status}  ({r.document_id})"]
    if r.doc_type != "unknown" or r.status not in ("rejected", "error"):
        lines.append(f"    type: {r.doc_type} ({r.doc_type_confidence:.0%})   confidence: "
                     f"{r.doc_confidence if r.doc_confidence is not None else '-'}   model: {r.model or '-'}"
                     f"   {r.processing_ms or 0} ms   tokens: {r.usage.get('input', 0)}+{r.usage.get('output', 0)}")
    key_fields = ("vendor_name", "merchant_name", "provider_name", "client_name", "bank_name", "shipper_name",
                  "invoice_number", "receipt_number", "document_number", "invoice_date", "transaction_date",
                  "effective_date", "statement_period_end", "ship_date", "currency", "total_amount", "fee_amount",
                  "closing_balance", "total_packages")
    shown = [f"{k}={r.fields[k]['value']}" for k in key_fields
             if isinstance(r.fields.get(k), dict) and r.fields[k].get("value") is not None]
    if shown:
        lines.append("    " + "  ".join(shown))
    if r.error:
        lines.append(f"    error: {r.error}")
    for reason in r.review_reasons:
        lines.append(f"    - {reason}")
    return "\n".join(lines)


def _parse_value(text: str) -> str | None:
    """--set values arrive as text; 'null' clears a field. Everything else stays text and the
    schema converts it: "106425.50" becomes a number for an amount field, while an invoice
    number like "2026" stays text."""
    return None if text.lower() == "null" else text


def cmd_process(args, pipeline: Pipeline) -> int:
    hint = DocType(args.type) if args.type else None
    failures = 0
    for file in args.files:
        result = pipeline.process_file(file, doc_type_hint=hint)
        if args.json:
            print(result.model_dump_json(indent=2))
        else:
            print(_summary(result) + "\n")
        failures += result.status in (Status.ERROR, Status.REJECTED)
    return 1 if failures else 0


def cmd_show(args, store: Store) -> int:
    result = store.get_result(args.document_id)
    if result is None:
        print(f"Document {args.document_id} not found.", file=sys.stderr)
        return 1
    print(json.dumps({"result": result.model_dump(mode="json"), "reviews": store.get_reviews(args.document_id),
                      "audit": store.get_audit(args.document_id)}, indent=2, ensure_ascii=False))
    return 0


def cmd_review(args, store: Store) -> int:
    if args.action == "list":
        queue = store.list_by_status(Status.NEEDS_REVIEW, limit=args.limit)
        if not queue:
            print("Review queue is empty.")
        for r in queue:
            print(_summary(r) + "\n")
        return 0
    try:
        if args.action == "approve":
            result = approve(store, args.document_id, args.by, note=args.note)
        elif args.action == "reject":
            result = reject(store, args.document_id, args.by, reason=args.reason)
        else:  # correct
            corrections = {}
            for item in args.set:
                if "=" not in item:
                    raise ReviewError(f"--set needs field=value, got {item!r}")
                name, value = item.split("=", 1)
                corrections[name.strip()] = _parse_value(value.strip())
            result = correct(store, args.document_id, args.by, corrections, note=args.note)
    except (ReviewError, StaleUpdate) as exc:
        print(f"Not done: {exc}", file=sys.stderr)
        return 1
    print(_summary(result))
    return 0


def cmd_stats(args, store: Store) -> int:
    counts = store.counts_by_status()
    total = sum(counts.values())
    print(f"{total} documents")
    for status, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"  {status:14} {n:5}  {n / total:6.1%}" if total else "")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="docflow", description="AI document processing agent")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("process", help="process one or more documents")
    sp.add_argument("files", nargs="+")
    sp.add_argument("--type", choices=[t.value for t in DocType if t != DocType.UNKNOWN],
                    help="skip classification when you already know the type")
    sp.add_argument("--json", action="store_true", help="print the full result envelope as JSON")

    sh = sub.add_parser("show", help="full result, reviews and audit trail of one document")
    sh.add_argument("document_id")

    rv = sub.add_parser("review", help="work the human review queue")
    rsub = rv.add_subparsers(dest="action", required=True)
    rl = rsub.add_parser("list")
    rl.add_argument("--limit", type=int, default=50)
    for name in ("approve", "reject", "correct"):
        r = rsub.add_parser(name)
        r.add_argument("document_id")
        r.add_argument("--by", required=True, help="reviewer name/email (recorded in the audit log)")
        r.add_argument("--note")
        if name == "reject":
            r.add_argument("--reason", required=True)
        if name == "correct":
            r.add_argument("--set", action="append", required=True, metavar="FIELD=VALUE")

    sub.add_parser("stats", help="document counts by status")

    sv = sub.add_parser("serve", help="start the web API")
    # 127.0.0.1 = only this computer can connect. Use 0.0.0.0 only if n8n runs elsewhere
    # (e.g. in Docker) and you understand the API is then reachable from your network.
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)
    return p


def cmd_serve(args, settings) -> int:
    import uvicorn  # imported here so the other commands start fast

    from docflow.api import create_app
    uvicorn.run(create_app(settings=settings), host=args.host, port=args.port, log_config=None)
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to a legacy codepage (no ₦ or €)
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    if args.command == "serve":
        return cmd_serve(args, settings)  # the API opens its own store
    store = Store(settings.data_dir)
    try:
        if args.command == "process":
            return cmd_process(args, Pipeline(store=store, settings=settings))
        if args.command == "show":
            return cmd_show(args, store)
        if args.command == "review":
            return cmd_review(args, store)
        return cmd_stats(args, store)
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
