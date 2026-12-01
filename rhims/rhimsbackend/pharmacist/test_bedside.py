"""
Stage 4 tests — bedside deduction + treatment-bill lines.

Run against MySQL/MariaDB (the concurrency tests need real row locks):
    python manage.py test pharmacist.test_bedside
"""
import io
import threading
from datetime import timedelta
from decimal import Decimal

from django.core.management import call_command
from unittest import skipUnless

from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from administration.models import AuditLog
from clinical import services
from clinical.models import ShortageStatus, StockShortageFlag, Task, TaskCompletion
from clinical.services import ClinicalError
from clinical.test_support import World, add_batch, make_medicine, make_procedure
from clinical.tests import ALL_CHECKS, Base, client, keys, MONEY_WORDS
from pharmacist.models import (
    IdempotencyKey, MedicineBatch, MedicineStockLog, PatientContainer, PharmacyBill, PharmacyBillAdministeredItem,
    PharmacyBillGeneralItem, PharmacyBillMedicineItem, PharmacyBillProcedureItem, PharmacyBillSupplyItem, SupplyBatch,
    SupplyUsageLog, _recalculate_bill_totals,
)
from pharmacist.test_supplies_pricing import make_batch, make_item

ON = override_settings(NURSE_ADMINISTRATION_BILLING_ENABLED=True)


def treatment_bills(consultation=None):
    qs = PharmacyBill.objects.filter(bill_kind='TREATMENT')
    return qs.filter(consultation=consultation) if consultation else qs


@ON
class BedsideBase(Base):
    def setUp(self):
        super().setUp()
        self.ph = client(self.w.pharm)

    def give(self, med=None, qty='1', outcome='DONE', **body):
        """Doctor orders a STAT dose, the nurse completes it. Returns (response, task)."""
        order_body = {'medicine': (med or self.w.med).pk, 'dose_quantity': qty}
        r = self.med_order(**order_body)
        t = self.first_task(r.data['order_id'])
        extra = {'note': 'reason'} if outcome != 'DONE' else {}
        body.setdefault('timing_reason', 'repeat dose in test')       # Stage 2B warns about doses given close together
        return self.complete(t.pk, outcome, **extra, **body), t

    def qty(self, batch):
        return MedicineBatch.objects.get(pk=batch.pk).quantity

    def only_bill(self):
        return treatment_bills(self.w.cons).get()


# ───────────────────────── the core promise: deducted ONCE ─────────────────────────

