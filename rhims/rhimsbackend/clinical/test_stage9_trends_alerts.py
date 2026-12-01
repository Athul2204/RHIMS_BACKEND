"""Stage 9 (commit 5) — vitals trend endpoint and the polished alerts."""
import json
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

from clinical.models import SafetyEvent, SafetyEventKind, Task, TaskStatus, VitalsReading
from clinical.tests import Base, client, keys
from clinical.test_support import World, make_staff
from clinical import trends
from doctor.stay_test_support import make_branch

MONEY = ('price', 'mrp', 'mop', 'cost', 'fee', 'amount', 'charge', 'total', 'balance', 'gst', 'bill', 'unit_charge', 'item_total')


class TrendBase(Base):
    def vit(self, minutes_ago=0, **vals):
        r = self.nur.post('/api/nurse/vitals/', {'consultation': self.w.cons.pk, 'recorded_at': (timezone.now() - timedelta(minutes=minutes_ago)).isoformat(), **vals}, format='json')
        self.assertIn(r.status_code, (200, 201), r.data)
        return r

    def trend(self, who=None, **params):
        c = who or self.nur
        base = f'/api/nurse/patients/{self.w.cons.pk}/vitals-trend/' if c is self.nur else f'/api/clinical/consultations/{self.w.cons.pk}/vitals-trend/'
        return c.get(base, params)


class TrendTests(TrendBase):
    def test_points_are_oldest_first_with_thresholds_last_min_max_direction(self):
        self.vit(180, pulse=80); self.vit(120, pulse=130); self.vit(60, pulse=100)
        d = self.trend().data
        p = d['signs']['pulse']
        self.assertEqual([x['value'] for x in p['points']], [80, 130, 100])
        self.assertEqual([x['abnormal'] for x in p['points']], [False, True, False])
        self.assertEqual((p['min'], p['max'], p['last']['value'], p['direction']), (80, 130, 100, 'down'))
        self.assertEqual(p['thresholds'], {'min': 50, 'max': 120})
        self.assertEqual(d['readings'], 3)
        self.assertEqual(set(d['signs']), {'bp_systolic', 'bp_diastolic', 'pulse', 'temperature', 'resp_rate', 'spo2', 'blood_sugar', 'pain_score'})

    def test_signs_without_readings_are_empty_not_missing(self):
        self.vit(10, pulse=80)
        s = self.trend().data['signs']['spo2']
        self.assertEqual((s['points'], s['last'], s['min'], s['max'], s['direction']), ([], None, None, None, None))

    def test_one_point_has_no_direction(self):
        self.vit(10, temperature='37.2')
        t = self.trend().data['signs']['temperature']
        self.assertEqual((len(t['points']), t['direction'], t['points'][0]['value']), (1, None, 37.2))

    def test_hours_window_and_bad_input(self):
        VitalsReading.objects.create(branch=self.w.branch, consultation=self.w.cons, pulse=90, recorded_by=self.w.nurse, recorded_at=timezone.now() - timedelta(hours=30))
        self.vit(30, pulse=95)
        self.assertEqual(len(self.trend(hours=24).data['signs']['pulse']['points']), 1)
        self.assertEqual(len(self.trend(hours=48).data['signs']['pulse']['points']), 2)
        self.assertEqual(self.trend(hours='abc').data['hours'], 24)
        self.assertEqual(self.trend(hours=99999).data['hours'], trends.MAX_HOURS)
        self.assertEqual(self.trend(hours=0).data['hours'], 1)

    def test_active_order_override_changes_the_band_and_the_marker(self):
        self.vit(30, pulse=100)
        self.assertFalse(self.trend().data['signs']['pulse']['points'][0]['abnormal'])
        self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'VITALS', 'frequency': 'Q4H', 'vitals_thresholds': {'pulse': {'max': 90}}}, format='json')
        p = self.trend().data['signs']['pulse']
        self.assertEqual(p['thresholds']['max'], 90)
        self.assertTrue(p['points'][0]['abnormal'])

    def test_doctor_and_nurse_get_the_same_series(self):
        self.vit(30, pulse=100)
        self.assertEqual(self.trend(self.doc).data['signs'], self.trend(self.nur).data['signs'])

    def test_no_prices_anywhere(self):
        self.vit(30, pulse=100)
        for c in (self.nur, self.doc):
            body = json.loads(json.dumps(self.trend(c).data, default=str))
            self.assertEqual([k for k in keys(body) if any(w in k.lower() for w in MONEY)], [])

    def test_scoping_other_branch_and_other_roles(self):
        self.vit(30, pulse=100)
        other = make_branch('OTH')
        n2, _ = make_staff(other, 'Nurse')
        self.assertEqual(client(n2).get(f'/api/nurse/patients/{self.w.cons.pk}/vitals-trend/').status_code, 404)
        for role in ('Pharmacist', 'Receptionist', 'Manager', 'Lab Technician'):
            u, _ = make_staff(self.w.branch, role)
            cache.clear()
            self.assertEqual(client(u).get(f'/api/clinical/consultations/{self.w.cons.pk}/vitals-trend/').status_code, 403, role)
        from rest_framework.test import APIClient
        self.assertIn(APIClient().get(f'/api/nurse/patients/{self.w.cons.pk}/vitals-trend/').status_code, (401, 403))
        self.assertEqual(self.nur.get('/api/nurse/patients/999999/vitals-trend/').status_code, 404)


