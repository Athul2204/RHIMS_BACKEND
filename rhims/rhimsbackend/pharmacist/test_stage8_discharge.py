"""
Stage 8 tests — discharge gate, manager waiver, discharge summary, hospital-run vs third-party lab, branch lab operator + salary.

    python manage.py test pharmacist.test_stage8_discharge
"""
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import override_settings
from django.utils import timezone

from administration.models import AuditLog, Branch, HospitalSettings
from clinical.models import Order, OrderStatus, Task, TaskStatus
from clinical.services import ClinicalError
from clinical.test_support import make_branch, make_consultation, make_lab_test, make_patient, make_staff
from clinical.tests import Base, client
from doctor.models import (
    Consultation, ConsultationStatus, ConsultationTimeline, DischargeRequest, DischargeSummary, FollowUpReminder, Prescription, Stay,
)
from lab.models import LabBill, LabRequest, LabRequestItem, LabTest
from pharmacist import clearance, credit, payments, stay_lab, waiver
from pharmacist.models import (
    LabStayLink, PharmacyBill, PharmacyBillSupplyItem, StayAccount, WaiverBill, WaiverRequest,
)
from pharmacist.test_supplies_pricing import make_batch, make_item

ON = override_settings(NURSE_ADMINISTRATION_BILLING_ENABLED=True)


def set_lab_operator(branch, value):
    """The branch's lab operator lives on its HospitalSettings row (the same setting the Hospital Settings page edits)."""
    HospitalSettings.objects.update_or_create(branch=branch, defaults={'lab_operator': value})


SUMMARY = {'diagnosis': 'Viral fever', 'course': 'Fever settled in 2 days on supportive care.', 'advice': 'Rest, fluids.'}


@ON
class DischargeBase(Base):
    def setUp(self):
        super().setUp()
        self.ph = client(self.w.pharm)
        self.mgr = client(self.w.manager)
        self.rec_user, _ = make_staff(self.w.branch, 'Receptionist')
        self.rec = client(self.rec_user)
        self.item = make_item(self.w.branch, 'IV Cannula')
        self.batch = make_batch(self.item, qty=50, mrp='10.00', gst='12')
        self.sid = self.w.stay.pk
        self.base = f'/api/clinical/stays/{self.sid}/discharge/'

    # ----- helpers
    def use_item(self, qty=2):
        r = self.nur.post('/api/nurse/supplies/use/', {'consultation': self.w.cons.pk, 'item_id': self.item.pk, 'quantity': qty}, format='json')
        self.assertIn(r.status_code, (200, 201), r.data)

    def initiate(self, outcome='DISCHARGED', who=None):
        return (who or self.doc).post(self.base + 'initiate/', {'outcome': outcome, 'note': 'doing well'}, format='json')

    def summary(self, who=None, **over):
        return (who or self.doc).put(self.base + 'summary/', {**SUMMARY, **over}, format='json')

    def snap(self, who=None):
        r = (who or self.doc).get(self.base)
        self.assertEqual(r.status_code, 200, r.data)
        return r.data

    def prepare(self):
        return self.doc.post(self.base + 'prepare-bill/')

    def complete(self, who=None):
        return (who or self.doc).post(self.base + 'complete/')

    def ready(self, qty=2):
        """usage -> initiate -> summary -> discharge bill issued. Returns the final bill."""
        self.use_item(qty)
        self.assertEqual(self.initiate().status_code, 201)
        self.assertEqual(self.summary().status_code, 200)
        r = self.prepare()
        self.assertEqual(r.status_code, 200, r.data)
        return PharmacyBill.objects.get(pk=r.data['final_bill']['bill_id'])

    def pay(self, bill, amount=None, user=None):
        amount = amount if amount is not None else payments.balance(bill)
        return payments.record_payment(user or self.w.pharm, bill.pk, amount, 'CASH')

    def open_bill(self):
        """The bill that carries the money: with only a supply item in use that is the issued day bill (the discharge bill itself is Rs 0)."""
        bills = [b for b in clearance.pharmacy_bills(self.w.cons) if payments.balance(b) > 0]
        self.assertTrue(bills, 'no bill with a balance')
        return max(bills, key=lambda b: payments.balance(b))

    def pay_everything(self):
        for b in clearance.pharmacy_bills(self.w.cons):
            if payments.balance(b) > 0:
                self.pay(b)

    def cons_refresh(self):
        return Consultation.objects.get(pk=self.w.cons.pk)


# ───────────────────────── initiate / cancel / freeze (H1) ─────────────────────────