class DeductOnceTests(BedsideBase):
    def test_given_dose_deducts_and_bills_then_payment_deducts_nothing_more(self):
        r, t = self.give()
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.qty(self.w.batch), 99)
        bill = self.only_bill()
        line = bill.administered_items.get()
        self.assertEqual((line.quantity, line.unit_mrp, bill.bill_status, bill.bill_kind), (1, Decimal('2.00'), 'OPEN', 'TREATMENT'))
        self.assertEqual((bill.subtotal, bill.total_amount, bill.bill_type), (Decimal('2.00'), Decimal('2.00'), 'BEDSIDE'))
        # the pharmacist settles the bill through the EXISTING complete -> mark-paid flow
        self.assertEqual(self.ph.post(f'/api/pharmacist/bills/{bill.pk}/complete/').status_code, 200)
        r = self.ph.post(f'/api/pharmacist/bills/{bill.pk}/mark-paid/', {'payment_method': 'CASH'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        bill.refresh_from_db()
        self.assertEqual(bill.bill_status, 'PAID')
        self.assertEqual(self.qty(self.w.batch), 99)                                   # still 99, NOT 98
        self.assertEqual(MedicineStockLog.objects.filter(batch=self.w.batch, change_type='OUT').count(), 1)
        self.assertFalse(bill.sent_to_reception)                                       # reception visibility is a later stage

    def test_retry_with_same_key_gives_one_deduction_and_one_line(self):
        order = self.med_order().data['order_id']
        t = self.first_task(order)
        a = self.complete(t.pk, client_key='k-dose-1')
        b = self.complete(t.pk, client_key='k-dose-1')
        self.assertEqual((a.status_code, b.status_code), (200, 200))
        self.assertEqual(self.qty(self.w.batch), 99)
        self.assertEqual(PharmacyBillAdministeredItem.objects.count(), 1)

    def test_flag_off_touches_nothing(self):
        with self.settings(NURSE_ADMINISTRATION_BILLING_ENABLED=False):
            self.give()
        self.assertEqual(self.qty(self.w.batch), 100)
        self.assertFalse(PharmacyBill.objects.exists())

    def test_held_missed_refused_create_nothing(self):
        for outcome in ('HELD', 'MISSED', 'REFUSED'):
            r, _ = self.give(outcome=outcome)
            self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.qty(self.w.batch), 100)
        self.assertFalse(PharmacyBill.objects.exists())
        self.assertFalse(PharmacyBillAdministeredItem.objects.exists())


# ───────────────────────── stock rules ─────────────────────────

class StockRuleTests(BedsideBase):
    def fresh(self, name='Amox', **kw):
        m = make_medicine(self.w.branch, name, **kw)
        return m

    def test_nurse_cannot_use_stock_reserved_by_a_ready_bill(self):
        m = self.fresh()
        b = add_batch(m, quantity=5, allocated=5)
        r, t = self.give(m)
        self.assertEqual((r.status_code, r.data['code']), (409, 'out_of_stock'))
        self.assertEqual(self.qty(b), 5)
        self.assertFalse(PharmacyBillAdministeredItem.objects.exists())

    def test_partial_availability_blocks_and_raises_one_flag(self):
        m = self.fresh()
        add_batch(m, quantity=5, allocated=4)                                           # only 1 usable
        r, t = self.give(m, qty='2')
        self.assertEqual((r.status_code, r.data['code']), (409, 'out_of_stock'))
        self.assertIn('Only 1', r.data['error'])
        self.assertEqual(StockShortageFlag.objects.filter(medicine=m, status=ShortageStatus.OPEN).count(), 1)
        t.refresh_from_db()
        self.assertEqual(t.status, 'PENDING')

    def test_fefo_across_batches_oldest_expiry_first(self):
        m = self.fresh()
        late = add_batch(m, quantity=10, days_to_expiry=200)
        soon = add_batch(m, quantity=1, days_to_expiry=10)
        r, _ = self.give(m, qty='2')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((self.qty(soon), self.qty(late)), (0, 9))
        self.assertEqual(MedicineBatch.objects.get(pk=soon.pk).status, 'DEPLETED')
        lines = list(PharmacyBillAdministeredItem.objects.order_by('item_id'))
        self.assertEqual([(l.batch_id, l.quantity) for l in lines], [(soon.pk, 1), (late.pk, 1)])

    def test_all_or_nothing_on_shortage(self):
        m = self.fresh()
        a, b = add_batch(m, quantity=1), add_batch(m, quantity=1)
        r, _ = self.give(m, qty='3')
        self.assertEqual(r.status_code, 409)
        self.assertEqual((self.qty(a), self.qty(b)), (1, 1))
        self.assertFalse(MedicineStockLog.objects.filter(batch__in=[a, b], change_type='OUT').exists())

    def test_expired_and_pending_approval_batches_are_never_used(self):
        m = self.fresh()
        exp = add_batch(m, quantity=10, days_to_expiry=-5)
        pend = add_batch(m, quantity=10, status='PENDING_APPROVAL')
        r, _ = self.give(m)
        self.assertEqual(r.status_code, 409)
        self.assertEqual((self.qty(exp), self.qty(pend)), (10, 10))

    def test_nurse_medicine_list_marks_out_of_stock_without_prices(self):
        self.fresh('Zero')
        r = self.nur.get('/api/nurse/medicines/')
        row = next(x for x in r.data['results'] if x['name'] == 'Zero')
        self.assertTrue(row['out_of_stock'])
        self.assertFalse([k for k in keys(r.data) if k.lower() in ('mrp', 'cost_price', 'unit_mrp', 'price')])


class BillingModeTests(BedsideBase):
    def test_per_unit_tablets_bill_one_unit_per_tablet_and_round_fractions_up(self):
        r, _ = self.give(qty='3')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.qty(self.w.batch), 97)
        self.assertEqual(PharmacyBillAdministeredItem.objects.get().item_total, Decimal('6.00'))
        self.give(qty='0.5')                                                           # half a tablet -> one whole tablet
        self.assertEqual(self.qty(self.w.batch), 96)

    def test_injection_is_one_piece_per_dose(self):
        m = make_medicine(self.w.branch, 'Inj', medicine_type='INJECTION')
        b = add_batch(m, quantity=10)
        self.give(m, qty='2')
        self.assertEqual(self.qty(b), 9)

    def test_whole_container_bills_once_then_nothing_until_a_new_bottle(self):
        syrup = make_medicine(self.w.branch, 'Syrup', medicine_type='SYRUP')
        b = add_batch(syrup, quantity=5)
        self.give(syrup)
        self.assertEqual(self.qty(b), 4)
        c = PatientContainer.objects.get()
        self.assertEqual(c.status, 'OPEN')
        self.give(syrup)                                                               # later dose: nothing deducted or billed
        self.give(syrup)
        self.assertEqual(self.qty(b), 4)
        self.assertEqual(PharmacyBillAdministeredItem.objects.count(), 1)
        self.assertEqual(c.doses.count(), 2)
        # nurse marks it Finished -> the next dose opens and bills ONE more
        r = self.nur.post(f'/api/nurse/containers/{c.pk}/finish/')
        self.assertEqual((r.status_code, r.data['status']), (200, 'FINISHED'))
        self.give(syrup)
        self.assertEqual(self.qty(b), 3)
        self.assertEqual(PharmacyBillAdministeredItem.objects.count(), 2)
        self.assertEqual(PatientContainer.objects.filter(status='OPEN').count(), 1)
        self.assertEqual(self.only_bill().subtotal, Decimal('4.00'))

    def test_stopping_the_order_closes_the_open_container(self):
        syrup = make_medicine(self.w.branch, 'Syrup2', medicine_type='SYRUP')
        add_batch(syrup, quantity=5)
        r = self.med_order(medicine=syrup.pk, frequency='Q8H')
        t = self.first_task(r.data['order_id'])
        self.assertEqual(self.complete(t.pk).status_code, 200)
        self.assertEqual(PatientContainer.objects.get().status, 'OPEN')
        self.assertEqual(self.doc.post(f"/api/clinical/orders/{r.data['order_id']}/stop/", {'reason': 'done'}, format='json').status_code, 200)
        c = PatientContainer.objects.get()
        self.assertEqual((c.status, c.close_reason), ('FINISHED', 'ORDER_STOPPED'))


