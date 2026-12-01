"""Stage 2B tests — allergies, bedside safety checks, controlled drugs."""
import json
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from administration.models import AuditLog
from clinical import allergy as allergy_rules
from clinical.models import (
    ControlledDrugRegister, Order, PatientAllergy, SafetyEvent, Task, TaskCompletion,
)
from clinical.test_support import add_batch, make_branch, make_medicine, make_staff
from clinical.tests import ALL_CHECKS, Base, client, keys, MONEY_WORDS
from doctor.models import Prescription
from pharmacist.models import Medicine, PharmacyBill


def make_allergy(world, substance='Penicillin', severity='SEVERE', medicine=None, **kw):
    return PatientAllergy.objects.create(
        patient=world.patient, branch=world.branch, substance=substance, severity=severity,
        medicine=medicine, recorded_by=world.doc_user, recorded_by_role='doctor', **kw)


class SafetyBase(Base):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.w.med.generic_name = 'Penicillin V'
        self.w.med.save()

    def ph(self):
        return client(self.w.pharm)

    def event_kinds(self):
        return set(SafetyEvent.objects.values_list('kind', flat=True))

    def controlled(self):
        self.w.med.is_controlled = True
        self.w.med.save()

    def cosign(self, nurse=None, password='Pass#12345', **kw):
        return {'username': (nurse or self.w.nurse2).username, 'password': password, **kw}


# ───────────────────────── matching rules ─────────────────────────

class AllergyMatchTests(SafetyBase):
    def m(self, medicine, *allergies):
        return allergy_rules.match_medicine(medicine, list(allergies))

    def test_linked_medicine_matches_exactly(self):
        a = make_allergy(self.w, 'my reaction drug', medicine=self.w.med)
        self.assertEqual(self.m(self.w.med, a)[0]['match_type'], 'LINKED')

    def test_generic_name_matches(self):
        a = make_allergy(self.w, 'penicillin v')
        self.assertEqual(self.m(self.w.med, a)[0]['match_type'], 'GENERIC')

    def test_component_of_a_combination_matches(self):
        med = make_medicine(self.w.branch, 'Augmentin 625')
        med.generic_name = 'Amoxicillin + Clavulanic Acid'
        med.save()
        for sub in ('amoxicillin', 'Clavulanic acid'):
            self.assertEqual(len(self.m(med, make_allergy(self.w, sub))), 1, sub)

    def test_substance_inside_name_ignoring_strength_and_form(self):
        med = make_medicine(self.w.branch, 'Penicillin V 250 mg Tablet')
        self.assertEqual(len(self.m(med, make_allergy(self.w, 'penicillin'))), 1)

    def test_name_inside_allergy_text(self):
        med = make_medicine(self.w.branch, 'Augmentin')
        self.assertEqual(len(self.m(med, make_allergy(self.w, 'Augmentin tablets'))), 1)

    def test_whole_words_only(self):
        med = make_medicine(self.w.branch, 'Amoxicillin')
        self.assertEqual(self.m(med, make_allergy(self.w, 'cillin')), [])
        self.assertEqual(self.m(med, make_allergy(self.w, 'xi')), [])

    def test_documented_limits_no_drug_class_and_no_fuzzy(self):
        amox = make_medicine(self.w.branch, 'Amoxicillin')
        self.assertEqual(self.m(amox, make_allergy(self.w, 'Penicillin')), [])        # no class knowledge
        pen = make_medicine(self.w.branch, 'Penicillin')
        self.assertEqual(self.m(pen, make_allergy(self.w, 'Pencillin')), [])          # no spelling tolerance
        self.assertEqual(len(self.m(amox, make_allergy(self.w, 'Penicillin', medicine=amox))), 1)   # …unless linked

    def test_unrelated_medicine_not_matched(self):
        self.assertEqual(self.m(make_medicine(self.w.branch, 'Ibuprofen'), make_allergy(self.w, 'Penicillin')), [])

    def test_inactive_allergies_are_ignored(self):
        make_allergy(self.w, 'Penicillin', status='INACTIVE')
        self.assertEqual(allergy_rules.check(self.w.med, self.w.patient), [])

    def test_severest_first(self):
        make_allergy(self.w, 'Penicillin', 'MILD')
        make_allergy(self.w, 'Penicillin V', 'SEVERE')
        self.assertEqual([m['severity'] for m in allergy_rules.check(self.w.med, self.w.patient)], ['SEVERE', 'MILD'])


# ───────────────────────── recording allergies ─────────────────────────

