"""
Stage 6D tests — manager-approved patient credit.

    python manage.py test pharmacist.test_stage6d_credit
"""
import json
from decimal import Decimal

from administration.models import AuditLog
from clinical.test_support import make_staff
from clinical.tests import client
from pharmacist import credit as cr
from pharmacist import payments as pay
from pharmacist.models import CreditAccount, CreditBill, CreditRequest, Payment, PharmacyBill
from pharmacist.test_stage6b_payments import LedgerBase, P

D = Decimal
BANNED = ('change due', 'change_due', 'return ', 'credit')      # nothing credit-related on a printable bill


class CreditBase(LedgerBase):
    def setUp(self):
        super().setUp()
        self.w.recep, _ = make_staff(self.w.branch, 'Receptionist')
        self.rec = client(self.w.recep)

    def tearDown(self):
        from django.core.cache import cache
        cache.clear()                                            # keep this module's request counts from throttling the tests that run after it
        super().tearDown()

    def ask(self, bills, who=None, **kw):
        body = {'bill_ids': [b.pk for b in bills], 'reason': 'Family will pay on salary day', 'responsible_name': 'Ravi', 'responsible_phone': '9000000001',
                'responsible_relation': 'Brother', **kw}
        return (who or self.ph).post(f'{P}credit/requests/', body, format='json')

    def approved(self, bills, **kw):
        r = self.ask(bills, **kw)
        self.assertEqual(r.status_code, 201, r.data)
        d = self.mgr.post(f"{P}credit/requests/{r.data['request_id']}/approve/", {}, format='json')
        self.assertEqual(d.status_code, 200, d.data)
        return CreditAccount.objects.get(pk=d.data['account_id'])

    def credit_pay(self, acc, amount, method='CASH', **kw):
        return self.ph.post(f'{P}credit/accounts/{acc.pk}/pay/', {'amount': str(amount), 'method': method, **kw}, format='json')


