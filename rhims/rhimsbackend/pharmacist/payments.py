# pharmacist/payments.py — Stage 6B: the payment ledger, deposits, settlement and cancel-and-refund.
"""
THE RULES
  * Money moves ONLY through this module. A Payment row is never edited or deleted (R10): a mistake is a new REFUND row.
  * paid(bill) = ledger payments - ledger refunds + deposit applications.  Legacy bills (paid once, before the ledger
    existed) have no rows: their payment is read from payment_status, and a refund row subtracts from it. Nothing is migrated.
  * Every write locks the bill row first (select_for_update) and re-reads the balance AFTER the lock, so two parallel
    payments can never both pass the "not more than the balance" check.
  * Overpayment is blocked. Change due (D38-D41) arrives in a later stage.
  * A stay bill (INTERIM / TOPUP / FINAL / treatment) reaches PAID only at a zero balance and is then locked (R10).
    Paying it NEVER deducts stock - bedside lines left the shelf when they were recorded (D34).
  * The prescribed-medicines bill (STANDARD) is all-or-nothing, so the existing "paid -> dispensed" rule is untouched.
"""
import logging
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from administration.audit import log_audit
from clinical.services import ClinicalError
from pharmacist.models import (
    NURSE_BILL_KINDS, Cancellation, CreditBill, DepositApplication, Payment, PharmacyBill, PharmacyBillAdministeredItem, ReceiptCounter, WaiverBill,
    PharmacyBillGeneralItem, PharmacyBillMedicineItem, PharmacyBillProcedureItem, PharmacyBillSupplyItem, RefundRequest,
    SettlementGroup, StayAccount, _recalculate_bill_totals,
)
from pharmacist.pricing import money

logger = logging.getLogger(__name__)
ZERO = Decimal('0.00')
METHODS = ('CASH', 'CARD', 'UPI')
LEDGER_KINDS = NURSE_BILL_KINDS                      # stay / treatment bills: partial payments allowed


def _d(v):
    return Decimal(str(v if v is not None else 0))


def _audit(user, action, obj, label, extra, branch):
    log_audit(user, 'Pharmacy', action, obj, label=label, extra=extra, branch=branch)


def _who(user):
    return getattr(user, 'username', None) or 'system'


def refund_window_minutes():
    return int(getattr(settings, 'REFUND_WINDOW_MINUTES', 5))


# ───────────────────────── reading the ledger ─────────────────────────

def _sum(qs):
    return _d(qs.aggregate(s=Sum('amount'))['s'])


def cash_net(bill):
    """Money actually taken for this bill through the ledger (payments - refunds)."""
    return (_sum(Payment.objects.filter(bill=bill, kind='PAYMENT')) - _sum(Payment.objects.filter(bill=bill, kind='REFUND')))


def deposit_applied(bill):
    return _sum(DepositApplication.objects.filter(bill=bill))


def legacy_base(bill):
    """What a legacy single-payment bill already received (its ORIGINAL total, before any item refund)."""
    if bill.payment_state is not None or Payment.objects.filter(bill=bill, kind='PAYMENT').exists():
        return ZERO
    if bill.payment_status != 'PAID' and bill.bill_status != 'PAID':
        return ZERO
    return _d(bill.total_amount) + _d(Cancellation.objects.filter(bill=bill, scope='ITEMS').aggregate(s=Sum('amount_cancelled'))['s'])


def credit_open(bill):
    """Stage 6D: the part of this bill a manager moved onto credit that the patient has not paid back yet."""
    link = CreditBill.objects.filter(bill=bill).first()
    if link is None:
        return ZERO
    back = _sum(Payment.objects.filter(bill=bill, kind='PAYMENT', credit_account__isnull=False))
    return max(_d(link.amount) - back, ZERO)


def waived_amount(bill):
    """Stage 8: the part of this bill a manager CANCELLED (waived). Forgiven, never owed again, never counted as money received."""
    return _sum(WaiverBill.objects.filter(bill=bill, waiver__status='APPROVED'))


def paid_amount(bill):
    """Amount received against ONE bill (the seam stay_billing.account_summary reads, D28).
    Stage 6D: the open credit counts as covered (still owed, but it settles the bill), so the existing "paid" rules apply.
    Stage 8: a manager-waived amount also counts as covered (forgiven). It is NOT cash, so cash_net / revenue never include it (H5)."""
    if bill.bill_status == 'CANCELLED':
        return ZERO
    return legacy_base(bill) + cash_net(bill) + deposit_applied(bill) + credit_open(bill) + waived_amount(bill)


def balance(bill):
    if bill.bill_status == 'CANCELLED':
        return ZERO
    return max(_d(bill.total_amount) - paid_amount(bill), ZERO)


def deposits_available(account):
    return (_sum(Payment.objects.filter(account=account, kind='ADVANCE_DEPOSIT')) - _sum(DepositApplication.objects.filter(deposit__account=account))
            - _sum(Payment.objects.filter(account=account, kind='REFUND', bill__isnull=True)))


