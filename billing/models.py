from django.db import models, transaction
from django.db.models import Q, F
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone
from multiselectfield import MultiSelectField
from decimal import Decimal, ROUND_HALF_UP

from properties.models import Unit, Property
from properties.choices import UnitType
from .choices import (
    MeterReadingStatus, 
    InvoiceStatus, 
    InvoiceCategory, 
    InvoicePaymentStatus,
    ReccuringChargeCategory
)
from tenants.models import Tenancy
from .utils import get_previous_month_period


class InvoiceLineItemQuerySet(models.QuerySet):

    def update(self, **kwargs):
        raise ValidationError(
            "Use invoice line item services to update line items."
        )

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError(
            "Bulk updates of invoice line items are not permitted."
        )

    def bulk_create(self, objs, **kwargs):
        raise ValidationError(
            "Use invoice line item services to create line items."
        )

    def delete(self):
        invoice_ids = self.order_by().values("invoice_id")

        protected_invoices_exist = Invoice.objects.filter(
            pk__in=invoice_ids
        ).exclude(
            status=InvoiceStatus.DRAFT
        ).exists()

        if protected_invoices_exist:
            raise ValidationError(
                "Line items belonging to issued or cancelled invoices "
                "cannot be deleted."
            )

        return super().delete()


InvoiceLineItemManager = models.Manager.from_queryset(
    InvoiceLineItemQuerySet
)


class InvoiceLineItem(models.Model):

    objects = InvoiceLineItemManager()

    invoice = models.ForeignKey(
        "Invoice",
        on_delete=models.CASCADE,
        related_name="line_items"
    )

    category = models.CharField(
        max_length=20,
        choices=InvoiceCategory.choices,
    )

    description = models.CharField(
        max_length=255
    )

    quantity = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        default=Decimal("1.000")
    )

    unit_price = models.DecimalField(
        max_digits=14,
        decimal_places=2,
    )

    amount = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        editable=False,
        default=Decimal("0.00")
    )

    recurring_charge = models.ForeignKey(
        "RecurringCharge",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]

        constraints = [
            models.CheckConstraint(
                condition=Q(quantity__gt=0),
                name="invoice_item_quantity_positive"
            ),

            models.CheckConstraint(
                condition=Q(unit_price__gte=0),
                name="invoice_item_unit_price_non_negative"
            ),

            models.CheckConstraint(
                condition=Q(amount__gt=0),
                name="invoice_item_amount_positive"
            ),

            models.UniqueConstraint(
                fields=["invoice", "recurring_charge"],
                condition=Q(recurring_charge__isnull=False),
                name="unique_recurring_charge_per_invoice"
            )
        ]

    
    def clean(self):
        super().clean()

        if self.quantity is not None and self.quantity <= 0:
            raise ValidationError({
                "quantity": "Quantity must be greater than zero."
            })

        if self.unit_price is not None and self.unit_price < 0:
            raise ValidationError({
                "unit_price": "Unit price cannot be negative."
            })

    def save(self, *args, **kwargs):

        using = kwargs.get("using") or self._state.db or "default"

        with transaction.atomic(using=using):

            # Prevent moving an existing line item to another invoice.
            if self.pk:
                old_invoice_id = (
                    type(self).objects.using(using)
                    .filter(pk=self.pk)
                    .values_list("invoice_id", flat=True)
                    .first()
                )

                if (
                    old_invoice_id is not None
                    and old_invoice_id != self.invoice_id
                ):
                    raise ValidationError(
                        "A line item cannot be moved to another invoice."
                    )

            # Lock and retrieve the parent invoice.
            parent_invoice = (
                Invoice.objects.using(using)
                .select_for_update()
                .filter(pk=self.invoice_id)
                .first()
            )

            if parent_invoice is None:
                raise ValidationError("The parent invoice does not exist.")

            if parent_invoice.status != InvoiceStatus.DRAFT:
                raise ValidationError(
                    "Line items can only be created or modified "
                    "on draft invoices."
                )

            # Validate required values.
            if self.quantity is None or self.unit_price is None:
                raise ValidationError(
                    "Quantity and unit price are required."
                )

            # Calculate the line item amount.
            calculated_amount = (
                self.quantity * self.unit_price
            ).quantize(
                Decimal("0.01"),
                rounding=ROUND_HALF_UP
            )

            if calculated_amount <= Decimal("0.00"):
                raise ValidationError(
                    "Line item amount must be greater than zero."
                )

            self.amount = calculated_amount

            # Ensure amount is included in partial updates.
            update_fields = kwargs.get("update_fields")

            if update_fields is not None:
                kwargs["update_fields"] = (
                    set(update_fields) | {"amount"}
                )

            super().save(*args, **kwargs)

    
    def delete(self, *args, **kwargs):

        using = kwargs.get("using") or self._state.db or "default"

        with transaction.atomic(using=using):

            parent_invoice = (
                Invoice.objects.using(using)
                .select_for_update()
                .filter(pk=self.invoice_id)
                .first()
            )

            if parent_invoice is None:
                raise ValidationError("The parent invoice does not exist.")

            if parent_invoice.status != InvoiceStatus.DRAFT:
                raise ValidationError(
                    "Line items belonging to issued or cancelled "
                    "invoices cannot be deleted."
                )

            return super().delete(*args, **kwargs)


    def __str__(self):
        return (
            f"{self.description} - "
            f"{self.amount} "
            f"(Invoice {self.invoice.invoice_number})"
        )

