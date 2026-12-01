"""Task 1 tests: one owner for the consultation status; repair command."""
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from rest_framework.test import APIClient

from doctor.models import ConsultationStatus as CS, DischargeRequest, Stay, StayStatus
from doctor.services import stay_engine
from doctor.services.consultation_status import apply_lab_status, lab_may_change_status
from doctor.stay_test_support import make_branch, make_consultation, make_doctor, make_patient, make_staff
from lab.models import LabBill, LabRequest, LabRequestStatus


class LabStatusBase(TestCase):
    """Drives the real lab endpoint (PATCH lab/requests/<id>/status/), the live writer of the status."""

    def setUp(self):
        self.branch = make_branch("TVM")
        self.doc_user, self.doc = make_doctor(self.branch)
        self.lab_user, _ = make_staff(self.branch, "Lab Technician")
        self.patient = make_patient(self.branch)
        self.cons = make_consultation(self.patient, self.doc_user, self.doc, self.branch)
        self.lab = APIClient()
        self.lab.force_authenticate(self.lab_user)

    def lab_request(self):
        req = LabRequest.objects.create(
            branch=self.branch, consultation=self.cons, patient=self.patient, requested_by=self.doc_user)
        LabBill.objects.create(lab_request=req, patient=self.patient, subtotal=Decimal("100"), discount=0,
                               paid_amount=Decimal("100"), payment_method="CASH", billed_by=self.lab_user)
        return req

    def move(self, req, new_status):
        r = self.lab.patch(f"/api/lab/requests/{req.pk}/status/", {"status": new_status}, format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def collect(self, req):
        self.move(req, LabRequestStatus.SAMPLE_COLLECTED)

    def deliver(self, req):
        LabRequest.objects.filter(pk=req.pk).update(status=LabRequestStatus.VERIFIED)
        self.move(req, LabRequestStatus.DELIVERED)

    def status(self):
        self.cons.refresh_from_db()
        return self.cons.status


class LabHelperTests(LabStatusBase):
    def test_outpatient_flow_unchanged(self):
        req = self.lab_request()
        self.collect(req)
        self.assertEqual(self.status(), CS.WAITING_FOR_LAB)
        self.deliver(req)
        self.assertEqual(self.status(), CS.LAB_COMPLETED)

    def test_protected_statuses_are_never_changed(self):
        for protected in (CS.UNDER_OBSERVATION, CS.ADMITTED, CS.DISCHARGE_INITIATED, CS.COMPLETED, CS.CANCELLED):
            with self.subTest(protected):
                type(self.cons).objects.filter(pk=self.cons.pk).update(status=protected)
                self.cons.refresh_from_db()
                self.assertFalse(lab_may_change_status(self.cons))
                req = self.lab_request()
                self.collect(req)
                self.assertEqual(self.status(), protected)
                self.deliver(req)
                self.assertEqual(self.status(), protected)
                self.assertFalse(apply_lab_status(self.cons, CS.LAB_COMPLETED))

    def test_active_stay_blocks_lab_even_if_row_is_damaged(self):
        stay_engine.start_observation(self.cons.pk, self.doc_user, "monitor")
        type(self.cons).objects.filter(pk=self.cons.pk).update(status=CS.STARTED)
        self.cons.refresh_from_db()
        self.assertFalse(lab_may_change_status(self.cons))

    def test_observed_patient_keeps_status_through_lab_cycle(self):
        stay_engine.start_observation(self.cons.pk, self.doc_user, "monitor")
        req = self.lab_request()
        self.collect(req)
        self.assertEqual(self.status(), CS.UNDER_OBSERVATION)
        self.deliver(req)
        self.assertEqual(self.status(), CS.UNDER_OBSERVATION)

    def test_admitted_patient_keeps_status_through_lab_cycle(self):
        stay_engine.admit(self.cons.pk, self.doc_user, "IV")
        req = self.lab_request()
        self.collect(req)
        self.deliver(req)
        self.assertEqual(self.status(), CS.ADMITTED)


class RepairCommandTests(LabStatusBase):
    def damage(self, status):
        type(self.cons).objects.filter(pk=self.cons.pk).update(status=status)

    def run_cmd(self, *args):
        out = StringIO()
        call_command("repair_stay_status", *args, stdout=out)
        return out.getvalue()

    def test_dry_run_changes_nothing(self):
        stay_engine.admit(self.cons.pk, self.doc_user, "IV")
        self.damage(CS.LAB_COMPLETED)
        out = self.run_cmd("--dry-run")
        self.assertIn("would repair 1", out)
        self.assertEqual(self.status(), CS.LAB_COMPLETED)

    def test_repairs_admitted_and_observed(self):
        stay_engine.start_observation(self.cons.pk, self.doc_user, "monitor")
        self.damage(CS.WAITING_FOR_LAB)
        self.run_cmd()
        self.assertEqual(self.status(), CS.UNDER_OBSERVATION)
        stay = Stay.objects.get(consultation=self.cons, status=StayStatus.ACTIVE)
        stay_engine.convert_to_ip(stay.pk, self.doc_user, "worse")
        self.damage(CS.LAB_COMPLETED)
        self.run_cmd("--consultation", str(self.cons.pk))
        self.assertEqual(self.status(), CS.ADMITTED)

    def test_open_discharge_restores_discharge_initiated(self):
        stay_engine.admit(self.cons.pk, self.doc_user, "IV")
        stay = Stay.objects.get(consultation=self.cons)
        DischargeRequest.objects.create(
            branch=self.branch, stay=stay, consultation=self.cons, outcome="DISCHARGED",
            previous_consultation_status=CS.ADMITTED, initiated_by=self.doc_user)
        self.damage(CS.LAB_COMPLETED)
        self.run_cmd()
        self.assertEqual(self.status(), CS.DISCHARGE_INITIATED)

    def test_healthy_and_finished_rows_untouched(self):
        self.damage(CS.LAB_COMPLETED)  # plain outpatient: no stay, nothing to repair
        self.assertIn("repaired 0", self.run_cmd())
        self.assertEqual(self.status(), CS.LAB_COMPLETED)