def account_deposits(consultation_id):
    """(total deposits, still unapplied) for the stay — listed on the discharge bill (D33)."""
    acc = StayAccount.objects.filter(consultation_id=consultation_id).first()
    if acc is None:
        return ZERO, ZERO
    total = _sum(Payment.objects.filter(account=acc, kind='ADVANCE_DEPOSIT'))
    return total, deposits_available(acc)


def payment_dict(p):
    return {'payment_id': p.payment_id, 'kind': p.kind, 'amount': str(_d(p.amount).quantize(ZERO)), 'method': p.method, 'upi_reference': p.upi_reference,
            'collection_point': p.collection_point, 'collected_by': _who(p.collected_by), 'collected_at': p.collected_at.isoformat(),
            'receipt_number': p.receipt_number, 'bill_id': p.bill_id, 'account_id': p.account_id, 'settlement_id': p.settlement_id,
            'notes': p.notes, 'adjustment': bool(p.source)}


# ───────────────────────── writing ─────────────────────────

def _amount(value):
    try:
        a = _d(value)
    except Exception:
        raise ClinicalError("Enter a valid amount.", 'invalid')
    if a != a.quantize(Decimal('0.01')) or a <= 0:
        raise ClinicalError("Amount must be more than 0 and have at most 2 decimal places.", 'invalid')
    return a


def _method(method, upi_reference, required_ref=True):
    method = (method or '').upper()
    if method not in METHODS:
        raise ClinicalError("Payment method must be CASH, CARD or UPI.", 'invalid')
    ref = (upi_reference or '').strip()
    if method == 'UPI' and required_ref and not ref:
        raise ClinicalError("UPI reference is required.", 'upi_reference_required')
    return method, (ref if method == 'UPI' else '')


def _counter_row(branch, kind):
    """The branch's counter row for this kind of receipt, locked FOR UPDATE until the surrounding transaction ends (Stage 10, BUG-S9-1)."""
    where = dict(branch_id=branch.branch_id, kind=kind)
    if ReceiptCounter.objects.filter(**where).exists():                 # plain read: a locking read of a missing row takes a gap lock
        return ReceiptCounter.objects.select_for_update().get(**where)
    # No row yet (a branch made with bulk_create): start from the highest number already issued, whatever code was in front of it.
    last = 0
    for number in Payment.objects.filter(branch_id=branch.branch_id, kind=kind).values_list('receipt_number', flat=True):
        tail = number.rpartition('-')[2]
        if tail.isdigit():
            last = max(last, int(tail))
    try:
        with transaction.atomic():
            return ReceiptCounter.objects.create(last_number=last, **where)
    except IntegrityError:
        return ReceiptCounter.objects.select_for_update().get(**where)


def _next_receipt(branch, kind):
    """
    Next receipt number: '<branch code>-<REC|DEP|RFD>-<0001>', one counter per branch and kind, increasing, never restarting — also when the
    branch code changes. Must run inside the payment's transaction (every caller does): the counter row stays locked until that commits,
    so a number is never handed out twice. A rolled-back payment rolls its number back too.
    """
    prefix = f"{branch.code}-{Payment.PREFIX[kind]}-"
    row = _counter_row(branch, kind)
    n = row.last_number + 1
    while Payment.objects.filter(branch_id=branch.branch_id, receipt_number=f"{prefix}{n:04d}").exists():    # a number put in by hand / restored from a backup
        n += 1
    row.last_number = n
    row.save(update_fields=['last_number'])
    return f"{prefix}{n:04d}"


def _create(user, branch, kind, amount, method, ref, point, *, bill=None, account=None, settlement=None, client_key=None, notes='', source='',
            credit_account=None):
    p = Payment(source=source, credit_account=credit_account, branch=branch, kind=kind, amount=amount, method=method, upi_reference=ref, collection_point=point, collected_by=user,
                receipt_number=_next_receipt(branch, kind), bill=bill, account=account, settlement=settlement,
                client_key=client_key or None, notes=(notes or '')[:300])
    p.save()
    return p


def _received(amount, amount_received, method, source=''):
    """Validate the optional 'amount received' (Stage 6C). Returns (received, excess). An adjustment never carries one."""
    if amount_received in (None, ''):
        return amount, ZERO
    if source:
        raise ClinicalError("An adjustment has no amount received.", 'invalid')
    from reception import change_due as cdue
    return cdue.parse_received(amount, amount_received, method)


def _lock_bill(bill_id):
    bill = PharmacyBill.objects.select_for_update().select_related('branch').filter(pk=bill_id).first()
    if bill is None:
        raise ClinicalError("Bill not found.", 'not_found', 404)
    return bill


def sync_state(bill, user=None, method=None, reference=None):
    """Recompute payment_state from the ledger; at zero balance a stay bill becomes PAID (locked), a medicines bill is dispensed."""
    total, paid = _d(bill.total_amount), paid_amount(bill)
    state = 'PAID' if (paid >= total and total > 0) else ('PARTIAL' if paid > 0 else 'UNPAID')
    fields = {}
    if bill.payment_state != state:
        fields['payment_state'] = state
    if state == 'PAID' and bill.bill_status in ('COMPLETED',):
        fields.update(bill_status='PAID', payment_status='PAID')
        if method:
            fields['payment_method'] = method
        if reference:
            fields['upi_reference'] = reference
    if fields:
        PharmacyBill.objects.filter(pk=bill.pk).update(**fields)
        bill.refresh_from_db()
        if fields.get('bill_status') == 'PAID' and bill.bill_kind not in LEDGER_KINDS:
            try:
                bill.finalize_dispense()
            except Exception as exc:                       # ValidationError (stock) -> the whole payment rolls back
                raise ClinicalError(str(exc), 'dispense_failed', 400)
    return state


