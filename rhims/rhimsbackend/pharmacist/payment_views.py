# pharmacist/payment_views.py — Stage 6B endpoints: payments, settlement, deposits, receipts, cancel-and-refund, reconciliation.
"""
  POST payments/pay/                       one payment on one issued bill                       pharmacist (admin)
  POST payments/settle/                    ONE collection across the medicines + treatment/discharge bill      pharmacist (admin)
  GET  payments/settlement/<consultation_id>/   the settlement page data: payable bills, history, deposits
  GET  payments/bill/<bill_id>/            payment history of one bill
  GET  payments/receipt/<payment_id>/      receipt / deposit receipt / refund note print data (no internal-only data, R15)
  POST payments/apply-deposit/             use unapplied deposit to pay an issued pharmacy bill
  POST bills/<bill_id>/cancel-refund/      cancel items / the whole bill and refund (window decides: now, or manager approval)
  GET  refund-requests/                    POST refund-requests/<id>/approve|reject/          manager (admin)
  GET  payments/reconcile/                 ledger vs bills vs stay accounts (own branch; group admin ?branch=<id>)   manager (admin)
Reception: POST deposits/  GET deposits/<consultation_id>/  GET deposits/receipt/<payment_id>/ (reception cannot collect BILL payments).
"""
import logging

from administration.print_utils import branch_print_header
from rest_framework import status as http
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from authentication.permissions import _get_role
from authentication.utils import get_user_branch_any, is_group_admin_user, scope_queryset_to_branch
from clinical.services import ClinicalError
from doctor.models import Consultation
from pharmacist import payments as pay
from pharmacist import stay_billing as sb
from pharmacist.models import Payment, PharmacyBill, RefundRequest, StayAccount
from pharmacist.stay_bill_views import api

logger = logging.getLogger(__name__)


def _report_branch(request):
    """
    The branch a read-only report is computed for (Stage 10, commit 1). Never None, so a report can never span branches.
      - branch staff: always their own branch (a ?branch= they pass is ignored);
      - group admin: must pick one with ?branch=<id>; missing -> 400 'branch_required', unknown -> 400 'invalid_branch';
      - a user with no branch at all fails closed (403), it never falls back to "everything".
    """
    if is_group_admin_user(request.user):
        raw = request.query_params.get('branch')
        if raw in (None, '', 'null'):
            raise ClinicalError("Choose a branch (?branch=<id>) to run this check.", 'branch_required', 400)
        from administration.models import Branch
        try:
            branch = Branch.objects.filter(pk=int(raw)).first()
        except (TypeError, ValueError):
            branch = None
        if branch is None:
            raise ClinicalError("That branch does not exist.", 'invalid_branch', 400)
        return branch
    branch = get_user_branch_any(request.user)
    if branch is None:
        raise ClinicalError("Your account has no branch.", 'no_branch', 403)
    return branch


def _role_perm(*roles, message="Access denied."):
    class _P(BasePermission):
        def has_permission(self, request, view):
            return _get_role(request.user) in roles
    _P.message = message
    return _P


CanCollect = _role_perm('pharmacist', 'admin', message="Only the pharmacy can collect bill payments.")
# Reception collects the STAY bills (treatment / interim / top-up / discharge) - never the prescribed-medicines bills, never refunds.
CanCollectStay = _role_perm('pharmacist', 'admin', 'receptionist', message="Only reception or the pharmacy can collect bill payments.")
RECEPTION_KINDS = ('TREATMENT', 'OP_TREATMENT', 'INTERIM', 'TOPUP', 'FINAL')


def _reception_scope(request, bill):
    if _get_role(request.user) == 'receptionist' and bill.bill_kind not in RECEPTION_KINDS:
        raise ClinicalError("Reception collects the stay bills only. Medicine bills are paid at the pharmacy.", 'forbidden', 403)
CanView = _role_perm('pharmacist', 'manager', 'admin', 'receptionist')
CanDecide = _role_perm('manager', 'admin', message="Only a manager can decide refund requests.")
CanDeposit = _role_perm('receptionist', 'admin', message="Only reception can take advance deposits.")
PharmacyOrManager = _role_perm('pharmacist', 'manager', 'admin')