# Create your models here.
class InvoiceSequence(models.Model):
    year = models.IntegerField(unique=True)
    last_number = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    def __str__(self):
        return f"{self.year} - {self.last_number}"

class Invoice(models.Model):

    tenancy = models.ForeignKey(
        Tenancy,
        on_delete=models.PROTECT,
        related_name="invoices"
    )

    ledger_account = models.ForeignKey(
        "finance.LedgerAccount",
        on_delete=models.PROTECT,
        related_name="invoices"
    )

    invoice_number = models.CharField(max_length=50, unique=True, blank=True)
    issue_date = models.DateField(default=timezone.now)
    due_date = models.DateField()
    billing_period_start = models.DateField(null=True, blank=True)
    billing_period_end = models.DateField(null=True, blank=True)

    total_amount = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0
    )

    amount_paid = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0
    )

    status = models.CharField(
        max_length=20,
        choices=InvoiceStatus.choices,
        default=InvoiceStatus.DRAFT
    )

    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_invoices"
    )

    class Meta:
        ordering = ["-issue_date"]
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "ledger_account",
                    "billing_period_start",
                    "billing_period_end"
                ],
                condition=~models.Q(
                    status=InvoiceStatus.CANCELLED
                ),
                name="unique_active_invoice_per_period",
            )
        ]

    @property
    def outstanding_balance(self):
        return self.total_amount - self.amount_paid

    @property
    def payment_status(self):
        if self.status in {
            InvoiceStatus.DRAFT,
            InvoiceStatus.CANCELLED
        }:
            return None

        if self.amount_paid == 0:
            return InvoicePaymentStatus.UNPAID

        if self.amount_paid < self.total_amount:
            return InvoicePaymentStatus.PARTIAL

        return InvoicePaymentStatus.PAID

    @property
    def payment_status_display(self):
        if self.payment_status is None:
            return "—"

        return self.payment_status.label

    @property
    def is_overdue(self):
        return (
            self.status == InvoiceStatus.ISSUED
            and self.due_date < timezone.localdate()
            and self.outstanding_balance > 0
        )

    # safe invoice generator
    def generate_invoice_number(self):
        year = timezone.now().year

        with transaction.atomic():
            sequence, created, = InvoiceSequence.objects.select_for_update().get_or_create(
                year=year
            )
            sequence.last_number += 1
            sequence.save()

            number = sequence.last_number

        return f"INV-{year}-{number:04d}"
    
    # auto generate when saving
    def save(self, *args, **kwargs):
        if not self.invoice_number:
            self.invoice_number = self.generate_invoice_number()

        super().save(*args, **kwargs)
    
    def is_system_generated(self):
        return self.created_by.role == "SYSTEM"
     
    is_system_generated.boolean = True
    is_system_generated.short_description = "Auto Generated"
    
    def __str__(self):
        return f"Invoice {self.invoice_number} - {self.tenancy}"

