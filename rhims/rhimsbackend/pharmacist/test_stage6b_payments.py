"""
Stage 6B tests — payment ledger, settlement, deposits, receipts, cancel-and-refund, reconciliation.

    python manage.py test pharmacist.test_stage6b_payments

NOTE: the "two payments at once" case is proved here by the re-read-after-lock rule (the second payment sees the first);
a true two-thread race needs MySQL row locks and is part of the staging run (D70).
"""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.test import override_settings
from django.utils import timezone

from administration.models import AuditLog
from clinical.services import ClinicalError
from clinical.test_support import add_batch, make_medicine, make_staff
from clinical.tests import client
from pharmacist import payments as pay
from pharmacist.models import (
    Cancellation, Payment, PharmacyBill, PharmacyBillAdministeredItem, PharmacyBillMedicineItem, RefundRequest, StayAccount,
    _recalculate_bill_totals,
)
from pharmacist.test_stay_billing import ON, StayBillBase, ist

D = Decimal
P = '/api/pharmacist/'


class LedgerBase(StayBillBase):
    def setUp(self):
        super().setUp()
        self.mgr = client(self.w.manager)
        self.w.pharm2, _ = make_staff(self.w.branch, 'Pharmacist')
        self.ph2 = client(self.w.pharm2)
        self.adm = client(self.w.admin)

    def stay_bill(self, lines=1):
        """An ISSUED day bill: each procedure line is 100.00 (no GST)."""
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 10, 14, 0)):
            line = None
            for _ in range(lines):
                line = self.proc_done(ist(2026, 3, 10, 13, 0))
        self.job(ist(2026, 3, 11, 0, 5))
        bill = line.bill
        r = self.ph.post(f'{P}stay-bills/{bill.pk}/issue/')
        self.assertEqual(r.status_code, 200, r.data)
        bill.refresh_from_db()
        return bill

    def std_bill(self, items=((10, 'medicine'),), discount='0', gst='0', status='COMPLETED', age_seconds=0):
        batch = add_batch(make_medicine(self.w.branch), 100)
        batch.gst_percentage = D(gst)
        batch.save()
        b = PharmacyBill.objects.create(patient=self.w.patient, branch=self.w.branch, consultation=self.w.cons, bill_status='DRAFT')
        for qty, _ in items:
            PharmacyBillMedicineItem.objects.create(bill=b, batch=batch, quantity=qty)
        b.discount_amount = D(discount)
        b.save(update_fields=['discount_amount'])
        _recalculate_bill_totals(b)
        PharmacyBill.objects.filter(pk=b.pk).update(bill_status=status, created_at=timezone.now() - timedelta(seconds=age_seconds))
        b.refresh_from_db()
        return b, batch

    def pay_(self, bill, amount, method='CASH', **kw):
        return self.ph.post(f'{P}payments/pay/', {'bill_id': bill.pk, 'amount': str(amount), 'method': method, **kw}, format='json')


