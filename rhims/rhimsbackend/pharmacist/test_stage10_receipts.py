"""
Stage 10 (commit 2) — receipt numbers (BUG-S9-1).
Format is unchanged: {branch.code}-{REC|DEP|RFD}-{0001}. One counter per (branch, kind); it never restarts — also when the branch code changes — and
never hands out a number twice. Nothing in the application can reset it (no endpoint, admin page or command): a reset is a manual change in code.
  - sequential numbering, branches independent, kinds independent, existing receipts untouched   (any database)
  - 20 deposits at one branch at once -> 20 distinct numbers, no 5xx                              (MySQL / MariaDB only, like the other load tests)
  - the seed of the counter table from existing receipts (migration function)                      (any database)
"""
import re
from decimal import Decimal

from django.test import TestCase

from doctor.stay_test_support import make_branch, make_staff
from pharmacist import demo_seed, payments as pay
from pharmacist.models import Payment, ReceiptCounter
from pharmacist.test_stage9_load import NEEDS_MYSQL, LoadBase, hammer

D = Decimal
FORMAT = re.compile(r'^[A-Za-z0-9]+-(REC|DEP|RFD)-\d{4,}$')


def n_of(receipt):
    return int(receipt.rsplit('-', 1)[1])


class ReceiptNumbering(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.s = demo_seed.seed()
        cls.branch = cls.s['branch']
        cls.cons = cls.s['consultation']
        cls.user = cls.s['users']

    def staff(self, branch, role):
        return make_staff(branch, role)[0]

    def test_numbers_increase_by_one_in_the_existing_format_and_existing_receipts_do_not_change(self):
        before = dict(Payment.objects.values_list('payment_id', 'receipt_number'))
        self.assertTrue(before)
        rec = self.staff(self.branch, 'Receptionist')
        got = []
        for i in range(4):
            p, created = pay.record_deposit(rec, self.cons.pk, '10', 'CASH', client_key=f'seq-{i}')
            self.assertTrue(created)
            got.append(p.receipt_number)
        prefix = f"{self.branch.code}-DEP-"
        self.assertTrue(all(g.startswith(prefix) and FORMAT.match(g) for g in got), got)
        base = max(n_of(r) for r in before.values() if r.startswith(prefix)) if any(r.startswith(prefix) for r in before.values()) else 0
        self.assertEqual([n_of(g) for g in got], [base + 1, base + 2, base + 3, base + 4])
        self.assertEqual(got[0], f"{prefix}{base + 1:04d}")
        self.assertEqual(dict(Payment.objects.filter(payment_id__in=before).values_list('payment_id', 'receipt_number')), before)

    def test_a_retry_with_the_same_client_key_burns_no_number(self):
        rec = self.staff(self.branch, 'Receptionist')
        p1, c1 = pay.record_deposit(rec, self.cons.pk, '10', 'CASH', client_key='same-key')
        p2, c2 = pay.record_deposit(rec, self.cons.pk, '10', 'CASH', client_key='same-key')
        self.assertEqual((c1, c2, p1.pk), (True, False, p2.pk))
        p3, _ = pay.record_deposit(rec, self.cons.pk, '10', 'CASH', client_key='next-key')
        self.assertEqual(n_of(p3.receipt_number), n_of(p1.receipt_number) + 1)

    def test_two_branches_are_independent(self):
        other = make_branch('OTH')
        n_a = pay._next_receipt(self.branch, 'ADVANCE_DEPOSIT')
        n_b1 = pay._next_receipt(other, 'ADVANCE_DEPOSIT')
        n_b2 = pay._next_receipt(other, 'ADVANCE_DEPOSIT')
        self.assertEqual(n_b1, f"{other.code}-DEP-0001")
        self.assertEqual(n_b2, f"{other.code}-DEP-0002")
        self.assertTrue(n_a.startswith(f"{self.branch.code}-DEP-"))
        self.assertEqual(n_of(n_a), ReceiptCounter.objects.get(branch=self.branch, kind='ADVANCE_DEPOSIT').last_number)

    def test_kinds_have_their_own_counters(self):
        a = pay._next_receipt(self.branch, 'ADVANCE_DEPOSIT')
        b = pay._next_receipt(self.branch, 'REFUND')
        c = pay._next_receipt(self.branch, 'PAYMENT')
        self.assertEqual({x.split('-')[-2] for x in (a, b, c)}, {'DEP', 'RFD', 'REC'})
        self.assertEqual(len({a, b, c}), 3)

    def test_a_number_already_in_use_is_skipped_never_handed_out_twice(self):
        """Defence in depth: a receipt inserted by hand (or restored from a backup) ahead of the counter is stepped over."""
        prefix = f"{self.branch.code}-DEP-"
        nxt = pay._next_receipt(self.branch, 'ADVANCE_DEPOSIT')
        taken = f"{prefix}{n_of(nxt) + 1:04d}"
        p = Payment.objects.filter(branch=self.branch).first()
        Payment.objects.filter(pk=p.pk).update(receipt_number=taken)
        after = pay._next_receipt(self.branch, 'ADVANCE_DEPOSIT')
        self.assertEqual(n_of(after), n_of(nxt) + 2)

    def test_a_rolled_back_number_may_leave_a_gap_but_never_repeats(self):
        from django.db import transaction
        try:
            with transaction.atomic():
                lost = pay._next_receipt(self.branch, 'REFUND')
                raise RuntimeError('boom')
        except RuntimeError:
            pass
        again = pay._next_receipt(self.branch, 'REFUND')
        self.assertEqual(again, lost)        # rollback also rolls the counter back: no gap, no repeat
        self.assertEqual(Payment.objects.filter(receipt_number=lost).count(), 0)

    def test_a_new_branch_gets_its_three_counters_at_zero(self):
        other = make_branch('NEWB')
        got = {c.kind: c.last_number for c in ReceiptCounter.objects.filter(branch=other)}
        self.assertEqual(got, {'PAYMENT': 0, 'ADVANCE_DEPOSIT': 0, 'REFUND': 0})

    def test_a_missing_counter_row_is_recreated_from_the_highest_receipt_issued(self):
        rec = self.staff(self.branch, 'Receptionist')
        p, _ = pay.record_deposit(rec, self.cons.pk, '10', 'CASH', client_key='lazy-1')
        ReceiptCounter.objects.filter(branch=self.branch).delete()
        nxt = pay._next_receipt(self.branch, 'ADVANCE_DEPOSIT')
        self.assertEqual(n_of(nxt), n_of(p.receipt_number) + 1)
        self.assertEqual(ReceiptCounter.objects.get(branch=self.branch, kind='ADVANCE_DEPOSIT').last_number, n_of(nxt))

    def test_counter_updates_write_no_audit_rows(self):
        from administration.models import AuditLog
        before = AuditLog.objects.count()
        pay._next_receipt(self.branch, 'PAYMENT')
        self.assertEqual(AuditLog.objects.count(), before)

    def test_changing_the_branch_code_changes_the_text_but_not_the_count(self):
        rec = self.staff(self.branch, 'Receptionist')
        p1, _ = pay.record_deposit(rec, self.cons.pk, '10', 'CASH', client_key='code-1')
        old_code = self.branch.code
        self.branch.code = 'ZZ9'
        self.branch.save(update_fields=['code'])
        self.branch.refresh_from_db()
        p2, _ = pay.record_deposit(rec, self.cons.pk, '10', 'CASH', client_key='code-2')
        self.assertTrue(p2.receipt_number.startswith('ZZ9-DEP-'), p2.receipt_number)
        self.assertEqual(n_of(p2.receipt_number), n_of(p1.receipt_number) + 1)          # no restart at 0001
        self.assertTrue(p1.receipt_number.startswith(f'{old_code}-DEP-'))
        p1.refresh_from_db()
        self.assertTrue(p1.receipt_number.startswith(f'{old_code}-DEP-'))               # the old receipt is untouched

    def test_nothing_in_the_application_can_reset_the_counter(self):
        """A reset is a manual change in code / the database, never a button: no URL, no Django-admin page, no management command mentions it."""
        from django.contrib import admin
        from django.core.management import get_commands
        from django.urls import get_resolver
        self.assertNotIn(ReceiptCounter, admin.site._registry)

        def urls(patterns, base=''):
            for pt in patterns:
                full = base + str(pt.pattern)
                if hasattr(pt, 'url_patterns'):
                    yield from urls(pt.url_patterns, full)
                else:
                    yield full
        bad = [u for u in urls(get_resolver().url_patterns) if re.search(r'receipt[-_ ]?(counter|number|seq)|reset[-_]?(receipt|bill)', u, re.I)]
        self.assertEqual(bad, [])
        self.assertEqual([c for c in get_commands() if re.search(r'reset.*(receipt|counter|bill)|(receipt|counter).*reset', c)], [])

    def test_the_counter_never_goes_backwards_and_numbers_keep_their_width(self):
        prefix = f"{self.branch.code}-REC-"
        ReceiptCounter.objects.update_or_create(branch=self.branch, kind='PAYMENT', defaults={'last_number': 9999})
        self.assertEqual(pay._next_receipt(self.branch, 'PAYMENT'), f"{prefix}10000")


class CounterSeed(TestCase):
    """The migration's seed function: the counter starts at the highest number already issued, per branch and prefix."""

    def test_seed_uses_the_highest_number_per_branch_and_prefix(self):
        from importlib import import_module
        from django.apps import apps
        mig = import_module('pharmacist.migrations.0015_stage10_receipt_counter')
        s = demo_seed.seed()
        branch = s['branch']
        ReceiptCounter.objects.all().delete()
        want = {}
        for p in Payment.objects.all():
            key = (p.branch_id, p.kind)
            want[key] = max(want.get(key, 0), int(p.receipt_number.rsplit('-', 1)[1]))
        from administration.models import Branch
        for b in Branch.objects.all():                       # every branch has all three counters, at 0 if nothing was issued
            for kind in ('PAYMENT', 'ADVANCE_DEPOSIT', 'REFUND'):
                want.setdefault((b.pk, kind), 0)
        self.assertTrue(want)
        mig.seed_counters(apps, None)
        got = {(c.branch_id, c.kind): c.last_number for c in ReceiptCounter.objects.all()}
        self.assertEqual(got, want)
        mig.seed_counters(apps, None)                       # running it again changes nothing
        self.assertEqual({(c.branch_id, c.kind): c.last_number for c in ReceiptCounter.objects.all()}, want)
        self.assertIsNotNone(branch)


class ParallelDeposits(LoadBase):
    """MySQL / MariaDB only (NEEDS_MYSQL is applied by LoadBase)."""

    def test_twenty_deposits_at_one_branch_at_once_get_twenty_distinct_numbers_and_no_5xx(self):
        cons = self.s['consultation'].pk
        calls = [(lambda i=i: self.api('Receptionist').post('/api/reception/deposits/', {'consultation_id': cons, 'amount': '10', 'method': 'CASH', 'client_key': f'par-{i}'}, format='json'))
                 for i in range(20)]
        before = set(Payment.objects.filter(branch=self.branch, kind='ADVANCE_DEPOSIT').values_list('receipt_number', flat=True))
        out = hammer(calls)
        self.assert_no_server_errors(out)
        self.assertEqual(sorted({r[0] for r in out}), [201])
        new = list(Payment.objects.filter(branch=self.branch, kind='ADVANCE_DEPOSIT', client_key__startswith='par-').values_list('receipt_number', flat=True))
        self.assertEqual(len(new), 20)
        self.assertEqual(len(set(new)), 20)
        nums = sorted(n_of(n) for n in new)
        self.assertEqual(nums, list(range(nums[0], nums[0] + 20)))        # consecutive: no gaps, no repeats
        self.assertFalse(set(new) & before)
        self.assert_everything_clean()
