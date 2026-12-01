"""
Stage 9 (commit 10) — the automated UAT. Replays every automatable step of docs/UAT_SCRIPT.md through the real API and ends with every
reconciliation and data check CLEAN. Step ids (U01 …) match the UAT script. BLOCKED steps (Stage 8B: beds, Room Bill) are not here.

Run:  DEBUG=True python manage.py test pharmacist.test_stage9_uat --settings=rhimsbackend.settings_test --noinput -v 2
"""
import unittest
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from administration.models import HospitalSettings
from clinical import service_charges as sc
from clinical.models import ControlledDrugRegister, SafetyEvent, SafetyEventKind, Task
from clinical.test_support import make_lab_test
from doctor.models import Consultation
from doctor.stay_test_support import make_consultation, make_patient, make_staff
from lab.models import LabBill, LabRequest, LabRequestItem, LabTest
from pharmacist import clearance, data_checks, demo_seed, payments as pay, reconciliation as rec, stay_lab
from pharmacist.models import (
    Cancellation, LabStayLink, Medicine, MedicineBatch, Payment, PharmacyBill, PharmacyBillAdministeredItem, PharmacyBillMedicineItem,
    PharmacyBillProcedureItem, RefundRequest, WaiverRequest, _recalculate_bill_totals,
)
from pharmacist.demo_seed import ALL_CHECKS, FLAGS, PASSWORD, _ist
from reception.models import ChangeDue

P = '/api/pharmacist/'
SUMMARY = {'diagnosis': 'Viral fever', 'course': 'Fever settled in 2 days on supportive care.', 'advice': 'Rest, fluids.'}


