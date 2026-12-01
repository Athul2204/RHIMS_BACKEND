"""
Stage 6A tests — stay account, daily interim bills, discharge bill, Detailed / Summary documents.

    python manage.py test pharmacist.test_stay_billing

Fixed clocks: the hospital day splits at 00:00 Asia/Kolkata, so the edge cases (23:59 / 00:01) are tested with a mocked now().
"""
import io
from datetime import datetime, timedelta
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

from django.core.management import CommandError, call_command
from django.db import transaction
from django.test import override_settings
from django.utils import timezone

from administration.models import AuditLog
from clinical import service_charges as sc
from clinical.models import ChargeJobRun, DoctorVisitLog, NursingChargeLog, SafetyEvent, SafetyEventKind, Task
from clinical.test_service_charges import tariff_world
from clinical.test_support import World, add_batch, make_medicine, make_staff
from clinical.tests import ALL_CHECKS, Base, client
from doctor.models import Stay
from pharmacist import bedside, stay_billing as sb
from pharmacist.models import (
    MedicineBatch, PharmacyBill, PharmacyBillAdministeredItem, PharmacyBillProcedureItem, StayAccount, _recalculate_bill_totals,
)

D = Decimal
IST = ZoneInfo('Asia/Kolkata')
ON = override_settings(NURSE_ADMINISTRATION_BILLING_ENABLED=True, STAY_DAILY_BILLING_ENABLED=True)


def ist(y, m, d, hh=0, mm=0, ss=0):
    return datetime(y, m, d, hh, mm, ss, tzinfo=IST)


@ON
class StayBillBase(Base):
    def setUp(self):
        super().setUp()
        self.ph = client(self.w.pharm)
        self.w.recep, _ = make_staff(self.w.branch, 'Receptionist')
        self.rec = client(self.w.recep)
        self.w.admin, _ = make_staff(self.w.branch, 'Admin')

    # ---- helpers -------------------------------------------------------------------------------------------------
    def proc_done(self, done_at=None, gst=None):
        if gst is not None:
            self.w.proc.gst_percentage = D(gst)
            self.w.proc.save()
        r = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'PROCEDURE',
                                                    'procedure': self.w.proc.pk, 'frequency': 'STAT'}, format='json')
        self.assertIn(r.status_code, (200, 201), r.data)
        t = self.first_task(r.data['order_id'])
        body = {'done_at': done_at.isoformat()} if done_at else {}
        resp = self.complete(t.pk, **body)
        self.assertEqual(resp.status_code, 200, resp.data)
        return PharmacyBillProcedureItem.objects.filter(task_completion__task=t).first()

    def tablet_done(self, done_at=None, qty='1'):
        r = self.med_order(dose_quantity=qty)
        t = self.first_task(r.data['order_id'])
        body = {'timing_reason': 'repeat dose in test'}
        if done_at:
            body['done_at'] = done_at.isoformat()
        resp = self.complete(t.pk, **body)
        self.assertEqual(resp.status_code, 200, resp.data)
        return PharmacyBillAdministeredItem.objects.filter(task_completion__task=t).first()

    def interim(self):
        return PharmacyBill.objects.filter(consultation=self.w.cons, bill_kind='INTERIM').order_by('bill_date')

    def job(self, at):
        with mock.patch('django.utils.timezone.now', return_value=at):
            return sb.run_interim_job(at)


# ───────────────────────── day assignment ─────────────────────────

class DaySplitTests(StayBillBase):
    def test_line_goes_on_the_bill_of_the_day_it_was_given(self):
        now = timezone.now()
        line = self.proc_done(now)
        bill = line.bill
        self.assertEqual((bill.bill_kind, bill.bill_status), ('INTERIM', 'OPEN'))
        self.assertEqual(bill.period_start, timezone.localdate(now))
        self.assertTrue(bill.bill_number.split('-')[1] == 'INT')
        self.assertFalse(line.is_late_entry)

    def test_two_lines_same_day_share_one_bill_and_other_day_gets_its_own(self):
        a = self.proc_done(timezone.now())
        b = self.proc_done(timezone.now() - timedelta(minutes=5))
        c = self.proc_done(timezone.now() - timedelta(hours=11))      # inside the 12-hour nurse backdating limit
        self.assertEqual(a.bill_id, b.bill_id)
        if timezone.localdate(timezone.now() - timedelta(hours=11)) != timezone.localdate():
            self.assertNotEqual(a.bill_id, c.bill_id)
            self.assertEqual(self.interim().count(), 2)

    def test_midnight_edges_23_59_and_00_01(self):
        """23:59 belongs to the old day, 00:01 to the new one — same request clock, nurse-set times either side."""
        late_evening = ist(2026, 3, 10, 23, 59)
        just_after = ist(2026, 3, 11, 0, 1)
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 11, 0, 20)):
            a = self.proc_done(late_evening)
            b = self.proc_done(just_after)
        self.assertEqual(a.bill.period_start.isoformat(), '2026-03-10')
        self.assertEqual(b.bill.period_start.isoformat(), '2026-03-11')
        self.assertNotEqual(a.bill_id, b.bill_id)

    def test_utc_evening_is_the_next_hospital_day(self):
        """19:00 UTC = 00:30 IST the next day — the split uses hospital time, not UTC."""
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 11, 1, 0)):
            line = self.proc_done(datetime(2026, 3, 10, 19, 0, tzinfo=ZoneInfo('UTC')))
        self.assertEqual(line.bill.period_start.isoformat(), '2026-03-11')


