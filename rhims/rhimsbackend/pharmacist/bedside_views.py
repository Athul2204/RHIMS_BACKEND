# pharmacist/bedside_views.py — Stage 4 pharmacist-side endpoints for treatment bills, voids and reconciliation.
"""
  GET  treatment-bills/                  list (filters: consultation, stay, status)      pharmacist / admin
  GET  treatment-bills/<id>/             one bill with every line, voided ones marked     pharmacist / admin
  POST treatment-lines/<kind>/<id>/void/ {reason, action}  kind = administered | supply | procedure   pharmacist only (D15/D69)
  GET  stock-reconciliation/             stock logs <-> bill lines <-> completions        pharmacist / manager / admin

These show prices (the pharmacist is allowed to); nurses never reach them (R7).
"""
import functools
import logging
import traceback

from rest_framework import status as http
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from authentication.permissions import IsAdminOrPharmacist, _get_role
from authentication.utils import get_user_branch_any, is_group_admin_user, scope_queryset_to_branch
from clinical.permissions import IsPharmacistManagerOrAdmin
from clinical.services import ClinicalError
from pharmacist import bedside, deduction
from pharmacist.models import NURSE_LINE_KINDS, PharmacyBill

logger = logging.getLogger(__name__)


def api(fn):
    @functools.wraps(fn)
    def wrapper(self, request, *args, **kwargs):
        try:
            return fn(self, request, *args, **kwargs)
        except ClinicalError as exc:
            return Response({'error': str(exc), 'code': exc.code, **exc.extra}, status=exc.status)
        except Exception as exc:                                    # pragma: no cover
            logger.error(f"[bedside] {exc}\n{traceback.format_exc()}")
            return Response({'error': 'Something went wrong. Please try again.'}, status=http.HTTP_500_INTERNAL_SERVER_ERROR)
    return wrapper


def _name(u):
    return (u.get_full_name() or u.username) if u else None


def _money(v):
    return str(v)


def bill_dict(bill, with_lines=True):
    d = {
        'bill_id': bill.bill_id, 'bill_number': bill.bill_number, 'bill_kind': bill.bill_kind, 'bill_status': bill.bill_status,
        'payment_status': bill.payment_status, 'bill_type': bill.bill_type, 'bill_date': bill.bill_date.isoformat(),
        'patient_name': bill.get_patient_name(), 'consultation_id': bill.consultation_id, 'stay_id': bill.stay_id,
        'topup_of': bill.topup_of_id, 'subtotal': _money(bill.subtotal), 'gst_amount': _money(bill.gst_amount),
        'discount_amount': _money(bill.discount_amount), 'total_amount': _money(bill.total_amount),
        'created_at': bill.created_at.isoformat(),
        'period_start': bill.period_start.isoformat() if bill.period_start else None,
        'period_end': bill.period_end.isoformat() if bill.period_end else None,
        'revised_after_issue': bill.revised_after_issue,
    }
    if not with_lines:
        return d
    common = lambda l: {'voided': l.voided, 'void_reason': l.void_reason, 'void_action': l.void_action,
                        'voided_by': _name(l.voided_by), 'voided_at': l.voided_at.isoformat() if l.voided_at else None}
    d['medicines'] = [dict(common(l), line_id=l.pk, name=l.medicine.name, batch_number=l.batch.batch_number, quantity=l.quantity,
                           unit_mrp=_money(l.unit_mrp), gst_percentage=_money(l.gst_percentage), item_total=_money(l.item_total),
                           given_at=l.given_at.isoformat(), given_by=_name(l.task_completion.done_by), source=l.source,
                           container_id=l.container_id, is_late_entry=l.is_late_entry,
                           late_for_date=l.late_for_date.isoformat() if l.late_for_date else None)
                      for l in bill.administered_items.select_related('medicine', 'batch', 'task_completion__done_by', 'voided_by')]
    d['procedures'] = [dict(common(l), line_id=l.pk, name=l.display_name, quantity=l.quantity, unit_charge=_money(l.unit_charge),
                            gst_percentage=_money(l.gst_percentage), item_total=_money(l.item_total), source=l.source,
                            given_at=l.given_at.isoformat() if l.given_at else None,
                            is_late_entry=l.is_late_entry, late_for_date=l.late_for_date.isoformat() if l.late_for_date else None,
                            done_by=_name(l.task_completion.done_by) if l.task_completion_id else None)
                       for l in bill.procedure_items.select_related('procedure', 'task_completion__done_by', 'voided_by')]
    d['surgicals'] = [dict(common(l), line_id=l.pk, name=l.supply_item.name, batch_id=l.batch_id, quantity=l.quantity,
                           unit_mrp=_money(l.unit_mrp), gst_percentage=_money(l.gst_percentage), item_total=_money(l.item_total),
                           used_at=l.used_at.isoformat(), used_by=_name(l.usage_log.used_by),
                           is_late_entry=l.is_late_entry, late_for_date=l.late_for_date.isoformat() if l.late_for_date else None)
                      for l in bill.supply_items.select_related('supply_item', 'usage_log__used_by', 'voided_by')]
    return d


