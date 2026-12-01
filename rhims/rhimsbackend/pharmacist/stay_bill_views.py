# pharmacist/stay_bill_views.py — Stage 6A endpoints for the stay account, interim / discharge bills and print data.
"""
  GET  stay-bills/stays/                              stays with running balance + held charges + job status
  GET  stay-bills/stays/<consultation_id>/            one account: summary, every bill, held lines preview
  POST stay-bills/stays/<consultation_id>/generate-final/    manual "Generate discharge bill"        pharmacist only
  GET  stay-bills/<bill_id>/document/?layout=detailed|summary    print data (D12) — NOT "format": DRF reserves that name
  POST stay-bills/<bill_id>/issue/                    issue a DRAFT day bill / the discharge bill     pharmacist only

Pharmacist, manager and admin read everything; RECEPTION gets the same GETs read-only under /api/reception/stay-bills/ (D30).
Nurses never reach these (they show prices, R7). Branch-scoped on every query (R7).
"""
import functools
import logging
import traceback

from rest_framework import status as http
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from authentication.permissions import _get_role
from authentication.utils import scope_queryset_to_branch
from clinical.services import ClinicalError
from doctor.models import Consultation, Stay, StayStatus
from pharmacist import stay_billing as sb
from pharmacist.models import NURSE_BILL_KINDS, PharmacyBill

logger = logging.getLogger(__name__)
READ_ROLES = ('pharmacist', 'manager', 'admin', 'receptionist')


class CanViewStayBills(BasePermission):
    message = "Access denied."

    def has_permission(self, request, view):
        return _get_role(request.user) in READ_ROLES


def api(fn):
    @functools.wraps(fn)
    def wrapper(self, request, *args, **kwargs):
        try:
            return fn(self, request, *args, **kwargs)
        except ClinicalError as exc:
            return Response({'error': str(exc), 'code': exc.code, **exc.extra}, status=exc.status)
        except Exception as exc:                                    # pragma: no cover
            logger.error(f"[stay-bills] {exc}\n{traceback.format_exc()}")
            return Response({'error': 'Something went wrong. Please try again.'}, status=http.HTTP_500_INTERNAL_SERVER_ERROR)
    return wrapper


BILLING_ROLES = ('pharmacist', 'receptionist')                       # reception generates / issues stay bills; the pharmacy still can


def _require_pharmacist(request):                                      # (name kept: the call sites are unchanged)
    if _get_role(request.user) not in BILLING_ROLES:
        raise ClinicalError("Only reception or the pharmacy can do this.", 'forbidden', 403)


def _money_map(d):
    return {k: (str(v) if not isinstance(v, (int, bool, type(None), str)) else v) for k, v in d.items()}


def _scoped_bills(request):
    qs = PharmacyBill.objects.filter(bill_kind__in=NURSE_BILL_KINDS).select_related('patient', 'branch', 'stay', 'issued_by')
    return scope_queryset_to_branch(qs, request.user, branch_field='branch', branch_id=request.query_params.get('branch'))


def _scoped_consultation(request, consultation_id):
    qs = Consultation.objects.filter(pk=consultation_id).select_related('patient__branch')
    qs = scope_queryset_to_branch(qs, request.user, branch_field='patient__branch', branch_id=request.query_params.get('branch'))
    c = qs.first()
    if c is None:
        raise ClinicalError("Patient not found.", 'not_found', 404)
    return c


def _declared(stay_ids):
    """{stay_id: outcome} for stays whose doctor has declared a discharge that is not finished yet."""
    from doctor.models import DischargeRequest
    return dict(DischargeRequest.objects.filter(stay_id__in=list(stay_ids), status='INITIATED').values_list('stay_id', 'outcome'))


def _stay_row(stay, summary=None, declared=None):
    c = stay.consultation
    summary = summary if summary is not None else sb.account_summary(c)
    declared = _declared([stay.pk]) if declared is None else declared
    return {'discharge_outcome': declared.get(stay.pk), 'stay_id': stay.stay_id, 'stay_number': stay.stay_number, 'stay_type': stay.stay_type, 'status': stay.status,
            'consultation_id': c.pk, 'patient_name': f"{c.patient.first_name} {c.patient.last_name}".strip(),
            'started_at': stay.started_at.isoformat(), 'summary': _money_map(summary),
            'cleared': summary['total_charges'] > 0 and summary['projected'] <= 0}


def _credit_info(b):
    from pharmacist import credit                          # Stage 6D: on-screen status only — None, or {'account_id', 'open'}
    return credit.credit_of_bill(b)