class InitiateCancelTests(DischargeBase):
    def test_initiate_freezes_the_consultation(self):
        r = self.initiate('LAMA')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['request']['outcome'], 'LAMA')
        self.assertEqual(self.cons_refresh().status, ConsultationStatus.DISCHARGE_INITIATED)
        self.assertTrue(ConsultationTimeline.objects.filter(consultation=self.w.cons, event='DISCHARGE_INITIATED').exists())
        self.assertTrue(AuditLog.objects.filter(description__contains='Discharge initiated').exists())

    def test_only_the_consultations_doctor_can_initiate(self):
        other_user, _ = make_staff(self.w.branch, 'Doctor')
        from doctor.models import DoctorProfile
        DoctorProfile.objects.get_or_create(staff=other_user.staff_profile)
        for who in (self.nur, self.ph, self.mgr, client(other_user)):
            self.assertEqual(self.initiate(who=who).status_code, 403)
        self.assertEqual(self.cons_refresh().status, ConsultationStatus.ADMITTED)

    def test_invalid_outcome_and_double_initiate(self):
        self.assertEqual(self.initiate('NOPE').status_code, 400)
        self.assertEqual(self.initiate().status_code, 201)
        self.assertEqual(self.initiate().status_code, 409)
        self.assertEqual(DischargeRequest.objects.filter(stay=self.w.stay, status='INITIATED').count(), 1)

    def test_future_tasks_are_cancelled_with_a_discharged_note_and_due_ones_stay(self):
        order = self.med_order(frequency='Q8H').data['order_id']
        tasks = list(Task.objects.filter(order_id=order).order_by('due_at'))
        self.assertGreaterEqual(len(tasks), 3)
        self.initiate()
        tasks = list(Task.objects.filter(order_id=order).order_by('due_at'))
        self.assertEqual(tasks[0].status, TaskStatus.PENDING)                               # due now: a nurse must resolve it
        for t in tasks[1:]:
            self.assertEqual(t.status, TaskStatus.CANCELLED)
            self.assertIn('patient discharged on', t.cancel_reason)
        data = self.snap()
        self.assertEqual(len(data['tasks_due']), 1)
        chart = self.nur.get(f'/api/clinical/consultations/{self.w.cons.pk}/chart/')
        self.assertEqual(chart.status_code, 200, chart.data)
        notes = {t['cancel_reason'] for t in chart.data['tasks'] if t['status'] == 'CANCELLED'}
        self.assertEqual(len(notes), 1)
        self.assertIn('patient discharged on', notes.pop())                                # the nurse chart shows the note

    def test_new_orders_and_usage_are_blocked_but_a_due_task_can_still_be_resolved(self):
        order = self.med_order(frequency='Q8H').data['order_id']
        due = Task.objects.filter(order_id=order).order_by('due_at').first()
        self.initiate()
        self.assertEqual(self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'MEDICINE', 'medicine': self.w.med.pk,
                                                                 'dose_quantity': '1', 'frequency': 'STAT'}, format='json').status_code, 400)
        r = self.nur.post('/api/nurse/supplies/use/', {'consultation': self.w.cons.pk, 'item_id': self.item.pk, 'quantity': 1}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (400, 'consultation_closed'))
        r = self.complete_task(due.pk)
        self.assertEqual(r.status_code, 200, r.data)

    def complete_task(self, task_id, outcome='DONE'):
        from clinical.tests import ALL_CHECKS
        return self.nur.post(f'/api/nurse/tasks/{task_id}/complete/', {'outcome': outcome, 'checks': ALL_CHECKS, 'timing_reason': 'test'}, format='json')

    def test_cancel_restores_status_and_tasks_and_needs_a_reason(self):
        order = self.med_order(frequency='Q8H').data['order_id']
        self.initiate()
        self.assertEqual(self.doc.post(self.base + 'cancel/', {'reason': ''}, format='json').status_code, 400)
        r = self.doc.post(self.base + 'cancel/', {'reason': 'family wants to stay'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.cons_refresh().status, ConsultationStatus.ADMITTED)
        self.assertFalse(Task.objects.filter(order_id=order, status=TaskStatus.CANCELLED).exists())
        self.assertEqual(r.data['tasks_restored'], Task.objects.filter(order_id=order).count() - 1)
        self.assertEqual(DischargeRequest.objects.get().status, 'CANCELLED')
        self.assertEqual(self.doc.post(self.base + 'cancel/', {'reason': 'again'}, format='json').status_code, 404)
        self.assertEqual(self.initiate().status_code, 201)                                  # can start again afterwards

    def test_cancel_rejects_a_waiting_waiver(self):
        self.use_item()
        self.initiate()
        w = self.ph.post('/api/pharmacist/waivers/', {'consultation_id': self.w.cons.pk, 'amount': '5.00', 'category': 'GOODWILL', 'reason': 'x'}, format='json')
        self.assertEqual(w.status_code, 201, w.data)
        self.doc.post(self.base + 'cancel/', {'reason': 'changed mind'}, format='json')
        self.assertEqual(WaiverRequest.objects.get().status, 'REJECTED')


# ───────────────────────── summary + preparing the bill ─────────────────────────

class SummaryAndBillTests(DischargeBase):
    def test_summary_needs_diagnosis_and_course(self):
        self.assertEqual(self.summary(diagnosis='').status_code, 400)
        self.assertEqual(self.summary(course='').status_code, 400)
        r = self.summary(follow_up_date=(date.today() + timedelta(days=7)).isoformat())
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['summary']['diagnosis'], 'Viral fever')

    def test_follow_up_cannot_be_in_the_past_and_prescription_must_be_this_patients(self):
        self.assertEqual(self.summary(follow_up_date=(date.today() - timedelta(days=1)).isoformat()).status_code, 400)
        other = make_consultation(make_patient(self.w.branch, 'Other'), self.w.doc_user, self.w.doc, self.w.branch)
        p = Prescription.objects.create(consultation=other, prescribed_by=self.w.doc_user, prescription_type='FINAL')
        self.assertEqual(self.summary(prescription_id=p.pk).status_code, 400)

    def test_prepare_bill_needs_resolved_tasks_and_a_summary(self):
        self.use_item()
        self.med_order(frequency='Q8H')
        self.initiate()
        r = self.prepare()
        self.assertEqual((r.status_code, r.data['code']), (409, 'tasks_pending'))
        for t in Task.objects.filter(order__consultation=self.w.cons, status=TaskStatus.PENDING):
            self.assertEqual(self.nur.post(f'/api/nurse/tasks/{t.pk}/complete/', {'outcome': 'HELD', 'note': 'patient leaving'}, format='json').status_code, 200)
        r = self.prepare()
        self.assertEqual((r.status_code, r.data['code']), (409, 'summary_required'))
        self.summary()
        r = self.prepare()
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['final_bill']['status'], 'COMPLETED')
        self.assertEqual(self.prepare().data['final_bill']['bill_id'], r.data['final_bill']['bill_id'])      # idempotent

    def test_prepare_requires_an_initiated_discharge_and_the_doctor(self):
        self.assertEqual(self.prepare().status_code, 409)
        self.assertEqual(self.nur.post(self.base + 'prepare-bill/').status_code, 403)