class Meter(models.Model):
    class MeterType(models.TextChoices):
        WATER = "WATER", "Water"
        ELECTRICITY = "ELECTRICITY", "Electricity"
        GAS = "GAS", "Gas"

    unit = models.ForeignKey(
        Unit,
        on_delete=models.PROTECT,
        related_name="meters"
    )
    meter_type = models.CharField(max_length=20, choices=MeterType.choices)
    meter_number = models.CharField(max_length=100)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["meter_number"],
                name="unique_meter_number"
            )
        ]
        ordering = ["meter_type"]

    def __str__(self):
        return f"{self.unit} - {self.meter_type} ({self.meter_number})"

class MeterReading(models.Model):
    meter = models.ForeignKey(
        Meter,
        on_delete=models.PROTECT,
        related_name="readings"
    )
    reading_date = models.DateField()
    previous_reading = models.DecimalField(max_digits=12, decimal_places=3)
    current_reading = models.DecimalField(max_digits=12, decimal_places=3)
    consumption = models.DecimalField(
        max_digits=12, 
        decimal_places=3,
        editable=False
    )
    rate_per_unit = models.DecimalField(max_digits=20, decimal_places=3)
    amount = models.DecimalField(
        max_digits=20, 
        decimal_places=2,
        editable=False
    )
    billing_period_start = models.DateField(null=True, blank=True)
    billing_period_end = models.DateField(null=True, blank=True)
    status = models.CharField(
        max_length=20,
        choices=MeterReadingStatus.choices,
        default=MeterReadingStatus.PENDING
    )
    invoice = models.OneToOneField(
        Invoice,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="meter_reading"
    )
    billed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="billed_meter_readings"
    )
    billed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_meter_readings"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["meter", "reading_date"],
                name="unique_meter_reading_per_day"
            ),
            models.UniqueConstraint(
                fields=["meter", "billing_period_start"],
                name="unique_meter_reading_per_month"
            )
        ]

        ordering = ["-reading_date"]
    
    def clean(self):
        if self.current_reading < self.previous_reading:
            raise ValidationError("Current reading cannot be less than previous reading.")
        
        # get last reading for this meter
        last_reading = (
            MeterReading.objects
            .filter(meter=self.meter)
            .exclude(pk=self.pk)
            .order_by('-reading_date')
            .first()
        )

        if last_reading:
            # enforce continuity
            if self.previous_reading != last_reading.current_reading:
                raise ValidationError(
                    f"Previous reading must be {last_reading.current_reading} "
                    f"(last recorded value for this meter)."
                )
            
            # enforce chronological order
            if self.reading_date <= last_reading.reading_date:
                raise ValidationError(
                    "Reading date must be after the last recorded reading date."
                )
        
        return super().clean()
    
    def save(self, *args, **kwargs):

        # detect updates
        if self.pk:
            old = MeterReading.objects.get(pk=self.pk)

            # block edits after BILLED
            if old.status == "BILLED":
                # allow only safe updates
                if (
                    self.current_reading != old.current_reading or
                    self.previous_reading != old.previous_reading or
                    self.rate_per_unit != old.rate_per_unit or
                    self.reading_date != old.reading_date
                ):
                    raise ValidationError("Cannot modify a billed reading")
        
        # always recalculate
        self.consumption = self.current_reading - self.previous_reading
        raw_amount = self.consumption * self.rate_per_unit
        self.amount = raw_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        # assign billing period if not set
        if not self.billing_period_start or not self.billing_period_end:
            start, end = get_previous_month_period(self.reading_date)
            self.billing_period_start = start
            self.billing_period_end = end

        # run model validation
        self.full_clean()

        super().save(*args, **kwargs)
    
    def can_be_billed(self):
        return self.status == MeterReadingStatus.PENDING and self.invoice is None
    
    def __str__(self):
        return f"{self.meter} - {self.reading_date}"
 
