from django.contrib import admin
from .models import (
    Invoice, 
    Meter, 
    MeterReading, 
    RecurringCharge, 
    InvoiceSequence,
    InvoiceLineItem,
    RecurringChargeUnitTypePrice,
    RecurringChargeGeneration,
    RecurringChargeBillingRun
)
from core.admin_mixins import LandlordFilteredAdmin

# Register your models here.
@admin.register(InvoiceLineItem)
class InvoiceLineItemAdmin(LandlordFilteredAdmin):
    landlord_lookup = "invoice__tenancy__unit__property__landlord"

    list_display = (
        "invoice",
        "description",
        "category",
        "quantity",
        "unit_price",
        "amount",
        "recurring_charge",
        "created_at",
    )
    list_filter = ("category",)

@admin.register(Invoice)
class InvoiceAdmin(LandlordFilteredAdmin):
    
    landlord_lookup = "tenancy__unit__property__landlord"

    list_display = (
        "invoice_number",
        "tenancy",
        "total_amount",
        "amount_paid",
        "status",
        "issue_date",
        "created_by",
        "is_system_generated",
    )
    list_filter = ("created_by__role",)

@admin.register(Meter)
class MeterAdmin(LandlordFilteredAdmin):

    landlord_lookup = "unit__property__landlord"

    list_display = (
        "meter_number",
        "meter_type",
        "unit",
        "is_active",
        "created_at"
    )
    list_filter = ("meter_type", "is_active")
    search_fields = ("meter_number",)

@admin.register(MeterReading)
class MeterReadingAdmin(LandlordFilteredAdmin):

    landlord_lookup = "meter__unit__property__landlord"

    list_display = (
        "meter",
        "reading_date",
        "previous_reading",
        "current_reading",
        "consumption",
        "amount",
        "status",
    )
    list_filter = ("status", "reading_date")
    search_fields = ("meter__meter_number",)


@admin.register(RecurringCharge)
class RecurringChargeAdmin(LandlordFilteredAdmin):

    landlord_lookup = "landlord"

    list_display = (
        "landlord",
        "scope",
        "property",
        "targeting_method",
        "applies_to_unit_types",
        "display_selected_units",
        "pricing_method",
        "category",
        "amount",
        "frequency",
        "start_date",
        "end_date",
        "day_of_month",
        "last_generated_date",
        "is_active",
        "created_at",
        "created_by",
    )

    list_filter = (
        "scope",
        "targeting_method",
        "pricing_method",
        "category",
        "is_active",
    )

    search_fields = (
        "landlord__username",
        "property__name",
        "category",
    )

    @admin.display(description="Selected units")
    def display_selected_units(self, obj):
        units = obj.selected_units.all()

        if not units.exists():
            return "-"

        return ", ".join(
            str(unit) for unit in units
        )


@admin.register(RecurringChargeUnitTypePrice)
class RecurringChargeUnitTypePriceAdmin(LandlordFilteredAdmin):

    landlord_lookup = "recurring_charge__landlord"

    list_display = (
        "recurring_charge",
        "unit_type",
        "amount",
    )

    list_filter = (
        "unit_type",
    )

    search_fields = (
        "recurring_charge__category",
        "recurring_charge__landlord__username",
    )


@admin.register(RecurringChargeGeneration)
class RecurringChargeGenerationAdmin(LandlordFilteredAdmin):

    landlord_lookup = "recurring_charge__landlord"

    list_display = (
        "recurring_charge",
        "tenancy",
        "invoice_line_item",
        "billing_period_start",
        "billing_period_end",
        "generated_at",
    )

    list_filter = (
        "billing_period_start",
        "billing_period_end",
    )

    search_fields = (
        "recurring_charge__category",
        "tenancy__id",
    )

    readonly_fields = (
        "recurring_charge",
        "tenancy",
        "invoice_line_item",
        "billing_period_start",
        "billing_period_end",
        "generated_at",
    )


@admin.register(RecurringChargeBillingRun)
class RecurringChargeBillingRunAdmin(LandlordFilteredAdmin):

    landlord_lookup = "landlord"

    list_display = (
        "landlord",
        "billing_period_start",
        "billing_period_end",
        "status",
        "groups_processed",
        "invoices_created",
        "charges_generated",
        "groups_skipped",
        "groups_failed",
        "started_at",
        "finished_at",
        "started_by",
    )

    list_filter = (
        "status",
        "billing_period_start",
        "started_at",
    )

    search_fields = (
        "landlord__username",
    )

    readonly_fields = (
        "landlord",
        "billing_period_start",
        "billing_period_end",
        "status",
        "started_by",
        "started_at",
        "finished_at",
        "groups_processed",
        "invoices_created",
        "charges_generated",
        "groups_skipped",
        "groups_failed",
        "error_summary",
    )


# only system_admin should see this model
@admin.register(InvoiceSequence)
class InvoiceSequenceAdmin(admin.ModelAdmin):

    list_display = ("year", "last_number", "created_at")

    def has_module_permission(self, request):
        if not request.user.is_authenticated:
            return False
        
        return request.user.role == "SYSTEM_ADMIN"