class ApprovalTests(CreditBase):
    def test_pharmacist_and_reception_can_ask(self):
        b = self.stay_bill()
        self.assertEqual(self.ask([b]).status_code, 201)
        b2 = self.stay_bill(lines=2)
        self.assertEqual(self.ask([b2], who=self.rec).status_code, 201)

    def test_only_a_manager_can_approve_or_reject(self):
        r = self.ask([self.stay_bill()])
        rid = r.data['request_id']
        for who in (self.ph, self.ph2, self.rec, self.adm):
            self.assertEqual(who.post(f'{P}credit/requests/{rid}/approve/', {}, format='json').status_code, 403)
            self.assertEqual(who.post(f'{P}credit/requests/{rid}/reject/', {}, format='json').status_code, 403)
        self.assertFalse(CreditAccount.objects.exists())
        self.assertEqual(self.mgr.post(f'{P}credit/requests/{rid}/approve/', {}, format='json').status_code, 200)

    def test_requester_cannot_approve_own_request(self):
        b = self.stay_bill()
        req = cr.request_credit(self.w.manager, [b.pk], 'x', 'Ravi', '9', 'Brother')           # service level: even a manager who asked cannot decide it
        with self.assertRaises(Exception) as cm:
            cr.approve(self.w.manager, req.pk)
        self.assertEqual(getattr(cm.exception, 'code', ''), 'self_approval')
        with self.assertRaises(Exception) as cm:
            cr.reject(self.w.manager, req.pk)
        self.assertEqual(getattr(cm.exception, 'code', ''), 'self_approval')

    def test_responsible_person_and_reason_are_required(self):
        b = self.stay_bill()
        for k in ('reason', 'responsible_name', 'responsible_phone', 'responsible_relation'):
            r = self.ask([b], **{k: ''})
            self.assertEqual(r.status_code, 400, k)

    def test_approval_moves_balance_to_credit_and_covers_the_bill(self):
        b = self.stay_bill()                                    # 100.00
        self.pay_(b, '30')
        acc = self.approved([b])
        b.refresh_from_db()
        self.assertEqual((acc.approved_amount, acc.balance, acc.status), (D('70.00'), D('70.00'), 'OPEN'))      # only the unpaid part
        self.assertEqual(CreditBill.objects.get(bill=b).amount, D('70.00'))
        self.assertEqual((b.bill_status, b.payment_state), ('PAID', 'PAID'))
        self.assertEqual(pay.balance(b), D('0'))                # the gate sees it covered
        self.assertEqual(cr.covered_amount(b.consultation), D('70.00'))

    def test_reject_changes_nothing(self):
        b = self.stay_bill()
        rid = self.ask([b]).data['request_id']
        self.assertEqual(self.mgr.post(f'{P}credit/requests/{rid}/reject/', {'note': 'no'}, format='json').status_code, 200)
        b.refresh_from_db()
        self.assertEqual((b.bill_status, pay.balance(b)), ('COMPLETED', D('100.00')))
        self.assertFalse(CreditAccount.objects.exists())
        self.assertEqual(self.mgr.post(f'{P}credit/requests/{rid}/approve/', {}, format='json').status_code, 409)      # already decided

    def test_walkin_and_unissued_and_double_requests_are_refused(self):
        b = self.stay_bill()
        PharmacyBill.objects.filter(pk=b.pk).update(patient=None, is_walkin=True, walkin_name='Walk In')
        r = self.ask([b])
        self.assertEqual((r.status_code, r.data['code']), (400, 'patient_required'))
        PharmacyBill.objects.filter(pk=b.pk).update(patient=self.w.patient, is_walkin=False, walkin_name=None)
        PharmacyBill.objects.filter(pk=b.pk).update(bill_status='DRAFT')
        self.assertEqual(self.ask([b]).data['code'], 'not_payable')
        PharmacyBill.objects.filter(pk=b.pk).update(bill_status='COMPLETED')
        self.assertEqual(self.ask([b]).status_code, 201)
        self.assertEqual(self.ask([b]).data['code'], 'duplicate_request')

    def test_reception_consultation_bills_cannot_be_put_on_credit(self):
        from reception.models import ConsultationBill
        cb = ConsultationBill.objects.filter(patient=self.w.patient).first() or ConsultationBill.objects.first()
        ids = [cb.pk + 900000] if cb is None else [cb.pk + 900000]       # a consultation bill id is never a pharmacy bill: not found
        r = self.rec.post(f'{P}credit/requests/', {'bill_ids': ids, 'reason': 'x', 'responsible_name': 'a', 'responsible_phone': '1', 'responsible_relation': 'b'},
                          format='json')
        self.assertEqual(r.status_code, 404)
        self.assertFalse(CreditRequest.objects.exists())

    def test_audit_rows_name_both_people(self):
        b = self.stay_bill()
        self.approved([b])
        text = ' | '.join(AuditLog.objects.filter(description__icontains='credit').values_list('description', flat=True))
        self.assertIn(self.w.manager.username, text)
        self.assertIn('requested by', text)