# ───────────────────────── midnight job ─────────────────────────

class JobTests(StayBillBase):
    def test_job_drafts_finished_days_only_and_is_idempotent(self):
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 10, 14, 0)):
            self.proc_done(ist(2026, 3, 10, 13, 0))
        r1 = self.job(ist(2026, 3, 10, 23, 55))               # the day is not over yet
        self.assertEqual(r1['closed'], 0)
        self.assertEqual(self.interim().get().bill_status, 'OPEN')
        r2 = self.job(ist(2026, 3, 11, 0, 5))                 # after midnight
        self.assertEqual((r2['closed'], r2['status']), (1, 'OK'))
        self.assertEqual(self.interim().get().bill_status, 'DRAFT')
        r3 = self.job(ist(2026, 3, 11, 0, 10))                # again: nothing happens twice
        self.assertEqual(r3['closed'], 0)
        self.assertEqual(self.interim().count(), 1)
        self.assertEqual(AuditLog.objects.filter(action='UPDATE', description__contains='drafted').count(), 1)

    def test_job_catches_up_every_missed_day(self):
        for day in (10, 11, 12):
            with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, day, 14, 0)):
                self.proc_done(ist(2026, 3, day, 13, 0))
        res = self.job(ist(2026, 3, 14, 0, 5))                # job did not run for days
        self.assertEqual(res['closed'], 3)
        self.assertEqual(set(self.interim().values_list('bill_status', flat=True)), {'DRAFT'})

    def test_one_draft_per_day_even_if_the_job_runs_twice_concurrently_in_effect(self):
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 10, 14, 0)):
            self.proc_done(ist(2026, 3, 10, 13, 0))
            first = self.interim().get()
            with self.assertRaises(Exception):                 # the unique key refuses a second bill for the same day
                with transaction.atomic():
                    PharmacyBill.objects.create(branch=self.w.branch, patient=self.w.patient, consultation=self.w.cons,
                                                bill_kind='INTERIM', bill_status='OPEN', bill_date=first.bill_date,
                                                interim_key=first.interim_key)

    def test_a_day_with_everything_voided_is_cancelled_not_drafted(self):
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 10, 14, 0)):
            line = self.proc_done(ist(2026, 3, 10, 13, 0))
        r = self.ph.post(f'/api/pharmacist/treatment-lines/procedure/{line.pk}/void/', {'reason': 'wrong patient'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.job(ist(2026, 3, 11, 0, 5))
        self.assertEqual(self.interim().get().bill_status, 'CANCELLED')

    def test_command_runs_records_last_run_and_fails_loudly(self):
        out = io.StringIO()
        call_command('generate_interim_bills', stdout=out)
        self.assertIn('generate_interim_bills:', out.getvalue())
        run = ChargeJobRun.objects.get(job='interim_bills')
        self.assertEqual(run.last_status, 'OK')
        with mock.patch('pharmacist.stay_billing.run_interim_job', side_effect=RuntimeError('boom')):
            with self.assertRaises(CommandError):
                call_command('generate_interim_bills', stdout=io.StringIO())
        self.assertEqual(ChargeJobRun.objects.get(job='interim_bills').last_status, 'FAILED')

    def test_a_failing_bill_raises_an_alert_and_the_others_still_close(self):
        for day in (10, 11):
            with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, day, 14, 0)):
                self.proc_done(ist(2026, 3, day, 13, 0))
        real = sb._live_lines_exist
        calls = {'n': 0}

        def flaky(bill):
            calls['n'] += 1
            if calls['n'] == 1:
                raise RuntimeError('db hiccup')
            return real(bill)
        with mock.patch.object(sb, '_live_lines_exist', flaky):
            res = self.job(ist(2026, 3, 13, 0, 5))
        self.assertEqual((res['failed'], res['closed'], res['status']), (1, 1, 'FAILED'))
        self.assertTrue(SafetyEvent.objects.filter(kind=SafetyEventKind.INTERIM_JOB_FAILED).exists())
        res2 = self.job(ist(2026, 3, 13, 0, 10))              # the next run finishes the failed one
        self.assertEqual((res2['closed'], res2['status']), (1, 'OK'))


# ───────────────────────── late entry / immutability ─────────────────────────

