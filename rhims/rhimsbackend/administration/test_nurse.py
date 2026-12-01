"""Stage 1 tests — Nurse role, staff code, credentials, lab_operator setting."""
from datetime import date

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase
from rest_framework.test import APIClient

from administration.models import AuditLog, HospitalSettings, StaffProfile
from authentication.permissions import NURSE_PERMISSIONS, _get_role
from doctor.stay_test_support import make_branch, make_staff


def staff_payload(branch, username, **over):
    data = {
        "user": {"username": username, "password": "Str0ng#Pass123", "email": f"{username}@example.com",
                 "first_name": "Asha", "last_name": "N"},
        "branch": branch.pk, "role": "Nurse", "phone": "+919812345678",
        "date_of_birth": "1990-01-01", "qualification": "GNM",
        "nursing_registration_number": "KNMC-1001",
        "nursing_council": "Kerala Nurses and Midwives Council",
    }
    data.update(over)
    return data


class NurseAccountTests(TestCase):
    def setUp(self):
        cache.clear()
        self.branch = make_branch("TVM")
        self.admin, _ = make_staff(self.branch, "Admin")
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def create(self, **over):
        return self.client.post("/api/administration/staff/", staff_payload(self.branch, **over), format="json")

    def test_admin_creates_nurse_with_branch_prefixed_code(self):
        r = self.create(username="nurse.asha")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["data"]["staff_code"], "TVM-NUR-001")
        r2 = self.create(username="nurse.bina", phone="+919812345679")
        self.assertEqual(r2.data["data"]["staff_code"], "TVM-NUR-002")

    def test_numbering_is_per_branch(self):
        make_staff(self.branch, "Nurse")
        b2 = make_branch("KOL")
        _, n2 = make_staff(b2, "Nurse")
        self.assertEqual(n2.staff_code, "KOL-NUR-001")

    def test_registration_number_and_council_are_mandatory(self):
        for missing in ("nursing_registration_number", "nursing_council"):
            r = self.create(username=f"n_{missing}", **{missing: ""})
            self.assertEqual(r.status_code, 400, missing)
            self.assertIn(missing, r.data)   # same 400 shape as the existing age/qualification checks
        self.assertFalse(StaffProfile.objects.filter(role="Nurse").exists())

    def test_cannot_remove_credentials_on_update(self):
        sid = self.create(username="nurse.asha").data["id"]
        r = self.client.patch(f"/api/administration/staff/{sid}/", {"nursing_council": ""}, format="json")
        self.assertEqual(r.status_code, 400)
        r = self.client.patch(f"/api/administration/staff/{sid}/", {"nursing_council": "KNMC"}, format="json")
        self.assertEqual(r.status_code, 200, r.data)

    def test_other_roles_do_not_need_nurse_credentials(self):
        user, staff = make_staff(self.branch, "Receptionist")
        self.assertIsNone(staff.nursing_registration_number)

    def test_minimum_age_21(self):
        young = date.today().replace(year=date.today().year - 19).isoformat()
        r = self.create(username="young.nurse", date_of_birth=young)
        self.assertEqual(r.status_code, 400)

    def test_role_resolves_to_nurse(self):
        user, _ = make_staff(self.branch, "Nurse")
        self.assertEqual(_get_role(user), "nurse")

    def test_deactivation_disables_login_but_keeps_record(self):
        user, staff = make_staff(self.branch, "Nurse")
        r = self.client.post(f"/api/administration/staff/{staff.pk}/deactivate/")
        self.assertEqual(r.status_code, 200)
        user.refresh_from_db()
        staff.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertFalse(staff.is_active)
        self.assertTrue(StaffProfile.objects.filter(pk=staff.pk).exists())
        r = self.client.post("/api/auth/login/", {"username": user.username, "password": "Pass#12345"}, format="json")
        self.assertEqual(r.status_code, 401)

    def test_one_login_per_person(self):
        user, _ = make_staff(self.branch, "Nurse")
        with self.assertRaises((IntegrityError, ValidationError)), transaction.atomic():
            StaffProfile.objects.create(
                user=user, role="Nurse", branch=self.branch, date_of_birth=date(1990, 1, 1),
                nursing_registration_number="X", nursing_council="Y",
            )

    def test_login_returns_nurse_role(self):
        user, staff = make_staff(self.branch, "Nurse")
        r = self.client.post("/api/auth/login/", {"username": user.username, "password": "Pass#12345"}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["user"]["role"], "nurse")
        self.assertEqual(r.data["user"]["staff_code"], staff.staff_code)

    def test_nurse_is_denied_other_modules(self):
        nurse, _ = make_staff(self.branch, "Nurse")
        c = APIClient()
        c.force_authenticate(nurse)
        for url in ("/api/doctor/consultations/", "/api/doctor/stays/", "/api/administration/staff/",
                    "/api/pharmacist/bills/", "/api/reception/consultation-bills/", "/api/manager/dashboard/"):
            self.assertIn(c.get(url).status_code, (403, 404), url)
        self.assertEqual(c.get("/api/doctor/consultations/").status_code, 403)
        self.assertEqual(c.get("/api/administration/staff/").status_code, 403)

    def test_permission_summary_is_defined_once(self):
        self.assertIn("see prices (MOP or MRP)", NURSE_PERMISSIONS["cannot"])
        self.assertIn("create medicine orders", NURSE_PERMISSIONS["cannot"])

    def test_dashboard_counts_nurses(self):
        make_staff(self.branch, "Nurse")
        r = self.client.get("/api/administration/dashboard/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["by_role"]["nurses"], 1)


class LabOperatorSettingTests(TestCase):
    def setUp(self):
        cache.clear()
        self.branch = make_branch("TVM")
        self.admin, _ = make_staff(self.branch, "Admin")
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def test_defaults_to_hospital(self):
        self.assertEqual(HospitalSettings.get(self.branch).lab_operator, "HOSPITAL")
        r = self.client.get("/api/administration/settings/")
        self.assertEqual(r.data["lab_operator"], "HOSPITAL")

    def test_admin_can_change_and_it_is_audited(self):
        r = self.client.patch("/api/administration/settings/", {"lab_operator": "THIRD_PARTY"}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(HospitalSettings.get(self.branch).lab_operator, "THIRD_PARTY")
        self.assertTrue(AuditLog.objects.filter(module="Administration", action="UPDATE",
                                                description__contains="Hospital settings").exists())

    def test_invalid_value_rejected(self):
        r = self.client.patch("/api/administration/settings/", {"lab_operator": "SOMEONE"}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_only_admin_can_change(self):
        for role in ("Doctor", "Nurse", "Pharmacist", "Receptionist"):
            user, _ = make_staff(self.branch, role)
            c = APIClient()
            c.force_authenticate(user)
            r = c.patch("/api/administration/settings/", {"lab_operator": "THIRD_PARTY"}, format="json")
            self.assertEqual(r.status_code, 403, role)
        self.assertEqual(HospitalSettings.get(self.branch).lab_operator, "HOSPITAL")

    def test_setting_is_per_branch(self):
        self.client.patch("/api/administration/settings/", {"lab_operator": "THIRD_PARTY"}, format="json")
        b2 = make_branch("KOL")
        self.assertEqual(HospitalSettings.get(b2).lab_operator, "HOSPITAL")