# ───────────────────────── procedures ─────────────────────────

class ProcedureTests(BedsideBase):
    def test_procedure_done_adds_a_line_with_gst_snapshot_and_no_stock(self):
        self.w.proc.gst_percentage = Decimal('18')
        self.w.proc.save()
        r = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'PROCEDURE', 'procedure': self.w.proc.pk, 'frequency': 'STAT'}, format='json')
        self.assertIn(r.status_code, (200, 201), r.data)
        t = self.first_task(r.data['order_id'])
        self.assertEqual(self.complete(t.pk).status_code, 200)
        bill = self.only_bill()
        line = bill.procedure_items.get()
        self.assertEqual((line.unit_charge, line.gst_percentage, line.source), (Decimal('100.00'), Decimal('18.00'), 'NURSE_ORDERED'))
        self.assertEqual((bill.subtotal, bill.gst_amount, bill.total_amount, bill.bill_type), (Decimal('100.00'), Decimal('18.00'), Decimal('118.00'), 'PROCEDURE'))
        self.w.proc.gst_percentage = Decimal('5'); self.w.proc.save()                   # repricing never alters an existing line
        line.refresh_from_db()
        self.assertEqual(line.gst_percentage, Decimal('18.00'))

    def test_nurse_added_procedure_is_billed_when_done(self):
        r = self.nur.post('/api/nurse/orders/procedure/', {'consultation': self.w.cons.pk, 'procedure': self.w.proc.pk}, format='json')
        self.assertIn(r.status_code, (200, 201), r.data)
        t = Task.objects.get(order_id=r.data['order_id'])
        self.assertEqual(self.complete(t.pk).status_code, 200)
        self.assertEqual(self.only_bill().procedure_items.get().source, 'NURSE_ADDED')


# ───────────────────────── treatment bill separation (D50) ─────────────────────────

class TreatmentBillTests(BedsideBase):
    def test_treatment_bill_is_never_blocked_by_or_mixed_with_other_bills(self):
        # an active counter bill (no prescription) and a prescription-style bill already exist for this patient
        counter = PharmacyBill.objects.create(patient=self.w.patient, branch=self.w.branch, bill_status='DRAFT')
        r, _ = self.give()
        self.assertEqual(r.status_code, 200, r.data)
        bill = self.only_bill()
        self.assertNotEqual(bill.pk, counter.pk)
        self.assertFalse(PharmacyBillAdministeredItem.objects.filter(bill=counter).exists())
        self.assertFalse(bill.medicine_items.exists())
        self.assertTrue(bill.bill_number.startswith('TVM-TRT-'))

    def test_a_treatment_bill_does_not_block_a_normal_counter_bill_nor_show_in_the_old_list(self):
        self.give()
        r = self.ph.post('/api/pharmacist/bills/create/', {'patient_type': 'registered', 'patient_id': self.w.patient.pk}, format='json')
        self.assertIn(r.status_code, (200, 201), r.data)
        listing = self.ph.get('/api/pharmacist/bills/').data
        rows = listing if isinstance(listing, list) else listing.get('results', listing.get('bills', []))
        self.assertFalse([b for b in rows if str(b.get('bill_number', '')).startswith('TVM-TRT')])

    def test_second_dose_goes_on_the_same_open_bill(self):
        self.give(); self.give()
        self.assertEqual(treatment_bills().count(), 1)
        self.assertEqual(self.only_bill().administered_items.count(), 2)

    def test_paid_bill_is_locked_and_new_work_opens_a_topup_bill(self):
        self.give()
        first = self.only_bill()
        self.ph.post(f'/api/pharmacist/bills/{first.pk}/complete/')
        self.ph.post(f'/api/pharmacist/bills/{first.pk}/mark-paid/', {'payment_method': 'CASH'}, format='json')
        before = PharmacyBill.objects.get(pk=first.pk).total_amount
        self.give()
        self.assertEqual(treatment_bills().count(), 2)
        second = treatment_bills().exclude(pk=first.pk).get()
        self.assertEqual((second.topup_of_id, second.bill_status), (first.pk, 'OPEN'))
        self.assertEqual(PharmacyBill.objects.get(pk=first.pk).total_amount, before)    # the paid bill never changed
        self.assertNotEqual(second.bill_number, first.bill_number)
        # pharmacist cannot void on the PAID bill (refund flow is a later stage)
        line = first.administered_items.get()
        r = self.ph.post(f'/api/pharmacist/treatment-lines/administered/{line.pk}/void/', {'reason': 'x', 'action': 'RETURN_TO_STOCK'}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (409, 'locked'))


