# reception/change_due.py — Stage 6C: change due (excess CASH) — remember it, then return it or use it later.
"""
INTERNAL ONLY (R15). Nothing in this module may reach a printable or patient-facing payload.

  * Only the BILL amount is ever applied to a bill / the payment ledger. The excess is a separate ChangeDue row,
    created in the SAME transaction as the payment (the caller's atomic block).
  * CASH only (D39): UPI / CARD must equal the amount.
  * Settlement: RETURNED (cash handed back), ADJUSTED (used against a later pharmacy bill, a deposit, or a reception bill —
    no cash moves), WRITTEN_OFF (manager only, reason required). Every step locks the row, is retry-safe (client_key),
    is audited and can never go beyond the remaining amount.
  * A change due never blocks billing or discharge (D40).
"""
import logging
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from administration.audit import log_audit
from authentication.permissions import _get_role
from clinical.services import ClinicalError
from reception.models import ChangeDue, ChangeDueAdjustment, ChangeDueSettlement

logger = logging.getLogger(__name__)
ZERO = Decimal('0.00')
CENT = Decimal('0.01')
ADJUST_SOURCE = 'CHANGE_DUE_ADJUSTMENT'


def _d(v):
    return Decimal(str(v if v is not None else 0))


def _money(v, what='Amount'):
    try:
        a = _d(v)
    except (InvalidOperation, ValueError):
        raise ClinicalError(f"{what} is not a valid number.", 'invalid')
    if a != a.quantize(CENT) or a <= 0:
        raise ClinicalError(f"{what} must be more than 0 with at most 2 decimal places.", 'invalid')
    return a


def _who(user):
    return getattr(user, 'username', None) or 'system'


def _audit(user, action, obj, label, extra, branch):
    log_audit(user, 'Reception', action, obj, label=label, extra=extra, branch=branch)


def row(cd):
    """On-screen dict. Used ONLY by the change-due endpoints and payment responses — never by a print payload."""
    return {'change_due_id': cd.change_due_id, 'patient_id': cd.patient_id, 'walkin_name': cd.walkin_name,
            'patient_name': (f"{cd.patient.first_name} {cd.patient.last_name}".strip() if cd.patient_id else cd.walkin_name),
            'amount_received': str(_d(cd.amount_received).quantize(CENT)), 'bill_amount': str(_d(cd.bill_amount).quantize(CENT)),
            'change_due': str(_d(cd.change_due).quantize(CENT)), 'remaining': str(_d(cd.remaining).quantize(CENT)),
            'returned': str(_d(cd.returned_amount).quantize(CENT)), 'adjusted': str(_d(cd.adjusted_amount).quantize(CENT)),
            'written_off': str(_d(cd.written_off_amount).quantize(CENT)), 'status': cd.status,
            'source': ('CONSULTATION_BILL' if cd.consultation_bill_id else 'PREBOOKING' if cd.prebooking_id else
                       'PHARMACY_BILL' if cd.pharmacy_bill_id else 'DEPOSIT' if cd.payment_id else ''),
            'bill_id': cd.consultation_bill_id or cd.pharmacy_bill_id, 'collected_at': cd.collected_at.isoformat(),
            'collected_by': _who(cd.collected_by)}


# ───────────────────────── at payment time ─────────────────────────

def parse_received(applied, amount_received, method):
    """(received, excess) for one payment. amount_received is optional: omitted = exactly the amount (nothing changes)."""
    applied = _d(applied)
    if amount_received in (None, ''):
        return applied, ZERO
    received = _money(amount_received, 'Amount received')
    if received == applied:
        return received, ZERO
    if (method or '').upper() != 'CASH':
        raise ClinicalError("Only cash can be more than the amount. For UPI and card the amount received must equal the amount.", 'received_mismatch')
    if received < applied:
        raise ClinicalError(f"Amount received ({received}) is less than the amount to apply ({applied}).", 'received_less', 400,
                            {'applied': str(applied)})
    return received, (received - applied)


