import logging 
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.db.models import F, Q, Count, Sum
from django.utils import timezone
from django.db import transaction, IntegrityError
from django.core.exceptions import ValidationError

from billing.choices import InvoiceCategory, InvoiceStatus, InvoicePaymentStatus
from billing.models import Invoice, InvoiceLineItem
from finance.models import LedgerEntry
from finance.choices import LedgerEntryType, LedgerEntryCategory, SourceChoices
from finance.services.credit_service import apply_available_credit_to_invoices
from  finance.services.tenant_access import get_accessible_tenants

logger = logging.getLogger("billing")


def get_invoice_summary_service(*, user):
    """
    Return invoice summary figures for the user's
    entire accessible portfolio.

    These figures are independent of invoice-list filters.
    """

    accessible_tenants = get_accessible_tenants(user=user)

    today = timezone.localdate()

    summary = Invoice.objects.filter(
        tenancy__tenant__in=accessible_tenants
    ).aggregate(
        issued_invoice_count=Count(
            "id",
            filter=Q(status=InvoiceStatus.ISSUED),
        ),

        outstanding_amount=Sum(
            F("total_amount") - F("amount_paid"),
            filter=Q(
                status=InvoiceStatus.ISSUED,
                amount_paid__lt=F("total_amount"),
            ),
        ),

        overdue_invoice_count=Count(
            "id",
            filter=Q(
                status=InvoiceStatus.ISSUED,
                due_date__lt=today,
                amount_paid__lt=F("total_amount"),
            ),
        ),
    )

    # Return zero instead of None when no outstanding invoices exist.
    summary["outstanding_amount"] = (
        summary["outstanding_amount"] or Decimal("0.00")
    )

    return summary


@transaction.atomic
def update_draft_invoice_service(
    *,
    invoice,
    updated_by,
    category,
    amount,
    due_date,
    billing_period_start=None,
    billing_period_end=None,
    notes="",
):
    """
    Update an existing draft invoice.

    Only invoice details can be edited.
    Issued and cancelled invoices cannot be modified.
    """

    logger.info(
        "======= Invoice update started (DRAFT Invoice) ======="
    )

    # Lock the invoice before making changes.
    try:
        invoice = Invoice.objects.select_for_update().get(
            pk=invoice.pk
        )
    except Invoice.DoesNotExist:
        raise ValidationError("Invoice does not exist.")

    # Only draft invoices can be edited.
    if invoice.status != InvoiceStatus.DRAFT:
        raise ValidationError(
            "Only draft invoices can be edited."
        )

    # Protect against unexpected financial activity.
    if LedgerEntry.objects.filter(invoice=invoice).exists():
        raise ValidationError(
            "This invoice has financial records and cannot be edited."
        )

    # Validate invoice category.
    if category not in InvoiceCategory.values:
        raise ValidationError("Invalid invoice category.")

    # Convert and validate the invoice amount.
    try:
        amount = Decimal(str(amount))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError("Enter a valid invoice amount.")

    if not amount.is_finite() or amount <= Decimal("0.00"):
        raise ValidationError(
            "Invoice amount must be greater than zero."
        )

    # Validate the due date.
    if due_date is None:
        raise ValidationError("Invoice due date is required.")

    if due_date < invoice.issue_date:
        raise ValidationError(
            "Due date cannot be earlier than the invoice date."
        )

    # Validate the billing period.
    if (
        billing_period_start
        and billing_period_end
        and billing_period_start > billing_period_end
    ):
        raise ValidationError(
            "Billing period start cannot be after billing period end."
        )

    # Update editable invoice fields.
    invoice.category = category
    invoice.total_amount = amount
    invoice.due_date = due_date
    invoice.billing_period_start = billing_period_start
    invoice.billing_period_end = billing_period_end
    invoice.notes = notes or ""

    # Save the changes.
    try:
        with transaction.atomic():
            invoice.save(
                update_fields=[
                    "category",
                    "total_amount",
                    "due_date",
                    "billing_period_start",
                    "billing_period_end",
                    "notes",
                ]
            )
    except IntegrityError:
        raise ValidationError(
            "An invoice with this category and billing period "
            "already exists for this account."
        ) 

    # Log the update.
    logger.info(
        "Draft invoice updated successfully. "
        "Tenant Name: %s | Invoice ID: %s | Invoice Number: %s | Updated by: %s",
        invoice.tenancy.tenant,
        invoice.pk,
        invoice.invoice_number,
        updated_by,
    )

    logger.info(
        "======= Invoice update closed successfully ======="
    )

    return invoice

