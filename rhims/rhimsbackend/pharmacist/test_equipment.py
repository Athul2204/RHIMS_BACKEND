"""
Tests — equipment used while a nurse gives an injection / does a procedure (replaces procedure kits), and picking the batch.
Run:  python manage.py test pharmacist.test_equipment
"""
from clinical.models import StockShortageFlag, TaskCompletion
from clinical.test_support import add_batch, make_medicine
from clinical.tests import keys
from pharmacist.models import (
    Medicine, MedicineBatch, PharmacyBillAdministeredItem, PharmacyBillProcedureItem, PharmacyBillSupplyItem, SupplyBatch, SupplyUsageLog,
)
from pharmacist.test_bedside import BedsideBase
from pharmacist.test_supplies_pricing import make_batch, make_item

MONEY = ('mrp', 'price', 'cost', 'charge', 'gst', 'amount', 'total', 'unit_mrp')


class EquipBase(BedsideBase):
    def setUp(self):
        super().setUp()
        b = self.w.branch
        self.syringe, self.gloves = make_item(b, 'Syringe 5ml'), make_item(b, 'Gloves', billable=False)
        self.sb = make_batch(self.syringe, qty=20, cost='3.00', mrp='6.00', gst='12')
        self.gb = make_batch(self.gloves, qty=20)

    def eq(self, syringe=1, gloves=0):
        rows = [(self.syringe, syringe), (self.gloves, gloves)]
        return [{'item_id': i.pk, 'quantity': q} for i, q in rows if q]

    def sq(self, batch):
        return SupplyBatch.objects.get(pk=batch.pk).quantity


class InjectionEquipmentTests(EquipBase):
    def test_injection_takes_medicine_syringe_and_gloves_and_bills_only_what_is_billable(self):
        r, t = self.give(equipment=self.eq(syringe=1, gloves=2))
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.qty(self.w.batch), 99)                       # the injection medicine
        self.assertEqual((self.sq(self.sb), self.sq(self.gb)), (19, 18))   # syringe, gloves both deducted
        bill = self.only_bill()
        self.assertEqual(bill.administered_items.count(), 1)               # the medicine line
        self.assertEqual([l.supply_item.name for l in bill.supply_items.all()], ['Syringe 5ml'])   # billable only
        self.assertEqual(SupplyUsageLog.objects.count(), 2)                # both movements are logged

    def test_procedure_with_equipment_posts_the_procedure_line_and_supplies(self):
        o = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'PROCEDURE', 'procedure': self.w.proc.pk, 'frequency': 'STAT'}, format='json')
        self.assertIn(o.status_code, (200, 201), o.data)
        t = self.first_task(o.data['order_id'])
        r = self.complete(t.pk, equipment=self.eq(syringe=2, gloves=1))
        self.assertEqual(r.status_code, 200, r.data)
        bill = self.only_bill()
        self.assertEqual(PharmacyBillProcedureItem.objects.filter(bill=bill).count(), 1)
        self.assertEqual(sum(l.quantity for l in bill.supply_items.all()), 2)
        self.assertEqual((self.sq(self.sb), self.sq(self.gb)), (18, 19))

    def test_no_equipment_still_works(self):
        r, _ = self.give()
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((self.sq(self.sb), self.sq(self.gb)), (20, 20))

    def test_undo_returns_the_medicine_and_every_item(self):
        r, t = self.give(equipment=self.eq(syringe=1, gloves=2))
        c = TaskCompletion.objects.get(task=t)
        u = self.nur.post(f'/api/nurse/completions/{c.pk}/undo/', {'reason': 'wrong patient'}, format='json')
        self.assertEqual(u.status_code, 200, u.data)
        self.assertEqual(self.qty(self.w.batch), 100)
        self.assertEqual((self.sq(self.sb), self.sq(self.gb)), (20, 20))

    def test_a_short_item_blocks_everything_and_tells_the_pharmacy(self):
        SupplyBatch.objects.filter(pk=self.sb.pk).update(quantity=1)
        r, t = self.give(equipment=self.eq(syringe=3, gloves=1))
        self.assertEqual(r.status_code, 409, r.data)
        self.assertEqual(r.data.get('code'), 'equipment_short')
        self.assertEqual(self.qty(self.w.batch), 100)                      # the medicine was NOT given
        self.assertEqual((self.sq(self.sb), self.sq(self.gb)), (1, 20))    # nothing deducted
        self.assertFalse(PharmacyBillAdministeredItem.objects.exists())
        self.assertTrue(StockShortageFlag.objects.exists())

    def test_bad_equipment_input_is_refused_before_anything_is_saved(self):
        for bad in ([{'item_id': self.syringe.pk, 'quantity': 0}],
                    [{'item_id': self.syringe.pk, 'quantity': 1.5}],
                    [{'item_id': self.syringe.pk, 'quantity': 1}, {'item_id': self.syringe.pk, 'quantity': 2}],
                    [{'item_id': 999999, 'quantity': 1}], 'syringe'):
            r, _ = self.give(equipment=bad)
            self.assertEqual(r.status_code, 400, (bad, r.data))
        self.assertEqual(self.qty(self.w.batch), 100)

    def test_an_item_of_another_branch_is_refused(self):
        from clinical.test_support import make_branch
        other = make_item(make_branch('Other'), 'Foreign')
        make_batch(other, qty=5, cost='1.00', mrp='2.00')
        r, _ = self.give(equipment=[{'item_id': other.pk, 'quantity': 1}])
        self.assertEqual(r.status_code, 400, r.data)


