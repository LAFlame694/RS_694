from django.db.models import Q
from django.shortcuts import get_object_or_404

from tenants.models import Tenant, Tenancy
from accounts.choices import Role
from finance.models import (
    Payment, 
    LedgerEntry, 
    DepositAllocation, 
    CreditAllocation,
)

import logging

logger = logging.getLogger(__name__)

def get_payment_allocations(*, user, payment_id):

    pass

def get_payment_detail(*, user, payment_id):

    pass

def get_tenant_payment_history(*, user, tenant_id):

    pass