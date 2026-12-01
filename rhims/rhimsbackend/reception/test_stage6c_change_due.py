"""
Stage 6C tests — change due (excess cash). INTERNAL ONLY: nothing about it may be printed (R15).

    python manage.py test reception.test_stage6c_change_due
"""
import json
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.test import TransactionTestCase

from administration.models import AuditLog
from clinical.tests import client
from pharmacist import payments as pay
from pharmacist.models import Payment, PharmacyBill
from pharmacist.test_stage6b_payments import LedgerBase, P
from doctor.stay_test_support import make_patient
from reception import change_due as cdue
from reception.models import ChangeDue, ChangeDueAdjustment, ConsultationBill, ConsultationPreBooking

D = Decimal
R = '/api/reception/'
BANNED = ('change_due', 'changedue', 'amount_received', 'pending_change', 'change_due_notice', 'return ₹', 'to return', 'written_off')


class ChangeBase(LedgerBase):
    def pending_bill(self, fee='100', patient=None):
        patient = patient or make_patient(self.w.branch)
        patient.registration_fee_paid = True
        patient.save(update_fields=['registration_fee_paid'])
        return ConsultationBill.objects.create(branch=self.w.branch, patient=patient, doctor=self.w.doc, doctor_name='Dr. Test',
                                               consultation_type='NEW', consultation_fee=D(fee), payment_method='CASH')

    def pay_rec(self, bill, **body):
        return self.rec.post(f'{R}bills/{bill.pk}/pay/', {'payment_method': 'CASH', **body}, format='json')


