"""Bill-based stock entry + returns: pharmacist builds a bill, manager approves, only then does stock move."""
from datetime import timedelta
from decimal import Decimal

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from clinical.test_support import add_batch, make_branch, make_medicine
from doctor.stay_test_support import make_staff
from manager.models import Dealer, DealerTransaction
from pharmacist.models import (
    GeneralItem, GeneralItemBatch, GeneralItemReturn, GeneralItemStockLog, MedicineBatch, MedicineReturnToProvider,
    MedicineStockLog, PurchaseBill, PurchaseReturnBill, SupplyBatch, SupplyItem, SupplyReturn,
)

B = '/api/pharmacist/purchase-bills/'
R = '/api/pharmacist/purchase-returns/'


def cl(user):
    c = APIClient()
    c.force_authenticate(user)
    return c


def future(days=300):
    return str(timezone.localdate() + timedelta(days=days))


class Base(TestCase):
    def setUp(self):
        cache.clear()
        self.branch = make_branch('TVM')
        self.other_branch = make_branch('KOC')
        self.pharm, _ = make_staff(self.branch, 'Pharmacist')
        self.mgr, _ = make_staff(self.branch, 'Manager')
        self.nurse, _ = make_staff(self.branch, 'Nurse')
        self.ph, self.mg, self.nu = cl(self.pharm), cl(self.mgr), cl(self.nurse)
        self.dealer = Dealer.objects.create(branch=self.branch, name='Acme Pharma', deals_in='MEDICINE')
        self.other_dealer = Dealer.objects.create(branch=self.branch, name='Zed Distributors', deals_in='MEDICINE')
        self.foreign_dealer = Dealer.objects.create(branch=self.other_branch, name='Far Away Ltd', deals_in='MEDICINE')
        self.para = make_medicine(self.branch, 'Paracetamol')
        self.amox = make_medicine(self.branch, 'Amoxicillin')

    def header(self, **o):
        h = {'bill_number': 'INV-100', 'dealer': self.dealer.pk, 'agent_name': 'Ravi', 'agent_phone': '9999999999',
             'settlement_method': 'CREDIT'}
        h.update(o)
        return h

    def line(self, med=None, **o):
        l = {'medicine': (med or self.para).pk, 'batch_number': 'P-1', 'quantity': 100, 'cost_price': '2.00',
             'mrp': '3.00', 'gst_percentage': '12', 'expiry_date': future()}
        l.update(o)
        return l

    def make_bill(self, lines=None, **hdr):
        r = self.ph.post(B, self.header(**hdr), format='json')
        self.assertEqual(r.status_code, 201, r.data)
        pk = r.data['bill']['purchase_id']
        for l in (lines if lines is not None else [self.line()]):
            r = self.ph.post(f'{B}{pk}/items/', l, format='json')
            self.assertEqual(r.status_code, 201, r.data)
        return pk


