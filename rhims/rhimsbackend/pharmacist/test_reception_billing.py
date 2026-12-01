"""
Tests — the discharge is DECLARED by the doctor; reception BILLS it, COLLECTS the money and RELEASES the patient.
Run:  python manage.py test pharmacist.test_reception_billing
"""
from clinical.models import Order, OrderStatus
from clinical.test_support import make_branch, make_staff
from clinical.tests import client
from pharmacist import payments
from pharmacist.models import PharmacyBill
from pharmacist.test_stage8_discharge import DischargeBase

P = '/api/pharmacist/'


class ReceptionBillingTests(DischargeBase):
    def declare(self):
        self.use_item(2)
        self.assertEqual(self.initiate().status_code, 201)
        self.assertEqual(self.summary().status_code, 200)

    def prepare_as_reception(self):
        return self.rec.post(self.base + 'prepare-bill/')

    def test_reception_generates_and_issues_the_discharge_bill_after_the_doctor_declares(self):
        self.declare()
        r = self.prepare_as_reception()
        self.assertEqual(r.status_code, 200, r.data)
        final = PharmacyBill.objects.get(pk=r.data['final_bill']['bill_id'])
        self.assertEqual((final.bill_kind, final.bill_status), ('FINAL', 'COMPLETED'))
        self.assertTrue(final.total_amount > 0)                                    # the supply used is ON the discharge bill

    def test_not_before_the_doctor_declares_and_not_by_other_roles(self):
        self.use_item(1)
        self.assertEqual(self.prepare_as_reception().status_code, 409)             # "Start the discharge first"
        self.declare_rest = self.initiate(); self.summary()
        for who in (self.nur, self.ph, self.mgr):
            self.assertEqual(who.post(self.base + 'prepare-bill/').status_code, 403)

    def test_reception_collects_the_one_discharge_bill_and_releases_the_patient(self):
        self.declare()
        final = PharmacyBill.objects.get(pk=self.prepare_as_reception().data['final_bill']['bill_id'])
        self.assertEqual(self.rec.post(self.base + 'complete/').status_code, 409)  # not paid yet: the gate holds
        r = self.rec.post(f'{P}payments/pay/', {'bill_id': final.pk, 'amount': str(payments.balance(final)), 'method': 'CASH'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        done = self.rec.post(self.base + 'complete/')
        self.assertEqual(done.status_code, 200, done.data)
        self.assertEqual(self.cons_refresh().status, 'COMPLETED')
        self.assertFalse(Order.objects.filter(consultation=self.w.cons, status=OrderStatus.ACTIVE).exists())

    def test_reception_pays_in_parts_and_gets_a_receipt(self):
        self.declare()
        final = PharmacyBill.objects.get(pk=self.prepare_as_reception().data['final_bill']['bill_id'])
        total = payments.balance(final)
        first = self.rec.post(f'{P}payments/pay/', {'bill_id': final.pk, 'amount': '5', 'method': 'UPI', 'upi_reference': 'UPI123'}, format='json')
        self.assertEqual(first.status_code, 201, first.data)
        pid = first.data['payment']['payment_id']
        self.assertEqual(self.rec.get(f'{P}payments/receipt/{pid}/').status_code, 200)
        self.assertEqual(payments.balance(final), total - 5)

    def test_stay_list_tells_reception_which_patients_the_doctor_has_sent(self):
        rows = self.rec.get('/api/reception/stay-bills/stays/').data['results']
        self.assertIsNone(rows[0]['discharge_outcome'])
        self.use_item(1)
        self.initiate('LAMA')
        rows = self.rec.get('/api/reception/stay-bills/stays/').data['results']
        self.assertEqual(rows[0]['discharge_outcome'], 'LAMA')
        acct = self.rec.get(f"/api/reception/stay-bills/stays/{self.w.cons.pk}/").data
        self.assertEqual(acct['stay']['discharge_outcome'], 'LAMA')

    def test_reception_can_also_use_the_stay_bill_buttons_and_settlement_shows_stay_bills_only(self):
        self.use_item(1)
        g = self.rec.post(f'{P}stay-bills/stays/{self.w.cons.pk}/generate-final/')
        self.assertEqual(g.status_code, 201, g.data)
        page = self.rec.get(f'{P}payments/settlement/{self.w.cons.pk}/')
        self.assertEqual(page.status_code, 200, page.data)
        self.assertTrue(all(b['kind'] in ('TREATMENT', 'OP_TREATMENT', 'INTERIM', 'TOPUP', 'FINAL') for b in page.data['bills']))

    def test_a_receptionist_of_another_branch_cannot_bill_or_release(self):
        self.declare()
        other, _ = make_staff(make_branch('Other'), 'Receptionist')
        c = client(other)
        self.assertIn(c.post(self.base + 'prepare-bill/').status_code, (403, 404))
        self.assertIn(c.post(self.base + 'complete/').status_code, (403, 404))


class ReleaseStopsOrdersInTheDoctorsName(DischargeBase):
    def test_active_orders_are_stopped_in_the_declaring_doctors_name_when_reception_releases(self):
        # a continuing (not one-time) order is still active when the patient leaves
        r = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'MEDICINE', 'medicine': self.w.med.pk,
                                                    'dose_quantity': '1', 'frequency': 'OD', 'duration_days': 3}, format='json')
        self.assertIn(r.status_code, (200, 201), r.data)
        order_id = r.data['order_id']
        self.assertEqual(self.initiate().status_code, 201)
        self.assertEqual(self.summary().status_code, 200)
        # resolve the pending doses so the nurse has nothing due, then reception bills and releases
        from clinical.models import Task, TaskStatus
        Task.objects.filter(order_id=order_id, status=TaskStatus.PENDING).update(status=TaskStatus.CANCELLED)
        p = self.rec.post(self.base + 'prepare-bill/')
        self.assertEqual(p.status_code, 200, p.data)
        final = PharmacyBill.objects.get(pk=p.data['final_bill']['bill_id'])
        if payments.balance(final) > 0:
            self.assertEqual(self.rec.post(f'{P}payments/pay/', {'bill_id': final.pk, 'amount': str(payments.balance(final)), 'method': 'CASH'}, format='json').status_code, 201)
        done = self.rec.post(self.base + 'complete/')
        self.assertEqual(done.status_code, 200, done.data)
        order = Order.objects.get(pk=order_id)
        self.assertEqual(order.status, OrderStatus.STOPPED)
        self.assertEqual(order.stopped_by_id, self.w.stay.consultation.doctor_user_id)         # the doctor who declared it
