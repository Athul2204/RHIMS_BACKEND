# pharmacist/credit.py — Stage 6D: manager-approved patient credit (D48).
"""
THE RULES (kept simple)
  * A pharmacist / receptionist asks; ONLY a manager approves or rejects; nobody decides their own request.
  * Approval moves the unpaid balance of the chosen PHARMACY bills onto a CreditAccount. The money is STILL OWED (a waiver would cancel it).
  * For the ledger an open credit counts as "covered" (payments.credit_open, like a deposit). Because of that the EXISTING
    sync_state() sees a zero balance, marks the bill PAID and — for a prescribed-medicines bill — runs the EXISTING
    finalize_dispense() once. So medicines are dispensed only after approval (or full payment), and finalize_dispense is untouched.
    If stock is short the whole approval rolls back.
  * The patient pays the credit back at the pharmacy, any time, in full or part, no approval. Money goes to the OLDEST bill first
    and is recorded as normal Payment rows (kind PAYMENT, credit_account set), one receipt per bill.
  * Reception consultation bills are not pharmacy bills, so they can never be put on credit.
"""
from datetime import date
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from clinical.services import ClinicalError
from pharmacist import payments as pay
from pharmacist.models import CreditAccount, CreditBill, CreditRequest, Payment, PharmacyBill, SettlementGroup

ZERO = pay.ZERO
_d = pay._d


# ───────────────────────── reading ─────────────────────────

def remaining(link):
    """What is still owed on one credit bill."""
    back = pay._sum(Payment.objects.filter(bill_id=link.bill_id, kind='PAYMENT', credit_account_id=link.account_id))
    return max(_d(link.amount) - back, ZERO)


def covered_amount(consultation):
    """Discharge-gate seam (Stage 8): credit still owed on this consultation's bills. The pharmacy balance already treats it as covered."""
    total = ZERO
    for link in CreditBill.objects.filter(bill__consultation=consultation, account__status='OPEN'):
        total += remaining(link)
    return total


def credit_of_bill(bill):
    """Read-only info for bill rows: None, or {'account_id', 'open'}."""
    link = CreditBill.objects.filter(bill=bill).select_related('account').first()
    if link is None:
        return None
    return {'account_id': link.account_id, 'open': str(remaining(link).quantize(ZERO))}


# ───────────────────────── asking ─────────────────────────

@transaction.atomic
def request_credit(user, bill_ids, reason, name, phone, relation, due_date=None):
    reason, name, phone, relation = [(x or '').strip() for x in (reason, name, phone, relation)]
    if not reason:
        raise ClinicalError("A reason is required.", 'reason_required')
    if not (name and phone and relation):
        raise ClinicalError("The responsible person's name, phone and relation are required.", 'responsible_required')
    if due_date in (None, ''):
        due = None
    else:
        try:
            due = date.fromisoformat(str(due_date))
        except ValueError:
            raise ClinicalError("Due date must be YYYY-MM-DD.", 'invalid')
        if due < timezone.localdate():
            raise ClinicalError("Due date cannot be in the past.", 'invalid')
    ids = sorted({int(b) for b in (bill_ids or [])})
    if not ids:
        raise ClinicalError("Choose the bill(s) to put on credit.", 'invalid')
    bills = list(PharmacyBill.objects.select_for_update().select_related('branch', 'patient').filter(pk__in=ids).order_by('pk'))
    if len(bills) != len(ids):
        raise ClinicalError("Bill not found.", 'not_found', 404)
    if len({b.branch_id for b in bills}) != 1:
        raise ClinicalError("These bills are in different branches.", 'mixed_bills', 400)
    patient = bills[0].patient
    if patient is None or any(b.patient_id != patient.pk for b in bills):
        raise ClinicalError("Credit is only for one registered patient. Walk-in bills are not eligible.", 'patient_required', 400)
    amount = ZERO
    for b in bills:
        if b.bill_status != 'COMPLETED':
            raise ClinicalError(f"{b.bill_number} is not an issued, unpaid bill ({b.bill_status}).", 'not_payable', 409)
        if CreditBill.objects.filter(bill=b).exists():
            raise ClinicalError(f"{b.bill_number} is already on credit.", 'already_credit', 409)
        due_now = pay.balance(b)
        if due_now <= 0:
            raise ClinicalError(f"{b.bill_number} has nothing left to pay.", 'already_paid', 409)
        amount += due_now
    if CreditRequest.objects.filter(bills__in=bills, status='REQUESTED').exists():
        raise ClinicalError("A credit request for one of these bills is already waiting for the manager.", 'duplicate_request', 409)
    req = CreditRequest.objects.create(branch=bills[0].branch, patient=patient, amount=amount, reason=reason[:500], responsible_name=name[:150],
                                       responsible_phone=phone[:30], responsible_relation=relation[:60], due_date=due, requested_by=user)
    req.bills.set(bills)
    pay._audit(user, 'CREATE', req, f"Credit requested for {patient}", f"{amount} on {', '.join(b.bill_number for b in bills)}; reason: {reason}; "
               f"responsible: {name} ({relation}, {phone}); requested by {pay._who(user)}", bills[0].branch)
    return req