# ───────────────────────── the payment gate + completion ─────────────────────────

class GateAndCompleteTests(DischargeBase):
    def test_unpaid_bill_blocks_completion(self):
        self.ready()
        r = self.complete()
        self.assertEqual((r.status_code, r.data['code']), (409, 'gate_blocked'))
        self.assertTrue(r.data['blockers'])
        self.assertEqual(self.cons_refresh().status, ConsultationStatus.DISCHARGE_INITIATED)
        self.assertEqual(Stay.objects.get(pk=self.sid).status, 'ACTIVE')

    def test_partial_payment_still_blocks_and_full_payment_clears(self):
        self.ready()
        self.pay(self.open_bill(), Decimal('5.00'))
        self.assertEqual(self.complete().status_code, 409)
        self.assertGreater(Decimal(self.snap()['gate']['pending_total']), 0)
        self.pay_everything()
        data = self.snap()
        self.assertTrue(data['gate']['ok'] and data['can_complete'], data['blockers'])

    def test_completion_ends_the_stay_and_closes_everything(self):
        order = self.med_order(frequency='Q8H').data['order_id']
        due = Task.objects.filter(order_id=order).order_by('due_at').first()
        self.use_item()
        self.initiate('DISCHARGED')
        self.nur.post(f'/api/nurse/tasks/{due.pk}/complete/', {'outcome': 'HELD', 'note': 'leaving'}, format='json')
        self.summary(follow_up_date=(date.today() + timedelta(days=10)).isoformat())
        final = PharmacyBill.objects.get(pk=self.prepare().data['final_bill']['bill_id'])
        self.pay_everything()
        r = self.complete()
        self.assertEqual(r.status_code, 200, r.data)
        stay = Stay.objects.get(pk=self.sid)
        self.assertEqual((stay.status, stay.active_key), ('DISCHARGED', None))
        self.assertIsNotNone(stay.ended_at)
        self.assertEqual(self.cons_refresh().status, ConsultationStatus.COMPLETED)
        self.assertEqual(Order.objects.filter(consultation=self.w.cons, status=OrderStatus.ACTIVE).count(), 0)
        self.assertEqual(StayAccount.objects.get(consultation=self.w.cons).status, 'CLOSED')
        self.assertEqual(DischargeRequest.objects.get().status, 'COMPLETED')
        self.assertTrue(ConsultationTimeline.objects.filter(consultation=self.w.cons, event='DISCHARGED').exists())
        self.assertTrue(AuditLog.objects.filter(description__contains='ended: DISCHARGED').exists())
        self.assertTrue(FollowUpReminder.objects.filter(consultation=self.w.cons).exists())
        # nothing can be ordered or recorded afterwards
        self.assertEqual(self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'MEDICINE', 'medicine': self.w.med.pk,
                                                                 'dose_quantity': '1', 'frequency': 'STAT'}, format='json').status_code, 400)
        self.assertEqual(self.nur.post('/api/nurse/supplies/use/', {'consultation': self.w.cons.pk, 'item_id': self.item.pk, 'quantity': 1}, format='json').status_code, 400)
        self.assertEqual(self.complete().status_code, 409)                          # already done

    def run_outcome_case(self, outcome):
        self.use_item(1)
        self.initiate(outcome); self.summary()
        self.prepare()
        self.assertEqual(self.complete().status_code, 409)                              # blocked until paid, whatever the outcome
        self.pay_everything()
        self.assertEqual(self.complete().status_code, 200)
        self.assertEqual(Stay.objects.get(pk=self.sid).status, outcome)

    def test_lama_follows_the_same_gate(self):
        self.run_outcome_case('LAMA')

    def test_referred_follows_the_same_gate(self):
        self.run_outcome_case('REFERRED')

    def test_deceased_follows_the_same_gate(self):
        self.run_outcome_case('DECEASED')

    def test_approved_credit_covers_the_gate(self):
        self.ready()
        bill = self.open_bill()
        req = credit.request_credit(self.w.pharm, [bill.pk], 'cannot pay today', 'Ravi', '9876543210', 'Son')
        credit.approve(self.w.manager, req.pk)
        data = self.snap()
        self.assertTrue(data['gate']['ok'], data['blockers'])
        self.assertEqual(self.complete().status_code, 200)

    def test_unpaid_prescribed_medicines_bill_blocks_until_settled(self):
        self.ready()
        self.pay_everything()
        p = Prescription.objects.create(consultation=self.w.cons, prescribed_by=self.w.doc_user, prescription_type='FINAL', is_sent_to_pharmacy=True)
        med_bill = PharmacyBill.objects.create(branch=self.w.branch, patient=self.w.patient, consultation=self.w.cons, prescription=p, bill_status='COMPLETED')
        PharmacyBill.objects.filter(pk=med_bill.pk).update(total_amount=Decimal('50.00'), subtotal=Decimal('50.00'))
        data = self.snap()
        self.assertFalse(data['gate']['ok'])
        self.assertEqual(self.complete().status_code, 409)
        self.assertEqual(Decimal(data['gate']['pending_total']), Decimal('50.00'))

    def test_gate_hints_at_unapplied_deposits_and_held_charges(self):
        self.ready()
        check = self.snap()['gate']['checks'][0]
        self.assertIn('deposits_unapplied', check)
        self.assertIn('held_charges', check)

    def test_only_the_doctor_can_complete_and_pharmacy_reception_manager_can_read(self):
        self.ready(); self.pay_everything()
        for who in (self.nur, self.ph, self.mgr):                 # the doctor declares; reception (or the doctor) releases the patient
            self.assertEqual(self.complete(who=who).status_code, 403)
        for who in (self.ph, self.mgr, self.rec):
            self.assertEqual(self.snap(who)['stay_id'], self.sid)
        self.assertEqual(self.nur.get(self.base).status_code, 404)

    def test_board_shows_cleared_or_pending(self):
        self.ready()
        rows = self.rec.get('/api/pharmacist/discharge/pending/').data['results']
        self.assertEqual((rows[0]['gate_ok'], rows[0]['consultation_id']), (False, self.w.cons.pk))
        self.pay_everything()
        self.assertTrue(self.ph.get('/api/pharmacist/discharge/pending/').data['results'][0]['gate_ok'])
        self.assertEqual(self.nur.get('/api/pharmacist/discharge/pending/').status_code, 403)

    def test_document_needs_a_summary_then_returns_the_print_data(self):
        self.assertEqual(self.doc.get(self.base + 'document/').status_code, 409)
        self.use_item(); self.initiate(); self.summary()
        d = self.doc.get(self.base + 'document/').data
        self.assertEqual((d['summary']['diagnosis'], d['stay']['stay_number']), ('Viral fever', self.w.stay.stay_number))
        self.assertNotIn('price', str(d).lower())


