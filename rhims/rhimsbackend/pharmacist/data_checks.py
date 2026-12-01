# pharmacist/data_checks.py — Stage 9: read-only data integrity checks.
"""
Every function returns a list of problems, each {'code', 'message', 'ref'}; an empty list means clean. Nothing here writes.

  1. check_price_pending_sources  — no patient-usage / billing line sourced from a price-pending or unpriced batch.
                                    (The pharmacist DEPARTMENT-issue `use/` flow may still use price-pending stock on purpose and
                                    writes no patient line, so it is never flagged.)
  2. check_stock_invariants       — no negative quantity, and allocated_quantity never above quantity, on medicine,
                                    general-item and supply batches.
  3. check_paid_amounts           — for ledger bills paid_amount == PAYMENT − REFUND + deposit applications (+ credit / waiver
                                    cover); a legacy PAID bill needs no ledger rows but must really be paid; no orphan or
                                    non-positive ledger rows; no deposit applied beyond what the deposit holds.
  4. the two existing reconciles (bedside.reconcile, payments.reconcile) and credit.reconcile, normalised to the same shape.

check_all(branch) runs 1-4. pharmacist/reconciliation.py groups the same functions into STOCK / PAYMENTS / DATA runs.
"""
from decimal import Decimal

from django.db.models import F, Q, Sum

from pharmacist import bedside, credit, payments as pay
from pharmacist.models import (
    CreditBill, DepositApplication, GeneralItemBatch, MedicineBatch, Payment, PharmacyBill, PharmacyBillAdministeredItem,
    PharmacyBillSupplyItem, SupplyBatch, SupplyUsageLog, WaiverBill,
)

MAX_PROBLEMS_PER_CHECK = 500          # a runaway corruption must not make a nightly run unbounded


def _d(v):
    return Decimal(str(v if v is not None else 0))


def _p(code, message, **ref):
    return {'code': code, 'message': message, 'ref': ref}


def _cap(problems):
    if len(problems) > MAX_PROBLEMS_PER_CHECK:
        extra = len(problems) - MAX_PROBLEMS_PER_CHECK
        problems = problems[:MAX_PROBLEMS_PER_CHECK] + [_p('truncated', f"{extra} more problems not listed.", truncated=extra)]
    return problems


# ───────────────────────── 1. price-pending sources ─────────────────────────

def _unpriced_supply_batch(b):
    return b.price_pending or b.mrp is None or _d(b.mrp) <= 0


def check_price_pending_sources(branch=None):
    problems = []
    lines = PharmacyBillSupplyItem.objects.select_related('batch', 'bill', 'supply_item')
    if branch is not None:
        lines = lines.filter(bill__branch=branch)
    for l in lines.filter(Q(batch__price_pending=True) | Q(batch__mrp__isnull=True) | Q(batch__mrp__lte=0)):
        problems.append(_p('line_from_unpriced_batch',
                           f"Supply line #{l.pk} ({l.supply_item.name}) on bill {l.bill.bill_number} comes from batch {l.batch.batch_number}, which has no valid price.",
                           bill_id=l.bill_id, line=l.pk, batch=l.batch_id))
    logs = SupplyUsageLog.objects.filter(source='NURSE', billable=True).select_related('batch', 'supply_item')
    if branch is not None:
        logs = logs.filter(supply_item__branch=branch)
    for u in logs.filter(Q(batch__price_pending=True) | Q(batch__mrp__isnull=True) | Q(batch__mrp__lte=0)):
        problems.append(_p('usage_from_unpriced_batch',
                           f"Patient supply usage #{u.pk} ({u.supply_item.name}) was taken from batch {u.batch.batch_number}, which has no valid price.",
                           usage_log=u.pk, batch=u.batch_id))
    adm = PharmacyBillAdministeredItem.objects.select_related('medicine', 'bill').filter(unit_mrp__lte=0)
    if branch is not None:
        adm = adm.filter(bill__branch=branch)
    for l in adm:
        problems.append(_p('line_without_price', f"Administered line #{l.pk} ({l.medicine.name}) on bill {l.bill.bill_number} has no price.",
                           bill_id=l.bill_id, line=l.pk))
    return _cap(problems)


