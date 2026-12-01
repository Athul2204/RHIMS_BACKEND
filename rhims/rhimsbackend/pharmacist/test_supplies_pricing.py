"""Stage 3 tests — supply pricing (cost/MOP, MRP, GST, billable), billing mode, procedure GST."""
import importlib
import json
from datetime import timedelta

from django.apps import apps as django_apps
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from administration.models import AuditLog, Procedure
from clinical.availability import supply_availability
from clinical.test_support import make_branch, make_medicine
from doctor.stay_test_support import make_staff
from pharmacist.models import (
    BillingModeChoices, Medicine, MedicineTypeChoices, SupplyBatch, SupplyItem, SupplyReturn, SupplyUsageLog,
    default_billing_mode,
)

MONEY_WORDS = ('price', 'mrp', 'mop', 'cost', 'fee', 'amount', 'charge', 'total', 'balance', 'gst', 'bill', 'value')
_n = {'i': 0}


def client(user):
    c = APIClient()
    c.force_authenticate(user)
    return c


def keys(o):
    if isinstance(o, dict):
        for k, v in o.items():
            yield k
            yield from keys(v)
    elif isinstance(o, list):
        for i in o:
            yield from keys(i)


def make_item(branch, name=None, billable=True, category='PPE', active=True):
    _n['i'] += 1
    return SupplyItem.objects.create(branch=branch, name=name or f"Item{_n['i']}", category=category, unit='PIECES',
                                     is_billable=billable, is_active=active)


def make_batch(item, qty=50, cost='10.00', mrp=None, gst='0', pending=False, status='ACTIVE', days=365, dealer=None):
    _n['i'] += 1
    return SupplyBatch.objects.create(
        supply_item=item, batch_number=f"B{_n['i']}", quantity=qty, original_quantity=qty, unit_cost=cost, mrp=mrp,
        gst_percentage=gst, price_pending=pending, status=status, dealer=dealer,
        purchase_date=timezone.localdate(), expiry_date=timezone.localdate() + timedelta(days=days))


# These tests exercise the OLD one-step add-stock endpoint's own validation; it is closed by default now
# (stock enters through Stock Bills), so they run with the emergency switch on.
@override_settings(PHARMACY_REQUIRE_STOCK_BILLS=False)
class Base(TestCase):
    def setUp(self):
        cache.clear()
        self.branch = make_branch('TVM')
        self.pharm, _ = make_staff(self.branch, 'Pharmacist')
        self.ph = client(self.pharm)
        self.nurse, _ = make_staff(self.branch, 'Nurse')
        self.nur = client(self.nurse)
        self.doctor, _ = make_staff(self.branch, 'Doctor')
        self.admin, _ = make_staff(self.branch, 'Admin')

    def stock_body(self, **over):
        body = {'batch_number': 'LOT-1', 'quantity': 20, 'unit_cost': '10.00', 'mrp': '15.00', 'gst_percentage': '12',
                'supplier_name': 'Acme', 'supplier_contact': '9999999999', 'invoice_number': 'INV-1',
                'purchase_date': str(timezone.localdate()), 'expiry_date': str(timezone.localdate() + timedelta(days=300))}
        body.update(over)
        return body

    def add_stock(self, item, **over):
        return self.ph.post(f'/api/pharmacist/supplies/items/{item.pk}/add-stock/', self.stock_body(**over), format='json')


# ───────────────────────── model rules ─────────────────────────

class BatchModelTests(Base):
    def test_cost_cannot_exceed_mrp(self):
        item = make_item(self.branch)
        with self.assertRaises(ValidationError):
            make_batch(item, cost='20.00', mrp='15.00')

    def test_mrp_must_be_positive_and_gst_in_range(self):
        item = make_item(self.branch)
        with self.assertRaises(ValidationError):
            make_batch(item, cost='0', mrp='0')
        with self.assertRaises(ValidationError):
            make_batch(item, cost='5', mrp='10', gst='150')

    def test_equal_cost_and_mrp_is_allowed_and_priced(self):
        b = make_batch(make_item(self.branch), cost='10', mrp='10')
        self.assertTrue(b.is_priced)

    def test_legacy_batch_without_mrp_still_saves_and_deducts(self):
        b = make_batch(make_item(self.branch), cost='10', mrp=None, pending=True)
        b.quantity -= 5
        b.save(update_fields=['quantity'])                       # what the existing use/return flows do
        b.refresh_from_db()
        self.assertEqual((b.quantity, b.is_priced), (45, False))

    def test_cost_is_labelled_as_the_cost_price(self):
        self.assertIn('COST', SupplyBatch._meta.get_field('unit_cost').help_text)


