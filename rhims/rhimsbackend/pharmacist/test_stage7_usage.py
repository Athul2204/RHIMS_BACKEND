"""
Stage 7 tests — patient-wise Usage tab (list rules, per-patient view, add / void flows, by-item, scoping, legacy issue).

    python manage.py test pharmacist.test_stage7_usage
"""
from datetime import timedelta
from decimal import Decimal

from django.test import override_settings
from django.utils import timezone

from administration.models import AuditLog
from clinical.test_support import make_branch, make_consultation, make_patient, make_staff
from clinical.tests import Base, client
from pharmacist.models import (
    PharmacyBill, PharmacyBillSupplyItem, SupplyBatch, SupplyUsageLog,
)
from pharmacist.test_supplies_pricing import make_batch, make_item

ON = override_settings(NURSE_ADMINISTRATION_BILLING_ENABLED=True)
API = '/api/pharmacist/usage'


@ON
class UsageBase(Base):
    def setUp(self):
        super().setUp()
        self.ph = client(self.w.pharm)
        self.item = make_item(self.w.branch, 'IV Cannula')
        self.batch = make_batch(self.item, qty=50, mrp='10.00', gst='12')

    # helpers
    def nurse_use(self, cons=None, qty=2, item=None, key=None):
        item = item or self.item
        body = {'consultation': (cons or self.w.cons).pk, 'item_id': item.pk, 'quantity': qty}
        if key:
            body['client_key'] = key
        r = self.nur.post('/api/nurse/supplies/use/', body, format='json')
        self.assertIn(r.status_code, (200, 201), r.data)
        return r

    def op_patient(self, first='Opie'):
        p = make_patient(self.w.branch, first)
        return make_consultation(p, self.w.doc_user, self.w.doc, self.w.branch)

    def listing(self, **params):
        r = self.ph.get(f'{API}/patients/', params)
        self.assertEqual(r.status_code, 200, r.data)
        return r.data['results']

    def detail(self, cons=None, user=None):
        return (user or self.ph).get(f'{API}/patients/{(cons or self.w.cons).pk}/')

    def add(self, cons=None, qty=1, client_=None, **extra):
        body = {'item_id': self.item.pk, 'quantity': qty, **extra}
        return (client_ or self.ph).post(f'{API}/patients/{(cons or self.w.cons).pk}/add-item/', body, format='json')

    def void(self, line, action='RETURN_TO_STOCK', reason='entered by mistake'):
        return self.ph.post(f"/api/pharmacist/treatment-lines/{line['kind']}/{line['line_id']}/void/", {'reason': reason, 'action': action}, format='json')

    def stock(self):
        return SupplyBatch.objects.get(pk=self.batch.pk).quantity


# ───────────────────────── patient list rules (D18) ─────────────────────────

