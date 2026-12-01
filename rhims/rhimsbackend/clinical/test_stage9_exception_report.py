"""Stage 9 (commit 6) — the manager's daily exception report (H10). Seeded through the real services; each category then gets one real record."""
import csv
import io
from datetime import timedelta

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from administration.models import AuditLog
from clinical.models import (
    BackdateApproval, ControlledDrugRegister, Order, SafetyEvent, SafetyEventKind, Task, TaskCompletion,
)
from clinical.tests import client
from clinical import exception_report as er
from doctor.stay_test_support import make_branch, make_staff
from pharmacist import demo_seed
from pharmacist.models import (
    Cancellation, CreditRequest, Payment, PharmacyBillAdministeredItem, RefundRequest, SupplyUsageLog, WaiverRequest,
)

URL = '/api/clinical/exception-report/'


class ReportBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.s = demo_seed.seed()
        cls.branch = cls.s['branch']

    def setUp(self):
        cache.clear()

    def user(self, role):
        return User.objects.get(username=self.s['users'][role])

    def name(self, role):
        return er._u(self.user(role))                                                   # the report shows display names, not usernames

    def get(self, role='Manager', **params):
        cache.clear()
        return client(self.user(role)).get(URL, params)

    def rows(self, cat, **params):
        return self.get(**params).data['categories'][cat]['rows']


class StructureTests(ReportBase):
    def test_every_category_is_present_with_counts_and_the_total(self):
        d = self.get().data
        self.assertEqual(set(d['categories']), {k for k, _ in er.CATEGORIES})
        self.assertEqual(set(d['counts']), set(d['categories']))
        self.assertEqual(d['total'], sum(d['counts'].values()))
        self.assertEqual(d['date'], timezone.localdate().isoformat())                    # default: today
        for k, c in d['categories'].items():
            self.assertEqual((c['count'], c['truncated']), (len(c['rows']), False), k)

    def test_a_quiet_day_is_all_zeros(self):
        d = self.get(date=(timezone.localdate() + timedelta(days=30)).isoformat()).data
        self.assertEqual((d['total'], set(d['counts'].values())), (0, {0}))

    def test_bad_date_is_400_and_date_filters(self):
        self.assertEqual(self.get(date='17-11-2026').status_code, 400)
        yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()
        self.assertEqual(self.get(date=yesterday).data['counts']['refunds'], 0)
        self.assertEqual(self.get().data['counts']['refunds'], 1)                          # the seed's refund, today


