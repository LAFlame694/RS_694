
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction

from billing.models import (
    Invoice, 
    InvoiceLineItem, 
    RecurringCharge, 
    InvoiceStatus
)

@transaction.atomic
def delete_invoice_line_item_service(
    *,
    invoice,
    line_item_id,
):
    """
    Delete a line item from a DRAFT invoice.

    Recalculates the invoice total after deletion.
    Does not create or modify ledger entries.
    """

    # 1. Lock and retrieve the parent invoice.
    invoice = (
        Invoice.objects
        .select_for_update()
        .get(pk=invoice.pk)
    )

    # 2. Only DRAFT invoices can be modified.
    if invoice.status != InvoiceStatus.DRAFT:
        raise ValidationError(
            "Line items can only be deleted from draft invoices."
        )

    # 3. Retrieve the line item belonging to this invoice.
    try:
        line_item = (
            InvoiceLineItem.objects
            .select_for_update()
            .get(
                pk=line_item_id,
                invoice=invoice,
            )
        )
    except InvoiceLineItem.DoesNotExist:
        raise ValidationError(
            "The selected line item does not belong to this invoice."
        )

    # 4. Delete the line item.
    line_item.delete()

    # 5. Recalculate the invoice total.
    new_total = sum(
        invoice.line_items.values_list("amount", flat=True),
        Decimal("0.00"),
    )

    invoice.total_amount = new_total
    invoice.save(update_fields=["total_amount"])

    return invoice

@transaction.atomic
def update_invoice_line_item_service(
    *,
    invoice,
    line_item_id,
    description,
    quantity,
    unit_price,
):
    """
    Update an existing line item on a DRAFT invoice.

    Recalculates both the line item amount and invoice total.
    Does not create or modify ledger entries.
    """

    # 1. Lock and retrieve the parent invoice.
    invoice = (
        Invoice.objects
        .select_for_update()
        .get(pk=invoice.pk)
    )

    # 2. Only DRAFT invoices can be modified.
    if invoice.status != InvoiceStatus.DRAFT:
        raise ValidationError(
            "Line items can only be updated on draft invoices."
        )

    # 3. Retrieve the line item belonging to this invoice.
    try:
        line_item = (
            InvoiceLineItem.objects
            .select_for_update()
            .get(
                pk=line_item_id,
                invoice=invoice,
            )
        )
    except InvoiceLineItem.DoesNotExist:
        raise ValidationError(
            "The selected line item does not belong to this invoice."
        )

    # 4. Validate description.
    if not isinstance(description, str) or not description.strip():
        raise ValidationError(
            "A line item description is required."
        )

    description = description.strip()

    # 5. Convert and validate decimal values.
    try:
        quantity = Decimal(str(quantity))
        unit_price = Decimal(str(unit_price))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError(
            "Quantity and unit price must be valid numbers."
        )

    if not quantity.is_finite() or quantity <= Decimal("0.000"):
        raise ValidationError(
            "Quantity must be greater than zero."
        )

    if not unit_price.is_finite() or unit_price < Decimal("0.00"):
        raise ValidationError(
            "Unit price cannot be negative."
        )

    # 6. Calculate the updated amount.
    amount = (quantity * unit_price).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP,
    )

    if amount <= Decimal("0.00"):
        raise ValidationError(
            "The line item amount must be greater than zero."
        )

    # 7. Update the line item.
    line_item.description = description
    line_item.quantity = quantity
    line_item.unit_price = unit_price
    line_item.amount = amount

    line_item.full_clean()
    line_item.save(
        update_fields=[
            "description",
            "quantity",
            "unit_price",
            "amount",
        ]
    )

    # 8. Recalculate the invoice total.
    new_total = sum(
        invoice.line_items.values_list("amount", flat=True),
        Decimal("0.00"),
    )

    invoice.total_amount = new_total
    invoice.save(update_fields=["total_amount"])

    return line_item

@transaction.atomic
def add_invoice_line_item_service(
    *,
    invoice,
    description,
    category,
    unit_price,
    quantity=Decimal("1.000"),
    recurring_charge=None,
):
    """
    Add a line item to a DRAFT invoice.

    Recalculates the invoice total after adding the line item.
    Does not create a ledger entry.
    """

    # 1. Lock and retrieve the invoice.
    invoice = (
        Invoice.objects
        .select_for_update()
        .select_related("tenancy__unit")
        .get(pk=invoice.pk)
    )

    # 2. Only DRAFT invoices can be modified.
    if invoice.status != InvoiceStatus.DRAFT:
        raise ValidationError(
            "Line items can only be added to draft invoices."
        )

    # validate category
    if recurring_charge.category != category:
        raise ValidationError(
            "The recurring charge category must match the line item category."
        )

    # 3. Validate description.
    if not isinstance(description, str) or not description.strip():
        raise ValidationError("A line item description is required.")

    description = description.strip()

    # 4. Convert and validate decimal values.
    try:
        quantity = Decimal(str(quantity))
        unit_price = Decimal(str(unit_price))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError(
            "Quantity and unit price must be valid numbers."
        )

    if not quantity.is_finite() or quantity <= Decimal("0.000"):
        raise ValidationError("Quantity must be greater than zero.")

    if not unit_price.is_finite() or unit_price < Decimal("0.00"):
        raise ValidationError("Unit price cannot be negative.")

    # 5. Calculate the line item amount before full_clean().
    # This is important because amount has a positive-value constraint.
    amount = (quantity * unit_price).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP,
    )

    if amount <= Decimal("0.00"):
        raise ValidationError(
            "The line item amount must be greater than zero."
        )

    # 6. Validate an optional recurring charge.
    if recurring_charge is not None:
        if recurring_charge.property_id != invoice.tenancy.unit.property_id:
            raise ValidationError(
                "The recurring charge does not belong to this invoice's property."
            )

        if recurring_charge.category != invoice.category:
            raise ValidationError(
                "The recurring charge category must match the invoice category."
            )

    # 7. Create the line item.
    line_item = InvoiceLineItem(
        invoice=invoice,
        description=description,
        category=category,
        quantity=quantity,
        unit_price=unit_price,
        amount=amount,
        recurring_charge=recurring_charge,
    )

    line_item.full_clean()
    line_item.save()

    # 8. Recalculate the invoice total from its line items.
    new_total = sum(
        invoice.line_items.values_list("amount", flat=True),
        Decimal("0.00"),
    )

    invoice.total_amount = new_total
    invoice.save(update_fields=["total_amount"])

    return line_item