class ReceptionBillTests(ChangeBase):
    def test_the_example_100_bill_500_received(self):
        bill = self.pending_bill()
        r = self.pay_rec(bill, amount_received='500')
        self.assertEqual(r.status_code, 200, r.data)
        bill.refresh_from_db()
        self.assertEqual((bill.payment_status, bill.total_amount), ('PAID', D('100.00')))
        cd = ChangeDue.objects.get()
        self.assertEqual((cd.amount_received, cd.bill_amount, cd.change_due, cd.status, cd.consultation_bill_id), (D('500'), D('100'), D('400'), 'PENDING', bill.pk))
        self.assertEqual(r.data['change_due_notice']['change_due']['change_due'], '400.00')
        self.assertTrue(AuditLog.objects.filter(description__contains='Change due #').exists())

    def test_default_behaves_exactly_as_before(self):
        bill = self.pending_bill()
        r = self.pay_rec(bill)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn('change_due_notice', r.data)
        self.assertFalse(ChangeDue.objects.exists())
        exact = self.pending_bill()
        self.assertEqual(self.pay_rec(exact, amount_received='100').status_code, 200)
        self.assertFalse(ChangeDue.objects.exists())

    def test_upi_and_card_must_equal_and_cash_cannot_be_short(self):
        for m, extra in (('UPI', {'upi_reference': 'U1'}), ('CARD', {})):
            b = self.pending_bill()
            r = self.rec.post(f'{R}bills/{b.pk}/pay/', {'payment_method': m, 'amount_received': '500', **extra}, format='json')
            self.assertEqual((r.status_code, r.data['code']), (400, 'received_mismatch'))
            b.refresh_from_db(); self.assertEqual(b.payment_status, 'PENDING')
        b = self.pending_bill()
        self.assertEqual(self.pay_rec(b, amount_received='60').data['code'], 'received_less')
        self.assertEqual(self.pay_rec(b, amount_received='abc').status_code, 400)
        b.refresh_from_db(); self.assertEqual(b.payment_status, 'PENDING')
        self.assertFalse(ChangeDue.objects.exists())

    def test_prebooking_pay_and_convert_create_change_due(self):
        import datetime
        pt = make_patient(self.w.branch)
        pt.registration_fee_paid = True; pt.save()
        bk = ConsultationPreBooking.objects.create(branch=self.w.branch, patient=pt, doctor=self.w.doc, consultation_type='NEW', consultation_fee=D('200'),
                                                   requested_date=datetime.date.today(), requested_time=datetime.time(10, 0), payment_method='CASH')
        r = self.rec.post(f'{R}prebookings/{bk.pk}/pay/', {'payment_method': 'CASH', 'amount_received': '500'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        cd = ChangeDue.objects.get(prebooking=bk)
        self.assertEqual((cd.bill_amount, cd.change_due), (D('200'), D('300')))
        self.assertEqual(r.data['change_due_notice']['change_due']['change_due'], '300.00')
        self.w.doc.consultation_fee = D('150'); self.w.doc.save()          # convert bills at the doctor's own rate
        bk2 = ConsultationPreBooking.objects.create(branch=self.w.branch, patient=pt, doctor=self.w.doc, consultation_type='NEW', consultation_fee=D('150'),
                                                    requested_date=datetime.date.today(), requested_time=datetime.time(11, 0), payment_method='CASH')
        r = self.rec.post(f'{R}prebookings/{bk2.pk}/convert/', {'payment_method': 'CASH', 'collect_payment': True, 'amount_received': '200'}, format='json')
        self.assertEqual(r.status_code, 200, (r.data, r.data.get('bill')))
        self.assertEqual(ChangeDue.objects.get(consultation_bill_id=r.data['bill']['bill_id']).change_due, D('50'))

    def test_prebooking_created_with_pay_now_and_excess_cash(self):
        import datetime
        pt = make_patient(self.w.branch)
        pt.registration_fee_paid = True; pt.save()
        body = {'booking_mode': 'CALL', 'consultation_type': 'NEW', 'patient': pt.pk, 'doctor': self.w.doc.pk, 'consultation_fee': '200',
                'requested_date': str(datetime.date.today()), 'requested_time': '10:00', 'pay_now': True, 'payment_method': 'CASH'}
        r = self.rec.post(f'{R}prebookings/', {**body, 'amount_received': '500'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['change_due_notice']['change_due']['change_due'], '300.00')
        self.assertEqual(ChangeDue.objects.get().change_due, D('300'))
        text = json.dumps(r.data['data'], default=str).lower()
        for banned in BANNED:
            self.assertNotIn(banned, text)
        n = ConsultationPreBooking.objects.count()
        bad = self.rec.post(f'{R}prebookings/', {**body, 'payment_method': 'UPI', 'amount_received': '500'}, format='json')
        self.assertEqual(bad.status_code, 400, bad.data)
        self.assertEqual(ConsultationPreBooking.objects.count(), n)           # rolled back — no half-saved booking
        plain = self.rec.post(f'{R}prebookings/', body, format='json')
        self.assertEqual(plain.status_code, 201)
        self.assertEqual(ChangeDue.objects.count(), 1)

    def test_use_pending_change_counts_toward_a_later_reception_bill(self):
        pt = make_patient(self.w.branch)
        self.pay_rec(self.pending_bill(patient=pt), amount_received='500')           # 400 pending
        b2 = self.pending_bill(patient=pt)
        r = self.pay_rec(b2, use_pending_change='80', amount_received='20')          # 100 bill: 80 from change, 20 cash
        self.assertEqual(r.status_code, 200, r.data)
        cd = ChangeDue.objects.get()
        self.assertEqual((cd.adjusted_amount, cd.status), (D('80'), 'PENDING'))
        self.assertEqual(cd.remaining, D('320'))
        self.assertEqual(ChangeDueAdjustment.objects.get().consultation_bill_id, b2.pk)
        b3 = self.pending_bill(patient=pt)
        r = self.pay_rec(b3, use_pending_change=True)                                  # fully covered, no cash
        self.assertEqual(r.status_code, 200)
        self.assertEqual(ChangeDue.objects.get().remaining, D('220'))
        b4 = self.pending_bill(patient=pt)
        self.assertEqual(self.pay_rec(b4, use_pending_change='1000').data['code'], 'beyond_remaining')
        b4.refresh_from_db(); self.assertEqual(b4.payment_status, 'PENDING')

    def test_fully_covered_bill_cannot_also_take_cash(self):
        pt = make_patient(self.w.branch)
        self.pay_rec(self.pending_bill(patient=pt), amount_received='500')
        b = self.pending_bill(patient=pt)
        self.assertEqual(self.pay_rec(b, use_pending_change=True, amount_received='50').status_code, 400)


class PharmacyTests(ChangeBase):
    def test_partial_stay_payment_with_excess_cash(self):
        bill = self.stay_bill()                                                   # 100
        r = self.pay_(bill, '40', amount_received='100')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual((r.data['bill']['paid'], r.data['change_due']['change_due']), ('40.00', '60.00'))
        self.assertEqual(pay.cash_net(bill), D('40'))                             # the ledger holds ONLY the applied amount
        self.assertEqual(Payment.objects.filter(bill=bill).count(), 1)
        self.assertEqual(pay.reconcile(), [])

    def test_overpayment_still_blocked_even_with_cash_received(self):
        bill = self.stay_bill()
        self.assertEqual(self.pay_(bill, '150', amount_received='500').data['code'], 'overpayment')
        self.assertFalse(ChangeDue.objects.exists())

    def test_upi_card_mismatch_and_short_cash_rejected_on_pharmacy(self):
        bill = self.stay_bill()
        self.assertEqual(self.pay_(bill, '40', 'CARD', amount_received='100').data['code'], 'received_mismatch')
        self.assertEqual(self.pay_(bill, '40', 'UPI', upi_reference='U', amount_received='100').data['code'], 'received_mismatch')
        self.assertEqual(self.pay_(bill, '40', amount_received='30').data['code'], 'received_less')
        self.assertEqual(Payment.objects.count(), 0)

    def test_settlement_and_deposit_excess(self):
        stay = self.stay_bill(); med, _ = self.std_bill()
        r = self.ph.post(f'{P}payments/settle/', {'bill_ids': [med.pk, stay.pk], 'amount': '70', 'method': 'CASH', 'amount_received': '100'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['change_due']['change_due'], '30.00')
        self.assertEqual(sum(D(p['amount']) for p in r.data['payments']), D('70'))
        d = self.rec.post(f'{R}deposits/', {'consultation_id': self.w.cons.pk, 'amount': '200', 'method': 'CASH', 'amount_received': '500'}, format='json')
        self.assertEqual((d.status_code, d.data['change_due']['change_due']), (201, '300.00'))
        self.assertEqual(pay.account_deposits(self.w.cons.pk)[0], D('200'))

    def test_retry_with_same_key_makes_one_change_due(self):
        bill = self.stay_bill()
        for _ in range(2):
            self.pay_(bill, '40', client_key='k9', amount_received='100')
        self.assertEqual(ChangeDue.objects.count(), 1)


class SettleTests(ChangeBase):
    def make_cd(self, received='500', fee='100'):
        bill = self.pending_bill(fee)
        self.pay_rec(bill, amount_received=received)
        return ChangeDue.objects.latest('pk')

    def test_return_partial_then_rest_then_blocked(self):
        cd = self.make_cd()
        r = self.rec.post(f'{R}change-due/{cd.pk}/return/', {'amount': '150', 'note': 'handed'}, format='json')
        self.assertEqual((r.status_code, r.data['change_due']['remaining'], r.data['change_due']['status']), (200, '250.00', 'PENDING'))
        r = self.ph.post(f'{R}change-due/{cd.pk}/return/', {}, format='json')                      # pharmacy may settle too; no amount = the rest
        self.assertEqual((r.data['change_due']['status'], r.data['change_due']['returned']), ('RETURNED', '400.00'))
        self.assertEqual(self.rec.post(f'{R}change-due/{cd.pk}/return/', {}, format='json').data['code'], 'already_settled')
        cd.refresh_from_db(); self.assertIsNotNone(cd.settled_at)

    def test_beyond_remaining_and_idempotent_retry(self):
        cd = self.make_cd()
        self.assertEqual(self.rec.post(f'{R}change-due/{cd.pk}/return/', {'amount': '401'}, format='json').data['code'], 'beyond_remaining')
        a = self.rec.post(f'{R}change-due/{cd.pk}/return/', {'amount': '100', 'client_key': 'r1'}, format='json')
        b = self.rec.post(f'{R}change-due/{cd.pk}/return/', {'amount': '100', 'client_key': 'r1'}, format='json')
        self.assertEqual((a.data['created'], b.data['created']), (True, False))
        cd.refresh_from_db(); self.assertEqual(cd.returned_amount, D('100'))

    def test_writeoff_is_manager_only_with_reason(self):
        cd = self.make_cd()
        for c in (self.rec, self.ph):
            self.assertEqual(c.post(f'{R}change-due/{cd.pk}/write-off/', {'reason': 'x'}, format='json').status_code, 403)
        self.assertEqual(self.mgr.post(f'{R}change-due/{cd.pk}/write-off/', {}, format='json').data['code'], 'reason_required')
        r = self.mgr.post(f'{R}change-due/{cd.pk}/write-off/', {'reason': 'old, patient not traceable'}, format='json')
        self.assertEqual((r.status_code, r.data['change_due']['status']), (200, 'WRITTEN_OFF'))

    def test_adjust_to_a_pharmacy_bill_partial_adjustments_sum(self):
        pt = self.w.patient
        bill_rc = ConsultationBill.objects.filter(patient=pt).first()
        cd = ChangeDue.objects.create(branch=self.w.branch, patient=pt, consultation_bill=bill_rc, amount_received=D('500'), bill_amount=D('100'), change_due=D('400'), collected_by=self.w.pharm)
        stay = self.stay_bill()                                                                       # 100, same patient as the stay
        r = self.ph.post(f'{R}change-due/{cd.pk}/adjust/', {'target': 'PHARMACY_BILL', 'bill_id': stay.pk, 'amount': '30'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        p = Payment.objects.get(pk=r.data['payment_id'])
        self.assertEqual((p.source, p.kind, p.amount), ('CHANGE_DUE_ADJUSTMENT', 'PAYMENT', D('30')))
        r = self.ph.post(f'{R}change-due/{cd.pk}/adjust/', {'target': 'PHARMACY_BILL', 'bill_id': stay.pk}, format='json')    # the rest of the bill
        self.assertEqual(r.status_code, 200, r.data)
        stay.refresh_from_db(); cd.refresh_from_db()
        self.assertEqual((stay.payment_state, stay.bill_status), ('PAID', 'PAID'))
        self.assertEqual((cd.adjusted_amount, cd.remaining, cd.status), (D('100'), D('300'), 'PENDING'))
        self.assertEqual(ChangeDueAdjustment.objects.filter(change_due=cd).count(), 2)
        self.assertEqual(pay.reconcile(), [])

    def test_adjust_beyond_balance_remaining_and_other_patient_blocked(self):
        cd = ChangeDue.objects.create(branch=self.w.branch, patient=self.w.patient, amount_received=D('150'), bill_amount=D('100'), change_due=D('50'), collected_by=self.w.pharm)
        stay = self.stay_bill()
        self.assertEqual(self.ph.post(f'{R}change-due/{cd.pk}/adjust/', {'target': 'PHARMACY_BILL', 'bill_id': stay.pk, 'amount': '51'}, format='json').data['code'], 'beyond_remaining')
        small = ChangeDue.objects.create(branch=self.w.branch, patient=self.w.patient, amount_received=D('500'), bill_amount=D('100'), change_due=D('400'), collected_by=self.w.pharm)
        self.pay_(stay, '90')
        self.assertEqual(self.ph.post(f'{R}change-due/{small.pk}/adjust/', {'target': 'PHARMACY_BILL', 'bill_id': stay.pk, 'amount': '20'}, format='json').data['code'], 'overpayment')
        other = ChangeDue.objects.create(branch=self.w.branch, patient=make_patient(self.w.branch), amount_received=D('500'), bill_amount=D('100'), change_due=D('400'), collected_by=self.w.pharm)
        self.assertEqual(self.ph.post(f'{R}change-due/{other.pk}/adjust/', {'target': 'PHARMACY_BILL', 'bill_id': stay.pk, 'amount': '5'}, format='json').data['code'], 'other_patient')

    def test_adjust_to_advance_deposit_moves_no_cash(self):
        cd = ChangeDue.objects.create(branch=self.w.branch, patient=self.w.patient, amount_received=D('500'), bill_amount=D('100'), change_due=D('400'), collected_by=self.w.pharm)
        r = self.rec.post(f'{R}change-due/{cd.pk}/adjust/', {'target': 'DEPOSIT', 'consultation_id': self.w.cons.pk, 'amount': '250'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        dep = Payment.objects.get(pk=r.data['payment_id'])
        self.assertEqual((dep.kind, dep.source, dep.receipt_number), ('ADVANCE_DEPOSIT', 'CHANGE_DUE_ADJUSTMENT', 'TVM-DEP-0001'))
        self.assertEqual(pay.account_deposits(self.w.cons.pk)[0], D('250'))

    def test_adjustment_is_not_cash_in_collections_or_the_drawer(self):
        cd = ChangeDue.objects.create(branch=self.w.branch, patient=self.w.patient, amount_received=D('500'), bill_amount=D('100'), change_due=D('400'), collected_by=self.w.pharm)
        stay = self.stay_bill()
        self.ph.post(f'{R}change-due/{cd.pk}/adjust/', {'target': 'PHARMACY_BILL', 'bill_id': stay.pk, 'amount': '100'}, format='json')
        c = self.mgr.get(f'{P}payments/collections/').data
        self.assertEqual(c['totals']['PAYMENT'], '0.00')
        self.assertEqual(c['pending_change_due'], '300.00')
        rep = self.mgr.get(f'{R}change-due/cash-report/').data
        self.assertEqual(rep['cash_in']['pharmacy_bills'], '0.00')

    def test_db_constraint_stops_over_settlement(self):
        cd = ChangeDue.objects.create(branch=self.w.branch, amount_received=D('150'), bill_amount=D('100'), change_due=D('50'), collected_by=self.w.pharm, walkin_name='W')
        with self.assertRaises(IntegrityError), transaction.atomic():
            ChangeDue.objects.filter(pk=cd.pk).update(returned_amount=D('30'), adjusted_amount=D('30'))

    def test_pending_list_and_badge_lookup(self):
        cd = self.make_cd()
        rows = self.rec.get(f'{R}change-due/pending/').data
        self.assertEqual((len(rows['results']), rows['total_remaining']), (1, '400.00'))
        self.assertEqual(self.rec.get(f'{R}change-due/lookup/?patient_id={cd.patient_id}').data['pending_change_due'], '400.00')
        self.assertEqual(self.rec.get(f'{R}change-due/lookup/?bill_id={cd.consultation_bill_id}').data['pending_change_due'], '400.00')
        self.assertEqual(self.rec.get(f'{R}change-due/lookup/').status_code, 400)
        self.assertEqual(self.nur.get(f'{R}change-due/pending/').status_code, 403)
        self.rec.post(f'{R}change-due/{cd.pk}/return/', {}, format='json')
        self.assertEqual(self.rec.get(f'{R}change-due/pending/').data['results'], [])

    def test_walkin_pharmacy_bill_keeps_the_name(self):
        b, _ = self.std_bill()
        PharmacyBill.objects.filter(pk=b.pk).update(patient=None, is_walkin=True, walkin_name='Ravi')
        r = self.pay_(b, '20', amount_received='50')
        self.assertEqual(r.status_code, 201, r.data)
        cd = ChangeDue.objects.get()
        self.assertEqual((cd.patient_id, cd.walkin_name, cd.change_due), (None, 'Ravi', D('30')))
        self.assertEqual(self.rec.get(f'{R}change-due/lookup/?walkin_name=ravi').data['pending_change_due'], '30.00')


class PrivacyAndReportTests(ChangeBase):
    def _no_leak(self, payload, where):
        text = json.dumps(payload, default=str).lower()
        for banned in BANNED:
            self.assertNotIn(banned, text, f"{banned!r} leaked into {where}")

    def test_no_print_or_patient_facing_payload_carries_change_due(self):
        bill = self.pending_bill()
        self.pay_rec(bill, amount_received='500')
        stay = self.stay_bill()
        p = self.pay_(stay, '40', amount_received='100')
        dep = self.rec.post(f'{R}deposits/', {'consultation_id': self.w.cons.pk, 'amount': '50', 'method': 'CASH', 'amount_received': '80'}, format='json')
        cd = ChangeDue.objects.filter(pharmacy_bill=stay).first()
        self.ph.post(f'{R}change-due/{ChangeDue.objects.first().pk}/adjust/', {'target': 'DEPOSIT', 'consultation_id': self.w.cons.pk, 'amount': '10'}, format='json')
        self._no_leak(self.rec.get(f'{R}bills/{bill.pk}/').data, 'consultation bill detail (print page source)')
        self._no_leak(self.rec.get(f'{R}bills/').data, 'consultation bill list')
        for pid in Payment.objects.values_list('pk', flat=True):
            self._no_leak(self.ph.get(f'{P}payments/receipt/{pid}/').data, f'receipt {pid}')
        for dpid in Payment.objects.filter(kind='ADVANCE_DEPOSIT').values_list('pk', flat=True):
            self._no_leak(self.rec.get(f'{R}deposits/receipt/{dpid}/').data, 'deposit receipt')
        issued = [b.pk for b in PharmacyBill.objects.filter(bill_kind__in=('INTERIM', 'FINAL', 'TOPUP', 'TREATMENT', 'OP_TREATMENT')).exclude(bill_status__in=('OPEN', 'DRAFT'))]
        for bid in issued:
            for layout in ('detailed', 'summary'):
                self._no_leak(self.ph.get(f'{P}stay-bills/{bid}/document/?layout={layout}').data, 'stay bill document')
                self._no_leak(self.rec.get(f'{R}stay-bills/{bid}/document/?layout={layout}').data, 'reception stay bill document')
        self._no_leak(self.rec.get(f'{R}pharmacy-bills/').data, 'reception pharmacy-bill list')

    def test_stay_account_and_ledger_dicts_do_not_expose_change_due(self):
        stay = self.stay_bill()
        self.pay_(stay, '40', amount_received='100')
        self._no_leak(self.ph.get(f'{P}payments/bill/{stay.pk}/').data, 'bill payment history')
        self._no_leak(self.ph.get(f'{P}payments/settlement/{self.w.cons.pk}/').data, 'settlement page')

    def test_cash_report_shows_pending_apart_and_drawer_reconciles(self):
        b1 = self.pending_bill('100'); self.pay_rec(b1, amount_received='500')                   # +500 in, 400 owed
        stay = self.stay_bill(); self.pay_(stay, '40', amount_received='100')                    # +100 in, 60 owed
        cd1 = ChangeDue.objects.get(consultation_bill=b1)
        self.rec.post(f'{R}change-due/{cd1.pk}/return/', {'amount': '150'}, format='json')       # -150 out
        rep = self.mgr.get(f'{R}change-due/cash-report/').data
        self.assertEqual(rep['cash_in']['pharmacy_bills'], '40.00')
        self.assertEqual(rep['cash_in']['consultation_bills'], '100.00')
        self.assertEqual(rep['cash_in']['excess_received'], '460.00')
        self.assertEqual(rep['cash_out']['change_returned'], '150.00')
        self.assertEqual(rep['expected_in_drawer'], '450.00')                                   # 640 in - 150 returned - 0 refunds... see below
        self.assertEqual(rep['pending_change_due']['amount_owed_to_patients'], '310.00')
        self.assertEqual(rep['drawer_after_returning_pending'], '140.00')                        # what the hospital really keeps

    def test_cash_report_roles_and_bad_date(self):
        self.assertEqual(self.nur.get(f'{R}change-due/cash-report/').status_code, 403)
        self.assertEqual(self.mgr.get(f'{R}change-due/cash-report/?date=nope').status_code, 400)


class ConcurrentSettleTests(TransactionTestCase):
    """Two cashiers returning the same change due at once. Needs MySQL row locks; skipped on SQLite (run on staging)."""

    def test_two_simultaneous_returns_cannot_exceed_the_amount(self):
        import threading
        from django.db import connection, connections
        if connection.vendor != 'mysql':
            self.skipTest('needs MySQL row locks (run on staging)')
        from clinical.services import ClinicalError
        from pharmacist.test_stay_billing import StayBillBase
        base = StayBillBase('setUp'); base.setUp()
        cd = ChangeDue.objects.create(branch=base.w.branch, patient=base.w.patient, amount_received=D('500'), bill_amount=D('100'), change_due=D('400'), collected_by=base.w.pharm)
        out = []

        def go():
            try:
                cdue.settle_return(base.w.pharm, cd.pk, '300')
                out.append('ok')
            except ClinicalError as e:
                out.append(e.code)
            finally:
                connections.close_all()
        ts = [threading.Thread(target=go) for _ in range(2)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(sorted(out), ['beyond_remaining', 'ok'])