# ───────────────────────── backfill ─────────────────────────

class BackfillTests(Base):
    def test_existing_batches_become_price_pending_and_priced_ones_are_left(self):
        item = make_item(self.branch)
        old1, old2 = make_batch(item, cost='5', mrp=None), make_batch(item, cost='7', mrp=None)
        priced = make_batch(item, cost='5', mrp='9')
        mig = importlib.import_module('pharmacist.migrations.0005_stage3_backfill')
        mig.forwards(django_apps, None)
        for b in (old1, old2, priced):
            b.refresh_from_db()
        self.assertTrue(old1.price_pending and old2.price_pending)
        self.assertFalse(priced.price_pending)
        mig.forwards(django_apps, None)                          # idempotent
        old1.refresh_from_db()
        self.assertTrue(old1.price_pending)

    def test_backfill_gives_every_medicine_a_billing_mode_without_overwriting_choices(self):
        syrup = make_medicine(self.branch, 'Cough Syrup', 'SYRUP')
        tab = make_medicine(self.branch, 'Tab', 'TABLET')
        chosen = make_medicine(self.branch, 'Chosen', 'SYRUP')
        Medicine.objects.filter(pk__in=[syrup.pk, tab.pk]).update(billing_mode='')
        Medicine.objects.filter(pk=chosen.pk).update(billing_mode='PER_UNIT')   # pharmacist's own choice
        importlib.import_module('pharmacist.migrations.0005_stage3_backfill').forwards(django_apps, None)
        for m in (syrup, tab, chosen):
            m.refresh_from_db()
        self.assertEqual((syrup.billing_mode, tab.billing_mode, chosen.billing_mode), ('WHOLE_CONTAINER', 'PER_UNIT', 'PER_UNIT'))


# ───────────────────────── add stock (decision 2) ─────────────────────────