def _bills(request):
    qs = PharmacyBill.objects.select_related('patient', 'branch', 'consultation')
    return scope_queryset_to_branch(qs, request.user, branch_field='branch', branch_id=request.query_params.get('branch'))


def _bill(request, bill_id):
    b = _bills(request).filter(pk=bill_id).first()
    if b is None:
        raise ClinicalError("Bill not found.", 'not_found', 404)
    return b


def _m(v):
    return str(pay._d(v).quantize(pay.ZERO))


def cr_info(b):
    from pharmacist import credit as _cr                       # Stage 6D: None, or {'account_id', 'open'} — shown on screen only
    return _cr.credit_of_bill(b)


def _bill_row(b):
    paid = pay.paid_amount(b)
    return {'bill_id': b.bill_id, 'bill_number': b.bill_number, 'kind': b.bill_kind, 'status': b.bill_status,
            'payment_state': b.payment_state or ('PAID' if paid >= b.total_amount > 0 else 'UNPAID' if paid <= 0 else 'PARTIAL'),
            'total': _m(b.total_amount), 'paid': _m(paid), 'balance': _m(pay.balance(b)),
            'partial_allowed': b.bill_kind in pay.LEDGER_KINDS, 'created_at': b.created_at.isoformat(),
            'refund_window_open': pay.window_open(b), 'refund_window_seconds_left': pay.window_seconds_left(b),
            'credit': cr_info(b)}


def _change_due_of(*payments):
    """ON-SCREEN only (Stage 6C): the change due the cashier must hand back, if this collection created one."""
    from reception import change_due as cdue
    from reception.models import ChangeDue
    cd = ChangeDue.objects.filter(payment__in=[p for p in payments if p]).select_related('patient', 'collected_by').first()
    return cdue.row(cd) if cd else None


def _payment_rows(qs):
    return [pay.payment_dict(p) for p in qs.select_related('collected_by')]


def _scoped_consultation(request, consultation_id):
    qs = scope_queryset_to_branch(Consultation.objects.filter(pk=consultation_id).select_related('patient__branch'), request.user,
                                  branch_field='patient__branch', branch_id=request.query_params.get('branch'))
    c = qs.first()
    if c is None:
        raise ClinicalError("Patient not found.", 'not_found', 404)
    return c


class PayView(APIView):
    permission_classes = [IsAuthenticated, CanCollectStay]

    @api
    def post(self, request):
        d = request.data
        bill = _bill(request, d.get('bill_id') or 0)
        _reception_scope(request, bill)
        p, created = pay.record_payment(request.user, bill.pk, d.get('amount'), d.get('method'), d.get('upi_reference'),
                                        client_key=(d.get('client_key') or None), notes=d.get('notes') or '', amount_received=d.get('amount_received'))
        bill.refresh_from_db()
        return Response({'payment': pay.payment_dict(p), 'bill': _bill_row(bill), 'created': created, 'change_due': _change_due_of(p)},
                        status=http.HTTP_201_CREATED if created else http.HTTP_200_OK)


class SettleView(APIView):
    permission_classes = [IsAuthenticated, CanCollectStay]

    @api
    def post(self, request):
        d = request.data
        ids = d.get('bill_ids') or []
        for i in ids:
            _reception_scope(request, _bill(request, i))
        group, payments, created = pay.settle(request.user, ids, d.get('amount'), d.get('method'), d.get('upi_reference'),
                                              split=d.get('split'), client_key=(d.get('client_key') or None), amount_received=d.get('amount_received'))
        return Response({'settlement_id': group.group_id if group else None, 'payments': [pay.payment_dict(p) for p in payments],
                         'bills': [_bill_row(PharmacyBill.objects.get(pk=i)) for i in ids], 'created': created, 'change_due': _change_due_of(*payments)},
                        status=http.HTTP_201_CREATED if created else http.HTTP_200_OK)


