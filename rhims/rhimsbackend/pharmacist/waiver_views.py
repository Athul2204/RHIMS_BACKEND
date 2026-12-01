# pharmacist/waiver_views.py — Stage 8: waiver requests and the discharge payment status board.
"""
  POST waivers/                          {consultation_id, amount, category, reason}      doctor / pharmacist / receptionist
  GET  waivers/?status=&consultation=    list                                              manager / pharmacist / receptionist / doctor / admin (branch-scoped)
  POST waivers/<id>/approve/             {release_medicines, note}                         manager ONLY (never the requester)
  POST waivers/<id>/reject/              {note}                                            manager ONLY
  GET  discharge/pending/                every discharge in progress at the branch with its gate status      pharmacist / receptionist / manager / admin
"""
from django.db.models import Prefetch
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from authentication.permissions import _get_role
from authentication.utils import scope_queryset_to_branch
from clinical.services import ClinicalError, user_can_see_consultation_branch
from doctor.models import Consultation, DischargeRequest
from pharmacist import clearance, waiver
from pharmacist.models import WaiverBill, WaiverRequest
from pharmacist.payment_views import _role_perm
from pharmacist.stay_bill_views import api

CanAsk = _role_perm('doctor', 'pharmacist', 'receptionist', message="Only a doctor, the pharmacy or reception can ask for a waiver.")
CanSee = _role_perm('doctor', 'pharmacist', 'receptionist', 'manager', 'admin')
CanDecide = _role_perm('manager', message="Only a manager can approve or reject a waiver.")
CanSeeBoard = _role_perm('pharmacist', 'receptionist', 'manager', 'admin')


class WaiverListCreateView(APIView):
    def get_permissions(self):
        return [IsAuthenticated(), (CanAsk if self.request.method == 'POST' else CanSee)()]

    @api
    def get(self, request):
        qs = scope_queryset_to_branch(
            WaiverRequest.objects.select_related('patient', 'stay', 'requested_by', 'decided_by', 'consultation')
            .prefetch_related(Prefetch('waiver_bills', queryset=WaiverBill.objects.select_related('bill'))),
            request.user, branch_field='branch', branch_id=request.query_params.get('branch'))
        if request.query_params.get('status'):
            qs = qs.filter(status=request.query_params['status'].upper())
        if request.query_params.get('consultation'):
            qs = qs.filter(consultation_id=request.query_params['consultation'])
        if _get_role(request.user) == 'doctor':                          # a doctor only sees waivers of their own patients
            from doctor.views import _can_access_consultation
            return Response({'results': [waiver.row(w) for w in qs[:100] if _can_access_consultation(request.user, w.consultation)]})
        return Response({'results': [waiver.row(w) for w in qs[:200]]})

    @api
    def post(self, request):
        c = Consultation.objects.select_related('patient__branch').filter(pk=request.data.get('consultation_id')).first()
        if c is None or not user_can_see_consultation_branch(request.user, c):
            raise ClinicalError("Patient not found.", 'not_found', 404)
        role = _get_role(request.user)
        if role == 'doctor':
            from doctor.views import _can_access_consultation
            if not _can_access_consultation(request.user, c):
                raise ClinicalError("Patient not found.", 'not_found', 404)
        req = waiver.request_waiver(request.user, role, c, request.data.get('amount'), request.data.get('category'), request.data.get('reason'))
        return Response(waiver.row(req), status=201)


class WaiverDecisionView(APIView):
    permission_classes = [IsAuthenticated, CanDecide]

    @api
    def post(self, request, request_id, decision):
        r = scope_queryset_to_branch(WaiverRequest.objects.filter(pk=request_id), request.user, branch_field='branch').first()
        if r is None:
            raise ClinicalError("Request not found.", 'not_found', 404)
        if decision == 'approve':
            r = waiver.approve(request.user, r.pk, request.data.get('release_medicines') in (True, 'true', 'True', 1, '1'),
                               request.data.get('note') or '')
        elif decision == 'reject':
            r = waiver.reject(request.user, r.pk, request.data.get('note') or '')
        else:
            raise ClinicalError("Unknown decision.", 'invalid')
        return Response(waiver.row(r))


class DischargeBoardView(APIView):
    """Pharmacy / reception see who is waiting to leave, and whether the payment gate is clear (the Cleared / Pending badge)."""
    permission_classes = [IsAuthenticated, CanSeeBoard]

    @api
    def get(self, request):
        qs = scope_queryset_to_branch(
            DischargeRequest.objects.filter(status='INITIATED').select_related('stay', 'consultation__patient'),
            request.user, branch_field='branch', branch_id=request.query_params.get('branch'))
        rows = []
        for r in qs[:100]:
            gate = clearance.run(r.consultation)
            p = r.consultation.patient
            rows.append({'stay_id': r.stay_id, 'stay_number': r.stay.stay_number, 'consultation_id': r.consultation_id,
                         'patient_name': f"{p.first_name} {p.last_name}".strip(), 'mrd_number': p.mrd_number or '',
                         'outcome': r.outcome, 'initiated_at': r.initiated_at.isoformat(),
                         'gate_ok': gate['ok'], 'pending_total': str(gate['pending_total']), 'blockers': gate['blockers']})
        return Response({'results': rows})