class BatchChoiceTests(EquipBase):
    def test_nurse_picks_a_later_expiry_batch_and_only_that_batch_is_used(self):
        first = self.w.batch                                              # oldest expiry (FIFO would use this)
        later = add_batch(self.w.med, 50, days_to_expiry=900)
        r, _ = self.give(batch_id=later.pk)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((self.qty(first), self.qty(later)), (100, 49))

    def test_without_a_choice_the_oldest_expiry_is_used(self):
        later = add_batch(self.w.med, 50, days_to_expiry=900)
        r, _ = self.give()
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((self.qty(self.w.batch), self.qty(later)), (99, 50))

    def test_a_batch_of_another_medicine_or_an_expired_one_is_refused(self):
        other = add_batch(make_medicine(self.w.branch, 'Other'), 10)
        expired = add_batch(self.w.med, 10, days_to_expiry=-5)
        for bad in (other.pk, expired.pk):
            r, _ = self.give(batch_id=bad)
            self.assertEqual(r.status_code, 409, (bad, r.data))
        self.assertEqual(self.qty(self.w.batch), 100)

    def test_a_chosen_batch_that_is_too_small_is_a_shortage_even_if_other_batches_have_stock(self):
        small = add_batch(self.w.med, 1, days_to_expiry=900)
        r, _ = self.give(qty='2', batch_id=small.pk)
        self.assertEqual(r.status_code, 409, r.data)
        self.assertEqual((self.qty(self.w.batch), self.qty(small)), (100, 1))

    def test_batch_list_is_usable_stock_oldest_first_and_has_no_prices(self):
        later = add_batch(self.w.med, 50, days_to_expiry=900)
        add_batch(self.w.med, 10, days_to_expiry=-5)                       # expired: hidden
        add_batch(self.w.med, 0)                                           # empty: hidden
        r = self.nur.get(f'/api/nurse/medicines/{self.w.med.pk}/batches/')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual([b['batch_id'] for b in r.data['batches']], [self.w.batch.pk, later.pk])
        self.assertEqual(r.data['batches'][0]['available_quantity'], 100)
        self.assertFalse([k for k in keys(r.data) if any(w in k.lower() for w in MONEY)])


class KitsAreGoneTests(EquipBase):
    def test_kit_endpoints_no_longer_exist(self):
        self.assertEqual(self.ph.get('/api/pharmacist/procedure-kits/').status_code, 404)
        self.assertEqual(self.nur.get(f'/api/nurse/procedures/{self.w.proc.pk}/kit/').status_code, 404)


# ───────────── a procedure that gives a medicine (e.g. "Pantop injection" = one Pantop vial) ─────────────

from decimal import Decimal

from administration.models import Procedure
from administration.serializers import ProcedureSerializer
from clinical.test_support import make_branch