class RecurringCharge(models.Model):

    class Scope(models.TextChoices):
        PROPERTY = "PROPERTY", "Property-specific"
        PORTFOLIO = "PORTFOLIO", "Portfolio-wide"

    class TargetingMethod(models.TextChoices):
        ALL_OCCUPIED = "ALL_OCCUPIED", "All occupied units"
        UNIT_TYPES = "UNIT_TYPES", "Selected unit types"
        INDIVIDUAL_UNITS = "INDIVIDUAL_UNITS", "Selected individual units"

    class PricingMethod(models.TextChoices):
        FIXED = "FIXED", "Fixed amount"
        PER_UNIT_TYPE = "PER_UNIT_TYPE", "Amount per unit type"

    class Frequency(models.TextChoices):
        MONTHLY = "MONTHLY", "Monthly"

    landlord = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="recurring_charges",
    )

    scope = models.CharField(
        max_length=20,
        choices=Scope.choices,
        default=Scope.PROPERTY,
    )

    property = models.ForeignKey(
        Property,
        on_delete=models.PROTECT,
        related_name="recurring_charges",
        null=True,
        blank=True,
    )

    targeting_method = models.CharField(
        max_length=20,
        choices=TargetingMethod.choices,
    )

    applies_to_unit_types = MultiSelectField(
        choices=UnitType.choices,
        blank=True,
        help_text="Select applicable unit types.",
    )

    selected_units = models.ManyToManyField(
        Unit,
        related_name="recurring_charges",
        blank=True,
    )

    pricing_method = models.CharField(
        max_length=20,
        choices=PricingMethod.choices,
    )

    category = models.CharField(
        choices=ReccuringChargeCategory.choices,
        max_length=20,
    )

    amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
    )

    frequency = models.CharField(
        max_length=20,
        choices=Frequency.choices,
        default=Frequency.MONTHLY,
    )

    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True)

    day_of_month = models.PositiveSmallIntegerField(
        help_text="Day of month to generate charge (1-31)."
    )

    last_generated_date = models.DateField(
        null=True,
        blank=True,
        help_text="Date this charge was most recently generated successfully.",
    )

    is_active = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_recurring_charges",
    )

    class Meta:
        ordering = ["-start_date"]

    def clean(self):
        super().clean()

        errors = {}

        # Validate day of month.
        if self.day_of_month is not None:
            if not 1 <= self.day_of_month <= 31:
                errors["day_of_month"] = (
                    "Day of month must be between 1 and 31."
                )

        # Validate date range.
        if (
            self.start_date
            and self.end_date
            and self.end_date < self.start_date
        ):
            errors["end_date"] = (
                "End date cannot be before start date."
            )

        # Validate property and portfolio scope.
        if self.scope == self.Scope.PROPERTY:
            if not self.property:
                errors["property"] = (
                    "A property must be selected for property-specific charges."
                )
            elif (
                self.landlord_id
                and self.property.landlord_id != self.landlord_id
            ):
                errors["property"] = (
                    "The selected property does not belong to this landlord."
                )

        elif self.scope == self.Scope.PORTFOLIO:
            if self.property:
                errors["property"] = (
                    "Portfolio-wide charges must not be assigned to one property."
                )

        # Validate targeting configuration.
        if self.targeting_method == self.TargetingMethod.ALL_OCCUPIED:
            if self.applies_to_unit_types:
                errors["applies_to_unit_types"] = (
                    "Unit types should not be selected when targeting all occupied units."
                )

        elif self.targeting_method == self.TargetingMethod.UNIT_TYPES:
            if not self.applies_to_unit_types:
                errors["applies_to_unit_types"] = (
                    "Select at least one unit type."
                )

        elif self.targeting_method == self.TargetingMethod.INDIVIDUAL_UNITS:
            if self.applies_to_unit_types:
                errors["applies_to_unit_types"] = (
                    "Unit types should not be selected when targeting individual units."
                )

        # Validate pricing configuration.
        if self.pricing_method == self.PricingMethod.FIXED:
            if self.amount is None or self.amount <= 0:
                errors["amount"] = (
                    "A fixed amount greater than zero is required."
                )

        elif self.pricing_method == self.PricingMethod.PER_UNIT_TYPE:
            if self.amount is not None:
                errors["amount"] = (
                    "Leave amount empty when using per-unit-type pricing."
                )

        # Validate selected units after the charge has been saved.
        if (
            self.pk
            and self.targeting_method == self.TargetingMethod.INDIVIDUAL_UNITS
        ):
            if not self.selected_units.exists():
                errors["selected_units"] = (
                    "Select at least one individual unit."
                )

            else:
                units = self.selected_units.select_related(
                    "property"
                )

                for unit in units:
                    if not unit.is_active:
                        errors["selected_units"] = (
                            "Inactive units cannot be selected."
                        )
                        break

                    if self.scope == self.Scope.PROPERTY:
                        if unit.property_id != self.property_id:
                            errors["selected_units"] = (
                                "All selected units must belong to the selected property."
                            )
                            break

                    elif self.scope == self.Scope.PORTFOLIO:
                        if unit.property.landlord_id != self.landlord_id:
                            errors["selected_units"] = (
                                "All selected units must belong to this landlord's portfolio."
                            )
                            break

        elif (
            self.pk
            and self.targeting_method != self.TargetingMethod.INDIVIDUAL_UNITS
            and self.selected_units.exists()
        ):
            errors["selected_units"] = (
                "Selected units should only be used with individual-unit targeting."
            )

        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f"{self.category} - {self.get_scope_display()}"