# ───────────────────────── deciding (manager only — the view checks the role) ─────────────────────────

@transaction.atomic
def approve(user, request_id, note=''):
    req = CreditRequest.objects.select_for_update().filter(pk=request_id).first()
    if req is None:
        raise ClinicalError("Request not found.", 'not_found', 404)
    if req.status != 'REQUESTED':
        raise ClinicalError(f"This request is already {req.status.lower()}.", 'decided', 409)
    if req.requested_by_id == user.pk:
        raise ClinicalError("You cannot approve your own credit request.", 'self_approval', 403)
    bills = list(PharmacyBill.objects.select_for_update().select_related('branch').filter(credit_requests=req).order_by('created_at', 'pk'))
    plan = []
    for b in bills:
        if b.bill_status != 'COMPLETED' or CreditBill.objects.filter(bill=b).exists():
            continue                                    # paid or cancelled since the request: nothing to cover
        due = pay.balance(b)
        if due > 0:
            plan.append((b, due))
    if not plan:
        raise ClinicalError("There is nothing left to put on credit — the bills were paid or cancelled since the request.", 'nothing_to_cover', 409)
    total = sum((d for _, d in plan), ZERO)
    account = CreditAccount.objects.create(branch=req.branch, patient=req.patient, approved_amount=total, balance=total, due_date=req.due_date, approved_by=user)
    for b, due in plan:
        CreditBill.objects.create(account=account, bill=b, amount=due)
    for b, _ in plan:
        pay.sync_state(b, user)                         # existing rule: covered -> PAID -> (medicines bill) finalize_dispense once; stock short -> rollback
    req.status, req.decided_by, req.decided_at, req.decision_note, req.account = 'APPROVED', user, timezone.now(), (note or '')[:300], account
    req.save()
    pay._audit(user, 'CREATE', account, f"Credit approved for {req.patient}",
               f"{total} on {', '.join(b.bill_number for b, _ in plan)}; requested by {pay._who(req.requested_by)}; approved by {pay._who(user)}; {note}", req.branch)
    return req


@transaction.atomic
def reject(user, request_id, note=''):
    req = CreditRequest.objects.select_for_update().filter(pk=request_id).first()
    if req is None:
        raise ClinicalError("Request not found.", 'not_found', 404)
    if req.status != 'REQUESTED':
        raise ClinicalError(f"This request is already {req.status.lower()}.", 'decided', 409)
    if req.requested_by_id == user.pk:
        raise ClinicalError("You cannot decide your own credit request.", 'self_approval', 403)
    req.status, req.decided_by, req.decided_at, req.decision_note = 'REJECTED', user, timezone.now(), (note or '')[:300]
    req.save()
    pay._audit(user, 'UPDATE', req, f"Credit rejected for {req.patient}", f"requested by {pay._who(req.requested_by)}; rejected by {pay._who(user)}; {note}", req.branch)
    return req


# ───────────────────────── paying the credit back (pharmacy, no approval) ─────────────────────────

@transaction.atomic
def pay_credit(user, account_id, amount, method, upi_reference='', *, client_key=None, amount_received=None):
    """Returns (group, [payments], created). Oldest credit bill is paid first; one receipt per bill."""
    amount = pay._amount(amount)
    method, ref = pay._method(method, upi_reference)
    if client_key:
        old = Payment.objects.filter(credit_account_id=account_id, client_key__startswith=f"{client_key}:").order_by('payment_id')
        if old.exists():
            first = old.first()
            return first.settlement, list(first.settlement.payments.all()) if first.settlement else list(old), False
    received, excess = pay._received(amount, amount_received, method)
    acc = CreditAccount.objects.select_for_update().select_related('branch', 'patient').filter(pk=account_id).first()
    if acc is None:
        raise ClinicalError("Credit account not found.", 'not_found', 404)
    if acc.status != 'OPEN' or acc.balance <= 0:
        raise ClinicalError("This credit is already fully paid.", 'already_paid', 409)
    if amount > acc.balance:
        raise ClinicalError(f"Amount is more than the credit balance of {acc.balance}.", 'overpayment', 400, {'balance': str(acc.balance)})
    links = list(CreditBill.objects.select_related('bill').filter(account=acc).order_by('bill__created_at', 'bill_id'))
    for l in links:
        PharmacyBill.objects.select_for_update().filter(pk=l.bill_id).first()          # lock the bills in a fixed order
    group = SettlementGroup.objects.create(branch=acc.branch, consultation_id=links[0].bill.consultation_id, total=amount, method=method, created_by=user)
    left, out = amount, []
    for l in links:
        if left <= 0:
            break
        take = min(remaining(l), left)
        if take <= 0:
            continue
        try:
            with transaction.atomic():
                p = pay._create(user, acc.branch, 'PAYMENT', take, method, ref, 'PHARMACY', bill=l.bill, settlement=group,
                                client_key=f"{client_key}:{l.bill_id}" if client_key else None, notes=f"Credit #{acc.account_id}", credit_account=acc)
        except IntegrityError:
            raise ClinicalError("This payment was already saved. Reload and check.", 'duplicate', 409)
        out.append(p)
        left -= take
    CreditAccount.objects.filter(pk=acc.pk).update(balance=acc.balance - amount, status='CLOSED' if acc.balance - amount <= 0 else 'OPEN')
    acc.refresh_from_db()
    if excess > 0 and out:
        from reception import change_due as cdue
        main = max(out, key=lambda x: x.amount)
        cdue.create_change_due(user, acc.branch, applied=amount, received=received, patient=acc.patient, pharmacy_bill=main.bill, payment=main)
    pay._audit(user, 'CREATE', group, f"Credit #{acc.account_id} payment", f"{amount} by {method} over {len(out)} bill(s): "
               + ', '.join(f"{p.receipt_number}={p.amount}" for p in out) + f"; credit balance now {acc.balance}; collected by {pay._who(user)}", acc.branch)
    return group, out, True