# ───────────────────────── 2. stock invariants ─────────────────────────

def check_stock_invariants(branch=None):
    problems = []
    specs = (
        ('medicine', MedicineBatch, 'medicine__branch', 'medicine__name', True),
        ('general item', GeneralItemBatch, 'general_item__branch', 'general_item__name', True),
        ('supply', SupplyBatch, 'supply_item__branch', 'supply_item__name', False),
    )
    for label, model, branch_path, name_path, has_alloc in specs:
        qs = model.objects.all()
        if branch is not None:
            qs = qs.filter(**{branch_path: branch})
        bad = Q(quantity__lt=0)
        if has_alloc:
            bad |= Q(allocated_quantity__lt=0) | Q(allocated_quantity__gt=F('quantity'))
        for b in qs.filter(bad).values('pk', 'batch_number', 'quantity', name_path, *(['allocated_quantity'] if has_alloc else [])):
            alloc = b.get('allocated_quantity')
            if b['quantity'] < 0:
                code, msg = 'negative_quantity', f"{label.capitalize()} batch {b['batch_number']} ({b[name_path]}) has a negative quantity ({b['quantity']})."
            elif alloc is not None and alloc < 0:
                code, msg = 'negative_allocation', f"{label.capitalize()} batch {b['batch_number']} ({b[name_path]}) has a negative allocation ({alloc})."
            else:
                code, msg = 'allocated_above_quantity', (f"{label.capitalize()} batch {b['batch_number']} ({b[name_path]}) has {alloc} allocated "
                                                         f"but only {b['quantity']} in stock.")
            problems.append(_p(code, msg, batch=b['pk'], kind=label.replace(' ', '_')))
    return _cap(problems)


# ───────────────────────── 3. paid amounts ─────────────────────────

def _by(qs, key, field='amount'):
    return {r[key]: _d(r['t']) for r in qs.values(key).annotate(t=Sum(field)) if r[key] is not None}


def check_paid_amounts(branch=None):
    problems = []
    bills = PharmacyBill.objects.exclude(bill_status='CANCELLED')
    pays = Payment.objects.filter(bill__isnull=False)
    deps = DepositApplication.objects.all()
    if branch is not None:
        bills = bills.filter(branch=branch)
        pays = pays.filter(branch=branch)
        deps = deps.filter(bill__branch=branch)
    paid_in = _by(pays.filter(kind='PAYMENT'), 'bill_id')
    refunded = _by(pays.filter(kind='REFUND'), 'bill_id')
    applied = _by(deps, 'bill_id')
    has_cover = set(CreditBill.objects.values_list('bill_id', flat=True)) | set(
        WaiverBill.objects.filter(waiver__status='APPROVED').values_list('bill_id', flat=True))

    for b in bills.filter(Q(payment_state__isnull=False) | Q(bill_status='PAID')):
        total, paid = _d(b.total_amount), pay.paid_amount(b)
        if b.payment_state is not None:
            if b.pk not in has_cover:
                expected = paid_in.get(b.pk, 0) - refunded.get(b.pk, 0) + applied.get(b.pk, 0)
                if _d(expected) != paid:
                    problems.append(_p('paid_amount_drift',
                                       f"Bill {b.bill_number}: paid amount is {paid} but payments − refunds + deposits is {_d(expected)}.",
                                       bill_id=b.pk, paid=str(paid), expected=str(_d(expected))))
        elif b.bill_status == 'PAID' and paid < total:
            problems.append(_p('legacy_paid_short', f"Legacy bill {b.bill_number} is marked PAID but only {paid} of {total} is recorded.",
                               bill_id=b.pk, paid=str(paid), total=str(total)))
        elif b.payment_state is None and b.pk in paid_in and not Payment.objects.filter(bill=b, kind='PAYMENT', amount__gt=0).exists():
            problems.append(_p('ledger_rows_without_amount', f"Bill {b.bill_number} has payment rows with no amount.", bill_id=b.pk))

    all_pay = Payment.objects.all() if branch is None else Payment.objects.filter(branch=branch)
    for p in all_pay.filter(amount__lte=0):
        problems.append(_p('payment_not_positive', f"Payment {p.receipt_number or p.payment_id} has an amount of {p.amount}; amounts must be positive.",
                           payment=p.payment_id))
    orphans = all_pay.filter(bill__isnull=True, account__isnull=True, settlement__isnull=True, credit_account__isnull=True)
    for p in orphans:
        problems.append(_p('payment_without_target', f"Payment {p.receipt_number or p.payment_id} is not linked to any bill, account or settlement.",
                           payment=p.payment_id))

    dep_qs = Payment.objects.filter(kind='ADVANCE_DEPOSIT')
    if branch is not None:
        dep_qs = dep_qs.filter(branch=branch)
    used = _by(DepositApplication.objects.filter(deposit__in=dep_qs), 'deposit_id')
    for d in dep_qs.filter(pk__in=used.keys()):
        if used[d.pk] > _d(d.amount):
            problems.append(_p('deposit_over_applied', f"Deposit {d.receipt_number or d.payment_id} of {d.amount} has {used[d.pk]} applied to bills.",
                               payment=d.payment_id))
    return _cap(problems)