class AddStockTests(Base):
    def test_billable_item_needs_both_cost_and_mrp(self):
        item = make_item(self.branch)
        cases = {'mrp': {'mrp': None}, 'mrp ': {'mrp': '0'}, 'unit_cost': {'unit_cost': '0'}}
        for field, over in cases.items():
            r = self.add_stock(item, **over)
            self.assertEqual(r.status_code, 400, (field, r.data))
        r = self.ph.post(f'/api/pharmacist/supplies/items/{item.pk}/add-stock/',
                         {k: v for k, v in self.stock_body().items() if k != 'mrp'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertFalse(SupplyBatch.objects.exists())

    def test_cost_cannot_exceed_mrp_at_receipt(self):
        r = self.add_stock(make_item(self.branch), unit_cost='20.00', mrp='15.00')
        self.assertEqual(r.status_code, 400)

    def test_gst_range_checked(self):
        self.assertEqual(self.add_stock(make_item(self.branch), gst_percentage='101').status_code, 400)

    def test_priced_stock_is_saved_not_price_pending_and_audited(self):
        item = make_item(self.branch)
        r = self.add_stock(item)
        self.assertEqual(r.status_code, 201, r.data)
        b = SupplyBatch.objects.get()
        self.assertEqual((b.unit_cost, b.mrp, b.gst_percentage, b.price_pending, b.status), (10, 15, 12, False, 'ACTIVE'))
        self.assertEqual((r.data['batch']['mrp'], r.data['batch']['is_priced']), ('15.00', True))
        self.assertTrue(AuditLog.objects.filter(module='Pharmacy', action='CREATE', description__contains='received').exists())

    def test_non_billable_item_needs_no_mrp(self):
        item = make_item(self.branch, billable=False)
        body = {k: v for k, v in self.stock_body(unit_cost='3.00').items() if k not in ('mrp', 'gst_percentage')}
        r = self.ph.post(f'/api/pharmacist/supplies/items/{item.pk}/add-stock/', body, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertIsNone(SupplyBatch.objects.get().mrp)

    def test_billable_flag_can_change_with_the_stock_and_is_audited(self):
        item = make_item(self.branch)
        body = {k: v for k, v in self.stock_body(unit_cost='3.00', is_billable=False).items() if k not in ('mrp', 'gst_percentage')}
        r = self.ph.post(f'/api/pharmacist/supplies/items/{item.pk}/add-stock/', body, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        item.refresh_from_db()
        self.assertFalse(item.is_billable)
        self.assertTrue(AuditLog.objects.filter(description__contains='billable flag').exists())

    def test_existing_stock_flow_still_works_for_other_roles(self):
        item = make_item(self.branch)
        self.assertEqual(client(self.nurse).post(f'/api/pharmacist/supplies/items/{item.pk}/add-stock/', self.stock_body(), format='json').status_code, 403)

    def test_duplicate_batch_number_still_rejected(self):
        item = make_item(self.branch)
        self.add_stock(item)
        self.assertEqual(self.add_stock(item).status_code, 400)


# ───────────────────────── billable flag on the item ─────────────────────────

class BillableFlagTests(Base):
    def test_default_is_billable_and_patch_audits_the_change(self):
        item = make_item(self.branch, 'Gloves')
        self.assertTrue(item.is_billable)
        r = self.ph.patch(f'/api/pharmacist/supplies/items/{item.pk}/update/', {'is_billable': False}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertFalse(r.data['item']['is_billable'])
        a = AuditLog.objects.get(description__contains='billable flag')
        self.assertIn('True -> False', a.description)

    def test_other_edits_do_not_reset_the_flag(self):
        item = make_item(self.branch, billable=False)
        self.ph.patch(f'/api/pharmacist/supplies/items/{item.pk}/update/', {'low_stock_threshold': 3}, format='json')
        item.refresh_from_db()
        self.assertFalse(item.is_billable)

    def test_new_items_default_to_billable(self):
        r = self.ph.post('/api/pharmacist/supplies/items/create/', {'name': 'Syringe', 'category': 'INJECTION', 'unit': 'PIECES'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertTrue(r.data['item']['is_billable'])


class BecomingBillableTests(Base):
    """An item first treated as non-billable (no MRP) and later switched to billable must not leave stranded stock."""

    def setUp(self):
        super().setUp()
        self.item = make_item(self.branch, 'Dressing pad', billable=False)
        self.batch = make_batch(self.item, 20, cost='3.00', mrp=None, pending=False)       # fine while non-billable

    def test_switching_to_billable_via_the_item_screen_flags_unpriced_stock(self):
        self.assertEqual(self.nur.get('/api/nurse/supplies/').data['results'][0]['available_quantity'], 20)
        r = self.ph.patch(f'/api/pharmacist/supplies/items/{self.item.pk}/update/', {'is_billable': True}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.batch.refresh_from_db()
        self.assertTrue(self.batch.price_pending)
        self.assertEqual(self.ph.get('/api/pharmacist/supplies/price-pending/').data['count'], 1)      # visible, not stranded
        self.assertTrue(self.nur.get('/api/nurse/supplies/').data['results'][0]['out_of_stock'])       # blocked until priced
        self.ph.post(f'/api/pharmacist/supplies/batches/{self.batch.pk}/price/', {'mrp': '5'}, format='json')
        self.assertEqual(self.nur.get('/api/nurse/supplies/').data['results'][0]['available_quantity'], 20)

    def test_switching_to_billable_while_adding_stock_flags_the_old_stock_too(self):
        self.add_stock(self.item, is_billable=True)                                       # new batch is priced; old one is not
        self.batch.refresh_from_db()
        self.assertTrue(self.batch.price_pending)

    def test_list_also_catches_any_billable_batch_with_no_mrp_whatever_its_flag(self):
        SupplyBatch.objects.filter(pk=self.batch.pk).update(price_pending=False)
        SupplyItem.objects.filter(pk=self.item.pk).update(is_billable=True)               # e.g. changed outside the screens
        self.assertEqual(self.ph.get('/api/pharmacist/supplies/price-pending/').data['count'], 1)

    def test_switching_to_non_billable_makes_stock_usable_again_without_a_price(self):
        item = make_item(self.branch, 'Old cannula')
        make_batch(item, 9, cost='4', mrp=None, pending=True)
        self.assertTrue(self.nur.get('/api/nurse/supplies/', {'q': 'cannula'}).data['results'][0]['out_of_stock'])
        self.ph.patch(f'/api/pharmacist/supplies/items/{item.pk}/update/', {'is_billable': False}, format='json')
        self.assertEqual(self.nur.get('/api/nurse/supplies/', {'q': 'cannula'}).data['results'][0]['available_quantity'], 9)


# ───────────────────────── repricing ─────────────────────────

class RepricingTests(Base):
    def setUp(self):
        super().setUp()
        self.item = make_item(self.branch, 'Cannula')
        self.old = make_batch(self.item, 40, cost='8.00', mrp=None, pending=True)

    def price(self, batch, **body):
        return self.ph.post(f'/api/pharmacist/supplies/batches/{batch.pk}/price/', body, format='json')

    def test_pending_list_shows_billable_items_only_by_default(self):
        ppe = make_item(self.branch, 'Mask', billable=False)
        make_batch(ppe, 10, cost='1', mrp=None, pending=True)
        rows = self.ph.get('/api/pharmacist/supplies/price-pending/').data
        self.assertEqual([r['supply_item_name'] for r in rows['results']], ['Cannula'])
        self.assertEqual(self.ph.get('/api/pharmacist/supplies/price-pending/', {'include_non_billable': 1}).data['count'], 2)
        self.assertEqual(self.ph.get('/api/pharmacist/supplies/price-pending/', {'search': 'zzz'}).data['count'], 0)

    def test_pricing_clears_pending_and_audits_old_to_new(self):
        r = self.price(self.old, mrp='12.00', gst_percentage='5')
        self.assertEqual(r.status_code, 200, r.data)
        self.old.refresh_from_db()
        self.assertEqual((self.old.mrp, self.old.gst_percentage, self.old.price_pending, self.old.unit_cost), (12, 5, False, 8))
        a = AuditLog.objects.filter(description__contains='before:').latest('pk')
        self.assertIn('MRP -', a.description)          # old (none)
        self.assertIn('MRP 12.00', a.description)      # new
        self.assertEqual(self.ph.get('/api/pharmacist/supplies/price-pending/').data['count'], 0)

    def test_validation(self):
        self.assertEqual(self.price(self.old, mrp='5.00').status_code, 400)                 # below the 8.00 cost
        self.assertEqual(self.price(self.old, mrp='0').status_code, 400)
        self.assertEqual(self.price(self.old, mrp='12', gst_percentage='101').status_code, 400)
        self.assertEqual(self.price(self.old).status_code, 400)                              # MRP missing
        self.old.refresh_from_db()
        self.assertTrue(self.old.price_pending)

    def test_existing_cost_cannot_be_changed_but_a_missing_cost_can_be_entered(self):
        self.assertEqual(self.price(self.old, mrp='12', unit_cost='9.00').status_code, 400)
        zero = make_batch(self.item, 10, cost='0', mrp=None, pending=True)
        self.assertEqual(self.price(zero, mrp='12').status_code, 400)                        # still no cost -> cannot be priced
        r = self.price(zero, mrp='12', unit_cost='6.00')
        self.assertEqual(r.status_code, 200, r.data)
        zero.refresh_from_db()
        self.assertEqual((zero.unit_cost, zero.total_cost), (6, 60))

    def test_dealer_linked_batch_cost_is_protected(self):
        from manager.models import Dealer
        dealer = Dealer.objects.create(branch=self.branch, name='D1')
        b = make_batch(self.item, 10, cost='0', mrp=None, pending=True, dealer=dealer, status='PENDING_APPROVAL')
        self.assertEqual(self.price(b, mrp='12', unit_cost='6.00').status_code, 400)

    def test_bulk_rows_all_or_nothing(self):
        b2 = make_batch(self.item, 5, cost='4.00', mrp=None, pending=True)
        bad = self.ph.post('/api/pharmacist/supplies/price-pending/bulk/', {'rows': [
            {'batch_id': self.old.pk, 'mrp': '12', 'gst_percentage': '5'},
            {'batch_id': b2.pk, 'mrp': '2.00', 'gst_percentage': '5'},        # below cost
            {'batch_id': 999999, 'mrp': '5'}]}, format='json')
        self.assertEqual(bad.status_code, 400)
        self.assertEqual({e['batch_id'] for e in bad.data['errors']}, {b2.pk, 999999})
        self.old.refresh_from_db()
        self.assertTrue(self.old.price_pending)                                # nothing saved
        ok = self.ph.post('/api/pharmacist/supplies/price-pending/bulk/', {'rows': [
            {'batch_id': self.old.pk, 'mrp': '12', 'gst_percentage': '5'}, {'batch_id': b2.pk, 'mrp': '6', 'gst_percentage': '5'}]}, format='json')
        self.assertEqual((ok.status_code, ok.data['count']), (200, 2), ok.data)
        self.assertEqual(SupplyBatch.objects.filter(price_pending=True).count(), 0)

    def test_bulk_markup_and_duplicates(self):
        b2 = make_batch(self.item, 5, cost='4.00', mrp=None, pending=True)
        r = self.ph.post('/api/pharmacist/supplies/price-pending/bulk/', {'batch_ids': [self.old.pk, b2.pk], 'markup_percent': '25', 'gst_percentage': '12'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.old.refresh_from_db(); b2.refresh_from_db()
        self.assertEqual((self.old.mrp, b2.mrp, b2.gst_percentage), (10, 5, 12))          # 8x1.25, 4x1.25
        dup = self.ph.post('/api/pharmacist/supplies/price-pending/bulk/', {'rows': [{'batch_id': b2.pk, 'mrp': '9'}, {'batch_id': b2.pk, 'mrp': '9'}]}, format='json')
        self.assertEqual(dup.status_code, 400)
        self.assertEqual(self.ph.post('/api/pharmacist/supplies/price-pending/bulk/', {}, format='json').status_code, 400)
        self.assertEqual(self.ph.post('/api/pharmacist/supplies/price-pending/bulk/', {'batch_ids': [b2.pk], 'markup_percent': '-5'}, format='json').status_code, 400)

    def test_bulk_markup_needs_a_cost(self):
        zero = make_batch(self.item, 5, cost='0', mrp=None, pending=True)
        r = self.ph.post('/api/pharmacist/supplies/price-pending/bulk/', {'batch_ids': [zero.pk], 'markup_percent': '25'}, format='json')
        self.assertEqual(r.status_code, 400)

    def test_only_pharmacist_and_admin_may_price(self):
        for who in (self.nurse, self.doctor):
            c = client(who)
            self.assertEqual(c.post(f'/api/pharmacist/supplies/batches/{self.old.pk}/price/', {'mrp': '12'}, format='json').status_code, 403)
            self.assertEqual(c.get('/api/pharmacist/supplies/price-pending/').status_code, 403)
        self.assertEqual(client(self.admin).post(f'/api/pharmacist/supplies/batches/{self.old.pk}/price/', {'mrp': '12'}, format='json').status_code, 200)

    def test_branch_scoping(self):
        other, _ = make_staff(make_branch('KOL'), 'Pharmacist')
        c = client(other)
        self.assertEqual(c.get('/api/pharmacist/supplies/price-pending/').data['count'], 0)
        self.assertEqual(c.post(f'/api/pharmacist/supplies/batches/{self.old.pk}/price/', {'mrp': '12'}, format='json').status_code, 404)
        self.assertEqual(c.post('/api/pharmacist/supplies/price-pending/bulk/', {'rows': [{'batch_id': self.old.pk, 'mrp': '12'}]}, format='json').status_code, 400)

    def test_repricing_changes_nothing_else(self):
        self.price(self.old, mrp='12', gst_percentage='5')
        self.old.refresh_from_db()
        self.assertEqual((self.old.quantity, self.old.original_quantity), (40, 40))
        self.assertFalse(SupplyUsageLog.objects.exists() or SupplyReturn.objects.exists())


# ───────────────────────── existing flows unchanged ─────────────────────────

class ExistingFlowTests(Base):
    def test_supplier_return_still_refunds_at_cost_not_mrp(self):
        item = make_item(self.branch)
        b = make_batch(item, 30, cost='10.00', mrp='25.00')
        r = self.ph.post(f'/api/pharmacist/supplies/batches/{b.pk}/return/',
                         {'quantity_returned': 4, 'reason': 'DAMAGED', 'reason_details': 'broken'}, format='json')
        self.assertEqual(r.status_code, 201 if r.status_code == 201 else 200, r.data)
        ret = SupplyReturn.objects.get()
        self.assertEqual(ret.refund_amount, 40)                    # 4 x cost 10.00, never 4 x MRP

    def test_pharmacist_issue_flow_still_deducts_price_pending_stock(self):
        item = make_item(self.branch)
        b = make_batch(item, 30, cost='10.00', mrp=None, pending=True)
        r = self.ph.post(f'/api/pharmacist/supplies/items/{item.pk}/use/', {'quantity_used': 5, 'department': 'Ward'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        b.refresh_from_db()
        self.assertEqual(b.quantity, 25)

    def test_item_and_batch_listings_expose_the_new_fields(self):
        item = make_item(self.branch)
        make_batch(item, 10, cost='5', mrp='9', gst='12')
        make_batch(item, 10, cost='5', mrp=None, pending=True)
        d = self.ph.get(f'/api/pharmacist/supplies/items/{item.pk}/').data
        self.assertEqual((d['is_billable'], d['price_pending_batches']), (True, 1))
        self.assertEqual({b['price_pending'] for b in d['batches']}, {True, False})
        self.assertEqual(set(d['batches'][0]) >= {'unit_cost', 'mrp', 'gst_percentage', 'is_priced'}, True)

    def test_stock_value_shows_cost_and_mrp_separately(self):
        item = make_item(self.branch)
        make_batch(item, 10, cost='5', mrp='9')                    # cost 50 / mrp 90
        make_batch(item, 10, cost='4', mrp=None, pending=True)     # cost 40 / no mrp yet
        d = self.ph.get('/api/pharmacist/supplies/dashboard/').data
        self.assertEqual((float(d['total_stock_value']), float(d['total_stock_mrp_value']), d['price_pending_batches']), (90.0, 90.0, 1))
        self.assertEqual(float(d['categories_breakdown'][0]['total_stock_mrp_value']), 90.0)
        i = self.ph.get(f'/api/pharmacist/supplies/items/{item.pk}/').data
        self.assertEqual((float(i['total_stock_value']), float(i['total_stock_mrp_value'])), (90.0, 90.0))


# ───────────────────────── nurse / doctor listing ─────────────────────────

class NurseSupplyListTests(Base):
    def names(self, who=None, **params):
        r = (who or self.nur).get('/api/nurse/supplies/', params)
        self.assertEqual(r.status_code, 200, r.data)
        return {x['name']: x for x in r.data['results']}

    def test_priced_billable_stock_is_available(self):
        make_batch(make_item(self.branch, 'Cannula'), 12, cost='5', mrp='9')
        x = self.names()['Cannula']
        self.assertEqual((x['available_quantity'], x['out_of_stock'], x['selectable']), (12, False, True))

    def test_price_pending_billable_stock_is_blocked_and_shows_out_of_stock(self):
        make_batch(make_item(self.branch, 'OldCannula'), 12, cost='5', mrp=None, pending=True)
        x = self.names()['OldCannula']
        self.assertEqual((x['available_quantity'], x['out_of_stock'], x['selectable']), (0, True, False))     # visible, not selectable

    def test_becomes_usable_the_moment_it_is_priced(self):
        item = make_item(self.branch, 'Later')
        b = make_batch(item, 5, cost='5', mrp=None, pending=True)
        self.assertTrue(self.names()['Later']['out_of_stock'])
        self.ph.post(f'/api/pharmacist/supplies/batches/{b.pk}/price/', {'mrp': '9'}, format='json')
        self.assertFalse(self.names()['Later']['out_of_stock'])

    def test_non_billable_item_is_usable_without_a_price(self):
        make_batch(make_item(self.branch, 'Gloves', billable=False), 100, cost='2', mrp=None, pending=True)
        self.assertEqual(self.names()['Gloves']['available_quantity'], 100)

    def test_only_unexpired_active_stock_counts(self):
        item = make_item(self.branch, 'Mixed')
        make_batch(item, 5, cost='5', mrp='9')
        make_batch(item, 7, cost='5', mrp='9', days=-1)                       # expired
        make_batch(item, 9, cost='5', mrp='9', status='PENDING_APPROVAL')     # not approved
        make_batch(item, 11, cost='5', mrp='9', status='REJECTED')
        make_batch(item, 0, cost='5', mrp='9')
        self.assertEqual(self.names()['Mixed']['available_quantity'], 5)

    def test_one_priced_batch_among_pending_ones_counts_only_the_priced(self):
        item = make_item(self.branch, 'Half')
        make_batch(item, 5, cost='5', mrp=None, pending=True)
        make_batch(item, 8, cost='5', mrp='9')
        self.assertEqual(self.names()['Half']['available_quantity'], 8)

    def test_inactive_items_are_hidden_and_search_works(self):
        make_batch(make_item(self.branch, 'Hidden', active=False), 5, cost='5', mrp='9')
        make_batch(make_item(self.branch, 'Visible Roll'), 5, cost='5', mrp='9')
        self.assertEqual(set(self.names()), {'Visible Roll'})
        self.assertEqual(set(self.names(q='roll')), {'Visible Roll'})
        self.assertEqual(self.names(q='zzz'), {})

    def test_response_has_no_price_fields_at_all(self):
        item = make_item(self.branch, 'Priced')
        make_batch(item, 5, cost='5', mrp='9', gst='12')
        make_batch(item, 5, cost='5', mrp=None, pending=True)
        body = json.loads(json.dumps(self.nur.get('/api/nurse/supplies/').data, default=str))
        self.assertEqual([k for k in keys(body) if any(w in k.lower() for w in MONEY_WORDS)], [])
        self.assertNotIn('price_pending', json.dumps(body))          # the nurse is never told why an item is blocked
        self.assertEqual(set(body['results'][0]), {'item_id', 'name', 'category_display', 'unit', 'unit_display',
                                                    'available_quantity', 'out_of_stock', 'selectable'})

    def test_doctor_sees_the_same_flag_and_other_branches_and_roles_do_not(self):
        make_batch(make_item(self.branch, 'Cannula'), 12, cost='5', mrp='9')
        self.assertEqual(self.names(client(self.doctor))['Cannula']['available_quantity'], 12)
        other, _ = make_staff(make_branch('KOL'), 'Nurse')
        self.assertEqual(self.names(client(other)), {})
        rec, _ = make_staff(self.branch, 'Receptionist')
        self.assertEqual(client(rec).get('/api/nurse/supplies/').status_code, 403)
        self.assertEqual(APIClient().get('/api/nurse/supplies/').status_code, 401)

    def test_helper_matches_the_endpoint(self):
        a = make_item(self.branch, 'A'); b = make_item(self.branch, 'B', billable=False)
        make_batch(a, 3, cost='1', mrp='2'); make_batch(b, 4, cost='1', mrp=None, pending=True)
        r = supply_availability([a.pk, b.pk, 999999])
        self.assertEqual((r[a.pk]['available_quantity'], r[b.pk]['available_quantity'], r[999999]['out_of_stock']), (3, 4, True))


# ───────────────────────── billing mode (D52) ─────────────────────────

class BillingModeTests(Base):
    PER_UNIT = ['TABLET', 'CAPSULE', 'INJECTION', 'POWDER', 'SUPPOSITORY', 'OTHER']
    WHOLE = ['SYRUP', 'SUSPENSION', 'CREAM', 'OINTMENT', 'GEL', 'LOTION', 'DROPS', 'NASAL_SPRAY', 'INHALER']

    def test_defaults_cover_every_medicine_type(self):
        self.assertEqual(set(self.PER_UNIT) | set(self.WHOLE), {c.value for c in MedicineTypeChoices})
        for t in self.PER_UNIT:
            self.assertEqual(default_billing_mode(t), BillingModeChoices.PER_UNIT, t)
        for t in self.WHOLE:
            self.assertEqual(default_billing_mode(t), BillingModeChoices.WHOLE_CONTAINER, t)

    def create(self, **over):
        body = {'name': f"Med{_n['i'] + 1}", 'medicine_type': 'SYRUP', 'default_route': 'ORAL', **over}
        _n['i'] += 1
        return self.ph.post('/api/pharmacist/medicines/create/', body, format='json')

    def test_new_medicine_gets_its_type_default(self):
        r = self.create(medicine_type='SYRUP')
        self.assertEqual((r.status_code, r.data['medicine']['billing_mode']), (201, 'WHOLE_CONTAINER'), r.data)
        self.assertEqual(self.create(medicine_type='TABLET').data['medicine']['billing_mode'], 'PER_UNIT')
        self.assertEqual(self.create(medicine_type='INJECTION').data['medicine']['billing_mode'], 'PER_UNIT')

    def test_pharmacist_can_choose_a_different_mode(self):
        r = self.create(medicine_type='SYRUP', billing_mode='PER_UNIT')
        self.assertEqual(r.data['medicine']['billing_mode'], 'PER_UNIT')
        self.assertEqual(self.create(billing_mode='NONSENSE').status_code, 400)

    def test_changing_the_mode_is_audited_and_other_edits_keep_it(self):
        m = Medicine.objects.get(pk=self.create(medicine_type='SYRUP').data['medicine']['medicine_id'])
        url = f'/api/pharmacist/medicines/{m.pk}/update/'
        self.ph.patch(url, {'billing_mode': 'PER_UNIT'}, format='json')
        self.assertTrue(AuditLog.objects.filter(description__contains='billing mode').exists())
        self.ph.patch(url, {'strength': '5ml'}, format='json')
        m.refresh_from_db()
        self.assertEqual(m.billing_mode, 'PER_UNIT')

    def test_changing_the_form_re_derives_unless_a_mode_is_given(self):
        m = Medicine.objects.get(pk=self.create(medicine_type='SYRUP').data['medicine']['medicine_id'])
        url = f'/api/pharmacist/medicines/{m.pk}/update/'
        self.ph.patch(url, {'medicine_type': 'TABLET'}, format='json')
        m.refresh_from_db()
        self.assertEqual(m.billing_mode, 'PER_UNIT')
        self.ph.patch(url, {'medicine_type': 'GEL', 'billing_mode': 'PER_UNIT'}, format='json')
        m.refresh_from_db()
        self.assertEqual((m.medicine_type, m.billing_mode), ('GEL', 'PER_UNIT'))

    def test_only_pharmacist_or_admin_changes_it(self):
        m = make_medicine(self.branch, 'Cough', 'SYRUP')
        self.assertEqual(self.nur.patch(f'/api/pharmacist/medicines/{m.pk}/update/', {'billing_mode': 'PER_UNIT'}, format='json').status_code, 403)

    def test_medicines_created_elsewhere_are_still_derived(self):
        self.assertEqual(make_medicine(self.branch, 'Direct', 'DROPS').billing_mode, 'WHOLE_CONTAINER')


# ───────────────────────── procedure GST option (D46) ─────────────────────────

class ProcedureGstTests(Base):
    def test_default_is_zero_so_nothing_existing_changes(self):
        p = Procedure.objects.create(branch=self.branch, name='Dressing', charge=100)
        self.assertEqual(p.gst_percentage, 0)
        self.assertEqual(p.charge, 100)

    def test_admin_can_set_gst_and_it_is_returned(self):
        ad = client(self.admin)
        r = ad.post('/api/administration/procedures/', {'name': 'Suturing', 'charge': '500', 'gst_percentage': '5'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(str(r.data['data']['gst_percentage']), '5.00')
        pid = r.data['id']
        r = ad.patch(f'/api/administration/procedures/{pid}/', {'gst_percentage': '12'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(Procedure.objects.get(pk=pid).gst_percentage, 12)

    def test_creating_without_gst_defaults_to_zero(self):
        r = client(self.admin).post('/api/administration/procedures/', {'name': 'Plain', 'charge': '50'}, format='json')
        self.assertEqual((r.status_code, str(r.data['data']['gst_percentage'])), (201, '0.00'))

    def test_out_of_range_rejected(self):
        ad = client(self.admin)
        for bad in ('-1', '101', 'abc'):
            r = ad.post('/api/administration/procedures/', {'name': f'P{bad}', 'charge': '50', 'gst_percentage': bad}, format='json')
            self.assertEqual(r.status_code, 400, bad)

    def test_changing_gst_does_not_touch_the_charge(self):
        ad = client(self.admin)
        pid = ad.post('/api/administration/procedures/', {'name': 'X', 'charge': '250'}, format='json').data['id']
        ad.patch(f'/api/administration/procedures/{pid}/', {'gst_percentage': '18'}, format='json')
        self.assertEqual(Procedure.objects.get(pk=pid).charge, 250)

    def test_nurse_procedure_catalog_still_shows_no_gst_or_price(self):
        Procedure.objects.create(branch=self.branch, name='Dressing', charge=100, gst_percentage=5)
        body = json.loads(json.dumps(self.nur.get('/api/nurse/procedures/').data, default=str))
        self.assertEqual([k for k in keys(body) if any(w in k.lower() for w in MONEY_WORDS)], [])