class PatientListTests(UsageBase):
    def test_active_stay_is_listed_even_with_no_usage_yet(self):
        rows = self.listing()
        self.assertEqual([r['consultation_id'] for r in rows], [self.w.cons.pk])
        self.assertIn(rows[0]['kind'], ('IP', 'OBSERVATION'))
        self.assertEqual(rows[0]['stay_number'], self.w.stay.stay_number)
        self.assertEqual(rows[0]['running_total'], '0.00')

    def test_op_patient_listed_only_after_usage_today(self):
        op = self.op_patient()
        self.assertNotIn(op.pk, [r['consultation_id'] for r in self.listing()])
        self.nurse_use(op, qty=1)
        rows = {r['consultation_id']: r for r in self.listing()}
        self.assertEqual(rows[op.pk]['kind'], 'OP')
        self.assertTrue(rows[op.pk]['usage_today'])
        self.assertTrue(rows[op.pk]['has_unpaid'])

    def test_filters(self):
        op = self.op_patient()
        self.nurse_use(op, qty=1)
        ids = lambda **p: {r['consultation_id'] for r in self.listing(**p)}
        self.assertEqual(ids(filter='op'), {op.pk})
        self.assertEqual(ids(filter='today'), {op.pk})                          # the stay has no usage today
        self.assertEqual(ids(filter='ip') | ids(filter='observation'), {self.w.cons.pk})
        self.assertEqual(self.ph.get(f'{API}/patients/', {'filter': 'nonsense'}).status_code, 400)

    def test_paid_bill_from_an_earlier_day_drops_off_the_list(self):
        op = self.op_patient()
        self.nurse_use(op, qty=1)
        bill = PharmacyBill.objects.get(consultation=op)
        self.assertEqual(self.ph.post(f'/api/pharmacist/bills/{bill.pk}/complete/').status_code, 200)
        self.assertEqual(self.ph.post(f'/api/pharmacist/bills/{bill.pk}/mark-paid/', {'payment_method': 'CASH'}, format='json').status_code, 200)
        PharmacyBill.objects.filter(pk=bill.pk).update(bill_date=timezone.localdate() - timedelta(days=2))
        SupplyUsageLog.objects.filter(consultation=op).update(effective_at=timezone.now() - timedelta(days=2))
        PharmacyBillSupplyItem.objects.filter(bill=bill).update(used_at=timezone.now() - timedelta(days=2))
        self.assertNotIn(op.pk, [r['consultation_id'] for r in self.listing()])

    def test_old_unpaid_charges_keep_the_patient_on_the_list(self):
        op = self.op_patient()
        self.nurse_use(op, qty=1)
        PharmacyBill.objects.filter(consultation=op).update(bill_date=timezone.localdate() - timedelta(days=3))
        PharmacyBillSupplyItem.objects.filter(bill__consultation=op).update(used_at=timezone.now() - timedelta(days=3))
        row = {r['consultation_id']: r for r in self.listing()}[op.pk]
        self.assertTrue(row['has_unpaid'])
        self.assertFalse(row['usage_today'])

    def test_search_to_add_finds_an_open_visit_that_is_not_on_the_list(self):
        op = self.op_patient('Zebulon')
        self.assertNotIn(op.pk, [r['consultation_id'] for r in self.listing()])
        found = {r['consultation_id']: r for r in self.listing(q='Zebulon')}
        self.assertIn(op.pk, found)
        self.assertFalse(found[op.pk]['in_list'])
        self.assertTrue(found[op.pk]['can_add'])
        by_op_number = self.listing(q=op.consultation_bill.op_number)
        self.assertIn(op.pk, [r['consultation_id'] for r in by_op_number])
        by_stay = self.listing(q=self.w.stay.stay_number)
        self.assertIn(self.w.cons.pk, [r['consultation_id'] for r in by_stay])

    def test_search_filters_the_default_list(self):
        self.assertEqual(self.listing(q='no-such-person-xyz'), [])

    def test_walkin_bill_is_listed_read_only(self):
        PharmacyBill.objects.create(branch=self.w.branch, is_walkin=True, walkin_name='Walker', bill_status='OPEN')
        rows = self.listing(filter='walkin')
        self.assertEqual([r['kind'] for r in rows], ['WALKIN'])
        self.assertFalse(rows[0]['can_add'])
        self.assertEqual(rows[0]['name'], 'Walker')
        self.assertNotIn('WALKIN', [r['kind'] for r in self.listing(filter='ip')])


# ───────────────────────── per-patient view + totals ─────────────────────────

class PatientDetailTests(UsageBase):
    def test_totals_match_the_bill_and_lines_carry_source_and_prices(self):
        self.nurse_use(qty=2)
        d = self.detail().data
        bill = PharmacyBill.objects.get(consultation=self.w.cons)
        h = d['header']
        self.assertEqual(Decimal(h['total']), bill.total_amount)
        self.assertEqual((h['paid'], Decimal(h['balance'])), ('0.00', bill.total_amount))
        self.assertEqual(h['lines_subtotal'], '22.40')                         # 2 x 10.00 + 12% GST
        line = d['lines'][0]
        self.assertEqual((line['type'], line['source'], line['unit_mrp'], line['amount'], line['batch_number']),
                         ('Surgical', 'NURSE', '10.00', '22.40', self.batch.batch_number))
        self.assertEqual(line['recorded_by'], self.w.nurse.get_full_name() or self.w.nurse.username)
        self.assertTrue(line['can_void'])
        self.assertEqual(h['stay_number'], self.w.stay.stay_number)
        self.assertIn('held_charges', h)

    def test_paid_bill_locks_the_line_and_shows_paid(self):
        self.nurse_use(qty=1)
        bill = PharmacyBill.objects.get(consultation=self.w.cons)
        self.ph.post(f'/api/pharmacist/bills/{bill.pk}/complete/')
        self.assertEqual(self.ph.post(f'/api/pharmacist/bills/{bill.pk}/mark-paid/', {'payment_method': 'CASH'}, format='json').status_code, 200)
        d = self.detail().data
        self.assertEqual(Decimal(d['header']['balance']), Decimal('0.00'))
        self.assertEqual(Decimal(d['header']['paid']), Decimal(d['header']['total']))
        self.assertFalse(d['lines'][0]['can_void'])
        self.assertTrue(d['lines'][0]['locked'])
        # and the existing void path really refuses it (R10) — nothing re-implemented here
        r = self.void(d['lines'][0])
        self.assertEqual(r.status_code, 409)

    def test_unknown_patient_is_404(self):
        self.assertEqual(self.ph.get(f'{API}/patients/999999/').status_code, 404)