class SettlementPageView(APIView):
    permission_classes = [IsAuthenticated, CanView]

    @api
    def get(self, request, consultation_id):
        c = _scoped_consultation(request, consultation_id)
        bills = PharmacyBill.objects.filter(consultation=c).exclude(bill_status__in=('DRAFT', 'OPEN', 'READY')).order_by('bill_date', 'bill_id')
        if _get_role(request.user) == 'receptionist':
            bills = bills.filter(bill_kind__in=RECEPTION_KINDS)
        rows = [_bill_row(b) for b in bills]
        account = StayAccount.objects.filter(consultation=c).first()
        dep_total, dep_free = pay.account_deposits(c.pk)
        return Response({
            'consultation_id': c.pk, 'patient_id': c.patient_id, 'patient_name': f"{c.patient.first_name} {c.patient.last_name}".strip(),
            'bills': rows, 'medicines': [r for r in rows if not r['partial_allowed']], 'treatment': [r for r in rows if r['partial_allowed']],
            'deposits': {'received': str(dep_total), 'unapplied': str(dep_free), 'applied': str(dep_total - dep_free)},
            'payments': _payment_rows(Payment.objects.filter(bill__consultation=c) | Payment.objects.filter(account=account) if account
                                      else Payment.objects.filter(bill__consultation=c)),
        })


class BillPaymentsView(APIView):
    permission_classes = [IsAuthenticated, PharmacyOrManager]

    @api
    def get(self, request, bill_id):
        b = _bill(request, bill_id)
        lines = pay.line_rows(b) if b.bill_status in ('COMPLETED', 'PAID') else []
        return Response({'bill': _bill_row(b), 'payments': _payment_rows(Payment.objects.filter(bill=b)), 'lines': lines})


def _receipt(p):
    """Print data. Contains only what belongs on a paper receipt: never change due or internal notes (R15)."""
    if p.bill_id:
        b = p.bill
        patient = sb._patient_block(b)
        title = {'PAYMENT': 'Payment Receipt', 'REFUND': 'Refund Note'}[p.kind]
        bill = {'bill_number': b.bill_number, 'total': str(b.total_amount), 'paid_after': str(pay.paid_amount(b)), 'balance': str(pay.balance(b)),
                'cancelled': b.bill_status == 'CANCELLED'}
    else:
        c = p.account.consultation
        patient = {'name': f"{c.patient.first_name} {c.patient.last_name}".strip(), 'phone': c.patient.phone, 'patient_id': c.patient_id}
        title, bill = ('Deposit Refund Note' if p.kind == 'REFUND' else 'Advance Deposit Receipt'), None
    return {'title': title, 'receipt_number': p.receipt_number, 'kind': p.kind, 'amount': str(p.amount), 'method': 'ADJUSTMENT' if p.source else p.method,
            'upi_reference': p.upi_reference or None, 'date': p.collected_at.isoformat(), 'collected_by': sb._name(p.collected_by),
            'branch': branch_print_header(p.branch), 'patient': patient, 'bill': bill,
            'reason': p.notes.replace('Deposit refund: ', '').replace('Refund: ', '') if p.kind == 'REFUND' else None}


class ReceiptView(APIView):
    permission_classes = [IsAuthenticated, CanView]

    @api
    def get(self, request, payment_id):
        qs = scope_queryset_to_branch(Payment.objects.select_related('bill__patient', 'branch', 'collected_by', 'account__consultation__patient'),
                                      request.user, branch_field='branch', branch_id=request.query_params.get('branch'))
        p = qs.filter(pk=payment_id).first()
        if p is None:
            raise ClinicalError("Receipt not found.", 'not_found', 404)
        if _get_role(request.user) == 'receptionist' and not (p.kind == 'ADVANCE_DEPOSIT' or (p.bill_id and p.bill.bill_kind in RECEPTION_KINDS and p.kind == 'PAYMENT')):
            raise ClinicalError("Access denied.", 'forbidden', 403)
        return Response(_receipt(p))


class ApplyDepositView(APIView):
    permission_classes = [IsAuthenticated, CanCollectStay]

    @api
    def post(self, request):
        bill = _bill(request, request.data.get('bill_id') or 0)
        _reception_scope(request, bill)
        pay.apply_deposit(request.user, bill.pk, request.data.get('amount'))
        bill.refresh_from_db()
        return Response({'bill': _bill_row(bill)})