@transaction.atomic
def record_payment(user, bill_id, amount, method, upi_reference='', *, point='PHARMACY', client_key=None, settlement=None, notes='', source='',
                   amount_received=None):
    """Take a payment against one issued bill. Returns (payment, created). Retrying with the same client_key returns the first one.
    amount_received (Stage 6C, optional): CASH handed over; anything above `amount` is NOT applied — it becomes a ChangeDue."""
    if client_key:
        old = Payment.objects.filter(client_key=client_key).first()
        if old:
            if old.bill_id != int(bill_id):
                raise ClinicalError("This retry key was already used for another bill.", 'key_reused', 409)
            return old, False
    amount = _amount(amount)
    method, ref = _method(method, upi_reference)
    received, excess = _received(amount, amount_received, method, source)
    bill = _lock_bill(bill_id)
    if bill.bill_status == 'CANCELLED':
        raise ClinicalError("This bill is cancelled.", 'cancelled', 409)
    if bill.bill_status in ('DRAFT', 'OPEN', 'READY'):
        raise ClinicalError("This bill is not issued yet. Issue / complete it first.", 'not_issued', 409)
    due = balance(bill)
    if due <= 0:
        raise ClinicalError("This bill is already fully paid.", 'already_paid', 409)
    if amount > due:
        raise ClinicalError(f"Amount is more than the balance of {due}. Change due is not handled yet — enter at most {due}.",
                            'overpayment', 400, {'balance': str(due)})
    if bill.bill_kind not in LEDGER_KINDS and amount != due:
        raise ClinicalError(f"A medicines bill is paid in full: {due}.", 'full_payment_required', 400, {'balance': str(due)})
    try:
        with transaction.atomic():
            p = _create(user, bill.branch, 'PAYMENT', amount, method, ref, point, bill=bill, settlement=settlement, client_key=client_key, notes=notes, source=source)
            if excess > 0:
                from reception import change_due as cdue
                cdue.create_change_due(user, bill.branch, applied=amount, received=received, patient=bill.patient, walkin_name=bill.walkin_name or '',
                                       pharmacy_bill=bill, payment=p)
    except IntegrityError:
        old = Payment.objects.filter(client_key=client_key).first() if client_key else None
        if old:
            return old, False
        raise
    state = sync_state(bill, user, method, ref)
    _audit(user, 'CREATE', p, f"Payment {p.receipt_number} on {bill.bill_number}",
           f"{amount} by {method}{(' ref ' + ref) if ref else ''}; bill now {state}; collected by {_who(user)} at {point}", bill.branch)
    return p, True


@transaction.atomic
def record_deposit(user, consultation_id, amount, method, upi_reference='', *, point='RECEPTION', client_key=None, notes='', source='', amount_received=None):
    """An advance deposit against the stay account (reception, D32/D33). It reduces the stay balance."""
    from doctor.models import Consultation, Stay
    if client_key:
        old = Payment.objects.filter(client_key=client_key).first()
        if old:
            return old, False
    amount = _amount(amount)
    method, ref = _method(method, upi_reference)
    received, excess = _received(amount, amount_received, method, source)
    c = Consultation.objects.select_related('patient__branch').filter(pk=consultation_id).first()
    if c is None:
        raise ClinicalError("Patient not found.", 'not_found', 404)
    stay = Stay.objects.filter(consultation=c).order_by('-stay_id').first()
    if stay is None:
        raise ClinicalError("This patient has no Observation / IP stay, so there is no account to put a deposit on.", 'no_stay', 409)
    account = StayAccount.ensure(c, stay)
    if account.status != 'OPEN':
        raise ClinicalError("The discharge bill is already issued; take payment against it instead.", 'account_closed', 409)
    p = _create(user, account.branch, 'ADVANCE_DEPOSIT', amount, method, ref, point, account=account, client_key=client_key, notes=notes, source=source)
    if excess > 0:
        from reception import change_due as cdue
        cdue.create_change_due(user, account.branch, applied=amount, received=received, patient=c.patient, payment=p)
    _audit(user, 'CREATE', p, f"Advance deposit {p.receipt_number}", f"{amount} by {method} for consultation {c.pk}; collected by {_who(user)} at {point}", account.branch)
    return p, True