class RecurringChargeUnitTypePrice(models.Model):

    recurring_charge = models.ForeignKey(
        "RecurringCharge",
        on_delete=models.CASCADE,
        related_name="unit_type_prices"
    )

    unit_type = models.CharField(
        max_length=50,
        choices=UnitType.choices
    )

    amount = models.DecimalField(
        max_digits=12,
        decimal_places=2
    )

    class Meta:
        ordering = ["unit_type"]

        constraints = [
            models.UniqueConstraint(
                fields=["recurring_charge", "unit_type"],
                name="unique_unit_type_price_per_charge"
            ),
            models.CheckConstraint(
                condition=Q(amount__gt=0),
                name="recurring_unit_type_price_positive"
            ),
        ]

    def clean(self):
        super().clean()

        errors = {}

        if self.amount is not None and self.amount <= 0:
            errors["amount"] = "Amount must be greater than zero."

        if self.recurring_charge_id:
            charge = self.recurring_charge

            if charge.pricing_method != charge.PricingMethod.PER_UNIT_TYPE:
                errors["recurring_charge"] = (
                    "Unit type prices can only be added to charges "
                    "using per-unit-type pricing."
                )

            if self.unit_type and (
                self.unit_type not in charge.applies_to_unit_types
            ):
                errors["unit_type"] = (
                    "This unit type is not included in the recurring charge."
                )

        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return (
            f"{self.recurring_charge.category} - "
            f"{self.get_unit_type_display()} - "
            f"{self.amount}"
        )