def create_change_due(user, branch, *, applied, received, patient=None, walkin_name='', consultation_bill=None, prebooking=None,
                      pharmacy_bill=None, payment=None):
    """Call INSIDE the payment's transaction. Returns the ChangeDue, or None when nothing is over."""
    excess = _d(received) - _d(applied)
    if excess <= 0:
        return None
    cd = ChangeDue.objects.create(branch=branch, patient=patient, walkin_name=(walkin_name or '')[:300], consultation_bill=consultation_bill,
                                  prebooking=prebooking, pharmacy_bill=pharmacy_bill, payment=payment, amount_received=received,
                                  bill_amount=applied, change_due=excess, collected_by=user)
    _audit(user, 'CREATE', cd, f"Change due #{cd.change_due_id}",
           f"received {received}, applied {applied}, return {excess} to patient; collected by {_who(user)}", branch)
    return cd


# ───────────────────────── looking up ─────────────────────────

def pending_qs(branch_qs_filter=None, patient_id=None, walkin_name=None):
    qs = ChangeDue.objects.filter(status='PENDING').select_related('patient', 'collected_by')
    if patient_id:
        qs = qs.filter(patient_id=patient_id)
    elif walkin_name:
        qs = qs.filter(patient__isnull=True, walkin_name__iexact=walkin_name.strip())
    return qs


def pending_total(qs):
    return sum((_d(c.remaining) for c in qs), ZERO).quantize(CENT)


# ───────────────────────── settling ─────────────────────────

def _lock(cd_id):
    cd = ChangeDue.objects.select_for_update().select_related('patient', 'branch').filter(pk=cd_id).first()
    if cd is None:
        raise ClinicalError("Change due not found.", 'not_found', 404)
    return cd


def _take(cd, amount, field, user, final_status):
    """Apply `amount` to one of returned / adjusted / written-off, never beyond what is left."""
    left = _d(cd.remaining)
    if cd.status != 'PENDING' or left <= 0:
        raise ClinicalError("This change due is already settled.", 'already_settled', 409)
    amount = left if amount in (None, '') else _money(amount)
    if amount > left:
        raise ClinicalError(f"Only {left.quantize(CENT)} is left to settle.", 'beyond_remaining', 400, {'remaining': str(left.quantize(CENT))})
    setattr(cd, field, _d(getattr(cd, field)) + amount)
    if _d(cd.remaining) <= 0:
        cd.status, cd.settled_by, cd.settled_at = final_status, user, timezone.now()
    cd.save()
    return amount


@transaction.atomic
def settle_return(user, cd_id, amount=None, note='', client_key=None):
    """Cash handed back to the patient."""
    if client_key:
        old = ChangeDueSettlement.objects.filter(client_key=client_key).first()
        if old:
            return old.change_due, False
    cd = _lock(cd_id)
    amt = _take(cd, amount, 'returned_amount', user, 'RETURNED')
    ChangeDueSettlement.objects.create(change_due=cd, action='RETURNED', amount=amt, note=(note or '')[:300], by=user, client_key=client_key or None)
    _audit(user, 'UPDATE', cd, f"Change due #{cd.pk} returned", f"{amt} cash handed back by {_who(user)}; {note or ''}; left {cd.remaining}", cd.branch)
    return cd, True


@transaction.atomic
def write_off(user, cd_id, reason, amount=None, client_key=None):
    """Manager only. Reason is mandatory."""
    if _get_role(user) not in ('manager', 'admin'):
        raise ClinicalError("Only a manager can write off a change due.", 'forbidden', 403)
    reason = (reason or '').strip()
    if not reason:
        raise ClinicalError("A reason is required to write off.", 'reason_required')
    if client_key:
        old = ChangeDueSettlement.objects.filter(client_key=client_key).first()
        if old:
            return old.change_due, False
    cd = _lock(cd_id)
    amt = _take(cd, amount, 'written_off_amount', user, 'WRITTEN_OFF')
    ChangeDueSettlement.objects.create(change_due=cd, action='WRITTEN_OFF', amount=amt, note=reason[:300], by=user, client_key=client_key or None)
    _audit(user, 'UPDATE', cd, f"Change due #{cd.pk} written off", f"{amt} written off by {_who(user)}; reason: {reason}", cd.branch)
    return cd, True


