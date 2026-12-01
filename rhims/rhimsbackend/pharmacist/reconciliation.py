# pharmacist/reconciliation.py — Stage 9: runs the existing reconciles + the data checks and records the result.
"""
Three kinds of run, each recorded as one ReconciliationRun row:

  STOCK     bedside.reconcile (stock logs <-> bill lines <-> completions)  +  stock invariants
  PAYMENTS  payments.reconcile (ledger <-> bills <-> stay accounts)  +  credit.reconcile  +  paid-amount checks
  DATA      no patient line sourced from a price-pending / unpriced batch

The reconciles themselves are NOT rewritten. The one exception is `payments_reconcile_bulk`: pay.reconcile() asks the database
about every bill one at a time (about eight queries per bill), which does not scale to a nightly run over a whole branch. The bulk
version reads the same facts with a handful of grouped queries and applies exactly the same rules. A test proves its output is
identical to pay.reconcile() on healthy and on corrupted data; pay.reconcile() and its endpoint stay as they are.
"""
import logging
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone

from administration.audit import log_audit
from pharmacist import data_checks as dc, payments as pay
from pharmacist.models import (
    Cancellation, CreditBill, DepositApplication, Payment, PharmacyBill, ReconciliationRun, StayAccount, WaiverBill,
)

logger = logging.getLogger(__name__)

KINDS = ('STOCK', 'PAYMENTS', 'DATA')
MAX_STORED_PROBLEMS = 200                 # details JSON stays small; problem_count always holds the true number
MAX_MESSAGE = 300
ZERO = Decimal('0.00')
_ZERO0 = Decimal('0')                     # what _sum() returns for "no rows" — kept so str() output matches pay.reconcile() exactly


# ───────────────────────── bulk version of payments.reconcile ─────────────────────────

def _by(qs, key, field='amount'):
    return {r[key]: pay._d(r['t']) for r in qs.values(key).annotate(t=Sum(field)) if r[key] is not None}


def payments_reconcile_bulk(branch=None):
    """Same problems, same order, same keys and values as payments.reconcile(branch) — with a fixed number of queries."""
    problems = []
    bills = PharmacyBill.objects.exclude(payment_state__isnull=True)
    if branch is not None:
        bills = bills.filter(branch=branch)
    bills = list(bills)

    refunds = Payment.objects.filter(kind='REFUND')
    if branch is not None:
        refunds = refunds.filter(branch=branch)
    refunds = list(refunds.select_related('bill'))

    ids = {b.pk for b in bills} | {r.bill_id for r in refunds if r.bill_id}
    base = Payment.objects.filter(bill_id__in=ids)
    paid_in = _by(base.filter(kind='PAYMENT'), 'bill_id')
    refunded = _by(base.filter(kind='REFUND'), 'bill_id')
    applied = _by(DepositApplication.objects.filter(bill_id__in=ids), 'bill_id')
    waived = _by(WaiverBill.objects.filter(bill_id__in=ids, waiver__status='APPROVED'), 'bill_id')
    credit_amount = dict(CreditBill.objects.filter(bill_id__in=ids).values_list('bill_id', 'amount'))
    credit_back = _by(base.filter(kind='PAYMENT', credit_account__isnull=False), 'bill_id')
    cancelled_any = set(Cancellation.objects.filter(bill_id__in=ids).values_list('bill_id', flat=True))

    def cash_net(bill_id):
        return paid_in.get(bill_id, _ZERO0) - refunded.get(bill_id, _ZERO0)

    for b in bills:
        # legacy_base() is always ZERO for a ledger bill (payment_state is not None) — the only bills this loop sees.
        credit_open = ZERO
        if b.pk in credit_amount:
            credit_open = max(pay._d(credit_amount[b.pk]) - credit_back.get(b.pk, _ZERO0), ZERO)
        paid = ZERO + cash_net(b.pk) + applied.get(b.pk, _ZERO0) + credit_open + waived.get(b.pk, _ZERO0)
        if b.bill_status == 'CANCELLED':
            paid = ZERO
        total = pay._d(b.total_amount)
        if b.bill_status == 'CANCELLED':
            if cash_net(b.pk) != 0:
                problems.append({'bill': b.bill_number, 'problem': 'Cancelled bill still holds money', 'amount': str(cash_net(b.pk))})
            continue
        if paid > total:
            problems.append({'bill': b.bill_number, 'problem': 'Paid is more than the bill total', 'paid': str(paid), 'total': str(total)})
        expected = 'PAID' if (paid >= total and total > 0) else ('PARTIAL' if paid > 0 else 'UNPAID')
        if b.payment_state != expected:
            problems.append({'bill': b.bill_number, 'problem': f"State is {b.payment_state} but the ledger says {expected}"})
        if b.bill_status == 'PAID' and expected != 'PAID':
            problems.append({'bill': b.bill_number, 'problem': 'Bill is PAID but is not fully paid in the ledger'})

    for r in refunds:
        if r.bill and cash_net(r.bill_id) < 0 and r.bill_id not in cancelled_any:
            problems.append({'bill': r.bill.bill_number, 'problem': 'Refunded more than was paid'})

    accounts = StayAccount.objects.all()
    if branch is not None:
        accounts = accounts.filter(branch=branch)
    acc_ids = [a.pk for a in accounts]
    dep_in = _by(Payment.objects.filter(account_id__in=acc_ids, kind='ADVANCE_DEPOSIT'), 'account_id')
    dep_out = _by(DepositApplication.objects.filter(deposit__account_id__in=acc_ids), 'deposit__account_id')
    dep_ref = _by(Payment.objects.filter(account_id__in=acc_ids, kind='REFUND', bill__isnull=True), 'account_id')
    for acc in accounts:
        available = dep_in.get(acc.pk, _ZERO0) - dep_out.get(acc.pk, _ZERO0) - dep_ref.get(acc.pk, _ZERO0)
        if available < 0:
            problems.append({'account': acc.account_id, 'problem': 'More deposit applied than was received'})
    return problems


