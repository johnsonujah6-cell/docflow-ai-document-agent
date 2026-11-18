"""Contract extraction schema (service agreements, supply contracts, leases).

Contracts are not payment requests, so the goal differs from invoices: pull out the
terms a business needs to track (who, how much, how often, from when, until when,
how to get out) so nobody has to re-read 20 pages to find the notice period.

Contracts ALWAYS go to a human (ALWAYS_REVIEW): they create legal obligations, and a
model summarising legal text is a draft for a person, never a decision.
"""

from typing import ClassVar

from pydantic import BaseModel, Field

from docflow.schemas.common import DateField, MoneyField, NumberField, TextField


class Contract(BaseModel):
    REQUIRED_FIELDS: ClassVar[tuple[str, ...]] = ("client_name", "provider_name", "effective_date")
    ALWAYS_REVIEW: ClassVar[str] = "Contracts always need a human sign-off: they create legal obligations."
    # Duplicate detection (docflow.dedupe)
    PARTY_FIELD: ClassVar[str] = "provider_name"
    REFERENCE_FIELD: ClassVar[str] = "contract_number"
    DATE_FIELD: ClassVar[str] = "effective_date"
    AMOUNT_FIELD: ClassVar[str] = "fee_amount"

    contract_title: TextField = Field(default_factory=TextField, description="Title, e.g. 'Service Agreement'.")
    contract_number: TextField = Field(default_factory=TextField, description="Contract/reference number, if printed.")
    client_name: TextField = Field(default_factory=TextField,
                                   description="The party receiving the goods/services and paying for them.")
    provider_name: TextField = Field(default_factory=TextField,
                                     description="The party supplying the goods/services and getting paid.")
    agreement_date: DateField = Field(default_factory=DateField, description="Date the contract was made or signed.")
    effective_date: DateField = Field(default_factory=DateField, description="Date the contract starts.")
    end_date: DateField = Field(default_factory=DateField,
                                description="End date ONLY if printed as a date. Do not calculate it from the term.")
    term_months: NumberField = Field(default_factory=NumberField, description="Contract length in months, if stated.")
    fee_amount: MoneyField = Field(default_factory=MoneyField, description="The main fee per period (or one-off price).")
    fee_frequency: TextField = Field(default_factory=TextField,
                                     description="One of: one_off, monthly, quarterly, annual, other.")
    currency: TextField = Field(default_factory=TextField, description="ISO 4217 code, e.g. NGN, USD.")
    payment_due_days: NumberField = Field(default_factory=NumberField,
                                          description="Days allowed to pay an invoice, e.g. 30 for 'within 30 days'.")
    termination_notice_days: NumberField = Field(default_factory=NumberField,
                                                 description="Days of notice needed to terminate.")
    governing_law: TextField = Field(default_factory=TextField, description="Jurisdiction whose law applies.")
    is_signed: TextField = Field(default_factory=TextField, description=(
        "'yes' if signatures appear on the document, 'no' if the signature lines are blank."))
