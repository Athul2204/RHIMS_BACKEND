"""Stage 9 (commit 4) — reconciliation runner, command, endpoints, bulk payments reconcile."""
from io import StringIO
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from administration.models import AuditLog
from clinical.models import SafetyEvent, SafetyEventKind
from clinical.tests import client
from doctor.stay_test_support import make_branch, make_staff
from pharmacist import data_checks as dc, demo_seed, payments as pay, reconciliation as rec
from pharmacist.models import (
    Cancellation, MedicineBatch, Payment, PharmacyBill, ReconciliationRun, StayAccount, SupplyBatch,
)

BASE = '/api/pharmacist/reconciliation/'


class Seeded(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.s = demo_seed.seed()
        cls.branch = cls.s['branch']

    def setUp(self):
        cache.clear()

    def user(self, role):
        return User.objects.get(username=self.s['users'][role])


# ───────────────────────── bulk == original, always ─────────────────────────

class BulkEqualsOriginalTests(Seeded):
    def same(self):
        self.assertEqual(rec.payments_reconcile_bulk(self.branch), pay.reconcile(self.branch))
        self.assertEqual(rec.payments_reconcile_bulk(), pay.reconcile())

    def test_clean_data(self):
        self.assertEqual(pay.reconcile(self.branch), [])
        self.same()

    def test_paid_more_than_total(self):
        bill = PharmacyBill.objects.get(pk=self.s['partial_bill'].pk)
        Payment.objects.filter(bill=bill, kind='PAYMENT').update(amount=bill.total_amount + 5)
        self.assertTrue(pay.reconcile(self.branch))
        self.same()

    def test_state_that_disagrees_with_the_ledger(self):
        PharmacyBill.objects.filter(pk=self.s['partial_bill'].pk).update(payment_state='UNPAID')
        self.assertTrue(pay.reconcile(self.branch))
        self.same()

    def test_cancelled_bill_still_holding_money(self):
        PharmacyBill.objects.filter(pk=self.s['partial_bill'].pk).update(bill_status='CANCELLED')
        self.assertTrue(pay.reconcile(self.branch))
        self.same()

    def test_refunded_more_than_was_paid(self):
        rx = self.s['refunded_bill']
        Cancellation.objects.filter(bill=rx).delete()
        p = Payment.objects.filter(bill=rx, kind='REFUND').first()
        Payment.objects.filter(pk=p.pk).update(amount=p.amount + 3)
        self.assertTrue(pay.reconcile(self.branch))
        self.same()

    def test_marked_paid_but_not_fully_paid(self):
        PharmacyBill.objects.filter(pk=self.s['partial_bill'].pk).update(bill_status='PAID')
        self.assertTrue(pay.reconcile(self.branch))
        self.same()

    def test_deposit_over_applied(self):
        acc = StayAccount.objects.filter(branch=self.branch).first()
        if acc is None:
            self.skipTest('seed has no stay account')
        Payment.objects.create(branch=self.branch, kind='REFUND', amount=500, method='CASH', account=acc, receipt_number='R-DEP-1')
        self.assertTrue(pay.reconcile(self.branch))
        self.same()

    def test_the_bulk_version_uses_a_fixed_number_of_queries(self):
        with CaptureQueriesContext(connection) as few:
            rec.payments_reconcile_bulk(self.branch)
        for i in range(8):                                   # add eight more ledger bills
            b = PharmacyBill.objects.create(patient=self.s['patient'], branch=self.branch, bill_status='COMPLETED', total_amount=10, payment_state='UNPAID')
            Payment.objects.create(branch=self.branch, kind='PAYMENT', amount=3, method='CASH', bill=b, receipt_number=f'X-{i}')
        with CaptureQueriesContext(connection) as many:
            rec.payments_reconcile_bulk(self.branch)
        self.assertEqual(len(few), len(many))
        with CaptureQueriesContext(connection) as old:
            pay.reconcile(self.branch)
        self.assertGreater(len(old), len(many) * 2)          # the per-bill original is what did not scale


# ───────────────────────── runs ─────────────────────────

class RunTests(Seeded):
    def test_all_three_kinds_clean_on_seeded_data(self):
        runs = rec.run_branch(self.branch)
        self.assertEqual({r.kind: (r.status, r.problem_count) for r in runs}, {'STOCK': ('CLEAN', 0), 'PAYMENTS': ('CLEAN', 0), 'DATA': ('CLEAN', 0)})
        self.assertEqual(ReconciliationRun.objects.count(), 3)
        self.assertTrue(AuditLog.objects.filter(description__contains='Reconciliation STOCK').exists())

    def test_mismatch_is_recorded_with_its_problems(self):
        SupplyBatch.objects.filter(pk=self.s['supply_batch'].pk).update(price_pending=True)
        r = rec.run_kind(self.branch, 'DATA')
        self.assertEqual((r.status, r.problem_count > 0), ('MISMATCH', True))
        self.assertIn('line_from_unpriced_batch', {p['code'] for p in r.details})

    def test_stock_run_includes_the_invariants(self):
        MedicineBatch.objects.filter(pk=self.s['medicine_batch'].pk).update(allocated_quantity=10 ** 6)
        r = rec.run_kind(self.branch, 'STOCK')
        self.assertEqual(r.status, 'MISMATCH')
        self.assertIn('allocated_above_quantity', {p['code'] for p in r.details})

    def test_a_crashing_check_marks_the_run_failed_and_the_others_still_run(self):
        with mock.patch.object(dc, 'check_stock_invariants', side_effect=RuntimeError('boom')):
            with mock.patch.dict(rec.KIND_CHECKS, {'STOCK': (('stock_reconcile', dc.stock_reconcile), ('stock_invariants', dc.check_stock_invariants))}):
                r = rec.run_kind(self.branch, 'STOCK')
        self.assertEqual(r.status, 'FAILED')
        self.assertIn('check_failed', {p['code'] for p in r.details})

    def test_stored_details_are_capped_but_the_count_is_true(self):
        many = [{'code': 'x', 'message': 'm' * 1000, 'ref': {}} for _ in range(rec.MAX_STORED_PROBLEMS + 50)]
        with mock.patch.dict(rec.KIND_CHECKS, {'DATA': (('fake', lambda b: many),)}):
            r = rec.run_kind(self.branch, 'DATA')
        self.assertEqual(r.problem_count, rec.MAX_STORED_PROBLEMS + 50)
        self.assertEqual(len(r.details), rec.MAX_STORED_PROBLEMS)
        self.assertTrue(all(len(p['message']) <= rec.MAX_MESSAGE for p in r.details))
        self.assertTrue(rec.run_dict(r)['truncated'])

    def test_unknown_kind_is_rejected(self):
        with self.assertRaises(ValueError):
            rec.run_kind(self.branch, 'NOPE')


# ───────────────────────── nightly command ─────────────────────────

class CommandTests(Seeded):
    def test_clean_run_exits_zero_and_records_three_scheduled_runs(self):
        out = StringIO()
        call_command('run_daily_reconciliation', stdout=out)
        self.assertIn('CLEAN', out.getvalue())
        self.assertEqual(ReconciliationRun.objects.filter(trigger='SCHEDULED').count(), 3)
        self.assertIsNotNone(rec.last_scheduled_run_at(self.branch))
        self.assertFalse(SafetyEvent.objects.filter(kind__in=['RECON_MISMATCH', 'RECON_JOB_FAILED']).exists())

    def test_mismatch_exits_nonzero_alerts_once_even_if_run_twice(self):
        SupplyBatch.objects.filter(pk=self.s['supply_batch'].pk).update(price_pending=True)
        with self.assertRaises(CommandError):
            call_command('run_daily_reconciliation', stdout=StringIO())
        with self.assertRaises(CommandError):
            call_command('run_daily_reconciliation', stdout=StringIO())
        ev = SafetyEvent.objects.filter(kind=SafetyEventKind.RECON_MISMATCH)
        self.assertEqual(ev.count(), 1)                       # idempotent alerting
        self.assertEqual(ev.first().severity, 'danger')
        self.assertEqual(ev.first().branch_id, self.branch.pk)

    def test_one_bad_branch_never_stops_the_others(self):
        other = make_branch('ZZ')
        real = rec.run_branch

        def flaky(branch, *a, **kw):
            if branch.pk == self.branch.pk:
                raise RuntimeError('this branch is broken')
            return real(branch, *a, **kw)

        with mock.patch.object(rec, 'run_branch', side_effect=flaky):
            with self.assertRaises(CommandError):
                call_command('run_daily_reconciliation', stdout=StringIO(), stderr=StringIO())
        self.assertEqual(ReconciliationRun.objects.filter(branch=other).count(), 3)          # the healthy branch still ran
        self.assertTrue(SafetyEvent.objects.filter(kind=SafetyEventKind.RECON_JOB_FAILED, branch=self.branch).exists())

    def test_alert_reaches_the_pharmacist_and_manager_alert_feed(self):
        SupplyBatch.objects.filter(pk=self.s['supply_batch'].pk).update(price_pending=True)
        with self.assertRaises(CommandError):
            call_command('run_daily_reconciliation', stdout=StringIO())
        for role in ('Pharmacist', 'Manager'):
            r = client(self.user(role)).get('/api/clinical/alerts/')
            self.assertEqual(r.status_code, 200)
            self.assertIn('RECON_MISMATCH', {a['type'] for a in r.data['alerts']})


# ───────────────────────── endpoints ─────────────────────────

class EndpointTests(Seeded):
    def test_latest_is_empty_before_any_run_then_shows_each_kind(self):
        r = client(self.user('Pharmacist')).get(BASE)
        self.assertEqual((r.status_code, r.data['kinds']), (200, {'STOCK': None, 'PAYMENTS': None, 'DATA': None}))
        rec.run_branch(self.branch)
        r = client(self.user('Pharmacist')).get(BASE)
        self.assertEqual({k: v['status'] for k, v in r.data['kinds'].items()}, {'STOCK': 'CLEAN', 'PAYMENTS': 'CLEAN', 'DATA': 'CLEAN'})
        self.assertIsNotNone(r.data['last_scheduled_run_at'])

    def test_latest_returns_the_newest_run_not_the_first(self):
        rec.run_kind(self.branch, 'DATA')
        SupplyBatch.objects.filter(pk=self.s['supply_batch'].pk).update(price_pending=True)
        rec.run_kind(self.branch, 'DATA')
        r = client(self.user('Manager')).get(BASE)
        self.assertEqual(r.data['kinds']['DATA']['status'], 'MISMATCH')
        self.assertTrue(r.data['kinds']['DATA']['problems'])

    def test_history_newest_first_filterable_without_problem_lists(self):
        rec.run_kind(self.branch, 'DATA'); rec.run_kind(self.branch, 'STOCK'); rec.run_kind(self.branch, 'DATA')
        r = client(self.user('Pharmacist')).get(BASE + 'history/?kind=DATA&limit=10')
        self.assertEqual([x['kind'] for x in r.data['results']], ['DATA', 'DATA'])
        self.assertNotIn('problems', r.data['results'][0])
        self.assertGreater(r.data['results'][0]['run_id'], r.data['results'][1]['run_id'])

    def test_run_now_records_a_manual_run_by_the_user_and_audits_it(self):
        r = client(self.user('Manager')).post(BASE + 'run-now/', {}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(set(r.data['kinds']), {'STOCK', 'PAYMENTS', 'DATA'})
        run = ReconciliationRun.objects.get(kind='STOCK')
        self.assertEqual((run.trigger, run.run_by.username), ('MANUAL', self.s['users']['Manager']))
        self.assertTrue(AuditLog.objects.filter(description__contains='MANUAL run').exists())
        self.assertFalse(SafetyEvent.objects.filter(kind='RECON_MISMATCH').exists())      # only SCHEDULED runs alert

    def test_run_now_single_kind_and_bad_kind(self):
        c = client(self.user('Pharmacist'))
        r = c.post(BASE + 'run-now/', {'kind': 'DATA'}, format='json')
        self.assertEqual((r.status_code, list(r.data['kinds'])), (201, ['DATA']))
        self.assertEqual(c.post(BASE + 'run-now/', {'kind': 'EVERYTHING'}, format='json').status_code, 400)

    def test_roles(self):
        for role, ok in (('Pharmacist', True), ('Manager', True), ('Admin', True), ('Doctor', False), ('Nurse', False), ('Receptionist', False), ('Lab Technician', False)):
            c = client(self.user(role))
            for method, url in (('get', BASE), ('get', BASE + 'history/'), ('post', BASE + 'run-now/')):
                cache.clear()
                code = getattr(c, method)(url).status_code
                if ok:
                    self.assertIn(code, (200, 201), (role, url, code))
                else:
                    self.assertEqual(code, 403, (role, url))
        from rest_framework.test import APIClient
        self.assertIn(APIClient().get(BASE).status_code, (401, 403))

    def test_another_branch_sees_none_of_this_branchs_runs_and_cannot_run_for_it(self):
        rec.run_branch(self.branch)
        other = make_branch('OTH')
        u, _ = make_staff(other, 'Pharmacist')
        c = client(u)
        self.assertEqual(c.get(BASE).data['kinds'], {'STOCK': None, 'PAYMENTS': None, 'DATA': None})
        self.assertEqual(c.get(BASE + 'history/').data['results'], [])
        c.post(BASE + 'run-now/', {'branch': self.branch.pk}, format='json')                  # a body field must not redirect the run
        self.assertEqual(ReconciliationRun.objects.filter(branch=self.branch, trigger='MANUAL').count(), 0)

    def test_existing_endpoints_are_unchanged(self):
        c = client(self.user('Pharmacist'))
        r = c.get('/api/pharmacist/stock-reconciliation/')
        self.assertEqual((r.status_code, set(r.data)), (200, {'ok', 'count', 'problems'}))
        r = client(self.user('Manager')).get('/api/pharmacist/payments/reconcile/')
        self.assertEqual((r.status_code, set(r.data)), (200, {'ok', 'problems'}))
