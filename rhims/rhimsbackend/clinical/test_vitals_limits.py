"""Admin-editable default alert limits for vitals (branch default), validated."""
from administration.models import AuditLog, HospitalSettings
from clinical import vitals
from clinical.tests import Base, client


class VitalsLimitTests(Base):
    def setUp(self):
        super().setUp()
        from doctor.stay_test_support import make_staff
        self.admin, _ = make_staff(self.w.branch, 'Admin')
        self.adm = client(self.admin)

    def patch(self, value):
        return self.adm.patch('/api/administration/settings/', {'vitals_alert_defaults': value}, format='json')

    def test_admin_sets_branch_limits_and_they_take_effect_and_are_audited(self):
        r = self.patch({'spo2': {'min': 96}, 'pulse': {'min': 55, 'max': 110}})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(HospitalSettings.get(self.w.branch).vitals_alert_defaults, {'spo2': {'min': 96}, 'pulse': {'min': 55, 'max': 110}})
        t = vitals.resolve_thresholds(self.w.cons)
        self.assertEqual((t['spo2']['min'], t['pulse']['max'], t['temperature']['max']), (96, 110, 38.0))     # others keep the built-in
        r = self.nur.post('/api/nurse/vitals/', {'consultation': self.w.cons.pk, 'spo2': 94}, format='json')
        self.assertTrue(r.data['abnormal'])
        self.assertTrue(AuditLog.objects.filter(module='Administration', description__contains='Hospital settings').exists())

    def test_blank_clears_back_to_built_in(self):
        self.patch({'spo2': {'min': 96}})
        self.assertEqual(self.patch({}).status_code, 200)
        self.assertIsNone(HospitalSettings.get(self.w.branch).vitals_alert_defaults)
        self.assertEqual(vitals.resolve_thresholds(self.w.cons)['spo2']['min'], 92)

    def test_invalid_limits_are_rejected(self):
        for bad in ({'heart': {'min': 1}}, {'pulse': {'min': 130, 'max': 100}}, {'pulse': {'min': -5}}, {'pulse': {'max': 'abc'}},
                    {'pulse': 5}, 'text', [1, 2]):
            r = self.patch(bad)
            self.assertEqual(r.status_code, 400, bad)
        self.assertIsNone(HospitalSettings.get(self.w.branch).vitals_alert_defaults)

    def test_only_admin_can_change_them(self):
        for who in (self.w.doc_user, self.w.nurse, self.w.pharm):
            r = client(who).patch('/api/administration/settings/', {'vitals_alert_defaults': {'spo2': {'min': 99}}}, format='json')
            self.assertEqual(r.status_code, 403)

    def test_a_doctors_per_patient_limits_are_validated_the_same_way(self):
        r = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'VITALS', 'frequency': 'Q4H',
                                                    'vitals_thresholds': {'pulse': {'min': 130, 'max': 90}}}, format='json')
        self.assertEqual(r.status_code, 400)
        r = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'VITALS', 'frequency': 'Q4H',
                                                    'vitals_thresholds': {'pulse': {'max': 90}}}, format='json')
        self.assertEqual(r.status_code, 201, r.data)

    def test_clean_thresholds_helper(self):
        self.assertIsNone(vitals.clean_thresholds(None))
        self.assertIsNone(vitals.clean_thresholds({'pulse': {}}))
        self.assertEqual(vitals.clean_thresholds({'temperature': {'max': '38.5'}}), {'temperature': {'max': 38.5}})
        self.assertEqual(vitals.clean_thresholds({'pulse': {'min': '50', 'max': 120.0}}), {'pulse': {'min': 50, 'max': 120}})