class PartialPaymentTests(LedgerBase):
    def test_partial_then_full_payment_balance_and_receipts(self):
        bill = self.stay_bill()
        self.assertEqual(bill.total_amount, D('100.00'))
        r = self.pay_(bill, '40')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['bill']['payment_state'], 'PARTIAL')
        self.assertEqual((r.data['bill']['paid'], r.data['bill']['balance']), ('40.00', '60.00'))
        self.assertEqual(r.data['payment']['receipt_number'], 'TVM-REC-0001')
        bill.refresh_from_db()
        self.assertEqual(bill.bill_status, 'COMPLETED')
        r = self.pay_(bill, '60')
        self.assertEqual(r.data['bill']['payment_state'], 'PAID')
        self.assertEqual(r.data['payment']['receipt_number'], 'TVM-REC-0002')
        bill.refresh_from_db()
        self.assertEqual((bill.bill_status, bill.payment_status), ('PAID', 'PAID'))

    def test_overpayment_is_blocked_and_nothing_is_recorded(self):
        bill = self.stay_bill()
        self.assertEqual(self.pay_(bill, '100.01').status_code, 400)
        self.pay_(bill, '70')
        r = self.pay_(bill, '70')                                   # second payment re-reads the balance after the first
        self.assertEqual((r.status_code, r.data['code']), (400, 'overpayment'))
        self.assertEqual(Payment.objects.filter(bill=bill).count(), 1)

    def test_upi_needs_reference_and_card_is_accepted(self):
        bill = self.stay_bill(lines=2)
        r = self.pay_(bill, '10', 'UPI')
        self.assertEqual((r.status_code, r.data['code']), (400, 'upi_reference_required'))
        self.assertEqual(self.pay_(bill, '10', 'UPI', upi_reference='UPI123').status_code, 201)
        self.assertEqual(self.pay_(bill, '10', 'CARD').status_code, 201)
        self.assertEqual(self.pay_(bill, '10', 'CHEQUE').status_code, 400)

    def test_amount_must_be_positive_two_decimals(self):
        bill = self.stay_bill()
        for bad in ('0', '-5', '10.005', 'abc'):
            self.assertEqual(self.pay_(bill, bad).status_code, 400, bad)

    def test_retry_with_same_key_records_once(self):
        bill = self.stay_bill()
        a = self.pay_(bill, '30', client_key='k1')
        b = self.pay_(bill, '30', client_key='k1')
        self.assertEqual((a.status_code, b.status_code), (201, 200))
        self.assertEqual(a.data['payment']['payment_id'], b.data['payment']['payment_id'])
        self.assertEqual(Payment.objects.filter(bill=bill).count(), 1)

    def test_unissued_bill_cannot_be_paid(self):
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 10, 14, 0)):
            line = self.proc_done(ist(2026, 3, 10, 13, 0))
        self.assertEqual(self.pay_(line.bill, '10').data['code'], 'not_issued')

    def test_paying_a_stay_bill_never_touches_stock(self):
        bill = self.stay_bill()
        before = list(MedicineStock())
        self.pay_(bill, '100')
        self.assertEqual(before, list(MedicineStock()))

    def test_paid_bill_lines_are_locked_and_partly_paid_bill_too(self):
        bill = self.stay_bill()
        line = bill.procedure_items.first()
        self.pay_(bill, '10')
        r = self.ph.post(f'{P}treatment-lines/procedure/{line.pk}/void/', {'reason': 'x'}, format='json')
        self.assertEqual(r.status_code, 409, r.data)

    def test_pharmacy_and_reception_collect_stay_bills_nurse_doctor_manager_cannot(self):
        bill = self.stay_bill()
        for c in (self.nur, self.doc, self.mgr):
            self.assertEqual(c.post(f'{P}payments/pay/', {'bill_id': bill.pk, 'amount': '10', 'method': 'CASH'}, format='json').status_code, 403)
        r = self.rec.post(f'{P}payments/pay/', {'bill_id': bill.pk, 'amount': '10', 'method': 'CASH'}, format='json')    # reception collects stay bills
        self.assertEqual(r.status_code, 201, r.data)

    def test_reception_never_collects_a_prescribed_medicines_bill_or_a_refund(self):
        from pharmacist.models import PharmacyBill
        bill = self.stay_bill()
        PharmacyBill.objects.filter(pk=bill.pk).update(bill_kind='STANDARD')                   # a prescribed-medicines bill
        r = self.rec.post(f'{P}payments/pay/', {'bill_id': bill.pk, 'amount': '10', 'method': 'CASH'}, format='json')
        self.assertEqual(r.status_code, 403, r.data)
        self.assertEqual(self.rec.post(f'{P}payments/settle/', {'bill_ids': [bill.pk], 'amount': '10', 'method': 'CASH'}, format='json').status_code, 403)
        PharmacyBill.objects.filter(pk=bill.pk).update(bill_kind='TREATMENT')
        self.assertEqual(self.rec.post(f'{P}bills/{bill.pk}/cancel-refund/', {'scope': 'ALL'}, format='json').status_code, 403)   # refunds stay with the pharmacy
        self.assertEqual(Payment.objects.filter(bill=bill).count(), 0)

    def test_mark_paid_routes_stay_bill_through_the_ledger(self):
        bill = self.stay_bill()
        r = self.ph.post(f'{P}bills/{bill.pk}/mark-paid/', {'payment_method': 'CASH'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        p = Payment.objects.get(bill=bill)
        self.assertEqual((p.amount, p.kind, p.method), (D('100.00'), 'PAYMENT', 'CASH'))
        bill.refresh_from_db()
        self.assertEqual(bill.payment_state, 'PAID')

    def test_payment_is_audited(self):
        bill = self.stay_bill()
        self.pay_(bill, '25')
        self.assertTrue(AuditLog.objects.filter(description__contains='Payment TVM-REC-').exists())


def MedicineStock():
    from pharmacist.models import MedicineBatch
    return MedicineBatch.objects.order_by('pk').values_list('pk', 'quantity')


class LegacyAndMedicinesBillTests(LedgerBase):
    def test_legacy_paid_bill_needs_no_ledger_rows(self):
        b, _ = self.std_bill()
        PharmacyBill.objects.filter(pk=b.pk).update(bill_status='PAID', payment_status='PAID')
        b.refresh_from_db()
        self.assertEqual(pay.paid_amount(b), b.total_amount)
        self.assertEqual(pay.balance(b), D('0'))
        self.assertFalse(Payment.objects.exists())
        self.assertIsNone(b.payment_state)

    def test_medicines_bill_paid_via_mark_paid_gets_a_receipt_and_is_dispensed(self):
        b, batch = self.std_bill(items=((10, 'm'),))
        r = self.ph.post(f'{P}bills/{b.pk}/mark-paid/', {'payment_method': 'CASH'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        b.refresh_from_db(); batch.refresh_from_db()
        self.assertEqual((b.bill_status, batch.quantity), ('PAID', 90))
        self.assertEqual(Payment.objects.get(bill=b).amount, D('20.00'))

    def test_medicines_bill_is_all_or_nothing(self):
        b, _ = self.std_bill()
        r = self.pay_(b, '5')
        self.assertEqual((r.status_code, r.data['code']), (400, 'full_payment_required'))

    def test_old_cancel_path_stays_blocked_for_paid_and_for_money_received(self):
        b, _ = self.std_bill()
        self.ph.post(f'{P}bills/{b.pk}/mark-paid/', {'payment_method': 'CASH'}, format='json')
        r = self.ph.post(f'{P}bills/{b.pk}/cancel/', {'reason': 'x'}, format='json')
        self.assertEqual(r.status_code, 400)
        bill = self.stay_bill()
        self.pay_(bill, '10')
        r = self.ph.post(f'{P}bills/{bill.pk}/cancel/', {'reason': 'x'}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (400, 'refund_required'))


class DepositTests(LedgerBase):
    def deposit(self, amount='500', method='CASH', **kw):
        return self.rec.post('/api/reception/deposits/', {'consultation_id': self.w.cons.pk, 'amount': amount, 'method': method, **kw}, format='json')

    def test_deposit_gets_dep_receipt_and_reduces_stay_balance(self):
        bill = self.stay_bill()
        before = sb_summary(self.w.cons)
        r = self.deposit('60')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['payment']['receipt_number'], 'TVM-DEP-0001')
        after = sb_summary(self.w.cons)
        self.assertEqual(before['balance'] - after['balance'], D('60'))
        self.assertEqual(after['deposits_unapplied'], D('60'))

    def test_only_reception_takes_deposits_and_upi_needs_reference(self):
        self.stay_bill()
        self.assertEqual(self.ph.post('/api/reception/deposits/', {'consultation_id': self.w.cons.pk, 'amount': '5', 'method': 'CASH'}, format='json').status_code, 403)
        self.assertEqual(self.deposit('5', 'UPI').status_code, 400)
        self.assertEqual(self.deposit('5', 'UPI', upi_reference='U1').status_code, 201)
        self.assertEqual(self.deposit('5', 'CARD').status_code, 201)

    def test_apply_deposit_pays_bill_without_cash_and_lists_on_statement(self):
        bill = self.stay_bill()
        self.deposit('150')
        r = self.ph.post(f'{P}payments/apply-deposit/', {'bill_id': bill.pk, 'amount': '100'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        bill.refresh_from_db()
        self.assertEqual((bill.payment_state, bill.bill_status), ('PAID', 'PAID'))
        self.assertFalse(Payment.objects.filter(bill=bill).exists())
        self.assertEqual(pay.account_deposits(self.w.cons.pk), (D('150'), D('50')))
        over = self.ph.post(f'{P}payments/apply-deposit/', {'bill_id': bill.pk, 'amount': '100'}, format='json')
        self.assertEqual(over.status_code, 409)

    def test_cannot_apply_more_than_the_deposit(self):
        bill = self.stay_bill()
        self.deposit('30')
        r = self.ph.post(f'{P}payments/apply-deposit/', {'bill_id': bill.pk, 'amount': '40'}, format='json')
        self.assertEqual(r.data['code'], 'deposit_short')

    def test_deposit_retry_key(self):
        self.stay_bill()
        a, b = self.deposit('20', client_key='d1'), self.deposit('20', client_key='d1')
        self.assertEqual(Payment.objects.filter(kind='ADVANCE_DEPOSIT').count(), 1)
        self.assertEqual(b.status_code, 200)

    def test_reception_sees_deposit_receipts_and_stay_bill_payment_receipts_but_not_refunds(self):
        bill = self.stay_bill()
        d = self.deposit('20').data['payment']
        self.pay_(bill, '10')
        paid = Payment.objects.get(bill=bill)
        self.assertEqual(self.rec.get(f'{P}payments/receipt/{d["payment_id"]}/').status_code, 200)
        self.assertEqual(self.rec.get(f'{P}payments/receipt/{paid.pk}/').status_code, 200)       # a payment on a stay bill
        self.assertEqual(self.ph.get(f'{P}payments/receipt/{paid.pk}/').status_code, 200)
        self.assertEqual(self.nur.get(f'{P}payments/receipt/{paid.pk}/').status_code, 403)


def sb_summary(cons):
    from pharmacist import stay_billing as sb
    return sb.account_summary(cons)


class SettlementTests(LedgerBase):
    def test_one_collection_two_bills_two_receipts(self):
        stay = self.stay_bill()
        med, _ = self.std_bill()                                      # 20.00
        r = self.ph.post(f'{P}payments/settle/', {'bill_ids': [med.pk, stay.pk], 'amount': '70', 'method': 'CASH', 'client_key': 's1'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        rows = {p['bill_id']: p for p in r.data['payments']}
        self.assertEqual((rows[med.pk]['amount'], rows[stay.pk]['amount']), ('20.00', '50.00'))
        self.assertNotEqual(rows[med.pk]['receipt_number'], rows[stay.pk]['receipt_number'])
        self.assertEqual(rows[med.pk]['settlement_id'], rows[stay.pk]['settlement_id'])
        med.refresh_from_db(); stay.refresh_from_db()
        self.assertEqual((med.bill_status, stay.payment_state), ('PAID', 'PARTIAL'))
        again = self.ph.post(f'{P}payments/settle/', {'bill_ids': [med.pk, stay.pk], 'amount': '70', 'method': 'CASH', 'client_key': 's1'}, format='json')
        self.assertEqual(again.status_code, 200)
        self.assertEqual(Payment.objects.count(), 2)

    def test_cashier_can_adjust_the_split_but_not_split_a_medicines_bill(self):
        stay = self.stay_bill()
        med, _ = self.std_bill()
        body = {'bill_ids': [med.pk, stay.pk], 'amount': '70', 'method': 'CASH'}
        r = self.ph.post(f'{P}payments/settle/', {**body, 'split': {str(med.pk): '10', str(stay.pk): '60'}}, format='json')
        self.assertEqual(r.data['code'], 'full_payment_required')
        r = self.ph.post(f'{P}payments/settle/', {**body, 'split': {str(med.pk): '0', str(stay.pk): '70'}}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        med.refresh_from_db()
        self.assertEqual(med.bill_status, 'COMPLETED')                  # untouched: still waiting

    def test_split_must_add_up_and_stay_inside_balances(self):
        stay = self.stay_bill()
        med, _ = self.std_bill()
        body = {'bill_ids': [med.pk, stay.pk], 'amount': '70', 'method': 'CASH'}
        self.assertEqual(self.ph.post(f'{P}payments/settle/', {**body, 'split': {str(med.pk): '20', str(stay.pk): '40'}}, format='json').data['code'], 'split_mismatch')
        self.assertEqual(self.ph.post(f'{P}payments/settle/', {**body, 'amount': '200'}, format='json').status_code, 400)
        self.assertFalse(Payment.objects.exists())

    def test_failed_medicines_dispense_rolls_the_whole_collection_back(self):
        stay = self.stay_bill()
        med, batch = self.std_bill()
        type(batch).objects.filter(pk=batch.pk).update(quantity=1)
        r = self.ph.post(f'{P}payments/settle/', {'bill_ids': [med.pk, stay.pk], 'amount': '70', 'method': 'CASH'}, format='json')
        self.assertEqual(r.status_code, 400, r.data)
        self.assertFalse(Payment.objects.exists())

    def test_settlement_page_data(self):
        stay = self.stay_bill()
        med, _ = self.std_bill()
        r = self.ph.get(f'{P}payments/settlement/{self.w.cons.pk}/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual([b['bill_id'] for b in r.data['medicines']], [med.pk])
        self.assertEqual([b['bill_id'] for b in r.data['treatment']], [stay.pk])


class RefundTests(LedgerBase):
    def cancel(self, c, bill, **body):
        return c.post(f'{P}bills/{bill.pk}/cancel-refund/', {'reason': 'wrong item', **body}, format='json')

    def paid_std(self, **kw):
        b, batch = self.std_bill(**kw)
        self.assertEqual(self.ph.post(f'{P}bills/{b.pk}/mark-paid/', {'payment_method': 'CASH'}, format='json').status_code, 200)
        b.refresh_from_db()
        return b, batch

    def test_window_edges(self):
        for age, expect in ((299, 201), (301, 202)):
            b, _ = self.paid_std(age_seconds=age)
            r = self.cancel(self.ph, b, scope='BILL')
            self.assertEqual(r.status_code, expect, (age, r.data))

    @override_settings(REFUND_WINDOW_MINUTES=10)
    def test_window_is_a_setting(self):
        b, _ = self.paid_std(age_seconds=400)
        self.assertEqual(self.cancel(self.ph, b, scope='BILL').status_code, 201)

    def test_whole_bill_inside_window_refunds_cancels_and_restores_stock(self):
        b, batch = self.paid_std(items=((10, 'm'),))
        batch.refresh_from_db(); self.assertEqual(batch.quantity, 90)
        r = self.cancel(self.ph, b, scope='BILL')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['amount_refunded'], '20.00')
        b.refresh_from_db(); batch.refresh_from_db()
        self.assertEqual((b.bill_status, batch.quantity), ('CANCELLED', 100))
        ref = Payment.objects.get(bill=b, kind='REFUND')
        self.assertEqual((ref.amount, ref.receipt_number), (D('20.00'), 'TVM-RFD-0001'))
        c = Cancellation.objects.get(bill=b)
        self.assertTrue(c.within_window)
        self.assertEqual(pay.cash_net(b), D('0'))
        self.assertEqual(pay.reconcile(), [])

    def test_pharmacist_blocked_after_window_manager_approves_not_self(self):
        b, batch = self.paid_std(items=((10, 'm'),), age_seconds=600)
        r = self.cancel(self.ph, b, scope='BILL')
        self.assertEqual(r.status_code, 202)
        rid = r.data['request_id']
        self.assertEqual(self.ph.post(f'{P}refund-requests/{rid}/approve/').status_code, 403)
        self.assertEqual(self.ph2.post(f'{P}refund-requests/{rid}/approve/').status_code, 403)
        b.refresh_from_db(); self.assertEqual(b.bill_status, 'PAID')
        r = self.mgr.post(f'{P}refund-requests/{rid}/approve/', {'stock_actions': {f'medicine:{b.medicine_items.first().pk}': 'RETURN_TO_STOCK'}}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        b.refresh_from_db(); batch.refresh_from_db()
        self.assertEqual((b.bill_status, batch.quantity), ('CANCELLED', 100))
        c = Cancellation.objects.get(bill=b)
        self.assertEqual((c.requested_by_id, c.approved_by_id, c.within_window), (self.w.pharm.pk, self.w.manager.pk, False))
        self.assertTrue(AuditLog.objects.filter(description__contains='Cancel & refund').filter(description__contains='approved by').exists())

    def test_after_approval_default_is_write_off_stock_not_restored(self):
        b, batch = self.paid_std(items=((10, 'm'),), age_seconds=600)
        rid = self.cancel(self.ph, b, scope='BILL').data['request_id']
        self.mgr.post(f'{P}refund-requests/{rid}/approve/', {}, format='json')
        batch.refresh_from_db()
        self.assertEqual(batch.quantity, 90)
        self.assertEqual(Cancellation.objects.get(bill=b).detail[0]['stock'], 'WRITE_OFF')

    def test_admin_cannot_approve_own_request_and_rejection_changes_nothing(self):
        b, _ = self.paid_std(age_seconds=600)
        rid = self.cancel(self.adm, b, scope='BILL').data['request_id']
        self.assertEqual(self.adm.post(f'{P}refund-requests/{rid}/approve/').status_code, 403)
        self.assertEqual(self.mgr.post(f'{P}refund-requests/{rid}/reject/', {'note': 'no'}, format='json').status_code, 200)
        b.refresh_from_db()
        self.assertEqual(b.bill_status, 'PAID')
        self.assertEqual(self.mgr.post(f'{P}refund-requests/{rid}/approve/').status_code, 409)
        self.assertFalse(Payment.objects.filter(kind='REFUND').exists())

    def test_item_refund_maths_gst_and_proportional_discount(self):
        # one batch (mrp 2, GST 10% — whole numbers: SQLite truncates fractional GST sums, MySQL does not).
        # A = 10 x 2 = 20.00, B = 5 x 2 = 10.00, subtotal 30.00, GST 3.00, discount 6.00 -> total 27.00
        batch = add_batch(make_medicine(self.w.branch), 100)
        batch.gst_percentage = D('10'); batch.save()
        b = PharmacyBill.objects.create(patient=self.w.patient, branch=self.w.branch, consultation=self.w.cons, bill_status='DRAFT')
        a = PharmacyBillMedicineItem.objects.create(bill=b, batch=batch, quantity=10)
        PharmacyBillMedicineItem.objects.create(bill=b, batch=batch, quantity=5)
        b.discount_amount = D('6.00'); b.save(update_fields=['discount_amount'])
        _recalculate_bill_totals(b)
        PharmacyBill.objects.filter(pk=b.pk).update(bill_status='COMPLETED')
        b.refresh_from_db()
        self.assertEqual(b.total_amount, D('27.00'))
        self.ph.post(f'{P}bills/{b.pk}/mark-paid/', {'payment_method': 'CASH'}, format='json')
        r = self.cancel(self.ph, b, scope='ITEMS', items=[{'kind': 'medicine', 'line_id': a.pk}])
        self.assertEqual(r.status_code, 201, r.data)
        # line A: 20.00 + GST 2.00 - discount share 6.00 x 20/30 = 4.00  => 18.00
        self.assertEqual(r.data['amount_refunded'], '18.00')
        b.refresh_from_db(); batch.refresh_from_db()
        self.assertEqual((b.total_amount, b.discount_amount), (D('9.00'), D('2.00')))
        self.assertEqual((pay.paid_amount(b), pay.balance(b)), (D('9.00'), D('0')))
        self.assertEqual(b.bill_status, 'PAID')
        self.assertEqual(batch.quantity, 100 - 15 + 10)                                    # only the cancelled line returned
        a.refresh_from_db(); self.assertTrue(a.cancelled)
        self.assertEqual(pay.reconcile(), [])

    def test_preview_quote_matches_the_refund(self):
        b, _ = self.paid_std(items=((10, 'm'), (4, 'm')))
        line = b.medicine_items.first()
        q = self.cancel(self.ph, b, scope='ITEMS', items=[{'kind': 'medicine', 'line_id': line.pk}], preview=True)
        self.assertEqual(q.data['refund_amount'], '20.00')
        r = self.cancel(self.ph, b, scope='ITEMS', items=[{'kind': 'medicine', 'line_id': line.pk}])
        self.assertEqual(r.data['amount_refunded'], q.data['refund_amount'])

    def test_cancelling_every_line_is_a_whole_bill_cancel(self):
        b, _ = self.paid_std(items=((10, 'm'), (4, 'm')))
        r = self.cancel(self.ph, b, scope='ITEMS', items=[{'kind': 'medicine', 'line_id': i.pk} for i in b.medicine_items.all()])
        b.refresh_from_db()
        self.assertEqual((r.status_code, b.bill_status, pay.cash_net(b)), (201, 'CANCELLED', D('0')))

    def test_bedside_line_refund_voids_line_no_stock_restored(self):
        bill = self.stay_bill(lines=2)                                  # 200.00
        self.pay_(bill, '150')
        stock = list(MedicineStock())
        line = bill.procedure_items.first()
        r = self.cancel(self.ph, bill, scope='ITEMS', items=[{'kind': 'procedure', 'line_id': line.pk}])
        self.assertEqual(r.status_code, 201, r.data)
        bill.refresh_from_db(); line.refresh_from_db()
        self.assertTrue(line.voided)
        self.assertEqual(bill.total_amount, D('100.00'))
        self.assertEqual(r.data['amount_refunded'], '50.00')            # paid 150, bill now 100
        self.assertEqual((bill.payment_state, bill.bill_status), ('PAID', 'PAID'))
        self.assertEqual(stock, list(MedicineStock()))
        self.assertEqual(Cancellation.objects.get(bill=bill).detail[0]['stock'], 'RELEASED_UNBILLED')

    def test_partially_paid_bill_item_cancel_that_needs_no_refund(self):
        bill = self.stay_bill(lines=2)
        self.pay_(bill, '50')
        line = bill.procedure_items.first()
        r = self.cancel(self.ph, bill, scope='ITEMS', items=[{'kind': 'procedure', 'line_id': line.pk}])
        self.assertEqual((r.status_code, r.data['amount_refunded']), (201, '0.00'))
        self.assertFalse(Payment.objects.filter(kind='REFUND').exists())
        bill.refresh_from_db()
        self.assertEqual(bill.payment_state, 'PARTIAL')

    def test_bill_payments_endpoint_lists_lines_with_refund_amounts_and_countdown(self):
        b, _ = self.paid_std(items=((10, 'm'), (4, 'm')))
        r = self.ph.get(f'{P}payments/bill/{b.pk}/')
        self.assertEqual([x['amount'] for x in r.data['lines']], ['20.00', '8.00'])
        self.assertTrue(0 < r.data['bill']['refund_window_seconds_left'] <= 300)
        old, _ = self.paid_std(age_seconds=900)
        self.assertEqual(self.ph.get(f'{P}payments/bill/{old.pk}/').data['bill']['refund_window_seconds_left'], 0)

    def test_nothing_paid_means_no_refund_flow(self):
        b, _ = self.std_bill()
        self.assertEqual(self.cancel(self.ph, b, scope='BILL').data['code'], 'nothing_paid')

    def test_double_refund_is_blocked(self):
        b, _ = self.paid_std()
        self.cancel(self.ph, b, scope='BILL')
        self.assertEqual(self.cancel(self.ph, b, scope='BILL').status_code, 409)
        self.assertEqual(Payment.objects.filter(kind='REFUND').count(), 1)

    def test_reason_required_and_roles(self):
        b, _ = self.paid_std()
        self.assertEqual(self.ph.post(f'{P}bills/{b.pk}/cancel-refund/', {'scope': 'BILL'}, format='json').data['code'], 'reason_required')
        self.assertEqual(self.rec.post(f'{P}bills/{b.pk}/cancel-refund/', {'scope': 'BILL', 'reason': 'x'}, format='json').status_code, 403)
        self.assertEqual(self.mgr.get(f'{P}refund-requests/').status_code, 200)
        self.assertEqual(self.rec.get(f'{P}refund-requests/').status_code, 403)

    def test_whole_stay_bill_refund_returns_deposit_part_to_deposit(self):
        bill = self.stay_bill()
        self.rec.post('/api/reception/deposits/', {'consultation_id': self.w.cons.pk, 'amount': '30', 'method': 'CASH'}, format='json')
        self.ph.post(f'{P}payments/apply-deposit/', {'bill_id': bill.pk, 'amount': '30'}, format='json')
        self.pay_(bill, '70')
        r = self.cancel(self.ph, bill, scope='BILL')
        self.assertEqual((r.status_code, r.data['amount_refunded']), (201, '70.00'))
        self.assertEqual(pay.account_deposits(self.w.cons.pk), (D('30'), D('30')))
        self.assertEqual(pay.reconcile(), [])


class ReconcileAndMisc(LedgerBase):
    def test_reconcile_is_clean_after_normal_activity_and_flags_tampering(self):
        bill = self.stay_bill()
        self.pay_(bill, '40')
        self.assertEqual(self.mgr.get(f'{P}payments/reconcile/').data, {'ok': True, 'problems': []})
        PharmacyBill.objects.filter(pk=bill.pk).update(payment_state='PAID')
        r = self.mgr.get(f'{P}payments/reconcile/')
        self.assertFalse(r.data['ok'])
        self.assertEqual(self.ph.get(f'{P}payments/reconcile/').status_code, 403)

    def test_payment_rows_cannot_be_zero_or_negative(self):
        from django.db import IntegrityError, transaction
        bill = self.stay_bill()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Payment.objects.create(branch=self.w.branch, kind='PAYMENT', amount=D('0'), method='CASH', collection_point='PHARMACY', receipt_number='X', bill=bill)

    def test_receipt_print_data_has_no_internal_only_fields(self):
        bill = self.stay_bill()
        p = self.pay_(bill, '40').data['payment']
        data = self.ph.get(f'{P}payments/receipt/{p["payment_id"]}/').data
        self.assertEqual((data['title'], data['amount'], data['bill']['balance']), ('Payment Receipt', '40.00', '60.00'))
        text = str(data).lower()
        for banned in ('change', 'margin', 'cost_price', 'internal'):
            self.assertNotIn(banned, text)

    def test_reception_stay_list_shows_paid_balance_and_cleared_badge(self):
        bill = self.stay_bill()
        rows = self.rec.get('/api/reception/stay-bills/stays/').data['results']
        self.assertFalse(rows[0]['cleared'])
        self.ph.post(f'{P}bills/{bill.pk}/mark-paid/', {'payment_method': 'CASH'}, format='json')
        row = self.rec.get('/api/reception/stay-bills/stays/').data['results'][0]
        self.assertEqual((row['summary']['paid'], row['summary']['balance']), ('100.00', '0.00'))
        self.assertEqual(self.rec.post('/api/reception/stay-bills/stays/', {}).status_code, 405)

    def test_card_is_a_valid_method_on_reception_bills_and_prebookings(self):
        from reception.models import ConsultationBill, ConsultationPreBooking
        for model in (ConsultationBill, ConsultationPreBooking):
            self.assertIn('CARD', dict(model._meta.get_field('payment_method').choices))
            self.assertIn('CASH', dict(model._meta.get_field('payment_method').choices))

    def test_management_reconcile_command(self):
        import io
        from django.core.management import call_command
        out = io.StringIO()
        call_command('reconcile_payments', stdout=out)
        self.assertIn('consistent', out.getvalue().lower())


class DepositRefundAndReportTests(LedgerBase):
    def deposit(self, amount):
        return self.rec.post('/api/reception/deposits/', {'consultation_id': self.w.cons.pk, 'amount': amount, 'method': 'CASH'}, format='json')

    def test_unused_deposit_can_be_refunded_with_a_receipt_but_not_more(self):
        self.stay_bill()
        self.deposit('100')
        body = {'consultation_id': self.w.cons.pk, 'amount': '40', 'method': 'CASH', 'reason': 'discharged'}
        r = self.ph.post(f'{P}payments/refund-deposit/', body, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['payment']['receipt_number'], 'TVM-RFD-0001')
        self.assertEqual(r.data['deposits']['unapplied'], '60.00')
        over = self.ph.post(f'{P}payments/refund-deposit/', {**body, 'amount': '61'}, format='json')
        self.assertEqual(over.data['code'], 'deposit_short')
        self.assertEqual(self.ph.post(f'{P}payments/refund-deposit/', {**body, 'reason': ''}, format='json').data['code'], 'reason_required')
        self.assertEqual(self.rec.post(f'{P}payments/refund-deposit/', body, format='json').status_code, 403)
        rec = self.ph.get(f'{P}payments/receipt/{r.data["payment"]["payment_id"]}/')
        self.assertEqual((rec.data['title'], rec.data['reason']), ('Deposit Refund Note', 'discharged'))
        self.assertEqual(pay.reconcile(), [])

    def test_refunded_deposit_cannot_be_applied_to_a_bill(self):
        bill = self.stay_bill()
        self.deposit('100')
        self.ph.post(f'{P}payments/refund-deposit/', {'consultation_id': self.w.cons.pk, 'amount': '100', 'method': 'CASH', 'reason': 'x'}, format='json')
        r = self.ph.post(f'{P}payments/apply-deposit/', {'bill_id': bill.pk, 'amount': '10'}, format='json')
        self.assertEqual(r.data['code'], 'deposit_short')

    def test_collections_report_is_cash_basis_and_counts_refunds_once(self):
        bill = self.stay_bill(lines=2)                                  # 200
        self.deposit('50')
        self.pay_(bill, '120', 'CARD')
        line = bill.procedure_items.first()
        self.ph.post(f'{P}bills/{bill.pk}/cancel-refund/', {'scope': 'ITEMS', 'items': [{'kind': 'procedure', 'line_id': line.pk}], 'reason': 'x', 'method': 'CARD'}, format='json')
        r = self.mgr.get(f'{P}payments/collections/')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['totals'], {'PAYMENT': '120.00', 'ADVANCE_DEPOSIT': '50.00', 'REFUND': '20.00', 'NET': '150.00'})
        self.assertEqual(r.data['by_method']['PAYMENT']['CARD'], '120.00')
        self.assertEqual(self.ph.get(f'{P}payments/collections/').status_code, 403)
        self.assertEqual(self.mgr.get(f'{P}payments/collections/?from=bad').status_code, 400)
        past = self.mgr.get(f'{P}payments/collections/?from=2020-01-01&to=2020-01-02')
        self.assertEqual(past.data['totals']['NET'], '0.00')


@ON   # the test builds a StayBillBase by hand (below), which bypasses that class's own @ON — so enable the same billing flags here
class ParallelPaymentTests(__import__('django.test', fromlist=['TransactionTestCase']).TransactionTestCase):
    """The real two-connection race. Needs row locks, so it runs on MySQL (staging, D70) and is skipped on SQLite."""

    def test_two_simultaneous_payments_cannot_both_succeed(self):
        import threading
        from django.db import connection, connections
        if connection.vendor != 'mysql':
            self.skipTest('needs MySQL row locks (run on staging)')
        from pharmacist.test_stay_billing import StayBillBase
        base = StayBillBase('setUp'); base.setUp()
        bill = LedgerBase.stay_bill(base)
        results = []

        def pay_it():
            try:
                pay.record_payment(base.w.pharm, bill.pk, '70', 'CASH')
                results.append('ok')
            except ClinicalError as e:
                results.append(e.code)
            finally:
                connections.close_all()
        ts = [threading.Thread(target=pay_it) for _ in range(2)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(sorted(results), ['ok', 'overpayment'])
        self.assertEqual(Payment.objects.filter(bill=bill).count(), 1)