class RecurringChargeGeneration(models.Model):

    recurring_charge = models.ForeignKey(
        "RecurringCharge",
        on_delete=models.PROTECT,
        related_name="generations",
    )

    tenancy = models.ForeignKey(
        "tenants.Tenancy",
        on_delete=models.PROTECT,
        related_name="recurring_charge_generations",
    )

    invoice_line_item = models.OneToOneField(
        "InvoiceLineItem",
        on_delete=models.PROTECT,
        related_name="recurring_charge_generation",
    )

    billing_period_start = models.DateField()
    billing_period_end = models.DateField()

    generated_at = models.DateTimeField(
        default=timezone.now,
        editable=False,
    )

    class Meta:
        ordering = ["-generated_at"]

        constraints = [
            models.UniqueConstraint(
                fields=[
                    "recurring_charge",
                    "tenancy",
                    "billing_period_start",
                    "billing_period_end",
                ],
                name="unique_recurring_charge_generation",
            ),
            models.CheckConstraint(
                condition=Q(
                    billing_period_start__lte=models.F(
                        "billing_period_end"
                    )
                ),
                name="recurring_generation_valid_period",
            ),
        ]

    def clean(self):
        super().clean()

        errors = {}

        if (
            self.billing_period_start
            and self.billing_period_end
            and self.billing_period_start > self.billing_period_end
        ):
            errors["billing_period_end"] = (
                "Billing period end cannot be before its start."
            )

        if self.invoice_line_item_id and self.tenancy_id:
            line_item = self.invoice_line_item
            invoice = line_item.invoice

            if line_item.recurring_charge_id != self.recurring_charge_id:
                errors["invoice_line_item"] = (
                    "The invoice line item must belong to this recurring charge."
                )

            if invoice.tenancy_id != self.tenancy_id:
                errors["invoice_line_item"] = (
                    "The invoice must belong to the selected tenancy."
                )

            if invoice.status != invoice.Status.ISSUED:
                errors["invoice_line_item"] = (
                    "A generation record can only reference an issued invoice."
                )

            if (
                invoice.billing_period_start != self.billing_period_start
                or invoice.billing_period_end != self.billing_period_end
            ):
                errors["invoice_line_item"] = (
                    "The invoice billing period must match the generation period."
                )

        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return (
            f"{self.recurring_charge.category} - "
            f"Tenancy {self.tenancy_id} - "
            f"{self.billing_period_start} to {self.billing_period_end}"
        )

class RecurringChargeBillingRun(models.Model):

    class Status(models.TextChoices):
        RUNNING = "RUNNING", "Running"
        COMPLETED = "COMPLETED", "Completed"
        COMPLETED_WITH_ERRORS = "COMPLETED_WITH_ERRORS", "Completed with errors"
        FAILED = "FAILED", "Failed"

    landlord = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="recurring_charge_billing_runs",
    )

    billing_period_start = models.DateField()
    billing_period_end = models.DateField()

    status = models.CharField(
        max_length=30,
        choices=Status.choices,
        default=Status.RUNNING,
    )

    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="started_recurring_charge_billing_runs",
    )

    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)

    # Number of invoice groups evaluated during this run.
    # Includes successful, skipped and failed groups.
    groups_processed = models.PositiveIntegerField(default=0)

    # Number of invoices successfully created and issued.
    invoices_created = models.PositiveIntegerField(default=0)

    # Number of recurring charge line items successfully generated.
    charges_generated = models.PositiveIntegerField(default=0)

    groups_skipped = models.PositiveIntegerField(default=0)
    groups_failed = models.PositiveIntegerField(default=0)

    error_summary = models.TextField(
        blank=True,
        help_text="Optional summary of errors encountered during this run.",
    )

    class Meta:
        ordering = ["-started_at"]

        constraints = [
            models.CheckConstraint(
                condition=Q(
                    billing_period_start__lte=F("billing_period_end")
                ),
                name="billing_run_valid_period",
            ),
            models.CheckConstraint(
                condition=(
                    Q(finished_at__isnull=True)
                    | Q(finished_at__gte=F("started_at"))
                ),
                name="billing_run_valid_finish_time",
            ),
        ]

        indexes = [
            models.Index(
                fields=["landlord", "billing_period_start"],
                name="billing_run_period_idx",
            ),
            models.Index(
                fields=["status", "started_at"],
                name="billing_run_status_started_idx",
            ),
        ]

    def clean(self):
        super().clean()

        errors = {}

        if (
            self.billing_period_start
            and self.billing_period_end
            and self.billing_period_end < self.billing_period_start
        ):
            errors["billing_period_end"] = (
                "Billing period end cannot be before its start."
            )

        if self.finished_at and self.started_at:
            if self.finished_at < self.started_at:
                errors["finished_at"] = (
                    "Finish time cannot be before start time."
                )

        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return (
            f"{self.landlord} - "
            f"{self.billing_period_start} to "
            f"{self.billing_period_end} - "
            f"{self.get_status_display()}"
        )