class RefundDepositView(APIView):
    permission_classes = [IsAuthenticated, CanCollect]

    @api
    def post(self, request):
        d = request.data
        c = _scoped_consultation(request, d.get('consultation_id') or 0)
        p, created = pay.refund_deposit(request.user, c.pk, d.get('amount'), d.get('method'), d.get('reason'), client_key=(d.get('client_key') or None))
        total, free = pay.account_deposits(c.pk)
        return Response({'payment': pay.payment_dict(p), 'deposits': {'received': _m(total), 'unapplied': _m(free)}, 'created': created},
                        status=http.HTTP_201_CREATED if created else http.HTTP_200_OK)


class CollectionsReportView(APIView):
    """Cash-basis collections from the ledger (what actually moved), by method. Manager / admin."""
    permission_classes = [IsAuthenticated, CanDecide]

    @api
    def get(self, request):
        import datetime as dt
        from django.utils import timezone
        try:
            day0 = dt.date.fromisoformat(request.query_params.get('from') or str(timezone.localdate()))
            day1 = dt.date.fromisoformat(request.query_params.get('to') or str(day0))
        except ValueError:
            raise ClinicalError("Dates must look like 2026-11-09.", 'invalid')
        tz = timezone.get_current_timezone()
        lo = timezone.make_aware(dt.datetime.combine(day0, dt.time.min), tz)
        hi = timezone.make_aware(dt.datetime.combine(day1 + dt.timedelta(days=1), dt.time.min), tz)
        qs = scope_queryset_to_branch(Payment.objects.all(), request.user, branch_field='branch', branch_id=request.query_params.get('branch'))
        from reception import change_due as cdue
        from reception.models import ChangeDue
        pending = scope_queryset_to_branch(ChangeDue.objects.filter(status='PENDING'), request.user, branch_field='branch', branch_id=request.query_params.get('branch'))
        # Stage 6C (D41): excess cash still owed to patients, shown apart from the ledger (which holds only applied amounts).
        return Response({'from': str(day0), 'to': str(day1), **pay.collections(qs, lo, hi),
                         'pending_change_due': str(cdue.pending_total(pending))})


class CancelRefundView(APIView):
    permission_classes = [IsAuthenticated, CanCollect]

    @api
    def post(self, request, bill_id):
        d, bill = request.data, _bill(request, bill_id)
        if d.get('preview'):
            pay._refundable_check(bill)
            scope, amount, chosen = pay.quote(bill, d.get('scope') or 'ITEMS', d.get('items'))
            return Response({'scope': scope, 'refund_amount': _m(amount), 'window_open': pay.window_open(bill),
                             'window_minutes': pay.refund_window_minutes(), 'needs_approval': not pay.window_open(bill),
                             'lines': [{'kind': k, 'line_id': ln.pk} for k, ln in chosen]})
        outcome, obj = pay.request_cancellation(request.user, bill.pk, d.get('scope') or 'ITEMS', d.get('items'), d.get('reason'), d.get('method'))
        bill.refresh_from_db()
        if outcome == 'DONE':
            return Response({'outcome': 'DONE', 'cancellation_id': obj.cancellation_id, 'amount_refunded': _m(obj.amount_refunded),
                             'refund_payment_id': obj.refund_payment_id, 'bill': _bill_row(bill)}, status=http.HTTP_201_CREATED)
        return Response({'outcome': 'PENDING_APPROVAL', 'request_id': obj.request_id, 'amount': _m(obj.amount), 'bill': _bill_row(bill),
                         'message': 'The refund window has passed. A manager must approve this.'}, status=http.HTTP_202_ACCEPTED)


def _req_row(r):
    return {'request_id': r.request_id, 'bill_id': r.bill_id, 'bill_number': r.bill.bill_number, 'scope': r.scope, 'items': r.items,
            'reason': r.reason, 'amount': _m(r.amount), 'status': r.status, 'requested_by': sb._name(r.requested_by),
            'requested_by_id': r.requested_by_id, 'requested_at': r.requested_at.isoformat(), 'decided_by': sb._name(r.decided_by),
            'decision_note': r.decision_note}