class MedicinesBillOnCreditTests(CreditBase):
    def test_medicines_are_not_dispensed_until_approval(self):
        b, batch = self.std_bill()                              # 10 units, ₹20, unpaid
        self.ask([b])
        batch.refresh_from_db()
        self.assertEqual(batch.quantity, 100)                   # asking dispenses nothing
        self.assertEqual(PharmacyBill.objects.get(pk=b.pk).bill_status, 'COMPLETED')

    def test_approval_dispenses_once_through_the_existing_rule(self):
        b, batch = self.std_bill()
        acc = self.approved([b])
        b.refresh_from_db(); batch.refresh_from_db()
        self.assertEqual((b.bill_status, batch.quantity), ('PAID', 90))
        self.assertTrue(all(i.is_dispensed for i in b.medicine_items.all()))
        self.assertEqual(acc.approved_amount, D('20.00'))
        # paying the credit later dispenses nothing more
        self.assertEqual(self.credit_pay(acc, '20').status_code, 201)
        batch.refresh_from_db()
        self.assertEqual(batch.quantity, 90)

    def test_stock_short_rolls_the_whole_approval_back(self):
        b, batch = self.std_bill()
        type(batch).objects.filter(pk=batch.pk).update(quantity=3)
        rid = self.ask([b]).data['request_id']
        r = self.mgr.post(f'{P}credit/requests/{rid}/approve/', {}, format='json')
        self.assertEqual(r.status_code, 400, r.data)
        self.assertEqual(r.data['code'], 'dispense_failed')
        b.refresh_from_db()
        self.assertEqual((b.bill_status, CreditAccount.objects.count(), CreditRequest.objects.get(pk=rid).status), ('COMPLETED', 0, 'REQUESTED'))

    def test_medicines_bill_on_credit_cannot_also_be_paid_or_refunded_while_owed(self):
        b, _ = self.std_bill()
        self.approved([b])
        self.assertEqual(self.pay_(b, '20').status_code, 409)           # already covered
        r = self.ph.post(f'{P}bills/{b.pk}/cancel-refund/', {'scope': 'BILL', 'reason': 'x'}, format='json')
        self.assertEqual((r.status_code, r.data.get('code')), (409, 'on_credit'))


class CreditPaymentTests(CreditBase):
    def test_instant_partial_payments_any_time_no_approval(self):
        b = self.stay_bill()
        acc = self.approved([b])
        r1 = self.credit_pay(acc, '40')
        self.assertEqual(r1.status_code, 201, r1.data)
        self.assertEqual(D(r1.data['account']['balance']), D('60.00'))
        r2 = self.credit_pay(acc, '60', method='UPI', upi_reference='U1')
        self.assertEqual(r2.status_code, 201)
        acc.refresh_from_db()
        self.assertEqual((acc.balance, acc.status), (D('0.00'), 'CLOSED'))
        self.assertEqual(self.credit_pay(acc, '1').status_code, 409)
        self.assertEqual(CreditRequest.objects.count(), 1)               # no new request was needed
        self.assertEqual(pay.paid_amount(b), D('100.00'))               # the bill is now truly paid

    def test_only_the_pharmacy_collects_credit(self):
        acc = self.approved([self.stay_bill()])
        for who in (self.rec, self.mgr):
            self.assertEqual(who.post(f'{P}credit/accounts/{acc.pk}/pay/', {'amount': '10', 'method': 'CASH'}, format='json').status_code, 403)

    def test_oldest_bill_is_paid_first_with_a_receipt_each(self):
        old = self.stay_bill()                                  # 100
        newer, _ = self.std_bill()                              # 20, created later
        acc = self.approved([newer, old])
        r = self.credit_pay(acc, '110')
        self.assertEqual(r.status_code, 201, r.data)
        got = {p['bill_id']: D(p['amount']) for p in r.data['payments']}
        first = min([old, newer], key=lambda x: x.created_at)
        second = newer if first == old else old
        self.assertEqual(got[first.pk], D(str(pay.ZERO + (100 if first == old else 20))))
        self.assertEqual(sum(got.values()), D('110.00'))
        self.assertEqual(len({p['receipt_number'] for p in r.data['payments']}), len(r.data['payments']))
        self.assertEqual(CreditAccount.objects.get(pk=acc.pk).balance, D('10.00'))

    def test_overpayment_blocked_and_retry_key_never_double_records(self):
        acc = self.approved([self.stay_bill()])
        self.assertEqual(self.credit_pay(acc, '101').data['code'], 'overpayment')
        a = self.credit_pay(acc, '25', client_key='k-1')
        b = self.credit_pay(acc, '25', client_key='k-1')
        self.assertEqual((a.status_code, b.status_code), (201, 200))
        self.assertEqual(CreditAccount.objects.get(pk=acc.pk).balance, D('75.00'))
        self.assertEqual(Payment.objects.filter(credit_account=acc).count(), 1)

    def test_cash_above_the_amount_becomes_change_due_not_extra_credit_payment(self):
        acc = self.approved([self.stay_bill()])
        r = self.credit_pay(acc, '40', amount_received='100')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(D(r.data['change_due']['change_due']), D('60.00'))
        self.assertEqual(CreditAccount.objects.get(pk=acc.pk).balance, D('60.00'))

    def test_a_credit_bill_is_never_refunded_even_after_the_credit_is_paid(self):
        b = self.stay_bill()
        acc = self.approved([b])
        for _ in range(2):
            r = self.ph.post(f'{P}bills/{b.pk}/cancel-refund/', {'scope': 'BILL', 'reason': 'x'}, format='json')
            self.assertEqual((r.status_code, r.data.get('code')), (409, 'on_credit'))
            self.credit_pay(acc, '100') if _ == 0 else None            # second round: credit fully paid, still no refund
        self.assertEqual(Payment.objects.filter(bill=b, kind='REFUND').count(), 0)