def _same_patient(cd, patient_id, walkin_name):
    if cd.patient_id:
        return patient_id == cd.patient_id
    return (not patient_id) and bool(walkin_name) and (walkin_name or '').strip().lower() == (cd.walkin_name or '').strip().lower()


@transaction.atomic
def adjust_to_pharmacy_bill(user, cd_id, bill_id, amount=None, client_key=None):
    """Use change due to pay (part of) a later pharmacy bill: a ledger payment with source=CHANGE_DUE_ADJUSTMENT, no cash."""
    from pharmacist import payments as ledger
    from pharmacist.models import PharmacyBill
    if client_key:
        old = ChangeDueAdjustment.objects.filter(client_key=client_key).first()
        if old:
            return old.change_due, old, False
    cd = _lock(cd_id)
    bill = PharmacyBill.objects.filter(pk=bill_id).first()
    if bill is None or bill.branch_id != cd.branch_id:
        raise ClinicalError("Bill not found.", 'not_found', 404)
    if not _same_patient(cd, bill.patient_id, bill.walkin_name):
        raise ClinicalError("This bill belongs to a different patient.", 'other_patient', 400)
    due = ledger.balance(bill)
    amt = min(_d(cd.remaining), due) if amount in (None, '') else _money(amount)
    if amt <= 0:
        raise ClinicalError("Nothing left to adjust on this bill.", 'overpayment', 400)
    if amt > _d(cd.remaining):
        raise ClinicalError(f"Only {_d(cd.remaining).quantize(CENT)} of change due is left.", 'beyond_remaining', 400)
    if amt > due:
        raise ClinicalError(f"That is more than the bill balance of {due}.", 'overpayment', 400, {'balance': str(due)})
    pay, _created = ledger.record_payment(user, bill.pk, amt, 'CASH', '', point='PHARMACY', source=ADJUST_SOURCE, notes=f"Adjusted from change due #{cd.pk}")
    _take(cd, amt, 'adjusted_amount', user, 'ADJUSTED')
    adj = ChangeDueAdjustment.objects.create(change_due=cd, pharmacy_bill=bill, payment=pay, amount=amt, by=user, client_key=client_key or None)
    _audit(user, 'UPDATE', cd, f"Change due #{cd.pk} adjusted", f"{amt} used on {bill.bill_number} ({pay.receipt_number}) by {_who(user)}; left {cd.remaining}", cd.branch)
    return cd, adj, True


@transaction.atomic
def adjust_to_deposit(user, cd_id, consultation_id, amount=None, client_key=None):
    """Use change due as an advance deposit on the patient's stay account (no cash moves)."""
    from doctor.models import Consultation
    from pharmacist import payments as ledger
    if client_key:
        old = ChangeDueAdjustment.objects.filter(client_key=client_key).first()
        if old:
            return old.change_due, old, False
    cd = _lock(cd_id)
    c = Consultation.objects.select_related('patient').filter(pk=consultation_id).first()
    if c is None or c.patient.branch_id != cd.branch_id:
        raise ClinicalError("Patient stay not found.", 'not_found', 404)
    if not _same_patient(cd, c.patient_id, ''):
        raise ClinicalError("This stay belongs to a different patient.", 'other_patient', 400)
    amt = _d(cd.remaining) if amount in (None, '') else _money(amount)
    if amt > _d(cd.remaining):
        raise ClinicalError(f"Only {_d(cd.remaining).quantize(CENT)} of change due is left.", 'beyond_remaining', 400)
    dep, _created = ledger.record_deposit(user, c.pk, amt, 'CASH', '', point='RECEPTION' if _get_role(user) == 'receptionist' else 'PHARMACY',
                                          source=ADJUST_SOURCE, notes=f"Adjusted from change due #{cd.pk}")
    _take(cd, amt, 'adjusted_amount', user, 'ADJUSTED')
    adj = ChangeDueAdjustment.objects.create(change_due=cd, payment=dep, amount=amt, by=user, client_key=client_key or None)
    _audit(user, 'UPDATE', cd, f"Change due #{cd.pk} adjusted", f"{amt} moved to advance deposit {dep.receipt_number} by {_who(user)}; left {cd.remaining}", cd.branch)
    return cd, adj, True


