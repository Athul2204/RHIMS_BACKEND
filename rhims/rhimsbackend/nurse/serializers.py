# nurse/serializers.py
"""
Nurse-facing serializers. EXPLICIT field lists only (R7): nurses never
receive prices (MOP/MRP), fees or any money field, so nothing here is
auto-generated from a model with `fields = "__all__"`.
"""
from rest_framework import serializers

from doctor.serializers import (
    safe_get_op_number, safe_get_patient_mrd, safe_get_patient_name,
)


class NurseStaySerializer(serializers.Serializer):
    stay_id = serializers.IntegerField()
    stay_number = serializers.CharField()
    stay_type = serializers.CharField()
    stay_type_display = serializers.CharField(source='get_stay_type_display')
    consultation_id = serializers.IntegerField()
    patient_name = serializers.SerializerMethodField()
    patient_mrd = serializers.SerializerMethodField()
    patient_age = serializers.IntegerField(source='consultation.patient.age', allow_null=True)
    patient_gender = serializers.CharField(source='consultation.patient.gender', allow_null=True)
    op_number = serializers.SerializerMethodField()
    doctor_fullname = serializers.SerializerMethodField()
    reason = serializers.CharField()
    room_bed = serializers.CharField()
    started_at = serializers.DateTimeField()

    def get_patient_name(self, obj):
        return safe_get_patient_name(obj.consultation.patient)

    def get_patient_mrd(self, obj):
        return safe_get_patient_mrd(obj.consultation.patient)

    def get_op_number(self, obj):
        return safe_get_op_number(obj.consultation)

    def get_doctor_fullname(self, obj):
        return obj.consultation.get_doctor_name()


class NurseOPPatientSerializer(serializers.Serializer):
    consultation_id = serializers.IntegerField()
    patient_name = serializers.SerializerMethodField()
    patient_mrd = serializers.SerializerMethodField()
    patient_age = serializers.IntegerField(source='patient.age', allow_null=True)
    patient_gender = serializers.CharField(source='patient.gender', allow_null=True)
    op_number = serializers.SerializerMethodField()
    doctor_fullname = serializers.SerializerMethodField()
    status = serializers.CharField()
    status_display = serializers.CharField(source='get_status_display')
    started_at = serializers.DateTimeField()

    def get_patient_name(self, obj):
        return safe_get_patient_name(obj.patient)

    def get_patient_mrd(self, obj):
        return safe_get_patient_mrd(obj.patient)

    def get_op_number(self, obj):
        return safe_get_op_number(obj)

    def get_doctor_fullname(self, obj):
        return obj.get_doctor_name()
