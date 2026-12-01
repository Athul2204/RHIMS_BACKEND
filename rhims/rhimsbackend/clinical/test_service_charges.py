"""
Stage 5B tests — doctor-visit and nursing charges held on the stay account.

    python manage.py test clinical.test_service_charges
"""
import io
import json
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from administration.models import AuditLog
from clinical import service_charges as sc
from clinical.models import (
    ChargeJobRun, DoctorVisitLog, DoctorVisitChargeSetting, DoctorVisitTariff, NursingChargeLog, NursingService, NursingTariff, SafetyEvent,
    SafetyEventKind,
)
from clinical.test_support import World, make_branch, make_staff
from clinical.tests import ALL_CHECKS, MONEY_WORDS, client, keys
from doctor.models import Stay, StayStatus
from pharmacist.models import PharmacyBill

D = Decimal


def tariff_world(w, visit_fee='500', default_fee='300', daily='1000', gst='0', obs_daily=None):
    """Branch default visit fee, the doctor's own fee, IP (and optionally OBS) nursing tariff, one extra service."""
    DoctorVisitTariff.objects.create(branch=w.branch, doctor=None, fee=D(default_fee), gst_percentage=D(gst))
    if visit_fee is not None:
        DoctorVisitTariff.objects.create(branch=w.branch, doctor=w.doc, fee=D(visit_fee), gst_percentage=D(gst))
    # CR-1 / D54a: visit charging is OFF by default. These older tests prove the charging maths, so the test doctor is
    # switched ON here (fixture only). The OFF behaviour is tested in pharmacist/test_cr1_visit_charging.py.
    DoctorVisitChargeSetting.objects.update_or_create(branch=w.branch, doctor=w.doc, doctor_key=w.doc.pk, guest_key=0,
                                                      defaults={'visit_charge_enabled': True})
    NursingTariff.objects.create(branch=w.branch, stay_type='IP', daily_charge=D(daily), gst_percentage=D(gst))
    if obs_daily:
        NursingTariff.objects.create(branch=w.branch, stay_type='OBSERVATION', daily_charge=D(obs_daily), gst_percentage=D(gst))
    return NursingService.objects.create(branch=w.branch, name='Catheter care', price=D('150'), gst_percentage=D(gst))


class Base(TestCase):
    def setUp(self):
        self.w = World()
        self.w.admin, _ = make_staff(self.w.branch, 'Admin')
        self.w.recep, _ = make_staff(self.w.branch, 'Receptionist')
        self.nur, self.nur2 = client(self.w.nurse), client(self.w.nurse2)
        self.ph, self.doc, self.adm = client(self.w.pharm), client(self.w.doc_user), client(self.w.admin)
        self.rec, self.mgr = client(self.w.recep), client(self.w.manager)

    def visit(self, who=None, **body):
        body.setdefault('consultation', self.w.cons.pk)
        body.setdefault('doctor', self.w.doc.pk)
        return (who or self.nur).post('/api/nurse/doctor-visits/', body, format='json')

    def service(self, who=None, svc=None, **body):
        body.setdefault('consultation', self.w.cons.pk)
        body.setdefault('service', svc.pk)
        return (who or self.nur).post('/api/nurse/nursing-services/', body, format='json')

    def run_job(self, now=None):
        return sc.run_daily_nursing_job(now)

    def daily_lines(self):
        return NursingChargeLog.objects.filter(consultation=self.w.cons, kind='DAILY')


# ───────────────────────── tariffs (admin) ─────────────────────────

