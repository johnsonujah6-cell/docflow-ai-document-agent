"""Scoring: how good is the agent, measured against documents whose right answers we know.

The "golden set" is every document that has a <name>.expected.json next to it (samples/
and eval/golden/). Each one says what a perfect run returns: the type, every field value,
the problems validation must catch, and whether it repeats an earlier document.

What we measure, and why a client cares:

  field accuracy      share of fields exactly right (including "correctly left empty")
  precision           when the agent fills in a value, how often is it right?
                      Low precision = it invents or misreads values (dangerous: wrong data looks real)
  recall              of the values printed on the document, how many did it find?
                      Low recall = it misses data (annoying: a human must type it in)
  routing             did each document land in the right status (auto / review / duplicate / rejected)?
  unsafe auto-approvals  documents auto-approved although something was wrong. THE number a
                      finance team cares about: these go straight into accounting unseen. Target: 0.
  issue detection     did validation catch the problems each sample was built to contain?
  calibration         does "90% confident" really mean right 90% of the time? Checked by grouping
                      fields by confidence and comparing with how often they were actually right.
                      ECE (expected calibration error) sums up the gaps in one number: 0 = perfectly honest.
"""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from docflow.schemas import SCHEMAS, DocType, ProcessingResult, Status

SUPPORTED_SUFFIXES = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff"}
CONF_BINS = [(0.0, 0.5), (0.5, 0.7), (0.7, 0.85), (0.85, 0.95), (0.95, 1.0001)]
INJECTION_REASON = "tries to instruct an ai"

# Outcome of comparing one field with the truth
CORRECT, CORRECT_EMPTY, WRONG, MISSED, HALLUCINATED = "correct", "correct_empty", "wrong", "missed", "hallucinated"


@dataclass
class GoldenDoc:
    name: str        # file stem, e.g. inv_001_usd_clean
    path: Path       # the document itself
    truth: dict      # parsed .expected.json


def load_golden(*folders: Path) -> list[GoldenDoc]:
    """Every document with a matching .expected.json, sorted by name (that is the processing
    order, so an original is always processed before the copy that repeats it)."""
    docs = []
    for folder in folders:
        if not folder.is_dir():
            continue
        for expected in folder.glob("*.expected.json"):
            name = expected.name.removesuffix(".expected.json")
            files = [p for p in folder.glob(f"{name}.*") if p.suffix.lower() in SUPPORTED_SUFFIXES]
            if files:
                docs.append(GoldenDoc(name, files[0], json.loads(expected.read_text(encoding="utf-8"))))
    return sorted(docs, key=lambda d: d.name)


# --- comparing values ------------------------------------------------------------------------

def _norm_text(value: str) -> str:
    """Ignore differences a human wouldn't call an error: case, commas vs line breaks, extra spaces."""
    text = re.sub(r"[,\n;]+", " ", value.casefold())
    return re.sub(r"\s+", " ", text).strip(" .")


def same_value(got: Any, expected: Any) -> bool:
    if got in (None, "") or expected in (None, ""):
        return got in (None, "") and expected in (None, "")
    if isinstance(expected, (int, float)) and isinstance(got, (int, float)):
        return abs(got - expected) < 0.005  # money: right to the cent
    if isinstance(expected, str) and isinstance(got, str):
        return _norm_text(got) == _norm_text(expected)
    return _norm_text(str(got)) == _norm_text(str(expected))  # e.g. card_last4 4821 vs "4821"


def field_outcome(got: Any, expected: Any) -> str:
    got_empty, exp_empty = got in (None, ""), expected in (None, "")
    if exp_empty and got_empty:
        return CORRECT_EMPTY
    if exp_empty:
        return HALLUCINATED   # the document doesn't have it, but the agent produced a value
    if got_empty:
        return MISSED
    return CORRECT if same_value(got, expected) else WRONG


def expected_status(truth: dict) -> str:
    """The routing a perfect agent would choose. An explicit "expected_status" in the
    .expected.json wins; otherwise it follows from what the sample was built to test."""
    if truth.get("expected_status"):
        return truth["expected_status"]
    if truth.get("expected_duplicate_of"):
        return Status.DUPLICATE.value
    doc_type = DocType(truth["doc_type"])
    if doc_type == DocType.UNKNOWN:
        return Status.REJECTED.value
    if doc_type not in SCHEMAS or getattr(SCHEMAS[doc_type], "ALWAYS_REVIEW", None) or truth.get("expected_issues"):
        return Status.NEEDS_REVIEW.value
    return Status.AUTO_APPROVED.value


