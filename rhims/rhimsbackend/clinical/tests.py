"""Stage 2 tests — orders, tasks, vitals, notes. Nothing here may touch stock or bills."""
import json
from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from administration.models import AuditLog, HospitalSettings
from clinical import services
from clinical.availability import medicine_availability
from clinical.models import (
    BackdateApproval, Order, OrderFrequency as F, OrderKind, OrderStatus, ProgressNote, Task,
    TaskCompletion, TaskStatus, VitalsReading,
)
from clinical.services import ClinicalError
from clinical.test_support import (
    World, add_batch, make_branch, make_consultation, make_doctor, make_lab_test, make_medicine,
    make_patient, make_staff,
)
from pharmacist.models import MedicineBatch, PharmacyBill

ALL_CHECKS = {k: True for k in ('patient', 'medicine', 'dose', 'route', 'time')}
MONEY_WORDS = ('price', 'mrp', 'mop', 'cost', 'fee', 'amount', 'charge', 'total', 'balance', 'gst', 'bill')   # 'resp_rate' is respiratory rate, not money


def client(user):
    c = APIClient()
    c.force_authenticate(user)
    return c


def keys(o):
    if isinstance(o, dict):
        for k, v in o.items():
            yield k
            yield from keys(v)
    elif isinstance(o, list):
        for i in o:
            yield from keys(i)


class Base(TestCase):
    def setUp(self):
        self.w = World()
        self.doc = client(self.w.doc_user)
        self.nur = client(self.w.nurse)

    def med_order(self, **over):
        body = {'consultation': self.w.cons.pk, 'kind': 'MEDICINE', 'medicine': self.w.med.pk,
                'dose_quantity': '1', 'frequency': 'STAT'}
        body.update(over)
        r = self.doc.post('/api/clinical/orders/', body, format='json')
        self.assertIn(r.status_code, (200, 201), r.data)
        return r

    def first_task(self, order_id):
        return Task.objects.filter(order_id=order_id).order_by('due_at').first()

    def complete(self, task_id, outcome='DONE', **body):
        return self.nur.post(f'/api/nurse/tasks/{task_id}/complete/', {'outcome': outcome, 'checks': ALL_CHECKS, **body}, format='json')


# ───────────────────────── schedule generation ─────────────────────────

class ScheduleTests(TestCase):
    def setUp(self):
        self.w = World()
        self.t0 = timezone.now().replace(minute=0, second=0, microsecond=0)

    def order(self, freq, **kw):
        o = Order.objects.create(branch=self.w.branch, consultation=self.w.cons, kind=OrderKind.VITALS,   # (Task 5: INSTRUCTION orders no longer create tasks)
                                 title='x', details='x', frequency=freq, start_at=self.t0,
                                 is_prn=(freq == F.SOS), ordered_by=self.w.doc_user, **kw)
        services.generate_tasks(o, now=self.t0)
        return o

    def test_counts_inside_24h_horizon(self):
        # inclusive of the 24h boundary: 0h, step, … , 24h
        expect = {F.STAT: 1, F.ONCE: 1, F.Q1H: 25, F.Q4H: 7, F.Q6H: 5, F.Q8H: 4, F.Q12H: 3,
                  F.OD: 2, F.BD: 3, F.TDS: 4, F.QID: 5}
        for freq, n in expect.items():
            self.assertEqual(self.order(freq).tasks.count(), n, freq)

    def test_hs_is_nightly_at_21(self):
        times = [timezone.localtime(t.due_at) for t in self.order(F.HS).tasks.all()]
        self.assertTrue(times and all(t.hour == 21 and t.minute == 0 for t in times))

    def test_prn_has_no_scheduled_tasks(self):
        self.assertEqual(self.order(F.SOS).tasks.count(), 0)

    def test_generation_is_idempotent(self):
        o = self.order(F.Q8H)
        self.assertEqual(services.generate_tasks(o, now=self.t0), 0)
        self.assertEqual(o.tasks.count(), 4)

    def test_nightly_extension_and_catch_up(self):
        o = self.order(F.Q8H)
        self.assertEqual(services.extend_all_tasks(now=self.t0 + timedelta(hours=24)), 3)
        self.assertEqual(services.extend_all_tasks(now=self.t0 + timedelta(hours=24)), 0)       # idempotent
        # job missed two days: everything in between is created, nothing duplicated
        services.extend_all_tasks(now=self.t0 + timedelta(hours=96))
        self.assertEqual(o.tasks.count(), len({t.due_at for t in o.tasks.all()}))
        self.assertEqual(o.tasks.order_by('-due_at').first().due_at, self.t0 + timedelta(hours=120))

    def test_single_shot_not_extended(self):
        o = self.order(F.STAT)
        services.extend_all_tasks(now=self.t0 + timedelta(hours=48))
        self.assertEqual(o.tasks.count(), 1)

    def test_management_command_runs(self):
        self.order(F.Q8H)
        call_command('extend_order_tasks')