# retrieve a specific invoice by ID, ensuring the user has access.
def get_invoice_service(*, user, invoice_id):

    """
    Retrieve a specific invoice by ID, ensuring the user has access.
    """

    accessible_tenants = get_accessible_tenants(user)

    try:
        invoice = Invoice.objects.filter(
            pk=invoice_id,
            tenancy__tenant__in=accessible_tenants,
        ).select_related(
            "tenancy",
            "tenancy__tenant",
            "tenancy__unit",
            "tenancy__unit__property",
            "ledger_account",
            "created_by",
        ).prefetch_related("ledger_entries").get()

    except Invoice.DoesNotExist:
        raise ValidationError("Invoice does not exist.")

    return invoice

# Retrieve invoices accessible to the user, with optional filtering and searching.
def get_invoices_service(
        *,
        user,
        property_id=None,
        invoice_status=None,
        payment_status=None,
        billing_period_start=None,
        billing_period_end=None,
        search=None,
        category=None,
        overdue_only=False,
):
    """
    Retrieve invoices accessible to the requesting user,
    with optional filtering and searching.
    """

    accessible_tenants = get_accessible_tenants(user=user)

    invoices = Invoice.objects.filter(
        tenancy__tenant__in=accessible_tenants
    )

    # Optimize related-object retrieval.
    invoices = invoices.select_related(
        "tenancy__tenant",
        "tenancy__unit__property",
        "ledger_account",
        "created_by",
    )

    # Default to issued invoices.
    if invoice_status is None or invoice_status == "":
        invoice_status = InvoiceStatus.ISSUED

    # Allow ALL when the user explicitly requests every invoice status.
    if invoice_status != "ALL":
        if invoice_status not in InvoiceStatus.values:
            raise ValidationError("Invalid invoice status.")

        invoices = invoices.filter(status=invoice_status)

    # Filter by property.
    if property_id:
        invoices = invoices.filter(
            tenancy__unit__property_id=property_id
        )

    # Filter by payment status.
    if payment_status:
        if payment_status not in InvoicePaymentStatus.values:
            raise ValidationError("Invalid payment status.")

        # Payment status only applies to issued invoices.
        invoices = invoices.filter(status=InvoiceStatus.ISSUED)

        if payment_status == InvoicePaymentStatus.UNPAID:
            invoices = invoices.filter(
                amount_paid=0
            )

        elif payment_status == InvoicePaymentStatus.PARTIAL:
            invoices = invoices.filter(
                amount_paid__gt=0,
                amount_paid__lt=F("total_amount"),
            )

        elif payment_status == InvoicePaymentStatus.PAID:
            invoices = invoices.filter(
                amount_paid__gte=F("total_amount")
            )

    # Filter by billing period.
    if (
        billing_period_start
        and billing_period_end
        and billing_period_start > billing_period_end
    ):
        raise ValidationError(
            "Billing period start cannot be after billing period end."
        )

    if billing_period_start:
        invoices = invoices.filter(
            billing_period_end__gte=billing_period_start
        )

    if billing_period_end:
        invoices = invoices.filter(
            billing_period_start__lte=billing_period_end
        )

    # Search invoice number and tenant information.
    if search:
        search = search.strip()

        if search:
            invoices = invoices.filter(
                Q(invoice_number__icontains=search)
                | Q(tenancy__tenant__first_name__icontains=search)
                | Q(tenancy__tenant__last_name__icontains=search)
                | Q(tenancy__tenant__phone_number__icontains=search)
                | Q(tenancy__tenant__id_number__icontains=search)
            )

    # Filter by invoice category.
    if category:
        if category not in InvoiceCategory.values:
            raise ValidationError("Invalid invoice category.")

        invoices = invoices.filter(category=category)

    # Show overdue invoices only.
    if overdue_only:
        invoices = invoices.filter(
            status=InvoiceStatus.ISSUED,
            due_date__lt=timezone.localdate(),
            amount_paid__lt=F("total_amount"),
        )

    # Return the filtered queryset.
    return invoices.order_by("-issue_date", "-created_at")