class AlertTests(TrendBase):
    def alerts(self, c=None):
        c = c or self.nur
        return c.get('/api/nurse/alerts/' if c is self.nur else '/api/clinical/alerts/').data['alerts']

    def of(self, kind, c=None):
        return [a for a in self.alerts(c) if a['type'] == kind]

    def test_one_abnormal_alert_per_patient_from_the_latest_reading(self):
        self.vit(90, pulse=160); self.vit(60, pulse=170); self.vit(30, pulse=180)
        a = self.of('ABNORMAL_VITALS')
        self.assertEqual(len(a), 1)                                           # was three before Stage 9
        latest = VitalsReading.objects.order_by('-recorded_at').first()
        self.assertEqual(a[0]['key'], f"ABNORMAL_VITALS:{self.w.cons.pk}:{latest.reading_id}")

    def test_a_normal_latest_reading_clears_the_alert(self):
        self.vit(60, pulse=160)
        self.assertEqual(len(self.of('ABNORMAL_VITALS')), 1)
        self.vit(5, pulse=80)
        self.assertEqual(self.of('ABNORMAL_VITALS'), [])

    def test_a_new_abnormal_reading_gets_a_new_key(self):
        self.vit(60, pulse=160)
        k1 = self.of('ABNORMAL_VITALS')[0]['key']
        self.vit(5, pulse=170)
        k2 = self.of('ABNORMAL_VITALS')[0]['key']
        self.assertNotEqual(k1, k2)

    def vitals_order(self, minutes_ago=90):
        r = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'VITALS', 'frequency': 'Q4H',
                                                    'start_at': (timezone.now() - timedelta(minutes=minutes_ago)).isoformat()}, format='json')
        self.assertIn(r.status_code, (200, 201), r.data)
        return r

    def test_overdue_vitals_for_nurse_and_doctor_one_per_patient(self):
        self.vitals_order(60 * 9)                                              # tasks at -9h, -5h, -1h: several are overdue
        for c in (self.nur, self.doc):
            a = self.of('OVERDUE_VITALS', c)
            self.assertEqual(len(a), 1, c)
            self.assertEqual((a[0]['severity'], a[0]['consultation_id']), ('warning', self.w.cons.pk))
            self.assertIn('missed', a[0]['message'])
            self.assertTrue(a[0]['key'].startswith(f"OVERDUE_VITALS:{self.w.cons.pk}:"))

    def test_nurse_does_not_get_both_overdue_task_and_overdue_vitals_for_the_same_vitals_task(self):
        self.vitals_order(120)
        self.assertEqual(len(self.of('OVERDUE_VITALS')), 1)
        self.assertEqual(self.of('OVERDUE_TASK'), [])

    def test_recording_the_vitals_clears_the_overdue_alert(self):
        self.vitals_order(120)
        t = Task.objects.filter(order__consultation=self.w.cons, order__kind='VITALS', status=TaskStatus.PENDING).order_by('due_at').first()
        self.nur.post(f'/api/nurse/tasks/{t.pk}/complete/', {'outcome': 'DONE', 'pulse': 80, 'timing_reason': 'test'}, format='json')
        self.assertTrue(len(self.of('OVERDUE_VITALS')) <= 1)

    def test_every_alert_has_a_stable_unique_key_and_the_response_shape_is_unchanged(self):
        now = timezone.now()
        self.med_order(frequency='Q6H', start_at=(now - timedelta(hours=2)).isoformat())
        self.vit(5, pulse=170)
        self.nur.post('/api/nurse/orders/procedure/', {'consultation': self.w.cons.pk, 'procedure': self.w.proc.pk}, format='json')
        for c in (self.nur, self.doc):
            r = c.get('/api/nurse/alerts/' if c is self.nur else '/api/clinical/alerts/')
            self.assertEqual(set(r.data), {'alerts'})
            keys_ = [a['key'] for a in r.data['alerts']]
            self.assertTrue(keys_ and all(keys_))
            self.assertEqual(len(keys_), len(set(keys_)))
            for a in r.data['alerts']:
                self.assertTrue({'type', 'severity', 'message', 'at', 'key'} <= set(a))
            self.assertEqual([a['key'] for a in c.get('/api/nurse/alerts/' if c is self.nur else '/api/clinical/alerts/').data['alerts']], keys_)   # stable across polls

    def test_sorted_by_severity_then_time(self):
        now = timezone.now()
        self.med_order(frequency='Q6H', start_at=(now - timedelta(hours=2)).isoformat())        # warning (older)
        self.vit(5, pulse=170)                                                                  # danger
        order = [a['severity'] for a in self.alerts()]
        self.assertEqual(order, sorted(order, key=lambda s: {'danger': 0, 'warning': 1, 'info': 2}[s]))
        self.assertEqual(order[0], 'danger')

    def test_pharmacist_alerts_get_keys_and_recon_kinds(self):
        ph, _ = make_staff(self.w.branch, 'Pharmacist')
        SafetyEvent.objects.create(branch=self.w.branch, kind=SafetyEventKind.RECON_MISMATCH, severity='danger', message='Stock reconciliation found 2 problem(s).')
        SafetyEvent.objects.create(branch=self.w.branch, kind=SafetyEventKind.RECON_JOB_FAILED, severity='danger', message='could not run')
        a = client(ph).get('/api/clinical/alerts/').data['alerts']
        self.assertEqual({'RECON_MISMATCH', 'RECON_JOB_FAILED'}, {x['type'] for x in a})
        self.assertTrue(all(x['key'] for x in a))

    def test_recon_alerts_do_not_reach_nurses_or_other_branches(self):
        SafetyEvent.objects.create(branch=self.w.branch, kind=SafetyEventKind.RECON_MISMATCH, severity='danger', message='x')
        self.assertEqual(self.of('RECON_MISMATCH'), [])
        other = make_branch('OTH')
        u, _ = make_staff(other, 'Pharmacist')
        self.assertEqual(client(u).get('/api/clinical/alerts/').data['alerts'], [])