# ───────────────────────── 4. the existing reconciles, normalised ─────────────────────────

def _slug(text):
    return ''.join(c if c.isalnum() else '_' for c in text.lower()).strip('_')[:40] or 'problem'


def normalise_stock(problems):
    return [_p(p['code'], p['message'], **(p.get('ref') or {})) for p in problems]


def normalise_payments(problems, prefix='ledger'):
    """payments.reconcile / credit.reconcile return {'bill'|'account'|'account_id', 'problem', ...}; give them code/message/ref."""
    numbers = {p['bill'] for p in problems if p.get('bill')}
    ids = dict(PharmacyBill.objects.filter(bill_number__in=numbers).values_list('bill_number', 'pk')) if numbers else {}
    out = []
    for p in problems:
        who = p.get('bill') or (f"account {p['account']}" if p.get('account') else f"credit account {p.get('account_id')}")
        ref = {k: v for k, v in p.items() if k not in ('problem',)}
        if p.get('bill') in ids:
            ref['bill_id'] = ids[p['bill']]
        out.append(_p(f"{prefix}_{_slug(p['problem'])}", f"{who}: {p['problem']}", **ref))
    return out


def stock_reconcile(branch=None):
    return normalise_stock(bedside.reconcile(branch))


def payments_reconcile(branch=None):
    return normalise_payments(pay.reconcile(branch), 'ledger')


def credit_reconcile(branch=None):
    return normalise_payments(credit.reconcile(branch), 'credit')


CHECKS = (
    ('price_pending_sources', check_price_pending_sources),
    ('stock_invariants', check_stock_invariants),
    ('paid_amounts', check_paid_amounts),
    ('stock_reconcile', stock_reconcile),
    ('payments_reconcile', payments_reconcile),
    ('credit_reconcile', credit_reconcile),
)


def check_all(branch=None):
    """{check_name: [problems]} for every check. One failing check function is reported, not raised, so the others still run."""
    out = {}
    for name, fn in CHECKS:
        try:
            out[name] = fn(branch)
        except Exception as exc:                                  # noqa: BLE001 — a broken check is itself a finding
            out[name] = [_p('check_failed', f"Check '{name}' crashed: {exc!r}"[:300], check=name)]
    return out


def problem_count(results):
    return sum(len(v) for v in results.values())
