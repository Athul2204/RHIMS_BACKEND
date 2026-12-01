"""Stage 9 (commit 3) — data checks and the demo seed.  Seed -> everything CLEAN; corrupt one row at a time -> each check catches it."""
from io import StringIO

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from pharmacist import data_checks as dc, demo_seed
from pharmacist.models import (
    CreditBill, DepositApplication, GeneralItemBatch, MedicineBatch, Payment, PharmacyBill, PharmacyBillSupplyItem, SupplyBatch, SupplyUsageLog,
)
from reception.models import ChangeDue, Patient


class SeededBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.s = demo_seed.seed()

    def codes(self, fn, **kw):
        return {p['code'] for p in fn(self.s['branch'], **kw)}


class SeedTests(SeededBase):
    def test_seed_builds_the_documented_data_through_real_services(self):
        s = self.s
        self.assertEqual(set(s['users']), {'Doctor', 'Admin', 'Nurse', 'Pharmacist', 'Receptionist', 'Manager', 'Lab Technician'})
        self.assertEqual(len(s['stay_bills']), 2)
        self.assertEqual({b.bill_status for b in s['stay_bills']}, {'COMPLETED'})        # issued stay bills wait for payment
        self.assertEqual(ChangeDue.objects.count(), 1)                                   # ₹500 received for ₹300
        part = PharmacyBill.objects.get(pk=s['partial_bill'].pk)
        self.assertEqual(part.payment_state, 'PARTIAL')
        self.assertEqual(Payment.objects.filter(kind='REFUND').count(), 1)               # the refund
        self.assertEqual(MedicineBatch.objects.get(batch_number='DEMO-M2').quantity, 100)  # dispensed 4, refunded back to stock
        self.assertTrue(SupplyUsageLog.objects.filter(source='NURSE', billable=True).exists())

    def test_every_check_is_clean_on_the_seeded_data(self):
        results = dc.check_all(self.s['branch'])
        self.assertEqual({k: v for k, v in results.items() if v}, {})

    def test_command_prints_clean_and_exits_zero(self):
        out = StringIO()
        call_command('check_data_integrity', '--branch', str(self.s['branch'].pk), stdout=out)
        self.assertIn('CLEAN', out.getvalue())