def issue_caught(code: str, result: ProcessingResult) -> bool:
    """Did the result flag the problem `code` from an .expected.json ("totals_mismatch",
    "missing_required:invoice_number", "prompt_injection_text")?"""
    failed = [i for i in result.validation if not i.passed]
    if code == "totals_mismatch":
        return any(i.rule == "totals_match" for i in failed)
    if code.startswith("missing_required:"):
        name = code.split(":", 1)[1]
        return name in result.missing_fields or any(i.rule == "required_field" and i.field == name for i in failed)
    if code == "prompt_injection_text":
        return any(INJECTION_REASON in r.casefold() for r in result.review_reasons)
    return any(i.rule == code for i in failed)  # any other code is a rule name


# --- scoring one document ---------------------------------------------------------------------

@dataclass
class FieldScore:
    name: str
    outcome: str
    expected: Any
    got: Any
    model_confidence: float | None     # what Gemini said
    adjusted_confidence: float | None  # after our rule checks (step 6)


@dataclass
class DocScore:
    name: str
    expected_type: str
    got_type: str
    expected_status: str
    got_status: str
    error: str | None = None
    fields: list[FieldScore] = field(default_factory=list)
    line_items_expected: int = 0
    line_items_got: int = 0
    line_items_correct: int = 0
    issues_expected: list[str] = field(default_factory=list)
    issues_caught: list[str] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    model: str | None = None

    @property
    def scored(self) -> bool:
        """False when processing failed temporarily: nothing to judge, the run must be repeated."""
        return self.got_status != Status.ERROR.value

    @property
    def fields_ok(self) -> bool:
        return all(f.outcome in (CORRECT, CORRECT_EMPTY) for f in self.fields) and \
            self.line_items_correct == self.line_items_expected == self.line_items_got

    @property
    def unsafe_auto_approval(self) -> bool:
        """Auto-approved, but a human should have looked (wrong routing or wrong data)."""
        return self.got_status == Status.AUTO_APPROVED.value and (
            self.expected_status != Status.AUTO_APPROVED.value or not self.fields_ok)


def _line_item_matches(got: dict, expected: dict) -> bool:
    """A table row is right when every column the truth lists is right (invoice lines,
    statement transactions, shipping items alike)."""
    return all(same_value(got.get(k), v) for k, v in expected.items() if k != "confidence")


def score_document(golden: GoldenDoc, result: ProcessingResult) -> DocScore:
    truth = golden.truth
    score = DocScore(
        name=golden.name, expected_type=truth["doc_type"], got_type=str(result.doc_type),
        expected_status=expected_status(truth), got_status=str(result.status), error=result.error,
        issues_expected=list(truth.get("expected_issues", [])), usage=result.usage, model=result.model,
    )
    score.issues_caught = [c for c in score.issues_expected if issue_caught(c, result)]

    # Field accuracy only means something when there is an extraction to compare with.
    # (An exact duplicate is stopped before extraction; that's correct and judged by routing.)
    if not truth.get("fields") or not result.fields:
        return score
    table = None  # the document's table: line_items, transactions or items
    for name, expected in truth["fields"].items():
        if isinstance(expected, list):
            table = name
            continue
        got_field = result.fields.get(name) or {}
        score.fields.append(FieldScore(
            name=name, outcome=field_outcome(got_field.get("value"), expected), expected=expected,
            got=got_field.get("value"), model_confidence=got_field.get("confidence"),
            adjusted_confidence=result.field_confidence.get(name),
        ))
    expected_items = truth["fields"].get(table) or [] if table else []
    got_items = result.fields.get(table) or [] if table else []
    score.line_items_expected, score.line_items_got = len(expected_items), len(got_items)
    # Items are compared in order: the n-th printed line must be the n-th extracted line.
    score.line_items_correct = sum(1 for g, e in zip(got_items, expected_items) if _line_item_matches(g, e))
    return score


# --- aggregate metrics -------------------------------------------------------------------------

def _ratio(num: int, den: int) -> float | None:
    return num / den if den else None


