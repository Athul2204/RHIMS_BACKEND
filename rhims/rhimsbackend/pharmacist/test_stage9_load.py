"""
Stage 9 (commit 8) — load tests. MySQL / MariaDB only (real InnoDB row locks and real commits); skipped elsewhere.
10–20 requests at once through (1) the deduction paths (nurse supply use, nurse giving a dose) and (2) the payment service on one bill.
Always asserted: no 5xx (a deadlock victim must have been retried to success), no negative stock, no oversell, balances and receipt
numbers correct and unique, and afterwards every reconciliation and data check is CLEAN.
"""
import threading
from decimal import Decimal
from unittest import skipUnless

from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from clinical.models import Task
from pharmacist import data_checks, demo_seed, payments as pay
from pharmacist.models import MedicineBatch, MedicineStockLog, Payment, PharmacyBill, SupplyBatch, SupplyUsageLog

NEEDS_MYSQL = skipUnless(connection.vendor == 'mysql', 'needs real row locks and real commits — run on the staging MySQL')
D = Decimal


def hammer(calls, timeout=120):
    """Run every call in its own thread, all released together. Returns [(status_code, data)] (an exception becomes (None, repr))."""
    barrier = threading.Barrier(len(calls))
    out = [None] * len(calls)

    def run(i, fn):
        try:
            barrier.wait(timeout=30)
            r = fn()
            out[i] = (r.status_code, getattr(r, 'data', None))
        except Exception as exc:                      # noqa: BLE001 — reported by the assertions
            out[i] = (None, repr(exc))
        finally:
            connections.close_all()

    ts = [threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(calls)]
    [t.start() for t in ts]
    [t.join(timeout=timeout) for t in ts]
    return out


