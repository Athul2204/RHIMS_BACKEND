from django.test import TestCase
from django.contrib.auth.models import User
from django.utils import timezone
from datetime import date, timedelta

from reception.models import Patient, ConsultationBill
from reception.serializers import ConsultationBillSerializer
from administration.models import Branch, StaffProfile, BillingDepartment
from doctor.models import DoctorProfile


class ConsultationBillSerializerTestCase(TestCase):
    def setUp(self):
        # Every staff account and patient belongs to a branch (administration.StaffProfile validates this)
        self.branch = Branch.objects.create(name="Test Branch", code="TST")
        # Create user and staff profile for the doctor
        self.doc_user = User.objects.create_user(
            username="testdoctor",
            first_name="Test",
            last_name="Doctor",
            password="testpassword"
        )
        self.doc_staff = StaffProfile.objects.create(
            user=self.doc_user,
            branch=self.branch,
            role="Doctor",
            date_of_birth=date(1990, 1, 1), # Over 25 years old
            phone="+919876543210"
        )
        self.doctor, _ = DoctorProfile.objects.get_or_create(staff=self.doc_staff)
        self.doctor.specialization = "Cardiology"
        self.doctor.consultation_fee = 500.00
        self.doctor.is_available = True
        self.doctor.save()

        # Create patient
        self.patient = Patient.objects.create(
            branch=self.branch,
            first_name="Jane",
            last_name="Doe",
            phone="9876543210",
            gender="Female",
            date_of_birth=date(1995, 5, 15)
        )

    def test_missing_doctor_name_with_doctor_profile_succeeds(self):
        """
        Omitting doctor_name in the input data when a doctor profile is supplied
        should succeed and automatically populate doctor_name from the profile.
        """
        data = {
            "patient": self.patient.patient_id,
            "doctor": self.doctor.profile_id,
            "consultation_fee": 500.00,
            "payment_method": "CASH",
            "consultation_type": "NEW"
        }
        serializer = ConsultationBillSerializer(data=data)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        
        # Save the bill and verify doctor_name was populated
        bill = serializer.save()
        self.assertEqual(bill.doctor_name, "Dr. Test Doctor")

    def test_upi_payment_requires_reference(self):
        """
        If payment_method is UPI, a valid upi_reference is required.
        """
        # Missing reference fails
        data = {
            "patient": self.patient.patient_id,
            "doctor": self.doctor.profile_id,
            "consultation_fee": 500.00,
            "payment_method": "UPI",
            "consultation_type": "NEW"
        }
        serializer = ConsultationBillSerializer(data=data)
        self.assertFalse(serializer.is_valid())
        self.assertIn("upi_reference", serializer.errors)

        # Supplying reference succeeds
        data["upi_reference"] = "UPI-TXN-12345"
        serializer = ConsultationBillSerializer(data=data)
        self.assertTrue(serializer.is_valid(), serializer.errors)

    # ── Revisit rule: DEPARTMENT based (not doctor based) ───────────────
    _doctor_seq = 0

    def _make_doctor(self, username, department):
        type(self)._doctor_seq += 1
        phone = f"+9198765{10000 + type(self)._doctor_seq:05d}"
        user = User.objects.create_user(username=username, first_name=username, last_name="Doc", password="pw")
        staff = StaffProfile.objects.create(
            user=user, branch=self.branch, role="Doctor",
            date_of_birth=date(1990, 1, 1), phone=phone,
        )
        doc, _ = DoctorProfile.objects.get_or_create(staff=staff)
        doc.department = department
        doc.consultation_fee = 500.00
        doc.is_available = True
        doc.save()
        return doc

    def _paid_new_bill(self, doctor, department):
        bill = ConsultationBill.objects.create(
            patient=self.patient, doctor=doctor, doctor_name="Dr. X",
            consultation_fee=500.00, consultation_type="NEW",
            payment_method="CASH", payment_status="PAID",
            billed_department=department,
        )
        bill.revisit_valid_until = date.today() + timedelta(days=2)
        bill.save()
        return bill

    def _revisit_data(self, doctor, department=None):
        data = {
            "patient": self.patient.patient_id,
            "doctor": doctor.profile_id,
            "consultation_fee": 0.00,
            "payment_method": "CASH",
            "consultation_type": "REVISIT",
        }
        if department is not None:
            data["billed_department"] = department.pk
        return data

    def test_revisit_bill_requires_valid_window(self):
        """
        A REVISIT consultation requires an active revisit window (within 2 days
        of a previous NEW consultation) IN THE SAME DEPARTMENT.
        """
        cardio = BillingDepartment.objects.create(name="Cardiology")
        self.doctor.department = "Cardiology"
        self.doctor.save()

        # 1. No previous bill - should fail
        data = self._revisit_data(self.doctor)
        serializer = ConsultationBillSerializer(data=data)
        self.assertFalse(serializer.is_valid())
        self.assertIn("consultation_type", serializer.errors)

        # 2. Add a paid NEW bill in Cardiology
        self._paid_new_bill(self.doctor, cardio)

        # 3. Revisit now succeeds (department defaults from the doctor)
        serializer = ConsultationBillSerializer(data=data)
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_revisit_same_department_different_doctor_is_free(self):
        cardio = BillingDepartment.objects.create(name="Cardiology")
        self.doctor.department = "Cardiology"
        self.doctor.save()
        other_cardiologist = self._make_doctor("othercardio", "Cardiology")
        self._paid_new_bill(self.doctor, cardio)

        serializer = ConsultationBillSerializer(data=self._revisit_data(other_cardiologist))
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_revisit_same_doctor_different_department_is_not_free(self):
        cardio = BillingDepartment.objects.create(name="Cardiology")
        gen_med = BillingDepartment.objects.create(name="General Medicine")
        self.doctor.department = "Cardiology"
        self.doctor.save()
        self._paid_new_bill(self.doctor, cardio)

        # Same doctor, but billed under a different department -> must pay as NEW
        serializer = ConsultationBillSerializer(data=self._revisit_data(self.doctor, gen_med))
        self.assertFalse(serializer.is_valid())
        self.assertIn("consultation_type", serializer.errors)

    def test_revisit_different_doctor_different_department_is_not_free(self):
        cardio = BillingDepartment.objects.create(name="Cardiology")
        BillingDepartment.objects.create(name="Orthopaedics")
        self.doctor.department = "Cardiology"
        self.doctor.save()
        orthopod = self._make_doctor("orthodoc", "Orthopaedics")
        self._paid_new_bill(self.doctor, cardio)

        serializer = ConsultationBillSerializer(data=self._revisit_data(orthopod))
        self.assertFalse(serializer.is_valid())
        self.assertIn("consultation_type", serializer.errors)

    def test_patient_is_revisit_eligible_per_department(self):
        from reception.models import patient_is_revisit_eligible
        cardio = BillingDepartment.objects.create(name="Cardiology")
        ortho = BillingDepartment.objects.create(name="Orthopaedics")
        self._paid_new_bill(self.doctor, cardio)

        self.assertTrue(patient_is_revisit_eligible(self.patient, cardio))
        self.assertFalse(patient_is_revisit_eligible(self.patient, ortho))
        # Unknown department can never be verified -> bill as NEW
        self.assertFalse(patient_is_revisit_eligible(self.patient, None))
