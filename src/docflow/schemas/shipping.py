"""Shipping document extraction schema (bill of lading, waybill, delivery note, packing list).

Used to check deliveries: did we receive what was shipped, and does it match the
invoice? The package count is the key control: a missing pallet shows up as a count
that doesn't add up.
"""

from typing import ClassVar

from pydantic import BaseModel, Field, field_validator

from docflow.schemas.common import DateField, NumberField, TextField, clamp_confidence


class ShippingItem(BaseModel):
    description: str | None = None
    packages: float | None = Field(default=None, description="Number of packages/cartons/pallets on this line.")
    weight_kg: float | None = Field(default=None, description="Gross weight of this line in kg.")
    confidence: float = Field(default=0.0, description="Confidence 0.0-1.0 that this row was read correctly.")

    _clamp = field_validator("confidence", mode="before")(clamp_confidence)


class ShippingDocument(BaseModel):
    REQUIRED_FIELDS: ClassVar[tuple[str, ...]] = ("document_number", "shipper_name", "consignee_name", "ship_date")
    PARTY_FIELD: ClassVar[str] = "shipper_name"
    REFERENCE_FIELD: ClassVar[str] = "document_number"
    DATE_FIELD: ClassVar[str] = "ship_date"
    AMOUNT_FIELD: ClassVar[str | None] = None  # no money on a shipping document

    document_kind: TextField = Field(default_factory=TextField, description=(
        "One of: bill_of_lading, airway_bill, waybill, delivery_note, packing_list, other."))
    document_number: TextField = Field(default_factory=TextField, description="B/L, waybill or delivery note number.")
    ship_date: DateField = Field(default_factory=DateField, description="Date the goods were shipped/dispatched.")
    delivery_date: DateField = Field(default_factory=DateField, description="(Expected) delivery date, if printed.")
    shipper_name: TextField = Field(default_factory=TextField, description="Sender of the goods.")
    consignee_name: TextField = Field(default_factory=TextField, description="Receiver of the goods.")
    carrier_name: TextField = Field(default_factory=TextField, description="Transport company.")
    origin: TextField = Field(default_factory=TextField, description="Place of loading/dispatch.")
    destination: TextField = Field(default_factory=TextField, description="Place of delivery.")
    total_packages: NumberField = Field(default_factory=NumberField, description="Total packages as printed.")
    gross_weight_kg: NumberField = Field(default_factory=NumberField, description="Total gross weight in kg as printed.")
    items: list[ShippingItem] = Field(default_factory=list, description="Each goods line, in order.")