class CorruptionTests(SeededBase):
    """Each test corrupts exactly one thing (inside the test's own transaction) and asserts the matching check fires."""

    def test_line_from_a_price_pending_batch(self):
        SupplyBatch.objects.filter(pk=self.s['supply_batch'].pk).update(price_pending=True)
        self.assertIn('line_from_unpriced_batch', self.codes(dc.check_price_pending_sources))
        self.assertIn('usage_from_unpriced_batch', self.codes(dc.check_price_pending_sources))

    def test_line_from_a_batch_with_no_mrp(self):
        SupplyBatch.objects.filter(pk=self.s['supply_batch'].pk).update(mrp=None)
        self.assertIn('line_from_unpriced_batch', self.codes(dc.check_price_pending_sources))

    def test_department_issue_from_price_pending_stock_is_not_flagged(self):
        """The pharmacist department-issue flow may use price-pending stock; it writes no patient line, so it is not a finding."""
        from pharmacist.test_supplies_pricing import make_batch
        b = make_batch(self.s['supply_item'], 30, mrp=None, pending=True)
        SupplyUsageLog.objects.create(supply_item=self.s['supply_item'], batch=b, quantity_used=3, department='Ward')
        self.assertEqual(dc.check_price_pending_sources(self.s['branch']), [])

    def test_allocated_above_quantity(self):
        MedicineBatch.objects.filter(pk=self.s['medicine_batch'].pk).update(allocated_quantity=10 ** 6)
        self.assertIn('allocated_above_quantity', self.codes(dc.check_stock_invariants))

    def test_allocated_above_quantity_on_general_item_batch(self):
        from pharmacist.models import GeneralItem
        gi = GeneralItem.objects.create(branch=self.s['branch'], name='Soap')
        g = GeneralItemBatch.objects.create(general_item=gi, batch_number='G1', quantity=2, mrp=5)
        GeneralItemBatch.objects.filter(pk=g.pk).update(allocated_quantity=5)
        self.assertIn('allocated_above_quantity', self.codes(dc.check_stock_invariants))

    def test_paid_more_than_the_bill_total_is_caught_by_the_payments_reconcile(self):
        bill = PharmacyBill.objects.get(pk=self.s['partial_bill'].pk)
        p = Payment.objects.filter(bill=bill, kind='PAYMENT').first()
        Payment.objects.filter(pk=p.pk).update(amount=bill.total_amount + 5)
        found = dc.payments_reconcile(self.s['branch'])
        self.assertTrue(any('more than the bill total' in x['message'] for x in found), found)
        self.assertTrue(all(x['ref'].get('bill_id') == bill.pk for x in found if bill.bill_number in x['message']))   # normalised + deep-linkable

    def test_the_database_itself_refuses_a_payment_with_no_amount(self):
        """A CHECK constraint already blocks it, so check_paid_amounts' payment_not_positive is a second line of defence only."""
        from django.db import IntegrityError, transaction
        p = Payment.objects.filter(bill=self.s['partial_bill'], kind='PAYMENT').first()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Payment.objects.filter(pk=p.pk).update(amount=0)

    def test_payment_linked_to_nothing(self):
        p = Payment.objects.filter(bill=self.s['partial_bill'], kind='PAYMENT').first()
        Payment.objects.filter(pk=p.pk).update(bill=None)
        self.assertIn('payment_without_target', self.codes(dc.check_paid_amounts))

    def test_legacy_paid_bill_that_is_not_really_paid(self):
        b = PharmacyBill.objects.create(patient=self.s['patient'], branch=self.s['branch'], bill_status='DRAFT')
        PharmacyBill.objects.filter(pk=b.pk).update(bill_status='PAID', payment_status='PAID', total_amount=50, payment_state=None)
        self.assertEqual(dc.check_paid_amounts(self.s['branch']), [])                       # a true legacy PAID bill needs no ledger rows
        Payment.objects.create(branch=self.s['branch'], kind='PAYMENT', amount=10, method='CASH', bill=b, receipt_number='X-1')   # a stray part-payment
        self.assertIn('legacy_paid_short', self.codes(dc.check_paid_amounts))

    def test_stock_log_without_line_is_caught_by_the_stock_reconcile(self):
        from pharmacist.models import PharmacyBillAdministeredItem
        line = PharmacyBillAdministeredItem.objects.first()
        PharmacyBillAdministeredItem.objects.filter(pk=line.pk).update(stock_log=None)
        self.assertTrue({'line_without_deduction', 'deduction_without_line'} & self.codes(dc.stock_reconcile))

    def test_check_all_reports_every_group_and_command_exits_1(self):
        SupplyBatch.objects.filter(pk=self.s['supply_batch'].pk).update(price_pending=True)
        res = dc.check_all(self.s['branch'])
        self.assertTrue(res['price_pending_sources'])
        with self.assertRaises(SystemExit) as cm:
            call_command('check_data_integrity', '--branch', str(self.s['branch'].pk), stdout=StringIO())
        self.assertEqual(cm.exception.code, 1)


class SeedGuardTests(TestCase):
    @override_settings(DEBUG=False)
    def test_refuses_without_debug_or_staging(self):
        with self.assertRaises(CommandError):
            call_command('seed_demo_data', stdout=StringIO())

    @override_settings(DEBUG=True)
    def test_refuses_on_a_non_empty_patient_table_without_force(self):
        from doctor.stay_test_support import make_branch, make_patient
        make_patient(make_branch('XX'))
        with self.assertRaises(CommandError):
            call_command('seed_demo_data', stdout=StringIO())

    @override_settings(DEBUG=True)
    def test_runs_on_an_empty_database_and_a_second_run_is_refused(self):
        out = StringIO()
        call_command('seed_demo_data', stdout=out)
        self.assertIn('Demo data created', out.getvalue())
        self.assertTrue(Patient.objects.exists())
        with self.assertRaises(CommandError):
            call_command('seed_demo_data', stdout=StringIO())
