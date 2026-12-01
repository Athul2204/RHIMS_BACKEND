"""Task 3 tests — billed prescriptions are locked; no new prescriptions on closed consultations."""
from datetime import date

from django.test import TestCase
from rest_framework.test import APIClient

from clinical.test_support import make_medicine
from doctor.models import ConsultationStatus as CS, Prescription, PrescriptionItem
from doctor.stay_test_support import make_branch, make_consultation, make_doctor, make_patient
from pharmacist.models import PharmacyBill, RouteChoices


class LockBase(TestCase):
    def setUp(self):
        self.branch = make_branch("TVM")
        self.doc_user, self.doc = make_doctor(self.branch)
        self.patient = make_patient(self.branch)
        self.cons = make_consultation(self.patient, self.doc_user, self.doc, self.branch)
        self.med = make_medicine(self.branch, "Paracetamol")
        self.client = APIClient()
        self.client.force_authenticate(self.doc_user)
        self.rx = Prescription.objects.create(consultation=self.cons, prescription_type="FINAL",
                                              prescription_date=date.today(), prescribed_by=self.doc_user)
        self.item = PrescriptionItem.objects.create(prescription=self.rx, medicine=self.med, dose_quantity=1,
                                                    frequency="OD", duration_days=5, route=RouteChoices.ORAL)
        self.base = f"/api/doctor/prescriptions/{self.rx.prescription_id}/"

    def bill(self, status="DRAFT"):
        return PharmacyBill.objects.create(branch=self.branch, patient=self.patient, consultation=self.cons,
                                           prescription=self.rx, bill_status=status)

    def add_item(self):
        return self.client.post(self.base + "items/", {"medicine": self.med.pk, "dose_quantity": 1, "frequency": "OD",
                                                       "duration_days": 3, "route": "ORAL"}, format="json")

    def new_rx(self, cons=None):
        return self.client.post("/api/doctor/prescriptions/", {
            "consultation": (cons or self.cons).consultation_id, "prescription_type": "FINAL",
            "prescription_date": str(date.today())}, format="json")


class ItemLockTests(LockBase):
    def test_unbilled_prescription_is_editable(self):
        self.assertEqual(self.add_item().status_code, 201)
        it = self.rx.items.first()
        self.assertEqual(self.client.patch(f"{self.base}items/{it.pk}/override-quantity/", {"quantity": 7}, format="json").status_code, 200)
        self.assertEqual(self.client.delete(f"{self.base}items/{it.pk}/").status_code, 204)

    def test_billed_prescription_refuses_add_edit_delete(self):
        self.bill()
        n = self.rx.items.count()
        r = self.add_item()
        self.assertEqual((r.status_code, r.data["code"]), (409, "prescription_locked"))
        self.assertIn("billed by pharmacy", r.data["error"])
        for url, body in ((f"{self.base}items/{self.item.pk}/override-quantity/", {"quantity": 9}),
                          (f"{self.base}items/{self.item.pk}/override-route/", {"route": "IV"})):
            self.assertEqual(self.client.patch(url, body, format="json").status_code, 409)
        self.assertEqual(self.client.delete(f"{self.base}items/{self.item.pk}/").status_code, 409)
        self.assertEqual(self.rx.items.count(), n)
        self.item.refresh_from_db()
        self.assertNotEqual(self.item.quantity, 9)

    def test_cancelled_bill_unlocks_editing(self):
        b = self.bill()
        self.assertEqual(self.add_item().status_code, 409)
        PharmacyBill.objects.filter(pk=b.pk).update(bill_status="CANCELLED")
        self.assertEqual(self.add_item().status_code, 201)
        self.assertEqual(self.client.delete(f"{self.base}items/{self.item.pk}/").status_code, 204)

    def test_whole_prescription_delete_ignores_cancelled_bills(self):
        b = self.bill()
        self.assertEqual(self.client.delete(self.base).status_code, 400)
        PharmacyBill.objects.filter(pk=b.pk).update(bill_status="CANCELLED")
        self.assertEqual(self.client.delete(self.base).status_code, 204)


class CreationRuleTests(LockBase):
    def set_status(self, s):
        type(self.cons).objects.filter(pk=self.cons.pk).update(status=s)

    def test_completed_and_cancelled_consultations_refuse_new_prescriptions(self):
        for s in (CS.COMPLETED, CS.CANCELLED):
            self.set_status(s)
            r = self.new_rx()
            self.assertEqual((r.status_code, r.data["code"]), (400, "consultation_closed"), s)

    def test_open_and_discharge_consultations_still_allow_prescriptions(self):
        for s in (CS.STARTED, CS.ADMITTED, CS.DISCHARGE_INITIATED):
            self.set_status(s)
            self.assertEqual(self.new_rx().status_code, 201, s)