class UatScript(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.s = demo_seed.seed()

    def setUp(self):
        cache.clear()
        self.ledger = []
        s = self.s
        self.br, self.cons, self.stay = s['branch'], s['consultation'], s['stay']
        self.doc_profile = self.cons.doctor

    # ── helpers ──
    def user(self, role):
        return User.objects.get(username=self.s['users'][role])

    def call(self, who, method, url, body=None):
        cache.clear()
        c = APIClient()
        c.force_authenticate(who if isinstance(who, User) else self.user(who))
        return c.get(url, body or {}) if method == 'get' else getattr(c, method)(url, body or {}, format='json')

    def ok(self, r, *codes):
        self.assertIn(r.status_code, codes or (200, 201), getattr(r, 'data', None))
        return r

    def step(self, sid, title, fn):
        fn()
        self.ledger.append((sid, title))

    def stat_order(self, cons, kind='MEDICINE', **extra):
        body = {'consultation': cons.pk, 'frequency': 'STAT', **extra}
        body.update({'kind': 'MEDICINE', 'medicine': self.s['medicine'].pk, 'dose_quantity': '1'} if kind == 'MEDICINE' else {'kind': 'PROCEDURE', 'procedure': self.s['procedure'].pk})
        r = self.ok(self.call('Doctor', 'post', '/api/clinical/orders/', body))
        return Task.objects.filter(order_id=r.data['order_id']).order_by('due_at').first(), r

    def give(self, task, **extra):
        body = {'outcome': 'DONE', 'checks': ALL_CHECKS, 'done_at': (timezone.now() - timedelta(minutes=5)).isoformat(), 'timing_reason': 'uat', **extra}
        return self.call('Nurse', 'post', f'/api/nurse/tasks/{task.pk}/complete/', body)

    def fresh_paid_med_bill(self, age_minutes):
        b = PharmacyBill.objects.create(patient=self.s['patient'], branch=self.br, bill_status='DRAFT')
        PharmacyBillMedicineItem.objects.create(bill=b, batch=self.s['medicine_batch'], quantity=1)
        _recalculate_bill_totals(b)
        PharmacyBill.objects.filter(pk=b.pk).update(bill_status='COMPLETED')
        b.refresh_from_db()
        self.ok(self.call('Pharmacist', 'post', P + 'payments/pay/', {'bill_id': b.pk, 'amount': str(b.total_amount), 'method': 'CASH'}))
        PharmacyBill.objects.filter(pk=b.pk).update(created_at=timezone.now() - timedelta(minutes=age_minutes))
        return b

    # ── the script ──
    @override_settings(**FLAGS)
    def test_uat(self):
        s, c = self.s, self.cons
        doc_user = self.user('Doctor')
        today = timezone.localdate()
        st = {}

        def u01():                                                   # OP visit paid with excess cash -> change due (built by the seed)
            self.assertEqual(ChangeDue.objects.count(), 1)
            self.assertEqual(s['op_bill'].__class__.objects.get(pk=s['op_bill'].pk).payment_status, 'PAID')
        self.step('U01', 'OP bill paid at reception with excess cash → change due', u01)

        def u02():                                                   # OP give-now
            op = make_consultation(make_patient(self.br, 'Opie'), doc_user, self.doc_profile, self.br)
            task, _ = self.stat_order(op)
            self.ok(self.give(task))
            self.assertTrue(PharmacyBillAdministeredItem.objects.filter(task_completion__task=task).exists())
            st['op'] = op
        self.step('U02', 'OP give-now: doctor orders, nurse gives, billed', u02)

        def u03():                                                   # Observation -> convert to IP -> advance deposit
            obs = make_consultation(make_patient(self.br, 'Obi'), doc_user, self.doc_profile, self.br)
            r = self.ok(self.call('Doctor', 'post', f'/api/doctor/consultations/{obs.pk}/observe/', {'reason': 'chest pain', 'room_bed': 'Obs 1'}))
            r2 = self.ok(self.call('Doctor', 'post', f"/api/doctor/stays/{r.data['stay_id']}/convert-to-ip/", {'reason': 'worsened'}))
            self.assertEqual(r2.data['stay_type'], 'IP')
            dep = self.ok(self.call('Receptionist', 'post', '/api/reception/deposits/', {'consultation_id': obs.pk, 'amount': '200', 'method': 'CASH'}))
            self.assertTrue(Payment.objects.filter(kind='ADVANCE_DEPOSIT', branch=self.br).exists())
        self.step('U03', 'Observation → convert to IP → advance deposit', u03)

        def u04():                                                   # daily interim bills (seed) — partial payment (seed)
            self.assertEqual(len(s['stay_bills']), 2)
            self.assertEqual(PharmacyBill.objects.get(pk=s['partial_bill'].pk).payment_state, 'PARTIAL')
        self.step('U04', 'Daily interim bills issued; partial payment taken', u04)

        def u05():                                                   # late entry
            at = _ist(today, 6, 0)
            with mock.patch('django.utils.timezone.now', return_value=at):
                task, _ = self.stat_order(c, kind='PROCEDURE')
                body = {'outcome': 'DONE', 'checks': ALL_CHECKS, 'done_at': _ist(today - timedelta(days=1), 22, 30).isoformat(), 'timing_reason': 'uat late'}
                self.ok(self.call('Nurse', 'post', f'/api/nurse/tasks/{task.pk}/complete/', body))
            self.assertTrue(PharmacyBillProcedureItem.objects.filter(task_completion__task=task, is_late_entry=True).exists())
        self.step('U05', 'Late entry for yesterday evening is flagged as late', u05)

        def u06():                                                   # void a billed dose (written off: see KnownBugs for the return-to-stock variant)
            task, _ = self.stat_order(c)
            self.ok(self.give(task))
            line = PharmacyBillAdministeredItem.objects.get(task_completion__task=task)
            before = MedicineBatch.objects.get(pk=s['medicine_batch'].pk).quantity
            self.ok(self.call('Pharmacist', 'post', P + f'treatment-lines/administered/{line.pk}/void/', {'reason': 'given twice', 'action': 'WRITE_OFF'}))
            line.refresh_from_db()
            self.assertTrue(line.voided)
            self.assertEqual(MedicineBatch.objects.get(pk=s['medicine_batch'].pk).quantity, before)      # written off: stock is not put back
        self.step('U06', 'Void a billed dose (write-off); it leaves the bill', u06)

        def u07():                                                   # refund inside 5 minutes (seed) and after 5 minutes with manager approval
            self.assertTrue(Cancellation.objects.filter(bill=s['refunded_bill'], within_window=True).exists())
            late = self.fresh_paid_med_bill(10)
            r = self.call('Pharmacist', 'post', P + f'bills/{late.pk}/cancel-refund/', {'scope': 'BILL', 'reason': 'wrong item'})
            self.assertEqual(r.status_code, 202, r.data)
            req = RefundRequest.objects.get(bill=late)
            self.assertEqual(self.call('Pharmacist', 'post', P + f'refund-requests/{req.pk}/approve/', {}).status_code, 403)       # not the pharmacist
            self.ok(self.call('Manager', 'post', P + f'refund-requests/{req.pk}/approve/', {'note': 'ok'}))
            can = Cancellation.objects.get(bill=late)
            self.assertEqual((can.within_window, can.approved_by_id), (False, self.user('Manager').pk))
        self.step('U07', 'Refund inside 5 minutes is immediate; after 5 minutes it needs the manager', u07)

        def u08():                                                   # allergy warning and override
            self.ok(self.call('Doctor', 'post', '/api/clinical/allergies/', {'consultation': c.pk, 'substance': 'Amoxicillin'}))
            body = {'consultation': c.pk, 'kind': 'MEDICINE', 'medicine': Medicine.objects.get(name='Amoxicillin 250').pk, 'dose_quantity': '1', 'frequency': 'STAT'}
            r = self.call('Doctor', 'post', '/api/clinical/orders/', body)
            self.assertEqual((r.status_code, r.data['code']), (409, 'allergy_override_required'))
            o = self.ok(self.call('Doctor', 'post', '/api/clinical/orders/', {**body, 'allergy_override_reason': 'Benefit outweighs risk; monitored'}))
            t = Task.objects.filter(order_id=o.data['order_id']).first()
            r = self.give(t)
            self.assertEqual((r.status_code, r.data['code']), (409, 'allergy_confirm_required'))        # the nurse must confirm the override
            self.ok(self.give(t, allergy_confirm=True))
            self.assertTrue(SafetyEvent.objects.filter(kind=SafetyEventKind.ALLERGY_OVERRIDE, consultation=c).exists())
        self.step('U08', 'Allergy warning blocks the order; the doctor overrides with a reason; the nurse must confirm it', u08)

        def u09():                                                   # controlled drug co-sign
            self.ok(self.call('Pharmacist', 'patch', P + f"medicines/{s['medicine'].pk}/update/", {'is_controlled': True}), 200, 202)
            task, _ = self.stat_order(c)
            r = self.give(task)
            self.assertEqual((r.status_code, r.data['code']), (409, 'cosign_required'))
            witness, _ = make_staff(self.br, 'Nurse')
            self.ok(self.give(task, cosign={'username': witness.username, 'password': PASSWORD}))
            reg = ControlledDrugRegister.objects.get(completion__task=task)
            self.assertEqual(reg.witness_id, witness.pk)
            Medicine.objects.filter(pk=s['medicine'].pk).update(is_controlled=False)
        self.step('U09', 'Controlled drug cannot be given without a witness; with a witness it is registered', u09)

        def u10():                                                   # doctor-visit + nursing charges, lab (hospital-run vs third-party)
            from clinical.models import NursingService, NursingTariff
            self.ok(self.call('Admin', 'post', '/api/clinical/tariffs/doctor-visits/', {'fee': '250', 'gst_percentage': '5'}))
            NursingTariff.objects.create(branch=self.br, stay_type='IP', daily_charge=Decimal('300'), gst_percentage=Decimal('5'))
            svc = NursingService.objects.create(branch=self.br, name='Catheter care', price=Decimal('150'), gst_percentage=Decimal('5'))
            from clinical.models import DoctorVisitChargeSetting
            DoctorVisitChargeSetting.objects.update_or_create(branch=self.br, doctor=self.doc_profile, doctor_key=self.doc_profile.pk, guest_key=0, defaults={'visit_charge_enabled': True})   # the admin's switch (CR-1)
            self.ok(self.call('Nurse', 'post', '/api/nurse/doctor-visits/', {'consultation': c.pk, 'doctor': self.doc_profile.pk}))
            self.ok(self.call('Nurse', 'post', '/api/nurse/nursing-services/', {'consultation': c.pk, 'service': svc.pk}))
            sc.run_daily_nursing_job()
            world = SimpleNamespace(branch=self.br, cons=c, patient=s['patient'], doc_user=doc_user)

            def lab_bill(price):
                test = make_lab_test(self.br, f'T{LabTest.objects.count() + 1}')
                LabTest.objects.filter(pk=test.pk).update(price=Decimal(price))
                req = LabRequest.objects.create(branch=self.br, consultation=c, patient=s['patient'], requested_by=doc_user)
                LabRequestItem.objects.create(lab_request=req, test=test)
                return LabBill.objects.create(lab_request=req, patient=s['patient'], subtotal=Decimal(price), discount=0, paid_amount=0, payment_method='NONE', billed_by=doc_user)

            HospitalSettings.objects.update_or_create(branch=self.br, defaults={'lab_operator': 'HOSPITAL'})
            self.assertEqual(stay_lab.link_if_stay(lab_bill('100.00')).status, 'LINKED')           # hospital-run lab: billed to the stay
            self.assertEqual(LabStayLink.objects.count(), 1)
        self.step('U10', 'Visit + nursing charges and lab charges (hospital-run only) are queued for the discharge bill', u10)

        def u11():                                                   # change due returned
            cd = ChangeDue.objects.get(status='PENDING')
            self.ok(self.call('Receptionist', 'post', f'/api/reception/change-due/{cd.pk}/return/', {'amount': str(cd.change_due)}))
            cd.refresh_from_db()
            self.assertNotEqual(cd.status, 'PENDING')
        self.step('U11', 'Change due returned to the patient', u11)

        base = f'/api/clinical/stays/{self.stay.pk}/discharge/'

        def u12():                                                   # waiver, discharge bill, discharge
            self.ok(self.call('Doctor', 'post', base + 'initiate/', {'outcome': 'DISCHARGED', 'note': 'doing well'}))
            self.ok(self.call('Doctor', 'put', base + 'summary/', SUMMARY))
            r = self.ok(self.call('Doctor', 'post', base + 'prepare-bill/'))
            final = PharmacyBill.objects.get(pk=r.data['final_bill']['bill_id'])
            sections = set(final.service_lines.values_list('section', flat=True))
            self.assertEqual(sections, {'VISITS', 'NURSING', 'LAB'})                    # doctor visit, nursing and (hospital-run) lab on the discharge bill
            w = self.ok(self.call('Pharmacist', 'post', P + 'waivers/', {'consultation_id': c.pk, 'amount': '5.00', 'category': 'GOODWILL', 'reason': 'long wait'}))
            self.assertEqual(self.call('Pharmacist', 'post', P + f"waivers/{w.data['request_id']}/approve/", {}).status_code, 403)
            self.ok(self.call('Manager', 'post', P + f"waivers/{w.data['request_id']}/approve/", {'note': 'fine'}))
            self.assertEqual(WaiverRequest.objects.get(pk=w.data['request_id']).status, 'APPROVED')
            for b in clearance.pharmacy_bills(c):
                bal = pay.balance(b)
                if bal > 0:
                    self.ok(self.call('Pharmacist', 'post', P + 'payments/pay/', {'bill_id': b.pk, 'amount': str(bal), 'method': 'CASH'}))
            self.ok(self.call('Doctor', 'post', base + 'complete/'))
            self.assertEqual(Consultation.objects.get(pk=c.pk).status, 'COMPLETED')                  # discharged: the stay is closed
        self.step('U12', 'Waiver (manager only) → discharge bill → paid → discharged', u12)

        def u12b():                                                  # a THIRD_PARTY-lab branch puts no lab charge on the stay bill
            final = PharmacyBill.objects.get(consultation=c, bill_kind='FINAL')
            self.assertTrue(final.service_lines.filter(section='LAB').exists())              # hospital-run: the lab charge is on the discharge bill
            self.assertTrue(stay_lab.branch_runs_lab(self.br))
            HospitalSettings.objects.update_or_create(branch=self.br, defaults={'lab_operator': 'THIRD_PARTY'})
            self.assertFalse(stay_lab.branch_runs_lab(self.br))                                # third-party: no lab charge is linked or billed to a stay (D53)
            self.assertIsNone(stay_lab.link_if_stay(LabBill.objects.filter(patient=s['patient']).first()))
            HospitalSettings.objects.update_or_create(branch=self.br, defaults={'lab_operator': 'HOSPITAL'})
        self.step('U12b', 'Lab charges: included at a hospital-run lab, excluded at a third-party lab', u12b)

        def u13():                                                   # everything agrees at the end
            runs = rec.run_branch(self.br, trigger='MANUAL')
            self.assertEqual({r.kind: (r.status, r.problem_count) for r in runs}, {'STOCK': ('CLEAN', 0), 'PAYMENTS': ('CLEAN', 0), 'DATA': ('CLEAN', 0)},
                             [r.details for r in runs if r.problem_count])
            res = data_checks.check_all(self.br)
            self.assertEqual({k: v for k, v in res.items() if v}, {})
        self.step('U13', 'All reconciliations and data checks are CLEAN', u13)

        print('\nUAT AUTOMATED STEPS PASSED:')
        for sid, title in self.ledger:
            print(f'  {sid}  {title}')


class KnownBugs(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.s = demo_seed.seed()

    @override_settings(**FLAGS)
    def test_FIXED_a_return_to_stock_void_leaves_the_stock_reconciliation_clean(self):
        """
        FIXED (approved). bedside.void_line() puts the stock back and sets line.return_stock_log in memory, but its final
        line.save(update_fields=[...]) does not list 'return_stock_log', so the link is never stored. The stock IS returned (batch quantity goes up),
        yet the nightly STOCK reconciliation reports 'return_missing' for every such void. One-line fix: add 'return_stock_log' to update_fields.
        When fixed this test passes, the run flags it, and the decorator must be removed.
        """
        s = self.s
        client = APIClient()
        client.force_authenticate(User.objects.get(username=s['users']['Doctor']))
        r = client.post('/api/clinical/orders/', {'consultation': s['consultation'].pk, 'kind': 'MEDICINE', 'medicine': s['medicine'].pk, 'dose_quantity': '1', 'frequency': 'STAT'}, format='json')
        task = Task.objects.filter(order_id=r.data['order_id']).first()
        client.force_authenticate(User.objects.get(username=s['users']['Nurse']))
        client.post(f'/api/nurse/tasks/{task.pk}/complete/', {'outcome': 'DONE', 'checks': ALL_CHECKS, 'done_at': (timezone.now() - timedelta(minutes=5)).isoformat(), 'timing_reason': 'x'}, format='json')
        line = PharmacyBillAdministeredItem.objects.get(task_completion__task=task)
        client.force_authenticate(User.objects.get(username=s['users']['Pharmacist']))
        client.post(P + f'treatment-lines/administered/{line.pk}/void/', {'reason': 'x', 'action': 'RETURN_TO_STOCK'}, format='json')
        self.assertEqual(rec.run_kind(s['branch'], 'STOCK').status, 'CLEAN')