class LateEntryTests(StayBillBase):
    def _issued_day(self):
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 10, 14, 0)):
            line = self.proc_done(ist(2026, 3, 10, 13, 0))
        self.job(ist(2026, 3, 11, 0, 5))
        bill = line.bill
        r = self.ph.post(f'/api/pharmacist/stay-bills/{bill.pk}/issue/')
        self.assertEqual(r.status_code, 200, r.data)
        bill.refresh_from_db()
        return bill

    def test_issued_bill_never_gets_a_new_line_the_entry_goes_on_the_next_bill_tagged(self):
        issued = self._issued_day()
        total_before = issued.total_amount
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 11, 9, 0)):
            late = self.proc_done(ist(2026, 3, 10, 22, 30))       # nurse says it happened yesterday evening
        issued.refresh_from_db()
        self.assertEqual(issued.total_amount, total_before)
        self.assertEqual(issued.procedure_items.count(), 1)
        self.assertEqual(late.bill.period_start.isoformat(), '2026-03-11')
        self.assertTrue(late.is_late_entry)
        self.assertEqual(late.late_for_date.isoformat(), '2026-03-10')
        self.assertEqual(late.given_at, ist(2026, 3, 10, 22, 30))   # the ACTUAL time is kept

    def test_drafted_but_not_issued_day_still_takes_the_entry_without_a_late_tag(self):
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 10, 14, 0)):
            first = self.proc_done(ist(2026, 3, 10, 13, 0))
        self.job(ist(2026, 3, 11, 0, 5))
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 11, 8, 0)):
            second = self.proc_done(ist(2026, 3, 10, 23, 0))
        self.assertEqual(first.bill_id, second.bill_id)
        self.assertFalse(second.is_late_entry)

    def test_day_bill_open_for_today_cannot_be_issued_yet(self):
        line = self.proc_done(timezone.now())
        r = self.ph.post(f'/api/pharmacist/stay-bills/{line.bill_id}/issue/')
        self.assertEqual((r.status_code, r.data['code']), (409, 'day_open'))

    def test_only_pharmacy_or_reception_issues_and_issue_is_idempotent(self):
        issued = self._issued_day()
        self.assertEqual(self.nur.post(f'/api/pharmacist/stay-bills/{issued.pk}/issue/').status_code, 403)
        self.assertEqual(self.doc.post(f'/api/pharmacist/stay-bills/{issued.pk}/issue/').status_code, 403)
        self.assertEqual(self.rec.post(f'/api/pharmacist/stay-bills/{issued.pk}/issue/').status_code, 200)       # reception may issue; already issued = no change
        again = self.ph.post(f'/api/pharmacist/stay-bills/{issued.pk}/issue/')
        self.assertEqual(again.status_code, 200)
        self.assertEqual(AuditLog.objects.filter(description__contains='issued').count(), 1)

    def test_nurse_can_undo_on_a_drafted_day_but_not_after_issue(self):
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 10, 14, 0)):
            line = self.proc_done(ist(2026, 3, 10, 13, 0))
        self.job(ist(2026, 3, 11, 0, 5))
        self.assertFalse(bedside.is_completion_locked(line.task_completion))       # DRAFT: nurse may still undo (D69)
        self.ph.post(f'/api/pharmacist/stay-bills/{line.bill_id}/issue/')
        self.assertTrue(bedside.is_completion_locked(line.task_completion))

    def test_pharmacist_void_after_issue_is_audited_and_marks_the_bill_revised(self):
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 10, 14, 0)):
            a = self.proc_done(ist(2026, 3, 10, 13, 0))
            b = self.proc_done(ist(2026, 3, 10, 13, 30))
        self.job(ist(2026, 3, 11, 0, 5))
        self.ph.post(f'/api/pharmacist/stay-bills/{a.bill_id}/issue/')
        r = self.ph.post(f'/api/pharmacist/treatment-lines/procedure/{b.pk}/void/', {'reason': 'duplicate'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        bill = PharmacyBill.objects.get(pk=a.bill_id)
        self.assertTrue(bill.revised_after_issue)
        self.assertEqual(bill.total_amount, D('100.00'))
        self.assertTrue(AuditLog.objects.filter(description__contains='duplicate').exists())
        doc = self.ph.get(f'/api/pharmacist/stay-bills/{bill.pk}/document/?layout=summary').data
        self.assertTrue(doc['bill']['revised'])

    def test_paid_bill_is_locked_and_later_usage_goes_on_a_topup(self):
        issued = self._issued_day()
        # pay through the EXISTING path (6B replaces it with the ledger)
        paid = self.ph.post(f'/api/pharmacist/bills/{issued.pk}/mark-paid/', {'payment_method': 'CASH'}, format='json')
        self.assertEqual(paid.status_code, 200, paid.data)
        issued.refresh_from_db()
        self.assertEqual(issued.bill_status, 'PAID')
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 11, 9, 0)):
            later = self.proc_done(ist(2026, 3, 11, 8, 30))
        self.assertEqual(later.bill.bill_kind, 'INTERIM')           # a NEW day: normal interim of that day
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 11, 9, 5)):
            late = self.proc_done(ist(2026, 3, 10, 23, 0))          # yesterday again: its bill is PAID -> late entry today
        self.assertTrue(late.is_late_entry)
        r = self.ph.post(f'/api/pharmacist/treatment-lines/procedure/{PharmacyBillProcedureItem.objects.filter(bill=issued).first().pk}/void/',
                         {'reason': 'x'}, format='json')
        self.assertEqual(r.status_code, 409)                         # paid bill stays locked (R10)