@transaction.atomic
def refund_deposit(user, consultation_id, amount, method, reason, *, client_key=None):
    """Give back unused advance deposit (e.g. at discharge). Only what is still unapplied can go back."""
    if client_key:
        old = Payment.objects.filter(client_key=client_key).first()
        if old:
            return old, False
    reason = (reason or '').strip()
    if not reason:
        raise ClinicalError("A reason is required.", 'reason_required')
    amount = _amount(amount)
    method, _ref = _method(method, '', required_ref=False)
    account = StayAccount.objects.select_for_update().filter(consultation_id=consultation_id).first()
    if account is None:
        raise ClinicalError("This patient has no deposit account.", 'no_account', 404)
    free = deposits_available(account)
    if amount > free:
        raise ClinicalError(f"Only {free} of deposit is unused.", 'deposit_short', 400, {'available': str(free)})
    p = _create(user, account.branch, 'REFUND', amount, method, '', 'PHARMACY', account=account, client_key=client_key, notes=f"Deposit refund: {reason}"[:300])
    _audit(user, 'CREATE', p, f"Deposit refund {p.receipt_number}", f"{amount} by {method}; reason: {reason}; paid out by {_who(user)}", account.branch)
    return p, True


@transaction.atomic
def apply_deposit(user, bill_id, amount):
    """Use part of the stay's unapplied deposit to pay an issued pharmacy bill. No cash moves."""
    amount = _amount(amount)
    bill = _lock_bill(bill_id)
    account = StayAccount.objects.select_for_update().filter(consultation_id=bill.consultation_id).first() if bill.consultation_id else None
    if account is None:
        raise ClinicalError("This bill has no stay account with a deposit.", 'no_account', 409)
    if bill.bill_status not in ('COMPLETED',):
        raise ClinicalError("Only an issued, unpaid bill can take a deposit.", 'not_payable', 409)
    avail, due = deposits_available(account), balance(bill)
    if amount > avail:
        raise ClinicalError(f"Only {avail} of deposit is left.", 'deposit_short', 400, {'available': str(avail)})
    if amount > due:
        raise ClinicalError(f"Amount is more than the balance of {due}.", 'overpayment', 400, {'balance': str(due)})
    if bill.bill_kind not in LEDGER_KINDS and amount != due:
        raise ClinicalError(f"A medicines bill is paid in full: {due}.", 'full_payment_required', 400, {'balance': str(due)})
    remaining = amount
    for dep in Payment.objects.select_for_update().filter(account=account, kind='ADVANCE_DEPOSIT').order_by('payment_id'):
        free = _d(dep.amount) - _sum(DepositApplication.objects.filter(deposit=dep))
        take = min(free, remaining)
        if take > 0:
            DepositApplication.objects.create(deposit=dep, bill=bill, amount=take, applied_by=user)
            remaining -= take
        if remaining <= 0:
            break
    state = sync_state(bill, user, 'CASH')
    _audit(user, 'UPDATE', bill, f"Deposit applied to {bill.bill_number}", f"{amount} of advance deposit applied by {_who(user)}; bill now {state}", bill.branch)
    return bill


@transaction.atomic
def settle(user, bill_ids, amount, method, upi_reference='', *, split=None, client_key=None, point='PHARMACY', amount_received=None):
    """
    ONE collection across the patient's medicines bill and treatment / discharge bill (D31). Each bill still gets its own
    payment row and its own receipt. Default split: the medicines bill in full first, the rest to the treatment bill.
    """
    amount = _amount(amount)
    method, ref = _method(method, upi_reference)
    received, excess = _received(amount, amount_received, method)
    ids = sorted({int(b) for b in bill_ids})
    if not ids:
        raise ClinicalError("Choose the bill(s) to collect for.", 'invalid')
    if client_key:
        first = Payment.objects.filter(client_key=f"{client_key}:{ids[0]}").first()
        if first:
            group = first.settlement
            return group, list(group.payments.all()) if group else [first], False
    bills = [_lock_bill(i) for i in ids]
    if len({b.branch_id for b in bills}) != 1 or len({b.consultation_id for b in bills}) != 1:
        raise ClinicalError("These bills do not belong to the same patient.", 'mixed_bills', 400)
    due = {b.pk: balance(b) for b in bills}
    for b in bills:
        if b.bill_status != 'COMPLETED' or due[b.pk] <= 0:
            raise ClinicalError(f"{b.bill_number} cannot take a payment now ({b.bill_status}).", 'not_payable', 409)
    if split is None:
        left, split = amount, {}
        for b in sorted(bills, key=lambda x: (x.bill_kind in LEDGER_KINDS, x.pk)):
            take = due[b.pk] if b.bill_kind not in LEDGER_KINDS else min(due[b.pk], left)
            if b.bill_kind not in LEDGER_KINDS and take > left:
                take = ZERO                       # not enough for the all-or-nothing medicines bill: leave it
            split[b.pk] = take
            left -= take
    else:
        split = {int(k): _d(v) for k, v in dict(split).items()}
    if set(split) - set(ids):
        raise ClinicalError("The split names a bill that is not in this collection.", 'invalid')
    if sum(split.values(), ZERO) != amount:
        raise ClinicalError("The split must add up to the amount collected.", 'split_mismatch', 400, {'split_total': str(sum(split.values(), ZERO))})
    for b in bills:
        part = split.get(b.pk, ZERO)
        if part < 0 or part > due[b.pk]:
            raise ClinicalError(f"{b.bill_number}: the amount is more than its balance of {due[b.pk]}.", 'overpayment', 400)
        if b.bill_kind not in LEDGER_KINDS and part not in (ZERO, due[b.pk]):
            raise ClinicalError(f"{b.bill_number} is a medicines bill and is paid in full ({due[b.pk]}) or not at all.", 'full_payment_required', 400)
    group = SettlementGroup.objects.create(branch=bills[0].branch, consultation_id=bills[0].consultation_id, total=amount, method=method, created_by=user)
    out = []
    for b in sorted(bills, key=lambda x: (x.bill_kind in LEDGER_KINDS, x.pk)):
        part = split.get(b.pk, ZERO)
        if part > 0:
            p, _ = record_payment(user, b.pk, part, method, ref, point=point, settlement=group, client_key=f"{client_key}:{b.pk}" if client_key else None)
            out.append(p)
    if not out:
        raise ClinicalError("Nothing to collect with this split.", 'invalid')
    if excess > 0:
        from reception import change_due as cdue
        main = max(out, key=lambda x: x.amount)
        cdue.create_change_due(user, bills[0].branch, applied=amount, received=received, patient=bills[0].patient, walkin_name=bills[0].walkin_name or '',
                               pharmacy_bill=main.bill, payment=main)
    _audit(user, 'CREATE', group, f"Settlement #{group.group_id}", f"{amount} by {method} split over {len(out)} bill(s): "
           + ', '.join(f"{p.receipt_number}={p.amount}" for p in out), group.branch)
    return group, out, True