class TariffTests(Base):
    def test_admin_crud_visit_tariff_with_branch_default_and_audit(self):
        r = self.adm.post('/api/clinical/tariffs/doctor-visits/', {'fee': '250', 'gst_percentage': '5'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertTrue(r.data['is_default'])
        r2 = self.adm.post('/api/clinical/tariffs/doctor-visits/', {'doctor': self.w.doc.pk, 'fee': '600'}, format='json')
        self.assertEqual(r2.status_code, 201, r2.data)
        self.assertEqual(r2.data['gst_percentage'], '0.00')                       # default 0
        self.assertEqual(len(self.adm.get('/api/clinical/tariffs/doctor-visits/').data['results']), 2)
        r3 = self.adm.patch(f"/api/clinical/tariffs/doctor-visits/{r2.data['tariff_id']}/", {'fee': '650'}, format='json')
        self.assertEqual((r3.status_code, r3.data['fee']), (200, '650.00'))
        self.assertEqual(self.adm.delete(f"/api/clinical/tariffs/doctor-visits/{r2.data['tariff_id']}/").status_code, 204)
        log = AuditLog.objects.filter(module='Clinical', description__contains='Doctor-visit tariff').order_by('log_id')
        self.assertGreaterEqual(log.count(), 4)                                    # create, create, update, delete
        self.assertTrue(any('before:' in a.description and 'after:' in a.description for a in log))

    def test_duplicate_default_and_duplicate_doctor_blocked(self):
        self.adm.post('/api/clinical/tariffs/doctor-visits/', {'fee': '100'}, format='json')
        self.assertEqual(self.adm.post('/api/clinical/tariffs/doctor-visits/', {'fee': '120'}, format='json').status_code, 409)
        self.adm.post('/api/clinical/tariffs/doctor-visits/', {'doctor': self.w.doc.pk, 'fee': '100'}, format='json')
        self.assertEqual(self.adm.post('/api/clinical/tariffs/doctor-visits/', {'doctor': self.w.doc.pk, 'fee': '9'}, format='json').status_code, 409)

    def test_nursing_tariff_per_stay_type_and_service_crud(self):
        for st, amt in (('IP', '900'), ('OBSERVATION', '600')):
            r = self.adm.post('/api/clinical/tariffs/nursing/', {'stay_type': st, 'daily_charge': amt}, format='json')
            self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(self.adm.post('/api/clinical/tariffs/nursing/', {'stay_type': 'IP', 'daily_charge': '1'}, format='json').status_code, 409)
        self.assertEqual(self.adm.post('/api/clinical/tariffs/nursing/', {'stay_type': 'ICU', 'daily_charge': '1'}, format='json').status_code, 400)
        s = self.adm.post('/api/clinical/tariffs/nursing-services/', {'name': 'Nebulisation', 'price': '80', 'gst_percentage': '12'}, format='json')
        self.assertEqual(s.status_code, 201, s.data)
        self.assertEqual(self.adm.post('/api/clinical/tariffs/nursing-services/', {'name': 'nebulisation', 'price': '80'}, format='json').status_code, 409)

    def test_validation_rejects_bad_money(self):
        for body in ({'fee': '-5'}, {'fee': 'abc'}, {'fee': ''}, {'fee': '10', 'gst_percentage': '150'}, {'fee': '99999999'}):
            self.assertEqual(self.adm.post('/api/clinical/tariffs/doctor-visits/', body, format='json').status_code, 400, body)

    def test_only_admin_and_branch_scoped(self):
        for who in (self.nur, self.ph, self.doc, self.rec, self.mgr):
            self.assertEqual(who.get('/api/clinical/tariffs/nursing/').status_code, 403)
            self.assertEqual(who.post('/api/clinical/tariffs/nursing/', {'stay_type': 'IP', 'daily_charge': '1'}, format='json').status_code, 403)
        t = NursingTariff.objects.create(branch=self.w.branch, stay_type='IP', daily_charge=D('100'))
        other_admin, _ = make_staff(make_branch('KOC'), 'Admin')
        oc = client(other_admin)
        self.assertEqual(oc.get('/api/clinical/tariffs/nursing/').data['results'], [])
        self.assertEqual(oc.patch(f'/api/clinical/tariffs/nursing/{t.pk}/', {'daily_charge': '1'}, format='json').status_code, 404)
        self.assertEqual(oc.delete(f'/api/clinical/tariffs/nursing/{t.pk}/').status_code, 404)

    def test_group_admin_must_name_a_branch(self):
        su = User.objects.create_superuser('root', 'r@example.com', 'Pass#12345')
        c = client(su)
        self.assertEqual(c.post('/api/clinical/tariffs/nursing/', {'stay_type': 'IP', 'daily_charge': '10'}, format='json').status_code, 400)
        r = c.post('/api/clinical/tariffs/nursing/', {'stay_type': 'IP', 'daily_charge': '10', 'branch': self.w.branch.pk}, format='json')
        self.assertEqual(r.status_code, 201, r.data)

    def test_service_with_entries_is_protected_from_delete(self):
        svc = tariff_world(self.w)
        self.assertEqual(self.service(svc=svc).status_code, 201)
        r = self.adm.delete(f'/api/clinical/tariffs/nursing-services/{svc.pk}/')
        self.assertEqual((r.status_code, r.data['code']), (409, 'in_use'))
        self.assertTrue(NursingService.objects.filter(pk=svc.pk).exists())
        self.assertEqual(self.adm.patch(f'/api/clinical/tariffs/nursing-services/{svc.pk}/', {'is_active': False}, format='json').status_code, 200)

    def test_doctor_options_lists_branch_doctors(self):
        r = self.adm.get('/api/clinical/tariffs/doctor-options/')
        self.assertEqual([d['doctor_id'] for d in r.data['results']], [self.w.doc.pk])


# ───────────────────────── doctor visits ─────────────────────────

class DoctorVisitTests(Base):
    def test_visit_uses_doctor_fee_and_is_audited(self):
        tariff_world(self.w, visit_fee='500', default_fee='300')
        r = self.visit(note='ward round')
        self.assertEqual(r.status_code, 201, r.data)
        v = DoctorVisitLog.objects.get()
        self.assertEqual((v.amount, v.tariff_source, v.stay_id, v.recorded_by_id), (D('500.00'), 'DOCTOR', self.w.stay.pk, self.w.nurse.pk))
        self.assertIn('Dr.', v.doctor_name)
        a = AuditLog.objects.filter(description__contains=f'Doctor visit #{v.pk}').get()
        self.assertEqual(a.user_id, self.w.nurse.pk)

    def test_falls_back_to_branch_default(self):
        tariff_world(self.w, visit_fee=None, default_fee='300')
        self.assertEqual(self.visit().status_code, 201)
        v = DoctorVisitLog.objects.get()
        self.assertEqual((v.amount, v.tariff_source), (D('300.00'), 'BRANCH_DEFAULT'))

    def test_inactive_doctor_fee_falls_back_and_no_tariff_blocks(self):
        tariff_world(self.w)
        DoctorVisitTariff.objects.filter(doctor=self.w.doc).update(is_active=False)
        self.visit()
        self.assertEqual(DoctorVisitLog.objects.get().tariff_source, 'BRANCH_DEFAULT')
        DoctorVisitTariff.objects.all().update(is_active=False)
        r = self.visit()
        self.assertEqual((r.status_code, r.data['code']), (409, 'no_tariff'))
        self.assertEqual(DoctorVisitLog.objects.count(), 1)

    def test_gst_is_snapshotted_and_later_tariff_changes_do_not_move_it(self):
        tariff_world(self.w, visit_fee='500', gst='5')
        self.visit()
        v = DoctorVisitLog.objects.get()
        self.assertEqual((v.amount, v.gst_percentage, v.gst_amount, v.line_total), (D('500.00'), D('5.00'), D('25.00'), D('525.00')))
        DoctorVisitTariff.objects.filter(doctor=self.w.doc).update(fee=D('900'), gst_percentage=D('18'))
        v.refresh_from_db()
        self.assertEqual((v.amount, v.gst_amount, v.line_total), (D('500.00'), D('25.00'), D('525.00')))

    def test_gst_rounds_half_up_to_two_places(self):
        tariff_world(self.w, visit_fee='333.33', gst='5')                      # 16.6665 -> 16.67
        self.visit()
        v = DoctorVisitLog.objects.get()
        self.assertEqual((v.gst_amount, v.line_total), (D('16.67'), D('350.00')))

    def test_idempotent_on_client_key(self):
        tariff_world(self.w)
        a, b = self.visit(client_key='k1'), self.visit(client_key='k1')
        self.assertEqual((a.status_code, b.status_code), (201, 200))
        self.assertEqual(DoctorVisitLog.objects.count(), 1)

    def test_guest_doctor_uses_branch_default(self):
        from administration.models import GuestDoctorProfile
        tariff_world(self.w, default_fee='350')
        g = GuestDoctorProfile.objects.create(branch=self.w.branch, full_name='Dr Visiting', phone='9876500000')
        # CR-1: guests are OFF by default too; this old test proves the charging maths, so switch the guest ON first.
        DoctorVisitChargeSetting.objects.create(branch=self.w.branch, guest_doctor=g, visit_charge_enabled=True)
        r = self.visit(doctor=None, guest_doctor=g.pk)
        self.assertEqual(r.status_code, 201, r.data)
        v = DoctorVisitLog.objects.get()
        self.assertEqual((v.amount, v.tariff_source, v.doctor_id, v.guest_doctor_id), (D('350.00'), 'BRANCH_DEFAULT', None, g.pk))

    def test_doctor_from_another_branch_and_missing_doctor_rejected(self):
        tariff_world(self.w)
        other_doc_user, other_doc = __import__('clinical.test_support', fromlist=['x']).make_doctor(make_branch('KOC'))
        self.assertEqual(self.visit(doctor=other_doc.pk).status_code, 400)
        self.assertEqual(self.visit(doctor=None).status_code, 400)
        self.assertEqual(self.visit(doctor='abc').status_code, 400)

    def test_time_rules(self):
        tariff_world(self.w)
        future = (timezone.now() + timedelta(hours=2)).isoformat()
        self.assertEqual(self.visit(visited_at=future).status_code, 400)
        started = timezone.now() - timedelta(days=1)
        Stay.objects.filter(pk=self.w.stay.pk).update(started_at=started)
        before_stay = (started - timedelta(hours=1)).isoformat()
        self.assertEqual(self.visit(visited_at=before_stay).status_code, 400)
        self.assertEqual(self.visit(visited_at=(timezone.now() - timedelta(minutes=5)).isoformat()).status_code, 201)

    def test_op_patient_without_stay_cannot_be_charged(self):
        tariff_world(self.w)
        Stay.objects.filter(pk=self.w.stay.pk).update(status=StayStatus.DISCHARGED, active_key=None)
        r = self.visit()
        self.assertEqual((r.status_code, r.data['code']), (409, 'no_active_stay'))

    def test_only_a_nurse_can_log(self):
        tariff_world(self.w)
        for who in (self.doc, self.ph, self.adm, self.rec):
            self.assertEqual(self.visit(who=who).status_code, 403)

    def test_nurse_of_another_branch_cannot_log(self):
        tariff_world(self.w)
        stranger, _ = make_staff(make_branch('KOC'), 'Nurse')
        self.assertEqual(self.visit(who=client(stranger)).status_code, 404)
        self.assertEqual(DoctorVisitLog.objects.count(), 0)

    def test_nurse_pick_list_has_no_money(self):
        tariff_world(self.w)
        r = self.nur.get(f'/api/nurse/service-charges/doctors/?consultation={self.w.cons.pk}')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['results'][0]['id'], self.w.doc.pk)
        self.assertEqual([k for k in keys(r.data) if any(m in k.lower() for m in MONEY_WORDS)], [])
        r = self.nur.get(f'/api/nurse/service-charges/services/?consultation={self.w.cons.pk}')
        self.assertEqual([s['name'] for s in r.data['results']], ['Catheter care'])
        self.assertEqual([k for k in keys(r.data) if any(m in k.lower() for m in MONEY_WORDS)], [])


# ───────────────────────── nursing services ─────────────────────────

class NursingServiceTests(Base):
    def test_service_priced_from_tariff_with_gst_snapshot(self):
        svc = tariff_world(self.w, gst='12')
        r = self.service(svc=svc, quantity='2')
        self.assertEqual(r.status_code, 201, r.data)
        n = NursingChargeLog.objects.get(kind='SERVICE')
        self.assertEqual((n.unit_price, n.quantity, n.amount, n.gst_amount, n.line_total), (D('150.00'), D('2.00'), D('300.00'), D('36.00'), D('336.00')))
        NursingService.objects.filter(pk=svc.pk).update(price=D('999'))
        n.refresh_from_db()
        self.assertEqual(n.amount, D('300.00'))

    def test_inactive_other_branch_and_bad_quantity_rejected(self):
        svc = tariff_world(self.w)
        other = NursingService.objects.create(branch=make_branch('KOC'), name='Other', price=D('10'))
        self.assertEqual(self.service(svc=other).status_code, 400)
        self.assertEqual(self.nur.post('/api/nurse/nursing-services/', {'consultation': self.w.cons.pk, 'service': 'x'}, format='json').status_code, 400)
        for q in ('0', '-1', '101', 'abc'):
            self.assertEqual(self.service(svc=svc, quantity=q).status_code, 400, q)
        NursingService.objects.filter(pk=svc.pk).update(is_active=False)
        self.assertEqual(self.service(svc=svc).status_code, 400)
        self.assertEqual(NursingChargeLog.objects.count(), 0)

    def test_date_rules_and_idempotency(self):
        svc = tariff_world(self.w)
        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        self.assertEqual(self.service(svc=svc, service_date=tomorrow).status_code, 400)
        self.assertEqual(self.service(svc=svc, service_date='2001-01-01').status_code, 400)
        self.assertEqual(self.service(svc=svc, client_key='s1').status_code, 201)
        self.assertEqual(self.service(svc=svc, client_key='s1').status_code, 200)
        self.assertEqual(NursingChargeLog.objects.filter(kind='SERVICE').count(), 1)

    def test_audited(self):
        svc = tariff_world(self.w)
        self.service(svc=svc)
        n = NursingChargeLog.objects.get()
        self.assertTrue(AuditLog.objects.filter(description__contains=f'Nursing service #{n.pk}', user=self.w.nurse).exists())


# ───────────────────────── nightly job: the daily nursing line ─────────────────────────

class DailyLineTests(Base):
    def setUp(self):
        super().setUp()
        tariff_world(self.w, daily='1000', gst='5')

    def test_one_line_per_day_and_job_is_idempotent(self):
        r1 = self.run_job()
        self.assertEqual((r1['created'], r1['status']), (1, 'OK'))
        self.assertEqual(self.run_job()['created'], 0)
        self.assertEqual(self.run_job()['created'], 0)
        line = self.daily_lines().get()
        self.assertEqual((line.amount, line.gst_amount, line.line_total, line.auto_generated, line.charge_date),
                         (D('1000.00'), D('50.00'), D('1050.00'), True, timezone.localdate()))
        self.assertIsNone(line.recorded_by_id)

    def test_catches_up_every_missed_day(self):
        Stay.objects.filter(pk=self.w.stay.pk).update(started_at=timezone.now() - timedelta(days=3))
        self.assertEqual(self.run_job()['created'], 4)                          # 3 days ago .. today
        self.assertEqual(sorted(l.charge_date for l in self.daily_lines()),
                         [timezone.localdate() - timedelta(days=i) for i in (3, 2, 1, 0)])
        self.assertEqual(self.run_job()['created'], 0)

    def test_next_midnight_adds_the_next_day(self):
        self.run_job()
        tomorrow = timezone.now() + timedelta(days=1)
        self.assertEqual(self.run_job(tomorrow)['created'], 1)
        self.assertEqual(self.daily_lines().count(), 2)

    def test_voided_day_is_not_recreated(self):
        self.run_job()
        line = self.daily_lines().get()
        self.assertEqual(self.nur.post(f'/api/nurse/service-charges/nursing/{line.pk}/void/', {'reason': 'patient not nursed today'}, format='json').status_code, 200)
        self.assertEqual(self.run_job()['created'], 0)
        self.assertEqual(self.daily_lines().count(), 1)

    def test_observation_has_its_own_tariff_and_conversion_does_not_double_charge(self):
        NursingTariff.objects.create(branch=self.w.branch, stay_type='OBSERVATION', daily_charge=D('400'))
        Stay.objects.filter(pk=self.w.stay.pk).update(stay_type='OBSERVATION', stay_number='OBS-0001')
        self.run_job()
        self.assertEqual(self.daily_lines().get().unit_price, D('400.00'))
        from doctor.services import stay_engine
        ip = stay_engine.convert_to_ip(self.w.stay.pk, self.w.doc_user, 'sicker')
        self.assertEqual(self.run_job()['created'], 0)                          # today's line already exists for this account
        self.assertEqual(self.daily_lines().count(), 1)
        self.assertEqual(ip.stay_type, 'IP')
        later = timezone.now() + timedelta(days=1)
        self.run_job(later)
        self.assertEqual(sorted(l.unit_price for l in self.daily_lines()), [D('400.00'), D('1000.00')])   # OBS day, then IP day

    def test_no_tariff_means_no_line_and_is_reported(self):
        NursingTariff.objects.all().delete()
        r = self.run_job()
        self.assertEqual((r['created'], r['no_tariff'], r['status']), (0, 1, 'OK'))
        self.assertEqual(self.daily_lines().count(), 0)
        NursingTariff.objects.create(branch=self.w.branch, stay_type='IP', daily_charge=D('700'))
        self.assertEqual(self.run_job()['created'], 1)                          # picked up once the tariff exists

    def test_closed_stays_get_no_lines(self):
        Stay.objects.filter(pk=self.w.stay.pk).update(status=StayStatus.DISCHARGED, active_key=None)
        self.assertEqual(self.run_job()['stays'], 0)

    def test_records_last_run(self):
        self.assertEqual(sc.job_status()['status'], 'NEVER_RUN')
        self.run_job()
        st = sc.job_status()
        self.assertEqual(st['status'], 'OK')
        self.assertIsNotNone(st['last_run_at'])
        self.assertIsNotNone(st['last_success_at'])

    def test_failure_raises_alert_continues_with_other_stays_and_marks_failed(self):
        from clinical.test_support import admit, make_consultation, make_doctor, make_patient
        p2 = make_patient(self.w.branch)
        c2 = make_consultation(p2, self.w.doc_user, self.w.doc, self.w.branch)
        s2 = admit(c2, self.w.doc_user)
        real = sc.ensure_daily_lines

        def flaky(stay, upto=None):
            if stay.pk == self.w.stay.pk:
                raise RuntimeError('boom')
            return real(stay, upto)

        with mock.patch.object(sc, 'ensure_daily_lines', side_effect=flaky):
            r = self.run_job()
        self.assertEqual((r['failed'], r['created'], r['status']), (1, 1, 'FAILED'))
        self.assertTrue(NursingChargeLog.objects.filter(consultation=c2, kind='DAILY').exists())
        ev = SafetyEvent.objects.get(kind=SafetyEventKind.CHARGE_JOB_FAILED)
        self.assertEqual(ev.branch_id, self.w.branch.pk)
        self.assertIn(self.w.stay.stay_number, ev.message)
        self.assertEqual(sc.job_status()['status'], 'FAILED')
        # the pharmacist sees it in the in-app alerts
        alerts = self.ph.get('/api/clinical/alerts/').data['alerts']
        self.assertTrue(any(a['type'] == 'CHARGE_JOB_FAILED' for a in alerts))
        # next successful run clears the failed status and the missed line is caught up
        self.assertEqual(self.run_job()['status'], 'OK')
        self.assertEqual(self.daily_lines().count(), 1)
        # repeated failures do not flood alerts
        with mock.patch.object(sc, 'ensure_daily_lines', side_effect=RuntimeError('again')):
            self.run_job()
            self.run_job()
        self.assertEqual(SafetyEvent.objects.filter(kind=SafetyEventKind.CHARGE_JOB_FAILED, consultation=self.w.cons).count(), 1)

    def test_management_command(self):
        out = io.StringIO()
        call_command('generate_daily_nursing_charges', stdout=out)
        self.assertIn('1 daily line(s) created', out.getvalue())
        out = io.StringIO()
        call_command('generate_daily_nursing_charges', stdout=out)
        self.assertIn('0 daily line(s) created', out.getvalue())
        with mock.patch.object(sc, 'ensure_daily_lines', side_effect=RuntimeError('x')):
            with self.assertRaises(CommandError):
                call_command('generate_daily_nursing_charges', stdout=io.StringIO())
        with mock.patch.object(sc, 'run_daily_nursing_job', side_effect=RuntimeError('db gone')):
            with self.assertRaises(CommandError):
                call_command('generate_daily_nursing_charges', stdout=io.StringIO())
        self.assertEqual(ChargeJobRun.objects.get().last_status, 'FAILED')

    def test_opening_the_stay_list_tops_up_for_a_nurse(self):
        self.assertEqual(self.daily_lines().count(), 0)
        r = self.nur.get(f'/api/nurse/stays/{self.w.stay.pk}/service-charges/')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.daily_lines().count(), 1)
        self.nur.get(f'/api/nurse/stays/{self.w.stay.pk}/service-charges/')
        self.assertEqual(self.daily_lines().count(), 1)

    def test_nurse_confirms_adjusts_and_voids(self):
        self.run_job()
        line = self.daily_lines().get()
        base = f'/api/nurse/service-charges/nursing/{line.pk}'
        r = self.nur2.post(f'{base}/confirm/')                                  # any nurse of the branch may
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(r.data['confirmed'])
        self.assertEqual(self.nur.post(f'{base}/adjust/', {'quantity': '0.5'}, format='json').status_code, 400)   # reason mandatory
        r = self.nur.post(f'{base}/adjust/', {'quantity': '0.5', 'reason': 'admitted at noon'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        line.refresh_from_db()
        self.assertEqual((line.quantity, line.amount, line.gst_amount, line.line_total, line.adjusted),
                         (D('0.50'), D('500.00'), D('25.00'), D('525.00'), True))
        a = AuditLog.objects.filter(description__contains=f'Daily nursing line #{line.pk} adjusted').get()
        self.assertIn('before: qty 1.00', a.description)
        self.assertIn('after: qty 0.50', a.description)
        for q in ('0', '6', 'x'):
            self.assertEqual(self.nur.post(f'{base}/adjust/', {'quantity': q, 'reason': 'r'}, format='json').status_code, 400, q)
        self.assertEqual(self.nur.post(f'{base}/void/'.replace('/nursing/', '/nursing/'), {'reason': 'wrong day'}, format='json').status_code, 200)
        line.refresh_from_db()
        self.assertTrue(line.voided)
        self.assertEqual(self.nur.post(f'{base}/confirm/').status_code, 400)    # a voided line can't be confirmed
        self.assertEqual(self.nur.post(f'{base}/adjust/', {'quantity': '1', 'reason': 'r'}, format='json').status_code, 400)

    def test_extra_service_cannot_be_adjusted_or_confirmed(self):
        svc = NursingService.objects.get()
        self.service(svc=svc)
        n = NursingChargeLog.objects.get(kind='SERVICE')
        self.assertEqual(self.nur.post(f'/api/nurse/service-charges/nursing/{n.pk}/adjust/', {'quantity': '1', 'reason': 'x'}, format='json').status_code, 400)
        self.assertEqual(self.nur.post(f'/api/nurse/service-charges/nursing/{n.pk}/confirm/').status_code, 400)

    def test_only_nurses_confirm_and_adjust(self):
        self.run_job()
        line = self.daily_lines().get()
        for who in (self.ph, self.doc, self.adm, self.rec):
            self.assertEqual(who.post(f'/api/nurse/service-charges/nursing/{line.pk}/confirm/').status_code, 403)

    def test_nurse_of_another_branch_cannot_touch_the_line(self):
        self.run_job()
        line = self.daily_lines().get()
        stranger = client(make_staff(make_branch('KOC'), 'Nurse')[0])
        self.assertEqual(stranger.post(f'/api/nurse/service-charges/nursing/{line.pk}/confirm/').status_code, 404)
        self.assertEqual(stranger.post(f'/api/nurse/service-charges/nursing/{line.pk}/void/', {'reason': 'x'}, format='json').status_code, 404)


# ───────────────────────── voids (R9, D15, D69) ─────────────────────────

class VoidTests(Base):
    def setUp(self):
        super().setUp()
        self.svc = tariff_world(self.w, gst='5')
        self.visit(client_key='v')
        self.v = DoctorVisitLog.objects.get()

    def url(self, kind, pk):
        return f'/api/nurse/service-charges/{kind}/{pk}/void/'

    def test_nurse_voids_own_entry_row_is_kept(self):
        r = self.nur.post(self.url('visit', self.v.pk), {'reason': 'wrong doctor'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.v.refresh_from_db()
        self.assertEqual((self.v.voided, self.v.void_reason, self.v.voided_by_id), (True, 'wrong doctor', self.w.nurse.pk))
        self.assertEqual(DoctorVisitLog.objects.count(), 1)                    # never deleted
        self.assertEqual(sc.held_totals(self.w.cons.pk)['doctor_visits']['count'], 0)

    def test_reason_is_mandatory(self):
        for body in ({}, {'reason': ''}, {'reason': '   '}):
            self.assertEqual(self.nur.post(self.url('visit', self.v.pk), body, format='json').status_code, 400)
            self.assertEqual(self.ph.post(self.url('visit', self.v.pk), body, format='json').status_code, 400)
        self.v.refresh_from_db()
        self.assertFalse(self.v.voided)

    def test_nurse_cannot_void_another_nurses_entry_but_pharmacist_can(self):
        r = self.nur2.post(self.url('visit', self.v.pk), {'reason': 'x'}, format='json')
        self.assertEqual(r.status_code, 403)
        r = self.ph.post(self.url('visit', self.v.pk), {'reason': 'duplicate entry'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.v.refresh_from_db()
        self.assertEqual((self.v.voided_by_id, self.v.recorded_by_id), (self.w.pharm.pk, self.w.nurse.pk))
        a = AuditLog.objects.filter(description__contains=f'Doctor visit #{self.v.pk} voided').get()
        self.assertEqual(a.user_id, self.w.pharm.pk)
        self.assertIn(self.w.nurse.get_full_name(), a.description)             # both people on record (D15)
        self.assertIn(self.w.pharm.get_full_name(), a.description)
        self.assertIn('duplicate entry', a.description)

    def test_other_roles_and_other_branch_pharmacist_cannot_void(self):
        for who in (self.doc, self.adm, self.rec, self.mgr):
            self.assertEqual(who.post(self.url('visit', self.v.pk), {'reason': 'x'}, format='json').status_code, 403)
        stranger = client(make_staff(make_branch('KOC'), 'Pharmacist')[0])
        self.assertEqual(stranger.post(self.url('visit', self.v.pk), {'reason': 'x'}, format='json').status_code, 404)

    def test_double_void_and_unknown_kind_and_missing(self):
        self.nur.post(self.url('visit', self.v.pk), {'reason': 'x'}, format='json')
        self.assertEqual(self.nur.post(self.url('visit', self.v.pk), {'reason': 'y'}, format='json').status_code, 400)
        self.assertEqual(self.nur.post(self.url('bogus', 1), {'reason': 'y'}, format='json').status_code, 404)
        self.assertEqual(self.ph.post(self.url('visit', 99999), {'reason': 'y'}, format='json').status_code, 404)

    def test_pharmacist_voids_a_nursing_service_line(self):
        self.service(svc=self.svc)
        n = NursingChargeLog.objects.get(kind='SERVICE')
        self.assertEqual(self.nur2.post(self.url('nursing', n.pk), {'reason': 'x'}, format='json').status_code, 403)
        self.assertEqual(self.ph.post(f'/api/clinical/service-charges/nursing/{n.pk}/void/', {'reason': 'not given'}, format='json').status_code, 200)
        n.refresh_from_db()
        self.assertTrue(n.voided)

    def test_any_nurse_may_void_the_auto_daily_line(self):
        self.run_job()
        line = self.daily_lines().get()
        self.assertEqual(self.nur2.post(self.url('nursing', line.pk), {'reason': 'discharged early'}, format='json').status_code, 200)

    def test_billed_line_is_locked_for_everyone(self):
        sc.mark_billed(self.w.cons.pk, 9001)
        for who in (self.nur, self.ph):
            r = who.post(self.url('visit', self.v.pk), {'reason': 'x'}, format='json')
            self.assertEqual((r.status_code, r.data['code']), (409, 'locked'))
        self.v.refresh_from_db()
        self.assertFalse(self.v.voided)


# ───────────────────────── held on the account, never on interim bills ─────────────────────────

class HeldNotBilledTests(Base):
    def setUp(self):
        super().setUp()
        self.svc = tariff_world(self.w, visit_fee='500', daily='1000', gst='5')

    def test_held_totals_have_separate_sections(self):
        self.visit()
        self.run_job()
        self.service(svc=self.svc)
        t = sc.held_totals(self.w.cons.pk)
        self.assertEqual((t['doctor_visits']['count'], t['doctor_visits']['amount'], t['doctor_visits']['gst'], t['doctor_visits']['total']),
                         (1, D('500.00'), D('25.00'), D('525.00')))
        self.assertEqual((t['nursing']['count'], t['nursing']['amount'], t['nursing']['total']), (2, D('1150.00'), D('1207.50')))
        self.assertEqual(t['grand_total'], D('1732.50'))

    @override_settings(NURSE_ADMINISTRATION_BILLING_ENABLED=True)
    def test_interim_treatment_bill_is_unaffected_by_held_charges(self):
        self.visit()
        self.run_job()
        self.service(svc=self.svc)
        before = PharmacyBill.objects.count()
        # a real bedside dose creates the treatment bill; the held charges must not appear on it
        o = self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'MEDICINE', 'medicine': self.w.med.pk,
                                                    'dose_quantity': '1', 'frequency': 'STAT'}, format='json')
        self.assertIn(o.status_code, (200, 201), o.data)
        from clinical.models import Task
        t = Task.objects.filter(order_id=o.data['order_id']).first()
        r = self.nur.post(f'/api/nurse/tasks/{t.pk}/complete/', {'outcome': 'DONE', 'checks': ALL_CHECKS}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        bills = PharmacyBill.objects.filter(consultation=self.w.cons, bill_kind='TREATMENT')
        self.assertEqual(bills.count(), 1)
        bill = bills.get()
        self.assertEqual(PharmacyBill.objects.count(), before + 1)
        self.assertEqual(bill.total_amount, D('2.00'))                          # only the tablet — no visit, no nursing
        self.assertEqual(bill.procedure_items.count() + bill.medicine_items.count() + bill.general_items.count(), 0)
        # the held charges are still held and untouched
        self.assertEqual(sc.held_totals(self.w.cons.pk)['grand_total'], D('1732.50'))
        self.assertFalse(DoctorVisitLog.objects.filter(billed_ref__isnull=False).exists())
        self.assertFalse(NursingChargeLog.objects.filter(billed_ref__isnull=False).exists())

    def test_discharge_pull_marks_lines_billed_once_and_excludes_voided(self):
        self.visit(client_key='a')
        self.visit(client_key='b')
        v2 = DoctorVisitLog.objects.get(client_key='b')
        self.ph.post(f'/api/clinical/service-charges/visit/{v2.pk}/void/', {'reason': 'dup'}, format='json')
        self.run_job()
        self.assertEqual(sc.mark_billed(self.w.cons.pk, 77), (1, 1))
        self.assertEqual(sc.mark_billed(self.w.cons.pk, 78), (0, 0))            # retry is safe
        self.assertEqual(DoctorVisitLog.objects.get(client_key='a').billed_ref, 77)
        self.assertIsNone(DoctorVisitLog.objects.get(client_key='b').billed_ref)  # voided line stays out
        self.assertEqual(sc.held_totals(self.w.cons.pk)['grand_total'], D('0'))
        self.assertTrue(AuditLog.objects.filter(description__contains='Held service charges moved to bill #77').exists())


# ───────────────────────── who sees what (R7) ─────────────────────────

class VisibilityTests(Base):
    def setUp(self):
        super().setUp()
        self.svc = tariff_world(self.w, visit_fee='500', daily='1000', gst='5')
        self.visit()
        self.service(svc=self.svc)
        self.run_job()
        self.url = f'/api/clinical/stays/{self.w.stay.pk}/service-charges/'

    def test_nurse_payload_has_no_prices_anywhere(self):
        for path in (f'/api/nurse/stays/{self.w.stay.pk}/service-charges/', self.url):
            r = self.nur.get(path)
            self.assertEqual(r.status_code, 200, r.data)
            bad = [k for k in keys(r.data) if any(m in k.lower() for m in MONEY_WORDS)]
            self.assertEqual(bad, [], bad)
            blob = json.dumps(r.data, default=str)
            for secret in ('500.00', '1000.00', '1050.00', '525.00', '150.00', '157.50'):
                self.assertNotIn(secret, blob)
            self.assertEqual(len(r.data['doctor_visits']), 1)
            self.assertEqual(len(r.data['nursing']), 2)
            self.assertNotIn('held_totals', r.data)
        for r in (self.nur.post(f'/api/nurse/service-charges/nursing/{NursingChargeLog.objects.filter(kind="DAILY").get().pk}/confirm/'),
                  self.visit(client_key='z'), self.service(svc=self.svc, client_key='y')):
            self.assertLess(r.status_code, 300)
            self.assertEqual([k for k in keys(r.data) if any(m in k.lower() for m in MONEY_WORDS)], [], r.data)

    def test_price_roles_see_prices_and_held_totals(self):
        for who in (self.doc, self.ph, self.rec, self.mgr, self.adm):
            r = self.who_get(who)
            self.assertEqual(r.status_code, 200, r.data)
            self.assertEqual(r.data['doctor_visits'][0]['fee'], '500.00')
            self.assertEqual(r.data['doctor_visits'][0]['line_total'], '525.00')
            self.assertEqual(r.data['held_totals']['doctor_visits']['total'], '525.00')
            self.assertEqual(r.data['held_totals']['nursing']['total'], str(D('1050.00') + D('157.50')))
            self.assertEqual(r.data['held_totals']['grand_total'], '1732.50')

    def who_get(self, who):
        return who.get(self.url)

    def test_voided_lines_are_listed_but_not_in_totals(self):
        v = DoctorVisitLog.objects.get()
        self.ph.post(f'/api/clinical/service-charges/visit/{v.pk}/void/', {'reason': 'x'}, format='json')
        r = self.ph.get(self.url)
        self.assertTrue(r.data['doctor_visits'][0]['voided'])
        self.assertEqual(r.data['held_totals']['doctor_visits']['count'], 0)

    def test_other_branch_and_other_doctor_get_404(self):
        koc = make_branch('KOC')
        for role in ('Nurse', 'Pharmacist', 'Receptionist', 'Manager'):
            self.assertEqual(client(make_staff(koc, role)[0]).get(self.url).status_code, 404, role)
        other_doc, _ = __import__('clinical.test_support', fromlist=['x']).make_doctor(self.w.branch)
        self.assertEqual(client(other_doc).get(self.url).status_code, 404)

    def test_unauthenticated_and_lab_roles_denied(self):
        from rest_framework.test import APIClient
        self.assertIn(APIClient().get(self.url).status_code, (401, 403))
        lab, _ = make_staff(self.w.branch, 'Lab Technician')
        self.assertEqual(client(lab).get(self.url).status_code, 403)

    def test_unknown_stay_404(self):
        self.assertEqual(self.ph.get('/api/clinical/stays/999999/service-charges/').status_code, 404)

    def test_observation_then_ip_shows_one_account(self):
        from doctor.services import stay_engine
        Stay.objects.filter(pk=self.w.stay.pk).update(stay_type='OBSERVATION', stay_number='OBS-0001')
        ip = stay_engine.convert_to_ip(self.w.stay.pk, self.w.doc_user, 'sicker')
        r = self.ph.get(f'/api/clinical/stays/{ip.pk}/service-charges/')
        self.assertEqual(len(r.data['doctor_visits']), 1)                       # the OBS-time visit follows the patient into IP
        self.assertEqual(r.data['stay']['stay_type'], 'IP')

    def test_overview_lists_active_stays_with_held_totals(self):
        for who in (self.ph, self.rec, self.mgr, self.adm):
            r = who.get('/api/clinical/service-charges/stays/')
            self.assertEqual(r.status_code, 200, r.data)
            row = r.data['results'][0]
            self.assertEqual((row['stay_id'], row['held_totals']['grand_total']), (self.w.stay.pk, '1732.50'))
            self.assertEqual(r.data['job']['status'], 'OK')
        for who in (self.nur, self.doc):
            self.assertEqual(who.get('/api/clinical/service-charges/stays/').status_code, 403)
        koc_pharm = client(make_staff(make_branch('KOC'), 'Pharmacist')[0])
        self.assertEqual(koc_pharm.get('/api/clinical/service-charges/stays/').data['results'], [])
        r = self.ph.get('/api/clinical/service-charges/stays/?search=zzzz')
        self.assertEqual(r.data['results'], [])

    def test_nurse_can_void_flag_is_per_user(self):
        r = self.nur.get(self.url)
        self.assertTrue(r.data['doctor_visits'][0]['can_void'])
        r = self.nur2.get(self.url)
        self.assertFalse(r.data['doctor_visits'][0]['can_void'])                # not her entry
        self.assertTrue(r.data['nursing'][0]['can_void'] or r.data['nursing'][1]['can_void'])   # the auto daily line
        r = self.ph.get(self.url)
        self.assertTrue(r.data['doctor_visits'][0]['can_void'])