# ───────────────────────── the existing payment path must not deduct bedside stock again ─────────────────────────

class NoSecondDeductionTests(StayBillBase):
    def test_paying_a_stay_bill_through_the_existing_path_does_not_deduct_bedside_stock_twice(self):
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 10, 14, 0)):
            line = self.tablet_done(ist(2026, 3, 10, 13, 0), qty='2')
        after_bedside = MedicineBatch.objects.get(pk=self.w.batch.pk).quantity
        self.assertEqual(after_bedside, 98)
        self.job(ist(2026, 3, 11, 0, 5))
        self.ph.post(f'/api/pharmacist/stay-bills/{line.bill_id}/issue/')
        r = self.ph.post(f'/api/pharmacist/bills/{line.bill_id}/mark-paid/', {'payment_method': 'UPI', 'upi_reference': 'R1'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(MedicineBatch.objects.get(pk=self.w.batch.pk).quantity, after_bedside)
        self.assertEqual(PharmacyBill.objects.get(pk=line.bill_id).bill_status, 'PAID')

    def test_stay_bills_never_appear_in_the_prescription_bill_list_or_go_to_reception_as_pharmacy_bills(self):
        line = self.proc_done(timezone.now())
        listing = self.ph.get('/api/pharmacist/bills/')
        ids = [b['bill_id'] for b in (listing.data['results'] if isinstance(listing.data, dict) and 'results' in listing.data else listing.data)]
        self.assertNotIn(line.bill_id, ids)


# ───────────────────────── account, discharge bill, math ─────────────────────────

class DischargeTests(StayBillBase):
    def setUp(self):
        super().setUp()
        tariff_world(self.w, visit_fee='500', daily='1000', gst='5')
        self.nur = client(self.w.nurse)

    def _two_days_of_care(self):
        for day in (10, 11):
            with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, day, 14, 0)):
                self.proc_done(ist(2026, 3, day, 13, 0), gst='18')
                self.tablet_done(ist(2026, 3, day, 13, 10))
        self.job(ist(2026, 3, 12, 0, 5))

    def _held(self):
        stay = Stay.objects.get(pk=self.w.stay.pk)
        DoctorVisitLog.objects.create(branch=self.w.branch, stay=stay, consultation=self.w.cons, doctor=self.w.doc, doctor_name='Dr X',
                                      visited_at=ist(2026, 3, 11, 10, 0), recorded_by=self.w.nurse, amount=D('500.00'), gst_percentage=D('5'),
                                      gst_amount=D('25.00'), line_total=D('525.00'))
        NursingChargeLog.objects.create(branch=self.w.branch, stay=stay, consultation=self.w.cons, kind='DAILY',
                                        description='Nursing care', quantity=D('1'), unit_price=D('1000.00'),
                                        charge_date=ist(2026, 3, 11).date(), amount=D('1000.00'), gst_percentage=D('5'),
                                        gst_amount=D('50.00'), line_total=D('1050.00'))

    def test_running_account_shows_billed_held_paid_and_balance(self):
        self._two_days_of_care()
        self._held()
        s = sb.account_summary(self.w.cons)
        # procedure 100 + 18% = 118, tablet 2 (no GST) = 2 -> 120 per day
        self.assertEqual((s['billed_open'], s['billed_issued']), (D('240.00'), D('0.00')))
        self.assertEqual(s['held'], D('1575.00'))
        self.assertEqual(s['total_charges'], D('1815.00'))
        self.assertEqual((s['paid'], s['balance'], s['projected']), (D('0.00'), D('0.00'), D('1815.00')))
        r = self.ph.get('/api/pharmacist/stay-bills/stays/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['results'][0]['summary']['held'], '1575.00')

    def test_discharge_bill_math_whole_stay_held_lines_and_no_double_counting(self):
        self._two_days_of_care()
        self._held()
        gen = self.ph.post(f'/api/pharmacist/stay-bills/stays/{self.w.cons.pk}/generate-final/')
        self.assertEqual(gen.status_code, 201, gen.data)
        final_id = gen.data['bill']['bill_id']
        again = self.ph.post(f'/api/pharmacist/stay-bills/stays/{self.w.cons.pk}/generate-final/')
        self.assertEqual(again.data['bill']['bill_id'], final_id)                    # idempotent
        self.assertEqual(PharmacyBill.objects.filter(bill_kind='FINAL').count(), 1)

        preview = self.ph.get(f'/api/pharmacist/stay-bills/{final_id}/document/?layout=summary').data
        self.assertTrue(preview['statement']['is_preview'])
        self.assertEqual(preview['totals']['grand_total'], '1815.00')            # visits 525 + nursing 1050 + the bedside lines 240, ONE bill
        self.assertEqual({sec['key'] for sec in preview['sections']} >= {'MEDICINES', 'PROCEDURES', 'VISITS', 'NURSING'}, True)
        self.assertEqual(preview['statement']['earlier_bills'], [])

        issue = self.ph.post(f'/api/pharmacist/stay-bills/{final_id}/issue/')
        self.assertEqual(issue.status_code, 200, issue.data)
        final = PharmacyBill.objects.get(pk=final_id)
        self.assertEqual((final.bill_status, final.subtotal, final.gst_amount, final.total_amount),
                         ('COMPLETED', D('1704.00'), D('111.00'), D('1815.00')))       # 1500+204 / 75+36 GST
        # the two day bills were MERGED into it (lines moved, bills cancelled); held lines are now locked
        self.assertEqual(set(self.interim().values_list('bill_status', flat=True)), {'CANCELLED'})
        self.assertTrue(all(n.startswith('Merged into discharge bill') for n in self.interim().values_list('notes', flat=True)))
        self.assertEqual(PharmacyBillProcedureItem.objects.exclude(bill=final).count(), 0)
        self.assertFalse(sc.held_visits(self.w.cons.pk).exists())
        self.assertFalse(sc.held_nursing(self.w.cons.pk).exists())
        s = sb.account_summary(self.w.cons)
        self.assertEqual((s['held'], s['billed_issued'], s['paid'], s['balance']), (D('0.00'), D('1815.00'), D('0.00'), D('1815.00')))
        # whole-stay statement: every charge exactly once
        st = self.ph.get(f'/api/pharmacist/stay-bills/{final_id}/document/?layout=summary').data['statement']
        self.assertEqual((st['whole_stay_total'], st['billed_on_earlier_bills'], st['this_bill'], st['paid_so_far'], st['balance']),
                         ('1815.00', '0.00', '1815.00', '0.00', '1815.00'))          # everything is on THIS bill
        by = {s_['key']: s_ for s_ in st['sections']}
        self.assertEqual((by['MEDICINES']['total'], by['PROCEDURES']['total'], by['VISITS']['total'], by['NURSING']['total']),
                         ('4.00', '236.00', '525.00', '1050.00'))
        self.assertEqual(sum(D(s_['total']) for s_ in st['sections']), D(st['whole_stay_total']))

    def test_paid_interim_bills_reduce_the_discharge_balance(self):
        self._two_days_of_care()
        first = self.interim().first()
        self.ph.post(f'/api/pharmacist/stay-bills/{first.pk}/issue/')
        self.ph.post(f'/api/pharmacist/bills/{first.pk}/mark-paid/', {'payment_method': 'CASH'}, format='json')
        self._held()
        final_id = self.ph.post(f'/api/pharmacist/stay-bills/stays/{self.w.cons.pk}/generate-final/').data['bill']['bill_id']
        self.ph.post(f'/api/pharmacist/stay-bills/{final_id}/issue/')
        st = self.ph.get(f'/api/pharmacist/stay-bills/{final_id}/document/?layout=summary').data['statement']
        self.assertEqual((st['whole_stay_total'], st['paid_so_far'], st['balance']), ('1815.00', '120.00', '1695.00'))

    def test_after_the_discharge_bill_later_usage_goes_on_a_topup_bill(self):
        self._two_days_of_care()
        final_id = self.ph.post(f'/api/pharmacist/stay-bills/stays/{self.w.cons.pk}/generate-final/').data['bill']['bill_id']
        self.ph.post(f'/api/pharmacist/stay-bills/{final_id}/issue/')
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 12, 9, 0)):
            line = self.proc_done(ist(2026, 3, 12, 8, 30))
        self.assertEqual(line.bill.bill_kind, 'TOPUP')
        self.assertEqual(PharmacyBill.objects.get(pk=final_id).total_amount, D('240.00'))       # the care before discharge is on it
        self.assertNotEqual(line.bill_id, final_id)                                              # the late line is NOT
        self.assertEqual(self.ph.post(f'/api/pharmacist/stay-bills/stays/{self.w.cons.pk}/generate-final/').status_code, 409)

    def test_a_day_bill_with_a_discount_is_not_merged_it_is_issued_on_its_own(self):
        self._two_days_of_care()
        first = self.interim().order_by('bill_id').first()
        PharmacyBill.objects.filter(pk=first.pk).update(discount_amount=D('10.00'))
        final_id = self.ph.post(f'/api/pharmacist/stay-bills/stays/{self.w.cons.pk}/generate-final/').data['bill']['bill_id']
        self.assertEqual(self.ph.post(f'/api/pharmacist/stay-bills/{final_id}/issue/').status_code, 200)
        first.refresh_from_db()
        self.assertEqual(first.bill_status, 'COMPLETED')                                         # the discount is kept: not merged
        self.assertEqual(PharmacyBillProcedureItem.objects.filter(bill=first).count() > 0, True)
        st = self.ph.get(f'/api/pharmacist/stay-bills/{final_id}/document/?layout=summary').data['statement']
        self.assertEqual([b['bill_number'] for b in st['earlier_bills']], [first.bill_number])
        self.assertEqual(sum(D(b['total']) for b in st['earlier_bills']) + D(st['this_bill']), D(st['whole_stay_total']))   # counted once

    def test_the_draft_preview_equals_the_issued_bill(self):
        self._two_days_of_care()
        self._held()
        final_id = self.ph.post(f'/api/pharmacist/stay-bills/stays/{self.w.cons.pk}/generate-final/').data['bill']['bill_id']
        url = f'/api/pharmacist/stay-bills/{final_id}/document/?layout=detailed'
        before = self.ph.get(url).data
        self.ph.post(f'/api/pharmacist/stay-bills/{final_id}/issue/')
        after = self.ph.get(url).data
        self.assertEqual(before['totals'], after['totals'])
        self.assertEqual([(x['key'], x['total']) for x in before['sections']], [(x['key'], x['total']) for x in after['sections']])

    def test_only_the_discharge_bill_is_left_to_collect(self):
        self._two_days_of_care()
        self._held()
        final_id = self.ph.post(f'/api/pharmacist/stay-bills/stays/{self.w.cons.pk}/generate-final/').data['bill']['bill_id']
        self.ph.post(f'/api/pharmacist/stay-bills/{final_id}/issue/')
        live = list(sb.account_bills(self.w.cons.pk))
        self.assertEqual([b.bill_kind for b in live], ['FINAL'])
        self.assertEqual(sb.account_summary(self.w.cons)['balance'], D('1815.00'))

    def test_service_lines_are_snapshots_and_locked_for_the_nurse(self):
        self._held()
        final_id = self.ph.post(f'/api/pharmacist/stay-bills/stays/{self.w.cons.pk}/generate-final/').data['bill']['bill_id']
        self.ph.post(f'/api/pharmacist/stay-bills/{final_id}/issue/')
        visit = DoctorVisitLog.objects.get()
        self.assertEqual(visit.billed_ref, final_id)
        r = self.nur.post(f'/api/nurse/service-charges/visit/{visit.pk}/void/', {'reason': 'oops'}, format='json')
        self.assertEqual(r.status_code, 409)

    def test_lab_section_follows_the_branch_lab_operator(self):
        """Stage 8 (D53): the Lab section exists only where the hospital runs the lab; a third-party-lab branch never shows it."""
        from administration.models import HospitalSettings
        self._held()
        final_id = self.ph.post(f'/api/pharmacist/stay-bills/stays/{self.w.cons.pk}/generate-final/').data['bill']['bill_id']
        url = f'/api/pharmacist/stay-bills/{final_id}/document/?layout=summary'
        HospitalSettings.objects.update_or_create(branch=self.w.branch, defaults={'lab_operator': 'THIRD_PARTY'})
        self.assertNotIn('LAB', [s['key'] for s in self.ph.get(url).data['sections']])
        HospitalSettings.objects.update_or_create(branch=self.w.branch, defaults={'lab_operator': 'HOSPITAL'})
        self.assertIn('LAB', [s['key'] for s in self.ph.get(url).data['sections']])
        # a provider that returns lines still works for a hospital-run branch (the 6A contract is unchanged)
        sb.register_section_provider('lab', lambda c: [{'section': 'LAB', 'description': 'CBC', 'quantity': D('1'), 'unit_price': D('50.00'),
                                                        'gst_percentage': D('0'), 'line_date': ist(2026, 3, 11).date(),
                                                        'source_kind': 'LAB', 'source_id': 1}], None, enabled=True)
        try:
            self.assertIn('LAB', [s['key'] for s in self.ph.get(url).data['sections']])
        finally:
            sb.register_section_provider('lab', sb._lab_fetch, sb._lab_mark, enabled=True)


