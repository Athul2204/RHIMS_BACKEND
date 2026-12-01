# doctor/stay_views.py
"""
Stage 1 endpoints for Observation / In-Patient stays. Kept in its own module
so the large existing doctor/views.py is not touched; it reuses that module's
access helpers so stays follow exactly the same doctor/admin/branch rules as
consultations.

POST consultations/<id>/observe/     put under observation   (doctor)
POST consultations/<id>/admit/       admit as in-patient     (doctor)
POST stays/<id>/convert-to-ip/       Observation -> IP       (doctor)
GET  stays/?type=&status=&consultation=&search=&page=&per_page=
GET  stays/<id>/
"""
import logging
import traceback

from django.db.models import Q
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from authentication.permissions import IsAdminOrDoctor, IsDoctor
from authentication.utils import is_group_admin_user, scope_queryset_to_branch
from doctor.models import Consultation, Stay, StayStatus, StayType
from doctor.serializers import StaySerializer
from doctor.services import stay_engine
from doctor.services.stay_engine import StayError
from doctor.views import (
    _can_access_consultation, _get_role_extended, _is_admin, _safe_detail,
)

logger = logging.getLogger(__name__)

_STAY_SELECT = (
    "branch", "consultation", "consultation__patient", "consultation__consultation_bill",
    "consultation__doctor__staff__user", "consultation__guest_doctor",
    "consultation__doctor_user", "started_by", "converted_from",
)


def _stays_for_user(request):
    """Same visibility rules as ConsultationListView, applied to stays."""
    user = request.user
    qs = Stay.objects.select_related(*_STAY_SELECT)
    role, is_guest, guest_id, doctor_profile_id = _get_role_extended(user)

    if is_group_admin_user(user) or _is_admin(user):
        return scope_queryset_to_branch(
            qs, user, branch_field="branch", branch_id=request.query_params.get("branch")
        )
    if role == "doctor":
        if is_guest and guest_id:
            return qs.filter(consultation__guest_doctor_id=guest_id)
        if doctor_profile_id:
            return qs.filter(
                Q(consultation__doctor_id=doctor_profile_id) | Q(consultation__doctor_user=user)
            )
    return qs.none()


class _StayActionMixin:
    permission_classes = [IsAuthenticated, IsDoctor]

    def _fail(self, message, http_status=status.HTTP_400_BAD_REQUEST):
        return Response({"error": message}, status=http_status)


class ConsultationStayStartView(_StayActionMixin, APIView):
    """Subclassed by Observe / Admit; `engine_call` picks the action."""
    engine_call = None

    def post(self, request, consultation_id):
        try:
            consultation = Consultation.objects.select_related("patient").get(pk=consultation_id)
        except Consultation.DoesNotExist:
            return self._fail("Consultation not found", status.HTTP_404_NOT_FOUND)
        if not _can_access_consultation(request.user, consultation):
            return self._fail("Access denied", status.HTTP_403_FORBIDDEN)
        try:
            stay = type(self).engine_call(
                consultation_id, request.user,
                request.data.get("reason"), request.data.get("room_bed", ""),
                instructions=request.data.get("instructions"),
            )
        except StayError as exc:
            return self._fail(str(exc))
        except Exception as exc:
            logger.error(f"[Stay start] {exc}\n{traceback.format_exc()}")
            return Response({"error": "Failed to start stay", "detail": _safe_detail(exc)},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        stay = Stay.objects.select_related(*_STAY_SELECT).get(pk=stay.pk)
        return Response(StaySerializer(stay).data, status=status.HTTP_201_CREATED)


class ConsultationObserveView(ConsultationStayStartView):
    engine_call = staticmethod(stay_engine.start_observation)


class ConsultationAdmitView(ConsultationStayStartView):
    engine_call = staticmethod(stay_engine.admit)


class StayConvertToIPView(_StayActionMixin, APIView):
    def post(self, request, stay_id):
        try:
            stay = Stay.objects.select_related("consultation__patient").get(pk=stay_id)
        except Stay.DoesNotExist:
            return self._fail("Stay not found", status.HTTP_404_NOT_FOUND)
        if not _can_access_consultation(request.user, stay.consultation):
            return self._fail("Access denied", status.HTTP_403_FORBIDDEN)
        try:
            new_stay = stay_engine.convert_to_ip(
                stay_id, request.user,
                request.data.get("reason", ""), request.data.get("room_bed"),
            )
        except StayError as exc:
            return self._fail(str(exc))
        except Exception as exc:
            logger.error(f"[Stay convert] {exc}\n{traceback.format_exc()}")
            return Response({"error": "Failed to convert stay", "detail": _safe_detail(exc)},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        new_stay = Stay.objects.select_related(*_STAY_SELECT).get(pk=new_stay.pk)
        return Response(StaySerializer(new_stay).data, status=status.HTTP_201_CREATED)


class StayListView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrDoctor]

    def get(self, request):
        try:
            qs = _stays_for_user(request)
            qp = request.query_params

            stay_type = (qp.get("type") or "").upper().strip()
            if stay_type:
                if stay_type not in StayType.values:
                    return Response({"error": f"Invalid type '{stay_type}'."}, status=400)
                qs = qs.filter(stay_type=stay_type)

            statuses = [s.strip().upper() for s in (qp.get("status") or "").split(",") if s.strip()]
            if statuses:
                bad = [s for s in statuses if s not in StayStatus.values]
                if bad:
                    return Response({"error": f"Invalid status '{bad[0]}'."}, status=400)
                qs = qs.filter(status__in=statuses)

            consultation_id = qp.get("consultation")
            if consultation_id:
                if not str(consultation_id).isdigit():
                    return Response({"error": "Invalid consultation id."}, status=400)
                qs = qs.filter(consultation_id=consultation_id)

            search = (qp.get("search") or "").strip()
            if search:
                qs = qs.filter(
                    Q(stay_number__icontains=search)
                    | Q(consultation__patient__first_name__icontains=search)
                    | Q(consultation__patient__last_name__icontains=search)
                    | Q(consultation__patient__mrd_number__icontains=search)
                )

            qs = qs.order_by("-stay_id")
            try:
                page = max(int(qp.get("page", 1)), 1)
                per_page = min(max(int(qp.get("per_page", 20)), 1), 100)
            except ValueError:
                return Response({"error": "page and per_page must be integers."}, status=400)
            total = qs.count()
            rows = qs[(page - 1) * per_page: page * per_page]
            return Response({
                "total": total, "page": page, "per_page": per_page,
                "results": StaySerializer(rows, many=True).data,
            })
        except Exception as exc:
            logger.error(f"[StayList] {exc}\n{traceback.format_exc()}")
            return Response({"error": "Failed to fetch stays", "detail": _safe_detail(exc)},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class StayDetailView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrDoctor]

    def get(self, request, stay_id):
        stay = _stays_for_user(request).filter(pk=stay_id).first()
        if stay is None:
            return Response({"error": "Stay not found"}, status=status.HTTP_404_NOT_FOUND)
        return Response(StaySerializer(stay).data)