class RefundRequestListView(APIView):
    permission_classes = [IsAuthenticated, PharmacyOrManager]

    @api
    def get(self, request):
        qs = scope_queryset_to_branch(RefundRequest.objects.select_related('bill', 'requested_by', 'decided_by'), request.user,
                                      branch_field='branch', branch_id=request.query_params.get('branch'))
        if request.query_params.get('status'):
            qs = qs.filter(status=request.query_params['status'].upper())
        return Response({'results': [_req_row(r) for r in qs[:200]]})


class RefundDecisionView(APIView):
    permission_classes = [IsAuthenticated, CanDecide]

    @api
    def post(self, request, request_id, decision):
        r = scope_queryset_to_branch(RefundRequest.objects.filter(pk=request_id), request.user, branch_field='branch').first()
        if r is None:
            raise ClinicalError("Request not found.", 'not_found', 404)
        if decision == 'approve':
            r = pay.approve_request(request.user, r.pk, request.data.get('stock_actions') or {}, request.data.get('note') or '')
        else:
            r = pay.reject_request(request.user, r.pk, request.data.get('note') or '')
        return Response(_req_row(r))


class ReconcileView(APIView):
    permission_classes = [IsAuthenticated, CanDecide]

    @api
    def get(self, request):
        problems = pay.reconcile(_report_branch(request))
        return Response({'ok': not problems, 'problems': problems})


# ───────────────────────── reception: advance deposits ─────────────────────────

class DepositView(APIView):
    permission_classes = [IsAuthenticated, CanDeposit]

    @api
    def post(self, request):
        d = request.data
        c = _scoped_consultation(request, d.get('consultation_id') or 0)
        p, created = pay.record_deposit(request.user, c.pk, d.get('amount'), d.get('method'), d.get('upi_reference'),
                                        client_key=(d.get('client_key') or None), notes=d.get('notes') or '', amount_received=d.get('amount_received'))
        return Response({'payment': pay.payment_dict(p), 'created': created, 'change_due': _change_due_of(p)}, status=http.HTTP_201_CREATED if created else http.HTTP_200_OK)


class DepositListView(APIView):
    permission_classes = [IsAuthenticated, CanDeposit]

    @api
    def get(self, request, consultation_id):
        c = _scoped_consultation(request, consultation_id)
        acc = StayAccount.objects.filter(consultation=c).first()
        total, free = pay.account_deposits(c.pk)
        rows = _payment_rows(Payment.objects.filter(account=acc, kind='ADVANCE_DEPOSIT')) if acc else []
        return Response({'received': str(total), 'unapplied': str(free), 'deposits': rows})


# ───────────────────────── Stage 6D: credit ─────────────────────────

from pharmacist import credit as cr                                    # noqa: E402
from pharmacist.models import CreditAccount, CreditRequest              # noqa: E402

CanAskCredit = _role_perm('pharmacist', 'receptionist', 'admin', message="Only pharmacy or reception can ask for credit.")
CanApproveCredit = _role_perm('manager', message="Only a manager can approve or reject credit.")
CanCollectCredit = _role_perm('pharmacist', 'admin', message="Only the pharmacy can collect credit payments.")


def _creq_row(r):
    return {'request_id': r.request_id, 'patient_id': r.patient_id, 'patient_name': str(r.patient), 'amount': _m(r.amount), 'reason': r.reason,
            'bills': [{'bill_id': b.bill_id, 'bill_number': b.bill_number, 'kind': b.bill_kind} for b in r.bills.all()],
            'responsible_name': r.responsible_name, 'responsible_phone': r.responsible_phone, 'responsible_relation': r.responsible_relation,
            'due_date': r.due_date.isoformat() if r.due_date else None, 'status': r.status, 'requested_by': sb._name(r.requested_by),
            'requested_by_id': r.requested_by_id, 'requested_at': r.requested_at.isoformat(), 'decided_by': sb._name(r.decided_by),
            'decision_note': r.decision_note, 'account_id': r.account_id}