class ProcedureDrugTests(EquipBase):
    def setUp(self):
        super().setUp()
        self.inj = Medicine.objects.create(branch=self.w.branch, name='Pantop 40mg inj', medicine_type='INJECTION', strength='40mg')
        self.vial1 = add_batch(self.inj, 10, days_to_expiry=100)          # oldest expiry
        self.vial2 = add_batch(self.inj, 10, days_to_expiry=400)
        Procedure.objects.filter(pk=self.w.proc.pk).update(medicine=self.inj, medicine_quantity=2)
        self.w.proc.refresh_from_db()

    def do_procedure(self, **body):
        o = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'PROCEDURE', 'procedure': self.w.proc.pk, 'frequency': 'STAT'}, format='json')
        self.assertIn(o.status_code, (200, 201), o.data)
        t = self.first_task(o.data['order_id'])
        return self.complete(t.pk, **body), t

    def test_drug_comes_off_the_chosen_batch_and_lands_on_the_bill_with_the_procedure_and_equipment(self):
        r, t = self.do_procedure(batch_id=self.vial2.pk, equipment=self.eq(syringe=2, gloves=1))
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((self.qty(self.vial1), self.qty(self.vial2)), (10, 8))          # 2 vials, only from the chosen batch
        self.assertEqual((self.sq(self.sb), self.sq(self.gb)), (18, 19))                 # syringes + gloves
        bill = self.only_bill()
        self.assertEqual(bill.procedure_items.count(), 1)
        drug = bill.administered_items.get()
        self.assertEqual((drug.medicine_id, drug.batch_id, drug.quantity), (self.inj.pk, self.vial2.pk, 2))
        self.assertEqual([(l.supply_item.name, l.quantity) for l in bill.supply_items.all()], [('Syringe 5ml', 2)])

    def test_bill_totals_add_up_procedure_drug_and_equipment(self):
        r, _ = self.do_procedure(equipment=self.eq(syringe=2, gloves=1))
        self.assertEqual(r.status_code, 200, r.data)
        bill = self.only_bill(); bill.refresh_from_db()
        # procedure Rs100 + 2 vials x Rs2 (oldest batch, mrp 2) + 2 syringes x Rs6; non-billable gloves add nothing
        self.assertEqual(bill.subtotal, Decimal('100.00') + Decimal('4.00') + Decimal('12.00'))
        self.assertEqual(bill.total_amount, bill.subtotal + bill.gst_amount - (bill.discount_amount or 0) + (bill.margin_adjustment or 0))
        self.assertEqual(self.qty(self.vial1), 8)                                        # no choice = oldest expiry first

    def test_short_drug_blocks_the_whole_procedure_and_tells_the_pharmacy(self):
        MedicineBatch.objects.filter(pk=self.vial1.pk).update(quantity=1)                  # 1 vial in total, the procedure needs 2
        MedicineBatch.objects.filter(pk=self.vial2.pk).update(quantity=0)
        r, t = self.do_procedure(equipment=self.eq(syringe=1))
        self.assertEqual(r.status_code, 409, r.data)
        self.assertFalse(PharmacyBillProcedureItem.objects.exists())                     # no procedure line either
        self.assertEqual(self.sq(self.sb), 20)                                           # equipment untouched
        self.assertTrue(StockShortageFlag.objects.exists())

    def test_undo_returns_the_drug_the_equipment_and_removes_every_line(self):
        r, t = self.do_procedure(equipment=self.eq(syringe=1, gloves=1))
        c = TaskCompletion.objects.get(task=t)
        u = self.nur.post(f'/api/nurse/completions/{c.pk}/undo/', {'reason': 'wrong patient'}, format='json')
        self.assertEqual(u.status_code, 200, u.data)
        self.assertEqual((self.qty(self.vial1), self.qty(self.vial2)), (10, 10))
        self.assertEqual((self.sq(self.sb), self.sq(self.gb)), (20, 20))
        bill = self.only_bill(); bill.refresh_from_db()
        self.assertEqual(bill.subtotal, Decimal('0.00'))

    def test_a_batch_of_another_medicine_is_refused_for_the_procedure_drug(self):
        r, _ = self.do_procedure(batch_id=self.w.batch.pk)                                # a Paracetamol batch
        self.assertEqual(r.status_code, 409, r.data)
        self.assertEqual((self.qty(self.vial1), self.qty(self.vial2)), (10, 10))

    def test_a_procedure_with_no_drug_still_only_posts_the_procedure_and_equipment(self):
        Procedure.objects.filter(pk=self.w.proc.pk).update(medicine=None)
        r, _ = self.do_procedure(equipment=self.eq(syringe=1))
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.only_bill().administered_items.count(), 0)
        self.assertEqual((self.qty(self.vial1), self.qty(self.vial2)), (10, 10))

    def test_the_task_tells_the_nurse_screen_which_drug_the_procedure_gives(self):
        o = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'PROCEDURE', 'procedure': self.w.proc.pk, 'frequency': 'STAT'}, format='json')
        from clinical.presenters import task_dict
        d = task_dict(self.first_task(o.data['order_id']), __import__('django.utils.timezone', fromlist=['now']).now())
        self.assertEqual((d['procedure_medicine_id'], d['procedure_medicine_name'], d['procedure_medicine_quantity']), (self.inj.pk, 'Pantop 40mg inj', 2))
        self.assertFalse([k for k in keys(d) if any(w in k.lower() for w in MONEY)])

    def test_setup_only_accepts_an_active_medicine_of_the_procedures_own_branch(self):
        other_branch = make_branch('Other')
        foreign = Medicine.objects.create(branch=other_branch, name='Foreign inj', medicine_type='INJECTION')
        s = ProcedureSerializer(self.w.proc, data={'medicine': foreign.pk}, partial=True)
        self.assertFalse(s.is_valid()); self.assertIn('medicine', s.errors)
        Medicine.objects.filter(pk=self.inj.pk).update(is_active=False)
        s = ProcedureSerializer(self.w.proc, data={'medicine': self.inj.pk}, partial=True)
        self.assertFalse(s.is_valid())
        Medicine.objects.filter(pk=self.inj.pk).update(is_active=True)
        s = ProcedureSerializer(self.w.proc, data={'medicine': self.inj.pk, 'medicine_quantity': 3}, partial=True)
        self.assertTrue(s.is_valid(), s.errors)
        self.assertEqual(s.validated_data['medicine_quantity'], 3)


