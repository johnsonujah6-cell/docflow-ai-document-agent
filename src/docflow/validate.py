"""Pipeline step 4: check the extracted data with deterministic business rules.

The LLM reads the document; this module checks whether what it read makes sense.
No AI here: plain Python, so the checks are fast, free, repeatable and
explainable to an auditor ("rejected because 12 x 4,500 + 3 x 15,000 = 99,000,
not the 101,625 printed").

Each rule returns ValidationIssue records:
- passed=False, severity=ERROR   -> blocks auto-approval (step 6 sends it to a human)
- passed=False, severity=WARNING -> shown to the reviewer; makes that field "uncertain"
- passed=True                    -> recorded, so the result shows which checks ran

Money maths uses Decimal, not float: in float, 0.1 + 0.2 == 0.30000000000000004,
which is how naive code ends up "finding" 1-kobo differences on correct invoices.
"""

import re
import unicodedata
from collections.abc import Callable
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from pydantic import BaseModel

from docflow.config import Settings, get_settings
from docflow.ingest import IngestedDocument
from docflow.schemas import DocType, Severity, ValidationIssue
from docflow.schemas.common import DateField, MoneyField, TextField

# Allowed rounding difference when comparing totals: 2 cents/kobo, plus 0.1% for
# vendors who round each line before summing. Anything larger is a real mismatch.
ABS_TOLERANCE = Decimal("0.02")
REL_TOLERANCE = Decimal("0.001")
MAX_DOC_AGE_DAYS = 2 * 365
MAX_PLAUSIBLE_TAX_RATE = Decimal("0.30")

# ISO 4217 codes we expect to see. Not the full list on purpose: an unusual but valid
# code only produces a warning, so a human confirms it before money moves.
KNOWN_CURRENCIES = {
    "NGN", "USD", "EUR", "GBP", "GHS", "KES", "ZAR", "XOF", "XAF", "EGP", "MAD", "RWF", "UGX", "TZS",
    "CAD", "AUD", "NZD", "CHF", "JPY", "CNY", "INR", "AED", "SAR", "QAR", "SEK", "NOK", "DKK", "PLN",
    "BRL", "MXN", "SGD", "HKD", "TRY",
}

# Dates that record something that already happened: they can't be in the future.
ISSUE_DATE_FIELDS = ("invoice_date", "transaction_date", "agreement_date", "statement_period_end")
# (earlier, later, rule name): the second date must not come before the first.
DATE_PAIRS = (
    ("invoice_date", "due_date", "due_after_issue"),
    ("effective_date", "end_date", "date_sequence"),
    ("statement_period_start", "statement_period_end", "date_sequence"),
    ("ship_date", "delivery_date", "date_sequence"),
)
# Ungrounded = error, not warning: these identify the document or move money.
KEY_GROUNDED_FIELDS = {"invoice_number", "total_amount", "receipt_number", "document_number", "closing_balance"}


Rule = Callable[[BaseModel, IngestedDocument | None, date, Settings], list[ValidationIssue]]


def _ok(rule: str, message: str, field: str | None = None) -> ValidationIssue:
    return ValidationIssue(rule=rule, passed=True, severity=Severity.WARNING, message=message, field=field)


def _fail(rule: str, message: str, field: str | None = None, severity: Severity = Severity.ERROR) -> ValidationIssue:
    return ValidationIssue(rule=rule, passed=False, severity=severity, message=message, field=field)


