# clinical/charge_views.py
"""
Stage 5B endpoints (thin — every rule lives in clinical/service_charges.py).

Admin tariffs (IsAdminUser, branch scoped)
    GET/POST   tariffs/doctor-visits/            GET/PATCH/DELETE tariffs/doctor-visits/<id>/
    GET/POST   tariffs/nursing/                  GET/PATCH/DELETE tariffs/nursing/<id>/
    GET/POST   tariffs/nursing-services/         GET/PATCH/DELETE tariffs/nursing-services/<id>/
    GET        tariffs/doctor-options/           doctors of the branch (for the fee form)
    GET/POST   tariffs/visit-charging/           CR-1 (D54a): which doctors are charged for visits — admin only
Nurse (no prices anywhere)
    GET  service-charges/doctors/?consultation=      GET service-charges/services/?consultation=
    POST doctor-visits/                              POST nursing-services/
    POST service-charges/nursing/<id>/confirm/       POST service-charges/nursing/<id>/adjust/
    POST service-charges/<visit|nursing>/<id>/void/  (nurse: own entry; pharmacist: any, with a reason)
Per stay
    GET stays/<stay_id>/service-charges/   doctor / nurse / pharmacist / reception / manager / admin (prices: all but nurse)
    GET service-charges/stays/             pharmacist / reception / manager / admin — active stays with held totals
"""
import http

from django.db.models import Q
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from authentication.permissions import IsAdminUser, IsNurse, _get_role
from authentication.utils import (
    get_manager_accessible_branches, get_user_branch_any, is_group_admin_user, resolve_branch_for_write,
    scope_queryset_to_branch,
)
from clinical import service_charges as sc
from clinical.models import DoctorVisitTariff, NursingService, NursingTariff
from clinical.services import ClinicalError
from clinical.views import api, load_consultation
from doctor.models import Stay, StayStatus


class CanViewStayCharges(BasePermission):
    message = "Access denied."

    def has_permission(self, request, view):
        return _get_role(request.user) in sc.VIEW_ROLES


class CanVoidServiceCharge(BasePermission):
    message = "Access denied. Nurse or pharmacist role required."

    def has_permission(self, request, view):
        return _get_role(request.user) in ('nurse', 'pharmacist')


class CanSeeStayOverview(BasePermission):
    message = "Access denied."

    def has_permission(self, request, view):
        return _get_role(request.user) in ('pharmacist', 'receptionist', 'manager', 'admin')


def _fail(exc_or_message, code='invalid', status=400):
    return Response({'error': str(exc_or_message), 'code': code}, status=status)


# ───────────────────────── admin: tariffs ─────────────────────────

def _visit_tariff_dict(t):
    return {'tariff_id': t.pk, 'branch': t.branch_id, 'doctor': t.doctor_id,
            'doctor_name': (f"Dr. {t.doctor.staff.user.get_full_name() or t.doctor.staff.user.username}" if t.doctor_id else 'Branch default'),
            'is_default': t.doctor_id is None, 'fee': str(t.fee), 'gst_percentage': str(t.gst_percentage),
            'is_active': t.is_active, 'updated_at': t.updated_at}


def _nursing_tariff_dict(t):
    return {'tariff_id': t.pk, 'branch': t.branch_id, 'stay_type': t.stay_type,
            'stay_type_display': 'Observation' if t.stay_type == 'OBSERVATION' else 'In-Patient',
            'daily_charge': str(t.daily_charge), 'gst_percentage': str(t.gst_percentage), 'is_active': t.is_active,
            'updated_at': t.updated_at}


def _service_dict(s):
    return {'service_id': s.pk, 'branch': s.branch_id, 'name': s.name, 'price': str(s.price),
            'gst_percentage': str(s.gst_percentage), 'is_active': s.is_active, 'updated_at': s.updated_at}


class _TariffBase(APIView):
    permission_classes = [IsAuthenticated, IsAdminUser]
    model = None
    saver = None
    presenter = None
    select = ()

    def get_queryset(self, request):
        qs = self.model.objects.select_related(*self.select)
        return scope_queryset_to_branch(qs, request.user, branch_id=request.query_params.get('branch'))


class _TariffList(_TariffBase):
    @api
    def get(self, request):
        return Response({'results': [type(self).presenter(t) for t in self.get_queryset(request)]})

    @api
    def post(self, request):
        branch, err = resolve_branch_for_write(request)
        if err:
            return err
        obj = type(self).saver(request.user, branch, request.data)
        return Response(type(self).presenter(obj), status=http.HTTPStatus.CREATED)


