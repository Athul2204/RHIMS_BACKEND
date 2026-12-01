"""
Stage 9 (commit 7) — N+1 audit. For every list endpoint the number of SQL queries must be the SAME with N rows and with N+9 rows.
`grow(n)` adds n more rows of whatever the endpoint lists. A failure prints the query that was repeated.
"""
from collections import Counter
from datetime import timedelta
import re

from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from clinical.models import (
    BackdateApproval, ControlledDrugRegister, NursingChargeLog, SafetyEvent, SafetyEventKind, ShortageKind, StockShortageFlag, Task, TaskCompletion, VitalsReading,
)
from clinical.tests import client
from doctor.services import stay_engine
from doctor.stay_test_support import make_consultation, make_patient
from pharmacist import demo_seed
from pharmacist.models import CreditAccount, RefundRequest, ReconciliationRun, WaiverRequest
from reception.models import ChangeDue

EXTRA = 9


def _shape(sql):
    return re.sub(r"\b\d+\b", "N", re.sub(r"'[^']*'", "'S'", sql))[:220]


class QueryBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.s = demo_seed.seed()
        cls.branch = cls.s['branch']
        cls.cons = cls.s['consultation']

    def user(self, role):
        return User.objects.get(username=self.s['users'][role])

    def measure(self, role, url, params=None):
        cache.clear()
        c = client(self.user(role))
        with CaptureQueriesContext(connection) as ctx:
            r = c.get(url, params or {})
        self.assertEqual(r.status_code, 200, (url, getattr(r, 'data', None)))
        return len(ctx), [q['sql'] for q in ctx.captured_queries], r

    def assert_constant(self, role, url, grow, params=None):
        grow(1)                                          # 1 row, then 1 + EXTRA rows: the count must not change
        before, _, r0 = self.measure(role, url, params)
        grow(EXTRA)
        after, sqls, r1 = self.measure(role, url, params)
        if before != after:
            top = Counter(_shape(q) for q in sqls).most_common(3)
            self.fail(f"{url}: {before} queries with N rows but {after} with N+{EXTRA}. Repeated: " + ' | '.join(f"{n}x {q}" for q, n in top))

    # ── builders ──
    def more_stays(self, n):
        for i in range(n):
            p = make_patient(self.branch, f'Extra{i}')
            doc_user = self.user('Doctor')
            from administration.models import StaffProfile  # noqa: F401
            c = make_consultation(p, doc_user, self.s['consultation'].doctor, self.branch)
            stay_engine.admit(c.pk, doc_user, 'bulk', f'Bed {i + 2}')

    def more_orders(self, n):
        for i in range(n):
            r = client(self.user('Doctor')).post('/api/clinical/orders/', {'consultation': self.cons.pk, 'kind': 'MEDICINE', 'medicine': self.s['medicine'].pk,
                                                                          'dose_quantity': '1', 'frequency': 'Q6H'}, format='json')
            assert r.status_code in (200, 201), r.data

    def more_abnormal_vitals(self, n):
        self.more_stays(n)
        from doctor.models import Consultation
        for c in Consultation.objects.filter(patient__branch=self.branch):
            VitalsReading.objects.create(branch=self.branch, consultation=c, pulse=170, abnormal=True, abnormal_fields=['pulse'], recorded_by=self.user('Nurse'))


class ClinicalListQueries(QueryBase):
    def test_nurse_patients(self):
        self.assert_constant('Nurse', '/api/nurse/patients/', self.more_stays)

    def test_nurse_tasks(self):
        self.assert_constant('Nurse', '/api/nurse/tasks/', self.more_orders, {'state': 'all'})

    def test_chart(self):
        self.assert_constant('Nurse', f'/api/nurse/patients/{self.cons.pk}/chart/', self.more_orders)
        self.assert_constant('Doctor', f'/api/clinical/consultations/{self.cons.pk}/chart/', self.more_orders)

    def test_vitals_trend(self):
        def grow(n):
            for i in range(n):
                VitalsReading.objects.create(branch=self.branch, consultation=self.cons, pulse=80 + i, recorded_by=self.user('Nurse'))
        self.assert_constant('Nurse', f'/api/nurse/patients/{self.cons.pk}/vitals-trend/', grow)

    def test_alerts_nurse_and_doctor(self):
        self.assert_constant('Nurse', '/api/nurse/alerts/', self.more_abnormal_vitals)
        self.assert_constant('Doctor', '/api/clinical/alerts/', lambda n: self.more_abnormal_vitals(1))

    def test_alerts_pharmacist_events(self):
        def grow(n):
            for i in range(n):
                SafetyEvent.objects.create(branch=self.branch, kind=SafetyEventKind.CONTROLLED_GIVEN, message=f'e{i}', severity='warning')
        self.assert_constant('Pharmacist', '/api/clinical/alerts/', grow)

    def test_controlled_register(self):
        comps = list(TaskCompletion.objects.filter(task__order__branch=self.branch))
        self.assertGreaterEqual(len(comps), 4)
        mk = lambda tc: ControlledDrugRegister.objects.create(branch=self.branch, patient=self.s['patient'], consultation=self.cons, stay=self.s['stay'], medicine=self.s['medicine'],
                                                              medicine_name='M', given_by=self.user('Nurse'), witness=self.user('Doctor'), dose_quantity=1, given_at=timezone.now(), completion=tc)
        pool = iter(comps)                                   # one register row per completion: grow with as many as the seed has
        grow = lambda n: [mk(tc) for tc in [next(pool, None) for _ in range(n)] if tc is not None]
        self.assert_constant('Pharmacist', '/api/clinical/controlled-register/', grow)

    def test_shortages(self):
        def grow(n):
            from pharmacist.models import Medicine
            for i in range(n):
                m = Medicine.objects.create(branch=self.branch, name=f'Short {i}-{StockShortageFlag.objects.count()}', medicine_type='TABLET', strength='1mg')
                StockShortageFlag.objects.create(branch=self.branch, kind=ShortageKind.MEDICINE, medicine=m, item_name=m.name, first_raised_by=self.user('Nurse'))
        self.assert_constant('Pharmacist', '/api/clinical/shortages/', grow)

    def test_backdate_requests(self):
        def grow(n):
            for t in list(Task.objects.filter(order__branch=self.branch))[:n]:
                BackdateApproval.objects.create(task=t, requested_by=self.user('Nurse'), requested_done_at=timezone.now() - timedelta(hours=20), reason='r', status='PENDING')
        self.assert_constant('Manager', '/api/clinical/backdate-requests/', grow)

    def test_stay_service_charges(self):
        sid = self.s['stay'].pk

        def grow(n):
            for i in range(n):
                NursingChargeLog.objects.create(branch=self.branch, stay=self.s['stay'], consultation=self.cons, recorded_by=self.user('Nurse'), amount=10, gst_percentage=0, gst_amount=0,
                                                line_total=10, kind='SERVICE', description=f'svc{i}', quantity=1, unit_price=10, charge_date=timezone.localdate() - timedelta(days=i))
        self.assert_constant('Nurse', f'/api/nurse/stays/{sid}/service-charges/', grow)