def _scoped_treatment_bills(request):
    qs = PharmacyBill.objects.filter(bill_kind__in=NURSE_LINE_KINDS).select_related('patient', 'topup_of')
    return scope_queryset_to_branch(qs, request.user, branch_field='branch', branch_id=request.query_params.get('branch'))


class TreatmentBillListView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrPharmacist]

    @api
    def get(self, request):
        qs = _scoped_treatment_bills(request)
        q = request.query_params
        if q.get('consultation'):
            qs = qs.filter(consultation_id=q['consultation'])
        if q.get('stay'):
            qs = qs.filter(stay_id=q['stay'])
        if q.get('status'):
            qs = qs.filter(bill_status=q['status'].upper())
        rows = list(qs.order_by('-bill_id')[:200])
        return Response({'count': len(rows), 'results': [bill_dict(b, with_lines=False) for b in rows]})


class TreatmentBillDetailView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrPharmacist]

    @api
    def get(self, request, bill_id):
        bill = _scoped_treatment_bills(request).filter(pk=bill_id).first()
        if bill is None:
            raise ClinicalError("Bill not found.", 'not_found', 404)
        return Response(bill_dict(bill))


class TreatmentLineVoidView(APIView):
    """The pharmacist may void ANY entry, with a mandatory reason (D15). Nurses undo their own through the nurse endpoint."""
    permission_classes = [IsAuthenticated, IsAdminOrPharmacist]

    @api
    def post(self, request, kind, line_id):
        if _get_role(request.user) != 'pharmacist':
            raise ClinicalError("Only a pharmacist can void a bedside entry.", 'forbidden', 403)
        line = bedside._line_for(kind, line_id)
        allowed_kinds = NURSE_LINE_KINDS + ('STANDARD',)
        qs = PharmacyBill.objects.filter(bill_kind__in=allowed_kinds)
        if not scope_queryset_to_branch(qs, request.user, branch_field='branch').filter(pk=line.bill_id).exists():
            raise ClinicalError("Entry not found.", 'not_found', 404)

        def _run():
            from django.db import transaction
            with transaction.atomic():
                return bedside.void_line(request.user, kind, line_id, request.data.get('reason'), request.data.get('action', ''))
        deduction.run_with_deadlock_retry(_run)
        bill = PharmacyBill.objects.get(pk=line.bill_id)
        return Response({'ok': True, 'bill': bill_dict(bill)})


class StockReconciliationView(APIView):
    permission_classes = [IsAuthenticated, IsPharmacistManagerOrAdmin]

    @api
    def get(self, request):
        branch = None
        if not is_group_admin_user(request.user):
            branch = get_user_branch_any(request.user)
            if branch is None:
                return Response({'count': 0, 'ok': True, 'problems': []})
        elif request.query_params.get('branch'):
            from administration.models import Branch
            branch = Branch.objects.filter(pk=request.query_params['branch']).first()
        problems = bedside.reconcile(branch)
        return Response({'ok': not problems, 'count': len(problems), 'problems': problems})