def use_for_reception_bill(user, branch, patient, wanted, *, consultation_bill=None, prebooking=None):
    """
    Legacy single-payment reception bills have no ledger. The cashier may count the patient's pending change toward the bill:
    up to `wanted` is taken from the oldest pending change dues (no cash for that part). Returns the amount used.
    Call INSIDE the payment's transaction.
    """
    wanted = _d(wanted)
    if wanted <= 0 or patient is None:
        return ZERO
    used = ZERO
    for cd in ChangeDue.objects.select_for_update().filter(patient=patient, branch=branch, status='PENDING').order_by('change_due_id'):
        if used >= wanted:
            break
        take = min(_d(cd.remaining), wanted - used)
        if take <= 0:
            continue
        _take(cd, take, 'adjusted_amount', user, 'ADJUSTED')
        ChangeDueAdjustment.objects.create(change_due=cd, consultation_bill=consultation_bill, prebooking=prebooking, amount=take, by=user)
        _audit(user, 'UPDATE', cd, f"Change due #{cd.pk} adjusted",
               f"{take} counted toward {'consultation bill ' + consultation_bill.bill_number if consultation_bill else 'pre-booking #' + str(prebooking.pk)} by {_who(user)}; left {cd.remaining}", branch)
        used += take
    return used.quantize(CENT)


# ───────────────────────── day-end cash (D41) ─────────────────────────

def cash_report(day, branch_qs_filter):
    """
    The drawer for one day. branch_qs_filter(qs) restricts any queryset to the caller's branch scope.
    Reception consultation bills carry no paid-time, so their cash is counted by consultation date (a known limitation).
    """
    import datetime as dt

    from django.db.models import Sum

    from pharmacist.models import Payment
    from reception.models import ConsultationBill, ConsultationPreBooking
    tz = timezone.get_current_timezone()
    lo = timezone.make_aware(dt.datetime.combine(day, dt.time.min), tz)
    hi = lo + dt.timedelta(days=1)

    def tot(qs, f='amount'):
        return _d(qs.aggregate(s=Sum(f))['s']).quantize(CENT)

    ledger = branch_qs_filter(Payment.objects.filter(collected_at__gte=lo, collected_at__lt=hi, method='CASH')).exclude(source=ADJUST_SOURCE)
    pharmacy_in = tot(ledger.filter(kind='PAYMENT'))
    deposits_in = tot(ledger.filter(kind='ADVANCE_DEPOSIT'))
    refunds_out = tot(ledger.filter(kind='REFUND'))
    consult = tot(branch_qs_filter(ConsultationBill.objects.filter(consultation_date=day, payment_status='PAID', payment_method='CASH')), 'total_amount')
    prebook = tot(branch_qs_filter(ConsultationPreBooking.objects.filter(paid_at__gte=lo, paid_at__lt=hi, payment_status='PAID', payment_method='CASH')
                                   .exclude(converted_bill__isnull=False)), 'consultation_fee')
    created = branch_qs_filter(ChangeDue.objects.filter(collected_at__gte=lo, collected_at__lt=hi))
    excess_in = tot(created, 'change_due')
    returned_today = _d(ChangeDueSettlement.objects.filter(at__gte=lo, at__lt=hi, action='RETURNED', change_due__in=branch_qs_filter(ChangeDue.objects.all()))
                        .aggregate(s=Sum('amount'))['s']).quantize(CENT)
    pending_now = branch_qs_filter(ChangeDue.objects.filter(status='PENDING'))
    owed = pending_total(pending_now)
    received = pharmacy_in + deposits_in + consult + prebook + excess_in
    expected = received - refunds_out - returned_today
    return {'date': str(day),
            'cash_in': {'pharmacy_bills': str(pharmacy_in), 'advance_deposits': str(deposits_in), 'consultation_bills': str(consult),
                        'prebookings': str(prebook), 'excess_received': str(excess_in), 'total': str(received)},
            'cash_out': {'refunds': str(refunds_out), 'change_returned': str(returned_today), 'total': str((refunds_out + returned_today).quantize(CENT))},
            'expected_in_drawer': str(expected.quantize(CENT)),
            'pending_change_due': {'amount_owed_to_patients': str(owed), 'count': pending_now.count(),
                                   'note': 'Part of the drawer cash that still belongs to patients.'},
            'drawer_after_returning_pending': str((expected - owed).quantize(CENT))}


