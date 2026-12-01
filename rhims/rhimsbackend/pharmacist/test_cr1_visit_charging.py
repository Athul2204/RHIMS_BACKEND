"""
CR-1 / D54a tests — doctor-visit charging is OPTIONAL, enabled per doctor by the admin (default OFF), snapshotted at logging time.

    python manage.py test pharmacist.test_cr1_visit_charging
"""
from decimal import Decimal

from administration.models import AuditLog, GuestDoctorProfile
from clinical import service_charges as sc
from clinical.models import DoctorVisitChargeSetting, DoctorVisitLog, DoctorVisitTariff
from clinical.test_service_charges import tariff_world
from clinical.test_support import make_branch, make_doctor, make_staff
from clinical.tests import client
from pharmacist.test_stay_billing import ON, StayBillBase
from pharmacist import stay_billing as sb

D = Decimal
URL = '/api/clinical/tariffs/visit-charging/'


@ON
class CR1Base(StayBillBase):
    def setUp(self):
        super().setUp()
        tariff_world(self.w, visit_fee='500', default_fee='300', daily='1000', gst='5')
        DoctorVisitChargeSetting.objects.all().delete()               # CR-1 default: every doctor OFF
        self.adm = client(self.w.admin)
        self.nur = client(self.w.nurse)
        self.other_user, self.other_doc = make_doctor(self.w.branch)

    def log(self, doctor=None, guest=None, **extra):
        body = {'consultation': self.w.cons.pk}
        if guest is not None:
            body['guest_doctor'] = guest.pk
        else:
            body['doctor'] = (doctor or self.w.doc).pk
        body.update(extra)
        r = self.nur.post('/api/nurse/doctor-visits/', body, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        return DoctorVisitLog.objects.order_by('-visit_id').first()

    def switch(self, doctor=None, guest=None, enabled=True, who=None):
        body = {'enabled': enabled}
        body['guest_doctor' if guest is not None else 'doctor'] = (guest or doctor or self.w.doc).pk
        return (who or self.adm).post(URL, body, format='json')

    def held(self):
        return sc.held_totals(self.w.cons.pk)['doctor_visits']


class ChargingRuleTests(CR1Base):
    def test_enabled_doctor_visit_creates_a_held_charge_at_the_doctors_fee(self):
        self.assertEqual(self.switch().status_code, 200)
        v = self.log()
        self.assertEqual((v.is_charged, v.amount, v.tariff_source), (True, D('500.00'), 'DOCTOR'))
        h = self.held()
        self.assertEqual((h['count'], h['amount'], h['gst'], h['total']), (1, D('500.00'), D('25.00'), D('525.00')))

    def test_disabled_doctor_visit_is_recorded_but_creates_no_charge(self):
        v = self.log()                                                # default OFF, no switch ever touched
        self.assertEqual((v.is_charged, v.amount, v.gst_amount, v.line_total, v.tariff_source), (False, 0, 0, 0, 'NOT_CHARGED'))
        self.assertEqual(self.held()['count'], 0)
        self.assertEqual(DoctorVisitLog.objects.count(), 1)           # the clinical record is unchanged
        a = AuditLog.objects.filter(description__contains=f'Doctor visit #{v.pk}').get()
        self.assertIn('no charge', a.description)
        s = sb.account_summary(self.w.cons)
        self.assertEqual((s['held'], s['held_doctor_visits']), (D('0.00'), D('0.00')))

    def test_a_disabled_doctor_needs_no_tariff_at_all(self):
        DoctorVisitTariff.objects.all().delete()
        self.assertEqual(self.log().is_charged, False)                # no 409 "no tariff" for an uncharged visit

    def test_enabled_doctor_without_a_personal_fee_uses_the_branch_default(self):
        self.switch(doctor=self.other_doc)                            # other doctor has no personal fee row
        v = self.log(doctor=self.other_doc)
        self.assertEqual((v.is_charged, v.amount, v.tariff_source), (True, D('300.00'), 'BRANCH_DEFAULT'))

    def test_the_branch_default_is_not_used_for_a_disabled_doctor(self):
        self.log(doctor=self.other_doc)
        self.assertEqual(self.held()['total'], D('0'))

    def test_enabled_but_no_fee_anywhere_still_blocks_with_the_old_message(self):
        DoctorVisitTariff.objects.all().delete()
        self.switch()
        r = self.nur.post('/api/nurse/doctor-visits/', {'consultation': self.w.cons.pk, 'doctor': self.w.doc.pk}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (409, 'no_tariff'))

    def test_guest_doctor_has_its_own_switch(self):
        g = GuestDoctorProfile.objects.create(branch=self.w.branch, full_name='Dr Visiting', phone='9876500001')
        self.assertFalse(self.log(guest=g).is_charged)
        self.assertEqual(self.switch(guest=g).status_code, 200)
        v = self.log(guest=g)
        self.assertEqual((v.is_charged, v.amount, v.tariff_source), (True, D('300.00'), 'BRANCH_DEFAULT'))

    def test_visits_logged_before_cr1_stay_charged(self):
        v = DoctorVisitLog.objects.create(branch=self.w.branch, stay=self.w.stay, consultation=self.w.cons, doctor=self.w.doc,
                                          doctor_name='Dr Old', recorded_by=self.w.nurse, amount=D('500'), gst_percentage=D('0'),
                                          gst_amount=D('0'), line_total=D('500'))
        self.assertTrue(DoctorVisitLog.objects.get(pk=v.pk).is_charged)       # the database default keeps old rows charged
        self.assertEqual(self.held()['count'], 1)


class SnapshotTests(CR1Base):
    def test_toggling_never_changes_visits_already_logged(self):
        v1 = self.log()                                               # OFF
        self.switch(enabled=True)
        v2 = self.log()                                               # ON
        self.switch(enabled=False)
        v3 = self.log()                                               # OFF again
        for v in (v1, v2, v3):
            v.refresh_from_db()
        self.assertEqual([v.is_charged for v in (v1, v2, v3)], [False, True, False])
        self.assertEqual((v2.amount, v1.amount, v3.amount), (D('500.00'), D('0.00'), D('0.00')))
        self.assertEqual(self.held()['count'], 1)

    def test_an_issued_discharge_bill_is_not_changed_by_a_later_toggle(self):
        self.switch()
        self.log()
        r = self.ph.post(f'/api/pharmacist/stay-bills/stays/{self.w.cons.pk}/generate-final/')
        fid = r.data['bill']['bill_id']
        self.assertEqual(self.ph.post(f'/api/pharmacist/stay-bills/{fid}/issue/').status_code, 200)
        before = self.ph.get(f'/api/pharmacist/stay-bills/{fid}/document/?layout=detailed').data
        self.switch(enabled=False)
        after = self.ph.get(f'/api/pharmacist/stay-bills/{fid}/document/?layout=detailed').data
        self.assertEqual(before['totals'], after['totals'])
        self.assertEqual(before['sections'], after['sections'])
        self.assertIn('VISITS', [s['key'] for s in after['sections']])


class PermissionAndAuditTests(CR1Base):
    def test_only_the_admin_can_read_or_change_the_switch(self):
        for who in (self.nur, self.ph, client(self.w.doc_user), self.rec, client(self.w.manager)):
            self.assertEqual(who.get(URL).status_code, 403)
            self.assertEqual(self.switch(who=who).status_code, 403)
        self.assertFalse(DoctorVisitChargeSetting.objects.exists())

    def test_admin_of_another_branch_cannot_touch_this_branchs_doctor(self):
        b2 = make_branch('KOC')
        admin2, _ = make_staff(b2, 'Admin')
        r = self.switch(who=client(admin2))
        self.assertEqual(r.status_code, 400)
        self.assertFalse(DoctorVisitChargeSetting.objects.exists())
        self.assertEqual(client(admin2).get(URL).data['results'], [])    # sees only its own branch's (empty) doctor list

    def test_list_shows_every_doctor_with_the_switch_and_the_fee_that_would_apply(self):
        self.switch()
        rows = {r['id']: r for r in self.adm.get(URL).data['results'] if r['type'] == 'doctor'}
        self.assertEqual((rows[self.w.doc.pk]['visit_charge_enabled'], rows[self.w.doc.pk]['fee_source'], rows[self.w.doc.pk]['fee']),
                         (True, 'DOCTOR', '500.00'))
        self.assertEqual((rows[self.other_doc.pk]['visit_charge_enabled'], rows[self.other_doc.pk]['fee_source']), (False, 'BRANCH_DEFAULT'))

    def test_every_toggle_writes_an_audit_entry_with_old_and_new_value(self):
        self.switch(enabled=True)
        self.switch(enabled=False)
        self.switch(enabled=False)                                   # no change -> no new entry
        log = list(AuditLog.objects.filter(description__contains='Doctor-visit charging').order_by('log_id'))
        self.assertEqual(len(log), 2)
        self.assertIn('before: OFF; after: ON', log[0].description)
        self.assertIn('before: ON; after: OFF', log[1].description)
        self.assertEqual(log[0].user_id, self.w.admin.pk)

    def test_bad_input_is_rejected(self):
        self.assertEqual(self.adm.post(URL, {'enabled': 'maybe', 'doctor': self.w.doc.pk}, format='json').status_code, 400)
        self.assertEqual(self.adm.post(URL, {'enabled': True}, format='json').status_code, 400)
        self.assertEqual(self.adm.post(URL, {'enabled': True, 'doctor': self.w.doc.pk, 'guest_doctor': 1}, format='json').status_code, 400)


class BillAndVisibilityTests(CR1Base):
    def _final(self, layout):
        r = self.ph.post(f'/api/pharmacist/stay-bills/stays/{self.w.cons.pk}/generate-final/')
        self.assertEqual(r.status_code, 201, r.data)
        fid = r.data['bill']['bill_id']
        return fid, self.ph.get(f'/api/pharmacist/stay-bills/{fid}/document/?layout={layout}').data

    def _add_nursing(self):
        from clinical.models import NursingChargeLog
        from datetime import date
        NursingChargeLog.objects.create(branch=self.w.branch, stay=self.w.stay, consultation=self.w.cons, kind='DAILY', description='Nursing care',
                                        quantity=D('1'), unit_price=D('1000'), charge_date=date.today(), amount=D('1000'), gst_percentage=D('5'),
                                        gst_amount=D('50'), line_total=D('1050'))

    def test_discharge_bill_with_zero_charged_visits_has_no_doctor_visits_section_and_adds_up(self):
        self.log()                                                   # recorded, not charged
        self._add_nursing()
        fid, _ = self._final('detailed')
        for layout in ('detailed', 'summary'):
            doc = self.ph.get(f'/api/pharmacist/stay-bills/{fid}/document/?layout={layout}').data
            self.assertNotIn('VISITS', [s['key'] for s in doc['sections']])
            self.assertNotIn('VISITS', [s['key'] for s in doc['statement']['sections']])
            self.assertEqual(doc['totals']['grand_total'], '1050.00')
            self.assertEqual((doc['statement']['whole_stay_total'], doc['payment']['balance']), ('1050.00', '1050.00'))
        s = sb.account_summary(self.w.cons)
        self.assertEqual(s['held_doctor_visits'], D('0.00'))

    def test_mixed_stay_bills_only_the_enabled_doctors_visits(self):
        self.switch()                                                # w.doc ON, other_doc stays OFF
        self.log(); self.log(doctor=self.other_doc); self.log(doctor=self.other_doc)
        self.assertEqual(DoctorVisitLog.objects.count(), 3)
        self.assertEqual(self.held()['count'], 1)
        fid, doc = self._final('detailed')
        visits = next(s for s in doc['sections'] if s['key'] == 'VISITS')
        self.assertEqual((len(visits['lines']), visits['amount'], visits['total']), (1, '500.00', '525.00'))
        self.assertEqual(doc['totals']['grand_total'], '525.00')

    def test_nurse_never_receives_the_switch_or_the_charged_flag_and_pharmacist_sees_a_no_charge_row(self):
        self.log()
        stay = self.w.stay
        n = self.nur.get(f'/api/nurse/stays/{stay.pk}/service-charges/').data
        self.assertNotIn('charged', n['doctor_visits'][0])
        self.assertNotIn('fee', n['doctor_visits'][0])
        p = self.ph.get(f'/api/clinical/stays/{stay.pk}/service-charges/').data
        self.assertEqual((p['doctor_visits'][0]['charged'], p['doctor_visits'][0]['line_total']), (False, '0.00'))
        self.assertEqual(p['held_totals']['doctor_visits']['count'], 0)
        self.assertNotIn('visit_charge_enabled', str(p))