# ───────────────────────── totals (golden) ─────────────────────────

def reference_totals(bill):
    """The ORIGINAL _recalculate_bill_totals algorithm, copied verbatim, used as the golden reference."""
    from django.db import models
    from django.db.models import Sum
    med = PharmacyBillMedicineItem.objects.filter(bill=bill)
    proc = PharmacyBillProcedureItem.objects.filter(bill=bill)
    gen = PharmacyBillGeneralItem.objects.filter(bill=bill)

    def g(qs):
        return qs.aggregate(g=Sum(models.ExpressionWrapper(models.F('item_total') * models.F('gst_percentage') / 100, output_field=models.DecimalField())))['g'] or 0
    subtotal = (med.aggregate(s=Sum('item_total'))['s'] or 0) + (gen.aggregate(s=Sum('item_total'))['s'] or 0) + (proc.aggregate(s=Sum('item_total'))['s'] or 0)
    gst = g(med) + g(gen)
    discount = min(max(bill.discount_amount or 0, 0), subtotal)
    total = max(subtotal + gst + bill.margin_adjustment - discount, 0)
    cats = sum([med.exists(), gen.exists(), proc.exists()])
    kind = 'MIXED' if cats >= 2 else 'PROCEDURE' if proc.exists() else 'GENERAL' if gen.exists() else 'MEDICINE'
    return subtotal, gst, discount, total, kind


@ON
class GoldenTotalsTests(BedsideBase):
    def legacy_bill(self, discount='0', margin='0', proc=True):
        bill = PharmacyBill.objects.create(patient=self.w.patient, branch=self.w.branch, bill_status='OPEN')
        b = add_batch(self.w.med, 50)
        MedicineBatch.objects.filter(pk=b.pk).update(gst_percentage=Decimal('12'), mrp=Decimal('7.35'))
        b.refresh_from_db()
        PharmacyBillMedicineItem(bill=bill, batch=b, quantity=7).save()
        if proc:
            PharmacyBillProcedureItem(bill=bill, procedure=self.w.proc, quantity=2, unit_charge=Decimal('99.99')).save()
        PharmacyBill.objects.filter(pk=bill.pk).update(discount_amount=Decimal(discount), margin_adjustment=Decimal(margin))
        return PharmacyBill.objects.get(pk=bill.pk)

    def test_old_bills_compute_exactly_as_before(self):
        for kw in ({}, {'discount': '10.50'}, {'margin': '3.25'}, {'proc': False}, {'discount': '5', 'margin': '1'}):
            bill = self.legacy_bill(**kw)
            _recalculate_bill_totals(bill)
            bill.refresh_from_db()
            sub, gst, disc, total, kind = reference_totals(bill)
            self.assertEqual((bill.subtotal, bill.gst_amount, bill.discount_amount, bill.total_amount, bill.bill_type),
                             (round(Decimal(sub), 2), round(Decimal(gst), 2), Decimal(disc), round(Decimal(total), 2), kind), kw)

    def test_procedure_gst_snapshot_zero_changes_nothing_and_positive_is_added(self):
        bill = self.legacy_bill()
        _recalculate_bill_totals(bill); bill.refresh_from_db()
        base_gst, base_total = bill.gst_amount, bill.total_amount
        PharmacyBillProcedureItem.objects.filter(bill=bill).update(gst_percentage=Decimal('18'))
        _recalculate_bill_totals(bill); bill.refresh_from_db()
        self.assertEqual(bill.gst_amount, Decimal('42.17'))                  # GST is summed over all lines and rounded once: 6.174 + 35.9964 = 42.17
        self.assertEqual(bill.total_amount, base_total + (Decimal('42.17') - base_gst))

    @skipUnless(connection.vendor == "mysql", "SQLite truncates the fractional GST sum that _recalculate_bill_totals computes in a database expression — run on MySQL")
    def test_new_line_types_count_in_subtotal_gst_and_bill_type(self):
        bill = PharmacyBill.objects.create(patient=self.w.patient, branch=self.w.branch, bill_status='OPEN', bill_kind='TREATMENT', consultation=self.w.cons)
        item = make_item(self.w.branch); sb = make_batch(item, mrp='15.00', gst='12')
        log = SupplyUsageLog.objects.create(supply_item=item, batch=sb, quantity_used=2, source='NURSE')
        PharmacyBillSupplyItem(bill=bill, supply_item=item, batch=sb, usage_log=log, quantity=2, unit_mrp=sb.mrp, gst_percentage=sb.gst_percentage, used_at=timezone.now()).save()
        _recalculate_bill_totals(bill); bill.refresh_from_db()
        self.assertEqual((bill.bill_type, bill.subtotal, bill.gst_amount, bill.total_amount), ('SUPPLY', Decimal('30.00'), Decimal('3.60'), Decimal('33.60')))
        bill = self.only_bill() if False else PharmacyBill.objects.get(pk=bill.pk)


