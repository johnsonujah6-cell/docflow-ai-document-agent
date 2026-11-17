"""Invoice extraction schema.

Every field is optional (value may be null). That is deliberate: if a field is
"required" in the schema, the LLM is pushed to invent something to fill it.
Making it nullable lets the model say "not on this document", and the
REQUIRED_FIELDS list below lets the validation step decide whether that missing
value is a problem.
"""

from typing import ClassVar

from pydantic import BaseModel, Field

from docflow.schemas.common import DateField, LineItem, MoneyField, TextField


class Invoice(BaseModel):
    # Fields that must be present for an invoice to be auto-approved (used in step 5).
    REQUIRED_FIELDS: ClassVar[tuple[str, ...]] = (
        "invoice_number",
        "invoice_date",
        "vendor_name",
        "currency",
        "total_amount",
    )
    # Fields used to recognise the same invoice sent twice (step 7, docflow.dedupe).
    PARTY_FIELD: ClassVar[str] = "vendor_name"         # who issued it
    REFERENCE_FIELD: ClassVar[str] = "invoice_number"  # their document number
    DATE_FIELD: ClassVar[str] = "invoice_date"

    invoice_number: TextField = Field(default_factory=TextField, description="Invoice number/ID assigned by the vendor.")
    invoice_date: DateField = Field(default_factory=DateField, description="Date the invoice was issued.")
    due_date: DateField = Field(default_factory=DateField, description="Payment due date.")
    vendor_name: TextField = Field(default_factory=TextField, description="Company that issued the invoice (the seller).")
    vendor_address: TextField = Field(default_factory=TextField)
    vendor_tax_id: TextField = Field(default_factory=TextField, description="Vendor VAT/TIN/tax registration number.")
    customer_name: TextField = Field(default_factory=TextField, description="Company or person being billed (the buyer).")
    customer_address: TextField = Field(default_factory=TextField)
    purchase_order_number: TextField = Field(default_factory=TextField, description="PO number, if referenced.")
    payment_terms: TextField = Field(default_factory=TextField, description="e.g. 'Net 30'.")
    currency: TextField = Field(
        default_factory=TextField,
        description="ISO 4217 code, e.g. USD, EUR, NGN. Infer from symbols ($, €, ₦) only if unambiguous.",
    )
    subtotal: MoneyField = Field(default_factory=MoneyField, description="Total before tax.")
    tax_amount: MoneyField = Field(default_factory=MoneyField, description="Total tax/VAT amount.")
    total_amount: MoneyField = Field(default_factory=MoneyField, description="Final amount due, including tax.")
    line_items: list[LineItem] = Field(default_factory=list, description="Each billed line, in document order.")