class AllergyRecordTests(SafetyBase):
    def add(self, who=None, **body):
        return (who or self.doc).post('/api/clinical/allergies/', {'consultation': self.w.cons.pk, 'substance': 'Sulfa', **body}, format='json')

    def test_doctor_and_nurse_can_record(self):
        a = self.add(reaction='rash', severity='MODERATE')
        b = client(self.w.nurse).post('/api/nurse/allergies/', {'consultation': self.w.cons.pk, 'substance': 'Latex'}, format='json')
        self.assertEqual((a.status_code, b.status_code), (201, 201), (a.data, b.data))
        self.assertEqual(set(PatientAllergy.objects.values_list('recorded_by_role', flat=True)), {'doctor', 'nurse'})
        self.assertTrue(AuditLog.objects.filter(module='Clinical', action='CREATE', description__contains='Allergy #').exists())

    def test_belongs_to_patient_and_shows_on_chart_and_later_visits(self):
        self.add()
        chart = self.nur.get(f'/api/nurse/patients/{self.w.cons.pk}/chart/').data
        self.assertEqual([a['substance'] for a in chart['allergies']], ['Sulfa'])
        from clinical.test_support import make_consultation
        later = make_consultation(self.w.patient, self.w.doc_user, self.w.doc, self.w.branch)
        self.assertEqual(len(self.doc.get('/api/clinical/allergies/', {'consultation': later.pk}).data['results']), 1)

    def test_validation_and_duplicates(self):
        self.assertEqual(self.add(substance='  ').status_code, 400)
        self.assertEqual(self.add(severity='DEADLY').status_code, 400)
        self.assertEqual(self.add().status_code, 201)
        r = self.add(substance='sulfa')
        self.assertEqual((r.status_code, r.data['code']), (400, 'duplicate'))
        self.assertEqual(self.add(medicine=999999, substance='Other').status_code, 400)

    def test_idempotent(self):
        self.add(client_key='al1')
        self.add(client_key='al1')
        self.assertEqual(PatientAllergy.objects.count(), 1)

    def test_only_a_doctor_can_deactivate_and_row_is_kept(self):
        aid = self.add().data['allergy_id']
        r = self.nur.post(f'/api/clinical/allergies/{aid}/deactivate/', {'reason': 'x'}, format='json')
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.doc.post(f'/api/clinical/allergies/{aid}/deactivate/', {}, format='json').status_code, 400)   # reason needed
        r = self.doc.post(f'/api/clinical/allergies/{aid}/deactivate/', {'reason': 'entered by mistake'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        a = PatientAllergy.objects.get(pk=aid)
        self.assertEqual((a.status, a.deactivated_by, a.deactivate_reason), ('INACTIVE', self.w.doc_user, 'entered by mistake'))
        self.assertTrue(AuditLog.objects.filter(action='DEACTIVATE', description__contains='deactivated').exists())
        self.assertEqual(self.doc.get('/api/clinical/allergies/', {'consultation': self.w.cons.pk}).data['results'], [])
        self.assertEqual(len(self.doc.get('/api/clinical/allergies/', {'consultation': self.w.cons.pk, 'status': 'INACTIVE'}).data['results']), 1)

    def test_other_branch_nurse_and_other_doctor_cannot_touch(self):
        n2, _ = make_staff(make_branch('KOL'), 'Nurse')
        self.assertEqual(client(n2).post('/api/nurse/allergies/', {'consultation': self.w.cons.pk, 'substance': 'x'}, format='json').status_code, 404)
        from clinical.test_support import make_doctor
        d2, _ = make_doctor(self.w.branch)
        self.assertEqual(client(d2).get('/api/clinical/allergies/', {'consultation': self.w.cons.pk}).status_code, 404)

    def test_allergy_check_endpoint(self):
        make_allergy(self.w, 'Penicillin')
        r = self.doc.get('/api/clinical/allergy-check/', {'consultation': self.w.cons.pk, 'medicine': self.w.med.pk})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['matches'][0]['substance'], 'Penicillin')
        other = make_medicine(self.w.branch, 'Ibuprofen')
        self.assertEqual(self.doc.get('/api/clinical/allergy-check/', {'consultation': self.w.cons.pk, 'medicine': other.pk}).data['matches'], [])


# ───────────────────────── doctor ordering / prescribing ─────────────────────────

class DoctorWarningTests(SafetyBase):
    def test_no_friction_without_a_matching_allergy(self):
        r = self.med_order()
        self.assertEqual(r.data['allergy_warnings'], [])

    def test_matching_allergy_needs_a_reason_to_order(self):
        make_allergy(self.w, 'Penicillin')
        r = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'MEDICINE', 'medicine': self.w.med.pk, 'dose_quantity': '1'}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (409, 'allergy_override_required'))
        self.assertEqual(r.data['allergy_warnings'][0]['severity'], 'SEVERE')
        self.assertEqual(Order.objects.count(), 0)

    def test_override_reason_is_recorded_on_the_order_and_audited(self):
        a = make_allergy(self.w, 'Penicillin')
        r = self.med_order(allergy_override_reason='Benefit outweighs risk; monitored')
        o = Order.objects.get(pk=r.data['order_id'])
        self.assertEqual((o.allergy_override_reason, o.allergy_override_by, o.allergy_override_ids), ('Benefit outweighs risk; monitored', self.w.doc_user, [a.allergy_id]))
        self.assertTrue(r.data['has_allergy_override'])
        self.assertEqual(len(r.data['allergy_warnings']), 1)
        self.assertIn('ALLERGY_OVERRIDE', self.event_kinds())
        self.assertTrue(AuditLog.objects.filter(module='Clinical', description__contains='ALLERGY OVERRIDE').exists())

    def test_override_an_existing_order_after_the_nurse_is_blocked(self):
        oid = self.med_order().data['order_id']
        make_allergy(self.w, 'Penicillin')
        self.assertEqual(self.doc.post(f'/api/clinical/orders/{oid}/allergy-override/', {}, format='json').status_code, 400)   # reason
        self.assertEqual(self.nur.post(f'/api/clinical/orders/{oid}/allergy-override/', {'reason': 'x'}, format='json').status_code, 403)
        r = self.doc.post(f'/api/clinical/orders/{oid}/allergy-override/', {'reason': 'tolerated before'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(r.data['has_allergy_override'])

    def test_override_without_any_match_is_rejected(self):
        oid = self.med_order().data['order_id']
        self.assertEqual(self.doc.post(f'/api/clinical/orders/{oid}/allergy-override/', {'reason': 'x'}, format='json').status_code, 400)

    def test_existing_prescription_form_warns_and_accepts_an_override(self):
        make_allergy(self.w, 'Penicillin')
        rx = Prescription.objects.create(consultation=self.w.cons, prescribed_by=self.w.doc_user)
        url = f'/api/doctor/prescriptions/{rx.pk}/items/'
        body = {'medicine': self.w.med.pk, 'dose_quantity': '1', 'frequency': 'OD', 'duration': 5, 'duration_days': 5, 'route': 'ORAL'}
        r = self.doc.post(url, body, format='json')
        self.assertEqual((r.status_code, r.data['code']), (409, 'allergy_override_required'), r.data)
        self.assertEqual(rx.items.count(), 0)
        r = self.doc.post(url, {**body, 'allergy_override_reason': 'no alternative'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        item = rx.items.get()
        self.assertEqual((item.allergy_override_reason, item.allergy_override_by), ('no alternative', self.w.doc_user))
        self.assertEqual(len(r.data['allergy_warnings']), 1)
        self.assertIn('ALLERGY_OVERRIDE', self.event_kinds())

    def test_prescription_medicine_search_shows_the_controlled_indication(self):
        m = make_medicine(self.w.branch, 'Morphine')
        m.is_controlled = True
        m.save()
        by_name = {r['name']: r for r in self.doc.get('/api/pharmacist/medicines/search/', {'q': 'o'}).data['results']}
        self.assertTrue(by_name['Morphine']['is_controlled'])
        self.assertFalse(by_name['Paracetamol']['is_controlled'])

    def test_prescription_form_unchanged_when_no_allergy(self):
        rx = Prescription.objects.create(consultation=self.w.cons, prescribed_by=self.w.doc_user)
        r = self.doc.post(f'/api/doctor/prescriptions/{rx.pk}/items/',
                          {'medicine': self.w.med.pk, 'dose_quantity': '1', 'frequency': 'OD', 'duration': 5, 'duration_days': 5, 'route': 'ORAL'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['allergy_warnings'], [])


# ───────────────────────── bedside: block / confirm ─────────────────────────

class BedsideAllergyTests(SafetyBase):
    def test_matching_allergy_blocks_the_nurse_and_alerts_the_doctor(self):
        oid = self.med_order().data['order_id']
        make_allergy(self.w, 'Penicillin')
        t = self.first_task(oid)
        r = self.complete(t.pk)
        self.assertEqual((r.status_code, r.data['code']), (409, 'allergy_blocked'))
        self.assertEqual(r.data['allergy_warnings'][0]['substance'], 'Penicillin')
        t.refresh_from_db()
        self.assertEqual(t.status, 'PENDING')
        self.assertFalse(TaskCompletion.objects.exists())
        self.assertIn('ALLERGY_BLOCKED', self.event_kinds())          # persisted even though the dose was rejected
        self.assertTrue(AuditLog.objects.filter(module='Clinical', description__contains='BLOCKED (allergy)').exists())
        alerts = self.doc.get('/api/clinical/alerts/').data['alerts']
        self.assertTrue(any(a['type'] == 'ALLERGY_BLOCKED' for a in alerts))
        self.assertTrue(any(a['type'] == 'ALLERGY_BLOCKED' for a in self.nur.get('/api/nurse/alerts/').data['alerts']))

    def test_blocked_dose_creates_no_deduction_and_no_bill(self):
        oid = self.med_order().data['order_id']
        make_allergy(self.w, 'Penicillin')
        self.complete(self.first_task(oid).pk)
        self.w.batch.refresh_from_db()
        self.assertEqual((self.w.batch.quantity, self.w.batch.allocated_quantity), (100, 0))
        self.assertEqual(PharmacyBill.objects.count(), 0)

    def test_every_severity_blocks(self):
        for sev in ('MILD', 'MODERATE', 'SEVERE'):
            PatientAllergy.objects.all().delete()
            t = self.first_task(self.med_order().data['order_id'])          # ordered while no allergy exists…
            make_allergy(self.w, 'Penicillin', sev)                          # …allergy recorded afterwards
            self.assertEqual(self.complete(t.pk).data['code'], 'allergy_blocked', sev)

    def test_repeated_taps_do_not_flood_alerts(self):
        t = self.first_task(self.med_order().data['order_id'])
        make_allergy(self.w, 'Penicillin')
        for _ in range(4):
            self.complete(t.pk)
        self.assertEqual(SafetyEvent.objects.filter(kind='ALLERGY_BLOCKED').count(), 1)

    def test_doctor_override_lets_the_nurse_proceed_after_confirming(self):
        make_allergy(self.w, 'Penicillin')
        t = self.first_task(self.med_order(allergy_override_reason='needed for sepsis').data['order_id'])
        r = self.complete(t.pk)
        self.assertEqual((r.status_code, r.data['code']), (409, 'allergy_confirm_required'))
        self.assertEqual(r.data['override_reason'], 'needed for sepsis')
        r = self.complete(t.pk, allergy_confirm=True)
        self.assertEqual(r.status_code, 200, r.data)
        c = TaskCompletion.objects.get(task=t)
        self.assertTrue(c.allergy_confirmed)
        self.assertIn('ALLERGY_OVERRIDE_USED', self.event_kinds())
        self.assertTrue(AuditLog.objects.filter(description__contains='ON ALLERGY OVERRIDE').exists())

    def test_allergy_recorded_after_the_override_blocks_again(self):
        make_allergy(self.w, 'Penicillin')
        t = self.first_task(self.med_order(allergy_override_reason='ok').data['order_id'])
        make_allergy(self.w, 'penicillin v', 'MILD')                      # a NEW allergy the doctor never saw
        self.assertEqual(self.complete(t.pk, allergy_confirm=True).data['code'], 'allergy_blocked')

    def test_deactivated_allergy_no_longer_blocks(self):
        a = make_allergy(self.w, 'Penicillin')
        t = self.first_task(self.med_order(allergy_override_reason='ok').data['order_id'])
        self.doc.post(f'/api/clinical/allergies/{a.allergy_id}/deactivate/', {'reason': 'wrong patient'}, format='json')
        self.assertEqual(self.complete(t.pk).status_code, 200)

    def test_held_missed_refused_are_never_blocked(self):
        t = self.first_task(self.med_order().data['order_id'])
        make_allergy(self.w, 'Penicillin')
        self.assertEqual(self.complete(t.pk, 'HELD', note='allergy — waiting for the doctor').status_code, 200)

    def test_prn_dose_is_blocked_and_leaves_no_task_behind(self):
        oid = self.med_order(frequency='SOS', prn_reason='PAIN').data['order_id']
        make_allergy(self.w, 'Penicillin')
        r = self.nur.post(f'/api/nurse/orders/{oid}/give-prn/', {'checks': ALL_CHECKS}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (409, 'allergy_blocked'))
        self.assertEqual(Task.objects.filter(order_id=oid).count(), 0)
        self.assertIn('ALLERGY_BLOCKED', self.event_kinds())

    def test_notify_the_doctor_records_the_block_but_can_never_save_a_dose(self):
        t = self.first_task(self.med_order().data['order_id'])
        a = make_allergy(self.w, 'Penicillin')
        # unticked checks, as the "Notify the doctor" button sends
        r = self.nur.post(f'/api/nurse/tasks/{t.pk}/complete/', {'outcome': 'DONE', 'checks': {}}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (409, 'allergy_blocked'))
        self.assertIn('ALLERGY_BLOCKED', self.event_kinds())
        # if the doctor deactivated the allergy meanwhile, the same call still saves nothing
        a.status = 'INACTIVE'
        a.save()
        r = self.nur.post(f'/api/nurse/tasks/{t.pk}/complete/', {'outcome': 'DONE', 'checks': {}}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (400, 'checks_required'))
        self.assertFalse(TaskCompletion.objects.exists())
        t.refresh_from_db()
        self.assertEqual(t.status, 'PENDING')

    def test_orders_carry_allergy_and_controlled_flags_for_the_screens(self):
        self.controlled()
        self.med_order(frequency='SOS', prn_reason='PAIN')
        make_allergy(self.w, 'Penicillin')
        o = self.nur.get(f'/api/nurse/patients/{self.w.cons.pk}/chart/').data['orders'][0]
        self.assertTrue(o['is_controlled'] and o['allergy_blocked'] and not o['allergy_overridden'])
        self.assertEqual(o['allergy_matches'][0]['substance'], 'Penicillin')
        listed = self.doc.get('/api/clinical/orders/', {'consultation': self.w.cons.pk}).data['results'][0]
        self.assertTrue(listed['allergy_blocked'])

    def test_tasks_carry_the_block_flag_for_the_screen(self):
        self.med_order()
        make_allergy(self.w, 'Penicillin')
        t = self.nur.get('/api/nurse/tasks/', {'state': 'all'}).data['tasks'][0]
        self.assertTrue(t['allergy_blocked'])
        self.assertEqual(t['allergy_matches'][0]['substance'], 'Penicillin')

    def test_a_dose_given_to_treat_a_reaction_is_an_ordinary_dose(self):
        make_allergy(self.w, 'Penicillin')
        other = make_medicine(self.w.branch, 'Adrenaline')
        add_batch(other, 10)
        oid = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'MEDICINE', 'medicine': other.pk,
                                                      'dose_quantity': '1', 'frequency': 'SOS', 'prn_reason': 'ALLERGY'}, format='json').data['order_id']
        r = self.nur.post(f'/api/nurse/orders/{oid}/give-prn/', {'checks': ALL_CHECKS}, format='json')
        self.assertEqual(r.status_code, 201, r.data)


# ───────────────────────── five checks ─────────────────────────

class FiveChecksTests(SafetyBase):
    def test_all_five_are_required_for_a_medicine_dose(self):
        t = self.first_task(self.med_order().data['order_id'])
        url = f'/api/nurse/tasks/{t.pk}/complete/'
        for bad in (None, {}, {k: True for k in list(ALL_CHECKS)[:4]}, {**ALL_CHECKS, 'route': False}, {**ALL_CHECKS, 'time': 'yes'}):
            r = self.nur.post(url, {'outcome': 'DONE', **({'checks': bad} if bad is not None else {})}, format='json')
            self.assertEqual((r.status_code, r.data['code']), (400, 'checks_required'), bad)
        self.assertEqual(self.complete(t.pk).status_code, 200)

    def test_checks_are_stored_with_the_completion(self):
        t = self.first_task(self.med_order().data['order_id'])
        self.complete(t.pk)
        self.assertEqual(TaskCompletion.objects.get(task=t).five_checks, ALL_CHECKS)

    def test_not_asked_for_other_work(self):
        proc = self.nur.post('/api/nurse/orders/procedure/', {'consultation': self.w.cons.pk, 'procedure': self.w.proc.pk}, format='json').data['order_id']
        r = self.nur.post(f'/api/nurse/tasks/{self.first_task(proc).pk}/complete/', {'outcome': 'DONE'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        t = self.first_task(self.med_order().data['order_id'])
        self.assertEqual(self.nur.post(f'/api/nurse/tasks/{t.pk}/complete/', {'outcome': 'MISSED', 'note': 'asleep'}, format='json').status_code, 200)


# ───────────────────────── timing ─────────────────────────

class TimingTests(SafetyBase):
    def test_early_scheduled_dose_needs_a_reason(self):
        oid = self.med_order(frequency='Q6H').data['order_id']
        later = Task.objects.filter(order_id=oid).order_by('due_at')[1]                      # due in ~6 h
        r = self.complete(later.pk)
        self.assertEqual((r.status_code, r.data['code']), (409, 'timing_warning'))
        self.assertEqual(r.data['timing_warnings'][0]['code'], 'early_dose')
        r = self.complete(later.pk, timing_reason='patient going for a scan')
        self.assertEqual(r.status_code, 200, r.data)
        c = TaskCompletion.objects.get(task=later)
        self.assertEqual((c.timing_reason, c.timing_warnings[0]['code']), ('patient going for a scan', 'early_dose'))
        self.assertIn('TIMING_OVERRIDE', self.event_kinds())

    def test_on_time_scheduled_dose_has_no_warning(self):
        t = self.first_task(self.med_order(frequency='Q6H').data['order_id'])
        self.assertEqual(self.complete(t.pk).status_code, 200)

    def test_duplicate_dose_of_the_same_medicine_warns(self):
        a = self.first_task(self.med_order().data['order_id'])
        b = self.first_task(self.med_order().data['order_id'])                               # same medicine, second order
        self.assertEqual(self.complete(a.pk).status_code, 200)
        r = self.complete(b.pk)
        self.assertEqual((r.status_code, r.data['timing_warnings'][0]['code']), (409, 'too_soon'))
        self.assertEqual(self.complete(b.pk, timing_reason='second order was for a different site').status_code, 200)

    def test_an_undone_dose_does_not_count_as_a_duplicate(self):
        a = self.first_task(self.med_order().data['order_id'])
        cid = self.complete(a.pk).data['completion']['completion_id']
        self.nur.post(f'/api/nurse/completions/{cid}/undo/', {'reason': 'wrong bed'}, format='json')
        b = self.first_task(self.med_order().data['order_id'])
        self.assertEqual(self.complete(b.pk).status_code, 200)

    def test_prn_daily_maximum(self):
        oid = self.med_order(frequency='SOS', prn_reason='PAIN', max_doses_per_day=2).data['order_id']
        give = lambda **kw: self.nur.post(f'/api/nurse/orders/{oid}/give-prn/', {'checks': ALL_CHECKS, **kw}, format='json')
        now = timezone.now()
        self.assertEqual(give(done_at=(now - timedelta(hours=5)).isoformat()).status_code, 201)
        self.assertEqual(give(done_at=(now - timedelta(hours=3)).isoformat()).status_code, 201)
        r = give(done_at=now.isoformat())
        self.assertEqual((r.status_code, r.data['timing_warnings'][0]['code']), (409, 'prn_max_reached'))
        self.assertEqual(Task.objects.filter(order_id=oid).count(), 2)                       # the rejected attempt left nothing behind
        self.assertEqual(give(done_at=now.isoformat(), timing_reason='severe pain, doctor phoned').status_code, 201)

    def test_prn_without_a_maximum_is_not_capped(self):
        oid = self.med_order(frequency='SOS', prn_reason='PAIN').data['order_id']
        now = timezone.now()
        for h in (6, 4, 2):
            r = self.nur.post(f'/api/nurse/orders/{oid}/give-prn/', {'checks': ALL_CHECKS, 'done_at': (now - timedelta(hours=h)).isoformat()}, format='json')
            self.assertEqual(r.status_code, 201, r.data)


# ───────────────────────── controlled drugs ─────────────────────────

class ControlledDrugTests(SafetyBase):
    def setUp(self):
        super().setUp()
        self.w.med.generic_name = ''
        self.w.med.save()
        self.controlled()
        self.t = self.first_task(self.med_order(dose_quantity='2').data['order_id'])

    def test_flag_is_set_by_the_pharmacist_and_audited(self):
        m = make_medicine(self.w.branch, 'Morphine')
        r = self.ph().patch(f'/api/pharmacist/medicines/{m.pk}/update/', {'is_controlled': True}, format='json')
        self.assertIn(r.status_code, (200, 202), r.data)
        m.refresh_from_db()
        self.assertTrue(m.is_controlled)
        self.assertTrue(AuditLog.objects.filter(module='Pharmacy', description__contains='controlled flag').exists())
        # leaving the flag out of a later PATCH does not reset it; a non-pharmacist cannot change it
        self.ph().patch(f'/api/pharmacist/medicines/{m.pk}/update/', {'strength': '5mg'}, format='json')
        m.refresh_from_db()
        self.assertTrue(m.is_controlled)
        self.assertEqual(self.nur.patch(f'/api/pharmacist/medicines/{m.pk}/update/', {'is_controlled': False}, format='json').status_code, 403)
        # creating a controlled medicine
        r = self.ph().post('/api/pharmacist/medicines/create/', {'name': 'Fentanyl', 'default_route': 'IV', 'is_controlled': True}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertTrue(r.data['medicine']['is_controlled'])

    def test_cannot_be_given_without_a_witness(self):
        r = self.complete(self.t.pk)
        self.assertEqual((r.status_code, r.data['code']), (409, 'cosign_required'))
        self.t.refresh_from_db()
        self.assertEqual(self.t.status, 'PENDING')
        self.assertFalse(ControlledDrugRegister.objects.exists())

    def test_witness_must_be_a_different_valid_nurse_of_the_branch(self):
        cases = {
            'cosign_same_user': {'username': self.w.nurse.username, 'password': 'Pass#12345'},
            'cosign_invalid': self.cosign(password='wrong'),
            'cosign_required': {'username': self.w.nurse2.username, 'password': ''},
        }
        for code, cs in cases.items():
            r = self.complete(self.t.pk, cosign=cs)
            self.assertEqual(r.data['code'], code)
        doctor_as_witness = {'username': self.w.doc_user.username, 'password': 'Pass#12345'}
        self.assertEqual(self.complete(self.t.pk, cosign=doctor_as_witness).data['code'], 'cosign_not_nurse')
        other, _ = make_staff(make_branch('KOL'), 'Nurse')
        self.assertEqual(self.complete(self.t.pk, cosign={'username': other.username, 'password': 'Pass#12345'}).data['code'], 'cosign_not_nurse')
        self.nurse2_off = self.w.nurse2
        self.nurse2_off.is_active = False
        self.nurse2_off.save()
        self.assertEqual(self.complete(self.t.pk, cosign=self.cosign()).data['code'], 'cosign_invalid')
        self.assertFalse(ControlledDrugRegister.objects.exists())

    def test_failed_cosign_attempts_are_throttled(self):
        for _ in range(5):
            self.assertEqual(self.complete(self.t.pk, cosign=self.cosign(password='nope')).data['code'], 'cosign_invalid')
        r = self.complete(self.t.pk, cosign=self.cosign())                                     # even the right password is refused now
        self.assertEqual((r.status_code, r.data['code']), (429, 'cosign_locked'))

    def test_given_with_a_witness_writes_the_register_entry(self):
        r = self.complete(self.t.pk, cosign=self.cosign(), wastage_note='1 ml wasted')
        self.assertEqual(r.status_code, 200, r.data)
        c = TaskCompletion.objects.get(task=self.t)
        self.assertEqual((c.cosigned_by, c.wastage_note), (self.w.nurse2, '1 ml wasted'))
        e = ControlledDrugRegister.objects.get(completion=c)
        self.assertEqual((e.given_by, e.witness, e.patient, e.consultation, e.dose_quantity, e.voided),
                         (self.w.nurse, self.w.nurse2, self.w.patient, self.w.cons, 2, False))
        self.assertEqual(e.stay, self.w.stay)
        self.assertEqual(e.wastage_note, '1 ml wasted')
        self.assertIn('Paracetamol', e.medicine_name)
        self.assertIsNone(e.batch)                                                              # batch is filled once Stage 4 deducts stock
        self.assertIn('CONTROLLED_GIVEN', self.event_kinds())
        self.assertTrue(AuditLog.objects.filter(module='Clinical', description__contains='Controlled-drug register').exists())

    def test_prn_controlled_dose_needs_a_witness_too(self):
        oid = self.med_order(frequency='SOS', prn_reason='PAIN').data['order_id']
        url = f'/api/nurse/orders/{oid}/give-prn/'
        r = self.nur.post(url, {'checks': ALL_CHECKS}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (409, 'cosign_required'))
        self.assertEqual(Task.objects.filter(order_id=oid).count(), 0)
        self.assertEqual(self.nur.post(url, {'checks': ALL_CHECKS, 'cosign': self.cosign()}, format='json').status_code, 201)

    def test_undoing_keeps_the_register_row_but_voids_it(self):
        cid = self.complete(self.t.pk, cosign=self.cosign()).data['completion']['completion_id']
        r = self.nur.post(f'/api/nurse/completions/{cid}/undo/', {'reason': 'charted on wrong patient'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        e = ControlledDrugRegister.objects.get()
        self.assertTrue(e.voided and e.void_reason == 'charted on wrong patient' and e.voided_at)
        self.assertIn('CONTROLLED_VOIDED', self.event_kinds())

    def test_ordinary_medicines_write_no_register_entry(self):
        self.w.med.is_controlled = False
        self.w.med.save()
        t = self.first_task(self.med_order().data['order_id'])
        self.assertEqual(self.complete(t.pk).status_code, 200)
        self.assertFalse(ControlledDrugRegister.objects.exists())

    def test_tasks_tell_the_screen_a_witness_is_needed(self):
        self.assertTrue(self.nur.get('/api/nurse/tasks/', {'state': 'all'}).data['tasks'][0]['is_controlled'])


class RegisterReportTests(SafetyBase):
    def setUp(self):
        super().setUp()
        self.controlled()
        for _ in range(2):
            t = self.first_task(self.med_order().data['order_id'])
            self.complete(t.pk, cosign=self.cosign(), timing_reason='second order')

    def test_pharmacist_and_manager_can_read_the_register(self):
        for who in (self.w.pharm, self.w.manager):
            r = client(who).get('/api/clinical/controlled-register/')
            self.assertEqual((r.status_code, r.data['count']), (200, 2))
        self.assertEqual(r.data['doses_by_medicine'], {r.data['results'][0]['medicine_name']: 2})
        row = r.data['results'][0]
        for key in ('given_by_name', 'witness_name', 'dose_quantity', 'wastage_note', 'patient_name', 'given_at'):
            self.assertIn(key, row)

    def test_doctor_nurse_and_others_cannot(self):
        rec, _ = make_staff(self.w.branch, 'Receptionist')
        for who in (self.w.doc_user, self.w.nurse, rec):
            self.assertEqual(client(who).get('/api/clinical/controlled-register/').status_code, 403)

    def test_branch_scoped(self):
        ph2, _ = make_staff(make_branch('KOL'), 'Pharmacist')
        self.assertEqual(client(ph2).get('/api/clinical/controlled-register/').data['count'], 0)

    def test_filters_voided_and_csv(self):
        e = ControlledDrugRegister.objects.first()
        e.voided, e.void_reason = True, 'x'
        e.save()
        ph = self.ph()
        self.assertEqual(ph.get('/api/clinical/controlled-register/').data['count'], 1)
        self.assertEqual(ph.get('/api/clinical/controlled-register/', {'include_voided': 1}).data['count'], 2)
        self.assertEqual(ph.get('/api/clinical/controlled-register/', {'q': 'zzz'}).data['count'], 0)
        self.assertEqual(ph.get('/api/clinical/controlled-register/', {'medicine': 'abc'}).status_code, 400)
        csv = ph.get('/api/clinical/controlled-register/', {'export': 'csv', 'include_voided': 1})
        self.assertEqual(csv['Content-Type'], 'text/csv')
        self.assertEqual(len(csv.content.decode().strip().splitlines()), 3)

    def test_pharmacist_and_manager_are_alerted(self):
        for who in (self.w.pharm, self.w.manager):
            kinds = {a['type'] for a in client(who).get('/api/clinical/alerts/').data['alerts']}
            self.assertIn('CONTROLLED_GIVEN', kinds)
        ph2, _ = make_staff(make_branch('KOL'), 'Pharmacist')
        self.assertEqual(client(ph2).get('/api/clinical/alerts/').data['alerts'], [])

    def test_receptionist_gets_no_alerts(self):
        rec, _ = make_staff(self.w.branch, 'Receptionist')
        self.assertEqual(client(rec).get('/api/clinical/alerts/').status_code, 403)


# ───────────────────────── privacy ─────────────────────────

class NursePrivacyTests(SafetyBase):
    def test_no_price_fields_in_any_new_nurse_response(self):
        make_allergy(self.w, 'Penicillin')
        self.controlled()
        self.med_order(allergy_override_reason='ok')
        self.nur.post('/api/nurse/allergies/', {'consultation': self.w.cons.pk, 'substance': 'Latex'}, format='json')
        for url in ('/api/nurse/tasks/?state=all', f'/api/nurse/patients/{self.w.cons.pk}/chart/', '/api/nurse/alerts/',
                    f'/api/nurse/allergies/?consultation={self.w.cons.pk}', '/api/nurse/medicines/',
                    f'/api/nurse/allergy-check/?consultation={self.w.cons.pk}&medicine={self.w.med.pk}'):
            body = json.loads(json.dumps(self.nur.get(url).data, default=str))
            self.assertEqual([k for k in keys(body) if any(w in k.lower() for w in MONEY_WORDS)], [], url)