class _TariffDetail(_TariffBase):
    def _obj(self, request, pk):
        obj = self.get_queryset(request).filter(pk=pk).first()
        if obj is None:
            raise ClinicalError("Not found.", 'not_found', 404)
        return obj

    @api
    def get(self, request, pk):
        return Response(type(self).presenter(self._obj(request, pk)))

    @api
    def patch(self, request, pk):
        obj = self._obj(request, pk)
        return Response(type(self).presenter(type(self).saver(request.user, obj.branch, request.data, instance=obj)))

    @api
    def delete(self, request, pk):
        sc.delete_tariff(request.user, self._obj(request, pk))
        return Response(status=http.HTTPStatus.NO_CONTENT)


class VisitTariffListView(_TariffList):
    model, select = DoctorVisitTariff, ('doctor__staff__user',)
    saver = staticmethod(sc.save_visit_tariff)
    presenter = staticmethod(_visit_tariff_dict)


class VisitTariffDetailView(_TariffDetail):
    model, select = DoctorVisitTariff, ('doctor__staff__user',)
    saver = staticmethod(sc.save_visit_tariff)
    presenter = staticmethod(_visit_tariff_dict)


class NursingTariffListView(_TariffList):
    model = NursingTariff
    saver = staticmethod(sc.save_nursing_tariff)
    presenter = staticmethod(_nursing_tariff_dict)


class NursingTariffDetailView(_TariffDetail):
    model = NursingTariff
    saver = staticmethod(sc.save_nursing_tariff)
    presenter = staticmethod(_nursing_tariff_dict)


class NursingServiceListView(_TariffList):
    model = NursingService
    saver = staticmethod(sc.save_nursing_service)
    presenter = staticmethod(_service_dict)


class NursingServiceDetailView(_TariffDetail):
    model = NursingService
    saver = staticmethod(sc.save_nursing_service)
    presenter = staticmethod(_service_dict)


class TariffDoctorOptionsView(APIView):
    """Doctors of the branch for the fee form (admin)."""
    permission_classes = [IsAuthenticated, IsAdminUser]

    @api
    def get(self, request):
        from doctor.models import DoctorProfile
        qs = scope_queryset_to_branch(DoctorProfile.objects.select_related('staff__user').filter(staff__is_active=True), request.user,
                                      branch_field='staff__branch', branch_id=request.query_params.get('branch'))
        return Response({'results': [{'doctor_id': d.pk, 'name': f"Dr. {d.staff.user.get_full_name() or d.staff.user.username}"} for d in qs]})


class VisitChargingView(APIView):
    """CR-1 / D54a. Admin only (IsAdminUser), branch scoped. Nobody else can read or change the switch."""
    permission_classes = [IsAuthenticated, IsAdminUser]

    def _branch(self, request):
        from administration.models import Branch
        if is_group_admin_user(request.user):
            raw = request.query_params.get('branch') if request.method == 'GET' else request.data.get('branch')
            branch = Branch.objects.filter(pk=raw).first() if str(raw or '').isdigit() else None
            if branch is None:
                raise ClinicalError("Choose a branch first.")
            return branch
        branch = get_user_branch_any(request.user)
        if branch is None:
            raise ClinicalError("Your account is not assigned to a branch.", 'no_branch', 403)
        return branch

    @api
    def get(self, request):
        return Response({'results': sc.visit_charging_list(self._branch(request))})

    @api
    def post(self, request):
        return Response(sc.set_visit_charging(request.user, self._branch(request), request.data))


# ───────────────────────── nurse: pick lists and actions ─────────────────────────

class NurseDoctorChoicesView(APIView):
    permission_classes = [IsAuthenticated, IsNurse]

    @api
    def get(self, request):
        c = load_consultation(request, request.query_params.get('consultation'))
        return Response({'results': sc.doctor_choices(c)})


class NurseServiceChoicesView(APIView):
    permission_classes = [IsAuthenticated, IsNurse]

    @api
    def get(self, request):
        c = load_consultation(request, request.query_params.get('consultation'))
        return Response({'results': sc.service_choices(c.patient.branch_id)})