@transaction.atomic
def create_invoice_service(
    *,
    tenancy,
    category,
    line_items,
    due_date,
    created_by,
    status=InvoiceStatus.DRAFT,
    billing_period_start=None,
    billing_period_end=None,
    issue_date=None,
    notes="",
):
    """

    DRAFT:
        Creates the invoice and its line items without
        creating a ledger charge.

    ISSUED:
        Creates the invoice and its line items, records
        one ledger charge for the invoice total, and
        applies available credit.

    """

    logger.info("======= Invoice creation started =======")

    if issue_date is None:
        issue_date = timezone.localdate()

    # Validate invoice status.
    if status not in {
        InvoiceStatus.DRAFT,
        InvoiceStatus.ISSUED,
    }:
        raise ValidationError(
            "An invoice can only be created as a draft or issued."
        )

    # Validate invoice category.
    if category not in InvoiceCategory.values:
        raise ValidationError(
            f"Invalid invoice category: {category}"
        )

    # Validate dates.
    if due_date < issue_date:
        raise ValidationError(
            "The due date cannot be earlier than the issue date."
        )

    if (
        billing_period_start is not None
        and billing_period_end is not None
        and billing_period_start > billing_period_end
    ):
        raise ValidationError(
            "The billing period start date cannot be later "
            "than the end date."
        )

    # An invoice must have at least one line item.
    if not line_items:
        raise ValidationError(
            "An invoice must contain at least one line item."
        )

    tenancy_property = tenancy.unit.property

    ledger_account = tenancy.ledger_account

    # Create the invoice first with a temporary zero total.
    invoice = Invoice.objects.create(
        tenancy=tenancy,
        ledger_account=ledger_account,
        category=category,
        issue_date=issue_date,
        due_date=due_date,
        billing_period_start=billing_period_start,
        billing_period_end=billing_period_end,
        total_amount=Decimal("0.00"),
        status=status,
        created_by=created_by,
        notes=notes,
    )

    invoice_total = Decimal("0.00")

    for item_data in line_items:

        description = item_data.get("description")
        quantity = item_data.get(
            "quantity",
            Decimal("1.000")
        )
        unit_price = item_data.get("unit_price")
        recurring_charge = item_data.get("recurring_charge")

        # Validate required fields.
        if not description or not description.strip():
            raise ValidationError(
                "Every invoice line item must have a description."
            )

        if unit_price is None:
            raise ValidationError(
                f"Unit price is required for: {description}"
            )

        # Convert numeric values safely to Decimal.
        try:
            quantity = Decimal(str(quantity))
            unit_price = Decimal(str(unit_price))

        except (InvalidOperation, TypeError, ValueError):
            raise ValidationError(
                f"Invalid quantity or unit price for: {description}"
            )

        # Validate source recurring charge, when provided.
        if recurring_charge is not None:

            if recurring_charge.property_id != tenancy_property.id:
                raise ValidationError(
                    "The recurring charge does not belong "
                    "to the tenancy's property."
                )

            if recurring_charge.category != category:
                raise ValidationError(
                    "The recurring charge category does not "
                    "match the invoice category."
                )

        # Calculate the historical line amount.
        amount = (
            quantity * unit_price
        ).quantize(
            Decimal("0.01"),
            rounding=ROUND_HALF_UP
        )

        line_item = InvoiceLineItem(
            invoice=invoice,
            description=description.strip(),
            quantity=quantity,
            unit_price=unit_price,
            amount=amount,
            recurring_charge=recurring_charge,
        )

        # Run model validation before saving.
        line_item.full_clean()
        line_item.save()

        invoice_total += line_item.amount

    # Ensure the final invoice total is valid.
    invoice_total = invoice_total.quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP
    )

    if invoice_total <= Decimal("0.00"):
        raise ValidationError(
            "Invoice total must be greater than zero."
        )

    # Store the calculated total on the invoice.
    invoice.total_amount = invoice_total
    invoice.save(update_fields=["total_amount"])

    logger.info(
        "Invoice created | invoice=%s | tenancy=%s | "
        "line_items=%s | total=%s | status=%s",
        invoice.id,
        tenancy.id,
        invoice.line_items.count(),
        invoice.total_amount,
        invoice.status,
    )

    
    # Draft invoices do not create ledger charges.
    if invoice.status == InvoiceStatus.DRAFT:
        logger.info(
            "Draft invoice created | invoice=%s | "
            "No ledger charge recorded",
            invoice.id,
        )

    else:
        # Record ONE charge for the complete invoice total.
        LedgerEntry.objects.create(
            ledger_account=ledger_account,
            invoice=invoice,
            entry_type=LedgerEntryType.CHARGE,
            category=category,
            amount=invoice.total_amount,
            entry_date=issue_date,
            description=(
                f"{category} charge for "
                f"{billing_period_start} - {billing_period_end}"
            ),
            created_by=created_by,
        )

        logger.info(
            "Invoice charge recorded | invoice=%s | amount=%s",
            invoice.id,
            invoice.total_amount,
        )

    # Apply available credit after invoice creation,
    # regardless of whether the new invoice is a draft or issued.
    apply_available_credit_to_invoices(
        ledger_account=ledger_account,
        created_by=created_by,
        entry_date=issue_date,
    )

    logger.info(
        "Invoice creation completed | invoice=%s | "
        "status=%s | total=%s",
        invoice.id,
        invoice.status,
        invoice.total_amount,
    )

    logger.info(
        "======= Invoice creation completed successfully ======="
    )

    return invoice