def calibration(fields: list[FieldScore], which: str) -> tuple[list[dict], float | None]:
    """Group fields that claimed a value by confidence; compare confidence with actual accuracy.
    `which` is "model_confidence" or "adjusted_confidence"."""
    claimed = [f for f in fields if f.outcome in (CORRECT, WRONG, HALLUCINATED) and getattr(f, which) is not None]
    rows, ece = [], 0.0
    for low, high in CONF_BINS:
        group = [f for f in claimed if low <= getattr(f, which) < high]
        if not group:
            rows.append({"bin": f"{low:.2f}-{min(high, 1):.2f}", "n": 0, "avg_conf": None, "accuracy": None})
            continue
        avg = sum(getattr(f, which) for f in group) / len(group)
        acc = sum(f.outcome == CORRECT for f in group) / len(group)
        ece += len(group) / len(claimed) * abs(acc - avg)
        rows.append({"bin": f"{low:.2f}-{min(high, 1):.2f}", "n": len(group), "avg_conf": avg, "accuracy": acc})
    return rows, (ece if claimed else None)


def summarize(scores: list[DocScore]) -> dict[str, Any]:
    scored = [s for s in scores if s.scored]
    fields = [f for s in scored for f in s.fields]
    count = lambda *outcomes: sum(f.outcome in outcomes for f in fields)  # noqa: E731
    filled_by_agent = count(CORRECT, WRONG, HALLUCINATED)
    present_on_doc = count(CORRECT, WRONG, MISSED)
    per_field: dict[str, dict[str, int]] = {}
    for f in fields:
        per_field.setdefault(f.name, {"n": 0, "ok": 0})
        per_field[f.name]["n"] += 1
        per_field[f.name]["ok"] += f.outcome in (CORRECT, CORRECT_EMPTY)
    cal_model, ece_model = calibration(fields, "model_confidence")
    cal_adjusted, ece_adjusted = calibration(fields, "adjusted_confidence")
    issues_expected = sum(len(s.issues_expected) for s in scored)
    return {
        "documents": len(scores),
        "scored": len(scored),
        "errors": [s.name for s in scores if not s.scored],
        "classification_accuracy": _ratio(sum(s.got_type == s.expected_type for s in scored), len(scored)),
        "routing_accuracy": _ratio(sum(s.got_status == s.expected_status for s in scored), len(scored)),
        "unsafe_auto_approvals": [s.name for s in scored if s.unsafe_auto_approval],
        "unnecessary_reviews": [s.name for s in scored if s.expected_status == Status.AUTO_APPROVED.value
                                and s.got_status == Status.NEEDS_REVIEW.value],
        "fields_total": len(fields),
        "field_accuracy": _ratio(count(CORRECT, CORRECT_EMPTY), len(fields)),
        "precision": _ratio(count(CORRECT), filled_by_agent),
        "recall": _ratio(count(CORRECT), present_on_doc),
        "outcomes": {o: count(o) for o in (CORRECT, CORRECT_EMPTY, WRONG, MISSED, HALLUCINATED)},
        "line_item_accuracy": _ratio(sum(s.line_items_correct for s in scored),
                                     sum(max(s.line_items_expected, s.line_items_got) for s in scored)),
        "issue_detection": _ratio(sum(len(s.issues_caught) for s in scored), issues_expected),
        "per_field": per_field,
        "calibration_model": cal_model, "ece_model": ece_model,
        "calibration_adjusted": cal_adjusted, "ece_adjusted": ece_adjusted,
        "tokens_in": sum(s.usage.get("input", 0) for s in scores),
        "tokens_out": sum(s.usage.get("output", 0) for s in scores),
        "models": sorted({s.model for s in scores if s.model}),
    }


# --- report ------------------------------------------------------------------------------------

def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.1%}"


def _short(v: Any, n: int = 40) -> str:
    text = "null" if v is None else str(v).replace("\n", " ").replace("|", "/")
    return text if len(text) <= n else text[: n - 1] + "…"