class CategoryTests(ReportBase):
    def test_refunds_the_seeded_cancellation_is_listed_once_with_actor_and_reason(self):
        rows = self.rows('refunds')
        self.assertEqual(len(rows), 1, rows)                                               # the refund payment of this cancellation is not a second row
        r = rows[0]
        self.assertEqual(r['reason'], 'Demo: patient changed mind')
        self.assertIn(self.s['refunded_bill'].bill_number, r['reference'])
        self.assertEqual(r['actor'], self.name('Pharmacist'))
        self.assertIn('inside the 5-minute window', r['detail'])
        self.assertEqual(r['original_actor'], '')                                          # same person asked and approved
        self.assertEqual(r['amount'], str(Cancellation.objects.get().amount_cancelled))

    def test_refund_request_with_a_different_decider_shows_both_people(self):
        bill = self.s['partial_bill']
        RefundRequest.objects.create(branch=self.branch, bill=bill, scope='BILL', reason='after the window', amount=10, method='CASH',
                                     status='APPROVED', requested_by=self.user('Pharmacist'), decided_by=self.user('Manager'), decided_at=timezone.now(), decision_note='ok')
        row = [r for r in self.rows('refunds') if r['reason'] == 'after the window'][0]
        self.assertEqual((row['actor'], row['original_actor']), (self.name('Manager'), self.name('Pharmacist')))
        self.assertIn('approved', row['detail'])

    def test_a_refund_payment_with_no_cancellation_is_listed(self):
        acc = self.s['stay'].consultation
        p = Payment.objects.create(branch=self.branch, kind='REFUND', amount=25, method='CASH', receipt_number='DEP-REF-1', collected_by=self.user('Pharmacist'), notes='deposit returned')
        row = [r for r in self.rows('refunds') if 'DEP-REF-1' in r['reference']][0]
        self.assertEqual((row['amount'], row['reason']), ('25.00', 'deposit returned'))

    def test_voids_show_who_voided_and_who_made_the_original_entry(self):
        line = PharmacyBillAdministeredItem.objects.filter(bill__branch=self.branch).first()
        PharmacyBillAdministeredItem.objects.filter(pk=line.pk).update(voided=True, voided_by=self.user('Pharmacist'), voided_at=timezone.now(), void_reason='given twice', void_action='RETURN_TO_STOCK')
        c = TaskCompletion.objects.filter(task__order__branch=self.branch, done_by=self.user('Nurse')).first()
        TaskCompletion.objects.filter(pk=c.pk).update(voided=True, voided_by=self.user('Doctor'), voided_at=timezone.now(), void_reason='wrong patient')
        rows = self.rows('voids')
        self.assertEqual({r['reason'] for r in rows}, {'given twice', 'wrong patient'})
        dose = [r for r in rows if r['reason'] == 'wrong patient'][0]
        self.assertEqual((dose['actor'], dose['original_actor']), (self.name('Doctor'), self.name('Nurse')))
        self.assertTrue(all(r['reference'] for r in rows))

    def test_supply_use_void(self):
        log = SupplyUsageLog.objects.filter(source='NURSE').first()
        SupplyUsageLog.objects.filter(pk=log.pk).update(voided=True, voided_by=self.user('Manager'), voided_at=timezone.now(), void_reason='miscount')
        row = [r for r in self.rows('voids') if r['reason'] == 'miscount'][0]
        self.assertEqual(row['actor'], self.name('Manager'))

    def test_waiver_and_credit_decisions_show_requester_and_decider(self):
        WaiverRequest.objects.create(branch=self.branch, consultation=self.s['consultation'], stay=self.s['stay'], patient=self.s['patient'], amount=40, category='GOODWILL',
                                     reason='long wait', status='APPROVED', requested_by=self.user('Pharmacist'), requested_role='pharmacist',
                                     decided_by=self.user('Manager'), decided_at=timezone.now(), decision_note='fine', amount_waived=40)
        CreditRequest.objects.create(branch=self.branch, patient=self.s['patient'], amount=90, reason='pays Friday', responsible_name='Asha', responsible_phone='9', responsible_relation='wife',
                                     status='REQUESTED', requested_by=self.user('Pharmacist'))
        w = self.rows('waivers')[0]
        self.assertEqual((w['actor'], w['original_actor'], w['reason'], w['amount']), (self.name('Manager'), self.name('Pharmacist'), 'long wait', '40.00'))
        self.assertIn('approved', w['detail'])
        c = self.rows('credits')[0]
        self.assertEqual((c['actor'], c['original_actor'], c['detail']), (self.name('Pharmacist'), '', 'Credit requested'))      # not decided yet: the requester is the actor
        self.assertIn('Asha', c['reference'])

    def test_nurse_added_procedure_and_its_acknowledgement(self):
        r = client(self.user('Nurse')).post('/api/nurse/orders/procedure/', {'consultation': self.s['consultation'].pk, 'procedure': self.s['procedure'].pk}, format='json')
        self.assertIn(r.status_code, (200, 201), r.data)
        row = self.rows('nurse_procedures')[0]
        self.assertEqual(row['actor'], self.name('Nurse'))
        self.assertIn('not yet acknowledged', row['detail'])
        Order.objects.filter(is_nurse_added=True).update(acknowledged_by=self.user('Doctor'), acknowledged_at=timezone.now())
        self.assertIn('acknowledged by', self.rows('nurse_procedures')[0]['detail'])

    def test_allergy_overrides_only_the_override_kinds(self):
        for kind, msg in ((SafetyEventKind.ALLERGY_OVERRIDE, 'Penicillin override: patient tolerated before'), (SafetyEventKind.ALLERGY_OVERRIDE_USED, 'Dose given on override'),
                          (SafetyEventKind.ALLERGY_BLOCKED, 'blocked — not an override'), (SafetyEventKind.CONTROLLED_GIVEN, 'not allergy')):
            SafetyEvent.objects.create(branch=self.branch, consultation=self.s['consultation'], kind=kind, severity='warning', message=msg, actor=self.user('Doctor'))
        rows = self.rows('allergy_overrides')
        self.assertEqual({r['reason'] for r in rows}, {'Penicillin override: patient tolerated before', 'Dose given on override'})
        self.assertTrue(all(r['actor'] == self.name('Doctor') for r in rows))

    def test_controlled_drug_entries_including_voided_ones(self):
        base = dict(branch=self.branch, patient=self.s['patient'], consultation=self.s['consultation'], stay=self.s['stay'], medicine=self.s['medicine'], medicine_name='Morphine',
                    given_by=self.user('Nurse'), witness=self.user('Doctor'), dose_quantity=1, given_at=timezone.now())
        c1, c2 = list(TaskCompletion.objects.filter(task__order__branch=self.branch)[:2])
        ControlledDrugRegister.objects.create(**base, completion=c1)
        ControlledDrugRegister.objects.create(**{**base, 'voided': True, 'void_reason': 'wrong vial', 'voided_at': timezone.now()}, completion=c2)
        rows = self.rows('controlled')
        self.assertEqual(len(rows), 2)
        self.assertTrue(any('VOIDED' in r['detail'] and 'wrong vial' in r['detail'] for r in rows))
        self.assertTrue(all('witness' in r['detail'] and r['actor'] == self.name('Nurse') for r in rows))

    def test_backdated_approval_and_a_late_entry_line(self):
        task = Task.objects.filter(order__branch=self.branch).first()
        BackdateApproval.objects.create(task=task, requested_by=self.user('Nurse'), requested_done_at=timezone.now() - timedelta(hours=20), reason='phone died', status='APPROVED',
                                        decided_by=self.user('Doctor'), decided_at=timezone.now())
        line = PharmacyBillAdministeredItem.objects.filter(bill__branch=self.branch).first()
        PharmacyBillAdministeredItem.objects.filter(pk=line.pk).update(is_late_entry=True, late_for_date=timezone.localdate() - timedelta(days=1))
        rows = self.rows('backdated')
        appr = [r for r in rows if r['reason'] == 'phone died'][0]
        self.assertEqual((appr['actor'], appr['original_actor']), (self.name('Doctor'), self.name('Nurse')))
        self.assertTrue(any(r['reason'].startswith('Late entry for') for r in rows))