# ───────────────────────── cancel and refund ─────────────────────────

LINE_MODELS = {'medicine': PharmacyBillMedicineItem, 'general': PharmacyBillGeneralItem, 'administered': PharmacyBillAdministeredItem,
               'procedure': PharmacyBillProcedureItem, 'supply': PharmacyBillSupplyItem}


def window_open(bill, now=None):
    return ((now or timezone.now()) - bill.created_at) <= timedelta(minutes=refund_window_minutes())


def _live_lines(bill):
    """Every refundable (not cancelled / voided) line of the bill with its ex-GST total and GST percentage."""
    rows = []
    for kind, Model in LINE_MODELS.items():
        qs = Model.objects.filter(bill=bill)
        qs = qs.filter(cancelled=False) if kind in ('medicine', 'general') else qs.filter(voided=False)
        rows += [(kind, ln) for ln in qs.select_related()]
    return rows


def window_seconds_left(bill, now=None):
    left = refund_window_minutes() * 60 - ((now or timezone.now()) - bill.created_at).total_seconds()
    return max(int(left), 0)


def line_rows(bill):
    """The lines a cashier can pick for an item refund (not cancelled / voided), with what each would refund."""
    rows = []
    for kind, ln in _live_lines(bill):
        label = (getattr(getattr(ln, 'batch', None), 'medicine', None) or getattr(getattr(ln, 'batch', None), 'general_item', None)
                 or getattr(ln, 'medicine', None) or getattr(ln, 'supply_item', None) or getattr(ln, 'display_name', '') or kind)
        rows.append({'kind': kind, 'line_id': ln.pk, 'name': str(label), 'quantity': getattr(ln, 'quantity', None),
                     'amount': str(_line_amount(bill, ln)[0]), 'dispensed': bool(getattr(ln, 'is_dispensed', False))})
    return rows


def _line_amount(bill, line):
    """Line total INCLUDING GST minus the line's proportional share of the bill discount (D44)."""
    ex = _d(line.item_total)
    gross = ex + money(ex * _d(line.gst_percentage) / 100, 'line gst')
    sub = _d(bill.subtotal)
    share = money(_d(bill.discount_amount) * ex / sub, 'discount share') if sub > 0 and bill.discount_amount else ZERO
    return money(gross - share, 'line refund'), share


def _stock_effect(kind, line, within, stock_action):
    """What happens to stock for ONE cancelled line (only prescribed OP lines go back; bedside lines never do)."""
    if kind in ('medicine', 'general'):
        if not line.is_dispensed:
            return 'NOT_DISPENSED'
        if within:
            return 'RETURN_TO_STOCK'
        return stock_action if stock_action in ('RETURN_TO_STOCK', 'WRITE_OFF') else 'WRITE_OFF'
    return 'WRITE_OFF' if stock_action == 'WRITE_OFF' else 'RELEASED_UNBILLED'


def _plan(bill, scope, items):
    if bill.bill_kind == 'FINAL' and bill.service_lines.exists():
        raise ClinicalError("A discharge bill with doctor-visit / nursing / lab charges cannot be refunded line by line here. "
                            "Contact the manager.", 'unsupported', 409)
    live = _live_lines(bill)
    if scope == 'BILL':
        chosen = live
    else:
        want = {(str(i.get('kind')), int(i.get('line_id'))) for i in (items or [])}
        if not want:
            raise ClinicalError("Choose at least one item to cancel.", 'invalid')
        chosen = [(k, ln) for k, ln in live if (k, ln.pk) in want]
        if len(chosen) != len(want):
            raise ClinicalError("One of the chosen items is not on this bill or is already cancelled.", 'invalid')
        if len(chosen) == len(live):
            scope = 'BILL'
    return scope, chosen