# ───────────────────────── add-item by the pharmacist ─────────────────────────

class AddItemTests(UsageBase):
    def test_pharmacist_add_deducts_stock_bills_and_is_tagged_pharmacist(self):
        r = self.add(qty=3)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(self.stock(), 47)
        log = SupplyUsageLog.objects.get()
        self.assertEqual((log.source, log.department, log.used_by_id, log.billable), ('PHARMACIST', 'Pharmacy', self.w.pharm.pk, True))
        line = PharmacyBillSupplyItem.objects.get()
        self.assertEqual((line.quantity, line.unit_mrp, line.gst_percentage), (3, Decimal('10.00'), Decimal('12.00')))
        d = self.detail().data
        self.assertEqual(d['lines'][0]['source'], 'PHARMACIST')
        self.assertEqual(d['header']['lines_subtotal'], '33.60')
        entry = AuditLog.objects.filter(description__contains='added by pharmacist').latest('log_id')
        self.assertIn(self.w.pharm.username, entry.description)

    def test_retry_with_same_key_records_once(self):
        a = self.add(client_key='k-1')
        b = self.add(client_key='k-1')
        self.assertEqual((a.status_code, b.status_code), (201, 200))
        self.assertEqual(self.stock(), 49)
        self.assertEqual(SupplyUsageLog.objects.count(), 1)

    def test_out_of_stock_is_blocked_with_nothing_changed(self):
        r = self.add(qty=51)
        self.assertEqual((r.status_code, r.data['code']), (409, 'out_of_stock'))
        self.assertEqual(self.stock(), 50)
        self.assertEqual(PharmacyBillSupplyItem.objects.count(), 0)

    def test_item_without_a_price_cannot_be_added(self):
        item = make_item(self.w.branch, 'Unpriced'); make_batch(item, qty=5, mrp=None, pending=True)
        r = self.ph.post(f'{API}/patients/{self.w.cons.pk}/add-item/', {'item_id': item.pk, 'quantity': 1}, format='json')
        self.assertEqual(r.status_code, 409)

    def test_backdating_beyond_the_limit_needs_a_reason(self):
        old = (timezone.now() - timedelta(hours=20)).isoformat()
        r = self.add(used_at=old)
        self.assertEqual((r.status_code, r.data['code']), (400, 'reason_required'))
        self.assertEqual(self.stock(), 50)
        r = self.add(used_at=old, reason='forgot to record last night')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertIn('Backdated: forgot to record last night', SupplyUsageLog.objects.get().notes)

    def test_future_time_is_refused(self):
        r = self.add(used_at=(timezone.now() + timedelta(hours=2)).isoformat())
        self.assertEqual(r.status_code, 400)

    def test_only_a_pharmacist_can_add(self):
        self.assertEqual(self.add(client_=self.nur).status_code, 403)
        admin, _ = make_staff(self.w.branch, 'Admin')
        self.assertEqual(self.add(client_=client(admin)).status_code, 403)
        self.assertEqual(self.stock(), 50)

    def test_closed_consultation_cannot_receive_items(self):
        op = self.op_patient()
        type(op).objects.filter(pk=op.pk).update(status='COMPLETED')
        self.assertEqual(self.add(cons=op).status_code, 400)


# ───────────────────────── void flow ─────────────────────────

class VoidFlowTests(UsageBase):
    def test_void_return_to_stock_keeps_the_row_and_audits_both_people(self):
        self.nurse_use(qty=2)
        self.assertEqual(self.stock(), 48)
        line = self.detail().data['lines'][0]
        r = self.void(line)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.stock(), 50)
        d = self.detail().data
        row = d['lines'][0]
        self.assertTrue(row['voided'])
        self.assertEqual((row['void_reason'], row['void_action'], row['voided_by']), ('entered by mistake', 'RETURN_TO_STOCK', self.w.pharm.get_full_name() or self.w.pharm.username))
        self.assertIsNotNone(row['voided_at'])
        self.assertEqual((d['header']['total'], d['header']['lines_subtotal']), ('0.00', '0.00'))
        entry = AuditLog.objects.filter(description__contains='voided').latest('log_id')
        self.assertIn(self.w.nurse.username, entry.description)               # original actor
        self.assertIn(self.w.pharm.username, entry.description)               # corrector

    def test_void_write_off_does_not_return_stock(self):
        self.nurse_use(qty=2)
        self.assertEqual(self.void(self.detail().data['lines'][0], 'WRITE_OFF').status_code, 200)
        self.assertEqual(self.stock(), 48)

    def test_reason_is_mandatory(self):
        self.nurse_use()
        self.assertEqual(self.void(self.detail().data['lines'][0], reason='').status_code, 400)
        self.assertFalse(PharmacyBillSupplyItem.objects.get().voided)

    def test_pharmacist_added_line_can_be_voided_and_audit_names_the_same_person(self):
        self.add(qty=1)
        self.assertEqual(self.void(self.detail().data['lines'][0]).status_code, 200)
        self.assertEqual(self.stock(), 50)
        self.assertIn('same person', AuditLog.objects.filter(description__contains='voided').latest('log_id').description)


