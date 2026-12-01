# reception/change_due_views.py — Stage 6C endpoints (INTERNAL ONLY, on-screen use; nothing here feeds a print page).
"""
  GET  change-due/pending/            ?patient_id= &q= &date_from= &date_to=      reception, pharmacist, manager, admin
  GET  change-due/lookup/             ?patient_id=  | ?walkin_name=  | ?bill_id= (consultation) | ?pharmacy_bill_id=     (badge data)
  POST change-due/<id>/return/        {amount?, note?, client_key}
  POST change-due/<id>/adjust/        {target: 'PHARMACY_BILL'|'DEPOSIT', bill_id | consultation_id, amount?, client_key}
  POST change-due/<id>/write-off/     {amount?, reason, client_key}                manager / admin only
  GET  change-due/cash-report/        ?date=YYYY-MM-DD                             manager, admin, reception, pharmacist
Reception pay / pre-booking / convert and pharmacy pay / settle / deposit take the optional `amount_received` themselves.
"""
import datetime as dt
import logging

from django.utils import timezone
from rest_framework import status as http
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from authentication.permissions import _get_role
from authentication.utils import scope_queryset_to_branch
from clinical.services import ClinicalError
from pharmacist.stay_bill_views import api
from reception import change_due as cdue
from reception.models import ChangeDue

logger = logging.getLogger(__name__)


class _Roles(BasePermission):
    roles = ()

    def has_permission(self, request, view):
        return _get_role(request.user) in self.roles


class CanSettle(_Roles):
    roles = ('receptionist', 'pharmacist', 'manager', 'admin')
    message = "Access denied."


class CanWriteOff(_Roles):
    roles = ('manager', 'admin')
    message = "Only a manager can write off a change due."


def _scoped(request):
    return scope_queryset_to_branch(ChangeDue.objects.select_related('patient', 'collected_by'), request.user, branch_field='branch',
                                    branch_id=request.query_params.get('branch'))


def _get(request, pk):
    cd = _scoped(request).filter(pk=pk).first()
    if cd is None:
        raise ClinicalError("Change due not found.", 'not_found', 404)
    return cd


def _reply(cd, **extra):
    cd.refresh_from_db()
    return Response({'change_due': cdue.row(cd), **extra})


class PendingListView(APIView):
    permission_classes = [IsAuthenticated, CanSettle]

    @api
    def get(self, request):
        q = request.query_params
        qs = _scoped(request).filter(status='PENDING')
        if q.get('patient_id'):
            qs = qs.filter(patient_id=q['patient_id'])
        if q.get('q'):
            qs = qs.filter(patient__first_name__icontains=q['q']) | qs.filter(patient__last_name__icontains=q['q']) | qs.filter(walkin_name__icontains=q['q'])
        try:
            if q.get('date_from'):
                qs = qs.filter(collected_at__date__gte=dt.date.fromisoformat(q['date_from']))
            if q.get('date_to'):
                qs = qs.filter(collected_at__date__lte=dt.date.fromisoformat(q['date_to']))
        except ValueError:
            raise ClinicalError("Dates must look like 2026-11-09.", 'invalid')
        rows = [cdue.row(c) for c in qs.order_by('change_due_id')[:300]]
        return Response({'results': rows, 'total_remaining': str(cdue.pending_total(qs))})


class LookupView(APIView):
    """The badge: what is pending for one patient / walk-in / bill."""
    permission_classes = [IsAuthenticated, CanSettle]

    @api
    def get(self, request):
        q = request.query_params
        qs = _scoped(request).filter(status='PENDING')
        if q.get('patient_id'):
            qs = qs.filter(patient_id=q['patient_id'])
        elif q.get('walkin_name'):
            qs = qs.filter(patient__isnull=True, walkin_name__iexact=q['walkin_name'].strip())
        elif q.get('bill_id'):
            qs = qs.filter(consultation_bill_id=q['bill_id'])
        elif q.get('pharmacy_bill_id'):
            qs = qs.filter(pharmacy_bill_id=q['pharmacy_bill_id'])
        else:
            raise ClinicalError("Give patient_id, walkin_name, bill_id or pharmacy_bill_id.", 'invalid')
        return Response({'pending_change_due': str(cdue.pending_total(qs)), 'items': [cdue.row(c) for c in qs.order_by('change_due_id')]})


class ReturnView(APIView):
    permission_classes = [IsAuthenticated, CanSettle]

    @api
    def post(self, request, pk):
        cd = _get(request, pk)
        d = request.data
        cd, created = cdue.settle_return(request.user, cd.pk, d.get('amount'), d.get('note') or '', d.get('client_key') or None)
        return _reply(cd, created=created)


class AdjustView(APIView):
    permission_classes = [IsAuthenticated, CanSettle]

    @api
    def post(self, request, pk):
        cd = _get(request, pk)
        d = request.data
        target = (d.get('target') or '').upper()
        if target == 'PHARMACY_BILL':
            cd, adj, created = cdue.adjust_to_pharmacy_bill(request.user, cd.pk, d.get('bill_id') or 0, d.get('amount'), d.get('client_key') or None)
        elif target == 'DEPOSIT':
            cd, adj, created = cdue.adjust_to_deposit(request.user, cd.pk, d.get('consultation_id') or 0, d.get('amount'), d.get('client_key') or None)
        else:
            raise ClinicalError("target must be PHARMACY_BILL or DEPOSIT.", 'invalid')
        return _reply(cd, created=created, payment_id=adj.payment_id, amount=str(adj.amount))


class WriteOffView(APIView):
    permission_classes = [IsAuthenticated, CanWriteOff]

    @api
    def post(self, request, pk):
        cd = _get(request, pk)
        d = request.data
        cd, created = cdue.write_off(request.user, cd.pk, d.get('reason'), d.get('amount'), d.get('client_key') or None)
        return _reply(cd, created=created)


class CashReportView(APIView):
    permission_classes = [IsAuthenticated, CanSettle]

    @api
    def get(self, request):
        try:
            day = dt.date.fromisoformat(request.query_params.get('date') or str(timezone.localdate()))
        except ValueError:
            raise ClinicalError("Date must look like 2026-11-09.", 'invalid')
        branch_id = request.query_params.get('branch')

        def scope(qs):
            model = qs.model.__name__
            field = 'change_due__branch' if model in ('ChangeDueSettlement', 'ChangeDueAdjustment') else 'branch'
            return scope_queryset_to_branch(qs, request.user, branch_field=field, branch_id=branch_id)
        return Response(cdue.cash_report(day, scope))