# ───────────────────────── legacy single-payment reception bills ─────────────────────────

def plan_legacy_payment(data, total, method, patient):
    """
    Work out a reception payment BEFORE anything is saved. `data` is the request body.
      amount_received      optional, CASH only: cash handed over for the part not covered by pending change.
      use_pending_change   optional: true (use as much as possible) or an amount; counts toward the bill, no cash for that part.
    Nothing given = the old behaviour exactly. Returns a plan dict; raises ClinicalError.
    """
    total = _d(total)
    want = data.get('use_pending_change')
    used = ZERO
    if want not in (None, '', False, 'false', 'False', 0, '0'):
        if patient is None:
            raise ClinicalError("Pending change can only be used for a registered patient.", 'invalid')
        avail = pending_total(ChangeDue.objects.filter(patient=patient, branch=patient.branch, status='PENDING'))
        used = min(avail, total) if want in (True, 'true', 'True') else _money(want, 'Pending change to use')
        if used > avail:
            raise ClinicalError(f"Only {avail} of pending change is available.", 'beyond_remaining', 400, {'available': str(avail)})
        if used > total:
            raise ClinicalError("That is more than the bill amount.", 'overpayment', 400)
        if used <= 0:
            used = ZERO
    cash_due = (total - used).quantize(CENT)
    if cash_due <= 0:
        if data.get('amount_received') not in (None, '', 0, '0'):
            raise ClinicalError("There is nothing to collect in cash on this bill" + (" — the pending change already covers it." if used > 0 else " (the bill amount is ₹0)."), 'invalid')
        return {'used': used, 'cash_due': ZERO, 'received': ZERO, 'excess': ZERO}
    received, excess = parse_received(cash_due, data.get('amount_received'), method)
    return {'used': used, 'cash_due': cash_due, 'received': received, 'excess': excess}


def apply_legacy_payment(user, plan, branch, patient, *, consultation_bill=None, prebooking=None):
    """After the bill / booking is saved, in the same transaction. Returns the on-screen notice, or None."""
    notice = {}
    if plan['used'] > 0:
        got = use_for_reception_bill(user, branch, patient, plan['used'], consultation_bill=consultation_bill, prebooking=prebooking)
        if got != plan['used']:
            raise ClinicalError("The patient's pending change changed while saving. Please try again.", 'changed', 409)
        notice['pending_change_used'] = str(got)
    if plan['excess'] > 0:
        cd = create_change_due(user, branch, applied=plan['cash_due'], received=plan['received'], patient=patient,
                               consultation_bill=consultation_bill, prebooking=prebooking)
        notice['change_due'] = row(cd)
    return notice or None
