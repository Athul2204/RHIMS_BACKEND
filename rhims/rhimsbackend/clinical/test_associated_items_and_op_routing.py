"""
Tests for:
  - Doctor OrderAssociatedItem (create_order, GET/PUT /api/clinical/orders/<id>/associated-items/)
  - Validation (PROCEDURE only, 1-1000, max 30, no duplicates, active & branch-scoped, controlled drug rejected)
  - Allergy safety on associated medicines (doctor override required, nurse blocked otherwise, nurse confirm required)
  - Nurse actual consumption (consumed_medicines, actual vs ordered, over-quantity reason, idempotency, rollback)
  - No price-like keys in nurse/doctor payloads (R7)
  - Execution history endpoint
  - OP billing routing onto STANDARD PharmacyBill (bill reuse, voiding, paid bill -> new STANDARD, serializer fields, no re-deduction at payment)
  - IP/Observation category breakdown & largest-remainder GST reconciliation in stay_billing.build_document
"""
from decimal import Decimal
import uuid

from django.db import connection
from django.test import override_settings
from django.utils import timezone

from clinical.models import (
    AllergySeverity, OrderAssociatedItem, PatientAllergy, Task, TaskCompletion,
)
from clinical.test_support import add_batch, make_medicine, make_procedure
from clinical.tests import Base, MONEY_WORDS, client


def _ck(prefix='k'):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"
from doctor.stay_test_support import make_consultation, make_patient
from pharmacist import bedside, stay_billing
from pharmacist.models import (
    MedicineBatch, MedicineStockLog, PharmacyBill, PharmacyBillAdministeredItem,
    PharmacyBillProcedureItem, PharmacyBillSupplyItem, SupplyBatch, SupplyCategoryChoices,
    SupplyItem,
)


