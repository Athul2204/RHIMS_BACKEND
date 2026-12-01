"""
Stage 9 (merged build) — the bulk list-screen functions must give EXACTLY what the per-row functions give.
Ported from the earlier build's test_bulk_equivalence.py to the shared demo_seed fixture.
"""
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from clinical import service_charges as sc
from clinical.models import TaskCompletion
from clinical.services import is_completion_locked
from doctor.models import Stay
from pharmacist import bedside, demo_seed, payments as pay, stay_billing as sb
from pharmacist.models import CreditAccount, CreditBill, DepositApplication, Payment, PharmacyBill, WaiverBill, WaiverRequest


class Equivalence(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.s = demo_seed.seed()
        cls.branch = cls.s['branch']
        cls.cons = cls.s['consultation']
        cls.tmpl = PharmacyBill.objects.get(pk=cls.s['partial_bill'].pk)

    def user(self, role):
        return User.objects.get(username=self.s['users'][role])

    def mk(self, **kw):
        d = dict(patient=self.tmpl.patient, branch=self.branch, consultation=self.cons, bill_status='COMPLETED', payment_state='UNPAID',
                 bill_kind=self.tmpl.bill_kind, total_amount=Decimal('100.00'))
        d.update(kw)
        return PharmacyBill.objects.create(**d)

    def assert_paid_equal(self):
        bills = list(PharmacyBill.objects.all())
        bulk = pay.paid_amounts_bulk(bills)
        for b in bills:
            self.assertEqual(bulk[b.pk], pay.paid_amount(b), b.bill_number)

    def test_paid_amounts_seed(self):
        self.assert_paid_equal()

    def test_paid_amounts_every_special_case(self):
        legacy = self.mk(payment_state=None, bill_status='PAID', payment_status='PAID', total_amount=Decimal('80.00'))
        self.mk(bill_status='CANCELLED')
        credited = self.mk(total_amount=Decimal('300.00'))
        acc = CreditAccount.objects.create(branch=self.branch, patient=self.tmpl.patient, approved_amount=Decimal('300'), balance=Decimal('300'),
                                           approved_by=self.user('Manager'))
        CreditBill.objects.create(account=acc, bill=credited, amount=Decimal('300.00'))
        Payment.objects.create(branch=self.branch, kind='PAYMENT', amount=Decimal('50'), method='CASH', collection_point='PHARMACY',
                               receipt_number='CR-1', bill=credited, credit_account=acc)
        waived = self.mk(total_amount=Decimal('60.00'))
        w = WaiverRequest.objects.create(branch=self.branch, consultation=self.cons, stay=Stay.objects.filter(consultation=self.cons).first(),
                                         patient=self.tmpl.patient, amount=Decimal('60'), category='OTHER', reason='x',
                                         requested_by=self.user('Nurse'), status='APPROVED', amount_waived=Decimal('60'))
        WaiverBill.objects.create(waiver=w, bill=waived, amount=Decimal('60'))
        dep = Payment.objects.filter(kind='ADVANCE_DEPOSIT').first()
        if dep:
            DepositApplication.objects.create(deposit=dep, bill=credited, amount=Decimal('10'))
        self.assert_paid_equal()
        self.assertEqual(pay.paid_amounts_bulk([legacy])[legacy.pk], Decimal('80.00'))        # the legacy rule really ran

    def test_account_summaries_equal_account_summary(self):
        self.mk()
        self.mk(bill_status='DRAFT', total_amount=Decimal('25.00'))
        self.mk(bill_status='OPEN', total_amount=Decimal('12.00'))
        self.assertEqual(sb.account_summaries_bulk([self.cons])[self.cons.pk], sb.account_summary(self.cons))

    def test_account_deposits_bulk(self):
        self.assertEqual(pay.account_deposits_bulk([self.cons.pk])[self.cons.pk], pay.account_deposits(self.cons.pk))
        self.assertEqual(pay.account_deposits_bulk([999999])[999999], pay.account_deposits(999999))

    def test_held_totals_bulk(self):
        self.assertEqual(sc.held_totals_bulk([self.cons.pk])[self.cons.pk], sc.held_totals(self.cons.pk))

    def test_locked_completion_ids_equal_is_completion_locked(self):
        comps = list(TaskCompletion.objects.filter(voided=False))
        self.assertTrue(comps)
        locked = bedside.locked_completion_ids([c.pk for c in comps])
        for c in comps:
            self.assertEqual(c.pk in locked, bool(is_completion_locked(c)), c.pk)
