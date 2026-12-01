# nurse/views.py
import logging

from django.db.models import Q
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from authentication.permissions import IsNurse
from authentication.utils import get_user_branch
from doctor.models import Consultation, ConsultationStatus, Stay, StayStatus
from nurse.serializers import NurseOPPatientSerializer, NurseStaySerializer

logger = logging.getLogger(__name__)

# OP consultations that are still "in clinic" (not finished, not under a stay).
_OP_IN_CLINIC = [
    ConsultationStatus.STARTED,
    ConsultationStatus.LAB_REQUESTED,
    ConsultationStatus.WAITING_FOR_LAB,
    ConsultationStatus.LAB_COMPLETED,
    ConsultationStatus.FOLLOWUP_REQUIRED,
]


class NursePatientsView(APIView):
    """
    GET /api/nurse/patients/        (read-only in Stage 1)

    Active stays (Observation + In-Patient) of the nurse's own branch, plus
    today's OP consultations still in clinic. Branch-scoped; a nurse with no
    branch gets nothing (fail closed). Optional ?search= (name / MRD / stay no.).
    """
    permission_classes = [IsAuthenticated, IsNurse]

    def get(self, request):
        branch = get_user_branch(request.user)
        if branch is None:
            return Response({"stays": [], "op_patients": [], "counts": {
                "observation": 0, "in_patient": 0, "op_in_clinic": 0}})

        search = (request.query_params.get("search") or "").strip()

        stays = (
            Stay.objects.filter(branch=branch, status=StayStatus.ACTIVE)
            .select_related("consultation__patient", "consultation__consultation_bill",
                            "consultation__doctor__staff__user", "consultation__guest_doctor",
                            "consultation__doctor_user")
            .order_by("-started_at")
        )
        ops = (
            Consultation.objects.filter(
                patient__branch=branch,
                consultation_date=timezone.localdate(),
                status__in=_OP_IN_CLINIC,
            )
            .exclude(consultation_bill__consultation_type="HOME_VISIT")
            .select_related("patient", "consultation_bill", "doctor__staff__user",
                            "guest_doctor", "doctor_user")
            .order_by("-consultation_id")
        )
        if search:
            stays = stays.filter(
                Q(stay_number__icontains=search)
                | Q(consultation__patient__first_name__icontains=search)
                | Q(consultation__patient__last_name__icontains=search)
                | Q(consultation__patient__mrd_number__icontains=search)
            )
            ops = ops.filter(
                Q(patient__first_name__icontains=search)
                | Q(patient__last_name__icontains=search)
                | Q(patient__mrd_number__icontains=search)
            )

        stays = list(stays)
        ops = list(ops)
        return Response({
            "stays": NurseStaySerializer(stays, many=True).data,
            "op_patients": NurseOPPatientSerializer(ops, many=True).data,
            "counts": {
                "observation": sum(1 for s in stays if s.stay_type == "OBSERVATION"),
                "in_patient": sum(1 for s in stays if s.stay_type == "IP"),
                "op_in_clinic": len(ops),
            },
        })