def render_markdown(scores: list[DocScore], summary: dict, title: str, meta: dict[str, str]) -> str:
    s = summary
    out = [f"# {title}", ""]
    out += [f"- **{k}:** {v}" for k, v in meta.items()]
    out += [f"- **Documents:** {s['documents']} ({s['scored']} scored"
            + (f", {len(s['errors'])} not scored because processing failed: {', '.join(s['errors'])}" if s["errors"] else "")
            + ")",
            f"- **Models that answered:** {', '.join(s['models']) or '-'}",
            f"- **Tokens:** {s['tokens_in']:,} in / {s['tokens_out']:,} out", ""]

    out += ["## Headline", "", "| Metric | Result | What it means |", "|---|---|---|",
            f"| Classification accuracy | {_pct(s['classification_accuracy'])} | right document type |",
            f"| Field accuracy | {_pct(s['field_accuracy'])} | {s['fields_total']} fields, exact match incl. correctly empty |",
            f"| Precision | {_pct(s['precision'])} | when it fills a value, it is right |",
            f"| Recall | {_pct(s['recall'])} | values on the document that it found |",
            f"| Table-row accuracy | {_pct(s['line_item_accuracy'])} | line items / transactions / goods lines: every column right, in order |",
            f"| Routing accuracy | {_pct(s['routing_accuracy'])} | right status (auto / review / duplicate / rejected) |",
            f"| Issue detection | {_pct(s['issue_detection'])} | built-in problems that validation caught |",
            f"| **Unsafe auto-approvals** | **{len(s['unsafe_auto_approvals'])}** "
            f"{'(' + ', '.join(s['unsafe_auto_approvals']) + ')' if s['unsafe_auto_approvals'] else ''} "
            "| wrong data that would reach accounting unseen (target 0) |",
            f"| Unnecessary reviews | {len(s['unnecessary_reviews'])} "
            f"{'(' + ', '.join(s['unnecessary_reviews']) + ')' if s['unnecessary_reviews'] else ''} "
            "| clean documents sent to a human (costs time, not money) |",
            f"| Calibration error (ECE), model | {_pct(s['ece_model'])} | Gemini's own confidence vs reality (0 = honest) |",
            f"| Calibration error (ECE), adjusted | {_pct(s['ece_adjusted'])} | after DocFlow's rule checks |", ""]

    out += ["## Per document", "", "| Document | Type (expected → got) | Status (expected → got) | Fields | Line items | Issues caught |",
            "|---|---|---|---|---|---|"]
    for d in scores:
        mark = lambda ok: "✅" if ok else "❌"  # noqa: E731
        ok_fields = sum(f.outcome in (CORRECT, CORRECT_EMPTY) for f in d.fields)
        fields = f"{ok_fields}/{len(d.fields)}" if d.fields else "-"
        items = f"{d.line_items_correct}/{d.line_items_expected}" if d.fields else "-"
        issues = f"{len(d.issues_caught)}/{len(d.issues_expected)}" if d.issues_expected else "-"
        status = (f"{mark(d.got_status == d.expected_status)} {d.expected_status} → {d.got_status}"
                  if d.scored else f"⚠️ {d.expected_status} → error ({_short(d.error, 50)})")
        got_type = (f"{mark(d.got_type == d.expected_type)} {d.expected_type} → {d.got_type}"
                    if d.scored or d.got_type != DocType.UNKNOWN.value else f"⚠️ {d.expected_type} → not classified")
        out.append(f"| {d.name} | {got_type} "
                   f"| {status} | {fields} | {items} | {issues} |")
    out.append("")

    mistakes = [(d.name, f) for d in scores for f in d.fields if f.outcome in (WRONG, MISSED, HALLUCINATED)]
    out += ["## Field mistakes", ""]
    if mistakes:
        out += ["| Document | Field | Outcome | Expected | Got | Model conf. | Adjusted conf. |", "|---|---|---|---|---|---|---|"]
        for name, f in mistakes:
            conf = lambda c: "-" if c is None else f"{c:.2f}"  # noqa: E731
            out.append(f"| {name} | {f.name} | {f.outcome} | {_short(f.expected)} | {_short(f.got)} "
                       f"| {conf(f.model_confidence)} | {conf(f.adjusted_confidence)} |")
    else:
        out.append("None.")
    out.append("")

    weak = sorted(((n, v) for n, v in s["per_field"].items() if v["ok"] < v["n"]), key=lambda kv: kv[1]["ok"] / kv[1]["n"])
    out += ["## Fields that are sometimes wrong", ""]
    out += [f"- {n}: {v['ok']}/{v['n']} right" for n, v in weak] or ["Every field was right in every document."]
    out.append("")

    out += ["## Calibration", "",
            "Fields where the agent claimed a value, grouped by confidence. Well calibrated = accuracy ≈ average confidence.", "",
            "| Confidence | Model: n | Model: avg conf | Model: accuracy | Adjusted: n | Adjusted: avg conf | Adjusted: accuracy |",
            "|---|---|---|---|---|---|---|"]
    for m, a in zip(s["calibration_model"], s["calibration_adjusted"]):
        out.append(f"| {m['bin']} | {m['n']} | {_pct(m['avg_conf'])} | {_pct(m['accuracy'])} "
                   f"| {a['n']} | {_pct(a['avg_conf'])} | {_pct(a['accuracy'])} |")
    out += ["", "_A small golden set gives noisy numbers: one mistake moves a bucket by many points. "
            "Add documents to eval/golden/ (anonymised reviewer corrections are ideal) to make them trustworthy._", ""]
    return "\n".join(out)
