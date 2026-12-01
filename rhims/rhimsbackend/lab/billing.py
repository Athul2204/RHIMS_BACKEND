# lab/billing.py — Task 2: the ONE function that gives a lab request its bill.
"""
Every lab request raised for a patient (the lab page, the Orders tab, repeat/serial tests) gets exactly one
LabBill, linked to the patient's active stay when the branch runs its own lab (pharmacist.stay_lab.link_if_stay).
Calling it again for the same request returns the existing bill and creates nothing.
Walk-in requests keep their own routes in lab/views.py and do not use this.
"""
from django.db import IntegrityError, transaction

from lab.models import LabBill, calculate_lab_subtotal


def ensure_lab_bill(lab_request, user, notes='Auto-generated on lab request creation.'):
    """Return (bill, created). Idempotent: one request, one bill."""
    existing = LabBill.objects.filter(lab_request=lab_request).first()
    if existing is not None:
        return existing, False
    items = lab_request.items.select_related('test', 'ordered_as_group').all()
    try:
        with transaction.atomic():
            bill = LabBill.objects.create(
                lab_request=lab_request,
                patient=lab_request.patient,
                subtotal=calculate_lab_subtotal(items),
                discount=0,
                paid_amount=0,
                payment_method='NONE',
                billed_by=user,
                notes=notes,
            )
    except IntegrityError:                      # a concurrent caller made it first (OneToOne): use theirs
        return LabBill.objects.get(lab_request=lab_request), False
    from pharmacist.stay_lab import link_if_stay    # Stage 8 (D53): hospital-run lab + active stay -> billed to the stay
    link_if_stay(bill)
    return bill, True