@NEEDS_MYSQL
@override_settings(**demo_seed.FLAGS)                 # the deduction / billing flags must be ON for the requests, not only while seeding
class LoadBase(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.s = demo_seed.seed()
        self.branch = self.s['branch']

    def api(self, role):
        c = APIClient()
        c.force_authenticate(User.objects.get(username=self.s['users'][role]))
        return c

    def assert_no_server_errors(self, results):
        bad = [r for r in results if r[0] is None or r[0] >= 500]
        self.assertEqual(bad, [], f"server errors / crashes (a deadlock victim must be retried): {bad[:3]}")

    def assert_everything_clean(self):
        res = data_checks.check_all(self.branch)
        self.assertEqual({k: v for k, v in res.items() if v}, {})


class DeductionLoad(LoadBase):
    def test_twenty_nurses_use_the_same_supply_item_at_once(self):
        batch = self.s['supply_batch']
        SupplyBatch.objects.filter(pk=batch.pk).update(quantity=12)
        before = SupplyUsageLog.objects.count()
        now = timezone.now().isoformat()
        calls = [(lambda i=i: self.api('Nurse').post('/api/nurse/supplies/use/', {
            'consultation': self.s['consultation'].pk, 'item_id': self.s['supply_item'].pk, 'quantity': 1, 'used_at': now, 'client_key': f'load-{i}'}, format='json'))
            for i in range(20)]
        out = hammer(calls)
        self.assert_no_server_errors(out)
        ok = [r for r in out if r[0] in (200, 201)]
        self.assertEqual(len(ok), 12, [r[0] for r in out])                         # exactly the stock, never more
        self.assertTrue(all(r[0] == 409 and r[1]['code'] == 'out_of_stock' for r in out if r not in ok), [r for r in out if r not in ok][:2])
        batch.refresh_from_db()
        self.assertEqual(batch.quantity, 0)                                        # never negative (unsigned column would also refuse)
        self.assertEqual(SupplyUsageLog.objects.count() - before, 12)
        self.assert_everything_clean()

    def test_fifteen_nurses_give_doses_from_one_batch_with_ten_units(self):
        doctor, batch = self.api('Doctor'), self.s['medicine_batch']
        MedicineBatch.objects.filter(pk=batch.pk).update(quantity=10, allocated_quantity=0)
        for _ in range(15):
            r = doctor.post('/api/clinical/orders/', {'consultation': self.s['consultation'].pk, 'kind': 'MEDICINE', 'medicine': self.s['medicine'].pk,
                                                      'dose_quantity': '1', 'frequency': 'STAT'}, format='json')
            self.assertIn(r.status_code, (200, 201), r.data)
        tasks = list(Task.objects.filter(order__consultation=self.s['consultation'], order__medicine=self.s['medicine'], status='PENDING').order_by('pk')[:15])
        self.assertEqual(len(tasks), 15)
        stock_logs_before = MedicineStockLog.objects.filter(batch=batch).count()
        from datetime import timedelta
        done_at = (timezone.now() - timedelta(minutes=5)).isoformat()
        body = {'outcome': 'DONE', 'checks': demo_seed.ALL_CHECKS, 'done_at': done_at, 'timing_reason': 'load test'}
        out = hammer([(lambda t=t: self.api('Nurse').post(f'/api/nurse/tasks/{t.pk}/complete/', body, format='json')) for t in tasks])
        self.assert_no_server_errors(out)
        ok = [r for r in out if r[0] in (200, 201)]
        self.assertEqual(len(ok), 10, [r[0] for r in out])
        batch.refresh_from_db()
        self.assertEqual(batch.quantity, 0)
        self.assertEqual(MedicineStockLog.objects.filter(batch=batch).count() - stock_logs_before, 10)
        self.assert_everything_clean()


class PaymentLoad(LoadBase):
    def open_bill(self):
        b = PharmacyBill.objects.get(pk=self.s['stay_bills'][1].pk)
        self.assertEqual(pay.paid_amount(b), D('0'))
        return b

    def pay_call(self, bill, amount, key, role='Pharmacist'):
        return lambda: self.api(role).post('/api/pharmacist/payments/pay/', {'bill_id': bill.pk, 'amount': str(amount), 'method': 'CASH', 'client_key': key}, format='json')

    def test_twelve_part_payments_at_once_balance_and_receipts_are_right(self):
        bill = self.open_bill()
        each = (D(bill.total_amount) / 14).quantize(D('0.01'), rounding='ROUND_DOWN')           # 12 of them can never exceed the total
        out = hammer([self.pay_call(bill, each, f'part-{i}') for i in range(12)])
        self.assert_no_server_errors(out)
        self.assertEqual([r[0] for r in out], [201] * 12)
        rows = list(Payment.objects.filter(bill=bill, kind='PAYMENT'))
        self.assertEqual(len(rows), 12)
        self.assertEqual(len({p.receipt_number for p in rows}), 12)                              # receipt numbers unique
        self.assertEqual(sum((p.amount for p in rows), D('0')), each * 12)
        bill.refresh_from_db()
        self.assertEqual(pay.paid_amount(bill), each * 12)
        self.assertEqual(bill.payment_state, 'PARTIAL')
        self.assert_everything_clean()

    def test_ten_full_payments_race_exactly_one_wins_and_nothing_is_overpaid(self):
        bill = self.open_bill()
        out = hammer([self.pay_call(bill, bill.total_amount, f'full-{i}') for i in range(10)])
        self.assert_no_server_errors(out)
        self.assertEqual(sorted(r[0] for r in out), [201] + [409] * 9, [r[1] for r in out if r[0] == 409][:1])
        bill.refresh_from_db()
        self.assertEqual(pay.paid_amount(bill), D(bill.total_amount))
        self.assertEqual(bill.payment_state, 'PAID')
        self.assertEqual(Payment.objects.filter(bill=bill, kind='PAYMENT').count(), 1)
        self.assert_everything_clean()

    def test_the_same_client_key_sent_ten_times_makes_one_payment(self):
        bill = self.open_bill()
        out = hammer([self.pay_call(bill, '5.00', 'same-key') for _ in range(10)])
        self.assert_no_server_errors(out)
        self.assertEqual(sorted(r[0] for r in out), [200] * 9 + [201])
        self.assertEqual(Payment.objects.filter(bill=bill, kind='PAYMENT').count(), 1)
        self.assertEqual(pay.paid_amount(PharmacyBill.objects.get(pk=bill.pk)), D('5.00'))
        self.assert_everything_clean()

    def test_payments_on_the_same_bill_and_a_refund_request_dont_deadlock(self):
        bill = self.open_bill()
        each = (D(bill.total_amount) / 20).quantize(D('0.01'), rounding='ROUND_DOWN')
        calls = [self.pay_call(bill, each, f'mix-{i}') for i in range(8)]
        calls += [lambda: self.api('Pharmacist').get(f'/api/pharmacist/payments/settlement/{self.s["consultation"].pk}/') for _ in range(6)]
        out = hammer(calls)
        self.assert_no_server_errors(out)
        self.assertEqual([r[0] for r in out[:8]], [201] * 8)
        self.assertTrue(all(r[0] == 200 for r in out[8:]))
        self.assert_everything_clean()
