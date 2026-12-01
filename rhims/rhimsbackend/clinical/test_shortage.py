"""D16 — one stock-shortage flag per item per branch; pharmacist alerted; resolves when stock is added."""
from datetime import timedelta

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from administration.models import AuditLog
from clinical import shortage
from clinical.models import ShortageStatus, StockShortageFlag
from clinical.test_support import add_batch, make_branch, make_medicine
from clinical.tests import ALL_CHECKS, Base, client
from doctor.stay_test_support import make_staff
from pharmacist.test_supplies_pricing import make_batch, make_item


class MedicineShortageTests(Base):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.empty = make_medicine(self.w.branch, 'Ceftriaxone')           # no stock at all
        self.ph = client(self.w.pharm)

    def order(self, med=None):
        return self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'MEDICINE', 'medicine': (med or self.empty).pk,
                                                       'dose_quantity': '1', 'frequency': 'STAT'}, format='json')

    def test_doctor_ordering_an_out_of_stock_medicine_raises_one_flag(self):
        self.assertIn('out_of_stock', self.order().data['warnings'])
        f = StockShortageFlag.objects.get()
        self.assertEqual((f.item_name, f.status, f.times_requested, f.first_raised_by), ('Ceftriaxone', 'OPEN', 1, self.w.doc_user))
        self.assertTrue(AuditLog.objects.filter(module='Clinical', description__contains='Stock shortage: Ceftriaxone').exists())

    def test_more_requests_raise_the_count_not_the_number_of_flags(self):
        self.order(); self.order(); self.order()
        f = StockShortageFlag.objects.get()
        self.assertEqual(f.times_requested, 3)

    def test_nurse_blocked_by_the_shortage_counts_too_and_dose_is_not_given(self):
        t = self.first_task(self.order().data['order_id'])
        r = self.complete(t.pk)
        self.assertEqual((r.status_code, r.data['code']), (409, 'out_of_stock'))
        self.assertEqual(StockShortageFlag.objects.get().times_requested, 2)       # doctor + nurse, still ONE flag
        t.refresh_from_db()
        self.assertEqual(t.status, 'PENDING')

    def test_tell_the_pharmacy_button(self):
        r = self.nur.post('/api/nurse/shortages/raise/', {'kind': 'MEDICINE', 'item_id': self.empty.pk, 'note': 'ward 2 needs it'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual((r.data['item_name'], r.data['times_requested']), ('Ceftriaxone', 1))
        r = self.nur.post('/api/nurse/shortages/raise/', {'kind': 'MEDICINE', 'item_id': self.empty.pk}, format='json')
        self.assertEqual(r.data['times_requested'], 2)
        self.assertEqual(StockShortageFlag.objects.count(), 1)

    def test_cannot_report_an_item_that_is_available(self):
        r = self.nur.post('/api/nurse/shortages/raise/', {'kind': 'MEDICINE', 'item_id': self.w.med.pk}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (409, 'available'))
        self.assertFalse(StockShortageFlag.objects.exists())

    def test_validation_and_scoping(self):
        for bad in ({}, {'kind': 'X', 'item_id': 1}, {'kind': 'MEDICINE', 'item_id': 'abc'}, {'kind': 'MEDICINE', 'item_id': 999999}):
            self.assertIn(self.nur.post('/api/nurse/shortages/raise/', bad, format='json').status_code, (400, 404), bad)
        other, _ = make_staff(make_branch('KOL'), 'Nurse')
        r = client(other).post('/api/nurse/shortages/raise/', {'kind': 'MEDICINE', 'item_id': self.empty.pk}, format='json')
        self.assertEqual(r.status_code, 404)
        rec, _ = make_staff(self.w.branch, 'Receptionist')
        self.assertEqual(client(rec).post('/api/nurse/shortages/raise/', {'kind': 'MEDICINE', 'item_id': self.empty.pk}, format='json').status_code, 403)

    def test_pharmacist_is_alerted_while_open_and_sees_it_in_the_list(self):
        self.order()
        alerts = self.ph.get('/api/clinical/alerts/').data['alerts']
        a = [x for x in alerts if x['type'] == 'STOCK_SHORTAGE']
        self.assertEqual(len(a), 1)
        self.assertIn('Ceftriaxone', a[0]['message'])
        rows = self.ph.get('/api/clinical/shortages/').data
        self.assertEqual((rows['count'], rows['results'][0]['item_name']), (1, 'Ceftriaxone'))
        self.assertEqual(client(self.w.manager).get('/api/clinical/shortages/').data['count'], 1)

    def test_only_pharmacy_roles_can_read_the_list_and_branches_are_separate(self):
        self.order()
        for who in (self.w.nurse, self.w.doc_user):
            self.assertEqual(client(who).get('/api/clinical/shortages/').status_code, 403)
        other, _ = make_staff(make_branch('KOL'), 'Pharmacist')
        self.assertEqual(client(other).get('/api/clinical/shortages/').data['count'], 0)
        self.assertEqual([a for a in client(other).get('/api/clinical/alerts/').data['alerts'] if a['type'] == 'STOCK_SHORTAGE'], [])

    def test_adding_stock_resolves_the_flag_and_alert(self):
        self.order()
        add_batch(self.empty, 20)
        f = StockShortageFlag.objects.get()
        self.assertEqual((f.status, f.resolved_note), ('RESOLVED', 'Stock added'))
        self.assertIsNotNone(f.resolved_at)
        self.assertEqual([a for a in self.ph.get('/api/clinical/alerts/').data['alerts'] if a['type'] == 'STOCK_SHORTAGE'], [])
        self.assertEqual(self.ph.get('/api/clinical/shortages/').data['count'], 0)
        self.assertEqual(self.ph.get('/api/clinical/shortages/', {'status': 'RESOLVED'}).data['count'], 1)
        self.assertTrue(AuditLog.objects.filter(description__contains='Stock shortage resolved').exists())

    def test_stock_that_is_not_usable_does_not_resolve_it(self):
        self.order()
        add_batch(self.empty, 20, status='PENDING_APPROVAL')
        add_batch(self.empty, 20, days_to_expiry=-1)
        add_batch(self.empty, 20, allocated=20)
        self.assertEqual(StockShortageFlag.objects.get().status, 'OPEN')

    def test_the_item_becomes_giveable_after_stock_arrives(self):
        t = self.first_task(self.order().data['order_id'])
        add_batch(self.empty, 5)
        self.assertEqual(self.complete(t.pk).status_code, 200)

    def test_a_new_shortage_after_resolution_opens_a_fresh_flag(self):
        self.order()
        b = add_batch(self.empty, 1)
        self.assertEqual(StockShortageFlag.objects.get().status, 'RESOLVED')
        type(b).objects.filter(pk=b.pk).update(quantity=0)
        self.order()
        self.assertEqual(StockShortageFlag.objects.count(), 2)
        self.assertEqual(StockShortageFlag.objects.filter(status='OPEN').count(), 1)

    def test_helper_is_idempotent_and_returns_the_existing_flag(self):
        f1, created1 = shortage.raise_shortage('MEDICINE', self.empty, self.w.nurse, 'a')
        f2, created2 = shortage.raise_shortage('MEDICINE', self.empty, self.w.nurse2, 'b')
        self.assertEqual((f1.pk, created1, created2, f2.times_requested), (f2.pk, True, False, 2))
        self.assertEqual(f2.last_raised_by, self.w.nurse2)
        self.assertEqual(f2.first_raised_by, self.w.nurse)

    def test_closing_a_flag_frees_its_key(self):
        f, _ = shortage.raise_shortage('MEDICINE', self.empty, self.w.nurse)
        self.assertIsNotNone(f.open_key)
        add_batch(self.empty, 3)
        f.refresh_from_db()
        self.assertIsNone(f.open_key)


class SafetyOfTheHookTests(Base):
    """The hook sits inside the pharmacy's existing stock saves: it must be cheap and must never break them or an order."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.med = make_medicine(self.w.branch, 'Ondansetron')

    def test_a_failure_in_shortage_bookkeeping_never_breaks_a_stock_save(self):
        from unittest import mock
        self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'MEDICINE', 'medicine': self.med.pk,
                                                'dose_quantity': '1', 'frequency': 'STAT'}, format='json')
        with mock.patch('clinical.shortage.resolve_if_available', side_effect=RuntimeError('boom')):
            b = add_batch(self.med, 10)                              # the stock save must still succeed
            b.quantity -= 1
            b.save(update_fields=['quantity'])                       # …as must the pharmacy's own deduction path
        b.refresh_from_db()
        self.assertEqual(b.quantity, 9)

    def test_without_an_open_flag_the_hook_costs_one_plain_query(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        b = add_batch(self.med, 10)
        with CaptureQueriesContext(connection) as ctx:
            b.quantity -= 1
            b.save(update_fields=['quantity'])
        flag_queries = [q['sql'] for q in ctx.captured_queries if 'clinical_stockshortageflag' in q['sql']]
        self.assertEqual(len(flag_queries), 1)
        self.assertNotIn('FOR UPDATE', flag_queries[0].upper())

    def test_an_order_is_never_refused_because_the_flag_could_not_be_recorded(self):
        from unittest import mock
        with mock.patch('clinical.shortage.raise_shortage', side_effect=RuntimeError('boom')):
            r = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'MEDICINE', 'medicine': self.med.pk,
                                                        'dose_quantity': '1', 'frequency': 'STAT'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertIn('out_of_stock', r.data['warnings'])

    def test_a_nurse_still_gets_the_clear_out_of_stock_message_if_the_flag_fails(self):
        from unittest import mock
        t = self.first_task(self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'MEDICINE', 'medicine': self.med.pk,
                                                                    'dose_quantity': '1', 'frequency': 'STAT'}, format='json').data['order_id'])
        with mock.patch('clinical.shortage.raise_shortage', side_effect=RuntimeError('boom')):
            r = self.complete(t.pk)
        self.assertEqual((r.status_code, r.data['code']), (409, 'out_of_stock'))

    def test_resolving_an_existing_flag_still_works_through_the_hook(self):
        self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'MEDICINE', 'medicine': self.med.pk,
                                                'dose_quantity': '1', 'frequency': 'STAT'}, format='json')
        add_batch(self.med, 5)
        self.assertEqual(StockShortageFlag.objects.get().status, 'RESOLVED')


# These tests exercise the OLD one-step add-stock endpoint's own validation; it is closed by default now
# (stock enters through Stock Bills), so they run with the emergency switch on.
@override_settings(PHARMACY_REQUIRE_STOCK_BILLS=False)
class SupplyShortageTests(Base):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.item = make_item(self.w.branch, 'Cannula')
        self.ph = client(self.w.pharm)

    def raise_it(self, who=None):
        return (who or self.nur).post('/api/nurse/shortages/raise/', {'kind': 'SUPPLY', 'item_id': self.item.pk}, format='json')

    def test_out_of_stock_supply_can_be_reported_once_and_counts_up(self):
        self.assertEqual(self.raise_it().status_code, 201)
        self.assertEqual(self.raise_it().data['times_requested'], 2)
        self.assertEqual(StockShortageFlag.objects.count(), 1)

    def test_old_unpriced_stock_is_still_a_shortage_for_the_nurse_and_resolves_when_priced(self):
        b = make_batch(self.item, 10, cost='5', mrp=None, pending=True)
        self.assertEqual(self.raise_it().status_code, 201)                      # nurse cannot use unpriced stock
        self.ph.post(f'/api/pharmacist/supplies/batches/{b.pk}/price/', {'mrp': '9'}, format='json')
        self.assertEqual(StockShortageFlag.objects.get().status, 'RESOLVED')

    def test_non_billable_supply_with_stock_is_not_a_shortage(self):
        item = make_item(self.w.branch, 'Gloves', billable=False)
        make_batch(item, 10, cost='2', mrp=None, pending=True)
        r = self.nur.post('/api/nurse/shortages/raise/', {'kind': 'SUPPLY', 'item_id': item.pk}, format='json')
        self.assertEqual(r.status_code, 409)

    def test_receiving_priced_stock_resolves(self):
        self.raise_it()
        self.ph.post(f'/api/pharmacist/supplies/items/{self.item.pk}/add-stock/', self.stock_body(), format='json')
        self.assertEqual(StockShortageFlag.objects.get().status, 'RESOLVED')

    def stock_body(self):
        return {'batch_number': 'LOT-9', 'quantity': 20, 'unit_cost': '10.00', 'mrp': '15.00', 'gst_percentage': '12',
                'supplier_name': 'Acme', 'supplier_contact': '9999999999', 'invoice_number': 'INV-9',
                'purchase_date': str(timezone.localdate()), 'expiry_date': str(timezone.localdate() + timedelta(days=300))}

    def test_medicine_and_supply_flags_are_separate(self):
        m = make_medicine(self.w.branch, 'Empty')
        self.raise_it()
        self.nur.post('/api/nurse/shortages/raise/', {'kind': 'MEDICINE', 'item_id': m.pk}, format='json')
        self.assertEqual(StockShortageFlag.objects.filter(status='OPEN').count(), 2)