def _refundable_check(bill):
    if CreditBill.objects.filter(bill=bill).exists():                 # Stage 6D: a bill that was put on credit is never refunded
        raise ClinicalError("This bill was put on credit. Credit bills cannot be cancelled or refunded.", 'on_credit', 409)
    if WaiverBill.objects.filter(bill=bill, waiver__status='APPROVED').exists():                # Stage 8: a waived bill is never refunded
        raise ClinicalError("A manager waived part of this bill. It cannot be cancelled or refunded here; ask the manager.", 'waived', 409)
    if bill.bill_status == 'CANCELLED':
        raise ClinicalError("This bill is already cancelled.", 'cancelled', 409)
    if bill.bill_status in ('DRAFT', 'OPEN', 'READY'):
        raise ClinicalError("This bill is not issued. Remove lines normally.", 'not_issued', 409)
    if paid_amount(bill) <= 0:
        raise ClinicalError("Nothing has been paid on this bill. Void the line or cancel the bill normally.", 'nothing_paid', 409)


def quote(bill, scope, items):
    """Preview only: how much would be refunded."""
    scope, chosen = _plan(bill, scope, items)
    total = sum((_line_amount(bill, ln)[0] for _, ln in chosen), ZERO)
    return scope, (paid_amount(bill) if scope == 'BILL' else min(total, paid_amount(bill))), chosen


def _refund_method(bill, method):
    last = Payment.objects.filter(bill=bill, kind='PAYMENT').order_by('-payment_id').first()
    return (method or (last.method if last else 'CASH')).upper(), (last.upi_reference if last else '')


@transaction.atomic
def request_cancellation(user, bill_id, scope, items, reason, method=None):
    """Pharmacist asks: inside the window it is done now, later it waits for a manager (D44)."""
    reason = (reason or '').strip()
    if not reason:
        raise ClinicalError("A reason is required.", 'reason_required')
    bill = _lock_bill(bill_id)
    _refundable_check(bill)
    scope, chosen = _plan(bill, scope, items)
    method, _ = _method(*_refund_method(bill, method), required_ref=False)
    if window_open(bill):
        return 'DONE', execute_cancellation(user, bill, scope, chosen, reason, method=method, within=True)
    _, amount, _c = quote(bill, scope, items)
    req = RefundRequest.objects.create(branch=bill.branch, bill=bill, scope=scope, reason=reason[:500], amount=amount, method=method, requested_by=user,
                                       items=[{'kind': k, 'line_id': ln.pk} for k, ln in chosen])
    _audit(user, 'CREATE', req, f"Refund requested on {bill.bill_number}", f"{scope} {amount}; reason: {reason}; requested by {_who(user)}", bill.branch)
    return 'PENDING', req


@transaction.atomic
def approve_request(user, request_id, stock_actions=None, note=''):
    req = RefundRequest.objects.select_for_update().filter(pk=request_id).first()
    if req is None:
        raise ClinicalError("Request not found.", 'not_found', 404)
    if req.status != 'PENDING':
        raise ClinicalError(f"This request is already {req.status.lower()}.", 'decided', 409)
    if req.requested_by_id == user.pk:
        raise ClinicalError("You cannot approve your own refund request.", 'self_approval', 403)
    bill = _lock_bill(req.bill_id)
    _refundable_check(bill)
    scope, chosen = _plan(bill, req.scope, req.items)
    canc = execute_cancellation(user, bill, scope, chosen, req.reason, method=req.method, within=False, requester=req.requested_by,
                                stock_actions=stock_actions or {})
    req.status, req.decided_by, req.decided_at, req.decision_note, req.cancellation = 'APPROVED', user, timezone.now(), (note or '')[:300], canc
    req.save()
    return req


@transaction.atomic
def reject_request(user, request_id, note=''):
    req = RefundRequest.objects.select_for_update().filter(pk=request_id).first()
    if req is None:
        raise ClinicalError("Request not found.", 'not_found', 404)
    if req.status != 'PENDING':
        raise ClinicalError(f"This request is already {req.status.lower()}.", 'decided', 409)
    if req.requested_by_id == user.pk:
        raise ClinicalError("You cannot decide your own refund request.", 'self_approval', 403)
    req.status, req.decided_by, req.decided_at, req.decision_note = 'REJECTED', user, timezone.now(), (note or '')[:300]
    req.save()
    _audit(user, 'UPDATE', req, f"Refund rejected on {req.bill.bill_number}", f"requested by {_who(req.requested_by)}; rejected by {_who(user)}; {note}", req.branch)
    return req


