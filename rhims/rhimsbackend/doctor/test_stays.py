"""Stage 1 tests — Observation / In-Patient stays."""
import threading
from unittest import skipUnless

from django.db import IntegrityError, connection, transaction
from django.test import TestCase, TransactionTestCase
from rest_framework.test import APIClient

from administration.models import AuditLog
from doctor.models import (
    ConsultationStatus, ConsultationTimeline, Stay, StayStatus, StayType,
)
from doctor.services import stay_engine
from doctor.services.stay_engine import StayError
from doctor.stay_test_support import (
    make_branch, make_consultation, make_doctor, make_patient, make_staff,
)


class StayBase(TestCase):
    def setUp(self):
        self.branch = make_branch("TVM")
        self.doc_user, self.doc = make_doctor(self.branch)
        self.patient = make_patient(self.branch)
        self.cons = make_consultation(self.patient, self.doc_user, self.doc, self.branch)
        self.client = APIClient()
        self.client.force_authenticate(self.doc_user)

    def observe(self, cons=None, **body):
        cons = cons or self.cons
        body.setdefault("reason", "Chest pain, monitor")
        return self.client.post(f"/api/doctor/consultations/{cons.pk}/observe/", body, format="json")

    def admit(self, cons=None, **body):
        cons = cons or self.cons
        body.setdefault("reason", "Needs IV therapy")
        return self.client.post(f"/api/doctor/consultations/{cons.pk}/admit/", body, format="json")