def _payments_bulk_normalised(branch=None):
    return dc.normalise_payments(payments_reconcile_bulk(branch), 'ledger')


KIND_CHECKS = {
    'STOCK': (('stock_reconcile', dc.stock_reconcile), ('stock_invariants', dc.check_stock_invariants)),
    'PAYMENTS': (('payments_reconcile', _payments_bulk_normalised), ('credit_reconcile', dc.credit_reconcile), ('paid_amounts', dc.check_paid_amounts)),
    'DATA': (('price_pending_sources', dc.check_price_pending_sources),),
}


# ───────────────────────── running and recording ─────────────────────────

def _store(problems):
    keep = []
    for p in problems[:MAX_STORED_PROBLEMS]:
        keep.append({'code': str(p.get('code', ''))[:60], 'message': str(p.get('message', ''))[:MAX_MESSAGE], 'ref': p.get('ref') or {}})
    return keep


def run_kind(branch, kind, user=None, trigger='SCHEDULED'):
    """Run one kind for one branch and record it. A check that crashes marks the run FAILED (and is listed in its details)."""
    if kind not in KINDS:
        raise ValueError(f"Unknown reconciliation kind: {kind}")
    started = timezone.now()
    problems, crashed = [], False
    for name, fn in KIND_CHECKS[kind]:
        try:
            problems.extend(fn(branch))
        except Exception as exc:                                       # noqa: BLE001 — one broken check must not hide the others
            logger.exception("reconciliation %s/%s failed for branch %s", kind, name, getattr(branch, 'pk', None))
            crashed = True
            problems.append({'code': 'check_failed', 'message': f"Check '{name}' could not run: {type(exc).__name__}", 'ref': {'check': name}})
    status = 'FAILED' if crashed else ('MISMATCH' if problems else 'CLEAN')
    run = ReconciliationRun.objects.create(branch=branch, kind=kind, status=status, problem_count=len(problems), details=_store(problems),
                                           trigger=trigger, run_by=user, started_at=started, finished_at=timezone.now())
    log_audit(user, 'Pharmacy', 'CREATE', run, label=f"Reconciliation {kind}: {status}",
              extra=f"{trigger} run, {len(problems)} problem(s)" + (f", {len(problems) - MAX_STORED_PROBLEMS} not stored" if len(problems) > MAX_STORED_PROBLEMS else ''),
              branch=branch)
    return run


def run_branch(branch, user=None, trigger='SCHEDULED', kinds=KINDS):
    return [run_kind(branch, k, user, trigger) for k in kinds]


def raise_alert(run):
    """In-app alert (D61/H7) for the pharmacist and manager when a SCHEDULED run found something or could not run."""
    from clinical import safety
    from clinical.models import SafetyEventKind
    label = dict(ReconciliationRun.KIND_CHOICES)[run.kind]
    if run.status == 'FAILED':
        kind, text = SafetyEventKind.RECON_JOB_FAILED, f"{label} reconciliation could not run. Open the Reconciliation page and check the nightly job."
    elif run.status == 'MISMATCH':
        kind, text = SafetyEventKind.RECON_MISMATCH, f"{label} reconciliation found {run.problem_count} problem(s). Open the Reconciliation page."
    else:
        return None
    from datetime import timedelta
    from clinical.models import SafetyEvent
    if SafetyEvent.objects.filter(branch=run.branch, kind=kind, message=text[:400], created_at__gte=timezone.now() - timedelta(hours=6)).exists():
        return None                                                     # idempotent: running the job twice does not alert twice
    try:
        return safety.record_event(run.branch, kind, text, 'danger')
    except Exception:                                                   # noqa: BLE001 — alerting must never break the job
        logger.exception("could not raise reconciliation alert")
        return None


# ───────────────────────── reading ─────────────────────────

def run_dict(run, with_problems=True):
    d = {'run_id': run.run_id, 'kind': run.kind, 'status': run.status, 'problem_count': run.problem_count, 'trigger': run.trigger,
         'run_by': getattr(run.run_by, 'username', None), 'started_at': run.started_at.isoformat(),
         'finished_at': run.finished_at.isoformat() if run.finished_at else None,
         'truncated': run.problem_count > len(run.details or [])}
    if with_problems:
        d['problems'] = run.details or []
    return d


def latest(branch):
    """{kind: newest run or None} for one branch — three queries at most."""
    out = {}
    for kind in KINDS:
        out[kind] = ReconciliationRun.objects.filter(branch=branch, kind=kind).select_related('run_by').first()
    return out


def last_scheduled_run_at(branch=None):
    qs = ReconciliationRun.objects.filter(trigger='SCHEDULED')
    if branch is not None:
        qs = qs.filter(branch=branch)
    row = qs.order_by('-started_at').values_list('started_at', flat=True).first()
    return row