def execute_cancellation(user, bill, scope, chosen, reason, *, method, within, requester=None, stock_actions=None):
    """Do the cancel + refund + stock in ONE transaction (the caller holds the bill lock)."""
    from pharmacist import deduction
    stock_actions = stock_actions or {}
    requester = requester or user
    paid_before = paid_amount(bill)
    detail, cancelled_total, shares = [], ZERO, ZERO
    now = timezone.now()
    for kind, ln in chosen:
        amount, share = _line_amount(bill, ln)
        action = _stock_effect(kind, ln, within, stock_actions.get(f"{kind}:{ln.pk}"))
        label = (getattr(getattr(ln, 'batch', None), 'medicine', None) or getattr(getattr(ln, 'batch', None), 'general_item', None)
                 or getattr(ln, 'medicine', None) or getattr(ln, 'supply_item', None) or getattr(ln, 'display_name', ''))
        if action == 'RETURN_TO_STOCK':
            if kind == 'medicine':
                deduction.restore_stock(deduction.MEDICINE, ln.batch_id, ln.quantity, remark=f"Bill {bill.bill_number} cancelled by {_who(requester)} — returned to stock")
            else:
                type(ln.batch).objects.filter(pk=ln.batch_id).update(quantity=ln.batch.quantity + ln.quantity)
        if kind in ('medicine', 'general'):
            ln.cancelled = True
            ln.save(update_fields=['cancelled', 'updated_at'])
        else:
            ln.voided, ln.void_reason, ln.void_action, ln.voided_by, ln.voided_at = True, f"Refund: {reason}"[:300], action[:20], user, now
            ln.save(update_fields=['voided', 'void_reason', 'void_action', 'voided_by', 'voided_at'])
        cancelled_total += amount
        shares += share
        detail.append({'kind': kind, 'line_id': ln.pk, 'name': str(label), 'quantity': getattr(ln, 'quantity', None), 'amount': str(amount), 'stock': action})
    if scope == 'BILL':
        PharmacyBill.objects.filter(pk=bill.pk).update(bill_status='CANCELLED', notes=(f"Cancelled: {reason}")[:2000])
        cancelled_total = _d(bill.total_amount)
        refund = cash_net(bill)
        # money that was paid from a deposit goes back to the deposit, not out of the till
        for app in DepositApplication.objects.filter(bill=bill):
            app.delete()
    else:
        if shares:
            PharmacyBill.objects.filter(pk=bill.pk).update(discount_amount=max(_d(bill.discount_amount) - shares, ZERO))
            bill.refresh_from_db()
        _recalculate_bill_totals(bill)
        bill.refresh_from_db()
        over = paid_before - _d(bill.total_amount)
        refund = max(min(over, cash_net(bill)), ZERO)
        extra = max(over - refund, ZERO)
        for app in DepositApplication.objects.filter(bill=bill).order_by('-application_id'):
            if extra <= 0:
                break
            cut = min(_d(app.amount), extra)
            app.amount = _d(app.amount) - cut
            app.delete() if app.amount <= 0 else app.save(update_fields=['amount'])
            extra -= cut
    pay = None
    if refund > 0:
        m, ref = _refund_method(bill, method)
        pay = _create(user, bill.branch, 'REFUND', refund, m, ref, 'PHARMACY', bill=bill, notes=f"Refund: {reason}"[:300])
    canc = Cancellation.objects.create(branch=bill.branch, bill=bill, scope=scope, reason=reason[:500], amount_cancelled=cancelled_total, amount_refunded=refund,
                                       requested_by=requester, approved_by=None if within else user, within_window=within, refund_payment=pay, detail=detail)
    bill.refresh_from_db()
    if scope != 'BILL':
        sync_state(bill, user)
    _audit(user, 'UPDATE', bill, f"Cancel & refund on {bill.bill_number}",
           f"{scope}: cancelled {cancelled_total}, refunded {refund}{(' (' + pay.receipt_number + ')') if pay else ''}; reason: {reason}; "
           f"requested by {_who(requester)}; {'inside refund window' if within else 'approved by ' + _who(user)}; stock: "
           + ', '.join(f"{d['name']}={d['stock']}" for d in detail), bill.branch)
    return canc


# ───────────────────────── reconciliation (H4) ─────────────────────────

def reconcile(branch=None):
    """
    Every ledger bill's recorded state against the ledger, plus every PAID/PARTIAL bill and stay account.
    Returns a list of problems (empty = consistent).
    """
    problems = []
    bills = PharmacyBill.objects.exclude(payment_state__isnull=True)
    if branch is not None:
        bills = bills.filter(branch=branch)
    for b in bills:
        paid, total = paid_amount(b), _d(b.total_amount)
        if b.bill_status == 'CANCELLED':
            if cash_net(b) != 0:
                problems.append({'bill': b.bill_number, 'problem': 'Cancelled bill still holds money', 'amount': str(cash_net(b))})
            continue
        if paid > total:
            problems.append({'bill': b.bill_number, 'problem': 'Paid is more than the bill total', 'paid': str(paid), 'total': str(total)})
        expected = 'PAID' if (paid >= total and total > 0) else ('PARTIAL' if paid > 0 else 'UNPAID')
        if b.payment_state != expected:
            problems.append({'bill': b.bill_number, 'problem': f"State is {b.payment_state} but the ledger says {expected}"})
        if b.bill_status == 'PAID' and expected != 'PAID':
            problems.append({'bill': b.bill_number, 'problem': 'Bill is PAID but is not fully paid in the ledger'})
    refunds = Payment.objects.filter(kind='REFUND')
    if branch is not None:
        refunds = refunds.filter(branch=branch)
    for r in refunds.select_related('bill'):
        if r.bill and cash_net(r.bill) < 0 and not Cancellation.objects.filter(bill=r.bill).exists():
            problems.append({'bill': r.bill.bill_number, 'problem': 'Refunded more than was paid'})
    for acc in StayAccount.objects.all():
        if branch is not None and acc.branch_id != branch.pk:
            continue
        if deposits_available(acc) < 0:
            problems.append({'account': acc.account_id, 'problem': 'More deposit applied than was received'})
    return problems