class StopEditTests(Base):
    def test_stop_cancels_future_pending_only(self):
        oid = self.med_order(frequency='Q6H', start_at=(timezone.now() - timedelta(hours=7)).isoformat()).data['order_id']
        past = Task.objects.filter(order_id=oid, due_at__lt=timezone.now()).count()
        r = self.doc.post(f'/api/clinical/orders/{oid}/stop/', {'reason': 'course done'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['status'], 'STOPPED')
        self.assertEqual(Task.objects.filter(order_id=oid, status=TaskStatus.CANCELLED, due_at__gt=timezone.now()).count() > 0, True)
        self.assertEqual(Task.objects.filter(order_id=oid, status=TaskStatus.PENDING).count(), past)   # overdue ones stay for resolution
        self.assertEqual(self.doc.post(f'/api/clinical/orders/{oid}/stop/', {}, format='json').status_code, 400)

    def test_overdue_task_of_stopped_order_can_still_be_resolved(self):
        oid = self.med_order(frequency='Q6H', start_at=(timezone.now() - timedelta(hours=7)).isoformat()).data['order_id']
        self.doc.post(f'/api/clinical/orders/{oid}/stop/', {}, format='json')
        t = Task.objects.filter(order_id=oid, status=TaskStatus.PENDING).first()
        self.assertEqual(self.complete(t.pk, 'MISSED', note='patient off ward').status_code, 200)

    def test_stopped_order_not_extended(self):
        oid = self.med_order(frequency='Q8H').data['order_id']
        self.doc.post(f'/api/clinical/orders/{oid}/stop/', {}, format='json')
        before = Task.objects.filter(order_id=oid).count()
        services.extend_all_tasks(now=timezone.now() + timedelta(hours=30))
        self.assertEqual(Task.objects.filter(order_id=oid).count(), before)

    def test_edit_regenerates_future_tasks(self):
        oid = self.med_order(frequency='Q8H').data['order_id']
        r = self.doc.patch(f'/api/clinical/orders/{oid}/', {'frequency': 'Q6H', 'dose_quantity': '2'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['frequency'], 'Q6H')
        # the first task is the original (already due) slot; the new 6-hourly schedule runs from the edit onwards
        pending = list(Task.objects.filter(order_id=oid, status=TaskStatus.PENDING).order_by('due_at'))[1:]
        self.assertGreaterEqual(len(pending), 4)
        gaps = {(b.due_at - a.due_at) for a, b in zip(pending, pending[1:])}
        self.assertEqual(gaps, {timedelta(hours=6)})
        self.assertTrue(AuditLog.objects.filter(module='Clinical', description__contains='before=').exists())

    def test_cannot_edit_stopped_order(self):
        oid = self.med_order().data['order_id']
        self.doc.post(f'/api/clinical/orders/{oid}/stop/', {}, format='json')
        self.assertEqual(self.doc.patch(f'/api/clinical/orders/{oid}/', {'details': 'x'}, format='json').status_code, 400)


# ───────────────────────── who may do what ─────────────────────────

class NurseRuleTests(Base):
    def test_nurse_cannot_create_any_doctor_order(self):
        for kind, extra in (('MEDICINE', {'medicine': self.w.med.pk, 'dose_quantity': '1'}),
                            ('PROCEDURE', {'procedure': self.w.proc.pk}), ('INSTRUCTION', {'details': 'rest'})):
            r = self.nur.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': kind, **extra}, format='json')
            self.assertEqual(r.status_code, 403, kind)
        self.assertEqual(Order.objects.count(), 0)

    def test_nurse_cannot_stop_edit_or_acknowledge(self):
        oid = self.med_order().data['order_id']
        for method, url in (('post', f'/api/clinical/orders/{oid}/stop/'), ('post', f'/api/clinical/orders/{oid}/acknowledge/')):
            self.assertEqual(getattr(self.nur, method)(url, {}, format='json').status_code, 403)
        self.assertEqual(self.nur.patch(f'/api/clinical/orders/{oid}/', {'details': 'x'}, format='json').status_code, 403)

    def test_doctor_cannot_complete_tasks(self):
        tid = self.first_task(self.med_order().data['order_id']).pk
        r = self.doc.post(f'/api/nurse/tasks/{tid}/complete/', {'outcome': 'DONE'}, format='json')
        self.assertEqual(r.status_code, 403)

    def test_only_ordered_doses_can_be_given(self):
        # a non-PRN order cannot be given on demand
        oid = self.med_order(frequency='Q6H').data['order_id']
        r = self.nur.post(f'/api/nurse/orders/{oid}/give-prn/', {'checks': ALL_CHECKS}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data['code'], 'not_prn')
        # a medicine with no order at all has no endpoint and no task: nothing to give
        self.assertEqual(Task.objects.filter(order__medicine=make_medicine(self.w.branch, 'Other')).count(), 0)

    def test_prn_given_on_demand_against_active_order_only(self):
        oid = self.med_order(frequency='SOS', prn_reason='FEVER').data['order_id']
        self.assertEqual(Task.objects.filter(order_id=oid).count(), 0)
        r = self.nur.post(f'/api/nurse/orders/{oid}/give-prn/', {'note': 'temp 39', 'checks': ALL_CHECKS}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['status'], 'DONE')
        self.doc.post(f'/api/clinical/orders/{oid}/stop/', {}, format='json')
        self.assertEqual(self.nur.post(f'/api/nurse/orders/{oid}/give-prn/', {'checks': ALL_CHECKS}, format='json').status_code, 400)

    def test_prn_needs_a_reason(self):
        r = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'MEDICINE',
                                                    'medicine': self.w.med.pk, 'dose_quantity': '1', 'frequency': 'SOS'}, format='json')
        self.assertEqual(r.status_code, 400)

    def test_no_free_text_medicine(self):
        r = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'MEDICINE',
                                                    'medicine': 999999, 'dose_quantity': '1'}, format='json')
        self.assertEqual(r.status_code, 400)

    def test_medicine_from_another_branch_rejected(self):
        b2 = make_branch('KOL')
        foreign = make_medicine(b2, 'Foreign')
        r = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'MEDICINE',
                                                    'medicine': foreign.pk, 'dose_quantity': '1'}, format='json')
        self.assertEqual(r.status_code, 400)

    def test_nurse_added_procedure_flagged_and_acknowledgeable(self):
        r = self.nur.post('/api/nurse/orders/procedure/', {'consultation': self.w.cons.pk, 'procedure': self.w.proc.pk,
                                                           'details': 'emergency dressing'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertTrue(r.data['is_nurse_added'] and r.data['needs_acknowledgement'])
        oid = r.data['order_id']
        self.assertEqual(Task.objects.filter(order_id=oid, status=TaskStatus.PENDING).count(), 1)      # ready to mark Done
        pending = self.doc.get('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'needs_ack': 1}).data['results']
        self.assertEqual([o['order_id'] for o in pending], [oid])
        a = self.doc.post(f'/api/clinical/orders/{oid}/acknowledge/', {}, format='json')
        self.assertEqual(a.status_code, 200, a.data)
        self.assertFalse(a.data['needs_acknowledgement'])
        self.assertEqual(self.doc.post(f'/api/clinical/orders/{oid}/acknowledge/', {}, format='json').status_code, 400)

    def test_acknowledging_a_doctor_order_is_rejected(self):
        oid = self.med_order().data['order_id']
        self.assertEqual(self.doc.post(f'/api/clinical/orders/{oid}/acknowledge/', {}, format='json').status_code, 400)

    def test_acknowledgement_does_not_block_completion(self):
        oid = self.nur.post('/api/nurse/orders/procedure/', {'consultation': self.w.cons.pk, 'procedure': self.w.proc.pk}, format='json').data['order_id']
        self.assertEqual(self.complete(self.first_task(oid).pk).status_code, 200)

    def test_nurse_procedure_uses_catalog_only(self):
        r = self.nur.post('/api/nurse/orders/procedure/', {'consultation': self.w.cons.pk, 'procedure': 999999}, format='json')
        self.assertEqual(r.status_code, 400)

    def test_procedure_catalog_from_nurse_has_no_prices(self):
        r = self.nur.get('/api/nurse/procedures/')
        self.assertEqual([p['name'] for p in r.data['results']], ['Dressing'])
        self.assertEqual([k for k in keys(r.data) if any(w in k.lower() for w in MONEY_WORDS)], [])


# ───────────────────────── completing tasks ─────────────────────────

class CompletionTests(Base):
    def test_done_records_nurse_and_time(self):
        t = self.first_task(self.med_order().data['order_id'])
        r = self.complete(t.pk, note='given with water')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['status'], 'DONE')
        c = TaskCompletion.objects.get(task=t)
        self.assertEqual(c.done_by, self.w.nurse)
        self.assertTrue(AuditLog.objects.filter(module='Clinical', description__contains=f'Task #{t.pk} DONE').exists())

    def test_reason_required_for_held_missed_refused(self):
        for outcome in ('HELD', 'MISSED', 'REFUSED'):
            t = self.first_task(self.med_order().data['order_id'])
            r = self.complete(t.pk, outcome)
            self.assertEqual(r.status_code, 400, outcome)
            self.assertEqual(r.data['code'], 'reason_required')
            self.assertEqual(self.complete(t.pk, outcome, note='because').status_code, 200)
            t.refresh_from_db()
            self.assertEqual(t.status, outcome)

    def test_cannot_complete_twice(self):
        t = self.first_task(self.med_order().data['order_id'])
        self.complete(t.pk)
        r = self.complete(t.pk)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(TaskCompletion.objects.filter(task=t).count(), 1)

    def test_idempotency_key_prevents_double_submit(self):
        t = self.first_task(self.med_order().data['order_id'])
        a = self.complete(t.pk, client_key='abc-123')
        b = self.complete(t.pk, client_key='abc-123')
        self.assertEqual((a.status_code, b.status_code), (200, 200))
        self.assertEqual(TaskCompletion.objects.count(), 1)

    def test_idempotent_order_create(self):
        a = self.med_order(client_key='ord-1')
        b = self.med_order(client_key='ord-1')
        self.assertEqual((a.status_code, b.status_code), (201, 200))
        self.assertEqual(Order.objects.count(), 1)

    def test_late_entry_within_limit(self):
        t = self.first_task(self.med_order().data['order_id'])
        when = timezone.now() - timedelta(hours=3)
        r = self.complete(t.pk, done_at=when.isoformat())
        self.assertEqual(r.status_code, 200, r.data)
        c = TaskCompletion.objects.get(task=t)
        self.assertEqual(c.done_at, when)
        self.assertFalse(c.was_backdated)

    def test_future_time_rejected(self):
        t = self.first_task(self.med_order().data['order_id'])
        r = self.complete(t.pk, done_at=(timezone.now() + timedelta(hours=2)).isoformat())
        self.assertEqual(r.status_code, 400)

    def test_backdate_beyond_limit_needs_approval(self):
        t = self.first_task(self.med_order().data['order_id'])
        when = timezone.now() - timedelta(hours=20)
        r = self.complete(t.pk, done_at=when.isoformat())
        self.assertEqual((r.status_code, r.data['code']), (400, 'backdate_approval_required'))

        req = self.nur.post('/api/nurse/backdate-requests/', {'task': t.pk, 'done_at': when.isoformat(), 'outcome': 'DONE',
                                                              'reason': 'forgot to chart after emergency'}, format='json')
        self.assertEqual(req.status_code, 201, req.data)
        aid = req.data['approval_id']
        # not approved yet
        self.assertEqual(self.complete(t.pk, done_at=when.isoformat(), approval_id=aid).status_code, 400)
        # a nurse cannot approve; a pharmacist can
        self.assertEqual(self.nur.post(f'/api/clinical/backdate-requests/{aid}/decide/', {'decision': 'approve'}, format='json').status_code, 403)
        ph = client(self.w.pharm)
        self.assertEqual(len(ph.get('/api/clinical/backdate-requests/').data['results']), 1)
        self.assertEqual(ph.post(f'/api/clinical/backdate-requests/{aid}/decide/', {'decision': 'approve', 'note': 'ok'}, format='json').status_code, 200)
        r = self.complete(t.pk, done_at=when.isoformat(), approval_id=aid)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(TaskCompletion.objects.get(task=t).was_backdated)
        self.assertEqual(BackdateApproval.objects.get(pk=aid).status, 'USED')
        self.assertTrue(AuditLog.objects.filter(module='Clinical', description__contains='BACKDATED').exists())

    def test_backdate_approval_cannot_be_reused_or_borrowed(self):
        t = self.first_task(self.med_order().data['order_id'])
        when = timezone.now() - timedelta(hours=20)
        aid = self.nur.post('/api/nurse/backdate-requests/', {'task': t.pk, 'done_at': when.isoformat(), 'reason': 'r'}, format='json').data['approval_id']
        client(self.w.manager).post(f'/api/clinical/backdate-requests/{aid}/decide/', {'decision': 'approve'}, format='json')
        other = client(self.w.nurse2).post(f'/api/nurse/tasks/{t.pk}/complete/', {'outcome': 'DONE', 'done_at': when.isoformat(), 'approval_id': aid}, format='json')
        self.assertEqual(other.status_code, 400)

    def test_rejected_backdate_stays_blocked(self):
        t = self.first_task(self.med_order().data['order_id'])
        when = timezone.now() - timedelta(hours=20)
        aid = self.nur.post('/api/nurse/backdate-requests/', {'task': t.pk, 'done_at': when.isoformat(), 'reason': 'r'}, format='json').data['approval_id']
        client(self.w.pharm).post(f'/api/clinical/backdate-requests/{aid}/decide/', {'decision': 'reject'}, format='json')
        self.assertEqual(self.complete(t.pk, done_at=when.isoformat(), approval_id=aid).status_code, 400)

    def test_undo_own_entry(self):
        t = self.first_task(self.med_order(frequency='Q6H').data['order_id'])
        cid = TaskCompletion.objects.get(pk=self.complete(t.pk).data['completion']['completion_id']).pk
        self.assertEqual(self.nur.post(f'/api/nurse/completions/{cid}/undo/', {}, format='json').status_code, 400)    # reason required
        r = self.nur.post(f'/api/nurse/completions/{cid}/undo/', {'reason': 'wrong patient bed'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        t.refresh_from_db()
        c = TaskCompletion.objects.get(pk=cid)
        self.assertEqual(t.status, TaskStatus.PENDING)
        self.assertTrue(c.voided and c.void_reason and c.voided_by == self.w.nurse)      # row kept, never deleted
        self.assertEqual(self.complete(t.pk).status_code, 200)                            # can be re-done
        self.assertEqual(TaskCompletion.objects.filter(task=t).count(), 2)

    def test_cannot_undo_someone_elses_entry(self):
        t = self.first_task(self.med_order().data['order_id'])
        cid = self.complete(t.pk).data['completion']['completion_id']
        r = client(self.w.nurse2).post(f'/api/nurse/completions/{cid}/undo/', {'reason': 'x'}, format='json')
        self.assertEqual(r.status_code, 403)

    def test_undo_of_prn_dose_cancels_its_task(self):
        oid = self.med_order(frequency='SOS', prn_reason='PAIN').data['order_id']
        d = self.nur.post(f'/api/nurse/orders/{oid}/give-prn/', {'checks': ALL_CHECKS}, format='json').data
        self.nur.post(f'/api/nurse/completions/{d["completion"]["completion_id"]}/undo/', {'reason': 'mis-tap'}, format='json')
        self.assertEqual(Task.objects.get(pk=d['task_id']).status, TaskStatus.CANCELLED)

    def test_locked_entry_cannot_be_undone(self):
        t = self.first_task(self.med_order().data['order_id'])
        cid = self.complete(t.pk).data['completion']['completion_id']
        with mock.patch('clinical.services.is_completion_locked', return_value=True):
            r = self.nur.post(f'/api/nurse/completions/{cid}/undo/', {'reason': 'x'}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (409, 'locked'))

    def test_completion_lock_check_defaults_to_unlocked(self):
        t = self.first_task(self.med_order().data['order_id'])
        self.complete(t.pk)
        self.assertFalse(services.is_completion_locked(TaskCompletion.objects.get(task=t)))

    def test_hook_called_once_per_completion(self):
        t = self.first_task(self.med_order().data['order_id'])
        with mock.patch('clinical.services.on_task_completed') as hook:
            self.complete(t.pk)
            self.complete(t.pk, client_key='k')       # second attempt is rejected (already done)
        self.assertEqual(hook.call_count, 1)

    def test_closed_consultation_blocks_everything(self):
        t = self.first_task(self.med_order().data['order_id'])
        type(self.w.cons).objects.filter(pk=self.w.cons.pk).update(status='COMPLETED')
        self.assertEqual(self.complete(t.pk).status_code, 400)
        r = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'INSTRUCTION', 'details': 'x'}, format='json')
        self.assertEqual(r.status_code, 400)


# ───────────────────────── stock, billing: untouched ─────────────────────────

class NothingTouchedTests(Base):
    def test_end_to_end_without_touching_stock_or_bills(self):
        oid = self.med_order(dose_quantity='2', frequency='Q8H').data['order_id']
        t = self.first_task(oid)
        self.assertEqual(self.complete(t.pk).status_code, 200)
        chart = self.doc.get(f'/api/clinical/consultations/{self.w.cons.pk}/chart/').data
        self.assertEqual([x['status'] for x in chart['tasks'] if x['task_id'] == t.pk], ['DONE'])
        self.w.batch.refresh_from_db()
        self.assertEqual((self.w.batch.quantity, self.w.batch.allocated_quantity), (100, 0))
        self.assertEqual(PharmacyBill.objects.count(), 0)

    def test_billing_flag_defaults_off(self):
        # Production default is ON (settings.py); the test run defaults OFF so pre-billing tests stay valid.
        from django.conf import settings
        self.assertFalse(settings.NURSE_ADMINISTRATION_BILLING_ENABLED)
        self.assertIsNone(services.on_task_completed(mock.Mock()))


# ───────────────────────── availability (D16/D37) ─────────────────────────

class AvailabilityTests(Base):
    def test_helper_counts_only_unreserved_approved_unexpired_stock(self):
        m = make_medicine(self.w.branch, 'Amox')
        add_batch(m, 50, allocated=20)
        add_batch(m, 30, days_to_expiry=-1)                  # expired
        add_batch(m, 40, status='PENDING_APPROVAL')           # not approved
        add_batch(m, 25, status='REJECTED')
        self.assertEqual(medicine_availability([m.pk])[m.pk], {'available_quantity': 30, 'out_of_stock': False})

    def test_fully_reserved_stock_is_out_of_stock(self):
        m = make_medicine(self.w.branch, 'Reserved')
        add_batch(m, 10, allocated=10)
        self.assertTrue(medicine_availability([m.pk])[m.pk]['out_of_stock'])

    def test_doctor_is_warned_but_not_blocked(self):
        m = make_medicine(self.w.branch, 'Empty')
        r = self.med_order(medicine=m.pk)
        self.assertEqual(r.status_code, 201)
        self.assertIn('out_of_stock', r.data['warnings'])

    def test_nurse_cannot_give_out_of_stock_medicine(self):
        m = make_medicine(self.w.branch, 'Empty')
        t = self.first_task(self.med_order(medicine=m.pk).data['order_id'])
        r = self.complete(t.pk)
        self.assertEqual((r.status_code, r.data['code']), (409, 'out_of_stock'))
        t.refresh_from_db()
        self.assertEqual(t.status, TaskStatus.PENDING)
        # hold/miss/refuse still allowed — nothing is being given
        self.assertEqual(self.complete(t.pk, 'HELD', note='no stock').status_code, 200)

    def test_becomes_giveable_when_stock_arrives(self):
        m = make_medicine(self.w.branch, 'Later')
        t = self.first_task(self.med_order(medicine=m.pk).data['order_id'])
        self.assertEqual(self.complete(t.pk).status_code, 409)
        add_batch(m, 10)
        self.assertEqual(self.complete(t.pk).status_code, 200)

    def test_nurse_medicine_list_shows_but_blocks_out_of_stock_without_prices(self):
        m = make_medicine(self.w.branch, 'Empty')
        r = self.nur.get('/api/nurse/medicines/')
        by_name = {x['name']: x for x in r.data['results']}
        self.assertTrue(by_name['Empty']['out_of_stock'] and not by_name['Empty']['selectable'])
        self.assertTrue(by_name['Paracetamol']['selectable'])
        self.assertEqual([k for k in keys(r.data) if any(w in k.lower() for w in MONEY_WORDS)], [])
        d = self.doc.get('/api/clinical/medicines/').data['results']
        self.assertTrue(next(x for x in d if x['name'] == 'Empty')['selectable'])        # doctor may still order

    def test_existing_prescription_search_gets_additive_fields_only(self):
        r = self.doc.get('/api/pharmacist/medicines/search/', {'q': 'Paracetamol'})
        item = r.data['results'][0]
        for old in ('medicine_id', 'name', 'stock_quantity', 'stock_status', 'route', 'medicine_type'):
            self.assertIn(old, item)
        self.assertEqual((item['available_quantity'], item['out_of_stock']), (100, False))


# ───────────────────────── vitals ─────────────────────────

class VitalsTests(Base):
    def vit(self, who=None, **v):
        return (who or self.nur).post('/api/nurse/vitals/' if who is None else '/api/clinical/vitals/',
                                      {'consultation': self.w.cons.pk, **v}, format='json')

    def test_normal_reading_not_flagged(self):
        r = self.vit(pulse=80, spo2=98, temperature='36.8', bp_systolic=120, bp_diastolic=80)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertFalse(r.data['abnormal'])

    def test_abnormal_reading_flagged_with_fields(self):
        r = self.vit(pulse=150, spo2=85, temperature='39.2')
        self.assertTrue(r.data['abnormal'])
        self.assertEqual(r.data['abnormal_fields'], ['pulse', 'spo2', 'temperature'])

    def test_stay_override_beats_default(self):
        self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'VITALS', 'frequency': 'Q4H',
                                                'vitals_thresholds': {'pulse': {'max': 90}}}, format='json')
        self.assertTrue(self.vit(pulse=100).data['abnormal'])        # 100 is fine by default (max 120), not by the override

    def test_branch_default_applies(self):
        hs = HospitalSettings.get(self.w.branch)
        hs.vitals_alert_defaults = {'spo2': {'min': 96}}
        hs.save()
        self.assertTrue(self.vit(spo2=94).data['abnormal'])

    def test_validation(self):
        self.assertEqual(self.vit().status_code, 400)                              # nothing entered
        self.assertEqual(self.vit(spo2=140).status_code, 400)
        self.assertEqual(self.vit(temperature='50').status_code, 400)
        self.assertEqual(self.vit(pulse='abc').status_code, 400)

    def test_vitals_task_needs_readings_and_links_them(self):
        oid = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'VITALS', 'frequency': 'Q6H'}, format='json').data['order_id']
        t = self.first_task(oid)
        self.assertEqual(self.complete(t.pk).status_code, 400)
        r = self.complete(t.pk, vitals={'pulse': 130, 'spo2': 97})
        self.assertEqual(r.status_code, 200, r.data)
        v = VitalsReading.objects.get(task=t)
        self.assertTrue(v.abnormal and v.pulse == 130)

    def test_backdate_limit_on_standalone_vitals(self):
        r = self.vit(pulse=80, recorded_at=(timezone.now() - timedelta(hours=30)).isoformat())
        self.assertEqual((r.status_code, r.data['code']), (400, 'backdate_limit'))

    def test_idempotent(self):
        self.vit(pulse=80, client_key='v1')
        self.vit(pulse=80, client_key='v1')
        self.assertEqual(VitalsReading.objects.count(), 1)

    def test_doctor_can_record_too_and_both_see_history(self):
        self.vit(who=self.doc, pulse=70)
        self.assertEqual(len(self.nur.get('/api/nurse/vitals/', {'consultation': self.w.cons.pk}).data['results']), 1)