# ───────────── the pharmacy stock of a procedure's drug is visible BEFORE the nurse reaches "Done" ─────────────

class ProcedureDrugStockVisibilityTests(ProcedureDrugTests):
    def order_proc(self):
        return self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'PROCEDURE', 'procedure': self.w.proc.pk, 'frequency': 'STAT'}, format='json')

    def stock(self, vial1, vial2=0):
        MedicineBatch.objects.filter(pk=self.vial1.pk).update(quantity=vial1)
        MedicineBatch.objects.filter(pk=self.vial2.pk).update(quantity=vial2)

    def test_ordering_with_the_drug_in_stock_gives_no_warning_and_no_flag(self):
        r = self.order_proc()
        self.assertEqual(r.status_code, 201, r.data)
        self.assertNotIn('out_of_stock', r.data['warnings'])
        self.assertFalse(StockShortageFlag.objects.exists())
        self.assertEqual((r.data['procedure_medicine_name'], r.data['procedure_medicine_out_of_stock']), ('Pantop 40mg inj', False))

    def test_ordering_with_the_drug_out_of_stock_warns_the_doctor_and_tells_the_pharmacy(self):
        self.stock(0, 0)
        r = self.order_proc()
        self.assertEqual(r.status_code, 201, r.data)                          # warned, not blocked
        self.assertIn('out_of_stock', r.data['warnings'])
        flag = StockShortageFlag.objects.get()
        self.assertEqual(flag.medicine_id, self.inj.pk)
        self.assertTrue(r.data['procedure_medicine_out_of_stock'])

    def test_fewer_vials_than_one_run_needs_counts_as_out_of_stock(self):
        self.stock(1, 0)                                                      # the procedure needs 2
        r = self.order_proc()
        self.assertIn('out_of_stock', r.data['warnings'])
        self.assertEqual(r.data['procedure_medicine_available'], 1)

    def test_task_and_order_lists_show_the_drug_stock(self):
        self.stock(1, 0)                                                      # the procedure needs 2
        self.order_proc()
        from clinical.availability import drug_ids, medicine_availability
        from clinical.models import Task
        from clinical.presenters import task_dict
        from django.utils import timezone
        t = Task.objects.select_related('order__procedure__medicine').get()
        d = task_dict(t, availability=medicine_availability(drug_ids([t.order])), now=timezone.now())
        self.assertEqual((d['procedure_medicine_available'], d['procedure_medicine_out_of_stock']), (1, True))
        lst = self.doc.get(f'/api/clinical/orders/?consultation={self.w.cons.pk}')
        self.assertEqual(lst.status_code, 200, lst.data)
        row = next(o for o in lst.data['results'] if o['kind'] == 'PROCEDURE')
        self.assertEqual((row['procedure_medicine_available'], row['procedure_medicine_out_of_stock']), (1, True))

    def test_nurse_cannot_do_it_with_the_drug_out_of_stock_and_nothing_is_recorded(self):
        o = self.order_proc()
        self.stock(0, 0)
        StockShortageFlag.objects.all().delete()
        t = self.first_task(o.data['order_id'])
        r = self.complete(t.pk, equipment=self.eq(syringe=1))
        self.assertEqual((r.status_code, r.data.get('code')), (409, 'out_of_stock'), r.data)
        self.assertFalse(PharmacyBillProcedureItem.objects.exists())
        self.assertEqual(self.sq(self.sb), 20)                                # the syringe was not taken either
        self.assertEqual(StockShortageFlag.objects.filter(medicine_id=self.inj.pk).count(), 1)

    def test_procedure_catalog_shows_the_drug_and_its_stock_but_no_prices(self):
        self.stock(0, 0)
        r = self.nur.get('/api/nurse/procedures/')
        self.assertEqual(r.status_code, 200, r.data)
        row = next(p for p in r.data['results'] if p['procedure_id'] == self.w.proc.pk)
        self.assertEqual((row['medicine_name'], row['medicine_quantity'], row['out_of_stock']), ('Pantop 40mg inj', 2, True))
        self.assertFalse([k for k in keys(r.data) if any(w in k.lower() for w in MONEY)])
        self.stock(10, 0)
        row = next(p for p in self.nur.get('/api/nurse/procedures/').data['results'] if p['procedure_id'] == self.w.proc.pk)
        self.assertFalse(row['out_of_stock'])

    def test_pharmacy_sees_which_procedures_depend_on_a_medicine(self):
        r = self.ph.get(f'/api/pharmacist/medicines/{self.inj.pk}/')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['used_by_procedures'], ['Dressing'])
        other = self.ph.get(f'/api/pharmacist/medicines/{self.w.med.pk}/')
        self.assertEqual(other.data['used_by_procedures'], [])
        lst = self.ph.get('/api/pharmacist/medicines/')
        row = next(m for m in lst.data if m['medicine_id'] == self.inj.pk)
        self.assertEqual(row['used_by_procedures'], ['Dressing'])

    def test_stock_arriving_clears_the_pharmacy_flag(self):
        self.stock(0, 0)
        self.order_proc()
        self.assertEqual(StockShortageFlag.objects.get(medicine_id=self.inj.pk).status, 'OPEN')
        add_batch(self.inj, 5)                                                # the pharmacy receives stock
        self.assertEqual(StockShortageFlag.objects.get(medicine_id=self.inj.pk).status, 'RESOLVED')