def collections(qs, start, end):
    """Cash-basis money movement from the ledger (a branch-scoped Payment queryset) for [start, end): collected, deposited, refunded, by method."""
    qs = qs.filter(collected_at__gte=start, collected_at__lt=end).exclude(source='CHANGE_DUE_ADJUSTMENT')    # an adjustment moves no cash
    out = {k: {m: ZERO for m in METHODS} for k in ('PAYMENT', 'ADVANCE_DEPOSIT', 'REFUND')}
    for row in qs.values('kind', 'method').annotate(t=Sum('amount')):
        out[row['kind']][row['method']] = _d(row['t']).quantize(ZERO)
    totals = {k: sum(v.values(), ZERO).quantize(ZERO) for k, v in out.items()}
    totals['NET'] = (totals['PAYMENT'] + totals['ADVANCE_DEPOSIT'] - totals['REFUND']).quantize(ZERO)
    return {'by_method': {k: {m: str(v) for m, v in d.items()} for k, d in out.items()}, 'totals': {k: str(v) for k, v in totals.items()}}


# ───────────────────────── Stage 9: paid_amount() for MANY bills (list screens) ─────────────────────────
def paid_amounts_bulk(bills):
    """{bill_id: paid_amount(bill)} for many bills in a FIXED number of queries (no query set per bill).
    Exactly the same rules as paid_amount()/legacy_base()/cash_net()/deposit_applied()/credit_open()/waived_amount();
    a test pins equality. paid_amount() itself is untouched."""
    from collections import defaultdict
    from django.db.models import Count
    bills = list(bills)
    ids = [b.pk for b in bills]
    if not ids:
        return {}
    pay, ref, has_payment = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO), set()
    for r in Payment.objects.filter(bill_id__in=ids, kind__in=['PAYMENT', 'REFUND']).values('bill_id', 'kind').annotate(t=Sum('amount'), n=Count('pk')):
        if r['kind'] == 'PAYMENT':
            pay[r['bill_id']] += _d(r['t'])
            has_payment.add(r['bill_id'])
        else:
            ref[r['bill_id']] += _d(r['t'])
    back = defaultdict(lambda: ZERO)
    for r in Payment.objects.filter(bill_id__in=ids, kind='PAYMENT', credit_account__isnull=False).values('bill_id').annotate(t=Sum('amount')):
        back[r['bill_id']] += _d(r['t'])
    dep = {r['bill_id']: _d(r['t']) for r in DepositApplication.objects.filter(bill_id__in=ids).values('bill_id').annotate(t=Sum('amount'))}
    link = {}
    for cb in CreditBill.objects.filter(bill_id__in=ids).order_by('pk'):
        link.setdefault(cb.bill_id, cb)
    waived = {r['bill_id']: _d(r['t']) for r in WaiverBill.objects.filter(bill_id__in=ids, waiver__status='APPROVED').values('bill_id').annotate(t=Sum('amount'))}
    items_cancelled = {r['bill_id']: _d(r['t']) for r in Cancellation.objects.filter(bill_id__in=ids, scope='ITEMS').values('bill_id').annotate(t=Sum('amount_cancelled'))}

    out = {}
    for b in bills:
        if b.bill_status == 'CANCELLED':
            out[b.pk] = ZERO
            continue
        if b.payment_state is not None or b.pk in has_payment or (b.payment_status != 'PAID' and b.bill_status != 'PAID'):
            legacy = ZERO
        else:
            legacy = _d(b.total_amount) + items_cancelled.get(b.pk, ZERO)
        cb = link.get(b.pk)
        credit = ZERO if cb is None else max(_d(cb.amount) - back[b.pk], ZERO)
        out[b.pk] = legacy + (pay[b.pk] - ref[b.pk]) + dep.get(b.pk, ZERO) + credit + waived.get(b.pk, ZERO)
    return out


def account_deposits_bulk(consultation_ids):
    """{consultation_id: (total deposits, still unapplied)} — account_deposits() for many stays in a fixed number of queries."""
    from collections import defaultdict
    accounts = {}
    for a in StayAccount.objects.filter(consultation_id__in=list(consultation_ids)).order_by('pk'):
        accounts.setdefault(a.consultation_id, a)
    aids = [a.pk for a in accounts.values()]
    total, used, refunded = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    if aids:
        for r in Payment.objects.filter(account_id__in=aids, kind='ADVANCE_DEPOSIT').values('account_id').annotate(t=Sum('amount')):
            total[r['account_id']] += _d(r['t'])
        for r in DepositApplication.objects.filter(deposit__account_id__in=aids).values('deposit__account_id').annotate(t=Sum('amount')):
            used[r['deposit__account_id']] += _d(r['t'])
        for r in Payment.objects.filter(account_id__in=aids, kind='REFUND', bill__isnull=True).values('account_id').annotate(t=Sum('amount')):
            refunded[r['account_id']] += _d(r['t'])
    out = {}
    for cid in consultation_ids:
        a = accounts.get(cid)
        out[cid] = (ZERO, ZERO) if a is None else (total[a.pk], total[a.pk] - used[a.pk] - refunded[a.pk])
    return out