def _bill_row(b):
    paid = sb.paid_amount(b)
    return {'bill_id': b.bill_id, 'bill_number': b.bill_number, 'kind': b.bill_kind, 'title': sb.KIND_LABEL.get(b.bill_kind, 'Bill'),
            'status': b.bill_status, 'bill_date': b.bill_date.isoformat(),
            'period_start': b.period_start.isoformat() if b.period_start else None,
            'period_end': b.period_end.isoformat() if b.period_end else None,
            'subtotal': str(b.subtotal), 'gst_amount': str(b.gst_amount), 'discount_amount': str(b.discount_amount),
            'total_amount': str(b.total_amount), 'paid': str(paid), 'balance': str(b.total_amount - paid),
            'revised_after_issue': b.revised_after_issue, 'issued_at': b.issued_at.isoformat() if b.issued_at else None,
            'credit': _credit_info(b)}


class StayListView(APIView):
    permission_classes = [IsAuthenticated, CanViewStayBills]

    @api
    def get(self, request):
        qs = scope_queryset_to_branch(Stay.objects.select_related('consultation__patient'), request.user, branch_field='branch',
                                      branch_id=request.query_params.get('branch'))
        if request.query_params.get('scope', 'active') == 'active':
            qs = qs.filter(status=StayStatus.ACTIVE)
        stays = list(qs.order_by('-stay_id')[:200])
        summaries = sb.account_summaries_bulk([s.consultation for s in stays])          # a fixed number of queries for the whole list
        declared = _declared([s.pk for s in stays])
        rows = [_stay_row(s, summaries[s.consultation_id], declared) for s in stays]
        rows.sort(key=lambda r: r['discharge_outcome'] is None)                          # patients waiting to leave first (stable)
        return Response({'count': len(rows), 'results': rows, 'job': sb.job_status()})


class StayAccountView(APIView):
    permission_classes = [IsAuthenticated, CanViewStayBills]

    @api
    def get(self, request, consultation_id):
        c = _scoped_consultation(request, consultation_id)
        stay = Stay.objects.filter(consultation=c).order_by('-stay_id').first()
        if stay is None:
            raise ClinicalError("This consultation has no stay.", 'no_stay', 404)
        bills = list(sb.account_bills(c.pk)) + list(PharmacyBill.objects.filter(consultation=c, bill_status='CANCELLED',
                                                                               bill_kind__in=NURSE_BILL_KINDS))
        held = [{'section': r['section'], 'description': r['description'], 'quantity': str(r['quantity']), 'unit_price': str(r['unit_price']),
                 'gst_percentage': str(r['gst_percentage']), 'date': r['line_date'].isoformat()} for r in sb.held_lines(c)]
        return Response({'stay': _stay_row(stay), 'bills': [_bill_row(b) for b in sorted(bills, key=lambda b: (b.bill_date, b.bill_id))],
                         'held_lines': held, 'job': sb.job_status()})


class GenerateFinalView(APIView):
    permission_classes = [IsAuthenticated, CanViewStayBills]

    @api
    def post(self, request, consultation_id):
        _require_pharmacist(request)
        c = _scoped_consultation(request, consultation_id)
        bill = sb.generate_final(request.user, c.pk)
        return Response({'ok': True, 'bill': _bill_row(bill)}, status=http.HTTP_201_CREATED)


class BillDocumentView(APIView):
    permission_classes = [IsAuthenticated, CanViewStayBills]

    @api
    def get(self, request, bill_id):
        bill = _scoped_bills(request).filter(pk=bill_id).first()
        if bill is None:
            raise ClinicalError("Bill not found.", 'not_found', 404)
        show_voided = _get_role(request.user) == 'pharmacist' and request.query_params.get('include_voided') == '1'
        return Response(sb.build_document(bill, request.query_params.get('layout', 'summary'), include_voided=show_voided))


class IssueBillView(APIView):
    permission_classes = [IsAuthenticated, CanViewStayBills]

    @api
    def post(self, request, bill_id):
        _require_pharmacist(request)
        bill = _scoped_bills(request).filter(pk=bill_id).first()
        if bill is None:
            raise ClinicalError("Bill not found.", 'not_found', 404)
        issued = sb.issue_final(request.user, bill.pk) if bill.bill_kind == 'FINAL' else sb.issue_bill(request.user, bill.pk)
        return Response({'ok': True, 'bill': _bill_row(issued)})