# ───────────── the discharge bill carries EVERYTHING: procedure + its medicine + equipment, as ONE bill ─────────────

from pharmacist import stay_billing as sbill
from pharmacist.models import PharmacyBill


class DischargeConsolidationTests(ProcedureDrugTests):
    def discharge(self):
        gen = self.ph.post(f'/api/pharmacist/stay-bills/stays/{self.w.cons.pk}/generate-final/')
        self.assertEqual(gen.status_code, 201, gen.data)
        final_id = gen.data['bill']['bill_id']
        return final_id, f'/api/pharmacist/stay-bills/{final_id}/document/?layout=detailed'

    def lines(self, doc):
        return {sec['key']: [(l['description'], l['quantity']) for l in sec.get('lines', [])] for sec in doc['sections']}

    def test_the_discharge_bill_shows_the_drug_the_procedure_and_the_equipment_before_and_after_issue(self):
        r, _ = self.do_procedure(batch_id=self.vial2.pk, equipment=self.eq(syringe=2, gloves=1))
        self.assertEqual(r.status_code, 200, r.data)
        trt = self.only_bill()
        final_id, url = self.discharge()
        for stage in ('preview', 'issued'):
            if stage == 'issued':
                self.assertEqual(self.ph.post(f'/api/pharmacist/stay-bills/{final_id}/issue/').status_code, 200)
            doc = self.ph.get(url).data
            sec = self.lines(doc)
            self.assertEqual([d for d, _ in sec['MEDICINES']], ['Pantop 40mg inj'], stage)
            self.assertEqual([d for d, _ in sec['SURGICALS']], ['Syringe 5ml'], stage)            # gloves are not billable
            self.assertEqual(len(sec['PROCEDURES']), 1, stage)
            t = doc['totals']                                                                         # 116.00 before GST (GST rounding differs on SQLite / MySQL)
            self.assertEqual(t['subtotal'], '116.00', stage)
            self.assertEqual(Decimal(t['grand_total']), Decimal(t['subtotal']) + Decimal(t['gst']) - Decimal(t['discount']), stage)
            self.assertEqual(doc['statement']['earlier_bills'], [], stage)
            self.assertEqual(doc['statement']['this_bill'], doc['statement']['whole_stay_total'], stage)
        trt.refresh_from_db()
        self.assertEqual(trt.bill_status, 'CANCELLED')                                           # no second bill to collect
        self.assertEqual([b.bill_kind for b in sbill.account_bills(self.w.cons.pk)], ['FINAL'])

    def test_merging_moves_lines_only_stock_and_batches_are_untouched(self):
        self.do_procedure(batch_id=self.vial2.pk, equipment=self.eq(syringe=2, gloves=1))
        before = (self.qty(self.vial1), self.qty(self.vial2), self.sq(self.sb), self.sq(self.gb), SupplyUsageLog.objects.count())
        final_id, _ = self.discharge()
        self.ph.post(f'/api/pharmacist/stay-bills/{final_id}/issue/')
        after = (self.qty(self.vial1), self.qty(self.vial2), self.sq(self.sb), self.sq(self.gb), SupplyUsageLog.objects.count())
        self.assertEqual(before, after)
        drug = PharmacyBillAdministeredItem.objects.get()
        self.assertEqual((drug.bill_id, drug.batch_id), (final_id, self.vial2.pk))               # still the batch the nurse picked

    def test_one_payment_settles_the_whole_stay_and_a_late_line_gets_its_own_bill(self):
        self.do_procedure(equipment=self.eq(syringe=1))
        final_id, _ = self.discharge()
        self.ph.post(f'/api/pharmacist/stay-bills/{final_id}/issue/')
        final = PharmacyBill.objects.get(pk=final_id)
        pay = self.ph.post('/api/pharmacist/payments/pay/', {'bill_id': final_id, 'amount': str(final.total_amount), 'method': 'CASH'}, format='json')
        self.assertEqual(pay.status_code, 201, pay.data)
        final.refresh_from_db()
        self.assertEqual(final.bill_status, 'PAID')
        self.assertEqual(sbill.account_summary(self.w.cons)['balance'], 0)
        # a dose recorded after the discharge bill was issued gets its own new bill - never the issued discharge bill
        r, _ = self.do_procedure(equipment=self.eq(syringe=1))
        self.assertEqual(r.status_code, 200, r.data)
        late = PharmacyBillProcedureItem.objects.order_by('-pk').first().bill
        self.assertNotEqual(late.bill_id, final_id)
        self.assertEqual((late.bill_kind, late.bill_status), ('TREATMENT', 'OPEN'))
        self.assertEqual(PharmacyBill.objects.get(pk=final_id).bill_status, 'PAID')

    def test_voiding_before_discharge_leaves_nothing_to_merge(self):
        r, t = self.do_procedure(equipment=self.eq(syringe=1))
        c = TaskCompletion.objects.get(task=t)
        self.assertEqual(self.nur.post(f'/api/nurse/completions/{c.pk}/undo/', {'reason': 'wrong patient'}, format='json').status_code, 200)
        final_id, url = self.discharge()
        self.ph.post(f'/api/pharmacist/stay-bills/{final_id}/issue/')
        doc = self.ph.get(url).data
        self.assertEqual(doc['totals']['grand_total'], '0.00')
        self.assertEqual((self.qty(self.vial1), self.sq(self.sb)), (10, 20))                    # stock back from the undo