class DoctorVisitCreateView(APIView):
    """POST {consultation, doctor | guest_doctor, visited_at?, note?, client_key?}"""
    permission_classes = [IsAuthenticated, IsNurse]

    @api
    def post(self, request):
        c = load_consultation(request, request.data.get('consultation'))
        visit, created = sc.log_doctor_visit(request.user, c, request.data)
        return Response(sc.visit_dict(visit, request.user, 'nurse'), status=http.HTTPStatus.CREATED if created else http.HTTPStatus.OK)


class NursingServiceCreateView(APIView):
    """POST {consultation, service, quantity?, service_date?, client_key?}"""
    permission_classes = [IsAuthenticated, IsNurse]

    @api
    def post(self, request):
        c = load_consultation(request, request.data.get('consultation'))
        entry, created = sc.add_nursing_service(request.user, c, request.data)
        return Response(sc.nursing_dict(entry, request.user, 'nurse'), status=http.HTTPStatus.CREATED if created else http.HTTPStatus.OK)


class DailyLineConfirmView(APIView):
    permission_classes = [IsAuthenticated, IsNurse]

    @api
    def post(self, request, entry_id):
        return Response(sc.nursing_dict(sc.confirm_daily_line(request.user, entry_id), request.user, 'nurse'))


class DailyLineAdjustView(APIView):
    """POST {quantity, reason}"""
    permission_classes = [IsAuthenticated, IsNurse]

    @api
    def post(self, request, entry_id):
        row = sc.adjust_daily_line(request.user, entry_id, request.data.get('quantity'), request.data.get('reason'))
        return Response(sc.nursing_dict(row, request.user, 'nurse'))


class ServiceChargeVoidView(APIView):
    """POST {reason} — nurse: own entry (or the auto daily line) until billed; pharmacist: any entry."""
    permission_classes = [IsAuthenticated, CanVoidServiceCharge]

    @api
    def post(self, request, kind, entry_id):
        row = sc.void_entry(request.user, kind, entry_id, request.data.get('reason'))
        role = _get_role(request.user)
        return Response(sc.visit_dict(row, request.user, role) if kind == 'visit' else sc.nursing_dict(row, request.user, role))


# ───────────────────────── per-stay views ─────────────────────────

class StayServiceChargesView(APIView):
    permission_classes = [IsAuthenticated, CanViewStayCharges]

    @api
    def get(self, request, stay_id):
        stay = sc.stay_for_user(request.user, stay_id)
        if stay.status == StayStatus.ACTIVE and _get_role(request.user) == 'nurse':
            try:                                    # safety net: the nurse never waits for the nightly job (same idea as the task top-up)
                sc.ensure_daily_lines(stay)
            except Exception:                       # noqa: BLE001 — a failure here must not hide the list
                pass
        return Response(sc.stay_charges_payload(request.user, stay))


class ServiceChargeStaysOverviewView(APIView):
    """Active stays of the branch with their HELD charges (H4) — for pharmacy, reception, manager, admin."""
    permission_classes = [IsAuthenticated, CanSeeStayOverview]

    @api
    def get(self, request):
        from doctor.serializers import safe_get_patient_mrd, safe_get_patient_name
        user = request.user
        qs = Stay.objects.filter(status=StayStatus.ACTIVE).select_related('consultation__patient')
        if _get_role(user) == 'manager' and not is_group_admin_user(user):
            ids = {b.pk for b in get_manager_accessible_branches(user)}
            own = get_user_branch_any(user)
            if own:
                ids.add(own.pk)
            qs = qs.filter(branch_id__in=ids)
        else:
            qs = scope_queryset_to_branch(qs, user, branch_id=request.query_params.get('branch'))
        search = (request.query_params.get('search') or '').strip()
        if search:
            qs = qs.filter(Q(stay_number__icontains=search) | Q(consultation__patient__first_name__icontains=search)
                           | Q(consultation__patient__last_name__icontains=search) | Q(consultation__patient__mrd_number__icontains=search))
        rows = []
        stays = list(qs.order_by('-started_at')[:200])
        held = sc.held_totals_bulk([s.consultation_id for s in stays])            # 2 queries for all stays, not 2 per stay
        for s in stays:
            rows.append({'stay_id': s.pk, 'stay_number': s.stay_number, 'stay_type': s.stay_type,
                         'consultation_id': s.consultation_id, 'started_at': s.started_at,
                         'patient_name': safe_get_patient_name(s.consultation.patient),
                         'patient_mrd': safe_get_patient_mrd(s.consultation.patient),
                         'held_totals': sc._totals_dict(held[s.consultation_id])})
        return Response({'results': rows, 'job': sc.job_status()})
