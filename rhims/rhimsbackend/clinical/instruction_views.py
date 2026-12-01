# clinical/instruction_views.py — Task 5 endpoints.
"""
GET  stays/<id>/instructions/               doctor / nurse / admin (branch-scoped)   list with entries
POST stays/<id>/instructions/               doctor                                   {text}
PATCH instructions/<id>/                    doctor                                   {text}
POST instructions/<id>/close/               doctor
POST instructions/<id>/entries/             nurse                                    {text, noted_at?, client_key?}
"""
from rest_framework import status as http
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from clinical import instructions as rules
from clinical.models import NursingInstruction
from clinical.permissions import IsAdminDoctorOrNurse
from clinical.services import ClinicalError
from clinical.views import api, load_consultation
from doctor.models import Stay


def _stay(request, stay_id):
    stay = Stay.objects.select_related('consultation__patient', 'branch').filter(pk=stay_id).first()
    if stay is None:
        raise ClinicalError('Stay not found.', 'not_found', 404)
    load_consultation(request, stay.consultation_id)            # 404 if the caller may not see this patient
    return stay


def _instruction(request, instruction_id):
    ins = NursingInstruction.objects.select_related('stay', 'created_by', 'closed_by').filter(pk=instruction_id).first()
    if ins is None:
        raise ClinicalError('Instruction not found.', 'not_found', 404)
    load_consultation(request, ins.consultation_id)
    return ins


class StayInstructionsView(APIView):
    permission_classes = [IsAuthenticated, IsAdminDoctorOrNurse]

    @api
    def get(self, request, stay_id):
        stay = _stay(request, stay_id)
        return Response({'results': rules.instructions_for_consultation(stay.consultation)})

    @api
    def post(self, request, stay_id):
        stay = _stay(request, stay_id)
        ins = rules.create_instruction(request.user, stay, request.data.get('text'))
        ins = _instruction(request, ins.pk)
        return Response(rules.instruction_dict(ins), status=http.HTTP_201_CREATED)


class InstructionDetailView(APIView):
    permission_classes = [IsAuthenticated, IsAdminDoctorOrNurse]

    @api
    def patch(self, request, instruction_id):
        ins = rules.update_instruction(request.user, _instruction(request, instruction_id), request.data.get('text'))
        return Response(rules.instruction_dict(_instruction(request, ins.pk)))


class InstructionCloseView(APIView):
    permission_classes = [IsAuthenticated, IsAdminDoctorOrNurse]

    @api
    def post(self, request, instruction_id):
        ins = rules.close_instruction(request.user, _instruction(request, instruction_id))
        return Response(rules.instruction_dict(_instruction(request, ins.pk)))


class InstructionEntriesView(APIView):
    permission_classes = [IsAuthenticated, IsAdminDoctorOrNurse]

    @api
    def post(self, request, instruction_id):
        ins = _instruction(request, instruction_id)
        entry, created = rules.add_entry(request.user, ins, request.data.get('text'),
                                         request.data.get('noted_at'), request.data.get('client_key'))
        body = rules.instruction_dict(_instruction(request, ins.pk))
        return Response(body, status=http.HTTP_201_CREATED if created else http.HTTP_200_OK)