class DocumentMathTests(StayBillBase):
    def test_detailed_and_summary_numbers_match_and_gst_adds_up_to_the_paisa(self):
        """Three awkward GST lines: per-line rounding would disagree with the bill by a paisa; the document must not."""
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 10, 14, 0)):
            line = self.proc_done(ist(2026, 3, 10, 13, 0), gst='5')
            for i in range(2):
                self.proc_done(ist(2026, 3, 10, 13, 10 + i))
        PharmacyBillProcedureItem.objects.filter(bill=line.bill).update(unit_charge=D('10.10'), item_total=D('10.10'))
        _recalculate_bill_totals(line.bill)
        self.job(ist(2026, 3, 11, 0, 5))
        bill = PharmacyBill.objects.get(pk=line.bill_id)
        det = self.ph.get(f'/api/pharmacist/stay-bills/{bill.pk}/document/?layout=detailed').data
        summ = self.ph.get(f'/api/pharmacist/stay-bills/{bill.pk}/document/?layout=summary').data
        self.assertEqual(det['totals'], summ['totals'])
        self.assertEqual(summ['totals']['grand_total'], str(bill.total_amount))
        self.assertEqual(summ['totals']['gst'], str(bill.gst_amount))
        self.assertEqual(sum(D(s['gst']) for s in summ['sections']), bill.gst_amount)
        for fmt_doc in (det, summ):
            self.assertEqual(sum(D(s['total']) for s in fmt_doc['sections']) - D(fmt_doc['totals']['discount']), D(fmt_doc['totals']['grand_total']))
        # detailed: every line is listed and its amounts add up to the section amount
        proc = [s for s in det['sections'] if s['key'] == 'PROCEDURES'][0]
        self.assertEqual(len(proc['lines']), 3)
        self.assertEqual(sum(D(l['amount']) for l in proc['lines']), D(proc['amount']))
        self.assertNotIn('lines', [s for s in summ['sections'] if s['key'] == 'PROCEDURES'][0])

    def test_largest_remainder_split_is_exact(self):
        out = sb._split_gst({'A': D('0.505'), 'B': D('0.505'), 'C': D('0.505')}, D('1.52'))
        self.assertEqual(sum(out.values()), D('1.52'))
        out = sb._split_gst({'A': D('2.00'), 'B': D('0')}, D('2.00'))
        self.assertEqual((out['A'], out['B']), (D('2.00'), D('0.00')))

    def test_late_entry_is_tagged_in_both_formats_and_mixed_sections_are_separate(self):
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 10, 14, 0)):
            self.proc_done(ist(2026, 3, 10, 13, 0))
        self.job(ist(2026, 3, 11, 0, 5))
        self.ph.post(f'/api/pharmacist/stay-bills/{self.interim().get().pk}/issue/')
        with mock.patch('django.utils.timezone.now', return_value=ist(2026, 3, 11, 9, 0)):
            self.tablet_done(ist(2026, 3, 10, 22, 0))
            self.proc_done(ist(2026, 3, 11, 8, 0))
        today_bill = self.interim().last()
        det = self.ph.get(f'/api/pharmacist/stay-bills/{today_bill.pk}/document/?layout=detailed').data
        summ = self.ph.get(f'/api/pharmacist/stay-bills/{today_bill.pk}/document/?layout=summary').data
        self.assertEqual(det['late_entry_count'], 1)
        meds = [s for s in det['sections'] if s['key'] == 'MEDICINES'][0]
        self.assertTrue(meds['lines'][0]['late_entry'])
        self.assertEqual(meds['lines'][0]['late_for_date'], '2026-03-10')
        self.assertEqual([s['key'] for s in summ['sections']], ['MEDICINES', 'PROCEDURES'])

    def test_document_carries_no_internal_only_data(self):
        """R15: change-due / amount-received style fields never appear in a printable document."""
        line = self.proc_done(timezone.now())
        doc = self.ph.get(f'/api/pharmacist/stay-bills/{line.bill_id}/document/?layout=detailed').data
        text = str(doc).lower()
        for word in ('change_due', 'amount_received', 'return to patient', 'changedue'):
            self.assertNotIn(word, text)

    def test_bad_format_is_rejected(self):
        line = self.proc_done(timezone.now())
        self.assertEqual(self.ph.get(f'/api/pharmacist/stay-bills/{line.bill_id}/document/?layout=xml').status_code, 400)