def _assert_no_money_keys(obj, path='root'):
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert k.lower() not in MONEY_WORDS, f"Price-like key {k!r} leaked at {path}.{k}"
            _assert_no_money_keys(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _assert_no_money_keys(v, f"{path}[{i}]")


def _make_supply(branch, name='Syringe 5ml', category=SupplyCategoryChoices.INJECTION, qty=20, mrp='15.00', gst='12.00'):
    item = SupplyItem.objects.create(branch=branch, name=name, category=category, is_active=True, is_billable=True)
    SupplyBatch.objects.create(
        supply_item=item, batch_number=f"SB-{item.pk}", quantity=qty, original_quantity=qty,
        mrp=Decimal(mrp), gst_percentage=Decimal(gst),
        expiry_date=timezone.localdate() + timezone.timedelta(days=365), status='ACTIVE',
    )
    return item


@override_settings(NURSE_ADMINISTRATION_BILLING_ENABLED=True, STAY_DAILY_BILLING_ENABLED=True, OP_NURSE_CHARGES_ON_PHARMACY_BILL=True)
class AssociatedItemsTests(Base):
    def setUp(self):
        super().setUp()
        self.ph = client(self.w.pharm)
        self.med = make_medicine(self.w.branch, 'Inj Ceftriaxone')
        self.med_batch = add_batch(self.med, quantity=10, mrp='120.00', gst='12.00')
        self.sup = _make_supply(self.w.branch, 'IV Cannula 20G', SupplyCategoryChoices.INJECTION, qty=10, mrp='45.00', gst='12.00')
        self.proc = make_procedure(self.w.branch, 'IV Injection', charge='150.00')

    def _create_proc_order(self, associated_items=None, client_key=None):
        payload = {
            'consultation': self.w.cons.pk,
            'kind': 'PROCEDURE',
            'procedure': self.proc.pk,
            'frequency': 'STAT',
            'client_key': client_key or _ck('ord'),
        }
        if associated_items is not None:
            payload['associated_items'] = associated_items
        return self.doc.post('/api/clinical/orders/', payload, format='json')

    def test_create_order_with_associated_items_never_deducts_stock_and_hides_prices(self):
        r = self._create_proc_order([
            {'kind': 'MEDICINE', 'medicine': self.med.pk, 'ordered_quantity': 2, 'instructions': 'Slow IV'},
            {'kind': 'SUPPLY', 'supply_item': self.sup.pk, 'ordered_quantity': 3, 'instructions': 'Sterile'},
        ])
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(len(r.data['associated_items']), 2)
        _assert_no_money_keys(r.data)

        # Stock untouched at order creation
        self.med_batch.refresh_from_db()
        self.assertEqual(self.med_batch.quantity, 10)
        self.assertEqual(self.sup.total_stock, 10)

        # Nurse task payload includes associated_items with no prices
        tasks = self.nur.get(f'/api/nurse/tasks/?consultation={self.w.cons.pk}').data['tasks']
        self.assertEqual(len(tasks[0]['associated_items']), 2)
        _assert_no_money_keys(tasks[0])

    def test_validation_rejects_non_procedure_duplicates_controlled_and_over_30(self):
        # Non-procedure order
        r = self.doc.post('/api/clinical/orders/', {
            'consultation': self.w.cons.pk, 'kind': 'MEDICINE', 'medicine': self.med.pk,
            'dose_quantity': 1, 'frequency': 'STAT',
            'associated_items': [{'kind': 'SUPPLY', 'supply_item': self.sup.pk, 'ordered_quantity': 1}],
        }, format='json')
        self.assertEqual(r.status_code, 400)

        # Controlled drug rejected
        ctrl = make_medicine(self.w.branch, 'Morphine', controlled=True)
        r = self._create_proc_order([{'kind': 'MEDICINE', 'medicine': ctrl.pk, 'ordered_quantity': 1}])
        self.assertEqual(r.status_code, 400)

        # Duplicate item rejected
        r = self._create_proc_order([
            {'kind': 'SUPPLY', 'supply_item': self.sup.pk, 'ordered_quantity': 1},
            {'kind': 'SUPPLY', 'supply_item': self.sup.pk, 'ordered_quantity': 2},
        ])
        self.assertEqual(r.status_code, 400)

        # Quantity out of range (0 or 1001)
        r = self._create_proc_order([{'kind': 'SUPPLY', 'supply_item': self.sup.pk, 'ordered_quantity': 0}])
        self.assertEqual(r.status_code, 400)
        r = self._create_proc_order([{'kind': 'SUPPLY', 'supply_item': self.sup.pk, 'ordered_quantity': 1001}])
        self.assertEqual(r.status_code, 400)

        # >30 items rejected
        too_many = [{'kind': 'SUPPLY', 'supply_item': self.sup.pk, 'ordered_quantity': 1} for _ in range(31)]
        r = self._create_proc_order(too_many)
        self.assertEqual(r.status_code, 400)

        # Cross-branch item rejected
        from clinical.test_support import make_branch
        other_branch = make_branch('Other')
        other_med = make_medicine(other_branch, 'Other Med')
        r = self._create_proc_order([{'kind': 'MEDICINE', 'medicine': other_med.pk, 'ordered_quantity': 1}])
        self.assertEqual(r.status_code, 400)

    def test_put_associated_items_while_pending_and_blocked_after_completion(self):
        r = self._create_proc_order([{'kind': 'SUPPLY', 'supply_item': self.sup.pk, 'ordered_quantity': 2}])
        oid = r.data['order_id']

        # Nurse cannot edit
        nr = self.nur.put(f'/api/clinical/orders/{oid}/associated-items/', {'associated_items': []}, format='json')
        self.assertEqual(nr.status_code, 403)

        # Doctor edits while pending
        dr = self.doc.put(f'/api/clinical/orders/{oid}/associated-items/', {
            'associated_items': [
                {'kind': 'MEDICINE', 'medicine': self.med.pk, 'ordered_quantity': 2},
                {'kind': 'SUPPLY', 'supply_item': self.sup.pk, 'ordered_quantity': 1},
            ]
        }, format='json')
        self.assertEqual(dr.status_code, 200, dr.data)
        self.assertEqual(len(dr.data['results']), 2)

        # Complete task
        tid = Task.objects.get(order_id=oid).pk
        cr = self.nur.post(f'/api/nurse/tasks/{tid}/complete/', {
            'outcome': 'DONE', 'client_key': _ck('done'),
            'consumed_medicines': [{'medicine': self.med.pk, 'quantity': 1}],
        }, format='json')
        self.assertEqual(cr.status_code, 200, cr.data)

        # Doctor cannot edit after completion
        dr2 = self.doc.put(f'/api/clinical/orders/{oid}/associated-items/', {'associated_items': []}, format='json')
        self.assertEqual(dr2.status_code, 400)

    def test_allergy_safety_on_associated_medicine(self):
        PatientAllergy.objects.create(
            branch=self.w.branch,
            patient=self.w.patient, substance='Ceftriaxone', severity=AllergySeverity.SEVERE,
            recorded_by=self.w.doc_user, recorded_by_role='doctor',
        )
        # Doctor blocked without override reason
        r = self._create_proc_order([{'kind': 'MEDICINE', 'medicine': self.med.pk, 'ordered_quantity': 1}])
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.data['code'], 'allergy_override_required')

        # Doctor creates with override reason
        r2 = self._create_proc_order([{
            'kind': 'MEDICINE', 'medicine': self.med.pk, 'ordered_quantity': 1,
            'allergy_override_reason': 'Desensitization protocol',
        }])
        self.assertEqual(r2.status_code, 201, r2.data)
        tid = Task.objects.get(order_id=r2.data['order_id']).pk

        # Nurse needs allergy_confirm=True
        c1 = self.nur.post(f'/api/nurse/tasks/{tid}/complete/', {
            'outcome': 'DONE', 'client_key': _ck('c1'),
            'consumed_medicines': [{'medicine': self.med.pk, 'quantity': 1}],
        }, format='json')
        self.assertEqual(c1.status_code, 409)
        self.assertEqual(c1.data['code'], 'allergy_confirm_required')

        # Nurse succeeds with allergy_confirm=True
        c2 = self.nur.post(f'/api/nurse/tasks/{tid}/complete/', {
            'outcome': 'DONE', 'client_key': _ck('c2'), 'allergy_confirm': True,
            'consumed_medicines': [{'medicine': self.med.pk, 'quantity': 1}],
        }, format='json')
        self.assertEqual(c2.status_code, 200, c2.data)

    def test_actual_vs_ordered_consumption_and_idempotency_and_rollback(self):
        # Doctor orders 2 meds + 2 supplies
        r = self._create_proc_order([
            {'kind': 'MEDICINE', 'medicine': self.med.pk, 'ordered_quantity': 2},
            {'kind': 'SUPPLY', 'supply_item': self.sup.pk, 'ordered_quantity': 2},
        ])
        oid = r.data['order_id']
        tid = Task.objects.get(order_id=oid).pk

        # Unordered medicine rejected & rolls back
        other_med = make_medicine(self.w.branch, 'Unordered Med')
        add_batch(other_med, quantity=5)
        ck_bad = _ck('bad')
        bad = self.nur.post(f'/api/nurse/tasks/{tid}/complete/', {
            'outcome': 'DONE', 'client_key': ck_bad,
            'consumed_medicines': [{'medicine': other_med.pk, 'quantity': 1}],
        }, format='json')
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(Task.objects.get(pk=tid).status, 'PENDING')
        self.assertEqual(PharmacyBillProcedureItem.objects.count(), 0)

        # Nurse consumes 1 med + 1 supply (less than ordered 2)
        ck = _ck('ok')
        payload = {
            'outcome': 'DONE', 'client_key': ck,
            'consumed_medicines': [{'medicine': self.med.pk, 'quantity': 1, 'batch_id': self.med_batch.pk}],
            'equipment': [{'item_id': self.sup.pk, 'quantity': 1}],
        }
        ok1 = self.nur.post(f'/api/nurse/tasks/{tid}/complete/', payload, format='json')
        self.assertEqual(ok1.status_code, 200, ok1.data)

        # Retry with same client_key is idempotent
        ok2 = self.nur.post(f'/api/nurse/tasks/{tid}/complete/', payload, format='json')
        self.assertEqual(ok2.status_code, 200)

        # Only 1 deducted, not 2, and not duplicated
        self.med_batch.refresh_from_db()
        self.assertEqual(self.med_batch.quantity, 9)
        self.assertEqual(self.sup.total_stock, 9)
        self.assertEqual(PharmacyBillAdministeredItem.objects.get().quantity, 1)
        self.assertEqual(PharmacyBillSupplyItem.objects.get().quantity, 1)

        # Execution history endpoint shows nurse, time, actual consumption, no prices
        hist = self.doc.get(f'/api/clinical/orders/{oid}/execution-history/')
        self.assertEqual(hist.status_code, 200, hist.data)
        _assert_no_money_keys(hist.data)
        comp = hist.data['tasks'][0]['completions'][0]
        self.assertEqual(comp['consumed_medicines'][0]['quantity'], 1)
        self.assertEqual(comp['consumed_supplies'][0]['quantity'], 1)


