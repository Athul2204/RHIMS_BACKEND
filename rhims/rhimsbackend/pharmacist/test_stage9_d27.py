"""
Stage 9 — D27 hardening tests.

(a) POST pharmacist/supplies/items/<id>/use/  (UseStockView)
(b) PharmacyBill.finalize_dispense             (added in commit 2)

The deterministic tests run everywhere. The two-thread tests need real InnoDB row locks and are skipped
off MySQL/MariaDB, the same convention as Stage 6B/6C.
"""
import threading
from datetime import timedelta
from decimal import Decimal
from unittest import mock, skipUnless

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from clinical.test_support import World, add_batch, make_branch, make_medicine
from doctor.stay_test_support import make_staff
from pharmacist.models import (
    GeneralItem, GeneralItemBatch, GeneralItemStockLog, MedicineBatch, MedicineStockLog, PharmacyBill, PharmacyBillGeneralItem,
    PharmacyBillMedicineItem, SupplyBatch, SupplyItem, SupplyUsageLog, _recalculate_bill_totals,
)
from pharmacist.test_supplies_pricing import client, make_batch, make_item

NEEDS_LOCKS = skipUnless(connection.vendor == 'mysql', 'needs real row locks — run on the staging MySQL')


def use_url(item):
    return f'/api/pharmacist/supplies/items/{item.pk}/use/'


class UseStockViewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.branch = make_branch('TVM')
        self.pharm, _ = make_staff(self.branch, 'Pharmacist')
        self.ph = client(self.pharm)

    def test_stale_pre_lock_availability_cannot_overstate_the_deduction(self):
        """
        The old view decided 'enough stock?' from a read taken BEFORE it locked anything, then logged the FULL quantity even
        if the locked batches held less. Simulate that stale read: total_stock claims 100 while only 5 really exist.
        Fixed behaviour: availability is re-read after the locks, so the request is refused and nothing changes.
        """
        item = make_item(self.branch)
        batch = make_batch(item, 5, cost='10.00', mrp='15.00')
        with mock.patch.object(SupplyItem, 'total_stock', new=100):
            r = self.ph.post(use_url(item), {'quantity_used': 10, 'department': 'Ward'}, format='json')
        self.assertEqual(r.status_code, 400, r.data)
        self.assertEqual(r.data, {'error': 'Insufficient stock.', 'available_stock': 5})
        batch.refresh_from_db()
        self.assertEqual(batch.quantity, 5)                       # untouched
        self.assertEqual(SupplyUsageLog.objects.count(), 0)       # and nothing logged

    def test_log_records_the_quantity_actually_deducted(self):
        item = make_item(self.branch)
        a = make_batch(item, 3, days=100)
        b = make_batch(item, 4, days=200)
        r = self.ph.post(use_url(item), {'quantity_used': 5, 'department': 'Ward'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        log = SupplyUsageLog.objects.get()
        self.assertEqual(log.quantity_used, 5)
        self.assertEqual(log.balance_after, 2)
        a.refresh_from_db(); b.refresh_from_db()
        self.assertEqual((a.quantity, b.quantity), (0, 2))
        self.assertEqual(r.data['total_stock'], 2)
        self.assertEqual(set(r.data), {'message', 'log', 'total_stock', 'is_low_stock'})   # response shape unchanged

    def test_takes_oldest_expiry_first_like_deduction_py(self):
        """Lock order == deduction order: expiry ascending (no expiry last), then batch_id. The old view used batch_id only."""
        item = make_item(self.branch)
        late = make_batch(item, 5, days=300)      # lower batch_id, later expiry
        soon = make_batch(item, 5, days=30)       # higher batch_id, earlier expiry
        r = self.ph.post(use_url(item), {'quantity_used': 3, 'department': 'Ward'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        late.refresh_from_db(); soon.refresh_from_db()
        self.assertEqual((soon.quantity, late.quantity), (2, 5))
        self.assertEqual(SupplyUsageLog.objects.get().batch_id, soon.pk)

    def test_batch_with_no_expiry_is_used_last(self):
        item = make_item(self.branch)
        none_exp = make_batch(item, 5)
        SupplyBatch.objects.filter(pk=none_exp.pk).update(expiry_date=None)
        dated = make_batch(item, 5, days=400)
        self.ph.post(use_url(item), {'quantity_used': 2, 'department': 'Ward'}, format='json')
        none_exp.refresh_from_db(); dated.refresh_from_db()
        self.assertEqual((dated.quantity, none_exp.quantity), (3, 5))

    def test_price_pending_stock_is_still_usable_by_the_department_flow(self):
        """Pinned by test_supplies_pricing too: this flow must NOT go through deduct_stock (which blocks price-pending)."""
        item = make_item(self.branch)
        b = make_batch(item, 30, cost='10.00', mrp=None, pending=True)
        r = self.ph.post(use_url(item), {'quantity_used': 5, 'department': 'Ward'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        b.refresh_from_db()
        self.assertEqual(b.quantity, 25)

    def test_non_active_batches_are_never_touched(self):
        item = make_item(self.branch)
        active = make_batch(item, 2)
        held = make_batch(item, 50, status='PENDING_APPROVAL')
        r = self.ph.post(use_url(item), {'quantity_used': 3, 'department': 'Ward'}, format='json')
        self.assertEqual((r.status_code, r.data['available_stock']), (400, 2), r.data)
        held.refresh_from_db(); active.refresh_from_db()
        self.assertEqual((held.quantity, active.quantity), (50, 2))

    def test_other_branch_item_is_404(self):
        other = make_branch('KOC')
        item = make_item(other)
        make_batch(item, 5)
        self.assertEqual(self.ph.post(use_url(item), {'quantity_used': 1, 'department': 'Ward'}, format='json').status_code, 404)

    @NEEDS_LOCKS
    def test_batches_are_locked_first_in_expiry_order(self):
        """The batch SELECT … FOR UPDATE must carry the expiry ordering, and be the first query that touches the batches."""
        item = make_item(self.branch)
        make_batch(item, 5, days=300)
        make_batch(item, 5, days=30)
        with CaptureQueriesContext(connection) as ctx:
            self.ph.post(use_url(item), {'quantity_used': 3, 'department': 'Ward'}, format='json')
        batch_sql = [q['sql'] for q in ctx.captured_queries if 'pharmacist_supplybatch' in q['sql'] and q['sql'].lstrip().upper().startswith('SELECT')]
        self.assertTrue(batch_sql, 'no batch SELECT captured')
        first = batch_sql[0]
        self.assertIn('FOR UPDATE', first.upper())
        self.assertLess(first.index('expiry_date', first.upper().index('ORDER BY')), first.upper().rindex('BATCH_ID'))


class UseStockConcurrencyTests(TransactionTestCase):
    """Real commits and real row locks."""

    def setUp(self):
        cache.clear()
        self.branch = make_branch('TVM')
        self.pharm, _ = make_staff(self.branch, 'Pharmacist')

    def hammer(self, item, qty_each, n):
        barrier = threading.Barrier(n)
        out = []

        def worker():
            try:
                c = client(self.pharm)
                barrier.wait(timeout=10)
                r = c.post(use_url(item), {'quantity_used': qty_each, 'department': 'Ward'}, format='json')
                out.append(r.status_code)
            except Exception as e:                     # noqa: BLE001 — surfaced by the assertion below
                out.append(repr(e))
            finally:
                connections.close_all()

        ts = [threading.Thread(target=worker) for _ in range(n)]
        [t.start() for t in ts]
        [t.join(timeout=60) for t in ts]
        return out

    @NEEDS_LOCKS
    def test_two_threads_for_the_last_unit_exactly_one_wins(self):
        item = make_item(self.branch)
        b = make_batch(item, 1)
        out = self.hammer(item, 1, 2)
        self.assertEqual(sorted(out), [200, 400], out)
        b.refresh_from_db()
        self.assertEqual(b.quantity, 0)
        self.assertEqual(SupplyUsageLog.objects.count(), 1)      # the loser logged nothing

    @NEEDS_LOCKS
    def test_ten_threads_never_oversell(self):
        item = make_item(self.branch)
        a = make_batch(item, 4, days=30)
        b = make_batch(item, 3, days=300)
        out = self.hammer(item, 1, 10)
        self.assertEqual(out.count(200), 7, out)
        self.assertEqual(out.count(400), 3, out)
        a.refresh_from_db(); b.refresh_from_db()
        self.assertEqual((a.quantity, b.quantity), (0, 0))
        self.assertEqual(sum(l.quantity_used for l in SupplyUsageLog.objects.all()), 7)


# ───────────────────────────── (b) PharmacyBill.finalize_dispense ─────────────────────────────

def medicine_bill(w, batch, qty):
    """A COMPLETED prescribed-medicines bill with one line, ready to be paid."""
    b = PharmacyBill.objects.create(patient=w.patient, branch=w.branch, consultation=w.cons, bill_status='DRAFT')
    PharmacyBillMedicineItem.objects.create(bill=b, batch=batch, quantity=qty)
    _recalculate_bill_totals(b)
    PharmacyBill.objects.filter(pk=b.pk).update(bill_status='COMPLETED')
    b.refresh_from_db()
    return b


class FinalizeDispenseTests(TestCase):
    def setUp(self):
        cache.clear()
        self.w = World()
        self.batch = self.w.batch                                   # World's stocked tablet; trimmed to 10 units
        MedicineBatch.objects.filter(pk=self.batch.pk).update(quantity=10, allocated_quantity=0)
        self.batch.refresh_from_db()
        self.med = self.batch.medicine

    def test_happy_path_deducts_logs_and_marks_dispensed(self):
        b = medicine_bill(self.w, self.batch, 4)
        with transaction.atomic():
            b.finalize_dispense()
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.quantity, 6)
        self.assertTrue(b.medicine_items.get().is_dispensed)
        log = MedicineStockLog.objects.get(batch=self.batch)
        self.assertEqual((log.change_type, log.quantity_changed), ('OUT', -4))
        self.assertIn(b.bill_number, log.remarks)

    def test_batch_emptied_is_marked_depleted(self):
        b = medicine_bill(self.w, self.batch, 10)
        with transaction.atomic():
            b.finalize_dispense()
        self.batch.refresh_from_db()
        self.assertEqual((self.batch.quantity, self.batch.status), (0, 'DEPLETED'))

    def test_short_stock_keeps_the_existing_error_text_and_changes_nothing(self):
        b = medicine_bill(self.w, self.batch, 4)
        MedicineBatch.objects.filter(pk=self.batch.pk).update(quantity=3)
        with self.assertRaises(ValidationError) as cm:
            with transaction.atomic():
                b.finalize_dispense()
        msg = ' '.join(cm.exception.messages)
        self.assertEqual(msg, f"Insufficient stock for '{self.med.name}' (batch {self.batch.batch_number}). Available: 3, required: 4. "
                              "Payment rolled back — please review the bill items.")
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.quantity, 3)
        self.assertFalse(b.medicine_items.get().is_dispensed)
        self.assertEqual(MedicineStockLog.objects.filter(batch=self.batch).count(), 0)

    def test_two_lines_on_one_batch_that_together_exceed_stock_roll_back_whole(self):
        b = medicine_bill(self.w, self.batch, 6)
        PharmacyBillMedicineItem.objects.create(bill=b, batch=self.batch, quantity=6)
        with self.assertRaises(ValidationError):
            with transaction.atomic():
                b.finalize_dispense()
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.quantity, 10)                    # the first line's deduction rolled back too
        self.assertFalse(b.medicine_items.filter(is_dispensed=True).exists())

    def test_general_items_short_stock_same_text_and_rollback(self):
        gi = GeneralItem.objects.create(branch=self.w.branch, name='Soap')
        gb = GeneralItemBatch.objects.create(general_item=gi, batch_number='G1', quantity=2, cost_price=Decimal('5.00'), mrp=Decimal('9.00'),
                                             gst_percentage=Decimal('0'), expiry_date=timezone.localdate() + timedelta(days=100))
        b = PharmacyBill.objects.create(patient=self.w.patient, branch=self.w.branch, consultation=self.w.cons, bill_status='DRAFT')
        PharmacyBillGeneralItem.objects.create(bill=b, batch=gb, quantity=3, unit_mrp=Decimal('9.00'), gst_percentage=Decimal('0'), item_total=Decimal('27.00'))
        with self.assertRaises(ValidationError) as cm:
            with transaction.atomic():
                b.finalize_dispense()
        self.assertIn("Insufficient stock for 'Soap'", ' '.join(cm.exception.messages))
        self.assertIn('Payment rolled back — please review the bill items.', ' '.join(cm.exception.messages))
        gb.refresh_from_db()
        self.assertEqual(gb.quantity, 2)
        self.assertEqual(GeneralItemStockLog.objects.filter(batch=gb).count(), 0)

    def test_allocated_quantity_is_not_changed_by_finalize(self):
        """Semantics unchanged (reported separately): finalize_dispense does not touch allocated_quantity."""
        MedicineBatch.objects.filter(pk=self.batch.pk).update(allocated_quantity=4)
        b = medicine_bill(self.w, self.batch, 4)
        with transaction.atomic():
            b.finalize_dispense()
        self.batch.refresh_from_db()
        self.assertEqual((self.batch.quantity, self.batch.allocated_quantity), (6, 4))

    @NEEDS_LOCKS
    def test_batch_rows_are_locked_before_any_stock_is_changed(self):
        """Old code: no FOR UPDATE at all, a plain read of quantity, then an unguarded F()-n update."""
        b = medicine_bill(self.w, self.batch, 4)
        with CaptureQueriesContext(connection) as ctx:
            with transaction.atomic():
                b.finalize_dispense()
        sqls = [q['sql'] for q in ctx.captured_queries]
        low = [q.upper() for q in sqls]
        lock_at = next((i for i, q in enumerate(low) if 'FROM `PHARMACIST_MEDICINEBATCH`' in q and 'FOR UPDATE' in q), None)
        upd_at = next((i for i, q in enumerate(low) if q.startswith('UPDATE `PHARMACIST_MEDICINEBATCH`') and 'QUANTITY' in q), None)
        self.assertIsNotNone(lock_at, 'medicine batch rows were never locked')
        self.assertLess(lock_at, upd_at)
        # the update is guarded: it re-checks the quantity in its WHERE clause
        self.assertRegex(sqls[upd_at], r'(?i)WHERE .*`quantity` >= ')


class FinalizeDispenseConcurrencyTests(TransactionTestCase):
    @NEEDS_LOCKS
    def test_two_payments_sharing_a_batch_exactly_one_dispenses(self):
        cache.clear()
        w = World()
        med = make_medicine(w.branch, 'Scarce')
        batch = add_batch(med, 10)
        bills = [medicine_bill(w, batch, 10), medicine_bill(w, batch, 10)]
        barrier = threading.Barrier(2)
        out = []

        def worker(bill):
            try:
                barrier.wait(timeout=10)
                with transaction.atomic():
                    PharmacyBill.objects.get(pk=bill.pk).finalize_dispense()
                out.append('ok')
            except ValidationError:
                out.append('short')
            except Exception as e:                      # noqa: BLE001
                out.append(repr(e))
            finally:
                connections.close_all()

        ts = [threading.Thread(target=worker, args=(b,)) for b in bills]
        [t.start() for t in ts]
        [t.join(timeout=60) for t in ts]
        self.assertEqual(sorted(out), ['ok', 'short'], out)
        batch.refresh_from_db()
        self.assertEqual(batch.quantity, 0)
        self.assertEqual(MedicineStockLog.objects.filter(batch=batch).count(), 1)
        self.assertEqual(PharmacyBillMedicineItem.objects.filter(batch=batch, is_dispensed=True).count(), 1)