# ───────────────────────── access, scoping, OP, legacy ─────────────────────────

class AccessTests(StayBillBase):
    def test_reception_reads_and_bills_but_the_nurse_cannot_read_or_bill(self):
        line = self.proc_done(timezone.now())
        self.assertEqual(self.rec.get(f'/api/reception/stay-bills/{line.bill_id}/document/?layout=summary').status_code, 200)
        self.assertEqual(self.rec.get('/api/reception/stay-bills/stays/').status_code, 200)
        self.assertEqual(self.nur.get(f'/api/pharmacist/stay-bills/{line.bill_id}/document/').status_code, 403)
        self.assertEqual(self.nur.get('/api/reception/stay-bills/stays/').status_code, 403)
        self.assertEqual(self.nur.post(f'/api/pharmacist/stay-bills/stays/{self.w.cons.pk}/generate-final/').status_code, 403)
        self.assertEqual(self.rec.post(f'/api/pharmacist/stay-bills/stays/{self.w.cons.pk}/generate-final/').status_code, 201)     # reception bills the discharge

    def test_other_branch_cannot_see_the_bill(self):
        line = self.proc_done(timezone.now())
        from clinical.test_support import make_branch
        other_branch = make_branch('KOL')
        other_pharm, _ = make_staff(other_branch, 'Pharmacist')
        r = client(other_pharm).get(f'/api/pharmacist/stay-bills/{line.bill_id}/document/')
        self.assertEqual(r.status_code, 404)
        self.assertEqual(client(other_pharm).get(f'/api/pharmacist/stay-bills/stays/{self.w.cons.pk}/').status_code, 404)