class StartRulesTests(StayBase):
    def test_observe_creates_stay_and_updates_consultation(self):
        r = self.observe(room_bed="Bed 4")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["stay_number"], "OBS-0001")
        self.assertEqual(r.data["stay_type"], "OBSERVATION")
        self.assertEqual(r.data["room_bed"], "Bed 4")
        self.cons.refresh_from_db()
        self.assertEqual(self.cons.status, ConsultationStatus.UNDER_OBSERVATION)
        self.assertTrue(ConsultationTimeline.objects.filter(
            consultation=self.cons, event="OBSERVATION_STARTED").exists())
        self.assertTrue(AuditLog.objects.filter(
            module="Doctor", action="CREATE", description__contains="OBS-0001").exists())

    def test_admit_creates_ip_stay(self):
        r = self.admit()
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["stay_number"], "IP-0001")
        self.cons.refresh_from_db()
        self.assertEqual(self.cons.status, ConsultationStatus.ADMITTED)

    def test_reason_required(self):
        r = self.client.post(f"/api/doctor/consultations/{self.cons.pk}/observe/", {}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertFalse(Stay.objects.exists())

    def test_only_one_active_stay_per_consultation(self):
        self.assertEqual(self.observe().status_code, 201)
        for r in (self.observe(), self.admit()):
            self.assertEqual(r.status_code, 400)
            self.assertIn("already has an active stay", r.data["error"])
        self.assertEqual(Stay.objects.count(), 1)

    def test_db_level_unique_active_key(self):
        self.observe()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Stay.objects.create(
                branch=self.branch, stay_type=StayType.IP, stay_number="IP-9999",
                consultation=self.cons, reason="x",
            )

    def test_completed_and_cancelled_rejected(self):
        for st in (ConsultationStatus.COMPLETED, ConsultationStatus.CANCELLED):
            c = make_consultation(make_patient(self.branch), self.doc_user, self.doc, self.branch, status=st)
            r = self.observe(c)
            self.assertEqual(r.status_code, 400, st)

    def test_home_visit_rejected(self):
        c = make_consultation(make_patient(self.branch), self.doc_user, self.doc, self.branch, bill_type="HOME_VISIT")
        r = self.observe(c)
        self.assertEqual(r.status_code, 400)
        self.assertIn("Home-visit", r.data["error"])

    def test_consultation_without_bill_rejected(self):
        c = make_consultation(make_patient(self.branch), self.doc_user, self.doc, self.branch, with_bill=False)
        self.assertEqual(self.observe(c).status_code, 400)

    def test_other_doctor_denied_and_nothing_created(self):
        other_user, _ = make_doctor(self.branch)
        self.client.force_authenticate(other_user)
        self.assertEqual(self.observe().status_code, 403)
        self.assertFalse(Stay.objects.exists())

    def test_nurse_cannot_start_stay(self):
        nurse, _ = make_staff(self.branch, "Nurse")
        self.client.force_authenticate(nurse)
        self.assertEqual(self.observe().status_code, 403)

    def test_unknown_consultation_404(self):
        r = self.client.post("/api/doctor/consultations/999999/observe/", {"reason": "x"}, format="json")
        self.assertEqual(r.status_code, 404)

    def test_stay_inherits_patient_branch(self):
        r = self.observe()
        self.assertEqual(r.data["branch"], self.branch.pk)


class ConvertTests(StayBase):
    def test_convert_keeps_link_and_moves_consultation_to_admitted(self):
        obs = self.observe(room_bed="Bed 2").data
        r = self.client.post(f"/api/doctor/stays/{obs['stay_id']}/convert-to-ip/", {"reason": "Worsened"}, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["stay_type"], "IP")
        self.assertEqual(r.data["stay_number"], "IP-0001")
        self.assertEqual(r.data["converted_from"], obs["stay_id"])
        self.assertEqual(r.data["room_bed"], "Bed 2")          # carried over
        old = Stay.objects.get(pk=obs["stay_id"])
        self.assertEqual(old.status, StayStatus.CONVERTED)
        self.assertIsNone(old.active_key)
        self.assertIsNotNone(old.ended_at)
        self.cons.refresh_from_db()
        self.assertEqual(self.cons.status, ConsultationStatus.ADMITTED)
        self.assertEqual(Stay.objects.filter(consultation=self.cons, status=StayStatus.ACTIVE).count(), 1)
        self.assertTrue(ConsultationTimeline.objects.filter(consultation=self.cons, event="CONVERTED_TO_IP").exists())

    def test_cannot_convert_twice_or_convert_ip(self):
        obs = self.observe().data
        url = f"/api/doctor/stays/{obs['stay_id']}/convert-to-ip/"
        new = self.client.post(url, {}, format="json").data
        self.assertEqual(self.client.post(url, {}, format="json").status_code, 400)      # already converted
        r = self.client.post(f"/api/doctor/stays/{new['stay_id']}/convert-to-ip/", {}, format="json")
        self.assertEqual(r.status_code, 400)                                              # IP stay

    def test_other_doctor_cannot_convert(self):
        obs = self.observe().data
        other, _ = make_doctor(self.branch)
        self.client.force_authenticate(other)
        r = self.client.post(f"/api/doctor/stays/{obs['stay_id']}/convert-to-ip/", {}, format="json")
        self.assertEqual(r.status_code, 403)


class NumberingTests(StayBase):
    def test_numbers_are_branch_and_type_scoped(self):
        c2 = make_consultation(make_patient(self.branch), self.doc_user, self.doc, self.branch)
        c3 = make_consultation(make_patient(self.branch), self.doc_user, self.doc, self.branch)
        self.assertEqual(self.observe().data["stay_number"], "OBS-0001")
        self.assertEqual(self.observe(c2).data["stay_number"], "OBS-0002")
        self.assertEqual(self.admit(c3).data["stay_number"], "IP-0001")

        b2 = make_branch("KOL")
        d2_user, d2 = make_doctor(b2)
        c_b2 = make_consultation(make_patient(b2), d2_user, d2, b2)
        self.client.force_authenticate(d2_user)
        self.assertEqual(self.observe(c_b2).data["stay_number"], "OBS-0001")   # own sequence


class ListAndAccessTests(StayBase):
    def setUp(self):
        super().setUp()
        self.obs = self.observe().data
        self.c2 = make_consultation(make_patient(self.branch, "Zed"), self.doc_user, self.doc, self.branch)
        self.ip = self.admit(self.c2).data

    def test_filters(self):
        r = self.client.get("/api/doctor/stays/", {"type": "OBSERVATION"})
        self.assertEqual([s["stay_id"] for s in r.data["results"]], [self.obs["stay_id"]])
        r = self.client.get("/api/doctor/stays/", {"status": "ACTIVE"})
        self.assertEqual(r.data["total"], 2)
        r = self.client.get("/api/doctor/stays/", {"consultation": self.c2.pk})
        self.assertEqual(r.data["results"][0]["stay_number"], "IP-0001")
        r = self.client.get("/api/doctor/stays/", {"search": "Zed"})
        self.assertEqual(r.data["total"], 1)

    def test_bad_filters_400(self):
        self.assertEqual(self.client.get("/api/doctor/stays/", {"type": "XX"}).status_code, 400)
        self.assertEqual(self.client.get("/api/doctor/stays/", {"status": "XX"}).status_code, 400)

    def test_doctor_sees_only_own_stays(self):
        other, _ = make_doctor(self.branch)
        self.client.force_authenticate(other)
        self.assertEqual(self.client.get("/api/doctor/stays/").data["total"], 0)
        self.assertEqual(self.client.get(f"/api/doctor/stays/{self.obs['stay_id']}/").status_code, 404)

    def test_detail(self):
        r = self.client.get(f"/api/doctor/stays/{self.obs['stay_id']}/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["stay_number"], "OBS-0001")
        self.assertEqual(r.data["consultation_status"], "UNDER_OBSERVATION")

    def test_branch_admin_scoped_to_own_branch(self):
        b2 = make_branch("KOL")
        admin_b2, _ = make_staff(b2, "Admin")
        self.client.force_authenticate(admin_b2)
        self.assertEqual(self.client.get("/api/doctor/stays/").data["total"], 0)
        admin_b1, _ = make_staff(self.branch, "Admin")
        self.client.force_authenticate(admin_b1)
        self.assertEqual(self.client.get("/api/doctor/stays/").data["total"], 2)

    def test_nurse_and_receptionist_cannot_use_doctor_stay_list(self):
        for role in ("Nurse", "Receptionist"):
            user, _ = make_staff(self.branch, role)
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get("/api/doctor/stays/").status_code, 403, role)


class ConsultationStatusGuardTests(StayBase):
    def patch(self, cons, **body):
        return self.client.patch(f"/api/doctor/consultations/{cons.pk}/", body, format="json")

    def test_op_flow_unchanged_without_a_stay(self):
        r = self.patch(self.cons, status="COMPLETED")
        self.assertEqual(r.status_code, 200, r.data)

    def test_cannot_complete_while_stay_is_active(self):
        self.observe()
        r = self.patch(self.cons, status="COMPLETED")
        self.assertEqual(r.status_code, 400)
        self.cons.refresh_from_db()
        self.assertEqual(self.cons.status, ConsultationStatus.UNDER_OBSERVATION)

    def test_same_status_and_notes_still_saveable_during_stay(self):
        self.observe()
        r = self.patch(self.cons, status="UNDER_OBSERVATION", clinical_notes="stable")
        self.assertEqual(r.status_code, 200, r.data)
        r = self.patch(self.cons, clinical_notes="improving")
        self.assertEqual(r.status_code, 200, r.data)

    def test_cannot_fake_stay_statuses(self):
        for st in ("UNDER_OBSERVATION", "ADMITTED"):
            self.assertEqual(self.patch(self.cons, status=st).status_code, 400, st)


@skipUnless(connection.vendor == "mysql", "needs real row locks — run on the staging MySQL")
class ConcurrencyTests(TransactionTestCase):
    def test_two_simultaneous_observe_calls_create_one_stay(self):
        branch = make_branch("TVM")
        user, doc = make_doctor(branch)
        cons = make_consultation(make_patient(branch), user, doc, branch)
        results = []

        def run():
            try:
                stay_engine.start_observation(cons.pk, user, "race")
                results.append("ok")
            except StayError:
                results.append("rejected")
            finally:
                connection.close()

        threads = [threading.Thread(target=run) for _ in range(2)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sorted(results), ["ok", "rejected"])
        self.assertEqual(Stay.objects.filter(consultation=cons).count(), 1)

    def test_simultaneous_starts_on_two_consultations_get_distinct_numbers(self):
        branch = make_branch("TVM")
        user, doc = make_doctor(branch)
        conss = [make_consultation(make_patient(branch), user, doc, branch) for _ in range(2)]
        numbers = []

        def run(c):
            try:
                numbers.append(stay_engine.start_observation(c.pk, user, "race").stay_number)
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=(c,)) for c in conss]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sorted(numbers), ["OBS-0001", "OBS-0002"])
