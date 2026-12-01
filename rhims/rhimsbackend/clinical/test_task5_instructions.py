"""Task 5 tests — manual nursing instructions."""
from io import StringIO

from django.core.management import call_command
from django.utils import timezone

from clinical.models import (
    InstructionStatus, NursingInstruction, NursingInstructionEntry, Order, OrderKind, Task, TaskStatus,
)
from clinical.services import generate_tasks
from clinical.tests import Base, client
from clinical.test_support import make_staff
from doctor.models import Stay, StayStatus
from doctor.services import stay_engine


class InstrBase(Base):
    def setUp(self):
        super().setUp()
        self.stay = self.w.stay
        self.base = f'/api/clinical/stays/{self.stay.pk}/instructions/'

    def write(self, text='Check BP every 2 hours', who=None):
        return (who or self.doc).post(self.base, {'text': text}, format='json')

    def entry(self, iid, who=None, **body):
        body.setdefault('text', 'BP 120/80')
        return (who or self.nur).post(f'/api/clinical/instructions/{iid}/entries/', body, format='json')


class WorkflowTests(InstrBase):
    def test_doctor_writes_nurse_sees_it_in_the_chart(self):
        r = self.write()
        self.assertEqual(r.status_code, 201, r.data)
        chart = self.nur.get(f'/api/clinical/consultations/{self.w.cons.pk}/chart/')
        self.assertEqual(chart.status_code, 200)
        self.assertEqual([i['text'] for i in chart.data['instructions']], ['Check BP every 2 hours'])
        self.assertEqual(self.nur.get(self.base).status_code, 200)

    def test_nurse_adds_entries_by_hand_with_a_time(self):
        iid = self.write().data['instruction_id']
        r = self.entry(iid, noted_at=(timezone.now() - timezone.timedelta(hours=1)).isoformat(), text='BP 130/85')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['entries'][0]['text'], 'BP 130/85')
        self.assertEqual(r.data['entries'][0]['recorded_by_name'] is not None, True)

    def test_entry_is_idempotent_by_client_key_and_rejects_future_time(self):
        iid = self.write().data['instruction_id']
        self.assertEqual(self.entry(iid, client_key='k1').status_code, 201)
        self.assertEqual(self.entry(iid, client_key='k1').status_code, 200)
        self.assertEqual(NursingInstructionEntry.objects.count(), 1)
        future = (timezone.now() + timezone.timedelta(hours=2)).isoformat()
        self.assertEqual(self.entry(iid, noted_at=future).status_code, 400)

    def test_starting_observation_and_admitting_can_carry_instructions(self):
        from clinical.test_support import make_consultation, make_patient
        cons = make_consultation(make_patient(self.w.branch), self.w.doc_user, self.w.doc, self.w.branch)
        r = self.doc.post(f'/api/doctor/consultations/{cons.pk}/observe/',
                          {'reason': 'chest pain', 'instructions': ['Check BP every 2 hours', 'Nil by mouth']}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(NursingInstruction.objects.filter(consultation=cons).count(), 2)


class PermissionTests(InstrBase):
    def test_nurse_cannot_write_edit_or_close(self):
        iid = self.write().data['instruction_id']
        self.assertEqual(self.write(who=self.nur).status_code, 403)
        self.assertEqual(self.nur.patch(f'/api/clinical/instructions/{iid}/', {'text': 'x'}, format='json').status_code, 403)
        self.assertEqual(self.nur.post(f'/api/clinical/instructions/{iid}/close/').status_code, 403)

    def test_doctor_cannot_add_entries(self):
        iid = self.write().data['instruction_id']
        self.assertEqual(self.entry(iid, who=self.doc).status_code, 403)

    def test_doctor_can_edit_and_close_and_closed_blocks_entries(self):
        iid = self.write().data['instruction_id']
        r = self.doc.patch(f'/api/clinical/instructions/{iid}/', {'text': 'Check BP every hour'}, format='json')
        self.assertEqual((r.status_code, r.data['text']), (200, 'Check BP every hour'))
        self.assertEqual(self.doc.post(f'/api/clinical/instructions/{iid}/close/').status_code, 200)
        self.assertEqual(self.entry(iid).status_code, 409)
        self.assertEqual(self.doc.patch(f'/api/clinical/instructions/{iid}/', {'text': 'y'}, format='json').status_code, 409)
        self.assertEqual(self.doc.post(f'/api/clinical/instructions/{iid}/close/').status_code, 409)

    def test_other_branch_nurse_cannot_see_or_add(self):
        from clinical.test_support import make_branch
        iid = self.write().data['instruction_id']
        other, _ = make_staff(make_branch('KLM'), 'Nurse')
        self.assertEqual(client(other).get(self.base).status_code, 404)
        self.assertEqual(self.entry(iid, who=client(other)).status_code, 404)


class StayEventTests(InstrBase):
    def test_conversion_copies_open_instructions_and_old_stay_keeps_its_own(self):
        from clinical.test_support import make_consultation, make_patient
        cons = make_consultation(make_patient(self.w.branch), self.w.doc_user, self.w.doc, self.w.branch)
        obs = stay_engine.start_observation(cons.pk, self.w.doc_user, 'monitor', 'Obs 1')
        a = self.doc.post(f'/api/clinical/stays/{obs.pk}/instructions/', {'text': 'Check BP every 2 hours'}, format='json').data['instruction_id']
        b = self.doc.post(f'/api/clinical/stays/{obs.pk}/instructions/', {'text': 'Nil by mouth'}, format='json').data['instruction_id']
        self.doc.post(f'/api/clinical/instructions/{b}/close/')
        ip = stay_engine.convert_to_ip(obs.pk, self.w.doc_user, 'worse')
        copies = NursingInstruction.objects.filter(stay=ip)
        self.assertEqual([c.text for c in copies], ['Check BP every 2 hours'])           # only the open one
        self.assertEqual(copies[0].copied_from_id, a)
        self.assertEqual(NursingInstruction.objects.filter(stay=obs).count(), 2)
        self.assertEqual(self.entry(a).status_code, 409)                                  # old stay is finished: read-only
        self.assertEqual(self.entry(copies[0].pk).status_code, 201)                       # new stay takes entries

    def test_discharge_initiation_does_not_close_instructions(self):
        iid = self.write().data['instruction_id']
        r = self.doc.post(f'/api/clinical/stays/{self.stay.pk}/discharge/initiate/', {'outcome': 'DISCHARGED', 'note': 'ok'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(NursingInstruction.objects.get(pk=iid).status, InstructionStatus.OPEN)
        self.assertEqual(self.entry(iid).status_code, 201)                                # stay still active

    def test_finished_stay_is_read_only(self):
        iid = self.write().data['instruction_id']
        Stay.objects.filter(pk=self.stay.pk).update(status=StayStatus.DISCHARGED)
        self.assertEqual(self.entry(iid).status_code, 409)
        self.assertEqual(self.write().status_code, 409)
        self.assertEqual(self.doc.patch(f'/api/clinical/instructions/{iid}/', {'text': 'z'}, format='json').status_code, 409)
        self.assertEqual(self.doc.post(f'/api/clinical/instructions/{iid}/close/').status_code, 409)
        got = self.nur.get(self.base).data['results'][0]
        self.assertTrue(got['read_only'])
        self.assertFalse(got['can_add_entries'])


class OldInstructionOrderTests(InstrBase):
    def make_old(self):
        o = Order.objects.create(branch=self.w.branch, consultation=self.w.cons, stay=self.stay, kind=OrderKind.INSTRUCTION,
                                 title='old', details='old', frequency='Q4H', ordered_by=self.w.doc_user)
        Task.objects.create(order=o, due_at=timezone.now() + timezone.timedelta(hours=1))
        done = Task.objects.create(order=o, due_at=timezone.now() - timezone.timedelta(hours=5), status=TaskStatus.DONE)
        return o, done

    def test_instruction_orders_no_longer_create_tasks(self):
        r = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'INSTRUCTION',
                                                    'details': 'rest', 'frequency': 'Q4H'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(Task.objects.filter(order_id=r.data['order_id']).count(), 0)
        self.assertEqual(generate_tasks(Order.objects.get(pk=r.data['order_id'])), 0)

    def test_retire_command_cancels_pending_only_with_dry_run(self):
        o, done = self.make_old()
        out = StringIO(); call_command('retire_instruction_tasks', '--dry-run', stdout=out)
        self.assertIn('would cancel 1', out.getvalue())
        self.assertEqual(Task.objects.filter(order=o, status=TaskStatus.PENDING).count(), 1)
        call_command('retire_instruction_tasks', stdout=StringIO())
        self.assertEqual(Task.objects.filter(order=o, status=TaskStatus.PENDING).count(), 0)
        self.assertEqual(Task.objects.filter(order=o, status=TaskStatus.CANCELLED).count(), 1)
        done.refresh_from_db()
        self.assertEqual(done.status, TaskStatus.DONE)
