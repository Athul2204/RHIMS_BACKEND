"""
The doctor prescribes a MEDICINE and a quantity, never a batch. At billing, one batch may hold fewer than the quantity, so
the rest must come from the next batch (14 prescribed, batch A has 7 -> 7 from A and 7 from B).
"""
from rest_framework.test import APIClient

from clinical.test_support import add_batch
from pharmacist.models import MedicineBatch, PharmacyBill
from pharmacist.test_task4_queue import QueueBase


class SplitBatchTests(QueueBase):
    def setUp(self):
        super().setUp()
        self.rx_obj = self.rx(self.consult())
        self.item = self.rx_obj.items.first()
        self.item.quantity = 14
        self.item.save(update_fields=['quantity'])
        self.bill_obj = self.bill(self.rx_obj, "DRAFT")
        self.url = f"/api/pharmacist/bills/{self.bill_obj.pk}/add-medicine/"

    def lines(self):
        return [(l.batch_id, l.quantity) for l in self.bill_obj.medicine_items.order_by('item_id')]

    def test_auto_split_takes_oldest_expiry_first_and_covers_the_balance(self):
        newer = add_batch(self.med, quantity=20, days_to_expiry=400)
        older = add_batch(self.med, quantity=7, days_to_expiry=100)
        r = self.api.post(self.url, {'medicine_id': self.med.pk, 'quantity': 14,
                                     'prescription_item_id': self.item.pk}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(self.lines(), [(older.pk, 7), (newer.pk, 7)])
        self.assertTrue(all(l.prescription_item_id == self.item.pk for l in self.bill_obj.medicine_items.all()))
        self.bill_obj.refresh_from_db()
        self.assertEqual(self.bill_obj.subtotal, 28)                      # 14 x MRP 2
        self.assertEqual(len(r.data['items']), 2)

    def test_not_enough_total_stock_adds_nothing(self):
        add_batch(self.med, quantity=7); add_batch(self.med, quantity=5)
        r = self.api.post(self.url, {'medicine_id': self.med.pk, 'quantity': 14}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data['available_stock'], 12)
        self.assertEqual(self.lines(), [])

    def test_reserved_and_expired_stock_is_not_used(self):
        reserved = add_batch(self.med, quantity=10, allocated=6, days_to_expiry=50)   # only 4 usable
        add_batch(self.med, quantity=50, days_to_expiry=-5)                           # expired
        ok = add_batch(self.med, quantity=20, days_to_expiry=300)
        r = self.api.post(self.url, {'medicine_id': self.med.pk, 'quantity': 14}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(self.lines(), [(reserved.pk, 4), (ok.pk, 10)])

    def test_pharmacist_chosen_split(self):
        a = add_batch(self.med, quantity=7, days_to_expiry=100)
        b = add_batch(self.med, quantity=30, days_to_expiry=400)
        r = self.api.post(self.url, {'allocations': [{'batch_id': b.pk, 'quantity': 9}, {'batch_id': a.pk, 'quantity': 5}],
                                     'prescription_item_id': self.item.pk}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(sorted(self.lines()), sorted([(a.pk, 5), (b.pk, 9)]))

    def test_chosen_split_cannot_oversell_a_batch(self):
        a = add_batch(self.med, quantity=7)
        r = self.api.post(self.url, {'allocations': [{'batch_id': a.pk, 'quantity': 8}]}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.lines(), [])

    def test_second_add_cannot_reuse_stock_already_on_this_bill(self):
        a = add_batch(self.med, quantity=10)
        self.assertEqual(self.api.post(self.url, {'medicine_id': self.med.pk, 'quantity': 8}, format='json').status_code, 201)
        r = self.api.post(self.url, {'medicine_id': self.med.pk, 'quantity': 5}, format='json')
        self.assertEqual(r.status_code, 400)                  # only 2 left for this bill
        self.assertEqual(r.data['available_stock'], 2)

    def test_old_single_batch_call_still_works(self):
        a = add_batch(self.med, quantity=10)
        r = self.api.post(self.url, {'batch_id': a.pk, 'quantity': 3}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(self.lines(), [(a.pk, 3)])

    def test_must_choose_exactly_one_mode(self):
        a = add_batch(self.med, quantity=10)
        r = self.api.post(self.url, {'batch_id': a.pk, 'medicine_id': self.med.pk, 'quantity': 3}, format='json')
        self.assertEqual(r.status_code, 400)

    def test_prescription_fetch_offers_every_batch_with_stock(self):
        """Batch A (7) alone cannot cover 14, but it is still offered — and the total tells the pharmacist if it is enough."""
        a = add_batch(self.med, quantity=7, days_to_expiry=100)
        b = add_batch(self.med, quantity=7, days_to_expiry=300)
        r = self.api.get(f"/api/pharmacist/prescriptions/{self.rx_obj.pk}/medicines/")
        self.assertEqual(r.status_code, 200, r.data)
        m = r.data['medicines'][0]
        self.assertEqual([x['batch_id'] for x in m['available_batches']], [a.pk, b.pk])       # oldest expiry first
        self.assertTrue(all(x['is_available'] for x in m['available_batches']))
        self.assertEqual((m['total_available'], m['stock_sufficient'], m['shortfall']), (14, True, 0))
        self.assertTrue(m['has_available_batches'])

    def test_paying_deducts_each_batch_by_its_own_line(self):
        a = add_batch(self.med, quantity=7, days_to_expiry=100)
        b = add_batch(self.med, quantity=20, days_to_expiry=400)
        self.assertEqual(self.api.post(self.url, {'medicine_id': self.med.pk, 'quantity': 14}, format='json').status_code, 201)
        base = f"/api/pharmacist/bills/{self.bill_obj.pk}"
        for step, body in (("transition-open", {}), ("complete", {}),
                           ("mark-paid", {"payment_method": "CASH"})):
            r = self.api.post(f"{base}/{step}/", body, format='json')
            self.assertIn(r.status_code, (200, 201), (step, r.data))
        self.assertEqual(MedicineBatch.objects.get(pk=a.pk).quantity, 0)       # 7 - 7
        self.assertEqual(MedicineBatch.objects.get(pk=b.pk).quantity, 13)      # 20 - 7