class CreditRequestView(APIView):
    """GET list (pharmacy, reception, manager); POST raise a request (pharmacy / reception)."""

    def get_permissions(self):
        return [IsAuthenticated(), (CanAskCredit if self.request.method == 'POST' else CanView)()]

    @api
    def get(self, request):
        qs = scope_queryset_to_branch(CreditRequest.objects.select_related('patient', 'requested_by', 'decided_by').prefetch_related('bills'), request.user,
                                      branch_field='branch', branch_id=request.query_params.get('branch'))
        if request.query_params.get('status'):
            qs = qs.filter(status=request.query_params['status'].upper())
        return Response({'results': [_creq_row(r) for r in qs[:200]]})

    @api
    def post(self, request):
        d = request.data
        ids = d.get('bill_ids') or []
        for i in ids:
            _bill(request, i)                                               # branch scoping: a bill outside the user's branch is "not found"
        r = cr.request_credit(request.user, ids, d.get('reason'), d.get('responsible_name'), d.get('responsible_phone'), d.get('responsible_relation'),
                              d.get('due_date'))
        return Response(_creq_row(r), status=http.HTTP_201_CREATED)


class CreditDecisionView(APIView):
    permission_classes = [IsAuthenticated, CanApproveCredit]

    @api
    def post(self, request, request_id, decision):
        r = scope_queryset_to_branch(CreditRequest.objects.filter(pk=request_id), request.user, branch_field='branch').first()
        if r is None:
            raise ClinicalError("Request not found.", 'not_found', 404)
        if decision == 'approve':
            r = cr.approve(request.user, r.pk, request.data.get('note') or '')
        elif decision == 'reject':
            r = cr.reject(request.user, r.pk, request.data.get('note') or '')
        else:
            raise ClinicalError("Unknown decision.", 'invalid')
        return Response(_creq_row(r))


class CreditAccountListView(APIView):
    permission_classes = [IsAuthenticated, CanView]

    @api
    def get(self, request):
        qs = scope_queryset_to_branch(CreditAccount.objects.all(), request.user, branch_field='branch', branch_id=request.query_params.get('branch'))
        if request.query_params.get('patient_id'):
            qs = qs.filter(patient_id=request.query_params['patient_id'])
        if request.query_params.get('status'):
            qs = qs.filter(status=request.query_params['status'].upper())
        return Response({'results': [cr.account_row(a) for a in qs.select_related('patient', 'approved_by')[:200]]})


class CreditAccountDetailView(APIView):
    permission_classes = [IsAuthenticated, CanView]

    @api
    def get(self, request, account_id):
        a = scope_queryset_to_branch(CreditAccount.objects.filter(pk=account_id), request.user, branch_field='branch').first()
        if a is None:
            raise ClinicalError("Credit account not found.", 'not_found', 404)
        return Response(cr.statement(a))


class CreditPayView(APIView):
    permission_classes = [IsAuthenticated, CanCollectCredit]

    @api
    def post(self, request, account_id):
        a = scope_queryset_to_branch(CreditAccount.objects.filter(pk=account_id), request.user, branch_field='branch').first()
        if a is None:
            raise ClinicalError("Credit account not found.", 'not_found', 404)
        d = request.data
        group, out, created = cr.pay_credit(request.user, a.pk, d.get('amount'), d.get('method'), d.get('upi_reference'),
                                            client_key=(d.get('client_key') or None), amount_received=d.get('amount_received'))
        a.refresh_from_db()
        return Response({'payments': [pay.payment_dict(p) for p in out], 'created': created, 'account': cr.account_row(a), 'change_due': _change_due_of(*out)},
                        status=http.HTTP_201_CREATED if created else http.HTTP_200_OK)


class CreditOutstandingView(APIView):
    permission_classes = [IsAuthenticated, PharmacyOrManager]

    @api
    def get(self, request):
        qs = scope_queryset_to_branch(CreditAccount.objects.all(), request.user, branch_field='branch', branch_id=request.query_params.get('branch'))
        return Response(cr.outstanding(qs))


class CreditReconcileView(APIView):
    permission_classes = [IsAuthenticated, PharmacyOrManager]

    @api
    def get(self, request):
        problems = cr.reconcile(_report_branch(request))
        return Response({'ok': not problems, 'problems': problems})