@transaction.atomic
def issue_invoice_service(
    *,
    invoice,
    issued_by,
    issue_date=None
):
    """
    Issue a draft invoice.

    Before issuance:
    - Verify that the invoice has line items.
    - Verify that line-item amounts equal invoice.total_amount.
    - Verify that no financial ledger entries already exist.

    After validation:
    - Change invoice status to ISSUED.
    - Record one original ledger charge.
    - Apply available credit.
    """

    logger.info("======= Starting ISSUE invoice =======")

    if issue_date is None:
        issue_date = timezone.localdate()

    # Lock the invoice before processing it.
    try:
        invoice = Invoice.objects.select_for_update().get(
            pk=invoice.pk
        )

    except Invoice.DoesNotExist:
        raise ValidationError("Invoice does not exist.")

    # Only draft invoices can be issued.
    if invoice.status != InvoiceStatus.DRAFT:
        raise ValidationError(
            "Only draft invoices can be issued."
        )

    # Validate the invoice due date.
    if invoice.due_date < issue_date:
        raise ValidationError(
            "The due date cannot be earlier than the issue date."
        )

    # Retrieve and lock the invoice line items.
    line_items = InvoiceLineItem.objects.select_for_update().filter(
        invoice=invoice
    ).order_by("id")

    # Every invoice must contain at least one line item.
    if not line_items:
        raise ValidationError(
            "An invoice must have at least one line item before it can be issued."
        )

    # Calculate the total using the stored line-item amounts.
    line_items_total = line_items.aggregate(
        total=Sum("amount")
    )["total"] or Decimal("0.00")

    # Validate the invoice line items total.
    if line_items_total <= Decimal("0.00"):
        raise ValidationError(
            "Invoice line items must have a total greater than zero."
        )

    # Ensure the line items and invoice total agree.
    if line_items_total != invoice.total_amount:
        logger.error(
            "Invoice total mismatch | invoice=%s | "
            "invoice_total=%s | line_items_total=%s",
            invoice.id,
            invoice.total_amount,
            line_items_total,
        )

        raise ValidationError(
            "Invoice total does not match the sum of its line items. "
            "Review the invoice before issuing it."
        )

    # A draft should not already have financial ledger entries.
    existing_entries = LedgerEntry.objects.filter(
        invoice=invoice
    ).exists()

    if existing_entries:
        raise ValidationError(
            "This draft already has ledger entries. "
            "Review its financial records before issuing it."
        )

    # Update the invoice lifecycle.
    invoice.status = InvoiceStatus.ISSUED
    invoice.issue_date = issue_date

    invoice.save(
        update_fields=["status", "issue_date"]
    )

    # Record ONE original charge for the complete invoice.
    LedgerEntry.objects.create(
        ledger_account=invoice.ledger_account,
        invoice=invoice,
        entry_type=LedgerEntryType.CHARGE,
        category=invoice.category,
        amount=invoice.total_amount,
        entry_date=issue_date,
        description=(
            f"{invoice.category} charge for "
            f"{invoice.billing_period_start} - "
            f"{invoice.billing_period_end}"
        ),
        created_by=issued_by,
    )

    logger.info(
        "Invoice issued | Tenant=%s | invoice=%s | "
        "total=%s | line_items=%s | issued_by=%s",
        invoice.tenancy.tenant,
        invoice.id,
        invoice.total_amount,
        line_items.count(),
        issued_by.id,
    )

    # Apply available credit after issuing the invoice.
    apply_available_credit_to_invoices(
        ledger_account=invoice.ledger_account,
        created_by=issued_by,
        entry_date=issue_date,
    )

    logger.info(
        "Invoice issuance completed | invoice=%s",
        invoice.id,
    )

    logger.info("======= Ending ISSUE invoice =======")

    return invoice