# ───────────────────────── reports ─────────────────────────

def account_row(a):
    due_today = a.due_date is not None and a.due_date < timezone.localdate() and a.balance > 0
    age = (timezone.now() - a.approved_at).days
    return {'account_id': a.account_id, 'patient_id': a.patient_id, 'patient_name': str(a.patient), 'branch_id': a.branch_id,
            'approved_amount': str(_d(a.approved_amount).quantize(ZERO)), 'balance': str(_d(a.balance).quantize(ZERO)),
            'paid': str((_d(a.approved_amount) - _d(a.balance)).quantize(ZERO)), 'status': a.status, 'due_date': a.due_date.isoformat() if a.due_date else None,
            'overdue': due_today, 'age_days': age, 'age_band': '0-30' if age <= 30 else '31-60' if age <= 60 else '61-90' if age <= 90 else '90+',
            'approved_by': getattr(a.approved_by, 'username', ''), 'approved_at': a.approved_at.isoformat()}


def outstanding(qs):
    rows = [account_row(a) for a in qs.filter(status='OPEN').select_related('patient', 'approved_by')]
    bands = {}
    for r in rows:
        bands[r['age_band']] = bands.get(r['age_band'], ZERO) + _d(r['balance'])
    return {'results': rows, 'total': str(sum((_d(r['balance']) for r in rows), ZERO).quantize(ZERO)),
            'by_age': {k: str(v.quantize(ZERO)) for k, v in bands.items()}}


def statement(acc):
    req = getattr(acc, 'request', None)
    bills = [{'bill_id': l.bill_id, 'bill_number': l.bill.bill_number, 'kind': l.bill.bill_kind, 'on_credit': str(_d(l.amount).quantize(ZERO)),
              'still_owed': str(remaining(l).quantize(ZERO))} for l in acc.credit_bills.select_related('bill')]
    pays = [pay.payment_dict(p) for p in acc.payments.select_related('collected_by').order_by('payment_id')]
    return {**account_row(acc), 'bills': bills, 'payments': pays,
            'responsible': ({'name': req.responsible_name, 'phone': req.responsible_phone, 'relation': req.responsible_relation, 'reason': req.reason,
                             'requested_by': getattr(req.requested_by, 'username', '')} if req else None)}


def reconcile(branch=None):
    """credit balance = approved - payments; the bills' credit adds up to the approved amount; closed means zero."""
    problems = []
    qs = CreditAccount.objects.all()
    if branch is not None:
        qs = qs.filter(branch=branch)
    for a in qs:
        paid = pay._sum(Payment.objects.filter(credit_account=a, kind='PAYMENT'))
        if _d(a.balance) != _d(a.approved_amount) - paid:
            problems.append({'account_id': a.account_id, 'problem': 'Balance is not approved amount minus payments', 'balance': str(a.balance),
                             'expected': str(_d(a.approved_amount) - paid)})
        on_bills = _d(CreditBill.objects.filter(account=a).aggregate(s=Sum('amount'))['s'])
        if on_bills != _d(a.approved_amount):
            problems.append({'account_id': a.account_id, 'problem': 'Bills on this credit do not add up to the approved amount'})
        if (a.status == 'CLOSED') != (_d(a.balance) == 0):
            problems.append({'account_id': a.account_id, 'problem': 'Status does not match the balance'})
    return problems
