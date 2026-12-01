"""Stage 3 follow-ups: billable review screen, 'no cost recorded' filter."""
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from administration.models import AuditLog
from clinical.test_support import make_branch
from doctor.stay_test_support import make_staff
from pharmacist.models import SupplyBatch
from pharmacist.test_supplies_pricing import Base, make_batch, make_item


class BillableReviewTests(Base):
    def setUp(self):
        super().setUp()
        self.gloves = make_item(self.branch, 'Gloves', category='PPE')
        self.mop = make_item(self.branch, 'Floor cleaner', category='HOUSEKEEPING')
        self.cannula = make_item(self.branch, 'Cannula', category='INJECTION')
        self.done = make_item(self.branch, 'Priced already', category='INJECTION')
        for it in (self.gloves, self.mop, self.cannula):
            make_batch(it, 10, cost='2', mrp=None, pending=True)
        make_batch(self.done, 10, cost='2', mrp='5')

    def review(self, **params):
        r = self.ph.get('/api/pharmacist/supplies/billable-review/', params)
        self.assertEqual(r.status_code, 200, r.data)
        return {x['name']: x for x in r.data['results']}

    def test_lists_billable_items_with_unpriced_stock_and_suggests_housekeeping_and_ppe(self):
        rows = self.review()
        self.assertEqual(set(rows), {'Gloves', 'Floor cleaner', 'Cannula'})
        self.assertTrue(rows['Gloves']['suggest_non_billable'] and rows['Floor cleaner']['suggest_non_billable'])
        self.assertFalse(rows['Cannula']['suggest_non_billable'])
        self.assertEqual(rows['Cannula']['pending_batches'], 1)

    def test_all_option_lists_every_active_billable_item(self):
        self.assertIn('Priced already', self.review(all=1))

    def test_suggestion_changes_nothing(self):
        self.review()
        self.assertTrue(all(i.is_billable for i in type(self.gloves).objects.all()))

    def test_confirming_marks_items_non_billable_and_audits_each(self):
        r = self.ph.post('/api/pharmacist/supplies/items/bulk-billable/',
                         {'item_ids': [self.gloves.pk, self.mop.pk], 'is_billable': False}, format='json')
        self.assertEqual((r.status_code, r.data['changed']), (200, 2), r.data)
        self.gloves.refresh_from_db(); self.mop.refresh_from_db()
        self.assertFalse(self.gloves.is_billable or self.mop.is_billable)
        self.assertEqual(AuditLog.objects.filter(description__contains='review screen').count(), 2)
        self.assertEqual(set(self.review()), {'Cannula'})                      # the list shrinks to what is really sold
        self.assertEqual(self.ph.get('/api/pharmacist/supplies/price-pending/').data['count'], 1)

    def test_non_billable_items_become_usable_by_nurses_without_a_price(self):
        self.ph.post('/api/pharmacist/supplies/items/bulk-billable/', {'item_ids': [self.gloves.pk], 'is_billable': False}, format='json')
        names = {x['name']: x for x in self.nur.get('/api/nurse/supplies/').data['results']}
        self.assertEqual(names['Gloves']['available_quantity'], 10)
        self.assertTrue(names['Cannula']['out_of_stock'])

    def test_marking_billable_again_flags_unpriced_stock(self):
        self.ph.post('/api/pharmacist/supplies/items/bulk-billable/', {'item_ids': [self.gloves.pk], 'is_billable': False}, format='json')
        SupplyBatch.objects.filter(supply_item=self.gloves).update(price_pending=False)
        r = self.ph.post('/api/pharmacist/supplies/items/bulk-billable/', {'item_ids': [self.gloves.pk], 'is_billable': True}, format='json')
        self.assertEqual(r.data['changed'], 1)
        self.assertTrue(SupplyBatch.objects.get(supply_item=self.gloves).price_pending)

    def test_unchanged_items_are_counted_not_rewritten(self):
        r = self.ph.post('/api/pharmacist/supplies/items/bulk-billable/', {'item_ids': [self.cannula.pk], 'is_billable': True}, format='json')
        self.assertEqual((r.data['changed'], r.data['unchanged']), (0, 1))
        self.assertFalse(AuditLog.objects.filter(description__contains='review screen').exists())

    def test_all_or_nothing_and_validation(self):
        r = self.ph.post('/api/pharmacist/supplies/items/bulk-billable/', {'item_ids': [self.gloves.pk, 999999], 'is_billable': False}, format='json')
        self.assertEqual(r.status_code, 400)
        self.gloves.refresh_from_db()
        self.assertTrue(self.gloves.is_billable)
        for bad in ({}, {'item_ids': [], 'is_billable': False}, {'item_ids': ['x'], 'is_billable': False}, {'item_ids': [self.gloves.pk]},
                    {'item_ids': [self.gloves.pk], 'is_billable': 'no'}):
            self.assertEqual(self.ph.post('/api/pharmacist/supplies/items/bulk-billable/', bad, format='json').status_code, 400, bad)

    def test_permissions_and_branch_scope(self):
        body = {'item_ids': [self.gloves.pk], 'is_billable': False}
        for who in (self.nurse, self.doctor):
            c = APIClient(); c.force_authenticate(who)
            self.assertEqual(c.post('/api/pharmacist/supplies/items/bulk-billable/', body, format='json').status_code, 403)
            self.assertEqual(c.get('/api/pharmacist/supplies/billable-review/').status_code, 403)
        other, _ = make_staff(make_branch('KOL'), 'Pharmacist')
        c = APIClient(); c.force_authenticate(other)
        self.assertEqual(c.post('/api/pharmacist/supplies/items/bulk-billable/', body, format='json').status_code, 400)
        self.assertEqual(c.get('/api/pharmacist/supplies/billable-review/').data['count'], 0)


class NoCostFilterTests(Base):
    def setUp(self):
        super().setUp()
        item = make_item(self.branch, 'Mixed')
        self.has_cost = make_batch(item, 5, cost='4', mrp=None, pending=True)
        self.no_cost = make_batch(item, 5, cost='0', mrp=None, pending=True)
        from manager.models import Dealer
        self.dealer = Dealer.objects.create(branch=self.branch, name='D1')
        self.locked = make_batch(item, 5, cost='0', mrp=None, pending=True, dealer=self.dealer, status='PENDING_APPROVAL')

    def test_filter_and_count(self):
        d = self.ph.get('/api/pharmacist/supplies/price-pending/').data
        self.assertEqual((d['count'], d['no_cost_count']), (3, 2))
        f = self.ph.get('/api/pharmacist/supplies/price-pending/', {'no_cost': 1}).data
        self.assertEqual({r['batch_id'] for r in f['results']}, {self.no_cost.pk, self.locked.pk})

    def test_rows_say_whether_the_cost_can_be_entered_here(self):
        rows = {r['batch_id']: r for r in self.ph.get('/api/pharmacist/supplies/price-pending/', {'no_cost': 1}).data['results']}
        self.assertTrue(rows[self.no_cost.pk]['cost_editable'] and not rows[self.no_cost.pk]['cost_locked_dealer'])
        self.assertTrue(rows[self.locked.pk]['cost_locked_dealer'] and not rows[self.locked.pk]['cost_editable'])
