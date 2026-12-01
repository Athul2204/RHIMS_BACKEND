# clinical/discharge_views.py — Stage 8 doctor-side discharge endpoints (+ read access for pharmacy / reception / manager).
"""
  GET  stays/<id>/discharge/                the live picture: request, summary, the payment gate, tasks due, blockers, waivers
  POST stays/<id>/discharge/initiate/       {outcome, note}                  the consultation's doctor
  POST stays/<id>/discharge/cancel/         {reason}                         the consultation's doctor (before completion)
  PUT  stays/<id>/discharge/summary/        {diagnosis, course, advice, follow_up_date, prescription_id}   the consultation's doctor
  POST stays/<id>/discharge/prepare-bill/   generate + issue the discharge bill (tasks resolved + summary saved first)
  POST stays/<id>/discharge/complete/       finish: only when the gate is fully clear
  GET  stays/<id>/discharge/document/       the discharge summary as printable data (A5)
"""
import functools
import logging
import traceback

from rest_framework import status as http
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from authentication.permissions import _get_role
from clinical import discharge
from clinical.services import ClinicalError, user_can_see_consultation_branch
from doctor.models import DischargeSummary, Stay

logger = logging.getLogger(__name__)
READERS = ('doctor', 'pharmacist', 'receptionist', 'manager', 'admin')


def api(fn):
    @functools.wraps(fn)
    def wrapper(self, request, *args, **kwargs):
        try:
            return fn(self, request, *args, **kwargs)
        except ClinicalError as exc:
            return Response({'error': str(exc), 'code': exc.code, **exc.extra}, status=exc.status)
        except Exception as exc:                                    # pragma: no cover
            logger.error(f"[discharge] {exc}\n{traceback.format_exc()}")
            return Response({'error': 'Something went wrong. Please try again.'}, status=http.HTTP_500_INTERNAL_SERVER_ERROR)
    return wrapper


def _readable_stay(request, stay_id):
    stay = Stay.objects.select_related('consultation__patient__branch', 'consultation__doctor_user').filter(pk=stay_id).first()
    role = _get_role(request.user)
    if stay is None or role not in READERS:
        raise ClinicalError("Stay not found.", 'not_found', 404)
    if role == 'doctor':
        from doctor.views import _can_access_consultation
        ok = _can_access_consultation(request.user, stay.consultation)
    else:
        ok = user_can_see_consultation_branch(request.user, stay.consultation)
    if not ok:
        raise ClinicalError("Stay not found.", 'not_found', 404)
    return stay


class DischargeView(APIView):
    permission_classes = [IsAuthenticated]

    @api
    def get(self, request, stay_id):
        return Response(discharge.snapshot(_readable_stay(request, stay_id), request.user))


class DischargeInitiateView(APIView):
    permission_classes = [IsAuthenticated]

    @api
    def post(self, request, stay_id):
        req = discharge.initiate(request.user, stay_id, request.data.get('outcome'), request.data.get('note') or '')
        return Response(discharge.snapshot(Stay.objects.get(pk=stay_id), request.user), status=http.HTTP_201_CREATED)


class DischargeCancelView(APIView):
    permission_classes = [IsAuthenticated]

    @api
    def post(self, request, stay_id):
        _, restored = discharge.cancel(request.user, stay_id, request.data.get('reason'))
        snap = discharge.snapshot(Stay.objects.get(pk=stay_id), request.user)
        snap['tasks_restored'] = restored
        return Response(snap)


class DischargeSummaryView(APIView):
    permission_classes = [IsAuthenticated]

    @api
    def put(self, request, stay_id):
        discharge.save_summary(request.user, stay_id, request.data)
        return Response(discharge.snapshot(Stay.objects.get(pk=stay_id), request.user))


class DischargePrepareBillView(APIView):
    permission_classes = [IsAuthenticated]

    @api
    def post(self, request, stay_id):
        bill = discharge.prepare_bill(request.user, stay_id)
        snap = discharge.snapshot(Stay.objects.get(pk=stay_id), request.user)
        snap['final_bill'] = {'bill_id': bill.pk, 'bill_number': bill.bill_number, 'status': bill.bill_status}
        return Response(snap)


class DischargeCompleteView(APIView):
    permission_classes = [IsAuthenticated]

    @api
    def post(self, request, stay_id):
        discharge.complete(request.user, stay_id)
        return Response(discharge.snapshot(Stay.objects.get(pk=stay_id), request.user))


class DischargeDocumentView(APIView):
    """The discharge summary as data for the A5 print. No prices (clinical document)."""
    permission_classes = [IsAuthenticated]

    @api
    def get(self, request, stay_id):
        stay = _readable_stay(request, stay_id)
        summary = DischargeSummary.objects.select_related('prescription', 'created_by').filter(stay=stay).first()
        if summary is None:
            raise ClinicalError("The discharge summary has not been saved yet.", 'summary_required', 409)
        c, p, branch = stay.consultation, stay.consultation.patient, stay.consultation.patient.branch
        req = stay.discharge_requests.exclude(status='CANCELLED').order_by('-request_id').first()
        meds = []
        if summary.prescription_id:
            for i in summary.prescription.items.select_related('medicine'):
                meds.append({'name': i.medicine_name or (i.medicine.name if i.medicine_id else ''),
                             'dose': str(i.dose_quantity) if i.dose_quantity is not None else '', 'frequency': i.frequency,
                             'meal_timing': i.meal_timing or '', 'route': i.route or '', 'duration_days': i.duration_days,
                             'quantity': i.quantity, 'instructions': i.instructions or ''})
        doctor = ''
        if c.doctor_user_id:
            doctor = c.doctor_user.get_full_name() or c.doctor_user.username
        return Response({
            'hospital': {'name': branch.name, 'address': branch.address or '', 'phone': branch.phone or ''},
            'patient': {'name': f"{p.first_name} {p.last_name}".strip(), 'mrd_number': p.mrd_number or '', 'age': p.age,
                        'gender': p.gender, 'phone': p.phone},
            'stay': {'stay_number': stay.stay_number, 'stay_type': stay.stay_type, 'room_bed': stay.room_bed,
                     'admitted_at': stay.started_at.isoformat(), 'ended_at': stay.ended_at.isoformat() if stay.ended_at else None,
                     'outcome': req.outcome if req else None, 'status': stay.status},
            'doctor': doctor,
            'summary': {'diagnosis': summary.diagnosis, 'course': summary.course, 'advice': summary.advice,
                        'follow_up_date': summary.follow_up_date.isoformat() if summary.follow_up_date else None},
            'medicines': meds,
            'is_final': stay.status != 'ACTIVE',
        })