# ───────────────────────── notes ─────────────────────────

class NoteTests(Base):
    def test_both_roles_can_add_notes(self):
        a = self.nur.post('/api/nurse/notes/', {'consultation': self.w.cons.pk, 'text': 'comfortable'}, format='json')
        b = self.doc.post('/api/clinical/notes/', {'consultation': self.w.cons.pk, 'text': 'review in AM'}, format='json')
        self.assertEqual((a.status_code, b.status_code), (201, 201))
        roles = {n['author_role'] for n in self.doc.get('/api/clinical/notes/', {'consultation': self.w.cons.pk}).data['results']}
        self.assertEqual(roles, {'nurse', 'doctor'})

    def test_empty_note_rejected_and_idempotent(self):
        self.assertEqual(self.nur.post('/api/nurse/notes/', {'consultation': self.w.cons.pk, 'text': '  '}, format='json').status_code, 400)
        for _ in range(2):
            self.nur.post('/api/nurse/notes/', {'consultation': self.w.cons.pk, 'text': 'x', 'client_key': 'n1'}, format='json')
        self.assertEqual(ProgressNote.objects.count(), 1)


# ───────────────────────── lab ─────────────────────────

class LabOrderTests(Base):
    def setUp(self):
        super().setUp()
        self.test = make_lab_test(self.w.branch)

    def lab_order(self, **over):
        return self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'LAB',
                                                       'lab_test_ids': [self.test.pk], **over}, format='json')

    def test_one_off_lab_order_raises_request_through_existing_flow(self):
        from lab.models import LabRequest
        r = self.lab_order(frequency='STAT')
        self.assertEqual(r.status_code, 201, r.data)
        lr = LabRequest.objects.get(consultation=self.w.cons)
        self.assertEqual(lr.requested_by, self.w.doc_user)
        t = self.first_task(r.data['order_id'])
        self.assertEqual(t.lab_request_id, lr.pk)
        self.assertEqual(self.complete(t.pk, note='sample collected').status_code, 200)
        self.assertEqual(LabRequest.objects.filter(consultation=self.w.cons).count(), 1)         # no duplicate

    def test_serial_lab_order_raises_a_request_per_collected_sample(self):
        from lab.models import LabRequest
        r = self.lab_order(frequency='Q8H')
        self.assertEqual(LabRequest.objects.count(), 0)
        tasks = list(Task.objects.filter(order_id=r.data['order_id']).order_by('due_at'))
        self.complete(tasks[0].pk)
        self.complete(tasks[1].pk, 'MISSED', note='patient in scan')
        self.complete(tasks[2].pk)
        self.assertEqual(LabRequest.objects.filter(consultation=self.w.cons).count(), 2)

    def test_foreign_or_unknown_tests_rejected(self):
        other = make_lab_test(make_branch('KOL'), 'Foreign')
        self.assertEqual(self.lab_order(lab_test_ids=[other.pk]).status_code, 400)
        self.assertEqual(self.lab_order(lab_test_ids=[]).status_code, 400)


