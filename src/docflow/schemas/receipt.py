"""Receipt extraction schema (till slips, POS receipts, card slips).

Receipts differ from invoices: they record a payment that already happened,
usually have no customer, and are often photos of thermal paper. Same rules as
the invoice: every field nullable, required fields decided by the validator.
"""

from typing import ClassVar

from pydantic import BaseModel, Field

from docflow.schemas.common import DateField, LineItem, MoneyField, TextField


class Receipt(BaseModel):
    REQUIRED_FIELDS: ClassVar[tuple[str, ...]] = ("merchant_name", "transaction_date", "currency", "total_amount")
    # Duplicate detection (step 7, docflow.dedupe)
    PARTY_FIELD: ClassVar[str] = "merchant_name"
    REFERENCE_FIELD: ClassVar[str] = "receipt_number"
    DATE_FIELD: ClassVar[str] = "transaction_date"

    merchant_name: TextField = Field(default_factory=TextField, description="Shop or business that issued the receipt.")
    merchant_address: TextField = Field(default_factory=TextField)
    merchant_tax_id: TextField = Field(default_factory=TextField, description="Merchant VAT/TIN number, if printed.")
    receipt_number: TextField = Field(default_factory=TextField, description="Receipt/transaction/ticket number.")
    transaction_date: DateField = Field(default_factory=DateField, description="Date of purchase.")
    transaction_time: TextField = Field(default_factory=TextField, description="Time of purchase, 24-hour HH:MM.")
    currency: TextField = Field(
        default_factory=TextField,
        description="ISO 4217 code, e.g. USD, EUR, NGN. Infer from symbols ($, €, ₦) only if unambiguous.",
    )
    subtotal: MoneyField = Field(default_factory=MoneyField, description="Total before tax, if printed.")
    tax_amount: MoneyField = Field(default_factory=MoneyField, description="Tax/VAT amount, if printed.")
    tip_amount: MoneyField = Field(default_factory=MoneyField, description="Tip/gratuity, if printed.")
    total_amount: MoneyField = Field(default_factory=MoneyField, description="Final amount paid.")
    payment_method: TextField = Field(
        default_factory=TextField, description="One of: cash, card, transfer, mobile_money, other."
    )
    card_last4: TextField = Field(default_factory=TextField, description="Last 4 digits of the card, if printed.")
    line_items: list[LineItem] = Field(default_factory=list, description="Each purchased item, in order.")
