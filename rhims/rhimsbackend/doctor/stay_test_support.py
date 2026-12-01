"""Fixture builders shared by the Stage 1 tests (doctor, administration, nurse)."""
from datetime import date

from django.contrib.auth.models import User
from django.utils import timezone

from administration.models import Branch, StaffProfile
from doctor.models import Consultation, DoctorProfile
from reception.models import ConsultationBill, Patient

_counter = {"n": 0}


def _n():
    _counter["n"] += 1
    return _counter["n"]


def make_branch(code):
    return Branch.objects.create(name=f"Branch {code}", code=code)


def make_staff(branch, role, username=None, **extra):
    n = _n()
    username = username or f"{role.lower().replace(' ', '')}{n}"
    user = User.objects.create_user(
        username=username, password="Pass#12345", first_name=role, last_name=str(n),
        email=f"{username}@example.com",
    )
    extra.setdefault("date_of_birth", date(1985, 1, 1))
    extra.setdefault("phone", f"+9198{n:08d}")
    if role == "Nurse":
        extra.setdefault("nursing_registration_number", f"KNMC-{n}")
        extra.setdefault("nursing_council", "Kerala Nurses and Midwives Council")
    staff = StaffProfile.objects.create(user=user, role=role, branch=branch, **extra)
    return user, staff


def make_doctor(branch, username=None):
    user, staff = make_staff(branch, "Doctor", username)
    profile, _ = DoctorProfile.objects.get_or_create(staff=staff)
    return user, profile


def make_patient(branch, first="Jane"):
    n = _n()
    return Patient.objects.create(
        first_name=first, last_name=f"P{n}", phone=f"98{n:08d}", gender="Female",
        age=30, branch=branch,
    )


def make_consultation(patient, doctor_user, doctor_profile, branch, bill_type="NEW",
                      with_bill=True, status="STARTED", on_date=None):
    """
    Mirrors the real flow: creating a ConsultationBill auto-creates its
    Consultation (reception/models.py ConsultationBill.save). `with_bill=False`
    builds the rare bill-less consultation directly.
    """
    if with_bill:
        bill = ConsultationBill.objects.create(
            branch=branch, patient=patient, doctor=doctor_profile,
            doctor_name="Dr. Test", consultation_type=bill_type,
            consultation_fee=300, payment_method="CASH",
        )
        cons = bill.consultation
        cons.status = status
        cons.consultation_date = on_date or timezone.localdate()
        cons.save(update_fields=["status", "consultation_date"])
        return cons
    return Consultation.objects.create(
        patient=patient, doctor=doctor_profile, doctor_user=doctor_user,
        status=status, consultation_date=on_date or timezone.localdate(),
    )