class AccessAndScopeTests(ReportBase):
    def test_roles(self):
        for role, code in (('Manager', 200), ('Admin', 200), ('Pharmacist', 403), ('Doctor', 403), ('Nurse', 403), ('Receptionist', 403), ('Lab Technician', 403)):
            self.assertEqual(self.get(role).status_code, code, role)
        from rest_framework.test import APIClient
        self.assertIn(APIClient().get(URL).status_code, (401, 403))

    def test_another_branch_gets_nothing_of_this_branch(self):
        other = make_branch('OTH')
        m, _ = make_staff(other, 'Manager')
        cache.clear()
        d = client(m).get(URL).data
        self.assertEqual((d['total'], d['branch']), (0, other.pk))
        cache.clear()
        d2 = client(m).get(URL, {'branch': self.branch.pk}).data                            # a query parameter must not reach into another branch
        self.assertEqual((d2['total'], d2['branch']), (0, other.pk))

    def test_the_report_changes_nothing(self):
        before = (Cancellation.objects.count(), Payment.objects.count(), AuditLog.objects.count())
        self.get(); self.get()
        self.assertEqual(before, (Cancellation.objects.count(), Payment.objects.count(), AuditLog.objects.count()))


class CsvTests(ReportBase):
    def test_csv_matches_the_json_and_is_audited(self):
        SafetyEvent.objects.create(branch=self.branch, consultation=self.s['consultation'], kind=SafetyEventKind.ALLERGY_OVERRIDE, message='=HYPERLINK("http://evil","x")', actor=self.user('Doctor'))
        total = self.get().data['total']
        r = self.get(download='csv')
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r['Content-Type'].startswith('text/csv'))
        self.assertIn('attachment; filename="exception-report-', r['Content-Disposition'])
        rows = list(csv.reader(io.StringIO(r.content.decode())))
        self.assertEqual(tuple(rows[0]), er.CSV_COLUMNS)
        self.assertEqual(len(rows) - 1, total)
        self.assertTrue(any(row[5].startswith("'=HYPERLINK") for row in rows[1:]), 'a formula in a reason must not run when opened in a spreadsheet')
        self.assertTrue(AuditLog.objects.filter(description__contains='Exception report').exists())

    def test_csv_is_manager_admin_only(self):
        self.assertEqual(self.get('Pharmacist', download='csv').status_code, 403)