# ───────────────────────── by item + legacy department issue ─────────────────────────

class ByItemAndLegacyTests(UsageBase):
    def test_by_item_shows_patient_stay_source_and_voids(self):
        self.nurse_use(qty=1)
        self.add(qty=1)
        self.void(self.detail().data['lines'][0])
        r = self.ph.get(f'{API}/by-item/', {'item': self.item.pk})
        self.assertEqual(r.status_code, 200)
        rows = r.data['results']
        self.assertEqual(len(rows), 2)
        self.assertEqual({x['source'] for x in rows}, {'NURSE', 'PHARMACIST'})
        self.assertTrue(all(x['stay_number'] == self.w.stay.stay_number and x['patient'] for x in rows))
        self.assertEqual(sum(1 for x in rows if x['voided']), 1)
        self.assertEqual(self.ph.get(f'{API}/by-item/').status_code, 400)

    def test_legacy_department_issue_is_unchanged(self):
        r = self.ph.post(f'/api/pharmacist/supplies/items/{self.item.pk}/use/', {'quantity_used': 4, 'department': 'Ward A'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.stock(), 46)
        log = SupplyUsageLog.objects.get()
        self.assertEqual((log.source, log.department, log.patient_id, log.billable), ('', 'Ward A', None, False))
        self.assertEqual(PharmacyBillSupplyItem.objects.count(), 0)
        self.assertEqual(PharmacyBill.objects.count(), 0)
        rows = self.ph.get(f'{API}/by-item/', {'item': self.item.pk}).data['results']
        self.assertEqual((rows[0]['source'], rows[0]['department'], rows[0]['patient']), ('DEPARTMENT', 'Ward A', None))
        self.assertEqual(self.ph.get('/api/pharmacist/supplies/usage-logs/').status_code, 200)

    def test_nurse_use_still_tagged_nurse_and_department_nursing(self):
        self.nurse_use()
        log = SupplyUsageLog.objects.get()
        self.assertEqual((log.source, log.department), ('NURSE', 'Nursing'))


# ───────────────────────── permissions + branch scoping ─────────────────────────

class ScopingTests(UsageBase):
    def setUp(self):
        super().setUp()
        self.b2 = make_branch('KLM')
        self.other_ph, _ = make_staff(self.b2, 'Pharmacist')
        self.other = client(self.other_ph)

    def test_other_branch_pharmacist_sees_nothing(self):
        self.nurse_use()
        self.assertEqual(self.other.get(f'{API}/patients/').data['results'], [])
        self.assertEqual(self.other.get(f'{API}/patients/', {'q': self.w.patient.first_name}).data['results'], [])
        self.assertEqual(self.detail(user=self.other).status_code, 404)
        self.assertEqual(self.other.get(f'{API}/by-item/', {'item': self.item.pk}).data['results'], [])

    def test_other_branch_pharmacist_cannot_add_for_this_patient(self):
        r = self.add(client_=self.other)
        self.assertEqual(r.status_code, 404)
        self.assertEqual(self.stock(), 50)

    def test_other_branch_walkin_not_listed(self):
        PharmacyBill.objects.create(branch=self.b2, is_walkin=True, walkin_name='Elsewhere', bill_status='OPEN')
        self.assertEqual(self.listing(filter='walkin'), [])

    def test_nurse_and_doctor_cannot_reach_any_usage_endpoint(self):
        for who in (self.nur, self.doc):
            for url in (f'{API}/patients/', f'{API}/patients/{self.w.cons.pk}/', f'{API}/by-item/?item={self.item.pk}'):
                self.assertEqual(who.get(url).status_code, 403, url)

    def test_unauthenticated_is_refused(self):
        from rest_framework.test import APIClient
        self.assertIn(APIClient().get(f'{API}/patients/').status_code, (401, 403))


# ───────────────────────── medicine + procedure lines on the same patient ─────────────────────────
from clinical.models import Task                                                       # noqa: E402
from pharmacist.models import PharmacyBillAdministeredItem, PharmacyBillProcedureItem   # noqa: E402
from pharmacist.test_bedside import BedsideBase                                         # noqa: E402


@ON
class MixedLinesTests(BedsideBase):
    """The patient view must cope with every line kind a bedside bill can hold, not just supplies."""
    def setUp(self):
        super().setUp()
        self.item = make_item(self.w.branch, 'IV Cannula')
        self.batch = make_batch(self.item, qty=50, mrp='10.00', gst='12')

    def all_three(self):
        self.give(qty='2')
        r = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'PROCEDURE', 'procedure': self.w.proc.pk, 'frequency': 'STAT'}, format='json')
        t = self.first_task(r.data['order_id'])
        self.assertEqual(self.complete(t.pk).status_code, 200)
        r = self.nur.post('/api/nurse/supplies/use/', {'consultation': self.w.cons.pk, 'item_id': self.item.pk, 'quantity': 1}, format='json')
        self.assertIn(r.status_code, (200, 201), r.data)

    def test_detail_lists_medicine_procedure_and_supply_lines(self):
        self.all_three()
        r = self.ph.get(f'{API}/patients/{self.w.cons.pk}/')
        self.assertEqual(r.status_code, 200, r.data)
        lines = r.data['lines']
        self.assertEqual(sorted(l['kind'] for l in lines), ['administered', 'procedure', 'supply'])
        by = {l['kind']: l for l in lines}
        self.assertEqual((by['administered']['type'], by['administered']['source'], by['administered']['quantity']), ('Medicine', 'NURSE', 2))
        self.assertEqual((by['procedure']['type'], by['procedure']['batch_number']), ('Procedure', ''))
        self.assertEqual(by['procedure']['recorded_by'], self.w.nurse.get_full_name() or self.w.nurse.username)
        self.assertTrue(all(l['can_void'] for l in lines))
        total = sum(Decimal(l['amount']) for l in lines)
        self.assertEqual(r.data['header']['lines_subtotal'], str(total))
        self.assertEqual(Decimal(r.data['header']['total']), sum(b.total_amount for b in PharmacyBill.objects.filter(consultation=self.w.cons)))

    def test_every_kind_can_be_voided_from_the_patient_view(self):
        self.all_three()
        for line in self.ph.get(f'{API}/patients/{self.w.cons.pk}/').data['lines']:
            body = {'reason': 'wrong patient'}
            if line['kind'] != 'procedure':
                body['action'] = 'RETURN_TO_STOCK'
            r = self.ph.post(f"/api/pharmacist/treatment-lines/{line['kind']}/{line['line_id']}/void/", body, format='json')
            self.assertEqual(r.status_code, 200, (line['kind'], r.data))
        d = self.ph.get(f'{API}/patients/{self.w.cons.pk}/').data
        self.assertTrue(all(l['voided'] for l in d['lines']))
        self.assertEqual((d['header']['total'], d['header']['lines_subtotal']), ('0.00', '0.00'))

    def test_nurse_added_procedure_is_flagged_and_list_shows_the_patient(self):
        r = self.nur.post('/api/nurse/orders/procedure/', {'consultation': self.w.cons.pk, 'procedure': self.w.proc.pk}, format='json')
        t = Task.objects.get(order_id=r.data['order_id'])
        self.assertEqual(self.complete(t.pk).status_code, 200)
        line = [l for l in self.ph.get(f'{API}/patients/{self.w.cons.pk}/').data['lines'] if l['kind'] == 'procedure'][0]
        self.assertEqual(line['note'], 'nurse-added')
        row = [x for x in self.ph.get(f'{API}/patients/').data['results'] if x['consultation_id'] == self.w.cons.pk][0]
        self.assertTrue(row['usage_today'])
        self.assertGreater(Decimal(row['running_total']), 0)

    def test_list_query_count_does_not_grow_per_patient(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        self.all_three()
        with CaptureQueriesContext(connection) as few:
            self.ph.get(f'{API}/patients/')
        for n in range(6):
            op = make_consultation(make_patient(self.w.branch, f'Many{n}'), self.w.doc_user, self.w.doc, self.w.branch)
            self.nur.post('/api/nurse/supplies/use/', {'consultation': op.pk, 'item_id': self.item.pk, 'quantity': 1}, format='json')
        with CaptureQueriesContext(connection) as many:
            r = self.ph.get(f'{API}/patients/')
        self.assertEqual(len(r.data['results']), 7)
        # ~5 queries per patient (one bill's payment lookups) — a small constant per patient, never per line
        self.assertLessEqual(len(many) - len(few), 6 * 7, f"{len(few)} -> {len(many)} queries")