# ───────────────────────── voids, undo, audit ─────────────────────────

class VoidTests(BedsideBase):
    def void(self, line, action='RETURN_TO_STOCK', reason='given in error', kind='administered', client_=None):
        return (client_ or self.ph).post(f'/api/pharmacist/treatment-lines/{kind}/{line.pk}/void/', {'reason': reason, 'action': action}, format='json')

    def test_void_return_restores_exact_quantity_to_the_exact_batch_and_audits_both_people(self):
        self.give(qty='3')
        line = PharmacyBillAdministeredItem.objects.get()
        self.assertEqual(self.qty(self.w.batch), 97)
        r = self.void(line)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.qty(self.w.batch), 100)
        line.refresh_from_db(); bill = self.only_bill()
        self.assertTrue(line.voided)
        self.assertEqual((bill.subtotal, bill.total_amount), (Decimal('0.00'), Decimal('0.00')))
        self.assertTrue(PharmacyBillAdministeredItem.objects.filter(pk=line.pk).exists())            # kept, not deleted (R9)
        entry = AuditLog.objects.filter(description__contains='voided').latest('log_id')
        self.assertIn(self.w.nurse.username, entry.description)                                     # original actor
        self.assertIn(self.w.pharm.username, entry.description)                                     # corrector

    def test_void_write_off_does_not_restore_stock(self):
        self.give()
        line = PharmacyBillAdministeredItem.objects.get()
        self.assertEqual(self.void(line, 'WRITE_OFF').status_code, 200)
        self.assertEqual(self.qty(self.w.batch), 99)
        self.assertEqual(MedicineStockLog.objects.filter(batch=self.w.batch, change_type='RETURN').count(), 0)

    def test_reason_and_action_are_mandatory_and_nurses_cannot_use_the_pharmacist_endpoint(self):
        self.give()
        line = PharmacyBillAdministeredItem.objects.get()
        self.assertEqual(self.void(line, reason='').status_code, 400)
        self.assertEqual(self.void(line, action='').data['code'], 'action_required')
        self.assertEqual(self.void(line, client_=self.nur).status_code, 403)
        self.assertEqual(self.qty(self.w.batch), 99)

    def test_returning_stock_to_a_depleted_batch_reactivates_it_and_resolves_the_shortage_flag(self):
        m = make_medicine(self.w.branch, 'Last')
        b = add_batch(m, quantity=1)
        self.give(m)
        self.assertEqual(MedicineBatch.objects.get(pk=b.pk).status, 'DEPLETED')
        self.give(m)                                                                    # now out of stock -> flag raised
        self.assertTrue(StockShortageFlag.objects.filter(medicine=m, status='OPEN').exists())
        self.void(PharmacyBillAdministeredItem.objects.get())
        b.refresh_from_db()
        self.assertEqual((b.quantity, b.status), (1, 'ACTIVE'))
        self.assertFalse(StockShortageFlag.objects.filter(medicine=m, status='OPEN').exists())

    def test_nurse_can_undo_her_own_entry_until_the_bill_is_completed(self):
        r, t = self.give()
        c = TaskCompletion.objects.get(task=t)
        r = self.nur.post(f'/api/nurse/completions/{c.pk}/undo/', {'reason': 'wrong patient'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.qty(self.w.batch), 100)
        self.assertTrue(PharmacyBillAdministeredItem.objects.get().voided)
        self.assertEqual(self.only_bill().total_amount, Decimal('0.00'))

    def test_nurse_undo_is_blocked_once_the_bill_is_completed(self):
        r, t = self.give()
        self.ph.post(f'/api/pharmacist/bills/{self.only_bill().pk}/complete/')
        c = TaskCompletion.objects.get(task=t)
        r = self.nur.post(f'/api/nurse/completions/{c.pk}/undo/', {'reason': 'late'}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (409, 'locked'))
        self.assertEqual(self.qty(self.w.batch), 99)
        # ...but the pharmacist may still void it before payment
        line = PharmacyBillAdministeredItem.objects.get()
        self.assertEqual(self.void(line).status_code, 200)

    def test_cannot_void_a_container_opening_dose_while_later_doses_exist(self):
        syrup = make_medicine(self.w.branch, 'SyrupV', medicine_type='SYRUP'); add_batch(syrup, quantity=3)
        self.give(syrup); self.give(syrup)
        line = PharmacyBillAdministeredItem.objects.get()
        r = self.void(line)
        self.assertEqual((r.status_code, r.data['code']), (409, 'container_in_use'))


class ControlledDrugTests(BedsideBase):
    def setUp(self):
        super().setUp()
        self.cd = make_medicine(self.w.branch, 'Morphine')
        self.cd.is_controlled = True
        self.cd.save()
        self.cdb = add_batch(self.cd, quantity=10)
        self.cosign = {'username': self.w.nurse2.username, 'password': 'Pass#12345'}

    def test_register_gets_the_batch_and_a_nurse_undo_writes_the_dose_off(self):
        r, t = self.give(self.cd, cosign=self.cosign)
        self.assertEqual(r.status_code, 200, r.data)
        from clinical.models import ControlledDrugRegister
        entry = ControlledDrugRegister.objects.get()
        self.assertEqual(entry.batch_id, self.cdb.pk)                                   # Stage 2B left this empty "until Stage 4"
        self.assertEqual(self.qty(self.cdb), 9)
        c = TaskCompletion.objects.get(task=t)
        r = self.nur.post(f'/api/nurse/completions/{c.pk}/undo/', {'reason': 'wrong patient'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.qty(self.cdb), 9)                                         # never silently back on the shelf
        self.assertEqual(PharmacyBillAdministeredItem.objects.get().void_action, 'WRITE_OFF')
        self.assertTrue(ControlledDrugRegister.objects.get().voided)

    def test_blocked_dose_deducts_and_bills_nothing(self):
        r, _ = self.give(self.cd)                                                       # no co-sign -> Stage 2B blocks it
        self.assertEqual((r.status_code, r.data['code']), (409, 'cosign_required'))
        self.assertEqual(self.qty(self.cdb), 10)
        self.assertFalse(PharmacyBill.objects.exists())


# ───────────────────────── supplies ("Use item") ─────────────────────────

@ON
class SupplyUseTests(BedsideBase):
    def setUp(self):
        super().setUp()
        self.item = make_item(self.w.branch, 'Cannula')
        self.sb = make_batch(self.item, qty=10, mrp='20.00', gst='12')

    def use(self, **over):
        body = {'consultation': self.w.cons.pk, 'item_id': self.item.pk, 'quantity': 2, 'client_key': 'u1'}
        body.update(over)
        return self.nur.post('/api/nurse/supplies/use/', body, format='json')

    @skipUnless(connection.vendor == "mysql", "SQLite truncates the fractional GST sum that _recalculate_bill_totals computes in a database expression — run on MySQL")
    def test_use_deducts_logs_for_the_patient_and_bills_a_surgical_line(self):
        r = self.use()
        self.assertEqual((r.status_code, r.data['billable'], r.data['quantity']), (201, True, 2), r.data)
        self.assertEqual(SupplyBatch.objects.get(pk=self.sb.pk).quantity, 8)
        log = SupplyUsageLog.objects.get()
        self.assertEqual((log.patient_id, log.consultation_id, log.source, log.mrp_snapshot), (self.w.patient.pk, self.w.cons.pk, 'NURSE', Decimal('20.00')))
        bill = self.only_bill()
        self.assertEqual((bill.supply_items.get().item_total, bill.gst_amount, bill.total_amount, bill.bill_type),
                         (Decimal('40.00'), Decimal('4.80'), Decimal('44.80'), 'SUPPLY'))

    def test_response_never_carries_prices(self):
        r = self.use()
        self.assertFalse([k for k in keys(r.data) if k != 'billable' and any(w in k.lower() for w in MONEY_WORDS)], list(keys(r.data)))   # 'billable' is a yes/no flag, not a price

    def test_same_key_returns_the_first_result_and_deducts_once(self):
        a, b = self.use(), self.use()
        self.assertEqual((a.status_code, b.status_code), (201, 200))
        self.assertEqual(a.data['usage_ids'], b.data['usage_ids'])
        self.assertEqual(SupplyBatch.objects.get(pk=self.sb.pk).quantity, 8)
        self.assertEqual(PharmacyBillSupplyItem.objects.count(), 1)
        self.assertEqual(IdempotencyKey.objects.count(), 1)

    def test_non_billable_item_is_logged_but_makes_no_line(self):
        gloves = make_item(self.w.branch, 'Gloves', billable=False); gb = make_batch(gloves, qty=10)
        r = self.use(item_id=gloves.pk, client_key='g1')
        self.assertEqual((r.status_code, r.data['billable']), (201, False))
        self.assertEqual(SupplyBatch.objects.get(pk=gb.pk).quantity, 8)
        self.assertEqual(SupplyUsageLog.objects.get(supply_item=gloves).patient_id, self.w.patient.pk)
        self.assertFalse(PharmacyBillSupplyItem.objects.exists())
        self.assertFalse(treatment_bills().exists())

    def test_price_pending_stock_is_rejected_and_nothing_is_deducted(self):
        old = make_item(self.w.branch, 'OldStock'); ob = make_batch(old, qty=10, pending=True)
        r = self.use(item_id=old.pk, client_key='p1')
        self.assertEqual((r.status_code, r.data['code']), (409, 'out_of_stock'))
        self.assertEqual(SupplyBatch.objects.get(pk=ob.pk).quantity, 10)
        self.assertFalse(SupplyUsageLog.objects.exists())

    def test_shortage_blocks_whole_use_and_raises_one_flag(self):
        r = self.use(quantity=11, client_key='s1')
        self.assertEqual((r.status_code, r.data['code']), (409, 'out_of_stock'))
        self.assertEqual(SupplyBatch.objects.get(pk=self.sb.pk).quantity, 10)
        self.use(quantity=11, client_key='s2')
        f = StockShortageFlag.objects.get(supply_item=self.item)
        self.assertEqual((f.status, f.times_requested), ('OPEN', 2))

    def test_fefo_across_supply_batches_creates_one_line_per_batch(self):
        soon = make_batch(self.item, qty=1, mrp='18.00', gst='12', days=5)
        r = self.use(quantity=3, client_key='f1')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(SupplyBatch.objects.get(pk=soon.pk).quantity, 0)
        lines = {l.batch_id: (l.quantity, l.unit_mrp) for l in PharmacyBillSupplyItem.objects.all()}
        self.assertEqual(lines, {soon.pk: (1, Decimal('18.00')), self.sb.pk: (2, Decimal('20.00'))})

    def test_void_supply_line_returns_stock_to_the_exact_batch(self):
        self.use()
        line = PharmacyBillSupplyItem.objects.get()
        r = self.ph.post(f'/api/pharmacist/treatment-lines/supply/{line.pk}/void/', {'reason': 'opened by mistake', 'action': 'RETURN_TO_STOCK'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(SupplyBatch.objects.get(pk=self.sb.pk).quantity, 10)
        self.assertTrue(SupplyUsageLog.objects.get().voided)
        self.assertEqual(self.only_bill().total_amount, Decimal('0.00'))

    def test_validation_backdating_and_scoping(self):
        self.assertEqual(self.use(quantity=0, client_key='v1').status_code, 400)
        old = (timezone.now() - timedelta(hours=30)).isoformat()
        self.assertEqual(self.use(used_at=old, client_key='v2').data['code'], 'backdate_approval_required')
        other = make_item(make_branch_other(), 'Elsewhere'); make_batch(other, qty=5, mrp='15')
        self.assertEqual(self.use(item_id=other.pk, client_key='v3').status_code, 404)
        self.assertEqual(self.ph.post('/api/nurse/supplies/use/', {}, format='json').status_code, 403)
        self.assertEqual(SupplyBatch.objects.get(pk=self.sb.pk).quantity, 10)


def make_branch_other():
    from clinical.test_support import make_branch
    return make_branch('KOL')


# ───────────────────────── reconciliation ─────────────────────────

class ReconciliationTests(BedsideBase):
    def test_consistent_data_reports_nothing(self):
        self.give(); self.give(qty='2')
        item = make_item(self.w.branch); make_batch(item, mrp='19')
        self.nur.post('/api/nurse/supplies/use/', {'consultation': self.w.cons.pk, 'item_id': item.pk, 'quantity': 1, 'client_key': 'r1'}, format='json')
        r = self.ph.get('/api/pharmacist/stock-reconciliation/')
        self.assertEqual((r.status_code, r.data['ok'], r.data['problems']), (200, True, []))

    def test_deliberate_corruption_is_reported(self):
        self.give()
        line = PharmacyBillAdministeredItem.objects.get()
        # 1) a line whose deduction record is gone; 2) a deduction nobody billed; 3) a completion with no line
        PharmacyBillAdministeredItem.objects.filter(pk=line.pk).update(stock_log=None)
        MedicineStockLog.objects.create(batch=self.w.batch, change_type='OUT', quantity_changed=-4, remarks='Bedside — ghost')
        r, t = self.give()
        PharmacyBillAdministeredItem.objects.filter(task_completion__task=t).delete()
        codes = {p['code'] for p in self.ph.get('/api/pharmacist/stock-reconciliation/').data['problems']}
        self.assertTrue({'line_without_deduction', 'deduction_without_line', 'completion_without_line'} <= codes, codes)

    def test_orphan_supply_usage_is_reported_and_the_command_fails_loudly(self):
        item = make_item(self.w.branch); sb = make_batch(item, mrp='19')
        SupplyUsageLog.objects.create(supply_item=item, batch=sb, quantity_used=1, source='NURSE', billable=True)
        codes = {p['code'] for p in self.ph.get('/api/pharmacist/stock-reconciliation/').data['problems']}
        self.assertIn('usage_without_line', codes)
        with self.assertRaises(SystemExit):
            call_command('reconcile_bedside_stock', stdout=io.StringIO())

    def test_only_pharmacist_manager_admin_may_read_it(self):
        self.assertEqual(self.nur.get('/api/pharmacist/stock-reconciliation/').status_code, 403)
        self.assertEqual(self.doc.get('/api/pharmacist/stock-reconciliation/').status_code, 403)


# ───────────────────────── concurrency (real threads, real row locks) ─────────────────────────

@ON
class ConcurrencyTests(TransactionTestCase):
    """TransactionTestCase: each thread commits for real, so MySQL row locks are exercised."""

    def setUp(self):
        self.w = World()
        self.doc = client(self.w.doc_user)
        self.med = make_medicine(self.w.branch, 'Scarce')

    def make_tasks(self, n):
        ids = []
        for _ in range(n):
            r = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'MEDICINE', 'medicine': self.med.pk,
                                                         'dose_quantity': '1', 'frequency': 'STAT'}, format='json')
            ids.append(Task.objects.get(order_id=r.data['order_id']).pk)
        return ids

    def hammer(self, task_ids, nurses):
        results, barrier = [], threading.Barrier(len(task_ids))

        def worker(i, tid):
            try:
                barrier.wait(timeout=20)
                services.complete_task(nurses[i % len(nurses)], tid, 'DONE', checks=ALL_CHECKS, timing_reason='parallel test')
                results.append('ok')
            except ClinicalError as exc:
                results.append(exc.code)
            except Exception as exc:                                                    # pragma: no cover
                results.append(f"ERR {type(exc).__name__}: {exc}")
            finally:
                connection.close()

        threads = [threading.Thread(target=worker, args=(i, t)) for i, t in enumerate(task_ids)]
        [t.start() for t in threads]; [t.join(60) for t in threads]
        return results

    @skipUnless(connection.vendor == "mysql", "needs real row locks — run on the staging MySQL")
    def test_two_requests_for_the_last_unit_exactly_one_wins(self):
        b = add_batch(self.med, quantity=1)
        res = self.hammer(self.make_tasks(2), [self.w.nurse, self.w.nurse2])
        self.assertEqual(sorted(res), ['ok', 'out_of_stock'], res)
        self.assertEqual(MedicineBatch.objects.get(pk=b.pk).quantity, 0)
        self.assertEqual(PharmacyBillAdministeredItem.objects.count(), 1)
        self.assertEqual(StockShortageFlag.objects.filter(medicine=self.med, status='OPEN').count(), 1)

    @skipUnless(connection.vendor == "mysql", "needs real row locks — run on the staging MySQL")
    def test_ten_parallel_requests_never_oversell_and_stock_never_goes_negative(self):
        b1, b2 = add_batch(self.med, quantity=2, days_to_expiry=30), add_batch(self.med, quantity=1, days_to_expiry=90)
        res = self.hammer(self.make_tasks(10), [self.w.nurse, self.w.nurse2])
        self.assertEqual(res.count('ok'), 3, res)
        self.assertEqual(res.count('out_of_stock'), 7, res)
        self.assertEqual(sum(MedicineBatch.objects.filter(pk__in=[b1.pk, b2.pk]).values_list('quantity', flat=True)), 0)
        self.assertEqual(PharmacyBillAdministeredItem.objects.count(), 3)
        self.assertEqual(treatment_bills().count(), 1)                                  # concurrent first doses made ONE bill
        self.assertEqual(MedicineStockLog.objects.filter(change_type='OUT').count(), 3)
        self.assertEqual(call_command('reconcile_bedside_stock', stdout=io.StringIO()), None)

    def test_parallel_retries_with_the_same_key_deduct_once(self):
        b = add_batch(self.med, quantity=5)
        tid = self.make_tasks(1)[0]
        results, barrier = [], threading.Barrier(6)

        def worker():
            try:
                barrier.wait(timeout=20)
                c, created = services.complete_task(self.w.nurse, tid, 'DONE', client_key='same', checks=ALL_CHECKS, timing_reason='parallel test')
                results.append(created)
            except ClinicalError as exc:
                results.append(exc.code)
            finally:
                connection.close()
        ts = [threading.Thread(target=worker) for _ in range(6)]
        [t.start() for t in ts]; [t.join(60) for t in ts]
        self.assertEqual(MedicineBatch.objects.get(pk=b.pk).quantity, 4, results)
        self.assertEqual(PharmacyBillAdministeredItem.objects.count(), 1)
        self.assertEqual(results.count(True), 1, results)

    @skipUnless(connection.vendor == "mysql", "needs real row locks — run on the staging MySQL")
    def test_parallel_supply_use_never_oversells(self):
        item = make_item(self.w.branch, 'Scarce supply'); sb = make_batch(item, qty=3, mrp='10')
        out, barrier = [], threading.Barrier(8)
        from pharmacist import bedside, deduction

        def worker(i):
            try:
                barrier.wait(timeout=20)
                deduction.run_with_deadlock_retry(lambda: bedside.use_supply(self.w.nurse, self.w.cons.pk, item.pk, 1, client_key=f"k{i}"))     # same wrapper the endpoint uses
                out.append('ok')
            except ClinicalError as exc:
                out.append(exc.code)
            except Exception as exc:                                                    # pragma: no cover
                out.append(f"ERR {exc}")
            finally:
                connection.close()
        ts = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        [t.start() for t in ts]; [t.join(60) for t in ts]
        self.assertEqual((out.count('ok'), out.count('out_of_stock')), (3, 5), out)
        self.assertEqual(SupplyBatch.objects.get(pk=sb.pk).quantity, 0)
        self.assertEqual(PharmacyBillSupplyItem.objects.count(), 3)