def _money(v: float | None) -> Decimal | None:
    # Decimal(str(x)) keeps the number as written (181675.5), not float's binary approximation.
    return None if v is None else Decimal(str(v)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _close(a: Decimal, b: Decimal) -> bool:
    return abs(a - b) <= max(ABS_TOLERANCE, REL_TOLERANCE * max(abs(a), abs(b)))


def _fmt(d: Decimal) -> str:
    return f"{d:,.2f}"


def _parse_iso(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

def rule_required_fields(data: BaseModel, doc, today, settings) -> list[ValidationIssue]:
    issues = []
    for name in getattr(type(data), "REQUIRED_FIELDS", ()):
        value = getattr(data, name).value
        if value is None or (isinstance(value, str) and not value.strip()):
            issues.append(_fail("required_field", f"Required field '{name}' was not found on the document.", name))
        else:
            issues.append(_ok("required_field", f"'{name}' present.", name))
    return issues


def rule_dates(data: BaseModel, doc, today, settings) -> list[ValidationIssue]:
    issues = []
    parsed: dict[str, date] = {}
    for name, field in data:
        if not isinstance(field, DateField) or field.value is None:
            continue
        d = _parse_iso(field.value)
        if d is None:
            issues.append(_fail("date_format", f"'{name}' is not a valid date: {field.value!r}.", name))
            continue
        parsed[name] = d

    for name in ISSUE_DATE_FIELDS:
        if name in parsed:
            d = parsed[name]
            if d > today + timedelta(days=1):
                issues.append(_fail("date_not_future", f"'{name}' {d} is in the future.", name))
            elif d < today - timedelta(days=MAX_DOC_AGE_DAYS):
                issues.append(_fail("date_not_stale", f"'{name}' {d} is more than 2 years old.", name, Severity.WARNING))
            else:
                issues.append(_ok("date_range", f"'{name}' {d} is in a plausible range.", name))

    for first, second, rule in DATE_PAIRS:
        if first in parsed and second in parsed:
            if parsed[second] < parsed[first]:
                issues.append(_fail(rule, f"'{second}' {parsed[second]} is before '{first}' {parsed[first]}.", second))
            else:
                issues.append(_ok(rule, f"'{second}' is on or after '{first}'.", second))
    return issues


_NUMERIC_DATE = re.compile(r"\b(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2,4})\b")


def rule_ambiguous_dates(data: BaseModel, doc, today, settings) -> list[ValidationIssue]:
    """03/11/2026 is 3 November in Lagos and 11 March in New York.

    - If the company has set DATE_ORDER (DMY or MDY), the model's reading must match it:
      matching -> passes; contradicting -> ERROR (the model read it the other way round).
    - If DATE_ORDER is empty, every ambiguous date becomes a WARNING for a human to confirm.
    """
    order = settings.date_order.strip().upper()
    issues = []
    for name, field in data:
        if not isinstance(field, DateField) or not field.evidence or field.value is None:
            continue
        m = _NUMERIC_DATE.search(field.evidence)
        if not m:
            continue
        a, b = int(m.group(1)), int(m.group(2))
        if not (a <= 12 and b <= 12 and a != b):
            continue  # unambiguous: one part is >12, or both parts are equal
        read = _parse_iso(field.value)
        if order in ("DMY", "MDY") and read is not None:
            day, month = (a, b) if order == "DMY" else (b, a)
            if (read.day, read.month) == (day, month):
                issues.append(_ok("ambiguous_date", f"'{name}' {m.group(0)} read as {field.value}, consistent "
                                  f"with company date order {order}.", name))
            else:
                issues.append(_fail("ambiguous_date", f"'{name}' printed as {m.group(0)} was read as {field.value}, "
                                    f"which contradicts the company date order {order}.", name))
        else:
            issues.append(_fail(
                "ambiguous_date",
                f"'{name}' printed as {m.group(0)} can be read day-first or month-first; read as {field.value}.",
                name, Severity.WARNING,
            ))
    return issues


def rule_currency(data: BaseModel, doc, today, settings) -> list[ValidationIssue]:
    field = getattr(data, "currency", None)
    if not isinstance(field, TextField) or field.value is None:
        return []  # absence is handled by rule_required_fields
    code = field.value.strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", code):
        return [_fail("currency_code", f"Currency {field.value!r} is not a 3-letter ISO 4217 code.", "currency")]
    if code not in KNOWN_CURRENCIES:
        return [_fail("currency_code", f"Currency {code} is unusual; please confirm.", "currency", Severity.WARNING)]
    return [_ok("currency_code", f"Currency {code} recognised.", "currency")]


def rule_non_negative(data: BaseModel, doc, today, settings) -> list[ValidationIssue]:
    issues = []
    for name, field in data:
        if isinstance(field, MoneyField) and field.value is not None and field.value < 0:
            issues.append(_fail("amount_non_negative", f"'{name}' is negative ({field.value}). Credit notes need "
                                "separate handling.", name))
    return issues


def rule_line_items(data: BaseModel, doc, today, settings) -> list[ValidationIssue]:
    items = getattr(data, "line_items", None)
    if not items:
        return [_fail("line_items_present", "No line items were extracted.", "line_items", Severity.WARNING)]
    issues = []
    for i, item in enumerate(items, start=1):
        qty, price, amount = item.quantity, _money(item.unit_price), _money(item.amount)
        if qty is not None and price is not None and amount is not None:
            expected = (Decimal(str(qty)) * price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if not _close(expected, amount):
                issues.append(_fail("line_item_math", f"Line {i}: {qty:g} x {_fmt(price)} = {_fmt(expected)}, "
                                    f"but the line shows {_fmt(amount)}.", "line_items", Severity.WARNING))

    amounts = [_money(it.amount) for it in items]
    if any(a is None for a in amounts):
        return issues + [_fail("line_items_sum", "Some line items have no amount; cannot check the sum.",
                               "line_items", Severity.WARNING)]
    line_sum = sum(amounts, Decimal("0"))
    subtotal = _money(getattr(data, "subtotal").value)
    target_name, target = ("subtotal", subtotal)
    if subtotal is None:
        # No subtotal printed: line items should add up to the total only if there is no tax.
        tax = _money(getattr(data, "tax_amount").value)
        if tax:
            return issues
        target_name, target = "total_amount", _money(getattr(data, "total_amount").value)
    if target is None:
        return issues
    if _close(line_sum, target):
        issues.append(_ok("line_items_sum", f"Line items add up to the {target_name} ({_fmt(target)}).", target_name))
    else:
        issues.append(_fail("line_items_sum", f"Line items add up to {_fmt(line_sum)}, but the {target_name} is "
                            f"{_fmt(target)} (difference {_fmt(target - line_sum)}).", target_name))
    return issues


def rule_totals(data: BaseModel, doc, today, settings) -> list[ValidationIssue]:
    subtotal = _money(data.subtotal.value)
    total = _money(data.total_amount.value)
    if subtotal is None or total is None:
        return []
    tax = _money(data.tax_amount.value) or Decimal("0")
    tip_field = getattr(data, "tip_amount", None)
    tip = (_money(tip_field.value) if tip_field is not None else None) or Decimal("0")
    expected = subtotal + tax + tip
    parts = f"{_fmt(subtotal)} + tax {_fmt(tax)}" + (f" + tip {_fmt(tip)}" if tip else "")
    issues = []
    if _close(expected, total):
        issues.append(_ok("totals_match", f"{parts} = total {_fmt(total)}.", "total_amount"))
    else:
        issues.append(_fail("totals_match", f"{parts} = {_fmt(expected)}, but the document total is {_fmt(total)} "
                            f"(difference {_fmt(total - expected)}).", "total_amount"))
    if subtotal > 0 and tax > 0 and tax / subtotal > MAX_PLAUSIBLE_TAX_RATE:
        issues.append(_fail("tax_rate_plausible", f"Tax is {tax / subtotal:.0%} of the subtotal, unusually high.",
                            "tax_amount", Severity.WARNING))
    return issues


def _norm(text: str) -> str:
    """Make text comparable: unify unicode forms, drop all whitespace, ignore case."""
    return "".join(unicodedata.normalize("NFKC", text).split()).casefold()


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def rule_grounding(data: BaseModel, doc: IngestedDocument | None, today, settings) -> list[ValidationIssue]:
    """Is each value really on the document? Only possible when we have the PDF's own
    text layer (digital PDFs); for scans and photos the vision model is the only reader,
    so those rely on the other rules and on human review."""
    if doc is None or not doc.has_text_layer:
        return []
    page_text = _norm(doc.text)
    page_digits = _digits(doc.text)
    issues = []
    for name, field in data:
        if not isinstance(field, (TextField, MoneyField, DateField)) or field.value is None:
            continue
        severity = Severity.ERROR if name in KEY_GROUNDED_FIELDS else Severity.WARNING
        if not field.evidence:
            issues.append(_fail("grounded", f"'{name}' has a value but no evidence text.", name, severity))
            continue
        if _norm(field.evidence) not in page_text:
            issues.append(_fail("grounded", f"Evidence for '{name}' ({field.evidence!r}) was not found in the "
                                "document text.", name, severity))
            continue
        if isinstance(field, MoneyField):
            # The evidence exists; does it actually contain this number? (Catches "right
            # quote, wrong value" e.g. evidence "₦12,675.00" but value 12765.)
            # Accepted spellings of the number: "1250.50", "1250" (whole amounts), "1240.5" (weights).
            forms = {_digits(f"{_money(field.value):.2f}"),
                     _digits(format(Decimal(str(field.value)).normalize(), "f"))}
            if _money(field.value) == _money(field.value).to_integral():
                forms.add(_digits(f"{_money(field.value):.0f}"))
            ev = _digits(field.evidence)
            if not any(f in ev for f in forms):
                issues.append(_fail("grounded", f"'{name}' value {field.value} does not match its evidence "
                                    f"{field.evidence!r}.", name, severity))
                continue
            if not any(f in page_digits for f in forms):
                issues.append(_fail("grounded", f"'{name}' value {field.value} not found in the document.", name, severity))
                continue
        issues.append(_ok("grounded", f"'{name}' found in the document text.", name))
    return issues


# --- bank statements -----------------------------------------------------------------

def rule_statement_balance(data: BaseModel, doc, today, settings) -> list[ValidationIssue]:
    """opening + credits - debits must equal closing, to the cent. Checked three ways:
    with the transaction lines, with the printed totals, and line by line (running balance)."""
    opening, closing = _money(data.opening_balance.value), _money(data.closing_balance.value)
    if opening is None or closing is None:
        return []  # missing balances are reported by rule_required_fields
    issues = []
    txs = data.transactions
    if not txs:
        issues.append(_fail("transactions_present", "No transactions were extracted.", "transactions", Severity.WARNING))
    else:
        credits = sum((_money(t.credit) or Decimal("0") for t in txs), Decimal("0"))
        debits = sum((_money(t.debit) or Decimal("0") for t in txs), Decimal("0"))
        expected = opening + credits - debits
        if expected == closing:
            issues.append(_ok("statement_balance", f"{_fmt(opening)} + {_fmt(credits)} - {_fmt(debits)} = closing "
                              f"{_fmt(closing)}.", "closing_balance"))
        else:
            issues.append(_fail("statement_balance", f"Opening {_fmt(opening)} + credits {_fmt(credits)} - debits "
                                f"{_fmt(debits)} = {_fmt(expected)}, but the closing balance is {_fmt(closing)} "
                                f"(difference {_fmt(closing - expected)}). A transaction is missing or misread.",
                                "closing_balance"))
        for name, lines_total in (("total_credits", credits), ("total_debits", debits)):
            printed = _money(getattr(data, name).value)
            if printed is not None and printed != lines_total:
                issues.append(_fail("statement_totals", f"Transactions add up to {_fmt(lines_total)}, but the printed "
                                    f"{name.replace('_', ' ')} is {_fmt(printed)}.", name))
        running = opening
        for i, t in enumerate(txs, start=1):
            running += (_money(t.credit) or Decimal("0")) - (_money(t.debit) or Decimal("0"))
            printed = _money(t.balance)
            if printed is not None and printed != running:
                issues.append(_fail("running_balance", f"Line {i}: balance should be {_fmt(running)} but shows "
                                    f"{_fmt(printed)}.", "transactions", Severity.WARNING))
                break  # one message is enough; every later line would repeat it
    return issues


# --- shipping documents -----------------------------------------------------------------

WEIGHT_TOLERANCE = Decimal("0.01")  # 1%: packaging weight is sometimes added only to the total


def rule_shipping_totals(data: BaseModel, doc, today, settings) -> list[ValidationIssue]:
    items = data.items
    if not items:
        return [_fail("items_present", "No goods lines were extracted.", "items", Severity.WARNING)]
    issues = []
    total_packages = data.total_packages.value
    packages = [it.packages for it in items]
    if total_packages is not None and all(p is not None for p in packages):
        counted = sum(Decimal(str(p)) for p in packages)
        declared = Decimal(str(total_packages))
        plain = lambda d: format(d.normalize(), "f")  # noqa: E731  18.0 -> "18"
        if counted == declared:
            issues.append(_ok("packages_match", f"Lines add up to the {plain(declared)} packages declared.",
                              "total_packages"))
        else:
            issues.append(_fail("packages_match", f"Goods lines add up to {plain(counted)} packages, but the document "
                                f"declares {plain(declared)}. Count the delivery before signing for it.",
                                "total_packages"))
    gross = data.gross_weight_kg.value
    weights = [it.weight_kg for it in items]
    if gross is not None and all(w is not None for w in weights):
        weighed = sum(Decimal(str(w)) for w in weights)
        gross_d = Decimal(str(gross))
        if abs(weighed - gross_d) > WEIGHT_TOLERANCE * gross_d:
            issues.append(_fail("weight_match", f"Goods lines weigh {weighed:,} kg, but the gross weight is "
                                f"{gross_d:,} kg.", "gross_weight_kg", Severity.WARNING))
        else:
            issues.append(_ok("weight_match", "Line weights add up to the gross weight.", "gross_weight_kg"))
    return issues


# --- contracts -----------------------------------------------------------------------

def rule_contract_signed(data: BaseModel, doc, today, settings) -> list[ValidationIssue]:
    signed = (data.is_signed.value or "").strip().casefold()
    if signed == "yes":
        return [_ok("contract_signed", "The contract appears to be signed.", "is_signed")]
    return [_fail("contract_signed", "The contract does not appear to be signed (blank or missing signatures). "
                  "An unsigned copy may not be the final version.", "is_signed", Severity.WARNING)]


# ---------------------------------------------------------------------------
# Registry and entry point
# ---------------------------------------------------------------------------

_MONEY_DOC_RULES: list[Rule] = [
    rule_required_fields, rule_dates, rule_ambiguous_dates, rule_currency,
    rule_non_negative, rule_line_items, rule_totals, rule_grounding,
]

RULES: dict[DocType, list[Rule]] = {
    DocType.INVOICE: _MONEY_DOC_RULES,
    DocType.RECEIPT: _MONEY_DOC_RULES,
    DocType.CONTRACT: [rule_required_fields, rule_dates, rule_ambiguous_dates, rule_currency, rule_non_negative,
                       rule_contract_signed, rule_grounding],
    # No non-negative rule: an overdrawn account legitimately has a negative balance.
    DocType.BANK_STATEMENT: [rule_required_fields, rule_dates, rule_ambiguous_dates, rule_currency,
                             rule_statement_balance, rule_grounding],
    DocType.SHIPPING_DOCUMENT: [rule_required_fields, rule_dates, rule_ambiguous_dates, rule_non_negative,
                                rule_shipping_totals, rule_grounding],
}


def validate(
    doc_type: DocType,
    data: BaseModel,
    doc: IngestedDocument | None = None,
    today: date | None = None,
    settings: Settings | None = None,
) -> list[ValidationIssue]:
    """Run every rule for this document type. Never raises on bad data: bad data becomes issues."""
    today = today or date.today()
    settings = settings or get_settings()
    issues: list[ValidationIssue] = []
    for rule in RULES.get(doc_type, []):
        issues.extend(rule(data, doc, today, settings))
    return issues


def failed(issues: list[ValidationIssue], severity: Severity | None = None) -> list[ValidationIssue]:
    return [i for i in issues if not i.passed and (severity is None or i.severity == severity)]
