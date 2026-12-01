"""Stage 1 tests — nurse patients list (read-only)."""
import json

from django.test import TestCase
from rest_framework.test import APIClient

from doctor.models import ConsultationStatus
from doctor.services import stay_engine
from doctor.stay_test_support import (
    make_branch, make_consultation, make_doctor, make_patient, make_staff,
)

MONEY_WORDS = ("price", "mrp", "mop", "cost", "fee", "amount", "charge", "total", "balance", "gst", "bill")


class NursePatientsTests(TestCase):
    def setUp(self):
        self.branch = make_branch("TVM")
        self.doc_user, self.doc = make_doctor(self.branch)
        self.nurse, _ = make_staff(self.branch, "Nurse")
        self.client = APIClient()
        self.client.force_authenticate(self.nurse)

        self.p_obs = make_patient(self.branch, "Obs")
        self.c_obs = make_consultation(self.p_obs, self.doc_user, self.doc, self.branch)
        stay_engine.start_observation(self.c_obs.pk, self.doc_user, "monitor", "Bed 1")

        self.p_ip = make_patient(self.branch, "Ipp")
        self.c_ip = make_consultation(self.p_ip, self.doc_user, self.doc, self.branch)
        stay_engine.admit(self.c_ip.pk, self.doc_user, "iv fluids")

        self.p_op = make_patient(self.branch, "Opp")
        self.c_op = make_consultation(self.p_op, self.doc_user, self.doc, self.branch)

    def get(self, **params):
        return self.client.get("/api/nurse/patients/", params)

    def test_lists_active_stays_and_todays_op(self):
        r = self.get()
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual({s["stay_number"] for s in r.data["stays"]}, {"OBS-0001", "IP-0001"})
        self.assertEqual([o["consultation_id"] for o in r.data["op_patients"]], [self.c_op.pk])
        self.assertEqual(r.data["counts"], {"observation": 1, "in_patient": 1, "op_in_clinic": 1})

    def test_other_branch_data_not_visible(self):
        b2 = make_branch("KOL")
        n2, _ = make_staff(b2, "Nurse")
        self.client.force_authenticate(n2)
        r = self.get()
        self.assertEqual(r.data["stays"], [])
        self.assertEqual(r.data["op_patients"], [])

    def test_excludes_home_visits_completed_and_old_days(self):
        from datetime import timedelta
        from django.utils import timezone
        make_consultation(make_patient(self.branch), self.doc_user, self.doc, self.branch, bill_type="HOME_VISIT")
        make_consultation(make_patient(self.branch), self.doc_user, self.doc, self.branch,
                          status=ConsultationStatus.COMPLETED)
        make_consultation(make_patient(self.branch), self.doc_user, self.doc, self.branch,
                          on_date=timezone.localdate() - timedelta(days=1))
        self.assertEqual(self.get().data["counts"]["op_in_clinic"], 1)

    def test_search(self):
        r = self.get(search="Ipp")
        self.assertEqual([s["stay_number"] for s in r.data["stays"]], ["IP-0001"])
        self.assertEqual(r.data["op_patients"], [])

    def test_no_money_fields_in_response(self):
        r = self.get()
        def keys(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    yield k
                    yield from keys(v)
            elif isinstance(o, list):
                for i in o:
                    yield from keys(i)
        bad = [k for k in keys(json.loads(json.dumps(r.data))) if any(w in k.lower() for w in MONEY_WORDS)]
        self.assertEqual(bad, [])

    def test_only_nurses_allowed(self):
        for user in (self.doc_user, make_staff(self.branch, "Receptionist")[0],
                     make_staff(self.branch, "Pharmacist")[0], make_staff(self.branch, "Admin")[0]):
            self.client.force_authenticate(user)
            self.assertEqual(self.get().status_code, 403)
        self.client.force_authenticate(None)
        self.assertEqual(self.get().status_code, 401)

    def test_read_only(self):
        self.assertEqual(self.client.post("/api/nurse/patients/", {}).status_code, 405)