class ReportsAndRulesTests(CreditBase):
    def test_reconcile_and_outstanding_report(self):
        b = self.stay_bill()
        acc = self.approved([b])
        self.credit_pay(acc, '30')
        self.assertEqual(cr.reconcile(), [])
        self.assertEqual(pay.reconcile(), [])                   # the existing ledger check still agrees
        r = self.mgr.get(f'{P}credit/reports/outstanding/')
        self.assertEqual((r.status_code, r.data['total']), (200, '70.00'))
        self.assertEqual(r.data['results'][0]['age_band'], '0-30')
        CreditAccount.objects.filter(pk=acc.pk).update(balance=D('10.00'))
        self.assertTrue(cr.reconcile())                         # tampering is caught
        self.assertFalse(self.mgr.get(f'{P}credit/reports/reconcile/').data['ok'])

    def test_statement_lists_bills_payments_and_responsible_person(self):
        acc = self.approved([self.stay_bill()])
        self.credit_pay(acc, '10')
        d = self.ph.get(f'{P}credit/accounts/{acc.pk}/').data
        self.assertEqual((d['responsible']['name'], len(d['payments']), len(d['bills'])), ('Ravi', 1, 1))

    def test_credit_is_still_owed_unlike_a_waiver(self):
        b = self.stay_bill()
        acc = self.approved([b])
        self.assertEqual(acc.balance, D('100.00'))              # nothing was cancelled
        self.assertEqual(cr.outstanding(CreditAccount.objects.all())['total'], '100.00')
        self.assertEqual(Payment.objects.filter(bill=b, kind='REFUND').count(), 0)
        # cash collected today is still zero: approving moved no money
        from django.utils import timezone
        from datetime import timedelta
        now = timezone.now()
        t = pay.collections(Payment.objects.all(), now - timedelta(days=1), now + timedelta(days=1))['totals']
        self.assertEqual(D(t['PAYMENT']), D('0'))

    def test_reception_sees_credit_status_read_only(self):
        b = self.stay_bill()
        acc = self.approved([b])
        r = self.rec.get(f'{P}credit/accounts/?patient_id={self.w.patient.pk}')
        self.assertEqual((r.status_code, len(r.data['results'])), (200, 1))
        self.assertEqual(self.rec.post(f'{P}credit/accounts/{acc.pk}/pay/', {'amount': '1', 'method': 'CASH'}, format='json').status_code, 403)

    def test_branch_scoping(self):
        from clinical.test_support import make_branch
        acc = self.approved([self.stay_bill()])
        other = make_branch('OTH2')
        ph3, _ = make_staff(other, 'Pharmacist')
        self.assertEqual(client(ph3).get(f'{P}credit/accounts/{acc.pk}/').status_code, 404)

    def test_no_printable_bill_payload_carries_credit_text(self):
        b = self.stay_bill()
        self.approved([b])
        for url in (f'{P}stay-bills/{b.pk}/document/?format=detailed', f'{P}stay-bills/{b.pk}/document/?format=summary'):
            r = self.ph.get(url)
            if r.status_code == 200:
                text = json.dumps(r.data, default=str).lower()
                self.assertNotIn('responsible', text)
                self.assertNotIn('credit_account', text)
