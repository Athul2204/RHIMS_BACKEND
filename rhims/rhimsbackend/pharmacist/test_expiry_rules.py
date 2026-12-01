"""Expired medicine can never be sold — in ANY workflow (billing, auto-add, edits, payment, nurse give-now, availability)."""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from clinical.availability import medicine_availability
from clinical.test_support import add_batch
from pharmacist import deduction
from pharmacist.models import MedicineBatch
from pharmacist.test_task4_queue import QueueBase


class ExpiryEverywhereTests(QueueBase):
    def setUp(self):
        super().setUp()
        self.rx_obj = self.rx(self.consult())
        self.item = self.rx_obj.items.first()
        self.item.quantity = 14
        self.item.save(update_fields=['quantity'])
        self.bill_obj = self.bill(self.rx_obj, "DRAFT")
        self.add_url = f"/api/pharmacist/bills/{self.bill_obj.pk}/add-medicine/"

    def lines(self):
        return [(l.batch_id, l.quantity) for l in self.bill_obj.medicine_items.order_by('item_id')]

    # 1. billing — adding
    def test_expired_and_expiring_today_batches_are_refused(self):
        gone = add_batch(self.med, quantity=50, days_to_expiry=-1)
        today = add_batch(self.med, quantity=50, days_to_expiry=0)
        for b in (gone, today):
            r = self.api.post(self.add_url, {'batch_id': b.pk, 'quantity': 1}, format='json')
            self.assertEqual(r.status_code, 400, (b.expiry_date, r.data))
        r = self.api.post(self.add_url, {'allocations': [{'batch_id': gone.pk, 'quantity': 1}]}, format='json')
        self.assertEqual(r.status_code, 400)
        r = self.api.post(self.add_url, {'medicine_id': self.med.pk, 'quantity': 1}, format='json')
        self.assertEqual(r.status_code, 400)                                   # nothing sellable at all
        self.assertEqual(self.lines(), [])

    # 2. "create bill + add every prescribed medicine"
    def test_create_bill_auto_add_skips_expired_and_splits_the_rest(self):
        add_batch(self.med, quantity=100, days_to_expiry=-3)                   # expired: must not be used
        a = add_batch(self.med, quantity=7, days_to_expiry=60)
        b = add_batch(self.med, quantity=20, days_to_expiry=300)
        rx2 = self.rx(self.consult())
        it = rx2.items.first(); it.dose_quantity = 2; it.duration_days = 7; it.save()      # 2 x OD x 7 days = 14
        self.assertEqual(it.quantity, 14)
        r = self.api.post('/api/pharmacist/bills/create/', {'patient_type': 'registered', 'prescription_id': rx2.pk,
                                                            'auto_add_medicines': True}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        got = sorted((m['batch_number'], m['quantity']) for m in r.data['auto_add_result']['added_medicines'])
        self.assertEqual(got, sorted([(a.batch_number, 7), (b.batch_number, 7)]))
        self.assertEqual(r.data['auto_add_result']['failed_count'], 0)

    # 3. editing a line
    def test_quantity_edit_on_a_batch_that_has_since_expired_is_refused(self):
        b = add_batch(self.med, quantity=50, days_to_expiry=30)
        self.api.post(self.add_url, {'batch_id': b.pk, 'quantity': 2}, format='json')
        MedicineBatch.objects.filter(pk=b.pk).update(expiry_date=timezone.localdate() - timedelta(days=1))
        line = self.bill_obj.medicine_items.first()
        r = self.api.patch(f"/api/pharmacist/bills/{self.bill_obj.pk}/medicine-items/{line.pk}/", {'quantity': 3}, format='json')
        self.assertEqual(r.status_code, 400, r.data)
        self.assertIn('expired', r.data['error'])

    # 4. payment: valid when added, expired by the time it is paid
    def test_paying_a_bill_whose_batch_expired_is_blocked_and_nothing_is_deducted(self):
        b = add_batch(self.med, quantity=50, days_to_expiry=30)
        self.assertEqual(self.api.post(self.add_url, {'batch_id': b.pk, 'quantity': 4}, format='json').status_code, 201)
        MedicineBatch.objects.filter(pk=b.pk).update(expiry_date=timezone.localdate() - timedelta(days=1))
        base = f"/api/pharmacist/bills/{self.bill_obj.pk}"
        paid = None
        for step, body in (("transition-open", {}), ("complete", {}), ("mark-paid", {"payment_method": "CASH"})):
            r = self.api.post(f"{base}/{step}/", body, format='json')
            if step == "mark-paid":
                paid = r
        self.assertEqual(paid.status_code, 400, paid.data)
        self.assertIn('expired', str(paid.data).lower())
        self.assertEqual(MedicineBatch.objects.get(pk=b.pk).quantity, 50)       # untouched

    # 5. nurse give-now / treatment orders and every other stock deduction
    def test_nurse_deduction_never_takes_expired_stock(self):
        add_batch(self.med, quantity=50, days_to_expiry=0)                     # expires today = expired
        with transaction.atomic():
            with self.assertRaises(deduction.StockShortage):
                deduction.deduct_stock(deduction.MEDICINE, self.med, 1, branch_id=self.med.branch_id)

    # 6. availability shown to doctors / nurses
    def test_availability_ignores_expired_and_expiring_today(self):
        add_batch(self.med, quantity=50, days_to_expiry=0)
        add_batch(self.med, quantity=50, days_to_expiry=-10)
        ok = add_batch(self.med, quantity=5, days_to_expiry=10)
        self.assertEqual(medicine_availability([self.med.pk])[self.med.pk]['available_quantity'], 5)