# ───────────────────────── manager waiver ─────────────────────────

class WaiverTests(DischargeBase):
    def ask(self, who=None, amount='10.00', category='PATIENT_UNABLE', reason='family cannot pay', cid=None):
        return (who or self.ph).post('/api/pharmacist/waivers/', {'consultation_id': cid or self.w.cons.pk, 'amount': amount,
                                                                    'category': category, 'reason': reason}, format='json')

    def decide(self, rid, decision='approve', who=None, **body):
        return (who or self.mgr).post(f'/api/pharmacist/waivers/{rid}/{decision}/', body, format='json')

    def test_needs_a_discharge_a_valid_amount_category_and_reason(self):
        self.use_item()
        self.assertEqual(self.ask().data['code'], 'no_discharge')
        self.initiate(); self.summary()
        self.assertEqual(self.ask(amount='0').status_code, 400)
        self.assertEqual(self.ask(category='WHATEVER').status_code, 400)
        self.assertEqual(self.ask(reason=' ').status_code, 400)
        self.assertEqual(self.ask(amount='99999').data['code'], 'over_pending')

    def test_who_can_ask_and_only_one_waiting_request(self):
        self.ready()
        self.assertEqual(self.ask(who=self.nur).status_code, 403)
        self.assertEqual(self.ask(who=self.mgr).status_code, 403)
        for who in (self.doc, self.rec, self.ph):
            r = self.ask(who=who)
            self.assertIn(r.status_code, (201, 409))
        self.assertEqual(WaiverRequest.objects.filter(status='REQUESTED').count(), 1)

    def test_full_waiver_settles_the_bill_keeps_it_on_record_and_is_not_money_received(self):
        self.ready(); final = self.open_bill()
        total = payments.balance(final)
        rid = self.ask(amount=str(total)).data['request_id']
        lines_before = final.service_lines.count() + final.supply_items.count() + final.administered_items.count()
        r = self.decide(rid, note='approved')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((r.data['status'], Decimal(r.data['amount_waived'])), ('APPROVED', total))
        final.refresh_from_db()
        self.assertEqual(final.bill_status, 'PAID')                                         # existing sync_state settled it
        self.assertEqual(payments.balance(final), 0)
        self.assertEqual(payments.cash_net(final), 0)                                       # NOT cash / revenue (H5)
        self.assertEqual(payments.waived_amount(final), total)
        self.assertEqual(final.service_lines.count() + final.supply_items.count() + final.administered_items.count(), lines_before)
        self.assertEqual(final.supply_items.filter(voided=False).count(), 1)                # items untouched
        self.assertEqual(waiver.waiver_info(final)['by'], self.w.manager.username)
        from pharmacist import stay_billing
        doc = stay_billing.build_document(final)
        self.assertEqual((doc['bill']['waiver']['amount'], doc['bill']['waiver']['by']), (str(total), self.w.manager.username))   # "Cancelled by manager"
        self.assertTrue(self.snap()['gate']['ok'])
        self.assertEqual(self.complete().status_code, 200)
        text = AuditLog.objects.filter(description__contains='Waiver approved').latest('log_id').description
        self.assertIn(self.w.pharm.username, text); self.assertIn(self.w.manager.username, text)

    def test_partial_waiver_then_pay_the_rest(self):
        self.ready(); final = self.open_bill()
        total = payments.balance(final)
        rid = self.ask(amount='5.00').data['request_id']
        self.assertEqual(self.decide(rid).status_code, 200)
        self.assertEqual(payments.balance(final), total - Decimal('5.00'))
        self.assertFalse(self.snap()['gate']['ok'])
        self.pay_everything()
        self.assertEqual(self.complete().status_code, 200)

    def test_only_a_manager_decides_and_never_the_requester(self):
        self.ready()
        rid = self.ask().data['request_id']
        for who in (self.ph, self.doc, self.rec, self.nur):
            self.assertEqual(self.decide(rid, who=who).status_code, 403)
        # the service itself also refuses a self-decision (a manager who somehow asked)
        WaiverRequest.objects.filter(pk=rid).update(requested_by=self.w.manager)
        with self.assertRaises(ClinicalError) as cm:
            waiver.approve(self.w.manager, rid)
        self.assertEqual(cm.exception.code, 'self_approval')
        with self.assertRaises(ClinicalError):
            waiver.reject(self.w.manager, rid)

    def test_reject_keeps_the_gate_closed_and_cannot_be_decided_twice(self):
        self.ready()
        rid = self.ask().data['request_id']
        r = self.decide(rid, 'reject', note='no')
        self.assertEqual((r.status_code, r.data['status']), (200, 'REJECTED'))
        self.assertFalse(self.snap()['gate']['ok'])
        self.assertEqual(self.decide(rid).status_code, 409)
        self.assertEqual(WaiverBill.objects.count(), 0)

    def test_a_paid_amount_cannot_be_waived_and_nothing_left_is_refused(self):
        self.ready()
        rid = self.ask(amount='5.00').data['request_id']
        self.pay_everything()                                                               # paid in full while the request waited
        r = self.decide(rid)
        self.assertEqual((r.status_code, r.data['code']), (409, 'nothing_to_cover'))
        self.assertEqual(self.ask(amount='1.00').data['code'], 'over_pending')

    def test_waived_bill_cannot_be_cancelled_or_refunded(self):
        self.ready(); final = self.open_bill()
        self.decide(self.ask(amount=str(payments.balance(final))).data['request_id'])
        final.refresh_from_db()
        with self.assertRaises(ClinicalError) as cm:
            payments._refundable_check(final)
        self.assertEqual(cm.exception.code, 'waived')

    def test_medicines_bill_is_only_waived_when_the_manager_releases_it(self):
        self.ready(); self.pay_everything()
        p = Prescription.objects.create(consultation=self.w.cons, prescribed_by=self.w.doc_user, prescription_type='FINAL', is_sent_to_pharmacy=True)
        med = PharmacyBill.objects.create(branch=self.w.branch, patient=self.w.patient, consultation=self.w.cons, prescription=p, bill_status='COMPLETED')
        PharmacyBill.objects.filter(pk=med.pk).update(total_amount=Decimal('50.00'), subtotal=Decimal('50.00'))
        rid = self.ask(amount='50.00').data['request_id']
        r = self.decide(rid)                                                                # not released -> nothing to cover
        self.assertEqual((r.status_code, r.data['code']), (409, 'nothing_to_cover'))
        self.assertEqual(payments.balance(PharmacyBill.objects.get(pk=med.pk)), Decimal('50.00'))
        r = self.decide(rid, release_medicines=True)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(r.data['release_medicines'])
        self.assertEqual(payments.balance(PharmacyBill.objects.get(pk=med.pk)), 0)

    def test_list_is_branch_scoped_and_filtered(self):
        self.ready(); self.ask()
        self.assertEqual(len(self.mgr.get('/api/pharmacist/waivers/', {'status': 'REQUESTED'}).data['results']), 1)
        other_mgr, _ = make_staff(make_branch('KLM'), 'Manager')
        self.assertEqual(client(other_mgr).get('/api/pharmacist/waivers/').data['results'], [])
        self.assertEqual(self.nur.get('/api/pharmacist/waivers/').status_code, 403)


