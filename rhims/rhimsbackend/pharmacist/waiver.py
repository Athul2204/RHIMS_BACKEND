# pharmacist/waiver.py — Stage 8: manager waiver of a pending amount at discharge (D14/D21).
"""
THE RULES
  * A DOCTOR, PHARMACIST or RECEPTIONIST asks (amount, reason category, written reason). ONLY a manager approves or rejects,
    and nobody decides their own request.
  * Only while a discharge is INITIATED, and never for more than the pending balance (a paid amount can never be waived).
  * Approval CANCELS the amount: it is applied oldest bill first as WaiverBill rows. The bills and all their items stay on record
    (shown as "Cancelled by manager"); payments.paid_amount counts the waived part as covered, so the EXISTING sync_state()
    settles the bill. A waiver is NOT money received: it is never in cash_net, deposits or revenue (H5).
  * A prescribed-medicines bill is dispensed when it becomes settled (existing finalize_dispense, untouched). So it is only
    covered when the manager ticks "release the medicines" at approval — a deliberate, recorded decision.
  * Approved waivers are never reversed here; a waived bill cannot be cancelled / refunded (payments._refundable_check).
"""
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from clinical.services import ClinicalError
from pharmacist import clearance, payments as pay
from pharmacist.models import NURSE_BILL_KINDS, WaiverBill, WaiverRequest

ZERO = pay.ZERO
CATEGORIES = dict(WaiverRequest.CATEGORY_CHOICES)


def _q(v):
    return Decimal(str(v or 0)).quantize(Decimal('0.01'))


def _text(v, field, limit, required=True):
    v = (v or '').strip()
    if required and not v:
        raise ClinicalError(f"{field} is required.", 'invalid')
    return v[:limit]


def _open_discharge(consultation):
    from doctor.models import DischargeRequest
    return DischargeRequest.objects.filter(consultation=consultation, status='INITIATED').select_related('stay').first()


@transaction.atomic
def request_waiver(user, role, consultation, amount, category, reason):
    dr = _open_discharge(consultation)
    if dr is None:
        raise ClinicalError("A waiver can only be requested while a discharge is in progress.", 'no_discharge', 409)
    try:
        amount = _q(amount)
    except Exception:
        raise ClinicalError("Enter a valid amount.", 'invalid')
    if amount <= 0:
        raise ClinicalError("The waiver amount must be more than zero.", 'invalid')
    if category not in CATEGORIES:
        raise ClinicalError("Choose a reason category.", 'invalid')
    reason = _text(reason, 'A reason', 500)
    gate = clearance.run(consultation)
    pending = gate['pending_total']
    if amount > pending:
        raise ClinicalError(f"The waiver (₹{amount}) is more than what is pending (₹{pending}). A paid amount cannot be waived.", 'over_pending', 409)
    if WaiverRequest.objects.select_for_update().filter(consultation=consultation, status='REQUESTED').exists():
        raise ClinicalError("A waiver request for this patient is already waiting for the manager.", 'duplicate_request', 409)
    req = WaiverRequest.objects.create(
        branch=consultation.patient.branch, consultation=consultation, stay=dr.stay, patient=consultation.patient, amount=amount,
        category=category, reason=reason, requested_by=user, requested_role=role or '')
    pay._audit(user, 'CREATE', req, f"Waiver requested for {consultation.patient}",
               f"₹{amount} ({CATEGORIES[category]}); {reason}; requested by {pay._who(user)} ({role})", req.branch)
    return req


def _plan(consultation, amount, release_medicines):
    """Oldest issued bill first, never more than each bill's open balance."""
    plan, left = [], amount
    for b in clearance.pharmacy_bills(consultation):
        if left <= 0:
            break
        if b.bill_status != 'COMPLETED':
            continue                                   # not issued (or already paid / cancelled): nothing to waive
        if b.bill_kind not in NURSE_BILL_KINDS and not release_medicines:
            continue                                   # medicines are only released by an explicit manager decision
        due = pay.balance(b)
        if due <= 0:
            continue
        take = min(due, left)
        plan.append((b, take))
        left -= take
    return plan