# ───────────────────────── scoping, alerts, privacy ─────────────────────────

class ScopingTests(Base):
    def setUp(self):
        super().setUp()
        self.b2 = make_branch('KOL')
        self.n_other, _ = make_staff(self.b2, 'Nurse')
        self.d_other_user, self.d_other = make_doctor(self.w.branch)

    def test_nurse_of_other_branch_sees_nothing(self):
        t = self.first_task(self.med_order().data['order_id'])
        o = client(self.n_other)
        self.assertEqual(o.get('/api/nurse/tasks/', {'state': 'all'}).data['tasks'], [])
        self.assertEqual(o.get(f'/api/nurse/patients/{self.w.cons.pk}/chart/').status_code, 404)
        self.assertEqual(o.post(f'/api/nurse/tasks/{t.pk}/complete/', {'outcome': 'DONE'}, format='json').status_code, 404)
        self.assertEqual(o.post('/api/nurse/notes/', {'consultation': self.w.cons.pk, 'text': 'x'}, format='json').status_code, 404)
        self.assertEqual(o.post('/api/nurse/orders/procedure/', {'consultation': self.w.cons.pk, 'procedure': self.w.proc.pk}, format='json').status_code, 404)

    def test_other_doctor_cannot_order_on_my_consultation(self):
        r = client(self.d_other_user).post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'INSTRUCTION', 'details': 'x'}, format='json')
        self.assertEqual(r.status_code, 404)
        self.assertEqual(client(self.d_other_user).get('/api/clinical/orders/', {'consultation': self.w.cons.pk}).status_code, 404)

    def test_non_clinical_roles_have_no_access(self):
        for role in ('Receptionist', 'Pharmacist'):
            u, _ = make_staff(self.w.branch, role)
            self.assertEqual(client(u).get('/api/clinical/orders/', {'consultation': self.w.cons.pk}).status_code, 403, role)
            self.assertEqual(client(u).get('/api/nurse/tasks/').status_code, 403, role)

    def test_unauthenticated_denied(self):
        self.assertEqual(APIClient().get('/api/nurse/tasks/').status_code, 401)