@transaction.atomic
def cancel_invoice_service(*, invoice, cancelled_by, cancellation_date=None):
    """Cancel an issued and completely unpaid invoice"""

    logger.info(
        "======= Starting CANCEL invoice ======="
    )

    if cancellation_date is None:
        cancellation_date = timezone.localdate()

    # lock the invoice before validating or changing it.
    try:
        invoice = Invoice.objects.select_for_update().get(
            pk=invoice.pk
        )
    except Invoice.DoesNotExist:
        raise ValidationError("Invoice does not exist.")

    # only issued invoices may be cancelled.
    if invoice.status != InvoiceStatus.ISSUED:
        raise ValidationError(
            "Only issued invoices can be cancelled."
        )

    # the invoice must be completely unpaid.
    if invoice.payment_status != "UNPAID":
        raise ValidationError(
            "Only unpaid invoices can be cancelled. "
            "Partially paid and fully paid invoices cannot be cancelled"
        )

    # A financial-pool entry indicates credit or other
    # financial activity has been applied to this invoice.
    financial_activity = invoice.ledger_entries.filter(
        source__in=[
            SourceChoices.NORMAL,
            SourceChoices.DEPOSIT,
        ]
    ).exists()

    if financial_activity:
        raise ValidationError(
            "This invoice has financial activity and cannot "
            "be cancelled."
        )

    # find the original invoice charge.
    original_charges = LedgerEntry.objects.select_for_update().filter(
        invoice=invoice,
        entry_type=LedgerEntryType.CHARGE,
        source__isnull=True,
    )

    if original_charges.count() != 1:
        raise ValidationError(
            "Expected excatly one original invoice charge. "
            "Review the ledger before cancelling this invoice."
        )

    original_charge = original_charges.get()

    if original_charge.amount != invoice.total_amount:
        raise ValidationError(
            "The original ledger charge does not match the "
            "invoice amount. Review the ledger before cancelling."
        )

    # preserve the original charge and record its reversal
    LedgerEntry.objects.create(
        ledger_account=invoice.ledger_account,
        invoice=invoice,
        source=None,
        entry_type=LedgerEntryType.CREDIT,
        category=LedgerEntryCategory.REVERSAL,
        amount=original_charge.amount,
        entry_date=cancellation_date,
        description=(
            f"Reversal of invoice {invoice.invoice_number} "
            f"following cancellation"
        ),
        created_by=cancelled_by,
    )

    # mark the invoice as cancelled.
    invoice.status = InvoiceStatus.CANCELLED
    invoice.save(update_fields=["status"])

    logger.info(
        "Invoice cancelled | Tenant Name=%s | invoice=%s | cancelled_by=%s",
        invoice.tenancy.tenant,
        invoice.id,
        cancelled_by.id,
    )

    logger.info(
        "======= Ending CANCEL invoice ======="
    )

    return invoice

@transaction.atomic
def delete_draft_invoice_service(*, invoice, deleted_by):
    """
    Delete a draft invoice only if it has no ledger entries.
    Issued and cancelled invoices must remain in the system
    """

    logger.info(
        "======= Deleting DRAFT invoice ======="
    )

    try:
        invoice = Invoice.objects.select_for_update().get(
            pk=invoice.pk
        )
    except Invoice.DoesNotExist:
        raise ValidationError("Invoice does not exist.")

    # Rule 1: Only draft invoices can be deleted.
    if invoice.status != InvoiceStatus.DRAFT:
        raise ValidationError(
            "Only draft invoices can be deleted."
            "Issued and cancelled invoices must be retained."
        )

    # Rule 2: Never delete an invoice that has ledger entries.
    if invoice.ledger_entries.exists():
        raise ValidationError(
            "This draft invoice has ledger entries. "
            "It cannot be deleted."
            "Review its financial records first."
        )

    invoice_id = invoice.id
    invoice_number = invoice.invoice_number

    invoice.delete()

    logger.info(
        "Draft invoice deleted |Tenant Name=%s | invoice_id=%s | "
        "invoice_number=%s | deleted_by=%s",
        invoice.tenancy.tenant,
        invoice_id,
        invoice_number,
        deleted_by.id,
    )

    logger.info(
            "======= Ending Delete invoice ======= "
        )