"""
Batch allocation for pharmacy bill medicine lines.

A doctor prescribes a MEDICINE and a quantity (e.g. 14 tablets) — never a batch. At billing the pharmacist (or the system,
on request) turns that into one or more bill lines, one per batch, because one batch may hold fewer than the quantity
(batch A has 7, so the other 7 come from batch B).

Usable stock of a batch = quantity − allocated_quantity (stock reserved for READY bills, D17) − what is already sitting on
this bill's own live lines for that batch (stock is only deducted when the bill is PAID, so two lines must not oversell).
"""
from django.db.models import Q, Sum
from django.utils import timezone

from .models import MedicineBatch, PharmacyBillMedicineItem


class AllocationError(Exception):
    def __init__(self, message, **extra):
        super().__init__(message)
        self.message = message
        self.extra = extra


def _usable_batches(medicine, branch, bill):
    """Sellable batches of `medicine`, earliest expiry first (FEFO), each annotated with `usable` stock."""
    today = timezone.localdate()
    batches = list(
        MedicineBatch.objects.select_for_update()
        .filter(medicine=medicine, medicine__branch=branch, status='ACTIVE', quantity__gt=0)
        .filter(Q(expiry_date__isnull=True) | Q(expiry_date__gt=today))
        .order_by('expiry_date', 'batch_id')          # NULL expiry sorts last on MySQL/SQLite ascending? see below
    )
    # Normalise: batches WITHOUT an expiry date go last, whatever the database does with NULL ordering.
    batches.sort(key=lambda b: (b.expiry_date is None, b.expiry_date or today, b.batch_id))
    on_bill = {
        r['batch_id']: r['q'] or 0
        for r in PharmacyBillMedicineItem.objects.filter(bill=bill, cancelled=False, batch__in=[b.pk for b in batches])
        .values('batch_id').annotate(q=Sum('quantity'))
    }
    for b in batches:
        b.usable = max(b.quantity - b.allocated_quantity - on_bill.get(b.pk, 0), 0)
    return [b for b in batches if b.usable > 0]


def plan_auto_allocation(medicine, quantity, branch, bill):
    """[(batch, qty), ...] covering `quantity`, oldest expiry first. Raises AllocationError if total stock is short."""
    batches = _usable_batches(medicine, branch, bill)
    total = sum(b.usable for b in batches)
    if total < quantity:
        raise AllocationError(
            f"Insufficient stock for '{medicine.name}'. Available across all batches: {total}, Requested: {quantity}",
            available_stock=total, requested_quantity=quantity)
    plan, left = [], quantity
    for b in batches:
        if left <= 0:
            break
        take = min(b.usable, left)
        plan.append((b, take))
        left -= take
    return plan


def plan_manual_allocation(allocations, branch, bill, medicine=None):
    """
    Validate a pharmacist-chosen split: [{'batch_id': .., 'quantity': ..}, ...]. Returns [(batch, qty), ...].
    Every batch must be sellable and have enough usable stock; all must be the same medicine.
    """
    wanted = {}
    for a in allocations:
        wanted[a['batch_id']] = wanted.get(a['batch_id'], 0) + a['quantity']
    batches = {b.pk: b for b in MedicineBatch.objects.select_for_update()
               .filter(pk__in=wanted, medicine__branch=branch).select_related('medicine')}
    today = timezone.localdate()
    meds = {b.medicine_id for b in batches.values()}
    if len(batches) != len(wanted):
        raise AllocationError('One or more batches were not found.')
    if len(meds) != 1 or (medicine is not None and meds != {medicine.pk}):
        raise AllocationError('All selected batches must belong to the same medicine.')
    on_bill = {
        r['batch_id']: r['q'] or 0
        for r in PharmacyBillMedicineItem.objects.filter(bill=bill, cancelled=False, batch__in=list(wanted))
        .values('batch_id').annotate(q=Sum('quantity'))
    }
    plan = []
    for bid, qty in wanted.items():
        b = batches[bid]
        if b.status != 'ACTIVE':
            raise AllocationError(f'Batch {b.batch_number} is not active.')
        if b.expiry_date and b.expiry_date <= today:
            raise AllocationError(f'Batch {b.batch_number} has expired ({b.expiry_date}).',
                                  batch_number=b.batch_number, expiry_date=str(b.expiry_date))
        usable = max(b.quantity - b.allocated_quantity - on_bill.get(bid, 0), 0)
        if usable < qty:
            raise AllocationError(
                f"Insufficient stock in batch {b.batch_number} of '{b.medicine.name}'. Available: {usable}, Requested: {qty}",
                available_stock=usable, requested_quantity=qty, batch_number=b.batch_number)
        plan.append((b, qty))
    return plan