class OpAndLegacyTests(Base):
    """OP consultations (no stay) and the switch-off / legacy behaviour."""

    def setUp(self):
        super().setUp()
        self.ph = client(self.w.pharm)

    def _op_world(self):
        from doctor.stay_test_support import make_consultation, make_patient
        patient = make_patient(self.w.branch, 'Op')
        cons = make_consultation(patient, self.w.doc_user, self.w.doc, self.w.branch)
        return cons

    @override_settings(NURSE_ADMINISTRATION_BILLING_ENABLED=True, STAY_DAILY_BILLING_ENABLED=True, OP_NURSE_CHARGES_ON_PHARMACY_BILL=False)
    def test_op_charges_live_on_an_op_treatment_bill_and_topup_after_issue(self):
        cons = self._op_world()
        with transaction.atomic():
            a = bedside.resolve_treatment_bill(cons.pk, self.w.nurse)
            b = bedside.resolve_treatment_bill(cons.pk, self.w.nurse)
        self.assertEqual((a.bill_kind, a.pk), ('OP_TREATMENT', b.pk))
        self.assertIsNone(a.stay_id)
        PharmacyBillProcedureItem(bill=a, procedure=self.w.proc, quantity=1, unit_charge=D('100'), given_at=timezone.now()).save()
        _recalculate_bill_totals(a)
        r = self.ph.post(f'/api/pharmacist/stay-bills/{a.pk}/issue/')
        self.assertEqual(r.status_code, 200, r.data)
        with transaction.atomic():
            c = bedside.resolve_treatment_bill(cons.pk, self.w.nurse)
        self.assertEqual((c.bill_kind, c.topup_of_id), ('TOPUP', a.pk))
        doc = self.ph.get(f'/api/pharmacist/stay-bills/{a.pk}/document/?layout=summary').data
        self.assertEqual((doc['bill']['title'], doc['totals']['grand_total']), ('Treatment Bill', '100.00'))
        self.assertIsNone(doc['stay'])

    @override_settings(NURSE_ADMINISTRATION_BILLING_ENABLED=True, STAY_DAILY_BILLING_ENABLED=False)
    def test_switch_off_keeps_the_stage_4_treatment_bill(self):
        with transaction.atomic():
            bill = bedside.resolve_treatment_bill(self.w.cons.pk, self.w.nurse)
        self.assertEqual(bill.bill_kind, 'TREATMENT')
        self.assertTrue(bill.bill_number.split('-')[1] == 'TRT')

    @override_settings(NURSE_ADMINISTRATION_BILLING_ENABLED=True, STAY_DAILY_BILLING_ENABLED=True)
    def test_a_stay_already_on_the_old_process_finishes_on_it(self):
        with override_settings(STAY_DAILY_BILLING_ENABLED=False):
            with transaction.atomic():
                old = bedside.resolve_treatment_bill(self.w.cons.pk, self.w.nurse)
        with transaction.atomic():
            again = bedside.resolve_treatment_bill(self.w.cons.pk, self.w.nurse)
        self.assertEqual((old.bill_kind, again.pk), ('TREATMENT', old.pk))

    @override_settings(NURSE_ADMINISTRATION_BILLING_ENABLED=True, STAY_DAILY_BILLING_ENABLED=True)
    def test_observation_converted_to_ip_keeps_one_account_and_one_bill_per_day(self):
        from doctor.services import stay_engine
        from doctor.stay_test_support import make_consultation, make_patient
        patient = make_patient(self.w.branch, 'Obs')
        cons = make_consultation(patient, self.w.doc_user, self.w.doc, self.w.branch)
        obs = stay_engine.start_observation(cons.pk, self.w.doc_user, 'watch', 'Bed 5')
        with transaction.atomic():
            a = bedside.resolve_treatment_bill(cons.pk, self.w.nurse)
        new_stay = stay_engine.convert_to_ip(obs.pk, self.w.doc_user, 'worse')
        with transaction.atomic():
            b = bedside.resolve_treatment_bill(cons.pk, self.w.nurse)
        self.assertEqual(a.pk, b.pk)                                        # same day, same bill across the conversion
        acc = StayAccount.objects.get(consultation=cons)                    # one account, pointing at the latest stay
        self.assertEqual(StayAccount.objects.filter(consultation=cons).count(), 1)
        self.assertEqual(acc.stay_id, getattr(new_stay, 'stay_id', getattr(new_stay, 'pk', None)))