# ───────────────────────── lab: hospital-run vs third party ─────────────────────────

def make_lab_bill(world, price='100.00'):
    test = make_lab_test(world.branch, f'T{LabTest.objects.count() + 1}')
    LabTest.objects.filter(pk=test.pk).update(price=Decimal(price))
    req = LabRequest.objects.create(branch=world.branch, consultation=world.cons, patient=world.patient, requested_by=world.doc_user)
    LabRequestItem.objects.create(lab_request=req, test=test)
    return LabBill.objects.create(lab_request=req, patient=world.patient, subtotal=Decimal(price), discount=0, paid_amount=0,
                                  payment_method='NONE', billed_by=world.doc_user)


class LabTests(DischargeBase):
    def setUp(self):
        super().setUp()
        self.lab_user, _ = make_staff(self.w.branch, 'Lab Technician')
        self.lab = client(self.lab_user)

    def lab_pay(self, bill):
        return self.lab.patch(f'/api/lab/bills/{bill.pk}/pay/', {'payment_method': 'CASH', 'paid_amount': str(bill.total_amount)}, format='json')

    def test_hospital_run_lab_bill_is_billed_to_the_stay_and_cannot_be_paid_at_the_counter(self):
        bill = make_lab_bill(self.w)
        link = stay_lab.link_if_stay(bill)
        self.assertEqual(link.status, 'LINKED')
        self.assertTrue(stay_lab.is_billed_to_stay(bill))
        r = self.lab_pay(bill)
        self.assertEqual((r.status_code, r.data['code']), (409, 'billed_to_stay'))
        bill.refresh_from_db()
        self.assertEqual(bill.payment_status, 'PENDING')

    def test_lab_charge_goes_on_the_discharge_bill_and_is_settled_with_the_stay(self):
        bill = make_lab_bill(self.w, '100.00'); stay_lab.link_if_stay(bill)
        final = self.ready(qty=1)
        lines = list(final.service_lines.filter(section='LAB'))
        self.assertEqual((len(lines), lines[0].unit_price, lines[0].source_kind), (1, Decimal('100.00'), 'LAB'))
        self.assertEqual(LabStayLink.objects.get().status, 'ON_BILL')
        self.assertGreaterEqual(final.total_amount, Decimal('100.00'))
        self.assertTrue(self.snap()['gate']['checks'][1]['ok'])
        self.assertEqual(self.lab.patch(f'/api/lab/bills/{bill.pk}/', {'discount': '10.00'}, format='json').status_code, 409)     # amount now fixed
        self.pay_everything()
        self.assertEqual(self.complete().status_code, 200)
        self.assertEqual(LabStayLink.objects.get().status, 'SETTLED')
        bill.refresh_from_db()
        self.assertEqual(bill.payment_status, 'PENDING')                                    # never double-counted in lab revenue (H5)
        self.assertEqual(self.lab_pay(bill).status_code, 409)

    def test_unlinked_unpaid_lab_bill_raised_during_the_stay_is_still_picked_up(self):
        make_lab_bill(self.w, '60.00')                                                       # created without link_if_stay
        final = self.ready(qty=1)
        self.assertEqual(final.service_lines.filter(section='LAB').count(), 1)
        self.assertEqual(LabStayLink.objects.get().status, 'ON_BILL')

    def test_a_lab_bill_already_paid_at_the_counter_is_not_billed_again(self):
        bill = make_lab_bill(self.w, '80.00')
        self.assertEqual(self.lab_pay(bill).status_code, 200)
        final = self.ready(qty=1)
        self.assertEqual(final.service_lines.filter(section='LAB').count(), 0)
        self.assertFalse(LabStayLink.objects.exists())

    def test_lab_raised_after_the_discharge_started_is_paid_at_the_counter(self):
        self.use_item(); self.initiate()
        bill = make_lab_bill(self.w)
        self.assertIsNone(stay_lab.link_if_stay(bill))
        self.assertEqual(self.lab_pay(bill).status_code, 200)

    def test_third_party_lab_is_untouched(self):
        set_lab_operator(self.w.branch, 'THIRD_PARTY')
        bill = make_lab_bill(self.w, '100.00')
        self.assertIsNone(stay_lab.link_if_stay(bill))
        self.assertFalse(LabStayLink.objects.exists())
        final = self.ready(qty=1)
        self.assertEqual(final.service_lines.filter(section='LAB').count(), 0)
        check = self.snap()['gate']['checks'][1]
        self.assertEqual((check['name'], check['ok'], check['applicable']), ('lab', True, False))
        self.assertEqual(self.snap()['lab_operator'], 'THIRD_PARTY')
        # the lab counter works exactly as before: pay first, then the sample / results follow
        self.assertEqual(self.lab_pay(bill).status_code, 200)
        bill.refresh_from_db()
        self.assertEqual(bill.payment_status, 'PAID')
        doc = stay_billing_document(final)
        self.assertNotIn('LAB', [s['key'] for s in doc['sections']])


