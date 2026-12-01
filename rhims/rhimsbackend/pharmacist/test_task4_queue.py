"""Task 4 tests — pharmacy prescription queue."""
from datetime import date, timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from clinical.test_support import make_medicine, make_staff
from doctor.models import Prescription, PrescriptionItem
from doctor.services import stay_engine
from doctor.stay_test_support import make_branch, make_consultation, make_doctor, make_patient
from pharmacist.models import PharmacyBill, RouteChoices

URL = "/api/pharmacist/prescriptions/"


class QueueBase(TestCase):
    def setUp(self):
        self.branch = make_branch("TVM")
        self.doc_user, self.doc = make_doctor(self.branch)
        self.pharm_user, _ = make_staff(self.branch, "Pharmacist")
        self.med = make_medicine(self.branch, "Paracetamol")
        self.api = APIClient()
        self.api.force_authenticate(self.pharm_user)

    def consult(self, first_visit_days_ago=0):
        patient = make_patient(self.branch)
        return make_consultation(patient, self.doc_user, self.doc, self.branch,
                                 on_date=timezone.localdate() - timedelta(days=first_visit_days_ago))

    def rx(self, cons, days_ago=0):
        rx = Prescription.objects.create(consultation=cons, prescription_type="FINAL", is_sent_to_pharmacy=True,
                                         prescription_date=timezone.localdate() - timedelta(days=days_ago),
                                         prescribed_by=self.doc_user)
        PrescriptionItem.objects.create(prescription=rx, medicine=self.med, dose_quantity=1, frequency="OD",
                                        duration_days=2, route=RouteChoices.ORAL)
        return rx

    def bill(self, rx, bill_status="OPEN"):
        return PharmacyBill.objects.create(branch=self.branch, patient=rx.consultation.patient,
                                           consultation=rx.consultation, prescription=rx, bill_status=bill_status)

    def ids(self, **params):
        r = self.api.get(URL, params)
        self.assertEqual(r.status_code, 200, r.data)
        return [p["prescription_id"] for c in r.data for p in c["prescriptions"]]


class QueueTests(QueueBase):
    def test_filters_by_prescription_date_not_first_visit_date(self):
        cons = self.consult(first_visit_days_ago=3)          # stay began 3 days ago
        stay_engine.admit(cons.pk, self.doc_user, "IV", "Bed 4")
        today_rx = self.rx(cons, days_ago=0)                 # written on day 3 of the stay
        old_rx = self.rx(cons, days_ago=3)
        today = str(timezone.localdate())
        self.assertEqual(self.ids(date=today, status="all"), [today_rx.pk])
        self.assertEqual(self.ids(date=str(timezone.localdate() - timedelta(days=3)), status="all"), [old_rx.pk])

    def test_default_view_is_pending(self):
        a = self.rx(self.consult()); b = self.rx(self.consult())
        self.bill(b)
        self.assertEqual(self.ids(), [a.pk])
        self.assertEqual(sorted(self.ids(status="all")), sorted([a.pk, b.pk]))

    def test_cancelled_bill_goes_back_to_pending(self):
        a = self.rx(self.consult())
        self.bill(a, "CANCELLED")
        self.assertEqual(self.ids(), [a.pk])

    def test_pending_shows_old_stay_prescriptions_but_only_recent_outpatient(self):
        stay_cons = self.consult(first_visit_days_ago=20)
        stay_engine.admit(stay_cons.pk, self.doc_user, "IV", "Bed 4")
        old_stay_rx = self.rx(stay_cons, days_ago=15)
        old_op_rx = self.rx(self.consult(), days_ago=10)
        recent_op_rx = self.rx(self.consult(), days_ago=6)
        got = self.ids()
        self.assertIn(old_stay_rx.pk, got)
        self.assertIn(recent_op_rx.pk, got)
        self.assertNotIn(old_op_rx.pk, got)
        self.assertIn(old_op_rx.pk, self.ids(status="all"))

    def test_billed_unpaid_is_separate_from_dispensed(self):
        unpaid = self.bill(self.rx(self.consult()), "OPEN")
        paid = self.bill(self.rx(self.consult()), "PAID")
        r = self.api.get(URL, {"status": "all"})
        by_id = {p["prescription_id"]: p["prescription_status"] for c in r.data for p in c["prescriptions"]}
        self.assertEqual(by_id[unpaid.prescription_id], "BILLED_UNPAID")
        self.assertEqual(by_id[paid.prescription_id], "DISPENSED")
        self.assertEqual(self.ids(status="billed"), [unpaid.prescription_id])
        self.assertEqual(self.ids(status="dispensed"), [paid.prescription_id])

    def test_stay_patient_gets_room_bed_badge_and_outpatient_does_not(self):
        cons = self.consult()
        stay_engine.admit(cons.pk, self.doc_user, "IV", "Room 12 / Bed 2")
        self.rx(cons); self.rx(self.consult())
        r = self.api.get(URL, {"status": "all"})
        stays = [c["stay"] for c in r.data]
        self.assertEqual(sum(1 for s in stays if s), 1)
        badge = next(s for s in stays if s)["badge"]
        self.assertIn("Room 12 / Bed 2", badge)
        self.assertTrue(badge.startswith("IP"))

    def test_bad_status_is_rejected(self):
        self.assertEqual(self.api.get(URL, {"status": "bogus"}).status_code, 400)
