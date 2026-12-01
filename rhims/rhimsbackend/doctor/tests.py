from django.contrib.auth.models import User
from rest_framework.test import APITestCase
from rest_framework import status
from rest_framework.test import APIClient
from datetime import date
from django.utils import timezone

from administration.models import Branch, StaffProfile
from doctor.models import (
    DoctorProfile,
    Consultation,
    Prescription,
    PrescriptionItem,
    FollowUpReminder,
)
from reception.models import Patient
from pharmacist.models import Medicine, RouteChoices


class DoctorAPITestCase(APITestCase):
    def setUp(self):
        # Every staff account and patient belongs to a branch (administration.StaffProfile validates this)
        self.branch = Branch.objects.create(name="Test Branch", code="TST")
        # Create users
        self.doctor_user = User.objects.create_user(
            username="testdoctor",
            first_name="Test",
            last_name="Doctor",
            password="testpassword"
        )
        self.admin_user = User.objects.create_superuser(
            username="adminuser",
            email="admin@example.com",
            password="adminpassword"
        )

        # Create doctor staff profile and retrieve/update the auto-created doctor profile
        self.doc_staff = StaffProfile.objects.create(
            user=self.doctor_user,
            branch=self.branch,
            role="Doctor",
            date_of_birth=date(1985, 5, 15),
            phone="+919876543210"
        )
        self.doctor_profile = DoctorProfile.objects.get(staff=self.doc_staff)
        self.doctor_profile.specialization = "Cardiology"
        self.doctor_profile.registration_number = "REG-12345"
        self.doctor_profile.department = "Cardiology"
        self.doctor_profile.consultation_fee = 600.00
        self.doctor_profile.is_available = True
        self.doctor_profile.save()

        # Create patient
        self.patient = Patient.objects.create(
            branch=self.branch,
            first_name="John",
            last_name="Doe",
            phone="9988776655",
            gender="Male",
            date_of_birth=date(1990, 8, 20)
        )

        # Create consultation
        self.consultation = Consultation.objects.create(
            patient=self.patient,
            doctor=self.doctor_profile,
            doctor_user=self.doctor_user,
            consultation_date=date.today(),
            chief_complaint="Chest pain"
        )

        # Create medicine
        self.medicine = Medicine.objects.create(
            branch=self.branch,
            name="Aspirin 75mg",
            generic_name="Aspirin",
            category="NSAID",
            unit="Tablet",
            medicine_type="TABLET",
            strength="75mg",
            default_route=RouteChoices.ORAL,
            is_active=True
        )

        # Create prescription
        self.prescription = Prescription.objects.create(
            consultation=self.consultation,
            prescribed_by=self.doctor_user,
            prescription_date=date.today(),
            notes="Take daily"
        )

        # Create prescription item
        self.prescription_item = PrescriptionItem.objects.create(
            prescription=self.prescription,
            medicine=self.medicine,
            dose_quantity=1.0,
            frequency="OD",
            duration_days=10,
            route=RouteChoices.ORAL,
            instructions="Take after breakfast"
        )

        # Create reminder
        self.reminder = FollowUpReminder.objects.create(
            patient=self.patient,
            consultation=self.consultation,
            followup_date=date.today() + timezone.timedelta(days=7),
            status="PENDING",
            reception_notes="Call to check up"
        )

        # Log in as doctor user by default
        self.client.force_authenticate(user=self.doctor_user)

    # ─────────────────────────────────────────────
    # DOCTOR PROFILE  —  GET /api/doctor/profile/  (read-only, own profile)
    # ─────────────────────────────────────────────
    # The doctor API deliberately exposes no profile list/create/update/delete:
    # profiles are created by the StaffProfile signal and managed by Admin.

    def test_profile_returns_own_profile(self):
        response = self.client.get("/api/doctor/profile/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["profile_id"], self.doctor_profile.profile_id)
        self.assertEqual(response.data["specialization"], "Cardiology")
        self.assertEqual(response.data["registration_number"], "REG-12345")
        self.assertEqual(response.data["branch"]["code"], "TST")

    def test_profile_requires_authentication(self):
        anon = APIClient()
        response = anon.get("/api/doctor/profile/")
        self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

    def test_profile_is_read_only(self):
        for method in ("post", "put", "patch", "delete"):
            response = getattr(self.client, method)("/api/doctor/profile/", {"specialization": "X"})
            self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED, method)
        self.doctor_profile.refresh_from_db()
        self.assertEqual(self.doctor_profile.specialization, "Cardiology")

    # ─────────────────────────────────────────────
    # CONSULTATIONS  —  list / read / update only
    # ─────────────────────────────────────────────
    # Consultations are created by Reception billing and are clinical records,
    # so the doctor API offers no create / replace / delete.

    def test_list_consultations(self):
        response = self.client.get("/api/doctor/consultations/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["total"], 1)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(response.data["results"][0]["consultation_id"], self.consultation.consultation_id)

    def test_list_consultations_only_shows_own(self):
        other_user, other_staff = self._make_other_doctor()
        other_patient = Patient.objects.create(
            branch=self.branch, first_name="Jane", last_name="Roe", phone="9000000001",
            gender="Female", date_of_birth=date(1992, 1, 1),
        )
        Consultation.objects.create(
            patient=other_patient, doctor=DoctorProfile.objects.get(staff=other_staff),
            doctor_user=other_user, consultation_date=date.today(), chief_complaint="Cough",
        )
        response = self.client.get("/api/doctor/consultations/")
        self.assertEqual(response.data["total"], 1)
        self.assertEqual(response.data["results"][0]["consultation_id"], self.consultation.consultation_id)

    def test_get_consultation(self):
        response = self.client.get(f"/api/doctor/consultations/{self.consultation.consultation_id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["chief_complaint"], "Chest pain")

    def test_get_consultation_not_found(self):
        response = self.client.get("/api/doctor/consultations/999999/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_patch_consultation(self):
        url = f"/api/doctor/consultations/{self.consultation.consultation_id}/"
        response = self.client.patch(url, {"chief_complaint": "Updated complaint"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["chief_complaint"], "Updated complaint")
        self.consultation.refresh_from_db()
        self.assertEqual(self.consultation.chief_complaint, "Updated complaint")

    def test_other_doctor_cannot_read_or_patch_consultation(self):
        other_user, _ = self._make_other_doctor()
        other = APIClient()
        other.force_authenticate(user=other_user)
        url = f"/api/doctor/consultations/{self.consultation.consultation_id}/"
        self.assertEqual(other.get(url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(other.patch(url, {"chief_complaint": "hijack"}).status_code, status.HTTP_403_FORBIDDEN)
        self.consultation.refresh_from_db()
        self.assertEqual(self.consultation.chief_complaint, "Chest pain")

    def test_consultation_create_replace_delete_not_exposed(self):
        url = f"/api/doctor/consultations/{self.consultation.consultation_id}/"
        self.assertEqual(self.client.post("/api/doctor/consultations/", {"chief_complaint": "x"}).status_code,
                         status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertEqual(self.client.put(url, {"chief_complaint": "x"}).status_code,
                         status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertEqual(self.client.delete(url).status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertTrue(Consultation.objects.filter(consultation_id=self.consultation.consultation_id).exists())

    # ─────────────────────────────────────────────
    # PRESCRIPTIONS  —  /api/doctor/prescriptions/
    # ─────────────────────────────────────────────

    def test_list_prescriptions(self):
        response = self.client.get(
            f"/api/doctor/prescriptions/?consultation={self.consultation.consultation_id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["total"], 1)
        self.assertEqual(response.data["results"][0]["prescription_id"], self.prescription.prescription_id)

    def test_create_prescription(self):
        data = {
            "consultation": self.consultation.consultation_id,
            "prescription_type": "FINAL",
            "prescription_date": str(date.today()),
            "notes": "Drink plenty of water",
        }
        response = self.client.post("/api/doctor/prescriptions/", data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        created = Prescription.objects.get(prescription_id=response.data["prescription_id"])
        self.assertEqual(created.prescribed_by, self.doctor_user)
        # a prescription becomes visible to the pharmacy queue the moment it is created
        self.assertTrue(created.is_sent_to_pharmacy)

    def test_create_prescription_requires_consultation(self):
        response = self.client.post("/api/doctor/prescriptions/", {"prescription_type": "FINAL"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_create_prescription_for_other_doctors_consultation_is_forbidden(self):
        other_user, _ = self._make_other_doctor()
        other = APIClient()
        other.force_authenticate(user=other_user)
        response = other.post("/api/doctor/prescriptions/", {
            "consultation": self.consultation.consultation_id,
            "prescription_type": "FINAL",
            "prescription_date": str(date.today()),
        })
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(Prescription.objects.count(), 1)

    def test_get_prescription_includes_items(self):
        response = self.client.get(f"/api/doctor/prescriptions/{self.prescription.prescription_id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["notes"], "Take daily")
        self.assertEqual(len(response.data["items"]), 1)
        self.assertEqual(response.data["items"][0]["item_id"], self.prescription_item.item_id)

    def test_patch_prescription(self):
        url = f"/api/doctor/prescriptions/{self.prescription.prescription_id}/"
        response = self.client.patch(url, {"notes": "Take daily with food"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["notes"], "Take daily with food")

    def test_put_prescription_not_allowed(self):
        url = f"/api/doctor/prescriptions/{self.prescription.prescription_id}/"
        response = self.client.put(url, {"prescription_type": "FINAL", "notes": "Fully revised"})
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_delete_prescription(self):
        url = f"/api/doctor/prescriptions/{self.prescription.prescription_id}/"
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Prescription.objects.filter(prescription_id=self.prescription.prescription_id).exists())

    # ─────────────────────────────────────────────
    # PRESCRIPTION ITEMS  —  nested under the prescription
    # ─────────────────────────────────────────────
    # Items are created/deleted via /prescriptions/<id>/items/[<item_id>/];
    # they are read as part of the prescription (see test_get_prescription_includes_items).

    def test_create_prescription_item(self):
        url = f"/api/doctor/prescriptions/{self.prescription.prescription_id}/items/"
        data = {
            "medicine": self.medicine.medicine_id,
            "dose_quantity": 2.0,
            "frequency": "BD",
            "duration_days": 5,
            "route": RouteChoices.ORAL,
            "instructions": "Take twice daily",
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(self.prescription.items.count(), 2)

    def test_list_items_route_is_not_exposed(self):
        url = f"/api/doctor/prescriptions/{self.prescription.prescription_id}/items/"
        self.assertEqual(self.client.get(url).status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_override_prescription_item_route(self):
        url = (f"/api/doctor/prescriptions/{self.prescription.prescription_id}"
               f"/items/{self.prescription_item.item_id}/override-route/")
        response = self.client.patch(url, {"route": RouteChoices.ORAL})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.prescription_item.refresh_from_db()
        self.assertTrue(self.prescription_item.is_route_overridden)

    def test_override_route_requires_a_route(self):
        url = (f"/api/doctor/prescriptions/{self.prescription.prescription_id}"
               f"/items/{self.prescription_item.item_id}/override-route/")
        self.assertEqual(self.client.patch(url, {}).status_code, status.HTTP_400_BAD_REQUEST)

    def test_delete_prescription_item(self):
        url = (f"/api/doctor/prescriptions/{self.prescription.prescription_id}"
               f"/items/{self.prescription_item.item_id}/")
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(PrescriptionItem.objects.filter(item_id=self.prescription_item.item_id).exists())

    def test_delete_item_under_wrong_prescription_is_404(self):
        other_rx = Prescription.objects.create(
            consultation=self.consultation, prescribed_by=self.doctor_user, prescription_date=date.today())
        url = f"/api/doctor/prescriptions/{other_rx.prescription_id}/items/{self.prescription_item.item_id}/"
        self.assertEqual(self.client.delete(url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertTrue(PrescriptionItem.objects.filter(item_id=self.prescription_item.item_id).exists())

    # ─────────────────────────────────────────────
    # FOLLOW-UP REMINDERS  —  /api/doctor/reminders/  (list / read / update)
    # ─────────────────────────────────────────────
    # Reminders are generated from consultations; reception works them
    # (called / booked / declined). No create / replace / delete is exposed.

    def test_list_reminders(self):
        response = self.client.get("/api/doctor/reminders/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["total"], 1)
        self.assertEqual(response.data["results"][0]["reminder_id"], self.reminder.reminder_id)

    def test_list_reminders_status_filter(self):
        self.assertEqual(self.client.get("/api/doctor/reminders/?status=PENDING").data["total"], 1)
        self.assertEqual(self.client.get("/api/doctor/reminders/?status=CALLED").data["total"], 0)

    def test_get_reminder(self):
        response = self.client.get(f"/api/doctor/reminders/{self.reminder.reminder_id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["reception_notes"], "Call to check up")

    def test_patch_reminder(self):
        url = f"/api/doctor/reminders/{self.reminder.reminder_id}/"
        response = self.client.patch(url, {"reception_notes": "Called, no response", "status": "NO_ANSWER"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.reminder.refresh_from_db()
        self.assertEqual(self.reminder.reception_notes, "Called, no response")
        self.assertEqual(self.reminder.status, "NO_ANSWER")

    def test_other_doctor_cannot_read_reminder(self):
        other_user, _ = self._make_other_doctor()
        other = APIClient()
        other.force_authenticate(user=other_user)
        response = other.get(f"/api/doctor/reminders/{self.reminder.reminder_id}/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_reminder_create_replace_delete_not_exposed(self):
        url = f"/api/doctor/reminders/{self.reminder.reminder_id}/"
        self.assertEqual(self.client.post("/api/doctor/reminders/", {}).status_code,
                         status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertEqual(self.client.put(url, {}).status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertEqual(self.client.delete(url).status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertTrue(FollowUpReminder.objects.filter(reminder_id=self.reminder.reminder_id).exists())

    def test_reminder_summary(self):
        response = self.client.get("/api/doctor/reminders/summary/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    # ─────────────────────────────────────────────
    # helpers
    # ─────────────────────────────────────────────

    def _make_other_doctor(self):
        """A second staff doctor in the same branch, with their own DoctorProfile (auto-created by signal)."""
        user = User.objects.create_user(username="otherdoctor", first_name="Other", last_name="Doc", password="pw")
        staff = StaffProfile.objects.create(
            user=user, branch=self.branch, role="Doctor",
            date_of_birth=date(1983, 3, 3), phone="+919876500000",
        )
        return user, staff