@transaction.atomic
def approve(user, request_id, release_medicines=False, note=''):
    req = WaiverRequest.objects.select_for_update().select_related('consultation__patient__branch').filter(pk=request_id).first()
    if req is None:
        raise ClinicalError("Request not found.", 'not_found', 404)
    if req.status != 'REQUESTED':
        raise ClinicalError(f"This request is already {req.status.lower()}.", 'decided', 409)
    if req.requested_by_id == user.pk:
        raise ClinicalError("You cannot approve your own waiver request.", 'self_approval', 403)
    if _open_discharge(req.consultation) is None:
        raise ClinicalError("This discharge is no longer in progress.", 'no_discharge', 409)
    plan = _plan(req.consultation, req.amount, bool(release_medicines))
    total = sum((t for _, t in plan), ZERO)
    if total <= 0:
        raise ClinicalError("There is nothing left to waive — the bills were paid, or only the medicines bill is pending and "
                            "\"release the medicines\" is not ticked.", 'nothing_to_cover', 409)
    from pharmacist.models import PharmacyBill
    for b, take in plan:
        PharmacyBill.objects.select_for_update().filter(pk=b.pk).first()
        WaiverBill.objects.create(waiver=req, bill=b, amount=take)
    req.status, req.decided_by, req.decided_at, req.decision_note = 'APPROVED', user, timezone.now(), _text(note, 'Note', 300, False)
    req.release_medicines, req.amount_waived = bool(release_medicines), total
    req.save()
    for b, _ in plan:
        pay.sync_state(b, user)                         # existing rule: covered -> PAID -> (released medicines bill) finalize_dispense once
    pay._audit(user, 'UPDATE', req, f"Waiver approved for {req.patient}",
               f"₹{total} of ₹{req.amount} cancelled on {', '.join(b.bill_number for b, _ in plan)} ({CATEGORIES[req.category]}); "
               f"requested by {pay._who(req.requested_by)}; approved by {pay._who(user)}; medicines released: {bool(release_medicines)}; {req.decision_note}",
               req.branch)
    return req


@transaction.atomic
def reject(user, request_id, note=''):
    req = WaiverRequest.objects.select_for_update().filter(pk=request_id).first()
    if req is None:
        raise ClinicalError("Request not found.", 'not_found', 404)
    if req.status != 'REQUESTED':
        raise ClinicalError(f"This request is already {req.status.lower()}.", 'decided', 409)
    if req.requested_by_id == user.pk:
        raise ClinicalError("You cannot decide your own waiver request.", 'self_approval', 403)
    req.status, req.decided_by, req.decided_at, req.decision_note = 'REJECTED', user, timezone.now(), _text(note, 'Note', 300, False)
    req.save()
    pay._audit(user, 'UPDATE', req, f"Waiver rejected for {req.patient}",
               f"requested by {pay._who(req.requested_by)}; rejected by {pay._who(user)}; {req.decision_note}", req.branch)
    return req


def _links(req):
    """The waiver's bill links. A list view prefetches them (Stage 9, one query for all rows); a single row reads them here as before."""
    if 'waiver_bills' in getattr(req, '_prefetched_objects_cache', {}):
        return req.waiver_bills.all()
    return req.waiver_bills.select_related('bill')


def row(req):
    """JSON for lists (manager approvals, discharge tab)."""
    return {
        'request_id': req.pk, 'status': req.status, 'consultation_id': req.consultation_id, 'stay_id': req.stay_id,
        'patient_name': f"{req.patient.first_name} {req.patient.last_name}".strip(), 'mrd_number': req.patient.mrd_number or '',
        'stay_number': req.stay.stay_number if req.stay_id else '',
        'amount': str(_q(req.amount)), 'amount_waived': str(_q(req.amount_waived)),
        'category': req.category, 'category_label': CATEGORIES.get(req.category, req.category), 'reason': req.reason,
        'requested_by': pay._who(req.requested_by), 'requested_role': req.requested_role, 'requested_at': req.requested_at.isoformat(),
        'decided_by': pay._who(req.decided_by) if req.decided_by_id else None,
        'decided_at': req.decided_at.isoformat() if req.decided_at else None, 'decision_note': req.decision_note,
        'release_medicines': req.release_medicines,
        'bills': [{'bill_number': w.bill.bill_number, 'amount': str(_q(w.amount))} for w in _links(req)],
    }


def waiver_info(bill):
    """For bill rows / prints: None, or {'amount', 'by'} — the "Cancelled by manager" marker. The bill and items stay as they were."""
    links = list(WaiverBill.objects.filter(bill=bill, waiver__status='APPROVED').select_related('waiver__decided_by'))
    if not links:
        return None
    return {'amount': str(_q(sum((w.amount for w in links), ZERO))), 'by': pay._who(links[-1].waiver.decided_by)}