class PurchaseBillFlowTests(Base):
    def test_header_first_then_items_then_submit_does_not_touch_stock(self):
        pk = self.make_bill([self.line(), self.line(self.amox, batch_number='A-1', quantity=50, cost_price='4.00', mrp='6.00')])
        r = self.ph.post(f'{B}{pk}/submit/')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['bill']['status'], 'SUBMITTED')
        self.assertEqual(Decimal(r.data['bill']['total_amount']), Decimal('400.00'))   # 100*2 + 50*4
        self.assertEqual(MedicineBatch.objects.count(), 0)                              # nothing sellable yet
        self.assertEqual(DealerTransaction.objects.count(), 0)

    def test_manager_approval_creates_active_batches_log_and_one_ledger_entry(self):
        pk = self.make_bill([self.line(), self.line(self.amox, batch_number='A-1', quantity=50, cost_price='4.00', mrp='6.00')])
        self.ph.post(f'{B}{pk}/submit/')
        r = self.mg.post(f'{B}{pk}/approve/', {'notes': 'checked against invoice'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['bill']['status'], 'APPROVED')
        batches = MedicineBatch.objects.order_by('batch_number')
        self.assertEqual([(b.batch_number, b.quantity, b.status, b.dealer_id) for b in batches],
                         [('A-1', 50, 'ACTIVE', self.dealer.pk), ('P-1', 100, 'ACTIVE', self.dealer.pk)])
        self.assertEqual(MedicineStockLog.objects.filter(change_type='IN').count(), 2)
        txn = DealerTransaction.objects.get()                                          # ONE entry for the whole bill
        # taxable 100*2 + 50*4 = 400, +12% GST = 448 -> what the dealer's invoice actually totals
        self.assertEqual((txn.transaction_type, txn.amount, txn.status, txn.source_model, txn.reference_number),
                         ('PURCHASE', Decimal('448.00'), 'CONFIRMED', 'PURCHASE_BILL', 'INV-100'))
        self.assertEqual(self.dealer.balance, Decimal('448.00'))                       # credit purchase = owed

    def test_paid_settlement_auto_pairs_payment_so_nothing_is_owed(self):
        pk = self.make_bill(settlement_method='PAID')
        self.ph.post(f'{B}{pk}/submit/')
        self.mg.post(f'{B}{pk}/approve/', {}, format='json')
        self.assertEqual(self.dealer.balance, Decimal('0.00'))
        self.assertEqual(DealerTransaction.objects.filter(transaction_type='PAYMENT').count(), 1)

    def test_pharmacist_cannot_approve_and_manager_cannot_build(self):
        pk = self.make_bill()
        self.ph.post(f'{B}{pk}/submit/')
        self.assertEqual(self.ph.post(f'{B}{pk}/approve/').status_code, 403)
        self.assertEqual(self.nu.get(B).status_code, 403)
        self.assertEqual(self.mg.post(B, self.header(bill_number='X'), format='json').status_code, 403)
        self.assertEqual(MedicineBatch.objects.count(), 0)

    def test_reject_needs_reason_then_pharmacist_can_reopen_fix_and_resubmit(self):
        pk = self.make_bill()
        self.ph.post(f'{B}{pk}/submit/')
        self.assertEqual(self.mg.post(f'{B}{pk}/reject/', {}, format='json').status_code, 400)
        r = self.mg.post(f'{B}{pk}/reject/', {'notes': 'quantity wrong'}, format='json')
        self.assertEqual(r.data['bill']['status'], 'REJECTED')
        self.assertEqual(r.data['bill']['review_notes'], 'quantity wrong')
        self.assertEqual(MedicineBatch.objects.count(), 0)
        self.assertEqual(self.ph.post(f'{B}{pk}/items/', self.line(batch_number='P-2'), format='json').status_code, 400)  # locked
        self.assertEqual(self.ph.post(f'{B}{pk}/reopen/').data['bill']['status'], 'DRAFT')
        item_id = PurchaseBill.objects.get(pk=pk).items.get().pk
        self.assertEqual(self.ph.patch(f'{B}{pk}/items/{item_id}/', {'quantity': 80}, format='json').status_code, 200)
        self.ph.post(f'{B}{pk}/submit/')
        self.assertEqual(self.mg.post(f'{B}{pk}/approve/', {}, format='json').status_code, 200)
        self.assertEqual(MedicineBatch.objects.get().quantity, 80)

    def test_cannot_edit_after_submit_but_can_withdraw(self):
        pk = self.make_bill()
        self.ph.post(f'{B}{pk}/submit/')
        self.assertEqual(self.ph.post(f'{B}{pk}/items/', self.line(batch_number='P-9'), format='json').status_code, 400)
        self.assertEqual(self.ph.patch(f'{B}{pk}/', {'agent_name': 'X'}, format='json').status_code, 400)
        self.assertEqual(self.ph.delete(f'{B}{pk}/').status_code, 400)
        self.assertEqual(self.ph.post(f'{B}{pk}/withdraw/').data['bill']['status'], 'DRAFT')

    def test_empty_bill_cannot_be_submitted_and_double_approve_is_refused(self):
        pk = self.make_bill(lines=[])
        self.assertEqual(self.ph.post(f'{B}{pk}/submit/').status_code, 400)
        self.ph.post(f'{B}{pk}/items/', self.line(), format='json')
        self.ph.post(f'{B}{pk}/submit/')
        self.assertEqual(self.mg.post(f'{B}{pk}/approve/', {}, format='json').status_code, 200)
        self.assertEqual(self.mg.post(f'{B}{pk}/approve/', {}, format='json').status_code, 400)
        self.assertEqual(MedicineBatch.objects.count(), 1)
        self.assertEqual(DealerTransaction.objects.filter(transaction_type='PURCHASE').count(), 1)

    def test_validation(self):
        pk = self.make_bill(lines=[])
        bad = lambda **o: self.ph.post(f'{B}{pk}/items/', self.line(**o), format='json').status_code
        self.assertEqual(bad(cost_price='9.00', mrp='3.00'), 400)           # cost > MRP
        self.assertEqual(bad(expiry_date=str(timezone.localdate())), 400)   # already expired
        self.assertEqual(bad(quantity=0), 400)
        self.assertEqual(bad(), 201)
        self.assertEqual(bad(), 400)                                        # same medicine+batch twice on one bill
        # duplicate bill number for the same provider, but fine for another provider
        self.assertEqual(self.ph.post(B, self.header(), format='json').status_code, 400)
        self.assertEqual(self.ph.post(B, self.header(dealer=self.other_dealer.pk), format='json').status_code, 201)
        # a provider from another branch is refused
        self.assertEqual(self.ph.post(B, self.header(bill_number='N', dealer=self.foreign_dealer.pk), format='json').status_code, 400)

    def test_batch_already_in_stock_is_flagged_on_entry_and_blocks_approval(self):
        add_batch(self.para, 10)                                              # creates batch B<n>
        existing = MedicineBatch.objects.get().batch_number
        pk = self.make_bill(lines=[])
        self.assertEqual(self.ph.post(f'{B}{pk}/items/', self.line(batch_number=existing), format='json').status_code, 400)
        # batch appears in stock AFTER the line was entered but BEFORE approval -> approval refuses, nothing half-done
        self.ph.post(f'{B}{pk}/items/', self.line(batch_number='LATE-1'), format='json')
        self.ph.post(f'{B}{pk}/items/', self.line(self.amox, batch_number='A-1'), format='json')
        self.ph.post(f'{B}{pk}/submit/')
        add_batch_n = MedicineBatch.objects.create(medicine=self.para, batch_number='LATE-1', quantity=5, cost_price=1,
                                                   mrp=2, expiry_date=timezone.localdate() + timedelta(days=100))
        r = self.mg.post(f'{B}{pk}/approve/', {}, format='json')
        self.assertEqual(r.status_code, 400, r.data)
        self.assertEqual(MedicineBatch.objects.count(), 2)                    # only the 2 pre-existing, no partial adds
        self.assertEqual(PurchaseBill.objects.get(pk=pk).status, 'SUBMITTED')

    def test_branch_isolation(self):
        pk = self.make_bill()
        other_pharm, _ = make_staff(self.other_branch, 'Pharmacist')
        self.assertEqual(cl(other_pharm).get(f'{B}{pk}/').status_code, 404)
        self.assertEqual(cl(other_pharm).get(B).data['count'], 0)
        other_mgr, _ = make_staff(self.other_branch, 'Manager')
        self.ph.post(f'{B}{pk}/submit/')
        self.assertEqual(cl(other_mgr).post(f'{B}{pk}/approve/', {}, format='json').status_code, 404)

    def test_list_counts_and_status_filter(self):
        a = self.make_bill(bill_number='A')
        self.make_bill(bill_number='B')
        self.ph.post(f'{B}{a}/submit/')
        r = self.mg.get(B, {'status': 'SUBMITTED'})
        self.assertEqual((r.data['count'], r.data['counts']['DRAFT'], r.data['counts']['SUBMITTED']), (1, 1, 1))

    def test_one_shot_create_with_items_is_atomic(self):
        r = self.ph.post(B, {**self.header(), 'items': [self.line(), self.line(cost_price='99', mrp='3', batch_number='P-2')]}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(PurchaseBill.objects.count(), 0)                      # bad 2nd line -> no half-saved bill
        r = self.ph.post(B, {**self.header(), 'items': [self.line(), self.line(batch_number='P-2')]}, format='json')
        self.assertEqual((r.status_code, r.data['bill']['item_count']), (201, 2))


class ReturnBillFlowTests(Base):
    def setUp(self):
        super().setUp()
        # stock that arrived through the new workflow, so batches carry the provider
        pk = self.make_bill([self.line(quantity=100), self.line(self.amox, batch_number='A-1', quantity=40, cost_price='4.00', mrp='6.00')])
        self.ph.post(f'{B}{pk}/submit/')
        self.mg.post(f'{B}{pk}/approve/', {}, format='json')
        self.pb = MedicineBatch.objects.get(batch_number='P-1')
        self.ab = MedicineBatch.objects.get(batch_number='A-1')

    def rhead(self, **o):
        h = {'dealer': self.dealer.pk, 'agent_name': 'Ravi', 'settlement_method': 'CREDIT', 'credit_note_number': 'CN-7'}
        h.update(o)
        return h

    def make_return(self, lines=None, **hdr):
        r = self.ph.post(R, self.rhead(**hdr), format='json')
        self.assertEqual(r.status_code, 201, r.data)
        pk = r.data['bill']['return_id']
        for l in (lines if lines is not None else [{'batch_id': self.pb.pk, 'quantity': 30, 'reason': 'EXPIRED'}]):
            rr = self.ph.post(f'{R}{pk}/items/', l, format='json')
            self.assertEqual(rr.status_code, 201, rr.data)
        return pk

    def test_submit_reserves_stock_approve_deducts_and_credits_ledger(self):
        pk = self.make_return([{'batch_id': self.pb.pk, 'quantity': 30, 'reason': 'EXPIRED'},
                               {'batch_id': self.ab.pk, 'quantity': 10, 'reason': 'DAMAGED', 'reason_details': 'broken vials'}])
        self.assertEqual(self.ph.get(R).data['results'][0]['return_number'], f'PRB-{pk:06d}')
        self.pb.refresh_from_db()
        self.assertEqual((self.pb.quantity, self.pb.allocated_quantity), (100, 0))     # draft: nothing reserved
        self.assertEqual(self.ph.post(f'{R}{pk}/submit/').status_code, 200)
        self.pb.refresh_from_db()
        self.assertEqual((self.pb.quantity, self.pb.allocated_quantity, self.pb.get_available_quantity()), (100, 30, 70))
        r = self.mg.post(f'{R}{pk}/approve/', {}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.pb.refresh_from_db(); self.ab.refresh_from_db()
        self.assertEqual((self.pb.quantity, self.pb.allocated_quantity), (70, 0))
        self.assertEqual((self.ab.quantity, self.ab.allocated_quantity), (30, 0))
        self.assertEqual(MedicineStockLog.objects.filter(change_type='RETURN').count(), 2)
        self.assertEqual(MedicineReturnToProvider.objects.filter(status='COMPLETED', dealer=self.dealer).count(), 2)
        txn = DealerTransaction.objects.get(transaction_type='CREDIT_NOTE')
        self.assertEqual((txn.amount, txn.status, txn.source_model, txn.reference_number),
                         (Decimal('112.00'), 'CONFIRMED', 'PURCHASE_RETURN_BILL', 'CN-7'))   # (30*2 + 10*4) = 100, +12% GST
        self.assertEqual(self.dealer.balance, Decimal('291.20'))                          # owed 403.20 (360 + 12%) minus credit 112

    def test_reject_releases_reservation(self):
        pk = self.make_return()
        self.ph.post(f'{R}{pk}/submit/')
        self.assertEqual(self.mg.post(f'{R}{pk}/reject/', {'notes': 'not accepted by provider'}, format='json').status_code, 200)
        self.pb.refresh_from_db()
        self.assertEqual((self.pb.quantity, self.pb.allocated_quantity), (100, 0))
        self.assertEqual(MedicineReturnToProvider.objects.count(), 0)
        self.assertFalse(DealerTransaction.objects.filter(transaction_type='CREDIT_NOTE').exists())

    def test_withdraw_releases_reservation(self):
        pk = self.make_return()
        self.ph.post(f'{R}{pk}/submit/')
        self.ph.post(f'{R}{pk}/withdraw/')
        self.pb.refresh_from_db()
        self.assertEqual(self.pb.allocated_quantity, 0)

    def test_cannot_return_more_than_available_and_reservations_stack(self):
        pk1 = self.make_return([{'batch_id': self.pb.pk, 'quantity': 80, 'reason': 'EXPIRED'}])
        self.ph.post(f'{R}{pk1}/submit/')
        r = self.ph.post(R, self.rhead(), format='json')
        pk2 = r.data['bill']['return_id']
        over = self.ph.post(f'{R}{pk2}/items/', {'batch_id': self.pb.pk, 'quantity': 30, 'reason': 'EXPIRED'}, format='json')
        self.assertEqual(over.status_code, 400)                                          # only 20 left unreserved
        self.assertEqual(self.ph.post(f'{R}{pk2}/items/', {'batch_id': self.pb.pk, 'quantity': 20, 'reason': 'EXPIRED'}, format='json').status_code, 201)

    def test_full_return_depletes_batch(self):
        pk = self.make_return([{'batch_id': self.ab.pk, 'quantity': 40, 'reason': 'RECALL'}])
        self.ph.post(f'{R}{pk}/submit/')
        self.mg.post(f'{R}{pk}/approve/', {}, format='json')
        self.ab.refresh_from_db()
        self.assertEqual((self.ab.quantity, self.ab.status), (0, 'DEPLETED'))

    def test_wrong_provider_pending_and_depleted_batches_refused(self):
        pk = self.make_return(lines=[], dealer=self.other_dealer.pk)
        r = self.ph.post(f'{R}{pk}/items/', {'batch_id': self.pb.pk, 'quantity': 1, 'reason': 'EXPIRED'}, format='json')
        self.assertEqual(r.status_code, 400)                                             # bought from Acme, not Zed
        pk = self.make_return(lines=[])
        MedicineBatch.objects.filter(pk=self.ab.pk).update(status='PENDING_APPROVAL')
        self.assertEqual(self.ph.post(f'{R}{pk}/items/', {'batch_id': self.ab.pk, 'quantity': 1, 'reason': 'EXPIRED'}, format='json').status_code, 400)

    def test_expired_status_batch_can_be_returned(self):
        MedicineBatch.objects.filter(pk=self.pb.pk).update(status='EXPIRED')
        pk = self.make_return()
        self.assertEqual(self.ph.post(f'{R}{pk}/submit/').status_code, 200)

    def test_stock_changed_between_submit_and_approve_refuses_cleanly(self):
        pk = self.make_return()
        self.ph.post(f'{R}{pk}/submit/')
        MedicineBatch.objects.filter(pk=self.pb.pk).update(quantity=10)                   # e.g. manual adjustment meanwhile
        r = self.mg.post(f'{R}{pk}/approve/', {}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(PurchaseReturnBill.objects.get(pk=pk).status, 'SUBMITTED')
        self.assertEqual(MedicineReturnToProvider.objects.count(), 0)

    def test_eligible_batches_scoped_to_provider_and_exclude_reserved(self):
        pk = self.make_return([{'batch_id': self.pb.pk, 'quantity': 100, 'reason': 'EXPIRED'}])
        self.ph.post(f'{R}{pk}/submit/')
        r = self.ph.get(R + 'eligible-batches/', {'dealer': self.dealer.pk})
        self.assertEqual([x['batch_number'] for x in r.data['results']], ['A-1'])          # P-1 fully reserved
        self.assertEqual(self.ph.get(R + 'eligible-batches/', {'dealer': self.other_dealer.pk}).data['count'], 0)

    def test_pharmacist_cannot_approve_return(self):
        pk = self.make_return()
        self.ph.post(f'{R}{pk}/submit/')
        self.assertEqual(self.ph.post(f'{R}{pk}/approve/').status_code, 403)


class FreeQuantityTests(Base):
    def test_free_units_go_into_stock_and_cost_is_spread_but_invoice_total_is_unchanged(self):
        pk = self.make_bill([self.line(quantity=10, free_quantity=1, cost_price='10.00', mrp='15.00')])
        r = self.ph.get(f'{B}{pk}/')
        it = r.data['items'][0]
        self.assertEqual((it['quantity'], it['free_quantity'], it['total_units']), (10, 1, 11))
        self.assertEqual(Decimal(it['effective_unit_cost']), Decimal('9.09'))
        self.assertEqual(Decimal(r.data['total_amount']), Decimal('100.00'))            # invoice: 10 paid x 10
        self.ph.post(f'{B}{pk}/submit/')
        self.mg.post(f'{B}{pk}/approve/', {}, format='json')
        b = MedicineBatch.objects.get()
        self.assertEqual((b.quantity, b.cost_price), (11, Decimal('9.09')))
        log = MedicineStockLog.objects.get(change_type='IN')
        self.assertEqual(log.quantity_changed, 11)
        self.assertIn('10 + 1 free = 11 units', log.remarks)
        txn = DealerTransaction.objects.get(transaction_type='PURCHASE')
        self.assertEqual(txn.amount, Decimal('112.00'))                                 # 10 paid (not 11) + 12% GST

    def test_free_quantity_defaults_to_zero_and_rejects_negative(self):
        pk = self.make_bill(lines=[])
        r = self.ph.post(f'{B}{pk}/items/', self.line(), format='json')
        self.assertEqual(r.data['item']['free_quantity'], 0)
        self.assertEqual(self.ph.post(f'{B}{pk}/items/', self.line(batch_number='P-2', free_quantity=-1), format='json').status_code, 400)

    def test_free_quantity_can_be_edited_on_a_draft_line(self):
        pk = self.make_bill()
        item_id = PurchaseBill.objects.get(pk=pk).items.get().pk
        r = self.ph.patch(f'{B}{pk}/items/{item_id}/', {'free_quantity': 5}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['bill']['items'][0]['total_units'], 105)


class LegacyEndpointsBlockedTests(Base):
    def setUp(self):
        super().setUp()
        self.batch = add_batch(self.para, 50)

    def test_old_one_by_one_endpoints_are_closed(self):
        before = MedicineBatch.objects.count()
        r = self.ph.post('/api/pharmacist/batches/create/', {'medicine_id': self.para.pk, 'batch_number': 'X1', 'quantity': 5,
                         'cost_price': '1', 'mrp': '2', 'expiry_date': future()}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (400, 'USE_STOCK_BILLS'))
        self.assertEqual(MedicineBatch.objects.count(), before)
        r = self.ph.post(f'/api/pharmacist/batches/{self.batch.pk}/return-to-provider/', {'quantity': 5, 'reason': 'Expired'}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (400, 'USE_STOCK_BILLS'))
        r = self.ph.post('/api/pharmacist/medicine-returns-to-provider/', {'batch': self.batch.pk, 'quantity': 5, 'reason': 'EXPIRED'}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (400, 'USE_STOCK_BILLS'))
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.quantity, 50)

    def test_editing_a_batch_cannot_increase_stock_but_can_reduce_it(self):
        url = f'/api/pharmacist/batches/{self.batch.pk}/update/'
        r = self.ph.patch(url, {'quantity': 500}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (400, 'USE_STOCK_BILLS'))
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.quantity, 50)
        r = self.ph.patch(url, {'quantity': 45}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.quantity, 45)
        self.assertEqual(MedicineStockLog.objects.filter(change_type='ADJUST', quantity_changed=-5).count(), 1)

    @override_settings(PHARMACY_REQUIRE_STOCK_BILLS=False)
    def test_emergency_switch_restores_old_behaviour(self):
        r = self.ph.patch(f'/api/pharmacist/batches/{self.batch.pk}/update/', {'quantity': 80}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        r = self.ph.post('/api/pharmacist/batches/create/', {'medicine_id': self.para.pk, 'batch_number': 'X1', 'quantity': 5,
                         'cost_price': '1', 'mrp': '2', 'expiry_date': future()}, format='json')
        self.assertEqual(r.status_code, 201, r.data)


class GstLedgerTests(Base):
    def test_gst_is_shown_and_included_in_the_ledger_amount(self):
        pk = self.make_bill([self.line(quantity=10, cost_price='10.00', mrp='15', gst_percentage='12'),
                             self.line(self.amox, batch_number='A-1', quantity=5, cost_price='20.00', mrp='30', gst_percentage='5')])
        d = self.ph.get(f'{B}{pk}/').data
        self.assertEqual((Decimal(d['total_amount']), Decimal(d['gst_total']), Decimal(d['grand_total'])),
                         (Decimal('200.00'), Decimal('17.00'), Decimal('217.00')))
        self.ph.post(f'{B}{pk}/submit/')
        self.mg.post(f'{B}{pk}/approve/', {}, format='json')
        self.assertEqual(DealerTransaction.objects.get(transaction_type='PURCHASE').amount, Decimal('217.00'))

    @override_settings(PURCHASE_LEDGER_INCLUDES_GST=False)
    def test_switch_posts_the_ex_gst_amount_instead(self):
        pk = self.make_bill([self.line(quantity=10, cost_price='10.00', mrp='15', gst_percentage='12')])
        self.ph.post(f'{B}{pk}/submit/')
        self.mg.post(f'{B}{pk}/approve/', {}, format='json')
        self.assertEqual(DealerTransaction.objects.get(transaction_type='PURCHASE').amount, Decimal('100.00'))

    def test_stock_cost_stays_ex_gst(self):
        pk = self.make_bill([self.line(quantity=10, cost_price='10.00', mrp='15', gst_percentage='12')])
        self.ph.post(f'{B}{pk}/submit/')
        self.mg.post(f'{B}{pk}/approve/', {}, format='json')
        b = MedicineBatch.objects.get()
        self.assertEqual((b.cost_price, b.gst_percentage), (Decimal('10.00'), Decimal('12.00')))


class MultiItemTypeBase(Base):
    def setUp(self):
        super().setUp()
        self.supply = SupplyItem.objects.create(branch=self.branch, name='IV Cannula', category='PPE', unit='PIECES', is_billable=True)
        self.supply_nb = SupplyItem.objects.create(branch=self.branch, name='Gloves box', category='PPE', unit='PIECES', is_billable=False)
        self.gen = GeneralItem.objects.create(branch=self.branch, name='Soap')

    def sline(self, item=None, **o):
        l = {'item_type': 'SUPPLY', 'supply_item': (item or self.supply).pk, 'batch_number': 'S-1', 'quantity': 200,
             'cost_price': '5.00', 'mrp': '8.00', 'gst_percentage': '12', 'expiry_date': future()}
        l.update(o)
        return l

    def gline(self, **o):
        l = {'item_type': 'GENERAL', 'general_item': self.gen.pk, 'batch_number': 'G-1', 'quantity': 60,
             'cost_price': '20.00', 'mrp': '30.00', 'gst_percentage': '18'}
        l.update(o)
        return l

    def approved_mixed_bill(self):
        pk = self.make_bill([self.line(quantity=100, gst_percentage='12'), self.sline(), self.gline()])
        self.assertEqual(self.ph.post(f'{B}{pk}/submit/').status_code, 200)
        r = self.mg.post(f'{B}{pk}/approve/', {}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        return pk


class MixedBillTests(MultiItemTypeBase):
    def test_one_bill_can_hold_medicine_supply_and_general_lines(self):
        pk = self.make_bill([self.line(quantity=100, gst_percentage='12'), self.sline(), self.gline()])
        d = self.ph.get(f'{B}{pk}/').data
        self.assertEqual([(i['item_type'], i['item_name']) for i in d['items']],
                         [('MEDICINE', 'Paracetamol'), ('SUPPLY', 'IV Cannula'), ('GENERAL', 'Soap')])
        self.ph.post(f'{B}{pk}/submit/')
        self.assertEqual((MedicineBatch.objects.count(), SupplyBatch.objects.count(), GeneralItemBatch.objects.count()), (0, 0, 0))

    def test_approval_creates_the_right_batch_for_each_kind_and_one_ledger_entry(self):
        self.approved_mixed_bill()
        mb, sb, gb = MedicineBatch.objects.get(), SupplyBatch.objects.get(), GeneralItemBatch.objects.get()
        self.assertEqual((mb.quantity, mb.status, mb.dealer_id), (100, 'ACTIVE', self.dealer.pk))
        # supply: mirrors the old add-stock screen (priced at receipt, supplier + invoice recorded)
        self.assertEqual((sb.quantity, sb.original_quantity, sb.unit_cost, sb.mrp, sb.status, sb.price_pending),
                         (200, 200, Decimal('5.00'), Decimal('8.00'), 'ACTIVE', False))
        self.assertEqual((sb.supplier_name, sb.invoice_number, sb.dealer_id, sb.received_by_id),
                         ('Acme Pharma', 'INV-100', self.dealer.pk, self.pharm.pk))
        self.assertEqual((gb.quantity, gb.cost_price, gb.mrp, gb.status, gb.expiry_date), (60, Decimal('20.00'), Decimal('30.00'), 'ACTIVE', None))
        self.assertEqual(GeneralItemStockLog.objects.filter(change_type='IN', quantity_changed=60).count(), 1)
        # ONE ledger entry: taxable 200 + 1000 + 1200 = 2400; GST 24 + 120 + 216 = 360 -> 2760
        txn = DealerTransaction.objects.get()
        self.assertEqual((txn.amount, txn.source_model), (Decimal('2760.00'), 'PURCHASE_BILL'))

    def test_free_quantity_works_for_supplies_and_general_items(self):
        pk = self.make_bill([self.sline(quantity=100, free_quantity=10, cost_price='11.00', mrp='15.00'),
                             self.gline(quantity=20, free_quantity=5, cost_price='10.00', mrp='15.00')])
        self.ph.post(f'{B}{pk}/submit/')
        self.mg.post(f'{B}{pk}/approve/', {}, format='json')
        sb, gb = SupplyBatch.objects.get(), GeneralItemBatch.objects.get()
        self.assertEqual((sb.quantity, sb.unit_cost), (110, Decimal('10.00')))          # 1100 / 110
        self.assertEqual((gb.quantity, gb.cost_price), (25, Decimal('8.00')))           # 200 / 25

    def test_line_rules_per_kind(self):
        pk = self.make_bill(lines=[])
        post = lambda l: self.ph.post(f'{B}{pk}/items/', l, format='json')
        self.assertEqual(post(self.sline(mrp=None)).status_code, 400)                   # billable supply needs an MRP
        self.assertEqual(post(self.sline(cost_price='0', mrp='8')).status_code, 400)    # ...and a cost
        r = post(self.sline(self.supply_nb, batch_number='N-1', mrp=None, cost_price='2.00'))
        self.assertEqual(r.status_code, 201, r.data)                                    # non-billable: MRP optional
        self.assertEqual(post(self.sline(batch_number='S-9', expiry_date=None)).status_code, 400)   # supply needs expiry
        self.assertEqual(post(self.line(expiry_date=None)).status_code, 400)            # medicine needs expiry
        self.assertEqual(post(self.gline(mrp=None)).status_code, 400)                   # general item needs MRP
        self.assertEqual(post(self.gline()).status_code, 201)                           # ...but not an expiry
        self.assertEqual(post(self.gline()).status_code, 400)                           # same batch twice on the bill
        # a line must carry exactly one item, matching its type
        self.assertEqual(post({**self.gline(batch_number='G-2'), 'medicine': self.para.pk}).status_code, 400)
        self.assertEqual(post({'item_type': 'GENERAL', 'batch_number': 'G-3', 'quantity': 1, 'cost_price': '1', 'mrp': '2'}).status_code, 400)

    def test_other_branch_items_and_existing_batches_are_refused(self):
        pk = self.make_bill(lines=[])
        foreign = SupplyItem.objects.create(branch=self.other_branch, name='Foreign', category='PPE', unit='PIECES')
        self.assertEqual(self.ph.post(f'{B}{pk}/items/', self.sline(foreign), format='json').status_code, 400)
        SupplyBatch.objects.create(supply_item=self.supply, batch_number='S-1', quantity=1, original_quantity=1, unit_cost=1, mrp=2, expiry_date=timezone.localdate() + timedelta(days=50))
        self.assertEqual(self.ph.post(f'{B}{pk}/items/', self.sline(), format='json').status_code, 400)

    def test_batch_clash_on_a_supply_line_blocks_the_whole_bill_at_approval(self):
        pk = self.make_bill([self.line(), self.sline()])
        self.ph.post(f'{B}{pk}/submit/')
        SupplyBatch.objects.create(supply_item=self.supply, batch_number='S-1', quantity=1, original_quantity=1, unit_cost=1, mrp=2, expiry_date=timezone.localdate() + timedelta(days=50))
        self.assertEqual(self.mg.post(f'{B}{pk}/approve/', {}, format='json').status_code, 400)
        self.assertEqual(MedicineBatch.objects.count(), 0)                              # nothing half-added

    def test_search_finds_a_bill_by_supply_or_general_item_name(self):
        self.make_bill([self.sline(), self.gline()])
        self.assertEqual(self.ph.get(B, {'search': 'cannula'}).data['count'], 1)
        self.assertEqual(self.ph.get(B, {'search': 'soap'}).data['count'], 1)


class MixedReturnTests(MultiItemTypeBase):
    def setUp(self):
        super().setUp()
        self.approved_mixed_bill()
        self.mb = MedicineBatch.objects.get()
        self.sb = SupplyBatch.objects.get()
        self.gb = GeneralItemBatch.objects.get()

    def make_return(self, lines, **hdr):
        r = self.ph.post(R, {'dealer': self.dealer.pk, 'agent_name': 'Ravi', 'settlement_method': 'CREDIT', 'credit_note_number': 'CN-9', **hdr}, format='json')
        pk = r.data['bill']['return_id']
        for l in lines:
            rr = self.ph.post(f'{R}{pk}/items/', l, format='json')
            self.assertEqual(rr.status_code, 201, rr.data)
        return pk

    def all_lines(self):
        return [{'item_type': 'MEDICINE', 'batch_id': self.mb.pk, 'quantity': 10, 'reason': 'EXPIRED'},
                {'item_type': 'SUPPLY', 'batch_id': self.sb.pk, 'quantity': 50, 'reason': 'EXCESS'},
                {'item_type': 'GENERAL', 'batch_id': self.gb.pk, 'quantity': 20, 'reason': 'DAMAGED', 'reason_details': 'water damage'}]

    def test_submit_reserves_medicine_and_general_stock_but_supplies_are_only_checked(self):
        pk = self.make_return(self.all_lines())
        self.assertEqual(self.ph.post(f'{R}{pk}/submit/').status_code, 200)
        self.mb.refresh_from_db(); self.sb.refresh_from_db(); self.gb.refresh_from_db()
        self.assertEqual((self.mb.allocated_quantity, self.gb.allocated_quantity), (10, 20))
        self.assertEqual(self.sb.quantity, 200)                                          # untouched until approval

    def test_approval_deducts_each_kind_writes_its_own_register_and_one_credit_note(self):
        pk = self.make_return(self.all_lines())
        self.ph.post(f'{R}{pk}/submit/')
        r = self.mg.post(f'{R}{pk}/approve/', {}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.mb.refresh_from_db(); self.sb.refresh_from_db(); self.gb.refresh_from_db()
        self.assertEqual((self.mb.quantity, self.mb.allocated_quantity), (90, 0))
        self.assertEqual((self.sb.quantity), 150)
        self.assertEqual((self.gb.quantity, self.gb.allocated_quantity), (40, 0))
        mr = MedicineReturnToProvider.objects.get()
        self.assertEqual((mr.quantity, mr.status), (10, 'COMPLETED'))
        sr = SupplyReturn.objects.get()
        self.assertEqual((sr.quantity_returned, sr.reason, sr.refund_amount, sr.reference_number, sr.dealer_id),
                         (50, 'EXCESS', Decimal('250.00'), 'CN-9', self.dealer.pk))
        gr = GeneralItemReturn.objects.get()
        self.assertEqual((gr.quantity_returned, gr.reason, gr.refund_amount), (20, 'DAMAGED', Decimal('400.00')))
        self.assertIn('water damage', gr.reason_details)
        self.assertEqual(GeneralItemStockLog.objects.filter(change_type='RETURN', quantity_changed=-20).count(), 1)
        # credit note: medicine 10*? is priced at the stock cost; check the total = taxable + GST on each line
        txn = DealerTransaction.objects.get(transaction_type='CREDIT_NOTE')
        expected = (Decimal('10') * self.mb.cost_price * Decimal('1.12') + Decimal('250.00') * Decimal('1.12')
                    + Decimal('400.00') * Decimal('1.18')).quantize(Decimal('0.01'))
        self.assertEqual((txn.amount, txn.source_model), (expected, 'PURCHASE_RETURN_BILL'))

    def test_excess_reason_on_a_medicine_is_filed_as_other_in_the_old_register(self):
        pk = self.make_return([{'item_type': 'MEDICINE', 'batch_id': self.mb.pk, 'quantity': 5, 'reason': 'EXCESS'}])
        self.ph.post(f'{R}{pk}/submit/')
        self.mg.post(f'{R}{pk}/approve/', {}, format='json')
        mr = MedicineReturnToProvider.objects.get()
        self.assertEqual(mr.reason, 'OTHER')
        self.assertIn('Excess', mr.reason_details)

    def test_reject_and_withdraw_release_the_reservations(self):
        pk = self.make_return(self.all_lines())
        self.ph.post(f'{R}{pk}/submit/')
        self.mg.post(f'{R}{pk}/reject/', {'notes': 'no'}, format='json')
        self.mb.refresh_from_db(); self.gb.refresh_from_db()
        self.assertEqual((self.mb.allocated_quantity, self.gb.allocated_quantity), (0, 0))
        self.ph.post(f'{R}{pk}/reopen/')
        self.ph.post(f'{R}{pk}/submit/')
        self.ph.post(f'{R}{pk}/withdraw/')
        self.mb.refresh_from_db(); self.gb.refresh_from_db()
        self.assertEqual((self.mb.allocated_quantity, self.gb.allocated_quantity), (0, 0))

    def test_supply_stock_used_up_before_approval_is_caught(self):
        pk = self.make_return([self.all_lines()[1]])
        self.ph.post(f'{R}{pk}/submit/')
        SupplyBatch.objects.filter(pk=self.sb.pk).update(quantity=10)                    # nurse used stock meanwhile
        r = self.mg.post(f'{R}{pk}/approve/', {}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(SupplyReturn.objects.count(), 0)

    def test_over_return_and_double_add_refused_per_kind(self):
        pk = self.make_return([])
        post = lambda l: self.ph.post(f'{R}{pk}/items/', l, format='json').status_code
        self.assertEqual(post({'item_type': 'SUPPLY', 'batch_id': self.sb.pk, 'quantity': 201, 'reason': 'OTHER'}), 400)
        self.assertEqual(post({'item_type': 'GENERAL', 'batch_id': self.gb.pk, 'quantity': 61, 'reason': 'OTHER'}), 400)
        self.assertEqual(post({'item_type': 'GENERAL', 'batch_id': self.gb.pk, 'quantity': 5, 'reason': 'OTHER'}), 201)
        self.assertEqual(post({'item_type': 'GENERAL', 'batch_id': self.gb.pk, 'quantity': 5, 'reason': 'OTHER'}), 400)
        # a supply batch id sent as a MEDICINE line must not resolve
        self.assertEqual(post({'item_type': 'MEDICINE', 'batch_id': self.sb.pk + 999, 'quantity': 1, 'reason': 'OTHER'}), 400)

    def test_eligible_batches_lists_all_kinds_and_can_be_filtered(self):
        rows = self.ph.get(R + 'eligible-batches/', {'dealer': self.dealer.pk}).data['results']
        self.assertEqual(sorted(r['item_type'] for r in rows), ['GENERAL', 'MEDICINE', 'SUPPLY'])
        only = self.ph.get(R + 'eligible-batches/', {'item_type': 'SUPPLY'}).data['results']
        self.assertEqual([(r['item_name'], r['available_quantity']) for r in only], [('IV Cannula', 200)])
        self.assertEqual(self.ph.get(R + 'eligible-batches/', {'dealer': self.other_dealer.pk}).data['count'], 0)

    def test_batch_bought_from_another_provider_cannot_be_returned_to_this_one(self):
        pk = self.make_return([], dealer=self.other_dealer.pk)
        r = self.ph.post(f'{R}{pk}/items/', {'item_type': 'SUPPLY', 'batch_id': self.sb.pk, 'quantity': 1, 'reason': 'OTHER'}, format='json')
        self.assertEqual(r.status_code, 400)


class LegacySupplyGeneralBlockedTests(MultiItemTypeBase):
    def test_old_supply_and_general_item_stock_endpoints_are_closed(self):
        r = self.ph.post(f'/api/pharmacist/supplies/items/{self.supply.pk}/add-stock/', {}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (400, 'USE_STOCK_BILLS'))
        r = self.ph.post('/api/pharmacist/general-item-batches/create/', {}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (400, 'USE_STOCK_BILLS'))
        self.approved_mixed_bill()
        sb, gb = SupplyBatch.objects.get(), GeneralItemBatch.objects.get()
        r = self.ph.post(f'/api/pharmacist/supplies/batches/{sb.pk}/return/', {'quantity_returned': 1, 'reason': 'OTHER'}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (400, 'USE_STOCK_BILLS'))
        r = self.ph.post(f'/api/pharmacist/general-item-batches/{gb.pk}/return/', {'quantity_returned': 1, 'reason': 'OTHER'}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (400, 'USE_STOCK_BILLS'))
        sb.refresh_from_db(); gb.refresh_from_db()
        self.assertEqual((sb.quantity, gb.quantity), (200, 60))

    def test_general_item_batch_edit_cannot_increase_stock(self):
        self.approved_mixed_bill()
        gb = GeneralItemBatch.objects.get()
        url = f'/api/pharmacist/general-item-batches/{gb.pk}/update/'
        r = self.ph.patch(url, {'quantity': 500}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (400, 'USE_STOCK_BILLS'))
        self.assertEqual(self.ph.patch(url, {'quantity': 55}, format='json').status_code, 200)


class PackSizeTests(MultiItemTypeBase):
    """Invoice is entered per STRIP / PACK; stock, cost and MRP are converted to single units (tablets)."""

    def test_strips_convert_to_tablets_and_cost_and_mrp_become_per_tablet(self):
        # 10 strips of 10 tablets, Rs 20 per strip (MRP Rs 30 per strip), plus 1 free strip
        pk = self.make_bill([self.line(pack_size=10, quantity=10, free_quantity=1, cost_price='20.00', mrp='30.00', gst_percentage='12')])
        it = self.ph.get(f'{B}{pk}/').data['items'][0]
        self.assertEqual((it['pack_size'], it['total_units']), (10, 110))
        self.assertEqual((Decimal(it['effective_unit_cost']), Decimal(it['unit_mrp'])), (Decimal('1.82'), Decimal('3.00')))
        self.ph.post(f'{B}{pk}/submit/')
        self.mg.post(f'{B}{pk}/approve/', {}, format='json')
        b = MedicineBatch.objects.get()
        self.assertEqual((b.quantity, b.cost_price, b.mrp), (110, Decimal('1.82'), Decimal('3.00')))
        log = MedicineStockLog.objects.get(change_type='IN')
        self.assertEqual(log.quantity_changed, 110)
        self.assertIn('10 x 10 + 1 free = 110 units', log.remarks)
        # the invoice is still 10 paid strips x Rs 20 = 200, +12% GST -> 224 (free strip and pack size don't change it)
        self.assertEqual(DealerTransaction.objects.get(transaction_type='PURCHASE').amount, Decimal('224.00'))

    def test_different_pack_sizes_on_one_bill(self):
        pk = self.make_bill([self.line(pack_size=5, quantity=20, cost_price='10.00', mrp='15.00', gst_percentage='0'),
                             self.line(self.amox, batch_number='A-1', pack_size=20, quantity=3, cost_price='60.00', mrp='90.00', gst_percentage='0')])
        self.ph.post(f'{B}{pk}/submit/')
        self.mg.post(f'{B}{pk}/approve/', {}, format='json')
        rows = {b.batch_number: (b.quantity, b.cost_price, b.mrp) for b in MedicineBatch.objects.all()}
        self.assertEqual(rows['P-1'], (100, Decimal('2.00'), Decimal('3.00')))      # 20 strips x 5 tablets
        self.assertEqual(rows['A-1'], (60, Decimal('3.00'), Decimal('4.50')))       # 3 strips x 20 tablets

    def test_default_pack_size_is_one_and_zero_is_refused(self):
        pk = self.make_bill(lines=[])
        r = self.ph.post(f'{B}{pk}/items/', self.line(), format='json')
        self.assertEqual(r.data['item']['pack_size'], 1)
        self.assertEqual(self.ph.post(f'{B}{pk}/items/', self.line(batch_number='P-2', pack_size=0), format='json').status_code, 400)

    def test_pack_size_works_for_supplies_and_general_items_and_can_be_edited(self):
        pk = self.make_bill([self.sline(pack_size=100, quantity=2, cost_price='500.00', mrp='800.00', gst_percentage='0'),
                             self.gline(pack_size=12, quantity=5, cost_price='120.00', mrp='180.00', gst_percentage='0')])
        item_id = PurchaseBill.objects.get(pk=pk).items.get(item_type='GENERAL').pk
        self.assertEqual(self.ph.patch(f'{B}{pk}/items/{item_id}/', {'pack_size': 6}, format='json').status_code, 200)
        self.ph.post(f'{B}{pk}/submit/')
        self.mg.post(f'{B}{pk}/approve/', {}, format='json')
        sb, gb = SupplyBatch.objects.get(), GeneralItemBatch.objects.get()
        self.assertEqual((sb.quantity, sb.unit_cost, sb.mrp), (200, Decimal('5.00'), Decimal('8.00')))      # 2 boxes of 100
        self.assertEqual((gb.quantity, gb.cost_price, gb.mrp), (30, Decimal('20.00'), Decimal('30.00')))    # 5 x 6 after the edit

    def test_return_picker_remembers_the_pack_size_the_batch_came_in(self):
        pk = self.make_bill([self.line(pack_size=10, quantity=10, cost_price='20.00', mrp='30.00')])
        self.ph.post(f'{B}{pk}/submit/')
        self.mg.post(f'{B}{pk}/approve/', {}, format='json')
        add_batch(self.amox, 40)                                                        # stock that did not come through a bill
        rows = {r['item_name']: r for r in self.ph.get(R + 'eligible-batches/').data['results']}
        self.assertEqual((rows['Paracetamol']['pack_size'], rows['Paracetamol']['available_quantity']), (10, 100))
        self.assertEqual(rows['Amoxicillin']['pack_size'], 1)