class SelfHealingTests(Base):
    """The nightly job is primary; opening the nurse list / chart must still keep tasks flowing if it was missed."""
    def setUp(self):
        super().setUp()
        from django.core.cache import cache
        cache.clear()

    def test_nurse_task_list_tops_up_when_nightly_job_missed(self):
        oid = self.med_order(frequency='Q8H').data['order_id']
        before = Task.objects.filter(order_id=oid).count()
        later = timezone.now() + timedelta(hours=30)
        with mock.patch('clinical.services._now', return_value=later), mock.patch('clinical.views.timezone.now', return_value=later):
            self.nur.get('/api/nurse/tasks/', {'state': 'all'})
        self.assertGreater(Task.objects.filter(order_id=oid).count(), before)
        self.assertEqual(len({t.due_at for t in Task.objects.filter(order_id=oid)}), Task.objects.filter(order_id=oid).count())

    def test_topup_is_throttled_per_branch(self):
        self.med_order(frequency='Q8H')
        with mock.patch('clinical.services.extend_tasks_for') as ext:
            self.nur.get('/api/nurse/tasks/')
            self.nur.get('/api/nurse/tasks/')
        self.assertEqual(ext.call_count, 1)

    def test_chart_tops_up_its_own_consultation(self):
        oid = self.med_order(frequency='Q8H').data['order_id']
        before = Task.objects.filter(order_id=oid).count()
        later = timezone.now() + timedelta(hours=30)
        with mock.patch('clinical.services._now', return_value=later), mock.patch('clinical.views.timezone.now', return_value=later):
            self.doc.get(f'/api/clinical/consultations/{self.w.cons.pk}/chart/')
        self.assertGreater(Task.objects.filter(order_id=oid).count(), before)

    def test_topup_ignores_stopped_prn_single_shot_and_closed(self):
        stopped = self.med_order(frequency='Q8H').data['order_id']
        self.doc.post(f'/api/clinical/orders/{stopped}/stop/', {}, format='json')
        prn = self.med_order(frequency='SOS', prn_reason='PAIN').data['order_id']
        stat = self.med_order(frequency='STAT').data['order_id']
        counts = {o: Task.objects.filter(order_id=o).count() for o in (stopped, prn, stat)}
        services.extend_tasks_for(branch=self.w.branch, now=timezone.now() + timedelta(hours=48))
        self.assertEqual(counts, {o: Task.objects.filter(order_id=o).count() for o in (stopped, prn, stat)})