class PharmacyListQueries(QueryBase):
    def test_stay_bill_stays_constant_queries(self):
        """
        Merged build: the list now uses sb.account_summaries_bulk() (a fixed number of queries; equality with account_summary() is pinned in
        test_stage9_bulk_equivalence.py). So the query count must not depend on the number of stays.
        """
        before, _, _ = self.measure('Pharmacist', '/api/pharmacist/stay-bills/stays/')
        self.more_stays(EXTRA)
        after, _, r = self.measure('Pharmacist', '/api/pharmacist/stay-bills/stays/')
        self.assertEqual(r.data['count'], 1 + EXTRA)
        self.assertLessEqual((after - before) / EXTRA, 1, f"{before} -> {after}")

    def test_stay_account(self):
        self.assert_constant('Pharmacist', f'/api/pharmacist/stay-bills/stays/{self.cons.pk}/', lambda n: None)

    def test_refund_requests(self):
        def grow(n):
            for i in range(n):
                RefundRequest.objects.create(branch=self.branch, bill=self.s['partial_bill'], scope='BILL', reason='r', amount=5, method='CASH', requested_by=self.user('Pharmacist'))
        self.assert_constant('Manager', '/api/pharmacist/refund-requests/', grow)

    def test_credit_accounts(self):
        def grow(n):
            for i in range(n):
                CreditAccount.objects.create(branch=self.branch, patient=self.s['patient'], approved_amount=100, balance=100, approved_by=self.user('Manager'))
        self.assert_constant('Manager', '/api/pharmacist/credit/accounts/', grow)

    def test_waivers(self):
        def grow(n):
            for i in range(n):
                WaiverRequest.objects.create(branch=self.branch, consultation=self.cons, stay=self.s['stay'], patient=self.s['patient'], amount=5, category='GOODWILL', reason='r',
                                             requested_by=self.user('Pharmacist'), requested_role='pharmacist')
        self.assert_constant('Manager', '/api/pharmacist/waivers/', grow)

    def test_discharge_board(self):
        self.assert_constant('Pharmacist', '/api/pharmacist/discharge/pending/', self.more_stays)

    def test_change_due_pending(self):
        def grow(n):
            for i in range(n):
                ChangeDue.objects.create(branch=self.branch, patient=self.s['patient'], amount_received=500, bill_amount=300, change_due=200, collected_by=self.user('Receptionist'))
        self.assert_constant('Receptionist', '/api/reception/change-due/pending/', grow)

    def test_reconciliation_endpoints(self):
        from pharmacist import reconciliation as rec

        def grow(n):
            for _ in range(n):
                rec.run_kind(self.branch, 'DATA')
        self.assert_constant('Pharmacist', '/api/pharmacist/reconciliation/', grow)
        self.assert_constant('Pharmacist', '/api/pharmacist/reconciliation/history/', grow)

    def test_exception_report(self):
        def grow(n):
            for i in range(n):
                SafetyEvent.objects.create(branch=self.branch, consultation=self.cons, kind=SafetyEventKind.ALLERGY_OVERRIDE, message=f'o{i}', actor=self.user('Doctor'))
                WaiverRequest.objects.create(branch=self.branch, consultation=self.cons, stay=self.s['stay'], patient=self.s['patient'], amount=5, category='GOODWILL', reason='r',
                                             requested_by=self.user('Pharmacist'), requested_role='pharmacist', status='APPROVED', decided_by=self.user('Manager'), decided_at=timezone.now())
        self.assert_constant('Manager', '/api/clinical/exception-report/', grow)