def stay_billing_document(final):
    from pharmacist import stay_billing
    return stay_billing.build_document(final) if hasattr(stay_billing, 'build_document') else {'sections': []}


# ───────────────────────── admin: branch lab operator + manager salary rule ─────────────────────────

class BranchLabOperatorTests(DischargeBase):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser('boss', 'b@example.com', 'Pass#12345')
        self.adm = client(self.admin)

    def operator_of(self, branch_id):
        return HospitalSettings.objects.get(branch_id=branch_id).lab_operator

    def test_default_is_hospital_and_the_admin_can_pick_third_party_on_create(self):
        r = self.adm.post('/api/administration/branches/', {'name': 'Alpha', 'code': 'ALP'}, format='json')
        self.assertEqual((r.status_code, r.data['lab_operator']), (201, 'HOSPITAL'))
        r = self.adm.post('/api/administration/branches/', {'name': 'Beta', 'code': 'BET', 'lab_operator': 'THIRD_PARTY'}, format='json')
        self.assertEqual((r.status_code, r.data['lab_operator']), (201, 'THIRD_PARTY'))
        self.assertEqual(self.operator_of(r.data['branch_id']), 'THIRD_PARTY')                  # the same setting the Hospital Settings page edits
        self.assertEqual(self.adm.post('/api/administration/branches/', {'name': 'Gamma', 'code': 'GAM', 'lab_operator': 'X'}, format='json').status_code, 400)
        listed = {b['code']: b['lab_operator'] for b in self.adm.get('/api/administration/branches/').data}
        self.assertEqual((listed['ALP'], listed['BET']), ('HOSPITAL', 'THIRD_PARTY'))

    def test_change_is_audited_and_only_a_group_admin_can_do_it(self):
        bid = self.w.branch.pk
        r = self.adm.patch(f'/api/administration/branches/{bid}/', {'lab_operator': 'THIRD_PARTY'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.operator_of(bid), 'THIRD_PARTY')
        self.assertTrue(AuditLog.objects.filter(description__contains='lab operator changed HOSPITAL -> THIRD_PARTY').exists())
        self.assertEqual(self.mgr.patch(f'/api/administration/branches/{bid}/', {'lab_operator': 'HOSPITAL'}, format='json').status_code, 403)

    def test_branch_form_and_hospital_settings_page_are_one_setting(self):
        bid = self.w.branch.pk
        r = self.adm.patch(f'/api/administration/settings/?branch={bid}', {'lab_operator': 'THIRD_PARTY'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        listed = {b['branch_id']: b['lab_operator'] for b in self.adm.get('/api/administration/branches/').data}
        self.assertEqual(listed[bid], 'THIRD_PARTY')
        self.assertTrue(AuditLog.objects.filter(description__contains='lab operator changed HOSPITAL -> THIRD_PARTY').exists())
        self.assertFalse(stay_lab.branch_runs_lab(self.w.branch))

    def test_switching_is_refused_while_lab_bills_are_billed_to_an_open_stay(self):
        stay_lab.link_if_stay(make_lab_bill(self.w))
        bid = self.w.branch.pk
        r = self.adm.patch(f'/api/administration/branches/{bid}/', {'lab_operator': 'THIRD_PARTY'}, format='json')
        self.assertEqual(r.status_code, 400, r.data)
        r = self.adm.patch(f'/api/administration/settings/?branch={bid}', {'lab_operator': 'THIRD_PARTY'}, format='json')
        self.assertEqual(r.status_code, 400, r.data)
        self.assertTrue(stay_lab.branch_runs_lab(self.w.branch))

    def test_a_branch_without_a_settings_row_counts_as_hospital_run(self):
        HospitalSettings.objects.filter(branch=self.w.branch).delete()
        self.assertTrue(stay_lab.branch_runs_lab(self.w.branch))


class LabStaffSalaryTests(DischargeBase):
    def setUp(self):
        super().setUp()
        self.lab_user, self.lab_staff = make_staff(self.w.branch, 'Lab Technician')
        self.now = timezone.localdate()

    def generate(self):
        r = self.mgr.post('/api/manager/salary/generate/', {'month': self.now.month, 'year': self.now.year}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        return r

    def rows(self):
        r = self.mgr.get('/api/manager/salary/', {'month': self.now.month, 'year': self.now.year})
        self.assertEqual(r.status_code, 200, r.data)
        data = r.data['results'] if isinstance(r.data, dict) and 'results' in r.data else r.data
        return data

    def test_hospital_run_lab_staff_get_a_salary_row_the_manager_can_fill(self):
        self.generate()
        from manager.models import SalaryRecord
        rec = SalaryRecord.objects.get(staff_profile=self.lab_staff)
        listed = self.rows()
        self.assertIn(rec.pk, [x['record_id'] for x in listed])                          # visible on the manager's salary sheet
        self.assertIn('Lab Technician', [x['staff_role'] for x in listed])
        r = self.mgr.get(f'/api/manager/salary/{rec.pk}/')
        self.assertEqual(r.status_code, 200)                                                # the manager can open and work on it

    def test_third_party_lab_staff_have_no_salary_row_only_login_and_attendance(self):
        set_lab_operator(self.w.branch, 'THIRD_PARTY')
        self.generate()
        from manager.models import SalaryRecord
        self.assertFalse(SalaryRecord.objects.filter(staff_profile=self.lab_staff).exists())
        self.assertTrue(SalaryRecord.objects.filter(staff_profile=self.w.doc_user.staff_profile).exists())     # others unaffected
        from manager.serializers import SalaryRecordSerializer
        ser = SalaryRecordSerializer(data={'staff_profile': self.lab_staff.pk, 'month': self.now.month, 'year': self.now.year, 'net_salary': '1.00'})
        self.assertFalse(ser.is_valid())

    def test_switching_back_to_hospital_makes_them_payable_again(self):
        set_lab_operator(self.w.branch, 'THIRD_PARTY')
        self.generate()
        set_lab_operator(self.w.branch, 'HOSPITAL')
        self.generate()
        from manager.models import SalaryRecord
        self.assertTrue(SalaryRecord.objects.filter(staff_profile=self.lab_staff).exists())
