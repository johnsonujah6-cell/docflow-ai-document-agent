"""Bank statement extraction schema.

Used for reconciliation: matching statement lines to invoices and receipts. The maths
on a statement must close exactly (opening + money in - money out = closing), which
makes it one of the most checkable documents there is.

Privacy: statements are personal financial data. We keep only the LAST 4 digits of
the account number, never the full number.
"""

from typing import ClassVar

from pydantic import BaseModel, Field, field_validator

from docflow.schemas.common import DateField, MoneyField, TextField, clamp_confidence


class Transaction(BaseModel):
    """One statement line. Money in goes in `credit`, money out in `debit` (both positive)."""

    date: str | None = Field(default=None, description="YYYY-MM-DD")
    description: str | None = None
    credit: float | None = Field(default=None, description="Money in, as a positive number. Null on a debit line.")
    debit: float | None = Field(default=None, description="Money out, as a positive number. Null on a credit line.")
    balance: float | None = Field(default=None, description="Running balance after this line, if printed.")
    confidence: float = Field(default=0.0, description="Confidence 0.0-1.0 that this row was read correctly.")

    _clamp = field_validator("confidence", mode="before")(clamp_confidence)


class BankStatement(BaseModel):
    REQUIRED_FIELDS: ClassVar[tuple[str, ...]] = (
        "bank_name", "account_number_last4", "statement_period_end", "currency", "opening_balance", "closing_balance",
    )
    PARTY_FIELD: ClassVar[str] = "bank_name"
    REFERENCE_FIELD: ClassVar[str] = "account_number_last4"
    DATE_FIELD: ClassVar[str] = "statement_period_end"
    AMOUNT_FIELD: ClassVar[str] = "closing_balance"
    KEY_INCLUDES_DATE: ClassVar[bool] = True  # same account, different month = a different statement

    bank_name: TextField = Field(default_factory=TextField)
    account_holder: TextField = Field(default_factory=TextField, description="Name of the account owner.")
    account_number_last4: TextField = Field(default_factory=TextField,
                                            description="ONLY the last 4 digits of the account number.")
    statement_period_start: DateField = Field(default_factory=DateField)
    statement_period_end: DateField = Field(default_factory=DateField)
    currency: TextField = Field(default_factory=TextField, description="ISO 4217 code, e.g. NGN, USD.")
    opening_balance: MoneyField = Field(default_factory=MoneyField, description="Balance at the start of the period.")
    total_credits: MoneyField = Field(default_factory=MoneyField, description="Total money in, if printed.")
    total_debits: MoneyField = Field(default_factory=MoneyField, description="Total money out, if printed (positive).")
    closing_balance: MoneyField = Field(default_factory=MoneyField, description="Balance at the end of the period.")
    transactions: list[Transaction] = Field(default_factory=list, description="Every transaction line, in order.")