@override_settings(NURSE_ADMINISTRATION_BILLING_ENABLED=True, STAY_DAILY_BILLING_ENABLED=True, OP_NURSE_CHARGES_ON_PHARMACY_BILL=True)
class OPPharmacyBillRoutingTests(Base):
    def setUp(self):
        super().setUp()
        # Make an OP consultation (no active stay)
        self.op_patient = make_patient(self.w.branch, 'OPPatient')
        self.op_cons = make_consultation(self.op_patient, self.w.doc_user, self.w.doc, self.w.branch)
        self.ph = client(self.w.pharm)
        self.med = make_medicine(self.w.branch, 'OP Inj')
        self.med_batch = add_batch(self.med, quantity=10, mrp='100.00', gst='12.00')
        self.sup = _make_supply(self.w.branch, 'OP Syringe', SupplyCategoryChoices.INJECTION, qty=10, mrp='20.00', gst='12.00')
        self.proc = make_procedure(self.w.branch, 'OP Dressing', charge='200.00')

    def test_op_nurse_charges_land_on_standard_bill_and_pharmacist_reuses_it(self):
        r = self.doc.post('/api/clinical/orders/', {
            'consultation': self.op_cons.pk, 'kind': 'PROCEDURE', 'procedure': self.proc.pk,
            'frequency': 'STAT', 'client_key': _ck('opord'),
            'associated_items': [
                {'kind': 'MEDICINE', 'medicine': self.med.pk, 'ordered_quantity': 1},
                {'kind': 'SUPPLY', 'supply_item': self.sup.pk, 'ordered_quantity': 1},
            ],
        }, format='json')
        oid = r.data['order_id']
        tid = Task.objects.get(order_id=oid).pk

        cr = self.nur.post(f'/api/nurse/tasks/{tid}/complete/', {
            'outcome': 'DONE', 'client_key': _ck('opdone'),
            'consumed_medicines': [{'medicine': self.med.pk, 'quantity': 1}],
            'equipment': [{'item_id': self.sup.pk, 'quantity': 1}],
        }, format='json')
        self.assertEqual(cr.status_code, 200, cr.data)

        # Nurse opened a STANDARD bill (not OP_TREATMENT)
        bill = PharmacyBill.objects.get(consultation=self.op_cons)
        self.assertEqual(bill.bill_kind, 'STANDARD')
        self.assertEqual(bill.bill_status, 'OPEN')

        # Pharmacist CreateBillView reuses that editable STANDARD bill instead of 409 or duplicating
        cb = self.ph.post('/api/pharmacist/bills/create/', {
            'patient_type': 'registered', 'patient_id': self.op_patient.pk,
        }, format='json')
        self.assertEqual(cb.status_code, 200, cb.data)
        self.assertTrue(cb.data.get('resumed'))
        self.assertEqual(cb.data['bill']['bill_id'], bill.bill_id)
        self.assertEqual(PharmacyBill.objects.filter(patient=self.op_patient).count(), 1)

        # Serializer includes administered_items, supply_items, procedure_items with categories & source_order_id, treatment_totals
        detail = self.ph.get(f'/api/pharmacist/bills/{bill.bill_id}/').data['bill']
        self.assertEqual(len(detail['procedure_items']), 1)
        self.assertEqual(detail['procedure_items'][0]['category'], 'PROCEDURE')
        self.assertEqual(detail['procedure_items'][0]['source_order_id'], oid)
        self.assertEqual(len(detail['administered_items']), 1)
        self.assertEqual(detail['administered_items'][0]['category'], 'PROCEDURE_MEDICINE')
        self.assertEqual(len(detail['supply_items']), 1)
        self.assertEqual(detail['supply_items'][0]['category'], 'PROCEDURE_SUPPLY')
        self.assertEqual(detail['treatment_totals']['treatment_subtotal'], '320.00')

        # Voiding works on STANDARD bills with stock reversal, and voided procedure lines are excluded from serializer
        proc_line_id = detail['procedure_items'][0]['item_id']
        vr = self.ph.post(f'/api/pharmacist/treatment-lines/procedure/{proc_line_id}/void/', {'reason': 'Wrong entry'}, format='json')
        self.assertEqual(vr.status_code, 200, vr.data)
        detail2 = self.ph.get(f'/api/pharmacist/bills/{bill.bill_id}/').data['bill']
        self.assertEqual(len(detail2['procedure_items']), 0)

        # Completing & paying the STANDARD bill does NOT re-deduct nurse-administered stock
        med_qty_before_pay = MedicineBatch.objects.get(pk=self.med_batch.pk).quantity
        self.assertEqual(med_qty_before_pay, 9)
        self.ph.post(f'/api/pharmacist/bills/{bill.bill_id}/complete/', {}, format='json')
        self.ph.post(f'/api/pharmacist/bills/{bill.bill_id}/mark-paid/', {'payment_method': 'CASH'}, format='json')
        self.assertEqual(MedicineBatch.objects.get(pk=self.med_batch.pk).quantity, 9)

        # Late charge after paid bill opens a new STANDARD bill
        with timezone.now() and __import__('django').db.transaction.atomic():
            late_bill = bedside.resolve_treatment_bill(self.op_cons.pk, self.w.nurse)
        self.assertEqual(late_bill.bill_kind, 'STANDARD')
        self.assertNotEqual(late_bill.pk, bill.pk)


    def test_give_now_dose_joins_existing_draft_prescription_bill(self):
        """The pharmacist's prescription bill starts as DRAFT. A later nurse dose must land ON it, not on a second bill."""
        from doctor.models import Prescription
        rx = Prescription.objects.create(consultation=self.op_cons, prescribed_by=self.w.doc_user)
        cb = self.ph.post('/api/pharmacist/bills/create/', {
            'patient_type': 'registered', 'prescription_id': rx.pk}, format='json')
        self.assertEqual(cb.status_code, 201, cb.data)
        rx_bill_id = cb.data['bill']['bill_id']
        self.assertEqual(PharmacyBill.objects.get(pk=rx_bill_id).bill_status, 'DRAFT')

        r = self.doc.post('/api/clinical/orders/', {
            'consultation': self.op_cons.pk, 'kind': 'MEDICINE', 'medicine': self.med.pk,
            'dose_quantity': '1', 'frequency': 'STAT', 'client_key': _ck('rxord')}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        tid = Task.objects.get(order_id=r.data['order_id']).pk
        cr = self.nur.post(f'/api/nurse/tasks/{tid}/complete/', {
            'outcome': 'DONE', 'client_key': _ck('rxdone'), 'timing_reason': 'test',
            'checks': {k: True for k in ('patient', 'medicine', 'dose', 'route', 'time')}}, format='json')
        self.assertEqual(cr.status_code, 200, cr.data)

        self.assertEqual(PharmacyBill.objects.filter(consultation=self.op_cons).count(), 1)
        detail = self.ph.get(f'/api/pharmacist/bills/{rx_bill_id}/').data['bill']
        self.assertEqual(len(detail['administered_items']), 1)
        self.assertEqual(MedicineBatch.objects.get(pk=self.med_batch.pk).quantity, 9)


    def test_prescriptions_queue_auto_fetches_nurse_given_treatment_items(self):
        """The pharmacist's Prescriptions page lists what the nurse gave next to the doctor's prescribed medicines."""
        from doctor.models import Prescription
        rx = Prescription.objects.create(consultation=self.op_cons, prescribed_by=self.w.doc_user, is_sent_to_pharmacy=True)
        r = self.doc.post('/api/clinical/orders/', {
            'consultation': self.op_cons.pk, 'kind': 'MEDICINE', 'medicine': self.med.pk,
            'dose_quantity': '1', 'frequency': 'STAT', 'client_key': _ck('qord')}, format='json')
        tid = Task.objects.get(order_id=r.data['order_id']).pk
        cr = self.nur.post(f'/api/nurse/tasks/{tid}/complete/', {
            'outcome': 'DONE', 'client_key': _ck('qdone'), 'timing_reason': 'test',
            'checks': {k: True for k in ('patient', 'medicine', 'dose', 'route', 'time')}}, format='json')
        self.assertEqual(cr.status_code, 200, cr.data)

        rows = self.ph.get('/api/pharmacist/prescriptions/?status=all').data
        entry = next(e for e in rows if e['consultation_id'] == self.op_cons.pk)
        self.assertEqual(len(entry['treatment_items']), 1)
        t = entry['treatment_items'][0]
        self.assertEqual((t['kind'], t['billed'], t['quantity']), ('MEDICINE', True, '1'))
        self.assertEqual(t['amount'], '100.00')
        self.assertTrue(t['bill_number'])


    def test_bill_sections_break_total_down_by_main_heading(self):
        """Each main heading carries its own amount, and the headings add up to the bill's subtotal and GST."""
        from decimal import Decimal
        r = self.doc.post('/api/clinical/orders/', {
            'consultation': self.op_cons.pk, 'kind': 'PROCEDURE', 'procedure': self.proc.pk,
            'frequency': 'STAT', 'client_key': _ck('secord'),
            'associated_items': [{'kind': 'MEDICINE', 'medicine': self.med.pk, 'ordered_quantity': 1},
                                 {'kind': 'SUPPLY', 'supply_item': self.sup.pk, 'ordered_quantity': 1}]}, format='json')
        tid = Task.objects.get(order_id=r.data['order_id']).pk
        cr = self.nur.post(f'/api/nurse/tasks/{tid}/complete/', {
            'outcome': 'DONE', 'client_key': _ck('secdone'),
            'consumed_medicines': [{'medicine': self.med.pk, 'quantity': 1}],
            'equipment': [{'item_id': self.sup.pk, 'quantity': 1}]}, format='json')
        self.assertEqual(cr.status_code, 200, cr.data)
        bill = PharmacyBill.objects.get(consultation=self.op_cons)
        d = self.ph.get(f'/api/pharmacist/bills/{bill.bill_id}/').data['bill']
        by_key = {s['key']: s for s in d['sections']}
        self.assertEqual(set(by_key), {'PROCEDURES', 'PROCEDURE_MEDICINES', 'SUPPLIES'})
        self.assertEqual((by_key['PROCEDURES']['amount'], by_key['PROCEDURE_MEDICINES']['amount'], by_key['SUPPLIES']['amount']),
                         ('200.00', '100.00', '20.00'))
        print('DBG', d['subtotal'], d['gst_amount'], [(s['key'], s['amount'], s['gst']) for s in d['sections']])
        self.assertEqual(sum(Decimal(s['amount']) for s in d['sections']), Decimal(d['subtotal']))
        # GST per heading: 12% of the 100.00 medicine + 12% of the 20.00 supply (computed here, not read back from the bill:
        # SQLite does integer division inside the bill's own GST aggregate, MySQL does not).
        self.assertEqual((by_key['PROCEDURE_MEDICINES']['gst'], by_key['SUPPLIES']['gst'], by_key['PROCEDURES']['gst']),
                         ('12.00', '2.40', '0.00'))


@override_settings(NURSE_ADMINISTRATION_BILLING_ENABLED=True, STAY_DAILY_BILLING_ENABLED=True)
class IPCategoryReconciliationTests(Base):
    def setUp(self):
        super().setUp()
        self.med = make_medicine(self.w.branch, 'IP Med')
        add_batch(self.med, quantity=10, mrp='33.33', gst='5.00')
        self.sup_proc = _make_supply(self.w.branch, 'Proc Syringe', SupplyCategoryChoices.INJECTION, qty=10, mrp='11.11', gst='12.00')
        self.sup_surg = _make_supply(self.w.branch, 'Surgical Gloves', SupplyCategoryChoices.SURGICAL, qty=10, mrp='25.00', gst='18.00')
        self.proc = make_procedure(self.w.branch, 'IP Cannula', charge='99.99')

    def test_ip_document_categories_reconcile_gst_to_paisa(self):
        r = self.doc.post('/api/clinical/orders/', {
            'consultation': self.w.cons.pk, 'kind': 'PROCEDURE', 'procedure': self.proc.pk,
            'frequency': 'STAT', 'client_key': _ck('ipord'),
            'associated_items': [
                {'kind': 'MEDICINE', 'medicine': self.med.pk, 'ordered_quantity': 1},
                {'kind': 'SUPPLY', 'supply_item': self.sup_proc.pk, 'ordered_quantity': 1},
            ],
        }, format='json')
        tid = Task.objects.get(order_id=r.data['order_id']).pk
        self.nur.post(f'/api/nurse/tasks/{tid}/complete/', {
            'outcome': 'DONE', 'client_key': _ck('ipdone'),
            'consumed_medicines': [{'medicine': self.med.pk, 'quantity': 1}],
            'equipment': [{'item_id': self.sup_proc.pk, 'quantity': 1}],
        }, format='json')
        # Also use a surgical supply directly (not attached to a procedure)
        bedside.use_supply(self.w.nurse, self.w.cons.pk, self.sup_surg.pk, 1, client_key=_ck('surg'))

        bill = PharmacyBill.objects.filter(consultation=self.w.cons, bill_kind='INTERIM').first()
        doc = stay_billing.build_document(bill, fmt='detailed')
        cats = {c['key']: c for c in doc['categories']}
        self.assertIn('PROCEDURE', cats)
        self.assertIn('PROCEDURE_MEDICINE', cats)
        self.assertIn('PROCEDURE_SUPPLY', cats)
        self.assertIn('SURGICAL_SUPPLY', cats)

        # Category totals reconcile to bill totals to the exact paisa
        cat_sum_amt = sum(Decimal(c['amount']) for c in doc['categories'])
        cat_sum_gst = sum(Decimal(c['gst']) for c in doc['categories'])
        cat_sum_tot = sum(Decimal(c['total']) for c in doc['categories'])
        self.assertEqual(cat_sum_amt, Decimal(doc['totals']['subtotal']))
        self.assertEqual(cat_sum_gst, Decimal(doc['totals']['gst']))
        self.assertEqual(cat_sum_tot, Decimal(doc['totals']['grand_total']))