class TaskListAndAlertTests(Base):
    def test_task_list_states_and_counts(self):
        now = timezone.now()
        self.med_order(frequency='Q6H', start_at=(now - timedelta(hours=2)).isoformat())          # overdue at -2h, next at +4h
        r = self.nur.get('/api/nurse/tasks/', {'state': 'due'}).data
        self.assertEqual([t['state'] for t in r['tasks']], ['OVERDUE'])
        self.assertEqual(r['counts']['overdue'], 1)
        self.assertGreaterEqual(r['counts']['upcoming'], 1)
        self.assertEqual(self.nur.get('/api/nurse/tasks/', {'state': 'bogus'}).status_code, 400)

    def test_tasks_are_time_ordered_with_patient_context(self):
        self.med_order(frequency='Q4H')
        self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'INSTRUCTION', 'details': 'sips only',
                                                'start_at': (timezone.now() + timedelta(minutes=10)).isoformat()}, format='json')
        tasks = self.nur.get('/api/nurse/tasks/', {'state': 'all'}).data['tasks']
        self.assertEqual([t['due_at'] for t in tasks], sorted(t['due_at'] for t in tasks))
        self.assertEqual(tasks[0]['stay_number'], self.w.stay.stay_number)
        self.assertEqual(tasks[0]['room_bed'], 'Bed 1')

    def test_alerts(self):
        now = timezone.now()
        self.med_order(frequency='Q6H', start_at=(now - timedelta(hours=2)).isoformat())
        self.nur.post('/api/nurse/vitals/', {'consultation': self.w.cons.pk, 'pulse': 160}, format='json')
        self.nur.post('/api/nurse/orders/procedure/', {'consultation': self.w.cons.pk, 'procedure': self.w.proc.pk}, format='json')
        n = {a['type'] for a in self.nur.get('/api/nurse/alerts/').data['alerts']}
        d = {a['type'] for a in self.doc.get('/api/clinical/alerts/').data['alerts']}
        self.assertEqual(n, {'OVERDUE_TASK', 'ABNORMAL_VITALS'})
        self.assertEqual(d, {'ABNORMAL_VITALS', 'NEEDS_ACK'})

    def test_no_prices_anywhere_in_nurse_responses(self):
        self.med_order(frequency='Q6H')
        self.nur.post('/api/nurse/orders/procedure/', {'consultation': self.w.cons.pk, 'procedure': self.w.proc.pk}, format='json')
        self.nur.post('/api/nurse/vitals/', {'consultation': self.w.cons.pk, 'pulse': 80}, format='json')
        for url in ('/api/nurse/tasks/?state=all', f'/api/nurse/patients/{self.w.cons.pk}/chart/', '/api/nurse/alerts/',
                    '/api/nurse/medicines/', '/api/nurse/procedures/', '/api/nurse/patients/',
                    f'/api/clinical/orders/?consultation={self.w.cons.pk}'):
            body = json.loads(json.dumps(self.nur.get(url).data, default=str))
            bad = [k for k in keys(body) if any(w in k.lower() for w in MONEY_WORDS)]
            self.assertEqual(bad, [], url)

    def test_chart_summary(self):
        self.med_order(frequency='Q6H')
        self.nur.post('/api/nurse/orders/procedure/', {'consultation': self.w.cons.pk, 'procedure': self.w.proc.pk}, format='json')
        c = self.doc.get(f'/api/clinical/consultations/{self.w.cons.pk}/chart/').data
        self.assertEqual(c['stay']['stay_number'], self.w.stay.stay_number)
        self.assertEqual(c['summary']['active_orders'], 2)
        self.assertEqual(c['summary']['needs_acknowledgement'], 1)
        self.assertIn('pulse', c['thresholds'])

    def test_op_consultation_without_stay_works(self):
        op = make_consultation(make_patient(self.w.branch), self.w.doc_user, self.w.doc, self.w.branch)
        r = self.doc.post('/api/clinical/orders/', {'consultation': op.pk, 'kind': 'MEDICINE', 'medicine': self.w.med.pk,
                                                    'dose_quantity': '1', 'frequency': 'STAT'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertIsNone(r.data['stay_id'])
        t = Task.objects.get(order_id=r.data['order_id'])
        self.assertEqual(self.complete(t.pk).status_code, 200)

    def test_orders_survive_observation_to_ip_conversion(self):
        from doctor.services import stay_engine
        op = make_consultation(make_patient(self.w.branch), self.w.doc_user, self.w.doc, self.w.branch)
        obs = stay_engine.start_observation(op.pk, self.w.doc_user, 'watch')
        r = self.doc.post('/api/clinical/orders/', {'consultation': op.pk, 'kind': 'INSTRUCTION', 'details': 'nil by mouth'}, format='json')
        stay_engine.convert_to_ip(obs.pk, self.w.doc_user)
        c = self.doc.get(f'/api/clinical/consultations/{op.pk}/chart/').data
        self.assertEqual([o['order_id'] for o in c['orders']], [r.data['order_id']])
        self.assertEqual(c['stay']['stay_type'], 'IP')
